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


# ── /chat Phase 2: the real block ───────────────────────────────────────────

def _phase2(monkeypatch, answer, saved=False):
    import types
    fake = types.ModuleType('integrations.agent_engine.dispatch')
    fake.mark_create_start = lambda **k: None
    fake.mark_create_end = lambda: None
    monkeypatch.setitem(sys.modules, 'integrations.agent_engine.dispatch', fake)
    asked = []

    def _answer(uid, pid, since=None):
        asked.append((uid, pid, since))
        return answer

    calls = []
    ns = _names(NOTICE, calls, _in_review=True, _in_convo=False,
                build_turn_answer=_answer)
    if saved:
        ns['resume_build_input'][UP] = {'input': _GOAL, 'label': f'"{_LABEL}"'}
    exec(_block('_in_review and not _in_convo', '_phase2_turn'), ns)
    text, payload = ns['_phase2_turn']()
    return text, payload, asked


class TestThePersonsBuildTurnReply:

    def test_the_steps_words_are_the_reply(self, monkeypatch):
        text, payload, asked = _phase2(monkeypatch, LESSON)
        assert text == LESSON, text
        assert payload['Agent_status'] == 'completed'
        assert len(asked) == 1 and asked[0][:2] == (UID, _PID), asked

    def test_the_answer_is_bounded_to_this_turn(self, monkeypatch):
        before = datetime.now(timezone.utc)
        _, _, asked = _phase2(monkeypatch, LESSON)
        since = asked[0][2]
        assert isinstance(since, datetime) and since.tzinfo is not None, since
        assert before <= since <= datetime.now(timezone.utc), since

    def test_no_written_answer_keeps_the_notice(self, monkeypatch):
        text, payload, _ = _phase2(monkeypatch, None)
        assert text == NOTICE, text
        assert payload['Agent_status'] == 'completed'

    def test_a_resumed_build_keeps_the_notice_and_asks_nothing(self, monkeypatch):
        """A build resuming on the agent's own input answered that input,
        not this person (text_is_the_persons False): its words are no reply."""
        text, payload, asked = _phase2(monkeypatch, LESSON, saved=True)
        assert text == NOTICE, text
        assert asked == [], asked
        assert payload['Agent_status'] == 'completed'

    def test_the_persons_turn_reached_recipe_as_before(self, monkeypatch):
        """Nothing about the run itself changes: recipe() still gets the
        person's words exactly as it did."""
        import types
        fake = types.ModuleType('integrations.agent_engine.dispatch')
        fake.mark_create_start = lambda **k: None
        fake.mark_create_end = lambda: None
        monkeypatch.setitem(sys.modules, 'integrations.agent_engine.dispatch', fake)
        calls = []
        ns = _names(NOTICE, calls, _in_review=True, _in_convo=False,
                    build_turn_answer=lambda *a, **k: LESSON)
        exec(_block('_in_review and not _in_convo', '_phase2_turn'), ns)
        ns['_phase2_turn']()
        assert calls == [((UID, _TURN, _PID, None, 'req-person-1'),
                          {'autonomous': True})], calls
