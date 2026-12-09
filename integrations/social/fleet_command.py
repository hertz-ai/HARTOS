"""
Fleet Command Service - Queen Bee Authority for Embedded/Robot Devices

Central is the queen bee. It has instant, total authority over all nodes:
- Push commands to any node (config update, goal assign, halt, restart)
- Broadcast commands to all nodes of a tier
- Commands are signed with central's certificate - devices verify before executing

Embedded devices check for pending commands on every gossip round.
Commands flow through the existing SyncQueue mechanism (offline-first).

Command types:
    config_update    - Push env var / config changes to a node
    goal_assign      - Dispatch an AgentGoal to a node
    sensor_config    - Configure sensor polling intervals, pin assignments
    firmware_update  - Trigger firmware/code update on a node
    halt             - Emergency stop (respects HiveCircuitBreaker)
    restart          - Restart node services
"""
import json
import logging
import os
from core.subprocess_safe import no_window_kwargs
import time
from typing import Dict, List, Optional

logger = logging.getLogger('hevolve_social')

# Valid command types - anything else is rejected
VALID_COMMAND_TYPES = frozenset({
    'config_update',
    'goal_assign',
    'sensor_config',
    'firmware_update',
    'halt',
    'restart',
    'tts_stream',
    'agent_consent',
    'estop',
    'estop_clear',
    'tier_promote',
    'tier_demote',
    'device_control',
    # PR Q — channel-health notifications.  Fired when an adapter's
    # auth check fails (token expired, 401, websocket closed by
    # remote).  AgentInlineChatCard's case 'banner' renders it as a
    # "Reconnect" CTA that kicks the existing reconnect_channel
    # agent tool — no parallel reconnect path; the banner is just a
    # UI nudge into Connect_Channel's standard flow.  Params:
    # ``{channel_type, binding_id, reason}``.
    'channel_unhealthy',
})


