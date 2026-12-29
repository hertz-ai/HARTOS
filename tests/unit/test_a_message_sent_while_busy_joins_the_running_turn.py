"""A message sent while the agent is busy joins the turn that is running.

Owner 2026-12-01: a message sent while busy "shd be automatically associated
and understood in context means when the server can accept that request and
add it part of its next request to LLM while still processing previous
message ... like when kids speaks a sentence as response slowly so that the
last message holds the entire sentence but all previous can be cancelled in
light of new info ... This saves computes and redundant processing of
incomplete information", and then: "do it, this is just a check before if
there is a response for last request and append as new user message".

Until now such a message was kept (hartos.helper.admit_turn) and read only
once the running turn had ended, as a turn of its own
(hart_intelligence_entry._read_kept_messages): the running turn went on
answering words the person had already added to.  Now, at each round boundary
of the running turn's main group chat (REUSE's and CREATE's state_transition,
wrapped by hartos.helper.joins_kept_words), what the person sent meanwhile is
first appended as the person seat's new message, the way autogen's run_chat
records a speaker's, and then the selector chooses who answers it, seeing the
person spoke last: the model call it picks reads the words, and the waiting
turn finds nothing.  Never between a tool call and its result, never on a
thread that is not the running turn; when the round ends on the words (or
the selection raises), they go back to the waiting turn, which reads them as
before.

Real autogen GroupChat and GroupChatManager; the seats are agents with
llm_config=False whose registered reply functions record the messages their
model call is given; the real turn registry (admit_turn, the waiting turn);
the real _read_kept_messages with its /chat replay and its publish recorded;
CREATE's own selector on the group create_agents builds, through the CREATE
loop's harness (test_create_loop_end_to_end.create_env).

    ./venv/Scripts/python.exe -m pytest tests/unit/test_a_message_sent_while_busy_joins_the_running_turn.py -q -p no:cacheprovider --noconftest
"""
import threading
import time
from unittest.mock import patch

import pytest

# The CREATE loop's own harness (real create_agents, scripted seats, no model
# or network) and the idle desk it assumes, for the CREATE selector's case.
from tests.conftest import idle_desktop  # noqa: F401
from tests.unit.test_create_loop_end_to_end import (  # noqa: F401
    ACTIONS, PROMPT_ID, UP, USER_ID, create_env)

pytestmark = pytest.mark.timeout(240)

WAIT = 20
#: The /chat turn's group (hart_intelligence_entry._CHAT_TURN_GROUP, checked
#: in the test that imports it).
CHAT = 'chat'
CALL = {'id': 'call_1', 'type': 'function',
        'function': {'name': 'draw', 'arguments': '{"what": "dog"}'}}
#: Who speaks after whom, as both main selectors route it: a person's message
#: to the Assistant, the Assistant's plain answer to the verifier, and the
#: verifier's verdict ends the round.
_ROUTE = {'User': 'Assistant', 'Assistant': 'StatusVerifier', 'StatusVerifier': None}


@pytest.fixture(scope='module')
def hie():
    import hart_intelligence_entry
    return hart_intelligence_entry


def _kept(words, request_id, user_id, prompt_id):
    """A kept request as /chat keeps one (hart_intelligence_entry._kept_request)."""
    return {'words': words, 'request_id': request_id, 'open_mic': False,
            'body': {'user_id': user_id, 'prompt_id': prompt_id, 'prompt': words,
                     'request_id': request_id},
            'headers': {}, 'peer': '127.0.0.1'}


class _Person:
    """One person's conversation: ``say`` is a message they send from their
    own request thread, admitted by the real admit_turn."""

    def __init__(self, user_id, prompt_id, run_kept):
        self.user_id, self.prompt_id = user_id, prompt_id
        self.user_prompt = f'{user_id}_{prompt_id}'
        self.run_kept = run_kept
        self.sent = 0

    def say(self, words):
        from hartos.helper import admit_turn
        self.sent += 1
        verdict = []
        kept = _kept(words, f'req-{self.sent}', self.user_id, self.prompt_id)
        t = threading.Thread(target=lambda: verdict.append(admit_turn(
            self.user_prompt, CHAT, person=True, kept=kept, run_kept=self.run_kept)))
        t.start()
        t.join(WAIT)
        return verdict[0]


