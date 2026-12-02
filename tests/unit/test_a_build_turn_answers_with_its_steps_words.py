"""The person's own build turn answers with the words its last step wrote.

MEASURED live 2026-11-30 13:26 IST on the owner's tablet (agent 365 'Quick
Lesson', one plain-text step, no tools; request 5c090953): the creator's
first topic, "why do leaves change colour in autumn", ran the build.  The
Assistant wrote the lesson at 13:26:22, the completion gate accepted it as the
step's receipt (evidence kind 'user_visible_result'), the recipe was saved at
13:26:27, and /chat's Phase 2 answered recipe()'s 'Agent Created Successfully'.
The tablet showed only that notice: the lesson went out on the desktop's SSE
stream alone.  A step that SENDS its output reaches the person through the
send (Sentence Coach's corrections did); a step whose output is its own
writing never did.

Now, on the person's own build turn (not a build resuming on the agent's own
input), when the last step of the last flow was closed on THIS turn by the
Assistant's written answer (lifecycle_hooks.committed_answer_words, bounded to
records made since the turn began), those words are the reply.  The notice
stays for a send-closed step (the send reached them), a save step, a resumed
build, and anything unreadable.  Agent_status stays 'completed': the clients
key on it, never on the notice's text (Nunba web NunbaChatProvider.jsx:884,
chatbot_routes.py:3850, Android AbstractChatActivity.java:7604).

Forward fix after the review of 4b889d5b5 (rv_4b88, REJECTED, F1 confirmed
by probe): Phase 2 read those words AFTER recipe() returned, and by then
recipe()'s finish had built the timer agents (create_time_agents_and_create_
scheduled_jobs -> create_time_agents), which register the timer group chat
under the same '{user_id}_{prompt_id}' key.  The receipt resolved against
that chat, the read gave None, and every finished build still answered the
notice (live again 11-30 14:09 IST, agent 366).  recipe() now reads them
itself, right after the build's rounds return and before its finish, and
carries them for the turn (create_recipe.build_turn_words); Phase 2 answers
with what it carries.  TestTheWordsOutliveTheBuildsFinish runs the real
Phase 2 block over the real recipe() finish and the real create_time_agents
(only the tool-schema boundary, which this venv cannot build, is stubbed, as
the reviewer's probe did).

    python -m pytest tests/unit/test_a_build_turn_answers_with_its_steps_words.py -q
"""
from __future__ import annotations

import hashlib
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from hartos import lifecycle_hooks as lh  # noqa: E402
from tests.unit.test_an_unfinished_agent_never_takes_the_persons_words import (  # noqa: E402
    _GOAL, _LABEL, _PID, _TURN, _block, _names)

UID = 'u1'
UP = f'{UID}_{_PID}'
NOTICE = 'Agent Created Successfully'
LESSON = ("Leaves change colour in autumn because shorter days stop them making "
          "green chlorophyll, so the yellow and orange pigments show through.")
STEP = ("Write a short simple lesson about the topic the learner sent: a one-line "
        "answer, three easy points, one everyday example and one fact.")
DISPATCH = f'Execute Action 1: {STEP}'
SENT = 'Here is your lesson about leaves.'


def _sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _record(words, index, when, kind='user_visible_result'):
    """One durable record as _record_verifier_evidence writes it."""
    rec = {'agent': 'StatusVerifier', 'verdict': True, 'action_id': 1,
           'evidence': {'message_index': index, 'kind': kind},
           'receipt_sha256': _sha(words), 'receipt_role': 'user',
           'receipt_agent': 'Assistant'}
    if when is not None:
        rec['timestamp'] = when.isoformat()
    return rec


def _world(*records, log=None):
    task = SimpleNamespace(result=None,
                           context={'verification_evidence': list(records)})
    lh.register_ledger_for_session(UP, SimpleNamespace(tasks={'action_1': task}))
    log = log if log is not None else [
        {'role': 'user', 'name': 'ChatInstructor', 'content': DISPATCH},
        {'role': 'user', 'name': 'Assistant', 'content': LESSON}]
    lh.register_groupchat_for_session(UP, SimpleNamespace(messages=list(log), agents=[]))