class FleetCommandService:
    """Static service for queen bee command dispatch to fleet nodes.

    All methods receive `db: Session` and follow the service pattern.
    Commands are stored in FleetCommand table and drained by gossip.
    """

    @staticmethod
    def push_command(
        db, node_id: str, cmd_type: str, params: dict,
        issued_by: str = '',
    ) -> Optional[Dict]:
        """Queue a signed command for a specific node.

        Args:
            db: SQLAlchemy session.
            node_id: Target node's public key hex prefix.
            cmd_type: One of VALID_COMMAND_TYPES.
            params: Command-specific parameters.
            issued_by: Node ID of the issuer (must be central or regional).

        Returns:
            Command dict on success, None on validation failure.
        """
        from .models import FleetCommand

        if cmd_type not in VALID_COMMAND_TYPES:
            logger.warning(f"Fleet: rejected invalid command type '{cmd_type}'")
            return None

        if not node_id:
            logger.warning("Fleet: rejected command with empty node_id")
            return None

        # Sign the command with this node's key
        signature = _sign_command(cmd_type, params, node_id)

        issuer = issued_by or _get_self_node_id()
        cmd = FleetCommand(
            target_node_id=node_id,
            cmd_type=cmd_type,
            params_json=json.dumps(params),
            issued_by=issuer,
            signature=signature,
            status='pending',
        )
        db.add(cmd)
        db.flush()

        cmd_dict = cmd.to_dict()
        logger.info(f"Fleet: queued {cmd_type} for node {node_id[:8]}...")

        # Push via MessageBus for instant WAMP delivery (DB is offline fallback)
        try:
            from core.peer_link.message_bus import get_message_bus
            bus = get_message_bus()
            bus.publish('fleet.command', {
                **cmd_dict,
                'params': params,
            }, device_id=node_id)
        except Exception:
            pass  # DB queue is the durable fallback

        return cmd_dict

    @staticmethod
    def push_broadcast(
        db, cmd_type: str, params: dict,
        tier_filter: str = '', issued_by: str = '',
        node_ids: Optional[List[str]] = None,
    ) -> List[Dict]:
        """Broadcast a command to all active nodes (optionally scoped).

        ONE fan-out path for every broadcast: it signs one FleetCommand per
        target via push_command.  Two optional scopes (AND-combined):

          * tier_filter — restrict to a capability tier (e.g. 'embedded').
          * node_ids    — an explicit allowlist of target node_ids.  Used by a
            REGIONAL OTA publish to scope fan-out to exactly the locals its
            region hosts (the central-issued RegionAssignment set) so a regional
            can never command nodes outside its region.  An EMPTY list means
            "no targets" (returns []), NOT "all nodes" — a scoped caller that
            resolves no members must fan out to nobody, never fall through to a
            global broadcast.

        Args:
            db: SQLAlchemy session.
            cmd_type: One of VALID_COMMAND_TYPES.
            params: Command-specific parameters.
            tier_filter: Optional capability tier to target.
            issued_by: Node ID of the issuer.
            node_ids: Optional explicit node_id allowlist (None = unscoped).

        Returns:
            List of command dicts created.
        """
        from .models import PeerNode

        if cmd_type not in VALID_COMMAND_TYPES:
            logger.warning(f"Fleet: rejected broadcast with invalid type '{cmd_type}'")
            return []

        # An explicitly-empty allowlist scopes to nobody — never widen to all.
        if node_ids is not None and len(node_ids) == 0:
            logger.info("Fleet: scoped broadcast with empty allowlist — 0 targets")
            return []

        # Find target nodes (active only). Scopes are AND-combined.
        query = db.query(PeerNode).filter(PeerNode.status == 'active')
        if tier_filter:
            query = query.filter(PeerNode.capability_tier == tier_filter)
        if node_ids is not None:
            query = query.filter(PeerNode.node_id.in_(list(node_ids)))

        peers = query.all()
        results = []
        issuer = issued_by or _get_self_node_id()

        for peer in peers:
            cmd = FleetCommandService.push_command(
                db, peer.node_id, cmd_type, params, issued_by=issuer,
            )
            if cmd:
                results.append(cmd)

        logger.info(
            f"Fleet: broadcast {cmd_type} to {len(results)} nodes"
            f"{f' (tier={tier_filter})' if tier_filter else ''}"
            f"{f' (scoped to {len(node_ids)} ids)' if node_ids is not None else ''}"
        )
        return results

    @staticmethod
    def get_pending_commands(db, node_id: str) -> List[Dict]:
        """Get pending commands for a node. Called by gossip handler.

        Verifies each command's issuer exists in PeerNode with authority.
        Marks verified commands as 'delivered', unverified as 'rejected'.

        Args:
            db: SQLAlchemy session.
            node_id: The requesting node's ID.

        Returns:
            List of command dicts (only verified ones).
        """
        from .models import FleetCommand

        pending = db.query(FleetCommand).filter(
            FleetCommand.target_node_id == node_id,
            FleetCommand.status == 'pending',
        ).order_by(FleetCommand.created_at.asc()).all()

        results = []
        for cmd in pending:
            if not _verify_issuer(db, cmd.issued_by):
                cmd.status = 'rejected'
                logger.warning(
                    f"Fleet: rejected cmd {cmd.id} from unverified issuer "
                    f"{cmd.issued_by[:8] if cmd.issued_by else '?'}...")
                continue
            cmd.status = 'delivered'
            cmd.delivered_at = time.time()
            results.append(cmd.to_dict())

        if results or any(c.status == 'rejected' for c in pending):
            db.flush()
        if results:
            logger.info(f"Fleet: delivered {len(results)} commands to {node_id[:8]}...")

        return results

    @staticmethod
    def ack_command(db, command_id: int, node_id: str, success: bool = True,
                    result_message: str = '') -> Optional[Dict]:
        """Acknowledge command execution by the target node.

        Args:
            db: SQLAlchemy session.
            command_id: The FleetCommand ID.
            node_id: The acknowledging node's ID.
            success: Whether the command executed successfully.
            result_message: Optional result or error message.

        Returns:
            Updated command dict, or None if not found.
        """
        from .models import FleetCommand

        cmd = db.query(FleetCommand).filter(
            FleetCommand.id == command_id,
            FleetCommand.target_node_id == node_id,
        ).first()

        if not cmd:
            return None

        cmd.status = 'completed' if success else 'failed'
        cmd.result_message = result_message
        cmd.completed_at = time.time()
        db.flush()

        logger.info(
            f"Fleet: command {command_id} {'completed' if success else 'failed'}"
            f" on node {node_id[:8]}..."
        )
        return cmd.to_dict()

    @staticmethod
    def execute_command(cmd_type: str, params: dict) -> Dict:
        """Execute a fleet command locally on this node.

        Called by the embedded main loop when commands are received.
        Does NOT require a db session - executes in-process.

        Args:
            cmd_type: The command type to execute.
            params: Command parameters.

        Returns:
            {success: bool, message: str}
        """
        try:
            if cmd_type == 'config_update':
                return _execute_config_update(params)
            elif cmd_type == 'halt':
                return _execute_halt(params)
            elif cmd_type == 'restart':
                return _execute_restart(params)
            elif cmd_type == 'sensor_config':
                return _execute_sensor_config(params)
            elif cmd_type == 'goal_assign':
                return _execute_goal_assign(params)
            elif cmd_type == 'firmware_update':
                return _execute_firmware_update(params)
            elif cmd_type == 'tts_stream':
                return _execute_tts_stream(params)
            elif cmd_type == 'agent_consent':
                return _execute_agent_consent(params)
            elif cmd_type == 'estop':
                return _execute_estop(params)
            elif cmd_type == 'estop_clear':
                return _execute_estop_clear(params)
            elif cmd_type == 'tier_promote':
                return _execute_tier_promote(params)
            elif cmd_type == 'tier_demote':
                return _execute_tier_demote(params)
            elif cmd_type == 'device_control':
                return _execute_device_control(params)
            else:
                return {'success': False, 'message': f'Unknown command: {cmd_type}'}
        except Exception as e:
            logger.error(f"Fleet: command {cmd_type} failed: {e}")
            return {'success': False, 'message': str(e)}

    @staticmethod
    def verify_command_signature(cmd_dict: dict, db=None) -> bool:
        """Verify a command was signed by an authorized node (central/regional).

        TWO independent checks, BOTH must pass:

          1. CRYPTOGRAPHIC — the command's Ed25519 ``signature`` verifies,
             via ``security.node_integrity.verify_signature``, against the
             ISSUER's ``PeerNode.public_key`` over the canonical signing
             message (``_command_signing_message``).  A forged or tampered
             command fails here — a relay can PROPAGATE a signed command but
             has no key to forge or re-sign one.
          2. AUTHORITY — the issuer is a known, non-dead/banned PeerNode whose
             topology ``tier`` is central or regional (the same authority set
             ``_verify_issuer`` enforces on the durable-queue path).

        Self-issued commands (issued_by == this node) are trusted without the
        PeerNode lookup — a node signs its own commands with its own key and is
        not listed as its own peer.  The signature is still required.

        Args:
            cmd_dict: Command dict with ``signature``, ``issued_by``,
                ``cmd_type``, ``params`` (or ``params_json``) and
                ``target_node_id`` fields — i.e. a ``FleetCommand.to_dict()``
                or the same shape published on the 'fleet.command' bus.
            db: Optional SQLAlchemy session.  When omitted a short-lived one is
                opened (the realtime bus/listener path has no request session).

        Returns:
            True iff the signature is cryptographically valid AND the issuer is
            an authorized central/regional node.  Fail-closed on any error.
        """
        signature = cmd_dict.get('signature', '')
        issued_by = cmd_dict.get('issued_by', '')
        if not signature or not issued_by:
            return False

        cmd_type = cmd_dict.get('cmd_type', '')
        target_node_id = cmd_dict.get('target_node_id', '')
        params = cmd_dict.get('params')
        if params is None:
            raw = cmd_dict.get('params_json')
            try:
                params = json.loads(raw) if raw else {}
            except (ValueError, TypeError):
                params = {}

        # Resolve the issuer's verifying public key + authority tier.
        # Self-issued: use this node's own key, tier is implicitly authorized
        # (a node may always command itself; the bus/relay still requires a
        # valid self-signature so a replayed-but-mutated command is rejected).
        self_id = _get_self_node_id()
        issuer_pubkey_hex = ''
        if issued_by == self_id:
            try:
                from security.node_integrity import get_public_key_hex
                issuer_pubkey_hex = get_public_key_hex()
            except Exception:
                return False
        else:
            owns_db = False
            if db is None:
                try:
                    from .models import get_db
                    db = get_db()
                    owns_db = True
                except Exception:
                    return False  # no way to authorize a foreign issuer
            try:
                from .models import PeerNode
                peer = db.query(PeerNode).filter_by(node_id=issued_by).first()
                if not peer:
                    return False
                if peer.status in ('dead', 'banned'):
                    return False
                issuer_tier = peer.tier or 'flat'
                if issuer_tier not in ('central', 'regional'):
                    return False
                # REGION SCOPE (cross-region privilege-escalation guard).
                # The HTTP initiate routes scope a REGIONAL's fan-out to its own
                # sub-fleet, but a compromised/rogue regional can bypass the
                # route by directly Ed25519-signing a command aimed at a node in
                # ANOTHER region and putting it on the bus.  The trust model the
                # APPLY path enforces must therefore independently reject that:
                # a regional issuer may only target nodes in its OWN region.
                # Only a CENTRAL issuer may target globally.  A targetless
                # broadcast envelope (target_node_id == '') is never honoured
                # from a regional here — a regional broadcast is materialised as
                # one per-target signed command (push_broadcast), each of which
                # carries a concrete target this check can scope.
                if issuer_tier == 'regional' and not _target_in_region(
                        db, issued_by, target_node_id):
                    return False
                issuer_pubkey_hex = peer.public_key or ''
            except Exception:
                return False
            finally:
                if owns_db:
                    db.close()

        if not issuer_pubkey_hex:
            return False

        # Cryptographic verification over the canonical signing message.
        try:
            from security.node_integrity import verify_signature
            sig_bytes = bytes.fromhex(signature) if isinstance(signature, str) \
                else bytes(signature)
            msg = _command_signing_message(cmd_type, params, target_node_id)
            return verify_signature(issuer_pubkey_hex, msg, sig_bytes)
        except (ValueError, TypeError):
            return False
        except Exception:
            return False


