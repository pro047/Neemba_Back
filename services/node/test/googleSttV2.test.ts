import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { EventEmitter } from "node:events";
import { GoogleSttV2Adapter } from "../src/adapters/googleSttV2.js";
import { createSentenceSession } from "../src/sessions/createSentenceSession.js";
import { InterimChunkOrchestrator } from "../src/usecases/InterimChunkOrchestratotr.js";
import type { PublishEvent } from "../src/ports/transcriptPublisher.js";

// The STT v2 SDK result carries the audio end as `resultEndOffset`
// ({seconds, nanos}); `resultEndTimeMs` does not exist on it, so reading that
// field made every offset 0 (grafana-control-room DESIGN §1-1).

type FakeStream = EventEmitter & {
  write: ReturnType<typeof vi.fn>;
  end: ReturnType<typeof vi.fn>;
};

type Payload = {
  isFinal: boolean;
  transcriptText: string;
  confidence?: number;
  resultEndTimeMs?: number;
};

// Same fake-stream wiring as interimTextLoss.test.ts:100-116.
const startWithFakeStream = (onTranscript: (p: Payload) => void) => {
  const stream = new EventEmitter() as FakeStream;
  stream.write = vi.fn();
  stream.end = vi.fn();
  const speechClient = {
    _streamingRecognize: () => stream,
  } as never;
  const adapter = new GoogleSttV2Adapter(speechClient, "recognizer");
  adapter.startStreaming({
    languageCodes: ["ko-KR"],
    model: "latest_long",
    onTranscript,
    onError: vi.fn(),
  });
  return stream;
};

const silenceAdapterLogs = () => {
  vi.spyOn(console, "dir").mockImplementation(() => {});
  vi.spyOn(console, "log").mockImplementation(() => {});
};