class _Recorder:
    """run_kept for the waiting turn: what it was given, and when."""

    def __init__(self, then=None):
        self.got = []
        self.done = threading.Event()
        self.then = then

    def __call__(self, requests):
        try:
            self.got.append([r.get('words') for r in requests])
            if self.then is not None:
                self.then(requests)
        finally:
            self.done.set()


class _Read:
    """The real _read_kept_messages as the waiting turn's run_kept, with its
    /chat replay and its publish recorded."""

    def __init__(self, hie, person_ids):
        self.hie = hie
        self.user_id, self.prompt_id = person_ids
        self.replays, self.published = [], []
        self.recorder = _Recorder(then=lambda requests: hie._read_kept_messages(
            self.user_id, self.prompt_id, requests))

    def _replay(self, body, headers, remote_addr=None, heard=None):
        self.replays.append(dict(body))
        return 200, {'response': 'answered'}

    def _publish(self, **kwargs):
        self.published.append(kwargs)
        return True

    def __enter__(self):
        self._patches = [patch.object(self.hie, '_replay_chat', side_effect=self._replay),
                         patch('core.peer_link.crossbar_publish.publish_agent_message',
                               side_effect=self._publish)]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()


class _Group:
    """A real autogen group chat: the person seat 'User' and model seats
    (``seats``, 'Assistant' and 'Helper' unless named) whose model calls are
    recorded.  ``picks`` are the selector's choices by seat name in order, or
    a function of the last speaker's name, as REUSE's and CREATE's route by
    who spoke last (None ends the chat); the selector is wrapped as REUSE and
    CREATE wrap theirs, and ``asked`` keeps what each selection saw: (the
    last speaker's name, the newest message's text).  ``says[name]`` are each
    seat's replies in order; ``during[(name, n)]`` runs inside that seat's
    n-th model call (the person typing meanwhile)."""

    def __init__(self, user_prompt, picks, says, during=None, person_seat=True,
                 seats=('Assistant', 'Helper')):
        import autogen
        from hartos import helper
        self.calls, self.asked = [], []
        self.says = {k: list(v) for k, v in says.items()}
        self.during = during or {}
        self.user = autogen.UserProxyAgent('User' if person_seat else 'Instructor',
                                           human_input_mode='NEVER', llm_config=False,
                                           code_execution_config=False)
        models = [autogen.ConversableAgent(name, llm_config=False, human_input_mode='NEVER')
                  for name in seats]
        for seat in models:
            seat.register_reply([autogen.Agent, None], self._model_call, position=0)
        self.seats = {a.name: a for a in [self.user] + models}
        self.assistant, self.helper = self.seats.get('Assistant'), self.seats.get('Helper')
        route = picks if callable(picks) else (lambda _last, order=list(picks): order.pop(0))

        def select(last_speaker, groupchat):
            self.asked.append((last_speaker.name, groupchat.messages[-1].get('content')))
            name = route(last_speaker.name)
            return None if name is None else self.seats[name]

        self.chat = autogen.GroupChat(
            agents=[self.user] + models, messages=[], max_round=10,
            speaker_selection_method=helper.joins_kept_words(
                select, user_prompt, lambda: self.manager),
            allow_repeat_speaker=False, send_introductions=False)
        self.manager = autogen.GroupChatManager(groupchat=self.chat, llm_config=False)

    def _model_call(self, recipient, messages=None, sender=None, config=None):
        n = sum(1 for name, _m in self.calls if name == recipient.name) + 1
        self.calls.append((recipient.name, [dict(m) for m in messages]))
        hook = self.during.get((recipient.name, n))
        if hook is not None:
            hook()
        return True, self.says[recipient.name].pop(0)

    def run(self, first):
        self.user.initiate_chat(self.manager, message=first, clear_history=False,
                                silent=True)

    def log(self):
        """The group's log as (speaker, text)."""
        return [(m.get('name'), m.get('content')) for m in self.chat.messages]

    def seen_by(self, name, n=1):
        return [msgs for who, msgs in self.calls if who == name][n - 1]


def _still_kept(helper, user_prompt):
    with helper._TURNS_IN_FLIGHT_LOCK:
        waiting = helper.TURN_WAITERS.get((user_prompt, CHAT)) or {}
        return [k.get('words') for k in waiting.get('kept') or []]


