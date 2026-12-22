import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PassThrough } from "node:stream";
import { StreamOrchestrator } from "../src/usecases/StreamOrchestrator.js";
import { StreamSwitcher } from "../src/stream/StreamSwitcher.js";
import { InterimChunkOrchestrator } from "../src/usecases/InterimChunkOrchestratotr.js";
import type { PublishEvent } from "../src/ports/transcriptPublisher.js";
import type { SpeechToTextPort } from "../src/ports/sttPorts.js";

// P0 #2 regression suite: 285s stream rotation must not corrupt or misattribute
// text. (1) late results from the old stream keep the old segmentId,
// (2) the delta baseline resets at segment boundaries and utterance finals so
// unrelated texts are never diffed against each other.

describe("StreamOrchestrator — late results keep their own segmentId", () => {
  type TranscriptCallback = (p: {
    isFinal: boolean;
    transcriptText: string;
    confidence?: number;
    resultEndTimeMs?: number;
  }) => void;

  function createFakeSttPort() {
    const streams: { onTranscript: TranscriptCallback }[] = [];
    const port = {
      getRecognizer: async () => {},
      startStreaming(options: { onTranscript: TranscriptCallback }) {
        streams.push({ onTranscript: options.onTranscript });
        return {
          configureOnce: () => {},
          writeAudioChunk: async () => {},
          stop: async () => {},
          isOpen: () => true,
        };
      },
    };
    return { port: port as unknown as SpeechToTextPort, streams };
  }

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-07-07T00:00:00Z"));
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  it("attributes an old stream's late final to the old segment after rotation", async () => {
    const { port, streams } = createFakeSttPort();
    const received: { transcript: string; segmentId: number }[] = [];
    const orchestra = {
      onSttResult: async (result: { transcript: string; segmentId: number }) => {
        received.push({ transcript: result.transcript, segmentId: result.segmentId });
      },
      dispose: async () => {},
    };
    let counter = 0;
    const segmentManager = { next: () => ++counter };
    const switcher = new StreamSwitcher(() => {});

    const orchestrator = new StreamOrchestrator(
      port,
      switcher,
      orchestra as never,
      segmentManager as never
    );
    const stop = await orchestrator.start(new PassThrough(), {
      sessionId: "session-1",
    });
    expect(streams).toHaveLength(1);

    // 285s passes → rotation creates stream 2 / segment 2.
    await vi.advanceTimersByTimeAsync(285_000);
    expect(streams).toHaveLength(2);

    // The old stream flushes its last final AFTER the handoff.
    streams[0].onTranscript({
      isFinal: true,
      transcriptText: "늦게 도착한 최종 결과입니다",
      confidence: 0.9,
      resultEndTimeMs: 1000,
    });

    expect(received).toEqual([
      { transcript: "늦게 도착한 최종 결과입니다", segmentId: 1 },
    ]);

    await stop();
  });
});

