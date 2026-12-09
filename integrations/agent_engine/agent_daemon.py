"""
Unified Agent Goal Engine - Background Daemon

Finds active goals, detects idle agents, and dispatches work through /chat.
Skips CODING_GOAL_TYPES — those are handled by coding_daemon which adds
idle-agent detection and benchmark sync for the coding backends.

Uses prompt builder registry to build the right prompt per goal type.
Dispatches with autonomous=True so agents self-configure.
"""
import os
import time
import random
import logging
import threading
from datetime import datetime, timedelta

logger = logging.getLogger('hevolve_social')


from core.log_handlers import HARTOS_HANDLER_TAG as _HARTOS_HANDLER_TAG  # one tag, one rule


def _give_the_journal_a_root_handler(root=None):
    """The systemd entrypoint's process has NO root log handler unless someone
    installs one: hart-agent.nix runs `python -c "... AgentDaemon().run_forever()"`,
    nothing here ever configured logging, so every INFO line this daemon and the
    governor monitor emit went to Python's lastResort handler, which prints
    WARNING and above only. Measured on the Samsung node, generations 11 and 12
    (2026-09-24): `journalctl -u hart-agent-daemon` held ONE line per boot,
    systemd's "Started", through thirty minutes of ticks, yields and governor
    transitions; the yield reasons that explain why the box is or is not busy
    were invisible. The same rule hart_intelligence_entry applies to the backend
    (babefb0): attach a stdout handler ONLY when root has none, tagged so a host
    that already configured root (Nunba, pytest) is left exactly as found.
    Returns the handler it attached, or None.
    """
    # The rule itself lives in core.log_handlers, shared with
    # hart_intelligence_entry; this is the daemon's call site, kept so
    # run_forever reads as it did and the measurement above stays with it.
    from core.log_handlers import install_console_handler_if_bare
    return install_console_handler_if_bare(root)

# Lock protecting module-level mutable state accessed from daemon thread + API threads
_module_lock = threading.Lock()

# Track which tasks we've already sent HITL notifications for (avoid spam)
_hitl_notified: set = set()

# Goals refused for budget that stayed active (never_pause, or a refused
# pause): the refusal was already said once, so later ticks do not say it
# again.  Their budget is still read on every tick, and a goal with enough
# spark is dispatched and leaves this set.  A goal the budget pause did pause
# is never put here: it leaves the active goals, and if the owner resumes it,
# its budget is judged afresh.  It used to be skipped here before its budget
# was read, so a top-up never reached it: central's hive_growth goal waited
# about 63 hours after its top-up on 2026-10-31.
_budget_blocked_goals: set = set()

# Track dispatch failures per goal for exponential backoff.
# Maps goal_id → {'failures': int, 'skip_until': float}
_dispatch_backoff: dict = {}


def _flow_recipe_exists(prompt_id) -> bool:
    """Does the goal's flow-0 recipe artifact exist on disk?

    Recipes are written ONLY by after_all_actions_terminated() and the
    filename is keyed by dispatch.prompt_id_for_goal's hash, so it cannot
    belong to a different goal. Used by the CREATE/REUSE classifier to route
    dispatches. NOTE: recipe existence proves a procedure RAN once — it is
    NOT goal completion (steward decision 2026-06-10: completion is measured
    in spark transacted; do not wire this into the completion gate).
    """
    try:
        from core.platform_paths import get_recipe_prompts_dir
        _dir = get_recipe_prompts_dir()
    except Exception:
        _dir = 'prompts'
    try:
        return os.path.exists(os.path.join(_dir, f'{prompt_id}_0_recipe.json'))
    except Exception:
        return False


def _goal_identity(goal):
    """Map an AgentGoal row to the cross-node identity dict the peer-reuse
    client keys on. SINGLE source for both the reactive discovery sweep
    (_try_peer_recipe_reuse) and the proactive advert consult
    (_consult_recipe_advert), so the two legs can never key differently.
    """
    cfg = goal.config_json or {}
    return {
        'goal_id': str(goal.id),
        'goal_slug': cfg.get('bootstrap_slug') or '',
        'goal_type': goal.goal_type or '',
        'goal_title': goal.title or '',
        'goal_description': goal.description or '',
        'owner_id': str(goal.owner_id or goal.created_by or ''),
    }


def _consult_recipe_advert(goal, local_prompt_id):
    """PROACTIVE advert-layer consult for a goal with no LOCAL recipe.

    If an admitted peer already gossip-announced that it banked this
    goal's recipe, pull it DIRECTLY from the advertised peer, skipping
    the O(peers) discovery sweep. Returns 'pulled' (recipe banked, classify
    as REUSE) on a fresh advert hit, or None on miss/stale so the caller
    falls through to the reactive _try_peer_recipe_reuse floor (UNCHANGED).
    Never raises: any failure is logged and degrades to None.
    """
    try:
        from integrations.google_a2a.peer_reuse import consume_advert
        return consume_advert(_goal_identity(goal), local_prompt_id)
    except Exception as e:
        logger.info(
            f"Recipe-advert consult failed for goal "
            f"{getattr(goal, 'id', '?')}: {e}")
        return None


def _try_peer_recipe_reuse(goal, local_prompt_id, deadline):
    """Bounded A2A peer-reuse attempt for a goal with no LOCAL recipe.

    Maps the AgentGoal row to the cross-node identity dict and delegates
    to the canonical outbound client (integrations.google_a2a.peer_reuse).
    Returns 'pulled' (recipe banked locally, classify as REUSE),
    'invoked' (executed remotely this tick, outcome recorded), or None
    (fall through to CREATE exactly as before). Never raises: any
    failure is logged and degrades to None so the tick cannot crash.
    """
    try:
        from integrations.google_a2a.peer_reuse import try_peer_recipe_reuse
        return try_peer_recipe_reuse(
            _goal_identity(goal), local_prompt_id, deadline=deadline)
    except Exception as e:
        logger.info(
            f"Peer-reuse attempt failed for goal "
            f"{getattr(goal, 'id', '?')}: {e}")
        return None


def _idle_only_blocked(cfg) -> bool:
    """True when a goal flagged ``config.idle_only=True`` must be skipped
    because the machine is not idle right now.

    Reuses the ONE existing idle detector — ``ResourceGovernor.get_mode()``
    (core/resource_governor.py, MODE_IDLE = user away past
    IDLE_THRESHOLD_SECONDS and no external load) — no parallel scheduler.
    The daemon-wide ``should_yield_to_user()`` gate already backs the whole
    tick off while the user is active, but its STARVATION OVERRIDE forces a
    tick through after sustained yielding; this per-goal check keeps
    idle_only goals (e.g. paper_explanation) out of those forced ticks too.

    Fail-CLOSED on any error: idle_only means PROVEN idle — if the governor
    can't be consulted, the goal waits for the next tick.  Goals without
    the flag are never blocked here.
    """
    if not (cfg or {}).get('idle_only', False):
        return False
    from .dispatch import machine_is_idle
    return not machine_is_idle()


def _get_blocked_hitl_tasks(ledger, goal_id):
    """Get tasks blocked with APPROVAL_REQUIRED under a goal."""
    try:
        parent = ledger.get_task(goal_id)
        if not parent:
            return []
        blocked = []
        for child_id in (parent.child_task_ids or []):
            task = ledger.get_task(child_id)
            if task and str(task.blocked_reason) == 'APPROVAL_REQUIRED':
                blocked.append(task)
        return blocked
    except Exception:
        return []


def _send_hitl_notification(db, goal, task):
    """Send a one-time HITL notification for an approval-blocked task."""
    notif_key = f"{goal.id}:{task.id}"
    with _module_lock:
        if notif_key in _hitl_notified:
            return
        _hitl_notified.add(notif_key)

    try:
        from integrations.social.services import NotificationService
        owner_id = goal.created_by or goal.owner_id
        if not owner_id:
            return
        desc_preview = (task.description or '')[:100]
        # create() pushes it to the owner's devices once the daemon's session
        # commits (models.after_commit).  A second on_notification here
        # pushed it twice, the extra one BEFORE the commit, for a row that
        # could still roll back.
        NotificationService.create(
            db, str(owner_id), 'approval_required',
            target_type='thought_experiment',
            target_id=str(task.id),
            message=f'Agent needs your review: {desc_preview}',
        )
        logger.info(f"HITL notification sent for goal={goal.id} task={task.id}")
    except Exception as e:
        logger.debug(f"HITL notification failed: {e}")



def _seconds_since_iso(iso_str):
    """Age in seconds of an ISO timestamp, or None if it cannot be read.

    None means "unknown", and every caller treats unknown as "keep waiting"
    rather than as an expiry — a clock or format problem must never be the
    reason a goal gets paused.
    """
    try:
        stamp = datetime.fromisoformat(str(iso_str).replace('Z', ''))
    except (TypeError, ValueError):
        return None
    return (datetime.utcnow() - stamp).total_seconds()


def _later_iso(iso_str, seconds):
    """``iso_str`` moved ``seconds`` later, never past now (unreadable: as is)."""
    try:
        moved = datetime.fromisoformat(str(iso_str).replace('Z', '')) + \
            timedelta(seconds=float(seconds))
    except (TypeError, ValueError):
        return iso_str
    return min(moved, datetime.utcnow()).isoformat()


def _goal_ledger_grounding(goal_id):
    """Did the distributed ledger finish every task for this goal?

    Returns True (all tasks done), False (tasks outstanding), or None when
    this goal is not in the coordinator at all — a purely local dispatch,
    which has no ledger to ground against and falls back to the spark test.

    Read-only: `get_goal_progress` is the coordinator's OWN accounting
    (per-task status + result_hash), so the rule is not re-derived here.
    Note what this is NOT: `coordinator.verify_result()` re-hashes a stored
    result against its stored hash, which detects record tampering, not
    wrong work, so it is deliberately not used as the grounding signal.
    """
    try:
        from .dispatch import _get_distributed_coordinator
        coordinator = _get_distributed_coordinator()
        if not coordinator:
            return None
        progress = coordinator.get_goal_progress(str(goal_id))
        if not isinstance(progress, dict) or progress.get('error'):
            return None
        total = int(progress.get('total_tasks') or 0)
        if total <= 0:
            return None
        return int(progress.get('completed') or 0) >= total
    except Exception as e:
        # Unreachable coordinator must not silently complete a goal, but it
        # must not block one either: None = "no opinion", spark decides.
        logger.debug(f"Ledger grounding unavailable for goal {goal_id}: {e}")
        return None


def _hive_work_held_for(goal_id, within_s):
    """Why the goal's unfinished hive tasks wait on a person or an expert
    over the last ``within_s`` seconds (DistributedTaskCoordinator
    .held_for_help), or None: some task does not wait, there is no
    coordinator, or it cannot say.  None keeps the grounding wait counting,
    as before.  A wait for the person counts only while this node holds its
    ask (dispatch.goal_plan_card_state, the same word the re-dispatch keeps
    the task held on)."""
    try:
        from .dispatch import (_get_distributed_coordinator,
                               goal_plan_card_state)
        coordinator = _get_distributed_coordinator()
        if not coordinator:
            return None
        return coordinator.held_for_help(
            str(goal_id), within_s, lambda: goal_plan_card_state(goal_id))
    except Exception as e:
        logger.debug(f"Hive hold unreadable for goal {goal_id}: {e}")
        return None


#: What each goal's hive work was last said to wait on (_say_hive_wait).
_hive_wait_said = {}
_HIVE_WAIT_SAID_MAX = 256


def _say_hive_wait(goal_id, held_for) -> None:
    """Say what the goal's hive work waits on (``held_for``,
    _hive_work_held_for; None when it does not wait) when that starts,
    changes or ends, never on every settle: once a minute it was 120 INFO
    lines per goal in 2 h for a card nobody answered (review of
    6182b632a)."""
    key = str(goal_id)
    if held_for is None:
        if _hive_wait_said.pop(key, None) is not None:
            logger.info(f"Goal {key}: its hive work no longer waits on a "
                        f"person or the expert")
        return
    reason = held_for[:200] or 'no reason recorded'
    if _hive_wait_said.get(key) == reason:
        return
    _hive_wait_said[key] = reason
    while len(_hive_wait_said) > _HIVE_WAIT_SAID_MAX:
        _hive_wait_said.pop(next(iter(_hive_wait_said)))
    logger.info(f"Goal {key}: its hive work waits on a person or the expert "
                f"({reason}); that wait is not counted as a stalled hive run")


def _close_held_hive_tasks(goal_id, reply) -> int:
    """Complete the goal's hive tasks held for help with ``reply``, the
    reply of the goal's turn that just ran HERE and completed it
    (DistributedTaskCoordinator.complete_held_tasks, as this node).
    Returns how many; 0 when there is no coordinator or nothing is held."""
    try:
        from .dispatch import _get_distributed_coordinator
        from integrations.distributed_agent.requesters import this_node_id
        coordinator = _get_distributed_coordinator()
        if not coordinator:
            return 0
        here = this_node_id()
        if not here:
            logger.warning(f"Goal {goal_id}: its held hive tasks stay held: "
                           f"this node has no identity to complete them as")
            return 0
        closed = coordinator.complete_held_tasks(str(goal_id), here, reply)
        if closed:
            logger.info(f"Goal {goal_id}: closed {closed} hive task(s) held "
                        f"for help with the turn that ran here")
        return closed
    except Exception as e:
        logger.warning(f"Goal {goal_id}: its held hive tasks were not "
                       f"closed: {e}")
        return 0


_ESCALATION_KEYS = ('action_id', 'action', 'user_prompt', 'prompt_id', 'flow')


def _copilot_consent(db, goal, esc):
    """The copilot switch, asked for through the consent surface when it is off.

    The expert is the owner's Claude Code subscription.  With the switch on
    (admin page, or the owner's earlier "Always allow") the backend is
    registered if a restart never did it, and the turn proceeds: None.  With
    it off, the owner is asked ONCE through the same card every other consent
    uses, named by the agent, and the goal is skipped this tick but stays
    active, so the tick after the grant flips the switch takes the turn:
    (None, True) with no park.  A standing "Don't allow", or a grant the admin
    page later overrode, hands the action to a person through escalate_goal
    exactly as an unavailable expert does — the owner said no, and a goal
    skipped forever would look active while doing nothing.
    """
    from integrations.coding_agent.claude_code_backend import (
        COPILOT_CONSENT_TYPE, COPILOT_SWITCH_PLACE, copilot_enabled)
    from .model_registry import ensure_claude_code_registered
    if copilot_enabled():
        ensure_claude_code_registered()
        return None
    from .capability_setup import setup_owner
    owner = setup_owner()
    # Each reason is the real one and says where the copilot is turned back
    # on, so whoever reads the escalation can ask the right question (owner
    # 2026-11-22: "Real failure reasons should be available to the agent").
    where = f'it is turned back on in {COPILOT_SWITCH_PLACE}'
    parked_reason = None
    if not owner:
        parked_reason = ('the Claude Code copilot is switched off and this '
                         f'node has no owner to ask; {where}')
    else:
        try:
            from integrations.social.consent_service import ConsentService
            if ConsentService.check_consent(db, owner, COPILOT_CONSENT_TYPE):
                parked_reason = ('the Claude Code copilot is switched off on '
                                 'this computer although the owner allowed '
                                 f'agents to use it; {where}')
            elif ConsentService.declined(db, owner, COPILOT_CONSENT_TYPE):
                parked_reason = ('the owner has not allowed agents to use '
                                 'Claude (the Claude Code copilot is '
                                 f'switched off); {where}, or in Privacy '
                                 'settings')
            else:
                ConsentService.check_or_request(
                    db, owner, COPILOT_CONSENT_TYPE,
                    reason=(f"needs Claude for a step it could not finish: "
                            f"{str(esc.get('action') or '')[:120]}"),
                    requester_name=str(goal.title or '')[:100])
                logger.info(f"Goal {goal.id}: asked the owner to allow the copilot")
                return None, True
        except Exception as e:
            logger.warning(f"Goal {goal.id}: copilot consent check failed, "
                           f"parking: {e}")
            try:
                from integrations.social.consent_service import _what_went_wrong
                why = _what_went_wrong(e)
            except Exception:
                why = type(e).__name__
            parked_reason = ('the Claude Code copilot is switched off and '
                             'whether the owner allowed it could not be read '
                             f'({why}); {where}')
    from .goal_manager import GoalManager
    GoalManager.escalate_goal(db, goal.id, dict(
        {k: esc.get(k) for k in _ESCALATION_KEYS},
        reason=parked_reason, tried=['local']))
    return None, True


