"""A turn's prompt parts never fail silently.

Owner rule (07-15): "all errors shd be propagated and thrown and seen in logs"
and "no exceptions shd be gulped silently".  A catch may stay so the turn goes
on, but it says why.  2489f3529 did this for the sing line; its review
(rv_2489) listed six more catches in the same three prompt builders that still
swallowed a failure with no trace:

- the draft's regional tone line
  (speculative_dispatcher._build_draft_classifier_prompt);
- REUSE's experience hints, the agent's personality block and the person's
  resonance profile (reuse_recipe.create_agents_for_user);
- the chat turn's agent settings and its learning hook
  (hart_intelligence_entry.get_ans).

Its review (rv_4bf1) found one more in REUSE, the StatusVerifier's date line,
and CREATE's copy of the resonance catch (create_recipe.create_agents), which
still passed over a missing module.

hartos-c9's audit of its own lane (12-06) found two more:
- the identity prompt's saved personality (agent_identity.build_identity_prompt);
- REUSE's recipe section, narrowed to the current action
  (reuse_recipe._recipe_section_for_action).
That audit's silent catches outside the prompt are covered in
test_a_fallback_says_why_it_fell_back.py.

Each case breaks one part and checks that the turn is still built without it
and that a warning carrying the traceback says why.  The resonance profile is
optional tuning: its absence logs at debug, in CREATE and REUSE alike.

Real: the four builders.  Faked: the part that fails; for get_ans also the
memory, tools, LLM and agent construction, and the agent run, which stops the
turn.

    python -m pytest tests/unit/test_a_turns_prompt_parts_never_fail_silently.py -q
"""
from __future__ import annotations

import logging
import os
import sys
from unittest.mock import MagicMock, Mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

# Fixtures reused from the files that already drive each builder.
from tests.unit.test_a_reuse_turn_never_tells_the_agent_it_is_the_person import (  # noqa: E402,F401
    KEPT, SELF_LINE, reuse_turn)
from tests.unit.test_an_agent_sings_with_sing_tags import (  # noqa: E402,F401
    SING_TAG_INSTRUCTION, TURN, dispatcher, turn_voice)
from tests.unit.test_create_loop_end_to_end import create_env  # noqa: E402,F401
from tests.unit.test_system_agent_persona_survives import _Stop, hie  # noqa: E402,F401


def _warned_with_traceback(records, words):
    """The one warning naming ``words`` carries the traceback."""
    said = [r for r in records if words in r.getMessage()]
    assert said, [r.getMessage() for r in records][-10:]
    assert said[0].levelno == logging.WARNING
    assert said[0].exc_info


def _warning_calls(mock, words):
    return [c for c in mock.call_args_list if words in str(c.args[0] if c.args else '')]


# 1. The draft ---------------------------------------------------------------

def test_a_draft_whose_tone_line_cannot_be_built_goes_on_and_says_why(
        dispatcher, monkeypatch, caplog):
    from core import agent_personality
    monkeypatch.setattr(agent_personality, 'get_regional_tone_prompt',
                        Mock(side_effect=RuntimeError('tone table unreadable')))
    with caplog.at_level(logging.WARNING):
        prompt = dispatcher._build_draft_classifier_prompt('vanakkam', preferred_lang='ta')
    assert 'respond as quickly as possible in Tamil.' in prompt
    _warned_with_traceback(caplog.records, 'tone line could not be built')


# 2. REUSE -------------------------------------------------------------------

def test_a_reuse_turn_whose_experience_hints_cannot_be_built_goes_on_and_says_why(
        reuse_turn, monkeypatch, caplog):
    from hartos import recipe_experience
    monkeypatch.setattr(recipe_experience, 'build_experience_hints',
                        Mock(side_effect=RuntimeError('experience unreadable')))
    with caplog.at_level(logging.WARNING):
        msg, kept = reuse_turn('executor_only')
    assert SELF_LINE in msg, msg[:400]
    assert len(kept) == KEPT['executor_only']
    assert 'No prior experience recorded.' in msg
    _warned_with_traceback(caplog.records, 'experience hints could not be built')


def test_a_reuse_turn_whose_personality_cannot_be_built_goes_on_and_says_why(
        reuse_turn, monkeypatch, caplog):
    from core import agent_personality
    monkeypatch.setattr(agent_personality, 'load_personality',
                        Mock(side_effect=RuntimeError('personality unreadable')))
    with caplog.at_level(logging.WARNING):
        msg, kept = reuse_turn('executor_only')
    assert SELF_LINE in msg, msg[:400]
    assert len(kept) == KEPT['executor_only']
    _warned_with_traceback(caplog.records, 'personality could not be built')


