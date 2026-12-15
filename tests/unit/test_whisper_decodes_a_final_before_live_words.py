"""Whisper decodes a final before live words, and drops live words nobody waits for.

What broke (live 2026-12-14 08:46 IST, build #49): a phone streamed a 3.5 s
utterance to this desktop's Whisper.  It was shown one live decode, at 1.0 s,
and nothing more until its final 4.8 s later.  The worker answers one request
at a time and took them in whatever order its lock handed out, so a final could
wait behind another stream's live decodes; to keep Whisper free for the final,
live decodes were spaced out by their own cost (c9eb2fc0b), which is what
starved the phone of live words.

Owner 2026-12-14: "spacing shd not be always , we just queue and prioritise
the segment cancelling old when final segment arrives".

The rule, at the one entry every STT request goes through (_stt_call):
  * one request is answered at a time, as the worker does;
  * a request whose words someone waits for (a final, an upload, a language
    detect) is answered before any live decode that is waiting, in the order
    asked;
  * a live decode still waiting when its utterance's final is asked is never
    decoded: the final holds the same audio and more.
"""
import asyncio
import io
import json
import os
import sys
import threading
import time
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.audio import hearing_record  # noqa: E402
from integrations.service_tools import whisper_tool as wt  # noqa: E402
from tests.unit.test_the_desktop_mic_stream_stays_alive import (  # noqa: E402
    FINAL, SAID, VOICE, _frames, _PacedSocket, _serve)

BUSY = 'busy.wav'
FOREIGN = 'foreign_live.wav'


class _Worker:
    """The STT worker, stood in for: one request at a time, as the real one
    answers, in the order they reach it.  The request for BUSY holds it until
    the test lets go, so the others wait as they do behind a long decode."""

    def __init__(self):
        self.vram_budget = self.run_mode = None
        self.order, self.kinds = [], []
        self._one = threading.Lock()
        self.busy, self.let_go = threading.Event(), threading.Event()
        self.breaks_next = False
        self.holds = lambda req: req.get('audio_path') == BUSY
        self.final_text = SAID

    def asked(self):
        """What reached the worker, in order: each request's kind, and
        'foreign' for another stream's live decode."""
        return ['foreign' if path == FOREIGN else kind
                for path, kind in zip(self.order, self.kinds)]

    def is_alive(self):
        return True

    def stop(self):
        pass

    def call(self, req):
        with self._one:
            if self.breaks_next:
                self.breaks_next = False
                raise RuntimeError('the worker pipe closed')
            self.order.append(req.get('audio_path'))
            self.kinds.append(req.get('closed', req.get('op')))
            if self.holds(req):
                self.holds = lambda req: False
                self.busy.set()
                self.let_go.wait(10)
            text = SAID if req.get('closed') is False else self.final_text
            return {'raw_json': json.dumps({'text': text, 'language': 'en'}), 'text': text}


@pytest.fixture
def worker(monkeypatch):
    tool = _Worker()
    monkeypatch.setattr(wt, '_stt_tool', tool)
    monkeypatch.setattr(wt, '_stt_worker_size', 'small')
    monkeypatch.setattr(wt, '_stt_worker_cannot_start', None)
    monkeypatch.setattr(wt, 'faster_whisper_model_size', lambda: 'small')
    yield tool
    tool.let_go.set()


def _ask(req, answers=None, before=None):
    """One request on its own thread, as each stream's decode is."""
    def _run():
        if before is not None:
            before()
        answer = wt._stt_call(dict(req))
        if answers is not None:
            answers.append(answer)
    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    time.sleep(0.05)            # it has reached the line before the next is asked
    return thread


def _hold_the_worker(worker):
    held = _ask({'op': 'transcribe', 'audio_path': BUSY, 'closed': 'upload'})
    assert worker.busy.wait(5), 'the worker never took the first request'
    return held


def _live(path):
    return {'op': 'transcribe', 'audio_path': path, 'closed': False}


def test_a_final_is_decoded_before_interims_that_waited_longer(worker):
    held = _hold_the_worker(worker)
    waiting = [_ask(_live('live_a.wav')), _ask(_live('live_b.wav')),
               _ask({'op': 'transcribe', 'audio_path': 'final.wav', 'closed': 'pause'})]
    worker.let_go.set()
    for thread in [held, *waiting]:
        thread.join(5)
    assert worker.order == [BUSY, 'final.wav', 'live_a.wav', 'live_b.wav']