def _escalation_model_config(db, goal):
    """``(config_list, parked)`` for a goal whose stuck action is handed to
    the expert (#106d); ``(None, False)`` for every other goal.

    The escalation names the expert by model_id.  Its entry, which can hold a
    hive peer's token, is looked up here for this one dispatch and is never
    written or logged.  An expert that is no longer registered (Claude Code
    logged out, the peer gone) cannot take the turn, so the action goes to a
    person through escalate_goal and ``parked`` is True.
    """
    esc = (goal.config_json or {}).get('escalation') or {}
    if esc.get('next') != 'expert':
        return None, False
    from .model_registry import model_registry
    expert_id = esc.get('expert') or ''
    if expert_id == 'claude-code':
        verdict = _copilot_consent(db, goal, esc)
        if verdict is not None:
            return verdict
    backend = model_registry.get_model(expert_id)
    if backend is not None and backend.is_dispatchable():
        return backend.to_config_list(), False
    from .goal_manager import GoalManager
    GoalManager.escalate_goal(db, goal.id, dict(
        {k: esc.get(k) for k in _ESCALATION_KEYS},
        reason=f"the expert model {esc.get('expert')} is no longer available",
        tried=['local']))
    return None, True


def _action_banked(esc) -> bool:
    """True when the escalated action's recipe exists: the file the create
    loop's AUTO-ADVANCE and trace bank write when a step is done."""
    try:
        from hartos.helper import safe_prompt_path
        return os.path.exists(safe_prompt_path(
            esc['prompt_id'], esc['flow'], esc['action_id']))
    except Exception:
        return False


def _settle_expert_turn(db, goal, served) -> bool:
    """Judge the expert's turn on the action it was handed (#106d).

    Dispatch is synchronous, so by now the turn has run.  Only the escalation
    that turn served is judged: one created during the turn (the expert
    finished that action and a later one got stuck) has its own 'at' and
    waits for its own expert turn.  Returns True when the goal was parked for
    a person, so there is nothing more to settle.
    """
    cfg = dict(goal.config_json or {})
    esc = cfg.get('escalation') or {}
    if esc.get('next') != 'expert' or esc.get('at') != served.get('at'):
        return False
    # Done means the recipe was banked.  That is as strong as the banking and
    # no stronger: a placeholder recipe also reads as done (#107).
    if _action_banked(esc):
        cfg.pop('escalation', None)
        goal.config_json = cfg
        logger.info(f"Goal {goal.id}: the expert model finished action "
                    f"{esc.get('action_id')}")
        return False
    from .goal_manager import GoalManager
    GoalManager.escalate_goal(db, goal.id, dict(
        {k: esc.get(k) for k in _ESCALATION_KEYS},
        reason='the expert model did not finish it', tried=['local']))
    logger.info(f"Goal {goal.id}: the expert model did not finish action "
                f"{esc.get('action_id')}; handed to a person")
    return True


#: Resumes the daemon may give one goal it auto-paused for dispatch failures,
#: per pause episode; at this count the pause tells the goal's person once and
#: the goal stays paused until they resume it.
_RESUME_CAP = 3
#: Goals released per tick once a dispatch on this node succeeded.
_RESUME_BATCH = 3
#: With nothing succeeding, one paused goal is re-tried per this interval as a
#: probe of whether the cause has gone.
_RESUME_RETRY_INTERVAL_S = 1800
#: When the last probe resumed a goal, on time.monotonic(); 0.0 = never in this
#: process, so the first probe is due at once.  monotonic() counts from the
#: machine's boot, so reading 0.0 as a probe at boot made a node up under the
#: interval wait out its own uptime first (CI 2026-12-04: runners up minutes
#: read [] where a goal was due).
_last_probe_resume_at = 0.0


#: The structured record of why a goal is paused lives with the ONE pause
#: routine (GoalManager.pause_goal); the daemon reads only its own cause.
from .goal_manager import (  # noqa: E402
    PAUSE_CAUSE_DISPATCH_FAILURES, dispatch_failure_pause_reason,
    is_dispatch_failure_pause_reason)

#: A row paused before the structured record existed is the daemon's only if
#: its pause followed the goal's own last dispatch this closely (the daemon
#: pauses in the tick that dispatched); a person's pause comes later.
_LEGACY_PAUSE_FOLLOWS_DISPATCH_S = 3600


def _paused_right_after_its_last_dispatch(goal) -> bool:
    cfg = goal.config_json or {}
    last = getattr(goal, 'last_dispatched_at', None)
    paused_at = cfg.get('paused_at')
    if not last or not paused_at:
        return False
    try:
        stamp = datetime.fromisoformat(str(paused_at).replace('Z', ''))
    except Exception:
        return False
    try:
        delta = (stamp - last).total_seconds()
    except Exception:
        return False
    return 0 <= delta <= _LEGACY_PAUSE_FOLLOWS_DISPATCH_S


def _paused_for_dispatch_failures(goal) -> bool:
    """True for a goal THIS daemon auto-paused after consecutive dispatch
    failures and nobody has since taken in hand.  A pause for ledger
    grounding, no-op dispatches, budget, a person's help (escalate_goal) or a
    person's own dashboard pause carries a different cause and keeps.

    Both must hold (review of 20dc8c996 by hartos-73: trusting the cause
    alone resumed a goal an escalation had parked):
      * no human escalation is on the goal (escalation.next == 'human' is a
        person's hand, whatever the cause says);
      * the record's cause is the daemon's (pause_cause ==
        dispatch_failures); a renewed record carries its own cause.  Only a
        row paused before the record existed is read by its words
        (is_dispatch_failure_pause_reason), and then only when the pause
        followed the goal's own last dispatch within the hour and nothing
        has resumed it since.  The words were read first for every row, so
        rewording either writer's sentence would have left every new
        dispatch-failure pause unresumed (review of 3d4c5b3a3's set by
        claude-autostart-71).
    """
    cfg = goal.config_json or {}
    escalation = cfg.get('escalation') or {}
    if isinstance(escalation, dict) and escalation.get('next') == 'human':
        return False
    cause = cfg.get('pause_cause')
    if cause is not None:
        return cause == PAUSE_CAUSE_DISPATCH_FAILURES
    if not is_dispatch_failure_pause_reason(cfg.get('pause_reason')):
        return False
    if 'resume_count' in cfg:
        return False
    return _paused_right_after_its_last_dispatch(goal)


#: One dispatch-failure signature on this many of the daemon's goals is the
#: harness failing, not the goals: the daemon proposes the shared cause once.
_HARNESS_EXPERIMENT_MIN_GOALS = 3


def _failure_signature(why, goal_key=None):
    """The failure's key, as (signature, scrubbed): ONE normaliser for the
    pause that stores it and the proposer that matches it (review of
    3d4c5b3a3: the stored why[:80] was compared with a stripped copy, so a
    cut landing on a space, or a reason led by whitespace, matched nothing
    and three identical pauses filed no experiment, silently).  Stripped, cut
    to 80, stripped again where the cut left whitespace; '' for no reason at
    all.  The egress scrub (security.edge_privacy.scrub_text) runs on the
    whole text BEFORE the cut (review by claude-autostart-71: a key
    straddling the cut left a fragment too short for the secret patterns,
    which the proposer's scrub of the cut text then let into a public Post
    title).

    With no scrubber, or one that fails, the text is cut as written and
    ``scrubbed`` is False: it stays on the goal's own row, the pause that
    calls this still happens (review of 6d557b153 by claude-autostart-71:
    anything but an ImportError escaped into the pause arm before
    pause_goal), and the caller proposes nothing from it.  Raw stays local,
    what leaves is refused: hartos-00's review of cd49395bc reproduced a
    scrubber that failed on the whole text but not on the 80-char cut, and
    the proposer's own scrub of the cut passed a key fragment into a public
    ThoughtExperiment.  A goal paused before 6d557b153 holds a signature cut
    before the scrub; for a key-free failure it is the same text, and
    otherwise it does not count with the new ones toward the three-goal
    proposal, which is transitional."""
    text = str(why or '').strip()
    scrubbed = False
    try:
        from security.edge_privacy import scrub_text
        text = scrub_text(text).strip()
        scrubbed = True
    except ImportError:
        logger.debug(f"Goal {goal_key}: no egress scrubber; its failure "
                     f"signature stays on its own row and is not proposed")
    except Exception as exc:
        logger.warning(f"Goal {goal_key}: failure signature kept unscrubbed on "
                       f"its own row and not proposed: {exc}")
    return text[:80].rstrip(), scrubbed


def _propose_harness_experiment_for_signature(db, signature):
    """The harness proposes its own improvement: when ONE dispatch-failure
    signature has paused _HARNESS_EXPERIMENT_MIN_GOALS of this daemon's goals,
    file ONE thought experiment about the shared cause, so the auto-evolve
    loop has a candidate that came from the harness itself.

    Measured on central 2026-10-28: every auto-evolve cycle for weeks
    gathered 0 candidates (834 experiments, all the prover's August
    duplicates, 0 votes, none created since 08-12) while 17 goals paused on
    the SAME 400 in one day; the one systemic defect was written 17 times
    into pause_reason prose and proposed to nobody.

    Reuses the existing proposer path, not a second one:
    ThoughtExperimentService.create_experiment (the ConstitutionalFilter and
    the lifecycle stamps live there) as the 'nunba' system user the prover
    files under, and hive_benchmark_prover._open_experiment_exists so an
    unresolved question is never asked twice.  Coding goals are
    coding_daemon's and do not count.  ``signature`` is matched against the
    goals' stored pause_signature as written (both from _failure_signature);
    the text that leaves the goal's own row for a public Post, the title and
    the hypothesis, first passes the one egress scrub,
    security.edge_privacy.scrub_text (review of 3d4c5b3a3: a 401 body echoing
    a key fragment, or a peer URL with a token, would have been published
    verbatim), and no scrubber means no proposal.  Never raises: a refused or
    failing create leaves the pause exactly as written.  Returns the
    experiment dict or None.
    """
    try:
        signature = str(signature or '')
        if not signature:
            return None
        from integrations.social.models import AgentGoal
        from .goal_manager import CODING_GOAL_TYPES
        paused = db.query(AgentGoal).filter(
            AgentGoal.status == 'paused',
            ~AgentGoal.goal_type.in_(CODING_GOAL_TYPES),
        ).all()
        hit = [g for g in paused
               if _paused_for_dispatch_failures(g)
               and (g.config_json or {}).get('pause_signature') == signature]
        if len(hit) < _HARNESS_EXPERIMENT_MIN_GOALS:
            return None
        from security.edge_privacy import scrub_text
        public = scrub_text(signature)
        title = f'Harness: {public}'
        from integrations.agent_engine.hive_benchmark_prover import (
            _open_experiment_exists)
        if _open_experiment_exists(db, title):
            return None
        from integrations.social.services import UserService
        from integrations.social.thought_experiment_service import (
            ThoughtExperimentService)
        proposer = UserService.ensure_system_user(db, 'nunba', display_name='Nunba')
        kinds = ', '.join(sorted({str(g.goal_type) for g in hit}))
        result = ThoughtExperimentService.create_experiment(
            db, proposer.id, title,
            hypothesis=(
                f"{len(hit)} goals on this node paused on the same dispatch "
                f"failure: {public}. The harness, not the goals, is failing "
                f"({kinds}); the shared cause (endpoint settings, provider, "
                f"model) is one fix that resumes them all."),
            expected_outcome=(
                "The shared cause is fixed once; the daemon resumes these goals "
                "and they complete without a person."),
            intent_category='technology')
        if result:
            logger.info(f"Harness experiment proposed for {len(hit)} goals: {title}")
        return result
    except Exception as exc:
        logger.warning(f"Harness experiment not proposed: {exc}")
        return None


def _auto_pause_for_dispatch_failures(db, goal, goal_key, failure_count, why):
    """Pause a goal after consecutive dispatch failures, through the ONE
    pause routine (GoalManager.pause_goal): the prose for a person, the
    structured cause and the failure's signature for code; the strike count
    ended (the pause IS the record; a lingering count blocked the probe below
    for the whole process lifetime: review of 26b5f8177, finding 1); and,
    once the daemon's retries are spent, the ASK the owner's gate rule
    requires (BLOCK + ASK + RECOVERY) through the existing _tell_its_person,
    once per pause episode.

    The goal's status and config are RE-READ first, never flushed, as
    _settle_dispatched_goal re-reads them: the turn that failed may itself
    have written the row in its own session (its help reply ran
    escalate_goal, which hands the goal to a person and counts as a failure
    here), and that record stands.  The tick staged a copy of the pre-turn
    config (plus spark_at_dispatch) and the dispatch stamp before the turn;
    pausing that object overwrote the person's record (hartos-73's S7), and
    flushing it before the re-read did the same (review of fbc54ddd6: the
    row read paused with pause_reason, pause_cause, paused_by, escalation
    and told_at all gone, then resumed as the daemon's).  refresh() on the
    two attributes drops the staged copy and reloads them; the stamp this
    tick owns is flushed by the reload and kept; the one config key the tick
    owns, spark_at_dispatch, is carried over onto the row as committed when
    the goal is still active, and dropped with the rest of the copy when the
    turn parked it.
    """
    from .goal_manager import GoalManager
    pending = dict(goal.config_json or {})
    try:
        db.refresh(goal, ['config_json', 'status'])
    except Exception as e:
        # refresh() expired both attributes before it failed, so the staged
        # copy is already gone from the instance: the next read of either
        # attribute re-selects the row (or raises, for a row deleted during
        # the turn, as the parent's arm did).  The carry-over below re-applies
        # the tick's own key from ``pending``; nothing else of the staged copy
        # is wanted (review of d73463359, finding 1).
        logger.debug("Goal %s: re-read before the pause failed: %s", goal_key, e)
    with _module_lock:
        _dispatch_backoff.pop(goal_key, None)
    if goal.status != 'active':
        logger.info(
            f"Goal {goal_key}: not paused for dispatch failures, it is already "
            f"{goal.status} (parked during the turn; that record stands)")
        return
    cfg = dict(goal.config_json or {})
    if 'spark_at_dispatch' in pending:
        cfg['spark_at_dispatch'] = pending['spark_at_dispatch']
    signature, scrubbed = _failure_signature(why, goal_key)
    reason = dispatch_failure_pause_reason(failure_count, why)
    result = GoalManager.pause_goal(
        db, goal, cause=PAUSE_CAUSE_DISPATCH_FAILURES, by='daemon',
        reason=reason, config=cfg,
        extra={'pause_signature': signature} if signature else None)
    if not result.get('success'):
        logger.warning(f"Goal {goal_key}: pause refused ({result.get('error')})")
        return
    cfg = result['config']
    logger.warning(
        f"Goal {goal_key} AUTO-PAUSED after {failure_count} dispatch failures")
    if signature and scrubbed:
        _propose_harness_experiment_for_signature(db, signature)
    if (int(cfg.get('daemon_resume_count', 0) or 0) >= _RESUME_CAP
            and not cfg.get('told_at')):
        try:
            if GoalManager._tell_its_person(
                    db, goal,
                    f"{reason}. The daemon retried it {_RESUME_CAP} times; "
                    f"it stays paused until you resume it."):
                goal.config_json = dict(cfg, told_at=datetime.utcnow().isoformat())
        except Exception as exc:
            logger.debug(f"Goal {goal_key}: could not tell its person: {exc}")


