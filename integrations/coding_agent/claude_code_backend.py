"""Single source for invoking the resident Claude Code (`claude -p`).

Both consumers call THIS, never `claude -p` directly, so exactly one place
knows the binary, the node's creds, the model, the timeout, kill-on-timeout,
and error shaping:

  * scripts/hart_copilot_daemon.run_claude  -> mode='agentic'   (branch coding)
  * the autogen EXPERT shim (claude_code_endpoint) -> mode='inference'
                                                     (frontier completion)

Extracted from scripts/hart_copilot_daemon.py, where run_claude was inline and
daemon-only. Without this shared primitive, wiring Claude Code as HARTOS's
frontier inference tier would create a SECOND, parallel `claude -p` invocation
beside the copilot's — the parallel-path trap. One backend, two consumers, the
same pattern as one _tool_impls behind several MCP transports.

Pure stdlib at import so both a bare daemon script and the backend can
import it without dragging in heavy deps.  core.subprocess_safe (run_bounded,
the bounded launch every run goes through) is the one import-time exception
and costs nothing.  The egress accounting below
(core.llm_outbound_logger, core.circuit_breaker, security.dlp_engine) is
imported inside invoke_claude, on the call, and each of those modules is
stdlib-only at import too.

Every call is INSPECTED at this one site, because it is the one place the
text leaves the device: scrubbed by the same DLP engine the message bus
applies to its outbound legs, written to the same llm_outbound.jsonl the
llama calls are written to (source 'claude-code'), and fed to the same
provider breaker under CLAUDE_CODE_PROVIDER_KEY.  Measured 2026-09-16 on the
installed desktop before this: 759 outbound records for the day, all
model='local', none for the expert tier -- the httpx hook captures only the
llama ports, the shim's POST fell to its breaker-only passthrough, and a
subprocess is not HTTP -- so the expert prompt (system text, conversation,
tool results) left for Anthropic with no local record, no redaction, and a
lapsed login invisible to the breaker.
"""
import logging
import os
import shutil
import sys
import time

from core.subprocess_safe import run_bounded

logger = logging.getLogger('hartos_copilot')

CLAUDE_BIN = os.environ.get('HART_CLAUDE_BIN', 'claude')

# Branch coding work is a full agent session that may run long; a frontier
# completion is one answer and must not hold a request open for half an hour.
DEFAULT_AGENTIC_TIMEOUT_S = 1800
DEFAULT_INFERENCE_TIMEOUT_S = 180

#: The whole system prompt of an inference-mode run when the caller sends
#: none: an inference endpoint answers, it does not act.
INFERENCE_SYSTEM_PROMPT = (
    "You are an inference engine. Answer the user's message directly "
    "and only. Do not use tools, do not act on the system.")

#: The key this copilot's standing is tracked under in the ONE provider
#: breaker (core.circuit_breaker.llm_provider_breaker).  A key, not a host:
#: the httpx feed keys hosted providers by hostname, and the shim's loopback
#: hostname is the local llama-server's too, so a lapsed Claude login must
#: not open the breaker for the local model.
CLAUDE_CODE_PROVIDER_KEY = 'claude-code'

_no_redactor_warned = False