// grafana-control-room AC-3: audioEndAtMs = (that stream's first audio write)
// + resultEndTimeMs. Each stream restarts its offset at 0, so a rotation must
// not make the value jump, and an old stream's late result keeps the old base.
describe("StreamOrchestrator — audioEndAtMs per stream (AC-3)", () => {
  type TranscriptCallback = (p: {
    isFinal: boolean;
    transcriptText: string;
    confidence?: number;
    resultEndTimeMs?: number;
  }) => void;

  const FRAME = 3200; // StreamSwitcher frame: 100ms of 16kHz 16-bit mono

  function createFakeSttPort() {
    const streams: { onTranscript: TranscriptCallback; written: number }[] = [];
    const port = {
      getRecognizer: async () => {},
      startStreaming(options: { onTranscript: TranscriptCallback }) {
        const stream = { onTranscript: options.onTranscript, written: 0 };
        streams.push(stream);
        return {
          configureOnce: () => {},
          writeAudioChunk: async (data: Buffer) => {
            stream.written += data.length;
          },
          stop: async () => {},
          isOpen: () => true,
        };
      },
    };
    return { port: port as unknown as SpeechToTextPort, streams };
  }

  type Received = {
    transcript: string;
    segmentId: number;
    audioEndAtMs?: number;
  };

  async function startOrchestrator() {
    const { port, streams } = createFakeSttPort();
    const received: Received[] = [];
    const orchestra = {
      onSttResult: async (result: Received) => {
        received.push({
          transcript: result.transcript,
          segmentId: result.segmentId,
          audioEndAtMs: result.audioEndAtMs,
        });
      },
      dispose: async () => {},
    };
    let counter = 0;
    const segmentManager = { next: () => ++counter };
    const switcher = new StreamSwitcher(() => {});
    const pcm = new PassThrough();
    const orchestrator = new StreamOrchestrator(
      port,
      switcher,
      orchestra as never,
      segmentManager as never
    );
    const stop = await orchestrator.start(pcm, { sessionId: "session-ac3" });
    return { streams, received, pcm, stop };
  }

  // Lets the pcm pump (async iterator) and switcher writes run without
  // moving the fake clock.
  async function flush() {
    for (let i = 0; i < 5; i += 1) await vi.advanceTimersByTimeAsync(0);
  }

  const T0 = new Date("2026-12-20T00:00:00Z").getTime();

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(T0));
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  it("AC-3: 첫 오디오를 쓴 시각 + resultEndTimeMs 를 audioEndAtMs 로 넘겨야 한다", async () => {
    // Arrange
    const { streams, received, pcm, stop } = await startOrchestrator();
    pcm.write(Buffer.alloc(FRAME));
    await flush();
    expect(streams[0]!.written).toBe(FRAME);

    // Act: the result arrives 5s later but covers audio up to offset 3000.
    await vi.advanceTimersByTimeAsync(5_000);
    streams[0]!.onTranscript({
      isFinal: false,
      transcriptText: "첫 번째 스트림 결과",
      resultEndTimeMs: 3_000,
    });

    // Assert
    expect(received).toEqual([
      { transcript: "첫 번째 스트림 결과", segmentId: 1, audioEndAtMs: T0 + 3_000 },
    ]);

    await stop();
  });

  it("AC-3: 회전 뒤 새 스트림은 새 기준, 옛 스트림의 늦은 결과는 옛 기준으로 계산해야 한다", async () => {
    // Arrange: stream 1 gets audio at T0.
    const { streams, received, pcm, stop } = await startOrchestrator();
    pcm.write(Buffer.alloc(FRAME));
    await flush();
    await vi.advanceTimersByTimeAsync(5_000);
    streams[0]!.onTranscript({
      isFinal: false,
      transcriptText: "회전 전 결과",
      resultEndTimeMs: 3_000,
    });

    // 285s rotation → stream 2 / segment 2; audio resumes at T1.
    await vi.advanceTimersByTimeAsync(280_000);
    expect(streams).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(7_000);
    const T1 = Date.now();
    pcm.write(Buffer.alloc(FRAME));
    await flush();
    expect(streams[1]!.written).toBe(FRAME);
    await vi.advanceTimersByTimeAsync(2_000);

    // Act
    streams[1]!.onTranscript({
      isFinal: false,
      transcriptText: "회전 후 새 스트림 결과",
      resultEndTimeMs: 1_000,
    });
    streams[0]!.onTranscript({
      isFinal: true,
      transcriptText: "옛 스트림의 늦은 결과",
      resultEndTimeMs: 4_000,
    });

    // Assert
    expect(T1).toBe(T0 + 292_000);
    expect(received).toEqual([
      { transcript: "회전 전 결과", segmentId: 1, audioEndAtMs: T0 + 3_000 },
      { transcript: "회전 후 새 스트림 결과", segmentId: 2, audioEndAtMs: T1 + 1_000 },
      { transcript: "옛 스트림의 늦은 결과", segmentId: 1, audioEndAtMs: T0 + 4_000 },
    ]);

    await stop();
  });

  it("AC-3: 첫 오디오 기준은 스트림 생성 시각이 아니라 첫 write 시각이어야 한다", async () => {
    // Arrange: the stream exists from T0 but audio only starts 10s later.
    const { streams, received, pcm, stop } = await startOrchestrator();
    await vi.advanceTimersByTimeAsync(10_000);
    pcm.write(Buffer.alloc(FRAME));
    await flush();
    pcm.write(Buffer.alloc(FRAME));
    await vi.advanceTimersByTimeAsync(3_000);
    await flush();

    // Act
    streams[0]!.onTranscript({
      isFinal: false,
      transcriptText: "늦게 시작한 오디오",
      resultEndTimeMs: 1_500,
    });

    // Assert: base is the first write (T0+10s), not creation or a later write.
    expect(received).toEqual([
      { transcript: "늦게 시작한 오디오", segmentId: 1, audioEndAtMs: T0 + 11_500 },
    ]);

    await stop();
  });

  it("AC-3: 오디오를 쓰기 전에 온 결과는 audioEndAtMs 가 undefined 여야 한다", async () => {
    // Arrange
    const { streams, received, stop } = await startOrchestrator();
    await vi.advanceTimersByTimeAsync(1_000);

    // Act
    streams[0]!.onTranscript({
      isFinal: false,
      transcriptText: "오디오 없이 온 결과",
      resultEndTimeMs: 1_000,
    });

    // Assert
    expect(received).toHaveLength(1);
    expect(received[0]!.segmentId).toBe(1);
    expect(received[0]!.audioEndAtMs).toBeUndefined();

    await stop();
  });

  it("AC-3: resultEndTimeMs 가 없으면(0 으로 대체) audioEndAtMs 가 undefined 여야 한다", async () => {
    // Arrange
    const { streams, received, pcm, stop } = await startOrchestrator();
    pcm.write(Buffer.alloc(FRAME));
    await flush();

    // Act
    streams[0]!.onTranscript({
      isFinal: false,
      transcriptText: "오프셋 없는 결과",
    });

    // Assert
    expect(received).toHaveLength(1);
    expect(received[0]!.audioEndAtMs).toBeUndefined();

    await stop();
  });
});

