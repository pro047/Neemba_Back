export interface IInterfaceOrchestra {
  onSttResult(result: {
    transcript: string;
    isFinal: boolean;
    resultEndTimeMs: number;
    // Wall-clock ms the result's audio reached the server; absent when unknown.
    audioEndAtMs?: number;
    confidence?: number;
    segmentId: number;
    sessionId: string;
  }): Promise<void>;

  dispose(): Promise<void>;
}