def invoke_claude(prompt, *, mode='agentic', cwd=None, timeout_s=None,
                  model=None, system=None, extra_args=None):
    """One bounded, headless Claude Code run.

    Returns, on a run that COMPLETED (regardless of exit code):
        {'ok': bool, 'returncode': int, 'stdout': str, 'stderr': str}
    On a failure to run at all (binary missing, timeout, spawn error):
        {'ok': False, 'error': str, 'category': 'notfound'|'timeout'|'other'}

    mode:
      'agentic'   — the copilot's coding runs: full tools, long timeout,
                    cwd = the work repo. Exactly the old run_claude behavior.
      'inference' — a completion for the autogen EXPERT tier: constrained to
                    answer (no tool use), text output, short timeout. The
                    frontier tier wants an ANSWER, not an agent that acts.
    """
    if timeout_s is None:
        timeout_s = (DEFAULT_INFERENCE_TIMEOUT_S if mode == 'inference'
                     else DEFAULT_AGENTIC_TIMEOUT_S)
    if mode == 'inference':
        system = system or INFERENCE_SYSTEM_PROMPT

    # The owner's switch, FIRST, at the one place a `claude -p` is started, so
    # off is off for every consumer (the expert shim's turns and the copilot
    # daemon's branch work) and no path routes around it.  The switch used to
    # gate only claude_code_available(), which the boot-time registration and
    # GET /models consulted and this function did not.  Measured 2026-09-16
    # on the bundled desktop: the owner switched the copilot off in Admin at
    # 15:53:36, and in the six minutes after it 16 expert-tier sessions were
    # written and two `claude.EXE -p` children of Nunba.exe were live, because
    # the backend registered at boot was never re-evaluated and every request
    # that reached the shim spawned.  'off' rides the same ladder as a lapsed
    # subscription: the shim answers 503 and the caller degrades to local.
    reconcile_copilot_switch()
    if not copilot_enabled():
        result = {'ok': False, 'category': 'off',
                  'error': 'the Claude Code copilot is switched off on this node'}
        _account_egress(mode, system, prompt, result, 0.0)
        return result

    # Scrub what LEAVES, record what was ASKED.  The copy handed to `claude -p`
    # goes through the same DLP engine the message bus applies to its
    # PeerLink/Crossbar legs, here on the only path to Anthropic; the local
    # record below keeps the raw text, exactly like the llama records on the
    # same disk (owner, 2026-09-16: a raw record on the owner's own machine
    # is never wrong -- it is the forensic truth; the scrub is for egress).
    # No redactor means no egress -- the OS does not send raw text off-device
    # because a module failed to import (the bus's leg did exactly that, #73).
    try:
        sent_prompt = _scrub_for_egress(prompt)
        sent_system = _scrub_for_egress(system)
    except ImportError as e:
        _warn_no_redactor(e)
        result = {'ok': False, 'category': 'other',
                  'error': 'DLP redactor unavailable; refusing to send text off-device'}
        _account_egress(mode, system, prompt, result, 0.0, status='no-redactor')
        return result

    start = time.monotonic()
    result = _spawn(sent_prompt, mode=mode, cwd=cwd, timeout_s=timeout_s,
                    model=model, system=sent_system, extra_args=extra_args)
    _account_egress(mode, system, prompt, result,
                    (time.monotonic() - start) * 1000.0, scrubbed=True)
    return result


def _scrub_for_egress(text):
    """``text`` as it may leave this device: the ONE egress scrub
    (security.edge_privacy.scrub_text -- structured secrets such as
    ``sk-ant-...`` / ``password=...`` and PII); '' / None unchanged.
    Raises ImportError when a scrubber is not importable -- the caller
    refuses the egress rather than sending raw text."""
    if not text:
        return text
    from security.edge_privacy import scrub_text
    return scrub_text(text)


def _warn_no_redactor(exc):
    global _no_redactor_warned
    if not _no_redactor_warned:
        _no_redactor_warned = True
        logger.warning("copilot egress REFUSED: the DLP redactor "
                       "(security.edge_privacy.scrub_text) is not importable, so no prompt "
                       "leaves this device until it is: %s", exc)
    else:
        logger.debug("copilot egress refused again: no DLP redactor (%s)", exc)


