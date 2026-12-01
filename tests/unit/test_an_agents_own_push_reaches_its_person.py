"""An agent's own push reaches its person; the server makes no speech for it.

Owner, 2026-12-01 (later the same day): an agent speaks only where it is the
active agent, on that device; another agent's message needs no speech.  So
the voice and clip parts described below were dropped: what this file pins is
the delivery (text row and saved reply to the person) and that no speech is
made for a push.

#20-D.  Owner 2026-12-01 ~12:5x IST: "for autonomous push from agent it shd
be across all devices with same persona , when it plays video or speaks as
long as the agent is running in foreground or send notification".

A background goal's turn (request id daemon_<goal>) runs under an AGENT
account (dispatch.dispatch_goal: "the daemon dispatches with
agent['user_id'], an agent account").  Its messages
(publish_agent_message), its saved reply (_chat_reply -> chat_messages) and
its voice all went to that account, which no client holds, so the person got
nothing; and its voice was never made (turn_voice: "its audio would go to the
agent's own user id").

For an agent of the person's own (its record names a persona or a face) they
now go to the goal's person, through the one resolver asks use
(person_ask.person_to_ask -> event_attribution.person_for), and are spoken.
The clip names its agent (prompt_id), so each device plays it only where that
agent is in front (Nunba ttsGuards.agentPushPlaysHere, Android
ChatBubble.playsVoiceOf).  Unchanged: a system goal (no persona, no face;
self-heal, coding, hive), a peer agent's turn ('daemon_a2a_<task>'), the
timed-job review run ('daemon_job-review-<pid>'), a goal with no person to
resolve (no guess), a person's turn, and a text-mode turn.

Design and review: D:\\claude_scratch\\60687043\\design_20D\\agent_push_voice.md
(hartos-91, Rev 1 + its 4 points).

Real: crossbar_publish (push_person, turn_voice, publish_agent_message,
_send_voice, _speak_send, turn_speech_text), _chat_reply and
_tts_synthesize_and_publish.  Faked: the agent record reader, the person
resolver, the publisher, the speech engine, the chat mirror.
"""
import json
import os
import sys
import types
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from core.peer_link import crossbar_publish as cp  # noqa: E402

PERSON = '10202'
AGENT_ACCT = 'agent_7f3a'
GOAL_TURN = 'daemon_goal-1'
PID = 7

RECORDS = {
    '7': {'personas': [{'name': 'Narrator'}]},              # the person's own agent
    '8': {'teacher_avatar_id': 'av_8'},                     # a face, no persona
    '9': {'personas': []},                                  # a system goal's agent
}


@pytest.fixture
def world(monkeypatch, tmp_path):
    """The agent records, the person resolver and the publisher."""
    monkeypatch.setenv('HEVOLVE_CACHE_DIR', str(tmp_path))
    import core.cache_loaders as loaders
    monkeypatch.setattr(loaders, 'load_agent_config',
                        lambda pid: RECORDS.get(str(pid)))
    asked = []
    import integrations.agent_engine.person_ask as person_ask

    def _person_to_ask(user_id, request_id=None):
        asked.append((user_id, request_id))
        return PERSON if str(request_id or '').startswith('daemon_goal') else None

    monkeypatch.setattr(person_ask, 'person_to_ask', _person_to_ask)
    published = []
    spoken = []

    def _attr(name):
        if name == 'publish_async':
            return lambda topic, payload, **flags: published.append((topic, payload))
        if name == '_tts_synthesize_and_publish':
            return lambda text, user_id, request_id, **kw: spoken.append(
                (text, user_id, request_id, kw))
        return None

    monkeypatch.setattr('core.safe_hartos_attr.safe_hartos_attr', _attr)
    monkeypatch.setattr(cp, '_turn_sends', {})
    monkeypatch.setattr(cp, '_turn_spoken', {})
    monkeypatch.setattr(cp, '_turn_cut', {})
    return types.SimpleNamespace(published=published, spoken=spoken, asked=asked)