def test_a_reuse_turn_without_the_resonance_module_keeps_the_personality_and_says_so(
        reuse_turn, monkeypatch):
    """REUSE caught ImportError around the person's resonance profile with a
    bare pass; any other error was already logged (hartos-16, 11-09).  Both
    now reach the same debug line; the personality stays."""
    from core import agent_personality as ap
    import hartos.reuse_recipe as rr
    saved = ap.AgentPersonality(agent_name='speech.local.coach', role=ap.AGENT_ROLE,
                                persona_name='Coach', primary_traits=[], tone='warm-casual',
                                greeting_style='Hi!', self_awareness_prompt='')
    monkeypatch.setattr(ap, 'load_personality', lambda *a, **k: saved)
    monkeypatch.setitem(sys.modules, 'core.resonance_profile', None)
    # 'agent_logger' does not propagate once the CREATE module is imported.
    debug = Mock()
    monkeypatch.setattr(rr.tool_logger, 'debug', debug)
    msg, kept = reuse_turn('executor_only')
    assert 'You are Coach, an assistant who embodies these cultural traditions:' in msg, msg[:600]
    assert len(kept) == KEPT['executor_only']
    assert _warning_calls(debug, 'Resonance profile loading skipped'), debug.call_args_list[-10:]


def test_a_reuse_turn_whose_verifier_date_line_cannot_be_added_goes_on_and_says_why(
        reuse_turn, monkeypatch, caplog):
    import autogen
    real = autogen.ConversableAgent.update_system_message

    def refuse_the_date_line(self, system_message):
        # Only the date line: the verifier's judge view is written the same
        # way a few lines later, and is not this test's part.
        if self.name == 'StatusVerifier' and system_message.startswith('CURRENT DATE:'):
            raise RuntimeError('verifier message unwritable')
        return real(self, system_message)
    monkeypatch.setattr(autogen.ConversableAgent, 'update_system_message',
                        refuse_the_date_line)
    with caplog.at_level(logging.WARNING):
        msg, kept = reuse_turn('executor_only')
    assert SELF_LINE in msg, msg[:400]
    assert len(kept) == KEPT['executor_only']
    _warned_with_traceback(caplog.records, "verifier's date line could not be added")


# 3. The chat turn (get_ans) -------------------------------------------------

class _Ran(BaseException):
    """Raised by the stubbed agent run: the turn got that far.  Not an
    Exception, so get_ans's failure feedback (a real bridge call) is skipped."""


def _stub_the_turns_heavy_parts(hie, monkeypatch, identity):
    from core import resonance_profile
    monkeypatch.setattr(hie, 'build_identity_prompt', identity)
    monkeypatch.setattr(hie, 'get_memory', lambda *a, **k: MagicMock())
    monkeypatch.setattr(hie, 'get_tools', lambda *a, **k: [])
    monkeypatch.setattr(hie, 'CustomGPT', MagicMock())
    monkeypatch.setattr(hie, 'publish_chat_stage', lambda *a, **k: None)
    # The person's resonance profile is read and written on disk; not this test's part.
    monkeypatch.setattr(resonance_profile, 'get_or_create_profile',
                        Mock(side_effect=RuntimeError('not in this test')))
    warning = Mock()
    monkeypatch.setattr(hie.app.logger, 'warning', warning)
    return warning


def test_a_chat_turn_whose_agent_settings_cannot_be_read_goes_on_and_says_why(
        hie, monkeypatch):
    seen = {}

    def stop_at_identity(agent_config=None, *_a, **_k):
        seen['config'] = agent_config
        raise _Stop()

    warning = _stub_the_turns_heavy_parts(hie, monkeypatch, stop_at_identity)
    from core import cache_loaders
    monkeypatch.setattr(cache_loaders, 'load_agent_config',
                        Mock(side_effect=RuntimeError('settings unreadable')))
    with pytest.raises(_Stop):
        hie.get_ans(True, None, user_id='quiet_u1', query='hi', custom_prompt='',
                    preferred_lang='en')
    assert 'config' in seen and seen['config'] is None
    said = _warning_calls(warning, 'settings could not be read')
    assert said, warning.call_args_list
    assert said[0].kwargs.get('exc_info') is True


def test_a_chat_turn_whose_learning_hook_cannot_be_made_runs_without_it_and_says_why(
        hie, monkeypatch):
    warning = _stub_the_turns_heavy_parts(
        hie, monkeypatch, lambda *a, **k: 'You are a test agent.')
    executor = MagicMock()
    executor.return_value.run.side_effect = _Ran()
    for name in ('ConversationalChatAgent', 'LLMChain', 'CustomConvoOutputParser'):
        monkeypatch.setattr(hie, name, MagicMock())
    monkeypatch.setattr(hie, 'CustomAgentExecutor', executor)
    monkeypatch.setattr(hie, 'AgentInteractionIngestor',
                        Mock(side_effect=RuntimeError('hook unreadable')))
    monkeypatch.setattr(hie.get_ans, '_g10_callbacks_unsupported', False, raising=False)
    with pytest.raises(_Ran):
        hie.get_ans(True, None, user_id='quiet_u1', query='hi', custom_prompt='',
                    preferred_lang='en')
    run = executor.return_value.run
    assert run.call_count == 1
    assert run.call_args.args == ({'input': 'hi'},)
    assert 'callbacks' not in run.call_args.kwargs
    said = _warning_calls(warning, 'learning hook could not be made')
    assert said, warning.call_args_list
    assert said[0].kwargs.get('exc_info') is True


