"""
Helper functions for creating SmartLedger instances with the recommended pattern.

This module provides convenience functions for creating ledgers using the
application's standard pattern: agent_id=prompt_id, session_id=user_id_prompt_id

Factory functions (convenience wrappers):
- create_ledger_for_user_prompt - Create ledger with standard naming
- create_ledger_with_auto_backend - Create with Redis/JSON auto-selection
- get_ledger_key - Get storage key for a user+prompt combination

Core functionality is now part of SmartLedger class:
- ledger.add_dynamic_task() - Add runtime-discovered tasks with LLM classification
- ledger.get_next_executable_task() - Get next task respecting dependencies
- ledger.get_parallel_executable_tasks() - Get parallel-ready tasks
- ledger.complete_task_and_route() - Complete and route to next
- ledger.get_awareness() - Full execution context for agents
- ledger.get_awareness_text() - Text format for prompts
- ledger.add_subtasks() - Add child tasks
- ledger.get_pending_subtasks() - Get pending children
"""

try:
    from agent_ledger import SmartLedger, Task, TaskType, TaskStatus as LedgerTaskStatus
except ImportError:
    SmartLedger = None
    Task = None
    TaskType = None
    LedgerTaskStatus = None
from typing import Optional, Any, Dict, List
import logging
import os

logger = logging.getLogger(__name__)


def create_ledger_for_user_prompt(
    user_id: int,
    prompt_id: int,
    backend: Optional[Any] = None
) -> SmartLedger:
    """
    Create a SmartLedger for a specific user and prompt using the recommended pattern.

    Pattern:
    - agent_id: prompt_id (identifies the agent/conversation)
    - session_id: user_id_prompt_id (unique session identifier)

    This matches the application's existing pattern of using f'{user_id}_{prompt_id}'
    as the key throughout the codebase.

    Args:
        user_id: User identifier
        prompt_id: Prompt/conversation identifier
        backend: Optional storage backend (Redis, MongoDB, JSON, etc.)

    Returns:
        SmartLedger instance configured for this user+prompt

    Example:
        >>> ledger = create_ledger_for_user_prompt(123, 456)
        >>> print(ledger)
        SmartLedger(456:123_456, 0 tasks, 0.0% complete)

        >>> # With Redis backend
        >>> from agent_ledger.backends import RedisBackend
        >>> redis = RedisBackend(host='localhost', port=6379)
        >>> ledger = create_ledger_for_user_prompt(123, 456, backend=redis)
    """
    return SmartLedger(
        agent_id=f"{prompt_id}",
        session_id=f"{user_id}_{prompt_id}",
        backend=backend
    )


def create_ledger_with_auto_backend(
    user_id: int,
    prompt_id: int,
    prefer_redis: bool = True
) -> SmartLedger:
    """
    Create a ledger with automatic backend selection (Redis → JSON fallback).

    Tries to use Redis for production performance, falls back to JSON if unavailable.

    Args:
        user_id: User identifier
        prompt_id: Prompt/conversation identifier
        prefer_redis: If True, try Redis first (default: True)

    Returns:
        SmartLedger with best available backend

    Example:
        >>> ledger = create_ledger_with_auto_backend(123, 456)
        # Automatically uses Redis if available, JSON otherwise
    """
    from agent_ledger.factory import create_production_ledger

    return create_production_ledger(
        agent_id=f"{prompt_id}",
        session_id=f"{user_id}_{prompt_id}",
        prefer_redis=prefer_redis
    )


def get_ledger_key(user_id: int, prompt_id: int) -> str:
    """
    Get the ledger key for a user+prompt combination.

    Useful for querying backends directly or debugging.

    Args:
        user_id: User identifier
        prompt_id: Prompt/conversation identifier

    Returns:
        Ledger key string in format: "ledger_{prompt_id}_{user_id}_{prompt_id}"

    Example:
        >>> key = get_ledger_key(123, 456)
        >>> print(key)
        'ledger_456_123_456'
    """
    agent_id = f"{prompt_id}"
    session_id = f"{user_id}_{prompt_id}"
    return f"ledger_{agent_id}_{session_id}"


# =============================================================================
# RESULTS IN THE ORDER
# =============================================================================

