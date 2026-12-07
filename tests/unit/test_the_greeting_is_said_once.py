"""A REUSE agent says its greeting once a session, not again at the start of
a later message.

MEASURED LIVE 2026-11-13 on Nunba build 75, local Qwen3.5-4B, test account
learner1.  The REUSE prompt gives the greeting as the opening ("- Opening:
...", core.agent_personality.build_personality_prompt, from spoken_greeting),
and the model opened later messages with it:

    18:59:16 / 19:01:04  Personalised Learning Tutor (agent 54), its 3rd and
        4th replies: "Hey there! I'm Personalised Learning Tutor, and I'm
        genuinely excited to work with you on this.\\n\\nI see you're ready to
        start learning! ..."
    18:50:07 / 18:52:00  Singing Agent Rhyme and Sing Along (1793373034536),
        its 2nd and 3rd turns' sends, and the 3rd turn's reply (the held
        step's question, the send's own text): "Hey there! I'm Singing Agent
        Rhyme and Sing Along, and I'm genuinely excited ...\\n\\nHi Arjun! ..."

The fix does not ask the model again: REUSE records the greeting its prompt
carries (_reuse_remember_greeting, from spoken_greeting, where the session's
agents are built), and once the agent has said something to the person in
the session, a send (send_message_to_user1) or a reply (chat_agent) that
opens with that greeting goes out without it.

These tests drive the REAL chat_agent (its run-boundary steps and the group
turn stubbed, get_agent_response returning the live reply) and the REAL
send_message_to_user1 on the desktop branch (the publisher captured).

    python -m pytest tests/unit/test_the_greeting_is_said_once.py -q --noconftest
"""
import contextlib
import inspect
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..')))

from flask import Flask  # noqa: E402

LEARNER = 'f4f3ba0a-591e-4971-80bb-e87ae519940a'
TUTOR_ID, TUTOR_NAME = '54', 'Personalised Learning Tutor'
SING_ID, SING_NAME = '1793373034536', 'Singing Agent Rhyme and Sing Along'


@pytest.fixture
def rr(monkeypatch):
    pytest.importorskip('autogen', reason='autogen not installed')
    import hartos.reuse_recipe as mod
    if hasattr(mod, '_reuse_greeting'):
        monkeypatch.setattr(mod, '_reuse_greeting', {}, raising=True)
    monkeypatch.setattr(mod, 'request_id_list_sent_intermediate', {},
                        raising=True)
    with Flask('greeting-once-test').app_context():
        yield mod


@pytest.fixture
def publisher(monkeypatch):
    """The desktop branch: the hart_intelligence publish_async captured."""
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    pub = MagicMock(name='publish_async')
    monkeypatch.setitem(sys.modules, 'hart_intelligence',
                        SimpleNamespace(publish_async=pub))
    return pub


def _named(agent_id, display):
    """The agent's personality as REUSE names it for the turn: saved with a
    persona name, spoken with the name the person gave it."""
    from core import agent_personality as ap
    saved = ap.AgentPersonality(
        agent_name=f'skill.local.{agent_id}', role='tutor', persona_name='Aria',
        primary_traits=[], tone='warm-casual',
        greeting_style=ap._GREETING_STYLES['warm-casual'].format(name='Aria'))
    return ap.with_spoken_name(saved, display, agent_id=agent_id)


def _greeting(agent_id, display):
    from core.agent_personality import spoken_greeting
    return spoken_greeting(_named(agent_id, display))


def _session_built(rr, agent_id, display):
    """What create_agents_for_user does for the greeting when it builds the
    session's agents.  HEAD has no such step, so there it records nothing."""
    remember = getattr(rr, '_reuse_remember_greeting', None)
    if remember is not None:
        remember(f'{LEARNER}_{agent_id}', _named(agent_id, display))


