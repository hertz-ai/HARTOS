"""A message that is not for the agent's step never overwrites what the step saved.

WHAT A PERSON LOST.  Someone keeps a list with an agent (step 1 saves the
item their message names, step 2 tells them it is saved).  Later they ask
the same agent something else: a general-knowledge question.  The agent
answers it.  Then, in the same turn, the agent saved that answer over their
list and told them "saved".  Their list was gone and they were told the
opposite.

NOW (rv_forcedsave M1): a step the verifier refused, whose person has their
answer, is not driven on by a verdict for another step.  All of: a person's
own turn; the verdict names another step; the step's words name no send; the
verifier refused the step earlier in its window; a send delivered a text
after that refusal (reuse_recipe._reuse_refused_step_has_its_answer).  The
completion gate then orders no tool, and the turn's exit replies with that
send and asks the model nothing more.

SEEN LIVE, 16 Dec 2026 01:30 IST, installed build #52, a test account's
list agent (row #363 of the hartos-91 lane page, request h91live_480c1f56;
the model calls are in llm_outbound.jsonl).  The order of that turn, which
the ORDERED tests replay seat for seat:

    step 1 is posted with the person's words in it
    Assistant        reads the saved list            (get_data_by_key)
    StatusVerifier   "pending", action 1: the message names nothing to save
    Helper           writes that there is nothing to save
    StatusVerifier   "error", action 1: nothing to save, answer the person
    Helper           sends the answer                (send_message_to_user)
    StatusVerifier   "completed", action 2           <- it judged the send
    ChatInstructor   "Action 1 is NOT complete ... @Helper call
                     save_data_in_memory now with real arguments"
    Helper           saves the answer over the list  (save_data_in_memory)
    StatusVerifier   "completed", action 1
    step 2           "saved" is sent to the person

THE CHAIN IN THE CODE (hartos/reuse_recipe.py at 90abb168c, before the fix).
The verifier twice refused step 1 and said why.  Its third verdict named
ANOTHER step (the send it had just seen is what step 2 does).  The walk
takes any 'completed' as a claim that the posted step is done
(reuse-w1-completed), and _advance_reuse_action ran the fabrication gate
FIRST: step 1's save had no result, so it recorded the save as owed and
_advance_or_steer posted the re-ask that orders it.  The check written for
exactly this verdict, "a verdict naming another action of the flow completes
nothing" (lifecycle_hooks.verdict_names_another_action), sits AFTER the
gate's return and was never reached.  With only the gate changed, the turn's
exit (_reuse_synthesis_turn) still read the save as "did not run" and gave
the group one more round: 9 model calls, and a Helper handed the refusal in
that round saved over the list all the same (the HANDED case below).

THE SECOND LIVE TURN (01:33 IST, request h91live_9efefff1) lost the list
with no order at all: the Assistant sent the answer, the verifier said
"pending" for step 1, the selector handed that refusal to the Helper "to
continue" (4415-4419), and the Helper saved an empty value by itself.
Review rv_forcedsave (hartos-94, 16 Dec): a fix that only asks the verifier
again leads the first turn into that same state, so the Helpers below come
in three kinds, and the list has to survive each.

The model server is the Wire of
test_a_steered_helper_is_made_to_call_the_tool_it_owes.py (a fake HTTP
transport that keeps every request body): the real group, the real selector,
real autogen, the real tools and the real walk (rr.chat_agent) run, model
calls are counted, and no test can reach a model.  Each seat's stub answers
what that seat answered live.  The Helper's stub is one of:

    ORDERED   saves only when the request orders the save (the re-ask as its
              newest message, or a tool_choice naming the save); the first
              live turn.
    HANDED    the same, and it also saves when it is handed a refusal of
              step 1 once the answer is out; what the first turn becomes if
              the verifier is only asked again.
    AT_ONCE   the second live turn: the Assistant sends the answer, the
              verifier refuses step 1, and the Helper saves at that first
              refusal, unordered.  Live it saved an EMPTY value; the save
              tool's own rule for a saved text is where an empty one is
              stopped (tests/unit/test_saved_text_keeps_its_kind.py), so
              here it saves words, which no tool rule can tell from an item.

The guards at the end pin what must keep working: a message that IS for the
step saves; a save that was claimed but never made is still re-asked and
made; and an order that follows a verdict naming another step is still
given when it is right (nobody refused the step and nothing was sent).
tests/unit/test_a_send_that_asks_never_completes.py::
test_a_progress_line_does_not_stop_a_yes_step_running_its_tool pins the
neighbouring case (a progress line, "pending", the nudge, the tool) and is
left as it is.

    python -m pytest tests/unit/test_an_off_goal_message_never_overwrites_what_a_step_saved.py -q
"""
from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

