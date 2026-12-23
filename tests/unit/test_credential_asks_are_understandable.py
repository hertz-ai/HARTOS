"""An agent's credential ask reaches the owner only when a person can act on it.

Owner, 2026-11-02, typed to hartos-c9 (verbatim): "when a credential is needed
by the agent during agent creatyion time or when a agent is tasked with a task
reuiring any secret etc they will have to dynamically ask at runtime, only
thing that shd happen is it should not ask a madeupo credential as if
everyoine else understandss whjat it asks for".

Live that day (frozen_debug.log.old, 22:14:33 IST): a background goal's agent
(97339725145) called request_resource with key_name 'hive_network_config',
label 'Hive Network Configuration', used_by 'network_discovery'.  Nothing in
the code reads either name, and finding hive nodes needs no secret, yet the
owner got a consent card asking him to type one in.  Both agent tools
(core.agent_tools request_resource and Request_Resource in
hart_intelligence_entry) handed any ask to request_credential.

Now both go through ai_key_vault.request_credential_for_agent: a credential
this computer's code reads (reads_from_env) or the owner already stored goes
straight on; any other ask is judged by the node's own model, which must
reply with the two-field object the request names (who issues the secret,
then YES or NO).  YES is asked with the service and where to get it on the
card; NO goes back to the agent with no card; anything else is asked as
before and logged.  That is the only question, and the card carries only
what the agent wrote.

A second question (025dd9800: is the stated use done on the person's account
at that company?) put a warning on the card when it said NO.  Owner,
2026-12-21: remove it.  On the desktop's Qwen3.5-4B, 2026-12-20, 54 asks: it
warned on 5 of 34 real asks (the 15 Dec OpenWeatherMap card below among
them) and missed 13 of the 20 it was for, every HIVENET_API_KEY ask (4 of 4;
5 of 5 on 2026-11-06), the card it was written for.  Two rewordings cut the
false warnings to 2 and 1 and missed 18 of the 20.  Folding it into the first
question (6a1f2e46d) was REJECTED on review: the desktop's 4B then refused
10 of 41 real asks a reviewer wrote, with no card.
The model is the boundary mocked here (core.http_pool.pooled_post); the
consent service, the database and the vault are real, as in
test_credential_ask.

    python -m pytest tests/unit/test_credential_asks_are_understandable.py -q
"""
import json
import logging
import os
import re
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault('HEVOLVE_DB_PATH', ':memory:')

import pytest  # noqa: E402

# The real consent world (in-memory db, real vault, emitted cards captured):
# one copy, owned by the credential-ask tests.
from tests.unit.test_credential_ask import _asks, world  # noqa: E402,F401

INVENTED = json.dumps({
    'resource_type': 'credential', 'key_name': 'hive_network_config',
    'label': 'Hive Network Configuration', 'used_by': 'network_discovery',
    'description': 'Credential for accessing hive network configuration and '
                   'node information'})
WEATHER = json.dumps({
    'key_name': 'openweather_api_key', 'label': 'OpenWeather API key',
    'service': 'OpenWeather (openweathermap.org)', 'used_by': 'the forecast step',
    'description': "Used to fetch tomorrow's forecast for your city.",
    'where_to_get': 'Sign in at openweathermap.org, then open My API keys'})
# post_to_channel's ask, exactly as hartos-95's #218 builds it.
TELEGRAM = json.dumps({
    'resource_type': 'channel_secret', 'channel_type': 'telegram',
    'key_name': 'bot_token', 'label': 'Telegram Bot Token',
    'used_by': 'post_to_channel', 'description': 'Needed to post on Telegram.'})
