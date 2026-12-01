"""The agent opens with the greeting its plan writer wrote, not a template.

MEASURED 2026-11-30 on the owner's desktop: agents 358 (news), 359 (story),
360 (podcast) and 361 (Tamil speech) all carry, in their config, the
'personality' block the plan writer was asked for (gather_agentdetails:
"greeting_style": "A warm, personalized opening line for this agent"), e.g.
359 "Goodnight, little one. Let's drift into a story together." and 361
"Hello friend! Ready to learn some Tamil words with me?".  Their saved
<id>_personality.json holds the warm-casual template instead ("Hey there!
I'm write.local.ember, and I'm genuinely excited to work with you on
this."), because CREATE built it with generate_personality(role, goal,
agent_name), which never reads the config, and every prompt reads that file
(load_personality).  Live 11-30 06:38 IST the news agent's first message
opened "Hi there! I'm Daily News Channel, and I'm genuinely excited to work
with you on this." (#332).

load_personality now takes the greeting, tone and traits from the config's
written block, beside the saved file; the name and role stay the saved
file's (spoken_name's rule, review of f3db01f44).

    python -m pytest tests/unit/test_the_agent_speaks_its_written_greeting.py -q
"""
from __future__ import annotations

import json
import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import agent_personality as ap  # noqa: E402
from tests.unit.test_the_agent_personality_is_the_agents_own import (  # noqa: E402,F401
    PROMPT_ID, create_env, pipelines)

WRITTEN = {'primary_traits': ['Hygge', 'Aloha'], 'tone': 'playful-encouraging',
           'greeting_style': "Goodnight, little one. Let's drift into a story together.",
           'identity': 'A gentle storyteller.'}
TEMPLATE = "Hey there! I'm write.local.ember, and I'm genuinely excited to work with you on this."


def _saved(tmp_path, pid='359', config_personality=WRITTEN):
    """A canned personality file as CREATE saved it on 11-29/30, and the
    agent's config beside it."""
    ap.save_personality(pid, ap.AgentPersonality(
        agent_name='write.local.ember', role='assistant', persona_name='write.local.ember',
        primary_traits=['Ubuntu'], tone='warm-casual', greeting_style=TEMPLATE),
        base_dir=str(tmp_path))
    config = {'name': 'Bedtime Story Narrator', 'agent_name': 'write.local.ember'}
    if config_personality is not None:
        config['personality'] = config_personality
    (tmp_path / f'{pid}.json').write_text(json.dumps(config), encoding='utf-8')


class TestLoadPersonalityTakesTheWrittenBlock:

    @pytest.fixture(autouse=True)
    def _configs_here(self, tmp_path, monkeypatch):
        """The one config loader (core.cache_loaders.load_agent_config) reads
        this test's dir, with an empty cache."""
        from core import cache_loaders
        monkeypatch.setattr(cache_loaders, 'PROMPTS_DIR', str(tmp_path))
        monkeypatch.setattr(cache_loaders, '_agent_config_cache', {})

    def test_the_written_greeting_tone_and_traits_win(self, tmp_path):
        _saved(tmp_path)
        p = ap.load_personality('359', base_dir=str(tmp_path))
        assert p.greeting_style == WRITTEN['greeting_style']
        assert p.tone == 'playful-encouraging'
        assert p.primary_traits == ['Hygge', 'Aloha']

    def test_the_name_and_role_stay_the_saved_files(self, tmp_path):
        _saved(tmp_path)
        p = ap.load_personality('359', base_dir=str(tmp_path))
        assert p.persona_name == 'write.local.ember'
        assert p.role == 'assistant'

    def test_a_config_with_no_written_block_keeps_the_saved_file(self, tmp_path):
        _saved(tmp_path, config_personality=None)
        p = ap.load_personality('359', base_dir=str(tmp_path))
        assert p.greeting_style == TEMPLATE and p.tone == 'warm-casual'
        assert p.primary_traits == ['Ubuntu']

    def test_an_unusable_written_field_keeps_the_saved_value(self, tmp_path):
        _saved(tmp_path, config_personality={'greeting_style': '   ', 'tone': 7,
                                             'primary_traits': 'Hygge'})
        p = ap.load_personality('359', base_dir=str(tmp_path))
        assert p.greeting_style == TEMPLATE
        assert p.tone == 'warm-casual'
        assert p.primary_traits == ['Ubuntu']

    @pytest.mark.parametrize('written, kept', [
        (['Clarity', 'Hygge (warmth and safety)'], ['Ubuntu']),
        (['Clarity', 'Aloha', 'Sisu'], ['Aloha', 'Sisu']),
    ])
    def test_only_trait_names_the_catalog_knows_are_taken(self, tmp_path, written, kept):
        """Measured 11-30: 35 of 298 written trait names on the desktop are
        not catalog names ('Clarity', 'Hygge (warmth and safety)');
        build_personality_prompt drops those, so they never replace real ones."""
        _saved(tmp_path, config_personality=dict(WRITTEN, primary_traits=written))
        assert ap.load_personality('359', base_dir=str(tmp_path)).primary_traits == kept

    def test_an_unreadable_config_keeps_the_saved_file(self, tmp_path):
        _saved(tmp_path)
        (tmp_path / '359.json').write_text('{not json', encoding='utf-8')
        p = ap.load_personality('359', base_dir=str(tmp_path))
        assert p.greeting_style == TEMPLATE

    def test_no_saved_file_is_still_none(self, tmp_path):
        (tmp_path / '359.json').write_text(json.dumps({'personality': WRITTEN}), encoding='utf-8')
        assert ap.load_personality('359', base_dir=str(tmp_path)) is None


