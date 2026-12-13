"""The owner answers a credential ask without the value: "I don't have it",
or a reply in the owner's own words.

Before: the credential card had the value field, Not now and Don't allow.
Don't allow is a no that stands (request_credential then says "said no ...
Allow asking again in Privacy settings"), so an owner who simply does not
have the key had to refuse the agent for good, and nothing they could type
reached the agent: they had no way to say "I don't have one, make one for me"
or "use the shop account instead".

Now the card's decline carries the owner's words (``dont_have`` or
``reply``), on the ask its request_id names:
  - the no is for this request only, as a camera no from an agent's task
    is: the card drops on every surface and nothing stands, so a later ask
    shows the card again;
  - the owner's words go to the asking agent as their own chat turn (agent_turn_reply,
    the turn every person's words to an agent take), the agent named on the
    ask when it is complete here, else this node's own assistant, the rule
    an @mention follows;
  - the agent's next credential call hears the owner's words once instead of a new
    card; the call after that asks again.

Real: request_credential, ConsentService, the vault and the consent
blueprint on an in-memory database (the fixtures of
test_the_phone_answers_a_credential_ask).  Recorded at its far end: the chat
turn (agentic_router.agent_turn_reply), run inline instead of on a thread.
"""
import logging
import os
import sys

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..')))

import pytest  # noqa: E402

from tests.unit.test_the_phone_answers_a_credential_ask import (  # noqa: E402,F401 (fixtures)
    ASK, OWNER, SCOPE, _pushed_request_id, phone, world)

AGENT = '42'
WORDS = 'Use the shop account instead, I will send it tonight'


@pytest.fixture
def turns(monkeypatch):
    """The chat turns sent for the owner: (person, prompt_id, words).  The
    asking agent is complete on this node unless a test says otherwise."""
    from hartos import ai_key_vault
    from integrations import agentic_router
    from integrations.google_a2a import dynamic_agent_registry
    from integrations.social import consent_api
    ai_key_vault._OWNER_REPLIES.clear()
    sent = []
    monkeypatch.setattr(agentic_router, 'agent_turn_reply',
                        lambda person, prompt_id, prompt, ctx, who, **kw:
                        sent.append((person, prompt_id, prompt)) or 'ok')
    monkeypatch.setattr(dynamic_agent_registry, 'is_complete_here',
                        lambda prompt_id: prompt_id == AGENT)
    monkeypatch.setattr(consent_api, '_in_background', lambda fn: fn(),
                        raising=False)
    yield sent
    ai_key_vault._OWNER_REPLIES.clear()


def _ask(agent=AGENT):
    from hartos.ai_key_vault import request_credential
    return request_credential(ASK, agent_id=agent)


def _cards(world):
    return [t for t, _, _ in world if t == 'consent.request']


@pytest.mark.parametrize('agent', [AGENT, None])
def test_i_dont_have_it_is_said_to_the_agent_once_and_the_card_comes_back_later(
        world, phone, turns, agent):
    _ask(agent)
    rid = _pushed_request_id(world)

    resp = phone('/decline', {'request_id': rid, 'dont_have': True})

    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['data']['replied'] is True
    # The agent's next credential call hears it, and no card is sent.
    world.clear()
    told = _ask(agent)
    assert "I don't have it" in told and 'said no' not in told, told
    assert _cards(world) == []
    # The no was for this request: the call after asks again.
    world.clear()
    again = _ask(agent)
    assert 'said no' not in again and "I don't have it" not in again, again
    assert len(_cards(world)) == 1


def test_a_typed_reply_reaches_the_asking_agent_as_the_owners_turn(
        world, phone, turns, caplog):
    _ask(AGENT)
    rid = _pushed_request_id(world)

    with caplog.at_level(logging.DEBUG):
        resp = phone('/decline', {'request_id': rid, 'reply': '  ' + WORDS + '  '})

    assert resp.status_code == 200, resp.get_json()
    assert turns == [(OWNER, AGENT, WORDS)]
    assert WORDS not in caplog.text
    world.clear()
    assert WORDS in _ask(AGENT)


def test_i_dont_have_it_is_the_owners_turn_too(world, phone, turns):
    _ask(AGENT)
    phone('/decline', {'request_id': _pushed_request_id(world), 'dont_have': True})
    assert turns == [(OWNER, AGENT, "I don't have it.")]