def _settled(helper, user_prompt):
    """The waiting turn ended and the conversation holds no mark."""
    key = (user_prompt, CHAT)
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        busy = [t for t in threading.enumerate() if t.name == f'kept-turn-{user_prompt}']
        if not busy and key not in helper.TURNS_IN_FLIGHT and key not in helper.TURN_WAITERS:
            return key not in helper.PERSON_TURNS
        time.sleep(0.05)
    return False


def _joined_lines(log_calls):
    return [c.args[1] for c in log_calls if 'sent while busy joined' in str(c.args[1:2])]


# -- (a) the next model call reads the words; the waiting turn reads nothing ---

def test_the_words_join_the_next_model_call_and_the_waiting_turn_reads_nothing(hie):
    from hartos import helper
    assert hie._CHAT_TURN_GROUP == CHAT
    ids = ('u-join-a', 'p-join-a')
    with _Read(hie, ids) as read:
        person = _Person(*ids, run_kept=read.recorder)
        up = person.user_prompt
        verdicts, kept_at_boundary = [], []
        group = _Group(up, picks=lambda last: {'User': 'Assistant', 'Assistant': None}[last],
                       says={'Assistant': ['A dog, sitting.', 'A dog and a cat.']},
                       during={('Assistant', 1): lambda: verdicts.append(person.say('and a cat')),
                               ('Assistant', 2): lambda: kept_at_boundary.append(
                                   _still_kept(helper, up))})
        assert helper.admit_turn(up, CHAT, person=True) == 'run'
        try:
            with patch.object(helper, '_safe_log', wraps=helper._safe_log) as logged:
                group.run('draw a dog')
        finally:
            helper.leave_admitted_turn(up, CHAT)
        assert read.recorder.done.wait(WAIT), 'the waiting turn never ran'
        assert _settled(helper, up)

    assert verdicts == ['kept']
    # The words went in first: the selection saw the person spoke last, and
    # the model call it chose reads them as the person's newest message,
    # right after the answer they came during.
    assert group.asked == [('User', 'draw a dog'), ('User', 'and a cat'),
                           ('Assistant', 'A dog and a cat.')]
    seen = group.seen_by('Assistant', 2)
    assert seen[-1] == {'content': 'and a cat', 'role': 'user', 'name': 'User'}, seen
    assert seen[-2]['content'] == 'A dog, sitting.' and seen[-2]['name'] == 'Assistant'
    assert group.log() == [('User', 'draw a dog'), ('Assistant', 'A dog, sitting.'),
                           ('User', 'and a cat'), ('Assistant', 'A dog and a cat.')]
    # Recorded the way run_chat records a speaker's message: the person seat
    # sent it to the manager, and the manager to every other seat (the Helper
    # too, which never spoke).
    assert {'content': 'and a cat', 'role': 'assistant', 'name': 'User'} \
        in group.user.chat_messages[group.manager]
    assert {'content': 'and a cat', 'role': 'user', 'name': 'User'} \
        in group.manager.chat_messages[group.user]
    assert {'content': 'and a cat', 'role': 'user', 'name': 'User'} \
        in group.helper.chat_messages[group.manager]
    # Taken once: nothing was left kept by the time the Assistant answered...
    assert kept_at_boundary == [[]]
    assert _joined_lines(logged.call_args_list) == [
        f'[TURN] {up}: 1 message(s) sent while busy joined the running turn '
        f'(0 heard by the open mic; this turn had sent: no)']
    # ... and the waiting turn, once the running turn left, read no words:
    # _read_kept_messages ran no /chat replay and published nothing.
    assert read.recorder.got == [[]]
    assert read.replays == [] and read.published == []


# -- (b) never between a tool call and its result --------------------------------

