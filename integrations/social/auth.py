"""
HevolveSocial - Authentication
JWT token generation, password hashing, and @require_auth decorator.
Uses security.jwt_manager for hardened token management.
"""
import hashlib
import hmac
import os
import sys
import stat
import secrets
import logging
import time
from functools import wraps

from flask import request, g, jsonify, has_app_context, has_request_context
from werkzeug.exceptions import RequestEntityTooLarge

try:
    import jwt as pyjwt
    HAS_JWT = True
except ImportError:
    HAS_JWT = False

logger = logging.getLogger('hevolve_social')

# Use hardened JWT manager when available
_jwt_manager = None

def _get_jwt_manager():
    global _jwt_manager
    if _jwt_manager is not None:
        return _jwt_manager
    if _jwt_manager is False:
        return None  # already tried and failed — don't log again
    try:
        from security.jwt_manager import JWTManager
        _jwt_manager = JWTManager()
        logger.info("Using hardened JWTManager")
        return _jwt_manager
    except Exception as e:
        logger.warning(f"JWTManager unavailable ({e}), using legacy JWT")
        _jwt_manager = False  # sentinel: don't retry
        return None

# Legacy fallback values - fail closed if not configured
SECRET_KEY = os.environ.get('SOCIAL_SECRET_KEY', '')
if not SECRET_KEY:
    # Auto-generate and persist so tokens survive restarts.
    # Stored next to the database file (writable user dir).
    def _load_or_create_secret_key():
        # Single-sourced with the JWTManager reader (core.platform_paths) so the
        # writer and reader never diverge on WHERE the key lives (#98e).
        from core.platform_paths import social_secret_key_write_target
        key_file = social_secret_key_write_target()
        try:
            if os.path.exists(key_file):
                with open(key_file, 'r') as f:
                    key = f.read().strip()
                if len(key) >= 32:
                    return key
            # Generate new key and persist
            key = secrets.token_hex(32)
            os.makedirs(os.path.dirname(key_file), exist_ok=True)
            with open(key_file, 'w') as f:
                f.write(key)
            # Restrict file permissions to owner read/write only (600)
            try:
                os.chmod(key_file, stat.S_IRUSR | stat.S_IWUSR)
            except (OSError, NotImplementedError):
                pass  # Windows doesn't support POSIX chmod the same way
            logger.info(f"Generated persistent secret key at {key_file}")
            return key
        except (PermissionError, OSError) as e:
            logger.warning(f"Cannot persist secret key ({e}), using ephemeral")
            return secrets.token_hex(32)
    SECRET_KEY = _load_or_create_secret_key()
    if not os.environ.get('SOCIAL_SECRET_KEY'):
        logger.info("SOCIAL_SECRET_KEY not set — using auto-generated persistent key")

TOKEN_EXPIRY = 30 * 24 * 3600  # 30 days — desktop app needs long-lived sessions


PBKDF2_ITERATIONS = 600_000  # OWASP 2023 minimum for PBKDF2-SHA256


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    hashed = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), PBKDF2_ITERATIONS)
    return f"{salt}:{hashed.hex()}"


def verify_password(password: str, stored: str) -> bool:
    if not stored or ':' not in stored:
        return False
    salt, hashed = stored.split(':', 1)
    # Support both old (100K) and new (600K) iteration counts
    for iterations in (PBKDF2_ITERATIONS, 100_000):
        check = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), iterations)
        if hmac.compare_digest(check.hex(), hashed):
            return True
    return False


def generate_api_token() -> str:
    return secrets.token_urlsafe(64)


def generate_jwt(user_id: str, username: str, role: str = 'flat',
                 tenant_id: str = None, lane: str = None, rid: str = None) -> str:
    """Generate a LOCAL-scoped JWT (Layer 1). Works offline, survives kill switch.

    Optional `tenant_id` adds a 'tid' claim used by central-cloud
    deploys to scope all subsequent queries to that tenant.
    Flat / regional pass tenant_id=None — the claim is omitted and
    every downstream query treats the request as untenanted (NULL
    pass-through).  See plan Part E.1.

    Optional `lane` adds a 'lane' claim: the node's own word about the
    turn it mints this token for (core.request_lane reads it; only
    dispatch._internal_auth_headers passes it, for the metered API's
    self-POST on the customer's behalf), and `rid` the 'rid' claim that
    binds the word to that one turn's request id (task #157).  No login
    path sets either, so a person's own token never names a lane.  Both
    signers add the claims through security.jwt_manager.turn_claims, and
    a token carrying the lane word lives TURN_TOKEN_EXPIRY seconds
    (token_lifetime), not the session's TOKEN_EXPIRY.

    SECURITY: When the hardened JWTManager is available, ALL JWTs
    are issued through it — including tenant-scoped tokens, which
    are the most security-sensitive scope. Earlier revisions of
    this function bypassed JWTManager when tenant_id was set; that
    bypass is removed because it inverted the threat model
    (cloud tokens getting weaker hardening than flat tokens).
    JWTManager.generate_access_token now accepts tenant_id directly
    (security/jwt_manager.py).
    """
    mgr = _get_jwt_manager()
    if mgr:
        return mgr.generate_access_token(str(user_id), username,
                                         tenant_id=tenant_id, lane=lane, rid=rid)
    if HAS_JWT:
        import uuid
        from security.jwt_manager import token_lifetime, turn_claims
        now = int(time.time())
        payload = {
            'user_id': str(user_id),
            'username': username,
            'role': role or 'flat',
            'jti': str(uuid.uuid4()),
            'iat': now,
            'exp': now + token_lifetime(TOKEN_EXPIRY, lane),
            'type': 'access',
            'scope': 'local',
        }
        payload.update(turn_claims(tenant_id, lane, rid))
        return pyjwt.encode(payload, SECRET_KEY, algorithm='HS256')
    return generate_api_token()


def generate_jwt_with_tenant(user_id: str, username: str, role: str,
                             tenant_id: str) -> str:
    """Convenience wrapper for cloud signups — signs JWT with tid claim."""
    return generate_jwt(user_id, username, role, tenant_id=tenant_id)


def generate_hive_jwt(user_id: str, username: str, role: str = 'flat') -> str:
    """Generate a HIVE-scoped JWT (Layer 2). Ed25519-signed for cross-node verification.

    Dies with master key revocation (kill switch). Requires certificate chain.
    """
    mgr = _get_jwt_manager()
    if mgr:
        return mgr.generate_hive_token(str(user_id), username)
    # Fallback: if JWTManager unavailable, produce a local token
    # (hive features degrade gracefully)
    logger.warning("JWTManager unavailable, falling back to local token for hive request")
    return generate_jwt(user_id, username, role)


def verify_hive_jwt(token: str, issuer_public_key_hex: str) -> dict:
    """Verify a HIVE-scoped JWT from another node using its Ed25519 public key.

    Returns payload dict on success, empty dict on failure.

    TRUSTED KEY ONLY — NEVER a key from the request (#59).  ``issuer_public_key_hex``
    MUST be resolved from a trusted source (a peer's registered
    PeerNode.public_key by the claimed node_id, or a key that traces to the
    node's master trust anchor via the delegation chain), the way
    discovery._sender_signature_valid resolves it.
    Passing a caller-supplied key is self-certification: it always verifies and
    proves nothing.  That was the admin-takeover in the /api/social/auth/
    sync-user route (#59: a caller signed with its own key, sent that key as
    ``node_public_key``, and created a role-'central' user); the route was
    deleted on 10-06, nothing ever called it.  This function has NO production
    caller (grep: only tests); a new route MUST NOT reuse the key-as-parameter
    shape — resolve the key by identity first.
    """
    mgr = _get_jwt_manager()
    if mgr:
        result = mgr.verify_hive_token(token, issuer_public_key_hex)
        return result or {}
    return {}


#: verify_device_jwt's word for a phone whose token names no account: it can
#: never be allowed as one (#306), and every shipped app names one, so the
#: phone is told to update (security.middleware words it; a PeerLink HELLO
#: is refused with it as its reason).
UPDATE_APP = 'update_app'
UPDATE_APP_WORDS = "Update the app to connect to this desktop."
#: The reason beside 'pending' when the phone's grant names no account (it
#: was allowed before v60): the owner is asked again, never bound on first
#: use (#306).
REALLOW = 'reallow'
#: The reason beside 'pending' when the allowed phone's token names another
#: account than the one it was allowed as: the owner is asked whether the
#: phone may switch, and until they allow it the phone is its allowed
#: account only (rv_2c18).
SWITCH = 'switch'
#: The reason beside 'denied' when the owner said no to that switch.
SWITCH_DENIED = 'switch_denied'
#: The reason beside 'denied' when the owner said no to confirming a phone
#: allowed before v60 as the account it is signed in as (its grant stays on
#: file: taking the phone away is a revoke).
REALLOW_DENIED = 'reallow_denied'


