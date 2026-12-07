"""Canonical tool-execution logging decorator (#509 unification).

Originally defined inline at `create_recipe.py:329` and applied as
`@log_tool_execution` on ~40 tool functions across
`core/agent_tools.py` and `integrations/channels/agent_tools.py`.  Moved
here so the *autogen registration chokepoint*
(`core.labeled_autogen_function.register_labeled_function`) can reuse it
without dragging the heavy `create_recipe` module in as a dependency.

Behavior preserved verbatim from the original:
  - Sync vs async branching via inspect.iscoroutinefunction(func).
  - Logs entry with args+kwargs.
  - Coerces non-string returns to str (autogen contract).
  - Sync wrapper: if the underlying func accidentally returns a
    coroutine, drives it to completion via get_event_loop().
  - On exception (D2, commit B: one failure contract): a tool that cannot
    do its call raises core.tool_refusal.ToolRefused, any other exception
    is an API error.  On autogen's path the wrapper lets it through to the
    executor's one catch (hartos.helper.executor_refusal); on LangChain's
    (plain_errors=True) it answers itself.  Both answer with refusal_for
    below and write one record per failed call (log_refused_call).  It
    used to answer "Tool execution failed: {json}" (LangChain: the first
    200 characters of the error), a second shape beside the executor's.

#509 extension: emits a per-tool UI status
(`publish_chat_stage('tool_call', text=<TOOL_LABELS[name] or fallback>)`)
BEFORE invoking the function, so the chat spinner shows tool-specific
verb text (e.g. "Searching CRM…") instead of staying on generic
"Thinking…".  The emit is best-effort: failures are LOGGED at warning
level (no silent gulp per user directive 2026-05-11), never block the
tool.

Per CLAUDE.md Gate 4 (no parallel paths) this is THE single canonical
home for tool-execution logging + per-tool UI emit.  `create_recipe.py`
re-exports `log_tool_execution` for backward compatibility with the
existing 40+ decorator sites.  LangChain's `_with_tool_logging` in
`hart_intelligence_entry.py` (#114) now DELEGATES here via the
`name=` parameter (a LangChain `Tool` carries a `.name` distinct from
`func.__name__`) and `plain_errors=True` (its agent_executor runs no
catch of ours, so the wrapper answers a failure itself) — one tool-log
impl, no parallel path.
"""
from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
import inspect
import logging
import traceback
from functools import partial, wraps
from typing import get_type_hints

# Module-level tool_logger named "agent_logger" — matches the legacy
# logger create_recipe.py:284 configured with a RotatingFileHandler.
# When that file is imported (which always happens at HARTOS boot)
# the handler is attached; this module just looks up the same logger.
tool_logger = logging.getLogger("agent_logger")

# Local fallback logger for the UI-emit warning channel (kept distinct
# from agent_logger so emit-failure warnings don't drown the per-tool
# success/error stream).
_emit_logger = logging.getLogger(__name__)


def _emit_tool_call_stage(tool_name: str) -> None:
    """Emit the canonical per-tool UI status event.

    Best-effort: catches and LOGS any failure (publish_chat_stage import
    error, transport error, missing thread-local context) so the tool
    invocation is never blocked by an emit issue.  Per user directive
    2026-05-11: exceptions are logged at warning level, never silently
    swallowed.
    """
    try:
        from core.constants import TOOL_LABELS, generic_tool_label
        from core.peer_link.crossbar_publish import publish_chat_stage
        from hartos.threadlocal import thread_local_data

        user_id = thread_local_data.get_user_id() or ''
        request_id = thread_local_data.get_request_id() or ''
        if user_id:
            publish_chat_stage(
                'tool_call',
                user_id=str(user_id),
                request_id=str(request_id),
                text=TOOL_LABELS.get(tool_name, generic_tool_label(tool_name)),
            )
        else:
            _emit_logger.debug(
                "[tool_logging] %s invoked with no chat context; "
                "UI emit skipped",
                tool_name,
            )
    except Exception:
        _emit_logger.warning(
            "[tool_logging] UI emit for %s failed",
            tool_name, exc_info=True,
        )