def _account_egress(mode, system, prompt, result, latency_ms, status=None,
                    scrubbed=False):
    """One outbound record + the provider breaker's verdict for one call.

    The record is the same llm_outbound.jsonl line the llama calls write,
    through the logger's public hook for non-httpx callers, with an
    OpenAI-shaped body so the record's body policy applies uniformly and
    source 'claude-code' so it is one grep away from the rest.  ``system``
    and ``prompt`` are the RAW texts the caller asked with -- the record is
    the local forensic truth, as the llama records are -- and ``scrubbed``
    marks that what actually left was the DLP-scrubbed copy (body key
    ``egress``).  Status is the exit code of a run that completed, else the
    failure category ('off', 'notfound', 'timeout', ...), or the explicit
    ``status`` of a refusal that never spawned.

    Only a run that COMPLETED speaks for the provider: a login refusal in its
    stderr feeds the breaker as a failure, a clean exit as a success.  A
    refusal here (switch, redactor) or a spawn failure (binary, timeout) says
    nothing about the account and is not counted.  Never raises; a failure
    to account is logged, not swallowed."""
    try:
        from core.llm_outbound_logger import log_outbound
        from core.circuit_breaker import llm_provider_breaker
        cat = classify_failure(result)
        if status is None:
            status = result['returncode'] if 'returncode' in result else (cat or 'other')
        messages = []
        if system:
            messages.append({'role': 'system', 'content': system})
        messages.append({'role': 'user', 'content': prompt})
        log_outbound({'model': CLAUDE_CODE_PROVIDER_KEY, 'mode': mode,
                      'egress': 'dlp-scrubbed' if scrubbed else 'none',
                      'messages': messages},
                     response_status=status, latency_ms=round(latency_ms, 1),
                     source=CLAUDE_CODE_PROVIDER_KEY)
        if 'returncode' in result:
            if cat is None:
                llm_provider_breaker.record_success(CLAUDE_CODE_PROVIDER_KEY)
            elif cat == 'auth':
                llm_provider_breaker.record_failure(CLAUDE_CODE_PROVIDER_KEY)
    except Exception as e:
        logger.warning("copilot egress not accounted (status=%s): %s", status, e)


def _spawn(prompt, *, mode, cwd, timeout_s, model, system, extra_args):
    """The bounded `claude -p` run itself; text already scrubbed."""
    # Resolved, not the bare name: a service unit or frozen app whose PATH
    # lacks the install dir would otherwise detect the CLI and then fail to
    # spawn it, reporting 'notfound' for a binary this node can see.
    cmd = [_resolve_claude_bin() or CLAUDE_BIN, '-p', prompt]
    if mode == 'inference':
        # Pure completion: text out and NO tools, so it answers rather than
        # acting on the host.
        #
        # --tools "" removes the built-in tools from the model; --allowedTools
        # only withheld PRE-APPROVAL, which is not the same thing.  Measured
        # 2026-09-16 on this desktop, 300 recent expert-tier sessions run with
        # --allowedTools "": 199 contained tool_use blocks, and the model
        # EXECUTED Edit 326x, Grep 374x, Read 267x, Bash 109x, Write 6x --
        # nearly all against Claude Code's own auto-memory directory, whose
        # writes need no approval.  Each "completion" was a small agentic
        # session that read a 25 KB memory index, grepped a 280 KB state file
        # and appended an addendum; and the model re-read its own record of
        # earlier refusals every turn, which is why one goal's refusal held
        # for "the nineteenth consecutive slot".
        #
        # --strict-mcp-config: ignore the mcpServers in settings files, so a
        # completion HARTOS asked for cannot dial back into HARTOS over MCP.
        #
        # --system-prompt REPLACES the harness prompt (memory instructions,
        # CLAUDE.md, tool guidance) instead of appending to it: the caller's
        # system text is the whole system prompt, as an inference endpoint
        # expects, and none of that context is billed into every turn.
        cmd += ['--output-format', 'text', '--tools', '', '--strict-mcp-config']
        cmd += ['--system-prompt', system or INFERENCE_SYSTEM_PROMPT]
    elif system:
        cmd += ['--append-system-prompt', system]
    if model:
        cmd += ['--model', model]
    if extra_args:
        cmd += list(extra_args)

    try:
        # npm installs claude as claude.cmd; launching the .cmd hands the
        # prompt to cmd.exe, which re-parses it (a '" & cmd' in conversation
        # text executed, a newline truncated it).  launch_argv runs the
        # shim's target instead, or refuses text cmd.exe would rewrite.
        from integrations.coding_agent.installer import launch_argv
        cmd = launch_argv(cmd)
    except ValueError as e:
        return {'ok': False, 'error': str(e), 'category': 'other'}
    try:
        # run_bounded, not subprocess.run(timeout=...).  An agentic run starts
        # tool processes of its own; when the timeout passes, subprocess.run
        # kills only claude and then waits, with no timeout, for output pipes
        # a surviving tool process still holds open, so the caller waited as
        # long as that process lived (D35/D36 in core.subprocess_safe;
        # tests/unit/test_claude_launcher_is_bounded.py).  run_bounded kills
        # the whole tree and returns.  It also hides the console window:
        # claude is a console binary, Nunba.exe owns no console, and a bare
        # spawn flashes a cmd window on the user's desktop.
        result = run_bounded(cmd, timeout=timeout_s, cwd=cwd)
    except FileNotFoundError:
        return {'ok': False, 'error': 'claude not on PATH', 'category': 'notfound'}
    except Exception as e:  # never let one bad run take down the caller
        return {'ok': False, 'error': str(e), 'category': 'other'}
    if result.timed_out:
        return {'ok': False, 'error': 'timed out after %ss' % timeout_s,
                'category': 'timeout'}
    return {'ok': result.returncode == 0, 'returncode': result.returncode,
            'stdout': result.stdout or '', 'stderr': result.stderr or ''}


