"""Browser Research — single dispatch surface.

ALL tool invocations enter through `dispatch()`.  No parallel path.

Responsibilities (in order):
  1. Resolve the right per-platform script.
  2. Domain allowlist check (fail-closed).
  3. Consent gate (T2 only; T3 is public read, no consent needed).
  4. Invoke the script.
  5. Audit log (always — success and failure).
  6. Annotate response with connection_mechanism for agent transparency.

C1 ships YouTube_Transcript + Read_Webpage (T3 only).  T2 dispatch paths land
with their respective scripts in C4+.
"""
import logging
from typing import Any, Optional

from . import audit, domain_allowlist

logger = logging.getLogger('browser_research.tools')


# Tool → (script_module, action) wiring.
# YouTube_Transcript is the only T3 tool that belongs here — it has a distinct
# data source (captions/cc endpoint), not generic URL scraping.
# Generic URL fetch is intentionally NOT in this dispatcher: the canonical tool
# is `data_extraction_from_url` in core/agent_tools.py:1008, which already
# delegates to Crawl4AI → integrations/web_crawler.py.  Re-routing through
# browser_research would create a parallel path.
_TOOL_ROUTES: dict[str, tuple[str, str]] = {
    'YouTube_Transcript':  ('youtube',     'transcript'),
    # T2 routes — dispatched by `platform` arg.  Tool name → script wires the
    # CANONICAL action (search/timeline/post); the script module is resolved
    # at dispatch time from the `platform` kwarg.  See `dispatch()` below.
    'Search_Platform':     ('__per_platform__', 'search'),
    'Read_Timeline':       ('__per_platform__', 'timeline'),
    'Post_As_User':        ('__per_platform__', 'post'),
    # An agent's OWN browser profile (one per mailbox; scripts/agent_browser,
    # driver.ensure_agent_browser).  Owner 2026-11-27: headless page actions
    # and a window for the screen.
    'Agent_Browser_Open':   ('agent_browser', 'open_page'),
    'Agent_Browser_Read':   ('agent_browser', 'read_page'),
    'Agent_Browser_Click':  ('agent_browser', 'click'),
    'Agent_Browser_Type':   ('agent_browser', 'type_text'),
    'Agent_Browser_Window': ('agent_browser', 'open_window'),
}


# Allowed platforms for the per-platform routes.  Every name here MUST have
# both a scripts/<name>.py module and a domain_allowlist entry.  The guard is
# the drift test in tests/unit/test_browser_research.py — this comment used to
# claim a drift-guard that no code performed, and 'douyin' sat in this set
# from the start with no scripts/douyin.py behind it, so dispatch got past the
# known-platform check and died in importlib, refusing with a raw ImportError
# instead of naming the platforms that do work (removed 2026-11-11).
_PER_PLATFORM_ALLOWED = {
    'twitter', 'reddit', 'linkedin',
    'bilibili', 'xiaohongshu', 'weibo',
}


def _resolve_db_session():
    """Best-effort lookup of a SQLAlchemy session usable by ConsentService.

    Tries (in order):
      1. Flask request-scoped session via flask.g (when called inside a request)
      2. integrations.social._db_helpers.get_session() / SessionLocal()
      3. hevolve_database.session.SessionLocal()
    Returns None if none are available (dispatcher falls back to consent denied).
    """
    # 1. Flask g.db (request-scoped)
    try:
        from flask import g, has_request_context
        if has_request_context() and getattr(g, 'db', None) is not None:
            return g.db
    except Exception:
        pass
    # 2. social db helpers
    for modpath, attr in (
        ('integrations.social._db_helpers', 'get_session'),
        ('integrations.social._db_helpers', 'SessionLocal'),
        ('hevolve_database.session', 'SessionLocal'),
    ):
        try:
            mod = __import__(modpath, fromlist=[attr])
            fn = getattr(mod, attr, None)
            if fn is None:
                continue
            sess = fn() if callable(fn) else fn
            if sess is not None:
                return sess
        except Exception:
            continue
    return None


def list_tools() -> list[dict]:
    """Public introspection — what's wired in this build."""
    return [
        {'name': name, 'script': route[0], 'action': route[1]}
        for name, route in sorted(_TOOL_ROUTES.items())
    ]


