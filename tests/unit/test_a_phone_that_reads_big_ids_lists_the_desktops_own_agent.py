"""A phone that reads agent ids as 64-bit numbers lists the desktop's own agent, once (#346).

Owner 2026-12-06: "we can select the agent friom desktop once we show biug ids isn;t" ("Tonight").
The tablet listed central's copy of the speech agent (355) and not the desktop's own agent
(95568353503): the device list keeps only ids a 32-bit int holds (review of 07a6d6307, F1), so the
two ids kept two flow ledgers.

* The phone says it in its HELLO: a flat, signed top-level "prompt_id_bits": 64 (the phone signs
  flat JSON only, PeerLinkWireFormat.buildHello).  The link keeps it with the rest of what the
  peer said it can do (link.capabilities).  Exactly 64 counts; anything else is today's phone.
* The list finds the link by the key the gate verified for the request (g.device_public_key ->
  consent_service.device_fingerprint, the link's peer_id), so a call over the LAN with the
  device token reads it as a call over the link does.  Never from the request itself.
* One card per agent: sync records the central id it got back for a desktop agent (push_recipe's
  own cache entry), and every list a reader of big ids gets (the page's /prompts and
  /prompts/public, a 64-bit phone's) leaves out the row whose id is a listed agent's recorded
  central id.  Nothing is matched by name.  Owner 12-06 ~21:00 IST: "agent id that is minted in
  central is a primary key but the one in local is some numbers so hopefully while we sync to
  cloud the duplication logic is handled in canonical places".
* A phone gets only ids it can hold: a 64-bit phone up to a Long, today's phone up to a 32-bit
  int, and neither an agent saved under a UUID (review of the first draft, F1: one such id
  fails the whole list on a Long reader, as a desktop id did on today's phones).
"""
import os
import time

os.environ['HEVOLVE_DB_PATH'] = ':memory:'   # as the device-link tests set it, before models

import pytest

from core import recipe_sync
from security.node_integrity import canonical_payload
from tests.unit.test_an_avatar_gets_its_idle_face import (
    _ENTRY,
    _listing,
    _prompts_client,
)
from tests.unit.test_device_access_gate import Phone, pair
from tests.unit.test_peer_link_device_links import (  # noqa: F401  (_desktop is autouse)
    OWNER,
    _accept,
    _desktop,
    _install_real_verifier,
)

DESKTOP_ID = '95568353503'   # the speech agent made on the desktop
CENTRAL_COPY = 355           # central's row for it (int, as central's list gives it)
UUID_ID = 'c38e8b7c-ccbc-4127-a0a4-7604f69f9203'   # an agent this desktop saved under a UUID
AGENT = {'name': 'Speech Buddy', 'goal': 'g', 'status': 'completed'}


def _hello(phone, **extra):
    """The phone's HELLO (PeerLinkHandshake.buildHelloMessage) with its device token, plus any
    flat field, signed over canonical_payload as the phone signs it."""
    hello = {
        'type': 'hello',
        'node_id': phone.public_hex[:16],
        'ed25519_public': phone.public_hex,
        'x25519_public': 'cd' * 32,
        'trust_requested': 'same_user',
        'protocol_version': 1,
        'timestamp': int(time.time()),
        'device_token': phone.token(),
        **extra,
    }
    hello['signature'] = phone.key.sign(canonical_payload(hello, exclude=('signature',))).hex()
    return hello


def _linked_phone(**extra):
    phone = Phone(user_id='40021', username='Tablet')
    pair(phone, OWNER)
    _install_real_verifier()
    link = _accept(_hello(phone, **extra))
    assert link is not None and link.is_connected
    return phone, link


class _Answer:
    status_code = 200