def test_after_a_pending_tool_call_nothing_is_taken_until_its_result():
    from hartos import helper
    waiting = _Recorder()
    person = _Person('u-join-b', 'p-join-b', run_kept=waiting)
    up = person.user_prompt
    result = {'role': 'tool', 'content': 'a dog, drawn',
              'tool_responses': [{'tool_call_id': 'call_1', 'role': 'tool',
                                  'content': 'a dog, drawn'}]}
    kept_during_call = []
    group = _Group(up, picks=['Assistant', 'Helper', 'Assistant', None],
                   says={'Assistant': [{'content': None, 'tool_calls': [CALL]},
                                       'Here is a dog, and a cat next.'],
                         'Helper': [result]},
                   during={('Assistant', 1): lambda: person.say('and a cat'),
                           ('Helper', 1): lambda: kept_during_call.append(
                               _still_kept(helper, up))})
    assert helper.admit_turn(up, CHAT, person=True) == 'run'
    try:
        group.run('draw a dog')
    finally:
        helper.leave_admitted_turn(up, CHAT)
    assert waiting.done.wait(WAIT)
    assert _settled(helper, up)

    # The executor's call came straight after the tool call, words untouched.
    executor_saw = group.seen_by('Helper')
    assert executor_saw[-1].get('tool_calls') == [CALL]
    assert not any(m.get('content') == 'and a cat' for m in executor_saw)
    assert kept_during_call == [['and a cat']]
    # At the next boundary, after the result, the words joined before the
    # selection, which saw the person spoke last.
    assert [who for who, _text in group.asked] == ['User', 'Assistant', 'User', 'Assistant']
    assert group.asked[2] == ('User', 'and a cat')
    saw = group.seen_by('Assistant', 2)
    assert saw[-1] == {'content': 'and a cat', 'role': 'user', 'name': 'User'}, saw
    assert saw[-2]['content'] == 'a dog, drawn' and saw[-2]['role'] == 'tool'
    assert [who for who, _ in group.log()] == ['User', 'Assistant', 'Helper', 'User', 'Assistant']
    assert waiting.got == [[]]


# -- (c) a selection that raises gives the words back ----------------------------

class _Preempted(Exception):
    """What a selector raises to stop its turn (CREATE's state_transition
    raises KeyboardInterrupt to preempt a daemon turn for the person)."""


def test_when_the_selection_raises_the_words_go_back_and_it_raises_on(hie):
    from hartos import helper
    ids = ('u-join-c', 'p-join-c')
    with _Read(hie, ids) as read:
        person = _Person(*ids, run_kept=read.recorder)
        up = person.user_prompt

        def preempted_after_the_join(last):
            if len(group.asked) == 1:
                return 'Assistant'
            raise _Preempted('the turn stops here')
        group = _Group(up, picks=preempted_after_the_join,
                       says={'Assistant': ['A dog, sitting.']},
                       during={('Assistant', 1): lambda: person.say('and a cat')})
        assert helper.admit_turn(up, CHAT, person=True) == 'run'
        try:
            with pytest.raises(_Preempted):
                group.run('draw a dog')
            back = _still_kept(helper, up)
        finally:
            helper.leave_admitted_turn(up, CHAT)
        assert read.recorder.done.wait(WAIT), 'the waiting turn never ran'
        assert _settled(helper, up)

    assert group.asked[1] == ('User', 'and a cat')
    assert back == ['and a cat']
    assert read.recorder.got == [['and a cat']]
    assert [r['prompt'] for r in read.replays] == ['and a cat']
    assert [p['text'] for p in read.published] == ['answered']


# -- (d) a thread that is not the running turn takes nothing ---------------------

def test_a_thread_that_is_not_the_running_turn_takes_nothing():
    from hartos import helper
    waiting = _Recorder()
    person = _Person('u-join-d', 'p-join-d', run_kept=waiting)
    up = person.user_prompt
    inside, leave = threading.Event(), threading.Event()

    def running_turn():
        assert helper.admit_turn(up, CHAT, person=True) == 'run'
        inside.set()
        leave.wait(WAIT)
        helper.leave_admitted_turn(up, CHAT)
    running = threading.Thread(target=running_turn, daemon=True)
    running.start()
    assert inside.wait(WAIT)
    try:
        assert person.say('and a cat') == 'kept'
        # This thread drives another group of the same conversation, not the
        # running /chat turn: it takes nothing, by hand or at its rounds.
        group = _Group(up, picks=['Assistant', 'Helper', None],
                       says={'Assistant': ['A dog.'], 'Helper': ['Done.']})
        with helper.turn_in_flight(up, 'reuse'):
            assert helper.take_kept_words(up) == []
            group.run('draw a dog')
        assert not any(m.get('content') == 'and a cat'
                       for _who, msgs in group.calls for m in msgs)
        assert _still_kept(helper, up) == ['and a cat']
    finally:
        leave.set()
    assert waiting.done.wait(WAIT)
    assert waiting.got == [['and a cat']]
    assert _settled(helper, up)


# -- (e) the same words sent twice join once ------------------------------------

