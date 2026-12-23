"""Social requests use the same owner-approved phone proof as the desktop gate."""
from unittest.mock import patch
from flask import Flask, g, jsonify
from .test_device_access_gate import (
    Phone, OWNER, LAN, _desktop_env, _allow, _bearer,
)
from integrations.social.auth import require_auth
from integrations.social.models import User, db_session


def client():
    app = Flask(__name__)
    app.testing = True
    # A Social route, the consent answers, and a route outside Social.
    for path in ('/api/social/test', '/api/social/consent/test', '/api/agent/test'):
        @app.route(path, methods=['GET', 'POST'], endpoint=path)
        @require_auth
        def who():
            return jsonify({'id': g.user_id})
    return app.test_client()


def owner_phone():
    phone = Phone(user_id=OWNER)
    with db_session() as db:
        db.add(User(id=OWNER, username='owner', email='owner@example.invalid', user_type='human'))
    return phone


def test_owner_approved_phone_can_use_social():
    phone = owner_phone()
    _allow(phone)
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}):
        response = client().get('/api/social/test', headers=_bearer(phone.token()), environ_base=LAN)
    assert response.status_code == 200
    assert response.json['id'] == OWNER


def test_unapproved_phone_gets_consent_pending():
    phone = owner_phone()
    with patch('integrations.social.consent_service._emit'):
        response = client().get('/api/social/test', headers=_bearer(phone.token()), environ_base=LAN)
    assert response.status_code == 403
    assert response.json['error'] == 'consent_pending'


def test_allowed_phone_cannot_claim_another_social_account():
    # A phone allowed as the owner that signs in as another account is not
    # the owner: the owner is asked to switch it (#306), and until then it
    # waits, as on the API gate.
    phone = owner_phone()
    _allow(phone)
    phone.user_id = 'someone-else'
    response = client().get('/api/social/test', headers=_bearer(phone.token()), environ_base=LAN)
    assert response.status_code == 403
    assert response.get_json()['error'] == 'consent_pending'
    assert response.get_json().get('reason') == 'switch'


def test_forged_signature_and_expired_proof_stay_unauthorized():
    phone = owner_phone()
    _allow(phone)
    for token in (phone.token(signer=Phone()), phone.token(exp_in=-60)):
        response = client().get('/api/social/test', headers=_bearer(token), environ_base=LAN)
        assert response.status_code == 401


def test_device_admission_is_desktop_only(monkeypatch):
    phone = owner_phone()
    _allow(phone)
    monkeypatch.delenv('NUNBA_BUNDLED')
    response = client().get('/api/social/test', headers=_bearer(phone.token()), environ_base=LAN)
    assert response.status_code == 401


def test_phone_cannot_override_user_in_body():
    phone = owner_phone()
    _allow(phone)
    response = client().post('/api/social/test', headers=_bearer(phone.token()),
                             json={'user_id': 'someone-else'}, environ_base=LAN)
    assert response.status_code == 403
    assert response.json['error'] == "user_id must be the token's user"


def test_social_post_need_not_name_the_user():
    # The phone's Social bodies (a location ping) carry no user_id.
    phone = owner_phone()
    _allow(phone)
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}):
        response = client().post('/api/social/test', headers=_bearer(phone.token()),
                                 json={'lat': 1.0, 'lon': 2.0}, environ_base=LAN)
    assert response.status_code == 200
    assert response.json['id'] == OWNER


def test_approved_phone_is_not_the_owner_outside_social():
    phone = owner_phone()
    _allow(phone)
    response = client().get('/api/agent/test', headers=_bearer(phone.token()), environ_base=LAN)
    assert response.status_code == 401


def test_approved_phone_cannot_answer_consent_asks():
    # Otherwise one allowed phone could allow another phone, or a feed.
    phone = owner_phone()
    _allow(phone)
    response = client().post('/api/social/consent/test', headers=_bearer(phone.token()),
                             json={}, environ_base=LAN)
    assert response.status_code == 401