@pytest.fixture
def push_cache(tmp_path, monkeypatch):
    """The push cache in a temp file, and the parent answering every push 2xx: push_recipe runs
    for real up to the wire (its bundle is a stand-in, its checksum per id)."""
    from core import http_pool
    path = tmp_path / 'recipe_sync_state.json'
    monkeypatch.setattr(recipe_sync, '_PUSH_CACHE_FILE', str(path))
    monkeypatch.setattr(recipe_sync, 'build_envelope', lambda d, pid, *a, **k: {
        'checksum': f'files-of-{pid}', 'files': [], 'uploaded_at': 't'})
    monkeypatch.setattr(recipe_sync, 'rekey_envelope',
                        lambda env, as_id: {**env, 'checksum': f"{env['checksum']}-as-{as_id}"})
    monkeypatch.setattr(http_pool, 'pooled_post', lambda *a, **k: _Answer())
    return path


def _recorded(prompt_id, central_id):
    """Agent ``prompt_id`` was sent to central as row ``central_id`` and settled there: the two
    calls sync_agent_to_parent makes (push_recipe under that id, then note_settled)."""
    assert recipe_sync.push_recipe('unused', prompt_id, central_url='https://hub.test',
                                   bearer='login', force=True, as_prompt_id=central_id)
    recipe_sync.note_settled(prompt_id)


def _phone_list(monkeypatch, phone_key, agents, central_rows=(), query=''):
    import flask
    _listing(monkeypatch, agents)

    def merge(prompts, url):
        prompts.extend(dict(row) for row in central_rows)

    client = _prompts_client(merge, central='https://central.test')

    def as_device():
        flask.g.auth_source = 'device'
        flask.g.device_public_key = phone_key
    client.application.before_request(as_device)
    resp = client.get('/prompts?user_id=u1' + query, headers={'X-Prompt-Id-Bits': '64'})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return [str(p['prompt_id']) for p in resp.get_json()]


# -- the link ---------------------------------------------------------------------------------


def test_the_link_keeps_the_phones_signed_word_that_it_reads_big_ids():
    _phone, link = _linked_phone(prompt_id_bits=64)
    assert link.capabilities.get('prompt_id_bits') == 64


@pytest.mark.parametrize('said', [32, '64', 128, None])
def test_only_exactly_64_is_kept(said):
    extra = {} if said is None else {'prompt_id_bits': said}
    _phone, link = _linked_phone(**extra)
    assert (link.capabilities or {}).get('prompt_id_bits') != 64


# -- the phone's list -------------------------------------------------------------------------


def test_a_phone_that_reads_big_ids_lists_the_desktops_own_agent_and_not_its_central_copy(
        monkeypatch, push_cache):
    """The live case: the desktop's 95568353503 is listed, and central's 355 (its recorded copy)
    is not, so the tablet and the desktop share one agent and one flow ledger.  The test client
    calls from 127.0.0.1, not through the link's adapter: the key finds the link."""
    phone, _link = _linked_phone(prompt_id_bits=64)
    _recorded(DESKTOP_ID, CENTRAL_COPY)
    got = _phone_list(monkeypatch, phone.public_hex, [(DESKTOP_ID, AGENT), (UUID_ID, AGENT)],
                      central_rows=[{'prompt_id': CENTRAL_COPY, 'name': 'Speech Buddy'}])
    assert got == [DESKTOP_ID]


@pytest.mark.parametrize('said', [{'prompt_id_bits': 64}, {}])
def test_an_agent_saved_under_a_uuid_is_on_no_phones_list(monkeypatch, push_cache, said):
    """A Long reader parses every prompt_id of the list: one id that is no number fails it all."""
    phone, _link = _linked_phone(**said)
    got = _phone_list(monkeypatch, phone.public_hex, [(UUID_ID, AGENT), ('42', AGENT)])
    assert got == ['42']


def test_a_phone_that_says_nothing_keeps_todays_list(monkeypatch, push_cache):
    phone, _link = _linked_phone()
    _recorded(DESKTOP_ID, CENTRAL_COPY)
    got = _phone_list(monkeypatch, phone.public_hex, [(DESKTOP_ID, AGENT)],
                      central_rows=[{'prompt_id': CENTRAL_COPY, 'name': 'Speech Buddy'}])
    assert got == [str(CENTRAL_COPY)]
    assert all(0 < int(pid) <= 2147483647 for pid in got)


