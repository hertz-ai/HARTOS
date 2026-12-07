"""Only the step's own open ask holds a verdict.

Owner, 2026-12-04, verbatim: "with the flag gone the framework shd use
!(can this action be completed autonomously)".  An action cannot be completed
autonomously while its ask to its person is still open
(lifecycle_hooks.step_open_ask): a delivered send its agent declared as
asking (expects_reply true, or nothing declared) with no answer yet, or a
consent card still open (person_ask.ask_state says 'open').  Then a completed
verdict reads pending and the step waits for the answer.  Nothing else holds:
not the verifier's old can_perform_without_user_input, not a send declared
expects_reply false, not a card that was answered, dismissed, expired or is
unknown (an answered one is the answer, a dismissed one is the person's no,
and one that can no longer be answered would wedge the step).

Retired: the verifier's power to release an asking send with completed + yes
(305ea825b, from the owner's 2026-12-01 09:51 words; this file was
test_a_chat_question_never_holds_a_verdict.py and pinned that release).

LIVE (installed build #18, 2026-12-01 02:48-03:01 IST, Einstein, prompt
1796072370280, one step "send_message_to_user: Send a warm, friendly response
... one simple everyday example or thought experiment"): every answer ended
"What would you like to explore next?".  By its agent's own declaration that
offer completes (expects_reply false) or waits for its answer (true): D4.

    venv/Scripts/python.exe -m pytest tests/unit/test_only_the_steps_open_ask_holds_its_verdict.py -q -p no:cacheprovider --noconftest
"""
import json
from types import SimpleNamespace

import pytest

pytest.importorskip('autogen', reason='autogen not installed')

from tests.unit.test_a_step_that_asked_is_not_banked_before_the_answer import (  # noqa: E402,F401
    ASK, NOTE, _card, _send, _the_card_says, _verdict, mock_flask_app,
    sample_config_json, selector, test_prompt_id, test_user_id)

# The Einstein agent's closing line (installed build #18, 03:00:24 IST).
EINSTEIN = ("Imagine you're on a train moving at a steady speed: drop a ball and it "
            "falls straight down for you, just as it would at home. That's "
            "relativity at work! What would you like to explore next?")


def _settled(s):
    verdict = json.loads(s.group.messages[-1]['content'])
    return s.lh.verdict_the_tool_settles(s.up, 1, verdict)


def test_einsteins_offer_declared_as_no_question_does_not_hold_the_verdict(selector):
    """D4: the closing offer, declared expects_reply false by its own agent,
    asks nothing; the verifier's completed stands (declared true it waits:
    test_a_create_step_that_asked_waits_for_its_answer.py)."""
    s = selector
    del s.group.messages[1:]                       # keep the dispatch
    s.group.messages += _send('ein1', EINSTEIN, expects_reply=False)
    s.group.messages.append(_verdict(index=len(s.group.messages) - 1))
    verdict = json.loads(s.group.messages[-1]['content'])
    assert s.lh.verdict_the_tool_settles(s.up, 1, verdict) is verdict, (
        'an offer declared as no question held the verifier\'s completed')
    assert s.select(s.verify, s.group) is s.chat_instructor
    assert getattr(s.task, '_needs_user_input_action_id', None) is None


EINSTEIN_STEP = ("send_message_to_user: Send a warm, friendly response that "
                 "answers the question with one simple everyday example or "
                 "thought experiment.")