def test_approved_phone_cannot_approve_a_payment():
    # Review of #147: an approved phone posting /api/agent/approval
    # {action: 'ap2_pay:<id>'} resolved to the owner and the payment went
    # through.  The approver lookup must not know the phone.
    from integrations.commerce.approvals import approver_from_request
    from integrations.social.auth import user_id_for_token
    phone = owner_phone()
    _allow(phone)
    app = Flask(__name__)
    with app.test_request_context('/api/agent/approval', method='POST',
                                  headers=_bearer(phone.token()), environ_base=LAN,
                                  json={'action': 'ap2_pay:x', 'decision': 'approve',
                                        'user_id': OWNER}):
        from flask import request
        assert user_id_for_token(phone.token()) is None
        assert approver_from_request(request) is None


def test_a_failing_device_check_is_401_not_500():
    phone = owner_phone()
    _allow(phone)
    with patch('integrations.social.auth.verify_device_jwt', side_effect=RuntimeError('db down')):
        response = client().get('/api/social/test', headers=_bearer(phone.token()), environ_base=LAN)
    assert response.status_code == 401


def test_revoked_phone_is_denied_without_a_new_ask():
    from integrations.social.consent_service import ConsentService, device_scope
    phone = owner_phone()
    _allow(phone)
    with db_session() as db:
        ConsentService.revoke_consent(db, OWNER, 'device_access', scope=device_scope(phone.public_hex))
    with patch('integrations.social.consent_service._emit') as emit:
        response = client().get('/api/social/test', headers=_bearer(phone.token()), environ_base=LAN)
    assert response.status_code == 403
    assert response.json['error'] == 'consent_denied'
    emit.assert_not_called()


def test_banned_owner_is_not_admitted_from_an_approved_phone():
    phone = owner_phone()
    _allow(phone)
    with db_session() as db:
        db.query(User).filter_by(id=OWNER).one().is_banned = True
    response = client().get('/api/social/test', headers=_bearer(phone.token()), environ_base=LAN)
    assert response.status_code == 401


def test_a_token_claiming_a_long_life_is_refused():
    # The apps mint 15-minute tokens; one that says it lives an hour is
    # refused, so a sniffed token stays useful for minutes only.
    phone = owner_phone()
    _allow(phone)
    response = client().get('/api/social/test', headers=_bearer(phone.token(exp_in=3600)),
                            environ_base=LAN)
    assert response.status_code == 401


def social_client():
    # The real Social blueprint, so the admin routes are the ones a phone reaches.
    from integrations.social.api import social_bp
    app = Flask(__name__)
    app.testing = True
    app.register_blueprint(social_bp)
    return app.test_client()


def admin_owner_phone():
    # Worst case: the desktop owner's row holds admin powers.
    phone = owner_phone()
    with db_session() as db:
        db.query(User).filter_by(id=OWNER).one().is_admin = True
        db.add(User(id='u-2', username='someone', email='u2@example.invalid', user_type='human'))
    _allow(phone)
    return phone


def test_approved_phone_cannot_use_the_owners_admin_routes():
    # Review of #147: with an admin owner row, the phone listed users,
    # read stats and banned u-2.  It acts as the owner, not as an admin.
    phone = admin_owner_phone()
    client = social_client()
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}):
        for method, path, body in (
                ('get', '/api/social/admin/users', None),
                ('get', '/api/social/admin/stats', None),
                ('patch', '/api/social/admin/users/u-2', {'is_banned': True}),
                ('post', '/api/social/admin/users/u-2/ban', {})):
            response = getattr(client, method)(path, headers=_bearer(phone.token()),
                                               json=body, environ_base=LAN)
            assert response.status_code == 403, path
            assert 'not available from a phone' in response.json['error'], path
    with db_session() as db:
        assert db.query(User).filter_by(id='u-2').one().is_banned is not True


def test_approved_phone_still_uses_social_as_the_owner():
    # The refusal is the privileged decorators only: an ordinary Social
    # route on the same real blueprint still answers the phone as the owner.
    phone = admin_owner_phone()
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}):
        response = social_client().get('/api/social/auth/me', headers=_bearer(phone.token()),
                                       environ_base=LAN)
    assert response.status_code == 200
    assert response.json['data']['id'] == OWNER


def test_the_desktops_own_admin_session_keeps_admin_routes():
    # Only a phone's device token is refused: the owner signed in on the
    # desktop with a social token still reaches the admin routes.
    from integrations.social.auth import generate_jwt
    admin_owner_phone()
    token = generate_jwt(OWNER, 'owner')
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}):
        response = social_client().get('/api/social/admin/users',
                                       headers=_bearer(token), environ_base=LAN)
    assert response.status_code == 200