def test_a_word_in_the_request_itself_is_not_read(monkeypatch, push_cache):
    """The header and the query both say 64 (_phone_list sends the header); the link does not."""
    phone, _link = _linked_phone()
    got = _phone_list(monkeypatch, phone.public_hex, [(DESKTOP_ID, AGENT)],
                      query='&prompt_id_bits=64')
    assert got == []


def test_a_link_lookup_that_fails_keeps_todays_list(monkeypatch, push_cache):
    from core.peer_link import link_manager
    phone, _link = _linked_phone(prompt_id_bits=64)

    def broken():
        raise RuntimeError('no link manager')
    monkeypatch.setattr(link_manager, 'get_link_manager', broken)
    got = _phone_list(monkeypatch, phone.public_hex, [(DESKTOP_ID, AGENT), ('42', AGENT)])
    assert got == ['42']


def test_a_desktop_id_inside_centrals_range_stays_listed(monkeypatch, push_cache):
    """About 2% of desktop ids fall in central's range (1015336490, 1118010940, 1434681185 on
    this desktop): with no central copy recorded, such an agent is still listed."""
    phone, _link = _linked_phone(prompt_id_bits=64)
    got = _phone_list(monkeypatch, phone.public_hex, [('1434681185', AGENT)],
                      central_rows=[{'prompt_id': 347, 'name': 'Speech Buddy'}])
    assert sorted(got) == ['1434681185', '347']


def test_an_unsynced_agent_and_a_central_agent_of_the_same_name_keep_both_cards(
        monkeypatch, push_cache):
    """Nothing is matched by name: an agent that never reached central (local-only, a failed
    sync) has no recorded copy, so a different central agent with its name stays listed."""
    phone, _link = _linked_phone(prompt_id_bits=64)
    got = _phone_list(monkeypatch, phone.public_hex, [(DESKTOP_ID, AGENT)],
                      central_rows=[{'prompt_id': 347, 'name': 'Speech Buddy'}])
    assert sorted(got) == ['347', DESKTOP_ID]


def test_centrals_integer_id_and_the_listed_string_are_one_id(monkeypatch, push_cache):
    phone, _link = _linked_phone(prompt_id_bits=64)
    _recorded(DESKTOP_ID, 347)
    got = _phone_list(monkeypatch, phone.public_hex, [(DESKTOP_ID, AGENT), ('347', AGENT)])
    assert got == [DESKTOP_ID]


def test_an_agent_central_numbers_itself_is_not_its_own_copy(monkeypatch, push_cache):
    """An agent built here under central's id (row 82) records 82 as its central id: it stays."""
    phone, _link = _linked_phone(prompt_id_bits=64)
    _recorded('82', 82)
    got = _phone_list(monkeypatch, phone.public_hex, [('82', AGENT)])
    assert got == ['82']


def test_the_big_id_list_still_gets_each_portrait_as_the_links_cloud_url(monkeypatch, push_cache):
    import flask

    from core import port_registry, teacher_avatar
    from tests.unit.test_an_avatar_gets_its_idle_face import idle
    phone, _link = _linked_phone(prompt_id_bits=64)
    face = {**AGENT, 'teacher_avatar_id': 7, 'image_url': ''}
    _listing(monkeypatch, [(DESKTOP_ID, face)])
    monkeypatch.setattr(port_registry, 'get_advertisable_base_url', lambda: '')
    monkeypatch.setattr(idle, 'with_idle_face', lambda fillers, *a, **k: list(fillers))
    monkeypatch.setattr(teacher_avatar, 'lookup_avatar',
                        lambda aid, *a, **k: {'image_url': '/uploads/avatars/e.jpg'})
    client = _prompts_client(lambda prompts, url: None, central='https://central.test')

    def as_device():
        flask.g.auth_source = 'device'
        flask.g.device_public_key = phone.public_hex
    client.application.before_request(as_device)
    rows = client.get('/prompts?user_id=u1').get_json()
    cloud = 'https://azurekong.hertzai.com/uploads/avatars/e.jpg'
    assert [(r['prompt_id'], r['image_url'], r['teacher_image_url']) for r in rows] == [
        (DESKTOP_ID, cloud, cloud)]


