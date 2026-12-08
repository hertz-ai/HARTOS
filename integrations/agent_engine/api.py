"""
Unified Agent Goal Engine - API Blueprint

Unified endpoints for products + goals of any type.
10 endpoints total (5 product + 5 goal).
"""
import logging
from flask import Blueprint, request, jsonify, g

from integrations.social.auth import holds_central_role, require_auth, require_admin
from core.auth_local import require_local_or_token

logger = logging.getLogger('hevolve_social')

agent_engine_bp = Blueprint('agent_engine', __name__)


# ─── Products ───

#: What a person may write on their own product.  is_platform_product (a
#: product of HevolveAI's own: its sales prompt is signed by HevolveAI's
#: founder, and the platform's self-marketing takes the first such row) is
#: the steward's alone (holds_central_role); the row's id, owner and times
#: are the server's.  Review of d2ad38b22: any signed-in person set the
#: flag on POST or PUT and got their product signed as HevolveAI's founder.
_PRODUCT_WRITABLE = ('name', 'description', 'tagline', 'product_url', 'logo_url',
                     'category', 'target_audience', 'unique_value_prop',
                     'keywords', 'status')


def _platform_flag(data) -> bool:
    """The is_platform_product a request may set: the steward's word, else
    False."""
    return bool((data or {}).get('is_platform_product')) and holds_central_role(g.user)


def _blank_name(data) -> bool:
    return not str((data or {}).get('name') or '').strip()


@agent_engine_bp.route('/api/marketing/products', methods=['POST'])
@require_auth
def create_product():
    from .goal_manager import ProductManager

    data = request.get_json() or {}
    if _blank_name(data):
        return jsonify({'success': False, 'error': 'name is required'}), 400

    result = ProductManager.create_product(
        g.db,
        name=data['name'],
        owner_id=str(g.user.id),
        description=data.get('description', ''),
        tagline=data.get('tagline', ''),
        product_url=data.get('product_url', ''),
        logo_url=data.get('logo_url', ''),
        category=data.get('category', 'general'),
        target_audience=data.get('target_audience', ''),
        unique_value_prop=data.get('unique_value_prop', ''),
        keywords=data.get('keywords', []),
        is_platform_product=_platform_flag(data),
    )
    return jsonify(result), 201 if result.get('success') else 400


@agent_engine_bp.route('/api/marketing/products', methods=['GET'])
@require_auth
def list_products():
    from .goal_manager import ProductManager

    owner_id = request.args.get('owner_id', str(g.user.id))
    status = request.args.get('status')
    products = ProductManager.list_products(g.db, owner_id=owner_id, status=status)
    return jsonify({'success': True, 'products': products})


@agent_engine_bp.route('/api/marketing/products/<product_id>', methods=['GET'])
@require_auth
def get_product(product_id):
    from .goal_manager import ProductManager
    return jsonify(ProductManager.get_product(g.db, product_id))


@agent_engine_bp.route('/api/marketing/products/<product_id>', methods=['PUT'])
@require_auth
def update_product(product_id):
    from .goal_manager import ProductManager
    from integrations.social.models import Product

    product = g.db.query(Product).filter_by(id=product_id).first()
    if not product:
        return jsonify({'success': False, 'error': 'Product not found'}), 404
    if str(product.owner_id) != str(g.user.id):
        return jsonify({'success': False, 'error': 'Not authorized'}), 403

    data = request.get_json() or {}
    if 'name' in data and _blank_name(data):
        return jsonify({'success': False, 'error': 'name is required'}), 400
    changes = {k: v for k, v in data.items() if k in _PRODUCT_WRITABLE}
    if 'is_platform_product' in data and holds_central_role(g.user):
        changes['is_platform_product'] = bool(data['is_platform_product'])
    result = ProductManager.update_product(g.db, product_id, **changes)
    return jsonify(result)