def device_token_user(claims):
    """The account a phone's token names, as text, or None when it names
    none (no user_id, None or ''): str(None) reads "None", a name any caller
    can send, so a token with no user is held as no user."""
    user = (claims or {}).get('user_id')
    return None if user in (None, '') else str(user)


# The phone apps mint 15-minute device tokens (Android
# PeerLinkDeviceToken.TTL_SECONDS; iOS PeerLinkCrypto.deviceToken, exp
# now + 900); 5 more minutes allow for a phone clock ahead of this
# desktop's.  A token that claims to live longer is refused, so a token
# sniffed off the plain-HTTP LAN port is good for minutes, not for whatever
# exp its sender chose (review of #147).
DEVICE_TOKEN_MAX_SECONDS = 15 * 60 + 5 * 60
#: verify_device_jwt's word for a normal short token dated further ahead than
#: that allows: the phone's clock and this computer's disagree, which a bare
#: 401 did not say (review of #147).
CLOCK_AHEAD = 'clock_ahead'
CLOCK_AHEAD_WORDS = (
    "This phone's clock is ahead of this computer's. Set the date and time "
    "to automatic on both, then try again.")


def device_token_name(claims):
    """The name a phone gives itself, as the owner is shown it; '' for none."""
    return ' '.join(str((claims or {}).get('username') or '').split())[:100]


def verify_device_jwt(db, token: str, owner_id: str) -> dict:
    """Verify a hive-shaped token from a person's phone against the key the
    desktop owner allowed for it (#111).

    The phone signs the same token nodes exchange (scope 'hive', node_sig
    over the canonical payload, verify_hive_jwt) with its own PeerLink
    Ed25519 key, and carries that key's hex in a ``node_public_key`` claim.
    The claim is read ONLY to find the row: the key on file is the owner's
    GRANTED ``device_access`` consent whose scope is that key
    (consent_service.device_scope), the row the owner wrote with "Always
    allow" on the ask.  The signature is verified against the key read back
    from that row (ConsentService.active_grant, an exact-scope lookup), so
    the claim can select a row and nothing more, and a blanket '*' grant
    admits no device.

    Before any ask is filed the token must verify against the key it
    CLAIMS: that proves the caller holds that key, so nobody can file asks
    in the name of another phone's key, and an ask always names a key its
    sender can answer for.  (Holding a key is not identity; only the
    owner's grant is.)

    The phone is admitted as ONE account: the user_id its token named when
    it asked, which the grant keeps (paired_user_id, #306; owner
    2026-11-23, a phone allowed on a desktop is a trusted user of it as its
    own account).  The phone writes that claim itself, so a token naming
    any other account, the owner's included, is never admitted however
    well it is signed: the owner is asked whether the phone may switch to
    it ('pending', reason SWITCH, rv_2c18), and until they allow it the
    phone is its allowed account only; a no stands ('denied', reason
    SWITCH_DENIED).  The key alone never un-pairs the account it is
    allowed as.  A grant from before v60 names no account: the owner is
    asked to confirm the phone as the account it says ('pending', reason
    REALLOW; a no: 'denied', REALLOW_DENIED), never bound to what it
    claims.  A token naming no account can never be allowed as one
    (UPDATE_APP).

    Returns ``{'status': 'ok', 'payload': ..., 'public_key': ...}``,
    ``{'status': 'pending', 'public_key': ..., 'claims': ...}`` (no grant
    yet, REALLOW or SWITCH: the caller files the ask), ``{'status':
    'denied', 'public_key': ..., 'claims': ...}`` (the owner said no; to a switch:
    SWITCH_DENIED), ``{'status': UPDATE_APP, 'public_key': ...}``,
    ``{'status': CLOCK_AHEAD}``, or
    ``{'status': 'invalid'}`` (not a device token, or the signature does
    not verify).
    """
    from .consent_service import ConsentService, device_scope
    if not HAS_JWT or not token or not owner_id:
        return {'status': 'invalid'}
    try:
        claims = pyjwt.decode(token, options={'verify_signature': False,
                                              'verify_exp': False},
                              algorithms=['HS256'])
    except Exception:
        return {'status': 'invalid'}
    scope = device_scope(claims.get('node_public_key'))
    if scope is None or claims.get('scope') != 'hive':
        return {'status': 'invalid'}
    exp = claims.get('exp')
    if not isinstance(exp, (int, float)):
        return {'status': 'invalid'}
    if exp - time.time() > DEVICE_TOKEN_MAX_SECONDS:
        minted = claims.get('iat')
        if (isinstance(minted, (int, float))
                and 0 < exp - minted <= DEVICE_TOKEN_MAX_SECONDS):
            return {'status': CLOCK_AHEAD}
        return {'status': 'invalid'}
    row = ConsentService.active_grant(db, owner_id, 'device_access',
                                      scope=scope, agent_id=None)
    if row is None:
        claimed_key = scope[len('device:'):]
        if not verify_hive_jwt(token, claimed_key):
            return {'status': 'invalid'}
        # A no to the phone, or to it as this account: a no to another
        # account it asked as is that account's alone (rv_66auth).
        if ConsentService.device_refused(db, owner_id, scope,
                                         device_token_user(claims)):
            return {'status': 'denied', 'public_key': claimed_key,
                    'claims': claims}
        if device_token_user(claims) is None:
            return {'status': UPDATE_APP, 'public_key': claimed_key}
        return {'status': 'pending', 'public_key': claimed_key,
                'claims': claims}
    granted_key = row.scope[len('device:'):]
    payload = verify_hive_jwt(token, granted_key)
    if not payload:
        logger.warning("device token for granted key %s... did not verify",
                       granted_key[:16])
        return {'status': 'invalid'}
    signed_as = device_token_user(payload)
    if signed_as is None:
        return {'status': UPDATE_APP, 'public_key': granted_key}
    bound = row.paired_user_id
    if bound is None or signed_as != str(bound):
        # Allowed before v60 (no account on file: confirm it), or allowed
        # as another account (a switch): asked about, never bound here.
        asked, said_no = ((REALLOW, REALLOW_DENIED) if bound is None
                          else (SWITCH, SWITCH_DENIED))
        if ConsentService.device_ask_declined(db, owner_id, scope, signed_as):
            logger.info("device %s... (allowed as %s): the owner said no to it "
                        "as %s", granted_key[:16], bound or 'no account',
                        signed_as)
            return {'status': 'denied', 'reason': said_no,
                    'public_key': granted_key, 'claims': payload}
        logger.warning("device %s... is allowed as %s and signed as %s; not "
                       "admitted, the owner is asked (%s)", granted_key[:16],
                       bound or 'no account', signed_as, asked)
        return {'status': 'pending', 'reason': asked,
                'public_key': granted_key, 'claims': payload}
    return {'status': 'ok', 'payload': payload, 'public_key': granted_key}