def _session_suffix() -> str:
    """`" for session: <user_id>_<prompt_id>"`, or '' when there is no context.

    WHY (measured live 2026-09-09 22:06:08).  A tool execution line named only
    the tool: `TOOL EXECUTION SUCCESS: execute_windows_or_android_command`.
    One server.log carries every agent AND every daemon, and four reuse
    sessions were interleaved in that one window, so it was impossible to say
    WHOSE tool ran -- while the session-qualified [FAB-GUARD] snapshot taken
    17s earlier still read `unrun`.  The strongest "the tool truly ran" signal
    in the system was therefore unattributable, which is the same defect
    HARTOS 2eaec2be4 fixed at FAB-GUARD; this is the identical remedy at the
    identical layer -- the PRODUCER.

    Deliberately the same `for session: {user}_{prompt_id}` spelling as
    `Retrieved current_action_id: N for session: ...` and `[FAB-GUARD]`, so
    ONE grep attributes every marker instead of three vocabularies for one
    fact.

    Never raises and never blocks the tool: a daemon tick has no chat context
    and must still execute.  `hartos.threadlocal` is imported inside the
    function for the same reason `_emit_tool_call_stage` does it -- core must
    not take a module-level dependency on hartos.
    """
    try:
        from hartos.threadlocal import thread_local_data

        user_id = thread_local_data.get_user_id()
        prompt_id = thread_local_data.get_prompt_id()
        if user_id and prompt_id:
            return f" for session: {user_id}_{prompt_id}"
    except Exception:
        # Attribution is evidence, not behaviour: a failure to resolve it must
        # never surface as a tool failure.  Debug, not warning -- the no-context
        # case is normal (daemons) and a warning per tool call would be noise.
        _emit_logger.debug("[tool_logging] session suffix unavailable",
                           exc_info=True)
    return ""


def _action_in_progress():
    """The action the session's turn is running, or None without context.

    Same session key and same never-raise rule as `_session_suffix`."""
    try:
        from hartos.threadlocal import thread_local_data
        from hartos.lifecycle_hooks import action_in_progress

        user_id = thread_local_data.get_user_id()
        prompt_id = thread_local_data.get_prompt_id()
        if user_id and prompt_id:
            return action_in_progress(f"{user_id}_{prompt_id}")
    except Exception:
        _emit_logger.debug("[tool_logging] action in progress unavailable",
                           exc_info=True)
    return None


def log_refused_call(tool_name: str, reason: str, raised=None,
                     took: str = '') -> None:
    """The ONE record for a failed tool call (D2, G4: one per call).

    * A refusal -- arguments that do not fit the tool (hartos/helper.py,
      tool_argument_error, before the tool runs) or a ToolRefused the tool
      raised -- is one WARNING ``[TOOL-CALL-REFUSED] <tool>: <reason>``,
      naming the session and step so an omission is counted per day, e.g.
      send_message_to_user without expects_reply after the hot-swap
      (hartos-00's ruling on 7043d635e, finding 4).
    * Any other exception (``raised``) is an API error: one ERROR
      ``TOOL EXECUTION ERROR: <tool> - <message>`` with its traceback in
      the same record, both masked by the credential vault (the exception
      was raised with the resolved arguments in hand).
      scripts/agent_tool_harness.py reads the tool's name from that line.

    ``reason`` is the reply the model reads (refusal_for masks a raised
    one), logged as a LOCAL record: an argument refusal names the tool's
    declared parameters, but any key the model wrote that is unknown,
    invented, written twice, or read after a JSON repair is echoed as
    written, and after a repair such a key can be a fragment of the model's
    own text (the 2026-09-22 split turned "Consulting:" inside a message
    into a key).  Local logs may hold raw values, as the wrapper's
    "Arguments:" line already does; only egress is scrubbed.
    """
    from core.tool_refusal import ToolRefused
    if raised is not None and not isinstance(raised, ToolRefused):
        tool_logger.error(
            f"TOOL EXECUTION ERROR: {tool_name} - {_mask(str(raised))}{took}"
            f"{_session_suffix()}\n" + _mask(''.join(traceback.format_exception(
                type(raised), raised, raised.__traceback__))))
        return
    tool_logger.warning(
        f"[TOOL-CALL-REFUSED] {tool_name}: {reason}{took} "
        f"action={_action_in_progress()}{_session_suffix()}")