def test_an_upload_and_a_language_detect_keep_their_turn(worker):
    # Only live decodes give way.  Everything a person waits on is answered in
    # the order asked, so a phone's clip is never passed by a later final.
    held = _hold_the_worker(worker)
    waiting = [_ask(_live('live.wav')),
               _ask({'op': 'transcribe', 'audio_path': 'clip.wav', 'closed': 'upload'}),
               _ask({'op': 'detect_language', 'audio_path': 'detect.wav'}),
               _ask({'op': 'transcribe', 'audio_path': 'final.wav', 'closed': 'client'})]
    worker.let_go.set()
    for thread in [held, *waiting]:
        thread.join(5)
    assert worker.order == [BUSY, 'clip.wav', 'detect.wav', 'final.wav', 'live.wav']


def test_a_waiting_interim_is_never_decoded_once_its_final_is_asked(worker):
    held = _hold_the_worker(worker)
    turn, answers = wt._stt_turns.live(), []

    def _as_the_stream_does():
        wt._decode_timing.live_turn = turn
    live = _ask(_live('live.wav'), answers, before=_as_the_stream_does)
    wt._stt_turns.give_up(turn)
    live.join(2)
    assert not live.is_alive(), 'the live decode went on waiting for Whisper'
    assert answers and answers[0].get('undecoded') and not answers[0].get('text')
    worker.let_go.set()
    held.join(5)
    assert worker.order == [BUSY], 'audio nobody waits for was decoded'


def test_an_interim_given_up_after_it_started_is_decoded_as_before(worker):
    # The worker cannot stop a decode it has begun, and its words are true:
    # only a decode still waiting is dropped.
    turn, answers = wt._stt_turns.live(), []
    wt._decode_timing.live_turn = turn
    try:
        answers.append(wt._stt_call(_live('live.wav')))
    finally:
        wt._decode_timing.live_turn = None
    wt._stt_turns.give_up(turn)
    assert answers[0]['text'] == SAID and not answers[0].get('undecoded')
    assert worker.order == ['live.wav']
    # and giving up a turn that is over holds nothing back
    after = []
    _ask({'op': 'transcribe', 'audio_path': 'final.wav', 'closed': 'pause'}, after).join(5)
    assert after and after[0]['text'] == SAID


def test_a_live_decode_that_never_ran_leaves_the_last_notice(worker, monkeypatch):
    # The notice is the worker's last answer in plain words ("the voice model
    # is still downloading"); a decode that never ran answered nothing.
    monkeypatch.setattr(wt, '_stt_last_notice', 'still downloading')
    turn = wt._stt_turns.live()
    wt._stt_turns.give_up(turn)
    wt._decode_timing.live_turn = turn
    try:
        heard = wt._transcribe_buffer(io.BytesIO(b'\x01\x00' * 1600), keep_buffer=True)
    finally:
        wt._decode_timing.live_turn = None
    assert heard == ('', 'unknown') and turn.undecoded
    assert wt._stt_last_notice == 'still downloading' and worker.order == []


def test_a_request_that_fails_leaves_whisper_free_for_the_next(worker):
    worker.breaks_next = True
    with pytest.raises(RuntimeError):
        wt._stt_call(_live('live.wav'))
    done = []
    thread = _ask({'op': 'transcribe', 'audio_path': 'final.wav', 'closed': 'pause'}, done)
    thread.join(5)
    assert done and done[0]['text'] == SAID


def _let_go_when_a_final_waits(worker, beside_a_live_decode=False):
    """Free the held worker once a final stands in Whisper's line (and, where
    asked, a live decode beside it), so what goes next is the line's choice
    and not the test's timing.  It gives up after 3 s and frees the worker
    anyway, so a final that never joins the line shows as a wrong order."""
    turns = wt._stt_turns

    def _watch():
        until = time.monotonic() + 3
        while time.monotonic() < until and not (
                turns._waited_for and (turns._live or not beside_a_live_decode)):
            time.sleep(0.005)
        worker.let_go.set()
    threading.Thread(target=_watch, daemon=True).start()


def test_a_released_utterance_gets_live_words_to_its_end():
    # The 08:46 case: a push-to-talk utterance (the phone's) whose live decode
    # takes about a second of the person's speech.  The next one starts when
    # that one is done, so 4.5 s of speech is shown live words three times or
    # more; spaced by its cost it was shown them twice.
    slow = 4                                     # frames one live decode takes
    socket = _PacedSocket([*_frames(4.5, VOICE), FINAL])
    starts = []

    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
        if not keep_buffer:
            return (SAID, 'en')
        start = socket.consumed
        starts.append(start)
        until = time.monotonic() + 5
        while socket.consumed < start + slow and time.monotonic() < until:
            time.sleep(0.002)
        return ('hel', 'en')

    with mock.patch.object(wt, '_transcribe_buffer', _transcribe), \
            mock.patch.object(wt, '_maybe_ingest_audio_sensor'):
        _serve(socket)
    assert len(starts) >= 3, starts
    assert socket.finals() == [SAID]


