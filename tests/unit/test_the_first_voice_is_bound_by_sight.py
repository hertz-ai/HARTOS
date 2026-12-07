"""The first voice of one of the agent's personas is bound by sight, once
(C11, identity design 12-03).

Design: F:/claude_scratch/66e67cad/identity_design_1203.md (C11).
Review: F:/claude_scratch/66e67cad/identity_design_1203_review.md (C11
GO-WITH-CHANGES, F4): rate_frame, the vision backend's existing one-frame
question (it starts no server and writes no caption), is the owner's "vision
service, different question"; one call per binding, never a loop or a
watcher.  The mechanism stays in VisionService (a generic ask_frame); the
persona prompt and the JSON shape stay with the identity code
(core/resonance_identifier.py).  The camera's age horizon already exists as
FrameStore's frame_ttl (10 s): the camera deque is bound by it.

Owner 12-03: "the identity shd be acquired crossmodal , if you see and
localise the audio then we are good , one off , leverage vision service for
first voice signature acquisition save and reuse aacross app rstarts".

After an open-mic final is sent, off its path, ONE question goes to the
running vision model about ONE frame when all hold: the person and their
current agent are known (S0); NeMo heard one voice; at least MIN_SECONDS of
labelled speech; no persona profile named the voice (C9); the agent has a
persona with no profile yet; the camera is not turned off for the agent;
the sense gate is open; a camera frame lies inside the longest labelled
span.  The frame nearest that span's middle is asked {someone_in_view,
talking, who}; on talking=yes and who = one of the agent's personas, that
persona's profile is bound from the final's labelled speech (C8) and kept
on the device (C10).  Then CAM++ names the voice and vision is not asked
again.  It never wakes or holds the camera: only frames an agent's camera
already sent are read.  Nothing is captioned, stored as a description,
posted, sent to the triggers or the memory graph, or kept as a turn.

Through the real stream handler, the real _SpeechLabels, the real
ResonanceIdentifier, the real voiceprint, the real flow_progress record, a
real VisionService and its real FrameStore.  Stood in for: the label op,
Whisper and CAM++ (C9's stand-ins), the vision model's rate_frame, the
camera's frames, the agent's prompt file, the consent reads and the sense
gate.  The mic is paced as a mic is (256 ms of audio every 256 ms), so the
stream's seconds and the camera's clock agree, as they do live.
"""
import asyncio
import logging
import time
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pytest

from integrations.audio import speaker_turns
from integrations.service_tools import whisper_tool as wt
from integrations.vision import frame_store as fs
from tests.unit.test_a_known_persona_voice_is_named_by_its_persona import (
    AGENT, CHILD, PERSON, _Lines, _turn)
from tests.unit.test_a_voice_profile_outlives_a_restart import (  # noqa: F401 (device: fixture)
    PERSONAS, _saved, device)
from tests.unit.test_each_voice_of_a_final_reaches_the_voice_window import (
    OTHER, Diarizer, _runs, _TimedMic, _whisper)
from tests.unit.test_the_desktop_mic_stream_stays_alive import (
    CONTINUOUS, RATE, ROOM, VOICE, _frames, _serve)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import _labeller

#: A message the camera sees: the page's camera sends a frame as it arrives.
SEEN = 'seen'
YES_CHILD = '{"someone_in_view": true, "talking": "yes", "who": "Child"}'


def _jpeg():
    import cv2
    ok, buf = cv2.imencode('.jpg', np.full((8, 8, 3), 90, dtype=np.uint8))
    assert ok
    return buf.tobytes()


def _said(level=VOICE, seconds=1.5, seen=True):
    """One stretch of voice; with ``seen`` the camera sends a frame with each
    of its audio frames but the first and the last."""
    frames = _frames(seconds, level)
    if not seen:
        return frames
    return [f if i in (0, len(frames) - 1) else (SEEN, f) for i, f in enumerate(frames)]


def _one_voice(seen=True):
    return [CONTINUOUS, *_frames(1.0, ROOM), *_said(seen=seen), *_frames(2.5, ROOM)]


def _twice():
    """The same voice twice, each closed by its own pause, the camera on."""
    return [CONTINUOUS, *_frames(1.0, ROOM), *_said(), *_frames(2.5, ROOM),
            *_said(), *_frames(2.5, ROOM)]


