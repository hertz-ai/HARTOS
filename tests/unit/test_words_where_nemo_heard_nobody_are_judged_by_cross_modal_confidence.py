"""Words Whisper writes that NeMo's labels leave undecided are judged by
cross-modal confidence, learned in real time (C13).

Owner 12-03, verbatim: "based on cross modal confidence in realtime, but with
our architecture u did ablation and you still ask this question, we can do
adaptive confidence tuning realtime".

Design: F:/claude_scratch/66e67cad/identity_design_1203.md (C13).  Review
F6 (identity_design_1203_review.md): a learner built in HARTOS is a parallel
path; HevolveAI's RealityDiscriminator (learning/reality_discriminator.py,
C303) is reused as it is, imported through
security.native_hive_loader.try_import_hevolveai, taught only by trusted
evidence: NeMo's verdict on every final, and the camera where an agent has
it on.  It scores before it learns and keeps its state the way the learner
checkpoint keeps it.

What the person gets, through the real stream handler, the real
_SpeechLabels and the real RealityDiscriminator (loaded from the HevolveAI
checkout's own source, beside this repo):
  * an untrained discriminator changes nothing: the final is today's;
  * NeMo's verdict teaches it: a word in labelled speech is speech, a word in
    audio the labels settled silent, with no speech near, is not;
  * the camera teaches it too: someone seen and nobody talking over a word
    NeMo left undecided is not speech;
  * once trained, an undecided word that reads like the room (Whisper's own
    signals: its probability, the segment's no-speech probability and log
    probability) is dropped, while a word in labelled speech is always sent;
  * an import failure keeps every word as today and says so in ONE warning
    per process, naming which loader path failed;
  * the state survives a restart.

Not measured here: whether the drops are right on real rooms.  That is the
ablation's C13 arm (keep/drop against truth, with and without the camera).
"""
import importlib.util
import json
import logging
import os
import time
import types
from types import SimpleNamespace
from unittest import mock

import pytest

from integrations.audio import speech_confidence as sc
from integrations.service_tools import whisper_tool as wt
from tests.unit.test_a_final_keeps_whispers_words_inside_labelled_speech import (
    _decode, _open_mic_with_a_blip, _segment)
from tests.unit.module_swap import swap_modules

_LEARNING = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))), 'hevolveai', 'src', 'hevolveai',
    'embodied_ai', 'learning')

#: Whisper's signals for a word it is sure of, where it is sure someone spoke.
SPEECH = (0.93, 0.04, -0.18)
#: Whisper's signals for what it writes for room ("Thank you." on build #24).
ROOM_TEXT = (0.41, 0.72, -0.95)


def _discriminator_module():
    """HevolveAI's reality_discriminator, from the checkout's own .py source
    (never a compiled copy beside it), as a module of a private package."""
    paths = [os.path.join(_LEARNING, name) for name in ('free_energy.py',
                                                       'reality_discriminator.py')]
    if not all(os.path.isfile(p) for p in paths):
        pytest.skip('the HevolveAI checkout is not beside this repo')
    package = types.ModuleType('_c13_learning')
    package.__path__ = []
    loaded = {'_c13_learning': package}
    for name, path in zip(('free_energy', 'reality_discriminator'), paths):
        spec = importlib.util.spec_from_file_location('_c13_learning.' + name, path)
        module = importlib.util.module_from_spec(spec)
        loaded['_c13_learning.' + name] = module
        with swap_modules(loaded):
            spec.loader.exec_module(module)
    return loaded['_c13_learning.reality_discriminator']


@pytest.fixture
def fresh(monkeypatch, tmp_path):
    """No discriminator made yet in this process; the device's file in a
    scratch directory."""
    monkeypatch.setattr(sc, '_held', None)
    monkeypatch.setattr(sc, '_labels', None)
    monkeypatch.setattr(sc, '_tried', False)
    path = str(tmp_path / sc.STATE_FILE)
    monkeypatch.setattr(sc, 'state_path', lambda: path)
    return SimpleNamespace(path=path)


@pytest.fixture
def hevolveai(fresh, monkeypatch):
    """try_import_hevolveai answers the real RealityDiscriminator module; the
    device's discriminator is made before the stream (the import is
    otherwise started on the first final, on its own thread)."""
    module = _discriminator_module()
    from security import native_hive_loader
    monkeypatch.setattr(native_hive_loader, 'try_import_hevolveai',
                        lambda path='hevolveai': module if path == sc.DISCRIMINATOR_MODULE
                        else None)
    sc._load()
    assert sc._held is not None
    fresh.module = module
    return fresh