@agent_engine_bp.route('/api/marketing/products/<product_id>', methods=['DELETE'])
@require_auth
def delete_product(product_id):
    from .goal_manager import ProductManager
    from integrations.social.models import Product

    product = g.db.query(Product).filter_by(id=product_id).first()
    if not product:
        return jsonify({'success': False, 'error': 'Product not found'}), 404
    if str(product.owner_id) != str(g.user.id):
        return jsonify({'success': False, 'error': 'Not authorized'}), 403

    return jsonify(ProductManager.delete_product(g.db, product_id))


# ─── Goals (unified — any goal_type) ───

@agent_engine_bp.route('/api/goals', methods=['POST'])
@require_auth
def create_goal():
    from .goal_manager import GoalManager, get_registered_types

    data = request.get_json() or {}
    goal_type = data.get('goal_type', '')
    if not goal_type:
        return jsonify({'success': False, 'error': 'goal_type is required'}), 400
    if goal_type not in get_registered_types():
        return jsonify({'success': False,
                        'error': f'Unknown goal_type: {goal_type}. '
                                 f'Available: {get_registered_types()}'}), 400
    if not data.get('title'):
        return jsonify({'success': False, 'error': 'title is required'}), 400

    result = GoalManager.create_goal(
        g.db,
        goal_type=goal_type,
        title=data['title'],
        description=data.get('description', ''),
        config=data.get('config', {}),
        product_id=data.get('product_id'),
        spark_budget=data.get('spark_budget', 200),
        created_by=str(g.user.id),
    )
    return jsonify(result), 201 if result.get('success') else 400


@agent_engine_bp.route('/api/goals', methods=['GET'])
@require_auth
def list_goals():
    from .goal_manager import GoalManager

    goal_type = request.args.get('goal_type')
    status = request.args.get('status')
    product_id = request.args.get('product_id')
    goals = GoalManager.list_goals(g.db, goal_type=goal_type,
                                   status=status, product_id=product_id)
    return jsonify({'success': True, 'goals': goals})


# One goal is read or steered only by whoever dashboard_service.may_steer
# admits (its owner -- an agent counts as its owner --, an admin, or this
# machine for a goal no person owns), through the same gate and the same
# transition rule as /api/social/dashboard/agents/<id>/...  Review of
# 924b8e9dc: these three had a second rule (`created_by and created_by !=
# g.user.id`), under which a goal with no created_by was anyone's to pause or
# archive, an archived goal could be revived, the owner and an admin were
# refused when created_by was a label, and 404 vs 403 told which ids exist.

def _steer_goal(goal_id, verb):
    """Run ``verb`` through dashboard_service.steer_response; the answer."""
    from integrations.social.dashboard_service import steer_response, steering_caller
    body, code = steer_response(g.db, goal_id, verb=verb,
                                caller=steering_caller(),
                                actor_id=str(g.user.id),
                                reason=f'/api/goals {verb}')
    return jsonify(body), code


@agent_engine_bp.route('/api/goals/<goal_id>', methods=['GET'])
@require_auth
def get_goal(goal_id):
    from .goal_manager import GoalManager
    from integrations.social.dashboard_service import goal_to_steer, steering_caller
    _, refused = goal_to_steer(g.db, goal_id, 'read', steering_caller(),
                               str(g.user.id), audit=False)
    if refused:
        return jsonify({'success': False, 'data': refused}), 403
    return jsonify(GoalManager.get_goal(g.db, goal_id))


@agent_engine_bp.route('/api/goals/<goal_id>/status', methods=['PATCH'])
@require_auth
def update_goal_status(goal_id):
    """Set a goal's status by the steering verb that reaches it: 'paused'
    (pause), 'active' (resume, only from paused), 'archived' (cancel).  Any
    other status is not settable from outside (400)."""
    from integrations.social.dashboard_service import steer_response, steering_caller

    data = request.get_json() or {}
    body, code = steer_response(g.db, goal_id, status=data.get('status'),
                                caller=steering_caller(),
                                actor_id=str(g.user.id),
                                reason='/api/goals status')
    return jsonify(body), code


