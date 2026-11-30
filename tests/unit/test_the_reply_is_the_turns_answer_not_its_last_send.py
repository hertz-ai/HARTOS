"""A turn whose words went out through the send tool replies with its newest
send, in every round, as b06b29405 picks it.

THE LIVE DEFECT, STILL OPEN (source Nunba on the local 4B, 18 Nov 2026
22:26-22:27 IST, research agent 1795014914479, a test account): action 2 gave
up and the synthesis steered a round.  In that round the 4B sent the answer
(about 1,350 characters), then "I'm ready to continue gathering more
information ..." (146), both declared expects_reply=false, and the reply was
the narration.

Two picks that took the answer (98395453b: the longest send everywhere;
971c6049a: the same in the steered round only) were REJECTED (rv_9839,
rv_971c): a crawl text, a search JSON, an earlier lesson's echo or a praise
sent before a short newer send is the same shape, and they replied with it.
The owner, 20 Nov 2026: "There would not be any regression."  So the pick is
b06b29405's again, and the live shape is pinned below as a STRICT xfail for
the owner's option (b): the end-of-turn reply never repeats a send the person
already has and carries only text they have not seen, which needs an
"already shown" state on the page.

Kept from the reworks: the finaliser replies with the newest send (MF1, a
stale "checking now" never beats "Sorry, the order lookup failed."), a
pre-steer text re-sent in the steered round does not replace the report the
round wrote, and every shape rv_9839 and rv_971c measured replies as on
b06b29405.

    python -m pytest tests/unit/test_the_reply_is_the_turns_answer_not_its_last_send.py -q --noconftest
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..')))

RESEARCH = '5ef553d3-24ef-47ba-b6aa-da0b5c7e33d5_1795014914479'
TURN = 'msg_1795014914479_sim'

ANSWER = ("Here is what I found about replying when someone says 'go ahead':\n"
          "1. 'Thank you, I'll proceed then.' acknowledges the permission.\n"
          "2. 'Great, I'll get started right away.' shows readiness.\n"
          "3. 'Thanks! I'll keep you posted.' promises an update.\n"
          "In a formal setting the first is safest; with colleagues the third "
          "keeps them in the loop.")
NARRATION = ("I'm ready to continue gathering more information whenever you "
             "need it.")
PROGRESS = "Sure, let me look up your order status. One moment."
COURTESY = "Anything else I can help with?"


def _seed(turn):
    return {'role': 'user', 'name': 'ChatInstructor',
            'content': f'Perform this action -> Action #2 for request {turn}'}


_UNDECLARED = object()


def _send(call_id, text, expects_reply=False):
    args = {'text': text}
    if expects_reply is not _UNDECLARED:
        args['expects_reply'] = expects_reply
    return {'role': 'assistant', 'name': 'Assistant', 'content': '',
            'tool_calls': [{'id': call_id, 'type': 'function', 'function': {
                'name': 'send_message_to_user', 'arguments': json.dumps(args)}}]}


def _receipt(call_id, turn=TURN):
    return {'role': 'tool', 'name': 'Assistant', 'tool_call_id': call_id,
            'content': 'Message sent successfully to user with request_id: '
                       + turn}


def _verdict(status='pending', message='Working on it.'):
    return {'role': 'user', 'name': 'StatusVerifier',
            'content': json.dumps({'status': status, 'action_id': 2,
                                   'message': message})}


def _card(call_id, question):
    return {'role': 'assistant', 'name': 'Assistant', 'content': '',
            'tool_calls': [{'id': call_id, 'type': 'function', 'function': {
                'name': 'ask_person', 'arguments': json.dumps({
                    'component': {'title': question,
                                  'fields': [{'label': question}]}})}}]}


def _card_result(call_id, ask_id='ask-1'):
    return {'role': 'tool', 'name': 'Assistant', 'tool_call_id': call_id,
            'content': json.dumps({'status': 'waiting_for_person',
                                   'ask_id': ask_id})}


class _Task:
    def __init__(self, current_action=2, total=3):
        self.current_action = current_action
        self.actions = [{'action': 'step %d' % i,
                         'can_perform_without_user_input': 'yes'}
                        for i in range(1, total + 1)]
        self.evidence_vacuous_action = None


class _Chat:
    def __init__(self, messages):
        self.agents = []
        self.messages = list(messages)


class _Manager:
    def __init__(self):
        self._oai_messages = {}


class _Round:
    """The steering seat: records the steer and plays the live round into
    the group log."""

    def __init__(self, chat, round_messages=()):
        self.chat = chat
        self.round_messages = [dict(m) for m in round_messages]
        self.messages = []

    def initiate_chat(self, recipient=None, message=None, **kw):
        self.messages.append(message)
        self.chat.messages.extend(self.round_messages)


@pytest.fixture
def rr():
    import hartos.reuse_recipe as mod
    return mod


def _run(rr, monkeypatch, history, round_messages=(), state='gave_up',
         task=None):
    monkeypatch.setattr(rr, '_reuse_turn_start',
                        {RESEARCH: {'seed_text': _seed(TURN)['content']}},
                        raising=True)
    monkeypatch.setattr(rr, 'request_id_list', {RESEARCH: TURN}, raising=True)
    monkeypatch.setattr(rr, '_reuse_outstanding_tools',
                        lambda *a, **k: [], raising=True)
    monkeypatch.setattr(rr, '_reuse_held_action',
                        lambda user_prompt: None, raising=True)
    monkeypatch.setattr(rr, 'ledger_open_ask',
                        lambda user_prompt, action_id, flow: None, raising=True)
    monkeypatch.setattr(rr, '_reuse_action_flow',
                        lambda user_prompt, action_id: 0, raising=True)
    monkeypatch.setattr(rr, '_reuse_action_declares_user_pause',
                        lambda user_prompt, action_id: False, raising=True)
    monkeypatch.setattr(rr, 'get_action_state',
                        lambda user_prompt, action_id: getattr(
                            rr.ActionState, state.upper()), raising=True)
    monkeypatch.setitem(rr.user_tasks, RESEARCH, task or _Task())
    chat = _Chat(history)
    seat = _Round(chat, round_messages)
    rr._reuse_synthesis_turn(RESEARCH, chat, _Manager(), seat)
    return chat, seat


def _reply(rr, chat):
    """What the synthesis set as the reply: the tail it appended."""
    tail = chat.messages[-1]
    return tail.get('content') if rr._reuse_message_is_user_answer(tail) else None


OPTION_B = (
    "the live research narration (18 Nov 2026, agent 1795014914479) stays "
    "open: the owner ruled no regression (20 Nov 2026), and no pick of one "
    "send tells a narration from a short answer.  Open for the owner's "
    "option (b): the end-of-turn reply never repeats a send the person "
    "already has and carries only text they have not seen, which needs an "
    "'already shown' state on the page")


class TestTheLiveNarrationShapeStaysOpen:
    """The steered round sent the answer, then a short line after it.  The
    newest send is the reply, as on b06b29405.  STRICT xfails: one that
    starts passing means the reply rule changed, and the owner decides."""

    @pytest.mark.xfail(strict=True, reason=OPTION_B)
    def test_the_live_research_round_replies_with_the_answer(self, rr, monkeypatch):
        """22:26:27 the answer, 22:26:42 the narration, both declared false."""
        chat, seat = _run(rr, monkeypatch, [_seed(TURN), _verdict()],
                          round_messages=[_send('c_ans', ANSWER),
                                          _receipt('c_ans'),
                                          _send('c_nar', NARRATION),
                                          _receipt('c_nar'), _verdict()])
        assert len(seat.messages) == 1, 'the round was steered, as live'
        assert _reply(rr, chat) == ANSWER, _reply(rr, chat)

    @pytest.mark.xfail(strict=True, reason=OPTION_B)
    def test_an_undeclared_narration_after_the_answer(self, rr, monkeypatch):
        chat, _seat = _run(rr, monkeypatch, [_seed(TURN), _verdict()],
                           round_messages=[_send('c_ans', ANSWER),
                                           _receipt('c_ans'),
                                           _send('c_nar', NARRATION, _UNDECLARED),
                                           _receipt('c_nar'), _verdict()])
        assert _reply(rr, chat) == ANSWER, _reply(rr, chat)

    @pytest.mark.xfail(strict=True, reason=OPTION_B)
    def test_an_undeclared_courtesy_line_after_the_answer(self, rr, monkeypatch):
        chat, _seat = _run(rr, monkeypatch, [_seed(TURN), _verdict()],
                           round_messages=[_send('c_ans', ANSWER),
                                           _receipt('c_ans'),
                                           _send('c_q', COURTESY, _UNDECLARED),
                                           _receipt('c_q'), _verdict()])
        assert _reply(rr, chat) == ANSWER, _reply(rr, chat)

    @pytest.mark.xfail(strict=True, reason=OPTION_B)
    def test_a_waiting_card_before_a_narration_send(self, rr, monkeypatch):
        """The card's question went out first, then a narration send: the
        newest send is the reply, as on b06b29405."""
        q = 'Which of these replies do you like best?'
        chat, _seat = _run(rr, monkeypatch, [_seed(TURN), _verdict()],
                           round_messages=[_card('c_card', q),
                                           _card_result('c_card'),
                                           _send('c_nar', NARRATION),
                                           _receipt('c_nar'), _verdict()])
        assert _reply(rr, chat) == q, _reply(rr, chat)


class TestTheSteeredRoundRepliesWithItsNewestSend:

    def test_a_declared_question_after_the_answer_is_the_reply(self, rr, monkeypatch):
        chat, _seat = _run(rr, monkeypatch, [_seed(TURN), _verdict()],
                           round_messages=[_send('c_ans', ANSWER),
                                           _receipt('c_ans'),
                                           _send('c_q', COURTESY, True),
                                           _receipt('c_q'), _verdict()])
        assert _reply(rr, chat) == COURTESY, _reply(rr, chat)

    def test_a_send_from_before_the_steer_is_not_the_rounds(self, rr, monkeypatch):
        """7188e162e's probe: a progress note went out before the action gave
        up, and the round wrote nothing.  The note is not the reply."""
        chat, seat = _run(rr, monkeypatch,
                          [_seed(TURN), _send('c_pre', PROGRESS),
                           _receipt('c_pre'), _verdict()],
                          round_messages=[_verdict()])
        assert len(seat.messages) == 1
        assert _reply(rr, chat) != PROGRESS

    def test_a_newer_declared_send_after_a_waiting_card(self, rr, monkeypatch):
        """rv_971c's p1: a card, then a newer send that declared a question.
        The newest, the send."""
        q = 'Which of these replies do you like best?'
        ask = "Do you want more detail on any of these?"
        chat, _seat = _run(rr, monkeypatch, [_seed(TURN), _verdict()],
                           round_messages=[_card('c_card', q),
                                           _card_result('c_card'),
                                           _send('c_q', ask, True),
                                           _receipt('c_q'), _verdict()])
        assert _reply(rr, chat) == ask, _reply(rr, chat)


# -- rv_9839's review of 98395453b: the shapes it measured worse -------------
DECLARED_Q = "Do you want more detail on any of these?"
HONEST = ("I could not finish: the order lookup failed, so I do not have your "
          "order status yet, and the remaining steps were not reached.")
CRAWL = ("Go ahead - Cambridge Dictionary. go ahead phrasal verb. to start to "
         "do something: We've received permission to go ahead with the new "
         "building. Go ahead and eat before it gets cold. Synonyms: proceed, "
         "advance, carry on. Examples of go ahead. These examples are from "
         "corpora and from sources on the web. Cookies Settings Accept All "
         "Cookies Privacy and Cookies Policy.") * 2
SHORT_ANSWER = ("Say 'Thank you, I'll proceed then.' - it is the safest reply "
                "in any setting.")
PRAISE = ("Great job, Arjun! You said Amma perfectly - your mother will be so "
          "proud of you. Let's keep going with the next family member now.")
MISDECLARED_Q = "Arjun, who is this, Amma or Appa?"
# Longer than ANSWER, and refused by the answer rules: it names a seat.
SEAT_LINE = "I asked the StatusVerifier to check each of these for you: " + ANSWER
JSON_TOOL_OUT = json.dumps({'results': [
    {'title': 'go ahead - Cambridge Dictionary',
     'url': 'https://dictionary.cambridge.org/dictionary/english/go-ahead',
     'snippet': 'to start to do something: We have received permission to go '
                'ahead with the new building.'},
    {'title': 'Go ahead definition and meaning',
     'url': 'https://www.collinsdictionary.com/dictionary/english/go-ahead',
     'snippet': 'If someone goes ahead with something, they begin to do it or '
                'make it, especially after planning, promising, or asking '
                'permission to do it.'}]})
EARLIER_LESSON = ("Yesterday's lesson: when someone says 'go ahead', thank them "
                  "and say what you will do next.  For example: 'Thanks, I'll "
                  "send the draft by five.'  Practise it with a colleague "
                  "today and tell me how it went.  Remember to keep it short "
                  "and friendly, and to name the next step you will take.")
NEW_SHORT = "Today: try 'Great, I'll start now.' with your manager."


class TestTheShapesTheAnswerPicksGotWorse:
    """rv_9839 (98395453b) and rv_971c (971c6049a): each shape replies as on
    b06b29405, the turn's newest send."""

    def test_an_older_declared_question_does_not_beat_a_newer_answer(
            self, rr, monkeypatch):
        """s10: RED on 98395453b, the older declared question was the
        reply."""
        chat, _seat = _run(rr, monkeypatch, [_seed(TURN), _verdict()],
                           round_messages=[_send('c_q', DECLARED_Q, True),
                                           _receipt('c_q'),
                                           _send('c_ans', ANSWER),
                                           _receipt('c_ans'), _verdict()])
        assert _reply(rr, chat) == ANSWER, _reply(rr, chat)

    def test_a_declared_name_call_does_not_beat_the_newer_prompts(
            self, rr, monkeypatch):
        """s14, the speech agent: "Arjun!" declared, then two newer prompts.
        RED on 98395453b: "Arjun!" was the reply."""
        newest = 'Arjun, can you see the mirror? Look at it.'
        chat, _seat = _run(rr, monkeypatch, [_seed(TURN), _verdict()],
                           round_messages=[_send('c1', 'Arjun!', True),
                                           _receipt('c1'),
                                           _send('c2', 'Arjun, look here!'),
                                           _receipt('c2'),
                                           _send('c3', newest),
                                           _receipt('c3'), _verdict()])
        assert _reply(rr, chat) == newest, _reply(rr, chat)

    @pytest.mark.parametrize('older,newer', [
        (CRAWL, SHORT_ANSWER),               # s06a
        (JSON_TOOL_OUT, SHORT_ANSWER),       # s06b
        (EARLIER_LESSON, NEW_SHORT),         # s07
        (PRAISE, MISDECLARED_Q),             # s13, the speech agent
    ], ids=['s06a_crawl', 's06b_search_json', 's07_earlier_lesson',
            's13_praise_then_question'])
    def test_a_short_newer_send_after_a_longer_one_is_the_reply(
            self, rr, monkeypatch, older, newer):
        """RED on 971c6049a (rv_971c): the longer older send was the reply."""
        chat, _seat = _run(rr, monkeypatch, [_seed(TURN), _verdict()],
                           round_messages=[_send('c1', older), _receipt('c1'),
                                           _send('c2', newer), _receipt('c2'),
                                           _verdict()])
        assert _reply(rr, chat) == newer, _reply(rr, chat)

    def test_a_pre_steer_text_sent_again_does_not_beat_the_rounds_report(
            self, rr, monkeypatch):
        """s09a (MF1): the progress note went out before the steer; the
        round sent it again under a new call id and wrote the honest report.
        The report is the reply.  RED on 98395453b: the progress note.
        (Live, the send tool answers "already sent" to a second identical
        send in one request, which is no delivery; this pins the pick on its
        own.)"""
        chat, _seat = _run(rr, monkeypatch,
                           [_seed(TURN), _send('c_pre', PROGRESS),
                            _receipt('c_pre'), _verdict()],
                           round_messages=[_send('c_re', PROGRESS),
                                           _receipt('c_re'),
                                           {'role': 'user', 'name': 'Assistant',
                                            'content': HONEST}])
        assert _reply(rr, chat) == HONEST, _reply(rr, chat)

    def test_a_newest_send_the_answer_rules_refuse_is_not_the_reply(
            self, rr, monkeypatch):
        """The shape of rv_9839's m04: an answer, then a longer send naming a
        seat.  The newest send is refused, so no send is the reply here, as
        on b06b29405 (971c6049a took the answer)."""
        chat, _seat = _run(rr, monkeypatch, [_seed(TURN), _verdict()],
                           round_messages=[_send('c_ans', ANSWER),
                                           _receipt('c_ans'),
                                           _send('c_seat', SEAT_LINE),
                                           _receipt('c_seat'), _verdict()])
        assert _reply(rr, chat) is None, _reply(rr, chat)
        assert chat.messages[-1].get('content') != SEAT_LINE


