import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { InterimChunkOrchestrator } from "../src/usecases/InterimChunkOrchestratotr.js";
import type { PublishEvent } from "../src/ports/transcriptPublisher.js";

// Orchestrator suite (sentence-boundary-latch DESIGN §3-2 / §4 / §5-1
// AC-10..AC-16): one PublishEvent per confirmed sentence, a 2000ms silence
// flush of the uncommitted tail, segment/final resets, and no publish after
// dispose. Timers are faked; the publisher is an in-memory fake.

const SILENCE_MS = 2000;

type Stt = {
  transcript: string;
  isFinal: boolean;
  resultEndTimeMs: number;
  segmentId: number;
  sessionId: string;
  audioEndAtMs?: number;
};

const stt = (
  transcript: string,
  overrides: Partial<Omit<Stt, "transcript">> = {}
): Stt => ({
  transcript,
  isFinal: false,
  resultEndTimeMs: 100,
  segmentId: 1,
  sessionId: "session-1",
  ...overrides,
});

function createFakePublisher() {
  const published: PublishEvent[] = [];
  const publisher = {
    publish: vi.fn(async (event: PublishEvent) => {
      published.push(event);
    }),
    start: vi.fn(async () => {}),
    stop: vi.fn(async () => {}),
  };
  return { published, publisher };
}

// Lets any queued publish promises settle without moving the clock.
const settle = () => vi.advanceTimersByTimeAsync(0);

describe("InterimChunkOrchestrator — one event per sentence", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-05T00:00:00Z"));
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  // AC-10
  it("AC-10: 경계 2개를 담은 interim 1건이면 문장마다 PublishEvent 를 하나씩 보내야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher, {
      sourceLanguage: "ko-KR",
      targetLanguage: "ja-JP",
    });

    // Act
    await orchestrator.onSttResult(
      stt("첫째 문장입니다. 둘째 문장입니다. 셋째", {
        segmentId: 7,
        sessionId: "session-x",
      })
    );
    await settle();

    // Assert
    expect(published.map((e) => e.transcriptText)).toEqual([
      "첫째 문장입니다.",
      "둘째 문장입니다.",
    ]);
    expect(published[1]!.sequence).toBe(published[0]!.sequence + 1);
    for (const event of published) {
      expect(event.sessionId).toBe("session-x");
      expect(event.segmentId).toBe(7);
      expect(event.sourceLanguage).toBe("ko-KR");
      expect(event.targetLanguage).toBe("ja-JP");
    }
  });

  // AC-10
  it("AC-10: 문장이 이어서 확정되면 sequence 가 호출을 넘어 계속 1씩 늘어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);

    // Act
    await orchestrator.onSttResult(stt("첫째 문장입니다. 둘"));
    await orchestrator.onSttResult(stt("첫째 문장입니다. 둘째 문장입니다. 셋"));
    await settle();

    // Assert
    expect(published.map((e) => e.transcriptText)).toEqual([
      "첫째 문장입니다.",
      "둘째 문장입니다.",
    ]);
    expect(published[1]!.sequence).toBe(published[0]!.sequence + 1);
  });

  it("구두점은 지우지 않고 공백만 정규화해 latch 에 넘겨야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);

    // Act
    await orchestrator.onSttResult(stt("  첫째   문장입니다.   둘째  "));
    await settle();

    // Assert
    expect(published.map((e) => e.transcriptText)).toEqual(["첫째 문장입니다."]);
  });

  it("await 없이 겹친 두 호출도 문장 순서와 sequence 순서가 같아야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);

    // Act: fire-and-forget callers (STT callback) do not await each other.
    const first = orchestrator.onSttResult(stt("첫째 문장입니다. 둘"));
    const second = orchestrator.onSttResult(
      stt("첫째 문장입니다. 둘째 문장입니다. 셋")
    );
    await Promise.all([first, second]);
    await settle();

    // Assert
    expect(published.map((e) => e.transcriptText)).toEqual([
      "첫째 문장입니다.",
      "둘째 문장입니다.",
    ]);
    expect(published[1]!.sequence).toBe(published[0]!.sequence + 1);
  });
});