@pytest.fixture
def registries(monkeypatch):
    monkeypatch.setattr(lh, '_ledger_registry', {})
    monkeypatch.setattr(lh, '_groupchat_registry', {})


NOW = datetime(2026, 11, 30, 7, 56, 11, tzinfo=timezone.utc)
TURN_BEGAN = NOW - timedelta(seconds=11)


# ── lifecycle_hooks.committed_answer_words: bounded to this turn ────────────

class TestTheWordsAreThisTurns:

    def test_a_record_made_this_turn_gives_its_words(self, registries):
        _world(_record(LESSON, 1, NOW))
        assert lh.committed_answer_words(UP, 1, since=TURN_BEGAN) == LESSON

    def test_a_record_from_before_the_turn_gives_nothing(self, registries):
        _world(_record(LESSON, 1, TURN_BEGAN - timedelta(minutes=3)))
        assert lh.committed_answer_words(UP, 1, since=TURN_BEGAN) is None

    def test_a_record_with_no_time_cannot_be_shown_to_be_this_turns(self, registries):
        _world(_record(LESSON, 1, None))
        assert lh.committed_answer_words(UP, 1, since=TURN_BEGAN) is None

    def test_without_since_the_rule_is_unchanged(self, registries):
        _world(_record(LESSON, 1, TURN_BEGAN - timedelta(minutes=3)))
        assert lh.committed_answer_words(UP, 1) == LESSON


# ── create_recipe.build_turn_answer: the last step of the last flow ─────────

def _config(*flows):
    return {'flows': [{'persona': 'Learner', 'actions': list(acts)} for acts in flows]}


@pytest.fixture
def build_turn_answer(registries, monkeypatch):
    from hartos import create_recipe as cr
    return cr, monkeypatch


class TestTheBuildsLastStep:

    def test_the_last_steps_written_answer_is_the_turns_answer(self, build_turn_answer):
        cr, mp = build_turn_answer
        mp.setattr(cr, 'get_prompt_config_json', lambda pid: _config([STEP]))
        _world(_record(LESSON, 1, NOW))
        assert cr.build_turn_answer(UID, _PID, since=TURN_BEGAN) == LESSON

    def test_a_step_closed_by_its_send_answers_nothing(self, build_turn_answer):
        """The send reached the person already; its newest record is the
        send's, so the notice stays and nothing is said twice."""
        cr, mp = build_turn_answer
        mp.setattr(cr, 'get_prompt_config_json', lambda pid: _config([STEP]))
        _world(_record(LESSON, 1, NOW),
               _record(SENT, 2, NOW, kind='tool_receipt'))
        assert cr.build_turn_answer(UID, _PID, since=TURN_BEGAN) is None

    def test_it_reads_the_last_flows_last_step(self, build_turn_answer):
        cr, mp = build_turn_answer
        mp.setattr(cr, 'get_prompt_config_json',
                   lambda pid: _config(['greet', 'ask'], [STEP]))
        seen = []
        mp.setattr(lh, 'committed_answer_words',
                   lambda up, aid, since=None: seen.append((up, aid, since)) or LESSON)
        assert cr.build_turn_answer(UID, _PID, since=TURN_BEGAN) == LESSON
        assert seen == [(UP, 1, TURN_BEGAN)]

    def test_an_agent_with_no_steps_answers_nothing(self, build_turn_answer):
        cr, mp = build_turn_answer
        mp.setattr(cr, 'get_prompt_config_json', lambda pid: {'flows': []})
        assert cr.build_turn_answer(UID, _PID, since=TURN_BEGAN) is None

    def test_an_unreadable_config_answers_nothing(self, build_turn_answer):
        cr, mp = build_turn_answer

        def _broken(pid):
            raise ValueError('config not readable')
        mp.setattr(cr, 'get_prompt_config_json', _broken)
        assert cr.build_turn_answer(UID, _PID, since=TURN_BEGAN) is None