def classify_failure(result):
    """Category of a FAILED invoke_claude result, so the shim can map it to an
    HTTP status that rides dispatch.py's existing fallback ladder:

        'overload' (Anthropic 529 / 'overloaded')  -> 503 (transient, breaker)
        'auth'     (login/unauthorized/expired)     -> 503 (degrade to local)
        'off'      (the owner's switch)             -> 503 (degrade to local)
        'timeout'                                   -> 504
        'notfound' | 'other'                        -> 502

    Returns None if the result is actually a success (ok and rc == 0).
    """
    if result.get('ok'):
        return None
    cat = result.get('category')
    if cat in ('timeout', 'notfound', 'off'):
        return cat
    blob = ((result.get('stderr') or '') + ' '
            + (result.get('error') or '')).lower()
    if '529' in blob or 'overload' in blob:
        return 'overload'
    if any(w in blob for w in (
            'unauthorized', 'authentication', 'not logged in', 'invalid api key',
            'expired', 'please run /login', '401')):
        return 'auth'
    return 'other'


def _resolve_claude_bin():
    """Absolute path to the Claude Code CLI, or '' if this node has none.

    shutil.which alone is not enough, because PATH differs by DEPLOYMENT SHAPE,
    not just by OS. A frozen Nunba desktop app inherits the launcher's PATH; a
    docker service and a HART OS systemd unit start with a minimal one; and the
    installer drops the binary in a per-user directory none of them necessarily
    carry. So: explicit override, then PATH, then the documented install
    locations per platform. Resolving here also means invoke_claude spawns an
    ABSOLUTE path, so detection and invocation can never disagree.
    """
    override = os.environ.get('HART_CLAUDE_BIN', '').strip()
    if override:
        # Verify even an absolute override exists, or a stale HART_CLAUDE_BIN
        # makes claude_code_available() answer True for a binary that is not
        # there and every call fails at spawn time instead of degrading.
        if os.path.isabs(override):
            return override if os.path.isfile(override) else ''
        return shutil.which(override) or ''

    found = shutil.which(CLAUDE_BIN)
    if found:
        return found

    home = os.path.expanduser('~')
    names = ('claude.exe', 'claude.cmd', 'claude') if os.name == 'nt' else ('claude',)
    roots = [
        os.path.join(home, '.local', 'bin'),              # native installer, all OSes
        os.path.join(home, '.claude', 'local'),           # claude-code local install
        os.path.join(home, 'AppData', 'Roaming', 'npm'),  # npm global, Windows
        '/usr/local/bin', '/usr/bin',                     # linux, docker, HART OS
        '/opt/homebrew/bin',                              # macOS apple silicon
    ]
    for root in roots:
        for name in names:
            cand = os.path.join(root, name)
            if os.path.isfile(cand):
                return cand
    return ''


def _claude_config_dir():
    """Where Claude Code keeps its state, honouring the CLI's own override."""
    d = os.environ.get('CLAUDE_CONFIG_DIR', '').strip()
    return d if d else os.path.join(os.path.expanduser('~'), '.claude')