def file_device_access_ask(db, owner_id: str, public_key: str, claims: dict) -> None:
    """File the one canonical owner-consent ask for a proven phone key.

    Both the HTTP gate and PeerLink admission call this only after
    ``verify_device_jwt`` has verified proof of possession.  Keeping the
    wording, scope, record, and realtime fanout here prevents the two
    transports from drifting into separate device-trust flows.

    The ask keeps the account the phone's token names (paired_user_id), the
    one the owner's yes admits it as (#306), and its card says which: each
    account the phone asks as has its own ask, so a card always names the
    account its yes would admit.  A phone already allowed as another
    account asks to switch (rv_2c18): its card says it is that same phone
    (its name and key) moving from the account it is allowed as, and that
    a yes ends that account on the phone; while it waits it is not sent
    again.  A token naming no account files nothing: verify_device_jwt
    answers it UPDATE_APP first.  A grant from before v60 stands without an
    account: the card says the phone was allowed before and asks the owner
    to confirm it as the account it says (requester_reconfirm); its ask is
    sent again, re-opened (request_consent), so a phone that keeps
    reconnecting still shows the owner one card.  The key's fingerprint
    rides beside the words (requester_fingerprint), shown once by the card.
    """
    from .consent_service import ConsentService, device_scope

    account = device_token_user(claims)
    if account is None:
        logger.warning("device %s... asked with no account in its token; no "
                       "ask filed (%s)", str(public_key)[:16], UPDATE_APP)
        return
    scope = device_scope(public_key)
    bound = ConsentService.active_grant(db, owner_id, 'device_access',
                                        scope=scope, agent_id=None)
    switch_from = (bound.paired_user_id if bound is not None
                   and bound.paired_user_id not in (None, account) else None)
    reconfirm = bound is not None and bound.paired_user_id is None
    name = device_token_name(claims)
    ConsentService.request_consent(
        db, owner_id, 'device_access', scope=scope,
        reason=_device_ask_reason(db, owner_id, name, account,
                                  switch_from, reconfirm),
        requester_name=name, paired_user_id=account, switch_from=switch_from,
        reconfirm=reconfirm)


# What a yes on any phone card grants (review of #147, 11-20 section 5): the
# phone acts as that account on this computer, never with platform powers
# (_phone_refusal, holds_admin).
DEVICE_ASK_GRANTS = ("Once allowed, it uses this computer's agents and Social "
                     "as that account, without admin tools.")


def _device_ask_reason(db, owner_id: str, name: str, account: str,
                       switch_from=None, reconfirm=False) -> str:
    """What the owner's card says about a phone's ask: the name the phone
    gives itself, then the account it says it is signed in as (#306); for
    a phone allowed as ``switch_from``, that it is that phone switching,
    and what a yes ends; for one allowed before v60 (``reconfirm``), that
    it was allowed before and is to be confirmed (rv_2c18).  The key's
    fingerprint is not in the words: the card shows it once, beside them."""
    # The name is the phone's own claim: say so, never state it as fact.
    named = f' (it says its name is "{name}")' if name else ''
    if switch_from is not None:
        was = _account_words(db, owner_id, switch_from)
        return (f"This phone{named} is allowed on this computer as {was}. "
                "It now says it is signed in as "
                f"{_account_words(db, owner_id, account)} and asks to switch. "
                "Allow only if this is your own phone: once allowed, "
                f"{was} stops working on this phone. {DEVICE_ASK_GRANTS}")
    if reconfirm:
        return (f"This phone{named} was allowed on this computer before. It "
                "says it is signed in as "
                f"{_account_words(db, owner_id, account)}; confirm it as that "
                "account. Allow only if this is your own phone. "
                f"{DEVICE_ASK_GRANTS}")
    known = _account_words(db, owner_id, account, known_only=True)
    if known:
        claim = (f"This phone says it is signed in as {known}. "
                 "Allow only if this is your own phone.")
    else:
        claim = (f"This phone says it is signed in as account {account}. "
                 "Allow it only if the phone is yours.")
    return (f"A phone{named} wants to use this computer's agents. {claim} "
            f"{DEVICE_ASK_GRANTS}")


def _account_words(db, owner_id: str, account: str, known_only=False):
    """An account as a card names it: "<name> (<id>)" for one this desktop
    knows (a user here, or its owner), else "account <id>", never a name
    the phone supplied (#306).  ``known_only``: '' for one it does not
    know."""
    from .models import User
    user = db.query(User).filter(User.id == account).first()
    known = ' '.join(str(getattr(user, 'display_name', '') or
                         getattr(user, 'username', '') or '').split())[:100]
    if not known and account == str(owner_id):
        known = "this computer's owner"
    if known:
        return f"{known} ({account})"
    return '' if known_only else f"account {account}"


def _allowed_device_verdict(token: str, owner):
    """verify_device_jwt's verdict for ``token`` against ``owner``'s grants
    when it is 'ok'; else None (no token, no owner, or the check failed or
    refused).  Never files an ask."""
    if not token or not owner:
        return None
    from .models import db_session
    try:
        with db_session(commit=False) as db:
            verdict = verify_device_jwt(db, token, owner)
    except Exception:
        logger.warning("device token check failed; it names nobody", exc_info=True)
        return None
    return verdict if verdict.get('status') == 'ok' else None


def allowed_device_account(token: str):
    """The account a phone this desktop's owner allowed is signed in as, when
    ``token`` is that phone's; else None.  Never files an ask (the API gate
    does, on the phone's first call).

    The gate admits such a phone as exactly this account (verify_device_jwt,
    #306).  For a route Nunba runs in-process through test_client(): the
    Authorization header crosses into it, the gate's verdict on flask.g does
    not (allowed_device_owner), so the route reads the account here.  The
    phone transcribe route hands the phone's clip to the speech loop as this
    account's own mic: its languages, its voice, the sounds its speech agent
    wants (owner 2026-12-05: the child speaks Tamil and English on the
    phone; review rv_hear2 F1)."""
    from integrations.agent_engine.capability_setup import setup_owner
    verdict = _allowed_device_verdict(token, setup_owner())
    return device_token_user(verdict.get('payload')) if verdict else None


def account_allowed_on_this_desktop(account) -> 'bool | None':
    """Whether another machine may use this desktop signed in as ``account``:
    its owner, or an account a phone they allowed is signed in as
    (ConsentService.device_allowed_as).  Owner 2026-11-23: "if there is
    another account allowed then treat as the user trusted users for same
    machine to leverage the compute of local first".

    The API gate asks it for a sign-in (security.middleware, #52): anyone on
    the network can make an account here, so the sign-in alone says nothing
    about the owner.  False with no owner.  None when the grants cannot be
    read, logged here as the reason: the gate refuses that too, without
    adding "not allowed", which would be a second, wrong reason (review
    rv_52 N1)."""
    from integrations.agent_engine.capability_setup import setup_owner
    owner = setup_owner()
    if not owner or not account:
        return False
    if account == owner:
        return True
    try:
        from .consent_service import ConsentService
        from .models import db_session
        with db_session(commit=False) as db:
            return ConsentService.device_allowed_as(db, owner, account) is not None
    except Exception:
        logger.warning("whether account %s is allowed on this desktop could not "
                       "be read; it is refused", account, exc_info=True)
        return None


def allowed_device_owner(token: str):
    """This desktop's owner, when ``token`` is from a phone they allowed and
    signed as them; else None.  Never files an ask (the API gate does, on
    the phone's first call).

    The person-ask door's answerer for a phone
    (integrations.agent_engine.person_ask.answer_from_request).  The token
    is checked here by verify_device_jwt, the gate's own check, and not read
    off the gate's verdict on flask.g: Nunba runs this node's routes
    in-process through test_client(), which carries the Authorization header
    and nothing the gate set on g, so on a desktop the verdict never reached
    the door (review of ec468c821, C1).

    The phone is admitted as the account it was allowed as
    (verify_device_jwt, #306), so it speaks for the owner only when the
    owner allowed it signed in as the owner, on a card that said so.  A
    phone allowed as any other account names nobody here (review of
    ec468c821, C2), and one minting the owner's id is refused by the
    verdict itself.
    """
    from integrations.agent_engine.capability_setup import setup_owner
    owner = setup_owner()
    verdict = _allowed_device_verdict(token, owner)
    if verdict is None:
        return None
    return _owner_the_phone_signed_as(verdict, owner)


def _owner_the_phone_signed_as(verdict, owner):
    """``owner`` when an admitted phone's ``verdict`` (verify_device_jwt
    'ok') is signed as this desktop's owner, else None.  The one rule for a
    phone speaking for the owner (#306: a phone is held to the account it
    was allowed as), read by allowed_device_owner (the person-ask door, an
    ask's answer) and _owner_from_device (the Social routes)."""
    signed_as = device_token_user(verdict.get('payload'))
    if not owner or signed_as != str(owner):
        logger.warning("device %s... signed as user %r, not this desktop's owner; "
                       "it names nobody", verdict['public_key'][:16], signed_as)
        return None
    return owner