def _through_the_completion_owner(s, tmp_path, monkeypatch, step, sends,
                                  verdict, cards=(), cited=None):
    """``step`` dispatched on the real ledger, ``sends`` and ``cards`` in its
    window, then ``verdict`` handed to CREATE's completion owner
    (lifecycle_hook_process_verifier_response), citing message ``cited``
    (default: the newest).  Returns (state, result).  The per-action pending
    counter (lifecycle_hooks.retry_tracker) is process-wide, so each call
    starts it empty: an earlier test's held verdicts are not this step's
    retries."""
    from tests.unit.test_create_gate_stops_the_chat import _ledger_for
    monkeypatch.setattr(s.lh.retry_tracker, 'pending_counts', {})
    with _ledger_for(s.up, tmp_path, in_progress=True) as led:
        led.tasks['action_1'].description = step
        monkeypatch.setattr(s.lh, 'get_registered_ledger', lambda _up: led)
        del s.group.messages[:]
        s.group.messages.append({'role': 'user', 'name': 'ChatInstructor',
                                 'content': f'Execute Action 1: {step} '
                                            ',Latest User message: what is relativity?'})
        for i, (call_id, ask_id) in enumerate(cards):
            s.group.messages += _card(call_id, ask_id, 'waiting_for_person')
        for i, (text, expects) in enumerate(sends):
            s.group.messages += _send(f'snd{i}', text, expects_reply=expects)
        s.lh.force_state_through_valid_path(
            s.up, 1, s.lh.ActionState.STATUS_VERIFICATION_REQUESTED, 'test')
        result = s.lh.lifecycle_hook_process_verifier_response(
            s.up, {'action_id': 1, 'message': 'Answered.',
                   'evidence': {'message_index': (len(s.group.messages) - 1
                                                  if cited is None else cited),
                                'kind': 'tool_receipt'}, **verdict},
            SimpleNamespace(current_action=1), flow=0)
        return s.lh.get_action_state(s.up, 1), result


COMPLETED_YES = {'status': 'completed', 'can_perform_without_user_input': 'yes'}


def test_einsteins_offer_declared_false_is_completed_by_the_completion_owner(
        selector, tmp_path, monkeypatch):
    """The whole way: the verifier's completed on the Einstein step whose
    offer was declared expects_reply false reaches the completion owner,
    which completes it on that send."""
    state, result = _through_the_completion_owner(
        selector, tmp_path, monkeypatch, EINSTEIN_STEP, [(EINSTEIN, False)],
        COMPLETED_YES)
    assert state == selector.lh.ActionState.COMPLETED, (
        f'the answered Einstein step did not complete ({state}); {result!r}')


def test_a_wrong_citation_still_completes_on_the_send_the_verifier_accepted(
        selector, tmp_path, monkeypatch):
    """The 4B often cites the wrong message (here the dispatch); the pipeline
    then finds the receipt itself (derive_completion_evidence ->
    user_output_receipt): the offer, declared expects_reply false, is the
    step's output."""
    state, result = _through_the_completion_owner(
        selector, tmp_path, monkeypatch, EINSTEIN_STEP, [(EINSTEIN, False)],
        COMPLETED_YES, cited=0)
    assert state == selector.lh.ActionState.COMPLETED, (state, result)


def test_a_wrong_citation_on_a_send_that_asked_does_not_complete(
        selector, tmp_path, monkeypatch):
    """A send that asked is no receipt, on either path, whatever the verdict
    says."""
    state, _ = _through_the_completion_owner(
        selector, tmp_path, monkeypatch, EINSTEIN_STEP, [(EINSTEIN, True)],
        {'status': 'completed'}, cited=0)
    assert state != selector.lh.ActionState.COMPLETED


def test_the_same_send_with_the_verifier_saying_no_does_not_complete(
        selector, tmp_path, monkeypatch):
    """A stray 'no' changes nothing: the send asked, so the step waits."""
    state, _ = _through_the_completion_owner(
        selector, tmp_path, monkeypatch, EINSTEIN_STEP, [(EINSTEIN, True)],
        {'status': 'completed',
         'can_perform_without_user_input': 'no - the learner picks the next topic'})
    assert state != selector.lh.ActionState.COMPLETED


def test_the_same_send_with_the_steps_card_open_does_not_complete(
        selector, tmp_path, monkeypatch):
    """A blocking question on a card: the completion owner settles the
    verdict itself (verdict_the_tool_settles), so the open card turns it
    pending before any receipt is looked for."""
    _the_card_says(monkeypatch, {'status': 'open', 'answer': None})
    state, _ = _through_the_completion_owner(
        selector, tmp_path, monkeypatch, EINSTEIN_STEP, [(EINSTEIN, True)],
        COMPLETED_YES, cards=[('card9', 'C9')])
    assert state != selector.lh.ActionState.COMPLETED


# 476bbd5d8's live shape (agent 45620673143 action 3, 2026-10-31 17:13 IST):
# the step's only output was a send ending "Ready to begin?".
CONFIRM_STEP = ("send_message_to_user: Confirm user's topic focus and preferred "
                "detail level before proceeding with guided discovery.")
READY = ("Great, we'll explore black holes at a beginner level, with simple "
         "pictures and no maths. Ready to begin?")