from core.constants import ORDER_RESULTS_LABEL  # noqa: E402  (format constant)
#: What an elided receipt is called in its pointer (core.llm_outbound_logger
#: .elided_pointer), so get_data_by_key's answer says what it holds.
_RECEIPT_KIND = 'an action result'
#: How a receipt ends when it is cut and its whole could not be kept: the
#: wire trim's own rule, never a pointer to nothing.
_PLAIN_CUT_MARK = ' ...[cut]'


def _action_ids(flow_actions):
    """The ``action_id`` of each action in ``flow_actions`` that has one."""
    ids = []
    for a in flow_actions or []:
        aid = a.get('action_id') if isinstance(a, dict) else None
        if isinstance(aid, int) and not isinstance(aid, bool):
            ids.append(aid)
    return ids


def order_dependency_ids(flow_actions, action_id):
    """The earlier actions of this flow whose receipts the order of
    ``action_id`` carries, in the order the recipe names them.

    The recipe's own ``actions_this_action_depends_on`` (written at the
    flow end, create_recipe._write_action_dependencies), read through the
    one validator of that list (helper.action_dependency_ids) with only
    EARLIER actions of this flow valid, so a later action is never a
    dependency.  When the flow names dependencies on any action, an action
    listing none ([]) is independent and gets nothing.  When the flow names
    none anywhere (CREATE writes them only at the flow end, so every CREATE
    order), when this action's list is missing, or when it keeps no valid id
    (#225: [32..36] saved for a 3-action flow), every earlier action of the
    flow is used.
    """
    from hartos.helper import action_dependency_ids
    earlier = [i for i in _action_ids(flow_actions) if i < action_id]
    if not earlier:
        earlier = list(range(1, action_id))
    if not earlier:
        return []
    named_anywhere = any(
        isinstance(a, dict) and a.get('actions_this_action_depends_on')
        for a in flow_actions or [])
    own = next((a for a in flow_actions or []
                if isinstance(a, dict) and a.get('action_id') == action_id), None)
    raw = own.get('actions_this_action_depends_on') if isinstance(own, dict) else None
    if not named_anywhere or raw is None:
        return earlier
    if raw == []:
        return []
    kept, _dropped = action_dependency_ids(raw, earlier, action_id)
    return kept or earlier


def session_seats(user_prompt):
    """The agents of the group registered for ``user_prompt``
    (lifecycle_hooks.register_groupchat_for_session, done by CREATE and
    REUSE when they build their group), or [] when none is registered."""
    try:
        from hartos.lifecycle_hooks import get_registered_groupchat
        return list(getattr(get_registered_groupchat(user_prompt), 'agents', None) or [])
    except Exception:
        return []


def _order_room(seats):
    """Tokens the order may hold, or None for a hosted model.

    The least of the turn's message room (core.llm_outbound_logger
    .turn_message_room: what one message may hold whole, the room the token
    limiter keeps the task turn to) and, for each seat that may answer the
    order, what that request's budget leaves beside the seat's own system
    prompt and tools (core.llm_outbound_logger.request_message_room: the
    wire trim's budget, computed the trim's way).  So the order never holds
    more than the trim keeps without cutting a seat's system prompt: on the
    4B, whose system prompt already fills the slot, that is 0 (hartos-91,
    12-01; measured: a 10,919-character order cut the kept system prompt
    from 13,363 to 1,650 characters).

    0 on the local model when no seat is known or the room cannot be read:
    nothing is added that the trim would pay for with a system prompt."""
    try:
        from core.llm_outbound_logger import request_message_room, turn_message_room
        from hartos.helper import get_llm_config
        config_list = get_llm_config()['config_list']
        room = turn_message_room(config_list)
        if room is None:
            return None
        rooms = []
        for seat in seats or []:
            cfg = getattr(seat, 'llm_config', None)
            if not isinstance(cfg, dict):
                continue
            seat_room = request_message_room(
                cfg.get('config_list') or config_list,
                getattr(seat, 'system_message', '') or '',
                cfg.get('tools'), cfg.get('max_tokens'))
            if seat_room is not None:
                rooms.append(seat_room)
        return min([room] + rooms) if rooms else 0
    except Exception as e:
        logger.warning(f"[ORDER-RESULTS] room unreadable, the order carries no "
                       f"results this turn: {e}")
        return 0