def _owner_row_for_phone(db, owner, node_id=''):
    """The owner's users row for a request the owner's allowed phone makes
    as the owner, with g marked a phone's request (token_scope 'device', so
    _phone_refusal / holds_admin keep the owner's platform powers at the
    desktop); None when the owner may not act here (user_refusal).  Shared
    by _owner_from_device and _owners_phone_on_its_ask."""
    from .models import User
    row = db.query(User).filter(User.id == owner).first()
    if user_refusal(row) is not None:
        logger.warning("the owner's phone called, but owner %r may not act "
                       "here (%s)", owner, user_refusal(row))
        return None
    g.token_scope = 'device'
    g.token_node_id = node_id or ''
    g.token_tenant_id = None
    return row

# Where an owner-approved phone counts as the owner on a desktop: the Social
# API the phone apps use, never the consent answers (a phone must not allow
# another phone or a feed; only the desktop owner answers those), and no
# other blueprint (commerce approvals, admin, agents...) -- review of #147.
# /api/social/ is exempt from the API gate (security.middleware), so this is
# the only place a phone's device token is read on those routes.
DEVICE_SOCIAL_PREFIX = '/api/social/'
DEVICE_SOCIAL_EXCLUDED = ('/api/social/consent',)


def _device_may_act_as_owner() -> bool:
    if not (os.environ.get('NUNBA_BUNDLED') and has_request_context()):
        return False
    path = request.path or ''
    return (path.startswith(DEVICE_SOCIAL_PREFIX)
            and not path.startswith(DEVICE_SOCIAL_EXCLUDED))


def check_device_token(db, token: str, owner: str) -> dict:
    """verify_device_jwt, and for a phone the owner has not answered about,
    the owner's ask filed (file_device_access_ask), paced per CLIENT with
    the gossip announce limiter (discovery.check_client_rate): filing is
    what an unauthenticated peer can trigger.  Past the limit the ask is not
    filed and the verdict is still ``pending``, which an honest phone
    retries.  The caller commits.  Shared by the API gate
    (security.middleware) and the Social routes (_owner_from_device), so
    both admit a phone by one rule (review of #147)."""
    verdict = verify_device_jwt(db, token, owner)
    if verdict['status'] == 'pending':
        from .discovery import check_client_rate
        if check_client_rate():
            file_device_access_ask(db, owner, verdict['public_key'],
                                   verdict.get('claims') or {})
        else:
            from core.auth_local import client_key
            logger.warning("device ask from %s not filed: rate limit",
                           client_key())
    return verdict


def device_verdict_refusal(verdict):
    """``(body, 403)`` for a phone that is not admitted, in words that say
    what the phone can do (#306), or None for ``ok`` and for anything that
    is not a device token (the caller's own refusal stands for that)."""
    status, reason = verdict.get('status'), verdict.get('reason')
    if status == 'pending' and reason == REALLOW:
        return {'error': 'consent_pending', 'reason': REALLOW,
                'message': "This desktop's owner needs to allow "
                           "this phone again, for the account it "
                           "is signed in as"}, 403
    if status == 'denied' and reason == REALLOW_DENIED:
        return {'error': 'consent_denied', 'reason': REALLOW_DENIED,
                'message': "This desktop's owner did not confirm "
                           "this phone for the account it is "
                           "signed in as"}, 403
    if status == 'pending' and reason == SWITCH:
        return {'error': 'consent_pending', 'reason': SWITCH,
                'message': "This phone is allowed on this desktop "
                           "for another account. Its owner has "
                           "been asked to switch it to the "
                           "account it is signed in as now"}, 403
    if status == 'pending':
        return {'error': 'consent_pending',
                'message': "Waiting for this desktop's owner to "
                           "allow this phone, for the account it "
                           "is signed in as"}, 403
    if status == 'denied' and reason == SWITCH_DENIED:
        return {'error': 'consent_denied', 'reason': SWITCH_DENIED,
                'message': "This desktop's owner did not allow "
                           "this phone for the account it is "
                           "signed in as. Sign in on the phone as "
                           "the account it was allowed for"}, 403
    if status == 'denied':
        return {'error': 'consent_denied',
                'message': "This desktop's owner has not allowed "
                           "this phone"}, 403
    if status == UPDATE_APP:
        return {'error': UPDATE_APP, 'message': UPDATE_APP_WORDS}, 403
    if status == CLOCK_AHEAD:
        return {'error': CLOCK_AHEAD, 'message': CLOCK_AHEAD_WORDS}, 403
    return None


def refuse_another_user(token_user, who, logged_as, body_must_name_user=True):
    """None when the request names no user but ``token_user``, the one its
    token proves; else the refusal, ``(body, status)``.  The one check for a
    person's call from another machine: a phone the owner allowed (the API
    gate's _admit_owner_allowed_device and the Social routes'
    _owner_from_device) and, on a personal desktop, a sign-in (the gate's
    _hold_sign_in_to_its_account).  ``who`` names the caller in the answer,
    ``logged_as`` in the log.  ``token_user`` is device_token_user(...):
    None for a token that names no user, which matches no name at all.

    A JSON body must carry that ``user_id`` and no other (#51), so no
    route's default user can stand in for it.  A body that parses as a
    JSON object is held the same way whatever Content-Type it is sent
    under: many routes read JSON so (``get_json(force=True)``).
    A user named beside the body, in the query's ``user_id`` or the
    ``X-User-Id`` header, is held to the token too: a body that is not
    JSON (a camera frame is a JPEG) names its user there, and each route
    used to hold it by itself or not at all.  So is a form's ``user_id``
    field, multipart or urlencoded: an upload names its user there
    (Nunba /upload/file, /upload/image, /upload/audio,
    /voice/transcribe, /voice/diarize).  Every value is held, not the
    first: a name sent twice is two names.  Naming no user there is
    fine: a phone's route acts as the token's.

    ``body_must_name_user``: the API gate (True) also refuses a JSON object
    that names no user, so no route's default user can stand in for the
    token's.  The Social routes (False) act as the request's signed-in user
    (g.user) and never read a default one, and the phone apps' Social bodies
    (a location ping, a post) name none; there a body naming ANOTHER user is
    still refused.
    """
    from core.constants import MAX_PAYLOAD_BYTES
    # The body is kept as read: reading JSON or a form uses it up,
    # and a route that reads it again, or passes it on as sent
    # (Nunba's /api/social proxy), must still find it there.
    raw = request.get_data(cache=True)
    # A body is JSON to a route that reads it whatever its
    # Content-Type says (request.get_json(force=True), in some 170
    # routes), so it is read here the same way.  A body that says it
    # is JSON is parsed once: the parse is kept for the route
    # (cache), which reads the same answer from it.  One that does
    # not say so is not kept: get_json answers from a kept parse
    # before it looks at the Content-Type, and what a route's own
    # get_json answers for this Content-Type stays its own.  A body
    # not declared JSON is parsed up to the body cap a remote caller
    # has (MAX_PAYLOAD_BYTES); a larger one that opens like a JSON
    # object is refused, not parsed and not let by.
    body = None
    if request.is_json or len(raw) <= MAX_PAYLOAD_BYTES:
        try:
            body = request.get_json(force=True, silent=True,
                                    cache=request.is_json)
        except RecursionError:
            # Nested too deep to parse (100,000 '['): silent covers
            # a ValueError only, and this was a 500 from the gate.
            # It is a body that is no JSON object, like any other
            # that does not parse; a route that parses it meets the
            # same error from deeper in the stack.
            body = None
    elif raw.lstrip(b' \t\r\n\x00\xef\xbb\xbf\xff\xfe')[:1] == b'{':
        logger.warning("%s sent %d bytes that open like JSON under "
                       "Content-Type %r; refused", logged_as, len(raw),
                       request.content_type)
        return {'error': (
            "This body opens like JSON and is too large to check for "
            "a user_id unless it says so: send it with Content-Type "
            "application/json.")}, 413
    if isinstance(body, dict):
        asked_as = body.get('user_id')
        if ((asked_as is None and body_must_name_user)
                or (asked_as is not None and str(asked_as) != token_user)):
            logger.warning("%s acting as user %s, token says %s; "
                           "refused", logged_as, asked_as, token_user)
            return {'error': 'user_id must be the token\'s user'}, 403
    # Reading the form applies the form limits here, to every such
    # call, where a route that never reads the form was not held to
    # them: a form whose text fields pass max_form_memory_size, or
    # with more parts than max_form_parts, is a 413.  It says what
    # was too large and what to do; the limits' own answer is a page
    # of HTML that says neither (review rv1b04).  The limits are the
    # request's own: Werkzeug 3.1, which Nunba ships, holds text
    # fields to 500,000 bytes and a form to 1,000 parts; 2.3, which
    # HARTOS pins, has no limit on text fields.
    try:
        in_form = request.form.getlist('user_id')
    except RequestEntityTooLarge:
        logger.warning("%s sent a form past the form limits (%d bytes, "
                       "Content-Type %r); refused", logged_as, len(raw),
                       request.content_type)
        limits = [words % limit for words, limit in (
            ("its text fields hold more than %d bytes",
             request.max_form_memory_size),
            ("it has more than %d parts", request.max_form_parts))
            if limit is not None]
        return {'error': (
            "This form is too large to check for a user_id: "
            f"{', or '.join(limits)}. Send large content as a file "
            "part (a part with a filename), and keep the form under "
            "that.")}, 413
    for where, named in (
            ('query', request.args.getlist('user_id')),
            ('X-User-Id', [request.headers.get('X-User-Id')]),
            ('form', in_form)):
        for asked_as in named:
            if asked_as and str(asked_as) != token_user:
                logger.warning("%s acting as user %s (%s), token says "
                               "%s; refused", logged_as, asked_as,
                               where, token_user)
                return {'error': (
                    f"This {who} acts as its own user only: drop "
                    "user_id, or send the user its token names.")}, 403
    return None