#: The consent whose grant/revoke acts on the copilot switch (consent_service
#: flips set_copilot_enabled on it).  One flag, two writers: the admin page
#: and the owner's answer to an agent's ask.
COPILOT_CONSENT_TYPE = 'copilot_access'


def _copilot_switch_path():
    """The operator's off-switch marker, in Claude's own config dir: present
    means OFF, absent means on, so an install that predates the switch is
    unchanged.

    The marker is how the switch is read, not where the owner's answer is
    kept: that is their copilot_access consent row (switch_copilot,
    consent_service).  A marker that goes missing while the last answer on
    file is a no is put back (reconcile_copilot_switch)."""
    return os.path.join(_claude_config_dir(), 'hartos-copilot.off')


#: The owner's OFF holds in this process though its marker could not be
#: written (a read-only or missing config dir): the refusal stays real until
#: the owner switches the copilot on again.
_copilot_off_unwritten = False

#: The owner switched the copilot ON and that answer could not be recorded
#: (no owner on the node, or the consent store refused the write): an older
#: no on file is not read against it while this process lives, so a consent
#: problem never costs the owner their switch.
_copilot_on_unrecorded = False

#: When the marker is absent, how often the last answer on file is read.
COPILOT_RECONCILE_EVERY_S = 30.0
_reconciled_at = None


def copilot_enabled():
    """MAY this node use the resident Claude Code copilot (as its expert tier,
    and as an MCP client)?  Distinct from claude_code_available(), which is
    CAN it.  HARTOS_COPILOT_ENABLED pins it for headless installs, but only ever
    in the MORE RESTRICTIVE direction: a non-on value still force-DISABLES, while
    an ON pin may no longer override a present marker.

    Why the asymmetry: the marker is how a REVOKED copilot_access consent is
    expressed — revoke_consent -> announce_revocation ->
    ConsentService._copilot_switch_from_consent -> set_copilot_enabled(False)
    writes it.  An env pin that outranked the marker therefore let a revoked
    consent keep running the copilot, and this predicate is the single gate that
    the `claude -p` spawn (invoke_claude), claude_code_available, the MCP bridge
    and the agent daemon all consult — so one env var silently re-enabled all
    four against the human's answer.  An override must never grant what the human
    withdrew; it may only take away.

    Nothing is lost for headless installs: with no marker the node is ALREADY
    enabled, so an ON pin was a no-op there by construction — its only effect was
    the override this removes."""
    env = os.environ.get('HARTOS_COPILOT_ENABLED', '').strip().lower()
    if env and env not in ('1', 'true', 'yes', 'on'):
        return False  # unchanged: an explicit non-on pin disables
    if _copilot_off_unwritten:
        return False  # the owner's OFF, whose marker could not be written
    return not os.path.exists(_copilot_switch_path())


def set_copilot_enabled(enabled):
    """Flip the switch.  Returns the state IN FORCE, which the env pin can
    make differ from the request.  The MCP token is untouched: turning the
    copilot back on needs no client reconfiguration, unlike a token rotation.

    The flip also brings the EXPERT registry in line (ensure_claude_code_
    registered is a two-way sync), so a switched-off copilot is not OFFERED
    to the selectors either: without this the backend registered at boot
    stayed registered and every expert turn still dialled the shim.  invoke_
    claude's own check is the guarantee; this keeps the offer honest.  A
    function-local import: this module stays light for the bare daemon
    script, which never flips the switch."""
    global _copilot_off_unwritten
    path = _copilot_switch_path()
    try:
        if enabled:
            if os.path.exists(path):
                os.remove(path)
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, 'w').close()
        _copilot_off_unwritten = False
    except OSError as e:
        logger.error("set_copilot_enabled(%s): %s", enabled, e)
        if not enabled:
            # Off is still off: an OFF that could not reach the disk used to
            # leave the copilot running.
            _copilot_off_unwritten = True
    now = copilot_enabled()
    logger.info("copilot switched %s%s", 'on' if now else 'off',
                '' if now == enabled else ' (pinned by HARTOS_COPILOT_ENABLED)')
    try:
        from integrations.agent_engine.model_registry import ensure_claude_code_registered
        ensure_claude_code_registered()
    except Exception as e:
        logger.warning("copilot switch: expert registry not synced (the switch "
                       "still holds at invoke_claude): %s", e)
    return now


