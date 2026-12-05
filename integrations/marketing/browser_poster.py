"""Generic browser-driven posting — Bridge Phase 1c (#62).

Post to ANY platform that has a web composer through the user's LOGGED-IN
browser, via the VLM agentic loop.  This GENERALIZES the credential-free publish
path: previously only a standalone LinkedIn script
(_drops_ready/post_linkedin_vlm.py) could drive a browser post.  Here the
SINGLE-SOURCE per-platform composer URLs (``marketing.intents``) are wired into
the SINGLE-SOURCE browser driver (``vlm.local_loop.run_local_agentic_loop``) so
"post content to channel X via the logged-in browser" works for
twitter / linkedin / reddit / hackernews / … with NO per-platform code.

Use when a channel has no API-adapter credentials but the user is logged in to it
in their desktop browser.  External posts must be operator-consent-gated by the
CALLER (the marketing goal), exactly like ``marketing_tools.post_to_channel``.
"""
import logging
import sys

logger = logging.getLogger('hevolve_social')


def _host_os() -> str:
    """The OS the VLM loop will control (the local desktop running HARTOS)."""
    if sys.platform.startswith('win'):
        return 'windows'
    if sys.platform == 'darwin':
        return 'macos'
    return 'linux'


def post_to_platform_via_browser(platform, body=None, code=None,
                                 user_id='system', prompt_id='browser_post',
                                 tier='inprocess', max_eta=600,
                                 tool='post_to_channel_via_browser'):
    """Open ``platform``'s web composer in the logged-in browser and publish.

    Resolves the composer URL + default body from ``marketing.intents`` (single
    source) and runs the post through ``vlm.local_loop.run_local_agentic_loop``.

    Returns ``{ok, platform, code, status, detail}`` — ``ok`` is True only when
    the loop reports success.  ``ok=False`` (with ``error``) for an unknown
    platform or one with no browser composer (e.g. whatsapp → use its adapter).

    A post it cannot make (those two, the loop failing, the loop ending
    without publishing) also carries ``tool``'s refusal fields
    (core.tool_refusal.refusal_fields: status 'refused', its code, retry and
    note), so the tool that hands it on raises it (raise_if_refused, D2;
    #370 item 12).  The loop's own status is then under 'browser_status'.
    """
    from core.tool_refusal import RETRY_AFTER_FIX, RETRY_LATER, refusal_fields
    from integrations.marketing.intents import get_intents
    intents = get_intents(platform)
    if not intents:
        error = (f'no canonical intent for platform {platform!r} '
                 f'(see marketing/intents.py)')
        composers = ', '.join(sorted({i.platform for i in get_intents()
                                      if i.intent_url}))
        return {'ok': False, 'platform': platform, 'error': error,
                **refusal_fields(
                    tool, 'no_such_platform', error,
                    f"Call it with channel set to a platform that has a web "
                    f"composer: {composers}", retry=RETRY_AFTER_FIX)}

    intent = next((i for i in intents if code and i.code == code), intents[0])
    if not intent.intent_url:
        error = (f'{platform} has no browser composer URL — use its '
                 f'channel adapter (e.g. whatsapp_adapter) instead')
        return {'ok': False, 'platform': platform, 'code': intent.code,
                'error': error,
                **refusal_fields(
                    tool, 'no_web_composer', error,
                    f"Post on {platform} with post_to_channel, which uses its "
                    f"channel adapter", retry=RETRY_AFTER_FIX)}

    text = (body or intent.body_text or '').strip()
    # Carry the intent's own notes into the instruction.
    #
    # The line below used to assert flatly that the URL "opens the <platform>
    # post composer".  That holds for twitter/reddit, whose intent URLs ARE
    # composers, and is simply false for the ones where it isn't: Instagram
    # has no share-intent URL at all, so its intent_url is the site root and
    # the agent has to click Create itself.  Told the composer was already
    # open, the agent looks for a text box that isn't there.
    #
    # `notes` is the single place each intent already records that caveat
    # (intents.py), so pass it through instead of restating per platform here.
    notes = (intent.notes or '').strip()
    instruction = (
        f"Open this URL in the web browser: {intent.intent_url}\n"
        f"This is the {platform} posting surface; the user is already logged in.\n"
        + (f"Important notes about {platform}: {notes}\n" if notes else "")
        + (f"If the composer text is empty, type EXACTLY this and change nothing:\n{text}\n"
           if text else "")
        + "Then click the Post / Tweet / Submit button to publish it. "
          "Stop as soon as the post is published."
    )
    message = {
        'instruction_to_vlm_agent': instruction,
        'enhanced_instruction': instruction,
        'user_id': str(user_id),
        'prompt_id': str(prompt_id),
        'os_to_control': _host_os(),
        'max_ETA_in_seconds': int(max_eta),
    }

    try:
        from integrations.vlm.local_loop import run_local_agentic_loop
        result = run_local_agentic_loop(message, tier=tier) or {}
    except Exception as e:
        # A refusal, not the executor's plain-exception answer: the browser
        # failing may clear with no one acting, so the agent may call again
        # later (RETRY_LATER), where a plain raise tells it never to repeat.
        # The exception's type stays in the note and its traceback in this log.
        logger.warning(f"browser post to {platform} failed: {e}", exc_info=True)
        return {'ok': False, 'platform': platform, 'code': intent.code,
                'error': str(e),
                **refusal_fields(
                    tool, 'browser_failed',
                    f"the browser on this machine could not post to "
                    f"{platform}: {type(e).__name__}: {e}",
                    "Nothing was posted. Call it again later, once the "
                    "browser on this machine works", retry=RETRY_LATER)}

    status = str(result.get('status', 'unknown')).lower()
    out = {
        'ok': status in ('success', 'done', 'completed'),
        'platform': platform,
        'code': intent.code,
        'status': status,
        'detail': result.get('extracted_responses'),
    }
    if not out['ok']:
        # The loop ended without publishing: a refusal, whose status takes
        # the key, so the loop's own word is kept under browser_status.
        out['browser_status'] = status
        out.update(refusal_fields(
            tool, 'not_published',
            f"the browser did not finish the post on {platform} (the loop "
            f"ended '{status}')",
            f"Look at {platform} before posting it again: the post may be "
            f"there in part or whole", retry=RETRY_LATER))
    return out
