"""Another machine's sign-in gets into a personal desktop only for an account
its owner knows, and only as that account (#52).

Measured 16 Dec 2026 on build #52 (Nunba 54f71b7f, HARTOS 628920369) at the
desktop's own network address: /api/social/auth/guest-register makes an
account for any device on the Wi-Fi, and with nothing but that account
/prompts answered 200 and /chat took a turn sent under someone else's id.  A
phone needs the owner's yes and is held to its own account (#111, #306); an
account anyone can make needed neither.

Now the gate takes a sign-in from another machine on a flat node only for the
owner, or for an account a phone they allowed is signed in as (owner
2026-11-23: "if there is another account allowed then treat as the user
trusted users for same machine to leverage the compute of local first"), and
holds it to its own user with the check that holds a phone.  A multi-user
server is unchanged: there a sign-in is the credential.

The gate, the tokens (auth.generate_jwt), the sign-up door and the consent
store are real; the app and the phone are test_device_access_gate's.
"""
import logging
from datetime import timedelta

import jwt as pyjwt
import pytest

from tests.unit.test_device_access_gate import (  # noqa: F401
    LAN, LOOPBACK, OWNER, Phone, _bearer, _desktop_env, desktop, pair)

from integrations.social import auth
from integrations.social.api import social_bp
from integrations.social.consent_service import ConsentService, device_scope
from integrations.social.models import UserConsent, db_session
from security.middleware import _apply_api_auth

ALLOWED, STRANGER = '40021', 'guest-77'
WAYS = ['json', 'query', 'header', 'form']


def _sign_in(account):
    """A sign-in as every sign-in door of this desktop mints it."""
    return _bearer(auth.generate_jwt(account, f'name-{account}'))


def _call(desktop, account, how=None, user=None, env=LAN):
    """/chat with ``account``'s sign-in, naming ``user`` in ``how``."""
    headers, sent = _sign_in(account), {}
    if how == 'json':
        sent['json'] = {'user_id': user, 'text': 'hi'}
    elif how == 'query':
        sent['query_string'] = {'user_id': user}
    elif how == 'form':
        sent['data'] = {'user_id': user, 'text': 'hi'}
    elif how == 'header':
        headers['X-User-Id'] = user
    return desktop.post('/chat', environ_base=env, headers=headers, **sent)


def _allowed_phone(user_id=ALLOWED):
    phone = Phone(user_id=user_id)
    pair(phone)
    return phone


# ── who is let in ───────────────────────────────────────────────────────

def test_an_account_the_owner_does_not_know_is_refused(desktop):
    r = _call(desktop, STRANGER, 'json', STRANGER)
    assert r.status_code == 403, r.get_json()
    assert r.get_json()['error'] == 'account_not_allowed'
    assert 'owner' in r.get_json()['message'], 'it says whose yes is missing'
    assert desktop.get('/chat', environ_base=LAN,
                       headers=_sign_in(STRANGER)).status_code == 403


def test_an_account_made_from_the_network_takes_no_turn(desktop):
    """The measured path: sign up at the open door, then chat."""
    desktop.application.register_blueprint(social_bp)
    made = desktop.post('/api/social/auth/guest-register', environ_base=LAN,
                        json={'guest_name': 'Someone on the Wi-Fi'})
    assert made.status_code in (200, 201), made.get_json()
    account, token = (made.get_json()['data']['user']['id'],
                      made.get_json()['data']['token'])
    for acting_as in (str(account), OWNER, 'someone-else'):
        r = desktop.post('/chat', environ_base=LAN, headers=_bearer(token),
                         json={'user_id': acting_as, 'text': 'hi'})
        assert r.status_code == 403, (acting_as, r.get_json())


def test_a_refused_account_still_reaches_the_social_routes(desktop):
    """Those routes judge their own callers; this rule is the gated ones'."""
    desktop.application.register_blueprint(social_bp)
    r = desktop.post('/api/social/auth/guest-register', environ_base=LAN,
                     headers=_sign_in(STRANGER), json={'guest_name': 'Guest'})
    assert r.status_code in (200, 201), r.get_json()


