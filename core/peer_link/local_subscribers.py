"""
Local Crossbar topic subscribers — replaces cloud chatbot_pipeline subscribers.

The cloud chatbot_pipeline (Twisted WAMP ApplicationSession) subscribes to
~10 Crossbar topics for logging, confirmation tracking, error handling, etc.
This module provides local equivalents that work fully offline.

Cloud subscribers replicated:
  confirmation.py → DeliveryTracker     (delivery tracking + local notification)
  longrunning.py  → LongRunningTracker  (task status logging)
  intermediate.py → (inline — just log)
  exception.py    → (inline — just log)
  timeout.py      → (inline — just log)
  actions.py      → (inline — action tracking via DB)
  probe.py        → (inline — health probe response)

Bootstrapped once via bootstrap_local_subscribers().
"""

import json
import logging
import threading
import time
from collections import OrderedDict
from typing import Dict, Optional

from core.foreground import should_yield_to_user

logger = logging.getLogger('hevolve.local_subscribers')

# ─── Delivery Tracker (replaces cloud confirmation.py) ─────────────────

_DELIVERY_TTL = 60  # seconds before a message is considered unconfirmed
_MAX_PENDING = 500


class DeliveryTracker:
    """Track message delivery and fire local notifications for unconfirmed messages.

    Cloud confirmation.py tracks pending messages and sends FCM push notifications
    if not confirmed within 30s. Locally, we:
    1. Track pending messages with timestamps
    2. After TTL, emit a local notification event
    3. For a PERSONAL message, also push via FCM using the LOCALLY-cached token
       (see the send below) — no crossbar, no cloud round-trip, no-op without a
       token, so it is safe on every node
    4. Multi-device peers handle their own delivery via PeerLink acks

    This line used to read "no FCM — that's cloud-only", which the send ~120 lines
    below already contradicted and annotated as such. Corrected rather than left
    for the next reader to trip over: a docstring that disagrees with its own
    module is how a plan ends up prescribing the wrong fold.
    """

    def __init__(self):
        self._pending: OrderedDict = OrderedDict()  # msg_id → {topic, timestamp, data}
        self._lock = threading.Lock()
        self._cleanup_thread = None
        self._running = False

    def start(self):
        if self._running:
            return
        self._running = True
        self._cleanup_thread = threading.Thread(
            target=self._cleanup_loop, daemon=True,
            name='delivery_tracker',
        )
        self._cleanup_thread.start()

    def stop(self):
        self._running = False

    def track(self, topic: str, data: dict):
        """Track a published message for delivery confirmation.

        Keys by request_id (cloud primary key), falls back to msg_id.
        Stores topic_name as secondary info (cloud uses 2-level dict,
        we use flat dict with topic_name inside the value).
        """
        # Match cloud protocol: request_id is primary, msg_id is secondary
        tracking_key = data.get('request_id') or data.get('msg_id', '')
        if not tracking_key:
            return

        # The agent the message is from, when it names one: its push's tap
        # opens that agent's chat (the phone's PersonAskSurface.chatIntent).
        from core.constants import known_agent_id
        with self._lock:
            self._pending[tracking_key] = {
                'topic': topic,
                'topic_name': data.get('topic_name', topic),
                'timestamp': time.time(),
                'user_id': data.get('user_id', ''),
                'prompt_id': known_agent_id(data.get('prompt_id')),
            }
            # Cap size
            while len(self._pending) > _MAX_PENDING:
                self._pending.popitem(last=False)

    def confirm(self, tracking_key: str):
        """Mark a message as delivered (confirmed by frontend)."""
        with self._lock:
            self._pending.pop(tracking_key, None)

    def on_confirmation_message(self, topic: str, data: dict):
        """Handle confirmation topic messages.

        Cloud protocol (confirmation.py):
        - 'confirmation' key PRESENT and False → new unconfirmed message, track it
        - 'confirmation' key ABSENT → confirmed by frontend, pop it

        We handle both cloud and local format:
        - confirmation=False (explicit) → track
        - confirmation=True (explicit) → confirm
        - confirmation absent → confirm (cloud format)
        """
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (json.JSONDecodeError, TypeError):
                return

        tracking_key = data.get('request_id') or data.get('msg_id', '')

        # A push this node handed to central's relay (core.fcm_sync) rides this
        # same topic as a pending confirmation, for CENTRAL to push.  Tracking
        # it here would expire it, push it again through the relay, and loop.
        if 'push_title' in data:
            return

        if 'confirmation' in data:
            if not data['confirmation']:
                # confirmation=False → new unconfirmed message, track it
                self.track(data.get('topic_name', ''), data)
            elif tracking_key:
                # confirmation=True → confirmed, pop it
                self.confirm(tracking_key)
        elif tracking_key:
            # Key absent → cloud-format confirmation, pop it
            self.confirm(tracking_key)

    def _cleanup_loop(self):
        """Background loop: check for unconfirmed messages and emit notifications."""
        while self._running:
            time.sleep(15)  # Check every 15s
            # Yield the box to genuine foreground user activity: skip this
            # tick's TTL-expiry sweep (and its event-emit + FCM push) while the
            # user is active / the box is hot.  The full 15s sleep above already
            # ran this iteration, so re-checking on the NEXT tick reuses the
            # loop's own cadence — no busy-spin, no extra heartbeat.  Single
            # canonical gate (core.foreground.should_yield_to_user), fail-open
            # False, so an unconfirmed-delivery sweep is at most one cadence late.
            if should_yield_to_user():
                continue
            now = time.time()
            expired = []

            with self._lock:
                for msg_id, info in list(self._pending.items()):
                    if now - info['timestamp'] > _DELIVERY_TTL:
                        expired.append((msg_id, info))

                for msg_id, _ in expired:
                    self._pending.pop(msg_id, None)

            # One push per person and agent per sweep: a turn's messages
            # expire together, and each used to ring the phone on its own
            # (8 banners in one second, 2026-12-10 20:07 IST).
            to_push = {}
            for msg_id, info in expired:
                logger.debug(
                    f"Unconfirmed delivery: {info['topic']} "
                    f"(user={info['user_id']}, age={_DELIVERY_TTL}s)"
                )
                # Emit local notification event for unconfirmed messages
                try:
                    from core.platform.events import emit_event
                    emit_event('notification.unconfirmed', {
                        'msg_id': msg_id,
                        'topic': info['topic'],
                        'user_id': info['user_id'],
                    })
                except Exception:
                    pass

                # Decentralized FCM fallback — this is the FCM send the class
                # docstring deferred as "cloud-only".  A PERSONAL message
                # unconfirmed after TTL means the user's device never acked
                # locally (typically a backgrounded phone), so push it via FCM
                # using the LOCALLY-cached token (core.fcm_sync) — no crossbar,
                # no cloud round-trip.  A node with no FCM credential or token
                # hands the push to central's relay instead (send_fcm_push), so
                # a consumer install reaches the phone too, 30-40 s later; the
                # send stamps the privacy-tier notice (we left the local tier to
                # reach the device).  Generic body — the content renders in-app
                # on open.  The push names the message's agent when it has
                # one (prompt_id): the tap opens that agent's chat, never the
                # app's grid (owner 2026-12-10).
                _uid = info.get('user_id')
                if _uid:
                    to_push[(_uid, info.get('prompt_id'))] = (msg_id, info)

            for (_uid, _agent), (msg_id, info) in to_push.items():
                data = {'topic': info.get('topic', ''), 'msg_id': msg_id}
                if _agent:
                    data['prompt_id'] = _agent
                try:
                    from core.fcm_sync import send_fcm_push
                    send_fcm_push(
                        _uid, title='HART',
                        body='You have a new notification',
                        data=data)
                except Exception:
                    pass

    def get_stats(self) -> dict:
        with self._lock:
            return {'pending': len(self._pending)}