def _social_refusal(refusal):
    """A Social route's 403/413: the shared answer with ``success: false``,
    as every Social API answer carries it."""
    body, status = refusal
    return jsonify({'success': False, **body}), status


def _owner_from_device(db, token: str):
    """require_auth's device branch on a desktop's Social routes.

    ``(owner, None)`` for the owner's own phone, allowed and signed in as
    the owner (#306: a phone is held to the account it was allowed as, so it
    speaks for the owner only when allowed as the owner; allowed_device_owner
    applies the same rule); ``(None, response)`` for a phone that is pending,
    denied, told to update, or names another user (body, query, X-User-Id or
    form); ``(None, None)`` otherwise.  The checks are the API gate's own
    (check_device_token, device_verdict_refusal, refuse_another_user).
    """
    from integrations.agent_engine.capability_setup import setup_owner
    owner = setup_owner()
    if not token or not owner or not _device_may_act_as_owner():
        return None, None
    try:
        verdict = check_device_token(db, token, owner)
        if verdict['status'] == 'pending':
            db.commit()
    except Exception:
        logger.warning("device credential check failed; refusing",
                       exc_info=True)
        return None, None
    refusal = device_verdict_refusal(verdict)
    if refusal is not None:
        return None, _social_refusal(refusal)
    if verdict['status'] != 'ok':
        return None, None
    if _owner_the_phone_signed_as(verdict, owner) is None:
        return None, None
    payload = verdict.get('payload') or {}
    refusal = refuse_another_user(
        device_token_user(payload), 'phone',
        f"device {verdict['public_key'][:16]}...",
        body_must_name_user=False)
    if refusal is not None:
        return None, _social_refusal(refusal)
    user = _owner_row_for_phone(db, owner, payload.get('node_id', ''))
    if user is None:
        return None, None
    g.auth_source = 'device'
    return user, None


def _from_a_phone() -> bool:
    """True for a request admitted as the owner's approved phone
    (_owner_from_device), which acts as the owner without the owner's
    platform powers."""
    return has_request_context() and getattr(g, 'token_scope', None) == 'device'


def holds_admin(user) -> bool:
    """``user.is_admin``, except from a phone: an owner's admin powers stay
    at the desktop itself (the owner's call on the review of #147, the
    same rule as require_admin's _phone_refusal)."""
    return bool(getattr(user, 'is_admin', False)) and not _from_a_phone()


def holds_moderator(user) -> bool:
    """``user.is_moderator``, except from a phone (see holds_admin)."""
    return bool(getattr(user, 'is_moderator', False)) and not _from_a_phone()


def platform_role(user) -> str:
    """The user's platform tier (central / regional / flat), 'flat' from a
    phone (see holds_admin).  A community's own admin/moderator roles are
    membership, not platform powers, and are not affected."""
    if _from_a_phone():
        return 'flat'
    return getattr(user, 'role', None) or 'flat'


def _phone_refusal(what: str):
    """The owner's approved phone acts as the owner on Social routes
    (_owner_from_device), never with the owner's admin, moderator, central
    or regional powers: those stay at the desktop itself (review of #147).
    The 403 for a request admitted that way; None for any other caller."""
    if getattr(g, 'token_scope', None) == 'device':
        return jsonify({'success': False,
                        'error': f'{what} access is not available from a phone; '
                                 'use this computer'}), 403
    return None


def answered_by_owners_phone(names_the_ask):
    """Mark a @require_auth view that the owner's allowed phone may answer
    (credential ask routing design rev 2, step H4).

    require_auth then takes, for a bearer that is no account token, the
    owner's allowed phone (allowed_device_owner, the person-ask door's rule)
    as the owner, and only when ``names_the_ask()`` says this call names
    the ask it answers.  The phone's identity never enters
    _get_user_from_token: every door that reads that function (payments,
    mandates, an ask's approver) stays account-only.  Measured 13 Dec
    18:03:45 (#285): the owner's consent OK from the S23 off Wi-Fi came over
    the device link and was refused unknown_token."""
    def mark(view):
        view.owners_phone_answers = names_the_ask
        return view
    return mark


def _owners_phone_on_its_ask(view, token, db):
    """(the owner's users row, db) when ``view`` is marked
    answered_by_owners_phone, the call names its ask and ``token`` is the
    owner's allowed phone; else (None, db)."""
    names_the_ask = getattr(view, 'owners_phone_answers', None)
    if names_the_ask is None or not names_the_ask():
        return None, db
    owner = allowed_device_owner(token)
    if owner is None:
        return None, db
    from .models import get_db
    db = db or get_db()
    return _owner_row_for_phone(db, owner), db

def generate_token_pair(user_id: str, username: str, role: str = 'flat') -> dict:
    """Generate access + refresh token pair."""
    mgr = _get_jwt_manager()
    if mgr:
        return mgr.generate_token_pair(str(user_id), username)
    return {
        'access_token': generate_jwt(user_id, username, role),
        'refresh_token': generate_api_token(),
        'token_type': 'bearer',
        'expires_in': TOKEN_EXPIRY,
    }


def decode_jwt(token: str) -> dict:
    """Decode a JWT token (any scope). Backward compatible.

    Returns payload dict with 'scope' key ('local' for pre-upgrade tokens
    without scope, or the actual scope value). Empty dict on failure.
    """
    mgr = _get_jwt_manager()
    if mgr:
        result = mgr.decode_token(token, expected_type='access')
        if result:
            # Ensure scope is always present for callers
            result.setdefault('scope', 'local')
        return result or {}
    if HAS_JWT:
        try:
            payload = pyjwt.decode(token, SECRET_KEY, algorithms=['HS256'])
            if payload.get('type') not in ('access', None):
                return {}  # Reject non-access tokens (e.g. refresh tokens)
            payload.setdefault('scope', 'local')
            return payload
        except (pyjwt.ExpiredSignatureError, pyjwt.InvalidTokenError):
            return {}
    return {}


def revoke_token(token: str):
    """Revoke a JWT token (add to blocklist)."""
    mgr = _get_jwt_manager()
    if mgr:
        mgr.revoke_token(token)


def _note_refusal(reason: str) -> None:
    """Why _get_user_from_token is answering None for a credential it was
    given, left on g for the caller that turns that None into the request's
    refusal (log_refused_credential reads it)."""
    if has_app_context():
        g.token_refusal = reason