def test_a_ready_to_begin_send_waits_for_its_answer(
        selector, tmp_path, monkeypatch):
    """476bbd5d8's "a question is never the step done", back for CREATE
    (owner 2026-12-04): the step's only output asked, so the verifier's
    completed + yes leaves it waiting for the answer."""
    state, result = _through_the_completion_owner(
        selector, tmp_path, monkeypatch, CONFIRM_STEP, [(READY, True)],
        COMPLETED_YES)
    assert state == selector.lh.ActionState.PENDING, (state, result)


def test_a_ready_to_begin_send_with_a_pending_verdict_does_not_complete(
        selector, tmp_path, monkeypatch):
    state, _ = _through_the_completion_owner(
        selector, tmp_path, monkeypatch, CONFIRM_STEP, [(READY, True)],
        {'status': 'pending', 'can_perform_without_user_input': 'no'})
    assert state != selector.lh.ActionState.COMPLETED


def test_the_receipt_finder_skips_an_ask(selector):
    """An asking send is no receipt (user_output_receipt), for REUSE and
    CREATE alike."""
    s = selector
    del s.group.messages[:]
    s.group.messages.append({'role': 'user', 'name': 'ChatInstructor',
                             'content': f'Execute Action 1: {EINSTEIN_STEP} '
                                        ',Latest User message: '})
    s.group.messages += _send('ein3', EINSTEIN, expects_reply=True)
    assert s.lh.user_output_receipt(s.up, 1, s.group) is None


def test_an_open_card_holds_the_verdict(selector, monkeypatch):
    """A blocking question asked through a consent card: while the card is
    open the step waits, whatever the verifier said."""
    s = selector
    read = _the_card_says(monkeypatch, {'status': 'open', 'answer': None})
    del s.group.messages[1:]
    s.group.messages += _card('card1', 'C1', 'waiting_for_person')
    s.group.messages += _send('note1', NOTE, expects_reply=False)
    s.group.messages.append(_verdict(index=len(s.group.messages) - 1))
    settled = _settled(s)
    assert settled.get('status') == 'pending', (
        f'an open consent card did not hold the verdict: {settled!r}')
    assert ('C1', str(s.up).rsplit('_', 1)[0]) in read, read
    assert s.select(s.verify, s.group) is None
    assert s.task._needs_user_input_action_id == 1


@pytest.mark.parametrize('status', ['dismissed', 'expired', 'not_found'])
def test_a_card_that_can_no_longer_be_answered_holds_nothing(selector, monkeypatch, status):
    s = selector
    _the_card_says(monkeypatch, {'status': status, 'answer': None})
    del s.group.messages[1:]
    s.group.messages += _card('card2', 'C2', 'waiting_for_person')
    s.group.messages += _send('note1', NOTE, expects_reply=False)
    s.group.messages.append(_verdict(index=len(s.group.messages) - 1))
    settled = _settled(s)
    assert settled.get('status') == 'completed', (
        f'a {status} card held the verdict (it can never be answered now): {settled!r}')


def test_an_answered_card_holds_nothing(selector):
    s = selector
    del s.group.messages[1:]
    s.group.messages += _card('card3', 'C3', 'answered', {'child_day': 'Busy'})
    s.group.messages += _send('note1', 'Thank you, saved.', expects_reply=False)
    s.group.messages.append(_verdict(index=len(s.group.messages) - 1))
    assert _settled(s).get('status') == 'completed'


def test_an_open_card_whose_words_cannot_be_read_still_holds(selector, monkeypatch):
    """hartos-91's 0b: the card's own words are unreadable (its component is
    not JSON) but the card is open; the hold decides on the ask, not on the
    words."""
    s = selector
    _the_card_says(monkeypatch, {'status': 'open', 'answer': None})
    del s.group.messages[1:]
    call, result = _card('card4', 'C4', 'waiting_for_person')
    call['tool_calls'][0]['function']['arguments'] = json.dumps(
        {'component': 'not json at all', 'wait_seconds': 60})
    s.group.messages += [call, result]
    s.group.messages += _send('note1', NOTE, expects_reply=False)
    s.group.messages.append(_verdict(index=len(s.group.messages) - 1))
    assert _settled(s).get('status') == 'pending'