class _Mic(_TimedMic):
    """The page's open mic, paced as a mic is, with its camera beside it: at a
    message marked SEEN one camera frame goes into the vision store, as
    VisionService's socket puts it.  ``after[i]`` runs once message ``i`` was
    read."""

    def __init__(self, messages, store, after=None):
        super().__init__([m[1] if isinstance(m, tuple) else m for m in messages],
                         path='/?user_id=%s' % PERSON)
        self.seen = [isinstance(m, tuple) for m in messages]
        self.store, self.after = store, after or {}

    def __aiter__(self):
        async def _gen():
            for i, m in enumerate(self._messages):
                is_audio = isinstance(m, (bytes, bytearray))
                await asyncio.sleep(len(m) / 2.0 / RATE if is_audio else 0.01)
                if self.seen[i]:
                    self.store.put_frame(PERSON, _jpeg(), source='ws:test-camera')
                self.consumed += 1
                yield m
                if i in self.after:
                    self.after[i]()
        return _gen()

    def final_sent_at(self):
        """When each final with words was sent (perf_counter)."""
        return [at for msg, at in zip(self.sent, self.sent_at)
                if msg.get('is_final') and msg.get('text')]


class _Eyes:
    """The running vision model's one-frame question (VisionBackend.rate_frame)
    stood in for: answers ``answer`` and records each call."""
    name = 'vision-stand-in'

    def __init__(self, answer=YES_CHILD):
        self.answer, self.calls = answer, []

    def rate_frame(self, image_bytes, prompt, **kw):
        self.calls.append(SimpleNamespace(at=time.perf_counter(), frame=image_bytes,
                                          prompt=prompt, kw=kw))
        return self.answer


@pytest.fixture
def seen(device, monkeypatch):
    """C10's device (scratch record, Child and Parent, consent given) plus a
    running VisionService whose model is _Eyes, the sense gate open, the
    camera not turned off for any agent, and every caption-side writer of the
    service recorded."""
    import core.ai_sensing as ai_sensing
    import integrations.social.consent_service as consent_service
    from integrations.vision.vision_service import VisionService
    gate = SimpleNamespace(open=True)
    monkeypatch.setattr(ai_sensing, 'allowed', lambda sensor: gate.open or sensor != 'camera')
    off = set()
    monkeypatch.setattr(consent_service, 'turned_off_for',
                        lambda kind, prompt_id: (kind, str(prompt_id)) in off)
    vs = VisionService(frame_store=fs.FrameStore())
    eyes = _Eyes()
    vs._vision_backend = eyes
    writes = []
    for name in ('_post_description_to_db', '_save_to_memory_graph', '_record_to_world_model',
                 '_emit_perception_event', '_evaluate_visual_triggers', '_describe_frame'):
        monkeypatch.setattr(vs, name, lambda *a, _n=name, **k: writes.append(_n))
    monkeypatch.setattr(vs.store, 'put_description', lambda *a, **k: writes.append('put_description'))
    vs._running = True
    _turn()
    yield SimpleNamespace(vs=vs, eyes=eyes, gate=gate, off=off, writes=writes, device=device)
    vs._running = False


def _open_mic(seen, messages, after=None, diarizer=None):
    """The real handler on PERSON's open mic, labels on: (the socket, the
    per-final log lines, the identity log lines)."""
    socket = _Mic(messages, seen.vs.store, after=after)
    labeller = _labeller()

    def _speech_in(pcm):
        out = speaker_turns.Speech(labeller(pcm))
        out.voices = max(1, len({v for _s, _e, v in _runs(pcm)}))
        return out
    log = _Lines()
    loggers = [wt.logger, logging.getLogger('core.resonance_identifier')]
    levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.addHandler(log)
        lg.setLevel(logging.INFO)
    try:
        with mock.patch.object(speaker_turns, 'labels_ready', lambda: True), \
                mock.patch.object(speaker_turns, 'speech_in', _speech_in), \
                mock.patch.object(speaker_turns, 'diarize', diarizer or Diarizer(), create=True), \
                mock.patch.object(wt, '_transcribe_buffer', _whisper([])), \
                mock.patch.object(wt, '_maybe_ingest_audio_sensor', lambda *a: None):
            _serve(socket)
    finally:
        for lg, level in zip(loggers, levels):
            lg.removeHandler(log)
            lg.setLevel(level)
    finals = [line for line in log.lines if line.startswith('STT final (')]
    return socket, finals, [line for line in log.lines if 'by sight' in line]


