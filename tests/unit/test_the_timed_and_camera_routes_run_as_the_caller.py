"""/time_agent, /visual_agent and /add_history act for the account the
caller's credential proves, never another user_id named in the body (#125).

Measured 12 Dec 2026 at the real gate on a node set to central: user A's
JWT naming user B in the body got 200 on all three, and each handler acted
as B (history written to B's memory, a timed or camera turn run as B).  The
rule is chat()'s, already shared by the phone paths through
_body_as_its_caller: the gate's verified user wins; a matched API key
names nobody, so its body stands.

The node's own scheduled run POSTs /time_agent for the person whose job it
is.  It sent no credential, so central (and any node with a key) answered
401 and the run never happened; it now carries the node's credential for
that person (dispatch._internal_auth_headers, role 'user').

These drive the REAL routes behind the REAL gate, central tier; only the
work behind each route (the turn, the memory) is replaced by a recorder.
"""
import os
import sys
import tempfile

os.environ['HEVOLVE_DB_PATH'] = ':memory:'
os.environ.setdefault('HEVOLVE_CACHE_DIR', tempfile.mkdtemp())

from types import SimpleNamespace  # noqa: E402
from unittest.mock import MagicMock, patch  # noqa: E402

import pytest  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from tests.unit.module_swap import swap_modules  # noqa: E402

OUTSIDE = {'REMOTE_ADDR': '172.21.0.2'}   # Kong's address on central
CALLER, OTHER = '1001', '2002'
NODE_KEY = 'node-key-for-tests'


@pytest.fixture(scope='module')
def hie():
    import hart_intelligence_entry  # noqa: TID251 -- the routes under test are on its app
    yield hart_intelligence_entry


@pytest.fixture(autouse=True)
def _central_env(monkeypatch):
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'central')
    for name in ('NUNBA_BUNDLED', 'HEVOLVE_API_KEY', 'HEVOLVE_REQUIRE_AUTH',
                 'TRUSTED_PROXY', 'NUNBA_CI', 'HEVOLVE_TRUST_KONG',
                 'HEVOLVE_CLOUD_MODE'):
        monkeypatch.delenv(name, raising=False)
    from integrations.social.models import Base, get_engine
    engine = get_engine()
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture
def seen(hie, monkeypatch):
    """Records the user id each route's work ran as."""
    ran = []
    monkeypatch.setattr(hie, 'time_based_execution',
                        lambda task, uid, pid, entry: ran.append(uid) or 'ok')
    monkeypatch.setattr(hie, 'visual_based_execution',
                        lambda task, uid, pid, holds_camera=True:
                        ran.append(uid) or 'ok')

    def memory_of(user_id):
        ran.append(user_id)
        return MagicMock()
    monkeypatch.setattr(hie, 'get_memory', memory_of)
    # The message classes are the memory's too: without langchain_classic
    # the entry binds them to None and /add_history answers 503 first.
    for name in ('HumanMessage', 'AIMessage'):
        monkeypatch.setattr(hie, name, SimpleNamespace)
    from integrations.vision import lightweight_backend
    monkeypatch.setattr(lightweight_backend, 'get_vision_backend',
                        lambda: SimpleNamespace(is_available=lambda: True))
    monkeypatch.setitem(hie.app.config, 'PROPAGATE_EXCEPTIONS', True)
    return ran


ROUTES = {
    '/time_agent': {'task_description': 'remind me', 'prompt_id': 344,
                    'request_from': 'Reuse'},
    '/visual_agent': {'task_description': 'look', 'prompt_id': 344,
                      'request_from': 'Reuse', 'mode': 'camera'},
    '/add_history': {'human_msg': 'hi', 'ai_msg': 'hello'},
}


def _post(hie, path, body, headers=None, address=OUTSIDE):
    secrets = {'security.secrets_manager': MagicMock(
        get_secret=lambda name: os.environ.get(name, ''))}
    with swap_modules(secrets), \
            patch.object(hie, '_cleanup_stale_agents', lambda: None):
        return hie.app.test_client().post(path, json=body, headers=headers or {},
                                          environ_base=address)


def _bearer(user_id):
    from integrations.social.auth import generate_jwt
    return {'Authorization': f'Bearer {generate_jwt(user_id, "u" + user_id)}'}


@pytest.mark.parametrize('path', sorted(ROUTES))
def test_a_login_naming_another_user_acts_as_itself(hie, seen, path):
    resp = _post(hie, path, {**ROUTES[path], 'user_id': OTHER},
                 headers=_bearer(CALLER))
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert seen == [int(CALLER)], f"{path} acted as the body's user_id"


@pytest.mark.parametrize('path', sorted(ROUTES))
def test_the_nodes_key_keeps_the_body_user(hie, seen, monkeypatch, path):
    """A matched API key names nobody: the node's own callers say whom."""
    monkeypatch.setenv('HEVOLVE_API_KEY', NODE_KEY)
    resp = _post(hie, path, {**ROUTES[path], 'user_id': OTHER},
                 headers={'X-API-Key': NODE_KEY})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert seen == [int(OTHER)]


@pytest.mark.parametrize('path', sorted(ROUTES))
def test_without_a_credential_nothing_runs(hie, seen, path):
    resp = _post(hie, path, {**ROUTES[path], 'user_id': OTHER})
    assert resp.status_code == 401
    assert seen == []


def test_a_scheduled_run_reaches_its_route_on_central(hie, seen, monkeypatch):
    """The scheduler's own POST for the job's person is admitted on central
    and runs as that person; it used to get 401 and raise."""
    from hartos import reuse_recipe

    def through_the_gate(url, data=None, headers=None, timeout=None):
        resp = hie.app.test_client().post(
            '/time_agent', data=data, headers=headers or {},
            environ_base={'REMOTE_ADDR': '127.0.0.1'})
        return SimpleNamespace(status_code=resp.status_code,
                               text=resp.get_data(as_text=True))

    monkeypatch.setattr(reuse_recipe, 'pooled_post', through_the_gate)
    monkeypatch.setattr(reuse_recipe, 'get_local_backend_url',
                        lambda: 'http://127.0.0.1:6777')
    secrets = {'security.secrets_manager': MagicMock(
        get_secret=lambda name: os.environ.get(name, ''))}
    with swap_modules(secrets), \
            patch.object(hie, '_cleanup_stale_agents', lambda: None):
        assert reuse_recipe.execute_python_file(
            'remind me', OTHER, 344, 0) == 'done'
    assert seen == [int(OTHER)]