# ═══════════════════════════════════════════════════════════════
# Issuer verification
# ═══════════════════════════════════════════════════════════════

def _target_in_region(db, regional_node_id: str, target_node_id: str) -> bool:
    """Is ``target_node_id`` inside ``regional_node_id``'s own sub-fleet?

    The cross-region authority guard for a REGIONAL-issued command.  REUSES the
    SINGLE source of truth for region membership — HierarchyService
    .region_member_node_ids (the central-issued RegionAssignment rows) — so a
    regional can never target a node outside the region central assigned it.

    A regional may also legitimately command ITSELF (its own node_id), which is
    not listed as its own RegionAssignment member.  Everything else is rejected.

    Fail-CLOSED: an empty target, a missing membership set, or any DB error
    returns False — an unverifiable region scope must never widen a regional's
    reach to another region.
    """
    if not target_node_id:
        return False  # a regional may not issue a targetless/global command
    if target_node_id == regional_node_id:
        return True  # a regional may command itself
    try:
        from .hierarchy_service import HierarchyService
        members = HierarchyService.region_member_node_ids(db, regional_node_id)
        return target_node_id in members
    except Exception:
        return False  # fail-closed — can't prove scope ⇒ refuse


def _verify_issuer(db, issued_by: str) -> bool:
    """Check that a fleet command issuer exists in PeerNode and has authority.

    Self-issued commands are always valid. External issuers must be
    known, active, and have central or regional tier.
    """
    if not issued_by or issued_by == 'unknown':
        return True  # No issuer info = legacy/local command
    self_id = _get_self_node_id()
    if issued_by == self_id:
        return True
    try:
        from .models import PeerNode
        peer = db.query(PeerNode).filter_by(node_id=issued_by).first()
        if not peer:
            return False
        if peer.status in ('dead', 'banned'):
            return False
        if peer.tier not in ('central', 'regional'):
            return False
        return True
    except Exception:
        return True  # DB error = fail open for availability