def _bound(seen):
    return sorted(seen.device.profiles.get((PERSON, AGENT)) or {})


class TestTheFirstVoiceIsBoundBySight:

    def test_one_voice_seen_talking_as_child_is_bound_and_kept(self, seen):
        """RED on C10's HEAD: nothing asks the camera, nothing is bound."""
        socket, finals, lines = _open_mic(seen, _one_voice())
        assert socket.finals() == ['hello there']
        assert 'tags=A ' in finals[0], finals
        assert len(seen.eyes.calls) == 1, lines
        assert socket.final_sent_at()[0] < seen.eyes.calls[0].at, (
            'the camera was asked before the final was sent')
        assert _bound(seen) == ['Child']
        profile = seen.device.profiles[(PERSON, AGENT)]['Child']
        assert profile['n'] == 1 and profile['emb'] == pytest.approx(CHILD)
        assert set(_saved()) == {'Child'} and _saved()['Child']['n'] == 1
        # One frame, and the question names the agent's personas and no person.
        prompt = seen.eyes.calls[0].prompt
        for persona in PERSONAS:
            assert persona['name'] in prompt and persona['description'] in prompt
        assert 'user' not in prompt.lower() and 'the person' not in prompt.lower()
        # Nothing captioned, posted, stored as a description or remembered.
        assert seen.writes == []
        assert seen.vs.store.get_description(PERSON) is None

    def test_the_next_final_is_named_child_and_the_camera_is_asked_once_in_all(self, seen):
        socket, finals, _lines = _open_mic(seen, _twice())
        assert socket.finals() == ['hello there', 'hello there']
        assert 'tags=A ' in finals[0] and 'tags=Child ' in finals[1], finals
        assert len(seen.eyes.calls) == 1
        assert _saved()['Child']['n'] == 2


class TestNoQuestionOrNoBinding:

    def _nothing_bound(self, seen):
        assert _bound(seen) == [] and _saved() is None

    def test_two_voices_ask_nothing(self, seen):
        messages = [CONTINUOUS, *_frames(1.0, ROOM), *_said(), *_said(OTHER),
                    *_frames(2.5, ROOM)]
        socket, _finals, _lines = _open_mic(seen, messages)
        assert socket.finals() == ['voice A: hello there\nvoice B: good morning']
        assert seen.eyes.calls == []
        self._nothing_bound(seen)

    def test_no_frame_in_the_span_asks_nothing(self, seen):
        _socket, _finals, _lines = _open_mic(seen, _one_voice(seen=False))
        assert seen.eyes.calls == []
        self._nothing_bound(seen)

    @pytest.mark.parametrize('answer', [
        '{"someone_in_view": true, "talking": "no", "who": "none"}',
        '{"someone_in_view": true, "talking": "unsure", "who": "Child"}',
        '{"someone_in_view": true, "talking": "yes", "who": "unsure"}',
        '{"someone_in_view": false, "talking": "unsure", "who": "none"}',
        'I cannot tell.',
    ])
    def test_an_answer_that_is_not_a_seen_persona_talking_binds_nothing(self, seen, answer):
        seen.eyes.answer = answer
        _socket, _finals, _lines = _open_mic(seen, _one_voice())
        assert len(seen.eyes.calls) == 1
        self._nothing_bound(seen)

    def test_a_name_that_is_not_one_of_the_agents_personas_binds_nothing(self, seen):
        seen.eyes.answer = '{"someone_in_view": true, "talking": "yes", "who": "Grandma"}'
        _socket, _finals, _lines = _open_mic(seen, _one_voice())
        assert len(seen.eyes.calls) == 1
        self._nothing_bound(seen)

    def test_the_camera_turned_off_for_the_agent_asks_nothing(self, seen):
        seen.off.add(('camera_capture', AGENT))
        _socket, _finals, _lines = _open_mic(seen, _one_voice())
        assert seen.eyes.calls == []
        self._nothing_bound(seen)

    def test_the_sense_gate_closed_asks_nothing(self, seen):
        messages = _one_voice()
        # The eye button is pressed once the voice is over, before its final.
        closed_at = len(messages) - 8

        def _cut():
            seen.gate.open = False
        _socket, _finals, _lines = _open_mic(seen, messages, after={closed_at: _cut})
        assert seen.eyes.calls == []
        self._nothing_bound(seen)

    def test_a_persona_already_bound_is_never_asked_about_again(self, seen):
        seen.device.profiles[(PERSON, AGENT)] = {
            'Child': {'emb': [0.0, 1.0], 'n': 3, 'at': 1.0},
            'Parent': {'emb': [0.0, 1.0], 'n': 3, 'at': 1.0}}
        _socket, finals, _lines = _open_mic(seen, _one_voice())
        assert 'tags=A ' in finals[0], finals
        assert seen.eyes.calls == [], 'every persona has a voice: nothing to bind'
        assert seen.device.profiles[(PERSON, AGENT)]['Child']['n'] == 3

    def test_no_turn_with_an_agent_asks_nothing(self, seen):
        from integrations.service_tools import phonetic_tool
        phonetic_tool._wanted.clear()
        _socket, _finals, _lines = _open_mic(seen, _one_voice())
        assert seen.eyes.calls == []
        self._nothing_bound(seen)


