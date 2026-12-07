"""A voice that matches one of the agent's persona profiles is named by that
persona, not by a letter (C9, identity design 12-03, reviewed GO).

Design: F:/claude_scratch/66e67cad/identity_design_1203.md (C9).
Review: F:/claude_scratch/66e67cad/identity_design_1203_review.md (C9 GO).

voiceprint keeps one profile per (account, agent, persona):
_profiles[(person, agent)] = {persona: {'emb', 'n', 'at'}}, apart from the
letters, so neither the IDLE_S wipe nor the MAX_PERSONS eviction touches it.
With the person's current agent known (S0), hear matches its profiles first:
the best at or above SAME_VOICE names the voice by the persona and its mean
grows (the letters' math), words or not; otherwise the letters, as before.
The final shows "<persona>: words" beside "voice B: words", and the voice
window's rows carry the same tag.  A hint for the agent's turn, never a gate
(owner 11-30).

C9 builds the store and the matching only: a profile is bound by sight (C11)
and saved on the device (C10) later, so here it is seeded.

Through the real stream handler, the real _SpeechLabels, the real
ResonanceIdentifier and the real voiceprint.hear; stood in for at the seams
every stream test uses: the label op, Whisper, the diarize request and CAM++
(test_each_voice_of_a_final_reaches_the_voice_window's stand-ins).
"""
import logging
import time
from unittest import mock

import pytest

from integrations.audio import speaker_turns, voiceprint
from integrations.service_tools import phonetic_tool
from integrations.service_tools import whisper_tool as wt
from tests.unit.test_each_voice_of_a_final_reaches_the_voice_window import (
    OTHER, Diarizer, _embed, _runs, _TimedMic, _two_voices, _whisper)
from tests.unit.test_the_desktop_mic_stream_stays_alive import (
    CONTINUOUS, ROOM, VOICE, _frames, _serve)
from tests.unit.test_the_open_mic_keeps_what_the_labels_call_speech import _labeller

PERSON = 'persona_voice_test'
AGENT = '9301'
#: CAM++'s answer (the stand-in's) for the first voice's audio.
CHILD = [1.0, 0.0]
ONE_VOICE = [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, VOICE), *_frames(3.0, ROOM)]
OTHER_ALONE = [CONTINUOUS, *_frames(2.0, ROOM), *_frames(1.5, OTHER), *_frames(3.0, ROOM)]


@pytest.fixture
def profiles(monkeypatch):
    """No profile and no voice yet; no turn taken; the speaker model loaded
    (its stand-in) and no phones wanted."""
    store = {}
    # raising=False: before C9 there is no store, and the tests then show
    # the voice getting its letter (the red), not a setup error.
    monkeypatch.setattr(voiceprint, '_profiles', store, raising=False)
    monkeypatch.setattr(voiceprint, '_extractor', object())
    monkeypatch.setattr(voiceprint, '_embed_samples', _embed)
    monkeypatch.setattr(phonetic_tool, '_wanted', {})
    monkeypatch.setattr(phonetic_tool, 'phones', lambda person, samples: '')
    voiceprint.forget(PERSON)
    yield store
    voiceprint.forget(PERSON)


def _child_profile(store, n=1, at=None):
    store[(PERSON, AGENT)] = {'Child': {'emb': list(CHILD), 'n': n,
                                        'at': time.time() if at is None else at}}
    return store[(PERSON, AGENT)]['Child']


def _turn(agent=AGENT):
    """The person's own turn with ``agent`` (what reuse_recipe's voice window
    tells phonetic_tool.want_phones; no agent here works on speech)."""
    phonetic_tool.want_phones(PERSON, False, agent)


def _no_words():
    """Whisper writing no words for anything (a child's sound)."""
    def _transcribe(buf, keep_buffer=False, language=None, kind='final', languages=None):
        if keep_buffer:
            wt._decode_timing.quiet_s = None
        else:
            wt._decode_timing.kept_words = []
        return ('', 'en')
    return _transcribe