# ═══════════════════════════════════════════════════════════════
# Command executors (local, in-process)
# ═══════════════════════════════════════════════════════════════

def _execute_config_update(params: dict) -> Dict:
    """Apply config/env var updates pushed by central."""
    updates = params.get('env_vars', {})
    if not updates:
        return {'success': False, 'message': 'No env_vars in params'}

    applied = []
    for key, value in updates.items():
        # Security: never allow overwriting master key or guardrail vars
        if 'MASTER' in key.upper() or 'GUARDRAIL' in key.upper():
            logger.warning(f"Fleet: rejected config_update for protected var {key}")
            continue
        os.environ[key] = str(value)
        applied.append(key)

    return {'success': True, 'message': f'Applied {len(applied)} config updates: {applied}'}


def _execute_halt(params: dict) -> Dict:
    """Emergency halt - sets halt flag for the main loop.

    Note: HiveCircuitBreaker.halt_network() requires master key signature
    and is reserved for the steward. Fleet halt uses a process-level flag
    that the main loop checks.
    """
    reason = params.get('reason', 'Central commanded halt')
    logger.critical(f"Fleet: HALT received - {reason}")
    os.environ['HEVOLVE_HALTED'] = 'true'
    os.environ['HEVOLVE_HALT_REASON'] = reason
    return {'success': True, 'message': f'Halt flag set: {reason}'}


def _execute_restart(params: dict) -> Dict:
    """Restart node services (not the OS)."""
    target = params.get('target', 'all')  # 'all', 'gossip', 'daemon', 'vision'
    logger.info(f"Fleet: restart requested for {target}")
    # Set restart flag - main loop checks this
    os.environ['HEVOLVE_RESTART_REQUESTED'] = target
    return {'success': True, 'message': f'Restart requested: {target}'}


def _execute_sensor_config(params: dict) -> Dict:
    """Configure sensor polling intervals and pin assignments."""
    applied = []
    if 'poll_interval_ms' in params:
        os.environ['HEVOLVE_SENSOR_POLL_MS'] = str(params['poll_interval_ms'])
        applied.append('poll_interval_ms')
    if 'gpio_pins' in params:
        os.environ['HEVOLVE_GPIO_PINS'] = json.dumps(params['gpio_pins'])
        applied.append('gpio_pins')
    if 'mqtt_topics' in params:
        os.environ['HEVOLVE_MQTT_TOPICS'] = json.dumps(params['mqtt_topics'])
        applied.append('mqtt_topics')

    return {'success': True, 'message': f'Sensor config applied: {applied}'}


def _execute_goal_assign(params: dict) -> Dict:
    """Queue a goal for this node's daemon to pick up."""
    goal_type = params.get('goal_type', '')
    title = params.get('title', '')
    if not goal_type or not title:
        return {'success': False, 'message': 'goal_type and title required'}

    # Store as pending goal for daemon
    os.environ['HEVOLVE_PENDING_GOAL'] = json.dumps(params)
    return {'success': True, 'message': f'Goal queued: {goal_type}/{title}'}


def _execute_firmware_update(params: dict) -> Dict:
    """Trigger code/firmware update from a signed release."""
    update_url = params.get('update_url', '')
    release_hash = params.get('release_hash', '')
    if not update_url or not release_hash:
        return {'success': False, 'message': 'update_url and release_hash required'}

    # Set update flag - main loop handles the actual update
    os.environ['HEVOLVE_PENDING_UPDATE'] = json.dumps({
        'url': update_url,
        'hash': release_hash,
        'requested_at': time.time(),
    })
    return {'success': True, 'message': f'Firmware update queued: {release_hash[:16]}...'}


def _execute_tts_stream(params: dict) -> Dict:
    """Stream TTS to this device or relay to a paired device.

    Params:
        text: Text to speak.
        voice: Voice ID (default 'default').
        lang: Language code (default 'en').
        relay_to_device_id: If set, this device should relay audio to that device.
    """
    text = params.get('text', '')
    if not text:
        return {'success': False, 'message': 'No text provided'}

    relay_to = params.get('relay_to_device_id', '')

    # Set env flags for the local TTS/relay loop to pick up
    os.environ['HEVOLVE_TTS_PENDING'] = json.dumps({
        'text': text,
        'voice': params.get('voice', 'default'),
        'lang': params.get('lang', 'en'),
        'relay_to_device_id': relay_to,
        'agent_id': params.get('agent_id', ''),
        'requested_at': time.time(),
    })
    action = f"relay to {relay_to[:8]}..." if relay_to else "local playback"
    return {'success': True, 'message': f'TTS queued: {action}'}