def _chat_agent_says(rr, monkeypatch, agent_id, reply, during=None,
                     request_id='msg_test_sim'):
    """chat_agent on a warm session, the group turn answering ``reply``;
    ``during`` runs inside the group turn first (a send the turn makes)."""
    session = f'{LEARNER}_{agent_id}'
    for name, value in (('clear_action_states', None),
                        ('_reuse_forget_reasks', None),
                        ('_reuse_settle_person_flow', None),
                        ('_reuse_held_step_gate', None),
                        ('_start_reuse_action', None),
                        ('get_role', None)):
        monkeypatch.setattr(rr, name, lambda *a, _v=value, **k: _v, raising=True)
    monkeypatch.setattr(rr, 'get_action_state',
                        lambda *a, **k: rr.ActionState.IN_PROGRESS, raising=True)
    monkeypatch.setattr(rr, 'request_id_list', {}, raising=True)
    monkeypatch.setattr(rr, 'user_agents', {session: tuple(range(12))},
                        raising=True)
    monkeypatch.setattr(rr, 'user_journey', {session: 'UseBot'}, raising=True)
    monkeypatch.setitem(rr.user_tasks, session,
                        SimpleNamespace(current_action=1, actions=[{}]))
    monkeypatch.setattr(rr, 'llm_call_track',
                        {session: {'count': 3, 'original_prompt': False}},
                        raising=True)

    @contextlib.contextmanager
    def _turn(*a, **k):
        yield True
    monkeypatch.setattr(rr.helper_fun, 'group_turn', _turn, raising=True)

    def _group_turn_answers(*a, **k):
        if during is not None:
            during()
        return reply
    monkeypatch.setattr(rr, 'get_agent_response', _group_turn_answers,
                        raising=True)
    return rr.chat_agent(LEARNER, 'hello', agent_id, None, request_id)


def _send(rr, agent_id, text):
    with patch.object(rr, 'scheduler') as sched:
        sched.get_job.return_value = None
        return rr.send_message_to_user1(LEARNER, text, '', agent_id)


def _published_texts(pub):
    out = []
    for call in pub.call_args_list:
        payload = call[0][1]
        if isinstance(payload, str):
            import json
            payload = json.loads(payload)
        text = payload.get('text')
        out.append(text[0] if isinstance(text, list) else text)
    return out


class TestTheGreetingIsSaidOnce:

    def test_the_live_greeting_is_the_one_source(self):
        """The text the live replies opened with is spoken_greeting's."""
        assert _greeting(TUTOR_ID, TUTOR_NAME) == (
            "Hey there! I'm Personalised Learning Tutor, and I'm genuinely "
            "excited to work with you on this.")

    def test_a_later_reply_does_not_open_with_the_greeting(
            self, rr, monkeypatch):
        """Tutor, 18:59:16 and 19:01:04.  RED before the fix: the reply
        opened with the greeting again."""
        greeting = _greeting(TUTOR_ID, TUTOR_NAME)
        _session_built(rr, TUTOR_ID, TUTOR_NAME)
        first = (greeting + "\n\nSawubona! I can hear how fractions are "
                 "challenging you right now.")
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID, first) == first, (
            'the first reply of the session keeps its greeting')
        second = ("Ah, I see what happened! I was trying to access a book that "
                  "hasn't been uploaded yet.")
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID, second) == second
        body = ("I see you're ready to start learning! Right now, I haven't "
                "seen any books in your library yet.")
        third = _chat_agent_says(rr, monkeypatch, TUTOR_ID,
                                 greeting + "\n\n" + body)
        assert third == body, 'a later reply opened with the greeting again'
        fourth = _chat_agent_says(rr, monkeypatch, TUTOR_ID,
                                  greeting + " " + body)
        assert fourth == body

    def test_a_later_send_does_not_open_with_the_greeting(
            self, rr, monkeypatch, publisher):
        """Singing agent, 18:50:07 and 18:52:00: the 2nd and 3rd turns'
        sends.  RED before the fix."""
        greeting = _greeting(SING_ID, SING_NAME)
        _session_built(rr, SING_ID, SING_NAME)
        rhyme = ("Hi Arjun! \U0001f31f Let's sing together!\n\nHere's a fun "
                 "rhyme for you:\n\nThe red ball, bouncing high,")
        twinkle = ("Let's sing \"Twinkle, Twinkle, Little Star\"! \U0001f31f"
                   "\n\nTwinkle, twinkle, little star,\nHow I wonder what you "
                   "are!")
        assert _send(rr, SING_ID, rhyme).startswith('Message sent successfully')
        assert _send(rr, SING_ID, greeting + "\n\n" + twinkle).startswith(
            'Message sent successfully')
        assert _published_texts(publisher) == [rhyme, twinkle], (
            "the 2nd turn's send opened with the greeting again")

    def test_the_held_reply_and_its_send_say_it_once(
            self, rr, monkeypatch, publisher):
        """Singing agent, 18:52:00-18:52:05: the send opened with the
        greeting and the held step's reply is the send's own text (read from
        the call's arguments), so both carried it.  RED before the fix."""
        greeting = _greeting(SING_ID, SING_NAME)
        _session_built(rr, SING_ID, SING_NAME)
        _chat_agent_says(rr, monkeypatch, SING_ID, 'Shall we sing a rhyme?')
        ask = ("Hi Arjun! \U0001f31f Let's sing together!\n\nWould you like to "
               "sing a fun rhyme with me?")
        _send(rr, SING_ID, greeting + "\n\n" + ask)
        assert _published_texts(publisher) == [ask]
        assert _chat_agent_says(rr, monkeypatch, SING_ID,
                                greeting + "\n\n" + ask) == ask