class TestFramesBetween:
    """FrameStore keeps camera frames by age (frame_ttl, 10 s) instead of a
    count of 5, and gives the frames taken in a stretch of time through the
    sense gate."""

    @pytest.fixture
    def clock(self, monkeypatch):
        import core.ai_sensing as ai_sensing
        gate = SimpleNamespace(open=True)
        monkeypatch.setattr(ai_sensing, 'allowed', lambda sensor: gate.open or sensor != 'camera')
        now = SimpleNamespace(t=1000.0, gate=gate)
        monkeypatch.setattr(fs, 'time', SimpleNamespace(monotonic=lambda: now.t, time=time.time))
        return now

    def _put(self, store, clock, at, frame, user=PERSON):
        clock.t = at
        store.put_frame(user, frame)

    def test_the_frames_taken_in_the_stretch_oldest_first(self, clock):
        store = fs.FrameStore()
        for at, frame in ((1000.0, b'a'), (1001.0, b'b'), (1002.0, b'c'), (1003.0, b'd')):
            self._put(store, clock, at, frame)
        self._put(store, clock, 1001.5, b'x', user='someone-else')
        assert store.frames_between(PERSON, 1000.5, 1002.0) == [(1001.0, b'b'), (1002.0, b'c')]
        assert store.frames_between(PERSON, 1004.0, 1005.0) == []
        assert store.frames_between('nobody', 1000.0, 1003.0) == []

    def test_a_closed_gate_gives_none_and_drops_them(self, clock):
        store = fs.FrameStore()
        self._put(store, clock, 1000.0, b'a')
        clock.gate.open = False
        assert store.frames_between(PERSON, 999.0, 1001.0) == []
        clock.gate.open = True
        assert store.frames_between(PERSON, 999.0, 1001.0) == []

    def test_camera_frames_are_kept_by_age_not_by_count(self, clock):
        """RED on C10's HEAD: the camera kept the last 5 frames, about 1 s at
        5 fps, so a final closing a second after its speech found none."""
        store = fs.FrameStore()
        for i in range(50):                      # 10 s at 5 frames a second
            self._put(store, clock, 1000.0 + i * 0.2, b'%d' % i)
        assert store.get_frame_count(PERSON) == 50
        self._put(store, clock, 1000.0 + 50 * 0.2 + 0.5, b'late')
        # The frames older than the age limit went with the next frame.
        kept = store.frames_between(PERSON, 0.0, 2000.0)
        assert [at for at, _f in kept][:1] == [pytest.approx(1000.6)]
        assert len(kept) == 48 and kept[-1][1] == b'late'

    def test_screen_frames_are_still_kept_by_count(self, clock):
        store = fs.FrameStore()
        for i in range(8):
            clock.t = 1000.0 + i * 0.2
            store.put_screen_frame(PERSON, b'%d' % i)
        assert len(store._screen_frames[PERSON]) == store._max_frames
