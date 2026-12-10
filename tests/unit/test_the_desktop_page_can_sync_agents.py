"""The desktop's own admin page can run Agent Sync; anyone else needs central.

Owner, 2026-12-10 ~13:15 IST: clicking "Sync Agents" in the desktop's admin
shows "You don't have permission for that."  Measured that day: the page
offers Agent Sync at the device-config tier (Nunba MainRoute /admin/agents
RoleGuard minRole 'guest'; AdminLayout lists it with no minRole), while both
server routes, POST /api/social/admin/agents/sync and /admin/sync-agents,
were @require_admin (role 'central' or is_admin).  The accounts signed in on
the owner's desktop are role 'student', so every click was refused.

The sync reads this node's own recipe files into this node's own social
database (agent_bridge.sync_trained_agents), the same thing the node already
does on its first request after boot.  So the person at the desktop may run
it from the desktop's own page; a caller on another machine, or a foreign
page open in a local browser, still needs the central role.

These drive the REAL social_bp routes, require_auth and the loopback rule
(core.auth_local).  Only the recipe discovery is stood in, at
agent_bridge.sync_trained_agents.

    python -m pytest tests/unit/test_the_desktop_page_can_sync_agents.py -q -p no:cacheprovider
"""
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ['HEVOLVE_DB_PATH'] = ':memory:'

from flask import Flask  # noqa: E402

from integrations.social.api import social_bp  # noqa: E402
from integrations.social.models import Base, User, db_session, get_engine  # noqa: E402
from integrations.social.rate_limiter import get_limiter  # noqa: E402

PATHS = ('/api/social/admin/agents/sync', '/api/social/admin/sync-agents')
DESKTOP_PAGE = {'REMOTE_ADDR': '127.0.0.1'}
SAME_ORIGIN = {'Origin': 'http://localhost:5000'}
STUDENT = {'Authorization': 'Bearer t-student'}
CENTRAL = {'Authorization': 'Bearer t-central'}


@pytest.fixture
def client(monkeypatch):
    for name in ('TRUSTED_PROXY', 'HEVOLVE_TRUST_KONG', 'HEVOLVE_CLOUD_MODE',
                 'KONG_ADMIN_URL', 'NUNBA_CI', 'HARTOS_TRUSTED_ORIGINS'):
        monkeypatch.delenv(name, raising=False)
    get_limiter()._buckets.clear()
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(social_bp)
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


def test_another_machine_needs_the_central_role(client, sync):
    r = client.post(PATHS[0], environ_base={'REMOTE_ADDR': '192.168.0.120'},
                    headers=STUDENT)
    assert r.status_code == 403
    sync.assert_not_called()


def test_a_foreign_page_in_a_local_browser_needs_the_central_role(client, sync):
    r = client.post(PATHS[0], environ_base=DESKTOP_PAGE,
                    headers={**STUDENT, 'Origin': 'https://evil.example'})
    assert r.status_code == 403
    sync.assert_not_called()


def test_a_proxy_on_this_machine_does_not_make_an_outside_caller_local(
        client, sync, monkeypatch):
    monkeypatch.setenv('TRUSTED_PROXY', '127.0.0.1')
    r = client.post(PATHS[0], environ_base=DESKTOP_PAGE,
                    headers={**STUDENT, 'X-Forwarded-For': '203.0.113.9'})
    assert r.status_code == 403
    sync.assert_not_called()


def test_another_machine_with_no_sign_in_is_asked_to_sign_in(client, sync):
    r = client.post(PATHS[0], environ_base={'REMOTE_ADDR': '203.0.113.9'})
    assert r.status_code == 401
    sync.assert_not_called()


def test_the_central_role_still_runs_it_from_anywhere(client, sync):
    r = client.post(PATHS[0], environ_base={'REMOTE_ADDR': '203.0.113.9'},
                    headers=CENTRAL)
    assert r.status_code == 200, r.get_json()
    sync.assert_called_once_with()
