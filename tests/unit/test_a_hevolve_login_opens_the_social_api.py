"""Central's social API admits the hevolve.ai login, checked with Kong.

Measured 2026-12-07 on central's nginx log: every browser sign-in on
hevolve.ai (phone code or Google; the account store answered 200) that was
followed by a call to /api/social/* got 401 there.  Saturday 5 Dec, 19:09 to
19:12 IST: two phone-code and two Google sign-ins, each undone within 11 s,
because the site deletes its sign-in on any 401 (Hevolve
src/services/axiosFactory.js).  The site's token is the opaque Kong OAuth2
token the login returned.  Central /chat has admitted that token since
f5e4358e2 by asking Kong whose it is (auth.user_for_hevolve_token); the
social API's door (require_auth -> _get_user_from_token) never asked, so the
same person was signed in for chat and refused everywhere else.

These drive the REAL /api/social/auth/me route, require_auth,
_get_user_from_token and user_for_hevolve_token.  Kong's answer is stood in
at kong_identity.email_for_token (the network boundary), as the /chat gate's
tests do.
"""
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ['HEVOLVE_DB_PATH'] = ':memory:'

from flask import Flask  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from core.session_cache import TTLCache  # noqa: E402
import integrations.social.auth as auth  # noqa: E402
from integrations.social import kong_identity  # noqa: E402
from integrations.social.api import social_bp  # noqa: E402
from integrations.social.auth import generate_jwt, user_id_for_token  # noqa: E402
from integrations.social.models import Base, User, db_session, get_engine  # noqa: E402
from integrations.social.rate_limiter import get_limiter  # noqa: E402

OWNER = 'owner@example.com'
NEWCOMER = 'student@example.com'
TOKEN = 'kong-opaque-token-32-characters0'   # what the login hands the site


@pytest.fixture(autouse=True)
def _fresh_kong_answers():
    """Kong's kept answers and the lookup budgets are process-wide."""
    def fresh():
        for kept in vars(kong_identity).values():
            if isinstance(kept, TTLCache):
                kept.clear()
        getattr(kong_identity, '_paced_report', {}).update(logged_at=0.0, count=0)
        get_limiter()._buckets.clear()
    fresh()
    yield
    fresh()


@pytest.fixture
def client(monkeypatch):
    for name in ('KONG_ADMIN_URL', 'HEVOLVE_TRUST_KONG', 'HEVOLVE_CLOUD_MODE'):
        monkeypatch.delenv(name, raising=False)
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(social_bp)
    engine = get_engine()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with db_session() as db:
        db.add(User(username='owner', display_name='Owner', email=OWNER,
                    user_type='human', api_token='t-owner'))
    yield app.test_client()
    Base.metadata.drop_all(engine)


def _id_of(email):
    with db_session(commit=False) as db:
        user = db.query(User).filter(User.email == email).first()
        return str(user.id) if user else None


def _me(client, token):
    return client.get('/api/social/auth/me',
                      headers={'Authorization': f'Bearer {token}'})


def _kong_says(email):
    return patch.object(kong_identity, 'email_for_token', return_value=email)


def test_the_sites_login_opens_the_social_api_as_its_account(client):
    with _kong_says(OWNER) as asked:
        resp = _me(client, TOKEN)
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['data']['id'] == _id_of(OWNER)
    asked.assert_called_once_with(TOKEN)


def test_a_first_login_gets_its_account_as_link_hevolve_does(client):
    with _kong_says(NEWCOMER):
        resp = _me(client, TOKEN)
    assert resp.status_code == 200, resp.get_json()
    assert _id_of(NEWCOMER) is not None
    assert resp.get_json()['data']['id'] == _id_of(NEWCOMER)


def test_a_login_check_kong_could_not_answer_is_busy_not_a_sign_out(client):
    """Nothing is known about the token, so it is not refused: a 401 would
    make the site delete the person's sign-in (axiosFactory's handler)."""
    with patch.object(kong_identity, 'email_for_token',
                      side_effect=kong_identity.KongBusy(20)):
        resp = _me(client, TOKEN)
    assert resp.status_code == 503, (resp.status_code, resp.get_json())
    assert resp.headers.get('Retry-After') == '20'
    body = resp.get_json()
    assert body['code'] == kong_identity.KongBusy.code
    assert body['error'] == kong_identity.KongBusy(20).message == body['message']
    assert not body.get('needs_sign_in')


def test_two_first_requests_at_once_share_the_one_new_account(client):
    """The site sends its social calls together on load, so a first login's
    requests race to make its account: the one that loses reads back the
    account the winner made, never a 500."""
    real = auth.user_for_hevolve_token
    calls = []

    def loser_of_the_race(db, token, **kw):
        calls.append(token)
        if len(calls) == 1:
            with db_session() as other:   # the winning request, committed
                other.add(User(username='student', display_name='Student',
                               email=NEWCOMER, user_type='human',
                               api_token='t-student', is_verified=True))
            raise IntegrityError('INSERT INTO users', {},
                                 Exception('UNIQUE constraint failed: users.email'))
        return real(db, token, **kw)

    with _kong_says(NEWCOMER), \
            patch.object(auth, 'user_for_hevolve_token', loser_of_the_race):
        resp = _me(client, TOKEN)
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['data']['id'] == _id_of(NEWCOMER)
    assert len(calls) == 2


def test_every_bearer_door_names_the_same_account(client):
    """user_id_for_token is the public form of the one resolver, for callers
    that are not decorated routes: it answers what require_auth admits."""
    with client.application.app_context(), _kong_says(OWNER):
        assert user_id_for_token(TOKEN) == _id_of(OWNER)


# -- What was refused stays refused --

def test_a_token_kong_does_not_vouch_for_is_refused(client):
    with _kong_says(None):
        resp = _me(client, TOKEN)
    assert resp.status_code == 401
    assert resp.get_json()['needs_sign_in'] is True


def test_a_banned_account_is_refused(client):
    with db_session() as db:
        db.query(User).filter(User.email == OWNER).first().is_banned = True
    with _kong_says(OWNER):
        resp = _me(client, TOKEN)
    assert resp.status_code == 401


def test_a_password_account_holding_the_email_is_never_the_login(client):
    """/auth/register proves no email, so the login Kong proves for that
    email never runs as the account that registered it (review rv_e97b)."""
    from integrations.social.services import UserService
    victim = 'victim@example.com'
    with db_session() as db:
        UserService.register(db, 'mallory', 'Str0ng!Passw0rd', victim)
    with _kong_says(victim):
        resp = _me(client, TOKEN)
    assert resp.status_code == 401


def test_a_hartos_jwt_never_asks_kong(client):
    with _kong_says(OWNER) as asked:
        resp = _me(client, generate_jwt(_id_of(OWNER), 'owner'))
    assert resp.status_code == 200
    asked.assert_not_called()


def test_a_stored_api_token_never_asks_kong(client):
    with _kong_says(OWNER) as asked:
        resp = _me(client, 't-owner')
    assert resp.status_code == 200
    asked.assert_not_called()


def test_a_node_without_kong_asks_nobody(client):
    """A desktop sets no KONG_ADMIN_URL: no email can be proven there and
    Kong is never called (kong_identity._admin_url)."""
    with patch.object(kong_identity.requests, 'get') as get:
        resp = _me(client, TOKEN)
    assert resp.status_code == 401
    get.assert_not_called()