@agent_engine_bp.route('/api/goals/<goal_id>', methods=['DELETE'])
@require_auth
def delete_goal(goal_id):
    """Archive a goal: the cancel verb."""
    return _steer_goal(goal_id, 'cancel')


# ─── Speculative Execution ───

@agent_engine_bp.route('/api/agent-engine/speculation/<speculation_id>', methods=['GET'])
@require_auth
def get_speculation_status(speculation_id):
    """Get the status of a speculative dispatch (expert background task)."""
    from .speculative_dispatcher import get_speculative_dispatcher
    dispatcher = get_speculative_dispatcher()
    return jsonify(dispatcher.get_speculation_status(speculation_id))


@agent_engine_bp.route('/api/agent-engine/stats', methods=['GET'])
@require_auth
def get_engine_stats():
    """Get agent engine stats: active speculations, energy consumed, models."""
    from .speculative_dispatcher import get_speculative_dispatcher
    from .model_registry import model_registry
    dispatcher = get_speculative_dispatcher()
    return jsonify({
        'success': True,
        'speculation': dispatcher.get_stats(),
        'models': [m.to_dict() for m in model_registry.list_models()],
    })


@agent_engine_bp.route('/api/agent-engine/guardrails', methods=['GET'])
@require_auth
def get_guardrail_status():
    """Get guardrail system status.

    The two tables are read-only views (MappingProxyType), which jsonify
    cannot write, so the answer carries plain copies; the views stay
    read-only (tests/unit/test_the_guardrail_status_route_answers.py)."""
    from security.hive_guardrails import (
        HiveCircuitBreaker, CONSTITUTIONAL_RULES, COMPUTE_CAPS,
        WORLD_MODEL_BOUNDS,
    )
    return jsonify({
        'success': True,
        'circuit_breaker': HiveCircuitBreaker.get_status(),
        'constitutional_rules_count': len(CONSTITUTIONAL_RULES),
        'compute_caps': dict(COMPUTE_CAPS),
        'world_model_bounds': dict(WORLD_MODEL_BOUNDS),
    })


# ─── Agent Ledger ───
#
# SmartLedger is per-(agent_id, session_id): each agent goal creates
# its own ledger file at ``<get_agent_data_dir()>/ledger_<agent>_<session>.json``
# (see ``agent_ledger.core.SmartLedger.__init__``).  The admin Task
# Ledger view wants the UNION across all of them, so these handlers
# walk the storage dir and aggregate in-memory.
#
# Original T18 commit (4e4554e) used ``SmartLedger.get_instance()`` /
# ``ledger.list_tasks()`` / ``ledger.get_stats()`` — none of which
# exist on SmartLedger; the route family never worked.  Rewritten to
# use the actual public API: ``ledger.tasks``, ``ledger.get_task``,
# ``ledger.get_progress_summary``.
#
# JSON-backend only.  When a deployment switches to RedisBackend, the
# filesystem walk misses Redis-resident tasks; that path needs a
# separate Redis SCAN-based aggregator (TODO).
#
# Filename pattern is strict UUID_UUID to reject path-traversal
# attempts (``ledger_..%2F..%2Fetc.json``) and also to safely skip
# sibling files like ``benchmark_ledger.json`` that share the
# directory.

import re as _re

# Real on-disk session_id formats observed in production
# (see ~/Documents/Nunba/data/agent_data/):
#   ledger_<uuid>_<uuid>.json         — encounter / icebreaker agents
#   ledger_<uuid>_<numeric>.json      — autoresearch / langchain sessions
#   ledger_<uuid>_<arbitrary>.json    — possible future formats
# So agent_id is anchored to strict UUID (every visible filename has one),
# but session_id is any safe identifier — alphanumeric / hyphen /
# underscore.  Anchored ^...$ + restricted charset prevents both
# path traversal (no ``..%2F``, no ``/``) and matches against sibling
# files like ``benchmark_ledger.json`` that share the directory.
_LEDGER_UUID_RE = (r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}'
                   r'-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')