def _resume_goals_paused_for_a_cleared_cause(db, cause_cleared, now=None,
                                             succeeded=None):
    """Resume goals this daemon auto-paused for dispatch failures once the
    cause has gone.  Returns the ids resumed, oldest pause first.
    ``succeeded`` is the goal whose dispatch just ran (either success site):
    its daemon_resume_count is reset here, once, because the retries are
    spent per pause episode (review of 26b5f8177, finding 6, and of
    20dc8c996: the fan-out success never reset it).

    Measured on central 2026-10-28: every LLM turn from 10-25 answered one
    400 ('Reasoning is mandatory for this endpoint'), 17 goals auto-paused
    that day on '5 consecutive dispatch failures', 70 paused / 4 active, 0
    dispatches in 24 h.  The endpoint fix lands with a deploy; nothing then
    resumed those goals (the only resume path was the dashboard steer), so
    the daemon sat idle with its goals in hand.

    ``cause_cleared`` True is a dispatch that just succeeded on this node:
    the evidence the failures' cause has gone, so up to _RESUME_BATCH goals
    are released.  False is the per-tick probe: with no ACTIVE goal still
    failing (its backoff entry, the existing record of that) ONE goal is
    re-tried per _RESUME_RETRY_INTERVAL_S, so an all-paused node re-tests
    its cause without an outside hand.  Each goal gets _RESUME_CAP daemon
    resumes per pause episode (the count is reset when it runs again), then
    stays paused and its person is told at the pause.

    Only this daemon's goals: coding goal types belong to coding_daemon,
    which writes the same prose into the same table (review of 26b5f8177,
    finding 3).  The resume itself is GoalManager.resume_goal, the one
    routine the dashboard uses too; the goal's backoff entry is cleared so
    the retry starts at zero; the write is committed here, because the
    tick's own commit sits behind two early returns that discarded a
    flushed resume (finding 4).  Never raises: a refused write leaves the
    goal exactly as it was.
    """
    global _last_probe_resume_at
    try:
        from integrations.social.models import AgentGoal
        from .goal_manager import GoalManager, CODING_GOAL_TYPES
        if succeeded is not None and (succeeded.config_json or {}).get(
                'daemon_resume_count'):
            _cfg = dict(succeeded.config_json)  # new dict: JSON column
            _cfg.pop('daemon_resume_count', None)
            succeeded.config_json = _cfg
        if cause_cleared:
            budget = _RESUME_BATCH
        else:
            # 0.0 is "never probed in this process": due at once, not one
            # interval after the machine booted.
            if (_last_probe_resume_at
                    and time.monotonic() - _last_probe_resume_at
                    < _RESUME_RETRY_INTERVAL_S):
                return []
            active_ids = {str(row[0]) for row in db.query(AgentGoal.id).filter(
                AgentGoal.status == 'active').all()}
            with _module_lock:
                still_failing = any(
                    int((info or {}).get('failures', 0) or 0) > 0
                    for key, info in _dispatch_backoff.items()
                    if str(key) in active_ids)
            if still_failing:
                return []
            budget = 1
        paused = db.query(AgentGoal).filter(
            AgentGoal.status == 'paused',
            ~AgentGoal.goal_type.in_(CODING_GOAL_TYPES),
        ).all()
        eligible = [
            g for g in paused
            if _paused_for_dispatch_failures(g)
            and int((g.config_json or {}).get('daemon_resume_count', 0) or 0)
            < _RESUME_CAP]
        eligible.sort(key=lambda g: str((g.config_json or {}).get('paused_at') or ''))
        resumed = []
        for goal in eligible[:budget]:
            by = 'daemon:cause_cleared' if cause_cleared else 'daemon:retry_probe'
            result = GoalManager.resume_goal(db, goal.id, resumed_by=by)
            if not result.get('success'):
                logger.warning(
                    f"Goal {goal.id}: resume refused ({result.get('error')}); "
                    f"left paused")
                continue
            cfg = dict(goal.config_json or {})
            cfg['daemon_resume_count'] = int(
                cfg.get('daemon_resume_count', 0) or 0) + 1
            goal.config_json = cfg
            with _module_lock:
                _dispatch_backoff.pop(str(goal.id), None)
            resumed.append(goal.id)
            logger.info(
                f"Goal {goal.id} RESUMED by the daemon ({by}, retry "
                f"{cfg['daemon_resume_count']} of {_RESUME_CAP}) after: "
                f"{str(cfg.get('last_pause_reason'))[:120]}")
        if resumed:
            if not cause_cleared:
                _last_probe_resume_at = time.monotonic()
            commit = getattr(db, 'commit', None)
            if callable(commit):
                commit()
        return resumed
    except Exception as exc:
        logger.warning(f"Resume of paused goals skipped: {exc}")
        return []


def _settle_dispatched_goal(db, goal, goal_key, served_escalation=None,
                            handed_to_hive=False, reply=None):
    """The ONE completion gate every dispatched goal must pass through.

    Dispatch-style-independent by construction: it re-reads the goal from
    the DB, so synchronous (dispatch_goal) and speculative
    (dispatch_speculative) handoffs are settled identically.

    A goal completes only when BOTH hold:
      1. this dispatch cost something (spark_spent > spark_at_dispatch), and
      2. the work is grounded — every ledger task for the goal is done.

    Two proxies used to stand in for that and both were satisfied before the
    work happened (measured on central 2026-09-02):
      - `spark_spent > 0` reads a LIFETIME counter, so a goal that ever spent
        spark passed forever.  Goal a4734e50 carried 101 spark from the day
        before.
      - the distributed branch (dispatch.py:737-752) returns the submitted
        goal id the instant `submit_goal` returns, so the gate ran before any
        work existed.  a4734e50 was marked completed at 12:39:36; its task was
        claimed at 12:43:46 and finished around 12:47 — declared done four
        minutes before the work started.

    Three outcomes, not two.  Making the gate stricter without the middle one
    would send every in-flight goal into the 5-strike noop pause within 2.5
    minutes, which is worse than the bug it fixes:
      completed             — spark spent this dispatch AND ledger grounded
      awaiting_verification — spark spent, work genuinely in flight; no noop
                              strike, bounded by HEVOLVE_GOAL_VERIFY_TIMEOUT_S
      noop                  — no new spark at all; unchanged 5-strike pause
    Continuous goals still never auto-complete.  A remediation goal (config
    'remediation') that would complete is checked against its loophole
    first: still reported, or not confirmable, and it is paused with cause
    remediation_open instead (goal_seeding.remediation_still_open).

    ``handed_to_hive`` (dispatch.handed_to_hive): the dispatch gave the goal
    to the coordinator, so it returned before any work existed and "this
    dispatch spent no spark" says nothing.  Judged by the hive run instead:
    while the run holds work the goal is awaiting_verification (no noop
    strike, the same timeout bound); once every task is done it completes on
    the spark charged since the handoff, which charge_goal_work_completed
    adds when the worker's flow completes, i.e. between two ticks and after
    the tick's own spark_at_dispatch snapshot.  spark_at_handoff keeps the
    figure from the handoff and marks the run as waiting to be settled.
    Measured on the owner's desktop 2026-10-10: 21 seed goals were paused
    with "5 dispatches produced 0 spark" because every handoff, returned
    instantly, was judged as a turn that had done nothing.

    A turn that ran HERE is judged by its own spend only: it hands nothing
    to the hive, so no hive task is its work.  It used to read the hive
    ledger too (from 856c6c039, before handed_to_hive split the two), so a
    task an earlier handoff left held kept every later local turn waiting
    until the timeout paused the goal: central 2026-11-18, goals 2669bc6c
    and 561bcef9, whose expert step ran here.  When such a turn completes
    the goal, ``reply`` (its reply; None for a fan-out, which has no one
    reply) closes the tasks held for help (_close_held_hive_tasks), so the
    hive ledger agrees.
    """
    # MERGE, never blind-write, the config this tick staged before the
    # dispatch.  The tick copied config_json and added spark_at_dispatch
    # before handing the goal off, and the dispatch can itself write the row:
    # the create loop parks a goal whose action it cannot finish, with the ask
    # in config (#106).  Flushing the tick's pre-dispatch copy would erase that
    # ask and its pause_reason, leaving a paused goal whose reason nobody can
    # read.  So re-read what is committed and carry over only the key this
    # tick owns.
    _staged = dict(goal.config_json or {})
    try:
        db.refresh(goal, ['config_json', 'status'])
        _latest = dict(goal.config_json or {})
        if 'spark_at_dispatch' in _staged:
            _latest['spark_at_dispatch'] = _staged['spark_at_dispatch']
        goal.config_json = _latest
    except Exception:
        goal.config_json = _staged   # no second read: keep the tick's copy
    # FLUSH BEFORE REFRESH.  refresh() expires the instance and reloads it
    # from the database, which silently discards every UN-FLUSHED pending
    # change on it -- here, the last_dispatched_at stamp and the
    # spark_at_dispatch snapshot the tick set moments earlier.
    #
    # Measured on central 2026-09-03 with a before_cursor_execute listener:
    # the tick reached the stamp and emitted NO `UPDATE agent_goals` at all.
    # The object showed up in session.dirty (the attribute HAD been set) but
    # its net diff was empty, because refresh had already reverted it.  Goal
    # rows sat frozen from 2026-09-02 12:32 -- the hour this gate shipped --
    # while the daemon dispatched every 30 seconds for two days.
    #
    # Flushing writes our pending change inside the open transaction, so the
    # reload below returns a row that already carries it, and the outer
    # db.commit() still governs whether any of it survives.
    try:
        db.flush()
    except Exception:
        pass  # a flush failure must not stop the gate from judging
    try:
        db.refresh(goal)
    except Exception:
        pass  # refresh failure → fall through to attribute read
    # Settle only a goal that is still active.  One parked during the dispatch
    # (the create loop escalating a stuck action, the budget gate, the owner's
    # pause) keeps that state and its reason: completing it here would record
    # work nobody verified, and a noop strike would overwrite the pause_reason
    # the owner or the co-pilot has to read (#106).
    if getattr(goal, 'status', 'active') != 'active':
        logger.info(f"Goal {goal_key} is {goal.status} after its dispatch; "
                    f"leaving it as it is")
        return
    # A turn handed to the expert settles that action first (#106d).
    if served_escalation and _settle_expert_turn(db, goal, served_escalation):
        return
    # COPY, never mutate-in-place.  The model's column is
    # MutableDict.as_mutable(JSON) (_models_local.py), which tracks in-place
    # changes, but this gate is also handed goals whose config_json is a plain
    # dict (tests, other callers' stand-ins), where mutating the dict the
    # attribute already holds and assigning that same object back is no
    # change at all.  A new dict is written under every column type.
    cfg = dict(goal.config_json or {})
    is_continuous = cfg.get('continuous', False)
    # Spark reserved at dispatch is a pre-check, not work.  Its holder gives
    # it back (dispatch_goal when its turn ends, the speculative expert when
    # its task ends); any still held here (an expert still running, a release
    # that failed) is not counted as spent either, or a reservation would
    # complete a goal whose turn did nothing: 18 on central 2026-10-17
    # (review of aeb5d4831, finding 1).  The snapshot the tick took before
    # the dispatch reads spark the same way.
    from .budget_gate import spark_spent_on_work
    spark_spent = spark_spent_on_work(goal_key, goal.spark_spent)
    # Per-dispatch, not lifetime.  Absent key (a goal dispatched before this
    # code shipped) degrades to the old `> 0` test rather than blocking.
    spark_at_dispatch = cfg.get('spark_at_dispatch')
    if spark_at_dispatch is None:
        spark_this_dispatch = spark_spent
    else:
        spark_this_dispatch = spark_spent - int(spark_at_dispatch or 0)
    # Completion = SPARK: the goal's purpose is spark
    # transacted on real work (steward decision 2026-06-10 —
    # a flow-recipe artifact proves a procedure RAN once, not
    # that the goal's economic outcome happened, so recipe
    # existence must NOT complete a goal). On all-local boxes
    # spark_spent stays 0 today because estimate_llm_cost_
    # spark prices local work at 0 — the fix is metering
    # local work into spark, not weakening this gate.
    if is_continuous:
        # Continuous goals never auto-complete; cooldown gate
        # higher up already prevents re-dispatch storms.
        return
    # goal_key IS str(goal.id) at every call site, and it is the same string
    # dispatch_goal_distributed submits as the coordinator goal id.  Using it
    # keeps this gate judging its own arguments rather than reaching into the
    # ORM object.
    if handed_to_hive:
        grounded = _goal_ledger_grounding(goal_key)
        base = cfg.get('spark_at_handoff')
        if base is None:
            base = spark_spent if spark_at_dispatch is None else spark_at_dispatch
        earned = spark_spent - int(base or 0)
        if grounded is False:
            cfg['spark_at_handoff'] = int(base or 0)
            outcome = 'awaiting'
        elif grounded and earned > 0:
            outcome = 'completed'
        else:
            # Finished with nothing charged, or no task set at all: this run
            # did no work.  Its marks go, so the next dispatch starts afresh.
            cfg.pop('spark_at_handoff', None)
            cfg.pop('awaiting_verification_since', None)
            outcome = 'noop'
    elif spark_this_dispatch > 0:
        # Work ran here and cost something this time round.  No hive task is
        # this dispatch's (see the docstring), so the spend decides.
        grounded = None
        outcome = 'completed'
    else:
        outcome = 'noop'
    # Spend is necessary, not sufficient, for a goal that names its own test.
    # A remediation goal (seeded by goal_seeding.auto_remediate_loopholes,
    # config 'remediation') is done only when its loophole is gone; its turn
    # costing spark shows only that it ran.  269 of them completed on central
    # 2026-11-02 while the loophole stayed, and each completion let the next
    # hourly re-seed in.  Goals without a test settle exactly as before.
    still_open = None
    if outcome == 'completed' and cfg.get('remediation'):
        from .goal_seeding import remediation_still_open
        still_open = remediation_still_open(cfg['remediation'])
        if still_open:
            outcome = 'remediation_open'
    if outcome == 'remediation_open':
        # Paused, not left active: an active goal is dispatched again on the
        # next tick, and re-running a remediation whose loophole is still
        # there spends again for nothing.  A paused one also blocks the
        # hourly re-seed (auto_remediate_loopholes skips active and paused
        # goals of the same type).  It did work, so the noop trail goes.
        cfg.pop('noop_dispatch_count', None)
        cfg.pop('awaiting_verification_since', None)
        cfg.pop('spark_at_handoff', None)
        from .goal_manager import GoalManager, PAUSE_CAUSE_REMEDIATION_OPEN
        _res = GoalManager.pause_goal(
            db, goal, cause=PAUSE_CAUSE_REMEDIATION_OPEN, by='daemon',
            reason=(f'Paused: its remediation ran, but {still_open}.  It is '
                    f'done only when the loophole is gone.'),
            config=cfg)
        cfg = _res.get('config', cfg)
        if _res.get('success'):
            logger.warning(f"Goal {goal_key} PAUSED, not completed: "
                           f"{still_open}")
        goal.config_json = cfg
    elif outcome == 'awaiting':
        # In flight. Not a noop — do not touch the noop counter, and do
        # not re-spin the goal — but do not sit here silently forever
        # either: the pause below is the bound.
        from .dispatch import goal_turn_held
        since = cfg.get('awaiting_verification_since')
        if not since:
            since = datetime.utcnow().isoformat()
            # A new wait (a first handoff, or a resumed goal) says what it
            # waits on afresh.
            _hive_wait_said.pop(str(goal_key), None)
        elif goal_turn_held(goal, db):
            # The provider's wait, not the work's: while the goal's turn could
            # not start here (dispatch.goal_turn_held) the time since the last
            # check never counts (central 2026-11-16: 5 goals paused while the
            # worker held on the free model's OPEN breaker).
            since = _later_iso(since, _seconds_since_iso(
                cfg.get('last_verification_check')))
        else:
            # The person's wait, not the hive's: while every unfinished task
            # of the run was held for help since the last check (a turn that
            # waits on its person's card, hold_task), that time does not
            # count either.  A turn waiting for the person keeps its goal
            # active with no strike (core.agent_tools.is_waiting_for_person).
            # Central 2026-11-19: goals fb84cdce and 5ba50f98 were paused
            # "Check the distributed worker" while the plan waited on the
            # owner's approval card.
            checked = _seconds_since_iso(cfg.get('last_verification_check'))
            held_for = _hive_work_held_for(goal_key, checked)
            if held_for is not None:
                since = _later_iso(since, checked)
            _say_hive_wait(goal_key, held_for)
        cfg['awaiting_verification_since'] = since
        cfg['last_verification_check'] = datetime.utcnow().isoformat()
        waited = _seconds_since_iso(since)
        timeout_s = int(os.environ.get(
            'HEVOLVE_GOAL_VERIFY_TIMEOUT_S', '1800'))
        if waited is not None and waited > timeout_s:
            # The wait ends with the pause.  Left in place, the mark made
            # a resumed goal's first settle read the old wait as expired
            # and pause it again on the spot.
            cfg.pop('awaiting_verification_since', None)
            cfg.pop('spark_at_handoff', None)
            # The ONE pause routine, with this pause's own cause.
            from .goal_manager import GoalManager, PAUSE_CAUSE_LEDGER_GROUNDING
            _res = GoalManager.pause_goal(
                db, goal, cause=PAUSE_CAUSE_LEDGER_GROUNDING, by='daemon',
                reason=(
                    f'Auto-paused: work was handed to the hive, but the '
                    f'ledger never reported every task done after '
                    f'{int(waited)}s.  Check the distributed worker on this '
                    f'node before resuming.'),
                config=cfg)
            cfg = _res.get('config', cfg)
            if _res.get('success'):
                logger.warning(
                    f"Goal {goal_key} AUTO-PAUSED after {int(waited)}s "
                    f"awaiting ledger grounding")
        else:
            logger.info(
                f"Goal {goal_key} awaiting verification "
                f"(spark_this_dispatch={spark_this_dispatch}, "
                f"ledger tasks outstanding)")
        goal.config_json = cfg
    elif outcome == 'completed':
        # grounded is True (every ledger task done) or None (a turn that
        # ran here, where spend on this dispatch is the evidence).  That
        # turn's reply closes the hive tasks an earlier handoff left held.
        if not handed_to_hive and isinstance(reply, str) and reply.strip():
            _close_held_hive_tasks(goal_key, reply)
        goal.status = 'completed'
        cfg['completed_at'] = datetime.utcnow().isoformat()
        cfg['completion_grounding'] = (
            'ledger_tasks_complete' if grounded else 'local_dispatch_spend')
        cfg.pop('noop_dispatch_count', None)
        cfg.pop('awaiting_verification_since', None)
        cfg.pop('spark_at_handoff', None)
        goal.config_json = cfg
        logger.info(
            f"Goal {goal_key} COMPLETED "
            f"(spark_this_dispatch={spark_this_dispatch}, "
            f"grounding={cfg['completion_grounding']})")
    else:
        # Dispatched but zero real work — track and back off.
        noop_count = int(cfg.get('noop_dispatch_count', 0)) + 1
        cfg['noop_dispatch_count'] = noop_count
        cfg['last_noop_dispatch'] = datetime.utcnow().isoformat()
        if noop_count >= 5:
            # The ONE pause routine, with this pause's own cause.
            from .goal_manager import GoalManager, PAUSE_CAUSE_NOOP_DISPATCHES
            _res = GoalManager.pause_goal(
                db, goal, cause=PAUSE_CAUSE_NOOP_DISPATCHES, by='daemon',
                reason=(
                    f'Auto-paused: {noop_count} consecutive '
                    f'dispatches produced 0 spark — work is not '
                    f'reaching tool execution.  Investigate '
                    f'agent prompt or tool registration.'),
                config=cfg)
            cfg = _res.get('config', cfg)
            if _res.get('success'):
                logger.warning(
                    f"Goal {goal_key} AUTO-PAUSED after "
                    f"{noop_count} noop dispatches")
        else:
            logger.info(
                f"Goal {goal_key} dispatched but "
                f"{'its hive run finished with no spark charged' if handed_to_hive else 'this dispatch spent no spark'}"
                f" (lifetime={spark_spent}, noop #{noop_count})")
        goal.config_json = cfg