class _Lines(logging.Handler):
    """whisper_tool's log lines, as written."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def _open_mic(messages, decode=None, diarizer=None):
    """The real handler on an open mic for PERSON, labels on: (the socket,
    the per-final log lines)."""
    socket = _TimedMic(messages, path='/?user_id=%s' % PERSON)
    labeller = _labeller()

    def _speech_in(pcm):
        out = speaker_turns.Speech(labeller(pcm))
        out.voices = max(1, len({v for _s, _e, v in _runs(pcm)}))
        return out
    log, level = _Lines(), wt.logger.level
    wt.logger.addHandler(log)
    wt.logger.setLevel(logging.INFO)
    try:
        with mock.patch.object(speaker_turns, 'labels_ready', lambda: True), \
                mock.patch.object(speaker_turns, 'speech_in', _speech_in), \
                mock.patch.object(speaker_turns, 'diarize', diarizer or Diarizer(), create=True), \
                mock.patch.object(wt, '_transcribe_buffer', decode or _whisper([])), \
                mock.patch.object(wt, '_maybe_ingest_audio_sensor', lambda *a: None):
            _serve(socket)
    finally:
        wt.logger.removeHandler(log)
        wt.logger.setLevel(level)
    return socket, [line for line in log.lines if line.startswith('STT final (')]


def _wait_for(predicate, seconds=2.0):
    deadline = time.time() + seconds
    while not predicate() and time.time() < deadline:
        time.sleep(0.02)


def _window_lines(phones=False):
    return [line for line in voiceprint.voice_window(PERSON, phones=phones).splitlines()
            if ': "' in line]


class TestAMatchIsNamed:

    def test_a_voice_matching_the_childs_profile_is_named_child(self, profiles):
        """RED on C8's HEAD: the voice got letter A."""
        child = _child_profile(profiles)
        _turn()
        socket, finals = _open_mic(ONE_VOICE)
        assert socket.finals() == ['hello there']
        assert 'tags=Child ' in finals[0], finals
        assert child['n'] == 2, 'the profile did not grow'
        assert voiceprint._voices.get(PERSON, []) == [], 'a letter was added for a named voice'

    def test_two_voices_give_mixed_tags(self, profiles):
        """RED on C8's HEAD: 'voice A: hello there\\nvoice B: good morning'."""
        _child_profile(profiles)
        _turn()
        socket, finals = _open_mic(_two_voices())
        assert socket.finals() == ['Child: hello there\nvoice A: good morning']
        assert _window_lines() == ['Child: "hello there"', 'voice A: "good morning"']
        assert 'tags=Child,A ' in finals[0], finals

    def test_the_match_is_the_best_profile_at_or_above_same_voice(self, profiles):
        _turn()
        profiles[(PERSON, AGENT)] = {
            'Parent': {'emb': [0.0, 1.0], 'n': 1, 'at': 0.0},
            'Child': {'emb': list(CHILD), 'n': 1, 'at': 0.0}}
        got = voiceprint.hear(PERSON, b'\x00\x10' * 16000, 'ball', agent=AGENT)
        assert got['voice'] == 'Child'
        assert profiles[(PERSON, AGENT)]['Parent']['n'] == 1


class TestTheProfileOutlivesTheLetters:

    def test_the_profile_survives_the_idle_wipe(self, profiles):
        child = _child_profile(profiles)
        _turn()
        voiceprint.hear(PERSON, b'\x00\x10' * 16000, 'ball', agent=AGENT)
        voiceprint._last_seen[PERSON] = time.time() - voiceprint.IDLE_S - 5
        got = voiceprint.hear(PERSON, b'\x00\x10' * 16000, 'ball', agent=AGENT)
        assert got['voice'] == 'Child'
        assert child['n'] == 3

    def test_the_profile_survives_the_eviction_of_the_person(self, profiles, monkeypatch):
        child = _child_profile(profiles)
        monkeypatch.setattr(voiceprint, 'MAX_PERSONS', 1)
        voiceprint.hear(PERSON, b'\x00\x10' * 16000, 'ball', agent=AGENT)
        voiceprint.hear('someone_else', b'\x00\x10' * 16000, 'hi')
        voiceprint.forget('someone_else')
        assert PERSON not in voiceprint._last_seen, 'the person was not evicted'
        assert profiles[(PERSON, AGENT)]['Child'] is child
        assert voiceprint.hear(PERSON, b'\x00\x10' * 16000, 'ball', agent=AGENT)['voice'] == 'Child'


class TestWordsOrNot:

    def test_a_no_words_labelled_match_grows_the_profile(self, profiles):
        """RED on C8's HEAD: no profile to grow."""
        child = _child_profile(profiles, at=0.0)
        _turn()
        socket, _finals = _open_mic(ONE_VOICE, decode=_no_words())
        _wait_for(lambda: child['n'] == 2)
        assert socket.finals() == []
        assert child['n'] == 2
        assert child['at'] > 0.0

    def test_a_no_words_non_match_adds_no_letter(self, profiles):
        child = _child_profile(profiles)
        _turn()
        _open_mic(OTHER_ALONE, decode=_no_words())
        time.sleep(0.2)
        assert voiceprint._voices.get(PERSON, []) == []
        assert child['n'] == 1


class TestWithoutAnAgent:

    def test_no_agent_is_todays_letters(self, profiles):
        # A profile exists for the agent, but the person has taken no turn:
        # the voice gets its letter as before and the profile is not read.
        child = _child_profile(profiles)
        socket, finals = _open_mic(ONE_VOICE)
        assert socket.finals() == ['hello there']
        assert 'tags=A ' in finals[0], finals
        assert child['n'] == 1

    def test_another_agents_profiles_are_not_read(self, profiles):
        child = _child_profile(profiles)
        _turn('9302')
        _socket, finals = _open_mic(ONE_VOICE)
        assert 'tags=A ' in finals[0], finals
        assert child['n'] == 1

    def test_two_voices_with_no_agent_are_todays_letters(self, profiles):
        _child_profile(profiles)
        socket, _finals = _open_mic(_two_voices())
        assert socket.finals() == ['voice A: hello there\nvoice B: good morning']
