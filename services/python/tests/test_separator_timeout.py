"""No timeout wait + session-stop cleanup for the sentence separator.

Before sentence-boundary-latch an unfinished sentence (no closing ending or
punctuation) sat in a buffer until a 2s sweeper force-flushed it. Node now owns
the 2s silence flush, so the separator must push every message at once — a
second wait here would stack on node's and delay the speaker's last words.
A stopped session must still release its per-session state (audit M4), now
only the dedup and context histories.
"""
from src.separator.kss_separator import SentenceSeparator
from tests.test_separator_dedup import A, B
from tests.test_separator_pipeline import FakePusher, eventually, make_separator
from tests.test_separator_segments import dto


async def test_unfinished_text_is_pushed_without_a_timeout_wait():
    # Arrange
    pusher = FakePusher()
    separator = make_separator(pusher=pusher)
    await separator.start()
    try:
        # Act: no closing ending and no punctuation.
        await separator.offer(dto('타임아웃 미완성 문장', segment_id=1, sequence=1))

        # Assert: well inside the old 2s sweeper window.
        assert await eventually(
            lambda: pusher.sources() == ['타임아웃 미완성 문장'], timeout=0.5)
    finally:
        await separator.stop()


async def test_consecutive_unfinished_texts_each_push_once_in_order():
    # Arrange
    pusher = FakePusher()
    separator = make_separator(pusher=pusher)
    await separator.start()
    try:
        # Act
        await separator.offer(dto('첫 미완성', segment_id=1, sequence=1))
        await separator.offer(dto('둘째 미완성', segment_id=1, sequence=2))

        # Assert: two messages, two pushes — never merged into one.
        assert await eventually(lambda: len(pusher.pushed) == 2, timeout=1.0)
        assert pusher.sources() == ['첫 미완성', '둘째 미완성']
    finally:
        await separator.stop()


async def test_closed_sentences_still_push_immediately():
    # Arrange
    pusher = FakePusher()
    separator = make_separator(pusher=pusher)
    await separator.start()
    try:
        # Act
        await separator.offer(dto('바로 나갑니다.', segment_id=1, sequence=1))

        # Assert
        assert await eventually(
            lambda: pusher.sources() == ['바로 나갑니다.'], timeout=0.5)
    finally:
        await separator.stop()


async def test_close_session_pushes_nothing_and_clears_only_that_session():
    # Arrange
    pusher = FakePusher()
    separator: SentenceSeparator = make_separator(pusher=pusher)
    await separator.start()
    try:
        await separator.offer(
            dto(A, segment_id=1, sequence=1, session_id='session-stop'))
        await separator.offer(
            dto(B, segment_id=1, sequence=1, session_id='session-live'))
        assert await eventually(lambda: len(pusher.pushed) == 2)

        # Act
        await separator.close_session('session-stop')
        await eventually(lambda: False, timeout=0.2)

        # Assert: no tail to flush any more, and the other session is intact.
        assert pusher.sources() == [A, B]
        assert 'session-stop' not in separator.context_history
        assert 'session-stop' not in separator.dedup_history
        assert 'session-live' in separator.context_history
        assert 'session-live' in separator.dedup_history
    finally:
        await separator.stop()