class TestAFinishedTurnRepliesWithItsNewestSend:
    """MF2: no steer, every step finished; the newest send is the reply, as
    before 98395453b.  Both RED on 98395453b."""

    def test_a_short_answer_after_a_crawl_text(self, rr, monkeypatch):
        """f02: the crawl text was the reply on 98395453b."""
        chat, seat = _run(rr, monkeypatch,
                          [_seed(TURN), _send('c1', CRAWL), _receipt('c1'),
                           _send('c2', SHORT_ANSWER), _receipt('c2'),
                           _verdict()],
                          task=_Task(current_action=4, total=3))
        assert seat.messages == []
        assert _reply(rr, chat) == SHORT_ANSWER, _reply(rr, chat)

    def test_the_childs_question_after_a_praise(self, rr, monkeypatch):
        """f05: the question the 4B declared false, not the praise."""
        chat, seat = _run(rr, monkeypatch,
                          [_seed(TURN), _send('c1', PRAISE), _receipt('c1'),
                           _send('c2', MISDECLARED_Q), _receipt('c2'),
                           _verdict()],
                          task=_Task(current_action=4, total=3))
        assert seat.messages == []
        assert _reply(rr, chat) == MISDECLARED_Q, _reply(rr, chat)


# -- A send that carried only a piece of its own message's words --------------
# MEASURED 2026-11-30 10:05:45 IST, Nunba installed build, agent 362 Story
# Weaver (one step: "text_generation: Generate a gentle, original bedtime story
# ... on the topic extracted from the user's latest message"), REUSE request
# 98ec08e1, llm_outbound.jsonl: the Assistant wrote the whole story as its
# message's words and, in the same message, called send_message_to_user with
# only the story's last line.  "[SYNTHESIS] this turn's words reached the
# person through the send tool and every step it ran finished" made that line
# the reply; the person never got the story.  The next turn (346de66d) also
# delivered one closing line; its message's words were not logged.  In the
# 29-30 Nov outbound logs, of 37 to 40 Assistant messages or sends that carry
# words (by how they are counted; rv_d3ef), the others narrate the call ("Let me
# send a proper message to the user instead:") and do not hold the send's
# text; the story is the only one that does.
STORY_SEND = "Goodnight, brave Little Turtle and you too."
STORY_WORDS = ("Let me tell you a gentle bedtime story about a brave little "
               "turtle who learns to swim.\n\nLittle Turtle lived at the bottom "
               "of a quiet pond where the water was still and calm. One sunny "
               "morning he pushed himself forward, his flippers paddled gently, "
               "and he found he could move!\n\n" + STORY_SEND)