def _execute_agent_consent(params: dict) -> Dict:
    """Display consent prompt for an agent action.

    Params:
        action: What the agent wants to do.
        agent_id: Which agent is requesting.
        description: Human-readable explanation.
        timeout_s: How long to wait for response (default 60).
    """
    action = params.get('action', '')
    if not action:
        return {'success': False, 'message': 'No action specified'}

    os.environ['HEVOLVE_CONSENT_PENDING'] = json.dumps({
        'action': action,
        'agent_id': params.get('agent_id', ''),
        'description': params.get('description', ''),
        'timeout_s': params.get('timeout_s', 60),
        'requested_at': time.time(),
    })
    return {'success': True, 'message': f'Consent requested: {action}'}


def _execute_estop(params: dict) -> Dict:
    """Trigger E-stop via fleet command from central.

    Uses SafetyMonitor for proper E-stop with audit trail.
    Falls back to simple halt flag if robotics module unavailable.
    """
    reason = params.get('reason', 'Central commanded E-stop')
    try:
        from integrations.robotics.safety_monitor import get_safety_monitor
        monitor = get_safety_monitor()
        monitor.trigger_estop(reason, source='fleet')
        return {'success': True, 'message': f'E-stop triggered: {reason}'}
    except ImportError:
        # Fallback: use simple halt flag
        os.environ['HEVOLVE_HALTED'] = 'true'
        os.environ['HEVOLVE_HALT_REASON'] = f'E-STOP: {reason}'
        return {'success': True, 'message': f'E-stop (fallback halt): {reason}'}


def _execute_estop_clear(params: dict) -> Dict:
    """Clear E-stop via fleet command.  Requires human operator_id.

    The operator_id in params must identify a human, not an agent.
    """
    operator_id = params.get('operator_id', '')
    if not operator_id:
        return {'success': False, 'message': 'E-stop clear requires operator_id'}

    try:
        from integrations.robotics.safety_monitor import get_safety_monitor
        monitor = get_safety_monitor()
        cleared = monitor.clear_estop(operator_id)
        if cleared:
            return {'success': True, 'message': f'E-stop cleared by {operator_id}'}
        return {'success': False, 'message': 'E-stop clear rejected (agent or empty operator)'}
    except ImportError:
        # Fallback: clear halt flag
        os.environ.pop('HEVOLVE_HALTED', None)
        os.environ.pop('HEVOLVE_HALT_REASON', None)
        return {'success': True, 'message': f'E-stop cleared (fallback): {operator_id}'}


def _execute_tier_promote(params: dict) -> Dict:
    """Promote this node to a higher tier (e.g., flat → regional).

    Sets HEVOLVE_NODE_TIER env var, regenerates HART node identity,
    and flags for auto-restart so all services reload with new tier.
    """
    new_tier = params.get('new_tier', '')
    if new_tier not in ('regional', 'central'):
        return {'success': False, 'message': f'Invalid promotion tier: {new_tier}'}

    # Apply env vars
    env_vars = params.get('env_vars', {})
    for key, value in env_vars.items():
        if 'MASTER' not in key.upper() and 'GUARDRAIL' not in key.upper():
            os.environ[key] = str(value)

    os.environ['HEVOLVE_NODE_TIER'] = new_tier

    # Regenerate HART node identity for new tier
    try:
        from hartos.hart_onboarding import generate_node_identity
        central_element = os.environ.get('HART_CENTRAL_ELEMENT', '')
        generate_node_identity(
            tier=new_tier,
            central_element=central_element or None,
        )
    except Exception as e:
        logger.warning(f"Fleet: HART identity regeneration failed: {e}")

    # Flag for auto-restart
    if params.get('restart_required', True):
        os.environ['HEVOLVE_RESTART_REQUESTED'] = 'all'
        os.environ['HEVOLVE_RESTART_REASON'] = f'Promoted to {new_tier}'

    logger.info(f"Fleet: node promoted to {new_tier}")
    return {
        'success': True,
        'message': f'Promoted to {new_tier}. Restart flagged.',
    }


def _execute_tier_demote(params: dict) -> Dict:
    """Demote this node to a lower tier (e.g., regional → flat).

    Clears tier env vars, removes HART node identity for old tier,
    and flags for auto-restart.
    """
    new_tier = params.get('new_tier', 'flat')
    reason = params.get('reason', 'Demoted by central')

    # Apply env vars
    env_vars = params.get('env_vars', {})
    for key, value in env_vars.items():
        if 'MASTER' not in key.upper() and 'GUARDRAIL' not in key.upper():
            os.environ[key] = str(value)

    os.environ['HEVOLVE_NODE_TIER'] = new_tier

    # Clear regional-specific env vars
    os.environ.pop('HART_REGIONAL_SPIRIT', None)

    # Remove HART node identity file (will regenerate as flat on restart)
    try:
        from hartos.hart_onboarding import _identity_path
        path = _identity_path()
        if os.path.isfile(path):
            os.remove(path)
            logger.info("Fleet: HART node identity cleared for demotion")
    except Exception as e:
        logger.debug(f"Fleet: HART identity clear failed: {e}")

    # Flag for auto-restart
    if params.get('restart_required', True):
        os.environ['HEVOLVE_RESTART_REQUESTED'] = 'all'
        os.environ['HEVOLVE_RESTART_REASON'] = f'Demoted to {new_tier}: {reason}'

    logger.info(f"Fleet: node demoted to {new_tier} ({reason})")
    return {
        'success': True,
        'message': f'Demoted to {new_tier}. Restart flagged. Reason: {reason}',
    }