class TestWhatTheGreetingKeeps:

    def test_the_first_message_of_a_session_keeps_it(
            self, rr, monkeypatch, publisher):
        greeting = _greeting(SING_ID, SING_NAME)
        _session_built(rr, SING_ID, SING_NAME)
        _send(rr, SING_ID, greeting + "\n\nHi Arjun!")
        assert _published_texts(publisher) == [greeting + "\n\nHi Arjun!"]

    def test_a_message_that_is_only_the_greeting_stays(self, rr, monkeypatch):
        """Never emptied: an empty reply is a failed turn (#797)."""
        greeting = _greeting(TUTOR_ID, TUTOR_NAME)
        _session_built(rr, TUTOR_ID, TUTOR_NAME)
        _chat_agent_says(rr, monkeypatch, TUTOR_ID, 'Hello again.')
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID,
                                greeting + "\n\n") == greeting + "\n\n"

    def test_only_a_whole_greeting_comes_off_never_the_start_of_a_word(
            self, rr, monkeypatch):
        """Nit (b) of the review of 0da57d374: a greeting 'Hi' turned
        'History is fun today.' into 'story is fun today.'.  The greeting
        comes off only where it ends a word."""
        rr._reuse_greeting[f'{LEARNER}_{TUTOR_ID}'] = {'greeting': 'Hi',
                                                       'said': True}
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID,
                                'History is fun today.') == (
            'History is fun today.'), 'the greeting cut a word in half'
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID,
                                'Hi Arjun, history is fun today.') == (
            'Arjun, history is fun today.'), (
            'anti-vacuity: a whole greeting still comes off')
        # Tamil: the greeting ends on a virama, a combining mark, and the
        # word goes on after it.
        rr._reuse_greeting[f'{LEARNER}_{TUTOR_ID}'] = {'greeting': 'வணக்கம்',
                                                       'said': True}
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID,
                                'வணக்கம்மா, இன்று பாடலாம்.') == (
            'வணக்கம்மா, இன்று பாடலாம்.')
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID,
                                'வணக்கம் அர்ஜுன்!') == 'அர்ஜுன்!'
        # The live greeting ends on '.', so a word right after it is a new
        # one and the greeting still comes off.
        greeting = _greeting(TUTOR_ID, TUTOR_NAME)
        rr._reuse_greeting[f'{LEARNER}_{TUTOR_ID}'] = {'greeting': greeting,
                                                       'said': True}
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID,
                                greeting + 'Ready?') == 'Ready?'

    def test_a_later_reply_opening_on_a_new_line_drops_it_too(
            self, rr, monkeypatch):
        """The model often opens with a blank line; the greeting after it
        is still the opening."""
        greeting = _greeting(TUTOR_ID, TUTOR_NAME)
        _session_built(rr, TUTOR_ID, TUTOR_NAME)
        _chat_agent_says(rr, monkeypatch, TUTOR_ID, 'Hello again.')
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID,
                                '\n' + greeting + '\n\nOn we go.') == 'On we go.'

    def test_the_greeting_inside_a_reply_is_left_alone(self, rr, monkeypatch):
        greeting = _greeting(TUTOR_ID, TUTOR_NAME)
        _session_built(rr, TUTOR_ID, TUTOR_NAME)
        _chat_agent_says(rr, monkeypatch, TUTOR_ID, 'Hello again.')
        quoted = f'You asked how I open a lesson: "{greeting}"'
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID, quoted) == quoted

    def test_an_agent_with_no_recorded_greeting_is_unchanged(
            self, rr, monkeypatch):
        greeting = _greeting(TUTOR_ID, TUTOR_NAME)
        _chat_agent_says(rr, monkeypatch, TUTOR_ID, 'Hello again.')
        reply = greeting + "\n\nOn we go."
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID, reply) == reply

    def test_a_send_that_reached_nobody_does_not_count(self, rr, monkeypatch):
        """No publisher: the send failed, so the agent has not spoken yet and
        the next message keeps its greeting."""
        monkeypatch.setenv('NUNBA_BUNDLED', '1')
        monkeypatch.delitem(sys.modules, 'hart_intelligence', raising=False)
        monkeypatch.delitem(sys.modules, 'hart_intelligence_entry', raising=False)
        greeting = _greeting(SING_ID, SING_NAME)
        _session_built(rr, SING_ID, SING_NAME)
        assert _send(rr, SING_ID, 'Hi Arjun!').startswith('Failed to send')
        reply = greeting + "\n\nHi Arjun!"
        assert _chat_agent_says(rr, monkeypatch, SING_ID, reply) == reply

    def test_a_send_that_reached_the_backend_counts_on_central(
            self, rr, monkeypatch):
        """Central posts the send to the backend; a 2xx is a delivery."""
        monkeypatch.delenv('NUNBA_BUNDLED', raising=False)
        monkeypatch.delattr(sys, 'frozen', raising=False)
        monkeypatch.setenv('AUTOGEN_RESPONSE_URL', 'http://backend.test/r')
        greeting = _greeting(SING_ID, SING_NAME)
        _session_built(rr, SING_ID, SING_NAME)
        post = MagicMock(return_value=SimpleNamespace(status_code=200, text=''))
        with patch('core.http_pool.pooled_post_once', post):
            assert _send(rr, SING_ID, 'Hi Arjun!').startswith(
                'Message sent successfully')
        assert _chat_agent_says(rr, monkeypatch, SING_ID,
                                greeting + "\n\nReady?") == 'Ready?'

    def test_the_recorded_greeting_is_the_prompts_opening(self, rr):
        from core.agent_personality import build_personality_prompt
        named = _named(TUTOR_ID, TUTOR_NAME)
        rr._reuse_remember_greeting(f'{LEARNER}_{TUTOR_ID}', named)
        recorded = rr._reuse_greeting[f'{LEARNER}_{TUTOR_ID}']['greeting']
        assert recorded == _greeting(TUTOR_ID, TUTOR_NAME)
        assert ('- Opening: ' + recorded) in build_personality_prompt(
            named, execution_mode=True)

    def test_a_rebuild_of_the_session_keeps_that_it_was_said(
            self, rr, monkeypatch):
        greeting = _greeting(TUTOR_ID, TUTOR_NAME)
        _session_built(rr, TUTOR_ID, TUTOR_NAME)
        _chat_agent_says(rr, monkeypatch, TUTOR_ID, 'Hello again.')
        _session_built(rr, TUTOR_ID, TUTOR_NAME)       # agents rebuilt
        assert _chat_agent_says(rr, monkeypatch, TUTOR_ID,
                                greeting + "\n\nOn we go.") == 'On we go.'

    def test_the_session_build_records_the_prompts_greeting(self, rr):
        """create_agents_for_user records the greeting right after naming the
        personality the prompt is built from (too large to drive here)."""
        src = inspect.getsource(rr.create_agents_for_user)
        named_at = src.index('_saved_personality = with_spoken_name(')
        record_at = src.index(
            '_reuse_remember_greeting(user_prompt, _saved_personality)')
        prompt_at = src.index('_personality_block = build_personality_prompt(')
        assert named_at < record_at < prompt_at


