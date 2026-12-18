import { describe, expect, it } from "vitest";
import {
  FINAL_BOUNDARY,
  INTERIM_BOUNDARY,
  SentenceLatch,
} from "../src/usecases/sentenceLatch.js";

// Pure latch suite (sentence-boundary-latch DESIGN §3-1 / §5-1 AC-1..AC-9).
// The latch decides sentence boundaries on the node side: an interim confirms
// a sentence only when a [.?!] run is followed by whitespace and more text,
// and a confirmed span is never emitted twice within one utterance.

describe("SentenceLatch — boundary confirmation on interims", () => {
  // AC-1
  it("AC-1: 마침표 뒤에 글자가 이어지면 그 앞 문장 하나만 확정해야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const beforeBoundary = latch.onInterim("감사는 신앙의 열매입니다");
    const afterBoundary = latch.onInterim("감사는 신앙의 열매입니다. 여러분");

    // Assert
    expect(beforeBoundary).toEqual([]);
    expect(afterBoundary).toEqual(["감사는 신앙의 열매입니다."]);
  });

  // AC-2
  it("AC-2: 확정 뒤 마침표가 사라졌다가 다시 나타나도 같은 문장을 다시 내보내지 않아야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    latch.onInterim("감사는 신앙의 열매입니다");
    latch.onInterim("감사는 신앙의 열매입니다. 여러분");

    // Act
    const periodGone = latch.onInterim("감사는 신앙의 열매입니다 여러분 오늘");
    const periodBack = latch.onInterim("감사는 신앙의 열매입니다. 여러분 오늘 말씀");

    // Assert
    expect(periodGone).toEqual([]);
    expect(periodBack).toEqual([]);
  });

  // AC-3
  it("AC-3: interim 끝에만 마침표가 있으면 문장을 확정하지 않아야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onInterim("말씀을 전합니다 성도들에게.");

    // Assert
    expect(out).toEqual([]);
  });

  // AC-6
  it("AC-6: 소수점과 쉼표는 경계가 아니어야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onInterim("요한복음 3.16 말씀입니다, 하나님이");

    // Assert
    expect(out).toEqual([]);
  });

  // AC-6
  it("AC-6: 물음표·느낌표 뒤에 글자가 이어지면 각각 문장으로 확정해야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onInterim("누구입니까? 바로 여러분! 그렇습니다");

    // Assert
    expect(out).toEqual(["누구입니까?", "바로 여러분!"]);
  });

  it("같은 interim 이 두 번 오면 두 번째는 아무것도 내보내지 않아야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    latch.onInterim("첫째 문장입니다. 둘째");

    // Act
    const repeated = latch.onInterim("첫째 문장입니다. 둘째");

    // Assert
    expect(repeated).toEqual([]);
  });

  it("연속 구두점(?!) 뒤에 글자가 이어지면 구두점 묶음까지 한 문장으로 확정해야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onInterim("정말입니까?! 네 그렇습니다");

    // Assert
    expect(out).toEqual(["정말입니까?!"]);
  });
});

