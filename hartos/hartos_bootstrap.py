"""HARTOS framework bootstrap — single entry point for consuming apps.

Consuming apps (Nunba desktop, HART OS, cloud Hevolve, embedded edge,
future React Native bridge) call ``bootstrap(app, config=None)`` ONCE
after their Flask app is created.  That single call owns the entire
HARTOS init lifecycle:

  1. Flask setup-lock bypass — lets deferred blueprint registration
     succeed despite Flask serving concurrent requests.
  2. ``init_social(app)`` — HARTOS social subsystem (gamification, mcp,
     sharing, games, discovery, channel admin, dashboard, tracker, fleet
     update, regional host, sync, audit, content gen, learning, theme,
     thought experiments, coding agent blueprints).
  3. Core ``social_bp`` (auth, users, posts, feed, comments).
  4. ``distributed_agent_bp``.
  5. ``blueprint_registry.register_all_blueprints`` (marketplace,
     benchmarks, robotics, hive, compute optimizer, ...).
  6. DB init + migrations.
  7. Consumer hook — any consumer-app-specific blueprints (Nunba's
     ``kids_media_routes`` / ``upload_routes`` / ``db_routes``) get
     registered here, INSIDE the same setup-lock-bypass window so they
     don't hit Flask's "you can't register after first request" guard.
  8. Channel adapters (config-driven + env-var-driven + always-on web).
  9. Agent engine (daemon, goal seeding, world model, baselines).

Idempotent: a second call from the same process is a no-op.
Non-blocking: spawns one daemon thread named ``hartos-bootstrap`` and
returns immediately.

Consumer apps MUST NOT import any of:

  - ``integrations.social.init_social``
  - ``integrations.social.api.social_bp``
  - ``integrations.distributed_agent.distributed_agent_bp``
  - ``integrations.blueprint_registry.register_all_blueprints``
  - ``integrations.social.models.init_db``
  - ``integrations.social.migrations.run_migrations``
  - ``integrations.channels.flask_integration.init_channels``
  - ``integrations.agent_engine.init_agent_engine``

Use ``hartos_bootstrap.bootstrap(app, config)`` instead.  CI guards in
consumer repos enforce this — see Nunba's
``tests/test_hartos_facade_only.py`` for the AST-walking pattern.

Why a facade: prior to this module the consumer (Nunba ``main.py``)
hand-coded the init sequence, knew about the Flask setup-lock dance,
and called every HARTOS sub-init directly.  Every time HARTOS added a
new init step, Nunba had to be edited to match — and four 240s+
boot-deadlock incidents (2026-04-19, 2026-04-26, 2026-04-28×2) all
traced back to that leaky abstraction.  With this facade, HARTOS owns
its own bootstrap order, locking, retry, and degradation-on-failure.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import types
from typing import Any, Callable, Mapping, Optional

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# Module-level idempotency state (single bootstrap per process)
# ─────────────────────────────────────────────────────────────────────────
_BOOTSTRAP_LOCK = threading.Lock()
_BOOTSTRAP_THREAD: Optional[threading.Thread] = None
_BOOTSTRAP_DONE = False


def is_bootstrap_complete() -> bool:
    """True once ``bootstrap()``'s internal thread has finished.

    Useful for health-check endpoints that want to surface init state.
    """
    return _BOOTSTRAP_DONE


def get_bootstrap_thread() -> Optional[threading.Thread]:
    """Return the bootstrap thread (or None if bootstrap was never called)."""
    return _BOOTSTRAP_THREAD


def _install_api_gate(app) -> None:
    """Step 1b: the API gate on the host app, the socket other machines reach
    (security.middleware.install_api_gate).  A boot must not die here, but a
    node serving without its gate has to say so where an operator looks."""
    try:
        from security.middleware import install_api_gate
        install_api_gate(app)
    except Exception as e:
        logger.critical(f"HARTOS API gate not installed on the host app: {e}")


#: A phone whose device ask is already on file re-shows its one card at most
#: this often, however often it re-dials (each re-dial is a HELLO: a DB read
#: and, past this, a consent event).  Its first ask spends the shared announce
#: budget; repeats spend this per-key allowance instead (#187 R5).
_REASK_EVERY_SECONDS = 30.0
_reask_at: dict = {}            # device public key -> when its card was last re-shown
_reask_lock = threading.Lock()
_reask_clock = time.monotonic   # a seam for tests


def _reask_due(public_key: str) -> bool:
    """True (and noted) when this key's card may be re-shown now.  Entries
    older than the window go on the way in, so the table holds only keys
    seen in the last _REASK_EVERY_SECONDS."""
    now = _reask_clock()
    with _reask_lock:
        for key in [k for k, at in _reask_at.items() if now - at >= _REASK_EVERY_SECONDS]:
            del _reask_at[key]
        if public_key in _reask_at:
            return False
        _reask_at[public_key] = now
        return True


def _admit_by_phone_code(db, owner: str, verdict: dict) -> bool:
    """Grant the phone that showed the code its owner typed here, when the
    token just verified proves it did: typing the code was their yes, newer
    than a Block.  A phone allowed already is granted again: the box that
    took the code waits for its consent.granted.  False leaves the verdict
    as it is."""
    from integrations.channels.security import phone_code
    from integrations.social.auth import device_token_name, device_token_user
    from integrations.social.consent_service import ConsentService, device_scope
    from security.node_integrity import get_public_key_hex
    claims = verdict.get('claims') or verdict.get('payload') or {}   # 'payload' when allowed
    account = device_token_user(claims)
    if not claims.get('pair') or account != str(owner):
        return False
    key = verdict['public_key']
    return phone_code.admit(
        claims['pair'], key, account, get_public_key_hex(),
        lambda: ConsentService.grant_consent(
            db, owner, 'device_access', scope=device_scope(key),
            paired_user_id=account, label=device_token_name(claims)))


def _install_device_verifier() -> None:
    """Step 1c: the verifier a phone's PeerLink HELLO is checked with (HARTOS
    #111): the same verify_device_jwt the API gate uses, against the same
    device_access grant, injected into core.peer_link so core never imports
    integrations.  A node with no owner (central) refuses every device HELLO,
    as its gate admits no device."""
    try:
        from core.peer_link.link_manager import get_link_manager
        from integrations.social.auth import (
            file_device_access_ask, verify_device_jwt)
        from integrations.social.consent_service import (
            ConsentService, device_fingerprint, device_scope)
        from integrations.social.models import db_session

        def verify(token: str, peer_address: str) -> dict:
            from integrations.agent_engine.capability_setup import setup_owner
            owner = setup_owner()
            if not owner:
                return {'status': 'invalid'}
            with db_session(commit=True) as db:
                verdict = verify_device_jwt(db, token, owner)
                if (verdict.get('status') in ('ok', 'pending', 'denied')
                        and _admit_by_phone_code(db, owner, verdict)):
                    verdict = verify_device_jwt(db, token, owner)
                if verdict.get('status') == 'pending':
                    from integrations.social.discovery import _check_announce_rate
                    peer_host = peer_address.rsplit(':', 1)[0]
                    # A phone already asked about re-dials on every backoff;
                    # its repeat re-shows the one card (at most every
                    # _REASK_EVERY_SECONDS) and costs no shared budget.
                    # That matters on the relay, where every phone's address
                    # is 'relay' and all share one budget (#187 R5).
                    asked = ConsentService.ask_on_file(
                        db, owner, 'device_access',
                        scope=device_scope(verdict['public_key']))
                    if asked is not None:
                        if _reask_due(verdict['public_key']):
                            file_device_access_ask(
                                db, owner, verdict['public_key'],
                                verdict.get('claims') or {})
                    elif _check_announce_rate(peer_host):
                        file_device_access_ask(
                            db, owner, verdict['public_key'],
                            verdict.get('claims') or {})
                    else:
                        logger.warning('device PeerLink ask from %s not filed: rate limit',
                                       peer_host)
            if verdict.get('status') == 'ok':
                verdict['peer_id'] = device_fingerprint(verdict['public_key'])
            return verdict

        get_link_manager().set_device_verifier(verify)
    except Exception as e:
        logger.critical(f"PeerLink device verifier not installed: {e}")


def _install_peer_admission_ask() -> None:
    """Step 1d: the owner's say on a peer that signed nothing.

    Enforcement mode is a flag, and until today it decided this alone and
    silently: unset (the state of this desktop and of 192.168.0.15, both
    measured 2026-09-21) it ADMITTED an unsigned peer, and the fix that
    makes the default 'hard' would REFUSE one just as silently.  The owner
    ruled against both -- "do not gulp, the consent shd be shown when a flag
    gates a useful logic" -- so the refusal files the canonical ask instead,
    the way a phone's 'pending' verdict already does one screen away.

    Same seam as the device verifier and for the same reason: core.peer_link
    must not import integrations.  Scope is the peer's HOST, because an
    unsigned peer has no key to name and the card must not pretend
    otherwise.  A node with no owner (central) asks nobody and admits
    nobody.
    """
    try:
        from core.peer_link.link_manager import get_link_manager
        from integrations.social.consent_service import ConsentService
        from integrations.social.models import db_session

        def ask(peer_id: str, peer_address: str) -> bool:
            from integrations.agent_engine.capability_setup import setup_owner
            owner = setup_owner()
            if not owner:
                return False
            host = (peer_address or '').rsplit(':', 1)[0] or 'unknown'
            named = f' calling itself {peer_id[:8]}' if peer_id else ''
            with db_session(commit=True) as db:
                return ConsentService.check_or_request(
                    db, owner, 'peer_admission', scope=f'peer:{host}',
                    reason=(f'A computer at {host}{named} asks to link with '
                            f'this one. It signed nothing, so it has proved '
                            f'no identity: allowing trusts whatever answers '
                            f'at that address on your network.'))

        get_link_manager().set_peer_admission_ask(ask)
    except Exception as e:
        logger.critical(f"PeerLink admission ask not installed: {e}")


def _install_peer_link_relay() -> None:
    """Step 1e: put this node on the PeerLink relay (core.peer_link.relay),
    after the verifier and the admission ask so the first relayed HELLO meets
    the same gates as a websocket one.  The rung a phone or a peer reaches
    from behind any NAT; every frame after the handshake is end-to-end
    encrypted.  Central hosts the router and is not a relay endpoint.
    Non-blocking: the session joins in the background and rejoins on loss."""
    try:
        from security.key_delegation import get_node_tier
        if get_node_tier() == 'central':
            return
    except Exception as e:
        # Tier unreadable: a node that is not central is the common case, and
        # the relay only carries what the existing gates admit.
        logger.debug(f"PeerLink relay: node tier unreadable ({e}); joining")
    try:
        from core.peer_link.relay import start_relay_hub
        if start_relay_hub() is None:
            logger.info("PeerLink relay not started (switched off or no WAMP client)")
    except Exception as e:
        logger.warning(f"PeerLink relay not started: {e}")


def _device_services_window(installing: bool) -> None:
    """Steps 1c to 5d as one window to a phone.  While this node installs
    what a phone's link rides on (the device verifier, the mobile adapter
    and its 'mobile_paths', the file channel) a device HELLO is refused
    'not_ready' and the phone re-dials (core.peer_link.link); after them,
    however they went, device HELLOs are answered again.

    Why: a phone keeps the hello_ack's capabilities for its whole session.
    Measured 2026-10-19 13:11:57 on the installed desktop: a HELLO acked
    24 s before step 5c got capabilities with no mobile_paths, and every
    Reel Studio turn after it was refused on the phone ("not served
    (not_answered)") until the link was remade.  Opening the window failing
    leaves the old behaviour; closing it failing is said, since it would
    leave every device HELLO refused."""
    try:
        from core.peer_link.link_manager import get_link_manager
        if installing:
            get_link_manager().device_services_pending()
        else:
            get_link_manager().device_services_ready()
    except Exception as e:
        logger.warning("PeerLink device-services window not %s: %s",
                       'opened' if installing else 'closed', e)


def _install_mobile_adapter(app) -> None:
    """Step 5c: a person's own phone's cloud API calls, answered by this
    desktop over the device link (integrations.mobile_adapter), one alias
    row per call, through the API gate on the app the row names (``app``,
    whose gate _install_api_gate put on it, or HARTOS's own app for a HARTOS
    row; integrations.mobile_adapter.aliases.on_host).  After the route steps,
    so the rows it claims are routes those apps serve.  Central answers the
    cloud calls itself and is not a device's desktop."""
    try:
        from security.key_delegation import get_node_tier
        if get_node_tier() == 'central':
            return
    except Exception as e:
        logger.debug(f"Mobile adapter: node tier unreadable ({e}); installing")
    try:
        from integrations.mobile_adapter.adapter import install
        if not install(app):
            logger.warning("Mobile adapter not installed: phones keep every call on the cloud")
    except Exception as e:
        logger.warning(f"Mobile adapter not installed: {e}")


def _install_file_channel() -> None:
    """Step 5d: a person's own phone's files to and from this desktop, over
    the device link (core.peer_link.file_channel; owner ruling U3, option A):
    clips, logo and song audio into core.user_file_store, the reels it makes
    back out.  It also applies the store's retention once per boot.  Central
    is no person's desktop and keeps no one's files."""
    try:
        from security.key_delegation import get_node_tier
        if get_node_tier() == 'central':
            return
    except Exception as e:
        logger.debug(f"File channel: node tier unreadable ({e}); installing")
    try:
        from core.peer_link.file_channel import install
        if not install():
            logger.warning("File channel not installed: a phone cannot send this "
                           "desktop its clips")
    except Exception as e:
        logger.warning(f"File channel not installed: {e}")


def bootstrap(
    app,
    config: Optional[Mapping[str, Any]] = None,
) -> Optional[threading.Thread]:
    """Initialise HARTOS on the given Flask app.

    Idempotent.  Non-blocking.  Returns the bootstrap thread (already
    started, daemon=True) on the first call, or ``None`` on subsequent
    calls (since the work has already been kicked off).

    Args:
        app: Flask application instance.
        config: Optional consumer-tuning mapping.  Recognised keys:

            ``device_id`` (str)
                Unique device identifier for channel adapters.

            ``default_user_id`` (int, default ``10077``)
                user_id passed to channel adapters.

            ``default_prompt_id`` (int, default ``8888``)
                prompt_id passed to channel adapters.

            ``backend_chat_url`` (str, default ``http://localhost:5000/chat``)
                Full URL used by channel adapters as the agent endpoint.

            ``register_consumer_routes`` (callable taking ``app``)
                Called inside the setup-lock-bypass window, AFTER
                ``social_bp`` + ``distributed_agent_bp`` but BEFORE
                ``blueprint_registry.register_all_blueprints`` and DB
                init — matches legacy ``_deferred_social_init``
                ordering exactly.  Use this to register consumer-
                specific Flask blueprints / routes (e.g. Nunba's
                kids_media / kids_recommendation / upload_routes /
                db_routes).

            ``on_bootstrap_complete`` (callable, no args)
                Called inside the bootstrap thread AFTER
                ``init_agent_engine`` and BEFORE the setup-lock bypass
                is lifted.  Used to kick off consumer-side post-init
                work that must serialise after HARTOS imports settle —
                e.g. Nunba's
                ``routes.hartos_backend_adapter.start_hartos_init_background``
                Tier-1 chat-dispatcher thread, which imports
                ``hart_intelligence`` and would otherwise race on the
                package import lock.

            ``mode`` (str, default ``flat``)
                One of ``flat`` / ``regional`` / ``central`` /
                ``embedded``.  Reserved for future per-mode tuning;
                currently informational only.

    Returns:
        The bootstrap thread on first call; ``None`` on subsequent
        idempotent re-calls.
    """
    global _BOOTSTRAP_THREAD

    with _BOOTSTRAP_LOCK:
        if _BOOTSTRAP_THREAD is not None:
            return None
        cfg = dict(config or {})
        t = threading.Thread(
            target=_run_bootstrap,
            args=(app, cfg),
            daemon=True,
            name='hartos-bootstrap',
        )
        _BOOTSTRAP_THREAD = t

    t.start()
    return t


# ─────────────────────────────────────────────────────────────────────────
# Internal implementation
# ─────────────────────────────────────────────────────────────────────────


def _run_bootstrap(app, cfg: dict) -> None:
    """Bootstrap sequence body — runs in the ``hartos-bootstrap`` thread.

    Step order is preserved bit-for-bit from the legacy
    ``Nunba/main.py::_deferred_social_init`` (2026-04-19 → 2026-04-28)
    so this refactor is a pure relocation, not a behaviour change.
    Specifically:

      1. setup-lock bypass ON
      1b. the API gate on the host app (security.middleware.install_api_gate),
          added 2026-09-14: the host app is the socket other machines reach
      2. init_social
      3. social_bp + distributed_agent_bp
      4. consumer routes (Nunba: kids_media / kids_recommendation /
         upload_routes / db_routes)
      5. blueprint_registry.register_all_blueprints
      5b. A2A protocol routes (/a2a/*) — added 2026-08-22; previously only
          the standalone hart_intelligence_entry path registered these,
          so bundled nodes served the SPA shell to every peer directory
          fetch (see _init_a2a_server)
      5c. the mobile adapter (integrations.mobile_adapter) -- added
          2026-10-06: a phone's cloud calls answered by the routes above,
          over the device link
      5d. the file channel (core.peer_link.file_channel) -- added
          2026-10-13: a phone's clips in and its reels out, over the same
          device link, beside the adapter (the other device door)
          (1c to 5d are one window to a phone: a device HELLO meanwhile is
          refused 'not_ready' and re-dialled -- _device_services_window,
          added 2026-10-19)
      6. init_db + run_migrations
      7. channel adapters (config + env-var + web)
      8. init_agent_engine
      9. on_bootstrap_complete consumer callback (e.g. Tier-1 chat
         adapter kickoff — runs WHILE setup-lock is still bypassed
         AND after agent_engine, matching legacy sequencing exactly)
     10. setup-lock bypass OFF

    Any sub-init failure logs with context but never aborts the chain
    — the legacy code wrapped each step in its own try/except for the
    same reason (degraded boot is preferable to no boot).
    """
    global _BOOTSTRAP_DONE
    try:
        bypass_active = _enable_setup_lock_bypass(app)
        try:
            # The gate first.  It covers every route on the app, including
            # the ones registered below (see _install_api_gate).
            _install_api_gate(app)
            _device_services_window(True)
            _install_device_verifier()
            _install_peer_admission_ask()
            _install_peer_link_relay()
            _init_social_subsystem(app)
            _register_core_blueprints(app)
            _run_consumer_hook(app, cfg)
            _register_hive_blueprints(app)
            # Route registration — must stay inside the setup-lock-bypass
            # window with the other route steps.  See _init_a2a_server for
            # why the bundle needs this (peers got the SPA shell for /a2a/*).
            _init_a2a_server(app, cfg)
            _install_mobile_adapter(app)
            _install_file_channel()
            _device_services_window(False)
            _init_database(cfg)
            _init_channel_adapters(app, cfg)
            # IMPORTANT: spawn hevolveai BEFORE the agent-engine subsystem
            # so the WorldModelBridge eager-init sees an HEVOLVEAI_API_URL
            # already set in the parent env (the supervisor exports it).
            # Otherwise the bridge locks itself into http_disabled=True
            # and the WAMP 0x05 hivemind channel handler never attaches.
            _init_hevolveai_subprocess(cfg)
            _init_agent_engine_subsystem(app)
            _init_livekit_supervisor(cfg)
            _init_whatsapp_supervisor(cfg)
            _run_on_bootstrap_complete(cfg)
        finally:
            if bypass_active:
                _disable_setup_lock_bypass(app)
            # Closed again here: a step that raised past its own guard
            # must not leave every device HELLO refused 'not_ready'.
            _device_services_window(False)

        _BOOTSTRAP_DONE = True
        logger.info("HARTOS bootstrap complete")
    except Exception as e:
        logger.error(f"HARTOS bootstrap failed: {e}", exc_info=True)
        # Still mark done so health checks don't hang forever on failure;
        # individual sub-init failures are logged with their own context.
        _BOOTSTRAP_DONE = True


# ─── Step 1: Flask setup-lock bypass ────────────────────────────────────


_setup_lock_bypass = threading.local()


def _enable_setup_lock_bypass(flask_app) -> bool:
    """Override Flask 3.x ``_check_setup_finished`` to honour a bypass flag.

    Background: Flask 3.x's ``full_dispatch_request`` re-sets
    ``_got_first_request = True`` on every request.  A one-shot reset
    is insufficient because the React SPA polls ``/backend/health``,
    ``/api/guest-id``, etc. every few seconds — between our reset and
    the first deferred ``register_blueprint`` call, a poll request
    re-engages the lock.

    Fix: install a per-app ``_check_setup_finished`` that respects a
    thread-local bypass flag.  Only the bootstrap thread sets the flag;
    request-dispatch threads don't, so production-time mutation guards
    remain intact for any post-bootstrap stray ``register_*`` calls.

    Returns ``True`` on success.  Failure is non-fatal — the lock simply
    stays in place and any deferred registration that hits it logs the
    exception via the per-call ``try/except`` in each ``_register_*``
    helper below.
    """
    try:
        setattr(flask_app, '_got_first_request', False)

        def _patched_check(self, f_name):
            if getattr(_setup_lock_bypass, 'active', False):
                return
            if self._got_first_request:
                raise AssertionError(
                    f"The setup method '{f_name}' can no longer be called"
                    " on the application. It has already handled its first"
                    " request, any changes will not be applied consistently."
                )

        flask_app._check_setup_finished = types.MethodType(
            _patched_check, flask_app,
        )
        _setup_lock_bypass.active = True
        return True
    except Exception as e:
        logger.debug(f"Flask setup-lock bypass install skipped: {e}")
        return False


def _disable_setup_lock_bypass(flask_app) -> None:
    """Clear the thread-local bypass flag.  Flask's setup-lock semantics
    return to normal for any post-bootstrap stray ``register_*`` calls,
    matching Flask's intended invariant."""
    _setup_lock_bypass.active = False


# ─── Idempotent blueprint registration helpers ─────────────────────────


def _has_bp(app, name: str) -> bool:
    try:
        return name in getattr(app, 'blueprints', {})
    except Exception:
        return False


def _safe_register_bp(app, bp, *, name_hint: str = '') -> bool:
    """Idempotent ``app.register_blueprint``.  Returns True if newly
    registered, False if already present or if registration raised."""
    try:
        bp_name = getattr(bp, 'name', None) or name_hint
        if bp_name and _has_bp(app, bp_name):
            return False
        app.register_blueprint(bp)
        return True
    except Exception as e:
        logger.debug(
            f"blueprint {name_hint or getattr(bp, 'name', '?')} "
            f"register failed: {e}",
        )
        return False


# ─── Step 2: HARTOS social subsystem ────────────────────────────────────


def _init_social_subsystem(app) -> None:
    """Run ``init_social(app)`` — registers gamification/mcp/sharing/games/
    discovery/admin/channel_user/dashboard/tracker/fleet_update/
    regional_host/sync/audit/content_gen/learning/theme/thought_experiments/
    coding_agent blueprints.

    Failure here is non-fatal: ``social_bp`` and the rest still register
    in subsequent steps, and the app degrades gracefully.
    """
    try:
        from integrations.social import init_social
        init_social(app)
        logger.info("HARTOS init_social() completed")
    except Exception as e:
        logger.warning(
            "HARTOS init_social() failed (non-fatal; "
            f"social_bp will still register): {e}"
        )


# ─── Step 3 & 4: Core blueprints ────────────────────────────────────────


def _register_core_blueprints(app) -> None:
    """Register ``social_bp`` (auth/users/posts/feed/comments) and
    ``distributed_agent_bp`` (distributed coding agent endpoints).

    Each is independent — failure of one does not block the others.
    """
    try:
        from integrations.social.api import social_bp
        if _safe_register_bp(app, social_bp, name_hint='social'):
            logger.info(
                "Social core blueprint (social_bp) registered — "
                "/api/social/posts, /auth/*, /users, /feed live"
            )
    except Exception as e:
        logger.warning(f"Social core blueprint registration failed: {e}")

    try:
        from integrations.distributed_agent import distributed_agent_bp
        _safe_register_bp(app, distributed_agent_bp,
                          name_hint='distributed_agent')
    except Exception:
        # Distributed agent is optional — many consumers don't enable it.
        pass


# ─── Step 5: Hive blueprint registry ────────────────────────────────────


def _register_hive_blueprints(app) -> None:
    """Run the canonical hive-blueprint registry — registers marketplace,
    benchmarks, robotics, hive, compute_optimizer, etc."""
    try:
        from integrations.blueprint_registry import register_all_blueprints
        result = register_all_blueprints(app)
        logger.info(
            f"HARTOS blueprints: {len(result['registered'])} registered, "
            f"{len(result['skipped'])} skipped: {result['registered']}"
        )
    except Exception as e:
        logger.warning(f"HARTOS blueprint registry failed: {e}")


def _init_a2a_server(app, cfg: dict) -> None:
    """Register the Google A2A surface (``/a2a/agents``, ``/a2a/<id>/...``).

    Until 2026-08-22 these routes were registered ONLY at
    ``hart_intelligence_entry.py:1572`` — module-level code the bundled build
    never imports — so a bundled Nunba served the SPA shell (200 text/html)
    for every ``/a2a/*`` path.  Peers then failed exactly as measured on the
    LAN: ``peer_reuse.discover_peer_agent`` got HTML where it expected the
    agent directory and raised ``Expecting value: line 1 column 1`` from
    ``resp.json()`` (its ``status_code != 200`` guard cannot catch an HTML
    200).  Net effect: cross-node agent/recipe exchange never worked from a
    bundled node — this node advertised agents nobody could fetch.

    Zero-regression by construction:
      * Skips when an A2A server already exists in-process (the standalone
        ``hart_intelligence_entry`` path registered it first — do not
        double-register).
      * Skips when the app already carries any ``/a2a/`` rule, so a repeat
        bootstrap call can never hit Flask's duplicate-endpoint error.
      * Same degrade-on-failure contract as every other step here.

    ``base_url`` feeds only the agent-card ``url`` field.  The routes live on
    the CONSUMER app, which serves on ``NUNBA_PORT`` (main.py:560, default
    5000) — not on ``get_port('backend')``, which is the standalone HARTOS
    port and is exactly the drift that filled the peer table with dead
    ``localhost:6777`` rows.  ``a2a_base_url`` in cfg lets a consumer that
    fronts itself (proxy, tunnel) advertise the outward URL instead.
    """
    try:
        from integrations.google_a2a import (
            initialize_a2a_server, get_a2a_server, register_all_agents,
        )
    except Exception as e:
        logger.warning(f"A2A protocol unavailable (import failed): {e}")
        return
    try:
        _srv = get_a2a_server()
        if _srv is not None and getattr(_srv, 'app', None) is app:
            logger.info("A2A server already initialized on this app — skipping")
            return
        if _srv is not None:
            # A server exists but on a DIFFERENT Flask app.  Measured live
            # 2026-08-22: hart_intelligence_entry's module-level init (Tier-1
            # chat adapter import, HIE:1572) registered /a2a on HIE's own
            # internal app — which no port serves in bundled mode — and set
            # the singleton first.  Skipping here on the bare singleton left
            # :5000 answering the SPA shell for /a2a/* on any boot where the
            # import won the race (it lost it on the previous boot, which is
            # why the same build served JSON then).  The app being SERVED
            # wins: register there too, and let initialize_a2a_server point
            # the singleton at it.
            logger.info(
                "A2A server exists on a different app — registering on the "
                "served app as well")
        if any(str(r.rule).startswith('/a2a/') for r in app.url_map.iter_rules()):
            logger.info("A2A routes already present on app — skipping")
            return
        base_url = (cfg.get('a2a_base_url')
                    or f"http://localhost:{os.environ.get('NUNBA_PORT', '5000')}")
        initialize_a2a_server(app, base_url=base_url)
        logger.info(f"A2A protocol routes registered (base_url={base_url})")
        try:
            register_all_agents()
            logger.info("A2A dynamic agents registered")
        except Exception as e:
            # Directory routes still serve with zero cards; peers see an
            # empty-but-valid JSON directory rather than the SPA shell.
            logger.warning(f"A2A agent registration failed (routes still up): {e}")
    except Exception as e:
        logger.warning(f"A2A protocol init failed: {e}")


# ─── Step 6: DB + migrations ────────────────────────────────────────────


def _init_database(cfg: dict) -> None:
    """Run ``init_db()`` then ``run_migrations()``.

    Both are heavy I/O — safe to defer here since chat hot-path doesn't
    touch the social DB until the user opens the social tab.
    """
    try:
        from integrations.social.models import init_db
        init_db()
        db_path = cfg.get('nunba_db_path') or '<engine default>'
        logger.info(f"hart-backend DB initialised: {db_path}")
    except Exception as e:
        logger.warning(f"hart-backend init_db failed: {e}")

    try:
        from integrations.social.migrations import run_migrations
        run_migrations()
    except Exception as e:
        logger.warning(f"hart-backend migrations: {e}")


# ─── Step 7: Consumer hook ──────────────────────────────────────────────


def _run_consumer_hook(app, cfg: dict) -> None:
    """Call the consumer-supplied route registration callback (if any).

    Consumer-app-specific blueprints (Nunba's ``kids_media_routes`` /
    ``upload_routes`` / ``db_routes``) belong here — INSIDE the
    setup-lock-bypass window so Flask doesn't reject them, but separated
    from HARTOS framework concerns so future consumers (HART OS, cloud
    Hevolve, embedded) don't have to inherit Nunba-specific routes.
    """
    hook = cfg.get('register_consumer_routes')
    if not callable(hook):
        return
    try:
        hook(app)
    except Exception as e:
        logger.warning(f"Consumer route registration hook failed: {e}")


# ─── Step 8: Channel adapters ───────────────────────────────────────────


def _init_channel_adapters(app, cfg: dict) -> None:
    """Bring up the channel adapter subsystem and auto-activate channels
    from the saved admin config + present env-vars + always-on web.

    Heavy SDK modules (telegram, discord, whatsapp, slack, signal — each
    ~30-80 MB) are only loaded if credentials are actually present.  The
    in-process ``web`` adapter is always registered.
    """
    try:
        from core.port_registry import get_local_backend_url
        from integrations.channels.flask_integration import init_channels

        backend_url = cfg.get('backend_chat_url')
        if not backend_url:
            # get_local_backend_url() probes which port is actually
            # LISTENING (backend:6777 for a standalone server, flask:5000
            # for the bundled desktop app serving HARTOS in-process) —
            # the previous hardcoded get_port("backend") always pointed
            # at :6777, which is dead in bundled mode. Every inbound
            # channel message (web/Telegram/Discord/WhatsApp/...) posted
            # to that dead port and silently fell back to "Sorry, an
            # unexpected error occurred." — same resolver already used by
            # FlaskChannelIntegration's own default + the dispatch Tier-2
            # fallback (core/port_registry.py's docstring on that
            # function), just not wired in here.
            backend_url = get_local_backend_url() + '/chat'

        channels = init_channels(app, {
            'agent_api_url': backend_url,
            'default_user_id': cfg.get('default_user_id', 10077),
            'default_prompt_id': cfg.get('default_prompt_id', 8888),
            'device_id': cfg.get('device_id'),
        })

        # Mount the ONE generic inbound-webhook endpoint that serves every
        # webhook-based channel (line/messenger/instagram/twitter/viber/
        # wechat/zalo/google_chat...).  Registered here, inside the same
        # setup-lock-bypass window as the blueprints, so Flask accepts the
        # url rule before the first request.  Non-fatal on failure.
        try:
            channels.register_webhook_routes(app)
        except Exception as _wh_e:
            logger.warning(
                "Inbound channel webhook routes NOT registered; webhook-based "
                "channels cannot receive messages on this node: %s", _wh_e)

        # Auto-activate channels saved in admin config
        activated_from_cfg = 0
        try:
            from integrations.channels.admin.api import get_api
            from integrations.channels.agent_tools import ANNOUNCE_ONLY_KEY
            for ch_type, ch_cfg in get_api()._channels.items():
                # An entry that only holds an announcement target: the
                # channel runs from the environment or a saved binding, which
                # start it below.  Activated here it would be built without
                # its credential (for WhatsApp, the identity-less adapter
                # _RESTORE_EXCLUDED rules out).
                if ch_cfg.get(ANNOUNCE_ONLY_KEY):
                    continue
                if ch_cfg.get('enabled', True):
                    tok = ch_cfg.get('token') or ch_cfg.get('api_key')
                    if channels.register_channel(ch_type, token=tok):
                        activated_from_cfg += 1
        except Exception as e:
            logger.warning("Admin-config channels NOT activated: %s", e,
                           exc_info=True)

        # Env-var channels are registered by channels.start() below, from
        # FlaskChannelIntegration._ENV_FALLBACKS -- the one list
        # register_channel itself reads.  This function used to keep its own
        # five-entry dict whose names disagreed with it: SIGNAL_SERVICE_URL
        # was passed as Signal's phone number, and WHATSAPP_ACCESS_TOKEN built
        # the identity-less WhatsApp adapter _RESTORE_EXCLUDED rules out.

        # `web` adapter is in-process, cheap, always register
        if 'web' not in (channels.registry._adapters or {}):
            channels.register_channel('web')

        channels.start()
        logger.info(
            f"Channel adapters initialised "
            f"({activated_from_cfg} from config, web; env channels via start())"
        )
    except Exception as e:
        logger.warning("Channel adapters NOT started; no channel will send or "
                       "receive on this node: %s", e, exc_info=True)


# ─── Step 9: Agent engine ───────────────────────────────────────────────


def _init_hevolveai_subprocess(cfg: dict) -> None:
    """Spawn the HevolveAI API server as a managed subprocess.

    Pairs with the WorldModelBridge eager-init in
    ``_init_agent_engine_subsystem``: this function exports
    ``HEVOLVEAI_API_URL`` and starts the child BEFORE the bridge is
    constructed, so the bridge takes the HTTP path and attaches the
    WAMP 0x05 hivemind channel handler at boot.

    Lifecycle:
      * Windows: child is bound to a Job Object with
        ``KILL_ON_JOB_CLOSE`` so it dies when Nunba dies (clean exit,
        Task Manager kill, or crash).
      * POSIX: ``start_new_session`` + atexit terminate hook.

    Resource governor accounting: the child's PID is registered via
    ``ResourceGovernor.register_subprocess('hevolveai', pid)`` so the
    HARTOS monitor surfaces it in stats.

    Idempotent: subsequent calls return the same supervisor.  Disable
    via ``HEVOLVE_SKIP_HEVOLVEAI_SPAWN=1`` (e.g. when HevolveAI is
    hosted out-of-process on a different box).
    """
    try:
        from integrations.agent_engine.hevolveai_supervisor import (
            start_supervisor as _hevolveai_start)
        info = _hevolveai_start()
        if info.get('should_run', True) is False:
            logger.info(
                "hevolveai supervisor skipped: %s",
                info.get('reason', 'opted out'))
            return
        logger.info(
            "hevolveai supervisor started: port=%s job_object_bound=%s",
            info.get('port'), info.get('job_object_bound'))
    except Exception as e:
        logger.warning(f"hevolveai subprocess init failed: {e}")


def _init_agent_engine_subsystem(app) -> None:
    """Initialise the HARTOS agent engine — daemon thread, goal seeding,
    world model, baselines.  Idempotent inside ``init_agent_engine``
    itself (added 2026-04-28) so re-entry is harmless.

    Eager-wakes the WorldModelBridge singleton at the end so the WAMP
    ``hivemind`` 0x05 channel handler is attached AT BOOT instead of
    only on first inbound message — fixes a chicken-and-egg deadlock
    where Direction A (publish skill) needed the bridge attached, but
    the bridge was lazy-initialised on Direction B (inbound). Without
    eager-init, the bridge stays dormant on every Nunba boot because
    no peer ever sends the first message.
    """
    try:
        from integrations.agent_engine import init_agent_engine
        init_agent_engine(app)
        logger.info("Agent engine initialised")
    except Exception as e:
        logger.warning(f"Agent engine init failed: {e}")

    # Eager bridge wake-up. Construction is cheap (queues + stats);
    # _init_in_process() tries to find the in-process HiveMind and
    # falls back to HTTP-disabled mode if none is running — that's
    # fine here, the bridge SINGLETON existing is what registers the
    # WAMP 0x05 channel handler so federation traffic can flow.
    # NOTE: if there's no in-process hevolveai agent, the bridge sits
    # in "no-op" mode (HTTP disabled in bundled builds). Federation
    # publishing only resumes once an IntegratedRealtimeAgent is alive
    # in the same process — see the separate step-2 wiring task.
    try:
        from integrations.agent_engine.world_model_bridge import get_world_model_bridge
        _bridge = get_world_model_bridge()
        logger.info(
            "WorldModelBridge eager-init done "
            f"(in_process={getattr(_bridge, '_in_process', False)}, "
            f"http_disabled={getattr(_bridge, '_http_disabled', True)})"
        )
    except Exception as e:
        logger.warning(f"WorldModelBridge eager-init skipped: {e}")


# ─── Step 8b: LiveKit SFU supervisor (regional/flat only) ────────────


def _init_livekit_supervisor(cfg: dict) -> None:
    """Spawn the embedded LiveKit SFU on regional/flat HARTOS nodes.

    Architecture intent: PeerLink + WebRTC mesh handle ≤4-participant
    calls (P2P, no SFU).  LiveKit is the FALLBACK SFU for >4-participant
    calls and AgentVoiceBridge rendezvous, hosted by regional nodes for
    their tenants.  Central HARTOS does NOT run an SFU (sync /
    federation / backup-restore only) — the supervisor short-circuits
    when ``HEVOLVE_DEPLOY_MODE=central`` or ``LIVEKIT_DISABLE=1``.

    Idempotent: subsequent calls return the same supervisor instance.
    Failure to start logs a warning but never aborts bootstrap; clients
    fall back to P2P mesh until the SFU is reachable.
    """
    try:
        from integrations.social.livekit_supervisor import start_supervisor
        info = start_supervisor()
        if info.get('should_run'):
            logger.info(
                "LiveKit supervisor: %s (running=%s, url=%s, binary=%s)",
                info.get('mode'), info.get('running'),
                info.get('url'), info.get('binary_path'))
        else:
            logger.info(
                "LiveKit supervisor: skipped (%s) — calls use P2P mesh",
                info.get('reason') or info.get('mode'))
    except Exception as e:
        logger.warning(f"LiveKit supervisor init failed: {e}")
    # A person's own phone reaches this SFU's signal port, and this node's
    # speech-to-text socket, over its device link
    # (integrations.social.livekit_link).  Installed whether or not the SFU
    # runs (#253, owner 10 Dec: "streaming in all desktop paired mode ...
    # everywhere"): install() offers LiveKit tunnels and calls only where the
    # SFU is served, and the 'stt' tunnel where speech-to-text is served.
    try:
        from integrations.social.livekit_link import install as install_tunnel
        if not install_tunnel():
            logger.info("Phone tunnel not offered at boot: no SFU here and no "
                        "speech-to-text socket yet (it is offered if that "
                        "socket starts)")
    except Exception as e:
        logger.warning(f"LiveKit tunnel not installed: {e}")


def _init_whatsapp_supervisor(cfg: dict) -> None:
    """Spawn the embedded Baileys gateway so WhatsApp works without
    a separate WAHA Docker install on the user's machine.

    Sister of _init_livekit_supervisor — same pattern, same lifecycle:
      - Idempotent
      - Deploy-mode gated (skips on central; runs on flat/regional)
      - Operator override via WHATSAPP_API_URL / WHATSAPP_AUTOSTART
      - Failure logs a warning but never aborts bootstrap; the existing
        adapter falls back to the operator's WHATSAPP_API_URL when the
        local gateway isn't running.
    """
    try:
        from integrations.social.whatsapp_supervisor import start_supervisor
        info = start_supervisor()
        if info.get('running'):
            logger.info(
                "WhatsApp supervisor: running (port=%s, pid=%s)",
                info.get('port'), info.get('pid'))
        else:
            logger.info(
                "WhatsApp supervisor: skipped (%s)",
                info.get('reason') or info.get('last_error') or 'unknown')
    except Exception as e:
        logger.warning(f"WhatsApp supervisor init failed: {e}")


# ─── Step 9: on_bootstrap_complete consumer callback ─────────────────


def _run_on_bootstrap_complete(cfg: dict) -> None:
    """Run the consumer-supplied ``on_bootstrap_complete`` callback (if any).

    Runs INSIDE the bootstrap thread (so it is sequenced after
    ``init_agent_engine`` and before the setup-lock bypass is lifted —
    matches legacy ``_deferred_social_init`` ordering bit-for-bit).
    Used by Nunba to kick off ``start_hartos_init_background()`` (the
    Tier-1 chat-dispatcher import thread) AFTER HARTOS bootstrap's own
    imports have settled, so the two threads do not race on the
    ``hart_intelligence`` per-package import lock.
    """
    cb = cfg.get('on_bootstrap_complete')
    if not callable(cb):
        return
    try:
        cb()
    except Exception as e:
        logger.warning(f"on_bootstrap_complete callback failed: {e}")


# The credentials this module reads from the environment.  A value the
# owner stored in the vault is delivered there for these names
# (hartos.ai_key_vault.reads_from_env); tests/unit/
# test_env_secrets_declared.py fails on a secret read not declared.
ENV_SECRETS = (
    'DISCORD_BOT_TOKEN',
    'SLACK_BOT_TOKEN',
    'TELEGRAM_BOT_TOKEN',
    'WHATSAPP_ACCESS_TOKEN',
)