# -- the page's lists -------------------------------------------------------------------------


def _central(rows):
    def merge(prompts, url):
        prompts.extend(dict(row) for row in rows)
    return merge


def _page_list(monkeypatch, agents, central_rows=()):
    """The page's own call (no device): GET /prompts from its shipping source."""
    _listing(monkeypatch, agents)
    client = _prompts_client(_central(central_rows), central='https://central.test')
    resp = client.get('/prompts?user_id=u1')
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return [str(p['prompt_id']) for p in resp.get_json()]


def _catalogue(monkeypatch, agents, central_rows=()):
    """GET /prompts/public from its shipping source, lifted by AST as _prompts_client lifts
    get_prompts (hart_intelligence_entry cannot be imported in a unit test)."""
    import ast

    import flask
    _listing(monkeypatch, agents)
    with open(_ENTRY, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    nodes = [n for n in tree.body
             if isinstance(n, ast.FunctionDef) and n.name == 'get_public_prompts']
    assert len(nodes) == 1
    app = flask.Flask('catalogue_listing_test')
    ns = {'app': app, 'jsonify': flask.jsonify, 'os': os, 'PROMPTS_DIR': 'unused',
          'CENTRAL_DB_URL': 'https://central.test',
          '_merge_prompts_with_cloud': _central(central_rows)}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), _ENTRY, 'exec'), ns)
    resp = app.test_client().get('/prompts/public')
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return [str(p['prompt_id']) for p in resp.get_json()]


def test_the_page_lists_the_desktops_agent_once(monkeypatch, push_cache):
    """The owner's case (12-06): the page listed the speech agent as 95568353503 (made here) and
    again as 355 (central's row for it, which this desktop had also pulled as a copy of its
    own).  With the sync's record it is listed once, under the desktop's own id."""
    _recorded(DESKTOP_ID, CENTRAL_COPY)
    got = _page_list(monkeypatch, [(DESKTOP_ID, AGENT), (str(CENTRAL_COPY), AGENT)],
                     central_rows=[{'prompt_id': CENTRAL_COPY, 'name': 'Speech Buddy'}])
    assert got == [DESKTOP_ID]


def test_the_page_keeps_both_cards_while_no_copy_is_recorded(monkeypatch, push_cache):
    """Until a push records the central id (the boot resend does it once), both stay listed:
    nothing is hidden on a guess."""
    got = _page_list(monkeypatch, [(DESKTOP_ID, AGENT)],
                     central_rows=[{'prompt_id': CENTRAL_COPY, 'name': 'Speech Buddy'}])
    assert sorted(got) == [str(CENTRAL_COPY), DESKTOP_ID]


def test_the_public_catalogue_lists_the_desktops_agent_once(monkeypatch, push_cache):
    _recorded(DESKTOP_ID, CENTRAL_COPY)
    got = _catalogue(monkeypatch, [(DESKTOP_ID, AGENT), ('42', AGENT)],
                     central_rows=[{'prompt_id': CENTRAL_COPY, 'name': 'Speech Buddy'}])
    assert got == [DESKTOP_ID, '42']


# -- the record sync keeps ---------------------------------------------------------------------


def test_sync_records_the_central_id_it_got_back(monkeypatch, push_cache, tmp_path):
    """sync_agent_to_parent gets central's row for a desktop agent (list_agent_on_central) and
    pushes the bundle under it; the push's own cache entry keeps that id (it was thrown away)."""
    from integrations.social import sync_engine
    monkeypatch.setattr('integrations.agent_engine.marketing_tools.is_local_only', lambda t: False)
    monkeypatch.setattr('core.prompt_files.agent_account', lambda rec: 'u1')
    monkeypatch.setattr(sync_engine, 'recipe_sync_route', lambda creator: ('https://hub.test', 'login'))
    monkeypatch.setattr(sync_engine, 'central_login_for', lambda creator, url: 'list-login')
    monkeypatch.setattr(sync_engine, 'list_agent_on_central', lambda rec, who, login: CENTRAL_COPY)
    monkeypatch.setattr(sync_engine, 'mark_agent_ready_on_central', lambda cid, login: True)
    assert sync_engine.sync_agent_to_parent(str(tmp_path), DESKTOP_ID, dict(AGENT), force=True)
    assert recipe_sync.recorded_central_ids() == {DESKTOP_ID: str(CENTRAL_COPY)}


