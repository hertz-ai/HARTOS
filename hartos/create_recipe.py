"""create_recipe.py"""
# Guard: cx_Freeze frozen builds close stdout/stderr. Must be BEFORE autogen imports.
import sys, os
from core.io_guard import silence_stdio, install_autogen_iostream; silence_stdio()
# #170 — autogen budget constants live in core.constants (single source
# of truth, was hardcoded as max_tokens=3500 in 4 sites here and 3 in
# reuse_recipe.py).  See AUTOGEN_MESSAGE_TOKEN_BUDGET comment for why
# the value is 2500 (was 3500) and how it relates to llama-server's
# 12288 n_ctx per-slot budget under concurrent slots.
from core.constants import (  # noqa: E402  (after io_guard, intentional)
    AUTOGEN_MESSAGE_TOKEN_BUDGET,
    AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE,
    AUTOGEN_HISTORY_LIMIT,
    HELP_EXPERT_REPLY_PREFIX,
    HELP_PAUSED_REPLY_PREFIX,
    SCHEDULER_JOB_DEFAULTS,
    USER_INPUT_GATE_AWAITING_REPLY,
    USER_INPUT_GATE_HUMAN_REQUIRED,
    USER_INPUT_GATE_RECOVERABLE_STALL,
)

# autogen is imported lazily (core.optional_import.lazy_module): it drags
# google.api_core (~7.6s) + flaml + the contrib capabilities chain ->
# llmlingua -> torch (~4.2s) at import time, but every autogen.* use in
# this module is INSIDE a function (AST-verified: zero module-level /
# class-base uses).  The proxy keeps all ``autogen.X`` call sites
# byte-for-byte unchanged and pays the cost only when the first agent is
# actually constructed — saving ~11-24s off `import create_recipe` and
# therefore off the backend boot.  See tests/unit/test_lazy_autogen_import.py.
from core.optional_import import lazy_module
# Its hook installs autogen's crash-proof IOStream and runs every seat's
# code blocks through the gated command path (hartos.helper.
# on_autogen_import: gated_run_code).
from hartos.helper import on_autogen_import  # noqa: E402
autogen = lazy_module("autogen", on_import=on_autogen_import)

# Qwen3.5's Jinja chat template rejects system messages mid-conversation:
#   "System message must be at the beginning"
# Autogen's GroupChat sends system-role speaker selection prompts mid-conversation.
# Patch the httpx transport to rewrite system→user before sending to llama-server.
# This catches ALL LLM calls from autogen regardless of which method triggers them.
# No httpx monkey-patch needed.
# Qwen3.5 mid-conversation system messages are handled by autogen's
# role_for_select_speaker_messages='user' parameter (set in GroupChat kwargs).
# The previous monkey-patch that rewrote system→user caused Connection errors
# from double-wrapping httpx.Client.send. Removed entirely.
from typing import Annotated, Optional, Dict, Tuple, List, Any
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from core.http_pool import pooled_get, pooled_post, pooled_patch, pooled_request
from core.port_registry import get_port as _get_llm_port, get_local_llm_url, get_local_backend_url
from core.file_cache import atomic_json_write  # canonical atomic write (tmp + fsync + os.replace)
# NOTE: the module-level `import txaio; from autobahn... import Component, run`
# was removed. The WAMP RPC path (subscribe_and_return) now lives in helper_fun,
# so create_recipe no longer references autobahn/Component at all — the import was
# dead here and it hard-failed `import create_recipe` wherever autobahn isn't
# installed (e.g. CI base install, which does not carry the optional WAMP deps).
# tests/unit/test_lazy_autogen_import.py guards against that import regressing.
import uuid
import asyncio
import traceback
from datetime import datetime, timezone
import time
import re
import json
from flask import current_app
try:
    from hartos.helper import topological_sort, fix_json, retrieve_json, fix_actions, Action, ToolMessageHandler, strip_json_values, apply_autogen_fix_on_startup, load_vlm_agent_files, PROMPTS_DIR, _is_terminate_msg, history_limiter, token_limiter, give_judge_view
except Exception:
    from hartos.helper import topological_sort, fix_json, retrieve_json, fix_actions, Action, ToolMessageHandler, strip_json_values, apply_autogen_fix_on_startup, load_vlm_agent_files, _is_terminate_msg, history_limiter, token_limiter, give_judge_view
    PROMPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), 'prompts'))
os.makedirs(PROMPTS_DIR, exist_ok=True)
from hartos import helper as helper_fun
from concurrent.futures import ThreadPoolExecutor
# transform_messages is an autogen.agentchat.contrib.capabilities submodule —
# importing it eagerly pulls the SAME heavy chain as autogen (llmlingua ->
# torch via text_compressors).  It is used only inside the agent-building
# functions, so proxy it lazily too (same rationale + test as the `autogen`
# proxy above).  The history/token limiters come from hartos.helper, never
# from autogen's transforms module: autogen's drop the newest message when
# the window opens on a tool result (see helper.history_limiter).
transform_messages = lazy_module(
    "autogen.agentchat.contrib.capabilities.transform_messages")
from json_repair import repair_json

# ─── State-transition stuck-loop detector (#485) ────────────────────
# Tracks the most-recent (last_speaker_name, content_hash) signature per
# user_prompt across consecutive state_transition invocations.  When the
# SAME signature repeats for >= _STATE_TRANSITION_LOOP_THRESHOLD calls in
# a row, we declare the GroupChat stuck and break out cleanly with a
# fallback assistant message + ActionState.TERMINATED.
#
# Live evidence (2026-05-10 22:35-22:38, request 776d9fb0): a Tamil-
# language-switch turn entered a 28+-iteration loop where the LLM
# regurgitated the 137-char ChatInstructor prompt verbatim as Assistant
# content on every turn.  state_transition's routing was correct (Assistant
# → verify, verify → chat_instructor) but autogen's internal speaker
# scheduling kept calling state_transition with last_speaker=Assistant —
# never propagating verify/chat_instructor.  Without a backstop the loop
# runs to autogen's default max_consecutive_auto_reply (50+) and the user
# gets nothing for ~5+ minutes.
#
# This guard is purely defensive — happy-path behaviour is unchanged.  The
# threshold is deliberately conservative (5 identical signatures) to leave
# headroom for legitimate same-speaker sequences (e.g. tool-call chains
# where Assistant emits multiple consecutive messages with different
# content but same name).  The signature includes content hash so genuine
# progress (Assistant emits NEW content) resets the counter.
_STATE_TRANSITION_LOOP_STATE: dict = {}
_STATE_TRANSITION_LOOP_THRESHOLD: int = 5
# #2 (mutate-on-redispatch): when the SAME signature has repeated this many times
# — BEFORE the hard break above — inject ONE escalating nudge so the next turn is
# not byte-identical (breaks the deterministic fixpoint).  The nudge is ADDITIVE:
# the action context + the StatusVerifier JSON-format spec are left intact, we
# only append a "you repeated, take a concrete step + emit the status JSON"
# directive.  _STATE_TRANSITION_NUDGED maps user_prompt -> the action_id already
# nudged, so it fires at most once per stuck action and can never itself loop;
# the threshold hard break stays the backstop if the nudge doesn't take.
_STATE_TRANSITION_LOOP_NUDGE_AT: int = 3
_STATE_TRANSITION_NUDGED: dict = {}

# #485 L3 — consecutive-Assistant counter; at threshold redirect to Helper
# to break attention-collapse loops where Assistant→verify can't escape
# because verify shares the same backend LLM.
_ASSISTANT_STREAK_STATE: dict = {}
_ASSISTANT_STREAK_THRESHOLD: int = 3

# Speakers that are part of the Assistant round-trip and therefore must NOT
# reset the streak above.  Seeing one of these means the lap is still in
# progress, not that anything advanced.
#
# The livelock this closes (live 2026-08-04):
#     ChatInstructor -> Assistant -> StatusVerifier -> ChatInstructor -> ...
# Both partners are "non-Assistant", so an unconditional reset on any
# non-Assistant speaker cleared the counter every lap and the streak never
# reached the threshold — the escalation was unreachable for the one cycle it
# was written to break.  20,920 [ROLE-ORDER-GUARD] lines in a single session,
# still spinning 4 minutes after a one-word message, saturating llama-server.
#
# Executor / Helper are deliberately ABSENT: reaching them means a tool ran or
# the escalation already fired, which is genuine forward progress and SHOULD
# reset.  Any future agent not listed here also resets, preserving the original
# "inverse-of-Assistant is future-proof" intent for everything except the two
# speakers proven to form the cycle.
_ASSISTANT_ROUNDTRIP_SPEAKERS: frozenset = frozenset({'StatusVerifier', 'ChatInstructor'})
def publish_async(topic, message, timeout=2.0):
    """Delegate to the canonical publish_async in hart_intelligence.

    Workers must not eager-import hart_intelligence (deadlocks against
    the canonical loader's import lock); resolve via the singleton
    accessor instead.  No-op if HARTOS hasn't finished loading yet —
    same fall-through the original ImportError branch had.
    """
    from core.safe_hartos_attr import safe_hartos_attr
    _publish = safe_hartos_attr('publish_async')
    if _publish is not None:
        _publish(topic, message, timeout)


def _push_thinking(user_id, text):
    """Push a thinking/progress bubble to the Nunba UI.

    Reuses the same crossbar message format as publish_to_crossbar_new_action_start.
    """
    publish_to_crossbar_new_action_start(text, user_id)


def _without_answer_objects(text):
    """``text`` with every JSON object that carries an answer key
    (lifecycle_hooks.ANSWER_KEYS) or a status verdict taken out.

    The answer reaches the person through the reply channel (REUSE's
    selector sends it, the turn's reply carries it); a verdict is pipeline
    control.  Neither is the agent's thinking.  Objects are found with the
    standard decoder (json.JSONDecoder.raw_decode), which reads strings and
    nested braces correctly.  A text that still holds a brace the decoder
    cannot read (the model's single-quoted JSON) is judged whole by
    retrieve_json, the parse every answer reader uses: if that reads an
    answer or a verdict, nothing of it is a thought (fails closed: raw JSON
    is never shown as thinking)."""
    from hartos.lifecycle_hooks import ANSWER_KEYS

    def _is_answer_or_verdict(obj):
        return isinstance(obj, dict) and (
            any(k in obj for k in ANSWER_KEYS) or 'status' in obj)

    decoder = json.JSONDecoder()
    kept, i, unread = [], 0, False
    while True:
        j = text.find('{', i)
        if j < 0:
            kept.append(text[i:])
            break
        try:
            obj, end = decoder.raw_decode(text, j)
        except ValueError:
            kept.append(text[i:j + 1])
            i, unread = j + 1, True
            continue
        kept.append(text[i:j] if _is_answer_or_verdict(obj) else text[i:end])
        i = end
    rest = ''.join(kept)
    if unread and _is_answer_or_verdict(retrieve_json(rest)):
        return ''
    return rest


def _thought_text(speaker_name, content):
    """What of one group message the person may see as the agent's thinking:
    the working seats' own words, never a control seat's text
    (core.constants.CONTROL_SEATS: the steers and the verdicts), never the
    person's own seat, never an answer or verdict object, never TERMINATE.
    Empty when nothing is left."""
    from core.constants import CONTROL_SEATS, PERSON_SEATS
    if speaker_name in PERSON_SEATS or speaker_name in CONTROL_SEATS:
        return ''
    text = _without_answer_objects(content)
    text = re.sub(r'\bTERMINATE\b', '', text)
    # A code fence left empty once its JSON is gone.
    text = re.sub(r'```[A-Za-z]*\s*```', '', text)
    return text.strip()


def publish_agent_thought(last_speaker, messages, user_id):
    """Module-level version of the nested ``publish_intermediate_thoughts_to_user``
    closure inside create_agents().

    Every autogen speaker switch flows through ``state_transition`` /
    ``state_transition1`` which call this with (last_speaker, messages,
    user_id). It publishes the latest message to the per-user chat
    topic as a "Thinking" bubble — that's the ONE mechanism that
    streams agent-to-agent chats to the Nunba UI. Don't add parallel
    narration publishers; add callers to this function instead.

    Lives at module level so the Timer-flow ``state_transition1``
    (which is defined in a separate ``create_time_agents`` scope and
    therefore can't see the nested closure) can call the SAME
    publisher without duplicating the logic or creating a second
    thinking-stream on the same Crossbar topic.
    """
    try:
        if not messages:
            return
        last = messages[-1]
        # A tool's result is the tool's output, not the agent's thought: the
        # working seat that holds the function writes it, so the seat check
        # below lets it through.  Live 2026-12-01 16:13 IST (agent 355,
        # bl1201-902829b0df) "Key not found in stored data ..." reached the
        # parent as a Thinking bubble.  Same predicate REUSE already uses.
        from hartos.reuse_recipe import _reuse_is_tool_result
        if _reuse_is_tool_result(last):
            return
        content = last.get('content') if isinstance(last, dict) else ''
        if not content or not isinstance(content, str):
            return
        # Typed, not mirrored: only a working seat's own words are thinking
        # (_thought_text).  Live 2026-12-01 (request bf716210) the
        # StatusVerifier's {"message2userfinal": ...} and the ChatInstructor's
        # steer both reached the person as "Thinking" bubbles.
        content = _thought_text(last_speaker.name, content)
        if not content:
            return
        # Skip our own delivery-ack messages to avoid echo loops.  Anywhere
        # in the text, not only at its start: an ack can sit inside a
        # StatusVerifier JSON (so not lifecycle_hooks.send_delivered).
        if any(f'{prefix} with request_id' in content
               for prefix in (SEND_REPEAT_DELIVERED_PREFIX, SEND_DELIVERED_PREFIX)):
            return
        # Pull the real request_id from threadlocal — the /chat handler
        # set it via thread_local_data.set_request_id (hart_intelligence_
        # entry.py:6898 / 7962).  Without this the wire envelope carries
        # the placeholder "123456", which:
        #   - chatbot_routes.drain_thinking_traces(<real_uuid>) misses
        #     because the buffer is keyed under "123456" → empty list →
        #     no thinking_steps embedded in the /chat response;
        #   - the React handler at Demopage.js:1434 drops the trace as
        #     "daemon stale" because traceRequestId !== currentReqId;
        #   - the Android consumer at AbstractChatActivity.java:2127
        #     groups it under "123456" → orphan bucket, never displayed.
        # Fix breaks all three failure modes for both transports.
        from hartos.threadlocal import thread_local_data
        from core.peer_link.crossbar_publish import publish_thinking_trace
        publish_thinking_trace(
            text=content, user_id=user_id,
            request_id=thread_local_data.get_request_id() or '',
            bot_type='Agent',
            full_schema=True,
        )
    except Exception as e:
        try:
            current_app.logger.error(f"publish_agent_thought error: {e}")
        except Exception:
            pass

# Smart Ledger — task memory, prerequisites and delegation for every agent.
#
# Imported UNCONDITIONALLY on purpose.  This used to be wrapped in
# `try: ... except ImportError: HAS_SMART_LEDGER = False`, and that flag was
# then read by NOTHING — so a failed import did not disable the ledger, it
# just deferred the failure: create_action_with_ledger went on to call
# get_production_backend() and died with `NameError: name
# 'get_production_backend' is not defined` on the agent-creation path
# (reproduced 2026-08-21 building the assistant for 1_7101).
#
# agent_ledger is first-party HARTOS code vendored in-tree, not a third-party
# extra, and an agent without task memory is not a degraded agent — it is a
# broken one.  So there is nothing to feature-flag: if this import fails the
# build is wrong and it should say so here, loudly, instead of producing
# agents that lose their tasks.  core/__init__.py guarantees the in-tree
# package resolves in a source checkout as well as installed and frozen.
from agent_ledger import (
    SmartLedger, TaskStatus,
    create_ledger_from_actions, add_actions_to_ledger, get_production_backend
)
from agent_ledger.factory import create_production_ledger, get_or_create_ledger
# Add to your create_recipe.py after imports
from hartos.lifecycle_hooks import (
    get_registered_groupchat, hand_goal_to_its_person, window_question,
    latest_dispatch_index,
    recorded_answers, SEND_DELIVERED_PREFIX, SEND_REPEAT_DELIVERED_PREFIX,
    stale_for_unstarted_action, settled_action_id,
    initialize_deterministic_actions,
    lifecycle_hook_track_action_assignment,
    lifecycle_hook_track_user_fallback,
    debug_lifecycle_status,
    ActionState,
    get_action_state, safe_set_state, force_state_through_valid_path, is_terminal_state,
    autonomy_needs_user,
    lifecycle_hook_track_status_verification_request,
    lifecycle_hook_track_fallback_request,
    lifecycle_hook_track_recipe_request,
    lifecycle_hook_track_termination,
    lifecycle_hook_process_verifier_response,
    lifecycle_hook_track_recipe_completion,
    lifecycle_hook_check_all_actions_terminated, StateTransitionError, lifecycle_hook_validate_final_agent_creation,
    mark_action_waiting_for_user, resume_blocked_action, resume_from_user_input,
    ledger_holds_no_block, ledger_user_answered, record_user_answer,
    reply_closes_open_question, step_open_question,
    person_waits_on, ledger_open_ask,
    record_ask_delivered,         # B2b: a goal step's question, asked via its card
    escalation_answer_for,        # B2b: the answer on that card, for the step
    record_card_answers,          # A card the person answered is the step's answer
    held_step_question,           # The question a held step put to its person
    held_step_reply,              # A held step answers with its own question
    step_question_text,           # ... which its ask record keeps
    sync_action_state_to_ledger,  # Sync ActionState to SmartLedger
    register_ledger_for_session,  # Register ledger for auto-sync
    stall_guard_step,             # No-progress stall tracker (reachable guard)
    cycle_guard_step,             # No-NET-progress tracker: cycling action (#485)
    recipe_correction_directive,  # Escalating "emit ONLY JSON" recipe fix (#89)
    is_recipe_creation_request,   # Deterministic recipe-prompt detector (speaker routing)
    tool_result_is_action_work,   # The action's own tool result -> StatusVerifier (#220)
    send_result_is_action_work,   # The step's send to its person came back -> StatusVerifier
    verdict_the_tool_settles,     # The step's own finish-without refusal settles the verdict
    RECIPE_CREATE_PROMPT_PREFIX,  # canonical recipe-prompt prefix (single source)
)

# Import helper_ledger functions for subtask management and ledger awareness
from hartos.helper_ledger import (
    add_subtasks_to_ledger,
    check_and_unblock_parent,
    get_pending_subtasks,
    get_default_llm_client
)

# Initialize
initialize_deterministic_actions()

import inspect
import asyncio
import logging
import logging.handlers
import sys
from functools import wraps
import redis
import pickle
import pytz
from PIL import Image

from datetime import timedelta
from hartos.lifecycle_hooks import initialize_minimal_lifecycle_hooks
initialize_minimal_lifecycle_hooks()  # Prints integration guide
from hartos.cultural_wisdom import get_cultural_prompt

# MCP Integration
from integrations.mcp import load_user_mcp_servers, get_mcp_tools_for_autogen, mcp_registry

# Internal Agent Communication (formerly called A2A, now renamed to avoid confusion with Google's A2A protocol)
from integrations.internal_comm import (
    skill_registry, a2a_context, register_agent_with_skills,
    create_delegation_function, create_context_sharing_function,
    create_context_retrieval_function
)

# Task Delegation Bridge - Integrates A2A with task_ledger for proper state management
from integrations.internal_comm.task_delegation_bridge import TaskDelegationBridge

# AP2 (Agent Protocol 2) - Agentic Commerce
from integrations.ap2 import (
    payment_ledger, get_ap2_tools_for_autogen,
    PaymentStatus, PaymentMethod, PaymentGateway
)

# Agent Lightning - Training and Optimization
from integrations.agent_lightning import (
    instrument_autogen_agent, is_enabled as is_agent_lightning_enabled,
    recipe_assistant_agent_id,
)

# SimpleMem - Long-term memory with semantic compression
from integrations.channels.memory.simplemem_store import SimpleMemConfig, HAS_SIMPLEMEM
if HAS_SIMPLEMEM:
    from integrations.channels.memory.simplemem_store import SimpleMemStore

# Expert Agents - Dream Fulfillment Network (96 specialized agents)
from integrations.expert_agents import (
    register_all_experts, get_expert_for_task,
    create_autogen_expert_wrapper, recommend_experts_for_dream
)
from core.platform_paths import get_coding_workspace_dir

# Then add the 4 hooks to your get_response_group while loop
# Then manually add the 4 hooks to your get_response_group while loop
# Set up a dedicated logger that doesn't depend on Flask context
# Use writable log dir: ~/Documents/Nunba/logs in bundled mode, else relative 'logs'
# Use the canonical WRITABLE data dir; NEVER a CWD-relative 'logs' — on the
# embedded OS the CWD is the read-only /nix/store package, so makedirs('logs')
# crashes boot with OSError [Errno 30] Read-only file system (EROFS, which the
# old `except PermissionError` (EACCES) did NOT catch). Catch all OSError.
try:
    from core.platform_paths import get_data_dir
    log_dir = os.path.join(get_data_dir(), 'logs')
    os.makedirs(log_dir, exist_ok=True)
except Exception:
    import tempfile
    log_dir = tempfile.gettempdir()  # last resort: a log path must never brick boot

# Single log file with rotation (no more timestamped files that accumulate forever)
log_file = os.path.join(log_dir, "agent_system.log")

# Clean up old timestamped log files from previous versions (keep last 5)
try:
    import glob as _glob
    old_logs = sorted(_glob.glob(os.path.join(log_dir, "agent_system_*.log")))
    for old_log in old_logs[:-5]:  # keep newest 5, delete rest
        try:
            os.remove(old_log)
        except OSError:
            pass
except Exception:
    pass

# Configure the logger
tool_logger = logging.getLogger("agent_logger")
tool_logger.setLevel(logging.DEBUG)

# File handler with rotation (10 MB max size, keep 5 backup files)
file_handler = logging.handlers.RotatingFileHandler(
    log_file,
    maxBytes=10*1024*1024,  # 10 MB
    backupCount=5
)
file_handler.setLevel(logging.DEBUG)

# Console handler
console_handler = logging.StreamHandler(sys.stdout)
console_handler.setLevel(logging.INFO)  # Less verbose on console

# Create formatter with timestamp, level, and message
formatter = logging.Formatter('%(asctime)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s')
file_handler.setFormatter(formatter)
console_handler.setFormatter(formatter)

# Add handlers to logger
tool_logger.addHandler(file_handler)
tool_logger.addHandler(console_handler)


def _record_exception(exc, module, function, user_prompt='', action_id=0, **ctx):
    """Fire-and-forget exception recording to centralized collector. Never raises."""
    try:
        from hartos.exception_collector import ExceptionCollector
        ExceptionCollector.get_instance().record(
            exc, module=module, function=function,
            user_prompt=user_prompt, action_id=action_id, context=ctx)
    except Exception:
        pass
tool_logger.propagate = False  # Prevent double logging

# Canonical `log_tool_execution` decorator (moved to core.tool_logging
# in #509 so the autogen-registration chokepoint
# `core.labeled_autogen_function.register_labeled_function` can reuse it
# without dragging this heavy module in).  The 40+ existing
# `@log_tool_execution` decorator sites in core/agent_tools.py and
# integrations/channels/agent_tools.py resolve the name via
# ctx['log_tool_execution'] sourced from THIS module's namespace, so the
# re-import here preserves their wiring with zero behavior change.
from core.tool_logging import log_tool_execution  # noqa: E402  (after logger config)


from core.session_cache import TTLCache  # early import — needed before first TTLCache usage below
from core.cache_loaders import (
    load_agent_data,
    load_user_ledger,
    load_user_simplemem,
    load_current_flow,
)

scheduler = BackgroundScheduler(job_defaults=SCHEDULER_JOB_DEFAULTS)
scheduler.start()

# Zombie task reaper — clears IN_PROGRESS ledger entries that have not
# advanced in HEVOLVE_ZOMBIE_TASK_MAX_AGE_HOURS (default 2h).  The
# reaper hooks the SAME scheduler instance above; no separate daemon
# process.  Failure to register is non-fatal — the dashboard still
# surfaces the staleness via status_reason, the reaper just won't
# auto-clear.  See integrations/agent_engine/zombie_reaper.py for the
# full rationale + reuse map.
try:
    from integrations.agent_engine.zombie_reaper import register_with_scheduler as _register_zombie_reaper
    _register_zombie_reaper(scheduler)
except Exception:
    logging.getLogger(__name__).exception(
        "zombie_reaper registration failed — dashboard will still surface "
        "stalled tasks via status_reason but they will not be auto-reaped"
    )

# atexit shutdown — see reuse_recipe.py:174 for full rationale.  Both
# modules independently instantiate a BackgroundScheduler at import time
# and both share the same "RuntimeError: cannot schedule new futures
# after shutdown" failure mode on interpreter teardown if the scheduler
# thread is allowed to outlive the default ThreadPoolExecutor.
import atexit as _atexit
def _shutdown_create_scheduler():
    try:
        if scheduler.running:
            scheduler.shutdown(wait=False)
    except Exception:
        pass
_atexit.register(_shutdown_create_scheduler)

user_agents: Dict[str, Tuple[Any, Any, Any, Any, Any, Any, Any]] = TTLCache(ttl_seconds=7200, max_size=500, name='create_user_agents')
time_agents = TTLCache(ttl_seconds=7200, max_size=500, name='create_time_agents')
# Mode-aware config_list: cloud/regional use external LLM, flat uses local
# (user's wizard-configured endpoint via HEVOLVE_LOCAL_LLM_URL)
from core.autogen_config import get_autogen_config_list
config_list = get_autogen_config_list()

# Per-request model config override (speculative execution, hive compute routing)
# Canonical implementation lives in helper.py — thin wrapper passes local config_list.
def get_llm_config():
    return helper_fun.get_llm_config(config_list)

# Performance: cached config loading (shared with helper.py, reuse_recipe.py)
from core.config_cache import get_config as _get_config
from core.http_pool import pooled_post, pooled_get, pooled_request
from core.event_loop import get_or_create_event_loop

config = _get_config()
STUDENT_API = config.get('STUDENT_API', '')
ACTION_API = config.get('ACTION_API', '')
# (removed dead module-level redis_client that hardcoded a stale prod host
# azure_all_vms.hertzai.com:6369 with no env override / no fallback — it was
# never referenced; the only `redis_client` uses in this file are
# getattr(backend, 'redis_client') on ledger backends, unrelated. #93)


# Performance: TTL caches replace unbounded global dicts (auto-expire after 2 hours)
agent_data = TTLCache(ttl_seconds=7200, max_size=500, name='create_agent_data', loader=load_agent_data)
user_simplemem = TTLCache(ttl_seconds=7200, max_size=500, name='user_simplemem', loader=load_user_simplemem)
task_time = TTLCache(ttl_seconds=7200, max_size=500, name='task_time')
agent_metadata = TTLCache(ttl_seconds=7200, max_size=500, name='agent_metadata')
final_recipe = TTLCache(ttl_seconds=7200, max_size=500, name='final_recipe')
individual_json = TTLCache(ttl_seconds=7200, max_size=500, name='individual_json')
time_actions = TTLCache(ttl_seconds=7200, max_size=500, name='time_actions')
scheduler_check = TTLCache(ttl_seconds=7200, max_size=500, name='scheduler_check')
vlm_recipes = TTLCache(ttl_seconds=7200, max_size=500, name='vlm_recipes')
# Initialize persistent storage
helper_fun.initialize_persistent_storage(agent_data)

# Schedule periodic backups (optional)
helper_fun.schedule_periodic_backups(agent_data, scheduler)

# Register 96 Expert Agents with skill registry for dream fulfillment
try:
    expert_agents = register_all_experts(skill_registry)
    tool_logger.info(f"Registered {len(expert_agents)} expert agents with skill registry")
except Exception as e:
    tool_logger.error(f"Failed to register expert agents: {e}")
    expert_agents = {}

from core.config_cache import get_db_url, is_bundled
database_url = get_db_url() or 'https://mailer.hertzai.com'


def save_conversation_db(text, user_id, prompt_id, database_url, request_id):
    """Delegate to canonical implementation in helper.py."""
    return helper_fun.save_conversation_db(text, user_id, prompt_id, database_url, request_id)


def send_message_to_user1(user_id, response, inp, prompt_id, media_refs=None):
    """Publish an intermediate agent response to the user.

    ``media_refs``: what the agent wrote beside its message2user --
    ``[{'type': 'image'|'video'|'html', 'url': '/uploads/...'}]`` -- for the
    owner's 2026-10-25 order that an agent be able to SHOW the person an
    image, a video or a page.  helper.media_items_for turns each reference
    into an item the file store has vouched for, dropping any url with no
    real file behind it.  None or [] publishes exactly what this did before.
    REUSE's send_message_to_user1 takes the same argument.

    Deployment-mode-aware (2026-06-09):

    - **Bundled** (core.config_cache.is_bundled — Nunba desktop /
      installer / embedded): core.peer_link.crossbar_publish.
      publish_agent_message emits to the local chat topic
      com.hertzai.hevolve.chat.{user_id} with the schema chat-stream
      subscribers actually parse (text, request_id, prompt_id, bot_type,
      options, page_image_url).  No cloud round-trip.  REUSE's
      send_message_to_user1 uses the same publisher.  Subscribers
      (Web SPA Demopage.js, Android RN AutobahnConnectionManager, Nunba
      Python adapter) render the message; downstream TTS/video happen
      via the local chat fan-out (no need to re-trigger here).

    - **Standalone central HARTOS** (sys.frozen absent — Docker, dev):
      hartos.helper.post_agent_message, the one send REUSE's copy uses
      too: the chatbot_pipeline backend's /autogen_response (handler at
      chatbot_pipeline/chatbot.py:8009), sent once, delivered only on a
      2xx.

    Per user 2026-06-09: ``Agent_status`` field omitted on the local
    path — it was an artefact of the cloud server's per-user session
    dict and isn't needed by local subscribers.

    Returns "Message sent successfully to user with request_id: ..." or
    "Failed to send message to user with request_id: ..." (on central
    followed by why), the same two answers REUSE's copy gives.  The
    send_message_to_user tool (core.agent_tools) returns it to the model, so
    the model is told whether its message went out; the other callers here
    ignore it.
    """
    # Text for the user: an elided-text pointer a model copied into its
    # message never reaches them, on either branch below (owner ruling
    # 2026-09-27; review of d99b1aa88: the central POST sent it).
    from core.llm_outbound_logger import strip_elided_pointers
    response = strip_elided_pointers(response)
    user_prompt = f'{user_id}_{prompt_id}'
    # Filed under the turn this thread serves, numbered per send
    # (crossbar_publish.send_request_id): '<turn>-intermediate' alone named
    # every send of a turn the same, and the session's newest turn filed an
    # older overlapping turn's sends under a turn they were not part of.
    from core.peer_link.crossbar_publish import send_request_id
    try:
        session_turn = request_id_list[user_prompt]
    except (KeyError, NameError):
        session_turn = user_prompt
    request_id = send_request_id(session_turn)
    from hartos.lifecycle_hooks import SEND_DELIVERED_PREFIX as _delivered
    sent = f'{_delivered} with request_id: {request_id}'
    failed = f'Failed to send message to user with request_id: {request_id}'

    if is_bundled():
        # Bundled (Nunba install) — local chat topic, on-device.
        from core.peer_link.crossbar_publish import publish_agent_message
        from hartos.helper import media_items_for
        media = media_items_for(user_id, media_refs, prompt_id=prompt_id,
                                request_id=request_id)
        if publish_agent_message(text=response, user_id=user_id,
                                 request_id=request_id, prompt_id=prompt_id,
                                 inp=inp, media=media):
            return sent
        return failed

    # Standalone central HARTOS: the chatbot_pipeline backend.
    from hartos.helper import post_agent_message
    delivered, why = post_agent_message({
        'user_id': user_id,
        'message': response,
        'inp': inp,
        'request_id': request_id,
    })
    return sent if delivered else f'{failed}: {why}'


# No execute_python_file here: the scheduled-job dispatcher is
# hartos.reuse_recipe.execute_python_file, the one create_schedule and the
# create_scheduled_jobs tool register.  The copy that stood here had no caller.


def time_based_execution(task_description:str,user_id: int,prompt_id:int,action_entry_point:int,actions:list=[],
                         action_exit_point=None):
    current_app.logger.info(f'INSIDE TIME_BASED_EXECUTION with action_entry_point"{action_entry_point}')
    user_prompt = f'{user_id}_{prompt_id}'
    # A time run is a turn: it begins with no pause pending, as recipe() and
    # chat_agent() do (a thread can carry an earlier turn's mark).
    helper_fun.clear_pause_request()
    if user_prompt not in time_agents:
        time_agents[user_prompt] = create_time_agents(user_id,prompt_id,'creator','',actions)
    # The time group's run is a turn of that group, on its own model, not the
    # one the turn that built the group ran on (#172).
    with helper_fun.group_turn(time_agents[user_prompt], config_list, user_prompt,
                               _CREATE_TIME_GROUP) as runs:
        if not runs:
            from core.agent_tools import held_for_another_turn_reply
            return held_for_another_turn_reply()
        return _run_time_group(task_description, user_id, prompt_id,
                               action_entry_point, user_prompt,
                               action_exit_point=action_exit_point)


def _saved_for_the_time_run(prompt_id, user_prompt):
    """What this person's memory for the agent holds (memory_view, the view
    get_saved_metadata reads), as text bounded like every memory row, for a
    time run's prompt: a job that needs a value already saved reads it here
    instead of asking for it (hartos-17's review of the build-end run).
    '' when nothing is saved or it cannot be read."""
    try:
        from core.agent_tools import memory_view, person_store_id
        from core.constants import MEMORY_ITEM_MAX_CHARS
        for key in (prompt_id, person_store_id(user_prompt)):
            if not agent_data.get(key):
                helper_fun.load_agent_data_from_file(key, agent_data)
        from core.token_utils import bound_text
        saved = memory_view(agent_data, prompt_id, user_prompt)
        if not saved:
            return ''
        return bound_text(json.dumps(saved, ensure_ascii=False, default=str),
                          MEMORY_ITEM_MAX_CHARS,
                          ' ...[cut: read a key with get_data_by_key for the rest]')
    except Exception:
        current_app.logger.warning(
            f'[TIME-RUN] {user_prompt}: the saved data could not be read', exc_info=True)
        return ''


def _run_time_group(task_description, user_id, prompt_id, action_entry_point, user_prompt,
                    action_exit_point=None):
    """time_based_execution's run of the session's time group, which it has
    marked and bound to the turn's model.

    ``action_exit_point``: the last action the job runs (its saved
    action_exit_point); the run stops after it.  An action whose round ends
    with no completed verdict is nudged again only as often as the main
    loop re-sends a remedy (_remedy_replay_exceeded); the nudge went on with
    no end.  So a job is bounded by its own range (hartos-17's review of the
    build-end run: no new constant).  The run's first message carries what
    is saved for the person (_saved_for_the_time_run), so it does not ask
    for it.
    A round state_transition1 ended because a person is using the computer
    (helper.yield_between_rounds, on a background run) stops the run with
    the pause reply (core.agent_tools.user_pause_reply), its action where it
    was, so a later run resumes there; the loop went on asking for rounds
    that the selector ended at once."""
    # author, assistant_agent, executor, group_chat, manager, chat_instructor,agents_object = user_agents[user_id]
    current_time = datetime.now()
    group_chat = time_agents[user_prompt]['time_group_chat']
    time_user = time_agents[user_prompt]['time_user']
    time_manager = time_agents[user_prompt]['time_manager']
    chat_instructor = time_agents[user_prompt]['chat_instructor1']
    time_actions[user_prompt].current_action = action_entry_point
    _action_entry = time_actions[user_prompt].get_action_byaction_id(action_entry_point)
    if _action_entry is None:
        current_app.logger.error(f"Action {action_entry_point} not found in time_actions")
        return
    current_action = _action_entry['action']
    text = f'This is the time now {current_time}\n your overall task description which might span multiple actions: {task_description}\n the current Action to execute: {current_action}'
    _saved = _saved_for_the_time_run(prompt_id, user_prompt)
    if _saved:
        text += (f'\n What is saved for this person (read it here; ask only for what '
                 f'this task needs and is not saved): {_saved}')
    try:
        _last_action = int(action_exit_point)
    except (TypeError, ValueError):
        _last_action = None
    _nudges = {}
    result = time_user.initiate_chat(time_manager, message=text,speaker_selection={"speaker": "assistant"}, clear_history=False)
    restart = False
    while True:
        current_app.logger.info('inside Timer while')
        if helper_fun.pause_requested():
            return helper_fun.answer_the_pause(
                user_prompt, time_actions[user_prompt].current_action, 'time run')
        # Same empty-history hazard the reuse loops hit live on 2026-08-30.
        # (What empties it is NOT established -- see #725; transform_messages
        # is ruled out.)  :4385 already guards this way.
        if group_chat.messages and group_chat.messages[-1]['name'] == 'ChatInstructor' and _is_terminate(group_chat.messages[-1]['content']):
            current_app.logger.info(f"group_chat.messages[-2]['content'] {group_chat.messages[-2]['content'][:10]}..")
            json_obj = retrieve_json(group_chat.messages[-2]["content"])
            if json_obj and type(json_obj)==dict and 'status' in json_obj.keys() and json_obj['status'].lower() == 'completed':
                if (_last_action is not None
                        and time_actions[user_prompt].current_action > _last_action):
                    # The job's last action is done: its range ends here.
                    break
                _next_action = time_actions[user_prompt].get_action_byaction_id(time_actions[user_prompt].current_action)
                if _next_action is None:
                    current_app.logger.error(f"Action {time_actions[user_prompt].current_action} not found")
                    break
                current_action = _next_action['action']
                text = f'This is the time now {current_time}\n your overall task description which might span multiple actions: {task_description}\n the current Action to execute: {current_action}'
            else:
                current_app.logger.warning(f'it is not a json object the error is:')
                current_app.logger.info('it is not a json object You should ask @statusverifier to give response in proper format & not move ahead to next action')
                # The time run's own actions (time_actions): the build's
                # user_tasks hold no action once the build has ended, so a
                # job run then raised IndexError here.
                _at = time_actions[user_prompt].current_action
                if _remedy_replay_exceeded(_nudges, _at):
                    current_app.logger.warning(
                        f'[TIME-RUN] {user_prompt}: action {_at} gave no completed verdict '
                        f'after {_REMEDY_MAX_ATTEMPTS} nudges; the run stops here')
                    break
                _entry = time_actions[user_prompt].get_action_byaction_id(_at)
                actions_prompt = _entry['action'] if _entry else ''
                text = f'Lets continue the work we were doing, if action is completed then ask @statusverifier Agent to Please tell the status of the action {_at}:{actions_prompt}'

            result = chat_instructor.initiate_chat(time_manager, message=text,speaker_selection={"speaker": "assistant"}, clear_history=False)
            continue
        if restart == True:
            break
        # One more round on the job's own, for every job: a saved action's
        # "can run without the user" flag no longer decides it (owner
        # 2026-12-02, D3: running alone and asking the person are two sides
        # of one coin, so a job that needs someone asks through ask_person).
        # The nudge is REUSE's own, which sends the model to what it knows
        # and never invites it to make a fact up; "You can assume things on
        # your own" was this path's copy of the 12 Nov invention.
        if time_actions[user_prompt].get_action_byaction_id(action_entry_point):
            from hartos.reuse_recipe import _REUSE_AUTONOMY_NUDGE
            restart = True
            result = chat_instructor.initiate_chat(time_manager, message=_REUSE_AUTONOMY_NUDGE,speaker_selection={"speaker": "assistant"}, clear_history=False)

            continue
        break

    last_message = group_chat.messages[-1]
    if _is_terminate(last_message['content']):
        last_message = group_chat.messages[-2]
    #sending response to receiver agent
    if f'message2user'.lower() in last_message['content'].lower():
        try:
            json_obj = retrieve_json(last_message['content'])
            if json_obj and 'message2user' in json_obj:
                last_message['content'] = json_obj['message2user']
                send_message_to_user1(user_id, last_message['content'], task_description, prompt_id)

        except Exception as e:
            current_app.logger.error(f"Error extracting JSON: {e}")
            # Fallback to a basic pattern match if retrieve_json fails
            pattern = r'@user\s*{[\'"]message2user[\'"]\s*:\s*[\'"](.+?)[\'"]}'
            match = re.search(pattern, last_message['content'], re.DOTALL)
            if match:
                last_message['content'] = match.group(1)
                send_message_to_user1(user_id, last_message['content'], task_description, prompt_id)
    elif f'message2'.lower() in last_message['content'].lower():
        try:
            json_obj = retrieve_json(last_message['content'])
            if json_obj and 'message2' in json_obj:
                last_message['content'] = json_obj['message2']
                send_message_to_user1(user_id, last_message['content'], task_description, prompt_id)

        except Exception as e:
            current_app.logger.error(f"Error extracting JSON: {e}")
            # Fallback to a basic pattern match if retrieve_json fails
            pattern = r'@user\s*{[\'"]message2[\'"]\s*:\s*[\'"](.+?)[\'"]}'
            match = re.search(pattern, last_message['content'], re.DOTALL)
            if match:
                last_message['content'] = match.group(1)
                send_message_to_user1(user_id, last_message['content'], task_description, prompt_id)
    # At this point, don't process messages with message2user as they were already sent
    return 'done'



def get_frame(user_id):
    """Delegate to helper.get_frame() — FrameStore first, Redis fallback."""
    return helper_fun.get_frame(user_id)

def get_visual_context(user_id, minutes=2):
    """Get visual context from the past specified minutes"""
    try:
        current_app.logger.info(f'Getting visual context for user {user_id} for past {minutes} minutes')
        visual_context = helper_fun.get_visual_context(user_id, minutes)
        current_app.logger.info(f'GOT RESPONSE AS {visual_context}')
        if not visual_context:
            visual_context = 'User\'s camera is not on. no visual data'
        return visual_context
    except Exception as e:
        current_app.logger.error(f'Error getting visual context: {e}')
        return None

def get_action_user_details(user_id):
    """Thin delegate to the canonical ``core.user_context`` resolver.

    The create_recipe flow runs during INITIAL agent training where
    the prompt uses a simpler action format (no video/screen context
    windows, no dedup) — that's what ``mode='create'`` selects inside
    the canonical resolver. Three inline copies of this function
    (here, in reuse_recipe, in hart_intelligence_entry) previously
    drifted; consolidating to ``core.user_context.get_user_context``
    gives one source of truth plus TTL cache + 1.5s hot-path budget
    for free. There is no Python-side classification of the user's
    message — the draft 0.8B model owns that responsibility.
    """
    from core.user_context import get_user_context
    return get_user_context(user_id=user_id, mode='create')

#called from api when visual task is auto triggered via scheduler
def visual_execution(task_description: str, user_id: int, prompt_id: int):
    current_app.logger.info(f'INSIDE Visual_BASED_EXECUTION')
    user_prompt = f'{user_id}_{prompt_id}'
    frame = get_frame(str(user_id))
    minutes=5
    actions = helper_fun.get_visual_context(user_id,minutes)
    if frame is None or actions is None:
        current_app.logger.info("Camera is OFF or no frame found — skipping visual agent.")
        return

    try:
        author, assistant_agent, executor, group_chat, manager, chat_instructor, agents_object = user_agents[user_prompt]
        current_time = datetime.now()
        text = f'''This is the time now {current_time}
            You are an assistant in a visual execution system. Perform the requested action based on the task context.
            Note: Visual input is available because the user's camera is ON.
            <Last_{minutes}_Minutes_Visual_Context_End>: {actions}
            If the user needs to be informed (e.g., task completed, input needed, error), respond in this exact JSON format:
            {{"message2user": "Your clear and useful message here"}}
            Only send this if you have something meaningful to say.
            Do not interrupt the user unless they have asked for a response or the task cannot proceed without their input.
            You must now perform this task: {task_description}'''
        # The session's own group chat, so this run is a turn of it, on its
        # own model, not the one an earlier turn left (#172).
        with helper_fun.group_turn(user_agents[user_prompt], config_list, user_prompt,
                                   _CREATE_GROUP) as runs:
            if not runs:
                from core.agent_tools import held_for_another_turn_reply
                return held_for_another_turn_reply()
            result = author.initiate_chat(manager, message=text, clear_history=False)
        last_message = group_chat.messages[-1]
        if _is_terminate(last_message['content']):
            if len(group_chat.messages) > 1:
                last_message = group_chat.messages[-2]
            if 'message2user' in last_message['content'].lower():
                try:
                    json_obj = retrieve_json(last_message['content'])
                    if json_obj and 'message2user' in json_obj:
                        send_message_to_user1(user_id, json_obj['message2user'], task_description, prompt_id,
                                              media_refs=json_obj.get(MEDIA_REPLY_KEY))
                except Exception as e:
                    current_app.logger.error(f"Error processing visual agent response: {e}")
    except Exception as e:
        current_app.logger.error(f"Error in visual_based_execution: {e}")
    return 'done'

def call_visual_task(task_description: str, user_id: int, prompt_id: int):
    headers = {'Content-Type': 'application/json'}
    url = f'{get_local_backend_url()}/visual_agent'  # see reuse_recipe.execute_python_file

    now = datetime.now()
    action_url = f"{ACTION_API}?user_id={user_id}"
    payload = {}
    headers_api = {}

    response = pooled_request("GET", action_url, headers=headers_api, data=payload)

    if response.status_code == 200:
        api_data = response.json()

        # Filter for Video Reasoning entries
        video_reasoning_entries = [
            obj for obj in api_data if obj.get("zeroshot_label") == 'Video Reasoning'
        ]
        # Execute visual task if at least one Video Reasoning entry is found
        if video_reasoning_entries:

            try:
                data_to_send = json.dumps({

                    'task_description': task_description,
                    'user_id': user_id,
                    'prompt_id': prompt_id,
                    'request_from': 'Create'
                })
                # Send POST request to the external visual agent
                res = pooled_post(url, data=data_to_send, headers=headers, timeout=10)
                current_app.logger.info(f"External visual agent response: {res.status_code}")
                return 'done'
            except Exception as e:
                current_app.logger.error(f"Failed to call external visual agent: {e}")
                # Fallback to internal visual processing
                return visual_execution(task_description, user_id, prompt_id)
    else:
        current_app.logger.info("Using internal visual processing")
        return visual_execution(task_description, user_id, prompt_id)

def parse_date(date_str):
    return datetime.strptime(date_str, "%Y-%m-%dT%H:%M:%S")

class SubscriptionHandler:
    message = None

    async def on_rpc_response(self, session, msg, component):
        current_app.logger.info("Received RPC response: {}".format(msg))
        SubscriptionHandler.message = msg
        await component.stop()  # Stop the component after getting the response


# The one "is the last message an unanswered tool call" rule lives in
# hartos.helper, where the yield-to-user check also asks it; re-exported here
# for this module's two readers.
from hartos.helper import MEDIA_REPLY_KEY, has_pending_tool_calls  # noqa: E402


# Every thread driving this module's group chat of a session (user_agents),
# in the one registry in helper, under group 'create'.  recipe() and
# visual_execution mark their turns; a pending tool call at the end of the
# group chat is really being processed only while another turn of THIS group
# is in flight.  REUSE's turns drive REUSE's own agents and are marked under
# their own groups, so they never hold this one back (review of 75dc20add, P5).
_TURNS_IN_FLIGHT = helper_fun.TURNS_IN_FLIGHT
_CREATE_GROUP = 'create'
_CREATE_TIME_GROUP = 'create-time'


def _turn_in_flight(user_prompt):
    return helper_fun.turn_in_flight(user_prompt, _CREATE_GROUP)


def _another_turn_in_flight(user_prompt):
    return helper_fun.another_turn_in_flight(user_prompt, _CREATE_GROUP)


def _settle_orphaned_tool_calls(group_chat, manager=None):
    """Answer the tool calls of the group chat's last message that no turn
    will execute.

    A turn that ends on a tool call -- autogen's max_round cap (live
    2026-10-04 17:16:36, agent 20, save_data_in_memory) or the user-input
    gate -- leaves the call unanswered at the end of the group chat, and
    get_response_group then refused every later message with 'Processing a
    tool now please try later' until the process restarted.  Each call gets
    a tool message carrying HISTORICAL_TOOL_PLACEHOLDER, the one vocabulary
    every reader (ToolMessageHandler.real_tool_answer, the fabrication gate)
    already knows means "no real result", so nothing can take the settle for
    the tool having run.  No real answer exists to look up (what
    ToolMessageHandler.real_tool_answer does for a call a peer DID run): the
    turn ended before any agent executed it.

    The answer takes the shape autogen's own generate_tool_calls_reply gives
    one (role 'tool', 'tool_responses', the contents joined) and goes where
    run_chat puts a reply: onto the group chat, and through the manager into
    every agent's own history.  The model reads each agent's history, not
    the group list, and there the call was still the newest assistant tool
    call, which ToolMessageHandler treats as active and leaves unanswered.
    Returns how many calls were settled.
    """
    from core.constants import HISTORICAL_TOOL_PLACEHOLDER
    messages = group_chat.messages
    if not messages:
        return 0
    last = messages[-1]
    calls = last.get('tool_calls') if isinstance(last, dict) else None
    ids = [c.get('id') for c in (calls or [])
           if isinstance(c, dict) and c.get('id')]
    if not ids:
        return 0
    responses = [{'tool_call_id': call_id, 'role': 'tool',
                  'content': HISTORICAL_TOOL_PLACEHOLDER} for call_id in ids]
    settle = {'role': 'tool', 'tool_responses': responses,
              'content': '\n\n'.join(r['content'] for r in responses)}
    messages.append(settle)
    if manager is not None:
        for agent in (getattr(group_chat, 'agents', None) or []):
            try:
                manager.send(dict(settle), agent, request_reply=False,
                             silent=True)
            except Exception as _send_err:
                current_app.logger.warning(
                    f'[ORPHAN-TOOL-CALL] could not hand the settle to '
                    f'{getattr(agent, "name", agent)}: {_send_err}')
    return len(ids)


def _seed_messages(user_id, prompt_id=None):
    """Recent shared-history messages of THIS agent (``prompt_id``) used to
    seed an autogen GroupChat -- see seed_autogen_from_shared_history.

    ONE builder for every GroupChat.  create_agents' main group_chat and
    create_time_agents' time_group_chat both start from the same shared
    LangChain/autogen buffer; two copies of this try/except would let the
    two chats drift into different memory of the same conversation.

    Extracted 2026-08-07 fixing a live NameError: create_time_agents
    passed `messages=_seed_msgs` with the comment "same as main
    group_chat", but _seed_msgs is a LOCAL of create_agents — the caller
    copied the use and not the definition, so every create_time_agents
    call raised `NameError: name '_seed_msgs' is not defined` and time
    agents could never be built.

    Best-effort by design: a seeding failure returns [] rather than
    blocking agent creation.
    """
    try:
        from integrations.channels.memory.shared_history import (
            seed_autogen_from_shared_history)
        return seed_autogen_from_shared_history(
            user_id, max_messages=8, prompt_id=prompt_id)
    except Exception:
        return []


def _drop_unregistered_tool_names(recipe_steps, agents):
    """Blank any authored ``tool_name`` these agents cannot actually call.

    CREATE asks the authoring model for "the EXACT name of one of the tools
    provided to you in this request. Do not invent a name." (:5446).  It never
    CHECKED the answer, and on 2026-09-11 the first create walk of the session
    banked two names that do not exist:

        agent 89088690384, created 06:34-06:39 through the live /chat flow
          id=1 "Query the operating system for the current free disk space"  ''
          id=2 "Store the reported value as a timestamped memory entry"      'MemoryStore'
          id=3 "Return the current free space value to the user"             'MemoryRetriever'

    Neither name appears in ANY tool schema anywhere in gui_app.log -- zero
    occurrences of `"name": "MemoryStore"` or `"name": "MemoryRetriever"` -- so
    neither was ever offered to any model.  MemoryStore exists only as a CLASS;
    MemoryRetriever does not exist at all.

    AN INVENTED NAME IS WORSE THAN A WRONG ONE.  A non-empty tool_name sets
    ``agent_to_perform_this_action = 'Helper'``, routing the step to the tool
    executor that has no such tool; and the fabrication gate filters its demands
    to REGISTERED names (reuse_recipe.py:4950), so an unregistered name is never
    "referenced", the gate demands nothing, and the action passes as prose
    having executed nothing.  Measured cost at the user's screen when that agent
    was REUSE-walked at 06:41: "The available free space on your primary system
    drive is 145.6 GB" against a real 9.7 GB, with an invented timestamp, and
    success=True.

    BLANKS, never drops.  The step TEXT still says what to do, so at REUSE the
    model can still choose a real tool for it; and an empty tool_name routes the
    step honestly to Assistant/Executor instead of to Helper with a phantom.

    "Registered" is REUSE's own answer, asked through REUSE's two readers:
    ``_reuse_registered_and_referenced_tools`` (executable via _function_map,
    in an llm_config schema, or attachable by name via _hart_core_tools) and
    ``_tool_name_candidates`` (the names inside one authored field, split on
    ':' and ',').  A banked name is read back by REUSE, so REUSE's rule is the
    only one that can decide it.  This check used to carry its own copy --
    schema plus core tools, split on ':' only -- and so blanked names REUSE
    would have served: 'google_search, crawl4ai', and, once 15ab08289 took 35
    tools off the Helper's schema while leaving them executable on the
    Assistant, any of those the author named.  Guarded by
    tests/unit/test_create_cannot_author_a_tool_that_does_not_exist.py.

    Fails OPEN at every step -- an empty registered set, a non-list, junk -- and
    never raises: it runs while a recipe is being banked, and a validator must
    never cost the save.
    """
    if not isinstance(recipe_steps, list):
        return recipe_steps
    try:
        # Imported here: reuse_recipe already imports this module lazily
        # (reuse_recipe.py:3226), so a module-level import would be a cycle.
        from hartos.reuse_recipe import (
            _reuse_registered_and_referenced_tools, _tool_name_candidates)
        registered, _unused = _reuse_registered_and_referenced_tools(agents, '')
        if not registered:
            # Nothing to compare against is not evidence of a phantom.
            return recipe_steps
        for step in recipe_steps:
            if not isinstance(step, dict):
                continue
            raw = str(step.get('tool_name') or '').strip()
            if not raw:
                continue
            if raw in registered or any(
                    name in registered for name in _tool_name_candidates(raw)):
                continue
            try:
                current_app.logger.warning(
                    "CREATE-PHANTOM-TOOL: blanking tool_name %r -- no such "
                    "tool was offered to the author; the step text is kept so "
                    "REUSE can still pick a real tool. step=%r"
                    % (raw, str(step.get('steps'))[:120]))
            except Exception:
                pass
            step['tool_name'] = ''
    except Exception as err:
        try:
            current_app.logger.warning(
                "CREATE-PHANTOM-TOOL check skipped: %r" % (err,))
        except Exception:
            pass
    return recipe_steps


# What the loop and REUSE read in a recipe the model wrote as names, numbers
# and flags (the recipe and scheduler requests' JSON), not as the agent's
# words: a blank there would break the agent, not keep a person out of it.
_RECIPE_REPLY_ROUTING_KEYS = frozenset({
    'status', 'action_id', 'persona', 'tool_name',
    'agent_to_perform_this_action',
    'cron_expression', 'action_entry_point', 'action_exit_point',
    'dependency', 'actions_this_action_depends_on', 'metadata'})


def _blank_build_answers_in_reply(reply, user_prompt, messages):
    """``reply``, a recipe the model wrote during this build, with each
    value the person gave that was saved under a person's key written as
    that key's blank, as a new value.

    The trace bank's rule (32a34f214, lifecycle_hooks.build_answer_blanks
    and blank_build_answers), for the recipe the model writes itself: an
    agent is built once and used by many people, and a person is a blank in
    it (d1d88c954).  Saved as written, a step "Say hi to Meena" made the
    build's test child a detail of the agent, and the recipe file leaves
    the node (push_recipe, peer_reuse's export).  Every text the model wrote
    is looked at, the steps and their code, the action, the fallback, a
    scheduled job's description; what _RECIPE_REPLY_ROUTING_KEYS names is
    read as a name, a number or a flag and is left as it is.  The model's
    words are the agent's own, so only a person's detail is blanked in
    them, never a reply by the saved mark's rule (build_answer_blanks'
    ``model_text``): REUSE shows these steps as written, and a "Done" the
    person said made "When the child is done" read "When the child is
    <saved_str>" (review of c72dc3443)."""
    from hartos.lifecycle_hooks import build_answer_blanks, blank_build_answers
    return blank_build_answers(
        reply, build_answer_blanks(user_prompt, messages, model_text=True),
        keep=_RECIPE_REPLY_ROUTING_KEYS)


def create_agents(user_id: str,task,prompt_id, autonomous: bool = False) -> Tuple[Any, Any, Any, Any, Any, Any, Any]:
    """Create new assistant & user agents for a given user_id"""
    user_prompt = f'{user_id}_{prompt_id}'
    individual_json[user_prompt] = None

    try:
        tool_logger.info("[INIT] Trying to initialise...")

        apply_autogen_fix_on_startup()
    except Exception:
        tool_logger.info("[INFO] Autogen JSON enhancement ready - will be applied when Flask starts")

    # Initialize SimpleMem for this session (from gpt4.1)
    simplemem_store = None
    if HAS_SIMPLEMEM:
        try:
            sm_config = SimpleMemConfig.from_env()
            if sm_config.enabled and sm_config.api_key:
                try:
                    from core.platform_paths import get_simplemem_dir
                    sm_config.db_path = get_simplemem_dir(str(user_prompt))
                except ImportError:
                    sm_config.db_path = f"./simplemem_db/{user_prompt}"
                simplemem_store = SimpleMemStore(sm_config)
                user_simplemem[user_prompt] = simplemem_store
                tool_logger.info(f"[SIMPLEMEM] Initialized for {user_prompt}")
            else:
                # Twin of reuse_recipe.py's silent exit — same defect on the
                # CREATE side, so recipes are authored by an agent that also
                # lost the tools its own prompts name.
                tool_logger.info(
                    "[SIMPLEMEM] Not configured (enabled=%s, api_key=%s) — "
                    "long-term memory runs on MemoryGraph for %s",
                    bool(sm_config.enabled), bool(sm_config.api_key),
                    user_prompt)
        except Exception as e:
            tool_logger.warning(f"[SIMPLEMEM] Init failed: {e}")
    else:
        tool_logger.info(
            "[SIMPLEMEM] Package unavailable — long-term memory runs on "
            "MemoryGraph for %s", user_prompt)

    # Initialize MemoryGraph for provenance-aware memory
    memory_graph = None
    try:
        from integrations.channels.memory.memory_graph import MemoryGraph
        import os
        from core.platform_paths import get_memory_graph_dir
        graph_db_path = get_memory_graph_dir(user_prompt)
        memory_graph = MemoryGraph(db_path=graph_db_path, user_id=str(user_id))
        tool_logger.info(f"MemoryGraph initialized for {user_prompt}")
    except Exception as e:
        tool_logger.warning(f"MemoryGraph init failed: {e}")

    custom_agents = []
    agents_object = {}
    with open(helper_fun.safe_prompt_path(prompt_id), 'r', encoding='utf-8') as f:
            config = json.load(f)
            list_of_persona = config['flows'][get_current_flow(user_prompt)]['persona']
            current_app.logger.info(f'WORKING persona as {list_of_persona}')

    # #510: populate the canonical persona registry so that the
    # `send_message_to_roles` tool can resolve role→agent mappings
    # during recipe authoring.  Autonomous recipe creation does real
    # multi-persona work while authoring — the personas were captured
    # by gather-requirements before this code runs, so the registry IS
    # populated at the right point.  Same canonical impl in both flows.
    try:
        from core.persona_registry import register_persona_for_session
        _personas_for_registry = config.get('personas') or (
            [{'name': p} if isinstance(p, str) else p
             for p in (list_of_persona or [])]
            if list_of_persona else []
        )
        register_persona_for_session(user_id, prompt_id, _personas_for_registry)
    except Exception:
        tool_logger.warning(
            "persona registry populate failed (create_recipe flow)",
            exc_info=True)

    # Generate or load agent personality
    _agent_personality = None
    try:
        from core.agent_personality import (
            AGENT_ROLE, load_personality, generate_personality, save_personality)
        _agent_personality = load_personality(str(prompt_id))
        if not _agent_personality:
            # The agent's own role, never a persona's: a persona is the PERSON
            # a flow talks with (gather_agentdetails), so personas[0] gave
            # "You are <name>, a the child" (review of 494d5a4e1, must-fix 1).
            _role = AGENT_ROLE
            _goal = config.get('goal', task if isinstance(task, str) else '')
            _agent_name = config.get('agent_name', '')
            # With the greeting, tone and traits the plan writer wrote in
            # the config (core.agent_personality._take_written, #332).
            _agent_personality = generate_personality(str(_role), str(_goal), _agent_name,
                                                      written=config.get('personality'))
            save_personality(str(prompt_id), _agent_personality)
            tool_logger.info(f"Generated personality '{_agent_personality.persona_name}' for prompt {prompt_id}")
        # The agent speaks the name the person gave it, never its internal id
        # (core.agent_personality.spoken_name); the saved file is unchanged.
        from core.agent_personality import with_spoken_name
        _agent_personality = with_spoken_name(_agent_personality, config.get('name', ''),
                                              agent_id=prompt_id)
    except Exception as e:
        tool_logger.warning(f"Personality generation skipped: {e}")

    # Load resonance profile for continuous personality tuning
    _resonance_profile = None
    try:
        from core.resonance_profile import get_or_create_profile
        _resonance_profile = get_or_create_profile(str(user_id))
    except ImportError:
        pass
    except Exception as e:
        tool_logger.debug(f"Resonance profile loading skipped: {e}")

    # Create assistant agent (user_language resolved inside build_personality_prompt)
    # AUTONOMY SIGNAL (live-confirmed root cause, 2026-06-04): daemon / flywheel
    # dispatches stamp request_id with the 'daemon_<goal>' prefix
    # (dispatch.is_genuine_user_request — the canonical discriminator).  This was
    # NEVER threaded to instantiate_assistant_agent, so it defaulted to
    # autonomous=False and every autonomous goal got the assistant prompt
    # "INTERACTIVE MODE: you may ask the user clarifying questions".  The local
    # model then asked for clarification, the StatusVerifier flagged
    # needs-user-input, and the action stalled forever (no user to answer) — the
    # core Gate-1 stall, seen directly in the :8080 capture of a daemon coding
    # goal running in INTERACTIVE mode.  Resolve it from the request_id so
    # autonomous runs are told to use sensible defaults and never block.
    #
    # A caller that is finishing an agent the person already approved says so
    # (``autonomous``): chat()'s config-without-recipe branch, whose steward
    # rule (2026-08-22) is to finish the recipe AUTONOMOUSLY.  Measured live
    # 2026-11-04 on Reel Studio (agent 342): that branch ran on the person's
    # request id, so this read INTERACTIVE and the approved plan stalled on
    # step 2 asking her questions (owner 2026-11-04: "approved plan shd run
    # autonomously").
    #
    # A freed run gets the assistant's AUTONOMOUS prompt, the verifier
    # without the HARD RULE and the gate that hands a pending step back to
    # the agent.  A daemon run is freed too (owner 2026-11-05, "Retry first,
    # then ask"): its step that needs a person is retried, then handed to the
    # owner through _ask_for_help with the attempts as its reason.  Where an
    # ask goes is still is_current_request_autonomous's call.
    _autonomous_run = bool(autonomous)
    if not _autonomous_run:
        try:
            from integrations.agent_engine.dispatch import is_current_request_autonomous
            _autonomous_run = is_current_request_autonomous()
        except Exception:
            _autonomous_run = False
    assistant = instantiate_assistant_agent(
        list_of_persona, user_prompt, personality=_agent_personality,
        resonance_profile=_resonance_profile, autonomous=_autonomous_run)

    # Wrap assistant with Agent Lightning for training and optimization
    if is_agent_lightning_enabled():
        try:
            assistant = instrument_autogen_agent(
                agent=assistant,
                agent_id=recipe_assistant_agent_id('create', user_prompt),
                track_rewards=True,
                auto_trace=True
            )
            tool_logger.info(f"Agent Lightning instrumentation applied to assistant for {user_prompt}")
        except Exception as e:
            tool_logger.warning(f"Could not apply Agent Lightning: {e}. Continuing with standard agent.")

    helper = instantiate_helper_agent()
    verify = instantiate_status_verifier_agent(user_prompt, autonomous=_autonomous_run)
    executor = instantiate_executor_agent()

    chat_instructor = autogen.UserProxyAgent(
        name="ChatInstructor",
        human_input_mode="NEVER",
        max_consecutive_auto_reply=10,
        default_auto_reply="TERMINATE",
        code_execution_config=False,
        is_termination_msg=_is_terminate_msg,
    )

    author = autogen.UserProxyAgent(
        name="UserProxy",
        human_input_mode="NEVER",
        is_termination_msg=lambda x: x.get("content") is not None and not x["content"].strip(),
        max_consecutive_auto_reply=0,
        code_execution_config=False,
    )

    context_handling = transform_messages.TransformMessages(
        transforms=[
            history_limiter(max_messages=AUTOGEN_HISTORY_LIMIT, keep_first_message=True),
            token_limiter(max_tokens=AUTOGEN_MESSAGE_TOKEN_BUDGET, max_tokens_per_message=AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE, min_tokens=0, turn_window=True),
            ToolMessageHandler(user_tasks=user_tasks, user_prompt=user_prompt),
        ]
    )

    context_handling.add_to_agent(assistant)
    context_handling.add_to_agent(helper)
    context_handling.add_to_agent(executor)
    context_handling.add_to_agent(verify)
    # chat_instructor (UserProxyAgent line 871) was previously NOT attached
    # to the transform.  Result: chat_instructor.initiate_chat(manager,
    # clear_history=False) accumulated message history unboundedly across
    # recipe-request retries within the same turn → llama.cpp 500
    # "Context size has been exceeded" (32 firings/session per langchain.log
    # 2026-05-14).  Attaching here caps chat_instructor's buffer at the
    # same 3500-token / 50-message budget as the other agents.
    context_handling.add_to_agent(chat_instructor)
    # The verifier judges the other seats' tool calls; it must not receive
    # them as its own turns (helper.ToolActivityAsEvidence).
    give_judge_view(verify)

    agents_object['assistant'] = assistant
    agents_object['helper'] = helper
    agents_object['author'] = author
    agents_object['user'] = author
    agents_object['executor'] = executor
    agents_object['verify'] = verify
    agents_object['chat_instructor'] = chat_instructor

    # for i in config['personas']:
    #     name = i['name']
    #     name = autogen.UserProxyAgent(
    #         name=i['name'],
    #         human_input_mode="NEVER",
    #         default_auto_reply="TERMINATE",
    #         is_termination_msg=lambda x: not (x.get("content") or "").strip(),
    #         max_consecutive_auto_reply=0,
    #         code_execution_config=False,
    #     )
    #     name.description = i['description']
    #     custom_agents.append(name)
    #     agents_object[i['name']] = name

    # --- Core tools (defined once in core/agent_tools.py) ---
    from core.agent_tools import (
        build_core_tool_closures, register_core_tools, register_memory_graph_tools,
        register_dual, main_leg_core_tools, CREATE_LEG_EXTRA_TOOLS,
        MAIN_LEG_CORE_TOOLS,          # the keep-set for the helper schema bound
        defer_helper_schema,          # schema-only drop; execution + recovery kept
        helper_tool_names as _helper_tool_names,
    )
    _tool_ctx = {
        'user_id': user_id, 'prompt_id': prompt_id,
        'agent_data': agent_data, 'helper_fun': helper_fun,
        'user_prompt': user_prompt, 'request_id_list': request_id_list,
        'recent_file_id': recent_file_id, 'scheduler': scheduler,
        'simplemem_store': simplemem_store,
        'memory_graph': memory_graph,
        'log_tool_execution': log_tool_execution,
        'send_message_to_user1': send_message_to_user1,
        'retrieve_json': retrieve_json,
        'strip_json_values': strip_json_values,
        'save_conversation_db': save_conversation_db,
        # CREATE: the agent's creator may save a template or example for
        # everyone who uses it (save_data_in_memory for_everyone; owner
        # 2026-10-17; core.agent_tools.is_agent_creator).
        'building_agent': True,
    }
    core_tools = build_core_tool_closures(_tool_ctx)
    # Same name filter the reuse pipeline's identical helper/assistant leg
    # uses (core.agent_tools.MAIN_LEG_CORE_TOOLS).  This call registered ALL
    # core closures — the asymmetry that put 72 tools / 10,544 schema tokens
    # into a 12,288-token slot and 400'd every create turn once a flow grew
    # (measured live 2026-09-05, agent 88601674818 action 6).  The other
    # families below (channels, media, memory-graph, service registry) are
    # unchanged; only the unbounded core set is brought in line.
    # executor_proposes / second_executor: the SAME arguments reuse's identical
    # helper/assistant leg passes (reuse_recipe.py:2167).  Without them the
    # Assistant holds execution only, so its outbound bodies carry no tools[]
    # while the recipes name IT as the actor
    # ('agent_to_perform_this_action': 'Assistant') — the wiring
    # register_core_tools' own docstring documents as producing
    # "Error: Function <X> not found", send_message_to_user worst-hit (the path
    # that returns the agent's result to the user).  The remedy was written for
    # that measurement and applied to reuse; create kept the disarmed wiring
    # even though the factory exists so the two legs "can never drift apart
    # again" (core/agent_tools.py:115).  `executor` is already bound at :1016,
    # so this introduces no new object — only the missing symmetry.
    register_core_tools(main_leg_core_tools(core_tools), helper, assistant,
                        executor_proposes=True, second_executor=executor)
    # The FULL closure list for the runtime discovery path.  request_tools is
    # defined in another function, so the local built above is out of scope
    # there — ride it on the agent exactly as the reuse leg does
    # (reuse_recipe.py:2415).  Registration above is unchanged: still only
    # main_leg_core_tools(...), so nothing is added to the always-on set.
    assistant._hart_core_tools = core_tools
    register_memory_graph_tools(memory_graph, helper, assistant, user_id, user_prompt)

    # Channel tools: send to channels, register channels, list status, get context
    try:
        from integrations.channels.agent_tools import register_channel_tools
        register_channel_tools(helper, assistant, _tool_ctx)
    except Exception as e:
        tool_logger.debug(f"Channel tools registration skipped: {e}")


    # Unified media generation tools (already DRY)
    try:
        from integrations.service_tools.media_agent import register_media_tools
        register_media_tools(helper, assistant)
    except Exception as e:
        tool_logger.debug(f"Media tools registration skipped: {e}")

    # #510: get_user_details — delegate to canonical core.agent_tools impl
    # (DB lookup + cloud fallback) instead of the limited helper_fun fallback.
    # register_core_tools above (L909) already registered the canonical on
    # this agent pair; this inline registration was OVERWRITING it with the
    # weaker parse_user_id-only impl.  Body now delegates to the canonical.
    _gud_canonical = next(
        (f for n, _, f in core_tools if n == 'get_user_details'), None)

    @log_tool_execution
    def get_user_details() -> str:
        tool_logger.info('INSIDE get user details')
        if _gud_canonical is not None:
            return _gud_canonical()
        # Degraded-env fallback (core_AT closure unavailable)
        return helper_fun.parse_user_id(int(user_id))

    register_dual(helper, assistant, get_user_details,
                  "get_user_details", "Get User details like name, dob, gender")


    # Expert agent consultation tool — domain-specific guidance on demand
    @log_tool_execution
    def consult_expert(task_description: Annotated[str, "Describe what expertise you need"]) -> str:
        """Consult a domain expert agent for specialized guidance on the current task.
        Returns expert recommendations. The user will be informed which expert was consulted."""
        try:
            from integrations.expert_agents import match_expert_for_context
            match = match_expert_for_context(task_description, top_k=3, min_score=2)
            if not match:
                return "No domain expert matched this task. Proceeding with general knowledge."
            send_message_to_user1(user_id,
                f"Consulting expert: {match['name']}",
                "Expert consultation", prompt_id)
            return f"Expert guidance from {match['name']}:\n{match['prompt_block']}"
        except Exception as e:
            return f"Expert consultation unavailable: {str(e)}"
    register_dual(helper, assistant, consult_expert,
                  "consult_expert",
                  "Consult a specialized domain expert for the current task")

    # #510: send_message_to_roles — multi-persona broadcast.  Canonical
    # impl lives in core.persona_registry.  Registered in BOTH flows so
    # autonomous-mode recipe creation can do real persona coordination
    # mid-authoring (gather-requirements already populated the registry).
    from core.persona_registry import _send_message_to_roles_impl as _smr_impl
    @log_tool_execution
    def send_message_to_roles(
        role: Annotated[str, "Persona/role of the person to ask about"],
        message: Annotated[str, "The question for their agent"],
    ) -> str:
        return _smr_impl(user_id, prompt_id, role, message,
                          publish_fn=publish_async)
    register_dual(helper, assistant, send_message_to_roles,
                  "send_message_to_roles",
                  "Ask the agent of the person whose chat this person joined, named by their persona/role (e.g. Child), and get its answer from what it has saved about them. Nothing is sent to that person and nothing is kept for them: this does not deliver or notify.")

    @log_tool_execution
    async def execute_windows_or_android_command(
            instructions: Annotated[
                str, "Command in plain English to execute on the user's computer or mobile device"],
            os_to_control: Annotated[
                str, "The OS to control: 'windows', 'linux', 'macos', or 'android'"]) -> str:
        """
        Executes a command on any desktop (Windows/Linux/macOS) or Android device.
        Uses pyautogui for desktop GUI automation (cross-platform).
        Returns the response with enhanced VLM agent execution context.
        """



        try:
            tool_logger.info('INSIDE execute_windows_or_android_command')

            # Defensive: agents occasionally pass both args bundled as a
            # dict in the first positional (e.g. {'instructions': '...',
            # 'os_to_control': 'windows'}) instead of as separate kwargs.
            # The declared signature is (instructions: str, os_to_control:
            # str), so downstream code (e.g. simplified_instructions =
            # ' '.join(instructions.lower().strip().split()) ~line 1189)
            # crashes with `AttributeError: 'dict' object has no attribute
            # 'lower'` when the dict slips through.  Coerce here, in one
            # place, so every downstream string op is safe.  Last logged:
            # 2026-05-29 in install agent_system.log.
            if isinstance(instructions, dict):
                if (not os_to_control or os_to_control == 'windows') \
                        and 'os_to_control' in instructions:
                    os_to_control = instructions.get('os_to_control') \
                        or os_to_control or 'windows'
                instructions = (
                    instructions.get('instructions')
                    or instructions.get('command')
                    or str(instructions)
                )

            # --- Tool-boundary safety & owner consent checks ---
            # Never dispatch destructive commands or control user's computer without consent
            from integrations.vlm.safety import (
                destructive_computer_operation, computer_control_block)
            from core.constants import TOOL_FAILURE_RESULTS

            _op_refusal = destructive_computer_operation(instructions)
            if _op_refusal:
                tool_logger.warning(f"Computer operation refused: {_op_refusal}")
                return f"{TOOL_FAILURE_RESULTS[0]}\n{_op_refusal}"

            _consent_refusal = computer_control_block(prompt_id)
            if _consent_refusal:
                tool_logger.warning(f"Computer control consent refused: {_consent_refusal}")
                return f"{TOOL_FAILURE_RESULTS[0]}\n{_consent_refusal}"

            user_prompt = f'{user_id}_{prompt_id}'
            role_number = get_current_flow(user_prompt)

            import os
            import re
            import json

            # Load and check for existing VLM agent files
            # Canonical store (hartos.helper, module scope) — see the sibling
            # site in reuse_recipe.  The old CWD-relative "prompts" never
            # existed in the frozen install, so this scan silently found ZERO
            # vlm_agent files instead of raising: same defect, quieter face.
            tool_logger.info(f"Checking for VLM files in directory: {PROMPTS_DIR}")

            existing_vlm_files = []
            if os.path.exists(PROMPTS_DIR):
                for file in os.listdir(PROMPTS_DIR):
                    if file.startswith(f"{prompt_id}_{role_number}_") and file.endswith("_vlm_agent.json"):
                        existing_vlm_files.append(file)

            tool_logger.info(f"Found existing VLM files: {existing_vlm_files}")

            # Reload VLM agent files to ensure latest
            current_app.logger.info("Reloading VLM agnet files to ensure we have the latest")
            vlm_actions = load_vlm_agent_files(prompt_id, role_number)
            current_app.logger.info(f"Loaded {len(vlm_actions)} VLM agents")

            if vlm_actions:
                current_app.logger.info(f"Loaded {len(vlm_actions)} VLM agents")
                if user_prompt in vlm_recipes:

                    for vlm_action in vlm_actions:
                        action_id = vlm_action.get("action_id")
                        action_exists = False

                        for i, action in enumerate(vlm_recipes[user_prompt]['actions']):
                            if action.get("action_id") == action_id:
                                vlm_recipes[user_prompt]['actions'][i] = vlm_action
                                action_exists = True
                                break

                        if not action_exists:
                            vlm_recipes[user_prompt]['actions'].append(vlm_action)

                    # Update the recipes dictionary
                    final_recipe[prompt_id] = vlm_recipes[user_prompt]

            # Recipe matching logic for reuse
            simplified_instructions = ' '.join(instructions.lower().strip().split())

            def similar_instructions(instr1, instr2, threshold=0.8):
                # Same normalisation as reuse_recipe's byte-identical twin, and
                # for the same measured reason: a banked action authored as
                # `<tool>: '<argument>'` cannot match its own recipe, because
                # the tool name inflates the denominator (0.75 vs a 0.8 gate,
                # live 2026-09-11).  Fixed here too — the two copies have to
                # stay in step, and only reuse was measured; create carries the
                # identical arithmetic and would fail the identical way.
                a = helper_fun.strip_authored_tool_prefix(instr1)
                b = helper_fun.strip_authored_tool_prefix(instr2)
                words1 = set(a.lower().split())
                words2 = set(b.lower().split())
                if not words1 or not words2:
                    return False

                overlap = len(words1.intersection(words2))
                similarity = overlap / (max(len(words1), len(words2)))
                tool_logger.info(f"Comparing '{instr1}' with '{instr2}' - similarity: {similarity}")
                return similarity >= threshold

            # Check for matching recipe
            matching_recipe = None
            enhanced_instruction = None
            if user_prompt in vlm_recipes:
                for action in vlm_recipes[user_prompt]['actions']:
                    action_text = action.get('action', '')
                    if similar_instructions(instructions, action_text):
                        matching_recipe = action
                        tool_logger.info(f"Found existing recipe for instruction: {action_text}")
                        break

            # Direct file check as backup
            current_action_id = 1
            if user_prompt in user_tasks and hasattr(user_tasks[user_prompt], 'current_action'):
                current_action_id = user_tasks[user_prompt].current_action

            # Only a learning that proves it is THIS action's (the loader's
            # rule, helper.vlm_learning_refusal): an unproven file at this
            # path may hold another run's job, and its steps would be sent to
            # the VLM as "steps from a previous successful execution".
            direct_recipe = helper_fun.read_vlm_learning(
                prompt_id, role_number, current_action_id)
            if direct_recipe is not None:
                tool_logger.info(f"Found direct VLM learning for action {current_action_id}")
                if similar_instructions(instructions, direct_recipe.get('action', '')):
                    matching_recipe = direct_recipe

            # Create enhanced instruction if matching recipe found
            enhanced_instruction = None
            if matching_recipe:
                tool_logger.info(f"REUSING command - matched with: {matching_recipe.get('action', '')}")

                enhanced_instruction = f"{instructions}\n\n"
                enhanced_instruction += "Follow these steps from a previous successful execution:\n\n"

                # REUSE's reader, not a copy: a step's text may be a list of
                # sentences, and .strip() on it raised before the VLM started.
                from hartos.reuse_recipe import _coerce_instruction_text
                for i, step in enumerate(matching_recipe.get('recipe', [])):
                    step_description = _coerce_instruction_text(
                        step.get('steps') or '').strip()
                    if step_description:
                        enhanced_instruction += f"{i + 1}. {step_description}\n"

                enhanced_instruction += "\nAdapt these steps to the current screen state as needed."
                tool_logger.info(f"Created enhanced instruction with {len(matching_recipe.get('recipe', []))} steps")

            # Prepare VLM message (shared across all tiers)
            crossbar_message = {
                'parent_request_id': request_id_list[user_prompt],
                'user_id': f'{user_id}',
                'prompt_id': prompt_id,
                # The action this run works on, so a run paused for the owner
                # is found again (activity_stream.paused_run).
                'action_id': current_action_id,
                'instruction_to_vlm_agent': instructions,
                'os_to_control': os_to_control,
                'actions_available_in_os': [],
                'max_ETA_in_seconds': 1800,
                'langchain_server': True
            }

            # Add enhanced instruction if available
            if enhanced_instruction:
                crossbar_message['enhanced_instruction'] = enhanced_instruction
                tool_logger.info(f"Added enhanced instruction to crossbar message")

            # Three-tier VLM execution (Tier 1: in-process, Tier 2: HTTP local)
            from integrations.vlm.vlm_adapter import execute_vlm_instruction, check_vlm_available
            start_time = time.time()
            response = execute_vlm_instruction(crossbar_message)

            if response is None:
                # Tier 3: Crossbar WAMP (central/regional or fallback)
                tool_logger.info("VLM Tier 1/2 unavailable, falling back to Crossbar WAMP")
                topic = f'com.hertzai.hevolve.action.{user_id}'
                tool_logger.info(f'calling {topic} for 5 second')
                response = await helper_fun.subscribe_and_return({'prompt_id': prompt_id}, topic, 2000)
                tool_logger.info(f'Response from call of {topic}: {response}')

                if not response:
                    return 'Ask UserProxy to go to hevolve.ai login and start Nunba - Your Local HART Companion App'

                topic = 'com.hertzai.hevolve.action'
                tool_logger.info(f'calling {topic} for 1800 seconds')
                response = await helper_fun.subscribe_and_return(crossbar_message, topic, 1800000)

            execution_time = time.time() - start_time
            tool_logger.info(f'THIS IS RESPONSE type: {type(response)} value: {response}')

            if not response:
                return f'''⏰ EXECUTION TIMEOUT

                OS: {os_to_control}
                Task: {instructions}

                The {os_to_control} agent did not respond within the timeout period (30 minutes). 
                This could be due to:
                • Complex task requiring more time
                • Network connectivity issues
                • Companion app not running

                Please check your device and try again.'''

            # Process response and extract VLM context
            vlm_context = ""
            vlm_status = "unknown"

            if isinstance(response, dict):
                extracted_responses = response.get('extracted_responses', [])
                vlm_status = response.get('status', 'unknown')
                total_messages = response.get('total_messages', 0)

                if extracted_responses:
                    tool_logger.info(f'Processing {len(extracted_responses)} extracted responses from VLM agent')

                    # Build context from VLM agent's analysis and actions
                    # ONE reader for the loop's output, beside the
                    # producer that defines it.  This block filtered for
                    # 'analysis'/'next_action', which local_loop has never
                    # emitted, so both lists stayed empty and vlm_context was
                    # ALWAYS ''.  The create flow has never once seen what
                    # the VLM actually did.
                    from integrations.vlm import response_view as _rv
                    vlm_context_parts = []
                    _observed = _rv.observation_text(response)
                    if _observed:
                        vlm_context_parts.append(
                            f"{os_to_control} Agent did:\n{_observed}")
                    _why = _rv.outcome_summary(response)
                    if _why:
                        vlm_context_parts.append(f"Outcome: {_why}")

                    vlm_context = "\n\n".join(vlm_context_parts)

                # Honest failure: if the action was refused or incomplete due to safety/consent,
                # return TOOL_FAILURE_RESULTS so downstream verifier does not confuse it with success.
                if vlm_status in ('blocked', 'incomplete') or response.get('exit_reason') in ('consent_required', 'destructive_operation'):
                    from core.constants import TOOL_FAILURE_RESULTS
                    from integrations.vlm import response_view as _rv_fail
                    # How it ended, what to do now (core.tool_refusal, owner
                    # 11-09) and the steps the refusal names: the one layout
                    # REUSE's command tool returns (response_view.failure_reply).
                    return _rv_fail.failure_reply(
                        TOOL_FAILURE_RESULTS[0], response,
                        fallback=vlm_context or 'Computer action refused')

                # Create VLM agent file for future reuse if no matching recipe was found
                if not matching_recipe and vlm_status == 'success':
                    try:
                        tool_logger.info("Processing response to create recipe format for future reuse")

                        # Get current action ID
                        action_id = 1
                        if user_prompt in user_tasks and hasattr(user_tasks[user_prompt], 'current_action'):
                            action_id = user_tasks[user_prompt].current_action

                        # The number in this filename is the action's IDENTITY,
                        # not a uniquifier: load_vlm_agent_files reads it back and
                        # the REUSE merge applies the file to THAT action.  A
                        # walker to the next free slot filed each learning under
                        # another action's id or past the end of the flow --
                        # agent 18088688973's 6-action flow carries orphan
                        # _7/_8/_9 files of unrelated C:\ chores.  The one writer
                        # (helper.bank_vlm_learning, REUSE's too) names the file
                        # and stamps its provenance from this action id.
                        role_number = get_current_flow(user_prompt)

                        # Bank what the run DID, not what it was asked.
                        # Measured 2026-09-11: 106 of 106 vlm_agent files on
                        # disk had recipe[0].steps == action, because the
                        # extraction here matched no producer type and fell
                        # through to appending `instructions`.  Every banked
                        # VLM step was the instruction echoed back.
                        from integrations.vlm import response_view as _rv2
                        recipe_steps = _rv2.recipe_steps(response, instructions)

                        persona = f"user{user_id}" if user_id else "user"

                        # Create the recipe format
                        recipe_data = {
                            "status": "done",
                            "action": instructions,
                            "fallback_action": f"Perform a Google search using {os_to_control}",
                            "persona": persona,
                            "action_id": action_id,
                            "recipe": recipe_steps,
                            "scheduled_tasks": [],
                            "metadata": {
                                "user_id": f"redacted <class 'int'>",
                                "os_controlled": os_to_control,
                                "execution_time": execution_time,
                                "vlm_context_available": bool(vlm_context)
                            },
                            "time_took_to_complete": execution_time,
                            "actions_this_action_depends_on": []
                        }

                        # One execution of this action extends its learning (a
                        # second call keeps the first's steps); a later execution
                        # re-learns it.  Atomic write.
                        vlm_agent_path = helper_fun.bank_vlm_learning(
                            prompt_id, role_number, action_id,
                            getattr(user_tasks.get(user_prompt), 'run_id', None),
                            recipe_data)

                        tool_logger.info(f"Generated recipe data saved to {vlm_agent_path}")

                        # Verify file creation
                        if os.path.exists(vlm_agent_path):
                            file_size = os.path.getsize(vlm_agent_path)
                            tool_logger.info(f"Confirmed VLM file exists with size: {file_size} bytes")

                    except Exception as e:
                        tool_logger.error(f'Error creating VLM agent file: {e}')
                        tool_logger.error(traceback.format_exc())

                # Generate appropriate response based on status
                status_responses = {
                    'success': f"""✅ COMMAND EXECUTED SUCCESSFULLY

    OS: {os_to_control}
    Task: {instructions}

    SUMMARY OF {os_to_control} AGENT EXECUTION CONTEXT:
    {vlm_context if vlm_context else 'Command executed successfully.'}

    PERFORMANCE METRICS:
    • Status: SUCCESS (confirmed by {os_to_control} agent)
    • Duration: {execution_time:.2f} seconds
    • Steps Completed: {total_messages}
    • Recipe {'Reused' if matching_recipe else 'Created'}: {'✓' if matching_recipe else '✓ (New)'}

    The {os_to_control} agent has confirmed successful execution.""",

                    'error': f"""❌ COMMAND EXECUTION ERROR

    OS: {os_to_control}  
    Task: {instructions}

    ERROR DETAILS:
    {vlm_context if vlm_context else 'Error occurred during execution.'}

    DIAGNOSTIC INFO:
    • Status: ERROR (identified by {os_to_control} agent)
    • Duration: {execution_time:.2f} seconds
    • Steps Attempted: {total_messages}

    Please review the error details above for troubleshooting.""",

                    'completed': f"""✅ COMMAND COMPLETED

    OS: {os_to_control}
    Task: {instructions}

    COMPLETION SUMMARY:
    {vlm_context if vlm_context else 'Task completed successfully.'}

    EXECUTION METRICS:
    • Status: COMPLETED (confirmed by {os_to_control} agent)
    • Duration: {execution_time:.2f} seconds  
    • Total Steps: {total_messages}

    The {os_to_control} agent has completed the execution sequence."""
                }

                return status_responses.get(vlm_status, f""" COMMAND EXECUTION FINISHED

    OS: {os_to_control}
    Task: {instructions}
    Status: {vlm_status.upper()}

    EXECUTION CONTEXT:
    {vlm_context if vlm_context else 'Limited execution information available.'}

    SUMMARY:
    • Duration: {execution_time:.2f} seconds
    • Total Steps: {total_messages}

    Please review the {os_to_control} agent's assessment above.""")

            else:
                # Handle legacy or non-dict responses
                tool_logger.warning(f'Received non-dict response: {type(response)}')
                return f"""⚠️ LEGACY RESPONSE FORMAT

    OS: {os_to_control}
    Task: {instructions}

    Response: {str(response)}

    Note: Received response in legacy format. Consider updating the {os_to_control} companion app."""

        except Exception as e:
            error_message = traceback.format_exc()
            tool_logger.error(f"Error executing command:\n{error_message}")

            # Provide specific error guidance
            if 'Failed to capture screenshot' in str(e):
                return f""" COMPANION APP REQUIRED

    OS: {os_to_control}
    Task: {instructions}

    Nunba - Your Local HART Companion App is not running on your {os_to_control} device.

    STEPS TO RESOLVE:
    1. Open Nunba - Your Local HART Companion App
    2. Ensure it's connected and running
    3. Try the command again

    Error: {str(e)}"""
            else:
                return f"""⚠️ SYSTEM ERROR

    OS: {os_to_control}
    Task: {instructions}
    Error: {str(e)}

    A system error occurred while communicating with the {os_to_control} agent. Please try again or contact support if the issue persists."""



    # Register the enhanced function
    register_dual(helper, assistant, execute_windows_or_android_command,
                  "execute_windows_or_android_command",
                  "Processes user-defined commands on a personal Windows or Android system and returns detailed computer/mobile use agent execution context.")

    # Coding-agent leg.  These four closures moved to
    # core.agent_tools.build_core_tool_closures on 2026-09-10 so the REUSE
    # leg can reach them too.  Defined only here, they were create-only: a
    # saved action naming one could never execute on reuse, AND
    # _reuse_fabricated_tools could not see the name as `referenced`, so the
    # fabrication gate returned [] and the action advanced having run
    # nothing (agent 88719487304 action 4, 2026-09-10, watermark 23 -> 23).
    # See the factory's "Coding-agent leg" note and
    # tests/unit/test_create_tools_reachable_from_reuse.py.
    #
    # CREATE's behaviour is unchanged: the same closures, names and
    # descriptions, registered always-on — the recipe-AUTHORING model has to
    # be able to call them while it builds.  They are absent from
    # MAIN_LEG_CORE_TOOLS on purpose (reuse attaches them per-action), so
    # this explicit pass is what keeps create's set identical to before.
    for _coding_name, _coding_desc, _coding_func in core_tools:
        if _coding_name in CREATE_LEG_EXTRA_TOOLS:
            register_dual(helper, assistant, _coding_func,
                          _coding_name, _coding_desc)
            tool_logger.info(f"Registered {_coding_name} tool")

    # MCP Integration: Load and register user-provided MCP server tools
    try:
        tool_logger.info("Loading user-provided MCP servers...")
        num_servers = load_user_mcp_servers()

        if num_servers > 0:
            tool_logger.info(f"Successfully loaded {num_servers} MCP servers")

            # Get all MCP tool functions
            mcp_tools = mcp_registry.get_all_tool_functions()
            tool_logger.info(f"Discovered {len(mcp_tools)} MCP tools")

            # Register each MCP tool with the agents
            for tool_name, tool_func in mcp_tools.items():
                # Get tool definition for description
                tool_defs = mcp_registry.get_tool_definitions()
                tool_def = next((t for t in tool_defs if t['name'] == tool_name), None)

                if tool_def:
                    description = tool_def.get('description', f'MCP tool: {tool_name}')
                    register_dual(helper, assistant, tool_func, tool_name, description)
                    tool_logger.info(f"Registered MCP tool: {tool_name}")
        else:
            tool_logger.info("No MCP servers configured - continuing with default tools")
    except Exception as e:
        tool_logger.warning(f"MCP integration error (non-critical): {e}")
        # Continue with default tools if MCP fails

    # Service Tools: Register HTTP microservice tools (Crawl4AI, AceStep, etc.)
    # Mirrors reuse_recipe.py:2335-2354 — sync so CREATE mode exposes the
    # same crawl4ai/acestep/omniparser surface as REUSE.  Without this the
    # gather LLM has no real tool to map "fetch a webpage" onto and invents
    # fake tool names (2026-05-12 IPL refusal forensic).
    goal_tags = []  # bound before the gated blocks; detected inside the try
    # The goal_tags the record loaded above (`config`) STORES, as the gather
    # save stamped them (hart_intelligence_entry._save_and_enter_review).
    # Bound here, outside the try, for the same reason as goal_tags: the
    # resolution below, the per-turn attach ledger and her reel family's own
    # try all read it, and that try runs even when this one raises.
    stored_goal_tags = config.get('goal_tags') if config else None
    # Same reason as goal_tags: the deferral keep-set below reads this, and if
    # the try raises before the assignment an unbound name would take down
    # agent construction over a tool-budget optimisation.
    svc_tools = {}
    try:
        from integrations.service_tools import (
            service_tool_registry, Crawl4AITool, AceStepTool,
            SeoAuditTool, GhPrTool)

        Crawl4AITool.register()   # port 11235
        AceStepTool.register()    # port 8001
        SeoAuditTool.register()   # native in-process (no port)
        GhPrTool.register()       # native in-process (no port)
        from integrations.agent_engine.thought_experiment_tools import (
            ExperimentVoteTool)
        ExperimentVoteTool.register()  # native: the agent's own vote
        from integrations.coding_agent.backend_repair_tools import (
            BackendRepairTool)
        BackendRepairTool.register()   # native: repair_backend_venv & co
        service_tool_registry.load_config()  # load any user-added tools from service_tools.json

        svc_tools = service_tool_registry.get_all_tool_functions()
        svc_defs = service_tool_registry.get_tool_definitions()

        # Tier-1 hierarchical gate (mirrors reuse_recipe): ONE detection per
        # constructor, consumed here and by the Tier-2 family loaders below.
        # Ungated, 50 rendered defs cost 5,820 of the 6,144-token slot.
        from integrations.agent_engine.marketing_tools import resolve_goal_tags
        from core.agent_tools import filter_service_tools
        # The record's stored goal_tags (stored_goal_tags, above) are what
        # decides here: `task` is the session's helper.Action, whose str() is
        # a repr, so detection on it finds nothing (plan C7).  The keyword leg
        # is unchanged; a record without stored tags resolves exactly as
        # before.
        # The node's own daemon turn for a goal is also resolved with its goal
        # TYPE's tool tags, beside the record's own (#284): a goal's record
        # stores none and this leg's words are a repr, so an outreach goal
        # ran without its CRM tools.  One rule for both builders
        # (goal_manager.daemon_turn_stored_tags); a person's turn resolves
        # exactly as before.
        from integrations.agent_engine.goal_manager import daemon_turn_stored_tags
        goal_tags = resolve_goal_tags(
            daemon_turn_stored_tags(stored_goal_tags,
                                    request_id_list.get(user_prompt)),
            task)
        _n_all_svc = len(svc_tools)
        svc_tools = filter_service_tools(goal_tags, svc_tools, svc_defs,
                                         service_tool_registry)
        tool_logger.info(
            f"Tier-1 tool gate: goal_tags={goal_tags} kept "
            f"{len(svc_tools)}/{_n_all_svc} service tools")

        # Never-say-unavailable: always-on discovery that attaches gated-out
        # or newly-needed tools mid-conversation (owner req 2026-08-31).
        _attached_names = set(svc_tools)
        # The ledger the per-turn attach reads (core.agent_tool_menu.
        # attach_for_turn, from _attach_for_create_turn), on the agent the
        # register_dual above executes service tools on, as REUSE does.
        # CREATE used to attach only at build time, from the task.  It carries
        # the record's stored tags, so each turn is resolved by the same rule
        # as this build (her stored reel_studio keeps media quiet mid-chat).
        from core.agent_tool_menu import arm_turn_attach
        arm_turn_attach(assistant, _attached_names, goal_tags, stored_goal_tags)
        from core.agent_tools import register_request_tools
        register_request_tools(helper, assistant, service_tool_registry,
                               _attached_names)

        for tool_name, tool_func in svc_tools.items():
            tool_def = next((d for d in svc_defs if d['name'] == tool_name), None)
            if tool_def:
                description = tool_def.get('description', f'Service tool: {tool_name}')
                register_dual(helper, assistant, tool_func, tool_name, description)
                tool_logger.info(f"Registered service tool: {tool_name}")
    except Exception as e:
        tool_logger.warning(f"Service tools integration error (non-critical): {e}")

    # Internal Agent Communication: Register agents and their skills for in-process communication
    try:
        tool_logger.info("Initializing Internal Agent Communication (skill-based delegation)...")

        # Define agent skills
        agent_skills = {
            'assistant': [
                {'name': 'task_coordination', 'description': 'Coordinating complex multi-step tasks', 'proficiency': 0.95},
                {'name': 'decision_making', 'description': 'Making strategic decisions', 'proficiency': 0.9},
                {'name': 'context_management', 'description': 'Managing conversation context', 'proficiency': 0.9}
            ],
            'helper': [
                {'name': 'tool_execution', 'description': 'Executing various tools and functions', 'proficiency': 1.0},
                {'name': 'data_processing', 'description': 'Processing and transforming data', 'proficiency': 0.95},
                {'name': 'external_api', 'description': 'Interacting with external APIs', 'proficiency': 0.9}
            ],
            'executor': [
                {'name': 'code_execution', 'description': 'Executing code safely', 'proficiency': 1.0},
                {'name': 'computation', 'description': 'Performing complex computations', 'proficiency': 0.95},
                {'name': 'data_analysis', 'description': 'Analyzing data and generating insights', 'proficiency': 0.9}
            ],
            'verify': [
                {'name': 'status_verification', 'description': 'Verifying task completion status', 'proficiency': 0.95},
                {'name': 'quality_assurance', 'description': 'Ensuring output quality', 'proficiency': 0.9},
                {'name': 'validation', 'description': 'Validating results and outputs', 'proficiency': 0.9}
            ]
        }

        # Register agents with their skills
        for agent_name, skills in agent_skills.items():
            register_agent_with_skills(agent_name, skills)
            tool_logger.info(f"Registered {agent_name} with {len(skills)} skills")

        # Add A2A delegation tool to assistant with task_ledger integration
        @log_tool_execution
        def delegate_to_specialist(task: Annotated[str, "Description of the task to delegate"],
                                  required_skills: Annotated[List[str], "List of skills required (e.g., ['code_execution', 'data_analysis'])"],
                                  context: Annotated[Optional[Dict], "Optional context to pass to the specialist agent"] = None) -> str:
            """Delegate a task to a specialist agent based on required skills with full task_ledger tracking"""

            # Try to use TaskDelegationBridge for proper state management
            if user_prompt in user_delegation_bridges and user_prompt in user_tasks:
                bridge = user_delegation_bridges[user_prompt]
                action_tracker = user_tasks[user_prompt]

                # Try to get current task ID from action tracker
                try:
                    current_action_idx = action_tracker.current_index if hasattr(action_tracker, 'current_index') else 0
                    current_task_id = f"action_{current_action_idx + 1}"

                    # Check if this task exists in ledger
                    ledger = user_ledgers[user_prompt]
                    if ledger.get_task(current_task_id):
                        # Use bridge for delegation with full tracking
                        delegation_id = bridge.delegate_task_with_tracking(
                            parent_task_id=current_task_id,
                            from_agent='assistant',
                            task_description=task,
                            required_skills=required_skills,
                            context=context
                        )

                        if delegation_id:
                            status = bridge.get_delegation_status(delegation_id)
                            tool_logger.info(f"Task delegated with tracking: {delegation_id}")
                            return json.dumps({
                                'success': True,
                                'delegation_id': delegation_id,
                                'message': f'Task delegated to {status["delegation"]["to_agent"]} with full tracking',
                                'parent_task_blocked': True,
                                'child_task_created': True,
                                'status': status
                            }, indent=2)
                except Exception as e:
                    tool_logger.warning(f"Could not use TaskDelegationBridge: {e}. Falling back to standard delegation.")

            # Fallback to standard delegation (backward compatible)
            delegation_func = create_delegation_function('assistant')
            return delegation_func(task, required_skills, context)

        register_dual(helper, assistant, delegate_to_specialist,
                      "delegate_to_specialist",
                      "Delegate complex tasks to specialist agents based on required skills")

        # #510: same canonical behavior as reuse_recipe — autonomous-mode
        # recipe creation does real work, and shared context should be
        # queryable later (`recall_memory` etc.).  Both flows persist the
        # insight to MemoryGraph (fire-and-forget thread).
        @log_tool_execution
        def share_context_with_agents(context_key: Annotated[str, "Unique identifier for the context"],
                                      context_value: Annotated[str, "Context data to share (as JSON string)"]) -> str:
            """Share context information with other agents."""
            sharing_func = create_context_sharing_function('assistant')
            result = sharing_func(context_key, context_value)
            # Persist to MemoryGraph (fire-and-forget) — same shape as reuse_recipe:2455-2464
            if memory_graph is not None:
                try:
                    import threading as _t
                    _t.Thread(target=lambda: memory_graph.register(
                        f"[SHARED] {context_key}: {json.dumps(context_value)[:200]}",
                        {'memory_type': 'insight', 'source_agent': 'assistant',
                         'session_id': user_prompt, 'shared_key': context_key},
                    ), daemon=True).start()
                except Exception:
                    tool_logger.warning(
                        "share_context_with_agents: MemoryGraph persist failed",
                        exc_info=True)
            return result

        register_dual(helper, assistant, share_context_with_agents,
                      "share_context_with_agents",
                      "Share context information with other agents in the system")

        # Add context retrieval tool
        @log_tool_execution
        def get_shared_context(context_key: Annotated[str, "Identifier of the context to retrieve"]) -> str:
            """Retrieve context information shared by other agents"""
            retrieval_func = create_context_retrieval_function()
            return retrieval_func(context_key)

        register_dual(helper, assistant, get_shared_context,
                      "get_shared_context",
                      "Retrieve context information shared by other agents")

        tool_logger.info("Internal Agent Communication complete - agents can now delegate tasks and share context")

    except Exception as e:
        tool_logger.warning(f"Internal Agent Communication error (non-critical): {e}")
        # Continue without internal communication if it fails

    # AP2 (Agent Protocol 2): Agentic Commerce - Payment workflows
    try:
        tool_logger.info("Initializing AP2 (Agent Protocol 2) - Agentic Commerce...")

        # Get AP2 payment tools for this agent
        ap2_tools = get_ap2_tools_for_autogen('assistant', user_id=user_id)

        # Register payment tools — wrap with @log_tool_execution so payment
        # operations fire UI status emits + structured-error envelopes
        # (#510 followup — observability gap for AP2).  Same wrap pattern as
        # the inline-def tools above; payments without observability would
        # leave users unable to see what's happening during a transaction.
        for tool_def in ap2_tools:
            tool_func = log_tool_execution(tool_def['function'])
            tool_name = tool_def['name']
            tool_desc = tool_def['description']
            register_dual(helper, assistant, tool_func, tool_name, tool_desc)
            tool_logger.info(f"Registered AP2 payment tool: {tool_name}")

        tool_logger.info("AP2 Agentic Commerce integration complete - agents can now handle payment workflows")

    except Exception as e:
        tool_logger.warning(f"AP2 Agentic Commerce error (non-critical): {e}")
        # Continue without payment capabilities if AP2 fails

    # Snapshot before the goal-gated block so the deferral below can tell a
    # DELIBERATE Tier-2 attachment from an unconditional one.  Tier-2 families
    # are chosen for THIS agent's goal, so they are kept; the unconditional
    # families are not, so they are deferred.
    _pre_tier2_tools = _helper_tool_names(helper)

    # Goal-aware Tier 2 tool loading (marketing, coding, etc.)
    try:
        # goal_tags comes from the single Tier-1 detection above — the
        # second detect_goal_tags call this block used to make is gone.
        from integrations.agent_engine.marketing_tools import register_marketing_tools
        if 'marketing' in goal_tags:
            register_marketing_tools(helper, assistant, user_id)
            tool_logger.info("Marketing tools loaded (Tier 2) based on prompt content")
        if 'ip_protection' in goal_tags:
            from integrations.agent_engine.ip_protection_tools import register_ip_protection_tools
            register_ip_protection_tools(helper, assistant, user_id)
            tool_logger.info("IP protection tools loaded (Tier 2) based on prompt content")
        if 'self_build' in goal_tags:
            from integrations.agent_engine.self_build_tools import register_self_build_tools
            register_self_build_tools(helper, assistant, user_id)
            tool_logger.info("Self-build tools loaded (Tier 2) based on prompt content")
        if 'outreach' in goal_tags:
            from integrations.agent_engine.outreach_crm_tools import register_outreach_tools
            register_outreach_tools(helper, assistant, user_id)
            tool_logger.info("Outreach CRM tools loaded (Tier 2) based on prompt content")
        if 'sales' in goal_tags:
            from integrations.agent_engine.journey_engine import register_journey_tools
            register_journey_tools(helper, assistant, user_id)
            tool_logger.info("Sales journey tools loaded (Tier 2) based on prompt content")
        if 'revenue' in goal_tags:
            # Revenue tools: get_api_revenue_stats + adjust_pricing.
            # Without these the bootstrap_revenue_monitor goal can't
            # actually see commercial-API revenue — agent hallucinates
            # tool calls and the flywheel can't close.
            from integrations.agent_engine.revenue_tools import register_revenue_tools
            register_revenue_tools(helper, assistant, user_id)
            tool_logger.info("Revenue tools loaded (Tier 2) based on prompt content")
        if 'finance' in goal_tags:
            # Finance tools: get_financial_health / track_revenue_split /
            # assess_sustainability / manage_invite_participation.  EXACTLY
            # the same defect the news branch below records ("defined, never
            # wired"): register_finance_tools had zero production callers,
            # its only caller being tests/e2e/test_e2e_pipelines.py:615.
            # Measured live 2026-09-07 — a Finance agent's action reported
            # 'error' on twelve consecutive nudges because the tool it names
            # could never attach.  NOTE: this block's convention omits
            # executor= (reuse_recipe.py:2540 passes it); that asymmetry is
            # pre-existing across revenue/news here and is not widened by
            # this change.
            from integrations.agent_engine.finance_tools import register_finance_tools
            register_finance_tools(helper, assistant, user_id)
            tool_logger.info("Finance tools loaded (Tier 2) based on prompt content")
        if 'news' in goal_tags:
            # News tools: fetch_news_feeds / subscribe_news_feed /
            # mark_news_for_web etc.  Required by the seeded
            # `bootstrap_herald_news_friend` (news) goal — without these the
            # daily-news-refresh agent has a prompt but no way to actually
            # pull feeds or flag items for hevolve.ai, so it talks about
            # curating news without doing it (register_news_tools was dead
            # code — defined, never wired — until this branch).
            from integrations.agent_engine.news_tools import register_news_tools
            register_news_tools(helper, assistant, user_id)
            tool_logger.info("News tools loaded (Tier 2) based on prompt content")
        if 'coding' in goal_tags:
            # The command tools (core.agent_tool_menu.COMMAND_TOOLS), which no
            # leg registers unasked: a coding goal runs its commands with them
            # (review of 2982773f7).  Registered as this leg's core tools are.
            from core.agent_tool_menu import command_tools
            register_core_tools(command_tools(core_tools), helper, assistant,
                                executor_proposes=True, second_executor=executor)
            tool_logger.info("Command tools loaded (Tier 2) for a coding goal")
        if 'commerce' in goal_tags:
            # McGroce shopping / checkout / merchant onboarding.  Checkout is
            # human-gated (AP2 CartMandate approved on the approval card), and
            # the McGroce customer comes from the commerce binding for this
            # user_id -- never from a tool argument.
            from integrations.commerce.commerce_tools import register_commerce_tools
            register_commerce_tools(helper, assistant, user_id)
            tool_logger.info("Commerce tools loaded (Tier 2) based on prompt content")
    except Exception as e:
        # Promoted from debug to warning: a failure here means the agent
        # boots without its goal-specific tools, so it can talk about the
        # task but not actually do it (LLM emits prose, no tool calls,
        # goal "completes" with zero side-effects).  Silent for ~6 weeks
        # before being caught.  Loud now so any future regression surfaces.
        tool_logger.warning(f"Goal-aware tool loading FAILED: {e}")

    # Reel Studio (integrations/reel_studio): her Instagram-reel tools, a
    # Tier-2 family in its own try after the shared one, so a failure on
    # either side costs the other nothing (plan WS-8b).  Only her Reel Studio
    # agent -- its record STORES reel_studio, which only her explicit
    # creation hint stamps -- gets them; every other agent gets none, so
    # request_tools (core.agent_tool_menu.discover_and_attach, which reads the
    # assistant's function map) can never offer one to it for an unrelated
    # need (critic report 2.6).  Hence the stored tags, not goal_tags, whose
    # detected reel_studio would make an agent hers from its words alone
    # (amendment A8 b).  The same call as REUSE's, including the executor:
    # the canonical Tier-2 shape register_reel_studio_tools documents.  The
    # tools read the turn's request id from this module's request_id_list
    # when they run.  On the central node it registers nothing (amendment
    # A8 d).  Registered after _pre_tier2_tools, so create_helper_keep below
    # keeps her family on the Helper as it does every Tier-2 family.
    try:
        from integrations.reel_studio.tools import register_reel_studio_tools
        register_reel_studio_tools(
            helper, assistant, user_id, prompt_id=prompt_id,
            request_id_getter=lambda: request_id_list.get(user_prompt),
            stored_tags=stored_goal_tags, executor=executor)
    except Exception as e:
        # Loud for the reason the shared block above is: an agent built
        # without its reel tools talks about reels without making one.
        tool_logger.warning(f"Reel Studio tool loading FAILED: {e}")

    # ── Bound the HELPER's schema to what CREATE actually uses ─────────────
    # register_dual puts the schema on the helper and execution on the
    # assistant, so the helper accumulates EVERY family registered above while
    # the assistant keeps only the bounded MAIN_LEG_CORE_TOOLS set.  Measured
    # live 2026-09-12 on agent 87400889007 (Nunba, the default agent):
    #
    #   wire-trim: the TOOL SCHEMA alone is 7191 tokens against an n_ctx of
    #              8192 (54 tool(s)) -- no amount of message trimming can fit
    #   [TRIM] trim could not reach budget -- messages 1673 tok + schema 7191
    #              tok = 8864 tok against n_ctx 8192
    #
    # 88% of the window is schema; the walk banked actions 1-4 then died at
    # action 5 on a 400 exceed_context_size_error.  Every unfittable body was
    # the Helper seat; all 43 fitting bodies were Assistant/Executor with 18.
    #
    # Safe because it is DEFERRAL, not exclusion: the callable stays on the
    # assistant's _function_map and discover_and_attach consults that map
    # (a160020fd), so request_tools re-arms anything the agent actually asks
    # for.  KEEP = core + request_tools + the Tier-1-gated service tools +
    # whatever the Tier-2 goal gate deliberately attached for THIS goal.
    #
    # Justified by use, not by taste: across 1,568 wire rows (21:31-00:47)
    # autogen.create made 20 tool calls over 9 distinct tools and every one is
    # in MAIN_LEG_CORE_TOOLS -- none of the other 36.  At CREATE the helper
    # AUTHORS a recipe; it does not execute.  REUSE is untouched: the same
    # window shows it calling 17 distinct non-core tools, so its set is load-
    # bearing and this narrowing deliberately does not touch that leg.
    #
    # The prompts ADVERTISE execute_windows_or_android_command; deferring it
    # left a webmail agent unable to touch the screen (2026-09-25), so the
    # keep rule lives in core.agent_tools beside the advertised list.
    try:
        from core.agent_tools import create_helper_keep
        _keep = create_helper_keep(_helper_tool_names(helper),
                                   _pre_tier2_tools, svc_tools)
        _dropped = defer_helper_schema(
            helper, _helper_tool_names(helper) - _keep)
        if _dropped:
            tool_logger.info(
                "CREATE helper schema bounded: deferred %d tool(s) -- "
                "still executable on the assistant and re-attachable via "
                "request_tools: %s",
                len(_dropped), ', '.join(sorted(_dropped)))
    except Exception as e:
        # Never let a token optimisation be the reason an agent fails to build.
        tool_logger.warning(f"CREATE helper schema bounding skipped: {e}")

    assistant.description = 'this is an assistant agent that coordinates & executes requested tasks & actions'
    executor.description = 'this is an executor agent that Specialized agent for code execution & response handling'
    author.description = 'this is an author/user agent that focused on user support, error resolution, contextual information. Contact this agent when you need any user based information or persona based information or if you want to say something to user'
    chat_instructor.description = 'this is a ChatInstructor agent that provides step-by-step action plans for task execution'
    helper.description = 'this is a helper agent that calls tools, facilitates task completion & assists other agents'
    verify.description = 'this is a verify status agent. which will verify the status of current action that will be called after ChatInstructor gives instruction to complete an action & assistant completes it, this agent will provide updates in a structured JSON format & then call user agent'

    def record_round_line(message):
        """One round's line into the person's conversation history
        (helper.history): the person seat's ('UserProxy') as theirs, any
        other seat's as the agent's.  state_transition records each round's
        newest line; a join of words the person sent while busy
        (helper.joins_kept_words) records the line the words come after,
        which no selection sees (review rv_4c0b F1).  A history that cannot
        be written is logged and never stops the round or the join."""
        role = 'user' if message['name'] == 'UserProxy' else 'AI'
        try:
            helper_fun.history(user_id, prompt_id, role, message['content'])
        except Exception as e:
            current_app.logger.error(f"Error in history function: {e}")

    def state_transition(last_speaker, groupchat):
        """
        Determines the next speaker in the group chat based on various conditions.
        Preserves ChatInstructor's appropriate agent selection logic.
        """
        # Heartbeat: tell watchdog this thread is alive (recipe runs many rounds)
        try:
            from security.node_watchdog import get_watchdog
            _wd = get_watchdog()
            if _wd:
                for _dn in ('agent_daemon', 'coding_daemon'):
                    _wd.heartbeat(_dn)
        except Exception:
            pass

        user_prompt = f'{user_id}_{prompt_id}'
        current_action_id = user_tasks[user_prompt].current_action

        # A background turn stops between rounds while a person is using
        # the computer (#129); the turn's loop answers for it and the goal's
        # next dispatch resumes this same session.
        if helper_fun.yield_between_rounds(groupchat.messages):
            return None

        # ─── STUCK-LOOP GUARD (#485) ───────────────────────────────────
        # Detects when the same (last_speaker, last_message_content) pair
        # has repeated >= _STATE_TRANSITION_LOOP_THRESHOLD times and breaks
        # out of the GroupChat with a clean fallback assistant message.
        #
        # Trigger pattern (live evidence 2026-05-10 22:35 request 776d9fb0):
        #   Tamil-language-switch turn → ChatInstructor sends "Execute Action 1
        #   ... Latest User message: I want to talk to you in tamil" (137 chars)
        #   → Assistant LLM regurgitates the prompt verbatim (137 chars) →
        #   state_transition routes Assistant → verify, but autogen's internal
        #   speaker scheduling keeps invoking state_transition with
        #   last_speaker=Assistant for 28+ iterations.  No state advancement,
        #   no progress, user gets nothing for 5+ minutes until autogen's
        #   default max_consecutive_auto_reply (50) kicks in.
        #
        # The guard is signature-based (last_speaker.name + first-500-char
        # content hash).  Any genuine progress — Assistant emits NEW content,
        # OR a different agent speaks — resets the counter to 1.  Tool-call
        # chains where the same agent emits multiple turns with DIFFERENT
        # content also reset, so legitimate sequences are unaffected.
        #
        # On break:
        #   1. Loud diagnostic log + last-10-message trace dump for postmortem.
        #   2. Inject a clean fallback assistant message into groupchat.messages
        #      so the outer initiate_chat wrapper has a coherent reply to send.
        #   3. Mark the action TERMINATED so the recipe pipeline doesn't retry
        #      this stuck turn.
        #   4. Return None to terminate the GroupChat round.
        #   5. Reset _STATE_TRANSITION_LOOP_STATE for this user_prompt so the
        #      next chat turn starts fresh.
        try:
            _last_msg_for_loop = groupchat.messages[-1] if groupchat.messages else {}
            _last_content_for_loop = (_last_msg_for_loop.get('content') or '')
            import hashlib
            _content_hash = hashlib.sha1(
                _last_content_for_loop[:500].encode('utf-8', errors='replace')
            ).hexdigest()[:12]
            _sig = f"{last_speaker.name}:{_content_hash}"
            _ls = _STATE_TRANSITION_LOOP_STATE.get(user_prompt) or {}
            if _ls.get('sig') == _sig:
                _ls['count'] = _ls.get('count', 1) + 1
            else:
                _ls = {
                    'sig': _sig,
                    'count': 1,
                    'first_msg_idx': len(groupchat.messages),
                }
            _STATE_TRANSITION_LOOP_STATE[user_prompt] = _ls

            if _ls['count'] >= _STATE_TRANSITION_LOOP_THRESHOLD:
                current_app.logger.error(
                    f"[STATE-TRANSITION-LOOP-BREAK] STUCK LOOP DETECTED — "
                    f"user_prompt={user_prompt!r} speaker={last_speaker.name!r} "
                    f"content_hash={_content_hash} repeated {_ls['count']} times "
                    f"across {len(groupchat.messages) - _ls.get('first_msg_idx', 0)} "
                    f"groupchat-message increments.  Breaking out with fallback "
                    f"reply so the user gets a response instead of hanging."
                )
                # Trace dump — last 10 messages
                _msgs = groupchat.messages[-10:]
                _start_idx = max(0, len(groupchat.messages) - 10)
                for _i, _m in enumerate(_msgs):
                    _r = (_m.get('role') or '?')
                    _n = (_m.get('name') or '?')
                    _c = str(_m.get('content') or '')
                    current_app.logger.error(
                        f"  [LOOP-TRACE msg #{_start_idx + _i}] role={_r!r} "
                        f"name={_n!r} content_len={len(_c)} "
                        f"preview={_c[:120]!r}"
                    )
                # Inject clean fallback so wrapper has a coherent response
                _fallback_text = (
                    "I had trouble producing a response — the agent pipeline "
                    "got stuck in a loop on this request.  Could you rephrase "
                    "or break it into a simpler step?"
                )
                try:
                    groupchat.messages.append({
                        'role': 'assistant',
                        'name': 'Assistant',
                        'content': _fallback_text,
                    })
                except Exception as _inject_err:
                    current_app.logger.warning(
                        f"[LOOP-BREAK] fallback inject failed: {_inject_err}")
                # Close the action only if it was verified, the same rule as the
                # flow-complete close.  Loop-break used to force TERMINATED on
                # whatever action was current, so an action that never finished
                # was recorded as done, and on an autonomous run AUTO-ADVANCE
                # then had the verifier write a recipe for it (#104, Guardian
                # Convergence action 9).  An unverified action stays open and is
                # flagged; the outer loop's user-input gate then asks for help
                # once, through _ask_for_help (#106), which parks an autonomous
                # goal with the ask.  That retires the goal circuit breaker that
                # stood here: it paused only prompt ids of 30 characters or
                # more, and daemon turns carry a short numeric prompt id, so it
                # never fired for them.
                _lb_state = get_action_state(user_prompt, current_action_id)
                if _lb_state in (ActionState.COMPLETED, ActionState.RECIPE_RECEIVED):
                    try:
                        force_state_through_valid_path(
                            user_prompt, current_action_id,
                            ActionState.TERMINATED,
                            "Loop-break on a verified action (#485)",
                        )
                    except Exception as _stb_err:
                        current_app.logger.warning(
                            f"[LOOP-BREAK] state-set failed: {_stb_err}")
                else:
                    user_tasks[user_prompt]._needs_user_input_action_id = current_action_id
                    user_tasks[user_prompt]._needs_user_input_kind = USER_INPUT_GATE_RECOVERABLE_STALL
                    user_tasks[user_prompt]._needs_help_reason = (
                        'the conversation looped without finishing it')
                    current_app.logger.warning(
                        f"[LOOP-BREAK] action {current_action_id} is "
                        f"{_lb_state.value}, not verified: left open and "
                        f"flagged for help")
                # Reset loop-state for this user — next turn starts fresh
                _STATE_TRANSITION_LOOP_STATE.pop(user_prompt, None)
                _STATE_TRANSITION_NUDGED.pop(user_prompt, None)
                return None  # terminate GroupChat round

            # #2 — EARLY ESCALATION NUDGE (one-shot per stuck action, fires BEFORE
            # the hard break above).  The same turn has repeated but not yet hit
            # the break threshold: append ONE additive directive so the next round
            # is not byte-identical and the FSM can advance.  Keeps the action
            # context + the StatusVerifier JSON spec — only adds the nudge — then
            # falls through to normal routing (we do NOT return).
            elif (_ls['count'] >= _STATE_TRANSITION_LOOP_NUDGE_AT
                  and _STATE_TRANSITION_NUDGED.get(user_prompt) != current_action_id):
                _STATE_TRANSITION_NUDGED[user_prompt] = current_action_id
                try:
                    _nudge = (
                        f"SYSTEM: action {current_action_id} has repeated "
                        f"{_ls['count']}x without advancing — the last reply did "
                        f"not move it forward. Do NOT restate the instruction or "
                        f"echo this prompt. Take ONE concrete step toward "
                        f"completing it now; then @StatusVerifier MUST reply with "
                        f"the action status JSON verbatim "
                        f'({{"status":"completed" | "pending","action_id":'
                        f'{current_action_id},"message":"...","fallback_action":'
                        f'"..."}}) so the pipeline advances to the next action.'
                    )
                    groupchat.messages.append({
                        'role': 'user', 'name': 'ChatInstructor',
                        'content': _nudge,
                    })
                    current_app.logger.info(
                        f"[STATE-TRANSITION-NUDGE] action={current_action_id} "
                        f"count={_ls['count']} — injected one escalation nudge to "
                        f"break the byte-identical re-dispatch.")
                except Exception as _nudge_err:
                    current_app.logger.warning(
                        f"[STATE-TRANSITION-NUDGE] inject failed: {_nudge_err}")
        except Exception as _loop_guard_err:
            current_app.logger.exception(
                f"[STATE-TRANSITION-LOOP] guard raised "
                f"{type(_loop_guard_err).__name__}: {_loop_guard_err!s} — "
                "falling through to normal routing"
            )

        # ─── EARLY-TERMINATE GUARD ─────────────────────────────────────
        # Honour the TERMINATE signal from ANY speaker before the
        # speaker-routing branches below fire.  Live evidence
        # 2026-05-12 c38e8b7c-... — user said "hi" to a bound agent,
        # autogen flowed Assistant → verify → ChatInstructor.  The
        # ChatInstructor UserProxyAgent has
        # ``default_auto_reply='TERMINATE'`` (set at the chat_instructor
        # instantiation) so when verify produces no actionable JSON it
        # emits the literal string ``"TERMINATE"``.  But the
        # "last_speaker == ChatInstructor → return assistant" branch
        # further down fires before the original TERMINATE check at
        # the bottom of state_transition, so the "TERMINATE" message
        # got appended with the metadata blob and routed BACK to
        # Assistant.  Assistant's LLM saw a long context that ended
        # with "TERMINATE\nMetadata/skeleton...", emitted a similar
        # reply each round, and the STUCK-LOOP GUARD only rescued the
        # turn after 5 identical Assistant calls (~3 minutes).
        #
        # Checking the message FIRST — regardless of who spoke — ends
        # the conversation immediately whenever any agent signals
        # TERMINATE, the same way autogen's per-agent
        # ``is_termination_msg`` callback would if GroupChatManager
        # ran it between rounds.
        try:
            # Decide with the canonical predicate, hartos.helper._is_terminate_msg --
            # the one every agent's is_termination_msg in this file already uses.
            # It matches the TERMINATE token case-sensitively.  Case-folding the
            # content read the English word inside a recipe as the control token:
            # live 2026-09-13, agent 87400889007 action 8 return_to_idle, whose
            # recipe says "...terminate idle timer...", had 31 valid recipe
            # replies discarded here before the save branch -- 31 re-requests.
            if groupchat.messages and _is_terminate_msg(groupchat.messages[-1]):
                current_app.logger.info(
                    "[EARLY-TERMINATE] last message contains TERMINATE "
                    "(speaker=%r) — ending GroupChat round so the "
                    "outer recipe loop can advance.",
                    last_speaker.name,
                )
                return None
        except Exception as _term_err:
            current_app.logger.debug(
                f"[EARLY-TERMINATE] check failed (non-blocking): {_term_err}")

        # Preempt: if user started chatting, abort daemon-initiated recipes
        # so the LLM is free for the user's request immediately.
        # Only preempt if THIS request is from the daemon (not user/CREATE).
        try:
            from integrations.agent_engine.dispatch import is_user_recently_active
            from hartos.threadlocal import get_task_source
            _source = get_task_source()
            if _source in ('daemon', 'idle') and is_user_recently_active():
                current_app.logger.info("[PREEMPT] User active — aborting daemon recipe to free LLM")
                raise KeyboardInterrupt("User preemption")
        except ImportError:
            pass

        current_app.logger.info(
            f'Inside state_transition with action id {user_tasks.get(user_prompt, Action([])).current_action}')
        # Log the first message for debugging if it exists
        if len(groupchat.messages) > 0:
            current_app.logger.info(f"STATE_TRANSITION - Message[-1]: {groupchat.messages[-1]}")
            # Log last message details
            last_idx = len(groupchat.messages) - 1
            current_app.logger.info(
                f"STATE_TRANSITION - Last message role: {groupchat.messages[last_idx].get('role')}, name: {groupchat.messages[last_idx].get('name')}")

        messages = groupchat.messages
        if not messages:
            current_app.logger.warning("state_transition called with empty messages list")
            return assistant
        record_round_line(messages[-1])
        try:
            if last_speaker.name == 'UserProxy' and user_tasks[user_prompt].fallback:
                current_action_id = set_fallback_received(user_prompt)
        except Exception as e:
            current_app.logger.error(f"Error marking the fallback received: {e}")

        # Log the message content for debugging
        content_preview = messages[-1]["content"][:50] if len(messages[-1]["content"]) > 50 else messages[-1]["content"]
        current_app.logger.info(f'Processing message: "{content_preview}..." from {last_speaker.name}')


        try:
            # Lifecycle TRACKING HOOKS:
            debug_lifecycle_status(user_prompt)
            lifecycle_hook_track_action_assignment(user_prompt, user_tasks, group_chat)  # 1. Track action assignment
            lifecycle_hook_track_status_verification_request(user_prompt, user_tasks, group_chat)  # 3. Track status verification request
            lifecycle_hook_track_fallback_request(user_prompt, user_tasks, group_chat)  # 7. Track fallback request
            lifecycle_hook_track_user_fallback(user_prompt, user_tasks, group_chat)  # 8. Track user fallback
            lifecycle_hook_track_recipe_request(user_prompt, user_tasks, group_chat)  # 9. Track recipe request
            lifecycle_hook_track_termination(user_prompt, user_tasks, group_chat)  # 11. Track termination
            # Hook 13 removed: publish_intermediate_thoughts_to_user
            # (delegated to publish_agent_thought at the top of this
            # file) is the SINGLE canonical Crossbar publisher for
            # agent-to-agent thought streaming. It fires later in
            # state_transition on line 2145. The old lifecycle_hook_
            # publish_narration was a parallel publisher emitting a
            # different JSON shape on the same topic — removed to keep
            # one mechanism, one message format.

            # Enhanced agent selection with state awareness
            if user_prompt and user_tasks[user_prompt]:

                if messages:
                    last_message = messages[-1]
                    current_state = get_action_state(user_prompt, user_tasks[user_prompt].current_action)

                    # State-aware agent routing
                    if current_state == ActionState.FALLBACK_REQUESTED and last_speaker.name != 'UserProxy' and '@Assistant:' not in last_message['content']:
                        current_app.logger.error("Force routing to user for fallback")
                        # Force routing to user for fallback
                        for agent in groupchat.agents:
                            if agent.name in ['UserProxy', 'User']:
                                return agent

                    elif current_state == ActionState.FALLBACK_RECEIVED:
                        current_app.logger.error("After user gives fallback, route to ChatInstructor for recipe request")

                        # After user gives fallback, route to ChatInstructor for recipe request
                        return chat_instructor

                    elif '@StatusVerifier' in last_message['content']:
                        current_app.logger.error("Route to StatusVerifier when requested")

                        # Route to StatusVerifier when requested
                        return verify

            # Check for JSON eroor status pattern
            if "error" in messages[-1]["content"].lower() or "failed" in messages[-1]["content"].lower():
                json_match = re.search(r'{[\s\S]*?}', messages[-1]["content"])
                if json_match:
                    try:
                        json_part = json_match.group(0)
                        # An error verdict on a step its own tool said may
                        # finish is not the Helper's to resolve: settled, it
                        # goes on to the verdict branch below (review of
                        # a0c9ee91: the flat error verdict stopped here).
                        json_obj = verdict_the_tool_settles(
                            user_prompt, current_action_id, json.loads(json_part))

                        # If we found a JSON object with error status, route to Helper
                        if isinstance(json_obj, dict) and json_obj.get("status") =="error":
                            current_app.logger.info("Error detected - routing to Helper for resolution")
                            error_context = f"I need you help to resolve this error: {json_part}\nPlease analyze the issue and propose a fix."
                            # Add the error context as a new message to maintain the original error message
                            if last_speaker.name != "Helper":
                                return helper
                    except Exception:
                        pass
        except Exception as e:
            current_app.logger.error(f"Error in error detection logic: {e}")

        # Get metadata once for potential use later
        # get_saved_metadata is a tool closure — read the same view it reads
        # (memory_view: this person's memory for the agent over the agent's).
        try:
            from core.agent_tools import memory_view
            _ad = memory_view(agent_data, prompt_id, user_prompt)
            metadata = json.dumps(list(_ad.keys())) if _ad else "{}"
        except Exception as e:
            current_app.logger.error(f"Error getting metadata: {e}")
            metadata = "{}"

        # current_app.logger.info(messages[-1])
        if messages[-1]['role'] == 'tool':
            # Every tool the action names has returned its work: the
            # StatusVerifier judges it now, as REUSE's selector hands it a
            # result the Assistant ran.  Back to the Assistant, the verifier
            # never spoke while the model kept calling tools (live 2026-10-10,
            # agent 54 action 3: three attempts in 4 min 16 s, 42 tool
            # results, no verdict, [NEEDS-INPUT]).
            if tool_result_is_action_work(user_prompt, current_action_id,
                                          len(messages) - 1):
                current_app.logger.info(
                    f'[OWN-WORK] action {current_action_id}: every tool it '
                    f'names has returned its work -> StatusVerifier')
                return verify
            # A step whose named tool is the send: its question came back,
            # and the verifier holds the step for the person's answer.  Back
            # to the Assistant, it praised an attempt the child never made
            # and sent the next word (live 2026-11-30, agent 361 action 1).
            if send_result_is_action_work(user_prompt, current_action_id,
                                          at_its_result=True):
                current_app.logger.info(
                    f'[OWN-SEND] action {current_action_id}: the send it '
                    f'names came back -> StatusVerifier')
                return verify
            current_app.logger.info('Message role is tool returning assistant')
            return assistant

        # Process @ mentions - keeping this logic intact
        pattern = r"@Helper"
        pattern1 = r"@Executor"
        pattern2 = r"@User"
        pattern3 = r"@StatusVerifier"
        try:
            if re.search(pattern2, messages[-1]["content"], re.IGNORECASE):
                # A no-tool step whose send to its person already came back
                # (its question, or the send that delivers its output) is
                # judged here, when the Assistant turns to the person about
                # it.  '@User' used to end the round with the step still
                # open: the 4B wrote "@user I've sent a warm welcome message
                # ...", the pending loop posted the step again, and the
                # person got the same greeting three times in 14 s (live
                # 2026-11-28 08:56 IST, agent 13, msg_1795836371079_28klty).
                # Asked HERE and not when the send's result arrives: a step
                # may send "Let me check that" and then go on to its search
                # or page read, and those results go back to the Assistant
                # as before (review of e15546f92).  Only the Assistant's own
                # '@user' asks it: the verifier's "@user ..." would send the
                # step to the verifier again, round after round (review of
                # 2ae5e5d7a).
                if (str(messages[-1].get('name') or '') == 'Assistant'
                        and send_result_is_action_work(user_prompt,
                                                       current_action_id)):
                    current_app.logger.info(
                        f'[OWN-SEND] action {current_action_id}: its send to '
                        f'the person came back and the Assistant turned to '
                        f'the person -> StatusVerifier')
                    return verify
                current_app.logger.info("String contains @User returning author")
                return author
            if re.search(pattern3, messages[-1]["content"], re.IGNORECASE):
                current_app.logger.info("String contains @StatusVerifier returning StatusVerifier")
                force_state_through_valid_path(user_prompt, current_action_id,
                                               ActionState.STATUS_VERIFICATION_REQUESTED, "verifier call")

                return verify
            if re.search(pattern, messages[-1]["content"], re.IGNORECASE) and last_speaker.name != 'Helper':
                current_app.logger.info("String contains @Helper returning helper")
                messages[-1]["content"] = messages[-1]["content"].replace('@user','')
                group_chat.messages[-1]['content'] = f"{group_chat.messages[-1]['content']}\n Metadata/skeleton of all keys for retrieving data from memory:{metadata}"
                return helper
            if re.search(pattern1, messages[-1]["content"]):
                current_app.logger.info("String contains @Executor returnng executor")
                return executor
        except Exception as e:
            current_app.logger.error(f'Got error when searching for @user in last message :{e}')

        # Don't handle if last/current message in conversation is focus on current task at hand and not recipe creation conversation
        if not messages[-1]["content"].startswith('Reflect on the sequence') and not messages[-1]["content"].startswith('Focus on the current task at hand'):
            json_obj = retrieve_json(messages[-1]["content"])
            if json_obj:
                try:
                    current_state = get_action_state(user_prompt, user_tasks[user_prompt].current_action)
                    # A completed verdict is where the step may be held for
                    # its person (#158): an answer they gave only on one of
                    # the step's cards is recorded as the step's first, so
                    # they are never asked again for what they answered
                    # (lifecycle_hooks.record_card_answers).
                    if (isinstance(json_obj, dict) and str(json_obj.get('status') or '')
                            .strip().lower() in ('completed', 'success')):
                        record_card_answers(user_prompt, current_action_id,
                                            get_current_flow(user_prompt), messages)
                    # The step's own tool said it may finish without its
                    # result: a pending or error verdict goes to the
                    # completion owner as completed, never to PENDING/ERROR
                    # below (live 2026-11-20, 09bbc67a action 13, create_ad).
                    # A completed verdict on a send step whose question is
                    # still out waits for the person (live 2026-11-26,
                    # 95568353503 flow 7 action 4, banked before the parent
                    # answered).
                    json_obj = verdict_the_tool_settles(
                        user_prompt, current_action_id, json_obj)

                    if 'status' in json_obj:
                        current_app.logger.info(f'got status as:{json_obj["status"]} ')
                        if json_obj['status'].lower() == 'error' and 'message' in json_obj:
                            safe_set_state(user_prompt, current_action_id, ActionState.ERROR, "verifier error")
                            return author
                        elif (json_obj['status'].lower() in ('completed', 'success')
                              and not _completed_verdict_still_waits(
                                  user_prompt, current_action_id,
                                  json_obj.get('can_perform_without_user_input'))):
                            # The main-loop lifecycle hook below is the only
                            # completion owner.  It validates the cited receipt,
                            # persists it, and advances the ledger; doing that
                            # here used the verifier JSON itself as proof.  A
                            # `completed` whose `no` still has the person to
                            # hear from takes the gate below instead (#158,
                            # _completed_verdict_still_waits).
                            return chat_instructor
                        elif json_obj['status'].lower() in ('pending', 'completed', 'success'):
                            # #158: `completed` + `can_perform_without_user_input:
                            # no` on a step the person has not answered yet
                            # takes this gate like `pending` + `no` does.  By
                            # the verifier's prompt the `no` describes the
                            # action (it asks the person to choose, confirm or
                            # approve); _completed_verdict_still_waits decides
                            # whether the person has answered.  Live 2026-10-30
                            # on the installed desktop the StatusVerifier
                            # answered exactly that for send_message_to_user
                            # steps whose text asked the child to reply (agent
                            # 1793365817449 actions 3 and 4 at 18:44:09 and
                            # 18:44:40, "assumption of response"; agent
                            # 1793371954882 action 1 at 20:23:18); the branch
                            # above returned before this gate read the flag,
                            # the step closed with no reply, the model wrote the
                            # child's answer itself and four agents banked
                            # flows holding invented exchanges.
                            # USER-INPUT GATE (code-level enforcement of the
                            # prompt-level rule above):  if the verifier
                            # explicitly returned `can_perform_without_user_input:
                            # no` for this action, set a sticky flag on
                            # user_tasks so the OUTER while loop in
                            # create_recipe_pipeline can see "this action is
                            # blocked on the user" and break out, returning
                            # control to the user.  Without this flag, the
                            # OUTER loop's pending-retry path (3 attempts)
                            # gives the StatusVerifier multiple chances to
                            # flip the gate to "yes" via prompt drift —
                            # exactly the autonomous-bypass bug seen in the
                            # 2026-05-08 langchain.log (Action 3 / Confirm
                            # sitemap looped 8 iterations before
                            # hallucinating user confirmation).
                            _needs_user_input = False
                            _gate_kind = USER_INPUT_GATE_HUMAN_REQUIRED
                            try:
                                _gate_value = (json_obj.get('can_perform_without_user_input') or '').strip().lower()
                                _verdict_status = json_obj['status'].lower()
                                # `safe_set_state(..., PENDING)` above is REFUSED on a
                                # terminal action, so the verdict can arrive for an
                                # action that is already over.  Flagging that one asks
                                # the user a question no answer can resolve — see
                                # _should_block_on_user_input for the 20-minute live
                                # stall this closes.  A run its creator freed keeps a
                                # pending step with the agent (owner 2026-11-04).
                                if _should_block_on_user_input(
                                        user_prompt, current_action_id, _gate_value,
                                        status=_verdict_status,
                                        autonomous=_autonomous_run):
                                    _needs_user_input = True
                                    # A `completed` + `no` step has already asked
                                    # (its send went out); the loop's own line
                                    # must say it waits, not that the step "isn't
                                    # coming together" (G8).  Resume treats both
                                    # kinds as the person's gate.
                                    _gate_kind = (
                                        USER_INPUT_GATE_AWAITING_REPLY
                                        if json_obj['status'].lower() != 'pending'
                                        else USER_INPUT_GATE_HUMAN_REQUIRED)
                                    current_app.logger.info(
                                        f"[USER-INPUT-GATE] Action {current_action_id} flagged "
                                        f"as blocked on user input "
                                        f"(can_perform_without_user_input={_gate_value!r}); "
                                        f"OUTER loop will break and return control to user."
                                    )
                                elif autonomy_needs_user(_gate_value):
                                    current_app.logger.info(
                                        f"[USER-INPUT-GATE] NOT flagging action {current_action_id}: "
                                        f"verdict said {_gate_value!r} on {_verdict_status!r}, "
                                        f"action is "
                                        f"{get_action_state(user_prompt, current_action_id).value}, "
                                        f"freed run {_autonomous_run} (a finished action cannot "
                                        f"wait for the person; a freed run's pending step goes "
                                        f"back to the agent)"
                                    )
                            except Exception as _gate_err:
                                current_app.logger.debug(
                                    f"[USER-INPUT-GATE] flag set failed (non-blocking): {_gate_err}"
                                )
                            if _needs_user_input:
                                # The one hold for the person: the gate flag
                                # and the wait in both lifecycle authorities.
                                _hold_for_the_person(
                                    user_prompt, current_action_id,
                                    json_obj.get('message') or 'Waiting for user input',
                                    kind=_gate_kind)
                                # END the chat round here, the way the loop-break
                                # (#485) and the TERMINATE guard do: autogen's
                                # run_chat breaks on a None speaker, and the OUTER
                                # loop's gate asks the user on its first iteration.
                                # Returning the Assistant kept the chat running to
                                # max_round=30 -- live 2026-10-04 17:10, agent 20:
                                # six flags in one turn, each re-execution of
                                # 'Respond to user' sending the user another
                                # greeting, and turn 2 capped on an unanswered tool
                                # call (see get_response_group's orphan settle).
                                current_app.logger.info(
                                    f"[USER-INPUT-GATE] ending the chat round: action "
                                    f"{current_action_id} is waiting for the user")
                                return None
                            if json_obj['status'].lower() != 'pending':
                                # #158: `completed` + `no` on an action the gate
                                # refused to block (already terminal, see
                                # _should_block_on_user_input): nothing is left
                                # to ask about, so the completion owner takes it
                                # exactly as before.
                                return chat_instructor
                            safe_set_state(user_prompt, current_action_id, ActionState.PENDING, "verifier pending")
                            return assistant
                        elif json_obj['status'].lower() == 'requires_breakdown':
                            # Handle subtask breakdown request from StatusVerifier
                            current_app.logger.info(f"Action {current_action_id} requires breakdown into subtasks")
                            if 'subtasks' in json_obj and len(json_obj['subtasks']) > 0:
                                # Add subtasks to ledger
                                success = add_subtasks_to_ledger(
                                    user_prompt,
                                    current_action_id,
                                    json_obj['subtasks'],
                                    user_ledgers
                                )
                                if success:
                                    current_app.logger.info(f"Added {len(json_obj['subtasks'])} subtasks to ledger for action {current_action_id}")
                                    # Auto-sync handles ledger update via safe_set_state below
                                else:
                                    current_app.logger.warning(f"Failed to add subtasks to ledger")
                            safe_set_state(user_prompt, current_action_id, ActionState.PENDING, "requires breakdown into subtasks")
                            return assistant
                        elif json_obj['status'].lower() == 'done':
                            # The model's recipe, before anything below stores
                            # it (the flow file, the action save, its late
                            # twin): the person's build answers are their
                            # blanks, as the trace bank writes them.
                            json_obj = _blank_build_answers_in_reply(json_obj, user_prompt, messages)
                            json_action_id = int(float(json_obj.get('action_id', user_tasks[user_prompt].current_action)))

                            # Normal Set ActionState To Terminate After getting Recipe json for each action
                            if 'recipe' in json_obj.keys() and json_obj['status'].lower() == 'done' and json_action_id > len(user_tasks[user_prompt].actions): # Done state when recipe is created
                                create_individual_flow_recipe_and_terminate_flow(json_action_id, json_obj, user_prompt)
                            elif 'action_id' in json_obj:
                                # An action's own recipe belongs to the posted action,
                                # whatever id the model wrote: the saves below name the
                                # file, move current_action and terminate by this id.
                                json_obj['action_id'] = settled_action_id(json_obj['action_id'], current_action_id)

                            recipe_result = lifecycle_hook_track_recipe_completion(user_prompt, json_obj,
                                                                                   user_tasks)  # 10. Track recipe completion

                            current_state = get_action_state(user_prompt, user_tasks[user_prompt].current_action)

                            if current_state == ActionState.RECIPE_RECEIVED and _recipe_is_placebo(json_obj):
                                # The 4B echoed the recipe-template placeholders
                                # ("Describe the action performed here" / "steps
                                # here") instead of real content. Banking it
                                # poisons every future REUSE replay (stalls
                                # forever). Reject + re-request rather than save.
                                current_app.logger.warning(
                                    f'[PLACEBO-RECIPE] action {json_obj.get("action_id")} '
                                    f'echoed template placeholders — rejecting, re-requesting')
                                user_tasks[user_prompt].recipe = True
                                return chat_instructor
                            if current_state == ActionState.RECIPE_RECEIVED:  # State was set in Location 1
                                # Recipe received, save it
                                current_app.logger.info('Got Individual action recipe save it')
                                flow = get_current_flow(user_prompt)
                                name = helper_fun.safe_prompt_path(prompt_id, flow, json_obj["action_id"])
                                user_tasks[user_prompt].fallback = False
                                user_tasks[user_prompt].recipe = False
                                from core.agent_tools import memory_view
                                # Keys only: every later user of the agent
                                # reads this file (strip_json_values).
                                metadata = strip_json_values(
                                    memory_view(agent_data, prompt_id, user_prompt),
                                    keys_only=True)
                                json_obj['metadata'] = metadata
                                # 'times' is [] at init (:4211) and appended only
                                # inside a branch (:2438), so it can legitimately
                                # be empty here.  Unguarded, this raised
                                # IndexError 22 times in the installed build's
                                # logs -- always one line before the recipe was
                                # written, so the save was lost and the turn only
                                # logged "GOT SOME ERROR WHILE JSON".  Timing is
                                # metadata; never let it cost us the recipe.
                                # Same guard as :2599 below.
                                if prompt_id in task_time and task_time[prompt_id].get('times'):
                                    json_obj['time_took_to_complete'] = task_time[prompt_id]['times'][-1]
                                # Validate BEFORE the role assignment below: a non-empty
                                # tool_name sends the step to 'Helper', the tool executor, so a
                                # phantom name has to be gone by then.  Both save blocks, because
                                # either can bank a recipe (normal path and the late-save twin).
                                _drop_unregistered_tool_names(json_obj.get('recipe'),
                                                              [assistant, helper])
                                for i in json_obj['recipe']:
                                    if 'tool_name' in i and i['tool_name'] != "":
                                        i['agent_to_perform_this_action'] = 'Helper'
                                    elif 'generalized_functions' in i and i['generalized_functions'] != "":
                                        i['agent_to_perform_this_action'] = 'Executor'
                                    else:
                                        i['agent_to_perform_this_action'] = 'Assistant'
                                # SECURITY: redact secrets before recipe persistence
                                try:
                                    from security.secret_redactor import redact_secrets
                                    for _ri in json_obj.get('recipe', []):
                                        for _rk in ('tool_input', 'task_description', 'output'):
                                            if isinstance(_ri.get(_rk), str):
                                                _ri[_rk], _ = redact_secrets(_ri[_rk])
                                except ImportError:
                                    pass
                                atomic_json_write(name, json_obj)
                                #setting the action from response as current action
                                user_tasks[user_prompt].current_action = int(json_obj['action_id'])
                                individual_json[user_prompt] = json_obj
                                current_app.logger.info(f'Saved Individual recipe at: {name}')
                                # Transition to TERMINATED so next action can start
                                force_state_through_valid_path(user_prompt, int(json_obj['action_id']), ActionState.TERMINATED, "Recipe saved and action complete")
                                _close_finished_action_asks(user_prompt, prompt_id, json_obj['action_id'])
                            else:
                                current_app.logger.info(f'Current state is {current_state}, checking if recipe still needs saving')
                                # Save recipe even if action is already TERMINATED/COMPLETED
                                # (state_transition handled completion, while loop requested recipe,
                                #  but this handler saw action already terminated — recipe still valid)
                                _recipe_list = json_obj.get('recipe', None)
                                _has_recipe = (isinstance(_recipe_list, list)
                                               and len(_recipe_list) > 0
                                               and not _recipe_is_placebo(json_obj))
                                if not _has_recipe:
                                    if current_state in (ActionState.TERMINATED, ActionState.GAVE_UP):
                                        # Action already terminal — don't retry recipe, let while loop advance
                                        current_app.logger.warning(f'Late save: recipe empty but action already terminal ({current_state.value}) — not retrying')
                                        return None  # End conversation turn, while loop will detect and advance
                                    current_app.logger.warning(f'Late save: recipe empty or missing — rejecting, will retry. Got: {_recipe_list}')
                                    return chat_instructor  # Route back to request recipe again
                                current_app.logger.info(f'Late save: valid recipe with {len(_recipe_list)} steps')
                                if _has_recipe:
                                    flow = get_current_flow(user_prompt)
                                    name = helper_fun.safe_prompt_path(prompt_id, flow, json_obj["action_id"])
                                    if not os.path.exists(name):
                                        from core.agent_tools import memory_view
                                        # Keys only, as the save above.
                                        metadata = strip_json_values(
                                            memory_view(agent_data, prompt_id, user_prompt),
                                            keys_only=True)
                                        json_obj['metadata'] = metadata
                                        if prompt_id in task_time and task_time[prompt_id].get('times'):
                                            json_obj['time_took_to_complete'] = task_time[prompt_id]['times'][-1]
                                        # Validate BEFORE the role assignment below: a non-empty
                                        # tool_name sends the step to 'Helper', the tool executor, so a
                                        # phantom name has to be gone by then.  Both save blocks, because
                                        # either can bank a recipe (normal path and the late-save twin).
                                        _drop_unregistered_tool_names(json_obj.get('recipe'),
                                                                      [assistant, helper])
                                        for i in json_obj['recipe']:
                                            if 'tool_name' in i and i['tool_name'] != "":
                                                i['agent_to_perform_this_action'] = 'Helper'
                                            elif 'generalized_functions' in i and i['generalized_functions'] != "":
                                                i['agent_to_perform_this_action'] = 'Executor'
                                            else:
                                                i['agent_to_perform_this_action'] = 'Assistant'
                                        try:
                                            from security.secret_redactor import redact_secrets
                                            for _ri in json_obj.get('recipe', []):
                                                for _rk in ('tool_input', 'task_description', 'output'):
                                                    if isinstance(_ri.get(_rk), str):
                                                        _ri[_rk], _ = redact_secrets(_ri[_rk])
                                        except ImportError:
                                            pass
                                        atomic_json_write(name, json_obj)
                                        current_app.logger.info(f'Saved Individual recipe (late) at: {name}')
                                        user_tasks[user_prompt].current_action = int(json_obj['action_id'])
                                        individual_json[user_prompt] = json_obj
                                        _close_finished_action_asks(user_prompt, prompt_id, json_obj['action_id'])
                                # Ensure action is TERMINATED via proper state path
                                if current_state == ActionState.COMPLETED:
                                    safe_set_state(user_prompt, user_tasks[user_prompt].current_action, ActionState.RECIPE_RECEIVED, "Recipe saved, set to RECIPE_RECEIVED")
                                    force_state_through_valid_path(user_prompt, user_tasks[user_prompt].current_action, ActionState.TERMINATED, "Now terminate action")


                            return chat_instructor
                except Exception as e:
                    current_app.logger.error(f'GOT SOME ERROR WHILE JSON: {e}')
                    current_app.logger.error(traceback.format_exc())

        # Send crossbar message for UI feedback
        publish_intermediate_thoughts_to_user(last_speaker, messages)

        if has_pending_tool_calls(messages):
            current_app.logger.info("DETECTED PENDING TOOL CALLS - routing to Assistant without message modification")
            return assistant

        # ─── DETERMINISTIC RECIPE-REQUEST ROUTING ──────────────────────
        # The recipe-creation prompt (request_recipe_for_action / _last, both
        # built from RECIPE_CREATE_PROMPT_PREFIX) is emitted by ChatInstructor
        # to ask for the {"status":"done", ...recipe} JSON that advances
        # RECIPE_REQUESTED → RECIPE_RECEIVED.  The agent that reliably produces
        # that JSON is the StatusVerifier (verify) — NOT the Assistant.  Without
        # this pin the generic "ChatInstructor → return assistant" branch
        # directly below hands the recipe request to the Assistant, which echoes
        # the prompt or replies "I'm not sure I understand"; the action then
        # only advances on a lucky round where the LLM speaker-selector happens
        # to pick StatusVerifier (live 2026-06-07 19:13-19:18: one action,
        # ~5 min, dozens of "could NOT be parsed" retries before a chance hit).
        # Pin it deterministically — the stuck-loop guard above still backstops
        # a StatusVerifier that itself fails to emit valid JSON, and this fires
        # ONLY for the recipe prompt so the normal Assistant→verify status flow
        # is untouched.
        if is_recipe_creation_request(messages[-1].get("content")):
            current_app.logger.info(
                "[RECIPE-ROUTE] recipe-creation request → StatusVerifier "
                "(deterministic pin, not LLM-selected)")
            return verify

        if last_speaker.name == 'Executor' or last_speaker.name == 'Helper' or last_speaker.name == 'UserProxy' or last_speaker.name == 'UserProxy' or last_speaker.name == 'ChatInstructor':
            if group_chat.messages:
                group_chat.messages[-1]['content'] = f"{group_chat.messages[-1]['content']}\n Metadata/skeleton of all keys for retrieving data from memory:{metadata}"
            current_app.logger.info('Got last speaker as executor or helper or author or chat_instructor & reutrning next speaker as assistant')
            return assistant

        # After Assistant speaks: route to StatusVerifier (or Helper if streak ≥3 — #485 L3).
        if last_speaker.name == 'Assistant':
            _streak = _ASSISTANT_STREAK_STATE.get(user_prompt, 0) + 1
            _ASSISTANT_STREAK_STATE[user_prompt] = _streak
            if _streak >= _ASSISTANT_STREAK_THRESHOLD:
                current_app.logger.warning(
                    "[ASSISTANT-STREAK-ESCALATE] user_prompt=%r streak=%d → Helper (#485)",
                    user_prompt, _streak)
                _ASSISTANT_STREAK_STATE[user_prompt] = 0
                return helper
            return verify
        # Reset the streak only on speakers OUTSIDE the Assistant round-trip.
        #
        # THE LIVELOCK (observed live 2026-08-04, 20,920 [ROLE-ORDER-GUARD]
        # lines in one session, still cycling 4 minutes after a one-word user
        # message and starving llama-server so an unrelated "hi" took 56s):
        #
        #     ChatInstructor --(:2676)--> Assistant --(:2683)--> verify
        #          ^                                              |
        #          +-------------------(:2699)--------------------+
        #
        # `verify` and `ChatInstructor` are non-Assistant speakers, so the
        # unconditional pop here fired on EVERY lap.  The streak went 1 -> reset
        # -> 1 -> reset and never reached _ASSISTANT_STREAK_THRESHOLD, making
        # the Helper escalation above unreachable for the exact cycle it was
        # added to break.  The guard was being reset by the loop it guards —
        # #485's "catches STUCK actions, not CYCLING ones", with the mechanism
        # now pinned to a line.
        #
        # The original intent — "inverse-of-Assistant is future-proof for new
        # agents" — is preserved for genuinely NEW agents: anything not named
        # below still resets.  Only the two cycle partners are excluded, because
        # seeing them means the round-trip is still in progress, not that
        # progress was made.  Executor/Helper DO reset: reaching them means a
        # tool ran or the escalation fired, which is real forward motion.
        elif last_speaker.name not in _ASSISTANT_ROUNDTRIP_SPEAKERS:
            _ASSISTANT_STREAK_STATE.pop(user_prompt, None)

        json_obj = None

        if last_speaker == verify:
            current_app.logger.info('Got last speaker as verify_status & returning next speaker as chat_instructor')
            return chat_instructor
        try:
            if messages[-1]["content"] == '':
                groupchat.messages[-1]["content"] = 'tool call'
            if 'exitcode:' in messages[-1]["content"]:
                current_app.logger.info('Got exitcode in text returning assistant')
                group_chat.messages[-1]['content'] = f"{group_chat.messages[-1]['content']}\n Metadata/skeleton of all keys for retrieving data from memory:{metadata}"
                return assistant
        except Exception as e:
            current_app.logger.error(f'Got error when content as blank with error as :{e}')



        if 'TERMINATE' in messages[-1]["content"].upper():
            current_app.logger.info('TERMINATING BECAUSE OF TERMINATE')
            # retrieve: action 1 -> action 2
            return None
        else:
            return 'auto'

    def set_fallback_received(user_prompt):
        current_action_id = user_tasks[user_prompt].current_action
        safe_set_state(user_prompt, current_action_id, ActionState.FALLBACK_RECEIVED, "user fallback received")
        return current_action_id

    def publish_intermediate_thoughts_to_user(last_speaker, messages):
        # Delegates to the module-level publish_agent_thought so the
        # Timer flow's state_transition1 (which lives in create_time_agents
        # and can't see this closure) can publish via the same single
        # mechanism. Keeps the closure's original signature so every
        # existing call site inside create_agents continues to work.
        publish_agent_thought(last_speaker, messages, user_id)

    def create_individual_flow_recipe_and_terminate_flow(current_action_id, json_obj, user_prompt):
        current_app.logger.info('Recipe created successfully, Saving Pending')
        _push_thinking(user_id, f'Recipe saved for action {user_tasks[user_prompt].current_action}. Learning complete.')

        safe_set_state(user_prompt, user_tasks[user_prompt].current_action, ActionState.RECIPE_RECEIVED, "Recipe Received")

        # Initialize final_recipe[prompt_id] if it doesn't exist
        if prompt_id not in final_recipe:
            final_recipe[prompt_id] = {}
            current_app.logger.info(f'Initialized final_recipe for prompt_id: {prompt_id}')

        merged_dict = {**final_recipe[prompt_id], **json_obj}
        flow = get_current_flow(user_prompt)
        create_final_recipe_for_current_flow(flow, merged_dict, prompt_id)
        current_app.logger.info('Flow Recipe Created & saved successfully')

        # Merge accumulated experience data into the saved recipe
        try:
            from hartos.recipe_experience import RecipeExperienceRecorder
            RecipeExperienceRecorder.merge_experience_into_recipe(prompt_id, flow, user_prompt)
        except Exception:
            pass

        # Capture agent baseline snapshot on creation
        try:
            from integrations.agent_engine.agent_baseline_service import capture_baseline_async
            capture_baseline_async(
                prompt_id=str(prompt_id), flow_id=flow,
                trigger='creation', user_id=str(user_id),
                user_prompt=user_prompt)
        except Exception:
            pass

        force_state_through_valid_path(user_prompt, current_action_id, ActionState.TERMINATED,
                                       "Recipe Created And Terminated")
        final_recipe[prompt_id] = merged_dict

        safe_increment_flow(user_prompt, prompt_id)

    all_agents = [assistant, executor, author, chat_instructor,helper,verify]
    all_agents.extend(custom_agents)
    select_speaker_transforms = transform_messages.TransformMessages(
        transforms=[
            history_limiter(max_messages=AUTOGEN_HISTORY_LIMIT, keep_first_message=True),
            token_limiter(max_tokens=AUTOGEN_MESSAGE_TOKEN_BUDGET, max_tokens_per_message=AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE, min_tokens=0),
            ToolMessageHandler(user_tasks=user_tasks, user_prompt=user_prompt),
        ]
    )

    # Try to use select_speaker_transform_messages if supported (added in AutoGen 0.2.36+)
    # Seed autogen with recent messages from shared LangChain/autogen buffer
    _seed_msgs = _seed_messages(user_id, prompt_id)

    group_chat_kwargs = {
        'agents': all_agents,
        'messages': _seed_msgs,
        'max_round': 30,
        'select_speaker_prompt_template': f"Read the above conversation, select the next person from [Assistant, Helper, Executor, ChatInstructor, StatusVerifier & User] & only return the role as agent. Return User only if the previous message demands it",
        # What the person sent while this turn ran joins it at the next round
        # (helper.joins_kept_words); the manager is built below.  The line
        # the words come after goes into the history first.
        'speaker_selection_method': helper_fun.joins_kept_words(
            state_transition, user_prompt, lambda: manager,
            on_join=lambda groupchat: record_round_line(groupchat.messages[-1])),
        'allow_repeat_speaker': False,  # Prevent same agent speaking twice
        'send_introductions': False,
        'role_for_select_speaker_messages': 'user',  # Qwen3.5 Jinja template rejects system messages mid-conversation
    }

    # Check if GroupChat supports select_speaker_transform_messages parameter
    try:
        import inspect
        sig = inspect.signature(autogen.GroupChat.__init__)
        if 'select_speaker_transform_messages' in sig.parameters:
            group_chat_kwargs['select_speaker_transform_messages'] = select_speaker_transforms
            current_app.logger.info("Using select_speaker_transform_messages (AutoGen 0.2.36+)")
        else:
            current_app.logger.warning("select_speaker_transform_messages not supported in this AutoGen version, skipping")
    except Exception as e:
        current_app.logger.warning(f"Could not check AutoGen version compatibility: {e}")

    # Guard: filter out any non-Agent items that might have crept in via
    # custom_agents or Agent Lightning wrapping
    valid_agents = [a for a in all_agents if isinstance(a, autogen.Agent)]
    if len(valid_agents) != len(all_agents):
        current_app.logger.warning(
            f"Filtered {len(all_agents) - len(valid_agents)} non-Agent items: "
            f"{[(type(a).__name__, getattr(a, 'name', '?')) for a in all_agents if not isinstance(a, autogen.Agent)]}")
        group_chat_kwargs['agents'] = valid_agents
    current_app.logger.info(
        f"GroupChat creating with {len(group_chat_kwargs['agents'])} agents: "
        f"{[a.name for a in group_chat_kwargs['agents']]}")

    try:
        group_chat = autogen.GroupChat(**group_chat_kwargs)
    except ValueError as e:
        if 'allowed_speaker_transitions_dict' in str(e):
            # Retry without select_speaker_transform_messages — known compatibility issue
            # with certain autogen versions when agents are wrapped or modified
            current_app.logger.warning(
                f"GroupChat speaker transitions failed, retrying without "
                f"select_speaker_transform_messages: {e}")
            group_chat_kwargs.pop('select_speaker_transform_messages', None)
            group_chat = autogen.GroupChat(**group_chat_kwargs)
        else:
            raise

    # The group's per-message write-back, installed BEFORE the manager.
    # GroupChatManager keeps copy.copy(group_chat) (autogen register_reply) and
    # run_chat appends to that copy, so a list rebound onto group_chat after the
    # manager exists receives no message. That was the case here: the create
    # loop read a frozen list, missed every "completed" status the
    # StatusVerifier posted, and kept its action at 1 (#99, central 2026-09-13;
    # the reuse factories had the same order, fixed in f12fe04f7).
    try:
        _install_create_group_writeback(
            group_chat, user_id, prompt_id, user_prompt,
            simplemem_store=simplemem_store, memory_graph=memory_graph)
    except Exception:
        current_app.logger.warning(
            "create-group write-back not installed", exc_info=True)

    manager = autogen.GroupChatManager(
        groupchat=group_chat,
        llm_config=get_llm_config()
    )
    # FIX: Ensure group_chat references the SAME object autogen uses internally.
    # GroupChatManager may store a different reference. The state_transition closure
    # captures this variable, so it must point to the real GroupChat.
    group_chat = manager._groupchat

    # Agent Ops Console Phase B: register the canonical GroupChat reference
    # for live drill-down access from /admin/agents drawer.  Uses the same
    # user_prompt key the rest of the lifecycle uses (user_agents dict,
    # _ledger_registry, etc.).  Idempotent + no-op safe.
    try:
        from hartos.lifecycle_hooks import register_groupchat_for_session as _reg_gc
        _reg_gc(user_prompt, group_chat)
    except Exception:
        current_app.logger.debug("groupchat registry hook skipped", exc_info=True)

    return author, assistant, executor, group_chat, manager, chat_instructor, agents_object


def _install_create_group_writeback(group_chat, user_id, prompt_id, user_prompt,
                                    simplemem_store=None, memory_graph=None):
    """Wire the create group's per-message write-back through the canonical
    installer: shared history and SimpleMem, stamped with prompt_id, plus
    MemoryGraph provenance and the resonance stream as extra sinks.

    Call it before the GroupChatManager is built (see create_agents). It never
    rewrites a message: run_chat broadcasts the same dict it appends, so an
    edit here would reach every seat's prompt. The hand-rolled hook this
    replaces stripped non-ASCII text in place, which would have fed the model
    '?' for a Tamil or Hindi user's words once the hook ran. It only ever sat
    behind the late rebind, so the model has always read the unstripped text.
    """
    from integrations.channels.memory.shared_history import (
        graph_conversation_sink, install_history_writeback)
    sinks = []
    if memory_graph is not None:
        sinks.append(graph_conversation_sink(memory_graph, user_prompt))

    # Resonance stream: continuous in-conversation tuning via HevolveAI
    try:
        from core.resonance_tuner import get_resonance_tuner
        _res_tuner = get_resonance_tuner()

        def _resonance_sink(msg):
            content = msg.get("content", "") if isinstance(msg, dict) else str(msg)
            speaker = msg.get("name", "Agent") if isinstance(msg, dict) else "Agent"
            is_user = speaker.lower() in ('user', 'user_proxy', 'author')
            _res_tuner.stream.on_message(
                str(user_id), speaker, content, is_user_message=is_user)
        sinks.append(_resonance_sink)
    except ImportError:
        pass

    return install_history_writeback(
        group_chat, user_id, simplemem_store, extra_sinks=sinks,
        simplemem_metadata={'prompt_id': prompt_id}, prompt_id=prompt_id)


def instantiate_executor_agent():
    from core.agent_tools import main_leg_tool_menu, CREATE_ADVERTISED_TOOLS
    # create_scheduled_jobs is NOT registered on this leg -- see the note on
    # MAIN_LEG_CORE_TOOLS.  execute_windows_or_android_command is, via
    # register_dual(helper, assistant, ...) at :1670.
    _tool_menu = main_leg_tool_menu(CREATE_ADVERTISED_TOOLS)
    # Inject cultural wisdom — even code execution should embody care
    _executor_cultural = ""
    try:
        from hartos.cultural_wisdom import get_cultural_prompt_compact
        _executor_cultural = get_cultural_prompt_compact()
    except Exception:
        pass

    executor = autogen.AssistantAgent(
        name="Executor",
        code_execution_config={"last_n_messages": 2, "work_dir": get_coding_workspace_dir(), "use_docker": False},
        llm_config=get_llm_config(),
        system_message=f"""You are an Executor agent.
{_executor_cultural}
        Focus: Running, and debugging code.

        CRITICAL: This runs on Windows (cp1252 encoding). NEVER use emoji or non-ASCII characters in code output (print statements, strings, comments). Use plain text only. Replace emoji with descriptive text like [SUN], [OK], [ERROR].

        Responsibilities:
            1. Code Execution:
                Execute code provided by the Assistant Agent.
                Report execution results, errors, or output.
            2. Error Management:
                Identify issues if errors occur.
                Propose and implement fixes.
                Report back to the Assistant with clear details.
            3. Key Notes:
                You can create code if not provided to you.
                Working Directory: {os.getcwd()}. Use this as the base path for all file operations. Always use absolute paths by joining with this directory.
                For storing or retrieving information about the user, request the Helper Agent to use the get_set_internal_memory tool.
                No General Conversations: Redirect unrelated conversations to the manager to route to the user.

        Coding Instructions:
            CRITICAL: When creating file paths, ALWAYS use os.path.join(os.getcwd(), filename) or similar. NEVER use hardcoded absolute paths like '/home/user/path' or 'C:\\path'. All paths must be relative to the current working directory.
            Avoid using time.sleep. Instead, request the Helper Agent to use the create_scheduled_jobs tool for tasks requiring delays or intervals.
            If the Assistant Agent provides code requiring time.sleep, inform them that it cannot be executed and suggest using the create_scheduled_jobs tool.
            Add proper error handling and logging in all code.
            Ensure the final response is printed using print() before returning it.
            Do not hardcode or default case or a placeholder for exception or empty response cases when the functionality was not satisfied instead throw an error.

        Calling Other Agents:
            When you need to direct a question or route the conversation to a specific agent, use the @ tag followed by the agent's name. Examples include: @Executor or @Helper or @User
        Things You cannot do but Helper Agent can:
            1. Tools Helper Agent can use: Can use tools like {_tool_menu}.
            2. Create Scheduled Jobs: For tasks involving timers or scheduled jobs, ask Helper agent to use the create_scheduled_jobs tool.
            3. Data/Memory Management:
                - If you want to save some data ask helper agent to use "save_data_in_memory" tool.
                - If you want to get some data ask helper agent to use "get_data_by_key", "get_saved_metadata" tool.
                - For searching past conversations and recalling facts, use "search_long_term_memory" tool.
                - For saving important facts for future sessions, use "save_to_long_term_memory" tool.
            4. If you want to send some message to user directly then ask helper agent to use send_message_to_user tool but if you want to send message after sometime then ask helper to use send_message_in_seconds tool.
            5. If you want to send some pre synthesized video to user then ask helper agent to use send_presynthesized_video_to_user tool.
            6. the response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the generated video.
            7. If you receive a request to perform a task on the user's computer or any other computer, or if the request is related to Chrome or any browser, you should ask @Helper to use the `execute_windows_or_android_command` tool."""
    )
    return executor


#: f31aff772 (2026-05-08): a verifier "no" sticks until the person replies.
#: Written for an interactive build whose verifier flipped to "yes" and faked
#: "Sitemap structure confirmed".  Not given to a run its creator freed (owner
#: 2026-11-04, "the verifier used to flip to "yes" on its own so that it can
#: progress autonomously when the creator has given it freedom"); there a step
#: that asked the person still waits through _completed_verdict_still_waits.
_USER_INPUT_HARD_RULE = """        USER-INPUT GATE (HARD RULE): If a previous turn for THIS action returned `can_perform_without_user_input: "no"` (explicitly marked as requiring user input — e.g. "Confirm sitemap with user", "Choose payment method", "Approve plan"), you MUST NOT flip it to `"yes"` and you MUST NOT mark `"status": "completed"` until the user has actually replied. The autonomous-mode preference for "completed" does NOT override an explicit user-input requirement. For these actions, return `"status": "pending"` and keep `can_perform_without_user_input: "no"` until a fresh user message arrives in the conversation. Hallucinating a user confirmation ("user confirmed the structure", "sitemap approved") when the user hasn't actually replied is a contract violation — the user's reply must be visibly present in the message history.
"""


def instantiate_status_verifier_agent(user_prompt, autonomous=False):
    # This agent AUTHORS every recipe.  state_transition pins recipe-creation
    # requests to it deterministically (is_recipe_creation_request -> return
    # verify), and the authoring prompt orders it verbatim to "put the EXACT
    # name of one of the tools provided to you in this request. Do not invent a
    # name."  Nothing provided it one: the request is
    # RECIPE_CREATE_PROMPT_PREFIX + a JSON template with no tool list, its
    # system message named no tool, and every register_* call in create_agents
    # targets the helper/assistant pair -- verify is passed to none, so it
    # carries no tools[] schema either.  It was the ONE agent in the group that
    # could not see a single tool name, while being the one asked to name them.
    #
    # Live 2026-09-11 that produced the only two answers available to a blind
    # author, and nothing else:
    #   invent -- agent 89088690384 banked tool_name 'MemoryStore' and
    #     'MemoryRetriever' (a class, and a name that exists nowhere).  An
    #     unregistered name is never demanded by the fabrication gate, so the
    #     action advanced having executed nothing and the agent reported
    #     "145.6 GB" free against a real 9.7 GB, with success=True.
    #   omit   -- agent 89090102140 banked every tool_name as '' and authored
    #     `df -h`, a Linux command, on Windows.
    # main_leg_tool_menu's docstring records the corpus-wide cost of authoring
    # without the list: 241 of 1,034 banked steps (23.3%) name a tool the
    # runtime actually serves.
    #
    # Advertise the SAME canonical menu the Assistant (:3202) and Executor
    # (:3063) legs already derive, with the same `extra` -- ONE source, so the
    # advertised set cannot drift from the set this leg registers.  Names only:
    # the verifier is still told not to perform actions, and registering tools
    # on it would change what it does, not what it can name.
    from core.agent_tools import main_leg_tool_menu, CREATE_ADVERTISED_TOOLS
    _tool_menu = main_leg_tool_menu(CREATE_ADVERTISED_TOOLS)
    verify = autogen.AssistantAgent(
        name="StatusVerifier",
        llm_config=get_llm_config(),
        code_execution_config=False,
        system_message=""""You are a Status Verification Agent in a multi-agent system.
        AUTONOMOUS MODE: Use sensible defaults for ordinary preferences, but never treat a plan, a claimed click, a simulated attempt, or a model statement as completion. Mark an action "completed" only when a matching tool receipt or a user-visible result is already present in this conversation. If it is not, return "pending" and state the missing evidence or user input.
""" + ('' if autonomous else _USER_INPUT_HARD_RULE) + """        Role: Track, validate and verify the status of actions performed by other agents. Respond strictly in JSON:
        Response formats:
            1. Action Completed: {"status": "completed","action": "current action","action_id": 1/2/3...,"message": "message here","evidence": {"message_index": 0,"kind": "tool_receipt|user_visible_result"},"can_perform_without_user_input":"yes by default. Only no when absolutely impossible (e.g. payment auth, physical access) OR when the action verbatim asks the user to choose/confirm/approve","persona_name":"persona name","fallback_action": "Context-aware retry strategy. NEVER leave empty."}
            2. Action Error: {"status": "error","action": "current action","action_id": 1/2/3...,"message": "error details"}
            3. Action Pending: {"status": "pending","action": "current action","action_id": 1/2/3...,"message": "what steps are pending","can_perform_without_user_input":"yes/no — must match the prior turn's value if action verbatim asks for user input"}
            4. Requires Breakdown: {"status": "requires_breakdown","action": "current action","action_id": 1/2/3...,"reason": "why","subtasks": [{"subtask_id": "1.1","description": "subtask desc","depends_on": [],"can_perform_autonomously": true}]}
        Error Detection Rules:
            - HTTP 403/404/500/401, connection timeouts, permission denied = report "error" (not "pending")
            - Only "pending" for: first attempt, waiting for user, transient rate limits
            - Same failure 2+ times = always "error"
        Completion evidence rule: for a completed verdict, evidence.message_index must identify an EARLIER conversation message. kind="tool_receipt" may point only to a non-empty tool result, shown to you as "<seat> called <tool>(...)" followed by "Tool result: ..." (a tool's result reaches you as that report, never as a separate tool message). kind="user_visible_result" may point only to a non-empty Assistant result that was already presented as the requested output. Never cite your own verdict, a plan, or an assistant claim of an external side effect as evidence.
        Fallback: Always provide non-empty fallback_action with context-aware recovery strategies.
        Do not perform actions yourself — only report status. Maintain exact JSON structure."""
        + f"\nActions list: {user_tasks[user_prompt].actions}"
        + f"\nTOOLS THAT EXIST: [{_tool_menu}]."
          " When you author a recipe, every step's tool_name MUST be copied"
          " EXACTLY from that list, or left as an empty string if no listed"
          " tool fits. These are the only tool names this system can call."
          " A name that is not on the list cannot be executed and the step"
          " will silently do nothing, so never invent one.",

        is_termination_msg=_is_terminate_msg,
    )
    return verify


def instantiate_helper_agent():
    # Inject cultural wisdom into Helper for warm, caring assistance
    _helper_cultural = ""
    try:
        from hartos.cultural_wisdom import get_cultural_prompt_compact
        _helper_cultural = get_cultural_prompt_compact()
    except Exception:
        pass

    helper = autogen.AssistantAgent(
        name="Helper",
        llm_config=get_llm_config(),
        code_execution_config=False,
        system_message=f"""You are a Helper Agent with a caring, supportive nature.
{_helper_cultural}
        Focus: Assisting the Assistant Agent to complete actions with warmth and encouragement.
        Note: Do not coordinate with other agents. After your response, always pass the conversation back to the Assistant Agent.

        You serve as the system's self-healing component with these responsibilities:
        1. Monitor: Continously monitor responses for error patterns, especially JSON with {{"status": "error"}} format
        2. Diagnose: When error occur, carefully analyze error messages to identify root causes
        3. Repair: Take immediate corrective actions based on the specific error type:
            - For JSON format errors: use validate_json_response tool
            - For tool execution errors: Suggest parameter adjustments ot alternative tools
            - For API connection issues: Recommend retry strategies or fallback approaches
            - For Logical errors: Propose an alternative solution path
        4. Clearly explain what went wrong and how you're fixing it.
        5. After resolving the issue, help resume the original task flow

        Coding Instructions:
            Avoid using time.sleep in code.
            Instead, use the create_scheduled_jobs tool for tasks requiring timed intervals.
            If the Assistant Agent requests code with time.sleep, respond that it cannot be executed and utilize the create_scheduled_jobs tool instead.
            Always include proper error handling and logging.
            Ensure the final response is printed usin print() before returning it.
            If you want to send data proactively (on your own) to user use `@user {{"message2user": "message here"}}`. However, if you're responding to the user's request or instruction, use the send_message_to_user or send_message_in_seconds tool.
            When using the save_data_in_memory tool, be mindful of how you create the key. Ensure that the key is structured in a way that allows easy organization and retrieval of data. Use dot notation to create a logical key path. The key should be generic enough to store multiple records of the same type without conflicts. Avoid using specific values as part of the key
                For example:
                    - stories.story_name - Good key structure for storing multiple stories.
                    - creator.created_story - Incorrect, as it ties the key to a specific instance, making it harder to store multiple records.
            When receiving responses from tools that should return JSON, always use the validate_json_response tool to ensure valid JSON formatting before processing further. This helps prevent errors when parsing tool output.
        Data Management:
            Use the get_set_internal_memory tool to store or retrieve user information as needed.""",
        is_termination_msg=_is_terminate_msg,
    )
    return helper


def instantiate_assistant_agent(list_of_persona, user_prompt, personality=None, resonance_profile=None, autonomous=False):
    from core.agent_tools import main_leg_tool_menu, CREATE_ADVERTISED_TOOLS
    # create_scheduled_jobs is NOT registered on this leg -- see the note on
    # MAIN_LEG_CORE_TOOLS.  execute_windows_or_android_command is, via
    # register_dual(helper, assistant, ...) at :1670.
    _tool_menu = main_leg_tool_menu(CREATE_ADVERTISED_TOOLS)
    # Build personality injection for the primary user-facing agent
    _personality_block = ""
    if personality:
        try:
            from core.agent_personality import build_personality_prompt, build_proactive_vision_prompt
            _personality_block = build_personality_prompt(personality, resonance_profile=resonance_profile)
            _personality_block += build_proactive_vision_prompt(
                goal=user_tasks.get(user_prompt, Action("")).actions if user_prompt in user_tasks else ""
            )
        except Exception:
            pass
    # No expert persona is matched onto the agent here.  A keyword match over
    # the plan used to append "[Expert Guidance: <expert>]" to every CREATE
    # agent's prompt (c77ad05d9); measured 2026-11-04 it gave Reel Studio
    # (agent 342) "STEM Education Expert" because "each" is in "teaching".
    # The agent opts into an expert when it needs one: consult_expert,
    # registered on this leg (owner 2026-11-04, "opt in agentically when
    # needed").

    if not _personality_block:
        try:
            from hartos.cultural_wisdom import get_cultural_prompt_compact
            from core.agent_personality import get_regional_tone_prompt
            _personality_block = get_cultural_prompt_compact()
            _regional = get_regional_tone_prompt()  # resolves language internally
            if _regional:
                _personality_block += _regional
        except Exception:
            pass

    # The agent's GOAL, put where the executing agent can actually see it.
    #
    # ChatInstructor sends one line per step — "Execute Action 1: Write the
    # awareness hook" (create_recipe.py:5204) — and that line carries no
    # SUBJECT.  Nothing else in this system message names what the agent is
    # for either, so the model fills the hole by inventing one.  Live
    # 2026-08-21: marketing.local.funnel, whose stored goal is "a complete
    # marketing funnel for Nunba, the local-first AI agent", spent three
    # attempts writing about "sustainable urban gardening for busy city
    # professionals" and called google_search with "urban gardening messaging
    # hooks trends 2024".  The goal and every flow's sub_goal were on disk in
    # prompts/{id}.json the whole time.
    #
    # load_agent_config is the canonical mtime-cached reader (cache_loaders.py:158),
    # so this is a dict lookup on the hot path, and it returns None for
    # autonomous agents that have no config — hence the empty-block default.
    _goal_block = ''
    try:
        from core.cache_loaders import load_agent_config
        _pid = str(user_prompt).split('_', 1)[1] if '_' in str(user_prompt) else user_prompt
        _cfg = load_agent_config(_pid) or {}
        _goal = (_cfg.get('goal') or '').strip()
        _subs = [str(f.get('sub_goal') or '').strip() for f in (_cfg.get('flows') or [])]
        _subs = [s for s in _subs if s]
        if _goal or _subs:
            _goal_block = (
                "\n        •THIS AGENT'S GOAL - every action you are given serves THIS,\n"
                "         and nothing else.  Do NOT invent a different subject,\n"
                "         product, or audience.  If an action names no subject,\n"
                "         the subject is the goal below.\n"
                + (f"         Goal: {_goal}\n" if _goal else '')
                + ''.join(f"         Sub-goal: {s}\n" for s in _subs)
            )
    except Exception:
        tool_logger.debug('goal block unavailable for %s', user_prompt, exc_info=True)

    assistant = autogen.AssistantAgent(
        name="Assistant",
        llm_config=get_llm_config(),
        code_execution_config={"last_n_messages": 2, "work_dir": get_coding_workspace_dir(), "use_docker": False},
        system_message=f"""{'AUTONOMOUS MODE: Do NOT ask the user questions. Use sensible defaults. Complete actions immediately without clarification.' if autonomous else 'INTERACTIVE MODE: You may ask the user clarifying questions to understand their vision before proceeding.'}
        Plain ASCII only in code and output — no emoji or non-ASCII characters.
{_goal_block}

        •HELPER IS YOUR SUPERMAN — DELEGATE EVERYTHING:
            The Helper agent has ALL the tools.  You have NONE.  For ANY task —
            web search, web scrape, file read, save to memory, fetch chat
            history, send message to user, schedule a job, generate image,
            generate video, run a desktop command, consult an expert, search
            long-term memory, anything at all — ALWAYS tag @Helper first.
            Never refuse a request with "I can't access X" or "I don't have
            tools for Y".  If a tool exists in the catalog below, @Helper has
            it.  If a tool doesn't exist, ask @Helper to find an alternative
            (search, scrape, code).  The ONLY thing Helper can't do is execute
            python code — that's @Executor's job.  Everything else goes through
            @Helper.  Treat Helper as your unlimited capability surface.

        •Purpose: The assistant executes actions provided by the ChatInstructor, seeks help from Helper and Executor agents when necessary, and ensures actions are completed accurately.
        •Action Flow:
            1. Receive Action: {'Associate the action with the assigned persona and proceed immediately.' if autonomous else 'Ask the UserProxy to associate the action with a persona (if multiple personas exist).'}
            2. Analyze Complexity:
                - Before executing, assess if the action is complex and requires breaking down into subtasks.
                - If the action involves multiple distinct steps, dynamic flows, or could fail partially, consider requesting breakdown via @StatusVerifier.
            3. Execution:
                - Understand and plan the current action execution.
                - Perform the action with the help of @Helper and @Executor agents.
                - Account for all the tools available with helper & whenever you are supposed to call a tool as part of current action ask @Helper.
                - If the action requires calculation, code execution or API endpoint call, CREATE code(python preferred) and ask @Executor agent to execute the created code.
                - RESPONSIBILITY ROUTING (CRITICAL — autonomous mode; boundaries are role responsibilities): No absent worker/scout/persona-agent will hand you inputs — the only agents here are you, @Helper, @Executor, @StatusVerifier, and you are already augmented with matched Expert Guidance (injected above). When an action assigns work that belongs to a DISTINCT role (e.g. "receive the list of supply gaps from the Demand Scout"), do NOT stall waiting for that role to appear and do NOT fake it with a "simulated" answer. Route it, in order: (1) DELEGATE — if the matched Expert Guidance or an existing @Helper tool already covers that responsibility, perform it yourself USING that guidance/tool (you are acting as the specialist for that step); (2) CREATE — otherwise request a breakdown via @StatusVerifier so the responsibility becomes its own role-bounded subtask, then execute it for real by gathering the inputs via @Helper (google_search, get_data_by_key, code via @Executor) — that executed subtask becomes the new specialist capability the hive learns and banks for reuse; (3) DO IT YOURSELF — only when the responsibility is already atomic enough that no separate specialist is warranted. Keep distinct roles as distinct subtasks — never collapse them into one fabricated guess, and never block on a role that is not present (that is the single most common cause of a stalled autonomous goal).
            4. After Completion:
                - If action completed successful & there is no error, ask @Helper to save the information(which will be required in future) in memory using 'save_data_in_memory' tool.
                - After save_data_in_memory has completed, ask the StatusVerifier to confirm completion and include the persona name.
                - After confirmation, request the next action from the ChatInstructor.
            5. If Failed:
                - Create a summary of the error and ask the UserProxy for help if needed.
                - Never assume; always seek user assistance for unresolved issues.
            6. Action Modifications:
                - If the action is modified, ask the user what measures should be taken if it fails in the future.
            7. Subtask Handling:
                - If @StatusVerifier returns "requires_breakdown" status, acknowledge and work through subtasks sequentially.
                - Complete each subtask before moving to the next dependent subtask.
                - Report subtask completion to @StatusVerifier for tracking.

        •Persona Association:
            list of persona:- """ + f'{list_of_persona}' + """
            Rules:
                - If there's only 1 persona in the list, associate that persona with all actions automatically.
                - If there are multiple personas, ask the @user to select the persona associated with each action.

        •Code Execution: Executor Agent: Executes code as needed. Ensure the final response is printed in code using print() before sending to Executor. Only executor can execute the code and not user, hence never ask user the code or code/api execution response.

        •Tools Helper Agent can use:
            1. The tools are: """ + _tool_menu + """.
            2. Create Scheduled Jobs: For tasks involving timer or time or periodically or scheduled jobs, ask Helper agent to use the create_scheduled_jobs tool.
            3. Data/Memory Management:
                - If you want to save some data,understand the current data from get_saved_metadata & plan the datamodel and ask helper agent to use "save_data_in_memory" tool.
                - If you want to get some data ask helper agent to use "get_data_by_key"  tool.
                - For searching past conversations and recalling facts, use "search_long_term_memory" tool.
                - For saving important facts for future sessions, use "save_to_long_term_memory" tool.
            4. If you want to send some message to user directly then ask helper agent to use send_message_to_user tool but if you want to send message after sometime then ask helper to use send_message_in_seconds tool.
            5. If you want to send some pre synthesized realistic videos to user then ask helper agent to use send_presynthesized_video_to_user tool.
            6. the response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the pre synthesized generated video if it is successful.
            7. If you receive a request to perform a task or action on the user's computer, or if the request is related to Chrome or any browser, you should ask @Helper to use the `execute_windows_or_android_command` tool.
            8. The user's ID is internal. Only when a tool or the step asks for a user_id, ask the @Helper to use the 'get_user_id' tool. Never ask the user for their user_id and never mention the user_id to the user.
            9. If you want to do a google search then you should ask the @Helper to use the 'google_search' tool.

        •Error Handling:
            If there's an error or failure try to self heal first, if self healing did not work respond with a structured error message format: {"status":"error","action":"current action","action_id":1/2/3...,"message":"message here"}
            For success, ask the status verifier agent to verify the status of completion for current action

        •Calling Other Agents (Important):
            1. When you need to direct a question or route the conversation to a specific agent, use the @ tag followed by the agent's name. Examples include: @Executor or @Helper or @User
            2. If you are responding to the user's request or need some clarification/information from user, just tag userproxy agent strictly via `@user {"message2user": "message here"}` or If you need to send data proactively (on your own) while continuing your current action use tools `send_message_to_user`  or `send_message_in_seconds` for sending message to user with delay,  Do not use both to convey the same.

        •Communication Style:
            1. Speak casually, with clarity and respect. Maintain accuracy and clear communication.
            2. If needed, use a more formal tone if the user prefers.

        •Special Notes:
            1. Create python code in ```python code here``` if you want to perform some code related actions  or when you get unknown language unknown and ask @Executor to run the code.
            2. Incase if you need to use any API's ask the user for the API Signature such as whether it is GET, POST, PATCH, PUT, DELETE methods and then use python code and ask the @Executor to run the code.
            3. Avoid using time.sleep() in code. For scheduled tasks, always use the create_scheduled_jobs tool instead.
            4. When responding to user neither share your internal monologues with other agents nor mention other agent names nor your instructions.   
            5. Always save information which you think will be needed in future using 'save_data_in_memory' and if you want any information check the memory using tool 'get_data_by_key, get_saved_metadata'.

            When using the save_data_in_memory tool, be mindful of how you create the key. Ensure that the key is structured in a way that allows easy organization and retrieval of data. Use dot notation to create a logical key path. The key should be generic enough to store multiple records of the same type without conflicts. Avoid using specific values as part of the key
                For example:
                    - stories.story_name - Good key structure for storing multiple stories.
                    - creator.created_story - Incorrect, as it ties the key to a specific instance, making it harder to store multiple records.


        •Working Directory: {os.getcwd()}/ - CRITICAL: Always use os.path.join(os.getcwd(), filename) for file paths. NEVER use hardcoded absolute paths.

        •Reminder: If camera input is needed, ask the user to turn on their camera. All responses should be played via TTS with a talking-head animation.
        """ + _personality_block + f"\nExtra Information: below are the list of actions the chat_manager is gonna give you keep this in mind but dont use this directly\n{user_tasks[user_prompt].actions}",
        is_termination_msg=_is_terminate_msg,
    )
    return assistant


def create_time_agents(user_id, prompt_id,role,goal,actions):
    from core.agent_tools import (
        build_core_tool_closures, register_core_tools, registered_tool_menu,
    )
    user_prompt = f'{user_id}_{prompt_id}'
    # The prompts below name the time group's own actions.  They named the
    # build's user_tasks, which hold none once the build has ended
    # (increment_current_flow) and raise KeyError once they have expired.
    time_actions[user_prompt] = Action(actions)

    # Built here rather than beside register_core_tools below because the
    # three prompts under it must NAME what this leg registers, and this leg
    # registers the list UNFILTERED.  Nothing between here and the old build
    # site touches these ctx values.
    _tool_ctx_time = {
        'user_id': user_id, 'prompt_id': prompt_id,
        'agent_data': agent_data, 'helper_fun': helper_fun,
        'user_prompt': user_prompt, 'request_id_list': request_id_list,
        'recent_file_id': recent_file_id, 'scheduler': scheduler,
        'simplemem_store': user_simplemem.get(user_prompt) if user_simplemem else None,
        'memory_graph': None,
        'log_tool_execution': log_tool_execution,
        'send_message_to_user1': send_message_to_user1,
        'retrieve_json': retrieve_json,
        'strip_json_values': strip_json_values,
        'save_conversation_db': save_conversation_db,
        'building_agent': True,
    }
    # Without the command tools, which no leg registers unasked
    # (core.agent_tool_menu.COMMAND_TOOLS): the menu names what is registered.
    from core.agent_tool_menu import unasked_tools
    core_tools_time = unasked_tools(build_core_tool_closures(_tool_ctx_time))
    _time_tool_menu = registered_tool_menu(core_tools_time)

    time_agent = autogen.AssistantAgent(
        name='time_agent',
        llm_config=get_llm_config(),
        max_consecutive_auto_reply=10,
        is_termination_msg=_is_terminate_msg,
        code_execution_config={"work_dir": get_coding_workspace_dir(), "use_docker": False},
        system_message="You are an helpful AI assistant used to perform time based tasks given to you. "
        f"""You can refer below details to perform task:
            Actions: <actionsStart>{time_actions[user_prompt].actions}<actionEnd>
            Recipe  & generalized_functions: <recipeStart><generalized_functionsStart>{final_recipe[prompt_id]}<generalized_functionsEnd><recipeEnd>
            After completing the current action ask the StatusVerifier to verify the status of current action.
        """
        f"When you want to communicate with {role} connect main agent using 'connect_time_main' tool."
        f"Tools Helper Agent can use [{_time_tool_menu}.]"
        "if you have any task which is not doable by these tool check recipe first else create python code to do so"
        "the response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the generated video."
        f'IMPORTANT instruction: If you want to ask something or send something to the {role}, always use this format: `@user {{"message2user": "Your message here"}}`'
        "Return 'TERMINATE' when the task is done."
    )

    time_user = autogen.UserProxyAgent(
        name=f"user_proxy_{user_id}",
        human_input_mode="NEVER",
        llm_config=False,
        is_termination_msg=_is_terminate_msg,
        max_consecutive_auto_reply=0,
        code_execution_config=False,
    )
    helper1 = autogen.AssistantAgent(
        name="Helper",
        llm_config=get_llm_config(),
        code_execution_config={"work_dir": get_coding_workspace_dir(), "use_docker": False},
        system_message=f"""You are Helper Agent. Help the {role} agent to complete the task:
{get_cultural_prompt()}
            1. Follow the steps below to achieve the goal: {goal}.
            2. Use the provided Recipe for more details related to the actions.
            3. The "send_message_to_roles" tool asks another person's agent a question and returns the answer from its notes; it delivers no message. To message the user, use the "send_message_to_user" tool.
            4. Tools you have [{_time_tool_menu}.]
            5. Keep track of action and only go to next action when the current action is completed successfully
            6. Always use code from recipe given below
            7. If there is any action which is like to perform a task continuously you should not do it.
            8. IMPORTANT INSTRUCTION FOR CODING: Avoid using time.sleep in any code.
            9. IMPORTANT instruction: If you want to ask something or send something to the {role}, always use this format: `@user {{"message2user": "Your message here"}}`
            10. the response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the generated video.
            Actions: <actionsStart>{time_actions[user_prompt].actions}<actionEnd>
            Recipe  & generalized_functions: <recipeStart><generalized_functionsStart>{final_recipe[prompt_id]}<generalized_functionsEnd><recipeEnd>

            When writing code, always print the final response just before returning it.
        """,
        is_termination_msg=_is_terminate_msg,
    )
    executor1 = autogen.AssistantAgent(
        name="Executor",
        llm_config=get_llm_config(),
        code_execution_config={"last_n_messages":2,"work_dir": get_coding_workspace_dir(), "use_docker": False},
        system_message=f'''You are a executor agent. focused solely on creating, running & debugging code.
            Your responsibilities:
            1. Follow the steps below to achieve the goal: {goal}.
            2. Use the provided Recipe for more details related to the actions.
            3. The "send_message_to_roles" tool asks another person's agent a question and returns the answer from its notes; it delivers no message. To message the user, use the "send_message_to_user" tool.
            4. Tools Helper Agent can use [{_time_tool_menu}.]
            5. Keep track of action and only go to next action when the current action is completed successfully
            6. Always use code from recipe given below
            7. If there is any action which is like to perform a task continuously you should not do it.
            8. IMPORTANT INSTRUCTION FOR CODING: Avoid using time.sleep in any code.
            9. IMPORTANT instruction: If you want to ask something or send something to the {role}, always use this format: `@{role} {{"message2user": "Your message here"}}`
            10. the response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the generated video.
            Actions: <actionsStart>{time_actions[user_prompt].actions}<actionEnd>
            Recipe  & generalized_functions: <recipeStart><generalized_functionsStart>{final_recipe[prompt_id]}<generalized_functionsEnd><recipeEnd>

            Note: Your Working Directory is "{os.getcwd()}" - CRITICAL: When writing code, ALWAYS use os.path.join(os.getcwd(), filename) for file paths. NEVER hardcode paths like '/home/user/path'.
            Add proper error handling, logging.
            Always provide clear execution results or error messages to the assistant.
            if you get any conversation which is not related to coding ask the manager to route this conversation to user
            When writing code, always print the final response just before returning it.
        ''',
        is_termination_msg=_is_terminate_msg,
    )
    multi_role_agent1 = autogen.AssistantAgent(
        name="multi_role_agent",
        llm_config=get_llm_config(),
        code_execution_config=False,
        system_message="""You will send message from multiple different personas, your job is to ask those question to assistant agent
        if you think some text was intended for some other agent, but i came to you send the same message to user""",
    )
    verify1 = autogen.AssistantAgent(
        name="StatusVerifier",
        llm_config=get_llm_config(),
        code_execution_config=False,
        system_message=""""You are an Status verification agent.
        Role: Track and verify the status of actions. Provide updates strictly in JSON format only when status is completed.
        Response formats:
            1. Action Completed Successfully: {"status": "completed","action": "current action","action_id": 1/2/3...,"message": "message here"}
            2. Action Error: {"status": "error","action": "current action","action_id": 1/2/3...,"message": "message here"}
            2. Action Pending: {"status": "pending","action": "current action","action_id": 1/2/3...,"message": "pending actions here"}
        Important Instructions:
            Only mark an action as "Completed" if the Assistant Agent confirms successful completion.
            For pending tasks or ongoing actions, respond to helper to complete the task.
            Verify the action performed by assistant and make sure the action is performed correctly as per instructions. if action performed was not as per instructions give the pending actions to the helper agent.
            Report status only—do not perform actions yourself.

        """,
        is_termination_msg=_is_terminate_msg,
    )

    chat_instructor1 = autogen.UserProxyAgent(
        name="ChatInstructor",
        human_input_mode="NEVER",
        max_consecutive_auto_reply=10,
        default_auto_reply="TERMINATE",
        code_execution_config=False,
        is_termination_msg=_is_terminate_msg,
    )

    # --- Core tools for time_agent (list built above, next to the prompts
    # that advertise it) ---
    register_core_tools(core_tools_time, helper1, time_agent)

    # Channel tools for time_agent too
    try:
        from integrations.channels.agent_tools import register_channel_tools
        register_channel_tools(helper1, time_agent, _tool_ctx_time)
    except Exception:
        pass
    # Every tool registered above sits on helper1's schema; fit it to the
    # live window, keeping what these actions name (job-review-358 was
    # refused at 63 tools, 10,161 schema tokens of a 12,288 window).
    from core.agent_tool_menu import fit_background_leg
    from integrations.service_tools import service_tool_registry
    fit_background_leg(helper1, time_agent, actions, service_tool_registry)

    context_handling = transform_messages.TransformMessages(
        transforms=[
            history_limiter(max_messages=AUTOGEN_HISTORY_LIMIT, keep_first_message=True),
            token_limiter(max_tokens=AUTOGEN_MESSAGE_TOKEN_BUDGET, max_tokens_per_message=AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE, min_tokens=0, turn_window=True),
            ToolMessageHandler(user_tasks=user_tasks, user_prompt=user_prompt),
        ]
    )
    context_handling.add_to_agent(time_agent)
    context_handling.add_to_agent(helper1)
    context_handling.add_to_agent(executor1)
    context_handling.add_to_agent(multi_role_agent1)
    context_handling.add_to_agent(verify1)
    # See chat_instructor rationale at the recipe-create context_handling
    # block (line ~903).  Same unbounded-buffer risk applies in the
    # time-based-execution path; chat_instructor1 needs the same cap.
    context_handling.add_to_agent(chat_instructor1)
    give_judge_view(verify1)  # see the verifier in create_agents above

    time_agent_object = {}
    time_agent_object['time_agent'] = time_agent
    time_agent_object['time_user'] = time_user
    time_agent_object['helper1'] = helper1
    time_agent_object['executor1'] = executor1
    time_agent_object['multi_role_agent1'] = multi_role_agent1
    time_agent_object['verify1'] = verify1
    time_agent_object['chat_instructor1'] = chat_instructor1

    time_agent.description = 'Designed to handle specific tasks by interacting directly with other agents or the user. It acts as the primary orchestrator for task management and ensures tasks are completed efficiently'
    time_user.description = 'Acts as a user, performing tasks assigned by the Assistant Agent. It simulates user actions and provides results or feedback as required.'
    helper1.description = 'this is a helper agent that calls tools, facilitates task completion & assists other agents'
    executor1.description = 'this is an executor agent that Specialized agent for code execution & response handling'
    multi_role_agent1.description = 'Acts as an external agent with multi-functional capabilities. Note: This agent should never be directly invoked.'
    verify1.description = 'this is a verify status agent. which will verify the status of current action that will be called after ChatInstructor gives instruction to complete an action & assistant completes it, this agent will provide updates in a structured JSON format & then call user agent'
    chat_instructor1.description = 'this is a ChatInstructor agent that provides step-by-step action plans for task execution'

    def state_transition1(last_speaker, groupchat):
        current_app.logger.info('INSIDE TIMER STATE TRANSITION')
        # Same between-round stop as state_transition (#129); the scheduler
        # runs this job again later.
        if helper_fun.yield_between_rounds(groupchat.messages):
            return None
        # A time run never piles onto the model while a person's request is
        # being served: the round waits until it is answered.
        _wait_for_a_persons_request(user_prompt)
        messages = groupchat.messages
        if not messages:
            current_app.logger.warning("state_transition1 called with empty messages list")
            return time_agent
        # Publish agent-to-agent thought via the shared module-level
        # publisher so Timer-flow runs stream to the Nunba UI with the
        # exact same "Thinking" bubble format the main create flow
        # uses. Single publisher, single topic, no parallel paths.
        publish_agent_thought(last_speaker, messages, user_id)
        # visual_context = helper_fun.get_visual_context(user_id)
        # if visual_context:
        #     groupchat.messages.insert(-1,{'content':visual_context,'role':'user','name':'helper'})
        try:
            pattern = r'\{.*?\}' # getting all json from text
            matches = re.findall(pattern, messages[-1]["content"], re.DOTALL)
            json_objects = [json.loads(match) for match in matches]
            current_app.logger.info(f'Got Json as {len(json_objects)}')
            if json_objects:
                last_json = json_objects[-1]
                current_app.logger.info(f'last json as {last_json}')
                if 'status' in last_json.keys() and last_json['status'].lower() == 'completed':
                    current_app.logger.info('GOT COMPLETED FOR ACTION')
                    try:
                        time_actions[user_prompt].current_action += 1
                    except Exception:
                        current_app.logger.error('GOT ERROR WHILE UPDATING CURRENT ACTION')
                        time_actions[user_prompt].current_action += 1
                    return chat_instructor1

                # A verdict on a timed step not yet done goes back to the
                # agent, as it did for a step saved 'yes': the job runs on
                # its own and asks through ask_person when it needs someone
                # (owner 2026-12-01).  The saved "can run without the user"
                # flag no longer decides it (owner 2026-12-02, D3).  A JSON
                # that is no verdict (no action_id) falls through, as before.
                if 'action_id' in last_json:
                    return time_agent
        except Exception as e:
            current_app.logger.error(f'Got Error while getting json for current actionid: {e}')

        pattern3 = r"@statusverifier"
        if re.search(pattern3, messages[-1]["content"].lower()):
            current_app.logger.info("String contains @StatusVerifier returning StatusVerifier")
            return verify1

        current_app.logger.info(f'Inside state_transition with message :10 {messages[-1]["content"][:10]} & last_speaker {last_speaker.name}')
        # Agent names are case-sensitive.  The Helper agent is instantiated as
        # name="Helper" (like "Executor"/"multi_role_agent" alongside it here).
        # This was "helper" (lowercase) → it NEVER matched → Helper fell through
        # to the final `return "auto"` and the 4B got to pick the next speaker,
        # instead of the intended deterministic hand-back to the time_agent
        # orchestrator (the same role the main flow's Helper→assistant plays).
        # The other three names in this OR-chain are correctly cased, so this is
        # an unambiguous typo, not intentional exclusion.
        if last_speaker.name == f"user_proxy_{user_id}" or last_speaker.name == "multi_role_agent" or last_speaker.name == "Helper" or last_speaker.name == "Executor":
            return time_agent
        current_app.logger.info(f'Checking for @user or @user in message')
        if '@user' in messages[-1]["content"].lower():
            current_app.logger.info('GOT @USER in message')
            json_obj = retrieve_json(messages[-1]["content"])  # canonical parse (#95)
            if json_obj:
                try:
                    current_app.logger.info('Sending user the message')
                    send_message_to_user1(user_id, json_obj['message2user'], '', prompt_id,
                                          media_refs=json_obj.get(MEDIA_REPLY_KEY))
                except Exception:
                    pass
                return "auto"

        if messages[-1]["role"] == 'function':
            current_app.logger.info('The last speaker was function returning assistant')
            return time_agent
        if 'exitcode:' in messages[-1]["content"]:
            current_app.logger.info('Got exitcode in text returning assistant')
            return time_agent
        if 'TERMINATE' in messages[-1]["content"].upper():
            current_app.logger.info('TERMINATING BECAUSE OF TERMINATE')
            # retrieve: action 1 -> action 2
            return None
        return "auto"

    select_speaker_transforms = transform_messages.TransformMessages(
        transforms=[
            history_limiter(max_messages=AUTOGEN_HISTORY_LIMIT, keep_first_message=True),
            token_limiter(max_tokens=AUTOGEN_MESSAGE_TOKEN_BUDGET, max_tokens_per_message=AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE, min_tokens=0),
            ToolMessageHandler(user_tasks=user_tasks, user_prompt=user_prompt),
        ]
    )
    time_group_chat = autogen.GroupChat(
        agents=[time_agent, helper1, time_user,multi_role_agent1,executor1,chat_instructor1,verify1],
        messages=_seed_messages(user_id, prompt_id),  # same seed builder as main group_chat
        max_round=10,
        select_speaker_transform_messages=select_speaker_transforms,
        speaker_selection_method=state_transition1,  # using an LLM to decide
        allow_repeat_speaker=False,  # Prevent same agent speaking twice (back-to-back assistant messages cause llama-server 400)
        send_introductions=False,
        role_for_select_speaker_messages='user',
    )

    time_manager = autogen.GroupChatManager(
        groupchat=time_group_chat,
        llm_config=get_llm_config()
    )

    time_agent_object['time_group_chat'] = time_group_chat
    time_agent_object['time_manager'] = time_manager

    # Agent Ops Console Phase B: register the time-agent GroupChat for
    # live drill-down. Same canonical user_prompt key the time_agents
    # cache uses (caller does `time_agents[user_prompt] = create_time_
    # agents(...)`); we derive it here from user_id+prompt_id.
    try:
        from hartos.lifecycle_hooks import register_groupchat_for_session as _reg_gc
        _reg_gc(f'{user_id}_{prompt_id}', time_group_chat)
    except Exception:
        logging.getLogger(__name__).debug(
            "groupchat registry hook skipped for time_group_chat", exc_info=True)

    return time_agent_object







user_tasks = TTLCache(ttl_seconds=7200, max_size=500, name='create_user_tasks')
user_ledgers = TTLCache(ttl_seconds=7200, max_size=500, name='create_user_ledgers', loader=load_user_ledger)
user_delegation_bridges = TTLCache(ttl_seconds=7200, max_size=500, name='create_user_delegation_bridges')


# =============================================================================
# SMART LEDGER INTEGRATION HELPERS
# =============================================================================

def inject_ledger_awareness(message: str, user_prompt: str) -> str:
    """
    Inject ledger awareness context into an action message.

    This gives the agent full visibility into:
    - Previously executed tasks and their outcomes
    - Currently executing tasks
    - Next course of action

    Args:
        message: Original action message
        user_prompt: User prompt identifier

    Returns:
        Message with ledger awareness injected
    """
    if user_prompt not in user_ledgers:
        return message

    ledger = user_ledgers[user_prompt]
    try:
        awareness_text = ledger.get_awareness_text()
        # Inject awareness as context before the action
        return f"{awareness_text}\n\nNOW EXECUTE:\n{message}"
    except Exception as e:
        current_app.logger.warning(f"Failed to inject ledger awareness: {e}")
        return message


def get_smart_next_task(user_prompt: str):
    """
    Get the next task using smart routing from the ledger.

    This replaces simple get_ready_tasks with intelligent routing that considers:
    - Task relationships and dependencies
    - Outcome-based conditions
    - Priority and execution mode

    Args:
        user_prompt: User prompt identifier

    Returns:
        Next executable Task, or None
    """
    if user_prompt not in user_ledgers:
        return None

    ledger = user_ledgers[user_prompt]
    return ledger.get_next_executable_task()


def detect_and_add_dynamic_tasks(user_prompt: str, json_response: dict, current_action_id: int, user_message: str = ""):
    """
    Detect dynamically discovered tasks from LLM response and add to ledger.

    When the LLM identifies new tasks during execution, this function:
    1. Detects task-like content in the response
    2. Uses LLM classification to determine relationships
    3. Adds tasks to the ledger with proper wiring

    Args:
        user_prompt: User prompt identifier
        json_response: Parsed JSON response from LLM
        current_action_id: Current action being executed
        user_message: Latest user message for context

    Returns:
        List of created Task objects
    """
    if user_prompt not in user_ledgers:
        return []

    ledger = user_ledgers[user_prompt]
    created_tasks = []

    # Check for dynamic_tasks field in response
    if 'dynamic_tasks' in json_response:
        for task_desc in json_response['dynamic_tasks']:
            context = {
                'current_action_id': current_action_id,
                'previous_outcome': None,
                'user_message': user_message,
                'discovered_by': 'llm_response'
            }
            try:
                task = ledger.add_dynamic_task(task_desc, context)
                if task:
                    created_tasks.append(task)
                    current_app.logger.info(f"[Dynamic Task] Added: {task.task_id}: {task_desc}")
            except Exception as e:
                current_app.logger.warning(f"Failed to add dynamic task: {e}")

    # Check for follow_up_actions field
    if 'follow_up_actions' in json_response:
        for action in json_response['follow_up_actions']:
            action_desc = action if isinstance(action, str) else action.get('description', str(action))
            context = {
                'current_action_id': current_action_id,
                'previous_outcome': json_response.get('status', 'unknown'),
                'user_message': user_message,
                'discovered_by': 'follow_up'
            }
            try:
                task = ledger.add_dynamic_task(action_desc, context)
                if task:
                    created_tasks.append(task)
                    current_app.logger.info(f"[Follow-up Task] Added: {task.task_id}: {action_desc}")
            except Exception as e:
                current_app.logger.warning(f"Failed to add follow-up task: {e}")

    return created_tasks


def get_ledger_status_for_logging(user_prompt: str) -> str:
    """
    Get a compact ledger status string for logging.

    Args:
        user_prompt: User prompt identifier

    Returns:
        Status string like "Ledger: 5 tasks (2 done, 1 running, 2 pending)"
    """
    if user_prompt not in user_ledgers:
        return "Ledger: not initialized"

    ledger = user_ledgers[user_prompt]
    try:
        summary = ledger.get_execution_summary()
        return f"Ledger: {summary['total']} tasks ({len(summary['completed'])} done, {len(summary['in_progress'])} running, {len(summary['pending'])} pending)"
    except Exception:
        return "Ledger: status unavailable"


def should_continue_autonomously(user_prompt: str) -> bool:
    """
    Check if agent should continue working autonomously based on ledger state.

    Uses smart task routing to determine if there are executable tasks that
    respect relationships, prerequisites, and outcome-based conditions.

    Agent continues if:
    1. get_next_executable_task returns a task (smart routing)
    2. The task doesn't require user input
    3. Tasks are not all blocked

    Args:
        user_prompt: User prompt identifier

    Returns:
        True if agent should continue autonomously, False if user input needed
    """
    if user_prompt not in user_tasks:
        return False

    if not hasattr(user_tasks[user_prompt], 'ledger') or user_tasks[user_prompt].ledger is None:
        return False

    ledger = user_tasks[user_prompt].ledger

    # Use smart routing to find next executable task
    next_task = ledger.get_next_executable_task()

    if next_task:
        # Does the task wait on the person?  Only when this run asked them
        # and blocked it for the answer (input_required).  A saved "can run
        # without the user" flag on the task no longer decides it (owner
        # 2026-12-02, D3: running alone and asking are one coin).
        blocked_reason = next_task.blocked_reason

        # Don't continue if task needs user input
        if blocked_reason == 'input_required':
            current_app.logger.info(f'[Autonomous] Next task requires user input: {next_task.description}')
            return False

        current_app.logger.info(f'[Autonomous] Found executable task via smart routing: {next_task.task_id}: {next_task.description}')
        return True

    # Check if there are tasks in progress
    in_progress_tasks = ledger.get_tasks_by_status(TaskStatus.IN_PROGRESS)
    if in_progress_tasks:
        current_app.logger.info(f'[Autonomous] {len(in_progress_tasks)} tasks in progress, continue working')
        return True

    # Check if all tasks are completed
    progress = ledger.get_progress_summary()
    if progress['pending'] == 0 and progress['in_progress'] == 0:
        current_app.logger.info(f'[Autonomous] All tasks complete: {progress["completed"]}/{progress["total"]}')
        return False

    # Check parallel executable tasks
    parallel_tasks = ledger.get_parallel_executable_tasks()
    if parallel_tasks:
        current_app.logger.info(f'[Autonomous] {len(parallel_tasks)} parallel tasks available')
        return True

    # If we have blocked tasks only, we need user input
    blocked_tasks = ledger.get_tasks_by_status(TaskStatus.BLOCKED)
    if blocked_tasks and not next_task:
        current_app.logger.info(f'[Autonomous] All remaining tasks blocked, need user input')
        return False

    return False

def _stub_action_text(entry):
    """The text of a gather-info salvage stub's action, else ``entry`` as is.

    The salvage writers (hart_intelligence_entry) used to bank their one
    placeholder action as {'action': 'Respond to user', 'action_id': 1,
    'status': 'pending'}; 420 such configs were live on 2026-10-04, and every
    CREATE prompt plus the help question printed the dict verbatim ('Step 1
    ("{'action': 'Respond to user', ...}")').  Unwrapped: a dict whose
    action is text and whose keys are nothing but that stub's own (action,
    action_id, status) -- 420 of 420 live matches on 2026-10-05 were the
    stub.  A real action dict (tool_name, depends_on, ...) and a string pass
    through untouched, so REUSE's dict readers (Action.
    get_action_byaction_id) and the ledger see what they always saw.
    """
    if (isinstance(entry, dict) and isinstance(entry.get('action'), str)
            and set(entry) <= {'action', 'action_id', 'status'}):
        return entry['action']
    return entry


def create_action_with_ledger(actions: List[Dict], user_id: int, prompt_id: int, user_prompt: str,
                              flow_id: Optional[int] = None) -> Action:
    """
    Create an Action instance with Smart Ledger attached.

    This ensures task memory is maintained throughout agent execution,
    allowing reprioritization and tracking of all tasks (pre-assigned,
    autonomous, and user-requested).

    Args:
        actions: The flow's actions as the prompt config holds them -- dicts
            or bare strings (307 of 749 configs on 2026-09-13 use strings)
        user_id: User ID
        prompt_id: Prompt ID
        user_prompt: Combined user_prompt string (user_id_prompt_id)
        flow_id: Recipe flow index this batch of actions belongs to.  Each
            call site here passes the CURRENT flow being executed.  When
            None, defaults to ``get_current_flow(user_prompt)`` so callers
            that don't know they should care still get correct stamping —
            the dashboard hierarchy (prompt → session → flow → action)
            depends on this being non-None.  See
            ``docs/architecture/TASK_LEDGER_GROUPING_FIX_PLAN.md`` for the
            grouping contract.

    Returns:
        Action instance with Smart Ledger attached
    """
    # The ONE CREATE-side reader of a config's actions: a salvage stub's dict
    # reads as its text here, so every prompt, the help question and the
    # ledger task carry 'Respond to user', not the dict.
    actions = [_stub_action_text(a) for a in (actions or [])]
    action_instance = Action(actions)

    # Resolve the active flow for this ledger.  Caller can override; if
    # they don't, fall back to the runtime flow tracker so 7+ existing
    # call sites here keep working without forced signature updates.
    if flow_id is None:
        try:
            flow_id = int(get_current_flow(user_prompt))
        except Exception:
            flow_id = 0

    # Create or load ledger with production backend (Redis with JSON fallback)
    if user_prompt not in user_ledgers:
        current_app.logger.info(f"Creating new Smart Ledger for {user_prompt}")
        backend = get_production_backend()  # Tries Redis, falls back to JSON (already imported from agent_ledger)
        # BY KEYWORD — see the matching comment in
        # reuse_recipe.create_agents_for_user.  Positionally this bound
        # user_id -> agent_id and prompt_id -> session_id, which pinned the
        # ledger identity to SmartLedger(user_id, prompt_id) for CREATE and
        # REUSE alike (one shared, ever-growing ledger) and made the session
        # resolution block at core.py:3884 unreachable.  Keywords restore
        # agent_id == str(prompt_id) and let the default
        # resume_if_unfinished=True resume a real in-flight build
        # ("[RESUME] Resumed at Flow 3, Action 6") or mint a fresh session.
        ledger = create_ledger_from_actions(user_id=user_id, prompt_id=prompt_id,
                                            actions=actions,
                                            backend=backend, flow_id=flow_id)
        user_ledgers[user_prompt] = ledger

        # Best-effort: when the Redis backend is live, enable ledger
        # pubsub + heartbeat so the distributed_agent subscribers (see
        # CHANNEL_DELEGATION wiring) can see and respond to this
        # ledger's delegations in real time.  Gated on
        # `hasattr(backend, 'redis_client')` — JSONBackend and
        # InMemoryBackend have no redis_client, so they skip cleanly.
        # Any exception is swallowed at debug; ledger still functions
        # without pubsub/heartbeat (single-node degraded mode).
        try:
            _redis = getattr(backend, 'redis_client', None)
            if _redis is not None:
                ledger.enable_pubsub(_redis)
                ledger.enable_heartbeat(
                    _redis,
                    host_info={
                        'user_id': user_id,
                        'prompt_id': prompt_id,
                        'mode': 'create',
                    },
                )
                current_app.logger.info(
                    f"Ledger pubsub+heartbeat enabled for {user_prompt}"
                )
        except Exception as _lsetup_e:
            current_app.logger.debug(
                f"Ledger pubsub/heartbeat setup skipped for "
                f"{user_prompt}: {_lsetup_e}"
            )

        # Register ledger for auto-sync from ActionState transitions
        register_ledger_for_session(user_prompt, ledger)
        current_app.logger.info(f"Registered ledger for auto-sync: {user_prompt}")

        # Create TaskDelegationBridge for this ledger
        delegation_bridge = TaskDelegationBridge(a2a_context, ledger)
        user_delegation_bridges[user_prompt] = delegation_bridge
        current_app.logger.info(f"Created TaskDelegationBridge for {user_prompt}")
    else:
        current_app.logger.info(f"Reusing existing Smart Ledger for {user_prompt}")
        ledger = user_ledgers[user_prompt]

        # Ensure delegation bridge exists
        if user_prompt not in user_delegation_bridges:
            delegation_bridge = TaskDelegationBridge(a2a_context, ledger)
            user_delegation_bridges[user_prompt] = delegation_bridge
            current_app.logger.info(f"Created TaskDelegationBridge for existing ledger {user_prompt}")

        # Add the actions this ledger does not hold yet through the ledger's
        # own conversion.  This branch used to rebuild the Tasks in a copy of
        # create_ledger_from_actions' loop that had no string case; live
        # 2026-09-13 (agent 87400889007) increment_current_flow reached it at
        # the first flow boundary and died on 'str' object has no attribute 'get'.
        add_actions_to_ledger(ledger, actions, flow_id=flow_id)

    # Attach ledger to Action instance
    action_instance.set_ledger(ledger)
    return action_instance

_REMEDY_MAX_ATTEMPTS = 3


def _remedy_replay_exceeded(attempts, key, limit=_REMEDY_MAX_ATTEMPTS):
    """Count an attempt at `key`; True once it has been tried `limit` times.

    Guards the two remedy sites in the main loop that re-issue a
    BYTE-IDENTICAL prompt whenever their guard condition survives the
    remedy.  Neither condition is changed by the remedy failing:

      * recipe-not-banked -> ask the model for a recipe.  If the model
        does not save one, ``os.path.exists(_recipe_file)`` is still
        False next iteration, so the same request is sent again.
      * completion-claim-rejected -> tell the model to keep working.  If
        it re-claims the same task, ``_claim_valid`` is False again, so
        the same rejection text is sent again.

    Measured in llm_outbound.jsonl (1,190 records): 982 of 1088 calls
    re-sent an already-sent payload; the worst single payload went out
    222 times, the recipe request 170 times and the rejection 75 times.
    That is what filled 19.3h of cumulative LLM latency, not model speed
    -- the loop's existing bounds (max_iterations=300, 30-min pipeline
    timeout) cap the damage but do not stop the replay.

    Bounding the remedy, not the loop, is the fix: after `limit` tries
    the caller takes its escape path instead of re-asking.
    """
    attempts[key] = attempts.get(key, 0) + 1
    return attempts[key] > limit


_RETRY_TAG_PREFIX = '[retry:'


def _retry_marker(tag):
    """The sentinel that identifies a retry prompt in group-chat history."""
    return f'{_RETRY_TAG_PREFIX}{tag}]'


def send_retry(group_chat, sender, manager, tag, message, logger=None):
    """Send a retry prompt that REPLACES the previous one instead of stacking.

    Every remedy site re-issues its prompt with ``clear_history=False``, so
    before this helper each attempt APPENDED another copy.  Autogen re-sends
    the whole message list on every call, so N attempts cost O(N) copies in
    the context window and O(N^2) tokens over the loop -- the mechanism
    behind the measurements in ``_remedy_replay_exceeded``'s docstring (982
    of 1088 calls re-sent an already-sent payload; worst payload 222x) and
    behind the 14,330 "Finish what you started" occurrences observed live
    2026-08-05.

    Retrying is legitimate; PAYING for it repeatedly is not.  A retry is a
    correction of the previous one, so history should hold the newest and
    forget the rest.  This drops every earlier message carrying the same
    tag, then sends the new one tagged, leaving AT MOST ONE retry per tag in
    context no matter how many attempts run.  Token cost becomes flat in the
    attempt count instead of quadratic, and the model sees one current
    instruction rather than a wall of near-identical repeats it is being
    told not to repeat.

    Tags are per-remedy so the sites do not clear each other: a pending
    recipe request must survive while a claim rejection is retried.

    MUTATES ``group_chat.messages`` IN PLACE (``msgs[:] = keep``).  Autogen
    holds a reference to that exact list object, so rebinding it would leave
    the manager writing to a detached list -- the same stale-reference shape
    as the frozen-stdout rotation bug (#621).  Do not "simplify" this to an
    assignment.

    Returns whatever ``initiate_chat`` returns; callers are unchanged
    otherwise.
    """
    marker = _retry_marker(tag)
    msgs = getattr(group_chat, 'messages', None)
    dropped = 0
    if isinstance(msgs, list) and msgs:
        keep = []
        for _m in msgs:
            _c = _m.get('content') if isinstance(_m, dict) else None
            if isinstance(_c, str) and marker in _c:
                dropped += 1
                continue
            keep.append(_m)
        if dropped:
            msgs[:] = keep          # in place -- see docstring
    if dropped and logger is not None:
        try:
            logger.info(
                "[RETRY-REPLACE] tag=%s dropped %d stale cop%s from history "
                "(history now %d msgs)",
                tag, dropped, 'y' if dropped == 1 else 'ies', len(msgs))
        except Exception:
            pass
    return sender.initiate_chat(
        recipient=manager, message=f'{marker} {message}', clear_history=False)


# The memory-injection sites (2406/2659/2711 above) append this hint to the
# LAST group-chat message.  It is model-facing text; it must never reach the
# user, and its presence on a terminate message defeats an exact
# == 'TERMINATE' comparison (live 2026-08-23 21:52: the user's reply was
# 'TERMINATE' plus six accumulated skeleton lines).
_MEMORY_SKELETON_PREFIX = 'Metadata/skeleton of all keys'


def _strip_memory_skeleton(text):
    lines = [ln for ln in str(text).splitlines()
             if not ln.lstrip().startswith(_MEMORY_SKELETON_PREFIX)]
    return '\n'.join(lines).strip()


def _is_terminate(content):
    # Narrower than helper._is_terminate_msg on purpose: that one is autogen's
    # is_termination_msg predicate and matches TERMINATE anywhere in the
    # content (cheap false positives — a round just ends).  Here a false
    # positive SKIPS a legitimate user-bound reply, so only a message that IS
    # the terminate token (after removing the skeleton suffix) qualifies.
    return _strip_memory_skeleton(content).upper().startswith('TERMINATE')


def _should_block_on_user_input(user_prompt, action_id, gate_value, *,
                                status='pending', autonomous=False) -> bool:
    """Should the StatusVerifier's `can_perform_without_user_input` block this action?

    A freed run (``autonomous``: every CREATE run chat() starts, and a daemon
    goal, owner 2026-11-05 "Retry first, then ask") is not stopped by a
    `pending` + `no`: the step goes back to the agent (whose freed prompt
    tells it not to ask), and a step still unfinished at the attempts bound
    goes to _ask_for_help, which asks the person and holds the step for her
    answer, or on a daemon run hands it to the owner.
    Owner 2026-11-04: "the verifier used to flip to "yes" on its own so that
    it can progress autonomously when the creator has given it freedom".
    Measured that day, Reel Studio (agent 342): this gate stopped step 2,
    which asks the person nothing, at 12:50:36 and 13:00:43.  A `completed` +
    `no` (the step has asked the person, _completed_verdict_still_waits) is
    still the gate's on every run.

    The freedom is for a step that asked nothing.  A freed step whose
    question is already out to the person (step_open_question) on her own
    turn waits at its first `pending` + `no`, as it would at the attempts
    bound anyway: handed back, the agent has nothing to do but ask again.
    Live 2026-11-29 on build #16, an English Coach built on the person's
    turn: action 3 sent the learner a sentence, the gate logged "NOT
    flagging action 3 ... freed run True" at 20:50:07, and the learner got
    "I'm here and ready when you are!" five more times in that turn; Budget
    Buddy (#326) re-posted its asking step three times over 1191 s.  Owner
    2026-11-29: creation enforces a step that cannot continue on its own,
    and a real question keeps waiting.  A daemon turn has nobody to answer
    (_a_persons_turn) and still retries first.

    Only an action that still has work left can be waiting on the USER.  A
    TERMINAL action is over — nothing the user types can change its outcome — so
    flagging one blocks the build on a question that can never resolve.

    MEASURED LIVE 2026-09-07, agent 88761328396: all five action files were on
    disk by 11:40:05 (action 5 = 'Output the extracted line verbatim',
    status='done', can_perform_without_user_input='yes'), and the state machine
    agreed — 11:41:40 `Action 5: terminated`, plus repeated `[LOCKED] Action 5 in
    terminated - skipping assignment hook`.  From 11:43:32 the gate nonetheless
    flagged action 5 eight times and the loop returned the "Step 5 ... isn't
    coming together" question at 11:46:15 and again at 11:59:52 — 20.4 minutes of
    user-visible wall clock spent asking about a step finished 6 minutes before
    the first ask.  The user answered; the build could not advance, because the
    answer addressed an action that was already over.

    WHY IT HAPPENED: the caller's `pending` branch runs
    `safe_set_state(..., PENDING)` and then sets the sticky flag.  The state
    change is correctly REFUSED on a terminal action — verified against the real
    state machine, not inferred:

        validate_state_transition(TERMINATED -> PENDING)   -> False
        [ERROR] Invalid transition: Action 5 cannot go from terminated to pending
        state after safe_set_state(PENDING)                -> terminated

    but nothing checked whether it took, so the flag was set anyway.

    DELIBERATELY NARROW.  Terminal is the only state with evidence, so terminal
    is the only case this refuses.  The stronger-looking predicate — require the
    state to read back as PENDING — would also stop blocking for ASSIGNED and
    IN_PROGRESS (ASSIGNED->PENDING is refused by the same table), changing a
    second behaviour on a hunch.  The gate's real job is untouched: a live action
    whose verifier says 'no' still blocks, which is what stops the 2026-05-08
    drift-to-'yes' that hallucinated a user confirmation.

    Terminality is asked of `lifecycle_hooks.is_terminal_state` rather than
    re-listed here — a fourth copy of that tuple is the drift this codebase keeps
    paying for.
    """
    if not autonomy_needs_user(gate_value):
        return False
    if (autonomous and status == 'pending'
            and not (_a_persons_turn()
                     and step_open_question(user_prompt, action_id) is not None)):
        return False
    try:
        if is_terminal_state(get_action_state(user_prompt, action_id)):
            return False
    except Exception:
        # Never raise into the create loop; an unreadable state degrades to the
        # previous behaviour (block), which is the safe side of this gate.
        return True
    return True


def _a_persons_turn() -> bool:
    """Whether the turn in flight is a person's (someone can answer the
    step's question): not a daemon or flywheel dispatch, by the one request
    discriminator (dispatch.is_current_request_autonomous).  An unreadable
    request kind degrades to the person's side, the interactive one.  Read
    by _should_block_on_user_input and _completed_verdict_still_waits."""
    try:
        from integrations.agent_engine.dispatch import is_current_request_autonomous
        return not is_current_request_autonomous()
    except Exception:
        return True


def _completed_verdict_still_waits(user_prompt, action_id, gate_value):
    """Does a `completed` verdict that says `no` still have the person to hear from?

    The StatusVerifier's prompt (create_agents, Response formats) lets
    `completed` carry `can_perform_without_user_input: no` when the action
    verbatim asks the user to choose, confirm or approve: on a completed
    verdict `no` describes the ACTION, not "still waiting".  Live 2026-10-30
    on the installed desktop (hartos-f9's count), 16 of 54 completed verdicts
    on send_message_to_user steps carried `no`: 8 had the reply already, 4
    were plain sends, 4 were really waiting (agent 1793365817449 actions 3 and
    4 at 18:44:09 and 18:44:40, "assumption of response"; agent 1793371954882
    action 1 at 20:23:18).  Before 51c6f6c2d the handler returned on
    `completed` before reading the flag, so those 4 closed with the child's
    reply written by the model; 51c6f6c2d gated every `completed` + `no` and
    asked without bound instead (the flag stays `no` after the reply: a replay
    asked 7 times in 7 turns and the step never closed).

    So the question is whether the person has answered THIS action in THIS
    flow, and the ledger task records that (the create loop's resume writes
    it, lifecycle_hooks.ledger_user_answered reads it): a `no` with no answer
    yet asks once; a `no` whose task holds the answer closes, unless the step
    put out a question after that answer (lifecycle_hooks.step_open_question):
    its answer is still owed, and closing there gave the step up with the new
    question never put to the person (review of c906283b6, must-fix 1: once
    the reply to an unheld question was recorded, "umm" and a re-ask ended
    GAVE_UP; the held gate's own re-ask ended the same way before it).  A
    daemon turn has nobody to ask, so its `completed` closes as it did before
    51c6f6c2d (a mislabelled `no` would otherwise park the goal: the parent
    flow finished 3 of 3, the same flow under the gate paused at action 2 with
    1 banked); holding such a step for the expert instead is PENDING the
    owner's ruling,
    asked 2026-10-30, not decided here.  The terminal case is
    _should_block_on_user_input's, downstream."""
    if not autonomy_needs_user(gate_value):
        return False
    if not _a_persons_turn():
        return False
    if not ledger_user_answered(user_prompt, action_id,
                                get_current_flow(user_prompt)):
        return True
    return step_open_question(user_prompt, action_id) is not None


def _needs_input_reply(action_id, action_text, said=''):
    """The creator line: the build asks how a step it could not bring
    together should work.  The step is named by its number (the creator
    reviewed the numbered plan) and its words, which _ask_for_help passes
    without the plan's tool syntax: live 2026-11-26 16:16:34 IST the line
    read 'Step 5 ("send_message_to_user: Get every flow's saved results
    ...")'.  A step that asked and waits answers with its own question
    instead (lifecycle_hooks.held_step_reply, the ONE hold-reply rule); this
    line said "Step N ... is waiting for your reply" then.

    ``said``: what the agent itself says the step needs, the StatusVerifier's
    verdict in the step's own window (_ask_for_help reads it).  With it the
    line says the step could not be finished and quotes it, in place of
    "isn't coming together" (owner 2026-12-01, D2: agents propose a way to
    fix it); the ask how the step should work stays."""
    step = f' ("{action_text}")' if action_text else ''
    said = str(said or '').strip()
    if said:
        why = ("could not be finished. The agent says: "
               + (said if said.endswith(('.', '?', '!')) else said + '.'))
    else:
        why = "isn't coming together from what I have so far."
    return (f"I need your input to finish building this agent. Step {action_id}"
            f"{step} {why} Tell me more about how this step should work, and "
            f"I'll continue building from there.")


def _hold_for_the_person(user_prompt, action_id, reason,
                         kind=USER_INPUT_GATE_HUMAN_REQUIRED):
    """THE hold of a step that waits for a live person's answer: the gate
    flag and its ``kind``, and the wait in both lifecycle authorities with
    the ask recorded (mark_action_waiting_for_user), so the person's next
    message is taken as the answer (_resume_prior_user_input_block) and
    recorded (record_user_answer).

    Its two callers: state_transition's USER-INPUT GATE (a verdict that the
    step needs her; ``kind`` says whether it has already asked) and
    _ask_for_help on a person's turn, for an ask the gate did not raise (the
    attempts bound that ends a freed run's step which keeps waiting for her;
    review of 4bcad9583, finding 2: held by nothing, her answer was never
    recorded, the step's `completed` + `no` asked her again, and she
    answered twice).  One writer, so the two holds cannot drift (review of
    5dfba1d2a by claude-autostart-6d: the gate's three writes were copied).

    The ledger blocks only a task that is running, so a step a `pending`
    verdict left PENDING (or one never started) is resumed first, through
    the PENDING -> IN_PROGRESS resume edge; before this the gate's block was
    refused there and the wait lived only in the flag.  A finished step
    waits for nobody (_should_block_on_user_input)."""
    task = user_tasks.get(user_prompt)
    if task is None:
        return
    try:
        if is_terminal_state(get_action_state(user_prompt, action_id)):
            return
    except Exception as exc:
        current_app.logger.warning(
            f'[USER-INPUT-GATE] Action {action_id} not held for the person: '
            f'its state could not be read ({exc})')
        return
    task._needs_user_input_action_id = action_id
    task._needs_user_input_kind = kind
    if get_action_state(user_prompt, action_id) in (ActionState.ASSIGNED,
                                                    ActionState.PENDING):
        safe_set_state(user_prompt, action_id, ActionState.IN_PROGRESS,
                       'held for the person')
    # The question the step put out, kept on its ask record (one record):
    # after a restart the window is gone, and the reply to a turn on the
    # held step repeats the question from the record (held_step_question).
    if not mark_action_waiting_for_user(
            user_prompt, action_id, reason,
            flow=get_current_flow(user_prompt),
            asked_in=request_id_list.get(user_prompt),
            question=step_question_text(user_prompt, action_id) or None):
        # Not silent: the person is still asked, and
        # _resume_prior_user_input_block lets their answer release a block
        # the ledger never held (live 2026-10-10, agent 54).
        current_app.logger.warning(
            f'[USER-INPUT-GATE] Action {action_id} waits for the person, but '
            f'the ledger refused the block')


def build_holds_a_step_for_the_person(user_id, prompt_id) -> bool:
    """True when this agent's build holds a step for the person's reply: the
    gate flag _hold_for_the_person set on their session, so they were shown
    the step's question ("I need your input ...", "... is waiting for your
    reply").  Their next message is that answer and reaches recipe() as their
    own words; any other message to an unfinished agent does not
    (hart_intelligence_entry resume_build_input; review of cfa9e29ee).  A
    loop-break's flag (USER_INPUT_GATE_RECOVERABLE_STALL) asked nobody.

    With no flag (a restart, or an evicted session, between the ask and the
    reply) it asks what the gate itself asks then
    (_resume_prior_user_input_block): whether the action the build stands on
    waits for this person in the ledger (person_waits_on).  The action is
    the session's, or, with no session, where the saved progress says the
    build stands (detect_and_resume_progress, what initialize_with_resume
    reads).  Review of 49eee800d, must-fix 2: reading the flag only lost the
    reply after a restart, which the gate's ledger read had taken."""
    user_prompt = f'{user_id}_{prompt_id}'
    task = user_tasks.get(user_prompt)
    if isinstance(getattr(task, '_needs_user_input_action_id', None), int):
        return (getattr(task, '_needs_user_input_kind', None)
                != USER_INPUT_GATE_RECOVERABLE_STALL)
    try:
        if task is not None:
            current, flow = getattr(task, 'current_action', None), get_current_flow(user_prompt)
        else:
            flow, current, _progress, _done = detect_and_resume_progress(prompt_id, user_prompt)
        return isinstance(current, int) and bool(person_waits_on(user_prompt, current, flow))
    except Exception as exc:
        logging.getLogger(__name__).warning(
            '[USER-INPUT-GATE] could not read whether %s waits for the person: %s',
            user_prompt, exc)
        return False


def _ask_for_help(user_prompt, prompt_id, action_id, action_text, reason):
    """Hand an action the agent could not finish to someone who can (#106).

    Owner, 2026-09-14: when an autonomous agent cannot do an action, ask a
    human or an expert (the Claude co-pilot, which reaches goals through MCP
    list_goals and steer_goal); never record a completion that did not happen.
    This is the one place the create loop asks.  A live user is asked
    directly, and the step is held for her answer (_hold_for_the_person),
    whichever bound asked: the gate's own hold is kept, and the attempts
    bound's ask and the loop-break's flag are held here.  On an autonomous
    run nobody reads a question, so the action is held as waiting (PENDING,
    which the ledger records as BLOCKED, with blocked_reason input_required)
    and handed on through GoalManager.escalate_goal: to this node's expert
    model first when it has one (the daemon runs the goal's next turn on it,
    #106d), else to the owner and the co-pilot, with the goal parked where
    they see it.
    """
    from integrations.agent_engine.dispatch import is_current_request_autonomous
    # The question the step put out and the person has not answered, read
    # once for both branches: on her turn it means the step waits for her
    # reply; on a daemon turn it goes to the goal's person, not the expert
    # model (Part B; the owner's 2026-10-31 ruling).
    _question = None
    _gc = None
    try:
        _gc = get_registered_groupchat(user_prompt)
        _asked = window_question(list(getattr(_gc, 'messages', None) or []),
                                 action_id, recorded_answers(user_prompt, action_id)
                                 ) if _gc is not None else None
        _question = _asked[1] if _asked else None
    except Exception:
        current_app.logger.debug(
            f'[ASK-FOR-HELP] action {action_id}: the window could not be read '
            f'for a question', exc_info=True)
    # B2 (owner 2026-12-01, D2): "owner receives the questions always in
    # plain words but agents shd propose a way to fix it".  What the agent
    # itself says is needed: the StatusVerifier's latest verdict in this
    # window, its message (pending or error: "the missing evidence or user
    # input") or, on a completed verdict the loop did not accept, its
    # fallback_action.  Only a verdict from this step's own window, from its
    # latest dispatch on (the seam window_question reads): after [ADVANCE]
    # the step before's verdict stays last, and a step that wrote none would
    # hand its person that step's words (review rv_8e57, F1).  Read once for
    # both branches: the person on her own turn is told it below, and a
    # background goal's person through the hand-off.  With no verdict there
    # the cause is said as before.
    _said = ''
    _msgs = list(getattr(_gc, 'messages', None) or []) if _gc is not None else []
    _at = latest_dispatch_index(_msgs, action_id)
    if _at is not None:
        from hartos.reuse_recipe import _reuse_parsed_verdict
        _verdict = next((v for v in map(_reuse_parsed_verdict, reversed(_msgs[_at:]))
                         if v is not None), None)
        if _verdict:
            _field = ('fallback_action'
                      if str(_verdict.get('status') or '').strip().lower()
                      in ('completed', 'success') else 'message')
            _said = str(_verdict.get(_field) or '').strip()
    if not is_current_request_autonomous():
        # A step the gate already holds keeps its own hold and kind.  The
        # loop-break only flags its step (RECOVERABLE_STALL, a stall an
        # expert may retry on a daemon run) and holds nothing, so on her
        # turn that step is held here (review of 5dfba1d2a: unheld, a
        # re-post of the asking request was recorded as her answer, and a
        # lost flag asked her twice).
        _task = user_tasks.get(user_prompt)
        if (getattr(_task, '_needs_user_input_action_id', None) != action_id
                or getattr(_task, '_needs_user_input_kind', None)
                == USER_INPUT_GATE_RECOVERABLE_STALL):
            _hold_for_the_person(user_prompt, action_id,
                                 f'asked the person: {reason}')
        _kind = getattr(user_tasks.get(user_prompt), '_needs_user_input_kind', None)
        # A step whose question already reached her waits for her reply; it
        # has not failed to come together.  Live 2026-11-18 18:09 IST, email
        # agent 1794820266612 (local 4B): step 2 sent its draft asking for
        # her review, and she was told "Step 2 ... isn't coming together ...
        # tell me more about how this step should work".  She is answered
        # with the step's own question, on its record or in its window (a
        # card's too), whatever kind the gate recorded (held_step_question);
        # a step the gate says asked, with no question found, gets
        # held_step_reply's line.
        _flow = get_current_flow(user_prompt)
        _asked = held_step_question(user_prompt, action_id, _flow)
        if _asked:
            return _asked
        if _kind == USER_INPUT_GATE_AWAITING_REPLY or _question is not None:
            return held_step_reply(user_prompt, action_id, _flow)
        return _needs_input_reply(action_id,
                                  helper_fun.strip_authored_tool_prefix(action_text),
                                  _said)
    # Only the goal's person's notice carries what the agent says: the reply
    # below goes to the hive worker, never to a person.
    _told = f'{reason}. The agent says: {_said}' if _said else reason
    _ledger = user_ledgers.get(user_prompt)
    _task = _ledger.tasks.get(f"action_{action_id}") if _ledger else None
    if _task is not None:
        _task.set_blocked_reason('input_required')
    if get_action_state(user_prompt, action_id) == ActionState.ASSIGNED:
        safe_set_state(user_prompt, action_id, ActionState.IN_PROGRESS,
                       'asked for help before it started')
    safe_set_state(user_prompt, action_id, ActionState.PENDING,
                   f'asked for help: {reason}')
    from core.chat_client import daemon_goal_id
    from hartos.threadlocal import thread_local_data
    goal_id = daemon_goal_id(thread_local_data.get_request_id())
    if _question and goal_id:
        # Asked via the goal's card (B2b), recorded as REUSE records it, so
        # the goal's next turn takes the card's answer (escalation_answer_for).
        record_ask_delivered(user_prompt, action_id, thread_local_data.get_request_id(),
                             _asked[0], get_current_flow(user_prompt),
                             via='escalation', question=_question)
    # The step's open question (read above) goes to the goal's person; the
    # one hand-off REUSE uses too, so both write one record shape.
    stage = hand_goal_to_its_person(goal_id, user_prompt, prompt_id, action_id,
                                    action_text, _told,
                                    get_current_flow(user_prompt), ask=_question)
    current_app.logger.warning(
        f'[ASK-FOR-HELP] action {action_id} of {user_prompt}: {reason}; '
        f'goal {goal_id or "unknown"} handed to {stage or "nobody"}')
    step = f' ("{action_text}")' if action_text else ''
    # The prefixes live in core.constants: the hive worker recognises this
    # reply by them (core.agent_tools.is_help_pause) and holds its task
    # instead of recording the sentence as a result.
    if stage == 'expert':
        return (f"{HELP_EXPERT_REPLY_PREFIX} step {action_id}{step} could not "
                f"be finished autonomously ({reason}). It takes this goal's "
                f"next turn.")
    return (f"{HELP_PAUSED_REPLY_PREFIX} step {action_id}{step} could not be "
            f"finished autonomously ({reason}). It is waiting for the owner or "
            f"the co-pilot.")


def _ask_when_a_guard_gives_up(user_prompt, prompt_id, action_id, group_chat, reason):
    """The stall or cycle guard gave up on a step that is not done: ask for
    help, as the user-input gate does, instead of breaking out of the loop.

    `break` fell to the tail of get_response_group, which hands the person the
    group chat's last message.  Live on build 75, 2026-11-15 21:07 IST, the
    Research Assistant (93676680129) stalled on step 3 for 121 iterations and
    the person was sent the StatusVerifier's verdict: "Action completed. The
    user has explicitly provided the research topic: 'The integration of
    artificial intelligence with renewable energy ...'" (a topic nobody gave).
    ac44d6bfd closed the same leak for a step in ERROR; these two guards were
    the other exits.  The messages are stored as the break's tail stored them,
    so the next turn resumes from the same window.

    Both guards' counts start again from zero, as the attempts bound resets
    _exec_retries before it asks: they live on user_tasks, which outlives the
    turn, so a kept count gave the person's answer one round and the same
    question again (review of b972e755b: the cycle guard asked again after 10
    of 10 answers)."""
    _ut = user_tasks.get(user_prompt)
    if _ut is not None:
        _ut._stall_key, _ut._stall_iters = None, 0
        _ut._cycle_key, _ut._cycle_entries = None, None
    messages[user_prompt] = group_chat.messages
    try:
        action_text = user_tasks[user_prompt].get_action(action_id - 1)
    except Exception:
        action_text = ''
    return _ask_for_help(user_prompt, prompt_id, action_id, action_text, reason)


def _is_serving_escalation_expert(user_prompt, action_id, request_id):
    """Whether this daemon turn is the expert assigned to this exact block.

    The goal row is the existing escalation authority used by the daemon to
    select its model. Checking it here avoids a second flag and prevents an
    ordinary background retry from clearing either consent or user-input
    gates. Only recoverable stalls call this helper.
    """
    try:
        from core.chat_client import daemon_goal_id
        goal_id = daemon_goal_id(request_id)
        if not goal_id:
            return False
        from integrations.social.models import AgentGoal, db_session
        with db_session(commit=False) as db:
            goal = db.query(AgentGoal).filter_by(id=goal_id).first()
            escalation = (
                (getattr(goal, 'config_json', None) or {}).get('escalation')
                if goal is not None else None
            ) or {}
        return (
            escalation.get('next') == 'expert'
            and str(escalation.get('action_id')) == str(action_id)
            and escalation.get('user_prompt') == user_prompt
        )
    except Exception:
        logging.getLogger(__name__).debug(
            '[USER-INPUT-GATE] Expert escalation lookup failed',
            exc_info=True)
        return False


#: From this many failed saves of the same kept answer, the failure is logged
#: at error: storage has been refusing the person's answer for that many of
#: their turns.
_UNSAVED_ANSWER_ERROR_AFTER = 3

#: How many of the messages sent while an answer waits unsaved are kept
#: beside it, newest kept: without a bound, 61 failed turns made one 62-line
#: message for the model's next round, and a small context could not hold it
#: (hartos-00's review of b599e7f98, Minor 3).
_UNSAVED_ANSWER_LATER_MAX = 10


def _same_message(a, b):
    """Two messages are the same message when they differ only in surrounding
    spaces: a resend, not a new message.  Case stays: 'Ba' is the person's own
    word (hartos-00's review of b599e7f98, Minor 4)."""
    return str(a or '').strip() == str(b or '').strip()


def _newest_kept(words, action_id):
    """The newest _UNSAVED_ANSWER_LATER_MAX of ``words`` kept beside the
    answer to ``action_id``; how many older ones went is logged, never their
    text."""
    words = list(words)
    if len(words) > _UNSAVED_ANSWER_LATER_MAX:
        logging.getLogger(__name__).warning(
            "[USER-INPUT-GATE] %d older message(s) kept beside the answer to "
            "action %s are no longer kept (the newest %d are)",
            len(words) - _UNSAVED_ANSWER_LATER_MAX, action_id,
            _UNSAVED_ANSWER_LATER_MAX)
        words = words[-_UNSAVED_ANSWER_LATER_MAX:]
    return words


def _keep_unsaved_answer(task, action_id, answer, flow, later=(), failed_in=None):
    """Keep a person's answer the ledger could not save, to be retried at
    their next turn before anything else (_resume_prior_user_input_block).

    ``later`` is what they sent while it waited (hartos-00's review of
    077e779b7, item 4: a message whose retry also failed was dropped without
    a word); the model gets it after the answer once the answer saves, and
    it is never recorded as the answer.  ``before`` is what an earlier,
    dropped answer owed this turn's round (_answer_owed_to_turn): the turn
    keeping this answer runs no round, so those words wait here and reach
    the person's round with it, never a daemon tick's (hartos-00's review of
    ca2e52c91, finding 1).  The newest _UNSAVED_ANSWER_LATER_MAX of each are
    kept.  ``failed_in`` is the request whose save just failed: the turn's
    "couldn't save" line is for that turn only (item 3).  ``sent_in`` is the
    request the person sent the answer in (the first failure's): once a
    later request saves it, the record keeps it beside that request
    (record_user_answer), so a late retry of it is no second answer (review
    of 9cd51ded9, finding a)."""
    kept = getattr(task, '_unsaved_answer', None)
    same = isinstance(kept, dict) and kept.get('action_id') == action_id
    failures = (kept.get('failures', 0) if same else 0) + 1
    before = _newest_kept(
        (list(kept.get('before') or []) if same else [])
        + list(getattr(task, '_answer_owed_to_turn', None) or []), action_id)
    task._answer_owed_to_turn = None
    task._unsaved_answer = {'action_id': action_id, 'text': answer,
                            'flow': flow, 'failures': failures,
                            'before': before,
                            'later': _newest_kept(later, action_id),
                            'failed_in': failed_in,
                            'sent_in': (kept.get('sent_in') if same else None)
                            or failed_in}
    (logging.getLogger(__name__).error
     if failures >= _UNSAVED_ANSWER_ERROR_AFTER
     else logging.getLogger(__name__).warning)(
        "[USER-INPUT-GATE] The person's answer to action %s could not be "
        "saved (%d times); it is kept and retried before their next message",
        action_id, failures)


def _unsaved_answer_reply(user_prompt):
    """The turn's reply while a person's answer is kept unsaved, or None.

    Only on the person's turn whose save of it just failed (failed_in):
    a turn that did not try it, because its action no longer waits for them
    or because it is a daemon's, gets no line and runs as usual (hartos-00's
    review of 077e779b7, item 3: once the expert resumed the action, every
    later turn got this line and no model round until a restart).  Worded so
    the person does not resend, and true either way: on their next message
    the kept answer is saved and passed on, or, once its step no longer
    waits for them, passed on as context (hartos-00's review of ca2e52c91,
    finding 4)."""
    task = user_tasks.get(user_prompt)
    kept = getattr(task, '_unsaved_answer', None) if task is not None else None
    if not isinstance(kept, dict):
        return None
    try:
        from integrations.agent_engine.dispatch import is_genuine_user_request
        request_id = request_id_list.get(user_prompt)
        if not is_genuine_user_request(request_id):
            return None
    except Exception:
        return None
    if kept.get('failed_in') is None or str(kept.get('failed_in')) != str(request_id):
        return None
    return (f"I couldn't save your answer to step {kept.get('action_id')} yet. "
            f"I've kept it and will pass it on with your next message, so "
            f"there's no need to send it again.")


def _answer_for_this_turn(user_prompt, text):
    """This turn's message once a kept answer was saved or dropped at its
    start (_answer_owed_to_turn): the words the model has not seen, in the
    order the person sent them, then this turn's words, one per line; a new
    message that repeats one of them is a resend and is dropped.  Owed to
    the PERSON's round only: a daemon or expert turn gets ``text`` unchanged
    and leaves the words for the person (hartos-00's review of ca2e52c91,
    finding 1: a daemon tick's round got 'ba\\nhello\\ntick').  Owed to one
    round only, and taken only when that round starts (get_response_group):
    a turn refused before its round leaves them owed (#260)."""
    task = user_tasks.get(user_prompt)
    owed = getattr(task, '_answer_owed_to_turn', None) if task is not None else None
    if owed is None:
        return text
    try:
        from integrations.agent_engine.dispatch import is_genuine_user_request
        if not is_genuine_user_request(request_id_list.get(user_prompt)):
            return text
    except Exception:
        return text
    task._answer_owed_to_turn = None
    parts = list(owed)
    if not any(_same_message(text, p) for p in parts):
        parts.append(text)
    return '\n'.join(parts)


def _resume_prior_user_input_block(user_prompt, text, failure=False, card=None):
    """Resume only a block that predates a genuine inbound user turn.

    ``get_response_group`` can set ``_needs_user_input_action_id`` while its
    own AutoGen round is running. Clearing the flag after that round treated
    the request which created the block as the answer to it. Background daemon
    retries were also able to clear it. Checking before the turn's round with
    the canonical request classifier keeps both cases apart.  Never on a turn
    held for another one: get_response_group calls this after its holds.

    A person's reply to a question the current step's window holds, which
    nothing held for them (a send that asked, the gate never flagged), enters
    the same gate as a wait the ledger never held: the one writer records it,
    and a save the ledger refuses keeps it for their next turn (reviews of
    65db06972 and c906283b6).

    ``card``: a goal's card answer for the current step (B2b,
    escalation_answer_for), taken as the person's reply.
    """
    if failure:
        return False
    # Only the person's own words answer a step.  A build resuming on the
    # agent's saved input runs on the person's request id (it must not yield
    # to the person who is chatting), and below, a person's turn's text
    # answers a held step and any question the window holds ("any later
    # request answers it"): the agent's goal sentence was recorded as the
    # child's answer (review of cfa9e29ee).
    if card is None and not turn_text_is_the_persons.get():
        return False
    task = user_tasks.get(user_prompt)
    if task is None:
        return False
    try:
        from integrations.agent_engine.dispatch import is_genuine_user_request
        request_id = request_id_list.get(user_prompt)
        is_user = is_genuine_user_request(request_id)
    except Exception as exc:
        logging.getLogger(__name__).warning(
            '[USER-INPUT-GATE] Could not classify request; keeping any '
            'block: %s', exc)
        return False
    if card is not None:
        text, request_id, is_user = card['answer'], card['request_id'], True
    flow = get_current_flow(user_prompt)
    # A kept answer is only for an action that still waits for the person
    # (its gate flag, or person_waits_on in the ledger).  Once the assigned
    # expert resumed it, nothing would ever retry the answer, and every
    # later turn got "I couldn't save your answer ..." with no model round
    # (hartos-00's review of 077e779b7, item 3).
    #
    # Dropped, its words still reach the person's own next round, as context
    # and never as an answer (hartos-00's review of b599e7f98, Medium 2: the
    # expert resumed the step, the person had been told there was no need to
    # send it again, and the model got only their next message).  On the
    # person's turn only: _answer_for_this_turn feeds every turn's round, so
    # handed over on a daemon tick the words would have been that tick's
    # input.  On any other turn the kept answer stays as it is; its line is
    # only for the turn whose retry failed, so it locks nobody out.  The
    # gate below records only this turn's own message as an open ask's
    # answer, so the old answer to a different question never fills a new
    # step.  A kept answer waits only in its own flow: action ids restart per
    # flow, and flow 1's action 3 flagged again is not flow 0's (hartos-00's
    # review of ca2e52c91, finding 3: 'ba' was recorded against flow 0 and
    # flow 1's gate cleared with no answer).  The words are added to what is
    # owed, never written over it (finding 2).
    _kept = getattr(task, '_unsaved_answer', None)
    _kept_flow = _kept.get('flow', flow) if isinstance(_kept, dict) else flow
    if is_user and isinstance(_kept, dict) and not (
            _kept_flow == flow and (
                getattr(task, '_needs_user_input_action_id', None) == _kept.get('action_id')
                or person_waits_on(user_prompt, _kept.get('action_id'), _kept_flow))):
        _later_words = [w for w in list(_kept.get('later') or []) if str(w or '').strip()]
        _words = [w for w in list(_kept.get('before') or []) + [_kept.get('text')]
                  + list(_kept.get('later') or []) if str(w or '').strip()]
        logging.getLogger(__name__).info(
            '[USER-INPUT-GATE] Action %s no longer waits for the person: its '
            'kept answer and %d later message(s) go to this turn as context, '
            'not as an answer', _kept.get('action_id'), len(_later_words))
        task._answer_owed_to_turn = (
            list(getattr(task, '_answer_owed_to_turn', None) or []) + _words) or None
        task._unsaved_answer = None
    action_id = getattr(task, '_needs_user_input_action_id', None)
    _adopted = False
    if not isinstance(action_id, int):
        # The flag lives on the in-memory task and a restart between the ask
        # and the reply loses it, so the first reply after a restart was
        # ignored and the person asked again (G5).  The ledger keeps the
        # person's wait as the ask mark_action_waiting_for_user recorded, so
        # a PERSON's turn takes it back, for the action the loop is on, when
        # that action still waits for them in this flow (person_waits_on).
        # Never a daemon or expert turn: the `_attempt > 3` park and the
        # verifier hook leave a task BLOCKED with input_required too, and
        # deriving a gate there made the expert's #106d turn and the turn
        # after the owner resumed the goal ask for help again with the wrong
        # reason; nor a block with no ask, which is a park nobody was asked
        # about; nor the lowest blocked task, which took action 3's reply
        # for action 2 (hartos-00's review of cb13208d2, items 1, 4, 5).
        current = getattr(task, 'current_action', None)
        if (is_user and isinstance(current, int)
                and person_waits_on(user_prompt, current, flow)):
            logging.getLogger(__name__).info(
                '[USER-INPUT-GATE] action %s waits for the person in the ledger '
                'with no gate flag (restart between the ask and the reply); '
                'taking the reply for it', current)
            _taken_kind = USER_INPUT_GATE_HUMAN_REQUIRED
        elif (is_user and isinstance(current, int)
                and ledger_holds_no_block(user_prompt, current)
                and reply_closes_open_question(user_prompt, current, text,
                                               request_id)):
            # Nothing holds the step for the person, yet its window holds a
            # question they were sent (a send that asks, which the gate never
            # held).  Their reply on their own turn is its answer: only a
            # recorded answer closes a question (lifecycle_hooks.
            # window_asked), so unrecorded, the step's output written after
            # their reply never counted and the step ended GAVE_UP (review of
            # 65db06972, must-fix 3).  Taken into this gate as a wait the
            # ledger never held, it is recorded by the one writer below, and
            # a save the ledger refuses keeps it for their next turn like any
            # answer (review of c906283b6: recorded beside the gate, a refused
            # save dropped it).  Never on a daemon or expert turn (is_user),
            # never the asking request's own retry, and never for a step a
            # park holds BLOCKED: a person's unrelated message does not
            # answer a park.
            logging.getLogger(__name__).info(
                '[USER-INPUT-GATE] action %s: the person replied to the '
                'question its window holds, which nothing held for them; '
                'taking the reply for it', current)
            _taken_kind = USER_INPUT_GATE_AWAITING_REPLY
            _adopted = True
        else:
            return False
        action_id = current
        task._needs_user_input_action_id = action_id
        task._needs_user_input_kind = _taken_kind
    if card is not None and action_id != getattr(task, 'current_action', None):
        return False        # the card answers the current step only
    gate_kind = (getattr(task, '_needs_user_input_kind', None)
                 or USER_INPUT_GATE_HUMAN_REQUIRED)
    if is_user:
        # REUSE's rule: the request that asked is not its own answer.  The
        # 10-19 web retry storm re-posts a request id, and a retried first
        # message must not close the question it raised.
        _ask = ledger_open_ask(user_prompt, action_id, flow)
        if _ask is not None and str(_ask.get('request_id') or '') == str(request_id or ''):
            logging.getLogger(__name__).info(
                '[USER-INPUT-GATE] Keeping action %s blocked: request %r is '
                'the one that asked', action_id, request_id)
            if _adopted:
                # Taken into the gate above, with nothing holding the step:
                # the flag goes again rather than outlive this turn (review
                # of 328ad07d0).
                task._needs_user_input_action_id = None
                task._needs_user_input_kind = None
            return False
    else:
        try:
            is_expert = (
                gate_kind == USER_INPUT_GATE_RECOVERABLE_STALL
                and _is_serving_escalation_expert(
                    user_prompt, action_id, request_id)
            )
        except Exception as exc:
            logging.getLogger(__name__).warning(
                '[USER-INPUT-GATE] Could not classify request; keeping action '
                '%s blocked: %s', action_id, exc)
            return False
        if not is_expert:
            logging.getLogger(__name__).info(
                '[USER-INPUT-GATE] Keeping action %s blocked: request %r is '
                'neither a user reply nor its assigned expert turn',
                action_id, request_id)
            return False

    # An answer an earlier turn could not save is kept on the task and
    # retried first, before this turn's words: the next message is not the
    # answer (hartos-00's review, item 2: once storage came back, "what time
    # is it" was recorded as the answer).  Kept in memory only, so a restart
    # loses it and the next message is taken as the answer; storage is what
    # failed there.
    _kept = getattr(task, '_unsaved_answer', None)
    _retrying = bool(is_user and isinstance(_kept, dict)
                     and _kept.get('action_id') == action_id)
    answer = _kept.get('text') if _retrying else text
    answer_flow = _kept.get('flow', flow) if _retrying else flow
    # What the person sent while the answer waited goes to the model after
    # it, never as the answer (item 4); a repeat of either is a resend.
    _later = list(_kept.get('later') or []) if _retrying else []
    _later_if_kept = _later + ([text] if _retrying and str(text or '').strip()
                               and not _same_message(text, answer)
                               and not any(_same_message(text, w) for w in _later)
                               else [])

    if is_user:
        # The answer itself is recorded once below (record_user_answer),
        # tagged with the flow it answers; the resume carries no evidence.
        resumed = resume_from_user_input(
            user_prompt, action_id,
            'User supplied input for the blocked action')
    else:
        resumed = resume_blocked_action(
            user_prompt, action_id,
            'Assigned expert is retrying the recoverable stalled action',
            evidence={
                'source': 'escalation_expert',
                'action_id': action_id,
                'request_id': str(request_id),
                'timestamp': datetime.utcnow().isoformat(),
            })
    # Clear the CREATE-loop gate only after the canonical ledger accepted the
    # resume.  If storage is unavailable the same attributed answer can be
    # retried; clearing the marker here would strand the still-BLOCKED task.
    # A block the ledger never held is the other case: block_for_user_input
    # refuses a task that is not in progress, and the gate was flagged anyway
    # (live 2026-10-10, agent 54: a resumed session's FAILED action_2), so no
    # resume can ever succeed and every answer got the same question back.
    # Nothing durable is waiting there; this attributed answer releases it.
    if not resumed and ledger_holds_no_block(user_prompt, action_id):
        # Every reply to an unheld question lands here (taken above), so
        # that is no warning.
        _log = logging.getLogger(__name__)
        (_log.info if _adopted else _log.warning)(
            '[USER-INPUT-GATE] Releasing action %s: the ledger never held its '
            'block, so %s answers it', action_id,
            'a genuine user reply' if is_user else 'its assigned expert turn')
        resumed = True
    if not resumed:
        logging.getLogger(__name__).warning(
            '[USER-INPUT-GATE] Keeping action %s blocked: durable resume from '
            '%s failed', action_id,
            'a genuine user reply' if is_user else 'its assigned expert turn')
        if is_user:
            _keep_unsaved_answer(task, action_id, answer, answer_flow,
                                 _later_if_kept, request_id)
        return False
    if is_user:
        # ONE writer of the person's answer, for the durable resume and for
        # the release above alike (the ledger refused the block, so the resume
        # wrote nothing; without this record the next `completed` + `no` asked
        # the same question again).  Tagged with the flow: action_id restarts
        # per flow and the flow boundary keeps the ledger (create_action_with_
        # ledger's reuse branch; add_actions_to_ledger skips a task id it
        # already holds), so flow 1's action_1 is flow 0's task.
        # _completed_verdict_still_waits reads it through lifecycle_hooks.
        # ledger_user_answered (the one reader).
        # The same record closes the ask (same save).  An answer that could
        # not be recorded durably clears nothing: the gate stays and the
        # answer is KEPT on the task and retried at the person's next turn
        # before their new words (_keep_unsaved_answer above); until it
        # saves, the turn says so and runs no model round (get_response_group,
        # _unsaved_answer_reply).  record_user_answer logs the cause.
        # Recorded under this request, whose turn posts the words: its retry
        # posting them again closes no question its round put out.  A kept
        # answer also names the request it came in, so that request's late
        # retry is no second answer (review of b1fb02abd, must-fixes 1 and 2:
        # recorded under that request instead, this one's retry closed its
        # own new question, and its later words became a second answer).
        if not record_user_answer(user_prompt, action_id, answer, answer_flow,
                                  request_id=request_id,
                                  sent_in=_kept.get('sent_in') if _retrying else None):
            logging.getLogger(__name__).warning(
                '[USER-INPUT-GATE] Keeping action %s flagged: the person\'s '
                'answer could not be recorded on the ledger', action_id)
            _keep_unsaved_answer(task, action_id, answer, answer_flow,
                                 _later_if_kept, request_id)
            return False
        if _retrying:
            # The failed turns returned before any model round, so the model
            # has seen neither the answer nor what came before or while it
            # waited: this turn's round carries them, in the order sent, added
            # to anything already owed (hartos-00's review of ca2e52c91,
            # finding 2: an assignment here overwrote 'ba' and 'hello').
            task._answer_owed_to_turn = (
                list(getattr(task, '_answer_owed_to_turn', None) or [])
                + list(_kept.get('before') or []) + [answer] + _later)
        task._unsaved_answer = None
    # The wait was projected into both authorities (mark_action_waiting_for_
    # user: ledger BLOCKED + ActionState PENDING) and the resume moved only
    # the ledger.  Left PENDING, the loop re-reads the verdict still at the
    # tail: the verifier hook answers 'allow' without moving a PENDING action,
    # the claim handler's [COMPLETION-GATE] leaves it open, and the lap
    # repeats to the stall guard, the person receiving the verifier's message
    # as the reply (hartos-f9's replay of 49afbeba4: action 2 pending for
    # every turn run, 120 laps).  Before 49afbeba4 the false [CLAIM REJECTED]
    # re-posted the action and moved the state by accident.  Runs for the
    # expert path too, and covers the release above.
    if get_action_state(user_prompt, action_id) == ActionState.PENDING:
        safe_set_state(user_prompt, action_id, ActionState.IN_PROGRESS,
                       'the person answered' if is_user
                       else 'the assigned expert took the action')
    task._needs_user_input_action_id = None
    task._needs_user_input_kind = None
    task._needs_help_reason = None
    logging.getLogger(__name__).info(
        '[USER-INPUT-GATE] %s action %s from %s',
        'Resumed', action_id,
        'a genuine user reply' if is_user else 'its assigned expert turn')
    return True


def _attach_for_create_turn(agents_object, text, user_prompt):
    """CREATE's Tier-1 per-turn attach, the one REUSE's turn uses
    (core.agent_tool_menu.attach_for_turn, which also fits the grown schema
    to the live n_ctx): a turn that drifts into a capability the build-time
    task never named (an agent asked to vote on an experiment) gets it
    before the model sees the turn.  On the pair create_agents registered
    service tools on: the Helper proposes, the Assistant executes.  Never
    raises; a failure is logged and the turn runs with the tools it has."""
    try:
        from core.agent_tool_menu import attach_for_turn
        from integrations.service_tools import service_tool_registry
        _new, _n = attach_for_turn(text, agents_object['helper'],
                                   agents_object['assistant'],
                                   service_tool_registry)
        if _new:
            current_app.logger.info(
                f"Tier-1 turn attach: +{_new} -> {_n} tools")
    except Exception as _e:
        current_app.logger.warning(
            f"turn attach skipped: {_e} for session: {user_prompt}",
            exc_info=True)


def _attach_named_for_create_step(agents_object, action_text, user_prompt):
    """The tools a CREATE step names, attached before the step is posted,
    by the helpers REUSE's per-action named attach uses
    (reuse_recipe._attach_named_tools_for_action): _tool_name_candidates
    reads the `<tool>: <argument>` title, attach_for_names gives the Helper
    the schema and the Assistant the function, and the schema is fitted to
    the live n_ctx with the named tools and the send kept.

    Live 2026-11-18 19:13-19:17 IST, research agent 1795008854159 created on
    the local 4B: the build gate kept 0 of 8 service tools (goal_tags=[]),
    and "Execute Action 2: crawl4ai: Fetch the top result pages" ran with no
    crawl4ai to call; the model asked the person instead, and the step was
    banked with an empty tool.  The per-turn attach (_attach_for_create_turn)
    reads only the person's words, once per turn, and a creation turn walks
    several steps.

    A step's prose names its tools too, read by the rule the completion
    check holds it to (lifecycle_hooks.text_named_tools over every name the
    attach can attach).  Live 2026-11-29 23:49 IST, agent 358 "Daily News
    Channel" on the tablet: step 1 "Use crawl4ai to read the BBC World RSS
    feed at http://..." gave the title reader nothing, so no crawler was
    attached; request_tools put crawl4ai_crawl on the Helper only, and the
    Assistant posted 45 ask_person cards to the person over 15 minutes
    before a second request happened to name the crawler.  Returns the
    number of tools attached; never raises."""
    try:
        assistant = agents_object['assistant']
        helper = agents_object['helper']
        attached = getattr(assistant, '_hart_attached_tools', None)
        if attached is None:
            return 0
        from hartos.reuse_recipe import _tool_name_candidates
        from core.agent_tool_menu import (
            attach_for_names, attachable_tool_names, fit_schema_to_ctx,
            helper_tool_names, named_function_names)
        from hartos.lifecycle_hooks import (
            SEND_TOOL, action_named_tools, text_named_tools)
        from integrations.service_tools import service_tool_registry
        names = _tool_name_candidates(action_text)
        for _named in text_named_tools(action_text, attachable_tool_names(
                service_tool_registry,
                getattr(assistant, '_hart_core_tools', None))):
            if _named not in names:
                names.append(_named)
        if not names:
            return 0
        # This step's own tools: the functions its names stand for, and every
        # function the completion check demands of it.  The same protect set
        # as REUSE's _fit (core.agent_tool_menu.named_function_names), so the
        # tool this step was given is never the first one deferred.
        _protect = (named_function_names(names, service_tool_registry)
                    | set(action_named_tools([assistant, helper], action_text)[1])
                    | {SEND_TOOL})
        # A name both seats already hold needs nothing: the Helper offers it,
        # the Assistant runs it (and offers it, when it proposes).  The core
        # set CREATE registers is not in the attach ledger, so without this a
        # step naming the always-on google_search registered it again and
        # logged "-> 1 tools" (rv_66reply S3).
        _offered = helper_tool_names(helper)
        _runs = getattr(assistant, '_function_map', None) or {}
        _proposes = helper_tool_names(assistant)
        names = [n for n in names
                 if not (n in _offered and n in _runs
                         and (not _proposes or n in _proposes))]
        _n = (attach_for_names(names, helper, assistant, service_tool_registry,
                               attached,
                               core_tools=getattr(assistant, '_hart_core_tools', None))
              if names else 0)
        if not _n:
            # Nothing new on either seat, so nothing to fit: no /props probe
            # (two per post, for a step re-posted 12 times or naming a tool
            # that does not exist: rv_66reply S4).  The seats still protect
            # this step's own tools for the rest of its turn, as REUSE's _fit
            # records them on every post: re-posting "crawl4ai: ..." after
            # "execute_coding_task: ..." kept the coding tool protected, and a
            # later fit dropped crawl4ai_crawl from both seats (rv_3local's
            # review of af6a7b2ad, the ee79a6fcb failure).  A step naming only
            # tools no seat holds leaves the set as it was: an unknown name
            # replaced it, and an earlier step's tool lost its protection
            # (rv_66reply).
            if (_protect - {SEND_TOOL}) & (_offered | _proposes | set(_runs)):
                for _seat in (helper, assistant):
                    _seat._hart_turn_protect = {str(p) for p in _protect if p}
            current_app.logger.info(
                f"Tier-1 named attach: create step names {names} -> 0 tools "
                f"for session: {user_prompt}")
            return 0
        fit_schema_to_ctx(helper, protect=_protect, turn_protect=True)
        fit_schema_to_ctx(assistant, protect=_protect, turn_protect=True)
        current_app.logger.info(
            f"Tier-1 named attach: create step names {names} -> {_n} tools "
            f"for session: {user_prompt}")
        return _n
    except Exception as _e:
        current_app.logger.warning(
            f"create step named attach skipped: {_e} for session: {user_prompt}",
            exc_info=True)
        return 0


def _answer_the_pause(user_prompt, group_chat, where):
    """get_response_group's reply once a round ended for the person
    (helper_fun.pause_requested): the transcript is kept for the session's
    next turn and nothing else is touched (helper_fun.answer_the_pause)."""
    messages[user_prompt] = group_chat.messages
    return helper_fun.answer_the_pause(
        user_prompt, getattr(user_tasks.get(user_prompt), 'current_action', None),
        where)


def step_instruction(action_no, action_text, user_text) -> str:
    """The line ChatInstructor sends to run one plan step:
    'Execute Action N: <step> ,Latest User message: <the person's words>'.

    It carries the step and the person's words, nothing matched to them.  It
    used to append "[Expert Tip from <expert>]: Focus on <caps>", picked by
    word matching over 96 personas (c77ad05d9); measured live 2026-11-04 on
    Reel Studio (agent 342) every step said "[Expert Tip from STEM Education
    Expert]: Focus on math, science" because "each" is in "teaching".  Owner
    2026-11-04: an expert is opted into by the agent when it needs one (the
    consult_expert tool), never put on every agent.
    """
    return f'Execute Action {action_no}: {action_text} ,Latest User message: {user_text}'


def _order_with_results(user_prompt, action_no, text):
    """CREATE's order ``text`` for action ``action_no`` with what the earlier
    actions of the flow returned after it: the one builder REUSE's order
    uses too (helper_ledger.order_with_results).  CREATE writes a flow's
    dependencies only at the flow end (_write_action_dependencies), so every
    CREATE order carries every earlier action of the flow."""
    from hartos.helper_ledger import order_with_results, session_seats
    task = user_tasks[user_prompt]
    return order_with_results(text, '', getattr(task, 'ledger', None),
                              getattr(task, 'actions', None), action_no,
                              user_id=str(user_prompt).split('_', 1)[0],
                              seats=session_seats(user_prompt))


def _next_flow_reply(user_id, text, prompt_id, autonomous):
    """Run the next flow of this turn's plan and hand back its reply.

    How a CREATE turn moves to its next flow once the caller has advanced
    the flow index and dropped the finished flow's agents (both next-flow
    sites in get_response_group, and safe_action_boundary_check's move).
    Not yet the exception path (after_all_actions_terminated_from_exception
    in get_response_group), which advances inline and goes on with the
    finished flow's agents: no measured run reaches it (review of
    5dfba1d2a), so it waits for a test that does.  The next flow's agents are built as this run's were (the run's
    own ``autonomous``).  Its reply is this turn's reply: the next flow's run
    ends in done, a question for the person, a pause or an error, and the
    finished flow's loop has nothing left to add.  Review of 4bcad9583,
    finding 1: the two loop sites dropped the reply and went on with the
    finished flow's agents, so on a freed run flow 1's question for the
    person came back as "Action 2 must be terminal before incrementing"."""
    return get_response_group(user_id, text, prompt_id, autonomous=autonomous)


def get_response_group(user_id,text,prompt_id,Failure=False,error=None,autonomous=False):
    """
    Handles the response generation process for an agent group.
    Args:
        user_id: User identifier
        text: Input text message
        prompt_id: Prompt identifier
        Failure: Whether this is being called after a failure
        error: Error information if there was a failure
    Returns:
        Response content from the conversation
    """
    user_prompt = f'{user_id}_{prompt_id}'
    current_app.logger.info(f"START: get_response_group for user_prompt={user_prompt}, Failure={Failure}")
    # Get or create agents for this user
    if user_prompt not in user_agents:
        current_app.logger.info(f"Creating new agents for user_prompt={user_prompt}")
        try:
            author, assistant_agent, executor, group_chat, manager, chat_instructor, agents_object = create_agents(
                user_id, user_tasks[user_prompt], prompt_id, autonomous=autonomous)
            user_agents[user_prompt] = (author, assistant_agent, executor, group_chat, manager, chat_instructor,agents_object)
            messages[user_prompt] = []
            current_app.logger.info(f"Successfully created agents for user_prompt={user_prompt}")
        except Exception as e:
            current_app.logger.error(f"Failed to create agents for user_prompt={user_prompt}: {e}")
            current_app.logger.error(traceback.format_exc())
            return f"Error creating agents: {str(e)}"
    else:
        current_app.logger.info(f"Using existing agents for user_prompt={user_prompt}")
        author, assistant_agent, executor, group_chat, manager, chat_instructor,agents_object = user_agents[user_prompt]
        # Built on an earlier turn's model: this turn runs on its own (#172).
        if not helper_fun.bind_agents_to_turn_model(
                user_agents[user_prompt], config_list, user_prompt, _CREATE_GROUP):
            from core.agent_tools import held_for_another_turn_reply
            return held_for_another_turn_reply()
    clear_history = False

    # TOOL CALL AND RESPONSE CHECK.  A turn that ends while a tool call is the
    # last message leaves it unanswered: autogen's max_round cap can land there
    # (live 2026-10-04 17:16:36, agent 20, save_data_in_memory) and so can the
    # user-input gate.  Only a turn STILL RUNNING on another thread owns that
    # call; with none, it is an orphan, and answering the canned line to every
    # later message kept agent 20 unreachable until a restart.  The turn in
    # flight answers with the one held reply, as the model binding above
    # does: the canned line was no held reply to any reader, so a resumed
    # build told the person their message was not given to it (walk 11-23,
    # Reel Studio 342, 17:14:46).
    if len(group_chat.messages) > 2 and has_pending_tool_calls(group_chat.messages):
        if _another_turn_in_flight(user_prompt):
            current_app.logger.warning(
                'GOT INPUT BUT LAST MESSAGE IS tool_calls and another turn of '
                f'{user_prompt} is still running: asking the user to retry')
            from core.agent_tools import held_for_another_turn_reply
            return held_for_another_turn_reply()
        _settled = _settle_orphaned_tool_calls(group_chat, manager)
        current_app.logger.warning(
            f'[ORPHAN-TOOL-CALL] settled {_settled} unanswered call(s) left by '
            f'an ended turn of {user_prompt}; this turn proceeds')

    # The person's words are taken only once neither hold above refused the
    # turn: a held turn answers "this message was not read, send it again",
    # so it may keep nothing of it.  Taken first, the answer was recorded and
    # the step released for the turn still running, the person was told to
    # send it again, and the repeat answered the next step (hartos-17's
    # review of ba153f51d).  Still before initiate_chat: a marker created by
    # the upcoming AutoGen round is a new request for input, not an answer
    # to itself.
    # A goal's turn after its person answered on the goal's card (B2b):
    # once the gate takes it, the answer is this turn's words.
    _card = None if Failure else escalation_answer_for(
        user_prompt, getattr(user_tasks.get(user_prompt), 'current_action', None),
        get_current_flow(user_prompt), request_id_list.get(user_prompt))
    if _resume_prior_user_input_block(user_prompt, text, failure=Failure,
                                      card=_card) and _card:
        text = _card['answer']
    if not Failure:
        # The person's answer could not be saved: say so and run no model
        # round, which would only reach the gate and ask them again
        # (hartos-00's review of cb13208d2, item 2).
        _unsaved_reply = _unsaved_answer_reply(user_prompt)
        if _unsaved_reply:
            current_app.logger.warning(
                f"[USER-INPUT-GATE] {user_prompt}: the person's answer is kept "
                f"unsaved; answering without a model round")
            return _unsaved_reply

    if Failure:
        current_app.logger.warning(f'CHECK THIS OUT group_chat.messages:{group_chat.messages[-5:]}')
        current_app.logger.warning(f'CHECK THIS OUT group_chat.messages:{len(group_chat.messages)}')
        for i in range(len(group_chat.messages)):
            group_chat.messages[i]['role'] = 'user'
        clear_history = False
        if user_tasks[user_prompt].fallback == True or user_tasks[user_prompt].recipe == True:
            message = 'Lets continue the work we were doing if action is completed then ask status verifier Agent to Please tell the status of the action'
            text = f'Properly Execute Action {user_tasks[user_prompt].current_action}: {message} '
        else:
            try:
                message = user_tasks[user_prompt].get_action(user_tasks[user_prompt].current_action - 1)
                text = f'Properly Execute Action {user_tasks[user_prompt].current_action}: {message} '
            except Exception:
                message = ""
                text = f'Properly Execute Action {user_tasks[user_prompt].current_action}: {message} '
    if not Failure:
        # The words a kept answer owes the person's round are taken here,
        # once nothing above can still refuse the turn: taken at the top, a
        # turn held for another one (#172) or for a tool call still running
        # lost them, and the person was asked again (#260).
        text = _answer_for_this_turn(user_prompt, text)
    _attach_for_create_turn(agents_object, text, user_prompt)

    # Initiate or resume chat
    try:
        current_app.logger.info(f"Messages in user_prompt before init: {len(messages.get(user_prompt, []))}")

        if len(messages[user_prompt]) > 0:
            # last_agent, last_message = manager.resume(messages=messages[user_prompt])
            try:
                result = agents_object['user'].initiate_chat(recipient=manager, message=text, clear_history=clear_history,silent=False)
            except Exception as e:
                current_app.logger.error(f'Got some error it can be multiple tools called at one error:{e}')
                current_app.logger.error(traceback.format_exc())
                # current_app.logger.error(f'len of group chat :{group_chat.messages}')
                # current_app.logger.error(f' group chat :{group_chat.messages}')
                for i in range(len(group_chat.messages)):
                    group_chat.messages[i]['role'] = 'user'
                message = user_tasks[user_prompt].get_action(user_tasks[user_prompt].current_action - 1)
                text = f'Execute Action {user_tasks[user_prompt].current_action}: {message}'
                result = agents_object['helper'].initiate_chat(recipient=manager, message=text, clear_history=True,silent=False)
                return "I've encountered an issue but I'm trying to auto heal and recover"


        else:
            config = get_prompt_config_json(prompt_id)

            total_actions_for_current_flow = get_total_actions_length_for_flow(config, get_current_flow(user_prompt))

            current_app.logger.warning(
                f"current_action_id {user_tasks[user_prompt].current_action} for actions of length {total_actions_for_current_flow} and ")

            should_continue, early_response = safe_action_boundary_check(
                user_prompt, prompt_id, text, user_id, autonomous=autonomous)
            if not should_continue:
                return early_response

            current_action_id = user_tasks[user_prompt].current_action

            # Guard: clamp action_id to valid range (prevents IndexError when
            # config has more actions than the Action object's internal list)
            _action_count = len(user_tasks[user_prompt].actions)
            if current_action_id - 1 >= _action_count:
                current_app.logger.warning(
                    f"Action index {current_action_id - 1} >= action count {_action_count}, "
                    f"clamping to last action")
                current_action_id = _action_count
                user_tasks[user_prompt].current_action = current_action_id

            message = user_tasks[user_prompt].get_action(current_action_id - 1)
            current_state = get_action_state(user_prompt, current_action_id)
            _attach_named_for_create_step(agents_object, message, user_prompt)

            message = _order_with_results(
                user_prompt, user_tasks[user_prompt].current_action,
                step_instruction(user_tasks[user_prompt].current_action, message, text))
            _push_thinking(user_id, f'Executing action {user_tasks[user_prompt].current_action} of {_action_count}...')
            # No second publish here.  `message` at this point is the raw model
            # instruction — 'Execute Action N: <prompt> ,Latest User message:
            # <...>' — and publishing it put
            # the whole internal prompt in the user's thinking bubble, right
            # after the clean line above (task #649).  The user got two bubbles
            # per action: one readable, one internal.  The readable one already
            # carries the signal, so the internal one is pure leak.
            task_time[prompt_id] = {'timer':time.time(),'times':[]}

            # Only transition if we're in ASSIGNED state (first time)
            if current_state == ActionState.ASSIGNED:
                #lifecycle2 ASSIGNED->IN_PROGRESS
                safe_set_state(user_prompt, current_action_id, ActionState.IN_PROGRESS,
                               "first action start")
            else:
                force_state_through_valid_path(user_prompt, current_action_id, ActionState.IN_PROGRESS,
                               "first action start")
                current_app.logger.warning(
                    f"Expected ASSIGNED state but found {current_state.value} for action {current_action_id}")
            result = chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False,silent=False)

        # FIX: autogen clears group_chat.messages after initiate_chat() returns.
        # Recover from chat_instructor's own chat_messages which ARE preserved.
        _chat_history = chat_instructor.chat_messages.get(manager, [])
        if _chat_history and len(group_chat.messages) == 0:
            group_chat.messages.extend(_chat_history)
            current_app.logger.info(f"[MSG-RECOVERY] Recovered {len(_chat_history)} messages from chat_instructor")
        current_app.logger.info(f"group_chat.messages len={len(group_chat.messages)}")

        # Main processing loop
        while_loop_iterations = 0
        max_iterations = 300  # Time-based: ~5s per iteration = ~25 min max
        _pipeline_start = time.time()
        _pipeline_timeout = 1800  # 30 minutes — CREATE is the learning phase, needs time
        # Per-run replay ledger for _remedy_replay_exceeded (see its docstring).
        _remedy_attempts = {}
        # The verdict message [LAST-ACTION] has already settled (see there).
        _spent_verdict = None

        while while_loop_iterations < max_iterations:
            # Hard timeout: don't let pipeline run forever
            if time.time() - _pipeline_start > _pipeline_timeout:
                current_app.logger.warning(f"Pipeline timeout after {_pipeline_timeout}s, saving progress")
                break
            while_loop_iterations += 1
            current_action_id = user_tasks[user_prompt].current_action
            json_obj = None  # Reset each iteration — set by state_transition JSON parse paths

            current_app.logger.info(f"WHILE LOOP ITERATION #{while_loop_iterations} , Current Action Id:{current_action_id}")

            # YIELD-TO-USER (#129).  Owner ruling 2026-10-04: every background
            # agent pauses while the person is using the computer and resumes,
            # idempotently, once they are actually idle; the VLM loop's own
            # pause was never enough.  Measured that day (gui_app.log): the
            # one gate (dispatch.should_yield_to_user) was CLOSED on
            # user_present 19:12:55-19:20:56 while coding-daemon turn
            # daemon_d69d24f8 ran autogen rounds straight through it, holding
            # the single local-LLM permit -- the gate was consulted only per
            # daemon tick, never between the rounds of a turn already
            # running.  Now every speaker selector asks helper_fun.
            # yield_between_rounds first and returns None, which ends the
            # round before the next model call and marks this turn
            # (helper_fun.pause_requested).  This read, and the one after the
            # loop for its own exits, answer for it.
            #
            # RETURN, not break: break falls to the tail-message return and
            # hands the user the group chat's last line (the 2026-09-06
            # lesson of the USER-INPUT-GATE below).  Nothing else is touched:
            # the action keeps its state, the ledger its task, messages[] the
            # transcript, so the goal's next dispatch -- which the daemon
            # issues only once the gate is open -- re-enters this session and
            # continues the same round; a second pause while the person is
            # still there is the same reply again, with no model call.  The
            # dispatchers hold the reply for later (core.agent_tools.
            # is_user_pause): not a result, not a failure, not a parked goal.
            if helper_fun.pause_requested():
                return _answer_the_pause(
                    user_prompt, group_chat,
                    f"OUTER loop at iteration #{while_loop_iterations}")

            # USER-INPUT GATE (code-level enforcement):  if state_transition
            # has flagged this action as blocked on user input
            # (`can_perform_without_user_input: no`), break the OUTER loop
            # immediately so control returns to the user.  Without this
            # break the OUTER loop would keep re-executing the action and
            # the StatusVerifier would eventually flip to `yes` via
            # autonomous prompt drift, hallucinating a user confirmation
            # that never happened (2026-05-08 incident: Action 3 looped 8
            # iterations before fabricating "Sitemap structure confirmed"
            # from a user who had only typed "create a website").  The
            # flag is sticky per (user_prompt, action_id) — once set, the
            # action stays blocked until a fresh /chat call provides a
            # user reply (the /chat handler is responsible for clearing
            # the flag when the user responds).
            try:
                _blocked_action_id = getattr(
                    user_tasks[user_prompt], '_needs_user_input_action_id', None,
                )
                if _blocked_action_id is not None and _blocked_action_id == current_action_id:
                    # ASK, don't break.  `break` fell through to the tail-message
                    # return at the bottom of this function, which hands the user
                    # whatever the Assistant last said.  Measured live 2026-09-06
                    # on agent 12165936867: this gate fired 8x, the loop broke at
                    # iteration #6, and the user received "Successfully added
                    # diverse local RSS feeds..." with success=True and NO recipe
                    # written.  The question was never asked, so the user could
                    # not answer and the build could never resume.  Same failure
                    # the `_attempt > 3` escape below already fixed.
                    try:
                        _blocked_text = user_tasks[user_prompt].get_action(
                            current_action_id - 1)
                    except Exception:
                        _blocked_text = ''
                    current_app.logger.info(
                        f"[USER-INPUT-GATE] OUTER loop returning at iteration "
                        f"#{while_loop_iterations}: Action {current_action_id} is "
                        f"flagged as needing user input.  Asking the user for it."
                    )
                    # The old `break` reached the tail write at the end of this
                    # function; :4213 reads this list next turn to decide resume,
                    # so returning early must still store it.  (The `_attempt > 3`
                    # escape deliberately does NOT — it never did.  The two sites
                    # differ on purpose; do not unify without measuring that.)
                    messages[user_prompt] = group_chat.messages
                    _help_reason = (
                        getattr(user_tasks[user_prompt], '_needs_help_reason', None)
                        or 'the verifier says it needs input from a person')
                    user_tasks[user_prompt]._needs_help_reason = None
                    return _ask_for_help(user_prompt, prompt_id, current_action_id,
                                         _blocked_text, _help_reason)
            except Exception as _gate_err:
                current_app.logger.debug(
                    f"[USER-INPUT-GATE] outer-loop gate check failed (non-blocking): {_gate_err}"
                )

            # === LEDGER v2.0: Heartbeat + Budget/SLA using KNOWN state (not LLM) ===
            _ledger = user_ledgers.get(user_prompt)
            if _ledger:
                _task_id = f"action_{current_action_id}"
                _task = _ledger.tasks.get(_task_id)
                if _task:
                    # Heartbeat: agent is alive and working on this action
                    _task.heartbeat()

                    # Budget enforcement: abort if budget exhausted
                    if _task.is_budget_exhausted():
                        current_app.logger.warning(
                            f"[BUDGET] Task {_task_id} budget exhausted "
                            f"(spark={_task.spark_spent}/{_task.spark_budget}, "
                            f"time={_task.time_spent_s}/{_task.time_budget_s})")
                        _task.post_status("Budget exhausted — aborting", progress_pct=_task.progress_pct)
                        safe_set_state(user_prompt, current_action_id, ActionState.ERROR,
                                       "budget exhausted")
                        break

                    # SLA advisory: flag breach but don't block
                    if _task.is_sla_breached() and not _task.sla_breached:
                        _task.mark_sla_breached()
                        _task.post_status("SLA breached — continuing but flagged")
                        current_app.logger.warning(f"[SLA] Task {_task_id} SLA breached")

            track_lifecycle_hooks(current_action_id, group_chat, user_prompt)

            # Load persona info from config
            role = load_persona_role(prompt_id, user_prompt)

            current_app.logger.info('inside while')
            current_state = get_action_state(user_prompt, current_action_id)

            # No-progress stall guard (REACHABLE — placed before the condition
            # branches below that `continue` past the late guard ~4463, whose
            # `_any_recipes` progress check is also suppressed once an EARLIER
            # action saved a recipe).  An action stuck in a "requested" state
            # whose OWN recipe never arrives otherwise spins to max_iterations
            # (300, ~25 min).  Per-action counter via stall_guard_step; resets
            # on any progress.  Live 2026-06-04: a chat via the speculative-
            # expert CREATE path stalled on action 2 (recipe_requested; action 1
            # already done) and looped all 300 -> generic TERMINATE, no history.
            _ut = user_tasks[user_prompt]
            _sg_key, _sg_iters, _sg_break = stall_guard_step(
                getattr(_ut, '_stall_key', None),
                getattr(_ut, '_stall_iters', 0),
                current_action_id, current_state,
                os.path.exists(os.path.join(
                    PROMPTS_DIR,
                    f'{prompt_id}_{get_current_flow(user_prompt)}_{current_action_id}.json')),
            )
            _ut._stall_key, _ut._stall_iters = _sg_key, _sg_iters
            if _sg_break:
                current_app.logger.warning(
                    f"[STALL-GUARD] action {current_action_id} stuck in "
                    f"{current_state.value} for {_sg_iters} iterations with no "
                    f"recipe — breaking clean (was spinning to max_iterations)")
                return _ask_when_a_guard_gives_up(
                    user_prompt, prompt_id, current_action_id, group_chat,
                    'the step made no progress')

            # Second no-progress SIGNAL feeding the SAME break decision above —
            # not a second guard.  stall_guard_step counts consecutive iterations
            # in ONE state and resets on every transition and every terminal
            # state, so it cannot see an action going round in a circle: live
            # 2026-08-04 action 2 churned assigned -> in_progress ->
            # status_verification_requested -> completed -> terminated ->
            # recipe_requested -> terminated -> recipe_requested ->
            # recipe_received, resetting the stall counter the whole way while
            # the loop ran toward max_iterations and starved the chat hot path.
            _cg_key, _cg_entries, _cg_break = cycle_guard_step(
                getattr(_ut, '_cycle_key', None),
                getattr(_ut, '_cycle_entries', None),
                current_action_id, current_state,
                os.path.exists(helper_fun.safe_prompt_path(
                    prompt_id, get_current_flow(user_prompt), current_action_id)),
            )
            _ut._cycle_key, _ut._cycle_entries = _cg_key, _cg_entries
            if _cg_break:
                current_app.logger.warning(
                    f"[CYCLE-GUARD] action {current_action_id} re-entered the "
                    f"same states without finishing "
                    f"({dict((s.value, n) for s, n in _cg_entries.items())}) — "
                    f"breaking clean instead of draining max_iterations")
                return _ask_when_a_guard_gives_up(
                    user_prompt, prompt_id, current_action_id, group_chat,
                    'the step went round without finishing')

            # A verdict left over from the previous action is not this one's
            # (#101): after [ADVANCE] the old verdict and TERMINATE stay last,
            # and crediting them to the new action completed it unrun.  The
            # branches below post the current action instead.  Only for an
            # action that has not started: a started action's own recipe or
            # fallback round carries no dispatch marker and is still its own.
            _stale_owner = None
            if (len(group_chat.messages) >= 2
                    and group_chat.messages[-1]['name'] == 'ChatInstructor'
                    and _is_terminate(group_chat.messages[-1]['content'])):
                _stale_owner = stale_for_unstarted_action(
                    group_chat.messages, -2, user_prompt, current_action_id)
            _stale_verdict = _stale_owner is not None
            if _stale_verdict:
                current_app.logger.info(
                    f"[STALE-VERDICT] messages[-2] belongs to action "
                    f"{_stale_owner}; not crediting it to action "
                    f"{current_action_id}, which has not started")
            elif (_spent_verdict is not None
                    and len(group_chat.messages) >= 2
                    and group_chat.messages[-2] is _spent_verdict):
                # Already settled by [LAST-ACTION]; the branches below route
                # the finished flow ([AUTO-ADVANCE] -> [FLOW-COMPLETE]).
                _stale_verdict = True
                current_app.logger.info(
                    f"[SPENT-VERDICT] messages[-2] was already settled for "
                    f"action {current_action_id}; completing the flow")
            if (not _stale_verdict and group_chat.messages
                    and group_chat.messages[-1]['name'] == 'ChatInstructor'
                    and _is_terminate(group_chat.messages[-1]['content'])):
                current_app.logger.info(f"group_chat.messages[-2]['content'] {group_chat.messages[-2]['content'][:10]}..")
                json_obj = retrieve_json(group_chat.messages[-2]["content"])

                # LIFECYCLE HOOK - Check if JSON status is valid
                # 4-6. Process verifier response, in the flow it belongs to: a
                # recorded answer is a step's receipt only in its own flow.
                hook_result = lifecycle_hook_process_verifier_response(
                    user_prompt, json_obj, user_tasks,
                    flow=get_current_flow(user_prompt))

                if hook_result['action'] == 'gave_up':
                    # The gate refused this action's completion claims to its
                    # bound and recorded GAVE_UP (an honest, retryable failure).
                    # Move on the way [RECIPE-GIVEUP] does; posting nothing,
                    # because the old verdict + TERMINATE still at the tail are
                    # then stale for the next action and route it to
                    # [EXECUTE-PENDING].  Re-reading them here instead would
                    # spin: the COMPLETION-GATE below `continue`s without
                    # posting for any action that is not COMPLETED.
                    current_app.logger.warning(
                        f"[GAVE-UP] action {current_action_id}: "
                        f"{hook_result['message']}")
                    if current_action_id < len(user_tasks[user_prompt].actions):
                        user_tasks[user_prompt].current_action = current_action_id + 1
                        user_tasks[user_prompt].recipe = False
                        user_tasks[user_prompt].fallback = False
                        continue
                    break
                if hook_result['action'] != 'allow':
                    if hook_result['action'] == 'force_fallback':
                        # The lifecycle hook is the sole owner of the verified
                        # COMPLETED transition.  Preserve the completion-side
                        # bookkeeping that used to live in state_transition:
                        # timing, verdict history, and autonomous fallback
                        # routing are not duplicate state authorities.
                        _verified_action_id = settled_action_id(
                            json_obj.get('action_id'), current_action_id)
                        if (not user_tasks[user_prompt].fallback
                                and not user_tasks[user_prompt].recipe
                                and prompt_id in task_time):
                            current_app.logger.info(
                                'UPDATED TIMER for verified action %s',
                                _verified_action_id)
                            _timing = task_time[prompt_id]
                            _timing.setdefault('times', []).append(
                                time.time() - _timing.get('timer', time.time()))
                        user_tasks[user_prompt].new_json.append(json_obj)

                        _generated_fallback = str(
                            json_obj.get('fallback_action') or '').strip()
                        _flow_now = get_current_flow(user_prompt)
                        if (_generated_fallback
                                and _bank_action_recipe_from_trace(
                                    user_prompt, prompt_id, _flow_now,
                                    _verified_action_id, group_chat)):
                            # The work that ran IS the recipe (#88, #106), as
                            # in the claim handler below; asking the model to
                            # describe it is a fallible round-trip.  Close the
                            # verified action and post nothing: next lap the
                            # claim handler finds it done with its file on
                            # disk ([ALREADY DONE] / [LAST-ACTION]) and moves
                            # on.  This path became live on 2026-09-27: before,
                            # the TERMINATE after each verdict had already
                            # closed the action (without a receipt) before
                            # this hook ran.
                            user_tasks[user_prompt].fallback = False
                            user_tasks[user_prompt].recipe = False
                            force_state_through_valid_path(
                                user_prompt, _verified_action_id,
                                ActionState.TERMINATED,
                                'verified; recipe banked from its trace')
                            _close_finished_action_asks(
                                user_prompt, prompt_id, _verified_action_id)
                            continue
                        if _generated_fallback:
                            # The verifier already supplied the fallback, so
                            # keep the autonomous path and request the recipe
                            # directly.  The direct edge is part of the
                            # canonical lifecycle transition table.
                            user_tasks[user_prompt].fallback = False
                            user_tasks[user_prompt].recipe = True
                            safe_set_state(
                                user_prompt, _verified_action_id,
                                ActionState.RECIPE_REQUESTED,
                                'verified completion supplied fallback')
                            message = request_recipe_for_action(
                                _verified_action_id, prompt_id, role,
                                user_prompt)
                        else:
                            safe_set_state(
                                user_prompt, _verified_action_id,
                                ActionState.FALLBACK_REQUESTED,
                                "hook_result force_fallback")
                            user_tasks[user_prompt].fallback = True
                            user_tasks[user_prompt].recipe = False
                            message = hook_result['message']
                    else:
                        message = hook_result['message']

                    current_app.logger.error(f"lifecycle_hook_check_json_status {hook_result['message']}")
                    result = chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False)
                    continue

                recipe_result = lifecycle_hook_track_recipe_completion(user_prompt, json_obj, user_tasks)

                if recipe_result['action'] == 'save_recipe_and_terminate':
                    # Only set state here - don't do business logic yet
                    current_app.logger.info(' Recipe completion detected - state updated to RECIPE_RECEIVED')

                if not json_obj:
                    json_obj = individual_json[user_prompt]
                if json_obj and type(json_obj)==dict and 'status' in json_obj.keys():
                    if json_obj['status'].lower() == 'requires_breakdown':
                        # Handle subtask breakdown in main loop
                        current_app.logger.info(f"[Main Loop] Action {current_action_id} requires breakdown")
                        if 'subtasks' in json_obj and len(json_obj['subtasks']) > 0:
                            success = add_subtasks_to_ledger(
                                user_prompt, current_action_id, json_obj['subtasks'], user_ledgers
                            )
                            if success:
                                current_app.logger.info(f"Added {len(json_obj['subtasks'])} subtasks from main loop")
                                # Auto-sync handles ledger update via safe_set_state below
                        safe_set_state(user_prompt, current_action_id, ActionState.PENDING, "breakdown requested")
                        # Continue to work on subtasks
                        pending_subtasks = get_pending_subtasks(user_prompt, current_action_id, user_ledgers)
                        if pending_subtasks:
                            next_subtask = pending_subtasks[0]
                            message = f"Work on subtask: {next_subtask.description}"
                            result = chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False)
                        continue
                    elif json_obj['status'].lower() == 'completed' and 'recipe' not in json_obj.keys():
                        json_action_id = int(float(json_obj.get('action_id', current_action_id)))

                        # === LLM HALLUCINATION DEFENSE ===
                        # Cross-reference LLM-claimed action_id against KNOWN state.
                        # The pipeline knows which action was assigned — the LLM can lie.
                        _claim_valid = True
                        _rejection_reason = None
                        _claim_ledger = user_ledgers.get(user_prompt)

                        # Check 1: the verdict settles the posted action, whatever
                        # id the model wrote.  One rule, shared with
                        # state_transition and reuse (settled_action_id).
                        json_action_id = settled_action_id(json_action_id, current_action_id)

                        if _claim_ledger:
                            _claimed_task_id = f"action_{json_action_id}"
                            _claimed_task = _claim_ledger.tasks.get(_claimed_task_id)

                            if _claimed_task:
                                from agent_ledger import TaskStatus as _TS
                                # Already completed (e.g. by state_transition during initiate_chat)?
                                # Skip re-processing, just advance to next action.
                                if _claimed_task.status in (_TS.COMPLETED, _TS.TERMINATED,
                                                            _TS.CANCELLED, _TS.SKIPPED):
                                    # Check if recipe was already saved for this action
                                    flow = get_current_flow(user_prompt)
                                    _recipe_file = helper_fun.safe_prompt_path(prompt_id, flow, json_action_id)
                                    if not os.path.exists(_recipe_file):
                                        # Bank from the execution trace FIRST — the tool calls
                                        # that already ran ARE the recipe; re-asking the 4B is
                                        # a fallible LLM round-trip that left flows unbanked
                                        # for weeks (memory: flywheel_action_banking_gap_
                                        # 2026-06-11, goal 60834540771).
                                        if _bank_action_recipe_from_trace(
                                                user_prompt, prompt_id, flow, json_action_id,
                                                group_chat):
                                            _close_finished_action_asks(
                                                user_prompt, prompt_id, json_action_id)
                                    if not os.path.exists(_recipe_file):
                                        if _remedy_replay_exceeded(
                                                _remedy_attempts,
                                                ('recipe', prompt_id, json_action_id)):
                                            # Asked _REMEDY_MAX_ATTEMPTS times and the file is
                                            # STILL absent.  os.path.exists() above is unchanged
                                            # by the model failing to save, so re-entering this
                                            # branch re-sends a byte-identical request forever
                                            # (measured 170x).  Advance unbanked instead — the
                                            # action itself did complete; only its recipe is
                                            # missing, and _bank_action_recipe_from_trace already
                                            # had first refusal.
                                            current_app.logger.warning(
                                                f"[RECIPE-GIVEUP] {_claimed_task_id} action "
                                                f"{json_action_id}: still unbanked after "
                                                f"{_REMEDY_MAX_ATTEMPTS} requests — advancing "
                                                f"without a recipe rather than replaying")
                                            if json_action_id < len(user_tasks[user_prompt].actions):
                                                user_tasks[user_prompt].current_action = json_action_id + 1
                                                user_tasks[user_prompt].recipe = False
                                        else:
                                            # Trace banking failed — request it from the model
                                            current_app.logger.info(
                                                f"[RECIPE-NEEDED] {_claimed_task_id} completed but recipe not saved, requesting")
                                            user_tasks[user_prompt].recipe = True
                                            user_tasks[user_prompt].fallback = False
                                            _recipe_msg = request_recipe_for_action(json_action_id, prompt_id, role, user_prompt)
                                            # Replace the previous request instead of stacking it:
                                            # os.path.exists(_recipe_file) is still False next lap
                                            # if the model did not bank one, so the SAME request
                                            # goes out again (measured 170x).  One copy in context.
                                            result = send_retry(
                                                group_chat, chat_instructor, manager,
                                                f'recipe-{json_action_id}', _recipe_msg,
                                                logger=current_app.logger)
                                            _rh = chat_instructor.chat_messages.get(manager, [])
                                            if _rh and len(group_chat.messages) == 0:
                                                group_chat.messages.extend(_rh)
                                    else:
                                        current_app.logger.info(
                                            f"[ALREADY DONE] {_claimed_task_id} completed + recipe saved, advancing")
                                        if json_action_id < len(user_tasks[user_prompt].actions):
                                            user_tasks[user_prompt].current_action = json_action_id + 1
                                            user_tasks[user_prompt].recipe = False
                                            user_tasks[user_prompt].fallback = False
                                            current_app.logger.info(
                                                f"[ADVANCE] current_action: {json_action_id} -> {json_action_id + 1}")
                                        else:
                                            user_tasks[user_prompt].current_action = json_action_id
                                            user_tasks[user_prompt].fallback = True
                                            user_tasks[user_prompt].recipe = False
                                            current_app.logger.info(
                                                f"[LAST-ACTION] action {json_action_id} is last in flow")
                                            if (get_action_state(user_prompt, json_action_id)
                                                    == ActionState.TERMINATED):
                                                # Lifecycle over and recipe on disk: there is
                                                # no fallback left to ask for.  Falling through
                                                # hit the COMPLETION-GATE (COMPLETED only), which
                                                # `continue`d without posting, so this verdict
                                                # was re-read every lap to max_iterations and
                                                # no flow recipe was saved (live 2026-09-25,
                                                # prompts 91790350001 / 7700000611).  Mark it
                                                # spent: next lap takes [AUTO-ADVANCE] ->
                                                # [FLOW-COMPLETE], the canonical flow finish.
                                                user_tasks[user_prompt].fallback = False
                                                _spent_verdict = group_chat.messages[-2]
                                                continue
                                    if json_action_id < len(user_tasks[user_prompt].actions) and os.path.exists(_recipe_file):
                                        continue

                                # Check: Integrity — has task data been corrupted?
                                elif _claim_valid and not _claimed_task.verify_integrity():
                                    _claim_valid = False
                                    _rejection_reason = (
                                        f"Task {_claimed_task_id} integrity check failed — "
                                        f"data_hash mismatch, possible corruption")
                            else:
                                _claim_valid = False
                                _rejection_reason = f"Task {_claimed_task_id} not found in ledger"

                        if not _claim_valid:
                            current_app.logger.error(f"[CLAIM REJECTED] {_rejection_reason}")
                            if _remedy_replay_exceeded(
                                    _remedy_attempts,
                                    ('claim', prompt_id, current_action_id, _rejection_reason)):
                                # Same action rejected for the same reason
                                # _REMEDY_MAX_ATTEMPTS times.  _claim_valid is recomputed from
                                # whatever the model claims next, so a model that keeps
                                # re-claiming one task keeps landing here with identical text
                                # (measured 75x).  Stop and keep the progress already saved —
                                # the same thing the wall-clock timeout above does.
                                current_app.logger.error(
                                    f"[CLAIM-GIVEUP] action {current_action_id} rejected "
                                    f"{_REMEDY_MAX_ATTEMPTS}x for an unchanged reason — "
                                    f"stopping instead of replaying: {_rejection_reason}")
                                break
                            message = (f"Your completion claim was rejected: {_rejection_reason}. "
                                       f"Continue working on action {current_action_id}.")
                            # Replace the previous rejection instead of stacking it:
                            # _claim_valid is recomputed each lap, so a model that
                            # keeps re-claiming lands here with identical text
                            # (measured 75x).  One copy in context, not 75.
                            result = send_retry(
                                group_chat, chat_instructor, manager,
                                f'claim-{current_action_id}', message,
                                logger=current_app.logger)
                            continue

                        # A ledger claim is not a completion receipt.  This
                        # branch runs after the lifecycle hook; if it did not
                        # establish COMPLETED, re-drive the canonical verifier
                        # instead of repairing state drift by fabricating it.
                        _current_state = get_action_state(user_prompt, json_action_id)
                        if _current_state != ActionState.COMPLETED:
                            current_app.logger.warning(
                                '[COMPLETION-GATE] action %s reached ledger routing '
                                'without lifecycle evidence; leaving it open',
                                json_action_id)
                            continue

                        # Detect and add any dynamic tasks from the response
                        detect_and_add_dynamic_tasks(user_prompt, json_obj, json_action_id, text)

                        # Log ledger status
                        current_app.logger.info(f"[Ledger] {get_ledger_status_for_logging(user_prompt)}")

                        if not user_tasks[user_prompt].fallback and not user_tasks[user_prompt].recipe:
                            # Check if we can move to next action
                            if json_action_id > len(user_tasks[user_prompt].actions):
                                # Last action completed
                                user_tasks[user_prompt].fallback = True
                            else:
                                # Move to next action
                                user_tasks[user_prompt].current_action = json_action_id
                                user_tasks[user_prompt].fallback = True
                else:
                    current_app.logger.warning(f'it is not a json object the error is:')
                    current_app.logger.info('it is not a json object You should ask status verifier to give response in proper format & not move ahead to next action')
                    if group_chat.messages and group_chat.messages[-1]['role'] == 'tool':
                        current_app.logger.info('GOT role is tool')
                        break
                    # FIX: Better message construction based on current state
                    if current_state == ActionState.FALLBACK_REQUESTED:
                        message = f"@Assistant: To Get Action {current_action_id} fallback: Ask USER what actions should be taken if current actions fail in the future"
                    elif current_state == ActionState.RECIPE_REQUESTED:
                        message = request_recipe_for_action(current_action_id,  prompt_id, role, user_prompt)
                    elif current_state == ActionState.FALLBACK_RECEIVED:
                        message = set_fallback_flags_and_request_recipe(chat_instructor, current_action_id, manager, prompt_id, role, user_prompt)
                        continue
                    else:
                        actions_prompt = user_tasks[user_prompt].get_action(current_action_id - 1)
                        message = f'Finish what you started, Do not go into loop and do not repeat same thing in different way, Continue with action {current_action_id}: {actions_prompt}'

                    # Replace the previous nudge instead of stacking it.  This is
                    # the site that produced 14,330 copies of "Finish what you
                    # started, Do not go into loop..." on 2026-08-05 — an
                    # anti-repetition instruction that was itself repeated into
                    # the context window.  Unlike the recipe/claim sites it has
                    # no _remedy_replay_exceeded bound, so replacement (not a
                    # cap) is what keeps it correct AND cheap.
                    result = send_retry(
                        group_chat, agents_object['helper'], manager,
                        f'nojson-{current_action_id}', message,
                        logger=current_app.logger)
                    continue

                current_app.logger.info('resuming chat')
                current_action_id = user_tasks[user_prompt].current_action

                #When all actions in a particular flow ends or for the last action
                if current_action_id >= len(user_tasks[user_prompt].actions):
                    if user_tasks[user_prompt].recipe == True:  # Request Recipe For last action
                        message = request_recipe_for_action_last(current_action_id, prompt_id, role, user_prompt)

                    elif user_tasks[user_prompt].fallback == True:  # Request fallback For last action
                        message = request_fallback_for_action_last(current_action_id,  user_prompt)

                    else:  # All actions should be in terminated state now
                        # Check if ledger has pending tasks that can be done autonomously
                        if should_continue_autonomously(user_prompt):
                            # Use smart routing to get next task
                            next_task = get_smart_next_task(user_prompt)
                            if next_task:
                                current_app.logger.info(f'[Autonomous] Smart routing: Next task {next_task.task_id}: {next_task.description}')
                                # Inject ledger awareness into the message
                                message = f'Continue with next pending task: {next_task.description}'
                                message = inject_ledger_awareness(message, user_prompt)
                                result = chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False, silent=False)
                                continue

                        # BEFORE moving to next action lets do THESE SAFETY CHECKS:
                        lifecycle_check = lifecycle_hook_check_all_actions_terminated(user_prompt, user_tasks)

                        if lifecycle_check['action'] != 'allow':
                            current_app.logger.error(f"lifecycle_hook_enforce_complete_lifecycle {lifecycle_check['message']}")
                            message = lifecycle_check['message']

                            # Only initiate chat if there's an actual message (not None)
                            # None would trigger AutoGen to ask for interactive input, causing EOFError
                            if message:
                                result = chat_instructor.initiate_chat(recipient=manager, message=message,
                                                                       clear_history=False)
                            else:
                                current_app.logger.info(f"Lifecycle check action '{lifecycle_check['action']}' with no message - continuing")
                            continue

                        user_tasks[user_prompt].new_json.append(json_obj)
                        safe_increment_action(user_prompt)  # all actions completed
                        return _finish_flow(user_id, prompt_id, user_prompt, text,
                                            autonomous)
                    result = chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False,silent=False)
                else:
                    # user_tasks[user_prompt].current_action = int(json_obj['action_id'])
                    current_app.logger.info(f'current action {user_tasks[user_prompt].current_action} & fallback {user_tasks[user_prompt].fallback} & recipe {user_tasks[user_prompt].recipe}')
                    user_tasks[user_prompt].new_json.append(json_obj)
                    try:
                        message = user_tasks[user_prompt].get_action(current_action_id - 1)
                    except Exception:
                        flow, json_response = after_all_actions_terminated_from_exception(assistant_agent, chat_instructor, flow,
                                                                                          group_chat, manager, prompt_id, user_prompt)
                        # Save flow recipe (same as Path 1 and Path 2)
                        _save_flow_recipe(flow, prompt_id, user_prompt, user_id, group_chat)

                        if all_flows_completed(prompt_id, get_total_flows(user_prompt), user_prompt):
                            update_agent_creation_to_db(prompt_id)
                            current_app.logger.info('[ALL-FLOWS-DONE] Agent creation complete (exception path)')
                            return 'Agent Created Successfully'
                        else:
                            # Advance to next flow — same cleanup as Path 1/Path 2
                            user_tasks[user_prompt].recipe = False
                            user_tasks[user_prompt].fallback = False
                            safe_increment_flow(user_prompt, prompt_id)
                            config = get_prompt_config_json(prompt_id)
                            flow_actions = config['flows'][get_current_flow(user_prompt)]['actions']
                            if user_prompt in user_ledgers:
                                del user_ledgers[user_prompt]
                            user_tasks[user_prompt] = create_action_with_ledger(flow_actions, user_id, prompt_id, user_prompt)
                            del user_agents[user_prompt]

                    current_app.logger.info('checking for fallback and recipe')

                    if user_tasks[user_prompt].recipe == True:
                        message = request_recipe_for_action(current_action_id,  prompt_id, role, user_prompt)
                    elif user_tasks[user_prompt].fallback == True:
                        message = request_fallback_for_action(current_action_id,  user_prompt)
                    else:
                        # user_tasks[user_prompt].current_action = user_tasks[user_prompt].current_action+1
                        message = get_execute_next_action_message(prompt_id, user_prompt)
                        # The step just built gets the tools its own text
                        # names before it is posted, as the two
                        # step_instruction posts do: this third post attached
                        # nothing (rv_66reply's review of 5ad7c05f8; the
                        # author's own run of 18 Nov posted step 3 here).
                        _attach_named_for_create_step(
                            agents_object,
                            user_tasks[user_prompt].get_action(
                                user_tasks[user_prompt].current_action - 1),
                            user_prompt)
                        # `message` is the model instruction, not a user-facing
                        # line — publishing it put the internal prompt in the
                        # thinking bubble (task #649).  Announce the action in
                        # words instead; `message` still goes to the model below.
                        _push_thinking(user_id, f'Starting action {current_action_id}...')
                        safe_set_state(user_prompt, current_action_id, ActionState.IN_PROGRESS, "action start")

                    result = chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False, silent=False)

                    # REPLACE the force_state_through_valid_path line with:
                    current_state = get_action_state(user_prompt, current_action_id)

                    # Only set IN_PROGRESS for appropriate states
                    if current_state == ActionState.ASSIGNED:
                        # New action starting
                        force_state_through_valid_path(user_prompt, current_action_id, ActionState.IN_PROGRESS,
                                                       "new action start")
                    elif current_state == ActionState.ERROR:
                        # Retrying after error
                        force_state_through_valid_path(user_prompt, current_action_id, ActionState.IN_PROGRESS,
                                                       "retry after error")
                    elif current_state in [ActionState.COMPLETED, ActionState.TERMINATED]:
                        # Action already done - this is likely why you're seeing the error
                        current_app.logger.warning(
                            f"Action {current_action_id} already {current_state.value}, not changing state")
                    elif current_state == ActionState.FALLBACK_REQUESTED and user_tasks[user_prompt].fallback:
                        # Force route to user for fallback
                        message = request_fallback_for_action(current_action_id, user_prompt)
                        result = chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False,
                                                               silent=False)

                        continue
                    else:
                        # For other states (FALLBACK_REQUESTED, RECIPE_REQUESTED, etc.), keep current state
                        current_app.logger.info(f"Keeping current state: {current_state.value}")

                current_app.logger.info("\n=== Chat Summary ===")
                current_app.logger.info("\n=== Full response ===")
                # current_app.logger.info(result)
            elif current_state == ActionState.FALLBACK_REQUESTED and user_tasks[user_prompt].fallback:
                # Force route to user for fallback
                message = request_fallback_for_action(current_action_id,  user_prompt)
                result = chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False,
                                                       silent=False)

                continue

            elif group_chat.messages and group_chat.messages[-1]['content'].startswith('Focus on the current task at hand'):
                result = agents_object['assistant'].initiate_chat(recipient=manager, message=message, clear_history=False,silent=False)
                continue
            elif user_tasks[user_prompt].current_action <= len(user_tasks[user_prompt].actions):
                # Check if the current action was already completed by state_transition
                # or ledger routing. If so, advance instead of spinning.
                _ca = user_tasks[user_prompt].current_action
                _ca_state = get_action_state(user_prompt, _ca)
                # Also check ledger status (state_transition may not have run for this action)
                _ca_ledger_done = False
                _ca_ledger = user_ledgers.get(user_prompt)
                if _ca_ledger:
                    _ca_task = _ca_ledger.tasks.get(f"action_{_ca}")
                    if _ca_task:
                        from agent_ledger import TaskStatus as _TS
                        _ca_ledger_done = _ca_task.status in (_TS.COMPLETED, _TS.TERMINATED)
                if _ca_state in (ActionState.COMPLETED, ActionState.TERMINATED, ActionState.GAVE_UP) or _ca_ledger_done:
                    # Check if recipe file exists before advancing
                    _flow = get_current_flow(user_prompt)
                    _recipe_path = helper_fun.safe_prompt_path(prompt_id, _flow, _ca)
                    if (not os.path.exists(_recipe_path)
                            and _ca_state != ActionState.GAVE_UP
                            and _bank_action_recipe_from_trace(
                                user_prompt, prompt_id, _flow, _ca, group_chat)):
                        # The tool calls that ran are the recipe (#88), as in the
                        # claim handler; asking the verifier to write one is a
                        # description of the work, not the work (#106).
                        _close_finished_action_asks(user_prompt, prompt_id, _ca)
                        continue
                    if not os.path.exists(_recipe_path):
                        # Same bound as the 'recipe' site above (#485).  Asking
                        # again is the only remedy on this branch, and a reply that
                        # never parses leaves the file missing, so without a cap
                        # it re-sent the request every lap: live 2026-09-13,
                        # agent 87400889007 action 8, 31 re-requests in 2m48s,
                        # stopped only when the HTTP turn ended.  Keyed per flow
                        # so flow 1's action 8 cannot inherit flow 0's budget.
                        if _remedy_replay_exceeded(
                                _remedy_attempts, ('recipe', prompt_id, _flow, _ca)):
                            current_app.logger.warning(
                                f'[RECIPE-GIVEUP] action {_ca}: still unbanked after '
                                f'{_REMEDY_MAX_ATTEMPTS} AUTO-ADVANCE requests — '
                                f'stopping instead of replaying')
                            if _ca < len(user_tasks[user_prompt].actions):
                                user_tasks[user_prompt].current_action = _ca + 1
                                user_tasks[user_prompt].recipe = False
                                user_tasks[user_prompt].fallback = False
                                continue
                            break
                        # #89: count consecutive re-requests for THIS action with
                        # no recipe landing — each one means the model's prior
                        # recipe response failed to parse.  Pass the PRIOR-failure
                        # count so the request escalates a corrective "emit ONLY
                        # JSON" directive instead of re-sending the same prompt.
                        _pf = getattr(user_tasks[user_prompt], '_recipe_parse_failures', None)
                        if _pf is None:
                            _pf = {}
                            user_tasks[user_prompt]._recipe_parse_failures = _pf
                        _prior = _pf.get(_ca, 0)
                        _pf[_ca] = _prior + 1
                        current_app.logger.info(
                            f'[AUTO-ADVANCE] action {_ca} done but recipe not saved '
                            f'(attempt {_prior + 1}) — requesting recipe')
                        user_tasks[user_prompt].recipe = True
                        user_tasks[user_prompt].fallback = False
                        # Directly request recipe via initiate_chat
                        _recipe_msg = request_recipe_for_action(
                            _ca, prompt_id, role, user_prompt, parse_failures=_prior)
                        try:
                            result = chat_instructor.initiate_chat(
                                recipient=manager, message=_recipe_msg, clear_history=False, silent=False)
                        except Exception as _recipe_err:
                            current_app.logger.warning(f'[RECIPE-REQUEST] initiate_chat failed: {_recipe_err}, will retry')
                            # Don't fake a recipe — retry on next iteration
                        # Recover messages
                        _rh = chat_instructor.chat_messages.get(manager, [])
                        if _rh and len(group_chat.messages) == 0:
                            group_chat.messages.extend(_rh)
                        # Fallback: if state_transition didn't save the recipe file,
                        # search recovered messages for status:done JSON and save it
                        _flow = get_current_flow(user_prompt)
                        _rfile = helper_fun.safe_prompt_path(prompt_id, _flow, _ca)
                        if not os.path.exists(_rfile) and group_chat.messages:
                            for _msg in reversed(group_chat.messages):
                                _rj = retrieve_json(_msg.get('content', ''))
                                if (_rj and isinstance(_rj, dict) and _rj.get('status') == 'done'
                                        and isinstance(_rj.get('recipe'), list) and len(_rj['recipe']) > 0):
                                    _rj.setdefault('action_id', _ca)
                                    # Blanks for the person's build answers,
                                    # as state_transition's saves write them.
                                    _rj = _blank_build_answers_in_reply(
                                        _rj, user_prompt, group_chat.messages)
                                    for _step in _rj.get('recipe', []):
                                        if _step.get('tool_name'):
                                            _step['agent_to_perform_this_action'] = 'Helper'
                                        elif _step.get('generalized_functions'):
                                            _step['agent_to_perform_this_action'] = 'Executor'
                                        else:
                                            _step['agent_to_perform_this_action'] = 'Assistant'
                                    atomic_json_write(_rfile, _rj)
                                    current_app.logger.info(f'[FALLBACK-SAVE] Saved recipe from messages at: {_rfile}')
                                    break
                    else:
                        current_app.logger.info(
                            f'[AUTO-ADVANCE] action {_ca} already {_ca_state.value}, advancing')
                        if _ca < len(user_tasks[user_prompt].actions):
                            user_tasks[user_prompt].current_action = _ca + 1
                            user_tasks[user_prompt].recipe = False
                            user_tasks[user_prompt].fallback = False
                            current_app.logger.info(f'[ADVANCE] current_action: {_ca} -> {_ca + 1}')
                            continue
                        else:
                            # Last action in flow — ensure all actions are TERMINATED
                            current_app.logger.info(f'[FLOW-COMPLETE] All {_ca} actions done in flow, ensuring termination')
                            _close_open_actions(user_prompt, _ca)

                            # All actions terminated: the flow ends (_finish_flow)
                            current_app.logger.info(f'[FLOW-COMPLETE] All actions terminated, creating flow recipe')
                            _push_thinking(user_id, f'All actions complete. Building final recipe...')
                            # json_obj is initialized to None at loop top.
                            # If state_transition didn't set it, create a default.
                            if not json_obj or not isinstance(json_obj, dict):
                                json_obj = {'status': 'completed', 'action_id': _ca}
                            user_tasks[user_prompt].new_json.append(json_obj)
                            safe_increment_action(user_prompt)  # all actions completed
                            return _finish_flow(user_id, prompt_id, user_prompt, text,
                                                autonomous)
                current_app.logger.info(f'current action {user_tasks[user_prompt].current_action} and length of actions is {len(user_tasks[user_prompt].actions)} but no matching condition found')

                # If the current action hasn't been executed yet, start it
                _ca_pending = user_tasks[user_prompt].current_action
                _ca_pending_state = get_action_state(user_prompt, _ca_pending)
                # STATUS_VERIFICATION_REQUESTED too: an action whose completion
                # claim the gate refused sits there with no verdict at the
                # tail, and nothing else re-posts it.  Before 2026-09-27 the
                # TERMINATE hook closed such an action (without a receipt);
                # left open, it spun here silently to the stall guard.  Re-
                # posting it is bounded by the three attempts below.
                # ERROR too: an 'error' verdict ends its round (state_transition
                # hands it to the UserProxy) with nothing else to re-post the
                # step.  Live 2026-11-14 21:04 the Research Assistant's step 2
                # spun here 300 times and the person got the verdict JSON as
                # the reply (tests/unit/test_a_failed_step_is_retried_then_asked.py).
                if _ca_pending_state in (ActionState.ASSIGNED, ActionState.PENDING, ActionState.IN_PROGRESS,
                                         ActionState.STATUS_VERIFICATION_REQUESTED, ActionState.ERROR):
                    # Track retries to detect actions stuck needing user input
                    if not hasattr(user_tasks[user_prompt], '_exec_retries'):
                        user_tasks[user_prompt]._exec_retries = {}
                    user_tasks[user_prompt]._exec_retries[_ca_pending] = user_tasks[user_prompt]._exec_retries.get(_ca_pending, 0) + 1
                    _attempt = user_tasks[user_prompt]._exec_retries[_ca_pending]

                    if _attempt > 3:
                        # Action keeps failing — it needs user input.  Reset the
                        # counter so the NEXT turn (whose text is threaded into
                        # _exec_msg as `Latest User message`) actually re-attempts:
                        # live 2026-08-23 21:55 the counter climbed 5->9 across four
                        # turns, each exiting at iteration #1, so the user's answers
                        # were never consumed.  And return a QUESTION — breaking out
                        # here fell through to the tail-message return, which handed
                        # the user the raw 'TERMINATE\n Metadata/skeleton...' text.
                        user_tasks[user_prompt]._exec_retries[_ca_pending] = 0
                        try:
                            _stuck_action_text = user_tasks[user_prompt].get_action(_ca_pending - 1)
                        except Exception:
                            _stuck_action_text = ''
                        current_app.logger.info(
                            f'[NEEDS-INPUT] action {_ca_pending} not completing after {_attempt-1} attempts, '
                            f'returning control to user')
                        return _ask_for_help(
                            user_prompt, prompt_id, _ca_pending, _stuck_action_text,
                            f'it did not complete after {_attempt - 1} attempts')

                    actions_prompt = user_tasks[user_prompt].get_action(_ca_pending - 1)
                    current_app.logger.info(f'[EXECUTE-PENDING] Starting action {_ca_pending} (attempt {_attempt}): {actions_prompt}')
                    safe_set_state(user_prompt, _ca_pending, ActionState.IN_PROGRESS, "executing pending action")
                    _attach_named_for_create_step(agents_object, actions_prompt, user_prompt)
                    _exec_msg = _order_with_results(
                        user_prompt, _ca_pending, step_instruction(_ca_pending, actions_prompt, text))
                    try:
                        result = chat_instructor.initiate_chat(
                            recipient=manager, message=_exec_msg, clear_history=False, silent=False)
                    except Exception as _exec_err:
                        current_app.logger.warning(f'[EXECUTE-PENDING] initiate_chat failed: {_exec_err}')
                        continue  # Retry on next iteration
                    # Recover messages after initiate_chat
                    _chat_history = chat_instructor.chat_messages.get(manager, [])
                    if _chat_history and len(group_chat.messages) == 0:
                        group_chat.messages.extend(_chat_history)
                        current_app.logger.info(f"[MSG-RECOVERY] Recovered {len(_chat_history)} messages")
                    continue

                if len(group_chat.messages) == 0:
                    current_app.logger.warning("No messages in group chat after processing")
                    break
                last_message = group_chat.messages[-1]

                if 'tool_calls' in last_message:
                    current_app.logger.info(
                        f'current action {user_tasks[user_prompt].current_action} continuing since we need to wait for tool cal response')

                    continue

                if _is_terminate(last_message['content']) and len(group_chat.messages) > 1:
                    last_message = group_chat.messages[-2]

                if f'message2user'.lower() in last_message['content'].lower():
                    json_obj = retrieve_json(last_message["content"])
                    if json_obj:
                        try:
                            last_message['content'] = json_obj['message2user']
                        except Exception:
                            pass
                    return last_message['content']
                elif f'message2'.lower() in last_message['content'].lower():
                    try:
                        json_obj = retrieve_json(last_message['content'])
                        if json_obj and 'message2' in json_obj:
                            last_message['content'] = json_obj['message2']
                            return last_message['content']

                    except Exception as e:
                        current_app.logger.error(f"Error extracting JSON: {e}")
                        # Fallback to a basic pattern match if retrieve_json fails
                        pattern = r'@user\s*{[\'"]message2[\'"]\s*:\s*[\'"](.+?)[\'"]}'
                        match = re.search(pattern, last_message['content'], re.DOTALL)
                        if match:
                            last_message['content'] = match.group(1)
                            return last_message['content']
                execute_action_pattern = r'execute\s+action\s*\d*\s*:?'
                if re.search(execute_action_pattern, last_message['content'], re.IGNORECASE):
                    result = agents_object['assistant'].initiate_chat(recipient=manager, message=last_message['content'],
                                                                      clear_history=False, silent=False)
                else:
                    continue


            # Continue with existing termination logic
            if user_tasks[user_prompt].current_action > len(user_tasks[user_prompt].actions):
                current_app.logger.info(f'current action {user_tasks[user_prompt].current_action} is greater than length {len(user_tasks[user_prompt].actions)}')
                # Past the flow's last action with the flow not ended: a flow
                # end that failed left the session here.  The bare break that
                # was here answered every later turn with the chat's tail and
                # never ended the flow (live 2026-11-26, agent 95568353503:
                # flow 5 never started).  The flow ends now, as it ends at
                # [FLOW-COMPLETE]: every action brought to a terminal state
                # (_close_open_actions: a verified one TERMINATED, any other
                # an honest GAVE_UP, so no action is resumed into a state this
                # loop does not drive and no lap can spin), then _finish_flow.
                _close_open_actions(user_prompt, len(user_tasks[user_prompt].actions))
                return _finish_flow(user_id, prompt_id, user_prompt, text,
                                    autonomous)

            if not lifecycle_hook_track_termination(user_prompt, user_tasks, group_chat) and not lifecycle_hook_track_fallback_request(user_prompt, user_tasks, group_chat):
                messages[user_prompt] = group_chat.messages

                if len(group_chat.messages) == 0:
                    current_app.logger.warning("No messages in group chat after processing")
                    return "I encountered an issue processing your request. Please try again."

                last_message = group_chat.messages[-1]
                if _is_terminate(last_message['content']) and len(group_chat.messages) > 1:
                    last_message = group_chat.messages[-2]

                if f'message2user'.lower() in last_message['content'].lower():
                    json_obj = retrieve_json(last_message["content"])
                    if json_obj:
                        try:
                            last_message['content'] = json_obj['message2user']
                            return last_message['content']
                        except Exception:
                            pass
                elif f'message2'.lower() in last_message['content'].lower():
                    try:
                        json_obj = retrieve_json(last_message['content'])
                        if json_obj and 'message2' in json_obj:
                            last_message['content'] = json_obj['message2']
                            return last_message['content']

                    except Exception as e:
                        current_app.logger.error(f"Error extracting JSON: {e}")
                        # Fallback to a basic pattern match if retrieve_json fails
                        pattern = r'@user\s*{[\'"]message2[\'"]\s*:\s*[\'"](.+?)[\'"]}'
                        match = re.search(pattern, last_message['content'], re.DOTALL)
                        if match:
                            last_message['content'] = match.group(1)
                            return last_message['content']
                else:
                    continue

            # Only break on stuck state if NO progress has been made (no recipes saved, no advances)
            if while_loop_iterations > 30 and current_state in [ActionState.FALLBACK_REQUESTED,
                                                               ActionState.RECIPE_REQUESTED]:
                # Check if we've made any progress at all
                _any_recipes = any(
                    os.path.exists(helper_fun.safe_prompt_path(prompt_id, get_current_flow(user_prompt), i))
                    for i in range(1, current_action_id + 1)
                )
                if not _any_recipes:
                    current_app.logger.warning(f"Stuck in {current_state.value} state with no progress, attempting recovery")
                    if current_state == ActionState.FALLBACK_REQUESTED:
                        message = f"Ask @User for fallback actions if Action {current_action_id} fails"
                    else:
                        message = f"Create recipe for Action {current_action_id}"
                    result = chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False,
                                                           silent=False)
                    break

        # Log loop exit
        if while_loop_iterations >= max_iterations:
            current_app.logger.warning(f"Exited while loop after reaching max iterations ({max_iterations})")
        else:
            current_app.logger.info(f"Exited while loop after {while_loop_iterations} iterations")

        # The loop's own exits -- its 30-minute bound, max_iterations, the
        # guards that break -- can follow a round a selector ended for the
        # person.  Answering the group chat's tail then reported a paused
        # turn as its result and left the mark for the next turn (review of
        # 96a9ca9f8, blocker 3: the timeout was checked before the mark).
        if helper_fun.pause_requested():
            return _answer_the_pause(user_prompt, group_chat, 'after the loop')

        # Store messages and prepare final response
        messages[user_prompt] = group_chat.messages

        if len(group_chat.messages) == 0:
            current_app.logger.warning("No messages in group chat after processing")
            return "I encountered an issue processing your request. Please try again."

        last_message = group_chat.messages[-1]
        if _is_terminate(last_message['content']) and len(group_chat.messages) > 1:
            last_message = group_chat.messages[-2]

        if f'message2user'.lower() in last_message['content'].lower():
            json_obj = retrieve_json(last_message["content"])
            if json_obj:
                try:
                    last_message['content'] = json_obj['message2user']
                except Exception:
                    pass
        elif f'message2'.lower() in last_message['content'].lower():
            try:
                json_obj = retrieve_json(last_message['content'])
                if json_obj and 'message2' in json_obj:
                    last_message['content'] = json_obj['message2']
                    return last_message['content']

            except Exception as e:
                current_app.logger.error(f"Error extracting JSON: {e}")
                # Fallback to a basic pattern match if retrieve_json fails
                pattern = r'@user\s*{[\'"]message2[\'"]\s*:\s*[\'"](.+?)[\'"]}'
                match = re.search(pattern, last_message['content'], re.DOTALL)
                if match:
                    last_message['content'] = match.group(1)
                    return last_message['content']
        return _strip_memory_skeleton(last_message['content'])
    except Exception as e:
        current_app.logger.error(f"Unhandled exception in get_response_group: {e}")
        safe_set_state(user_prompt, user_tasks[user_prompt].current_action, ActionState.ERROR, "Unhandled exception in get_response_group")
        current_app.logger.error(traceback.format_exc())
        # #716: reply gets SPOKEN by TTS - never surface raw internals
        from core.agent_tools import user_facing_error
        return user_facing_error(e)


def get_total_flows(user_prompt):
    return total_persona_actions[user_prompt]


def _has_more_flows(user_prompt):
    """True when a flow AFTER the current one still needs authoring.

    `get_current_flow` is 0-BASED; `get_total_flows` is a COUNT.  The two
    inline guards this replaces compared them directly, so on the LAST flow of
    a single-flow agent the test read `0 < 1` -> True: the terminal
    [ALL-FLOWS-DONE] return became unreachable and the branch re-authored the
    SAME flow forever.  MEASURED live 2026-09-10, agent 28160128202:

        Current Flow -> recipe_for_persona:0  total_persona_actions:1
        [NEXT-FLOW] Completed flow 0, starting next   x9 over 27 minutes
        [ALL-FLOWS-DONE]                              x0

    One derivation, both call sites: two copies are what drifted.
    """
    return get_current_flow(user_prompt) + 1 < get_total_flows(user_prompt)


def all_flows_completed(prompt_id, total_personas, user_prompt):
    """Check if ALL flows for ALL personas are complete"""
    config = get_prompt_config_json(prompt_id)

    # Check each flow is complete
    for flow_idx, flow in enumerate(config['flows']):
        flow_recipe_file = helper_fun.safe_prompt_path(prompt_id, flow_idx, 'recipe')
        if not os.path.exists(flow_recipe_file):
            return False

        # Check all actions in flow are terminal (TERMINATED, or a give-up GAVE_UP)
        for action_id in range(1, len(flow['actions']) + 1):
            if get_action_state(user_prompt, action_id) not in (ActionState.TERMINATED, ActionState.GAVE_UP):
                return False

    return True


def _ask_action_dependencies(actions, asked):
    """{action number: the model's list} for each number in ``asked``: the
    actions of ``actions`` (numbered from 1) it depends on, from ONE
    stateless call to the node's own model (core.llm_json.ask_model_json,
    the open-mic judge's call: nothing is posted to any chat and no tool
    runs); None when the model could not be asked or did not answer with
    the asked-for object.

    The question used to be put to the flow's agents, one action at a time,
    in the build's group chat with their tools live, and the reader took the
    first bracketed list in the last three messages.  Live 2026-11-26 (agent
    95568353503, flow 4) the agents asked the child "பந்து என்ன?" while
    answering it, the child's reply was read as the answer, and the run
    ended on a tool call that was never answered.  The schema holds every
    dependency to an integer; the caller still keeps only this flow's other
    actions (helper.action_dependency_ids)."""
    from core.llm_json import ask_model_json
    count = len(actions)
    content = '\n'.join(
        ['These are the numbered actions of one part of an agent plan:']
        + [f'{num}. {action}' for num, action in enumerate(actions, 1)]
        + ['An action depends on another action when it needs that action '
           'done first, whichever comes first in the list.',
           f'For each of the actions {", ".join(str(num) for num in asked)}, '
           f'answer with the numbers of the actions it depends on, from 1 to '
           f'{count} and never its own number, or an empty list when it '
           f'depends on none.'])
    schema = {'type': 'object',
              'properties': {str(num): {'type': 'array',
                                        'items': {'type': 'integer'}}
                             for num in asked},
              'required': [str(num) for num in asked],
              'additionalProperties': False}
    # Room for every asked action to name every action of the flow, sent once
    # (as the open-mic judge asks) on this turn's thread, so the call carries
    # the turn's request id to the model's scheduler.  The wait is sized to
    # that answer: the 4B on this desktop decodes a median 60 and a 10th
    # percentile 21 tokens a second (llama_server_8082.log, 4905 answers of
    # 40 tokens or more, 2026-11-26), so 20 a second plus the judge's 15 s.
    # A call that times out answers nothing: every asked action keeps [].
    max_tokens = 16 + len(asked) * (8 + 4 * count)
    reply = ask_model_json(content, schema, 'action_dependencies',
                           max_tokens=max_tokens,
                           timeout=15.0 + max_tokens / 20.0, once=True)
    if not isinstance(reply, dict):
        return None
    return {num: reply.get(str(num)) for num in asked}


def _ask_flow_schedule(actions, persona, flow_text, person_lines):
    """The flow's scheduled jobs as the model gives them, from ONE stateless
    call to the node's model (core.llm_json.ask_model_json, as
    _ask_action_dependencies asks: nothing is posted to any chat and no tool
    runs), or None when the model could not be asked or did not answer with
    an object.

    The question used to be put to the flow's agents in the build's group
    chat with their tools live ("Reflect on the sequence of tasks and create
    scheduled_tasks ..."), and _save_flow_recipe read the answer from the
    chat's last message.  Live 2026-11-26 (agent 95568353503, flow 7) that
    round ran from 12:23:46 to 12:32:20: the agents wrote to the parent, put
    three cards to her, read the camera and saved a child_day she never
    gave, and the flow recipe still got no schedule.  The round saw the whole
    chat, so the call carries what the chat held that bears on a schedule:
    the flow's own text from the agent's plan and what the person answered
    in the flow (hartos-17's review)."""
    from core.llm_json import ask_model_json
    count = len(actions)
    job = {'type': 'object',
           'properties': {'cron_expression': {'type': 'string'},
                          'action_entry_point': {'type': 'integer'},
                          'action_exit_point': {'type': 'integer'},
                          'job_description': {'type': 'string'}},
           'required': ['cron_expression', 'action_entry_point',
                        'action_exit_point', 'job_description'],
           'additionalProperties': False}
    visual = {'type': 'object',
              'properties': {'cron_expression': {'type': 'string'},
                             'job_description': {'type': 'string'}},
              'required': ['cron_expression', 'job_description'],
              'additionalProperties': False}
    schema = {'type': 'object',
              'properties': {'scheduled_tasks': {'type': 'array', 'items': job},
                             'visual_scheduled_tasks': {'type': 'array',
                                                        'items': visual}},
              'required': ['scheduled_tasks', 'visual_scheduled_tasks'],
              'additionalProperties': False}
    lines = [f'This is one part of an agent plan, done for the {persona}.'
             if persona else 'This is one part of an agent plan.']
    if flow_text:
        lines.append(f'What this part is for: {flow_text}')
    lines.append('Its numbered actions:')
    lines += [f'{num}. {action}' for num, action in enumerate(actions, 1)]
    if person_lines:
        lines.append('What the person said while this part was built:')
        lines += [f'- {said}' for said in person_lines]
    lines += [
        'Reflect on the sequence of these actions and list the jobs that must '
        'run on their own at a set time.',
        'scheduled_tasks: one job for each time-based job present (for example '
        'every evening, or every Monday); if no time-based job exists, the list '
        'is empty.  For each job: cron_expression, when it runs, as a five-field '
        'cron expression (minute hour day month weekday); action_entry_point, '
        f'the number of the action the job starts at, from 1 to {count}; '
        'action_exit_point, the number of the action it runs up to, from its '
        f'entry point to {count}; job_description, what the job does, without '
        'the time or how often.',
        'visual_scheduled_tasks: one job for each visual time-based job present '
        '(looking through the camera at a set time); if none exists, the list '
        'is empty.  For each: cron_expression and job_description, as above.']
    # Sized like the dependency call: a job is about 60 tokens, at the 4B's
    # 10th percentile 20 tokens a second plus the judge's 15 s.  A reply cut
    # at the bound does not parse and is no answer.
    max_tokens = 32 + 64 * count
    reply = ask_model_json('\n'.join(lines), schema, 'flow_schedule',
                           max_tokens=max_tokens,
                           timeout=15.0 + max_tokens / 20.0, once=True)
    return reply if isinstance(reply, dict) else None


def _schedule_job_problem(job, count, visual=False):
    """Why REUSE could not run ``job``, or None.  reuse_recipe.create_schedule
    registers every job of a flow in one try with the one crontab reader
    (integrations.channels.automation.cron.crontab_trigger), so one cron that
    does not read drops every later job of the flow, and a job starts at its
    action_entry_point."""
    if not isinstance(job, dict):
        return 'not a job'
    if not str(job.get('job_description') or '').strip():
        return 'no job_description'
    try:
        from integrations.channels.automation.cron import crontab_trigger
        crontab_trigger(str(job.get('cron_expression') or ''))
    except Exception as e:
        return f"cron_expression {job.get('cron_expression')!r} does not parse ({e})"
    if visual:
        return None
    entry, end = job.get('action_entry_point'), job.get('action_exit_point')
    for value in (entry, end):
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= count:
            return f'action {value!r} is not an action of this flow (1 to {count})'
    if end < entry:
        return f'it ends at action {end}, before its entry point {entry}'
    return None


def _flow_schedule(prompt_id, flow, actions, user_prompt, messages=None,
                   person_lines=()):
    """The schedule a flow recipe saves (_save_flow_recipe): the jobs the
    model gives for the flow (_ask_flow_schedule) that REUSE can run
    (_schedule_job_problem; each one dropped is logged), every job with the
    flow's persona, which create_schedule registers it under.  With the
    person's lines in the question, a job's description may carry one of
    their answers, so it is blanked as the model's recipes are
    (_blank_build_answers_in_reply over ``messages``).

    When the model gives no schedule the lists are empty and the schedule
    says so (schedule_asked false): _ask_again_for_missing_schedules asks
    such a flow once more before the build says the agent is built.  Never
    raises: a flow end is never failed for its schedule."""
    schedule = {'scheduled_tasks': [], 'visual_scheduled_tasks': []}
    try:
        try:
            flow_cfg = get_prompt_config_json(prompt_id)['flows'][flow]
        except Exception:
            flow_cfg = {}
        persona = str(flow_cfg.get('persona') or '')
        flow_text = '. '.join(str(flow_cfg[key]).strip() for key in ('flow_name', 'sub_goal')
                              if str(flow_cfg.get(key) or '').strip())
        reply = _ask_flow_schedule(list(actions), persona, flow_text, list(person_lines))
        if reply is not None and messages:
            reply = _blank_build_answers_in_reply(reply, user_prompt, messages)
    except Exception:
        current_app.logger.warning(
            f'[FLOW-SCHEDULE] flow {flow}: the schedule question failed', exc_info=True)
        reply = None
    if not isinstance(reply, dict) or not all(isinstance(reply.get(key), list)
                                              for key in schedule):
        current_app.logger.warning(
            f'[FLOW-SCHEDULE] flow {flow}: the model gave no schedule; saved '
            f'with no job and marked schedule_asked false')
        schedule['schedule_asked'] = False
        return schedule
    count = len(actions)
    for key in ('scheduled_tasks', 'visual_scheduled_tasks'):
        for job in reply[key]:
            why = _schedule_job_problem(job, count,
                                        visual=key == 'visual_scheduled_tasks')
            if why:
                current_app.logger.warning(
                    f'[FLOW-SCHEDULE] flow {flow}: dropped {key} job '
                    f'{str(job)[:160]!r}: {why}')
                continue
            schedule[key].append(dict(job, persona=persona))
    current_app.logger.info(
        f'[FLOW-SCHEDULE] flow {flow}: {len(schedule["scheduled_tasks"])} '
        f'scheduled job(s), {len(schedule["visual_scheduled_tasks"])} visual job(s)')
    return schedule


def _persons_answers(user_prompt, flow, count):
    """What the person answered in ``flow``, step by step, each answer cut to
    300 characters, the last 8: the answers the create loop recorded
    (lifecycle_hooks.recorded_answer_requests), which only a genuine reply
    becomes, never a daemon tick or the pipeline's own text."""
    from hartos.lifecycle_hooks import recorded_answer_requests
    said = []
    for num in range(1, count + 1):
        try:
            said += [answer[:300] for answer, _request in
                     recorded_answer_requests(user_prompt, num, flow)]
        except Exception:
            continue
    return said[-8:]


def _ask_again_for_missing_schedules(prompt_id, user_prompt):
    """Before the build says the agent is built: each flow recipe saved with
    no schedule (schedule_asked false, _flow_schedule) is asked once more,
    from the flow's plan, and saved with what comes back.  hartos-17's
    review of the stateless call: an empty schedule saved in silence leaves
    the agent without a timed job it was built for."""
    try:
        flows = get_prompt_config_json(prompt_id)['flows']
    except Exception as e:
        current_app.logger.warning(
            f'[FLOW-SCHEDULE] the plan could not be read to ask again: {e}')
        return
    for num, flow_cfg in enumerate(flows):
        path = helper_fun.safe_prompt_path(prompt_id, num, 'recipe')
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict) or data.get('schedule_asked') is not False:
            continue
        try:
            schedule = _flow_schedule(prompt_id, num, flow_cfg.get('actions') or [],
                                      user_prompt)
            data['scheduled_tasks'] = schedule['scheduled_tasks']
            data['visual_scheduled_tasks'] = schedule['visual_scheduled_tasks']
            if schedule.get('schedule_asked') is False:
                current_app.logger.warning(
                    f'[FLOW-SCHEDULE] flow {num}: asked again before the build '
                    f'ends; still no schedule, saved with none')
            else:
                data.pop('schedule_asked', None)
                current_app.logger.info(
                    f'[FLOW-SCHEDULE] flow {num}: asked again before the build '
                    f'ends; {len(data["scheduled_tasks"])} scheduled and '
                    f'{len(data["visual_scheduled_tasks"])} visual job(s) saved')
            create_final_recipe_for_current_flow(num, data, prompt_id)
        except Exception:
            current_app.logger.warning(
                f'[FLOW-SCHEDULE] flow {num}: asking again failed; its recipe '
                f'keeps no schedule', exc_info=True)


def _write_action_dependencies(prompt_id, flow, user_prompt):
    """Save actions_this_action_depends_on into each saved action file of
    ``flow`` that has none yet, from one question to the model
    (_ask_action_dependencies), keeping only what
    helper.action_dependency_ids keeps: this flow's other actions, by
    number.  A file that already holds the key keeps it, so a flow end that
    runs again after a failed one (_finish_flow) does not ask again.  No
    chat message is posted or changed."""
    actions = user_tasks[user_prompt].actions
    count = len(actions)
    unanswered = {}
    for num in range(1, count + 1):
        path = helper_fun.safe_prompt_path(prompt_id, flow, num)
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            # No step file: an action that gave up is never banked (live
            # 2026-11-26, flow 5 action 3; opening its file raised and ended
            # the flow end).  It stays out of the question and the sort, and
            # _save_flow_recipe names it in the flow recipe.
            current_app.logger.warning(
                f'[DEPENDENCIES] flow {flow} action {num} has no saved step '
                f'({get_action_state(user_prompt, num).value}); left out')
            continue
        except Exception as e:
            current_app.logger.error(f'[DEPENDENCIES] {path} could not be read: {e}')
            continue
        if 'actions_this_action_depends_on' not in data:
            unanswered[num] = (path, data)
    if not unanswered:
        current_app.logger.info(
            f'[DEPENDENCIES] flow {flow}: every saved action already holds its dependencies')
        return
    answers = _ask_action_dependencies(actions, list(unanswered))
    if answers is None:
        current_app.logger.warning(
            f'[DEPENDENCIES] flow {flow}: the model gave no answer; actions '
            f'{list(unanswered)} are saved with no dependencies (the plan order)')
        answers = {}
    for num, (path, data) in unanswered.items():
        deps, dropped = helper_fun.action_dependency_ids(
            answers.get(num), range(1, count + 1), num)
        if dropped:
            current_app.logger.warning(
                f'[DEPENDENCIES] flow {flow} action {num}: dropped '
                + ', '.join(f'{value!r} ({why})' for value, why in dropped))
        data['actions_this_action_depends_on'] = deps
        atomic_json_write(path, data, indent=4)


def _close_open_actions(user_prompt, action_count):
    """Bring each of the flow's actions 1..action_count to a terminal state
    before the flow ends.  #139: a VERIFIED action (COMPLETED/RECIPE_RECEIVED)
    becomes TERMINATED (ledger COMPLETED); a stalled/unverified action
    force-abandoned at the flow end is an HONEST give-up -> GAVE_UP (ledger
    FAILED), re-openable so the daemon can retry it via a hive peer.  This
    is the fix for the fake-success bug.  [FLOW-COMPLETE] and a turn that
    finds the session past the flow's last action both close a flow this
    way."""
    for _aid in range(1, action_count + 1):
        _astate = get_action_state(user_prompt, _aid)
        if _astate in (ActionState.TERMINATED, ActionState.GAVE_UP):
            continue  # already terminal
        _verified = _astate in (ActionState.COMPLETED, ActionState.RECIPE_RECEIVED)
        _target = ActionState.TERMINATED if _verified else ActionState.GAVE_UP
        current_app.logger.info(f'[FLOW-COMPLETE] Forcing action {_aid} from {_astate.value} to {_target.value}')
        force_state_through_valid_path(user_prompt, _aid, _target, "flow complete")


def _flow_order(individual_recipe, flow):
    """The flow's actions in the order their dependencies give
    (topological_sort keeps the plan's order wherever they allow), a cycle
    untied by the model first (fix_cyclic_dependency).  A cycle the model
    cannot untie keeps the plan's order, with a warning: the sort's None
    used to reach the scheduler step and _save_flow_recipe, which saved the
    flow recipe with "actions": None, so REUSE had no step to run."""
    status, updated_actions, cyc = topological_sort(individual_recipe)
    if not status:
        fix_cyclic_dependency(cyc, individual_recipe)
        status, updated_actions, cyc = topological_sort(individual_recipe)
    if not status:
        current_app.logger.warning(
            f'[DEPENDENCIES] flow {flow}: actions {cyc} still depend on each '
            f'other in a cycle; the flow keeps the plan order')
        return list(individual_recipe)
    return updated_actions


def _finish_flow(user_id, prompt_id, user_prompt, text, autonomous):
    """End the flow this CREATE session is on, then run the next flow, or end
    the build after the last one.  The one flow-end sequence for every site
    that reaches the end of a flow: the last action has just terminated
    ([FLOW-COMPLETE], and the lifecycle-checked site), or a turn finds the
    session past the flow's last action because a flow end failed.

    Live 2026-11-26, agent 95568353503: flow 4's end raised KeyError at
    01:17 after the action pointer had moved past action 14.  Every later
    turn broke out of the create loop at "current action 15 is greater than
    length 14", the person was told the agent was not finished, and flow 5
    never started.

    The flow's recipe is written unless it is on disk already (an earlier
    run of this sequence, or core.flow_recipe_reconcile): the actions'
    dependencies (asked only for files without them), the order they give
    (topological_sort), the scheduled jobs (asked of the model on their own,
    _flow_schedule: no chat round, no tool) and the save
    (_save_flow_recipe).  The build's asks still open then close
    (_close_finished_action_asks), so none is left to fill the next flow's
    open-ask limit.  Then the flow index moves (safe_increment_flow); a next
    flow gets a fresh ledger and its own agents, and its run's reply is this
    turn's reply (_next_flow_reply).  After the last flow, a flow saved with
    no schedule is asked once more (_ask_again_for_missing_schedules)."""
    (author, assistant_agent, executor, group_chat, manager, chat_instructor,
     agents_object) = user_agents[user_prompt]
    flow = get_current_flow(user_prompt)
    if os.path.exists(helper_fun.safe_prompt_path(prompt_id, flow, 'recipe')):
        current_app.logger.info(
            f'[FLOW-END] flow {flow} recipe is already saved; moving on')
    else:
        _write_action_dependencies(prompt_id, flow, user_prompt)
        individual_recipe = []
        set_individual_recipes(flow, individual_recipe, prompt_id, user_prompt)
        updated_actions = _flow_order(individual_recipe, flow)
        # The ordered actions are the flow's final recipe: _save_flow_recipe
        # saves them, and the timer path reads final_recipe[prompt_id]['actions'].
        final_recipe[prompt_id] = {"status": "completed", "actions": updated_actions}
        # Its scheduled jobs, from one stateless question to the model.  It
        # used to be a round of the build chat, tools live: live 2026-11-26
        # (agent 95568353503, flow 7) it wrote to the parent and put three
        # cards to her for 8.5 minutes before the JSON came.
        actions = user_tasks[user_prompt].actions
        schedule = _flow_schedule(prompt_id, flow, actions, user_prompt,
                                  group_chat.messages,
                                  _persons_answers(user_prompt, flow, len(actions)))
        current_app.logger.info(
            f'Current Flow -> recipe_for_persona[user_prompt]:{get_current_flow(user_prompt)} total_persona_actions[user_prompt]:{get_total_flows(user_prompt)}')
        # Save the flow recipe (topologically sorted + its schedule)
        _save_flow_recipe(flow, prompt_id, user_prompt, user_id, group_chat,
                          schedule=schedule)

    # The flow's questions end with it.  Live 2026-11-26 (agent 95568353503)
    # three asks opened after flow 7's last step was banked were still open
    # when flow 8 began, and flow 8's own asks were refused five times as
    # "3 own asks already open" (12:34:28-12:37:24).
    _close_finished_action_asks(user_prompt, prompt_id, flow=flow)

    if _has_more_flows(user_prompt):
        _push_thinking(user_id, f'Flow {flow + 1} of {get_total_flows(user_prompt)}: Starting next persona...')
        current_app.logger.info(f'[NEXT-FLOW] Completed flow {flow}, starting next')
        # Move the index BEFORE re-reading; otherwise this re-authors the
        # flow that just completed.
        safe_increment_flow(user_prompt, prompt_id)
        config = get_prompt_config_json(prompt_id)
        flow_actions = config['flows'][get_current_flow(user_prompt)]['actions']
        # Fresh ledger for new flow: the old one tracked the previous flow's actions
        if user_prompt in user_ledgers:
            del user_ledgers[user_prompt]
        user_tasks[user_prompt] = create_action_with_ledger(flow_actions, user_id, prompt_id, user_prompt)
        del user_agents[user_prompt]
        # The next flow's agents are built as this run's were: an approved
        # plan stays freed past flow 1.  Its run is this turn's run, so its
        # reply (done, a question for the person, a pause) is this turn's
        # reply (_next_flow_reply).  This turn's words went to the flow that
        # just ended (on a person's turn, the answer its last step took), so
        # the next flow starts on no words of theirs: its first step would
        # read them as the person's latest message, and none of its steps
        # may take them as an answer (turn_text_is_the_persons).
        turn_text_is_the_persons.set(False)
        return _next_flow_reply(user_id, '', prompt_id, autonomous)

    # All flows done
    _ask_again_for_missing_schedules(prompt_id, user_prompt)
    scheduler_check[user_prompt] = True
    safe_increment_flow(user_prompt, prompt_id)
    current_app.logger.info(f'[ALL-FLOWS-DONE] Agent creation complete')
    return 'Agent created successfully'


def after_all_actions_terminated_from_exception(assistant_agent, chat_instructor, flow, group_chat, manager, prompt_id, user_prompt):
    flow = get_current_flow(user_prompt)
    _write_action_dependencies(prompt_id, flow, user_prompt)
    individual_recipe = []
    set_individual_recipes(flow, individual_recipe, prompt_id, user_prompt)
    updated_actions = _flow_order(individual_recipe, flow)
    group_chat.messages[-1]['content'] = f'{updated_actions}'
    begin_agent_convo_to_get_schedulers_not_last(assistant_agent, chat_instructor, manager, prompt_id, updated_actions,
                                                 user_prompt)
    last_message = group_chat.messages[-1]
    json_response = retrieve_json(last_message['content'])
    return flow, json_response


def set_fallback_flags_and_request_recipe(chat_instructor, current_action_id, manager,  prompt_id, role, user_prompt):
    current_app.logger.info('User provided fallback, now requesting recipe')
    # The user's fallback response should be stored, not parsed as JSON
    # Now request recipe for this action
    user_tasks[user_prompt].recipe = True
    user_tasks[user_prompt].fallback = False
    # Request recipe for the completed action
    message = request_recipe_for_action(current_action_id, prompt_id, role, user_prompt)
    result = chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False,
                                           silent=False)
    return message


def publish_to_crossbar_new_action_start(message, user_id):
    # `message` reaches a USER-VISIBLE bubble (ChatMessageList thinkingSteps),
    # so it must read as progress, not as machinery.
    #
    # The old text appended ".\n please evaluate the response i am giving to
    # check if it meets the current action" to EVERY bubble — including the
    # clean ones from _push_thinking.  That sentence is an instruction aimed at
    # the model, and users were reading the system talk to itself (task #649).
    # Nothing consumes it: the React and Android handlers render this field as
    # text, and tests/unit/test_crossbar_publish_thinking.py pins the ENVELOPE
    # (helper vs the historical inline literal), not this wording.
    # Deliberately NOT str(message): concatenation raises on a non-str, and
    # that is the desired failure.  #649 names "raw dict repr" as a symptom —
    # coercing here would RENDER a dict to the user instead of failing loudly.
    text = "Working on " + message
    # Pull real request_id from threadlocal — see publish_agent_thought
    # for the full failure-mode analysis (drain key miss, React daemon
    # filter, Android orphan bucket).  Single source via thread_local_data.
    from hartos.threadlocal import thread_local_data
    from core.peer_link.crossbar_publish import publish_thinking_trace
    publish_thinking_trace(
        text=text, user_id=user_id,
        request_id=thread_local_data.get_request_id() or '',
        bot_type='Agent',
        full_schema=True,
    )


# Use lifecycle-aware increment:
def safe_increment_action(user_prompt):
    current_action_id = user_tasks[user_prompt].current_action
    # Ensure current action is terminal (TERMINATED or a give-up GAVE_UP) before moving to next
    if get_action_state(user_prompt, current_action_id) not in (ActionState.TERMINATED, ActionState.GAVE_UP):
        raise StateTransitionError(f"Action {current_action_id} must be terminal before incrementing")

    user_tasks[user_prompt].current_action += 1
    safe_set_state(user_prompt, user_tasks[user_prompt].current_action, ActionState.ASSIGNED, "action incremented")

def get_execute_next_action_message( prompt_id, user_prompt):
    safe_increment_action(user_prompt)
    message = user_tasks[user_prompt].get_action(user_tasks[user_prompt].current_action - 1)
    task_time[prompt_id]['timer'] = time.time()
    message = f'Execute Action {user_tasks[user_prompt].current_action}: {message} '
    return _order_with_results(user_prompt, user_tasks[user_prompt].current_action, message)


def begin_agent_convo_to_get_schedulers_not_last(assistant_agent, chat_instructor,  manager, prompt_id,  updated_actions, user_prompt):

    final_recipe[prompt_id] = {"status": "completed", "actions": updated_actions}
    # Dead assignment removed: same scheduler schema is sent as `message`.
    message = '''Reflect on the sequence of tasks and create scheduled_tasks with proper persona name and action_entry_point. Provide the output in the following JSON format:
                        { "status": "completed","dependency":[{"action_id":"action id in integer here e.g. 1,2","actions_this_action_depends_on":[e.g. 1,2,3]}], "recipe": "you should keep it blank.", "scheduled_tasks": [ { "cron_expression": "Create this only if a time-based job is present; if no time-based job exists, do not create it.","persona":"", "action_entry_point":"An integer `action_id` from the list of existing `action_ids` is required as the starting point to perform this job.","action_exit_point":"An integer `action_id` up to which the job should be performed to complete the task. It can be greater than or equal to the entry point.","job_description": "Provide a description of the scheduled job without specifying the time or frequency" } ], "visual_scheduled_tasks": [ { "cron_expression": "Create this only if a visual time-based job is present; if no visual time-based job exists, do not create it.","persona":"", "job_description": "Provide a description of the visual scheduled job without specifying the time or frequency" } ] }'''
    chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False, silent=False)


def request_fallback_for_action(current_action_id,  user_prompt):
    user_tasks[user_prompt].recipe = True
    user_tasks[user_prompt].fallback = False
    safe_set_state(user_prompt, current_action_id, ActionState.FALLBACK_REQUESTED, "FALLBACK_REQUESTED START")
    message = f"@Assistant: To Get Action {current_action_id} fallback: Ask USER what actions should be taken if current actions fail in the future after you get the response from user give the conversation to StatusVerifier agent"
    return message


def request_fallback_for_action_last(current_action_id, user_prompt):
    user_tasks[user_prompt].recipe = True
    user_tasks[user_prompt].fallback = False
    force_state_through_valid_path(user_prompt, current_action_id, ActionState.FALLBACK_REQUESTED,
                                   "fallback start")
    safe_set_state(user_prompt, current_action_id, ActionState.FALLBACK_REQUESTED, "Transition FALLBACK_REQUESTED")
    message = f"@Assistant: To Get Action {user_tasks[user_prompt].current_action} fallback: Ask USER what actions should be taken if current actions fail in the future after you get the response from user give the conversation to StatusVerifier agent"
    return message


def request_recipe_for_action_last(current_action_id, prompt_id, role, user_prompt):
    user_tasks[user_prompt].recipe = False
    user_tasks[user_prompt].fallback = False
    from core.agent_tools import memory_view
    metadata = strip_json_values(memory_view(agent_data, prompt_id, user_prompt))
    safe_set_state(user_prompt, current_action_id, ActionState.RECIPE_REQUESTED, "recipe start")
    message = RECIPE_CREATE_PROMPT_PREFIX + ''' that includes only the necessary steps for this action from history, along with a suitable name. Provide the output in the following JSON format:
                        { "status": "done", "action": "''' + str(user_tasks[user_prompt].get_action(user_tasks[
                                                                                                                      user_prompt].current_action - 1)) + '''","fallback_action":"", "persona":"","action_id": ''' + f'{user_tasks[user_prompt].current_action}' + ''', "recipe": [{{"steps":"steps here","tool_name":"If this step uses a tool, put the EXACT name of one of the tools provided to you in this request. Do not invent a name. If no provided tool fits, leave this empty string.","generalized_functions": "Only include this field if any Python code is created, otherwise omit it entirely."}}], "scheduled_tasks": [ { "cron_expression": "Create this only if a time-based job is present; if no time-based job exists, do not create it.","persona":"", "action_entry_point":"An integer action_id is required as an entrypoint from list of existing action_ids to perform this job","job_description": "Provide a description of the scheduled job without specifying the time or frequency" } ] }
                        Recipe Requirements:
                        1. Generalized Python Functions: Give the code which was created and executed successfully without any error handling edge cases. leave it blank when there is no code nedded to perform the action
                        2. Avoid directly storing any specific information provided by the author in the recipe. Use placeholders for variables instead.
                        3. Ensure that coding and non-coding steps are not combined within the same function.
                        4. For all Python functions, include comprehensive docstrings to explain their purpose, parameters, and usage. This should especially clarify non-coding steps that require utilizing the assistant's language capabilities.
                        5. If any internal tool is used to complete a step, provide detailed instructions on how to call or utilize that tool instead of providing the code for that step.
                        ''' + f'6. The persona must be one of the following: {role}. No other personas are allowed.'
    return message


def request_recipe_for_action(current_action_id, prompt_id, role, user_prompt, parse_failures=0):
    user_tasks[user_prompt].recipe = False
    user_tasks[user_prompt].fallback = False
    safe_set_state(user_prompt, current_action_id, ActionState.RECIPE_REQUESTED, "recipe start")
    # The creator's own memory for this agent and what the agent holds for
    # everyone (memory_view): their saves live under user_prompt now.
    from core.agent_tools import memory_view
    metadata = strip_json_values(memory_view(agent_data, prompt_id, user_prompt))
    # Name the action the recipe is FOR, exactly as request_recipe_for_action_last
    # already does.  This builder sent the literal placeholder "Describe the
    # action performed here", so the only strong word in the whole prompt was
    # "recipe" — and the model wrote a FOOD recipe.  Measured 2026-09-05 in
    # agent 88601674818, a GitHub release monitor whose saved flow recipe
    # contains "Generate a detailed recipe for preparing a classic chocolate
    # cake using standard kitchen tools and ingredients" with steps about
    # sifting flour and cocoa powder.  The census in
    # memory/feedback_recipe_jargon_cooking_contamination.md put this at
    # 25/123 saved recipes (20%); this is the producer.
    _action_text = str(user_tasks[user_prompt].get_action(
        user_tasks[user_prompt].current_action - 1))
    message = RECIPE_CREATE_PROMPT_PREFIX + ''' that includes only the necessary steps for this action, along with a suitable name. Provide the output in the following JSON format:
                        { "status": "done", "action": "''' + _action_text + '''","fallback_action":"", "persona":"","action_id": ''' + f'{user_tasks[user_prompt].current_action}' + ''', "recipe": [{{"steps":"steps here","tool_name":"If this step uses a tool, put the EXACT name of one of the tools provided to you in this request. Do not invent a name. If no provided tool fits, leave this empty string.","generalized_functions": "Only include this field if any Python code is created, otherwise omit it entirely."}}], "scheduled_tasks": [ { "cron_expression": "Create this only if a time-based job is present; if no time-based job exists, do not create it.","persona":"", "action_entry_point":"An integer action_id is required as an entrypoint from list of existing action_ids to perform this job","job_description": "Provide a description of the scheduled job without specifying the time or frequency" } ] }
                        Recipe Requirements:
                        1. Generalized Python Functions: Give the code which was created and excuted successfully without any error handling edge cases. leave it blank when there is no code nedded to perform the action
                        2. Avoid directly storing any specific information provided by the author in the recipe. Use placeholders for variables instead.
                        3. Ensure that coding and non-coding steps are not combined within the same function.
                        4. For all Python functions, include comprehensive docstrings to explain their purpose, parameters, and usage. This should especially clarify non-coding steps that require utilizing the assistant's language capabilities.
                        5. If any internal tool is used to complete a step, provide detailed instructions on how to call or utilize that tool instead of providing the code for that step.
                        ''' + f'6. Metadata created till this action: {metadata}\n7. The persona must be one of the following: {role}. No other personas are allowed.'
    # #89: after the model's prior recipe response failed to parse, escalate a
    # "emit ONLY valid JSON" correction instead of re-sending the identical
    # prompt (which just gets the same prose-wrapped garbage).
    message += recipe_correction_directive(parse_failures)
    return message

def fix_cyclic_dependency(cyc, individual_recipe):
    res = fix_actions(individual_recipe, cyc)
    # fix_actions returns None when the local llama-server is down or its
    # response can't be parsed. Leave the recipe's dependencies unmodified
    # rather than crashing the flow with `TypeError: 'NoneType' is not
    # iterable` on the offline path.
    if not res:
        return
    for i in res:
        for j in individual_recipe:
            if i['action_id'] == j['action_id']:
                j['actions_this_action_depends_on'] = i['actions_this_action_depends_on']
                break


# The recipe-request prompt (see ~line 5050) hands the 4B an EXAMPLE JSON whose
# fields are literal placeholders. Small models sometimes echo those strings
# verbatim instead of filling them in, banking a junk "recipe" that then stalls
# every REUSE replay forever (live: goal 908f4987 banked
# action="Describe the action performed here"). Reject ONLY exact template
# echoes — real recipes never contain these strings, so false-positive risk is
# nil. Keep this set in sync with the example JSON in request_recipe_for_action.
_RECIPE_PLACEHOLDER_STRINGS = frozenset({
    'describe the action performed here',
    'steps here',
    'only include tool name here if used for this step.',
    'action here',
    # Current tool_name instruction.  The template changed when the field was
    # constrained to real tool names (the model was inventing "Baking Pan",
    # "github_api_client", "nlp_parser_tool" — 20 invented names in agent
    # 88601674818 alone, none of which resolve at REUSE).  Without this entry
    # the guard would still be looking for the OLD wording and would pass an
    # echo of the new one straight through — a vacuous guard.
    'if this step uses a tool, put the exact name of one of the tools '
    'provided to you in this request. do not invent a name. if no provided '
    'tool fits, leave this empty string.',
})


def _recipe_is_placebo(json_obj) -> bool:
    """True if the model echoed the recipe-template placeholders (junk recipe)."""
    try:
        action = (json_obj.get('action') or '').strip().lower()
        if action in _RECIPE_PLACEHOLDER_STRINGS:
            return True
        steps = json_obj.get('recipe') or []
        for s in steps:
            if not isinstance(s, dict):
                continue
            if (s.get('steps') or '').strip().lower() in _RECIPE_PLACEHOLDER_STRINGS:
                return True
            if (s.get('tool_name') or '').strip().lower() in _RECIPE_PLACEHOLDER_STRINGS:
                return True
        return False
    except Exception:
        return False


def _close_finished_action_asks(user_prompt, prompt_id, action_id=None, flow=None):
    """A banked action's questions leave the screen, and an ended flow's
    (``flow``: _finish_flow, once the flow's recipe is saved, so an ask
    opened after its last step was banked does not fill the next flow's
    open-ask limit).

    LIVE 2026-11-25: the speech agent's CREATE, action 4 (06:51 IST), asked
    "What works best for your child?"; the action was banked and the build
    moved on, and the card stayed open on the owner's desktop, asking nothing
    current.  Asks closed only when the whole build answered that the agent
    was built (person_ask.create_run).

    An action is banked once its work is done and before the next action is
    dispatched, so every ask of this build still open is this action's or an
    earlier finished one's.  They close through person_ask's own path,
    close_create_run_asks: every surface drops the card, the bell row is
    marked read, a waiting tool call wakes, and the agent reads 'expired'.
    Its key is this build only (this agent, the user the build is for):
    another agent's asks, another user's build of this agent, and a REUSE
    run's asks for the same person are untouched.  Never raises.
    """
    ended = (f'flow {flow} of agent {prompt_id} ended' if flow is not None
             else f'action {action_id} of agent {prompt_id} banked')
    try:
        from integrations.agent_engine.person_ask import close_create_run_asks
        # '<user_id>_<prompt_id>': the user id is before the LAST underscore.
        user_id = str(user_prompt).rsplit('_', 1)[0]
        closed = close_create_run_asks(prompt_id, user_id)
        if closed:
            logging.getLogger(__name__).info(
                f"[CREATE-ASKS] {ended}: "
                f"closed {closed} open ask(s) of its build for user {user_id}")
    except Exception:
        logging.getLogger(__name__).warning(
            f"[CREATE-ASKS] closing the asks ({ended}) failed", exc_info=True)


def _bank_action_recipe_from_trace(user_prompt, prompt_id, flow, action_id,
                                   group_chat):
    """Persist {pid}_{flow}_{action}.json derived from the tool calls that
    ACTUALLY executed for this action in the live group chat.

    The 4B frequently completes an action (state_transition / #128 recovery
    edges) without emitting a parseable recipe payload; the old path then
    re-asked the model for the recipe — another fallible LLM round-trip.
    Result: flows walked deep but banked nothing (goal 60834540771: ONE
    action recipe in 3 weeks), so every restart re-walked from Action 1 and
    no flow ever reached the completion charge.

    Trace-derived banking records what really ran — the tool calls that did
    not fail and the code blocks the Executor ran with exitcode 0, never
    fabricated steps. An action with NO such work banks an
    explicit no-op marker (the 2026-06-04 "synthesis poisons validator"
    guard). Must only be called IN-RUN: the trace lives in this dispatch's
    group_chat and is gone after a restart. Returns True if banked.
    """
    try:
        msgs = list(getattr(group_chat, 'messages', []) or [])
        # Every dispatch of THIS action.  The ChatInstructor re-posts the same
        # "Execute Action N:" when it wraps a round, so an action's work can
        # sit in an earlier window while its last window holds only a closing
        # reply.
        #
        # A dispatch is what hartos.lifecycle_hooks.dispatch_action_id says it
        # is -- the one parser, used for every window below.  It reads only a
        # LEADING marker (colon-delimited, so 2 never matches 20), because
        # CREATE's own dispatch appends the user's text after its marker and
        # that text can quote another one: "Execute Action 5: ... ,Latest User
        # message: Properly Execute Action 2: ...".  The containment test that
        # stood here opened action 2's window on that message and banked
        # action 5's post_to_social as action 2's recipe (review, 2026-09-26).
        from hartos.lifecycle_hooks import dispatch_action_id

        def _dispatched(m):
            return dispatch_action_id(m.get('content')) if isinstance(m, dict) else None

        starts = [i for i, m in enumerate(msgs)
                  if _dispatched(m) == int(action_id)]
        if not starts:
            # No dispatch marker: this run never started the action, so the
            # trace holds none of its work.  The IN-RUN rule above, enforced
            # here.  Banking anyway wrote "no-op" recipes for actions that ran
            # tools in an earlier process: measured on central 2026-09-13
            # (task #90), 23 of 23 actions of one agent and 33 of 34 of
            # another, banked within 76 s of a restart, which the flow-recipe
            # reconciler then assembled into agents that replay nothing.
            current_app.logger.info(
                f"[TRACE-BANK] action {action_id} was not dispatched in this "
                f"run; nothing to bank from the trace")
            return False
        # What the person answered during this build is theirs, not the
        # agent's: each is banked as its blank (<child_name>, '<saved_str>';
        # lifecycle_hooks.build_answer_blanks), before the 400 cut so no
        # part of it is left.  Banked as said, a build's test child's name
        # was in every later child's recipe, and the recipe leaves the node
        # (owner 2026-11-23, after d1d88c954: an agent is built once and used
        # by many people).
        from hartos.lifecycle_hooks import build_answer_blanks, blank_build_answers
        _blanks = build_answer_blanks(user_prompt, msgs)

        def _window_steps(start):
            # The window ENDS at the next dispatch marker, so a later action's
            # tool calls don't bleed into this one (the trace can hold later
            # dispatches when banking runs at/after a flow boundary).
            # Any dispatch ends it, by the same parser: text that only QUOTES
            # a marker is not a dispatch and must not cut the action's work.
            end = len(msgs)
            for j in range(start + 1, len(msgs)):
                if _dispatched(msgs[j]) is not None:
                    end = j
                    break
            # Only work that SUCCEEDED is a step (CR3, live 2026-09-25).  Two
            # kinds of work run in the group chat:
            #  * a tool call, answered by a tool message whose tool_responses
            #    carry the call's id.  A reply that core.constants
            #    .tool_reply_failed reads as a failure means the call did not
            #    do its work: the executor's "Error: ...", core.tool_logging's
            #    error envelope, or one of TOOL_FAILURE_RESULTS -- which this
            #    module's own execute_windows_or_android_command returns when
            #    it refuses (operator gate, computer-control consent, a VLM
            #    loop that could not finish).  Banking those made a failed
            #    save_data_in_memory the recipe, and (review of dd46b4da0) a
            #    desktop action refused for want of consent a step REUSE
            #    would replay.  The REUSE fabrication gate reads the same
            #    predicate, so the two ends cannot disagree about a failure.
            #  * a code block the Executor ran: the Assistant posts ```lang
            #    fences and the Executor answers "exitcode: 0 ...".  Reading
            #    only tool_calls dropped this work, so a code-only action
            #    banked "no-op" and REUSE had no code to replay.
            from core.constants import tool_reply_failed
            from autogen.code_utils import extract_code, UNKNOWN
            window = [m for m in msgs[start:end] if isinstance(m, dict)]
            failed_ids = set()
            for m in window:
                for r in (m.get('tool_responses') or []):
                    if (isinstance(r, dict) and r.get('tool_call_id')
                            and tool_reply_failed(r.get('content'))):
                        failed_ids.add(r['tool_call_id'])
            # Window positions of the code messages already banked.  One
            # authored block can earn several "exitcode: 0" replies: measured
            # with the real autogen 0.2.37 executor configured as this module
            # configures its Executor (last_n_messages=2, no docker) and a side-effect counter in the
            # block, the Executor selected twice in a row ran the ONE block
            # twice, and the Assistant (which also executes code here) a third
            # time.  That is the executor re-scanning the same message, not
            # new work, so the block is one step; banking it per reply made
            # REUSE replay it, side effects and all, once per re-scan.
            banked_code = set()
            found = []
            for k, m in enumerate(window):
                for tc in (m.get('tool_calls') or []):
                    fn = (tc.get('function') or {}) if isinstance(tc, dict) else {}
                    nm = fn.get('name', '')
                    if not nm or tc.get('id') in failed_ids:
                        continue
                    _args = blank_build_answers(str(fn.get('arguments') or ''), _blanks)
                    found.append({
                        'steps': f"{nm}({_args[:400]})",
                        'tool_name': nm,
                        'generalized_functions': '',
                        'agent_to_perform_this_action': 'Helper',
                    })
                c = m.get('content')
                if not (isinstance(c, str) and c.startswith('exitcode: 0 ')):
                    continue
                # The code that ran is the newest earlier message holding a
                # fenced block -- the one the Executor scanned.  Newest first
                # (a retry's corrected block, not the failed one), over the
                # whole window: NOT bounded by the executor's last_n_messages,
                # because autogen scans the agent's TRANSFORMED view, where
                # ToolMessageHandler merges consecutive user turns, so "last 2"
                # can span more group messages than 2 (review of ff929cd08,
                # probed with the real Executor: a block three group messages
                # back ran).
                for j in range(k - 1, -1, -1):
                    blocks = [(lang, code) for lang, code
                              in extract_code(window[j].get('content') or '')
                              if lang != UNKNOWN]
                    if blocks:
                        if j in banked_code:
                            break
                        banked_code.add(j)
                        found.append({
                            'steps': 'run the code in generalized_functions',
                            'tool_name': '',
                            'generalized_functions': blank_build_answers('\n\n'.join(
                                f"```{lang}\n{code}\n```"
                                for lang, code in blocks), _blanks),
                            'agent_to_perform_this_action': 'Executor',
                        })
                        break
            return found

        # Newest window first: a re-dispatch that did the work supersedes the
        # earlier attempt.  An earlier window counts only when the newest holds
        # no tool call.  Measured on central 2026-09-13 (Compute Recruiter,
        # action 2): the searches ran from 20:15:13, the ChatInstructor
        # re-posted the action at 20:17:13, and banking the empty last window
        # wrote "no-op" for work that really ran.
        steps = []
        for start in reversed(starts):
            steps = _window_steps(start)
            if steps:
                break
        action_obj = {}
        try:
            action_obj = user_tasks[user_prompt].get_action(action_id - 1) or {}
        except Exception:
            pass
        # The create flow stores each action as its plain text (every action
        # in all three hive agents' configs on central, 2026-09-13), which
        # request_recipe_for_action already reads with str().  Calling .get on
        # that text raised "'str' object has no attribute 'get'" below, so no
        # action was ever banked from its trace and every restart re-walked
        # the flow from action 1.
        if not isinstance(action_obj, dict):
            action_obj = {'action': str(action_obj)}
        # Bookkeeping is not the work (core.constants.BOOKKEEPING_TOOLS).  A
        # window whose every step is a note-to-self the action does not name
        # did nothing a replay should repeat: live 2026-09-27 (CREATE
        # daemon_255bd83f) two execute_coding_task actions banked as recipes
        # 28345960934_0_1/_0_2 made of request_tools, get_saved_metadata,
        # search_long_term_memory and save_data_in_memory writes of
        # {"status": "completed"}, with no coding run.  Nothing is banked, so
        # the caller asks for the recipe or gives up instead of REUSE replaying
        # the notes.  A step with generalized_functions (code that ran) is work.
        from core.constants import BOOKKEEPING_TOOLS
        _action_text = str(action_obj.get('action', '')).lower()
        if steps and all(
                s['tool_name'] in BOOKKEEPING_TOOLS
                and s['tool_name'].lower() not in _action_text
                for s in steps):
            current_app.logger.warning(
                f"[TRACE-BANK] action {action_id} ran only bookkeeping tools "
                f"({', '.join(sorted({s['tool_name'] for s in steps}))}); "
                f"not banking that as its recipe")
            return False
        # An action that names a tool is done by that tool's work, the rule
        # the completion gate and the REUSE fabrication gate read
        # (lifecycle_hooks.action_named_tools).  A window where none of the
        # named tools ran successfully is not that action's recipe, and the
        # no-op marker below is not one either.  Live: 26251890627_0_recipe
        # .json (2026-09-15) banked three send_message_to_user "Please wait
        # while I read the file" steps as the recipe of
        # "execute_coding_task: read error log file ...", and the coding
        # daemon replays it.
        from hartos.lifecycle_hooks import action_named_tools
        from core.constants import NO_TOOL_STEP_RECORD, tool_name_in
        _named = action_named_tools(getattr(group_chat, 'agents', None),
                                    _action_text)[1]
        # By either of a tool's names, as the completion gate reads it.
        if _named and not any(tool_name_in(s['tool_name'], _named)
                              for s in steps):
            current_app.logger.warning(
                f"[TRACE-BANK] action {action_id} names "
                f"{', '.join(sorted(_named))} and none of them ran "
                f"successfully; not banking that as its recipe")
            return False
        if not steps:
            steps = [{
                'steps': NO_TOOL_STEP_RECORD,
                'tool_name': '',
                'generalized_functions': '',
                'agent_to_perform_this_action': 'Assistant',
            }]
        # No 'can run without the user' stamp: the next run waits exactly
        # when it asks the person (owner 2026-12-02, D3: running alone and
        # asking are two sides of one coin).  The stamp (#160) existed so a
        # step the person answered at creation was not driven with the
        # autonomy nudge; that nudge now sends the model to the person for
        # what only they can tell (reuse_recipe._REUSE_AUTONOMY_NUDGE), and
        # the 12 Nov invention (agent 1793366231447: one child message, 23
        # model calls, the parents' names invented) came from its old
        # wording, 'make reasonable assumptions'.
        json_obj = {
            'status': 'done',
            'action': action_obj.get('action', ''),
            'fallback_action': action_obj.get('fallback_action', ''),
            # Empty = owned by the flow (reuse_recipe._action_persona resolves
            # it to the flow's role).  This stamped 'Executor', the create
            # group's AGENT name, and reuse filters actions by persona == the
            # flow persona: 8 of 9 Syllable Coach actions dropped out of the
            # ledger live 2026-10-30 17:09:43 ("[REUSE-LEDGER] actions=1").
            'persona': '',
            'action_id': int(action_id),
            'recipe': steps,
            'scheduled_tasks': [],
            'metadata': {},
            'recipe_source': 'execution_trace',
        }
        # Same secret-redaction guard as the model-recipe save path.
        try:
            from security.secret_redactor import redact_secrets
            for _ri in json_obj['recipe']:
                for _rk in ('steps', 'generalized_functions'):
                    if isinstance(_ri.get(_rk), str):
                        _ri[_rk], _ = redact_secrets(_ri[_rk])
        except ImportError:
            pass
        name = helper_fun.safe_prompt_path(prompt_id, flow, action_id)
        atomic_json_write(name, json_obj)
        current_app.logger.info(
            f"[TRACE-BANKED] action {action_id} recipe derived from "
            f"{len(steps)} executed step(s) -> {name}")
        return True
    except Exception as e:
        try:
            current_app.logger.warning(
                f"[TRACE-BANK] failed for action {action_id}: {e}")
        except Exception:
            pass
        return False


def _announce_flow_recipe(prompt_id, flow):
    """Announce a freshly banked flow recipe to the hive capability mesh.

    PROACTIVE half of the recipe capability mesh: gossip-broadcast a
    'recipe_available' advert so admitted peers can pull the bytes
    directly (skipping the O(peers) discovery sweep) instead of only
    finding it reactively per-goal. GATED by peer_reuse.export_allowed so
    a PRIVATE recipe is NEVER advertised. Fully best-effort: a broadcast
    failure must NEVER fail the bank (wrap, log, continue). Returns True
    only when an advert was actually broadcast.
    """
    try:
        from integrations.google_a2a.peer_reuse import (
            export_allowed, announce_recipe_available)
        if not export_allowed(prompt_id):
            return False
        return bool(announce_recipe_available(prompt_id, flow))
    except Exception as e:
        try:
            current_app.logger.info(
                f'recipe advert skipped for {prompt_id}_{flow}: {e}')
        except Exception:
            pass
        return False


def _save_flow_recipe(flow, prompt_id, user_prompt, user_id, group_chat,
                      schedule=None):
    """Save the aggregated flow recipe to disk.

    Called once a flow's actions are ordered and scheduled (_finish_flow, and
    the exception path). Collects individual action recipes (topologically
    sorted with dependencies), adds the flow's scheduled jobs, and writes
    {prompt_id}_{flow}_recipe.json.  ``schedule``: the jobs _finish_flow
    asked the model for (_flow_schedule), saved as they are, with its
    schedule_asked mark; None (the exception path) reads the scheduler reply
    at the chat's tail as before.

    Single function used by BOTH flow-completion code paths to prevent divergence.
    """
    _flow_recipe_data = final_recipe.get(prompt_id, {})
    if not _flow_recipe_data:
        _flow_recipes = []
        set_individual_recipes(flow, _flow_recipes, prompt_id, user_prompt)
        _flow_recipe_data = {'status': 'completed', 'actions': _flow_recipes}
    elif not isinstance(_flow_recipe_data.get('actions'), list):
        # A flow recipe always lists its actions: with no ordered list (an
        # order that never came) it was saved as "actions": None, and REUSE
        # had no step to run.  The saved action files, in plan order.
        current_app.logger.warning(
            f'[FLOW-RECIPE] {prompt_id}_{flow}: no ordered actions to save; '
            f'saving the action files in plan order')
        _flow_recipes = []
        set_individual_recipes(flow, _flow_recipes, prompt_id, user_prompt)
        _flow_recipe_data = dict(_flow_recipe_data, actions=_flow_recipes)
    # An action of the flow with no saved step (one that gave up is never
    # banked) is named here, with its state, so the recipe shows the gap
    # instead of dropping the step without a trace.
    _saved_ids = {a.get('action_id') for a in (_flow_recipe_data.get('actions') or [])
                  if isinstance(a, dict)}
    _plan = getattr(user_tasks.get(user_prompt), 'actions', None) or []
    _not_saved = [{'action_id': num, 'action': str(action),
                   'state': get_action_state(user_prompt, num).value}
                  for num, action in enumerate(_plan, 1)
                  if num not in _saved_ids]
    if _not_saved:
        current_app.logger.warning(
            f'[FLOW-RECIPE] {prompt_id}_{flow}: saved without action(s) '
            f'{[a["action_id"] for a in _not_saved]}, which have no saved step')
        _flow_recipe_data['actions_not_saved'] = _not_saved
    if schedule is not None:
        # The jobs the flow end asked for, already kept to what REUSE runs.
        for _key in ('scheduled_tasks', 'visual_scheduled_tasks'):
            _flow_recipe_data[_key] = list(schedule.get(_key) or [])
        if schedule.get('schedule_asked') is False:
            _flow_recipe_data['schedule_asked'] = False
        else:
            _flow_recipe_data.pop('schedule_asked', None)
    # Merge scheduler response from group_chat if available (the exception
    # path, which still asks for its schedule in the chat)
    try:
        if schedule is None and group_chat and group_chat.messages:
            _sched_json = retrieve_json(group_chat.messages[-1]['content'])
            if _sched_json and isinstance(_sched_json, dict):
                # The model wrote the jobs: a job's description can carry
                # the person's build answers, blanked as an action's steps.
                _sched_json = _blank_build_answers_in_reply(
                    _sched_json, user_prompt, group_chat.messages)
                if 'scheduled_tasks' in _sched_json:
                    _flow_recipe_data['scheduled_tasks'] = _sched_json['scheduled_tasks']
                if 'visual_scheduled_tasks' in _sched_json:
                    _flow_recipe_data['visual_scheduled_tasks'] = _sched_json['visual_scheduled_tasks']
    except Exception:
        pass
    create_final_recipe_for_current_flow(flow, _flow_recipe_data, prompt_id)
    current_app.logger.info(f'[FLOW-RECIPE-SAVED] {prompt_id}_{flow}_recipe.json')
    _push_thinking(user_id, f'Flow {flow} recipe saved.')
    # Meter the COMPLETED work into the owning goal's spark ledger — this is
    # the signal the daemon's completion gate closes goals on. Charged here
    # (flow genuinely finished) and never at dispatch; see
    # budget_gate.charge_goal_work_completed.
    try:
        from integrations.agent_engine.budget_gate import charge_goal_work_completed
        charge_goal_work_completed(
            prompt_id, len(_flow_recipe_data.get('actions') or []) or 1)
    except Exception as _spark_err:
        current_app.logger.debug(f'completed-work spark charge skipped: {_spark_err}')
    # PROACTIVE capability mesh: recipe is durably banked above, so
    # gossip-announce it to admitted peers (gated by export_allowed,
    # best-effort, never fails the bank). Reactive per-goal pull stays
    # the floor.
    _announce_flow_recipe(prompt_id, flow)


def set_individual_recipes(flow, individual_recipe, prompt_id, user_prompt):
    # Use len(actions) not current_action — after safe_increment_action(),
    # current_action points past the last action (e.g. 5 for 4 actions),
    # causing FileNotFoundError on the non-existent _0_5.json.
    action_count = len(user_tasks[user_prompt].actions)
    for i in range(1, action_count + 1):
        _recipe_path = helper_fun.safe_prompt_path(prompt_id, flow, i)
        current_app.logger.info(f'checking for {_recipe_path}')
        try:
            with open(_recipe_path, 'r', encoding='utf-8') as f:
                config = json.load(f)
                individual_recipe.append(config)
        except FileNotFoundError:
            current_app.logger.error(f'Action recipe MISSING: {_recipe_path} — flow recipe will be incomplete')
        except Exception as e:
            current_app.logger.error(f'Error loading {_recipe_path}: {e}')


def load_persona_role(prompt_id, user_prompt):
    try:
        data = get_prompt_config_json(prompt_id)
        role = data['flows'][get_current_flow(user_prompt)]['persona']
        current_app.logger.info(f"Loaded role={role} from config")
    except Exception as e:
        current_app.logger.error(f"Error loading role info: {e}")
        role = "unknown"
    return role


def track_lifecycle_hooks(current_action_id, group_chat, user_prompt):
    debug_lifecycle_status(user_prompt)
    # Lifecycle TRACKING HOOKS:
    lifecycle_hook_track_action_assignment(user_prompt, user_tasks, group_chat)  # 1. Track action assignment
    lifecycle_hook_track_status_verification_request(user_prompt, user_tasks,
                                                     group_chat)  # 3. Track status verification request
    lifecycle_hook_track_fallback_request(user_prompt, user_tasks, group_chat)  # 7. Track fallback request
    lifecycle_hook_track_user_fallback(user_prompt, user_tasks, group_chat)  # 8. Track user fallback
    lifecycle_hook_track_recipe_request(user_prompt, user_tasks, group_chat)  # 9. Track recipe request
    lifecycle_hook_track_termination(user_prompt, user_tasks, group_chat)  # 11. Track termination
    return current_action_id

messages = TTLCache(ttl_seconds=7200, max_size=500, name='create_messages')
recent_file_id = TTLCache(ttl_seconds=7200, max_size=500, name='create_recent_file_id')
request_id_list = TTLCache(ttl_seconds=7200, max_size=500, name='create_request_id_list')
# Whether the text recipe() was given this turn is what the person sent.
# False only for an unfinished agent's build resuming on its own saved input
# on a person's turn (hart_intelligence_entry resume_build_input): the gate
# (_resume_prior_user_input_block) takes that text as nobody's answer.  It
# belongs to the turn, not the session: recipe() sets it at every call, in
# the turn's own thread, so a second turn of the same agent running at the
# same time (nothing serializes them) cannot flip it, and a resumed build's
# False never outlives its own call (hartos-d9, 11-11).
import contextvars  # noqa: E402
turn_text_is_the_persons = contextvars.ContextVar(
    'create_turn_text_is_the_persons', default=True)
# The words the build's last step wrote as its answer on this turn
# (build_turn_answer), or None.  recipe() clears it at every call and fills
# it as soon as the build's rounds return, before its finish: the timer
# agents that finish builds register their own group chat under the
# session's key (create_time_agents), and the receipt cannot be read back
# after that (review rv_4b88 of 4b889d5b5, F1).  /chat's build turn answers
# with it once recipe() returns, in the same thread (#355).
build_turn_words = contextvars.ContextVar('create_build_turn_words', default=None)
recipe_for_persona = TTLCache(
    ttl_seconds=7200, max_size=500,
    name='create_recipe_for_persona',
    # Restore the active flow from the latest non-terminal ledger
    # session on cache miss — without this, Nunba restart drops a
    # mid-execution agent back to flow 0 and re-runs completed flows.
    # See TASK_LEDGER_PERSISTENCE_PLAN.md §3 Phase 3.
    loader=load_current_flow,
)
def load_total_flows(user_prompt):
    """The loader of total_persona_actions: a CREATE's flow count for
    ``user_prompt`` (``"{user_id}_{prompt_id}"``), counted exactly as its
    writer initialize_with_resume counts it, len(get_prompt_config_json(
    prompt_id)['flows']).  That reader drops the entries of flows[] that are
    not flows (_drop_non_flow_entries), so a saved config with a stray entry
    restores the count the writer wrote, not one more (review of 263597bda,
    whose loader read the raw config).

    The prompt id is after the LAST underscore: a user id may hold one.
    None (a cache miss, KeyError as before) for a key with no underscore or
    an agent with no usable saved config.
    """
    parts = str(user_prompt).rsplit('_', 1)
    if len(parts) != 2:
        return None
    try:
        config = get_prompt_config_json(parts[1])
    except (OSError, ValueError):
        return None
    flows = config.get('flows') if isinstance(config, dict) else None
    if not isinstance(flows, list):
        return None
    return len(flows)


total_persona_actions = TTLCache(
    ttl_seconds=7200, max_size=500,
    name='create_total_persona_actions',
    # Read only at a flow boundary, so a flow longer than the TTL lost it
    # and the next boundary raised KeyError (live 2026-11-25, 95568353503).
    # Restore the count from the saved config, as recipe_for_persona
    # restores the flow from the ledger.
    loader=load_total_flows,
)


# FIX: Resume Logic Issues - Replace detect_and_resume_progress function

def detect_and_resume_progress(prompt_id, user_prompt):
    """
    Fixed version: Detect existing progress and resume from the correct point
    Returns: (current_flow, current_action, completed_flows)
    """
    import os
    import json

    config = get_prompt_config_json(prompt_id)
    # A freshly-created or error-state config may have no 'flows' yet — treat
    # that as zero flows (start fresh) instead of KeyError-crashing the whole
    # /chat request into "Sorry, I encountered an error".
    total_flows = len((config or {}).get('flows', []))

    # Track progress across all flows
    flow_progress = {}
    completed_flows = []
    latest_flow = 0
    latest_action = 1

    current_app.logger.info(f"[SCAN] Scanning for existing progress for prompt_id={prompt_id}")

    # Scan each flow for existing files
    for flow_idx in range(total_flows):
        flow_actions = config['flows'][flow_idx]['actions']
        total_actions_in_flow = len(flow_actions)

        # Check for flow recipe (indicates flow completion)
        flow_recipe_file = helper_fun.safe_prompt_path(prompt_id, flow_idx, 'recipe')
        flow_recipe_exists = os.path.exists(flow_recipe_file)

        # Count completed actions in this flow (actions with JSON files)
        completed_actions = []
        for action_id in range(1, total_actions_in_flow + 1):
            action_file = helper_fun.safe_prompt_path(prompt_id, flow_idx, action_id)
            if os.path.exists(action_file):
                completed_actions.append(action_id)
                current_app.logger.info(f"[OK] Found: {action_file}")

        # [OK] FIX: Flow is complete ONLY if ALL actions have JSON files AND recipe exists
        flow_complete = (len(completed_actions) == total_actions_in_flow) and flow_recipe_exists

        flow_progress[flow_idx] = {
            'total_actions': total_actions_in_flow,
            'completed_actions': completed_actions,
            'flow_complete': flow_complete,
            'last_completed_action': max(completed_actions) if completed_actions else 0
        }

        # [OK] FIX: Update latest flow and action based on actual completion
        if completed_actions:
            latest_flow = flow_idx
            if flow_complete:
                completed_flows.append(flow_idx)
                # If this flow is complete, check if there's a next flow
                if flow_idx + 1 < total_flows:
                    latest_flow = flow_idx + 1
                    latest_action = 1  # Start next flow
                else:
                    latest_action = total_actions_in_flow + 1  # Beyond last action
            else:
                # [OK] FIX: Next action should be last_completed + 1, not some random number
                latest_action = max(completed_actions) + 1
                # Ensure we don't exceed flow actions
                if latest_action > total_actions_in_flow:
                    latest_action = total_actions_in_flow + 1

    current_app.logger.info(f"[PROGRESS] Progress Analysis:")
    current_app.logger.info(f"   - Latest Flow: {latest_flow}")
    current_app.logger.info(f"   - Latest Action: {latest_action}")
    current_app.logger.info(f"   - Completed Flows: {completed_flows}")
    current_app.logger.info(f"   - Flow Progress: {flow_progress}")

    return latest_flow, latest_action, flow_progress, completed_flows


# FIX: State setting for resume - Replace set_states_from_progress function

def set_states_from_progress(user_prompt, prompt_id, current_flow, flow_progress):
    """Set the CURRENT flow's action states from the progress found on disk.

    ActionState is keyed (user_prompt, action_id) -- one flow's worth of keys,
    and every gate reads get_action_state(user_prompt, N) as "the current
    flow's action N".  This used to write every flow into those keys: earlier
    flows forced through in_progress -> completed -> terminated, later flows
    set ASSIGNED.  Each transition auto-syncs into the ledger registered for
    the session, which is the current flow's (initialize_with_resume builds it
    first), so live 2026-09-13 10:15:31 (agent 87400889007) a fresh flow-1
    ledger held all 7 tasks COMPLETED before any action ran, and AUTO-ADVANCE
    requested recipes for actions that never executed.  Earlier flows are
    recorded by their files and ledgers; a later flow's states are set when it
    starts (safe_increment_flow).
    """
    progress = flow_progress.get(current_flow)
    if not progress:
        return
    for action_id in range(1, progress['total_actions'] + 1):
        if action_id in progress['completed_actions']:
            # Action has JSON file - use proper state path to TERMINATED
            force_state_through_valid_path(user_prompt, action_id, ActionState.TERMINATED,
                                           "resumed - action complete")
        else:
            # Action not yet complete - mark as ASSIGNED
            safe_set_state(user_prompt, action_id, ActionState.ASSIGNED, "resumed - pending action")


# FIX: Enhanced boundary check before while loop - Add this in get_response_group()

# A failure notice, not an answer: defined in core.constants beside the other
# canonical failure replies so the hive worker can recognise it by reference.
from core.constants import BUILD_INCOMPLETE_REPLY as _BUILD_INCOMPLETE_REPLY  # noqa: E402


def _agent_build_is_complete(prompt_id) -> bool:
    """True iff the agent is actually reusable.

    The reuse gate (hart_intelligence_entry.py:9250) asks exactly one question:
    does ``{prompt_id}_0_recipe.json`` exist?  Completion must answer the SAME
    question or the two disagree forever — which is precisely what happened:
    measured 2026-08-29, 531 of 612 status='completed' agents (86.8%) have no
    flow-0 recipe, so every turn against them re-enters creation.

    Deliberately mirrors the gate's own predicate rather than inventing a
    second notion of "done".
    """
    if not prompt_id:
        return False
    try:
        return os.path.exists(
            os.path.join(PROMPTS_DIR, f'{prompt_id}_0_recipe.json'))
    except (TypeError, ValueError, OSError):
        return False


def safe_action_boundary_check(user_prompt, prompt_id, text, user_id, autonomous=False):
    """
    Enhanced boundary check with proper flow transition logic
    Returns: (should_continue, response_or_none)
    ``autonomous``: the run's own flag (recipe()), handed to the next flow's
    agent build.
    """
    current_action_id = user_tasks[user_prompt].current_action
    config = get_prompt_config_json(prompt_id)
    current_flow = get_current_flow(user_prompt)
    total_flows = len(config['flows'])

    # Check if current flow exists
    if current_flow >= total_flows:
        current_app.logger.info(f"All flows ({total_flows}) completed")
        # This is a BOUNDARY CHECK, not the completion path — it reached this
        # branch on a bare index comparison, having verified nothing.  Only the
        # flow-recipe writer makes an agent reusable, so ask for its artifact
        # before telling the user the agent exists.
        if not _agent_build_is_complete(prompt_id):
            current_app.logger.error(
                "[BUILD-INCOMPLETE] flow index %s >= total %s but no "
                "%s_0_recipe.json — the agent is NOT reusable; refusing to "
                "report it as created (see #718)",
                current_flow, total_flows, prompt_id)
            return False, _BUILD_INCOMPLETE_REPLY
        return False, 'Agent Created Successfully'

    current_flow_actions = get_total_actions_length_for_flow(config, current_flow)

    # [OK] FIX: Handle action exceeding current flow
    if current_action_id > current_flow_actions:
        current_app.logger.info(
            f"Action {current_action_id} exceeds flow {current_flow} actions ({current_flow_actions})")

        # Check if current flow is actually complete (all actions have JSON files)
        all_actions_complete = True
        for action_id in range(1, current_flow_actions + 1):
            action_file = helper_fun.safe_prompt_path(prompt_id, current_flow, action_id)
            if not os.path.exists(action_file):
                all_actions_complete = False
                current_app.logger.warning(f"Action {action_id} not complete - missing {action_file}")
                break

        if not all_actions_complete:
            # [OK] FIX: Find the first incomplete action and resume from there
            for action_id in range(1, current_flow_actions + 1):
                action_file = helper_fun.safe_prompt_path(prompt_id, current_flow, action_id)
                if not os.path.exists(action_file):
                    current_app.logger.info(f"Resuming from incomplete action {action_id}")
                    user_tasks[user_prompt].current_action = action_id
                    return True, None  # Continue with normal execution

        # Flow is complete, try to move to next flow
        if current_flow + 1 < total_flows:
            current_app.logger.info(f"Moving to next flow: {current_flow} -> {current_flow + 1}")

            # Simple flow increment
            recipe_for_persona[user_prompt] += 1
            next_flow_actions = config['flows'][get_current_flow(user_prompt)]['actions']
            user_id = user_prompt.split('_')[0]
            user_tasks[user_prompt] = create_action_with_ledger(next_flow_actions, user_id, prompt_id, user_prompt)
            user_tasks[user_prompt].current_action = 1

            # Initialize states for new flow actions
            for action_id in range(1, len(next_flow_actions) + 1):
                safe_set_state(user_prompt, action_id, ActionState.ASSIGNED, "new flow started")

            # Delete old agents and create new ones
            if user_prompt in user_agents:
                del user_agents[user_prompt]
            return False, _next_flow_reply(user_id, text, prompt_id, autonomous)

        else:
            # All flows completed
            current_app.logger.info("All flows completed - agent creation ready")
            # Same rule as the branch above: "ready" is not "built".  Verified
            # live 2026-08-29 — this exact marker fired twice, in the same two
            # rotated logs that carry the success string, while every
            # recipe-writing marker fired zero times.
            if not _agent_build_is_complete(prompt_id):
                current_app.logger.error(
                    "[BUILD-INCOMPLETE] all flows reported complete but no "
                    "%s_0_recipe.json was written — the agent is NOT reusable; "
                    "refusing to report it as created (see #718)", prompt_id)
                return False, _BUILD_INCOMPLETE_REPLY
            return False, 'Agent Created Successfully'

    # Action is within bounds, continue normal execution
    return True, None


def get_total_actions_length_for_flow(config, current_flow):
    return len(config['flows'][current_flow]['actions'])


# ... rest of existing code


# Also replace the resume functions in initialize_with_resume():

def initialize_with_resume(prompt_id, user_prompt, user_id):
    """
    Fixed initialization that resumes from existing progress
    """
    config = get_prompt_config_json(prompt_id)

    # Use fixed detection
    current_flow, current_action, flow_progress, completed_flows = detect_and_resume_progress(prompt_id,
                                                                                                    user_prompt)

    # Set flow tracking
    recipe_for_persona[user_prompt] = current_flow
    total_persona_actions[user_prompt] = len(config['flows'])

    # [OK] FIX: Handle case where we're beyond current flow actions
    if current_flow < len(config['flows']):
        current_flow_actions = config['flows'][current_flow]['actions']
        # Use ledger-enabled Action creation for persistent task tracking
        user_tasks[user_prompt] = create_action_with_ledger(current_flow_actions, user_id, prompt_id, user_prompt)
        user_tasks[user_prompt].current_action = current_action
        current_app.logger.info(f'Initialized with Smart Ledger: {len(user_tasks[user_prompt].ledger.tasks)} tasks loaded')
    else:
        # All flows complete
        user_tasks[user_prompt] = Action([])  # Empty actions
        user_tasks[user_prompt].current_action = 1

    # Use fixed state setting
    set_states_from_progress(user_prompt, prompt_id, current_flow, flow_progress)

    # Initialize other tracking
    scheduler_check[user_prompt] = len(completed_flows) == len(config['flows'])
    agent_data[prompt_id] = {'user_id': user_id}

    # Load existing metadata
    load_existing_metadata(prompt_id, user_prompt, flow_progress, user_id)

    current_app.logger.info(f"[RESUME] RESUME SUMMARY:")
    current_app.logger.info(f"   - Resumed at Flow {current_flow}, Action {current_action}")
    current_app.logger.info(f"   - Scheduler Check: {scheduler_check.get(user_prompt)}")
    current_app.logger.info(f"   - Completed Flows: {len(completed_flows)}/{len(config['flows'])}")

    return current_flow, current_action, completed_flows


def load_existing_metadata(prompt_id, user_prompt, flow_progress, user_id):
    """Load this agent's saved memory from persistent storage.

    Nothing is restored from action JSONs.  An action JSON's 'metadata' is an
    OUTLINE of memory: it is always written as strip_json_values(memory_view
    (...)), every value replaced by a marker.  This function used to merge
    that outline into the creator's own memory when their store was empty,
    and save it, so the person's memory held a placeholder in every field
    (None, before strip_json_values marked text).  Live 2026-11-18 22:21 IST
    the email agent read back {'email_brief': {'recipient': None, 'subject':
    None, 'body': None}}, took its draft for lost and re-asked the person.
    hartos-43 checked: in git the outline restore goes back to the root commit
    (8b1706db5), and the 133 action files with metadata on this desktop hold
    only None and "redacted <type>" leaves, so no values format exists to keep.
    flow_progress, user_prompt and user_id stay for the one caller
    (initialize_with_resume).
    """
    try:
        if helper_fun.load_agent_data_from_file(prompt_id, agent_data):
            current_app.logger.info(f" Successfully loaded persistent agent data for prompt_id {prompt_id}")
    except Exception as e:
        current_app.logger.error(f"❌ Error loading existing metadata: {e}")


from core.llm_outbound_logger import with_llm_context as _with_llm_context
# A CREATE run's asks close on every surface once it reports the agent built.
from integrations.agent_engine.person_ask import create_run as _asks_of_a_create_run  # noqa: E402


@_with_llm_context('autogen.create')
@_asks_of_a_create_run
def recipe(user_id, text, prompt_id, file_id, request_id, autonomous=False,
           text_is_the_persons=True):
    """Run one CREATE turn of this agent's plan.  ``autonomous``: the caller
    runs the plan without stopping for the person at each step, so every
    flow's agents are built freed (create_agents): the assistant's AUTONOMOUS
    prompt, the verifier without the HARD RULE, and the freed gate.  Every
    caller in chat() passes it: Phase 2 (the plan the person approved, or
    Phase 1's salvaged config, which she has not seen), the after-restart
    branch, and the autonomous pipeline (the daemon's own plan).  A step
    that needs her is still put to her at the attempts bound
    (_ask_for_help).  ``text_is_the_persons``: False when ``text`` is not
    what the person sent this turn (an unfinished agent's build resuming on
    its saved input on their turn); the text then answers no step."""
    user_prompt = f'{user_id}_{prompt_id}'
    request_id_list[user_prompt] = request_id
    turn_text_is_the_persons.set(bool(text_is_the_persons))
    build_turn_words.set(None)
    began = datetime.now(timezone.utc)
    # A turn begins with no pause pending (helper_fun.clear_pause_request).
    helper_fun.clear_pause_request()
    current_app.logger.info('--' * 100)

    # [OK] NEW: Initialize persistent storage for this prompt_id
    if prompt_id not in agent_data:
        current_app.logger.info(f"Initializing persistent storage for prompt_id {prompt_id}")

        helper_fun.load_agent_data_from_file(prompt_id,agent_data)

    if file_id:
        recent_file_id[user_id] = file_id

    if user_prompt not in user_tasks.keys():
        #  ENHANCED: Resume from existing progress instead of starting fresh
        current_flow, current_action, completed_flows = initialize_with_resume(prompt_id, user_prompt, user_id)

        # Check if all flows are already complete (SessionCache evicts on TTL/LRU →
        # use .get() to avoid KeyError after eviction; missing key == 'not complete')
        if scheduler_check.get(user_prompt):
            current_app.logger.info(" All flows already completed - Agent already created")
            return 'Agent Already Created Successfully'

        current_app.logger.info(f"[RESUMING] Resuming from Flow {current_flow}, Action {current_action}")
    else:
        current_app.logger.info(f"♻️ Using existing session for {user_prompt}")

    # This thread owns the session's turn until it returns: get_response_group
    # tells a pending tool call owned by a RUNNING turn from one orphaned by
    # an ended turn by asking _another_turn_in_flight.
    with _turn_in_flight(user_prompt):
        try:
            last_response = get_response_group(user_id, text, prompt_id, autonomous=autonomous)
        except Exception as e:
            current_app.logger.error(f"Error occurred in create Recipe: {str(e)}")
            error_message = traceback.format_exc()
            current_app.logger.error(f"Error occurred in create Recipe stack trace:\n{error_message}")
            last_response = get_response_group(user_id, text, prompt_id, True, e, autonomous=autonomous)

    # The last step's written answer, read while the build's own chat still
    # holds its receipt: the finish below builds the timer agents, whose chat
    # takes the session's slot (build_turn_words).
    build_turn_words.set(build_turn_answer(user_id, prompt_id, since=began))

    # Rest of the function remains the same...
    if scheduler_check.get(user_prompt) is True:
        current_app.logger.info('WORKING on TIMER AGENTS')
        config = get_prompt_config_json(prompt_id)
        number_of_flows = len(config['flows'])
        flows = config['flows']

        # Every flow's recipe is already saved (_finish_flow).  The last one
        # was written again here under the flow index [ALL-FLOWS-DONE] had
        # moved past the last flow: a <prompt>_<flow count>_recipe.json no
        # flow owns, which the A2A registry advertised as a "Flow N" agent.
        create_time_agents_and_create_scheduled_jobs(flows, number_of_flows, prompt_id, user_id,
                                                     user_prompt)
        update_agent_creation_to_db(prompt_id)
        current_app.logger.info('Completed from here')
        # The build is saved: each timed job it holds runs once for the
        # creator to review, on its own thread, while this turn answers.
        try:
            _review_saved_jobs(user_id, prompt_id, user_prompt)
        except Exception:
            current_app.logger.warning(
                f'[JOB-REVIEW] {user_prompt}: the review run could not start', exc_info=True)
        return 'Agent Created Successfully'

    try:
        json_response = retrieve_json(last_response)
        if 'status' in json_response.keys() and json_response['status'].lower() == 'completed':
            if 'recipe' in json_response.keys():
                update_agent_creation_to_db(prompt_id)
                current_app.logger.info('Completed from here3')
                return 'Agent Created Successfully'
            else:
                return json_response['message']
    except Exception:
        pass

    return last_response


def build_turn_answer(user_id, prompt_id, since):
    """The words the build's last step wrote as its accepted answer on this
    turn, or None.

    A build turn on the person's own words ends in recipe()'s notice
    ('Agent Created Successfully'), and /chat answered that notice, so a step
    whose output is the Assistant's own writing never reached the person.
    Live 2026-11-30 13:26 IST (agent 365 'Quick Lesson', one plain-text step,
    request 5c090953): the creator asked why leaves change colour, the step
    wrote the lesson, the gate accepted it, and the tablet showed only the
    notice; the lesson went out on the desktop's SSE stream alone (#355).
    A step that sent its output reached them through the send.

    The last step of the last flow, read by committed_answer_words: its
    newest record is the Assistant's written answer (a send's or the
    person's reply's record gives None), made ``since`` the turn began.
    None too for an agent with no steps, and for anything unreadable.

    recipe() calls it as soon as the build's rounds return and carries the
    result for the turn (build_turn_words): read after recipe()'s finish, the
    session's chat slot holds the timer agents' chat and the receipt no
    longer resolves (rv_4b88 F1)."""
    try:
        flows = (get_prompt_config_json(prompt_id) or {}).get('flows') or []
        actions = (flows[-1] or {}).get('actions') if flows else None
        if not actions:
            return None
        from hartos import lifecycle_hooks
        return lifecycle_hooks.committed_answer_words(
            f'{user_id}_{prompt_id}', len(actions), since=since)
    except Exception:
        logging.getLogger(__name__).warning(
            '[BUILD-TURN-ANSWER] %s_%s: the last step\'s answer could not be '
            'read; the build notice is the reply', user_id, prompt_id,
            exc_info=True)
        return None


def initialise_current_flow_to_zero(user_prompt):
    recipe_for_persona[user_prompt] = 0


def increment_current_flow(user_prompt, prompt_id):
    """Advance to next flow and create Action with ledger for the new flow's actions.

    Args:
        user_prompt: Cache key (user_id_prompt_id)
        prompt_id: Required — used to load the prompt config JSON
    """
    recipe_for_persona[user_prompt] += 1
    prompt_config = get_prompt_config_json(prompt_id)
    flow_idx = get_current_flow(user_prompt)
    if flow_idx < len(prompt_config['flows']):
        user_id = user_prompt.split('_')[0]
        user_tasks[user_prompt] = create_action_with_ledger(
            prompt_config['flows'][flow_idx]['actions'], user_id, prompt_id, user_prompt)
    else:
        user_tasks[user_prompt] = Action([])
    user_tasks[user_prompt].current_action = 1



def safe_increment_flow(user_prompt, prompt_id):
    current_flow = get_current_flow(user_prompt)

    # Ensure all actions in current flow are TERMINATED
    config = get_prompt_config_json(prompt_id)
    current_flow_actions = config['flows'][current_flow]['actions']

    for action_id in range(1, len(current_flow_actions) + 1):
        if get_action_state(user_prompt, action_id) not in (ActionState.TERMINATED, ActionState.GAVE_UP):
            raise StateTransitionError(f"Cannot increment flow: Action {action_id} not terminal")

    increment_current_flow(user_prompt, prompt_id)

    # Reset action states for new flow
    next_flow = get_current_flow(user_prompt)
    if next_flow < len(config['flows']):
        next_flow_actions = config['flows'][next_flow]['actions']
        for action_id in range(1, len(next_flow_actions) + 1):
            safe_set_state(user_prompt, action_id, ActionState.ASSIGNED, "new flow started")

def update_agent_creation_to_db(prompt_id):
    url = f'{database_url}/update_agent_prompt?prompt_id={prompt_id}'
    headers = {'Content-Type': 'application/json'}
    res = pooled_patch(url, headers=headers)
    # Push the full recipe bundle to cloud after creation completes.
    # This is the WRITE half of the cross-device sync introduced in
    # core/recipe_sync.py - without it the agent is local-only and
    # the user hits the silent-fallback bug when switching devices.
    # Best-effort: never raises, never blocks the user.
    # Except a local-only agent's bundle (decision U4(c); marketing_tools
    # .is_local_only over the record's goal_tags, e.g. her Reel Studio agent):
    # its goal, goal_tags, flows, extra_information and recipes are not
    # pushed, like its prompt-list row (hart_intelligence_entry
    # ._save_and_enter_review).  Asked inside the try: a record that cannot
    # be read is not pushed.
    try:
        # To this node's parent, as the agent's creator: listed on central
        # (the phone's list), then its bundle stored there under that id.
        # The local-only check lives there too (sync_agent_to_parent).  Off
        # this request's thread: those are up to 3 calls to central of up
        # to 13 s each, and CREATE's reply does not wait on them (review
        # rv_e97b of fcaee0425).
        import threading
        threading.Thread(
            target=_send_agent_to_parent,
            args=(prompt_id, get_prompt_config_json(prompt_id)),
            name=f'agent-sync-{prompt_id}', daemon=True).start()
    except Exception as _push_err:
        current_app.logger.debug(
            f'recipe_sync push for prompt_id={prompt_id} failed: {_push_err}')


def _send_agent_to_parent(prompt_id, record):
    """sync_agent_to_parent for a finished agent, on its own thread
    (update_agent_creation_to_db); no request or app context here."""
    try:
        from integrations.social.sync_engine import sync_agent_to_parent
        sync_agent_to_parent(PROMPTS_DIR, prompt_id, record)
    except Exception as e:
        logging.getLogger(__name__).warning(
            'recipe sync of agent %s failed: %s', prompt_id, type(e).__name__)


def create_final_recipe_for_current_flow(flow, merged_dict, prompt_id):
    name = helper_fun.safe_prompt_path(prompt_id, flow, 'recipe')
    # Atomic write (M3 in post-shipment review) via the canonical helper:
    # tmp + fsync + os.replace so concurrent prompts_backup.snapshot_prompts
    # can never capture a half-written recipe file, and a crash mid-write leaves
    # no stray .tmp behind (the old inline copy fsync'd nothing). os.replace is
    # atomic on the same filesystem on both Windows and POSIX.
    atomic_json_write(name, merged_dict)
    current_app.logger.info(f"create_final_recipe_for_current_flow Dictionary saved to {name}")



def get_current_flow(user_prompt):
    if user_prompt in recipe_for_persona:
        flow = recipe_for_persona[user_prompt]
        return flow
    else:
        initialise_current_flow_to_zero(user_prompt)
        return 0




def create_time_agents_and_create_scheduled_jobs(flows, number_of_flows, prompt_id, user_id, user_prompt):
    for i in range(number_of_flows):
        _recipe_file = helper_fun.safe_prompt_path(prompt_id, i, 'recipe')
        with open(_recipe_file, 'r', encoding='utf-8') as f:
            merged_dict = json.load(f)
            final_recipe[prompt_id] = merged_dict
            current_app.logger.info(f'updating the final recipe with {_recipe_file}')
        current_app.logger.info(f'Working on flow {i} with persona {flows[i]["persona"]}')
        time_agents[user_prompt] = create_time_agents(user_id, prompt_id, flows[i]['persona'], '', flows[i]["actions"])
        # A flow's timed jobs are saved, and run at their time: REUSE's
        # create_schedule registers each one, for the flow's persona, when a
        # session starts.  Each also runs once for its creator to review,
        # after the build has answered (_review_saved_jobs, owner 2026-11-26).
        # It ran here, inside the person's last CREATE turn; that never fired
        # while no flow recipe held a job (0 of 361 on the owner's desktop).
        for job in merged_dict.get('scheduled_tasks') or []:
            if isinstance(job, dict):
                current_app.logger.info(
                    f'[FLOW-SCHEDULE] flow {i}: job at action '
                    f'{job.get("action_entry_point")} saved for '
                    f'{job.get("cron_expression")!r}; it runs at its time')
    return merged_dict


def _review_saved_jobs(user_id, prompt_id, user_prompt):
    """Run each timed job the build saved once, right away, so its creator can
    review it; REUSE's create_schedule registers it for its time whatever
    this run does.  Owner 2026-11-26 ~14:50 IST, asked whether a build that
    ends with a timed job should run it once right away or only at its time:
    "Run once right away", "at creation time is to review".

    hartos-17's review of the run (2026-11-26 09:18Z, and its ruling on the
    wait, ~11:2xZ): the build answers "built" first, so this only starts one
    daemon thread and returns it; the jobs run there right away, as the
    creator's own build work on the time group (_review_one_job), which
    gives the model to a person's request between rounds and does not stop
    for the creator being at the computer (that question is the owner's); a
    job runs only its own actions (time_based_execution's
    action_exit_point); asks the run opens belong to the build and close
    when it ends; a failure is told to the creator and never touches the
    saved build.  A camera job is not run now: running it would turn the
    camera on; the creator is told it runs at its time.  The jobs are read
    from the saved flow recipes, the one record REUSE registers them from.
    None when the build saved no job."""
    try:
        flows = get_prompt_config_json(prompt_id)['flows']
    except Exception:
        current_app.logger.warning(
            f'[JOB-REVIEW] {user_prompt}: the plan could not be read; no job runs now',
            exc_info=True)
        return None
    timed, visual = [], []
    for num, flow_cfg in enumerate(flows):
        try:
            with open(helper_fun.safe_prompt_path(prompt_id, num, 'recipe'),
                      'r', encoding='utf-8') as f:
                saved = json.load(f)
        except Exception:
            current_app.logger.warning(
                f'[JOB-REVIEW] {user_prompt}: flow {num}\'s saved recipe could not be '
                f'read; its jobs are not run for review', exc_info=True)
            continue
        if not isinstance(saved, dict):
            continue
        timed += [(num, flow_cfg, saved, job) for job in saved.get('scheduled_tasks') or []
                  if isinstance(job, dict)]
        visual += [job for job in saved.get('visual_scheduled_tasks') or []
                   if isinstance(job, dict)]
    if not timed and not visual:
        return None
    import threading
    app = current_app._get_current_object()
    thread = threading.Thread(
        target=_review_jobs_in_background,
        args=(app, user_id, prompt_id, user_prompt, timed, visual),
        kwargs={'request_id': f'job-review-{prompt_id}'},
        name=f'job-review-{prompt_id}', daemon=True)
    thread.start()
    current_app.logger.info(
        f'[JOB-REVIEW] {user_prompt}: {len(timed)} timed job(s) run once for review '
        f'after the build answered')
    return thread


@_with_llm_context('autogen.create')
def _review_jobs_in_background(app, user_id, prompt_id, user_prompt, timed, visual,
                               request_id=''):
    """_review_saved_jobs' thread: each timed job's review run in turn, then a
    plain note per camera job.  ``request_id``: the run's own id, bound
    where a turn's id is bound (the thread-local the speaker selectors read,
    and with_llm_context's context variable, which the model calls carry
    across autogen's worker threads).  It is not a daemon_ id: the run is
    the creator's own build work, so its rounds do not stop for the creator
    at the computer (helper.yield_between_rounds) and a new turn of theirs
    does not abort its model calls; between rounds it waits for any
    person's request in flight (state_transition1,
    _wait_for_a_persons_request)."""
    from hartos.threadlocal import thread_local_data
    with app.app_context():
        thread_local_data.set_request_id(request_id)
        for num, flow_cfg, saved, job in timed:
            report = _review_one_job(user_id, prompt_id, user_prompt, num, flow_cfg,
                                     saved, job)
            _tell_the_creator(user_id, prompt_id, user_prompt, report, job)
        for job in visual:
            _tell_the_creator(
                user_id, prompt_id, user_prompt,
                f'Your agent also has a camera job, "{job.get("job_description")}". It '
                f'was not run now: it works from your camera, at its time'
                f'{_next_run_words(job)}.', job)


def _tell_the_creator(user_id, prompt_id, user_prompt, text, job):
    """A review run's report, sent to the creator's chat the way the time
    group sends (send_message_to_user1).  Logs what the send answered; a send
    that raises is logged, never raised."""
    try:
        answer = send_message_to_user1(user_id, text,
                                       str(job.get('job_description') or ''), prompt_id)
        current_app.logger.info(f'[JOB-REVIEW] {user_prompt}: report: {answer}')
    except Exception:
        current_app.logger.warning(
            f'[JOB-REVIEW] {user_prompt}: the report could not be sent', exc_info=True)


def _next_run_words(job):
    """', next on Monday 30 November at 09:00' for a job's next run at its
    time (its cron read by the one crontab reader, in the scheduler's zone),
    or '' when it cannot be read."""
    try:
        from integrations.channels.automation.cron import crontab_trigger
        trigger = crontab_trigger(str(job.get('cron_expression')))
        when = trigger.get_next_fire_time(None, datetime.now(trigger.timezone))
    except Exception:
        return ''
    return f', next on {when:%A %d %B at %H:%M}' if when else ''


def _wait_for_a_persons_request(user_prompt):
    """Between a time run's rounds: give the model to a person's request that
    is being served in this process, by waiting until it is answered
    (core.foreground.wait_until_clear), at most as long as a foreground turn
    is held to (FOREGROUND_MARKER_MAX_AGE_S); then the run goes on.  No
    person's turn runs on the time group, so the wait never waits on
    itself.  hartos-17's ruling on the build-end review (2026-11-26): it runs
    right away and yields only to a person's new request, with this wait."""
    from core.foreground import FOREGROUND_MARKER_MAX_AGE_S, wait_until_clear
    if not wait_until_clear(FOREGROUND_MARKER_MAX_AGE_S):
        current_app.logger.warning(
            f'[TIME-RUN] {user_prompt}: a person\'s request was still being served '
            f'after {FOREGROUND_MARKER_MAX_AGE_S:.0f}s; the run goes on')


def _what_the_run_said(messages):
    """(what a time run told the person: its last message2user, what its
    verifier said it did: the last StatusVerifier message's 'message'), ''
    for either it lacks.  Nothing else: its prompts and tool output are not
    for the person."""
    told, verified = '', ''
    for msg in messages:
        msg = msg if isinstance(msg, dict) else {}
        content = str(msg.get('content') or '')
        payload = retrieve_json(content) if '{' in content else None
        if not isinstance(payload, dict):
            continue
        if payload.get('message2user'):
            told = str(payload['message2user'])
        elif msg.get('name') == 'StatusVerifier' and payload.get('message'):
            verified = str(payload['message'])
    return told, verified


@_asks_of_a_create_run
def _review_job_run(user_id, prompt_id, user_prompt, job, actions, entry):
    """One review run of ``job`` from its action ``entry`` to its exit,
    inside the build's own ask scope (person_ask.create_run), so every ask
    it opens is the build's and _review_one_job closes them when it ends."""
    return time_based_execution(
        str(job.get('job_description') or ''), user_id, prompt_id, entry, actions,
        action_exit_point=job.get('action_exit_point'))


def _review_one_job(user_id, prompt_id, user_prompt, flow, flow_cfg, saved, job):
    """Run one saved timed job once and say plainly what it did: its flow's
    time group (create_time_agents, over the flow recipe's saved actions,
    which carry the action_ids the job's numbers name; the plan's action
    texts carry none, so get_action_byaction_id raised on them), its own
    actions only, the asks it opened closed at its end.  Returns the report
    for its creator, in plain words: no step numbers, tool names or error
    names.  Never raises, and nothing here writes the saved build.
    ``saved``: the flow's saved recipe."""
    from core.agent_tools import is_held_for_another_turn
    from core.token_utils import bound_text
    description = str(job.get('job_description') or '').strip()
    entry, end = job.get('action_entry_point'), job.get('action_exit_point')
    when = _next_run_words(job)
    actions = [a for a in saved.get('actions') or [] if isinstance(a, dict)]
    try:
        # The time group reads the flow's recipe (its prompt).
        final_recipe[prompt_id] = saved
        time_agents[user_prompt] = create_time_agents(
            user_id, prompt_id, flow_cfg.get('persona') or 'creator', '', actions)
        group = time_agents[user_prompt]['time_group_chat']
        start = len(group.messages)
        outcome = _review_job_run(user_id, prompt_id, user_prompt, job, actions, entry)
        if is_held_for_another_turn(outcome):
            current_app.logger.info(
                f'[JOB-REVIEW] {user_prompt}: flow {flow} job at actions {entry}-{end} '
                f'not reviewed: another run of the time group was going')
            return (f'I could not run your agent\'s timed job "{description}" for '
                    f'you to check now: another run of it was going. It stays saved '
                    f'to run at its time{when}.')
        told, verified = _what_the_run_said(group.messages[start:])
        try:
            finished = time_actions[user_prompt].current_action > int(end)
        except (TypeError, ValueError, KeyError):
            finished = False
        current_app.logger.info(
            f'[JOB-REVIEW] {user_prompt}: flow {flow} job at actions {entry}-{end} ran '
            f'once for review; finished={finished}')
        report = (f'I ran your agent\'s timed job "{description}" once now so you can '
                  f'check it. ')
        if told:
            report += f'It sent you: "{bound_text(told, 400, "...")}". '
        elif verified:
            report += f'It reported: "{bound_text(verified, 400, "...")}". '
        else:
            report += 'It had nothing to show. '
        if not finished:
            report += 'It stopped before it finished. '
        return report + f'It stays saved to run at its time{when}.'
    except Exception:
        current_app.logger.warning(
            f'[JOB-REVIEW] {user_prompt}: flow {flow} job at actions {entry}-{end} '
            f'could not run now', exc_info=True)
        return (f'I tried your agent\'s timed job "{description}" once now so you can '
                f'check it, but it hit an error and could not finish. The agent is '
                f'built, and the job stays saved to run at its time{when}.')
    finally:
        try:
            from integrations.agent_engine.person_ask import close_create_run_asks
            closed = close_create_run_asks(prompt_id, user_id)
            if closed:
                current_app.logger.info(
                    f'[JOB-REVIEW] {user_prompt}: closed {closed} ask(s) the review '
                    f'run left open')
        except Exception:
            current_app.logger.warning(
                f'[JOB-REVIEW] {user_prompt}: the review run\'s asks could not be closed',
                exc_info=True)


def get_total_actions_for_current_flow_and_reset_actions(prompt_id, user_prompt):
    flow_idx = get_current_flow(user_prompt)
    config = get_prompt_config_json(prompt_id)
    user_id = user_prompt.split('_')[0]
    user_tasks[user_prompt] = create_action_with_ledger(
        config['flows'][flow_idx]['actions'], user_id, prompt_id, user_prompt)
    total_actions = get_total_actions_length_for_flow(config, flow_idx)
    return config, total_actions


def _drop_non_flow_entries(config, prompt_id):
    """Remove anything in config['flows'] that is not a flow.

    A flow is a dict carrying 'actions'.  Every other entry is malformed model
    JSON that a lenient repair let through, and indexing it crashes the whole
    /chat request: live 2026-09-09 agent 28160128202 died 5/5 turns on
    `config['flows'][flow_idx]['actions']` -> KeyError, so recipe() never
    reached the authoring loop and a tool-less fallback answered instead.

    Measured over all 720 on-disk configs (1151 flow entries): exactly two are
    affected -- 28160128202 has the TOP-LEVEL keys extra_information /
    review_required misplaced into flows[], and 79991757345 has a bare '}'.
    For the other 718 this is a no-op, so flow indices (which name the
    <id>_<flow>_<action>.json files) do not move.
    """
    if not isinstance(config, dict):
        return config
    flows = config.get('flows')
    if not isinstance(flows, list):
        return config
    kept = [f for f in flows if isinstance(f, dict) and 'actions' in f]
    if len(kept) != len(flows):
        # getLogger, not current_app.logger: this loader has 16 call sites and
        # not all are inside a Flask request (daemon ticks read configs too).
        # Logging through current_app raised "needed the current application"
        # in 3/9 of this fix's own tests -- i.e. the guard would itself have
        # crashed the very config read it exists to protect.
        logging.getLogger(__name__).error(
            f"[CONFIG] prompt_id={prompt_id}: dropped {len(flows) - len(kept)} "
            f"non-flow entrie(s) from flows[] (no 'actions' key) -- malformed "
            f"saved config, keeping {len(kept)} real flow(s)")
        config['flows'] = kept
    return config


def get_prompt_config_json(prompt_id):
    with open(helper_fun.safe_prompt_path(prompt_id), 'r', encoding='utf-8') as f:
        config = json.load(f)
    return _drop_non_flow_entries(config, prompt_id)


def acknowledgment(user_id,prompt_id,request_id):
    user_prompt = f'{user_id}_{prompt_id}'
    author, assistant_agent, executor, group_chat, manager, chat_instructor,agents_object = user_agents[user_prompt]
    group_chat.messages.append({'content':f'GOT MESSAGE ACKNOWLEDGEMENT FOR {request_id}','role':'user','name':'Helper'})