# Live 2026-11-03 17:53:49 IST on the owner's desktop (frozen_debug.log.old,
# request daemon_0f4b1e5b-c75a-4386-adcd-d3c61663f9ea, agent 'Hive Infra
# Guardian'), verbatim: a real company named for this computer's own work.  The
# agent had googled "Hivenet API ..." five times with unrelated results, then
# asked; the check of the day asked only who issues the key, and the card
# reached the owner.
HIVENET = json.dumps({
    'resource_type': 'api_key', 'key_name': 'HIVENET_API_KEY',
    'label': 'Hivenet API key', 'service': 'Hivenet (hivenet.io)',
    'used_by': 'model provisioning agent',
    'description': 'Hivenet API key needed to monitor idle nodes and onboard '
                   'models via POST /api/models/onboard',
    'where_to_get': 'hivenet.io API documentation or developer portal'})
# A real ask from the review of 6a1f2e46d, word for word (its fresh_battery):
# the person's own PagerDuty pages them when this computer goes offline.
PAGERDUTY = json.dumps({
    'resource_type': 'api_key', 'key_name': 'PAGERDUTY_ROUTING_KEY',
    'label': 'PagerDuty integration key', 'service': 'PagerDuty',
    'used_by': 'outage alerts',
    'description': "To page you through PagerDuty when this computer's node "
                   "goes offline or a model crashes.",
    'where_to_get': 'PagerDuty, Services, Integrations, Events API v2'})
# The 15 Dec card on the owner's desktop, as it showed it
# (clip_cred_desktop_60s.png): the second question said NO for it, so it
# carried the warning; the same ask measured NO again on 2026-12-18 and -20.
OPENWEATHERMAP_1215 = json.dumps({
    'resource_type': 'api_key', 'key_name': 'OPENWEATHER_API_KEY',
    'label': 'OpenWeatherMap API Key', 'service': 'OpenWeatherMap',
    'used_by': 'Fetching weather in Chennai',
    'description': "This key allows Hevolve to fetch today's weather for "
                   "Chennai. You can get it from your OpenWeatherMap dashboard "
                   "at openweathermap.org after signing up for a free account.",
    'where_to_get': 'OpenWeatherMap Dashboard'})
# The reply shape the request demands (_ASK_CHECK_SCHEMA).
YES = json.dumps({'issued_by': 'OpenWeather', 'answer': 'YES'})
NO = json.dumps({'issued_by': 'NONE', 'answer': 'NO'})
TOLD = 'no outside company, website or app gives it out'


@pytest.fixture
def model(monkeypatch):
    """The node's own model: every request gets ``state.reply``.  None: the
    model is down."""
    from core import autogen_config, http_pool
    state = SimpleNamespace(reply=YES, prompts=[], bodies=[])
    monkeypatch.setattr(autogen_config, 'llm_http_target',
                        lambda draft=False: ('http://model.invalid/v1/chat/completions',
                                             {}, 'test-model'))

    def post(url, headers=None, json=None, timeout=None, **_):
        state.prompts.append(json['messages'][-1]['content'])
        state.bodies.append(json)
        reply = state.reply
        if reply is None:
            raise ConnectionError('model down')
        return SimpleNamespace(status_code=200, json=lambda: {
            'choices': [{'message': {'content': reply}}]})

    monkeypatch.setattr(http_pool, 'pooled_post', post)
    return state


def _request_resource():
    from core import agent_tools
    ctx = {
        'user_id': 'someone-remote', 'prompt_id': '42', 'agent_data': {},
        'helper_fun': MagicMock(), 'user_prompt': 's-1', 'request_id_list': [],
        'recent_file_id': {}, 'scheduler': MagicMock(),
        'log_tool_execution': lambda f: f,
        'send_message_to_user1': MagicMock(), 'retrieve_json': lambda v: v,
        'strip_json_values': lambda v: v, 'save_conversation_db': MagicMock(),
    }
    return {n: f for n, _d, f in agent_tools.build_core_tool_closures(ctx)}['request_resource']


def _cards(emitted):
    return [d for topic, d in emitted if topic == 'consent.request']