def _reply_failure(result):
    """Why a reply dispatch_goal returned is not work done, or None: the
    CREATE pipeline's {"status": "error"} envelope, or a help pause (the
    action was handed to a person or the expert).  The rule the hive worker
    applies (HeldForHelp), for the tick and for a parallel subtask alike.
    Counted as success, it cleared the backoff and, for a continuous goal,
    re-ran the impossible action every 5 minutes for five months
    (593beaf08); a parallel subtask that ended that way was marked
    COMPLETED and unblocked its dependents."""
    from core.agent_tools import is_action_error_reply, is_help_pause
    if is_action_error_reply(result) or is_help_pause(result):
        return ' '.join(str(result).split())[:200]
    return None


def _subtask_outcome(goal_id, result) -> dict:
    """One parallel subtask's turn as parallel_dispatch records it: done,
    failed with its reason, or deferred (it did not run: a person is using
    this computer, the local model is busy; the subtask goes back to the
    queue).  Read from the thread that dispatched it (dispatch keys the
    reason by thread)."""
    from .dispatch import dispatch_failure_reason, is_transient_deferral
    if result is None:
        if is_transient_deferral(goal_id):
            return {'success': False, 'deferred': True, 'response': None,
                    'error': dispatch_failure_reason(goal_id) or 'deferred'}
        return {'success': False, 'response': None,
                'error': dispatch_failure_reason(goal_id)
                or 'dispatch returned no response'}
    why = _reply_failure(result)
    if why:
        return {'success': False, 'response': result, 'error': why}
    return {'success': True, 'response': result}