def order_with_results(head, tail, ledger, flow_actions, action_id, user_id=None,
                       seats=None):
    """``head`` + what the actions ``action_id`` depends on returned +
    ``tail``: the order of ``action_id``.  ``head`` + ``tail`` unchanged when
    it depends on nothing.

    Each dependency (order_dependency_ids) is one line: its id, its text and
    its RECEIPT -- the ledger task's ``result``, which
    lifecycle_hooks.commit_verified_action_completion writes for CREATE and
    REUSE alike (the raw tool output or the words a send delivered), not the
    verifier's retelling.  A dependency that did not complete is written
    with its real state ('failed', 'skipped', 'pending'...), never as a
    result to wait for.

    SIZE.  The order fits _order_room(``seats``): what the request budget
    leaves beside every seat's system prompt and tools, and no more than
    one message's room.  The receipts share what the head and the tail
    leave of it by the existing splitter
    (core.token_utils.fit_texts_to_token_budget: a short receipt keeps all
    of it, the long ones share the rest).  A cut receipt is kept whole in
    the elision store and ends with a pointer get_data_by_key reads back in
    ``user_id``'s scope; when that save fails it ends with a plain mark.
    When not even the results' lines with every receipt reduced to its
    pointer fit, the order is ``head`` + ``tail`` unchanged: the trim would
    pay for any of it with the system prompt.  For a hosted model (no
    window is read here, and its calls are never trimmed) the receipts
    together keep the memory rows' one bound, MEMORY_ITEM_MAX_CHARS,
    shared the same way.

    SECOND READER, TEMPORARY.  This walks the ledger's ``action_<id>`` tasks
    itself, beside SmartLedger.get_context_for_task, which returns the same
    ``prerequisite_results`` but cannot serve yet: every action task's
    ``prerequisites`` is empty (0 of 133 in the 40 newest desktop ledgers,
    12-01), because add_actions_to_ledger reads ``prerequisites`` and CREATE
    writes ``actions_this_action_depends_on``.  Filling ``prerequisites``
    also switches on the scheduler's prerequisite gates
    (get_next_executable_task, get_ready_tasks, the PARALLEL/SEQUENTIAL
    split), which have never run live, so it is its own change with its own
    stall tests.  When that mapping lands, the order reads through
    get_context_for_task and this walk is deleted (hartos-91, 12-01).
    """
    deps = order_dependency_ids(flow_actions, action_id)
    if not deps:
        return f"{head}{tail}"
    texts = {a.get('action_id'): a.get('action') or a.get('description') or ''
             for a in flow_actions or [] if isinstance(a, dict)}
    labels, receipts = [], []
    for dep in deps:
        get_task = getattr(ledger, 'get_task', None)
        task = get_task(f"action_{dep}") if callable(get_task) else None
        text = str(getattr(task, 'description', None) or texts.get(dep) or '').strip()
        label = f"Action {dep} ({text})" if text else f"Action {dep}"
        if task is None:
            labels.append(f"{label}: no record of it in this session.")
            receipts.append(None)
            continue
        status = getattr(task.status, 'value', str(task.status))
        receipt = task.result if status == 'completed' else None
        receipt = '' if receipt is None else str(receipt)
        if status != 'completed':
            labels.append(f"{label}: {status}, no result.")
            receipts.append(None)
        elif not receipt.strip():
            labels.append(f"{label}: completed, no result recorded.")
            receipts.append(None)
        else:
            labels.append(f"{label}: ")
            receipts.append(receipt)

    marks = {}

    def _mark(text):
        if text not in marks:
            from core.llm_outbound_logger import elide
            marks[text] = elide(text, _RECEIPT_KIND, user_id=user_id) or _PLAIN_CUT_MARK
        return marks[text]

    def _compose(fitted):
        lines = [lab + (r or '') for lab, r in zip(labels, fitted)]
        return f"{head}\n\n{ORDER_RESULTS_LABEL}\n" + '\n'.join(lines) + tail

    def _placed(shown_texts):
        it = iter(shown_texts)
        return _compose([next(it) if r is not None else None for r in receipts])

    shown = [r for r in receipts if r is not None]
    room = _order_room(seats)
    from core.token_utils import count_tokens_for_text, fit_texts_to_token_budget
    if room is None:
        # Hosted: no window is read, so the whole results section keeps the
        # memory rows' one bound, MEMORY_ITEM_MAX_CHARS, in the tokens those
        # characters of these very receipts cost, shared by the same splitter
        # as a local room.  Not one bound per receipt: every CREATE order
        # repeats all earlier receipts, and per-receipt bounds grew with the
        # square of the flow (review of eeaab34c8, F1: 224,355 characters,
        # ~136K tokens, at action 15 on central's paid model).
        from core.constants import MEMORY_ITEM_MAX_CHARS
        bound = count_tokens_for_text(''.join(shown)[:MEMORY_ITEM_MAX_CHARS])
        return _placed(fit_texts_to_token_budget(shown, bound, mark=_mark))
    from core.llm_outbound_logger import elided_pointer
    # The least the results can cost: every receipt that is longer than its
    # pointer reduced to a pointer of the same length (nothing saved yet).
    least = [elided_pointer('0' * 12, len(r), _RECEIPT_KIND)
             if count_tokens_for_text(r) > count_tokens_for_text(
                 elided_pointer('0' * 12, len(r), _RECEIPT_KIND)) else r
             for r in shown]
    if count_tokens_for_text(_placed(least)) > room:
        return f"{head}{tail}"
    budget = room - count_tokens_for_text(_compose([None] * len(receipts)))
    fitted_shown = fit_texts_to_token_budget(shown, max(0, budget), mark=_mark)
    for _ in range(len(shown) + 1):
        over = count_tokens_for_text(_placed(fitted_shown)) - room
        if over <= 0:
            return _placed(fitted_shown)
        # A cut's two ends tokenize a little differently in place than
        # alone; take back exactly what the whole came to over the room.
        budget -= over
        fitted_shown = fit_texts_to_token_budget(shown, max(0, budget), mark=_mark)
    return f"{head}{tail}"


