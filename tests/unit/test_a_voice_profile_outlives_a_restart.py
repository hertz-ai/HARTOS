"""A persona's voice profile is kept on the device and named again after a
restart, under one rule for every persona (C10, identity design 12-03).

Design: F:/claude_scratch/66e67cad/identity_design_1203.md (C10).
Review: F:/claude_scratch/66e67cad/identity_design_1203_review.md (C10
GO-WITH-CHANGES, F3): one ``voices`` key inside the existing per-(account,
agent) flow_progress record, written through that record's own writer and
lock (atomic), never a second file.  Plain JSON, as the persona beside it
(owner 11-30 "the same way"; the 11-22 pilot rule defers privacy findings).

Owner 12-03: "leverage vision service for first voice signature acquisition
save and reuse aacross app rstarts".

- flow_progress gains voices(user, agent, personas) and set_voice(user,
  agent, persona, profile, personas); set_voice refuses a persona that is not
  one of the agent's, as set_persona does.
- voiceprint reads the record the first time it hears the person with that
  agent, and saves a named voice's profile after it grows, on the thread hear
  runs on.
- One rule for every persona: the consent the mic path uses,
  whisper_tool._mic_learning_consented(user, ask=False).  Without it the
  profile stays in memory only, as in C9: nothing is written or read.  A
  profile is its mean voiceprint, its count and its time; never audio, never
  a face.

Through the real stream handler, the real _SpeechLabels, the real
ResonanceIdentifier, the real voiceprint.hear and the real flow_progress
record on a scratch data dir; stood in for: the label op, Whisper, the
diarize request and CAM++ (C9's stand-ins), the agent's prompt file and the
consent read.
"""
import json
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import flow_progress
from integrations.audio import voiceprint
from integrations.service_tools import phonetic_tool
from integrations.service_tools import whisper_tool as wt
from tests.unit.test_a_known_persona_voice_is_named_by_its_persona import (
    AGENT, CHILD, ONE_VOICE, PERSON, _open_mic, _turn)
from tests.unit.test_each_voice_of_a_final_reaches_the_voice_window import _embed, _two_voices

PERSONAS = [{'name': 'Child', 'description': 'the child who practises the words'},
            {'name': 'Parent', 'description': 'the parent who sits in on the practice'}]
NAMES = [p['name'] for p in PERSONAS]
#: CAM++'s answer (the stand-in's) for the second voice of _two_voices().
OTHER_PRINT = [0.0, 1.0]


@pytest.fixture
def device(monkeypatch, tmp_path):
    """A scratch data dir and the agent's prompt file listing Child and
    Parent; nothing heard or kept in memory; the speaker model loaded (its
    stand-in); consent given unless a test takes it back."""
    import core.cache_loaders as cache_loaders
    import core.platform_paths as platform_paths
    monkeypatch.setattr(platform_paths, '_cached_data_dir', str(tmp_path / 'data'))
    prompts = tmp_path / 'prompts'
    prompts.mkdir()
    (prompts / f'{AGENT}.json').write_text(json.dumps({'personas': PERSONAS}), encoding='utf-8')
    monkeypatch.setattr(cache_loaders, 'PROMPTS_DIR', str(prompts))
    monkeypatch.setattr(cache_loaders, '_agent_config_cache', {})
    store = {}
    monkeypatch.setattr(voiceprint, '_profiles', store)
    # raising=False: before C10 there is no such set; the tests then show
    # nothing saved or read (the red), not a setup error.
    monkeypatch.setattr(voiceprint, '_loaded', set(), raising=False)
    monkeypatch.setattr(voiceprint, '_extractor', object())
    monkeypatch.setattr(voiceprint, '_embed_samples', _embed)
    monkeypatch.setattr(phonetic_tool, '_wanted', {})
    monkeypatch.setattr(phonetic_tool, 'phones', lambda person, samples: '')
    consent = SimpleNamespace(given=True, asked=[])

    def _consented(user, ask=True):
        consent.asked.append((user, ask))
        return consent.given
    monkeypatch.setattr(wt, '_mic_learning_consented', _consented)
    voiceprint.forget(PERSON)
    yield SimpleNamespace(profiles=store, consent=consent, data=tmp_path / 'data')
    voiceprint.forget(PERSON)


def _restart(device):
    """What an app restart leaves: no profile, no letter, nothing read yet and
    no turn in memory; the device's files stay.  The person then takes a turn
    with the agent again."""
    device.profiles.clear()
    getattr(voiceprint, '_loaded', set()).clear()
    voiceprint.forget(PERSON)
    phonetic_tool._wanted.clear()
    _turn()


def _saved():
    return flow_progress.read(PERSON, AGENT).get('voices')


def _record_files(device):
    folder = device.data / 'flow_progress'
    return sorted(os.listdir(folder)) if folder.is_dir() else []


def _seed(device, persona, emb=CHILD, n=1):
    device.profiles[(PERSON, AGENT)] = {persona: {'emb': list(emb), 'n': n, 'at': time.time()}}
    return device.profiles[(PERSON, AGENT)][persona]


