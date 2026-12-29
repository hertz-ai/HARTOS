"""The agent may stay silent on speech the open mic heard that was not for it.

Owner, 15 Dec 2026: "when in call it shd not respond ... work with context it
has rather than naively responding to the audio it hears", and "we can't ask
many questions and do if else, it shd be ai native".  Owner, 30 Nov: when the
check cannot decide, the assistant answers.

Before: every final the always-on mic heard was the person's turn and got an
answer, and a turn that wrote no words ended as a failure ("I did not get an
answer ready for you. Please ask me again.").  Now the turn's OWN model may
call one tool with no arguments, stay_silent, and the turn ends with nothing
shown or said.  Silence needs that call: no call, an error or a failed turn
is answered exactly as before.

Reviewed design (rv_silent, hartos-c9, GO-WITH-CHANGES):
  * R1: the tool sets a second value on the turn's own mark in hartos.helper
    (the one yield_between_rounds, pause_requested and answer_the_pause
    read), so the round ends at the next speaker choice and every exit of
    the turn loop answers it, with no nudge, no re-steer, no synthesis round
    and no step moved.
  * R2: the tool is on no leg unless an open-mic REUSE turn attaches it.
  * R6: the open-mic fact rides the thread like the turn's voice; the one
    line of facts sits last in the seed; a typed turn's seed is unchanged.

Scope: recipe REUSE turns only.  Not the default agent, the CREATE interview,
the Roles chat or the time and visual legs.

The loop tests drive the REAL group rr.create_agents_for_user builds, real
autogen and the real wire hook, through rr.chat_agent; the model server is
the Wire of test_a_steered_helper_is_made_to_call_the_tool_it_owes.py (a fake
HTTP transport), so no test can reach a model, and every path is under
tmp_path.

    python -m pytest tests/unit/test_the_agent_may_stay_silent_on_speech_not_for_it.py -q
"""
from __future__ import annotations

import os
import sys
import threading
import types
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

pytest.importorskip('autogen', reason='autogen not installed')
pytest.importorskip('httpx')

from core import agent_tools  # noqa: E402
from hartos import helper as hh  # noqa: E402
# The real question a speaker selector asks, read before the shared harness
# below swaps the module attribute for its own hook.
from hartos.helper import yield_between_rounds as REAL_YIELD  # noqa: E402
from hartos.threadlocal import thread_local_data as tld  # noqa: E402
from tests.unit.test_create_loop_end_to_end import (  # noqa: E402,F401  (fixture)
    PROMPT_ID, USER_ID, create_env)
from tests.unit.test_a_steered_helper_is_made_to_call_the_tool_it_owes import (  # noqa: E402,F401
    RID, STEP_PROSE, _client_code, _send_call, every_list, h, last_text,
    results_of)

TOOL = 'stay_silent'
HEARD = 'so I told him we would leave by six and he said that was fine'
TYPED = 'what is the weather in Chennai today?'
PERSON_RID = 'rq-silent-person-1'


def _open_mic(value):
    setter = getattr(tld, 'set_open_mic')
    setter(value)


@pytest.fixture(autouse=True)
def _a_clean_thread():
    """Every test begins and ends with no mark and no open-mic fact on its
    thread, and as a person's own turn."""
    before = tld.get_request_id()
    hh.clear_pause_request()
    if hasattr(tld, 'set_open_mic'):
        tld.set_open_mic(False)
    tld.set_request_id(PERSON_RID)
    yield
    hh.clear_pause_request()
    if hasattr(tld, 'set_open_mic'):
        tld.set_open_mic(False)
    tld.set_request_id(before or '')


