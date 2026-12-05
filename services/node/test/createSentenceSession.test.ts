import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createSentenceSession } from "../src/sessions/createSentenceSession.js";

// Gate removal suite (sentence-boundary-latch DESIGN §1-3 / §3-3 / AC-17).
// The latch needs interims whose boundary is followed by more text
// ("…열매입니다. 여러분"); the old heuristic gate (trailing punctuation /
// Korean ending / 50 chars + 3 per second) blocked exactly those. After the
// change only empty text and same-key same-text repeats are dropped.

type Input = Parameters<ReturnType<typeof createSentenceSession>["handleInterim"]>[0];

const interim = (overrides: Partial<Input>): Input => ({
  segmentId: 1,
  sessionId: "session-1",
  transcriptText: "",
  resultEndTimeMs: 0,
  isFinal: false,
  confidence: 0.9,
  ...overrides,
});

describe("createSentenceSession — no heuristic gate on interims", () => {
  beforeEach(() => {
    // One frozen instant: a rate limiter would get no refill between calls.
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-05T00:00:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  // AC-17
  it("AC-17: 마침표 뒤에 글자가 이어진 non-final interim 도 onSentence 로 전달되어야 한다", () => {
    // Arrange
    const onSentence = vi.fn();
    const session = createSentenceSession(onSentence);

    // Act
    session.handleInterim(
      interim({ transcriptText: "감사는 신앙의 열매입니다. 여러분", resultEndTimeMs: 10 })
    );

    // Assert
    expect(onSentence).toHaveBeenCalledTimes(1);
    expect(onSentence).toHaveBeenCalledWith(
      "감사는 신앙의 열매입니다. 여러분",
      false,
      10,
      0.9,
      1,
      "session-1"
    );
  });

  // AC-17
  it("AC-17: 같은 순간 서로 다른 interim 5건은 5건 모두 전달되어야 한다", () => {
    // Arrange
    const onSentence = vi.fn();
    const session = createSentenceSession(onSentence);
    const texts = [
      "감사는",
      "감사는 신앙의",
      "감사는 신앙의 열매입니다. 여러분",
      "감사는 신앙의 열매입니다. 여러분 오늘",
      "감사는 신앙의 열매입니다. 여러분 오늘 말씀",
    ];

    // Act
    for (const transcriptText of texts) {
      session.handleInterim(interim({ transcriptText, resultEndTimeMs: 20 }));
    }

    // Assert
    expect(onSentence.mock.calls.map((call) => call[0])).toEqual(texts);
  });

  // AC-17
  it("AC-17: 같은 키·같은 텍스트가 반복되면 한 번만 전달되어야 한다", () => {
    // Arrange
    const onSentence = vi.fn();
    const session = createSentenceSession(onSentence);

    // Act
    for (let i = 0; i < 3; i++) {
      session.handleInterim(
        interim({ transcriptText: "기도하겠습니다 하나님", resultEndTimeMs: 30 })
      );
    }

    // Assert
    expect(onSentence).toHaveBeenCalledTimes(1);
  });

  it("짧고 종결어미·구두점이 없는 non-final interim 도 전달되어야 한다", () => {
    // Arrange
    const onSentence = vi.fn();
    const session = createSentenceSession(onSentence);

    // Act
    session.handleInterim(interim({ transcriptText: "짧은 중간", resultEndTimeMs: 5 }));

    // Assert
    expect(onSentence).toHaveBeenCalledWith("짧은 중간", false, 5, 0.9, 1, "session-1");
  });

  it("빈 텍스트와 공백뿐인 텍스트는 전달하지 않아야 한다", () => {
    // Arrange
    const onSentence = vi.fn();
    const session = createSentenceSession(onSentence);

    // Act
    session.handleInterim(interim({ transcriptText: "", resultEndTimeMs: 1 }));
    session.handleInterim(interim({ transcriptText: "   ", resultEndTimeMs: 2 }));
    session.handleInterim(interim({ transcriptText: "", resultEndTimeMs: 3, isFinal: true }));

    // Assert
    expect(onSentence).not.toHaveBeenCalled();
  });

  it("같은 텍스트라도 키(endTime)가 다르면 각각 전달되어야 한다", () => {
    // Arrange
    const onSentence = vi.fn();
    const session = createSentenceSession(onSentence);

    // Act
    session.handleInterim(interim({ transcriptText: "아멘", resultEndTimeMs: 40 }));
    session.handleInterim(interim({ transcriptText: "아멘", resultEndTimeMs: 41 }));

    // Assert
    expect(onSentence).toHaveBeenCalledTimes(2);
  });

  it("stop(sessionId) 뒤에는 그 세션의 같은 키·같은 텍스트가 다시 전달되어야 한다", () => {
    // Arrange
    const onSentence = vi.fn();
    const session = createSentenceSession(onSentence);
    const input = interim({ transcriptText: "기도하겠습니다", resultEndTimeMs: 50 });
    session.handleInterim(input);

    // Act
    session.stop("session-1");
    session.handleInterim(input);

    // Assert
    expect(onSentence).toHaveBeenCalledTimes(2);
  });

  it("final 은 interim 이 많이 지나간 뒤에도 전달되어야 한다", () => {
    // Arrange
    const onSentence = vi.fn();
    const session = createSentenceSession(onSentence);
    for (let i = 1; i <= 5; i++) {
      session.handleInterim(interim({ transcriptText: `중간 결과 ${i}`, resultEndTimeMs: i }));
    }

    // Act
    session.handleInterim(
      interim({ transcriptText: "마지막 최종 문장입니다", resultEndTimeMs: 99, isFinal: true })
    );

    // Assert
    expect(onSentence).toHaveBeenCalledTimes(6);
    expect(onSentence).toHaveBeenLastCalledWith(
      "마지막 최종 문장입니다",
      true,
      99,
      0.9,
      1,
      "session-1"
    );
  });
});

describe("createSentenceSession — final is never swallowed (regression 2026-12-05)", () => {
  // dev 재송출 실측: final 35개 중 9개가 마지막 통과 interim 과 같은 키·같은 텍스트였고,
  // 그중 4개의 마지막 문장이 발행되지 않았다. 새 구조는 마지막 문장을 final 에 맡긴다.
  it("직전 interim 과 같은 키·같은 텍스트의 final 도 isFinal=true 로 전달되어야 한다", () => {
    // Arrange
    const onSentence = vi.fn();
    const session = createSentenceSession(onSentence);
    const text = "나에게 일거리를 주셔서 감사합니다. 몸이 아픈 사람은 나에게 병들게 하셔도 감사합니다.";

    // Act
    session.handleInterim(interim({ transcriptText: text, resultEndTimeMs: 30 }));
    session.handleInterim(interim({ transcriptText: text, resultEndTimeMs: 30, isFinal: true }));

    // Assert
    expect(onSentence).toHaveBeenCalledTimes(2);
    expect(onSentence.mock.calls[1][1]).toBe(true);
    expect(onSentence.mock.calls[1][0]).toBe(text);
  });
});