_LEDGER_FILENAME = _re.compile(
    rf'^ledger_(?P<agent>{_LEDGER_UUID_RE})_(?P<session>[A-Za-z0-9_\-]+)\.json$'
)


def _in_progress_ledger_names(storage_dir):
    """File names of the ledgers in ``storage_dir`` that hold a task in
    progress: the ones whose saved state says so
    (``SmartLedger.keys_in_progress``), plus any ledger this process holds
    open whose in-memory state has one.  _iter_ledgers hands an open ledger
    back from the cache, so its unsaved state is what the reaper always
    examined; it still is.

    None when the agent_ledger on the path predates the index (a partial
    hot-swap, an older install): the caller then walks every file, as it did
    before the index existed.
    """
    from agent_ledger import factory
    from agent_ledger.core import SmartLedger

    keys_in_progress = getattr(SmartLedger, 'keys_in_progress', None)
    cached_ledgers = getattr(factory, 'cached_ledgers', None)
    if keys_in_progress is None or cached_ledgers is None:
        logger.warning("agent_ledger has no in-progress index; walking every ledger")
        return None
    names = {f'{key}.json' for key in keys_in_progress(str(storage_dir))}
    for ledger in cached_ledgers():
        name = ledger.ledger_file.name
        if (name not in names and ledger.has_work_in_progress()
                and (storage_dir / name).is_file()):
            names.add(name)
    return sorted(names)


def _iter_ledgers(agent_filter=None, in_progress_only=False):
    """Yield ``(agent_id, session_id, SmartLedger)`` for every JSON
    ledger file in ``get_agent_data_dir()``.

    Honours the per-(agent, session) cache from
    ``agent_ledger.factory.get_or_create_ledger`` so repeat polls
    don't re-parse JSON each time.  ``prefer_redis=False`` because
    we are explicitly walking on-disk JSON files; a RedisBackend
    instance would not surface them via ``Path.glob``.

    ``in_progress_only`` yields only the ledgers holding a task in
    progress (``_in_progress_ledger_names``), without opening the rest:
    the zombie reaper's walk, whose cost then follows the work in flight
    rather than every session on disk.
    """
    from agent_ledger.factory import get_or_create_ledger
    from core.platform_paths import get_agent_data_dir
    from pathlib import Path

    storage_dir = Path(get_agent_data_dir())
    if not storage_dir.is_dir():
        return
    names = _in_progress_ledger_names(storage_dir) if in_progress_only else None
    if names is None:
        names = (f.name for f in storage_dir.glob('ledger_*.json'))
    for name in names:
        m = _LEDGER_FILENAME.match(name)
        if not m:
            # benchmark_ledger.json, malformed names, traversal attempts.
            continue
        agent_id, session_id = m.group('agent'), m.group('session')
        if agent_filter and agent_id != agent_filter:
            continue
        try:
            ledger = get_or_create_ledger(
                agent_id=agent_id,
                session_id=session_id,
                use_cache=True,
                storage_dir=str(storage_dir),
                prefer_redis=False,
            )
            yield agent_id, session_id, ledger
        except Exception as e:
            logger.warning(f"Skipped ledger {name}: {e}")
            continue


