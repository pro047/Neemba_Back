// No heuristic gate or rate limit here: SentenceLatch needs to see every interim
// where text follows a punctuation mark, which an ending-based gate blocks.
export function createSentenceSession(
  onSentence: (
    text: string,
    isFinal: boolean,
    endTimeMilliseconds: number,
    confidence: number,
    segmentId: number,
    sessionId: string
  ) => void
) {
  const lastTextByKey = new Map<string, string>();

  return {
    handleInterim(p: {
      segmentId: number | undefined;
      sessionId: string;
      transcriptText: string;
      resultEndTimeMs?: number;
      isFinal: boolean;
      confidence?: number;
    }) {
      const segmentId = p.segmentId ?? 0;
      const sessionId = p.sessionId;
      const endTimeMilliseconds = p.resultEndTimeMs ?? 0;
      const confidence = p.confidence ?? 0;
      const isFinal = p.isFinal;
      const text = (p.transcriptText ?? "").trimEnd();
      if (!text) return;

      // endTime stays out of the key: it moves with every interim, so keying on
      // it would let the same text through again and re-arm the silence flush.
      const key = `${sessionId} : ${segmentId}`;
      // A final must always reach the latch: it carries the utterance's last
      // sentence, and Google often sends it with the same key and text as the
      // last interim.
      if (!isFinal && lastTextByKey.get(key) === text) return;
      lastTextByKey.set(key, text);

      onSentence(
        text,
        isFinal,
        endTimeMilliseconds,
        confidence,
        segmentId,
        sessionId
      );
    },
    stop(sessionId?: string) {
      if (sessionId == null) lastTextByKey.clear();
      else {
        for (const k of [...lastTextByKey.keys()])
          if (k.startsWith(`${sessionId}`)) lastTextByKey.delete(k);
      }
    },
  };
}