def test_a_stream_whose_final_is_asked_drops_its_waiting_interim(worker):
    # Through the real stream handler and the real decode entry: Whisper is
    # busy with another request while a person says 1.5 s and releases.  The
    # stream's live decode was still waiting, so only its final is decoded,
    # the hearing record holds no live decode that never ran, and the page
    # gets the final's words.
    held = _hold_the_worker(worker)
    record = mock.MagicMock()
    socket = _PacedSocket([*_frames(1.5, VOICE), FINAL])
    _let_go_when_a_final_waits(worker)
    with mock.patch.object(hearing_record, 'Record', return_value=record), \
            mock.patch.object(wt, '_maybe_ingest_audio_sensor'):
        _serve(socket)
    held.join(5)
    assert worker.kinds == ['upload', 'client'], worker.kinds
    assert socket.finals() == [SAID]
    assert record.interim.call_count == 0, 'a decode that never ran is in the hearing record'


def _speaks_while_its_interim_decodes(worker, and_another_stream_waits=False):
    """One push-to-talk utterance through the real handler and the real decode
    entry.  Its live decode reaches Whisper and is held there; the person
    releases; the worker is freed once the final stands in line."""
    worker.holds = lambda req: req.get('closed') is False and req.get('audio_path') != FOREIGN
    frames = _frames(1.5, VOICE)

    def _before_the_release():
        # The person releases only once their live decode is at Whisper, in
        # every case (rv_bce3 A2: without this the release could come first,
        # 9 of 10 times with two busy threads, and no interim ran at all).
        assert worker.busy.wait(5), 'the live decode never reached Whisper'
        if and_another_stream_waits:
            _ask(_live(FOREIGN))
    socket = _PacedSocket([*frames, FINAL], after={len(frames) - 1: _before_the_release})
    _let_go_when_a_final_waits(worker, beside_a_live_decode=and_another_stream_waits)
    with mock.patch.object(hearing_record, 'Record', return_value=mock.MagicMock()), \
            mock.patch.object(wt, '_maybe_ingest_audio_sensor'):
        _serve(socket)
    return socket


def test_a_final_goes_before_another_streams_live_decode_while_its_own_decodes(worker):
    # rv_c2a9 F1: the final stood behind its own decoding interim before it
    # asked for its turn, so it was not in the line when that interim ended
    # and another stream's waiting live decode was taken first.  It asks at
    # once now, and is next.
    socket = _speaks_while_its_interim_decodes(worker, and_another_stream_waits=True)
    deadline = time.monotonic() + 5
    while len(worker.order) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert worker.asked() == [False, 'client', 'foreign'], worker.asked()
    assert socket.finals() == [SAID]


def test_a_final_never_lands_before_the_interim_still_decoding(worker):
    # rv_4594: a slow interim sent after its final put stale words back on the
    # page under the finished sentence.  The final asks for Whisper without
    # waiting for that interim, and waits for it before it sends anything.
    # (Moved here from test_the_desktop_mic_stream_stays_alive, where a
    # stand-in decode with no line could not show it.)
    socket = _speaks_while_its_interim_decodes(worker)
    assert worker.asked() == [False, 'client'], worker.asked()
    kinds = [m.get('is_final') for m in socket.sent if 'text' in m]
    assert kinds == [False, True], socket.sent


def _live_answers_land_late(monkeypatch):
    """The live decode's answer takes a while to get from Whisper back to the
    stream (a busy machine): long enough that the final, decoded next, is
    back first.  rv_bce3 A1 measured that order 11 times in 150 with nothing
    slowed; this makes it every time."""
    real = wt._transcribe_with_quiet

    def _late(*args, **kwargs):
        heard = real(*args, **kwargs)
        time.sleep(0.1)
        return heard
    monkeypatch.setattr(wt, '_transcribe_with_quiet', _late)


def test_a_final_is_sent_after_its_interim_whose_answer_lands_late(worker, monkeypatch):
    # Whisper orders the two answers, not the two sends: the interim's thread
    # and the final's race back to the stream.  The final waits for its
    # utterance's interim before it sends.
    _live_answers_land_late(monkeypatch)
    socket = _speaks_while_its_interim_decodes(worker)
    kinds = [m.get('is_final') for m in socket.sent if 'text' in m]
    assert kinds == [False, True], socket.sent


def test_a_final_with_no_words_ends_live_words_that_land_late(worker, monkeypatch):
    # rv_livemic MF-1 in the same race: the final kept no words and was done
    # before the interim's words reached the page, so nothing ended them and
    # they stayed on screen.  The empty end is sent after them.
    _live_answers_land_late(monkeypatch)
    worker.final_text = ''
    socket = _speaks_while_its_interim_decodes(worker)
    shown = [(m.get('text'), m.get('is_final')) for m in socket.sent if 'text' in m]
    assert shown == [(SAID, False), ('', True)], socket.sent