def test_the_owners_sign_in_is_let_in(desktop):
    r = _call(desktop, OWNER, 'json', OWNER)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()['auth'] == 'jwt'
    assert desktop.get('/chat', environ_base=LAN,
                       headers=_sign_in(OWNER)).status_code == 200


def test_an_account_a_phone_was_allowed_as_is_let_in(desktop):
    _allowed_phone()
    assert _call(desktop, ALLOWED, 'json', ALLOWED).status_code == 200


def test_it_is_refused_once_the_phone_is_taken_away(desktop):
    phone = _allowed_phone()
    with db_session() as db:
        ConsentService.revoke_consent(db, OWNER, 'device_access',
                                      scope=device_scope(phone.public_hex))
    assert _call(desktop, ALLOWED, 'json', ALLOWED).status_code == 403


def test_an_account_the_phone_moved_away_from_is_refused(desktop):
    """A grant is append-only: the phone's old row stays granted beside the
    new one, and only the newest says which account the phone is."""
    phone = _allowed_phone()
    with db_session() as db:
        # That Allow was an hour ago, its ask with it.  A grant moved back
        # alone is older than the ask it answered, which reopens the ask
        # (consent_service.answered_ask), and updated_at is set here because
        # its onupdate would otherwise stamp the ask as sent now.
        for row in db.query(UserConsent).filter_by(consent_type='device_access'):
            for when in ('created_at', 'updated_at', 'granted_at'):
                if getattr(row, when) is not None:
                    setattr(row, when, getattr(row, when) - timedelta(hours=1))
    moved = Phone(user_id='40099')
    moved.key, moved.public_hex = phone.key, phone.public_hex
    pair(moved)
    assert _call(desktop, '40099', 'json', '40099').status_code == 200
    assert _call(desktop, ALLOWED, 'json', ALLOWED).status_code == 403


def test_a_yes_from_someone_who_is_not_the_owner_does_not_count(desktop):
    pair(Phone(user_id=STRANGER), owner='someone-else')
    assert _call(desktop, STRANGER, 'json', STRANGER).status_code == 403


def test_an_ask_the_owner_has_not_answered_does_not_count(desktop):
    phone = Phone(user_id=STRANGER)
    claims = pyjwt.decode(phone.token(), options={'verify_signature': False})
    with db_session() as db:
        auth.file_device_access_ask(db, OWNER, phone.public_hex, claims)
    assert _call(desktop, STRANGER, 'json', STRANGER).status_code == 403


def test_a_desktop_nobody_owns_takes_no_sign_in_from_outside(desktop, monkeypatch):
    monkeypatch.delenv('HEVOLVE_OWNER_USER_ID')
    assert _call(desktop, OWNER, 'json', OWNER).status_code == 403


def test_it_is_refused_when_the_allowed_accounts_cannot_be_read(
        desktop, monkeypatch, caplog):
    """Refused, and the log gives the one true reason: the grants could not
    be read.  Not also "not this desktop's owner, nor an account they allowed
    a phone as", which sends whoever reads it after the wrong cause (review
    rv_52 N1)."""
    _allowed_phone()

    def broken(*_a, **_k):
        raise RuntimeError('database is locked')
    monkeypatch.setattr('integrations.social.models.db_session', broken)
    with caplog.at_level(logging.WARNING, logger='hevolve_social'):
        assert _call(desktop, ALLOWED, 'json', ALLOWED).status_code == 403
    said = [r.getMessage() for r in caplog.records
            if r.levelno >= logging.WARNING]
    assert any(ALLOWED in m and 'could not be read' in m for m in said), said
    assert not any('nor an account they allowed' in m for m in said), said


def test_it_is_refused_when_the_check_itself_cannot_run(desktop, monkeypatch,
                                                        caplog):
    """Refused and said, as the gate's other credential checks refuse what
    they cannot check: a 403, never a 500.  Measured 17 Dec: a Nunba test
    that stands integrations.social.auth in without this check got a 500."""
    _allowed_phone()

    def broken(_account):
        raise RuntimeError('the check is not there')
    monkeypatch.setattr(auth, 'account_allowed_on_this_desktop', broken)
    with caplog.at_level(logging.WARNING, logger='hevolve_security'):
        r = _call(desktop, ALLOWED, 'json', ALLOWED)
    assert r.status_code == 403, r.get_data(as_text=True)
    assert r.get_json()['error'] == 'account_not_allowed'
    assert any('could not be checked' in rec.getMessage()
               for rec in caplog.records
               if rec.levelno >= logging.WARNING), 'the log says why'