@pytest.mark.parametrize('heard, readable, told, warned', [
    (True, True, True, 0),
    (False, True, False, 0),
    (True, False, False, 1),
    (False, False, False, 1),
])
def test_a_chat_turn_is_told_how_to_sing_when_heard_and_says_why_when_it_cannot(
        hie, monkeypatch, turn_voice, heard, readable, told, warned):
    """The sing line in get_ans's prompt: a heard turn has it, a text turn
    does not, and an import that fails leaves it out with a warning that
    carries the traceback (rv_2489, 12-06: its only test was a source guard)."""
    seen = {}

    def record(tools, system_message=None, **_k):
        seen['prefix'] = system_message
        raise _Ran()

    warning = _stub_the_turns_heavy_parts(hie, monkeypatch, lambda *a, **k: 'IDENTITY')
    agent = MagicMock()
    agent.create_prompt.side_effect = record
    monkeypatch.setattr(hie, 'ConversationalChatAgent', agent)
    if not readable:
        monkeypatch.setitem(sys.modules, 'integrations.channels.media.tts_text_normalizer', None)
    turn_voice({'turn': TURN, 'avatar_id': None, 'media_mode': 'audio', 'language': 'en'}
               if heard else None)
    with pytest.raises(_Ran):
        hie.get_ans(True, None, user_id='sing_u1', query='sing me a rhyme',
                    custom_prompt='ctx', preferred_lang='en')
    assert (SING_TAG_INSTRUCTION in seen['prefix']) is told
    said = _warning_calls(warning, 'sing line could not be read')
    assert len(said) == warned, warning.call_args_list
    assert all(c.kwargs.get('exc_info') is True for c in said)


# 4. CREATE ------------------------------------------------------------------

def test_a_create_turn_without_the_resonance_module_builds_its_agents_and_says_so(
        create_env, monkeypatch):
    """CREATE caught ImportError around the person's resonance profile with a
    bare pass ahead of its debug line (rv_4bf1 N1); now both reach it."""
    from hartos.helper import Action
    from tests.unit.test_create_loop_end_to_end import ACTIONS, PROMPT_ID, UP, USER_ID
    cr = create_env.cr
    # The flow's actions, as recipe() hands them to create_agents.
    cr.user_tasks[UP] = Action(list(ACTIONS))
    monkeypatch.setitem(sys.modules, 'core.resonance_profile', None)
    # 'agent_logger' does not propagate once the CREATE module is imported.
    debug = Mock()
    monkeypatch.setattr(cr.tool_logger, 'debug', debug)
    with create_env.app.app_context():
        out = cr.create_agents(USER_ID, 'Summarise three sources on local AI costs',
                               PROMPT_ID)
    assert out[6]['assistant'] is not None
    assert _warning_calls(debug, 'Resonance profile loading skipped'), debug.call_args_list[-10:]


# 5. hartos-c9's audit of its own lane (12-06) --------------------------------

def test_an_identity_whose_saved_personality_cannot_be_read_is_built_from_its_settings_and_says_why(
        monkeypatch, caplog):
    """build_identity_prompt read the agent's saved personality inside a
    catch that fell back to the config's own and logged nothing.
    load_personality already answers None for a missing file and warns on its
    own load errors, so a raise that reaches this catch is unexpected."""
    from core import agent_personality
    from hartos.agent_identity import build_identity_prompt
    monkeypatch.setattr(agent_personality, 'load_personality',
                        Mock(side_effect=RuntimeError('personality file unreadable')))
    with caplog.at_level(logging.WARNING):
        prompt = build_identity_prompt({'prompt_id': '90210', 'name': 'Story Spinner',
                                        'goal': 'tell stories',
                                        'personality': {'tone': 'warm-casual'}})
    assert 'Your purpose: tell stories.' in prompt, prompt[:600]
    _warned_with_traceback(caplog.records, 'saved personality could not be read')


class _RecipeThatCannotBeMeasured:
    """A recipe list that is present but cannot be measured."""

    def __bool__(self):
        return True

    def __len__(self):
        raise RuntimeError('recipe list unreadable')


def test_a_reuse_turn_whose_recipe_section_cannot_be_narrowed_sends_the_whole_prompt_and_says_why(
        caplog):
    """_recipe_section_for_action (the D6 trim) hands back the whole prompt
    when narrowing fails, so it can never kill a turn.  It now also says why."""
    import hartos.reuse_recipe as rr
    msg = ('You carry out one action.<recipeStart><generalized_functionsStart>'
           '[1, 2, 3]<generalized_functionsEnd><recipeEnd>')
    with caplog.at_level(logging.WARNING):
        assert rr._recipe_section_for_action(msg, _RecipeThatCannotBeMeasured(), 2) == msg
    _warned_with_traceback(caplog.records, 'recipe section could not be narrowed')