SEND_NOTE = "I need to send the answer to the user now:"


def _send_with_words(call_id, text, words):
    msg = _send(call_id, text)
    msg['content'] = words
    return msg


class TestASendThatCarriedAPieceOfItsMessagesWords:
    """No steer, every step finished, as live.  The words the message wrote
    reached the person only in part, so they are the reply; a message whose
    words narrate the send, or only repeat it, keeps the send as the reply."""

    def _finished(self, rr, monkeypatch, history):
        return _run(rr, monkeypatch, [_seed(TURN), *history,
                                      _verdict('completed', 'sent')],
                    task=_Task(current_action=2, total=1))

    def test_the_story_its_message_wrote_is_the_reply(self, rr, monkeypatch):
        """RED before the fix: the reply was the last line only."""
        chat, seat = self._finished(rr, monkeypatch, [
            _send_with_words('c1', STORY_SEND, STORY_WORDS), _receipt('c1')])
        assert seat.messages == []
        assert _reply(rr, chat) == STORY_WORDS, _reply(rr, chat)

    def test_words_that_narrate_the_send_stay_out(self, rr, monkeypatch):
        """The measured narration shapes: the send carries the answer."""
        chat, _seat = self._finished(rr, monkeypatch, [
            _send_with_words('c1', ANSWER, SEND_NOTE), _receipt('c1')])
        assert _reply(rr, chat) == ANSWER, _reply(rr, chat)

    def test_words_that_only_repeat_the_send_reply_with_the_send(
            self, rr, monkeypatch):
        chat, _seat = self._finished(rr, monkeypatch, [
            _send_with_words('c1', ANSWER, ANSWER), _receipt('c1')])
        assert _reply(rr, chat) == ANSWER, _reply(rr, chat)

    def test_words_the_answer_rules_refuse_keep_the_send_as_the_reply(
            self, rr, monkeypatch):
        """rv_96a5 F1 (its probe P3): the words hold the send but name a
        seat, so the answer rules refuse them.  The send stays the reply and
        no extra round is posted, as before 96a580c06; RED on 96a580c06 (it
        dropped the send and steered a round)."""
        words = STORY_WORDS + "\n\nStatusVerifier, the story has been sent."
        chat, seat = self._finished(rr, monkeypatch, [
            _send_with_words('c1', STORY_SEND, words), _receipt('c1')])
        assert seat.messages == [], seat.messages
        assert _reply(rr, chat) == STORY_SEND, _reply(rr, chat)

    def test_a_newer_send_after_the_story_is_still_the_reply(
            self, rr, monkeypatch):
        """Only the newest send's own message is read: a later send of its
        own is the reply, as b06b29405 picks it."""
        chat, _seat = self._finished(rr, monkeypatch, [
            _send_with_words('c1', STORY_SEND, STORY_WORDS), _receipt('c1'),
            _send('c2', COURTESY), _receipt('c2')])
        assert _reply(rr, chat) == COURTESY, _reply(rr, chat)