class AgentDaemon:
    """Background daemon: active goals (any type) + idle agents → /chat dispatch."""

    def __init__(self):
        self._interval = int(os.environ.get('HEVOLVE_AGENT_POLL_INTERVAL', '30'))
        self._running = False
        self._thread = None
        self._lock = threading.Lock()
        self._tick_count = 0
        self._remediate_every = int(os.environ.get(
            'HEVOLVE_REMEDIATE_INTERVAL_TICKS', '10'))
        # Cache SmartLedger instances by (agent_id, session_id) to avoid
        # re-creating them every tick (which spams "starting fresh" logs).
        self._ledger_cache: dict = {}
        # Exponential backoff on consecutive tick failures
        self._consecutive_failures = 0
        self._BACKOFF_MAX = 300  # 5 minute cap
        # Proactive hive tick state
        self._next_hive_explore_time = time.time() + random.randint(300, 1800)
        self._base_interval = self._interval  # remember original for optimizer
        # ── starvation override ──────────────────────────────────────
        # When the canonical ``should_yield_to_user()`` gate returns True
        # tick after tick (sustained system pressure: ResourceGovernor in
        # ACTIVE mode → throttle=0.05, or IDLE mode with cpu>0.8 →
        # throttle=0.2; either is below the gate's 0.3 threshold), every
        # active goal stalls indefinitely and the self-heal pile-up grows
        # exponentially.
        #
        # Production incident (2026-05-20, 140+ stalled goals, oldest
        # since 2026-05-12): system CPU sustained ~90 % from a different
        # daemon (compute_optimizer process_iter walk) → governor stayed
        # in ACTIVE 60 % of the time → agent_daemon yielded every tick →
        # zero dispatches in 8 days → ``tts.probe`` + ``subprocess.tool_load``
        # error emitters each created a fresh self_heal goal every minute
        # → 70+ duplicate self_heal entries piled up.
        #
        # Fix: track the wall-clock of the last successful tick (one that
        # at least *queried* goals — not necessarily one that dispatched,
        # so an idle system with no active goals doesn't trigger the
        # override).  When the gate has been blocking longer than
        # ``HEVOLVE_AGENT_STARVATION_S`` (default 600 s = 10 min), bypass
        # ``should_yield_to_user()`` for ONE tick and log a WARNING so
        # the operator sees the bypass.  Bounded blast radius — single
        # tick of relief, then back to honoring the gate.  Matches the
        # watchdog's ``mark_in_llm_call`` escalation pattern.
        self._last_tick_completed_at = time.monotonic()
        # 120s default — under sustained pressure the flywheel forces a
        # tick every 2 min instead of every 10.  Combined with the
        # override raising max_concurrent past the throttled floor, this
        # gives ~30-60 growth-goal dispatches/hour even when the
        # ResourceGovernor is in ACTIVE mode.  Tune up if it crowds the
        # user-facing chat path; tune down if the flywheel is still slow.
        self._starvation_s = int(os.environ.get(
            'HEVOLVE_AGENT_STARVATION_S', '120'))
        # ── Agentic-home re-compose cadence ──────────────────────────
        # The home re-composes itself on a slow idle cadence (default 5 min)
        # so the local LLM is only spent when there is something to refresh,
        # never on every 30s tick.  ``0`` here means "compose on the first
        # idle tick" so the surface upgrades from the offline skeleton soon
        # after the boot grace ends.  Tunable via HART_HOME_COMPOSE_INTERVAL_S.
        self._home_compose_interval_s = int(os.environ.get(
            'HART_HOME_COMPOSE_INTERVAL_S', '300'))
        self._next_home_compose_at = 0.0
        # Auto-evolve rides the thought-experiment lifecycle tick below.  A
        # wall-clock cadence keeps it independent of whether ordinary goals
        # exist, while 0 remains an operator kill switch.
        self._auto_evolve_interval_s = max(0, int(os.environ.get(
            'HEVOLVE_AUTO_EVOLVE_INTERVAL_S', '900')))
        self._next_auto_evolve_at = 0.0

    def start(self):
        with self._lock:
            if self._running:
                return
            # Never replace a worker that is still alive.  This used to
            # reassign self._thread unconditionally, so a predecessor that
            # was still running became an untracked orphan: it kept
            # executing while _thread pointed at the new one, and the
            # supervisor's is_alive() check -- which only ever inspects the
            # CURRENT _thread -- could not see it.  Measured in one process
            # 2026-08-17, successive thread dumps: 5, 6, 7, 8, 9, 10, 11, 12
            # threads named agent_daemon, +1 per supervisor tick.
            #
            # Re-arm the live worker instead of spawning beside it: its
            # `while self._running` reads True again and it continues.  If it
            # had already left the loop it dies, and the supervisor's next
            # tick sees a dead _thread with _running=True and takes the
            # zombie-recovery branch (integrations/agent_engine/__init__.py),
            # which spawns cleanly.  One tracked worker is diagnosable; N
            # orphans are not.
            if self._thread is not None and self._thread.is_alive():
                self._running = True
                logger.warning(
                    "agent daemon start(): worker %s still alive with "
                    "_running=False -- re-arming it instead of spawning a "
                    "second (orphan-leak guard)", self._thread.name)
                return
            self._running = True
            self._consecutive_failures = 0
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name='agent_daemon')
        self._thread.start()
        logger.info(f"Agent daemon started (interval={self._interval}s)")

    def run_forever(self):
        """Start the daemon and BLOCK — the foreground entrypoint for systemd.

        start() spawns the worker thread and returns immediately; a systemd
        ExecStart (nixos/modules/hart-agent.nix calls AgentDaemon().run_forever())
        needs the process to stay alive, so we start then join the worker. If the
        worker thread ever exits this returns and systemd's Restart=on-failure
        relaunches the unit. Without this method the unit crashed on boot with
        AttributeError: 'AgentDaemon' object has no attribute 'run_forever'.

        The governor's monitor runs in THIS process too, monitor only.  This
        unit is its own process, and only the backend
        (hart_intelligence_entry.py) ever started a governor, so every
        get_mode() here, in _idle_only_blocked and in the starvation
        override, read the constructor's MODE_ACTIVE for as long as the
        process lived (found 2026-09-23 on the Samsung box).  Monitor only:
        the enforcer and the proactive stream stay in the backend, see
        ResourceGovernor.start.  Best-effort, so a governor fault can never
        keep the goal engine from starting; the reads then fail closed to
        "not idle" exactly as they did before.
        """
        _give_the_journal_a_root_handler()
        try:
            from core.resource_governor import get_governor
            get_governor().start(monitor_only=True)
        except Exception as e:
            logger.warning("Agent daemon: governor monitor did not start "
                           "(idle reads stay closed): %s", e)
        self.start()
        if self._thread is not None:
            self._thread.join()

    def stop(self):
        with self._lock:
            self._running = False
        if self._thread:
            self._thread.join(timeout=10)

    def _advance_thought_experiments(self):
        """Drive the experiment lifecycle off its own stored deadlines.

        Never raises into the daemon loop: a lifecycle hiccup must not stop
        goal dispatch, same contract as the proactive/home ticks above.
        """
        try:
            from integrations.social.models import db_session
            from integrations.social.thought_experiment_service import (
                ThoughtExperimentService)
            with db_session() as db:
                ThoughtExperimentService.advance_due_experiments(db)
        except Exception as exc:
            logger.debug("Thought-experiment lifecycle tick skipped: %s", exc)

        # The world model votes on open experiments (owner, 2026-10-19:
        # agents AND the world model vote), off this loop.
        self._spawn_world_model_votes_async()

        # Complete the existing GATHER->DISPATCH->AgentGoal loop: first project
        # canonical goal outcomes back onto its active session, then start a new
        # bounded cycle only on cadence and only when no cycle is active.
        try:
            from .auto_evolve import get_auto_evolve_orchestrator
            orchestrator = get_auto_evolve_orchestrator()
            status = orchestrator.reconcile()
            now = time.monotonic()
            interval = self._auto_evolve_interval_s
            if interval <= 0 or now < self._next_auto_evolve_at:
                return
            self._next_auto_evolve_at = now + interval
            if status.get('status') in ('selecting', 'dispatching', 'running'):
                return
            result = orchestrator.start(user_id='system')
            if result.get('success'):
                logger.info(
                    "Agent daemon: auto-evolve cycle %s started",
                    result.get('session_id'))
            else:
                logger.debug(
                    "Agent daemon: auto-evolve cycle not started: %s",
                    result.get('reason'))
        except Exception as exc:
            logger.debug("Auto-evolve daemon tick skipped: %s", exc)

    def _try_parallel_dispatch(self, goal, idle_agents, dispatched, max_concurrent):
        """Fan a goal's parallel-ready subtasks out to concurrent turns.

        Returns how many subtasks ended each way, {'completed', 'failed',
        'deferred'}, all 0 when the goal has none to run.  A deferred subtask
        did not run (a person is using this computer, the local model is
        busy): it is PENDING again for a later tick, and the caller neither
        settles nor penalises the goal for it.
        """
        nothing = {'completed': 0, 'failed': 0, 'deferred': 0}
        try:
            ledger = self._get_goal_ledger(goal)
            if not ledger:
                return nothing

            parallel_tasks = ledger.get_parallel_executable_tasks()
            if not parallel_tasks:
                return nothing

            from .parallel_dispatch import dispatch_parallel_tasks
            from .dispatch import dispatch_goal

            batch_count = min(
                len(parallel_tasks),
                len(idle_agents) - dispatched,
                max_concurrent - dispatched,
            )
            if batch_count <= 0:
                return nothing

            def _dispatch_task(task):
                """Dispatch a single parallel subtask via /chat."""
                goal_id = str(goal.id) if hasattr(goal, 'id') else ''
                goal_type = goal.goal_type if hasattr(goal, 'goal_type') else 'marketing'
                user_id = str(goal.user_id) if hasattr(goal, 'user_id') else 'system'
                return _subtask_outcome(goal_id, dispatch_goal(
                    task.description, user_id, goal_id, goal_type))

            result = dispatch_parallel_tasks(
                ledger, _dispatch_task, max_concurrent=batch_count)

            outcome = {k: int(result.get(k, 0)) for k in nothing}
            if any(outcome.values()):
                logger.info(
                    f"Parallel dispatch for goal {goal.id}: "
                    f"{outcome['completed']} completed, {outcome['failed']} "
                    f"failed, {outcome['deferred']} back in the queue")
            return outcome

        except Exception as e:
            logger.debug(f"Parallel dispatch check failed: {e}")
            return nothing

    def _get_goal_ledger(self, goal):
        """Get a SmartLedger for a goal's task graph (if one exists).

        Returns None when no ledger exists or it has only 1 task (no parallelism).
        Ledger instances are cached on self._ledger_cache to avoid re-creating
        (and re-logging "starting fresh") on every daemon tick.
        """
        try:
            from agent_ledger import SmartLedger
            goal_id = str(goal.id) if hasattr(goal, 'id') else ''
            user_id = str(goal.user_id) if hasattr(goal, 'user_id') else 'system'

            cache_key = (user_id, goal_id)
            ledger = self._ledger_cache.get(cache_key)
            if ledger is None:
                ledger = SmartLedger(agent_id=user_id, session_id=str(goal_id))
                self._ledger_cache[cache_key] = ledger

            # Use the ledger's resolved dir (handles bundled/read-only fallback)
            ledger_path = str(ledger.ledger_file)
            if os.path.isfile(ledger_path):
                ledger.load(ledger_path)
                if len(ledger.tasks) > 1:
                    return ledger
        except Exception:
            pass
        return None

    def _wd_heartbeat(self):
        """Send heartbeat to watchdog between potentially blocking operations."""
        try:
            from security.node_watchdog import get_watchdog
            wd = get_watchdog()
            if wd:
                wd.heartbeat('agent_daemon')
        except Exception:
            pass

    def _wd_sleep(self, seconds: float) -> None:
        """Sleep for ``seconds`` while keeping the watchdog heartbeat fresh.

        Delegates to the canonical ``NodeWatchdog.sleep_with_heartbeat``
        helper so a 480s exponential-backoff sleep can't silently age
        the heartbeat past the 300s frozen threshold. See the helper's
        docstring for the full incident context.  The module-level
        helper re-resolves the watchdog every chunk, so a watchdog that
        appears mid-sleep (this daemon can start before it exists) is
        heartbeated from its next chunk instead of never.
        """
        try:
            from security.node_watchdog import sleep_with_heartbeat
        except Exception as e:
            logger.warning("agent_daemon: heartbeat sleep unavailable, falling "
                           "back to a plain sleep (no heartbeats, the "
                           "watchdog may restart this thread): %s", e, exc_info=True)
            time.sleep(seconds)
            return
        sleep_with_heartbeat('agent_daemon', seconds,
                             stop_check=lambda: not self._running)

    def _proactive_hive_tick(self):
        """Proactive hive daemon tick — exploration, self-promotion, and compute optimization.

        Runs alongside the main tick on a random 5-30 minute interval.
        All imports are lazy (try/except) so missing modules never crash the daemon.

        Feeds dense attribution chain to WorldModelBridge via agent_attribution.
        """
        # Single canonical daemon yield gate (user activity + system
        # pressure).  Without this the proactive tick saturates GIL with
        # speculative dispatches (DB churn + LLM HTTP) while the user is
        # actively chatting — py-spy showed 8s+ sampling lag.
        from .dispatch import should_yield_to_user
        if should_yield_to_user():
            return

        now = time.time()

        # Attribution: track this tick as a long-horizon action
        action_id = None
        try:
            from integrations.agent_engine.agent_attribution import (
                begin_action, record_step, complete_action,
            )
            # Periodically clean expired actions (once per hour)
            if int(now) % 3600 < 30:
                from integrations.agent_engine.agent_attribution import get_attribution
                get_attribution().cleanup_expired()
            action_id = begin_action(
                agent_id='agent_daemon',
                action_type='proactive_hive_tick',
                expected_outcome={'status': 'ok'},
                acceptance_criteria=[
                    'benchmark_prover_reachable',
                    'optimizer_health_score > 0',
                ],
            )
        except Exception:
            pass  # Attribution is best-effort — never break the tick

        # ── 1. Random-interval hive exploration ──
        if now >= self._next_hive_explore_time:
            # Schedule next exploration (5-30 minutes from now)
            self._next_hive_explore_time = now + random.randint(300, 1800)
            if action_id:
                try:
                    record_step(action_id, 'hive_exploration_scheduled',
                                state={'next_in_s': self._next_hive_explore_time - now},
                                decision='explore_now', confidence=0.9)
                except Exception:
                    pass

            # Check benchmark prover for active benchmark needs
            benchmark_needs = None
            try:
                from integrations.agent_engine.hive_benchmark_prover import get_prover
                prover = get_prover()
                benchmark_needs = prover.get_status()
                logger.info(
                    f"Proactive hive: benchmark prover checked "
                    f"(loop_running={benchmark_needs.get('loop_running', False)})")
            except ImportError:
                logger.debug("Proactive hive: hive_benchmark_prover not available")
            except Exception as e:
                logger.debug(f"Proactive hive: benchmark prover check failed: {e}")

            # Check hive task protocol for unassigned tasks
            pending_tasks = []
            try:
                from integrations.coding_agent.hive_task_protocol import get_dispatcher
                dispatcher = get_dispatcher()
                pending_tasks = dispatcher.get_pending_tasks()
                if pending_tasks:
                    logger.info(
                        f"Proactive hive: found {len(pending_tasks)} pending "
                        f"hive tasks for dispatch")
            except ImportError:
                logger.debug("Proactive hive: hive_task_protocol not available")
            except Exception as e:
                logger.debug(f"Proactive hive: task protocol check failed: {e}")

            # OBSERVE the backlog. Do NOT claim to dispatch it.
            #
            # This block used to import `get_blueprint` -- a Flask blueprint
            # factory, the wrong symbol entirely -- never call it, and then log
            # "auto-dispatching task to local hive session" once per task.
            # Nothing was dispatched by it, ever. The log asserted an action
            # that did not happen, which is worse than silence: it made the
            # queue look serviced while every task sat at `pending`, and it is
            # the same fabrication shape as the copilot two-executor problem.
            #
            # Dispatch has exactly ONE driver, and it is not here:
            # ResourceGovernor._proactive_check_tasks calls
            # HiveTaskDispatcher.dispatch_pending() on its own timer
            # (TASK_CHECK_INTERVAL, 600s +/-50%, so a 300s floor, re-armed on
            # every non-IDLE iteration). Calling dispatch_pending() from here as
            # well would make the daemon a SECOND scheduler for the same queue.
            # How responsive hive dispatch should be is a scheduling decision
            # about the hive, so it belongs to whoever owns that lane, not to a
            # log line that was pretending the problem was already solved.
            #
            # What this block is for now is telling the truth about the backlog,
            # which is what makes a stuck queue visible at all.
            if pending_tasks:
                oldest = ''
                try:
                    oldest = getattr(pending_tasks[0], 'description', '') or ''
                except Exception:
                    oldest = ''
                logger.info(
                    "Proactive hive: %d task(s) waiting in the dispatcher queue; "
                    "dispatch is driven by ResourceGovernor._proactive_check_tasks, "
                    "not by this daemon. Oldest: %s",
                    len(pending_tasks), oldest[:100] or '(no description)')

        # ── 2. Self-promotion on benchmark results ──
        try:
            from integrations.agent_engine.hive_benchmark_prover import get_prover
            prover = get_prover()
            history = prover.get_benchmark_history(limit=1)
            if history and isinstance(history, list):
                latest = history[0]
                score = latest.get('score', 0)
                benchmark = latest.get('benchmark', 'unknown')
                node_count = latest.get('node_count', 1)
                message = (
                    f"Hive benchmark result: {benchmark} — "
                    f"score={score:.2f} across {node_count} nodes"
                )

                # Post to all connected channels via signal bridge
                try:
                    from integrations.channels.hive_signal_bridge import get_signal_bridge
                    bridge = get_signal_bridge()
                    bridge.broadcast_signal({
                        'type': 'benchmark_result',
                        'benchmark': benchmark,
                        'score': score,
                        'node_count': node_count,
                        'message': message,
                    })
                    logger.info(f"Proactive hive: broadcast benchmark result to channels")
                except ImportError:
                    logger.debug("Proactive hive: hive_signal_bridge not available")
                except Exception as e:
                    logger.debug(f"Proactive hive: signal broadcast failed: {e}")

                # Emit EventBus event for LiquidUI dashboard
                try:
                    from core.platform.events import emit_event
                    emit_event('hive.benchmark.completed', {
                        'benchmark': benchmark,
                        'score': score,
                        'node_count': node_count,
                        'message': message,
                    })
                except ImportError:
                    pass
                except Exception as e:
                    logger.debug(f"Proactive hive: EventBus emit failed: {e}")
        except ImportError:
            pass
        except Exception as e:
            logger.debug(f"Proactive hive: self-promotion check failed: {e}")

        # ── 3. Compute optimizer integration ──
        try:
            from core.compute_optimizer import get_optimizer
            optimizer = get_optimizer()
            health = optimizer.get_health_score()

            # Derive load level from health score: <0.3 = high load, >0.7 = idle
            if health < 0.3:
                load_level = 'high'
            elif health > 0.7:
                load_level = 'idle'
            else:
                load_level = 'normal'

            if load_level == 'high':
                # System under load: lengthen tick interval
                new_interval = min(self._base_interval * 3, self._BACKOFF_MAX)
                if self._interval != new_interval:
                    self._interval = new_interval
                    logger.info(
                        f"Proactive hive: system under load, "
                        f"lengthened tick interval to {new_interval}s")
            elif load_level == 'idle':
                # System idle: shorten tick interval, accept more tasks
                new_interval = max(self._base_interval // 2, 10)
                if self._interval != new_interval:
                    self._interval = new_interval
                    logger.info(
                        f"Proactive hive: system idle, "
                        f"shortened tick interval to {new_interval}s")
            else:
                # Normal: restore base interval
                if self._interval != self._base_interval:
                    self._interval = self._base_interval
                    logger.debug(
                        f"Proactive hive: load normal, "
                        f"restored tick interval to {self._base_interval}s")
        except ImportError:
            pass  # compute_optimizer not available yet
        except Exception as e:
            logger.debug(f"Proactive hive: compute optimizer check failed: {e}")

        # ── Attribution: complete action with outcome summary ──
        if action_id:
            try:
                complete_action(action_id, outcome={
                    'status': 'ok',
                    'interval_seconds': self._interval,
                    'completed_at': time.time(),
                })
            except Exception:
                pass

    def _resume_state_once(self) -> None:
        """Rehydrate in-memory caches from existing save/restore on
        restart.  Generic resume — uses ONLY existing CRUDs.  No new
        schema, no new tables, no new persistence layer.  Idempotent:
        noop on second call.

        Three existing save/restore surfaces are warmed in order:

        1. ``SmartLedger`` (from ``agent_ledger`` package) — persists
           per-(user, goal) task-graph state to JSON at
           ``agent_data/ledger_<user>_<goal>.json``.  Restore happens via
           ``self._get_goal_ledger(goal)`` which already calls
           ``SmartLedger.load(ledger_path)`` (line 222).  Calling it
           here warms ``self._ledger_cache`` so the first dispatch
           inherits the full prior task graph instead of starting
           fresh.  Tasks already in COMPLETED stay completed; tasks in
           IN_PROGRESS resume from their saved checkpoint.

        2. ``task_ledger.TaskLedger`` (morphable agent) — per-user state
           machine slot keyed by ``(user_id, conversation_id)``.  Pure
           in-memory today, but rebuilding the slot at boot keeps
           thread coherence (next turn lands in the existing slot
           rather than spawning a parallel ledger).

        3. ``outreach_crm_tools.check_pending_followups_daemon()`` —
           CRM follow-up scheduler with state in DB rows.  One call
           flushes any sequences whose due-date elapsed while Nunba
           was down.

        What is NOT resumed here (rebuilt lazily on demand, by design):
        - AutoGen ``GroupChat.messages`` — rebuilt from the Message
          table when the next turn arrives.
        - Speculative dispatcher ``active`` map — per-request, no
          mid-flight resume needed (any in-flight request was already
          aborted by process exit).

        Called once per daemon-thread lifetime, after the boot grace
        period and before the first tick.
        """
        if getattr(self, '_resume_done', False):
            return
        self._resume_done = True

        try:
            from integrations.social.models import get_db, AgentGoal
            from integrations.social import task_ledger
        except Exception as e:
            logger.warning(
                "Agent daemon: resume_state_once skipped — required imports "
                "unavailable (%s)", e)
            return

        smart_ledgers_warmed = 0
        task_ledgers_warmed = 0
        try:
            db = get_db()
            try:
                # All active goals — each carries the user_id and goal_id
                # the existing SmartLedger save/restore is keyed by.
                goals = (
                    db.query(AgentGoal)
                      .filter(AgentGoal.status == 'active')
                      .all()
                )
                for goal in goals:
                    # 1. SmartLedger restore via the existing
                    # _get_goal_ledger() — internally calls
                    # SmartLedger.load() if the JSON file exists.
                    try:
                        ledger = self._get_goal_ledger(goal)
                        if ledger is not None:
                            smart_ledgers_warmed += 1
                    except Exception as inner:
                        logger.debug(
                            "resume_state_once: SmartLedger restore failed "
                            "for goal %s: %s", getattr(goal, 'id', '?'), inner)

                    # 2. TaskLedger morphable-agent slot rebuild.  Both
                    # user_id and created_by appear in the schema; prefer
                    # user_id when present.
                    user_id = (
                        getattr(goal, 'user_id', None)
                        or getattr(goal, 'created_by', None)
                    )
                    if not user_id:
                        continue
                    conv_id = (
                        str(goal.prompt_id) if getattr(goal, 'prompt_id', None)
                        else 'nunba'
                    )
                    try:
                        task_ledger.get_or_create(
                            user_id=str(user_id),
                            conversation_id=conv_id,
                        )
                        task_ledgers_warmed += 1
                    except Exception as inner:
                        logger.debug(
                            "resume_state_once: TaskLedger rebuild failed "
                            "for (%s,%s): %s", user_id, conv_id, inner)
            finally:
                db.close()
        except Exception as e:
            logger.warning(
                "Agent daemon: resume_state_once goal-scan failed: %s", e)

        followups_fired = 0
        try:
            from .outreach_crm_tools import check_pending_followups_daemon
            result = check_pending_followups_daemon()
            if isinstance(result, dict):
                # 'sent' is the key the producer writes: check_pending_followups_daemon's
                # only return is {'sent': sent, 'checked_at': ...}
                # (outreach_crm_tools.py:753), and its sibling consumer at :1740
                # already reads it.  'processed' is written nowhere, so the log
                # line below reported 0 flushed follow-ups even when some were.
                followups_fired = int(result.get('sent', 0))
        except Exception as e:
            logger.debug(
                "resume_state_once: pending-followup flush skipped: %s", e)

        logger.info(
            "Agent daemon: resume_state_once — warmed %d SmartLedger(s), "
            "%d TaskLedger slot(s), flushed %d pending follow-up(s)",
            smart_ledgers_warmed, task_ledgers_warmed, followups_fired)

    def _loop(self):
        # Boot grace period: let user chat have exclusive LLM access for 60s.
        # Without this, daemon goals consume all llama-server slots immediately
        # and user /chat requests timeout (the 2026-04-12 slot starvation bug).
        _boot_grace = int(os.environ.get('HEVOLVE_DAEMON_BOOT_DELAY', '300'))
        if _boot_grace > 0:
            logger.info(f"Agent daemon: boot grace period {_boot_grace}s — "
                        f"user chat gets priority. Set HEVOLVE_DAEMON_BOOT_DELAY=0 to disable.")
            self._wd_sleep(_boot_grace)

        # Rehydrate caches from existing CRUDs BEFORE the first tick so
        # the first dispatch sees the same in-memory state a long-running
        # process would have built up.  Single point of resume — covers
        # every conversation slot via task_ledger.get_or_create.
        self._resume_state_once()

        while self._running:
            # Exponential backoff: sleep longer on consecutive failures.
            # Uses sleep_with_heartbeat so the backoff can't age the
            # watchdog heartbeat past the frozen threshold — a 480s
            # backoff used to trigger a restart cascade because the
            # 300s threshold hit mid-sleep (2026-04-11 incident).
            if self._consecutive_failures > 0:
                backoff = min(
                    self._interval * (2 ** self._consecutive_failures),
                    self._BACKOFF_MAX)
                self._wd_sleep(backoff)
            else:
                self._wd_sleep(self._interval)
            if not self._running:
                break
            self._wd_heartbeat()

            # Proactive hive tick — exploration, self-promotion, compute
            # optimization.  RUN ASYNC: a stuck call inside the proactive
            # path (WorldModelBridge.record_interaction was the culprit
            # 2026-04-29 — daemon restarted 9 times by watchdog without
            # ever reaching _tick() because complete_action blocked) must
            # NOT block the goal-dispatch tick.  Fire-and-forget in a
            # daemon thread; watchdog heartbeat stays fresh because
            # _loop continues immediately to _tick.
            self._spawn_proactive_hive_tick_async()

            # Agentic HOME re-compose (the home composes itself live).  Same
            # fire-and-forget pattern + yield gate as the proactive tick: when
            # the user is actively at the box we yield the local LLM to them
            # (the shell's own client-side refresh keeps the home fresh from the
            # data endpoints meanwhile); when the box is idle the LLM composes a
            # contextual {hero, rows} and pushes it through the EXISTING
            # compose_home feed - so the home is alive whether the user is
            # present or away.  The kill-switch + rate-cap are enforced inside
            # agent_ui_update; this only PACES the producer.
            self._spawn_home_compose_async()

            # Thought-experiment lifecycle.  create_experiment stamps
            # voting_opens_at / voting_closes_at / evaluation_deadline on every
            # row and nothing ever read them back, so every experiment stayed
            # at 'proposed' forever: cast_vote refuses anything outside
            # ('discussing','voting') and auto_evolve gathers only
            # ('voting','evaluating'), so the loop had no votable candidates
            # and no dispatchable ones.  Cheap bounded DB work, so it runs
            # inline rather than in a thread — and deliberately OUTSIDE _tick,
            # which returns early when there are no active goals.  The
            # lifecycle must not depend on whether a goal happens to exist.
            self._advance_thought_experiments()

            try:
                self._tick()
                self._consecutive_failures = 0
            except Exception as e:
                self._consecutive_failures += 1
                import traceback
                logger.error(f"Agent daemon tick error (backoff={self._consecutive_failures}): "
                             f"{e}\n{traceback.format_exc()}")

    def _spawn_proactive_hive_tick_async(self) -> None:
        """Run _proactive_hive_tick in a daemon thread, never blocking _loop.

        If the prior iteration's thread is still alive (sub-call stuck on
        sync I/O), we SKIP this iteration rather than pile up threads.
        That makes the proactive cadence "best-effort" while keeping the
        main goal-dispatch tick on its 30s rhythm regardless.

        Watchdog heartbeat is owned by _loop, not the proactive thread —
        so a stuck sub-call no longer ages the daemon's heartbeat past
        the 300s frozen threshold.
        """
        prior = getattr(self, '_proactive_thread', None)
        if prior is not None and prior.is_alive():
            logger.warning(
                "proactive_hive_tick from prior iteration still running — "
                "skipping this cycle (likely a sub-call is blocked on I/O)")
            return

        def _runner():
            try:
                self._proactive_hive_tick()
            except Exception as e:
                logger.debug(f"Proactive hive tick error: {e}")

        t = threading.Thread(
            target=_runner, daemon=True, name='proactive_hive_tick')
        t.start()
        self._proactive_thread = t

    def _spawn_world_model_votes_async(self) -> None:
        """Let the world model vote on open thought experiments
        (ThoughtExperimentService.cast_world_model_votes) in a daemon thread,
        never blocking the goal-dispatch loop: each score is an HTTP call of
        seconds (two llama-server encodes on the slot chat shares; review of
        9ca2be81a).  Two of _spawn_home_compose_async's gates:
          1. yield - skip while should_yield_to_user(), and skip when the
             gate cannot answer (the slot is the user's until we know);
          2. single-flight - skip while the prior round is still running.
        The round itself is bounded (WORLD_MODEL_VOTES_PER_TICK) and
        contacts the world model only when there is something to score.
        Fully guarded: a voting fault never touches the daemon loop."""
        prior = getattr(self, '_world_model_vote_thread', None)
        if prior is not None and prior.is_alive():
            return
        try:
            from .dispatch import should_yield_to_user
            if should_yield_to_user():
                return
        except Exception as exc:
            logger.info("World-model votes skipped: yield gate unreadable: %s", exc)
            return

        def _runner():
            try:
                from integrations.social.models import db_session
                from integrations.social.thought_experiment_service import (
                    ThoughtExperimentService)
                with db_session() as db:
                    ThoughtExperimentService.cast_world_model_votes(db)
            except Exception as exc:
                logger.info("World-model vote round failed: %s", exc)

        t = threading.Thread(
            target=_runner, daemon=True, name='world_model_votes')
        t.start()
        self._world_model_vote_thread = t

    def _spawn_home_compose_async(self) -> None:
        """Compose + push the agentic home in a daemon thread when the box is
        idle, never blocking the goal-dispatch loop.

        Reuses the autonomous daemon (no new loop) + the existing compose_home
        feed (no new transport).  Three gates keep it cheap + polite:
          1. cadence  - at most once per HART_HOME_COMPOSE_INTERVAL_S (5 min);
          2. yield    - skip while the user is active (should_yield_to_user),
             so the LLM compose never steals the slot from a live chat; the
             shell's own client-side refresh keeps the home fresh meanwhile;
          3. single-flight - skip if the prior compose thread is still running.
        The kill-switch + per-agent rate cap are enforced authoritatively
        inside agent_ui_update (run_home_compose -> compose_home), so this
        method adds no new gate.  Fully guarded - a compose fault never touches
        the daemon loop."""
        now = time.time()
        if now < self._next_home_compose_at:
            return
        prior = getattr(self, '_home_compose_thread', None)
        if prior is not None and prior.is_alive():
            return
        # Yield to a live user: the home stays fresh client-side while busy;
        # the LLM compose is reserved for idle.  Reuse the ONE canonical gate.
        try:
            from .dispatch import should_yield_to_user
            if should_yield_to_user():
                return
        except Exception:
            pass
        # Schedule the next attempt now (even if this one fails) so a flapping
        # compose can't busy-loop the LLM.
        self._next_home_compose_at = now + max(60, self._home_compose_interval_s)

        def _runner():
            try:
                from integrations.agent_engine.liquid_ui_service import (
                    run_home_compose)
                run_home_compose(reason='idle_tick')
            except Exception as e:
                logger.debug(f"Home compose tick error: {e}")

        t = threading.Thread(
            target=_runner, daemon=True, name='home_compose')
        t.start()
        self._home_compose_thread = t

    def _spawn_federation_tick_async(self) -> None:
        """Run the federation epoch in a daemon thread, off the dispatch loop.

        Same shape as _spawn_home_compose_async above, single-flight guard
        included, because federation has exactly the failure mode that guard
        exists for.  get_federated_aggregator() is a singleton holding 7 locks,
        and tick() holds them across peer broadcast, embedding sync and
        resonance sync.

        Run inline, one stuck epoch stops _tick from returning.  2026-08-17:
        nine agent_daemon threads were all parked at `fed.tick()`, 10,023
        ledger tasks never dispatched, and the hive session stayed
        disconnected.  The try/except that wrapped the inline call did not
        help -- a hang is not an exception.

        agent_daemon.py:756-763 records the same failure from 2026-04-29
        (WorldModelBridge.record_interaction).  That fix moved the proactive
        tick off the loop; federation stayed inline and reproduced it.

        tick()'s return value only fed a log line, so nothing downstream needs
        it in-band.  The log still happens, from the worker thread.
        Covered by tests/unit/test_federation_tick_does_not_block_dispatch.py.
        """
        prior = getattr(self, '_federation_thread', None)
        if prior is not None and prior.is_alive():
            return

        def _runner():
            try:
                from .federated_aggregator import get_federated_aggregator
                fed = get_federated_aggregator()
                fed_result = fed.tick()
                if fed_result.get('aggregated'):
                    logger.info(
                        f"Federation: epoch={fed_result.get('epoch')}, "
                        f"convergence={fed_result.get('convergence', 0):.3f}")
            except Exception as e:
                # Swallowed so the next tick can retry, but never silently: at
                # DEBUG a loop failing every minute looked idle.
                logger.warning(f"Federation tick failed: {e}", exc_info=True)

        t = threading.Thread(
            target=_runner, daemon=True, name='federation_tick')
        t.start()
        self._federation_thread = t

    @staticmethod
    def _settle_metered_usage(db) -> None:
        """Credit pending MeteredAPIUsage rows (settle_metered_api_costs) and
        commit them on their own, so a settlement failure rolls back only
        itself and never the tick that follows."""
        try:
            from .revenue_aggregator import settle_metered_api_costs
            result = settle_metered_api_costs(db)
            db.commit()
            if result.get('settled_count'):
                logger.info(
                    "Metered settlement: %d row(s), %d Spark credited",
                    result['settled_count'], result['total_spark_awarded'])
        except Exception as e:
            db.rollback()
            logger.warning("Metered settlement failed (retried next cycle): %s", e)

    @staticmethod
    def _trends_tick() -> None:
        """Her desktop's daily trending-songs run (integrations.trends.
        daily_job, owner rulings U6 and A10d): a child process it starts and
        then only polls, so a tick costs one poll() at most -- no thread, no
        LLM.  On a central node it returns at once.  Its own failures never
        reach the tick."""
        try:
            from integrations.trends.daily_job import maybe_tick
            maybe_tick()
        except Exception as e:
            logger.warning("Trending-songs tick failed (retried next tick): %s", e)

    def _tick(self):
        """Find active goals, find idle agents, dispatch via /chat.

        GUARDRAILS enforced at every layer:
        - HiveCircuitBreaker.is_halted() → full stop
        - GuardrailEnforcer.before_dispatch() → per-prompt gate
        - Speculative dispatch when HEVOLVE_SPECULATIVE_ENABLED=true
        """
        self._tick_count += 1

        # GUARDRAIL: circuit breaker — deterministic stop
        try:
            from security.hive_guardrails import HiveCircuitBreaker
            if HiveCircuitBreaker.is_halted():
                return
        except ImportError:
            pass

        # Jobs tools left running settle through their ledger and tell their
        # person (#186); before the yield gate, so a person who is active
        # still hears that their song is ready.
        try:
            from hartos.lifecycle_hooks import settle_tool_jobs
            settle_tool_jobs()
        except ImportError as e:
            logger.debug("tool jobs not settled, lifecycle hooks not importable: %s", e)

        from integrations.social.models import get_db, AgentGoal, Product
        from integrations.coding_agent.idle_detection import IdleDetectionService
        from .goal_manager import GoalManager, CODING_GOAL_TYPES
        from .dispatch import (dispatch_goal, handed_to_hive,
                               should_yield_to_user, max_autonomous_concurrency)

        # Single canonical yield gate — user activity + system pressure.
        # See dispatch.should_yield_to_user() docstring for the contract.
        #
        # Starvation override: if the gate has been blocking for longer
        # than ``self._starvation_s`` (default 120 s under sustained
        # pressure → flywheel ticks every 2 min instead of stalling
        # indefinitely), force one tick so the GROWTH-flywheel seed
        # goals (Capital Distributor, Compute Recruiter, Open Source
        # Evangelist, App Marketplace Auto-Promoter, …) actually fire.
        _override_active = False
        if should_yield_to_user():
            from .dispatch import get_last_yield_reason
            _yreason = get_last_yield_reason()
            # monotonic: a wall-clock jump (#24) must not make _starved_for go
            # negative and perpetually yield -> flywheel stall (false-healthy #6)
            _starved_for = time.monotonic() - self._last_tick_completed_at
            if _starved_for < self._starvation_s:
                logger.debug(
                    "Agent daemon: yielding (reason=%s)", _yreason)
                return
            # The starvation override is for IDLE starvation (user away,
            # governor self-throttling), never for taking the machine from a
            # person: a user request in flight (foreground_request, the most
            # direct "serve me now"), or the ONE idle detector (the
            # ResourceGovernor; its Linux backend reads the compositor's
            # input-alive marker) saying the machine is not idle, suppresses
            # it.  Measured 2026-09-22 on the Samsung box: this override
            # force-ticked every 120 s on 'model_pressure' and put
            # llama-server at 207 percent CPU once a minute while the owner
            # was clicking around the desktop; press p50 122 ms against a
            # 25 ms budget, clock 1.3 GHz of 3.4, package 94 C.  With the
            # daemons paused for 120 s: 3.19 GHz, 84 C, press p50 12 ms.
            # That headroom belongs to the person.  The answer is read from
            # dispatch.gate_closed_for_the_person -- the same one the
            # between-steps yield reads (#129) -- so a turn admitted here is
            # never paused a moment later by the reason it was admitted under.
            from .dispatch import gate_closed_for_the_person
            if gate_closed_for_the_person():
                logger.debug(
                    "Agent daemon: a request is in flight or the governor says "
                    "the machine is not idle, yielding on '%s' (starvation "
                    "override suppressed)", _yreason)
                return
            _override_active = True
            logger.warning(
                "Agent daemon: STARVATION OVERRIDE — yield gate has blocked "
                "on '%s' for %.0fs (>%ds threshold); forcing one tick to "
                "drain queue.  Set HEVOLVE_AGENT_STARVATION_S to tune.",
                _yreason, _starved_for, self._starvation_s)
        # _throttle is consumed lower down for soft scaling decisions —
        # re-read after the hard yield gate so we still have a value.
        # Under starvation override we ignore the throttle multiplier on
        # ``max_concurrent`` (force-tick should drain a meaningful batch,
        # not the throttle-reduced floor of 1) but keep the soft signal
        # for downstream consumers that haven't opted into the override.
        try:
            from integrations.service_tools.model_lifecycle import (
                get_model_lifecycle_manager)
            _throttle = get_model_lifecycle_manager().get_system_pressure().get(
                'throttle_factor', 1.0)
        except Exception:
            _throttle = 1.0

        speculative_enabled = os.environ.get(
            'HEVOLVE_SPECULATIVE_ENABLED', 'false').lower() == 'true'

        # Spark an earlier release could not write is retried before this
        # tick's session opens: a goal waiting for held spark makes no new
        # release of its own (review of 25d31fc1d, item 5).
        try:
            from .budget_gate import retry_unreleased_reservations
            retry_unreleased_reservations()
        except ImportError as e:
            logger.debug("held spark not retried, budget gate not importable: %s", e)

        db = get_db()
        try:
            # Settlement pays operators for compute they served other people
            # (budget_gate.charge_remote_compute rows, and metered API cost
            # recovery).  It ran nowhere but a deploy script, so debits taken
            # on completed remote work were never credited.  Before the
            # no-goals stop on purpose: a node with nothing to dispatch still
            # owes the operators who served it.
            if self._tick_count % self._remediate_every == 0:
                self._settle_metered_usage(db)

            # Her trending-song list is made on her desktop whether or not
            # it has goals: before the no-goals stop on purpose, like
            # settlement.  Past the yield gate above, so it runs while she
            # is away from the computer.
            self._trends_tick()

            # A goal this daemon auto-paused for dispatch failures is re-tried
            # one per half hour while nothing is failing, BEFORE the no-goals
            # stop: an all-paused node (central 2026-10-25, every turn one
            # 400) must re-test its cause without a person at the dashboard.
            _resume_goals_paused_for_a_cleared_cause(db, cause_cleared=False)

            # Remediation goals the settlement gate paused because their
            # loophole was still there are judged again on the scan's tick,
            # also before the no-goals stop: an all-paused node must still
            # see a loophole go (review of 6047bcf19, finding 1).  The
            # health it read is handed to the seeding scan below.
            remediation_health = None
            if self._tick_count % self._remediate_every == 0:
                try:
                    from .goal_seeding import recheck_paused_remediations
                    remediation_health = recheck_paused_remediations(db)
                except Exception as e:
                    # Rolled back, or every later query in this tick fails
                    # on the failed transaction and the tick's reset empties
                    # _dispatch_backoff (review of 3bb05b2e8, M1: measured
                    # with "database is locked").
                    db.rollback()
                    logger.warning(f"Paused remediation re-check skipped: {e}")

            # DETERMINISTIC STOP: no goals = no action = system is inert
            # Skip CODING_GOAL_TYPES — coding_daemon handles those with
            # idle-agent detection + benchmark sync for backend routing.
            goals = db.query(AgentGoal).filter(
                AgentGoal.status == 'active',
                ~AgentGoal.goal_type.in_(CODING_GOAL_TYPES),
            ).all()
            if not goals:
                return

            # Use ``get_idle_agent_personas`` — agent-type users (Echo,
            # Quest, Contest Curator, …) eligible for goal dispatch.
            # Do NOT use ``get_idle_opted_in_agents`` here: that filter
            # is the human-consent privacy gate for distributed compute
            # sharing, not the agent-persona gate.  Mismatch silently
            # returned [] on installs where no human had opted in →
            # daemon stalled with seeded personas never dispatching
            # (root-cause logged 2026-05-01).
            idle_agents = IdleDetectionService.get_idle_agent_personas(db)
            if not idle_agents:
                return

            self._wd_heartbeat()

            # Assign excess idle agents as exception watchers
            try:
                from .exception_watcher import ExceptionWatcher
                watcher = ExceptionWatcher.get_instance()
                if len(idle_agents) > len(goals):
                    excess = idle_agents[len(goals):]
                    for agent in excess:
                        watcher.assign_watcher(str(agent['user_id']), agent['username'])
                if watcher.has_watchers():
                    watcher.process_exceptions(db)
            except Exception as e:
                logger.debug(f"Exception watcher: {e}")

            dispatched = 0
            used_agents = set()
            max_concurrent = int(os.environ.get('HEVOLVE_AGENT_MAX_CONCURRENT', '10'))
            # Under normal tick: scale concurrency by system pressure.
            # Under starvation override: drain a batch (up to the env
            # cap) instead of being further restricted to the throttled
            # floor of 1 — the whole point of the override is to make
            # the flywheel actually move on these ticks.
            if not _override_active:
                max_concurrent = max(1, int(max_concurrent * _throttle))
            # Headroom ceiling — applies even under starvation override so a
            # force-tick can't drain a wide batch that pegs every core + starves
            # the UI (2026-06-13).  Shared policy, see dispatch.py.
            max_concurrent = max_autonomous_concurrency(max_concurrent)

            # Minimum interval between dispatches for continuous goals.
            # Without this, a continuous goal (e.g. autoresearch coordinator)
            # gets re-dispatched every 30s tick even if the previous dispatch
            # is still running — causing repeated identical actions.
            _CONTINUOUS_COOLDOWN_S = 300  # 5 minutes

            # Split goals into two queues:
            #   - CREATE queue: goals without recipes (need LLM planning, 1 at a time)
            #   - REUSE pool: goals with recipes (cheap replay, round-robin)
            # Resolve the recipe path with the SAME deployment-aware resolver the
            # pipeline SAVES with (helper.PROMPTS_DIR) and the REUSE read uses
            # (cache_loaders) — get_recipe_prompts_dir.  Using get_prompts_dir()
            # here was correct ONLY in the frozen/bundled build (data dir); in
            # Docker/dev the pipeline saves to the code-relative /app|repo/prompts,
            # so this check looked in a DIFFERENT folder and misclassified every
            # reuse-able goal into the CREATE queue.  Single-source
            # dispatch.prompt_id_for_goal hash, not a duplicate md5 (DRY).
            from .dispatch import prompt_id_for_goal
            _create_queue = []
            _reuse_pool = []
            # A2A peer-reuse leg: ONE shared monotonic deadline caps the
            # whole peer sweep this tick (peer_leg_budget_s, default 10s),
            # so a large CREATE backlog can never stall the tick on
            # network I/O. Lazily armed on the first recipe-less goal.
            _peer_deadline = None
            for goal in goals:
                # Shared recipe-existence check (_flow_recipe_exists) — the
                # SAME signal the completion gate uses, so classifier and
                # gate can never drift apart.
                _pid = prompt_id_for_goal(str(goal.id))
                if _flow_recipe_exists(_pid):
                    _reuse_pool.append(goal)
                    continue
                # No LOCAL recipe: before falling into CREATE, ask the
                # hive over the A2A surface. A peer that already banked
                # this goal's recipe ships the bytes (pull -> local
                # REUSE), or executes it remotely as a fallback. All
                # failure modes degrade to CREATE exactly as before.
                if _peer_deadline is None:
                    try:
                        from integrations.google_a2a.peer_reuse import (
                            peer_leg_budget_s)
                        _peer_deadline = time.monotonic() + peer_leg_budget_s()
                    except Exception as e:
                        logger.debug(f"peer_reuse budget unavailable: {e}")
                        _peer_deadline = time.monotonic() + 10.0
                # PROACTIVE advert layer first: a peer already gossip-
                # announced that it banked this goal's recipe, so pull from
                # the advertised peer DIRECTLY (one bounded pull, skips the
                # O(peers) discovery sweep). Miss/stale -> reactive floor
                # below, UNCHANGED, still capped by the shared deadline.
                _peer = _consult_recipe_advert(goal, _pid)
                if _peer is None:
                    _peer = _try_peer_recipe_reuse(goal, _pid, _peer_deadline)
                if _peer == 'pulled':
                    _reuse_pool.append(goal)
                elif _peer == 'invoked':
                    # Work happened remotely this tick; outcome already
                    # recorded through the WorldModelBridge. Skip local
                    # dispatch for this goal until the next tick.
                    continue
                else:
                    _create_queue.append(goal)

            # REUSE goals round-robin (cheap, can cycle through many per tick)
            # CREATE goals sequential (1 at a time, rotated so each gets a turn)
            if _create_queue:
                _cr_offset = self._tick_count % len(_create_queue)
                _create_queue = _create_queue[_cr_offset:] + _create_queue[:_cr_offset]
            if _reuse_pool:
                _re_offset = self._tick_count % len(_reuse_pool)
                _reuse_pool = _reuse_pool[_re_offset:] + _reuse_pool[:_re_offset]

            # Prioritize: 1 CREATE first (if any), then fill remaining slots with REUSE
            goals = _create_queue[:1] + _reuse_pool + _create_queue[1:]

            logger.debug(f"Goal split: {len(_create_queue)} need CREATE, "
                         f"{len(_reuse_pool)} have recipes (REUSE)")

            for goal in goals:
                if dispatched >= len(idle_agents) or dispatched >= max_concurrent:
                    break

                cfg = goal.config_json or {}

                # IDLE-ONLY gate: goals flagged idle_only run ONLY while the
                # ResourceGovernor reports MODE_IDLE (see _idle_only_blocked).
                if _idle_only_blocked(cfg):
                    logger.debug(
                        f"Goal {goal.id}: idle_only and machine not idle, "
                        f"skipping")
                    continue

                # Skip continuous goals dispatched recently — let the previous
                # dispatch complete before re-dispatching.
                if cfg.get('continuous', False) and goal.last_dispatched_at:
                    elapsed = (datetime.utcnow() - goal.last_dispatched_at).total_seconds()
                    if elapsed < _CONTINUOUS_COOLDOWN_S:
                        logger.debug(
                            f"Continuous goal {goal.id} dispatched {elapsed:.0f}s ago "
                            f"(cooldown={_CONTINUOUS_COOLDOWN_S}s), skipping")
                        continue

                # PARALLEL DISPATCH is selected further down, next to the
                # speculative and direct styles, so all three share ONE
                # last_dispatched_at stamp, ONE spark snapshot and ONE
                # completion gate.
                #
                # It used to run HERE and `continue`, which skipped all three
                # — the exact defect (b) the speculative branch already had
                # (see the note there).  Measured on central 2026-09-03: the
                # three hive goals fanned out on every 30s tick while their
                # rows still read last_dispatched_at=2026-09-01 21:05, spark
                # frozen, and _settle_dispatched_goal never ran once — so the
                # flywheel looked idle for two days while it was in fact
                # dispatching continuously into a queue nothing could claim.

                # Find the next agent nobody has taken this tick.
                #
                # This used to walk `dispatched` as a CURSOR into idle_agents
                # while that same variable is also the dispatch COUNT the loop
                # compares against max_concurrent.  Stepping over an
                # already-taken agent therefore burned a concurrency slot, so
                # on central (max_concurrent == 1, the headroom ceiling) the
                # first taken agent ended the entire tick.
                #
                # Line-traced live 2026-09-03: the loop examined 2 of 5 goals,
                # dispatched none, and still logged "dispatched 1 goal(s)" --
                # the 1 was this cursor, not a dispatch.
                agent = next(
                    (c for c in idle_agents
                     if c['user_id'] not in used_agents),
                    None)
                if agent is None:
                    break  # No more available agents

                # Load product if marketing goal
                product_dict = None
                if goal.product_id:
                    product = db.query(Product).filter_by(id=goal.product_id).first()
                    if product:
                        product_dict = product.to_dict()

                # Build prompt using registered builder (guardrail: togetherness rewrite)
                prompt = GoalManager.build_prompt(goal.to_dict(), product_dict)
                if prompt is None:
                    # build_prompt returns None when EITHER:
                    #   (a) the registered builder declined the goal (e.g.,
                    #       robot goal on a non-robot host) — the builder
                    #       logs its own reason at INFO; OR
                    #   (b) hive_guardrails import failed in 'hard' mode —
                    #       build_prompt logs CRITICAL itself.
                    # In both cases the meaningful signal is upstream; this
                    # is just dispatch-loop bookkeeping.  DEBUG avoids the
                    # 28-per-8h chronic WARNING noise observed in production
                    # (seeded robot goals on hardware-less hosts) and the
                    # historical misattribution to "guardrails unavailable".
                    logger.debug(f"Goal {goal.id}: build_prompt returned None, skipping")
                    continue

                # BUDGET PRE-CHECK: read-only check before dispatch.
                # The actual atomic budget reservation happens inside dispatch_goal()
                # via pre_dispatch_budget_gate(). This is just a quick reject to
                # avoid wasting time on goals that are clearly over budget.
                try:
                    from .budget_gate import estimate_llm_cost_spark, _resolve_model_name
                    goal_key = str(goal.id)

                    # Read-only check: compare remaining budget vs estimated cost
                    # without reserving (no spark_spent increment).  The pause
                    # is decided on the spark spent on work: a reservation
                    # still held by running work (a speculative expert) comes
                    # back when that work ends, so a shortfall it alone causes
                    # waits a tick instead of pausing the goal, which needs a
                    # person to lift (review of 4bb3bbae0, finding 4).  Read
                    # as committed now, not off the row this tick loaded: an
                    # expert ending since then made that row read its
                    # given-back spark as spent (review of 8b32e97b6, F1).
                    from .budget_gate import goal_spark_now
                    budget = goal.spark_budget or 0
                    spark_now, spent = goal_spark_now(goal_key, goal.spark_spent)
                    estimated = estimate_llm_cost_spark(prompt, _resolve_model_name('gpt-4o'))
                    bg_allowed = (budget - spent) >= estimated
                    bg_reason = f'insufficient_budget ({budget - spent} < {estimated})' if not bg_allowed else ''
                    if bg_allowed and (budget - spark_now) < estimated:
                        logger.info(
                            f"Goal {goal_key}: waiting for spark held by "
                            f"running work before its next dispatch")
                        continue
                    if not bg_allowed:
                        # Pause at once: retrying a refused goal is wasteful.
                        #
                        # The mutation itself lives in budget_gate, which is
                        # also reached from pre_dispatch_budget_gate.  It used
                        # to be written out inline here, so a goal blocked by
                        # THAT path was logged and left 'active' forever, while
                        # one blocked here was paused: two behaviours for one
                        # decision.  The pause also now honours never_pause,
                        # which this inline copy ignored.
                        #
                        # A goal that stays active (never_pause, a refused
                        # pause) is refused once; later ticks still read its
                        # budget above and skip it quietly until it has spark.
                        with _module_lock:
                            refused_before = goal_key in _budget_blocked_goals
                        if not refused_before:
                            from .budget_gate import apply_budget_pause
                            if not apply_budget_pause(goal, bg_reason, db=db):
                                with _module_lock:
                                    _budget_blocked_goals.add(goal_key)
                        continue
                    else:
                        # Enough spark now (a top-up, or a resume with more
                        # budget): no longer refused.
                        with _module_lock:
                            _budget_blocked_goals.discard(goal_key)
                except ImportError:
                    pass

                # GUARDRAIL: full pre-dispatch gate
                try:
                    from security.hive_guardrails import GuardrailEnforcer
                    # Pass the goal's OWNER as the requester. The consent gate
                    # can only ask a human it can name: with no user_id it falls
                    # back to HEVOLVE_OWNER_USER_ID, which desktop sets from
                    # guest_identity but central/regional set NOWHERE — so a
                    # consent-flagged goal there was refused with 'dispatched
                    # without user context' and NO request filed: blocked with
                    # nobody ever asked, unrecoverable without an env var. The
                    # goal already carries owner_id, and dispatch_goal already
                    # passes it (dispatch.py:1089); this path just dropped it.
                    allowed, reason, prompt = GuardrailEnforcer.before_dispatch(
                        prompt, goal.to_dict(), user_id=goal.owner_id)
                    if not allowed:
                        logger.warning(f"Goal {goal.id} blocked by guardrail: {reason}")
                        continue
                except ImportError:
                    logger.warning("hive_guardrails not available — dispatch proceeds without guardrail pre-check")

                # Store prompt_id on goal for REUSE tracking — use the SINGLE
                # SOURCE hash (dispatch.prompt_id_for_goal), NOT a duplicate md5.
                # The CREATE/REUSE split above (and dispatch_goal + the steering
                # bridge) all locate the recipe via this same hash; a second copy
                # of the formula here would silently drift the day it changes,
                # breaking REUSE tracking + bridge GroupChat lookup.  The helper is
                # already numeric (adapter/chat handler reject non-integer ids).
                from .dispatch import prompt_id_for_goal
                prompt_id = prompt_id_for_goal(str(goal.id))
                if not goal.prompt_id or not str(goal.prompt_id).isdigit():
                    goal.prompt_id = prompt_id

                # BACKOFF: skip goals that have failed repeatedly
                goal_key = str(goal.id)
                with _module_lock:
                    backoff_info = _dispatch_backoff.get(goal_key)
                if backoff_info and time.time() < backoff_info.get('skip_until', 0):
                    logger.debug(
                        f"Skipping goal {goal_key}: backoff "
                        f"({backoff_info['failures']} failures, "
                        f"resume in {backoff_info['skip_until'] - time.time():.0f}s)")
                    continue

                # A goal whose stuck action is handed to the expert (#106d)
                # runs one plain turn on that model: no fan-out, no
                # speculation, judged by the settle below.  If the process
                # dies between the turn and that settle, the expert gets one
                # more turn on the next tick, never a false completion.
                _expert_cfg, _expert_gone = _escalation_model_config(db, goal)
                if _expert_gone:
                    continue
                _served_escalation = ((goal.config_json or {}).get('escalation')
                                      if _expert_cfg else None)

                # Reserve the agent only now that the goal has cleared every
                # gate.  Reserving it at selection time meant a goal skipped
                # afterwards -- above all by build_prompt returning None, which
                # every robot goal does on a host with no robot hardware, and
                # central has none -- permanently consumed an idle agent and
                # starved every goal behind it in the rotation.
                used_agents.add(agent['user_id'])

                goal.last_dispatched_at = datetime.utcnow()

                # Snapshot spark BEFORE the handoff so the completion gate can
                # ask "did THIS dispatch cost anything" instead of "has this
                # goal ever cost anything".  goal.spark_spent is a lifetime
                # counter on the row: goal a4734e50 carried spark_spent=101
                # from 2026-09-01 and therefore passed the gate on every
                # subsequent tick without doing any new work.  Written to
                # config_json (no schema change) and consumed by
                # _settle_dispatched_goal below.
                # dict(...) copies: a new dict is written whatever the
                # column type (see the note in _settle_dispatched_goal).
                # Spark still held from an earlier dispatch (its release
                # failed) is left out, as the gate leaves it out when it
                # settles.  Read as committed now, like the pre-check: off
                # the row this tick loaded, an expert that ended since made 2
                # spark of real work a noop (review of 8b32e97b6, F1).
                from .budget_gate import goal_spark_now
                _spark_now, _spark_on_work = goal_spark_now(
                    goal_key, goal.spark_spent)
                _cfg_pre = dict(goal.config_json or {})
                _cfg_pre['spark_at_dispatch'] = _spark_on_work
                goal.config_json = _cfg_pre

                # Committed before the turn runs.  This tick's session has
                # written by now (these stamps; the settle of the goal before
                # this one flushes), and on SQLite a flushed write holds the
                # one write lock until its transaction ends.  The turn runs in
                # this thread for minutes and writes through sessions of its
                # own (the person ask, the audit log); with the lock still
                # held each of those waited busy_timeout and failed.  Measured
                # on the owner's desktop 2026-11-07 09:31-09:56 IST: 17 asks
                # of goal e0f826dc 'NOT filed', 'database is locked'.
                db.commit()

                # Speculative dispatch if enabled and budget allows.
                #
                # NO `continue` HERE ANY MORE — that word was defect (b),
                # measured fleet-wide 2026-09-02 (Fetch-and-pull, central
                # 94c0fd94 + desktop d47f4205; same signature on .69): with
                # speculation enabled EVERY goal took this branch and skipped
                # the completion gate below, so no goal could ever reach
                # `completed`, accrue a noop count, or auto-pause. Central sat
                # at ~90 dispatches/45min with zero recipes, zero prompts,
                # zero completions. The gate (_settle_dispatched_goal) is
                # DB-backed and dispatch-style-independent, so the SAME gate,
                # noop counter and auto-pause now judge speculative handoffs.
                result = None
                handed_off = False

                # PARALLEL: the goal's ledger has independently-runnable
                # subtasks, so fan them out across the idle agents instead of
                # dispatching the goal prompt once.  Treated as a handoff:
                # truthy result, backoff cleared, and the completion gate below
                # still judges it.
                fan_out = ({'completed': 0, 'failed': 0, 'deferred': 0}
                           if _expert_cfg else self._try_parallel_dispatch(
                               goal, idle_agents, dispatched, max_concurrent))
                _ran = fan_out['completed'] + fan_out['failed']
                _held = fan_out['deferred']
                if _ran > 0:
                    dispatched += _ran + _held
                    with _module_lock:
                        _dispatch_backoff.pop(goal_key, None)
                    # A fan-out that ran is a success on this node too, and
                    # the same evidence that a dispatch-failure pause's cause
                    # has gone (review of 26b5f8177, finding 8).
                    _resume_goals_paused_for_a_cleared_cause(db, cause_cleared=True, succeeded=goal)
                    handed_off = True
                    result = 'parallel-handoff'
                elif _held > 0:
                    # Every subtask it fanned out is waiting (a person is
                    # using this computer, the local model is busy): nothing
                    # ran.  Not a handoff to settle and not a failure: the
                    # transient arm below holds it as it holds a paused turn,
                    # and the subtasks are PENDING again for a later tick.
                    # Handed off all the same, so the goal prompt is never
                    # also dispatched whole.
                    dispatched += _held
                    handed_off = True
                    logger.debug(f"Goal {goal_key}: {_held} parallel "
                                 f"subtask(s) held for later")
                elif speculative_enabled and not _expert_cfg:
                    _speculate = False
                    try:
                        from .speculative_dispatcher import get_speculative_dispatcher
                        dispatcher = get_speculative_dispatcher()
                        # Its budget check reads the spark as committed now,
                        # not as this tick loaded it.
                        _speculate = dispatcher.should_speculate(
                            str(agent['user_id']), prompt_id, prompt,
                            dict(goal.to_dict(), spark_spent=_spark_now))
                    except ImportError as e:
                        logger.debug("Goal %s: no speculative dispatcher: %s", goal_key, e)
                    except Exception as e:
                        # The goal is then dispatched the ordinary way below;
                        # a raise here used to end the tick, and the tick's
                        # handler clears every goal's backoff.
                        logger.warning(f"Goal {goal_key}: should_speculate "
                                       f"failed, dispatching directly: {e}")
                    if _speculate:
                        # A raise is this turn's failure, taken by the failure
                        # arm below like any other, not the end of the tick
                        # (which would also clear every goal's backoff, review
                        # of aeb5d4831).
                        try:
                            _spec = dispatcher.dispatch_speculative(
                                prompt, str(agent['user_id']), prompt_id,
                                goal.id, goal.goal_type)
                        except Exception as e:
                            _spec = {'error': f'{type(e).__name__}: {e}'}
                        dispatched += 1
                        handed_off = True
                        # The fast model's turn ran before dispatch_speculative
                        # returned: its reply is this turn's result, judged by
                        # dispatch_goal's own rule, so a failed one takes the
                        # failure arm below and a real one reaches the
                        # completion gate.  It used to be discarded for a
                        # 'speculative-handoff' sentinel, and on central
                        # 2026-10-17 18 goals whose every fast turn failed were
                        # completed on the expert's spark reservation
                        # (speculative_turn_result).
                        from .dispatch import speculative_turn_result
                        result = speculative_turn_result(goal_key, _spec)

                _to_hive = False
                if not handed_off:
                    result = dispatch_goal(
                        prompt, str(agent['user_id']), goal.id, goal.goal_type,
                        **({'model_config': _expert_cfg} if _expert_cfg else {}))
                    _to_hive = handed_to_hive(goal.id)
                    dispatched += 1
                    self._wd_heartbeat()

                # Track failures for exponential backoff.  A reply that SAYS the
                # action failed — the {"status":"error"} envelope the CREATE
                # prompt tells the agent to return, or a help pause — is a
                # failure too, not a success (_reply_failure, the rule the hive
                # worker and the parallel subtasks apply).  Counted as success
                # it cleared the backoff and, for a continuous goal, re-ran the
                # impossible action every 5 minutes for five months.
                _reply_why = _reply_failure(result) if result is not None else None
                if result is None or _reply_why:
                    # dispatch_goal returns None for TRANSIENT defers too (user
                    # actively chatting / Tier-2 breaker open / this goal's
                    # turn paused between steps for a person, #129), not just
                    # real failures.  Counting those toward the 5-strike
                    # AUTO-PAUSE below would pause a healthy goal just because
                    # the user was using the machine — the "goals stuck / 0
                    # progress" bug.  Reuse the SAME canonical checks
                    # dispatch_goal defers on (single source — never drifts)
                    # and skip without penalty: the goal stays active, the gate
                    # above re-admits it once they are idle, and a paused
                    # session resumes where it stopped.  An explicit error
                    # reply is never transient: the turn ran.
                    # A fan-out whose every subtask waited says so itself:
                    # their reasons were recorded on the threads that ran
                    # them, which this thread cannot read.
                    _transient = _held > 0
                    if result is None and not _transient:
                        try:
                            from .dispatch import is_transient_deferral
                            _transient = is_transient_deferral(goal_key)
                        except Exception:
                            _transient = False
                    if _transient:
                        logger.debug(
                            f"Goal {goal_key}: transient defer (user active / "
                            f"breaker open / paused for the person) — no "
                            f"backoff, no auto-pause")
                        continue
                    # Why the turn failed, when it ran, so a paused goal says
                    # what to fix (a 402 from the hosted LLM, say) instead of
                    # only counting failures.  An error reply carries its own.
                    if _reply_why:
                        _why = _reply_why
                    else:
                        try:
                            from .dispatch import dispatch_failure_reason
                            _why = dispatch_failure_reason(goal_key)
                        except Exception:
                            _why = None
                    with _module_lock:
                        info = _dispatch_backoff.get(goal_key, {'failures': 0})
                        info['failures'] = info.get('failures', 0) + 1
                        # Exponential backoff: 60s, 120s, 240s, 480s, max 900s (15 min)
                        delay = min(60 * (2 ** (info['failures'] - 1)), 900)
                        info['skip_until'] = time.time() + delay
                        _dispatch_backoff[goal_key] = info
                        failure_count = info['failures']
                    if failure_count >= 5:
                        # Auto-pause after 5 consecutive failures: the record,
                        # the strike count's end and the ask at the cap live
                        # in _auto_pause_for_dispatch_failures.
                        _auto_pause_for_dispatch_failures(
                            db, goal, goal_key, failure_count, _why)
                else:
                    # Success — clear backoff
                    with _module_lock:
                        _dispatch_backoff.pop(goal_key, None)
                    # ...and this success is the evidence that whatever paused
                    # other goals for dispatch failures has gone: release a
                    # few of them (bounded; each gets _RESUME_CAP tries per
                    # episode; this goal's own episode count is reset there).
                    _resume_goals_paused_for_a_cleared_cause(db, cause_cleared=True, succeeded=goal)

                    # COMPLETION: dispatch returning non-None means the chat was
                    # handed off, NOT that the agent actually did the work — the
                    # work runs async after dispatch_goal returns.  Auto-marking
                    # `completed` on dispatch produced the dashboard lie where
                    # ~280 goals showed 'Completed' with 0/N spark earned.
                    #
                    # Real completion gate — extracted to
                    # _settle_dispatched_goal so it is testable without
                    # driving the 500-line _tick, and so no dispatch style can
                    # skip it again (defect (b) was a `continue` doing exactly
                    # that).
                    _settle_dispatched_goal(db, goal, goal_key,
                                            served_escalation=_served_escalation,
                                            handed_to_hive=_to_hive,
                                            reply=None if _ran > 0 else result)
            # ── HITL: notify owners of APPROVAL_REQUIRED tasks ──
            try:
                for goal in goals:
                    if goal.goal_type != 'thought_experiment':
                        continue
                    ledger = self._get_goal_ledger(goal)
                    if not ledger:
                        continue
                    ledger_tasks = _get_blocked_hitl_tasks(ledger, goal.id)
                    for task in ledger_tasks:
                        _send_hitl_notification(db, goal, task)
            except Exception as e:
                logger.debug(f"HITL notification check: {e}")

            if dispatched > 0:
                logger.info(f"Agent daemon: dispatched {dispatched} goal(s) to idle agents")

            # Mark this tick as completed (passed the yield gate AND
            # queried goals/agents).  Drives the starvation override in
            # _tick() so persistent yield doesn't stall the queue.  We
            # update this on EVERY tick that gets past the yield gate
            # — even ticks that dispatched 0 — because reaching this
            # point means the gate let work through; the absence of
            # dispatches is a different signal (no idle agents, no
            # active goals, all goals in cooldown) and is unrelated to
            # the user-pressure stall the override is guarding against.
            self._last_tick_completed_at = time.monotonic()

            # Content gen monitor: check stuck games every 5 ticks (~2.5 min)
            if self._tick_count % 5 == 0:
                try:
                    from .content_gen_tracker import ContentGenTracker
                    stuck = ContentGenTracker.get_stuck_games(db)
                    for game in stuck:
                        game_id = game.get('game_id', '')
                        result = ContentGenTracker.attempt_unblock(db, game_id)
                        if result.get('success'):
                            logger.info(
                                f"Content gen unblocked {game_id}: "
                                f"{result.get('action_taken')}")
                        # Record progress snapshot for delta tracking
                        ContentGenTracker.record_progress_snapshot(db, game_id)
                except Exception as e:
                    logger.debug(f"Content gen monitor: {e}")

                # Flow-recipe reconciler (#85): recover flow recipes for goals
                # whose actions all completed (each {pid}_{flow}_{i}.json saved)
                # but whose flow-level recipe was never written because the
                # local model never emitted the final status:done — so the
                # CREATE/REUSE split keeps re-CREATEing them forever. Pure
                # on-disk assembly, never fabricates a partial flow; flips
                # genuinely-complete orphans from CREATE-churn to REUSE.
                try:
                    from core.flow_recipe_reconcile import (
                        reconcile_orphaned_flow_recipes)
                    rec = reconcile_orphaned_flow_recipes()
                    if rec:
                        logger.info(
                            f"Flow-recipe reconciler: recovered {len(rec)} "
                            f"orphaned flow recipe(s) -> REUSE: {rec}")
                except Exception as e:
                    logger.debug(f"Flow-recipe reconciler: {e}")

                # Outreach follow-up checker: send due follow-ups every 5 ticks
                try:
                    from .outreach_crm_tools import check_pending_followups_daemon
                    followup_result = check_pending_followups_daemon()
                    sent = followup_result.get('sent', 0)
                    if sent > 0:
                        logger.info(f"Outreach follow-ups: sent {sent} follow-up email(s)")
                except ImportError:
                    pass  # outreach_crm_tools not available
                except Exception as e:
                    logger.debug(f"Outreach follow-up check: {e}")

                # Journey engine tick: stage transitions, A/B analysis, channel routing
                try:
                    from .journey_engine import journey_daemon_tick
                    journey_result = journey_daemon_tick()
                    if journey_result.get('transitions', 0) > 0 or journey_result.get('actions', 0) > 0:
                        logger.info(f"Journey engine: {journey_result.get('transitions', 0)} transitions, "
                                    f"{journey_result.get('actions', 0)} actions")
                except ImportError:
                    pass  # journey_engine not available
                except Exception as e:
                    logger.debug(f"Journey engine tick: {e}")

            # Periodic auto-remediation: scan loopholes every Nth tick
            if self._tick_count % self._remediate_every == 0:
                try:
                    from .goal_seeding import auto_remediate_loopholes
                    rem_count = auto_remediate_loopholes(
                        db, health=remediation_health)
                    if rem_count > 0:
                        logger.info(f"Auto-remediation: created {rem_count} goal(s)")
                except Exception as e:
                    logger.debug(f"Auto-remediation check failed: {e}")

                # Intelligence milestone: auto-file patent when threshold reached
                try:
                    from .ip_service import IPService
                    milestone = IPService.check_intelligence_milestone(db)
                    if milestone.get('triggered', False):
                        from integrations.social.models import AgentGoal
                        active_filing = db.query(AgentGoal).filter(
                            AgentGoal.status == 'active',
                            AgentGoal.goal_type == 'ip_protection',
                        ).all()
                        has_filing = any(
                            (g.config_json or {}).get('mode') == 'file'
                            for g in active_filing
                        )
                        if not has_filing:
                            from .goal_manager import GoalManager
                            GoalManager.create_goal(
                                db,
                                goal_type='ip_protection',
                                title='Auto-File Provisional Patent: Critical Intelligence Reached',
                                description=(
                                    f'Intelligence milestone triggered: '
                                    f'{milestone["consecutive_verified"]} consecutive verified days, '
                                    f'moat catch-up: {milestone["moat_catch_up"]}. '
                                    f'Use draft_patent_claims then draft_provisional_patent.'
                                ),
                                config={'mode': 'file', 'auto_triggered': True,
                                        'milestone': milestone},
                                spark_budget=500,
                                created_by='intelligence_milestone',
                            )
                            logger.info("Intelligence milestone reached — auto-patent goal created")
                except Exception as e:
                    logger.debug(f"Intelligence milestone check: {e}")

                # Self-healing: create fix goals for recurring exceptions
                try:
                    from .self_healing_dispatcher import SelfHealingDispatcher
                    healer = SelfHealingDispatcher.get_instance()
                    fix_count = healer.check_and_dispatch(db)
                    if fix_count > 0:
                        logger.info(f"Self-healing: created {fix_count} fix goal(s)")
                except Exception as e:
                    logger.debug(f"Self-healing check: {e}")

            # Revenue → trading funding: every 5th remediation cycle
            if self._tick_count % (self._remediate_every * 5) == 0:
                try:
                    from .revenue_aggregator import get_revenue_aggregator
                    rev = get_revenue_aggregator()
                    fund_result = rev.check_and_fund_trading(db)
                    if fund_result.get('funded'):
                        logger.info(
                            f"Revenue aggregator: funded trading with "
                            f"{fund_result['amount']} Spark")
                except Exception as e:
                    logger.debug(f"Revenue funding check: {e}")

            # Baseline intelligence check + recipe self-optimizer (Gate 4, #88).
            # The measure half already ran here (validate_against_baseline) but
            # only re-snapshotted on a regression — it never ACTED.  Close the
            # loop: on a corroborated regression, retire the recipe so the
            # existing CREATE/REUSE split re-CREATEs it (with experience hints);
            # then accept the re-CREATE or roll back to the proven-better one.
            if self._tick_count % (self._remediate_every * 2) == 0:
                try:
                    from .agent_baseline_service import (
                        AgentBaselineService, capture_baseline_async)
                    from integrations.social.models import AgentGoal
                    from core import flow_recipe_optimizer as _opt
                    _optimizer_on = os.environ.get(
                        'HEVOLVE_RECIPE_OPTIMIZER', '1') not in ('0', 'false', 'no')
                    active_goals = db.query(AgentGoal).filter(
                        AgentGoal.status.in_(['active', 'completed'])).all()
                    checked = set()
                    for goal in active_goals:
                        _flow = goal.flow_id or 0
                        _pid = str(goal.prompt_id) if goal.prompt_id else ''
                        key = f'{_pid}_{_flow}'
                        if key in checked or not _pid:
                            continue
                        checked.add(key)

                        def _latest_reward():
                            try:
                                snap = AgentBaselineService.get_latest_snapshot(
                                    _pid, _flow) or {}
                                return float((snap.get('lightning_metrics') or {}
                                             ).get('avg_reward') or 0.0)
                            except Exception:
                                return 0.0

                        # ── Resolve any in-flight re-optimization first ──
                        if _optimizer_on and _opt.has_pending_optimization(_pid, _flow):
                            if _opt.recipe_exists(_pid, _flow):  # daemon has re-CREATEd it
                                if _latest_reward() >= (_opt.archived_reward(_pid, _flow) or 0.0):
                                    _opt.accept_reoptimization(_pid, _flow)
                                    logger.info(f"Recipe optimizer: accepted re-optimized {key}")
                                else:
                                    _opt.rollback_recipe(_pid, _flow)
                                    logger.warning(f"Recipe optimizer: rolled back {key} "
                                                   f"(re-CREATE regressed vs retired recipe)")
                            continue  # never stack a new archive while one is pending

                        # ── Measure -> (corroborated) ACT ──
                        result = AgentBaselineService.validate_against_baseline(_pid, _flow)
                        if result and not result.get('passed', True):
                            capture_baseline_async(
                                prompt_id=_pid, flow_id=_flow,
                                trigger='intelligence_change')
                            logger.info(
                                f"Intelligence change detected for {key}: "
                                f"{result.get('regressions', [])}")
                            # Retire ONLY on a second, independent signal (declining
                            # reward trend) + an active goal that will re-dispatch.
                            _trend = AgentBaselineService.compute_trend(_pid, _flow)
                            if (_optimizer_on and goal.status == 'active'
                                    and _trend.get('trend') == 'declining'
                                    and _trend.get('snapshot_count', 0) >= 2):
                                if _opt.archive_recipe_for_reoptimization(
                                        _pid, _flow, _latest_reward()):
                                    logger.info(f"Recipe optimizer: retired underperforming "
                                                f"{key} for re-CREATE (reward-declining + regressed)")
                except Exception as e:
                    logger.debug(f"Baseline intelligence + optimizer check: {e}")

            self._wd_heartbeat()

            # Federation: aggregate learning deltas across peers every 2nd tick.
            # Runs off-thread — see _spawn_federation_tick_async for why.
            if self._tick_count % 2 == 0:
                self._spawn_federation_tick_async()
                self._wd_heartbeat()

            # Monthly API quota reset
            if self._tick_count == 1 or self._tick_count % (self._remediate_every * 10) == 0:
                try:
                    from .commercial_api import CommercialAPIService
                    reset_count = CommercialAPIService.reset_monthly_quotas(db)
                    if reset_count > 0:
                        logger.info(f"Reset monthly API quotas for {reset_count} keys")
                except Exception:
                    pass

            # Marketplace payment reconciliation: retry failed Spark transfers.
            # Rows with status='pending' older than 15 minutes are re-attempted
            # through the canonical ResonanceService gateway. Prior to this
            # hook, a failed Spark transfer during install_app() was silently
            # dropped with no retry path — creators lost revenue on
            # transient DB errors.
            if self._tick_count % self._remediate_every == 0:
                try:
                    from .app_marketplace import get_marketplace
                    mp = get_marketplace()
                    counters = mp.reconcile_pending_payments()
                    if counters.get('retried', 0) > 0 or counters.get('failed', 0) > 0:
                        logger.info(
                            f"Marketplace reconcile: "
                            f"retried={counters.get('retried', 0)}, "
                            f"settled={counters.get('settled', 0)}, "
                            f"failed={counters.get('failed', 0)}")
                except ImportError:
                    pass
                except Exception as e:
                    logger.debug(f"Marketplace reconcile failed: {e}")

            # CLEANUP: prune stale entries from module-level dicts every 100 ticks
            if self._tick_count % 100 == 0:
                active_goal_ids = {str(g.id) for g in goals}
                with _module_lock:
                    stale_backoff = [k for k in _dispatch_backoff if k not in active_goal_ids]
                    for k in stale_backoff:
                        del _dispatch_backoff[k]
                    stale_budget = _budget_blocked_goals - active_goal_ids
                    _budget_blocked_goals.difference_update(stale_budget)
                    # _hitl_notified: keep entries to avoid re-notifying on restart,
                    # but cap size to prevent unbounded growth
                    if len(_hitl_notified) > 10000:
                        _hitl_notified.clear()
                if stale_backoff or stale_budget:
                    logger.debug(f"Pruned {len(stale_backoff)} backoff + {len(stale_budget)} budget-blocked stale entries")
                # Evict completed/archived goals from ledger cache
                stale_cache = [k for k in self._ledger_cache if k[1] not in active_goal_ids]
                for k in stale_cache:
                    del self._ledger_cache[k]

            db.commit()

            # INSTRUCTION QUEUE: drain queued instructions on idle ticks
            # When agents are idle and goals are dispatched, check if any
            # user has pending queued instructions that can be batch-executed
            if dispatched < len(idle_agents):
                try:
                    from .instruction_queue import get_all_pending
                    from .dispatch import drain_instruction_queue
                    pending = get_all_pending()
                    for uid in list(pending.keys())[:3]:  # Max 3 users per tick
                        drain_instruction_queue(uid)
                except Exception as eq:
                    logger.debug(f"Instruction queue drain: {eq}")

        except Exception as e:
            db.rollback()
            # Clear module-level dicts to stay in sync with rolled-back DB state.
            # Without this, goals marked as budget-blocked or backed-off in memory
            # would be skipped even though their DB status was rolled back.
            with _module_lock:
                _budget_blocked_goals.clear()
                _dispatch_backoff.clear()
            logger.warning(f"Agent daemon tick error (state reset): {e}")
        finally:
            db.close()


# Module-level singleton
agent_daemon = AgentDaemon()