def _row(s, e, word, signals):
    return (s, e, word) + tuple(signals)


def _taught(module):
    return sc._held.count(module.REAL), sc._held.count(module.GENERATED)


def _nemo_teaches_once():
    """One final: 'Hello' in room the labels settled silent, away from the
    blip; 'Mama' in the blip the labels call speech."""
    return _open_mic_with_a_blip(lambda s, e: [_row(0.2, 0.6, ' Hello', ROOM_TEXT),
                                               _row(s, e, ' Mama', SPEECH)])


def _just_after(signals):
    """'Mama' in the blip, 'you' just after it: in room no window labelled,
    near the speech, so today's rule keeps it (undecided for NeMo)."""
    return lambda s, e: [_row(s, e, ' Mama', SPEECH), _row(e + 0.2, e + 0.5, ' you', signals)]


class TestUntrained:

    def test_an_untrained_discriminator_changes_nothing(self, hevolveai):
        """GUARD: no reading (fewer than two samples a class) keeps the
        undecided word, as today."""
        assert not sc._held.ready()
        assert _open_mic_with_a_blip(_just_after(ROOM_TEXT)) == ['Mama you']


class TestTheTeachers:

    def test_nemos_verdict_teaches_it(self, hevolveai):
        """RED before C13: nothing taught it."""
        assert _nemo_teaches_once() == ['Mama']
        assert _taught(hevolveai.module) == (1, 1)

    def test_an_undecided_word_teaches_nothing_by_itself(self, hevolveai):
        _open_mic_with_a_blip(_just_after(ROOM_TEXT))
        # 'Mama' (speech) taught; 'you' (undecided) scored, never taught.
        assert _taught(hevolveai.module) == (1, 0)

    def test_the_state_is_the_learner_checkpoints_and_survives_a_restart(self, hevolveai,
                                                                          monkeypatch):
        _nemo_teaches_once()
        with open(hevolveai.path, encoding='utf-8') as f:
            saved = json.load(f)
        state = saved['reality_discriminators'][sc.STATE_KEY]
        assert state['dim'] == len(sc.SIGNALS)
        assert state['n'] == {'real': 1, 'generated': 1}
        # A restart: a new process makes the device's discriminator again.
        monkeypatch.setattr(sc, '_held', None)
        monkeypatch.setattr(sc, '_tried', False)
        sc._load()
        assert _taught(hevolveai.module) == (1, 1)


class TestTrained:

    def _trained(self, module, camera=True):
        """NeMo teaches on two finals; the camera, where it is on, saw
        someone and nobody talking over a room word NeMo left undecided."""
        _nemo_teaches_once()
        _nemo_teaches_once()
        if camera:
            with mock.patch('core.resonance_identifier.ResonanceIdentifier.talking_by_sight',
                            lambda self, user_id, seen_from, seen_to: 'generated'):
                assert wt._taught_by_sight('u-c13', [list(ROOM_TEXT)], 1.0, 1.5) == 'generated'
        assert sc._held.ready()
        return _taught(module)

    def test_a_word_nemo_and_the_camera_call_not_speech_is_dropped(self, hevolveai):
        """RED before C13: today's rule keeps a word near labelled speech."""
        assert self._trained(hevolveai.module) == (2, 3)
        assert _open_mic_with_a_blip(_just_after(ROOM_TEXT)) == ['Mama']

    def test_an_undecided_word_that_reads_like_speech_is_kept(self, hevolveai):
        self._trained(hevolveai.module)
        assert _open_mic_with_a_blip(_just_after(SPEECH)) == ['Mama you']

    def test_a_word_in_labelled_speech_is_sent_whatever_it_reads(self, hevolveai):
        """GUARD (the 12-02 "Mama" case): labelled speech is never judged."""
        self._trained(hevolveai.module)
        assert _open_mic_with_a_blip(
            lambda s, e: [_row(s, e, ' Mama', ROOM_TEXT)]) == ['Mama']

    def test_a_word_with_no_signals_is_kept(self, hevolveai):
        self._trained(hevolveai.module)
        assert _open_mic_with_a_blip(
            lambda s, e: [(s, e, ' Mama'), (e + 0.2, e + 0.5, ' you')]) == ['Mama you']