def switch_copilot(enabled):
    """The owner's switch from a settings page (Nunba's Admin, Integrations,
    Claude Code).  Returns the state IN FORCE, as set_copilot_enabled does.

    The answer is recorded as the owner's copilot_access consent, the way the
    camera and screen toggles record theirs (channels.admin.api
    ._record_feed_consent): ConsentService.record_capability_decision writes
    the row, and its existing hook (_copilot_switch_from_consent) flips the
    marker through set_copilot_enabled.  The row is the durable record: the
    switch used to write the marker alone, and on the owner's desktop an OFF
    of 2026-09-16 was ON again by 2026-11-22 because the file was gone and
    nothing else said OFF.

    Not written from inside set_copilot_enabled: a revoke announces itself by
    calling that function, so it would call itself.  The owner is
    HEVOLVE_OWNER_USER_ID (the settings route carries no user).  With no
    owner, or when the row cannot be written, the marker is flipped directly,
    as before, so a consent problem never costs the owner their switch."""
    global _copilot_on_unrecorded
    enabled = bool(enabled)
    from integrations.agent_engine.capability_setup import setup_owner
    owner = setup_owner()
    if not owner:
        logger.warning("copilot switch: no owner on this node, so the answer "
                       "is kept by the marker alone")
        _copilot_on_unrecorded = enabled
        return set_copilot_enabled(enabled)
    try:
        from integrations.social.consent_service import ConsentService
        from integrations.social.models import db_session
        with db_session(commit=True) as db:
            ConsentService.record_capability_decision(
                db, owner, COPILOT_SWITCH_ACTION, enabled)
    except Exception as e:
        logger.warning("copilot switch: the consent row was not written (%s: "
                       "%s); flipping the marker directly%s", type(e).__name__, e,
                       '. An earlier no on file is not read against this ON '
                       'until this program restarts' if enabled else '')
        _copilot_on_unrecorded = enabled
        return set_copilot_enabled(enabled)
    _copilot_on_unrecorded = False
    if copilot_enabled() != enabled:
        # The hook did not bring the marker in line (or an env pin holds it):
        # the direct flip is the guarantee, and reports what is in force.
        return set_copilot_enabled(enabled)
    return enabled


#: The approval action a copilot switch is recorded under
#: (consent_service.CAPABILITY_CONSENT_TYPES maps it to COPILOT_CONSENT_TYPE).
COPILOT_SWITCH_ACTION = 'copilot'

#: Where the owner switches the copilot, as every refusal and notice says it.
COPILOT_SWITCH_PLACE = 'Admin, Integrations, Claude Code'


def reconcile_copilot_switch(force=False):
    """Put the off marker back when it is missing and the last copilot_access
    answer on file is a no.  True when it switched the copilot off again.

    The marker is one empty file in Claude's config dir, and anything that
    cleans that folder removes it; the owner's answer is their consent row.
    Read the way the camera and screen gates are restored at boot
    (vision_service.restore_feed_answers): the latest answer on this node,
    whoever filed it and under whichever id, stands
    (ConsentService.feed_said_no).  A no that was reopened ("Allow asking
    again") is still the last answer: reopening lets an agent ask, it does
    not switch the copilot on.

    Called where the switch is read for real work: the spawn (invoke_claude),
    the expert registry's sync (model_registry.ensure_claude_code_registered,
    so also at boot) and the MCP bridge's gate.  Cheap: nothing is read while
    the marker is there, and at most every COPILOT_RECONCILE_EVERY_S while it
    is not (``force`` reads now).  The marker file is written here directly,
    never through set_copilot_enabled, which syncs the registry and would
    come back here.  Reads only, so it is safe inside a consent write that is
    still open.

    A store that cannot be read leaves the switch as it is (logged).  A
    marker that cannot be written still switches the copilot off for this
    process.  The owner is told once per mismatch, with where to turn it
    back on."""
    global _reconciled_at, _copilot_off_unwritten
    path = _copilot_switch_path()
    if _copilot_off_unwritten or _copilot_on_unrecorded or os.path.exists(path):
        return False
    now = time.monotonic()
    if (not force and _reconciled_at is not None
            and now - _reconciled_at < COPILOT_RECONCILE_EVERY_S):
        return False
    _reconciled_at = now
    try:
        from integrations.social.consent_service import ConsentService
        from integrations.social.models import db_session
        with db_session(commit=False) as db:
            said_no = ConsentService.feed_said_no(db, COPILOT_CONSENT_TYPE)
    except Exception as e:
        logger.warning("copilot switch: the last copilot_access answer could "
                       "not be read (%s: %s); the switch is left as it is",
                       type(e).__name__, e)
        return False
    if not said_no:
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, 'w').close()
        kept = 'its marker was put back'
    except OSError as e:
        _copilot_off_unwritten = True
        kept = (f'its marker could not be written ({type(e).__name__}: '
                f'{e.strerror or e}), so it is off until this program restarts')
    logger.warning("copilot switch: the off marker %s was missing although the "
                   "last copilot_access answer on file is a no; the copilot is "
                   "switched off again (%s)", path, kept)
    _tell_owner_copilot_is_off_again()
    return True