# =============================================================================
# CONVENIENCE WRAPPERS (delegate to SmartLedger methods)
# These exist for backwards compatibility with existing code
# =============================================================================

def add_subtasks_to_ledger(
    user_prompt: str,
    parent_action_id: int,
    subtasks: List[Dict],
    user_ledgers: Dict
) -> bool:
    """
    Add subtasks from LLM response to the agent ledger.

    DEPRECATED: Use ledger.add_subtasks() directly instead.

    Args:
        user_prompt: The user_prompt key (e.g., "123_456")
        parent_action_id: The parent action ID (e.g., 1)
        subtasks: List of subtask dicts from LLM response
        user_ledgers: The global user_ledgers dict

    Returns:
        bool: True if subtasks were added successfully
    """
    if user_prompt not in user_ledgers:
        logger.warning(f"No ledger found for user_prompt: {user_prompt}")
        return False

    ledger = user_ledgers[user_prompt]
    return ledger.add_subtasks(parent_action_id, subtasks)


def check_and_unblock_parent(user_prompt: str, completed_subtask_id: str, user_ledgers: Dict) -> bool:
    """
    Check if all subtasks are complete and unblock parent task if so.

    DEPRECATED: This is now handled automatically by ledger.complete_task_and_route()

    Args:
        user_prompt: The user_prompt key
        completed_subtask_id: The subtask that just completed
        user_ledgers: The global user_ledgers dict

    Returns:
        bool: True if parent was unblocked
    """
    if user_prompt not in user_ledgers:
        return False

    ledger = user_ledgers[user_prompt]
    return ledger._check_and_unblock_parent(completed_subtask_id)


def get_pending_subtasks(user_prompt: str, parent_action_id: int, user_ledgers: Dict) -> List[Task]:
    """
    Get all pending subtasks for a parent action.

    DEPRECATED: Use ledger.get_pending_subtasks() directly instead.

    Args:
        user_prompt: The user_prompt key
        parent_action_id: The parent action ID
        user_ledgers: The global user_ledgers dict

    Returns:
        List of pending Task objects
    """
    if user_prompt not in user_ledgers:
        return []

    ledger = user_ledgers[user_prompt]
    return ledger.get_pending_subtasks(parent_action_id)