describe("SentenceLatch — finals", () => {
  // AC-4
  it("AC-4: final 은 확정 위치 뒤 남은 부분을 끝 구두점까지 포함해 모두 문장으로 내보내야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    const first = latch.onInterim("첫째 문장입니다. 둘째");

    // Act
    const finalOut = latch.onFinal("첫째 문장입니다. 둘째 문장이죠? 셋째 문장! 넷째");

    // Assert
    expect(first).toEqual(["첫째 문장입니다."]);
    expect(finalOut).toEqual(["둘째 문장이죠?", "셋째 문장!", "넷째"]);
  });

  // AC-4
  it("AC-4: final 뒤에는 발화가 리셋되어 같은 첫 문장이 다시 확정되어야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    latch.onInterim("첫째 문장입니다. 둘째");
    latch.onFinal("첫째 문장입니다. 둘째 문장이죠? 셋째 문장! 넷째");

    // Act
    const nextUtterance = latch.onInterim("첫째 문장입니다. 다음");

    // Assert
    expect(nextUtterance).toEqual(["첫째 문장입니다."]);
  });

  // AC-5
  it("AC-5: 구두점만 남은 조각은 내보내지 않고, 구두점 앞 공백은 지워야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const interimOut = latch.onInterim("아멘. . 그리고");
    const finalOut = latch.onFinal("아멘. . 그리고 .");

    // Assert
    expect(interimOut).toEqual(["아멘."]);
    expect(finalOut).toEqual(["그리고."]);
  });

  // AC-5
  it("AC-5: 공백뿐이거나 구두점뿐인 final 은 아무것도 내보내지 않아야 한다", () => {
    // Arrange
    const blankLatch = new SentenceLatch();
    const punctLatch = new SentenceLatch();

    // Act
    const blank = blankLatch.onFinal("  ");
    const punctOnly = punctLatch.onFinal(". ?");

    // Assert
    expect(blank).toEqual([]);
    expect(punctOnly).toEqual([]);
  });

  // AC-8
  it.each([
    ["같은 길이 고쳐 쓰기", "감사는 신앙에 열매입니다. 여러분 안녕하세요."],
    ["한 글자 짧은 고쳐 쓰기", "감사는 신앙 열매입니다. 여러분 안녕하세요."],
    ["한 글자 긴 고쳐 쓰기", "감사들은 신앙의 열매입니다. 여러분 안녕하세요."],
  ])(
    "AC-8: final 이 확정된 앞부분을 다르게 써도(%s) 확정 위치 뒤 남은 부분만 내보내야 한다",
    (_label, finalText) => {
      // Arrange
      const latch = new SentenceLatch();
      latch.onInterim("감사는 신앙의 열매입니다. 여러분");

      // Act
      const out = latch.onFinal(finalText);

      // Assert
      expect(out).toEqual(["여러분 안녕하세요."]);
    }
  );

  it("앞선 interim 없이 온 final 은 문장 전부를 내보내야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onFinal("하나입니다. 둘입니다");

    // Assert
    expect(out).toEqual(["하나입니다.", "둘입니다"]);
  });
});

describe("SentenceLatch — silence flush", () => {
  // AC-7
  it("AC-7: flushPending 은 미확정 꼬리를 한 문장으로 내보내고 두 번째 호출은 비어 있어야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    latch.onInterim("기도하겠습니다 하나님");

    // Act
    const firstFlush = latch.flushPending();
    const secondFlush = latch.flushPending();

    // Assert
    expect(firstFlush).toEqual(["기도하겠습니다 하나님"]);
    expect(secondFlush).toEqual([]);
  });

  // AC-7
  it("AC-7: 침묵 발행 뒤 같은 발화가 이어지면 새로 붙은 부분만 새 문장이 되어야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    latch.onInterim("기도하겠습니다 하나님");
    latch.flushPending();

    // Act
    const out = latch.onInterim("기도하겠습니다 하나님 아버지 감사합니다. 오늘");

    // Assert
    expect(out).toEqual(["아버지 감사합니다."]);
  });

  it("interim 이 한 번도 없으면 flushPending 은 아무것도 내보내지 않아야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.flushPending();

    // Assert
    expect(out).toEqual([]);
  });

  it("침묵 발행 뒤 final 이 같은 앞부분을 담고 오면 새로 붙은 부분만 내보내야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    latch.onInterim("기도하겠습니다 하나님");
    latch.flushPending();

    // Act
    const out = latch.onFinal("기도하겠습니다 하나님 아버지.");

    // Assert
    expect(out).toEqual(["아버지."]);
  });
});

