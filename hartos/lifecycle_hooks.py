"""
STATE MACHINE IMPLEMENTATION
=====================================

This module manages the ActionState state machine for tracking action lifecycle.
It also provides functions to sync ActionState with SmartLedger TaskStatus.
"""

from enum import Enum
import copy
import hashlib
import json
import logging
import os
import re
import string
import threading
import time
from datetime import datetime, timezone
from typing import Dict, Optional, Any
from core.constants import (AGENT_MENTIONS, BOOKKEEPING_TOOLS,
                            HISTORICAL_TOOL_PLACEHOLDER, tool_name_in,
                            tool_reply_failed, tool_reply_is_step_work)
from core.session_cache import TTLCache
from core.tool_refusal import refusal_lets_step_finish

try:
    from hartos.helper import PROMPTS_DIR
except ImportError:
    PROMPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), 'prompts'))

logger = logging.getLogger(__name__)

# Lock protecting _ledger_registry and action_states (accessed by multiple Waitress/Gunicorn threads)
_state_lock = threading.RLock()

#: How long a miss with nothing in progress is remembered, so the hooks that
#: read the registry on every state change of a session that owns no ledger
#: do not read the folder each time.  register_ledger_for_session forgets it.
_MISS_MEMORY_SECONDS = 30.0
_recent_misses = {}            # (user_prompt, ledger folder) -> monotonic time
_recent_misses_lock = threading.Lock()


def _load_ledger_on_miss(user_prompt: str) -> Optional[Any]:
    """Cache-miss loader: reopen the person's newest session of this agent in
    progress, when all of theirs in progress hold one flows-and-build and it
    is their newest session or holds the newest session's flow and build;
    else None (_find_resumable_session(newest_only=True)).

    A miss knows only '<user>_<prompt>', not the flow or the build that
    create_ledger_from_actions scopes its resume by, so where the session a
    turn would resume cannot be told from the files (sessions in progress of
    different flows or builds, or the one in progress of another flow or
    build than the newest) it opens nothing: reopening the wrong one writes
    this turn's states into its steps (review of b48cd6693, must-fix 1;
    review of 17b251c11: a flow change, a build revert), and nothing open
    costs only until the turn registers its own.  Older sessions in progress
    of the same flows and build are leftovers the resume walk passes over
    for the newest of them (review of 12453be4f, S3z/S3y), and an older
    session of the newest one's flow and build is the one the turn resumes;
    both are reopened.  Only this person's files of this agent are read, not the
    whole folder, and a miss with nothing in progress is remembered for
    _MISS_MEMORY_SECONDS (must-fix 2: a miss parsed all 3,074 ledgers inside
    the registry's lock, every time).  The read stays under the registry's
    lock: TTLCache.forget_everywhere relies on that ordering, and the read is
    one listing plus the person's own files.

    It used to call get_or_create_ledger(user_id, prompt_id) positionally (a
    key nothing saves), so a miss handed back a new empty ledger that the
    registry then served as the person's for 8 hours.
    """
    try:
        from agent_ledger.core import (
            SmartLedger, _find_resumable_session, default_ledger_dir)
        user_id, prompt_id = _extract_ownership_from_prompt(user_prompt)
        if not (user_id and prompt_id):
            return None
        memo_key = (user_prompt, default_ledger_dir())
        now = time.monotonic()
        with _recent_misses_lock:
            missed_at = _recent_misses.get(memo_key)
            if missed_at is not None and now - missed_at < _MISS_MEMORY_SECONDS:
                return None
        session_id = _find_resumable_session(str(prompt_id), user_id,
                                             newest_only=True)
        if session_id is not None:
            return SmartLedger(str(prompt_id), session_id)
        with _recent_misses_lock:
            _recent_misses[memo_key] = now
            if len(_recent_misses) > 10000:
                _recent_misses.clear()
    except Exception:
        pass
    return None

# Global ledger registry for auto-sync (TTL-bounded, auto-recovers from disk on cache miss)
_ledger_registry = TTLCache(
    ttl_seconds=28800, max_size=10000, name='ledger_registry',
    loader=_load_ledger_on_miss,
)

def register_ledger_for_session(user_prompt: str, ledger: Any):
    """Register a ledger instance for a session to enable auto-sync."""
    with _recent_misses_lock:
        for memo_key in [k for k in _recent_misses if k[0] == user_prompt]:
            del _recent_misses[memo_key]
    with _state_lock:
        _ledger_registry[user_prompt] = ledger
    logger.debug(f"Registered ledger for {user_prompt}")

def get_registered_ledger(user_prompt: str) -> Optional[Any]:
    """Get the registered ledger for a session. Auto-recovers from disk on cache miss."""
    with _state_lock:
        return _ledger_registry.get(user_prompt)


# ─── GroupChat registry (Agent Ops Console Phase B) ──────────────────────
# Mirrors _ledger_registry pattern exactly: same TTLCache module, same TTL
# (28800s = 8h), same locking discipline.  Stores autogen GroupChat
# instances per user_prompt so the dashboard's drill-down drawer can read
# `group_chat.messages` live without needing a second SSE topic or a
# parallel message store.
#
# Not loader-backed: GroupChat is in-process and ephemeral (autogen
# rebuilds it per /chat round).  Cache miss returns None; the drawer
# renders "no conversation captured" rather than fabricating a history.
#
# Populated by create_recipe.py at autogen GroupChat() instantiation
# sites (lines 2611, 2620, 3254 as of 2026-05-17).  Read by
# DashboardService.get_agent_chat_tail() in dashboard_service.py.
_groupchat_registry = TTLCache(
    ttl_seconds=28800, max_size=10000, name='groupchat_registry',
)


def register_groupchat_for_session(user_prompt: str, group_chat: Any) -> None:
    """Register an autogen GroupChat for live drill-down access.

    Idempotent: re-registering replaces the prior reference (the same
    GroupChat object is mutated across turns, but a fresh /chat may spin
    a new one — both cases want the latest reference).  No-op + debug
    log if `group_chat` is None so call sites stay safe even when
    autogen instantiation guards fail.
    """
    if group_chat is None:
        logger.debug("register_groupchat_for_session: %s got None — skipping",
                     user_prompt)
        return
    with _state_lock:
        _groupchat_registry[user_prompt] = group_chat
    logger.debug("Registered groupchat for %s", user_prompt)


def get_registered_groupchat(user_prompt: str) -> Optional[Any]:
    """Get the registered GroupChat for a session, or None on cache miss."""
    with _state_lock:
        return _groupchat_registry.get(user_prompt)