def add_dynamic_task(
    user_prompt: str,
    task_description: str,
    user_ledgers: Dict,
    context: Dict,
    llm_client: Any = None
) -> Optional[Task]:
    """
    Add a dynamically discovered task with LLM auto-classification.

    DEPRECATED: Use ledger.add_dynamic_task() directly instead.

    Args:
        user_prompt: The user_prompt key (e.g., "123_456")
        task_description: Description of the new task
        user_ledgers: The global user_ledgers dict
        context: Context dict with current_action_id, previous_outcome, user_message
        llm_client: Optional LLM client for classification

    Returns:
        The created Task object, or None if failed
    """
    if user_prompt not in user_ledgers:
        logger.warning(f"No ledger found for user_prompt: {user_prompt}")
        return None

    ledger = user_ledgers[user_prompt]
    return ledger.add_dynamic_task(task_description, context, llm_client)


def get_next_executable_task(user_prompt: str, user_ledgers: Dict) -> Optional[Task]:
    """
    Get the next task that can be executed based on relationships and outcomes.

    DEPRECATED: Use ledger.get_next_executable_task() directly instead.

    Args:
        user_prompt: The user_prompt key
        user_ledgers: The global user_ledgers dict

    Returns:
        Next executable Task, or None
    """
    if user_prompt not in user_ledgers:
        return None

    ledger = user_ledgers[user_prompt]
    return ledger.get_next_executable_task()


def get_parallel_executable_tasks(user_prompt: str, user_ledgers: Dict) -> List[Task]:
    """
    Get all tasks that can be executed in parallel right now.

    DEPRECATED: Use ledger.get_parallel_executable_tasks() directly instead.

    Args:
        user_prompt: The user_prompt key
        user_ledgers: The global user_ledgers dict

    Returns:
        List of tasks that can run in parallel
    """
    if user_prompt not in user_ledgers:
        return []

    ledger = user_ledgers[user_prompt]
    return ledger.get_parallel_executable_tasks()


def complete_task_and_route(
    user_prompt: str,
    task_id: str,
    outcome: str,
    result: Any,
    user_ledgers: Dict
) -> Optional[Task]:
    """
    Complete a task and determine what should run next based on outcome.

    DEPRECATED: Use ledger.complete_task_and_route() directly instead.

    Args:
        user_prompt: The user_prompt key
        task_id: ID of completed task
        outcome: 'success' or 'failure'
        result: Result data from task execution
        user_ledgers: The global user_ledgers dict

    Returns:
        Next task to execute, or None
    """
    if user_prompt not in user_ledgers:
        return None

    ledger = user_ledgers[user_prompt]
    return ledger.complete_task_and_route(task_id, outcome, result)


def get_task_execution_summary(user_prompt: str, user_ledgers: Dict) -> Dict:
    """
    Get a summary of task execution status for the ledger.

    DEPRECATED: Use ledger.get_execution_summary() directly instead.

    Args:
        user_prompt: The user_prompt key
        user_ledgers: The global user_ledgers dict

    Returns:
        Dict with counts and lists of tasks by status
    """
    if user_prompt not in user_ledgers:
        return {"error": "No ledger found"}

    ledger = user_ledgers[user_prompt]
    return ledger.get_execution_summary()


def get_agent_awareness(user_prompt: str, user_ledgers: Dict) -> Dict:
    """
    Get complete execution awareness for the agent.

    DEPRECATED: Use ledger.get_awareness() directly instead.

    This is the PRIMARY function agents should call to understand:
    1. What tasks have been executed and their outcomes
    2. What tasks are currently executing
    3. What is the next course of action for each executing task

    Args:
        user_prompt: The user_prompt key (e.g., "123_456")
        user_ledgers: The global user_ledgers dict

    Returns:
        Comprehensive awareness dict
    """
    if user_prompt not in user_ledgers:
        return {
            "error": "No ledger found",
            "user_prompt": user_prompt,
            "executed_tasks": [],
            "executing_tasks": [],
            "pending_tasks": [],
            "blocked_tasks": [],
            "recommended_action": "No ledger - initialize first"
        }

    ledger = user_ledgers[user_prompt]
    return ledger.get_awareness()