@agent_engine_bp.route('/api/agent-engine/ledger/tasks', methods=['GET'])
@require_local_or_token
def list_ledger_tasks():
    """List tasks aggregated across all per-session SmartLedgers.

    Query params:
      ``status``    — TaskStatus value (e.g. ``in_progress``, ``completed``)
      ``agent_id``  — filter to one agent's ledgers (UUID)
      ``limit``     — max tasks returned (1..1000, default 50)
      ``group``     — when ``hierarchy``, return tasks grouped as
                       prompt → session → flow → [actions] via
                       ``SmartLedger.list_grouped_by_recipe_hierarchy``
                       (Phase 1 helper).  Used by the admin
                       ``TaskLedgerPage`` 4-level expand tree.  When
                       omitted, returns the flat task list (existing
                       behaviour, every existing caller still works).
                       See ``docs/architecture/TASK_LEDGER_PERSISTENCE_PLAN.md``
                       §3 Phase 4 for the rationale.
    """
    try:
        from agent_ledger import TaskStatus
    except ImportError:
        return jsonify({'success': False,
                        'error': 'agent_ledger not installed'}), 501
    try:
        # ── Opt-in hierarchical shape ──────────────────────────────
        # When ?group=hierarchy is passed, delegate to the single
        # canonical reader (the Phase 1 helper) and return the nested
        # dict directly.  No parallel directory walker; flat path
        # below remains the default for every existing caller
        # (zombie_reaper, the curl-based ops scripts, any operator who
        # didn't ask for the new shape).
        if (request.args.get('group') or '').strip().lower() == 'hierarchy':
            return _list_ledger_tasks_grouped()

        # TaskStatus enum values are lowercase ('pending', 'in_progress',
        # 'completed', 'blocked', 'failed').  Frontends commonly expose
        # the enum NAMES (uppercase) in their UI — historically the
        # TaskLedger admin page's `STATUS_COLORS` dict keys were
        # uppercase and sent verbatim, producing "Unknown status: PENDING"
        # 400s.  Lowercase here so curl, the admin page, and any future
        # UI accept either case.  by_status keys in the stats response
        # are already lowercase so the round-trip is consistent.
        status_filter = (request.args.get('status') or '').strip().lower() or None
        agent_filter = request.args.get('agent_id')
        try:
            limit = max(1, min(int(request.args.get('limit', 50)), 1000))
        except (TypeError, ValueError):
            limit = 50

        status_enum = None
        if status_filter:
            try:
                status_enum = TaskStatus(status_filter)
            except ValueError:
                return jsonify({'success': False,
                                'error': f'Unknown status: {status_filter}'}), 400

        all_tasks = []
        for agent_id, session_id, ledger in _iter_ledgers(agent_filter):
            for task in ledger.tasks.values():
                if status_enum is not None and task.status != status_enum:
                    continue
                all_tasks.append({
                    **task.to_dict(),
                    'agent_id': agent_id,
                    'session_id': session_id,
                })
                if len(all_tasks) >= limit:
                    break
            if len(all_tasks) >= limit:
                break

        return jsonify({
            'success': True,
            'tasks': all_tasks,
            'total': len(all_tasks),
        })
    except Exception:
        logger.exception("list_ledger_tasks failed")
        return jsonify({'success': False,
                        'error': 'Internal server error'}), 500


def _list_ledger_tasks_grouped():
    """Handler for ``?group=hierarchy`` — returns
    ``{prompt_id: {session_id: {flow_id_str: [{action_id, task}, ...]}}}``.

    JSON cannot use int dict keys, so flow_id ints are stringified at
    the wire boundary.  Task dicts inside each flow keep their full
    ``to_dict`` shape (status, state_history, recipe_*, etc.) so the
    dashboard renderer has everything it needs without a second call.
    """
    try:
        from agent_ledger.core import SmartLedger
    except ImportError:
        return jsonify({'success': False,
                        'error': 'agent_ledger not installed'}), 501
    try:
        ledger_dir = _agent_data_dir()  # existing helper, same dir
                                         # _iter_ledgers walks
        raw_groups = SmartLedger.list_grouped_by_recipe_hierarchy(ledger_dir)

        # Wire-format conversion:
        #   * stringify flow_id (JSON dict keys must be strings)
        #   * shape inner list as [{action_id, task: {...}}, ...] so the
        #     consumer doesn't have to know we used a tuple internally
        wire = {}
        for prompt_id, sessions in raw_groups.items():
            wire_sessions = {}
            for session_id, flows in sessions.items():
                wire_flows = {}
                for flow_id, action_tuples in flows.items():
                    wire_flows[str(flow_id)] = [
                        {'action_id': action_id, 'task': task_dict}
                        for action_id, task_dict in action_tuples
                    ]
                wire_sessions[session_id] = wire_flows
            wire[prompt_id] = wire_sessions

        return jsonify({
            'success': True,
            'groups': wire,
        })
    except Exception:
        logger.exception("list_ledger_tasks (grouped) failed")
        return jsonify({'success': False,
                        'error': 'Internal server error'}), 500