# ── recipe(): the words are read before the build's finish moves its chat ──

def _no_dispatch_module(monkeypatch):
    import types
    fake = types.ModuleType('integrations.agent_engine.dispatch')
    fake.mark_create_start = lambda **k: None
    fake.mark_create_end = lambda: None
    monkeypatch.setitem(sys.modules, 'integrations.agent_engine.dispatch', fake)


@pytest.fixture
def real_finish(registries, monkeypatch, tmp_path):
    """recipe() as it runs, its build rounds replaced by what they leave on a
    build whose one plain-text step the Assistant answered: the step's
    record in the ledger, the answer in the build's group chat, and the
    build marked done (_finish_flow's scheduler_check).  Everything after the
    rounds is real: the timer agents, the job review, the reply.  Stubbed:
    the agent-db PATCH (network) and the tool-schema registration this venv
    cannot build (pydantic ForwardRef on 3.12.3; rv_4b88 probe3)."""
    from flask import Flask
    from hartos import create_recipe as cr
    import core.agent_tools as cat
    import core.agent_tool_menu as catm

    ctx = Flask('build-turn-finish').app_context()
    ctx.push()
    monkeypatch.setattr(cr.helper_fun, 'PROMPTS_DIR', str(tmp_path))
    (tmp_path / f'{_PID}_0_recipe.json').write_text(
        '{"status": "completed", "actions": []}', encoding='utf-8')
    monkeypatch.setattr(cr, 'get_prompt_config_json', lambda pid: _config([STEP]))
    monkeypatch.setattr(cr.helper_fun, 'load_agent_data_from_file', lambda *a, **k: None)
    monkeypatch.setattr(cr, 'update_agent_creation_to_db', lambda pid: None)
    monkeypatch.setattr(cat, 'register_core_tools', lambda *a, **k: None)
    monkeypatch.setattr(catm, 'fit_background_leg', lambda *a, **k: None)
    for cache, key, value in ((cr.user_tasks, UP, SimpleNamespace()),
                              (cr.scheduler_check, UP, False),
                              (cr.time_agents, UP, None),
                              (cr.time_actions, UP, None),
                              (cr.final_recipe, _PID, None),
                              (cr.request_id_list, UP, None)):
        monkeypatch.setitem(cache, key, value)
    token = cr.build_turn_words.set(None) if hasattr(cr, 'build_turn_words') else None
    build_chat = SimpleNamespace(messages=[
        {'role': 'user', 'name': 'ChatInstructor', 'content': DISPATCH},
        {'role': 'user', 'name': 'Assistant', 'content': LESSON}], agents=[])

    def rounds(*records, write=True, done=True):
        """The build's rounds: register the ledger and the build chat, have
        the completion gate record the answer (the real writer), end the
        build.  ``records``: older records already on the step."""
        def _rounds(user_id, text, prompt_id, *a, **k):
            task = SimpleNamespace(result=None,
                                   context={'verification_evidence': list(records)})
            lh.register_ledger_for_session(
                UP, SimpleNamespace(tasks={'action_1': task}, save=lambda: True))
            lh.register_groupchat_for_session(UP, build_chat)
            if write:
                assert lh._record_verifier_evidence(
                    UP, 1, {'evidence': {'message_index': 1,
                                         'kind': 'user_visible_result'}})
            if done:
                cr.scheduler_check[UP] = True
                return 'Agent created successfully'
            return 'Which topic would you like?'
        monkeypatch.setattr(cr, 'get_response_group', _rounds)

    yield cr, rounds, build_chat
    if token is not None:
        cr.build_turn_words.reset(token)
    ctx.pop()


def _phase2_over_the_real_recipe(monkeypatch, cr):
    """The real Phase 2 block, its recipe() the real one."""
    _no_dispatch_module(monkeypatch)
    ns = _names(NOTICE, [], _in_review=True, _in_convo=False,
                recipe=cr.recipe, build_turn_answer=cr.build_turn_answer,
                build_turn_words=getattr(cr, 'build_turn_words', None))
    exec(_block('_in_review and not _in_convo', '_phase2_turn'), ns)
    return ns['_phase2_turn']()