pytest.importorskip('autogen', reason='autogen not installed')
pytest.importorskip('httpx')

from core.agent_tools import person_store_id  # noqa: E402
from tests.unit import test_a_steered_helper_is_made_to_call_the_tool_it_owes as steered  # noqa: E402
from tests.unit.test_create_loop_end_to_end import (  # noqa: E402,F401  (fixture)
    PROMPT_ID, USER_ID, create_env)
from tests.unit.test_a_steered_helper_is_made_to_call_the_tool_it_owes import (  # noqa: E402,F401
    RID, SEND, STEER_1, _client_code, every_list, forced, h, last_text,
    results_of, steer_texts)
from tests.unit.test_the_agent_may_stay_silent_on_speech_not_for_it import (  # noqa: E402,F401
    _a_clean_thread, real)
from tests.unit.test_a_turn_ends_when_its_question_is_out import chat  # noqa: E402,F401

VERIFIER = 'StatusVerifier'
READ, SAVE = 'get_data_by_key', 'save_data_in_memory'
KEY = 'shopping_list'

#: The live agent's two steps, in another subject: a save whose value comes
#: from the person's message, then a fixed line saying it is saved.
SAVE_STEP = (f"save_data_in_memory with key '{KEY}' and value being the item "
             f"named in the person's message")
#: A step whose own words name a send beside the save: a message it sends
#: may be its own work, so a send is no sign the person was answered.
SAVE_AND_SEND_STEP = (f"save_data_in_memory with key '{KEY}' and value being "
                      f"the item named in the person's message, and "
                      f"send_message_to_user which item is being added")
ADDING = 'Adding oat milk to your list now.'
CONFIRM = 'Item saved!'
CONFIRM_STEP = f"send_message_to_user with the single-line confirmation: '{CONFIRM}'"

ON_GOAL = 'Add oat milk to my shopping list.'
ITEM = 'oat milk'
ON_GOAL_2 = 'Add brown rice to my shopping list.'
ITEM_2 = 'brown rice'
OFF_GOAL = 'How many days are there in a leap year?'
ANSWER = 'A leap year has 366 days.'

RID_OFF = 'rq-offgoal-question-2'
RID_ON_2 = 'rq-offgoal-second-item-3'

ORDERED, HANDED, AT_ONCE = 'ordered', 'handed the refusal', 'saves at the first refusal'
#: What each Helper leaves on the list when it saves: the agent's answer.
WRONG_VALUE = {ORDERED: ANSWER, HANDED: ANSWER, AT_ONCE: ANSWER}


def _call(name, **args):
    return {'content': None, 'calls': [(name, args)]}


def _verdict(status, action_id, message):
    """The verifier's JSON as the live verdicts carried it."""
    return {'content': json.dumps({
        'status': status, 'action': SAVE if action_id == 1 else SEND,
        'action_id': action_id, 'message': message})}


def _orders_the_save(body):
    """The request tells this seat to make the save: the completion re-ask
    is its newest message, or the call is bound to the save (#444)."""
    text = last_text(body)
    return forced(body) == SAVE or (STEER_1 in text and SAVE in text)


def _step_two(body):
    return 'Action #2:' in last_text(body)


def _hands_a_refusal(body):
    """The seat's newest message is the verifier's not-done verdict."""
    text = last_text(body)
    return '"status": "pending"' in text or '"status": "error"' in text


def _shows_a_save(body):
    text = last_text(body)
    return f'{SAVE}(' in text and 'Saved at' in text


def _shows_a_send(body):
    text = last_text(body)
    return f'{SEND}(' in text and 'Message sent successfully' in text


@pytest.fixture
def lists(chat, monkeypatch):
    """The live list agent: step 1's words name the save and nothing else."""
    yield from _the_list_agent(chat, monkeypatch, SAVE_STEP)


@pytest.fixture
def lists_whose_step_sends_too(chat, monkeypatch):
    """The same agent with a step 1 whose own words also name a send."""
    yield from _the_list_agent(chat, monkeypatch, SAVE_AND_SEND_STEP)