# ─── Long-Running Task Tracker (replaces cloud longrunning.py) ──────────

class LongRunningTracker:
    """Track long-running task status locally.

    Cloud longrunning.py logs task status to Teams webhook + tracks in memory.
    Locally, we just log and track in memory (no Teams webhook needed).
    """

    def __init__(self):
        self._tasks: Dict[str, dict] = {}  # request_id → latest status
        self._lock = threading.Lock()

    def on_progress(self, topic: str, data: dict):
        """Handle longrunning.log messages."""
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (json.JSONDecodeError, TypeError):
                return

        request_id = data.get('request_id', '')
        task_name = data.get('task_name', '')
        status = data.get('status', '')

        if request_id:
            with self._lock:
                self._tasks[request_id] = {
                    'task_name': task_name,
                    'status': status,
                    'timestamp': time.time(),
                    'data': data,
                }

            # Log status transitions
            if status in ('ERROR', 'TIMEOUT'):
                logger.warning(f"Task {task_name} ({request_id}): {status}")
            else:
                logger.debug(f"Task {task_name} ({request_id}): {status}")

        # Clean old entries (keep last 200)
        with self._lock:
            if len(self._tasks) > 200:
                oldest = sorted(self._tasks.items(),
                                key=lambda x: x[1].get('timestamp', 0))
                for rid, _ in oldest[:len(self._tasks) - 200]:
                    del self._tasks[rid]

    def get_task_status(self, request_id: str) -> Optional[dict]:
        with self._lock:
            return self._tasks.get(request_id)

    def get_stats(self) -> dict:
        with self._lock:
            return {'tracked_tasks': len(self._tasks)}