def _settled_before_ids_were_kept(*prompt_ids):
    """Each agent's last push was stored and settled, but kept no central id (pushes before
    #346 kept none)."""
    recipe_sync._store_push_cache({
        pid: {'checksum': 'x', 'source_checksum': f'files-of-{pid}', 'settled': True}
        for pid in prompt_ids})


def test_the_boot_resend_sends_a_settled_agent_once_to_record_its_copy(
        monkeypatch, push_cache):
    """Agents settled before the record was kept (this desktop: 10 desktop ids, the speech agent
    among them) are sent once more by the boot resend (resend_unsettled_agents), which records
    their central id; then they are settled as before.  An agent central numbers itself is sent
    once too: settled means stored, listed and its central id kept
    (recipe_sync.settled_since_last_push), one rule for every caller."""
    from core import flow_recipe_optimizer, prompt_files
    from integrations.social import sync_engine
    finished = {**AGENT, 'flows': [{'flow_name': 'one'}]}
    monkeypatch.setattr(prompt_files, 'local_agent_prompts',
                        lambda d: [(DESKTOP_ID, finished), ('82', finished)])
    monkeypatch.setattr(prompt_files, 'agent_account', lambda rec: 'u1')
    monkeypatch.setattr(flow_recipe_optimizer, 'recipe_exists', lambda pid, flow, d: True)
    sent = []
    monkeypatch.setattr(sync_engine, 'sync_agent_to_parent',
                        lambda d, pid, rec, force=False: sent.append((pid, force)) or True)
    _settled_before_ids_were_kept(DESKTOP_ID, '82')
    sync_engine.resend_unsettled_agents('unused', 'u1')
    assert sent == [(DESKTOP_ID, True), ('82', True)]
    _recorded(DESKTOP_ID, CENTRAL_COPY)
    _recorded('82', 82)
    sent.clear()
    sync_engine.resend_unsettled_agents('unused', 'u1')
    assert sent == []


def test_an_agent_settled_before_its_id_was_kept_is_not_settled(push_cache):
    """Settled is: the files are the bundle last stored, that push settled on the parent, and it
    kept the id the parent knows the agent by.  Without the id the agent is sent again."""
    _settled_before_ids_were_kept(DESKTOP_ID)
    assert recipe_sync.settled_since_last_push('unused', DESKTOP_ID) is False
    _recorded(DESKTOP_ID, CENTRAL_COPY)
    assert recipe_sync.settled_since_last_push('unused', DESKTOP_ID) is True


def test_a_finish_sends_an_agent_settled_before_its_id_was_kept(monkeypatch, push_cache, tmp_path):
    """CREATE's finish (sync_agent_to_parent, force=False) and the boot resend ask the same
    rule, so a finish sends such an agent too and its central id is kept."""
    from integrations.social import sync_engine
    monkeypatch.setattr('integrations.agent_engine.marketing_tools.is_local_only', lambda t: False)
    monkeypatch.setattr('core.prompt_files.agent_account', lambda rec: 'u1')
    monkeypatch.setattr(sync_engine, 'recipe_sync_route', lambda creator: ('https://hub.test', 'login'))
    monkeypatch.setattr(sync_engine, 'central_login_for', lambda creator, url: 'list-login')
    monkeypatch.setattr(sync_engine, 'list_agent_on_central', lambda rec, who, login: CENTRAL_COPY)
    monkeypatch.setattr(sync_engine, 'mark_agent_ready_on_central', lambda cid, login: True)
    _settled_before_ids_were_kept(DESKTOP_ID)
    assert sync_engine.sync_agent_to_parent(str(tmp_path), DESKTOP_ID, dict(AGENT))
    assert recipe_sync.recorded_central_ids() == {DESKTOP_ID: str(CENTRAL_COPY)}