def _extract_ownership_from_prompt(user_prompt: str):
    """Extract user_id and prompt_id from the user_prompt key (format: {user_id}_{prompt_id})."""
    parts = user_prompt.split('_', 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return user_prompt, None


def _get_node_id():
    """Get this machine's hostname for task ownership — cached at module level."""
    import platform
    return platform.node()


def _auto_sync_to_ledger(user_prompt: str, action_id: int, state: 'ActionState',
                         result: Any = None):
    """Auto-sync state change to ledger if registered.

    Wires v2.0 ledger features using KNOWN stateful variables in scope:
    - Ownership: claim on IN_PROGRESS, release on terminal (uses user_prompt, hostname)
    - Heartbeat: every state change records liveness
    - Budget/SLA: checked on IN_PROGRESS entry, flagged if breached
    """
    ledger = _ledger_registry.get(user_prompt)
    if ledger is None:
        return True  # Legacy/direct callers may not own a ledger.

    task = None
    task_snapshot = None
    try:
        LedgerTaskStatus = _get_ledger_task_status()
        task_id = f"action_{action_id}"

        if task_id not in ledger.tasks:
            return True  # No ledger projection exists for this action.

        task = ledger.tasks[task_id]
        # Direct resume paths predate SmartLedger's atomic status method.
        # Keep the complete object so a rejected save also rolls back claim,
        # history, and reason mutations in memory.
        task_snapshot = copy.deepcopy(task.__dict__)

        def _rollback_task():
            task.__dict__.clear()
            task.__dict__.update(copy.deepcopy(task_snapshot))

        # Map ActionState to LedgerTaskStatus — complete 1:1 coverage
        STATE_MAP = {
            ActionState.ASSIGNED: LedgerTaskStatus.PENDING,
            ActionState.IN_PROGRESS: LedgerTaskStatus.IN_PROGRESS,
            ActionState.STATUS_VERIFICATION_REQUESTED: LedgerTaskStatus.IN_PROGRESS,
            ActionState.COMPLETED: LedgerTaskStatus.COMPLETED,
            ActionState.PENDING: LedgerTaskStatus.BLOCKED,
            ActionState.ERROR: LedgerTaskStatus.FAILED,
            ActionState.FALLBACK_REQUESTED: LedgerTaskStatus.BLOCKED,
            ActionState.FALLBACK_RECEIVED: LedgerTaskStatus.IN_PROGRESS,
            ActionState.RECIPE_REQUESTED: LedgerTaskStatus.IN_PROGRESS,
            ActionState.RECIPE_RECEIVED: LedgerTaskStatus.COMPLETED,
            ActionState.TERMINATED: LedgerTaskStatus.COMPLETED,
            # #139: a force-give-up is an HONEST failure, never COMPLETED (that was
            # the fake-success bug). A distinct terminal, re-openable for a retry.
            ActionState.GAVE_UP: LedgerTaskStatus.FAILED,
            # VLM / physical action states — still active execution
            ActionState.EXECUTING_MOTION: LedgerTaskStatus.IN_PROGRESS,
            ActionState.SENSOR_CONFIRM: LedgerTaskStatus.IN_PROGRESS,
            # Consent / approval — task is BLOCKED until user responds
            ActionState.PREVIEW_PENDING: LedgerTaskStatus.BLOCKED,
            ActionState.PREVIEW_APPROVED: LedgerTaskStatus.IN_PROGRESS,
        }

        ledger_status = STATE_MAP.get(state)
        if ledger_status:
            # === OWNERSHIP: claim on IN_PROGRESS, release on terminal ===
            if ledger_status == LedgerTaskStatus.IN_PROGRESS and not task.is_owned:
                user_id, prompt_id = _extract_ownership_from_prompt(user_prompt)
                task.claim(
                    node_id=_get_node_id(),
                    user_id=user_id,
                    prompt_id=prompt_id,
                )
                logger.info(f"Claimed ownership of {task_id} for {user_prompt}")

            # Handle PAUSED/BLOCKED → IN_PROGRESS via validated transitions.
            # PAUSED/USER_STOPPED -> RESUMING -> IN_PROGRESS (task.resume() does this)
            # BLOCKED -> PENDING -> IN_PROGRESS (resume not valid from BLOCKED in
            # the state machine — go through PENDING first)
            if (ledger_status == LedgerTaskStatus.IN_PROGRESS
                    and task.status in (LedgerTaskStatus.PAUSED, LedgerTaskStatus.USER_STOPPED)):
                if not task.resume(
                        reason=f"Resumed via ActionState.{state.value}"):
                    _rollback_task()
                    return False
                task.blocked_reason = None
                if ledger.save() is False:
                    _rollback_task()
                    return False
            elif (ledger_status == LedgerTaskStatus.IN_PROGRESS
                    and task.status == LedgerTaskStatus.BLOCKED):
                # BLOCKED -> PENDING -> IN_PROGRESS (validated 2-step path)
                if not task.transition_to(
                        LedgerTaskStatus.PENDING,
                        f"Unblocked via ActionState.{state.value}"):
                    _rollback_task()
                    return False
                if not task.transition_to(
                        LedgerTaskStatus.IN_PROGRESS,
                        f"Resumed via ActionState.{state.value}"):
                    _rollback_task()
                    return False
                task.blocked_reason = None
                if ledger.save() is False:
                    _rollback_task()
                    return False
            elif task.status != ledger_status:
                # Skip no-op transitions (e.g. IN_PROGRESS → IN_PROGRESS when
                # multiple ActionStates map to the same LedgerTaskStatus).
                #
                # #56: the ledger validates transitions deliberately (its Bug-#2
                # fix) and FAILED/COMPLETED/CANCELLED are terminal.  ActionState,
                # by contrast, is authoritative for its OWN retry FSM (ERROR→
                # IN_PROGRESS, TERMINATED→RECIPE_REQUESTED).  When the ledger task
                # is already terminal but ActionState has legitimately moved on,
                # forcing the transition is invalid BY DESIGN — update_task_status
                # would WARN-spam (~100/run) for an expected, benign divergence.
                # This advisory sync skips it quietly (the single-FSM unification,
                # #56 option (a), is the deeper cleanup; the divergence is benign).
                # #128 recovery reconcile: a stalled action can now RECOVER
                # (fallback → terminated) instead of trapping.  If it had been
                # reaped to FAILED meanwhile, the ledger is stale — so when the
                # ActionState reaches a SUCCESS terminal (ledger COMPLETED) over a
                # FAILED task, apply the now-permitted recovery edge instead of
                # silently skipping (which left the recovered goal reading FAILED
                # and capped the completed count).  Every OTHER terminal divergence
                # stays benign-skipped, exactly as #56 intended.
                _recover_failed = (ledger_status == LedgerTaskStatus.COMPLETED
                                   and task.status == LedgerTaskStatus.FAILED)
                if task.is_terminal() and not _recover_failed:
                    logger.debug(
                        "Advisory ledger sync: task %s terminal (%s), ActionState "
                        "moved to %s — skipping invalid transition (authoritative "
                        "FSM is ActionState).", task_id, task.status, state.value)
                else:
                    _apply = True
                    if _recover_failed:
                        if _is_possible_masked_failure(_recover_failed, state):
                            # #139 policy, finally made (task #6): disambiguate
                            # the forced terminal by the BANKED ARTIFACT.
                            _artifact = _banked_artifact_exists(task)
                            if _artifact is False:
                                # No proof-of-work → the force-terminate masked a
                                # genuine failure. The ledger stays FAILED (the
                                # honest signal the daemon's retry loop acts on)
                                # instead of inflating the completed count.
                                _apply = False
                                _MASKED_FAILURE_STATE['prevented'] += 1
                                _n = _MASKED_FAILURE_STATE['prevented']
                                (logger.warning if _n == 1 else logger.debug)(
                                    "#139 masked failure PREVENTED (#%d this run): "
                                    "%s reached TERMINATED with NO banked artifact "
                                    "— ledger stays FAILED (was: silently flipped "
                                    "to COMPLETED).", _n, task_id)
                            else:
                                # True → genuine recovery (artifact banked);
                                # None → coordinates unknown, FAIL OPEN to the
                                # historical reconcile (never block the flywheel
                                # on a heuristic that couldn't run).
                                _MASKED_FAILURE_STATE['count'] += 1
                                _n = _MASKED_FAILURE_STATE['count']
                                # Warn ONCE per process, then debug — #56
                                # de-spammed this exact path; the counter is the
                                # aggregate signal.
                                (logger.warning if _n == 1 else logger.debug)(
                                    "#139 possible MASKED FAILURE (#%d this run): "
                                    "ledger FAILED → COMPLETED for %s via "
                                    "TERMINATED (banked artifact: %s).",
                                    _n, task_id,
                                    'present' if _artifact else 'unknown')
                        else:
                            logger.info(
                                "Reconciled stale ledger FAILED → COMPLETED for %s "
                                "(ActionState %s authoritative — recovered work).",
                                task_id, state.value)
                    if _apply:
                        if not ledger.update_task_status(
                                task_id, ledger_status,
                                result=(result if state == ActionState.COMPLETED
                                        else None),
                                reason=f"ActionState: {state.value}"):
                            _rollback_task()
                            return False

            # === BLOCKED REASON: set specific reason based on ActionState source ===
            if ledger_status == LedgerTaskStatus.BLOCKED:
                if state == ActionState.PREVIEW_PENDING:
                    task.set_blocked_reason('approval_required')
                elif state == ActionState.FALLBACK_REQUESTED:
                    task.set_blocked_reason('input_required')
                elif state == ActionState.PENDING:
                    # ``block_for_user_input`` runs immediately before the
                    # state projection.  Do not overwrite its specific human
                    # dependency with the generic pending reason.
                    if task.blocked_reason != 'input_required':
                        task.set_blocked_reason('dependency')

            # === FAILURE REASON: the same courtesy for the FAILED terminal ===
            # BLOCKED recorded WHY; FAILED recorded nothing, so a reader could
            # see THAT a unit failed and never why.  Measured on live data:
            # blocked_reason 44/1000, failure_reason 0/1000 -- and
            # set_failure_reason() had zero callers anywhere in the tree.
            # Only ERROR and GAVE_UP map to FAILED (see STATE_MAP above), so
            # these two branches are exhaustive for this terminal.
            elif ledger_status == LedgerTaskStatus.FAILED:
                if state == ActionState.ERROR:
                    task.set_failure_reason('error')
                elif state == ActionState.GAVE_UP:
                    # #139: a force-give-up is an HONEST failure -- the action
                    # never verified and the flow completed around it.  Not an
                    # exception, and not retry-exhaustion, so neither ERROR nor
                    # MAX_RETRIES_EXCEEDED would be true.
                    task.set_failure_reason('abandoned')

            # === BOOKKEEPING: liveness, SLA, ownership ===
            # These run AFTER the durable write and must never vote on
            # whether it succeeded.  They used to sit under the same blanket
            # `except Exception` as the persistence above, so one malformed
            # value -- a bad started_at reaching _dt.fromisoformat below is
            # the cheapest example -- made this function return False.  Since
            # set_action_state now RAISES on a false return, that turned a
            # stale timestamp into a StateTransitionError that blocked every
            # transition for the action, including its terminal one: the work
            # was done and persisted, and the agent still could not say so.
            # Narrowed so only the transition and the save decide the verdict.
            try:
                task.heartbeat()

                # SLA: flag breach, post status request, emit notification.
                if task.is_sla_breached() and not task.sla_breached:
                    task.mark_sla_breached()
                    task.post_status("SLA breached — requesting status update from agent")
                    logger.warning(f"SLA breached for {task_id}")
                    try:
                        from core.platform.events import emit_event
                        emit_event('task.sla_breached', {
                            'task_id': task_id,
                            'prompt': user_prompt,
                            'sla_target_s': task.sla_target_s,
                            'deadline': task.deadline,
                            'action': 'status_request',
                        })
                    except Exception:
                        logger.warning('task.sla_breached event for %s not '
                                       'emitted', task_id, exc_info=True)

                # Release ownership on terminal states.
                if LedgerTaskStatus.is_terminal_state(ledger_status) and task.is_owned:
                    # Record time spent using known started_at from scope
                    if task.started_at:
                        from datetime import datetime as _dt
                        try:
                            elapsed = (_dt.now() - _dt.fromisoformat(
                                task.started_at)).total_seconds()
                            task.record_spend(time_s=elapsed)
                        except (TypeError, ValueError):
                            # A stale or hand-edited started_at costs the
                            # spend figure, never the release or the verdict.
                            logger.warning(
                                "%s has an unparseable started_at (%r); "
                                "releasing without a time_s spend record",
                                task_id, task.started_at)
                    task.release()
                    logger.info(f"Released ownership of {task_id}")
            except Exception as _bookkeeping_err:
                logger.warning(
                    "Ledger bookkeeping after a COMMITTED write failed for "
                    "%s (%s); the state change itself stands",
                    task_id, _bookkeeping_err, exc_info=True)

            logger.info(f"Auto-synced {task_id} -> {ledger_status.value} (ActionState: {state.value})")
    except Exception as e:
        if task is not None and task_snapshot is not None:
            try:
                task.__dict__.clear()
                task.__dict__.update(task_snapshot)
            except Exception:
                logger.warning('in-memory task %s not restored after the '
                               'failed ledger sync', task_id, exc_info=True)
        logger.error(f"Failed to auto-sync to ledger: {e}", exc_info=True)
        return False

    # Audit trail (owner 2026-11-20: "logging the role etc for each action"):
    # which agent, in which role (the step's persona), moved which step to
    # which state, for whom.  Queued only (security.audit_trail).  The ONE
    # record of a state change (owner 2026-11-21, "One view, two stores"):
    # ImmutableAuditLog no longer gets a 'state_change' copy; the agent page
    # reads both stores as one trail.
    try:
        from security.audit_trail import current_request_id, record as _audit
        _owner, _pid = _extract_ownership_from_prompt(user_prompt)
        _ctx = getattr(task, 'context', None) or {}
        _audit('action', direction='sys', actor='agent', user_id=_owner,
               agent_id=_pid, request_id=current_request_id(),
               agent_role=_ctx.get('persona') or None, action_id=action_id,
               flow_id=getattr(task, 'recipe_flow_id', None), state=state.value,
               step=str(getattr(task, 'description', '') or '')[:300] or None)
    except Exception:
        logger.warning('action %s not put on the audit trail', action_id, exc_info=True)

    # Broadcast state change to EventBus
    try:
        from core.platform.events import emit_event
        from core.event_attribution import owner_user_id
        emit_event('action_state.changed', {
            'action_id': action_id,
            'state': state.value,
            'prompt': user_prompt,
            # #58: user_prompt is the canonical "{user_id}_{prompt_id}" key, so
            # the owner is resolvable for free — stamp it so the P3a SSE guard
            # routes this state change to that user's dashboard live.
            'user_id': owner_user_id(user_prompt=user_prompt),
        })
    except Exception:
        pass

    return True

# Import ledger types for sync function (lazy import to avoid circular deps)
def _get_ledger_task_status():
    """Lazy import to avoid circular dependencies"""
    from agent_ledger import TaskStatus as LedgerTaskStatus
    return LedgerTaskStatus


def _blocked_on_own_substeps(ledger, task, LedgerTaskStatus) -> bool:
    """Whether ``task`` is BLOCKED only on its own split: the block
    ledger.add_subtasks leaves on a parent (no blocked reason of its own)
    while at least one sub-step of that split is not over yet.  A sub-step
    of the split carries context['split_of'] (add_subtasks stamps it); a
    delegation's child, a dynamic child, or a sub-step that FAILED does not
    count, so those blocks keep their refusal (review of ede3b91c5, S2a)."""
    if task.status != LedgerTaskStatus.BLOCKED or getattr(task, 'blocked_reason', None):
        return False
    return any((getattr(child, 'context', None) or {}).get('split_of') == task.task_id
               and not LedgerTaskStatus.is_terminal_state(child.status)
               for child in ledger.tasks.values())


def block_for_user_input(user_prompt: str, action_id: int,
                         reason: str = "Waiting for user input") -> bool:
    """Block a task in the ledger when the agent needs user consent/input.

    Call this when the step waits for its person's answer
    (mark_action_waiting_for_user). The task transitions to BLOCKED
    with BlockedReason.INPUT_REQUIRED until the user responds; a task
    already BLOCKED on its own split (_blocked_on_own_substeps) takes the
    same wait in place, recorded in its state history.
    """
    ledger = _ledger_registry.get(user_prompt)
    if not ledger:
        return False
    LedgerTaskStatus = _get_ledger_task_status()
    task_id = f"action_{action_id}"
    task = ledger.tasks.get(task_id)
    if not task:
        return False
    # A step split into sub-steps (ledger.add_subtasks) is BLOCKED on its own
    # pending sub-steps, with no reason of its own.  When its question to the
    # person is out, that is still the step waiting for the person: it takes
    # the input block in place (no transition, sub-steps kept), so the next
    # person turn resumes it through the one held-step gate and records the
    # answer.  Live 2026-11-16 (speech agent, build 75): refused here, the
    # REUSE sub-step hold steered on and one turn asked the name 8 times
    # (review of 8ddff06f7, rv_hartos_2575_8ddf).  Any other block keeps the
    # refusal it always had.
    on_own_substeps = _blocked_on_own_substeps(ledger, task, LedgerTaskStatus)
    if task.status != LedgerTaskStatus.IN_PROGRESS and not on_own_substeps:
        return False
    before = copy.deepcopy(task.__dict__)
    if on_own_substeps:
        # The same record task.block() leaves, for the edge it does not
        # take (BLOCKED is already the state): the reason in error_message
        # and an entry in the state history (review of ede3b91c5, S2e).
        task.error_message = reason
        task._record_state_transition(
            LedgerTaskStatus.BLOCKED,
            f"waiting for the person while its sub-steps wait: {reason}")
    elif not task.block(reason):
        return False
    task.set_blocked_reason('input_required')
    if ledger.save() is False:
        task.__dict__.clear()
        task.__dict__.update(before)
        logger.error(
            "Refusing user-input block for %s: ledger persistence failed",
            task_id)
        return False
    logger.info(f"Blocked {task_id} for user input: {reason}")
    return True


def mark_action_waiting_for_user(user_prompt: str, action_id: int, reason: str,
                                 flow=None, asked_in=None, question=None) -> bool:
    """Project an existing input dependency into both lifecycle authorities.

    The ledger is blocked first while the action is still in progress; then
    the canonical ActionState projection becomes ``PENDING``.  This preserves
    the existing ``input_required`` reason instead of creating a second queue
    or allowing the generic pending projection to relabel it as a dependency.

    A ledger task that is already terminal is not blocked, and the wait is
    still taken: the ask is recorded, ActionState alone becomes ``PENDING``,
    and one line says the ledger's copy is stale.  It is stale by
    construction: every caller checks first that ActionState is not terminal
    (REUSE's _reuse_note_ask_and_wait, CREATE's _hold_for_the_person, the
    verifier hook's 'pending' path), ActionState is the authority for a
    step's run, and the state sync leaves a terminal task as it is
    (_auto_sync_to_ledger, #56).  Live 2026-12-03 07:25:44 IST, speech agent
    95568353503 (#322 A2): REUSE resumed a session whose action_4 the ledger
    had held COMPLETED since 2026-11-27, the block was refused on every reply
    turn, the reply became the step's receipt while its new question was
    out, and the completion boundary refused it ("Cannot advance action 4",
    four times).  Every other refusal still refuses the wait and records
    nothing: no ledger or task, a task that is not terminal and that the
    ledger will not block (paused, pending, blocked for another reason), a
    failed block, a failed save.  Either way the answer is safe_set_state's,
    so a refused PENDING edge reports not held.  Known limit:
    person_waits_on reads the ledger's BLOCKED status, so a wait taken on a
    stale copy is not seen by _reuse_held_action or
    build_holds_a_step_for_the_person; the person's next turn still takes
    their reply as the step's answer (the REUSE seed reads ledger_open_ask).

    When a PERSON was asked (``asked_in`` is a genuine user request; None
    reads this thread's request), the ask is recorded too
    (record_ask_delivered), the one record of "this action waits for the
    person's reply" that CREATE and REUSE both read (person_waits_on,
    ledger_open_ask).  A daemon turn's wait asks nobody and records no ask:
    _ask_for_help's park, the verifier hook and this function all leave a
    task BLOCKED with input_required, and only the ask tells a person's wait
    from a park (hartos-00's review of cb13208d2, items 1 and 4).

    ``question``: the text the person was asked (CREATE's hold passes the
    step's open question, step_question_text), kept on the record so the
    reply to a turn on the held step repeats it after a restart, when the
    window is gone (held_step_question).  None keeps none, as before; a
    record already open is not changed.
    """
    if not block_for_user_input(user_prompt, action_id, reason):
        # Why it was refused is read from the task itself, after the
        # refusal: a failed block or save leaves it as it was (running),
        # so only a task the ledger already finished reads as terminal.
        # The status test is Task.is_terminal()'s own, read off the status
        # as _blocked_on_own_substeps does.
        ledger = _ledger_registry.get(user_prompt)
        task = ledger.tasks.get(f"action_{action_id}") if ledger else None
        if task is None or not _get_ledger_task_status().is_terminal_state(
                getattr(task, 'status', None)):
            return False
        logger.info(
            "Ledger copy of action_%s in %s (ledger session %s) is stale: it "
            "reads %s while the step runs, so the wait for the person is "
            "taken on ActionState and the ledger task is left as it is",
            action_id, user_prompt, getattr(ledger, 'session_id', None),
            getattr(task.status, 'value', task.status))
    _record_the_persons_ask(user_prompt, action_id, flow, asked_in, question)
    return safe_set_state(user_prompt, action_id, ActionState.PENDING, reason)


def _record_the_persons_ask(user_prompt: str, action_id: int, flow, asked_in,
                            question=None) -> bool:
    """record_ask_delivered for a wait a person was asked in, else nothing.

    ``flow`` comes from the caller (CREATE's current flow, REUSE's task
    flow).  Without one it falls back to the task's recipe_flow_id, which is
    the flow the task was CREATED in: action_N is one ledger task across
    flows, so in a later flow that value is stale, the ask is filed under the
    earlier flow, and person_waits_on in the later flow does not find it.
    That mismatch only ever re-asks the person; it never takes a wrong
    answer.

    The record also keeps the id of the card the step holds open now
    (step_open_card, read off the step's own window), when it has one:
    person_waits_on ends the wait once that card is closed.  A step with no
    open card keeps none and waits as before; a card that cannot be read is
    kept as none, so the hold is never lost for it.  Nor does an ask
    recorded before the hold: REUSE's is (_reuse_record_ask_in_window), so
    this write is a no-op there and no REUSE ask names a card."""
    if asked_in is None:
        try:
            from hartos.threadlocal import thread_local_data
            asked_in = thread_local_data.get_request_id()
        except Exception:
            asked_in = None
    try:
        from integrations.agent_engine.dispatch import is_genuine_user_request
    except Exception:
        return False
    if not is_genuine_user_request(str(asked_in or '')):
        return False
    if flow is None:
        ledger = _ledger_registry.get(user_prompt)
        task = ledger.tasks.get(f"action_{action_id}") if ledger else None
        flow = getattr(task, 'recipe_flow_id', None) or 0
    try:
        card = (step_open_card(user_prompt, action_id) or (None, None))[1]
    except Exception:
        logger.warning("The open card of action %s in %s could not be read "
                       "for its ask record; the record names none", action_id,
                       user_prompt, exc_info=True)
        card = None
    if not record_ask_delivered(user_prompt, action_id, asked_in, None, flow,
                                question=question, card=card):
        logger.error(
            "Could not record that the person was asked for action %s in %s: "
            "the block holds, but after a restart their reply is not "
            "recognised and they are asked again", action_id, user_prompt)
        return False
    return True


def resume_blocked_action(user_prompt: str, action_id: int,
                          reason: str = "Block resolved",
                          evidence: Optional[Dict[str, Any]] = None,
                          evidence_key: str = 'unblock_evidence') -> bool:
    """Resume one BLOCKED ledger task through its validated transition.

    User replies and an assigned expert turn are different authorities, but
    both resolve the same ledger block. Typed evidence is optional; callers
    must never label an expert response as human input.
    """
    ledger = _ledger_registry.get(user_prompt)
    if not ledger:
        return False
    LedgerTaskStatus = _get_ledger_task_status()
    task_id = f"action_{action_id}"
    task = ledger.tasks.get(task_id)
    if not task or task.status != LedgerTaskStatus.BLOCKED:
        return False
    before = copy.deepcopy(task.__dict__)
    if not task.resume(reason):
        return False
    if evidence is not None:
        context = getattr(task, 'context', None)
        if isinstance(context, dict):
            # #159: `context` is part of Task.compute_data_hash, and the
            # ledger seals that hash only in add_actions_to_ledger and
            # update_task_context; ledger.save() does not.  Appending the
            # person's answer straight into task.context and saving left the
            # stored hash describing the task from BEFORE the answer, and the
            # completion claim's verify_integrity then read the reply itself
            # as corruption: live 2026-10-30 "[CLAIM REJECTED] ... data_hash
            # mismatch" 21 times between 20:13 and 20:36 on four agents, each
            # followed by the same question to the person again.  The ledger's
            # own context setter carries the seal, so the evidence goes
            # through it (in memory here; the one save below persists it).
            new_context = dict(context)
            items = list(new_context.get(evidence_key) or [])
            items.append(evidence)
            new_context[evidence_key] = items
            ledger.update_task_context(task_id, new_context, defer_save=True)
    task.blocked_reason = None
    if ledger.save() is False:
        task.__dict__.clear()
        task.__dict__.update(before)
        logger.error(
            "Refusing unblock for %s: ledger persistence failed", task_id)
        return False
    logger.info(f"Resumed blocked {task_id}: {reason}")
    return True


def ledger_holds_no_block(user_prompt: str, action_id: int) -> bool:
    """Whether the registered ledger holds this action's task and it is NOT
    BLOCKED: a user-input block on it never landed (block_for_user_input
    refuses a task that is not in progress) or is already gone, so there is
    nothing durable to resume.

    False when there is no ledger or no such task (nothing is known, so a gate
    stays as it is) and when the task IS blocked (a resume that failed to save
    must be retried, not dropped)."""
    ledger = _ledger_registry.get(user_prompt)
    task = ledger.tasks.get(f"action_{action_id}") if ledger else None
    return (task is not None
            and task.status != _get_ledger_task_status().BLOCKED)


#: The context key of a ledger task that is a job a tool left running (#186):
#: the tool, its job id, its poll tool and the session it belongs to.
TOOL_JOB_KEY = 'tool_job'


def record_tool_job(tool: str, content, function_map) -> Optional[str]:
    """A tool answer that leaves a job running becomes a task in this
    session's ledger, DELEGATED to the tool, naming the step that called it
    (#186, owner 12-08: "async task completion notification all canonicalised
    to framework").  The answer names its job and poll tool, as
    media_agent.generate_media does: {"status": "pending", "task_id",
    "poll_tool"}, or "partial" with "pending_task_id".  Not the step's child:
    the ledger reads a child as "wait for it", and the conversation must not
    wait for a song.  Returns the task id, or None when
    the answer names no job, its poll tool is not a module function, or no
    ledger holds the session."""
    try:
        answer = json.loads(content) if isinstance(content, str) else content
    except ValueError:
        return None
    if not isinstance(answer, dict) or not answer.get('poll_tool'):
        return None
    job_id = answer.get('task_id' if answer.get('status') == 'pending'
                        else 'pending_task_id')
    poll = (function_map or {}).get(answer['poll_tool'])
    poll = getattr(poll, '_origin', poll)
    if not job_id or poll is None or '<' in getattr(poll, '__qualname__', '<'):
        return None
    from hartos.threadlocal import thread_local_data
    user_id = thread_local_data.get_user_id()
    prompt_id = thread_local_data.get_prompt_id()
    user_prompt = f'{user_id}_{prompt_id}'
    ledger = _ledger_registry.get(user_prompt) if user_id and prompt_id else None
    if ledger is None:
        return None
    task_id = f'tool_job_{job_id}'
    if task_id in ledger.tasks:
        return task_id
    step = action_in_progress(user_prompt)
    from agent_ledger.core import Task, TaskType
    # The step is named in the context, not as parent_task_id: the ledger's
    # _check_and_unblock_parent counts every task under a parent, so a song
    # still composing would hold a step BLOCKED on its split forever.
    task = Task(task_id, f'{tool} job {job_id}', TaskType.INTERMEDIATE,
                context={TOOL_JOB_KEY: {
                    'tool': tool, 'job_id': str(job_id),
                    'step': f'action_{step}' if step is not None else None,
                    'poll_tool': answer['poll_tool'],
                    'poll': f'{poll.__module__}:{poll.__qualname__}',
                    'user_id': str(user_id), 'prompt_id': str(prompt_id)}})
    if not (ledger.add_task(task, defer_save=True)
            and ledger.delegate_task(task_id, tool, 'tool_job')):
        return None
    return task_id


def settle_tool_jobs() -> int:
    """Ask each open tool job its own poll tool once (a status read, no LLM)
    and settle it through the ledger's delegation edge (#186).  A finished
    job completes (complete_delegation: the ledger saves, then emits
    task_completed) and its person is told by the existing notification; a
    failed one fails; one still running, or whose service is out of reach,
    waits.  Returns how many were settled.  The daemon tick calls it."""
    import importlib
    from integrations.service_tools.media_agent import MEDIA_FAILED_STATUSES
    delegated = _get_ledger_task_status().DELEGATED
    settled = 0
    for user_prompt, ledger in _ledger_registry.items():
        for task in list(ledger.tasks.values()):
            job = (task.context or {}).get(TOOL_JOB_KEY)
            if not job or task.status != delegated:
                continue
            try:
                module, _, name = job['poll'].partition(':')
                answer = json.loads(getattr(importlib.import_module(module),
                                            name)(job['job_id']))
                if answer.get('status') == 'completed':
                    if ledger.complete_delegation(
                            task.task_id, answer, reason='its tool finished it'):
                        settled += 1
                        try:
                            _tell_the_person_a_tool_job_is_ready(task.task_id, job)
                        except Exception:
                            # The job is done and is not asked again; their next
                            # turn still carries it (ready_tool_jobs).
                            logger.warning(
                                f"[TOOL-JOB] {user_prompt}: {task.task_id} is done, "
                                f"but its person was not told", exc_info=True)
                elif (answer.get('status') in MEDIA_FAILED_STATUSES
                      and not answer.get('unreachable')):
                    if ledger.fail_task(task.task_id,
                                        str(answer.get('error') or 'failed')):
                        settled += 1
            except Exception:
                # One job's poll or push must not stop the others; it is
                # asked again next tick if it is still open.
                logger.warning(f"[TOOL-JOB] {user_prompt}: {task.task_id} "
                               f"could not be settled", exc_info=True)
    return settled


def _tell_the_person_a_tool_job_is_ready(task_id: str, job: dict) -> None:
    """The existing notification for a finished tool job: a bell row whose
    deeplink opens the agent's chat (NotificationBell's generic deeplink
    contract) and its Firebase push with the phone contract's prompt_id and
    node keys (as person_ask.ask_push)."""
    from integrations.social.fleet_command import self_node_keys
    from integrations.social.models import db_session
    from integrations.social.services import NotificationService, UserService
    prompt_id = job['prompt_id']
    # Its own words, as every push gives them (person_ask.ask_push, consent_service):
    # the installed Notification (hevolve-database sql.models) holds no titles.
    title = 'Ready for you'
    body = 'I have this ready for you.'
    with db_session() as db:
        # A goal or daemon turn runs as an agent account: tell the person
        # who owns it, or nobody (as task_coordinator's goal contribution).
        user_id = UserService.person_to_notify(db, job['user_id'])
        if user_id is None:
            return
        user_id = str(user_id)
        NotificationService.create(
            db, user_id, 'agent_task_ready', source_user_id=prompt_id,
            target_type='agent', target_id=prompt_id,
            message=json.dumps({
                'text': body, 'task_id': task_id,
                'deeplink': f'/social/agent/{prompt_id}/chat?prompt_id={prompt_id}'}),
            push={'title': title, 'body': body, 'data': {
                'type': 'agent_task_ready', 'user_id': user_id,
                'prompt_id': prompt_id, 'title': title, 'body': body,
                **self_node_keys()}})


def ready_tool_jobs(user_prompt: str, request_id) -> str:
    """The tool jobs of this session that finished and no turn has seen yet,
    from its ledger, for the person's next turn (#186); each is marked handed
    to ``request_id`` so it rides one turn only.  '' when there are none."""
    ledger = _ledger_registry.get(user_prompt)
    if ledger is None:
        return ''
    completed = _get_ledger_task_status().COMPLETED
    lines = []
    for task in list(ledger.tasks.values()):
        job = (task.context or {}).get(TOOL_JOB_KEY)
        if not job or task.status != completed or job.get('handed_to'):
            continue
        lines.append(f"- {job['tool']} finished job {job['job_id']}: "
                     f"{json.dumps(task.result, default=str)[:1000]}")
        context = copy.deepcopy(task.context)
        context[TOOL_JOB_KEY]['handed_to'] = str(request_id)
        ledger.update_task_context(task.task_id, context)
    if not lines:
        return ''
    return ("(from your task ledger, not their words) Finished since they "
            "last spoke:\n" + '\n'.join(lines))


#: The key under which the person's answer is recorded on the ledger task's
#: context (record_user_answer, for CREATE's reply and REUSE's user_reply
#: alike): the one durable record that a step stopped for the person and was
#: answered.
USER_INPUT_EVIDENCE_KEY = 'user_input_evidence'


def _flow_index(flow):
    try:
        return int(flow)
    except (TypeError, ValueError):
        return flow


def record_user_answer(user_prompt: str, action_id: int, answer: str,
                       flow, request_id=None, sent_in=None) -> bool:
    """Record that the person answered this action in this flow, on the
    registered ledger task, through the ledger's own context setter so the
    integrity seal holds (#159).

    The ONE writer.  The create loop calls it once the wait is over, for a
    durable resume and for a block the ledger never held alike:
    block_for_user_input refuses a task that is not in progress, the reply
    then releases the gate with no resume (live 2026-10-10, agent 54), and
    without this record the step's question stays open (step_open_question
    reads the record) and the next verdict holds it again.  Tagged with the
    flow because action_id restarts per flow while
    the flow boundary keeps the ledger (create_action_with_ledger's reuse
    branch; add_actions_to_ledger skips a task id it already holds), so a
    later flow's action_N is the same task.  False when there is no ledger or
    no such task.

    ``request_id`` is the person's request whose turn posts the answer into
    the chat (CREATE's gate); the entry keeps it, so a retry of that request
    posting the same words again closes no question that request put out
    (window_question; review of 328ad07d0, must-fix 1).  ``sent_in`` is the
    request an answer kept unsaved came in, when a later request saved it
    (create_recipe._keep_unsaved_answer); the entry keeps it beside
    ``request_id``, so a late retry of it is no second answer either
    (reply_closes_open_question; review of 9cd51ded9, finding a).  Recorded
    under ``sent_in`` instead, the saving request's own retry posted the
    words after the question its round asked and closed it, and its later
    words were recorded as a second answer (review of b1fb02abd, must-fixes
    1 and 2).  REUSE's reply, recorded by the verifier hook, carries
    neither.

    The answer closes the oldest open ask of this action in this flow
    (ASK_DELIVERED_KEY) in the SAME context update and the same save: the
    ask closes when, and only when, the answer is recorded.  A failed save
    therefore leaves the ask open for the retry, and a reply the verifier
    refused (no record) leaves it open for the next one.  Once it is
    recorded, the question cards the session asked in that ask's turn close
    on every surface as answered in the chat (person_ask.close_asked_in;
    design_1125 A), and for the person's own words in the chat, typed or
    spoken, the session's cards from other turns that nothing waits on end as
    expired (owner 2026-12-18)."""
    ledger = _ledger_registry.get(user_prompt)
    task_id = f"action_{action_id}"
    task = ledger.tasks.get(task_id) if ledger else None
    if task is None:
        logger.warning("Cannot record the person's answer: %s holds no task "
                       "%s", user_prompt, task_id)
        return False
    before = dict(getattr(task, 'context', None) or {})
    context = dict(before)
    items = list(context.get(USER_INPUT_EVIDENCE_KEY) or [])
    items.append({
        'action_id': int(action_id),
        'flow': _flow_index(flow),
        'answer': str(answer),
        'timestamp': datetime.now(timezone.utc).isoformat(),
    })
    if request_id:
        items[-1]['request_id'] = str(request_id)
    if sent_in and str(sent_in) != str(request_id or ''):
        items[-1]['sent_in'] = str(sent_in)
    context[USER_INPUT_EVIDENCE_KEY] = items
    asks = [dict(e) if isinstance(e, dict) else e
            for e in (context.get(ASK_DELIVERED_KEY) or [])]
    closed = None
    for entry in asks:
        if _is_open_ask(entry, flow):
            entry['answered'] = True
            context[ASK_DELIVERED_KEY] = asks
            closed = entry
            break
    if not ledger.update_task_context(task_id, context, defer_save=True):
        return False
    if ledger.save() is False:
        # The write is not durable, so it is not a record: put the sealed
        # context back the way resume_blocked_action restores its task, and
        # let the caller keep the gate so the same answer can be retried
        # (G3: an answer that lives only in memory must not clear the ask).
        ledger.update_task_context(task_id, before, defer_save=True)
        logger.error("Could not persist the person's answer for %s: ledger "
                     "persistence failed; the gate stays", task_id)
        return False
    logger.info(f"Recorded the person's answer for {task_id} (flow {flow})")
    if closed is not None and closed.get('via') != 'escalation':
        # The step took the typed reply as its answer, so the cards this
        # session asked in the turn the step asked in close on every surface
        # as answered in the chat (design_1125 A, v4 N2).  Not an
        # escalation's (B2b): answered on its card, and all of a goal's turns
        # share daemon_<goal id>, which would close its other cards.
        # The person's own words, typed or spoken, also end the session's
        # stale cards from other turns (close_asked_in), so it is told the
        # turns they came in: the request and the one a kept answer came in
        # (CREATE's gate), else the running turn (REUSE's verifier hook and
        # turn exit).  A card's answer (record_card_answers, CARD_ANSWER_KEY)
        # is not the person's words in the chat.
        from integrations.agent_engine.person_ask import close_asked_in
        turns = ()
        if not str(request_id or '').startswith(CARD_ANSWER_KEY):
            if request_id:
                turns = (request_id, sent_in)
            else:
                from core.llm_outbound_logger import turn_request_id
                turns = (turn_request_id(),)
        close_asked_in(user_prompt, closed.get('request_id'), answer, answered_in=turns)
    return True


def recorded_answer_requests(user_prompt: str, action_id: int,
                             flow=None) -> list:
    """The person's answers recorded for this action (record_user_answer),
    oldest first, each as (answer, the request whose turn carried it, None
    when none was recorded): in ``flow``, or in any flow when it is None.
    Blank answers are left out.

    What window_asked reads to know a message in a step's window came from
    the person.  The seat it was posted from does not say so: CREATE posts
    every turn's text from the user proxy, a daemon tick's "Build the agent
    now" too, and the model's "Noted." after that tick completed a step
    whose question was still open (review of ec41bdbf6, P5).  Only a
    genuine reply is recorded (the gate's is_genuine_user_request), so a
    daemon, expert or visual turn's text is never among these."""
    return [(str(entry.get('answer')),
             str(entry['request_id']) if entry.get('request_id') else None)
            for entry in _recorded_answer_entries(user_prompt, action_id, flow)]


def _recorded_answer_entries(user_prompt: str, action_id: int,
                             flow=None) -> list:
    """The answer entries record_user_answer kept on this action's ledger
    task, oldest first: in ``flow``, or in any flow when it is None.  Blank
    answers are left out.  The walk recorded_answer_requests and
    _requests_that_answered both read.  ``action_id`` None: every action's,
    task by task (build_answer_blanks)."""
    ledger = _ledger_registry.get(user_prompt)
    if not ledger:
        return []
    tasks = (list(ledger.tasks.values()) if action_id is None
             else [ledger.tasks.get(f"action_{action_id}")])
    wanted = None if flow is None else _flow_index(flow)
    return [entry for task in tasks
            if isinstance(getattr(task, 'context', None), dict)
            for entry in (task.context.get(USER_INPUT_EVIDENCE_KEY) or [])
            if isinstance(entry, dict)
            and (wanted is None or entry.get('flow') == wanted)
            and str(entry.get('answer') or '').strip()]


def _requests_that_answered(user_prompt: str, action_id: int) -> set:
    """Every request that already gave this action an answer, in any flow:
    the request each recorded answer's turn posted it in, and for an answer
    kept unsaved first, the request it came in (record_user_answer's
    ``sent_in``).  A retry of either is no second answer
    (reply_closes_open_question)."""
    found = set()
    for entry in _recorded_answer_entries(user_prompt, action_id):
        for key in ('request_id', 'sent_in'):
            if entry.get(key):
                found.add(str(entry[key]))
    return found


def recorded_answers(user_prompt: str, action_id: int, flow=None) -> list:
    """The words of recorded_answer_requests alone, for the readers that
    close a question on them (REUSE's scans, whose own words ride inside a
    dispatch and close nothing)."""
    return [answer for answer, _request in
            recorded_answer_requests(user_prompt, action_id, flow)]


def _word_forms(value):
    """Patterns for ``value`` as a whole word, in any case: as written and
    as a JSON string writes it (a tool call's arguments are JSON, where a
    Tamil name can stand as \\u escapes)."""
    forms = {value, json.dumps(value)[1:-1],
             json.dumps(value, ensure_ascii=False)[1:-1]}
    return [re.compile(r'(?<!\w)' + re.escape(form) + r'(?!\w)', re.IGNORECASE)
            for form in forms]


def _holds_word(text, value) -> bool:
    return any(p.search(str(text or '')) for p in _word_forms(value))


#: The blanks the plan author writes for a person's details (d1d88c954,
#: hartos/gather_agentdetails.py's "PEOPLE ARE BLANKS" rule), and
#: <family_names> (review of 32a34f214).  A blank this agent's own plan
#: writes is a person's too (build_answer_blanks).
PERSON_BLANKS = frozenset({
    '<child_name>', '<mother_name>', '<father_name>', '<home_language>',
    '<known_words>', '<family_names>'})


def _is_number(text) -> bool:
    return bool(re.fullmatch(r'[+-]?\d+(?:\.\d+)?', str(text).strip()))


def _told_apart(text) -> bool:
    """Whether ``text`` can be told apart from the agent's own words: one
    of its words has four or more characters and is not a number.  "yes",
    "ok", "one", "the", "Ba" and "4" cannot (review of 32a34f214)."""
    return any(len(word) >= 4 and not _is_number(word)
               for word in (w.strip(string.punctuation) for w in str(text).split()))


#: The words a memory key names a person or a person's name by, as the last
#: word of one of its parts (_names_a_person).  The key is the agent's own
#: label for what it saved, and a compound names what it is by its last
#: word: kid_name is a name, family_members are people, parent_present is
#: whether one is there (review rv_66reuse of 9f5fcd0ca).
_PERSON_WORDS = frozenset({
    'name', 'person', 'people', 'child', 'children', 'kid', 'son', 'daughter',
    'baby', 'babies', 'boy', 'girl', 'mother', 'father', 'mom', 'mum', 'mummy',
    'mommy', 'dad', 'daddy', 'parent', 'member', 'family', 'families',
    'sibling', 'brother', 'sister', 'grandmother', 'grandfather',
    'grandparent', 'grandma', 'grandpa', 'aunt', 'uncle', 'cousin',
    'relative', 'friend', 'teacher', 'therapist', 'caregiver', 'guardian',
    'wife', 'husband', 'spouse', 'student', 'learner', 'patient', 'client'})


def _names_a_person(path) -> bool:
    """Whether memory key ``path`` names a person or a person's name: one
    of its parts ('family_members', or 'first_name' in 'child.first_name')
    has a last word in _PERSON_WORDS (or its plural) or ending in "name"
    (nickname).  So everything kept under a person is that person's
    (family_members.relation), and parent_present, lesson_felt and
    child_age name no person: their "Yes", "great" and 4 are words the
    agent writes too."""
    for part in str(path).split('.'):
        words = re.findall(r'[A-Za-z]+', re.sub(r'([a-z])([A-Z])', r'\1 \2', part))
        last = words[-1].lower() if words else ''
        if any(word in _PERSON_WORDS or word.endswith('name')
               for word in (last, last[:-1] if last.endswith('s') else last)):
            return True
    return False


def _about_a_person(path) -> bool:
    """Whether memory key ``path`` is kept about a person: a word of one of
    its parts, or that word without a plural s, is a person's word other
    than "name" (child_responses.name_recognition.name, family_members,
    mother).  agent.name and game_name name no person, only a thing's name
    (#282, review hartos-91)."""
    for part in str(path).split('.'):
        for word in re.findall(r'[A-Za-z]+', re.sub(r'([a-z])([A-Z])', r'\1 \2', part)):
            word = word.lower()
            if {word, word[:-1] if word.endswith('s') else word} & (_PERSON_WORDS - {'name'}):
                return True
    return False


def _holds_names(path) -> bool:
    """Whether memory key ``path`` says its value IS names, not only whose
    it is: its last part names a person or a name (_names_a_person on that
    part: family_members, child_name, child.first_name, mother).
    child.progress and child.mood say whose a note is, and the note is the
    person's own words, where a lowercase word is no name (review
    rv_66reuse of ddd8552e7).  known_words, the words a child already says,
    is no name either: they are the lesson's own words ("Say ball"), not
    what tells one family from another, so the list is blanked where it
    stands whole (<known_words>) and never word by word."""
    return _names_a_person(str(path).rsplit('.', 1)[-1])


#: What a model writes where it has no name to save.  Not names.
_NO_NAME_VALUES = frozenset({'unknown', 'unnamed', 'anonymous', 'none', 'null',
                             'n/a', 'na', 'tbd', 'pending', 'not set'})


def _reads_as_a_name(text) -> bool:
    """A saved value nobody said reads as a made-up name: every word is
    written with a capital ("Liam", "Meena Kumari"), none is a function word
    (grounded_facts.STOPWORDS) and the whole is not what a model writes for
    "no name yet" (_NO_NAME_VALUES).  "not yet" has no capital; "Unknown" is
    a no-name value.  A word that says who a person is (_PERSON_WORDS:
    "Child", "Friend", "Kid") is no name either: child_name "Child" made
    every "child" of the lesson read "<child_name>" (review of 4326f94a7).
    A script without capitals gives no made-up name here:
    there a capital tells nothing, and a wrong blank costs the lesson its
    words (_names_in)."""
    from integrations.agent_engine.grounded_facts import STOPWORDS
    text = str(text or '').strip()
    words = text.split()
    if not words or text.casefold() in _NO_NAME_VALUES:
        return False
    return all(w[:1].isupper() and w.casefold() not in STOPWORDS
               and w.casefold() not in _NO_NAME_VALUES
               and w.casefold() not in _PERSON_WORDS for w in words)


_NAME_JUDGE_SCHEMA = {
    'type': 'object',
    'properties': {'one_persons_own_name': {'type': 'boolean'}},
    'required': ['one_persons_own_name'], 'additionalProperties': False}
#: What the model already said about a value saved under a key, by (value,
#: key).  By the value alone, "Teddy" judged under child.favorite_toy_name
#: answered for a made-up child called "Teddy" under child_name too, and that
#: name was banked unblanked without the model being asked (review of
#: 40388d50f, rv_40388, 2026-11-29).  Bounded and aged like the ledger
#: registry beside it.  A question the model did not answer is remembered
#: as None, so one banking pass does not wait out the timeout once per use
#: of the value; it is asked again when the entry ages out.
_name_judged = TTLCache(ttl_seconds=28800, max_size=10000, name='name_judged')
#: How long an unanswered question is not asked again: the ask's own wait,
#: taken twenty times.
_NAME_ASK_TIMEOUT = 15.0
_name_unanswered = TTLCache(ttl_seconds=int(_NAME_ASK_TIMEOUT * 20),
                            max_size=10000, name='name_unanswered')


def _model_says_it_is_no_name(text, path) -> bool:
    """True when the node's model, asked once, says ``text`` is not one
    person's own name but a word people call someone by or a word for a
    thing: "Amma", "Appa", "Paati", "Teddy".

    _reads_as_a_name goes by capitals, and by that "Amma" saved under
    mother_name reads as a made-up name: "Say Amma. Now say Appa." was
    banked, and written into the recipe REUSE replays, as "Say
    <mother_name>. Now say Appa." (review of b7c7923a8, rv_create,
    2026-11-28).  Which words are names is for a model to say, in any
    language, not for a word list (owner 2026-11-26).

    One stateless question through the one model door (core.llm_json.
    ask_model_json), only for a value nobody said in those words that
    already reads as a name, so it is rare.  The question goes to the node's
    own configured model, the one the build's turns already go to.  False
    when the model cannot be asked or does not say: the value then stays
    what _reads_as_a_name took it for."""
    key = (str(text).strip().casefold(), str(path))
    known = _name_judged.get(key)
    if known is not None:
        return known
    # Membership, not get(): a read through get() renews the entry
    # (core.session_cache.TTLCache), so a value banked every few minutes
    # was never asked about again and stayed a blank (review of 4b58e013d).
    if key in _name_unanswered:
        return False
    try:
        from core.llm_json import ask_model_json
        reply = ask_model_json(
            f'An assistant saved the value '
            f'"{text}" in its notes under the key "{path}".  Is "{text}" the '
            f'own given name of one particular person (like "Liam" or '
            f'"Meena"), or is it a word people call someone by, such as a '
            f'word for mother, father or grandmother in any language, or a '
            f'word for a thing?  Answer one_persons_own_name true only for '
            f'the own given name of one particular person.',
            _NAME_JUDGE_SCHEMA, 'made_up_name', max_tokens=20,
            timeout=_NAME_ASK_TIMEOUT, once=True)
    except Exception as e:
        logger.debug(f'made-up name: the model could not be asked: {e}')
        _name_unanswered[key] = True
        return False
    verdict = (reply or {}).get('one_persons_own_name')
    if not isinstance(verdict, bool):
        _name_unanswered[key] = True
        return False
    _name_judged[key] = not verdict
    return not verdict


def _names_in(text, names) -> list:
    """``text``, a person's detail as the agent saved it, and each name in
    it.  A capital letter marks a name where it tells one: a word written
    with a capital after an item's first word, or every word when all are
    written so.  "Amma is Lakshmi" gives Lakshmi and "My mother is Lakshmi"
    no "My"; "Meena Kumari" gives both names.

    ``names``: the key says the value IS names (_holds_names), so also each
    item of a list ("Lakshmi, Ravi", "Lakshmi and Ravi"; matched whole, a
    step that named one parent kept the name, review rv_66reuse), and where
    a capital tells nothing, at an item's first word or in an item with
    none after it ("amma is lakshmi", "Amma is lakshmi" as a phone types
    it), each word that can be told apart from the agent's words
    (_told_apart: four letters or more) and is no function word
    (grounded_facts.STOPWORDS: "this", "their"), so "Lakshmi is Amma" gives
    Lakshmi too (review rv_66reuse of 8c52b8908).  Under any other person's
    key a lowercase word or a part of a list is the person's own words:
    read as names, the note "she is doing great, she says ball now" saved
    as child.progress made "Say ball. Great job!" read "Say
    <child_progress>. <child_progress> job!" (review rv_66reuse of
    ddd8552e7).

    A script with no capitals (Tamil) is one where a capital tells nothing,
    not one where every word is written as a name: read so, "இது" ("this")
    in the parent's answer made the lesson's "யாரு இது? அம்மா? அப்பா?" lose
    it (same review).  The caller keeps a word the agent said first."""
    from integrations.agent_engine.grounded_facts import STOPWORDS
    found = [text]
    for item in re.split(r'[,;/&\n]|\band\b', text, flags=re.IGNORECASE):
        if names:
            found.append(item.strip(string.punctuation + string.whitespace))
        words = [w for w in (w.strip(string.punctuation) for w in item.split()) if w]
        named = [len(w) > 1 and w[0].isupper() for w in words]
        if len(words) > 1:
            found += [w for i, w in enumerate(words)
                      if (named[i] and (i or all(named)))
                      or (names and (not i or not any(named[1:]))
                          and _told_apart(w) and w.lower() not in STOPWORDS)]
    return list(dict.fromkeys(f for f in found if f))


def _plan_blanks(user_prompt) -> set:
    """The blanks this agent's plan writes: its ledger tasks' text, which
    the plan author wrote before anyone answered (d1d88c954)."""
    from core.agent_tools import _ANGLE_BLANK
    ledger = _ledger_registry.get(user_prompt)
    return {blank for task in (list(ledger.tasks.values()) if ledger else [])
            for blank in re.findall(_ANGLE_BLANK,
                                    str(getattr(task, 'description', '') or ''))}


def _saved_leaves(path, value):
    """(memory key path, text) for each text or number a save_data_in_memory
    call stored: a JSON object's leaves under their dotted paths."""
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            value = parsed
    if isinstance(value, dict):
        return [leaf for key, item in value.items()
                for leaf in _saved_leaves(f'{path}.{key}', item)]
    if isinstance(value, list):
        return [leaf for item in value for leaf in _saved_leaves(path, item)]
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return []
    return [(path, str(value).strip())]


def build_answer_blanks(user_prompt: str, messages, model_text=False) -> list:
    """What the person told CREATE while their agent was being built, each
    with the blank a banked step writes in its place, as [(text, blank)],
    longest text first (blank_build_answers).

    An agent is built once and used by many people, and a person is a blank
    in it (d1d88c954: <child_name>, <home_language>, <known_words>, filled
    per person at run time).  The person's words are the answers the create
    gate recorded on this session's ledger, every action's and flow's
    (record_user_answer).  Only what the code knows is a person's detail is
    blanked wherever it stands: a value the agent saved from one of them,
    the whole answer or words of it, under a person's key, is written as
    that key's blank, "<child_name>" for child_name or child.name.  A
    person's key is one whose blank the plan author writes for a person
    (PERSON_BLANKS) or this agent's own plan writes (its ledger tasks'
    text), or one that names a person or a person's name (_names_a_person:
    family_members, kid_name, child.first_name, mother, name), written as
    its blank or, when that is no blank's shape (<name>, <mother>), as the
    saved mark; with only the exact blanks, the names the demo speech agent
    saves as family_members stayed (review rv_66reuse of 9f5fcd0ca).  A
    person's detail is blanked whole and name by name (_names_in: "Lakshmi,
    Ravi" gives Lakshmi and Ravi), its lowercase words and list parts only
    where the key says the value IS names (_holds_names: family_members,
    not child.progress or known_words).  A value saved for everyone who
    uses the agent (save_data_in_memory for_everyone) is no person's
    detail and no answer to guess at, whatever its key: owner ruling
    2026-10-17, a value saved for everyone is never one person's data
    ("Fruit Match" saved as game_name made "show the first fruit" read
    "show the first <game_name>", review rv_66reuse of 8c52b8908).
    Anything else the person said, a value saved under another key ("yes"
    as parent_present)
    or an answer used with no save, is written as
    the outline's saved mark (core.constants.outline_marker, "<saved_str>")
    only when it can be told apart from the agent's own words (_told_apart:
    a word of four or more characters, not a number).  "yes", "ok", "one",
    "the" and "4" stay as written: blanked, "Yes! OK, say it one more time:
    the ball" lost every word of the agent's (review of 32a34f214).

    A word the agent wrote before the person said it is the agent's: the
    lesson asks the child to say "ba" and the build's test child says "Ba",
    and the syllable is the lesson's.  The agent's words are what a seat of
    the group other than the person's (PERSON_SEATS) wrote, in its text or
    its calls' arguments, not a dispatch (which carries the person's words
    after its marker) nor a tool's result.  The person said it in their
    seat's message that carries their recorded answer, so a task text that
    only mentions a word is not that.  A word the person never said in this
    trace (the build restarted after they answered) is theirs.

    ``model_text``: the blanks for text the model wrote itself, a recipe's
    steps, code, action and jobs (create_recipe.
    _blank_build_answers_in_reply), whose words are the agent's own: only
    a value saved under a person's key, and no number.  The saved mark's
    rule guesses the person's words by their length.  The trace bank keeps
    it for a call's arguments: REUSE shows a banked call by its argument
    names only (reuse_recipe._step_without_values), so a word blanked
    there by mistake is never replayed.  REUSE shows the steps the model
    wrote as they are, and there the guess blanked the lesson: a reply
    "Done" or "great" made "When the child is done, say Great job!" read
    "When the child is <saved_str>, say <saved_str> job!" (review of
    c72dc3443).  A number the model wrote is the agent's, a whole JSON
    value as in its text: a job's repeat count of 4 became the text
    "<child_age>" while the 4 in "Practise 4 words" stayed."""
    answers = [a.strip() for a in recorded_answers(user_prompt, None)]
    if not answers:
        return []
    from core.agent_tools import _ANGLE_BLANK
    from core.config_cache import flag_value
    from core.constants import outline_marker
    saved = outline_marker('str')
    persons = PERSON_BLANKS | _plan_blanks(user_prompt)
    everyone = set()
    messages = [m for m in (messages or []) if isinstance(m, dict)]

    def agents_words(m):
        if (m.get('role') == 'tool' or m.get('tool_responses')
                or not m.get('name') or str(m['name']) in _PERSON_SEATS
                or dispatch_action_id(m.get('content')) is not None):
            return []
        return [m.get('content')] + [
            ((call or {}).get('function') or {}).get('arguments')
            for call in (m.get('tool_calls') or []) if isinstance(call, dict)]

    def theirs(text):
        said = [a for a in answers if _holds_word(a, text)]
        agent_first = False
        for m in messages:
            if (str(m.get('name') or '') in _PERSON_SEATS
                    and _carries_recorded_answer(m.get('content'), said)):
                return not agent_first
            agent_first = agent_first or any(
                _holds_word(words, text) for words in agents_words(m))
        return True

    blanks = {}

    def note(text, blank):
        if text and text.casefold() not in blanks and theirs(text):
            blanks[text.casefold()] = (text, blank)

    for m in messages:
        for call in (m.get('tool_calls') or []):
            fn = (call.get('function') or {}) if isinstance(call, dict) else {}
            if fn.get('name') != 'save_data_in_memory':
                continue
            try:
                args = json.loads(fn.get('arguments') or '')
            except ValueError:
                continue
            if not isinstance(args, dict) or not isinstance(args.get('key'), str):
                continue
            # Read as the tool reads it (save_data_in_memory).
            for_everyone = flag_value(args.get('for_everyone'), False)
            for path, text in _saved_leaves(args['key'].strip(), args.get('value')):
                if for_everyone:
                    everyone.add(text.casefold())
                    continue
                blank = '<' + path.replace('.', '_') + '>'
                if blank not in persons and _names_a_person(path):
                    # <name>, <mother>: no blank's shape, so a send would
                    # pass it on; the saved mark instead.
                    blank = blank if re.fullmatch(_ANGLE_BLANK, blank) else saved
                elif blank not in persons:
                    if (text and _told_apart(text) and not model_text
                            and any(_holds_word(a, text) for a in answers)):
                        note(text, saved)
                    continue
                # A name nobody said, saved where names of a person go, is
                # one the model made up (#282: "Liam" as the child's name in
                # flow 8 of the speech agent, banked word for word for every
                # family).  It is that key's blank as well, so the next
                # person's own name goes there.
                #
                # Only the value as a whole, and only when it reads as a
                # name (_reads_as_a_name).  Word by word, as a said name is
                # read, a value that was no name blanked the lesson: "not
                # yet" under child_responses.name_recognition.name made "If
                # the child has not yet said a word" read "has <...> said a
                # word", and "Unknown" blanked every "unknown" (review of
                # ff09dcf68).
                for name in _names_in(text, _holds_names(path)):
                    if (any(_holds_word(a, name) for a in answers)
                            and not (model_text and _is_number(name))):
                        note(name, blank)
                if (_holds_names(path) and _about_a_person(path)
                        and _reads_as_a_name(text)
                        and not any(_holds_word(a, text) for a in answers)
                        and not _model_says_it_is_no_name(text, path)):
                    note(text, blank)
    for answer in (() if model_text else answers):
        if _told_apart(answer) and answer.casefold() not in everyone:
            note(answer, saved)
    return sorted(blanks.values(), key=lambda pair: -len(pair[0]))


def blank_build_answers(text, blanks, keep=()):
    """``text`` with each of the person's words in ``blanks``
    (build_answer_blanks) written as its blank, wherever it stands as a
    whole word, in any case, as written or JSON-escaped.  ``text`` can also
    be JSON already read (a recipe the model wrote, create_recipe.
    _blank_build_answers_in_reply), blanked the same way and returned as a
    new value; a key in ``keep`` keeps its value as it is.

    A JSON text (a tool call's arguments) is blanked value by value and
    written again, so it stays JSON.  A number the person gave is blanked
    only where it is a whole JSON value, as the quoted blank ("value":
    "<child_age>"); in other text and in code it is left as written, since
    time.sleep(4) and "step 4" are the agent's (review of 32a34f214: "value":
    <child_age> was no JSON, time.sleep(<child_age>) no code)."""
    if not blanks:
        return text
    if isinstance(text, (dict, list)):
        return _blank_json_values(text, blanks, keep)
    if not isinstance(text, str):
        return text
    if text.lstrip()[:1] in ('{', '['):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            blanked = _blank_json_values(parsed, blanks, keep)
            return (text if blanked == parsed
                    else json.dumps(blanked, ensure_ascii=False))
    return _blank_words(text, blanks)


def _blank_words(text, blanks):
    for value, blank in blanks:
        if _is_number(value):
            continue
        for pattern in _word_forms(value):
            text = pattern.sub(lambda _m: blank, text)
    return text


def _blank_json_values(node, blanks, keep=()):
    if isinstance(node, dict):
        return {key: item if key in keep else _blank_json_values(item, blanks, keep)
                for key, item in node.items()}
    if isinstance(node, list):
        return [_blank_json_values(item, blanks, keep) for item in node]
    if isinstance(node, bool) or not isinstance(node, (str, int, float)):
        return node
    if _is_number(node):
        return next((blank for value, blank in blanks
                     if _is_number(value) and str(value).strip() == str(node).strip()),
                    node)
    return _blank_words(node, blanks) if isinstance(node, str) else node


def _carries_recorded_answer(content, answers) -> bool:
    """``content`` holds one of ``answers`` as whole lines: the person's
    recorded words as their turn posted them, alone, or after the words an
    earlier unsaved answer owed the turn, one per line
    (create_recipe._answer_for_this_turn).  An answer of several lines must
    appear as the same run of lines.  Lines compare with surrounding spaces
    ignored, as create_recipe._same_message compares a resend."""
    def lines(text):
        return [line.strip() for line in str(text or '').strip().splitlines()]
    posted = lines(content)
    for answer in answers or ():
        wanted = lines(answer)
        if wanted and any(posted[i:i + len(wanted)] == wanted
                          for i in range(len(posted) - len(wanted) + 1)):
            return True
    return False


def _answer_and_request(answer) -> tuple:
    """One recorded answer as window_question reads it: (its words, the
    request whose turn carried it).  A plain string is an answer whose
    request is not known (recorded_answers, REUSE's scans): it closes every
    question before it, as every answer did before requests were kept."""
    if isinstance(answer, (tuple, list)) and len(answer) == 2:
        words, request = answer
        return str(words or ''), (str(request) if request else None)
    return str(answer or ''), None


def _receipt_request(body) -> Optional[str]:
    """The request a send went out in, read off the send tool's own success
    reply ("Message sent successfully to user with request_id: <id>",
    SEND_DELIVERED_PREFIX).  CREATE's copy (create_recipe.
    send_message_to_user1) writes the send's id, the turn's request with
    '-intermediate-<n>' after it (crossbar_publish.send_request_id); REUSE's
    writes the turn's bare.  None when ``body`` is not a delivered send; ''
    when it names no request."""
    if not send_delivered(body):
        return None
    _, found, request_id = str(body).partition('with request_id:')
    request_id = request_id.strip() if found else ''
    return request_id.partition('-intermediate')[0]


def _receipt_request_id(message) -> str:
    """The request a delivered send in tool message ``message`` went out in
    (_receipt_request).  Every result in one tool message comes from one
    round of one turn, so any delivered one names it.  '' when none does."""
    if not isinstance(message, dict):
        return ''
    responses = message.get('tool_responses')
    bodies = ([r.get('content') for r in responses if isinstance(r, dict)]
              if isinstance(responses, list) else [])
    bodies.append(message.get('content'))
    for body in bodies:
        request_id = _receipt_request(body)
        if request_id:
            return request_id
    return ''


def step_open_question(user_prompt: str, action_id: int):
    """The question ``action_id``'s window holds open in the session's
    registered group chat, as (message index, the text sent, the request it
    went out in), or None: window_question with the answers recorded for the
    action in any flow, each with the request that carried it
    (recorded_answer_requests; CREATE's ledger keeps one task per action id
    across flows).

    CREATE's one reader of "the step's question is still open": through
    step_open_ask (with the step's card) it holds the step for its answer,
    and reply_closes_open_question reads it (the person's reply answers
    it)."""
    group_chat = get_registered_groupchat(user_prompt)
    if group_chat is None:
        return None
    messages = list(getattr(group_chat, 'messages', None) or [])
    found = window_question(messages, action_id,
                            recorded_answer_requests(user_prompt, action_id))
    if found is None:
        return None
    index, text = found
    return index, text, _receipt_request_id(messages[index])


def reply_closes_open_question(user_prompt: str, action_id: int, text,
                               request_id) -> bool:
    """Whether the person's message ``text``, sent in their request
    ``request_id``, answers the question ``action_id``'s window holds open
    (step_open_question).  False for a blank message and for the asking
    request's own retry: the request that asked is not its own answer, the
    rule REUSE (_user_reply_is_the_evidence) and the held gate
    (create_recipe._resume_prior_user_input_block, by the ask record) apply,
    read here off the asking send's receipt because nothing recorded an ask
    (the 10-19 web retry storm re-posts a request id with its words).  Any
    later request answers it, whatever its words: a "yes" after an earlier
    "yes" is an answer (review of c906283b6, must-fix 2: the words were
    compared, and a person who said the same thing twice was not heard).
    Also False when this request already gave the step its answer (a turn
    refused before its words were posted, then retried, recorded it twice),
    including an answer it sent that a later request saved (a kept answer's
    late retry; _requests_that_answered), and when the chat's newest order
    is another action's: a question left from an earlier order of the same
    action id (flow 0's action 3 seen from flow 1 before its action 3 runs)
    is no question of the current step (review of 328ad07d0).

    The create loop takes such a reply into its gate when nothing holds the
    step for the person (review of 65db06972, must-fix 3), so the one writer
    records it: only a recorded answer closes a question (window_asked;
    review of ec41bdbf6, P5)."""
    if not str(text or '').strip():
        return False
    request_id = str(request_id or '')
    if request_id and request_id in _requests_that_answered(user_prompt, action_id):
        return False
    group_chat = get_registered_groupchat(user_prompt)
    messages = list(getattr(group_chat, 'messages', None) or [])
    if latest_dispatch_before(messages, len(messages)) != action_id:
        return False
    question = step_open_question(user_prompt, action_id)
    return question is not None and question[2] != request_id


def person_waits_on(user_prompt: str, action_id: int, flow) -> bool:
    """Whether this one action waits for the PERSON's reply in this flow: its
    ledger task is BLOCKED with blocked_reason input_required AND it holds an
    open ask in the flow (ledger_open_ask).  The one reader of that question
    for CREATE (the reply after a restart, G5) and REUSE (_reuse_held_action).

    The block alone does not say it: _ask_for_help's park, the verifier hook
    and mark_action_waiting_for_user all write it, and only the last records
    an ask, and only when a person was asked.  Asked of one action, never a
    scan: the lowest blocked task answered action 2 with a reply meant for 3
    (hartos-00's review of cb13208d2, item 5).

    An ask held on a card (its record names the card, _record_the_persons_ask)
    waits only while that card can still be answered, by step_open_card's
    rule read from the one ask store (person_ask.ask_state): 'open' waits,
    and so does 'answered' (record_card_answers records it as the step's);
    dismissed, expired or not found ends the wait.  The ask is then marked
    abandoned (_abandon_open_asks), so every reader of the open ask agrees
    and the step's next question opens a new ask.  Live 16 Dec 2026 00:33
    IST, Reel Studio: a file card from 10 Dec that restarts had closed on
    the tablet still held step 1, and a new request was recorded as its
    answer.  A record that names no card (a question asked in the chat, any
    record older than this) is read as before and still waits across a
    restart (G5).  A card state that cannot be read keeps the wait.

    CREATE only.  No REUSE ask names a card: REUSE records its ask first
    (reuse_recipe._reuse_record_ask_in_window, with no card), so the hold's
    own record finds one open and writes nothing.  A REUSE step whose card
    closed still waits and takes the next reply, as before (pinned in
    tests/unit/test_a_closed_card_stops_taking_replies.py; whether REUSE
    keeps the card is the owner's call).

    Open with the owner (review of 662a9df10, M2): the record names the
    step's newest open card even when the step sent a chat question after
    it, so once that card closes the chat question's wait ends too and its
    answer after a restart is not taken.  Before 662a9df10 it was taken.

    Known limit: the ask store is one process's memory, so this holds where
    one process serves a node's asks (every launcher that runs main()).  A
    second worker process would read another worker's open card as gone:
    deploy/cloud/Dockerfile.prod starts 4 workers, and two compose files
    build it (deploy/cloud/docker-compose.yml and
    deploy/distributed/docker-compose.distributed.yml)."""
    ledger = _ledger_registry.get(user_prompt)
    task = ledger.tasks.get(f"action_{action_id}") if ledger else None
    if task is None:
        return False
    if (getattr(task, 'status', None) != _get_ledger_task_status().BLOCKED
            or getattr(task, 'blocked_reason', None) != 'input_required'):
        return False
    ask = ledger_open_ask(user_prompt, action_id, flow)
    if ask is None:
        return False
    card = ask.get('card')
    if not card:
        return True
    try:
        from integrations.agent_engine.person_ask import ask_state
        status = str((ask_state(card, str(user_prompt).rsplit('_', 1)[0])
                      or {}).get('status') or '').strip().lower()
    except Exception:
        logger.warning("The card %s of action %s in %s could not be read; "
                       "the step keeps waiting", card, action_id, user_prompt,
                       exc_info=True)
        return True
    if status in ('open', 'answered'):
        return True
    _abandon_open_asks(
        user_prompt, action_id, flow,
        why=f"its card {card} can no longer be answered ({status})")
    return False


#: The key under which a delivered question is recorded on the action's
#: ledger task (record_ask_delivered): REUSE's ask step when its question
#: reaches the person, and mark_action_waiting_for_user when a person's turn
#: asked.  One open entry per step and flow, closed when the person's answer
#: is recorded (record_user_answer, same save).  Read by ledger_open_ask and
#: person_waits_on.
ASK_DELIVERED_KEY = 'ask_delivered'

#: The group chat's own seats.  A message from one of them is pipeline text,
#: never the person's reply (the seed the person's words ride in is posted by
#: the user proxy, whatever name a resynced log gives it).
_PIPELINE_SEATS = frozenset({'ChatInstructor', 'StatusVerifier', 'Assistant',
                             'Helper', 'Executor'})

#: The seat the person's words arrive from: CREATE's user proxy
#: (create_recipe.create_agents, 'UserProxy') and REUSE's ('User').  In a
#: native group log every seat's text is role 'user', so the role alone
#: never says it came from the person.  One set, kept in core.constants so
#: the wire trim reads the same seats without importing hartos.
from core.constants import PERSON_SEATS as _PERSON_SEATS  # noqa: E402


def _is_open_ask(entry, flow=None) -> bool:
    """THE open-ask rule: an ask record that is neither answered nor
    abandoned, in ``flow`` (any flow when None).  ledger_open_ask,
    record_user_answer and _abandon_open_asks all read an ask through it
    (hartos-00's review of 077e779b7, item 1: written out three times with
    three rules, the answer closed an abandoned ask and left the fresh one
    open)."""
    return (isinstance(entry, dict)
            and not entry.get('answered') and not entry.get('abandoned')
            and (flow is None or entry.get('flow') == _flow_index(flow)))


def ledger_open_ask(user_prompt: str, action_id: int, flow) -> Optional[dict]:
    """The OLDEST open ask recorded for this action in this flow, or None.

    Oldest, not latest: the reply turn's seed re-posts the step and the model
    may send the question again, which would otherwise open a fresh ask under
    the reply's own request id and the answer would never match (hartos-f9's
    review, change 2).  record_ask_delivered opens no second ask while one is
    open, so normally there is exactly one."""
    ledger = _ledger_registry.get(user_prompt)
    task = ledger.tasks.get(f"action_{action_id}") if ledger else None
    context = getattr(task, 'context', None) if task is not None else None
    if not isinstance(context, dict):
        return None
    for entry in (context.get(ASK_DELIVERED_KEY) or []):
        if _is_open_ask(entry, flow):
            return entry
    return None


def person_waits_on_ask_from(user_prompt: str, request_id) -> bool:
    """Whether a step of session ``user_prompt`` waits for the person on a
    question it asked in turn ``request_id``: an open ask of the step
    (_is_open_ask, any flow) was recorded in that turn, and the step's state
    is one that waits for the person (ACTION_STATES_AWAITING_USER).  The
    CREATE and REUSE hold that person_ask.is_held reads for a card that
    session asked in that turn (design_1125 A, v4 N3 b), so the open-ask
    cap counts it.  False without a request id, a ledger or such a step.
    Read-only."""
    rid = str(request_id or '')
    ledger = _ledger_registry.get(user_prompt) if rid else None
    if not ledger:
        return False
    for task in list(ledger.tasks.values()):
        context = getattr(task, 'context', None)
        if not isinstance(context, dict):
            continue
        for entry in context.get(ASK_DELIVERED_KEY) or []:
            if (_is_open_ask(entry) and str(entry.get('request_id') or '') == rid
                    and get_action_state(user_prompt, entry.get('action_id'))
                    in ACTION_STATES_AWAITING_USER):
                return True
    return False


def _abandon_open_asks(user_prompt: str, action_id: int, flow=None,
                       why: str = 'the step gave up') -> bool:
    """Mark every open ask of this action abandoned, in any flow (_is_open_ask
    with no flow: a give-up ends the step's question whatever flow raised
    it), through the ledger's own context setter (the seal holds), when the
    step gives up.  With ``flow``, only that flow's open ask, and ``why``
    says in the log what ended it (person_waits_on: the card it was held on
    closed).  Best effort: a failed save is reverted and logged, never
    raised into the state write that called it.  The ask then stays open
    (review of 077e779b7, item 8): after a re-open it is the step's open ask
    again, record_ask_delivered opens no second one beside it, and the
    person's next answer closes it (the oldest open ask), so it never
    outlives an answer, but the step is held on its old request id, via and
    question until then."""
    try:
        ledger = _ledger_registry.get(user_prompt)
        task_id = f"action_{action_id}"
        task = ledger.tasks.get(task_id) if ledger else None
        if task is None:
            return False
        before = dict(getattr(task, 'context', None) or {})
        asks = [dict(e) if isinstance(e, dict) else e
                for e in (before.get(ASK_DELIVERED_KEY) or [])]
        changed = False
        for entry in asks:
            if _is_open_ask(entry, flow):
                entry['abandoned'] = True
                changed = True
        if not changed:
            return True
        context = dict(before)
        context[ASK_DELIVERED_KEY] = asks
        if not ledger.update_task_context(task_id, context, defer_save=True):
            return False
        if ledger.save() is False:
            ledger.update_task_context(task_id, before, defer_save=True)
            logger.error("Could not abandon the open ask of %s (%s): ledger "
                         "persistence failed", task_id, why)
            return False
        logger.info(f"Abandoned the open ask of {task_id}: {why}")
        return True
    except Exception as exc:
        logger.error("Abandoning the open ask of action %s in %s failed: %s",
                     action_id, user_prompt, exc)
        return False


_SENTENCE_BREAK = re.compile(r'(?<=[.!?])\s+|\n+')


def asked_part(text, limit: int = 300) -> str:
    """The part of a sent message that asks: its last run of sentences ending
    in '?' ("What's your name? And what would you like to drink?" stays
    whole), else its tail; at most ``limit`` characters, from the end.  A send
    is often a draft or a greeting with the question last (an email agent's
    draft, then "Would you like me to make any changes?"), so the head of it
    is not the question (hartos-3e's review of the (B) seed, MF1)."""
    text = str(text or '').strip()
    if not text:
        return ''
    parts = [p.strip() for p in _SENTENCE_BREAK.split(text) if p.strip()]
    last = max((k for k, p in enumerate(parts) if p.endswith('?')), default=None)
    if last is None:
        return text[-limit:].strip()
    first = last
    while first > 0 and parts[first - 1].endswith('?'):
        first -= 1
    return ' '.join(parts[first:last + 1])[-limit:].strip()


def record_ask_delivered(user_prompt: str, action_id: int, request_id,
                         message_index, flow, via=None, question=None,
                         calls_before_ask=None, card=None) -> bool:
    """Record that this ask step's question reached the person in the turn
    `request_id`, pointing at the send receipt or written question at
    `message_index`.  One open ask per step and flow: while one is open this
    is a no-op that still answers True.  Written through the ledger's own
    context setter so the integrity seal holds (#159); False when there is no
    ledger or task, or the save fails (the write is reverted).

    ``via`` says how it reached the person: 'send' (a send_message_to_user
    receipt that did not fail), 'reply' (the text the turn returned to them),
    'written' (a written answer that was neither), None when the caller
    knows no more (CREATE's wait).  Only 'send' and 'reply' let REUSE take
    the reply in place of the step's send (hartos-00's review of c26ae7932,
    item 1).  ``question`` is the text they were asked, which an id-less turn
    on the held step gets back (item 4); its first 1000 characters are kept,
    and ``asked`` (asked_part of the WHOLE text) is the question itself, which
    the person's next turn is read against (reuse _reuse_seed_message).
    ``calls_before_ask``: the tool-call ids made before the assistant message
    that asked (REUSE's _reuse_calls_before_ask).  Their results stand after
    the reply (tools_owed_after_reply): the read that found nothing is why
    the step asked, and owing it again would read nothing again and ask
    again (hartos-17's review, 2026-11-24).  None: not kept, and every tool
    the step names is owed after the reply, as before.
    ``card``: the id of the consent card the step is held on, when it is
    held on one (_record_the_persons_ask); person_waits_on reads the wait
    against it.  None: not kept, and the ask waits whatever any card does."""
    ledger = _ledger_registry.get(user_prompt)
    task_id = f"action_{action_id}"
    task = ledger.tasks.get(task_id) if ledger else None
    if task is None:
        return False
    if ledger_open_ask(user_prompt, action_id, flow) is not None:
        return True
    before = dict(getattr(task, 'context', None) or {})
    context = dict(before)
    items = list(context.get(ASK_DELIVERED_KEY) or [])
    item = {
        'action_id': int(action_id),
        'flow': _flow_index(flow),
        'request_id': str(request_id or ''),
        'message_index': message_index,
        'via': via,
        'question': str(question)[:1000] if question else None,
        'asked': asked_part(question) or None if question else None,
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'answered': False,
    }
    if calls_before_ask is not None:
        item['calls_before_ask'] = sorted(str(c) for c in calls_before_ask)
    if card:
        item['card'] = str(card)
    items.append(item)
    context[ASK_DELIVERED_KEY] = items
    if not ledger.update_task_context(task_id, context, defer_save=True):
        return False
    if ledger.save() is False:
        ledger.update_task_context(task_id, before, defer_save=True)
        logger.error("Could not persist the ask record for %s: ledger "
                     "persistence failed", task_id)
        return False
    logger.info(f"Recorded the ask of {task_id} (flow {flow}, request {request_id})")
    return True


def _user_reply_is_the_evidence(user_prompt: str, action_id: int, evidence: dict,
                                message: dict, agent, steers_spent=False) -> bool:
    """Whether a `user_reply` receipt is the person's answer to this step.

    The reply never completes a step by itself: the verifier's `completed`
    brought the caller here, and this only decides whether the cited reply
    may stand as that completion's evidence (#161; hartos-f9's contract).
    Four things have to hold.  The reply is non-empty (the seed's marker is
    always there, so the captured words are checked, not the message).  It
    came in a GENUINE user request (integrations.agent_engine.dispatch.
    is_genuine_user_request, the sole authority: a daemon or timer turn is a
    later request on the same session and an empty id is a standalone or
    WhatsApp turn; both hold the step rather than close it).  The step has an
    open ask recorded in an EARLIER request than the reply's (the 10-19 web
    retry storm re-posts the same request id, so a retried first message is
    not an answer).  And every tool the step's words name other than
    send_message_to_user has really run since the reply
    (tools_owed_after_reply, the rule REUSE's gate and receipt pick read
    too): "confirm, then pay" closes on the reply only once the payment ran
    after it, and "crawl4ai: fetch ..." flagged 'no' only once the crawl did
    (owner 20 Nov 2026, rv_b06b S6).  The ask's own send is the one tool a
    reply stands in for."""
    reply = str(evidence.get('reply') or '').strip()
    request_id = str(evidence.get('request_id') or '')
    if not reply or agent is not None:
        return False
    if (message.get('role') != 'user'
            or str(message.get('name') or '') in _PIPELINE_SEATS):
        return False
    try:
        from integrations.agent_engine.dispatch import is_genuine_user_request
    except Exception:
        return False
    if not is_genuine_user_request(request_id):
        logger.info("[REUSE-WAIT] action %s in %s: request %r is not a "
                    "person's turn, so its words are not the reply (standalone "
                    "and WhatsApp turns carry no id, #46)", action_id,
                    user_prompt, request_id)
        return False
    ask = (ledger_open_ask(user_prompt, action_id, evidence.get('flow'))
           or _ask_this_reply_closed(user_prompt, action_id,
                                     evidence.get('flow'), request_id))
    if ask is None or str(ask.get('request_id') or '') == request_id:
        return False
    action_text, named = _tools_this_action_names(user_prompt, action_id)
    return not tools_owed_after_reply(get_registered_groupchat(user_prompt),
                                      action_text, named,
                                      evidence.get('calls_before'),
                                      steers_spent=steers_spent)


def _ask_this_reply_closed(user_prompt: str, action_id: int, flow,
                           request_id) -> Optional[dict]:
    """The ask of this action in ``flow`` that stands for the one the
    person's reply in request ``request_id`` closed, read only when no ask is
    open: the NEWEST answered, unabandoned ask recorded in another request,
    when an answer from ``request_id`` is recorded in that flow.  Which ask
    that reply closed is not kept (record_user_answer closes the oldest open
    ask in the same save and records no link), so this is the newest answered
    one, not necessarily that very ask; the judge needs only an earlier
    request's ask (_user_reply_is_the_evidence).  None otherwise.

    CREATE records the reply when the held step resumes, before its verdict
    arrives, so by the time _user_reply_is_the_evidence reads the ask it is
    closed; REUSE records it after the gate (the verifier hook), so its ask is
    still open and this is never reached for it.  Live 2026-11-29 21:56:10,
    agent 357 step 2: with only the open ask read, the person's answer to a
    held CREATE step could never be its receipt, and the step gave up."""
    rid = str(request_id or '')
    if not rid:
        return None
    if not any(str(entry.get('request_id') or '') == rid
               for entry in _recorded_answer_entries(user_prompt, action_id, flow)):
        return None
    ledger = _ledger_registry.get(user_prompt)
    task = ledger.tasks.get(f"action_{action_id}") if ledger else None
    context = getattr(task, 'context', None) if task is not None else None
    if not isinstance(context, dict):
        return None
    wanted = None if flow is None else _flow_index(flow)
    for entry in reversed(context.get(ASK_DELIVERED_KEY) or []):
        if (isinstance(entry, dict) and entry.get('answered')
                and not entry.get('abandoned')
                and (wanted is None or entry.get('flow') == wanted)
                and str(entry.get('request_id') or '') != rid):
            return entry
    return None


def resume_from_user_input(user_prompt: str, action_id: int,
                           reason: str = "User responded") -> bool:
    """Resume a task the gate blocked for the person, through the one
    validated BLOCKED -> IN_PROGRESS edge.  The answer itself is recorded by
    record_user_answer, the create loop's one writer, tagged with the flow it
    answers; an `answer` argument here used to be a second writer whose
    entries carried no flow, so a reader of one flow's answers
    (recorded_answer_requests) ignored them (hartos-f9's review of
    94354c536, G7)."""
    return resume_blocked_action(user_prompt, action_id, reason)

# Add new states to ActionState enum:
class FlowState(Enum):
    DEPENDENCY_ANALYSIS = "dependency_analysis"
    TOPOLOGICAL_SORT = "topological_sort"
    SCHEDULED_JOBS_CREATION = "scheduled_jobs_creation"
    FLOW_RECIPE_CREATION = "flow_recipe_creation"
    FLOW_COMPLETED = "flow_completed"

class ActionState(Enum):
    """Updated state machine to match exact user requirements"""
    ASSIGNED = "assigned"                           # 1. Assign Each Action from array
    IN_PROGRESS = "in_progress"                    # 2. Action execute in progress
    STATUS_VERIFICATION_REQUESTED = "status_verification_requested"  # 3. Status requested to verifier
    COMPLETED = "completed"                        # 4. Action performed successfully and verified
    PENDING = "pending"                           # 5. Action pending completion by verifier
    ERROR = "error"                               # 6. Action error or json error
    FALLBACK_REQUESTED = "fallback_requested"     # 7. Action fallback requested to user
    FALLBACK_RECEIVED = "fallback_received"       # 8. Action fallback received from user
    RECIPE_REQUESTED = "recipe_requested"         # 9. Action recipe json creation requested to AI
    RECIPE_RECEIVED = "recipe_received"           # 10. Action recipe json received with status done
    TERMINATED = "terminated"                     # 11. Action passed to chat instructor and Terminate issued
    EXECUTING_MOTION = "executing_motion"         # 12. Physical action executing via WorldModelBridge
    SENSOR_CONFIRM = "sensor_confirm"             # 13. Waiting for sensor confirmation of physical outcome
    PREVIEW_PENDING = "preview_pending"           # 14. Destructive action awaiting user approval
    PREVIEW_APPROVED = "preview_approved"         # 15. User approved destructive action, proceed
    GAVE_UP = "gave_up"                            # 16. Force-abandoned terminal (stalled/unverified work): an HONEST failure (ledger FAILED), NOT a verified success like TERMINATED. Re-openable (→ASSIGNED/RECIPE_REQUESTED) so a hive peer can retry (#139).


#: The states that mean "this action is waiting for the USER", straight from
#: the enum's own definitions above: PENDING is what mark_action_waiting_for_
#: user projects (the ledger's input_required block), FALLBACK_REQUESTED is a
#: fallback asked of the user, PREVIEW_PENDING is a destructive action awaiting
#: the user's approval.  An action in one of these has paused, not failed; a
#: reader that needs "is this a pause for the user?" asks this set rather than
#: spelling its own.
ACTION_STATES_AWAITING_USER = frozenset({
    ActionState.PENDING, ActionState.FALLBACK_REQUESTED,
    ActionState.PREVIEW_PENDING})


# ── No-progress stall guard for the CREATE loop ───────────────────────────
# create_recipe.get_response_group's main loop can spin to its 300-iteration
# cap (~25 min of wasted compute, observed live) when an action sits in a
# "requested" state whose recipe never arrives.  The late stuck-state guard
# there is BOTH suppressed (it checked whether ANY earlier action saved a
# recipe, so a multi-action flow whose LATER action stalls slips through) AND
# unreachable (the condition branches above it `continue` past it).  This pure
# tracker is the reachable, per-action replacement — call it once per loop
# iteration right after the action state is refreshed.  It lives here
# (autogen-free) so it is unit-testable without the full pipeline.
# Live 2026-06-04: a user chat routed through the speculative-expert CREATE
# path stalled on action 2 (recipe_requested; action 1 already done) and
# looped all 300 -> a generic TERMINATE with no conversation history.
STALL_GUARD_MAX_ITERS = 30  # tight cap: action stuck in a "requested" state

# Looser cap for an action wedged in any OTHER non-terminal state (IN_PROGRESS,
# STATUS_VERIFICATION_REQUESTED, ASSIGNED, PENDING).  Live 2026-06-04: a daemon
# coding goal's action 2 sat in IN_PROGRESS emitting unparseable recipe JSON and
# never reached RECIPE_REQUESTED, so the tight guard below (which only watched
# the "requested" states) never saw it and it spun toward the 300-iter hard cap.
# Set WELL above the proven-safe working zone (a legit action advances its state
# within a handful of group-chat rounds; the old guard let IN_PROGRESS run
# unbounded and nothing tripped a working action) so this can ONLY rescue a
# genuinely-wedged action — never a slow-but-progressing one.
STALL_GUARD_INPROGRESS_ITERS = 120

_STALL_STATES = (ActionState.RECIPE_REQUESTED, ActionState.FALLBACK_REQUESTED)
_TERMINAL_STATES = (ActionState.COMPLETED, ActionState.TERMINATED, ActionState.ERROR, ActionState.GAVE_UP)


def is_terminal_state(state) -> bool:
    """Is this action state one the action can never leave?

    The public reader for `_TERMINAL_STATES`, so callers in other modules ask
    this question instead of re-listing the states.  That tuple is already
    spelled out inline in `validate_state_transition` (the GAVE_UP guard) and
    twice more around the give-up paths; every extra copy is a place the set can
    drift, and drift here means a consumer disagreeing with the state machine
    about whether an action is finished.

    Added for the CREATE user-input gate (agent 88761328396, 2026-09-07), which
    kept asking the user about action 5 for 20 minutes after that action reached
    TERMINATED — see `create_recipe._should_block_on_user_input`.
    """
    return state in _TERMINAL_STATES


# #139 observability counter — bumped each time the FAILED→COMPLETED recovery
# reconcile fires via the TERMINATED (forced) terminal (a possible masked
# failure). Module-level so diag can quantify it without log-scraping; the
# reconcile logs a WARNING only ONCE per process (then debug), because #56
# deliberately de-spammed this path (it WARN-spammed ~100/run) — a per-event
# warning here would re-introduce that.
# 'prevented' (task #6, the #139 policy call finally made): masked failures
# the reconcile now REFUSES to flip — TERMINATED over a FAILED ledger with
# no banked artifact stays FAILED (see _banked_artifact_exists).
_MASKED_FAILURE_STATE = {'count': 0, 'prevented': 0}


def _banked_artifact_exists(task):
    """The action's banked recipe on disk — the PROOF-OF-WORK disambiguator
    for the #139 masked-failure policy (task #6).

    TERMINATED does not carry WHY it terminated (success cleanup vs
    force-kill of a stalled/failed action). The banked action recipe
    (prompts/{prompt_id}_{flow_id}_{action_id}.json, the spark-economy
    ground truth: recipe-existence proves the work happened) does:

      True  -> the recipe was banked; a FAILED->COMPLETED reconcile is a
               GENUINE recovery (the #128 un-trap).
      False -> no artifact; the forced terminal masked a real failure and
               COMPLETED would be a lie.
      None  -> unknown (task lacks recipe coordinates, or the path check
               errored) — callers FAIL OPEN to the historical reconcile
               behaviour, never blocking the flywheel on this heuristic.
    """
    try:
        p = getattr(task, 'recipe_prompt_id', None)
        f = getattr(task, 'recipe_flow_id', None)
        a = getattr(task, 'recipe_action_id', None)
        if p is None or f is None or a is None:
            return None
        from hartos.helper import safe_prompt_path
        return os.path.exists(safe_prompt_path(str(p), str(f), str(a)))
    except Exception:
        return None


def _is_possible_masked_failure(recover_failed, action_state):
    """#139 — observability for the #128 FAILED→COMPLETED recovery reconcile.

    That reconcile un-traps a stalled action whose ledger was reaped to FAILED
    when the ActionState reaches a terminal that maps to ledger COMPLETED. That
    is a GENUINE recovery when the terminal is a verified success (COMPLETED /
    RECIPE_RECEIVED), but a POSSIBLE MASKED FAILURE when it is TERMINATED — the
    forced/give-up terminal #128 routes a stalled-or-failed action through. A
    force-terminated failure flipped to COMPLETED inflates the completed count
    and hides a genuine failure.

    Pure + side-effect-free so it is unit-testable. Observability ONLY: callers
    still apply the reconcile (the flywheel must keep recovering). PREVENTING it
    — i.e. NOT counting a force-terminated failure as COMPLETED — is a policy
    call (#139), deliberately not made here. Returns True only for the
    ambiguous TERMINATED case.
    """
    return bool(recover_failed) and action_state == ActionState.TERMINATED


def stall_guard_step(prev_stuck_key, prev_iters, action_id, state,
                     recipe_exists):
    """Pure, side-effect-free no-progress tracker for the CREATE loop.

    Returns ``(stuck_key, iters, should_break)`` where ``stuck_key`` is the
    opaque ``(action_id, state)`` pair the caller threads back in:
      * Progress signal = the CURRENT action's OWN recipe on disk, OR the action
        reaching a TERMINAL state — either resets the counter to 0.
      * Otherwise the action is non-terminal with no recipe: increment the
        consecutive-stuck counter keyed on ``(action_id, state)``, restarting
        whenever that pair changes (the action advanced to a new state, or a
        different action became current).  ``should_break`` trips once the
        counter exceeds the cap for the state class — the tight
        ``STALL_GUARD_MAX_ITERS`` for the "requested" states (the action is done
        and only the recipe is missing; it should arrive in 1-2 rounds) and the
        looser ``STALL_GUARD_INPROGRESS_ITERS`` for every other non-terminal
        state (a legit action may genuinely work in IN_PROGRESS for a while).

    Keying on ``(action_id, state)`` — not action_id alone — is what lets an
    action wedged in IN_PROGRESS be caught: it never reaches a "requested"
    state, so the old action-id-only guard reset every iteration and never
    fired.  Progress is judged on the CURRENT action's OWN recipe (not "any
    earlier action saved one"), so a later action stalling in a multi-action
    flow is still caught.
    """
    if recipe_exists or state in _TERMINAL_STATES:
        return None, 0, False
    cap = STALL_GUARD_MAX_ITERS if state in _STALL_STATES else STALL_GUARD_INPROGRESS_ITERS
    key = (action_id, state)
    iters = (prev_iters + 1) if prev_stuck_key == key else 1
    return key, iters, iters > cap


# How many times one action may RE-ENTER a state it has already been in before
# the CREATE loop gives up.  6 leaves room for the legitimate retry rounds the
# recipe phase already does (request -> parse fail -> re-request) while still
# catching a cycle long before the 300-iteration hard cap.
CYCLE_GUARD_MAX_REVISITS = 6


def cycle_guard_step(prev_key, prev_entries, action_id, state, recipe_exists):
    """Pure no-NET-progress tracker: catches an action CYCLING through states.

    Complement to ``stall_guard_step``, which catches an action STUCK IN ONE
    state and by design treats every state change as progress and every terminal
    state as a reset.  Those are the right semantics for a state machine that
    advances monotonically — and exactly why an action that goes round in a
    circle escapes it: the key changes on each transition so the counter
    restarts, and revisiting COMPLETED/TERMINATED hard-resets it to 0.

    Live 2026-08-04, one 40s window, action 2:
        assigned -> in_progress -> status_verification_requested -> completed
        -> terminated -> recipe_requested -> terminated -> recipe_requested
        -> recipe_received
    Seven states, no net progress, guard never fired, loop ran toward
    max_iterations=300 and starved the chat hot path.

    Counts ENTRIES into a state, not iterations spent in it.  That distinction
    is load-bearing: an action legitimately working in IN_PROGRESS for the full
    ``STALL_GUARD_INPROGRESS_ITERS`` window is ONE entry and must never trip
    this, while an action bouncing back into RECIPE_REQUESTED again and again
    accrues one count per bounce.

    Returns ``(key, entries, should_break)``:
      * ``key``     — opaque ``(action_id, state)`` the caller threads back, used
                      to spot the next real transition.
      * ``entries`` — opaque ``{state: entry_count}`` for the CURRENT action.
      * resets whenever the current action changes (the pipeline genuinely moved
        on) or that action's OWN recipe lands on disk.

    Terminal states are deliberately NOT special-cased here: re-entering
    COMPLETED/TERMINATED is the cycle's signature, not evidence of progress.  A
    genuinely finished action still resets, because ``current_action`` advances
    and ``action_id`` therefore changes.

    Pure — no I/O, no logging.  Guarded by tests/unit/test_stall_guard.py.
    """
    if recipe_exists:
        return None, {}, False
    prev_action, prev_state = prev_key if prev_key else (None, None)
    if prev_action != action_id:
        return (action_id, state), {state: 1}, False
    entries = dict(prev_entries or {})
    if state != prev_state:                      # a real transition INTO `state`
        entries[state] = entries.get(state, 0) + 1
    return ((action_id, state), entries,
            max(entries.values(), default=0) > CYCLE_GUARD_MAX_REVISITS)


# Minimal valid recipe the model is told to emit as a last resort so a wedged
# action TERMINATES cleanly (status:done + empty recipe) instead of grinding.
_RECIPE_FALLBACK_OBJECT = (
    '{"status":"done","action":"","fallback_action":"","persona":"",'
    '"recipe":[]}'
)


def recipe_correction_directive(parse_failures: int) -> str:
    """Corrective text appended to a recipe request after the model's PRIOR
    response failed to parse as the required JSON.  Pure — no I/O.

    Why: local small models tend to wrap the recipe object in prose / markdown
    ``` fences, which breaks json_repair and leaves the action grinding in
    IN_PROGRESS (#89, observed live 2026-06-04).  Re-sending the identical
    prompt just gets the same garbage; this escalates instead —

      * ``parse_failures <= 0`` -> '' (a clean first attempt gets no nag).
      * 1 -> demand ONLY the JSON object (no prose, no fences).
      * 2+ -> additionally offer a minimal valid object to emit verbatim, so the
        action can TERMINATE rather than spin to the stall-guard cap.
    """
    if parse_failures <= 0:
        return ''
    msg = ("\n\nIMPORTANT: your previous response could NOT be parsed as JSON. "
           "Respond with ONLY the single JSON object specified above — no prose, "
           "no explanation, no markdown ``` fences. Begin with '{' and end with '}'.")
    if parse_failures >= 2:
        msg += (" If you cannot produce a valid recipe, emit EXACTLY this and "
                "nothing else: " + _RECIPE_FALLBACK_OBJECT)
    return msg


# Canonical prefix of the recipe-creation prompt that
# create_recipe.request_recipe_for_action / request_recipe_for_action_last
# emit to ask an agent for the {"status":"done", ...recipe} JSON that advances
# RECIPE_REQUESTED -> RECIPE_RECEIVED.  ONE source so (a) the deterministic
# speaker-routing in create_recipe.state_transition can NEVER drift from the
# actual prompt text, and (b) lifecycle_hook_track_recipe_request below matches
# the same string.  Lives here (autogen-free) so it stays unit-testable.
RECIPE_CREATE_PROMPT_PREFIX = (
    'Focus on the current task at hand and create a detailed recipe'
)


def is_recipe_creation_request(content) -> bool:
    """True when ``content`` is the recipe-creation prompt.

    Pure + autogen-free so create_recipe.state_transition can call it to route
    recipe requests deterministically to the StatusVerifier instead of letting
    the LLM speaker-selector pick the Assistant/Helper (which echo the prompt
    or reply "I'm not sure I understand", so the action only advances on a
    lucky StatusVerifier round — live 2026-06-07 19:13-19:18).  Uses ``in`` (not
    just ``startswith``) so an agent that echoes the prompt is still detected.
    """
    return isinstance(content, str) and RECIPE_CREATE_PROMPT_PREFIX in content


# Add to lifecycle_hooks.py
class FlowLifecycleState:
    """Track overall flow lifecycle beyond individual actions"""

    def __init__(self):
        self.flows = {}  # {user_prompt: {flow_id: state}}

    def set_flow_state(self, user_prompt, flow_id, state):
        if user_prompt not in self.flows:
            self.flows[user_prompt] = {}
        self.flows[user_prompt][flow_id] = state


flow_lifecycle = FlowLifecycleState()


# Action retry tracking to prevent infinite loops
class ActionRetryTracker:
    """Track retry counts to force ERROR state after threshold"""

    def __init__(self):
        self.pending_counts = {}  # {(user_prompt, action_id): count}
        self.MAX_PENDING_RETRIES = 3  # Force ERROR after 3 pending attempts

    def increment_pending(self, user_prompt, action_id):
        """Increment pending count and return True if threshold exceeded"""
        key = (user_prompt, action_id)
        count = self.pending_counts.get(key, 0) + 1
        self.pending_counts[key] = count

        if count > self.MAX_PENDING_RETRIES:
            logger.warning(f"[RETRY LIMIT] Action {action_id} has been PENDING {count} times - forcing to ERROR state")
            # Emit retry exhaustion event so other subsystems can react
            try:
                from core.platform.events import emit_event
                emit_event('action.retry_exhausted', {
                    'action_id': action_id,
                    'prompt': user_prompt,
                    'retry_count': count,
                    'max_retries': self.MAX_PENDING_RETRIES,
                })
            except Exception:
                pass
            return True  # Exceeded threshold

        logger.info(f"[RETRY TRACKING] Action {action_id} pending count: {count}/{self.MAX_PENDING_RETRIES}")
        return False  # Still under threshold

    def spent(self, user_prompt, action_id):
        """Whether the action has had its MAX_PENDING_RETRIES: the next
        refusal or 'pending' verdict (increment_pending) ends it.  Read by
        the completion gate's choice rule (choice_member_came_back_empty)."""
        return (self.pending_counts.get((user_prompt, action_id), 0)
                >= self.MAX_PENDING_RETRIES)

    def reset_count(self, user_prompt, action_id):
        """Reset counter when action completes or errors"""
        key = (user_prompt, action_id)
        if key in self.pending_counts:
            del self.pending_counts[key]
            logger.info(f"[RETRY TRACKING] Reset pending count for action {action_id}")


retry_tracker = ActionRetryTracker()


# Enforcement functions
def enforce_action_termination(user_prompt, current_action_id):
    """Ensure current action is TERMINATED before proceeding"""
    state = get_action_state(user_prompt, current_action_id)
    if state not in (ActionState.TERMINATED, ActionState.GAVE_UP):
        raise StateTransitionError(
            f"Action {current_action_id} must be terminal (TERMINATED/GAVE_UP) before proceeding (current: {state})")


def enforce_all_actions_terminated(user_prompt, total_actions):
    """Ensure all actions reached TERMINATED before flow completion"""
    for action_id in range(1, total_actions + 1):
        state = get_action_state(user_prompt, action_id)
        if state not in (ActionState.TERMINATED, ActionState.GAVE_UP):
            return False, f"Action {action_id} not terminal (state: {state})"
    return True, "All actions terminal"

class StateTransitionError(Exception):
    """Raised when an invalid state transition is attempted"""
    pass


# 2. UPDATE your set_action_state function to enforce transitions:
def set_action_state(user_prompt: str, action_id: int, state: ActionState,
                     reason: str = "", result: Any = None):
    """Set state of an action with validation."""
    current_state = get_action_state(user_prompt, action_id)

    # Allow same-state transitions (idempotent)
    if current_state == state:
        return

    # Validate transition
    if not validate_state_transition(user_prompt, action_id, state):
        raise StateTransitionError(
            f"Invalid transition: Action {action_id} cannot go from {current_state.value} to {state.value}")

    # The durable ledger is the lifecycle authority. Project ActionState only
    # after that write commits; otherwise callers could receive True while the
    # task remained unfinished on disk.
    #
    # Keep persistence failure explicit for every state, including terminal
    # ones.  Returning false here would be ignored by direct callers and would
    # recreate a silent completion.  The current call graph has one public
    # wrapper (safe_set_state) and one multi-step wrapper
    # (force_state_through_valid_path); both translate this exception to False.
    # The only remaining direct call is the idempotent assignment hook.
    if not _auto_sync_to_ledger(
            user_prompt, action_id, state, result=result):
        raise StateTransitionError(
            f"Ledger persistence failed for Action {action_id} -> "
            f"{state.value}")

    # Perform transition (lock protects check-then-act on shared dict)
    with _state_lock:
        if user_prompt not in action_states:
            action_states[user_prompt] = {}
        action_states[user_prompt][action_id] = state
    logger.info(f"[TARGET] Action {action_id}: {current_state.value} → {state.value} ({reason})")

    # A step that gave up asks nobody any more: its open ask is abandoned, or
    # the walk's retry of the step would read the person's next words as the
    # answer to a question from before the give-up (hartos-00's review of
    # c26ae7932, item 2).
    if state == ActionState.GAVE_UP:
        _abandon_open_asks(user_prompt, action_id)

    # Advisory consent check — log when data_access consent is missing (never blocks)
    if state == ActionState.IN_PROGRESS:
        try:
            from integrations.social.consent_service import ConsentService
            from integrations.social.models import db_session
            with db_session(commit=False) as db:
                # user_prompt is the SESSION KEY f"{user_id}_{prompt_id}";
                # check_consent's parameter is a USER ID and it matches against
                # user_consents.user_id, which holds bare uuids written by the
                # consent UI. Passing the session key made this branch
                # unsatisfiable -- it logged 415 false "no consent" lines over
                # Sep 18-19 while a granted data_access row sat in the table --
                # so resolve the owner with the helper already in this file
                # (:102) instead of inventing a second parse.
                _consent_user, _ = _extract_ownership_from_prompt(user_prompt)
                if not ConsentService.check_consent(db, _consent_user,
                                                    'data_access'):
                    logger.info(
                        f"[CONSENT] No data_access consent for "
                        f"user={_consent_user} (session={user_prompt}), "
                        f"action={action_id} (advisory only)")
        except Exception:
            pass  # Consent check is advisory, never blocks execution

    # Telemetry recording for recipe experience
    try:
        from hartos.recipe_experience import RecipeExperienceRecorder as RER
        if state == ActionState.IN_PROGRESS:
            RER.start_action_timer(user_prompt, action_id)
        elif state in (ActionState.COMPLETED, ActionState.ERROR, ActionState.TERMINATED, ActionState.GAVE_UP):
            RER.stop_action_timer(user_prompt, action_id, state.value)
        if state == ActionState.FALLBACK_RECEIVED:
            RER.record_fallback_used(user_prompt, action_id, reason, True)
    except Exception:
        pass


# 3. ADD these wrapper functions for safe state updates:
def safe_set_state(user_prompt: str, action_id: int, new_state: ActionState,
                   reason: str = "", result: Any = None):
    """Safely set state with error handling"""
    try:
        set_action_state(user_prompt, action_id, new_state, reason,
                         result=result)
        return True
    except StateTransitionError as e:
        logger.error(f"[ERROR] {e}")
        return False


def force_state_through_valid_path(user_prompt: str, action_id: int, target_state: ActionState, reason: str = "",
                                   through_completed: bool = True):
    """Force state to target through valid transitions.

    ``through_completed=False`` refuses (returns False, writes nothing) a path
    that would WRITE COMPLETED on the way.  COMPLETED means "verified with a
    receipt", and its one legitimate writer is commit_verified_action_completion;
    a caller that only wants an action closed, not certified, passes False.
    """
    current_state = get_action_state(user_prompt, action_id)

    # Map of how to reach each target state from any current state
    state_paths = {
        # From ASSIGNED
        (ActionState.ASSIGNED, ActionState.IN_PROGRESS): [ActionState.IN_PROGRESS],
        (ActionState.ASSIGNED, ActionState.STATUS_VERIFICATION_REQUESTED): [ActionState.IN_PROGRESS,
                                                                            ActionState.STATUS_VERIFICATION_REQUESTED],
        (ActionState.ASSIGNED, ActionState.COMPLETED): [ActionState.IN_PROGRESS,
                                                        ActionState.STATUS_VERIFICATION_REQUESTED,
                                                        ActionState.COMPLETED],

        # From IN_PROGRESS
        (ActionState.IN_PROGRESS, ActionState.STATUS_VERIFICATION_REQUESTED): [
            ActionState.STATUS_VERIFICATION_REQUESTED],
        (ActionState.IN_PROGRESS, ActionState.COMPLETED): [ActionState.STATUS_VERIFICATION_REQUESTED,
                                                           ActionState.COMPLETED],

        # From STATUS_VERIFICATION_REQUESTED
        (ActionState.STATUS_VERIFICATION_REQUESTED, ActionState.COMPLETED): [ActionState.COMPLETED],
        (ActionState.STATUS_VERIFICATION_REQUESTED, ActionState.PENDING): [ActionState.PENDING],
        (ActionState.STATUS_VERIFICATION_REQUESTED, ActionState.ERROR): [ActionState.ERROR],

        # From COMPLETED
        (ActionState.COMPLETED, ActionState.TERMINATED): [ActionState.TERMINATED],  # REUSE: skip recipe phase
        (ActionState.COMPLETED, ActionState.FALLBACK_REQUESTED): [ActionState.FALLBACK_REQUESTED],
        (ActionState.COMPLETED, ActionState.FALLBACK_RECEIVED): [ActionState.FALLBACK_REQUESTED,
                                                                 ActionState.FALLBACK_RECEIVED],
        (ActionState.COMPLETED, ActionState.RECIPE_REQUESTED): [ActionState.FALLBACK_REQUESTED,
                                                                ActionState.FALLBACK_RECEIVED,
                                                                ActionState.RECIPE_REQUESTED],

        # From PENDING (two paths based on your flows)
        (ActionState.PENDING, ActionState.COMPLETED): [ActionState.COMPLETED],  # Flow #4
        (ActionState.PENDING, ActionState.ERROR): [ActionState.ERROR],  # Flow #3

        # From ERROR (retry path)
        (ActionState.ERROR, ActionState.IN_PROGRESS): [ActionState.IN_PROGRESS],
        (ActionState.ERROR, ActionState.COMPLETED): [ActionState.IN_PROGRESS, ActionState.STATUS_VERIFICATION_REQUESTED,
                                                     ActionState.COMPLETED],

        # From FALLBACK states
        (ActionState.FALLBACK_REQUESTED, ActionState.FALLBACK_RECEIVED): [ActionState.FALLBACK_RECEIVED],
        (ActionState.FALLBACK_RECEIVED, ActionState.RECIPE_REQUESTED): [ActionState.RECIPE_REQUESTED],

        # From RECIPE states
        (ActionState.RECIPE_REQUESTED, ActionState.RECIPE_RECEIVED): [ActionState.RECIPE_RECEIVED],
        (ActionState.RECIPE_RECEIVED, ActionState.TERMINATED): [ActionState.TERMINATED],

        # Force-to-terminal recovery (2026-06-13).  TERMINATED is the absorbing
        # terminal state, so the flow-complete force-terminate (create_recipe.py
        # ~4587) must drive ANY non-terminal action to TERMINATED.  Without these
        # an action still ASSIGNED / IN_PROGRESS / awaiting-verification / PENDING
        # at the flow boundary could not terminate ('Invalid transition: X ->
        # terminated', 187x/boot on the live build); can_increment then blocked,
        # the pipeline re-ran the same action forever and no goal ever reached
        # recipe-save -> the flywheel never spun + the CPU churned.  Each routes
        # through COMPLETED (TERMINATED's only legal predecessor) so state history
        # stays consistent.  A force-completed action's recipe QUALITY is guarded
        # downstream by trace-banking (#143: real tool calls -> real recipe) +
        # placebo rejection (#140), NOT here -- this is liveness, not quality.
        (ActionState.ASSIGNED, ActionState.TERMINATED): [
            ActionState.IN_PROGRESS, ActionState.STATUS_VERIFICATION_REQUESTED,
            ActionState.COMPLETED, ActionState.TERMINATED],
        (ActionState.IN_PROGRESS, ActionState.TERMINATED): [
            ActionState.STATUS_VERIFICATION_REQUESTED,
            ActionState.COMPLETED, ActionState.TERMINATED],
        (ActionState.STATUS_VERIFICATION_REQUESTED, ActionState.TERMINATED): [
            ActionState.COMPLETED, ActionState.TERMINATED],
        (ActionState.PENDING, ActionState.TERMINATED): [
            ActionState.COMPLETED, ActionState.TERMINATED],
    }

    if current_state == target_state:
        return True

    # FIX-5.1 (2026-04-21): TERMINATED is the absorbing "post-completion"
    # state — RECIPE_RECEIVED → TERMINATED is the canonical last edge
    # (see line 472 above).  If a caller asks for any state that comes
    # BEFORE terminated (COMPLETED, FALLBACK_*, RECIPE_*), it's a
    # no-op "already past this" request from the auto-complete code path
    # in hart_intelligence_entry, not a real transition.  Return True
    # silently instead of logging an ERROR-level red herring that
    # masquerades as a genuine state-machine failure in the logs.
    #
    # Witnessed 2026-04-21T14:06:21 during live UI sweep v6:
    #   got status as:completed
    #   CHECKING FOR FALLBACK current_action=5 action_id=5
    #   Action 5 completed with auto-generated fallback: ...
    #   [ERROR] No valid path from terminated to completed   <-- spam
    _POST_TERMINATED_SYNONYMS = {
        ActionState.COMPLETED,
        ActionState.FALLBACK_REQUESTED,
        ActionState.FALLBACK_RECEIVED,
        ActionState.RECIPE_REQUESTED,
        ActionState.RECIPE_RECEIVED,
    }
    if current_state == ActionState.TERMINATED and target_state in _POST_TERMINATED_SYNONYMS:
        logger.info(
            f"[NOOP] Action {action_id} already terminated; "
            f"{target_state.value} is already satisfied (reason={reason!r})"
        )
        return True

    # Resolve the step sequence.  An enumerated MULTI-STEP shortcut in
    # state_paths wins (it threads through intermediate states that carry
    # side-effects, e.g. ASSIGNED→COMPLETED via IN_PROGRESS).  Otherwise fall
    # back to the DIRECT edge whenever validate_state_transition allows it —
    # this keeps valid_transitions the single source of truth for "is this edge
    # legal" and state_paths a pure shortcut table, instead of two maps that
    # silently drift.  Without the fallback, a recovery edge added to
    # valid_transitions but not mirrored here was unreachable: #128's
    # RECIPE_REQUESTED→TERMINATED couldn't be forced, so the flow-complete force
    # (create_recipe.py:4464) left a stuck recipe_requested action in
    # IN_PROGRESS and the goal never completed.
    path_key = (current_state, target_state)
    if path_key in state_paths:
        path = state_paths[path_key]
    elif validate_state_transition(user_prompt, action_id, target_state):
        path = [target_state]
    else:
        logger.error(f"[ERROR] No valid path from {current_state.value} to {target_state.value}")
        return False

    if not through_completed and ActionState.COMPLETED in path:
        logger.info(
            f"[UNVERIFIED] Action {action_id} is {current_state.value}: reaching "
            f"{target_state.value} would record it COMPLETED without a verified "
            f"receipt; leaving it open (reason={reason!r})")
        return False

    logger.info(f"🔧 Auto-path for Action {action_id}: {current_state.value} → {target_state.value}")
    # Execute each step in the path
    for step_state in path:
        try:
            set_action_state(user_prompt, action_id, step_state, f"auto-path: {reason}")
        except StateTransitionError as e:
            logger.error(f"[ERROR] Auto-path failed at {step_state.value}: {e}")
            return False
    return True


# State tracking
action_states = {}  # {user_prompt: {action_id: current_state}}


def get_action_state(user_prompt: str, action_id: int) -> ActionState:
    """Get current state of an action."""
    with _state_lock:
        return action_states.get(user_prompt, {}).get(action_id, ActionState.ASSIGNED)


def clear_action_states(user_prompt: str, user_tasks=None) -> int:
    """Drop one session's run state so a NEW run starts from the beginning.

    `action_states` is keyed only by user_prompt ("{user_id}_{prompt_id}") — it
    carries no phase dimension and no run id, so CREATE and REUSE for the same
    agent address the SAME cells.  CREATE force-terminates every action at its
    flow boundary (create_recipe.py "[FLOW-COMPLETE] Forcing action N ..."), so
    a REUSE that follows IN THE SAME PROCESS reads TERMINATED for everything and
    `[AUTO-ADVANCE]`s through the whole flow without executing a single tool.

    Measured live 2026-09-05 on agent 90210554431 (4 actions) — same agent, same
    recipe, same request, only a process restart between the two runs:

        same process as CREATE -> 4x AUTO-ADVANCE, action 1 -> 5 in 14 ms,
                                  0 tool calls
        fresh process          -> 0x AUTO-ADVANCE, action stays 1,
                                  google_search executed for real

    Restarting is not a fix: the daemon flywheel runs CREATE and REUSE in one
    long-lived process, which is precisely the failing case.  Clearing at the
    start of a REUSE run is.

    Scoped to the one session and idempotent (an unknown key is a no-op), so it
    can never disturb another agent's in-flight run.  Lives here because
    `set_action_state` is this dict's only writer and `get_action_state` its
    only reader — a caller reaching into the dict itself would be a third
    accessor and a parallel path.

    RUN STATE IS TWO STORES, AND BOTH RESET HERE.  `action_states` (this module)
    says what PHASE each action is in; the session's `Action.current_action` (an
    entry in the caller's `user_tasks` cache) says WHICH action is current.
    Clearing only one is vacuous — [[feedback_mirrored_state_reset]], and
    measured twice:

      • states without pointer — agent 33323830039, 2026-09-07: a 1-action
        recipe driven twice in one process kept `current_action = 2`, so the
        second drive terminated a phantom "Action 2" in 35 ms, ran no tool, and
        answered with a self-introduction.
      • pointer without states — the 90210554431 case above: every action still
        reads TERMINATED and the loop `[AUTO-ADVANCE]`s through the recipe.

    Pass `user_tasks` (the mapping, or the session's own `Action`) and this
    resets both.  Callers that only hold the states — `reuse_recipe.py:1081`,
    which rebuilds the `Action` itself on the next line — keep the one-argument
    form unchanged.

    THE TWO STORES RESET ON DIFFERENT TERMS, because they carry different risk.
    Dropping `action_states` mid-run is safe: the actions re-read as ASSIGNED and
    the run continues where its pointer says.  Resetting the POINTER mid-run
    would truncate the run, so it happens only on the two states that cannot be
    a live continuation:

      * `current_action > len(actions)` — past the end.
      * `current_action == len(actions)` AND that action is TERMINAL — parked on
        a finished final action.  The integer alone is ambiguous here (a run
        still working on its last action looks identical), so the action's own
        state is what separates them; agent 88764372848 is the measured case.

    Anything else is a live continuation and is left alone.  That is what makes
    this function safe to call at ANY run entry point without knowing whether a
    run is already in flight.

    DELIBERATELY NOT HANDLED: a run abandoned MID-recipe — action 3 of 10, not
    terminal — followed by a genuinely NEW request, still resumes at 3.  That one
    is genuinely ambiguous without a run-id from the caller, and this does not
    invent one.

    Returns the number of action entries dropped (0 when there was no session).
    """
    if user_tasks is not None:
        _reset_finished_pointer(user_prompt, user_tasks)

    with _state_lock:
        dropped = len(action_states.pop(user_prompt, {}) or {})
    if dropped:
        logger.info(
            "[STATE-RESET] cleared %d action state(s) for %s — this run starts "
            "from ASSIGNED instead of inheriting the previous phase's terminals",
            dropped, user_prompt)
    return dropped


def _reset_finished_pointer(user_prompt: str, user_tasks) -> bool:
    """Rewind `current_action` to 1 iff the previous run ran off the end.

    Split out of `clear_action_states` for SRP: that function owns the states,
    this owns the pointer, and the caller-facing contract stays one call.  The
    predicate and its safety argument are documented there.

    Accepts the same shapes the sibling `lifecycle_hook_*` functions accept — a
    mapping of sessions, or the session's `Action` itself — so there is one
    accessor idiom in this module rather than a second one here.
    """
    try:
        if hasattr(user_tasks, 'get'):
            task = user_tasks.get(user_prompt)
        elif hasattr(user_tasks, 'current_action'):
            task = user_tasks
        else:
            return False
        if task is None:
            return False

        n = len(getattr(task, 'actions', None) or [])
        current = getattr(task, 'current_action', 1)
        # `not n` guards a recipe with zero actions: 1 > 0 would otherwise read
        # as "past the end" and rewind on every single turn.
        if not n or not isinstance(current, int) or current < 1:
            return False

        if current > n:
            why = f"pointer {current} is past the end of {n} action(s)"
        elif current == n and is_terminal_state(get_action_state(user_prompt, current)):
            # A run PARKED on its final action and a run still WORKING on its
            # final action are the same integer; only the action's own state
            # separates them.  Measured live 2026-09-07 on agent 88764372848
            # ("Nunba Guardian", 5 actions): CREATE ended with current_action=5
            # and action 5 TERMINATED, so the next REUSE drive resumed AT 5 —
            # `Retrieved current_action_id: 5` x7, then STUCK LOOP DETECTED and
            # ASSISTANT-STREAK-ESCALATE — and actions 1-4 (read the log, filter
            # ERROR, pick the newest) never ran.  The agent could not reach its
            # goal because the work was skipped, not because it failed.
            why = (f"final action {current}/{n} is "
                   f"{get_action_state(user_prompt, current).value} — the "
                   f"previous run ended on it")
        else:
            return False

        task.current_action = 1
        # A new run starts here: the flow judge reads only what is recorded
        # from now on (reuse_recipe._reuse_flow_evidence).
        task.run_started_at = datetime.now(timezone.utc)
    except Exception:
        # Never raise into the reuse hot path — a failed reset must degrade to
        # the previous behaviour, not kill the turn.
        return False

    logger.info("[RUN-BOUNDARY] %s: previous run finished (%s) — reset to "
                "action 1", user_prompt, why)
    return True


def validate_state_transition(user_prompt: str, action_id: int, new_state: ActionState) -> bool:
    """Validate state transitions follow the exact sequence"""
    current_state = get_action_state(user_prompt, action_id)

    # #139: GAVE_UP is the universal HONEST give-up terminal — reachable from any
    # NON-verified, not-already-terminal state (the flow-complete force-abandon of a
    # stalled action). A verified action (COMPLETED/RECIPE_RECEIVED) goes to
    # TERMINATED instead, never GAVE_UP. Purely additive: nothing else targets it.
    if new_state == ActionState.GAVE_UP and current_state not in (
            ActionState.COMPLETED, ActionState.RECIPE_RECEIVED,
            ActionState.TERMINATED, ActionState.GAVE_UP):
        return True

    valid_transitions = {
        ActionState.ASSIGNED: [ActionState.IN_PROGRESS, ActionState.ASSIGNED, ActionState.PREVIEW_PENDING],
        ActionState.IN_PROGRESS: [ActionState.STATUS_VERIFICATION_REQUESTED, ActionState.IN_PROGRESS, ActionState.ERROR, ActionState.PENDING],
        ActionState.STATUS_VERIFICATION_REQUESTED: [ActionState.COMPLETED, ActionState.PENDING, ActionState.ERROR, ActionState.STATUS_VERIFICATION_REQUESTED],
        ActionState.COMPLETED: [ActionState.FALLBACK_REQUESTED, ActionState.RECIPE_REQUESTED, ActionState.TERMINATED, ActionState.COMPLETED],  # Allow direct recipe request (autonomous) or termination
        # PENDING -> IN_PROGRESS is the resume edge.  PENDING is a wait (the
        # user's input via mark_action_waiting_for_user, or a 'pending'
        # verdict); once it is answered the action runs again.  Without this
        # edge the ledger resumed (resume_from_user_input: BLOCKED ->
        # IN_PROGRESS) while create_recipe's [EXECUTE-PENDING] request for
        # IN_PROGRESS was refused and the action ran reading PENDING --
        # measured 21:23:20 "cannot go from pending to in_progress" right
        # after "Latest User message: Yes, proceed".
        ActionState.PENDING: [ActionState.COMPLETED, ActionState.ERROR, ActionState.PENDING, ActionState.IN_PROGRESS],
        # FIX: Allow ERROR to reach TERMINATED via FALLBACK_REQUESTED/RECIPE_REQUESTED or directly
        ActionState.ERROR: [ActionState.IN_PROGRESS, ActionState.PENDING, ActionState.ERROR, ActionState.FALLBACK_REQUESTED, ActionState.RECIPE_REQUESTED, ActionState.TERMINATED],
        ActionState.FALLBACK_REQUESTED: [ActionState.FALLBACK_RECEIVED, ActionState.FALLBACK_REQUESTED],
        ActionState.FALLBACK_RECEIVED: [ActionState.RECIPE_REQUESTED, ActionState.FALLBACK_RECEIVED],
        # RECIPE_REQUESTED recovery edges (#128).  The happy path is
        # →RECIPE_RECEIVED, but when the (often 4B) model fails to emit a recipe
        # the pipeline MUST be able to escape recipe_requested, two ways:
        #   • →FALLBACK_REQUESTED — the autonomous-fallback pattern: the verifier
        #     hook returns force_fallback (create_recipe.py:4066).
        #   • →TERMINATED — the TERMINATE handler (lifecycle_hook_track_termination,
        #     ~line 1018) gates on validate_state_transition(..., TERMINATED).
        #   • →ERROR — a raising recipe step routes through ERROR's recovery set.
        # Without these, the action sat in recipe_requested until the stall-guard
        # broke the flow — the live ~9% goal-completion rate (9 987 'Invalid
        # transition: recipe_requested → …' per window).  Mirrors the recovery
        # edges COMPLETED and ERROR already carry; stays targeted (no →IN_PROGRESS).
        ActionState.RECIPE_REQUESTED: [ActionState.RECIPE_RECEIVED, ActionState.RECIPE_REQUESTED, ActionState.FALLBACK_REQUESTED, ActionState.TERMINATED, ActionState.ERROR],
        ActionState.RECIPE_RECEIVED: [ActionState.TERMINATED, ActionState.RECIPE_RECEIVED],
        # Final state, but: (a) an action can be re-opened (→ASSIGNED), and
        # (b) recipe-capture can run AFTER termination (→RECIPE_REQUESTED).  The
        # latter edge fixes the STUCK LOOP (#56): recipe-gen pushed a TERMINATED
        # action toward RECIPE_REQUESTED, find_path failed, and autogen re-ran
        # the same action.  RECIPE_REQUESTED→RECIPE_RECEIVED→TERMINATED already
        # exists, so this just lets the capture flow complete instead of looping.
        ActionState.TERMINATED: [ActionState.ASSIGNED, ActionState.RECIPE_REQUESTED],
        # #139: GAVE_UP re-opens for a retry (mirrors TERMINATED) so the daemon can
        # re-attempt a gave-up action via a hive peer; never →IN_PROGRESS directly.
        ActionState.GAVE_UP: [ActionState.ASSIGNED, ActionState.RECIPE_REQUESTED, ActionState.GAVE_UP],
        # Preview states (opt-in for destructive actions)
        ActionState.PREVIEW_PENDING: [ActionState.PREVIEW_APPROVED, ActionState.ERROR, ActionState.TERMINATED],
        ActionState.PREVIEW_APPROVED: [ActionState.IN_PROGRESS],
    }

    allowed = valid_transitions.get(current_state, [])
    if new_state not in allowed:
        # DEBUG, not ERROR — this function is a PREDICATE.  Every caller uses
        # its return value as a question:
        #     :730  if not validate_state_transition(...):  raise
        #     :901  elif validate_state_transition(...):
        #     :1024/:1059/:1091/:1109/:1119/:1148/:1174/:1197/:1223
        #           if validate_state_transition(...):
        # and the unit tests assert True/False.  Nothing reads this log to
        # make a decision, so a "no" answer is normal control flow, not a
        # failure.
        #
        # It also DOUBLE-LOGGED every genuine failure: set_action_state()
        # calls this at :730, logs here, then raises StateTransitionError
        # (:732), which safe_set_state() catches and logs AGAIN at :777.  One
        # bad set produced two ERROR lines — observed 2026-08-05 as 275 of
        # each for ~275 real events (terminated → pending), i.e. 550 lines
        # that read as 550 failures.
        #
        # After this change: a guarded caller asking permission logs nothing;
        # a genuinely-refused set still logs exactly one ERROR, from :777.
        # Same family as #534 (probe_failed false-positive demoted to INFO).
        # The text is unchanged so the pattern stays greppable at DEBUG.
        logger.debug(f"Invalid transition: {current_state.value} → {new_state.value}")
        return False

    logger.info(f"[OK] Valid transition: {current_state.value} → {new_state.value}")
    return True


def lifecycle_hook_track_action_assignment(user_prompt: str, user_tasks, group_chat=None) -> bool:
    """1. Track when action is assigned from array.

    Args:
        user_prompt: The user prompt key (e.g. "123_456").
        user_tasks: Either a dict of user tasks, an Action object with
            .current_action, or a plain int action_id for simple state setting.
        group_chat: Optional GroupChat object. When provided, checks messages
            to determine if ChatInstructor assigned the action.
    """
    # Support simple (user_prompt, action_id) calls for direct state setting
    if isinstance(user_tasks, int):
        set_action_state(user_prompt, user_tasks, ActionState.ASSIGNED)
        return True

    if hasattr(user_tasks, 'get'):
        current_tasks = user_tasks.get(user_prompt)
        if not current_tasks:
            return False
        current_action_id = current_tasks.current_action
    elif hasattr(user_tasks, 'current_action'):
        current_action_id = user_tasks.current_action
    else:
        return False

    current_state = get_action_state(user_prompt, current_action_id)

    if current_state not in [ActionState.ASSIGNED, ActionState.ERROR]:
        logger.info(f"[LOCKED] Action {current_action_id} in {current_state.value} - skipping assignment hook")
        return False

    # When ChatInstructor assigns action, move from ASSIGNED to IN_PROGRESS
    if (group_chat and group_chat.messages and
        group_chat.messages[-1]['name'] == 'ChatInstructor' and f'Action {current_action_id}' in group_chat.messages[-1]['content']):

        if validate_state_transition(user_prompt, current_action_id, ActionState.IN_PROGRESS):
            safe_set_state(user_prompt, current_action_id, ActionState.IN_PROGRESS,"hook tracking lifecycle_hook_track_action_assignment")
            return True

    return False


def lifecycle_hook_track_status_verification_request(user_prompt: str, user_tasks, group_chat=None) -> bool:
    """3. Track when status verification is requested.

    Args:
        user_prompt: The user prompt key.
        user_tasks: Dict, Action object, or plain int action_id.
        group_chat: Optional GroupChat object.
    """
    # Support simple (user_prompt, action_id) calls
    if isinstance(user_tasks, int):
        force_state_through_valid_path(user_prompt, user_tasks, ActionState.STATUS_VERIFICATION_REQUESTED,
                                       "direct status verification request")
        return True

    if hasattr(user_tasks, 'get'):
        current_tasks = user_tasks.get(user_prompt)
        if not current_tasks:
            return False
        current_action_id = current_tasks.current_action
    elif hasattr(user_tasks, 'current_action'):
        current_action_id = user_tasks.current_action
    else:
        return False

    # When @StatusVerifier is mentioned, move to STATUS_VERIFICATION_REQUESTED
    if (group_chat and group_chat.messages and
        '@StatusVerifier' in group_chat.messages[-1]['content']):

        if validate_state_transition(user_prompt, current_action_id, ActionState.STATUS_VERIFICATION_REQUESTED):
            safe_set_state(user_prompt, current_action_id, ActionState.STATUS_VERIFICATION_REQUESTED,"hook tracking lifecycle_hook_track_status_verification_request")
            return True

    return False


def resolve_receipt(user_prompt: str, evidence) -> Optional[tuple]:
    """The ONE rule for reading a completion receipt:
    ``(messages, index, message, agent)`` or None.

    A receipt lives in one of the lists the REUSE fabrication gate already
    treats as evidence (reuse_recipe._reuse_evidence_msg_lists):

      * the group log (``{'message_index': i, ...}``; ``agent`` is None), or
      * one participant's pairwise buffer
        (``{'source': 'buffer', 'agent': <participant name>,
        'peer': <counterpart name>, 'message_index': i, ...}``).

    Measured 2026-09-24 on nightly 8a11925: the gate credited tool runs that
    lived only in a buffer while every reader of the receipt indexed the group
    log, so 362 actions ended GAVE_UP and 0 committed.  The completion gate,
    the durable evidence record and the learning promotion all read the
    receipt through this function, so they cannot disagree about it again.
    """
    if not isinstance(evidence, dict):
        return None
    index = evidence.get('message_index')
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        return None
    group_chat = get_registered_groupchat(user_prompt)
    if group_chat is None:
        return None
    agent = None
    if evidence.get('source') == 'buffer':
        agent_name, peer_name = evidence.get('agent'), evidence.get('peer')
        # Only a participant of THIS group chat can hold the receipt.
        agent = next((a for a in (getattr(group_chat, 'agents', None) or [])
                      if getattr(a, 'name', None) == agent_name), None)
        conv = getattr(agent, '_oai_messages', None) if agent else None
        if not isinstance(conv, dict):
            return None
        messages = next((msgs for peer, msgs in conv.items()
                         if getattr(peer, 'name', peer) == peer_name), None)
    else:
        messages = getattr(group_chat, 'messages', None)
    if not isinstance(messages, list) or index >= len(messages):
        return None
    message = messages[index]
    if not isinstance(message, dict):
        return None
    return messages, index, message, agent


def evidence_sources(group_chat, agents):
    """The message lists a receipt can live in, each with its address.

    Yields ``(source, messages)``: ``source`` is None for the group log, or
    ``{'source': 'buffer', 'agent': <name>, 'peer': <name>}`` for one
    participant's pairwise buffer -- the address resolve_receipt reads a
    receipt back from.  The group log comes first.  The ONE definition: the
    REUSE fabrication gate and its receipt finder read it through
    reuse_recipe._reuse_evidence_sources, which delegates here, and
    derive_completion_evidence below reads it for CREATE.
    """
    yield None, getattr(group_chat, 'messages', None) or []
    for ag in (agents or []):
        conv = getattr(ag, '_oai_messages', None)
        if isinstance(conv, dict):
            for peer, msgs in conv.items():
                yield ({'source': 'buffer',
                        'agent': getattr(ag, 'name', None),
                        'peer': getattr(peer, 'name', peer)}, msgs)


def tool_call_names(msg_lists) -> Dict[str, str]:
    """call_id -> function name, read off the PROPOSING assistant message.

    A tool result's own ``name`` is the EXECUTING AGENT, never the function,
    so joining on the proposal's tool_call id is the only way to say which
    tool a result belongs to (measured 2026-09-06: the REUSE gate logged
    ``executed=['Assistant']`` reading the result's name).  The one rule, used
    by the completion gate below and by every REUSE evidence reader
    (reuse_recipe._reuse_call_id_to_tool_name delegates here).
    """
    out = {}
    for _ml in (msg_lists or []):
        for m in (_ml or []):
            if not isinstance(m, dict):
                continue
            for tc in (m.get('tool_calls') or []):
                _cid = (tc or {}).get('id')
                _fn = ((tc or {}).get('function') or {}).get('name')
                if _cid and _fn:
                    out[_cid] = _fn
    return out


#: The send the person reads; its expects_reply argument says whether it asked
#: them something (core/agent_tools.py send_message_to_user).
SEND_TOOL = 'send_message_to_user'


def _send_call_args(messages, call_id, tool=SEND_TOOL) -> Optional[dict]:
    """The arguments of the send_message_to_user call ``call_id``, read off
    the PROPOSING message's tool_calls (joined by call id as tool_call_names
    joins the function), or None when the call is not a send or cannot be
    read.  ``tool``: another tool's call read the same way (an ask_person
    card's, held_step_question)."""
    import json
    for m in (messages or []):
        if not isinstance(m, dict):
            continue
        for tc in (m.get('tool_calls') or []):
            if (tc or {}).get('id') != call_id:
                continue
            fn = (tc or {}).get('function') or {}
            if fn.get('name') != tool:
                return None
            args = fn.get('arguments')
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    return None
            return args if isinstance(args, dict) else None
    return None


def send_expects_reply(messages, call_id) -> Optional[bool]:
    """What a send_message_to_user call declared: True (it asks the person
    something), False (it only tells them), None when it declared nothing (a
    call made before the argument existed).  The act decides, never the
    words.  A JSON string 'true'/'false' is read as its value."""
    value = (_send_call_args(messages, call_id) or {}).get('expects_reply')
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ('true', 'false'):
        return value.strip().lower() == 'true'
    return None


def sent_text(messages, call_id) -> Optional[str]:
    """The ``text`` a send_message_to_user call carried to the person, or
    None."""
    text = (_send_call_args(messages, call_id) or {}).get('text')
    return text if isinstance(text, str) else None


#: The send tool's own success reply, from both send_message_to_user1
#: copies (create_recipe.py, reuse_recipe.py): "Message sent successfully to
#: user with request_id: ...".  Every other reply reached nobody: "Failed to
#: send message to user ...", "Message directed to @x agent, not sending to
#: user", "... its delivery was not confirmed".
SEND_DELIVERED_PREFIX = 'Message sent successfully to user'
#: REUSE's copy's reply to a second send of the same text in the same
#: request once the first is confirmed delivered: it publishes nothing,
#: because the person already got those words.  Live 2026-11-30 04:25 IST
#: (agent 351, Speech Flow 6): action 4's send was this repeat, the step
#: found no receipt and GAVE_UP, and the turn's reply became the model's
#: report about the turn.
SEND_REPEAT_DELIVERED_PREFIX = 'Message already sent successfully to user'
#: The send tool's reply when it cannot say the person got the words: the
#: send was handed on with no confirmation, or (REUSE's copy) a repeat came
#: while the first send of the same words was still under way or its outcome
#: stayed unknown (rv_c96a's review of c96aec1b0, finding 1).  Not a delivery.
SEND_UNCONFIRMED_REPLY = 'Message handed to the sender; its delivery was not confirmed'


def send_delivered(body) -> bool:
    """The send's result says the person got it: the tool's own success
    reply, or its reply to a repeat of words confirmed delivered earlier in
    the request, and nothing else.  hartos-00's review of 476bbd5d8
    (critical): failure was judged by tool_reply_failed, which misses the
    tool's own non-delivery replies, so a send that reached nobody completed
    the step and "Failed to send message ..." was promoted as a verified
    success."""
    return str(body or '').strip().startswith(
        (SEND_DELIVERED_PREFIX, SEND_REPEAT_DELIVERED_PREFIX))


def delivered_text(messages, call_id, body) -> Optional[str]:
    """The text a send delivered as the step's output, or None: its result
    is the tool's own success reply (send_delivered) and its text is written
    work by the rule a written answer is held to (written_text_is_answer),
    so an empty send or a send of ``{"status": "completed"}`` is no output
    (hartos-00's review of 476bbd5d8, Medium).  Whether it asked is
    send_is_ask's question, asked separately."""
    if not send_delivered(body):
        return None
    text = sent_text(messages, call_id)
    return text if written_text_is_answer(text) else None


def window_asked(messages, action_id, answers=()) -> bool:
    """``action_id``'s dispatch window in ``messages`` holds a question that
    reached the person (a delivered send that asks, send_is_ask): the action
    waits for their answer, so no line written after it is the action's
    output.  hartos-00's review of 7043d635e: on a daemon tick a step that
    names no tool asked, then completed on the model's next line ("Noted.").
    Newest first; the first result outside the window ends the search.

    The person's answer closes every question before it, so a line written
    after the answer is the action's output again (review of 31ec05d14,
    finding 3: a step that asked, was answered and then wrote its lesson
    lost the lesson).  The answer is a message from their seat
    (_PERSON_SEATS), not a dispatch, that carries one of ``answers``, the
    answers recorded for this action (recorded_answers).  The seat alone is
    not the person: CREATE posts every turn's text from it, daemon ticks
    included, and a tick's "Build the agent now" closed the question so the
    model's "Noted." became the step's output (review of ec41bdbf6, P5).
    With no recorded answer nothing closes: a step whose question was never
    held keeps it open until the create loop records the person's reply
    (reply_closes_open_question), and with no reply ends GAVE_UP rather than
    completing on a non-answer.  An answer known with the request that
    carried it (recorded_answer_requests) never closes a question that same
    request put out: a retried request posts its words again after the
    question its first round asked (review of 328ad07d0, must-fix 1).  A
    message counts toward the newest recorded answer with its words only: a
    person who said "yes" twice, then a retry of the second request, is not
    also the first request's answer (review of 9cd51ded9, must-fix 1).  A
    REUSE turn's words ride inside its dispatch
    (reuse_recipe._reuse_seed_message), which closes nothing either way."""
    return window_question(messages, action_id, answers) is not None


def window_question(messages, action_id, answers=()):
    """The open question window_asked finds, as (message index, the text
    sent), or None.  The one scan: window_asked reads it, and a background
    step that asked hands this text to its goal's person (Part B,
    hand_goal_to_its_person).

    A card the person answered closes every question before it, as a typed
    answer does: an ask_person result in the window whose own JSON says
    status 'answered' with something in the answer, or whose ask is one the
    step recorded as answered (record_card_answers: a card answered after
    its call stopped waiting).  A dismissed, expired or still-open card
    closes nothing (hartos-17's review of #290's card leg)."""
    names = tool_call_names([messages or []])
    answers = [_answer_and_request(answer) for answer in (answers or ())]
    cards_answered = {str(request)[len(CARD_ANSWER_KEY):] for _words, request in answers
                      if str(request or '').startswith(CARD_ANSWER_KEY)}
    # The requests whose answers were posted after the point the scan has
    # reached (it runs newest first): each closes the questions before it
    # that another request put out.
    answered_in = []
    for index in range(len(messages or []) - 1, -1, -1):
        msg = messages[index]
        if not isinstance(msg, dict):
            continue
        if (msg.get('role') == 'user'
                and str(msg.get('name') or '') in _PERSON_SEATS
                and dispatch_action_id(msg.get('content')) is None):
            # The newest recorded answer with these words only: a retry of
            # the person's second "yes" is not their first one too, whose
            # request would close the question the second's request put out
            # (review of 9cd51ded9, must-fix 1).
            carried = [request for words, request in answers
                       if _carries_recorded_answer(msg.get('content'), [words])][-1:]
            if None in carried:
                return None
            answered_in += carried
            continue
        if msg.get('role') != 'tool':
            continue
        if latest_dispatch_before(messages, index + 1) != action_id:
            break
        for call_id, name, body in _tool_results(msg, names):
            if name == ASK_PERSON_TOOL:
                ask_id, answer = card_answer(body)
                if answer is not None or (ask_id and ask_id in cards_answered):
                    return None
                continue
            if (name == SEND_TOOL and send_delivered(body)
                    and send_is_ask(messages, call_id)):
                if any(request != _receipt_request(body)
                       for request in answered_in):
                    return None
                return index, str(sent_text(messages, call_id) or '')
    return None


#: The tool an agent puts a card to its person with
#: (integrations.agent_engine.person_ask.ask_person_tool).
ASK_PERSON_TOOL = 'ask_person'
#: The request key a card's answer is recorded under on its step
#: (record_card_answers): 'ask:' and the ask's id.  It is never a person's
#: request id, so no reader of a recorded answer's request (window_question,
#: _requests_that_answered for reply_closes_open_question) takes a typed
#: reply for it, or it for a retried request; recorded_answers' readers
#: (build_answer_blanks, REUSE's observed answers) read only its words.  A
#: goal's card answer is its step's reply under it (escalation_answer_for).
CARD_ANSWER_KEY = 'ask:'


def card_answer(body):
    """(the ask's id, the person's answer) read off an ask_person result:
    the answer only when the result's own JSON says status 'answered' with
    something in it; (the ask's id or None, None) for every other result
    (waiting, dismissed, expired, refused, not JSON).  The tool's word
    decides, never the words."""
    try:
        data = json.loads(body) if isinstance(body, str) else body
    except (TypeError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    ask_id = str(data.get('ask_id') or '') or None
    answer = data.get('answer')
    if (str(data.get('status') or '') == 'answered' and data.get('answered') is True
            and _answer_says_something(answer)):
        return ask_id, answer
    return ask_id, None


def _answer_says_something(answer) -> bool:
    """A card's answer holds a value: a field with text in it, a picked
    file, a choice.  An empty form is no answer."""
    if isinstance(answer, dict):
        return any(_answer_says_something(v) for v in answer.values())
    if isinstance(answer, (list, tuple)):
        return any(_answer_says_something(v) for v in answer)
    return answer is not None and str(answer).strip() != ''


def _card_answer_text(answer) -> str:
    """A card's answer as the words a step records: each value with text in
    it, in the card's field order, one per line."""
    if isinstance(answer, dict):
        return '\n'.join(_card_answer_text(v) for v in answer.values()
                         if _answer_says_something(v))
    if isinstance(answer, (list, tuple)):
        return ', '.join(_card_answer_text(v) for v in answer
                         if _answer_says_something(v))
    return str(answer).strip()


def record_card_answers(user_prompt: str, action_id: int, flow, messages) -> int:
    """Record, as the step's answer, each card the step put to its person
    (an ask_person result in ``action_id``'s window of ``messages``) that
    the person answered, once each, through the one writer
    (record_user_answer), under the request key 'ask:<ask_id>'
    (CARD_ANSWER_KEY).  The answer is the result's own (the call waited and
    got it), or, for a card still waiting when its call returned, the card's
    state now (person_ask.ask_state, read-only): a card answered after its
    call stopped waiting is then never asked again.  Only an answer with
    something in it counts; a dismissed, expired or still-open card records
    nothing.

    CREATE reads it at the hold point (create_recipe.state_transition,
    before a completed verdict is read): an answer given only on a card
    was not the step's, so its question stayed open and the person was
    asked again (hartos-17's MUST on #290, owner 12:45 IST: failures are
    corrected by the harness).  Returns how many it recorded; never
    raises."""
    try:
        messages = list(messages or [])
        names = tool_call_names([messages])
        recorded_keys = _requests_that_answered(user_prompt, action_id)
        person = str(user_prompt).rsplit('_', 1)[0]
        recorded = 0
        for index in range(len(messages) - 1, -1, -1):
            msg = messages[index]
            if not isinstance(msg, dict) or msg.get('role') != 'tool':
                continue
            if latest_dispatch_before(messages, index + 1) != action_id:
                break
            for _call_id, name, body in _tool_results(msg, names):
                if name != ASK_PERSON_TOOL:
                    continue
                ask_id, answer = card_answer(body)
                key = f'{CARD_ANSWER_KEY}{ask_id}'
                if not ask_id or key in recorded_keys:
                    continue
                if answer is None:
                    from integrations.agent_engine.person_ask import ask_state
                    state = ask_state(ask_id, person)
                    if (state.get('status') == 'answered'
                            and _answer_says_something(state.get('answer'))):
                        answer = state['answer']
                if answer is None:
                    continue
                if record_user_answer(user_prompt, action_id,
                                      _card_answer_text(answer), flow,
                                      request_id=key):
                    recorded_keys.add(key)
                    recorded += 1
                    logger.info("[CARD-ANSWER] action %s in %s: the person's "
                                "answer on card %s recorded as the step's",
                                action_id, user_prompt, ask_id)
        return recorded
    except Exception:
        logger.warning("[CARD-ANSWER] action %s in %s: the cards' answers could "
                       "not be read", action_id, user_prompt, exc_info=True)
        return 0


# ── The ONE hold-reply rule (2026-11-26, hevolve-66e6 with hartos-17) ──
# A turn that lands on a step held for its person answers with the question
# the step put to them, in the agent's own words; no machinery text reaches
# a person ("Step 5 is waiting for your reply" did, from CREATE and REUSE).

#: The hold reply when a held step's question is on no record and in no
#: window (held_step_reply writes no other line; see why there).
HELD_STEP_FALLBACK_LINE = ("I'm waiting for your answer to my last question "
                           "before I go on.")


def held_step_question(user_prompt: str, action_id: int, flow, messages=None,
                       turn=None) -> str:
    """The question held step ``action_id`` put to its person, in the agent's
    own words: the open ask record's 'asked' (ledger_open_ask), else the
    question part of its 'question' (asked_part); else the newest question
    the step's window of ``messages`` (the session's registered group chat
    when None) still holds open: a send that asked (window_question, its
    question part) or a card put to the person with no answer
    (_open_card_question, its own title and description).  '' when there is
    none: CREATE's records carry no question, and after a restart its window
    is empty.  Read-only; never raises.

    ``turn``: the request of the person's turn being answered.  When the
    open question is a send that went out in that very turn (its receipt
    names the turn, _receipt_request_id), it is the send, whole: a held
    turn's reply IS its newest send, the copy the clients drop and
    crossbar_publish.turn_speech_text does not say again.  Its question part
    alone was a new message, shown and spoken a second time (#231, live
    2026-12-09 01:33 IST, agent 1796757290938)."""
    try:
        if turn:
            if messages is None:
                group_chat = get_registered_groupchat(user_prompt)
                messages = list(getattr(group_chat, 'messages', None) or [])
            found = _step_window(user_prompt, action_id, messages)
            if (found is not None and not found[2]
                    and _receipt_request_id(messages[found[0]]) == str(turn)):
                return found[1]
        ask = ledger_open_ask(user_prompt, action_id, flow) or {}
        words = str(ask.get('asked') or asked_part(ask.get('question')) or '').strip()
        if words:
            return words
        found = _step_window(user_prompt, action_id, messages)
        if found is None:
            return ''
        _index, text, from_a_card = found
        return text if from_a_card else asked_part(text)
    except Exception:
        logger.warning("[HOLD-REPLY] action %s in %s: the step's question could "
                       "not be read", action_id, user_prompt, exc_info=True)
        return ''


def step_question_text(user_prompt: str, action_id: int, messages=None) -> str:
    """The question ``action_id``'s window holds open, whole, for the step's
    ask record (create_recipe._hold_for_the_person): a send's text, as REUSE
    records it, or a card's title and description (_window_open_question,
    over the session's registered group chat when ``messages`` is None).
    The walk stays inside the step's own window.  '' when there is none.
    Read-only; never raises."""
    try:
        found = _step_window(user_prompt, action_id, messages)
        return found[1] if found is not None else ''
    except Exception:
        logger.warning("[HOLD-REPLY] action %s in %s: the step's question could "
                       "not be read for its record", action_id, user_prompt,
                       exc_info=True)
        return ''


def _step_window(user_prompt: str, action_id: int, messages=None):
    """_window_open_question for the step: over ``messages``, or the
    session's registered group chat when None, against the answers recorded
    for the step."""
    if messages is None:
        group_chat = get_registered_groupchat(user_prompt)
        messages = list(getattr(group_chat, 'messages', None) or [])
    return _window_open_question(messages, action_id,
                                 recorded_answer_requests(user_prompt, action_id))


def _window_open_question(messages, action_id, answers=()):
    """(message index, text, from_a_card) of the newest question
    ``action_id``'s window of ``messages`` holds open: a send that asked
    (window_question, its whole text) or a card with no answer
    (_open_card_question, its own words); None when there is none."""
    sent = window_question(messages, action_id, answers)
    card = _open_card_question(messages, action_id, answers)
    if card is not None and (sent is None or card[0] > sent[0]):
        return card[0], card[1], True
    return (sent[0], sent[1], False) if sent is not None else None


def _unanswered_cards(messages, action_id, answers=()):
    """(message index, call id, ask id) of each card in ``action_id``'s window
    of ``messages`` that reached its person and has no answer, newest first.
    A card reached them when its ask_person result names an ask (a refused
    card names none); it has no answer when neither its result (card_answer)
    nor the step's recorded answers (record_card_answers, under
    CARD_ANSWER_KEY) hold one.  An answered card closes every card before it,
    so the walk ends there, as window_question reads it.  The one walk under
    _open_card_question and step_open_card."""
    names = tool_call_names([messages or []])
    answered = {str(request)[len(CARD_ANSWER_KEY):]
                for _words, request in (_answer_and_request(a) for a in (answers or ()))
                if str(request or '').startswith(CARD_ANSWER_KEY)}
    for index in range(len(messages or []) - 1, -1, -1):
        msg = messages[index]
        if not isinstance(msg, dict) or msg.get('role') != 'tool':
            continue
        if latest_dispatch_before(messages, index + 1) != action_id:
            return
        for call_id, name, body in _tool_results(msg, names):
            if name != ASK_PERSON_TOOL:
                continue
            ask_id, answer = card_answer(body)
            if answer is not None or (ask_id and ask_id in answered):
                return
            if ask_id:
                yield index, call_id, ask_id


def _open_card_question(messages, action_id, answers=()):
    """(message index, the card's own words) of the newest card in
    ``action_id``'s window of ``messages`` that reached its person and has no
    answer (_unanswered_cards), or None.  The words are those the agent put
    on it (_card_words); a card whose words cannot be read is passed over."""
    for index, call_id, _ask_id in _unanswered_cards(messages, action_id, answers):
        words = _card_words(messages, call_id)
        if words:
            return index, words
    return None


def step_open_card(user_prompt: str, action_id: int):
    """(message index, ask id) of the newest consent card ``action_id``'s
    window put to its person that is still open, or None.  Open is read live
    from the one ask store (person_ask.ask_state, read-only): a card that can
    no longer be answered (dismissed, expired, not found) holds nothing.  The
    cards are _unanswered_cards'; the card's own words are not needed: the
    ask is what is open.  The person is the session's, as record_card_answers
    reads a card: a card filed for another person (a goal's owner while the
    session runs as an agent row) reads not_found in both, a gap they share.

    A card is one of the step's two asks (step_open_ask); a send that
    asked is the other (step_open_question)."""
    group_chat = get_registered_groupchat(user_prompt)
    if group_chat is None:
        return None
    messages = list(getattr(group_chat, 'messages', None) or [])
    from integrations.agent_engine.person_ask import ask_state
    user_id = str(user_prompt).rsplit('_', 1)[0]
    for index, _call_id, ask_id in _unanswered_cards(
            messages, action_id, recorded_answer_requests(user_prompt, action_id)):
        state = ask_state(ask_id, user_id) or {}
        if str(state.get('status') or '').strip().lower() == 'open':
            return index, ask_id
    return None


def step_open_ask(user_prompt: str, action_id: int):
    """The step's ask to its person that is still open, or None: its open
    consent card (step_open_card), else its send that asked and has no
    answer yet (step_open_question); either way a tuple whose first item is
    the message index.

    Owner 2026-12-04: "with the flag gone the framework shd use !(can this
    action be completed autonomously)".  While this is not None the action
    cannot: it waits for its person's answer.  Whether a send asked is its
    own agent's declaration (send_is_ask, core.constants.EXPECTS_REPLY_RULE),
    never the verifier's.  The one reader of that question for the hold
    (_verdict_the_question_holds), the receipt finder
    (derive_completion_evidence), the completion owner's pending branch
    (lifecycle_hook_process_verifier_response) and CREATE's gate
    (create_recipe._should_block_on_user_input), so the four cannot
    drift."""
    return (step_open_card(user_prompt, action_id)
            or step_open_question(user_prompt, action_id))


def _card_words(messages, call_id) -> str:
    """The words the agent put on card ``call_id`` (its ask_person call's
    component): the title, then the description; '' when unreadable."""
    comp = (_send_call_args(messages, call_id, tool=ASK_PERSON_TOOL) or {}).get('component')
    if isinstance(comp, str):
        try:
            comp = json.loads(comp)
        except (TypeError, ValueError):
            return ''
    if not isinstance(comp, dict):
        return ''
    title, about = (str(comp.get(key) or '').strip() for key in ('title', 'description'))
    if title and about:
        return f'{title} {about}' if title[-1] in '.?!:' else f'{title}: {about}'
    return title or about


def held_step_reply(user_prompt: str, action_id: int, flow, messages=None) -> str:
    """THE reply of a turn that lands on held step ``action_id`` (CREATE's
    _ask_for_help on a person's turn, REUSE's turn with no request id): the
    step's own question (held_step_question); with none on record or in the
    window, HELD_STEP_FALLBACK_LINE.  Never empty, never a step number or a
    tool name.  The hold itself is the caller's and is not touched here.

    No model writes that line.  A line in the person's language from the
    node's model was measured on the 4B on 2026-11-26 (hartos-17's held-out
    run rv_c13, 22 calls at temperature 0, heldout_result.md) and failed:
    the line came out English in 8 of 8 child cases whose Tamil came from the
    saved store, it read the agent's own instruction out to the person, and
    a saved Hindi came back romanised, which the voice router takes for
    English.  TODO(after the demo): a model line comes back only with a
    prompt that passes a NEW held-out set, written by someone who did not
    tune on that one."""
    question = held_step_question(user_prompt, action_id, flow, messages)
    if question:
        return question
    logger.warning("[HOLD-REPLY] action %s in %s: no question on record or in the "
                   "window; the plain line goes out", action_id, user_prompt)
    return HELD_STEP_FALLBACK_LINE


def hand_goal_to_its_person(goal_id, user_prompt, prompt_id, action_id,
                            action_text, reason, flow, ask=None):
    """Park a background goal whose step stopped for a person and tell that
    person, through GoalManager.escalate_goal: the one hand-off for CREATE
    (create_recipe._ask_for_help) and REUSE (a background step that asked,
    Part B), so both write one record shape.  ``ask`` is the question the
    step put out; it selects the person directly (the owner's 2026-10-31
    ruling: a background step's question goes to the goal's owner) instead
    of the expert model first, on a card once the pause commits
    (GoalManager.put_question_to_its_person, B2b).  Returns the stage
    ('expert' or 'human'), or None when there is no goal to park or the
    hand-off failed (logged)."""
    if not goal_id:
        return None
    record = {
        'action_id': int(action_id),
        'action': str(action_text or '')[:500],
        'reason': reason,
        'tried': ['local'],
        # So the daemon can tell whether the expert's turn banked this
        # action (#106d).
        'user_prompt': user_prompt,
        'prompt_id': prompt_id,
        'flow': flow,
    }
    if ask is not None:
        record['ask'] = str(ask)
    try:
        from integrations.agent_engine.goal_manager import GoalManager
        from integrations.social.models import db_session
        with db_session(commit=True) as _db:
            handed = GoalManager.escalate_goal(_db, goal_id, record)
        if handed.get('success'):
            if handed.get('ask_pending'):
                GoalManager.put_question_to_its_person(goal_id)
            return handed.get('stage') or 'human'
        logger.warning("goal %s: the hand-off for action %s was refused: %s",
                       goal_id, action_id, handed.get('error'))
    except Exception:
        logger.warning("goal %s: could not hand action %s on", goal_id,
                       action_id, exc_info=True)
    return None


def escalation_answer_for(user_prompt: str, action_id: int, flow,
                          request_id) -> Optional[dict]:
    """The answer a goal's person gave on its step's card (B2b), for the
    step's next turn: ``{'answer', 'request_id': 'ask:<ask id>'}``
    (CARD_ANSWER_KEY), else None.  Only on the goal's own turn
    (daemon_<goal id>), while the step's open ask is its hand-off's (via
    'escalation', same turn id), and when the goal's last escalation is this
    step's (session, action, flow), holds the card and an answer, and was
    made at or after that ask (a later question takes no earlier answer).
    Read-only: record_user_answer, the one writer, closes the ask, so it is
    taken once.  WHY 'ask:<id>': the judge takes a reply only from a genuine
    request other than the asking one (_user_reply_is_the_evidence), and the
    card is the person's own act.  Never raises."""
    try:
        from core.chat_client import daemon_goal_id
        goal_id = daemon_goal_id(request_id)
        ask = ledger_open_ask(user_prompt, action_id, flow) if goal_id else None
        if (not ask or ask.get('via') != 'escalation'
                or str(ask.get('request_id') or '') != str(request_id)):
            return None
        from integrations.social.models import AgentGoal, db_session
        with db_session(commit=False) as db:
            goal = db.query(AgentGoal).filter_by(id=goal_id).first()
            last = dict((getattr(goal, 'config_json', None) or {}).get('last_escalation') or {})
        if (last.get('user_prompt') != user_prompt
                or str(last.get('action_id')) != str(action_id)
                or _flow_index(last.get('flow')) != _flow_index(flow)
                or not last.get('ask_id') or not _answer_says_something(last.get('answer'))):
            return None
        made_at = datetime.fromisoformat(str(last.get('at')))
        if made_at.tzinfo is None:
            made_at = made_at.replace(tzinfo=timezone.utc)
        if datetime.fromisoformat(str(ask.get('timestamp'))) > made_at:
            return None
        return {'answer': _card_answer_text(last['answer']),
                'request_id': f"{CARD_ANSWER_KEY}{last['ask_id']}"}
    except Exception:
        logger.warning("[CARD-ANSWER] action %s in %s: the goal's card answer could "
                       "not be read", action_id, user_prompt, exc_info=True)
        return None


def verdict_waits_on_person(verdict) -> bool:
    """This run's verdict says the step waits on the person: status
    'pending'.  Its can_perform_without_user_input decides nothing (owner
    2026-12-04: the step's own ask does, step_open_ask)."""
    if not isinstance(verdict, dict):
        return False
    return str(verdict.get('status') or '').strip().lower() == 'pending'


def send_is_ask(messages, call_id, verdict=None) -> bool:
    """THE ONE RULE for whether a send asked the person something, read by
    every reader of a send (the gate's _work_results, user_output_receipt,
    REUSE's ask finder and named-tool receipt).  The owner on 476bbd5d8:
    "when the output is a question to get the job done, how can that be
    counted as that step is done?"  Live 2026-10-31 17:13 IST, agent
    45620673143 action 3: its only output was a send ending "Ready to
    begin?".  An ask is never a step's receipt; the person's answer is
    (kind user_reply).

    A send is an ask unless it declared expects_reply=false, and a declared
    delivery is an ask too when this run's verdict says the step waits on the
    person.  Undeclared counts as an ask: the fail-safe is a person
    answering "ok", never a step closed on its own question."""
    return (send_expects_reply(messages, call_id) is not False
            or verdict_waits_on_person(verdict))


def longest_answer(candidates, text_of=str, accept=None):
    """The candidate whose text is longest, a tie going to the newer, or None.

    ``candidates`` are already filtered by the caller's own rules, oldest
    first.  THE pick for "which of these is the answer": the lesson, not the
    one-line note after it.  Read by _derive_written_answer and
    reuse_recipe._reuse_turn_written_reply.  Not by the reply to a turn
    whose words went out through the send tool: that is its newest send
    (reuse_recipe._reuse_turn_delivered_send).

    ``accept``: a further test, asked only of a candidate at least as long
    as the best so far, as _derive_written_answer asked its completion gate
    before 98395453b (rv_9839 S6: asking it of every candidate cost 51% more
    gate calls for the same picks)."""
    best, best_size = None, -1
    for candidate in (candidates or []):
        size = len(str(text_of(candidate) or '').strip())
        if size >= best_size and (accept is None or accept(candidate)):
            best, best_size = candidate, size
    return best


def action_in_progress(user_prompt) -> Optional[int]:
    """The action this session is working on (IN_PROGRESS or awaiting its
    verdict), or None; for the per-send log line."""
    for aid, st in (action_states.get(user_prompt) or {}).items():
        if st in (ActionState.IN_PROGRESS, ActionState.STATUS_VERIFICATION_REQUESTED):
            return aid
    return None


def action_own_text(action) -> str:
    """The words one action says: an action dict's own 'action' text, a string
    as it is, '' for None.  The text action_named_tools reads.

    Never str() of the dict.  A REUSE action is the recipe's whole action
    dict, whose 'recipe' holds the steps the creator's CREATE run took; read as
    the action's words, every tool that one run happened to call became a tool
    the action names, and the gate demanded it of every later run.  Live
    2026-10-21, agent 54, two new learners: step 1 names get_user_id and
    get_data_by_key, and the gate also demanded list_books (the creator has
    books); step 2 says "never through a messaging tool", and the gate
    demanded send_message_to_user.  Both turns re-steered until they gave up
    and never reached step 3, the save of the learner's progress.  Of the
    desktop's 1,098 recipe actions, 600 carry a banked tool their words do not
    name.  What a step is OFFERED still includes its banked tools
    (reuse_recipe._reuse_action_tool_names); what it REQUIRES is its words'.
    """
    if action is None:
        return ''
    if isinstance(action, dict):
        return str(action.get('action') or '')
    return str(action)


def action_named_tools(agents, action_text, where=''):
    """(every tool these agents can SERVE, the ones the action's TEXT names).

    ``action_text`` is the action's words, or the action itself, which
    action_own_text reads its words from.  ``where``: the session and action
    this reading is for, named in any warning it logs (rv_942a S3: one
    server.log holds every agent's lines); without it the warning names the
    turn's request and user.

    The ONE rule for "this action names that tool".  Read by the REUSE
    fabrication gate (reuse_recipe._reuse_fabricated_tools, through
    _reuse_registered_and_referenced_tools, which delegates here), by the
    completion gate below and by CREATE's trace banker
    (create_recipe._bank_action_recipe_from_trace).  It lived in
    reuse_recipe until 2026-10-05, so only REUSE asked it: the completion
    gate took ANY tool's reply as the receipt of an action that names a
    tool, so send_message_to_user's "Message sent" for "Please wait while
    I read the file" completed "execute_coding_task: read error log file
    ...", and the banker saved those messages as its recipe (live:
    prompts/26251890627_0_recipe.json, 2026-09-15, replayed by the coding
    daemon every dispatch since).

    "Can serve" is three sources, not two: already REGISTERED
    (_function_map), already in the SCHEMA (llm_config['tools']), and
    ATTACHABLE BY NAME (_hart_core_tools), the source whose absence made
    the REUSE gate blind (live 2026-09-10, agent 88719487304 action 4: an
    action naming execute_coding_task read like a prose action and
    advanced having run nothing).

    "Names" is _text_names_tool's reading, not a bare substring: a tool whose
    name is a plain English word (remember) is named only where the text
    writes it as a call.

    The names returned are the step's own spelling.  A reader asking whether
    a tool that RAN is one the step names asks core.constants.tool_name_in,
    which also accepts another name of the same tool (TOOL_NAME_ALIASES:
    txt2img for text_2_image).  Not added here: REUSE's fabrication gate
    wants every referenced name run, so an alias in this list would be
    demanded too.
    """
    names = set()
    for ag in (agents or []):
        try:
            names.update((getattr(ag, '_function_map', None) or {}).keys())
        except Exception as e:
            logger.debug("tool names not read from an agent's function map: %s", e)
        cfg = getattr(ag, 'llm_config', None)
        if isinstance(cfg, dict):
            for t in (cfg.get('tools') or []):
                fn = ((t or {}).get('function') or {}).get('name')
                if fn:
                    names.add(fn)
        # Closures this leg can attach BY NAME but has not attached yet.
        # attach_for_names(core_tools=...) serves exactly these, unpacking the
        # same (name, description, func) tuples build_core_tool_closures
        # returns -- so read [0] the way it does.
        #
        # Without this the two sources above only see tools ALREADY attached,
        # so a recipe-named closure was invisible until something else had
        # attached it, and _reuse_fabricated_tools returned [] at its
        # `if not referenced` early-return, which sits ABOVE its log line.
        # Measured live 2026-09-10, agent 88719487304 action 4 (rid
        # d60c-223537, taken AFTER 7fd83678f made these closures buildable):
        # watermark 12 -> 13, and it was the ONLY action of nine with no
        # `[FAB-GUARD] action N names tool(s)` verdict line at all.  An action
        # naming execute_coding_task read exactly like a prose action naming
        # nothing, and advanced having run nothing.
        # Population: 87 actions across 35 agents name execute_coding_task.
        for _ct in (getattr(ag, '_hart_core_tools', None) or []):
            try:
                _cn = _ct[0]
            except Exception:
                continue
            if _cn:
                names.add(_cn)
    text = action_own_text(action_text).lower()
    referenced = text_named_tools(text, names)
    for fn in _service_functions_named_by_tool(text, names, referenced, where):
        if fn not in referenced:
            referenced.append(fn)
    return names, referenced


def text_named_tools(action_text, candidates):
    """The names among ``candidates`` that an action's words name, in
    ``candidates`` order: _text_names_tool's reading of action_own_text.

    THE rule action_named_tools holds a step to.  CREATE's per-step attach
    (create_recipe._attach_named_for_create_step) reads the step's words
    with it too, so a step is given every tool the check will hold it to.
    Live 2026-11-29 23:49 IST, agent 358 "Daily News Channel" on the tablet:
    step 1 "Use crawl4ai to read the BBC World RSS feed at http://..." gave
    the title-only reader (reuse_recipe._tool_name_candidates) nothing, so
    the step got no crawler, and the model posted 45 ask_person cards to
    the person over 15 minutes instead of reading the feed."""
    text = action_own_text(action_text).lower()
    return [n for n in (candidates or ()) if _text_names_tool(text, n)]


def _where_for_log(where=''):
    """``where``, or the turn's request and user when the caller gave none."""
    if where:
        return str(where)
    try:
        from hartos.threadlocal import thread_local_data
        return (f"request {thread_local_data.get_request_id()!r} "
                f"user {thread_local_data.get_user_id()!r}")
    except Exception:
        return 'an unknown turn'


#: The failure (its repr) the service tool registry's last read was said to
#: have, or None after a good read.  A failure is said once, not once per gate
#: call (rv_942a S3); a different failure is said too, and so is the same one
#: after a read succeeds and a later one fails.
_REGISTRY_UNREADABLE_SAID = [None]


#: What stands between two tool mentions one "or" apart: "google_search or
#: crawl4ai", "crawl4ai, or google search".
_OR_BETWEEN = re.compile(r'(?:\s*,)?\s+or\s+')


def _tool_mentions(text, spellings):
    """The mentions an "or" chain is made of (named_tool_choices), in text
    order: (start, end, tool) for each of a tool's ``spellings`` ({tool:
    [spelling, ...]}) where the (lowercased) ``text`` writes it as whole
    words, as the spelling or spelled out (_spelled_out), as the "or" joins
    were read before.  Of two mentions that overlap, the one that starts
    first stands; of two that start together, the longer ("crawl4ai crawl"
    over the "crawl4ai" inside it).  Whether the words NAME a tool is
    _text_names_tool's to say."""
    found = []
    for tool, names in spellings.items():
        for name in names:
            name = str(name or '').lower()
            spaced = _spelled_out(name)
            for pattern in [_as_whole_words(name)] + ([spaced] if spaced is not None else []):
                found.extend((m.start(), m.end(), tool) for m in pattern.finditer(text))
    found.sort(key=lambda f: (f[0], f[0] - f[1]))
    out = []
    for start, end, tool in found:
        if out and start < out[-1][1]:
            continue
        out.append((start, end, tool))
    return out


def _tool_spellings(name):
    """How a step's words can write the tool ``name``: the name itself, and
    the service tool whose one function it is (crawl4ai for crawl4ai_crawl,
    sole_endpoint_function).  Never raises."""
    out = [str(name)]
    try:
        from integrations.service_tools.registry import (
            service_tool_registry, sole_endpoint_function)
        for tool_name, tool in dict(getattr(service_tool_registry, '_tools', None)
                                    or {}).items():
            if tool_name != name and sole_endpoint_function(tool_name, tool) == name:
                out.append(str(tool_name))
    except Exception as e:
        logger.debug("service tool spellings not read: %s", e)
    return out


def named_tool_choices(action_text, named):
    """The tools a step names (action_named_tools), as choices, each met by
    any one of its tools' results.  An "or" chain in the step's words (the
    mentions of two or more tools, each one "or" from the next: "search
    with google_search or crawl4ai") is one choice.  A tool the words still
    name once every chain is taken out (_text_names_tool, the "every
    mention" rule _service_functions_named_by_tool reads, rv_942a S4) is
    owed on its own, and a chain it is in is then met by it, so that chain
    is no choice left to make: "either google_search or crawl4ai the page,
    then google_search again" owes the search, not the crawl.  A tool in no
    chain is a choice of its own.  Choices may share a tool: "web_search or
    google_search; then google_search or crawl4ai" is two choices, both met
    by the search.

    The ONE "or" rule (owner 20 Nov 2026: "or" means either; it must never be
    two copies), read by unrun_named_tools and choice_member_came_back_empty,
    and through them by REUSE's fabrication gate, its receipt finder and the
    completion gate.  Before it every name was required (rv_b06b S5).  A tool
    named outside its "or" made either tool alone complete the step at
    bc53449e1 (rv_2569, finding 1); b425b426d then owed both tools, the
    partner too (rv_b425); and taking the joins out of the words consumed a
    shared middle name, so "google_search or crawl4ai or google_search" and
    "google_search or google_search or crawl4ai" were no choice.  Reading the
    chains of mentions answers all of these."""
    named = list(dict.fromkeys(str(n) for n in (named or ()) if n))
    text = action_own_text(action_text).lower()
    if len(named) < 2 or not re.search(r'\sor\s', text):
        return [[n] for n in named]
    spellings = {n: _tool_spellings(n) for n in named}
    mentions = _tool_mentions(text, spellings)
    chains, run = [], mentions[:1]
    for prev, cur in zip(mentions, mentions[1:]):
        if _OR_BETWEEN.fullmatch(text[prev[1]:cur[0]]):
            run.append(cur)
        else:
            chains.append(run)
            run = [cur]
    chains.append(run)
    choices, rest = [], text
    for chain in chains:
        tools = set(tool for _s, _e, tool in chain)
        if len(tools) > 1:
            choices.append(tools)
            start, end = chain[0][0], chain[-1][1]
            rest = rest[:start] + ' ' * (end - start) + rest[end:]
    # hartos-52's rv_2569 (finding 1): "run google_search and crawl4ai; if
    # google_search or crawl4ai fails, retry it" needs both, but the "or" in
    # its retry clause made either tool alone complete it, a completion that
    # did not happen (the 09-14 ruling).
    alone = {n for n in named
             if not any(n in choice for choice in choices)
             or any(_text_names_tool(rest, s) for s in spellings[n])}
    out = [[n] for n in named if n in alone]
    for choice in choices:
        if alone & choice:
            continue
        ordered = [n for n in named if n in choice]
        if ordered not in out:
            out.append(ordered)
    return out


def unrun_named_tools(action_text, named, ran):
    """The tools in ``named`` still owed a result, given the tools that
    returned one (``ran``, by either of a tool's names, tool_name_in): every
    tool of each choice (named_tool_choices) none of whose tools ran.  So
    "google_search or crawl4ai" is done by either result, and "google_search,
    then crawl4ai: read the pages" by both."""
    ran = set(ran or ())
    out = []
    for choice in named_tool_choices(action_text, named):
        if not any(tool_name_in(n, ran) for n in choice):
            out.extend(n for n in choice if n not in out)
    return out


def choice_member_came_back_empty(action_text, named, tool, body, came_back=(),
                                  steers_spent=False) -> bool:
    """Whether ``body`` is an EMPTY result (core.constants.tool_result_is_
    empty) of ``tool`` where the step names it as one of two or more choices
    and the choice still has better to give: another tool of it has not been
    tried yet, or one returned real work (that result is the choice's).
    ``came_back``: what came back in the step's window, by the one builder
    (step_results_came_back); a callable is read only when it is needed.
    ``steers_spent``: the step's pipeline has spent its re-steer budget on
    its own counter (REUSE's _reuse_resteer_counts, CREATE's retry_tracker).

    Once every other tool of the choice has come back without real work
    (empty or failed), an empty result counts as a lone tool's empty result
    counts: an honest "nothing found" finishes the step.  rv_bc53 F1: with
    both choices empty, an empty result never counted, so the step
    re-steered three times and gave up, where the parent finished in one
    round.  A tool never called is steered to first ("or" means try the
    other); once the steers are spent and it still was not called, the empty
    result counts as the parent counted it, and the step completes instead
    of giving up (hartos-52's review of e6808a611, F2; owner 20 Nov 2026: no
    compromise).  A tool named alone keeps its empty result as its work, as
    before.  Read by every reader that judges a single result (REUSE's gate
    and receipt finder, _work_results for the completion gate)."""
    from core.constants import tool_result_is_empty
    if tool is None or not tool_result_is_empty(body):
        return False
    choices = [choice for choice in named_tool_choices(action_text, named)
               if len(choice) > 1 and tool_name_in(tool, choice)]
    if not choices:
        return False
    came_back = dict((came_back() if callable(came_back) else came_back) or {})

    def _settled(other):
        """Came back without real work, or never called once the steers to
        call it are spent."""
        hits = [real for name, real in came_back.items()
                if tool_name_in(name, [other])]
        if not hits:
            return bool(steers_spent)
        return not any(hits)
    return any(not _settled(other)
               for choice in choices for other in choice
               if not tool_name_in(other, [tool]))


def _result_outcomes(results):
    """{tool: True when it returned real work} over ``results``, (tool, body)
    pairs of every result that came back: a result is real work when it did
    not fail (core.constants.tool_reply_is_step_work) and is not empty.  The
    one reading of "came back" for choice_member_came_back_empty."""
    from core.constants import tool_result_is_empty
    out = {}
    for name, body in results:
        if not name or HISTORICAL_TOOL_PLACEHOLDER in str(body):
            continue
        real = (tool_reply_is_step_work(str(body or ''), name)
                and not tool_result_is_empty(body))
        out[name] = out.get(name, False) or real
    return out


def _step_windows(msgs):
    """The action whose dispatch window each message of ``msgs`` sits in:
    for every index i, latest_dispatch_before(msgs, i + 1), by ONE forward
    pass (the latest dispatch at or before i that is not a seeded
    ``_from_shared`` message).  latest_dispatch_before copies the list on
    every call, so asking it per message made every reader quadratic: 8
    lists of 3,001 messages took 6 s (hartos-52 and hartos-73's reviews of
    eac3fe98e)."""
    out, current = [], None
    for m in msgs:
        if isinstance(m, dict) and not m.get('_from_shared'):
            found = dispatch_action_id(m.get('content'))
            if found is not None:
                current = found
        out.append(current)
    return out


def step_results_came_back(lists, action_id, skip_calls=(), seen=None):
    """What came back for action ``action_id``: {tool: True when it returned
    real work} (_result_outcomes) over every result in ``lists``, each list
    held to the action's dispatch window in that list (latest_dispatch_before,
    the window the completion gate binds a receipt to), results of
    ``skip_calls`` left out.  ``lists``: the lists a receipt can live in
    (evidence_lists: the group log and each participant's buffer).  Nothing
    came back for an action id that is None.

    The ONE builder of the choice rule's ``came_back``
    (choice_member_came_back_empty), read by REUSE's gate and its receipt
    pick, _work_results for the completion gate, CREATE's per-list read
    (_every_named_tool_worked) and tools_owed_after_reply.  hartos-52's
    review of e6808a611 (F1): REUSE read every list while the completion
    gate read only the receipt's own, so with the empty crawl in an agent's
    buffer REUSE committed the empty search and the gate refused it
    ("Cannot advance action ... aborting advance").

    A list that holds no dispatch of this step (an agent's buffer that never
    got the order) has no window to read.  Its results came back for this
    step unless their calls were proposed outside this step's window in a
    list that did get the order (those are other steps' calls: the lists
    themselves give the watermark, so REUSE, the completion gate and CREATE
    all read the same span).  They come back as no real work: no gate can
    cite a result outside a dispatch window, so it cannot be the choice's
    receipt, and the other tool's empty result counts as the parent counted
    it.  ``seen``: the reader's own dispatch watermark (REUSE's
    evidence_seen_call_ids, the span its gate reads for what RAN), when it has
    one: a call already on the wire when the step was dispatched is no call of
    this step either.  Without it a call from an earlier request, another
    seat's buffer, step 1's window in a buffer, or a seeded history counted,
    and an empty search committed in round 1 with no steer to the crawl,
    where 4dd804f7d steered three times (hartos-52's rv_gate3 on 798b2bada).
    A seeded (``_from_shared``) result in such a list never counts: it is an
    earlier run's.  What such a list adds is never real work, so a reader
    with a watermark only ever finds less there than one without: the
    commit's gate accepts whatever REUSE's gate and receipt pick accept.
    hartos-52 F1 / hartos-73 F2 on eac3fe98e: with the crawl only in such a
    buffer, REUSE's gate counted it and passed, the receipt pick refused the
    empty search, and the step gave up in round 1, where the parent
    completed."""
    if action_id is None:
        return {}
    read = [(msgs, _step_windows(msgs)) for msgs in (lists or [])
            if isinstance(msgs, list)]
    others = {tc.get('id') for msgs, windows in read if action_id in windows
            for i, m in enumerate(msgs)
            if isinstance(m, dict) and windows[i] != action_id
            for tc in (m.get('tool_calls') or [])
            if isinstance(tc, dict) and tc.get('id')}
    if seen:
        others |= set(seen)
    results, unreached = [], []
    for msgs, windows in read:
        names = tool_call_names([msgs])
        holds_dispatch = action_id in windows
        for i, m in enumerate(msgs):
            if not (isinstance(m, dict) and m.get('role') == 'tool'):
                continue
            for call_id, name, body in _tool_results(m, names):
                if call_id in skip_calls:
                    continue
                if windows[i] == action_id:
                    results.append((name, body))
                elif (not holds_dispatch and call_id and not m.get('_from_shared')
                        and call_id not in others and name
                        and HISTORICAL_TOOL_PLACEHOLDER not in str(body)):
                    unreached.append(name)
    out = _result_outcomes(results)
    for name in unreached:
        out.setdefault(name, False)
    return out


def evidence_lists(group_chat, *own):
    """The message lists of evidence_sources, and each of ``own`` that is not
    one of them (the receipt's own list, which is all there is when no group
    chat is registered)."""
    lists = ([msgs for _s, msgs in evidence_sources(
                 group_chat, getattr(group_chat, 'agents', None))
              if isinstance(msgs, list)]
             if group_chat is not None else [])
    for msgs in own:
        if isinstance(msgs, list) and not any(msgs is seen for seen in lists):
            lists.append(msgs)
    return lists


def _read_once(build):
    """``build``'s value, built on the first call only."""
    kept = []

    def read():
        if not kept:
            kept.append(build())
        return kept[0]
    return read


def service_named_functions(action_text, named):
    """The functions in ``named`` that a step's words name only through
    their service tool's name ("crawl4ai: fetch ..." names crawl4ai_crawl,
    _service_functions_named_by_tool), not by writing them out
    (_text_names_tool).  Before b06b29405 the completion check did not see
    them at all, so a step flagged 'no' naming one was an ask step and held
    for the person's reply; REUSE's ask-step rule (_reuse_ask_only_step)
    keeps that hold (rv_b06b S6), and tools_owed_after_reply makes the reply
    wait for the function's real result."""
    text = action_own_text(action_text).lower()
    return [n for n in (named or ()) if n and not _text_names_tool(text, n)]


def tools_owed_after_reply(group_chat, action_text, named, calls_before,
                           steers_spent=False):
    """The tools a step's words name, other than the send, that have not
    returned their work SINCE THE PERSON'S REPLY: by the completion gate's
    per-result rule (_work_results), any one of an "or" choice
    (unrun_named_tools), in every list a receipt can live in
    (evidence_sources).  ``calls_before``: the tool-call ids that existed when
    the reply arrived (REUSE records them with the reply); their results ran
    before it.  None, when the reply carries no such record: every such tool
    is owed.

    The ONE rule for a step that waits for the person and names a tool
    (owner 20 Nov 2026, option (b) of rv_b06b S6): it holds for the reply as
    any ask step does, and the reply completes it only once the tools its
    words name have really run after the reply (the 09-14 ruling: never
    record a completion that did not happen).  Live shape: agents
    1794818852965 and 1795013039459, step 2 "crawl4ai: fetch ..." flagged
    'no'.  Read by REUSE's fabrication gate on the reply turn, its receipt
    pick, and the completion gate (_user_reply_is_the_evidence).
    ``steers_spent``: the pipeline's re-steer budget is spent, so an "or"
    choice's empty result counts even if the other tool was never called
    (choice_member_came_back_empty); without it such a step stayed owed
    forever (hartos-73's review of eac3fe98e, minor 3)."""
    owed = [n for n in (named or ()) if n and not tool_name_in(n, [SEND_TOOL])]
    if not owed or calls_before is None:
        return owed
    skip = set(calls_before)
    text = action_own_text(action_text).lower()
    ran = set()
    lists = evidence_lists(group_chat)
    # The step on the floor: the group log's latest dispatch.
    log = getattr(group_chat, 'messages', None)
    action_id = latest_dispatch_before(log, len(log)) if isinstance(log, list) else None
    came_back = _read_once(lambda: step_results_came_back(lists, action_id, skip))
    for msgs in lists:
        names = tool_call_names([msgs])
        for msg in msgs:
            if isinstance(msg, dict) and msg.get('role') == 'tool':
                ran.update(_work_results(msg, names, text, owed, msgs,
                                         skip_calls=skip, came_back=came_back,
                                         steers_spent=steers_spent))
    ran.discard(None)
    return unrun_named_tools(text, owed, ran)


def _service_functions_named_by_tool(text, served, referenced=(), where=''):
    """The served functions a step names through their service TOOL's name.

    The attach hands a step the one function of a service tool it names by
    the tool's name (core.agent_tool_menu.attach_for_names, through
    integrations.service_tools.registry.sole_endpoint_function).  This reads
    the same rule, so the completion check expects that function's result.
    Live 18 Nov 2026 22:26 IST, research agent 1795014914479 on the local 4B:
    action 2 read "crawl4ai: fetch and read the top result pages ...",
    crawl4ai_crawl was attached and ran (HTTP 200, 1181 words), the check saw
    no tool named, the fabrication gate passed with nothing to check, and the
    step GAVE_UP with "no canonical receipt in its dispatch window".

    A named tool that counts as nothing is said, not silent (hartos-43's
    review): one with several endpoints names none of them, and one whose
    function this group does not serve cannot have its result required.
    """
    try:
        from integrations.service_tools.registry import (
            endpoint_function_name, service_tool_registry, sole_endpoint_function)
        tools = dict(getattr(service_tool_registry, '_tools', None) or {})
    except Exception as err:
        # Not silent (rv_b06b's review): without the registry no step can be
        # held to a tool it names by its service name.  Said once per failure
        # (rv_942a S3), not once per gate call.  Once per DIFFERENT failure:
        # remembering only that one was said lost every later, different one
        # until a good read (the review of a4b5da5c2, lead 2: A, A, B said A).
        failure = repr(err)
        if _REGISTRY_UNREADABLE_SAID[0] != failure:
            _REGISTRY_UNREADABLE_SAID[0] = failure
            logger.warning(f"[FAB-GUARD] service tool registry unreadable "
                           f"({failure}); no step is held to a tool it names by "
                           f"its service name until it can be read")
        return []
    _REGISTRY_UNREADABLE_SAID[0] = None
    found = []
    for tool_name, tool in tools.items():
        if tool_name in served or not _text_names_tool(text, tool_name):
            continue
        # Named as the other choice to a tool the step names ("search with
        # google_search or crawl4ai"), it is named all the same: the choice
        # rule (named_tool_choices) lets either one's result do (owner
        # 20 Nov 2026, "or" means either; rv_b06b S5).
        fn = sole_endpoint_function(tool_name, tool)
        if fn is None:
            own = sorted({endpoint_function_name(tool_name, ep)
                          for ep in (getattr(tool, 'endpoints', None) or {})})
            # The text may name one of its endpoints outright
            # ('wan2gp_generate' contains 'wan2gp'): that function is already
            # required, so naming it counted nothing it should have (rv_b06b's
            # review: a false warning on every such step).  Only when EVERY
            # mention of the tool is inside such a name (rv_942a S4): "wan2gp:
            # make the clip, then wan2gp_check_result" still names the tool on
            # its own for the clip, and that part is not held.  A mention is
            # what _text_names_tool held the step to the function by: its name
            # wherever it stands, and its spelled-out form ("wan2gp generate
            # the clip").  Taking out only the name as whole words left those
            # two in, so the tool still read as named alone and the false
            # warning came back (the review of a4b5da5c2, lead 3).
            rest = text
            for name in sorted(set(own) & set(referenced or ()), key=len,
                               reverse=True):
                rest = rest.replace(name.lower(), ' ')
                spaced = _spelled_out(name)
                if spaced is not None:
                    rest = spaced.sub(' ', rest)
            if rest != text and not _text_names_tool(rest, tool_name):
                continue
            logger.warning(
                f"[FAB-GUARD] {_where_for_log(where)}: the step names service "
                f"tool {tool_name!r}, which has {len(own)} endpoints "
                f"({', '.join(own)}); none counts as named, so no result of it "
                f"is required. Name the one the step needs.")
        elif fn not in served:
            logger.warning(
                f"[FAB-GUARD] {_where_for_log(where)}: the step names "
                f"{tool_name!r}; its function {fn!r} is not served here, so no "
                f"result of it is required")
        else:
            found.append(fn)
    return found


#: A verb that calls a one-word tool name, with an optional article between:
#: "call remember", "use the remember", "calling remember", "via remember".
#: Not "with": "start with remember the names" is prose.
_TOOL_CALL_CUE = re.compile(
    r'\b(?:call|calls|calling|use|uses|using|run|runs|running|invoke|invokes|'
    r'invoking|execute|executes|executing|via)\s+(?:(?:the|this|your|a|an)\s+)?'
    r'[`"\']?$')
#: ... or the noun after it: "the remember tool", "remember function".
_TOOL_NOUN_AFTER = re.compile(r'[`"\']?\s+(?:tool|function)\b')


def _as_whole_words(phrase: str):
    """``phrase`` where it stands as whole words: no letter, digit or
    underscore on either side.  How _text_names_tool reads a plain-word name
    and a spelled-out one."""
    return re.compile(r'(?<![a-z0-9_])' + re.escape(phrase) + r'(?![a-z0-9_])')


def _spelled_out(name: str):
    """An underscore name as a step written for a person spells it ("read
    item" for read_item, as whole words), or None for a name without an
    underscore.  _text_names_tool's docstring says why that names the tool;
    _service_functions_named_by_tool takes such a mention out of a step's
    words with it."""
    n = str(name or '').lower()
    return _as_whole_words(n.replace('_', ' ')) if '_' in n else None


def _text_names_tool(text: str, name: str) -> bool:
    """Whether the (lowercased) action ``text`` names the tool ``name``.

    A name shaped like an identifier (an underscore, a digit, or a capital
    inside it: save_data_in_memory, crawl4ai, Generate_video) is not a word of
    prose, so it names the tool wherever it stands, as it always has.  A name
    that is one plain word is an English word too: live 2026-10-10, agent
    54's written reply step said "remember the interrupted one" and read as
    naming the memory tool `remember`, so the completion gate wanted that
    tool's result and the step GAVE_UP on a correct reply.  Such a name counts
    only where the text writes it as a call: followed by "(", after a calling
    verb (_TOOL_CALL_CUE), before "tool" / "function", or in quotes or
    backticks.  That is "written as a call", not "is a call": prose shaped
    like one still names the tool ("students use remember and recall as
    study skills", "do not call remember here").  Measured on the desktop's
    1,087 configs (5,889 actions, remember and recall among the names): of
    1,664 (action, tool) matches, 13 change and none has that shape -- 3
    English "remember", 3 English "recall", and 7 "recall" read inside
    "recall_memory", which those actions still name.

    An identifier with underscores is also named where its SPACED form
    stands as whole words: "Read item 3" names read_item, "google search
    for ..." names google_search.  A step written for a person spells its
    tool out that way; read for the identifier alone, such a step named no
    tool, wanted a written answer, and the real result of the tool it had
    just run was no receipt (tests/unit/test_reuse_role_handoff.py, 6 of 8
    red on main after 2026-10-22).  Whole words only: "read items" is not
    read_item, and "never through a messaging tool" names no messaging
    tool.  Measured 2026-10-29 on the desktop's 1,104 recipe actions (1,586
    action/banked-tool pairs): 17 pairs change, every one a step whose
    words spell its tool out (execute_windows_or_android_command 6,
    google_search 3, search_chat_history 2, consult_expert 2, web_search,
    generate_educational_post, create_campaign, send_message_to_user 1
    each)."""
    n = str(name or '').lower()
    if len(n) <= 3:
        return False
    identifier = ('_' in name or any(c.isdigit() for c in name)
                  or any(c.isupper() for c in name[1:]))
    if n not in text:
        # An underscore makes the name an identifier, so _spelled_out is None
        # exactly where the name has no spaced form to read.
        spaced = _spelled_out(n)
        return spaced is not None and spaced.search(text) is not None
    if identifier:
        return True
    for m in _as_whole_words(n).finditer(text):
        after = text[m.end():m.end() + 1]
        if after == '(' or _TOOL_NOUN_AFTER.match(text, m.end()):
            return True
        if _TOOL_CALL_CUE.search(text[max(0, m.start() - 24):m.start()]):
            return True
        if (m.start() and text[m.start() - 1] in '`"\''
                and after and after in '`"\''):
            return True
    return False


def _tools_this_action_names(user_prompt: str, action_id: int):
    """(the action's text, the registered tools it names): the action read
    the way the completion gate reads it -- its ledger description -- and
    the tools this session's group chat can serve."""
    ledger = get_registered_ledger(user_prompt)
    task = (getattr(ledger, 'tasks', None) or {}).get(f'action_{action_id}')
    action_text = str(getattr(task, 'description', '') or '').lower()
    group_chat = get_registered_groupchat(user_prompt)
    return action_text, action_named_tools(
        getattr(group_chat, 'agents', None), action_text,
        where=f"session {user_prompt} action {action_id}")[1]


def _receipt_is_real_work(user_prompt: str, action_id: int, messages,
                          message: dict, steers_spent=False,
                          came_back=None) -> bool:
    """Whether a role='tool' receipt shows the action's work being done.

    Four things a tool message can carry that are not that work:

      * a FAILED reply (core.constants.tool_reply_failed): the executor's
        "Error: ...", the tool_logging envelope, or a TOOL_FAILURE_RESULTS
        refusal -- which is what an 'incomplete' computer-use run returns.
        The gate used to accept any non-empty tool message, so a refusal
        cited as the receipt completed the action it refused.  A refusal
        that says the step may finish without the tool's result is the one
        failed reply that counts (core.constants.tool_reply_is_step_work).
      * a BOOKKEEPING call (core.constants.BOOKKEEPING_TOOLS) the action does
        not itself name: live 2026-09-27, CREATE daemon_255bd83f, two
        execute_coding_task actions completed on save_data_in_memory writes of
        {"status": "completed"} the model composed, with no coding run.
      * ANY other tool's reply when the action names a tool
        (action_named_tools): an action that names a tool is done by that
        tool's work.  send_message_to_user's "Message sent" completed
        "execute_coding_task: read error log file ..." (#147).
      * the PLACEHOLDER helper.py back-fills for a call that returned nothing
        (core.constants.HISTORICAL_TOOL_PLACEHOLDER).  tool_reply_failed does
        not cover it by design and the REUSE readers skip it on their own;
        here it is skipped for the same reason, which matters most for
        derive_completion_evidence, where no model chose the message.

    An aggregate message (autogen's ``tool_responses``) is a receipt when any
    one of its results qualifies.  A result whose function cannot be resolved
    is judged on its content alone: it cannot be shown to be bookkeeping.  For
    an action that names a tool it is no receipt: it cannot be shown to be
    that tool's work either, the way the REUSE fabrication gate counts only a
    result it can resolve to a tool the action names.

    What came back for the step's choices is read in every list a receipt
    can live in (step_results_came_back over evidence_lists), as REUSE's gate
    reads it; ``steers_spent`` is the committing pipeline's own budget
    (choice_member_came_back_empty).  ``came_back``: what came back, built
    once by a caller that judges many receipts (derive_completion_evidence).
    """
    action_text, named = _tools_this_action_names(user_prompt, action_id)
    if came_back is None:
        came_back = _read_once(lambda: step_results_came_back(
            evidence_lists(get_registered_groupchat(user_prompt), messages),
            action_id))
    return any(True for _ in _work_results(
        message, tool_call_names([messages]), action_text, named, messages,
        came_back=came_back, steers_spent=steers_spent))


def _tool_results(message: dict, names: Dict[str, str]):
    """(call id, tool name, body) of each result in a role='tool'
    ``message``: autogen's aggregate ``tool_responses`` one by one, else the
    message itself.  The aggregate's content stands in only for a result
    that carries none at all, so an empty result never borrows its
    neighbour's reply (hartos-00's review of 476bbd5d8).  ``names`` is
    tool_call_names of the message's list; the name is None for a call it
    cannot resolve."""
    responses = message.get('tool_responses')
    results = responses if isinstance(responses, list) and responses else [message]
    for result in results:
        if not isinstance(result, dict):
            continue
        body = result.get('content')
        if body is None:
            body = message.get('content')
        call_id = result.get('tool_call_id') or message.get('tool_call_id')
        yield call_id, names.get(call_id), body


def _work_results(message: dict, names: Dict[str, str], action_text: str,
                  named, messages=None, skip_calls=(), came_back=None,
                  steers_spent=False):
    """The tool name of each result in a role='tool' ``message`` that is the
    action's work, by _receipt_is_real_work's rule (its docstring gives the
    four exclusions), and never a send that asked the person something
    (send_is_ask, read in ``messages``, the message's list).  None for a result
    whose function cannot be resolved, which only an action naming no tool
    accepts.  ``names`` is tool_call_names of the message's list;
    ``action_text`` and ``named`` are _tools_this_action_names of the
    action.  An empty result of a tool the step names as one of its choices
    is no work while the choice has better to give
    (choice_member_came_back_empty): ``came_back`` is what came back
    (step_results_came_back, which every caller builds over evidence_lists;
    without one, over ``messages`` alone, in the window holding ``message``)
    and ``steers_spent`` the pipeline's budget.  ``skip_calls``: call ids
    whose results do not count (tools_owed_after_reply: those that ran
    before the person's reply)."""
    if came_back is None:
        def _in_own_list():
            index = (next((i for i, m in enumerate(messages) if m is message), None)
                     if isinstance(messages, list) else None)
            if index is None:
                return {}
            return step_results_came_back(
                [messages], latest_dispatch_before(messages, index + 1), skip_calls)
        came_back = _read_once(_in_own_list)
    for call_id, name, body in _tool_results(message, names):
        if call_id in skip_calls:
            continue
        if (not str(body or '').strip() or not tool_reply_is_step_work(body, name)
                or HISTORICAL_TOOL_PLACEHOLDER in str(body)
                or choice_member_came_back_empty(
                    action_text, named, name, body, came_back, steers_spent)):
            continue
        if name == SEND_TOOL and (send_is_ask(messages, call_id)
                                  or delivered_text(messages, call_id, body) is None):
            # An ask is not the action done; a send that reached nobody, or
            # carried no written work, is no work at all (delivered_text).
            continue
        if name in BOOKKEEPING_TOOLS and name.lower() not in action_text:
            continue
        # By either of a tool's names (core.constants.tool_name_in): the
        # step "text_2_image: ..." ran as txt2img (live 2026-11-20, 09bbc67a).
        if named and not tool_name_in(name, named):
            continue
        yield name


def _cites_credited_early_send(user_prompt, messages, index, message, action_id,
                               request_id, is_ask_step,
                               answered_in_writing=None) -> bool:
    """Whether the cited tool message holds a send credited_early_send credits
    to this action: any one of its results (an aggregate carries several)."""
    responses = message.get('tool_responses')
    for result in (responses if isinstance(responses, list) and responses
                   else [message]):
        if not isinstance(result, dict):
            continue
        body = result.get('content')
        if body is None:
            body = message.get('content')
        if credited_early_send(user_prompt, messages, index,
                               result.get('tool_call_id') or message.get('tool_call_id'),
                               body, action_id, request_id=request_id,
                               is_ask_step=is_ask_step,
                               answered_in_writing=answered_in_writing):
            return True
    return False


def _verifier_completion_has_conversation_evidence(
        user_prompt: str, action_id: int, json_obj: dict, *,
        request_id=None, is_ask_step=None, answered_in_writing=None,
        steers_spent=False, came_back=None) -> bool:
    """Return whether a completion cites a real, earlier GroupChat result.

    The StatusVerifier JSON alone is never a receipt. The GroupChat registry is
    already the canonical conversation projection used by the Admin agent
    drawer, so this creates no second evidence store.
    """
    evidence = json_obj.get('evidence')
    if not isinstance(evidence, dict):
        return False
    kind = evidence.get('kind')
    if kind not in ('tool_receipt', 'user_visible_result', 'user_reply'):
        return False
    resolved = resolve_receipt(user_prompt, evidence)
    if resolved is None:
        return False
    messages, index, message, agent = resolved
    if not str(message.get('content') or '').strip():
        return False
    # Bind the receipt to the action window already used by the stale-verdict
    # guard.  Otherwise a verifier can cite action 1's valid receipt while
    # completing action 2.  A missing dispatch marker is not evidence.  The
    # window is read in the SAME list that holds the receipt, so a buffer
    # (which also carries older turns) is held to the same rule as the log.
    if latest_dispatch_before(messages, index + 1) != action_id and not (
            kind == 'tool_receipt'
            and _cites_credited_early_send(user_prompt, messages, index, message,
                                           action_id, request_id, is_ask_step,
                                           answered_in_writing)):
        # The one exception: this action's own output, sent while the step
        # before it ran (credited_early_send, the rule the REUSE gate and its
        # receipt finder read too).  CREATE passes no request id: no credit.
        return False
    if kind == 'user_reply':
        # The person's answer to an ask step, cited at the seed that carried
        # it (#161).  _user_reply_is_the_evidence holds the rules.
        return _user_reply_is_the_evidence(user_prompt, action_id, evidence,
                                           message, agent,
                                           steers_spent=steers_spent)
    if kind == 'tool_receipt':
        return (message.get('role') == 'tool'
                and _receipt_is_real_work(user_prompt, action_id, messages,
                                          message, steers_spent=steers_spent,
                                          came_back=came_back))
    # A written answer is only ever cited from the group log, and is the work
    # only of an action that names no tool: "I will read the error log file
    # and share what I find" was accepted as the read itself (#147).
    if _tools_this_action_names(user_prompt, action_id)[1]:
        return False
    if not (agent is None and is_written_answer(message)):
        return False
    # Nor a line written while the step's question to its person was out: no
    # line written after a question is the step's output until the answer
    # (window_asked over the log up to the line, with the answers
    # step_open_question reads).  rv_941d F1, live 2026-12-14 21:36 IST
    # (request msg_1797264357593_jqssci, action 2): the step asked, the model
    # wrote "I have sent the second action to the user ...", the person
    # answered, and the step closed on that narration and sent it (#435).
    if window_asked(messages[:index], action_id,
                    recorded_answer_requests(user_prompt, action_id)):
        logger.info(
            "[OPEN-QUESTION] action %s in %s: the written answer at group log "
            "message %s was written while the step's question was out; it is "
            "not the step's output", action_id, user_prompt, index)
        return False
    return True


def _every_named_tool_worked(messages, upto: int, action_id: int,
                             action_text: str, named, group_chat=None,
                             steers_spent=False, came_back=None) -> bool:
    """Whether every tool in ``named`` (the action's own, by
    _tools_this_action_names) has returned its work, by the gate's
    per-result rule (_work_results), in ``action_id``'s window of
    ``messages`` up to index ``upto``.  A tool counts under either of its
    names (core.constants.tool_name_in), as _work_results matches them: the
    step "text_2_image: ..." ran as txt2img.  Read by
    tool_result_is_action_work and finish_without_receipt.  What came back
    for the step's choices is read in every list of ``group_chat``
    (step_results_came_back over evidence_lists), as the completion gate and
    REUSE read it; ``steers_spent`` is CREATE's budget (retry_tracker.spent)."""
    names = tool_call_names([messages])
    if came_back is None:
        came_back = _read_once(lambda: step_results_came_back(
            evidence_lists(group_chat, messages), action_id))
    windows = _step_windows(messages)
    done = set()
    for i, msg in enumerate(messages[:upto + 1]):
        if (isinstance(msg, dict) and msg.get('role') == 'tool'
                and windows[i] == action_id):
            done.update(_work_results(msg, names, action_text, named, messages,
                                      came_back=came_back,
                                      steers_spent=steers_spent))
    done.discard(None)
    # Any one tool of an "or" choice does (unrun_named_tools).
    return not unrun_named_tools(action_text, named, done)


def tool_result_is_action_work(user_prompt: str, action_id: int,
                               index: int) -> bool:
    """Whether the group log's message ``index`` finishes this action's own
    work: a result the completion gate accepts as its receipt
    (_verifier_completion_has_conversation_evidence: in the action's dispatch
    window, not failed, not the placeholder, from a tool the action names),
    after which every tool the action names has returned its work in that
    window (_work_results, the gate's per-result rule).  CREATE's speaker
    selector hands such a result to the StatusVerifier, as REUSE's selector
    hands it every result the Assistant ran: live 2026-10-10, agent 54 action
    3, the save to teach.10202 succeeded at 16:38:36 (attempt 2) and the 28
    tool results after it, like all 42 of the three attempts, went back to
    the Assistant, so the verifier never spoke in any attempt
    (16:36:56-16:41:12).

    Every named tool, not the first: agent 54's action 1 names get_user_id
    and then get_data_by_key, and the user id alone is not the progress the
    action reads.  An action that names choices ("google_search or
    crawl4ai") qualifies once one of them has worked (unrun_named_tools).

    False for an action that names no tool: it is done by its written
    answer, or by the send that delivered it (user_output_receipt), which the
    verdict path finds; no tool reply in its window is its receipt here
    (derive_completion_evidence splits the same way).  Never raises: it sits
    on the speaker-selection path."""
    try:
        action_text, named = _tools_this_action_names(user_prompt, action_id)
        if not named:
            return False
        spent = retry_tracker.spent(user_prompt, action_id)
        group_chat = get_registered_groupchat(user_prompt)
        messages = getattr(group_chat, 'messages', None)
        came_back = _read_once(lambda: step_results_came_back(
            evidence_lists(group_chat, messages), action_id))
        if not _verifier_completion_has_conversation_evidence(
                user_prompt, action_id,
                {'evidence': {'message_index': index, 'kind': 'tool_receipt'}},
                steers_spent=spent, came_back=came_back):
            return False
        return _every_named_tool_worked(messages, index, action_id,
                                        action_text, named, group_chat,
                                        steers_spent=spent, came_back=came_back)
    except Exception:
        logger.warning(
            "tool_result_is_action_work: action %s in %s: the receipt check "
            "failed", action_id, user_prompt, exc_info=True)
        return False


def send_result_is_action_work(user_prompt: str, action_id: int,
                               at_its_result: bool = False) -> bool:
    """Whether a step's send to its person has come back, so CREATE's
    speaker selector hands it to the StatusVerifier as it hands a tool
    step's own work (tool_result_is_action_work): the question the step put
    to its person (step_open_question; the step then waits for its answer,
    _verdict_the_question_holds), whatever tools its words name, or, for a
    step that names no tool or only the send, the send that put its output
    in front of the person (user_output_receipt).  A step that names another
    tool and has no question open goes on to that tool's work, whose result
    is judged as before; a send there that only tells is not its work.

    Live 2026-12-10 15:19-15:25 IST, agent 95530004763, flow 0 action 5
    ("send_message_to_roles: parent_agent: request name details if
    missing"): the step asked with the send, and because its words name
    another tool each question went back to the Assistant, which asked
    again 9 s later and on a later turn praised an attempt nobody made.
    The verdict side already held such a step (_verdict_the_question_holds);
    both sides now read the one rule.  Once the person answers, the question
    is closed and the step goes on to its tool (tools_owed_after_reply).

    Live 2026-11-28 08:56 IST, agent 13, turn msg_1795836371079_28klty, the
    one step "Respond to user": the greeting's send came back to the
    Assistant, which wrote "@user I've sent a warm welcome message ...";
    '@User' ended the round with the step still open, the pending loop
    posted the step again, and the person got the same greeting three times
    in 14 s.

    ``at_its_result``: asked when a tool result comes back, not when the
    Assistant turns to the person.  A step that names a tool is judged then:
    a question it asked waits for the person, and a send-only step's send is
    its own work.  A no-tool step is not (False): its "Let me check that" may
    come before the search or page read it goes on to (review of e15546f92).
    Live 2026-11-30 06:24 IST, agent 361 "Tamil Speech Practice" action 1
    ("send_message_to_user: Display one simple Tamil word ... and ask the
    child to say it."): the question came back to the Assistant, which
    praised an attempt the child never made and went on to the next word:
    ten sends in 49 s before attempt 2's verifier held the step.  Never
    raises: it sits on the speaker-selection path."""
    try:
        named = _tools_this_action_names(user_prompt, action_id)[1]
        if at_its_result and not named:
            return False
        if step_open_question(user_prompt, action_id) is not None:
            return True
        if any(not tool_name_in(name, (SEND_TOOL,)) for name in named):
            return False
        return user_output_receipt(
            user_prompt, action_id,
            get_registered_groupchat(user_prompt)) is not None
    except Exception:
        logger.warning(
            "send_result_is_action_work: action %s in %s: the send check "
            "failed", action_id, user_prompt, exc_info=True)
        return False


# The roles the Assistant's own message carries in a group log.  A plain reply
# is 'user' there -- autogen's manager stores what it RECEIVED from a speaker
# as 'user' -- and a message that carries tool_calls is 'assistant'; a log
# rebuilt from the manager's buffer (#725, reuse_recipe._reuse_sync_group_log)
# can hold a plain reply as 'assistant' too.  Measured live 2026-10-06 (agent
# 54, state_transition's "Last message role" line): user/Assistant 15 times,
# every plain reply, and assistant/Assistant 26 times, the tool-calling ones.
# The receipt of a prose action was accepted only as 'assistant', so a plain
# lesson could never be one.  'tool' and 'function' are somebody's result.
_ASSISTANT_WRITTEN_ROLES = ('assistant', 'user')

# The tags that make a message routing.  The shared list (AGENT_MENTIONS: the
# seats REUSE's loop routes by) plus the two seats the CREATE loop also routes
# to, which that list does not name: 4b049241d moved this rule onto the shared
# list and, with it, let "@ChatInstructor Action 1 is done, please move on"
# complete a prose action again (reviewer finding D1).  They are not added to
# the shared list because REUSE's loop and send_message_to_user read their own
# copies of it for other decisions (task #166).
_ROUTING_MENTIONS = AGENT_MENTIONS + ("@chatinstructor", "@userproxy")


def _answer_value_is_text(value) -> bool:
    """Whether the value of a ``message2userfinal`` / ``message2`` answer key
    is text a person can read: not empty, and not an unfilled ``<...>``
    placeholder (the synthesis steer's own template, ``<your answer here>``).
    The rule of reuse_recipe._reuse_is_written_answer, which has to stay
    literal in that module (its extract-and-exec tests); a test pins the two
    equal."""
    text = str(value or '').strip()
    return bool(text) and not (text.startswith('<') and text.endswith('>'))


# What the pipeline's own prompts show as the example of a message to the
# person (create_recipe.py: "Your message here", "message here", "Your clear
# and useful message here"; reuse_recipe.py shows the last two under
# message2userfinal); a model that sends the example back has sent nothing.
_PROMPT_EXAMPLE_MESSAGES = ('your message here', 'message here',
                            'your clear and useful message here')

# The keys a message to the person travels under: REUSE's two answer keys,
# and message2user, the one CREATE's prompts teach (@user {"message2user":
# ...}), which REUSE's reply filter also reads as the answer.  REUSE's answer
# extractors (reuse_recipe.get_agent_response) unwrap the same keys.
ANSWER_KEYS = ('message2userfinal', 'message2', 'message2user')


#: What may wrap a prompt example and still leave it the example: spaces,
#: quotes, and closing or trailing marks (an ellipsis too).
_EXAMPLE_TRIM = ' .!?,;:"\'…'


def _is_answer_text(value) -> bool:
    """Whether an answer key's value is a message: readable text
    (_answer_value_is_text) that is not one of the prompts' own examples,
    however it is spaced, quoted or punctuated at its ends."""
    return (_answer_value_is_text(value)
            and ' '.join(str(value).split()).strip(_EXAMPLE_TRIM).lower()
            not in _PROMPT_EXAMPLE_MESSAGES)


def _is_control_message(text: str) -> bool:
    """Whether ``text`` is the pipeline's control JSON rather than prose: a
    status verdict object in any dress (bare, in a code fence, single-quoted,
    after a line of prose), or an answer-key envelope whose value is empty, an
    unfilled placeholder or one of the prompts' own examples.  It is the
    parse REUSE's reply filter uses (helper.retrieve_json), in REUSE's order:
    an answer key first (ANSWER_KEYS), so a status object that carries a real
    message to the person is the answer, as it is there; then status.  The
    Assistant's own ``{"status": "completed"}`` report, or the steer's
    template sent back as it stands, is refused here exactly where REUSE
    refuses it.  Fails closed: a text that cannot be read is control.  (A
    lesson that quotes a ``{"status": 404}`` example is refused too, as in
    REUSE.)

    A verdict or an answer key is an object, so text with no brace cannot be
    control and is not handed to the parser, which logs two INFO lines per
    call on prose."""
    if '{' not in text:
        return False
    try:
        from hartos.helper import retrieve_json
        parsed = retrieve_json(text)
    except Exception:
        return True
    if not isinstance(parsed, dict):
        return False
    for key in ANSWER_KEYS:
        if key in parsed:
            return not _is_answer_text(parsed[key])
    return 'status' in parsed


def is_written_answer(message) -> bool:
    """An Assistant message that is written work, as the completion gate, the
    CREATE derivation below and REUSE's receipt finder
    (reuse_recipe._reuse_completion_evidence) judge it.

    REUSE asks this AFTER its own reply filter (reuse_recipe.
    _reuse_message_is_user_answer), which also refuses the pipeline's own text
    (a steer, a dispatch echoed without its marker), the steering and verifier
    seats and a placeholder answer key.  CREATE asks only this, so those
    REUSE-only rules do not reach CREATE yet (task #171); what is here is the
    part the two share.

    It is the Assistant's (the seat name, in either role a log holds it), not
    the dispatch echoed back (a seat name does not always survive a log, and a
    dispatch is the pipeline's text, never the work), not a control JSON (the
    Assistant's own ``{"status": ...}`` report, or the steer's unfilled answer
    template, in any dress: _is_control_message),
    not an unexecuted tool call in the model's own markup, and not routing: a
    message that tags another agent (_ROUTING_MENTIONS: core.constants.
    AGENT_MENTIONS, ``@Helper``, ``@StatusVerifier``..., plus the loop's own
    ``@ChatInstructor`` and ``@UserProxy``) is addressed to that agent whatever
    else it says, the way REUSE reads it.  "Step 1 done. @StatusVerifier
    please verify." is a note, and the pipeline appends its memory-skeleton
    line to exactly such messages (create_recipe.state_transition).  A reply
    tagged to the person (``@user {"message2user": ...}``) is an answer."""
    if not (isinstance(message, dict) and message.get('name') == 'Assistant'
            and message.get('role') in _ASSISTANT_WRITTEN_ROLES):
        return False
    return written_text_is_answer(message.get('content'))


def receipt_result_text(resolved) -> str:
    """What a receipt (resolve_receipt's tuple) says the step produced: for
    the send that delivered the step's output, the words the person got;
    for any other receipt its content.  hartos-00's review of 476bbd5d8
    (Medium): the tool's "Message sent successfully ..." became the step's
    result and the world model's record, and with a send that reached nobody
    "Failed to send message ..." was promoted as a verified success."""
    if not resolved:
        return ''
    messages, _index, message, _agent = resolved
    if isinstance(message, dict) and message.get('role') == 'tool':
        names = tool_call_names([messages])
        for call_id, name, body in _tool_results(message, names):
            if name != SEND_TOOL:
                continue
            text = delivered_text(messages, call_id, body)
            if text is not None:
                return text
    return str((message or {}).get('content') or '')


def written_text_is_answer(text) -> bool:
    """The words alone, by is_written_answer's rule: not empty, not
    TERMINATE, not a dispatch, not routing to another agent, not unexecuted
    tool-call markup, not a control JSON.  The one judgment for words the
    Assistant wrote and for words it sent the person (delivered_text)."""
    text = str(text or '').strip()
    low = text.lower()
    if (not text or text == 'TERMINATE' or _DISPATCH_MARKER.match(text)
            or any(mention in low for mention in _ROUTING_MENTIONS)
            or '<tool_call>' in low or '<function=' in low):
        return False
    return not _is_control_message(text)


def _derive_written_answer(user_prompt: str, action_id: int,
                           group_chat) -> Optional[dict]:
    """The action's written answer, for an action that names no tool.

    The longest answer in the action's dispatch window (the lesson, not the
    one-line handoff that follows it; a tie goes to the newer), judged by the
    same gate a cited answer faces.  Read from the group log only: that gate
    accepts a written answer from no other list.
    """
    msgs = getattr(group_chat, 'messages', None)
    if not isinstance(msgs, list):
        return None
    best = longest_answer(
        [{'message_index': index, 'kind': 'user_visible_result'}
         for index, msg in enumerate(msgs) if is_written_answer(msg)],
        text_of=lambda c: msgs[c['message_index']].get('content'),
        accept=lambda c: _verifier_completion_has_conversation_evidence(
            user_prompt, action_id, {'evidence': c}))
    if best is not None:
        logger.info(
            "[COMPLETION-RECEIPT] action %s in %s: the verdict cited no "
            "answer the gate accepts; the action's written answer at group "
            "log message %s stands in", action_id, user_prompt,
            best['message_index'])
    else:
        logger.warning(
            "[COMPLETION-RECEIPT] action %s in %s: no written answer of "
            "this action in the group log (len=%s)",
            action_id, user_prompt, len(msgs))
    return best


def user_output_receipt(user_prompt: str, action_id: int, group_chat,
                        seen=(), waits_on_person=False) -> Optional[dict]:
    """The send that delivered a no-tool action's output to the person, as
    evidence, or None.  The one rule both projectors read after their
    written-answer miss (derive_completion_evidence for CREATE,
    reuse_recipe._reuse_completion_evidence for REUSE), and the one
    create_recipe._send_written_answer reads before it sends a step's
    accepted written answer (#435): a send found here already delivered the
    step's output, so its log lines do not say whether a written answer
    exists.

    None for an action that waits on the person (``waits_on_person``:
    REUSE's run verdict says pending, verdict_waits_on_person): its send is
    its question, and a question is not the step done.  CREATE's caller
    reaches here only while no ask of the step is open
    (derive_completion_evidence).  A saved recipe's flag no longer decides
    it (owner 2026-12-02, D3).

    A no-tool action is done by its written answer, or by the
    send_message_to_user call that put that answer in front of the person,
    and by no other tool's result.  Live 2026-10-31 17:13 IST, desktop
    4B, agent 45620673143 action 3 ("Confirm user's topic focus and preferred
    detail level before proceeding with guided discovery."): the Assistant's
    output was one send, answered "Message sent successfully ...", inside
    the action's window; no written answer existed, so the action GAVE_UP and
    action 4 was never reached.  A search or a note saved to memory still
    does not complete "write X" (owner ruling 2026-09-14: never record a
    completion that did not happen).

    Newest first, in the group log and then each participant's buffer
    (evidence_sources): a result of send_message_to_user (resolved on its
    proposal, tool_call_names) that is not failed, not the placeholder, and
    whose call id is not in ``seen`` (REUSE's watermark of the calls present
    at the dispatch).  Those are read per result, because an aggregate
    message the gate accepts for any one result may carry a failed send
    beside another tool's reply.  The candidate then faces the completion
    gate, which holds it to the action's own dispatch window in its own list,
    as every derived receipt does; a list's search ends at its first result
    outside that window (the gate's latest_dispatch_before).  The gate also
    refuses a send for an action that names a tool (_receipt_is_real_work),
    whose receipt is that tool's work; both callers reach this only for an
    action that names none.  Never raises: it sits on the verdict path.
    """
    try:
        if waits_on_person:
            return None
        seen = set(seen or ())
        for source, msgs in evidence_sources(
                group_chat, getattr(group_chat, 'agents', None)):
            if not isinstance(msgs, list):
                continue
            names = tool_call_names([msgs])
            for index in range(len(msgs) - 1, -1, -1):
                msg = msgs[index]
                if not isinstance(msg, dict) or msg.get('role') != 'tool':
                    continue
                # Newest first, the action's window is the list's tail: the
                # first result outside it ends this list's search, so a long
                # session is not one gate call per older send (hartos-00).
                if latest_dispatch_before(msgs, index + 1) != action_id:
                    break
                for call_id, name, body in _tool_results(msg, names):
                    body = str(body or '')
                    if (name != SEND_TOOL
                            or send_is_ask(msgs, call_id)
                            or call_id in seen
                            or delivered_text(msgs, call_id, body) is None):
                        continue
                    candidate = {**(source or {}), 'message_index': index,
                                 'kind': 'tool_receipt'}
                    if _verifier_completion_has_conversation_evidence(
                            user_prompt, action_id, {'evidence': candidate}):
                        logger.info(
                            "[COMPLETION-RECEIPT] action %s in %s: the send "
                            "that delivered its output (call %s, %s message "
                            "%s) stands in", action_id,
                            user_prompt, call_id,
                            'group log' if source is None else
                            f"{source['agent']}->{source['peer']} buffer",
                            index)
                        return candidate
        logger.warning(
            "[COMPLETION-RECEIPT] action %s in %s: no send of its output in "
            "its window", action_id, user_prompt)
    except Exception:
        logger.warning(
            "[COMPLETION-RECEIPT] action %s in %s: the send search failed",
            action_id, user_prompt, exc_info=True)
    return None


def derive_completion_evidence(user_prompt: str, action_id: int,
                               steers_spent=False, flow=None) -> Optional[dict]:
    """The action's own tool receipt, found by the pipeline.

    A completion has to cite a result from this action's dispatch window
    (_verifier_completion_has_conversation_evidence).  REUSE finds that result
    itself (reuse_recipe._reuse_completion_evidence); CREATE left it to the
    verifier MODEL, which has to count message indexes in a transcript of
    hundreds of messages.  Measured live on the 4B, 2026-10-05 23:53 (task
    #162): action 1, "get_data_by_key: read key tutor.progress ...", ran
    get_data_by_key and got a real answer; the verdict cited message 14, a
    get_chat_history reply; and every action of the run was refused three
    times and GAVE_UP -- no recipe banked, no agent built.

    This only LOCATES a candidate.  Every tool message, newest first, in the
    group log and then each participant's buffer (evidence_sources), is judged
    by the very gate a cited receipt faces, so a failed call, a note saved to
    memory, another tool's reply, a placeholder or another action's result is
    no receipt here either.  Returns the evidence in the shape resolve_receipt
    reads, or None.

    An action that names no tool is done by its WRITTEN ANSWER
    (_derive_written_answer), or else by the send that delivered its output
    to the person (user_output_receipt), and by no other tool reply; never
    while the step's ask to its person is open (step_open_ask), since a
    send that asked is its question: measured
    live on the same 4B 2026-10-06 01:11, agent 54 as one prose action
    ("Teach exactly one next step ... Write the lesson as your reply to the
    learner") -- the Assistant wrote a good lesson and the verdict that cited
    the dispatch instead was refused.

    It never raises -- it sits on the verdict path -- and a miss says what
    was looked at.

    ``flow`` is the flow the step runs in; only that flow's recorded answers
    can stand as its receipt (recorded_reply_evidence).
    """
    try:
        group_chat = get_registered_groupchat(user_prompt)
        if group_chat is None:
            return None
        # REUSE splits the same way: a tool receipt for an action that names a
        # tool, the written answer (or the send that delivered it) for one
        # that does not.  No other tool reply in a prose action's window is
        # its receipt.
        if not _tools_this_action_names(user_prompt, action_id)[1]:
            # The step's ask is out and not answered: nothing in the window
            # is the action's output; its answer will be (owner 2026-12-04).
            if step_open_ask(user_prompt, action_id) is not None:
                return None
            return (_derive_written_answer(user_prompt, action_id, group_chat)
                    or user_output_receipt(user_prompt, action_id, group_chat)
                    or recorded_reply_evidence(user_prompt, action_id,
                                               group_chat, flow))
        looked = []
        # Built once for every candidate below, not once per candidate
        # (hartos-73's review of eac3fe98e: 1.28 s against the parent's
        # 0.13 s on a 199-message log with 74 empty results).
        came_back = _read_once(lambda: step_results_came_back(
            evidence_lists(group_chat), action_id))
        for source, msgs in evidence_sources(
                group_chat, getattr(group_chat, 'agents', None)):
            if not isinstance(msgs, list):
                continue
            where = ('group log' if source is None
                     else f"{source['agent']}->{source['peer']} buffer")
            tool_messages = 0
            for index in range(len(msgs) - 1, -1, -1):
                msg = msgs[index]
                if not isinstance(msg, dict) or msg.get('role') != 'tool':
                    continue
                tool_messages += 1
                candidate = {**(source or {}), 'message_index': index,
                             'kind': 'tool_receipt'}
                if _verifier_completion_has_conversation_evidence(
                        user_prompt, action_id, {'evidence': candidate},
                        steers_spent=steers_spent, came_back=came_back):
                    logger.info(
                        "[COMPLETION-RECEIPT] action %s in %s: the verdict "
                        "cited no receipt the gate accepts; the action's own "
                        "tool result at %s message %s stands in",
                        action_id, user_prompt, where, index)
                    return candidate
            looked.append(f"{where}(len={len(msgs)}, "
                          f"tool_messages={tool_messages})")
        logger.warning(
            "[COMPLETION-RECEIPT] action %s in %s: no tool result of this "
            "action's work in %s", action_id, user_prompt,
            ', '.join(looked) or 'any list')
        # A step that asked the person is done by their answer, as REUSE
        # takes it; the gate still owes every other tool its words name.
        return recorded_reply_evidence(user_prompt, action_id, group_chat, flow)
    except Exception:
        logger.warning(
            "[COMPLETION-RECEIPT] action %s in %s: the receipt search failed",
            action_id, user_prompt, exc_info=True)
    return None


def recorded_reply_evidence(user_prompt: str, action_id: int,
                            group_chat, flow=None) -> Optional[dict]:
    """CREATE's user_reply receipt: the person's newest answer recorded for
    this action in ``flow`` (record_user_answer, the one writer), pointing at
    the person-seat line in the group log that carries it, inside this
    action's window, in the shape REUSE builds from its own capture
    (reuse_recipe._reuse_reply_evidence).  None when no answer with a
    request is recorded in that flow, or no such line is found.

    Only ``flow``'s answers: action ids restart every flow while the ledger
    task carries over, so action_1 of flow 1 is the task that holds flow 0's
    answers, and the window check below cannot tell the flows apart.  Read
    across flows, flow 0's answer completed flow 1's step 1 before it ran
    (rv_f6b3's probe P1 on f6b37ae14).  No ``flow``, no receipt: the caller
    (lifecycle_hook_process_verifier_response, from CREATE's verdict pickup)
    names the flow it is in.

    Two builders because the reply arrives two ways (REUSE seeds it into the
    step's dispatch and keeps it in _reuse_pending_reply; CREATE posts it from
    the user proxy and records it on the held step's resume); ONE judge,
    _user_reply_is_the_evidence: a genuine request, an ask from an earlier
    request, and no named tool other than the send still owed (calls_before
    None: every such tool is owed, so only an asking step closes on the
    reply).  Live 2026-11-29 21:56:10 IST, agent 357 step 2: without this a
    CREATE step that asked and was answered had no receipt and gave up (#320)."""
    if flow is None:
        return None
    entries = _recorded_answer_entries(user_prompt, action_id, flow)
    if not entries:
        return None
    entry = entries[-1]
    answer = str(entry.get('answer') or '')
    request_id = str(entry.get('request_id') or '')
    messages = getattr(group_chat, 'messages', None)
    if not request_id or not isinstance(messages, list):
        return None
    for index in range(len(messages) - 1, -1, -1):
        msg = messages[index]
        if (isinstance(msg, dict) and msg.get('role') == 'user'
                and str(msg.get('name') or '') in _PERSON_SEATS
                and dispatch_action_id(msg.get('content')) is None
                and _carries_recorded_answer(msg.get('content'), [answer])
                and latest_dispatch_before(messages, index + 1) == action_id):
            logger.info(
                "[COMPLETION-RECEIPT] action %s in %s: the person's answer "
                "at group log message %s stands in", action_id, user_prompt,
                index)
            return {'message_index': index, 'kind': 'user_reply',
                    'request_id': request_id, 'reply': answer,
                    'flow': entry.get('flow'), 'calls_before': None}
    return None


def _finish_without_names(message: dict, names: Dict[str, str]):
    """The called tool's name for each result in a role='tool' ``message``
    that IS that tool's own RETRY_FINISH_WITHOUT refusal
    (core.tool_refusal.refusal_lets_step_finish).  A call that cannot be
    resolved yields nothing: whose refusal it is cannot be shown."""
    for _call_id, name, body in _tool_results(message, names):
        if name is not None and refusal_lets_step_finish(body, name):
            yield name


def receipt_finishes_without(resolved) -> bool:
    """Whether a receipt (resolve_receipt's tuple) holds the called tool's
    own finish-without refusal: the step closed without that tool's work,
    so the step is not learned as a success (_promote_verified_outcome)."""
    if not resolved:
        return False
    messages, _index, message, _agent = resolved
    if not isinstance(message, dict) or message.get('role') != 'tool':
        return False
    return any(True for _ in _finish_without_names(
        message, tool_call_names([messages])))


def finish_without_receipt(user_prompt: str, action_id: int) -> Optional[dict]:
    """The refusal in which a tool this action names said the step may
    finish without its result, as evidence in resolve_receipt's shape, or
    None.

    A tool the action names: by either of the tool's names
    (core.constants.tool_name_in; txt2img for text_2_image), the call
    resolved on its proposal (tool_call_names).  Its refusal: the called
    tool's own RETRY_FINISH_WITHOUT refusal
    (core.tool_refusal.refusal_lets_step_finish), never another tool's, and
    never the words quoted elsewhere.  Newest first in the action's window,
    in the group log and then each participant's buffer (evidence_sources);
    the candidate still faces the completion gate every receipt faces
    (_verifier_completion_has_conversation_evidence).  An action that names
    no tool has none.

    Only once EVERY tool the action names has returned its work in that
    list (_every_named_tool_worked, the gate's rule; the refusal is its
    tool's work): one tool's refusal finishes that tool's part, never the
    rest.  Review of a0c9ee91 (must-fix 1): "text_2_image: make a picture
    of rice, then create_social_post with that picture" completed on
    txt2img's refusal with create_social_post never called.  Never raises:
    it sits on the verdict path."""
    try:
        group_chat = get_registered_groupchat(user_prompt)
        if group_chat is None:
            return None
        action_text, named = _tools_this_action_names(user_prompt, action_id)
        if not named:
            return None
        for source, msgs in evidence_sources(
                group_chat, getattr(group_chat, 'agents', None)):
            if not isinstance(msgs, list) or not _every_named_tool_worked(
                    msgs, len(msgs) - 1, action_id, action_text, named,
                    group_chat):
                continue
            names = tool_call_names([msgs])
            for index in range(len(msgs) - 1, -1, -1):
                msg = msgs[index]
                if not isinstance(msg, dict) or msg.get('role') != 'tool':
                    continue
                if latest_dispatch_before(msgs, index + 1) != action_id:
                    break
                if not any(tool_name_in(name, named)
                           for name in _finish_without_names(msg, names)):
                    continue
                candidate = {**(source or {}), 'message_index': index,
                             'kind': 'tool_receipt'}
                if _verifier_completion_has_conversation_evidence(
                        user_prompt, action_id, {'evidence': candidate}):
                    return candidate
    except Exception:
        logger.warning(
            "[FINISH-WITHOUT] action %s in %s: the refusal search failed",
            action_id, user_prompt, exc_info=True)
    return None


def verdict_the_tool_settles(user_prompt: str, action_id: int, verdict):
    """The verdict the pipeline acts on: ``verdict`` itself, except that a
    'pending' or 'error' verdict on an action whose own tool answered its
    finish-without refusal (finish_without_receipt) is 'completed', citing
    that refusal.  The tool's own word decides; the judge cannot keep open a
    step its tool said may finish.  Every completion gate already takes such
    a refusal as the step's receipt (core.constants.tool_reply_is_step_work),
    and the judge is told the rule (core.tool_refusal.FINISH_WITHOUT_JUDGE_RULE),
    but nothing held it to it.

    Live on central 2026-11-20, build 43e0d6a, McGroce goal 09bbc67a action
    13 "create_ad: create native ad ...": create_ad answered not_enough_spark
    with retry finish_without 20 times; the StatusVerifier answered
    {"status": "pending", "retry_allowed": false, "resume_when":
    "system_daemon has at least 50 Spark from the machine owner"} each time,
    and the step cycled in_progress -> pending (verifier pending) without
    end.  The txt2img image steps and get_user_uploaded_file on goal turns
    paused goals the same way.

    Read by both places a CREATE verdict becomes a state: state_transition
    (which otherwise writes PENDING or ERROR) and
    lifecycle_hook_process_verifier_response (the completion owner, which
    commits the cited refusal).  The settled verdict keeps the judge's
    action_id (a verdict completes only the action it names), message and
    fallback_action.  The judge's own dict is never changed.

    Not while the step's question is out (step_open_question): an agent
    that asked after the refusal ("Shall I give system_daemon 50 Spark?")
    waits for that answer, and closing the step would leave the question
    open with no step to take its answer (review of a0c9ee91).

    And the other way, for a 'completed' (or 'success') verdict: a step whose
    ask to its person is still open (step_open_ask), whatever tools its
    words name, is 'pending' (_verdict_the_question_holds, owner
    2026-12-04)."""
    if not isinstance(verdict, dict):
        return verdict
    status = str(verdict.get('status') or '').strip().lower()
    if status in ('completed', 'success'):
        return _verdict_the_question_holds(user_prompt, action_id, verdict)
    if status not in ('pending', 'error'):
        return verdict
    try:
        if step_open_question(user_prompt, action_id) is not None:
            return verdict
    except Exception:
        logger.warning(
            "[FINISH-WITHOUT] action %s in %s: the open-question check "
            "failed; the verdict stands", action_id, user_prompt,
            exc_info=True)
        return verdict
    evidence = finish_without_receipt(user_prompt, action_id)
    if evidence is None:
        return verdict
    logger.info(
        "[FINISH-WITHOUT] action %s in %s: the verdict said %r, and a tool "
        "the action names answered its finish-without refusal (message %s); "
        "the step completes on that refusal", action_id, user_prompt, status,
        evidence.get('message_index'))
    settled = {'status': 'completed',
               'action_id': verdict.get('action_id', action_id),
               'evidence': evidence}
    for key in ('message', 'fallback_action'):
        if verdict.get(key):
            settled[key] = verdict[key]
    return settled


def _verdict_the_question_holds(user_prompt: str, action_id: int, verdict):
    """verdict_the_tool_settles' completed case: ``verdict`` itself, or a copy
    whose status is 'pending' when the step's ask to its person is still
    open (step_open_ask: a send that asked and has no answer yet, or a
    consent card still open), whatever tools the step's words name.  Both
    of CREATE's verdict readers then take it as pending: state_transition
    holds the step for the answer on the person's turn
    (_should_block_on_user_input), and the completion owner's pending
    branch marks it waiting.

    Owner 2026-12-04: "with the flag gone the framework shd use !(can this
    action be completed autonomously)".  An action whose ask is open cannot
    be: whether a send asked is its agent's own declaration (send_is_ask),
    and the verifier's yes no longer releases it (it did from 305ea825b,
    12-01: drill steps nobody had answered were closed and invented answers
    banked, the 10-30 failure).  Live 2026-12-01 02:48-03:01 IST (installed
    build #18, the Einstein agent, prompt 1796072370280): every answer ended
    "What would you like to explore next?"; declared expects_reply false
    that offer completes, declared true it waits for its answer.  Live
    2026-11-26 (agent 95568353503, flow 7, action 4): asking sends and three
    cards with no answer, then a note "Waiting for your reply ..." and
    completed + yes; the step waits for the parent.

    A step that names another tool waits too.  rv_a3f3's probe P2 on
    a3f3acd2d, which held only a step naming no tool but the send:
    "google_search: find speech games ..., then send_message_to_user: ask
    the parent which one to try" completed on its search with her choice
    still open, a step the gate before it held on her turn.  Once she
    answers, the ask no longer holds it and the completion owner still
    needs that tool's receipt: her answer alone is no receipt while a tool
    the step names is owed (tools_owed_after_reply).
    A finished step waits for nobody (create_recipe._should_block_on_user_input,
    the 2026-09-07 stall), so its verdict stands and goes to the completion
    owner as before.  The judge's dict is never changed; a check that fails
    leaves the verdict as it is."""
    try:
        if is_terminal_state(get_action_state(user_prompt, action_id)):
            return verdict
        ask = step_open_ask(user_prompt, action_id)
    except Exception:
        logger.warning(
            "[OPEN-QUESTION] action %s in %s: the open-ask check failed; "
            "the verdict stands", action_id, user_prompt, exc_info=True)
        return verdict
    if ask is None:
        return verdict
    logger.info(
        "[OPEN-QUESTION] action %s in %s: the verdict said %r, but the step's "
        "ask to its person (message %s) is still open; the step waits for it",
        action_id, user_prompt, verdict.get('status'), ask[0])
    held = dict(verdict)
    held['status'] = 'pending'
    return held


def committed_answer_words(user_prompt: str, action_id: int,
                           since: Optional[datetime] = None) -> Optional[str]:
    """The words of the Assistant answer the completion gate accepted for
    ``action_id`` on THIS run, or None.

    ``since`` (an aware datetime): the record must also have been made at or
    after it, by its own ``timestamp``; a record without a readable one is
    not shown to be that recent, and gives None.  create_recipe.recipe()
    passes the moment its build turn began, through build_turn_answer (#355).

    All of these must hold, else None:
      * the action's NEWEST durable evidence record (_record_verifier_evidence
        appends one per accepted receipt), of any kind, is of kind
        'user_visible_result' (the Assistant's own answer).  A newer record
        of another kind means the action was last closed some other way: a
        send (tool_receipt) or the person's reply (user_reply).  Taking the
        newest record of the written kind instead skipped that record and
        handed back an older written answer (review of 0096be5bb, critical:
        12 desktop tasks across 10 agents carry that order);
      * its receipt, read back through resolve_receipt, sits AFTER the
        action's latest dispatch in the same message list
        (latest_dispatch_index, the receipt finder's own rule).  CREATE keeps
        one group chat across flows and a warm REUSE session one across runs
        (clear_history=False, nothing trims them), so an earlier flow's or
        run's record still points at its own message and still hashes right:
        only its place before this run's dispatch tells it apart;
      * the message read back hashes to the record's receipt_sha256 (a log
        trimmed or resynced since points the index elsewhere).

    Not task.result: a later completion of the same action on the same ledger
    leaves it at the first run's words (_auto_sync_to_ledger skips a
    COMPLETED task; review of bc9660552: 157 such tasks on the owner's
    desktop, agent 356 at 13 runs)."""
    ledger = get_registered_ledger(user_prompt)
    task = (getattr(ledger, 'tasks', None) or {}).get(f'action_{action_id}') if ledger else None
    records = (getattr(task, 'context', None) or {}).get('verification_evidence') or []
    record = next((r for r in reversed(records)
                   if isinstance(r, dict) and r.get('action_id') == action_id), None)
    if record is None or (record.get('evidence') or {}).get('kind') != 'user_visible_result':
        return None
    if since is not None:
        try:
            made = datetime.fromisoformat(str(record.get('timestamp') or ''))
        except ValueError:
            return None
        if made.tzinfo is None or made < since:
            return None
    resolved = resolve_receipt(user_prompt, record.get('evidence'))
    if resolved is None:
        return None
    messages, index, message, _agent = resolved
    dispatched_at = latest_dispatch_index(messages, action_id)
    if dispatched_at is None or index <= dispatched_at:
        return None
    content = str((message or {}).get('content') or '')
    if hashlib.sha256(content.encode('utf-8')).hexdigest() != record.get('receipt_sha256'):
        return None
    return receipt_result_text(resolved) or None


def _record_verifier_evidence(user_prompt: str, action_id: int,
                              json_obj: dict) -> bool:
    """Persist the same receipt the completion gate accepted.

    ``verification_evidence`` is the existing distributed-verification field.
    Recording the accepted receipt there lets later recipe and learning code use
    one durable outcome instead of treating an LLM verdict as evidence.
    """
    ledger = get_registered_ledger(user_prompt)
    if ledger is None:
        # This is the verified-completion boundary, not a generic state helper.
        # Its only production callers are CREATE and REUSE, and both register
        # their ledger before execution.  Advancing without that durable
        # authority would turn an in-memory/model verdict into completion.
        logger.error(
            'Cannot persist verifier evidence: no ledger registered for %s',
            user_prompt)
        return False
    task = getattr(ledger, 'tasks', {}).get(f'action_{action_id}')
    if task is None:
        logger.error(
            'Cannot persist verifier evidence: action_%s missing from %s',
            action_id, user_prompt)
        return False
    context = getattr(task, 'context', None)
    if not isinstance(context, dict):
        logger.error(
            'Cannot persist verifier evidence: action_%s has no context',
            action_id)
        return False
    evidence = json_obj['evidence']
    resolved = resolve_receipt(user_prompt, evidence)
    if resolved is None:
        logger.error(
            'Cannot persist verifier evidence: receipt for action_%s is '
            'not readable', action_id)
        return False
    receipt = resolved[2]
    receipt_text = str(receipt.get('content') or '')
    receipt_hash = hashlib.sha256(receipt_text.encode('utf-8')).hexdigest()
    record = {
        'agent': 'StatusVerifier',
        'verdict': True,
        'action_id': action_id,
        # A reply's list of the calls made before it is for the completion
        # check (tools_owed_after_reply), not for the durable record.
        'evidence': {k: v for k, v in evidence.items() if k != 'calls_before'},
        'receipt_sha256': receipt_hash,
        'receipt_role': str(receipt.get('role') or ''),
        'receipt_agent': str(receipt.get('name') or ''),
        'timestamp': datetime.now(timezone.utc).isoformat(),
    }
    records = context.setdefault('verification_evidence', [])
    already_persisted = any(
        isinstance(item, dict)
        and item.get('action_id') == action_id
        and item.get('receipt_sha256') == receipt_hash
        for item in records
    )
    if not already_persisted:
        records.append(record)
        if ledger.save() is False:
            records.remove(record)
            logger.error(
                'Refusing completion: verifier evidence was not persisted '
                'for action %s in %s', action_id, user_prompt)
            return False
    return True


def _promote_verified_outcome(user_prompt: str, action_id: int,
                              json_obj: dict) -> None:
    """Credit one outcome after evidence and lifecycle completion commit."""
    ledger = get_registered_ledger(user_prompt)
    task = (getattr(ledger, 'tasks', {}).get(f'action_{action_id}')
            if ledger is not None else None)
    context = getattr(task, 'context', None)
    if not isinstance(context, dict):
        context = {}
    resolved = resolve_receipt(user_prompt, json_obj.get('evidence'))
    # A buffer receipt names the participant that holds it; credit exactly
    # that participant, never one inferred from the group log.
    receipt_agent = resolved[3] if resolved else None
    # A step closed on its tool's own finish-without refusal is done, not
    # done well: the tool's work never happened.  Both learners hear it as
    # not a success -- the bridge in its own vocabulary ('success' /
    # 'failure', WorldModelBridge._validated_training_signal).  Review of
    # a0c9ee91: every settled create_ad step sent the "Insufficient Spark"
    # refusal to the world model as outcome 'success'.
    succeeded = not receipt_finishes_without(resolved)
    # CREATE and REUSE already declare these two assistant identities when
    # instrumenting their real GroupChat participant.  Award only wrappers
    # that are live for this session; a verifier verdict remains insufficient.
    try:
        from integrations.agent_lightning import record_verified_outcome_for_agents
        outcome_context = {
            'user_prompt': user_prompt,
            'action_id': action_id,
            'evidence': json_obj['evidence'],
        }
        group_chat = get_registered_groupchat(user_prompt)
        credited = record_verified_outcome_for_agents(
            [receipt_agent] if receipt_agent is not None
            else getattr(group_chat, 'agents', None),
            succeeded, outcome_context)
        if not credited:
            # A False here is NOT "the reward was recorded".  It means no live
            # wrapper owned this chat, which happens whenever Agent Lightning
            # is off (the code default) or the session's wrapper has gone.
            # Phase 3 of the recovery plan requires that we say so rather than
            # let the caller read silence as learning.
            from integrations.agent_lightning.config import is_enabled
            if is_enabled():
                logger.warning(
                    'Verified outcome for action %s in %s was NOT credited: '
                    'Agent Lightning is enabled but no instrumented wrapper '
                    'owns this GroupChat', action_id, user_prompt)
            else:
                logger.debug(
                    'Verified outcome for action %s in %s not credited: '
                    'Agent Lightning is disabled', action_id, user_prompt)
    except Exception:
        logger.exception('Unable to record verified Agent Lightning outcome')
    # Promote the already-persisted action/result pair through the one world
    # model bridge only after this exact receipt committed COMPLETED.  The
    # bridge independently checks the verification envelope, so no dispatcher
    # or worker can bypass the lifecycle by self-attesting success.
    try:
        evidence = json_obj['evidence']
        if resolved is None:
            raise ValueError('receipt not readable')
        receipt = resolved[2]
        user_id, prompt_id = _extract_ownership_from_prompt(user_prompt)
        from integrations.agent_engine.world_model_bridge import (
            get_world_model_bridge,
        )
        get_world_model_bridge().record_interaction(
            user_id=user_id,
            prompt_id=prompt_id or user_prompt,
            prompt=str(getattr(task, 'description', '') or
                       f'Complete action {action_id}'),
            response=receipt_result_text(resolved),
            model_id=str(receipt.get('name') or 'verified-agent'),
            goal_id=(context.get('goal_id') or context.get('parent_task_id')),
            verification={
                'verified': True,
                'source': 'status_verifier',
                'outcome': 'success' if succeeded else 'failure',
                'action_id': action_id,
                'evidence': evidence,
            },
            # The raw chat path already owns history and user-sensor writes.
            # This call promotes that result; it must not duplicate either.
            persist_conversation=False,
            ingest_user_utterance=False,
        )
    except Exception:
        logger.exception('Unable to record verified world-model outcome')


def _flow_has_action(user_prompt: str, action_id: int) -> bool:
    """Whether this session's flow has an action with that id.

    The registered ledger holds one ``action_<id>`` task per action
    (add_actions_to_ledger, for CREATE and REUSE alike), and a completion is
    only ever recorded against it (_record_verifier_evidence), so the flow a
    completion is judged in always has one.
    """
    return f'action_{action_id}' in (
        getattr(get_registered_ledger(user_prompt), 'tasks', None) or {})


def claimed_action_int(claimed_action_id) -> Optional[int]:
    """The action id a verdict names, as an int; None when it names none an
    int can hold: missing, words ('action_1'), 'inf', '1e999', 'nan'.

    The one parse of a verdict's action_id, for settled_action_id and
    verdict_names_another_action.  int(float(x)) raised OverflowError on
    'inf' and '1e999' out of both (task #168, review of 1ca1fbaa5)."""
    try:
        return int(float(claimed_action_id))
    except (TypeError, ValueError, OverflowError):
        return None


def verdict_names_another_action(user_prompt: str, action_id,
                                 claimed_action_id):
    """The other action of this flow a verdict names, or None.

    A verdict completes only the action it names (the rule and its live
    cases are on commit_verified_action_completion, which asks this).  None
    when the verdict names no id, names the posted action, names an id the
    flow does not have, or names something no int can hold ('inf',
    '1e999', 'nan': a number the verifier cannot have meant as an action).
    One answer for both readers: the gate that refuses the completion and
    reuse's walk, which asks the verifier again instead of ending the turn
    on the refusal.
    """
    claimed = claimed_action_int(claimed_action_id)
    try:
        posted = int(action_id)
    except (TypeError, ValueError, OverflowError):
        return None
    if claimed is None:
        return None
    if claimed != posted and _flow_has_action(user_prompt, claimed):
        return claimed
    return None


def commit_verified_action_completion(user_prompt: str, action_id: int,
                                      evidence: dict,
                                      reason: str = 'verified complete',
                                      claimed_action_id=None, *,
                                      request_id=None, is_ask_step=None,
                                      answered_in_writing=None,
                                      steers_spent=False) -> bool:
    """Commit one evidence-backed successful action through the canonical FSM.

    CREATE and REUSE use different non-deterministic conversations, but a
    successful action has one deterministic boundary: it must already be in
    ``STATUS_VERIFICATION_REQUESTED`` and cite a receipt from that action's
    current dispatch window.  Keeping the state write, durable ledger evidence,
    Agent Lightning reward, and world-model promotion together prevents a
    caller from advancing the pointer while silently skipping the flywheel.

    ``claimed_action_id`` is the action_id the verdict itself names, when it
    names one.  A verdict completes only the action it names: live 2026-09-27
    (REUSE daemon_goal_..._b18bba6f, 17:35:28) a StatusVerifier verdict for
    action_id 2 -- "System health check completed successfully" -- completed
    action 4.  That is a verdict about ANOTHER ACTION OF THE FLOW.  An id the
    flow does not have names no action, so it cannot be a stale verdict for
    one; it is a wrong number, and live 2026-10-06 the 4B verifier wrote 2, 4
    and 6 on the verdicts of agent 54, whose recipe has ONE action (18
    refusal lines in the two retained logs).
    settled_action_id still decides which action a verdict is ABOUT (its
    recipe, its log line); this decides only whether it may COMPLETE one.  A
    verdict that names no action_id, or one the flow does not have, is not
    contradicting anything.
    """
    _other = verdict_names_another_action(user_prompt, action_id,
                                          claimed_action_id)
    if _other is not None:
        logger.warning(
            "Refusing completion of action %s in %s: the verdict names "
            "action %s", action_id, user_prompt, _other)
        return False
    if get_action_state(user_prompt, action_id) != \
            ActionState.STATUS_VERIFICATION_REQUESTED:
        logger.warning(
            "Refusing verified completion for action %s in %s from state %s",
            action_id, user_prompt,
            get_action_state(user_prompt, action_id).value)
        return False

    verdict = {
        'status': 'completed',
        'action_id': action_id,
        'evidence': evidence,
    }
    if not _verifier_completion_has_conversation_evidence(
            user_prompt, action_id, verdict,
            request_id=request_id, is_ask_step=is_ask_step,
            answered_in_writing=answered_in_writing,
            steers_spent=steers_spent):
        logger.warning(
            "Refusing ungrounded completed verdict for action %s in %s",
            action_id, user_prompt)
        return False
    if not validate_state_transition(
            user_prompt, action_id, ActionState.COMPLETED):
        return False
    _resolved = resolve_receipt(user_prompt, evidence)
    _is_reply = evidence.get('kind') == 'user_reply'
    # The proof must be durable before a completion can release dependents or
    # feed any learning system. A retry deduplicates the same receipt hash.
    if not _record_verifier_evidence(user_prompt, action_id, verdict):
        return False
    # A reply's receipt is the seed (pipeline text plus the person's words
    # plus the steps); the step's RESULT is the person's words alone.  A
    # send's receipt is the tool's "Message sent ..."; the RESULT is the
    # words it delivered (receipt_result_text).
    _result = (str(evidence.get('reply') or '') if _is_reply
               else receipt_result_text(_resolved))
    if not safe_set_state(
            user_prompt, action_id, ActionState.COMPLETED, reason,
            result=_result):
        return False

    if _is_reply:
        # The person's words are nobody's success: never promoted to the
        # bridge as the agent's output, no Agent Lightning credit (hartos-f9's
        # review, change 4; the raw chat path already owns history and
        # consented writes).  The answer is recorded the way CREATE records
        # it, and that one record closes the ask it answers (same save).
        # It lands after the COMPLETED write and cannot undo it, so a refusal
        # is said at error: the step's answer is then not on its record
        # (recorded_answer_requests) though it took one, and the ask stays
        # open.
        # CREATE's receipt IS a recorded answer (recorded_reply_evidence:
        # the create loop recorded it, with its request, on the held step's
        # resume), so recording it again only added a second entry without
        # its request (rv_f6b3's finding 2 on f6b37ae14).  REUSE records with
        # no request (here and reuse_recipe's ask-only step), so a REUSE
        # reply never matches a request-carrying record and is recorded as
        # before.
        _rid = str(evidence.get('request_id') or '')
        _already = bool(_rid) and (str(evidence.get('reply') or ''), _rid) in (
            recorded_answer_requests(user_prompt, action_id, evidence.get('flow')))
        if not _already and not record_user_answer(
                user_prompt, action_id, evidence.get('reply'), evidence.get('flow')):
            logger.error("[REUSE-WAIT] action %s in %s completed on the person's "
                         "reply but the answer record (and the ask's close) "
                         "was refused", action_id, user_prompt)
    else:
        # Learning follows both durable evidence and the successful canonical
        # state write. Never credit a receipt which failed either boundary.
        _promote_verified_outcome(user_prompt, action_id, verdict)
    retry_tracker.reset_count(user_prompt, action_id)
    return True


def lifecycle_hook_process_verifier_response(user_prompt: str, json_obj: dict,
                                             user_tasks, flow=None) -> dict:
    """4-6. Process verifier response: completed/pending/error.

    ``flow`` is the flow CREATE is running (create_recipe.get_current_flow),
    so a recorded answer stands as a step's receipt only in its own flow
    (recorded_reply_evidence); None leaves the person's answers out."""
    # isinstance before the membership test: helper.retrieve_json returns
    # json.loads(repair_json(...)), and repair_json turns model prose into a
    # LIST as readily as a dict.  On a list `'status' not in json_obj` is an
    # ELEMENT test, so a list containing the string 'status' passed this guard
    # and `json_obj['status']` below raised
    # "TypeError: list indices must be integers or slices, not str" —
    # measured on central 2026-09-02 12:43:29Z, the first goal turn after the
    # LLM was repaired, delivered to the user as "I couldn't finish that".
    # Same idiom already used for this value at create_recipe.py:2392 and 4921.
    if not isinstance(json_obj, dict) or 'status' not in json_obj:
        return {'action': 'allow', 'message': None}

    if hasattr(user_tasks, 'get') and not hasattr(user_tasks, 'current_action'):
        current_tasks = user_tasks.get(user_prompt)
        if not current_tasks:
            return {'action': 'allow', 'message': None}
        current_action_id = current_tasks.current_action
    elif hasattr(user_tasks, 'current_action'):
        current_action_id = user_tasks.current_action
    else:
        return {'action': 'allow', 'message': None}

    # A pending or error verdict on a step whose own tool said it may finish
    # without its result is completed, citing that refusal.
    json_obj = verdict_the_tool_settles(user_prompt, current_action_id, json_obj)
    status = json_obj['status'].lower()
    current_state = get_action_state(user_prompt, current_action_id)

    # A completed verdict IS the verification, so an action still IN_PROGRESS
    # when it arrives is moved to STATUS_VERIFICATION_REQUESTED and judged
    # here.  CREATE routes the Assistant's turn to the verifier without an
    # "@StatusVerifier" mention (state_transition's after-Assistant branch), so
    # the state never moved and this hook answered 'allow'; the TERMINATE that
    # follows every verdict then walked the action through COMPLETED with no
    # receipt (live 2026-09-27 14:26:19, daemon_255bd83f action 1).
    if (status in ('completed', 'success')
            and current_state == ActionState.IN_PROGRESS
            and safe_set_state(
                user_prompt, current_action_id,
                ActionState.STATUS_VERIFICATION_REQUESTED,
                "hook tracking lifecycle_hook_process_verifier_response: "
                "verdict arrived")):
        current_state = ActionState.STATUS_VERIFICATION_REQUESTED

    # Must be in STATUS_VERIFICATION_REQUESTED to process verifier response
    if current_state != ActionState.STATUS_VERIFICATION_REQUESTED:
        return {'action': 'allow', 'message': None}

    if status in ('completed', 'success'):
        # The citation is the verifier model's to get right, and a small
        # model's to get wrong; the receipt is the pipeline's to find.  A
        # citation the gate accepts is used as cited, so a model that does
        # count the transcript is unchanged.  The verdict still has to name
        # THIS action (claimed_action_id below).
        evidence = json_obj.get('evidence')
        # CREATE's own budget, the counter below: on the last verdict it
        # allows, an "or" choice's empty result counts even when the other
        # tool was never called (choice_member_came_back_empty).
        spent = retry_tracker.spent(user_prompt, current_action_id)
        if not _verifier_completion_has_conversation_evidence(
                user_prompt, current_action_id, json_obj, steers_spent=spent):
            evidence = derive_completion_evidence(
                user_prompt, current_action_id,
                steers_spent=spent, flow=flow) or evidence
        if not commit_verified_action_completion(
                user_prompt, current_action_id, evidence,
                "hook tracking lifecycle_hook_process_verifier_response",
                claimed_action_id=json_obj.get('action_id'),
                steers_spent=spent):
            # Bounded, on the same per-action counter a 'pending' verdict
            # uses: an unverifiable claim is not a completion, and repeating
            # it must not loop.  After the bound the action is recorded
            # GAVE_UP -- an honest, retryable failure, never COMPLETED.
            if retry_tracker.increment_pending(user_prompt, current_action_id):
                retry_tracker.reset_count(user_prompt, current_action_id)
                force_state_through_valid_path(
                    user_prompt, current_action_id, ActionState.GAVE_UP,
                    "completion claimed without a verifiable receipt")
                return {
                    'action': 'gave_up',
                    'message': (
                        f"Action {current_action_id} could not be verified: "
                        "no completed verdict for it cited a real result.")
                }
            return {
                'action': 'force_completion',
                'message': (
                    f"Action {current_action_id} is not complete yet: the "
                    f"StatusVerifier must report action_id {current_action_id} "
                    "and cite an earlier tool receipt that did this action's "
                    "work (not a note saved to memory, not a failed call) or a "
                    "user-visible result from this conversation.  If this "
                    "action asked the person something and waits for their "
                    "answer, report status pending: a question is not the "
                    "action done.")
            }
        # Automatically request fallback after completion
        return {
            'action': 'force_fallback',
            'message': f"Action {current_action_id} fallback: ask user what actions should be taken if current actions fail in the future after you get the response from user give the conversation to StatusVerifier agent"
        }

    elif status == 'pending':
        # SAFETY NET: Check if pending count exceeded (prevents infinite retry loops)
        if retry_tracker.increment_pending(user_prompt, current_action_id):
            # Force transition to ERROR if pending too many times
            logger.error(f"[SAFETY NET] Action {current_action_id} exceeded max pending retries - forcing ERROR state")
            status = 'error'  # Override to error
            json_obj['message'] = f"Action failed after {retry_tracker.MAX_PENDING_RETRIES} retry attempts. Original message: {json_obj.get('message', 'No details')}"
            # Fall through to error handling below

        if status == 'pending':  # Still pending (not overridden)
            if validate_state_transition(user_prompt, current_action_id, ActionState.PENDING):
                # The step waits for its person while its ask is open (owner
                # 2026-12-04); otherwise its agent goes on with it.
                try:
                    needs_user = step_open_ask(user_prompt, current_action_id) is not None
                except Exception:
                    logger.warning(
                        "[OPEN-QUESTION] action %s in %s: the open-ask check "
                        "failed; the step goes back to its agent",
                        current_action_id, user_prompt, exc_info=True)
                    needs_user = False
                if needs_user:
                    mark_action_waiting_for_user(
                        user_prompt, current_action_id,
                        json_obj.get('message') or 'Waiting for user input')
                else:
                    safe_set_state(user_prompt, current_action_id, ActionState.PENDING,"hook tracking lifecycle_hook_process_verifier_response")
                return {
                    'action': 'force_completion',
                    'message': (
                        (json_obj.get('message') or f'Action {current_action_id} needs user input')
                        if needs_user else
                        f"Complete pending steps for action {current_action_id} and ask @StatusVerifier to verify completion"
                    )
                }

    if status == 'error':  # Separated to allow fall-through from pending override
        # Reset retry counter on error (will start fresh if retried)
        retry_tracker.reset_count(user_prompt, current_action_id)
        if validate_state_transition(user_prompt, current_action_id, ActionState.ERROR):
            safe_set_state(user_prompt, current_action_id, ActionState.ERROR,"hook tracking lifecycle_hook_process_verifier_response")
            # FIX: Automatically request fallback for failed actions (like completed actions)
            # This allows ERROR to progress toward TERMINATED instead of getting stuck
            return {
                'action': 'force_fallback',
                'message': f"Action {current_action_id} failed: {json_obj.get('message', 'Unknown error')}. Please provide fallback actions for future failures of this type, then we'll create the recipe and move forward."
            }

    return {'action': 'allow', 'message': None}


def lifecycle_hook_track_fallback_request(user_prompt: str, user_tasks, group_chat) -> bool:
    """7. Track when fallback is requested to user"""
    if hasattr(user_tasks, 'get'):
        current_tasks = user_tasks.get(user_prompt)
        if not current_tasks:
            return False
        current_action_id = current_tasks.current_action
    elif hasattr(user_tasks, 'current_action'):
        current_action_id = user_tasks.current_action
    else:
        return False

    # When fallback is requested, move to FALLBACK_REQUESTED
    if (group_chat.messages and
        'fallback' in group_chat.messages[-1]['content'].lower() and
        'ask user' in group_chat.messages[-1]['content'].lower()):

        if validate_state_transition(user_prompt, current_action_id, ActionState.FALLBACK_REQUESTED):
            safe_set_state(user_prompt, current_action_id, ActionState.FALLBACK_REQUESTED,"hook tracking lifecycle_hook_track_fallback_request")
            return True

    return False


def lifecycle_hook_track_user_fallback(user_prompt: str, user_tasks, group_chat) -> bool:
    """8. Track when fallback is received from user"""
    if hasattr(user_tasks, 'get'):
        current_tasks = user_tasks.get(user_prompt)
        if not current_tasks:
            return False
        current_action_id = current_tasks.current_action
    elif hasattr(user_tasks, 'current_action'):
        current_action_id = user_tasks.current_action
    else:
        return False

    current_state = get_action_state(user_prompt, current_action_id)

    # When user responds to fallback request
    if (current_state == ActionState.FALLBACK_REQUESTED and
        group_chat.messages and
        group_chat.messages[-1]['name'] == 'UserProxy'):

        if validate_state_transition(user_prompt, current_action_id, ActionState.FALLBACK_RECEIVED):
            safe_set_state(user_prompt, current_action_id, ActionState.FALLBACK_RECEIVED,"hook tracking lifecycle_hook_track_user_fallback")
            return True

    return False


def lifecycle_hook_track_recipe_request(user_prompt: str, user_tasks, group_chat) -> bool:
    """9. Track when recipe creation is requested"""
    if hasattr(user_tasks, 'get'):
        current_tasks = user_tasks.get(user_prompt)
        if not current_tasks:
            return False
        current_action_id = current_tasks.current_action
    elif hasattr(user_tasks, 'current_action'):
        current_action_id = user_tasks.current_action
    else:
        return False

    # When recipe creation is requested
    if (group_chat.messages and
        is_recipe_creation_request(group_chat.messages[-1].get('content'))):

        if validate_state_transition(user_prompt, current_action_id, ActionState.RECIPE_REQUESTED):
            safe_set_state(user_prompt, current_action_id, ActionState.RECIPE_REQUESTED,"hook tracking lifecycle_hook_track_recipe_request")
            return True

    return False


def lifecycle_hook_track_recipe_completion(user_prompt: str, json_obj: dict, user_tasks) -> dict:
    """10. Track when recipe is received and saved"""

    # Same list-vs-dict guard as lifecycle_hook_process_verifier_response: this
    # one would raise AttributeError on .get rather than TypeError, but it is
    # fed by the same retrieve_json call sites.
    if (not isinstance(json_obj, dict) or 'status' not in json_obj
            or json_obj.get('status', '').lower() != 'done'):
        return {'action': 'allow', 'message': None}

    if hasattr(user_tasks, 'get') and not hasattr(user_tasks, 'current_action'):
        current_tasks = user_tasks.get(user_prompt)
        if not current_tasks:
            return {'action': 'allow', 'message': None}
        current_action_id = current_tasks.current_action
    elif hasattr(user_tasks, 'current_action'):
        current_action_id = user_tasks.current_action
    else:
        return {'action': 'allow', 'message': None}

    current_state = get_action_state(user_prompt, current_action_id)

    if current_state == ActionState.RECIPE_REQUESTED:
        if validate_state_transition(user_prompt, current_action_id, ActionState.RECIPE_RECEIVED):
            safe_set_state(user_prompt, current_action_id, ActionState.RECIPE_RECEIVED,"hook tracking lifecycle_hook_track_recipe_completion")
            return {
                'action': 'save_recipe_and_terminate',
                'message': f"Recipe received for action {current_action_id}. Save and proceed to termination."
            }

    return {'action': 'allow', 'message': None}


# "Execute Action N:" is how CREATE posts an action, while REUSE uses
# "Perform this action -> Action #N:".  Both are projections of the same
# lifecycle dispatch and therefore share this parser.  CREATE also emits
# "Properly Execute Action N:" and retry posts prefixed with "[retry:<tag>]".
# Only a LEADING marker is a dispatch: the
# [EXECUTE-PENDING] dispatch appends the user's text after its own marker, and
# that text can quote an earlier one ("... ,Latest User message: Properly
# Execute Action 6: ...", the Failure=True retry text), so a marker later in a
# message says nothing about which action it posts.  Colon-delimited, so
# action 2 never matches action 20.  Every producer therefore puts its marker
# FIRST, including reuse_recipe._reuse_seed_message (action 1: dispatch, then
# the user's words); a seed built user-words-first was invisible here and no
# REUSE action 1 could commit (2026-09-25).
_DISPATCH_MARKER = re.compile(
    r'\s*(?:'
    r'(?:\[retry:[^\]]*\]\s*)?(?:Properly\s+)?Execute Action '
    r'|Perform this action -> Action #'
    r')(?P<action_id>\d+):')


def dispatch_action_id(content) -> Optional[int]:
    """The action a message dispatches, or None when it is not a dispatch."""
    if not isinstance(content, str):
        return None
    m = _DISPATCH_MARKER.match(content)
    return int(m.group('action_id')) if m else None


# A dispatch marker opening a turn that hartos.helper's ROLE-ORDER-GUARD joined
# behind another user turn: the join is a blank line, so the order no longer
# leads the merged message and _DISPATCH_MARKER cannot see it.
_JOINED_DISPATCH_MARKER = re.compile(r'\n\n' + _DISPATCH_MARKER.pattern)


def latest_dispatch(messages, before=None, user_turns_only=False,
                    joined=False) -> Optional[dict]:
    """The newest dispatch in ``messages[:before]`` (all of them when
    ``before`` is None), or None when there is none.

    The one walk for "which order is on the floor": latest_dispatch_before
    reads its action id, and core.llm_outbound_logger keeps it out of every
    trim.  Seeded messages (``_from_shared``) do not count: an earlier run's
    marker in the shared history says nothing about which action this run is
    on.  ``user_turns_only``: an order reaches a seat as a role='user' turn, so
    in the Assistant's own seat a reply of its own that opens by repeating one
    is not taken for it.  In the other seats every agent's text arrives as a
    user turn, so there such an echo still passes (task #270).
    ``joined``: also a message the ROLE-ORDER-GUARD built by joining an order
    on behind another user turn.  The wire trim reads bodies after that join:
    live 2026-11-01 (agent 54, rid msg_1793520815330_r11p3) a verdict and the
    step-2 order were one message, the trim dropped it, and action 2 re-ran
    its tools 12 times.  The group chat itself holds no joined messages, so
    latest_dispatch_before leaves this off.
    """
    try:
        earlier = messages[:before]
    except Exception:
        logger.warning("latest_dispatch: cannot slice messages at %r",
                       before, exc_info=True)
        return None
    for m in reversed(earlier):
        if not isinstance(m, dict) or m.get('_from_shared'):
            continue
        if user_turns_only and m.get('role') != 'user':
            continue
        content = m.get('content')
        if dispatch_action_id(content) is not None or (
                joined and isinstance(content, str)
                and _JOINED_DISPATCH_MARKER.search(content)):
            return m
    return None


def latest_dispatch_index(messages, action_id) -> Optional[int]:
    """The index of ``action_id``'s latest dispatch marker in ``messages``
    (dispatch_action_id, the one parser), or None.  The one copy: REUSE's
    receipt finder and ask readers read it through
    reuse_recipe._reuse_latest_dispatch_index, and committed_answer_words
    holds a receipt to it."""
    for idx in range(len(messages or ()) - 1, -1, -1):
        m = messages[idx]
        if isinstance(m, dict) and dispatch_action_id(m.get('content')) == action_id:
            return idx
    return None


def latest_dispatch_before(messages, index) -> Optional[int]:
    """The action id of the latest dispatch posted before ``messages[index]``,
    or None when none precedes it (latest_dispatch, read for its id)."""
    m = latest_dispatch(messages, before=index)
    return dispatch_action_id(m.get('content')) if m is not None else None


def credited_early_send(user_prompt, messages, index, call_id, body, action_id, *,
                        request_id=None, is_ask_step=None,
                        answered_in_writing=None) -> bool:
    """Whether the send result at ``messages[index]`` -- delivered BEFORE
    ``action_id``'s dispatch, while the step before it was running -- is that
    action's own output, so it counts as its receipt once.

    Live 19 Nov 2026 00:40-00:45 IST (local 4B, cafe and email agents): the
    model sent step N's message while step N-1 ran, N's watermark excluded it,
    FABRICATED-COMPLETE re-steered N and the person got the message twice.  The
    commit check (_verifier_completion_has_conversation_evidence) refused it
    too, so ONE rule is read by the REUSE gate (_reuse_fabricated_tools), its
    receipt finder (_reuse_completion_evidence) and that check.

    All must hold (agreed with hartos-43, 19 Nov 00:52-01:10 IST):
      * ``request_id`` is given and the send's own result went out in that
        request (_receipt_request): this turn.  CREATE passes none and so
        credits nothing.
      * it is a delivered send that did not ask (delivered_text, send_is_ask):
        output sends only.  An early QUESTION is left to the ask readers.
      * the step before is found by POSITION: the dispatch latest before the
        send names some action M, and every dispatch between the send and
        ``action_id``'s next dispatch is M's (a re-steer of M keeps it M's).
        Never ``action_id - 1``: held steps, re-steers and dependency order
        break the numbering.
      * ``action_id`` names the send tool and M does not: M naming it takes
        its own send, and so does an M naming no tool unless REUSE would
        finish M without this send (rv_6d6e MF1; rv_357d N1).  That is
        ``answered_in_writing(messages[:n], index)``, n being ``action_id``'s
        dispatch and ``index`` the send: REUSE's own reader of a no-tool
        step's written answer
        (_reuse_written_answer, bounded at M's latest dispatch, plus
        is_written_answer), so a note riding a tool call or an earlier
        turn's answer never counts (rv_cc80 F1).  ``is_ask_step(M)`` is
        False: an ask step's send is its ask.  The caller passes both checks
        (REUSE's rules live in reuse_recipe, which this module does not
        import); without ``answered_in_writing`` a no-tool M keeps its send.
    A send lies in exactly one gap before one dispatch, so it is credited to
    at most one action."""
    if not request_id or not callable(is_ask_step):
        return False
    try:
        if not isinstance(messages, list) or not (0 <= int(index) < len(messages)):
            return False
        index = int(index)
        if tool_call_names([messages]).get(call_id) != SEND_TOOL:
            return False
        if _receipt_request(body) != str(request_id):
            return False
        if delivered_text(messages, call_id, body) is None or send_is_ask(messages, call_id):
            return False
        before = latest_dispatch_before(messages, index + 1)
        if before is None or before == int(action_id):
            return False
        reached = None               # index of action_id's dispatch
        for at in range(index + 1, len(messages)):
            m = messages[at]
            if not isinstance(m, dict) or m.get('_from_shared'):
                continue  # latest_dispatch's own rule for what is a dispatch
            aid = dispatch_action_id(m.get('content'))
            if aid is None:
                continue
            if aid == int(action_id):
                reached = at
                break
            if aid != before:
                return False
        if reached is None:
            return False
        if SEND_TOOL not in _tools_this_action_names(user_prompt, int(action_id))[1]:
            return False
        # The send is M's own receipt when M names the send, AND when M names
        # no tool and REUSE would not finish M without it: REUSE finishes a
        # no-tool step by its written answer, else by the send that delivered
        # its output (_reuse_completion_evidence), so crediting that send to N
        # too completed both steps while N's own output never went out
        # (rv_6d6e MF1).  An M REUSE finishes by its written answer does not
        # need the send, which stays N's (rv_357d N1: refusing there re-sent
        # N's message).  The written answer is REUSE's own reading, in M's
        # window up to N's dispatch: not CREATE's finder, which took a note
        # riding the send call, or M's answer from an earlier turn (rv_cc80
        # F1: one greeting then finished both steps).
        before_tools = _tools_this_action_names(user_prompt, before)[1]
        if SEND_TOOL in before_tools:
            return False
        if not before_tools and not (
                callable(answered_in_writing)
                and answered_in_writing(messages[:reached], index)):
            return False
        return not is_ask_step(before)
    except Exception as err:
        logger.warning(f"credited_early_send: unreadable ({err!r}); no credit")
        return False


def stale_for_unstarted_action(messages, index, user_prompt,
                               action_id) -> Optional[int]:
    """The action ``messages[index]`` belongs to, returned only when it is a
    message left over for an action that has NOT started; otherwise None, and
    callers keep their old behaviour.

    Both conditions must hold: the current action is still ASSIGNED, and the
    latest dispatch before the message names another action.  Measured on
    central 2026-09-13 (#101): after [ADVANCE] N->N+1 the old verdict and
    TERMINATE stay the last messages, and the termination hook and the create
    loop's verdict pickup credited them to N+1 before it ran, so every executed
    action was followed by a phantom completion of the next.  The state
    condition matters as much as the marker: a started action's own rounds
    (a recipe request, a fallback request, a claim rejection, a "continue"
    nudge) carry no dispatch marker of their own, and reading only markers
    handed them to the previous action (#101 review, 2026-09-14).
    """
    try:
        aid = int(action_id)
    except (TypeError, ValueError):
        logger.warning("stale check: action_id %r is not an int; treating the "
                       "message as the current action's", action_id)
        return None
    if get_action_state(user_prompt, aid) != ActionState.ASSIGNED:
        return None
    owner = latest_dispatch_before(messages, index)
    if owner is not None and owner != aid:
        return owner
    return None


def settled_action_id(claimed_action_id, current_action_id) -> int:
    """The action a verdict settles: the one the pipeline posted.

    The model's action_id is advisory.  A verdict for the action on the floor
    that names another id (a mistyped number, a future id, an id copied from
    an earlier verdict) still answers the posted action, so it settles that
    one, and the mismatch is logged as a hallucination signal.  This is the
    one home of the rule: reuse's _advance_or_steer, the create loop's verdict
    pickup and create's state_transition all call it.  Before it,
    state_transition trusted the claimed id, so a verdict naming action 3
    while action 2 ran force-completed action 3 before it was posted, and one
    naming action 1 rewrote action 1's text (both reproduced by
    tests/unit/test_create_loop_end_to_end.py).

    A verdict left over for an action that has not started is not this case;
    stale_for_unstarted_action refuses that one first.
    """
    try:
        current = int(current_action_id)
    except (TypeError, ValueError):
        logger.warning("settled_action_id: the posted action %r is not an int; "
                       "leaving it as it is", current_action_id)
        return current_action_id
    claimed = claimed_action_int(claimed_action_id)
    if claimed is None:
        return current
    if claimed != current:
        logger.warning(
            "[HALLUCINATION?] LLM claims action_id=%s but pipeline has %s",
            claimed, current)
    return current


def lifecycle_hook_track_termination(user_prompt: str, user_tasks, group_chat) -> bool:
    """11. Track when action is terminated and passed to chat instructor"""
    if hasattr(user_tasks, 'get'):
        current_tasks = user_tasks.get(user_prompt)
        if not current_tasks:
            return False
        current_action_id = current_tasks.current_action
    elif hasattr(user_tasks, 'current_action'):
        current_action_id = user_tasks.current_action
    else:
        return False

    # When TERMINATE is issued
    if (group_chat.messages and
        group_chat.messages[-1]['content'] == 'TERMINATE'):

        # A TERMINATE left over from the previous action is not this one's
        # (#101): after an advance it is still the last message, and the new
        # action has not started yet.
        _owner = stale_for_unstarted_action(
            group_chat.messages, -1, user_prompt, current_action_id)
        if _owner is not None:
            logger.info(
                "[STALE-TERMINATE] the last TERMINATE belongs to action %s; "
                "not terminating action %s, which has not started",
                _owner, current_action_id)
            return False

        # A TERMINATE closes an action; it never CERTIFIES one.  ChatInstructor
        # answers every verdict with TERMINATE (its default_auto_reply), so
        # this hook -- which runs at the top of each create-loop lap, BEFORE
        # the verdict pickup -- used to walk an unverified action
        # (ASSIGNED/IN_PROGRESS/STATUS_VERIFICATION_REQUESTED/PENDING)
        # through COMPLETED to TERMINATED with no receipt.  That write is the
        # fabricated "[TARGET] Action 1: status_verification_requested ->
        # completed (auto-path: hook tracking lifecycle_hook_track_termination)"
        # of live 2026-09-27 14:26:20 (CREATE daemon_255bd83f): two
        # execute_coding_task actions COMPLETED with zero coding runs.
        #
        # So such an action is left open here, for the verdict pickup and its
        # canonical gate (commit_verified_action_completion) to complete or
        # refuse -- bounded there, ending GAVE_UP rather than looping.  The
        # 2026-06-13 'assigned -> terminated' stall this path once escaped is
        # bounded by that gate and by [EXECUTE-PENDING]'s three attempts.
        # Verified (COMPLETED / RECIPE_RECEIVED) and recovery-edge
        # terminations are unchanged.
        if force_state_through_valid_path(
                user_prompt, current_action_id, ActionState.TERMINATED,
                "hook tracking lifecycle_hook_track_termination",
                through_completed=False):
            return True

    return False


# lifecycle_hook_publish_narration was removed: it published a second
# JSON format ({"type": "narration", ...}) to the same Crossbar topic
# that publish_intermediate_thoughts_to_user / publish_agent_thought
# use for agent-to-agent thinking bubbles. Two publishers emitting
# two shapes to one topic is shadow code — the thinking-prompts
# publisher in create_recipe is the single canonical path. Call that
# from new callers instead of resurrecting this hook.


def lifecycle_hook_can_increment_action(user_prompt: str, user_tasks) -> dict:
    """12. Check if we can increment to next action"""
    if hasattr(user_tasks, 'get') and not hasattr(user_tasks, 'current_action'):
        current_tasks = user_tasks.get(user_prompt)
        if not current_tasks:
            return {'action': 'allow', 'message': None}
        current_action_id = current_tasks.current_action
    elif hasattr(user_tasks, 'current_action'):
        current_action_id = user_tasks.current_action
    else:
        return {'action': 'allow', 'message': None}

    current_state = get_action_state(user_prompt, current_action_id)

    if current_state != ActionState.TERMINATED:
        return {
            'action': 'block',
            'message': f"Cannot increment to next action. Action {current_action_id} must reach TERMINATED state first. Current state: {current_state.value}"
        }

    return {'action': 'allow', 'message': None}



def lifecycle_hook_check_all_actions_terminated(user_prompt: str, user_tasks) -> dict:
    """13. Check if all actions in array are exhausted and can create flow recipe"""
    if hasattr(user_tasks, 'get') and not hasattr(user_tasks, 'current_action'):
        current_tasks = user_tasks.get(user_prompt)
        if not current_tasks:
            return {'action': 'allow', 'message': None}
        total_actions = len(current_tasks.actions)
        current_action = current_tasks.current_action
    elif hasattr(user_tasks, 'current_action'):
        total_actions = len(user_tasks.actions)
        current_action = user_tasks.current_action
    else:
        return {'action': 'allow', 'message': None}

    # Check if all actions completed
    if current_action > total_actions:
        # Verify all actions reached TERMINATED state
        incomplete_actions = []
        for action_id in range(1, total_actions + 1):
            state = get_action_state(user_prompt, action_id)
            if state != ActionState.TERMINATED:
                incomplete_actions.append(f"Action {action_id}: {state.value}")

        if incomplete_actions:
            return {
                'action': 'block_flow_completion',
                'message': f"Cannot create flow recipe. Incomplete actions: {incomplete_actions}"
            }

        return {
            'action': 'create_flow_recipe',
            'message': "All actions completed. Create flow recipe for personas."
        }

    return {'action': 'continue_actions', 'message': None}


def lifecycle_hook_validate_final_agent_creation(user_prompt: str, user_tasks, prompt_id: int) -> dict:
    """16. Final validation before 'Agent created successfully'"""

    # Check 1: All actions reached TERMINATED
    if hasattr(user_tasks, 'get') and not hasattr(user_tasks, 'current_action'):
        current_tasks = user_tasks.get(user_prompt)
        if not current_tasks:
            return {'action': 'block', 'message': 'No tasks found'}
        total_actions = len(current_tasks.actions)
    elif hasattr(user_tasks, 'actions'):
        total_actions = len(user_tasks.actions)
    else:
        return {'action': 'block', 'message': 'No tasks found'}

    for action_id in range(1, total_actions + 1):
        state = get_action_state(user_prompt, action_id)
        if state != ActionState.TERMINATED:
            return {
                'action': 'block',
                'message': f"Action {action_id} not terminated. Current state: {state.value}"
            }

    # Check 2: All recipe files exist
    flow = 0  # Assuming recipe_for_persona logic
    missing_files = []

    for action_id in range(1, total_actions + 1):
        recipe_file = os.path.join(PROMPTS_DIR, f'{prompt_id}_{flow}_{action_id}.json')
        if not os.path.exists(recipe_file):
            missing_files.append(recipe_file)

    if missing_files:
        return {
            'action': 'block',
            'message': f"Missing recipe files: {missing_files}"
        }

    # Check 3: Flow recipe exists
    flow_recipe_file = os.path.join(PROMPTS_DIR, f'{prompt_id}_{flow}_recipe.json')
    if not os.path.exists(flow_recipe_file):
        return {
            'action': 'block',
            'message': f"Missing flow recipe: {flow_recipe_file}"
        }

    # Check 4: Timer tasks executed (if required)
    # This would need additional tracking based on your timer execution logic

    return {
        'action': 'allow',
        'message': "[OK] All validations passed - Agent creation ready"
    }


def debug_action_flow(user_prompt: str, action_id: int):
    """Debug specific action's flow pattern"""
    states = action_states.get(user_prompt, {})
    if action_id not in states:
        logger.info(f"Action {action_id}: Not started")
        return

    current_state = states[action_id]

    # Determine which of the 4 flows this matches
    if current_state == ActionState.TERMINATED:
        logger.info(f"[OK] Action {action_id}: COMPLETED one of the 4 flows")
    elif current_state == ActionState.ERROR:
        logger.info(f"[PROCESSING] Action {action_id}: In ERROR (Flow #2 or #3)")
    elif current_state == ActionState.PENDING:
        logger.info(f"[PROCESSING] Action {action_id}: In PENDING (Flow #3 or #4)")
    else:
        logger.info(f"[PROCESSING] Action {action_id}: In progress ({current_state.value})")


# 6. ADD validation function for the 4 specific flows:
def validate_flow_pattern(user_prompt: str, action_id: int) -> str:
    """Identify which of the 4 flows this action followed"""
    # This would need action history tracking to be fully implemented
    # For now, just return current state info
    current_state = get_action_state(user_prompt, action_id)

    if current_state == ActionState.TERMINATED:
        return "completed_flow"
    elif current_state == ActionState.ERROR:
        return "error_flow_in_progress"
    elif current_state == ActionState.PENDING:
        return "pending_flow_in_progress"
    else:
        return "flow_in_progress"


def debug_lifecycle_status(user_prompt: str):
    """Debug function to show current lifecycle status"""
    states = action_states.get(user_prompt, {})
    logger.info(f"\n[STATUS] Lifecycle Status for {user_prompt}:")
    logger.info("-" * 50)

    for action_id, state in states.items():
        terminated = "[OK] TERMINATED" if state == ActionState.TERMINATED else "[PROCESSING] IN PROGRESS"
        logger.info(f"Action {action_id}: {state.value} {terminated}")


def initialize_deterministic_actions():
    """Initialize the state machine"""
    logger.info("[TARGET] Deterministic action lifecycle initialized")
    return True


def initialize_minimal_lifecycle_hooks():
    """Alias for initialization"""
    return initialize_deterministic_actions()


# =============================================================================
# LEDGER RESTORE FUNCTIONS (reverse sync: Ledger → ActionState)
# =============================================================================

def restore_action_states_from_ledger(user_prompt: str, ledger) -> int:
    """
    Restore action_states from SmartLedger task statuses.

    This is the reverse of sync_action_state_to_ledger — when a user returns
    after cache eviction/expiry, this rebuilds the in-memory action_states
    from the persisted SmartLedger.

    Args:
        user_prompt: The user_prompt key (e.g., "123_456")
        ledger: A SmartLedger instance with tasks loaded from Redis/JSON

    Returns:
        int: Number of action states restored
    """
    try:
        LedgerTaskStatus = _get_ledger_task_status()
    except Exception:
        return 0

    # Reverse mapping: LedgerTaskStatus → ActionState
    REVERSE_MAP = {
        LedgerTaskStatus.PENDING: ActionState.ASSIGNED,
        LedgerTaskStatus.IN_PROGRESS: ActionState.IN_PROGRESS,
        LedgerTaskStatus.COMPLETED: ActionState.TERMINATED,
        LedgerTaskStatus.BLOCKED: ActionState.PENDING,
        LedgerTaskStatus.FAILED: ActionState.ERROR,
        LedgerTaskStatus.PAUSED: ActionState.FALLBACK_REQUESTED,
        LedgerTaskStatus.DELEGATED: ActionState.IN_PROGRESS,
        LedgerTaskStatus.TERMINATED: ActionState.TERMINATED,
    }

    restored = 0
    with _state_lock:
        for task_id, task in ledger.tasks.items():
            if not task_id.startswith('action_'):
                continue
            try:
                action_id = int(task_id.split('_')[1])
            except (IndexError, ValueError):
                continue

            action_state = REVERSE_MAP.get(task.status, ActionState.ASSIGNED)
            if user_prompt not in action_states:
                action_states[user_prompt] = {}
            action_states[user_prompt][action_id] = action_state
            restored += 1

    if restored > 0:
        logger.info(f"Restored {restored} action states from ledger for {user_prompt}")
    return restored


# =============================================================================
# LEDGER SYNC FUNCTIONS
# =============================================================================

def sync_action_state_to_ledger(
    user_prompt: str,
    action_id: int,
    state: ActionState,
    user_ledgers: Dict[str, Any]
) -> bool:
    """
    Sync ActionState changes to SmartLedger TaskStatus.

    This function should be called after every ActionState change to keep
    the ledger in sync. This ensures the ledger accurately reflects the
    current state of all actions.

    Args:
        user_prompt: The user_prompt key (e.g., "123_456")
        action_id: The action ID (1-based)
        state: The new ActionState
        user_ledgers: The global user_ledgers dictionary

    Returns:
        bool: True if sync was successful, False otherwise

    State Mapping (must match _auto_sync_to_ledger):
        ActionState.ASSIGNED → LedgerTaskStatus.PENDING
        ActionState.IN_PROGRESS → LedgerTaskStatus.IN_PROGRESS
        ActionState.STATUS_VERIFICATION_REQUESTED → LedgerTaskStatus.IN_PROGRESS
        ActionState.COMPLETED → LedgerTaskStatus.COMPLETED
        ActionState.PENDING → LedgerTaskStatus.BLOCKED
        ActionState.ERROR → LedgerTaskStatus.FAILED
        ActionState.FALLBACK_REQUESTED → LedgerTaskStatus.BLOCKED
        ActionState.FALLBACK_RECEIVED → LedgerTaskStatus.IN_PROGRESS
        ActionState.RECIPE_REQUESTED → LedgerTaskStatus.IN_PROGRESS
        ActionState.RECIPE_RECEIVED → LedgerTaskStatus.COMPLETED
        ActionState.TERMINATED → LedgerTaskStatus.COMPLETED
        ActionState.EXECUTING_MOTION → LedgerTaskStatus.IN_PROGRESS
        ActionState.SENSOR_CONFIRM → LedgerTaskStatus.IN_PROGRESS
        ActionState.PREVIEW_PENDING → LedgerTaskStatus.BLOCKED
        ActionState.PREVIEW_APPROVED → LedgerTaskStatus.IN_PROGRESS
    """
    if user_prompt not in user_ledgers:
        logger.debug(f"No ledger found for {user_prompt}, skipping sync")
        return False

    ledger = user_ledgers[user_prompt]
    task_id = f"action_{action_id}"

    if task_id not in ledger.tasks:
        logger.debug(f"Task {task_id} not found in ledger, skipping sync")
        return False

    try:
        LedgerTaskStatus = _get_ledger_task_status()

        # Map ActionState to LedgerTaskStatus — must match _auto_sync_to_ledger
        STATE_MAP = {
            ActionState.ASSIGNED: LedgerTaskStatus.PENDING,
            ActionState.IN_PROGRESS: LedgerTaskStatus.IN_PROGRESS,
            ActionState.STATUS_VERIFICATION_REQUESTED: LedgerTaskStatus.IN_PROGRESS,
            ActionState.COMPLETED: LedgerTaskStatus.COMPLETED,
            ActionState.PENDING: LedgerTaskStatus.BLOCKED,
            ActionState.ERROR: LedgerTaskStatus.FAILED,
            ActionState.FALLBACK_REQUESTED: LedgerTaskStatus.BLOCKED,
            ActionState.FALLBACK_RECEIVED: LedgerTaskStatus.IN_PROGRESS,
            ActionState.RECIPE_REQUESTED: LedgerTaskStatus.IN_PROGRESS,
            ActionState.RECIPE_RECEIVED: LedgerTaskStatus.COMPLETED,
            ActionState.TERMINATED: LedgerTaskStatus.COMPLETED,
            # VLM / physical action states
            ActionState.EXECUTING_MOTION: LedgerTaskStatus.IN_PROGRESS,
            ActionState.SENSOR_CONFIRM: LedgerTaskStatus.IN_PROGRESS,
            # Consent / approval
            ActionState.PREVIEW_PENDING: LedgerTaskStatus.BLOCKED,
            ActionState.PREVIEW_APPROVED: LedgerTaskStatus.IN_PROGRESS,
        }

        ledger_status = STATE_MAP.get(state)
        if ledger_status is None:
            logger.warning(f"No mapping for ActionState {state}")
            return False

        # Get current ledger status to avoid unnecessary updates
        task = ledger.tasks[task_id]
        current_ledger_status = task.status
        if current_ledger_status == ledger_status:
            return True  # Already in correct state

        # Handle transitions that need Task methods instead of raw status update:
        # PAUSED/BLOCKED → IN_PROGRESS must go through task.resume()
        if (ledger_status == LedgerTaskStatus.IN_PROGRESS
                and current_ledger_status in (LedgerTaskStatus.PAUSED, LedgerTaskStatus.BLOCKED)):
            task.resume(reason=f"Resumed via ActionState.{state.value}")
            ledger.save()
        else:
            ledger.update_task_status(
                task_id,
                ledger_status,
                reason=f"Synced from ActionState.{state.value}"
            )
        logger.debug(f"Synced {task_id}: ActionState.{state.value} → LedgerTaskStatus.{ledger_status.value}")
        return True

    except Exception as e:
        logger.error(f"Error syncing action state to ledger: {e}")
        return False


def sync_all_actions_to_ledger(user_prompt: str, user_ledgers: Dict[str, Any]) -> int:
    """
    Sync all current ActionStates to the ledger.

    Useful for bulk sync after recovery or initialization.

    Args:
        user_prompt: The user_prompt key
        user_ledgers: The global user_ledgers dictionary

    Returns:
        int: Number of actions successfully synced
    """
    if user_prompt not in action_states:
        return 0

    synced = 0
    for action_id, state in action_states[user_prompt].items():
        if sync_action_state_to_ledger(user_prompt, action_id, state, user_ledgers):
            synced += 1

    logger.info(f"Synced {synced} actions to ledger for {user_prompt}")
    return synced


def get_ledger_status_for_action(user_prompt: str, action_id: int, user_ledgers: Dict[str, Any]) -> Optional[str]:
    """
    Get the current ledger status for an action.

    Args:
        user_prompt: The user_prompt key
        action_id: The action ID
        user_ledgers: The global user_ledgers dictionary

    Returns:
        str: The current ledger status value, or None if not found
    """
    if user_prompt not in user_ledgers:
        return None

    ledger = user_ledgers[user_prompt]
    task_id = f"action_{action_id}"

    if task_id not in ledger.tasks:
        return None

    return ledger.tasks[task_id].status.value