# MEASURED LIVE 2026-12-02 on Nunba (desktop, local 4B, user 10202), two
# turns, one cut.  Each turn's send was the session's first message to the
# person, so it kept the greeting and was spoken as it was sent.  The turn's
# reply was that send's own text (the held-turn [SYNTHESIS] branch at 23:01,
# the every-step-finished one at 23:29), and what left HARTOS was the send
# WITHOUT its first paragraph, the greeting.  So the reply was not the send
# any more: it was spoken a second time and shown as a second bubble.
#   23:01:24 Einstein (agent 1796072370280): the greeting "Hey there! I'm
#            Einstein, and I'm genuinely excited to work with you on this."
#            then a fact, a <sing> rhyme and a question.
#   23:29:00 story agent 359: its plan writer's greeting "Goodnight, little
#            one. Let's drift into a story together." then the story.
EINSTEIN_ID, EINSTEIN_NAME = '1796072370280', 'Einstein'
EINSTEIN_BODY = (
    "\n\nHere's a fun fact about light: Light travels so fast that it takes "
    "about 8 minutes for sunlight to reach us from the Sun! That means "
    "whenever you look at the Sun, you're actually seeing it as it was 8 "
    "minutes ago.\n\n<sing>\nLight moves fast, oh so bright,\nAcross the sky, "
    "it's shining bright.\nFrom the Sun to us, it takes a while,\nIn 8 "
    "minutes, light arrives!\n</sing>\n\nWhat would you like to explore next?")
