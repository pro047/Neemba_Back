import asyncio
import re
import time

from collections import deque
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Protocol

from deepl import TextResult
from src.dto.translationDto import TranslationRequestDto
from src.monitoring import metrics


# --- duplicate re-send guard (handover §7, 8/23 design) -----------------------
# A stalled STT stream makes Google replay an earlier span, and node
# republishes all of it under fresh sequence numbers — which every
# dedup layer downstream keys on, so none of them stop it. The guard cannot ask
# "have we said this before" (preachers repeat themselves, refrains repeat by
# design); it asks whether the stream is walking the published history IN ORDER.
#
# Thresholds are confirmed against the 30-day export by
# scripts/simulate_runtime_dedup.py: the shortest sentence a real re-send
# carried was 12 normalized chars and the weakest true match scored 0.94, so
# both sit one notch inside. Loosening either only widens the false-positive
# surface without dropping one more replayed sentence.
DEDUP_MIN_CHARS = 10
DEDUP_SIM_THRESHOLD = 0.90
DEDUP_LOOKBACK_SEC = 300.0
DEDUP_HISTORY_MAX = 200

# --- DeepL context window (observation-2026-09-20 §4) ------------------------
# Sentences reach DeepL one at a time, and spoken Korean drops the subject when
# an earlier sentence carried it ("조상이요" / "나를 도와줄 수가 없어요" came out as
# "You can't help me."). The session's previous source sentences go along as
# DeepL `context`, which is read but not translated or billed. N=8 was picked
# offline (~/neemba-logs/ab-context): wrong subjects 17 -> 1 on the tuning set,
# 11~12 -> 1 on a hold-out sermon. The window size is DEEPL_CONTEXT_SENTENCES.
CONTEXT_SENTENCES_DEFAULT = 8
# Past this much silence (a hymn, a break) the earlier speech is no longer this
# sentence's context. Also bounds sessions that die without a stop call.
# Same value as the dedup lookback; whether bridging a long gap helps or hurts
# was not measured — the offline windows were continuous speech.
CONTEXT_IDLE_SEC = 300.0

_NON_WORD = re.compile(r'[^0-9A-Za-z가-힣]')


def _normalize(text: str) -> str:
    """Strip everything the recognizer varies between passes (spacing, punctuation)."""
    return _NON_WORD.sub('', text)


def _similar(a: str, b: str) -> bool:
    """difflib ratio against the threshold, with a length prune.

    ratio() is bounded above by 2*min(len)/(len(a)+len(b)), so texts of very
    different length are rejected without running the matcher. This runs inside
    _push_loop, the single task the whole pipeline drains through, so the
    comparison budget per sentence has to stay small.
    """
    la, lb = len(a), len(b)
    if 2 * min(la, lb) < DEDUP_SIM_THRESHOLD * (la + lb):
        return False
    return SequenceMatcher(None, a, b).ratio() >= DEDUP_SIM_THRESHOLD


@dataclass
class DedupState:
    """One session's published-sentence history and its replay cursor."""
    # (absolute index, normalized text, monotonic clock) of published sentences.
    history: deque[tuple[int, str, float]] = field(
        default_factory=lambda: deque(maxlen=DEDUP_HISTORY_MAX))
    next_index: int = 0
    # History position the last match landed on. A replay advances it by one
    # slot per sentence; anything else restarts the run.
    cursor: int | None = None
    # Monotonic clock of the last sentence judged for this session.
    last_seen: float = 0.0


@dataclass
class ContextState:
    """One session's recently translated source sentences, oldest first.

    Kept apart from DedupState on purpose: dedup stores normalized text and
    skips matched sentences, while context needs the raw text of everything
    that was actually said.
    """
    sentences: deque[str]
    last_seen: float = 0.0


@dataclass
class PendingSentence:
    """A source sentence plus the metadata needed to store the pair."""
    source_text: str
    session_id: str
    segment_id: int
    sequence: int
    source_lang: str | None
    target_lang: str | None
    confidence: float
    audio_end_at: float | None = None