def _tell_owner_copilot_is_off_again():
    """One notice to the owner that their OFF was found undone and is back,
    with where to turn the copilot on.  Never raises."""
    from integrations.agent_engine.capability_setup import setup_owner
    owner = setup_owner()
    if not owner:
        logger.warning("copilot switch: no owner on this node to tell")
        return
    try:
        from integrations.social.consent_service import tell_a_no_was_put_back
        tell_a_no_was_put_back(
            owner, COPILOT_CONSENT_TYPE,
            "The Claude Code copilot was found switched on although your last "
            "answer was off (its off marker was missing). It is switched off "
            f"again. To turn it on, use {COPILOT_SWITCH_PLACE}.")
    except Exception as e:
        logger.warning("copilot switch: the owner was not told (%s: %s)",
                       type(e).__name__, e)


def claude_code_available():
    """True if this node can actually run Claude Code: the binary resolves AND
    an authorized credential store exists. The EXPERT-tier registration gates
    on this so a logged-out node simply LACKS a local-frontier model (and falls
    back to hive experts / local), rather than registering a backend that 503s
    on every call.

    Deliberately agnostic of OS and of deployment shape, because HARTOS ships
    bundled inside Nunba, as a standalone docker image, and as HART OS itself,
    and those authenticate differently:

      env token     a container or HART OS unit is configured this way and has
                    no home-directory state at all
      config dir    the desktop case; CLAUDE_CONFIG_DIR overrides the location
      keychain      macOS keeps the OAuth token in the login Keychain, so a
                    logged-in mac has a config dir and NO credentials file.
                    Requiring the file made every mac look logged out.

    The previous version read os.environ['HOME'] directly. HOME is a POSIX
    variable that Windows does not set, so this returned False on every Windows
    node no matter what, two lines before it would have found the credentials
    sitting right there. Measured on a Windows node with a working, logged-in
    CLI: which() resolved claude.EXE, ~/.claude/.credentials.json existed, and
    this still answered False.
    """
    if not copilot_enabled() or not _resolve_claude_bin():
        return False

    # A key or OAuth token is a first-class auth path for the CLI, and is how a
    # container or a HART OS service unit is normally configured.
    for var in ('ANTHROPIC_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN'):
        if os.environ.get(var, '').strip():
            return True

    cdir = _claude_config_dir()
    for name in ('.credentials.json', 'credentials.json'):
        if os.path.exists(os.path.join(cdir, name)):
            return True

    if os.path.exists(os.path.join(os.path.expanduser('~'), '.claude.json')):
        return True

    # macOS: the token lives in the Keychain, not on disk. A config dir plus a
    # resolvable binary is the honest signal there; a stale one degrades to a
    # 401 at call time, which classify_failure already maps cleanly.
    return sys.platform == 'darwin' and os.path.isdir(cdir)