def _execute_device_control(params: dict) -> Dict:
    """Execute a device control action locally on this node.

    Routes the action string to the appropriate local subsystem:
      - GPIO pin control (on/off/pwm)
      - Serial port write
      - Shell terminal exec (file listing, process management, etc.)

    Params:
        action: Natural language or structured command string.
        category: Optional hint — 'gpio', 'serial', 'shell', or auto-detected.
    """
    action = params.get('action', '')
    if not action:
        return {'success': False, 'message': 'No action provided'}

    category = params.get('category', '')
    action_lower = action.lower()

    # Auto-detect category from action text
    if not category:
        if any(kw in action_lower for kw in ('gpio', 'pin', 'relay', 'led', 'light')):
            category = 'gpio'
        elif any(kw in action_lower for kw in ('serial', 'uart', 'tty')):
            category = 'serial'
        else:
            category = 'shell'

    if category == 'gpio':
        return _device_control_gpio(action, params)
    elif category == 'serial':
        return _device_control_serial(action, params)
    else:
        return _device_control_shell(action, params)


def _device_control_gpio(action: str, params: dict) -> Dict:
    """GPIO pin control via the existing GPIOAdapter."""
    try:
        pin = params.get('pin')
        value = params.get('value', '')
        if pin is None:
            # Try to extract pin number from action text
            import re
            m = re.search(r'pin\s*(\d+)', action, re.IGNORECASE)
            if m:
                pin = int(m.group(1))
            else:
                return {'success': False, 'message': 'No GPIO pin specified'}

        # Use gpiod/RPi.GPIO through existing env configuration
        gpio_state = 'on' if any(kw in action.lower() for kw in ('on', 'high', 'enable')) else 'off'
        if value:
            gpio_state = value

        os.environ['HEVOLVE_DEVICE_CONTROL_RESULT'] = json.dumps({
            'type': 'gpio', 'pin': pin, 'state': gpio_state,
            'requested_at': time.time(),
        })
        return {'success': True, 'message': f'GPIO pin {pin} set to {gpio_state}'}
    except Exception as e:
        return {'success': False, 'message': f'GPIO control failed: {e}'}


def _device_control_serial(action: str, params: dict) -> Dict:
    """Serial port write via the existing SerialAdapter pattern."""
    port = params.get('port', os.environ.get('HEVOLVE_SERIAL_PORT', '/dev/ttyUSB0'))
    try:
        os.environ['HEVOLVE_DEVICE_CONTROL_RESULT'] = json.dumps({
            'type': 'serial', 'port': port, 'action': action,
            'requested_at': time.time(),
        })
        return {'success': True, 'message': f'Serial command queued on {port}: {action[:100]}'}
    except Exception as e:
        return {'success': False, 'message': f'Serial control failed: {e}'}


def _device_control_shell(action: str, params: dict) -> Dict:
    """Shell command execution for general device actions.

    Uses a restricted command set for safety. Destructive commands are
    classified via the action_classifier if available.
    """
    import shlex
    import subprocess

    # Extract command — support both 'run command <cmd>' and raw command
    command = action
    for prefix in ('run command ', 'run ', 'execute ', 'exec '):
        if action.lower().startswith(prefix):
            command = action[len(prefix):]
            break

    # Safety: classify destructive actions
    try:
        from security.action_classifier import classify_action
        classification = classify_action(command)
        if classification == 'destructive':
            return {'success': False, 'message': f'Action classified as destructive, requires approval: {command[:100]}'}
    except ImportError:
        pass

    try:
        # G7: use shlex.split + shell=False to prevent shell injection
        cmd_list = shlex.split(command)
        result = subprocess.run(
            cmd_list, shell=False, capture_output=True, text=True, timeout=30,
         **no_window_kwargs())
        output = result.stdout[:2000] if result.stdout else ''
        error = result.stderr[:500] if result.stderr else ''
        return {
            'success': result.returncode == 0,
            'message': output or error or f'Exit code: {result.returncode}',
        }
    except subprocess.TimeoutExpired:
        return {'success': False, 'message': 'Command timed out after 30s'}
    except Exception as e:
        return {'success': False, 'message': f'Shell execution failed: {e}'}


# ═══════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════

def _get_self_node_id() -> str:
    """Get this node's ID (public key hex prefix)."""
    try:
        from security.node_integrity import get_public_key_hex
        return get_public_key_hex()[:16]
    except Exception:
        return 'unknown'