def test_approved_phone_cannot_run_agent_sync():
    # Review of #147, 12 Dec: main moved Agent Sync to @require_node_config,
    # which lets any account that may configure this node through.  The
    # owner's phone is admitted as the owner, so it must be refused there too.
    phone = admin_owner_phone()
    client = social_client()
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}), \
            patch('integrations.social.agent_bridge.sync_trained_agents') as sync:
        for path in ('/api/social/admin/sync-agents', '/api/social/admin/agents/sync'):
            response = client.post(path, headers=_bearer(phone.token()), json={},
                                   environ_base=LAN)
            assert response.status_code == 403, path
            assert 'not available from a phone' in response.json['error'], path
    sync.assert_not_called()


def test_the_desktop_still_runs_agent_sync():
    from integrations.social.auth import generate_jwt
    admin_owner_phone()
    token = generate_jwt(OWNER, 'owner')
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}), \
            patch('integrations.social.agent_bridge.sync_trained_agents', return_value=3) as sync:
        response = social_client().post('/api/social/admin/sync-agents',
                                        headers=_bearer(token), json={}, environ_base=LAN)
    assert response.status_code == 200
    assert response.json['data'] == {'synced': 3}
    sync.assert_called_once()

# ── one rule with the API gate (review of #147, 29 Nov) ───────────────────
# The Social routes hold a phone with the gate's own checks
# (auth.refuse_another_user / device_verdict_refusal), not a copy.

def test_phone_cannot_name_another_user_in_the_query_of_a_real_social_route():
    phone = admin_owner_phone()
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}):
        response = social_client().get('/api/social/auth/me?user_id=u-2',
                                       headers=_bearer(phone.token()), environ_base=LAN)
    assert response.status_code == 403
    assert response.json['success'] is False
    assert 'acts as its own user' in response.json['error']


def test_phone_cannot_name_another_user_in_a_header_or_a_form():
    phone = owner_phone()
    _allow(phone)
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}):
        by_header = client().get('/api/social/test', environ_base=LAN,
                                 headers={**_bearer(phone.token()), 'X-User-Id': 'someone-else'})
        by_form = client().post('/api/social/test', environ_base=LAN,
                                headers=_bearer(phone.token()),
                                data={'user_id': 'someone-else'})
    for response in (by_header, by_form):
        assert response.status_code == 403
        assert response.json['success'] is False
        assert 'acts as its own user' in response.json['error']


def test_json_sent_under_another_content_type_is_held_too():
    # Social routes read JSON with get_json(force=True) (api_common._get_json).
    phone = owner_phone()
    _allow(phone)
    response = client().post('/api/social/test', environ_base=LAN,
                             headers={**_bearer(phone.token()), 'Content-Type': 'text/plain'},
                             data='{"user_id": "someone-else"}')
    assert response.status_code == 403
    assert response.json == {'success': False, 'error': "user_id must be the token's user"}


def test_naming_the_owner_is_fine():
    phone = owner_phone()
    _allow(phone)
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}):
        response = client().get(f'/api/social/test?user_id={OWNER}', environ_base=LAN,
                                headers=_bearer(phone.token()))
    assert response.status_code == 200
    assert response.json['id'] == OWNER


def test_a_grant_from_before_the_desktop_kept_the_account_gets_the_gates_words():
    # A grant with no ask on file (before #306) is asked again: the phone
    # is told so, as on the API gate, not the generic "waiting" words.
    from integrations.social.consent_service import ConsentService, device_scope
    phone = owner_phone()
    with db_session() as db:
        ConsentService.grant_consent(db, OWNER, 'device_access',
                                     scope=device_scope(phone.public_hex))
    with patch('integrations.social.consent_service._emit'), \
            patch('integrations.social.discovery.check_client_rate', return_value=True):
        response = client().get('/api/social/test', headers=_bearer(phone.token()),
                                environ_base=LAN)
    assert response.status_code == 403
    assert response.json['success'] is False
    assert response.json['error'] == 'consent_pending'
    assert response.json['reason'] == 'reallow'
    assert 'allow this phone again' in response.json['message']