def credential_vault():
    """The credential vault, or None when it cannot load.

    Tools receive {{secret:NAME}} aliases from the model; the vault puts the
    real value in for the call and turns any value in the result back into
    its alias, so a credential never reaches the model, logs or chat.
    Imported lazily for the same reason as hartos.threadlocal above.
    """
    try:
        from hartos.ai_key_vault import get_ai_key_vault
        return get_ai_key_vault()
    except Exception:
        _emit_logger.warning(
            "[tool_logging] credential vault unavailable; aliases are passed "
            "to the tool unresolved", exc_info=True)
        return None


def _mask(text: str) -> str:
    """``text`` with every stored credential value replaced by its alias."""
    vault = credential_vault()
    return vault.mask_secrets(text) if vault is not None else text


def refusal_for(tool_name: str, exc: BaseException) -> str:
    """THE reply the model reads for a tool call that raised, masked by the
    credential vault.  The executor's catch (hartos.helper.executor_refusal)
    and LangChain's wrapper (log_tool_execution, plain_errors=True) both
    answer with it, so one failure reads the same on either path.

    A ToolRefused is its own text (refuse()'s, or the tool's JSON reply).
    Any other exception is an API error: refuse(raised=True) naming its
    class and message, with the sentence telling the person, since whether
    the agent can fix it is not known (core.tool_refusal.TELL_THE_PERSON).
    The message is whole: LangChain's answer used to cut it at 200
    characters.  A LangChain body bound for the node's own llama-server is
    fitted to its window where every such body is
    (core.llm_outbound_logger.ContextFit.fit_for_url, W10)."""
    from core.tool_refusal import ToolRefused, refuse
    name = str(tool_name or '').strip() or 'unnamed'
    if isinstance(exc, ToolRefused):
        text = str(exc)
    else:
        text = refuse(name, f"it raised {type(exc).__name__}: {exc}",
                      "If that names one of your arguments or its value, fix "
                      "it; otherwise do not repeat the call", raised=True)
    return _mask(text)


#: A tool sets this attribute on its function to the names of the parameters
#: that carry a person's private details (a payer's phone or email, a child's
#: name: integrations.ap2.ap2_protocol create_payment_link).  The
#: "Arguments:" line logs '<withheld>' for them; every other tool's line is
#: as before.
PRIVATE_ARGUMENTS_ATTR = '_hart_private_arguments'


def _arguments_line(func, args, kwargs) -> str:
    """The "Arguments:" log line for a call of ``func``, with the values of
    the parameters it marks private (PRIVATE_ARGUMENTS_ATTR) withheld.  A
    call whose arguments cannot be matched to the parameters logs none."""
    private = getattr(func, PRIVATE_ARGUMENTS_ATTR, ())
    if not private:
        return f"Arguments: {args}, Keyword Arguments: {kwargs}"
    try:
        bound = inspect.signature(func).bind_partial(*args, **kwargs).arguments
    except TypeError:
        return "Arguments: <withheld: they do not match the tool's parameters>"
    return "Arguments: " + str({k: ('<withheld>' if k in private else v)
                                for k, v in bound.items()})


