"""A completed verdict on a step whose result is the Assistant's own words
carries THIS run's words to the later steps, never words the judge wrote.

MEASURED 2026-11-30 03:40 IST (agent 359 'Bedtime Story Narrator', request
f6f0be83, llm_outbound.jsonl): the person asked for "a new bedtime story about
a brave little turtle who learns to swim"; the Assistant wrote the turtle story
as its message; the completion gate accepted that message as the step's receipt
(evidence kind 'user_visible_result').  The StatusVerifier's verdict, though,
carried in its "message" a NEW 214-word story about "a little elephant named
Elara", written from the step text's build-time theme.  Action 2 ("Deliver the
generated story text to the user") read the verdict last and sent the elephant
story.  Paired against each verifier call's own input (11-29..11-30 logs), 3 of
24 completed verdicts of 17+ words were written by the judge, all three bedtime
stories (17959597, 17959599, f6f0be83).

ToolMessageHandler (the transform every CREATE/REUSE model call goes through)
gives the LATEST completed verdict of such an action the words of the receipt
the gate accepted on this run (lifecycle_hooks.committed_answer_words: the
action's newest evidence record of any kind, only when it is the written
answer, its receipt sits after the action's latest dispatch, and the message
read back hashes to the record).  Review of bc9660552 (REJECTED): the first
version read task.result, which a later completion of the same action on the
same ledger never rewrites, so a second story request got the first story (157
such tasks on the owner's desktop, 31 agents).  Review of 0096be5bb (REJECTED):
the newest record OF THE WRITTEN KIND skipped a newer send or reply record, and
an earlier run's or flow's record still hashes right in the one group chat
CREATE and a warm REUSE session keep.  Tool-receipt steps keep the verifier's
summary.  The transform works on autogen's deep copy
(TransformMessages._transform_messages), so the stored conversation keeps what
the verifier said.

    python -m pytest tests/unit/test_a_verdict_carries_the_steps_committed_words.py -q
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import flask  # noqa: E402
import pytest  # noqa: E402

from hartos import lifecycle_hooks as lh  # noqa: E402
from hartos.helper import ToolMessageHandler  # noqa: E402

UP = '10202_345b'
ANSWER = 'user_visible_result'
STEP = ('generate_bedtime_story: Write the story yourself, crafting a gentle narrative '
        'about a little elephant afraid of the dark, around 200 words.')
TURTLE = ("Here's a gentle bedtime story about a brave little turtle: The Brave Little "
          "Turtle. Little Turtle Timmy lived at the bottom of the quiet pond. While the "
          "other animals played in the sun, Timmy hid in his shell, afraid of deep water.")
DRAGON = ("Here is a new story: Ember the little dragon could not breathe fire, so she "
          "learned to warm her friends with stories instead, and one winter night they "
          "all gathered round her glowing tales.")
ELEPHANT = ("Once upon a time, there was a little elephant named Elara who was terrified "
            "of the dark. Her barn was lit by a bright moonbeam, but the night outside "
            "was a sea of shadows.")
DISPATCH_1 = (f'Perform this action -> Action #1:{STEP}\n\nPlease tell me a new bedtime '
              f'story about a brave little turtle who learns to swim')
# Run 2 of a warm REUSE session, and flow 1 of a CREATE: the same action id
# dispatched again in the same group chat.
RUN2_DISPATCH = (f'Perform this action -> Action #1:{STEP}\n\nAnother one, about a '
                 f'dragon who cannot breathe fire')
FLOW1_DISPATCH = 'Execute Action 1: google_search: find three facts about owls'
DISPATCH_2 = ('Perform this action -> Action #2:send_message_to_user: Deliver the '
              'generated story text to the user immediately.')


def _sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _said(words):
    """An Assistant answer as the group log holds it (role 'user': the group
    log's role for a plain Assistant reply; 762 of 1,075 desktop
    'user_visible_result' records carry it)."""
    return {'role': 'user', 'name': 'Assistant', 'content': words}


def _record(words, index, action_id=1, kind=ANSWER):
    """One durable evidence record as _record_verifier_evidence writes it."""
    return {'agent': 'StatusVerifier', 'verdict': True, 'action_id': action_id,
            'evidence': {'message_index': index, 'kind': kind},
            'receipt_sha256': _sha(words), 'receipt_role': 'user',
            'receipt_agent': 'Assistant'}


def _task(result, *records):
    return SimpleNamespace(result=result, context={'verification_evidence': list(records)})


def _verdict(message, action_id=1, status='completed'):
    body = {'status': status, 'action': STEP, 'action_id': action_id, 'message': message}
    if action_id is None:
        body.pop('action_id')
    return {'role': 'user', 'name': 'StatusVerifier', 'content': json.dumps(body)}


def _conversation(*verdicts):
    """The Assistant's view the transform receives: dispatch, its answer, the
    verdict(s), the next dispatch."""
    return ([{'role': 'user', 'name': 'User', 'content': DISPATCH_1},
             {'role': 'assistant', 'name': 'Assistant', 'content': TURTLE}]
            + list(verdicts)
            + [{'role': 'user', 'name': 'ChatInstructor', 'content': DISPATCH_2}])


FIRST_RUN_LOG = [{'role': 'user', 'name': 'User', 'content': DISPATCH_1}, _said(TURTLE)]


@pytest.fixture
def handler(monkeypatch):
    app = flask.Flask(__name__)
    with app.app_context():
        monkeypatch.setattr(lh, '_ledger_registry', {})
        monkeypatch.setattr(lh, '_groupchat_registry', {})
        yield ToolMessageHandler(user_tasks={UP: SimpleNamespace(current_action=2)},
                                 user_prompt=UP)


def _world(tasks, log=FIRST_RUN_LOG):
    lh.register_ledger_for_session(UP, SimpleNamespace(tasks=tasks))
    lh.register_groupchat_for_session(UP, SimpleNamespace(messages=list(log), agents=[]))


def _sent_verdicts(out):
    """Each verdict as the model receives it.  validate_messages joins
    consecutive user-role turns with a blank line (the role-order guard), so
    the next dispatch rides after the verdict's JSON in the same message."""
    return [json.JSONDecoder().raw_decode(m['content'].lstrip())[0]
            for m in out if m.get('name') == 'StatusVerifier']


