import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { register } from "prom-client";
import { incSessionStopped } from "../src/monitoring/metrics.js";
import { noAudioMs } from "../src/router/rtmp.js";
import {
  createSessionLifecycle,
  type SessionLifecycleDeps,
} from "../src/usecases/SessionLifecycle.js";

// 2026-12-25 prod: the publisher's exit was never matched to the one on record,
// so the session outlived the broadcast by a day. Silence is the backstop.

const MIN = 60_000;
const HOUR = 60 * MIN;
const languages = { sourceLang: "ko-KR", targetLang: "en-US" };

function buildLifecycle(overrides: Partial<SessionLifecycleDeps> = {}) {
  // One entry per session, so a new session never inherits old audio.
  const lastAudio: (number | null)[] = [];
  let seq = 0;
  const deps: SessionLifecycleDeps = {
    newSessionId: () => `session-${++seq}`,
    startPipeline: vi.fn(async () => {
      const index = lastAudio.push(null) - 1;
      return {
        stop: async () => {},
        notifyPublisherReturned: () => {},
        lastAudioAt: () => lastAudio[index] ?? null,
      };
    }),
    startPythonSession: vi.fn(async () => ({ webSocketUrl: "ws://python" })),
    stopPythonSession: vi.fn(async () => {}),
    recordStop: vi.fn(),
    graceMs: () => 2 * MIN,
    noPublisherGraceMs: () => 30 * MIN,
    noAudioMs: () => HOUR,
    ...overrides,
  };
  return {
    lifecycle: createSessionLifecycle(deps),
    deps,
    markAudio: (at = Date.now()) => {
      lastAudio[lastAudio.length - 1] = at;
    },
  };
}