# -- What the person receives: the real finaliser -----------------------------
# rv_9839's fa/fb/fc/fg/ff through the real get_agent_response, with fakes
# only at the autogen boundary (the harness of
# test_a_reply_is_never_a_seats_own_note.TestTheReplyIsThisTurnsOwnWords).

_F_USER, _F_PROMPT, _F_REQ = 'reply-answer-user', 9839, 'reply-answer-req-1'
EARLIER_SEED = ("Teach me page 2\n\nPerform this action -> Action #1:Answer "
                "the person's question.")
EARLIER_REPLY = "Yesterday's lesson: page 2 is about clouds. Well done!"
LONG_PROGRESS = ('Sure, let me look up your order status for order 4471 placed '
                 'last week. I am checking with the store now, this can take a '
                 'moment.')
SORRY = 'Sorry, the order lookup failed.'
RECOVERED = 'Your order 4471 shipped on 19 Nov and arrives tomorrow.'
RETRYING = 'One moment, I am trying the lookup again.'
NEXT_PROMPT = 'Well done! Now say Amma.'
FAIL_NOTE = ('The order lookup returned an error, so I could not find the '
             'order. Let me try another way:')
NOTE = ('I see the child responded with "Aaa!" - this is a sound they made '
        'when called. Now I need to save this response to memory. '
        "Let me save the child's response:")
INTRO = ("Hi Arjun! Today we will practise saying the names of the people in "
         "your family. Listen carefully and say each name after me.")
SEAT_SEND = 'I asked the StatusVerifier to check the order for you.'
_PENDING = {'role': 'user', 'name': 'StatusVerifier',
            'content': '{"status": "pending", "action_id": 1, "message": "waiting"}'}


def _call(name, call_id):
    return [{'id': call_id, 'type': 'function',
             'function': {'name': name, 'arguments': '{}'}}]


def _words(text, **kw):
    return {'role': 'user', 'name': 'Assistant', 'content': text, **kw}


def _lookup_fail(call_id='g1', note=FAIL_NOTE):
    return [_words(note, tool_calls=_call('get_order_status', call_id)),
            {'role': 'tool', 'name': 'Helper', 'tool_call_id': call_id,
             'content': 'Error: order service unavailable'}]


def _note_on_save():
    return [_words(NOTE, tool_calls=_call('save_data_in_memory', 's2')),
            {'role': 'tool', 'name': 'Helper', 'tool_call_id': 's2',
             'content': 'Saved at name_response'}]


def _earlier_turn():
    return [{'role': 'user', 'name': 'ChatInstructor', 'content': EARLIER_SEED},
            _words(EARLIER_REPLY),
            {'role': 'user', 'name': 'StatusVerifier',
             'content': '{"status": "completed", "action_id": 1}'}]