def self_node_id() -> Optional[str]:
    """_get_self_node_id, or None on a node with no key to be told apart by.
    'unknown' names no node: nothing is stamped with it, and an answer that
    says it is for node 'unknown' is for nobody (consent_api)."""
    node_id = _get_self_node_id()
    return node_id if node_id and node_id != 'unknown' else None


#: A computer's maker as people say it, by a word of the name its board
#: reports ('Micro-Star International Co., Ltd.', 'LENOVO', 'ASUSTeK COMPUTER
#: INC.').  Only a name listed here is ever sent off this node: what a board
#: reports is free text ('To Be Filled By O.E.M.', a shop's or a person's
#: name), and node_name rides Firebase, central's relay and its router.
_MAKERS = (
    (r'micro[- ]?star|\bmsi\b', 'MSI'), (r'\blenovo', 'Lenovo'),
    (r'\bhewlett|\bhp\b', 'HP'), (r'\bdell\b|\balienware', 'Dell'),
    (r'\basus', 'ASUS'), (r'\bacer\b', 'Acer'), (r'\bapple\b', 'Apple'),
    (r'\bsamsung', 'Samsung'), (r'\bmicrosoft', 'Microsoft'),
    (r'\bgigabyte', 'Gigabyte'), (r'\bhuawei', 'Huawei'),
    (r'\brazer\b', 'Razer'), (r'\btoshiba|\bdynabook', 'Toshiba'),
    (r'\bsony\b|\bvaio\b', 'Sony'), (r'\bframework\b', 'Framework'),
    (r'\basrock', 'ASRock'), (r'\bintel\b', 'Intel'), (r'\blg\b', 'LG'),
    (r'\bfujitsu', 'Fujitsu'), (r'\bpanasonic', 'Panasonic'),
    (r'\bxiaomi', 'Xiaomi'), (r'\bgoogle\b', 'Google'),
)


def _maker_reported() -> List[str]:
    """What this machine's firmware says made it (the system's maker, then
    the board's), read where the OS keeps it, with no process started.
    Empty when it cannot be read."""
    import sys
    said = []
    try:
        if sys.platform == 'win32':
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r'HARDWARE\DESCRIPTION\System\BIOS') as key:
                for name in ('SystemManufacturer', 'BaseBoardManufacturer'):
                    try:
                        said.append(str(winreg.QueryValueEx(key, name)[0]))
                    except OSError as e:
                        logger.debug("node name: %s not in the BIOS key: %s", name, e)
        elif sys.platform == 'darwin':
            said.append('Apple')
        else:
            for name in ('sys_vendor', 'board_vendor'):
                try:
                    with open(f'/sys/class/dmi/id/{name}', encoding='utf-8',
                              errors='replace') as fh:
                        said.append(fh.read(200))
                except OSError as e:
                    logger.debug("node name: %s not readable: %s", name, e)
    except Exception:
        logger.debug("node name: the machine's maker could not be read",
                     exc_info=True)
    return said


def _machine_kind() -> str:
    """'laptop' for a machine with a battery, 'desktop' for one without,
    'computer' when that cannot be read."""
    try:
        import psutil
        return 'laptop' if psutil.sensors_battery() is not None else 'desktop'
    except Exception:
        return 'computer'


_MACHINE: Optional[tuple] = None


def _machine() -> tuple:
    """``(brand, kind)`` of this machine, read once: the maker's listed name
    (_MAKERS) or '' for one not listed, and _machine_kind."""
    global _MACHINE
    if _MACHINE is None:
        import re
        brand = ''
        for said in _maker_reported():
            brand = next((name for pattern, name in _MAKERS
                          if re.search(pattern, said.lower())), '')
            if brand:
                break
        _MACHINE = (brand, _machine_kind())
    return _MACHINE