_TOOL_RESULT = [{'role': 'assistant', 'content': None,
                 'tool_calls': [{'id': 'c1', 'type': 'function',
                                 'function': {'name': TOOL, 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': 'c1', 'content': 'ok'}]


# ── the turn's mark ──────────────────────────────────────────────────────────

class TestTheTurnsMark:

    def test_choosing_silence_ends_the_round_and_every_exit_answers_it(self):
        assert hh.silence_chosen() is False
        assert hh.yield_between_rounds(_TOOL_RESULT) is False      # a person's own turn
        assert hh.choose_silence() is True
        assert hh.silence_chosen() is True
        assert hh.yield_between_rounds(_TOOL_RESULT) is True       # the round ends
        assert hh.pause_requested() is True                        # every exit reads it
        reply = hh.answer_the_pause('u_1', 1, 'a test exit')
        assert agent_tools.is_silent_turn(reply)
        assert reply == '', 'a silent turn has no words'
        assert not agent_tools.is_user_pause(reply)

    def test_never_between_a_tool_call_and_its_execution(self):
        """The other calls of the same message still run: the round ends at
        the next choice, as the pause does."""
        hh.choose_silence()
        assert hh.yield_between_rounds(_TOOL_RESULT[:1]) is False
        assert hh.yield_between_rounds(_TOOL_RESULT) is True

    def test_a_new_turn_begins_with_no_silence_chosen(self):
        """A mark left by one turn can never silence the next turn on the
        thread: the worst error is ignoring words meant for the agent."""
        hh.choose_silence()
        hh.clear_pause_request()
        assert hh.silence_chosen() is False
        assert hh.pause_requested() is False
        assert hh.yield_between_rounds(_TOOL_RESULT) is False
        assert hh.choose_silence() is True, 'the new turn may still choose it'

    def test_the_mark_belongs_to_the_turn_that_chose(self):
        hh.choose_silence()
        seen = []
        t = threading.Thread(target=lambda: seen.append(
            (hh.silence_chosen(), hh.pause_requested())))
        t.start()
        t.join(10)
        assert seen == [(False, False)]

    def test_words_that_reached_the_person_first_keep_the_turn_answered(self):
        hh.words_reached_the_person()
        assert hh.choose_silence() is False
        assert hh.silence_chosen() is False
        assert hh.pause_requested() is False
        assert hh.yield_between_rounds(_TOOL_RESULT) is False

    def test_words_that_reach_the_person_after_withdraw_the_silence(self):
        """One message of the model can call the tool and the send: the send
        went out, so the turn is answered."""
        assert hh.choose_silence() is True
        hh.words_reached_the_person()
        assert hh.silence_chosen() is False
        assert hh.pause_requested() is False
        assert hh.yield_between_rounds(_TOOL_RESULT) is False

    def test_a_background_pause_is_answered_as_before(self):
        from integrations.agent_engine import dispatch
        tld.set_request_id('daemon_goal-silent')
        with mock.patch.object(dispatch, 'person_using_the_machine',
                               return_value='user_present'):
            assert hh.yield_between_rounds() is True
        assert hh.silence_chosen() is False
        reply = hh.answer_the_pause('u_1', 2, 'a test exit')
        assert agent_tools.is_user_pause(reply)
        assert not agent_tools.is_silent_turn(reply)

    def test_an_empty_reply_is_not_a_silent_turn(self):
        """Only the exits' own answer is silence: an empty or failed reply
        is today's failure, answered as today."""
        assert not agent_tools.is_silent_turn('')
        assert not agent_tools.is_silent_turn(None)
        assert not agent_tools.is_silent_turn('Done.')


# ── the tool ─────────────────────────────────────────────────────────────────

#: The two cannot-do answers, word for word as d947ffe66 wrote them.
TYPED_NOTE = ("This message was typed and sent to you, so this turn is "
              "answered. Nothing changed.")
SENT_NOTE = ("Words already reached the person in this turn, so it is "
             "answered. Nothing changed.")


def _refused():
    """stay_silent called where it cannot be done: the refusal it raises
    (core.tool_refusal.ToolRefused), as (reply the model reads, its fields)."""
    import json
    from core.tool_refusal import ToolRefused
    with pytest.raises(ToolRefused) as caught:
        agent_tools.stay_silent()
    assert caught.value.tool == TOOL
    return str(caught.value), json.loads(str(caught.value))


class TestTheTool:

    @pytest.mark.parametrize('open_mic, sent, note, code', [
        (False, False, TYPED_NOTE, 'typed_message'),
        (True, True, SENT_NOTE, 'words_already_sent'),
    ], ids=['typed turn', 'words already sent'])
    def test_a_call_that_cannot_be_done_is_a_refusal_not_step_work(
            self, open_mic, sent, note, code):
        """Sweep conf_1216 F2: the two cannot-do answers were returned as
        plain text, which a completion gate reads as the step's work
        (core.constants.tool_reply_is_step_work).  They are raised as a
        refusal, with the same sentence."""
        from core.constants import tool_reply_failed, tool_reply_is_step_work
        _open_mic(open_mic)
        if sent:
            hh.words_reached_the_person()
        text, fields = _refused()
        assert fields['note'] == note
        assert fields['status'] == 'refused' and fields['refused'] == code
        assert tool_reply_failed(text)
        assert not tool_reply_is_step_work(text, TOOL)
        assert hh.silence_chosen() is False and hh.pause_requested() is False

    def test_the_call_that_works_is_not_a_refusal(self):
        from core.constants import tool_reply_failed
        _open_mic(True)
        assert not tool_reply_failed(agent_tools.stay_silent())

    def test_on_an_open_mic_turn_the_call_chooses_silence(self):
        _open_mic(True)
        out = agent_tools.stay_silent()
        assert isinstance(out, str) and out.strip()
        assert hh.silence_chosen() is True

    def test_on_a_typed_turn_the_call_changes_nothing_and_says_it_was_typed(self):
        _open_mic(False)
        assert 'typed' in _refused()[1]['note']
        assert hh.silence_chosen() is False
        assert hh.pause_requested() is False

    def test_after_a_send_reached_the_person_the_call_changes_nothing(self):
        _open_mic(True)
        hh.words_reached_the_person()
        assert _refused()[1]['note'].strip()
        assert hh.silence_chosen() is False

    def test_silence_is_set_apart_from_passing_a_message_on(self):
        """Sweep conf_1216 F1.  The same prompt tells the agent to pass on a
        message that is not about its goal (owner 2026-12-12, #363,
        agentic_router.PASS_IT_ON_RULE, by ask_agent).  The tool's
        description and the seed line offered silence for words "not said
        to you", which also reads on a spoken request for another agent.
        Both now keep silence to words said to no agent, and name the
        pass-it-on route by its tool; the rule itself is unchanged."""
        from hartos import reuse_recipe as rr
        from integrations import agentic_router
        for text in (agent_tools.STAY_SILENT_DESCRIPTION, rr._REUSE_OPEN_MIC_LINE):
            assert agentic_router.ASK_AGENT_TOOL in text, text
            assert 'another agent' in text, text
            assert 'not said to you' not in text, text
            assert 'must' not in text.lower() and '\n' not in text, text

    def test_on_goal_words_are_answered_and_off_goal_words_are_passed_on(self):
        """rv_bc40 F1, on top of rv_f6ed F-A.  The answer sentence had no
        goal scope ("Words said to you are answered"), so a request said TO
        the agent that is not about its goal (#359, the live case behind the
        owner's #363) read as its own to answer; the pass-on sentence named
        only words for another agent or for this computer.  Both texts now
        scope the answer to the agent's goal and name words "meant for you"
        in the pass-on.

        rv_f6ed F-A.  f6ed6c297's pass-on sentence was wider than the
        rule it names: "words meant for ... this computer are passed on"
        also reads on words said to the agent itself, which is this
        computer too, and nothing said those words are answered.  Both
        texts now say the agent's own words and words it cannot place are
        answered as on any other turn, and keep the pass-on to words that
        are not about its goal, as the rule does."""
        from hartos import reuse_recipe as rr
        for text in (agent_tools.STAY_SILENT_DESCRIPTION, rr._REUSE_OPEN_MIC_LINE):
            answered = text.index(
                'Words said to you about your goal are answered')
            passed = text.index('are passed on')
            assert answered < passed, text
            assert 'words you cannot place' in text, text
            scope = text.index('not about your goal')
            assert answered < scope < passed, text
            assert ('Words that are not about your goal and were meant for '
                    'you, for another agent or for this computer are passed '
                    'on with ask_agent') in text, text
            assert 'Words said to you are answered' not in text, text

    def test_it_takes_no_arguments(self):
        import inspect
        name, description, func = agent_tools.stay_silent_closure()
        assert name == TOOL and func is agent_tools.stay_silent
        assert not inspect.signature(func).parameters
        assert description.strip()

    def test_it_is_offered_on_need_only(self):
        from core.agent_tool_menu import (
            CREATE_ADVERTISED_TOOLS, CREATE_LEG_EXTRA_TOOLS, MAIN_LEG_CORE_TOOLS,
            ON_NEED_TOOLS, STAY_SILENT_TOOL, unasked_tools)
        assert STAY_SILENT_TOOL == TOOL
        assert TOOL in ON_NEED_TOOLS
        assert TOOL not in MAIN_LEG_CORE_TOOLS
        assert TOOL not in CREATE_LEG_EXTRA_TOOLS
        assert TOOL not in CREATE_ADVERTISED_TOOLS
        # Even handed to a leg's list, the time and visual legs drop it.
        assert unasked_tools([agent_tools.stay_silent_closure()]) == []

    def test_no_leg_builds_it_into_its_closures(self):
        """CREATE's main leg, its per-step attach and request_tools, and the
        time and visual legs all read build_core_tool_closures: the tool is
        not in it, so none of them can offer it and no recipe can bank it."""
        import json
        from core.agent_tool_menu import (
            attachable_tool_names, create_helper_keep, main_leg_core_tools,
            unasked_tools)
        tools = agent_tools.build_core_tool_closures({
            'user_id': 'u-silent', 'prompt_id': 77, 'agent_data': {},
            'helper_fun': None, 'user_prompt': 'u-silent_77',
            'request_id_list': {}, 'recent_file_id': None, 'scheduler': None,
            'send_message_to_user1': lambda *a, **k: None,
            'retrieve_json': json.loads, 'strip_json_values': lambda d: d,
            'save_conversation_db': lambda *a, **k: None})
        names = [n for n, _d, _f in tools]
        assert 'send_message_to_user' in names, 'precondition: the closures were built'
        assert TOOL not in names
        assert TOOL not in [n for n, _d, _f in main_leg_core_tools(tools)]
        assert TOOL not in [n for n, _d, _f in unasked_tools(tools)]
        assert TOOL not in attachable_tool_names(SimpleNamespace(_tools={}), tools)
        assert TOOL not in create_helper_keep(set(names), set(names))


# ── a typed message that joins the running turn ──────────────────────────────

def _join(kept):
    """One round boundary of a running turn at which ``kept`` (what the
    person sent meanwhile) joins it: the real hartos.helper.joins_kept_words
    around a selector that picks the Assistant."""
    from core.constants import PERSON_SEATS
    person, assistant, manager = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()
    person.name, assistant.name = next(iter(PERSON_SEATS)), 'Assistant'
    group = SimpleNamespace(messages=[{'role': 'user', 'content': 'earlier words'}],
                            agents=[person, assistant], append=mock.MagicMock())
    selection = hh.joins_kept_words(lambda _last, _gc: assistant, 'u_1', lambda: manager)
    with mock.patch.object(hh, 'take_kept_words',
                           return_value=[(('u_1', 'chat'), one) for one in kept]):
        assert selection(assistant, group) is assistant
    assert person.send.called, 'precondition: the words joined the turn'


class TestATypedMessageJoinsTheRunningTurn:
    """A message the person typed while an open-mic turn runs joins that turn
    at its next round (owner 2026-12-01).  From then on the turn holds words
    sent to the agent, so the tool answers as on a typed turn."""

    def test_a_typed_message_joining_makes_the_turn_answered(self):
        _open_mic(True)
        _join([{'words': 'and what about tomorrow?', 'open_mic': False}])
        assert tld.get_open_mic() is False
        assert _refused()[1]['note'] == TYPED_NOTE
        assert hh.silence_chosen() is False

    def test_one_typed_message_among_finals_is_enough(self):
        _open_mic(True)
        _join([{'words': 'see you at six', 'open_mic': True},
               {'words': 'and what about tomorrow?'}])
        assert tld.get_open_mic() is False

    def test_more_open_mic_finals_joining_leave_the_turn_open_mic(self):
        _open_mic(True)
        _join([{'words': 'see you at six', 'open_mic': True}])
        assert tld.get_open_mic() is True
        agent_tools.stay_silent()
        assert hh.silence_chosen() is True

    @pytest.mark.parametrize('sent, said', [(False, 'no'), (True, 'yes')])
    def test_the_log_line_counts_the_finals_and_says_if_the_turn_had_sent(
            self, sent, said):
        """Counts only: how many of the joined messages the open mic heard,
        and whether this turn had already sent the person something."""
        _open_mic(True)
        if sent:
            hh.words_reached_the_person()
        with mock.patch.object(hh, '_safe_log') as logged:
            _join([{'words': 'see you at six', 'open_mic': True},
                   {'words': 'bring the blue one', 'open_mic': True},
                   {'words': 'and what about tomorrow?'}])
        lines = [c.args[1] for c in logged.call_args_list]
        assert lines == ['[TURN] u_1: 3 message(s) sent while busy joined the '
                         'running turn (2 heard by the open mic; this turn had '
                         f'sent: {said})',
                         '[TURN] u_1: 3 joined message(s) will not be in the chat '
                         'history: this turn has no request to save them with']


# ── the seed ─────────────────────────────────────────────────────────────────

_SEED_UP = 'child-1_4343'
_SEED_RID = '1762822187123'
_SEED_ACTION = 'Deliver the reply as Rumi in 2-3 short, kind sentences.'
_SPOKEN = {'turn': _SEED_RID, 'avatar_id': 'rumi', 'media_mode': 'audio', 'language': 'en'}
_NO_CAPTIONS = ('details', 'user has not performed any actions yet.')
_CAMERA = ('<Last_5_Minutes_Visual_Context_Start>, A child waves on '
           '2026-12-05T12:18:20, <Last_5_Minutes_Visual_Context_End>')

#: A typed, unspoken turn's seed for the inputs above, recorded on the parent
#: commit 3cbe0ce93 (before this change) by running _reuse_seed_message there.
#: A literal, not a call: the product's own builder is what is under test.
TYPED_SEED_ON_THE_PARENT = (
    "Perform this action -> Action #1:Deliver the reply as Rumi in 2-3 short, "
    "kind sentences.\n\nwhat is the weather in Chennai today?\n follow these "
    "steps: [{'send the reply': {'tool_name': 'send_message_to_user', "
    "'code': None}}]")


class _SeedTask:
    current_action = 1
    evidence_seen_call_ids = set()

    def get_action(self, idx):
        return {'action': _SEED_ACTION}


def _seat(*names):
    return SimpleNamespace(llm_config={'tools': [
        {'type': 'function', 'function': {'name': n}} for n in names]})


@pytest.fixture
def seed():
    """_reuse_seed_message for one fake session (the pattern of
    test_a_voiced_reuse_turn_is_told_how_to_sing.py)."""
    from hartos import reuse_recipe as rr
    stores = (rr.user_tasks, rr.recipes, rr.request_id_list, rr.user_agents)
    saved = [s.get(_SEED_UP) for s in stores]
    rr.user_tasks[_SEED_UP] = _SeedTask()
    rr.recipes[_SEED_UP] = {'actions': [{'recipe': [
        {'steps': 'send the reply', 'tool_name': 'send_message_to_user'}]}]}
    rr.request_id_list[_SEED_UP] = _SEED_RID

    def make(words, *, voice=None, open_mic=False, offered=True,
             details=_NO_CAPTIONS):
        tools = ('send_message_to_user',) + ((TOOL,) if offered else ())
        rr.user_agents[_SEED_UP] = (_seat(*tools), None, None, None, _seat(*tools))
        tld.set_turn_voice(voice)
        if open_mic or hasattr(tld, 'set_open_mic'):
            _open_mic(open_mic)
        with mock.patch.object(rr, 'get_action_user_details',
                               mock.MagicMock(return_value=details)), \
                mock.patch.object(rr, '_reuse_voice_window', return_value=''), \
                mock.patch.object(rr, 'current_app',
                                  types.SimpleNamespace(logger=mock.MagicMock())):
            return rr._reuse_seed_message(_SEED_UP, words)
    yield SimpleNamespace(make=make, rr=rr)
    tld.set_turn_voice(None)
    for store, was in zip(stores, saved):
        if was is None:
            store.pop(_SEED_UP, None)
        else:
            store[_SEED_UP] = was


class TestTheSeed:

    def test_a_typed_turns_seed_is_byte_for_byte_the_parents(self, seed):
        got = seed.make(TYPED)
        assert got == TYPED_SEED_ON_THE_PARENT, repr(got)

    def test_a_typed_turn_is_unchanged_even_while_the_tool_sits_on_the_seat(self, seed):
        assert seed.make(TYPED, offered=True) == seed.make(TYPED, offered=False)
        assert seed.make(TYPED, offered=True) == TYPED_SEED_ON_THE_PARENT

    def test_an_open_mic_turn_carries_the_line_last(self, seed):
        from integrations.channels.media import tts_text_normalizer
        line = seed.rr._REUSE_OPEN_MIC_LINE
        got = seed.make(HEARD, voice=_SPOKEN, open_mic=True,
                        details=('details', _CAMERA))
        assert got.endswith(line), got[-400:]
        assert got.count(line) == 1
        sing = tts_text_normalizer.SING_TAG_INSTRUCTION
        assert got.index(HEARD) < got.index(_CAMERA) < got.index(sing) < got.index(line)

    def test_the_line_adds_nothing_else_to_the_seed(self, seed):
        line = seed.rr._REUSE_OPEN_MIC_LINE
        typed = seed.make(HEARD, voice=_SPOKEN)
        heard = seed.make(HEARD, voice=_SPOKEN, open_mic=True)
        assert heard == f'{typed}\n\n{line}'

    def test_the_line_states_facts_and_names_the_tool(self, seed):
        line = seed.rr._REUSE_OPEN_MIC_LINE
        assert TOOL in line
        assert 'microphone' in line and 'send' in line
        assert 'not their words' in line, 'it sits after "Their words:"'
        assert '\n' not in line, 'one line'

    def test_a_turn_without_the_tool_is_not_told_of_it(self, seed):
        """The line names a tool: a turn whose attach did not put it on the
        Assistant's schema is seeded as a typed turn is."""
        assert (seed.make(HEARD, open_mic=True, offered=False)
                == seed.make(HEARD, open_mic=False, offered=False))


# ── the real turn ────────────────────────────────────────────────────────────

def _tools_of(body):
    return {((t or {}).get('function') or {}).get('name')
            for t in (body.get('tools') or [])}


def _silent_then_wrong(body, n):
    """The Assistant calls the tool, alone, on its first call.  Any later
    call says so in words no silent turn may contain."""
    if n == 1:
        return {'content': None, 'calls': [(TOOL, {})]}
    return {'content': 'ASKED-AGAIN-AFTER-THE-SILENT-CALL'}


@pytest.fixture
def real(h, monkeypatch):
    """The real REUSE turn (rr.chat_agent) on the shared real group, with the
    real between-rounds question."""
    rr = h.rr
    h.between.hook = REAL_YIELD
    monkeypatch.setattr(rr, 'get_role', lambda *a, **k: 'Planner')

    def build(step=STEP_PROSE):
        s = h.build(step_text=step)
        rr.user_journey[s.up] = 'UseBot'
        rr.llm_call_track[s.up] = {'count': 0, 'original_prompt': False}
        return s

    def say(s, words, *, open_mic, request_id=RID):
        mark, gmark = len(h.wire.sent), len(s.group.messages)
        tld.set_request_id(request_id)
        _open_mic(open_mic)
        try:
            with h.env.app.app_context():
                reply = rr.chat_agent(USER_ID, words, PROMPT_ID, None, request_id)
        finally:
            _open_mic(False)
        return SimpleNamespace(reply=reply, sent=h.wire.sent[mark:],
                               messages=list(s.group.messages[gmark:]))
    yield SimpleNamespace(h=h, rr=rr, build=build, say=say)
    for store in ('user_journey', 'llm_call_track'):
        cache = getattr(rr, store, None)
        if cache is not None and hasattr(cache, 'pop'):
            cache.pop(f'{USER_ID}_{PROMPT_ID}', None)


def _texts(r, s):
    out = [str(m.get('content') or '') for m in r.messages if isinstance(m, dict)]
    for msgs in every_list(s):
        out.extend(str(m.get('content') or '') for m in msgs if isinstance(m, dict))
    return out


def test_the_silent_call_ends_the_turn_with_nothing_more_asked(real, caplog):
    """THE CASE.  The open mic hears words, the Assistant's one model call
    is the tool, and the turn ends there: no autonomy nudge, no "write your
    answer" re-steer, no synthesis round and its "Please ask me again", no
    verdict and no step moved; nothing reaches the person."""
    import logging
    from hartos.lifecycle_hooks import get_action_state
    h, rr = real.h, real.rr
    s = real.build()
    h.wire.answers['Assistant'] = _silent_then_wrong
    state_before = get_action_state(s.up, 1)
    with caplog.at_level(logging.INFO):
        r = real.say(s, HEARD, open_mic=True)

    assert agent_tools.is_silent_turn(r.reply), repr(r.reply)
    assert [x.seat for x in r.sent] == ['Assistant'], (
        f'the turn asked a model again after the silent call: {[x.seat for x in r.sent]}')
    first = r.sent[0].body
    assert TOOL in _tools_of(first), 'the open-mic turn did not carry the tool'
    assert last_text(first).endswith(rr._REUSE_OPEN_MIC_LINE), last_text(first)[-300:]
    assert results_of(every_list(s), TOOL), 'the tool never ran'
    said = _texts(r, s)
    for unwanted in (rr._REUSE_AUTONOMY_NUDGE, rr._REUSE_SYNTHESIS_STEER,
                     'Action 1 is NOT complete', 'Write now, in full',
                     'ASKED-AGAIN-AFTER-THE-SILENT-CALL'):
        assert not any(unwanted in t for t in said), f'the turn went on: {unwanted!r}'
    assert h.person == [], 'something was sent to the person'
    assert rr.user_tasks[s.up].current_action == 1, 'the step moved'
    assert get_action_state(s.up, 1) == state_before, 'the step changed state'
    lines = [rec.getMessage() for rec in caplog.records if TOOL in rec.getMessage()
             and 'SILENT' in rec.getMessage()]
    assert len(lines) == 1, lines
    assert HEARD not in ' '.join(rec.getMessage() for rec in caplog.records
                                 if 'SILENT' in rec.getMessage())


def test_a_send_then_the_silent_call_is_an_answered_turn(real):
    """The model sent the person words and called the tool in one message:
    the words went out, so the turn is answered as before."""
    h = real.h
    s = real.build()
    sent_text = 'It is 31 degrees and humid in Chennai today.'
    h.wire.answers['Assistant'] = lambda body, n: (
        {'content': None, 'calls': [_send_call(sent_text), (TOOL, {})]} if n == 1
        else {'content': 'TERMINATE'})
    r = real.say(s, HEARD, open_mic=True)
    assert [p.get('message') for p in h.person] == [sent_text], h.person
    assert not agent_tools.is_silent_turn(r.reply), 'a turn that sent words went silent'
    assert isinstance(r.reply, str) and r.reply.strip()
    assert hh.silence_chosen() is False


def test_the_silent_call_then_a_send_is_an_answered_turn(real):
    h = real.h
    s = real.build()
    sent_text = 'It is 31 degrees and humid in Chennai today.'
    h.wire.answers['Assistant'] = lambda body, n: (
        {'content': None, 'calls': [(TOOL, {}), _send_call(sent_text)]} if n == 1
        else {'content': 'TERMINATE'})
    r = real.say(s, HEARD, open_mic=True)
    assert [p.get('message') for p in h.person] == [sent_text], h.person
    assert not agent_tools.is_silent_turn(r.reply), 'a turn that sent words went silent'
    assert isinstance(r.reply, str) and r.reply.strip()


def test_the_next_turn_is_answered_and_a_typed_turn_never_carries_the_tool(real):
    """The mark of one turn never silences the next turn of the session, and
    the tool an open-mic turn attached is gone from a typed turn's menu."""
    h, rr = real.h, real.rr
    s = real.build()
    h.wire.answers['Assistant'] = _silent_then_wrong
    first = real.say(s, HEARD, open_mic=True)
    assert agent_tools.is_silent_turn(first.reply), 'precondition: a silent turn'

    answer = 'It is 31 degrees and humid in Chennai today. Carry an umbrella after 4 pm.'
    h.wire.answers['Assistant'] = lambda body, n: {'content': answer}
    second = real.say(s, TYPED, open_mic=False, request_id='rq-silent-typed-2')
    assert not agent_tools.is_silent_turn(second.reply), 'the next turn was silenced'
    assert isinstance(second.reply, str) and second.reply.strip()
    bodies = [x.body for x in second.sent]
    assert bodies, 'the typed turn never asked a model'
    assert all(TOOL not in _tools_of(b) for b in bodies), 'a typed turn carried the tool'
    # This turn's own seed says nothing of the open mic.  (The earlier
    # turn's seed stays in the history as it was sent, line and all.)
    seed = rr._reuse_turn_start[s.up]['seed_text']
    assert TYPED in seed and rr._REUSE_OPEN_MIC_LINE not in seed, seed[-300:]
    for b in bodies:
        text = last_text(b)
        if TYPED in text:
            assert rr._REUSE_OPEN_MIC_LINE not in text[text.rindex(TYPED):], text[-300:]


def test_a_typed_turn_that_calls_the_tool_anyway_is_answered(real):
    """The tool stays runnable on the seats after an open-mic turn attached
    it.  Called on a typed turn it changes nothing and says the message was
    typed."""
    h = real.h
    s = real.build()
    h.wire.answers['Assistant'] = _silent_then_wrong
    assert agent_tools.is_silent_turn(real.say(s, HEARD, open_mic=True).reply)

    # The Wire counts a seat's calls over the whole test, so "this turn's
    # first Assistant call" is counted here.
    asked = len(h.wire.of('Assistant'))
    h.wire.answers['Assistant'] = lambda body, n: (
        {'content': None, 'calls': [(TOOL, {})]} if n == asked + 1
        else {'content': 'It is 31 degrees and humid in Chennai today.'})
    r = real.say(s, TYPED, open_mic=False, request_id='rq-silent-typed-3')
    assert len(h.wire.call_ids.get(TOOL) or []) == 2, 'precondition: the typed turn called it'
    assert not agent_tools.is_silent_turn(r.reply), 'a typed turn went silent'
    assert isinstance(r.reply, str) and r.reply.strip()
    assert len(h.wire.of('Assistant', r.sent)) >= 2, 'the turn ended on the call'
    assert any('typed' in body for body in results_of(every_list(s), TOOL)), (
        results_of(every_list(s), TOOL))


def test_the_tool_is_kept_when_the_schema_is_trimmed(real, monkeypatch):
    """No saved step names the tool, so without protection the fit to the
    model's context defers it first (as it did the move-person tool)."""
    from core.agent_tool_menu import helper_tool_names
    rr = real.rr
    s = real.build()
    protected = []
    monkeypatch.setattr(agent_tools, 'fit_schema_to_ctx',
                        lambda _agent, protect=(), **_k: protected.append(set(protect)))
    with real.h.env.app.app_context():
        _open_mic(True)
        rr._reuse_offer_silence(s.up)
        assert TOOL in helper_tool_names(s.assistant)
        rr._attach_named_tools_for_action(s.up)
        assert len(protected) == 2 and all(TOOL in p for p in protected), protected
        del protected[:]
        _open_mic(False)
        rr._reuse_offer_silence(s.up)
        assert TOOL not in helper_tool_names(s.assistant)
        assert TOOL not in helper_tool_names(s.helper)
        rr._attach_named_tools_for_action(s.up)
        assert len(protected) == 2 and not any(TOOL in p for p in protected), protected


def test_the_time_and_visual_legs_never_hold_the_tool(real):
    from core.agent_tool_menu import helper_tool_names
    rr = real.rr
    s = real.build()
    with real.h.env.app.app_context():
        _open_mic(True)
        rr._reuse_offer_silence(s.up)
    main = {id(s.assistant), id(s.helper)}
    for seat in s.built:
        if id(seat) in main or not hasattr(seat, 'llm_config'):
            continue
        assert TOOL not in helper_tool_names(seat), getattr(seat, 'name', seat)
        assert TOOL not in (getattr(seat, '_function_map', None) or {}), (
            getattr(seat, 'name', seat))


# ── a step that waits for the person (rv_d947 F1) ────────────────────────────

#: A step whose words name a tool besides the send: not an "ask only" step
#: (reuse_recipe._reuse_ask_only_step), the shape of a drill that asks the
#: child to say a sound and then saves the attempt.
STEP_DRILL = ("save_data_in_memory: ask the person to say 'ba', then save "
              "what they said under the key attempt")
EARLIER_RID = 'rq-silent-earlier-ask-1'


@pytest.mark.parametrize('step', [STEP_PROSE, STEP_DRILL], ids=['ask step', 'drill step'])
def test_a_silent_turn_leaves_a_waiting_step_waiting(real, step):
    """rv_d947 F1.  A step waits for the person's reply.  The open mic then
    hears room talk, the turn is seeded with it as the reply (the gate
    resumes the step first), and the model calls stay_silent.  The step must
    still read as waiting, and the room's words must not stay recorded as
    the person's reply: otherwise a background turn runs the step without
    the person's answer."""
    from hartos.lifecycle_hooks import person_waits_on
    h, rr = real.h, real.rr
    s = real.build(step)
    flow = rr._reuse_action_flow(s.up, 1)
    # An earlier turn of the person's asked and holds, by the canonical wait.
    rr.request_id_list[s.up] = EARLIER_RID
    tld.set_request_id(EARLIER_RID)
    with h.env.app.app_context():
        assert rr._reuse_wait_for_the_person(s.up, 1, 'the test: an earlier turn asked')
    assert person_waits_on(s.up, 1, flow), 'precondition: the step waits for the person'

    h.wire.answers['Assistant'] = _silent_then_wrong
    r = real.say(s, HEARD, open_mic=True)

    assert agent_tools.is_silent_turn(r.reply), repr(r.reply)
    assert rr._REUSE_REPLY_PREFACE in last_text(r.sent[0].body), (
        'precondition: the turn was seeded as the reply to the open question')
    assert person_waits_on(s.up, 1, flow), (
        'the step stopped waiting for the person after a turn that said nothing')
    assert s.up not in rr._reuse_pending_reply, (
        "the room's words stayed recorded as the person's reply")
    assert rr.user_tasks[s.up].current_action == 1
    assert h.person == []