class TestTheFinaliserRepliesWithTheNewestSend:

    @pytest.fixture(autouse=True)
    def _desktop(self, rr, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        pytest.importorskip('autogen', reason='autogen not installed')
        monkeypatch.setenv('NUNBA_BUNDLED', '1')
        monkeypatch.setitem(sys.modules, 'hart_intelligence',
                            SimpleNamespace(publish_async=MagicMock()))
        monkeypatch.setattr(rr, '_reuse_turn_start', rr.TTLCache(
            ttl_seconds=7200, max_size=500, name='test_reply_answer_turn_start'))

    def _turn(self, rr, monkeypatch, rounds, actions=1, state='gave_up'):
        """``rounds[i]``: what the group writes after the i-th post (0 = the
        seed's round, 1 = the synthesis steer's); every action is in
        ``state`` (GAVE_UP unless a test says otherwise).
        Returns (the reply, every post after the seed)."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from flask import Flask
        user_prompt = f'{_F_USER}_{_F_PROMPT}'
        acts = [{'action_id': i + 1,
                 'action': "Answer the person's question in your own words.",
                 'can_perform_without_user_input': 'no', 'recipe': []}
                for i in range(actions)]
        monkeypatch.setattr(rr, 'recipes', {user_prompt: {'actions': acts}})
        monkeypatch.setattr(rr, 'user_tasks', {user_prompt: rr.Action(acts)})
        monkeypatch.setattr(rr, 'user_ledgers', {})
        monkeypatch.setattr(rr, 'request_id_list', {user_prompt: _F_REQ})
        monkeypatch.setattr(rr, 'request_id_list_sent_intermediate', {})
        monkeypatch.setattr(rr, 'get_action_state',
                            lambda up, aid: getattr(rr.ActionState, state.upper()))
        group_chat = SimpleNamespace(messages=_earlier_turn(), agents=[])
        posted = []

        def initiate_chat(recipient, message=None, **_kw):
            group_chat.messages.append(
                {'role': 'user', 'name': 'ChatInstructor', 'content': message})
            i = len(posted)
            posted.append(message)
            for m in (rounds[i] if i < len(rounds) else []):
                group_chat.messages.append(dict(m))

        ci = SimpleNamespace(initiate_chat=initiate_chat)
        with patch.object(rr, 'pooled_post'), \
                patch('core.http_pool.pooled_post_once',
                      return_value=SimpleNamespace(status_code=200, text='')), \
                patch.object(rr, 'scheduler') as sched, \
                Flask('reply-answer').app_context():
            sched.get_job.return_value = None
            reply = rr.get_agent_response(
                SimpleNamespace(name='Assistant'), ci,
                SimpleNamespace(name='Helper'), ci,
                SimpleNamespace(_oai_messages={}), group_chat, 'my question',
                'user', _F_USER, _F_PROMPT, _F_REQ)
        return reply, posted[1:]

    def test_the_story_whose_last_line_was_sent_reaches_the_person(
            self, rr, monkeypatch):
        """The live Story Weaver turn (98ec08e1) through the real finaliser:
        the message wrote the story and sent only its last line, the step
        finished.  What the person receives is the story."""
        story = _words(STORY_WORDS, tool_calls=[{
            'id': 'c1', 'type': 'function', 'function': {
                'name': 'send_message_to_user',
                'arguments': json.dumps({'text': STORY_SEND,
                                         'expects_reply': False})}}])
        rnd = [story, _receipt('c1', _F_REQ),
               {'role': 'user', 'name': 'StatusVerifier', 'content': json.dumps(
                   {'status': 'completed', 'action_id': 1,
                    'message': 'story sent'})}]
        reply, steers = self._turn(rr, monkeypatch, [rnd], state='completed')
        assert reply == STORY_WORDS, (reply, steers)

    def test_a_story_whose_step_gave_up_still_reaches_the_person(
            self, rr, monkeypatch):
        """rv_96a5 F4 (its probe E5): the message wrote the story and sent
        only its last line, the step gave up and the steered round wrote
        nothing.  The finaliser's own send fallback replies with the story,
        by the rule the synthesis gate uses; before, the last line only."""
        story = _words(STORY_WORDS, tool_calls=[{
            'id': 'c1', 'type': 'function', 'function': {
                'name': 'send_message_to_user',
                'arguments': json.dumps({'text': STORY_SEND,
                                         'expects_reply': False})}}])
        reply, steers = self._turn(rr, monkeypatch,
                                   [[story, _receipt('c1', _F_REQ), _PENDING]])
        assert steers, 'the incomplete steer ran'
        assert reply == STORY_WORDS, (reply, steers)

    def test_refused_words_of_a_gave_up_step_keep_the_send(self, rr, monkeypatch):
        """The same, with words the answer rules refuse (a seat's name): the
        send stays the reply, as before."""
        story = _words(STORY_WORDS + "\n\nStatusVerifier, the story has been sent.",
                       tool_calls=[{
                           'id': 'c1', 'type': 'function', 'function': {
                               'name': 'send_message_to_user',
                               'arguments': json.dumps({'text': STORY_SEND,
                                                        'expects_reply': False})}}])
        reply, steers = self._turn(rr, monkeypatch,
                                   [[story, _receipt('c1', _F_REQ), _PENDING]])
        assert reply == STORY_SEND, (reply, steers)

    def test_a_turn_that_gave_up_replies_with_its_failure_note(self, rr, monkeypatch):
        """fa (MF1): a longer progress note, then "Sorry, the order lookup
        failed.", each followed by a note on a lookup call that failed; the
        steered round writes nothing.  The newest failure note, as on
        fff190b25's parent; never the stale "I am checking with the store
        now" (98395453b)."""
        rnd = [_send('p1', LONG_PROGRESS), _receipt('p1'), *_lookup_fail(),
               _send('p2', SORRY), _receipt('p2'), *_lookup_fail('g2'),
               _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd], actions=2)
        assert steers, 'the incomplete steer ran'
        assert reply == FAIL_NOTE, (reply, steers)

    def test_a_progress_send_then_a_failed_call_tells_the_failure(
            self, rr, monkeypatch):
        """rv_66reply's F1 on fff190b25 (p13): "One moment." went out, the
        note on the lookup call says it failed, the action gave up.  The
        failure note, as on fff190b25's parent.  RED on HEAD: "One
        moment." again."""
        rnd = [_send('p1', PROGRESS), _receipt('p1'), *_lookup_fail(),
               _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd], actions=2)
        assert steers, 'the incomplete steer ran'
        assert reply == FAIL_NOTE, (reply, steers)

    def test_a_lookup_that_recovered_replies_with_the_answer_it_sent(
            self, rr, monkeypatch):
        """rv_gate3 on 9544e1f20: the lookup failed (its note says so), a
        retry worked and the answer went out; the action still gave up.
        The reply is the send, as on 9544e1f20's parent, not the stale
        failure note.  The note stays the reply only while no send reached
        the person after the failed result (p13 and fa above)."""
        rnd = [*_lookup_fail(),
               {'role': 'assistant', 'name': 'Assistant', 'content': '',
                'tool_calls': _call('get_order_status', 'g2')},
               {'role': 'tool', 'name': 'Helper', 'tool_call_id': 'g2',
                'content': '{"order": 4471, "status": "shipped", "eta": "tomorrow"}'},
               _send('s1', RECOVERED), _receipt('s1'), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == RECOVERED, (reply, steers)

    def test_an_empty_failure_result_does_not_borrow_its_messages_words(
            self, rr, monkeypatch):
        """A result that carries an empty content is read as empty, never as
        the aggregate message's words (lifecycle_hooks._tool_results, the
        canonical read): the call did not fail, so the note on it is the
        model's note to its tool, and the send that reached the person is
        the reply."""
        rnd = [_send('p1', PROGRESS), _receipt('p1'),
               _words(FAIL_NOTE, tool_calls=_call('get_order_status', 'g1')),
               {'role': 'tool', 'name': 'Helper', 'tool_call_id': 'g1',
                'content': 'Error: order service unavailable',
                'tool_responses': [{'tool_call_id': 'g1', 'role': 'tool',
                                    'content': ''}]},
               _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd], actions=2)
        assert reply == PROGRESS, (reply, steers)

    # rv_8711 on 8711f77d7: a later send is not by itself proof of recovery.

    def _retry_failed(self, call_id='g2'):
        return [{'role': 'assistant', 'name': 'Assistant', 'content': '',
                 'tool_calls': _call('get_order_status', call_id)},
                {'role': 'tool', 'name': 'Helper', 'tool_call_id': call_id,
                 'content': 'Error: order service unavailable'}]

    def test_a_trying_again_send_before_a_retry_that_failed_too(
            self, rr, monkeypatch):
        """(a) The lookup failed, "trying again" went out, the retry (a new
        call id) failed too, and the action gave up: the failure note, as
        on 9544e1f20's parent, not the progress line."""
        rnd = [*_lookup_fail(), _send('p2', RETRYING), _receipt('p2'),
               *self._retry_failed(), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == FAIL_NOTE, (reply, steers)

    def test_a_progress_send_then_trying_again_then_a_failed_retry(
            self, rr, monkeypatch):
        """(b) The same, with a progress send before the failure too."""
        rnd = [_send('p1', PROGRESS), _receipt('p1'), *_lookup_fail(),
               _send('p2', RETRYING), _receipt('p2'), *self._retry_failed(),
               _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == FAIL_NOTE, (reply, steers)

    def test_an_empty_send_after_the_failure_is_no_recovery(self, rr, monkeypatch):
        """(c) A progress send before the failure, then an EMPTY send that
        was delivered: nothing new reached the person."""
        rnd = [_send('p1', PROGRESS), _receipt('p1'), *_lookup_fail(),
               _send('s1', ''), _receipt('s1'), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == FAIL_NOTE, (reply, steers)

    def test_a_send_asked_for_with_the_failed_lookup_is_no_recovery(
            self, rr, monkeypatch):
        """(d) The note's own message asks for the lookup and a progress
        send together; the results come back as two tool messages, the
        failed lookup first.  The send was asked for before the failure."""
        note = _words(FAIL_NOTE, tool_calls=_call('get_order_status', 'g1') + [
            {'id': 'p1', 'type': 'function', 'function': {
                'name': 'send_message_to_user',
                'arguments': json.dumps({'text': PROGRESS, 'expects_reply': False})}}])
        rnd = [note, {'role': 'tool', 'name': 'Helper', 'tool_call_id': 'g1',
                      'content': 'Error: order service unavailable'},
               _receipt('p1'), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == FAIL_NOTE, (reply, steers)

    @pytest.mark.parametrize('result', [
        'Message directed to @Helper agent, not sending to user',
        'Failed to send message to user: connection refused',
    ])
    def test_a_send_that_reached_nobody_is_no_recovery(self, rr, monkeypatch, result):
        """F2: a progress send went out before the failure; after it, the
        send went to an agent, or failed, and reached nobody.  Counting it
        as recovery dropped the note and replied with the stale progress
        line."""
        rnd = [_send('p1', PROGRESS), _receipt('p1'), *_lookup_fail(),
               _send('s1', RECOVERED),
               {'role': 'tool', 'name': 'Assistant', 'tool_call_id': 's1',
                'content': result},
               _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == FAIL_NOTE, (reply, steers)

    def test_a_recovery_whose_results_come_back_together(self, rr, monkeypatch):
        """The retry and the answer's send asked for together after the
        failure, their results in one aggregate message: recovered."""
        both = {'role': 'assistant', 'name': 'Assistant', 'content': '',
                'tool_calls': _call('get_order_status', 'g2') + [
                    {'id': 's1', 'type': 'function', 'function': {
                        'name': 'send_message_to_user',
                        'arguments': json.dumps({'text': RECOVERED,
                                                 'expects_reply': False})}}]}
        body = '{"order": 4471, "status": "shipped", "eta": "tomorrow"}'
        results = {'role': 'tool', 'name': 'Helper', 'content': body,
                   'tool_responses': [
                       {'tool_call_id': 'g2', 'role': 'tool', 'content': body},
                       {'tool_call_id': 's1', 'role': 'tool',
                        'content': 'Message sent successfully to user with '
                                   'request_id: ' + TURN}]}
        rnd = [*_lookup_fail(), both, results, _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == RECOVERED, (reply, steers)

    # rv_eb0b on eb0b7d864: only the note's OWN call failing keeps it.

    def _save(self, call_id, result):
        return [{'role': 'assistant', 'name': 'Assistant', 'content': '',
                 'tool_calls': _call('save_data_in_memory', call_id)},
                {'role': 'tool', 'name': 'Helper', 'tool_call_id': call_id,
                 'content': result}]

    @pytest.mark.parametrize('note', [
        NOTE,
        "The save did not go through, let me try saving the child's response again:",
    ])
    def test_a_failed_save_the_notes_own_retry_mended_keeps_the_note_out(
            self, rr, monkeypatch, note):
        """x1, x2: "Arun!" reached the child, a save failed, and the note
        rode a retry of the save that worked.  The note is the model's words
        to its tool (the 11-18 live defect), not the reply."""
        rnd = [_send('n1', 'Arun!'), _receipt('n1'),
               *self._save('s0', 'Error: memory store unavailable'),
               _words(note, tool_calls=_call('save_data_in_memory', 's2')),
               {'role': 'tool', 'name': 'Helper', 'tool_call_id': 's2',
                'content': 'Saved at name_response'},
               _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == 'Arun!', (reply, steers)

    def test_a_later_failed_save_does_not_bring_the_note_back(
            self, rr, monkeypatch):
        """x4: "Arun!" reached the child, the note rode a save that worked,
        then a later save of something else failed."""
        rnd = [_send('n1', 'Arun!'), _receipt('n1'), *_note_on_save(),
               *self._save('s3', 'Error: memory store unavailable'), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == 'Arun!', (reply, steers)

    # rv_809f on 809f9e066: a failure by name stops counting once the failed
    # tool has worked again and a send reached the person after that.

    def _lookup_worked(self, call_id='g2'):
        return [{'role': 'assistant', 'name': 'Assistant', 'content': '',
                 'tool_calls': _call('get_order_status', call_id)},
                {'role': 'tool', 'name': 'Helper', 'tool_call_id': call_id,
                 'content': '{"order": 4471, "status": "shipped", "eta": "tomorrow"}'}]

    def test_a_failed_save_after_the_next_prompt_went_out_keeps_the_note_out(
            self, rr, monkeypatch):
        """y6: "Arun!" reached the child, the note's own save failed, the
        retry worked and the next prompt went out; then a later save of
        something else failed and the step gave up.  The reply is the next
        prompt, as on eb0b7d864's parent, not the note (the model's words to
        its tool, the 11-18 live defect)."""
        rnd = [_send('n1', 'Arun!'), _receipt('n1'),
               _words(NOTE, tool_calls=_call('save_data_in_memory', 's1')),
               {'role': 'tool', 'name': 'Helper', 'tool_call_id': 's1',
                'content': 'Error: memory store unavailable'},
               *self._save('s2', 'Saved at name_response'),
               _send('n2', NEXT_PROMPT), _receipt('n2'),
               *self._save('s3', 'Error: memory store unavailable'), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == NEXT_PROMPT, (reply, steers)

    def test_a_failed_lookup_after_the_answer_went_out_keeps_the_answer(
            self, rr, monkeypatch):
        """y3c: the note's lookup failed, the retry worked and the answer
        went out; then another lookup failed.  The reply is the answer the
        person was sent, not "The order lookup returned an error ..."."""
        rnd = [*_lookup_fail(), *self._lookup_worked(),
               _send('s1', RECOVERED), _receipt('s1'),
               *self._retry_failed('g3'), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == RECOVERED, (reply, steers)

    def test_a_retry_that_worked_with_nothing_sent_after_it_settles_nothing(
            self, rr, monkeypatch):
        """The lookup failed, "trying again" went out, the retry worked but
        nothing was sent, and the next lookup failed: the failure note, as
        on 809f9e066, not the "trying again" line."""
        rnd = [*_lookup_fail(), _send('p2', RETRYING), _receipt('p2'),
               *self._lookup_worked(), *self._retry_failed('g3'), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == FAIL_NOTE, (reply, steers)

    def test_a_retry_that_worked_does_not_outlive_the_next_failure(
            self, rr, monkeypatch):
        """The lookup failed, a retry worked, the next one failed, "trying
        again" went out and that retry failed too: the failure note.  The
        retry that worked came before the newest counted failure."""
        rnd = [*_lookup_fail(), *self._lookup_worked(),
               *self._retry_failed('g3'), _send('p2', RETRYING), _receipt('p2'),
               *self._retry_failed('g4'), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == FAIL_NOTE, (reply, steers)

    def test_another_tool_working_does_not_settle_the_failed_one(
            self, rr, monkeypatch):
        """The lookup failed, a save worked, "trying again" went out and the
        lookup's retry failed: the failure note.  Only the tool that failed
        working again settles the turn."""
        rnd = [*_lookup_fail(), *self._save('s1', 'Saved at name_response'),
               _send('p2', RETRYING), _receipt('p2'),
               *self._retry_failed(), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == FAIL_NOTE, (reply, steers)

    def _unread(self, name, call_id, result):
        """A call and its result whose call id tool_call_names cannot read:
        '' or, with None, no id at all."""
        ids = {} if call_id is None else {'id': call_id}
        answer = {} if call_id is None else {'tool_call_id': call_id}
        return ([{**ids, 'type': 'function',
                  'function': {'name': name, 'arguments': '{}'}}],
                {'role': 'tool', 'name': 'Helper', 'content': result, **answer})

    def test_a_failure_under_an_unreadable_call_id_is_not_the_notes_own(
            self, rr, monkeypatch):
        """y4b: "Arun!" reached the child, the note's save (call id '')
        worked, then an unrelated lookup (call id '' too) failed.  The reply
        is "Arun!", not the note."""
        save, saved = self._unread('save_data_in_memory', '',
                                   'Saved at name_response')
        lookup, failed = self._unread('get_order_status', '',
                                      'Error: order service unavailable')
        rnd = [_send('n1', 'Arun!'), _receipt('n1'),
               _words(NOTE, tool_calls=save), saved,
               {'role': 'assistant', 'name': 'Assistant', 'content': '',
                'tool_calls': lookup}, failed, _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == 'Arun!', (reply, steers)

    @pytest.mark.parametrize('call_id', ['', None])
    def test_the_notes_own_failure_under_an_unreadable_call_id_is_still_told(
            self, rr, monkeypatch, call_id):
        """y4c, y4a: "One moment." went out, then the note's own lookup (call
        id '', or none at all) failed and its result directly follows the
        note.  The failure note, as p13 with a call id; never "One moment."
        again."""
        lookup, failed = self._unread('get_order_status', call_id,
                                      'Error: order service unavailable')
        rnd = [_send('p1', PROGRESS), _receipt('p1'),
               _words(FAIL_NOTE, tool_calls=lookup), failed, _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == FAIL_NOTE, (reply, steers)

    # rv_b193 on b1932cc60: the settling send is the one ASKED FOR after the
    # tool worked, and a result with no call id is the note's own only while
    # one of the note's calls has no result read by its id.

    _LOOKUP_OK = '{"order": 4471, "status": "shipped", "eta": "tomorrow"}'
    _DELIVERED = 'Message sent successfully to user with request_id: ' + TURN

    def _retry_with_a_send(self, call_id, send_id, text, send_first=False):
        """One message asking a lookup and a send together, and their
        results in one aggregate message, in either order."""
        both = {'role': 'assistant', 'name': 'Assistant', 'content': '',
                'tool_calls': _call('get_order_status', call_id) + [
                    {'id': send_id, 'type': 'function', 'function': {
                        'name': 'send_message_to_user',
                        'arguments': json.dumps({'text': text,
                                                 'expects_reply': False})}}]}
        answers = [{'tool_call_id': call_id, 'role': 'tool',
                    'content': self._LOOKUP_OK},
                   {'tool_call_id': send_id, 'role': 'tool',
                    'content': self._DELIVERED}]
        return [both, {'role': 'tool', 'name': 'Helper',
                       'content': self._LOOKUP_OK,
                       'tool_responses': answers[::-1] if send_first else answers}]

    @pytest.mark.parametrize('send_first', [False, True])
    def test_a_send_asked_for_with_the_retry_settles_nothing(
            self, rr, monkeypatch, send_first):
        """v3a, v3b: the lookup failed, "trying again" was asked for in one
        message with the retry, the retry worked, and the next lookup
        failed.  The failure note, as on 809f9e066, whichever result comes
        back first: the send was asked for before the retry worked."""
        rnd = [*_lookup_fail(),
               *self._retry_with_a_send('g2', 'p2', RETRYING, send_first),
               *self._retry_failed('g3'), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == FAIL_NOTE, (reply, steers)

    def test_an_answer_asked_for_after_the_first_retry_worked_settles_it(
            self, rr, monkeypatch):
        """The lookup failed, a retry worked, then the answer was asked for
        in one message with one more lookup, which worked too; a later
        lookup failed.  The reply is the answer: it was asked for after the
        tool first worked again."""
        rnd = [*_lookup_fail(), *self._lookup_worked(),
               *self._retry_with_a_send('g3', 's1', RECOVERED),
               *self._retry_failed('g4'), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == RECOVERED, (reply, steers)

    @pytest.mark.parametrize('together', [False, True])
    def test_a_failed_result_with_no_call_id_after_the_notes_answered_save(
            self, rr, monkeypatch, together):
        """v2, v2b: "Arun!" reached the child, the note's save (call id s2)
        worked, and a failed result with no call id came right after it, as
        its own message or in one aggregate.  The note's only call has its
        result, so the failure is not the note's.  The reply is "Arun!"."""
        saved, failed = 'Saved at name_response', 'Error: order service unavailable'
        if together:
            results = [{'role': 'tool', 'name': 'Helper', 'content': saved,
                        'tool_responses': [
                            {'tool_call_id': 's2', 'role': 'tool', 'content': saved},
                            {'role': 'tool', 'content': failed}]}]
        else:
            results = [{'role': 'tool', 'name': 'Helper', 'tool_call_id': 's2',
                        'content': saved},
                       {'role': 'tool', 'name': 'Helper', 'content': failed}]
        rnd = [_send('n1', 'Arun!'), _receipt('n1'),
               _words(NOTE, tool_calls=_call('save_data_in_memory', 's2')),
               *results, _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == 'Arun!', (reply, steers)

    def test_the_notes_failed_result_that_lost_its_call_id_is_still_told(
            self, rr, monkeypatch):
        """w9: "One moment." went out, the note's lookup has a call id (g1)
        but its failed result came back with none.  No result was read by
        g1, so the failure is the note's: the failure note."""
        rnd = [_send('p1', PROGRESS), _receipt('p1'),
               _words(FAIL_NOTE, tool_calls=_call('get_order_status', 'g1')),
               {'role': 'tool', 'name': 'Helper',
                'content': 'Error: order service unavailable'}, _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == FAIL_NOTE, (reply, steers)

    def test_a_sorry_send_after_the_notes_failure_is_the_reply(
            self, rr, monkeypatch):
        """y5a: the note's own lookup failed and was never retried, then
        "Sorry, the order lookup failed." reached the person.  The reply is
        that send: a send asked for after the failure recovers the turn
        with no retry at all."""
        rnd = [*_lookup_fail(), _send('p2', SORRY), _receipt('p2'), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == SORRY, (reply, steers)

    def test_the_childs_name_call_after_an_intro(self, rr, monkeypatch):
        """fb, the speech agent: an intro, then "Arun!", then a note on the
        save call.  RED on 98395453b: the intro."""
        rnd = [_send('i1', INTRO), _receipt('i1'), _send('n1', 'Arun!'),
               _receipt('n1'), *_note_on_save(), _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply == 'Arun!', (reply, steers)

    def test_a_refused_send_still_keeps_the_save_calls_note_out(
            self, rr, monkeypatch):
        """fc (rv_9839 S1): the only send is text the answer rules refuse; it
        reached the person, so the note riding the save call is not the
        reply (fff190b25's fix).  RED on 98395453b: the note."""
        rnd = [_send('q1', SEAT_SEND), _receipt('q1'), *_note_on_save(),
               _PENDING]
        reply, steers = self._turn(rr, monkeypatch, [rnd])
        assert reply != NOTE, (reply, steers)
        assert reply == SEAT_SEND, (reply, steers)

    def test_a_re_sent_progress_note_does_not_replace_the_report(
            self, rr, monkeypatch):
        """fg (MF1): the progress note went out, the action gave up, and the
        steered round sent it again and wrote the honest report.  RED on
        98395453b: the progress note."""
        main = [_send('p1', PROGRESS), _receipt('p1'), *_lookup_fail(),
                _PENDING]
        steer = [_send('p9', PROGRESS), _receipt('p9'), _words(HONEST)]
        reply, steers = self._turn(rr, monkeypatch, [main, steer], actions=2)
        assert reply == HONEST, (reply, steers)

    @pytest.mark.xfail(strict=True, reason=OPTION_B)
    def test_the_live_research_round_end_to_end(self, rr, monkeypatch):
        """ff (rv_9839 S2): the action gave up, the steered round sent the
        answer then the narration.  The narration, end to end, as on
        b06b29405."""
        main = [*_lookup_fail('g1', 'Let me crawl the page:'), _PENDING]
        steer = [_send('a1', ANSWER), _receipt('a1'),
                 _send('a2', NARRATION), _receipt('a2'), _verdict()]
        reply, steers = self._turn(rr, monkeypatch, [main, steer], actions=3)
        assert steers, 'the incomplete steer ran'
        assert reply == ANSWER, (reply, steers)


def test_the_completion_gate_is_asked_only_of_a_candidate_as_long_as_the_best(
        monkeypatch):
    """rv_9839 S6: since 98395453b _derive_written_answer asked its
    completion gate of every written answer (738 -> 1,117 calls on 300
    random logs, the same picks).  Before it, and again now, a candidate
    shorter than the best accepted one is not asked.  RED on HEAD: the gate
    was asked 4 times here."""
    from hartos import lifecycle_hooks as lh

    def run(sizes, accepted):
        msgs = [{'role': 'user', 'name': 'Assistant',
                 'content': 'w%d ' % i + 'x' * size}
                for i, size in enumerate(sizes)]
        asked = []

        def gate(user_prompt, action_id, json_obj):
            asked.append(json_obj['evidence']['message_index'])
            return json_obj['evidence']['message_index'] in accepted
        monkeypatch.setattr(lh, '_verifier_completion_has_conversation_evidence', gate)
        best = lh._derive_written_answer('u_1', 1, _Chat(msgs))
        return (best or {}).get('message_index'), asked

    # 40, 10, 40, 5, all accepted: the newer 40, and the two 10s and 5 unasked
    assert run([40, 10, 40, 5], {0, 1, 2, 3}) == (2, [0, 2])
    # the longest refused: the next accepted one, asked in order
    assert run([40, 10], {1}) == (1, [0, 1])


def test_longest_answer_takes_the_longest_and_a_tie_goes_to_the_newer():
    from hartos.lifecycle_hooks import longest_answer
    assert longest_answer([]) is None
    assert longest_answer(['short', 'a longer one', 'mid']) == 'a longer one'
    first, second = {'content': 'same'}, {'content': 'same'}
    assert longest_answer([first, second],
                          text_of=lambda m: m['content']) is second