def test_consent_refusals_on_social_say_success_false():
    phone = owner_phone()
    with patch('integrations.social.consent_service._emit'):
        response = client().get('/api/social/test', headers=_bearer(phone.token()),
                                environ_base=LAN)
    assert response.status_code == 403
    assert response.json['success'] is False


# ── the owner's platform powers stay at the desktop (owner's call, 2 Dec) ──
# Routes that check is_admin / is_moderator / the platform role inline use
# auth.holds_admin / holds_moderator / platform_role, which answer "no" for
# a request admitted as the owner's phone.

def _post_by_someone_else():
    from integrations.social.models import Post
    with db_session() as db:
        db.add(Post(id='post-u2', author_id='u-2', title='theirs', content='their post'))
    return 'post-u2'


def test_an_admin_owners_phone_cannot_edit_someone_elses_post():
    phone = admin_owner_phone()
    post_id = _post_by_someone_else()
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}):
        response = social_client().patch(f'/api/social/posts/{post_id}', json={'content': 'edited'},
                                          headers=_bearer(phone.token()), environ_base=LAN)
    assert response.status_code == 403
    from integrations.social.models import Post
    with db_session() as db:
        assert db.query(Post).filter_by(id=post_id).one().content == 'their post'


def test_the_admin_owner_on_the_desktop_still_can():
    from integrations.social.auth import generate_jwt
    admin_owner_phone()
    post_id = _post_by_someone_else()
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}):
        response = social_client().patch(f'/api/social/posts/{post_id}', json={'content': 'edited'},
                                          headers=_bearer(generate_jwt(OWNER, 'owner')), environ_base=LAN)
    assert response.status_code == 200


def test_the_helpers_answer_no_from_a_phone_only():
    from types import SimpleNamespace
    from integrations.social.auth import holds_admin, holds_moderator, platform_role
    boss = SimpleNamespace(is_admin=True, is_moderator=True, role='central')
    app = Flask(__name__)
    with app.test_request_context('/api/social/x'):
        assert holds_admin(boss) and holds_moderator(boss) and platform_role(boss) == 'central'
        g.token_scope = 'device'
        assert not holds_admin(boss) and not holds_moderator(boss)
        assert platform_role(boss) == 'flat'
    # Outside a request (a service called from a job): the user's own powers.
    assert holds_admin(boss) and platform_role(boss) == 'central'


def test_the_social_routes_hold_a_phone_with_the_gates_own_check():
    """review of #147, 17 Dec "New 1": one user-naming check, in auth.py,
    for the gate's phone, its sign-in and the Social routes' phone; on
    Social a body need not name a user (body_must_name_user=False)."""
    from integrations.social import auth
    phone = admin_owner_phone()
    real, seen = auth.refuse_another_user, []

    def spy(token_user, who, logged_as, body_must_name_user=True):
        seen.append((who, token_user, body_must_name_user))
        return real(token_user, who, logged_as, body_must_name_user)
    with patch.object(auth, 'refuse_another_user', spy), \
            patch('integrations.social.feature_flags.get_flags_for_tenant',
                  return_value={}):
        response = social_client().get('/api/social/auth/me?user_id=u-2',
                                       headers=_bearer(phone.token()),
                                       environ_base=LAN)
    assert response.status_code == 403
    assert response.json['success'] is False
    assert seen == [('phone', OWNER, False)]


# Review of #147, 22 Dec: these read the user row directly, so the phone of
# an owner who is an admin still had the owner's admin powers there.

def _ask(app_client, method, path, headers, body=None):
    with patch('integrations.social.feature_flags.get_flags_for_tenant', return_value={}):
        return getattr(app_client, method)(path, headers=headers, json=body, environ_base=LAN)


def _desktop_admin():
    from integrations.social.auth import generate_jwt
    return _bearer(generate_jwt(OWNER, 'owner'))


def test_an_admin_owners_phone_cannot_erase_or_export_someone_else():
    phone = admin_owner_phone()
    for method, path in (('delete', '/api/social/users/u-2/data'),
                         ('get', '/api/social/users/u-2/data/export')):
        response = _ask(social_client(), method, path, _bearer(phone.token()))
        assert response.status_code == 403, path
    with db_session() as db:
        row = db.query(User).filter_by(id='u-2').one()
        assert (row.username, row.email) == ('someone', 'u2@example.invalid')
    # At the desktop the admin still can.
    assert _ask(social_client(), 'get', '/api/social/users/u-2/data/export',
                _desktop_admin()).status_code == 200