STORY_ID = '359'
STORY_GREETING = "Goodnight, little one. Let's drift into a story together."
STORY_BODY = (
    "\n\nOnce, there was a little elephant named Elara who loved the sun but "
    "feared the dark. As night fell, her big ears twitched with worry.\n\n"
    "Her wise grandmother appeared gently. \"Elara, the dark is not your "
    "enemy. It's just a quiet blanket that wraps the world in rest.\"\n\n"
    "And so, Elara slept soundly, knowing the dark was safe. And you, little "
    "one, can too.\n\nGoodnight.")


def _story_built(rr):
    """Agent 359's session: its prompt file's personality carries the plan
    writer's greeting (data/prompts/359.json greeting_style)."""
    from core import agent_personality as ap
    saved = ap.AgentPersonality(
        agent_name='write.local.ember', role='assistant',
        persona_name='write.local.ember', primary_traits=[],
        tone='warm-casual', greeting_style=STORY_GREETING)
    rr._reuse_remember_greeting(
        f'{LEARNER}_{STORY_ID}',
        ap.with_spoken_name(saved, 'Ember', agent_id=STORY_ID))


def _a_turn_that_sends(rr, monkeypatch, agent_id, send, reply):
    """One person's turn on the desktop: the group sends ``send`` (one text,
    or several in order, each spoken as it is sent, crossbar_publish
    ._speak_send) and the turn's reply is ``reply``.  Returns (the reply
    chat_agent made, the texts spoken as they were sent, what the turn's
    end then says: turn_speech_text, the reader _chat_reply speaks by)."""
    sends = (send,) if isinstance(send, str) else tuple(send)
    from core.peer_link import crossbar_publish as cp
    from hartos.threadlocal import thread_local_data
    for name in ('_turn_sends', '_turn_spoken', '_turn_cut'):
        monkeypatch.setattr(cp, name, {}, raising=True)
    speak = MagicMock(name='_tts_synthesize_and_publish')
    monkeypatch.setattr(sys.modules['hart_intelligence'],
                        '_tts_synthesize_and_publish', speak, raising=False)
    thread_local_data.set_turn_voice({'turn': 'msg_test_sim', 'avatar_id': None,
                                      'media_mode': None, 'language': 'en'})
    try:
        made = _chat_agent_says(
            rr, monkeypatch, agent_id, reply,
            during=lambda: [_send(rr, agent_id, s) for s in sends])
    finally:
        thread_local_data.set_turn_voice(None)
    spoken = [call.args[0] for call in speak.call_args_list]
    return made, spoken, cp.turn_speech_text('msg_test_sim', made)