def log_tool_execution(func=None, *, name=None, plain_errors=False):
    """Decorator wrapping a tool function with logging + UI emit.

    Handles both sync and async callables.  Apply with `@log_tool_execution`
    or programmatically as `wrapped = log_tool_execution(func)`.

    Args:
        name: override the logged + UI-emitted tool name.  A LangChain ``Tool``
            carries a ``.name`` distinct from ``func.__name__`` (often a generic
            closure name), so the LangChain wrapper passes it for the correct UI
            label.  Defaults to ``func.__name__``.
        plain_errors: True on LangChain's path, whose agent_executor runs no
            catch of ours: a failure is answered here, with refusal_for, and
            logged once.  False (the default, autogen's path): the exception
            goes on to the executor's one catch
            (hartos.helper.executor_refusal), which answers and logs it, so
            nothing is logged here for it.

    See module docstring for the full behavior contract.
    """
    if func is None:
        # Called as @log_tool_execution(name=..., plain_errors=...) — bind the
        # options and return the real decorator once the function arrives.
        return partial(log_tool_execution, name=name, plain_errors=plain_errors)

    tool_name = name or func.__name__

    # PEP 563 repair, done here because this decorator is the INNERMOST one on
    # every registered tool -- autogen's register_for_llm sits above it and so
    # only ever sees what we hand back.
    #
    # HISTORY, and why this repair still earns its place:
    #
    # reuse_recipe.py USED TO carry `from __future__ import annotations`.  It was
    # load-bearing: it stopped the module-level
    # `user_agents: Dict[str, Tuple[autogen.AssistantAgent, ...]]` at :269-270
    # and the defs at :895/:3187 from evaluating `autogen.*` at import time and
    # dragging the lazy autogen proxy -- ~7.6s + torch -- onto the boot path.
    # But PEP 563 stringizes EVERY annotation in that module, including the
    # `Annotated[str, "..."]` params of its 48 tools.  @wraps copies those
    # strings onto the wrapper, autogen hands them to pydantic, and pydantic
    # raises:
    #   PydanticUserError: TypeAdapter[ForwardRef("Annotated[str, 'Target
    #   persona/role name to deliver the message to']")] is not fully defined
    # Measured live 2026-08-29 09:31:18: that killed create_agents_for_user(),
    # i.e. every agent REUSE and the whole multi-persona path.  create_recipe.py
    # has no __future__ import, which is exactly why CREATE worked and REUSE did
    # not.
    #
    # 2026-08-30 UPDATE — reuse_recipe.py NO LONGER HAS THE FUTURE IMPORT.
    # a4208301 removed it and instead QUOTED the 9 annotation positions that
    # actually touch `autogen.*` (the two module-level globals, the
    # create_agents_for_user return, and get_agent_response's 6 params), so the
    # boot-path property above is preserved -- guarded by
    # tests/unit/test_lazy_autogen_import.py::test_module_import_does_not_pull_autogen
    # and tests/unit/test_reuse_annotations_resolvable.py.
    #
    # DO NOT DELETE THIS REPAIR AS "now redundant".  It is NOT.  Measured by A/B
    # on the real function: arm A = a4208301^ (which ALREADY CONTAINED this
    # repair, confirmed via `git merge-base --is-ancestor e6f7d6ce a4208301^`)
    # still raised PydanticUserError; arm B = a4208301 returned the agent tuple.
    # So neither fix is sufficient alone -- they are LAYERED, not duplicated:
    # this one resolves stringized hints for decorated tools generally, that one
    # stops reuse_recipe stringizing them in the first place.  Two fixes for one
    # defect family is worth knowing about; removing either re-breaks REUSE.
    #
    # include_extras=True is required: without it Annotated[str, "desc"]
    # collapses to plain str and every per-argument description autogen shows
    # the model is silently lost.
    try:
        _resolved_hints = get_type_hints(func, include_extras=True)
    except Exception as _e:  # unresolvable forward ref -> leave the original
        tool_logger.debug(
            f"annotation resolve skipped for {tool_name}: {_e}")
        _resolved_hints = None

    def _on_error(e, _t0=None):
        """LangChain's path: the one reply (refusal_for, masked) and the one
        record (log_refused_call) for a failed call."""
        _took = '' if _t0 is None else f" latency_ms={round((time.perf_counter() - _t0) * 1000, 1)}"
        reply = refusal_for(tool_name, e)
        log_refused_call(tool_name, reply, raised=e, took=_took)
        return reply

    if inspect.iscoroutinefunction(func):

        @wraps(func)
        async def async_wrapper(*args, **kwargs):
            tool_logger.info(f"TOOL EXECUTION START: {tool_name}")
            tool_logger.info(_arguments_line(func, args, kwargs))
            _emit_tool_call_stage(tool_name)
            _t0 = time.perf_counter()
            vault = credential_vault()
            if vault is not None:
                args = vault.resolve_aliases(args)
                kwargs = vault.resolve_aliases(kwargs)
            try:
                result = await func(*args, **kwargs)
                if not isinstance(result, str):
                    tool_logger.warning(
                        f"Tool function {tool_name} returned "
                        f"non-string type: {type(result)}")
                    result = str(result)
                if vault is not None:
                    result = vault.mask_secrets(result)
                tool_logger.info(
                    f"TOOL EXECUTION SUCCESS: {tool_name} "
                    f"latency_ms={round((time.perf_counter() - _t0) * 1000, 1)}"
                    f"{_session_suffix()}")
                tool_logger.info(
                    f"Result: {result[:100]}..."
                    if len(result) > 100 else f"Result: {result}"
                )
                return result
            except Exception as e:
                if not plain_errors:
                    raise
                return _on_error(e, _t0)

        if _resolved_hints:
            async_wrapper.__annotations__ = _resolved_hints
        return async_wrapper

    @wraps(func)
    def sync_wrapper(*args, **kwargs):
        tool_logger.info(f"TOOL EXECUTION START: {tool_name}")
        tool_logger.info(_arguments_line(func, args, kwargs))
        _emit_tool_call_stage(tool_name)
        _t0 = time.perf_counter()
        vault = credential_vault()
        if vault is not None:
            args = vault.resolve_aliases(args)
            kwargs = vault.resolve_aliases(kwargs)
        try:
            result = func(*args, **kwargs)
            # If the sync function accidentally returned a coroutine,
            # drive it to completion.  Behavior preserved from the
            # original create_recipe.py:365-367.
            if asyncio.iscoroutine(result):
                tool_logger.info(
                    f"Detected coroutine return from {tool_name}, "
                    f"running it to completion")
                result = asyncio.get_event_loop().run_until_complete(
                    result)
            if not isinstance(result, str):
                tool_logger.warning(
                    f"Tool function {tool_name} returned "
                    f"non-string type: {type(result)}")
                result = str(result)
            if vault is not None:
                result = vault.mask_secrets(result)
            tool_logger.info(
                f"TOOL EXECUTION SUCCESS: {tool_name} "
                f"latency_ms={round((time.perf_counter() - _t0) * 1000, 1)}"
                f"{_session_suffix()}")
            tool_logger.info(
                f"Result: {result[:100]}..."
                if len(result) > 100 else f"Result: {result}"
            )
            return result
        except Exception as e:
            if not plain_errors:
                raise
            return _on_error(e, _t0)

    if _resolved_hints:
        sync_wrapper.__annotations__ = _resolved_hints
    return sync_wrapper


