"""A voice is named by a persona only where the camera chooses between personas.

Live 18 Dec 2026, installed build #56, the owner speaking: three finals sent
to the agent carried the tags "Speech Companion", "A" and "B".  The one voice
profile on the device was his own account's, under agent 1793371954882's only
listed persona, "Speech Companion" (n=51).  That agent lists one persona, so
the camera's "who is talking" question had one possible answer, and
ResonanceIdentifier.bind_by_sight bound the first voice seen talking to it:
the signed-in-voice rule the owner excluded on 30 Nov.  With one listed
persona place_persona already decides whose place a run uses; the camera is
not choosing.

Pinned here, on the real bind_by_sight and the real voiceprint.hear with the
agent's prompt file and the flow_progress record on a scratch disk (the
`device` of test_a_voice_profile_outlives_a_restart); faked: the current
agent, the vision service, the speaker model.

The guards for agents that list several personas are the three existing
suites (test_the_first_voice_is_bound_by_sight,
test_a_voice_profile_outlives_a_restart,
test_a_known_persona_voice_is_named_by_its_persona): unchanged, green.
"""
import json
import time

from core import flow_progress
from core import resonance_identifier as ri
from integrations.audio import voiceprint
from tests.unit.test_a_known_persona_voice_is_named_by_its_persona import (
    AGENT, CHILD, PERSON, _turn)
from tests.unit.test_a_voice_profile_outlives_a_restart import device  # noqa: F401

ROLE = 'Speech Companion'
#: Two seconds of PCM16: over voiceprint.MIN_SECONDS.
VOICED = b'\x10\x00' * (2 * voiceprint.SAMPLE_RATE)


def _one_persona(tmp_prompts):
    (tmp_prompts / f'{AGENT}.json').write_text(
        json.dumps({'personas': [{'name': ROLE, 'description': 'talks to the child'}]}),
        encoding='utf-8')
    import core.cache_loaders as cache_loaders
    cache_loaders._agent_config_cache.clear()


class _Store:
    def frames_between(self, person, t0, t1):
        return [((t0 + t1) / 2.0, b'frame')]


class _Vision:
    def __init__(self, who):
        self.store, self.who, self.asked = _Store(), who, 0

    def ask_frame(self, frame, prompt):
        self.asked += 1
        return '{"someone_in_view": true, "talking": "yes", "who": "%s"}' % self.who


def test_the_only_persona_of_an_agent_is_never_bound_by_sight(device, monkeypatch, tmp_path):
    """T1.  RED at HARTOS 80bbed28e: bound 'Speech Companion', camera asked once."""
    from integrations.social import consent_service
    from integrations.vision import vision_service
    _one_persona(tmp_path / 'prompts')
    vision = _Vision(ROLE)
    monkeypatch.setattr(consent_service, 'turned_off_for', lambda kind, agent: False)
    monkeypatch.setattr(vision_service, 'running_vision_services', lambda: [vision])
    monkeypatch.setattr(voiceprint, '_embed_samples', lambda extractor, samples: list(CHILD))
    _turn()
    got = ri.ResonanceIdentifier().bind_by_sight(PERSON, VOICED, 1.0, 2.0)
    assert got is None
    assert vision.asked == 0
    assert not (device.profiles.get((PERSON, AGENT)) or {})
    assert not (flow_progress.read(PERSON, AGENT).get('voices') or {})


def test_a_profile_saved_under_an_agents_only_persona_names_no_voice(device, monkeypatch,
                                                                    tmp_path):
    """T2.  RED at HARTOS 80bbed28e: the voice was named 'Speech Companion'
    and the saved profile grew.  The entry stays on disk as it was."""
    _one_persona(tmp_path / 'prompts')
    monkeypatch.setattr(voiceprint, '_embed_samples', lambda extractor, samples: list(CHILD))
    at = time.time()
    flow_progress.set_voice(PERSON, AGENT, ROLE, {'emb': list(CHILD), 'n': 51, 'at': at}, [ROLE])
    before = json.dumps(flow_progress.read(PERSON, AGENT).get('voices'), sort_keys=True)
    _turn()
    told = voiceprint.hear(PERSON, VOICED, 'hello there', agent=AGENT)
    assert told is not None
    assert not told.get('persona')
    assert told['voice'] != ROLE and len(told['voice']) == 1
    assert json.dumps(flow_progress.read(PERSON, AGENT).get('voices'), sort_keys=True) == before
