"""A step waits for the person only when this run asked them.

The owner, 2 Dec 2026, on D3 ("Needs the person": a separate field beside
ask_person?): "can agent autonomously proceed with action and is user are
mutually exclusive event like two sides of same coin".  So whether a step
may run without the person is answered by one thing: whether this run asked
them (lifecycle_hooks.send_is_ask on its sends, ask_person off the person's
turn).  The stored field ``can_perform_without_user_input`` was a second
answer, guessed at build time, and it disagreed with what the build run
actually did in 63 of 637 saved steps (40 said 'yes' though the run asked,
23 said 'no' though it asked nothing).

Old recipes on disk still carry the field; nothing reads it any more.

    python -m pytest tests/unit/test_a_step_waits_only_when_it_asks.py -q
"""
import json
import os
import sys

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from hartos import reuse_recipe as rr  # noqa: E402
from tests.unit.test_completion_needs_real_work import _call, _result  # noqa: E402
from tests.unit.test_prose_step_receipt_is_its_send import (  # noqa: E402
    _ACTION, _BothProjectors, _SENT, _dispatch)
from tests.unit.test_reuse_reply_is_evidence import (  # noqa: E402,F401
    _completed, _task, speech)

# The value the builder stamped on a step the person answered at creation.
_BANKED_NO = 'no - the person answers this step'


def _send(call_id, expects_reply, text):
    return [_call(call_id, 'send_message_to_user',
                  json.dumps({'text': text, 'expects_reply': expects_reply})),
            _result(call_id, _SENT)]


class TestTheAskAloneDecides(_BothProjectors):

    def test_a_step_saved_as_no_that_asked_nothing_runs_on_its_own(self):
        """It asked nobody this run, so nothing waits on the person: the walk
        drives it (the nudge, the under-report escape) like any other step."""
        self._flow(_ACTION, flag=_BANKED_NO)
        self._set_log(_dispatch())
        self.assertTrue(rr._reuse_runs_alone(self.UP, 1, self.gc))

    def test_a_step_saved_with_no_field_runs_on_its_own(self):
        self._flow(_ACTION)
        for action in rr.recipes[self.UP]['actions']:
            action.pop('can_perform_without_user_input', None)
        self._set_log(_dispatch())
        self.assertTrue(rr._reuse_runs_alone(self.UP, 1, self.gc))

    def test_a_step_saved_as_yes_that_asked_waits(self):
        self._set_log(_dispatch(), *_send('ask', True, 'Which topic today?'))
        self.assertFalse(rr._reuse_runs_alone(self.UP, 1, self.gc))

    def test_a_delivery_is_never_the_question_whatever_was_saved(self):
        """A send declared as telling (expects_reply false) is not the step's
        question, also for a step saved as 'no': it is the step's output, in
        the ask finder and in the receipt finder alike."""
        self._flow(_ACTION, flag=_BANKED_NO)
        log = [_dispatch(), *_send('tell', False, 'Your topic is algebra.')]
        self._set_log(*log)
        self.assertIsNone(rr._reuse_ask_index(self.gc, log, 0, written_counts=False))
        self.assertEqual(rr._reuse_completion_evidence(self.UP, 1, self.gc),
                         {'message_index': 2, 'kind': 'tool_receipt'})

    def test_a_question_waits_whatever_was_saved(self):
        self._set_log(_dispatch(), *_send('ask', True, 'Which topic today?'))
        self.assertIsNone(rr._reuse_completion_evidence(self.UP, 1, self.gc))


def test_the_nudge_never_invites_making_things_up():
    """The nudge the walk posts to a step that has not asked told the model
    to "make reasonable assumptions": on 12 Nov it invented the parents'
    names (one child message, 23 model calls, 361 s).  It now sends the model
    to what it knows, and to the person for what only they can tell."""
    nudge = rr._REUSE_AUTONOMY_NUDGE.lower()
    assert 'assum' not in nudge
    assert 'ask them' in nudge and 'never make it up' in nudge


def test_the_a2a_card_claims_nothing_about_autonomy(tmp_path):
    """The card's "autonomous" read the flow file's top-level field, which
    400 of the 401 saved flows on the owner's desktop do not have; nothing
    reads it.  Gone with the field."""
    from integrations.google_a2a.dynamic_agent_registry import (
        DynamicAgentDiscovery)
    recipe = {'persona': 'clerk', 'action': 'file it', 'recipe': [],
              'status': 'done', 'can_perform_without_user_input': 'yes'}
    (tmp_path / '71_0_recipe.json').write_text(json.dumps(recipe), encoding='utf-8')
    disc = DynamicAgentDiscovery(prompts_dir=str(tmp_path))
    assert disc.discover_all_agents() == 1
    agent = disc.get_agent_by_id('71_0')
    assert 'autonomous' not in disc.get_agent_skills(agent)[0]['metadata']
    assert 'autonomously' not in disc.get_agent_description(agent)