# ─── Global instances (thread-safe, matching MessageBus pattern) ────────

_delivery_tracker: Optional[DeliveryTracker] = None
_longrunning_tracker: Optional[LongRunningTracker] = None
_bootstrapped = False
_singleton_lock = threading.Lock()


def get_delivery_tracker() -> DeliveryTracker:
    global _delivery_tracker
    if _delivery_tracker is None:
        with _singleton_lock:
            if _delivery_tracker is None:
                _delivery_tracker = DeliveryTracker()
    return _delivery_tracker


def get_longrunning_tracker() -> LongRunningTracker:
    global _longrunning_tracker
    if _longrunning_tracker is None:
        with _singleton_lock:
            if _longrunning_tracker is None:
                _longrunning_tracker = LongRunningTracker()
    return _longrunning_tracker


def on_recipe_delta(topic, data) -> None:
    """'federation.recipe_delta' -> FederatedAggregator.receive_recipe_delta.

    skill_exporter publishes exported skills on this topic and PeerLink
    relays them, but nothing consumed it, so aggregate_recipes() (the agent
    router's "Hive recipes") was always empty.  The delta names its node;
    this node's own echo and an unnamed delta are not filed as a peer's.
    """
    try:
        if isinstance(data, str):
            data = json.loads(data)
    except Exception as e:
        logger.warning("Recipe delta dropped: unparseable payload: %s", e)
        return
    node_id = (data or {}).get('node_id') if isinstance(data, dict) else None
    if not node_id:
        logger.debug("Recipe delta dropped: it names no node")
        return
    try:
        from security.node_integrity import get_node_identity
        if node_id == (get_node_identity() or {}).get('node_id'):
            return
    except Exception as e:
        logger.debug("Recipe delta: own node id unavailable (%s)", e)
    try:
        from integrations.agent_engine.federated_aggregator import (
            get_federated_aggregator,
        )
        get_federated_aggregator().receive_recipe_delta(node_id, data)
    except Exception as e:
        logger.warning("Recipe delta from %s not filed: %s", node_id, e,
                       exc_info=True)