def test_a_made_up_credential_never_reaches_the_owner(world, model):
    model.reply = NO
    out = _request_resource()(INVENTED)
    assert _cards(world) == [], 'the made-up ask reached the owner as a card'
    assert _asks() == []
    assert 'Hive Network Configuration' in out and TOLD in out, (
        'the agent is not told why it was not asked')
    assert len(model.prompts) == 1 and 'network_discovery' in model.prompts[0]


def test_the_model_is_held_to_two_words(world, model):
    """The request names the reply's shape, so the server holds the model to
    it: the answer is YES or NO, never free text to read a word out of."""
    _request_resource()(WEATHER)
    (body,) = model.bodies
    check = body['response_format']
    assert check['type'] == 'json_schema'
    schema = check['json_schema']['schema']
    assert schema['properties']['answer']['enum'] == ['YES', 'NO']
    assert set(schema['required']) == {'issued_by', 'answer'}


@pytest.mark.parametrize('ask, issuer, said', [
    # warned on, wrongly
    (OPENWEATHERMAP_1215, 'OpenWeatherMap', json.loads(OPENWEATHERMAP_1215)['description']),
    # warned on, wrongly
    (PAGERDUTY, 'PagerDuty', json.loads(PAGERDUTY)['description']),
    # the 17:53 card: warned 0 of 11 runs.  Its description has no full stop,
    # and the card ran it into the next sentence ("...POST
    # /api/models/onboard Service: Hivenet", review rv_3916 F3).
    (HIVENET, 'Hivenet', 'Hivenet API key needed to monitor idle nodes and '
                         'onboard models via POST /api/models/onboard.'),
])
def test_an_ask_the_model_lets_through_is_asked_once_in_the_agents_own_words(
        world, model, ask, issuer, said):
    """One model call, and the card says what the agent wrote and nothing
    else: the key, what it is for, the service and where to get it, each
    ending as a sentence.  The person decides from that.  The second
    question's warning went on real asks (the 15 Dec card, PagerDuty) and
    never on the ask it was written for (HIVENET), so it is gone, not
    reworded."""
    model.reply = json.dumps({'issued_by': issuer, 'answer': 'YES'})
    out = _request_resource()(ask)
    assert len(model.bodies) == 1, 'the ask was put a second question'
    (card,) = _cards(world)
    a = json.loads(ask)
    alias = '{{secret:' + a['key_name'] + '}}'
    assert card['reason'] == (
        f"{a['label']} is needed for {a['used_by']}. {said} "
        f"Service: {a['service']}. Where to get it: {a['where_to_get']}. "
        f"It is kept encrypted on this computer; the agent only sees {alias}.")
    assert alias in out


def test_each_sentence_on_the_card_ends_once(world, model):
    """The card joins what the agent wrote: a part it did not end ran into
    the next one, and a part it did end got a second full stop from the join
    ("Service: Acme Inc..", review rv_3916 F3, probes H and I)."""
    model.reply = json.dumps({'issued_by': 'Acme', 'answer': 'YES'})
    _request_resource()(json.dumps({
        'resource_type': 'api_key', 'key_name': 'ACME_API_KEY',
        'label': 'Acme API key', 'service': 'Acme Inc.',
        'used_by': 'the order sync', 'description': 'To read your orders',
        'where_to_get': 'Acme dashboard, API keys.'}))
    (card,) = _cards(world)
    assert card['reason'] == (
        "Acme API key is needed for the order sync. To read your orders. "
        "Service: Acme Inc. Where to get it: Acme dashboard, API keys. "
        "It is kept encrypted on this computer; the agent only sees "
        "{{secret:ACME_API_KEY}}.")


def test_a_description_without_a_stop_does_not_run_into_the_last_sentence(
        world, monkeypatch):
    """Code that asks for its own credential calls request_credential with a
    description of its own.  The gated-weights ask ends with the repo's page
    and no stop, so its card read "...accept its terms at
    https://huggingface.co/<repo> It is kept encrypted..." (review rv_3916
    F3, probe L).  The card draws its text as plain text, so the stop after
    the address breaks no link."""
    monkeypatch.delenv('HEVOLVE_HF_TOKEN', raising=False)
    from hartos.ai_key_vault import gated_weights_answer
    gated_weights_answer('org/gated-voice', voice='chatterbox')
    (card,) = _cards(world)
    assert card['reason'].endswith(
        "accept its terms at https://huggingface.co/org/gated-voice. "
        "It is kept encrypted on this computer; the agent never sees it.")


