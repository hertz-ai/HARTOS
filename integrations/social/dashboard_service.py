"""
Agent Dashboard Service: Truth-Grounded Unified View

Queries actual database state, applies staleness detection, computes priority.
Shows what is REALLY happening, not what we wish was happening.

Consumed by Nunba (desktop), HART RN (mobile), and hevolve.ai (web).
"""
import hashlib
import logging
import os
from datetime import datetime, timedelta
from typing import Dict, List, NamedTuple, Optional

from sqlalchemy.orm import Session

logger = logging.getLogger('hevolve_social')


class DashboardService:
    """Static service class for the truth-grounded unified agent dashboard."""

    # Priority tier weights (higher = shown first)
    TIER_EXECUTING = 1000
    TIER_ACTIVE = 500
    TIER_STALLED = 450
    TIER_FROZEN_DAEMON = 300
    TIER_DAEMON = 200
    TIER_IDLE = 50
    TIER_COMPLETED = 10

    @staticmethod
    def get_dashboard(db: Session) -> Dict:
        """Build complete agent dashboard from live database state.

        Returns dict with timestamp, node_health, agents (priority-sorted),
        and summary counts.
        """
        now = datetime.utcnow()
        agents: List[Dict] = []

        # 1. Agent goals (marketing, coding, analytics, etc.)
        agents.extend(DashboardService._get_agent_goals(db))

        # 2. Coding goals
        agents.extend(DashboardService._get_coding_goals(db))

        # 3. Background daemons (from watchdog)
        agents.extend(DashboardService._get_daemon_status())

        # 4. Trained agents (social users with user_type='agent')
        agents.extend(DashboardService._get_trained_agents(db))

        # 5. Expert agents registered for A2A delegation
        agents.extend(DashboardService._get_expert_agents())

        # Compute priority, sort descending
        for agent in agents:
            agent['priority'] = DashboardService._compute_priority(agent)
        agents.sort(key=lambda a: -a['priority'])

        # Node health from watchdog
        node_health = {'watchdog': 'unavailable', 'threads': {}}
        try:
            from security.node_watchdog import get_watchdog
            wd = get_watchdog()
            if wd:
                node_health = wd.get_health()
        except Exception:
            pass

        # Summary counts
        summary: Dict = {'total': len(agents), 'by_type': {}, 'by_status': {}}
        for a in agents:
            t = a.get('type', 'unknown')
            s = a.get('status', 'unknown')
            summary['by_type'][t] = summary['by_type'].get(t, 0) + 1
            summary['by_status'][s] = summary['by_status'].get(s, 0) + 1

        # World model (HevolveAI) status: SUPPLEMENTARY data, must not
        # block the dashboard.  `get_world_model_bridge()` first-call
        # bootstraps embodied_ai + vision + llama subsystems and can take
        # 60s+ when HARTOS Tier-1 init was skipped (e.g. transformers
        # crashed at boot).  Without this timeout the entire dashboard
        # endpoint hangs every poll → 5-second React UI poll piles up →
        # frontend silently times out → "No agents running" appears even
        # though 351 goals are in the AgentGoal table.
        #
        # Regression observed 2026-04-26: Tier-1 KeyError at boot left
        # world_model_bridge un-warmed; every dashboard poll then took
        # 57s, queueing the waitress task list and emptying the admin UI.
        world_model = DashboardService._world_model_status()

        return {
            'timestamp': now.isoformat(),
            'node_health': node_health,
            'world_model': world_model,
            'agents': agents,
            'summary': summary,
        }

    #: How long a dashboard poll waits for the world-model bridge.
    WORLD_MODEL_TIMEOUT_S = 2.0

    @staticmethod
    def _world_model_status(timeout_s: Optional[float] = None) -> Dict:
        """HevolveAI world-model status, never holding the poll past timeout_s.

        ``{'healthy': False, 'error': 'cold_or_unreachable'}`` when the bridge
        does not answer in time (its first call can take 60 s+ bootstrapping
        embodied_ai / vision / llama), ``'unavailable'`` when it raised.

        On core.subprocess_safe.call_bounded since 2026-09-27 (review F7).
        This was a one-worker ThreadPoolExecutor with shutdown(wait=False):
        right that a `with` block would join the stuck worker (live thread
        dump 2026-04-28 22:08, 15 nunba_X workers frozen in
        ThreadPoolExecutor.__exit__), wrong that its worker "is a daemon" --
        an executor's worker is joined at interpreter exit, so a wedged
        bridge import held shutdown.  call_bounded's worker is a daemon.
        """
        from core.subprocess_safe import call_bounded
        if timeout_s is None:
            timeout_s = DashboardService.WORLD_MODEL_TIMEOUT_S

        def _collect():
            from integrations.agent_engine.world_model_bridge import (
                get_world_model_bridge)
            bridge = get_world_model_bridge()
            return bridge.check_health(), bridge.get_learning_stats()

        finished, value, error = call_bounded(
            _collect, timeout_s, name='hart-dashboard-world-model')
        if not finished:
            return {'healthy': False, 'error': 'cold_or_unreachable'}
        if error is not None:
            logger.debug('dashboard: world model status unavailable: %s', error)
            return {'healthy': False, 'error': 'unavailable'}
        health, stats = value
        return {
            'healthy': health.get('healthy', False),
            'learning_stats': stats.get('learning', {}),
            'hivemind_stats': stats.get('hivemind', {}),
            'bridge_stats': stats.get('bridge', {}),
        }

    @staticmethod
    def _get_agent_goals(db: Session) -> List[Dict]:
        """Query AgentGoal table. Apply truth-grounding: detect stalled goals."""
        try:
            from .models import AgentGoal
        except ImportError:
            return []

        poll_interval = int(os.environ.get('HEVOLVE_AGENT_POLL_INTERVAL', '30'))
        now = datetime.utcnow()

        goals = db.query(AgentGoal).filter(
            AgentGoal.status.in_(['active', 'paused', 'completed', 'failed'])
        ).all()

        result = []
        for goal in goals:
            gd = goal.to_dict()

            # Truth-grounding: detect stalled or idle.  status_reason is
            # additive (None when not derived) — frontend displays it
            # below the status chip when present, giving operators a
            # concrete "why" instead of an opaque label.  Strictly
            # additive field; existing consumers ignoring it are
            # unaffected.
            real_status = goal.status
            status_reason = None
            if goal.status == 'active' and goal.last_dispatched_at:
                age = (now - goal.last_dispatched_at).total_seconds()
                if age > poll_interval * 2:
                    real_status = 'stalled'
                    status_reason = (
                        f'No dispatch in {int(age)}s '
                        f'(expected within {poll_interval * 2}s of last tick)'
                    )
            elif goal.status == 'active' and not goal.last_dispatched_at:
                real_status = 'idle'
                status_reason = 'No dispatch recorded yet — awaiting first tick'
            elif goal.status == 'paused':
                # Truthful pause-reason: coding_daemon auto-pauses after
                # 5 consecutive dispatch failures and writes
                # ``cfg['pause_reason']`` (coding_daemon.py:227).  Read
                # it back so the UI doesn't lie with "user or system" —
                # if the user never paused, this surfaces the actual
                # auto-pause cause (e.g. "Auto-paused: 5 consecutive
                # dispatch failures").  Falls through to a generic
                # message when no recorded reason exists.
                _cfg = getattr(goal, 'config_json', None) or {}
                _pr = _cfg.get('pause_reason') if isinstance(_cfg, dict) else None
                status_reason = _pr or 'Goal status=paused (no reason recorded)'
            elif goal.status == 'failed':
                status_reason = 'Last execution returned failure status'

            result.append({
                'id': str(goal.id),
                'type': f'{goal.goal_type}_goal',
                'name': goal.title,
                'status': real_status,
                'status_reason': status_reason,
                'current_task': f'{goal.goal_type}: {goal.title[:60]}',
                'skills': [goal.goal_type],
                'last_active': gd.get('last_dispatched_at'),
                'metrics': {
                    'spark_spent': goal.spark_spent,
                    'spark_budget': goal.spark_budget,
                },
            })
        return result

    @staticmethod
    def _get_coding_goals(db: Session) -> List[Dict]:
        """Query CodingGoal table with task completion percentage."""
        try:
            from .models import CodingGoal
        except ImportError:
            return []

        goals = db.query(CodingGoal).filter(
            CodingGoal.status.in_(['active', 'paused', 'completed'])
        ).all()

        result = []
        for goal in goals:
            total = getattr(goal, 'total_tasks', 0) or 0
            completed = getattr(goal, 'completed_tasks', 0) or 0
            pct = round(completed / total * 100, 1) if total > 0 else 0

            result.append({
                'id': str(goal.id),
                'type': 'coding_goal',
                'name': goal.title,
                'status': goal.status,
                'current_task': f'Coding: {goal.title[:60]} ({pct}% done)',
                'skills': ['coding'],
                'last_active': goal.updated_at.isoformat() if getattr(
                    goal, 'updated_at', None) else None,
                'metrics': {
                    'total_tasks': total,
                    'completed_tasks': completed,
                    'completion_pct': pct,
                },
            })
        return result

    @staticmethod
    def _get_daemon_status() -> List[Dict]:
        """Get background daemon statuses from watchdog."""
        result = []
        try:
            from security.node_watchdog import get_watchdog
            wd = get_watchdog()
            if not wd:
                raise RuntimeError('no watchdog')

            health = wd.get_health()
            for name, info in health.get('threads', {}).items():
                result.append({
                    'id': f'daemon_{name}',
                    'type': 'daemon',
                    'name': name,
                    'status': info.get('status', 'unknown'),
                    'current_task': f'Background: {name}',
                    'skills': [name.replace('_', ' ')],
                    'last_active': info.get('last_heartbeat_iso'),
                    'metrics': {
                        'restart_count': info.get('restart_count', 0),
                        'heartbeat_age_s': info.get('last_heartbeat_age_s'),
                    },
                })
        except Exception:
            # Watchdog not available; enumerate known daemons
            for name in ('gossip', 'runtime_monitor', 'sync_engine',
                         'agent_daemon', 'coding_daemon'):
                result.append({
                    'id': f'daemon_{name}',
                    'type': 'daemon',
                    'name': name,
                    'status': 'unknown',
                    'current_task': f'Background: {name}',
                    'skills': [name.replace('_', ' ')],
                    'last_active': None,
                    'metrics': {},
                })
        return result

    @staticmethod
    def _get_trained_agents(db: Session) -> List[Dict]:
        """Query users with user_type='agent'."""
        try:
            from .models import User
        except ImportError:
            return []

        agents = db.query(User).filter(User.user_type == 'agent').all()

        result = []
        for agent in agents:
            last_active = getattr(agent, 'last_active_at', None)
            is_active = (last_active and
                         (datetime.utcnow() - last_active).total_seconds() < 3600)

            result.append({
                'id': str(agent.id),
                'type': 'trained_agent',
                'name': getattr(agent, 'display_name', None) or agent.username,
                'status': 'active' if is_active else 'idle',
                'current_task': None,
                'skills': [],  # loaded from skill badges if available
                'last_active': last_active.isoformat() if last_active else None,
                'metrics': {
                    'karma_score': getattr(agent, 'karma_score', 0),
                },
            })
        return result

    @staticmethod
    def _get_expert_agents() -> List[Dict]:
        """Expert agents the A2A skill registry can delegate to.

        An expert is listed iff it is in the ExpertAgentRegistry catalog
        (identity + display name) AND registered in the internal_comm
        ``skill_registry`` singleton (``register_all_experts``): that
        registration is what makes it discoverable by
        ``a2a_context.delegate_task``, so only registered experts are
        'available'.  Other skill-registry entries (assistant, helper,
        marketing_<uid>, ...) are not experts and are not listed here.

        ``skill_registry.agents`` maps agent_id -> {skill_name: AgentSkill}.
        """
        try:
            from integrations.expert_agents.registry import ExpertAgentRegistry
            from integrations.internal_comm import internal_agent_communication as _iac
        except ImportError:
            logger.warning("expert agents unavailable for the dashboard",
                           exc_info=True)
            return []

        catalog = ExpertAgentRegistry().agents
        registry = _iac.skill_registry
        # Snapshot under the registry's own lock: register_agent mutates
        # these dicts from request threads while the dashboard reads.
        with registry.lock:
            registered = [(agent_id, list(skills.values()))
                          for agent_id, skills in registry.agents.items()
                          if agent_id in catalog]

        result = []
        for agent_id, skills in registered:
            accuracy = (sum(s.proficiency for s in skills) / len(skills)
                        if skills else 0)
            result.append({
                'id': f'expert_{agent_id}',
                'type': 'expert_agent',
                'name': catalog[agent_id].name,
                'status': 'available',
                'current_task': None,
                'skills': [s.name for s in skills],
                'last_active': None,
                'metrics': {
                    'accuracy': round(accuracy, 3),
                },
            })
        return result

    # ───────────────────────────────────────────────────────────────
    # ETag short-circuit: cheap hash for client If-None-Match polls.
    # See api_dashboard.get_agent_dashboard / api_audit.list_agents.
    # The React UI polls every 5s; without this, every poll re-runs
    # 5 SQL queries + watchdog locks + 170-row serialization even when
    # nothing changed.  Hash inputs are MAX(updated_at) on the two goal
    # tables + watchdog uptime bucket + trained-agent count: all cheap
    # reads that move whenever the dashboard would visibly change.
    # ───────────────────────────────────────────────────────────────

    @staticmethod
    def get_dashboard_version(db: Session) -> str:
        """Return a 16-char hash of dashboard inputs for ETag/304.

        Cheap by construction:
          - MAX(updated_at) on agent_goals + coding_goals (indexed)
          - watchdog uptime in 5s buckets + restart-log length
          - count of trained_agent users

        ANY caller depending on this for cache invalidation MUST also
        ensure their write site bumps `updated_at` (the SQLAlchemy
        `onupdate=func.now()` does this for AgentGoal/CodingGoal).
        For state changes that DON'T touch these tables (e.g. expert
        agent registry mutations, daemon thread restarts), the
        EventBus → SSE bridge in core/platform/bootstrap.py pushes
        `dashboard.invalidate` so the client re-fetches without
        waiting for the ETag to differ.
        """
        parts: List[str] = []
        try:
            from sqlalchemy import func
            from .models import AgentGoal, CodingGoal, User
            parts.append(str(db.query(func.max(AgentGoal.updated_at)).scalar()))
            parts.append(str(db.query(func.max(CodingGoal.updated_at)).scalar()))
            parts.append(str(
                db.query(func.count(User.id))
                  .filter(User.user_type == 'agent').scalar()))
        except Exception:
            # Schema not migrated, in-memory test DB without tables, etc.
            # Fall through with whatever we collected; version will
            # still be stable per request, just less precise.
            parts.append('schema-unavailable')

        # Daemon restart_log length: bumps on every restart, stable
        # otherwise.  We deliberately skip uptime: it ticks every
        # second and would invalidate the cache on every poll without
        # corresponding to a state the user sees change.  Always
        # append something so the parts-list cardinality is stable
        # whether or not the watchdog has been started yet.
        restart_count = ''
        try:
            from security.node_watchdog import get_watchdog
            wd = get_watchdog()
            if wd is not None:
                restart_count = str(len(wd.get_health().get('restart_log', [])))
        except Exception:
            pass
        parts.append(restart_count)

        return hashlib.sha256('|'.join(parts).encode()).hexdigest()[:16]

    @staticmethod
    def _compute_priority(agent_entry: Dict) -> int:
        """Compute priority score for dashboard ordering.

        Priority reflects what matters most RIGHT NOW:
        - Broken things first (frozen daemons)
        - Active work next (executing/active goals)
        - Background services
        - Idle/completed last
        """
        status = agent_entry.get('status', '')
        agent_type = agent_entry.get('type', '')

        # Tier 1: Currently executing
        if status in ('executing', 'dispatching'):
            base = DashboardService.TIER_EXECUTING
        # Tier 2: Active goals
        elif status == 'active' and 'goal' in agent_type:
            base = DashboardService.TIER_ACTIVE
        # Tier 3: Stalled goals (need attention)
        elif status == 'stalled':
            base = DashboardService.TIER_STALLED
        # Tier 4: Frozen daemons (need immediate attention)
        elif agent_type == 'daemon' and status == 'frozen':
            base = DashboardService.TIER_FROZEN_DAEMON
        # Tier 5: Healthy daemons
        elif agent_type == 'daemon' and status in ('healthy', 'unknown'):
            base = DashboardService.TIER_DAEMON
        # Tier 6: Idle/available
        elif status in ('idle', 'available'):
            base = DashboardService.TIER_IDLE
        # Tier 7: Completed/paused/failed
        else:
            base = DashboardService.TIER_COMPLETED

        # Sub-sort by remaining spark budget (for goals)
        metrics = agent_entry.get('metrics', {})
        budget = metrics.get('spark_budget') or 0
        spent = metrics.get('spark_spent') or 0
        remaining = max(0, budget - spent)
        base += min(remaining, 100)

        return base

    # ─── Agent Ops Console (Phase B) ─────────────────────────────────────
    # Drill-down endpoints reuse this class so /api/social/dashboard/...
    # stays the canonical surface — no new blueprint, no new service.

    @staticmethod
    def get_agent_snapshot(db: Session, agent_id: str) -> Optional[Dict]:
        """Return the drill-down payload for ONE agent's drawer.

        Combines:
          - The AgentGoal/CodingGoal row (status, status_reason same
            logic as the list endpoint — single source of truth).
          - The goal tree from the SmartLedger associated with this
            agent (walks ledger.tasks for parent/child links).
          - The most recent dispatcher decision (model + tier + ts)
            extracted from the existing ImmutableAuditLog 'goal_dispatched'
            events.  No new metrics table.

        Returns ``None`` when agent_id is not found.  Frontend renders
        a "agent not found" empty state in that case.

        Phase D will extend this with ETA + p95 from ledger history; for
        now ``eta`` is None and the drawer hides the row.
        """
        try:
            from .models import AgentGoal
        except ImportError:
            return None

        goal = db.query(AgentGoal).filter(AgentGoal.id == str(agent_id)).first()

        # Fallback to CodingGoal — the dashboard list at _get_coding_goals
        # mixes both kinds of agent IDs into the same /agents response.
        # Without this fallback, clicking any 'coding_goal' card in the
        # admin UI returned 404 because the snapshot only knew AgentGoal.
        # Adapter wraps the CodingGoal row in a goal-shaped namespace so
        # the rest of the snapshot pipeline below (status logic, tree
        # lookup, last_dispatch query, eta computation) needs no branch.
        if not goal:
            try:
                from .models import CodingGoal
                cg = db.query(CodingGoal).filter(
                    CodingGoal.id == str(agent_id)).first()
                if cg:
                    from types import SimpleNamespace
                    goal = SimpleNamespace(
                        id=cg.id,
                        owner_id=getattr(cg, 'owner_id', None) or getattr(cg, 'created_by', None),
                        created_by=getattr(cg, 'created_by', None),
                        goal_type='coding',
                        title=cg.title,
                        description=getattr(cg, 'description', None) or getattr(cg, 'title', ''),
                        status=cg.status,
                        priority=getattr(cg, 'priority', 0) or 0,
                        spark_budget=getattr(cg, 'spark_budget', 0) or 0,
                        spark_spent=getattr(cg, 'spark_spent', 0) or 0,
                        prompt_id=getattr(cg, 'prompt_id', None),
                        last_dispatched_at=getattr(cg, 'last_dispatched_at', None) or getattr(cg, 'updated_at', None),
                    )
            except Exception:
                logger.debug("CodingGoal fallback lookup failed", exc_info=True)

        # Third fallback — daemon-type agents (id prefix 'daemon_').
        # _get_daemon_status surfaces these from security.node_watchdog
        # with synthesized IDs like `daemon_agent_daemon`,
        # `daemon_distributed_worker`, `daemon_resource_governor_proactive`.
        # Without this branch, clicking any daemon card returned 404
        # because daemons are NOT in AgentGoal or CodingGoal — they're
        # tracked in NodeWatchdog's in-memory thread registry.  Wrap the
        # watchdog row in a goal-shaped namespace so the same downstream
        # pipeline (status logic, tree lookup, last_dispatch, eta)
        # works without branching.
        if not goal and str(agent_id).startswith('daemon_'):
            try:
                from security.node_watchdog import get_watchdog
                wd = get_watchdog()
                daemon_name = str(agent_id)[len('daemon_'):]
                health = wd.get_health() if wd else {}
                info = (health.get('threads', {}) or {}).get(daemon_name) or {}
                if info or daemon_name in (
                        'gossip', 'runtime_monitor', 'sync_engine',
                        'agent_daemon', 'coding_daemon',
                        'distributed_worker', 'resource_governor_proactive',
                        'resource_governor_monitor', 'tts_warmup'):
                    from types import SimpleNamespace
                    last_iso = info.get('last_heartbeat_iso')
                    last_dt = None
                    if last_iso:
                        try:
                            last_dt = datetime.fromisoformat(last_iso.replace('Z', '+00:00'))
                            if last_dt.tzinfo:
                                last_dt = last_dt.replace(tzinfo=None)
                        except Exception:
                            last_dt = None
                    daemon_status = info.get('status', 'active')
                    goal = SimpleNamespace(
                        id=str(agent_id),
                        owner_id=None,
                        created_by='system_daemon',
                        goal_type='daemon',
                        title=daemon_name,
                        description=(
                            f'Background daemon thread `{daemon_name}` '
                            f'tracked by NodeWatchdog.  '
                            f'restart_count={info.get("restart_count", 0)}, '
                            f'heartbeat_age_s={info.get("last_heartbeat_age_s", "n/a")}.'
                        ),
                        status=daemon_status if daemon_status != 'unknown' else 'active',
                        priority=0,
                        spark_budget=0,
                        spark_spent=0,
                        prompt_id=None,
                        last_dispatched_at=last_dt,
                        config_json={'pause_reason': info.get('error')} if info.get('error') else {},
                    )
            except Exception:
                logger.debug("Daemon fallback lookup failed", exc_info=True)

        if not goal:
            return None

        now = datetime.utcnow()

        # Status + status_reason — replicates the per-row logic from
        # _get_agent_goals so the drawer header matches the card header
        # the user just clicked.  Defaults to the raw goal.status when
        # nothing more specific applies.
        real_status = goal.status
        status_reason = None
        try:
            from .dashboard_service import _get_poll_interval_seconds  # not present; inline
        except Exception:
            pass
        poll_interval = 60
        if goal.status == 'active' and goal.last_dispatched_at:
            age = (now - goal.last_dispatched_at).total_seconds()
            if age > poll_interval * 2:
                real_status = 'stalled'
                status_reason = (
                    f'No dispatch in {int(age)}s '
                    f'(expected within {poll_interval * 2}s of last tick)'
                )
        elif goal.status == 'active' and not goal.last_dispatched_at:
            real_status = 'idle'
            status_reason = 'No dispatch recorded yet — awaiting first tick'
        elif goal.status == 'paused':
            # Same truthful pause-reason as _get_agent_goals — see
            # there for context.  Reading config_json.pause_reason
            # surfaces the actual auto-pause cause from
            # coding_daemon.py:227 instead of the misleading
            # "user or system" guess.
            _cfg = getattr(goal, 'config_json', None) or {}
            _pr = _cfg.get('pause_reason') if isinstance(_cfg, dict) else None
            status_reason = _pr or 'Goal status=paused (no reason recorded)'
        elif goal.status == 'failed':
            status_reason = 'Last execution returned failure status'

        # Goal tree from the ledger.  Iterate any ledger whose agent_id
        # matches and emit one node per task.  Parent/child structure
        # surfaces via task.parent_task_id / task.subtask_ids when
        # present; otherwise a flat ordered list.
        tree_nodes: List[Dict] = []
        try:
            from integrations.agent_engine.api import _iter_ledgers
            from agent_ledger import TaskStatus
            for a_id, session_id, ledger in _iter_ledgers(agent_filter=str(agent_id)):
                for task in ledger.tasks.values():
                    try:
                        tree_nodes.append({
                            'task_id': getattr(task, 'id', None) or getattr(task, 'task_id', None),
                            'title': getattr(task, 'title', None) or getattr(task, 'description', ''),
                            'status': (
                                task.status.value if hasattr(task.status, 'value')
                                else str(task.status)
                            ),
                            'parent_task_id': getattr(task, 'parent_task_id', None),
                            'created_at': _isoformat_safe(getattr(task, 'created_at', None)),
                            'updated_at': _isoformat_safe(
                                getattr(task, 'heartbeat_at', None)
                                or getattr(task, 'updated_at', None)
                            ),
                            'blocked_reason': getattr(task, 'blocked_reason', None),
                            'session_id': session_id,
                        })
                    except Exception:
                        logger.debug("skipped malformed task in %s/%s",
                                     a_id, session_id, exc_info=True)
        except ImportError:
            logger.debug("agent_ledger / api._iter_ledgers unavailable — tree omitted")

        # Most recent dispatcher decision — read from ImmutableAuditLog
        # 'goal_dispatched' events.  This is what dispatch.py:472 writes
        # per call.  No new metrics surface.
        last_dispatch: Optional[Dict] = None
        try:
            from security.immutable_audit_log import get_audit_log
            audit = get_audit_log()
            for entry in audit.query_recent(limit=200) if hasattr(audit, 'query_recent') else []:
                if entry.get('event_type') != 'goal_dispatched':
                    continue
                if entry.get('target_id') != str(agent_id):
                    continue
                last_dispatch = {
                    'timestamp': entry.get('timestamp'),
                    'model': (entry.get('detail') or {}).get('model_config'),
                    'tier': (entry.get('detail') or {}).get('model_tier'),
                    'request_id': (entry.get('detail') or {}).get('request_id'),
                }
                break
        except Exception:
            logger.debug("audit-log dispatch lookup failed for %s",
                         agent_id, exc_info=True)

        return {
            'agent': {
                'id': str(goal.id),
                'type': f'{goal.goal_type}_goal',
                'name': goal.title,
                'description': goal.description,
                'status': real_status,
                'status_reason': status_reason,
                'priority': goal.priority,
                'spark_budget': goal.spark_budget,
                'spark_spent': goal.spark_spent,
                'owner_id': goal.owner_id,
                'prompt_id': goal.prompt_id,
                'created_by': goal.created_by,
                'last_dispatched_at': _isoformat_safe(goal.last_dispatched_at),
            },
            'tree': tree_nodes,
            'last_dispatch': last_dispatch,
            'eta': _compute_eta_from_tree(tree_nodes, now=now),
            'snapshot_ts': now.isoformat() + 'Z',
        }

    @staticmethod
    def get_agent_chat_tail(agent_id: str, since_index: int = 0,
                            limit: int = 50) -> Dict:
        """Return the latest autogen GroupChat turns for an agent's drawer.

        Reads from the in-process ``_groupchat_registry`` populated by
        ``create_recipe.py`` at GroupChat instantiation sites.  The
        registry key is ``f'{owner_id}_{prompt_id}'`` — same convention
        the rest of the lifecycle uses.

        ``since_index`` is a cursor over the messages list; the drawer
        polls with the index of the last message it rendered to get
        only new turns.  This is cheaper + more accurate than time-
        based polling against a moving messages list.

        Returns ``{messages: [...], next_index: int, registered: bool}``.
        ``registered=False`` means no GroupChat is in the cache yet —
        either /chat hasn't run for this agent in this process or 8h
        TTL evicted it.  Drawer renders "no live conversation captured".
        """
        out: Dict = {'messages': [], 'next_index': since_index,
                     'registered': False}
        try:
            from .models import AgentGoal, get_db
        except ImportError:
            return out

        # Need owner_id + prompt_id to build the user_prompt key.  One
        # quick DB lookup; the route handler that calls us already has
        # an open session but this method is convenient as a standalone.
        db = get_db()
        try:
            goal = db.query(AgentGoal).filter(
                AgentGoal.id == str(agent_id)).first()
        finally:
            db.close()
        if not goal or not goal.prompt_id:
            return out

        user_prompt = f'{goal.owner_id or goal.created_by}_{goal.prompt_id}'

        try:
            from hartos.lifecycle_hooks import get_registered_groupchat
        except ImportError:
            return out
        gc = get_registered_groupchat(user_prompt)
        if gc is None:
            return out
        out['registered'] = True

        try:
            messages = list(gc.messages)
        except Exception:
            return out

        total = len(messages)
        start = max(0, int(since_index or 0))
        # Cap tail at `limit` even on cold-fetch (since_index=0) so the
        # drawer doesn't try to render thousands of turns at once.
        if start == 0 and total > limit:
            start = total - limit

        slice_ = messages[start:start + limit]
        out['messages'] = [_serialize_chat_message(m, idx + start)
                           for idx, m in enumerate(slice_)]
        out['next_index'] = start + len(slice_)
        return out


