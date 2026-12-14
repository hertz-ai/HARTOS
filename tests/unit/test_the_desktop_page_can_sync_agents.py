"""Agent Sync follows the Admin page's one node-configuration rule.

Owner, 2026-12-10 ~13:15 IST: clicking "Sync Agents" in the desktop's admin
shows "You don't have permission for that."  Measured that day: the page
offers Agent Sync at the device-config tier (Nunba MainRoute /admin/agents
RoleGuard minRole 'guest'; AdminLayout lists it with no minRole), while both
server routes, POST /api/social/admin/agents/sync and /admin/sync-agents,
were @require_admin (role 'central' or is_admin).  The accounts signed in on
the owner's desktop are role 'student', so every click was refused.

The first fix (85a17e750) gave the sync a rule of its own: this machine's
page passes, everyone else needs central.  Its review (rv_85a1, REJECTED)
found that the Admin page's device-config tier already has a rule:
admin_bp's gate (integrations/channels/admin/api.py), which decides the
channels, settings, identity and workflows tabs.  On central only the
operator (holds_central_role) passes it; on any other tier any signed-in
account does.  The two rules answered the same caller differently (a
signed-in person on another machine could change this desktop's channels
but not sync its agents; a token-less local process, or a DNS-rebinding
page, could sync but not touch the channels).  So the sync routes and the
admin gate now read ONE predicate, auth.may_configure_node, and the last
test below pins that the two doors answer every caller alike.

These drive the REAL social_bp and admin_bp, require_auth and the token
lookup against an in-memory database.  Only the recipe discovery is stood
in, at agent_bridge.sync_trained_agents.

    python -m pytest tests/unit/test_the_desktop_page_can_sync_agents.py -q -p no:cacheprovider
"""
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ['HEVOLVE_DB_PATH'] = ':memory:'

from flask import Flask  # noqa: E402

from integrations.channels.admin.api import admin_bp  # noqa: E402
from integrations.social.api import social_bp  # noqa: E402
from integrations.social.models import Base, User, db_session, get_engine  # noqa: E402
from integrations.social.rate_limiter import get_limiter  # noqa: E402

PATHS = ('/api/social/admin/agents/sync', '/api/social/admin/sync-agents')
ADMIN_PAGE_DOOR = '/api/admin/version'      # any admin_bp route: its gate runs first
DESKTOP_PAGE = {'REMOTE_ADDR': '127.0.0.1'}
SAME_ORIGIN = {'Origin': 'http://localhost:5000'}
ANOTHER_MACHINE = {'REMOTE_ADDR': '192.168.0.120'}
STUDENT = {'Authorization': 'Bearer t-student'}
CENTRAL = {'Authorization': 'Bearer t-central'}


@pytest.fixture
def client(monkeypatch):
    for name in ('TRUSTED_PROXY', 'HEVOLVE_TRUST_KONG', 'HEVOLVE_CLOUD_MODE',
                 'KONG_ADMIN_URL', 'NUNBA_CI', 'HARTOS_TRUSTED_ORIGINS',
                 'HEVOLVE_NODE_TIER'):
        monkeypatch.delenv(name, raising=False)
    get_limiter()._buckets.clear()
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(social_bp)
    app.register_blueprint(admin_bp)
    engine = get_engine()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with db_session() as db:
        # The role the owner's desktop accounts carry (a Hevolve account's).
        db.add(User(username='learner', display_name='Learner', user_type='human',
                    role='student', api_token='t-student'))
        db.add(User(username='steward', display_name='Steward', user_type='human',
                    role='central', api_token='t-central'))
    yield app.test_client()
    Base.metadata.drop_all(engine)
    get_limiter()._buckets.clear()


@pytest.fixture
def sync():
    with patch('integrations.social.agent_bridge.sync_trained_agents',
               return_value=3) as stood_in:
        yield stood_in


@pytest.mark.parametrize('path', PATHS)
def test_the_desktop_page_runs_the_sync_for_whoever_is_signed_in(client, sync, path):
    r = client.post(path, environ_base=DESKTOP_PAGE, headers={**STUDENT, **SAME_ORIGIN})
    assert r.status_code == 200, r.get_json()
    assert r.get_json() == {'success': True, 'data': {'synced': 3}}
    sync.assert_called_once_with()


@pytest.mark.parametrize('where', [DESKTOP_PAGE, ANOTHER_MACHINE],
                         ids=['this machine', 'another machine'])
def test_on_central_a_plain_account_is_refused(client, sync, monkeypatch, where):
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'central')
    r = client.post(PATHS[0], environ_base=where, headers={**STUDENT, **SAME_ORIGIN})
    assert r.status_code == 403, r.get_json()
    sync.assert_not_called()


def test_on_central_the_operator_runs_it(client, sync, monkeypatch):
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'central')
    r = client.post(PATHS[0], environ_base={'REMOTE_ADDR': '203.0.113.9'},
                    headers=CENTRAL)
    assert r.status_code == 200, r.get_json()
    sync.assert_called_once_with()


@pytest.mark.parametrize('where, headers', [
    (DESKTOP_PAGE, SAME_ORIGIN),                       # the page, signed out
    (DESKTOP_PAGE, {}),                                # a local process (curl, tray)
    (DESKTOP_PAGE, {'Host': 'evil.example:5000',       # a DNS-rebinding page (#47)
                    'Origin': 'http://evil.example:5000'}),
    (ANOTHER_MACHINE, {}),
], ids=['page signed out', 'local process', 'rebinding page', 'another machine'])
def test_no_sign_in_is_asked_to_sign_in_even_on_this_machine(client, sync, where, headers):
    r = client.post(PATHS[0], environ_base=where, headers=headers)
    assert r.status_code == 401, r.get_json()
    sync.assert_not_called()


@pytest.mark.parametrize('tier', ['flat', 'regional', 'central'])
@pytest.mark.parametrize('token', [STUDENT, CENTRAL, {}],
                         ids=['student', 'central', 'no token'])
@pytest.mark.parametrize('where', [DESKTOP_PAGE, ANOTHER_MACHINE],
                         ids=['this machine', 'another machine'])
def test_the_sync_and_the_admin_pages_answer_every_caller_alike(
        client, sync, monkeypatch, tier, token, where):
    """One rule for the device-config tier: whatever the Admin page's other
    tabs answer a caller, Agent Sync answers the same."""
    monkeypatch.setenv('HEVOLVE_NODE_TIER', tier)
    headers = {**token, **SAME_ORIGIN}
    admin_pages = client.get(ADMIN_PAGE_DOOR, environ_base=where, headers=headers)
    agent_sync = client.post(PATHS[0], environ_base=where, headers=headers)
    assert agent_sync.status_code == admin_pages.status_code, (
        agent_sync.get_json(), admin_pages.get_json())