def user_refusal(user):
    """Why ``user`` (a User row, or None for no account) may not act on this
    node, or None when they may: 'no_user', 'banned'.

    The ONE "may this person act here" rule.  Every door that admits a
    person by their account, or mints them a token for one, asks it: the
    Bearer doors through _get_user_from_token (JWT, api_token, the Hevolve
    login and the Kong fallback), user_id_for_token, the steering caller (dashboard_service
    .steering_caller), the phone's device-link door
    (phone_call._person_refusal), central's gate for a phone's Hevolve
    login (security.middleware._admit_hevolve_login), and the five
    token-minting doors, the password login (services.UserService.login),
    the Hevolve link (api.link_hevolve), a guest's device re-registration
    (api.guest_register, existing device_id), a guest's recovery code
    (api.guest_recover) and an external bot's re-registration
    (external_bot_bridge.ExternalBotRegistry.register_bot).  A refusal
    added here reaches them all; each door keeps its own reply shape, and
    one that shows the person why words it through user_refusal_words.
    Before, each door re-read is_banned for itself and the phone door ran
    its own SQL, so a refusal added to one never reached the others
    (parallel-path audit 2026-10-27, item 4).

    Doors that do NOT ask, by design, because they never read the account:
    the API gate (security.middleware._require_api_key_or_bearer) and POST
    /chat admit a JWT by its decoded payload until it expires, and
    /auth/refresh (api.refresh_token) re-mints from a refresh token through
    JWTManager alone.  A ban reaches those holders when their token expires
    or is revoked (revoke_token), not before; whether they should read the
    row on every turn is the owner's call (a users-row read per turn).  The
    create paths of guest_register and link_hevolve make a new account, so
    there is nothing to ask about yet.
    Tenancy (require_auth's cloud-mode check) is a door's own concern and
    stays there; a listing that filters banned users out of search results
    is a different question (who is shown), not this one (who may act).
    """
    if user is None:
        return 'no_user'
    if getattr(user, 'is_banned', False):
        return 'banned'
    return None


def user_refusal_words(why) -> str:
    """The rule's answer as said to a person: its word with the underscores
    read as spaces ('no_user' -> 'no user'), so a door that shows why ("Account
    banned", "Account is on leave") composes its reply through one reading and
    a mechanism token never reaches them."""
    return str(why or '').replace('_', ' ')


def _get_user_from_token(token: str):
    """Look up user by API token or JWT (local or hive scope).

    For hive tokens from other nodes: the HS256 decode will fail (different
    secret), so we fall through to the API token lookup. Cross-node hive
    verification should use verify_hive_jwt() explicitly in the endpoint.

    Sets Flask g.token_scope to 'local', 'hive', 'api_token', 'hevolve' (a
    Hevolve login Kong vouched for) or 'kong' (the gateway's headers) for
    callers.  Also sets g.token_tenant_id to the JWT 'tid' claim (None for
    legacy tokens or API-token auth — flat/regional pass-through).  When Kong
    could not be asked about a Hevolve login, the KongBusy is left on
    g.token_busy (require_auth answers it with login_check_busy).
    """
    from .models import get_db, User

    if has_app_context():
        g.pop('token_busy', None)

    # Try JWT first (works for local tokens and hive tokens issued by THIS node)
    payload = decode_jwt(token)
    if payload and 'user_id' in payload:
        db = get_db()
        try:
            user = db.query(User).filter(User.id == payload['user_id']).first()
            if user_refusal(user) is None:
                try:
                    g.token_scope = payload.get('scope', 'local')
                    g.token_node_id = payload.get('node_id', '')
                    g.token_tenant_id = payload.get('tid')
                except RuntimeError:
                    pass  # Outside request context (testing)
                return user, db
        finally:
            pass  # keep session open for request lifecycle
        _note_refusal('jwt_user_banned' if user else 'jwt_user_missing')
        return None, db

    # Fall back to raw API token lookup
    db = get_db()
    # 2026-06-20: skip the api_token query when token is empty so a
    # User row with NULL/empty api_token doesn't falsely match the
    # Kong-stripped-header case (where we route through here with
    # token='').  Empty-token requests should reach the Kong fallback
    # below instead of accidentally authenticating as someone else.
    user = None
    if token:
        user = db.query(User).filter(User.api_token == token).first()
    if user_refusal(user) is None:
        try:
            g.token_scope = 'api_token'
            g.token_node_id = ''
            g.token_tenant_id = None  # API tokens are pre-tenancy
        except RuntimeError:
            pass
        return user, db
    refusal = 'api_token_user_banned' if user else 'unknown_token'

    # ── The central account's own login (2026-12-07) ──────────────────
    # An opaque bearer that no JWT and no stored api_token matched may be
    # the OAuth2 token a Hevolve login (phone code or Google; the hevolve.ai
    # site and the apps) returned.  Kong is asked whose it is through
    # user_for_hevolve_token, the ONE rule central's /chat gate
    # (security.middleware._admit_hevolve_login) and link-hevolve already
    # ask, so whoever /chat admits is admitted at every Bearer door.
    # Measured 2026-12-07 on central's nginx log: every hevolve.ai sign-in
    # followed by an /api/social call got 401 here, and the site signs the
    # person out on any 401.  A node without KONG_ADMIN_URL (a desktop)
    # proves nothing and asks nobody (kong_identity._admin_url).
    if token and user is None:
        login_user, refusal = _hevolve_login_user(db, token, refusal)
        if login_user is not None:
            try:
                g.token_scope = 'hevolve'
                g.token_node_id = ''
                g.token_tenant_id = None
            except RuntimeError as e:
                logger.debug("hevolve login scope not recorded: %s", e)
            return login_user, db

    # ── Kong gateway fallback (2026-06-20) ────────────────────────────
    # If both JWT decode + api_token lookup failed AND the request was
    # pre-authenticated by Kong, trust Kong's identity headers as a
    # last resort.  This unblocks the cloud central tier where Kong is
    # the single source of truth for auth and HARTOS would otherwise
    # reject every request because the JWT was signed by Kong's key
    # (not HARTOS's SECRET_KEY).
    #
    # Standard Kong key-auth / jwt plugin sets:
    #   X-Consumer-Custom-ID  : external user identifier (email/uuid)
    #   X-Consumer-Username   : human-readable username
    #   X-Anonymous-Consumer  : "true" if no credentials were provided
    #
    # Only honored when HEVOLVE_TRUST_KONG=true (off by default — flat
    # deployments don't want the Kong header path enabled).  In cloud
    # mode where Kong fronts every request, set HEVOLVE_TRUST_KONG=true
    # in the HARTOS env.
    if os.environ.get('HEVOLVE_TRUST_KONG', '').lower() == 'true':
        try:
            is_anon = (request.headers.get('X-Anonymous-Consumer', '')
                       .lower() == 'true')
            if not is_anon:
                kong_custom_id = request.headers.get('X-Consumer-Custom-ID', '')
                kong_username = request.headers.get('X-Consumer-Username', '')
                kong_user = None
                # Prefer custom_id (typically the user's stable external id).
                if kong_custom_id:
                    # custom_id may be the email, uuid, or username depending
                    # on how the Kong consumer was provisioned — try all three.
                    kong_user = (
                        db.query(User).filter(User.email == kong_custom_id).first()
                        or db.query(User).filter(User.id == kong_custom_id).first()
                        or db.query(User).filter(User.username == kong_custom_id).first()
                    )
                if kong_user is None and kong_username:
                    kong_user = (
                        db.query(User).filter(User.username == kong_username).first()
                        or db.query(User).filter(User.email == kong_username).first()
                    )
                if user_refusal(kong_user) is None:
                    try:
                        g.token_scope = 'kong'
                        g.token_node_id = ''
                        # Kong does not currently propagate tenant — flat for now.
                        g.token_tenant_id = None
                    except RuntimeError:
                        pass
                    logger.info(
                        f"Kong fallback auth: user={kong_user.username} "
                        f"custom_id={kong_custom_id} username={kong_username}"
                    )
                    return kong_user, db
        except Exception as e:
            # Kong fallback must never raise — auth still 401s the same way.
            logger.warning(f"Kong fallback auth failed: {e}")
    if token:
        _note_refusal(refusal)
    return None, db


def _hevolve_login_user(db, token, refusal):
    """``(account, refusal)`` for a Hevolve login ``token``: the account Kong
    proves (user_for_hevolve_token) when the ONE rule lets it act, else None
    with why it is refused (``refusal`` when Kong proves nobody).

    When Kong was not asked (kong_identity.KongBusy) nothing is known about
    the token, so it is not refused: the KongBusy is left on g.token_busy
    for require_auth's answer, and the reason is 'login_check_busy'.  A first
    login's account is made by user_for_hevolve_token; the site sends its
    social calls together on load, so a request that loses the race to make
    it (IntegrityError) rolls back and reads back the account the winner
    made, once.
    """
    from sqlalchemy.exc import IntegrityError
    from .kong_identity import KongBusy
    try:
        try:
            user, _created = user_for_hevolve_token(db, token)
        except IntegrityError:
            db.rollback()
            user, _created = user_for_hevolve_token(db, token)
    except KongBusy as busy:
        if has_app_context():
            g.token_busy = busy
        return None, 'login_check_busy'
    if user is None:
        return None, refusal
    why = user_refusal(user)
    if why is not None:
        return None, 'hevolve_login_' + why
    return user, refusal


