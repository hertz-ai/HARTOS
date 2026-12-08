"""GET /api/agent-engine/guardrails answers the guardrail status as JSON.

security.hive_guardrails made COMPUTE_CAPS and WORLD_MODEL_BOUNDS read-only
views (types.MappingProxyType) in 3d4687942 (2026-03-14), and Flask's
jsonify cannot write a mappingproxy.  From then on the route raised
TypeError for every signed-in caller.  No page calls it, and Nunba's tests
called it signed out (401), so nothing showed it until Nunba's CI test
signed in (run 47710153497, task #345).

The route now answers plain copies.  The constants themselves stay
read-only views: tests/unit/test_hive_guardrails.py and
test_security_p0.py pin that.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

TOKEN = {'Authorization': 'Bearer t'}
REMOTE = {'REMOTE_ADDR': '203.0.113.7'}


@pytest.fixture
def client(monkeypatch):
    """The agent-engine routes over a fresh SQLite database, signed in as a
    plain person: the token lookup is the stubbed boundary."""
    from flask import Flask
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from integrations.agent_engine.api import agent_engine_bp
    from integrations.social.models import Base

    for var in ('TRUSTED_PROXY', 'NUNBA_CI', 'HEVOLVE_TRUST_KONG',
                'HEVOLVE_CLOUD_MODE'):
        monkeypatch.delenv(var, raising=False)
    eng = create_engine('sqlite://', connect_args={'check_same_thread': False},
                        poolclass=StaticPool)
    Base.metadata.create_all(eng)
    maker = sessionmaker(bind=eng)
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(agent_engine_bp)
    user = SimpleNamespace(id='u-1', role='flat', is_admin=False, is_banned=False)
    with patch('integrations.social.auth._get_user_from_token',
               side_effect=lambda token: (user, maker())):
        yield app.test_client()


def test_a_signed_in_caller_gets_the_guardrail_status(client):
    """FAILS BEFORE THE FIX: TypeError, Object of type mappingproxy is not
    JSON serializable."""
    from security.hive_guardrails import (
        COMPUTE_CAPS,
        CONSTITUTIONAL_RULES,
        WORLD_MODEL_BOUNDS,
        HiveCircuitBreaker,
    )

    r = client.get('/api/agent-engine/guardrails', headers=TOKEN,
                   environ_base=REMOTE)

    assert r.status_code == 200
    body = r.get_json()
    assert body['success'] is True
    assert body['compute_caps'] == dict(COMPUTE_CAPS)
    bounds = dict(WORLD_MODEL_BOUNDS)
    bounds['prohibited_skill_categories'] = list(bounds['prohibited_skill_categories'])
    assert body['world_model_bounds'] == bounds
    assert body['constitutional_rules_count'] == len(CONSTITUTIONAL_RULES)
    assert body['circuit_breaker'] == HiveCircuitBreaker.get_status()