def dispatch(
    tool: str,
    user_id: str,
    *,
    url: Optional[str] = None,
    language: str = 'en',
    platform: Optional[str] = None,
    query: Optional[str] = None,
    target_handle: Optional[str] = None,
    handle: Optional[str] = None,
    consent_check=None,
    **extra: Any,
) -> dict:
    """Run a tool by name.  Returns dict response; never raises.

    `consent_check(user_id, scope) -> bool` injected to keep this module
    independent of consent_service at import time (and trivially testable).
    For T2 tools (Search_Platform / Read_Timeline / Post_As_User), the
    `platform` kwarg picks the script module.
    """
    route = _TOOL_ROUTES.get(tool)
    if route is None:
        return {
            'success': False,
            'error': f'unknown tool: {tool!r}. known: {sorted(_TOOL_ROUTES)}',
        }
    script_name, action = route

    # T2 per-platform dispatch — resolve script_name from `platform` kwarg.
    if script_name == '__per_platform__':
        if not platform or platform not in _PER_PLATFORM_ALLOWED:
            return {
                'success': False,
                'error': f'tool {tool!r} requires platform kwarg from '
                         f'{sorted(_PER_PLATFORM_ALLOWED)}; got {platform!r}',
            }
        # Consent gate — T2 platforms need explicit user grant.
        # Real ConsentService.check_consent(db, user_id, consent_type, scope, agent_id)
        # is the canonical API — needs a SQLAlchemy session.  Dispatcher is
        # transport-agnostic (in-process + Flask), so we lazy-resolve a db
        # session from whatever's available and fail-closed if neither works.
        if consent_check is None:
            def _default_check(uid, scope):
                try:
                    from integrations.social.consent_service import ConsentService
                    db = _resolve_db_session()
                    if db is None:
                        return False
                    return ConsentService.check_consent(
                        db, str(uid),
                        consent_type='cloud_capability',
                        scope=scope, agent_id=None,
                    )
                except Exception as exc:
                    logger.debug('consent check failed (%s) — denying', exc)
                    return False
            consent_check = _default_check
        scope = f'web_research:{platform}'
        if not consent_check(user_id, scope):
            audit.append(
                user_id=user_id, tool=tool, platform=platform,
                connection_mechanism='consent_denied', success=False,
                error=f'consent missing for scope {scope!r}',
            )
            # A refusal in core.tool_refusal's fields (status 'refused', its
            # note), so the agent tool that hands this on raises it
            # (raise_if_refused, D2); the card and the error stay for the
            # HTTP route.
            from core.tool_refusal import RETRY_LATER, refusal_fields
            return {
                'success': False,
                'error': f'consent required: grant {scope!r} via /admin/web-research',
                'liquid_ui': {
                    'type': 'consent_prompt',
                    'scope': scope,
                    'platform': platform,
                },
                **refusal_fields(
                    tool, 'consent_required',
                    f"reading {platform} needs the person's consent "
                    f"({scope}), and it is not given",
                    "The person can grant it on the consent card now showing, "
                    "or under Admin, Web research",
                    retry=RETRY_LATER),
            }
        script_name = platform

    # Domain allowlist gate (T3 web_generic accepts any URL by allowlist design).
    # The refusal carries the reason (rv_br3 on 506273cc7: it named only the
    # URL; owner rule 2026-11-09: every refusal says what was wrong).
    why = domain_allowlist.url_refusal(script_name, url) if url is not None else None
    if why is not None:
        audit.append(
            user_id=user_id,
            tool=tool,
            platform=script_name,
            connection_mechanism='blocked',
            success=False,
            error=f'url not allowed ({why}): {url}',
        )
        from core.tool_refusal import refusal_fields
        return {
            'success': False,
            'error': f'url not allowed for script {script_name!r}: {why} ({url})',
            # The kind, as the agent_browser script names its own refusals,
            # so a caller can say whether a retry helps (rv_br5 on 9103f437a).
            'reason': 'not_web_address',
            # A refusal the agent tool raises (raise_if_refused, D2).
            **refusal_fields(
                tool, 'not_a_web_address',
                f"the address {url} is not allowed here: {why}",
                "Use another address: the reason says what was wrong with "
                "this one"),
        }

    # T3 tools — public reads, no consent needed.  T2 routes will add a
    # consent_check call here when they land (C4+).

    # Lazy script import — keeps cx_Freeze tracer happy and avoids
    # circular imports if a script ever needs to import back into the package.
    try:
        if script_name == 'youtube':
            from .scripts import youtube as script_mod
        else:
            # Per-platform scripts: twitter / reddit / linkedin / bilibili / ...
            from importlib import import_module
            script_mod = import_module(f'{__package__}.scripts.{script_name}')
    except ImportError as exc:
        audit.append(
            user_id=user_id, tool=tool, platform=script_name,
            connection_mechanism='unavailable', success=False, error=str(exc),
        )
        return {'success': False, 'error': f'script not available: {exc}'}

    handler = getattr(script_mod, action, None)
    if handler is None:
        return {'success': False, 'error': f'script {script_name!r} has no action {action!r}'}

    # Build kwargs — only pass what the script's action accepts.
    kwargs: dict[str, Any] = {}
    if action == 'transcript':
        if url is not None:
            kwargs['url'] = url
        kwargs['language'] = language
    elif action == 'search':
        if query is None:
            return {'success': False, 'error': 'search requires `query` kwarg'}
        kwargs['query'] = query
        if handle is not None:
            kwargs['handle'] = handle
    elif action == 'timeline':
        if target_handle is None:
            return {'success': False, 'error': 'timeline requires `target_handle` kwarg'}
        kwargs['target_handle'] = target_handle
        if handle is not None:
            kwargs['viewer_handle'] = handle
    elif action == 'post':
        # Write-side gate: dry_run MUST default True.  First call returns a
        # preview liquid_ui card; the agent must re-invoke with dry_run=False
        # after the user explicitly confirms.  Same canonical preview-confirm
        # pattern as Invite_Friend / book_ride / channel_send.
        content = extra.pop('content', None)
        if content is None:
            return {'success': False, 'error': 'post requires `content` kwarg'}
        dry_run = extra.pop('dry_run', True)
        kwargs['content'] = content
        kwargs['dry_run'] = bool(dry_run)
        if handle is not None:
            kwargs['handle'] = handle
    else:
        if url is not None:
            kwargs['url'] = url
    kwargs.update(extra)

    try:
        result = handler(**kwargs)
    except Exception as exc:
        logger.exception('script %s.%s raised', script_name, action)
        audit.append(
            user_id=user_id, tool=tool, platform=script_name,
            connection_mechanism='error', success=False, error=str(exc),
        )
        return {
            'success': False,
            'error': f'script raised: {type(exc).__name__}: {exc}',
        }

    if not isinstance(result, dict):
        result = {'success': True, 'value': result}

    audit.append(
        user_id=user_id,
        tool=tool,
        platform=script_name,
        connection_mechanism=result.get('connection_mechanism', 'unknown'),
        success=bool(result.get('success', False)),
        details={'url': url} if url else None,
        error=result.get('error'),
    )
    return result