def _on_thread(voice):
    """The /chat handler keeps the turn's voice on its thread (set_turn_voice)."""
    from hartos.threadlocal import thread_local_data
    return patch.object(thread_local_data, 'get_turn_voice', lambda: voice)


# -- who the push goes to ---------------------------------------------------

class TestWhoThePushGoesTo:

    def test_a_goal_of_the_persons_own_agent_goes_to_its_person(self, world):
        assert cp.push_person(AGENT_ACCT, GOAL_TURN, PID) == PERSON
        assert world.asked == [(AGENT_ACCT, GOAL_TURN)]

    def test_every_send_of_the_run_goes_there_too(self, world):
        assert cp.push_person(AGENT_ACCT, f'{GOAL_TURN}-intermediate-3', PID) == PERSON

    def test_an_agent_with_a_face_and_no_persona_is_the_persons_own(self, world):
        assert cp.push_person(AGENT_ACCT, GOAL_TURN, 8) == PERSON

    def test_a_system_goal_keeps_its_addressing(self, world):
        assert cp.push_person(AGENT_ACCT, GOAL_TURN, 9) is None
        assert cp.push_person(AGENT_ACCT, GOAL_TURN, 404) is None   # no record
        assert cp.push_person(AGENT_ACCT, GOAL_TURN, None) is None

    def test_a_peer_agents_turn_and_the_job_review_run_are_not_a_push(self, world):
        assert cp.push_person(AGENT_ACCT, 'daemon_a2a_task-5', PID) is None
        assert cp.push_person(AGENT_ACCT, 'daemon_job-review-4242', PID) is None

    def test_a_persons_turn_and_a_scheduled_run_are_not_readdressed(self, world):
        assert cp.push_person(PERSON, 'c0bee2d3-706e-4d53-98bf-ec7f1bd7df0f', PID) is None
        assert cp.push_person(PERSON, '', PID) is None
        assert cp.push_person(PERSON, None, PID) is None

    def test_no_person_resolved_is_no_guess(self, world, monkeypatch):
        import integrations.agent_engine.person_ask as person_ask
        monkeypatch.setattr(person_ask, 'person_to_ask', lambda *a, **k: None)
        assert cp.push_person(AGENT_ACCT, GOAL_TURN, PID) is None

    def test_a_resolver_that_fails_is_no_guess(self, world, monkeypatch):
        import integrations.agent_engine.person_ask as person_ask

        def _boom(*a, **k):
            raise RuntimeError('db down')

        monkeypatch.setattr(person_ask, 'person_to_ask', _boom)
        assert cp.push_person(AGENT_ACCT, GOAL_TURN, PID) is None


# -- the text row --------------------------------------------------------------

class TestTheMessageReachesItsPerson:

    def test_the_message_is_published_to_the_person_with_their_persona(self, world, monkeypatch):
        import core.flow_progress as fp
        read_with = []
        monkeypatch.setattr(fp, 'persona_of',
                            lambda user_id, prompt_id: read_with.append(user_id) or 'Narrator')
        assert cp.publish_agent_message(text='Here is your news update.',
                                        user_id=AGENT_ACCT, prompt_id=PID,
                                        request_id=f'{GOAL_TURN}-intermediate-1')
        topic, payload = world.published[-1]
        assert topic == f'com.hertzai.hevolve.chat.{PERSON}'
        assert payload['prompt_id'] == PID
        assert read_with == [PERSON]

    def test_a_system_goals_message_keeps_the_agent_account(self, world):
        cp.publish_agent_message(text='Healed 3 files.', user_id=AGENT_ACCT,
                                 prompt_id=9, request_id=f'{GOAL_TURN}-intermediate-1')
        assert world.published[-1][0] == f'com.hertzai.hevolve.chat.{AGENT_ACCT}'

    def test_a_peer_agents_message_keeps_its_addressing(self, world):
        cp.publish_agent_message(text='Done.', user_id=AGENT_ACCT, prompt_id=PID,
                                 request_id='daemon_a2a_task-5-intermediate-1')
        assert world.published[-1][0] == f'com.hertzai.hevolve.chat.{AGENT_ACCT}'

    def test_a_persons_turn_is_unchanged(self, world):
        cp.publish_agent_message(text='Hi!', user_id=PERSON, prompt_id=PID,
                                 request_id='turn-1-intermediate-1')
        assert world.published[-1][0] == f'com.hertzai.hevolve.chat.{PERSON}'