def test_an_ask_code_files_itself_says_where_to_get_it_too(world, monkeypatch):
    """Code that asks for its own credential may name the service and where
    the person gets it: ap2 does, for the Cashfree keys a payment link needs.
    Only the agents' road (request_credential_for_agent) put those on the
    card, so the owner's Cashfree card and the pending list never said where
    the keys are (review rv_f6457 M2)."""
    from integrations.ap2 import ap2_protocol
    from hartos.ai_key_vault import get_ai_key_vault
    monkeypatch.delenv(ap2_protocol.CASHFREE_APP_ID, raising=False)
    ap2_protocol._ask_owner_for_cashfree([ap2_protocol.CASHFREE_APP_ID])
    said = ("Service: Cashfree Payments (merchant.cashfree.com). Where to get "
            "it: Cashfree Merchant Dashboard, Payment Gateway, Developers, API Keys.")
    (card,) = _cards(world)
    assert card['reason'].endswith(
        f"{said} It is kept encrypted on this computer; the agent never sees it.")
    (pending,) = get_ai_key_vault().get_pending_requests()
    assert pending['description'].endswith(said)


def test_each_sentence_on_the_cashfree_card_starts_as_one(world, monkeypatch):
    """ap2 wrote the Cashfree ask's description as the rest of the label's
    sentence ("so payers can pay ..."), but the card ends that sentence
    first, so the owner read "...agents send. so payers can pay through a
    Cashfree payment link." (the card text in the rv_f6457 M2 red run)."""
    from integrations.ap2 import ap2_protocol
    monkeypatch.delenv(ap2_protocol.CASHFREE_SECRET_KEY, raising=False)
    ap2_protocol._ask_owner_for_cashfree([ap2_protocol.CASHFREE_SECRET_KEY])
    (card,) = _cards(world)
    starts = [s[0] for s in re.split(r'(?<=[.!?])\s+', card['reason'])]
    assert all(c.isupper() for c in starts), card['reason']


def test_an_ask_a_person_can_act_on_reaches_them_with_where_to_get_it(world, model):
    model.reply = YES
    out = _request_resource()(WEATHER)
    cards = _cards(world)
    assert len(cards) == 1
    assert 'OpenWeather (openweathermap.org)' in cards[0]['reason']
    assert 'Sign in at openweathermap.org, then open My API keys' in cards[0]['reason'], (
        'the card does not say where to get the value')
    assert '{{secret:OPENWEATHER_API_KEY}}' in out
    # The pending list says it too, as it did before the lines moved into
    # request_credential (review rv_f6457 M2).
    from hartos.ai_key_vault import get_ai_key_vault
    (pending,) = get_ai_key_vault().get_pending_requests()
    assert pending['description'].endswith(
        'Where to get it: Sign in at openweathermap.org, then open My API keys.')


def test_a_credential_the_code_reads_is_asked_without_the_model(world, model):
    """post_to_channel's bot token: TELEGRAM_BOT_TOKEN is a channel key this
    computer reads, so no model call stands between it and the card."""
    _request_resource()(TELEGRAM)
    assert model.prompts == []
    assert [a[1] for a in _asks()] == ['secret:TELEGRAM_BOT_TOKEN']
    assert len(_cards(world)) == 1


def test_a_stored_credential_is_answered_without_the_model(world, model):
    from hartos.ai_key_vault import get_ai_key_vault
    get_ai_key_vault().store_credential('openweather_api_key', 'k-123')
    out = _request_resource()(WEATHER)
    assert model.prompts == []
    assert '{{secret:OPENWEATHER_API_KEY}}' in out and 'k-123' not in out
    assert _cards(world) == []