describe("InterimChunkOrchestrator — boundary resets", () => {
  let published: PublishEvent[];
  let orchestrator: InterimChunkOrchestrator;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-07-07T00:00:00Z"));
    published = [];
    orchestrator = new InterimChunkOrchestrator({
      publish: async (event: PublishEvent) => {
        published.push(event);
      },
      start: async () => {},
      stop: async () => {},
    });
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  const sttResult = (
    transcript: string,
    segmentId: number,
    isFinal = false
  ) => ({
    transcript,
    isFinal,
    resultEndTimeMs: 100,
    segmentId,
    sessionId: "session-1",
  });

  const nonEmpty = () => published.filter((e) => e.transcriptText !== "");
  const texts = () => nonEmpty().map((e) => e.transcriptText);
  const segmentIds = () => nonEmpty().map((e) => e.segmentId);

  // sentence-boundary-latch: the orchestrator now publishes confirmed
  // sentences, and an unconfirmed tail goes out on segment change or after
  // 2000ms of silence. The reset guarantees below still hold for the latch.

  it("does not align texts across a segment boundary", async () => {
    await orchestrator.onSttResult(sttResult("안녕하세요 여러분", 1));
    await vi.advanceTimersByTimeAsync(100);

    // New segment: shares the prefix "안녕하" with the old text — a
    // cross-segment alignment would cut it or drop it.
    await orchestrator.onSttResult(sttResult("안녕하신가요", 2));
    await vi.advanceTimersByTimeAsync(2_000);

    expect(texts()).toEqual(["안녕하세요 여러분", "안녕하신가요"]);
    expect(segmentIds()).toEqual([1, 2]);
  });

  it("flushes the old segment's unconfirmed tail under the old segment at the boundary", async () => {
    await orchestrator.onSttResult(sttResult("안녕하세요. 여러분", 1));

    // Boundary: the unconfirmed "여러분" must go out under segment 1.
    await vi.advanceTimersByTimeAsync(10);
    await orchestrator.onSttResult(sttResult("다음 세그먼트입니다", 2));
    await vi.advanceTimersByTimeAsync(100);
    await orchestrator.onSttResult(sttResult("다음 세그먼트입니다. 여러분", 2));
    await vi.advanceTimersByTimeAsync(0);

    expect(texts()).toEqual([
      "안녕하세요.",
      "여러분",
      "다음 세그먼트입니다.",
    ]);
    expect(segmentIds()).toEqual([1, 1, 2]);
  });

  it("resets the latch after a final so the next utterance is not aligned to it", async () => {
    await orchestrator.onSttResult(sttResult("안녕하세요", 1));
    await vi.advanceTimersByTimeAsync(100);
    await orchestrator.onSttResult(sttResult("안녕하세요 여러분", 1, true));
    await vi.advanceTimersByTimeAsync(100);

    // Next utterance shares the "안녕하" prefix: without the reset the latch
    // would treat it as already-confirmed text and drop it.
    await orchestrator.onSttResult(sttResult("안녕하신가요", 1));
    await vi.advanceTimersByTimeAsync(2_000);

    expect(texts()).toEqual(["안녕하세요 여러분", "안녕하신가요"]);
  });
});