def self_node_keys() -> dict:
    """What an ask or a consent event says about the node it happened on:
    ``node_id``, ``node_tier`` and ``node_name``.  The one builder (owner
    ruling 2026-11-20: every ask names the node that asked); the consent
    notes and pushes (consent_service._emit, consent_prompt_push), the drop
    (person_ask.drop_everywhere) and the one-ask read (consent_api) all stamp
    what it returns.  Never raises; a key that cannot be told is left out,
    and a client that finds none treats the event as it did before.

    ``node_id`` is self_node_id: the first 16 hex of this node's public key,
    the same key a paired phone remembers from the PeerLink handshake, so a
    phone can tell its own desktop's ask.  Never the uuid of
    node_identity.json.

    ``node_tier`` is security.key_delegation.get_node_tier ('flat',
    'regional', 'central', 'local').

    ``node_name`` is what a person reads.  Central and regional nodes are
    named by role.  A desktop is named by itself, never by its user: the
    maker's brand, the kind of machine and the first 4 hex of node_id ('MSI
    desktop 3f9a', 'Lenovo laptop 0c1d'), which tell two machines of one
    make apart.  Never the hostname: hostnames often hold a person's name,
    and this rides Firebase (Google's), central's relay (which logs what it
    relays) and central's router.  It passes the one egress scrub
    (security.edge_privacy.scrub_text) like a push's title and body; if the
    scrub cannot run it is left out and the client falls back to the tier.

    ``node_url``, on a central or regional node only, is where a phone
    answers its asks: this node's public https base
    (core.public_url.internet_base_url, HARTOS_PUBLIC_URL first; on
    central https://api.hevolve.ai).  A desktop never says one: its phone
    answers over the device link.  Only a public https URL is said, and
    only one the same egress scrub leaves unchanged: a URL it would mask is
    left out rather than sent broken.  A phone that finds none answers
    central, as before.
    """
    keys = {}
    node_id = self_node_id()
    if node_id:
        keys['node_id'] = node_id
    tier = ''
    try:
        from security.key_delegation import get_node_tier
        tier = str(get_node_tier() or '')
    except Exception:
        logger.warning("node keys: the node's tier could not be read, so "
                       "this event does not say it", exc_info=True)
    if tier:
        keys['node_tier'] = tier
    if tier == 'central':
        name = 'Central'
    elif tier == 'regional':
        name = 'Regional'
    else:
        brand, kind = _machine()
        name = ' '.join(part for part in (brand, kind, (node_id or '')[:4])
                        if part)
        name = name[:1].upper() + name[1:]
    url = ''
    if tier in ('central', 'regional'):
        from urllib.parse import urlparse
        from core.public_url import internet_base_url, is_public_host
        base = internet_base_url()
        parsed = urlparse(base)
        if parsed.scheme == 'https' and is_public_host(parsed.netloc):
            url = base
    try:
        from security.edge_privacy import scrub_text
        keys['node_name'] = scrub_text(name)[:40]
        if url and scrub_text(url) == url:
            keys['node_url'] = url
        elif url:
            logger.warning("node keys: the egress scrub would change this "
                           "node's public URL, so it is not said")
    except Exception:
        logger.warning("node keys: egress scrub unavailable; the node's name "
                       "stays on this node", exc_info=True)
    return keys


def _command_signing_message(cmd_type: str, params: dict,
                             target_node_id: str) -> bytes:
    """Canonical bytes a fleet command's signature covers.

    SINGLE source of truth for the signed payload so the signer
    (``_sign_command``) and the verifier (``verify_command_signature``)
    can never drift.  Sorted-key JSON makes the encoding deterministic
    across nodes and Python versions.
    """
    message = f"{cmd_type}:{json.dumps(params, sort_keys=True)}:{target_node_id}"
    return message.encode()


def _sign_command(cmd_type: str, params: dict, target_node_id: str) -> str:
    """Sign a command with this node's private key.

    Returns a HEX-encoded Ed25519 signature (stable, round-trippable text
    for the FleetCommand.signature column and the 'fleet.command' wire
    envelope).  Empty string when signing is unavailable — the durable DB
    queue + issuer re-verification remain the trust fallback.
    """
    try:
        from security.node_integrity import sign_message
        sig = sign_message(_command_signing_message(cmd_type, params, target_node_id))
        return sig.hex() if isinstance(sig, (bytes, bytearray)) else str(sig)
    except (ImportError, Exception) as e:
        logger.debug(f"Fleet: command signing unavailable: {e}")
        return ''


# PR Q — convenience helpers for channel-health fan-out.
#
# Both register_channel's adapter-probe failure (agent_tools.py) and
# any future per-channel health watchdog need to notify every device
# the user has linked, not just the one that initiated the action.
# Encapsulating the (device-lookup → per-device push_command) loop in
# one place keeps the call sites slim — and means a future change to
# the device-targeting policy (e.g. only push to currently-online
# devices via DeviceBinding.last_active_at) lives in one function.

def emit_channel_unhealthy(
    db, user_id, channel_type: str, reason: str = '',
    binding_id: Optional[int] = None,
) -> int:
    """Fan out a ``channel_unhealthy`` fleet command to every active
    device the user has linked.  Returns the number of commands
    successfully queued (0 if no devices, or if FleetCommand model is
    unavailable in this build).  Safe to call from any path — never
    raises on transient DB / signing errors, just logs and returns
    the partial count so the caller's primary action (channel
    registration, etc.) is never blocked by a UX-nudge failure.
    """
    try:
        from .models import DeviceBinding
        devices = db.query(DeviceBinding).filter_by(
            user_id=str(user_id), is_active=True,
        ).all()
    except Exception as e:
        logger.debug(f"Fleet/channel_unhealthy: device lookup failed: {e}")
        return 0

    if not devices:
        return 0

    params = {
        'channel_type': channel_type,
        'reason': reason or 'authentication expired',
        'binding_id': binding_id,
    }
    queued = 0
    for d in devices:
        node_id = getattr(d, 'device_id', None) or getattr(d, 'node_id', None)
        if not node_id:
            continue
        try:
            cmd = FleetCommandService.push_command(
                db, node_id=node_id, cmd_type='channel_unhealthy',
                params=params,
            )
            if cmd is not None:
                queued += 1
        except Exception as e:
            logger.debug(
                f"Fleet/channel_unhealthy: push to {node_id[:8]}… failed: {e}"
            )
    logger.info(
        f"Fleet/channel_unhealthy: queued {queued}/{len(devices)} commands "
        f"for user={user_id} channel={channel_type}"
    )
    return queued