def test_the_judges_story_is_replaced_by_this_runs_words(handler):
    _world({'action_1': _task(TURTLE, _record(TURTLE, 1))})
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT)))
    [sent] = _sent_verdicts(out)
    assert sent['message'] == TURTLE
    assert sent['status'] == 'completed' and sent['action_id'] == 1
    assert 'Elara' not in json.dumps(out)


def test_a_second_run_gets_its_own_words_not_the_first_runs(handler):
    """Review of bc9660552, critical: a re-completion leaves task.result at
    the first run's words (_auto_sync_to_ledger skips a COMPLETED task) while
    a new evidence record is appended; the newest record's receipt is this
    run's answer."""
    log = FIRST_RUN_LOG + [_verdict(TURTLE),
                           {'role': 'user', 'name': 'User', 'content': RUN2_DISPATCH},
                           _said(DRAGON)]
    _world({'action_1': _task(TURTLE, _record(TURTLE, 1), _record(DRAGON, 4))}, log)
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT)))
    [sent] = _sent_verdicts(out)
    assert sent['message'] == DRAGON
    assert 'Elara' not in json.dumps(out) and TURTLE not in sent['message']


@pytest.mark.parametrize('kind', ['tool_receipt', 'user_reply'])
def test_a_newer_record_of_another_kind_gives_no_words(handler, kind):
    """Review of 0096be5bb, critical: the action was last closed by a send or
    by the person's reply; the older written answer is not what closed it."""
    sent = {'role': 'tool', 'name': 'Assistant',
            'content': 'Message sent successfully to user with request_id: r2'}
    log = FIRST_RUN_LOG + [sent]
    _world({'action_1': _task(TURTLE, _record(TURTLE, 1),
                              _record(sent['content'], 2, kind=kind))}, log)
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT)))
    assert _sent_verdicts(out)[0]['message'] == ELEPHANT


@pytest.mark.parametrize('marker', [RUN2_DISPATCH, FLOW1_DISPATCH])
def test_an_earlier_runs_answer_gives_no_words(handler, marker):
    """Review of 0096be5bb, critical: a warm REUSE run 2 (or CREATE flow 1)
    dispatched the action again and has no record of its own yet.  Run 1's
    answer is still in the group chat and still hashes right; it sits before
    this run's dispatch, so it is not this run's."""
    log = FIRST_RUN_LOG + [_verdict(TURTLE),
                           {'role': 'user', 'name': 'User', 'content': marker}]
    _world({'action_1': _task(TURTLE, _record(TURTLE, 1))}, log)
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT)))
    assert _sent_verdicts(out)[0]['message'] == ELEPHANT