describe("InterimChunkOrchestrator — silence flush", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-05T00:00:00Z"));
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  // AC-11
  it("AC-11: 경계 없는 interim 은 2000ms 침묵 뒤에 한 번만 발행되어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(stt("기도하겠습니다 하나님"));

    // Act + Assert
    await vi.advanceTimersByTimeAsync(SILENCE_MS - 1);
    expect(published).toEqual([]);

    await vi.advanceTimersByTimeAsync(1);
    expect(published.map((e) => e.transcriptText)).toEqual([
      "기도하겠습니다 하나님",
    ]);
    expect(published[0]!.segmentId).toBe(1);
    expect(published[0]!.sessionId).toBe("session-1");

    await vi.advanceTimersByTimeAsync(5000);
    expect(published).toHaveLength(1);
  });

  // AC-11
  it("AC-11: 중간에 새 interim 이 오면 침묵 타이머가 다시 2000ms 부터 세어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(stt("기도하겠습니다 하나님"));
    await vi.advanceTimersByTimeAsync(1500);

    // Act
    await orchestrator.onSttResult(stt("기도하겠습니다 하나님 아버지"));

    // Assert
    await vi.advanceTimersByTimeAsync(SILENCE_MS - 1);
    expect(published).toEqual([]);
    await vi.advanceTimersByTimeAsync(1);
    expect(published.map((e) => e.transcriptText)).toEqual([
      "기도하겠습니다 하나님 아버지",
    ]);
  });

  // AC-11 (+ AC-7 through the orchestrator)
  it("AC-11: 침묵 발행 뒤 같은 발화가 이어지면 새로 붙은 문장만 발행해야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(stt("기도하겠습니다 하나님"));
    await vi.advanceTimersByTimeAsync(SILENCE_MS);

    // Act
    await orchestrator.onSttResult(
      stt("기도하겠습니다 하나님 아버지 감사합니다. 오늘")
    );
    await settle();

    // Assert
    expect(published.map((e) => e.transcriptText)).toEqual([
      "기도하겠습니다 하나님",
      "아버지 감사합니다.",
    ]);
  });

  // AC-16
  it("AC-16: 빈 transcript 는 침묵 타이머를 건드리지 않아 직전 interim 이 제때 한 번만 발행되어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(stt("기도하겠습니다 하나님"));
    await vi.advanceTimersByTimeAsync(1000);

    // Act
    await orchestrator.onSttResult(stt("   "));

    // Assert: the timer armed at t=0 still fires at t=2000, not t=3000.
    await vi.advanceTimersByTimeAsync(999);
    expect(published).toEqual([]);
    await vi.advanceTimersByTimeAsync(1);
    expect(published.map((e) => e.transcriptText)).toEqual([
      "기도하겠습니다 하나님",
    ]);
    await vi.advanceTimersByTimeAsync(5000);
    expect(published).toHaveLength(1);
  });

  // AC-16
  it("AC-16: 빈 transcript 만 오면 아무것도 발행하지 않아야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);

    // Act
    await orchestrator.onSttResult(stt("   "));
    await orchestrator.onSttResult(stt("", { isFinal: true }));
    await vi.advanceTimersByTimeAsync(5000);

    // Assert
    expect(published).toEqual([]);
    expect(publisher.publish).not.toHaveBeenCalled();
  });
});

describe("InterimChunkOrchestrator — segment and final resets", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-05T00:00:00Z"));
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  // AC-12
  it("AC-12: segment 가 바뀌면 옛 segment 의 남은 텍스트를 옛 segmentId 로 먼저 발행하고 새 segment 는 diff 하지 않아야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(stt("안녕하세요 여러분", { segmentId: 1 }));

    // Act: segment 2 shares the prefix "안녕하" with segment 1.
    await orchestrator.onSttResult(
      stt("안녕하신가요 반갑습니다. 오늘", { segmentId: 2 })
    );
    await settle();

    // Assert
    expect(published.map((e) => [e.transcriptText, e.segmentId])).toEqual([
      ["안녕하세요 여러분", 1],
      ["안녕하신가요 반갑습니다.", 2],
    ]);
  });

  // AC-12
  it("AC-12: segment 전환 뒤 침묵 발행은 새 segmentId 로 새 꼬리만 내보내야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(stt("안녕하세요 여러분", { segmentId: 1 }));
    await orchestrator.onSttResult(
      stt("안녕하신가요 반갑습니다. 오늘", { segmentId: 2 })
    );

    // Act
    await vi.advanceTimersByTimeAsync(SILENCE_MS);
    await vi.advanceTimersByTimeAsync(5000);

    // Assert
    expect(published.map((e) => [e.transcriptText, e.segmentId])).toEqual([
      ["안녕하세요 여러분", 1],
      ["안녕하신가요 반갑습니다.", 2],
      ["오늘", 2],
    ]);
  });

  // AC-13
  it("AC-13: final 을 받으면 남은 텍스트를 발행하고 그 뒤에는 침묵 발행이 없어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(stt("첫째 문장입니다. 둘째"));

    // Act
    await orchestrator.onSttResult(
      stt("첫째 문장입니다. 둘째 문장입니다", { isFinal: true })
    );
    await vi.advanceTimersByTimeAsync(5000);

    // Assert
    expect(published.map((e) => e.transcriptText)).toEqual([
      "첫째 문장입니다.",
      "둘째 문장입니다",
    ]);
  });

  // AC-13
  it("AC-13: final 다음 interim 은 새 발화로 처리되어 같은 첫 문장도 다시 발행되어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(stt("첫째 문장입니다. 둘째"));
    await orchestrator.onSttResult(
      stt("첫째 문장입니다. 둘째 문장입니다", { isFinal: true })
    );

    // Act
    await orchestrator.onSttResult(stt("첫째 문장입니다. 다음"));
    await settle();

    // Assert
    expect(published.map((e) => e.transcriptText)).toEqual([
      "첫째 문장입니다.",
      "둘째 문장입니다",
      "첫째 문장입니다.",
    ]);
  });
});