def bootstrap_local_subscribers() -> None:
    """Wire up local subscribers to the MessageBus.

    Call once at startup. Subscribes to all topics that the cloud
    chatbot_pipeline handles, using local handlers.
    """
    global _bootstrapped
    with _singleton_lock:
        if _bootstrapped:
            return
        _bootstrapped = True

    try:
        from core.peer_link.message_bus import get_message_bus
        bus = get_message_bus()
    except Exception as e:
        logger.warning(f"Cannot bootstrap local subscribers (no MessageBus): {e}")
        return

    # 1. Confirmation tracking (replaces cloud confirmation.py)
    tracker = get_delivery_tracker()
    tracker.start()
    bus.subscribe('task.confirmation', tracker.on_confirmation_message)

    # 2. Long-running task tracking (replaces cloud longrunning.py)
    lr = get_longrunning_tracker()
    bus.subscribe('task.progress', lr.on_progress)

    # 3. Intermediate responses — just log (cloud intermediate.py does the same)
    def _on_intermediate(topic, data):
        logger.debug(f"Intermediate response: {str(data)[:200]}")

    bus.subscribe('task.intermediate', _on_intermediate)

    # 4. Exception logging (replaces cloud exception.py)
    def _on_exception(topic, data):
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                data = {'raw': data}
        logger.error(f"Agent exception: {data.get('error', data.get('raw', str(data)[:200]))}")

    bus.subscribe('task.exception', _on_exception)

    # 5. Timeout tracking (replaces cloud timeout.py)
    def _on_timeout(topic, data):
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                data = {'raw': data}
        logger.warning(f"Task timeout: {data.get('task_name', '')} ({data.get('request_id', '')})")

    bus.subscribe('task.timeout', _on_timeout)

    # 6. Health probe response (replaces cloud probe.py)
    def _on_probe(topic, data):
        logger.debug("Health probe received")
        try:
            bus.publish('task.probe_response', {
                'status': 'ok',
                'timestamp': time.time(),
                'delivery': tracker.get_stats(),
                'longrunning': lr.get_stats(),
            }, skip_crossbar=True)
        except Exception:
            pass

    # Probe uses a different topic pattern but subscribe anyway
    bus.subscribe('task.probe', _on_probe)

    # 7. OTA push receiver (realtime leg) — a CENTRAL push of an approved build
    #    arrives as a signed firmware_update FleetCommand on the EXISTING
    #    'fleet.command' bus topic.  This is the long-lived process that holds
    #    the WAMP session, so it is the right home for the realtime subscription
    #    (no standalone second-process subscriber, no new transport).  OTA-class
    #    commands are routed to ota_push_listener.handle_push, which verifies the
    #    central/regional signature and kicks hart-ota-check — converging on the
    #    SAME staged apply (pipeline → autoApply switch → auto-rollback) the boot
    #    poll uses.  Non-OTA fleet commands are ignored here (their own consumers
    #    own them); handle_push returns False for those.
    try:
        from integrations.agent_engine.ota_push_listener import handle_push as _ota_push

        def _on_fleet_command(topic, data):
            try:
                if isinstance(data, str):
                    data = json.loads(data)
            except Exception:
                return
            try:
                _ota_push(data)
            except Exception as e:
                logger.debug(f"OTA push handler error: {e}")

        bus.subscribe('fleet.command', _on_fleet_command)
        _ota_leg = ", ota-push"
    except Exception as e:
        logger.debug(f"OTA push receiver not wired: {e}")
        _ota_leg = ""

    # 8. PeerLink inbound 'events' channel → MessageBus.receive_from_peer.
    #    THE wire that makes the multi-hop fleet.command relay (gap #57) live:
    #    _route_peerlink SENDS bus messages on the 'events' channel, but without
    #    an inbound handler a relay node's PeerLink dropped the frame and
    #    receive_from_peer (→ _relay_fleet_command) was never reached over
    #    PeerLink — so an OTA push could NOT cross a NAT'd peer hop.  Wiring it
    #    here (the same long-lived bootstrap as the OTA bus subscriber above)
    #    closes the mesh: a NAT'd node N hops from central now receives the push.
    try:
        if bus.bootstrap_peerlink_ingress():
            _ingress_leg = ", peerlink-ingress"
        else:
            _ingress_leg = ""
    except Exception as e:
        logger.debug(f"PeerLink ingress not wired: {e}")
        _ingress_leg = ""

    # 9. PeerLink inbound 'learning' channel → FederatedAggregator.receive_peer_delta.
    #    The peer transport for federation learning deltas: without this handler
    #    a delta pushed over a link is dropped, and two peers behind separate
    #    NATs (who cannot HTTP-POST each other's /federation-delta) can never
    #    exchange training-time metrics — only the public seeds would ever
    #    aggregate.  Wiring it in THIS bootstrap (the one boot that runs on both
    #    the central/regional server and the flat/Nunba node) arms every tier
    #    from a single place, the same way #8 arms the 'events' relay.
    try:
        from integrations.agent_engine.federated_aggregator import (
            bootstrap_learning_delta_ingress,
        )
        if bootstrap_learning_delta_ingress():
            _learning_leg = ", learning-ingress"
        else:
            _learning_leg = ""
    except Exception as e:
        logger.debug(f"Learning-delta ingress not wired: {e}")
        _learning_leg = ""

    # 10. Recipe sharing: 'federation.recipe_delta' (skill_exporter publishes,
    #     PeerLink relays) -> FederatedAggregator.receive_recipe_delta, the
    #     consumer that was never wired.
    bus.subscribe('federation.recipe_delta', on_recipe_delta)

    logger.info(
        "Local subscribers bootstrapped: confirmation, longrunning, "
        "intermediate, exception, timeout, probe, recipe-sharing"
        + _ota_leg + _ingress_leg + _learning_leg
    )