describe("SentenceLatch — alignment and reset", () => {
  // AC-9
  it("AC-9: final 없이 공통 앞부분이 없는 interim 이 오면 새 발화로 보고 누락 없이 확정해야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    latch.onInterim("감사는 신앙의 열매입니다. 여러분");

    // Act
    const out = latch.onInterim("오늘 본문은 요한복음입니다. 함께");

    // Assert
    expect(out).toEqual(["오늘 본문은 요한복음입니다."]);
  });

  // AC-9
  it("AC-9: interim 이 확정 위치보다 짧아졌다가 다시 자라도 확정된 문장을 다시 내보내지 않아야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    latch.onInterim("감사는 신앙의 열매입니다. 여러분");
    latch.onInterim("감사는 신앙의");

    // Act
    const out = latch.onInterim(
      "감사는 신앙의 열매입니다. 여러분 오늘도 기쁩니다. 그리고"
    );

    // Assert
    expect(out).toEqual(["여러분 오늘도 기쁩니다."]);
  });

  it("reset 뒤에는 같은 interim 의 문장을 처음부터 다시 확정해야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    latch.onInterim("가나다입니다. 라마");

    // Act
    latch.reset();
    const out = latch.onInterim("가나다입니다. 라마");

    // Assert
    expect(out).toEqual(["가나다입니다."]);
  });

  it("reset 뒤 flushPending 은 이전 interim 꼬리를 내보내지 않아야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    latch.onInterim("세그먼트가 바뀌기 전 꼬리");

    // Act
    const firstFlush = latch.flushPending();
    latch.reset();
    const afterReset = latch.flushPending();

    // Assert
    expect(firstFlush).toEqual(["세그먼트가 바뀌기 전 꼬리"]);
    expect(afterReset).toEqual([]);
  });
});

describe("SentenceLatch — prayer endings without a period", () => {
  it("interim 에서 -옵소서 뒤에 다음 말이 이어지면 마침표가 없어도 그 앞 문장을 확정해야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onInterim("내가 되게 하여 주옵소서 그리하여 우리");

    // Assert
    expect(out).toEqual(["내가 되게 하여 주옵소서"]);
  });

  it("-옵나이다·-옵니다 뒤에 다음 말이 이어져도 문장을 확정해야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onInterim(
      "예수님의 이름으로 기도하옵나이다 아멘 영원히 있사옵니다 아멘"
    );

    // Assert
    expect(out).toEqual(["예수님의 이름으로 기도하옵나이다", "아멘 영원히 있사옵니다"]);
  });

  it("interim 끝에 온 -옵소서 는 확정하지 않아야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onInterim("내가 되게 하여 주옵소서");

    // Assert
    expect(out).toEqual([]);
  });

  it("-옵소서 뒤에 마침표가 있으면 한 번만 확정하고 마침표를 포함해야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onInterim("도와주옵소서. 감사합니다");

    // Assert
    expect(out).toEqual(["도와주옵소서."]);
  });

  it("어미 글자 뒤에 다른 글자가 붙은 어절은 경계가 아니어야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onInterim("주옵소서라고 기도하옵니다만 오늘은");

    // Assert
    expect(out).toEqual([]);
  });

  it("-시여·-소서·-나이다 는 경계가 아니어야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onInterim(
      "아버지 하나님이시여 은혜를 베푸소서 우리가 원하나이다 하잖아요 그래서"
    );

    // Assert
    expect(out).toEqual([]);
  });

  it("final 안의 부호 없는 -옵소서 도 문장 경계가 되어야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();

    // Act
    const out = latch.onFinal("되게 하여 주옵소서 감사드리며 기도하옵나이다 아멘.");

    // Assert
    expect(out).toEqual(["되게 하여 주옵소서", "감사드리며 기도하옵나이다", "아멘."]);
  });

  it("-옵소서 로 확정된 뒤 같은 interim 이 자라도 그 문장을 다시 내보내지 않아야 한다", () => {
    // Arrange
    const latch = new SentenceLatch();
    latch.onInterim("되게 하여 주옵소서 그리하여");

    // Act
    const out = latch.onInterim("되게 하여 주옵소서 그리하여 우리가 살게 하옵소서 감사");

    // Assert
    expect(out).toEqual(["그리하여 우리가 살게 하옵소서"]);
  });
});

describe("boundary regexes", () => {
  it("INTERIM_BOUNDARY 는 공백과 글자가 뒤따르는 구두점만 잡아야 한다", () => {
    // Arrange
    const text = "요한복음 3.16 말씀입니다. 하나님이, 끝입니다.";

    // Act
    const matches = text.match(INTERIM_BOUNDARY);

    // Assert: only the period after 말씀입니다 — not 3.16, the comma, or the end.
    expect(matches).toEqual(["."]);
  });

  it("FINAL_BOUNDARY 는 글 끝의 구두점도 잡아야 한다", () => {
    // Arrange
    const text = "요한복음 3.16 말씀입니다. 끝입니다?!";

    // Act
    const matches = text.match(FINAL_BOUNDARY);

    // Assert
    expect(matches).toEqual([".", "?!"]);
  });
});