def login_check_busy(busy):
    """The ONE answer when Kong was not asked about a Hevolve login
    (kong_identity.KongBusy): 503 with Retry-After, never a 401, because
    nothing is known about the token and a 401 signs the person out (the
    hevolve.ai site deletes its sign-in on any 401).  KongBusy's sentence is
    ``error`` (installed apps show ``error`` as it is) and ``message`` (the
    phone's custom-bot chat shows ``message``); its code is ``code``.  Every
    door answers busy with this: require_auth, central's API gate
    (security.middleware._admit_hevolve_login) and link-hevolve.  Returns the
    (response, status) pair the gate's callers unpack (A2A, review rv_4e62).
    """
    resp = jsonify({'success': False, 'error': busy.message,
                    'message': busy.message, 'code': busy.code})
    resp.headers['Retry-After'] = str(busy.retry_after)
    return resp, 503


def user_id_for_token(token):
    """The user id a bearer token belongs to, or None.

    The public form of _get_user_from_token, for callers that need only the
    id and are not decorated routes (an SSE stream, a sync endpoint in the
    desktop app).  Accepts everything require_auth accepts: a local JWT, a
    hive JWT from this node, and a stored api_token.  The last is how a cloud
    login works on a desktop: the login sync stores the Kong-issued token as
    the user's api_token.  Decoding the token as a JWT instead rejects every
    cloud login (measured 2026-09-25: /agents/sync 401 while /api/social/
    auth/me answered 200 for the same token).  The DB session is closed here.
    """
    if not token:
        return None
    user, db = _get_user_from_token(token)
    try:
        if user_refusal(user) is not None:
            return None
        return str(user.id)
    finally:
        if db is not None:
            db.close()


def email_never_proven(user) -> bool:
    """True when nobody proved ``user``'s email, so the address may not
    stand for the person who owns it.

    /auth/register is the only door that makes an account with a password,
    and it takes the email as typed, proving none of it; the door that
    proves an email (user_for_hevolve_token, from Kong) makes its accounts
    with no password, and a row's email cannot change after it is made.  So
    a password beside an email means the email was never proven.  The ONE
    rule for every place that lets an email stand for its owner: a Hevolve
    login (user_for_hevolve_token) and central's recipe store, whose prompt
    list names an agent's owner by email
    (hart_intelligence_entry._sync_account_email)."""
    return bool(getattr(user, 'password_hash', None))


def user_for_hevolve_token(db, token, email=None, name='', phone_number=''):
    """The account a Hevolve login token proves, found or created: ``(user,
    created)``, or ``(None, False)`` when nothing is proven.

    A Hevolve OTP login hands the client an opaque Kong OAuth2 token; Kong is
    asked which account minted it (kong_identity.email_for_token), and only
    that account's email is used.  ``email``, when given, must be the one the
    token proves (link-hevolve passes the body's email).  The account is
    found by email, the one field the legacy `user` table and User share, or
    created under it.  The ONE place this question is answered: link-hevolve
    mints a JWT on it, and central's API gate admits a phone's turn on it
    (security.middleware), so the two can never disagree about who a token
    is.  Whether the account may act is the caller's question (user_refusal).
    kong_identity.KongBusy passes through: Kong was not asked, so nothing
    is proven or refused, and each caller answers it with login_check_busy.

    An account whose email was never proven (email_never_proven) is never
    the answer: binding the login Kong proves for that email to it would
    hand a stranger who registered someone's email first that person's
    turns (review rv_e97b of f5e4358e2).  Such a login is refused, never
    bound and never given a second account under the same email.
    """
    import re
    from .kong_identity import email_for_token
    from .models import User

    proven = email_for_token(token) if token else None
    if not proven or (email is not None and email != proven):
        return None, False
    user = db.query(User).filter(User.email == proven).first()
    if user and email_never_proven(user):
        # WARNING, not INFO: central logs nothing below it after boot, and
        # this is the trace of an email held by an unproven account.
        logger.warning("Hevolve login refused: its email belongs to a password "
                       "account (user %s), whose email was never proven",
                       user.id)
        return None, False
    if user:
        return user, False
    base = re.sub(r'[^a-z0-9_]', '', (name or phone_number or proven.split('@')[0])
                  .strip().lower().replace(' ', '_')) or 'user'
    username = base
    while db.query(User).filter(User.username == username).first():
        username = f"{base}_{secrets.token_hex(3)}"
    user = User(
        username=username,
        display_name=name or username,
        email=proven,
        user_type='human',
        api_token=generate_api_token(),
        is_verified=True,
    )
    db.add(user)
    db.flush()
    db.commit()
    return user, True


def log_refused_credential(token=None, reason=None) -> None:
    """Say, once, that a request is refused because no way in accepted the
    credential it sent: where, why, and the credential's shape, never the
    credential itself (owner rule H-0711: an error is seen in the log).

    Called where a caller turns _get_user_from_token's None into the
    request's refusal.  A caller for which None is not a refusal (a loopback
    caller that falls back to the desktop's owner, an optional login) does
    not call it, so a request that goes on to succeed logs nothing.
    ``reason`` defaults to the one _get_user_from_token left on g.  A
    request that sent no credential was not refused one, and logs nothing.
    ``token`` defaults to the Bearer the request sent, for a refusal decided
    where the token is not at hand (approver_from_request's callers, the API
    gate's final answer).
    """
    if token is None and has_request_context():
        header = request.headers.get('Authorization', '')
        token = header[7:].strip() if header.startswith('Bearer ') else ''
    if not token:
        return
    where = 'a call outside a request'
    if has_request_context():
        from core.auth_local import client_key
        where = f'{request.method} {request.path} from {client_key()}'
        reason = reason or g.get('token_refusal')
    logger.warning(
        "Refused the credential sent to %s (%s; %d segment(s), %d chars)",
        where, reason or 'unknown', token.count('.') + 1, len(token))


def _sign_in_required(error: str):
    """require_auth's 401: no token, or one that no longer verifies.

    ``needs_sign_in`` is the structured answer a client keys on; the
    ``error`` prose is for people and logs and may change.  Nunba's
    steerOutcome matched the prose and would silently show a raw sentence
    the day it drifted (hart_intelligence_entry already words its own 401
    'Invalid or expired token.', with a period).
    """
    return jsonify({'success': False, 'error': error,
                    'needs_sign_in': True}), 401