class Pusher(Protocol):
    async def push_to_client(
        self,
        push_text: TextResult | list[TextResult],
        sequence: int | None,
        *,
        source_text: str | None = None,
        session_id: str | None = None,
        segment_id: int | None = None,
        source_lang: str | None = None,
        target_lang: str | None = None,
        confidence: float | None = None,
        audio_end_at: float | None = None,
    ): ...


class Translator(Protocol):
    def translate(self, source_text: str,
                  target_language: str,
                  context: str | None = None) -> TextResult | list[TextResult]: ...


class ListenerLangs(Protocol):
    def listening_langs(self, session_id: str) -> list[str]: ...
    async def note_sentence(self, session_id: str, langs: list[str]) -> None: ...


class SentenceSeparator:
    """Translates and pushes sentences. Node decides the boundaries, so one
    message is one sentence: nothing is split, joined or held back here."""

    def __init__(self,
                 translator: Translator,
                 pusher: Pusher,
                 context_sentences: int = CONTEXT_SENTENCES_DEFAULT,
                 listeners: ListenerLangs | None = None,
                 ) -> None:
        self._lock = asyncio.Lock()
        self._tasks: list[asyncio.Task[None]] = []
        self.queue: asyncio.Queue[TranslationRequestDto] = asyncio.Queue(
            maxsize=1000)
        self.sentence_queue: asyncio.Queue[PendingSentence] = asyncio.Queue(
        )
        self.dedup_history: dict[str, DedupState] = {}
        self._context_sentences = context_sentences
        self.context_history: dict[str, ContextState] = {}

        self._start = False
        self._stop = False
        self.lastSentAt = 0.0

        self.pusher = pusher
        self.translator = translator
        # None = legacy path (translate to the segment's own target_lang).
        self._listeners = listeners
        # One lane per (session, lang): a queue plus the task draining it. A
        # stuck DeepL call for one language must not delay another language.
        self._lanes: dict[
            tuple[str, str],
            tuple[asyncio.Queue[tuple[PendingSentence, str | None]],
                  asyncio.Task[None]],
        ] = {}

    async def start(self) -> None:
        async with self._lock:
            if self._start:
                return
            self._start = True
        self._tasks = [
            asyncio.create_task(self._store_text_loop()),
            asyncio.create_task(self._push_loop()),
        ]

    async def stop(self) -> None:
        self._stop = True
        for t in self._tasks:
            if t:
                t.cancel()

        lane_tasks = [task for _, task in self._lanes.values()]
        for t in lane_tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, *lane_tasks, return_exceptions=True)
        self._tasks.clear()
        self._lanes.clear()

    async def offer(self, event: TranslationRequestDto):
        await self.queue.put(event)

    async def _store_text_loop(self) -> None:
        while not self._stop:
            event: TranslationRequestDto = await self.queue.get()
            try:
                text = event.source_text.strip()
                # Nothing but spacing or punctuation: not worth a DeepL call.
                if not _normalize(text):
                    continue
                await self.sentence_queue.put(PendingSentence(
                    source_text=text,
                    session_id=event.session_id,
                    segment_id=event.segment_id,
                    sequence=event.sequence,
                    source_lang=event.source_lang,
                    target_lang=event.target_lang,
                    confidence=event.confidence,
                    audio_end_at=event.audio_end_at,
                ))
                # Depth is sampled at both ends of the queue — here (arrival)
                # and in _push_loop (drain). Only the producer side shows a
                # burst that the single push task cannot keep up with.
                metrics.set_sentence_queue_depth(self.sentence_queue.qsize())
            finally:
                self.queue.task_done()

    def _is_replayed(self, item: PendingSentence) -> bool:
        """Decide, on arrival, whether this sentence is a machine replay.

            short sentence            -> publish (indistinguishable from speech)
            no match in history       -> publish, record, run reset
            match at position j       -> publish, cursor = j
            match at cursor + 1       -> DROP, cursor advances
            match, cursor not contiguous -> publish, run restarts at j

        A dropped or matched sentence is never recorded: history holds
        originals only, so a replay lines up against the span it copied instead
        of against an earlier copy of itself. That is also why the FIRST
        sentence of a replayed block gets through — one repeat is not evidence,
        and catching it would need node's stall signal in the NATS payload.
        """
        norm = _normalize(item.source_text)
        if len(norm) < DEDUP_MIN_CHARS:
            return False

        now = time.monotonic()
        # close_session cannot be the only reclaim path: it pops the history
        # while the session's last sentences may still be queued, and those
        # reach this method afterwards and recreate the entry. Sessions
        # that die without a stop call (publisher gone, crash) never pop at all.
        # Anything idle past the lookback can no longer match, so dropping it
        # costs no detection.
        for tracked_id, tracked in list(self.dedup_history.items()):
            if (tracked_id != item.session_id
                    and now - tracked.last_seen > DEDUP_LOOKBACK_SEC):
                del self.dedup_history[tracked_id]

        state = self.dedup_history.setdefault(item.session_id, DedupState())
        state.last_seen = now
        while state.history and now - state.history[0][2] > DEDUP_LOOKBACK_SEC:
            state.history.popleft()

        match: int | None = None
        for index, prev_norm, _ in reversed(state.history):
            if not _similar(prev_norm, norm):
                continue
            if match is None:
                # Scanning newest first: a replay's original is the most recent
                # match, since a matched sentence is never recorded and so the
                # history keeps only the first utterance of anything repeated.
                match = index
            if state.cursor is not None and index == state.cursor + 1:
                # Continuing the run beats a nearer coincidence.
                match = index
                break

        if match is None:
            state.history.append((state.next_index, norm, now))
            state.next_index += 1
            state.cursor = None
            return False

        replayed = state.cursor is not None and match == state.cursor + 1
        state.cursor = match
        return replayed

    def _context_for(self, session_id: str) -> str | None:
        """The session's previous sentences as one string, or None."""
        if self._context_sentences <= 0:
            return None
        now = time.monotonic()
        for tracked_id, tracked in list(self.context_history.items()):
            if now - tracked.last_seen > CONTEXT_IDLE_SEC:
                del self.context_history[tracked_id]
        state = self.context_history.get(session_id)
        if state is None or not state.sentences:
            return None
        return ' '.join(state.sentences)

    def _remember(self, session_id: str, source_text: str) -> None:
        if self._context_sentences <= 0:
            return
        state = self.context_history.get(session_id)
        if state is None:
            state = ContextState(deque(maxlen=self._context_sentences))
            self.context_history[session_id] = state
        state.sentences.append(source_text.strip())
        state.last_seen = time.monotonic()

    async def _push_loop(self) -> None:
        while not self._stop:
            item = await self.sentence_queue.get()
            metrics.set_sentence_queue_depth(self.sentence_queue.qsize())
            # Which loss to count if this sentence raises; updated as the
            # stages pass. Before translation no single language is at stake.
            record_loss = metrics.record_push_failed
            lost_lang = metrics.ALL_LANGS
            try:
                # Judged at the single outlet, before translate, so a dropped
                # sentence costs no DeepL call either.
                if self._is_replayed(item):
                    metrics.record_duplicate_dropped(item.session_id)
                    # The only record a dropped sentence leaves: nothing reaches
                    # the DB or the screen, so a false positive is undebuggable
                    # without the text.
                    print(f'separator: duplicate re-send dropped '
                          f'(session={item.session_id} seq={item.sequence}): '
                          f'{item.source_text[:40]!r}')
                    continue
                if self._listeners is not None:
                    await self._fan_out(item)
                    continue
                # Translate to the segment's requested target language
                # (falls back to en-US); recorded as the pair's target_lang.
                target_language = item.target_lang or 'en-US'
                context = self._context_for(item.session_id)
                started = time.perf_counter()
                record_loss = metrics.record_translate_failed
                lost_lang = target_language
                try:
                    translated = self.translator.translate(
                        item.source_text, target_language=target_language,
                        context=context)
                finally:
                    # Remembered even when DeepL failed: the sentence was still
                    # spoken, and the next one may lean on it.
                    self._remember(item.session_id, item.source_text)
                    # Timed in a finally so a failed round trip still lands in
                    # the histogram: translate() is synchronous, so a DeepL
                    # timeout is the longest the event loop ever stalls — the
                    # exact tail this metric exists to expose.
                    metrics.observe_translate_duration(
                        time.perf_counter() - started)
                record_loss = metrics.record_push_failed
                await self.pusher.push_to_client(
                    translated,
                    item.sequence,
                    source_text=item.source_text,
                    session_id=item.session_id,
                    segment_id=item.segment_id,
                    source_lang=item.source_lang,
                    target_lang=target_language,
                    confidence=item.confidence,
                    audio_end_at=item.audio_end_at,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # One failed translation must not kill the pipeline task; the
                # sentence is logged and dropped (retry policy is a follow-up).
                record_loss(item.session_id, lost_lang)
                print(
                    f'separator: translate/push failed, sentence dropped '
                    f'(session={item.session_id} seq={item.sequence}): {exc!r}')
            finally:
                self.sentence_queue.task_done()

    async def _fan_out(self, item: PendingSentence) -> None:
        """Hand one sentence to every language somebody is listening in."""
        listeners = self._listeners
        assert listeners is not None
        langs = listeners.listening_langs(item.session_id)
        context = self._context_for(item.session_id)
        # Remembered before translating: the context is source text, so the
        # result is the same whether or not any lane succeeds.
        self._remember(item.session_id, item.source_text)
        await listeners.note_sentence(item.session_id, langs)
        for lang in langs:
            self._enqueue_lane(item, lang, context)

    def _enqueue_lane(self, item: PendingSentence, lang: str,
                      context: str | None) -> None:
        key = (item.session_id, lang)
        lane = self._lanes.get(key)
        if lane is None:
            q: asyncio.Queue[tuple[PendingSentence, str | None]] = asyncio.Queue()
            lane = (q, asyncio.create_task(self._lane_worker(key, q)))
            self._lanes[key] = lane
        lane[0].put_nowait((item, context))

    async def _lane_worker(
        self, key: tuple[str, str],
        q: 'asyncio.Queue[tuple[PendingSentence, str | None]]',
    ) -> None:
        while True:
            # No await between the emptiness check and the deletion: a sentence
            # enqueued after this point finds no lane and starts a new one.
            if q.empty():
                self._lanes.pop(key, None)
                return
            item, context = q.get_nowait()
            await self._translate_and_push(item, key[1], context)

    async def _translate_and_push(self, item: PendingSentence, lang: str,
                                  context: str | None) -> None:
        started = time.perf_counter()
        record_loss = metrics.record_translate_failed
        try:
            try:
                # DeepL's client is synchronous; run it in a thread so a slow
                # language blocks neither the loop nor the other lanes.
                translated = await asyncio.to_thread(
                    self.translator.translate, item.source_text,
                    target_language=lang, context=context)
            finally:
                metrics.observe_translate_duration(
                    time.perf_counter() - started)
            record_loss = metrics.record_push_failed
            await self.pusher.push_to_client(
                translated,
                item.sequence,
                source_text=item.source_text,
                session_id=item.session_id,
                segment_id=item.segment_id,
                source_lang=item.source_lang,
                target_lang=lang,
                confidence=item.confidence,
                audio_end_at=item.audio_end_at,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            record_loss(item.session_id, lang)
            print(
                f'separator: translate/push failed, sentence dropped '
                f'(session={item.session_id} seq={item.sequence} lang={lang}): '
                f'{exc!r}')

    async def close_session(self, session_id: str) -> None:
        """Drop the dedup and context history of a stopped session.

        Called from /internal/sessions/stop. Sentences already queued are still
        translated and pushed.
        """
        # Reclaims the history immediately in the normal path; the idle sweep in
        # _is_replayed is what actually bounds it, because a still-queued
        # sentence can recreate this entry after the pop. Segment rotation must
        # NOT clear it — the history is per session, and the replay that
        # motivated all this crossed a rotation boundary.
        self.dedup_history.pop(session_id, None)
        # Same race as above; the idle sweep in _context_for bounds it.
        self.context_history.pop(session_id, None)