class TestTheWordsOutliveTheBuildsFinish:

    def test_the_finished_builds_reply_is_the_lesson(self, real_finish, monkeypatch):
        """F1 of rv_4b88: the timer agents take the session's chat slot, and
        the person still gets the lesson, not the notice."""
        cr, rounds, build_chat = real_finish
        rounds()
        text, payload = _phase2_over_the_real_recipe(monkeypatch, cr)
        assert lh.get_registered_groupchat(UP) is not build_chat, (
            'the finish did not run: the timer chat never took the slot')
        assert text == LESSON, text
        assert payload['Agent_status'] == 'completed'

    def test_an_answer_recorded_before_this_turn_is_not_the_reply(
            self, real_finish, monkeypatch):
        """The step's only record is an earlier run's: the notice stays."""
        cr, rounds, _ = real_finish
        rounds(_record(LESSON, 1, NOW), write=False)
        text, _payload = _phase2_over_the_real_recipe(monkeypatch, cr)
        assert text == NOTICE, text

    def test_a_turn_that_ends_nothing_carries_no_words(self, real_finish):
        """recipe() clears what an earlier turn on this thread carried."""
        cr, rounds, _ = real_finish
        cr.build_turn_words.set('an earlier turn\'s lesson')
        rounds(write=False, done=False)
        assert cr.recipe(UID, 'cricket', _PID, None, 'req-2') == 'Which topic would you like?'
        assert cr.build_turn_words.get() is None


# ── /chat Phase 2: the real block ───────────────────────────────────────────

class _Carried:
    """create_recipe.build_turn_words as Phase 2 sees it: what recipe()
    carried for this turn, and how often it was read."""

    def __init__(self, words):
        self.words, self.reads = words, 0

    def get(self):
        self.reads += 1
        return self.words


def _phase2(monkeypatch, answer, saved=False):
    _no_dispatch_module(monkeypatch)
    carried = _Carried(answer)
    calls = []
    ns = _names(NOTICE, calls, _in_review=True, _in_convo=False,
                build_turn_words=carried)
    if saved:
        ns['resume_build_input'][UP] = {'input': _GOAL, 'label': f'"{_LABEL}"'}
    exec(_block('_in_review and not _in_convo', '_phase2_turn'), ns)
    text, payload = ns['_phase2_turn']()
    return text, payload, carried


class TestThePersonsBuildTurnReply:

    def test_the_steps_words_are_the_reply(self, monkeypatch):
        text, payload, carried = _phase2(monkeypatch, LESSON)
        assert text == LESSON, text
        assert payload['Agent_status'] == 'completed'
        assert carried.reads == 1, carried.reads

    def test_no_written_answer_keeps_the_notice(self, monkeypatch):
        text, payload, _ = _phase2(monkeypatch, None)
        assert text == NOTICE, text
        assert payload['Agent_status'] == 'completed'

    def test_a_resumed_build_keeps_the_notice_and_reads_nothing(self, monkeypatch):
        """A build resuming on the agent's own input answered that input,
        not this person (text_is_the_persons False): its words are no reply."""
        text, payload, carried = _phase2(monkeypatch, LESSON, saved=True)
        assert text == NOTICE, text
        assert carried.reads == 0, carried.reads
        assert payload['Agent_status'] == 'completed'

    def test_the_persons_turn_reached_recipe_as_before(self, monkeypatch):
        """Nothing about the run itself changes: recipe() still gets the
        person's words exactly as it did."""
        _no_dispatch_module(monkeypatch)
        calls = []
        ns = _names(NOTICE, calls, _in_review=True, _in_convo=False,
                    build_turn_words=_Carried(LESSON))
        exec(_block('_in_review and not _in_convo', '_phase2_turn'), ns)
        ns['_phase2_turn']()
        assert calls == [((UID, _TURN, _PID, None, 'req-person-1'),
                          {'autonomous': True})], calls