# -- no speech is made for it on the server ---------------------------------------

class TestNoSpeechIsMadeForAPush:
    """Owner 2026-12-01: an agent speaks only where it is the active agent, on
    that device; another agent's message needs no speech.  Which agent is
    active on a device only the device knows, so the server makes no speech
    for an agent's own push (the desktop page says it with its own voice when
    that agent is in front: Nunba ttsGuards.agentPushPlaysHere)."""

    def test_its_turn_has_no_voice(self, world):
        assert cp.turn_voice({'user_id': AGENT_ACCT, 'prompt_id': PID}, GOAL_TURN) is None

    def test_its_send_reaches_the_person_unvoiced(self, world):
        cp.publish_agent_message(text='Time for your practice!', user_id=AGENT_ACCT,
                                 prompt_id=PID, request_id=f'{GOAL_TURN}-intermediate-1')
        topic, payload = world.published[-1]
        assert topic == f'com.hertzai.hevolve.chat.{PERSON}'
        assert 'voiced' not in payload
        assert world.spoken == []

    def test_a_persons_turn_is_spoken_as_before(self, world):
        voice = cp.turn_voice({'media_mode': 'audio'}, 'turn-1')
        assert voice is not None and voice['turn'] == 'turn-1'
        with _on_thread(voice):
            cp.publish_agent_message(text='Which drink?', user_id=PERSON,
                                     prompt_id=PID, request_id='turn-1-intermediate-1')
        assert [(s[0], s[1]) for s in world.spoken] == [('Which drink?', PERSON)]


# -- the reply: the saved row ---------------------------------------------------

@pytest.fixture
def reply(world, monkeypatch):
    import hart_intelligence_entry as hie
    from integrations.social import chat_messages as cm
    saved = []
    monkeypatch.setattr(cm, 'persist_and_publish_async',
                        lambda user_id, role, text, **kw: saved.append((user_id, role, text, kw)))
    said = []
    monkeypatch.setattr(hie, '_tts_synthesize_and_publish',
                        lambda text, user_id, request_id, **kw: said.append(
                            (text, user_id, request_id, kw)))

    def run(request_id, body, text='Here is your news update.', user_id=AGENT_ACCT):
        with hie.app.test_request_context('/chat', method='POST', json=body):
            hie._chat_reply(user_id, request_id, text, user_prompt='Make the 2 pm news.')
        return saved, said

    return run


class TestTheReplyReachesItsPerson:

    def test_the_reply_is_saved_for_the_person_and_the_goals_prompt_is_not(self, reply):
        saved, said = reply(GOAL_TURN, {'user_id': AGENT_ACCT, 'prompt_id': PID})
        assert [(u, r) for u, r, _, _ in saved] == [(PERSON, 'assistant')]
        assert saved[0][3].get('prompt_id') == PID
        assert said == []

    def test_a_system_goals_reply_is_as_before(self, reply):
        saved, said = reply(GOAL_TURN, {'user_id': AGENT_ACCT, 'prompt_id': 9})
        assert said == []
        assert [(u, r) for u, r, _, _ in saved] == [(AGENT_ACCT, 'user'), (AGENT_ACCT, 'assistant')]

    def test_a_persons_reply_is_as_before(self, reply):
        saved, said = reply('turn-1', {'user_id': PERSON, 'prompt_id': PID,
                                       'media_mode': 'audio'}, user_id=PERSON)
        assert [(u, r) for u, r, _, _ in saved] == [(PERSON, 'user'), (PERSON, 'assistant')]
        assert said and said[-1][1] == PERSON