class TestNoDiscriminator:

    def test_an_import_failure_keeps_the_words_and_warns_once(self, fresh, monkeypatch,
                                                               caplog):
        """RED before C13: no warning (and nothing was asked)."""
        from security import native_hive_loader
        asked = []
        monkeypatch.setattr(native_hive_loader, 'try_import_hevolveai',
                            lambda path='hevolveai': asked.append(path))
        monkeypatch.setattr(native_hive_loader, '_cython_module', None)
        monkeypatch.setattr(native_hive_loader, '_armor_install_ok', False)
        caplog.set_level(logging.WARNING, logger=sc.logger.name)
        assert _open_mic_with_a_blip(_just_after(ROOM_TEXT)) == ['Mama you']
        deadline = time.time() + 2.0
        while not sc._tried and time.time() < deadline:
            time.sleep(0.02)
        assert _open_mic_with_a_blip(_just_after(ROOM_TEXT)) == ['Mama you']
        warned = [r.getMessage() for r in caplog.records
                  if r.name == sc.logger.name and r.levelno == logging.WARNING]
        assert len(warned) == 1, warned
        assert sc.DISCRIMINATOR_MODULE in warned[0]
        assert 'no armor hook' in warned[0]
        assert 'the plain hevolveai package did not load' in warned[0]
        assert asked == [sc.DISCRIMINATOR_MODULE]


class TestWhispersOwnSignals:

    def test_a_stream_finals_words_carry_whispers_signals(self):
        """RED before C13: the decode threw them away."""
        seg = _segment(' hello', [(0.2, 0.6, ' hello')], 0.12, avg_logprob=-0.31)
        seg.words[0].probability = 0.87
        out = _decode([seg], 'pause')
        assert out[wt.KEPT_WORDS] == [[0.2, 0.6, ' hello', 0.87, 0.12, -0.31]]
        assert sc.signals(out[wt.KEPT_WORDS][0]) == [0.87, 0.12, -0.31]

    def test_a_decode_without_them_gives_times_only(self):
        seg = _segment(' hello', [(0.2, 0.6, ' hello')], 0.12)
        assert _decode([seg], 'pause')[wt.KEPT_WORDS] == [[0.2, 0.6, ' hello']]
        assert sc.signals([0.2, 0.6, ' hello']) is None


class TestTheCameraTeaches:

    @pytest.fixture
    def camera(self, monkeypatch):
        """The person's current agent with its personas, the camera not off,
        and one running vision service holding one frame of the person,
        whose model answers ``answer``."""
        from integrations.service_tools import phonetic_tool
        import core.flow_progress as flow_progress
        import integrations.social.consent_service as consent_service
        import integrations.vision.vision_service as vision_service
        monkeypatch.setattr(phonetic_tool, '_wanted', {})
        phonetic_tool.want_phones('u-c13', False, '9313')
        monkeypatch.setattr(flow_progress, 'agent_personas', lambda agent: [
            {'name': 'Child', 'description': 'a child'},
            {'name': 'Parent', 'description': 'an adult'}])
        monkeypatch.setattr(consent_service, 'turned_off_for', lambda kind, prompt_id: False)
        state = SimpleNamespace(answer=None, asked=[])

        class _Store:
            def frames_between(self, user_id, t0, t1):
                return [(t0 + (t1 - t0) / 2.0, b'frame')] if user_id == 'u-c13' else []

        class _Vision:
            store = _Store()

            def ask_frame(self, frame, prompt):
                state.asked.append(prompt)
                return state.answer
        monkeypatch.setattr(vision_service, 'running_vision_services', lambda: [_Vision()])
        return state

    @pytest.mark.parametrize('answer, taught', [
        ('{"someone_in_view": true, "talking": "no", "who": "none"}', 'generated'),
        ('{"someone_in_view": true, "talking": "yes", "who": "Child"}', 'real'),
        ('{"someone_in_view": false, "talking": "no", "who": "none"}', None),
        ('{"someone_in_view": true, "talking": "unsure", "who": "unsure"}', None),
        ('{"someone_in_view": true, "talking": "yes", "who": "a man on the TV"}', None),
    ])
    def test_what_the_camera_saw_teaches(self, camera, answer, taught):
        """Nobody in view is never a lesson (owner 11-24), and a talker who
        is none of the agent's personas (a TV) never teaches speech."""
        from core.resonance_identifier import ResonanceIdentifier
        camera.answer = answer
        assert ResonanceIdentifier().talking_by_sight('u-c13', 10.0, 10.4) == taught
        assert len(camera.asked) == 1

    def test_a_lesson_by_sight_teaches_the_discriminator(self, camera, hevolveai):
        camera.answer = '{"someone_in_view": true, "talking": "no", "who": "none"}'
        assert wt._taught_by_sight('u-c13', [list(ROOM_TEXT), None], 10.0, 10.4) == 'generated'
        assert _taught(hevolveai.module) == (0, 1)
