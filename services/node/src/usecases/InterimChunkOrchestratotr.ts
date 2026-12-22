import type { IInterfaceOrchestra } from "../ports/interimOrchestra.js";
import type {
  PublishEvent,
  TranscriptPublisherPort,
} from "../ports/transcriptPublisher.js";
import { SentenceLatch } from "./sentenceLatch.js";

type PendingSentence = {
  text: string;
  segmentId: number;
  sessionId: string;
  audioEndAtMs: number | undefined;
};

// A speaker who stops without punctuation (and without a final) would otherwise
// leave the tail unpublished until they talk again.
const DEFAULT_SILENCE_FLUSH_MS = 2000;

export class InterimChunkOrchestrator implements IInterfaceOrchestra {
  private readonly latch = new SentenceLatch();
  private currentSegmentId: number | null = null;
  private sequence = 0;
  private silenceTimer: NodeJS.Timeout | null = null;
  private publisherStarted = false;
  private readonly silenceFlushMs: number;
  private queue: PendingSentence[] = [];
  // Audio time of the previous result: the tail shipped at a segment boundary
  // was heard by the old stream, not by the result that revealed the boundary.
  private lastAudioEndAtMs: number | undefined;
  private draining: Promise<void> = Promise.resolve();

  constructor(
    private readonly publisher: TranscriptPublisherPort,
    private readonly languages: {
      sourceLanguage: string;
      targetLanguage: string;
    } = {
      sourceLanguage: "ko-KR",
      targetLanguage: "en-US",
    },
    options: { silenceFlushMs?: number } = {}
  ) {
    this.silenceFlushMs = options.silenceFlushMs ?? DEFAULT_SILENCE_FLUSH_MS;
  }

  async onSttResult(result: {
    transcript: string;
    isFinal: boolean;
    resultEndTimeMs: number;
    audioEndAtMs?: number;
    segmentId: number;
    sessionId: string;
  }) {
    // Empty transcripts must not touch latch or timer state: they would erase
    // the tail the silence flush is waiting to ship.
    const text = this.normalize(result.transcript);
    if (!text) return;

    const { segmentId, sessionId, audioEndAtMs } = result;

    // Everything up to drain() stays synchronous: callers are fire-and-forget,
    // so an await here would let overlapping results interleave in the latch.

    // Segment boundary (stream rotation): texts from different streams must
    // never be aligned against each other. Ship the tail under the old
    // segment, then forget it.
    if (this.currentSegmentId !== null && segmentId !== this.currentSegmentId) {
      this.enqueue(
        this.latch.flushPending(),
        this.currentSegmentId,
        sessionId,
        this.lastAudioEndAtMs
      );
      this.latch.reset();
    }
    this.currentSegmentId = segmentId;

    this.clearSilenceTimer();
    if (result.isFinal) {
      this.enqueue(
        this.latch.onFinal(text),
        segmentId,
        sessionId,
        audioEndAtMs
      );
    } else {
      this.enqueue(
        this.latch.onInterim(text),
        segmentId,
        sessionId,
        audioEndAtMs
      );
      this.silenceTimer = setTimeout(() => {
        this.silenceTimer = null;
        this.enqueue(
          this.latch.flushPending(),
          segmentId,
          sessionId,
          audioEndAtMs
        );
        void this.drain();
      }, this.silenceFlushMs);
    }
    this.lastAudioEndAtMs = audioEndAtMs;

    await this.drain();
  }

  // Punctuation is kept: it is what marks the sentence boundaries.
  private normalize(text: string) {
    return text.trim().replace(/\s+/g, " ");
  }

  private enqueue(
    sentences: string[],
    segmentId: number,
    sessionId: string,
    audioEndAtMs: number | undefined
  ) {
    for (const text of sentences) {
      this.queue.push({ text, segmentId, sessionId, audioEndAtMs });
    }
  }

  private clearSilenceTimer() {
    if (this.silenceTimer) clearTimeout(this.silenceTimer);
    this.silenceTimer = null;
  }

  // One drain at a time: the Python consumer drops seq<=last, so a sentence
  // overtaken by a later one would be lost.
  private drain(): Promise<void> {
    this.draining = this.draining.then(() => this.publishQueued());
    return this.draining;
  }

  private async ensurePublisher() {
    if (!this.publisherStarted) {
      await this.publisher.start?.();
      this.publisherStarted = true;
    }
  }

  // Must never reject: it is reached from fire-and-forget callers (STT
  // callback, silence timer), where an escaping rejection kills the whole Node
  // process — every live session.
  private async publishQueued() {
    while (this.queue.length > 0) {
      try {
        await this.ensurePublisher();
      } catch (err) {
        // Connection failed: keep the queue intact so the next call retries.
        console.error("interim publish: publisher start failed", err);
        return;
      }

      const sentence = this.queue.shift()!;
      const event: PublishEvent = {
        sessionId: sentence.sessionId,
        segmentId: sentence.segmentId,
        sequence: ++this.sequence,
        sourceLanguage: this.languages.sourceLanguage,
        targetLanguage: this.languages.targetLanguage,
        sampleRateHz: 16000,
        transcriptText: sentence.text,
        createdAt: new Date().toISOString(),
      };
      if (sentence.audioEndAtMs !== undefined) {
        event.audioEndAtMs = sentence.audioEndAtMs;
      }

      try {
        await this.publisher.publish(event);
      } catch (err) {
        console.error("interim publish failed, sentence dropped", err);
      }
    }
  }

  async dispose() {
    // A publish that lands after the buffer stopped is booked as a drop, and
    // the sidecar reads publish_buffer_dropped with no grace period — a normal
    // session teardown would raise a NATS alert. So nothing is flushed here.
    this.clearSilenceTimer();
    await this.publisher.stop?.().catch(() => {});
    console.log("interim orchestra : dispose");
  }
}