def test_the_11_26_step_with_its_open_cards_still_waits(selector, monkeypatch):
    """The live 11-26 shape (agent 95568353503, flow 7, action 4): asking
    sends AND three cards, none answered; the verifier said completed + yes.
    The cards are open, so the step still waits for the parent."""
    s = selector
    _the_card_says(monkeypatch, {'status': 'open', 'answer': None})
    del s.group.messages[1:]
    for i in range(3):
        s.group.messages += _send(f'ask{i}', ASK, expects_reply=True)
        s.group.messages += _card(f'card{i}', f'D{i}', 'waiting_for_person')
    s.group.messages += _send('note1', NOTE, expects_reply=False)
    s.group.messages.append(_verdict(index=len(s.group.messages) - 1))
    assert s.select(s.verify, s.group) is None
    assert s.task._needs_user_input_action_id == 1


def test_an_open_card_holds_a_verdict_whatever_its_old_flag(selector, monkeypatch):
    s = selector
    _the_card_says(monkeypatch, {'status': 'open', 'answer': None})
    del s.group.messages[1:]
    s.group.messages += _card('card5', 'C5', 'waiting_for_person')
    verdict = json.loads(_verdict(gate='no - the parent answers this step')['content'])
    before = json.dumps(verdict, sort_keys=True)
    held = s.lh.verdict_the_tool_settles(s.up, 1, verdict)
    assert held.get('status') == 'pending', held
    assert json.dumps(verdict, sort_keys=True) == before, "the judge's dict was changed"


# ── rv_305e (review of 305ea825b): a declared delivery completes, and REUSE
#    keeps its rule, which CREATE now shares ──────────────────────────────────

from tests.unit.test_reuse_reply_is_evidence import speech  # noqa: E402,F401

DELIVERED = "Here is today's summary: three new words, all said clearly."


def test_a_declared_delivery_still_completes_under_a_no_verdict(
        selector, tmp_path, monkeypatch):
    """rv_305e P8/P11: before 305ea825b the completion gate never read the
    verdict, so a step whose output went out as a declared delivery
    (expects_reply false) completed whatever can_perform_without_user_input
    said.  305ea825b fed the verdict into send_is_ask, whose 'waits on the
    person' clause turned that delivery into an ask: force_completion, then
    verification requested until it gave up (a daemon goal's step).  The
    verdict's flag decides nothing now (owner 2026-12-04): the send asked
    nothing, so it is the step's output."""
    state, result = _through_the_completion_owner(
        selector, tmp_path, monkeypatch, EINSTEIN_STEP, [(DELIVERED, False)],
        {'status': 'completed',
         'can_perform_without_user_input': 'no - mislabelled'})
    assert state == selector.lh.ActionState.COMPLETED, (state, result)


def test_reuse_keeps_the_old_rule_for_a_send_that_asks(speech):
    """rv_305e P4 (Einstein's turn 2 runs in REUSE): the step is banked
    'yes', its send asks, and the verifier says completed + yes.  REUSE keeps
    its rule, which CREATE shares since 2026-12-04: the send is the step's
    question and the step waits after ONE send.  On
    305ea825b REUSE's ask finder released the send while its receipt finder
    still refused it as output, so the step was neither held nor done: 4
    sends, 5 'NOT complete' steers, GAVE_UP."""
    from agent_ledger.core import TaskStatus
    ask = {'action': EINSTEIN_STEP, 'action_id': 1,
           'can_perform_without_user_input': 'yes',
           'recipe': [{'steps': 'answer', 'tool_name': 'send_message_to_user'}]}

    def assistant(state, aid, content):
        if aid != 1:
            return None
        return {'content': '', 'tool_calls': [{
            'id': f'ein_{len(state["sends"])}', 'type': 'function',
            'function': {'name': 'send_message_to_user',
                         'arguments': json.dumps({'text': EINSTEIN,
                                                  'expects_reply': True})}}]}

    def verdict(state, aid, content):
        if aid != 1:
            return None
        return json.dumps({'status': 'completed', 'action_id': 1,
                           'can_perform_without_user_input': 'yes'})

    run = speech(ask_action=ask, assistant_script=assistant, verdict_script=verdict)
    run.turn('what is relativity?', 'request-ein-2')
    assert run.state['sends'] == [EINSTEIN], run.state['sends']
    assert run.ledger.tasks['action_1'].status == TaskStatus.BLOCKED, (
        run.ledger.tasks['action_1'].status)