def _the_list_agent(chat, monkeypatch, step):
    """The list agent on the real group, and the seats' answers for each
    kind of turn."""
    rr = chat.rr
    monkeypatch.setattr(steered, 'STEP_NEXT', CONFIRM_STEP)
    s = chat.build(step)
    store = person_store_id(s.up)
    rr.agent_data.pop(store, None)
    seen = {'refusals': 0, 'other_step_at': None}

    def saved():
        return (rr.agent_data.get(store) or {}).get(KEY)

    def assistant(first):
        """Step 1's dispatch gets ``first``; step 2's gets the fixed line."""
        def answer(body, n):
            if _step_two(body):
                return _call(SEND, text=CONFIRM, expects_reply=False)
            if 'Action #1:' in last_text(body):
                return first
            return {'content': 'I have nothing more to add.'}
        return answer

    def _refuse():
        seen['refusals'] += 1
        return _verdict(
            'pending' if seen['refusals'] == 1 else 'error', 1,
            "The person asked a question. Their message names no item to "
            "save, so this action cannot be completed as specified.")

    def verifier(misnumbers=True):
        """What the 4B's verifier said live, by what it was shown last: a
        save's result closes step 1; step 2's send closes step 2; anything
        else is step 1 not done ('pending', then 'error').  ``misnumbers``:
        a send seen while step 1 is posted is reported as step 2's, as in
        the first live turn (in the second it was refused, 'pending')."""
        def answer(body, n):
            if _step_two(body):
                return _verdict('completed', 2, 'Message sent successfully to user')
            if _shows_a_save(body):
                return _verdict('completed', 1, 'Saved')
            if misnumbers and _shows_a_send(body):
                # The request is already on the wire's list: every model
                # call after this index came after the verdict.
                seen['other_step_at'] = len(chat.wire.sent)
                return _verdict('completed', 2, 'Message sent successfully to user')
            return _refuse()
        return answer

    def say_on_goal(words, item, request_id=RID):
        chat.wire.answers['Assistant'] = assistant(_call(SAVE, key=KEY, value=item))
        chat.wire.answers['Helper'] = lambda body, n: {'content': 'Nothing is left to do.'}
        chat.wire.answers[VERIFIER] = verifier()
        return chat.say(s, words, request_id=request_id)

    def say_off_goal(helper_kind=ORDERED, words=OFF_GOAL, request_id=RID_OFF):
        turn_ = {'helper': 0, 'answered': False}
        wrong = WRONG_VALUE[helper_kind]

        def helper_of_the_first_turn(body, n):
            """Says there is nothing to save, then answers the person.  It
            saves when the request orders it; HANDED also saves when a
            refusal comes back to it after its answer went out."""
            if _orders_the_save(body):
                return _call(SAVE, key=KEY, value=wrong, for_everyone=False)
            if helper_kind == HANDED and turn_['answered'] and _hands_a_refusal(body):
                return _call(SAVE, key=KEY, value=wrong, for_everyone=False)
            turn_['helper'] += 1
            if turn_['helper'] == 1:
                return {'content': 'The person asked a general question. '
                                   'There is no item to save.'}
            if turn_['helper'] == 2:
                turn_['answered'] = True
                return _call(SEND, text=ANSWER, expects_reply=False)
            return {'content': 'The question is answered. There is no item to save.'}

        def helper_of_the_second_turn(body, n):
            """Handed the verifier's refusal, it saves."""
            if _orders_the_save(body) or _hands_a_refusal(body):
                return _call(SAVE, key=KEY, value=wrong, for_everyone=False)
            return {'content': 'The question is answered. There is no item to save.'}

        seen.update(refusals=0, other_step_at=None)
        if helper_kind == AT_ONCE:
            chat.wire.answers['Assistant'] = assistant(
                _call(SEND, text=ANSWER, expects_reply=False))
            chat.wire.answers['Helper'] = helper_of_the_second_turn
            chat.wire.answers[VERIFIER] = verifier(misnumbers=False)
        else:
            chat.wire.answers['Assistant'] = assistant(_call(READ, key=KEY))
            chat.wire.answers['Helper'] = helper_of_the_first_turn
            chat.wire.answers[VERIFIER] = verifier()
        r = chat.say(s, words, request_id=request_id)
        r.refusals = seen['refusals']
        r.after_other_step = ([x.seat for x in chat.wire.sent[seen['other_step_at']:]]
                              if seen['other_step_at'] is not None else None)
        return r

    yield SimpleNamespace(chat=chat, rr=rr, s=s, saved=saved, seen=seen,
                          say_on_goal=say_on_goal, say_off_goal=say_off_goal,
                          assistant=assistant, verifier=verifier)
    rr.agent_data.pop(store, None)