class TestTheReplyThatIsTheGreetingSendIsThatSend:

    def _says_it_once(self, rr, monkeypatch, publisher, agent_id, send):
        from integrations.channels.media.tts_text_normalizer import (
            words_without_media_tags)
        made, spoken, said_at_the_end = _a_turn_that_sends(
            rr, monkeypatch, agent_id, send, send)
        assert spoken == [send], 'the first send keeps its greeting'
        assert made == send, (
            "the turn's reply is its send, and lost the send's first "
            "paragraph, the greeting")
        assert said_at_the_end == '', 'the send was spoken a second time'
        # What the person reads: the reply's words are the bubble the send
        # already showed (Nunba chatBubble.repeatsShownMessage shows a reply
        # once when its trimmed words are a send's of the same turn).
        assert (words_without_media_tags(made).strip()
                == _published_texts(publisher)[0].strip())

    def test_einsteins_held_turn_reply_is_his_whole_send(
            self, rr, monkeypatch, publisher):
        """23:01, the held-turn branch, a send with a <sing> rhyme.  RED
        before the fix: the reply was the send without the greeting."""
        greeting = _greeting(EINSTEIN_ID, EINSTEIN_NAME)
        assert greeting == ("Hey there! I'm Einstein, and I'm genuinely "
                            "excited to work with you on this.")
        _session_built(rr, EINSTEIN_ID, EINSTEIN_NAME)
        self._says_it_once(rr, monkeypatch, publisher, EINSTEIN_ID,
                           greeting + EINSTEIN_BODY)

    def test_the_story_turns_reply_is_the_whole_story(
            self, rr, monkeypatch, publisher):
        """23:29, the every-step-finished branch, a plain story.  RED before
        the fix: the reply began "Once, there was a little elephant"."""
        _story_built(rr)
        assert rr._reuse_greeting[f'{LEARNER}_{STORY_ID}']['greeting'] == (
            STORY_GREETING)
        self._says_it_once(rr, monkeypatch, publisher, STORY_ID,
                           STORY_GREETING + STORY_BODY)

    def test_any_other_reply_still_drops_the_greeting(
            self, rr, monkeypatch, publisher):
        """Only that send's own text is that message.  A reply of the same
        turn in other words, and the same words in a later turn, are later
        messages and lose the greeting as before."""
        _story_built(rr)
        send = STORY_GREETING + STORY_BODY
        made, _, _ = _a_turn_that_sends(
            rr, monkeypatch, STORY_ID, send,
            STORY_GREETING + "\n\nDid you like the story?")
        assert made == 'Did you like the story?'
        assert _chat_agent_says(rr, monkeypatch, STORY_ID, send,
                                request_id='msg_test_next') == (
            STORY_BODY.lstrip())

    def test_a_later_send_makes_the_first_send_an_older_message(
            self, rr, monkeypatch, publisher):
        """rv_6c99 F1: a held turn sends its question, then "Take your
        time, Arjun!", and its reply is the send that asked.  That send is
        no longer the newest thing said, so the reply is a later message:
        it loses the greeting as before 6c99070de, and the greeting is
        heard once.  RED on 6c99070de: the turn's end said the greeting
        and the question again."""
        greeting = _greeting(SING_ID, SING_NAME)
        _session_built(rr, SING_ID, SING_NAME)
        ask = "Hi Arjun! Can you say 'ba'?"
        first = greeting + "\n\n" + ask
        made, spoken, said_at_the_end = _a_turn_that_sends(
            rr, monkeypatch, SING_ID, (first, 'Take your time, Arjun!'), first)
        assert spoken == [first, 'Take your time, Arjun!']
        assert made == ask
        assert said_at_the_end == ask
        assert sum(t.count(greeting) for t in spoken + [said_at_the_end]) == 1

    def test_the_first_send_sent_again_in_its_turn_ends_as_before(
            self, rr, monkeypatch, publisher):
        """rv_6c99 F2: the model sends its first message twice, word for
        word.  The repeat goes out without the greeting, as before
        6c99070de, and the turn's end says nothing more.  RED on
        6c99070de: the turn's end said the whole first send again."""
        greeting = _greeting(SING_ID, SING_NAME)
        _session_built(rr, SING_ID, SING_NAME)
        ask = "Hi Arjun! Can you say 'ba'?"
        first = greeting + "\n\n" + ask
        made, spoken, said_at_the_end = _a_turn_that_sends(
            rr, monkeypatch, SING_ID, (first, first), first)
        assert spoken == [first, ask]
        assert said_at_the_end == ''
        assert sum(t.count(greeting) for t in spoken + [said_at_the_end]) == 1
