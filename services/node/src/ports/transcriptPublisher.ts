export type PublishEvent = {
  sessionId: string;
  segmentId: number;
  sequence: number;
  confidence?: number;
  transcriptText: string;
  sourceLanguage: string;
  targetLanguage: string;
  sampleRateHz: number;
  createdAt: string;
  // Epoch ms the sentence's audio reached the server; the key is omitted when
  // unknown. The python hub measures delivery latency from it.
  audioEndAtMs?: number;
};

export interface TranscriptPublisherPort {
  start?(): Promise<void>;
  stop?(): Promise<void>;
  publish(message: PublishEvent): Promise<void>;
}