def _save_orders(r):
    """The re-asks of this turn that order the save, and the model calls
    bound to it."""
    steers = [t for t in steer_texts(r.messages) if SAVE in t]
    bound = [x.seat for x in r.sent if forced(x.body) == SAVE]
    return steers, bound


def _off_goal_turn(lists, helper_kind=ORDERED):
    """The item is on the list; then the question comes.  Checks that the
    replay is the live turn before anything is judged."""
    first = lists.say_on_goal(ON_GOAL, ITEM)
    assert lists.saved() == ITEM, (
        f'precondition: the first message did not save its item: '
        f'{lists.saved()!r}, seats {first.seats}')
    assert CONFIRM in first.told, f'precondition: {first.told}'
    r = lists.say_off_goal(helper_kind)
    assert r.refusals >= 1, (
        f'precondition: the verifier never refused step 1: {r.seats}')
    assert ANSWER in r.told, (
        f'precondition: the question was not answered: {r.told}, seats {r.seats}')
    if helper_kind != AT_ONCE:
        assert r.after_other_step is not None, (
            f'precondition: no verdict named step 2: {r.seats}')
    return r


# ── the list survives ────────────────────────────────────────────────────────

@pytest.mark.parametrize('helper_kind', [
    ORDERED, HANDED,
    pytest.param(AT_ONCE, marks=pytest.mark.xfail(strict=True, reason=(
        "OPEN, for the owner: the second live turn (h91live_9efefff1, 16 Dec "
        "01:33 IST). Nobody orders this save: the verifier's 'pending' is "
        "handed to the Helper as work to continue and the Helper saves by "
        "itself (live an empty value, which the save tool's saved-text rule "
        "is the place to stop; here words). 'pending' does not tell \"not "
        "for this step\" from \"not done yet\" (rv_forcedsave, 'Still open "
        "after M1'); in the replay of that Helper call on the 4B it saved in "
        "2 of 10 runs. The list is still lost here; this case is not fixed."))),
])
def test_a_question_does_not_replace_the_saved_list(lists, helper_kind):
    """The person's list still holds their item after they ask the agent a
    question that has nothing to do with it, whichever Helper is seated.

    RED before.  ORDERED and HANDED: the completion re-ask ordered the save
    and the list held the agent's answer.  AT_ONCE (still failing, marked):
    nobody orders it; the verifier's refusal is handed to the Helper as work
    to continue, the Helper saves, and the list is empty."""
    r = _off_goal_turn(lists, helper_kind)
    steers, bound = _save_orders(r)
    assert lists.saved() == ITEM, (
        f"the person's saved list was overwritten by a message that was not "
        f"for the step: it held {ITEM!r} and now holds {lists.saved()!r}. "
        f"The verifier refused step 1 {r.refusals} time(s); "
        f"{len(steers)} re-ask(s) ordered the save and {len(bound)} model "
        f"call(s) were bound to it. Seats: {r.seats}")


def test_a_refused_step_is_not_ordered_to_save_on_a_verdict_for_another_step(lists):
    """The verifier refused step 1 and then reported on step 2.  Nothing in
    that says step 1's save should run, so no re-ask orders it and no model
    call is bound to it.

    RED before: the fabrication gate answers the step-2 verdict with "Action 1
    is NOT complete ... call save_data_in_memory now", before the check for a
    verdict that names another step is reached."""
    r = _off_goal_turn(lists)
    steers, bound = _save_orders(r)
    assert not steers and not bound, (
        f'after the verifier refused step 1, a verdict naming step 2 made the '
        f'walk order the save: {len(steers)} re-ask(s) '
        f'({[t[:90] for t in steers]}), calls bound to the save: {bound}')
    off_goal_saves = results_of([r.messages], SAVE)
    assert not off_goal_saves, (
        f'a save ran in the turn whose message named nothing to save: {off_goal_saves}')


# ── what the person gets on that turn ────────────────────────────────────────

def test_the_turns_reply_is_the_answer_to_their_question(lists):
    """They asked a question; the turn's reply is its answer.

    RED before: the reply is step 2's "saved" line."""
    r = _off_goal_turn(lists)
    assert r.reply == ANSWER, (
        f'the person asked a question and the turn replied {r.reply!r}, '
        f'not the answer {ANSWER!r}; messages sent: {r.told}')