@pytest.mark.parametrize('reply', [
    # What the desktop's model wrote on 2026-11-03 when asked for free text.
    "NO, because this request asks for the computer's own network configuration",
    # A NO that names who issues it contradicts itself.
    json.dumps({'issued_by': 'OpenWeather', 'answer': 'NO'}),
    json.dumps(['NO']),
    # A reply whose content is a list of parts, not text (review of 133ab4a07,
    # M2: it raised TypeError out of the tool).
    [{'type': 'text', 'text': NO}],
])
def test_a_reply_that_is_not_a_clear_no_is_not_a_refusal(world, model, caplog, reply):
    """Refusing a real ask breaks the agent; asking a made-up one is what
    happened before.  So only the asked-for object saying NONE and NO refuses;
    anything else is no answer, asked as before and logged."""
    model.reply = reply
    with caplog.at_level(logging.WARNING):
        _request_resource()(WEATHER)
    assert len(_cards(world)) == 1
    assert any('could not be checked' in r.getMessage() for r in caplog.records)


def test_with_no_model_the_ask_goes_on_and_says_so(world, model, caplog):
    model.reply = None
    with caplog.at_level(logging.WARNING):
        _request_resource()(WEATHER)
    assert len(_cards(world)) == 1
    assert any('could not be checked' in r.getMessage() for r in caplog.records)


def test_the_langchain_request_resource_tool_takes_the_same_road(world, model, monkeypatch):
    import hart_intelligence_entry as hie
    monkeypatch.setattr(hie.thread_local_data, 'get_prompt_id', lambda: '42', raising=False)
    model.reply = NO
    out = hie._handle_request_resource(INVENTED)
    assert _cards(world) == []
    assert TOLD in out


def test_the_description_fits_the_chat_agent_prompt():
    """hart_intelligence_entry hands this description to LangChain's
    Request_Resource tool, and the chat agent's prompt is an f-string template
    that lists each tool as '> name: description'.  A single brace in the
    description becomes a template slot, and then every chat turn with tools
    fails before the model runs.  Live on 2026-11-03 06:58 IST, request
    msg_1793669313883_upp4xc: "Missing some input keys: {'"key_name"'}", and
    the person was told their local AI was busy.  The check is LangChain's
    own (the formatter its prompt templates validate with)."""
    from langchain_core.utils.formatting import formatter
    from hartos.ai_key_vault import REQUEST_RESOURCE_DESCRIPTION
    human = ('TOOLS\n> Request_Resource: ' + REQUEST_RESOURCE_DESCRIPTION
             + '\nUSER INPUT: {input}')
    formatter.validate_input_variables(human, ['input'])
    # resource_type too: request_credential files the ask under it (or
    # 'api_key' when it is missing).
    for field in ('resource_type', 'key_name', 'service', 'where_to_get'):
        assert field in REQUEST_RESOURCE_DESCRIPTION, (
            f'the description no longer tells the agent to give {field}')


def test_both_tools_describe_the_ask_the_same_way():
    """The description the model reads says what may be asked; one text."""
    from hartos.ai_key_vault import REQUEST_RESOURCE_DESCRIPTION
    from core import agent_tools
    ctx = {'user_id': 'u', 'prompt_id': '42', 'agent_data': {}, 'helper_fun': MagicMock(),
           'user_prompt': 's-1', 'request_id_list': [], 'recent_file_id': {},
           'scheduler': MagicMock(), 'log_tool_execution': lambda f: f,
           'send_message_to_user1': MagicMock(), 'retrieve_json': lambda v: v,
           'strip_json_values': lambda v: v, 'save_conversation_db': MagicMock()}
    described = {n: d for n, d, _f in agent_tools.build_core_tool_closures(ctx)}
    assert described['request_resource'] == REQUEST_RESOURCE_DESCRIPTION
    assert 'configuration value' not in REQUEST_RESOURCE_DESCRIPTION