def _agent_data_dir():
    """Return the directory ``_iter_ledgers`` walks.  Single source of
    truth: ``core.platform_paths.get_agent_data_dir`` — the same helper
    the flat handler uses via ``_iter_ledgers``."""
    from core.platform_paths import get_agent_data_dir
    return get_agent_data_dir()


@agent_engine_bp.route('/api/agent-engine/ledger/tasks/<task_id>', methods=['GET'])
@require_local_or_token
def get_ledger_task(task_id):
    """Get a single task by ID, searching across all per-session ledgers."""
    try:
        for agent_id, session_id, ledger in _iter_ledgers():
            task = ledger.get_task(task_id)
            if task is not None:
                return jsonify({
                    'success': True,
                    'task': {
                        **task.to_dict(),
                        'agent_id': agent_id,
                        'session_id': session_id,
                    },
                })
        return jsonify({'success': False, 'error': 'Task not found'}), 404
    except ImportError:
        return jsonify({'success': False,
                        'error': 'agent_ledger not installed'}), 501
    except Exception:
        logger.exception("get_ledger_task failed")
        return jsonify({'success': False,
                        'error': 'Internal server error'}), 500


def _daemon_liveness() -> dict:
    """Agent-daemon liveness, read IN THIS PROCESS.  Never raises.

    WHY THIS LIVES HERE, not in a separate probe: Flask is the process
    that actually starts the daemon, so ``_thread.is_alive()`` read from
    a request handler is the ground truth.  A probe running in ANY other
    process (the MCP server, a script) imports its own copy of
    ``agent_daemon`` and reads a fresh-zero singleton — the 2026-06-09
    "shadow module" incident.  ``mcp/agent_status`` already routes the
    LEDGER through this route's loopback for exactly that reason, but
    kept reading liveness off its own module attrs, so it reported
    ``daemon_thread_alive=false`` and then appended a hint telling the
    caller to disbelieve it.  Both halves now come from one authority.

    The three fields together are what makes a diagnosis possible —
    2026-08-16 cost six wrong root-cause attempts because no single
    signal could separate these cases:

        thread_alive=True,  tick_count rising  -> healthy
        thread_alive=False                     -> genuinely stopped
        thread_alive=True,  tick_count static  -> hung inside a tick

    ``running`` is the daemon's own intent flag; a True/False split
    against ``thread_alive`` is the zombie case the supervisor in
    ``integrations.agent_engine.__init__`` restarts on.

    Read-only by construction: no attribute is written, no thread is
    started, nothing is timed.  Callers that predate this key are
    unaffected — it is purely additive to the response.
    """
    try:
        from integrations.agent_engine.agent_daemon import agent_daemon
    except Exception as exc:
        return {'available': False, 'reason': f'import failed: {exc}'}
    try:
        thread = getattr(agent_daemon, '_thread', None)
        return {
            'available': True,
            'running': bool(getattr(agent_daemon, '_running', False)),
            'thread_alive': bool(thread is not None and thread.is_alive()),
            'tick_count': int(getattr(agent_daemon, '_tick_count', 0) or 0),
            'source': 'flask_in_process',
        }
    except Exception as exc:
        return {'available': False, 'reason': f'read failed: {exc}'}


