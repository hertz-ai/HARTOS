"""A completed verdict on a step whose result is the Assistant's own words
carries those words to the later steps, never words the judge wrote.

MEASURED 2026-11-30 03:40 IST (agent 359 'Bedtime Story Narrator', request
f6f0be83, llm_outbound.jsonl): the person asked for "a new bedtime story about
a brave little turtle who learns to swim"; the Assistant wrote the turtle story
as its message; the completion gate accepted that message as the step's receipt
(receipt_role 'assistant') and committed it as action 1's result.  The
StatusVerifier's verdict, though, carried in its "message" a NEW 214-word story
about "a little elephant named Elara", written from the step text's build-time
theme.  Action 2 ("Deliver the generated story text to the user") read the
verdict last and sent the elephant story.  Paired against each verifier call's
own input (11-29..11-30 logs), 3 of 24 completed verdicts of 17+ words were
written by the judge, all three bedtime stories (17959597, 17959599, f6f0be83);
the other 21 copy or summarise what the verifier saw.

ToolMessageHandler (the transform every CREATE/REUSE model call goes through)
now gives such a verdict the step's committed result as its "message" in the
outgoing request: only for a completed verdict whose action's accepted receipt
is the Assistant's own message.  Tool-receipt steps keep the verifier's summary
(it copies the tool result the later steps need).  The transform works on
autogen's deep copy (TransformMessages._transform_messages), so the stored
conversation keeps what the verifier said.

    python -m pytest tests/unit/test_a_verdict_carries_the_steps_committed_words.py -q
"""
from __future__ import annotations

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
STEP = ('generate_bedtime_story: Write the story yourself, crafting a gentle narrative '
        'about a little elephant afraid of the dark, around 200 words.')
TURTLE = ("Here's a gentle bedtime story about a brave little turtle: The Brave Little "
          "Turtle. Little Turtle Timmy lived at the bottom of the quiet pond. While the "
          "other animals played in the sun, Timmy hid in his shell, afraid of deep water.")
ELEPHANT = ("Once upon a time, there was a little elephant named Elara who was terrified "
            "of the dark. Her barn was lit by a bright moonbeam, but the night outside "
            "was a sea of shadows.")


def _task(result, kind, action_id=1, role='user'):
    """A ledger task as the gate leaves it: its committed result and the
    durable evidence record (_record_verifier_evidence), shaped like the
    owner's desktop records: an Assistant answer read by REUSE from a peer's
    buffer is kind 'user_visible_result' with receipt_role 'user' (agent
    359's 03:40 turn, ledger ..._1795990242816)."""
    return SimpleNamespace(result=result, context={'verification_evidence': [
        {'agent': 'StatusVerifier', 'verdict': True, 'action_id': action_id,
         'evidence': {'message_index': 2, 'kind': kind},
         'receipt_role': role, 'receipt_agent': 'Assistant'}]})


ANSWER = 'user_visible_result'


def _verdict(message, action_id=1, status='completed'):
    body = {'status': status, 'action': STEP, 'action_id': action_id, 'message': message}
    if action_id is None:
        body.pop('action_id')
    return {'role': 'user', 'name': 'StatusVerifier', 'content': json.dumps(body)}


def _conversation(verdict):
    return [
        {'role': 'user', 'name': 'User', 'content':
            f'Perform this action -> Action #1:{STEP}\n\nPlease tell me a new bedtime '
            f'story about a brave little turtle who learns to swim'},
        {'role': 'assistant', 'name': 'Assistant', 'content': TURTLE},
        verdict,
        {'role': 'user', 'name': 'ChatInstructor', 'content':
            'Perform this action -> Action #2:send_message_to_user: Deliver the '
            'generated story text to the user immediately.'},
    ]


@pytest.fixture
def handler(monkeypatch):
    app = flask.Flask(__name__)
    with app.app_context():
        monkeypatch.setattr(lh, '_ledger_registry', {})
        yield ToolMessageHandler(user_tasks={UP: SimpleNamespace(current_action=2)},
                                 user_prompt=UP)


def _ledger(**tasks):
    lh.register_ledger_for_session(UP, SimpleNamespace(tasks=tasks))


def _sent_verdict(out):
    """The verdict as the model receives it.  validate_messages joins
    consecutive user-role turns with a blank line (the role-order guard), so
    the next dispatch rides after the verdict's JSON in the same message."""
    v = [m for m in out if m.get('name') == 'StatusVerifier']
    assert len(v) == 1, out
    return json.JSONDecoder().raw_decode(v[0]['content'].lstrip())[0]


@pytest.mark.parametrize('role', ['user', 'assistant'])
def test_the_judges_story_is_replaced_by_the_committed_words(handler, role):
    """REUSE reads the Assistant's answer from a peer's buffer (role 'user',
    762 of 1,075 desktop records); CREATE from its own (role 'assistant')."""
    _ledger(action_1=_task(TURTLE, ANSWER, role=role))
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT)))
    sent = _sent_verdict(out)
    assert sent['message'] == TURTLE
    assert sent['status'] == 'completed' and sent['action_id'] == 1
    assert 'Elara' not in json.dumps(out)


def test_a_tool_receipt_keeps_the_verifiers_summary(handler):
    """The verifier's copy of a tool result is what later steps read (the
    news feeds' items and links); the raw tool output is not put there."""
    summary = 'Extracted 10 items from the BBC World feed: 1. Story one https://bbc.co.uk/1'
    _ledger(action_1=_task('{"items": [... 30 kB of feed ...]}', 'tool_receipt', role='tool'))
    out = handler.apply_transform(_conversation(_verdict(summary)))
    assert _sent_verdict(out)['message'] == summary


@pytest.mark.parametrize('tasks', [
    {},                                                  # no task for the action
    {'action_1': _task(None, ANSWER)},              # nothing committed yet
    {'action_1': _task('', ANSWER)},                # empty result
    {'action_1': SimpleNamespace(result=TURTLE, context={})},   # no evidence record
    {'action_1': _task(TURTLE, 'user_reply', role='user')},      # the person's reply, not an answer
    {'action_1': _task(TURTLE, ANSWER, action_id=2)},      # evidence of another action
])
def test_without_a_committed_written_result_the_verdict_stays(handler, tasks):
    _ledger(**tasks)
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT)))
    assert _sent_verdict(out)['message'] == ELEPHANT


@pytest.mark.parametrize('verdict', [
    _verdict(ELEPHANT, status='pending'),
    _verdict(ELEPHANT, action_id=None),
])
def test_only_a_completed_verdict_naming_its_action_is_given_the_result(handler, verdict):
    _ledger(action_1=_task(TURTLE, ANSWER))
    out = handler.apply_transform(_conversation(verdict))
    assert _sent_verdict(out)['message'] == ELEPHANT


def test_no_ledger_leaves_the_request_as_it_was(handler):
    out = handler.apply_transform(_conversation(_verdict(ELEPHANT)))
    assert _sent_verdict(out)['message'] == ELEPHANT


def test_a_verdict_that_is_not_json_is_left_alone(handler):
    _ledger(action_1=_task(TURTLE, ANSWER))
    plain = {'role': 'user', 'name': 'StatusVerifier', 'content': 'Looks good to me.'}
    out = handler.apply_transform(_conversation(plain))
    sent = [m for m in out if m.get('name') == 'StatusVerifier'][0]['content']
    assert sent.startswith('Looks good to me.') and TURTLE not in sent