describe("GoogleSttV2Adapter — resultEndOffset (AC-23)", () => {
  beforeEach(() => {
    silenceAdapterLogs();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  // AC-23
  it("AC-23: interim 의 resultEndOffset {seconds:\"3\", nanos:500000000} 이면 resultEndTimeMs 는 3500 이어야 한다", () => {
    // Arrange
    const onTranscript = vi.fn();
    const stream = startWithFakeStream(onTranscript);

    // Act
    stream.emit("data", {
      results: [
        {
          stability: 0.9,
          alternatives: [{ transcript: "중간 결과" }],
          resultEndOffset: { seconds: "3", nanos: 500_000_000 },
        },
      ],
    });

    // Assert
    expect(onTranscript).toHaveBeenCalledTimes(1);
    expect(onTranscript.mock.calls[0][0]).toMatchObject({
      isFinal: false,
      transcriptText: "중간 결과",
      resultEndTimeMs: 3_500,
    });
  });

  // AC-23
  it("AC-23: final 의 resultEndOffset {seconds:4} 이면 resultEndTimeMs 는 4000 이어야 한다", () => {
    // Arrange
    const onTranscript = vi.fn();
    const stream = startWithFakeStream(onTranscript);

    // Act
    stream.emit("data", {
      results: [
        {
          isFinal: true,
          alternatives: [{ transcript: "최종 문장입니다", confidence: 0.9 }],
          resultEndOffset: { seconds: 4 },
        },
      ],
    });

    // Assert
    expect(onTranscript).toHaveBeenCalledTimes(1);
    expect(onTranscript.mock.calls[0][0]).toMatchObject({
      isFinal: true,
      transcriptText: "최종 문장입니다",
      resultEndTimeMs: 4_000,
    });
  });

  // AC-23
  it("AC-23: resultEndOffset 에 nanos 만 있으면 (250000000) resultEndTimeMs 는 250 이어야 한다", () => {
    // Arrange
    const onTranscript = vi.fn();
    const stream = startWithFakeStream(onTranscript);

    // Act
    stream.emit("data", {
      results: [
        {
          stability: 0.9,
          alternatives: [{ transcript: "짧은 결과" }],
          resultEndOffset: { nanos: 250_000_000 },
        },
      ],
    });

    // Assert
    expect(onTranscript.mock.calls[0][0].resultEndTimeMs).toBe(250);
  });

  // AC-23
  it("AC-23: resultEndOffset 이 없으면 resultEndTimeMs 는 0 이어야 한다", () => {
    // Arrange
    const onTranscript = vi.fn();
    const stream = startWithFakeStream(onTranscript);

    // Act
    stream.emit("data", {
      results: [
        { stability: 0.9, alternatives: [{ transcript: "오프셋 없음" }] },
        { isFinal: true, alternatives: [{ transcript: "오프셋 없는 최종" }] },
      ],
    });

    // Assert
    expect(onTranscript.mock.calls.map((call) => call[0].resultEndTimeMs)).toEqual([0, 0]);
  });

  // AC-23: the old (non-existent) field must not be read any more.
  it("AC-23: 옛 필드 resultEndTimeMs 만 있고 resultEndOffset 이 없으면 0 이어야 한다", () => {
    // Arrange
    const onTranscript = vi.fn();
    const stream = startWithFakeStream(onTranscript);

    // Act
    stream.emit("data", {
      results: [
        {
          stability: 0.9,
          alternatives: [{ transcript: "옛 필드 interim" }],
          resultEndTimeMs: { seconds: 9 },
        },
        {
          isFinal: true,
          alternatives: [{ transcript: "옛 필드 final" }],
          resultEndTimeMs: { seconds: 9 },
        },
      ],
    });

    // Assert
    expect(onTranscript.mock.calls.map((call) => call[0].resultEndTimeMs)).toEqual([0, 0]);
  });

  // AC-23: one response with an interim and a final — each keeps its own offset.
  it("AC-23: 한 응답의 interim·final 은 각자의 resultEndOffset 을 ms 로 가져야 한다", () => {
    // Arrange
    const onTranscript = vi.fn();
    const stream = startWithFakeStream(onTranscript);

    // Act
    stream.emit("data", {
      results: [
        {
          stability: 0.9,
          alternatives: [{ transcript: "앞 interim" }],
          resultEndOffset: { seconds: "12", nanos: 340_000_000 },
        },
        {
          isFinal: true,
          alternatives: [{ transcript: "뒤 final", confidence: 0.8 }],
          resultEndOffset: { seconds: 13, nanos: 1_000_000 },
        },
      ],
    });

    // Assert
    expect(
      onTranscript.mock.calls.map((call) => [call[0].isFinal, call[0].resultEndTimeMs])
    ).toEqual([
      [false, 12_340],
      [true, 13_001],
    ]);
  });

  // AC-23: the stability filter is untouched by the field change.
  it("AC-23: 안정도 낮은 interim 은 resultEndOffset 이 있어도 여전히 버려져야 한다", () => {
    // Arrange
    const onTranscript = vi.fn();
    const stream = startWithFakeStream(onTranscript);

    // Act
    stream.emit("data", {
      results: [
        {
          stability: 0.3,
          alternatives: [{ transcript: "불안정" }],
          resultEndOffset: { seconds: 2 },
        },
      ],
    });

    // Assert
    expect(onTranscript).not.toHaveBeenCalled();
  });
});

// AC-24: feeding real offsets must not change what reaches the latch or what
// gets published. Same shape as probe/dedup-key.mts `seq`: identical interims
// repeat while the offset keeps growing, ending in a final.
const SEQ: { text: string; isFinal: boolean; offMs: number }[] = [
  { text: "감사는", isFinal: false, offMs: 800 },
  { text: "감사는 신앙의", isFinal: false, offMs: 1_500 },
  { text: "감사는 신앙의", isFinal: false, offMs: 1_700 },
  { text: "감사는 신앙의 열매입니다. 여러분", isFinal: false, offMs: 2_600 },
  { text: "감사는 신앙의 열매입니다. 여러분", isFinal: false, offMs: 2_900 },
  { text: "감사는 신앙의 열매입니다. 여러분", isFinal: false, offMs: 3_100 },
  { text: "감사는 신앙의 열매입니다. 여러분 오늘", isFinal: false, offMs: 3_600 },
  { text: "감사는 신앙의 열매입니다. 여러분 오늘", isFinal: false, offMs: 3_800 },
  { text: "감사는 신앙의 열매입니다. 여러분 오늘 말씀", isFinal: true, offMs: 4_200 },
];

type RunResult = {
  sentenceEndTimes: number[];
  sttResultCalls: number;
  publishedTexts: string[];
  publishedSegmentIds: number[];
};

// adapter (fake stream) → createSentenceSession → InterimChunkOrchestrator,
// wired like StreamOrchestrator does it (segment 1, one session).
const runSequence = async (withOffsets: boolean): Promise<RunResult> => {
  const published: PublishEvent[] = [];
  const orchestrator = new InterimChunkOrchestrator({
    publish: async (event: PublishEvent) => {
      published.push(event);
    },
    start: async () => {},
    stop: async () => {},
  });
  const sentenceEndTimes: number[] = [];
  let sttResultCalls = 0;
  const session = createSentenceSession(
    (text, isFinal, endTimeMilliseconds, _confidence, segmentId, sessionId) => {
      sentenceEndTimes.push(endTimeMilliseconds);
      sttResultCalls++;
      void orchestrator.onSttResult({
        transcript: text,
        isFinal,
        resultEndTimeMs: endTimeMilliseconds,
        segmentId,
        sessionId,
      });
    }
  );
  const stream = startWithFakeStream((p) =>
    session.handleInterim({ ...p, segmentId: 1, sessionId: "session-ac24" })
  );

  for (const r of SEQ) {
    const offset = withOffsets
      ? { resultEndOffset: { seconds: String(Math.floor(r.offMs / 1000)), nanos: (r.offMs % 1000) * 1_000_000 } }
      : {};
    stream.emit("data", {
      results: [
        r.isFinal
          ? { isFinal: true, alternatives: [{ transcript: r.text, confidence: 0.9 }], ...offset }
          : { stability: 0.9, alternatives: [{ transcript: r.text }], ...offset },
      ],
    });
    // Well under the 2000ms silence flush, like real interim spacing.
    await vi.advanceTimersByTimeAsync(100);
  }
  await vi.advanceTimersByTimeAsync(5_000);
  await orchestrator.dispose();

  return {
    sentenceEndTimes,
    sttResultCalls,
    publishedTexts: published.map((e) => e.transcriptText),
    publishedSegmentIds: published.map((e) => e.segmentId),
  };
};

describe("adapter → session → orchestrator sentence stream equivalence (AC-24)", () => {
  beforeEach(() => {
    silenceAdapterLogs();
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-20T00:00:00Z"));
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  // AC-24
  it("AC-24: 실제 오프셋이 흐르면 onSentence 로 넘어간 endTime 중 0 보다 큰 값이 있어야 한다", async () => {
    // Arrange / Act
    const withOffsets = await runSequence(true);

    // Assert
    expect(withOffsets.sentenceEndTimes.some((ms) => ms > 0)).toBe(true);
    expect(withOffsets.sentenceEndTimes[0]).toBe(800);
  });

  // AC-24
  it("AC-24: 오프셋이 있든 없든 onSttResult 호출 횟수가 같아야 한다", async () => {
    // Arrange / Act
    const without = await runSequence(false);
    const withOffsets = await runSequence(true);

    // Assert
    expect(without.sttResultCalls).toBe(5);
    expect(withOffsets.sttResultCalls).toBe(without.sttResultCalls);
  });

  // AC-24
  it("AC-24: 오프셋이 있든 없든 publish 된 transcriptText 열이 같아야 한다", async () => {
    // Arrange / Act
    const without = await runSequence(false);
    const withOffsets = await runSequence(true);

    // Assert
    expect(without.publishedTexts).toEqual(["감사는 신앙의 열매입니다.", "여러분 오늘 말씀"]);
    expect(withOffsets.publishedTexts).toEqual(without.publishedTexts);
  });

  // AC-24
  it("AC-24: 오프셋이 있든 없든 publish 된 segmentId 열이 같아야 한다", async () => {
    // Arrange / Act
    const without = await runSequence(false);
    const withOffsets = await runSequence(true);

    // Assert
    expect(without.publishedSegmentIds).toEqual([1, 1]);
    expect(withOffsets.publishedSegmentIds).toEqual(without.publishedSegmentIds);
  });
});

// The recognizer hears the closing announcement "축도로 마치겠습니다" as
// "죽도록 마치겠습니다" every Sunday, so the request asks STT to rewrite it.
describe("GoogleSttV2Adapter — transcript normalization", () => {
  beforeEach(() => {
    silenceAdapterLogs();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const sentEntries = () => {
    const stream = new EventEmitter() as FakeStream;
    stream.write = vi.fn();
    stream.end = vi.fn();
    const adapter = new GoogleSttV2Adapter(
      { _streamingRecognize: () => stream } as never,
      "recognizer"
    );
    adapter
      .startStreaming({
        languageCodes: ["ko-KR"],
        model: "latest_long",
        onTranscript: vi.fn(),
        onError: vi.fn(),
      })
      .configureOnce();
    return stream.write.mock.calls[0][0].streamingConfig.config
      .transcriptNormalization?.entries;
  };

  it("첫 요청에 폐회 멘트 치환이 실려야 한다", () => {
    expect(sentEntries()).toContainEqual({
      search: "죽도록 마치겠습니다",
      replace: "축도로 마치겠습니다",
    });
  });

  // "죽도록" alone is an ordinary adverb ("죽도록 충성하라").
  it("일반 부사 '죽도록' 은 단독으로 치환 대상이 아니어야 한다", () => {
    const searches = (sentEntries() ?? []).map(
      (entry: { search: string }) => entry.search
    );

    expect(searches.length).toBeGreaterThan(0);
    expect(searches).not.toContain("죽도록");
  });
});