@agent_engine_bp.route('/api/agent-engine/ledger/stats', methods=['GET'])
@require_local_or_token
def get_ledger_stats():
    """Aggregate ledger stats across all per-session SmartLedgers.

    Sums per-status counts and totals over every JSON ledger in
    ``get_agent_data_dir()``.  ``by_status`` keys are TaskStatus
    string values (``pending``, ``in_progress``, ...) — the dict
    returned by ``SmartLedger.get_task_state_summary`` uses enum
    keys, so we coerce to ``.value`` for JSON serialization.

    Also returns ``daemon`` — see ``_daemon_liveness``.  The ledger
    says what HAS happened; the daemon block says whether anything
    still CAN.  A stale ledger plus a dead thread is an outage; a
    stale ledger plus a live thread is an empty queue.  They are only
    distinguishable together, which is why they share one response.
    """
    try:
        total = 0
        sessions = 0
        by_status = {}
        for _agent_id, _session_id, ledger in _iter_ledgers():
            sessions += 1
            for task in ledger.tasks.values():
                total += 1
                key = task.status.value if hasattr(task.status, 'value') else str(task.status)
                by_status[key] = by_status.get(key, 0) + 1
        return jsonify({
            'success': True,
            'stats': {
                'total': total,
                'sessions': sessions,
                'by_status': by_status,
            },
            'daemon': _daemon_liveness(),
        })
    except ImportError:
        return jsonify({'success': False,
                        'error': 'agent_ledger not installed'}), 501
    except Exception:
        logger.exception("get_ledger_stats failed")
        return jsonify({'success': False,
                        'error': 'Internal server error'}), 500


# ─── IP Protection ───

@agent_engine_bp.route('/api/ip/patents', methods=['GET'])
@require_auth
def list_patents():
    from .ip_service import IPService
    status = request.args.get('status')
    patents = IPService.list_patents(g.db, status=status)
    return jsonify({'success': True, 'patents': patents})


@agent_engine_bp.route('/api/ip/patents', methods=['POST'])
@require_auth
def create_patent():
    from .ip_service import IPService
    data = request.get_json() or {}
    if not data.get('title'):
        return jsonify({'success': False, 'error': 'title is required'}), 400
    result = IPService.create_patent(
        g.db,
        title=data['title'],
        claims=data.get('claims', []),
        abstract=data.get('abstract', ''),
        description=data.get('description', ''),
        filing_type=data.get('filing_type', 'provisional'),
        verification_metrics=data.get('verification_metrics'),
        evidence=data.get('evidence'),
        goal_id=data.get('goal_id'),
        created_by=str(g.user.id),
    )
    return jsonify({'success': True, 'patent': result}), 201


@agent_engine_bp.route('/api/ip/patents/<patent_id>', methods=['GET'])
@require_auth
def get_patent(patent_id):
    from .ip_service import IPService
    result = IPService.get_patent(g.db, patent_id)
    if not result:
        return jsonify({'success': False, 'error': 'Patent not found'}), 404
    return jsonify({'success': True, 'patent': result})


@agent_engine_bp.route('/api/ip/patents/<patent_id>/status', methods=['PATCH'])
@require_auth
def update_patent_status(patent_id):
    from .ip_service import IPService
    data = request.get_json() or {}
    status = data.get('status')
    if not status:
        return jsonify({'success': False, 'error': 'status is required'}), 400
    result = IPService.update_patent_status(
        g.db, patent_id, status,
        application_number=data.get('application_number'),
        patent_number=data.get('patent_number'),
    )
    if not result:
        return jsonify({'success': False, 'error': 'Patent not found'}), 404
    return jsonify({'success': True, 'patent': result})


@agent_engine_bp.route('/api/ip/infringements', methods=['GET'])
@require_auth
def list_infringements():
    from .ip_service import IPService
    patent_id = request.args.get('patent_id')
    status = request.args.get('status')
    infringements = IPService.list_infringements(g.db, patent_id=patent_id, status=status)
    return jsonify({'success': True, 'infringements': infringements})