def require_auth(f):
    """Decorator: requires valid Bearer token. Sets g.user and g.db.

    Phase 7a: also sets g.tenant_id (from JWT 'tid' claim) and
    g.feature_flags. Cloud deployments enforce that 'tid' is present
    when HEVOLVE_CLOUD_MODE=true; flat/regional pass through with
    g.tenant_id=None which downstream code treats as untenanted
    (NULL match in tenant_id-scoped queries — see plan Part E.1).
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get('Authorization', '')
        # 2026-06-20: when Kong strips the upstream Authorization header
        # after its own pre-auth, HARTOS sees no Bearer but still gets
        # Kong's identity headers.  Route through _get_user_from_token
        # with an empty token so the Kong fallback path inside it runs.
        # The Kong fallback itself is gated on HEVOLVE_TRUST_KONG=true,
        # so flat deployments without Kong continue to reject the
        # missing-header case as before.
        token = ''
        if auth_header.startswith('Bearer '):
            token = auth_header[7:]
        elif os.environ.get('HEVOLVE_TRUST_KONG', '').lower() != 'true':
            return _sign_in_required('Missing or invalid Authorization header')

        user, db = _get_user_from_token(token)
        if user is None and db is not None:
            # A desktop's Social routes only: the owner's approved phone.
            user, refusal = _owner_from_device(db, token)
            if refusal is not None:
                db.close()
                return refusal
        if user is None and token:
            # Only a view marked answered_by_owners_phone (H4, #285).
            user, db = _owners_phone_on_its_ask(f, token, db)
        if user is None:
            if db:
                db.close()
            busy = g.get('token_busy')
            if busy is not None:
                # Kong was not asked: no refusal of the token, so no 401.
                return login_check_busy(busy)
            log_refused_credential(token)
            return _sign_in_required('Invalid or expired token')

        g.user = user
        g.user_id = str(user.id)
        g.db = db
        # Tenant + feature flags. _get_user_from_token sets
        # g.token_tenant_id; we promote it to g.tenant_id for
        # downstream code. In cloud mode, missing tid is fatal.
        tenant_id = getattr(g, 'token_tenant_id', None)
        if os.environ.get('HEVOLVE_CLOUD_MODE', '').lower() == 'true' and not tenant_id:
            db.close()
            return jsonify({
                'success': False,
                'error': 'Tenant required (cloud mode)',
            }), 403
        g.tenant_id = tenant_id
        try:
            from .feature_flags import get_flags_for_tenant
            g.feature_flags = get_flags_for_tenant(db, tenant_id)
        except ImportError:
            g.feature_flags = {}
        try:
            result = f(*args, **kwargs)
            db.commit()
            return result
        except Exception as e:
            if db.is_active:
                db.rollback()
            raise
        finally:
            db.close()

    return decorated


def optional_auth(f):
    """Decorator: attaches user if token present, but doesn't require it.

    Phase 7a: sets g.tenant_id and g.feature_flags identically to
    require_auth, with the addition that anonymous (no-token)
    requests get tenant_id=None (untenanted) and flags from the
    public default set — used by listing/discovery routes that
    don't need a logged-in user but should still respect tenancy
    when a JWT happens to be presented.
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            token = auth_header[7:]
            user, db = _get_user_from_token(token)
            g.user = user
            g.user_id = str(user.id) if user else None
            g.db = db
        else:
            from .models import get_db
            g.user = None
            g.user_id = None
            g.db = get_db()

        g.tenant_id = getattr(g, 'token_tenant_id', None)
        try:
            from .feature_flags import get_flags_for_tenant
            g.feature_flags = get_flags_for_tenant(g.db, g.tenant_id)
        except ImportError:
            g.feature_flags = {}

        try:
            result = f(*args, **kwargs)
            g.db.commit()
            return result
        except Exception as e:
            g.db.rollback()
            raise
        finally:
            g.db.close()

    return decorated


def require_local_or_auth(f):
    """Decorator: loopback callers pass as they are; anyone else needs a user token.

    For routes a local client calls without a session that every HARTOS node
    must ALSO be able to serve to the network. The bundled desktop's own SPA has
    always called the book routes from 127.0.0.1 with no Authorization header;
    once any node serves them, a remote caller must be a known user, scoped to
    their own data. So:

      * local  -> g.user = g.user_id = None; the route decides what a local
                  request may name (a desktop is single-user).
      * remote -> require_auth: g.user / g.user_id identify the caller.

    Composes the two canonical gates -- core.auth_local._is_local_request (the
    same loopback test, TRUSTED_PROXY included, that require_local_or_token
    uses) and require_auth -- rather than re-implementing either.
    """
    remote = require_auth(f)

    @wraps(f)
    def decorated(*args, **kwargs):
        from core.auth_local import _is_local_request
        if _is_local_request():
            g.user = None
            g.user_id = None
            return f(*args, **kwargs)
        return remote(*args, **kwargs)

    return decorated


# The User.role strings that confer elevated authority.  require_admin honors
# 'central' (below), require_moderator honors 'regional'/'central'; the extra
# 'admin'/'moderator' are kept as a conservative superset so a role STRING of
# that name is never treated as an ordinary profile field.  ONE definition,
# imported by sync_engine's role-strip (#59/#65) so the set a sync may set or
# preserve can never drift from the set the authority checks honor.  A new
# privileged role added here is stripped from syncs automatically.
PRIVILEGED_ROLES = frozenset({'central', 'regional', 'admin', 'moderator'})


def require_admin(f):
    """Decorator: requires central (cloud admin) role or is_admin flag."""
    @wraps(f)
    @require_auth
    def decorated(*args, **kwargs):
        refusal = _phone_refusal('Admin')
        if refusal is not None:
            return refusal
        if not holds_central_role(g.user):
            return jsonify({'success': False, 'error': 'Admin access required'}), 403
        return f(*args, **kwargs)
    return decorated


def require_moderator(f):
    """Decorator: requires regional/central role, or is_admin/is_moderator flag."""
    @wraps(f)
    @require_auth
    def decorated(*args, **kwargs):
        refusal = _phone_refusal('Moderator')
        if refusal is not None:
            return refusal
        user_role = getattr(g.user, 'role', None) or 'flat'
        if not (g.user.is_admin or g.user.is_moderator or user_role in ('regional', 'central')):
            return jsonify({'success': False, 'error': 'Moderator access required'}), 403
        return f(*args, **kwargs)
    return decorated


def holds_central_role(user) -> bool:
    """True when ``user`` holds the central (steward) account role: role
    'central', or the is_admin flag UserService.set_user_role keeps in step
    with it.  The ONE check require_central applies, and the one
    voting_rules.is_steward builds on; None is never central."""
    if user is None:
        return False
    return ((getattr(user, 'role', None) or 'flat') == 'central'
            or bool(getattr(user, 'is_admin', False)))


#: Node tiers on which this node's own configuration is the operator's, not
#: every registered user's.  Central only: it serves strangers over the
#: public API host.  Regional is NOT listed: a regional node's own operator
#: holds neither role 'central' nor is_admin (no code path grants either
#: locally; the most such an account can carry is role 'regional' with
#: is_moderator, what UserService.set_user_role writes), so
#: holds_central_role refuses them, and listing regional here locked every
#: regional operator out of their own channels (review of 91a211c9e); who
#: operates a regional node is the owner's ruling, task #124.  Read as the
#: HEVOLVE_NODE_TIER claim alone; the network gate asks
#: node_topology.central_standing (claim plus key proof), which is where a
#: change to how central is decided belongs, not a new reader here.
_OPERATOR_ONLY_TIERS = ('central',)


def may_configure_node(user) -> bool:
    """True when ``user`` may change this node's own configuration: the
    Admin page's device-config tier (channels, settings, identity,
    workflows, Agent Sync).  On central only the operator
    (holds_central_role); on any other tier any signed-in account, the one
    person using the device.  The ONE rule admin_bp's gate
    (integrations/channels/admin/api.py) and require_node_config apply;
    None never may."""
    if user is None:
        return False
    tier = os.environ.get('HEVOLVE_NODE_TIER', 'flat').lower()
    return tier not in _OPERATOR_ONLY_TIERS or holds_central_role(user)


def require_node_config(f):
    """Decorator: a signed-in account that may_configure_node.  For social
    routes the desktop's Admin page offers at its device-config tier, so
    they apply the same rule as admin_bp's gate.  The sign-in step is
    require_auth's, not admin_bp's own token parse, so a few setups differ
    (Kong-stripped bearer on central, cloud mode with no tid, a stored LAN
    api_token on a desktop; review rv_4213 F2)."""
    @wraps(f)
    @require_auth
    def decorated(*args, **kwargs):
        # The owner's approved phone is admitted as the owner, and off
        # central may_configure_node lets any signed-in account through:
        # node configuration stays at the desktop, as for require_admin.
        refusal = _phone_refusal('Admin')
        if refusal is not None:
            return refusal
        if not may_configure_node(g.user):
            return jsonify({'success': False,
                            'error': 'Operator access required on this node'}), 403
        return f(*args, **kwargs)
    return decorated


def require_central(f):
    """Decorator: requires central (cloud admin) role."""
    @wraps(f)
    @require_auth
    def decorated(*args, **kwargs):
        refusal = _phone_refusal('Central')
        if refusal is not None:
            return refusal
        if not holds_central_role(g.user):
            return jsonify({'success': False, 'error': 'Central access required'}), 403
        return f(*args, **kwargs)
    return decorated


def require_regional(f):
    """Decorator: requires regional or central role."""
    @wraps(f)
    @require_auth
    def decorated(*args, **kwargs):
        refusal = _phone_refusal('Regional')
        if refusal is not None:
            return refusal
        user_role = getattr(g.user, 'role', None) or 'flat'
        if user_role not in ('central', 'regional') and not (g.user.is_admin or g.user.is_moderator):
            return jsonify({'success': False, 'error': 'Regional access required'}), 403
        return f(*args, **kwargs)
    return decorated