@pytest.mark.parametrize('persona', NAMES)
class TestAVoiceOutlivesARestart:

    def test_a_named_voice_is_saved_and_named_again_after_a_restart(self, device, persona):
        """RED on C9's HEAD: nothing was saved, so after the restart the voice
        got letter A."""
        flow_progress.set_persona(PERSON, AGENT, persona, NAMES)
        _seed(device, persona)
        _turn()
        socket, finals = _open_mic(ONE_VOICE)
        assert socket.finals() == ['hello there']
        assert 'tags=%s ' % persona in finals[0], finals
        record = flow_progress.read(PERSON, AGENT)
        # The same record as the persona, one file, nothing but the profile.
        assert record.get('persona') == persona
        assert _record_files(device) == [os.path.basename(flow_progress._path(PERSON, AGENT))]
        assert set(record.get('voices') or {}) == {persona}, record
        kept = record['voices'][persona]
        assert set(kept) == {'emb', 'n', 'at'} and kept['n'] == 2
        assert kept['emb'] == pytest.approx(device.profiles[(PERSON, AGENT)][persona]['emb'])

        _restart(device)
        socket, finals = _open_mic(ONE_VOICE)
        assert socket.finals() == ['hello there']
        assert 'tags=%s ' % persona in finals[0], finals
        assert voiceprint._voices.get(PERSON, []) == [], 'a letter was added for a named voice'
        assert _saved()[persona]['n'] == 3

    def test_a_saved_profile_names_the_first_final_after_a_restart(self, device, persona):
        """RED on C9's HEAD: the record was never read."""
        flow_progress._update(PERSON, AGENT, lambda d: d.update(voices={
            persona: {'emb': list(CHILD), 'n': 4, 'at': 1.0}}))
        _restart(device)
        _socket, finals = _open_mic(ONE_VOICE)
        assert 'tags=%s ' % persona in finals[0], finals
        assert device.profiles[(PERSON, AGENT)][persona]['n'] == 5
        assert _saved()[persona]['n'] == 5

    def test_without_consent_nothing_is_written_or_read(self, device, persona):
        """Memory only, as in C9.  RED on C9's HEAD only for the consent read:
        nothing asked the mic path's one consent."""
        device.consent.given = False
        profile = _seed(device, persona)
        _turn()
        _socket, finals = _open_mic(ONE_VOICE)
        assert 'tags=%s ' % persona in finals[0], finals
        assert profile['n'] == 2, 'the profile no longer grows in memory'
        assert _record_files(device) == [], 'a record was written without consent'
        # A record kept while consent was given is not read without it.
        flow_progress._update(PERSON, AGENT, lambda d: d.update(voices={
            persona: {'emb': list(CHILD), 'n': 4, 'at': 1.0}}))
        _restart(device)
        _socket, finals = _open_mic(ONE_VOICE)
        assert 'tags=A ' in finals[0], finals
        assert _saved()[persona]['n'] == 4
        assert (PERSON, False) in device.consent.asked, device.consent.asked
        assert all(ask is False for _user, ask in device.consent.asked), (
            'the voice profile filed a consent ask')


class TestOneRecordForEveryPersona:

    def test_child_and_parent_are_kept_side_by_side_and_each_is_named(self, device):
        """RED on C9's HEAD: two letters."""
        flow_progress._update(PERSON, AGENT, lambda d: d.update(voices={
            'Child': {'emb': list(CHILD), 'n': 1, 'at': 1.0},
            'Parent': {'emb': list(OTHER_PRINT), 'n': 1, 'at': 1.0}}))
        _restart(device)
        socket, _finals = _open_mic(_two_voices())
        assert socket.finals() == ['Child: hello there\nParent: good morning']
        saved = _saved()
        assert (saved['Child']['n'], saved['Parent']['n']) == (2, 2)

    def test_a_persona_the_agent_does_not_have_is_refused(self, device):
        """As set_persona refuses one (review of f9951c0d2)."""
        profile = {'emb': list(CHILD), 'n': 1, 'at': 1.0}
        assert flow_progress.set_voice(PERSON, AGENT, 'Stranger', profile, NAMES) is None
        assert _saved() is None and _record_files(device) == []
        # The agent's own spelling is kept, as set_persona keeps it.
        assert flow_progress.set_voice(PERSON, AGENT, ' child ', profile, NAMES) == 'Child'
        assert set(_saved()) == {'Child'}

    def test_a_grown_profile_under_a_name_the_agent_lacks_is_not_saved(self, device):
        profile = _seed(device, 'Grandma')
        _turn()
        _socket, finals = _open_mic(ONE_VOICE)
        assert 'tags=Grandma ' in finals[0], finals
        assert profile['n'] == 2
        assert _saved() is None

    def test_a_saved_name_the_agent_no_longer_has_is_not_read(self, device):
        """As stored_persona reads a pick the agent no longer has as none."""
        flow_progress._update(PERSON, AGENT, lambda d: d.update(voices={
            'Grandma': {'emb': list(CHILD), 'n': 4, 'at': 1.0}}))
        _restart(device)
        _socket, finals = _open_mic(ONE_VOICE)
        assert 'tags=A ' in finals[0], finals


def _flow_progress_names(text):
    names = set()
    for group in re.findall(r'from\s+core\.flow_progress\s+import\s+(\([^)]*\)|[^\n]*)', text):
        names.update(re.findall(r'[A-Za-z_]\w*', group))
    return names


def test_nothing_but_voiceprint_and_flow_progress_reads_the_voices_key():
    """The profile is local and read by the identity code alone: no sync, no
    agent prompt, no page.  A source file reads it when it takes voices or
    set_voice from core.flow_progress, or takes the record itself (read,
    _update) and names the 'voices' key."""
    root = Path(__file__).resolve().parents[2]
    tracked = subprocess.run(['git', 'ls-files', '*.py'], cwd=root, capture_output=True,
                             text=True, check=True).stdout.split()
    readers = set()
    for name in tracked:
        if name.startswith('tests/') or name == 'core/flow_progress.py':
            continue
        try:
            text = (root / name).read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        if 'flow_progress' not in text:
            continue
        taken = _flow_progress_names(text)
        if (taken & {'voices', 'set_voice'}
                or re.search(r'flow_progress\.(voices|set_voice)\b', text)
                or (taken & {'read', '_update'} and re.search(r'[\'"]voices[\'"]', text))):
            readers.add(name)
    assert readers == {'integrations/audio/voiceprint.py'}, readers