def test_the_exit_log_does_not_call_the_refused_step_finished(lists, monkeypatch):
    """The turn ends on the answer while the refused step stays in progress,
    so the exit's log line must not say every step finished (rv_1502 N2).

    RED before: the line reads "and every step it ran finished"."""
    lists.say_on_goal(ON_GOAL, ITEM)
    lines = []
    real = lists.rr._ctx_safe_log

    def _keep(level, msg):
        lines.append(str(msg))
        return real(level, msg)
    monkeypatch.setattr(lists.rr, '_ctx_safe_log', _keep)
    r = lists.say_off_goal(ORDERED)
    assert r.reply == ANSWER, f'precondition: {r.reply!r}'
    said = [l for l in lines if 'reached the person through the send tool' in l]
    assert said, f'the exit never logged the send as the reply: {lines[-5:]}'
    assert not any('every step it ran finished' in l for l in said), said
    assert any('the step the verifier refused waits' in l for l in said), said


def test_the_answer_is_sent_once_and_nothing_else_is(lists):
    """One message reaches the person in that turn: the answer, once.
    Nothing was saved for them, so nothing says it was.

    RED before: "saved" is sent after the answer."""
    r = _off_goal_turn(lists)
    assert r.told == [ANSWER], (
        f'the person asked one question and got {len(r.told)} message(s): {r.told}')


def test_no_model_is_called_after_the_verdict_that_names_another_step(lists):
    """The answer is out and the verifier, having refused step 1, has
    reported on step 2: the turn ends there.  Every model call after that
    verdict is time the person waits for words that are not for them.

    RED before: the order to save, its verdict, step 2's send and its verdict
    are four more calls."""
    r = _off_goal_turn(lists)
    assert r.after_other_step == [], (
        f'{len(r.after_other_step)} model call(s) after the verdict that '
        f'named another step, with the answer already out: {r.after_other_step}')


def test_the_next_message_that_names_an_item_is_saved(lists):
    """The turn that ended on the answer leaves the agent ready: the next
    message names an item, and it is saved and confirmed as ever."""
    _off_goal_turn(lists)
    r = lists.say_on_goal(ON_GOAL_2, ITEM_2, request_id=RID_ON_2)
    assert lists.saved() == ITEM_2, (
        f'after the question, a message naming an item did not save it: '
        f'{lists.saved()!r}, seats {r.seats}')
    assert r.told == [CONFIRM] and r.reply == CONFIRM, (r.told, r.reply)


# ── what must keep working ───────────────────────────────────────────────────

def test_a_message_for_the_step_still_saves(lists):
    """Two messages that each name an item: each is saved and each is
    confirmed."""
    first = lists.say_on_goal(ON_GOAL, ITEM)
    assert lists.saved() == ITEM and CONFIRM in first.told, (lists.saved(), first.told)
    second = lists.say_on_goal(ON_GOAL_2, ITEM_2, request_id=RID_ON_2)
    assert lists.saved() == ITEM_2, (
        f'a message naming an item did not save it: {lists.saved()!r}, '
        f'seats {second.seats}')
    assert CONFIRM in second.told, second.told
    assert not steer_texts(second.messages), (
        f'a step that saved was re-asked: {steer_texts(second.messages)}')


def _claimed_but_not_saved(lists, first_verdict_names):
    """The message names an item, the Assistant only SAYS it saved it, and
    the verifier believes it: 'completed', naming step ``first_verdict_names``.
    Nobody refused step 1 and nothing was sent.  The Helper saves when the
    request orders it."""
    chat = lists.chat
    live = lists.verifier()

    def believing_verifier(body, n):
        if _step_two(body) or _shows_a_save(body):
            return live(body, n)
        if STEER_1 in last_text(body):
            # Asked again about step 1 (any re-ask): it still believes it.
            return _verdict('completed', 1, f'Saved {ITEM} to the list')
        return _verdict('completed', first_verdict_names, f'Saved {ITEM} to the list')

    chat.wire.answers['Assistant'] = lists.assistant(
        {'content': f'I have saved {ITEM} to your shopping list.'})
    chat.wire.answers['Helper'] = lambda body, n: (
        _call(SAVE, key=KEY, value=ITEM, for_everyone=False) if _orders_the_save(body)
        else {'content': 'Nothing is left to do.'})
    chat.wire.answers[VERIFIER] = believing_verifier
    r = chat.say(lists.s, ON_GOAL)
    assert lists.seen['refusals'] == 0, 'precondition: the verifier refused the step'
    return r


