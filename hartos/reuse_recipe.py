"""reuse_recipe.py"""
# PEP 563: stringize ALL annotations (incl. the module-level
# `user_agents: Dict[str, Tuple[autogen.AssistantAgent, ...]]` below) so
# they are never evaluated at import time.  Required for the lazy autogen
# proxy: without this, those variable annotations would touch
# autogen.AssistantAgent at module load and force the heavy import we are
# trying to defer.  MUST be the first statement after the docstring.
# Guard: cx_Freeze frozen builds close stdout/stderr.
import sys, os
from core.io_guard import silence_stdio, install_autogen_iostream; silence_stdio()
# #170 — autogen budget constants live in core.constants (single source
# of truth, was hardcoded as max_tokens=3500 in 3 sites here and 4 in
# create_recipe.py).  See AUTOGEN_MESSAGE_TOKEN_BUDGET comment for why
# the value is 2500 (was 3500) and how it relates to llama-server's
# 12288 n_ctx per-slot budget under concurrent slots.
from core.constants import (  # noqa: E402  (after io_guard, intentional)
    AUTOGEN_MESSAGE_TOKEN_BUDGET,
    AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE,
    AUTOGEN_HISTORY_LIMIT,
    DEFAULT_SINGLE_ROLE,
    EMPTY_SEARCH_RESULT,
    EXPECTS_REPLY_RULE,
    HISTORICAL_TOOL_PLACEHOLDER,
    NUNBA_WEB_FETCH_POLICY,
    SCHEDULER_JOB_DEFAULTS,
    TOOL_OBSERVATION_MAX_CHARS,
    VERDICT_COMPLETION_STATUSES,
    VERDICT_ERROR,
    VERDICT_PENDING,
    tool_name_in,
    tool_reply_failed,
    tool_reply_is_step_work,
)

from enum import Enum
import random
# autogen is imported lazily — it drags google.api_core (~7.6s) + flaml +
# the contrib capabilities chain -> llmlingua -> torch (~4.2s) at import
# time, but every autogen.* use here is inside a function (the two
# module-level type annotations at L248-249 are stringized by the
# `from __future__ import annotations` above, so they don't evaluate
# autogen).  Deferring keeps autogen off the backend-boot import path.
# Same proxy + test as create_recipe.py — see tests/unit/test_lazy_autogen_import.py.
from core.optional_import import lazy_module
# Its hook installs autogen's crash-proof IOStream and runs every seat's
# code blocks through the gated command path (hartos.helper.
# on_autogen_import: gated_run_code).
from hartos.helper import on_autogen_import  # noqa: E402
autogen = lazy_module("autogen", on_import=on_autogen_import)
import os
import pytz
from core.http_pool import (
    LLM_COMPLETION_TIMEOUT, pooled_get, pooled_post, pooled_request)
from core.port_registry import get_port as _get_llm_port, get_local_backend_url
from typing import Dict, Optional, Tuple, Any, List
import uuid
import time
import re
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
import json
import ast
from collections import deque
import redis
import pickle
from PIL import Image


from flask import current_app
from hartos.helper import ToolMessageHandler, strip_json_values, get_time_based_history, retrieve_json, load_vlm_agent_files, _is_terminate_msg, answered_call_ids, give_judge_view, MEDIA_REPLY_KEY
from core.llm_outbound_logger import (
    ContextFit, OUTPUT_TOKEN_FLOOR, request_message_room, turn_message_room, wire_fits)
from core.token_utils import with_short_forms


def _normalize_flow_recipe(config):
    """Guarantee the ``{status, actions:[...]}`` flow-recipe shape the reuse
    engine expects.

    A PER-ACTION recipe (``{status, action, recipe, action_id, persona, …}``)
    is sometimes written into the FLOW-recipe filename
    (``{prompt_id}_{flow}_recipe.json``) — e.g. single-action flows where the
    done-handler persisted ``json_obj`` directly.  Reuse then did
    ``recipes[user_prompt]['actions']`` → ``KeyError: 'actions'`` ("Some ERROR
    IN REUSE RECIPE 'actions'", live in frozen_debug.log) and fell back to the
    expensive CREATE pipeline, so REUSE never engaged for those agents and the
    flywheel kept re-paying full CREATE cost every dispatch.

    Normalizing at LOAD wraps the lone per-action recipe as a one-element
    ``actions`` list (preserving flow-level scheduled_tasks), so recipes
    ALREADY on disk reuse correctly without a rewrite.  A correctly-shaped
    flow recipe passes through unchanged; an unknown shape gets an empty
    ``actions`` list so reuse degrades gracefully instead of crashing.
    """
    if not isinstance(config, dict):
        return config
    if isinstance(config.get('actions'), list):
        return config
    if 'action' in config or 'recipe' in config or 'action_id' in config:
        norm = {'status': config.get('status', 'completed'), 'actions': [config]}
        for _k in ('scheduled_tasks', 'visual_scheduled_tasks'):
            if _k in config:
                norm[_k] = config[_k]
        return norm
    out = dict(config)
    out['actions'] = []
    return out


# Fields a VLM re-authoring must NOT overwrite: they are the action's contract
# (who owns it, what its goal is), not its content.  The VLM writer emits
# persona as a constant (always a user id), so letting it through replaces an
# authored decision with noise.
# How UNLIKE its own action an instruction must be before a re-learning is
# refused as someone else's work.  NOT the 0.8 `similar_instructions` default:
# that gate answers "am I confident enough to REPLAY these steps", and reusing
# it here answered a different question with the wrong bar.  It cost a FALSE
# REFUSAL within one drive of shipping -- 2026-09-11 06:42:51, agent
# 89088690384 action 1:
#     action     ='Query the operating system for the current free disk space
#                  on the primary system drive in gigabytes (GB)'
#     instruction='Get the free disk space in GB on the primary system drive'
# the same task, paraphrased, scoring 0.60 and refused.
#
# Measured separation over every case on this box (normalised both sides):
#     Restart the computer ... vs open browser/top result URL      0.2500
#     Check the current time on Windows vs write parser script     0.0000
#     Create 'HART_OS' dir + git init vs run script -> JSON        0.0588
#     Create 'HART_OS' dir, admin perms vs generate summary        0.1538
#     check if HART_OS dir exists vs navigate to top result URL    0.3333
#     ---- every real substitution at or below                     0.3333
#     ---- the legitimate paraphrase above                         0.6000
# 0.45 is the midpoint of that gap.  The guard is deliberately the CONSERVATIVE
# side of it: a re-learning is refused only on clear evidence it is a different
# task, because the cost of a false refusal (lost learning) is silent while the
# cost of a false accept (an unrelated task stamped over an action) is the
# 4-of-9 corruption D67b was written for.
_RELEARN_IDENTITY_THRESHOLD = 0.45

_VLM_PRESERVED_CONTRACT_FIELDS = (
    'persona',
    # 'action' is the GOAL, i.e. identity, not content -- exactly what
    # _vlm_merged_actions' docstring already promises: "re-authors the STEPS of
    # an action; it does not reassign whose action it is."  It was classified as
    # content, so a re-learning overwrote it.
    #
    # MEASURED live 2026-09-11 02:28-02:48, agent 88719487304.
    # execute_windows_or_android_command re-learns an action and writes
    # <agent>_<flow>_<action>_vlm_agent.json under the CURRENT action id; the
    # merge starts from dict(vlm_action), so whatever the tool narrated became
    # the action:
    #     saved                                  ran instead
    #   2 open browser to the top result URL  -> "Create a README.md file..."
    #   3 write Python script to parse docs   -> "check disk space..."
    #   4 execute the script -> JSON          -> "Restart the server service"
    #   7 generate a research summary         -> (faithful; text happened to match)
    # Per-action and recurring, not a contiguous block.
    #
    # The cost is a FALSE PASS, not just wrong work: action 3's fabrication gate
    # then demanded the SUBSTITUTED action's tool, the agent ran it, and the gate
    # released -- "[REUSE] Action 3 TERMINATED, advancing" 02:35:19, unrun=[] --
    # so the walk advanced having never written the parser that is action 3's
    # whole job.  The run ended on action 7 with no research report delivered.
    'action',
)


def _action_persona(action, role, declared_personas=None):
    """Owner of a recipe action, defaulting to the role this turn runs as.

    `declared_personas` is the agent record's `personas` list (names).  The
    `persona` field has three producers with three vocabularies: the trace
    bank wrote the create group's AGENT name ('Executor'), the VLM path writes
    'user<id>', the model-written recipe writes the flow persona.  MEASURED
    live 2026-10-30 17:09:43 (agent 1793359802508, flow persona 'Speech
    Companion', 9 actions): 8 x 'Executor' failed the role filter below and
    the ledger ran ONE action; the len(role_actions)==0 fallback only fires
    when nothing matches.  A persona is a name the agent DECLARES; any other
    value in the field is a producer's bookkeeping and the action belongs to
    the flow's role, exactly like a missing persona.  Without a declared list
    (legacy records, other call sites) the explicit value still wins.

    `persona` is OPTIONAL in a saved action.  MEASURED live 2026-09-10 on the
    installed build: create wrote actions 4 and 5 of agent 28160128202 with no
    `persona` key at all while their siblings carried persona='Executor', and
    88656227144 has none on ANY of its actions (2 of the 127 saved flow
    recipes on this box).  The consumer subscripted it unguarded, so
    create_agents_for_user raised KeyError('persona') INSIDE ITS OWN LOG LINE
    (:1138), /chat 500'd, and the turn fell through to a toolless LLM that
    invented carrier rates for the user.

    Defaulting to `role` answers "who owns an action with no owner" the way
    the flow itself does: every action of a flow runs as that flow's role.
    (_vlm_merged_actions no longer appends ownerless actions -- a re-learning
    whose id names no flow action is dropped as an orphan.)  Defaulting also
    keeps the action in role_actions, so it
    still RUNS -- making the read merely safe would have traded a loud crash
    for a silent omission.
    """
    if isinstance(action, dict):
        _p = action.get('persona')
        if _p:
            _names = {str(n).strip().lower() for n in (declared_personas or []) if n}
            if not _names or str(_p).strip().lower() in _names:
                return str(_p)
    return str(role or '')


def _vlm_merged_actions(existing_actions, vlm_actions):
    """``existing_actions`` with each VLM re-authoring applied, OWNER kept.

    A ``*_vlm_agent.json`` file re-authors the STEPS of an action; it does not
    reassign whose action it is.  But its ``persona`` field carries a USER id
    (``usercf125371-...``), while a flow recipe's carries a ROLE name
    (``Executor``) — two producers, one field, different vocabularies.  Three
    verbatim copies of the merge replaced the flow action wholesale
    (``recipes[user_prompt]['actions'][i] = vlm_action``), so the role filter
    at L1057 stopped matching every overridden action.

    MEASURED 2026-09-08 20:44 on the installed build, agent 89555447799:
    24 flow actions all persona 'Executor', 22 VLM files carrying user ids ->
    in memory 19 + 3 user-id personas and only 2 'Executor'.  role_actions
    became 2, ``Action(role_actions)`` made 2 the ledger's whole world, and
    the run ended '[REUSE] All 2 actions completed' having silently skipped
    22.  The ``len(role_actions) == 0`` fallback could not help: 2 is not 0,
    so a PARTIAL match reads as a successful narrow instead of a failure.

    Reconciling at LOAD rather than rewriting the 22 files on disk follows
    the precedent ``_normalize_flow_recipe`` set directly above.

    Returns a NEW list — the three call sites all merge into the shared
    ``recipes[user_prompt]`` and one of them re-runs on reload, so mutating
    in place let a second pass compound onto an already-merged list.
    A file whose id names NO flow action is an orphan and is dropped (logged
    ``[VLM-ORPHAN]``), never appended: a re-learning refines an action, it
    never creates one.

    Never raises: this runs while the agent is being built.
    """
    try:
        out = [dict(a) for a in (existing_actions or []) if isinstance(a, dict)]
    except Exception:
        return list(existing_actions or [])
    if not isinstance(vlm_actions, list):
        return out
    for vlm_action in vlm_actions:
        if not isinstance(vlm_action, dict):
            continue
        action_id = vlm_action.get('action_id')
        if action_id is None:
            continue          # unplaceable: no id to match against
        merged = dict(vlm_action)
        replaced = False
        for i, action in enumerate(out):
            if action.get('action_id') == action_id:
                # CONTRACT fields survive; only CONTENT is replaced.  persona
                # is a constant in the VLM writer's output (a user id, never
                # a role), so taking it would overwrite the flow author's
                # decision with noise.
                for _keep in _VLM_PRESERVED_CONTRACT_FIELDS:
                    if action.get(_keep) is not None:
                        merged[_keep] = action[_keep]
                out[i] = merged
                replaced = True
                break
        if not replaced:
            # ORPHAN: the file names an action this flow does not have.  A
            # re-learning refines an action; it never creates one, so it is
            # dropped, not appended.  MEASURED 2026-09-25 21:55:33, agent
            # 18088688973 (6-action flow): files _7/_8/_9_vlm_agent.json, other
            # runs' chores ("Create a new directory called autonomous_research_
            # data in the C drive") filed past the end of the flow by a
            # next-free-slot walker, were appended -> "[VLM-MERGE] actions
            # 6 -> 9", "[REUSE-LEDGER] ... actions=9", and three FileNotFound
            # lines for the per-action files only CREATE writes.  The research
            # agent would have replayed three OS-mutating jobs its owner never
            # authored for it.  Logged so an ignored file is countable, ONCE
            # per file per process: the merge re-runs on every agent build,
            # and 23 orphans repeated 23 warnings each time (2026-09-28).  The
            # loader hands over only stamped files, and the stamp names the
            # file's coordinates, so it is the file's key.  An unstamped dict
            # names no file and is logged every time.
            import logging as _logging
            from hartos import helper as _helper
            _stamp = vlm_action.get(_helper.VLM_PROVENANCE_KEY)
            _args = ("[VLM-ORPHAN] ignoring re-learning for action_id=%r: no "
                     "flow action has that id (flow ids %s); action=%r",
                     action_id, [a.get('action_id') for a in out],
                     str(vlm_action.get('action') or '')[:120])
            if isinstance(_stamp, dict):
                _helper.vlm_warn_once(
                    _logging.getLogger(__name__),
                    ('orphan', repr(sorted(_stamp.items(), key=str))), *_args)
            else:
                _logging.getLogger(__name__).warning(*_args)
    return out
try:
    from hartos.helper import PROMPTS_DIR
except Exception:
    PROMPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), 'prompts'))
os.makedirs(PROMPTS_DIR, exist_ok=True)
from hartos import helper as helper_fun
# Lazy — same heavy-chain rationale as the `autogen` proxy above; used
# only inside the agent-building functions.  The history/token limiters come
# from core.llm_outbound_logger ContextFit.seat_window, never from autogen's
# transforms module: autogen's drop the newest message when the window opens
# on a tool result (see ContextFit.seat_window).
transform_messages = lazy_module(
    "autogen.agentchat.contrib.capabilities.transform_messages")
import contextlib
import threading
from concurrent.futures import ThreadPoolExecutor
import traceback
# NOTE: the module-level `import txaio; from autobahn... import Component` was
# removed — the WAMP RPC path (subscribe_and_return) now lives in helper_fun, so
# reuse_recipe no longer references autobahn/Component. The import was dead here
# and hard-failed `import reuse_recipe` wherever autobahn isn't installed (CI base
# install); tests/unit/test_lazy_autogen_import.py guards that import.

from hartos.threadlocal import thread_local_data
# #509: canonical tool-logging decorator — wraps each autogen tool with
# entry/exit/error logs, structured JSON error envelope, str-coercion,
# coroutine-accidental-return guard, AND per-tool publish_chat_stage UI
# emit.  Applied below to every `@assistant.register_for_execution()` +
# `@helper.register_for_llm(...)` decorator stack.  Module-level import
# so each inner `def` inside create_agents_for_user(...) can decorate
# with `@log_tool_execution` directly.
from core.tool_logging import log_tool_execution
from core.tool_refusal import ToolRefused  # a tool's refusal (D2)
# UI status labels for these inner tools live in the canonical static
# dict at core/constants.py:TOOL_LABELS — no per-import registration.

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
# A message not for this agent is passed on (rule 11.iii, #363): the rule has
# one home, beside the ask_agent tool it names.
from integrations.agentic_router import PASS_IT_ON_RULE

# Add Smart Ledger for persistent task tracking in reuse mode - using agent_ledger package
try:
    from agent_ledger import (
        SmartLedger, Task, TaskType,
        TaskStatus as LedgerTaskStatus,  # Agent ledger task status (PENDING, IN_PROGRESS, etc.)
        ExecutionMode,
        create_ledger_from_actions, get_production_backend
    )
except ImportError:
    SmartLedger = None
    Task = None
    TaskType = None
    LedgerTaskStatus = None
    ExecutionMode = None
    create_ledger_from_actions = None
    get_production_backend = None

# Import helper_ledger functions for subtask management and ledger awareness
from hartos.helper_ledger import (
    add_subtasks_to_ledger,
    check_and_unblock_parent,
    get_pending_subtasks,
    get_default_llm_client
)

# Import sync function from lifecycle_hooks
from hartos.lifecycle_hooks import (
    sync_action_state_to_ledger, register_ledger_for_session,
    ActionState, safe_set_state, force_state_through_valid_path, get_action_state,
    clear_action_states, settled_action_id, commit_verified_action_completion,
    verdict_names_another_action, dispatch_action_id, latest_dispatch_index,
    ACTION_STATES_AWAITING_USER,
    action_named_tools, action_own_text,
    is_written_answer, ANSWER_KEYS, user_output_receipt,
    SEND_TOOL, send_is_ask, verdict_waits_on_person, send_delivered,
    SEND_REPEAT_DELIVERED_PREFIX, SEND_DELIVERED_PREFIX, SEND_UNCONFIRMED_REPLY,
    longest_answer,
    delivered_text, sent_text, window_asked, window_question, tool_call_names,
    recorded_answers,
    hand_goal_to_its_person,
    mark_action_waiting_for_user, resume_from_user_input,
    record_ask_delivered, ledger_open_ask, asked_part, person_waits_on,
    person_waits_on_ask_from, is_terminal_state,
    record_user_answer, credited_early_send, get_registered_groupchat,
    held_step_reply, escalation_answer_for, CARD_ANSWER_KEY,
    ready_tool_jobs,
)
from hartos.cultural_wisdom import get_cultural_prompt, get_cultural_prompt_compact


class ActionExecutionStatus(Enum):
    """Status for background action execution (NOT the same as agent_ledger TaskStatus)"""
    INITIALIZED = "INITIALIZED"
    SCHEDULED = "SCHEDULED"
    EXECUTING = "EXECUTING"
    TIMEOUT = "TIMEOUT"
    COMPLETED = "COMPLETED"
    ERROR = "ERROR"

class TaskNames(Enum):
    GET_ACTION_USER_DETAILS = "GET_ACTION_USER_DETAILS"
    GET_TIME_BASED_HISTORY = "GET_TIME_BASED_HISTORY"
    ANIMATE_CHARACTER = "ANIMATE_CHARACTER"
    STABLE_DIFF = "STABLE_DIFF"
    LLAVA = "LLAVA"
    CRAWLAB = "CRAWLAB"
    USER_ID_RETRIEVER = "USER_ID_RETRIEVER"


# Performance: cached config loading (shared singleton)
from core.config_cache import get_config as _get_config
from core.http_pool import pooled_post, pooled_get, pooled_request
from core.event_loop import get_or_create_event_loop
from core.session_cache import TTLCache
from core.cache_loaders import load_agent_data, load_user_ledger, load_recipe, load_user_simplemem

config = _get_config()
STUDENT_API = config.get('STUDENT_API', '')
# A configured value first; else the one resolver (core.config_cache), which on
# a desktop is this node's own /create_action.  The raw read was '' on every
# desktop, so the 2 s camera poll and every flow's visual task never ran while
# the desktop's own caption server was writing 'Video Reasoning' rows (live
# 2026-11-16: 500 rows, 'Skipping 2s visual-poll job' 7 times in one day).
# Off the desktop nothing changes: a node without the key keeps ''.
from core.config_cache import get_action_api as _get_action_api, is_bundled as _is_bundled
ACTION_API = config.get('ACTION_API') or (_get_action_api() if _is_bundled() else '')

def parse_date(date_str):
    return datetime.strptime(date_str, "%Y-%m-%dT%H:%M:%S")


def publish_async(topic, message, timeout=2.0):
    """Delegate to the canonical publish_async in hart_intelligence.

    Singleton accessor — see core.safe_hartos_attr docstring for why
    workers must not eager-import the heavy chain.
    """
    from core.safe_hartos_attr import safe_hartos_attr
    _publish = safe_hartos_attr('publish_async')
    if _publish is not None:
        _publish(topic, message, timeout)

scheduler = BackgroundScheduler(job_defaults=SCHEDULER_JOB_DEFAULTS)
scheduler.start()

# Register an atexit shutdown so the scheduler stops queuing jobs BEFORE
# the ThreadPoolExecutor it submits to gets torn down by the interpreter's
# normal teardown chain.  Without this, every shutdown produced 800+
# "RuntimeError: cannot schedule new futures after shutdown" tracebacks
# (langchain.log live evidence 2026-05-15: 863 occurrences of
# `call_visual_task` failing this way at the 2s interval).
#
# Why atexit (not runtime_manager): the scheduler is created at MODULE
# IMPORT time before any runtime_manager exists, by both Nunba and the
# cloud HARTOS service.  atexit is the only hook guaranteed to fire
# before ThreadPoolExecutor.shutdown across every deployment topology.
#
# wait=False: do NOT block interpreter exit on in-flight visual tasks;
# letting them die mid-flight is fine because the next launch will
# re-create them from the recipe config.
import atexit as _atexit
def _shutdown_reuse_scheduler():
    try:
        if scheduler.running:
            scheduler.shutdown(wait=False)
    except Exception:
        # Late-teardown: logging may already be torn down; swallow.
        pass
_atexit.register(_shutdown_reuse_scheduler)
# logging_session_id = runtime_logging.start(config={"dbname": "logs.db"})
# Store user-specific agents & their chat history
# Performance: TTL caches replace unbounded global dicts (auto-expire after 2 hours)
user_agents: "Dict[str, Tuple[autogen.AssistantAgent, autogen.UserProxyAgent]]" = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_user_agents')
role_agents: "Dict[str, Tuple[autogen.AssistantAgent, autogen.UserProxyAgent]]" = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_role_agents')
recipes = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_recipes', loader=load_recipe)
user_journey = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_user_journey')
temp_users = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_temp_users')
# Persona/role TTLCaches now live in core.persona_registry (single-writer
# invariant per #510).  Same module-level singletons — existing usage sites
# at lines 352, 359, 723, 728, 740, 745, 802, 806 keep working unchanged.
from core.persona_registry import (
    agents_session, agents_roles, chat_joinees,
    register_persona_for_session, _send_message_to_roles_impl,
    joined_as, joined_chats, record_join, move_person_to_flow_impl,
)
llm_call_track = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_llm_call_track')

_active_tools = {}
_active_tools_lock = threading.Lock()

# (removed dead module-level redis_client — never referenced; the only
# `redis_client` uses here are getattr(backend, 'redis_client') on ledger
# backends, unrelated. The one live recipe-pipeline client is helper.py. #93)
agent_data = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_agent_data', loader=load_agent_data)
user_simplemem = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_user_simplemem', loader=load_user_simplemem)
# Azure OpenAI fallback config removed — credentials must come from
# HEVOLVE_AZURE_API_KEY env var or SecretsManager, never hardcoded.

# Mode-aware config_list: cloud/regional use external LLM, flat uses local
# (user's wizard-configured endpoint via HEVOLVE_LOCAL_LLM_URL)
from core.autogen_config import get_autogen_config_list
from core.platform_paths import get_coding_workspace_dir
config_list = get_autogen_config_list()

# Per-request model config override (speculative execution, hive compute routing)
# Canonical implementation lives in helper.py — thin wrapper passes local config_list.
def get_llm_config():
    return helper_fun.get_llm_config(config_list)

message_tracking_lock = threading.Lock()

import logging  # noqa: E402

# The log REUSE's tool-family registration writes "... registration skipped"
# to: CREATE's "agent_logger" (create_recipe.tool_logger).  It was called
# here (channel, media and news tools in create_agents_for_user) but never
# defined, so a family that failed to register raised NameError out of the
# except meant to log it, and the agent was never built.
tool_logger = logging.getLogger("agent_logger")

# Register 96 Expert Agents with skill registry for dream fulfillment
try:
    import logging
    logger = logging.getLogger(__name__)
    expert_agents = register_all_experts(skill_registry)
    logger.info(f"Registered {len(expert_agents)} expert agents with skill registry")
except Exception as e:
    if 'logger' in dir():
        logger.error(f"Failed to register expert agents: {e}")
    expert_agents = {}


class Action:
    def __init__(self, actions):
        self.actions = actions
        self.current_action = 1
        self.fallback = False
        self.new_json = []
        self.recipe = False
        self.ledger = None  # Smart Ledger for persistent task tracking
        # tool_call ids that already existed when the CURRENT action was
        # dispatched.  The fabrication gate ignores their results, so an
        # action cannot inherit credit for an earlier action's tool run.
        # Empty for a new session's action 1; a later run's action 1 gets
        # its own window at the run boundary (_reuse_start_run).
        self.evidence_seen_call_ids = set()
        # What the reply that closed the current action's last sub-step was
        # (_reuse_substep_reply_repeats); None once the action moves.
        self.substep_reply = None
        # Action id whose named tools ALL returned empty, stamped as that
        # action finishes; None when the last one got data (or ran no tool).
        self.evidence_vacuous_action = None
        # One id per execution, as on hartos.helper.Action (CREATE's):
        # helper.bank_vlm_learning extends an action's learning within one
        # execution and replaces it in the next.
        self.run_id = uuid.uuid4().hex
        # When this session's current run began (UTC): set here, which every
        # cold build passes through (a restart included), and again when
        # lifecycle_hooks._reset_finished_pointer rewinds a finished run to
        # action 1.  _reuse_flow_evidence judges a flow on what was recorded
        # since; the ledger keeps every run's answers and results.
        self.run_started_at = datetime.now(timezone.utc)

    def get_action(self, current_action):
        try:
            return self.actions[current_action]
        except Exception:
            raise IndexError("Custom message: Index is out of range!")

    def set_ledger(self, ledger):
        """Attach Smart Ledger to this Action instance"""
        self.ledger = ledger
        current_app.logger.info(f"Smart Ledger attached with {len(ledger.tasks)} tasks")


# Updated subscribe_and_return function


from core.config_cache import get_db_url, is_bundled
database_url = get_db_url() or 'https://mailer.hertzai.com'


def save_conversation_db(text, user_id, prompt_id, database_url, request_id):
    """Delegate to canonical implementation in helper.py."""
    return helper_fun.save_conversation_db(text, user_id, prompt_id, database_url, request_id)


def _reuse_agent_personas(prompt_id):
    """The persona names this agent declares (its prompt file's 'personas');
    [] when it declares none or the file cannot be read.  The names of
    core.flow_progress.agent_personas, the one reader of them (rv_c8910 M1)."""
    from core.flow_progress import agent_personas
    return [p['name'] for p in agent_personas(prompt_id)]


def _reuse_place_persona(user_id, prompt_id, personas):
    """The persona whose place in core.flow_progress this person's run uses
    (core.flow_progress.place_persona, the one rule get_flow_number also
    applies)."""
    from core.flow_progress import place_persona
    return place_persona(get_role(user_id, prompt_id), personas)


def get_role(user_id, prompt_id):
    # The persona this person picked at their first use of the agent
    # (update_persona; owner 2026-11-06: "appropriate persona and
    # corresponding flow gets associated at first time agent use"), kept
    # across restarts, comes first while it is still one of the agent's
    # personas: the caches below forget it after 2 h idle or a restart, and
    # after a CREATE in this process they hold the agent's WHOLE persona list
    # under the creator, whose first entry won over the pick (hartos-7a).
    from core.flow_progress import stored_persona
    picked = stored_persona(user_id, prompt_id, _reuse_agent_personas(prompt_id))
    if picked:
        return picked
    creator = True if f'{user_id}_{prompt_id}' in agents_session.keys() else False
    role = None
    if creator:
        for i in agents_session[f'{user_id}_{prompt_id}']:
            if i['user_id'] == user_id:
                role = i['role']
                break
    if not role:
        # A person may have joined other agents' chats, not this one, and the
        # creator's session may have expired: neither raises (hartos-7a).
        for creator in joined_chats(user_id, prompt_id):
            for i in (agents_session.get(f"{creator}_{prompt_id}") or []):
                if i['user_id'] == user_id:
                    role = i['role']
                    break
            if role:
                break
    if not role:
        role = 'user'
    return role


# An approval card answers approve / deny / later (liquid_ui_service); only
# its yes joins.
_JOIN_YES = ('approve',)


def _reuse_join_card(user_id, prompt_id, name):
    """The approval put to the child's side for a join.  Built the same way
    every time, so asking again while it is open is the same ask, not a
    second card (person_ask dedupes on the card)."""
    # Says who asks, by name AND user id, which agent the join is for, by name
    # AND id, and what allowing gives them: the approval is kept, lets them move
    # this chat to another flow, lets their agent ask this agent what it
    # remembers about this person's sessions (send_message_to_roles, which
    # rests on this grant and asks nothing more; reviewer condition C1,
    # 2026-11-21), and holds for this one agent only (owner
    # 2026-11-10: "the consent shd say which user id and who ... and for which
    # agent ... so that agent wise isolation and authorization of multiple
    # persona agent is respected"; review of 31c54b71b, R8).  The grant itself
    # is per agent (record_join keys it on the agent id).
    person, agent = _reuse_join_names(user_id, prompt_id)
    who = f'{person} (user {user_id})' if person else f'User {user_id}'
    which = f'{agent} (agent {prompt_id})' if agent else f'agent {prompt_id}'
    # Its own title: a PERSON asks here, so the ask card must not title it
    # with the agent ("Agent Vijai asks you"; review of 11dbbd8ef, M2).
    return {'type': 'approval', 'action': f'join_chat:{prompt_id}:{user_id}',
            'title': f'{who} asks to join your chat',
            'description': (f'{who} asks to join your chat with {which} as {name}. '
                            f'If you allow it, they can talk with this agent in your chat '
                            f'and move your chat to another of its flows, and their agent '
                            f'can ask this agent what it remembers about your sessions. '
                            f'It is for this agent only; your other agents stay closed to '
                            f'them. Allow?')}


def _reuse_join_names(user_id, prompt_id):
    """(the name ``user_id`` goes by, the name the agent ``prompt_id`` goes by)
    on this node, for a card someone else reads; None for a name not kept.
    The agent's is the one lookup consent cards use (agent_display_name)."""
    try:
        from integrations.social.consent_service import agent_display_name
        from integrations.social.models import User, db_session
        with db_session(commit=False) as db:
            row = db.query(User).filter_by(id=str(user_id)).first()
            person = row is not None and (row.display_name or row.username)
            person = str(person).strip() if person else ''
            return (person if person and person != str(user_id) else None,
                    agent_display_name(db, prompt_id))
    except Exception:
        current_app.logger.debug(f'[REUSE] no names kept for {user_id} / agent {prompt_id}',
                                 exc_info=True)
        return None, None


def _reuse_ask_to_join(user_id, prompt_id, name, creator):
    """Ask the person behind ``creator`` (core.event_attribution.person_for)
    to let ``user_id`` join as ``name``, and keep the join pending until
    they answer (owner 2026-11-06: "multiple persons multiple accounts
    associated via consent").  Never waits on the answer: the joiner's next
    turn reads it (_reuse_pending_join_turn).  What to tell the joiner."""
    from core.event_attribution import person_for
    from core.flow_progress import set_pending_join
    from integrations.agent_engine import person_ask
    out = person_ask.ask(person_for(creator), prompt_id, _reuse_join_card(user_id, prompt_id, name),
                         prompt_id=prompt_id)
    if not out.get('ok'):
        current_app.logger.warning(f'[REUSE] join of {user_id} to {creator}\'s chat of agent '
                                   f'{prompt_id} could not be asked: {out.get("refused")}')
        return (f'The account holder of {creator} could not be asked to let you join '
                f'({out.get("refused")}); nothing was changed. Try again later.')
    set_pending_join(user_id, prompt_id, creator, name, out['ask_id'])
    current_app.logger.info(f'[REUSE] {user_id} asked to join {creator}\'s chat of agent '
                            f'{prompt_id} as {name}; waiting on ask {out["ask_id"]}')
    return (f'I have asked the account holder of {creator} to allow you to join as {name}. '
            f'Message me again once they have allowed it.')


def _reuse_account_on_node(user_id) -> bool:
    """True when ``user_id`` is a users row on this node.  person_for returns
    an id with no row as it is (core.event_attribution), so a caller that must
    reach someone checks the row itself.  A read that fails keeps the join
    as it was before this check (logged)."""
    try:
        from integrations.social.models import User, db_session
        with db_session(commit=False) as db:
            return db.query(User.id).filter_by(id=str(user_id)).first() is not None
    except Exception:
        current_app.logger.warning(f'[REUSE] whether account {user_id} is on this node could '
                                   f'not be read; the join is asked as before', exc_info=True)
        return True


def _reuse_join_covers(user_id, prompt_id, name, creator):
    """Whether the join ``creator``'s side already allowed covers
    ``user_id`` coming back as ``name``: one of the personas that side
    allowed (core.persona_registry.joined_as, read from the grants that
    stand).  The joiner's own pick is never read: update_persona changes it
    with nobody's approval, and a join from before the persona was kept let
    any pick through on it (review of 96cb6cdeb).  Such a join covers no
    persona, so its owner is asked once and the answer is kept.  An agent
    with no personas has none to tell apart: its kept join covers."""
    from core.flow_progress import persona_named
    if not _reuse_agent_personas(prompt_id):
        return True
    return persona_named(name, joined_as(user_id, prompt_id, creator)) is not None


def _reuse_persons_words(messages, person='user'):
    """What the person said in the persona chat, as one text: the messages
    of the user agent ``person`` (each turn's text is sent as it), never a
    tool's result or the agent's words.  Messages seeded from the shared
    history (name 'User') are not counted: the history write-back files every
    group message whose role is 'user' as the person's, and in a group log
    the assistant's words carry role 'user' too
    (shared_history.record_autogen_message), so a seeded 'User' line may be
    the agent's own."""
    said = []
    for m in messages or ():
        if not isinstance(m, dict) or m.get('tool_responses') or m.get('tool_calls'):
            continue
        if m.get('role') in ('tool', 'function'):
            continue
        if m.get('name') == person or (not m.get('name') and m.get('role') == 'user'):
            if isinstance(m.get('content'), str):
                said.append(m['content'])
    return '\n'.join(said)


def _reuse_person_said(value, said):
    """Whether ``value`` stands in the person's own words ``said`` as a whole
    id, whatever the case: not as a piece of a longer word, number or
    hyphenated id (the first block of a uuid is not the uuid).

    A number is the same number however it was spaced: an id of digits
    (with spaces, dashes or dots between them) matches the same digits in
    the person's words, as whole groups of a number they typed, so "555
    1234" typed and '5551234' passed is the id they gave (review of
    a4afb2b15: no card went out).  Digits inside a hyphenated id (a uuid's
    block) are not a number of their own.  Numbers spoken as words ("five
    five five") are not read as digits."""
    value = str(value or '').strip().lower()
    if not value:
        return False
    if re.fullmatch(r'\d[\d\s.\-]*', value):
        digits = re.sub(r'\D', '', value)
        for run in re.finditer(r'(?<![0-9a-z_])(?<![0-9a-z]-)\d(?:[\s.\-]*\d)*'
                               r'(?![0-9a-z_])(?!-[0-9a-z])', str(said or '').lower()):
            groups = re.findall(r'\d+', run.group())
            if any(''.join(groups[i:j]) == digits
                   for i in range(len(groups)) for j in range(i + 1, len(groups) + 1)):
                return True
        return False
    return re.search(rf'(?<![0-9a-z_-]){re.escape(value)}(?![0-9a-z_-])',
                     str(said or '').lower()) is not None


def _reuse_join_on_record(user_id, prompt_id, creator) -> bool:
    """Whether ``creator``'s chat of this agent is one ``user_id`` already
    joined (a kept join, joined_chats) or asked to join (their pending join):
    an account the framework holds for this person, not one the model made
    up, so a joined parent coming back is not asked to say it again."""
    from core.flow_progress import pending_join
    creator = str(creator or '').strip()
    if not creator:
        return False
    if str((pending_join(user_id, prompt_id) or {}).get('creator') or '') == creator:
        return True
    return creator in [str(c) for c in joined_chats(user_id, prompt_id)]


#: What the join tool tells the model when no account the person named is in
#: hand: the two things the person may have meant, and the call for each.
_JOIN_NEEDS_THE_PERSONS_OWN_WORDS = (
    "If the person wants to join someone else's chat, ask them for that "
    "person's user id and pass it exactly as they give it. If they only "
    "named their own persona, they are starting their own chat: call "
    "update_persona with new=True, which needs no contact_number.")


def _reuse_role_reply(messages, turn_start, prompt_id):
    """The persona chat's reply to the person for this turn: the role
    assistant's own last words in it.  ``messages`` is the group's log and
    ``turn_start`` its length before the turn.

    A tool's result is a note to the model and is never the reply (owner:
    control text is not shown to the person).  The turn used to answer
    ``messages[-1]`` whatever it was: live 2026-11-22 14:17 the join tool's
    note, "There is no account user_id_placeholder on this computer ... never
    make one up", was read to a parent as the agent's answer, twice.  The
    group now gives the assistant a round after a tool's result, so the
    model reads the note and words its own question.  When it still spoke no
    words of its own (it called the tool again), the person is asked the one
    thing this chat is for, by the agent's own persona names; the note stays
    in the log for the model's next turn."""
    log = [m for m in (messages or ()) if isinstance(m, dict)]
    # The turn's own messages; a log shorter than its start reads its end.
    turn = log[max(int(turn_start or 0), 0):] or log[-1:]
    last = turn[-1] if turn else {}
    if not _reuse_is_tool_result(last) and _reuse_words_of(last):
        return _reuse_words_of(last)
    for m in reversed(turn):
        if m.get('name') == 'assistant' and _reuse_words_of(m):
            return _reuse_words_of(m)
    # No words of its own: TERMINATE alone, an empty answer, or only tool
    # calls (review of a4afb2b15: '' reached the person).  The person is
    # asked the question still open, never shown a note.
    current_app.logger.warning(
        f'[REUSE] the persona chat of agent {prompt_id} ended with no words from the '
        f'assistant; the person is asked the open question, the last message is not '
        f'shown: {str(last.get("content") or "")[:160]!r}')
    return _reuse_role_open_question(turn, prompt_id)


def _reuse_words_of(message):
    """The assistant's own words in a group message, with the TERMINATE the
    persona prompt asks for taken out: '' for a tool call, a tool's result,
    or no words."""
    if (not isinstance(message, dict) or message.get('tool_calls')
            or _reuse_is_tool_result(message)):
        return ''
    text = message.get('content')
    if not isinstance(text, str):
        return ''
    return re.sub(r'\bterminate\b[.!]?', '', text, flags=re.IGNORECASE).strip()


def _reuse_role_open_question(turn, prompt_id):
    """The question the persona chat still has for the person when the model
    spoke no words: after a join it could not make for one of the agent's
    personas (update_persona with new=False), whether they join someone's
    chat or start their own as that persona, which is what the join tool's
    note asks the model to find out; otherwise which persona they are.  In
    English, as the other replies this branch composes."""
    from core.flow_progress import persona_named
    personas = _reuse_agent_personas(prompt_id)
    calls = [((c or {}).get('function') or {}) for m in turn if isinstance(m, dict)
             for c in (m.get('tool_calls') or [])]
    persona_calls = [fn for fn in calls if fn.get('name') == 'update_persona']
    if persona_calls and personas:
        try:
            args = json.loads(persona_calls[-1].get('arguments') or '{}')
        except (TypeError, ValueError):
            args = {}
        named = persona_named(args.get('name'), personas) if isinstance(args, dict) else None
        if named and not args.get('new'):
            return (f"Do you want to join the chat of someone who already uses this "
                    f"agent, or start your own chat as {named}? To join, type their "
                    f"user id.")
    names = ', '.join(personas)
    return (f'Which of these are you: {names}?' if names
            else 'Which persona are you?')


def _reuse_role_turn_settled(messages, turn_start) -> bool:
    """Whether this turn of the persona chat saved the person's persona or
    made their join: update_persona answered 'terminate' (a refusal, a note
    or the model's own TERMINATE is not that)."""
    log = [m for m in (messages or ()) if isinstance(m, dict)]
    for m in log[max(int(turn_start or 0), 0):]:
        if not _reuse_is_tool_result(m):
            continue
        answers = [m.get('content')] + [
            r.get('content') for r in (m.get('tool_responses') or []) if isinstance(r, dict)]
        if any(str(a or '').strip().lower() == 'terminate' for a in answers):
            return True
    return False


def _reuse_is_tool_result(message):
    """Whether a group message is a tool's result (autogen files it with
    role 'tool' and its per-call entries under tool_responses; the older
    function style uses role 'function')."""
    return isinstance(message, dict) and (
        bool(message.get('tool_responses'))
        or message.get('role') in ('tool', 'function'))


def _reuse_join_by_tool(user_id, prompt_id, name, contact_number, said=None):
    """update_persona(new=False): ``user_id`` asks to join, as ``name``, the
    chat of the person ``contact_number`` names (a contact number the node
    mapped, else a user id).  Live 13 Nov 2026 12:30 IST on Claude Sonnet
    5.5: one persona turn called update_persona six times, inventing
    contact_number '1234567890'; approval asks went to that nonexistent
    account and the child was told he was waiting on its holder.  The next
    person's turn called it 19 times.  So the named account must be on this
    node before anyone is asked, and a join already asked for the same chat
    and persona is not asked again (the joiner's next turn re-asks a lost
    ask: _reuse_pending_join_turn).  A join the chat's owner already allowed
    and has not ended (the kept chat_join grant, joined_chats) is made again
    without asking them a second time (owner 2026-11-21: a kept consent is
    asked once), when the person comes back as a persona it was allowed
    for.  As another persona the chat's owner is asked again, by the same
    card (owner 2026-11-22: an approved join covers only the persona it was
    approved for); every persona they allowed stays covered.  What to tell
    the model.

    ``said``: the person's own words in this chat (the persona tool passes
    them, _reuse_persons_words).  An id that is not in them is not an account
    the person named: live 2026-11-22 14:17 a parent typed "Parent" and the
    model passed 'user_id_placeholder'.  It is refused before any lookup,
    with what the person may have meant and the call for each, so the model
    can ask the right question.  A chat this person already joined or asked
    to join is on record, so its id needs no saying again
    (_reuse_join_on_record).  Without ``said``, or with no words of the
    person in it, nothing is checked, as before."""
    from core.flow_progress import pending_join
    creator = temp_users.get(contact_number) or str(contact_number or '').strip()
    if said is not None and str(said).strip():
        named = str(contact_number or '').strip()
        if not named:
            return ('No account was named, so no one was asked and nothing was '
                    'changed. ' + _JOIN_NEEDS_THE_PERSONS_OWN_WORDS)
        if not _reuse_person_said(named, said) and not _reuse_join_on_record(
                user_id, prompt_id, creator):
            current_app.logger.info(
                f'[REUSE] {user_id} did not say {named!r} in the persona chat of agent '
                f'{prompt_id}: not an account they named; no one asked')
            return (f'{named!r} is not something the person said in this chat, so it '
                    f'is not an account they named: no one was asked and nothing was '
                    f'changed. ' + _JOIN_NEEDS_THE_PERSONS_OWN_WORDS)
    if not creator or creator == str(user_id):
        return 'Ask the person for the user id of the chat they want to join.'
    if not _reuse_account_on_node(creator):
        current_app.logger.info(f'[REUSE] {user_id} named no account on this node '
                                f'({creator}) to join for agent {prompt_id}; no one asked')
        return (f'There is no account {creator} on this computer, so no one was asked and '
                f'nothing was changed. Only if the person said they want to join someone '
                f"else's chat, ask them for that person's user id; never make one up.")
    if creator in joined_chats(user_id, prompt_id):
        if _reuse_join_covers(user_id, prompt_id, name, creator):
            current_app.logger.info(f'[REUSE] {user_id} already holds {creator}\'s leave to join '
                                    f'the chat of agent {prompt_id} as {name}; joined without '
                                    f'a new ask')
            return _reuse_join_chat(user_id, prompt_id, name, creator)
        allowed = ', '.join(joined_as(user_id, prompt_id, creator)) or 'no persona on record'
        current_app.logger.info(f'[REUSE] {user_id} holds {creator}\'s leave to join the chat '
                                f'of agent {prompt_id} ({allowed}), not as {name}; '
                                f'{creator}\'s side is asked')
    held = pending_join(user_id, prompt_id) or {}
    if str(held.get('creator')) == creator and str(held.get('persona')) == str(name):
        return (f'I have asked the account holder of {creator} to allow you to join as {name}. '
                f'Message me again once they have allowed it.')
    return _reuse_ask_to_join(user_id, prompt_id, name, creator)


def _reuse_pending_join_turn(user_id, prompt_id, later_turn=False):
    """At the start of a turn of someone whose join waits on the child's
    side: their answer completes the join (None: the turn goes on, now as a
    joined member), a refusal or a dismissal ends it, and while it is open
    the joiner is told so.  An ask this process no longer holds (a restart)
    is asked again.  None when no join is pending.

    ``later_turn``: this is not the turn that asked.  A person whose join
    to that chat already stands, and who asked to come back as another
    persona, is not held up by the open ask: None, and the turn goes on as
    the member they already are (review of 96cb6cdeb: every later turn
    answered "Still waiting" and the standing join was locked out)."""
    from core.event_attribution import person_for
    from core.flow_progress import clear_pending_join, pending_join
    from integrations.agent_engine import person_ask
    join = pending_join(user_id, prompt_id)
    if join is None:
        return None
    creator, name = join.get('creator'), join.get('persona')
    state = person_ask.ask_state(join['ask_id'], person_for(creator))
    status = state.get('status')
    if status == 'answered':
        answer = state.get('answer') or {}
        decision = str(answer.get('decision') or '').strip().lower()
        if not decision and str(answer.get('text') or '').strip():
            # Typed words, not a button (the desktop card's "Or type your
            # answer" box sends {text} alone).  Nothing here reads them as a
            # yes or as a no, so they are not a refusal: the join stays
            # pending and the card is put again (review of Nunba 12b62b19:
            # "yes, allow" was recorded as "did not allow you to join").
            return _reuse_ask_to_join(user_id, prompt_id, name, creator)
        if decision in _JOIN_YES:
            # A join that could not be made yet (the chat not started, or
            # not saved) says why and keeps the approval, so the next message
            # tries again without asking the child's side twice (review of
            # 2eb963781, R2).
            joined = _reuse_join_chat(user_id, prompt_id, name, creator)
            if joined != 'terminate':
                return joined
            clear_pending_join(user_id, prompt_id)
            # The turn that asked to join went to the persona group, and the
            # 2 h journey cache still says so: without this the joined
            # person's turns go back to that group, whose model can ask the
            # child's side again (R1).  Decided here, where the join lands.
            own = f'{user_id}_{prompt_id}'
            user_journey[own] = 'UseBot'
            role_agents.pop(own, None)
            return None
        clear_pending_join(user_id, prompt_id)
        return f'The account holder of {creator} did not allow you to join as {name}.'
    if status == 'dismissed':
        clear_pending_join(user_id, prompt_id)
        return f'The account holder of {creator} did not allow you to join as {name}.'
    if status == 'open':
        if later_turn and str(creator) in joined_chats(user_id, prompt_id):
            return None
        # Also the reply of the turn that just asked (9ac502a23), so it says
        # what to do next, as the ask itself does (review of 9ac502a23).
        return (f'Still waiting for the account holder of {creator} to allow you to join '
                f'as {name}. Message me again once they have allowed it.')
    return _reuse_ask_to_join(user_id, prompt_id, name, creator)


def _reuse_join_chat(user_id, prompt_id, name, contact_number):
    """``user_id`` joins, as persona ``name``, the chat of the person
    ``contact_number`` names: by that person's user id, or by a contact
    number the node mapped to one (temp_users, which nothing fills).  Called
    once the child's side approved (_reuse_pending_join_turn).  The creator
    must have this agent's chat: a live session, or a pick kept in
    core.flow_progress.  The joiner's own pick is kept there too, so it
    outlives the 2 h caches.  'terminate' on a join, else what to ask."""
    from core.flow_progress import persona_named, set_persona, stored_persona
    personas = _reuse_agent_personas(prompt_id)
    creator = temp_users.get(contact_number) or str(contact_number or '').strip()
    key = f'{creator}_{prompt_id}'
    if not creator or (key not in agents_session and not stored_persona(creator, prompt_id, personas)):
        return (f'Ask the person with user id or contact {contact_number} '
                f'to start this chat first')
    # The approval outlives this process and a revoke ends it
    # (core.persona_registry.joined_chats reads it back).  Kept first: on a
    # node with a consent store, a join it does not hold would be invisible
    # to every reader, so it is not made half-way (hartos-16).
    # The grant says which persona it is for: only one of the agent's own
    # (an agent with none keeps a plain join).
    if record_join(creator, prompt_id, user_id,
                   persona_named(name, personas)) is False:
        current_app.logger.warning(f'[REUSE] {user_id}\'s join to {creator}\'s chat of agent '
                                   f'{prompt_id} was allowed but could not be kept; not joined')
        return (f'The account holder of {creator} allowed you to join, but the join could not '
                f'be saved on this computer; nothing was changed. Message me again to try once more.')
    members = list(agents_session.get(key) or [])
    members.append({'agentInstanceID': f'com.hertzai.hevolve.chat.{prompt_id}.{user_id}',
                    'user_id': user_id, 'role': name, 'deviceID': 'something'})
    agents_session[key] = members
    own = f'{user_id}_{prompt_id}'
    roles = dict(agents_roles.get(own) or {})          # a first join has no entry yet
    roles[user_id] = name
    agents_roles[own] = roles
    joins = dict(chat_joinees.get(user_id) or {})      # keeps their joins to other agents
    joins[prompt_id] = creator
    chat_joinees[user_id] = joins
    try:
        set_persona(user_id, prompt_id, name, personas)
    except Exception as e:      # a full or read-only data dir: joined for this session only
        current_app.logger.warning(f'[REUSE] {user_id}\'s pick for agent {prompt_id} not kept: {e}')
    current_app.logger.info(f'[REUSE] {user_id} joined {creator}\'s chat of agent {prompt_id} as {name}')
    return 'terminate'


def clear_message_tracking(user_prompt, unique_message_key):
    """Clear message tracking for a specific request"""
    try:
        if (user_prompt in request_id_list_sent_intermediate and
                unique_message_key in request_id_list_sent_intermediate[user_prompt]):
            del request_id_list_sent_intermediate[user_prompt][unique_message_key]
    except Exception as e:
        pass


#: A send's mark while its outcome is not known yet, and once it stays
#: unknown (central's POST got no answer in time).  True once delivered.
_SEND_UNDER_WAY = 'under_way'
_SEND_UNCONFIRMED = 'unconfirmed'


def _settle_send_mark(user_prompt, unique_message_key, outcome):
    """Record how a send of these words ended, for a repeat of them in the
    same request: True delivered (a repeat is a delivery), None unknown (the
    mark stays, so it is never resent, and a repeat is not called delivered),
    False not sent (the mark goes, so the words may go out again)."""
    if outcome is False:
        clear_message_tracking(user_prompt, unique_message_key)
        return
    try:
        with message_tracking_lock:
            if (user_prompt in request_id_list_sent_intermediate and unique_message_key
                    in request_id_list_sent_intermediate[user_prompt]):
                request_id_list_sent_intermediate[user_prompt][unique_message_key] = (
                    True if outcome else _SEND_UNCONFIRMED)
    except Exception as e:
        _ctx_safe_log('warning', f"send mark not settled: {e!r}")


def _clear_delivered_send_mark(user_prompt, unique_message_key):
    """The send's timed clear: forget a DELIVERED mark, so the same words may
    go out again later in the request.  A send still under way keeps its
    mark (its own finally settles it), and an unconfirmed one keeps it too
    (it may have arrived; never resent).  rv_7116's review of 7116cd7db: the
    clear fired at 50 s while central's POST (up to 120 s) was still out, so
    the resend posted a second copy, and a failing send's finally could then
    drop a later send's mark."""
    try:
        with message_tracking_lock:
            if user_prompt in request_id_list_sent_intermediate:
                marks = request_id_list_sent_intermediate[user_prompt]
                if marks.get(unique_message_key) is True:
                    del marks[unique_message_key]
    except Exception as e:
        _ctx_safe_log('warning', f"send mark not cleared: {e!r}")


def _schedule_delivered_mark_clear(user_prompt, unique_message_key,
                                   original_request_id, message_hash, delay):
    """Schedule the timed clear of a DELIVERED send's mark, ``delay`` seconds
    from now.  Called once the send is confirmed delivered, so the window
    starts at delivery: scheduled when the send started, the clear of a send
    confirmed after it had fired never ran, and a later re-ask of the same
    words was answered 'already sent' and never posted (rv_e120's review of
    e120872ff, finding 1).  The job id names the message, so two messages
    sent in the same second each get their own clear (nit 2).  A late clear
    still runs: the module scheduler is built with
    core.constants.SCHEDULER_JOB_DEFAULTS (rv_0684's review, finding 3)."""
    job_id = f"clear_tracking_{user_prompt}_{original_request_id}_{message_hash}"
    try:
        if scheduler.get_job(job_id) is None:
            scheduler.add_job(
                _clear_delivered_send_mark,
                'date',
                run_date=datetime.fromtimestamp(time.time() + delay),
                id=job_id,
                args=[user_prompt, unique_message_key],
                replace_existing=True)
    except Exception as e:
        _ctx_safe_log('error', f"Error scheduling tracking reset: {e}")


def response_format_template() -> str:
    """The reply shape every prompt shows the agent -- ONE source.

    Interpolated as ``@user {response_format}`` at six sites in this module,
    so the agent is told the same shape wherever it is told it.

    ``media`` is the owner's 2026-10-25 order that an agent be able to SHOW
    the person a file, not only describe it.  It is OPTIONAL, and the
    instruction beside it is the one that matters: only a url a TOOL handed
    back.  A url the model writes itself is dropped by helper
    .media_items_for before anyone sees it (measured need: at request_id
    t1-retrieval-102136 an agent answered out of a book that exists in no
    row of pdf_files), so the agent is told that rather than left to
    discover it as a silent failure.
    """
    return (
        '{"message2userfinal": "Your message here", '
        '"%s": [{"type": "image|video|html", "url": "/uploads/..."}]}'
        ' %s is optional; use only a /uploads path from a tool result,'
        ' others are dropped.'
        % (MEDIA_REPLY_KEY, MEDIA_REPLY_KEY)
    )


def _carry_reply_media(user_id, json_obj, prompt_id, request_id):
    """Put the media an agent named on its answer into her outbox.

    The reply needs no new field: _chat_reply already takes this turn's
    outbox with chat_attachments.take_outbound and puts it on the reply as
    ``media`` (hart_intelligence_entry.py:9024).  So landing the files here
    IS delivering them, on the path a reel has used since reel_studio.

    Added because 19836e605 offered ``media`` at six prompt sites and only
    ONE reader honoured it.  get_agent_response returned message2userfinal
    alone, so the MAIN /chat answer -- a book page being exactly the case --
    dropped every item, with media_items_for called zero times.

    Never the reason an answer fails: a raise here would cost the person
    their words for the sake of a picture.
    """
    try:
        refs = (json_obj or {}).get(MEDIA_REPLY_KEY)
        if not refs:
            return []
        from hartos.helper import media_items_for
        return media_items_for(user_id, refs, prompt_id=prompt_id,
                               request_id=request_id)
    except Exception as e:
        _ctx_safe_log('warning', f"reply media skipped: {e}")
        return []


# The greeting a REUSE session's prompt carries (its "Opening:" line, which
# core.agent_personality.spoken_greeting writes), recorded where the session's
# agents are built (create_agents_for_user), and whether the agent has already
# said something to the person in this session.  A TTLCache like the agents.
_reuse_greeting = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_greeting')


def _reuse_remember_greeting(user_prompt, personality):
    """Record the greeting the session's prompt opens with: the "Opening:"
    line build_personality_prompt writes for ``personality``, from the one
    source, spoken_greeting.  A rebuild of the session's agents keeps whether
    it was already said."""
    try:
        from core.agent_personality import spoken_greeting
        _reuse_greeting[user_prompt] = {
            'greeting': spoken_greeting(personality),
            'said': bool((_reuse_greeting.get(user_prompt) or {}).get('said'))}
    except Exception as err:
        _ctx_safe_log('warning', f"greeting not recorded for {user_prompt}: "
                                 f"{err!r}; later messages keep it as written")


def _reuse_greet_once(user_prompt, text, turn=None):
    """``text`` without the session's greeting at its start when the agent
    has already said something to the person in this session; else ``text``.

    The prompt gives the greeting as the opening, and the local 4B opens
    later messages with it too.  Live 2026-11-13 on build 75: the tutor
    (agent 54) began its 3rd and 4th replies (18:59:16, 19:01:04) and the
    singing agent (1793373034536) its 2nd and 3rd turns' sends (18:50:07,
    18:52:00) with "Hey there! I'm <name>, and I'm genuinely excited to work
    with you on this."  So a repeat is dropped here, not left to the model.
    Only the exact greeting, only at the start, only where it ends a word,
    and never down to nothing: a message that is only the greeting stays (an
    empty reply is a failed turn, #797).

    A turn's reply (``turn``: its request id) that is word for word the send
    which first said something in the session, in that send's own turn and
    with nothing said after it, is that same message, and stays as it was
    sent (_reuse_spoke).  Live
    2026-12-02 23:01 (Einstein) and 23:29 (story agent 359): the send kept
    its greeting, the turn's reply was the send's own text, and it lost the
    greeting here, so the person heard and read the rest of it twice."""
    try:
        record = _reuse_greeting.get(user_prompt)
        if not isinstance(text, str) or not isinstance(record, dict):
            return text
        greeting = str(record.get('greeting') or '').strip()
        if not record.get('said') or not greeting:
            return text
        if turn is not None and record.get('said_by') == (str(turn), text):
            return text
        body = text.lstrip()
        if not body.startswith(greeting):
            return text
        rest = body[len(greeting):]

        # A letter, digit or combining mark (a Tamil vowel sign or virama
        # is one): a word goes on across it.
        def _in_a_word(ch):
            import unicodedata
            return (ch.isalnum() or ch == '_'
                    or unicodedata.category(ch).startswith('M'))
        # Review of 0da57d374, nit (b): a greeting 'Hi' turned 'History is
        # fun today.' into 'story is fun today.'.
        if rest and _in_a_word(greeting[-1]) and _in_a_word(rest[0]):
            return text
        return rest.lstrip() or text
    except Exception:
        return text


def _reuse_spoke(user_prompt, said_by=None):
    """The agent has said something to the person in this session: a send
    that reached them, or a turn's reply.  ``said_by``: a send's (turn,
    text), kept when it is the first thing said and only until something
    else is said (_reuse_greet_once): then it is an older message (rv_6c99
    F1 and F2)."""
    try:
        record = _reuse_greeting.get(user_prompt)
        if isinstance(record, dict):
            if said_by is not None and not record.get('said'):
                record['said_by'] = said_by
            else:
                record.pop('said_by', None)
            record['said'] = True
    except Exception as e:
        logger.warning("session %s: said-mark not recorded, its greeting may repeat: %s",
                       user_prompt, e)


def send_message_to_user1(user_id, response, inp, prompt_id, reset_tracking_delay=50,
                          media_refs=None):
    """
    Send message to user with improved tracking of sent messages

    ``media_refs``: what the agent wrote beside its message2userfinal --
    ``[{'type': 'image'|'video'|'html', 'url': '/uploads/...'}]`` -- for the
    owner's 2026-10-25 order that an agent be able to show the person an
    image, a video or a page, not only tell them about it.  helper
    .media_items_for turns each reference into an item the file store has
    vouched for, DROPPING any url with no real file behind it, and
    publish_agent_message already carries them.  None or [] publishes
    exactly the message this sent before.
    """
    user_prompt = f'{user_id}_{prompt_id}'
    # Filed under the turn this thread serves (crossbar_publish
    # .send_request_id): the session's newest turn filed an older
    # overlapping turn's sends under a turn they were not part of (#183).
    from core.peer_link.crossbar_publish import send_request_id
    intermediate_request_id = send_request_id(
        request_id_list.get(user_prompt, str(uuid.uuid4())))
    original_request_id = intermediate_request_id.partition('-intermediate')[0]
    # Process response to ensure it's a string
    if not isinstance(response, str):
        if isinstance(response, dict):
            if 'content' in response:
                response = response['content']
            else:
                response = str(response)
        else:
            response = str(response)
    # Text for the user: an elided-text pointer a model copied into its
    # message never reaches them, on either branch below (owner ruling
    # 2026-09-27; review of d99b1aa88: the central POST sent it).
    from core.llm_outbound_logger import strip_elided_pointers
    response = strip_elided_pointers(response)
    # The greeting once per session, not again in a later send.
    response = _reuse_greet_once(user_prompt, response)

    message_hash = get_message_hash(response, original_request_id)
    unique_message_key = f"{original_request_id}_{message_hash}"

    # Check and mark in one step under the lock: two overlapping sends of the
    # same words both passed a check made outside it.  The mark holds the
    # send's outcome so far (_settle_send_mark), and a repeat is a delivery
    # only once the first send is confirmed delivered.  rv_c96a's review of
    # c96aec1b0, finding 1: a repeat while the first was under way, after it
    # failed, or after it raised read as delivered with nothing delivered.
    with message_tracking_lock:
        if user_prompt not in request_id_list_sent_intermediate:
            request_id_list_sent_intermediate[user_prompt] = {}
        _marks = request_id_list_sent_intermediate[user_prompt]
        earlier = _marks.get(unique_message_key)
        if earlier is None:
            _marks[unique_message_key] = _SEND_UNDER_WAY
    if earlier is True:
        # The person has these words: a delivery (lifecycle_hooks.send_delivered).
        return (f'{SEND_REPEAT_DELIVERED_PREFIX} with request_id: '
                f'{original_request_id}')
    if earlier is not None:
        return (f'{SEND_UNCONFIRMED_REPLY}: a send of these same words in this '
                f'request is still under way or may have arrived, so they were '
                f'not sent again; do not send them again')

    sent = f'{SEND_DELIVERED_PREFIX} with request_id: {original_request_id}'
    # Settled in the finally: a send that raised (media_items_for, the
    # publisher, the POST) sent nothing, so its mark goes.
    outcome = False
    try:
        # On the desktop the user's chat is the local topic; the cloud host
        # below is unreachable there (Nunba gui_app.log 2026-09-26: WinError
        # 10061, the agent's question never arrived).  One publisher for
        # CREATE and REUSE: core.peer_link.crossbar_publish.publish_agent_message.
        if is_bundled():
            from core.peer_link.crossbar_publish import publish_agent_message
            from hartos.helper import media_items_for
            media = media_items_for(user_id, media_refs, prompt_id=prompt_id,
                                    request_id=intermediate_request_id)
            if publish_agent_message(text=response, user_id=user_id,
                                     request_id=intermediate_request_id,
                                     prompt_id=prompt_id, inp=inp, media=media):
                outcome = True
                _ctx_safe_log(
                    'info',
                    f'Message published locally with request_id: {intermediate_request_id}')
                _reuse_spoke(user_prompt, (original_request_id, response))
                # This turn reached the person, so it is answered: it cannot
                # also end unsaid (helper_fun.choose_silence).
                helper_fun.words_reached_the_person()
                return sent
            _ctx_safe_log(
                'error',
                f'Local publish to user failed for request_id: {intermediate_request_id}')
            # Not published, so the same text may be sent again this turn.
            return f'Failed to send message to user with request_id: {original_request_id}'

        # Standalone central HARTOS: the chatbot_pipeline backend, through the
        # one send CREATE's copy uses too (sent once, delivered only on a 2xx).
        from hartos.helper import post_agent_message
        delivered, why = post_agent_message(
            {'user_id': user_id, 'message': response, 'inp': inp,
             'request_id': intermediate_request_id, 'Agent_status': 'Reuse Mode'})

        # Tool and scheduler threads call this with no Flask app context, so
        # its logs go through _ctx_safe_log.  With current_app.logger the
        # success log below raised after the POST, the except branch raised
        # again, and the caller was told a message it had sent had failed:
        # central 2026-09-14, 33 of 34 "Working outside of application
        # context" errors.
        if not delivered:
            # False: it did not arrive, so a resend of the same text must go
            # out and the mark goes (review of f1d599dd9: a 500, then a
            # resend answered "already sent").  None (no answer in time): it
            # may have arrived and post_agent_message says not to resend, so
            # the mark stays, unconfirmed: a repeat is neither resent nor
            # called delivered.
            outcome = False if delivered is False else None
            _ctx_safe_log('error', f"Error sending message to user: {why}")
            return (f'Failed to send message to user with request_id: '
                    f'{original_request_id}: {why}')
        outcome = True
        _ctx_safe_log(
            'info',
            f'Message sent with request_id: {intermediate_request_id}, tracking will reset in {reset_tracking_delay}s')
        _reuse_spoke(user_prompt, (original_request_id, response))
        helper_fun.words_reached_the_person()
        return sent
    finally:
        _settle_send_mark(user_prompt, unique_message_key, outcome)
        if outcome is True:
            _schedule_delivered_mark_clear(user_prompt, unique_message_key,
                                           original_request_id, message_hash,
                                           reset_tracking_delay)


def _reuse_speaker_says_to_user(user_id, message, prompt_id, inp=''):
    """Send a group member's mid-round message2userfinal to the user, but
    only when it IS something the user can read.

    The three speaker selectors (state_transition and the timer and visual
    groups' state_transition1/2) see every message and used to send any
    message2userfinal they found.  That included the StatusVerifier's own
    verdict carrying the key and an unfilled '<your answer here>' template,
    which on the desktop land in the user's chat (review of 31ea54045).
    The question "is this for the user?" already has one answer,
    _reuse_message_is_user_answer; this asks it first.  Returns whether it
    sent.  Also the one door for the scheduled (time_based_execution) and
    visual (visual_based_execution) runs' results, which have no /chat
    reply; ``inp`` is the task they ran."""
    if not _reuse_message_is_user_answer(message):
        _ctx_safe_log(
            'info',
            f"not sending a message2userfinal from "
            f"{(message or {}).get('name') or '?'}: not an answer for the user")
        return False
    json_obj = retrieve_json((message or {}).get('content') or '')
    if not isinstance(json_obj, dict) or 'message2userfinal' not in json_obj:
        return False
    send_message_to_user1(user_id, json_obj['message2userfinal'], inp, prompt_id,
                          media_refs=json_obj.get(MEDIA_REPLY_KEY))
    return True


def _coerce_instruction_text(value) -> str:
    """Normalize a tool 'instructions' argument to plain text.

    Qwen sometimes nests tool args (#653 family): live 2026-09-01
    15:14:35 the hive-training agent passed a dict and
    execute_windows_or_android_command crashed on .lower() before the
    VLM loop could start.  A dict keeps its natural text field when one
    exists; anything else stringifies rather than raising.

    A list is one text of lines, each item read by this same rule.  CREATE
    writes a recipe step's ``steps`` as a list as often as a string (agent
    15004929489's action 2 is three sentences in a list), and the REUSE and
    CREATE command tools read it with ``.strip()``: every reuse of that step
    raised AttributeError before the VLM started (live 2026-11-21 09:18:25
    and 13:31:21).  A list argument used to arrive as its repr.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ('instructions', 'command', 'task', 'text'):
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return inner
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        lines = (_coerce_instruction_text(item).strip()
                 for item in value if item is not None)
        return '\n'.join(line for line in lines if line)
    return str(value)


def execute_python_file(task_description: str, user_id: int, prompt_id: int, action_entry_point: int = 0):
    """The APScheduler job for a scheduled REUSE action: run it via /time_agent.

    The job's outcome is the run's outcome, so APScheduler's "executed
    successfully" / "raised an exception" line says what the run did.  The
    route answers only once the whole time-agent group chat has finished, so
    the job waits for that answer and reads it.

    Measured by the 2026-09-26 sweep of the desktop logs (a '* * * * *' job,
    186 runs on 2026-09-25): the POST carried no timeout and inherited core.http_pool.DEFAULT_TIMEOUT's
    15 s read, so 21 runs raised ReadTimeout while the server went on to
    finish the chat; and the response was never read, so the one run that
    crashed (500 at 14:27:05,431) was logged 33 ms later as "executed
    successfully".  LLM_COMPLETION_TIMEOUT is http_pool's budget for a call
    that waits on local generation.  A run that outlasts its read still
    reports as failed while the server finishes it.

    Guarded by tests/unit/test_scheduled_job_reports_its_run.py.

    The POST carries the node's own credential for the job's person
    (dispatch._internal_auth_headers, role 'user'): /time_agent runs as the
    account a credential proves (#125), and central's gate answered the
    bare POST 401, so the run never happened there.
    """
    from integrations.agent_engine.dispatch import _internal_auth_headers
    headers = {'Content-Type': 'application/json',
               **(_internal_auth_headers(user_id=str(user_id), role='user') or {})}
    # get_local_backend_url(), not get_port("backend"): a bundled desktop serves
    # HARTOS in-process on :5000 and never binds :6777 (core/port_registry.py).
    url = f'{get_local_backend_url()}/time_agent'
    data = json.dumps({'task_description': task_description, 'user_id': user_id, 'prompt_id': prompt_id,
                       'action_entry_point': action_entry_point, 'request_from': 'Reuse'})
    res = pooled_post(url, data=data, headers=headers,
                      timeout=LLM_COMPLETION_TIMEOUT)
    if not 200 <= res.status_code < 300:
        # Raised, so APScheduler records the job as failed and logs why.
        raise RuntimeError(
            f'/time_agent answered HTTP {res.status_code} for the scheduled '
            f'run of {user_id}_{prompt_id}: {res.text[:300]}')
    return 'done'


# A failed action-details poll pauses that URL for a while instead of failing
# again 2s later.  Live 2026-10-04 (central, bridge-network container whose
# config.json named localhost:6006): 2,544 "Error getting user action details"
# in 29 min, one per job run, ~80/min, for an endpoint that was never going to
# answer.  One ERROR line per pause is the whole signal an operator needs.
_VISUAL_POLL_PAUSE_S = 300
_visual_poll_paused_until: dict = {}

# One visual turn at a time per person and agent: (str(user_id),
# str(prompt_id)) -> time.monotonic() when visual_based_execution began it,
# removed when it ends.  The turn runs inside the /visual_agent request, so a
# poll whose POST stopped waiting (it waited 15 s) used to post again on the
# next 2 s tick while the first turn still ran (review of 25758b0f7).  Older
# than the turn budget, a mark is ignored, so a turn that never ended does
# not stop the poll for good.
_VISUAL_TURN_MAX_S = 300
_visual_turn_running: dict = {}
# The check and the mark are one step (review of 06f4aaea9, S1b): the
# visual_poll_ and visual_task_ jobs of one person and agent fire together,
# and both POSTs found no mark and started a turn each.
_visual_turn_lock = threading.Lock()


def _visual_turn_is_running(user_id, prompt_id) -> bool:
    started = _visual_turn_running.get((str(user_id), str(prompt_id)))
    return started is not None and time.monotonic() - started < _VISUAL_TURN_MAX_S


# The three functions below are the only code that writes _visual_turn_running
# or reads it for the camera (set, clear, read).  It holds two kinds of mark:
#   - a visual turn, key (user, agent): one at a time, as above;
#   - a camera-tool call waiting for a frame, key (user, agent, <its own
#     token>): any number at once, so a call never stops a visual turn from
#     starting and two calls never clear each other's mark (review of
#     1fef56008: the call wrote the turn's key, the scheduled run that arrived
#     meanwhile was refused and lost, and the first of two calls to end
#     cleared the only mark).
class _CaptionReader(float):
    """The mark of a visual turn that reads the captions already there and
    does not keep the camera on: one the 2 s poll started.  The poll runs for
    every session and is no need of the camera; counted, its turn turned the
    camera on, the camera wrote new captions, and the poll started the next
    turn on them, for good (review of 1fef56008)."""


def _visual_mark_set(user_id, prompt_id, camera_call=False, holds_camera=True):
    """Mark a visual turn (or, ``camera_call``, one camera-tool call) of this
    person and agent as running.  Returns (key, mark) for _visual_mark_clear;
    None when it is a visual turn and one already runs."""
    key = (str(user_id), str(prompt_id))
    with _visual_turn_lock:
        if camera_call:
            key += (object(),)
        elif _visual_turn_is_running(user_id, prompt_id):
            return None
        now = time.monotonic()
        mark = now if holds_camera else _CaptionReader(now)
        _visual_turn_running[key] = mark
    return key, mark


def _visual_mark_clear(held):
    """Clear the mark _visual_mark_set returned, and only that one."""
    key, mark = held
    with _visual_turn_lock:
        # 'is': the mark this turn wrote, not an equal clock reading
        # (Windows' monotonic clock moves in 15.6 ms steps).
        if _visual_turn_running.get(key) is mark:
            del _visual_turn_running[key]


def camera_held_for(user_id) -> bool:
    """True while a visual turn that holds the camera, or a camera-tool call,
    of this person runs: what core.agent_tools.camera_wanted reads.  A mark
    older than the turn budget is ignored, as for the poll."""
    uid = str(user_id)
    with _visual_turn_lock:
        marks = list(_visual_turn_running.items())
    now = time.monotonic()
    return any(key[0] == uid and not isinstance(began, _CaptionReader)
               and now - began < _VISUAL_TURN_MAX_S for key, began in marks)


@contextlib.contextmanager
def camera_call_waits(user_id, prompt_id):
    """For the block, a camera-tool call of this person and agent waits for a
    frame: the camera is held for them (camera_held_for), whatever visual
    turn or other call runs beside it."""
    held = _visual_mark_set(user_id, prompt_id, camera_call=True)
    try:
        yield
    finally:
        _visual_mark_clear(held)


def call_visual_task(task_description: str, user_id: int, prompt_id: int,
                     holds_camera: bool = True):
    # NOTE on logging: this function runs inside the APScheduler
    # BackgroundScheduler thread (created at line 174), which has NO Flask
    # application context.  Using `current_app.logger` from this thread
    # raises `RuntimeError: Working outside of application context.`
    # (Werkzeug's LocalProxy resolution).  Live evidence 2026-05-15: the
    # outer except below caught a backend connectivity failure, then the
    # logger call itself re-raised the LocalProxy error.  Use the
    # module-level `logger` (logging.getLogger(__name__)) — it works in
    # any thread regardless of Flask context.
    # Guard: ACTION_API is '' when not set in config.json (config.get
    # default).  This job runs on a 2s IntervalTrigger, so with an empty
    # ACTION_API the action-details GET below builds a bare
    # f"{ACTION_API}?user_id=..." == "?user_id=..." (no scheme/host) →
    # pooled_request raises "Invalid URL" EVERY 2s, forever — spamming the
    # log (~30 errs/min, live 2026-05-31) and burning CPU that feeds the
    # box-busy → governor-throttle which starves the flywheel.  The visual
    # task cannot work without the action API, so skip cheaply.
    if not ACTION_API:
        return None
    # A visual turn for this person and agent is still running: nothing to
    # post, and nothing to log every 2 s.
    if _visual_turn_is_running(user_id, prompt_id):
        return None

    from integrations.agent_engine.dispatch import _internal_auth_headers
    headers = {'Content-Type': 'application/json',  # credential: see execute_python_file
               **(_internal_auth_headers(user_id=str(user_id), role='user') or {})}
    url = f'{get_local_backend_url()}/visual_agent'  # see execute_python_file

    # Get current time in UTC for comparison
    now_utc = datetime.utcnow()

    # Get user action data to check for Video Reasoning entries
    action_url = f"{ACTION_API}?user_id={user_id}"
    if time.monotonic() < _visual_poll_paused_until.get(action_url, 0.0):
        return None
    try:
        payload = {}
        headers_api = {}

        response = pooled_request("GET", action_url, headers=headers_api, data=payload)

        if response.status_code == 200:
            api_data = response.json()

            # Filter for Video Reasoning entries within last 5 minutes
            recent_video_reasoning_entries = []
            for obj in api_data:
                if obj.get("zeroshot_label") == 'Video Reasoning':
                    try:
                        # Parse the created_date (a bare stamp is UTC, as
                        # before).  Nunba writes '...146774+00:00', which
                        # strptime refused, so no desktop caption ever
                        # counted and the visual task never ran (review of
                        # 3622c8310): a stamp naming its zone is read in it.
                        from core.user_context import parse_date as _parse_stamp
                        created_date = _parse_stamp(obj["created_date"])
                        if created_date.tzinfo is not None:
                            created_date = created_date.astimezone(pytz.utc).replace(tzinfo=None)

                        # Check if within last 5 minutes.  No line per
                        # caption: a desktop keeps hundreds of them and this
                        # runs every 2 s (review of 25758b0f7: 500 old rows
                        # gave 502 INFO lines a poll); the dispatch line
                        # below says how many were recent.
                        time_diff = now_utc - created_date
                        if time_diff <= timedelta(minutes=5):
                            recent_video_reasoning_entries.append(obj)
                    except (ValueError, KeyError) as e:
                        logger.warning(f"Error parsing date for entry {obj.get('action_id')}: {e}")
                        continue

            # Execute visual task if at least one recent Video Reasoning entry is found
            if recent_video_reasoning_entries:
                logger.info(
                    f"Found {len(recent_video_reasoning_entries)} recent Video Reasoning entries (within last 5 minutes) - executing visual task")

                data_to_send = json.dumps({
                    'task_description': task_description,
                    'user_id': user_id,
                    'prompt_id': prompt_id,
                    'request_from': 'Reuse',
                    # False from the 2 s poll: its turn reads the captions
                    # and keeps no camera on (_CaptionReader).
                    'holds_camera': holds_camera,
                })

                # The visual turn runs inside this request and marks itself
                # running (_visual_turn_running), so a POST that stops waiting
                # before the turn ends no longer leads the next tick to start a
                # second one; that read timeout is a turn still running, not a
                # failure (review of 25758b0f7).
                import requests as _requests
                try:
                    res = pooled_post(url, data=data_to_send, headers=headers)
                    logger.info(f"Visual agent response: {res.status_code}")
                    return 'done'
                except _requests.exceptions.ReadTimeout:
                    # Started only if the server's turn marked itself
                    # running: a server that never began the turn timed out
                    # too (review of 06f4aaea9, S1a).
                    if _visual_turn_is_running(user_id, prompt_id):
                        logger.info("Visual task started; it runs on in the server")
                        return 'done'
                    logger.error(f"Visual agent did not answer in time and no visual "
                                 f"turn is running for {user_id}_{prompt_id}")
                    return 'error'
                except Exception as e:
                    logger.error(f"Failed to call visual agent: {e}")
                    return 'error'
            else:
                # Every 2 s on every desktop with the camera off: not INFO.
                logger.debug(
                    "No recent Video Reasoning entries found (within last 5 minutes) - skipping visual task")
                return None

        else:
            _visual_poll_paused_until[action_url] = time.monotonic() + _VISUAL_POLL_PAUSE_S
            logger.error(f"Failed to get user actions: {response.status_code}; "
                         f"this poll pauses for {_VISUAL_POLL_PAUSE_S}s")
            return 'error'

    except Exception as e:
        _visual_poll_paused_until[action_url] = time.monotonic() + _VISUAL_POLL_PAUSE_S
        logger.error(f"Error getting user action details: {e}; "
                     f"this poll pauses for {_VISUAL_POLL_PAUSE_S}s")
        return 'error'


def time_based_execution(task_description: str, user_id: int, prompt_id: int, action_entry_point: int):
    current_app.logger.info(f'INSIDE TIME_BASED_EXECUTION with action_entry_point"{action_entry_point}')
    user_prompt = f'{user_id}_{prompt_id}'
    if user_prompt not in user_agents:
        current_app.logger.info('user_id is not present')
    else:
        # TODO use action_entry_point to give actions via chatinstructor by changing currnt action
        assistant, user_proxy, group_chat, manager, helper, multi_role_agent, time_agent, time_user, group_chat_1, manager_1, chat_instructor, visual_agent_group = user_agents[user_prompt]
        # author, assistant_agent, executor, group_chat, manager, chat_instructor,agents_object = user_agents[user_id]
        current_time = datetime.now()
        text = f'This is the time now {current_time}\n you must perform this task {task_description}'
        # The time group's run is a turn of that group: seen by a chat turn,
        # which then never switches its model mid-run, and on its own model,
        # not the one an expert turn built the session on (#172).
        with helper_fun.group_turn((group_chat_1, manager_1), config_list,
                                   user_prompt, 'reuse-time') as runs:
            if not runs:
                from core.agent_tools import held_for_another_turn_reply
                return held_for_another_turn_reply()
            result = time_user.initiate_chat(manager_1, message=text, speaker_selection={"speaker": "assistant"},
                                             clear_history=False)
        # The tail of the group this run happened in: manager_1's
        # group_chat_1.  It read group_chat, the MAIN conversation, so a
        # scheduled task could deliver the main chat's last message as its
        # own result (review of d8fe536b2, F1b).  Brought up to date first
        # through the one #725 sync, as the main loop does for its group.
        _reuse_sync_group_log(group_chat_1, manager_1)
        if not group_chat_1.messages:
            return 'done'
        last_message = group_chat_1.messages[-1]
        if last_message['content'] == 'TERMINATE' and len(group_chat_1.messages) > 1:
            last_message = group_chat_1.messages[-2]
        # Sent only when it is something the user can read: not the
        # verifier's verdict, not an unfilled template (F1).  The regex
        # fallback that sat here ran only if retrieve_json raised, which it
        # does not for a str.
        if 'message2userfinal' in str(last_message.get('content') or '').lower():
            _reuse_speaker_says_to_user(user_id, last_message, prompt_id,
                                        inp=task_description)
        return 'done'
    return 'done'

import hashlib
def get_message_hash(content, request_id):
    """
    Generate a hash for the message content + request_id to track unique messages
    This prevents conflicts across different requests
    """
    # Combine message content with request_id for unique hash
    hash_input = f"{request_id}:{content}"
    return hashlib.md5(hash_input.encode()).hexdigest()[:10]

def get_action_user_details(user_id):
    """Thin delegate to the canonical ``core.user_context`` resolver.

    The reuse_recipe flow runs during PRODUCTION chat where the prompt
    needs the full rich output (deduplicated actions, 5-min visual
    context window, 2-min screen context window, current-time hint).
    ``mode='reuse'`` selects the rich formatter inside the canonical
    resolver. Three inline copies of this function previously drifted
    across hart_intelligence_entry, create_recipe, and reuse_recipe —
    consolidation into ``core.user_context.get_user_context`` gives
    one source of truth plus TTL cache + 1.5s hot-path budget for
    free. See the 2026-04-11 "hi took 33.8s" post-mortem for the
    motivation. No Python-side classification of the user's message
    — the draft 0.8B model owns that responsibility.
    """
    from core.user_context import get_user_context
    return get_user_context(user_id=user_id, mode='reuse')


def visual_based_execution(task_description: str, user_id: int, prompt_id: int,
                           holds_camera: bool = True):
    """One visual turn for a person and agent, marked running while it runs
    so the 2 s camera poll (call_visual_task) starts no second one.  A turn
    that finds another one running does not start, and a turn clears only
    its own mark (review of 06f4aaea9, S1b: the second turn's end cleared
    the first one's mark while it still ran).  ``holds_camera`` False is the
    poll's turn: it reads the captions and keeps no camera on."""
    held = _visual_mark_set(user_id, prompt_id, holds_camera=holds_camera)
    if held is None:
        logger.info(f"A visual turn for {user_id}_{prompt_id} is already "
                    f"running; this one is not started")
        return 'A visual turn for this agent is already running.'
    try:
        return _run_visual_turn(task_description, user_id, prompt_id)
    finally:
        _visual_mark_clear(held)


def _run_visual_turn(task_description: str, user_id: int, prompt_id: int):
    current_app.logger.info(f'INSIDE Visual_BASED_EXECUTION')
    user_prompt = f'{user_id}_{prompt_id}'

    frame = get_frame(str(user_id))
    minutes = 5
    actions = helper_fun.get_visual_context(user_id, minutes)
    if frame is None or actions is None:
        current_app.logger.info("Camera is OFF or no frame found — skipping visual agent.")
        return

    if user_prompt not in user_agents:
        current_app.logger.info('user_id is not present in user_agents.')
    else:
        assistant, user_proxy, group_chat, manager, helper, multi_role_agent, time_agent, time_user, group_chat_1, manager_1, chat_instructor, visual_agent_group = \
        user_agents[user_prompt]

        # Log the current time
        current_time = datetime.now()

        # Prepare the task message
        text = f'''This is the time now {current_time}
            You are an assistant in a visual execution system. Perform the requested action based on the task context.
            Note: Visual input is available because the user's camera is ON.
            <Last_{minutes}_Minutes_Visual_Context_End>: {actions}
            If the user needs to be informed (e.g., task completed, input needed, error), respond in this exact JSON format:
            {response_format_template()}
            Only send this if you have something meaningful to say.
            Do not interrupt the user unless they have asked for a response or the task cannot proceed without their input.
            You must now perform this task: {task_description}'''

        # Proceed with sending the message to the visual agent group
        manager = visual_agent_group['manager_2']
        user = visual_agent_group['visual_user']
        chat = visual_agent_group['group_chat_2']

        # The visual group's run is a turn of that group, on its own model,
        # not the one an expert turn built the session on (#172).
        with helper_fun.group_turn(visual_agent_group, config_list,
                                   user_prompt, 'reuse-visual') as runs:
            if not runs:
                from core.agent_tools import held_for_another_turn_reply
                return held_for_another_turn_reply()
            result = user.initiate_chat(manager, message=text, speaker_selection={"speaker": "assistant"},
                                        clear_history=False)

        last_message = chat.messages[-1]
        if last_message['content'] == 'TERMINATE':
            if len(chat.messages) > 1:
                last_message = chat.messages[-2]
            if 'message2userfinal' in last_message['content'].lower():
                try:
                    # Only what the user can read (review of d8fe536b2, F1).
                    _reuse_speaker_says_to_user(user_id, last_message, prompt_id,
                                                inp=task_description)
                except Exception as e:
                    current_app.logger.error(f"Error processing visual agent response: {e}")

        # Optionally, you can send a response to the receiver agent or further process the message.
        # send_message_to_user1(user_id, last_message, task_description, prompt_id)

    return 'done'


def get_frame(user_id):
    """Delegate to helper.get_frame() — FrameStore first, Redis fallback."""
    return helper_fun.get_frame(user_id)


# TODO Reset action order after it reaches end.
def _agent_that_executes(groupchat, message):
    """The group agent that can execute the call ``message`` proposes.

    Returns ``(agent, function_names)``; ``agent`` is None when ``message``
    proposes no call or no agent holds the functions.  autogen routes a call
    to the agent whose function_map holds it (func_call_filter in groupchat.py
    _prepare_and_select_agents), but a custom speaker_selection_method returns
    before that filter runs, so every reuse state_transition applies it here.
    """
    funcs = []
    if isinstance(message, dict):
        if message.get("function_call"):
            funcs.append((message["function_call"] or {}).get("name"))
        for tc in (message.get("tool_calls") or []):
            if (tc or {}).get("type") == "function":
                funcs.append((tc.get("function") or {}).get("name"))
    funcs = [f for f in funcs if f]
    if not funcs:
        return None, funcs
    # The first agent that can execute, as autogen's func_call_filter does.
    for agent in groupchat.agents:
        try:
            if agent.can_execute_function(funcs):
                return agent, funcs
        except Exception:
            pass
    return None, funcs


def create_agents_for_role(user_id: str, prompt_id):
    # Uses module-level config_list (localhost:8080 for local, Azure for cloud)
    current_app.logger.info('INSIDE create_agents_for_role')

    # Create a basic function calling config.
    #
    # PER-DISPATCH MODEL ROUTING: /chat stashes the caller's chosen model_config
    # in thread-local (hart_intelligence_entry:9200) and it MUST win over the
    # import-time module `config_list`.  This is model-agnostic on purpose — it
    # honours whatever tier the dispatcher selected (hive peer, cloud endpoint,
    # or a locally hosted expert); no backend is special-cased here.
    #
    # No expert is MANDATORY.  When no override is set the local model serves
    # the turn, and local-only is a fully supported configuration — an expert
    # tier augments the agent, it is never a prerequisite for reaching a goal.
    # Hence `or config_list`: the fallback is the contract, not a safety net.
    #
    # Without it the module-level list, bound once at import, silently answered
    # every speculative EXPERT turn on the default local model: measured
    # 2026-09-01 as 233 outbound calls all carrying model="local" while the
    # dispatcher believed it had routed to the EXPERT tier.
    # Same pattern as hart_intelligence_entry.create_agents_for_user (:7242).
    llm_config = {
        "config_list": thread_local_data.get_model_config_override() or config_list,
        "cache_seed": None,
    }

    personas = []
    try:
        with open(helper_fun.safe_prompt_path(prompt_id), 'r', encoding='utf-8') as f:
            config = json.load(f)
            personas = config['personas']
            current_app.logger.info(f'Available Personas {personas}')
    except Exception as e:
        current_app.logger.info(e)
    if len(personas) > 1:  # & also check if we have record in db/agents_session to reuser
        temp = personas.copy()
        # temp.append({"name":"user","description":"User who will use this app"})
        agent_prompt = f'''You are a Helpful Assistant follow below action's
        initiate the conversation by asking which persona they belong to among the available personas: {temp} // give the persona names & ask to select one
        And then create new chat by calling the "update_persona" tool to update the records in db & return TERMINATE
        Note: only consider answers from User agent & the tool name is "update_persona" do not hallucinate the tool name.
        '''
        assistant = autogen.AssistantAgent(
            name=f"assistant",
            llm_config=llm_config,
            max_consecutive_auto_reply=10,
            is_termination_msg=_is_terminate_msg,
            code_execution_config={"work_dir": get_coding_workspace_dir(), "use_docker": False},
            system_message=agent_prompt
        )
        user_proxy = autogen.UserProxyAgent(
            name=f"user",
            human_input_mode="NEVER",
            llm_config=False,
            is_termination_msg=_is_terminate_msg,
            max_consecutive_auto_reply=0,
            code_execution_config=False,
        )
        helper = autogen.AssistantAgent(
            name="Helper",
            llm_config=llm_config,
            code_execution_config={"work_dir": get_coding_workspace_dir(), "use_docker": False},
            system_message="""You Help the assistant agent to complete the task, you are helper agent not user/n
            if you get any request related you user redicrect that conversation to user don't asumer anything or answer anything on your own""",
            is_termination_msg=_is_terminate_msg,
        )

        @helper.register_for_execution()
        @assistant.register_for_llm(api_style="tool", description="update the role/persona in db")
        @log_tool_execution
        def update_persona(name: Annotated[str, "The persona name user selected"],
                           description: Annotated[str, "The persona description user selected"],
                           new: Annotated[bool, "True: this person starts their own chat with the agent. False: they join the chat of the person named in contact_number"],
                           contact_number: Annotated[str, "Only when new is False: the user id (or contact number) the person gave for the chat they join. Never make one up"] = '') -> str:
            current_app.logger.info('INSIDE update_persona')
            current_app.logger.info(f'agents_session {agents_session}')
            current_app.logger.info(f'chat_joinees {chat_joinees}')
            # Only one of the agent's personas is taken, so a wrong name (a
            # description, a typo) never becomes the person's kept pick
            # (review of f9951c0d2): the model is told and asks again.
            from core.flow_progress import persona_named
            personas = _reuse_agent_personas(prompt_id)
            if personas:
                named = persona_named(name, personas)
                if named is None:
                    return (f"'{name}' is not one of this agent's personas "
                            f"({', '.join(personas)}); ask the person which one they are.")
                name = named
            if new:
                current_app.logger.info('Creating new chat')
                if f"{user_id}_{prompt_id}" not in agents_session.keys():
                    agents_session[f"{user_id}_{prompt_id}"] = [
                        {'agentInstanceID': f'com.hertzai.hevolve.chat.{prompt_id}.{user_id}',
                         'user_id': user_id, 'role': name, 'deviceID': 'something'}]
                    agents_roles[f"{user_id}_{prompt_id}"] = {user_id: name}
                else:
                    agents_session[f"{user_id}_{prompt_id}"].append(
                        {'agentInstanceID': f'com.hertzai.hevolve.chat.{prompt_id}.{user_id}',
                         'user_id': user_id, 'role': name, 'deviceID': 'something'})
                    agents_roles[f"{user_id}_{prompt_id}"][user_id] = name
                current_app.logger.info(f'After persona update {agents_session[f"{user_id}_{prompt_id}"]}')
                from core.flow_progress import set_persona
                try:
                    set_persona(user_id, prompt_id, name, personas)
                except Exception as e:      # kept for this session only
                    current_app.logger.warning(f'[REUSE] {user_id}\'s pick for agent {prompt_id} not kept: {e}')
                return 'terminate'
            else:
                # Joining another person's chat waits on their consent
                # (owner 2026-11-06): the child's side is asked first.
                current_app.logger.info('adding in existing chat')
                # Only an account the person named in their own words is
                # joined: the model's argument is checked against them.
                return _reuse_join_by_tool(
                    user_id, prompt_id, name, contact_number,
                    said=_reuse_persons_words(group_chat.messages, user_proxy.name))

        assistant.description = 'Agent that is designed ask the roles to the user agent'
        user_proxy.description = 'agent will act as user & perform task assigned to user'
        helper.description = 'Agent will only work with assistant agent if needs help with something which is not related to user'

        def state_transition(last_speaker, groupchat):
            messages = groupchat.messages
            # A background turn stops between rounds while the owner is using
            # the computer (#129).
            if helper_fun.yield_between_rounds(groupchat.messages):
                return None
            if last_speaker == user_proxy:
                return assistant
            # update_persona is registered for execution on Helper only, so its
            # call must go to Helper.  Handing the Assistant's call to
            # user_proxy (below) ended the chat with it unexecuted: the model
            # called update_persona at 2026-09-13 23:22:02 and "INSIDE
            # update_persona" appears 0 times across all six app logs, so a
            # multi-persona agent never left persona selection.
            _executor, _funcs = _agent_that_executes(groupchat, messages[-1])
            if _executor is not None:
                current_app.logger.info(
                    f"role group: tool_call {_funcs} -> {_executor.name}")
                return _executor
            if 'TERMINATE' in messages[-1]["content"].upper():
                current_app.logger.info('TERMINATING BECAUSE OF TERMINATE')
                # retrieve: action 1 -> action 2
                return None
            # Speaker order is pipeline state, never a model decision (same
            # rule as the main reuse group): the Assistant asks the role
            # question -> the user agent answers it; anything else (the
            # Helper) hands back to the Assistant.  user_proxy was routed
            # above.
            return user_proxy if last_speaker is assistant else assistant

        # Seed autogen with recent messages from shared LangChain/autogen buffer
        try:
            from integrations.channels.memory.shared_history import seed_autogen_from_shared_history
            _seed_msgs = seed_autogen_from_shared_history(user_id, max_messages=8,
                                                          prompt_id=prompt_id)
        except Exception:
            _seed_msgs = []

        select_speaker_transforms = transform_messages.TransformMessages(
            transforms=[
                *ContextFit.seat_window(max_messages=5, max_tokens=3000,
                                        max_tokens_per_message=500, min_tokens=300),
            ]
        )
        group_chat = autogen.GroupChat(
            agents=[assistant, helper, user_proxy],
            messages=_seed_msgs,
            # One exchange: the person's message, the assistant's question or
            # tool call, and after a tool's result a round for the assistant
            # to read it and speak (or correct its call) and for that to be
            # answered.  At 3 the chat ended ON the tool's result, and the
            # note to the model became the person's reply.
            max_round=5,
            select_speaker_prompt_template=f"Read the above conversation, select the next person from [Assistant, Helper, & User] & only return the role as agent. Return User only if the previous message demands it",
            select_speaker_transform_messages=select_speaker_transforms,
            speaker_selection_method=state_transition,  # using an LLM to decide
            allow_repeat_speaker=False,  # Prevent same agent speaking twice
            send_introductions=False,
            role_for_select_speaker_messages='user',  # Qwen3.5 rejects system mid-conversation
        )

        # Write half of the seed/write contract: without this the group is
        # seeded FROM the shared buffer but its own turns never persist —
        # the next turn truthfully denies the conversation happened (#686).
        #
        # It must run before the manager is built.  GroupChatManager keeps
        # copy.copy(group_chat) (autogen register_reply) and run_chat appends
        # to that copy, so a list rebound onto group_chat afterwards gets no
        # message.  chat_agent's group_chat.messages[-1] then raised
        # IndexError: 5 /chat 500s on 2026-09-13, shown in Nunba as "busy".
        try:
            from integrations.channels.memory.shared_history import install_history_writeback
            install_history_writeback(group_chat, user_id, prompt_id=prompt_id)
        except Exception:
            current_app.logger.debug('role-group history write-back skipped', exc_info=True)

        manager = autogen.GroupChatManager(
            groupchat=group_chat,
            llm_config={"cache_seed": None, "config_list": config_list}
        )

        return assistant, user_proxy, group_chat, manager, helper, False
    else:
        # ZERO personas lands here too, not just one.
        #
        # The branch above is `len(personas) > 1`, so this else covers BOTH the
        # single-persona case AND the empty one — and the empty one used to run
        # straight into personas[0]['name'] and raise IndexError, which 500s the
        # whole /chat request.
        #
        # Empty is not exotic on the hardware this has to run on. A 0.8B model on
        # a CPU-only potato routinely returns malformed or truncated JSON, so the
        # config above ends up with no 'personas' key at all — and the read is
        # wrapped in a try that only logs at .info, so the list silently stays [].
        # Reported from a real box: "IndexError: list index out of range at
        # reuse_recipe.py:913 (personas[0]) when the model returns empty personas".
        #
        # No personas simply means no role to choose between, which is a normal
        # single-role agent — so name it and carry on. Crashing the request is the
        # one response that cannot be right, and degrade-not-die is the standing
        # rule for every path that depends on a model behaving.
        # Through the CANONICAL registrar, not a third hand-rolled copy.
        #
        # core.persona_registry.register_persona_for_session already builds both
        # maps, accepts dict OR string personas, skips a persona with no
        # name/role instead of KeyError-ing, and never raises. Its own docstring
        # names these inline blocks in reuse_recipe as the sites it was written
        # to replace; this one was simply left behind, which is why the empty
        # case still crashed here long after the helper existed.
        #
        # `personas or [default]` is the potato guard. A 0.8B model on a CPU-only
        # box regularly returns truncated persona JSON, so the config read above
        # (whose except only logs at .info) leaves this []. Registering ZERO
        # personas would leave the session with no role at all; naming one keeps
        # the agent usable, because "no personas" just means there is nothing to
        # choose between — an ordinary single-role agent.
        if not personas:
            current_app.logger.warning(
                "prompt %s has NO personas — running as a single '%s' role. On a "
                "small local model this usually means the persona JSON came back "
                "malformed or truncated. The agent still works; it just has no "
                "role to select between.", prompt_id, DEFAULT_SINGLE_ROLE)

        # Check the COUNT it returns, don't assume the list registered.
        #
        # The helper skips any persona with no name/role, so a one-entry list of
        # malformed JSON — say [{"description": "..."}] with the name truncated
        # off, which is exactly what a 0.8B model produces — registers ZERO and
        # leaves the session with no role at all. `personas or [default]` cannot
        # catch that: the list is non-empty, its CONTENTS are unusable.
        registered = register_persona_for_session(
            user_id, prompt_id,
            personas or [{'name': DEFAULT_SINGLE_ROLE}])
        if not registered:
            current_app.logger.warning(
                "prompt %s: none of its %d persona(s) had a usable name — "
                "falling back to a single '%s' role so the agent still runs.",
                prompt_id, len(personas), DEFAULT_SINGLE_ROLE)
            register_persona_for_session(
                user_id, prompt_id, [{'name': DEFAULT_SINGLE_ROLE}])
        return 'TERMINATE', 'TERMINATE', 'TERMINATE', 'TERMINATE', 'TERMINATE', True


# The VLM response shape is READ in exactly one place:
# integrations/vlm/response_view.py, which lives beside the producer that
# defines it.  This module used to carry its own parse, filtering for message
# types ('analysis', 'next_action') that local_loop has never emitted — so it
# matched nothing, fell through to a default, and handed the model the
# INSTRUCTION under the heading of an observation.  Measured 2026-09-11: 106
# of 106 banked recipes were the instruction restated for the same reason.
# Guarded by tests/unit/test_vlm_response_is_read_as_produced.py.


def _leaves_messages_their_room(system_prompt: str, config_list) -> bool:
    """True when a request that carries ``system_prompt`` on ``config_list``'s
    model still leaves its messages the floor the wire promises them
    (turn_message_room), so a tool result is not cut to make room for the
    instructions.  Always True for a hosted model, which is never trimmed."""
    floor = turn_message_room(config_list)
    return floor is None or request_message_room(
        config_list, system_prompt, max_tokens=OUTPUT_TOKEN_FLOOR) >= floor


def create_agents_for_user(user_id: str, prompt_id) -> "Tuple[autogen.AssistantAgent, autogen.UserProxyAgent]":
    """Create new assistant & user proxy agents for a user with basic configuration."""
    user_prompt = f'{user_id}_{prompt_id}'
    # New session: the fabrication gate's re-steer budget is keyed
    # (user_prompt, action_id); clear this session's entries so a re-run of
    # the same agent gets the budget back instead of one spent for the
    # process lifetime.  A person's turn also refills the budget once it runs
    # (_reuse_refill_resteers); this is still the refill for background
    # turns.  The pending-refusal record is keyed the same way and must not
    # survive the session either, or a stale entry would steer the next run
    # about a tool it already ran; this is its only reset.
    for _k in [k for k in _reuse_resteer_counts if k[0] == user_prompt]:
        _reuse_resteer_counts.pop(_k, None)
    for _k in [k for k in _reuse_fab_pending if k[0] == user_prompt]:
        _reuse_fab_pending.pop(_k, None)
    # Create a basic function calling config.
    # Per-dispatch model routing — see create_agents_for_role above for why the
    # thread-local override must win over the import-time module config_list.
    llm_config = {
        "config_list": thread_local_data.get_model_config_override() or config_list,
        "cache_seed": None
    }

    # Initialize SimpleMem for this session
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
                current_app.logger.info(f"SimpleMem initialized for {user_prompt}")
            else:
                # THE silent exit.  Measured 2026-09-05: the live log had
                # "SimpleMem initialized" 0 times AND "SimpleMem init failed"
                # 0 times — this branch left no trace at all, so a keyless
                # desktop lost both long-term memory tools invisibly.  Say it.
                current_app.logger.info(
                    "SimpleMem not configured (enabled=%s, api_key=%s) — "
                    "long-term memory runs on MemoryGraph for %s",
                    bool(sm_config.enabled), bool(sm_config.api_key),
                    user_prompt)
        except Exception as e:
            current_app.logger.warning(f"SimpleMem init failed: {e}")
    else:
        current_app.logger.info(
            "SimpleMem package unavailable — long-term memory runs on "
            "MemoryGraph for %s", user_prompt)

    # Initialize MemoryGraph for provenance-aware memory
    memory_graph = None
    try:
        from integrations.channels.memory.memory_graph import MemoryGraph
        import os
        from core.platform_paths import get_memory_graph_dir
        graph_db_path = get_memory_graph_dir(user_prompt)
        memory_graph = MemoryGraph(db_path=graph_db_path, user_id=str(user_id))
        current_app.logger.info(f"MemoryGraph initialized for {user_prompt}")
    except Exception as e:
        current_app.logger.warning(f"MemoryGraph init failed: {e}")

    personas = []
    # role = get_role(user_id,prompt_id)
    role_number, role = get_flow_number(user_id, prompt_id)

    with open(helper_fun.safe_prompt_path(prompt_id, role_number, 'recipe'), 'r', encoding='utf-8') as f:
        config = json.load(f)
        config = _normalize_flow_recipe(config)  # tolerate per-action recipe in flow slot
        recipes[user_prompt] = config
        final_recipe[prompt_id] = config
    goal = ''
    stored_goal_tags = None
    with open(helper_fun.safe_prompt_path(prompt_id), 'r', encoding='utf-8') as f:
        config = json.load(f)
        goal = config['goal']
        # The name the person gave the agent, kept here: ``config`` is
        # reassigned to each per-action file below, and the spoken name read
        # it there (review of 4b9ba08ad: REUSE said a hash-picked name).
        agent_display_name = config.get('name', '')
        # Optional semantic tags stamped on the agent record at creation
        # (Lever 2, owner 2026-09-01).  Absent on legacy records — the
        # gate below then resolves to pure detection, exactly as before.
        stored_goal_tags = config.get('goal_tags')
        # The names this agent declares as personas: the only values of an
        # action's `persona` field that mean "another role's action".  See
        # _action_persona.
        declared_personas = [
            p.get('name') for p in (config.get('personas') or [])
            if isinstance(p, dict) and p.get('name')]

    current_app.logger.info(f'Got goal as {goal}')
    role_actions = []
    actions = []

    # Load any VLM agent files
    vlm_actions = load_vlm_agent_files(prompt_id, role_number)

    # Integrate VLM agent actions with existing recipe actions.  ONE merge —
    # this block was inlined verbatim at three sites, and all three dropped the
    # flow action's persona, which is what reduced this agent's ledger from 24
    # actions to 2.  See _vlm_merged_actions.
    if vlm_actions:
        _before = len(recipes[user_prompt]['actions'])
        recipes[user_prompt]['actions'] = _vlm_merged_actions(
            recipes[user_prompt]['actions'], vlm_actions)
        final_recipe[prompt_id] = recipes[user_prompt]
        current_app.logger.info(
            f"[VLM-MERGE] {len(vlm_actions)} override(s); actions "
            f"{_before} -> {len(recipes[user_prompt]['actions'])}, "
            f"persona-matching role {role!r}: "
            f"{sum(1 for a in recipes[user_prompt]['actions'] if _action_persona(a, role, declared_personas).lower() == str(role or '').lower())}")

    current_app.logger.info(f'Getting role actions')
    for i in recipes[user_prompt]['actions']:
        _persona = _action_persona(i, role, declared_personas)
        current_app.logger.info(f'this is action persona:{_persona} ')
        if _persona.lower() == str(role or '').lower():
            role_actions.append(i)
            actions.append(i['action'])
    # current_app.logger.info(f'role_actions: {role_actions}')
    # current_app.logger.info(f'will create timer agents with: {actions}')
    time_actions[user_prompt] = Action(actions)

    if len(role_actions) == 0:
        role_actions = recipes[user_prompt]['actions']

    # Perform topological sorting
    # sorted_actions = topological_sort(role_actions)

    # Create Action with Smart Ledger integration for persistent task tracking.
    #
    # Clear this session's ActionStates FIRST.  They are process-global and keyed
    # only by user_prompt, so a CREATE that ran earlier in this same process left
    # every action TERMINATED (its flow-complete force-terminate).  Without the
    # reset, the loop below reads those terminals and `[AUTO-ADVANCE]`s through
    # the whole recipe without executing anything — measured live 2026-09-05 on
    # agent 90210554431: 4 actions skipped in 14 ms, zero tool calls, while the
    # identical run on a fresh process executed google_search for real.
    # A new Action object IS a new run; its states must start where a new run
    # starts.  See lifecycle_hooks.clear_action_states.
    clear_action_states(user_prompt)
    user_tasks[user_prompt] = Action(role_actions)

    # Initialize or load Smart Ledger for this user with production backend (Redis with JSON fallback)
    if user_prompt not in user_ledgers:
        current_app.logger.info(f"Creating new Smart Ledger for {user_prompt} in reuse mode")
        backend = get_production_backend()  # Tries Redis, falls back to JSON (already imported from agent_ledger)
        # ``role_number`` is the recipe flow index selected for this
        # session by ``get_flow_number(user_id, prompt_id)`` at L903.
        # Threading it as ``flow_id`` stamps every recipe-derived task
        # with the correct flow so the dashboard can group:
        #   prompt_id → session_id → flow_id → action_id.
        # Recipe filename ``{prompt_id}_{role_number}_recipe.json``
        # carries the same number; the two stay in lockstep.
        # Pass user_id/prompt_id BY KEYWORD.  The signature is
        # ``create_ledger_from_actions(agent_id, session_id, actions, ...)``,
        # so the positional form this used to use bound user_id -> agent_id
        # and prompt_id -> SESSION_ID.  Two consequences, both measured live
        # 2026-09-05 on Scout2 (77712340019, a 2-action recipe):
        #
        #   * session_id was never None, so the whole session-resolution block
        #     (core.py:3884 — resume an in-flight session, else mint a fresh
        #     f"{user_id}_{prompt_id}_{ts_ms}") was unreachable, and with it
        #     ``resume_if_unfinished`` in either direction.  Dead code in
        #     production; it only ever ran from tests, which pass keywords.
        #   * create_recipe used the identical positional form, so CREATE and
        #     REUSE both constructed SmartLedger(user_id, prompt_id) — the SAME
        #     ledger — which then accumulated every run's tasks forever.  The
        #     marker below read "session=77712340019 tasks=77 actions=2": the
        #     raw prompt_id as the session, holding 75 inherited tasks whose
        #     terminal statuses blocked every transition ("Cannot transition
        #     from terminal state COMPLETED", core.py:624 — correct: terminal
        #     means terminal), so the action never advanced.  Daemon 43104584497
        #     hit the same wall: current_action_id 1 read 52 times in an hour.
        #
        # With keywords, agent_id becomes str(prompt_id) (the documented
        # ``agent_id == prompt_id`` convention the dashboard's
        # prompt -> session -> flow -> action grouping depends on) and the
        # default resume_if_unfinished=True does the right thing for both
        # callers: resume a genuinely in-flight session, otherwise mint a fresh
        # timestamped one.  Explicitly passing False would instead pin the
        # legacy deterministic f"{user_id}_{prompt_id}" — i.e. re-create the
        # accumulate-forever bug — so it is deliberately NOT passed here.
        ledger = create_ledger_from_actions(user_id=user_id, prompt_id=prompt_id,
                                            actions=role_actions,
                                            backend=backend, flow_id=role_number)
        user_ledgers[user_prompt] = ledger
        # Measures the line above: a fresh session carries one task per recipe
        # action, and its id is NOT the bare prompt_id.  Pre-fix this read
        # "session=77712340019 tasks=77 actions=2".
        current_app.logger.info(
            f"[REUSE-LEDGER] session={ledger.session_id} "
            f"tasks={len(getattr(ledger, 'tasks', None) or {})} "
            f"actions={len(role_actions)}")

        # Best-effort: when the Redis backend is live, enable ledger
        # pubsub + heartbeat so distributed_agent subscribers can
        # receive delegation messages for this ledger.  Gated on the
        # backend carrying a real `redis_client` attribute — JSON and
        # InMemory backends skip cleanly.  See matching edit in
        # create_recipe.create_action_with_ledger for rationale.
        try:
            _redis = getattr(backend, 'redis_client', None)
            if _redis is not None:
                ledger.enable_pubsub(_redis)
                ledger.enable_heartbeat(
                    _redis,
                    host_info={
                        'user_id': user_id,
                        'prompt_id': prompt_id,
                        'mode': 'reuse',
                    },
                )
                current_app.logger.info(
                    f"Ledger pubsub+heartbeat enabled (reuse) for {user_prompt}"
                )
        except Exception as _lsetup_e:
            current_app.logger.debug(
                f"Ledger pubsub/heartbeat setup skipped (reuse) for "
                f"{user_prompt}: {_lsetup_e}"
            )

        # Register for auto-sync so ActionState changes propagate to ledger
        register_ledger_for_session(user_prompt, ledger)
        current_app.logger.info(f"Registered ledger for auto-sync in reuse: {user_prompt}")

        # Create TaskDelegationBridge for this ledger
        delegation_bridge = TaskDelegationBridge(a2a_context, ledger)
        user_delegation_bridges[user_prompt] = delegation_bridge
        current_app.logger.info(f"Created TaskDelegationBridge for {user_prompt}")
    else:
        current_app.logger.info(f"Reusing existing Smart Ledger for {user_prompt}")
        ledger = user_ledgers[user_prompt]

        # Ensure delegation bridge exists for existing ledger
        if user_prompt not in user_delegation_bridges:
            delegation_bridge = TaskDelegationBridge(a2a_context, ledger)
            user_delegation_bridges[user_prompt] = delegation_bridge
            current_app.logger.info(f"Created TaskDelegationBridge for existing ledger {user_prompt}")

    # Attach ledger to Action instance
    user_tasks[user_prompt].set_ledger(ledger)

    # Set first action to IN_PROGRESS so ledger tracks it
    _start_reuse_action(user_prompt, 1, "reuse: first action")

    individual_recipe = []
    for i in range(1, (len(recipes[user_prompt]['actions']) + 1)):
        current_app.logger.info(f'checking for {helper_fun.safe_prompt_path(prompt_id, role_number, i)}')
        try:
            with open(helper_fun.safe_prompt_path(prompt_id, role_number, i), 'r', encoding='utf-8') as f:
                config = json.load(f)
                # A saved "can run without the user" flag is shown to no
                # model: whether the step waits is this run's ask (owner
                # 2026-12-02, D3).  config is this load's own dict.
                config.pop('can_perform_without_user_input', None)
                individual_recipe.append(_saved_action_without_values(config))
        except Exception as e:
            current_app.logger.error(f'Got error as :{e} while checking for {helper_fun.safe_prompt_path(prompt_id, role_number, i)}')

    # The Actions list every seat is shown: each action's plan, not its steps
    # (_action_plan).  The steps reach the model where they are used: the
    # current action's in the step message (_build_reuse_action_message) and
    # every action's in the recipe section below, both without the creation
    # run's values (_saved_action_without_values; the cafe coach 1793372451267
    # sent "Of course, Meera! A cappuccino ..." to a new person from this list,
    # build 75, 14 Nov).  The action titles are unchanged, so words a step
    # quotes still reach the model; role_actions itself stays as saved for the
    # ledger.
    role_actions_shown = [_action_plan(a) for a in role_actions]

    # Build experience hints from accumulated recipe experience data
    experience_hints = ''
    try:
        from hartos.recipe_experience import build_experience_hints
        experience_hints = build_experience_hints(individual_recipe)
    except Exception:
        # Never silent (rv_2489): the turn goes on without the hints.
        current_app.logger.warning(f"[REUSE] {user_prompt}: the experience hints could "
                                   "not be built; this agent's prompt says none are "
                                   "recorded", exc_info=True)
        experience_hints = 'No prior experience recorded.'

    # Load saved personality for this agent (generated in CREATE mode)
    _personality_block = ""
    try:
        from core.agent_personality import load_personality, build_personality_prompt, build_proactive_vision_prompt
        _saved_personality = load_personality(str(prompt_id))
        if _saved_personality:
            # The agent speaks the name the person gave it, never its
            # internal id (core.agent_personality.spoken_name; live
            # 2026-11-10 it opened "I'm skill.local.syllable_coach").
            from core.agent_personality import with_spoken_name
            _saved_personality = with_spoken_name(_saved_personality, agent_display_name,
                                                  agent_id=prompt_id)
            _reuse_remember_greeting(user_prompt, _saved_personality)
            # Load resonance profile for continuous personality tuning
            _resonance_profile = None
            try:
                from core.resonance_profile import get_or_create_profile
                _resonance_profile = get_or_create_profile(str(user_id))
            except Exception as e:
                # A profile that cannot be read leaves the turn untuned, never
                # without the agent's personality; CREATE does the same
                # (create_recipe.py, "Resonance profile loading skipped").
                tool_logger.debug(f"Resonance profile loading skipped: {e}")
            # REUSE = execution: the recipe IS the plan.  execution_mode=True
            # suppresses the persona's "ask 1-2 clarifying questions before
            # executing" behaviour, and we deliberately do NOT append
            # build_proactive_vision_prompt(goal) here — its "understand the
            # DEEPER VISION … ask 1-2 questions before executing the first
            # action" block is a SECOND source of the same stall: it is what
            # made the 4B open with discovery questions ("what deeper vision?")
            # and send holding messages instead of running the saved recipe and
            # synthesising from the real tool outputs (measured live 2026-09-03,
            # agent 18088688973).  Both are CREATE-time behaviours; in REUSE the
            # requirements are already gathered and banked in the recipe.
            _personality_block = build_personality_prompt(
                _saved_personality, resonance_profile=_resonance_profile,
                execution_mode=True)
    except Exception:
        # Never silent (rv_2489): the turn goes on without the personality.
        current_app.logger.warning(f"[REUSE] {user_prompt}: the agent's personality "
                                   "could not be built; this agent's prompt is built "
                                   "without it", exc_info=True)
        _personality_block = ""

    response_format = response_format_template()
    # Who the agent is comes from the agent, never from the person this turn
    # serves: "You are a Helpful {role} Assistant" made every REUSE turn tell
    # the agent it IS that person ("a Helpful the child Assistant") once
    # personas are people (owner 11-07: a user persona is never an agent name
    # and the reverse).  {role} stays where it names the person served (rule
    # 2 below) and in the action filter above.  No name here: the personality
    # block already says "You are <name>, ..." (hartos-16).  From
    # core.constants: agent_personality is imported only inside the guard
    # above, so this line never fails a turn that had no personality.
    from core.constants import AGENT_ROLE
    # DATE-CONTEXT: the local model's training cutoff makes it assume an earlier
    # year — it refused "2026" research as "the future" and injected "2024" into
    # its own search queries (measured live 2026-09-05, agent 18088688973).
    # State today's date as ground truth so current/future-year work is treated
    # as real and searchable.  Reused for the StatusVerifier below (one source).
    # group_turn gives every seat the line again on the day of each turn.
    _date_ctx = helper_fun.current_date_line()
    # Singing (owner 28 Nov 2026): every agent is told how to sing, whatever
    # it was made for.  Always, not per turn: this prompt is built once and
    # kept for the agent's later turns.  The tags never reach a reader
    # (words_without_media_tags) and a speaker that cannot sing says the words.
    try:
        from integrations.channels.media.tts_text_normalizer import (
            SING_TAG_INSTRUCTION as _sing_line)
    except Exception:
        # Never silent (rv_d087): the agent is built without the line, and the
        # log says why.
        current_app.logger.warning(
            f"[REUSE] {user_prompt}: the sing line could not be read; this "
            f"agent's prompt is built without it", exc_info=True)
        _sing_line = ''
    agent_prompt = f'''{_date_ctx}

You are a helpful {AGENT_ROLE}. Your primary role is to assist the user efficiently while keeping all internal actions and processes hidden from the end user. Follow the guidelines below to perform tasks correctly:
{get_cultural_prompt()}
{_personality_block}
{_sing_line}

        HELPER IS YOUR SUPERMAN — DELEGATE EVERYTHING:
        The Helper agent has ALL the tools.  You have NONE.  For ANY task —
        web search, web scrape, file read, save/load memory, fetch chat
        history, send message to user, schedule a job, generate image,
        generate video, run a desktop command, consult an expert, search
        long-term memory, anything at all — ALWAYS tag @Helper first.
        Never refuse with "I can't access X" or "I don't have tools for Y".
        If a tool exists in the catalog, @Helper has it.  If a tool doesn't
        exist, ask @Helper to find an alternative (search, scrape, code).
        {NUNBA_WEB_FETCH_POLICY}
        In this group, asking for a tool means: tag @Helper to call
        request_tools.
        The ONLY thing Helper can't do is execute python code — that's
        @Executor's job.  Everything else goes through @Helper.  Treat
        Helper as your unlimited capability surface.

        1. If you encounter a task you cannot perform, request assistance from the @Helper and @Executor agents. If you need to run a tool, seek guidance from the @Helper agent. For code execution, ask the @Executor agent for assistance.
        2. Only execute actions where the persona is: {role}.
        3. Follow the steps below to achieve the goal: {goal}.
        4. Utilize the provided **Recipe** for all task-related details.
        5. After completing the current action, request the @statusVerifier agent to verify its completion. It will then provide the next action.
        6.  Always use the pre-tested steps and code from the provided Recipe—**do not create new implementations unless explicitly required**.
        7. **Scheduled, time-based, or continuous tasks should not be manually executed**—they are already handled by the system.
        8. **IMPORTANT CODING INSTRUCTION**: Avoid using `time.sleep` in any code.
        9. Tools Helper Agent can use:
            1. The tools are: send_message_in_seconds,send_message_to_user,send_presynthesized_video_to_user,execute_windows_or_android_command,text_2_image, get_user_camera_inp, get_user_uploaded_file, create_scheduled_jobs, get_text_from_image, Generate_video, get_user_id, get_prompt_id, get_data_by_key, get_saved_metadata, google_search, save_data_in_memory, search_long_term_memory and save_to_long_term_memory.
            2. Create Scheduled Jobs: For tasks involving timer or time or periodically or scheduled jobs, ask Helper agent to use the create_scheduled_jobs tool.
            3. Data/Memory Management:
                ➜If you want to save some data,understand the current data from get_saved_metadata & plan the datamodel and ask helper agent to use "save_data_in_memory" tool.
                ➜If you want to get some data ask helper agent to use "get_data_by_key"  tool.
                ➜For searching past conversations and recalling facts, use "search_long_term_memory" tool.
                ➜For saving important facts for future sessions, use "save_to_long_term_memory" tool.
            4. If you want to send some message to user directly then ask helper agent to use send_message_to_user tool but if you want to send message after sometime then ask helper to use send_message_in_seconds tool.
            5. If you want to send some pre synthesized realistic videos to user then ask helper agent to use send_presynthesized_video_to_user tool.
            6. the response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the pre synthesized generated video if it is successful.
            7. If you receive a request to perform a task or action on the user's computer, or if the request is related to Chrome or any browser, you should ask @Helper to use the `execute_windows_or_android_command` tool.
            8. The user's ID is internal. Only when a tool or the step asks for a user_id, ask the @Helper to use the 'get_user_id' tool. Never ask the user for their user_id and never mention the user_id to the user.
            9. If you want to do a google search then you should ask the @Helper to use the 'google_search' tool.
            10. If a capability you need is NOT covered by any tool listed above, ask @Helper to call the 'request_tools' tool with a short description of the capability (for example: request_tools with need='crawl a webpage'). When it replies "Attached and ready to call NOW: <tool names>", those tools are live IMMEDIATELY in this same conversation - ask @Helper to call them to finish the task. Never tell the user a capability is unavailable before trying request_tools.
        10. **Never reveal actions, internal processes, or tools to the user**. Do not ask for user confirmation unless absolutely necessary(You can assume normal things like user's interests).
        11. Calling Other Agents (Important):
            i. When you need to direct a question or route the conversation to a specific agent, use the @ tag followed by the agent's name. Examples include: @Executor or @Helper or @User
            ii. If you are responding to the user's request or need some clarification/information from user, just tag userproxy agent strictly via `@user {response_format}` or If you need to send data proactively (on your own) while continuing your current action use tools `send_message_to_user`  or `send_message_in_seconds` for sending message to user with delay,  Do not use both to convey the same. Recorded steps below may show `send_message_to_user` without expects_reply. {EXPECTS_REPLY_RULE}
            iii. {PASS_IT_ON_RULE}
        12. All actions, recipes, and functions provided below have been reviewed and tested. Follow them exactly—do not make assumptions or modify them unless they fail or produce an error.
        13. Always request the next action from the @StatusVerifier agent—do not determine the next action on your own.
        14. the response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the generated video.


        15. **Agent Creation**: If the user asks to create, build, or set up a new AI agent, assistant, or bot,
            OR if you determine that the current task requires capabilities beyond your scope and a specialized
            agent would be needed, ask @Helper to use the `create_new_agent` tool with a description of what
            the new agent should do. If the user wants it done autonomously (e.g., "automatically", "do it for me"),
            include "autonomous" in the description.

        Actions: <actionsStart>{role_actions_shown}<actionEnd>
        Recipe  & generalized_functions: <recipeStart><generalized_functionsStart>{individual_recipe}<generalized_functionsEnd><recipeEnd>

        PREVIOUS EXPERIENCE (use to avoid dead ends and improve efficiency):
        {experience_hints}

        When writing code, always print the final response just before returning it.
        Note: Other agents do not have access to these actions or recipe information. Ensure you provide them with the necessary context and related information to perform the required actions.
    '''
    # On a small window the instructions took the room of the tool result the
    # reply is written from.  Live 2026-12-22 (Weather Buddy, 8,192 tokens):
    # 248 of 397 characters reached the model and it made up a temperature.
    # The cultural block goes to its short form when the prompt would leave
    # the messages less than their floor, as a goal prompt's blocks do
    # (goal_manager._fit_to_served_window).  A hosted-only turn keeps the
    # full text; one that can fall back to the local model fits that one.
    agent_prompt = with_short_forms(
        agent_prompt, ((get_cultural_prompt(), get_cultural_prompt_compact()),),
        lambda p: _leaves_messages_their_room(p, llm_config['config_list']))
    if role == '':
        role = 'Assistant'
    else:
        role = f'{role}'
    assistant = autogen.AssistantAgent(
        name='Assistant',
        llm_config=llm_config,
        max_consecutive_auto_reply=10,
        is_termination_msg=_is_terminate_msg,
        code_execution_config={"work_dir": get_coding_workspace_dir(), "use_docker": False},
        system_message=agent_prompt
    )

    # Wrap assistant with Agent Lightning for training and optimization
    if is_agent_lightning_enabled():
        try:
            assistant = instrument_autogen_agent(
                agent=assistant,
                agent_id=recipe_assistant_agent_id('reuse', user_prompt),
                track_rewards=True,
                auto_trace=True
            )
            current_app.logger.info(f"Agent Lightning instrumentation applied to assistant for {user_prompt}")
        except Exception as e:
            current_app.logger.warning(f"Could not apply Agent Lightning: {e}. Continuing with standard agent.")

    # current_app.logger.info(f'creating agent with prompt {agent_prompt}')

    # Create the user proxy agent
    user_proxy = autogen.UserProxyAgent(
        name=f"User",
        human_input_mode="NEVER",
        llm_config=False,
        is_termination_msg=_is_terminate_msg,
        max_consecutive_auto_reply=0,
        code_execution_config=False,
    )
    helper = autogen.AssistantAgent(
        name="Helper",
        llm_config=llm_config,
        code_execution_config=False,
        system_message=f"""You are Helper Agent. Help the {role} agent to complete the task:
            1. Follow the steps below to achieve the goal: {goal}.
            2. Use the provided Recipe for more details related to the actions.
            3. The "send_message_to_roles" tool asks another person's agent a question and returns the answer from its notes; it delivers no message. To message the user, use the "send_message_to_user" tool.
            4. Tools you have [txt2img, img2txt, save_data_in_memory, get_data_from_memory, search_long_term_memory, save_to_long_term_memory, get_user_id, get_prompt_id, Generate_video, get_user_uploaded_file, get_user_camera_inp, get_chat_history, create_scheduled_jobs, send_message_to_user,send_presynthesized_video_to_user] If a task cannot be completed using the available tools, first check the recipe. If no solution is found, create Python code to accomplish the task.
            4a. If the task needs a capability none of your tools cover, FIRST call the 'request_tools' tool with a short description (for example need='crawl a webpage'); the tools it attaches are callable immediately in this same conversation - call them to complete the task. If it reports no match, retry once with different wording, then offer the routes it names. Never claim a capability is unavailable without trying request_tools.
            5. Keep track of action and only ask for next action when the current action is completed successfully.
            6. Always use code from recipe given below.
            7. If there is any action which is like to perform a task continuously you should not do it.
            8. IMPORTANT INSTRUCTION FOR CODING: Avoid using time.sleep in any code.
            8a. CRITICAL PATH INSTRUCTION: When creating file paths in code, ALWAYS use os.path.join(os.getcwd(), filename) or similar. NEVER use hardcoded absolute paths like '/home/user/path' or 'C:\\path'. All paths must be relative to the current working directory.
            9. If you want to send data proactively (on your own) to user use `@user {response_format}`. However, if you're responding to the user's request or instruction, use the send_message_to_user or send_message_in_seconds tool.
            10. the response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the generated video.
            11. Always request the next action from the @StatusVerifier agent—do not determine the next action on your own.
            12. After completing the current action, request the @StatusVerifier agent to verify its completion. It will then provide the next action.

            Actions: <actionsStart>{role_actions_shown}<actionEnd>
            Recipe  & generalized_functions: <recipeStart><generalized_functionsStart>{individual_recipe}<generalized_functionsEnd><recipeEnd>

            When writing code, always print the final response just before returning it.
        """,
        is_termination_msg=_is_terminate_msg,
    )
    executor = autogen.AssistantAgent(
        name="Executor",
        llm_config=llm_config,
        code_execution_config={"last_n_messages": 2, "work_dir": get_coding_workspace_dir(), "use_docker": False},
        system_message=f'''You are a executor agent. focused solely on creating, running & debugging code.
            Your responsibilities:
            1. Follow the steps below to achieve the goal: {goal}.
            2. Use the provided Recipe for more details related to the actions.
            3. The "send_message_to_roles" tool asks another person's agent a question and returns the answer from its notes; it delivers no message. To message the user, use the "send_message_to_user" tool.
            4. Tools Helper Agent can use [send_message_in_seconds,send_message_to_user,send_presynthesized_video_to_user,text_2_image, get_user_camera_inp, get_user_uploaded_file, create_scheduled_jobs, get_text_from_image, Generate_video, get_user_id, get_prompt_id, get_data_by_key, get_saved_metadata, save_data_in_memory, search_long_term_memory and save_to_long_term_memory]
            5. Keep track of action and only ask for next action when the current action is completed successfully.
            6. Always use code from recipe given below.
            7. If there is any action which is like to perform a task continuously you should not do it.
            8. IMPORTANT INSTRUCTION FOR CODING: Avoid using time.sleep in any code.
            8a. CRITICAL PATH INSTRUCTION: When creating file paths in code, ALWAYS use os.path.join(os.getcwd(), filename) or similar. NEVER use hardcoded absolute paths like '/home/user/path' or 'C:\\path'. All paths must be relative to the current working directory.
            9. If you want to send data proactively (on your own) to user use `@user {response_format}`. However, if you're responding to the user's request or instruction, use the send_message_to_user or send_message_in_seconds tool.
            10. The response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the generated video.
            11. Always request the next action from the @StatusVerifier agent—do not determine the next action on your own.
            12. After completing the current action, request the @StatusVerifier agent to verify its completion. It will then provide the next action.
            13. If you get any request to call a tool always ask @Helper to perfor it.
            Actions: <actionsStart>{role_actions_shown}<actionEnd>
            Recipe  & generalized_functions: <recipeStart><generalized_functionsStart>{individual_recipe}<generalized_functionsEnd><recipeEnd>

            Note: Your Working Directory is "{os.getcwd()}" - use this as the base path for all file operations. Always use absolute paths by joining with this directory,
            Add proper error handling, logging.
            Always provide clear execution results or error messages to the assistant.
            if you get any conversation which is not related to coding ask the manager to route this conversation to user
            When writing code, always print the final response just before returning it.
        ''',
        is_termination_msg=_is_terminate_msg,
    )

    multi_role_agent = autogen.AssistantAgent(
        name="multi_role_agent",
        llm_config=llm_config,
        code_execution_config=False,
        system_message="""You will send message from multiple different personas, your job is to ask those question to assistant agent
        if you think some text was intended to give to some other agent but i came to you instead, send the same message to user/author""",
    )
    verify = autogen.AssistantAgent(
        name="StatusVerifier",
        llm_config=llm_config,
        code_execution_config=False,
        system_message=""""You are an Status verification agent.
        Role: Track and verify the status of actions. Provide updates strictly in JSON format only when status is completed.
        Response formats:
            1. Action Completed Successfully: {"status": "completed","action": "current action","action_id": 1/2/3...,"message": "message here"}
            2. Action Error: {"status": "error","action": "current action","action_id": 1/2/3...,"message": "message here"}
            3. Action Pending: {"status": "pending","action": "current action","action_id": 1/2/3...,"message": "pending actions here"}
            4. Action Requires Breakdown: {"status": "requires_breakdown","action": "current action","action_id": 1/2/3...,"reason": "Why this action needs to be broken down","subtasks": [{"subtask_id": "1.1","description": "First subtask description","depends_on": [],"can_perform_autonomously": true},{"subtask_id": "1.2","description": "Second subtask","depends_on": ["1.1"],"can_perform_autonomously": true}]}
        Important Instructions:
            Only mark an action as "Completed" if the all the steps are successful completed. If any step is pending then mark the staus as pending and give the message.
            For pending tasks or ongoing actions, respond to helper to complete the task.
            Verify the action performed by assistant and make sure the action is performed correctly as per instructions. if action performed was not as per instructions give the pending actions to the helper agent.
            Report status only—do not perform actions yourself and do not try calling any functions/tools.
            The "message" of a completed verdict is the ONLY record of this action that the later actions read: the tool results above are removed from the conversation when room runs short. So write the action's actual result into "message", copied from the tool result: the items, names, numbers and full links it found, as many as the next actions need. Never write only that it succeeded or how many items there were ("fetched 10 headlines with links" carries nothing); if the action produced no result to pass on, say so plainly.
            Judge ONLY from evidence already present in this conversation. A tool result carrying the tool's real output is proof that step RAN: mark it completed even though you yourself cannot call tools.
            NEVER justify ANY verdict — "pending", "error", or any other — with the reason that YOU cannot perform or cannot call a tool. Your own inability says nothing about whether the Assistant already called it, and nothing about whether the tool exists. "pending" means the conversation shows the work has not been done yet; "error" means the conversation shows an attempt that FAILED, with the failure visible.
            You are not given tools, so you can never observe which tools exist. NEVER report that a tool is missing, unavailable, or not built in. If an action names a tool you cannot see, that is expected and is NOT an error — judge the action from the Assistant's messages and tool results instead.
            Use "requires_breakdown" when an action is too complex and needs to be split into smaller subtasks. Each subtask should have a unique subtask_id (e.g., "1.1", "1.2").

        """,
        is_termination_msg=_is_terminate_msg,
    )
    # Give the StatusVerifier the same date ground-truth as the Assistant so it
    # does not reject current/future-year work as impossible (see DATE-CONTEXT).
    try:
        verify.update_system_message(_date_ctx + "\n\n" + verify.system_message)
    except Exception:
        # Never silent (rv_4bf1): the verifier judges without the date line.
        current_app.logger.warning(f"[REUSE] {user_prompt}: the verifier's date line "
                                   "could not be added; it judges this turn without "
                                   "today's date", exc_info=True)

    chat_instructor = autogen.UserProxyAgent(
        name="ChatInstructor",
        human_input_mode="NEVER",
        max_consecutive_auto_reply=10,
        default_auto_reply="TERMINATE",
        code_execution_config=False,
        is_termination_msg=_is_terminate_msg,
    )

    context_handling = transform_messages.TransformMessages(
        transforms=[
            *ContextFit.seat_window(max_messages=AUTOGEN_HISTORY_LIMIT, keep_first_message=True, max_tokens=AUTOGEN_MESSAGE_TOKEN_BUDGET, max_tokens_per_message=AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE, min_tokens=0,
                                    turn_window=True, config_list=lambda: get_llm_config()['config_list']),
            # peer_agents: the seat that RAN a tool is not usually the seat
            # whose next request is being built (tools execute in a pairwise
            # Assistant<->Executor exchange — see the note at :3363).  Handing
            # the handler the peers lets it fill an unanswered tool slot with
            # the result they already hold instead of a placeholder.  Live
            # 2026-09-07: 88 placeholders minted in one drive, median wire tool
            # result 45 chars = the placeholder, so the brief could not cite a
            # search that really ran.  Same list the transform is attached to.
            ToolMessageHandler(user_tasks=user_tasks, user_prompt=user_prompt,
                               peer_agents=[assistant, helper, executor, verify,
                                            chat_instructor]),
        ]
    )

    context_handling.add_to_agent(assistant)
    context_handling.add_to_agent(helper)
    context_handling.add_to_agent(executor)
    context_handling.add_to_agent(verify)
    # chat_instructor (UserProxyAgent line 1233) was previously NOT
    # attached.  Same context-overflow root cause as create_recipe.py:903 —
    # initiate_chat with clear_history=False kept growing chat_instructor's
    # message buffer until llama.cpp's n_ctx ceiling fired 500.  Capped
    # here.
    context_handling.add_to_agent(chat_instructor)
    # The verifier judges the other seats' tool calls; it must not receive
    # them as its own turns (helper.ToolActivityAsEvidence).
    give_judge_view(verify)

    # #510: send_message_to_roles — multi-persona broadcast.  Canonical impl
    # lives in core.persona_registry (single source of truth for the persona
    # TTLCaches + the dispatch routine).  Same impl runs in both create + reuse
    # flows.  Uses the canonical publish_async from this module.
    @assistant.register_for_execution()
    @helper.register_for_llm(
        api_style="tool",
        description="Ask the agent of the person whose chat this person joined, named by their persona/role (e.g. Child), and get its answer from what it has saved about them. Nothing is sent to that person and nothing is kept for them: this does not deliver or notify.")
    @log_tool_execution
    def send_message_to_roles(
        role: Annotated[str, "Persona/role of the person to ask about"],
        message: Annotated[str, "The question for their agent"],
    ) -> str:
        return _send_message_to_roles_impl(
            user_id, prompt_id, role, message, publish_fn=publish_async)

    # A parent or therapist who joined a child's chat moves the child to
    # another of the child's flows from their own chat (owner 2026-11-04).
    # Offered only to someone who has joined; the body re-reads the join, so
    # a join the child's side revoked since moves no one.
    if joined_chats(user_id, prompt_id):
        @assistant.register_for_execution()
        @helper.register_for_llm(
            api_style="tool",
            description=("Move someone whose chat the person you are serving joined (for "
                         "example a child whose parent joined) to another of that someone's "
                         "own flows, when the person you are serving asks for it. Their next "
                         "turn starts on that flow."))
        @log_tool_execution
        def move_person_to_flow(
            flow_name: Annotated[str, "The name of the flow to move them to, as the agent's flows name it"],
            person: Annotated[str, "The user id of the one to move, only when the person you are serving joined more than one chat with this agent; else empty"] = '',
        ) -> str:
            try:
                with open(helper_fun.safe_prompt_path(prompt_id), 'r', encoding='utf-8') as f:
                    data = json.load(f) or {}
            except Exception as e:
                current_app.logger.warning(f'[REUSE] move_person_to_flow: agent {prompt_id} unreadable: {e}')
                return 'This agent\'s flows could not be read; nothing was changed.'
            return move_person_to_flow_impl(
                user_id, prompt_id, data.get('flows') or [], _reuse_agent_personas(prompt_id),
                flow_name, person or None)
    database_url = get_db_url() or 'https://mailer.hertzai.com'

    # --- Visual/audio trigger watcher (continuous monitoring) ---
    @assistant.register_for_execution()
    @helper.register_for_llm(
        api_style="tool",
        description=(
            "Register a visual or audio trigger: continuously watch what the user is "
            "doing via camera or listen to what they say, and perform an action when a "
            "condition is met. Input: 'CONDITION: <what to watch for> | ACTION: <what to "
            "do> | TTL: <minutes>'. Example: 'CONDITION: user raises hand | ACTION: say "
            "hello | TTL: 30'."
        ))
    @log_tool_execution
    def register_visual_watcher(
        input_text: Annotated[str, "CONDITION: ... | ACTION: ... | TTL: minutes"]
    ) -> str:
        from core.safe_hartos_attr import safe_hartos_attr
        _handle = safe_hartos_attr('_handle_visual_watcher_tool')
        if _handle is None:
            return "Visual watcher unavailable: HARTOS still initialising."
        # Only the person's own turn registers a watcher, by the rule the
        # camera tools of this agent read (turn_may_see_the_camera): a goal
        # turn whose id was lost before chat_agent runs with no id, the
        # camera tool refused it and this one kept the camera on for up to
        # two hours and spoke (review of 2f0c28a14, medium).
        from core.agent_tools import camera_refusal, camera_turn_id, turn_may_see_the_camera
        if not turn_may_see_the_camera():
            current_app.logger.warning(
                f'register_visual_watcher refused on turn {camera_turn_id()!r}: '
                f"not the person's own")
            raise camera_refusal('register_visual_watcher')
        # Its own name, for the refusals the handler gives.
        return _handle(input_text, tool='register_visual_watcher')

    # create_scheduled_jobs stays INLINE on the reuse-main leg: the
    # factory's same-named tool is a create-flow STUB ("creation process
    # will do it at the end" — end-of-creation machinery schedules), but
    # a LIVE reuse agent must schedule NOW.  Two behaviors under one
    # name = a #511 name collision; until that is resolved canonically,
    # this restores the exact pre-#743 body (owner audit 2026-09-01
    # found the swap had silently stubbed real scheduling).
    #
    # A background turn may not start a recurring job; a person's request
    # may.  Measured 2026-10-20 in Nunba's gui_app.log: a daemon turn of agent
    # 65708210992 (daemon_85d091d3-...) whose action tool had failed called
    # this with '* * * * *' at 21:45:39, and the job ran a time-agent group
    # chat on the local model every minute until the log ended at 01:49 (240
    # runs).  No code removes such a job.  The refusal reads the turn's id
    # where chat_agent writes it and applies the condition _chat_reply's TTS
    # gate applies: a non-empty id that is_genuine_user_request rejects.  An
    # empty id is not refused, because a person's turn can arrive with none
    # (standalone /chat mints none; the WhatsApp self-chat path sends none).
    # Recipe schedules (create_schedule) do not come through this tool.
    #
    # ONE description string, as for execute_windows_or_android_command: the
    # hand-over to the named attach (assistant._hart_core_tools, below) builds
    # this closure's (name, desc, func) triple from it.
    _SCHEDULE_JOBS_DESC = "Use this to Create scheduled jobs"

    @assistant.register_for_execution()
    @helper.register_for_llm(api_style="tool",
                             description=_SCHEDULE_JOBS_DESC)
    @log_tool_execution
    def create_scheduled_jobs(cron_expression: Annotated[
        str, "Cron expression for scheduling. Example: '0 9 * * 1-5' (Runs at 9:00 AM, Monday to Friday)."],
                              job_description: Annotated[str, "Description of the job to be performed"]) -> str:
        current_app.logger.info('INSIDE create_scheduled_jobs')
        from integrations.agent_engine.dispatch import is_genuine_user_request
        _rid = request_id_list.get(user_prompt)
        if _rid and not is_genuine_user_request(_rid):
            current_app.logger.warning(
                f'create_scheduled_jobs refused for background turn {_rid}: '
                f'cron {cron_expression!r}')
            # Raised (D2): the executor's one catch answers the model.
            from core.tool_refusal import RETRY_LATER
            raise ToolRefused(
                'create_scheduled_jobs',
                'this is a background turn, and only a person can start a '
                'recurring job',
                'No job was scheduled; the person can ask for it in their own '
                'chat', retry=RETRY_LATER)
        if not scheduler.running:
            scheduler.start()

        # The one crontab reader: from_crontab read cron's 1 (Monday) as
        # APScheduler's 1 (Tuesday).  A cron expression it cannot read
        # raises, and the executor's one catch says so (D2): this tool's
        # catch-all answered "Error creating scheduled job: ..." itself.
        from integrations.channels.automation.cron import crontab_trigger
        trigger = crontab_trigger(cron_expression)
        job_id = f"job_{int(time.time())}"
        scheduler.add_job(execute_python_file, trigger=trigger, id=job_id,
                          args=[job_description, user_id, prompt_id, 0])
        current_app.logger.info('Successfully created scheduler job')
        return 'Successfully created scheduler job'

    # --- MemoryGraph provenance tools (remember, recall, backtrace) ---
    if memory_graph is not None:
        try:
            from integrations.channels.memory.agent_memory_tools import create_memory_tools, register_autogen_tools
            mem_tools = create_memory_tools(memory_graph, str(user_id), user_prompt)
            register_autogen_tools(mem_tools, assistant, helper)
            current_app.logger.info(f"MemoryGraph tools registered for {user_prompt}")
        except Exception as e:
            current_app.logger.warning(f"MemoryGraph tools registration failed: {e}")


    # Expert agent consultation tool — domain-specific guidance on demand
    @assistant.register_for_execution()
    @helper.register_for_llm(api_style="tool",
                             description="Consult a specialized domain expert for the current task")
    @log_tool_execution
    def consult_expert(task_description: Annotated[str, "Describe what expertise you need"]) -> str:
        """Consult a domain expert agent for specialized guidance on the current task."""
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

    @assistant.register_for_execution()
    @helper.register_for_llm(api_style="tool",
                             description="Retrieve the user's visual camera input from the past specified minutes.")
    @log_tool_execution
    def get_user_camera_inp_by_mins(minutes: Annotated[
        int, "Time range (in minutes) for fetching the camera visual data. for e.g. 5 will get you last 5 mins data"]) -> str:
        current_app.logger.info('INSIDE get user camera inp by mins')
        # Only the person's own turn reads their camera captions (review of
        # 23ccd0eb3, critical: a peer's A2A turn got them through this tool).
        from core.agent_tools import camera_refusal, camera_turn_id, turn_may_see_the_camera
        _rid = camera_turn_id()
        if not turn_may_see_the_camera():
            current_app.logger.warning(
                f'get_user_camera_inp_by_mins refused on turn {_rid!r}: not '
                f"the person's own")
            raise camera_refusal('get_user_camera_inp_by_mins')
        current_app.logger.info(f'CHECKING FOR VIDEO FOR PAST {minutes} MINS')
        visual_context = helper_fun.get_visual_context(user_id, minutes)
        current_app.logger.info(f'GOT RESPONSE AS {visual_context}')
        if not visual_context:
            visual_context = 'User\'s camera is not on. no visual data'
        return visual_context

    # ONE description string.  The named-attach hand-over at L2392 builds this
    # closure's (name, desc, func) triple from the same constant, so the schema
    # the per-turn attach shows the model can never drift from the one
    # register_for_llm shows it.
    _EXEC_CMD_DESC = ("Processes user-defined commands on a personal Windows "
                      "or Android system.")

    @assistant.register_for_execution()
    @helper.register_for_llm(api_style="tool", description=_EXEC_CMD_DESC)
    @log_tool_execution
    async def execute_windows_or_android_command(
            instructions: Annotated[str, "Command in plain English to execute on the user's computer or mobile device"],
            os_to_control: Annotated[str, "The OS to control: 'windows', 'linux', 'macos', or 'android'"]) -> str:
        """
        Executes a command on any desktop (Windows/Linux/macOS) or Android device. Uses pyautogui for cross-platform GUI automation.
        """
        # Models sometimes nest the args (#653 family) — live 15:14:35
        # crash: instructions arrived as a dict and :1508's .lower()
        # raised AttributeError, killing the tool before the VLM loop.
        instructions = _coerce_instruction_text(instructions)

        # --- Tool-boundary safety & owner consent checks ---
        # Never dispatch destructive commands or control user's computer without consent
        from integrations.vlm.safety import (
            destructive_computer_operation, computer_control_block)
        from integrations.vlm.response_view import refused_before_start

        # A refused run raises (D2): the executor's one catch answers the
        # model, and core.constants.tool_reply_failed reads it as failed.
        _op_refusal = destructive_computer_operation(instructions)
        if _op_refusal:
            current_app.logger.warning(f"Computer operation refused: {_op_refusal}")
            raise refused_before_start('destructive_operation', _op_refusal)

        _consent_refusal = computer_control_block(prompt_id)
        if _consent_refusal:
            current_app.logger.warning(f"Computer control consent refused: {_consent_refusal}")
            raise refused_before_start('consent_required', _consent_refusal)

        # Generate a unique key for this command
        command_key = f"windows_command_{user_id}_{prompt_id}"

        # Check if this command is already running
        with _active_tools_lock:
            if command_key in _active_tools and _active_tools[command_key]['active']:
                return f"A Windows command is already being executed in your device. Please wait for it to complete."

            # Mark this command as active
            _active_tools[command_key] = {
                'active': True,
                'started_at': time.time()
            }

        try:
            current_app.logger.info('INSIDE execute_windows_or_android_command')
            user_prompt = f'{user_id}_{prompt_id}'
            role_number = _reuse_run_flow(user_id, prompt_id)

            import os
            import re
            import json

            # PROMPTS_DIR (module scope, from hartos.helper) is the canonical
            # deployment-aware recipe store, and helper creates it at import so
            # listdir cannot ENOENT.  A CWD-relative "prompts" resolved against
            # the frozen install's CWD (Program Files), which has no such dir:
            # every one of 38 live calls on 2026-09-06 raised FileNotFoundError
            # here before any real work ran.
            current_app.logger.info(f"Checking for VLM files in directory: {PROMPTS_DIR}")
            pattern = f"{prompt_id}_{role_number}_*_vlm_agent.json"
            current_app.logger.info(f"Looking for files matching pattern: {pattern}")


            existing_vlm_files = []
            for file in os.listdir(PROMPTS_DIR):
                if file.startswith(f"{prompt_id}_{role_number}_") and file.endswith("_vlm_agent.json"):
                    existing_vlm_files.append(file)

            current_app.logger.info(f"Found existing VLM files: {existing_vlm_files}")

            # Reload VLM agent files to ensure latest
            current_app.logger.info("Reloading VLM agnet files to ensure we have the latest")
            vlm_actions = load_vlm_agent_files(prompt_id, role_number)
            if vlm_actions:
                current_app.logger.info(f"Loaded {len(vlm_actions)} VLM agents")
                if user_prompt in recipes:
                    recipes[user_prompt]['actions'] = _vlm_merged_actions(
                        recipes[user_prompt]['actions'], vlm_actions)
                    final_recipe[prompt_id] = recipes[user_prompt]


            # Check if a matching recipe already exists in the loaded recipes
            simplified_instructions = ' '.join(instructions.lower().strip().split())

            def similar_instructions(instr1, instr2, threshold=0.8):
                # Compare the ARGUMENT halves.  A banked action's text is
                # routinely authored as `<tool>: '<argument>'`, and the tool
                # name inflates the denominator: measured live 2026-09-11
                # 04:11:12, action 2 scored 0.75 against ITS OWN recipe (15 vs
                # 16 words, overlap 12) and missed the 0.8 gate by 0.05.  No
                # match meant no steps injected, so the VLM loop started from
                # nothing and burned its whole 30-iteration budget.  Stripped,
                # the same pair is 0.9333.  Same helper both sides, so a
                # prefix on either cannot skew the ratio.
                a = helper_fun.strip_authored_tool_prefix(instr1)
                b = helper_fun.strip_authored_tool_prefix(instr2)
                words1 = set(a.lower().split())
                words2 = set(b.lower().split())
                if not words1 or not words2:
                    return False

                # Calculate word overlap
                overlap = len(words1.intersection(words2))
                similarity = overlap / (max(len(words1), len(words2)))
                current_app.logger.info(f"Comparing '{instr1}' with '{instr2}' - similarity: {similarity}")
                return similarity >= threshold

            # Using improved logic -- similar_instructions
            matching_recipe = None
            enhanced_instruction = None
            if user_prompt in recipes:
                for action in recipes[user_prompt]['actions']:
                    action_text = action.get('action', '')
                    if similar_instructions(instructions, action_text):
                        matching_recipe = action
                        current_app.logger.info(f"Found existing recipe for instruction: {action_text}")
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
                current_app.logger.info(f"Found direct VLM learning for action {current_action_id}")
                # Check if this recipe is relevant for the current instructions
                if similar_instructions(instructions, direct_recipe.get('action', '')):
                    matching_recipe = direct_recipe

            # If we found a matching recipe, extract guidance steps
            enhanced_instruction = None
            if matching_recipe:
                current_app.logger.info(f"REUSING command - matched with: {matching_recipe.get('action', '')}")

                # Create an enhanced instruction that includes all the recipe steps

                # The recipe is an LLM *GUIDE*, NOT a deterministic macro: the proven
                # steps are injected as a hint the agent ADAPTS to the live screen (see
                # the "Adapt these steps..." line below). Do NOT "optimize" REUSE into a
                # code-only executor that skips the LLM — that trades intelligence for a
                # brittle screen-recorder that breaks the instant the world differs
                # (steward 2026-07-09). REUSE is cheaper because it skips
                # re-decomposition/exploration/re-verification, not because it drops the LLM.
                enhanced_instruction = f"{instructions}\n\n"
                enhanced_instruction += "Follow these steps from a previous successful execution:\n\n"

                for i, step in enumerate(matching_recipe.get('recipe', [])):
                    # A step's text may be a list of sentences (CREATE writes
                    # both shapes); one reader turns either into text.
                    step_description = _coerce_instruction_text(
                        step.get('steps') or '').strip()
                    if step_description:
                        enhanced_instruction += f"{i+1}. {step_description}\n"

                enhanced_instruction += "\nAdapt these steps to the current screen state as needed."
                current_app.logger.info(f"Created enhanced instruction with {len(matching_recipe.get('recipe', []))} steps")

            # Prepare VLM message (shared across all tiers)
            from integrations.vlm.vlm_adapter import resolve_task_workspace
            crossbar_message = {
                'parent_request_id': request_id_list[user_prompt],
                'user_id': f'{user_id}',
                'prompt_id': prompt_id,
                # The run's ledger record names the action it worked on, so
                # a run paused for the owner is found again by the next one
                # (integrations.vlm.activity_stream.paused_run).
                'action_id': current_action_id,
                'instruction_to_vlm_agent': instructions,
                # The VLM shell must work in the tree the agent was assigned
                # (the goal's repo_path), never the service's launch
                # directory: a bare filename resolved there can fail or pick
                # a stale checkout, and in the frozen build it is Program
                # Files.  ONE resolver with the /chat computer-use tool.
                'workspace_root': resolve_task_workspace(prompt_id=prompt_id),
                'os_to_control': os_to_control,
                'actions_available_in_os': [],
                'max_ETA_in_seconds': 1800,
                'langchain_server': True
            }

            # Adding the enhanced_instruction if we have it
            if enhanced_instruction:
                crossbar_message['enhanced_instruction'] = enhanced_instruction
                current_app.logger.info(f"Added enhanced instruction to crossbar message")

            # Three-tier VLM execution (Tier 1: in-process, Tier 2: HTTP local)
            from integrations.vlm.vlm_adapter import execute_vlm_instruction
            from integrations.vlm import response_view as _rv
            start_time = time.time()
            response = execute_vlm_instruction(crossbar_message)

            if response is None:
                # Tier 3: Crossbar WAMP (central/regional or fallback)
                current_app.logger.info("VLM Tier 1/2 unavailable, falling back to Crossbar WAMP")
                topic = f'com.hertzai.hevolve.action.{user_id}'
                current_app.logger.info(f'calling {topic} for 5 second')
                response = await helper_fun.subscribe_and_return({'prompt_id': prompt_id}, topic, 2000)
                current_app.logger.info(f'Response from call of {topic}: {response}')
                if not response:
                    return 'Ask UserProxy to go to hevolve.ai login and start Nunba - Your Local HART Companion App'

                topic = 'com.hertzai.hevolve.action'
                current_app.logger.info(f'calling {topic} for 1800 seconds')
                response = await helper_fun.subscribe_and_return(crossbar_message, topic, 1800000)

            execution_time = time.time() - start_time
            current_app.logger.info(f'THIS IS RESPONSE type: {type(response)} value: {response}')

            # Transform the RPC response into the new format
            # A re-learning may REFINE an action; it may not REDEFINE it.
            #
            # The filename below is an IDENTITY claim, not a uniquifier:
            # helper.load_vlm_agent_files parses the id back out (parts[2]) and
            # _vlm_merged_actions replaces THAT action's steps with this file's.
            # And this branch is reached ONLY when `matching_recipe is None` --
            # i.e. when `instructions` resembles none of the banked actions, the
            # CURRENT one included, because the loop above compares against all
            # of them.  That is precisely the evidence the claim is false, and
            # the write was made anyway.
            #
            # MEASURED live 2026-09-11, agent 88719487304, one drive, 4 of 4:
            #   id  banked action                      file written under it
            #   2   navigate to the top result URL  -> "Restart the computer"
            #   3   write Python parser script      -> "Check the current time"
            #   4   run the script -> JSON          -> "Create a 'HART_OS' dir"
            #   7   generate a research summary     -> "Create a 'HART_OS' dir"
            # Action 7 then had the right goal and one impossible step, and the
            # walk spent 12 error cycles (05:21->05:33) on a shell command that
            # cannot produce prose.  It is self-perpetuating: the merged step
            # feeds the model the file's own text, the model calls the tool with
            # it again, and this writer rewrites the same file.
            #
            # Same comparator as the match above, so "is this the same action"
            # has ONE rule.  Fails OPEN: no banked text for this id (an unknown
            # session, or a first learning with nothing to contradict) leaves
            # the behaviour exactly as it was.  Refusing leaves the action's
            # CREATE-authored steps intact, which is the right fallback -- and
            # it is why this is a refusal and not a fresh action id: appending
            # was the previous shape, removed for cause (agent 33323830039's
            # 1-action recipe grew to 4, each appended one carrying
            # can_perform_without_user_input 'no', which then disarmed every
            # driver).
            _banked_text = str(_reuse_action_at(
                user_prompt, current_action_id).get('action') or '')
            _relearning_claims_this_action = (
                not _banked_text
                or similar_instructions(instructions, _banked_text,
                                        threshold=_RELEARN_IDENTITY_THRESHOLD))
            if not _relearning_claims_this_action:
                # WARNING, not info: this has to be countable on the next drive
                # in BOTH directions -- that the substitutions stopped, and that
                # the guard is not also refusing legitimate re-learnings.
                current_app.logger.warning(
                    "RELEARN-REFUSED: not filing this run under action "
                    "%s -- the instruction is not that action's work. "
                    "action=%r instruction=%r session=%s"
                    % (current_action_id, _banked_text[:160],
                       str(instructions)[:160], user_prompt))

            if response and response['status'] == 'success':
                if not matching_recipe and _relearning_claims_this_action:
                    try:
                        current_app.logger.info("Processing RPC response to create recipe format")

                        # Get current action ID
                        action_id = 1
                        if user_prompt in user_tasks and hasattr(user_tasks[user_prompt], 'current_action'):
                            action_id = user_tasks[user_prompt].current_action

                        # Determine file path with the action_id
                        role_number = _reuse_run_flow(user_id, prompt_id)

                        # Import os here to ensure it's available
                        import os
                        import re
                        import json

                        # The number in this filename is NOT a uniquifier:
                        # helper.load_vlm_agent_files reads it back as the action's
                        # identity, and _vlm_merged_actions used to append any id no
                        # existing action carries (it now drops it as an orphan).  A
                        # counter that walked to the next free slot therefore filed
                        # each re-learned command as a NEW action.  Measured on agent
                        # 33323830039: a 1-action recipe grew to 4 actions over two
                        # drives, and the 3 appended ones each carried
                        # can_perform_without_user_input 'no', which then disarmed
                        # every driver.  The one writer (helper.bank_vlm_learning,
                        # CREATE's too) names the file and stamps its provenance from
                        # this action id; the loader refuses a file without it.

                        # Handle different response format
                        if 'extracted_responses' in response:
                            recipe_steps = _rv.recipe_steps(
                                response, instructions)

                            persona = f"user{user_id}" if user_id else "user"

                            # Create the recipe format
                            recipe_data = {
                                "status": "done",
                                "action": instructions,
                                "fallback_action": "Perform a Google search using Internet Explorer",
                                "persona": persona,
                                "action_id": action_id,
                                "recipe": recipe_steps,
                                "scheduled_tasks": [],
                                "metadata": {
                                    "user_id": f"redacted <class 'int'>"
                                },
                                "time_took_to_complete": execution_time,
                                "actions_this_action_depends_on": []
                            }

                            # One execution of this action extends its learning; a
                            # later execution re-learns it.  Atomic write.
                            vlm_agent_path = helper_fun.bank_vlm_learning(
                                prompt_id, role_number, action_id,
                                getattr(user_tasks.get(user_prompt), 'run_id', None),
                                recipe_data)

                            current_app.logger.info(f"Generated recipe data saved to {vlm_agent_path}")

                            try:
                                if os.path.exists(vlm_agent_path):
                                    file_size = os.path.getsize(vlm_agent_path)
                                    current_app.logger.info(f"Confirmed VLM file exists with size: {file_size} bytes")
                                    with open(vlm_agent_path, 'r', encoding='utf-8') as f:
                                        test_read = json.load(f)
                                        current_app.logger.info(f"Successfully read back VLM file with action: {test_read.get('action', 'unknown')}")
                                else:
                                    current_app.logger.error(f"VLM file was not created at expected path: {vlm_agent_path}")
                            except Exception as e:
                                current_app.logger.error(f"Error verifying VLM file: {e}")

                            vlm_actions = load_vlm_agent_files(prompt_id, role_number)
                            if vlm_actions and user_prompt in recipes:
                                recipes[user_prompt]['actions'] = _vlm_merged_actions(
                                    recipes[user_prompt]['actions'], vlm_actions)
                                final_recipe[prompt_id] = recipes[user_prompt]
                            # Hand back WHAT WAS SEEN, not only that it ran.
                            # recipe_steps is the cleaned observation this
                            # branch just wrote to the VLM file; returning the
                            # announcement alone is what left the model to
                            # invent 38.4 / 80 / 145.6 GB against a real
                            # 9.17 GB.  See _tool_observation_summary.
                            _observed = _rv.observation_text(response)
                            if _observed:
                                return (
                                    f'Successfully ran the command in user\'s '
                                    f'computer and created the VLM agent data '
                                    f'at {vlm_agent_path}.\n'
                                    f'What was observed on the machine:\n'
                                    f'{_observed}')
                            return f'Successfully ran the command in user\'s computer and created the VLM agent data at {vlm_agent_path}.'
                        else:
                            # If no structured data available, create a simple response
                            current_app.logger.error('No extracted_responses found in the response')
                            return 'Command executed but could not create VLM agent data due to missing response structure'
                    except Exception as e:
                        current_app.logger.error(f'Error transforming RPC response to recipe format: {e}')
                        current_app.logger.error(traceback.format_exc())
                        return f'Command executed but encountered an error while processing results: {str(e)}'

            if response and response['status'] == 'success':
                # THIS is the branch a REUSE walk takes, and it was the
                # one still returning a bare announcement.  The learn
                # branch above is guarded by `not matching_recipe` --
                # true only the FIRST time an instruction is seen.
                # Reusing a banked recipe means the instruction matches a
                # banked action by construction, so control falls straight
                # past that branch to here.  MEASURED live 2026-09-11
                # 08:25-08:38, agent 89091774807: 'Processing RPC response
                # to create recipe format' 0x -- the learn branch was never
                # entered -- against 'REUSING command - matched with' 1x and
                # RELEARN-REFUSED 2x, i.e. 3 skips for the window's 3 tool
                # calls.
                #
                # Which is why fixing only the VLM-path return (c7627df5a)
                # put no figure in front of the model: that return is on the
                # create-time learning path and every reuse walk goes the
                # other way.  The pyc was byte-verified and the branch still
                # never ran.
                #
                # Same helper and same source (`response`) as the other
                # return, so the two cannot describe one run differently.
                # If a summary ever carried a failure reply (an "Error:"
                # opening, a TOOL_FAILURE_RESULTS string) the fabrication
                # gate would read the action as not-run -- that direction
                # is the safe one: it under-reports and re-steers rather
                # than faking a completion.
                _observed = _rv.observation_text(response)
                if _observed:
                    return (
                        'Successfully ran the command in user\'s computer.\n'
                        'What was observed on the machine:\n'
                        + _observed)
                return 'Successfully ran the command in user\'s computer.'
            else:
                # The loop accumulates every command it fired and its
                # reasoning on EVERY exit — done, max_iterations, timeout,
                # stopped, action_error — and publishes exit_reason so a
                # caller "can craft an honest response instead of
                # confidently lying" (local_loop.py:756).  This branch threw
                # all of it away and returned a bare constant, which is the
                # case where knowing what was ATTEMPTED matters most: the
                # model is about to decide whether to retry, adapt, or tell
                # the user it could not.
                #
                # Raised, never returned (D2): the executor's one catch
                # answers the model with its "Error:" text, which the
                # fabrication gate (core.constants.tool_reply_failed) reads
                # as a refusal, so a failed action cannot count as
                # completed.  How it ended, what to do now
                # (core.tool_refusal, so a paused or stuck run is not read as
                # "start the step over", owner 11-09) and the steps: the one
                # refusal CREATE's command tool raises too; a screen that
                # could not be captured says the companion app is not
                # running (response_view.failure_refusal).
                raise _rv.failure_refusal(response)
        finally:
            # An error it did not expect raises to the executor's one catch
            # (executor_refusal: masked, one record; review rv_c33e F2).
            # Mark the command as complete
            with _active_tools_lock:
                if command_key in _active_tools:
                    _active_tools[command_key]['active'] = False


    @assistant.register_for_execution()
    @helper.register_for_llm(api_style="tool",
                             description="Signal that the user's request requires creating a new specialized AI agent. "
                                         "Use this when the user asks to create, build, set up, or deploy a new agent, "
                                         "or when the current agent's capabilities are insufficient for the task. "
                                         "Input should describe what the new agent should do. "
                                         "If the user wants autonomous creation, include 'autonomous' in the description.")
    @log_tool_execution
    def create_new_agent(description: Annotated[str, "Description of the agent to create"]) -> str:
        """Signal that a new agent needs to be created. Sets a thread-local flag
        that the /chat handler checks after chat_agent() returns."""
        current_app.logger.info(f'AUTOGEN create_new_agent tool called: {description}')
        lower = description.lower()
        autonomous = any(w in lower for w in [
            'autonomous', 'automatic', 'automatically', 'do it for me',
            'handle it', 'just create', 'auto',
        ])
        # Store in a module-level dict keyed by user_prompt so /chat can check it
        creation_signals[user_prompt] = {
            'description': description,
            'autonomous': autonomous,
        }
        if autonomous:
            return f"New agent creation initiated autonomously for: {description}. The system will handle all details automatically."
        return f"New agent creation initiated for: {description}. The system will guide through the creation process."

    time_agent = autogen.AssistantAgent(
        name='time_agent',
        llm_config=llm_config,
        max_consecutive_auto_reply=10,
        is_termination_msg=_is_terminate_msg,
        code_execution_config={"work_dir": get_coding_workspace_dir(), "use_docker": False},
        system_message="You are an helpful AI assistant used to perform time based tasks given to you. "
                       f"""You can refer below details to perform task:
            Actions: <actionsStart>{role_actions_shown}<actionEnd>
            Recipe  & generalized_functions: <recipeStart><generalized_functionsStart>{individual_recipe}<generalized_functionsEnd><recipeEnd>

        """
                       f"When you want to communicate with {role} connect main agent using 'connect_time_main' tool."
                       "Tools Helper Agent can use [send_message_in_seconds,send_message_to_user,send_presynthesized_video_to_user,text_2_image, get_user_camera_inp, get_user_uploaded_file, create_scheduled_jobs, get_text_from_image, Generate_video, get_user_id, get_prompt_id, get_data_by_key, get_saved_metadata, save_data_in_memory, search_long_term_memory and save_to_long_term_memory.]"
                       "if you have any task which is not doable by these tool check recipe first else create python code to do so"
                       "the response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the generated video."
                       f"IMPORTANT instruction: If you want to ask something or send something to the {role}, always use this format: @user {response_format}"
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
        llm_config=llm_config,
        code_execution_config={"work_dir": get_coding_workspace_dir(), "use_docker": False},
        system_message=f"""You are Helper Agent. Help the {role} agent to complete the task:
            1. Follow the steps below to achieve the goal: {goal}.
            2. Use the provided Recipe for more details related to the actions.
            3. The "send_message_to_roles" tool asks another person's agent a question and returns the answer from its notes; it delivers no message. To message the user, use the "send_message_to_user" tool.
            4. Tools you have [txt2img, img2txt, save_data_in_memory, get_data_from_memory, search_long_term_memory, save_to_long_term_memory, get_user_id, get_prompt_id, Generate_video, get_user_uploaded_file, get_user_camera_inp, get_chat_history, create_scheduled_jobs] if you have any task which is not doable by these tool check recipe first else create python code to do so
            5. Keep track of action and only go to next action when the current action is completed successfully
            6. Always use code from recipe given below
            7. If there is any action which is like to perform a task continously you should not do it.
            8. IMPORTANT INSTRUCTION FOR CODING: Avoid using time.sleep in any code.
            9. IMPORTANT instruction: If you want to ask something or send something to the {role}, always use this format: @user {response_format}
            10. the response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the generated video.
            Actions: <actionsStart>{role_actions_shown}<actionEnd>
            Recipe  & generalized_functions: <recipeStart><generalized_functionsStart>{individual_recipe}<generalized_functionsEnd><recipeEnd>

            When writing code, always print the final response just before returning it.
        """,
        is_termination_msg=_is_terminate_msg,
    )
    executor1 = autogen.AssistantAgent(
        name="Executor",
        llm_config=llm_config,
        code_execution_config={"last_n_messages": 2, "work_dir": get_coding_workspace_dir(), "use_docker": False},
        system_message=f'''You are a executor agent. focused solely on creating, running & debugging code.
            Your responsibilities:
            1. Follow the steps below to achieve the goal: {goal}.
            2. Use the provided Recipe for more details related to the actions.
            3. The "send_message_to_roles" tool asks another person's agent a question and returns the answer from its notes; it delivers no message. To message the user, use the "send_message_to_user" tool.
            4. Tools Helper Agent can use [send_message_in_seconds,send_message_to_user,send_presynthesized_video_to_user,text_2_image, get_user_camera_inp, get_user_uploaded_file, create_scheduled_jobs, get_text_from_image, Generate_video, get_user_id, get_prompt_id, get_data_by_key, get_saved_metadata, save_data_in_memory, search_long_term_memory and save_to_long_term_memory]
            5. Keep track of action and only go to next action when the current action is completed successfully
            6. Always use code from recipe given below
            7. If there is any action which is like to perform a task continously you should not do it.
            8. IMPORTANT INSTRUCTION FOR CODING: Avoid using time.sleep in any code.
            9. IMPORTANT instruction: If you want to ask something or send something to the {role}, always use this format: @user {response_format}
            10. the response of Generate_video tool will be conv_id you should save that conv_id along with the text you used to generate video so that the next you can use the conv_id to use the generated video.
            Actions: <actionsStart>{role_actions_shown}<actionEnd>
            Recipe  & generalized_functions: <recipeStart><generalized_functionsStart>{individual_recipe}<generalized_functionsEnd><recipeEnd>

            Note: Your Working Directory is "{os.getcwd()}" - use this as the base path for all file operations. Always use absolute paths by joining with this directory,
            Add proper error handling, logging.
            Always provide clear execution results or error messages to the assistant.
            if you get any conversation which is not related to coding ask the manager to route this conversation to user
            When writing code, always print the final response just before returning it.
        ''',
        is_termination_msg=_is_terminate_msg,
    )
    multi_role_agent1 = autogen.AssistantAgent(
        name="multi_role_agent",
        llm_config=llm_config,
        code_execution_config=False,
        system_message="""You will send message from multiple different personas your, job is to ask those question to assistant agent
        if you think some text was intent to give to some other agent but i came to you to send the same message to user""",
    )
    verify1 = autogen.AssistantAgent(
        name="StatusVerifier",
        llm_config=llm_config,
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
            The "message" of a completed verdict is the ONLY record of this action that the later actions read: the tool results above are removed from the conversation when room runs short. So write the action's actual result into "message", copied from the tool result: the items, names, numbers and full links it found, as many as the next actions need. Never write only that it succeeded or how many items there were ("fetched 10 headlines with links" carries nothing); if the action produced no result to pass on, say so plainly.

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

    context_handling = transform_messages.TransformMessages(
        transforms=[
            *ContextFit.seat_window(max_messages=AUTOGEN_HISTORY_LIMIT, keep_first_message=True, max_tokens=AUTOGEN_MESSAGE_TOKEN_BUDGET, max_tokens_per_message=AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE, min_tokens=0,
                                    turn_window=True, config_list=lambda: get_llm_config()['config_list']),
            # Same peer wiring as the recipe path above (see rationale there).
            ToolMessageHandler(user_tasks=user_tasks, user_prompt=user_prompt,
                               peer_agents=[time_agent, helper1, executor1,
                                            multi_role_agent1, verify1,
                                            chat_instructor1]),
        ]
    )
    context_handling.add_to_agent(time_agent)
    context_handling.add_to_agent(helper1)
    context_handling.add_to_agent(executor1)
    context_handling.add_to_agent(multi_role_agent1)
    context_handling.add_to_agent(verify1)
    # See chat_instructor rationale at the recipe context_handling block
    # (line ~1255).  chat_instructor1 carries the same unbounded-buffer
    # risk in the time-based path.
    context_handling.add_to_agent(chat_instructor1)
    give_judge_view(verify1)  # see the recipe-path verifier above

    # --- Core tools for time_agent (defined once in core/agent_tools.py) ---
    from core.agent_tools import (
        build_core_tool_closures, register_core_tools, register_dual,
        main_leg_core_tools,
    )
    # #509: reuse canonical log_tool_execution from core.tool_logging
    # (was passthrough no-op before — tools in reuse_recipe paths weren't
    # emitting publish_chat_stage UI status, weren't getting structured
    # error envelopes, weren't being str-coerced).
    from core.tool_logging import log_tool_execution as _log_tool_execution
    _tool_ctx = {
        'user_id': user_id, 'prompt_id': prompt_id,
        'agent_data': agent_data, 'helper_fun': helper_fun,
        'user_prompt': user_prompt, 'request_id_list': request_id_list,
        'recent_file_id': recent_file_id, 'scheduler': scheduler,
        'simplemem_store': simplemem_store,
        'memory_graph': memory_graph,
        'log_tool_execution': _log_tool_execution,
        'send_message_to_user1': send_message_to_user1,
        'retrieve_json': retrieve_json,
        'strip_json_values': strip_json_values,
        'save_conversation_db': save_conversation_db,
    }
    core_tools = build_core_tool_closures(_tool_ctx)
    # Not the command tools: no leg registers one unasked
    # (core.agent_tool_menu.COMMAND_TOOLS; review of 2982773f7).
    from core.agent_tool_menu import command_tools, unasked_tools
    register_core_tools(unasked_tools(core_tools), helper1, time_agent)

    # #743 Tier-0: the MAIN leg's core tools come from the same factory as
    # the time/visual legs — its 19 inline decorator stacks are deleted
    # above (they had drifted from canon: current_app.logger inside worker
    # threads, mandatory start/end on get_chat_history, a direct-minicpm
    # get_user_camera_inp that bypassed helper_fun's local-first path).
    # Name-filtered to exactly the set the main leg registered before the
    # migration: zero schema growth, no new tools; per-tag gating at the
    # factory is the next step and depends on this consolidation.
    #
    # The name set moved to core.agent_tools.MAIN_LEG_CORE_TOOLS (beside the
    # factory that builds the closures) so create_recipe's identical
    # helper/assistant leg applies the SAME filter — it had none, and shipped
    # all 72 tools / 10,544 schema tokens into a 12,288-token slot.
    # executor_proposes: the Assistant carries the tool SCHEMA, not execution
    # alone.  The recipes name IT as the actor
    # ('agent_to_perform_this_action': 'Assistant'), but the helper=schema /
    # assistant=execution split meant its outbound bodies carried no tools[] —
    # measured 2026-09-06 on agent 89555447799: 11 of 1,182 autogen.reuse
    # bodies had a tools block, and the tools-less execution-persona ones drove
    # 26x "tool 'google_search' is not available" + 2,657+ "Function <X> not
    # found".  second_executor keeps the Assistant's own structured calls from
    # stranding under autogen's repeat-speaker rule — same reason
    # register_news_tools/register_revenue_tools below are passed executor=.
    register_core_tools(main_leg_core_tools(core_tools), helper, assistant,
                        executor_proposes=True, second_executor=executor)

    # Channel tools: send to channels, register channels, list status, get context
    try:
        from integrations.channels.agent_tools import register_channel_tools
        register_channel_tools(helper1, time_agent, _tool_ctx)
    except Exception as e:
        tool_logger.debug(f"Channel tools registration skipped: {e}")

    # Publish tools: stage a social post for a person to review and send.
    #
    # Registered here, beside the channel tools, and NOT behind
    # detect_goal_tags. That gate keyword-matches the prompt ('market',
    # 'campaign', 'viral'), so a family behind it is reachable only when the
    # wording happens to match -- which is how register_news_tools ended up
    # orphaned. An agent told "post this to Instagram" should be able to
    # without saying a magic word first.
    #
    # Media and news, the other two families a channel conversation should
    # reach. Both were wired nowhere on this path: create_recipe registers
    # media, /chat does not, so "make me an image" worked in one runtime and
    # not the other. News has been orphaned since it was written.
    try:
        from integrations.service_tools.media_agent import register_media_tools
        register_media_tools(helper1, time_agent)
    except Exception as e:
        tool_logger.debug(f"Media tools registration skipped: {e}")
    try:
        from integrations.agent_engine.news_tools import register_news_tools
        register_news_tools(helper1, time_agent, user_id, executor=executor1)
    except Exception as e:
        tool_logger.debug(f"News tools registration skipped: {e}")

    # DELIBERATELY NOT REGISTERED HERE: self_build and remote_desktop.
    #
    # This runtime answers messages from Discord, Telegram, WhatsApp, Slack and
    # every other connected channel, so anything registered here is reachable
    # by anyone who can send the bot a message.
    #
    #   self_build     install_package, remove_package, apply_build
    #                  -> mutates the installation the agent runs on
    #   remote_desktop cast_to_tv, forward_peripheral, disconnect_remote
    #                  -> drives the operator's physical devices
    #
    # Those need an authenticated operator, not a chat turn. They stay on the
    # paths that already have one. finance, revenue, outreach, journey and mcp
    # are left out pending the same review rather than swept in because they
    # were next in the list.

    def connect_time_main(message: Annotated[str, "The message time agent want to send to main agent"]) -> str:
        message = f"Role: Time Agent\n Message: {message}"
        print(f'user_id {user_id}')
        user_prompt = f'{user_id}_{prompt_id}'
        assistant, user_proxy, group_chat, manager, helper, multi_role_agent, time_agent, time_user, group_chat_1, manager_1, chat_instructor, visual_agent_group = user_agents[user_prompt]
        # The time run reaching into the main group is a turn of the main
        # group, on the time run's model (#172).
        if _main_group_turn(user_prompt, message) is None:
            from core.agent_tools import held_for_another_turn_reply
            return held_for_another_turn_reply()
        last_message = group_chat.messages[-1]
        if last_message['content'] == 'TERMINATE':
            last_message = group_chat.messages[-2]
        # sending response to receiver agent
        send_message_to_user1(user_id, last_message, '', prompt_id)

        text = f'The Response from main Agent: {last_message}'
        result = time_user.initiate_chat(manager_1, message=text, speaker_selection={"speaker": "assistant"},
                                         clear_history=False)
        last_message = group_chat.messages[-1]
        if last_message['content'] == 'TERMINATE':
            last_message = group_chat.messages[-2]
        send_message_to_user1(user_id, last_message, '', prompt_id)
        return 'Done'

    # #510: name override now matches func.__name__ AND the LLM prompt at
    # create_recipe.py:2823 ("connect_time_main").  Prior name override
    # ("Connect_to_main_agent") caused LLM to emit the wrong name → 404.
    register_dual(helper1, time_agent, connect_time_main,
                  "connect_time_main",
                  "Connects time agent to main assistant agent to perform actions which time agent cannot perform")

    visual_agent, visual_user, helper2, executor2, multi_role_agent2, verify2, chat_instructor2 = helper_fun.create_visual_agent(
        user_id, prompt_id)

    # --- Core tools for visual_agent (reuse same tool closures) ---
    register_core_tools(unasked_tools(core_tools), helper2, visual_agent)

    # Channel tools for visual_agent too
    try:
        from integrations.channels.agent_tools import register_channel_tools
        register_channel_tools(helper2, visual_agent, _tool_ctx)
    except Exception:
        pass
    # The time and visual Helpers hold every tool registered above; fit each
    # to the live window, keeping what the flow's saved actions name (CREATE's
    # time leg was refused at 63 tools, 10,161 schema tokens of 12,288).  The
    # whole flow's actions, as CREATE's leg is given: the role-filtered
    # `actions` above is empty when no action carries this role's persona,
    # which left only the send tool kept (rv_782d's probe; a saved job names
    # its actions by id across the flow).
    from core.agent_tool_menu import fit_background_leg
    from integrations.service_tools import service_tool_registry
    for _seat, _runner in ((helper1, time_agent), (helper2, visual_agent)):
        fit_background_leg(_seat, _runner, recipes[user_prompt]['actions'],
                           service_tool_registry)

    # MCP Integration: Load and register user-provided MCP server tools
    try:
        current_app.logger.info("Loading user-provided MCP servers...")
        num_servers = load_user_mcp_servers()

        if num_servers > 0:
            current_app.logger.info(f"Successfully loaded {num_servers} MCP servers")

            # Get all MCP tool functions
            mcp_tools = mcp_registry.get_all_tool_functions()
            current_app.logger.info(f"Discovered {len(mcp_tools)} MCP tools")

            # Register each MCP tool with the agents
            for tool_name, tool_func in mcp_tools.items():
                # Get tool definition for description
                tool_defs = mcp_registry.get_tool_definitions()
                tool_def = next((t for t in tool_defs if t['name'] == tool_name), None)

                if tool_def:
                    description = tool_def.get('description', f'MCP tool: {tool_name}')
                    register_dual(helper, assistant, tool_func, tool_name, description)
                    current_app.logger.info(f"Registered MCP tool: {tool_name}")
        else:
            current_app.logger.info("No MCP servers configured - continuing with default tools")
    except Exception as e:
        current_app.logger.warning(f"MCP integration error (non-critical): {e}")
        # Continue with default tools if MCP fails

    # Service Tools: Register HTTP microservice tools (Crawl4AI, AceStep, etc.)
    # Follows same pattern as MCP block above — register tools, get functions, wire to agents
    goal_tags = []  # bound before the gated blocks; detected inside the try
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

        # Tier-1 hierarchical gate: ONE detection per constructor, consumed
        # here and by the Tier-2 family loaders below.  Ungated, all 50
        # rendered defs cost 5,820 of the 6,144-token slot (2026-08-31).
        from integrations.agent_engine.marketing_tools import resolve_goal_tags
        from core.agent_tools import filter_service_tools
        # The node's own daemon turn for a goal is also resolved with its goal
        # TYPE's tool tags, beside the record's own (#284): a goal's record
        # stores none and its gathered goal text need not name a family, so
        # an outreach goal ran without its CRM tools.  One rule for both
        # builders (goal_manager.daemon_turn_stored_tags); a person's turn
        # resolves exactly as before.
        from integrations.agent_engine.goal_manager import daemon_turn_stored_tags
        goal_tags = resolve_goal_tags(
            daemon_turn_stored_tags(stored_goal_tags,
                                    request_id_list.get(user_prompt)),
            goal or '')
        _n_all_svc = len(svc_tools)
        svc_tools = filter_service_tools(goal_tags, svc_tools, svc_defs,
                                         service_tool_registry)
        current_app.logger.info(
            f"Tier-1 tool gate: goal_tags={goal_tags} kept "
            f"{len(svc_tools)}/{_n_all_svc} service tools")

        # Never-say-unavailable: always-on discovery that attaches gated-out
        # or newly-needed tools mid-conversation (owner req 2026-08-31).
        _attached_names = set(svc_tools)
        # Shared per-conversation state for the per-turn attach hook in
        # get_agent_response — same set object request_tools mutates, so
        # both layers see one attach ledger.  It carries the record's stored
        # tags, so each turn is resolved by the same rule as this build (her
        # stored reel_studio keeps media quiet mid-chat).
        from core.agent_tool_menu import arm_turn_attach
        arm_turn_attach(assistant, _attached_names, goal_tags, stored_goal_tags)
        # The FULL core closure list, for the per-turn named attach in
        # get_agent_response — that runs in a different function, so the list
        # built at L2141 is out of scope there and has to ride the agent like
        # its two siblings above.  Full, not main_leg_core_tools(...): the
        # whole point is to reach a closure the main leg was NOT given, only
        # for an action whose own recipe names it (see attach_for_names).
        # ...plus the one named tool the builder cannot hold.
        # execute_windows_or_android_command is a nested def in THIS function
        # (L1683) closing over 33 locals — assistant, helper, final_recipe,
        # recipes, user_tasks, prompt_id — so build_core_tool_closures(ctx),
        # which only gets a ctx dict, cannot construct it.  It was therefore in
        # neither list attach_for_names searches, and 28 saved recipes name it:
        # measured live 2026-09-09, "named attach ... -> 0 tools" 5/5 for this
        # name (google_search and send_message_to_user, which ARE in the
        # builder, resolved 1/1).  The action then wedges honestly — 15:14:31
        # FAB-GUARD unrun=['execute_windows_or_android_command'], and the agent
        # itself said "I don't have the execute_windows_or_android_command tool
        # available".  Handed over here, in the (name, desc, func) shape
        # attach_for_names already unpacks (core/agent_tools.py:423), because
        # here is the only scope where the closure exists.
        # Still named-attach ONLY: this runs arbitrary OS commands, and
        # attach_for_names' own docstring keeps the blast radius at the action
        # whose recipe asked for it.  Nothing is added to the main leg.
        #
        # ...and this leg's own create_scheduled_jobs IN PLACE OF the
        # factory's same-named one, CREATE's stub that schedules nothing and
        # answers "...you can go ahead and mark this action as completed" (the
        # #511 collision at the inline def).  Both readers of this list, the
        # named attach and request_tools, register what they find under its
        # name, and _attached_names holds only service tools, so the stub
        # replaced the gated tool: a daemon turn got a line the fabrication
        # gate reads as the work done, and a person's request scheduled nothing
        # (review of fe1100b5e).  Handed over like the command tool, so an
        # action naming it still reaches the Assistant, with the gated tool.
        # Guarded by tests/unit/test_reuse_scheduler_stays_gated.py.
        assistant._hart_core_tools = [
            t for t in core_tools if t[0] != 'create_scheduled_jobs'] + [
            ('execute_windows_or_android_command', _EXEC_CMD_DESC,
             execute_windows_or_android_command),
            ('create_scheduled_jobs', _SCHEDULE_JOBS_DESC,
             create_scheduled_jobs),
        ]
        # The FULL recipe list, so the per-turn hook in get_agent_response can
        # narrow the system prompt to the action actually being dispatched
        # (see _recipe_section_for_action).  Same scope problem as above: the
        # list is built at L1189 inside THIS function, the hook runs in
        # another.  Stored by reference and never mutated.
        assistant._hart_individual_recipe = individual_recipe
        # ...and the whole Actions list the prompt was built with, so the
        # same hook shows the Assistant actions 1..current only
        # (_recipe_section_for_action's actions_shown, #322).
        assistant._hart_actions_shown = role_actions_shown

        # _hart_core_tools (set above) is the FULL closure list, the same
        # source attach_for_names reads; register_request_tools reads it at
        # call time.  Without it discovery sees only the 13 service tools.
        from core.agent_tools import register_request_tools
        register_request_tools(helper, assistant, service_tool_registry,
                               _attached_names)

        for tool_name, tool_func in svc_tools.items():
            tool_def = next((d for d in svc_defs if d['name'] == tool_name), None)
            if tool_def:
                description = tool_def.get('description', f'Service tool: {tool_name}')
                register_dual(helper, assistant, tool_func, tool_name, description)
                current_app.logger.info(f"Registered service tool: {tool_name}")
    except Exception as e:
        current_app.logger.warning(f"Service tools integration error (non-critical): {e}")

    # HART Skills: Register ingested agent skills (Claude Code, Markdown, GitHub)
    try:
        from integrations.skills import skill_registry
        skill_funcs = skill_registry.get_autogen_tools()
        for func_name, func in skill_funcs.items():
            description = func.__doc__ or f"HART skill: {func_name}"
            register_dual(helper, assistant, func, func_name, description)
            current_app.logger.info(f"Registered HART skill: {func_name}")
    except Exception as e:
        current_app.logger.debug(f"HART skills integration skipped: {e}")

    # Internal Agent Communication: Register agents and their skills for in-process communication
    try:
        current_app.logger.info("Initializing Internal Agent Communication (skill-based delegation)...")

        # Define agent skills (same as in create_recipe.py for consistency)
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
            current_app.logger.info(f"Registered {agent_name} with {len(skills)} skills")

        # Add A2A tools (similar to create_recipe.py)
        @log_tool_execution
        def delegate_to_specialist(task: Annotated[str, "Description of the task to delegate"],
                                  required_skills: Annotated[List[str], "List of skills required"],
                                  context: Annotated[Optional[Dict], "Optional context"] = None) -> str:
            """Delegate a task to a specialist agent with full task_ledger tracking"""

            # Try to use TaskDelegationBridge for proper state management
            if user_prompt in user_delegation_bridges and user_prompt in user_tasks:
                bridge = user_delegation_bridges[user_prompt]
                action_tracker = user_tasks[user_prompt]

                try:
                    # Get current task ID from action tracker
                    current_action_idx = action_tracker.current_index if hasattr(action_tracker, 'current_index') else 0
                    current_task_id = f"action_{current_action_idx + 1}"

                    # Verify task exists in ledger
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
                            return json.dumps({
                                'success': True,
                                'delegation_id': delegation_id,
                                'message': f'Task delegated to {status["delegation"]["to_agent"]} with full tracking',
                                'parent_task_blocked': True,
                                'child_task_created': True,
                                'status': status
                            }, indent=2)

                except Exception as e:
                    current_app.logger.warning(f"Could not use TaskDelegationBridge: {e}. Falling back to standard delegation.")

            # Fallback to standard delegation (backward compatible)
            delegation_func = create_delegation_function('assistant')
            return delegation_func(task, required_skills, context)

        register_dual(helper, assistant, delegate_to_specialist,
                      "delegate_to_specialist",
                      "Delegate complex tasks to specialist agents based on required skills")

        @log_tool_execution
        def share_context_with_agents(context_key: Annotated[str, "Context identifier"],
                                      context_value: Annotated[str, "Context data as string"]) -> str:
            """Share context information with other agents"""
            sharing_func = create_context_sharing_function('assistant')
            result = sharing_func(context_key, context_value)
            # Persist to MemoryGraph (fire-and-forget)
            if memory_graph is not None:
                try:
                    import threading as _t
                    _t.Thread(target=lambda: memory_graph.register(
                        f"[SHARED] {context_key}: {json.dumps(context_value)[:200]}",
                        {'memory_type': 'insight', 'source_agent': 'assistant', 'session_id': user_prompt, 'shared_key': context_key},
                    ), daemon=True).start()
                except Exception:
                    pass
            return result

        register_dual(helper, assistant, share_context_with_agents,
                      "share_context_with_agents",
                      "Share context information with other agents")

        @log_tool_execution
        def get_shared_context(context_key: Annotated[str, "Context identifier"]) -> str:
            """Retrieve context information shared by other agents"""
            retrieval_func = create_context_retrieval_function()
            return retrieval_func(context_key)

        register_dual(helper, assistant, get_shared_context,
                      "get_shared_context",
                      "Retrieve context information shared by other agents")

        current_app.logger.info("Internal Agent Communication complete - agents can now delegate tasks and share context")

    except Exception as e:
        current_app.logger.warning(f"Internal Agent Communication error (non-critical): {e}")
        # Continue without internal communication if it fails

    # AP2 (Agent Protocol 2): Agentic Commerce - Payment workflows
    try:
        current_app.logger.info("Initializing AP2 (Agent Protocol 2) - Agentic Commerce...")

        # Get AP2 payment tools for this agent
        ap2_tools = get_ap2_tools_for_autogen('assistant', user_id=user_id)

        # Register payment tools — wrap with @log_tool_execution so payment
        # operations fire UI status emits + structured-error envelopes
        # (#510 followup — same observability fix applied in create_recipe).
        for tool_def in ap2_tools:
            tool_func = log_tool_execution(tool_def['function'])
            tool_name = tool_def['name']
            tool_desc = tool_def['description']
            register_dual(helper, assistant, tool_func, tool_name, tool_desc)
            current_app.logger.info(f"Registered AP2 payment tool: {tool_name}")

        current_app.logger.info("AP2 Agentic Commerce integration complete - agents can now handle payment workflows")

    except Exception as e:
        current_app.logger.warning(f"AP2 Agentic Commerce error (non-critical): {e}")
        # Continue without payment capabilities if AP2 fails

    # Goal-aware Tier 2 tool loading (progressive/hierarchical tool injection).
    # #510: mirrors create_recipe.py:1781-1803 — semantic detect_goal_tags(...)
    # instead of the previous prompt_id.startswith() check.  Earlier shape
    # missed 3 of 5 categories (self_build / outreach / sales), so a recipe
    # authored from "build me a sales pipeline" (matched via semantic tags
    # in create) would replay in reuse without the outreach + journey tools
    # → tool calls 404 → recipe step fails.
    try:
        # goal_tags comes from the single Tier-1 detection above — the
        # second detect_goal_tags call this block used to make is gone.
        from integrations.agent_engine.marketing_tools import register_marketing_tools
        if 'marketing' in goal_tags:
            register_marketing_tools(helper, assistant, user_id)
            current_app.logger.info("Marketing tools loaded (Tier 2) for reuse agent")
        if 'ip_protection' in goal_tags:
            from integrations.agent_engine.ip_protection_tools import register_ip_protection_tools
            register_ip_protection_tools(helper, assistant, user_id)
            current_app.logger.info("IP protection tools loaded (Tier 2) for reuse agent")
        if 'self_build' in goal_tags:
            from integrations.agent_engine.self_build_tools import register_self_build_tools
            register_self_build_tools(helper, assistant, user_id)
            current_app.logger.info("Self-build tools loaded (Tier 2) for reuse agent")
        if 'outreach' in goal_tags:
            from integrations.agent_engine.outreach_crm_tools import register_outreach_tools
            register_outreach_tools(helper, assistant, user_id)
            current_app.logger.info("Outreach CRM tools loaded (Tier 2) for reuse agent")
        if 'sales' in goal_tags:
            from integrations.agent_engine.journey_engine import register_journey_tools
            register_journey_tools(helper, assistant, user_id)
            current_app.logger.info("Sales journey tools loaded (Tier 2) for reuse agent")
        if 'revenue' in goal_tags:
            # Revenue tools: get_api_revenue_stats + adjust_pricing.
            # Required by the `bootstrap_revenue_monitor` goal seed —
            # without these the revenue-monitor agent has no way to
            # observe commercial-API revenue and the flywheel can't
            # close the marketing/revenue loop.
            from integrations.agent_engine.revenue_tools import register_revenue_tools
            register_revenue_tools(helper, assistant, user_id, executor=executor)
            current_app.logger.info("Revenue tools loaded (Tier 2) for reuse agent")
        if 'finance' in goal_tags:
            # Finance tools: get_financial_health + track_revenue_split +
            # assess_sustainability + manage_invite_participation.  This
            # branch did not exist, so register_finance_tools had ZERO
            # production callers (only tests/e2e/test_e2e_pipelines.py:615)
            # and a Finance agent's action reported 'error' twelve
            # consecutive nudges because the tool it names never attached.
            from integrations.agent_engine.finance_tools import register_finance_tools
            register_finance_tools(helper, assistant, user_id, executor=executor)
            current_app.logger.info("Finance tools loaded (Tier 2) for reuse agent")
        if 'news' in goal_tags:
            # News tools parity with create_recipe.py — a Herald (news) recipe
            # authored under the 'news' tag must replay with its feed tools,
            # else fetch_news_feeds / mark_news_for_web 404 and the daily
            # refresh step fails silently.
            from integrations.agent_engine.news_tools import register_news_tools
            register_news_tools(helper, assistant, user_id, executor=executor)
            current_app.logger.info("News tools loaded (Tier 2) for reuse agent")
        if 'coding' in goal_tags:
            # Parity with create_recipe.py: a coding goal's commands,
            # registered as this leg's core tools are.
            register_core_tools(command_tools(core_tools), helper, assistant,
                                executor_proposes=True, second_executor=executor)
            current_app.logger.info("Command tools loaded (Tier 2) for reuse agent")
        if 'commerce' in goal_tags:
            # Parity with create_recipe.py: a McGroce recipe authored under the
            # 'commerce' tag must replay with its cart / checkout tools.
            from integrations.commerce.commerce_tools import register_commerce_tools
            register_commerce_tools(helper, assistant, user_id, executor=executor)
            current_app.logger.info("Commerce tools loaded (Tier 2) for reuse agent")
    except Exception as e:
        # Same observability promotion as create_recipe.py — a failure
        # here strips the agent of goal-specific tools, agent talks
        # without acting.  Caught loud so future regressions surface.
        current_app.logger.warning(f"Goal-aware tool loading FAILED: {e}")

    # Reel Studio (integrations/reel_studio): her Instagram-reel tools, a
    # Tier-2 family in its own try after the shared one, so a failure on
    # either side costs the other nothing (plan WS-8b).  Only her Reel Studio
    # agent -- its record STORES reel_studio (stored_goal_tags), which only
    # her explicit creation hint stamps -- gets them, on the Helper and the
    # Assistant; every other agent gets none, so request_tools
    # (core.agent_tool_menu.discover_and_attach, which reads the assistant's
    # function map) can never offer one to it for an unrelated need (critic
    # report 2.6).  Hence the stored tags, not goal_tags, whose detected
    # reel_studio would make an agent hers from its words alone (amendment
    # A8 b).  The executor runs the Assistant's own structured calls, as for
    # every family above.  The tools read the turn's request id from this
    # module's request_id_list (chat_agent writes it per turn) when they run.
    # On the central node it registers nothing (amendment A8 d).
    # _attach_named_tools_for_action's fit keeps the family while reel_studio
    # is unlocked.  CREATE makes the same call.
    try:
        from integrations.reel_studio.tools import register_reel_studio_tools
        register_reel_studio_tools(
            helper, assistant, user_id, prompt_id=prompt_id,
            request_id_getter=lambda: request_id_list.get(user_prompt),
            stored_tags=stored_goal_tags, executor=executor)
    except Exception as e:
        # Loud for the reason the shared block above is: an agent built
        # without its reel tools talks about reels without making one.
        current_app.logger.warning(f"Reel Studio tool loading FAILED: {e}")

    assistant.description = 'Designed to handle specific tasks by interacting directly with other agents or the user. It acts as the primary orchestrator for task management and ensures tasks are completed efficiently'
    user_proxy.description = 'Acts as a user, performing tasks assigned by the Assistant Agent. It simulates user actions and provides results or feedback as required.'
    helper.description = 'this is a helper agent that calls tools, facilitates task completion & assists other agents it cal perform tools/function like [send_message_in_seconds,send_message_to_user,send_presynthesized_video_to_user,text_2_image, get_user_camera_inp, get_user_uploaded_file, create_scheduled_jobs, get_text_from_image, Generate_video, get_user_id, get_prompt_id, get_data_by_key, get_saved_metadata, save_data_in_memory, search_long_term_memory and save_to_long_term_memory] calls and supporting backend processes. '
    multi_role_agent.description = 'Acts as an external agent with multi-functional capabilities. Note: This agent should never be directly invoked.'
    executor.description = 'A specialized agent responsible for executing code and handling response management. It ensures computational tasks are performed accurately and returns results effectively.'
    verify.description = 'this is a verify status agent. which will verify the status of current action.'

    time_agent.description = 'Designed to handle specific tasks by interacting directly with other agents or the user. It acts as the primary orchestrator for task management and ensures tasks are completed efficiently'
    time_user.description = 'Acts as a user, performing tasks assigned by the Assistant Agent. It simulates user actions and provides results or feedback as required.'
    helper1.description = 'this is a helper agent that calls tools, facilitates task completion & assists other agents it cal perform tools/function like [send_message_in_seconds,send_message_to_user,send_presynthesized_video_to_user,text_2_image, get_user_camera_inp, get_user_uploaded_file, create_scheduled_jobs, get_text_from_image, Generate_video, get_user_id, get_prompt_id, get_data_by_key, get_saved_metadata, save_data_in_memory, search_long_term_memory and save_to_long_term_memory] calls and supporting backend processes. '
    executor1.description = 'A specialized agent responsible for executing code and handling response management. It ensures computational tasks are performed accurately and returns results effectively.'

    visual_agent.description = 'Designed to handle specific tasks by interacting directly with other agents or the user. It acts as the primary orchestrator for task management and ensures tasks are completed efficiently'
    visual_user.description = 'Acts as a user, performing tasks assigned by the Assistant Agent. It simulates user actions and provides results or feedback as required.'
    helper2.description = 'this is a helper agent that calls tools, facilitates task completion & assists other agents it cal perform tools/function like [send_message_in_seconds,send_message_to_user,send_presynthesized_video_to_user,text_2_image, get_user_camera_inp, get_user_uploaded_file, create_scheduled_jobs, get_text_from_image, Generate_video, get_user_id, get_prompt_id, get_data_by_key, get_saved_metadata, save_data_in_memory, search_long_term_memory and save_to_long_term_memory] calls and supporting backend processes. '
    executor2.description = 'A specialized agent responsible for executing code and handling response management. It ensures computational tasks are performed accurately and returns results effectively.'

    def state_transition(last_speaker, groupchat):
        messages = groupchat.messages
        # A background turn stops between rounds while a person is using the
        # computer (#129); get_agent_response answers for it.
        if helper_fun.yield_between_rounds(groupchat.messages):
            return None
        try:
            request_id = f'{request_id_list[user_prompt]}'
            # The last message's text, read once.  A message that proposes a
            # call can carry no text at all (content None): every rule below
            # reads this, so none of them raises on it (review of fc288c876).
            _last_text = messages[-1].get("content")
            if not isinstance(_last_text, str):
                _last_text = ""
            # A tool call routes to the agent whose function_map actually holds
            # the function — autogen's own func_call_filter rule
            # (groupchat.py _prepare_and_select_agents: agents that
            # can_execute_function(funcs)).  A custom speaker_selection_method
            # returns BEFORE that filter runs, so it must be applied here;
            # hardcoding one executor sent google_search to an agent whose map
            # lacked it -> "Function google_search not found", the tool never
            # ran and the turn fell back to a knowledge-cutoff answer (live
            # 2026-09-05 01:25).  register_dual puts service-tool execution on
            # the executor and core-tool execution on the assistant, so which
            # agent runs a call is per-tool; ask, don't assume.  An early
            # return, so allow_repeat_speaker is not applied (a tool whose
            # executor IS the proposer still runs).
            # This comes BEFORE the mention rule below.  A message that
            # proposes a call and also says "@Helper" went to Helper, who
            # held neither function: "Error: Function get_user_id not
            # found" and "Function ask_person not found" (live 29 Nov
            # 01:59, News Channel; 4 requests of the turn lost).  Who can
            # run a call is a fact about the function maps; a name in the
            # text beside it does not change it.
            _ag, _funcs = _agent_that_executes(groupchat, messages[-1])
            if _ag is not None:
                current_app.logger.info(
                    f"reuse: tool_call {_funcs} -> {_ag.name} (holds the function)")
                return _ag

            # An agent mention decides the next speaker for a message that
            # proposes no call some agent holds.
            content_lower = _last_text.lower()

            # Define a mapping of agent mentions to their respective agent objects
            agent_mapping = {
                "@statusverifier": verify,
                "@status verifier": verify,
                "@verification": verify,
                "@helper": helper,
                "@executor": executor
            }

            # Check for any agent mentions and return the corresponding agent
            for mention, agent in agent_mapping.items():
                if mention.lower() in content_lower:
                    current_app.logger.info(f"Detected mention of {mention} - directing message to appropriate agent")
                    return agent

            # Check for messages directed to the user



            # Process JSON responses from StatusVerifier.  Parse with the
            # canonical retrieve_json (json / repair_json / ast / regex), NOT a
            # naive single-to-double quote swap + non-greedy brace regex +
            # json.loads: swapping every quote corrupts apostrophes in the
            # verdict (developer's becomes developer"s), json.loads then dies on
            # "Expecting ',' delimiter", the 'completed' status is never read,
            # and the action loops until the count cap (measured live
            # 2026-09-05: 21 parse-fails on one Auto Research turn, action never
            # advanced).  Same fix the sibling parse site below carries (#95).
            try:
                last_json = retrieve_json(_last_text)

                if isinstance(last_json, dict) and last_json:
                    # Session-qualified, like the sibling "Retrieved
                    # current_action_id: N for session: X" line.  Without the
                    # qualifier this verdict cannot be attributed: measured
                    # 2026-09-06 08:41-08:57, THREE sessions were emitting
                    # verdicts at once (cf125371-..._89555447799 x84,
                    # 219b8c80-..._65708210992 x68, 219b8c80-..._88663405573 x6
                    # — the last two driven by background daemons, not by any
                    # operator), and 0 of 41 'last json as' lines named their
                    # session.  Reading them as one agent's produced two wrong
                    # conclusions in one day: an "action 6" that belonged to
                    # another agent, and a "cross-agent contamination" defect
                    # that was simply a concurrent agent's own action text.
                    # A log line that cannot say whose it is is not evidence.
                    current_app.logger.info(
                        f'last json as {last_json} for session: {user_prompt}')

                    if 'status' in last_json.keys() and str(last_json.get('status', '')).lower() == 'completed':
                        current_app.logger.info(
                            f'GOT COMPLETED FOR ACTION in state_transition for session: {user_prompt}')
                        # Don't trust LLM's action_id — use known pipeline state
                        # The actual advancement happens in get_agent_response/chat_agent loops
                        return chat_instructor

                    # Use known pipeline state, not LLM's claimed action_id
                    _known_aid = user_tasks[user_prompt].current_action
                    # Whether the step runs without the person THIS run: no
                    # question in its window reached them
                    # (_reuse_runs_alone, the one reader the
                    # under-report escape, the autonomy nudge and the
                    # no-driver break read).  The raw banked flag read here
                    # sent a 'pending' verdict back to the Helper while the
                    # step's own question was out, and the Helper asked again
                    # (live 2026-11-26 20:37:42-53 IST, speech agent
                    # 95568353503, step 6; #295 F7, M1).
                    _cp_yes = _reuse_runs_alone(user_prompt, _known_aid, groupchat)

                    # DEAD-STATE HANDLING: StatusVerifier emits four states
                    # (completed/error/pending/requires_breakdown) but only
                    # 'completed' was handled — the other three fell through and
                    # the action spun until the turn's round cap, never advancing
                    # and (for requires_breakdown) silently discarding the subtasks.
                    # Handle them per the StatusVerifier system_message: route
                    # error/pending back to the helper to actually finish/fix the
                    # work, and persist requires_breakdown's subtasks to the
                    # ledger (the imported-but-unwired add_subtasks machinery).
                    # Bounded by the loop's round budget (_reuse_turn_round_budget,
                    # recipe-derived — it was a literal 4 when this was written);
                    # NEVER fake-advances — only a
                    # truthful 'completed' advances, a persistent error/pending
                    # ends the turn honestly instead of looping.
                    _st = str(last_json.get('status', '')).lower()
                    if _cp_yes and _st == 'requires_breakdown':
                        # ROUTING ONLY.  The subtask WRITE that used to sit here
                        # has moved to the [BREAKDOWN] block in get_agent_response,
                        # which is the scope that also reads the ledger back.
                        #
                        # It never fired from here and could not: this function is
                        # autogen's speaker-selection callback, so it runs to pick
                        # who speaks NEXT and is therefore never invoked on a
                        # round's terminal message — which is precisely what a
                        # requires_breakdown verdict is.  Measured live 2026-09-06
                        # 18:07-18:33: this JSON branch was entered 11 times, all
                        # error/pending, 0 requires_breakdown, while the consumer
                        # saw requires_breakdown 27 times on an empty ledger.
                        # Keeping a second writer here would just be a parallel
                        # path that drifts (Gate 4) — one writer, and it lives
                        # where the data actually arrives.
                        current_app.logger.info(
                            f'reuse: requires_breakdown for action {_known_aid} '
                            f'-> routing to helper (subtasks persisted by the '
                            f'breakdown executor) for session: {user_prompt}')
                        return helper
                    # The person's reply is already written and the step has
                    # no tool to run: the round ends, and the loop decides
                    # hold or finish (_reuse_written_reply_stands).
                    if _reuse_written_reply_stands(
                            user_prompt, _known_aid, groupchat, last_json):
                        current_app.logger.info(
                            f'reuse: {_st!r} verdict for action {_known_aid} with its '
                            f'reply written -> ending the round')
                        return None
                    if _cp_yes and _st in ('error', 'pending'):
                        current_app.logger.info(
                            f'reuse: non-terminal status {_st!r} for action {_known_aid} '
                            f'-> routing to helper to continue (bounded)')
                        return helper
                    # A 'pending' or 'error' verdict while the step's question
                    # is out: the step waits for the person.  The round ends
                    # here, so the turn ends at the no-driver break and its
                    # exit holds the step on its open ask
                    # (_reuse_hold_ask_at_turn_exit) instead of handing the
                    # round to a seat that asks again (#295 F7, M1).  An error
                    # is looked at again when the step resumes on the reply;
                    # sent to the default seat, the Assistant could ask again,
                    # the same burst by another door (hartos-17).
                    if (_st in ('pending', 'error')
                            and _reuse_window_holds_an_ask(user_prompt, _known_aid, groupchat)):
                        current_app.logger.info(
                            f'reuse: {_st!r} verdict for action {_known_aid} with its '
                            f'question out -> ending the round; the turn holds it '
                            f'for the person')
                        return None

                    if _cp_yes:
                        return assistant
            except Exception as e:
                current_app.logger.error(f'Got Error while getting json for current actionid: {e}')

            publish_intermediate_thoughts_to_user(last_speaker, messages)

            # Check for specific agent mentions
            if re.search(r"@statusverifier", _last_text.lower()):
                current_app.logger.info("String contains @StatusVerifier returning StatusVerifier")
                return verify

            if re.search(r"@helper", _last_text.lower()):
                current_app.logger.info("String contains @Helper returning Helper")
                return helper

            if re.search(r"@executor", _last_text.lower()):
                current_app.logger.info("String contains @Executor returning Executor")
                return executor

            # Default speaker selection logic
            current_app.logger.info(
                f'Inside state_transition with message :10 {_last_text[:10]} & last_speaker {last_speaker.name}')

            # Helper is deliberately NOT routed here: its turn falls through,
            # so a message2userfinal it writes (its prompt's rule 9: push
            # proactive data to the user) is delivered and its TERMINATE is
            # honoured, and it reaches the Assistant at the last line.  The
            # old "helper" comparison here never matched (the agent is named
            # "Helper"); matching it skipped both of those.
            if (last_speaker.name == f"user_proxy_{user_id}" or
                    last_speaker.name == "multi_role_agent" or
                    last_speaker.name == "Executor" or
                    last_speaker.name == "ChatInstructor"):
                return assistant

            # Check for user messages
            if 'message2userfinal' in _last_text.lower():
                current_app.logger.info('GOT message2userfinal in message')
                # Check if this is directed to an agent and not the user
                # Use the same agent mapping as before
                agent_to_return = None
                for mention, agent in agent_mapping.items():
                    if mention in content_lower:
                        current_app.logger.info(
                            f"Message with message2userfinal also contains {mention} - directing to that agent")
                        agent_to_return = agent
                        break

                if agent_to_return:
                    return agent_to_return
                else:
                    # Canonical multi-strategy parse (json/repair/ast/regex)
                    # instead of naive re.search + json.loads, which fails on the
                    # exact malformed-JSON case retrieve_json survives (#95 Gate-1).
                    json_obj = retrieve_json(_last_text)
                    if json_obj:
                        try:
                            _reuse_speaker_says_to_user(user_id, messages[-1], prompt_id)
                        except Exception as e:
                            current_app.logger.error(f'Error sending message to user: {e}')

            if messages[-1]["role"] == 'function':
                current_app.logger.info('The last speaker was function returning assistant')
                return assistant

            if 'exitcode:' in _last_text:
                current_app.logger.info('Got exitcode in text returning assistant')
                return assistant

            if 'TERMINATE' in _last_text.upper():
                current_app.logger.info('TERMINATING BECAUSE OF TERMINATE')
                return None

            # Speaker order is pipeline state, never a model decision.  This
            # group is a fixed loop (Assistant proposes -> Executor runs the
            # tool -> Assistant synthesises -> StatusVerifier judges ->
            # ChatInstructor advances) and every hop is already decided above
            # from what just happened: @mention, tool call, verifier verdict,
            # who spoke.  The only speakers that can reach this line are the
            # Assistant with a plain turn (no tool call, no mention, no
            # verdict: its work is done -> verify it) and the StatusVerifier
            # or another agent with an unparseable turn (-> back to the
            # Assistant); Executor, user_proxy and ChatInstructor were routed
            # at the name check above, and Helper (whose user-bound message
            # and TERMINATE are handled above) reaches the Assistant here.  Returning "auto" would spend an
            # extra model call per hop to guess what this state already
            # knows, and that call runs outside the AgentLightningWrapper, so
            # any engine failure inside it ends the whole turn (measured
            # 2026-09-03 23:26 on the installed build).
            #
            # One hop is not taken: a tool's result with the step's question
            # already out to the person.  "Asked" is what the send itself
            # declared (_reuse_runs_alone, the reader the loop's nudge and
            # its no-driver break read), never this run's verdict: 'pending'
            # is also a plain "not done yet", and read as a question it
            # ended the round on a message that asked nothing, so nothing
            # was held and the loop nudged the agent on (rv_9c04 finding A;
            # replay of the live turn 16 Dec 2026 01:33 IST: 6 messages and
            # 10 model calls where 2 and 6 were due).  The Assistant holds the
            # send itself, so the send's receipt reached this line and went
            # to the StatusVerifier: one more model call (1.8 to 32.9 s on
            # the 4B, 4 of 5 measured turns, 16 Dec 2026) whose words reached
            # nobody, while the person waited on a turn that had already
            # asked them.  Owner, 16 Dec: "the turn stops without any
            # additional rounds when a response is sent".  The round ends;
            # the turn's exit records the ask and holds the step
            # (_reuse_hold_ask_at_turn_exit).  The tail is a tool result, so
            # every call of the message that asked has run.
            # A person's own turn only, by the turn's own id: a goal's turn
            # keeps its verdict and its hand-off at the gate.
            # On the turn that carries the person's reply to this step's
            # earlier question (_reuse_reply_evidence), only a step whose
            # words name no tool but the send ends here
            # (_reuse_ask_only_step): the turn's exit records the reply and
            # holds the new question (_reuse_hold_ask_at_turn_exit; rv_9c04
            # finding C, 31 of 56 questions held live).  A step that names
            # another tool keeps its verdict on that turn: the gate's reply
            # branch completes it on the reply in hand, and ended here a
            # step naming a read waited again on an answer it already had
            # (pinned by test_a_turn_ends_when_its_question_is_out.py).
            # Nor does a step the verifier split, while it has sub-steps
            # still to run (_reuse_has_substeps_to_run: the ledger reader
            # _advance_or_steer asks).  A sub-step is closed only on a
            # verdict, so ended here the sub-step the reply finished stayed
            # in progress, the next turn's verdict closed it, and the loop
            # ordered the sub-step whose question the person had just
            # answered (rv_90ab finding 1: asked "which part" twice).
            # That verdict is owed once: when this turn's reply has had its
            # 'completed' already (a verdict after the reply's seed, the
            # index _reuse_reply_evidence gives), the sub-step it finished
            # is closed, and the round ends at the new question like an
            # unsplit step's.  Kept for every verdict, a turn whose agent
            # wrote a line before its question took two: the second closed
            # the sub-step that had just asked, and the next turn closed the
            # last one unrun, so the person was never thanked (hartos-94's
            # ruling on rv_90ab, 16 Dec 2026).
            _asked_aid = user_tasks[user_prompt].current_action
            if (_reuse_is_tool_result(messages[-1])
                    and _reuse_request_is_a_person(_reuse_turn_request_id(user_prompt))
                    and not _reuse_runs_alone(user_prompt, _asked_aid, groupchat)
                    and ((_reply := _reuse_reply_evidence(
                              user_prompt, _asked_aid, messages)) is None
                         or (_reuse_ask_only_step(user_prompt, _asked_aid, groupchat)
                             and (not _reuse_has_substeps_to_run(user_prompt, _asked_aid)
                                  or any(str((_reuse_parsed_verdict(_m) or {}).get(
                                             'status', '')).lower()
                                         in VERDICT_COMPLETION_STATUSES
                                         for _m in messages[_reply['message_index'] + 1:]))))):
                current_app.logger.info(
                    f'reuse: tool result for action {_asked_aid} with its '
                    f'question out -> ending the round; the turn holds it '
                    f'for the person')
                return None
            return verify if last_speaker is assistant else assistant
        except Exception as e:
            current_app.logger.error(f"Error in state_transition: {e}")
            current_app.logger.error(traceback.format_exc())
            return assistant

    def state_transition1(last_speaker, groupchat):
        current_app.logger.info('INSIDE TIMER STATE TRANSITION')
        if helper_fun.yield_between_rounds(groupchat.messages):
            return None
        messages = groupchat.messages
        # A tool call goes to the agent whose function map holds it, as in the
        # main group (_agent_that_executes: this selector returns before
        # autogen's own func_call_filter).  Without it the timer agent's call
        # went straight to verify1 and never ran: live 14 Dec 01:48 on build
        # #48, agent 358's daily job proposed fetch_news_feeds three times,
        # each judged with "(none recorded)", and nothing reached the person.
        # First, as in the main group: a call is routed whatever text comes
        # with it (a verdict JSON, @statusverifier or message2userfinal).
        _ag, _funcs = _agent_that_executes(groupchat, messages[-1])
        if _ag is not None:
            current_app.logger.info(
                f"timer: tool_call {_funcs} -> {_ag.name} (holds the function)")
            return _ag
        # visual_context = helper_fun.get_visual_context(user_id)
        # if visual_context:
        #     groupchat.messages.insert(-1,{'content':visual_context,'role':'user','name':'helper'})
        try:
            pattern = r'\{.*?\}'  # getting all json from text
            matches = re.findall(pattern, messages[-1]["content"], re.DOTALL)
            json_objects = [json.loads(match) for match in matches]
            current_app.logger.info(f'Got Json as {len(json_objects)}')
            if json_objects:
                last_json = json_objects[-1]
                current_app.logger.info(f'last json as {last_json}')
                if ('status' in last_json.keys()
                        and last_json['status'].lower() in VERDICT_COMPLETION_STATUSES):
                    current_app.logger.info('GOT COMPLETED FOR ACTION in timer state_transition1')
                    time_actions[user_prompt].current_action += 1
                    return chat_instructor1

                # Not done: back to the agent, as a step saved 'yes' always
                # went.  A timed step runs on its own and asks through
                # ask_person when it needs someone (owner 2026-12-01); the
                # saved "can run without the user" flag no longer decides it
                # (owner 2026-12-02, D3).
                return time_agent
        except Exception as e:
            current_app.logger.error(f'Got Error while getting json for current actionid: {e}')

        pattern3 = r"@statusverifier"
        if re.search(pattern3, messages[-1]["content"].lower()):
            current_app.logger.info("String contains @StatusVerifier returnig StatusVerifier")
            return verify1

        current_app.logger.info(
            f'Inside state_transition with message :10 {messages[-1]["content"][:10]} & last_speaker {last_speaker.name}')
        if last_speaker.name == f"user_proxy_{user_id}" or last_speaker.name == "multi_role_agent" or last_speaker.name == "Helper" or last_speaker.name == "Executor":
            return time_agent
        current_app.logger.info(f'Checking for @user or @user in message')
        if 'message2userfinal' in messages[-1]["content"].lower():
            current_app.logger.info('GOT @USER in message')
            json_obj = retrieve_json(messages[-1]["content"])  # canonical parse (#95)
            if json_obj:
                try:
                    current_app.logger.info('Sending user the message')
                    _reuse_speaker_says_to_user(user_id, messages[-1], prompt_id)
                except Exception:
                    pass
                return verify1 if last_speaker is time_agent else time_agent

        # A tool's result goes back to the timer agent, which writes the
        # answer from it (its prompt: "@user ..." to send).  Autogen files a
        # result as role 'tool' with tool_responses, so a 'function'-only
        # check sent it to the default below: live 16 Dec 04:53 on build #52
        # (c450-198d09d937b2) the page went to verify1, its verdict ended
        # the round, and nothing reached the person.
        if _reuse_is_tool_result(messages[-1]):
            current_app.logger.info('timer: tool result -> time_agent')
            return time_agent
        if 'exitcode:' in messages[-1]["content"]:
            current_app.logger.info('Got exitcode in text returning assistant')
            return time_agent
        if 'TERMINATE' in messages[-1]["content"].upper():
            current_app.logger.info('TERMINATING BECAUSE OF TERMINATE')
            # retrieve: action 1 -> action 2
            return None
        # Speaker order is pipeline state, never a model decision (same rule
        # as the main reuse group): the timer agent's plain turn -> verify1
        # judges it; anything else -> back to the timer agent.  user_proxy,
        # multi_role_agent, Helper and Executor were routed above.
        return verify1 if last_speaker is time_agent else time_agent

    def state_transition2(last_speaker, groupchat):
        current_app.logger.info('INSIDE VISUAL STATE TRANSITION')
        if helper_fun.yield_between_rounds(groupchat.messages):
            return None
        messages = groupchat.messages
        # visual_context = helper_fun.get_visual_context(user_id)
        # if visual_context:
        #     groupchat.messages.insert(-1,{'content':visual_context,'role':'user','name':'helper'})

        # current_app.logger.info('CHECKING FOR VIDEO FOR PAST 5MINS')
        # visual_context = helper_fun.get_visual_context(user_id)
        # current_app.logger.info(f'GOT RESPONSE AS {visual_context}')
        # if visual_context:
        #     groupchat.messages.insert(-2,{'content':visual_context,'role':'user','name':'helper'})
        # current_app.logger.info(f'{messages[-1]}'
        current_app.logger.info(f'Checking for @user or @user in message')
        if 'message2userfinal' in messages[-1]["content"].lower():
            current_app.logger.info('GOT @USER in message')
            json_obj = retrieve_json(messages[-1]["content"])  # canonical parse (#95)
            if json_obj:
                try:
                    current_app.logger.info('Sending user the message')
                    _reuse_speaker_says_to_user(user_id, messages[-1], prompt_id)
                except Exception:
                    pass

        pattern3 = r"@statusverifier"
        if re.search(pattern3, messages[-1]["content"].lower()):
            current_app.logger.info("String contains @StatusVerifier returnig StatusVerifier")
            return verify2

        current_app.logger.info(
            f'Inside state_transition with message :10 {messages[-1]["content"][:10]} & last_speaker {last_speaker.name}')
        if last_speaker.name == f"UserProxy" or last_speaker.name == "multi_role_agent" or last_speaker.name == "Helper" or last_speaker.name == "Executor":
            return visual_agent

        if messages[-1]["role"] == 'function':
            current_app.logger.info('The last speaker was function returning assistant')
            return visual_agent
        if 'exitcode:' in messages[-1]["content"]:
            current_app.logger.info('Got exitcode in text returning assistant')
            return visual_agent
        if 'TERMINATE' in messages[-1]["content"].upper():
            current_app.logger.info('TERMINATING BECAUSE OF TERMINATE')
            # retrieve: action 1 -> action 2
            return None
        # Same rule as the main reuse group: the visual agent's plain turn ->
        # verify2 judges it; anything else -> back to the visual agent.
        return verify2 if last_speaker is visual_agent else visual_agent

    def publish_intermediate_thoughts_to_user(last_speaker, messages):
        # Delegates to the module-level publisher in create_recipe so
        # the whole codebase has ONE thinking-prompts publisher — no
        # parallel Crossbar streams for the same agent-to-agent chats.
        # reuse_recipe's nested version used to also drop '@user'
        # messages; the shared publisher doesn't need that because
        # state_transition routes '@user' messages to the user path
        # before this function is called.
        try:
            if messages and '@user' in (messages[-1].get('content') or '').lower():
                return
        except Exception:
            pass
        # The same idea for the answer that ignores the "@user" form: text
        # written after the synthesis steer is the reply ([SYNTHESIS] takes
        # it, or the round's own send / honest report wins), never thinking.
        if _reuse_answers_the_synthesis_steer(messages):
            return
        from hartos.create_recipe import publish_agent_thought
        publish_agent_thought(last_speaker, messages, user_id)

    select_speaker_transforms = transform_messages.TransformMessages(
        transforms=[
            *ContextFit.seat_window(max_messages=AUTOGEN_HISTORY_LIMIT, keep_first_message=True, max_tokens=AUTOGEN_MESSAGE_TOKEN_BUDGET, max_tokens_per_message=AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE, min_tokens=0),
            ToolMessageHandler(user_tasks=user_tasks, user_prompt=user_prompt),
        ]
    )

    # _reuse_group_terminate is module-level (see its docstring) — the three
    # managers below share that ONE predicate.
    group_chat = autogen.GroupChat(
        agents=[assistant, helper, user_proxy, multi_role_agent, executor, chat_instructor, verify],
        messages=[],
        max_round=10,
        # {agentlist} is filled by autogen's select_speaker_prompt() with the
        # ELIGIBLE candidate set — i.e. the last speaker is dropped when it is
        # barred from repeating (allow_repeat_speaker=False, groupchat.py:509).
        # A hardcoded list here diverged from that eligible set: the 4B was
        # SHOWN Assistant, picked it, but the validator (_mentioned_agents,
        # groupchat.py:853) checked against the Assistant-excluded set → endless
        # "You didn't choose a speaker" reprompt. Must be a plain str (not f"")
        # so the {agentlist} token survives to autogen's .format(agentlist=...).
        select_speaker_prompt_template="Read the above conversation, select the next person from {agentlist} & only return the role as agent. Return User only if the previous message demands it",
        select_speaker_transform_messages=select_speaker_transforms,
        # What the person sent while this turn ran joins it at the next round
        # (helper.joins_kept_words); the manager is built below.
        speaker_selection_method=helper_fun.joins_kept_words(
            state_transition, user_prompt, lambda: manager),
        allow_repeat_speaker=False,  # Prevent same agent speaking twice
        send_introductions=False,
        role_for_select_speaker_messages='user',
    )

    group_chat_1 = autogen.GroupChat(
        agents=[time_agent, helper1, time_user, multi_role_agent1, executor1, chat_instructor1, verify1],
        messages=[],
        max_round=10,
        select_speaker_transform_messages=select_speaker_transforms,
        speaker_selection_method=state_transition1,  # using an LLM to decide
        allow_repeat_speaker=False,  # Prevent same agent speaking twice
        send_introductions=False,
        role_for_select_speaker_messages='user',
    )

    group_chat_2 = autogen.GroupChat(
        agents=[visual_agent, helper2, visual_user, multi_role_agent2, executor2, chat_instructor2, verify2],
        messages=[],
        max_round=10,
        select_speaker_transform_messages=select_speaker_transforms,
        speaker_selection_method=state_transition2,  # using an LLM to decide
        allow_repeat_speaker=False,  # Prevent same agent speaking twice
        send_introductions=False,
        role_for_select_speaker_messages='user',
    )

    # Group-chat write-back — shared PersistentChatHistory + SimpleMem +
    # MemoryGraph — through the CANONICAL installer, the same one
    # create_agents_for_role already uses (L871).
    #
    # This block used to hand-roll the wrapping and carried three defects the
    # canonical installer does not have:
    #   1. it captured `gc.messages.append` and called it from inside the hook,
    #      so every message was appended a SECOND time into the pre-wrap list —
    #      an orphan nothing reads.  The canonical installer documents this
    #      exact hazard and hands the factory a no-op instead;
    #   2. its list subclass was defined INSIDE the for-loop, so the
    #      `isinstance(gc.messages, _HookedList)` re-check below compared
    #      against the LAST iteration's class object and was False for
    #      group_chat and group_chat_1;
    #   3. those two therefore got DOUBLE-wrapped, which silently killed their
    #      shared-history + SimpleMem write-back: an outer list subclass's
    #      append calls plain list.append, never the inner subclass's append.
    # One wrap, one sink fan-out, one place to fix.
    #
    # It runs before the three managers below are built.  Each manager keeps
    # copy.copy() of its group (autogen register_reply) and run_chat appends
    # to that copy, so a list rebound onto the group afterwards receives no
    # message.  With the managers built first, these logs got zero appends
    # (#725, nappend=0) and _reuse_sync_group_log rebuilt them from
    # manager._oai_messages.
    try:
        from integrations.channels.memory.shared_history import (
            graph_conversation_sink, install_history_writeback)
        for gc in [group_chat, group_chat_1, group_chat_2]:
            install_history_writeback(
                gc, user_id, simplemem_store,
                extra_sinks=([graph_conversation_sink(memory_graph, user_prompt)]
                             if memory_graph is not None else None),
                simplemem_metadata={'prompt_id': prompt_id},
                prompt_id=prompt_id)
    except Exception:
        current_app.logger.debug(
            'group-chat history write-back skipped', exc_info=True)

    # The Helper's one forced model call (#444, _reuse_forced_tool_reply).
    # position=-1 puts it just ahead of autogen's generate_oai_reply, the
    # last of the list (ConversableAgent.__init__ registers it first): the
    # termination check and tool execution keep their turn, so only what
    # would be the Helper's model call is forced.  Its group chat rides as
    # the reply's config, as autogen hands run_chat its group.
    helper.register_reply([autogen.Agent, None], _reuse_forced_tool_reply,
                          position=-1, config=group_chat)

    manager = autogen.GroupChatManager(
        groupchat=group_chat,
        llm_config={"cache_seed": None, "config_list": config_list},
        is_termination_msg=_reuse_group_terminate,
    )

    manager_1 = autogen.GroupChatManager(
        groupchat=group_chat_1,
        llm_config={"cache_seed": None, "config_list": config_list},
        is_termination_msg=_reuse_group_terminate,
    )

    manager_2 = autogen.GroupChatManager(
        groupchat=group_chat_2,
        llm_config={"cache_seed": None, "config_list": config_list},
        is_termination_msg=_reuse_group_terminate,
    )

    visual_agent_group = {}
    visual_agent_group['visual_agent'] = visual_agent
    visual_agent_group['visual_user'] = visual_user
    visual_agent_group['helper2'] = helper2
    visual_agent_group['executor2'] = executor2
    visual_agent_group['multi_role_agent2'] = multi_role_agent2
    visual_agent_group['verify2'] = verify2
    visual_agent_group['chat_instructor2'] = chat_instructor2
    visual_agent_group['group_chat_2'] = group_chat_2
    visual_agent_group['manager_2'] = manager_2

    # ── System Introspection Tools ─────────────────────────────────
    # Register self-awareness tools (GPU tier, active models, TTS
    # backend, boot-decision rationale) so the assistant can answer
    # "what model is running?" / "why is speculation off?" from live
    # admin-API state.  Caller = helper (the agent that CAN call
    # tools); executor = assistant (the agent that RUNS the call).
    try:
        from integrations.service_tools.system_introspect_tool import (
            register_autogen as _register_introspect,
        )
        _n = _register_introspect(helper, assistant)
        current_app.logger.info(
            f"Registered {_n} system-introspect tool(s) for self-awareness",
        )
    except Exception as _ie:
        current_app.logger.warning(
            f"system_introspect autogen registration failed: {_ie}",
        )

    return assistant, user_proxy, group_chat, manager, helper, multi_role_agent, time_agent, time_user, group_chat_1, manager_1, chat_instructor, visual_agent_group


# Re-steer budget per (user_prompt, action_id) for the fabrication gate in
# _advance_reuse_action. Each refusal steers the agent to actually call the
# unrun tool; after _REUSE_FAB_STEER_MAX the existing GAVE_UP terminal records
# an honest, retryable failure instead of fabricating completion.
#
# A person's turn gets the whole budget: it refills when such a turn of the
# session's main group is known to run (_reuse_refill_resteers, called after
# the held-step gate, inside group_turn once it runs, with no other turn of
# the session in flight).  Kept for the session, a person's turn started on
# attempts earlier turns had spent: live 21 Nov 2026 (speech agent
# 1794540972213, flow 2) turn 5 opened at attempt 2/3 and ended at 3/3.
# A background turn (daemon, hive, timer) keeps the session budget, as it
# always did: refilled on every daemon tick, a step that never gets its tool
# took 3 re-steers on each of the 5 ticks before the daemon's 5-strike pause
# where it took 3 in all (hartos-73's review of 9ede285a1).  The reset at
# agent creation (create_agents_for_user) is still the background turns'
# refill, and the only reset of _reuse_fab_pending.
_reuse_resteer_counts = {}
_REUSE_FAB_STEER_MAX = 3


def _reuse_steers_spent(user_prompt, action_id):
    """Whether this action has had its _REUSE_FAB_STEER_MAX re-steers: from
    here an "or" choice's empty result counts even when the other tool was
    never called (lifecycle_hooks.choice_member_came_back_empty), so an
    honest "nothing found" completes the step where the parent completed it,
    instead of GAVE_UP (hartos-52's review of e6808a611, F2).  Read by the
    fabrication gate, its receipt pick and the commit, on one counter."""
    return _reuse_resteer_counts.get((user_prompt, action_id), 0) >= _REUSE_FAB_STEER_MAX


def _reuse_record_tool_refusal(user_prompt, action_id, tools):
    """Spend one of the action's re-steers and record the tools it still
    owes, for _reuse_fab_steer_message and _reuse_tool_to_force to read.
    Returns the attempt number, or 0 with nothing written when the re-steers
    are spent; what a spent budget means is the caller's to decide.

    The one writer of a refusal that names the tools a step owes.  The gate
    still writes its two sentinel records itself: the no-output refusal
    (_REUSE_NO_OUTPUT_SENTINEL), with its own inline spend of this budget,
    and the verdict that names another action (_REUSE_OTHER_ACTION_SENTINEL),
    on its own budget (_reuse_reask_counts).  The
    fabrication gate (_advance_reuse_action) calls this when a 'completed'
    verdict is checked and gives the step up when it answers 0.  The round loop
    (get_agent_response) calls it where it would post the autonomy nudge,
    and posts the nudge when it answers 0: live 18 Dec 2026, a step naming
    get_data_by_key made 15 identical ask_person calls, 12 of them refused,
    and got 3 identical nudges before any verdict was checked."""
    _rk = (user_prompt, action_id)
    _n = _reuse_resteer_counts.get(_rk, 0)
    if _n >= _REUSE_FAB_STEER_MAX:
        return 0
    _reuse_resteer_counts[_rk] = _n + 1
    _reuse_fab_pending[_rk] = list(tools)
    return _n + 1


def _reuse_take_back_tool_refusal(user_prompt, action_id):
    """Undo one _reuse_record_tool_refusal that no re-steer was posted for:
    the record goes and its re-steer is given back.  For the round loop,
    which records first because _reuse_tool_to_force reads the record, and
    posts the nudge instead where that answers None."""
    _rk = (user_prompt, action_id)
    _reuse_fab_pending.pop(_rk, None)
    _n = _reuse_resteer_counts.get(_rk, 0)
    if _n > 1:
        _reuse_resteer_counts[_rk] = _n - 1
    else:
        _reuse_resteer_counts.pop(_rk, None)

# Re-asks of the verifier per (user_prompt, action_id): a verdict that names
# another action of the flow is asked again up to _REUSE_FAB_STEER_MAX times
# per run.  Its own budget, not the fabrication gate's: re-asks spent on
# _reuse_resteer_counts left the run no fabrication re-steer (review of
# 1ca1fbaa5).  It refills at chat_agent's run boundary
# (_reuse_forget_reasks), not by request id: a
# daemon goal's runs all carry daemon_<goal_id> and a /chat call without an
# id carries None, so keyed on the id they never refilled (review of
# 9ab9666b5).
_reuse_reask_counts = {}


def _reuse_forget_reasks(user_prompt):
    """Give a new run of this session its re-asks back (see above)."""
    for _k in [k for k in tuple(_reuse_reask_counts) if k[0] == user_prompt]:
        _reuse_reask_counts.pop(_k, None)


def _reuse_refill_resteers(user_prompt, request_id):
    """Give a person's turn of this session the whole re-steer budget, once
    the turn is known to run: called inside the main group's group_turn
    after it runs, past the held-step gate.  Only on a person's turn and
    only with no other turn of the session's main group in flight
    (helper.another_turn_in_flight): a second request that reached
    chat_agent mid-turn refilled the running turn (5 re-steers in it,
    hartos-73's review of 9ede285a1).

    The turn is judged by its OWN request id, as _reuse_held_step_gate is,
    never by request_id_list (the latest id any arrival wrote): a second
    request landing between chat_agent's start and group_turn (a flow-settle
    model call, a cold agent build) overwrote it, so a daemon turn refilled
    on a person's arrival and a person's turn lost its refill to a daemon's
    (rv_3644's review of 364401962).  Returns whether it refilled."""
    if not _reuse_request_is_a_person(request_id) or helper_fun.another_turn_in_flight(
            user_prompt, 'reuse'):
        return False
    for _k in [k for k in tuple(_reuse_resteer_counts) if k[0] == user_prompt]:
        _reuse_resteer_counts.pop(_k, None)
    return True

# The MIRROR of the fabrication gate.  That gate catches an action CLAIMING
# completion whose tool never ran.  This one catches the opposite, measured
# live 2026-09-05 on Scout2 (77712340019): google_search really ran (three
# HTTP 200s to brave/wikipedia/grokipedia at 19:45:24-25) and the agent wrote
# the correct 2-bullet summary from the results — then reported
# {'status': 'pending', 'action_id': 1}.  Every advance site gates on
# status == 'completed', so none fired, the turn ended on '@user', and
# current_action_id never left 1.  Five agents in the sweep sit at 1/N this way.
#
# An under-reporting model must not strand a finished action, but "pending"
# is also the honest answer when an action genuinely needs another tool call.
# So steer first, bounded, and only then proceed — and only ever when the
# action's own tools are EVIDENCED to have executed (_reuse_fabricated_tools
# returns nothing outstanding).  Advancing without that evidence would be the
# "force-completed by a nudge" the verification contract forbids.
_reuse_pending_counts = {}

# The person's reply captured when the reuse seed is built (#161): the text,
# the request id it arrived in, the exact seed it rides in and the step it
# answers.  The receipt finder points the user_reply evidence at that seed by
# exact content, never by slicing words back out of a message, and the gate
# reads the request id and words from here (hartos-f9's review, change 1 and
# open question 1).  Cleared and rebuilt on every seed.
_reuse_pending_reply = {}
# The one tool an ask step may name and still be an ASK: its send is its
# question, never its receipt (#161).  One spelling for the branch choice
# here and the predicates below.
_REUSE_ASK_TOOLS = frozenset({SEND_TOOL})
# How an ask must have reached the person for their reply to stand in for
# the step's own send at the fabrication gate: a send receipt that did not
# fail, or the text the turn returned to them.  A written answer the turn did
# not return ('written') may be a claimed send ("I have sent Arjun a
# message") and never stands in (hartos-00's review of c26ae7932, item 1).
_REUSE_ASK_REACHED_THE_PERSON = frozenset({'send', 'reply'})

#: Prepended to the person's words in the reply turn's seed when the step
#: has an open ask: without it the model, re-posted the same instruction,
#: asked the question again in the turn that should have taken the answer
#: (the live walk of 2026-10-30 22:28 IST: "I'm waiting for your response").
# A step whose question went out on an earlier turn, on the person's next turn.
# It used to say "Their reply follows; judge it as the answer to this step and
# do not ask the question again", and the model did: live 2026-11-19 on the
# local 4B, cafe "I'd like a cappuccino" was taken as the answer to "what is
# your name?", rhyme "Sing me a rhyme about the moon" as the child singing the
# line back, and an email agent's "any changes?" took a new "write an email"
# request.  Owner 2026-11-19: the agent understands the context, "all
# modalities are feedback" (a gesture the camera saw can be the answer), and
# "if the previous question is still relevant ask the question again".  So
# the seed names the question and leaves the reading to the agent, with the
# whole conversation; the StatusVerifier still decides whether the step is
# done, and a step whose question is still open holds as before.
# Wording reviewed by hartos-3e (19 Nov): the attempt is defined and the request
# excluded in the same breath, and "still needed" says what needed means, since
# the 4B read "tries to" as covering "Sing me a rhyme about the moon".
_REUSE_REPLY_PREFACE = (
    "This step's question was already delivered to the person and is waiting "
    "for their answer. Everything they did since is feedback: their words "
    "below and anything shown with them, such as what their camera saw. Read "
    "it with the whole conversation. An answer, or an attempt at one, counts: "
    "the person trying to give what you asked for (a word, a sound, a sung "
    "line, a gesture toward it), even if it is not right; take it as the "
    "answer and do not ask again. Asking you for something else is not an "
    "answer: respond to it, and ask your question again only if what you "
    "asked for is still missing (not in their words, and not in what you "
    "already have saved).\n")
_REUSE_REPLY_QUESTION = "The question: {question}\nTheir words:\n"
_REUSE_PENDING_STEER_MAX = 2

# The StatusVerifier's not-done verdicts.  'pending' was the only one this
# branch knew; 'requires_breakdown' strands an action exactly the same way and
# was measured doing it live 2026-09-06 on agent 89555447799 (24-action
# recipe): action 1 is autonomous, its google_search really executed ("INSIDE
# google search"), and the verifier answered {'status': 'requires_breakdown',
# 'action_id': 1} 35 times.  The turn ran 107 rounds / 40 minutes and never
# left action 1 — `Retrieved current_action_id: 1 for session:
# cf125371-..._89555447799` 175x, and zero [REUSE]/advance markers.
#
# Speaker routing already handles all four statuses (:2635 persists
# requires_breakdown's subtasks, :2646 routes error/pending to the helper), so
# the gap was only here, on the ADVANCE side.  The consequence is worse than
# one slow action: the sole bound was the WHOLE-TURN round budget
# (max(4, n_actions*4+4) = 100 for this recipe), so one wedged action consumed
# the entire turn and the remaining 23 actions never ran.
#
# 'error' is deliberately NOT here.  It reports a failure, not an
# under-reported success — advancing past it would bury the failure.
#
# The tokens live in core.constants, not here: this file spells the same
# StatusVerifier vocabulary at 11 other sites and create_recipe.py spells it
# at 5 more, so a set defined locally would be a 17th private copy of a
# shared vocabulary.  Only the GROUPING is local — see each constant's own
# comment for why these groupings must stay different:
#   :2646                            error+pending          — speaker routing
#   _REUSE_UNDERREPORT_STATUSES      pending                — advancing
#   VERDICT_ROUND_TERMINAL_STATUSES  completed+breakdown    — ending the round
#   VERDICT_COMPLETION_STATUSES      completed+success+done — action finished
#
# The last one was the 2026-09-07 migration of five of those "11 other
# sites" (the completion readers at :2821, :3865, :3882, :4841, :4855).
# Each asked the pure "is this action finished" question and advanced the
# action pointer, so they were the sites a shared token set fits without
# changing any grouping — and they were dropping the model's 'done'
# spelling, 6 verdicts of 22 measured live.
from core.constants import (
    BOOKKEEPING_SAVE_TOOLS as _REUSE_SAVE_ONLY_TOOLS,
    VERDICT_ROUND_TERMINAL_STATUSES,
    VERDICT_UNDERREPORT_STATUSES as _REUSE_UNDERREPORT_STATUSES,
)


# The harness's own voice inside the group.  All three reuse stacks name their
# steering UserProxy "ChatInstructor" (reuse_recipe :1531 main, :2144 timer,
# helper.py :2854 visual), and every steering site in this file initiates
# through it — the three `chat_instructor.initiate_chat(recipient=manager...)`
# calls say so explicitly.  Its messages are instructions TO the group, so they
# can never be the group's answer, however they are worded.  Every action
# dispatch goes out through it too, so it is also where one action's span of
# the group log begins — which is what `_reuse_written_answer` reads it for.
# The one message of this seat that opens no span is the verifier re-ask
# (`_reuse_is_verifier_reask`): it asks for a verdict on the answer before it.
# The seat names live in core.constants (STEERING_SEATS), which the thinking
# publisher also reads.
from core.constants import STEERING_SEATS as _REUSE_STEER_INITIATOR_NAMES  # noqa: E402

# Seats whose voice is never the user's answer: the steering seat above, plus
# StatusVerifier.  The verifier was missing, measured live
# 2026-09-11 19:09 (agent 53298912627, session
# 6c2dc0fc-7c93-4fe0-973e-f7466ff63f29_53298912627).  The whole reply the user
# received was the verifier describing its own role:
#   "I have not executed any tools in this conversation.  As a status
#    verification agent, I can only report on actions that have been performed
#    by the assistant and verified by tool results..."
# The turn was healthy otherwise — pointer 1->2, zero force-completions,
# +144,200 B to memory_graph — so this is purely the delivery step.
#
# WHY THE EXISTING CHECKS MISSED IT.  `_reuse_message_is_user_answer` already
# refuses the verifier's VERDICT via its tail `retrieve_json(...)['status']`
# test, but that only sees JSON.  When the verifier answers in PROSE it parses
# to no dict, carries none of the module's own markers (it is model-authored,
# so `_reuse_is_pipeline_text` correctly declines it — see that function's
# "did THIS MODULE write this" contract), names no agent, is not role='tool'
# and is not 'TERMINATE'.  It therefore fell through to the final
# `return True  # prose for the user`.
#
# Keyed on the seat, not the wording, for the reason the ChatInstructor note
# above already gives: the verifier's prose is free model text and rewording it
# is not a code change.  Two readers ask "is this the user's answer?" and read
# this set: `_reuse_message_is_user_answer` (refuse as an answer) and
# `_reuse_group_terminate`, where it is reachable only for verifier JSON that
# is non-terminal AND carries message2userfinal — terminal verdicts return
# True above that check.  StatusVerifier carried message2userfinal 0 times in
# the first 2026-09-11 window and 140 times across that evening's rotated
# logs, each one delivered as the user's answer (D84, #850) -- which is why
# the answer predicate refuses the verifier seat BEFORE the key, through
# _REUSE_VERIFIER_SEATS below.
#
# A SEPARATE NAME from the steering seat, because the walk-back asks a
# different question.  501cf51fb put the verifier into
# _REUSE_STEER_INITIATOR_NAMES itself and expected `_reuse_written_answer` to
# "skip" it; that reader STOPS at any seat in that tuple (it is its "this
# action's dispatch" bound), and the verifier's verdict is the tail whenever
# an action advances, so the walk stopped there and never reached the answer
# the action had just written.  Measured 2026-09-13: the answer-recovery
# suites pass 38/38 at 501cf51fb^ and fail 4 at 501cf51fb —
# test_real_output_still_advances (a text action that wrote its deliverable is
# refused) and three in test_reuse_recovers_the_written_answer (the synthesis
# steer fires over a finished answer).  Here the walk steps past the verifier,
# because `_reuse_message_is_user_answer` refuses it, and stops only at the
# steering seat.
#
# Floor, so this cannot regress #797/D31: the finaliser in get_agent_response
# walks BACK to the last real answer when the tail is refused, and if nothing
# qualifies the tail stands.  Worst case is today's behaviour; it never
# returns ''.
# The verifier seat on its own, so the answer predicate can refuse it above
# the message2userfinal test while the steering seat keeps key-first order.
# The literal this set always carried, moved into a name -- not a second copy;
# the name itself lives in core.constants (VERIFIER_SEATS).
from core.constants import VERIFIER_SEATS as _REUSE_VERIFIER_SEATS  # noqa: E402
_REUSE_NON_ANSWER_SEATS = _REUSE_STEER_INITIATOR_NAMES + _REUSE_VERIFIER_SEATS

# How every action dispatch this module posts begins.  ONE definition:
# `_build_reuse_action_message` emits it and `_reuse_message_is_user_answer`
# refuses it, so rewording the dispatch moves both at once.
#
# WHY A PREFIX AND NOT JUST THE SEAT NAME.  The seat check above reads
# `msg['name']`, which is right for the wire body but NOT for
# `group_chat.messages`: the #725 sync slice-assigns the longest per-agent
# buffer out of `manager._oai_messages`, and in that buffer the same dispatch
# can arrive under another agent's name.  Measured live 2026-09-10 04:42:04 —
# the answer-recovery walked the resynced 12-entry buffer, the dispatch there
# was NOT name='ChatInstructor', it passed the shape test as ordinary prose,
# and the user's whole reply was
#   "Perform this action -> Action #4:Return the summarized text to the user."
# Keying on the producer's own literal is what the seat-name comment asked
# for ("keyed on WHO, not on the wording") and what the name field could not
# deliver across the sync.
_REUSE_ACTION_MESSAGE_PREFIX = 'Perform this action -> Action #'


# How every refusal re-steer opens — EVERY branch of
# _reuse_fab_steer_message ("...the tool(s) X did not produce a real result",
# "...it produced no output" and "...the verdict named action M").  One
# marker, emitted by the producer, so the recogniser below cannot drift from
# the wording.
_REUSE_NOT_COMPLETE_MARKER = ' is NOT complete: '

# PRODUCER FOUR.  Posted into the group to tell the agent to proceed without
# asking the user; never an answer to anyone.  Measured live 2026-09-10
# 12:55:21 (agent 77712340019, "google_search then send a 2-bullet summary"):
# google_search really ran and the action advanced honestly, then
# _reuse_written_answer recovered THIS sentence from the group log and the
# user received all 101 characters of it as the summary --
#   [SYNTHESIS] the action already wrote the answer - recovered 101 chars ...
#   head='You should complete this task independently. Feel free to make ...'
#   (that was the nudge's wording then; see below)
# A constant, not a literal at the post site, because the predicate below can
# only recognise what the producer actually emits -- which is exactly how this
# family "kept being one producer behind".
#
# Owner 2026-12-02 (D3): the old text, "Feel free to make reasonable
# assumptions where necessary", is what made the model invent the parents'
# names on 12 Nov 2026 (agent 1793366231447: one child message, 23 model
# calls, 361 s).  Every step that has not asked gets this nudge now, so it
# sends the model to what it knows and to the person for the rest.
_REUSE_AUTONOMY_NUDGE = (
    'Do this step on your own with what you already know: what is saved in '
    'memory and what the earlier steps found. If it needs something only the '
    'person can tell you, ask them; never make it up.'
)

# PRODUCER FIVE.  The UNDER-REPORTED steer: posted when an autonomous action
# reports not-done while its tools have evidently run.  Measured live
# 2026-09-10 14:23:10 (agent 92583386981, "English Learning Session"), where
# the agent HAD done its work --
#   14:23:16  Tier-1 named attach: action 1 names ['get_chat_history'] -> 1 tools
#   14:23:43  [FAB-GUARD] action 1 ... executed=['get_chat_history', ...]; unrun=[]
# -- and the user received this steer, all 197 characters of it, as the lesson.
_REUSE_UNDER_REPORT_STEER = (
    'Your tool for this action has already executed and returned its result. '
    'Do not re-run it. Either report this action completed, or state the '
    'exact remaining step that still needs a tool call.'
)

# PRODUCER SIX, closed at the same time rather than waiting for its own
# incident.  The BREAKDOWN steer interpolates the subtask description, so the
# marker is the fixed opening; containment then covers every subtask.
_REUSE_SUBTASK_STEER_PREFIX = 'Work on subtask: '


def _reuse_is_pipeline_text(content):
    """True when *content* is text THIS MODULE wrote to steer the group.

    Never an answer to the user, whatever it says.  Three producers, and the
    gap each one opened was found the hard way:

      _build_reuse_action_message   the action dispatch                 04:42
      _reuse_seed_message           user's words + the dispatch          10:05
      _reuse_fab_steer_message      the fabrication gate's re-steer      10:22

    all three measured live on 2026-09-10 being delivered to the user as the
    reply.  The third was reachable only after 800c6eb53 made the gate refuse
    prose actions, but the exposure was already there for its tool branch —
    a refused action leaves its re-steer as the tail, and the extractor takes
    the tail.

    Was `_reuse_is_pipeline_text`, which named one producer and so kept
    being one producer behind.  The durable question is "did this module
    write this", and the answer is a marker per producer, each emitted by
    that producer.

    CONTAINMENT, not `startswith`, because the producer does not always put
    its marker first.  There are two producers and they compose it
    differently:

      _build_reuse_action_message   the dispatch alone — actions 2..N
      _reuse_seed_message           the opening turn put the USER'S WORDS
                                    first until 2026-09-25; it is now the
                                    marker line, the user's words, then the
                                    steps (lifecycle_hooks.dispatch_action_id
                                    reads only a leading marker, and the token
                                    cap keeps a message's head), but a model
                                    echo can still carry it anywhere

    Measured live 2026-09-10 10:05:25 (agent 88094979291): the second shape
    reached the user verbatim, all 904 characters of it —

        Summarize a given text into exactly three bullet points.

        Perform this action -> Action #1:Receive the input text from the user.
         follow these steps: [{... 'code': "def extract_user_input(): ..."}]

    — because a prefix test cannot see a marker that sits in the middle.  The
    93fdaac3f refusal closed the first shape and left the second open; the
    question both readers ask is "did this module write this text", and that
    has one answer wherever the producer chose to put it.

    ONE implementation, two callers (_reuse_message_is_user_answer and
    _reuse_written_answer).  They already shared the constant; sharing only
    the constant is what let one be fixed while the other kept the hole.

    A genuine answer that quotes the dispatch back is refused too, and that
    is correct — echoing the dispatch is exactly the 04:42:04 regression
    this family exists to stop.

    What this must NOT swallow is an honest failure report.  "Since no
    specific text was provided in your input, I could not summarize
    anything." (measured 10:21:11) is the agent talking to the user and has
    to reach them; only the module's own markers are refused, never the
    sentiment.
    """
    _c = str(content or '')
    return (_REUSE_ACTION_MESSAGE_PREFIX in _c
            or _REUSE_NOT_COMPLETE_MARKER in _c
            or _REUSE_AUTONOMY_NUDGE in _c
            or _REUSE_UNDER_REPORT_STEER in _c
            or _REUSE_SUBTASK_STEER_PREFIX in _c
            # Both synthesis steers, via the ONE shape they each append —
            # _REUSE_SYNTHESIS_STEER and _REUSE_SYNTHESIS_STEER_INCOMPLETE
            # end `+ _REUSE_SYNTHESIS_ANSWER_SHAPE`, and the INCOMPLETE one
            # is .format(unrun=...)ed before posting, which leaves the shape
            # untouched (it carries no braces, by its own design note).  So
            # one marker covers both producers and survives the formatting.
            # It is defined further down, beside the steers that emit it —
            # resolved at call time like every other global here.  Keyed on
            # the shape's value clause, the part every wording has carried
            # (see _REUSE_SYNTHESIS_ANSWER_VALUE).
            or _REUSE_SYNTHESIS_ANSWER_VALUE in _c)

# Recorded in _reuse_fab_pending when the thing that did not happen is not a
# tool run but the ACTION'S OWN TEXT.  Angle brackets, so _TOOL_IDENT_RE can
# never match it and it can never collide with a registered tool name sharing
# that record.  Internal only — _reuse_fab_steer_message never shows it.
_REUSE_NO_OUTPUT_SENTINEL = '<no output produced>'

# Recorded in _reuse_fab_pending, followed by the id the verdict named, when
# the verdict for the posted action named ANOTHER action of the flow.  The
# completion gate refuses that verdict (a verdict completes only the action
# it names); this record lets the walk ask the verifier again instead of
# ending the turn on the refusal.  Internal only, like the sentinel above.
_REUSE_OTHER_ACTION_SENTINEL = '<verdict names another action>'

# The words only the verifier re-ask carries.  The re-ask asks the verifier
# to JUDGE work this action already did, so unlike every other re-steer it
# does not open a new span of work: the written-answer scan steps past it to
# the answer it follows (_reuse_is_verifier_reask).  One constant, used by
# the producer and the recogniser.
_REUSE_VERIFIER_REASK_PHRASE = ', but the action being verified is action '


def _reuse_is_verifier_reask(content):
    """Whether ``content`` is the verifier re-ask of _reuse_fab_steer_message
    (a verdict that named another action of the flow).

    A dispatch never is, even when the person's own words in it carry the
    phrase: the dispatch is where the written-answer scan stops, and
    skipping it walked into an earlier action's answer (review of
    9ab9666b5).  Every dispatch carries _REUSE_ACTION_MESSAGE_PREFIX; the
    re-ask never does."""
    c = str(content or '')
    return (_REUSE_VERIFIER_REASK_PHRASE in c
            and _REUSE_ACTION_MESSAGE_PREFIX not in c)


def _reuse_action_at(user_prompt, action_id):
    """The banked action this id names, or ``{}``.

    ONE derivation of "action_id -> action", because there are now three
    readers of it and they must not disagree about what an id means:
    ``_reuse_action_tool_names`` (what to attach), ``_reuse_action_declares_tool``
    (tool shape vs prose shape at the gate), and the VLM writer's identity
    check at :1928 (whose action a re-learning may claim).  The first two
    carried a verbatim copy of these three lines.

    Positional, ``actions[action_id - 1]``, which is what both existing
    readers already did -- NOT a scan for a matching ``action_id`` field.
    Kept identical on purpose: a second rule here would mean the attach and
    the write could resolve the same id to different actions, which is the
    failure this accessor exists to make impossible.

    The RANGE CHECK is ``_reuse_action_tool_names``' and is deliberately the
    stricter of the two behaviours being merged.  Bare ``actions[id - 1]``,
    which ``_reuse_action_declares_tool`` used, does not raise on id 0 -- it
    returns the LAST action, silently answering about the wrong one.  The
    ledger's ``current_action`` is 1-based but defaults to 1 in several
    readers, so a 0 is a state bug, not an impossibility.

    Never raises.  Every caller runs on the dispatch path, where an unknown
    session or a malformed recipe must not be able to kill a turn.
    """
    try:
        actions = (recipes.get(user_prompt) or {}).get('actions') or []
        if not 1 <= action_id <= len(actions):
            return {}
        return actions[action_id - 1] or {}
    except Exception:
        return {}


def _reuse_action_declares_tool(user_prompt, action_id, group_chat=None):
    """True when this action names a tool to call: its recipe's authored
    ``recipe[].tool_name`` (the field ``_build_reuse_action_message`` renders
    into the dispatch), or, given ``group_chat``, a SAVE its own words name
    (_reuse_step_referenced_tools, the reader the fabrication gate and the
    receipt finder share, over the tools that chat's agents serve).  Without
    ``group_chat`` only the recipe field is read.

    Why it matters: ``_reuse_fabricated_tools`` answers "did the NAMED tools
    execute", and says in its own docstring that it never touches "prose
    actions that name no tool".  For an action whose deliverable IS the text
    there is nothing for it to check, so `completed` rests on the model's
    word.  This predicate tells the two shapes apart at the gate only among
    steps whose words name a tool (_reuse_step_referenced_tools): a step whose
    words name none is a text step whatever it banked (news agent 358 step 3,
    2026-12-02).

    The words count because the recipe field can be empty for a step that
    names its tools outright.  Live 2026-11-21 12:43-12:47 IST, speech agent
    1794540972213 (build f5d2f7b04): every step of its flow 0 is banked
    ``recipe: []``, so "save_data_in_memory: key 'name_response', ..." read
    as a text step.  Its save ran, and it was still refused with "This action
    calls no tool -- its result IS the text you write"; action 2 spent its
    three re-steers that way and gave up two turns later.

    Only a save, from the words: a save's result is nothing the person reads
    (core.constants.BOOKKEEPING_SAVE_TOOLS, _REUSE_SAVE_ONLY_TOOLS here), so
    a step whose words name one can have no text to write.  Any other tool
    named in the words alone leaves the step under the text rule, as before:
    a read's result is what the step answers from ("get_data_by_key
    'child_name', then tell the parent the child's name" still owes the
    sentence; rv_2da7's review of 2da7dbd88, F2).

    Unknown session / malformed recipe -> False, i.e. treated as a text
    action and therefore held to the stricter evidence rule.  An action we
    cannot classify is never given the weaker check.
    """
    try:
        steps = _reuse_action_at(user_prompt, action_id).get('recipe') or []
        if any(str((s or {}).get('tool_name') or '').strip() for s in steps):
            return True
    except Exception:
        return False
    return (group_chat is not None
            and bool(set(_reuse_step_referenced_tools(user_prompt, action_id, group_chat))
                     & _REUSE_SAVE_ONLY_TOOLS))


def _reuse_group_terminate(msg):
    """End an action's group-chat round on a verdict the OUTER loop must act on.

    Module-level, not a closure, for two reasons: it needs nothing from the
    enclosing scope, and as a closure its contract could only ever be guarded
    by string-matching the source — which is exactly how the
    requires_breakdown gap below survived a guard test that already existed.

    Each reuse action runs as an autogen group chat.  ``initiate_chat``
    returns only when this predicate says the round is over; until then the
    group talks to itself up to ``max_round``.  Everything the w1/w2 loop does
    between actions — advancing, executing a decomposition, steering — is
    therefore unreachable for any verdict this predicate does not recognise.

    Two live measurements, both the same defect in this one function:

      2026-09-05  'completed' was not recognised.  The manager fell back to
                  the default (content == 'TERMINATE'), which a
                  human_input_mode='NEVER' UserProxy does not reliably emit,
                  so the group spun to max_round=10.  Auto Research
                  18088688973: verdict at 03:29:12, current_action_id still 1,
                  actions 2-6 never ran.

      2026-09-06  'requires_breakdown' was not recognised, identically.
                  Agent 89555447799 (24 actions): 17 requires_breakdown
                  verdicts for action 1, 0 breakdown executions, 0 advances.
                  The breakdown-execution block had already shipped and was
                  PROVEN loaded on the running process (py-spy frame
                  `get_agent_response (hartos\\reuse_recipe.py:3662)` matches
                  the patched copy's line numbering; the unpatched copies put
                  that def at 3280) — it sits in the loop that never regained
                  control, so it could not run.

    The membership set is canonical (core.constants), so adding a third
    round-terminal verdict is a one-line change there, not a fourth private
    spelling here.  Fails closed: anything unparseable is NOT terminal.

    THIRD MEASUREMENT, 2026-09-09, agent 33323830039 — the ANSWER is terminal
    too, and for the identical reason.  The synthesis steer (#799/D33) asked
    the group for the user-facing reply and got it:

        04:38:12  last json as {'message2userfinal': "The chatterbox_turbo
                  worker startup failure has been diagnosed... The directory
                  check confirmed the existence of the 'Nunba' folder..."}

    grounded in the `dir` output its own tool had returned.  Nothing ended the
    round, so the group talked for four more turns and closed on a verdict:

        04:38:48  [SYNTHESIS] round returned (23 -> 23 msgs);
                  still control JSON: True

    and the user got the verdict.  The answer was TALKED OVER.  get_agent_
    response ALREADY treats message2userfinal as turn-ending — its in-loop
    branch unwraps it and returns it as the reply — but it only ever SEES it
    when the answer happens to be messages[-1] at the moment initiate_chat
    returns.  So this is the existing rule applied where it decides anything,
    not a new one.

    Two guards keep it from firing on the ASK instead of the answer, both from
    the same window:
      * the steer carries the example `{"message2userfinal": "<your answer
        here>"}`, and the pipeline's own parser read it as such at 04:37:58 —
        so a placeholder or empty value is not an answer;
      * ChatInstructor is this file's canonical steering initiator (its three
        initiate_chat sites say so), so its messages are instructions to the
        group and can never be the group's answer.
    """
    if _is_terminate_msg(msg):
        return True
    try:
        _vj = retrieve_json((msg or {}).get('content') or '')
        if not isinstance(_vj, dict):
            return False
        if (str(_vj.get('status', '')).lower()
                in VERDICT_ROUND_TERMINAL_STATUSES):
            return True
        if str((msg or {}).get('name') or '') in _REUSE_NON_ANSWER_SEATS:
            return False
        for _k, _v in _vj.items():
            if str(_k).lower() != 'message2userfinal':
                continue
            return _reuse_is_written_answer(_v)
        return False
    except Exception:
        return False


def _reuse_is_written_answer(value):
    """True when a message2userfinal VALUE is text a user can read.

    Was inline in _reuse_group_terminate only, so _reuse_needs_synthesis --
    asking the same question -- checked the KEY instead of the VALUE.  Live
    2026-09-09 18:25:22 (agent 33323830039) that gap sent the steer's own
    template as a whole 313-second turn's reply: `REPLY: <your answer here>`,
    len=18, logged as "still control JSON: False".  One function, both
    callers.  Matches `<...>` as a shape, not a specific sentence.
    """
    _v = str(value or '').strip()
    return bool(_v) and not (_v.startswith('<') and _v.endswith('>'))


def _reuse_evidence_count(group_chat):
    """How many tool RESULTS are visible in this group chat's evidence.

    The round budget exists to stop stalls, and this is how a loop tells a
    stall from work.  It counts RESULTS — ``role == 'tool'`` messages — not
    tool_call entries: a tool_call is the model ASKING, and a model that
    keeps asking without ever running anything is precisely the stall the
    budget is there to end.  That is the same distinction the fabrication
    gate draws (see `_record_result`), and it reads the same message lists
    via `_reuse_evidence_msg_lists`, so there is no second notion of
    evidence.  Placeholders are excluded for the gate's reason: the stand-in
    is minted BECAUSE nothing executed.

    Returns -1 when it cannot be measured, which callers compare with `>` so
    an unmeasurable state can never be read as progress and extend a budget
    forever.  Never raises: it runs inside the loop that produces the reply.

    A result that is only sends asking the person something is not
    progress (lifecycle_hooks.send_is_ask): a model re-sending its question
    when nudged reset the allowance with every copy (hartos-00's review of
    7043d635e, 26 steers and 25 copies of one question).
    """
    try:
        n = 0
        for _ml in _reuse_evidence_msg_lists(
                group_chat, getattr(group_chat, 'agents', None) or []):
            names = tool_call_names([_ml or []])
            for m in (_ml or []):
                if not isinstance(m, dict) or m.get('role') != 'tool':
                    continue
                if HISTORICAL_TOOL_PLACEHOLDER in str(m.get('content') or ''):
                    continue
                responses = m.get('tool_responses')
                ids = [(r or {}).get('tool_call_id') or m.get('tool_call_id')
                       for r in (responses if isinstance(responses, list) and responses
                                 else [m])]
                if ids and all(names.get(cid) == SEND_TOOL and send_is_ask(_ml, cid)
                               for cid in ids):
                    continue
                n += 1
        return n
    except Exception:
        return -1


def _reuse_own_tool_progress(user_prompt, action_id, group_chat, agents):
    """How many of THIS action's OWN named tools produced a real result.

    The round budget asks "is the action moving?".  ``_reuse_evidence_count``
    answers "did ANY tool anywhere produce a result", which is a different
    question, and the gap between them is a live spin: measured 2026-09-10,
    agent 88719487304 action 9 ("Deliver the final research summary ... to
    the user"), 22:12:50 -> 22:21:47.  The model called get_data_by_key,
    save_data_in_memory and txt2img -- image generation, on a delivery
    action -- while the action's own send_message_to_user and
    save_to_long_term_memory never ran once.  Every unrelated call raised
    the global count, reset the allowance and bought another window: 17
    rounds, 53 tool calls, `unrun` never shrinking, nothing delivered.

    Returns None when the action names NO tool.  There the global count is
    the only progress signal available, so the caller keeps today's
    behaviour (D46 already governs whether a prose action may complete).
    Returns -1 when unmeasurable; callers compare with `>` so uncertainty
    can never read as progress and extend a budget forever.

    Reuses the gate's own primitives -- ``_reuse_registered_and_referenced_tools``
    for "which tools does this action name", ``_reuse_evidence_msg_lists`` +
    ``_reuse_call_id_to_tool_name`` for "what really ran", and the same
    placeholder/failure exclusions ``_record_result`` applies.  This is the
    gate's notion of evidence narrowed by NAME, not a second notion of it.
    """
    try:
        task = user_tasks.get(user_prompt)
        text = action_own_text(task.get_action(int(action_id) - 1)).lower() \
            if task else ''
        if not text:
            return -1
        _all_names, referenced = _reuse_registered_and_referenced_tools(agents, text)
        if not referenced:
            return None
        wanted = set(referenced)
        msg_lists = _reuse_evidence_msg_lists(group_chat, agents)
        call_fn = _reuse_call_id_to_tool_name(msg_lists)
        ran = set()

        def _credit(call_id, content, fallback_name):
            body = str(content or '')
            # Same two exclusions the gate draws: the placeholder is minted
            # BECAUSE nothing executed, and a tool that failed (raised, was
            # refused, or reported it could not do the work) has not advanced
            # this action either.
            if HISTORICAL_TOOL_PLACEHOLDER in body:
                return
            fn = call_fn.get(call_id) or fallback_name
            if not tool_reply_is_step_work(body, fn):
                return
            if fn in wanted:
                ran.add(fn)

        for _ml in msg_lists:
            for m in (_ml or []):
                if not isinstance(m, dict) or m.get('role') != 'tool':
                    continue
                # Both live shapes, exactly as _reuse_fabricated_tools reads
                # them: the aggregate envelope with per-call entries under
                # `tool_responses`, and the flat per-call message.
                responses = m.get('tool_responses')
                if isinstance(responses, list) and responses:
                    for r in responses:
                        if isinstance(r, dict):
                            _credit(r.get('tool_call_id'), r.get('content'),
                                    r.get('name'))
                else:
                    _credit(m.get('tool_call_id'), m.get('content'), m.get('name'))
        return len(ran)
    except Exception:
        return -1


def _reuse_current_action_id(user_prompt):
    """The action the pipeline believes it is on, or None if unreadable.

    Both loops read ``user_tasks[user_prompt].current_action`` in a dozen
    places behind bare subscripts; this is the guarded read the round-budget
    counters use, so a missing session cannot raise on the budget path (a
    KeyError there would skip the steering for that whole round).
    """
    try:
        return user_tasks[user_prompt].current_action
    except Exception:
        return None


# Rounds ONE action may spend before the turn ends.  Measured, not chosen —
# see _reuse_turn_round_budget's docstring for the 05:29:49-05:30:49 count.
# Both loops check it per action AND derive the turn ceiling from it, so the
# per-action allowance and the turn total can never drift apart.
_REUSE_ROUNDS_PER_ACTION = 12


def _reuse_turn_round_budget(user_prompt):
    """Iteration budget for ONE reuse turn, derived from the recipe it runs.

    Both reuse loops used a literal ``if count == 4: break``.  That budgets the
    whole turn for what a SINGLE action may legitimately need: the fabrication
    gate allows ``_REUSE_FAB_STEER_MAX`` (3) re-steers per action before it
    advances anyway, so one action can honestly consume 4 rounds.

    Measured live 2026-09-05 driving every saved agent through /chat: six
    agents stopped at EXACTLY action 4 regardless of how long their recipe
    was — 4/24, 4/15, 4/15, 4/6, 4/6, 4/6 — and the only two that "finished"
    were the two whose recipes are SHORTER than the cap (4/3 and 4/2).  Their
    logs carry `state_transition with action id 1..4`, so advancement was
    working; the turn simply ran out of rounds.  75 of the 127 saved agents
    have >= 2 actions and the largest has 24, so a fixed 4 truncates most of
    the population.

    Budget per action what one action may need, plus a small constant so a
    single-action recipe keeps its previous headroom.  The loop's other exits
    (budget exhausted, SLA breach, empty history, '@user') are unchanged —
    this only stops the counter from ending a turn that is still progressing.

    SIZED FROM A LIVE ACTION, 2026-09-09 05:29:49-05:30:49 (agent
    33323830039).  Action 1 did its real work and needed, counted from the
    log: the ordinary group rounds, ONE fabrication refusal
    (`[FAB-GUARD] ... unrun=[...]` at 05:30:01) and ONE under-report re-steer
    (`[UNDER-REPORTED] ... attempt 1/2` at 05:30:43) before it advanced
    honestly at 05:30:49 — 16 while1 iterations, 12 counted rounds.  The old
    per-action term was 4.  So an action that WORKS legitimately needs about
    three times what the formula allowed it, which is why both drives that
    day ended on `exhausted 12 rounds at action 2/2`: the turn total and one
    action's honest need were the same number.

    _REUSE_ROUNDS_PER_ACTION is that measured need, and the turn ceiling is
    n_actions of them — one constant, used by the per-action check in both
    loops and by this ceiling, so the two cannot drift.

    COST, stated plainly: a turn may now run n_actions times longer than
    before in the worst case (that drive: 141s at 12 rounds, so ~12s/round).
    The trade is deliberate — an agent whose later actions can never be
    reached does not do its job at all.
    """
    try:
        n_actions = len(user_tasks[user_prompt].actions)
    except Exception:
        n_actions = 1
    return max(1, n_actions) * _REUSE_ROUNDS_PER_ACTION

# The refusal _advance_reuse_action just returned, keyed (user_prompt,
# action_id) and consumed by _reuse_fab_steer_message: the unrun tool names
# (fabrication gate), [_REUSE_NO_OUTPUT_SENTINEL] (no text produced), or
# [_REUSE_OTHER_ACTION_SENTINEL, named id] (the verdict named another action).
_reuse_fab_pending = {}

# Written by _reuse_fabricated_tools beside the unrun names, keyed the same:
# for each "or" choice of the step none of whose tools has a real result,
# which came back empty, which failed and which were never called, so the
# re-steer can say that either will do and name what is left (rv_bc53 F2).
# A lone tool with no real result gets the same entry (a one-tool choice),
# whose 'untried' says it was never called (#444, _reuse_tool_to_force); the
# re-steer text reads the "or" choices only.
_reuse_fab_choices = {}


def _reuse_fab_steer_message(user_prompt, current_action_id):
    """Re-steer text for a refusal _advance_reuse_action recorded, or None
    when there is none: a tool with no real result, an action that wrote no
    output, or a verdict that named another action of the flow (the last one
    re-asks the verifier, see _REUSE_OTHER_ACTION_SENTINEL).

    _advance_reuse_action returns (None, False) for BOTH "this action's tool
    never ran" and "all actions done / state error", so every caller treated a
    refusal as done and ended the turn with an empty reply (review 2026-09-03
    #1).  Popping the pending refusal here tells the two cases apart and gives
    the caller a message that names the tool the agent must actually call.
    """
    tools = _reuse_fab_pending.pop((user_prompt, current_action_id), None)
    choices = _reuse_fab_choices.pop((user_prompt, current_action_id), None) or []
    # A lone tool's entry is #444's never-called record, not a choice.
    choices = [c for c in choices if len(c['choice']) > 1]
    if not tools:
        return None
    if list(tools)[:1] == [_REUSE_OTHER_ACTION_SENTINEL]:
        # The verdict named another action of the flow, so the gate refused
        # it.  Nothing is wrong with the action's work as far as anyone
        # knows; the verifier must judge THIS action under its own number.
        named = list(tools)[1] if len(tools) > 1 else '?'
        return (
            f"Action {current_action_id}{_REUSE_NOT_COMPLETE_MARKER}the "
            f"verdict named action {named}{_REUSE_VERIFIER_REASK_PHRASE}"
            f"{current_action_id}. @StatusVerifier judge action "
            f"{current_action_id} only: if its result is in this "
            f"conversation, give its verdict with \"action_id\": "
            f"{current_action_id}; if it is not done, say what is missing. "
            f"Do not report on action {named} now."
        )
    if list(tools) == [_REUSE_NO_OUTPUT_SENTINEL]:
        # The refusal was recorded by the text half of the gate: this action
        # names no tool, so "@Helper call <names>" would name nothing and
        # prescribe a step that does not exist for it.  Ask for the one thing
        # that IS missing — the action's own output, written where the user
        # can read it.  The sentinel itself never appears in this text; it is
        # only how the two halves share one pending record.
        return (
            f"Action {current_action_id}{_REUSE_NOT_COMPLETE_MARKER}it produced no "
            f"output. This action calls no tool — its result IS the text you "
            f"write — and nothing was written for the user in this action. Do "
            f"not report this action as completed. Write now, in full, what "
            f"this action gives the person, as your reply to them: their "
            f"answer, not a report of what you did. If you cannot produce it, "
            f"say plainly what is missing instead of claiming success."
        )
    in_choice = {str(n) for c in choices for n in c['choice']}
    if in_choice:
        # The step names tools as choices ("google_search or crawl4ai"):
        # either one will do, so the text says so and names what is left; an
        # empty result is said to be empty, not a failure (rv_bc53 F2, owner
        # 11-09: a refusal says what was wrong and how to fix it).
        said = []
        alone = [str(t) for t in tools if str(t) not in in_choice]
        if alone:
            said.append(f"the tool(s) {', '.join(alone)} did not produce a real "
                        f"result; @Helper call {', '.join(alone)} now with real "
                        f"arguments")
        for c in choices:
            how = []
            if c.get('empty'):
                how.append(f"{', '.join(c['empty'])} came back empty")
            if c.get('failed'):
                how.append(f"{', '.join(c['failed'])} returned a failure")
            left = c.get('untried') or c['choice']
            said.append(
                f"the step names {' or '.join(c['choice'])}, and either one "
                f"will do, but none of them has given a real result yet"
                + (f" ({'; '.join(how)})" if how else '')
                + f"; @Helper call {' or '.join(left)} now with real arguments")
        return (
            f"Action {current_action_id}{_REUSE_NOT_COMPLETE_MARKER}"
            + '; and '.join(said)
            + ". Report the actual returned result verbatim. Do not report this "
              "action as completed. If it finds nothing or fails too, say so "
              "plainly and do not claim the action succeeded.")
    names = ', '.join(str(t) for t in tools)
    # The guard now holds an action for TWO causes -- the tool was never
    # called, and the tool ran but returned one of TOOL_FAILURE_RESULTS -- so
    # this text may no longer assert non-invocation.  It said "were never
    # actually called", which for the second cause tells the model something
    # false and prescribes the wrong remedy: call it again, unchanged, and it
    # fails again the same way (live 2026-09-07: the VLM computer-use loop
    # exhausted max_iterations trying to focus a window that is not open).
    # State the property the guard actually established -- no real result --
    # and require the failure to be reported rather than dressed as success.
    return (
        f"Action {current_action_id}{_REUSE_NOT_COMPLETE_MARKER}the tool(s) {names} did "
        f"not produce a real result — either they were never called, or they "
        f"ran and returned a failure. Do not report this action as completed. "
        f"@Helper call {names} now with real arguments and report the actual "
        f"returned result verbatim. If the tool reports a failure, say so "
        f"plainly and do not claim the action succeeded."
    )


# How far back to look for the StatusVerifier's verdict.  Bounded because
# clear_history=False makes these lists thousands of entries long, and an
# unbounded scan would resurrect an ancient verdict.
_REUSE_VERDICT_TAIL_SCAN = 12


def _reuse_latest_verdict(group_chat):
    """The most recent StatusVerifier verdict in the group log, or None.

    The under-report escape below used to read ONLY ``messages[-1]``, and that
    position is structurally never the verdict.  Measured live 2026-09-08
    22:18-22:43 (agent 89555447799, action 4): of 128 state_transition calls in
    the wedge, 120 saw "You should" there -- the ChatInstructor nudge.  The
    #725 sync explains why it cannot be anything else:

        [725-SYNC-COMPOSITION] (*=picked)
          User*:n=240,calls=100,answers=0 | Assistant:n=120,answers=0 |
          Helper:n=240,answers=0 | ... | Assistant:n=120,calls=42,answers=30

    the sync picks the LONGEST buffer (User), whose tail is the steering nudge;
    the only buffer holding tool answers is half its length and never picked
    (#789/D22).  So the escape's precondition could not be satisfied, and it
    fired 0 times in this drive and 0 times across every retained log -- while
    40 real verdicts for that one action went by.  Cost: a 23-minute wedge, the
    round budget drained (rounds 4 -> 85), the user's /chat timing out with no
    reply for work the machine had actually completed, and ~8 browser windows
    opened by the retry loop.

    Deliberately does NOT filter on the verdict's ``action_id``.  Measured over
    the same 72 verdicts: 25 of 65 for action 4 carried ``action_id: 24`` -- the
    recipe's TOTAL action count -- while their own text read "Action #4".
    Filtering on that integer would discard 38% of genuine verdicts and could
    credit them to action 24.  This file already treats the model's id as
    advisory (``_advance_or_steer``'s ``claimed_action_id`` and its
    [HALLUCINATION?] log); the caller keys on the PIPELINE's current_action.

    Scoping to the current action is likewise NOT done here, because it is
    already done downstream: the caller's tool-evidence check
    (``_reuse_outstanding_tools``) asks whether THIS action's tools ran since
    THIS action was dispatched, which 209478af5 made per-action correct.  A
    stale verdict from an earlier action therefore cannot advance the current
    one -- that check blocks it -- so no second scoping scheme is needed.

    Uses ``retrieve_json``, the canonical parse (#95), like every sibling
    verdict reader.  Never raises: this runs inside the live turn loop.
    """
    try:
        messages = list(getattr(group_chat, 'messages', None) or [])
    except Exception:
        return None
    for msg in reversed(messages[-_REUSE_VERDICT_TAIL_SCAN:]):
        parsed = _reuse_parsed_verdict(msg)
        if parsed is not None:
            return parsed
    return None


def _reuse_parsed_verdict(msg):
    """The verdict a message carries, ``{"status": ...}`` by retrieve_json (the
    canonical parse), or None.  ONE reading for _reuse_latest_verdict and
    _reuse_answered_in_writing, by content and not by seat name, which does
    not survive the #725 sync (see _REUSE_ACTION_MESSAGE_PREFIX).  Never
    raises.  Prose (no '{') is not parsed at all: a status object always has
    a brace, and retrieve_json logs two INFO lines per failed parse
    (rv_f66c F2: 580 lines and 14.6 ms per unseated-verdict check on a
    294-message window)."""
    if not isinstance(msg, dict):
        return None
    content = msg.get('content')
    if not isinstance(content, str) or '{' not in content:
        return None
    try:
        parsed = retrieve_json(content)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) and 'status' in parsed else None


def _reuse_answered_after_a_refusal(group_chat, action_id):
    """Whether, in this action's latest dispatch window, the verifier refused
    the action ('pending' or 'error') and a send then delivered a text to
    the person.  Read off the group log: the verdicts by
    _reuse_parsed_verdict, the send by its proposing call (tool_call_names)
    and its own success reply (delivered_text).  Not _reuse_output_send:
    that reader takes a send as the step's OUTPUT, and refuses one for a
    step that names another tool.  Never raises; False when unreadable."""
    try:
        messages = list(getattr(group_chat, 'messages', None) or [])
        start = _reuse_latest_dispatch_index(messages, action_id)
        if start is None:
            return False
        from hartos.lifecycle_hooks import _tool_results
        names = tool_call_names([messages])
        refused = False
        for msg in messages[start + 1:]:
            if not isinstance(msg, dict):
                continue
            verdict = _reuse_parsed_verdict(msg)
            if verdict is not None:
                refused = refused or str(verdict.get('status', '')).lower() in (
                    VERDICT_PENDING, VERDICT_ERROR)
            elif refused and msg.get('role') == 'tool':
                if any(name == SEND_TOOL and delivered_text(messages, call_id, body)
                       for call_id, name, body in _tool_results(msg, names)):
                    return True
        return False
    except Exception:
        return False


def _reuse_refused_step_has_its_answer(user_prompt, action_id, group_chat,
                                       claimed_action_id):
    """Whether this turn ends on the answer it gave instead of driving
    ``action_id`` on (rv_forcedsave M1).  All of: a person's own turn, by the
    turn's own id; the verdict (``claimed_action_id``) names another action
    of the flow; this action's words name no send (a step that sends may
    have sent its own work); the verifier refused this action earlier in
    this window and a send delivered a text after that refusal
    (_reuse_answered_after_a_refusal).  ONE reading for the completion gate,
    which then orders no tool, and for the turn's exit, which then replies
    with that send and asks the model nothing more."""
    return bool(
        _reuse_request_is_a_person(_reuse_turn_request_id(user_prompt))
        and verdict_names_another_action(
            user_prompt, action_id, claimed_action_id) is not None
        and not _reuse_step_names_the_ask_tool(
            user_prompt, action_id, group_chat)
        and _reuse_answered_after_a_refusal(group_chat, action_id))


# Prefixes that mean a message is addressed to ANOTHER AGENT, not the user.
# Lifted out of get_agent_response's inline `agent_mentions` list so the
# synthesis gate asks the same question the loop already asks, instead of
# growing a second notion of "who is this message for".
_REUSE_AGENT_MENTIONS = (
    "@statusverifier", "@status verifier", "@verification",
    "@helper", "@executor",
)


def _reuse_needs_synthesis(group_chat):
    """True when the turn is about to answer the user with something that is
    NOT AN ANSWER.

    WIDENED after the 2026-09-09 04:48-04:51 drive.  The first cut asked "is
    messages[-1] control JSON?", which is only ONE of the ways the tail fails
    to be an answer.  That drive ended on
    `[REUSE-ROUNDS] while1 exhausted 12 rounds at action 2/2`, the tail was
    NOT control JSON, the gate returned False, `[SYNTHESIS]` logged 0 times —
    and the user received a 5,078-char essay that diagnosed the agent from its
    NAME ("chatterbox_turbo ... implies a high-velocity worker") and prescribed
    docker/kubectl remediation on a Windows desktop, ignoring the `dir` output
    its own tool had just produced.

    So the predicate is now the property that actually matters: the tail is not
    a reply TO THE USER.  Each branch is a shape measured on this pipeline:
      * empty / whitespace           — nothing to say
      * 'TERMINATE'                  — the control token
      * role == 'tool'               — a tool RESULT, not a reply
      * <tool_call> / <function=…>   — an UNEXECUTED call in the model's own
                                       syntax; measured 05:31:01 as the WHOLE
                                       reply, the user's home path in it
      * @Helper / @StatusVerifier /… — addressed to another agent (same list
                                       the loop's own routing uses)
      * dict carrying 'status'       — a StatusVerifier verdict (the original
                                       case, measured 04:14:22)
    Prose with none of those is a real answer and is left alone — anti-vacuity
    matters here, because a false positive burns a group round on every good
    turn.

    WHY THE TAIL IS STRUCTURALLY NOT AN ANSWER (#799/D33, the original case):

    ``_reuse_group_terminate`` ends the round ON the StatusVerifier verdict, so
    ``messages[-1]`` is STRUCTURALLY that verdict whenever an action completes.
    The post-loop extractor only unwraps ``message2userfinal`` / ``message2``;
    anything else falls through to ``return last_message['content']`` — i.e. the
    raw verdict is handed to the user.

    Measured live 2026-09-09 04:14:22 (agent 33323830039), the whole reply:

        {"status": "completed", "action": "Action #1: cd C:\\\\Users\\\\sathi\\\\
         Documents && dir Nunba", "action_id": 1, "message": "Action completed
         successfully. The directory listing ... was retrieved."}

    The `response_format` at L1315 asks for ``message2userfinal`` and the agent
    prompt instructs it, but nobody is ever given a turn to produce it once the
    verdict has ended the round — producer contract and consumer both ship, and
    the step between them does not exist (#799/D33).

    NOT fixable by walking back to an earlier message: measured on the same
    turn, the closing history is tool traffic only —
    ``[725-SYNC-COMPOSITION] User*:n=10,calls=7,answers=0 |
    Assistant:n=3,calls=1`` — the assistant entries are ``name=unknown`` with
    ``tool_calls`` and no prose, and the only non-tool entries are a
    ChatInstructor nudge and a bare user-role line.  There is no synthesis to
    recover; it has to be asked for.

    CORRECTION 2026-09-10 — "not fixable by walking back" was true of THAT
    turn, not of the pipeline.  Agent 88094979291 closed with its finished
    answer at ``messages[-2]``; see ``_reuse_written_answer``, which recovers
    it and is bounded so the 33323830039 shape still reaches the steer.

    The per-message shape test now lives in ``_reuse_message_is_user_answer``
    so the recovery asks exactly the question this gate asks.
    """
    try:
        messages = list(getattr(group_chat, 'messages', None) or [])
        if not messages:
            # Nothing to synthesise FROM.  The extractor's own empty-history
            # guard handles this; asking the group would only add a round.
            return False
        return not _reuse_message_is_user_answer(messages[-1])
    except Exception:
        return False


def _reuse_message_is_user_answer(message):
    """True when *message* is a reply the USER can read.

    The shape list is the one documented on ``_reuse_needs_synthesis`` above,
    in positive form, factored out so the gate ("is the tail an answer?") and
    the recovery ("did this action already write one?") cannot grow two
    different notions of it.  Every shape was measured on this pipeline one
    live failure at a time; a second copy would miss the next one.

    Fails CLOSED — a message this cannot judge is not an answer.  For the gate
    that still means "leave the tail alone" (its caller's except returns
    False); for the recovery it means "never deliver what we cannot read".
    """
    try:
        last = message or {}
        content = last.get('content')
        if not isinstance(content, str) or not content.strip():
            return False                     # empty is not an answer
        low = content.lower()
        if _reuse_is_pipeline_text(content):
            # THIS MODULE POSTED IT.  Hoisted ABOVE the message2userfinal
            # branch on 2026-09-10: every synthesis steer NAMES that key by
            # construction (_REUSE_SYNTHESIS_ANSWER_SHAPE tells the model to
            # use it), and that branch answers True for any text it cannot
            # parse as JSON — so this check could never be reached for the
            # one family it most needed to refuse.  Measured live 14:30:55,
            # agent 92583386981: the steer was the tail, was called an
            # answer, logged the reassuring "still control JSON: False", and
            # was delivered to the user as the whole reply.
            #
            # Also still ABOVE the seat name below, because the seat name
            # does not survive the #725 sync — see the constant's comment for
            # the 2026-09-10 04:42:04 measurement.
            return False
        if str(last.get('name') or '') in _REUSE_VERIFIER_SEATS:
            # THE VERIFIER, EVEN WITH THE ANSWER KEY (D84, #850).  It has no
            # tools and its view holds no tool results, so what it writes to
            # the user reports its own blindness.  Measured live 2026-09-11
            # 20:49-21:00, agent 11470436451: the synthesis steer drew
            #   Message[11] Assistant       "@user I have executed Action #1..."
            #   Message[12] StatusVerifier  {"message2userfinal": "There are no
            #                                tool results in this conversation
            #                                to draw upon..."}
            # and the key branch below delivered [12] although the turn had
            # written 49,440 B to memory_graph.  Above that branch for this
            # seat only; the steering seat stays below it (see the
            # _REUSE_NON_ANSWER_SEATS check further down).
            return False
        if 'message2userfinal' in low or 'message2' in low:
            # The KEY present is not the ANSWER present: live 18:25:22 the
            # model returned the steer's template and this branch called it
            # "already there".  Unparseable / key-absent keeps the old
            # "answer", so this narrows the gate, it does not re-open
            # synthesis.
            _ans = retrieve_json(content)
            if isinstance(_ans, dict):
                # lifecycle_hooks.ANSWER_KEYS, in its order: the key judged
                # here is the key get_agent_response's extractors return.
                # Written out because the tests exec this function from the
                # source; a test pins it to ANSWER_KEYS.  message2user was
                # missing, so any message2user tail passed as an answer and
                # the loop handed over '' or a placeholder (review of
                # b9c755da6).
                for _ak in ('message2userfinal', 'message2', 'message2user'):
                    if _ak in _ans:
                        return _reuse_is_written_answer(_ans[_ak])
            return True                      # the answer is already there
        if str(last.get('name') or '') in _REUSE_NON_ANSWER_SEATS:
            # THE LOOP'S OWN STEER, or the verifier's own voice (see
            # _REUSE_NON_ANSWER_SEATS).  Neither seat speaks TO the user, so
            # whatever it said is plumbing.  Measured
            # live 2026-09-09 08:53:22, delivered verbatim as the answer:
            #   "Perform this action -> Action #2:cd C:\\Users\\sathi\\Documents
            #    |  follow these steps: [{'cd C:\\\\Users\\\\sathi\\\\Documents':
            #    {'tool_name': 'execute_windows_or_android_command',
            #    'code': None}}]"
            # (tail confirmed as `Message[14]: role=user, name=ChatInstructor`,
            # `last_speaker ChatInstructor`).  It matched none of the shapes
            # below — prose, role='user', no '@' mention, and retrieve_json of
            # its trailing "[{...}]" yields a LIST not a status dict — so the
            # gate fell through to "prose for the user" and the extractor
            # handed it over.
            #
            # Keyed on WHO, not on the wording: matching the sentence would
            # break the moment a steer is reworded, and there are several.
            # Same constant _reuse_group_terminate:3307 already reads for the
            # same semantic ("the steer's own voice is not a terminal
            # answer") — one notion of it, not two.  Deliberately BELOW the
            # message2userfinal check: if a steer-seat message ever does carry
            # the answer key, it IS the answer.  The verifier never reaches
            # this line any more -- it is refused above the key branch through
            # _REUSE_VERIFIER_SEATS (D84, #850) -- so here the set decides the
            # steering seat only.
            return False
        if content.strip() == 'TERMINATE':
            return False                     # control token
        if last.get('role') == 'tool':
            return False                     # a tool RESULT, not a reply
        if '<tool_call>' in low or '<function=' in low:
            # An unexecuted tool call in the model's own call syntax.  The
            # WHOLE reply at 05:31:01 was this, user's home path included:
            #   <tool_call>\n<function=execute_windows_or_android_command>
            #   \n<parameter=instructions>\ncd C:\\Users\\sathi\\Documents...
            # Markup, not a sentence — matching the SYNTAX, never prose that
            # merely names a tool, which stays a legitimate answer.
            return False
        if last.get('tool_calls') or last.get('function_call'):
            # The same call in its structured form: the words riding it are
            # the model's note to its tool, not a reply.  Live 2026-11-10 on
            # build 69 (agent 1793359802508, msg_1794336534220_sim) the whole
            # reply was "I need to save the exercise_result to memory. Since
            # Arjun's attempt was ..." -- the content of the Assistant message
            # that carried the save_data_in_memory call.  Of the 75 distinct
            # such messages in that proof's logs, every one narrates the call
            # ("Let me try a different approach", "I see the issue"); none is
            # a finished answer.  Below the answer key, as the seats are: a
            # message that does carry message2userfinal is judged by it.
            return False
        if (('@' + str(last.get('name') or '').lower()) in _REUSE_AGENT_MENTIONS
                and '@user' not in low):
            # A SEAT THE ASSISTANT HANDS WORK TO (Helper, Executor: the same
            # list that makes '@Helper' routing), speaking without '@user'.
            # Its system message says it reaches the person only with
            # '@user' or the send tools, and asks @StatusVerifier for the
            # next step otherwise, so its plain prose is a note to the group.
            # Live on build 72 (2026-11-11 07:46-07:54 IST, agent
            # 1793366231447) four of the child's replies were the Helper's
            # "The StatusVerifier indicates that Action 3 is still pending -
            # Arjun hasn't responded yet ..." ([SYNTHESIS] picker=action and
            # the last-real-one walk, from=Helper); across builds 70-72 all 5
            # replies taken from the Helper were that line.  Below the answer
            # key: a Helper message carrying message2userfinal is judged by it.
            return False
        if any(seat.lower() in low for seat in _REUSE_NON_ANSWER_SEATS):
            # PROSE ABOUT THE PIPELINE: it names a seat whose voice is never
            # the person's answer (StatusVerifier, ChatInstructor), as one
            # word, the way only the group talks.  Nobody says
            # "statusverifier" to a parent or a child.  Catches the same line
            # when the #725 sync relabels its seat (measured 2026-09-10, see
            # the note under _REUSE_NON_ANSWER_SEATS), which the seat check
            # above cannot.
            return False
        if any(m in low for m in _REUSE_AGENT_MENTIONS):
            return False                     # addressed to another agent
        parsed = retrieve_json(content)
        if isinstance(parsed, dict) and 'status' in parsed:
            return False                     # StatusVerifier verdict
        return True                          # prose for the user
    except Exception:
        return False


def _reuse_written_answer(group_chat, messages=None):
    """The answer THIS action already wrote, or None.

    ``messages``: read this list instead of the group log; same walk.  Its
    step is _reuse_written_answer_step, which _reuse_answered_in_writing
    takes forward over a later step's window.

    MEASURED live 2026-09-10 03:37:33 (agent 88094979291, "summarize into
    exactly three bullet points").  The closing history was:

        Message[10]  user      ChatInstructor   "Perform this action ->
                                                 Action #4: Return the
                                                 summarized text ..."
        Message[11]  assistant Assistant        "... into exactly three bullet
                                                 points for you: • ... • ... •"
        Message[12]  user      StatusVerifier   {"status": "completed", ...}

    The deliverable was at ``messages[-2]`` and the synthesis round replaced
    it with 426 characters of prose carrying zero bullets (rowid 206313, what
    the user actually read).  ``_REUSE_SYNTHESIS_STEER`` says "in your own
    words" — for an agent whose whole goal IS the format, being asked again is
    what destroys the answer.

    BOUNDED AT THIS ACTION'S OWN DISPATCH.  The walk stops at the first
    ``_REUSE_STEER_INITIATOR_NAMES`` seat going backwards, which is the
    "Perform this action -> Action #N" that opened the action.  Anything
    before it belongs to an earlier action — or to an earlier TURN, since
    every steer runs with ``clear_history=False`` — and delivering that would
    answer a question the user did not ask.  One message from that seat is
    not a bound: the verifier re-ask (``_reuse_is_verifier_reask``) asks the
    verifier to judge the answer written BEFORE it, so the walk steps past
    it.  The walk relies on the dispatch being in the log: without it, it
    reaches whatever came earlier, re-ask or not.

    The verifier is NOT a bound.  Its verdict is the tail whenever an action
    advances; it sits in ``_REUSE_NON_ANSWER_SEATS``, so
    ``_reuse_message_is_user_answer`` refuses it and the walk steps past it
    to the answer it follows.  Stopping on it instead (501cf51fb) left every
    written answer unreachable — 4 answer-recovery tests red.

    Not a replacement for the steer: on the 2026-09-09 33323830039 shape the
    span holds only tool traffic, nothing matches, and the caller steers
    exactly as before.
    """
    try:
        if messages is None:
            messages = getattr(group_chat, 'messages', None) or []
        for msg in reversed(list(messages)):
            step = _reuse_written_answer_step(msg)
            if step == 'dispatch':
                return None                  # reached this action's dispatch
            if step == 'answer':
                return msg
        return None
    except Exception:
        return None


def _reuse_written_answer_bound(msg):
    """Whether ``msg`` is the action's own dispatch, where
    _reuse_written_answer's walk ends.  The one dispatch test that walk's
    step and _reuse_answered_in_writing's window scan both read (rv_22a7: the
    scan kept a copy of it).  May raise on a message that is not a dict."""
    _m = msg or {}
    # The verifier re-ask is not a bound: it asks the verifier to
    # judge the answer it FOLLOWS (a lesson written before it), and
    # stopping on it hid that answer, so the corrected verdict was
    # refused as "it produced no output" (review of 1ca1fbaa5).
    if _reuse_is_verifier_reask(_m.get('content')):
        return False
    # The steering seat, and by CONTENT, because the seat name does not
    # survive the #725 sync.  Measured 2026-09-10 09:10: the dispatch
    # arrived as name='Assistant', so a name-only bound walked straight past
    # it into an EARLIER action and would credit that action's output to
    # this one.  The SHARED predicate, so this bound and the answer test
    # cannot drift — one of them was already fixed alone.
    return (str(_m.get('name') or '') in _REUSE_STEER_INITIATOR_NAMES
            or _reuse_is_pipeline_text(_m.get('content')))


def _reuse_written_answer_step(msg):
    """What one message is to _reuse_written_answer's walk: 'dispatch' (the
    action's own dispatch, so the walk ends with no answer), 'answer' (the
    answer it returns), or None (the walk steps past it).  The one step that
    walk and _reuse_answered_in_writing's forward pass both take, so the two
    cannot drift.  May raise; both read that as no answer."""
    if _reuse_written_answer_bound(msg):
        return 'dispatch'
    _m = msg or {}
    if _reuse_is_verifier_reask(_m.get('content')):
        return None                          # neither the bound nor the answer
    if _reuse_message_is_user_answer(msg):
        return 'answer'
    return None


# Where the turn now running begins, per session: the seed text
# _reuse_seed_message built for this request.  The seed is found in the group
# log by that exact text (it keeps earlier turns: clear_history=False), the
# way _reuse_reply_evidence finds it, never by position (the #725 sync can
# shift those) or by the person's words inside it ("ok" is inside "book").
# A TTLCache like this module's other per-session state, so the person's words
# do not outlive the session.
_reuse_turn_start = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_turn_start')


def _reuse_turn_seed_index(user_prompt, messages):
    """Where this request's turn starts in the group log: the index of the
    newest copy of the seed it posted (_reuse_turn_start), by that exact
    text; None when this request recorded no seed or it is not in the log."""
    seed_text = (_reuse_turn_start.get(user_prompt) or {}).get('seed_text')
    if not seed_text:
        return None
    return next((idx for idx in range(len(messages) - 1, -1, -1)
                 if (messages[idx] or {}).get('content') == seed_text), None)


# The seats whose prose is written for the person even when the answer rules
# refuse it: the Assistant, and the Helper reporting to the owner (live
# 2026-11-11 11:24 IST, daemon_8ccfa1d5: "I've identified the issue - the
# system is missing a valid GitHub token ... You need to: 1. Generate ...").
_REUSE_PROSE_SEATS = ('Assistant', 'Helper')


def _reuse_turn_refused_prose(user_prompt, messages):
    """This turn's newest prose for the person that the answer rules refused,
    or None: the finaliser's last resort when no message of THIS turn passes
    _reuse_message_is_user_answer.  Without it the walk back crossed the
    request's seed and delivered an earlier turn's reply, or left raw verdict
    JSON or the synthesis steer as the tail (review of f9fc16bc6, F1: the
    11-11 11:24 Helper report to the owner, refused by the seat rule).

    Only after this request's seed, and only an Assistant's or the Helper's
    words: never pipeline text, a verdict or other JSON, a tool result, the
    model's call markup, or a line handing work to another agent."""
    start = _reuse_turn_seed_index(user_prompt, messages)
    if start is None:
        return None
    for msg in reversed(messages[start + 1:]):
        m = msg or {}
        content = m.get('content')
        if (not isinstance(content, str) or not content.strip()
                or m.get('role') == 'tool'
                or str(m.get('name') or '') not in _REUSE_PROSE_SEATS
                or _reuse_is_pipeline_text(content)
                or '<tool_call>' in content or '<function=' in content
                or any(mention in content.lower() for mention in _REUSE_AGENT_MENTIONS)):
            continue
        if isinstance(retrieve_json(content), (dict, list)):
            continue
        return m
    return None


def _reuse_turn_delivered_send(user_prompt, messages, starts_with=None,
                               asks=False):
    """The text of this turn's newest send_message_to_user that reached the
    person (lifecycle_hooks.send_delivered), or None: the finaliser's answer
    for a turn whose words went out only through the send tool.  Such a turn
    reached the person, so it is not a failed turn (hartos-16's criticism of
    this rework: an ask sent mid-turn, then a pending verdict and an empty
    synthesis round, would otherwise be answered "I couldn't finish that").
    Only after this request's seed; the text is the call's own ``text``
    (_reuse_send_text).  With ``starts_with``, only a send whose text begins
    with it counts: a held step's recorded question is the first 1000
    characters of the send that asked it, and a later send in the same turn
    ("Take your time, Arjun!") is not that question (review of 6e1c93995).
    With ``asks``, the newest delivered send counts only when it asks the
    person something (lifecycle_hooks.send_is_ask), else None: the question
    an unfinished action waits on (review of 7188e162e).

    An ask_person card still waiting for the person is a send that asks: it
    reached their devices and its question is open, so its question
    (_reuse_card_question) counts here as a send that asks would.  Measured
    live 2026-11-17 09:29:44-09:30:47 IST on build 75 (speech agent
    1794540972213, local 4B): the steered round put "What is your mother
    called in Tamil?" on the child's card, then wrote "Good! The person is
    now being asked the question ..." and ended on a verdict; this reader saw
    only sends, so that narration was the reply in the chat.

    The newest, in every round, the steered one included.  An "answer pick"
    (98395453b, then 971c6049a for the steered round only) replied worse in
    shapes it could not tell apart from the one it fixed (a crawl text, an
    earlier lesson or a praise before the short newer send), and the owner
    ruled on 20 Nov 2026: "There would not be any regression."  So a longer
    answer sent before a short narration still replies with the narration
    (research agent 1795014914479, 18 Nov 22:26-22:27 IST): open, for the
    owner's option (b), an end-of-turn reply that never repeats a send the
    person already has."""
    from core.agent_tool_menu import ASK_PERSON_TOOL
    start = _reuse_turn_seed_index(user_prompt, messages)
    if start is None:
        return None
    window = messages[start + 1:]
    call_fn = _reuse_call_id_to_tool_name([window])
    closed_asks = set()
    for msg in reversed(window):
        m = msg or {}
        if m.get('role') != 'tool':
            continue
        responses = m.get('tool_responses')
        for result in reversed(responses if isinstance(responses, list) and responses else [m]):
            if not isinstance(result, dict):
                continue
            call_id = result.get('tool_call_id') or m.get('tool_call_id')
            body = str(result.get('content') or m.get('content') or '')
            if call_fn.get(call_id) == SEND_TOOL and send_delivered(body):
                text = _reuse_send_text(window, call_id)
                if (isinstance(text, str) and text.strip()
                        and (starts_with is None
                             or text.strip().startswith(str(starts_with).strip()))):
                    if asks and not send_is_ask(window, call_id):
                        return None
                    return text
            elif call_fn.get(call_id) == ASK_PERSON_TOOL:
                question = _reuse_card_question(window, call_id, body,
                                                closed_asks)
                if question and (starts_with is None
                                 or question.startswith(str(starts_with).strip())):
                    return question
    return None


def _reuse_sending_message_words(user_prompt, messages, sent):
    """The words of the message whose send delivered ``sent``, when that send
    carried only a piece of them; else None.

    MEASURED live 2026-11-30 10:05:45 IST (Nunba installed build, agent 362
    Story Weaver, REUSE request 98ec08e1): the Assistant wrote the whole
    bedtime story as its message's words and, in the same message, sent only
    the story's last line ("Goodnight, brave Little Turtle and you too.").
    The newest send was the reply, so the person never got the story; the
    next turn (346de66d) also delivered one closing line, its words not
    logged.  Words that hold the send's whole text and more are an answer the
    send delivered in part.  Words that narrate the call ("Let me send a
    proper message to the user instead:") do not hold its text: in the 29-30
    Nov outbound logs, of 37 to 40 messages or sends that carry words (by how
    they are counted; rv_d3ef), exactly one holds its send, the story.

    A narration that quotes its send in full ("I will now send the child
    this praise: <the send>") also holds it, and is then the reply: none in those
    logs, and nothing tells it from a story cheaply (rv_96a5, F2).

    Only the newest message that made a send of ``sent``, after this request's
    seed, and only an Assistant's or the Helper's words (_REUSE_PROSE_SEATS).
    Whitespace is compared collapsed: the words keep their paragraph breaks,
    the send its own spacing."""
    start = _reuse_turn_seed_index(user_prompt, messages)
    piece = ' '.join(str(sent or '').split())
    if start is None or not piece:
        return None
    window = messages[start + 1:]
    for msg in reversed(window):
        m = msg or {}
        words = m.get('content')
        if (not isinstance(words, str) or m.get('role') == 'tool'
                or str(m.get('name') or '') not in _REUSE_PROSE_SEATS):
            continue
        for call in (m.get('tool_calls') or []):
            fn = (call or {}).get('function') or {}
            if (fn.get('name') == SEND_TOOL
                    and _reuse_send_text(window, (call or {}).get('id')) == sent):
                whole = ' '.join(words.split())
                return (words.strip()
                        if piece in whole and len(whole) > len(piece) else None)
    return None


def _reuse_send_reply_text(user_prompt, messages, sent):
    """What the person gets as the reply when ``sent`` is a send this turn
    delivered (the newest, or the one a held step asked with): the words of
    the message that made it, when the send
    carried only a piece of them (_reuse_sending_message_words) and the
    answer rules take them (_reuse_message_is_user_answer); else the send.

    The one rule for every place that replies with a send: the synthesis
    gate's _reply_with_the_send, its held-step branch (the send that asked)
    and the finaliser's own send fallback in get_agent_response.  Refused
    words (a seat's name, an agent mention) leave the send the reply
    (rv_96a5 F1); a turn whose step gave up and whose steered round wrote
    nothing gets the words too (rv_96a5 F4)."""
    words = _reuse_sending_message_words(user_prompt, messages, sent)
    if words and _reuse_message_is_user_answer(
            {'content': words, 'name': 'Assistant', 'role': 'assistant'}):
        return words
    return sent


def _reuse_saved_answer(messages, answer):
    """The words of the message whose save filed them, as a reply message,
    when they are longer than ``answer``, the action's answer written right
    after that save's result; else ``answer``.  The save twin of
    _reuse_sending_message_words: words with a paragraph that IS a value
    they saved are the answer the save filed (#223).

    MEASURED live 2026-12-08 22:43 IST (installed build #37, agent 362 Story
    Weaver, REUSE request msg_1796749957923_dugjm6): the Assistant wrote the
    bedtime story as its message's words and, in the same message, saved the
    story's sung lines with save_data_in_memory; nothing was sent.  After the
    save's result it wrote "Goodnight, dear friend. I've saved your bedtime
    story about the red kite. ...", the action's newest answer, and that note
    was the whole reply (22:54 and 22:59 the same).  Words riding a call are
    never an answer on their own (_reuse_message_is_user_answer, F1 on build
    69), so the story was not a candidate.

    Only when ``answer`` directly follows the result of a call whose message
    made saves alone (_REUSE_SAVE_ONLY_TOOLS), and a paragraph of an
    Assistant's or the Helper's words, media tags out and whitespace
    collapsed, equals a string one of them saved (any string in its arguments
    but the key).  The words through the last such paragraph are the filed
    reply, if the answer rules take them without the call; then the longer of
    that and ``answer``, a tie going to ``answer`` (longest_answer: the
    lesson, not the one-line note after it).  In the outbound logs of 22 Nov -
    9 Dec, 8 save calls carry words: in the 4 Story Weaver stories the <sing>
    paragraph is the saved value, and the words through it are longer than
    the note after the save; in the other 4 no paragraph is a saved value
    (a name quoted in a sentence, "Perfect! The parent has shared ...
    **Amma** ... **Appa**", request 1795337344; a hypothesis list; a name
    read back), so their answer stands whatever its length.  The stories'
    closing "I'll save this interaction and prepare any follow-up actions."
    sits after the filed paragraph and is not told.  Never raises: it sits on
    the reply path."""
    try:
        messages = list(messages or [])
        at = next((i for i, m in enumerate(messages) if m is answer), None)
        result = messages[at - 1] if at else None
        if not isinstance(result, dict) or result.get('role') != 'tool':
            return answer
        from hartos.lifecycle_hooks import _tool_results
        names = tool_call_names([messages])
        call_ids = {c for c, _name, _body in _tool_results(result, names)}
        maker = next((m for m in reversed(messages[:at - 1])
                      if isinstance(m, dict)
                      and any((tc or {}).get('id') in call_ids
                              for tc in (m.get('tool_calls') or []))), None)
        if maker is None or str(maker.get('name') or '') not in _REUSE_PROSE_SEATS:
            return answer
        words = maker.get('content')
        if not isinstance(words, str) or not words.strip():
            return answer
        from hartos.lifecycle_hooks import _saved_leaves
        saved = []
        for call in maker.get('tool_calls') or []:
            fn = (call or {}).get('function') or {}
            if fn.get('name') not in _REUSE_SAVE_ONLY_TOOLS:
                return answer
            try:
                args = json.loads(fn.get('arguments') or '{}')
            except (TypeError, ValueError):
                args = {}
            if isinstance(args, dict):
                # What save_data_in_memory stores, read the way it reads it
                # (a '{' or '[' string is parsed): review rv_R223_F1.
                saved += [' '.join(text.split()) for _path, text in _saved_leaves(
                    '', {k: v for k, v in args.items() if k != 'key'})]
        # The words the save filed: a paragraph of them IS a value it saved
        # (its sung or plain words, tags aside).  A value quoted inside a
        # sentence ("Mother **Amma**, Father **Appa**. I'll note that")
        # is the narration's, not filed words (review rv_R231_223 F1).  The
        # reply runs through the last such paragraph: what the words write
        # after it narrates the call (F1, build 69), as the live stories'
        # "I'll save this interaction and prepare any follow-up actions."
        from integrations.channels.media.tts_text_normalizer import (
            words_without_media_tags)
        pieces = {piece for piece in saved if piece}
        parts = re.split(r'(\n\s*\n)', words)
        last = max((at for at in range(0, len(parts), 2)
                    if ' '.join((words_without_media_tags(parts[at]) or '').split())
                    in pieces), default=None)
        if last is None:
            return answer
        filed = {'content': ''.join(parts[:last + 1]).strip(),
                 'name': 'Assistant', 'role': 'assistant'}
        if not _reuse_message_is_user_answer(filed):
            return answer
        return longest_answer([filed, answer],
                              text_of=lambda m: (m or {}).get('content'))
    except Exception as err:
        _ctx_safe_log('warning', f"[SYNTHESIS] saved answer unreadable: "
                                 f"{err!r}; the action's answer stands")
        return answer


def _reuse_card_question(messages, call_id, body, closed_asks):
    """The question the ask_person call ``call_id`` put on the person's
    card, when its result ``body`` says the card is on their devices and not
    answered ('waiting_for_person'); else None.

    The walk that calls this goes newest first, so ``closed_asks`` holds the
    ask ids a newer result of the tool said are no longer open (answered,
    dismissed, expired): a card answered later in the turn is not the
    question.  A call that reads an earlier ask by its ``ask_id`` puts no
    new card out, so it is never the question; the card's own call is.

    The question is read off the call's own ``component``, the card
    person_ask showed: a field's label that asks, else its title or reason
    that asks (an approval asks in its reason), else its reason (a file ask
    says what it asks for).  Asking means a question mark person_ask itself
    counts (_QUESTION_MARKS)."""
    from core.agent_tool_menu import ASK_PERSON_TOOL
    from integrations.agent_engine.person_ask import _QUESTION_MARKS
    try:
        reply = json.loads(body)
    except (TypeError, ValueError):
        return None
    if not isinstance(reply, dict):
        return None
    ask_id = str(reply.get('ask_id') or '')
    if reply.get('status') != 'waiting_for_person':
        if ask_id:
            closed_asks.add(ask_id)
        return None
    if not ask_id or ask_id in closed_asks:
        return None
    args = None
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        for tc in (m.get('tool_calls') or []):
            fn = (tc or {}).get('function') or {}
            if (tc or {}).get('id') == call_id and fn.get('name') == ASK_PERSON_TOOL:
                args = fn.get('arguments')
    try:
        if isinstance(args, str):
            args = json.loads(args)
        if not isinstance(args, dict) or str(args.get('ask_id') or '').strip():
            return None
        card = args.get('component')
        if isinstance(card, str):
            card = json.loads(card)
    except (TypeError, ValueError):
        return None
    if not isinstance(card, dict):
        return None
    fields = card.get('fields')
    labels = ([f.get('label') for f in fields if isinstance(f, dict)]
              if isinstance(fields, list) else [])
    texts = [t.strip() for t in (*labels, card.get('title'), card.get('description'))
             if isinstance(t, str) and t.strip()]
    asking = next((t for t in texts
                   if any(mark in t for mark in _QUESTION_MARKS)), None)
    reason = card.get('description')
    return asking or (reason.strip() if isinstance(reason, str) and reason.strip()
                      else None)

# _REUSE_SAVE_ONLY_TOOLS (imported above) is core.constants
# .BOOKKEEPING_SAVE_TOOLS: the saves of the agent's own notes, whose result
# the person never reads.  It is imported, not built here, because the
# extract-and-exec tests lift every _REUSE_* assignment on its own.


def _reuse_turn_written_reply(user_prompt, group_chat):
    """The reply the step before the turn's saves wrote, when the turn ends
    on steps that only SAVE; else None, and the caller recovers as before.

    MEASURED live 2026-11-09 12:52 IST (agent 54, msg_1794208521422_odljlx):
    step 2 ("Write this turn's reply to the learner yourself ...") wrote the
    learner an honest answer, and step 3 ("Call save_data_in_memory ...")
    ended the turn.  Step 3's last line was the model's answer to the
    fabrication re-steer ("report the actual returned result verbatim"):
    "Great! The progress has been saved successfully ... Page range: 1-12"
    (it had saved 1-2).  _reuse_written_answer, bounded at the LAST action's
    dispatch, delivered that line as the whole reply; on 11-07 the same shape
    delivered an apology for "the confusion".

    Only when the last step's named tools are all saves (_REUSE_SAVE_ONLY_TOOLS,
    read from its own words as the gates read them,
    _reuse_step_referenced_tools): a save is nothing the person reads, so its
    lines answer the gate, not the person.  A last step naming any other tool
    keeps today's recovery: its result IS the answer ("Use google_search ...
    tell the learner the number"; the first cut took every tool step and
    replied "Sure, let me look that up", review of the uncommitted fix).

    The reply is then read from the window of the step just before the
    turn's trailing saves, whatever that step is: a writing step's lesson, or
    what a search or memory read step wrote after its result.  Not an earlier
    step: when that step wrote nothing, the person's answer is not in some
    earlier step's opening line ("Sure, let me look that up"), so this
    returns None (review of fffdffc96, F2 and F3: 10 of the 89 desktop flows
    that end on a save have a tool step there, and 52 have no writing step
    at all).  In that window, the longest written answer (the lesson, not a
    one-line note after it; a tie goes to the newer), the choice
    lifecycle_hooks._derive_written_answer makes.  _reuse_written_answer,
    which reads the last action's tail, keeps its newest-first choice.  A
    message that carries a tool call is the model's note to its tool and
    never a candidate (_reuse_message_is_user_answer; F1, live on build 69).
    Never earlier than this request's seed, the newest copy of it in the
    log: without a seed for this request (no entry, or the seed fell back to
    the bare words) it returns None.
    """
    try:
        from hartos.lifecycle_hooks import latest_dispatch_before
        messages = list(getattr(group_chat, 'messages', None) or [])
        boundary = _reuse_turn_seed_index(user_prompt, messages)
        if boundary is None:
            return None
        named = {}

        def _saves_only(action):
            if action not in named:
                named[action] = set(_reuse_step_referenced_tools(
                    user_prompt, action, group_chat))
            return bool(named[action]) and named[action] <= _REUSE_SAVE_ONLY_TOOLS

        last = latest_dispatch_before(messages, len(messages))
        if last is None or not _saves_only(last):
            return None
        step, found = None, []           # found: newest first
        for idx in range(len(messages) - 1, boundary, -1):
            action = latest_dispatch_before(messages, idx)
            if step is None:
                if action is None or _saves_only(action):
                    continue                 # one of the turn's trailing saves
                step = action
            elif action != step:
                break                        # past that step's window
            msg = messages[idx]
            if not (_reuse_message_is_user_answer(msg) and is_written_answer(msg)):
                continue
            found.append(msg)
        return longest_answer(list(reversed(found)),
                              text_of=lambda m: m.get('content'))
    except Exception as err:
        _ctx_safe_log('warning', f"[SYNTHESIS] turn reply unreadable for "
                                 f"{user_prompt}: {err!r}; the action's "
                                 f"recovery decides")
        return None


def _reuse_completion_evidence(user_prompt, action_id, group_chat):
    """Locate the receipt the REUSE gate just proved.

    The fabrication gate remains the one judge of whether every tool named by
    the action produced a real result.  This helper only projects that existing
    judgment into lifecycle_hooks' shared ``{message_index, kind}`` envelope so
    REUSE and CREATE persist and learn from completion through the same path.

    It searches the SAME lists the gate reads (_reuse_evidence_sources): the
    group log first, then each participant's pairwise buffer.  A buffer receipt
    carries its address (source/agent/peer) so lifecycle_hooks.resolve_receipt
    reads it back from that list.  Measured 2026-09-24 on nightly 8a11925: this
    helper read the group log only, the gate credited results that lived only
    in a buffer, and 362 actions ended GAVE_UP with 0 committed.

    A step whose words name no tool is done by its written answer, or else by
    the send that delivered its output to the person
    (lifecycle_hooks.user_output_receipt, the rule CREATE's
    derive_completion_evidence reads too), and by no other tool's result.  A
    step flagged 'no' is not done by its send: that send is its ask.
    """
    try:
        messages = getattr(group_chat, 'messages', None)
        if not isinstance(messages, list):
            return None
        dispatch_index = _reuse_latest_dispatch_index(messages, action_id)

        task = user_tasks.get(user_prompt)
        action_text = action_own_text(task.get_action(int(action_id) - 1)).lower() \
            if task else ''
        agents = list(getattr(group_chat, 'agents', None) or [])
        _all_names, referenced = _reuse_registered_and_referenced_tools(
            agents, action_text)

        # An ask-only step (#161) on a turn that may carry the person's reply
        # (their own, or a goal's carrying their card's answer, B2b).  Any
        # other daemon turn records no ask here: the owner ruled 2026-10-31
        # that a background step's question goes to the goal's owner through
        # the goal (parts B1-B3), and window_asked below keeps its question
        # from completing the step.  Decided before the
        # named-tool branch, because an ask step that names
        # send_message_to_user in its words would otherwise complete on its
        # own ask.  The reply this turn carries is the evidence; else a
        # question found in the window is recorded as the ask and the caller
        # holds the step; else nothing reached the person as an ask (an
        # output step whose written answer is its output, Critical 1) and the
        # parent's paths below decide.  A step is one when this run asked the
        # person (_reuse_ask_only_step, D3): a send that asks is never its
        # receipt, the answer is.  Its written answer counts as the ask when
        # its words name the send tool or this run's verdict is 'pending'
        # (rv_d3wa, option A-prime: else the under-report escape advanced a
        # no-tool step and the parent path completed it on its own question).  Whose turn it is, and the id
        # the ask is recorded under, come from the turn's OWN id
        # (_reuse_turn_request_id), as in the gate: a daemon tick landing on
        # the session rewrites its latest id while a person's turn runs, and
        # this turn then ended GAVE_UP (rv_reuse2's review of 063325b58).
        _turn_request_id = _reuse_turn_request_id(user_prompt)
        if (_reuse_turn_carries_a_reply(user_prompt, action_id)
                and _reuse_ask_only_step(user_prompt, action_id, group_chat)):
            reply, owed = _reuse_reply_receipt(user_prompt, action_id, group_chat,
                                               action_text, referenced, messages)
            if reply:
                if owed:
                    return None
                # The step asked again after the reply (a send after it that
                # asks): the reply answered the earlier ask, and the step now
                # waits on its new question, so the reply is not its receipt.
                # The S2b rule both sub-step holds use takes that wait, the
                # reply recorded through the one writer (#295 F7, M2: live
                # 2026-11-26 20:38:03 IST, step 6 completed on her reply with
                # two newer questions out, and step 8 asked a third).
                if _reuse_hold_substeps_for_the_reply(user_prompt, action_id, group_chat):
                    return None
                return reply
            if _reuse_record_ask_in_window(
                    user_prompt, action_id, group_chat, messages, dispatch_index,
                    written_counts=(SEND_TOOL in referenced
                                    or _reuse_verdict_is_pending(group_chat)),
                    request_id=_turn_request_id):
                return None

        if referenced:
            wanted = set(referenced)
            sources = [(src, msgs) for src, msgs
                       in _reuse_evidence_sources(group_chat, agents)
                       if isinstance(msgs, list)]
            call_fn = _reuse_call_id_to_tool_name([msgs for _s, msgs in sources])
            seen = getattr(task, 'evidence_seen_call_ids', set()) if task else set()
            seen = seen if isinstance(seen, (set, frozenset)) else set()
            _every_msg = [m for _s, msgs in sources for m in msgs]
            _terms = _reuse_early_send_terms(user_prompt)
            from hartos.lifecycle_hooks import (
                _read_once, choice_member_came_back_empty, step_results_came_back)
            # Once per pick, on the span the gate reads (hartos-73's review of
            # eac3fe98e: rebuilt per empty choice result, 2.8 s a round).
            _came_back = _read_once(lambda: step_results_came_back(
                [m_ for _s, m_ in sources], int(action_id), seen=seen))
            _spent = _reuse_steers_spent(user_prompt, int(action_id))

            def _is_named_result(msg, msgs=None, idx=None, early=False):
                """This tool message carries an unseen, non-failed result of a
                tool the action names -- the gate's own rule, one copy.  A send
                that asked the person something is never one
                (lifecycle_hooks.send_is_ask): its answer is the receipt.
                ``early``: the message sits before this action's dispatch, so
                only a send credited_early_send credits to it counts."""
                if not isinstance(msg, dict) or msg.get('role') != 'tool':
                    return False
                responses = msg.get('tool_responses')
                for result in (responses if isinstance(responses, list)
                               and responses else [msg]):
                    if not isinstance(result, dict):
                        continue
                    call_id = result.get('tool_call_id') or msg.get('tool_call_id')
                    # The aggregate's content only for a result that carries
                    # none at all, as the gate's _work_results reads it: an
                    # empty send result never borrows its neighbour's "sent"
                    # (hartos-00's review of 476bbd5d8).
                    body = result.get('content')
                    if body is None:
                        body = msg.get('content')
                    body = str(body or '')
                    credited = msgs is not None and credited_early_send(
                        user_prompt, msgs, idx, call_id, body, int(action_id), **_terms)
                    if early and not credited:
                        continue
                    if (call_id in seen and not credited) or HISTORICAL_TOOL_PLACEHOLDER in body:
                        continue
                    _fn = call_fn.get(call_id) or result.get('name')
                    if not tool_reply_is_step_work(body, _fn):
                        continue
                    # An empty result of one of the step's choices is no
                    # receipt while the choice has better to give (the
                    # gate's own rule and builder, one copy each).
                    if choice_member_came_back_empty(
                            action_text, referenced, _fn, body, _came_back, _spent):
                        continue
                    if _fn == SEND_TOOL and (
                            send_is_ask(_every_msg, call_id)
                            or delivered_text(_every_msg, call_id, body) is None):
                        # An ask, a send that reached nobody, or a send that
                        # carried no written work: the gate's own rule.
                        continue
                    # By either of a tool's names (core.constants.tool_name_in).
                    if tool_name_in(_fn, wanted):
                        return True
                return False

            # What each list held, logged on a miss.  Live 2026-09-24 16:49-
            # 18:55 (dffb deployed): the gate passed and this found nothing 16
            # times, and nothing said whether the lists lacked a dispatch
            # marker or lacked the result.
            looked = []
            for source, msgs in sources:
                # Each list is held to its OWN dispatch window: a buffer also
                # carries earlier actions' turns.
                start = _reuse_latest_dispatch_index(msgs, action_id)
                looked.append((source, msgs, start))
                if start is None:
                    continue
                for idx in range(len(msgs) - 1, start, -1):
                    if _is_named_result(msgs[idx], msgs, idx):
                        return {**(source or {}), 'message_index': idx,
                                'kind': 'tool_receipt'}
                # This action's own output sent while the step before it ran:
                # back through that step's window (its re-steers included),
                # credited sends only (credited_early_send holds the rule).
                _before = None
                for idx in range(start - 1, -1, -1):
                    _m = msgs[idx]
                    _aid = (dispatch_action_id(_m.get('content'))
                            if isinstance(_m, dict) else None)
                    if _aid is not None:
                        if _before is None or _aid == _before:
                            _before = _aid
                            continue
                        break
                    if _is_named_result(_m, msgs, idx, early=True):
                        return {**(source or {}), 'message_index': idx,
                                'kind': 'tool_receipt'}
            # A held tool step that asked (the gate's _tool_step_asked):
            # on the person's reply turn, with no tool of the step owed since
            # the reply (a read before the question stands, by order), the
            # reply is its receipt, as for an ask step above (the same two
            # reads, and the commit gate's _user_reply_is_the_evidence).  A
            # tool that ran after the reply is found first, as before.
            if _reuse_turn_carries_a_reply(user_prompt, action_id):
                reply, owed = _reuse_reply_receipt(user_prompt, action_id, group_chat,
                                                   action_text, referenced, messages)
                if reply and not owed:
                    return reply
            _ctx_safe_log('warning', (
                f"[REUSE-VERIFY] receipt search for action {action_id} found "
                f"none: " + ', '.join(
                    f"{'group' if src is None else src['agent'] + '->' + str(src['peer'])}"
                    f"(len={len(msgs)}, "
                    f"dispatch={'none' if start is None else start}, "
                    f"unseen_named={sum(1 for m in msgs if _is_named_result(m))})"
                    for src, msgs, start in looked)
                + f" for session: {user_prompt}"))
            return None

        # A question out and no answer yet: no line written after it is the
        # step's output, on any turn (lifecycle_hooks.window_asked, CREATE's
        # rule too).  hartos-00's review of 7043d635e: on a daemon tick the
        # live shape asked and then completed on the model's next "Noted.".
        if window_asked(messages, action_id, recorded_answers(
                user_prompt, action_id, _reuse_action_flow(user_prompt, action_id))):
            return None
        answer = (_reuse_written_answer(group_chat)
                  if dispatch_index is not None else None)
        if isinstance(answer, dict):
            for idx in range(len(messages) - 1, dispatch_index, -1):
                if messages[idx] is answer or messages[idx] == answer:
                    # The Assistant's, in whichever role this log holds it: a
                    # native autogen log reads a plain reply as role 'user', a
                    # resynced one as 'assistant'.  Measured live 2026-10-06
                    # 01:26 (agent 54): the role was tested here as
                    # 'assistant' only, so a lesson the Assistant had just
                    # written was "no canonical receipt" and the action
                    # GAVE_UP.  The same predicate the shared gate applies to
                    # this message afterwards.
                    if is_written_answer(answer):
                        return {
                            'message_index': idx,
                            'kind': 'user_visible_result',
                        }
                    break
        # No written answer: the send that delivered the step's output, for a
        # step that does not wait on the person.  Live 2026-10-31 17:13 IST
        # (agent 45620673143 action 3): the output went out as a send and the
        # step GAVE_UP with "no canonical receipt in its dispatch window".
        return _reuse_output_send(user_prompt, action_id, group_chat)
    except Exception:
        return None


def _reuse_output_send(user_prompt, action_id, group_chat):
    """The send that delivered a no-tool step's output, as evidence, or None:
    lifecycle_hooks.user_output_receipt with this session's watermark, and
    the step waiting on the person when this run's verdict says so (status
    pending): the owner, on 476bbd5d8, the output is the completed-state
    JSON, and an ask's verdict is pending.  A saved "can run without the
    user" flag no longer decides it (owner 2026-12-02, D3).  One call for the receipt finder
    above and the no-output gate in _advance_reuse_action, so the gate never
    refuses as "no output" a step the finder would commit on its send."""
    task = user_tasks.get(user_prompt)
    seen = getattr(task, 'evidence_seen_call_ids', None)
    seen = seen if isinstance(seen, (set, frozenset)) else set()
    return user_output_receipt(
        user_prompt, action_id, group_chat, seen,
        waits_on_person=verdict_waits_on_person(_reuse_latest_verdict(group_chat)))


# Asks for the ONE thing the round never produced.  Deliberately names the
# response_format key the prompt already defines, so the existing extractor
# unwraps it with no new parsing rule.
#
# USED ONLY WHEN THE TOOLS REALLY RAN.  This text asserts completion, and for
# a long time it was the ONLY steer — posted whenever the tail was control
# JSON, with no reference to whether anything had executed.  Measured live
# 2026-09-09 08:14:20 (agent 33323830039): the fabrication gate had just
# refused action 2 ("executed=[]; unrun=['execute_windows_or_android_command']",
# 0 advances) and this steer still told the model its tools had already run,
# so the user was told "The directory change ... has been successfully
# completed."  The model was obeying an instruction, not hallucinating.
# HOW to reply, in ONE place, appended to both steers below.
#
# Both used to end "Reply to @user with exactly: {"message2userfinal":
# "<your answer here>"}".  Live 2026-09-09 18:25:22 (agent 33323830039) the
# model reproduced that literal as the whole reply of a 313-second turn.
# "with exactly" is an instruction to copy; same finding as the false-premise
# wording above -- obeying an instruction, not hallucinating.  So no copyable
# literal ships: the slot is described, not shown.
#
# ONE constant because that session logged `unrun=none`, i.e. the COMPLETE
# steer fired -- a fix applied to one copy would have missed the failing path,
# which is exactly what happened to the D44 scope fix the same evening.
#
# Keeps the message2userfinal name (get_agent_response unwraps it, #797/D31)
# and carries no braces, so .format(unrun=...) below stays safe.
#
# _REUSE_SYNTHESIS_ANSWER_VALUE: the clause every wording of the shape has
# carried, and what _reuse_is_pipeline_text keys on.  e0661827a reworded the
# part before it
# ("only key" -> "answer key"), and the recogniser, keyed on the whole shape,
# then let the 2026-09-10 steer the user received pass as an answer again
# (tests/unit/test_reuse_never_delivers_its_own_steer.py, red from 10-25).  A
# steer written before a rewording still sits in stored conversations, so the
# marker is the part a rewording of the key leaves alone.
_REUSE_SYNTHESIS_ANSWER_VALUE = (
    "and whose value is the answer itself, written out as sentences the user "
    "will read. Substitute the real text — a placeholder, an empty value, or "
    "anything in angle brackets is not an answer."
)
_REUSE_SYNTHESIS_ANSWER_SHAPE = (
    "Address your reply to @user, and send one JSON object whose answer key is "
    "message2userfinal " + _REUSE_SYNTHESIS_ANSWER_VALUE
)


def _reuse_answers_the_synthesis_steer(messages):
    """Whether the newest message was written in answer to the synthesis steer,
    i.e. is the turn's reply and not the agent's thinking.

    Walks back to the newest STEERING-seat message (_REUSE_STEER_INITIATOR_NAMES)
    and asks whether it carries _REUSE_SYNTHESIS_ANSWER_VALUE, the clause both
    synthesis steers end with (also after .format(unrun=...)): keyed on what the
    steer says, never on the reply's wording.  The verifier is stepped past: its
    verdict does not change what the Assistant was asked to write.  A newer
    steering-seat message without the marker (the next action's dispatch)
    means the text after it is work again.

    Live 2026-12-01, request bf716210: the Assistant answered the INCOMPLETE
    steer in plain prose after the StatusVerifier had spoken; that prose went
    out as a thinking bubble at 12:27:12 and [SYNTHESIS] delivered the same
    words as the reply at 12:27:53.  Fails open to False (the text is then
    shown as thinking, as before)."""
    try:
        for m in reversed(list(messages or [])[:-1]):
            if isinstance(m, dict) and str(m.get('name') or '') in _REUSE_STEER_INITIATOR_NAMES:
                return _REUSE_SYNTHESIS_ANSWER_VALUE in str(m.get('content') or '')
    except Exception:
        return False
    return False
# "only key" until 19836e605's review: it contradicted the reply schema,
# which now also offers `media`.  "answer key" leaves room for it.
#
# SAYS NOTHING ABOUT MEDIA, deliberately, and e0661827a got this wrong: it
# appended "Attach no media here: nothing ran that could ground a file" to
# THIS shared text, which both steers end with -- including
# _REUSE_SYNTHESIS_STEER, which fires when the tools DID all run.  So it
# forbade media on the one path where media is grounded, and the comment
# justifying it ("fires exactly when the action's tools did not run") was
# contradicted by its own use at :4962.  The rule belongs to the INCOMPLETE
# steer alone, and lives there now.

# "using the real tool results from this conversation" WAS A FALSE PREMISE
# whenever the tools ran and returned NOTHING, and this file already records
# what a false premise does here — see the note above
# _REUSE_SYNTHESIS_STEER_INCOMPLETE: "The model was obeying an instruction,
# not hallucinating."  That fix corrected the premise for "the tools did not
# run"; this is the complementary case, tools RAN and returned EMPTY.
#
# Measured live 2026-09-10 15:14:12 (agent 92583386981, driven as its owner,
# AFTER a3905aabf so the store was genuinely consulted):
#   SimpleMem search took 0.002s, 0 results
#   tool result  res_in_filter": []  x14, zero non-empty payloads
#   15:15:16 [SYNTHESIS] ... unrun=none   -> THIS steer, not the INCOMPLETE one
#   15:15:21 [SYNTHESIS] round returned (14 -> 17 msgs)  (+3 = a real turn)
# and the user was told "you are currently at a B1 level and have a
# vocabulary of about 1,500 words".  Neither figure appears in any tool
# output in that window.  A language learner cannot tell that is invented.
#
# So the premise is now stated conditionally and the empty case is named.
# This is an INSTRUCTION, not a gate: it removes the sentence that invited
# the invention.  A hard groundedness check is separate and still open
# (#817) — do not read this as making fabrication impossible.
_REUSE_SYNTHESIS_STEER = (
    "The actions are finished and their tools have already run — do NOT run "
    "any tool again and do NOT emit another status object. Write the ANSWER "
    "for the user now, in your own words, using ONLY what the tool results "
    "in this conversation actually contain. If those results are empty or do "
    "not contain the information that was asked for, say so plainly and say "
    "what you can do next — do not supply values, figures or facts of your "
    "own. " + _REUSE_SYNTHESIS_ANSWER_SHAPE
)

# The same request, minus the false premise, for the case the gate says some
# tool did NOT execute.  SCOPED TO THE ACTION, because that is all the
# evidence covers: the caller computes `unrun` from
# _reuse_outstanding_tools(user_prompt, _reuse_current_action_id(...), ...)
# i.e. outstanding for the CURRENT action.  Saying "in this conversation"
# generalised that per-action fact and was FALSE whenever an earlier action
# had run the same tool -- measured live 2026-09-09 on agent 33323830039:
# execute_windows_or_android_command ran at 18:10:07 and FAB-GUARD recorded
# unrun=[] for action 1 at 18:10:19, yet the 18:10:32 steer told the model
# it had never executed, while the SAME steer orders it to "use only the
# real tool results present in this conversation".  Two contradictory
# instructions in one message.  Names the tools so the answer can be specific: a
# model told only "something failed" writes a vaguer report than the user
# deserves.  Asks for the SAME message2userfinal key, so the existing
# extractor unwraps it unchanged (a different shape would produce an answer
# nobody reads — #797/D31).
#
# THE SLOT CARRIES WHAT IS UNFINISHED, not only unrun tool names.  An action
# can be unfinished with nothing outstanding for the tool gate: a PROSE action
# that GAVE UP (measured live 2026-09-24 21:17:52, agent 88094979291 --
# "Action 1: in_progress -> gave_up", then 74 ms later its promise was
# recovered as the answer), or a turn that stopped mid-recipe.  The caller
# fills {unrun} with per-action clauses ("these tools did not run for action
# 1: X", "action 1 gave up ...", "actions 2 to 4 were not reached"), so every
# clause keeps the per-action scope the evidence has.
_REUSE_SYNTHESIS_STEER_INCOMPLETE = (
    "Do NOT run any tool again and do NOT emit another status object. Not "
    "every action this request needed was done: {unrun}. Write the "
    "ANSWER "
    "for the user now, in your own words: report what WAS actually done, "
    "using only the real tool results present in this conversation, and say "
    "plainly which part could not be completed. Do not describe unexecuted "
    "work as done. Attach no media: this turn did not finish, so no file in "
    "it is vouched for. " + _REUSE_SYNTHESIS_ANSWER_SHAPE
)
# The media rule is HERE and not in the shared shape, because only this
# branch knows the turn is incomplete.  Why it exists: an image beside an
# answer nothing grounded is read as evidence FOR it, and this is the
# branch behind "4000" where the page said 47.3 (measured 12:07 2026-10-25).
#
# WORDED FOR WHEN IT ACTUALLY FIRES.  bc93648fa said "nothing ran here that
# could ground a file", and that was still false: the gate is `_unrun OR
# _unfinished` (:5221), so this steer also reaches a turn whose EARLIER
# actions ran their tools -- the same message would then say "report what
# WAS actually done using the real tool results" and "nothing ran". It
# claims only what the gate knows: the turn did not finish.
#
# No braces, so .format(unrun=...) stays safe.


# THE HONEST ANSWER WHEN THE LOOKUP FOUND NOTHING.  Authored here, not asked
# of the model, because THREE live runs proved an instruction does not hold.
# Agent 92583386981, same prompt, driven as its owner:
#   14:58:34  "...you are currently at a B1 (Intermediate) CEFR level..."
#   15:14:12  after a3905aabf (read fixed, store really queried, 0 results)
#             "...a B1 level and have a vocabulary of about 1,500 words"
#   15:23:56  after b8dd44a49, with the explicit honesty instruction VERIFIED
#             delivered in-window ("If those results are empty" x3, old
#             premise x0) — "...a B1 (Intermediate) CEFR level. You have a
#             strong vocabulary for daily topics..."
# Every figure invented; res_in_filter":[] x14 and "SimpleMem search took
# 0.002s, 0 results" in each of the last two windows.
#
# Carries NONE of the _reuse_is_pipeline_text markers, so a5855f996's refusal
# cannot swallow it, and it reads as prose so the extractor delivers it.
# Never '' — #797/D31 stands.
_REUSE_NO_DATA_REPORT = (
    "I checked, and there is nothing recorded for that yet — the lookup came "
    "back empty. I have not made anything up to fill the gap. Tell me where "
    "you would like to start and I will record it as we go."
)


def _reuse_result_is_vacuous(body):
    """True when one tool RESULT carries no data.

    The ONE rule lives in core.constants.tool_result_is_empty, which the
    completion gates' choice rule reads too (lifecycle_hooks.choice_member_
    came_back_empty); this name stays for its callers here.  It fails open
    (a body it cannot parse is substantive), a 0 or a False is data, and an
    empty web search's sentence (EMPTY_SEARCH_RESULT) is emptiness
    (rv_4301 S1).
    """
    from core.constants import tool_result_is_empty
    return tool_result_is_empty(body)


def _reuse_tool_results_all_vacuous(group_chat, agents, seen_ids, names):
    """True ONLY when the tools this action NAMED all came back empty.

    `names` is the action's REFERENCED tools.  Judging any tool result was
    the defect: live 2026-09-10 15:37, action 1 named ['get_chat_history']
    and its result was {"res_in_filter": []}, but send_message_to_user had
    also run and its receipt -- "Message sent successfully to user with
    request_id: ..." -- is not JSON, so the vacuity test failed open and one
    unnamed delivery tool's ACK vetoed the whole gate.  This family's rule,
    already stated above _reuse_fabricated_tools, is to key on the SPECIFIC
    function name and never on "any tool ran".

    Reads through ``_reuse_evidence_msg_lists`` — the ONE definition of where
    tool evidence lives — so this cannot look somewhere the fabrication gate
    does not.  Scoped by the SAME ``evidence_seen_call_ids`` watermark that
    gate uses, so a stale empty result from an earlier action cannot speak
    for this one (the failure that watermark exists to stop).

    Returns False when there are no tool results at all, which is what makes
    a PROSE action safe: it names no tool, produces no results, and must
    never be answered with "the lookup came back empty".

    Fail-open on anything unexpected — the caller then keeps its existing
    behaviour, i.e. this can only ever REPLACE an invented answer, never
    suppress a real one.
    """
    if not names:
        return False
    found = False
    try:
        _lists = _reuse_evidence_msg_lists(group_chat, agents)
        _call_fn = _reuse_call_id_to_tool_name(_lists)
        for _ml in _lists:
            for m in (_ml or []):
                if not isinstance(m, dict) or m.get('role') != 'tool':
                    continue
                _rs = m.get('tool_responses')
                entries = _rs if isinstance(_rs, list) and _rs else [m]
                for r in entries:
                    if not isinstance(r, dict):
                        return False
                    _cid = r.get('tool_call_id') or m.get('tool_call_id')
                    if _cid and _cid in (seen_ids or set()):
                        continue           # an earlier action's work
                    if _call_fn.get(_cid) not in names:
                        continue           # not a tool this action named
                    found = True
                    if not _reuse_result_is_vacuous(r.get('content')):
                        return False
    except Exception:
        return False
    return found


def _reuse_synthesis_turn(user_prompt, group_chat, manager, chat_instructor):
    """Give the synthesis the one turn the pipeline never gives it.

    Posts through ``chat_instructor.initiate_chat(recipient=manager, ...)`` —
    the same initiator, recipient and kwargs every other steer in this file
    uses (see ``_advance_or_steer`` and the two StatusVerifier recovery
    sites), so the reply lands in ``group_chat.messages`` where the extractor
    already reads it.  No new publisher, no second delivery path.

    Bounded by the group's own ``max_round=10``; at the measured closing pace
    (~1-3 s per speaker turn on 2026-09-09 04:14:10-19) that is ~10-30 s.
    Deliberately does NOT pass ``max_turns``: no sibling call does, and the
    installed autogen's support for it could not be verified from the shipped
    bundle (no loose conversable_agent.py, no library.zip member).

    Called from the post-loop extractor ONLY, which runs exactly once per
    turn — so no latch is needed to keep it from firing twice.

    Returns True when a steer was posted.  Never raises: this is the last step
    before the user gets an answer, and an exception here would turn a bad
    reply into no reply.
    """
    # A STEP HOLDING FOR THE PERSON'S ANSWER, ITS QUESTION OUT THIS TURN.  The
    # turn's exit hold (_reuse_hold_ask_at_turn_exit) runs before this gate,
    # so the hold and its open ask are already recorded, and whatever the
    # group wrote after the question is not for the person.  Measured live
    # 2026-11-12 on agent 1793366231447 (speech therapy, family names), two
    # tails, one rule:
    #   21:17:44-21:18:38 IST, build 72: action 1 sent "Please tell me
    #   Arjun's mother and father names" and held; the verifier's verdict was
    #   the tail, the steer below handed the group another round WITH ITS
    #   TOOLS (54 s, a second meta message, two ask cards), and the reply the
    #   person read was the raw {"status": "requires_breakdown", ...} JSON.
    #   22:4x IST, build 74 (18582f23e, this branch placed after the
    #   needs-synthesis return): action 3 sent "Arjun, who is this, Amma or
    #   Appa?" and held; the tail was the model's narration ("I see that the
    #   conversation is currently waiting for Arjun ..."), which reads as an
    #   answer, so the gate returned first and the narration was the reply.
    # The reply to a held turn is its question, or the words of the message
    # whose send carried only a piece of them (#354): the ask record's own
    # text, taken only when it was put in THIS turn's request and reached the
    # person ('send' or 'reply', record_ask_delivered), else the gate goes on
    # as before.  Appended as the tail like the recoveries below (unless the
    # tail already is it), so the extractor delivers it.
    try:
        # This turn's id, read as the ask writer reads it
        # (_reuse_note_ask_and_wait): the session's latest id can be another
        # arrival's by now (rv_f436 F2).
        _this_turn = str(_reuse_turn_request_id(user_prompt)
                         or request_id_list.get(user_prompt) or '')
        _held = _reuse_held_action(user_prompt)
        # A warm session running a finished flow again holds on a stale
        # ledger copy: the wait is taken on ActionState only, which the
        # ledger reader above cannot see (mark_action_waiting_for_user's
        # known limit).  person_waits_on_ask_from sees it, and a hold never
        # moves the pointer, so a stale hold is answered like a fresh one
        # (rv_f436 F1; rv_e70a F1: a sent question followed by the model's
        # narration replied with the narration).
        if _held is None and person_waits_on_ask_from(user_prompt, _this_turn):
            _held = _reuse_current_action_id(user_prompt)
        _ask = (ledger_open_ask(user_prompt, _held,
                                _reuse_action_flow(user_prompt, _held))
                if _held is not None else None) or {}
        _question = _ask.get('question')
        if (isinstance(_question, str) and _question.strip()
                and _this_turn and str(_ask.get('request_id') or '') == _this_turn
                and _ask.get('via') in ('send', 'reply')):
            _msgs = group_chat.messages
            # A sent question is the send's own text: the record keeps only
            # its first 1000 characters (record_ask_delivered), so a long
            # send whose question comes last would reply without the
            # question (review of f821c3942, MF-2: a 1313-char send).  The
            # record's text stays the answer when the window has no send.
            # Only the send that asked it: a later send this turn is not the
            # question (review of 6e1c93995).  A send that carried only a
            # piece of its message's words (a story, then its last line as
            # the ask) replies with those words, by the one send-reply rule
            # (_reuse_send_reply_text, #354; rv_cf38 Q3).
            _words = False
            if _ask.get('via') == 'send':
                _sent = _reuse_turn_delivered_send(user_prompt, _msgs,
                                                   starts_with=_question)
                if _sent:
                    _question = _reuse_send_reply_text(user_prompt, _msgs, _sent)
                    _words = _question != _sent
                if not _words:
                    # The reply is the send again: a voiced send was heard
                    # when it went out, so the turn's speech does not say
                    # it twice (#403, live 19 Dec 2026 12:30 IST).  A piece
                    # send's whole message was never heard and is said.
                    try:
                        from core.peer_link.crossbar_publish import (
                            note_reply_is_a_send)
                        note_reply_is_a_send(_this_turn, _question)
                    except Exception as _note_err:
                        logger.warning(
                            "held-step reply of action %s not noted as its "
                            "send: %s", _held, _note_err)
            elif _ask.get('via') == 'reply':
                # The same cut for a written answer returned as the reply
                # (#436): the person gets the whole line the record begins.
                _written = _reuse_written_answer(group_chat)
                _whole = _written.get('content') if isinstance(_written, dict) else None
                if isinstance(_whole, str) and _whole.startswith(_question):
                    _question = _whole
            if not _msgs or (_msgs[-1] or {}).get('content') != _question:
                _msgs.append({'content': _question,
                              'name': 'Assistant',
                              'role': 'assistant'})
            try:
                _what = ("the words its message wrote, of which the send "
                         "carried only a piece, are" if _words
                         else "the question is")
                _ctx_safe_log(
                    'info',
                    f"[SYNTHESIS] action {_held} holds for the person and its "
                    f"question went out this turn; {_what} the reply, "
                    f"no steer posted (session: {user_prompt}, "
                    f"via={_ask.get('via')}, head={_question[:120]!r})")
            except Exception as _log_err:
                logger.debug("held-step log line not written: %s", _log_err, exc_info=False)
            return False
    except Exception as _held_err:
        try:
            _ctx_safe_log('warning', f"[SYNTHESIS] held-step read failed: "
                                     f"{_held_err!r}; going on as before")
        except Exception as _log_err:
            logger.debug("held-step warning not written: %s", _log_err, exc_info=False)

    if not _reuse_needs_synthesis(group_chat):
        # The tail reads as an answer, but when the turn ended on steps that
        # only save, that answer is a save step's own line ("Great! The
        # progress has been saved successfully"), and the reply is the one
        # the step before them wrote (_reuse_turn_written_reply).  Probe P9
        # of the 11-10 proof: with no verdict after the save step, this gate
        # returned here and the save report reached the person.
        _turn_reply = _reuse_turn_written_reply(user_prompt, group_chat)
        if _turn_reply is not None:
            try:
                _msgs = group_chat.messages
                _tail = (_msgs[-1] or {}).get('content') if _msgs else None
                if _tail != _turn_reply.get('content'):
                    _msgs.append(dict(_turn_reply))
                    _txt = _turn_reply.get('content') or ''
                    _ctx_safe_log(
                        'info',
                        f"[SYNTHESIS] the turn ended on a save step's own "
                        f"line; the answer of the step before the saves goes "
                        f"out instead "
                        f"(session: {user_prompt}, picker=turn, "
                        f"from={_turn_reply.get('name') or '?'}, "
                        f"head={_txt[:120]!r})")
            except Exception as _tr_err:
                try:
                    _ctx_safe_log('warning', f"[SYNTHESIS] turn-reply append "
                                             f"failed: {_tr_err!r}")
                except Exception as _log_err:
                    logger.debug("turn-reply warning not written: %s", _log_err, exc_info=False)
        return False
    _before = len(getattr(group_chat, 'messages', None) or [])

    def _say(level, msg):
        # Logging is NEVER on the path that can skip the steer.  The first cut
        # put current_app.logger inside the same try as initiate_chat, and
        # current_app RAISES outside an app context — so a logging error would
        # have been swallowed by the except and the user would have silently
        # got the control JSON back.  _ctx_safe_log already cannot raise; this
        # keeps that true even if someone swaps it for a logger that can.
        try:
            _ctx_safe_log(level, msg)
        except Exception:
            pass

    # WHAT ACTUALLY RAN decides what we are allowed to assert.  Asked of
    # _reuse_outstanding_tools — the fabrication gate's own predicate, one
    # function below — so the sentence the user reads is bound to the same
    # evidence the gate uses to refuse an advance.  Without this the two
    # disagreed: the gate refused action 2 and the reply still claimed
    # success (measured 2026-09-09 08:13:41 vs 08:14:20).  Its error path
    # returns ['<unknown>'], so an unmeasurable state is treated as
    # outstanding — asserting success on what we cannot measure is the same
    # defect wearing a different hat.
    try:
        _unrun = _reuse_outstanding_tools(
            user_prompt, _reuse_current_action_id(user_prompt), group_chat)
    except Exception:
        _unrun = ['<unknown>']

    # THE TURN'S WORDS ALREADY REACHED THE PERSON THROUGH THE SEND TOOL.  Then
    # the reply is the newest of those sends (_reuse_turn_delivered_send, the
    # finaliser's answer for such a turn), never what the group writes about
    # them: asked for "the ANSWER for the user" after its sends went out, the
    # model describes the sends or writes its working notes.  Measured live
    # 2026-11-13 on build 75, three turns whose sends had reached the person:
    #   18:49:37 (agent 1793373034536, local 4B; its send went out before the
    #            steer)  "I see the system is now waiting for Arjun to respond
    #            to the question "Sing a rhyme". The action to ask him is
    #            pending his response on his device. ..."
    #   18:50:28 (same agent; its send went out IN the steered round)  "I've
    #            sent you a warm greeting and a fun rhyme about "Twinkle
    #            twinkle little star" - ready for you to sing along! ..."
    #   15:56:39 (Tamil speech agent, on Claude; three sends before the steer)
    #            "I sent Arjun three messages: ..." in Tamil.
    # The recovery below reads the same group prose: on 12-13 Nov most of the
    # replies recovered or walked back to in a turn with a delivered send
    # describe the sends ("I've sent a message to the user requesting ...",
    # "The message has been sent to the child!").  Not when a tool the step
    # named did not run: then the honest report of that goes out as before,
    # whatever was sent (#808), so this answers False.  No send found, or one
    # that cannot be read, leaves everything below as it was.
    #
    # Review of 7188e162e: neither is a send whose text the answer rules
    # refuse (it names a seat): appended, it was refused as the tail and the
    # extractor walked back to the group's prose ("I have prepared the report
    # for the user."), with no steer.  ``asks``: only a send that asks the
    # person (the question an unfinished action waits on).  ``after``: only a
    # send newer than the one the log held at that index (the steered round's
    # own), since a send before the round no longer always ends the turn.
    def _reply_with_the_send(when, asks=False, after=None):
        if _unrun:
            return False
        try:
            _msgs = group_chat.messages
            _sent = _reuse_turn_delivered_send(user_prompt, _msgs, asks=asks)
            if not _sent:
                return False
            if after is not None and _sent == _reuse_turn_delivered_send(
                    user_prompt, list(_msgs)[:after]):
                return False
            # The send may have carried only a piece of the words its own
            # message wrote (the Story Weaver story, 30 Nov): then those
            # words are the reply, since the rest never reached the person
            # (_reuse_send_reply_text, the one rule).
            _text = _reuse_send_reply_text(user_prompt, _msgs, _sent)
            _words = _text != _sent
            _reply = {'content': _text, 'name': 'Assistant',
                      'role': 'assistant'}
            if not _reuse_message_is_user_answer(_reply):
                _say('info', f"[SYNTHESIS] this turn's newest send is text the "
                             f"answer rules refuse; going on as before "
                             f"(session: {user_prompt}, head={_text[:120]!r})")
                return False
            if not _msgs or (_msgs[-1] or {}).get('content') != _text:
                _msgs.append(_reply)
        except Exception as _send_err:
            _say('warning', f"[SYNTHESIS] this turn's sends unreadable: "
                            f"{_send_err!r}; going on as before")
            return False
        _what = ("the words its message wrote, of which the send carried only "
                 "a piece, are" if _words else "the newest send is")
        _say('info', f"[SYNTHESIS] this turn's words reached the person "
                     f"through the send tool {when}; {_what} the reply, not "
                     f"the group's words about it (session: {user_prompt}, "
                     f"head={_text[:120]!r})")
        return True

    # WHAT THE LIFECYCLE RECORDED decides it too.  The tool predicate above
    # answers "did this action's NAMED tools run", and returns [] for a prose
    # action that names none -- so on its own it let a GAVE_UP action, or a
    # turn that stopped mid-recipe, out through the success doors below.
    # Measured live 2026-09-24 21:17:52 (agent 88094979291): "Action 1:
    # in_progress -> gave_up", then 74 ms later "[SYNTHESIS] the action
    # already wrote the answer -- recovered 175 chars": a promise with no
    # bullets, actions 2..4 never reached, and nothing said so.
    #
    # The pointer is the record: _advance_reuse_action is its only writer and
    # moves it past the last action only after that action's evidence-backed
    # TERMINATED; every GAVE_UP there returns BEFORE the pointer moves.  So a
    # pointer still inside the recipe means the turn is unfinished, and the
    # lifecycle state says whether that action gave up or just stopped.
    #
    # No task for the session means no lifecycle fact to add; the tool
    # predicate still decides.  get_agent_response subscripts
    # user_tasks[user_prompt] on every loop pass before reaching this call,
    # so that case is unreachable from the pipeline.  Unreadable state is
    # treated as unfinished, the same rule the tool predicate's sentinel
    # follows.
    _unfinished = []
    # The action is still working, so a question it sent can be what it
    # waits on.  Not when it gave up or errored, nor when its state could not
    # be read: then the turn failed, and the person is told so.
    _still_working = False
    try:
        _task = user_tasks.get(user_prompt)
        if _task is not None:
            _at = int(_task.current_action)
            _total = len(_task.actions)
            if 1 <= _at <= _total:
                _state = get_action_state(user_prompt, _at)
                if _state == ActionState.GAVE_UP:
                    _unfinished.append(
                        f"action {_at} gave up without a verified result")
                elif _state in ACTION_STATES_AWAITING_USER:
                    # A PAUSE FOR THE USER, not a failure.  A REUSE turn may
                    # end mid-recipe on purpose: the REUSE-NODRIVER break stops
                    # at an action whose question went out, the exit hold puts
                    # it in a waiting state, and the pointer carries over to
                    # the user's next /chat turn.  That
                    # turn's tail is the agent's QUESTION to the user, and it
                    # must reach them.  Measured on 784a8143c (review probe):
                    # action 1 of 4 non-autonomous, the Assistant asking "Please
                    # paste the text...", and the incomplete steer replaced the
                    # question with a failure report.
                    pass
                else:
                    _unfinished.append(f"action {_at} did not finish")
                    _still_working = _state != ActionState.ERROR
                if _unfinished and _at < _total:
                    _unfinished.append(
                        f"actions {_at + 1} to {_total} were not reached")
    except Exception:
        _unfinished = ['the state of the actions could not be read']

    # A step the verifier refused, whose person already has their answer and
    # whose last verdict names another step, owes nothing more this turn: the
    # completion gate ordered no tool for it (_reuse_refused_step_has_its_answer,
    # the one rule), so no tool of it is "not run" and it did not fail to
    # finish.  The reply is the send that answered them (the branch below);
    # the incomplete steer here gave the group another round, in which a
    # Helper handed the refusal saved over the person's list all the same
    # (measured 16 Dec 2026: 9 model calls after the answer).
    _refused_step_waits = False
    try:
        _aid = _reuse_current_action_id(user_prompt)
        if _reuse_refused_step_has_its_answer(
                user_prompt, _aid, group_chat,
                (_reuse_latest_verdict(group_chat) or {}).get('action_id')):
            _unrun, _unfinished = [], []
            _refused_step_waits = True
    except Exception as _ans_err:
        _say('warning', f"[SYNTHESIS] refused-step read failed: {_ans_err!r}; "
                        f"going on as before")

    if _unrun or _unfinished:
        # A SEND ENDS AN UNFINISHED TURN ONLY AS THE QUESTION IT WAITS ON: the
        # action is still working and the newest send asks the person (the
        # live singing and Tamil turns above).  Anything else keeps the honest
        # report.  Review of 7188e162e, its probe: action 2 of 4 GAVE_UP after
        # an early progress note ("Sure, let me look up your order status. One
        # moment.", expects_reply false), and with no steer the person read
        # the note again, never told the turn gave up or that actions 3 to 4
        # were not reached; the same with the action still in progress.
        if _still_working and _reply_with_the_send(
                'and the action waits on the question it sent', asks=True):
            return False
        _clauses = []
        if _unrun:
            _clauses.append(
                f"these tools did not run for action "
                f"{_reuse_current_action_id(user_prompt) or '(unknown)'}: "
                + ', '.join(str(t) for t in _unrun))
        _steer = _REUSE_SYNTHESIS_STEER_INCOMPLETE.format(
            unrun='; '.join(_clauses + _unfinished))
    else:
        # EVERY TOOL RAN AND EVERY RESULT WAS EMPTY.  Then the honest answer
        # is fully determined and the model is not needed for it — asking is
        # what produced three fabricated CEFR levels (14:58, 15:14, 15:23),
        # the last of them WITH the explicit honesty instruction delivered.
        # So the pipeline says it, exactly as #808/D42 already had the
        # pipeline say "that tool did not run" instead of accepting the
        # model's "successfully completed".
        #
        # ABOVE the written-answer recovery on purpose: if the tools returned
        # nothing, model text written earlier in THIS action is no better
        # grounded, and recovering it would just deliver the same invention
        # by another route.
        #
        # READ, never recompute.  By the time this runs the action pointer
        # has moved past the recipe and the watermark has swallowed the very
        # results that would have to be judged, so the answer has to be
        # taken while the action is still current -- see
        # _stamp_action_result_vacuity for the 48 ms that proved it.
        # Honoured only for the action that just finished, so a flag left by
        # an earlier turn cannot speak for this one.
        try:
            _t = user_tasks.get(user_prompt)
            _va = getattr(_t, 'evidence_vacuous_action', None)
            _cur = getattr(_t, 'current_action', None)
        except Exception:
            _va = _cur = None
        if _va is not None and _cur is not None and (_cur - 1) == _va:
            try:
                group_chat.messages.append({'content': _REUSE_NO_DATA_REPORT,
                                            'name': 'Assistant',
                                            'role': 'assistant'})
            except Exception as _nd_err:
                _say('warning', f"[SYNTHESIS] no-data report append failed: "
                                f"{_nd_err!r} — steering instead")
            else:
                _say('info', f"[SYNTHESIS] every tool result was empty — "
                             f"reporting the absence instead of asking for an "
                             f"answer there is no data for (session: "
                             f"{user_prompt}, {_before} msgs)")
                return False

        # Below the no-data report (its honest sentence outranks a send that
        # may have filled the gap), above the recovery (which reads the
        # group's words about the sends; see _reply_with_the_send).
        if _reply_with_the_send(
                'and the step the verifier refused waits for its own message'
                if _refused_step_waits else 'and every step it ran finished'):
            return False

        # THE ACTION MAY HAVE ALREADY WRITTEN THE ANSWER.  Only asked once
        # everything really ran — a recovered message asserts whatever the
        # model asserted, and over an unrun tool that is exactly the
        # "successfully completed" the honest-report fix removed (#808).
        # Deliberately BELOW the _unrun branch for that reason.
        #
        # A turn that ends on steps that only save replies with the answer
        # the step before them wrote (_reuse_turn_written_reply): a save
        # step's own lines answer the gate, not the person (live 2026-11-09,
        # agent 54: the save step's "progress has been saved successfully"
        # replaced step 2's answer).
        _written = _reuse_turn_written_reply(user_prompt, group_chat)
        _picker = 'turn'
        if _written is None:
            _written = _reuse_written_answer(group_chat)
            _picker = 'action'
            # The note after a save is not the answer when the save's own
            # message wrote the longer one and filed it (#223, the live
            # 22:43 bedtime story: "I've saved your bedtime story" was the
            # reply, the story never reached the person).
            _filed = _reuse_saved_answer(group_chat.messages, _written)
            if _filed is not _written:
                _written, _picker = _filed, 'saved'
        if _written is not None:
            # A COPY: the extractor edits last_message['content'] in place
            # (strips '@user '), and that must not rewrite the history it
            # came from.  Appending rather than reordering keeps the record
            # honest, and the next #725 sync slice-assigns the whole list, so
            # this cannot accumulate.
            try:
                group_chat.messages.append(dict(_written))
            except Exception as _app_err:
                _say('warning', f"[SYNTHESIS] recovery append failed: "
                                f"{_app_err!r} — steering instead")
            else:
                # NAME AND HEAD, not just a length.  The first cut logged
                # "recovered 391 chars" and that number was equally true of
                # the finished answer and of the action dispatch it actually
                # delivered on 2026-09-10 04:42:04 — a count that cannot tell
                # a right answer from a wrong one is not a measurement.
                _txt = _written.get('content') or ''
                _who = ('the step before the saves' if _picker == 'turn'
                        else 'the action')
                _say('info',
                     f"[SYNTHESIS] {_who} already wrote the answer — "
                     f"recovered {len(_txt)} chars from the group log, no "
                     f"steer posted (session: {user_prompt}, {_before} msgs, "
                     f"from={_written.get('name') or '?'}, "
                     f"picker={_picker}, head={_txt[:120]!r})")
                return False
        _steer = _REUSE_SYNTHESIS_STEER
    _say('info', f"[SYNTHESIS] reply would be raw control JSON — asking for "
                 f"the user-facing answer (session: {user_prompt}, "
                 f"{_before} msgs, unrun={_unrun or 'none'}, "
                 f"unfinished={_unfinished or 'none'})")
    try:
        chat_instructor.initiate_chat(
            recipient=manager, message=_steer,
            clear_history=False, silent=False)
    except Exception as err:
        _say('warning', f"[SYNTHESIS] steer failed: {err}")
        return False
    # The answer the group just wrote lives in manager._oai_messages, NOT in
    # group_chat.messages — autogen appends to the former and the #725 sync
    # copies it to the latter.  That sync only ran inside the while1 loop,
    # which has already exited here, so without this call the synthesis
    # answer is invisible to the extractor: measured 2026-09-09 04:38:48,
    # "round returned (23 -> 23 msgs); still control JSON: True" while the
    # real message2userfinal sat in the buffer (04:38:12).  Same function the
    # loop calls — one sync, two callers.
    _reuse_sync_group_log(group_chat, manager)
    _after = len(getattr(group_chat, 'messages', None) or [])
    _say('info', f"[SYNTHESIS] round returned ({_before} -> {_after} msgs); "
                 f"still control JSON: {_reuse_needs_synthesis(group_chat)}")
    # The round itself can send, though the steer says to run no tool (live
    # 18:50:28 above): a send newer than the log held before the steer is the
    # round's, and it is the reply, not the round's words about it.  A send
    # from before the steer is not: the honest report the steer asked for
    # stays the reply.
    _reply_with_the_send('in the steered round', after=_before)
    return True


def _reuse_outstanding_tools(user_prompt, action_id, group_chat):
    """The action's named tools that have NOT executed in this group chat.

    Thin adapter over ``_reuse_fabricated_tools`` (the fabrication gate's own
    predicate) so the under-reported-completion branch asks exactly the
    question the gate asks, instead of growing a second notion of "did the
    tool run".  Empty result == every tool this action names really executed.
    On any error returns a non-empty sentinel, so uncertainty blocks the
    advance rather than permitting it.
    """
    try:
        agents = list(getattr(group_chat, 'agents', None) or [])
        return _reuse_fabricated_tools(user_prompt, action_id, group_chat, agents)
    except Exception as err:
        # The log must never be able to fail the fail-closed path itself:
        # current_app raises outside an app context, which would let the
        # exception escape and hand the caller a green light instead of the
        # blocking sentinel.  Caught by test_error_reports_outstanding_tools.
        try:
            current_app.logger.debug(f"_reuse_outstanding_tools: {err}")
        except Exception:
            pass
        return ['<unknown>']


def _reuse_log(level, message):
    """Log through current_app when there is one, else the module logger.

    current_app raises off a request thread, so a bare current_app.logger call
    inside a try/except turns a logging problem into a wrong RETURN VALUE.
    """
    try:
        getattr(current_app.logger, level)(message)
    except Exception:
        getattr(logging.getLogger(__name__), level, logging.getLogger(__name__).info)(message)


def _reuse_has_substeps_to_run(user_prompt, action_id):
    """Whether this action was split and has sub-steps still to run, by the
    ledger reader _advance_or_steer asks (get_pending_subtasks).  For the
    speaker selector, which only needs the yes or no: it never sees the
    verdict that carries the sub-steps, and the reader of that verdict stays
    the one scope that also writes them
    (tests/unit/test_breakdown_persists_where_it_reads.py)."""
    return bool(get_pending_subtasks(user_prompt, int(action_id), user_ledgers))


def _reuse_complete_pending_subtask(user_prompt, action_id, ledgers=None):
    """Close the subtask the group just finished.  True if one was closed.

    Hop 4 of the flow core/constants.py:1124-1128 writes down --
    add_subtasks() -> get_pending_subtasks() -> execute each ->
    check_and_unblock_parent() -> parent completes -- and the only hop never
    wired.  This function never calls check_and_unblock_parent; only
    _reuse_skip_substeps does, for sub-steps it ends without running them.

    It could not have worked as written, either.  MEASURED 2026-09-10 against
    the real SmartLedger:

        complete_task('4.1', 'success')            -> False, 4.1 stays 'pending'
        complete_task_and_route('4.1', 'success')  -> Task,  4.1 stays 'pending'
        4.1 = IN_PROGRESS; complete_task_and_route -> 4.1 == 'completed'

    The ledger requires PENDING -> IN_PROGRESS -> COMPLETED, and refuses a
    never-started task SILENTLY (a bare False, an unchanged status).  The
    BREAKDOWN block steers a child to the model but never marks it started, so
    every child stays PENDING for the life of the session and
    get_pending_subtasks -- which filters strictly on status == PENDING --
    keeps returning the same ones.

    Prefer the child already IN_PROGRESS (the one that was actually steered);
    fall back to the next PENDING one so a verdict that arrives before the
    mark still closes real work rather than none.
    """
    _ledgers = user_ledgers if ledgers is None else ledgers
    if LedgerTaskStatus is None or user_prompt not in _ledgers:
        return False
    try:
        ledger = _ledgers[user_prompt]
        parent_task_id = 'action_%s' % action_id
        started = [t for t in ledger.tasks.values()
                   if t.parent_task_id == parent_task_id
                   and t.status == LedgerTaskStatus.IN_PROGRESS]
        child = started[0] if started else None
        if child is None:
            pending = get_pending_subtasks(user_prompt, int(action_id), _ledgers)
            if not pending:
                return False
            child = pending[0]
            child.status = LedgerTaskStatus.IN_PROGRESS
        ledger.complete_task_and_route(child.task_id, 'success')
        done = ledger.tasks[child.task_id].status == LedgerTaskStatus.COMPLETED
    except Exception as _sub_err:
        _reuse_log('warning',
                   f"[SUBTASK] could not close a subtask of action {action_id} "
                   f"for session {user_prompt}: {_sub_err}")
        return False
    # Log AFTER the outcome is decided and never inside the try: current_app
    # raises "Working outside of application context" off a request thread, and
    # a logging failure caught by the block above would report False for a
    # subtask that HAD completed -- failing closed after the side effect already
    # landed.  Measured while greening this file's own tests.
    _reuse_log('info',
               f"[SUBTASK] action {action_id} subtask {child.task_id} "
               f"-> {ledger.tasks[child.task_id].status.value} "
               f"for session: {user_prompt}")
    return done


def _reuse_substep_reply_repeats(user_prompt, action_id, group_chat):
    """True when the reply that closed this sub-step is word for word the one
    that closed the sub-step before it, in the same turn, with no tool call
    added between the two (#415).  Remembers this reply for the next verdict.

    Exact text only.  Tool calls are compared by id over the lists the
    completion gate reads.  A verdict with no written reply behind it never
    repeats, and the first one of a turn never does: a first reply can be a
    working note for the sub-steps that follow it."""
    reply = _reuse_written_answer(group_chat)
    text = reply.get('content') if isinstance(reply, dict) else None
    now = None
    if text:
        now = (action_id, _reuse_turn_request_id(user_prompt), text,
               _reuse_present_call_ids(_reuse_evidence_msg_lists(
                   group_chat, getattr(group_chat, 'agents', None) or [])))
    task = user_tasks[user_prompt]
    repeats = now is not None and now == task.substep_reply
    task.substep_reply = now
    return repeats


def _reuse_skip_substeps(user_prompt, substeps):
    """End ``substeps`` as SKIPPED ("not needed anymore"), never as done, and
    free the parent they block, so it can advance or take the person's wait.
    False when the ledger refused one: the caller then steers as before."""
    ledger = user_ledgers[user_prompt]
    if not all([ledger.skip_task(t.task_id, 'the same reply came back for it')
                for t in substeps]):
        return False
    if check_and_unblock_parent(user_prompt, substeps[-1].task_id, user_ledgers):
        ledger.save()
    return True


def _reuse_tool_to_force(user_prompt, action_id):
    """``(helper, tool)`` when the re-steer about to be posted owes ONE tool
    that the session's Helper must call on its next model call (#444), else
    None.  Read before _reuse_fab_steer_message pops the gate's records.

    All of these hold: the refusal is exactly one real tool (no sentinel, no
    "or" choice); the gate's record says it was never called in this step
    (its 'untried'; a tool that ran and failed keeps the model free to report
    the failure, as the steer asks); the Helper's schema holds it (a forced
    name the server was not given is refused); and every Helper model entry
    is the node's own llama-server (wire_fits): how a hosted model answers a
    forced choice is not measured on HARTOS's paths (some providers' API
    references say they refuse it), and on [hosted, local] autogen hands a
    refused call on to the local entry unseen.  Live 15 Dec 2026 (cause.md):
    the Helper answered three such re-steers with a verdict object, never
    the send, and the step gave up."""
    key = (user_prompt, action_id)
    tools = [str(t) for t in (_reuse_fab_pending.get(key) or ())]
    if len(tools) != 1 or tools[0] in (_REUSE_NO_OUTPUT_SENTINEL,
                                       _REUSE_OTHER_ACTION_SENTINEL):
        return None
    tool = tools[0]
    lone = [c for c in (_reuse_fab_choices.get(key) or ())
            if list(c.get('choice') or ()) == [tool]]
    if not lone or tool not in (lone[0].get('untried') or ()):
        return None
    agents = user_agents.get(user_prompt)
    helper = agents[4] if agents and len(agents) > 4 else None
    from core.agent_tool_menu import helper_tool_names
    if tool not in helper_tool_names(helper):
        return None
    if not wire_fits((getattr(helper, 'llm_config', None) or {}).get('config_list')):
        return None
    return helper, tool


def _reuse_forced_tool_reply(recipient, messages=None, sender=None, config=None):
    """The Helper's one forced model call (#444): an autogen reply function,
    registered on each REUSE Helper by create_agents_for_user just ahead of
    autogen's own generate_oai_reply, with the session's group chat as
    ``config``.

    Does nothing unless the Helper holds a mark (_reuse_tool_to_force, armed
    by _advance_or_steer for one steered round).  With one, the mark is
    dropped FIRST, so it is one call whatever that call does, and the call
    carries tool_choice naming the tool (never "required": it lets any tool
    be called, and ran to 2,048 tokens with no call in 2 of 3 measured runs).
    The reply is read by its call names (_agent_that_executes, the router's
    reader).  One call, of the forced tool: it goes on ALONE, its content
    dropped, so a verdict written beside it cannot end the round
    (_reuse_group_terminate reads content first) before the call runs.
    Anything else runs no tool: its calls are dropped, a WARNING says what
    came back, and its text goes on as today's text reply, or "" when it has
    none (autogen refuses a message with neither text nor a call)."""
    tool = getattr(recipient, '_hart_forced_tool', None)
    if not tool:
        return False, None
    recipient._hart_forced_tool = None
    client = recipient.client
    if client is None:
        return False, None
    from types import SimpleNamespace
    choice = {'type': 'function', 'function': {'name': tool}}
    # The smallest client generate_oai_reply(config=...) uses: its two calls.
    forced = SimpleNamespace(
        create=lambda **params: client.create(tool_choice=choice, **params),
        extract_text_or_completion_object=client.extract_text_or_completion_object)
    _final, reply = recipient.generate_oai_reply(messages=messages, sender=sender,
                                                 config=forced)
    _executor, funcs = _agent_that_executes(config, reply)
    if funcs == [tool]:
        return True, dict(reply, content=None)
    _reuse_log('warning', (
        f"[FORCED-TOOL] the Helper was forced to call {tool}; the model "
        + (f"called {', '.join(funcs)}; not run" if funcs else "called no tool")))
    text = reply.get('content') if isinstance(reply, dict) else reply
    return True, (text if text is not None else '')


def _reuse_post_resteer(user_prompt, action_id, manager, chat_instructor,
                        advanced_latch=None):
    """Post the re-steer for the refusal recorded on this action, binding
    the Helper's next model call to the one tool it owes where #444 allows
    (_reuse_tool_to_force).  True when a re-steer was posted and its round
    ran; False, posting nothing, when no refusal is recorded.

    The one poster of a re-steer and the one place the Helper's mark is set
    and cleared.  _advance_or_steer calls it when the gate refused an
    advance.  The round loop (get_agent_response) calls it in place of the
    autonomy nudge, for a step that asked nobody and never called the one
    tool it names (live 18 Dec 2026: such a step was nudged 3 times in the
    same words while the model made 15 identical calls of another tool)."""
    # A steer owing one never-called tool binds the Helper's next model
    # call to it (#444); read before the steer text pops the records.
    _forced = _reuse_tool_to_force(user_prompt, action_id)
    steer_message = _reuse_fab_steer_message(user_prompt, action_id)
    if not steer_message:
        return False
    if advanced_latch is not None:
        advanced_latch.discard(action_id)
    _forced_seat = None
    if _forced is not None:
        _forced_seat, _forced_tool = _forced
        _forced_seat._hart_forced_tool = _forced_tool
        current_app.logger.info(
            f"[FORCED-TOOL] action {action_id}: the Helper's next model call "
            f"must call {_forced_tool} for session: {user_prompt}")
    try:
        chat_instructor.initiate_chat(
            recipient=manager, message=steer_message,
            clear_history=False, silent=False)
    finally:
        # The mark never outlives the steered round: the Helper may not
        # have spoken in it, or the round raised first.
        if _forced_seat is not None:
            _forced_seat._hart_forced_tool = None
    return True


def _advance_or_steer(user_prompt, action_id, reason, prompt_id,
                      manager, chat_instructor,
                      claimed_action_id=None, advanced_latch=None):
    """Move the reuse pipeline past `action_id` — or, when the action only
    CLAIMED completion, steer the agent to actually run its tools.

    One rule, one home.  Five call sites used to inline this same block
    (w1-completed / w1 / w1-regex / w2 / w2-regex), each with locals named
    after the loop they sat in — _rc_next, _next, _next2, _w2_next,
    _w2_next2 and their _ok/_steer twins.  A name that says WHERE the code
    is tells a reader nothing about WHAT the value holds, and five copies of
    one rule drift apart: the 2026-09-05 fabricated-completion fix had to be
    applied five times, and the [HALLUCINATION?] check four.

    Args:
        action_id: the action the PIPELINE believes is current.
        claimed_action_id: the action id the LLM asserted, when it named one.
            Logged when it disagrees with `action_id` — an agent claiming a
            different action than the one assigned is a hallucination signal.
        advanced_latch: the caller's once-per-action set, when it keeps one
            (only get_agent_response does).  A refusal drops the latch so the
            action can be re-verified once the agent really runs the tool.

    Returns:
        True  — the next action's message, or a re-steer, was posted; the
                caller should keep looping.
        False — no next action and nothing to steer; the caller should end
                the turn.  Also when the action's question to the person is
                out and its sub-steps wait for the reply: the four callers
                `break` to the exit every break reaches, where
                _reuse_hold_ask_at_turn_exit takes the same wait again (a
                no-op once held) and nothing records the action or flow done.

    False is what a SUCCESSFULLY FINISHED recipe looks like: the last action
    advanced, so there is no next action, and it was not fabricated, so
    _reuse_fab_steer_message has nothing to say.  End the turn by `break`ing
    to the extractor that already sits after each loop
    (get_agent_response :4258-4304, chat_agent :5288-5310) — never by
    `return ''`.  All six call sites used to return '', which threw away the
    answer of an agent that had done its whole job; in Nunba that empty string
    trips the empty-reply check and silently reroutes the user to the
    tool-less Tier-2 fallback, so they were told something that contradicted
    the work the machine had just done and saved (#797/#798, measured live
    2026-09-09 on agent 90210554431).  Guarded by
    tests/unit/test_completion_is_not_an_empty_reply.py.
    """
    if claimed_action_id is not None:
        settled_action_id(claimed_action_id, action_id)

    # A DECOMPOSED action is not finished when the model says "completed" -- it
    # is finished when its own subtasks are.  Close the child this verdict is
    # about, then refuse to advance while any sibling is still outstanding, and
    # steer that sibling instead.  Same shape as the fabrication refusal below:
    # no advance, drop the latch, post one steer, keep looping.
    #
    # This is the ONE door all six advance sites go through, which is why the
    # guard lives here and not in the caller that happened to catch it.
    # MEASURED live 2026-09-10, agent 88719487304 action 4:
    #   20:23:12  [BREAKDOWN] action 4 has 2 pending subtask(s) - working '...'
    #   20:23:21  reuse-w1-completed: terminal 'completed' verdict - advancing
    #   20:23:21  [REUSE] Action 4 TERMINATED, advancing
    # Nine seconds, execute_coding_task never ran, and action 4 is the only one
    # of the nine with no FAB-GUARD verdict line -- the fabrication gate sits on
    # the normal advance path and reuse-w1-completed had stepped over it.
    _closed_subtask = _reuse_complete_pending_subtask(user_prompt, action_id)
    _outstanding = get_pending_subtasks(user_prompt, int(action_id), user_ledgers) \
        if LedgerTaskStatus is not None else []
    if _outstanding:
        # A step whose question to the person is out waits for the answer
        # before its own sub-steps run: they are the model's split of this
        # step and some need the reply ("Once the child's name is received,
        # ...").  Steering them asked the person again and again in one turn
        # (live 2026-11-16, speech agent 1794540972213, 8 asks in one turn,
        # no [REUSE-WAIT]).  The one helper for "at a hold or a turn exit"
        # records the ask and takes the canonical wait (on a background turn,
        # the hand-off to the goal's person); the sub-steps stay pending for
        # the turn that carries the reply.
        # The turn that brings the person's reply to that question works
        # the sub-steps the reply was waited for, unless one of them asks
        # again (_reuse_hold_substeps_for_the_reply, the rule BREAKDOWN uses).
        _group_chat = getattr(manager, 'groupchat', None)
        if _reuse_hold_substeps_for_the_reply(user_prompt, action_id, _group_chat):
            if advanced_latch is not None:
                advanced_latch.discard(action_id)
            current_app.logger.info(
                f"[SUBTASK-HOLD] action {action_id} keeps {len(_outstanding)} unrun "
                f"subtask(s) for the person's reply; ending the turn for "
                f"session: {user_prompt}")
            return False
        # The same reply again, with no tool run between, does no work for the
        # sub-steps that are left: steering them drew it at least 4 times in
        # one turn (live 22 Dec 2026, agent 361, 17 model calls, ~107 s).
        # They end here and the step goes to the gate below, which returns
        # the written answer, has an owed tool run, or advances.  Not when a
        # part that is left names a tool besides the send: the gate reads only
        # the step's words, so that tool would never be asked for (rv_79b0 M1).
        if not (_closed_subtask
                and _reuse_substep_reply_repeats(user_prompt, action_id, _group_chat)
                and _reuse_names_only_the_ask_tool(_reuse_registered_and_referenced_tools(
                    list(getattr(_group_chat, 'agents', None) or []),
                    ' '.join(str(t.description) for t in _outstanding).lower())[1])
                and _reuse_skip_substeps(user_prompt, _outstanding)):
            _next_sub = _outstanding[0]
            if advanced_latch is not None:
                advanced_latch.discard(action_id)
            current_app.logger.info(
                f"[SUBTASK-HOLD] action {action_id} keeps {len(_outstanding)} unrun "
                f"subtask(s) (closed={_closed_subtask}); steering "
                f"'{str(_next_sub.description)[:60]}' instead of advancing "
                f"for session: {user_prompt}")
            _narrow_assistant_to_current_action(user_prompt)
            chat_instructor.initiate_chat(
                recipient=manager,
                message=(_REUSE_SUBTASK_STEER_PREFIX + str(_next_sub.description)),
                clear_history=False, silent=False)
            return True
        current_app.logger.info(
            f"[SUBTASK] action {action_id}: the reply that closed the last "
            f"sub-step came back unchanged; {len(_outstanding)} skipped, the "
            f"gate decides for session: {user_prompt}")

    next_action_id, advanced = _advance_reuse_action(
        user_prompt, action_id, reason, prompt_id,
        claimed_action_id=claimed_action_id)

    # Both branches below post a command into the SAME group chat the
    # assistant is already in, so its cached system prompt must name the
    # ledger's action before either goes out.  Placed after the advance (it
    # is what moves current_action) and above the branch, so the advance and
    # the re-steer are covered by one call rather than two that can drift.
    _narrow_assistant_to_current_action(user_prompt)
    # ...and its TOOLS, for the same reason and at the same moment.  The
    # prompt now names the new action; without this the agent still carries
    # only the tools the PREVIOUS action needed, because the attach used to
    # run once per get_agent_response call while the pointer moves many times
    # inside it (measured: 2 attach lines across two drives, both action 1,
    # 6-9 actions walked each time -- see _attach_named_tools_for_action).
    #
    # HERE and not in the two walk loops, because this is the only place the
    # pointer can move: current_action is written at exactly one line (:6160,
    # in _advance_reuse_action) which has exactly one caller (:4652, just
    # above).  One call therefore covers all six _advance_or_steer sites and
    # BOTH loops -- get_agent_response's and chat_agent's.  The SUBTASK-HOLD
    # return above deliberately does not get one: it fires BEFORE the advance,
    # so the pointer has not moved and the action's tools are already on.
    _attach_named_tools_for_action(user_prompt)

    if not advanced:
        # A recorded refusal is NOT "all actions done": a fabrication
        # refusal wants the tool actually run, a no-output refusal wants the
        # text written, a misnumbered verdict wants the verifier to judge
        # this action.  Steer instead of ending the turn.
        return _reuse_post_resteer(user_prompt, action_id, manager,
                                   chat_instructor, advanced_latch)

    chat_instructor.initiate_chat(
        recipient=manager,
        message=_build_reuse_action_message(user_prompt, next_action_id),
        clear_history=False, silent=False)
    return True


def _reuse_present_call_ids(msg_lists):
    """Every tool_call id currently visible in ``msg_lists``.

    Stamped when an action is dispatched so the fabrication gate can tell
    THIS action's tool runs from an earlier action's.  Ids (not indices)
    because the lists are mutated in place and spliced by the #725 sync, so
    a position is not stable; a tool_call id is.
    """
    out = set()
    for ml in (msg_lists or []):
        for m in (ml or []):
            if not isinstance(m, dict):
                continue
            for tc in (m.get('tool_calls') or []):
                cid = (tc or {}).get('id')
                if cid:
                    out.add(cid)
    return out


def _reuse_evidence_sources(group_chat, agents):
    """The message lists the gate treats as evidence, each with its address.

    Yields ``(source, messages)``: ``source`` is None for the group log, or
    ``{'source': 'buffer', 'agent': <name>, 'peer': <name>}`` for one
    participant's pairwise buffer -- the address lifecycle_hooks.resolve_receipt
    reads a receipt back from.  The group log comes first.

    The ONE definition lives in hartos.lifecycle_hooks.evidence_sources, which
    CREATE's receipt finder (derive_completion_evidence) reads too; this name
    stays for its callers here.
    """
    from hartos.lifecycle_hooks import evidence_sources
    return evidence_sources(group_chat, agents)


def _reuse_evidence_msg_lists(group_chat, agents):
    """The message lists the gate treats as evidence — ONE definition.

    Both the watermark stamp and the gate must look at the same places, or
    the stamp would miss a buffer the gate later credits.
    """
    return [msgs for _source, msgs in _reuse_evidence_sources(group_chat, agents)]


def _stamp_action_evidence_watermark(user_prompt):
    """Record which tool runs already existed when this action was dispatched.

    Called wherever ``current_action`` moves, so the watermark and the action
    id can never disagree: the advance (_advance_reuse_action) and the run
    boundary's rewind to action 1 (_reuse_start_run).  Reaches the group chat
    the same way the gate does (get_registered_groupchat), so no new plumbing.
    """
    try:
        from hartos.lifecycle_hooks import get_registered_groupchat
        gc = get_registered_groupchat(user_prompt)
        if gc is None:
            return
        seen = _reuse_present_call_ids(
            _reuse_evidence_msg_lists(gc, getattr(gc, 'agents', None) or []))
        user_tasks[user_prompt].evidence_seen_call_ids = seen
        user_tasks[user_prompt].substep_reply = None
        _ctx_safe_log('info',
                      f"[FAB-GUARD] watermark for action "
                      f"{user_tasks[user_prompt].current_action}: "
                      f"{len(seen)} pre-existing tool call(s) "
                      f"for session: {user_prompt}")
    except Exception as err:
        _ctx_safe_log('debug', f"evidence watermark skipped: {err}")


def _reuse_start_run(user_prompt):
    """The REUSE run boundary: reset the run state, and when that rewinds a
    finished run to action 1, open the new run's evidence window.

    clear_action_states rewinds ``current_action`` through
    lifecycle_hooks._reset_finished_pointer, which cannot stamp the watermark
    (lifecycle_hooks never imports this module).  Without a stamp the new
    run's action 1 kept the previous run's last window and credited any call
    made after it, such as that run's late synthesis send: live 2026-12-15 on
    build #52, a one-step agent's step 1 passed the fabrication gate with
    only get_user_id run, then [REUSE-VERIFY] found no receipt, gave up and
    ran a second synthesis round (2 min 19 s).

    The rewind is read from ``run_started_at``, which the rewind always
    replaces: it also covers a final action that GAVE_UP, where the pointer
    stays on 1.  A turn that continues a run keeps its window, so a step's
    earlier ask in that run is still its own.
    """
    session = user_tasks.get(user_prompt)
    run_before = getattr(session, 'run_started_at', None)
    clear_action_states(user_prompt, user_tasks)
    if session is not None and getattr(session, 'run_started_at', None) is not run_before:
        _stamp_action_evidence_watermark(user_prompt)


def _stamp_action_result_vacuity(user_prompt, action_id):
    """Record whether the action that just finished got DATA back.

    Called from the ONE site that advances ``current_action``, BEFORE it
    moves and BEFORE the watermark is re-stamped -- because both facts this
    needs are gone one line later.  That is exactly why the synthesis turn
    could not compute it for itself.  Measured live 2026-09-10 on a
    ONE-action recipe (agent 92583386981):

        15:37:31,777  [REUSE] Action 1 TERMINATED, advancing
        15:37:31,780  [FAB-GUARD] watermark for action 2: 20 pre-existing
        15:37:31,782  [REUSE] All 1 actions completed
        15:37:31,828  [SYNTHESIS] ... unrun=none

    48 ms apart.  By synthesis every call id the gate had to judge was
    already inside ``evidence_seen_call_ids`` and got skipped as "an earlier
    action's work", and ``current_action`` was 2 with only one action, so
    the action text was out of range too.  The gate shipped, was reachable,
    and fired zero times.

    Stamps on EVERY completion, including False, so a later prose action can
    never inherit an earlier lookup's emptiness.  Records the action id with
    it so a stale flag from a previous turn cannot be honoured.

    Reaches the group chat exactly as _stamp_action_evidence_watermark does
    (get_registered_groupchat), so there is no new plumbing.  Never raises:
    it sits on the path that produces the user's reply.
    """
    task = user_tasks.get(user_prompt)
    if task is None:
        return
    task.evidence_vacuous_action = None
    try:
        from hartos.lifecycle_hooks import get_registered_groupchat
        gc = get_registered_groupchat(user_prompt)
        if gc is None:
            return
        agents = getattr(gc, 'agents', None) or []
        _names, _referenced = _reuse_registered_and_referenced_tools(
            agents, task.get_action(action_id - 1))
        _seen = getattr(task, 'evidence_seen_call_ids', None)
        _seen = _seen if isinstance(_seen, (set, frozenset)) else set()
        if _reuse_tool_results_all_vacuous(gc, agents, _seen,
                                           set(_referenced)):
            task.evidence_vacuous_action = action_id
            _ctx_safe_log('info',
                          f"[FAB-GUARD] action {action_id} ran "
                          f"{sorted(_referenced)} and EVERY result was "
                          f"empty for session: {user_prompt}")
    except Exception as err:
        _ctx_safe_log('debug', f"result-vacuity stamp skipped: {err}")


def _reuse_registered_and_referenced_tools(agents, action_text):
    """(every tool name this leg can SERVE, the ones this action's TEXT names).

    The ONE derivation lives in hartos.lifecycle_hooks.action_named_tools,
    which the completion gate and CREATE's trace banker read too (#147);
    this name stays for its callers here and in create_recipe.
    """
    return action_named_tools(agents, action_text)


def _reuse_call_id_to_tool_name(msg_lists):
    """call_id -> function name, read off the PROPOSING assistant message.

    A tool result's own `name` is the EXECUTING AGENT, never the function, so
    this join is the only way to say which tool a result belongs to.  The rule
    lives in lifecycle_hooks.tool_call_names, which the completion gate reads
    too, so the gate and these readers name a receipt's tool the same way.
    """
    from hartos.lifecycle_hooks import tool_call_names
    return tool_call_names(msg_lists)


def _reuse_answered_in_writing(messages, send_at=None):
    """Whether the step whose window ends these messages wrote its answer, as
    REUSE's receipt finder reads a no-tool step (_reuse_completion_evidence):
    _reuse_written_answer, which walks back to that step's own latest
    dispatch, and is_written_answer.  So a note riding a tool call
    (_reuse_message_is_user_answer refuses it) and an answer the step wrote
    before its latest dispatch, in an earlier turn too, never count (rv_cc80
    F1).  Read as the log stood at the step's last verdict, when REUSE judged
    it: text written after that verdict was never the step's receipt, so it
    cannot leave the send to the next step either (hartos-52, point 4).  The
    verdict is the verifier seat's newest message in the step's window; only
    when the window holds none (the #725 sync can hand it another name, or
    none: rv_ae7e F1) is it found by its content (_reuse_parsed_verdict, the
    reading _reuse_latest_verdict gives the gate).  Seat first, because an
    Assistant {"status": ...} report written AFTER the real verdict is not
    when REUSE judged the step (rv_4bc4 F1: content-first cut there, late
    text counted, and one send finished both steps).  Never a tool's own
    result either, whose JSON often carries a "status" of its own.  With no
    seat verdict, every content match is a candidate (a renamed verdict and
    an Assistant report cannot be told apart by seat).  Wrongly crediting
    the next step loses its output silently, wrongly refusing at worst sends
    it twice (hartos-52), so a candidate is READ wherever it could be where
    REUSE finished the step, and TRUSTED to credit only where it surely
    ended the round.  REUSE takes control back from the round at a message
    that ends it (_reuse_group_terminate: completed or requires_breakdown,
    TERMINATE, a final answer), or when the round runs out, reading the
    round's latest verdict (a completion status, or a 'pending' it reads as
    under-reported).  It FINISHES the step there only on a verdict that says
    done: at requires_breakdown it runs the subtasks and never marks the
    parent step done, and a TERMINATE riding an in_progress or error status
    ends the round with the step unfinished.  So:
    - When every candidate predates the send (``send_at``, its index in
      ``messages``), none is where REUSE finished the step ON the send.
      The step is answered if REUSE's reader over the whole window shows
      the answer (REUSE judged it later; rv_f5d2 F1: an early report showed
      the answer while the Helper's '@user' note written after it was what
      REUSE read), or if the NEWEST candidate ended the round, says the
      step is done (VERDICT_COMPLETION_STATUSES) and shows the answer: REUSE
      finished the step there, before the send existed, so the send was never
      its receipt.  A 'done' or 'success' report ends no round (rv_22a7:
      crediting on one let one send finish both steps), and neither does a
      report another one follows.  A requires_breakdown verdict, or an
      in_progress or error status carrying TERMINATE, ends the round but
      finishes no step: REUSE judged the step later, with the send in its
      window, and crediting there let one send finish both steps (rv_dac5's
      review of dac5eaaf0).  The whole window, not only
      up to the send: that later reading also saw what was written after it.
    - Otherwise every candidate at or after the send (without ``send_at``,
      every candidate) that says the step is done
      (VERDICT_COMPLETION_STATUSES) could be where REUSE finished the step
      on that send, and must show the written answer; any disagreement is
      False and the step keeps its send.  Not "the oldest candidate": REUSE
      takes the NEWEST reply in the cut, so a cut that hides a newer
      non-answer (a Helper note) can expose an older answer and credit where
      REUSE finished the step on its send (rv_d64f F1).  Candidates before
      the send are not read then (rv_d64f E1e: a report written before the
      answer).  A candidate that does not say done is not read either; but
      when the NEWEST candidate is one, the round went on past every done
      candidate and REUSE read the step later, so the whole window must show
      the answer too (rv_22a7: a report after the send that saw only a note).
    Cost: two walks of the step's window
    however many candidates it holds, the scan back to its dispatch and one
    forward pass taking _reuse_written_answer's own step
    (_reuse_written_answer_step), so at every index the pass holds what that
    reader returns for the log up to there; no cap (rv_f5d2: past eight
    candidates after the send f5d2f7b04 refused where 4bc47e047 credited).
    No verdict in the step's window (a trimmed or resumed log) means REUSE's
    judgment cannot be located: False, and the step keeps its send, as
    before this rule."""
    msgs = list(messages or [])
    seat_at = None
    content = []                              # content-matched verdicts
    completed = []                            # ...of them, those that say the step is done
    start = 0                                 # the step's dispatch: where its window opens
    for i in range(len(msgs) - 1, -1, -1):
        m = msgs[i] if isinstance(msgs[i], dict) else {}
        if seat_at is None and str(m.get('name') or '') in _REUSE_VERIFIER_SEATS:
            seat_at = i                       # the newest seat verdict wins
        elif (seat_at is None and m.get('role') not in ('tool', 'function')
                and not m.get('tool_responses') and not m.get('tool_calls')):
            verdict = _reuse_parsed_verdict(m)
            if verdict is not None:
                content.append(i)
                if str(verdict.get('status', '')).lower() in VERDICT_COMPLETION_STATUSES:
                    completed.append(i)
        if _reuse_written_answer_bound(m):
            start = i                         # the step's dispatch: its window opens here
            break
    if seat_at is None and not content:
        return False                          # no verdict to read REUSE at
    # The forward pass: at index i, ``answer`` is what _reuse_written_answer
    # returns for msgs[:i + 1] (the newest answer since the step's dispatch),
    # judged by is_written_answer only where it is read.
    end = len(msgs) - 1
    newest = seat_at if seat_at is not None else max(content)
    wanted = {newest, end} | set(completed)
    shown = {}
    answer, ok = None, False
    for i in range(start, len(msgs)):
        try:
            step = _reuse_written_answer_step(msgs[i])
        except Exception:
            step = 'dispatch'                 # the reader returns None once it reaches this message
        if step == 'dispatch':
            answer, ok = None, False
        elif step == 'answer':
            answer, ok = msgs[i], None
        if i in wanted:
            if ok is None:
                ok = isinstance(answer, dict) and bool(is_written_answer(answer))
            shown[i] = ok
    if seat_at is not None:
        return shown[seat_at]                 # the verifier's own verdict: REUSE judged it there
    if send_at is not None and newest < send_at:
        # Every candidate predates the send.
        return shown[end] or bool(_reuse_group_terminate(msgs[newest])
                                  and newest in completed and shown[newest])
    reads = [c for c in completed if send_at is None or send_at <= c]
    if newest not in completed:
        reads.append(end)                     # the round went on: REUSE read the whole window
    return all(shown[r] for r in reads)       # each could be where REUSE finished it on the send


def _reuse_early_send_terms(user_prompt):
    """What lifecycle_hooks.credited_early_send needs from REUSE, for the gate,
    the receipt finder and the commit alike: this turn's request id, REUSE's
    own ask-step rule (_reuse_ask_only_step) and its reading of a no-tool
    step's written answer (_reuse_answered_in_writing), which lifecycle_hooks
    does not import."""
    gc = get_registered_groupchat(user_prompt)
    return {'request_id': request_id_list.get(user_prompt),
            'is_ask_step': lambda aid: bool(_reuse_ask_only_step(user_prompt, aid, gc)),
            'answered_in_writing': _reuse_answered_in_writing}


def _reuse_fabricated_tools(user_prompt, current_action, group_chat, agents):
    """Registered tool names the current action NAMES but that produced ZERO
    tool results anywhere in the group chat — i.e. a fabricated 'completed'.

    Deliberately COARSE + fail-open (returns [] unless certain): only flags
    when (a) the action text names a registered tool AND (b) the chat carries
    no tool result or tool call for it.  This catches the pure-fabrication
    case (live 2026-09-03: revenue agent claimed get_api_revenue_stats
    returned 90% with zero tool_execution) while NEVER stalling an action
    once its tool has run, and NEVER touching prose actions that name no tool.
    """
    try:
        task = user_tasks.get(user_prompt)
        # The step's own words, never str() of its dict: the dict carries the
        # creator's banked run, and its tools are not this step's to demand
        # (lifecycle_hooks.action_own_text, live 2026-10-21 agent 54).
        text = action_own_text(task.get_action(current_action - 1)).lower() \
            if task else ''
        if not text:
            return []
        names, referenced = _reuse_registered_and_referenced_tools(agents, text)
        if not referenced:
            return []
        from hartos.lifecycle_hooks import (
            _read_once, choice_member_came_back_empty, named_tool_choices,
            step_results_came_back, unrun_named_tools)
        worked, failed = [], set()
        # Which of the referenced tools ACTUALLY executed?  A tool ran if a
        # role=='tool' result named for it OR an assistant tool_call for it
        # appears ANYWHERE the conversation is recorded — the group-chat log OR
        # any agent's pairwise _oai_messages buffer.  Scanning only
        # group_chat.messages was blind to tool activity autogen records in an
        # agent buffer but not the (hooked) group log: live 2026-09-05 Trading
        # 33204307184, google_search made a real HTTP 200 (primp) yet
        # executed=[] because its assistant tool_call + role=tool result lived
        # in the Helper<->Assistant buffer, not group_chat.messages — so the
        # guard could not tell a real completion from a fabricated one.  Still
        # keyed on the SPECIFIC function name (never "any tool ran"), so the
        # revwarm5407 defeat — an unrelated MemoryGraph tool marking a
        # never-run get_api_revenue_stats as executed — cannot recur.
        # A tool counts as executed ONLY on a real role=='tool' RESULT.
        #
        # Two things that look like execution and are not — both were being
        # counted, which made this guard unable to fail for its own defect
        # (measured 2026-09-06, agent 89555447799, actions 16..24):
        #   * the HISTORICAL_TOOL_PLACEHOLDER stand-in, which helper.py mints
        #     precisely BECAUSE a tool_call produced no result.  On 625 wire
        #     bodies every named tool-role message was one of these (real=0),
        #     so the set filled with proof of NON-execution.
        #   * a bare `tool_calls` entry, which is the model PROPOSING a call —
        #     1,200 proposals for execute_windows_or_android_command alone,
        #     against ONE actual tool-body entry in 21 minutes.
        # With clear_history=False the set also accumulates all session, so it
        # saturated to the whole 25-name roster and unrun=[] became
        # unreachable; nine fabricated 'completed' verdicts advanced.
        #
        # Fail-open is preserved by SCOPE, not by leniency: every message list
        # is still scanned (group log + each agent's pairwise buffer), which is
        # what the 2026-09-05 Trading widening actually needed — that tool had
        # a REAL result, just in a buffer the old scan missed.
        # A tool result's own top-level `name` is the EXECUTING AGENT's name,
        # never the function's, so it cannot identify the tool.  Measured live
        # 2026-09-06 19:22-19:43 (agent 89555447799): this gate logged
        # `executed=['Assistant']; unrun=['google_search']` while
        # agent_system.log recorded google_search 10 START / 10 SUCCESS / 0
        # ERROR and execute_windows_or_android_command 28/28/0 in the SAME
        # window — 50 real executions, every one called unrun, so each action
        # burned its 3 re-steers and force-advanced "NOT tool-backed".
        #
        # The function name lives on the PROPOSING assistant message's
        # tool_calls[].function.name and is joined to the result by
        # tool_call_id.  helper.py:1898-1907 already resolves it exactly this
        # way when it builds the outgoing body — which is why the live wire
        # bodies carried 12 properly-named google_search tool messages in the
        # very window this gate saw none.  Same mapping here: one rule for
        # "which tool ran", no second vocabulary.
        executed = set()
        _msg_lists = _reuse_evidence_msg_lists(group_chat, agents)
        # Tool runs that already existed when THIS action was dispatched are
        # someone else's work.  Without this window the set accumulates for
        # the whole session (clear_history=False), so one real result makes
        # the gate unable to fail for every later action naming that tool —
        # measured live 2026-09-08: execute_windows_or_android_command
        # DISPATCHED 2, named by 17 advanced actions; actions 4..18 all
        # advanced after the last dispatch with unrun=[].  The docstring
        # above already records this failure once; the remedy then widened
        # WHERE the gate looks, never WHEN.
        try:
            _seen = getattr(user_tasks.get(user_prompt), 'evidence_seen_call_ids', None)
        except Exception:
            _seen = None
        _seen = _seen if isinstance(_seen, (set, frozenset)) else set()
        _call_fn = _reuse_call_id_to_tool_name(_msg_lists)
        _terms = _reuse_early_send_terms(user_prompt)

        def _record_result(call_id, content, fallback_name=None, msgs=None, idx=None):
            """Count one tool RESULT, resolved to its function name."""
            # This result belongs to an EARLIER action — its call id was
            # already on the wire when the current action was dispatched.
            # Crediting it is what let 15 actions advance on 0 dispatches.
            # The one exception is this action's own output sent while the
            # step before it ran (credited_early_send, the rule the receipt
            # finder and the commit check read too).
            if call_id and call_id in _seen and not (
                    msgs is not None and credited_early_send(
                        user_prompt, msgs, idx, call_id, content, current_action,
                        **_terms)):
                return
            _body = str(content or '')
            if HISTORICAL_TOOL_PLACEHOLDER in _body:
                return  # the stand-in minted BECAUSE nothing executed
            # The tool RAN and reported it could not do the work.  Running is
            # not the property this gate protects — the action's work getting
            # done is.  Live 2026-09-07 (agent 60834540771 as its real owner)
            # action 1's execute_windows_or_android_command drove the VLM loop
            # into a Notepad error dialog, exited max_iterations, returned
            # "Not able to perform this action now please try later" — and the
            # action advanced 25s later with unrun=[].  Treated like the
            # placeholder above: report UNRUN so _advance_reuse_action
            # re-steers (bounded) instead of silently marking it verified.
            # core.constants.tool_reply_failed is the ONE rule, shared with
            # CREATE's trace banker; it also covers a tool that RAISED
            # (core.tool_logging's envelope) or never ran (the executor's
            # "Error: ..."), which this gate used to credit as the work.
            # A refusal that says the step may finish without the tool is
            # the step's work done (core.constants.tool_reply_is_step_work),
            # when it is the called tool's own refusal.
            fn = _call_fn.get(call_id) or fallback_name
            if not tool_reply_is_step_work(_body, fn):
                if fn in names:
                    failed.add(fn)
                return
            # Only a REGISTERED tool name counts.  An agent name satisfies
            # nothing and only pollutes the set — that pollution is what
            # `executed=['Assistant']` was.  Judged once every result is in:
            # an empty result of one of the step's choices counts only when
            # every tool of that choice has come back (below).
            if fn in names:
                worked.append((fn, _body))

        for _ml in _msg_lists:
            for _i, m in enumerate(_ml or []):
                if not isinstance(m, dict) or m.get('role') != 'tool':
                    continue
                # Two shapes, both live: the aggregate envelope autogen puts
                # in the buffers (per-call entries under `tool_responses`),
                # and the flat per-call message (22 of 80 in the measured
                # window carried a tool_call_id and NO name at all — the old
                # `not m.get('name')` skip discarded every one of them).
                responses = m.get('tool_responses')
                if isinstance(responses, list) and responses:
                    for r in responses:
                        if isinstance(r, dict):
                            _record_result(r.get('tool_call_id'),
                                           r.get('content'), r.get('name'), _ml, _i)
                else:
                    _record_result(m.get('tool_call_id'), m.get('content'),
                                   m.get('name'), _ml, _i)
        # An empty result of one of the step's choices is no result of the
        # choice while it has better to give; once every other tool of it
        # came back without real work, or the re-steers to call it are spent,
        # it counts as a lone tool's empty result does (the one rule,
        # lifecycle_hooks.choice_member_came_back_empty; rv_bc53 F1,
        # hartos-52 F2).  What came back is read by the one builder the
        # completion gate reads too (step_results_came_back, hartos-52 F1).
        came_back = _read_once(lambda: step_results_came_back(
            _msg_lists, current_action, seen=_seen))
        spent = _reuse_steers_spent(user_prompt, current_action)
        for fn, body in worked:
            if not choice_member_came_back_empty(text, referenced, fn, body,
                                                 came_back, spent):
                executed.add(fn)
        # A named tool ran when it ran by either of its names
        # (core.constants.tool_name_in): "text_2_image: ..." ran as txt2img
        # (live 2026-11-20, goal 09bbc67a).  Tools the step names as choices
        # ("google_search or crawl4ai") are owed one result between them
        # (lifecycle_hooks.unrun_named_tools, the one "or" rule; owner
        # 20 Nov 2026).
        unrun = unrun_named_tools(text, referenced, executed)
        # For the re-steer: each choice still owed, and what came of its
        # tools.  A lone tool too: its 'untried' tells the steer door whether
        # it was ever called (#444, _reuse_tool_to_force).
        _left = [c for c in named_tool_choices(text, referenced)
                 if set(c) <= set(unrun)]
        if _left:
            _reuse_fab_choices[(user_prompt, current_action)] = [
                {'choice': c,
                 'empty': [n for n in c if tool_name_in(n, came_back()) and n not in failed],
                 'failed': [n for n in c if n in failed],
                 'untried': [n for n in c if not tool_name_in(n, came_back())]}
                for c in _left]
        else:
            _reuse_fab_choices.pop((user_prompt, current_action), None)
        try:
            # 'for session:' suffix, same as "Retrieved current_action_id": one
            # server.log carries every agent's and daemon's lines, so unqualified
            # this scored 88764372848 "reached=[1] tools-ran=[4]" on 2026-09-09 --
            # action 4's tool cannot run without action 4 being reached.
            current_app.logger.info(
                f"[FAB-GUARD] action {current_action} names tool(s) {referenced}; "
                f"executed={sorted(executed)}; unrun={unrun} "
                f"for session: {user_prompt}")
        except Exception:
            pass
        return unrun
    except Exception:
        return []


def _reuse_sync_group_log(group_chat, manager):
    """Bring ``group_chat.messages`` up to date from ``manager._oai_messages``.

    The body is the #725 sync, lifted OUT of the while1 loop so it has more
    than one caller.  While it was inline, the only moment the group log could
    catch up was inside that loop — and the post-loop synthesis steer
    (#799/D33) runs after the loop has exited.

    Measured live 2026-09-09 04:37:58-04:38:48: the synthesis round DID produce
    the answer —

        04:38:12  last json as {'message2userfinal': "The chatterbox_turbo
                  worker startup failure has been diagnosed..."}

    — but the group log never moved:

        04:38:48  [SYNTHESIS] round returned (23 -> 23 msgs);
                  still control JSON: True

    The answer was in _oai_messages and the extractor could not see it, so the
    user still got the verdict.  One implementation, two callers; NOT a second
    sync.

    Never raises: both callers sit on the path that produces the user's reply.
    """
    try:
        _mgr_msgs = getattr(manager, '_oai_messages', None)
        if not _mgr_msgs:
            return False
        _conv = max(_mgr_msgs.values(), key=len, default=None)
        # Gate on the BASE length last synced, NOT on len(group_chat.messages).
        # The merge splices answers in, so the group log is legitimately LONGER
        # than its own source; comparing against it would stop this ever firing
        # again — the freeze the original `if not group_chat.messages` had.
        _base_n = getattr(group_chat, '_hart_sync_base_n',
                          len(group_chat.messages))
        if not _conv or len(_conv) <= _base_n:
            return False
        _was = len(group_chat.messages)
        # The longest buffer is the right SKELETON but carries zero tool
        # answers (measured 16/16, see _merge_tool_answers).  Fill its
        # unanswered calls from the sibling buffers before handing it over,
        # or helper.py:1940 mints a placeholder over each one.
        _merged = _merge_tool_answers(_conv, list(_mgr_msgs.values()))
        group_chat.messages[:] = list(_merged)
        try:
            group_chat._hart_sync_base_n = len(_conv)
        except Exception:
            pass
        _ctx_safe_log('info',
                      f"[725-SYNC] group_chat.messages stale ({_was} < "
                      f"{len(_conv)}) — resynced from manager._oai_messages"
                      f"; spliced {len(_merged) - len(_conv)} real tool "
                      f"answer(s) {dict(_merge_last_stats)}")
        # DIAGNOSTIC ONLY (no behaviour change).  _oai_messages is keyed PER
        # AGENT and each value is a pairwise broadcast log, so "longest" is a
        # LENGTH proxy for "most complete" — not the same thing.  Measured live
        # 2026-09-07 on agent 18088688973: 418 announced tool_call ids against
        # 106 role=tool answers (312 unanswered, 74.6%).  Slice-assignment
        # cannot create duplicates, so they are in the SOURCE.  Records, per
        # buffer, whether the answers live somewhere other than the buffer we
        # picked — the fact needed before changing the selector (task #789).
        try:
            _picked = id(_conv)
            _parts = []
            for _k, _v in _mgr_msgs.items():
                _calls = sum(len(m.get('tool_calls') or [])
                             for m in _v if isinstance(m, dict))
                _answers = sum(1 for m in _v
                               if isinstance(m, dict) and m.get('role') == 'tool')
                _parts.append(
                    f"{getattr(_k, 'name', str(_k))[:18]}"
                    f"{'*' if id(_v) == _picked else ''}"
                    f":n={len(_v)},calls={_calls},answers={_answers}")
            _ctx_safe_log('info',
                          "[725-SYNC-COMPOSITION] (*=picked) " + " | ".join(_parts))
        except Exception:
            pass
        return True
    except Exception as _sync_err:
        _ctx_safe_log('debug', f"[725-SYNC] skipped: {_sync_err}")
        return False


def get_agent_response(assistant: "autogen.AssistantAgent", chat_instructor: "autogen.UserProxyAgent",
                       helper: "autogen.AssistantAgent", user_proxy: "autogen.UserProxyAgent",
                       manager: "autogen.GroupChatManager", group_chat: "autogen.GroupChat", message: str, role: str,
                       user_id: int, prompt_id: int, request_id: str) -> str:
    """Get a single response from the agent for the given message."""
    user_prompt = f'{user_id}_{prompt_id}'
    # Register this session's group chat so the fabrication gate in
    # _advance_reuse_action can reach it (via get_registered_groupchat) on
    # EVERY advance path — w1/w2/regex.  Reuse never registered it before, so
    # the gate silently no-op'd (get_registered_groupchat returned None).
    try:
        from hartos.lifecycle_hooks import register_groupchat_for_session
        register_groupchat_for_session(user_prompt, group_chat)
    except Exception:
        pass
    try:
        # Tier-1 per-turn attach: deterministic keyword scan of THIS message
        # unlocks families the construction-time goal never mentioned — zero
        # extra LLM calls, and no reliance on the model choosing to call
        # request_tools.  Attach happens before the model sees the turn.
        try:
            _unlocked = getattr(assistant, '_hart_unlocked_tags', None)
            if _unlocked is not None:
                from integrations.service_tools import service_tool_registry

                # (a) NAMED — the tools this action's own recipe declares.
                # Authoritative: the authoring pipeline recorded exactly which
                # tool the action needs, so honour it before inferring anything.
                # Live 2026-09-06, agent 89555447799: action 1 declares
                # tool_name google_search, yet the tag scan below read the
                # words "developer"/"platforms" as ['coding'] and logged
                # "Tier-1 turn attach: +['coding'] -> 0 tools".  google_search
                # never reached the wire (1 of 96 autogen.reuse calls carried
                # any tools[]; INSIDE google search fired 0x), so the model
                # could not call the one tool its recipe named.  Population
                # scale: 8,799 "Error: Function <X> not found" across the log
                # rotations — send_message_to_user x1618 (the path that returns
                # the agent's result to the user), get_user_details x908.
                # Narrow the system prompt to the action being dispatched.
                # The prompt is built ONCE at construction (L1328) and cached
                # in user_agents, so without this every turn ships all N
                # recipes and the wire-trim left-trims the early ones away —
                # measured 2026-09-08: body carried action_id [13..24] while
                # the turn asked for #2, and the agent correctly told the user
                # it could not see the action.  ONE implementation, shared
                # with the advance path: see _narrow_assistant_to_current_action.
                _narrow_assistant_to_current_action(user_prompt)

                # (b) TAGS — unchanged fallback for capability families the
                # recipe never mentions but the conversation drifted into.
                #
                # ORDER: this now runs BEFORE the named attach, and that is
                # load-bearing rather than cosmetic.  The named attach is the
                # one door that reconciles the session's tool schema with the
                # live n_ctx (fit_schema_to_ctx, at its tail), so anything
                # attached AFTER it would be offered unbounded for this turn's
                # dispatch — which is the whole defect being fixed here.  The
                # two attaches are order-independent in outcome: both are
                # idempotent against the same _hart_attached_tools ledger, one
                # selects by exact name and the other by capability tag, so the
                # union is the same either way.
                # The one per-turn attach, shared with CREATE's turn.
                from core.agent_tool_menu import attach_for_turn
                _new, _n = attach_for_turn(message, helper, assistant,
                                           service_tool_registry)
                if _new:
                    current_app.logger.info(
                        f"Tier-1 turn attach: +{_new} -> {_n} tools")

                # ONE call, not the six lines that used to sit here.  They ran
                # exactly once per entry into this function while the walk
                # advances many actions in the loop below, so actions 2..N were
                # dispatched with action 1's tools -- see the helper's docstring
                # for the two-line live measurement.  The second caller is
                # _advance_or_steer, the one door every advance goes through.
                # It is also where the set is bounded to the live n_ctx, so it
                # goes LAST of the three.
                # Before it, so the same fit bounds it: a turn whose words
                # the open mic heard carries stay_silent, any other turn
                # does not (_reuse_offer_silence).
                _reuse_offer_silence(user_prompt)
                _attach_named_tools_for_action(user_prompt)
        except Exception as _e:
            # WARNING, not debug -- same class as d6495f499.  This handler
            # wraps the narrow, the named attach and the tag attach, so a
            # raise here dispatches the turn with the wrong prompt AND the
            # wrong tools, and at debug it said nothing: gui_app.log captured
            # 0 of 45,599 lines at DEBUG on this build, which is why the
            # per-call attach cadence had to be found by ABSENCE of a log
            # line rather than by an error.
            current_app.logger.warning(
                f"turn attach skipped: {_e} for session: {user_prompt}",
                exc_info=True)

        result = user_proxy.initiate_chat(manager,
                                          message=_reuse_seed_message(user_prompt, message),
                                          speaker_selection={"speaker": "assistant"},
                                          clear_history=False)

        # TWO counters, because the budget is PER ACTION but was spent per
        # TURN (#790/D23).  Measured 2026-09-09 on agent 33323830039, twice in
        # one hour: 04:50:52 the turn died with action 1 having used 2 loop
        # iterations and action 2 fourteen; 05:31:01 it died the other way
        # round, action 1 having used almost all of them doing REAL work.
        # Both ended `exhausted 12 rounds at action 2/2` — whichever action
        # goes first spends the whole turn's allowance, and the rest of the
        # recipe is unreachable no matter how well it would have run.
        _action_rounds = 0                # spent on the CURRENT action
        count = 0                         # spent on the whole turn
        _budget_action = _reuse_current_action_id(user_prompt)
        _action_evidence = _reuse_own_tool_progress(
            user_prompt, _budget_action, group_chat,
            getattr(group_chat, 'agents', None) or [])
        if _action_evidence is None:
            _action_evidence = _reuse_evidence_count(group_chat)  # progress mark
        _budget_action = _reuse_current_action_id(user_prompt)
        _round_budget = _reuse_turn_round_budget(user_prompt)
        _reuse_advanced_actions = set()  # one robust completion-advance per action id
        while True:
            current_app.logger.info('inside reuse while1')
            # YIELD-TO-USER (#129): the same contract as create_recipe's outer
            # loop, where the measurement (daemon_d69d24f8 running through the
            # closed gate 19:12:55-19:20:56 on 2026-10-04) and the rationale
            # live.  The round ended because a speaker selector of this turn
            # asked yield_between_rounds and a person is using the computer:
            # answer for the turn, touch no action or ledger state, and the
            # goal's next dispatch continues this same session.
            # A turn whose model chose to say nothing (helper_fun
            # .silence_chosen) is a person's own turn, and it may have
            # resumed a step that waited for them: that step is put back to
            # waiting first (_reuse_stay_waiting_on_silence).  The plain
            # pause is left as it was.
            if helper_fun.pause_requested():
                _reuse_stay_waiting_on_silence(user_prompt, group_chat)
                return helper_fun.answer_the_pause(
                    user_prompt, _reuse_current_action_id(user_prompt),
                    'reuse turn, at the loop top')

            # #725 ROOT-CAUSE FIX (proven live 2026-09-05: nappend=0, conversation in
            # manager._oai_messages).  In this reuse flow autogen accumulates the
            # exchange in the agents' pairwise _oai_messages, NOT in group_chat.messages
            # (which the factory wrapped as a _GraphHookedList that never gets appended
            # to).  Every group_chat.messages read below therefore saw an empty list and
            # the turn bailed "empty mid-loop" — the general reuse blocker.  Sync the
            # group log from the manager's richest conversation buffer (autogen's own
            # store — no parallel path) so the existing reads work unchanged.  Cheap:
            # only runs when the group log has fallen behind.
            #
            # The gate was `if not group_chat.messages` and that was VACUOUS after
            # its first fire: it cures EMPTINESS, but the list still receives no
            # appends, so once seeded it FREEZES and a non-empty-but-stale log can
            # never re-enter the branch.  Measured live 2026-09-06 (agent
            # 89555447799, 13:06-13:19): [725-SYNC] fired ONCE at 13:08:02 with 10
            # msgs, and state_transition's own messages[-1] log then shows 191 of
            # 193 calls over ~12 minutes seeing the SAME ChatInstructor nudge
            # ("You should ") — a StatusVerifier verdict never once reached [-1].
            # Since every advance path reads group_chat.messages[-1]
            # (state_transition's verdict parse, and this loop's completed /
            # breakdown / under-report branches), all of them were unreachable:
            # GOT COMPLETED 0, FAB-GUARD 0, advancing 0, 101 iterations, action
            # stuck at 1, and the user got "you haven't specified what task".
            #
            # Gate on SHORTER-THAN instead, and replace by slice-assignment: a
            # blind extend() onto a now-non-empty list would append a SECOND copy
            # of the whole conversation, and rebinding `group_chat.messages = [...]`
            # would detach the wrapper autogen holds a reference to.  Same source,
            # same shape, same single mechanism — no parallel path.
            _reuse_sync_group_log(group_chat, manager)

            # === LEDGER v2.0: Heartbeat + Budget/SLA using KNOWN state ===
            _reuse_current_action = user_tasks[user_prompt].current_action
            _reuse_ledger = user_ledgers.get(user_prompt)
            if _reuse_ledger:
                _reuse_task_id = f"action_{_reuse_current_action}"
                _reuse_task = _reuse_ledger.tasks.get(_reuse_task_id)
                if _reuse_task:
                    _reuse_task.heartbeat()
                    if _reuse_task.is_budget_exhausted():
                        current_app.logger.warning(f"[BUDGET] Task {_reuse_task_id} budget exhausted in reuse loop")
                        break
                    if _reuse_task.is_sla_breached() and not _reuse_task.sla_breached:
                        _reuse_task.mark_sla_breached()
                        current_app.logger.warning(f"[SLA] Task {_reuse_task_id} SLA breached in reuse loop")

            # ROBUST COMPLETION-ADVANCE.  With the manager now terminating on the
            # StatusVerifier 'completed' verdict (is_termination_msg=
            # _reuse_group_terminate), initiate_chat RETURNS the moment an action
            # completes and group_chat.messages[-1] IS that verdict.  The
            # ChatInstructor-'TERMINATE'-at-[-1] gate below does NOT fire on this
            # path (name=StatusVerifier, content=JSON), so advance here off the
            # TERMINAL verdict, using the KNOWN pipeline action — do NOT require the
            # LLM to echo action_id (the verdict shape is inconsistent: some carry
            # 'action_id', some don't) and read only [-1] not a [-4:] tail (history
            # accumulates across actions under clear_history=False, so a prior
            # action's verdict lingers — [-1] is always the just-terminated action).
            # One-advance-per-action guarded.  Measured live 2026-09-05: 'completed'
            # fired at 03:29:12 yet current_action_id stayed 1 because the group ran
            # to max_round without terminating and this loop never regained control.
            # Same _advance_reuse_action the TERMINATE path uses — no parallel path.
            try:
                _term = group_chat.messages[-1] if group_chat.messages else None
                _term_vj = retrieve_json((_term or {}).get('content') or '') if _term else None
                if (isinstance(_term_vj, dict)
                        and str(_term_vj.get('status', '')).lower() == 'completed'
                        and _reuse_current_action not in _reuse_advanced_actions):
                    _reuse_advanced_actions.add(_reuse_current_action)
                    current_app.logger.info(
                        f"reuse-w1-completed: terminal 'completed' verdict for action "
                        f"{_reuse_current_action} — advancing (manager terminated on verdict)")
                    if not _advance_or_steer(
                            user_prompt, _reuse_current_action,
                            "reuse-w1-completed", prompt_id,
                            manager, chat_instructor,
                            claimed_action_id=_term_vj.get('action_id'),
                            advanced_latch=_reuse_advanced_actions):
                        break  # finished recipe -> post-loop extractor (#798)
                    continue
            except Exception as _rc_err:
                # ERROR, not debug.  This handler wraps the ONLY call that moves
                # the pipeline forward, so when it catches, the walk silently
                # stops advancing -- and at debug nothing says so.
                #
                # MEASURED live 2026-09-11, session
                # 6c2dc0fc-7c93-4fe0-973e-f7466ff63f29_88719487304, window
                # 01:49:12-02:09:58, hevolveai excluded:
                #     "reuse-w1-completed ... for action 1 — advancing"   20
                #     "[REUSE] Action N TERMINATED, advancing"             0   <- the
                #         line immediately preceding the pointer write at :6072
                #     "[REUSE] Cannot advance action ..."                  0
                #     "already TERMINATED (idempotent)"                    0
                #     "[FABRICATED-COMPLETE] refusing to advance"          0
                #     "All N actions completed"                            0
                #     "[SUBTASK-HOLD]"                                     0   <- the
                #         only early return in _advance_or_steer
                # Six zeros: every visible exit of the advance is absent, so the
                # call raised and landed HERE.  The same log holds 45,599 lines
                # since restart and ZERO at "- DEBUG -", so this message has
                # never once reached production.  Result: action 1 executed its
                # tool (FAB-GUARD unrun=[]) and the walk spun on it for 20
                # minutes, reaching 1 of the agent's 9 actions.
                #
                # exc_info so the NEXT drive names the actual exception instead
                # of leaving it to be inferred from absences, which is what this
                # whole investigation had to do.  Same logger, same handler, no
                # new machinery -- only the level and the traceback.
                #
                # SIBLINGS, deliberately NOT touched here: :5210 turn-attach,
                # :5412 breakdown, :5460 under-reported-advance, :6049 FAB-GUARD
                # gate, :6089 spark.  They are the same CLASS (a failure logged
                # where production cannot see it) but none is PROVEN to be
                # swallowing anything today, and widening an unproven fix is how
                # a real defect gets buried under noise.  Tracked in #831.
                current_app.logger.error(
                    f"robust completion-advance FAILED for action "
                    f"{_reuse_current_action} — the pipeline did not advance "
                    f"for session: {user_prompt}: {_rc_err}", exc_info=True)

            # BREAKDOWN EXECUTION.  'requires_breakdown' is not a failure and not
            # an under-report: the model is saying the action needs decomposing,
            # and it supplies the subtasks.  The designed flow is
            #   add_subtasks() -> get_pending_subtasks() -> work each -> parent
            # and create_recipe.py:4503-4520 wires exactly that.
            #
            # Reuse did not.  state_transition:2635 persisted the subtasks and
            # returned a speaker; get_pending_subtasks and check_and_unblock_parent
            # were imported at :181-182 and NEVER CALLED, so the children went into
            # a ledger nobody read and the parent could never complete.  Measured
            # live 2026-09-06 on agent 89555447799: 35 requires_breakdown verdicts
            # for action 1, subtasks re-persisted each time (3 then 4), 107 rounds,
            # 0 advances, nothing executed.
            #
            # Same helpers, same message shape, same `continue` as create — the
            # loop that was missing, not a second mechanism.  Do NOT "fix" this by
            # treating requires_breakdown as an under-report and advancing on tool
            # evidence: that marks the parent done while its own subtasks sit
            # unrun, which is the force-completion the verification contract
            # forbids (I made that mistake first; see VERDICT_UNDERREPORT_STATUSES).
            try:
                _bd = group_chat.messages[-1] if group_chat.messages else None
                _bd_vj = retrieve_json((_bd or {}).get('content') or '') if _bd else None
                if (isinstance(_bd_vj, dict)
                        and str(_bd_vj.get('status', '')).lower() == 'requires_breakdown'):
                    # PERSIST HERE, not in state_transition.  The only
                    # add_subtasks call used to live in state_transition — which
                    # is autogen's SPEAKER SELECTOR.  Selection picks who talks
                    # NEXT, so it is never invoked on a round's final message,
                    # and the requires_breakdown verdict carrying the subtasks
                    # IS that final message.  Measured live 2026-09-06
                    # 18:07-18:33 (agent 89555447799): 27 [BREAKDOWN] entries
                    # here, 0 subtasks persisted, and across the last 24
                    # consecutive iterations ZERO state_transition events of any
                    # kind — action 9 span every ~6s on an empty ledger until
                    # the turn died, returning raw control JSON to the user.
                    #
                    # This block already parses the verdict and already reads
                    # the ledger back, so writing here makes producer and
                    # consumer the same scope — exactly the shape
                    # create_recipe.py:4506-4523 has always had.  Same
                    # canonical helper it uses (add_subtasks_to_ledger, already
                    # imported at :181 and until now never called), so this is
                    # one writer relocated, not a second one added.
                    _bd_subs = _bd_vj.get('subtasks') or []
                    if _bd_subs:
                        try:
                            _bd_ok = add_subtasks_to_ledger(
                                user_prompt, _reuse_current_action,
                                _bd_subs, user_ledgers)
                            current_app.logger.info(
                                f"[BREAKDOWN] action {_reuse_current_action} "
                                f"persisted {len(_bd_subs)} subtask(s) "
                                f"(ok={_bd_ok}) for session: {user_prompt}")
                        except Exception as _bd_add_e:
                            current_app.logger.warning(
                                f"[BREAKDOWN] add_subtasks_to_ledger failed for "
                                f"action {_reuse_current_action}, session "
                                f"{user_prompt}: {_bd_add_e}")
                    _pending = get_pending_subtasks(
                        user_prompt, _reuse_current_action, user_ledgers)
                    # A step whose flow action waits for the person (its
                    # question is out, no reply yet) waits here too: steering
                    # its first sub-step made the model ask again before
                    # anyone could answer (rv_hartos_2575_8ddf's probe; live
                    # 2026-11-16, the name asked 8 times in one turn).  Only a
                    # step that waits holds (_reuse_note_ask_and_wait: a
                    # question this run recorded); one that does not wait keeps
                    # steering and re-prompting as its action says.  Only a
                    # question that was SENT holds, the same rule as
                    # SUBTASK-HOLD (_reuse_hold_substeps_for_the_reply).
                    if (_pending
                            and _reuse_hold_substeps_for_the_reply(
                                user_prompt, _reuse_current_action, group_chat)):
                        current_app.logger.info(
                            f"[BREAKDOWN] action {_reuse_current_action} keeps "
                            f"{len(_pending)} subtask(s) for the person's reply; "
                            f"ending the turn for session: {user_prompt}")
                        break
                    if _pending:
                        _next_sub = _pending[0]
                        # Mark it STARTED before handing it over.  The ledger
                        # only accepts PENDING -> IN_PROGRESS -> COMPLETED, so a
                        # child that is steered but never started can never be
                        # completed — complete_task returns a bare False and
                        # complete_task_and_route leaves the status untouched
                        # (both measured 2026-09-10).  Without this line hop 4
                        # of core/constants.py:1124-1128 is unreachable no
                        # matter who calls it.
                        if LedgerTaskStatus is not None:
                            try:
                                _next_sub.status = LedgerTaskStatus.IN_PROGRESS
                            except Exception:
                                pass
                        current_app.logger.info(
                            f"[BREAKDOWN] action {_reuse_current_action} has "
                            f"{len(_pending)} pending subtask(s) for session: "
                            f"{user_prompt} — working '{_next_sub.description[:60]}'")
                        chat_instructor.initiate_chat(
                            recipient=manager,
                            message=(_REUSE_SUBTASK_STEER_PREFIX
                                     + str(_next_sub.description)),
                            clear_history=False, silent=False)
                        continue
                    current_app.logger.info(
                        f"[BREAKDOWN] action {_reuse_current_action} reported "
                        f"requires_breakdown but the ledger holds no pending "
                        f"subtask for session: {user_prompt} — letting the normal "
                        f"paths decide")
            except Exception as _bd_err:
                current_app.logger.debug(f"breakdown execution skipped: {_bd_err}")

            # UNDER-REPORTED COMPLETION (mirror of the fabrication gate above).
            # A not-done verdict from an autonomous action whose tools have
            # EVIDENTLY run is a reporting failure, not unfinished work — see
            # the _REUSE_UNDERREPORT_STATUSES comment for the Scout2 ('pending')
            # and 89555447799 ('requires_breakdown') measurements.
            # Steer first (bounded), then let the normal advance path decide;
            # that path re-runs the fabrication gate, so nothing advances whose
            # tool did not actually execute.  A step whose window holds a send
            # that asked the person is not under-reporting: 'pending' is the
            # truth, and its run waits for the answer (hartos-00's review of
            # 476bbd5d8: this escape completed a question send under
            # every-'pending' verdicts).
            try:
                # Was `group_chat.messages[-1]`, which is the ChatInstructor
                # nudge 120 times in 128 (see _reuse_latest_verdict) -- that one
                # read is why this whole escape had never fired.
                _pend_vj = _reuse_latest_verdict(group_chat)
                _pend_st = str((_pend_vj or {}).get('status', '')).lower()
                if (isinstance(_pend_vj, dict)
                        and _pend_st in _REUSE_UNDERREPORT_STATUSES
                        and _reuse_current_action not in _reuse_advanced_actions
                        and _reuse_runs_alone(user_prompt, _reuse_current_action, group_chat)
                        and not _reuse_outstanding_tools(user_prompt, _reuse_current_action,
                                                        group_chat)
                        and not _reuse_window_holds_an_ask(user_prompt, _reuse_current_action,
                                                           group_chat)):
                    _pk = (user_prompt, _reuse_current_action)
                    _pn = _reuse_pending_counts.get(_pk, 0)
                    # A written reply is the step's evidence already, so no
                    # steer asks for it again; the door below holds or
                    # finishes the step.
                    if (_pn < _REUSE_PENDING_STEER_MAX
                            and not _reuse_written_reply_stands(
                                user_prompt, _reuse_current_action, group_chat, _pend_vj)):
                        _reuse_pending_counts[_pk] = _pn + 1
                        current_app.logger.info(
                            f"[UNDER-REPORTED] action {_reuse_current_action} says "
                            f"{_pend_st!r} but its tools already executed — steering for a "
                            f"truthful verdict (attempt {_pn + 1}/{_REUSE_PENDING_STEER_MAX})")
                        chat_instructor.initiate_chat(
                            recipient=manager,
                            message=_REUSE_UNDER_REPORT_STEER,
                            clear_history=False, silent=False)
                        continue
                    _reuse_advanced_actions.add(_reuse_current_action)
                    current_app.logger.warning(
                        f"[UNDER-REPORTED] action {_reuse_current_action} still reports "
                        f"{_pend_st!r} after {_REUSE_PENDING_STEER_MAX} steers while its tools "
                        f"are evidenced as executed — advancing on the tool evidence")
                    if not _advance_or_steer(
                            user_prompt, _reuse_current_action,
                            "reuse-under-reported", prompt_id,
                            manager, chat_instructor,
                            advanced_latch=_reuse_advanced_actions):
                        break  # finished recipe -> post-loop extractor (#798)
                    continue
            except Exception as _ur_err:
                current_app.logger.debug(f"under-reported advance skipped: {_ur_err}")

            if _reuse_current_action in _reuse_advanced_actions:
                continue

            # group_chat.messages can be empty here (live 2026-08-30).  CAUSE
            # NOT ESTABLISHED -- see #725; transform_messages was my first
            # guess and is ruled out (it logs "10 -> 1", never "-> 0", and
            # helper.py:1786 only COMPARES pre/post, it does not mutate).
            # What matters for this line: the subscript SELECTS the body, so
            # the `except IndexError` below -- which opens on the next line --
            # can never cover it; the turn died with "Error getting response:
            # list index out of range".  Guard as create_recipe.py:4385 does.
            if group_chat.messages and group_chat.messages[-1]['name'] == 'ChatInstructor' and group_chat.messages[-1]['content'] == 'TERMINATE':
                current_app.logger.info(
                    f"group_chat.messages[-2]['content'] {group_chat.messages[-2]['content'][:10]}..")
                try:
                    try:
                        json_obj = json.loads(group_chat.messages[-2]["content"])
                    except (json.JSONDecodeError, ValueError):
                        json_obj = ast.literal_eval(group_chat.messages[-2]["content"])
                    current_app.logger.info(f'got json object {json_obj}')
                    if json_obj['status'].lower() in VERDICT_COMPLETION_STATUSES:
                        if not _advance_or_steer(
                                user_prompt, _reuse_current_action, "reuse-w1",
                                prompt_id, manager, chat_instructor,
                                claimed_action_id=int(json_obj.get(
                                    "action_id", _reuse_current_action)),
                                advanced_latch=_reuse_advanced_actions):
                            break  # finished recipe -> post-loop extractor (#798)
                        continue
                except IndexError:
                    # BREAK to the post-loop extractor, never `return ''`.
                    # #798 converted the six advance-path empty returns for
                    # exactly this reason and missed this one, whose own log
                    # line claims the recipe COMPLETED — the worst case to
                    # answer with nothing (see _advance_or_steer's docstring
                    # and #803/D37).  The extractor below already handles a
                    # genuinely empty history.
                    current_app.logger.info("Completed ALL ACTIONS")
                    break
                except Exception:
                    try:
                        json_obj = retrieve_json(group_chat.messages[-2]["content"])  # canonical parse (#95)
                        if json_obj:
                            current_app.logger.info(f'got json object {json_obj}')
                            if json_obj['status'].lower() in VERDICT_COMPLETION_STATUSES:
                                pipeline_action_id = user_tasks[user_prompt].current_action
                                if not _advance_or_steer(
                                        user_prompt, pipeline_action_id,
                                        "reuse-w1-regex", prompt_id,
                                        manager, chat_instructor,
                                        claimed_action_id=int(json_obj.get(
                                            "action_id", pipeline_action_id)),
                                        advanced_latch=_reuse_advanced_actions):
                                    break  # finished recipe -> post-loop extractor (#798)
                                continue
                        else:
                            raise ValueError('No json found')
                    except Exception as e:
                        current_app.logger.warning(f'it is not a json object the error is: {e}')
                        current_app.logger.info('it is not a json object You should ask status verifier to give response in proper format & not move ahead to next action')
                        actions_prompt = user_tasks[user_prompt].get_action(user_tasks[user_prompt].current_action - 1)
                        message = 'Hey @StatusVerifier Agent, Please verify the status of the action ' + f'{user_tasks[user_prompt].current_action}: {actions_prompt}' + '\n performed and Respond in the following format {"status": "status here","action": "current action","action_id": ' + f'{user_tasks[user_prompt].current_action}' + ',"message": "the actual result of the action, copied from the tool result (items, names, numbers, full links): later actions read only this"}'
                        # chat_instructor (UserProxyAgent), not assistant: a
                        # message initiated by an AssistantAgent lands as
                        # role='assistant' in every other agent's view, and a
                        # view with no user-role message anywhere trips the
                        # Qwen3.5 template raise ("No user query found",
                        # jinja line 79) — captured live 2026-08-30 20:15,
                        # body [system, assistant], 3x llama 500.  This loop's
                        # canonical steering initiator is chat_instructor
                        # (see the two sites above).
                        chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False, silent=False)
                        continue
            try:
                # Safely access recipes
                _now_action = _reuse_current_action_id(user_prompt)
                if _now_action != _budget_action:
                    # The action advanced: its successor starts with a full
                    # allowance instead of inheriting a spent counter.
                    _budget_action = _now_action
                    _action_rounds = 0
                    _action_evidence = _reuse_own_tool_progress(
                        user_prompt, _now_action, group_chat,
                        getattr(group_chat, 'agents', None) or [])
                    if _action_evidence is None:
                        _action_evidence = _reuse_evidence_count(group_chat)
                # PROGRESS RESETS THE ALLOWANCE.  Measured 2026-09-09:
                # action 2's tool executed at 05:55:49,887 and the per-action
                # cap ended the turn at 05:55:50,332 — 0.445 s later, with
                # the tool answers already spliced in by the sync at
                # 05:55:50,122.  A cap meant to stop STALLS ended an action
                # that was moving.  New tool evidence means the action is
                # working, so it earns a fresh window; the TURN ceiling above
                # still bounds the whole thing, and an unmeasurable evidence
                # count (-1) can never satisfy `>`.
                # PROGRESS MEANS THIS ACTION'S OWN TOOLS.  A global count
                # lets unrelated calls buy a fresh window forever -- agent
                # 88719487304 action 9, 2026-09-10 22:12:50-22:21:47, 17
                # rounds / 53 calls with unrun never shrinking.
                _evidence_now = _reuse_own_tool_progress(
                    user_prompt, _now_action, group_chat,
                    getattr(group_chat, 'agents', None) or [])
                if _evidence_now is None:
                    _evidence_now = _reuse_evidence_count(group_chat)
                if _evidence_now > _action_evidence:
                    current_app.logger.info(
                        f"[REUSE-ROUNDS] action {_now_action} produced new evidence for "
                        f"its own tool(s) ({_action_evidence} -> {_evidence_now}) — "
                        f"resetting its round allowance (turn spend "
                        f"{count}/{_round_budget})")
                    _action_evidence = _evidence_now
                    _action_rounds = 0
                if count >= _round_budget:
                    current_app.logger.warning(
                        f"[REUSE-ROUNDS] while1 exhausted {_round_budget} TURN rounds at "
                        f"action {user_tasks[user_prompt].current_action}/"
                        f"{len(user_tasks[user_prompt].actions)} — ending turn")
                    break
                if _action_rounds >= _REUSE_ROUNDS_PER_ACTION:
                    current_app.logger.warning(
                        f"[REUSE-ROUNDS] while1 action "
                        f"{user_tasks[user_prompt].current_action}/"
                        f"{len(user_tasks[user_prompt].actions)} used its "
                        f"{_REUSE_ROUNDS_PER_ACTION} rounds without completing "
                        f"— ending turn (turn spend {count}/{_round_budget})")
                    break

                count += 1
                _action_rounds += 1

                if user_prompt not in recipes or user_tasks[user_prompt].current_action > len(user_tasks[user_prompt].actions):
                    current_app.logger.error(
                        f"Cannot access recipe for current action {user_tasks[user_prompt].current_action}")
                    continue

                # The step has not asked the person this run, so it runs on
                # its own (_reuse_runs_alone: the coin rule, owner 2026-12-02).
                _alone_action = user_tasks[user_prompt].current_action
                if _reuse_runs_alone(user_prompt, _alone_action, group_chat):
                    # A step that owes ONE tool it never called is not nudged
                    # in general words again: this round is a re-steer naming
                    # the tool, with the Helper's next call bound to it
                    # (#444), through the gate's own writer and the advance
                    # door's own poster.  Live 18 Dec 2026 (request
                    # walk1218_1797562722186): a step naming get_data_by_key
                    # made 15 identical ask_person calls, 12 of them refused
                    # the same way, under 3 identical nudges; #444 first
                    # fired at call 19, when a 'completed' verdict was
                    # checked.  The seed round was the model's own chance.
                    # Only where #444 itself forces (_reuse_tool_to_force:
                    # not a choice of tools, a tool that ran and failed, a
                    # hosted Helper or a tool it does not hold); anywhere
                    # else the record is taken back and the nudge is posted
                    # as before.  Not the #436 step, whose written answer the
                    # turn returns.  It spends the gate's one re-steer
                    # budget; with that spent the nudge is posted, and the
                    # step is never given up here: that is decided only when
                    # a verdict is checked (_advance_reuse_action).
                    _owed = _reuse_outstanding_tools(user_prompt, _alone_action, group_chat)
                    _referenced = (_reuse_step_referenced_tools(
                        user_prompt, _alone_action, group_chat) if _owed else None)
                    # On the turn that carries the person's reply to this
                    # step's earlier ask, what the step owes is what the
                    # gate's own reply rule says it owes since that reply
                    # (_reuse_reply_receipt, as the receipt finder reads it):
                    # nothing for a step that only asks.  The ask's send may
                    # be in no list read here, on a session rebuilt after its
                    # agents left the cache (the first reply after a
                    # restart), and it then read as never called: the round
                    # loop forced the send of a question the person had just
                    # answered (rv_99b1's open check, reproduced 18 Dec 2026
                    # in the test of that name).
                    if _owed and _reuse_turn_carries_a_reply(user_prompt, _alone_action):
                        _reply, _owed_since_reply = _reuse_reply_receipt(
                            user_prompt, _alone_action, group_chat,
                            action_own_text(user_tasks[user_prompt].get_action(
                                _alone_action - 1)),
                            _referenced,
                            list(getattr(group_chat, 'messages', None) or []))
                        if _reply:
                            _owed = _owed_since_reply
                    _resteered = False
                    if (_owed
                            and _reuse_written_answer_stands(
                                user_prompt, _alone_action, group_chat, _owed,
                                _referenced,
                                _reuse_turn_request_id(user_prompt)) is None):
                        _attempt = _reuse_record_tool_refusal(
                            user_prompt, _alone_action, _owed)
                        if _attempt and _reuse_tool_to_force(
                                user_prompt, _alone_action) is None:
                            _reuse_take_back_tool_refusal(user_prompt, _alone_action)
                        elif _attempt:
                            current_app.logger.info(
                                f"[REUSE-NUDGE] action {_alone_action} asked nobody "
                                f"and never called {_owed[0]}, the one tool its "
                                f"step names: re-steering it to that tool in "
                                f"place of the nudge (re-steer {_attempt}/"
                                f"{_REUSE_FAB_STEER_MAX}) for session: {user_prompt}")
                            _resteered = _reuse_post_resteer(
                                user_prompt, _alone_action, manager,
                                chat_instructor, _reuse_advanced_actions)
                    if not _resteered:
                        current_app.logger.info('step has asked nobody this run: nudging it on')
                        message = _REUSE_AUTONOMY_NUDGE
                        # chat_instructor, not helper — same reason as the
                        # StatusVerifier injection above: instructions must enter
                        # the group as user-role turns.
                        chat_instructor.initiate_chat(recipient=manager, message=message, clear_history=False, silent=False)

            except Exception as e:
                # A rate limit is not a round to retry.  The shared endpoint
                # answers 429 when it is overloaded, and this handler went
                # straight on to the next round and asked again: 41 in one
                # minute on central, 2026-09-13 (task #91), a turn's whole
                # round allowance spent on back-to-back 429s.  Re-raise it:
                # the outer handler returns user_facing_error(e), a failed-turn
                # reply the hive worker releases for a paced retry.  Not break,
                # which would return the last message as if it were the answer.
                if getattr(e, 'status_code', None) == 429:
                    raise
                current_app.logger.error(f'WE have some indexx error here: {e}')
                error_message = traceback.format_exc()  # Capture full traceback
                current_app.logger.error(f"Error in get_agent_response indexx:\n{error_message}")

            if not group_chat.messages:
                # Defensive: the loop-top #725 sync (extend from
                # manager._oai_messages) normally keeps this populated once a
                # conversation exists.  If it is still empty here, end the turn
                # gracefully rather than raise IndexError on messages[-1].
                current_app.logger.warning(
                    'reuse: group chat history is empty mid-loop - ending the '
                    'turn instead of raising IndexError')
                break
            last_message = group_chat.messages[-1]
            content_lower = (last_message.get('content') or '').lower()
            # ONE notion of "the user's answer" at this return too (D84, #850).
            # The two branches below hand any tail carrying the answer key to
            # the user on the spot; the post-loop pick asks
            # _reuse_message_is_user_answer first and this door did not.  A
            # key-carrying tail that is not an answer -- the verifier's voice,
            # an unfilled template, this module's own steer -- ends the turn
            # through the post-loop extractor instead (#798's exit), which
            # recovers the action's written answer or asks for one.
            if ('message2' in content_lower
                    and not _reuse_message_is_user_answer(last_message)):
                current_app.logger.info(
                    f"[SYNTHESIS] loop tail carries the answer key but is not "
                    f"an answer (from={last_message.get('name') or '?'}) - "
                    f"ending the turn through the post-loop extractor "
                    f"(session: {user_prompt})")
                break
            # Check if this message has already been sent to the user by state_transition
            # In get_agent_response
            if f'message2userfinal'.lower() in content_lower:
                # Extract and process message
                try:
                    json_obj = retrieve_json(last_message['content'])
                    if json_obj and 'message2userfinal' in json_obj:
                        # RETURN the answer, do not drop it.  This return value IS
                        # the reply: hart_intelligence_entry:10165 assigns it and
                        # hands it to _chat_reply (see the note at :2023, "the
                        # /chat handler checks after chat_agent() returns").
                        # Returning '' here lost the finished answer entirely:
                        # Nunba's empty-reply check then rerouted the user to
                        # the tool-less Tier-2 fallback, which answered from
                        # training data and contradicted the work this agent
                        # had just done and saved (#797/D31, #803/D37).
                        #
                        # The reply is the answer's ONLY delivery, on every
                        # node; send_message_to_user1 is for messages with no
                        # reply to ride on (a mid-turn question from the
                        # send_message_to_user tool, timer and visual results,
                        # A2A replies), the rule CREATE's main loop and the
                        # post-loop extractor already follow.  On the desktop
                        # a second send published the answer on the chat topic
                        # and the web client showed and spoke it twice (review
                        # of 57516f078).  On central the second send POSTed it
                        # to the chatbot_pipeline backend, whose /custom_gpt
                        # already publishes the reply (review of 983c98e14);
                        # that POST went to a dead host until 983c98e14, so no
                        # person ever received it, and it stays off.  The
                        # owner may turn it on.
                        _reuse_hold_ask_at_turn_exit(
                            user_prompt, group_chat,
                            returned_text=json_obj['message2userfinal'])
                        _carry_reply_media(user_id, json_obj, prompt_id, request_id)
                        return json_obj['message2userfinal']
                except Exception as e:
                    current_app.logger.error(f"Error extracting JSON: {e}")
            elif f'message2'.lower() in content_lower:
                # Extract and process message
                try:
                    json_obj = retrieve_json(last_message['content'])
                    _key = next((k for k in ANSWER_KEYS if isinstance(json_obj, dict)
                                 and k in json_obj), None)
                    if _key:
                        # Same as the message2userfinal branch above, for every
                        # key the pipeline reads as the answer (ANSWER_KEYS):
                        # message2user was handed over as its JSON envelope.
                        _reuse_hold_ask_at_turn_exit(
                            user_prompt, group_chat, returned_text=json_obj[_key])
                        return json_obj[_key]
                except Exception as e:
                    current_app.logger.error(f"Error extracting JSON: {e}")
            elif f'@user'.lower() not in content_lower:
                # _REUSE_AGENT_MENTIONS (module scope) — ONE list, shared with
                # the synthesis gate so "who is this message for" has a single
                # answer.  The four CamelCase entries this list used to carry
                # ("@StatusVerifier", "@Helper", "@Executor") were DEAD: the
                # subject here is `content_lower`, so an uppercase needle can
                # never match.  The five lowercase forms are the whole
                # effective set and are what the constant holds.
                agent_mentions = _REUSE_AGENT_MENTIONS

                if any(mention in content_lower for mention in agent_mentions):
                    agent_found = next((mention for mention in agent_mentions if mention in content_lower), None)
                    current_app.logger.info(f'Message directed to agent ({agent_found}), not sending to user')
                    current_app.logger.info(f'continuing since @user not in last message')
                    continue

                # NOTHING CAN DRIVE THIS ACTION — end the turn, don't re-loop.
                # Falling through here re-enters the loop with the conversation
                # unchanged.  For a step that has not asked the person
                # (_reuse_runs_alone) that is fine: the next pass calls
                # initiate_chat above and the group really moves.  For one
                # that asked, that call is gated off, and so is
                # every advance path (completion / breakdown / under-report all
                # test the same predicate), so the next pass is byte-identical
                # to this one and the loop spins at CPU speed until the round
                # cap stops it.
                #
                # Measured live 2026-09-09 (agent 33323830039, action 2 of 4,
                # 'cd C:\\Users\\sathi\\Documents', then saved 'no'): all 13 `inside reuse while1` passes inside ONE 10 ms
                # window 07:27:31,833 -> ,843, 2 outbound LLM calls in the whole
                # phase, allowance gone, `[REUSE-ROUNDS] ... used its 12 rounds`.
                # Every other branch's log marker is absent from that window,
                # which is what identifies this path.
                #
                # Break to the post-loop extractor — the same exit the
                # TERMINATE/IndexError path takes (#798).  It already
                # synthesises the user-facing reply, observed one line after
                # the cap fired ('[SYNTHESIS] reply would be raw control JSON
                # — asking for the user-facing answer'), so this reaches the
                # identical outcome deterministically instead of after 11
                # wasted rounds.  Never `return ''` here (#797/D31).
                if not _reuse_runs_alone(
                        user_prompt, user_tasks[user_prompt].current_action, group_chat):
                    current_app.logger.warning(
                        f"[REUSE-NODRIVER] action "
                        f"{user_tasks[user_prompt].current_action} asked the "
                        f"person and the last message is addressed to no "
                        f"one — nothing would change on the next pass, so "
                        f"ending the turn instead of spinning")
                    # The hold for an ask-only step whose question went out
                    # is taken at the turn's exit (_reuse_hold_ask_at_turn_exit,
                    # #161), the one exit every break reaches.
                    break

            else:
                current_app.logger.info(f'@user in last message')
                break

        # An ask-only step whose question went out this turn holds for the
        # person here, where every break lands (#161; the loop's two returns
        # take the same hook).
        _reuse_hold_ask_at_turn_exit(user_prompt, group_chat)
        # A loop exit that followed a round a speaker selector ended for the
        # person answers the pause, and asks no synthesis round of a session
        # it will resume (review of 96a9ca9f8, blocker 3).
        if helper_fun.pause_requested():
            _reuse_stay_waiting_on_silence(user_prompt, group_chat)
            return helper_fun.answer_the_pause(
                user_prompt, _reuse_current_action_id(user_prompt),
                'reuse turn, after the loop')
        if not group_chat.messages:
            current_app.logger.warning(
                'reuse: no messages to extract a reply from after trimming')
            return ''
        # The round ended ON the StatusVerifier verdict (_reuse_group_terminate),
        # so messages[-1] is control JSON and the extractor below would hand it
        # to the user verbatim.  Ask for the answer first — once, here, where
        # the turn is finalised exactly once (#799/D33).
        # What THIS turn wrote before that round, by text (the #725 sync can
        # shift positions): the walk back below tells the round's own words
        # from words written before it.  From this request's seed on: an
        # earlier turn's identical sentence must not make the round's own
        # report look older than it is (review of f73056932, F1).
        _seed_at = _reuse_turn_seed_index(user_prompt, group_chat.messages)
        _before_synthesis = {
            _m.get('content')
            for _m in group_chat.messages[(_seed_at + 1) if _seed_at is not None else 0:]
            if isinstance(_m, dict) and isinstance(_m.get('content'), str)}
        _reuse_synthesis_turn(user_prompt, group_chat, manager, chat_instructor)
        # The synthesis round runs after the loop's last read of the mark.  A
        # person who arrives during it gets the pause, not the steer or the
        # verdict left at the tail (review of 96a9ca9f8, blocker 3).
        if helper_fun.pause_requested():
            _reuse_stay_waiting_on_silence(user_prompt, group_chat)
            return helper_fun.answer_the_pause(
                user_prompt, _reuse_current_action_id(user_prompt),
                'reuse turn, synthesis round')
        last_message = group_chat.messages[-1]
        # THE SYNTHESIS ROUND CAN LEAVE ITS OWN STEER AS THE TAIL.  It posts
        # the steer and then depends on the group taking a turn; when no turn
        # happens the steer IS messages[-1], and every line below hands the
        # tail to the user.  Measured live 2026-09-10 14:30:55, agent
        # 92583386981: HTTP 200 in 103.1s and the whole reply the user read
        # was _REUSE_SYNTHESIS_STEER verbatim.  The round produced no model
        # call at all — llm_outbound.jsonl holds 12 calls for that
        # request_id, the last at 14:32:38,150, and the steer was posted at
        # ,907 (20 -> 21 messages in 109 ms, and no "[SYNTHESIS] steer
        # failed", so initiate_chat returned normally having done nothing).
        #
        # Ask the SAME predicate the synthesis gate asks, so "is this an
        # answer?" has one definition here and there, and walk back to the
        # last message that really is one.  Not bounded by the action
        # dispatch: this is the turn being finalised, not an action being
        # credited (that is _reuse_written_answer's bounded job).  Bounded by
        # this request's seed: past it lies an earlier turn, whose reply the
        # person already read (review of f9fc16bc6, F1: the walk delivered
        # "Yesterday's lesson ..." for a turn whose only answer the seat rule
        # refused).  When nothing of this turn passes, this turn's own prose
        # the rules refused (_reuse_turn_refused_prose), never raw verdict
        # JSON or the steer.  With no seed recorded for this request the walk
        # reads the whole log as before.  When this turn wrote no prose, its
        # newest send that reached the person (_reuse_turn_delivered_send),
        # as _reuse_send_reply_text replies with it: the words of the
        # message that made it when the send carried only a piece of them,
        # else the send's text (rv_96a5 F4): the turn did reach them.  When it
        # reached them with nothing at all, the reply is the one honest
        # failed-turn sentence (core.agent_tools.user_facing_error, which
        # is_user_facing_error recognises downstream), never the tail: live on build 69
        # (msg_1794342560815_sim, task #291) every Assistant message of the
        # parent's steer turn carried tool calls and the raw
        # {"status": "requires_breakdown", ...} went out.  It never returns ''
        # (#797/D31).
        if not _reuse_message_is_user_answer(last_message):
            _msgs = group_chat.messages
            _start = _reuse_turn_seed_index(user_prompt, _msgs)
            _picked, _why = None, 'the last real one'
            for _cand in reversed(_msgs[(_start + 1) if _start is not None else 0:]):
                if _reuse_message_is_user_answer(_cand):
                    _picked = _cand
                    break
            # Words written before the synthesis round, when the turn ends on
            # steps that only save: then the reply is the one the step before
            # the saves wrote (_reuse_turn_written_reply, the rule the
            # synthesis gate applies when every step finished).  Live
            # 2026-11-30 08:52 IST, agent 354 (request 09894b6e): step 2 wrote
            # the page-2 lesson, step 3 ("Call save_data_in_memory ...") wrote
            # library options before its save, did not finish, the round
            # wrote nothing, and the library options went out.  The round's
            # own words (an honest "progress was not saved") stay the reply.
            if (_picked is not None and isinstance(_picked.get('content'), str)
                    and _picked.get('content') in _before_synthesis):
                _turn_reply = _reuse_turn_written_reply(user_prompt, group_chat)
                if _turn_reply is not None:
                    _picked = _turn_reply
                    _why = "the answer of the step before the turn's saves"
            if _picked is None:
                _picked = _reuse_turn_refused_prose(user_prompt, _msgs)
                _why = "this turn's own words the answer rules refused"
                # Words riding a tool call are the model's note to its tool
                # (_reuse_message_is_user_answer).  When this turn's send
                # reached the person, the branch below replies with it, not
                # with the note: the send's text, or the words of the message
                # that made it when the send carried only a piece of them
                # (_reuse_send_reply_text, rv_96a5 F4).  Live 2026-11-18
                # 17:53 IST, speech agent 1794540972213 on the local 4B:
                # "Arun!" reached the child, then the child read "I see the
                # child responded with \"Aaa!\" ... Let me save the child's response:", the words
                # on the save call.  A lesson written into a save call in a
                # turn that sent nothing is still delivered (p3c in
                # tests/unit/test_a_reply_is_never_a_seats_own_note.py).
                # Not a note on a call whose tool FAILED
                # (core.constants.tool_reply_failed): it is the turn's own
                # word about the failure, and the send before it is stale.
                # rv_66reply's F1 on fff190b25 (p13): "Sure, let me look up
                # your order status. One moment." went out, the lookup failed
                # and the action gave up; the person got "One moment." again
                # where the parent said "The order lookup returned an error
                # ...".  The owner, 20 Nov 2026: "There should not be any
                # regression."
                # Only the note's OWN call failing keeps it (by call id, as
                # 9544e1f20 read it).  A failure of the same tool under
                # another call id never does (rv_eb0b on eb0b7d864).
                # "Arun!" went out, then a save failed and the note's own
                # retry of it worked, or the note's save worked and a later
                # save failed.  Either way the reply was the note, the model's
                # words to its tool (the 11-18 live defect), where the parent
                # replied "Arun!".
                # And only while the turn has not recovered since: a send
                # that reached the person, was asked for AFTER the newest
                # counted failure, and carries text.  rv_gate3 on 9544e1f20:
                # the lookup failed, a retry worked and "Your order 4471
                # shipped ..." went out; the reply was the stale "... returned
                # an error ... Let me try another way:", where the parent
                # replied with the send.
                # A later failure of the note's tools by name is counted too
                # and moves that point: a retry gets a new call id.  A later
                # send is not by itself proof of recovery (rv_8711 on
                # 8711f77d7).  Each of these left the stale line as the reply
                # where the parent told the failure:
                #   * a "trying again" send before a retry that also failed;
                #   * a send asked for in the note's own message;
                #   * an empty send;
                #   * a send that reached nobody.
                # A failure by name stops counting once the turn is settled:
                # the tool that failed has worked again, and after that a send
                # reached the person (rv_809f on 809f9e066).  "Arun!" went
                # out, the note's save failed, its retry worked, "Well done!
                # Now say Amma." went out, then a later save of something else
                # failed.  The reply was the note; eb0b7d864's parent replied
                # "Well done! Now say Amma.".  The same with a lookup: "Your
                # order 4471 shipped ..." was sent, a later lookup failed, and
                # the person read "... returned an error ...".
                # The send has to be ASKED FOR after the tool worked, whatever
                # order the results come back in (rv_b193 on b1932cc60).
                # "Trying again" went out, or was asked for in one message
                # with the retry, the retry worked, nothing more was sent, and
                # the next lookup failed: the failure is still the turn's
                # word.
                # Each result is read the canonical way
                # (lifecycle_hooks._tool_results), and the note's calls are
                # the ones tool_call_names reads.  A result with no call id it
                # can read ('' or none) is the note's own only when it
                # directly answers the note's message and one of the note's
                # calls has no result read by its id.  The note's save with id
                # '' worked, a later lookup with id '' failed, and the reply
                # was the note.  So it was when the note's save (id s2)
                # worked and a failed result with no id came right after it
                # (rv_b193).
                _note_failed = False
                if _picked is not None:
                    from hartos.lifecycle_hooks import _tool_results
                    _note_calls = set(_reuse_call_id_to_tool_name([[_picked]]))
                    _names = _reuse_call_id_to_tool_name([_msgs])
                    _note_tools = {_names.get(_c) for _c in _note_calls} - {None, SEND_TOOL}
                    _asked_at = {(tc or {}).get('id'): _k
                                 for _k, _m in enumerate(_msgs) if isinstance(_m, dict)
                                 for tc in (_m.get('tool_calls') or [])}
                    _read = {_c for _x in _msgs
                             if isinstance(_x, dict) and _x.get('role') == 'tool'
                             for _c, _f, _b in _tool_results(_x, _names)}
                    _note_unread = (len(_picked.get('tool_calls') or [])
                                    > len(_note_calls & _read))
                    _own_failed = _answers_note = _sent = _settled = False
                    _failed_at, _failed_fn, _mended_at = -1, None, None
                    for _i in range((_start + 1) if _start is not None else 0, len(_msgs)):
                        _m = _msgs[_i]
                        if not isinstance(_m, dict) or _m.get('role') != 'tool':
                            _answers_note = _m is _picked
                            continue
                        for _cid, _fn, _body in _tool_results(_m, _names):
                            _own = _cid in _note_calls or (
                                not _cid and _answers_note and _note_unread)
                            if tool_reply_failed(str(_body or '')):
                                if _own or (_fn in _note_tools and not _settled):
                                    _own_failed = _own_failed or _own
                                    _failed_at, _failed_fn, _mended_at = _i, _fn, None
                                    _sent = _settled = False
                            elif _fn == SEND_TOOL:
                                if (_asked_at.get(_cid, -1) > _failed_at
                                        and send_delivered(str(_body or ''))
                                        and str(_reuse_send_text(_msgs, _cid) or '').strip()):
                                    _sent = True
                                    if (_mended_at is not None
                                            and _asked_at.get(_cid, -1) > _mended_at):
                                        _settled = True
                            elif _fn == _failed_fn and _mended_at is None:
                                _mended_at = _i
                    _note_failed = _own_failed and not _sent
                if (_picked is not None and not _note_failed
                        and (_picked.get('tool_calls') or _picked.get('function_call'))
                        and _reuse_turn_delivered_send(user_prompt, _msgs) is not None):
                    _picked = None
            if _picked is not None:
                current_app.logger.info(
                    f"[SYNTHESIS] tail is not an answer "
                    f"({str((last_message or {}).get('name') or '?')}); "
                    f"delivering {_why} instead "
                    f"(session: {user_prompt}, "
                    f"from={_picked.get('name') or '?'}, "
                    f"head={str(_picked.get('content'))[:120]!r})")
                last_message = _picked
            else:
                _sent = _reuse_turn_delivered_send(user_prompt, _msgs)
                if _sent is not None:
                    # The synthesis gate's rule (rv_96a5 F4): a send that
                    # carried only a piece of its message's words replies
                    # with the words.
                    _reply_text = _reuse_send_reply_text(user_prompt, _msgs, _sent)
                    _which = ("the words of the message whose send carried "
                              "only a piece of them" if _reply_text != _sent
                              else "the newest of them")
                    current_app.logger.info(
                        f"[SYNTHESIS] tail is not an answer "
                        f"({str((last_message or {}).get('name') or '?')}); "
                        f"this turn's words reached the person through the "
                        f"send tool, delivering {_which} "
                        f"(session: {user_prompt}, head={_reply_text[:120]!r})")
                    return _reply_text
                current_app.logger.info(
                    f"[SYNTHESIS] tail is not an answer "
                    f"({str((last_message or {}).get('name') or '?')}) and "
                    f"this turn wrote nothing for the person; delivering the "
                    f"could-not-finish reply instead (session: {user_prompt})")
                from core.agent_tools import user_facing_error
                # Asks the person for nothing (owner 12-02; #456): the
                # server keeps their message.
                return user_facing_error(RuntimeError(
                    'I did not get an answer ready for you.'))
        # len>1 matters: a lone TERMINATE would send [-2] off the front.
        if last_message['content'] == 'TERMINATE' and len(group_chat.messages) > 1:
            last_message = group_chat.messages[-2]

        content_lower = (last_message.get('content') or '').lower()

        if f'message2userfinal'.lower() in content_lower:
            try:
                json_obj = retrieve_json(last_message['content'])
                if json_obj and 'message2userfinal' in json_obj:
                    _carry_reply_media(user_id, json_obj, prompt_id, request_id)
                    last_message['content'] = json_obj['message2userfinal']
                    return last_message['content']

            except Exception as e:
                current_app.logger.error(f"Error extracting JSON: {e}")
                # Fallback to a basic pattern match if retrieve_json fails
                pattern = r'@user\s*{[\'"]message2userfinal[\'"]\s*:\s*[\'"](.+?)[\'"]}'
                match = re.search(pattern, last_message['content'], re.DOTALL)
                if match:
                    last_message['content'] = match.group(1)
                    return last_message['content']

        elif f'message2'.lower() in content_lower:
            try:
                json_obj = retrieve_json(last_message['content'])
                _key = next((k for k in ANSWER_KEYS if isinstance(json_obj, dict)
                             and k in json_obj), None)
                if _key:
                    # Every answer key (ANSWER_KEYS), as in the loop above.
                    last_message['content'] = json_obj[_key]
                    return last_message['content']

            except Exception as e:
                current_app.logger.error(f"Error extracting JSON: {e}")
                # Fallback to a basic pattern match if retrieve_json fails
                pattern = r'@user\s*{[\'"]message2(?:user)?[\'"]\s*:\s*[\'"](.+?)[\'"]}'
                match = re.search(pattern, last_message['content'], re.DOTALL)
                if match:
                    last_message['content'] = match.group(1)
                    return last_message['content']
        last_message['content'] = last_message["content"].replace("@userproxy ", '')
        last_message['content'] = last_message["content"].replace("@user ", '')

        # At this point, don't process messages with message2userfinal as they were already sent
        return last_message['content']

    except Exception as e:
        current_app.logger.info(f'Got some error {e}')
        error_message = traceback.format_exc()  # Capture full traceback
        current_app.logger.error(f"Error in get_agent_response:\n{error_message}")
        # #716: this string is the reply and gets SPOKEN by TTS - never
        # return raw internals ('Context size has been exceeded' was read
        # aloud to the user, observed live 2026-08-31)
        from core.agent_tools import user_facing_error
        return user_facing_error(e)


def get_flow_number(user_id, prompt_id):
    role = get_role(user_id, prompt_id)
    if not role:
        role = None
    current_app.logger.info(f'Got role as {role}')
    file_path = helper_fun.safe_prompt_path(prompt_id)
    with open(file_path, 'r', encoding='utf-8') as f:
        data = json.load(f)
        # .get(), not [].  These two subscripts killed the whole /chat POST:
        # 2026-09-11 02:50:43, "Some ERROR IN REUSE RECIPE 'personas'" ->
        # Flask "Exception on /chat [POST]" -> KeyError: 'personas' here, so
        # the user's turn died before any agent work began.
        # MEASURED blast radius, counting only real agent prompt files
        # (<digits>.json, the shape safe_prompt_path resolves -- the prompts
        # dir is majority non-agent artifacts (#774), and the unfiltered
        # number reads as a misleading 69%):
        #     736 agent prompt files, 702 with 'personas', 34 WITHOUT.
        # Two shapes, neither malformed by accident: a cloud-synced stub
        # ('prompt_id','goal','user_id','name','is_active','image_url',
        # 'synced_at') which has no 'flows' either, and an authored agent
        # that has 'flows' but no 'personas'.  So both keys need .get().
        available_roles = [x['name'] for x in (data.get('personas') or [])]
        available_flows = data.get('flows') or []
    current_app.logger.info(f'Got available_roles as {available_roles}')
    if not available_roles:
        # Loud, not swallowed: an agent with no persona list is a DATA defect,
        # and 34 of them were un-chattable in silence.  Degrading to flow 0 is
        # what all four callers (:1123, :1746, :1901, :5925) would select for a
        # single-flow agent anyway -- they all feed role_number straight into
        # helper_fun.safe_prompt_path(prompt_id, role_number, 'recipe').
        _ctx_safe_log(
            'warning',
            f'prompt {prompt_id} declares no personas '
            f'({len(available_flows)} flow(s)); falling back to flow 0')
    role_number = 0
    if not role:
        role = available_roles[0] if available_roles else None
    for num, i in enumerate(available_flows):
        # `role` can now be None (no personas AND get_role found nothing);
        # .lower() on it would trade the KeyError for an AttributeError.
        if role and i['persona'].lower() == role.lower():
            role_number = num
            current_app.logger.info(f'GOT role index as {role_number}')
            # FIRST match, like the sibling get_role (:445, :452).  Without
            # this break every later flow on the same persona overwrote
            # role_number, so a persona owning N flows always selected the
            # LAST one and flows 0..N-2 were unreachable for reuse.
            # Live 2026-09-10, agent 92583386981 (5 flows, all "Executor"):
            # "GOT role index as 0..4" then it walked flow 4's
            # save_data_in_memory and never called flow 0's get_chat_history.
            # 58 of 711 stored agents have a persona owning 2+ flows; the
            # other 653 select the same index either way.
            break
    # The person's place in their persona's flows when one is kept
    # (core.flow_progress: moved when a flow's goal is met, owner 2026-11-03);
    # else the first match above.  Read only by the two session builders;
    # code filing into a running flow reads _reuse_run_flow.
    from core.flow_progress import current_flow, place_persona
    persona = place_persona(role, available_roles)
    stored = current_flow(user_id, prompt_id, available_flows, persona) if persona else None
    if stored is not None:
        role_number = stored
    return role_number, role


def _ctx_safe_log(level, msg):
    """Log from anywhere in this module — with or without a Flask app context.

    Was ``_sched_log``, named for its first caller.  The name promised the
    helper belonged to create_schedule, so the prompt-narrow path was about
    to grow a second identical copy; renamed to say what it DOES, and both
    now share it.

    ``except Exception`` rather than ``except RuntimeError``: callers sit on
    fail-safe paths where an escaping logging error turns a cosmetic problem
    into a dead turn.  The fallback still EMITS to a module logger — a
    swallowed log is how a silent failure stays silent.
    """
    try:
        getattr(current_app.logger, level)(msg)
    except Exception:
        try:
            import logging
            getattr(logging.getLogger('reuse_recipe'), level)(msg)
        except Exception:
            pass


def create_schedule(prompt_id, user_id):
    _ctx_safe_log('info', 'INSIDE Create Schedule')
    user_prompt = f'{user_id}_{prompt_id}'
    role_number, role = get_flow_number(user_id, prompt_id)
    with open(helper_fun.safe_prompt_path(prompt_id, role_number, 'recipe'), 'r', encoding='utf-8') as f:
        config = json.load(f)
        config = _normalize_flow_recipe(config)  # tolerate per-action recipe in flow slot
        recipes[user_prompt] = config
    # One job per person, agent and task: the id names them, and a new session
    # REPLACES its earlier job.  The ids were job_<second>, so every session
    # start added another job nothing removed, and two jobs added in the same
    # second collided (ConflictingIdError) and the except below skipped the rest.
    # Each cron is read by the one crontab reader: from_crontab read cron's 1
    # (Monday) as APScheduler's 1 (Tuesday).  The jobs live in this process's
    # memory and are added again from the saved recipe at each session start
    # (replace_existing), so nothing older needs reading again.
    try:
        from integrations.channels.automation.cron import crontab_trigger
        if 'scheduled_tasks' in config and len(config['scheduled_tasks']) > 0:
            _ctx_safe_log('info', 'Creating scheduled tasks')
            for _n, i in enumerate(config['scheduled_tasks']):
                if role and i['persona'].lower() == role.lower():
                    trigger = crontab_trigger(i['cron_expression'])
                    job_id = f"sched_{user_prompt}_{_n}"
                    scheduler.add_job(execute_python_file, trigger=trigger, id=job_id,
                                      replace_existing=True,
                                      args=[i['job_description'], user_id, prompt_id, i['action_entry_point']])
                    _ctx_safe_log('info', f'Successfully created scheduler job {i["persona"]}')

        # Only schedule the 2s visual-poll job when the action API it depends
        # on is actually configured.  With ACTION_API='' (unset in config.json)
        # this job can't work and would error every 2s forever (see the
        # call_visual_task guard) — don't create it at all on such boxes.
        if ACTION_API:
            _ctx_safe_log('info', 'Creating Visual scheduled tasks')
            trigger = IntervalTrigger(seconds=int(2))
            job_id = f"visual_poll_{user_prompt}"
            scheduler.add_job(call_visual_task, trigger=trigger, id=job_id,
                              replace_existing=True,
                              args=['get past 1 mins visual information', user_id, prompt_id],
                              # Every session gets this poll; it is no need
                              # of the camera, and neither is a turn it starts.
                              kwargs={'holds_camera': False})
            _ctx_safe_log('info', 'Successfully created scheduler job')
        else:
            _ctx_safe_log('info', 'Skipping 2s visual-poll job — ACTION_API not configured')
        if 'visual_scheduled_tasks' in config and len(config['visual_scheduled_tasks']) > 0:
            for _n, i in enumerate(config['visual_scheduled_tasks']):
                if role and i['persona'].lower() == role.lower():
                    trigger = crontab_trigger(i['cron_expression'])
                    job_id = f"visual_task_{user_prompt}_{_n}"
                    scheduler.add_job(call_visual_task, trigger=trigger, id=job_id,
                                      replace_existing=True,
                                      args=[i['job_description'], user_id, prompt_id])
                    _ctx_safe_log('info', f'Successfully created scheduler job {i["persona"]}')
    except Exception as e:
        _ctx_safe_log('error', f'Some Error in creating scheduled tasks error:{e}')


recent_file_id = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_recent_file_id')
# NOTE: recipes TTLCache already defined at module top (line 166) — do NOT redefine here
user_tasks = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_user_tasks')
user_ledgers = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_user_ledgers', loader=load_user_ledger)
user_delegation_bridges = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_user_delegation_bridges')
request_id_list = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_request_id_list')
request_id_list_sent_intermediate = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_request_id_list_sent_intermediate')

time_actions = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_time_actions')
final_recipe = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_final_recipe')

# Signals from autogen agents that a new agent creation is needed
# Keyed by user_prompt (f'{user_id}_{prompt_id}'), set by create_new_agent tool
creation_signals = TTLCache(ttl_seconds=7200, max_size=500, name='reuse_creation_signals')


# =============================================================================
# REUSE ACTION ADVANCEMENT HELPER
# =============================================================================

def _start_reuse_action(user_prompt, action_id, reason):
    """Put the action a REUSE run is about to execute into IN_PROGRESS.

    The ONE place a REUSE action starts: the first action of a cold run
    (create_agents_for_user), the current action of a warm run (chat_agent),
    and every next action on advance (_advance_reuse_action).  It walks the
    FSM's own edges, ASSIGNED -> IN_PROGRESS, through safe_set_state, so the
    transition guard stays the judge; nothing here skips a state.

    Why the warm run needs it: chat_agent clears the session's ActionStates
    at every run boundary (lifecycle_hooks.clear_action_states), which leaves
    the current action at ASSIGNED.  On a cache miss create_agents_for_user
    then started action 1; on a cache hit nothing did, so the completion
    boundary's ASSIGNED -> STATUS_VERIFICATION_REQUESTED write was refused
    ("Invalid transition: Action 1 cannot go from assigned to
    status_verification_requested") and a warm run could never finish an
    action (tests/unit/test_reuse_role_handoff.py, the `cached` case).

    Returns True when the action is IN_PROGRESS afterwards.

    A step whose ledger task is BLOCKED with input_required waits for the
    person and is NOT started here: starting it moved the ledger to
    IN_PROGRESS through the state sync, so the cold path (cache miss) never
    met the held-step gate and a daemon tick re-dispatched the step
    (hartos-00's review of c26ae7932, item 3).  On a person's turn the gate
    resumes it first and chat_agent starts it after; on any other turn it
    stays held.  One place for both paths.
    """
    try:
        _task = _reuse_session_ledger(user_prompt).tasks.get(f'action_{action_id}')
    except Exception:
        _task = None
    if (_task is not None
            and str(getattr(getattr(_task, 'status', None), 'value',
                            getattr(_task, 'status', ''))) == 'blocked'
            and getattr(_task, 'blocked_reason', None) == 'input_required'):
        current_app.logger.info(
            f"[REUSE-WAIT] action {action_id} waits for the person; not "
            f"starting it here ({reason}): a turn of theirs resumes and "
            f"starts it once the turn runs")
        return False
    if action_id == 1:
        # A run of the flow starts here, cold or warm: stamp it, so a move
        # made while the run goes on outlives its verdict (hartos-16, 11-07).
        _reuse_note_run_started(user_prompt)
    safe_set_state(user_prompt, action_id, ActionState.ASSIGNED,
                   f"{reason}: assigned")
    return safe_set_state(user_prompt, action_id, ActionState.IN_PROGRESS,
                          f"{reason}: starting")


def _reuse_written_answer_stands(user_prompt, action_id, group_chat, owed,
                                 referenced, turn_request_id):
    """The Assistant's written answer, when it stands as this step's
    delivery (#436), else None.  All of: the send is the only tool owed
    (``owed``) and the only one the step's words name (``referenced``); a
    person's own turn, by the turn's own id; the last step of its flow; and
    the answer is the Assistant's own line (the receipt finder's pair).  The
    reasons for each bound are at the gate's call in _advance_reuse_action.

    One rule for the two places that would otherwise order a send of an
    answer the turn already returns: the gate, which then holds the step for
    the person's reply, and the round loop's nudge site, which then posts
    the nudge and forces no send (review rv_wrongtool1218_design, R2)."""
    if not (set(owed) == {SEND_TOOL}
            and _reuse_names_only_the_ask_tool(referenced)
            and _reuse_request_is_a_person(turn_request_id)
            and action_id == len(user_tasks[user_prompt].actions)):
        return None
    _written = _reuse_written_answer(group_chat)
    if isinstance(_written, dict) and is_written_answer(_written):
        return _written
    return None


def _reuse_written_reply_stands(user_prompt, action_id, group_chat, verdict):
    """Whether the Assistant's written reply ends this person's turn on the
    verifier's 'pending' ``verdict``.  All of: a person's own turn, by the
    turn's own id; the step runs with no question sent this run; its words
    name no tool but the send (_reuse_ask_only_step) and its saved calls hold
    none but the send and the question card; no named tool is unrun and no
    sub-step is left; and the reply is the Assistant's own line written since
    this step's dispatch.

    One rule for the two places that drove the model again for a reply it
    had already written: the speaker selection, which gave 'pending' to the
    Helper, and the [UNDER-REPORTED] steers.  Live 23 Dec 2026: 9 calls for a
    plain reply that was there after 2.  Not the send-step rule
    (_reuse_written_answer_stands): that one needs a send owed and the last
    step of the flow."""
    from core.agent_tool_menu import ASK_PERSON_TOOL
    if not (isinstance(verdict, dict)
            and str(verdict.get('status', '')).lower() == 'pending'
            and _reuse_request_is_a_person(_reuse_turn_request_id(user_prompt))
            and _reuse_runs_alone(user_prompt, action_id, group_chat)):
        return False
    saved = set(_reuse_action_tool_names(user_prompt, action_id)) - {ASK_PERSON_TOOL}
    if not (_reuse_names_only_the_ask_tool(saved)
            and _reuse_ask_only_step(user_prompt, action_id, group_chat)
            and not _reuse_outstanding_tools(user_prompt, action_id, group_chat)
            and not _reuse_has_substeps_to_run(user_prompt, action_id)):
        return False
    written = _reuse_written_answer(group_chat)
    return isinstance(written, dict) and is_written_answer(written)


def _advance_reuse_action(user_prompt, current_action_id, reason="reuse", prompt_id=None,
                          claimed_action_id=None):
    """
    Mark action COMPLETED → TERMINATED, advance to next action, set ASSIGNED → IN_PROGRESS.
    Returns (next_action_id, True) if advanced, or (None, False) if all actions done or state error.

    ``claimed_action_id`` is the action_id the verdict names; the completion
    gate refuses a verdict that names another action.
    """
    # FABRICATION GATE (canonical single point — EVERY advance path calls this):
    # refuse to mark a tool-naming action COMPLETED when its specific tool never
    # executed in the group chat.  The StatusVerifier LLM self-attests
    # "completed"/"done" and the model fabricates the tool's output (live
    # 2026-09-03: revenue agent "92% verified", zero get_api_revenue_stats
    # execution).  Reaches the group chat + agents via the session registry, so
    # it works no matter which loop (w1/w2/main) advanced.
    #
    # The refusal RE-STEERS (bounded), it does not silently fail open after one
    # hold.  Live 2026-09-05 (Trading 33204307184): the StatusVerifier claimed
    # action 1 "completed" BEFORE its google_search ever ran; the old one-shot
    # budget was spent on that first claim and the very next claim advanced an
    # action whose tool had still not executed — exactly the "force-completed by
    # a nudge" the verification contract forbids.  Now each refusal records the
    # unrun tools so the caller can steer the agent to actually call them
    # (_reuse_fab_steer_message); after _REUSE_FAB_STEER_MAX real re-steers,
    # the existing GAVE_UP terminal records a retryable failure. It must never
    # be mapped to COMPLETED just to escape a stalled conversation.
    try:
        from hartos.lifecycle_hooks import get_registered_groupchat
        _gc = get_registered_groupchat(user_prompt)
        if _gc is not None:
            _agents = list(getattr(_gc, 'agents', None) or [])
            # A question asked on a turn nobody can answer (a daemon or hive
            # turn) is never the step's output, and a re-steer only sends it
            # again.  It goes to the goal's person (Part B; the owner's
            # 2026-10-31 ruling: park, notify, resume): the step holds and
            # the goal parks.  31ec05d14 ended it GAVE_UP for retry, the
            # option the owner rejected, and each tick asked again.
            # Whose turn this is comes from the turn's OWN id, as for every
            # read below: a person's request landing on the session rewrites
            # request_id_list, which hid the daemon turn here and let it fall
            # through to GAVE_UP (rv_a146's review of 63d681956).  A goal's
            # turn carrying its card's answer for this step is a reply turn
            # (B2b): its answered question is not handed on again.
            _turn_request_id = _reuse_turn_request_id(user_prompt)
            _turn_is_a_persons = _reuse_turn_carries_a_reply(user_prompt, current_action_id)
            if (not _turn_is_a_persons
                    and str(_turn_request_id or '').startswith('daemon_')):
                _asked = window_question(
                    list(getattr(_gc, 'messages', None) or []), current_action_id,
                    recorded_answers(user_prompt, current_action_id,
                                     _reuse_action_flow(user_prompt, current_action_id)))
                if _asked is not None:
                    _reuse_hand_background_ask(user_prompt, current_action_id,
                                               _asked, prompt_id, reason,
                                               request_id=_turn_request_id)
                    return None, False
            # The person's reply to this step's open ask stands in for the
            # ask's own send (#161): a question the model returned to the
            # person instead of sending was answered all the same, so the gate
            # does not demand the send tool on the reply turn.  Only on a
            # person's turn, for an ask-only step, and only when the ask
            # reached them (a send receipt that did not fail, or text the
            # turn returned): a written "I have sent Arjun a message" with no
            # send is a fabricated send and keeps the gate (hartos-00's review
            # of c26ae7932, items 1 and 5).  The person's turn is implied: the
            # reply only exists when _reuse_seed_message captured it, which it
            # does on a genuine request only.
            _open_ask = ledger_open_ask(
                user_prompt, current_action_id,
                _reuse_action_flow(user_prompt, current_action_id))
            _ask_step = _reuse_ask_only_step(user_prompt, current_action_id, _gc)
            # A step whose WORDS name a save while its recipe field names no
            # tool (_reuse_action_declares_tool with and without the chat) is
            # a tool step, not a text step.  When it asked the person this run
            # (_reuse_asked_this_run) it is held as an ask step is: the tools
            # its words name are owed a result after the reply
            # (lifecycle_hooks.tools_owed_after_reply, the one rule), so a
            # save made before the person answered never completes it.
            # hartos-52's review: a drill step ("send 'say ball', wait for the
            # child, save the attempt") would otherwise complete on a save of
            # an attempt nobody made yet.  The hold is a person's turn's, read
            # by the turn's OWN request id (_reuse_turn_request_id: what
            # chat_agent's with_llm_context bound; the rule of a8c1e1b8f,
            # never request_id_list, which another arrival can rewrite).  On
            # any other turn (an empty id: standalone, WhatsApp, a scheduled
            # run that lost its id) nobody can answer, so the step stays
            # under the text rule, as on the parent (rv_2da7 F1).  That rule
            # refuses it only while the model has written nothing: once any
            # line is written the receipt finder still takes the save made
            # before an answer.  The parent did the same; rv_a146 finding 1,
            # pinned in the words test, open for the owner.
            # One read of "this turn may carry the person's reply" (made
            # above, before the daemon hand-off) for the hand-off, the
            # ask-step hold, this hold, the text-rule exemption and the id
            # the ask is recorded under (rv_a146 finding 3: the hold read the
            # turn's id and the other three the session's latest).
            _banked_tool = _reuse_action_declares_tool(user_prompt, current_action_id)
            _names_tool = _banked_tool or _reuse_action_declares_tool(
                user_prompt, current_action_id, _gc)
            # A tool step that asked this run, banked or named in its words:
            # on a person's turn it holds for the reply, its tools owed after
            # it.  The owner on 476bbd5d8: "when the output is a question to
            # get the job done, how can that be counted as that step is
            # done?"  Live 2026-11-24 16:44 IST, Cafe Flow: a banked
            # get_data_by_key step sent "could you tell me your name?",
            # completed on its read, and the next step asked again (the
            # tablet heard the first question 37 s late).
            # "Names a tool" for the hold is either of two things.
            # _names_tool: a tool BANKED in the recipe (whose name the words
            # may not carry at all, as in Cafe's step), or a save the words
            # name.  _named_beside_send: any tool besides the send that the
            # words name, read included, by the gate's own reader
            # (_reuse_step_referenced_tools, the list tools_owed_after_reply
            # is given) and the one spelling of "names a tool besides the
            # send" (_reuse_names_only_the_ask_tool).  The two overlap on a
            # save in the words; the second adds the read.  A step that reads
            # and then asks ("get_data_by_key: key 'child_name'; if it is
            # missing, ask the parent") with an empty recipe asked to get its
            # job done too.  It read as a text step (_names_tool never counts
            # a read from the words: rv_2da7 F2), its asking send was no
            # output, and it gave up after three "no output" steers on a
            # person's turn (rv_8693's probe, hartos-17, 2026-11-24; the
            # 11-21 speech agent banked every step of flow 0 with recipe: []).
            _referenced = _reuse_step_referenced_tools(user_prompt, current_action_id, _gc)
            _named_beside_send = not _reuse_names_only_the_ask_tool(_referenced)
            _tool_step_asked = ((_names_tool or _named_beside_send) and not _ask_step
                                and _reuse_asked_this_run(user_prompt, current_action_id, _gc))
            # A step that asked, with nothing banked (_words_asked), is under
            # the text rule on a turn nobody can answer (rv_2da7 F1).  A
            # banked step whose words name its tool stays exempt on any turn.
            _words_asked = _tool_step_asked and not _banked_tool
            _owes_after_reply = _tool_step_asked and _turn_is_a_persons
            # A step whose words name no tool is under the text rule whatever
            # it banked: the tool check and the receipt finder read only its
            # words (the 10-21 rule, lifecycle_hooks.action_own_text), so its
            # banked tools give it no receipt.  Live 2026-12-02, news agent
            # 358 step 3 banked the build run's calls, wrote nothing, and gave
            # up with no steer.  A step that names no save stays under it too
            # (F2: a read owes the sentence it answers from) unless it holds
            # for a person's reply; on a turn nobody can answer it is judged
            # as on the parent.
            _text_rule = ((not (_names_tool and _referenced) and not _owes_after_reply)
                          or (_words_asked and not _turn_is_a_persons))
            _reply = (_reuse_reply_evidence(
                          user_prompt, current_action_id,
                          list(getattr(_gc, 'messages', None) or []))
                      if ((_ask_step or _owes_after_reply) and _open_ask is not None
                          and (_open_ask.get('via') in _REUSE_ASK_REACHED_THE_PERSON
                               # A goal's question reached its person on the
                               # goal's card, and this is that card's answer.
                               or (_open_ask.get('via') == 'escalation'
                                   and _reuse_turn_carries_a_reply(
                                       user_prompt, current_action_id, card_only=True))))
                      else None)
            if _reply:
                # A tool the step names through its service name ("crawl4ai:
                # fetch ...") is owed a real result since the reply
                # (lifecycle_hooks.tools_owed_after_reply, the one rule the
                # receipt pick and the completion gate read too; owner
                # 20 Nov 2026, rv_b06b S6).  A step naming no other tool
                # owes nothing, as before.
                from hartos.lifecycle_hooks import tools_owed_after_reply
                _fab = tools_owed_after_reply(
                    _gc,
                    action_own_text(user_tasks[user_prompt].get_action(
                        current_action_id - 1)),
                    _referenced,
                    _reply.get('calls_before'),
                    steers_spent=_reuse_steers_spent(user_prompt, current_action_id))
                if _fab:
                    # The forced re-steer (#444, _reuse_tool_to_force) reads
                    # the never-called record this writes.  Without it a
                    # reply turn's owed tool was asked for in words only
                    # (live 18 Dec 2026, speech agent, a first visit: a
                    # refused lookup step took 288 s to close; the next step,
                    # on the branch below, was forced and took 13 s).
                    _reuse_fabricated_tools(user_prompt, current_action_id, _gc, _agents)
            else:
                _fab = _reuse_fabricated_tools(user_prompt, current_action_id, _gc, _agents)
                if (_fab and ((_ask_step and _turn_is_a_persons)
                              or _owes_after_reply)
                        and _reuse_window_holds_an_ask(user_prompt, current_action_id, _gc)):
                    # Its question is out and not answered yet: it holds for
                    # the person first, as before b06b29405; the tools it
                    # names are owed after the reply (rv_b06b S6).
                    _fab = [t for t in _fab if t in _REUSE_ASK_TOOLS]
                if (_owes_after_reply and not _fab
                        and _reuse_window_holds_an_ask(user_prompt, current_action_id, _gc)):
                    # Its question reached the person and they have not
                    # answered: whatever its other tools did before the
                    # answer is owed again after it, so the step records the
                    # ask and waits, the hold _reuse_completion_evidence gives
                    # an ask step.  The hold itself is the one every turn
                    # exit takes (_reuse_note_ask_and_wait), so a round that
                    # ends at the question without a verdict holds the step
                    # the same way.
                    _reuse_note_ask_and_wait(user_prompt, current_action_id, _gc)
                    return None, False
            # A step whose words name only the send, whose Assistant WROTE its
            # answer instead of sending it (#436).  The turn returns that
            # answer to the person (_reuse_synthesis_turn's held branch), so
            # it reached them, and a delivery that declares nothing is an ask
            # (#161 High 3; owner 2026-12-02, D3): the step records it via
            # 'reply' and waits for the person's reply, which closes it as
            # the reply to a sent ask does.  A re-steer only rewrote the
            # answer through a send: live 2026-12-14 21:46 IST, Einstein
            # (agent 1796072370280), a 232-word answer was refused and ~10 s
            # and two model calls later another text was sent (owner: "over
            # thinking when answer was already available").  Each bound is
            # refused as before: the send is the only tool owed and the only
            # one the words name; a person's own turn by the turn's own id;
            # the last step of its flow (a line written mid-flow is a check,
            # not the answer); the Assistant's own line, the receipt finder's
            # pair (the walker alone returns another seat's tool output).
            _written = _reuse_written_answer_stands(
                user_prompt, current_action_id, _gc, _fab, _referenced,
                _turn_request_id)
            if (_written is not None
                    and _reuse_note_ask_and_wait(
                        user_prompt, current_action_id, _gc,
                        returned_text=_written.get('content'))):
                current_app.logger.info(
                    f"[WRITTEN-ANSWER] action {current_action_id} wrote its "
                    f"answer instead of sending it; the turn returns it to "
                    f"the person and the step waits for the reply")
                return None, False
            # A step the verifier already refused, whose person has their
            # answer, is not driven on by a verdict for ANOTHER step.  Live
            # 16 Dec 2026 01:30 IST (request h91live_480c1f56, a list agent's
            # save step, a general question): 'pending', 'error', the answer
            # sent, then 'completed' naming step 2 (it judged the send).  The
            # check below read that as a claim for step 1, ordered its save,
            # and the answer was saved over the person's list and "saved"
            # sent (rv_forcedsave M1).  All of: a person's own turn; the
            # verdict names another step of the flow; this step's words name
            # no send (a step that sends may have sent its own work); the
            # verifier refused this step earlier in this window; a send
            # delivered a text after that refusal.  Nothing is left pending,
            # so the turn ends on the answer it gave (owner, 16 Dec: "the
            # turn stops without any additional rounds when a response is
            # sent").  Every other case goes on to the gate as before.  The
            # turn's exit reads the same rule and replies with that send
            # (_reuse_synthesis_turn).
            if _reuse_refused_step_has_its_answer(
                    user_prompt, current_action_id, _gc, claimed_action_id):
                current_app.logger.info(
                    f"[REUSE-VERIFY] action {current_action_id} was refused by "
                    f"the verifier, the person has their answer, and the "
                    f"verdict names another action: ending the turn on that "
                    f"answer, no tool ordered")
                return None, False
            _rk = (user_prompt, current_action_id)
            if _fab:
                _attempt = _reuse_record_tool_refusal(
                    user_prompt, current_action_id, _fab)
                if _attempt:
                    # "no real result" not "never executed": since a6fd615e5
                    # this also holds a tool that RAN and returned one of
                    # TOOL_FAILURE_RESULTS.  Live 2026-09-07 03:03:12 the
                    # refusal that fired here was exactly that case, and a log
                    # line reading "never executed" sends the next reader
                    # hunting a registration bug that is not there.
                    current_app.logger.warning(
                        f"[FABRICATED-COMPLETE] refusing to advance action "
                        f"{current_action_id}: its tool(s) {_fab} produced no real "
                        f"result (never called, or ran and returned a failure) "
                        f"— re-steering the agent to run "
                        f"them (attempt {_attempt}/{_REUSE_FAB_STEER_MAX})")
                    return None, False
                current_app.logger.error(
                    f"[FABRICATED-COMPLETE] action {current_action_id} still claims "
                    f"completion with tool(s) {_fab} producing no real result after "
                    f"{_REUSE_FAB_STEER_MAX} re-steers — recording GAVE_UP for "
                    f"retry; this action's output is NOT tool-backed")
                force_state_through_valid_path(
                    user_prompt, current_action_id, ActionState.GAVE_UP,
                    f"{reason}: missing evidence for {', '.join(_fab)}")
                return None, False
            elif _text_rule \
                    and _reuse_written_answer(_gc) is None \
                    and _reuse_output_send(user_prompt, current_action_id, _gc) is None \
                    and not (_turn_is_a_persons
                             and (_reuse_window_holds_an_ask(user_prompt, current_action_id, _gc)
                                  or _reuse_reply_evidence(
                                      user_prompt, current_action_id,
                                      list(getattr(_gc, 'messages', None) or [])))
                             and _reuse_ask_only_step(user_prompt, current_action_id, _gc)):
                # A question that reached the person is not "no output": the
                # receipt finder records it as the step's ask and the step
                # holds for the answer (the owner on 476bbd5d8).  Nor is the
                # turn that carries their answer: the answer is the step's
                # receipt, whatever else the model wrote (hartos-00's review
                # of 7043d635e: a reply turn whose only line was a note to the
                # verifier gave up and dropped the person's answer).
                # The send that delivered the step's output is its output too
                # (_reuse_output_send, the receipt finder's own rule): live
                # 2026-10-31 17:13 IST, agent 45620673143 action 3 sent its
                # confirmation and wrote nothing else.
                # SAME GATE, THE OTHER HALF OF THE EVIDENCE.  The tool check
                # above answers "did the NAMED tools execute" and says in its
                # own docstring that it never touches "prose actions that name
                # no tool".  For an action whose deliverable IS the text there
                # is nothing for it to check, so `completed` rested on the
                # model's word — for that whole class of action there was no
                # evidence gate at all.
                #
                # Measured live 2026-09-10 09:08:58-09:10:17 (agent
                # 88094979291, "summarize into exactly three bullet points"):
                # all four actions completed, unrun=none, and NOT ONE message
                # in the 12-entry group log was written by the Assistant to
                # the user — every name=Assistant entry was a verbatim echo of
                # the dispatch.  Action 3's verdict still read "Output
                # formatted successfully with exactly three bullet points."
                # No bullet points existed anywhere in that conversation.
                #
                # The same agent DID write the deliverable on the 03:37 run.
                # Same recipe, same four "completed" verdicts, opposite
                # outcome — the pipeline could not tell those runs apart.
                # This is what makes them distinguishable: evidence, not
                # variance.
                #
                # Rides the EXISTING machinery — same _reuse_resteer_counts
                # budget, same _reuse_fab_pending record, same
                # _reuse_fab_steer_message caller contract, same loud advance
                # once the budget is spent.  No prompt text and no recipe is
                # changed by this.
                _n = _reuse_resteer_counts.get(_rk, 0)
                if _n < _REUSE_FAB_STEER_MAX:
                    _reuse_resteer_counts[_rk] = _n + 1
                    _reuse_fab_pending[_rk] = [_REUSE_NO_OUTPUT_SENTINEL]
                    current_app.logger.warning(
                        f"[FABRICATED-COMPLETE] refusing to advance action "
                        f"{current_action_id}: it names no tool, so its "
                        f"deliverable is the text itself — and the group "
                        f"produced no message for the user during it "
                        f"(attempt {_n + 1}/{_REUSE_FAB_STEER_MAX})")
                    return None, False
                current_app.logger.error(
                    f"[FABRICATED-COMPLETE] action {current_action_id} still "
                    f"claims completion with no output produced after "
                    f"{_REUSE_FAB_STEER_MAX} re-steers — recording GAVE_UP for "
                    f"retry; this action's output does NOT exist")
                force_state_through_valid_path(
                    user_prompt, current_action_id, ActionState.GAVE_UP,
                    f"{reason}: no user-visible result")
                return None, False
        else:
            # NO GROUP CHAT = NO EVIDENCE.  Every check above reads the group
            # chat, so with _gc None no completion can be grounded. This path
            # now fails closed as GAVE_UP, leaving the action retryable instead
            # of moving the pointer on the model's word alone.
            #
            # Measured 2026-09-11 on the installed build: agent 25214546249
            # reached "[REUSE] All 9 actions completed" (20:13:26) with a
            # clean `unrun=[]` verdict on 8 of its 9 actions and NO verdict
            # line at all for action 9 (watermark 20:13:17 -> watermark for
            # action 10 at 20:13:26).  Agent 53803955119 did the same on
            # actions 5 and 6, 1-2s apart.  The force/stuck-loop guard fired
            # zero times in that window, so these were not force-completions;
            # they were advances past a gate that never ran.
            current_app.logger.error(
                f"[FAB-GUARD] action {current_action_id} has no registered "
                f"group chat, so the fabrication gate cannot read unverified "
                f"evidence — recording GAVE_UP for retry")
            force_state_through_valid_path(
                user_prompt, current_action_id, ActionState.GAVE_UP,
                f"{reason}: evidence conversation unavailable")
            return None, False
    except Exception as _fg_err:
        # WARNING, not debug.  The shipped app emits nothing below INFO
        # (measured 2026-09-11: 0 DEBUG lines across 12 rotated gui_app.log
        # files), so at debug level this branch could fire on every advance
        # and leave no trace — "advance-gate skipped" appeared 0 times, which
        # was equally consistent with "never fired" and "fired and filtered".
        # A safety gate that fails open must say so at a level that is read.
        current_app.logger.error(
            f"[FAB-GUARD] action {current_action_id} gate failed "
            f"({_fg_err!r}) — recording GAVE_UP for retry")
        force_state_through_valid_path(
            user_prompt, current_action_id, ActionState.GAVE_UP,
            f"{reason}: evidence gate error")
        return None, False
    # Project the deterministic fabrication gate's proof into the ONE lifecycle
    # completion boundary.  The model verdict chooses when to inspect; it never
    # writes success itself.  If the proof cannot be localized in the canonical
    # GroupChat, fail truthfully instead of synthesizing intermediate states.
    evidence = _reuse_completion_evidence(
        user_prompt, current_action_id, _gc)
    if not evidence:
        # An ask-only step whose question is out holds for the person
        # instead of giving up (#161): the live walk of 2026-10-30 recorded
        # GAVE_UP here and asked the person again.  On a person's turn only
        # (Critical 2), by the turn's own id as the receipt finder reads it.
        # Not a goal's card-answer turn (B2b): held here, its ask stays open
        # and every tick would offer the answer again, unbounded; it gives up.
        if (_reuse_request_is_a_person(_reuse_turn_request_id(user_prompt))
                and _reuse_ask_only_step(user_prompt, current_action_id, _gc)
                and ledger_open_ask(user_prompt, current_action_id,
                                    _reuse_action_flow(user_prompt, current_action_id))):
            _reuse_wait_for_the_person(user_prompt, current_action_id, reason)
            return None, False
        current_app.logger.error(
            f"[REUSE-VERIFY] action {current_action_id} passed the fabrication "
            f"gate but has no canonical receipt in its dispatch window; "
            f"recording GAVE_UP for retry")
        force_state_through_valid_path(
            user_prompt, current_action_id, ActionState.GAVE_UP,
            f"{reason}: canonical receipt unavailable")
        return None, False

    if get_action_state(user_prompt, current_action_id) != \
            ActionState.STATUS_VERIFICATION_REQUESTED:
        if not safe_set_state(
                user_prompt, current_action_id,
                ActionState.STATUS_VERIFICATION_REQUESTED,
                f"{reason}: verifier returned terminal verdict"):
            return None, False
    # A verdict naming ANOTHER action of the flow completes nothing (the gate
    # below refuses it).  The refusal used to end the walk: LIVE 2026-10-31
    # 14:00:59, agent 54 (three actions) for 10202, "Refusing completion of
    # action 1 ... the verdict names action 2", "Cannot advance action 1 ...
    # aborting advance", and the person got a recap instead of the next step.
    # Ask the verifier again, through the same pending record as every other
    # refusal re-steer but on its own per-run budget (_reuse_reask_counts);
    # once that is spent the gate refuses as before and the turn ends.
    _named = verdict_names_another_action(
        user_prompt, current_action_id, claimed_action_id)
    if _named is not None:
        _rk = (user_prompt, current_action_id)
        _n = _reuse_reask_counts.get(_rk, 0)
        if _n < _REUSE_FAB_STEER_MAX:
            _reuse_reask_counts[_rk] = _n + 1
            _reuse_fab_pending[_rk] = [_REUSE_OTHER_ACTION_SENTINEL, _named]
            current_app.logger.warning(
                f"[REUSE-VERIFY] the verdict for action {current_action_id} "
                f"names action {_named}; asking the verifier to judge action "
                f"{current_action_id} again (attempt {_n + 1}/"
                f"{_REUSE_FAB_STEER_MAX})")
            return None, False
    ok1 = commit_verified_action_completion(
        user_prompt, current_action_id, evidence,
        f"{reason}: evidence-backed completion",
        claimed_action_id=claimed_action_id,
        steers_spent=_reuse_steers_spent(user_prompt, current_action_id),
        **_reuse_early_send_terms(user_prompt))
    ok2 = ok1 and safe_set_state(
        user_prompt, current_action_id, ActionState.TERMINATED,
        f"{reason}: done")
    if not ok1 or not ok2:
        # Check actual state — if already TERMINATED, idempotent (safe to advance).
        # If stuck in ERROR or another state, don't advance — ledger would desync.
        actual = get_action_state(user_prompt, current_action_id)
        if actual != ActionState.TERMINATED:
            current_app.logger.error(
                f"[REUSE] Cannot advance action {current_action_id}: "
                f"state is {actual.value}, not TERMINATED — aborting advance")
            return None, False
        current_app.logger.info(
            f"[REUSE] Action {current_action_id} already TERMINATED (idempotent)")

    current_app.logger.info(f'[REUSE] Action {current_action_id} TERMINATED, advancing')
    # BEFORE the pointer and the watermark move -- this is the last moment
    # the finished action's evidence can still be scoped correctly.
    _stamp_action_result_vacuity(user_prompt, current_action_id)
    next_id = current_action_id + 1
    user_tasks[user_prompt].current_action = next_id
    # Stamp the evidence watermark HERE, where the advance moves
    # current_action, so the window and the action id cannot disagree (the
    # run boundary's rewind stamps in _reuse_start_run).
    _stamp_action_evidence_watermark(user_prompt)

    if next_id > len(user_tasks[user_prompt].actions):
        current_app.logger.info(f'[REUSE] All {len(user_tasks[user_prompt].actions)} actions completed')
        # Meter the COMPLETED replay into the owning goal's spark ledger —
        # the daemon's completion gate closes goals on transacted spark only
        # (charged on finished work, never at dispatch). Mirrors the CREATE
        # charge in create_recipe._save_flow_recipe.
        if prompt_id is not None:
            try:
                from integrations.agent_engine.budget_gate import charge_goal_work_completed
                charge_goal_work_completed(
                    prompt_id, len(user_tasks[user_prompt].actions) or 1)
            except Exception as _spark_err:
                current_app.logger.debug(
                    f'[REUSE] completed-work spark charge skipped: {_spark_err}')
        _reuse_note_flow_finished(user_prompt, prompt_id)
        return None, False

    _start_reuse_action(user_prompt, next_id, f"{reason}: next")
    return next_id, True


def _reuse_request_is_a_person(request_id):
    """The sole authority on "is this a person's turn", as CREATE's resume
    reads it; an unreadable classifier reads False, which holds a step rather
    than closing it.  One copy of the rule, core.agent_tools
    .is_a_persons_request, which the camera and screen tools read too."""
    from core.agent_tools import is_a_persons_request
    return is_a_persons_request(request_id)


def _reuse_turn_carries_a_reply(user_prompt, action_id, card_only=False):
    """Whether this turn may carry the person's reply to ``action_id``: a
    person's own turn (by the turn's OWN id), or a goal's turn carrying their
    card's answer for THIS step (_reuse_seed_message captured it under
    CARD_ANSWER_KEY).  ``card_only``: the second alone.  The one read where
    a reply may be a step's receipt (hartos-84 ruling 08:20Z, B2b: four
    inline copies judged a goal's turn by its daemon id).  Any other goal
    turn, or a later step of the same turn, reads as before."""
    pending = _reuse_pending_reply.get(user_prompt) or {}
    from_a_card = (pending.get('action_id') == action_id
                   and str(pending.get('request_id') or '').startswith(CARD_ANSWER_KEY))
    if card_only or from_a_card:
        return from_a_card
    return _reuse_request_is_a_person(_reuse_turn_request_id(user_prompt))


def _reuse_session_ledger(user_prompt):
    """The ledger this session already holds in memory: the Action's own
    (set_ledger), else the one registered for auto-sync.  Not
    ``user_ledgers.get`` on the common path: that cache's miss path runs
    load_user_ledger from disk under the cache's one lock, and a read on
    every turn serialised a retry storm behind it (10 arrivals, 54 s, three
    of them then ran once the held turn ended;
    tests/unit/test_turn_runs_on_its_own_model.py).  The common path returns
    the Action's ledger before any registry read; the registered-ledger
    fallback here, and ledger_open_ask / person_waits_on, read the lifecycle
    registry, whose own miss path is loader-backed too."""
    ledger = getattr(user_tasks.get(user_prompt), 'ledger', None)
    if ledger is not None:
        return ledger
    try:
        from hartos.lifecycle_hooks import get_registered_ledger
        return get_registered_ledger(user_prompt)
    except Exception:
        return None


def _reuse_flow_evidence(user_prompt, flow):
    """What this run of ``flow`` recorded, for the flow-goal judge, from the
    run's ledger (never the group chat, whose trims drop a run that spans
    several turns; hartos-7a): ``(observed, steps)``.  ``observed`` holds what
    happened: the person's recorded answers (lifecycle_hooks.recorded_answers,
    the one record of a reply) and each step's verified result.  ``steps``
    holds what the agent set out to do, apart, because a step's own text
    restates the goal and must never count as evidence it was met (review of
    f9951c0d2).

    This run only.  The ledger task outlives runs: record_user_answer keeps
    every run's answers on it (the reply checks and window scans read them
    all, by design), and a re-run cannot overwrite a COMPLETED task's result.
    Live 2026-11-23 the judge quoted a 10-day-old answer twice, once as an
    answer and once as step 1's result, said "not met", and the flow ran
    again ("i keep seeing super arjun").  So an answer counts when it is
    stamped at or after the session's run_started_at (Action), and a result
    when its task is COMPLETED and completed it at or after that moment; an
    unreadable time is left out.  With no Action for the session nothing marks
    a run, and the evidence reads as before (hartos-94 + hartos-e1, 11-23)."""
    from hartos.lifecycle_hooks import recorded_answers, _recorded_answer_entries
    ledger = _reuse_session_ledger(user_prompt)
    run_started_at = getattr(user_tasks.get(user_prompt), 'run_started_at', None)
    observed, steps, left_out = [], [], 0
    for key, task in list((getattr(ledger, 'tasks', None) or {}).items()):
        if not str(key).startswith('action_') or not str(key)[7:].isdigit():
            continue
        action_id = int(str(key)[7:])
        if _reuse_action_flow(user_prompt, action_id) != flow:
            continue
        steps.append((action_id, f"step {action_id}: {str(getattr(task, 'description', '') or '')[:200]}"))
        if run_started_at is None:
            answers = recorded_answers(user_prompt, action_id, flow)
        else:
            answers = []
            for entry in _recorded_answer_entries(user_prompt, action_id, flow):
                if _reuse_in_this_run(entry.get('timestamp'), run_started_at):
                    answers.append(str(entry.get('answer')))
                else:
                    left_out += 1
        for answer in answers:
            observed.append((action_id, f"person answered at step {action_id}: {str(answer)[:400]}"))
        result = getattr(task, 'result', None)
        if result not in (None, ''):
            status = getattr(task, 'status', None)
            if run_started_at is None or (
                    str(getattr(status, 'value', status)) == 'completed'
                    and _reuse_in_this_run(getattr(task, 'completed_at', None),
                                           run_started_at, naive_is_local=True)):
                observed.append((action_id, f"step {action_id} result: {str(result)[:400]}"))
            else:
                left_out += 1
    if left_out:
        _ctx_safe_log('info', f'[FLOW-EVIDENCE] {user_prompt}: flow {flow} judged without '
                              f'{left_out} answer(s)/result(s) from before this run '
                              f'(or with no readable time)')
    return ('\n'.join(text for _, text in sorted(observed, key=lambda x: x[0])),
            '\n'.join(text for _, text in sorted(steps)))


def _reuse_in_this_run(stamp, run_started_at, naive_is_local=False):
    """True when the ISO time ``stamp`` is at or after ``run_started_at`` (an
    aware UTC datetime): parsed times compare, never their text.  A stamp
    without a zone is this machine's local time when ``naive_is_local`` (the
    ledger's completed_at, datetime.now()), else unreadable; an unreadable or
    missing stamp is not this run's."""
    if not stamp:
        return False
    try:
        when = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return False
    if when.tzinfo is None:
        if not naive_is_local:
            return False
        when = when.astimezone(timezone.utc)
    return when >= run_started_at


def _reuse_flow_persona(prompt_id, flow):
    """The persona flow number ``flow`` of this agent belongs to (its prompt
    file's 'flows'); None when there is no such flow.  Raises when the file
    cannot be read: both callers keep their own never-fail handling."""
    with open(helper_fun.safe_prompt_path(prompt_id), 'r', encoding='utf-8') as f:
        flows = (json.load(f) or {}).get('flows') or []
    return (flows[flow] or {}).get('persona') if 0 <= flow < len(flows) else None


def _reuse_note_run_started(user_prompt):
    """The first step of a run of this session's flow is starting (cold or
    warm, _start_reuse_action): stamp the run's start, so a move made while
    it runs outlives that run's verdict (core.flow_progress.note_run_started;
    hartos-16, 11-07: a stamp taken only when the session was built went
    stale on warm runs).  Never fails the start."""
    try:
        from core.flow_progress import note_run_started
        user_id, _sep, prompt_id = str(user_prompt).rpartition('_')
        flow = _reuse_action_flow(user_prompt, 1)
        persona = _reuse_flow_persona(prompt_id, flow)
        if persona and user_id:
            note_run_started(user_id, prompt_id, persona, flow)
    except Exception as e:
        _ctx_safe_log('warning', f'[REUSE] run start for {user_prompt} not kept: {e}')


def _reuse_note_flow_finished(user_prompt, prompt_id):
    """Every action of this person's flow completed on evidence: keep that,
    with what the run recorded, for the judge at their next run's start
    (core.flow_progress; owner 2026-11-03: "When its goal is met").  Only a
    person's own turn counts: a daemon tick that finishes the flow is not the
    person's evidence (hartos-7a).  Whose turn it is, and the request the
    record names, come from the turn's OWN id (_reuse_turn_request_id): a
    daemon tick landing on the session rewrites its latest id while the
    person's turn runs (rv_far's review of daf2b8cbe).  A turn bound with
    an empty id reads the session's latest id here, as before.  Never fails
    the turn."""
    suffix = f'_{prompt_id}'
    turn_request_id = _reuse_turn_request_id(user_prompt) or request_id_list.get(user_prompt)
    if prompt_id is None or not str(user_prompt).endswith(suffix) \
            or not _reuse_request_is_a_person(turn_request_id):
        return
    try:
        from core.flow_progress import record_flow_finished
        flow = _reuse_action_flow(user_prompt, 1)
        # The persona is the flow's own: the record is judged against that
        # persona's flows whoever's turn comes next (review of f9951c0d2).
        persona = _reuse_flow_persona(prompt_id, flow)
        observed, steps = _reuse_flow_evidence(user_prompt, flow)
        record_flow_finished(str(user_prompt)[:-len(suffix)], prompt_id, flow, persona,
                             turn_request_id, observed, steps)
        current_app.logger.info(f'[REUSE] flow {flow} finished for {user_prompt}; judged at the next run')
    except Exception as e:
        current_app.logger.warning(f'[REUSE] flow-finished record for {user_prompt} not kept: {e}')


def _reuse_settle_person_flow(user_id, prompt_id, user_prompt):
    """At a person's run start: judge the flows they finished since their
    last run and move them (core.flow_progress.settle: a model call only
    when a finished run waits), then, when their place differs from the
    flow this warm session was built for (a goal met, or a therapist's
    move), drop the session so the cold path builds the right flow.  Only
    the builders read the place, and a warm session would replay the old
    flow from action 1 (hartos-7a).  Never fails the turn."""
    if not _reuse_person_turn(user_prompt):
        return
    try:
        from core.flow_progress import settle
        with open(helper_fun.safe_prompt_path(prompt_id), 'r', encoding='utf-8') as f:
            flows = (json.load(f) or {}).get('flows') or []
        flow = settle(user_id, prompt_id, flows,
                      _reuse_place_persona(user_id, prompt_id, _reuse_agent_personas(prompt_id)))
        if (flow is None or user_prompt not in user_agents
                or _reuse_session_ledger(user_prompt) is None):
            return
        loaded = _reuse_action_flow(user_prompt, 1)
        if loaded != flow:
            # Every cache the builders fill for this session; user_journey
            # stays, so the cold path does not ask the persona again
            # (review of f9951c0d2).
            for cache in (user_agents, user_tasks, recipes, time_actions, user_ledgers,
                          user_delegation_bridges):
                cache.pop(user_prompt, None)
            for key in [k for k in list(_reuse_pending_counts) if k[0] == user_prompt]:
                _reuse_pending_counts.pop(key, None)
            current_app.logger.info(
                f'[REUSE] {user_prompt} moves from flow {loaded} to flow {flow}; session rebuilt')
    except Exception as e:
        current_app.logger.warning(f'[REUSE] flow settle for {user_prompt} skipped: {e}')


def _reuse_run_flow(user_id, prompt_id):
    """The flow this person's current run was built for, for code that files
    into the run's recipe (a VLM step, a relearned step that can land after
    the run ended): its ledger tasks carry it (recipe_flow_id).  Not the
    person's stored place, which can move while the run goes on (a goal met,
    a therapist's move), and a step must land in the flow that made it
    (hartos-7a).  With no run ledger, get_flow_number, as before."""
    user_prompt = f'{user_id}_{prompt_id}'
    if _reuse_session_ledger(user_prompt) is not None:
        action_id = getattr(user_tasks.get(user_prompt), 'current_action', 1) or 1
        return _reuse_action_flow(user_prompt, action_id)
    return get_flow_number(user_id, prompt_id)[0]


def _reuse_action_flow(user_prompt, action_id):
    """The recipe flow this session's action belongs to, for the ledger's
    flow-tagged records (record_user_answer, record_ask_delivered): the
    ledger task's recipe_flow_id, 0 when unset."""
    try:
        ledger = _reuse_session_ledger(user_prompt)
        task = ledger.tasks.get(f'action_{action_id}') if ledger else None
        flow = getattr(task, 'recipe_flow_id', None)
        if flow is None and isinstance(getattr(task, 'context', None), dict):
            flow = task.context.get('recipe_flow_id')
        return int(flow) if flow is not None else 0
    except Exception:
        return 0


def _reuse_step_referenced_tools(user_prompt, action_id, group_chat):
    """The registered tools this step's own WORDS name (action_own_text and
    action_named_tools, the readers the fabrication gate and the receipt
    finder share: the 2026-10-21 rule); [] when unreadable."""
    try:
        task = user_tasks.get(user_prompt)
        text = action_own_text(task.get_action(int(action_id) - 1)).lower() if task else ''
        agents = list(getattr(group_chat, 'agents', None) or [])
        return list(_reuse_registered_and_referenced_tools(agents, text)[1])
    except Exception:
        return []


def _reuse_names_only_the_ask_tool(referenced):
    """The one spelling of "names no tool other than send_message_to_user"."""
    return not (set(referenced or ()) - _REUSE_ASK_TOOLS)


def _reuse_ask_only_step(user_prompt, action_id, group_chat, returned_text=None):
    """A step that waits for the person and whose words name no tool other
    than send_message_to_user: the one shape whose ask is its own delivery
    and whose completion a reply may supply (#161).  A step naming any
    other tool keeps needing that tool's receipt.

    It waits when THIS run asked the person: an ask recorded for it is
    still open, or its window holds a send that asks
    (lifecycle_hooks.send_is_ask, which also reads this run's verdict), or
    its written answer reached the person as the ask.  A written answer is
    the ask on this run's 'pending' verdict (the verifier says the step
    waits; owner 2026-12-01, "it's the verifiers job"), or when the turn
    returns it (``returned_text``) for a step whose words name the send tool:
    a delivery that declares nothing is an ask, as send_is_ask reads an
    undeclared send (#161 High 3).  The owner on 476bbd5d8: a question is
    never the step done.  A saved "can run without the user" flag no longer
    decides it (owner 2026-12-02, D3: the two are one coin); this run's
    verdict and returned text took the place the flag held before
    _reuse_ask_index's written_counts rule (rv_d3wa, option A-prime).  The
    drive (_reuse_runs_alone) still reads sends only: for a prose step
    'pending' also means "not done yet" (review of 31ec05d14).

    A tool the step's words name only through its service name ("crawl4ai:
    fetch ...", lifecycle_hooks.service_named_functions) leaves it an ask
    step, as before b06b29405: it holds for the person's reply, and the reply
    completes it only once that tool has really run after the reply
    (lifecycle_hooks.tools_owed_after_reply).  Owner 20 Nov 2026, option (b)
    of rv_b06b S6; agents 1794818852965 and 1795013039459, step 2."""
    referenced = _reuse_step_referenced_tools(user_prompt, action_id, group_chat)
    if referenced:
        try:
            from hartos.lifecycle_hooks import service_named_functions
            text = action_own_text(user_tasks[user_prompt].get_action(int(action_id) - 1))
            if text:
                referenced = (set(referenced)
                              - set(service_named_functions(text, referenced)))
        except Exception as e:
            logger.debug("action %s: service-named tools not read: %s", action_id, e)
    if not _reuse_names_only_the_ask_tool(referenced):
        return False
    if _reuse_asked_this_run(user_prompt, action_id, group_chat):
        return True
    messages = list(getattr(group_chat, 'messages', None) or [])
    dispatch_index = _reuse_latest_dispatch_index(messages, action_id)
    written_counts = (_reuse_verdict_is_pending(group_chat)
                      or (returned_text is not None and SEND_TOOL in referenced))
    return bool(written_counts and dispatch_index is not None and _reuse_ask_index(
        group_chat, messages, dispatch_index, True, returned_text=returned_text))


def _reuse_asked_this_run(user_prompt, action_id, group_chat):
    """THIS run asked the person: an ask recorded for the step is still open,
    or its window holds a send that asks (_reuse_window_holds_an_ask).  One
    spelling, read by _reuse_ask_only_step and by the fabrication gate for a
    step that names a save in its words (rv_2da7's review of 2da7dbd88, F3:
    the gate had its own copy)."""
    return bool(ledger_open_ask(user_prompt, action_id,
                                _reuse_action_flow(user_prompt, action_id))
                or _reuse_window_holds_an_ask(user_prompt, action_id, group_chat))


def _reuse_runs_alone(user_prompt, action_id, group_chat):
    """The step runs without the person THIS run: its window holds no
    question that reached them.  Owner 2026-12-02 (D3): running alone and
    asking the person are two sides of one coin, so a saved "can run without
    the user" flag no longer decides it; it disagreed with what the build
    run did in 63 of 637 saved steps.  hartos-00's review of 7043d635e
    (critical): a step that asked kept being driven, so every round posted
    the nudge, the under-report escape was only refused, and the hold was
    never reached (13 steers for a model that asks once; a model that
    re-sends when nudged sent the person the same question 25 times).  A
    step that asked gets no nudge and no escape, and the no-driver break
    ends the turn, where the exit hook holds it.

    "Asked" is the send's own declaration in THIS turn's window
    (lifecycle_hooks.window_asked from the latest dispatch), never this
    run's verdict.  Review of 31ec05d14 (critical, option A agreed by
    hartos-c9 and the reviewer): 'pending' is also a 'yes' step's plain
    "not done yet", and reading it as a question made a declared progress
    line ("One moment, I am reading item 2") the step's question, so the
    step lost its nudge and its tool never ran.  The under-report escape
    keeps its own verdict-aware ask check (_reuse_window_holds_an_ask)."""
    messages = list(getattr(group_chat, 'messages', None) or [])
    dispatch_index = _reuse_latest_dispatch_index(messages, action_id)
    return dispatch_index is None or not window_asked(
        messages[dispatch_index:], action_id,
        recorded_answers(user_prompt, action_id,
                         _reuse_action_flow(user_prompt, action_id)))


def _reuse_window_holds_an_ask(user_prompt, action_id, group_chat):
    """This step's dispatch window holds a send that reached the person as
    its ask (_reuse_ask_index: a send that asks)."""
    messages = list(getattr(group_chat, 'messages', None) or [])
    dispatch_index = _reuse_latest_dispatch_index(messages, action_id)
    return dispatch_index is not None and _reuse_ask_index(
        group_chat, messages, dispatch_index, written_counts=False) is not None


def _reuse_step_names_the_ask_tool(user_prompt, action_id, group_chat):
    """The step's own words name send_message_to_user: it declared an ask, so
    a question the model WROTE instead of sending is still its ask.  A
    step naming no tool ("Respond to user") is an output step: its written
    answer is its output, not a question, outside a pending verdict
    (hartos-f9's review of b9edfd90a, Critical 1 and High 3)."""
    return SEND_TOOL in _reuse_step_referenced_tools(
        user_prompt, action_id, group_chat)


def _reuse_person_turn(user_prompt):
    """This turn is a person's: the request id the session is serving is
    genuine.  Every #161 ask record, hold and resume is gated on it: a
    daemon, hive or timer turn records no ask and resumes nothing here.  The
    owner ruled 2026-10-31 that such a turn's question goes to the goal's
    owner through the goal (pause_goal; parts B1-B3, not built yet);
    meanwhile its question still never completes the step (window_asked)."""
    return _reuse_request_is_a_person(request_id_list.get(user_prompt))


def _reuse_turn_request_id(user_prompt):
    """The request id of the turn this code runs in: what chat_agent's
    with_llm_context bound (core.llm_outbound_logger.turn_request_id reads
    the same binding; the rule of a8c1e1b8f).  request_id_list holds the
    session's LATEST id, which another arrival can rewrite while this turn
    still runs, so it is read only where no turn is bound at all (code run
    outside chat_agent), as before.  An empty id that IS bound stays empty:
    that turn is nobody's, whatever landed on the session since.

    The fabrication gate's one read of whose turn this is
    (_advance_reuse_action; rv_a146's review of a146c71e8, finding 3), and
    the receipt finder's ask branch and the hold after the gate read it too
    (_reuse_completion_evidence, _advance_reuse_action; rv_reuse2's review of
    063325b58), and the turn exit and the flow-finished record
    (_reuse_note_ask_and_wait, _reuse_note_flow_finished; rv_far's review of
    daf2b8cbe).  _reuse_settle_person_flow, at a person's run start, still
    reads _reuse_person_turn."""
    from core.llm_outbound_logger import turn_request_id
    bound = turn_request_id(unbound=None)
    return request_id_list.get(user_prompt) if bound is None else bound


def _reuse_verdict_is_pending(group_chat):
    """The latest StatusVerifier verdict in the tail says the step waits."""
    verdict = _reuse_latest_verdict(group_chat)
    return bool(verdict) and str(verdict.get('status', '')).lower() == 'pending'


def _reuse_send_text(messages, call_id):
    """The ``text`` argument of the send_message_to_user call ``call_id``
    (the question the person was sent), or None.  The real tool's argument
    is ``text`` (core/agent_tools.py); this read ``message``, the name the
    #161 test fixture's stand-in used, so a live ask was recorded with no
    question and a turn with no request id got the generic line back.  One
    reader: lifecycle_hooks.sent_text."""
    return sent_text(messages, call_id)


def _reuse_ask_index(group_chat, messages, dispatch_index, written_counts,
                     returned_text=None):
    """The question the person got after this step's dispatch, as
    (index, via, question), or None.

    'send': the latest non-failed send_message_to_user receipt that asks
    (lifecycle_hooks.send_is_ask, with this run's verdict; the question is
    the call's message), since a step's declared deliveries are its output
    whatever was saved for it (owner 2026-12-02, D3).  Else, only when ``written_counts`` (a pending
    verdict, or a step whose words name the send tool): 'reply' when this
    exit returns text to the person (``returned_text``, the last message),
    else 'written', the step's written answer.  None when nothing reached the
    person as an ask: a written answer on a completed verdict of a step
    naming no tool is that step's OUTPUT, and the parent's prose path reads
    it (Critical 1).  Only 'send' and 'reply' may later stand in for the send
    (_REUSE_ASK_REACHED_THE_PERSON)."""
    from core.constants import tool_reply_failed
    call_fn = _reuse_call_id_to_tool_name([messages])
    verdict = _reuse_latest_verdict(group_chat)
    for idx in range(len(messages) - 1, dispatch_index, -1):
        m = messages[idx] or {}
        if m.get('role') != 'tool':
            continue
        responses = m.get('tool_responses')
        for result in (responses if isinstance(responses, list) and responses else [m]):
            if not isinstance(result, dict):
                continue
            call_id = result.get('tool_call_id') or m.get('tool_call_id')
            body = str(result.get('content') or m.get('content') or '')
            if (call_fn.get(call_id) == SEND_TOOL
                    and send_delivered(body)
                    and send_is_ask(messages, call_id, verdict)):
                return idx, 'send', _reuse_send_text(messages, call_id)
    if not written_counts:
        return None
    if returned_text and len(messages) - 1 > dispatch_index:
        return len(messages) - 1, 'reply', returned_text
    written = _reuse_written_answer(group_chat)
    if written is not None:
        for idx in range(len(messages) - 1, dispatch_index, -1):
            if messages[idx] is written:
                return idx, 'written', (written or {}).get('content')
    return None


def _reuse_latest_dispatch_index(messages, action_id):
    """The index of this action's latest dispatch marker in ``messages``, or
    None: lifecycle_hooks.latest_dispatch_index, the one copy (the receipt
    finder, the ask readers and the verdict-words reader share it)."""
    return latest_dispatch_index(messages, action_id)


def _reuse_reply_evidence(user_prompt, action_id, messages):
    """The user_reply evidence for an ask-only step when THIS turn carries the
    person's reply to an earlier ask (#161), else None.  The reply is the one
    _reuse_seed_message captured for this step, in a request other than the
    open ask's; the evidence points at the seed by exact content."""
    pending = _reuse_pending_reply.get(user_prompt) or {}
    if pending.get('action_id') != action_id:
        return None
    flow = _reuse_action_flow(user_prompt, action_id)
    ask = ledger_open_ask(user_prompt, action_id, flow)
    if not ask or str(ask.get('request_id') or '') == str(pending.get('request_id') or ''):
        return None
    for idx in range(len(messages) - 1, -1, -1):
        m = messages[idx] or {}
        if m.get('role') == 'user' and m.get('content') == pending.get('seed_text'):
            return {'message_index': idx, 'kind': 'user_reply',
                    'request_id': pending['request_id'],
                    'reply': pending['reply'], 'flow': flow,
                    'calls_before': pending.get('calls_before')}
    return None


def _reuse_reply_receipt(user_prompt, action_id, group_chat, action_text,
                         referenced, messages):
    """(reply, owed) for this step on this turn: the person's reply as its
    evidence (_reuse_reply_evidence, or None) and the tools its words name
    that have not run since that reply (lifecycle_hooks.tools_owed_after_reply,
    the gate's own rule).  The reply is the step's receipt only when nothing
    is owed.  One copy for the receipt finder's ask-step branch and its held
    tool step (hartos-17's review of 8693955ef, minor)."""
    reply = _reuse_reply_evidence(user_prompt, action_id, messages)
    if not reply:
        return None, []
    from hartos.lifecycle_hooks import tools_owed_after_reply
    return reply, tools_owed_after_reply(
        group_chat, action_text, referenced, reply.get('calls_before'),
        steers_spent=_reuse_steers_spent(user_prompt, int(action_id)))


def _reuse_record_ask_in_window(user_prompt, action_id, group_chat, messages,
                                dispatch_index, written_counts, returned_text=None,
                                request_id=None):
    """True when this step's dispatch window holds the question the person
    got (_reuse_ask_index), recording it as the step's ask with how it
    reached them and its text; a no-op while one is already open, so the
    oldest ask stays the one a reply answers.  ``request_id``: the asking
    turn's own id when the caller holds it (the fabrication gate and the
    receipt finder, _reuse_turn_request_id); without it the session's latest
    id, as before."""
    if dispatch_index is None:
        return False
    found = _reuse_ask_index(group_chat, messages, dispatch_index, written_counts,
                             returned_text=returned_text)
    if found is None:
        return False
    ask_idx, via, question = found
    record_ask_delivered(user_prompt, action_id,
                         request_id_list.get(user_prompt) if request_id is None else request_id,
                         ask_idx, _reuse_action_flow(user_prompt, action_id),
                         via=via, question=question,
                         calls_before_ask=_reuse_calls_before_ask(
                             messages, dispatch_index, ask_idx))
    return True


def _reuse_calls_before_ask(messages, dispatch_index, ask_idx):
    """The tool-call ids made in this step's dispatch window before the
    assistant message that asked, sorted.

    ``dispatch_index`` is this step's latest dispatch: a call before it
    belongs to an earlier step, or an earlier run of this one, and did not
    lead to this question.  Counting it let a drill complete on the child's
    reply with no attempt saved: action 1 saved the name, the drill asked,
    and that save stood in for the drill's own (hartos-17's review of
    8693955ef, MUST 1).
    ``ask_idx`` is where the question reached the person (_reuse_ask_index):
    a send's result, or the text that was the ask.  For a send, the message
    that asked is the assistant message carrying that send's call; a call in
    the same message did not lead to the question (it ran beside it), so it
    is not before it.  Their results stand after the reply
    (lifecycle_hooks.record_ask_delivered, tools_owed_after_reply): the read
    that found no name is why the step asked, and owing it again would read
    nothing again and ask again (hartos-17's review, 2026-11-24).  A call
    after the ask (hartos-52's drill: an attempt saved before the child
    tried) is not here, so it stays owed."""
    start = max(dispatch_index, 0)
    end = ask_idx
    m = messages[ask_idx] if 0 <= ask_idx < len(messages) else None
    if isinstance(m, dict) and m.get('role') == 'tool':
        responses = m.get('tool_responses')
        ids = {r.get('tool_call_id') for r in (responses if isinstance(responses, list)
                                               and responses else [m])
               if isinstance(r, dict) and r.get('tool_call_id')}
        for idx in range(ask_idx - 1, start - 1, -1):
            calls = (messages[idx] or {}).get('tool_calls') or []
            if any((tc or {}).get('id') in ids for tc in calls):
                end = idx
                break
    return sorted(_reuse_present_call_ids([messages[start:max(end, start)]]))


def _reuse_wait_for_the_person(user_prompt, action_id, reason):
    """Hold an ask-only step whose question is out and unanswered through the
    canonical wait (mark_action_waiting_for_user: ledger BLOCKED with
    blocked_reason input_required, ActionState PENDING), the one readers of
    ACTION_STATES_AWAITING_USER see, instead of GAVE_UP or a re-steer at
    this hold.  A genuine next turn resumes it first (_reuse_held_step_gate);
    any other turn leaves it held and answers waiting_for_person_reply."""
    held = mark_action_waiting_for_user(
        user_prompt, action_id, "waiting for the person's reply",
        flow=_reuse_action_flow(user_prompt, action_id),
        asked_in=request_id_list.get(user_prompt))
    current_app.logger.info(
        f"[REUSE-WAIT] action {action_id} holds for the person's reply "
        f"({reason}); wait {'taken' if held else 'already held or refused'}")
    return held


def _reuse_hand_background_ask(user_prompt, action_id, asked, prompt_id, reason,
                               request_id=None):
    """A background step's question (Part B): record it as asked via the
    escalation, hold the step through the canonical wait, and park its goal
    with its person told once (_reuse_park_for_its_person).

    ``request_id``: the asking turn's own id, which names the goal to park
    (the fabrication gate and the turn exit pass _reuse_turn_request_id: with
    the session's latest id, a person's request that landed meanwhile named
    no goal, so nothing was parked and the ask was recorded under the
    person's turn).  Without it the session's latest id, as before.

    Never recorded as delivered (hartos-c9's condition 1): measured on the
    owner's desktop 2026-11-02, a background goal's REUSE session runs as an
    agent row (agent_27130929014_0), so the step's send reached no one; the
    escalation's notice is the delivery."""
    index, question = asked
    flow = _reuse_action_flow(user_prompt, action_id)
    if request_id is None:
        request_id = request_id_list.get(user_prompt)
    record_ask_delivered(user_prompt, action_id, request_id, index, flow,
                         via='escalation', question=question)
    _reuse_wait_for_the_person(user_prompt, action_id,
                               'asked on a background turn; its person is told')
    _reuse_park_for_its_person(user_prompt, action_id, question, request_id,
                               f'{reason}: asked its person a question', prompt_id)


def _reuse_park_for_its_person(user_prompt, action_id, question, request_id,
                               reason, prompt_id=None):
    """Park the goal behind a background request whose step waits for its
    person, through the one hand-off CREATE uses
    (lifecycle_hooks.hand_goal_to_its_person, record shape shared).  The
    same action asked again tells no one again (escalate_goal keeps told_at
    for it), so a dashboard resume of the goal only parks it again."""
    from core.chat_client import daemon_goal_id
    goal_id = daemon_goal_id(request_id)
    if prompt_id is None and '_' in str(user_prompt):
        prompt_id = str(user_prompt).rsplit('_', 1)[1]
    try:
        action_text = action_own_text(user_tasks[user_prompt].get_action(int(action_id) - 1))
    except Exception:
        current_app.logger.warning(
            f"[REUSE-WAIT] action {action_id} of {user_prompt}: its words could "
            f"not be read for the hand-off; it goes without them", exc_info=True)
        action_text = ''
    stage = hand_goal_to_its_person(goal_id, user_prompt, prompt_id, action_id,
                                    action_text, reason,
                                    _reuse_action_flow(user_prompt, action_id),
                                    ask=question or '')
    current_app.logger.warning(
        f"[REUSE-WAIT] action {action_id} of {user_prompt} asks its person on a "
        f"background turn; goal {goal_id or 'none'} handed to {stage or 'nobody'}")
    return stage


def _reuse_note_ask_and_wait(user_prompt, action_id, group_chat, returned_text=None,
                             answered=None):
    """At a hold or a turn exit on a PERSON's turn: record the ask this
    step's window delivered, if any, and take the canonical wait when an ask
    is open.  The written answer counts as the ask on a pending verdict, or
    for a step whose words name the send tool, never otherwise (Critical 1,
    High 3).  A step that names another tool is held too, on a send in its
    window that asked and on nothing it wrote (the hold the fabrication gate
    calls this for).  False on any other turn, so a daemon turn holds nothing, and
    for a step that is over or gave up: its window is no longer a question
    (hartos-00's review of c26ae7932, item 2: a FAILED step kept an open ask
    recorded from the model's "Arjun replied.").

    ``answered`` is this turn's reply evidence (_reuse_reply_evidence) when
    the step asked again after reading the reply: the reply is recorded
    first, through the one writer that closes the ask it answers, so the new
    question is the open one the next reply answers.  Otherwise the reply
    is recorded only when the step completes on it, and a hold here left the
    first ask open, the reply unrecorded, and the next answer filed under the
    old question (review of ede3b91c5, S2b).

    Whose turn it is comes from the turn's OWN id (_reuse_turn_request_id),
    as at the gate: a turn that ends before the gate holds (a final answer
    ends the round first) read the session's latest id, so a person's turn
    a daemon tick had landed on handed the person's question to that goal's
    owner and parked the goal (rv_far's review of daf2b8cbe).  A turn bound
    with an empty id reads the session's latest id here, as before."""
    try:
        turn_request_id = (_reuse_turn_request_id(user_prompt)
                           or request_id_list.get(user_prompt))
        if not _reuse_request_is_a_person(turn_request_id):
            # A background turn that ends with its step's question out, by
            # any exit (Part B): the same hand-off the advance gate makes,
            # so the next tick finds the step held and the goal parked
            # instead of asking again.  Live 2026-11-02 14:14-14:15 on the
            # owner's desktop, goal 072ad02d sent one question 3 times in
            # one background request.
            if (str(turn_request_id or '').startswith('daemon_')
                    and not is_terminal_state(get_action_state(user_prompt, action_id))
                    and not ledger_open_ask(user_prompt, action_id,
                                            _reuse_action_flow(user_prompt, action_id))):
                _asked = window_question(
                    list(getattr(group_chat, 'messages', None) or []), action_id,
                    recorded_answers(user_prompt, action_id,
                                     _reuse_action_flow(user_prompt, action_id)))
                if _asked is not None:
                    _reuse_hand_background_ask(user_prompt, action_id, _asked, None,
                                               'turn exit', request_id=turn_request_id)
                    return True
            return False
        if is_terminal_state(get_action_state(user_prompt, action_id)):
            return False
        ask_step = _reuse_ask_only_step(user_prompt, action_id, group_chat,
                                        returned_text=returned_text)
        # A step that names another tool holds too once a send in its window
        # asked the person: the tools it names are owed after the reply
        # (lifecycle_hooks.tools_owed_after_reply).  This was the
        # fabrication gate's own copy of the hold, reached only on a
        # 'completed' verdict; a round that ends at the question has no
        # verdict, and without the hold here the next turn's words were not
        # read as the reply and the step asked again (Cafe Flow, 24 Nov
        # 2026; rv_turn_end F1).  Only a send counts for it, never words the
        # model wrote, as at the gate, and only a send that itself declared
        # a question (_reuse_runs_alone), never this run's verdict: on a
        # 'pending' verdict a progress line ("One moment, I am looking that
        # up") was held as the step's question and the person's next
        # message read as its answer (rv_9c04 finding B).
        if not ask_step and _reuse_runs_alone(user_prompt, action_id, group_chat):
            return False
        if answered is not None:
            record_user_answer(user_prompt, action_id, answered.get('reply'),
                               answered.get('flow'))
        messages = list(getattr(group_chat, 'messages', None) or [])
        written_counts = ask_step and (
            _reuse_verdict_is_pending(group_chat)
            or _reuse_step_names_the_ask_tool(user_prompt, action_id, group_chat))
        _reuse_record_ask_in_window(
            user_prompt, action_id, group_chat, messages,
            _reuse_latest_dispatch_index(messages, action_id), written_counts,
            returned_text=returned_text, request_id=turn_request_id)
        if ledger_open_ask(user_prompt, action_id,
                           _reuse_action_flow(user_prompt, action_id)):
            return _reuse_wait_for_the_person(
                user_prompt, action_id,
                'question out, no reply yet' if ask_step else
                'its question is out; the tools its words name are owed '
                'after the reply')
        return False
    except Exception as _err:
        current_app.logger.warning(
            f"[REUSE-WAIT] action {action_id}: the ask could not be recorded or "
            f"held ({_err!r}); the step stays as the loop left it")
        return False


def _reuse_hold_substeps_for_the_reply(user_prompt, action_id, group_chat):
    """The one rule for both sub-step holds (SUBTASK-HOLD in _advance_or_steer,
    BREAKDOWN in the loop): True when this step's question reached the person
    by a send in its window and is not the one this turn's reply answers,
    after taking the canonical wait (_reuse_note_ask_and_wait); its sub-steps
    then stay pending for the turn that carries the reply.

    Only a send holds (review of ede3b91c5, M1): a line the model WROTE before
    the split reached no one, and ending the turn on it showed the person no
    question and failed the step on their next turn; a written ask is never
    one a reply can close (_REUSE_ASK_REACHED_THE_PERSON).  On the turn that
    carries the reply, the send it answers holds nothing; a send after the
    reply asks again and holds (S2b: a sub-step's own question, "How old is
    she?", waits for its answer instead of the next sub-step running at once).

    Only a send that ASKS counts (send_is_ask), whatever was saved for the
    step, and the ask recorded is that same send, never a later statement:
    a step that only praises the reply ("Lovely, Zoey!", expects_reply
    false) completes on the reply (rv_f6's reading of f914a0f61; owner
    2026-12-02, D3)."""
    messages = list(getattr(group_chat, 'messages', None) or [])
    dispatch_index = _reuse_latest_dispatch_index(messages, action_id)
    if dispatch_index is None:
        return False
    sent = _reuse_ask_index(group_chat, messages, dispatch_index, False)
    if sent is None:
        return False
    reply = _reuse_reply_evidence(user_prompt, action_id, messages)
    if reply is not None and sent[0] <= reply['message_index']:
        return False
    return _reuse_note_ask_and_wait(user_prompt, action_id, group_chat, answered=reply)


def _reuse_hold_ask_at_turn_exit(user_prompt, group_chat, returned_text=None):
    """Every exit of a reuse turn (High 3): a `@user {"message2userfinal":
    ...}` answer ends the round and the loop returns before either in-loop
    hold, so an ask written in the agent's prompted format was never
    recorded and the reply turn asked again.  One hook at the loop's returns
    (which pass the text they return to the person) and once after it,
    where every break lands.  It also forgets the turn's captured reply: the
    person's words do not outlive the turn.

    A round that ended at a tool's result ended with no verdict (the
    selector's early end at a question).  When that question came after this
    turn's reply, the reply is recorded first and the new question held, by
    the rule a sub-step's question follows
    (_reuse_hold_substeps_for_the_reply); otherwise the reply stayed
    unrecorded and the step was held on its old question (rv_9c04 finding
    C).  Any other exit, or nothing held there, takes the call below as
    before."""
    try:
        action_id = _reuse_current_action_id(user_prompt)
        messages = getattr(group_chat, 'messages', None) or []
        if (messages and _reuse_is_tool_result(messages[-1])
                and _reuse_hold_substeps_for_the_reply(user_prompt, action_id, group_chat)):
            return
        _reuse_note_ask_and_wait(
            user_prompt, action_id, group_chat, returned_text=returned_text)
    finally:
        _reuse_pending_reply.pop(user_prompt, None)


def _reuse_stay_waiting_on_silence(user_prompt, group_chat):
    """Before a turn answers that its model chose to say nothing
    (helper_fun.silence_chosen; nothing is done for the plain pause): a step
    that waited for the person waits for them still, and the words the open
    mic heard are not kept as their reply.

    Such a turn is the person's own, so the gate resumed the held step
    before the model ran (_reuse_held_step_gate) and the seed recorded the
    room's words as the reply (_reuse_pending_reply).  Ending there left the
    step running in the ledger with its question still open: the next
    background turn found nothing held and ran it without the person's
    answer (rv_d947 F1).  The turn-exit hook every other exit takes
    (_reuse_hold_ask_at_turn_exit) records an ask this turn put out, takes
    the canonical wait and forgets the captured reply.

    That hook holds a step whose words name no tool but the send
    (_reuse_ask_only_step), and a step naming another tool only when THIS
    turn's window holds its asking send.  A step that names another tool and
    waits on a question an earlier turn sent (a drill that asks, then saves
    the attempt) is neither, and the hook left it running: shown by
    the drill case of test_the_agent_may_stay_silent_on_speech_not_for_it.py
    with the hook alone.  So a step whose question is still open and that no
    longer reads as waiting takes the same canonical wait directly
    (_reuse_wait_for_the_person).  Never raises: the turn still answers."""
    if not helper_fun.silence_chosen():
        return
    _reuse_hold_ask_at_turn_exit(user_prompt, group_chat)
    try:
        action_id = _reuse_current_action_id(user_prompt)
        if (isinstance(action_id, int) and _reuse_held_action(user_prompt) is None
                and not is_terminal_state(get_action_state(user_prompt, action_id))
                and ledger_open_ask(user_prompt, action_id,
                                    _reuse_action_flow(user_prompt, action_id))):
            _reuse_wait_for_the_person(
                user_prompt, action_id, 'question still open; the turn said nothing')
    except Exception as _err:
        current_app.logger.warning(
            f"[REUSE-WAIT] {user_prompt}: the step could not be put back to "
            f"waiting after a turn that said nothing ({_err!r})")


def _reuse_held_action(user_prompt):
    """The current action when it waits for the person's reply in its flow
    (lifecycle_hooks.person_waits_on, the one reader CREATE's resume uses
    too: BLOCKED with input_required and an open ask), the hold
    _reuse_wait_for_the_person takes; else None."""
    try:
        action_id = getattr(user_tasks.get(user_prompt), 'current_action', None)
        if not isinstance(action_id, int):
            return None
        if not person_waits_on(user_prompt, action_id,
                               _reuse_action_flow(user_prompt, action_id)):
            return None
        return int(action_id)
    except Exception as _err:
        current_app.logger.warning(
            f"[REUSE-WAIT] held-step read failed for {user_prompt}: {_err!r}")
        return None


def _reuse_held_step_gate(user_prompt, request_id, resume=True):
    """Before a reuse turn starts or dispatches its step (High 4).  A step
    held for the person resumes FIRST on a genuine turn, through CREATE's own
    resume (resume_from_user_input, the one BLOCKED -> IN_PROGRESS edge), and
    the turn goes on.  On any other turn the step is neither started nor
    dispatched, so the person is not asked again every tick, and the turn
    answers waiting_for_person_reply, which the daemon holds as a transient
    defer and the hive worker as HeldForHelp (neither work nor a strike).
    Returns that reply, or None when the turn may go on.

    ``resume`` False, chat_agent's checks before the main group's turn: a
    genuine turn goes on with its step still held, and the check inside the
    turn resumes it once group_turn lets the turn run.  A turn held there
    answers "this message was not read, send it again", so it may release
    nothing: released first, the step no longer waited for the child and
    the next background tick ran it without her answer (the REUSE twin of
    8b39a6197)."""
    action_id = _reuse_held_action(user_prompt)
    if action_id is None:
        return None
    if not _reuse_request_is_a_person(request_id):
        if str(request_id or '').startswith('daemon_'):
            # Its person answered on the goal's card (B2b): the seed takes
            # the answer as their reply, so the step resumes as on theirs.
            if escalation_answer_for(user_prompt, action_id,
                                     _reuse_action_flow(user_prompt, action_id),
                                     request_id):
                if resume and not resume_from_user_input(
                        user_prompt, action_id, 'the person answered on the card'):
                    current_app.logger.error(
                        f"[REUSE-WAIT] action {action_id} is held for its person's "
                        f"card answer but the ledger refused to resume it")
                return None
            current_app.logger.info(
                f"[REUSE-WAIT] action {action_id} still waits for the person; "
                f"background request {request_id!r} neither runs nor re-asks it")
            # A goal resumed from the dashboard while its step still waits
            # parks again; its person was told already and is not told
            # twice (Part B, hartos-c9's condition 4).  Only for an ask the
            # background hand-off recorded: an ask put to the person on
            # their own turn is answered in their chat, which resumes the
            # step, and nothing would un-park a goal parked for it.
            _ask = ledger_open_ask(user_prompt, action_id,
                                   _reuse_action_flow(user_prompt, action_id)) or {}
            if _ask.get('via') == 'escalation':
                _reuse_park_for_its_person(user_prompt, action_id, _ask.get('question'),
                                           request_id, 'still waits for its person')
            from core.agent_tools import waiting_for_person_reply
            return waiting_for_person_reply(action_id)
        # A turn with no request id (standalone /chat without one, #46) may
        # be the person on a client that sends none, but its words cannot be
        # told from anyone's, so they are never the answer.  It gets the
        # pending question back, not the dispatchers' sentence, which a
        # channel would post to them (hartos-00's review of c26ae7932, item
        # 4).  Known limit: such a client can never answer a held step.
        # The question in the agent's own words, by the ONE hold-reply rule
        # CREATE answers with too (held_step_reply); it was the record's
        # whole send, or "Step N is waiting for your reply".
        current_app.logger.info(
            f"[REUSE-WAIT] action {action_id} still waits for the person; a "
            f"turn with no request id gets the question again (#46)")
        return held_step_reply(user_prompt, action_id,
                               _reuse_action_flow(user_prompt, action_id))
    if not resume:
        return None
    if not resume_from_user_input(user_prompt, action_id, 'the person replied'):
        current_app.logger.error(
            f"[REUSE-WAIT] action {action_id} is held for the person's reply "
            f"but the ledger refused to resume it; the turn goes on and the "
            f"completion boundary will refuse the step")
    return None


_CAMERA_WINDOW_HEADER = ("What this person's camera showed in the last 5 minutes "
                         "(captions of the camera, not their words):")
# The lead of the sing line a spoken turn's seed carries (_reuse_seed_message),
# for the same reason as the camera's: it rides in the person's message, and
# the 4B has read that message as the person's own (reuse_recipe ~4891-4905).
_SING_LINE_HEADER = "How to answer a song on this spoken turn (from the app, not their words):"

from core.agent_tool_menu import STAY_SILENT_TOOL as _STAY_SILENT_TOOL  # noqa: E402

# The one line a turn's seed carries when the open mic heard its words
# (_reuse_seed_message), led like the sing line by whose text it is.  Who the
# words were for is the model's to decide, from the whole conversation and
# its windows (owner 2026-12-15: "it shd be ai native"); the line says how
# the words arrived, what the tool does, and what each answer to "who for"
# leads to: said to it about its goal, or not placed, answered as on any
# other turn; not about its goal, whether for it, for another agent or for
# the computer, passed on; said to no agent, the tool (rv_f6ed F-A: without
# the first, the pass-on sentence read on the agent's own words too; rv_bc40
# F1: without the goal scope, an off-goal request said to the agent read as
# its own to answer, the #359 case behind the owner's #363).  The tool's name is
# written out, not read from _STAY_SILENT_TOOL: tests lift this module's
# _REUSE_ constants out on their own, and
# test_the_agent_may_stay_silent_on_speech_not_for_it.py holds the two equal,
# and holds the pass-on tool's name equal to agentic_router.ASK_AGENT_TOOL.
_REUSE_OPEN_MIC_LINE = (
    "About this turn (from the app, not their words): the always-on "
    "microphone heard these words and nobody pressed send. Calling "
    "stay_silent ends this turn with nothing shown or said; it is only for "
    "words said to no agent and not to this computer. Words said to you "
    "about your goal are answered as on any other turn, and so are words you "
    "cannot place. Words that are not about your goal and were meant for "
    "you, for another agent or for this computer are passed on with "
    "ask_agent, as your instructions say.")


def _reuse_offer_silence(user_prompt):
    """Put stay_silent on this session's Helper and Assistant for a turn
    whose words the open mic heard, and take it off their schemas for any
    other turn; True when this turn carries it.

    Per turn, by the turn's own fact (thread_local_data.get_open_mic, set by
    /chat), through the one named attach (attach_for_names): the tool is on
    no always-on set (core.agent_tool_menu.ON_NEED_TOOLS), so CREATE, the
    time and visual legs and a typed turn never read it, and no recipe can
    bank it (rv_silent R2).  The seats are cached across turns, so a typed
    turn defers what an earlier open-mic turn attached; the callable stays
    runnable, and called on a typed turn it changes nothing (core.agent_tools
    .stay_silent).  The schema fit keeps it on an open-mic turn
    (_attach_named_tools_for_action's protect).  Never raises: a turn that
    cannot be offered silence is answered, as before."""
    try:
        agents = user_agents.get(user_prompt)
        if not agents:
            return False
        assistant, helper = agents[0], agents[4]
        if not thread_local_data.get_open_mic():
            from core.agent_tool_menu import defer_helper_schema
            for _seat in (helper, assistant):
                defer_helper_schema(_seat, {_STAY_SILENT_TOOL})
            return False
        attached = getattr(assistant, '_hart_attached_tools', None)
        if attached is None:
            return False
        from core.agent_tools import attach_for_names, stay_silent_closure
        from integrations.service_tools import service_tool_registry
        attach_for_names([_STAY_SILENT_TOOL], helper, assistant,
                         service_tool_registry, attached,
                         core_tools=[stay_silent_closure()])
        return True
    except Exception as err:
        _ctx_safe_log('warning',
                      f"open-mic turn: {_STAY_SILENT_TOOL} could not be offered "
                      f"({err!r}); the turn is answered as before, for "
                      f"session: {user_prompt}")
        return False


def _reuse_camera_window(user_prompt, request_id):
    """This person's camera captions from the last five minutes, as the one
    context builder renders them (core.user_context through
    get_action_user_details: its tagged window, capped at the newest
    CAMERA_WINDOW_MAX_CAPTIONS, and nothing else from it), under a header
    that says they are captions, or '' when there are none or they cannot
    be read.  The person is the turn's own account, so another person's
    camera, or the owner's screen, never reaches this turn.

    Only a person's own turn reads it.  A background turn runs as the
    agent's owner (daemon_<goal>), and an A2A turn from a peer
    (daemon_a2a_<task>, google_a2a dynamic_agent_registry) sends its answer
    to another node, so a peer could ask a shared agent what it sees (review
    of 65ffa46b7).  Those turns read nothing."""
    if not _reuse_request_is_a_person(request_id):
        return ''
    from core.user_context import VISUAL_WINDOW_END, VISUAL_WINDOW_START
    user_id = str(user_prompt).rsplit('_', 1)[0]
    try:
        _details, actions = get_action_user_details(user_id)
    except Exception:
        current_app.logger.warning(
            f"[REUSE-SEED] the camera window of {user_id} could not be read", exc_info=True)
        return ''
    actions = str(actions or '')
    start = actions.find(VISUAL_WINDOW_START)
    end = actions.find(VISUAL_WINDOW_END, start + 1)
    if start < 0 or end < 0:
        return ''
    return f"{_CAMERA_WINDOW_HEADER}\n{actions[start:end + len(VISUAL_WINDOW_END)]}"


def _reuse_agent_hears_phones(user_prompt):
    """Whether this agent's turn carries the sounds each voice made: the agent
    works on how speech sounds (phonetic_tool.needs_phones over its record's
    stored goal tags and its own goal text; tool loading never reads that
    word list, design 1125 v3 N1) and the phonetic model is loaded.  It also
    tells the phonetic tool whether to work out phones for this person at all
    (want_phones): their own latest turn decides.  The same mark keeps which
    agent the turn was with, the person's current agent both hearing routes
    read (phonetic_tool.current_agent; S0, identity design 12-03).  When the
    model is not loaded, model setup is asked for it and the turn goes on
    without them.  Never raises: phones are a hint."""
    try:
        with open(helper_fun.safe_prompt_path(str(user_prompt).rsplit('_', 1)[-1]),
                  'r', encoding='utf-8') as f:
            agent = json.load(f)
    except Exception:
        agent = None        # no record to read: not an agent that works on speech
    try:
        from integrations.service_tools import phonetic_tool
        need = isinstance(agent, dict) and phonetic_tool.needs_phones(
            agent.get('goal_tags'), agent.get('goal'))
        phonetic_tool.want_phones(str(user_prompt).rsplit('_', 1)[0], need,
                                  str(user_prompt).rsplit('_', 1)[-1])
        return need and phonetic_tool.ready()
    except Exception:
        current_app.logger.warning(
            f"[REUSE-SEED] phones for {user_prompt} could not be decided", exc_info=True)
        return False


def _reuse_voice_window(user_prompt, request_id):
    """Which voice said what on this person's device in the last two minutes
    (integrations/audio/voiceprint.voice_window), or ''.  Same reader rule as
    _reuse_camera_window: only a person's own turn reads it, never a daemon,
    hive or A2A turn.  The agent works out who each voice is from the
    conversation; the letters are a hint and gate nothing.  An agent that
    works on speech also gets the sounds each voice made
    (_reuse_agent_hears_phones)."""
    if not _reuse_request_is_a_person(request_id):
        return ''
    try:
        from integrations.audio.voiceprint import voice_window
        return voice_window(str(user_prompt).rsplit('_', 1)[0],
                            phones=_reuse_agent_hears_phones(user_prompt))
    except Exception:
        current_app.logger.warning(
            f"[REUSE-SEED] the voice window of {user_prompt} could not be read",
            exc_info=True)
        return ''


def _reuse_seed_message(user_prompt, message):
    """The opening turn's message: the user's words PLUS the current action's
    execution command.

    Actions 2..N are commanded explicitly — every advance posts
    ``_build_reuse_action_message`` ("Perform this action -> Action #N: ...
    follow these steps: [{... 'tool_name': 'google_search' ...}]").  Action 1
    never was: the loop opened with the raw user text and nothing told the
    group chat to execute anything.

    Measured live 2026-09-05 (Trading 33204307184, 467s drive, from
    llm_outbound.jsonl): of 39 autogen.reuse calls, 0 carried "Perform this
    action ->" while 30 carried the recipe in their SYSTEM prompt.  So the
    agents could SEE the recipe but were never told to run step 1 —
    google_search executed 0x, `Retrieved current_action_id: 1` 44x, no
    advance, no outcome.  A closed loop: no action-1 command -> nothing
    executes -> nothing completes -> no advance -> the builder never runs.

    It stayed hidden because agents whose request happens to imply action 1
    (18088688973 "what is Tokyo's population" -> google_search) work off the
    raw question alone; only meta requests ("run my recipe") stall.

    ADDITIVE, never a replacement — the user's intent must reach the chat, and
    the agents that already succeed on the raw text must not regress.  Fail-safe:
    any problem reading the recipe returns the user's message unchanged, which
    is exactly today's behaviour.
    """
    # Both outcomes log at INFO on purpose.  The first cut logged only the
    # failure, at DEBUG — which this deployment does not emit, so "no skip
    # line" could not distinguish "seeded" from "fell back silently".  A
    # signal that cannot show its own failure is not a signal: live on
    # 2026-09-05 the command reached the wire 6x for Trading and 0x for Auto
    # Research on the SAME code path, and the log could not say why.
    # DISPATCH MARKER FIRST, then the user's words, then the steps (see the
    # last paragraph below for why the steps go last).  This message is action 1's
    # dispatch, and lifecycle_hooks.dispatch_action_id -- the one parser every
    # window reader uses -- honours only a LEADING marker (text after a marker
    # can quote an earlier one, so a mid-message marker says nothing).  The
    # first cut put the user's words first; the marker then sat mid-message,
    # the seed was no dispatch, action 1 had no window, and every receipt
    # search came back empty: live 2026-09-25, 42 "[REUSE-VERIFY] ... no
    # canonical receipt" lines across 14 sessions, all action 1, 0 advances.
    # Same shape as CREATE's [EXECUTE-PENDING] dispatch (marker, then text).
    # The user's words go BETWEEN the marker line and the steps, not after
    # the whole dispatch: on a turn with a hosted model the reuse seats' window
    # (ContextFit.seat_window) keeps each message's HEAD,
    # AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE tokens, so text placed after the
    # steps is what the cap cuts; on an all-local turn the message reaches
    # the wire whole and its cut keeps the head too.  Measured
    # on the banked recipes (review of 9adccbcaf): action 1's steps alone run
    # to 1547 tokens, and dispatch-first cut the user's request off the wire.
    # The steps are the redundant part (the recipe is also in the system
    # prompt), so they sit after the head, where the cap eats before it.
    # This request's turn start is set below only once its seed is built; a
    # seed that falls back to the bare words leaves none, so
    # _reuse_turn_written_reply never reads the PREVIOUS turn's start and
    # delivers that turn's answer (review of the uncommitted fix, P2).
    _reuse_turn_start.pop(user_prompt, None)
    try:
        current_action_id = user_tasks[user_prompt].current_action
        words = message
        _reuse_pending_reply.pop(user_prompt, None)
        # A step with an open ask from an EARLIER turn: this genuine turn
        # carries the person's feedback (#161).  Name the open question in the
        # seed, so the model reads the words against it with the whole
        # conversation (an answer, an attempt, or something else to respond
        # to), and capture the words with their request id for the receipt
        # finder; the verifier's verdict decides whether they closed the step.  Any other turn seeds
        # byte-for-byte as before.  The open ask is the record, whether the
        # step's run asked (_reuse_ask_only_step; D3: nothing saved decides it).
        _rid = str(request_id_list.get(user_prompt) or '')
        _flow = _reuse_action_flow(user_prompt, current_action_id)
        _ask = ledger_open_ask(user_prompt, current_action_id, _flow)
        # A goal's turn after its person answered on the goal's card (B2b):
        # the card's answer is their words, under the card's request.
        _card = (escalation_answer_for(user_prompt, current_action_id, _flow, _rid)
                 if _ask and _ask.get('via') == 'escalation' else None)
        _said = _card['answer'] if _card else message
        if _card or (_ask and str(_ask.get('request_id') or '') != _rid
                     and _reuse_request_is_a_person(_rid)):
            # The question itself, from the END of the send (asked_part):
            # an older record has no 'asked' and its question is the head.
            _question = str(_ask.get('asked')
                            or asked_part(_ask.get('question')) or '').strip()
            words = (f"{_REUSE_REPLY_PREFACE}"
                     f"{_REUSE_REPLY_QUESTION.format(question=_question[:500]) if _question else ''}"
                     f"{_said}")
        # What this person's camera showed in the last five minutes rides
        # in the same message, after the steps, so a turn sees the child turn away or leave
        # without the model having to think of calling the camera tool
        # (live 2026-11-10 on build 69: a toy car and an empty chair changed
        # nothing).  Nothing when there are no camera captions, and nothing
        # on a turn that is not this person's own.
        _camera = _reuse_camera_window(user_prompt, _rid)
        # Which voice said what on this person's device (voiceprint), the
        # same rule as the camera: this person's own turn only.
        _voices = _reuse_voice_window(user_prompt, _rid)
        # A turn the person hears is told how to sing in the same message, by
        # the fast path's rule (hart_intelligence_entry.py _sing_line:
        # thread_local_data.get_turn_voice()) and its one text.  The system
        # prompt carries it too, but the seeded action wins: live 12-05 17:48
        # (build #29, request 1796473110) Rumi, asked to sing, followed "2-3
        # short ... Tamil sentences" and sang nothing.  A text turn: as before.
        _sing = ''
        if thread_local_data.get_turn_voice():
            try:
                from integrations.channels.media.tts_text_normalizer import (
                    SING_TAG_INSTRUCTION)
                _sing = f"{_SING_LINE_HEADER}\n{SING_TAG_INSTRUCTION}"
            except Exception:
                # Never silent (hartos-c9 on 4f9f79bff): the turn goes on
                # without the line, and the log says why.
                current_app.logger.warning(
                    f"[REUSE-SEED] {user_prompt}: the sing line could not be "
                    f"read; this spoken turn is seeded without it", exc_info=True)
                _sing = ''
        # A job a tool finished since then (a song made after its turn), from
        # this session's ledger (#186): the person's own turn only, once.
        _ready = (ready_tool_jobs(user_prompt, _rid)
                  if _reuse_request_is_a_person(_rid) else '')
        # The app's own text follows the steps, so the head the wire trim never
        # cuts (ContextFit.must_keep_head) is the marker, the action and the
        # person's words.  In the head, every old order kept its windows and
        # sing line whole and the trim paid for them with the system prompt
        # (12-08: 51 of 234 4B bodies; design_r2 D3).
        # A cut keeps a message's head and its END (ContextFit.keep_head_cut),
        # so the middle goes first: the end of the steps and the windows
        # before the last text.  The ready job and the sing line sit last: a
        # ready job is handed once (ready_tool_jobs marks it here), and the
        # sing line is how this turn may sing (review of 2a27e41fb, finding
        # 1).  Still unlike the old head: a cut short enough can reach them,
        # and the newest windows go before the steps' start.  The camera can
        # be read again with the camera tool; the voice window has no tool.
        # The open mic heard this turn's words and the turn carries the tool
        # that ends it unsaid (_reuse_offer_silence): how the words arrived
        # and where each kind of them goes, last of all, where a cut reaches
        # it last.  Any other turn: nothing, so its
        # seed is byte for byte as before.
        _heard = ''
        if thread_local_data.get_open_mic():
            try:
                from core.agent_tool_menu import helper_tool_names
                if _STAY_SILENT_TOOL in helper_tool_names(
                        (user_agents.get(user_prompt) or (None,))[0]):
                    _heard = _REUSE_OPEN_MIC_LINE
            except Exception:
                current_app.logger.warning(
                    f"[REUSE-SEED] {user_prompt}: the open-mic line could not "
                    f"be read; this turn is seeded without it", exc_info=True)
                _heard = ''
        _seen = '\n\n'.join(w for w in (_camera, _voices, _ready, _sing, _heard) if w)
        seeded = _build_reuse_action_message(
            user_prompt, current_action_id, user_words=words, after_steps=_seen)
        # Where this turn starts, for _reuse_turn_written_reply: the seed text
        # itself, found in the group log by exact content.
        _reuse_turn_start[user_prompt] = {'seed_text': seeded}
        if words is not message:
            # The tool calls already made when the reply arrived: their
            # results ran before it, and a step owes its named tools a result
            # since the reply (lifecycle_hooks.tools_owed_after_reply).  None
            # when they cannot be read: then every such tool is owed.
            try:
                _gc_now = get_registered_groupchat(user_prompt)
                # The ids the dispatch watermark records, by its own helper.
                _calls_before = sorted(_reuse_present_call_ids(_reuse_evidence_msg_lists(
                    _gc_now, getattr(_gc_now, 'agents', None) or [])))
                # Calls made before the step asked keep their results: the
                # read that led to the question is not owed again
                # (_reuse_calls_before_ask).  A record without them leaves
                # every call before the reply out, as before.
                _stood = _ask.get('calls_before_ask')
                if isinstance(_stood, list):
                    _calls_before = sorted(set(_calls_before) - set(_stood))
            except Exception:
                # Said, so a step held to every named tool can be traced here
                # (rv_bc53's review of 0c2fb3c57, F3).
                current_app.logger.warning(
                    f"[REUSE-SEED] action {current_action_id}: the tool calls "
                    f"made before this reply could not be read; every tool the "
                    f"step names is owed a result after it", exc_info=True)
                _calls_before = None
            _reply_rid = _card['request_id'] if _card else _rid
            _reuse_pending_reply[user_prompt] = {
                'action_id': current_action_id, 'request_id': _reply_rid,
                'reply': _said, 'seed_text': seeded, 'flow': _flow,
                'calls_before': _calls_before}
            current_app.logger.info(
                f"[REUSE-SEED] action {current_action_id} has an open ask; this "
                f"turn's words are the person's reply (request {_reply_rid})")
        current_app.logger.info(
            f"[REUSE-SEED] seeded action {current_action_id} "
            f"(+{len(seeded) - len(message)} chars)")
        return seeded
    except Exception as _seed_err:
        current_app.logger.info(
            f"[REUSE-SEED] FELL BACK to the bare user message — the opening "
            f"turn will NOT command an action: {_seed_err!r}")
        return message


# A step the trace saver banked from a creation run
# (create_recipe._bank_action_recipe_from_trace) is the call as it ran:
# "tool(<raw JSON arguments, cut at 400 chars>)".  Its values are that run's
# data: on 2026-11-02 the Syllable Coach's saved send held the 30 Oct child's
# attempt, "You said \"Ba\"", and a reuse turn sent it verbatim to a child who
# had said "bal" (docs/VERIFICATION.md, aae1bce84); agent 54's saved step 3
# (prompts/54_0_3.json) writes memory under another person's literal key.
# Such a step reaches the model as the tool and its argument names only
# (rule D, hartos-c9).  A model-authored recipe, and code steps (whose code
# can also carry creation literals: out of scope here), are unchanged.
_TRACE_RECIPE_SOURCE = 'execution_trace'


def _step_without_values(step, names_sorted=False):
    """``step`` with its saved call shown as "tool(arg, arg)", or
    "tool(...)" when the saved arguments do not parse (cut at 400).
    ``names_sorted``: the names in one order, to tell whether two saved
    calls are the same call (_saved_action_without_values)."""
    tool = step.get('tool_name') if isinstance(step, dict) else None
    if not tool:
        return step
    raw = str(step.get('steps') or '')
    names = '...'
    if raw.startswith(f'{tool}(') and raw.endswith(')'):
        inner = raw[len(tool) + 1:-1].strip()
        try:
            args = json.loads(inner) if inner else {}
        except ValueError:
            args = None
        if isinstance(args, dict):
            keys = [str(k) for k in args]
            names = ', '.join(sorted(keys) if names_sorted else keys)
    return dict(step, steps=f'{tool}({names})')


#: What a saved action holds besides its plan: its steps and the notes the
#: build kept about them.  The Actions list every REUSE seat is shown leaves
#: these out (_action_plan).
_ACTION_STEP_KEYS = ('recipe', 'metadata')


def _action_plan(action):
    """A copy of a saved action as the Actions list shows it: its plan (id,
    title, persona, whether it runs without the person, what it depends on,
    its schedule and fallback), without its steps or their notes.  Any value
    that is not a dict is returned as it is; the action itself is never
    changed.

    Owner 2026-12-01 (D6): the system prompt is never trimmed, and the KV
    cache is respected.  Live the same day (agent 355, request bf716210,
    llm_outbound.jsonl) the Assistant's system prompt was about 51,500
    characters, because this list carried every action WITH its steps (flow
    9: nine actions, 438 to 8,701 characters each); the wire cut 28,415 out
    of its middle, rules 8-16 with it, and the cut differed call to call.
    The steps are not lost: the current action's ride in the step message
    (_build_reuse_action_message) and every action's in the recipe section.
    The list is now the same bytes whatever the steps hold."""
    if not isinstance(action, dict):
        return action
    return {k: v for k, v in action.items() if k not in _ACTION_STEP_KEYS}


def _saved_action_without_values(action):
    """A copy of a saved action whose trace-saved steps carry no values; any
    other action is returned as it is.  Never mutates the session's recipe
    or the file it came from.

    The banker's record of an action that ran no tool
    (constants.NO_TOOL_STEP_RECORD) is not a step and is left out, so the
    model is shown no step for it, in the dispatch and in the prompt's
    recipe alike: shown, its "action completed" read as "the reply is
    already done" (live 2026-11-28 12:36:59).

    The same call back to back, which reads alike once its values are
    gone, is shown once: the News Channel's "combine" action saved seven
    crawls in a row (prompts/1795883185646_0_3.json), and every replay was
    told "crawl4ai_crawl(url)" seven times, 1,351 characters of a turn left
    about 1,000 tokens (29 Nov 2026 01:59 IST).  A call repeated around
    another (write, read, write) is kept as saved.  Two calls are compared
    with their argument names in one order and shown as the first was
    saved: Weather Buddy's sends, saved as (text, expects_reply) and
    (expects_reply, text), reached a replay as two steps (build #52,
    16 Dec 2026, request c450-8e67874ce8d9)."""
    if not isinstance(action, dict) or action.get('recipe_source') != _TRACE_RECIPE_SOURCE:
        return action
    from core.constants import NO_TOOL_STEP_RECORD
    shown, last = [], None
    for s in action.get('recipe') or []:
        if (isinstance(s, dict) and s.get('steps') == NO_TOOL_STEP_RECORD
                and not s.get('tool_name')):
            continue
        same = _step_without_values(s, names_sorted=True)
        if not shown or same != last:
            shown.append(_step_without_values(s))
        last = same
    return dict(action, recipe=shown)


def _build_reuse_action_message(user_prompt, action_id, user_words=None, after_steps=None):
    """Build the action execution message for REUSE mode.

    ONE format for every dispatch: the marker line first (the only thing
    ``lifecycle_hooks.dispatch_action_id`` reads), then the steps.
    ``user_words`` is for the opening turn only (``_reuse_seed_message``): it
    goes between the two, so the per-message token cap -- which keeps a
    message's head -- cuts the redundant steps before the user's request.
    ``after_steps`` is the opening turn's app text (camera and voice windows,
    ready jobs, sing line): it follows the steps, outside the head the wire
    trim never cuts, so no old order keeps it at the system prompt's cost.
    A cut keeps a message's head and its end, so within it the first text is
    cut first and the last text last.
    Without either (actions 2..N) the message is byte-identical to before.
    """
    action_message = user_tasks[user_prompt].get_action(action_id - 1)['action']
    recipe_actions = recipes[user_prompt].get('actions', [])
    if action_id - 1 < len(recipe_actions):
        # str() because `steps` is model-authored and its type is not fixed:
        # in prompts/18088688973_0_recipe.json action 1 carries a LIST of
        # {description, tool_name} dicts while actions 2..6 carry a str.  Used
        # raw as a dict key that raised TypeError("unhashable type: 'list'"),
        # which killed the builder for exactly the action the opening turn
        # seeds — measured live 2026-09-05 14:06:38.  Trading 33204307184,
        # whose action 1 is a str, was unaffected and got its command 6x on
        # the wire from this same code.  Where the key is already a str,
        # str(s) is s, so the rendered message is byte-identical.
        steps = [{str(x['steps']): {'tool_name': x.get('tool_name', None),
                                    'code': x.get('generalized_functions', None)}} for x in
                 _saved_action_without_values(recipe_actions[action_id - 1]).get('recipe', [])]
    else:
        steps = []
        current_app.logger.warning(f"[REUSE] No recipe for action {action_id} — executing without steps")
    head = f"{_REUSE_ACTION_MESSAGE_PREFIX}{action_id}:{action_message}"
    if user_words:
        head = f"{head}\n\n{user_words}"
    # The separator the wire trim reads: everything before it stays whole.
    from core.constants import ACTION_STEPS_SEPARATOR
    # What the actions this one depends on returned, between the head and
    # the steps (results-in-order, stage 1): a finished action's result used
    # to reach the next action only as an old chat turn, which the wire
    # trim drops first.  Unchanged when it depends on nothing.
    from hartos.helper_ledger import order_with_results, session_seats
    tail = f"{ACTION_STEPS_SEPARATOR}{steps}"
    if after_steps:
        tail = f"{tail}\n\n{after_steps}"
    return order_with_results(head, tail,
                              _reuse_session_ledger(user_prompt), recipe_actions,
                              action_id, user_id=str(user_prompt).split('_', 1)[0],
                              seats=session_seats(user_prompt))


# A registry tool name as `attach_for_names` compares it.  MOVED to
# hartos/helper.py (same pattern, rationale kept with it) because both halves
# of the `<tool>: '<argument>'` authoring convention now read it: this module
# takes the NAME half in `_tool_name_candidates`, and
# `strip_authored_tool_prefix` takes the ARGUMENT half for create_recipe AND
# reuse_recipe's `similar_instructions`.  Aliased rather than re-declared so
# there is one pattern to change.
_TOOL_IDENT_RE = helper_fun.TOOL_IDENT_RE


def _tool_name_candidates(raw):
    """The registry-shaped identifiers inside one authored ``tool_name``.

    ``attach_for_names`` compares EXACTLY (core/agent_tools.py:372,
    ``if fn not in want``), which is right for a matcher.  The authoring model,
    however, routinely writes the tool AND its argument into the single field,
    so an exact comparison rejects a tool that is registered and working.

    Measured 2026-09-07 across all 165 banked recipes in
    ~/Documents/Nunba/data/prompts — 1,473 steps, 978 naming a tool:

        identifier-shaped   848
        prose-shaped        130      37 of 165 files (22.4%) carry >=1

    Splitting the 130 on ':' / ',' recovers an identifier for 34 of them:

        execute_windows_or_android_command: click the 'Search' button
        google_search, crawl4ai, retry_logic

    HOW MUCH THAT ACTUALLY BUYS — measured, after an earlier version of this
    docstring overstated it.  ``attach_for_names`` iterates
    ``service_tool_registry._tools`` ONLY, and the live app registers just 13
    names into it (payments x3, seo_audit_score, gh_pr_open, crawl4ai,
    crawl4ai_crawl, pocket_tts x3, acestep x3 — counted from its own
    "Registered service tool:" log lines).  ``execute_windows_or_android_command``
    and ``google_search`` are NOT there: they are core tools registered by the
    decorators at :1483-1948, a different path this matcher never reads.  So of
    the 34 recovered names exactly ONE (crawl4ai) is one the matcher can act
    on; the 30 execute_windows_or_android_command and 3 google_search
    occurrences stay unattachable by this route no matter how they are spelled.

    This function is therefore CORRECTNESS, not throughput: it stops the reader
    handing the matcher strings that are not names, and it stops 90 junk fields
    (pasted Python, 'N/A') from being offered at all.  Do not cite it as the
    reason a tool started working.

    The other 96 are not tool names at all — the model pasting Python source
    line by line (``ENGINE_REGISTRY = router.ENGINE_REGISTRY``,
    ``for eid in engine_ids``) or the literal ``N/A``.  The identifier shape
    drops every one of them, so they yield nothing instead of a plausible
    candidate.

    Deliberately NOT a fuzzy or semantic match: a candidate still has to match
    a registry entry exactly downstream.  This only recovers a name the author
    actually wrote; it never guesses which tool an action "probably meant".
    An unknown candidate is free — the matcher already ignores it.
    """
    out = []
    for tok in re.split(r'[:,]', str(raw or '')):
        tok = tok.strip().strip('\'"`')
        if _TOOL_IDENT_RE.match(tok) and tok not in out:
            out.append(tok)
    return out


# Filled by the last _merge_tool_answers call; read by the sync log line
# below so the numbers travel without changing the function's return.
_merge_last_stats: dict = {}


# `answered_call_ids` (imported from hartos.helper) is the ONE reader of
# "which tool calls does this message answer".  It lived here briefly as a
# private copy; that duplicated knowledge helper.py already owns
# (is_consolidated_response keys on the same 'tool_responses' shape), and
# helper.py is where the placeholder-vs-real decision is made.  One reader
# on both sides, so a shape autogen changes cannot be half-learned.


def _merge_tool_answers(base, buffers):
    """Splice the REAL tool answers from sibling buffers into `base`.

    ``manager._oai_messages`` is keyed PER AGENT, so each value is one seat's
    view of the group conversation.  The #725 sync picks the LONGEST as the
    transcript, and measured live 2026-09-07 (agent 18088688973, 16 of 16
    samples) that buffer holds ZERO tool answers:

        User*:n=30,calls=9,answers=0   ... StatusVerifier:n=30,calls=9,answers=0
        Assistant:n=14,calls=10,answers=4      <-- only buffer with answers

    Six buffers are identical-length broadcast copies (the manager relays every
    message to every member); the EXECUTING agent's buffer carries the results
    and is SHORTER, so `max(key=len)` can never reach it.  Length is not a weak
    proxy for completeness here — it is anti-correlated with it.

    Downstream that is #786 in full: helper.py:1897 sees a tool_call_id with no
    answer, calls it "historical pending", and mints HISTORICAL_TOOL_PLACEHOLDER
    (:1940) to satisfy an API that rejects an unanswered tool_call — 83
    placeholders over 30 repair events in one drive.  The model then had a
    45-character string where a page of search results should have been, and
    produced a brief with no citations from a search that really ran.

    MERGE, don't re-pick: the long buffer is the right SKELETON (it has every
    agent's turns); the short one only has answers the skeleton lacks.  Choosing
    the answer-bearing buffer instead would drop the other agents' messages.  So
    keep the base and fill exactly the slots helper.py would otherwise
    placeholder — the same operation already in the codebase, with the real
    result instead of a manufactured one.

    Never invents content: a call no buffer answers is left missing, so
    helper.py still fills it and the fabrication gate still sees the truth.
    Never raises — it runs on every sync of a live turn.
    """
    try:
        out = list(base or [])
        announced = []
        for m in out:
            # A `tool_calls` key is what makes a message a CALL.  Do NOT also
            # require role=='assistant': _oai_messages[agent] stores the
            # conversation from THAT AGENT'S SEAT, so in the buffer the sync
            # picks (keyed "User") every other agent's call arrives as
            # role='user'.  The first version of this function gated on
            # 'assistant' and therefore found ZERO announced ids on real data
            # — 15 sync events, "spliced 0", while a sibling buffer sat on 10
            # answers (measured 2026-09-07 after deploying 50e4df7ae).
            if not isinstance(m, dict):
                continue
            for tc in (m.get('tool_calls') if isinstance(m.get('tool_calls'), list) else []):
                if isinstance(tc, dict) and tc.get('id'):
                    announced.append(tc['id'])
        if not announced:
            return out
        answered = set()
        for m in out:
            answered |= answered_call_ids(m)
        missing = [i for i in announced if i not in answered]
        if not missing:
            return out

        # (anchor_id, message) pairs — anchor is the call the message is
        # positioned after.  A consolidated reply answers several ids but is
        # spliced ONCE, so `claimed` stops it being inserted per id.
        found = []
        claimed = set()
        answers_seen = 0
        for buf in (buffers or []):
            for m in (buf or []):
                if not isinstance(m, dict) or m.get('role') != 'tool':
                    continue
                answers_seen += 1
                ids = answered_call_ids(m)
                hits = [i for i in missing if i in ids and i not in claimed]
                if hits:
                    claimed.update(hits)
                    found.append((hits[0], m))
        # DIAGNOSTIC.  Two live runs spliced 0 while a sibling buffer visibly
        # held answers, and the deployed pyc was byte-verified against source,
        # so the gap is in the SET RELATION, not the deploy.  These three
        # numbers separate the remaining possibilities without another guess:
        #   missing>0, answers_seen=0  -> no buffer holds any answer at all
        #   missing>0, answers_seen>0, found=0 -> answers exist but under
        #        tool_call_ids the picked buffer never announced (different
        #        conversations, not one conversation from two seats)
        #   found>0 -> the merge should splice; anything else is a bug here
        # The live answer was the middle case: answers_seen>0 with found=0,
        # because the ids sat inside tool_responses (see answered_call_ids in helper.py).
        try:
            _merge_last_stats.clear()
            _merge_last_stats.update(announced=len(announced), missing=len(missing),
                                     answers_seen=answers_seen, found=len(claimed),
                                     msgs=len(found))
        except Exception:
            pass
        if not found:
            return out

        for tid, msg in found:
            pos = None
            for i, m in enumerate(out):
                # Role-agnostic for the same reason as the announce scan above.
                if not isinstance(m, dict):
                    continue
                tcs = m.get('tool_calls') if isinstance(m.get('tool_calls'), list) else []
                if any(isinstance(tc, dict) and tc.get('id') == tid for tc in tcs):
                    pos = i
                    break
            if pos is None:
                continue
            # After the assistant's existing run of answers, so a parallel
            # tool_calls block keeps one answer per call in order — the same
            # placement rule helper.py:1946-1951 uses.
            j = pos + 1
            while j < len(out) and isinstance(out[j], dict) and out[j].get('role') == 'tool':
                j += 1
            out.insert(j, msg)
        return out
    except Exception:
        return list(base or [])


def _recipe_section_for_action(system_message, individual_recipe, action_id,
                               actions_shown=None):
    """``system_message`` with the recipe block narrowed to ONE action.

    The reuse system prompt (built at L1310) interpolates the WHOLE recipe
    list between ``<recipeStart><generalized_functionsStart>`` and
    ``<generalized_functionsEnd><recipeEnd>``.  For a 24-action agent that is
    ~15,879 estimated tokens, and the turn only ever asks for one action.

    WHY THIS EXISTS — measured at the wire 2026-09-08 19:44 on the installed
    build, agent 89555447799 (growth.local.executor, 24 actions):

        wire-trim: the TOOL SCHEMA alone is 8487 tokens against an n_ctx of
        12288 (66 tool(s)) -- no amount of message trimming can make this fit

        [TRIM] left-trimmed 13 msg(s) + 39363 char(s)
               est tokens 15879 -> 4308, budget 5484

    66 tools take 69% of the window; the recipe prompt does not fit in what
    is left; the trim removes from the FRONT.  The body that actually reached
    the model carried action_id [13..24] ONLY, while the user message said
    "Perform this action -> Action #2".  The agent then told the user
    "those actions do not exist in my immediate view ... please paste the
    list of specific actions" -- which was TRUE of its context.

    Sending the dispatched action instead of all 24 is both smaller and
    strictly more correct.

    THE ACTIONS LIST is cut here too when ``actions_shown`` is passed (owner
    12-02, D6: the system prompt's trims in one place).  ``actions_shown`` is
    the whole list the prompt was built with (role_actions_shown, stashed on
    the Assistant), and the ``<actionsStart>...<actionEnd>`` block shows the
    plan up to the current action, actions 1..action_id, not the ones after.
    #322, desktop 2026-12-02, speech agent 95568353503 flow 0: action 4 asks
    the parent for child_name, home_language or known_words only if one is
    missing; all three were in memory, and the 4B called
    send_message_to_user anyway, greeting "Hello Zoey!" or asking "shall I
    proceed": action 5's work done at action 4.  Five runs an arm: 0-1 of 5
    right with the whole list, 3 of 5 with no list; the 1..N list itself is
    proven on the running app.  It is cut from the whole list each time, so
    it grows back as the ledger advances, and whether or not the recipe
    block is cut (an empty recipe list, an action beyond it).  An entry
    without an integer action_id is kept.  Without ``actions_shown`` the
    Actions list is left alone.

    NOT the loader: 24 load attempts, 0 errors, indices 1..24, all files
    present and json.load()-clean.  ``individual_recipe`` is built whole at
    L1189 and may be indexed elsewhere, so this returns a NEW STRING and
    never mutates that list.

    Returns ``system_message`` unchanged for an out-of-range or non-integer
    action_id, a missing recipe block, an empty recipe list, or any
    exception (logged with its traceback): this runs on every reuse turn
    and must not be able to kill one.
    """
    try:
        if not system_message:
            return system_message
        if not isinstance(action_id, int) or isinstance(action_id, bool):
            return system_message
        if action_id < 1:
            return system_message
        cuts = []
        if individual_recipe and action_id <= len(individual_recipe):
            cuts.append(('<generalized_functionsStart>',
                         '<generalized_functionsEnd>',
                         [individual_recipe[action_id - 1]]))
        if actions_shown:
            cuts.append(('<actionsStart>', '<actionEnd>', [
                a for a in actions_shown
                if not (isinstance(a, dict) and isinstance(a.get('action_id'), int))
                or a['action_id'] <= action_id]))
        out = system_message
        for OPEN, CLOSE, kept in cuts:
            i0 = out.find(OPEN)
            i1 = out.find(CLOSE, i0 + 1) if i0 >= 0 else -1
            if i0 >= 0 and i1 > i0:
                out = out[:i0 + len(OPEN)] + str(kept) + out[i1:]
        return out
    except Exception:
        logger.warning("REUSE action %s: the recipe section could not be "
                       "narrowed to it; the whole prompt goes", action_id,
                       exc_info=True)
        return system_message


def _narrow_assistant_to_current_action(user_prompt):
    """Re-pin the assistant's system prompt to the action the LEDGER commands.

    Takes no action id on purpose.  ``user_tasks[user_prompt].current_action``
    is the single field ``_advance_reuse_action`` writes (:4297) and every
    dispatch site already reads, so keying off it here makes prompt and
    command agree by construction — an id passed in could be the caller's
    stale copy, which is the exact failure this fixes.

    WHY A SECOND CALL SITE EXISTS.  The narrow in ``get_agent_response`` runs
    once per entry into that function.  The group chat then advances INSIDE a
    single autogen loop, and those rounds never re-enter it.  Measured live
    2026-09-08 20:21-20:27 on agent 89555447799:

        20:22:19  [REUSE] Action 1 TERMINATED, advancing
        20:24:07  [FAB-GUARD] action 2 names ['execute_windows_or_android_command']

    yet of 37 recipe-bearing calls on the wire, the 32 that came AFTER the
    advance all still carried ``'action_id': 1``.  Same defect as the
    [13..24] slice the narrowing replaced — the prompt describes an action
    the pipeline has left — so the fix is to follow the ledger, not the turn.

    Returns True when the prompt actually changed, False otherwise (already
    narrowed to this action, no agents cached, no recipe stashed).  Never
    raises: it runs on the dispatch path and must not be able to kill a turn.
    """
    try:
        agents = user_agents.get(user_prompt)
        if not agents:
            return False
        assistant = agents[0]
        narrowed = _recipe_section_for_action(
            assistant.system_message,
            getattr(assistant, '_hart_individual_recipe', None),
            user_tasks[user_prompt].current_action,
            actions_shown=getattr(assistant, '_hart_actions_shown', None))
        if not narrowed or narrowed == assistant.system_message:
            return False
        was = len(assistant.system_message or '')
        # CALL, never assignment — create_recipe.py:5328 records that
        # assigning to update_system_message shadows the bound method.
        assistant.update_system_message(narrowed)
        _ctx_safe_log('info',
                      f"Tier-1 prompt narrow: action "
                      f"{user_tasks[user_prompt].current_action} -> system "
                      f"{was} to {len(narrowed)} chars")
        return True
    except Exception as err:
        _ctx_safe_log('debug', f"prompt narrow skipped: {err}")
        return False


def _reuse_action_tool_names(user_prompt, action_id):
    """The tool names the given action's recipe steps declare.

    Reads the same ``recipes[user_prompt]['actions'][n]`` entry that
    ``_build_reuse_action_message`` renders into the turn message, and returns
    the tool names it declares — from each step's ``tool_name`` AND from the
    action's own title, which the authoring pipeline writes in the very same
    ``<tool>: <argument>`` convention.  Both, because the pipeline uses both:
    measured on agent 88719487304's saved recipe, ``execute_coding_task``
    appears as a step ``tool_name`` on some actions and ONLY as the title on
    action 3.

    Used by the Tier-1 per-turn attach.  Before this, the attach chose tools
    only from ``detect_goal_tags(message)`` — a prose keyword scan — and so
    could miss the tool the action names outright: measured live 2026-09-06 on
    agent 89555447799, whose action 1 declares ``tool_name: google_search``
    while the scan inferred ``['coding']`` and attached 0 tools.

    Returns [] for a prose action that names no tool, an out-of-range id, or
    an unknown session — never raises, because the attach hook runs on every
    round and must not be able to kill a turn.
    """
    try:
        action = _reuse_action_at(user_prompt, action_id)
        out = []
        for step in (action.get('recipe') or []):
            # _tool_name_candidates, not the raw field: the authored value is
            # frequently `<real tool>: <its argument>`, which no exact match
            # can ever resolve.  Junk (pasted source, 'N/A') yields nothing.
            for name in _tool_name_candidates((step or {}).get('tool_name')):
                if name not in out:
                    out.append(name)
        # The TITLE is the other authoring site, in that same
        # `<tool>: <argument>` shape -- so it gets the SAME extractor, not a
        # second rule, and junk still yields nothing.
        #
        # Without it the attach and the fabrication gate disagreed, and after
        # c5a2035cb taught the gate to read the action text that disagreement
        # became a deadlock: the gate demanded a tool the attach would never
        # attach.  Measured live 2026-09-10, agent 88719487304 action 3, rid
        # d58b-230854 -- title "execute_coding_task: 'Write Python script to
        # parse HART OS documentation...'", steps ['google_search', '', ''].
        # 23:12:20 unrun=['google_search','execute_coding_task'], four
        # 'completed' verdicts refused, ZERO "Tier-1 named attach" lines, and
        # 23:18:19 the action ended on its round budget having never run the
        # tool that is its entire job.
        for name in _tool_name_candidates(action.get('action')):
            if name not in out:
                out.append(name)
        return out
    except Exception:
        return []


def _attach_named_tools_for_action(user_prompt):
    """Bind the tools the LEDGER's current action names onto this session.

    Takes no action id, and resolves its own agents — for the same reason
    ``_narrow_assistant_to_current_action`` does (see its docstring):
    ``user_tasks[user_prompt].current_action`` is the single field
    ``_advance_reuse_action`` writes (:6160), so keying off it makes the
    attached TOOLS and the dispatched COMMAND agree by construction.  An id
    passed in could be the caller's stale copy.

    WHY THIS IS A FUNCTION AND NOT SIX LINES IN A LOOP.  The block lived
    inline at the top of ``get_agent_response``, which runs ONCE per entry
    into that function, while the walk advances through the whole recipe
    inside the ``while True:`` loop below it.  So the attach was per-CALL and
    the walk is per-ACTION.  Measured live 2026-09-11 on agent 88719487304
    (session 6c2dc0fc-7c93-4fe0-973e-f7466ff63f29_88719487304), whole log,
    no window — TWO "Tier-1 named attach" lines across two drives:

        02:28:34  action 1 names ['google_search'] -> 1 tools
        03:15:53  action 1 names ['google_search'] -> 1 tools

    while each drive walked 6-9 actions.  Every action past the first was
    dispatched carrying whatever tools action 1 happened to need.

    WHAT IT COST on that same agent: actions 3, 4 and 7 all name
    ``execute_coding_task`` — a real tool (core/agent_tools.py:2175,
    registered :2203), simply never attached.  The fabrication gate correctly
    demanded it, the model could not call it, and the action died on its
    round budget:

        03:20:23  refusing to advance action 3 ... unrun=['execute_coding_task']
        03:22:01  [REUSE] Action 3 TERMINATED, advancing   <- budget spent

    Action 4 went the same way with executed=[].  A force-advance is not
    achievement, so those read as progress in the advance count while
    nothing ran.

    Copying the block into the loop would have been a second copy of one
    rule — the drift this module is already scarred by (``_vlm_merged_actions``
    docstring: "Three verbatim copies of the merge replaced the flow action
    wholesale").  One home, two callers: the entry hook in
    ``get_agent_response``, which covers the first action, and
    ``_advance_or_steer`` — the ONE door every advance goes through — which
    covers all the rest, in BOTH walk loops, for all six advance sites.

    Returns the number of tools attached, or False when there was nothing to
    do.  Never raises: it runs on the dispatch path and must not kill a turn.
    """
    try:
        agents = user_agents.get(user_prompt)
        if not agents:
            return False
        assistant = agents[0]
        helper = agents[4]

        # Every function the completion check will demand of the current
        # action: what its WORDS name (lifecycle_hooks.action_named_tools),
        # which the banked steps and the title below need not.  Read once,
        # for the attach and for the fit's protect set.  Protecting alone
        # was enough while a seat always carried the leg's own set; since
        # 17 Dec 2026 a step that names its tools drops that set from the
        # cached seats, and the fit only removes, so "Use get_chat_history
        # to read the last five messages" over a banked send step was held
        # to a tool neither seat offered (rv_windowfit_code; 21 of 1,666
        # saved actions on the owner's desktop).  CREATE's step attach has
        # handed a step these names since agent 358
        # (create_recipe._attach_named_for_create_step).
        _demanded = []
        try:
            _task = user_tasks.get(user_prompt)
            _cur = getattr(_task, 'current_action', None) if _task else None
            if _cur:
                _demanded = action_named_tools(
                    [assistant, helper],
                    action_own_text(_task.get_action(int(_cur) - 1)))[1]
        except Exception as _perr:
            _ctx_safe_log('warning', (
                f"named attach: could not read the tools the action's words "
                f"name ({_perr}); only its banked steps and title are read "
                f"for session: {user_prompt}"))

        # The camera, while this person's camera frames reach the store, on
        # their own turn.  Since 17 Dec 2026 a step that names its tools
        # drops the leg's own set, the camera with it, and no saved step
        # names the camera: it was on the schema in 28 of 806 tool-carrying
        # requests and called 0 times in 1,325 (avatar-lowvram's RCA of 18
        # Dec, finding 1), so an agent whose person was on camera could never
        # look.  Live is FrameStore.camera_feed_live: a frame the store still
        # holds for this person (a phone or tablet over the device link, the
        # macOS page, a desktop page while an agent holds the camera), or a
        # desktop page the vision socket paused because no agent wanted the
        # camera, seen within the store's window and with the sense open.
        # The paused page's frames never reach the store, so before #402 a
        # step's door read it as no camera, and the camera tool, the one way
        # an agent wakes that page, was never offered.  The readers that ask
        # whether a phone feeds the store (parse_visual_context in
        # hart_intelligence_entry, Nunba's chatbot_routes #251) still read
        # phone_camera_live, unchanged.  Only the person's own turn may look
        # (turn_may_see_the_camera, the rule every camera reader keeps).  It
        # joins what the step names; it is not demanded of the step.  Inline
        # imports: the test seats patch the frame store's door per test.
        _camera_tool = None
        try:
            from core.agent_tool_menu import CAMERA_TOOL
            from core.agent_tools import turn_may_see_the_camera
            from core.safe_hartos_attr import safe_hartos_attr
            if (CAMERA_TOOL in (getattr(assistant, '_function_map', None) or {})
                    and turn_may_see_the_camera()):
                _get_store = safe_hartos_attr('get_frame_store')
                _store = _get_store() if _get_store is not None else None
                if (_store is not None and _store.camera_feed_live(
                        str(user_prompt).rsplit('_', 1)[0])):
                    _camera_tool = CAMERA_TOOL
        except Exception as _cerr:
            _ctx_safe_log('warning', (
                f"named attach: could not read whether the person's camera is "
                f"live ({_cerr}); the camera is not kept on this step "
                f"for session: {user_prompt}"))

        def _fit(named=()):
            # The live-n_ctx reconciliation, run WHETHER OR NOT the named
            # attach below ran.  It used to sit at the tail, behind the two
            # early returns, so a session with no armed attach set or no
            # current action was never fitted: measured 2026-09-30..10-01,
            # 296 "TOOL SCHEMA alone is N tokens" lines against 5 fits, the
            # Helper seat sending 70-76 tools (9,497 tok vs a room of 9,216)
            # and getting HTTP 400.  The fit only removes a tool from the
            # schema, and only when the schema does not fit.
            from core.agent_tools import fit_schema_to_ctx
            # What every step reaches without asking for it, whatever it
            # names: the send tool, the ask tool (a step that needs the
            # person) and the read-back of what the wire cut out of the
            # request (its note tells the model to call it).  A step that
            # names its tools no longer carries the leg's own set
            # (fit_schema_to_ctx, 17 Dec 2026), so these names are the ONE
            # list of what such a step keeps beside its own; the rest of
            # this function adds to it.  Inline import, as below.
            from core.agent_tool_menu import (
                ASK_PERSON_TOOL as _ask_tool, GET_DATA_BY_KEY_TOOL as _read_tool)
            _protect = set(named or ()) | {SEND_TOOL, _ask_tool, _read_tool}
            _named_fns = set()
            # What the attach handed those names to, and every function the
            # completion check will demand of the current action: deferring
            # either leaves the step held to a tool its seats no longer offer
            # (rv_942a's review of 942adc571: "crawl4ai" was protected while
            # the crawl4ai_crawl the attach registered was dropped first).
            # Inline, like everything in _fit (the guard tests lift it out).
            try:
                from core.agent_tool_menu import named_function_names
                from integrations.service_tools import (
                    service_tool_registry as _svc_registry)
                _named_fns = set(
                    named_function_names(named or (), _svc_registry))
                _protect |= _named_fns
                _protect |= set(_demanded)
            except Exception as _perr:
                _ctx_safe_log('warning', (
                    f"schema fit: could not resolve the action's own tools to "
                    f"protect ({_perr}); only the names as written are kept "
                    f"for session: {user_prompt}"))
            # Her Reel Studio family, whole, while reel_studio is unlocked for
            # the session (arm_turn_attach at construction, or attach_for_turn
            # when a turn's words detect it) -- not only the tool this action
            # names: reel_make is her agent's whole action, and its song list
            # and caption checks feed it (plan WS-8b).  It registers last, so
            # without this it is the first family the fit defers.  Only the
            # reel tools this agent can RUN are kept: they are registered on
            # her Reel Studio agent alone (register_reel_studio_tools: its
            # record stores reel_studio, and never on the central node,
            # amendment A8 d), so another agent whose turn's words unlock the
            # tag keeps nothing here.
            # Inline, not a helper of this module: the guard tests lift this
            # function out of the file and run it on its own.
            _unlocked = getattr(assistant, '_hart_unlocked_tags', None) or ()
            if _unlocked:
                from integrations.agent_engine.marketing_tools import REEL_STUDIO_TAG
                if REEL_STUDIO_TAG in _unlocked:
                    try:
                        from integrations.reel_studio.tools import (
                            REEL_TOOL_NAMES as _reel_names)
                    except ImportError:
                        # Then the family never registered (the constructor's
                        # own try logged why): there is nothing to keep.
                        _reel_names = ()
                    _runs = getattr(assistant, '_function_map', None) or {}
                    _protect |= {n for n in _reel_names if n in _runs}
            # The move-the-child tool, which only someone who joined a child's
            # chat has (create_agents_for_user).  No saved step names it, so
            # without this it is among the first the fit defers and the
            # parent's "move her to flash cards" never reaches it (hartos-16).
            if 'move_person_to_flow' in (getattr(assistant, '_function_map', None) or {}):
                _protect.add('move_person_to_flow')
            # stay_silent on a turn whose words the open mic heard
            # (_reuse_offer_silence): no saved step names it either, so the
            # fit would defer it first.  Not on any other turn, though the
            # cached seats can still run it.  Inline imports, as above.
            from core.agent_tool_menu import STAY_SILENT_TOOL as _silent_tool
            from hartos.threadlocal import thread_local_data as _turn_facts
            if (_turn_facts.get_open_mic() and _silent_tool in (
                    getattr(assistant, '_function_map', None) or {})):
                _protect.add(_silent_tool)
            # The camera while the person's camera is live (read above).
            if _camera_tool:
                _protect.add(_camera_tool)
            # A step whose recipe names its tools carries those and what is
            # protected above; the rest, the leg's own set with it, is
            # deferred whatever the room (fit_schema_to_ctx: the News
            # Channel turn of 28 Nov, the 8,192 window of 17 Dec).
            # "Names a tool" means a tool these seats hold, on a schema or
            # in a function map: a recipe's tool_name field also carries
            # words that are no tool ('None', 'Summarize'; 274 of 1,588
            # saved actions on the owner's desktop, rv_menu1), and those
            # must not narrow the menu.
            from core.agent_tool_menu import helper_tool_names
            _held = set()
            for _seat in (helper, assistant):
                _held |= helper_tool_names(_seat)
                _held |= set(getattr(_seat, '_function_map', None) or {})
            _names_tools = bool(_named_fns & _held)
            fit_schema_to_ctx(helper, protect=_protect, turn_protect=True,
                              step_names_tools=_names_tools)
            fit_schema_to_ctx(assistant, protect=_protect, turn_protect=True,
                              step_names_tools=_names_tools)

        # Gate on the set this actually mutates, not on the tags sibling the
        # inline version tested.  Both are written on adjacent lines at
        # construction (:2446-2447), so this is the same condition — it just
        # names the thing it uses.
        _attached = getattr(assistant, '_hart_attached_tools', None)
        if _attached is None:
            _fit()
            return False
        # Put the camera back on both seats: they are cached across turns and
        # the fit only removes, so a step walked before the camera went live
        # has already dropped it, and protecting it would keep nothing.
        if _camera_tool:
            from core.agent_tools import attach_for_names
            from integrations.service_tools import service_tool_registry
            attach_for_names([_camera_tool], helper, assistant,
                             service_tool_registry, _attached,
                             core_tools=getattr(
                                 assistant, '_hart_core_tools', None))
        _aid = user_tasks[user_prompt].current_action
        if not _aid:
            _fit()
            return False

        from integrations.service_tools import service_tool_registry
        _named = _reuse_action_tool_names(user_prompt, _aid)
        # ...and what its words name, so the one attach below hands the step
        # every tool the check will hold it to, on both seats.
        _named = _named + [n for n in _demanded if n not in _named]
        _nn = 0
        if _named:
            from core.agent_tools import attach_for_names
            _nn = attach_for_names(_named, helper, assistant,
                                   service_tool_registry, _attached,
                                   core_tools=getattr(
                                       assistant, '_hart_core_tools', None))
            # Log BOTH outcomes, not just the non-zero one.  The old
            # `if _nn:` made a resolved-nothing round indistinguishable from
            # a round that never ran, and that is exactly how this hook read
            # as healthy while doing nothing: measured live 2026-09-07/08
            # over 23 driven agents, "Tier-1 named attach" appeared ZERO
            # times and no line said why.
            # The SESSION KEY belongs on this half too.  These two branches
            # are one diagnostic pair -- the whole point is telling a
            # resolved-nothing round from a real one -- so identifying only
            # the empty half leaves the other half exactly as unattributable
            # as before.  MEASURED 2026-09-11 01:47:46, minutes after the
            # empty branch gained its key: "action 1 names ['google_search']
            # -> 1 tools" arrived with a reuse walk in flight AND daemon
            # traffic AND a second user's agents on the box, and there was no
            # way to say whose it was.
            _ctx_safe_log('info',
                          f"Tier-1 named attach: action {_aid} names {_named} "
                          f"-> {_nn} tools for session: {user_prompt}")
        else:
            # INFO, not debug.  gui_app.log captured ZERO "- DEBUG -" lines
            # across the whole 2026-09-11 drive (0 of 45,599), so at debug this
            # branch never reaches production and a resolved-nothing round stays
            # indistinguishable from one that never ran -- the exact gap the
            # both-outcomes logging was added to close.  Measured rid
            # d62-232532: "Tier-1 prompt narrow" fired for actions 1,2,3,4 and
            # "Tier-1 named attach" for action 1 only, with nothing saying why.
            #
            # The COUNT is what separates []'s causes, which is why it is in the
            # line: 0 = no recipe stored for this session (the helper's `except`
            # swallowed a KeyError), n < _aid = the id is past the end of the
            # stored list, n >= _aid = the action genuinely names no tool.
            # Offline against the real recipe the helper returns non-empty for
            # every one of actions 1,2,3,4,9, so live [] is the STORE, not the
            # helper -- five hypotheses were eliminated for want of this one
            # number (#828).
            # ...and the SESSION KEY, because the count alone is not attributable
            # on a live box.  Measured 2026-09-11 on the first drive that carried
            # this line: five occurrences all read "holds 1 action(s)" while the
            # agent under test (88719487304) has NINE actions in both its flow
            # recipes on disk -- and the surrounding log showed a rival driver
            # plus daemon traffic in the same window.  444 of 880 stored agents
            # are single-action stubs (#758), so "holds 1" is the NORMAL reading
            # for a stub and says nothing about this agent.
            _store = (recipes.get(user_prompt) or {}).get('actions') or []
            _ctx_safe_log('info',
                          f"Tier-1 named attach: action {_aid} names no tool "
                          f"(recipes store holds {len(_store)} action(s)) "
                          f"for session: {user_prompt}")

        # ── and RECONCILE the set with the server before it is offered ─────
        # The attach above only ever GROWS the schema, and until now nothing
        # downstream shrank it: measured 2026-09-22 on this box, ALL 60 HTTP
        # 400s in llm_outbound.jsonl + its .old rotation are autogen.reuse
        # Helper-seat bodies of 50-65 tools (6,067-7,712 schema tokens) against
        # an n_ctx of 4,096, while all 972 passing reuse calls are the
        # Assistant seat carrying the bounded 23 of MAIN_LEG_CORE_TOOLS.
        #
        # The count is not the rule -- the SAME 50-74-tool helper bodies
        # returned 200 from 04:59 to 08:04 and 400 afterwards, with no code
        # change between: llama_server_8080.log records the restart at 08:04
        # with n_ctx_slot = 4096.  The tool set is fixed at construction and
        # the context moved under it, so the reconciliation has to read the
        # live server, which fit_schema_to_ctx does.
        #
        # HERE, at the end of the one per-turn attach door, for exactly the
        # reason this function exists: it is the only place both walk loops and
        # all six advance sites pass through, so one call covers every
        # dispatch.  Deferral, not exclusion -- the callables stay in the
        # executors' _function_map and request_tools re-arms anything the agent
        # asks for (see core.agent_tools.defer_helper_schema).  The action's
        # own named tools are protected, so the authoritative selector above is
        # never undone by the budget below it.
        _fit(_named)
        return _nn
    except Exception as err:
        # WARNING, not debug -- same class as d6495f499.  A failure here
        # means the action is about to be dispatched without the tools its
        # own recipe names, which is indistinguishable at the outcome from
        # the model choosing not to call them.  At debug it said nothing at
        # all, which is why this defect survived two live drives and had to
        # be found by ABSENCE of the attach line.
        _ctx_safe_log('warning',
                      f"named attach skipped: {err} for session: {user_prompt}")
        # A failed attach must not also leave the schema unbounded.  It
        # protects the names this action resolved: the attach may have bound
        # them before the failure, and turn_protect makes this fit the turn's
        # record, so an empty one would let this fit and every later one in
        # the turn evict the action's own tools.
        _late_fit = locals().get('_fit')
        if _late_fit is not None:
            try:
                _late_fit(locals().get('_named') or ())
            except Exception as _fit_err:
                _ctx_safe_log('warning',
                              f"schema fit after the failed attach did not run: "
                              f"{_fit_err} for session: {user_prompt}")
        return False


from core.llm_outbound_logger import with_llm_context as _with_llm_context


@_with_llm_context('autogen.reuse')
def chat_agent(user_id, text, prompt_id, file_id, request_id):
    current_app.logger.info('--' * 100)
    user_message = text
    user_prompt = f'{user_id}_{prompt_id}'

    request_id_list[user_prompt] = request_id
    # A turn begins with no pause pending (helper_fun.clear_pause_request).
    helper_fun.clear_pause_request()
    try:
        if file_id:
            recent_file_id[user_id] = file_id

        # RUN BOUNDARY — deliberately OUTSIDE the cache guard below.
        # `chat_agent` is where a reuse RUN starts; `user_agents` is where AGENT
        # OBJECTS are cached, and the two have opposite lifetimes (agents want
        # to stay warm, run state wants to reset per run).  Binding the reset to
        # the cache miss is the defect this line exists to close: the reset
        # inside `create_agents_for_user` (:1081) only ever runs on a cache MISS,
        # and `user_agents` touch-on-reads its own TTL, so a regularly-used agent
        # never misses and never resets.
        #
        # Passing `user_tasks` is what makes this the RUN boundary and not just a
        # state wipe — clear_action_states then rewinds the action pointer too,
        # but only when the previous run went past the end of the recipe.  Both
        # stores, one authority; see its docstring for why that is safe here.
        # A rewind also opens the new run's evidence window (_reuse_start_run).
        _reuse_start_run(user_prompt)
        # Each run gets its own verifier re-asks, whatever its request id
        # (a daemon goal's runs share one; see _reuse_reask_counts).  The
        # agent cache is not a run boundary, so this is the only reset.  The
        # fabrication re-steers refill later, once a person's turn is known
        # to run (_reuse_refill_resteers).
        _reuse_forget_reasks(user_prompt)
        # A person's flow moves on when its goal is met (owner 2026-11-03):
        # judged here, before the warm-run start below, and a warm session
        # built for another flow is dropped so the builders run the new one.
        _reuse_settle_person_flow(user_id, prompt_id, user_prompt)

        # The clear above leaves the current action at ASSIGNED.  A cache MISS
        # starts it inside create_agents_for_user; a cache HIT (warm agents)
        # never reaches that call, so start it here through the same helper.
        # Without this the completion boundary's ASSIGNED ->
        # STATUS_VERIFICATION_REQUESTED write is refused and no warm run can
        # finish an action.  See _start_reuse_action.
        if user_prompt in user_agents and user_prompt in user_tasks:
            # A step held for the person's reply resumes on a genuine turn
            # only inside the main group's turn, below; any other turn
            # neither starts nor dispatches it and answers the waiting reply
            # (#161, High 4).
            _held = _reuse_held_step_gate(user_prompt, request_id, resume=False)
            if _held:
                return _held
            _start_reuse_action(user_prompt,
                                user_tasks[user_prompt].current_action,
                                "reuse: warm run")

        # Get or create agents for this user
        if user_prompt not in user_agents:
            llm_call_track[user_prompt] = {'count': 0, 'original_prompt': False}
            # A join that waits on the child's side is answered first: a yes
            # makes this person a member (and keeps their pick), a no or an
            # open ask is all this turn says (owner 2026-11-06).
            _join_reply = _reuse_pending_join_turn(user_id, prompt_id, later_turn=True)
            if _join_reply:
                return _join_reply
            # A person's persona is asked at their first use of the agent and
            # kept (owner 2026-11-06), so they are not asked again after 2 h
            # idle or a restart, while it is still one of the agent's personas.
            from core.flow_progress import stored_persona
            if user_prompt not in user_journey and stored_persona(
                    user_id, prompt_id, _reuse_agent_personas(prompt_id)):
                user_journey[user_prompt] = 'UseBot'
            if user_prompt not in user_journey:
                # Load-or-create.  `prompt_id not in agent_data.keys()` asked
                # only what was CACHED (keys() never runs the loader), so the
                # first REUSE turn after a restart set the agent's store to {}
                # without reading its file: its tools then saw no template and
                # no game sounds, and the next save wrote that empty store over
                # the creator's (review of fafa03c40, D0).  setdefault restores
                # the file first, and only an agent with none starts empty.
                agent_data.setdefault(prompt_id, {})
                role_agents[user_prompt] = create_agents_for_role(user_id, prompt_id)
                assistant, user_proxy, group_chat, manager, helper, stop = role_agents[user_prompt]
                if stop:
                    user_journey[user_prompt] = 'UseBot'
                    # action_message = user_tasks[user_prompt].get_action(user_tasks[user_prompt].current_action)['action']
                    # user_message = f"Perform this action -> Action #{user_tasks[user_prompt].current_action+1}:{action_message}"
                else:
                    user_journey[user_prompt] = 'Roles'
            if user_journey[user_prompt] == 'UseBot':
                create_schedule(prompt_id, user_id)
                user_agents[user_prompt] = create_agents_for_user(user_id, prompt_id)
                user_journey[user_prompt] = 'UseBot'
        if user_journey[user_prompt] == 'Roles':
            assistant, user_proxy, group_chat, manager, helper, stop = role_agents[user_prompt]
            # A turn of the role group, on its own model, not the one an
            # earlier turn built the group on (#172).
            _role_turn_start = len(group_chat.messages)
            with helper_fun.group_turn(role_agents[user_prompt], config_list,
                                       user_prompt, 'reuse-role') as runs:
                if not runs:
                    from core.agent_tools import held_for_another_turn_reply
                    return held_for_another_turn_reply()
                result = user_proxy.initiate_chat(manager, message=user_message, speaker_selection={"speaker": "assistant"},
                                                  clear_history=False)
            # The persona-selection chat's selector yields too (#129): a
            # round it ended for the person is the turn's pause, not the
            # role chat's last line.
            if helper_fun.pause_requested():
                return helper_fun.answer_the_pause(
                    user_prompt, None, 'reuse persona selection')
            # A join this chat asked for waits on the child's side: the turn
            # says so and builds nothing, so the joiner's next turn reads the
            # answer.  Live 2026-11-11 (build 71): the asking turn went on to
            # build the father's own session, his next turn skipped the join
            # check (it runs only before a session exists) and the child's yes
            # was never read.  A yes already given joins here and the turn
            # goes on as a member, as the cold path does.
            _join_reply = _reuse_pending_join_turn(user_id, prompt_id)
            if _join_reply:
                return _join_reply
            # Print the chat summary
            current_app.logger.info("\n=== Chat Summary ===")
            # current_app.logger.info(result.summary)

            # Print the full chat history
            # current_app.logger.info("\n=== Full response ===")
            # current_app.logger.info(result)

            last_message = group_chat.messages[-1]
            # The person moves on to their session only when this turn saved
            # their persona or made their join (the tool answered
            # 'terminate'), or a join completed above with the chat's own
            # TERMINATE, as before.  The prompt tells the model to "return
            # TERMINATE" after update_persona, so a TERMINATE after a REFUSED
            # call moved the parent on with no persona, onto the child's flow
            # (review of a4afb2b15, rv_spj): the person is answered instead.
            _said_terminate = 'terminate' in str(last_message.get('content') or '').lower()
            if not (_reuse_role_turn_settled(group_chat.messages, _role_turn_start)
                    or (_said_terminate and user_journey.get(user_prompt) == 'UseBot')):
                # The assistant's own words; never a tool's note to the model.
                return _reuse_role_reply(group_chat.messages, _role_turn_start,
                                         prompt_id)

            # What the person said in the persona chat goes on to their
            # session, not this request's words alone: the session's first
            # order was built from the persona answer only (live 18 Dec 2026,
            # a first visit to the speech agent: the name given before the
            # persona question stood in 0 of 24 main-group bodies, and the
            # agent asked for it).  The words are the model's to read.
            user_message = _reuse_persons_words(
                group_chat.messages, user_proxy.name) or user_message
            user_agents[user_prompt] = create_agents_for_user(user_id, prompt_id)
            user_journey[user_prompt] = 'UseBot'
            create_schedule(prompt_id, user_id)
        else:
            # Preserve the existing numeric conversion for established reuse.
            # The role-selection handoff previously kept the original ID.
            prompt_id = int(prompt_id)

        # The cold path (create_agents_for_user) tried to start action 1
        # above; _start_reuse_action refuses a step held for the person, so it
        # meets the same gate here and neither path dispatches a held step on
        # a background turn (#161).  A person's turn goes on with the step
        # still held; it resumes inside the main group's turn, below.
        _held = _reuse_held_step_gate(user_prompt, request_id, resume=False)
        if _held:
            return _held
        # All ready sessions enter the same replay loop. It owns first-action
        # seeding, tool attachment, evidence checks, advancement and synthesis.
        # The former role-selection loop only recognized ChatInstructor's
        # TERMINATE token, so a terminal verifier verdict stranded action 1.
        assistant, user_proxy, group_chat, manager, helper, multi_role_agent, time_agent, time_user, group_chat_1, manager_1, chat_instructor, visual_agent_group = user_agents[user_prompt]
        role = get_role(user_id, prompt_id)
        # A turn of the session's main group: seen by a turn on another model,
        # which then never switches it mid-turn, and on its own model, not the
        # one an earlier turn built the group on (#172).  The time and visual
        # groups hold their own agents and are left to their own runs.
        with helper_fun.group_turn((group_chat, manager), config_list,
                                   user_prompt, 'reuse') as runs:
            if not runs:
                from core.agent_tools import held_for_another_turn_reply
                return held_for_another_turn_reply()
            # Only a turn that runs releases the step held for the person:
            # a held turn answered above with the step still waiting, so its
            # "send the same message again" is true.  When the gate resumed
            # it, the step is started now, the start the cold path could not do.
            _held = _reuse_held_step_gate(user_prompt, request_id)
            if _held:
                return _held
            _cur = getattr(user_tasks.get(user_prompt), 'current_action', None)
            if (isinstance(_cur, int)
                    and get_action_state(user_prompt, _cur) != ActionState.IN_PROGRESS):
                _start_reuse_action(user_prompt, _cur, "reuse: after the held-step gate")
            # This turn runs: a person's turn gets the whole re-steer budget.
            _reuse_refill_resteers(user_prompt, request_id)
            response = get_agent_response(assistant, chat_instructor, helper, user_proxy, manager, group_chat,
                                          user_message, role, user_id, prompt_id, request_id)
        # The greeting once per session, not again at the start of a later
        # reply (live 18:59:16 and 19:01:04, see _reuse_greet_once).
        response = _reuse_greet_once(user_prompt, response, turn=request_id)
        if isinstance(response, str) and response.strip():
            _reuse_spoke(user_prompt)
        llm_call_track[user_prompt]['count'] = 0
        llm_call_track[user_prompt]['original_prompt'] = True
        return response
    except Exception as e:
        current_app.logger.info(f'Some ERROR IN REUSE RECIPE {e}')
        raise


def _main_group_turn(user_prompt, message):
    """The session's multi_role_agent says ``message`` into its main group,
    as a turn of that group on this thread's model (#172).  Returns the group
    chat, or None when the turn did not run because another turn of the
    group is running on a different model.  crossbar_multiagent's two legs
    and the time agent's connect_time_main tool drive the main group this
    one way."""
    (_assistant, _user_proxy, group_chat, manager, _helper, multi_role_agent,
     *_rest) = user_agents[user_prompt]
    with helper_fun.group_turn((group_chat, manager), config_list,
                               user_prompt, 'reuse') as runs:
        if not runs:
            return None
        multi_role_agent.initiate_chat(manager, message=message, speaker_selection={"speaker": "assistant"},
                                       clear_history=False)
    return group_chat


def crossbar_multiagent(msg):
    # TO DELETE (noted 2026-11-21): nothing publishes to the multichat topic
    # any more.  send_message_to_roles was its only publisher and now answers
    # from the asked agent's saved notes (core.persona_registry
    # ._send_message_to_roles_impl), because this receiver runs the other
    # person's whole step-holding group on the sender's words.  Kept until the
    # hart-crossbar subscription (hartos/crossbar_server.py on_event) goes.
    current_app.logger.info("insde crossbar_multiagent")
    current_app.logger.info('--' * 100)

    user_prompt = f"{msg['user_id']}_{msg['caller_prompt_id']}"
    message = f"Role: {msg['caller_role']}\n Message: {msg['message']}"
    group_chat = _main_group_turn(user_prompt, message)
    if group_chat is None:
        return
    last_message = group_chat.messages[-1]
    if last_message['content'] == 'TERMINATE':
        last_message = group_chat.messages[-2]

    # sending response to receiver agent
    send_message_to_user1(msg['user_id'], last_message, msg['message'], msg['caller_prompt_id'])

    user_prompt = f"{msg['caller_user_id']}_{msg['caller_prompt_id']}"
    message = f"Role: {msg['role']}\n Message: {last_message}"
    group_chat = _main_group_turn(user_prompt, message)
    if group_chat is None:
        return
    last_message = group_chat.messages[-1]
    if last_message['content'] == 'TERMINATE':
        last_message = group_chat.messages[-2]

    # sending response to caller agent
    send_message_to_user1(msg['caller_user_id'], last_message, msg['message'], msg['caller_prompt_id'])

def acknowledgment(user_id,prompt_id,request_id):
    user_prompt = f'{user_id}_{prompt_id}'
    author, assistant_agent, executor, group_chat, manager, chat_instructor,agents_object = user_agents[user_prompt]
    group_chat.messages.append({'content':f'GOT MESSAGE ACKNOWLEDGEMENT FOR {request_id}','role':'user','name':'Helper'})
