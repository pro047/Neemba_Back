import { describe, expect, it } from "vitest";
import {
  SegmentAudioClock,
  toAudioEndAtMs,
} from "../src/usecases/audioEndClock.js";

// grafana-control-room DESIGN §4-1 (AC-1, AC-2): wall-clock time at which the
// audio at `resultEndTimeMs` reached the server = stream's first-audio time +
// offset, capped at now. Pure functions with an injected clock — no timers.

describe("toAudioEndAtMs", () => {
  // AC-1
  it("AC-1: 시작 시각과 오프셋이 있으면 둘을 더한 벽시계를 돌려줘야 한다", () => {
    // Arrange
    const start = 1000;

    // Act
    const result = toAudioEndAtMs(start, 2500, 9999);

    // Assert
    expect(result).toBe(3500);
  });

  // AC-1
  it("AC-1: 시작+오프셋이 지금보다 미래면 지금으로 상한을 걸어야 한다", () => {
    // Arrange / Act
    const result = toAudioEndAtMs(1000, 9000, 5000);

    // Assert
    expect(result).toBe(5000);
  });

  // AC-1 boundary: exactly now is not capped differently
  it("AC-1: 시작+오프셋이 정확히 지금이면 그 값을 돌려줘야 한다", () => {
    // Arrange / Act
    const result = toAudioEndAtMs(1000, 4000, 5000);

    // Assert
    expect(result).toBe(5000);
  });

  // AC-1
  it("AC-1: 스트림 시작 시각을 모르면 undefined 를 돌려줘야 한다", () => {
    // Arrange / Act
    const result = toAudioEndAtMs(undefined, 2500, 9999);

    // Assert
    expect(result).toBeUndefined();
  });

  // AC-1
  it("AC-1: 오프셋이 0 이면(누락된 오프셋) undefined 를 돌려줘야 한다", () => {
    // Arrange / Act
    const result = toAudioEndAtMs(1000, 0, 9999);

    // Assert
    expect(result).toBeUndefined();
  });

  // AC-1
  it("AC-1: 오프셋이 음수면 undefined 를 돌려줘야 한다", () => {
    // Arrange / Act
    const result = toAudioEndAtMs(1000, -1, 9999);

    // Assert
    expect(result).toBeUndefined();
  });
});

describe("SegmentAudioClock", () => {
  function fakeNow(initial: number) {
    let t = initial;
    return {
      now: () => t,
      set: (next: number) => {
        t = next;
      },
    };
  }

  // AC-2
  it("AC-2: 같은 segment 에 두 번 표시하면 첫 표시 시각이 기준이어야 한다", () => {
    // Arrange
    const clock = fakeNow(100);
    const audio = new SegmentAudioClock(clock.now);
    audio.markFirstAudio(1);
    clock.set(200);
    audio.markFirstAudio(1);
    clock.set(10_000);

    // Act
    const result = audio.audioEndAtMs(1, 500);

    // Assert
    expect(result).toBe(600);
  });

  // AC-2
  it("AC-2: segment 1·2 는 서로 다른 기준 시각을 가져야 한다", () => {
    // Arrange
    const clock = fakeNow(1_000);
    const audio = new SegmentAudioClock(clock.now);
    audio.markFirstAudio(1);
    clock.set(300_000);
    audio.markFirstAudio(2);
    clock.set(400_000);

    // Act
    const seg1 = audio.audioEndAtMs(1, 4_000);
    const seg2 = audio.audioEndAtMs(2, 1_000);

    // Assert
    expect(seg1).toBe(5_000);
    expect(seg2).toBe(301_000);
  });

  // AC-2
  it("AC-2: 표시한 적 없는 segment 는 undefined 를 돌려줘야 한다", () => {
    // Arrange
    const clock = fakeNow(1_000);
    const audio = new SegmentAudioClock(clock.now);
    audio.markFirstAudio(1);

    // Act
    const result = audio.audioEndAtMs(2, 500);

    // Assert
    expect(result).toBeUndefined();
  });

  // AC-2
  it("AC-2: 기본 보관 4개를 넘기면 가장 오래된 segment 만 잊어야 한다", () => {
    // Arrange
    const clock = fakeNow(0);
    const audio = new SegmentAudioClock(clock.now);
    for (const seg of [1, 2, 3, 4, 5]) {
      clock.set(seg * 1_000);
      audio.markFirstAudio(seg);
    }
    clock.set(100_000);

    // Act
    const results = [1, 2, 3, 4, 5].map((seg) => audio.audioEndAtMs(seg, 10));

    // Assert
    expect(results).toEqual([undefined, 2_010, 3_010, 4_010, 5_010]);
  });

  // AC-2: keepSegments is configurable
  it("AC-2: keepSegments 를 2 로 주면 최근 2개만 남아야 한다", () => {
    // Arrange
    const clock = fakeNow(0);
    const audio = new SegmentAudioClock(clock.now, 2);
    for (const seg of [1, 2, 3]) {
      clock.set(seg * 1_000);
      audio.markFirstAudio(seg);
    }
    clock.set(100_000);

    // Act
    const results = [1, 2, 3].map((seg) => audio.audioEndAtMs(seg, 10));

    // Assert
    expect(results).toEqual([undefined, 2_010, 3_010]);
  });

  // AC-2 + AC-1: the cap uses the injected clock
  it("AC-2: 기준+오프셋이 주입된 지금보다 미래면 지금으로 상한을 걸어야 한다", () => {
    // Arrange
    const clock = fakeNow(1_000);
    const audio = new SegmentAudioClock(clock.now);
    audio.markFirstAudio(1);
    clock.set(2_000);

    // Act
    const result = audio.audioEndAtMs(1, 5_000);

    // Assert
    expect(result).toBe(2_000);
  });

  // AC-2 + AC-1: a zero offset stays undefined even for a marked segment
  it("AC-2: 표시된 segment 라도 오프셋이 0 이면 undefined 를 돌려줘야 한다", () => {
    // Arrange
    const clock = fakeNow(1_000);
    const audio = new SegmentAudioClock(clock.now);
    audio.markFirstAudio(1);

    // Act
    const result = audio.audioEndAtMs(1, 0);

    // Assert
    expect(result).toBeUndefined();
  });
});