class TestTheWrittenGreetingSaysOneName:
    """Review of 280f1f49e, M1: a written greeting is free text and can name
    the agent by the name part of its internal agent_name (the plan format
    is "skill.region.name").  Measured: agent 1795008854159 ('Quick Research
    Brief', research.local.luna) opened "Got it. I'm Luna here ..." while
    its prompt said "You are Quick Research Brief"."""

    LUNA = "Got it. I'm Luna here to get you the quick facts you asked for."

    def _luna(self, greeting=None, agent_name='research.local.luna'):
        return ap.AgentPersonality(agent_name=agent_name, role='assistant',
                                   persona_name=agent_name, primary_traits=[],
                                   tone='warm-casual',
                                   greeting_style=greeting or self.LUNA)

    def test_the_internal_name_part_becomes_the_spoken_name(self):
        assert ap.spoken_greeting(self._luna(), 'Quick Research Brief') == (
            "Got it. I'm Quick Research Brief here to get you the quick facts you asked for.")

    def test_a_personality_kept_as_a_dict_is_read_the_same(self):
        """The casual identity path passes the config's block as a dict."""
        who = {'agent_name': 'research.local.luna', 'greeting_style': self.LUNA}
        assert "I'm Quick Research Brief here" in ap.spoken_greeting(who, 'Quick Research Brief')

    def test_the_prompt_says_the_spoken_name_once(self):
        named = ap.with_spoken_name(self._luna(), 'Quick Research Brief', agent_id='1795008854159')
        prompt = ap.build_personality_prompt(named)
        opening = _opening(prompt)
        assert opening == ("Got it. I'm Quick Research Brief here to get you the quick "
                           "facts you asked for."), opening
        assert 'Luna' not in prompt

    def test_an_underscored_name_part_is_read_as_words(self):
        p = self._luna("I'm Syllable Coach, let's clap the beats!", 'skill.local.syllable_coach')
        assert ap.spoken_greeting(p, 'Ball Game') == "I'm Ball Game, let's clap the beats!"

    def test_the_word_used_as_a_common_noun_stays(self):
        p = self._luna("Your news scout has today's top stories.", 'research.local.scout')
        assert ap.spoken_greeting(p, 'Daily News Channel') == p.greeting_style

    @pytest.mark.parametrize('agent_name, greeting', [
        # The plan format's own placeholder: 525 desktop agents are literally
        # 'skill.local.name' (review of 616c58b28).
        ('speech_coach_ball.local.name', 'Name the colour of the ball with me!'),
        # A two-part id that ends in its region, not a name (11 desktop agents).
        ('spoken-english-coach.local', 'Local phrases first, then the rest.'),
        # A generated id (hart_intelligence_entry 'auto.agentNNNN', ~150 agents).
        ('auto.agent4201', 'Agent4201 is ready to help.'),
    ])
    def test_an_id_with_no_name_part_changes_nothing(self, agent_name, greeting):
        p = self._luna(greeting, agent_name)
        assert ap.spoken_greeting(p, 'English Buddy') == greeting

    def test_an_adjective_noun_id_keeps_its_name_part(self):
        """The standard local agent name is adjective.noun
        (integrations/social/agent_naming): 'swift.falcon' names 'Falcon'
        (review of 1608c33f2: it said two names again)."""
        p = self._luna("I'm Falcon, your research buddy.", 'swift.falcon')
        assert ap.spoken_greeting(p, 'English Buddy') == "I'm English Buddy, your research buddy."

    def test_a_part_inside_the_spoken_name_is_never_doubled(self):
        p = self._luna("I'm Luna, ready when you are.")
        assert ap.spoken_greeting(p, 'Luna Helper') == p.greeting_style
        named = ap.with_spoken_name(p, 'Luna Helper', agent_id='7')
        assert _opening(ap.build_personality_prompt(named)) == p.greeting_style


def _opening(system_message):
    for line in str(system_message or '').splitlines():
        if line.strip().startswith('- Opening:'):
            return line.split('- Opening:', 1)[1].strip()
    raise AssertionError('no Opening line in the system message')


def _write_block(create_env):
    path = create_env.prompts / f'{PROMPT_ID}.json'
    record = json.loads(path.read_text(encoding='utf-8'))
    record['personality'] = WRITTEN
    path.write_text(json.dumps(record), encoding='utf-8')


def test_create_and_reuse_open_with_the_written_greeting(pipelines, create_env):
    """A new agent: CREATE saves its personality, both prompts open with the
    greeting its plan writer wrote."""
    _write_block(create_env)
    assert _opening(pipelines.create().system_message) == WRITTEN['greeting_style']
    assert _opening(pipelines.reuse().system_message) == WRITTEN['greeting_style']


def test_an_agent_saved_with_the_template_opens_with_its_written_greeting(
        pipelines, create_env):
    """The 358-361 case: the template file already on disk, the written
    block in the config; the REUSE prompt opens with the written greeting."""
    _write_block(create_env)
    ap.save_personality(str(PROMPT_ID), ap.AgentPersonality(
        agent_name='speech.local.coach', role='assistant', persona_name='speech.local.coach',
        primary_traits=['Ubuntu'], tone='warm-casual',
        greeting_style="Hey there! I'm speech.local.coach, and I'm genuinely excited "
                       "to work with you on this."))
    assert _opening(pipelines.reuse().system_message) == WRITTEN['greeting_style']