@contextmanager
def timed_stage(name: str, logger=None, warn_over_ms: float | None = None,
                **fields):
    """Time an INLINE stage that is not a decoratable function.

    Same concern as ``log_tool_execution``'s clock, same ``latency_ms=``
    key, deliberately in the same module so there is ONE format for "how
    long did this step take" across the codebase.  Use the decorator when
    the step IS a function; use this when it is a few statements inside a
    larger one (the TTS ``_bg`` thread's clean / normalize / synthesize
    stages are the motivating case — see below).

    WHY THIS EXISTS (task #652 follow-up, 2026-08-12): a TTS background
    thread took 33.4s and 46.0s between "thread started" and "Synthesized
    audio", while Piper standalone synthesizes the SAME text in 0.38s
    (RTF 0.045-0.089, measured).  The span contained exactly three steps
    and the only expensive candidate — an LLM-backed text normalization —
    logged NOTHING on success and only DEBUG on failure.  So ~45s of a
    user-visible delay could not be attributed from the logs at all.
    ``log_tool_execution`` already existed as the AOP seam but had no
    clock, so even decorated code could not be attributed either.

    Emits one line per stage.  ``warn_over_ms`` promotes the line to
    WARNING past a threshold, so a stage that becomes slow announces
    itself instead of waiting to be noticed by a human reading a log.

    Never swallows: the exception propagates after being timed and logged,
    because a stage that failed fast and a stage that hung are different
    problems and must not print the same line.
    """
    _log = logger if logger is not None else tool_logger
    _extra = (' ' + ' '.join(f'{k}={v}' for k, v in fields.items())) if fields else ''
    _t0 = time.perf_counter()
    try:
        yield
    except Exception as e:
        _log.warning(
            f"STAGE FAILED: {name} "
            f"latency_ms={round((time.perf_counter() - _t0) * 1000, 1)}"
            f"{_extra} error={type(e).__name__}: {str(e)[:160]}")
        raise
    else:
        _ms = round((time.perf_counter() - _t0) * 1000, 1)
        _line = f"STAGE: {name} latency_ms={_ms}{_extra}"
        if warn_over_ms is not None and _ms > warn_over_ms:
            _log.warning(f"{_line} SLOW (budget_ms={warn_over_ms})")
        else:
            _log.info(_line)


__all__ = ['credential_vault', 'log_refused_call', 'log_tool_execution',
           'refusal_for', 'timed_stage', 'tool_logger', 'PRIVATE_ARGUMENTS_ATTR']
