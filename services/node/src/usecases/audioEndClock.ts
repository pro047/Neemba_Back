// Turns STT audio offsets into wall-clock times. Offsets restart at 0 on every
// STT stream, so each segment keeps its own start: a late result from a rotated
// stream is still measured against the stream that heard it.

// Wall-clock ms at which the audio at `resultEndTimeMs` (offset from the
// stream's first audio) reached the server. Assumes real-time audio; capped at
// `nowMs` because audio cannot arrive in the future (burst catch-up).
// Returns undefined when the stream start is unknown or the offset is not > 0
// (googleSttV2 maps a missing offset to 0).
export function toAudioEndAtMs(
  streamFirstAudioAtMs: number | undefined,
  resultEndTimeMs: number,
  nowMs: number
): number | undefined {
  if (streamFirstAudioAtMs === undefined || !(resultEndTimeMs > 0)) {
    return undefined;
  }
  return Math.min(streamFirstAudioAtMs + resultEndTimeMs, nowMs);
}

export class SegmentAudioClock {
  private readonly startBySegment = new Map<number, number>();

  constructor(
    private readonly now: () => number = () => Date.now(),
    private readonly keepSegments = 4
  ) {}

  // Called on every audio write; only the first one per segment counts.
  markFirstAudio(segmentId: number): void {
    if (this.startBySegment.has(segmentId)) return;
    this.startBySegment.set(segmentId, this.now());
    for (const oldest of this.startBySegment.keys()) {
      if (this.startBySegment.size <= this.keepSegments) break;
      this.startBySegment.delete(oldest);
    }
  }

  audioEndAtMs(segmentId: number, resultEndTimeMs: number): number | undefined {
    return toAudioEndAtMs(
      this.startBySegment.get(segmentId),
      resultEndTimeMs,
      this.now()
    );
  }
}