def get_agent_awareness_text(user_prompt: str, user_ledgers: Dict) -> str:
    """
    Get agent awareness as formatted text for injection into prompts.

    DEPRECATED: Use ledger.get_awareness_text() directly instead.

    Args:
        user_prompt: The user_prompt key
        user_ledgers: The global user_ledgers dict

    Returns:
        Formatted string with execution context
    """
    if user_prompt not in user_ledgers:
        return f"[LEDGER ERROR: No ledger found for {user_prompt}]"

    ledger = user_ledgers[user_prompt]
    return ledger.get_awareness_text()


# =============================================================================
# LLM CLASSIFICATION SUPPORT
# These are kept here as they're LLM-specific and not part of core ledger
# =============================================================================

# Classification prompt for LLM - used by SmartLedger._classify_task_relationship
TASK_CLASSIFICATION_PROMPT = """You are a task relationship analyzer. Given existing tasks and a new task, determine the relationship.

EXISTING TASKS:
{existing_tasks}

CURRENT CONTEXT:
- Current action being executed: {current_action}
- Previous action outcome: {previous_outcome}
- User's latest message: {user_message}

NEW TASK TO CLASSIFY:
"{new_task_description}"

Analyze and respond with ONLY valid JSON (no other text):
{{
    "relationship": "child|sibling|sequential|conditional|independent",
    "related_to_task_id": "task_id or null",
    "execution_mode": "parallel|sequential",
    "priority": 0-100,
    "prerequisites": ["task_id", ...] or [],
    "blocked_by": ["task_id", ...] or [],
    "blocked_reason": "dependency|input_required|approval_required|resource_unavailable|null",
    "condition": {{
        "depends_on_outcome": "task_id or null",
        "required_outcome": "success|failure|any|null",
        "condition_description": "description or null"
    }},
    "delegation": {{
        "should_delegate": true|false,
        "delegate_to": "agent_name or null",
        "delegation_type": "sub_agent|escalation|handoff|null"
    }},
    "scheduling": {{
        "defer": true|false,
        "defer_until": "ISO datetime or null",
        "defer_reason": "reason or null",
        "scheduled_at": "ISO datetime or null"
    }},
    "retry_config": {{
        "max_retries": 0-5,
        "retry_on_failure": true|false
    }},
    "can_run_parallel_with": ["task_id", ...] or [],
    "reasoning": "Brief explanation of classification"
}}

RELATIONSHIP TYPES:
- child: Subtask of existing task (blocks parent until complete)
- sibling: Can run in parallel with related task
- sequential: Must run after related task completes
- conditional: Only runs based on outcome of another task
- independent: No relationship to existing tasks
"""


def get_default_llm_client():
    """
    Get default LLM client for task classification.

    DEPRECATED: The ledger is a data structure and should not have LLM
    dependencies. Callers should pass their own ``llm_client`` to methods
    that require language-model inference.

    Raises:
        NotImplementedError: Always. Callers must supply their own LLM client.
    """
    raise NotImplementedError(
        "get_default_llm_client() is removed. The ledger is framework-agnostic "
        "and does not bundle a default LLM client. Pass llm_client= to methods "
        "that require language model inference."
    )


# Example usage
if __name__ == "__main__":
    print("Agent Ledger Helper Functions")
    print("=" * 60)

    # Example 1: Basic ledger creation
    print("\n1. Basic ledger creation:")
    ledger1 = create_ledger_for_user_prompt(user_id=123, prompt_id=456)
    print(f"   Created: {ledger1}")
    print(f"   Key: {get_ledger_key(123, 456)}")

    # Example 2: Using SmartLedger methods directly (RECOMMENDED)
    print("\n2. Using SmartLedger methods directly:")
    print("   >>> ledger = create_ledger_for_user_prompt(123, 456)")
    print("   >>> awareness = ledger.get_awareness()  # Get full context")
    print("   >>> next_task = ledger.get_next_executable_task()  # Get next task")
    print("   >>> ledger.complete_task_and_route('task_1', 'success', result)")

    # Example 3: Dynamic task with LLM classification
    print("\n3. Dynamic task with LLM classification:")
    print("   >>> task = ledger.add_dynamic_task(")
    print("   ...     'Validate credit card before payment',")
    print("   ...     {'current_action_id': 1, 'user_message': 'process order'}")
    print("   ... )")

    print("\n" + "=" * 60)
    print("Core functionality moved to SmartLedger class!")
    print("Use ledger.method() instead of helper_function(user_prompt, user_ledgers)")