def test_a_receipt_with_no_dispatch_before_it_gives_no_words(handler):
    """No dispatch of the action precedes the receipt in its list: nothing
    ties it to this run."""
    _world({'action_1': _task(TURTLE, _record(TURTLE, 0))}, [_said(TURTLE)])
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT)))
    assert _sent_verdicts(out)[0]['message'] == ELEPHANT


def test_a_record_whose_receipt_moved_gives_no_words(handler):
    """The newest record's index points at another message in this log (a
    trimmed log, an earlier run's index): its hash does not match, nothing
    is swapped."""
    _world({'action_1': _task(TURTLE, _record(DRAGON, 1))})
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT)))
    assert _sent_verdicts(out)[0]['message'] == ELEPHANT


def test_only_the_latest_verdict_of_an_action_is_given_the_words(handler):
    """An earlier run's verdict still in the history is left as it was said."""
    old = _verdict('An older verdict for this action.')
    _world({'action_1': _task(TURTLE, _record(TURTLE, 1))})
    # An Assistant answer between the two runs' verdicts, as in a real
    # conversation (two user-role turns in a row are joined into one).
    out = handler.apply_transform(_conversation(
        old, {'role': 'assistant', 'name': 'Assistant', 'content': TURTLE},
        _verdict(ELEPHANT)))
    sent = _sent_verdicts(out)
    assert [v['message'] for v in sent] == ['An older verdict for this action.', TURTLE]


def test_a_tool_receipt_keeps_the_verifiers_summary(handler):
    """The verifier's copy of a tool result is what later steps read (the
    news feeds' items and links); the raw tool output is not put there."""
    summary = 'Extracted 10 items from the BBC World feed: 1. Story one https://bbc.co.uk/1'
    _world({'action_1': _task('{"items": []}', _record(TURTLE, 1, kind='tool_receipt'))})
    out = handler.apply_transform(_conversation(_verdict(summary)))
    assert _sent_verdicts(out)[0]['message'] == summary


@pytest.mark.parametrize('tasks', [
    {},                                                               # no task for the action
    {'action_1': _task(TURTLE)},                                      # no evidence record
    {'action_1': _task(TURTLE, _record(TURTLE, 1, kind='user_reply'))},  # the person's reply
    {'action_1': _task(TURTLE, _record(TURTLE, 1, action_id=2))},     # evidence of another action
    {'action_1': _task(TURTLE, _record(TURTLE, 9))},                  # index past the log
])
def test_without_this_runs_written_answer_the_verdict_stays(handler, tasks):
    _world(tasks)
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT)))
    assert _sent_verdicts(out)[0]['message'] == ELEPHANT


@pytest.mark.parametrize('verdict', [
    _verdict(ELEPHANT, status='pending'),
    _verdict(ELEPHANT, action_id=None),
    _verdict(ELEPHANT, action_id=True),
])
def test_only_a_completed_verdict_naming_its_action_is_given_the_words(handler, verdict):
    _world({'action_1': _task(TURTLE, _record(TURTLE, 1))})
    out = handler.apply_transform(_conversation(verdict))
    assert _sent_verdicts(out)[0]['message'] == ELEPHANT


def test_an_action_id_written_as_a_float_is_read_like_the_gate_reads_it(handler):
    """lifecycle_hooks.claimed_action_int, the one parse of a verdict's
    action_id, reads '1.0' as action 1 (review of bc9660552, minor)."""
    _world({'action_1': _task(TURTLE, _record(TURTLE, 1))})
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT, action_id='1.0')))
    assert _sent_verdicts(out)[0]['message'] == TURTLE


def test_no_ledger_leaves_the_request_as_it_was(handler):
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT)))
    assert _sent_verdicts(out)[0]['message'] == ELEPHANT


def test_a_verdict_that_is_not_json_is_left_alone(handler):
    _world({'action_1': _task(TURTLE, _record(TURTLE, 1))})
    plain = {'role': 'user', 'name': 'StatusVerifier', 'content': 'Looks good to me.'}
    out = handler.apply_transform(_conversation(plain))
    sent = [m for m in out if m.get('name') == 'StatusVerifier'][0]['content']
    assert sent.startswith('Looks good to me.') and TURTLE not in sent
