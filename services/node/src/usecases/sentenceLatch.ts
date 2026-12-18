// Decides sentence boundaries on STT results. Pure on purpose (no timers, no
// I/O): the orchestrator owns when to call it.

// Boundary = a run of [.?!] followed by whitespace and then a non-space char.
// Commas are never boundaries. "3.16" is not a boundary (no whitespace after).
// A period at the very end of an interim is not trusted either: the recognizer
// often takes it back once more speech arrives.
//
// Prayer endings (-옵소서·-옵나이다·-옵니다) also close a sentence when another
// word follows: the recognizer drops the period after about 1 in 4 of them,
// which leaves a whole prayer pending until the final. Zero-width, so the
// sentence is cut right after the ending. Vocatives (-시여) and the bare
// -소서·-나이다 forms are left out: they show up mid-sentence in sermon quotes.
const PRAYER_ENDING = "(?<=(?:옵소서|옵나이다|옵니다))(?=\\s+\\S)";
export const INTERIM_BOUNDARY = new RegExp(`[.?!]+(?=\\s+\\S)|${PRAYER_ENDING}`, "g");
// In a final, a run of [.?!] at the end of text also closes a sentence.
export const FINAL_BOUNDARY = new RegExp(`[.?!]+(?=\\s|$)|${PRAYER_ENDING}`, "g");

const LETTER = /[\p{L}\p{N}]/u;
// How much of the confirmed tail is searched for, and how far from its old
// position it may land, when the recognizer rewrites text already confirmed.
const ANCHOR_LENGTH = 4;
const ANCHOR_MAX_DRIFT = 4;

// Letters of `text` only, plus for each of them where it ends in `text`.
function lettersOf(text: string) {
  let letters = "";
  const ends: number[] = [];
  let offset = 0;
  for (const char of text) {
    offset += char.length;
    if (!LETTER.test(char)) continue;
    letters += char;
    for (let i = 0; i < char.length; i++) ends.push(offset);
  }
  return { letters, ends };
}

export class SentenceLatch {
  // Letters (no spaces, no punctuation) already emitted in this utterance.
  // Punctuation flickers between interims, so positions must not depend on it.
  private committed = "";
  private lastInterim = "";

  /** Sentences newly confirmed by this interim. Never re-emits a confirmed span. */
  onInterim(text: string): string[] {
    this.lastInterim = text;
    const rest = text.slice(this.alignStart(text));
    return this.cut(rest, INTERIM_BOUNDARY).sentences;
  }

  /** Remaining text after the last confirmed span, split at FINAL_BOUNDARY,
   *  plus any unpunctuated tail. Resets the utterance afterwards. */
  onFinal(text: string): string[] {
    const rest = text.slice(this.alignStart(text));
    const { sentences, tail } = this.cut(rest, FINAL_BOUNDARY);
    this.emit(tail, sentences);
    this.reset();
    return sentences;
  }

  /** Uncommitted tail of the last interim as at most one sentence, then marks it
   *  confirmed. Does NOT reset: a continuing interim starts after it. */
  flushPending(): string[] {
    const sentences: string[] = [];
    if (this.lastInterim) {
      this.emit(
        this.lastInterim.slice(this.alignStart(this.lastInterim)),
        sentences
      );
    }
    return sentences;
  }

  /** Forget the utterance (segment change). */
  reset(): void {
    this.committed = "";
    this.lastInterim = "";
  }

  private cut(text: string, boundary: RegExp) {
    const sentences: string[] = [];
    let from = 0;
    for (const match of text.matchAll(boundary)) {
      const to = match.index + match[0].length;
      this.emit(text.slice(from, to), sentences);
      from = to;
    }
    return { sentences, tail: text.slice(from) };
  }

  private emit(piece: string, out: string[]): void {
    // Committed even when nothing is published: the position still advances.
    this.committed += lettersOf(piece).letters;
    const sentence = piece
      .replace(/^[\s.,?!…]+/, "")
      .replace(/\s+([.?!])/g, "$1")
      .trim();
    if (LETTER.test(sentence)) out.push(sentence);
  }

  // Index in `text` where the unconfirmed part begins.
  private alignStart(text: string): number {
    if (!this.committed) return 0;
    const { letters, ends } = lettersOf(text);
    const length = this.committed.length;
    let cut: number | null = null;

    if (letters.startsWith(this.committed)) {
      cut = length;
    } else {
      // The front was rewritten: find where the confirmed tail ended up.
      const anchor = this.committed.slice(-ANCHOR_LENGTH);
      for (
        let at = letters.indexOf(anchor);
        at !== -1;
        at = letters.indexOf(anchor, at + 1)
      ) {
        const end = at + anchor.length;
        const drift = Math.abs(end - length);
        if (drift > ANCHOR_MAX_DRIFT) continue;
        if (cut === null || drift < Math.abs(cut - length)) cut = end;
      }
      if (cut === null && letters && letters[0] !== this.committed[0]) {
        // Nothing in common: a new utterance that no final announced. Treating
        // it as a continuation would swallow its beginning.
        this.committed = "";
        return 0;
      }
    }

    // A shrunken interim has nothing unconfirmed; keep `committed` intact so it
    // is not re-emitted when the text grows back.
    const position = Math.min(cut ?? length, letters.length);
    return position === 0 ? 0 : ends[position - 1]!;
  }
}