def test_the_same_words_sent_twice_join_once():
    from hartos import helper
    waiting = _Recorder()
    person = _Person('u-join-e', 'p-join-e', run_kept=waiting)
    up = person.user_prompt

    def three_sends():
        for words in ('and a cat', ' and a cat ', 'and a bird'):
            assert person.say(words) == 'kept'
    group = _Group(up, picks=lambda last: {'User': 'Assistant', 'Assistant': None}[last],
                   says={'Assistant': ['A dog.', 'A dog, a cat and a bird.']},
                   during={('Assistant', 1): three_sends})
    assert helper.admit_turn(up, CHAT, person=True) == 'run'
    try:
        with patch.object(helper, '_safe_log', wraps=helper._safe_log) as logged:
            group.run('draw a dog')
    finally:
        helper.leave_admitted_turn(up, CHAT)
    assert waiting.done.wait(WAIT)
    assert _settled(helper, up)

    persons = [text for who, text in group.log() if who == 'User']
    assert persons == ['draw a dog', 'and a cat\nand a bird']
    assert group.seen_by('Assistant', 2)[-1]['content'] == 'and a cat\nand a bird'
    assert _joined_lines(logged.call_args_list) == [
        f'[TURN] {up}: 3 message(s) sent while busy joined the running turn '
        f'(0 heard by the open mic; this turn had sent: no)']
    assert waiting.got == [[]]


# -- a group with no person seat takes nothing -----------------------------------

def test_a_group_with_no_person_seat_leaves_the_words_for_the_waiting_turn():
    from hartos import helper
    waiting = _Recorder()
    person = _Person('u-join-f', 'p-join-f', run_kept=waiting)
    up = person.user_prompt
    group = _Group(up, picks=['Assistant', 'Helper', None],
                   says={'Assistant': ['A dog.'], 'Helper': ['Done.']},
                   during={('Assistant', 1): lambda: person.say('and a cat')},
                   person_seat=False)
    assert helper.admit_turn(up, CHAT, person=True) == 'run'
    try:
        group.run('draw a dog')
        assert _still_kept(helper, up) == ['and a cat']
    finally:
        helper.leave_admitted_turn(up, CHAT)
    assert waiting.done.wait(WAIT)
    assert waiting.got == [['and a cat']]
    assert not any(m.get('content') == 'and a cat'
                   for _who, msgs in group.calls for m in msgs)
    assert _settled(helper, up)


# -- (g) the words go in first, so the selector routes them ----------------------

def test_words_sent_before_the_verdict_go_to_the_assistant_not_the_verifier():
    """Review F1/F2: the person speaks while the agent finishes its step, and
    the verifier would speak next.  The words go in before the selection, so
    the selector sees the person spoke last and the Assistant answers them;
    the verifier then judges the Assistant's answer, never the person's
    words."""
    from hartos import helper
    waiting = _Recorder()
    person = _Person('u-join-g', 'p-join-g', run_kept=waiting)
    up = person.user_prompt
    group = _Group(up, picks=lambda last: _ROUTE[last],
                   says={'Assistant': ['A dog, sitting.', 'A dog and a cat.'],
                         'StatusVerifier': ['{"status": "completed"}']},
                   during={('Assistant', 1): lambda: person.say('and a cat')},
                   seats=('Assistant', 'StatusVerifier'))
    assert helper.admit_turn(up, CHAT, person=True) == 'run'
    try:
        group.run('draw a dog')
    finally:
        helper.leave_admitted_turn(up, CHAT)
    assert waiting.done.wait(WAIT)
    assert _settled(helper, up)

    assert group.asked == [('User', 'draw a dog'), ('User', 'and a cat'),
                           ('Assistant', 'A dog and a cat.'),
                           ('StatusVerifier', '{"status": "completed"}')]
    answered = group.seen_by('Assistant', 2)
    assert answered[-1] == {'content': 'and a cat', 'role': 'user', 'name': 'User'}
    assert answered[-2]['content'] == 'A dog, sitting.'
    judged = group.seen_by('StatusVerifier')
    assert judged[-1]['content'] == 'A dog and a cat.'
    assert waiting.got == [[]]


# -- (h) a round that ends after the join gives the words back --------------------