@pytest.mark.parametrize('agent', [None, 'not-built-here'])
def test_an_ask_with_no_agent_here_is_answered_to_this_nodes_assistant(
        world, phone, turns, agent):
    """A channel's own ask names no agent, and an agent not complete here
    cannot take the turn: this node's own assistant does (prompt_id None),
    as for an @mention of such an agent."""
    _ask(agent)
    phone('/decline', {'request_id': _pushed_request_id(world), 'reply': WORDS})
    assert turns == [(OWNER, None, WORDS)]


def test_words_nobody_asked_for_answer_nothing_an_hour_on(world, phone, turns,
                                                          monkeypatch):
    """The agent hears the owner's words in the turn they start.  Words no call took
    within OWNER_REPLY_KEEP_S do not answer a later ask, which shows the
    card again."""
    import time
    from hartos import ai_key_vault
    _ask(AGENT)
    phone('/decline', {'request_id': _pushed_request_id(world), 'reply': WORDS})
    later = time.monotonic() + ai_key_vault.OWNER_REPLY_KEEP_S + 1
    monkeypatch.setattr(time, 'monotonic', lambda: later)
    world.clear()
    assert WORDS not in _ask(AGENT)
    assert len(_cards(world)) == 1


def test_a_value_entered_after_the_words_wins(world, phone, turns):
    """The owner said they did not have it, then entered it after all (the desktop
    card stores outside the consent route): the agent is told it is stored,
    not the earlier words."""
    from hartos.ai_key_vault import get_ai_key_vault
    from tests.unit.test_the_phone_answers_a_credential_ask import SECRET
    _ask(AGENT)
    phone('/decline', {'request_id': _pushed_request_id(world), 'reply': WORDS})
    get_ai_key_vault().store_credential('site_password', SECRET)
    assert phone('', {'consent_type': 'credential', 'scope': SCOPE}).status_code == 201
    told = _ask(AGENT)
    assert 'is stored' in told and WORDS not in told, told


def _rejected(agent):
    """The agent's ask after the site refused the saved value."""
    import json
    from hartos.ai_key_vault import request_credential
    return request_credential(json.dumps(dict(json.loads(ASK), rejected=True)),
                              agent_id=agent)


def _saved_then_rejected(world, phone, agent):
    """The owner typed the value on the phone card, then the site refused
    it and the card came back: the request_id of that card."""
    from hartos.ai_key_vault import request_credential
    from tests.unit.test_the_phone_answers_a_credential_ask import SECRET
    request_credential(ASK, agent_id=agent)
    typed = phone('', {'request_id': _pushed_request_id(world), 'value': SECRET})
    assert typed.status_code == 201, typed.get_json()
    world.clear()
    _rejected(agent)
    return _pushed_request_id(world)


def _saved_value():
    """(the saved value is granted, the vault still holds it)."""
    from hartos.ai_key_vault import get_ai_key_vault
    from integrations.social.consent_service import ConsentService
    from integrations.social.models import db_session
    from tests.unit.test_the_phone_answers_a_credential_ask import NAME, SECRET
    with db_session() as db:
        kept = ConsentService.active_grant(db, OWNER, 'credential', SCOPE)
    return kept is not None, get_ai_key_vault().get_tool_key(NAME) == SECRET


@pytest.mark.parametrize('agent', [AGENT, None])
@pytest.mark.parametrize('answer, value_kept', [
    ({'reply': 'It is right, the site was down'}, True),
    ({'dont_have': True}, True),
    ({'reply': 'never mind', 'never_ask_again': True}, True),
    ({'dont_have': True, 'never_ask_again': True}, True),
    ({'consent_type': 'credential'}, False),
])
def test_words_on_the_card_after_a_rejected_login_keep_the_saved_value(
        world, phone, turns, agent, answer, value_kept):
    """The card comes back when the site refused the saved value.  The
    owner's words on it are no refusal of that value: it stays granted and
    in the vault, whether the ask names an agent or none (a channel's own
    login: marketing_tools post_to_channel, trends daily_job's research
    account), and with "never ask again" too (owner, 12 Dec: "why would we
    delete whjat agent already knows").  Don't allow on the same card ends
    it for every agent (decline).  The value is the one typed on the phone
    card, which the vault takes back when its grant ends (rv_cred F1 on
    5eecf1493: on an ask with no agent the words ended the grant and the
    vault took the value back; R1 on c763a907d: so did words with
    never_ask_again).  Either answer closes the card on every surface: the
    desktop closes a consent card on consent.revoked for its ask."""
    rid = _saved_then_rejected(world, phone, agent)

    resp = phone('/decline', dict(answer, request_id=rid))

    assert resp.status_code == 200, resp.get_json()
    assert _saved_value() == (value_kept, value_kept)
    assert any(t == 'consent.revoked' and d['scope'] == SCOPE
               and d['agent_id'] == agent for t, d, _ in world), world