def _blueprint_client(bp):
    app = Flask(__name__)
    app.testing = True
    app.register_blueprint(bp)
    return app.test_client()


def test_an_admin_owners_phone_has_no_say_in_someone_elses_pledge():
    from integrations.social.api_tracker import tracker_bp
    from integrations.social.models import ComputeEscrow
    phone = admin_owner_phone()
    with db_session() as db:
        pledge = ComputeEscrow(debtor_node_id='n', creditor_node_id='u-2', request_id='r-1',
                               task_type='t', spark_amount=1, pledge_type='money', status='pending')
        db.add(pledge)
        db.flush()
        path = f'/api/social/tracker/pledges/{pledge.id}/verify'
    app_client = _blueprint_client(tracker_bp)
    assert _ask(app_client, 'post', path, _bearer(phone.token()), {}).status_code == 403
    # 400: past the access check, refused for the pledge's type.
    assert _ask(app_client, 'post', path, _desktop_admin(), {}).status_code == 400


def test_an_admin_owners_phone_cannot_steer_someone_elses_agent():
    # Review of #188: may_steer refused it, and no test here held that.
    from integrations.social.api_dashboard import dashboard_bp
    from integrations.social.models import AgentGoal
    phone = admin_owner_phone()
    with db_session() as db:
        goal = AgentGoal(goal_type='marketing', title='theirs', status='active',
                         owner_id='u-2', created_by='u-2')
        db.add(goal)
        db.flush()
        goal_id = str(goal.id)
    app_client = _blueprint_client(dashboard_bp)
    path = f'/api/social/dashboard/agents/{goal_id}/'
    for verb in ('pause', 'resume', 'cancel', 'inject'):
        response = _ask(app_client, 'post', path + verb, _bearer(phone.token()),
                        {'instruction': 'stop'})
        assert response.status_code == 403, verb
        assert response.json['data']['forbidden'] is True, verb
    with db_session() as db:
        assert db.query(AgentGoal).filter_by(id=goal_id).one().status == 'active'
    # At the desktop the admin still can.
    assert _ask(app_client, 'post', path + 'pause', _desktop_admin(), {}).status_code == 200


def test_a_central_role_without_the_flag_is_an_admin_except_from_a_phone():
    from types import SimpleNamespace
    from integrations.social.auth import holds_admin, holds_central_role
    central = SimpleNamespace(is_admin=False, role='central')
    with Flask(__name__).test_request_context('/api/social/x'):
        assert holds_admin(central)
        g.token_scope = 'device'
        assert not holds_admin(central)
        # Read over other people's rows (voting_rules.is_steward): no phone exception.
        assert holds_central_role(central)


def test_a_central_owners_phone_sees_only_its_own_compute_nodes():
    from integrations.social.api_audit import audit_bp
    phone = admin_owner_phone()
    with db_session() as db:
        db.query(User).filter_by(id=OWNER).one().role = 'central'
    nodes = [{'owner_id': OWNER}, {'owner_id': 'u-2'}]
    app_client = _blueprint_client(audit_bp)
    path = next(str(r) for r in app_client.application.url_map.iter_rules()
                if str(r).endswith('/compute/nodes'))
    with patch('integrations.distributed_agent.host_registry.RegionalHostRegistry') as registry:
        registry.return_value.get_all_hosts.return_value = nodes
        from_phone = _ask(app_client, 'get', path, _bearer(phone.token()))
        at_desktop = _ask(app_client, 'get', path, _desktop_admin())
    assert from_phone.json['data'] == nodes[:1]
    assert at_desktop.json['data'] == nodes


def test_a_phone_with_a_fast_clock_is_told_so():
    # Its 15-minute token is dated too far ahead: a bare 401 did not say why.
    phone = owner_phone()
    _allow(phone)
    with patch('tests.unit.test_device_access_gate.time') as clock:
        import time
        clock.time.return_value = time.time() + 10 * 60
        token = phone.token()
    response = client().get('/api/social/test', headers=_bearer(token), environ_base=LAN)
    assert response.status_code == 403
    assert response.json['error'] == 'clock_ahead'
    assert 'clock' in response.json['message']
