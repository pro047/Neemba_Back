"""P0 #2 (Python side): segment rotation must not lose or merge text.

Before sentence-boundary-latch the separator buffered each segment's
unfinished sentence and force-flushed it when a new segment appeared. Node now
confirms sentences and flushes the old segment's tail itself, so the separator
keeps no per-segment buffer: every message is pushed as-is, in arrival order,
under its own segment — a rotation has nothing left to orphan.
"""
from src.dto.translationDto import TranslationRequestDto
from tests.test_separator_pipeline import eventually, make_separator


def dto(text: str, segment_id: int, sequence: int,
        session_id: str = 'session-1') -> TranslationRequestDto:
    return TranslationRequestDto(
        session_id, segment_id, sequence, text, 'en-US', 'ko-KR', 0.9)


class SegmentRecordingPusher:
    def __init__(self) -> None:
        self.pushed: list[tuple[str | None, str | None, int | None]] = []

    async def push_to_client(self, push_text, sequence, *, source_text=None,
                             session_id=None, segment_id=None, source_lang=None,
                             target_lang=None, confidence=None,
                             audio_end_at=None):
        self.pushed.append((source_text, session_id, segment_id))


async def test_rotation_pushes_each_segment_message_as_is_in_order():
    # Arrange
    pusher = SegmentRecordingPusher()
    separator = make_separator(pusher=pusher)
    await separator.start()
    try:
        # Act: an unfinished tail (node's segment flush) then the new segment.
        await separator.offer(dto('미완성 문장', segment_id=1, sequence=1))
        pushed_before_rotation = await eventually(
            lambda: len(pusher.pushed) == 1, timeout=1.0)
        await separator.offer(dto('새 세그먼트 문장입니다.', segment_id=2, sequence=2))

        # Assert: the tail did not wait for the rotation, and nothing merged.
        assert pushed_before_rotation
        assert await eventually(lambda: len(pusher.pushed) == 2)
        assert pusher.pushed == [
            ('미완성 문장', 'session-1', 1),
            ('새 세그먼트 문장입니다.', 'session-1', 2),
        ]
    finally:
        await separator.stop()


async def test_other_sessions_are_untouched_by_segment_rotation():
    # Arrange
    pusher = SegmentRecordingPusher()
    separator = make_separator(pusher=pusher)
    await separator.start()
    try:
        # Act
        await separator.offer(
            dto('세션 A 미완성', segment_id=1, sequence=1, session_id='session-A'))
        await separator.offer(
            dto('세션 B 문장입니다.', segment_id=2, sequence=1, session_id='session-B'))

        # Assert: each message keeps its own session and segment.
        assert await eventually(lambda: len(pusher.pushed) == 2, timeout=1.0)
        assert pusher.pushed == [
            ('세션 A 미완성', 'session-A', 1),
            ('세션 B 문장입니다.', 'session-B', 2),
        ]
    finally:
        await separator.stop()