// grafana-control-room AC-4: every published sentence carries the
// audioEndAtMs of the STT result that released it, on all three release
// paths (interim/final, silence flush, segment-boundary flush).
describe("InterimChunkOrchestrator — audioEndAtMs on published sentences (AC-4)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-20T00:00:00Z"));
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  const audioEnds = (published: PublishEvent[]) =>
    published.map((e) => [
      e.transcriptText,
      (e as PublishEvent & { audioEndAtMs?: number }).audioEndAtMs,
    ]);

  // AC-4 ①
  it("AC-4: interim 1건이 문장 2개를 확정하면 두 이벤트 모두 그 결과의 audioEndAtMs 를 실어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);

    // Act
    await orchestrator.onSttResult(
      stt("첫째 문장입니다. 둘째 문장입니다. 셋째", { audioEndAtMs: 5000 })
    );
    await settle();

    // Assert
    expect(audioEnds(published)).toEqual([
      ["첫째 문장입니다.", 5000],
      ["둘째 문장입니다.", 5000],
    ]);
  });

  // AC-4 ①: each result's own value, not the first one's
  it("AC-4: 문장마다 그 문장을 확정한 결과의 audioEndAtMs 를 실어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);

    // Act
    await orchestrator.onSttResult(
      stt("첫째 문장입니다. 둘", { audioEndAtMs: 1000 })
    );
    await orchestrator.onSttResult(
      stt("첫째 문장입니다. 둘째 문장입니다. 셋", { audioEndAtMs: 2000 })
    );
    await settle();

    // Assert
    expect(audioEnds(published)).toEqual([
      ["첫째 문장입니다.", 1000],
      ["둘째 문장입니다.", 2000],
    ]);
  });

  // AC-4 ① (final path)
  it("AC-4: final 로 확정된 꼬리 문장은 final 결과의 audioEndAtMs 를 실어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(
      stt("첫째 문장입니다. 둘째", { audioEndAtMs: 1000 })
    );

    // Act
    await orchestrator.onSttResult(
      stt("첫째 문장입니다. 둘째 문장입니다", {
        isFinal: true,
        audioEndAtMs: 9000,
      })
    );
    await vi.advanceTimersByTimeAsync(5000);

    // Assert
    expect(audioEnds(published)).toEqual([
      ["첫째 문장입니다.", 1000],
      ["둘째 문장입니다", 9000],
    ]);
  });

  // AC-4 ②
  it("AC-4: 무음 flush 로 나간 꼬리는 타이머를 건 마지막 결과의 audioEndAtMs 를 실어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(
      stt("기도하겠습니다 하나님", { audioEndAtMs: 6000 })
    );
    await vi.advanceTimersByTimeAsync(500);
    await orchestrator.onSttResult(
      stt("기도하겠습니다 하나님 아버지", { audioEndAtMs: 7000 })
    );

    // Act
    await vi.advanceTimersByTimeAsync(SILENCE_MS);

    // Assert
    expect(audioEnds(published)).toEqual([
      ["기도하겠습니다 하나님 아버지", 7000],
    ]);
  });

  // AC-4 ③
  it("AC-4: 세그먼트 경계 flush 로 나간 옛 꼬리는 옛 세그먼트 마지막 결과의 audioEndAtMs 를 실어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(
      stt("안녕하세요 여러분", { segmentId: 1, audioEndAtMs: 1111 })
    );
    await orchestrator.onSttResult(
      stt("안녕하세요 여러분 반갑", { segmentId: 1, audioEndAtMs: 2222 })
    );

    // Act: the first result of segment 2 releases segment 1's tail.
    await orchestrator.onSttResult(
      stt("다음 세그먼트입니다. 오늘", { segmentId: 2, audioEndAtMs: 333 })
    );
    await settle();

    // Assert
    expect(
      published.map((e) => [
        e.transcriptText,
        e.segmentId,
        (e as PublishEvent & { audioEndAtMs?: number }).audioEndAtMs,
      ])
    ).toEqual([
      ["안녕하세요 여러분 반갑", 1, 2222],
      ["다음 세그먼트입니다.", 2, 333],
    ]);
  });

  // AC-4 ④
  it("AC-4: 입력에 audioEndAtMs 가 없으면 이벤트에 audioEndAtMs 키가 없어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);

    // Act
    await orchestrator.onSttResult(stt("첫째 문장입니다. 둘째"));
    await vi.advanceTimersByTimeAsync(SILENCE_MS);

    // Assert
    expect(published.map((e) => e.transcriptText)).toEqual([
      "첫째 문장입니다.",
      "둘째",
    ]);
    for (const event of published) {
      expect("audioEndAtMs" in event).toBe(false);
      expect(JSON.parse(JSON.stringify(event))).not.toHaveProperty(
        "audioEndAtMs"
      );
    }
  });

  // AC-4 ④ boundary: a later result without the value never inherits an
  // earlier result's value
  it("AC-4: 값 있는 결과 뒤에 값 없는 결과가 확정한 문장은 audioEndAtMs 키가 없어야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(
      stt("첫째 문장입니다. 둘", { audioEndAtMs: 1000 })
    );

    // Act
    await orchestrator.onSttResult(stt("첫째 문장입니다. 둘째 문장입니다. 셋"));
    await settle();

    // Assert
    expect(published.map((e) => e.transcriptText)).toEqual([
      "첫째 문장입니다.",
      "둘째 문장입니다.",
    ]);
    expect(
      (published[0] as PublishEvent & { audioEndAtMs?: number }).audioEndAtMs
    ).toBe(1000);
    expect("audioEndAtMs" in published[1]!).toBe(false);
  });
});