describe("세션 자동 종료 — 소리 없음", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.spyOn(console, "log").mockImplementation(() => {});
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("OBS 교체 뒤 종료 신호가 불일치로 무시돼도 마지막 소리에서 1시간 뒤 한 번만 닫혀야 한다", async () => {
    // Arrange
    const { lifecycle, deps, markAudio } = buildLifecycle();
    lifecycle.publisherReturned("old");
    await lifecycle.start(languages);
    markAudio();
    await vi.advanceTimersByTimeAsync(5 * MIN);
    lifecycle.publisherReturned("new");
    await vi.advanceTimersByTimeAsync(10 * MIN);
    markAudio();
    lifecycle.publisherDone("new");

    // Act & Assert
    await vi.advanceTimersByTimeAsync(HOUR - 1);
    expect(lifecycle.currentSession()).toBe("session-1");
    await vi.advanceTimersByTimeAsync(1);
    expect(lifecycle.currentSession()).toBeNull();
    await vi.advanceTimersByTimeAsync(3 * HOUR);
    expect(deps.recordStop).toHaveBeenCalledExactlyOnceWith("no_audio");
    expect(deps.stopPythonSession).toHaveBeenCalledExactlyOnceWith("session-1");
  });

  it("종료 신호가 한 번도 오지 않으면 마지막 소리에서 1시간 뒤 닫고 세션 ID 와 이유를 로그에 남겨야 한다", async () => {
    // Arrange
    const { lifecycle, deps, markAudio } = buildLifecycle();
    lifecycle.publisherReturned("A");
    await lifecycle.start(languages);
    await vi.advanceTimersByTimeAsync(20 * MIN);
    markAudio();

    // Act & Assert
    await vi.advanceTimersByTimeAsync(HOUR - 1);
    expect(deps.recordStop).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(deps.recordStop).toHaveBeenCalledExactlyOnceWith("no_audio");
    expect(console.log).toHaveBeenCalledWith(
      expect.stringMatching(/session-1.*no_audio/)
    );
  });

  it("송출자 자리가 찬 채 소리가 한 번도 없으면 세션 시작에서 1시간 뒤 닫혀야 한다", async () => {
    // Arrange
    const { lifecycle, deps } = buildLifecycle();
    lifecycle.publisherReturned("A");
    await vi.advanceTimersByTimeAsync(10 * MIN);
    await lifecycle.start(languages);

    // Act & Assert
    await vi.advanceTimersByTimeAsync(HOUR - 1);
    expect(lifecycle.currentSession()).toBe("session-1");
    await vi.advanceTimersByTimeAsync(1);
    expect(deps.recordStop).toHaveBeenCalledExactlyOnceWith("no_audio");
  });

  it("소리 없는 동안 on_publish 가 와도 종료 시각이 미뤄지지 않아야 한다", async () => {
    // Arrange
    const { lifecycle, deps, markAudio } = buildLifecycle();
    lifecycle.publisherReturned("A");
    await lifecycle.start(languages);
    markAudio();

    // Act
    await vi.advanceTimersByTimeAsync(30 * MIN);
    lifecycle.publisherReturned("A");
    await vi.advanceTimersByTimeAsync(30 * MIN - 1);
    lifecycle.publisherReturned("B");

    // Assert
    expect(lifecycle.currentSession()).toBe("session-1");
    await vi.advanceTimersByTimeAsync(1);
    expect(deps.recordStop).toHaveBeenCalledExactlyOnceWith("no_audio");
  });

  it("소리가 계속 들어오는 2시간 방송은 닫히지 않아야 한다", async () => {
    // Arrange
    const { lifecycle, deps, markAudio } = buildLifecycle();
    lifecycle.publisherReturned("A");
    await lifecycle.start(languages);

    // Act
    for (let i = 0; i < 120; i++) {
      markAudio();
      await vi.advanceTimersByTimeAsync(MIN);
    }

    // Assert
    expect(lifecycle.currentSession()).toBe("session-1");
    expect(deps.recordStop).not.toHaveBeenCalled();
  });

  it("소리가 10분 끊겼다가 돌아온 방송은 닫히지 않아야 한다", async () => {
    // Arrange: the gap straddles the first expiry at 60 minutes
    const { lifecycle, deps, markAudio } = buildLifecycle();
    lifecycle.publisherReturned("A");
    await lifecycle.start(languages);
    await vi.advanceTimersByTimeAsync(55 * MIN);
    markAudio();

    // Act
    await vi.advanceTimersByTimeAsync(10 * MIN);
    markAudio();
    await vi.advanceTimersByTimeAsync(HOUR - 1);

    // Assert
    expect(lifecycle.currentSession()).toBe("session-1");
    expect(deps.recordStop).not.toHaveBeenCalled();
  });

  it("이미 닫힌 세션의 타이머가 뒤에 시작한 세션을 닫지 않아야 한다", async () => {
    // Arrange
    const { lifecycle, deps } = buildLifecycle();
    lifecycle.publisherReturned("A");
    await lifecycle.start(languages);
    await vi.advanceTimersByTimeAsync(30 * MIN);
    lifecycle.publisherDone("A");
    await vi.advanceTimersByTimeAsync(2 * MIN);
    expect(deps.recordStop).toHaveBeenCalledExactlyOnceWith("publisher_done");
    lifecycle.publisherReturned("B");
    await lifecycle.start(languages);

    // Act: past session-1's deadline, one tick short of session-2's
    await vi.advanceTimersByTimeAsync(HOUR - 1);

    // Assert
    expect(lifecycle.currentSession()).toBe("session-2");
    await vi.advanceTimersByTimeAsync(1);
    expect(deps.stopPythonSession).toHaveBeenLastCalledWith("session-2");
    expect(deps.recordStop).toHaveBeenLastCalledWith("no_audio");
  });

  it("송출자 없이 시작한 세션은 기존대로 30분에 no_publisher 로 닫혀야 한다", async () => {
    // Arrange
    const { lifecycle, deps } = buildLifecycle();
    await lifecycle.start(languages);

    // Act
    await vi.advanceTimersByTimeAsync(2 * HOUR);

    // Assert
    expect(deps.recordStop).toHaveBeenCalledExactlyOnceWith("no_publisher");
  });

  it("마지막 소리 시각이 미래여도 다음 확인을 1시간 넘게 미루지 않아야 한다", async () => {
    // Arrange: audio stamped just before the wall clock stepped back 5 hours
    const { lifecycle, deps, markAudio } = buildLifecycle();
    lifecycle.publisherReturned("A");
    await lifecycle.start(languages);
    markAudio(Date.now() + 5 * HOUR);
    await vi.advanceTimersByTimeAsync(HOUR);

    // Act: audio stamps are sane again, then silence
    markAudio();
    await vi.advanceTimersByTimeAsync(HOUR);

    // Assert
    expect(deps.recordStop).toHaveBeenCalledExactlyOnceWith("no_audio");
  });

  it("setTimeout 상한을 넘는 설정값이어도 타이머가 헛돌지 않아야 한다", async () => {
    // Arrange
    const { lifecycle, deps } = buildLifecycle({ noAudioMs: () => 2 ** 32 });
    lifecycle.publisherReturned("A");
    const spy = vi.spyOn(globalThis, "setTimeout");
    await lifecycle.start(languages);

    // Act
    await vi.advanceTimersByTimeAsync(1000);

    // Assert
    expect(spy.mock.calls.map(([, delay]) => delay)).toEqual([2 ** 31 - 1]);
    expect(deps.recordStop).not.toHaveBeenCalled();
  });
});

describe("RTMP_NO_AUDIO_SEC", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it.each([undefined, "", "0", "-5", "abc", "Infinity"])(
    "값이 %s 이면 기본값 3600초를 써야 한다",
    (value) => {
      vi.stubEnv("RTMP_NO_AUDIO_SEC", value);
      expect(noAudioMs()).toBe(3_600_000);
    }
  );

  it("양수이면 그 값을 써야 한다", () => {
    vi.stubEnv("RTMP_NO_AUDIO_SEC", "90");
    expect(noAudioMs()).toBe(90_000);
  });
});

describe("no_audio 종료 카운터", () => {
  it("기동 직후 0 으로 노출되고 이 경로로 닫히면 1 늘어야 한다", async () => {
    // Arrange
    vi.useFakeTimers();
    const line = 'neemba_session_stopped_total{reason="no_audio"}';
    expect(await register.metrics()).toContain(`${line} 0`);
    const { lifecycle } = buildLifecycle({ recordStop: incSessionStopped });
    lifecycle.publisherReturned("A");
    await lifecycle.start(languages);

    // Act
    await vi.advanceTimersByTimeAsync(HOUR);
    vi.useRealTimers();

    // Assert
    expect(await register.metrics()).toContain(`${line} 1`);
  });
});