def test_when_the_round_ends_after_the_join_the_words_go_back_in_order(hie):
    """Review F1: the selection that sees the person's words ends the round
    (REUSE's yield for a background turn, a verdict, any end).  Nobody in
    this turn answers them, so they go back to the waiting turn, before what
    the person sent meanwhile, and it reads them all as before."""
    from hartos import helper
    ids = ('u-join-h', 'p-join-h')
    with _Read(hie, ids) as read:
        person = _Person(*ids, run_kept=read.recorder)
        up = person.user_prompt
        late = []

        def ends_after_the_join(last):
            if len(group.asked) == 1:
                return 'Assistant'
            late.append(person.say('and a fish'))     # sent while this round decides
            return None

        def two_sends():
            for words in ('and a cat', 'and a bird'):
                assert person.say(words) == 'kept'
        group = _Group(up, picks=ends_after_the_join,
                       says={'Assistant': ['A dog, sitting.']},
                       during={('Assistant', 1): two_sends})
        assert helper.admit_turn(up, CHAT, person=True) == 'run'
        try:
            group.run('draw a dog')
            back = _still_kept(helper, up)
        finally:
            helper.leave_admitted_turn(up, CHAT)
        assert read.recorder.done.wait(WAIT), 'the waiting turn never ran'
        assert _settled(helper, up)

    assert group.asked[1] == ('User', 'and a cat\nand a bird')
    assert late == ['kept']
    assert back == ['and a cat', 'and a bird', 'and a fish']
    assert read.recorder.got == [['and a cat', 'and a bird', 'and a fish']]
    assert [r['prompt'] for r in read.replays] == ['and a cat\nand a bird\nand a fish']


# -- (h2) what joined is saved in the chat history ---------------------------

def _run_with(ids, sent, says=('A dog, sitting.', 'A dog and a cat.'), ends=False):
    """One running turn during whose first model call ``sent`` (kept-request
    changes, one per message) arrives; the rows its reply exit takes, and the
    group.  The join itself saves none."""
    from flask import Flask, request
    from hartos import helper
    from integrations.social.chat_messages import take_joined_words
    recorder = _Recorder()
    person = _Person(*ids, run_kept=recorder)
    up = person.user_prompt

    def arrive():
        for n, change in enumerate(sent, 1):
            kept = _kept(change['words'], f'req-{n}', *ids)
            kept['body'].update(change.get('body') or {})
            kept['request_id'] = change.get('request_id', kept['request_id'])
            t = threading.Thread(target=lambda k=kept: helper.admit_turn(
                up, CHAT, person=True, kept=k, run_kept=recorder))
            t.start()
            t.join(WAIT)

    def route(last):
        if last == 'User' and not (ends and len(group.asked) > 1):
            return 'Assistant'
        return None
    group = _Group(up, picks=route, says={'Assistant': list(says)},
                   during={('Assistant', 1): arrive})
    with patch('integrations.social.chat_messages.persist_and_publish_async') as writer, \
            Flask('turn').test_request_context('/chat', method='POST'):
        assert helper.admit_turn(up, CHAT, person=True) == 'run'
        try:
            group.run('draw a dog')
        finally:
            helper.leave_admitted_turn(up, CHAT)
        assert recorder.done.wait(WAIT), 'the waiting turn never ran'
        assert _settled(helper, up)
        assert not writer.called, 'saved before the words the turn began with'
        rows = take_joined_words(request.environ)
        assert take_joined_words(request.environ) == [], 'saved twice'
    return rows, group


def test_words_that_joined_are_saved_as_the_persons_row():
    """Live 22 Dec 2026, installed #60: 6 of 17 spoken messages joined a
    running turn and none is in the saved chat: only /chat's reply exit saves
    the person's words, and a message that joined has no reply of its own."""
    rows, _ = _run_with(('u-join-s', 'p-join-s'), [
        {'words': 'and a cat', 'body': {'device_id': 'phone-1'}}])
    assert [(r['user_id'], r['role'], r['content'], str(r['prompt_id']),
             r['request_id'], r['device_id']) for r in rows] == [
        ('u-join-s', 'user', 'and a cat', 'p-join-s', 'req-1', 'phone-1')]


def test_a_secret_in_words_that_join_reaches_neither_the_model_nor_the_history():
    """The door keeps a message before /chat's secret redactor has read it."""
    key = 'sk-' + 'a1B2' * 12
    rows, group = _run_with(('u-join-k', 'p-join-k'), [{'words': f'my key is {key}'}])
    assert len(rows) == 1 and key not in rows[0]['content']
    assert key not in str(group.seen_by('Assistant', 2))