@agent_engine_bp.route('/api/ip/infringements', methods=['POST'])
@require_auth
def create_infringement():
    from .ip_service import IPService
    data = request.get_json() or {}
    if not data.get('infringer_name'):
        return jsonify({'success': False, 'error': 'infringer_name is required'}), 400
    result = IPService.create_infringement(
        g.db,
        patent_id=data.get('patent_id', ''),
        infringer_name=data['infringer_name'],
        infringer_url=data.get('infringer_url', ''),
        evidence_summary=data.get('evidence_summary', ''),
        risk_level=data.get('risk_level', 'low'),
    )
    return jsonify({'success': True, 'infringement': result}), 201


@agent_engine_bp.route('/api/ip/loop-health', methods=['GET'])
@require_auth
def get_loop_health():
    """Self-improving loop dashboard — flywheel health + detected loopholes."""
    from .ip_service import IPService
    return jsonify({'success': True, 'data': IPService.get_loop_health()})


@agent_engine_bp.route('/api/ip/verify', methods=['GET'])
@require_auth
def verify_loop():
    """Verify exponential improvement — gates patent filing."""
    from .ip_service import IPService
    days = request.args.get('days', 30, type=int)
    result = IPService.verify_exponential_improvement(g.db, days=days)
    return jsonify({'success': True, 'data': result})


@agent_engine_bp.route('/api/ip/moat', methods=['GET'])
@require_auth
def get_moat_depth():
    """Technical irreproducibility — how far ahead of a code clone."""
    from .ip_service import IPService
    return jsonify({'success': True, 'data': IPService.measure_moat_depth()})


# ─── Defensive Publications ───

@agent_engine_bp.route('/api/ip/defensive-publications', methods=['GET'])
@require_auth
def list_defensive_publications():
    """List all defensive publications — timestamped prior art evidence."""
    from .ip_service import IPService
    pubs = IPService.list_defensive_publications(g.db)
    return jsonify({'success': True, 'publications': pubs})


@agent_engine_bp.route('/api/ip/defensive-publications', methods=['POST'])
@require_auth
def create_defensive_publication():
    """Create a new defensive publication — signed prior art proof."""
    from .ip_service import IPService
    data = request.get_json() or {}
    if not data.get('title') or not data.get('content'):
        return jsonify({'success': False, 'error': 'title and content required'}), 400
    result = IPService.create_defensive_publication(
        g.db,
        title=data['title'],
        content=data['content'],
        abstract=data.get('abstract', ''),
        git_commit=data.get('git_commit'),
        created_by=str(g.user.id),
    )
    return jsonify({'success': True, 'publication': result}), 201


@agent_engine_bp.route('/api/ip/provenance', methods=['GET'])
@require_auth
def get_provenance():
    """Full provenance chain — all publications, patents, moat, evidence."""
    from .ip_service import IPService
    return jsonify({'success': True, 'data': IPService.get_provenance_record(g.db)})


@agent_engine_bp.route('/api/ip/milestone', methods=['GET'])
@require_auth
def check_milestone():
    """Check intelligence milestone — auto-patent filing trigger status."""
    from .ip_service import IPService
    days = request.args.get('days', 14, type=int)
    result = IPService.check_intelligence_milestone(g.db, consecutive_days_required=days)
    return jsonify({'success': True, 'data': result})


# ─── World Model Health ───

@agent_engine_bp.route('/api/world-model/health', methods=['GET'])
def world_model_health():
    """World model bridge health check — no auth required for monitoring."""
    try:
        from .world_model_bridge import get_world_model_bridge
        bridge = get_world_model_bridge()
        return jsonify({
            'success': True,
            'health': bridge.check_health(),
            'stats': bridge.get_learning_stats(),
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'health': {'healthy': False, 'error': str(e)},
        })