describe("InterimChunkOrchestrator — dispose and failures", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-05T00:00:00Z"));
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  // AC-14
  it("AC-14: dispose 하면 publisher.stop 을 부르고 남은 텍스트를 침묵 발행하지 않아야 한다", async () => {
    // Arrange
    const { published, publisher } = createFakePublisher();
    const orchestrator = new InterimChunkOrchestrator(publisher);
    await orchestrator.onSttResult(stt("기도하겠습니다 하나님"));

    // Act
    await orchestrator.dispose();
    await vi.advanceTimersByTimeAsync(5000);

    // Assert
    expect(publisher.stop).toHaveBeenCalledTimes(1);
    expect(published).toEqual([]);
  });

  // AC-15
  it("AC-15: publish 가 reject 해도 onSttResult 와 침묵 타이머 경로가 reject 없이 끝나야 한다", async () => {
    // Arrange
    const publish = vi.fn(async () => {
      throw new Error("nats publish timeout");
    });
    const orchestrator = new InterimChunkOrchestrator({
      publish,
      start: async () => {},
      stop: async () => {},
    });

    // Act + Assert: a boundary sentence goes out on the call itself...
    await expect(
      orchestrator.onSttResult(stt("첫째 문장입니다. 둘째"))
    ).resolves.toBeUndefined();
    // ...and the tail goes out on the silence timer. An escaped rejection
    // here fails the run as an unhandled rejection.
    await vi.advanceTimersByTimeAsync(SILENCE_MS);
    expect(publish).toHaveBeenCalledTimes(2);
  });

  // AC-15
  it("AC-15: publisher.start 가 한 번 실패하면 그 문장은 대기열에 남았다가 다음 발행 때 순서대로 함께 나가야 한다", async () => {
    // Arrange
    let startCalls = 0;
    const published: PublishEvent[] = [];
    const orchestrator = new InterimChunkOrchestrator({
      publish: async (event) => {
        published.push(event);
      },
      start: async () => {
        startCalls += 1;
        if (startCalls === 1) throw new Error("nats connect refused");
      },
      stop: async () => {},
    });

    // Act
    await expect(
      orchestrator.onSttResult(stt("첫째 문장입니다. 둘"))
    ).resolves.toBeUndefined();
    const afterFailedStart = published.length;
    await orchestrator.onSttResult(stt("첫째 문장입니다. 둘째 문장입니다. 셋"));
    await settle();

    // Assert
    expect(afterFailedStart).toBe(0);
    expect(published.map((e) => e.transcriptText)).toEqual([
      "첫째 문장입니다.",
      "둘째 문장입니다.",
    ]);
    expect(published[1]!.sequence).toBeGreaterThan(published[0]!.sequence);
  });
});