@pytest.mark.parametrize('agent', [AGENT, None])
def test_words_with_never_ask_again_still_stand_as_a_no(world, phone, turns,
                                                        agent):
    """"Never ask again" with the owner's words is the owner's no for good to
    this ask: the agent that tries the refused value again hears the words
    once, then is told the owner said no, and no card goes out.  The saved
    value is left as it is."""
    rid = _saved_then_rejected(world, phone, agent)
    resp = phone('/decline', {'request_id': rid, 'reply': WORDS,
                              'never_ask_again': True})
    assert resp.status_code == 200, resp.get_json()
    world.clear()
    assert WORDS in _rejected(agent)
    assert 'said no' in _rejected(agent)
    assert _cards(world) == []
    assert _saved_value() == (True, True)


@pytest.mark.parametrize('agent', [AGENT, None])
def test_words_when_the_grants_cannot_be_read_keep_the_saved_value(
        world, phone, turns, monkeypatch, agent):
    """The consent table cannot be read while the words' no is announced (a
    locked SQLite file, a dropped MySQL connection; 'database is locked' is
    recorded live in this codebase).  The words ended no grant, so nothing
    that runs for an ended grant may run: the vault reads grants it cannot
    read as all ended and takes the value out (rv_cred R2 on c763a907d:
    the grant stayed and the value was gone)."""
    from sqlalchemy.exc import OperationalError
    from integrations.social.consent_service import ConsentService
    rid = _saved_then_rejected(world, phone, agent)

    def locked(*a, **k):
        raise OperationalError('SELECT', {}, Exception('database is locked'))
    with monkeypatch.context() as during:
        during.setattr(ConsentService, 'list_consents', staticmethod(locked))
        resp = phone('/decline', {'request_id': rid, 'dont_have': True})

    assert resp.status_code == 200, resp.get_json()
    assert _saved_value() == (True, True)


def test_a_plain_no_still_stands_and_sends_no_turn(world, phone, turns):
    _ask(AGENT)
    resp = phone('/decline', {'consent_type': 'credential',
                              'request_id': _pushed_request_id(world)})
    assert resp.status_code == 200
    assert turns == []
    assert 'said no' in _ask(AGENT)


@pytest.mark.parametrize('body, why', [
    ({'reply': 'x' * 1001}, 'too long'),
    ({'reply': 42}, 'not text'),
    ({'reply': '   '}, 'empty'),
])
def test_a_reply_that_cannot_be_said_is_refused_and_the_ask_stays_open(
        world, phone, turns, body, why):
    _ask(AGENT)
    rid = _pushed_request_id(world)

    resp = phone('/decline', dict(body, request_id=rid))

    assert resp.status_code == 400, why
    assert turns == []
    world.clear()
    assert 'Asked the owner' in _ask(AGENT)


def test_a_reply_needs_the_ask_it_answers(world, phone, turns):
    """Words go to an agent only on the ask they answer: by type and scope
    there is no ask, so no agent to say them to."""
    _ask(AGENT)
    resp = phone('/decline', {'consent_type': 'credential', 'scope': SCOPE,
                              'agent_id': AGENT, 'reply': WORDS})
    assert resp.status_code == 400
    assert turns == []


def test_a_reply_answers_a_credential_ask_only(world, phone, turns):
    from integrations.social.consent_service import ConsentService
    from integrations.social.models import db_session
    with db_session(commit=True) as db:
        row = ConsentService.request_consent(db, OWNER, 'camera_capture',
                                             agent_id=AGENT, reason='look')
        rid = row.id
    resp = phone('/decline', {'request_id': rid, 'reply': WORDS})
    assert resp.status_code == 400
    assert turns == []


def test_someone_else_cannot_reply_on_the_owners_ask(world, phone, turns):
    _ask(AGENT)
    resp = phone('/decline', {'request_id': _pushed_request_id(world),
                              'reply': WORDS}, who='stranger')
    assert resp.status_code == 404
    assert turns == []