def test_a_turn_over_a2a_asks_the_same(desktop):
    """/a2a/ is open for discovery; running an agent there asks this gate as
    /chat does (A2AProtocolServer._admit_checks, as_path='/chat')."""
    hook = _apply_api_auth(desktop.application, register=False)
    with desktop.application.test_request_context(
            '/a2a/54_0/jsonrpc', method='POST', headers=_sign_in(STRANGER),
            json={'jsonrpc': '2.0', 'method': 'message/send'},
            environ_base=LAN):
        refused = hook(as_path='/chat')
    assert refused is not None and refused[1] == 403


# ── as its own user only ────────────────────────────────────────────────

@pytest.mark.parametrize('how', WAYS)
@pytest.mark.parametrize('account, someone_else', [(OWNER, ALLOWED),
                                                   (ALLOWED, OWNER)])
def test_a_sign_in_cannot_name_another_user(desktop, account, someone_else, how):
    _allowed_phone()
    r = _call(desktop, account, how, someone_else)
    assert r.status_code == 403, r.get_json()


@pytest.mark.parametrize('account', [OWNER, ALLOWED])
def test_a_json_body_must_carry_the_signed_in_user(desktop, account):
    """As for a phone (#51): no route's default user stands in for it."""
    _allowed_phone()
    r = desktop.post('/chat', environ_base=LAN, headers=_sign_in(account),
                     json={'text': 'hi'})
    assert r.status_code == 403, r.get_json()


@pytest.mark.parametrize('how', WAYS)
def test_a_sign_in_naming_its_own_user_is_let_in(desktop, how):
    _allowed_phone()
    assert _call(desktop, ALLOWED, how, ALLOWED).status_code == 200


# ── where the rule stops ────────────────────────────────────────────────

def test_a_local_tier_node_is_a_personal_desktop_too(desktop, monkeypatch):
    """Owner 2026-11-17: a node set to "local" counts as flat."""
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'local')
    assert _call(desktop, STRANGER, 'json', STRANGER).status_code == 403


def test_a_multi_user_server_takes_any_sign_in_as_before(desktop, monkeypatch):
    """Nunba docs/deployment/regional-jwt-migration.md: people sign in to a
    regional node from their own machines."""
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'regional')
    assert _call(desktop, STRANGER, 'json', STRANGER).status_code == 200


def test_this_machines_own_callers_are_not_asked(desktop):
    assert _call(desktop, STRANGER, 'json', STRANGER,
                 env=LOOPBACK).status_code == 200


# ── one check, not two (review of #147, 17 Dec "New 1") ─────────────────
# The sign-in and the phone are held by the same function,
# integrations.social.auth.refuse_another_user, which the Social routes
# import too; the gate keeps no copy of its own.

def test_a_sign_in_and_a_phone_are_refused_by_the_one_check(desktop, monkeypatch):
    phone = _allowed_phone()
    real, seen = auth.refuse_another_user, []

    def spy(token_user, who, logged_as, body_must_name_user=True):
        answer = real(token_user, who, logged_as, body_must_name_user)
        seen.append((who, token_user, answer and answer[1]))
        return answer
    monkeypatch.setattr(auth, 'refuse_another_user', spy)
    signed_in = _call(desktop, ALLOWED, 'query', OWNER)
    from_phone = desktop.get(f'/chat?user_id={OWNER}', environ_base=LAN,
                             headers=_bearer(phone.token()))
    assert signed_in.status_code == 403, signed_in.get_json()
    assert from_phone.status_code == 403, from_phone.get_json()
    assert 'This sign-in acts as its own user' in signed_in.get_json()['error']
    assert 'This phone acts as its own user' in from_phone.get_json()['error']
    assert seen == [('sign-in', ALLOWED, 403), ('phone', ALLOWED, 403)]


def test_the_gate_keeps_no_copy_of_the_check():
    import inspect
    import security.middleware as middleware
    source = inspect.getsource(middleware)
    assert 'def _refuse_another_user' not in source
    assert "request.form.getlist('user_id')" not in source