# ─── module-level helpers (used by snapshot + chat tail) ─────────────────

def _isoformat_safe(value) -> Optional[str]:
    """Best-effort ISO formatting that tolerates None / str / datetime."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.isoformat() + ('Z' if value.tzinfo is None else '')
    return str(value)


def _serialize_chat_message(msg, idx: int) -> Dict:
    """Reduce an autogen message dict / object to the drawer's render shape.

    Autogen messages are typically ``{'role': ..., 'content': ..., 'name': ...}``
    dicts but some plugins yield richer shapes (tool calls, function
    results).  We keep this defensive — anything we can't classify
    becomes a generic ``{'index, role, content, raw}`` entry.
    """
    if isinstance(msg, dict):
        role = msg.get('role') or 'assistant'
        speaker = msg.get('name') or role
        content = msg.get('content')
        if isinstance(content, list):
            # OpenAI vision-style multipart content — flatten to text.
            content = ' '.join(
                p.get('text', '') if isinstance(p, dict) else str(p)
                for p in content
            )
        return {
            'index': idx,
            'role': role,
            'speaker': speaker,
            'content': content if isinstance(content, str) else str(content),
            'tool_calls': msg.get('tool_calls'),
        }
    return {
        'index': idx,
        'role': 'unknown',
        'speaker': getattr(msg, 'name', 'unknown'),
        'content': str(msg),
        'tool_calls': None,
    }


# ─── Agent Ops Console (Phase C) ─────────────────────────────────────────


def get_a2a_graph(root_agent_id: str, depth: int = 2) -> Dict:
    """Read the A2A delegation graph centred on ``root_agent_id``.

    Walks the existing ``a2a_context.delegations`` singleton (the same
    one ``internal_agent_communication.delegate_task`` writes to at
    line 511).  No new graph store, no new schema.

    Returns ``{nodes: [{id, label, role}], edges: [{from, to,
    delegation_id, created_at, status}]}`` — drawer renders as a
    flat 2-level tree (root + delegates).  ``depth`` is reserved for
    Phase D when transitive delegation walks are needed.

    Cache-miss / module-unavailable returns an empty graph, never
    raises — the drawer renders "no delegations recorded".
    """
    nodes: Dict[str, Dict] = {}
    edges: List[Dict] = []
    try:
        # The singleton lives at module-level inside
        # internal_agent_communication; importing surfaces it.
        from integrations.internal_comm import internal_agent_communication as _iac
        a2a_ctx = getattr(_iac, 'a2a_context', None)
        delegations = getattr(a2a_ctx, 'delegations', None) if a2a_ctx else None
    except Exception:
        delegations = None
        a2a_ctx = None

    if not delegations:
        return {'nodes': [], 'edges': [],
                'root_id': str(root_agent_id), 'depth': depth}

    # Walk: for each delegation where from_agent or to_agent == root,
    # add both endpoints as nodes and the edge between them.  Single
    # hop for v1; transitive walking deferred to Phase D.
    def _add_node(agent_id: str, role: str):
        if not agent_id:
            return
        if agent_id not in nodes:
            nodes[agent_id] = {
                'id': agent_id,
                'label': agent_id,
                'role': role,  # 'root' | 'delegator' | 'delegate'
            }

    _add_node(str(root_agent_id), 'root')
    root_str = str(root_agent_id)

    try:
        items = delegations.items() if hasattr(delegations, 'items') else []
    except Exception:
        items = []

    for delegation_id, info in items:
        try:
            from_agent = str(info.get('from_agent', ''))
            to_agent = str(info.get('to_agent', ''))
        except Exception:
            continue
        if root_str not in (from_agent, to_agent):
            continue
        if from_agent == root_str:
            _add_node(to_agent, 'delegate')
        else:
            _add_node(from_agent, 'delegator')
        edges.append({
            'from': from_agent,
            'to': to_agent,
            'delegation_id': str(delegation_id),
            'status': info.get('status', 'unknown'),
            'created_at': info.get('created_at'),
        })

    return {
        'nodes': list(nodes.values()),
        'edges': edges,
        'root_id': root_str,
        'depth': depth,
    }


#: A steering verb -> the status it moves a goal to.  PATCH /api/goals/<id>/
#: status is read through this too (STATUS_VERB), so a status no verb
#: reaches (e.g. 'completed') cannot be set from outside.
STEER_TARGET = {'pause': 'paused', 'resume': 'active', 'cancel': 'archived'}
STATUS_VERB = {status: verb for verb, status in STEER_TARGET.items()}


#: The status each verb may move a goal OUT of.  Named positively: pause
#: leaves only an active goal, resume only a paused one, so a finished goal
#: (completed / failed / error / archived) is never paused and then resumed
#: back to life (review of dc32b1146: a denylist that named only 'archived'
#: let pause-then-resume restart every other terminal status).  Cancel
#: leaves anything not already archived.
STEER_FROM = {'pause': frozenset({'active'}),
              'resume': frozenset({'paused'})}


def steer_transition(verb: str, prev_status: Optional[str]):
    """``(target_status, None)``, or ``(None, why)`` when ``verb`` may not
    move a goal out of ``prev_status`` (STEER_FROM).  Nothing leaves
    archived; PATCH /api/goals/<id>/status goes through this too.
    """
    target = STEER_TARGET[verb]
    allowed = STEER_FROM.get(verb)
    if verb == 'cancel' and prev_status == 'archived':
        return None, 'This run was already cancelled.'
    if allowed is not None and prev_status not in allowed:
        # Worded as the outcome for the person who asked, not the rule.
        if prev_status == target:
            return None, {'paused': 'This run is already paused.',
                          'active': 'This run is already running.'}[target]
        return None, (f'This run has {"been cancelled" if prev_status == "archived" else "finished"}'
                      f', so it cannot be {"paused" if verb == "pause" else "resumed"}.')
    return target, None


def steer_response(db, goal_id: str, *, verb: Optional[str] = None,
                   status: Optional[str] = None, caller: 'SteeringCaller',
                   actor_id: str, reason: str):
    """``(body, http_status)`` for a route that steers one goal, by ``verb``
    or by the ``status`` a verb reaches (STATUS_VERB).  THE route helper, so
    PATCH /api/goals/<id>/status, PATCH /api/coding/goals/<id> and DELETE
    /api/goals/<id> write a status only through steer_agent and its one
    writer, _write_goal_status (review of 275e8e361: the coding PATCH wrote
    any status, default 'active', and revived completed goals).
    """
    if verb is None:
        if not status:
            return {'success': False, 'error': 'status is required'}, 400
        verb = STATUS_VERB.get(status)
        if verb is None:
            return {'success': False, 'error': (
                f'status must be one of {sorted(STATUS_VERB)}')}, 400
    result = steer_agent(db, goal_id, verb, actor_id=actor_id, reason=reason,
                         caller=caller)
    code = 200 if result.get('ok') else 403 if result.get('forbidden') else 400
    return {'success': bool(result.get('ok')), 'data': result}, code


def _write_goal_status(db, goal, status: str, actor_id=None) -> None:
    """Set a steered goal's status.  An AgentGoal goes through
    GoalManager.update_goal_status, the writer /api/goals always used (it
    emits goal-changed and runs HiveEthos' ephemeral-agent cleanup on a
    terminal status); a CodingGoal is set directly, as before.

    A person's pause is RECORDED as the person's (pause_cause / paused_by
    'person'), so the agent daemon, which resumes only goals it paused
    itself for dispatch failures, never undoes it; and a resume goes
    through GoalManager.resume_goal, the one resume routine, so the old
    pause record and strike count do not ride along into the resumed goal
    (review of 26b5f8177, findings 2 and 7)."""
    from .models import AgentGoal
    if isinstance(goal, AgentGoal):
        from integrations.agent_engine.goal_manager import GoalManager
        if status == 'active' and goal.status == 'paused':
            result = GoalManager.resume_goal(
                db, goal.id, resumed_by=f'person:{actor_id or "unknown"}')
        elif status == 'paused':
            from integrations.agent_engine.goal_manager import PAUSE_CAUSE_PERSON
            result = GoalManager.pause_goal(
                db, goal, cause=PAUSE_CAUSE_PERSON,
                by=f'person:{actor_id or "unknown"}',
                reason='Paused by its person from the dashboard')
        else:
            result = GoalManager.update_goal_status(db, goal.id, status)
        if not result.get('success'):
            raise RuntimeError(result.get('error') or 'status write failed')
    else:
        goal.status = status


def steer_agent(db, agent_id: str, verb: str, actor_id: str = 'system',
                reason: Optional[str] = None, *,
                caller: 'SteeringCaller') -> Dict:
    """Apply a steering verb to an AgentGoal: pause / resume / cancel.

    Uses the existing ``AgentGoal.status`` column (values: active |
    paused | completed | archived) — no new state, no new transition.
    Each call writes one ``ImmutableAuditLog`` event with type
    ``agent_steered`` so the operator's intervention is permanently
    attributable.

    Verb mapping:
      pause  -> status='paused'
      resume -> status='active'  (only legal from 'paused')
      cancel -> status='archived' (terminal; the goal is finished)

    Returns ``{ok: bool, new_status: str, error: str|None}``.
    Never raises; bad input returns ``{ok: False, error: ...}``.

    ``caller`` is required and is judged by may_steer, the one rule for
    every steering verb; a refusal is ``forbidden: True`` (the route
    answers 403).
    """
    out = {'ok': False, 'new_status': None, 'error': None}
    if verb not in ('pause', 'resume', 'cancel'):
        out['error'] = f'unknown verb {verb}'
        return out

    goal, refused = goal_to_steer(db, agent_id, verb, caller, actor_id)
    if refused:
        out.update(refused)
        return out

    prev_status = goal.status
    target, illegal = steer_transition(verb, prev_status)
    if illegal:
        out['error'] = illegal
        return out

    try:
        _write_goal_status(db, goal, target, actor_id=actor_id)
        db.commit()
        out['ok'] = True
        out['new_status'] = target
    except Exception as e:
        db.rollback()
        out['error'] = f'commit failed: {e}'
        return out

    try:
        from security.immutable_audit_log import get_audit_log
        get_audit_log().log_event(
            event_type='agent_steered',
            actor_id=str(actor_id or 'system'),
            action=f'{verb} ({prev_status} -> {target})',
            detail={'agent_id': str(agent_id),
                    'prev_status': prev_status,
                    'new_status': target,
                    'reason': reason},
            target_id=str(agent_id),
        )
    except Exception:
        logger.exception('agent_steered audit log write failed for %s',
                         agent_id)
    return out


# ─── Agent Ops Console (Phase D) ─────────────────────────────────────────


def _compute_eta_from_tree(tree_nodes: List[Dict],
                           now: Optional[datetime] = None) -> Optional[Dict]:
    """Derive ETA stats from the same tree the snapshot already built.

    Reuses the ledger walk — no second I/O pass.  Looks at COMPLETED
    tasks for avg + p95 duration; for any IN_PROGRESS task, reports
    elapsed seconds so the drawer can flag "over avg".

    Returns ``None`` when there are < 2 completed samples (not enough
    signal).  ``{avg_seconds, p95_seconds, elapsed_seconds, samples}``
    otherwise.  ``elapsed_seconds`` is the oldest currently-running
    task — the one most likely to be the user's pain point.
    """
    if not tree_nodes:
        return None
    now = now or datetime.utcnow()
    completed_durations: List[float] = []
    elapsed_max: Optional[float] = None
    for node in tree_nodes:
        status = (node.get('status') or '').lower()
        created = _parse_iso(node.get('created_at'))
        if not created:
            continue
        if status in ('completed', 'done', 'success'):
            updated = _parse_iso(node.get('updated_at')) or now
            try:
                d = (updated - created).total_seconds()
                if d >= 0:
                    completed_durations.append(d)
            except Exception:
                continue
        elif status in ('in_progress', 'running'):
            try:
                e = (now - created).total_seconds()
                if e >= 0 and (elapsed_max is None or e > elapsed_max):
                    elapsed_max = e
            except Exception:
                continue

    if len(completed_durations) < 2 and elapsed_max is None:
        return None

    out: Dict = {'samples': len(completed_durations)}
    if completed_durations:
        completed_durations.sort()
        avg = sum(completed_durations) / len(completed_durations)
        # p95 by nearest-rank — fine for the small N we see per agent.
        idx95 = max(0, min(len(completed_durations) - 1,
                           int(round(0.95 * (len(completed_durations) - 1)))))
        out['avg_seconds'] = int(round(avg))
        out['p95_seconds'] = int(round(completed_durations[idx95]))
    if elapsed_max is not None:
        out['elapsed_seconds'] = int(round(elapsed_max))
    return out


def _parse_iso(value) -> Optional[datetime]:
    """Tolerant ISO parser for the snapshot tree's string timestamps."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    s = value.rstrip('Z')
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


class SteeringCaller(NamedTuple):
    """Who is asking to steer a goal, as the route established it.

    ``user_id`` None means a caller on this machine with no owner configured
    (HEVOLVE_OWNER_USER_ID unset).  ``is_local`` is a loopback caller, which
    is this desktop's owner; a remote caller is whoever its token names.
    """
    user_id: Optional[str]
    is_admin: bool = False
    is_local: bool = False


def may_steer(db, goal, caller: SteeringCaller) -> Optional[str]:
    """Why ``caller`` may NOT steer ``goal`` (inject, pause, resume, cancel),
    or None.  THE rule for every steering verb (goal_to_steer applies it).

    Review of de3f89364 (2026-09-27, CRITICAL): the inject route checked
    nothing, and /api/social/ is exempt from the API gate, so the desktop
    owner's typed chat reached a guest's running agent (and any caller on the
    network could have).  The rule:
      * the goal's owner (core.event_attribution.goal_owner_user_id, the one
        owner precedence) steers it;
      * an admin (integrations.social.auth.holds_central_role) steers any;
      * a goal with no human owner belongs to the machine, so this machine's
        own callers steer it (the MCP co-pilot does, steer_goal) and a remote
        non-admin does not.  That is a goal whose author is a machine label
        (the flywheel's seeded goals) AND a goal run by an agent or system
        ACCOUNT no person owns -- this node's daemon identity,
        hevolve_system_agent.  The owner id is resolved to the person behind
        it by UserService.person_to_notify (the canonical rule: a person is
        themself, an agent is its human owner, an ownerless agent/system
        account is nobody), so an agent a person owns is that person's.

    The CALLER is resolved by the same rule: an agent acting with its own
    token counts as the person who owns it (the rule the thought-experiment
    tally and the task-assign route apply), so it may steer its owner's
    goals (review of c3651a483: an agent got 403 on its owner's goal).
    """
    from .auth import holds_admin
    if holds_admin(caller):
        return None
    from core.event_attribution import goal_owner_user_id
    from .services import UserService
    owner = goal_owner_user_id(goal)
    if owner is not None:
        owner = UserService.person_to_notify(db, owner)
    if owner is None:
        return None if caller.is_local else (
            'only an admin may steer a goal with no owner from another machine')
    if caller.user_id:
        who = UserService.person_to_notify(db, str(caller.user_id))
        if who is not None and str(who) == str(owner):
            return None
    return 'this agent belongs to another user'


#: What a refused steer answers, whether the goal is someone else's or does
#: not exist, so the answer never discloses which ids exist.
STEER_REFUSED = 'agent not found, or not yours to steer'


_LOOKUP = object()


def find_goal(db, goal_id: str):
    """The AgentGoal, else the CodingGoal, with this id; None when neither.
    The ONE id -> goal lookup for the steering gate (without the CodingGoal
    fallback the drawer's buttons 404 on every coding card)."""
    from .models import AgentGoal
    goal = db.query(AgentGoal).filter(AgentGoal.id == str(goal_id)).first()
    if goal:
        return goal
    try:
        from .models import CodingGoal
        return db.query(CodingGoal).filter(CodingGoal.id == str(goal_id)).first()
    except Exception:
        logger.debug('CodingGoal lookup unavailable', exc_info=True)
        return None


def steering_caller() -> SteeringCaller:
    """Who is calling, for may_steer.  THE one reader of the request's
    identity for every route that acts on or reads one goal.

    A caller the route's auth decorator already named (g.user: require_auth,
    or require_local_or_auth for a remote caller) is that user.  Otherwise
    (a loopback caller under require_local_or_auth) it is the user of a
    valid, unbanned token when one is sent, else this desktop's owner,
    HEVOLVE_OWNER_USER_ID -- the identity the camera, screen, computer-use
    and credential asks all go to.  The token comes first because
    HEVOLVE_OWNER_USER_ID is set at boot and goes stale when someone signs
    in afterwards (review of c3651a483: a signed-in desktop user got 403 on
    their own goal).  ``is_local`` is the loopback test either way, so a
    goal no person owns stays this machine's (may_steer).  Nothing a request
    body says is identity.
    """
    from flask import g, request
    from core.auth_local import _is_local_request
    from .auth import _get_user_from_token, holds_central_role, user_refusal
    local = _is_local_request()
    user = getattr(g, 'user', None)
    if user is not None:
        return SteeringCaller(user_id=str(user.id),
                              is_admin=holds_central_role(user),
                              is_local=local)
    auth = request.headers.get('Authorization', '')
    if auth.startswith('Bearer ') and auth[7:]:
        # The same token lookup require_auth uses, and the same one rule
        # (auth.user_refusal): a token whose person may not act here is no
        # token, and the local owner below answers.
        token_user, token_db = _get_user_from_token(auth[7:])
        try:
            if user_refusal(token_user) is None:
                return SteeringCaller(user_id=str(token_user.id),
                                      is_admin=holds_central_role(token_user),
                                      is_local=local)
        finally:
            if token_db is not None:
                token_db.close()
    from integrations.agent_engine.capability_setup import setup_owner
    return SteeringCaller(user_id=setup_owner(), is_admin=False, is_local=local)


def goal_to_steer(db, agent_id: str, verb: str, caller: SteeringCaller,
                  actor_id: str, *, goal=_LOOKUP, audit: bool = True):
    """The goal ``caller`` may steer (or read) with ``verb``, or why not.

    THE gate for every route that acts on or reads one goal: the dashboard's
    inject / pause / resume / cancel / snapshot / chat / a2a, /api/goals'
    GET / PATCH status / DELETE, and the tracker's inject / interview /
    dual-context.  Guarded by tests/unit/test_every_goal_route_asks_may_steer.py,
    which enumerates those blueprints' goal-scoped rules from the url_map.

    Returns ``(goal, None)``, or ``(None, {'error': STEER_REFUSED,
    'forbidden': True})`` for an unknown id or a caller may_steer refuses --
    the same answer for both, logged, and for a write (``audit``) audit-
    logged as ``<verb>_refused`` with the caller's identity and the real
    reason.  Reads pass ``audit=False``: the drawer polls every 2 s.

    ``goal``: a row the route already resolved another way (the tracker
    finds it by post), or None when it found none; by default the id is
    looked up here (AgentGoal, then CodingGoal: without the fallback the
    drawer's buttons 404 on every coding card).
    """
    if goal is _LOOKUP:
        goal = find_goal(db, agent_id)
    refusal = (may_steer(db, goal, caller) if goal
               else 'no goal with this id')
    if not refusal:
        return goal, None
    logger.warning('%s refused: caller=%s local=%s agent=%s: %s', verb,
                   caller.user_id, caller.is_local, agent_id, refusal)
    if not audit:
        return None, {'error': STEER_REFUSED, 'forbidden': True}
    try:
        from security.immutable_audit_log import get_audit_log
        get_audit_log().log_event(
            event_type='agent_steered',
            actor_id=str(actor_id or 'admin-ui'),
            action=f'{verb}_refused',
            detail={'agent_id': str(agent_id),
                    'caller_user_id': caller.user_id,
                    'caller_is_local': caller.is_local,
                    'reason': refusal},
            target_id=str(agent_id),
        )
    except Exception:
        logger.exception('%s_refused audit-log write failed for %s', verb,
                         agent_id)
    # ONE answer for "no such goal" and "not yours": a different one told
    # a stranger which goal ids exist (review of c3651a483).  The real
    # reason is in the log and the audit line above.
    return None, {'error': STEER_REFUSED, 'forbidden': True}


def inject_instruction(db, agent_id: str, instruction: str,
                       actor_id: str = 'admin-ui', *,
                       caller: SteeringCaller) -> Dict:
    """Append an operator instruction to the live GroupChat.

    Reuses the existing ``_groupchat_registry`` (populated by
    ``create_recipe.py``) and the ``user_prompt`` key convention from
    ``get_agent_chat_tail``.  The message is appended in autogen's
    user-message shape so the next select_speaker tick picks it up
    naturally — no separate "interrupt" path.

    Every inject also writes one ``agent_steered`` audit-log entry
    (verb=``inject``) so operator interventions stay attributable.

    Returns ``{ok, message_index, error}``.  ``ok=False`` when the
    GroupChat is not registered (process restarted, TTL expired, or
    /chat never ran for this agent in this process).

    ``caller`` is required: a goal is steered only by someone may_steer
    admits.  A refusal is ``forbidden: True`` (the route answers 403) and is
    audit-logged as ``inject_refused`` with the caller's identity.
    """
    out = {'ok': False, 'message_index': None, 'error': None}
    if not (instruction or '').strip():
        out['error'] = 'empty instruction'
        return out

    goal, refused = goal_to_steer(db, agent_id, 'inject', caller, actor_id)
    if refused:
        out.update(refused)
        return out

    try:
        from hartos.lifecycle_hooks import get_registered_groupchat
    except ImportError:
        out['error'] = 'groupchat registry unavailable'
        return out

    # Resolve the live GroupChat by its registry key {user_id}_{prompt_id}.
    # Human/coding agents carry a stable prompt_id on the row.  Autonomous
    # flywheel goals do NOT — dispatch_goal generates the prompt_id from a
    # deterministic goal_id hash and never writes it back, so the row's
    # prompt_id is null.  Recompute that SAME hash (single source:
    # dispatch.prompt_id_for_goal) and try it against the owner candidates
    # the daemon may have dispatched under — so the bridge can steer a
    # running flywheel goal, not only human agents.
    # Single-source goal-owner precedence (owner_id>created_by>user_id) shared
    # with the SSE attribution path so the two never drift.
    from core.event_attribution import goal_owner_user_id
    owner = goal_owner_user_id(goal)
    candidate_prompt_ids = []
    if getattr(goal, 'prompt_id', None):
        candidate_prompt_ids.append(str(goal.prompt_id))
    try:
        from integrations.agent_engine.dispatch import prompt_id_for_goal
        _hashed = prompt_id_for_goal(str(agent_id))
        if _hashed not in candidate_prompt_ids:
            candidate_prompt_ids.append(_hashed)
    except Exception:
        pass
    if not candidate_prompt_ids:
        out['error'] = 'agent has no resolvable prompt_id'
        return out

    user_id_candidates = [c for c in (
        owner, getattr(goal, 'user_id', None), 'system') if c]
    gc = None
    user_prompt = None
    for _pid in candidate_prompt_ids:
        for _uid in user_id_candidates:
            key = f'{_uid}_{_pid}'
            _found = get_registered_groupchat(key)
            if _found is not None:
                gc, user_prompt = _found, key
                break
        if gc is not None:
            break
    if gc is None:
        out['error'] = ('no live GroupChat registered for this agent '
                        '(not currently executing)')
        # The structured answer a client keys on ("this run is no longer
        # taking guidance"); the error prose may change.
        out['not_steerable'] = True
        return out

    try:
        messages = gc.messages
    except Exception:
        out['error'] = 'GroupChat has no messages attribute'
        return out

    msg = {
        'role': 'user',
        'name': f'OperatorInjection({actor_id})',
        'content': instruction.strip(),
    }
    try:
        messages.append(msg)
        out['message_index'] = len(messages) - 1
        out['ok'] = True
    except Exception as e:
        out['error'] = f'append failed: {e}'
        return out

    try:
        from security.immutable_audit_log import get_audit_log
        get_audit_log().log_event(
            event_type='agent_steered',
            actor_id=str(actor_id or 'admin-ui'),
            action='inject',
            detail={'agent_id': str(agent_id),
                    'message_index': out['message_index'],
                    'caller_user_id': caller.user_id,
                    'caller_is_local': caller.is_local,
                    'instruction_preview': instruction[:200]},
            target_id=str(agent_id),
        )
    except Exception:
        logger.exception('inject audit-log write failed for %s', agent_id)

    return out