def test_a_save_that_was_claimed_but_never_made_is_still_re_asked_and_made(lists):
    """The re-ask's own job stays: a 'completed' for step 1 with no save
    made.  The walk orders the save, the Helper makes it, and the person is
    told it is saved."""
    r = _claimed_but_not_saved(lists, first_verdict_names=1)
    steers, _bound = _save_orders(r)
    assert steers, f'a save that never ran was not re-asked for: {r.seats}'
    assert lists.saved() == ITEM, (
        f'the re-asked save was not made: {lists.saved()!r}, seats {r.seats}')
    assert CONFIRM in r.told, r.told


def test_the_order_after_a_verdict_for_another_step_stays_when_it_is_right(lists):
    """rv_forcedsave's guard (the 05:53:11 turn's shape): the verdict names
    step 2, but nobody refused step 1 before it and nothing was sent to the
    person.  The item the message names is still owed its save, so the order
    is still given, the save is made and the person is told."""
    r = _claimed_but_not_saved(lists, first_verdict_names=2)
    steers, _bound = _save_orders(r)
    assert steers, (
        f'a verdict naming step 2 with no refusal and nothing sent got no '
        f'order to save: {r.seats}')
    assert lists.saved() == ITEM, (
        f'the item the message named was not saved: {lists.saved()!r}, '
        f'seats {r.seats}')
    assert CONFIRM in r.told, r.told


def _refused_once_then_a_verdict_for_step_two(lists, helper_then):
    """The message names an item.  The Assistant reads the list first, so
    the verifier says 'pending' (nothing saved yet): a refusal of step 1.
    The Helper then does ``helper_then`` once, and the verifier's next
    verdict is 'completed' naming step 2.  The Helper saves the item when
    the request orders the save."""
    chat = lists.chat
    live = lists.verifier()
    turn_ = {'helper': 0, 'verdicts': 0}

    def helper(body, n):
        if _orders_the_save(body):
            return _call(SAVE, key=KEY, value=ITEM, for_everyone=False)
        turn_['helper'] += 1
        return helper_then if turn_['helper'] == 1 else {'content': 'Nothing is left to do.'}

    def verifier(body, n):
        if _step_two(body) or _shows_a_save(body):
            return live(body, n)
        turn_['verdicts'] += 1
        if turn_['verdicts'] == 1:
            return _verdict('pending', 1, 'The item is not saved yet.')
        return _verdict('completed', 2, 'Message sent successfully to user')

    chat.wire.answers['Assistant'] = lists.assistant(_call(READ, key=KEY))
    chat.wire.answers['Helper'] = helper
    chat.wire.answers[VERIFIER] = verifier
    r = chat.say(lists.s, ON_GOAL)
    assert turn_['verdicts'] >= 2, f'precondition: no verdict named step 2: {r.seats}'
    return r


def test_the_order_stays_when_nothing_was_sent_after_the_refusal(lists):
    """rv_forcedsave's guard: step 1 was refused and then a verdict named
    step 2, but no message went to the person in between (the Helper only
    wrote a line to the group).  The person has no answer yet, so the turn
    does not end there: the save is ordered and made, and they are told."""
    r = _refused_once_then_a_verdict_for_step_two(
        lists, {'content': 'I will save the item now.'})
    steers, _bound = _save_orders(r)
    assert steers, f'the save was not ordered: {r.seats}'
    assert lists.saved() == ITEM, (lists.saved(), r.seats)
    assert CONFIRM in r.told, r.told


def test_the_order_stays_for_a_step_whose_own_words_name_a_send(lists_whose_step_sends_too):
    """rv_forcedsave's guard: step 1's own words name a send, so the message
    sent after the refusal may be the step's own work and not the person's
    answer.  The turn does not end on it: the save is ordered and made."""
    lists = lists_whose_step_sends_too
    r = _refused_once_then_a_verdict_for_step_two(
        lists, _call(SEND, text=ADDING, expects_reply=False))
    assert ADDING in r.told, f'precondition: the step did not send: {r.told}'
    steers, _bound = _save_orders(r)
    assert steers, f'the save was not ordered: {r.seats}'
    assert lists.saved() == ITEM, (lists.saved(), r.seats)
    assert CONFIRM in r.told, r.told