def test_words_given_back_are_not_saved_by_the_join():
    """The waiting turn's /chat replay saves them, so they are saved once."""
    rows, _ = _run_with(('u-join-b', 'p-join-b'), [{'words': 'and a cat'}], ends=True)
    assert rows == []


def test_words_their_own_door_saved_are_not_saved_again():
    """A channel's message: chat_messages.is_persons_own_message's rule."""
    rows, _ = _run_with(('u-join-c', 'p-join-c'), [
        {'words': 'and a cat', 'body': {'channel_context': {'channel': 'telegram'}}}])
    assert rows == []


# -- (i) CREATE records the joined words as the person's --------------------------

def test_create_records_the_joined_words_as_the_persons_words(create_env, monkeypatch):
    """Review F3: CREATE's state_transition records the newest message in the
    conversation history, as the person's ('user') when the person seat
    spoke it.  The words go in before it runs, so they are recorded as the
    person's words, and it routes them to the Assistant.  The real
    create_agents group and selector (the CREATE loop's own harness).

    Review rv_4c0b F1: the agent's line the words come after is the newest
    message no selection saw (the join appends the words before selecting),
    so it was never recorded and the history read as if the agent had said
    nothing.  The join records it first, through the one recorder
    state_transition uses: the history holds both lines, in the order said."""
    from hartos import helper
    from hartos.helper import Action
    env = create_env
    recorded = []
    monkeypatch.setattr(helper, 'history',
                        lambda _user, _prompt, role, content, *a, **k:
                        recorded.append((role, content)))
    monkeypatch.setitem(env.cr.user_tasks, UP, Action(list(ACTIONS)))
    waiting = _Recorder()
    person = _Person(str(USER_ID), str(PROMPT_ID), run_kept=waiting)
    assert person.user_prompt == UP
    with env.app.app_context():
        author, assistant, _executor, group, manager, _ci, _agents = env.cr.create_agents(
            USER_ID, env.cr.user_tasks[UP], PROMPT_ID)
        group.append({'role': 'user', 'content': 'Collected the three sources.'},
                     assistant)
        assert helper.admit_turn(UP, CHAT, person=True) == 'run'
        try:
            assert person.say('and a cat') == 'kept'
            chosen = group.speaker_selection_method(assistant, group)
        finally:
            helper.leave_admitted_turn(UP, CHAT)
    assert waiting.done.wait(WAIT)
    assert _settled(helper, UP)

    assert recorded == [('AI', 'Collected the three sources.'), ('user', 'and a cat')], recorded
    assert chosen is assistant
    assert group.messages[-1]['name'] == author.name == 'UserProxy'
    assert {'content': 'and a cat', 'role': 'user', 'name': 'UserProxy'} \
        in assistant.chat_messages[manager]
    assert waiting.got == [[]]


def test_create_joins_the_words_when_the_history_cannot_be_written(create_env, monkeypatch):
    """rv_4c0b F1, the guard on the new record: a history write that fails
    (the person's memory store down) is logged as state_transition logs it,
    and never stops the join.  The words still reach the Assistant and the
    waiting turn reads nothing."""
    from hartos import helper
    from hartos.helper import Action
    env = create_env

    def store_down(*_a, **_k):
        raise RuntimeError('memory store down')
    monkeypatch.setattr(helper, 'history', store_down)
    monkeypatch.setitem(env.cr.user_tasks, UP, Action(list(ACTIONS)))
    waiting = _Recorder()
    person = _Person(str(USER_ID), str(PROMPT_ID), run_kept=waiting)
    with env.app.app_context():
        _author, assistant, _executor, group, manager, _ci, _agents = env.cr.create_agents(
            USER_ID, env.cr.user_tasks[UP], PROMPT_ID)
        group.append({'role': 'user', 'content': 'Collected the three sources.'},
                     assistant)
        assert helper.admit_turn(UP, CHAT, person=True) == 'run'
        try:
            assert person.say('and a cat') == 'kept'
            chosen = group.speaker_selection_method(assistant, group)
        finally:
            helper.leave_admitted_turn(UP, CHAT)
    assert waiting.done.wait(WAIT)
    assert _settled(helper, UP)

    assert chosen is assistant
    assert group.messages[-1]['name'] == 'UserProxy'
    assert {'content': 'and a cat', 'role': 'user', 'name': 'UserProxy'} \
        in assistant.chat_messages[manager]
    assert waiting.got == [[]]
