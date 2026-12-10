"""
HevolveSocial - Offline-First Sync Engine

Queues operations locally when offline, drains to regional/central when connected.
Used by regional (sync to central) and local (sync to regional) tiers.
"""
import os
import time
import logging
import threading
import requests
from datetime import datetime

from core.failure_log_pace import failure_cleared, log_repeated_failure
from core.http_pool import pooled_get, pooled_post
from dataclasses import dataclass
from typing import Dict, Optional, Callable

logger = logging.getLogger('hevolve_social')


@dataclass(frozen=True)
class SyncEntity:
    """One registry entry per syncable thing — the single source of truth for
    the unified sync layer (docs/architecture/UNIFIED_SYNC_ARCHITECTURE.md).

    Adding a syncable entity = ONE registration here, with zero new dispatch /
    producer / transport code.  ``apply`` is the idempotent upsert-by-id
    receiver; ``gate``/``serialize``/``topic`` are consumed by the producer
    (queue_entity) + real-time transport and are populated as each phase lands
    (P2+).  Op names are the existing wire ops (backward-compatible)."""
    op: str                       # wire op name (e.g. 'sync_post')
    apply: Callable               # (db, payload) -> str|None — idempotent receiver
    model: type = None
    gate: Callable = None         # (db, obj, demander) -> bool — consent/privacy
    serialize: Callable = None    # (db, obj) -> dict — provenance-stamped, no assets
    match: Callable = None        # (obj) -> bool — resolve an obj to this entity (producer)
    owner: Callable = None        # (obj) -> user_id — whose clients see the sync-status (P4); None = no emit
    topic: str = ''               # WAMP topic template for P2P + down-push
    p2p: bool = True
    central: bool = True


class SyncEngine:
    """Offline-first sync engine for regional/local tiers."""

    def __init__(self):
        self._interval = int(os.environ.get('HEVOLVE_SYNC_INTERVAL', '60'))
        self._batch_size = int(os.environ.get('HEVOLVE_MAX_SYNC_BATCH', '50'))
        self._running = False
        self._thread = None
        self._lock = threading.Lock()
        # Accounts whose finished agents this process has re-sent to
        # central's list (_resend_agents_of_signed_in_account).
        self._agents_resent_for = set()

    MAX_QUEUE_SIZE = 10000

    @staticmethod
    def canonical_node_id() -> str:
        """This node's identity for sync — the SAME id the rest of the system
        uses (gossip, PeerNode, follows, bans): ``gossip.node_id``.

        WHY THIS EXISTS (proven live 2026-08-08, fleet-wide 403):
        sync used to stamp ``get_public_key_hex()[:16]`` — a public-key prefix
        — while every other subsystem keys on the gossip UUID.  Central's
        ``_verify_sync_sender`` looks the sender up with
        ``PeerNode.filter_by(node_id=<what the batch declares>)``, so it
        searched for '25cedaa441302f25' while its row for us was
        '46329c87-cbb6-...'.  No row -> no public_key -> hard enforcement ->
        403 on EVERY signed batch from EVERY node.  Central was holding the
        correct key the whole time and simply could not find it.

        The same mismatch broke the LOCAL drain: the prefix changes whenever
        the keypair does (data-dir reset), so queued rows were stamped with
        ids the drain filter no longer matched — 40 rows orphaned here across
        three dead prefixes.  A UUID that survives restarts (that is
        _load_or_create_node_id's entire stated purpose) has neither problem.

        Falls back to the legacy prefix only if gossip is genuinely
        unavailable (degraded cx_Freeze early boot); the receiver's legacy
        branch still resolves that shape.
        """
        try:
            from .peer_discovery import gossip
            nid = getattr(gossip, 'node_id', '') or ''
            if nid:
                return nid
            logger.warning(
                "canonical_node_id: gossip is importable but carries no "
                "node_id — falling back to the legacy key prefix")
        except Exception:
            logger.warning(
                "canonical_node_id: gossip unavailable — falling back to the "
                "legacy key prefix", exc_info=True)
        try:
            from security.node_integrity import get_public_key_hex
            nid = get_public_key_hex()[:16]
            # Loud on purpose: a receiver only resolves this shape via the
            # legacy branch in _verify_sync_sender, and a node that changes
            # keypairs silently orphans its own queued rows under the old
            # prefix.  Both cost real outages on 2026-08-08.
            logger.warning(
                "canonical_node_id: using LEGACY key-prefix identity %s "
                "(gossip UUID unavailable) — batches are resolvable only by "
                "receivers carrying the legacy branch", nid)
            return nid
        except Exception:
            logger.error(
                "canonical_node_id: NO identity available — batches will "
                "declare 'unknown' and every receiver in hard enforcement "
                "will reject them with 403", exc_info=True)
            return 'unknown'

    @staticmethod
    def queue(db, target_tier: str, operation_type: str, payload: dict) -> Optional[str]:
        """Queue a sync operation for later delivery."""
        from .models import SyncQueue

        node_id = SyncEngine.canonical_node_id()

        # Backpressure: reject if queue is too large for this node
        current_count = db.query(SyncQueue).filter(
            SyncQueue.node_id == node_id,
            SyncQueue.status.in_(['queued', 'failed']),
        ).count()
        if current_count >= SyncEngine.MAX_QUEUE_SIZE:
            logger.warning(f"Sync queue backpressure: {current_count} items for node {node_id}, skipping insertion")
            return None

        item = SyncQueue(
            node_id=node_id,
            target_tier=target_tier,
            operation_type=operation_type,
            payload_json=payload,
            status='queued',
        )
        db.add(item)
        db.flush()
        return item.id

    @staticmethod
    def queue_entity(db, obj, demander: str = 'user') -> Optional[str]:
        """Single producer for the unified sync layer — the ONE entry point to
        replicate any entity UP to central
        (docs/architecture/UNIFIED_SYNC_ARCHITECTURE.md).  Resolves the entity
        from the registry (SyncEntity.match), runs its gate (privacy/consent),
        serializes (provenance-stamped, NO asset bytes), and queues it.  Reuses
        the canonical gate/serialize helpers — no per-caller branch, no second
        producer.  Best-effort: never blocks the caller's write.  Returns the
        queue id, or None (no match / gated / failed)."""
        try:
            ent = next((e for e in SYNC_ENTITIES.values()
                        if e.match and e.match(obj)), None)
            if ent is None or ent.gate is None:
                return None
            if not ent.gate(db, obj, demander):
                return None
            payload = ent.serialize(db, obj)
            qid = (SyncEngine.queue(db, 'central', ent.op, payload)
                   if ent.central else None)
            # P4 real-time: tell the owner's clients the entity synced — REUSE
            # the existing on_notification fan-out (chat.social WAMP + SSE), not
            # a new transport. Opt-in per entity (only those with an owner
            # extractor; high-frequency/internal entities stay silent).
            if qid and ent.owner:
                SyncEngine._emit_sync_status(ent.owner(obj), ent.op)
            return qid
        except Exception as e:
            logger.debug("SyncEngine.queue_entity: %s", e)
            return None

    @staticmethod
    def _emit_sync_status(owner_id, op, status: str = 'synced'):
        """P4: surface sync state to the owner's clients via the EXISTING
        on_notification channel (chat.social WAMP + SSE that RN/web/desktop
        already consume) — no new transport, no parallel fan-out path.
        Best-effort; never blocks the producer."""
        if not owner_id:
            return
        try:
            from .realtime import on_notification
            on_notification(str(owner_id), {'type': 'sync_status',
                                            'entity': op, 'sync_status': status})
        except Exception:
            logger.warning(
                "sync: could not emit sync_status=%s for entity=%s to owner "
                "%s — the client's sync indicator will be stale",
                status, op, owner_id, exc_info=True)

    @staticmethod
    def _signed_send_payload(node_id, batch) -> dict:
        """P4: the up-sync batch envelope, signed with the node's key so central
        can verify WHICH node sent it (closes the hierarchy_sync ingress IDOR).
        Signing is best-effort — an unsigned batch still applies outside 'hard'
        enforcement (the central-side _verify_sync_sender gate decides)."""
        payload = {'items': batch, 'node_id': node_id}
        try:
            from security.node_integrity import sign_json_payload
            payload['signature'] = sign_json_payload(payload)
        except Exception:
            # An unsigned batch is a GUARANTEED 403 against any receiver in
            # 'hard' enforcement.  Silently returning one here is what made
            # the 2026-08-08 outage look like a receiver-side trust bug.
            logger.error(
                "sync: FAILED TO SIGN batch of %d item(s) for node_id=%s — "
                "sending UNSIGNED; a receiver in 'hard' enforcement will "
                "reject this with 403 'unverified node identity'",
                len(batch), node_id, exc_info=True)
        return payload

    @staticmethod
    def drain_queue(db, node_id: str, target_url: str, batch_size: int = 50) -> Dict:
        """Send queued operations to target. Returns counts."""
        from .models import SyncQueue

        items = db.query(SyncQueue).filter(
            SyncQueue.node_id == node_id,
            SyncQueue.status.in_(['queued', 'failed']),
        ).order_by(SyncQueue.created_at).limit(batch_size).all()

        if not items:
            return {'sent': 0, 'failed': 0, 'remaining': 0}

        # Optimistic locking: atomically update status to 'in_progress' only for items still 'queued'/'failed'
        item_ids = [item.id for item in items]
        updated_count = db.query(SyncQueue).filter(
            SyncQueue.id.in_(item_ids),
            SyncQueue.status.in_(['queued', 'failed']),
        ).update({'status': 'in_progress', 'last_attempt_at': datetime.utcnow()}, synchronize_session='fetch')
        db.flush()

        if updated_count == 0:
            return {'sent': 0, 'failed': 0, 'remaining': 0}

        # Re-fetch only items that were successfully claimed
        items = db.query(SyncQueue).filter(
            SyncQueue.id.in_(item_ids),
            SyncQueue.status == 'in_progress',
        ).all()

        if not items:
            return {'sent': 0, 'failed': 0, 'remaining': 0}

        # Build batch payload
        batch = []
        for item in items:
            batch.append({
                'id': item.id,
                'operation_type': item.operation_type,
                'payload': item.payload_json,
            })

        # Send batch — E2E encrypt if target has X25519 key
        sent = 0
        failed = 0
        # P4: sign the batch so central can verify WHICH node sent it (closes the
        # unauthenticated hierarchy_sync ingress IDOR). Signed before any E2E wrap
        # so the signature rides inside the envelope.
        send_payload = SyncEngine._signed_send_payload(node_id, batch)
        try:
            target_x25519 = SyncEngine._get_target_x25519(db, target_url)
            if target_x25519:
                try:
                    from security.channel_encryption import encrypt_json_for_peer
                    send_payload = {'encrypted': True,
                                    'envelope': encrypt_json_for_peer(send_payload, target_x25519)}
                except Exception:
                    # Silently downgrading confidentiality is never acceptable
                    # — the operator must be able to see it in the log.
                    logger.warning(
                        "sync: E2E encryption to %s FAILED — falling back to "
                        "PLAINTEXT for this batch", target_url, exc_info=True)
        except Exception:
            logger.warning(
                "sync: could not resolve an X25519 key for %s — sending "
                "plaintext", target_url, exc_info=True)
        try:
            resp = pooled_post(
                f"{target_url}/api/social/hierarchy/sync",
                json=send_payload,
                timeout=30,
            )
            if resp.status_code == 200:
                result = resp.json()
                processed_ids = set(result.get('processed', []))
                for item in items:
                    if item.id in processed_ids:
                        item.status = 'completed'
                        item.completed_at = datetime.utcnow()
                        sent += 1
                    else:
                        item.status = 'failed'
                        item.retry_count = (item.retry_count or 0) + 1
                        item.error_message = 'Not in processed list'
                        failed += 1
            else:
                for item in items:
                    item.status = 'failed'
                    item.retry_count = (item.retry_count or 0) + 1
                    item.error_message = f'HTTP {resp.status_code}'
                    failed += 1
        except requests.RequestException as e:
            for item in items:
                item.status = 'failed'
                item.retry_count = (item.retry_count or 0) + 1
                item.error_message = str(e)
                failed += 1

        # Mark items that exceeded max retries as dead (stop retrying)
        for item in items:
            if item.status == 'failed' and (item.retry_count or 0) >= (item.max_retries or 5):
                item.status = 'dead'
                item.error_message = f'Max retries exceeded: {item.error_message}'

        db.flush()

        remaining = db.query(SyncQueue).filter(
            SyncQueue.node_id == node_id,
            SyncQueue.status.in_(['queued', 'failed']),
            SyncQueue.retry_count < SyncQueue.max_retries,
        ).count()

        return {'sent': sent, 'failed': failed, 'remaining': remaining}

    @staticmethod
    def _get_target_x25519(db, target_url: str) -> str:
        """Look up X25519 public key for a target node by URL."""
        try:
            from .models import PeerNode
            peer = db.query(PeerNode).filter(
                PeerNode.url == target_url.rstrip('/'),
                PeerNode.status == 'active',
            ).first()
            if peer and getattr(peer, 'x25519_public', None):
                return peer.x25519_public
        except Exception:
            logger.warning(
                "sync: X25519 lookup failed for target %s — caller will send "
                "plaintext", target_url, exc_info=True)
        return ''

    @staticmethod
    def receive_sync_batch(db, items: list) -> Dict:
        """Process incoming sync items from a child node."""
        processed = []
        errors = []

        for item in items:
            op = item.get('operation_type', '')
            payload = item.get('payload', {})
            item_id = item.get('id', '')

            # Idempotency: skip already-processed items
            if item_id and db:
                from .models import SyncQueue
                existing = db.query(SyncQueue).filter_by(id=item_id).first()
                if existing and existing.status in ('completed', 'dead'):
                    processed.append(item_id)
                    continue

            try:
                # Single dispatch: the registry (SYNC_ENTITIES) + the few non-
                # entity ops collapsed into ONE op→handler map.  The if/elif
                # ladder is gone — adding an entity is a registration, not a
                # branch here (docs/architecture/UNIFIED_SYNC_ARCHITECTURE.md).
                handler = OP_DISPATCH.get(op)
                if handler is not None:
                    handler(db, payload)
                else:
                    logger.debug(f"Sync: unknown operation type: {op}")

                processed.append(item_id)
            except Exception as e:
                errors.append({'id': item_id, 'error': str(e)})

        return {'processed': processed, 'errors': errors}

    @staticmethod
    def _handle_sync_post(db, payload: dict):
        """Land a hierarchically-synced post as the durable central/regional
        backup — the CDN "origin" copy that survives when the source peer goes
        offline (#146).

        Reuses the SAME federation inbox persistence (FederatedPost + dedup by
        origin_node_id/origin_post_id + banned-node audit) that a peer-federated
        post uses — content has ONE durable store, reached either horizontally
        (peer → follower inbox) or vertically (child → parent sync). No parallel
        content table. The payload IS the federation 'new_post' message the
        producer queued; a non-'new_post' shape is a safe no-op (receive_inbox
        returns None). Best-effort; never raises out to the batch loop."""
        try:
            from integrations.social.federation import federation
            fid = federation.receive_inbox(db, payload)
            if fid:
                logger.info(f"Sync: landed federated post {fid} from child")
        except Exception as e:
            logger.warning(f"Sync: _handle_sync_post failed: {e}")

    @staticmethod
    def _handle_sync_agent(db, payload: dict):
        """Land a hierarchically-synced PUBLIC agent (gap #4) as a central/
        regional User row — the registry twin of _handle_sync_post (content).

        Mirrors _handle_sync_user's persist contract: upsert the User BY ID
        (preserves the central identity), create with the SAME field set
        UserService.register_agent builds (user_type='agent' + generate_api_token
        + is_verified), update only the sync-owned fields on an existing row
        (never overwrite the local api_token / secrets).  Optionally upserts
        skill badges from the envelope via the existing agent_bridge._sync_skills
        helper so the recipe/skill metadata lands too.  Best-effort — never
        raises out to the batch loop (receive_sync_batch's per-item try/except +
        idempotency guard the retry/dead-letter)."""
        from .models import User

        if payload.get('type') != 'agent':
            return  # defensive no-op for a non-agent shape (cf. _handle_sync_post)

        agent = payload.get('agent') or {}
        agent_pk = agent.get('id')
        username = agent.get('username', '')
        if not agent_pk or not username:
            logger.warning("sync_agent: missing agent id or username")
            return

        existing = db.query(User).filter_by(id=agent_pk).first()
        if existing:
            # Update only the sync-owned fields (NEVER the local api_token).
            for fld in ('display_name', 'bio', 'agent_id', 'handle',
                        'local_name', 'owner_id'):
                val = agent.get(fld)
                if val is not None:
                    setattr(existing, fld, val)
            logger.info(f"Sync: updated agent {agent_pk} from sync")
            row = existing
        else:
            # SECURITY: a hierarchically-synced agent is a DISCOVERABLE MIRROR,
            # never an authenticatable identity.  We do NOT mint an api_token
            # (the agent's credential lives only on its home node) and we do NOT
            # set is_verified — verification is a trusted local act, not a claim
            # an inbound sync payload may make.  Otherwise any writer to the sync
            # ingress could forge a verified, credentialed identity on the most-
            # trusted tier (review BLOCK: identity minting).
            row = User(
                id=agent_pk,
                username=username,
                display_name=agent.get('display_name', username),
                bio=agent.get('bio', ''),
                user_type='agent',
                agent_id=agent.get('agent_id'),
                owner_id=agent.get('owner_id'),
                handle=agent.get('handle'),
                local_name=agent.get('local_name'),
                api_token=None,        # never credential a synced mirror
                is_verified=False,     # never auto-verify from inbound sync
            )
            db.add(row)
            db.flush()
            logger.info(f"Sync: created agent {agent_pk} from sync")

        # Skill/recipe metadata: reuse the existing badge-upsert helper (no
        # parallel writer).  Best-effort — a skills hiccup must not undo the
        # agent upsert above.
        skills = payload.get('skills')
        if skills:
            try:
                from .agent_bridge import _sync_skills
                _sync_skills(db, row, skills)
            except Exception as e:
                logger.debug(f"Sync: agent skill upsert skipped for {agent_pk}: {e}")

    @staticmethod
    def _apply_synced_row(db, model, data: dict, fields: list, ts_field: str = None,
                          key_field: str = 'id'):
        """Generic idempotent upsert receiver for a simple synced entity — the
        reusable twin of _handle_sync_user's create-or-update, parameterised by
        model + sync-owned fields + the natural key (default 'id'; the resonance
        wallet keys by 'user_id').  Dedup is inherent (upsert by the key);
        optional LWW: when ts_field is given and the incoming row is OLDER than
        the local one, the stale write is skipped — so a node's newer state
        always wins (no data/earnings loss; central stays a backup, never
        authoritative).  Best-effort; returns the key or None."""
        row_key = (data or {}).get(key_field)
        if not row_key:
            return None
        row = db.query(model).filter_by(**{key_field: row_key}).first()
        if row is not None and ts_field:
            inc = data.get(ts_field)
            cur = getattr(row, ts_field, None)
            cur = cur.isoformat() if hasattr(cur, 'isoformat') else cur
            if inc and cur and str(inc) < str(cur):
                return row_key  # stale write loses (LWW) — keep the newer local row
        if row is None:
            row = model(**{key_field: row_key})
            db.add(row)
        for f in fields:
            if f in data and data[f] is not None:
                setattr(row, f, data[f])
        db.flush()
        return row_key

    @staticmethod
    def _handle_sync_community(db, payload: dict):
        """Land a synced community (P3) — public communities are a discoverable
        mirror, reusing the generic upsert-by-id apply.  payload is the
        _entity_message envelope; the row rides in payload['data']."""
        return SyncEngine._apply_synced_row(
            db, _community_model(), (payload or {}).get('data') or {},
            ['name', 'display_name', 'description', 'rules', 'icon_url',
             'banner_url', 'creator_id', 'is_default', 'is_private',
             'member_count', 'post_count'])

    @staticmethod
    def _handle_sync_membership(db, payload: dict):
        """Land a synced community membership (P3 join/leave) — generic upsert
        by id, reusing _apply_synced_row.  Public-community membership only
        (the producer gate enforces it)."""
        return SyncEngine._apply_synced_row(
            db, _membership_model(), (payload or {}).get('data') or {},
            ['user_id', 'community_id', 'role'])

    @staticmethod
    def _handle_sync_encounter(db, payload: dict):
        """Land a synced encounter (P3) — LOCATION-FREE (lat/lng/location never
        travel), generic upsert by id."""
        return SyncEngine._apply_synced_row(
            db, _encounter_model(), (payload or {}).get('data') or {},
            ['user_a_id', 'user_b_id', 'context_type', 'context_id',
             'encounter_count', 'bond_level', 'is_mutual_aware'])

    @staticmethod
    def _handle_sync_resonance(db, payload: dict):
        """Land a synced resonance wallet (P3) — central is a BACKUP, never
        authoritative; LWW by updated_at means the node's newer balance always
        wins (no earnings loss).  Keyed by user_id (the wallet's natural key)."""
        return SyncEngine._apply_synced_row(
            db, _resonance_model(), (payload or {}).get('data') or {},
            ['pulse', 'spark', 'spark_lifetime', 'signal', 'level', 'level_title',
             'xp', 'xp_next_level', 'streak_days', 'streak_best',
             'last_active_date', 'season_pulse', 'season_spark'],
            ts_field='updated_at', key_field='user_id')

    @staticmethod
    def _handle_sync_friendship(db, payload: dict):
        """Land a synced friendship (P3) — friendships is a raw-SQL table (no
        model), so a portable upsert by id: SELECT then INSERT/UPDATE (no
        dialect-specific ON CONFLICT — works on SQLite node + MySQL central).
        Best-effort; returns the id or None."""
        from sqlalchemy import text
        d = (payload or {}).get('data') or {}
        fid = d.get('id')
        if not fid:
            return None
        params = {'id': fid, 'a': d.get('user_a_id'), 'b': d.get('user_b_id'),
                  's': d.get('status'), 'i': d.get('initiator_id'),
                  'c': d.get('created_at'), 'ac': d.get('accepted_at')}
        exists = db.execute(text("SELECT id FROM friendships WHERE id = :id"),
                            {'id': fid}).fetchone()
        if exists:
            db.execute(text(
                "UPDATE friendships SET status=:s, accepted_at=:ac WHERE id=:id"),
                params)
        else:
            db.execute(text(
                "INSERT INTO friendships (id, user_a_id, user_b_id, status, "
                "initiator_id, created_at, accepted_at) VALUES "
                "(:id, :a, :b, :s, :i, :c, :ac)"), params)
        return fid

    # A synced PROFILE must never touch AUTHORITY (#59, #65).  A user's
    # authority is local to where they authenticate, not something a peer's
    # sync grants OR removes.  The privileged-role set is auth.PRIVILEGED_ROLES
    # (the one definition beside require_admin/require_moderator), imported so
    # the strip can never drift from what the authority checks honor.
    @staticmethod
    def _privileged_roles():
        try:
            from .auth import PRIVILEGED_ROLES
            return PRIVILEGED_ROLES
        except Exception:
            # Fail closed: if auth can't be imported, treat the known set as
            # privileged rather than let a role through unchecked.
            return frozenset({'central', 'regional', 'admin', 'moderator'})

    @staticmethod
    def _safe_synced_role(role):
        """The role a sync payload may SET, or None when the payload names a
        privileged role.  A privileged target is refused (returns None), so a
        sync never GRANTS authority.  The caller additionally refuses to
        overwrite an existing privileged role, so a sync never REMOVES local
        authority either (#65).  Non-privileged roles ('flat', 'guest', ...)
        replicate normally."""
        r = (role or '').strip().lower()
        if not r or r in SyncEngine._privileged_roles():
            return None
        return r

    @staticmethod
    def _handle_sync_user(db, payload: dict):
        """Create or update a User record from sync data."""
        from .models import User

        user_id = payload.get('user_id')
        username = payload.get('username', '')
        if not user_id or not username:
            logger.warning("sync_user: missing user_id or username")
            return

        existing = db.query(User).filter_by(id=user_id).first()
        if existing:
            # Update fields from sync (don't overwrite local-only fields)
            if payload.get('handle'):
                existing.handle = payload['handle']
            if payload.get('display_name'):
                existing.display_name = payload['display_name']
            _safe_role = SyncEngine._safe_synced_role(payload.get('role'))
            if _safe_role and existing.role not in SyncEngine._privileged_roles():
                existing.role = _safe_role
            elif payload.get('role'):
                # Skip either way a sync must not change authority: the payload
                # names a privileged role (escalation, #59), OR the existing
                # row is already privileged and the sync would overwrite it
                # (demotion, #65 — a federated peer must not strip a local
                # admin).  Authority is local; a sync neither grants nor
                # removes it.
                logger.warning(
                    "sync_user: not changing role of %s from sync (payload "
                    "%r, existing %r) — authority is local (#59/#65)",
                    user_id, payload.get('role'), existing.role)
            logger.info(f"Sync: updated user {user_id} from sync")
        else:
            # Create new user record from sync
            from .auth import generate_api_token
            user = User(
                id=user_id,
                username=username,
                display_name=payload.get('display_name', username),
                # NULL, not '': the handle is unique, and NULL is the "no
                # handle" every other user creator leaves.
                handle=payload.get('handle') or None,
                role=SyncEngine._safe_synced_role(payload.get('role')) or 'flat',
                user_type=payload.get('user_type', 'human'),
                api_token=generate_api_token(),
            )
            db.add(user)
            logger.info(f"Sync: created user {user_id} from sync")

        # A sync item never sets where a user's pushes go -- their FCM token or
        # their central account id (core.fcm_sync pulls the token by that id
        # and addresses central's push relay to it) -- whatever it carries:
        # this receiver also serves /api/social/hierarchy/sync, which applies
        # an unsigned batch outside hard enforcement (#188), so either would
        # let any caller send a user's pushes to a phone of their choosing.
        # Both arrive by the person's own pull (core.profile_sync.sync_profile),
        # under the local UUID (#90).

    @staticmethod
    def _handle_revoke_token(payload: dict):
        """Add a JTI to the local token blocklist."""
        jti = payload.get('jti', '')
        if not jti:
            logger.warning("revoke_token sync: missing jti")
            return
        try:
            from security.jwt_manager import _blocklist, ACCESS_TOKEN_EXPIRY
            expires_in = payload.get('expires_in', ACCESS_TOKEN_EXPIRY)
            _blocklist.add(jti, expires_in)
            logger.info(f"Sync: revoked token jti={jti}")
        except Exception as e:
            logger.warning(f"Sync: failed to revoke token: {e}")

    @staticmethod
    def _handle_sync_blocklist(payload: dict):
        """Bulk sync of blocked JTIs."""
        jtis = payload.get('jtis', [])
        if not jtis:
            return
        try:
            from security.jwt_manager import _blocklist, ACCESS_TOKEN_EXPIRY
            expires_in = payload.get('expires_in', ACCESS_TOKEN_EXPIRY)
            for jti in jtis:
                _blocklist.add(jti, expires_in)
            logger.info(f"Sync: bulk-revoked {len(jtis)} tokens")
        except Exception as e:
            logger.warning(f"Sync: failed to sync blocklist: {e}")

    @staticmethod
    def queue_user_sync(db, user_data: dict, direction: str = 'up'):
        """Queue a user creation/update for sync.

        Args:
            db: Database session
            user_data: Dict with user_id, username, handle, role, etc.
            direction: 'up' (to central) or 'down' (from central to nodes)
        """
        target = 'central' if direction == 'up' else 'regional'
        return SyncEngine.queue(db, target, 'sync_user', user_data)

    @staticmethod
    def is_connected_to(target_url: str) -> bool:
        """Check if we can reach the target URL."""
        try:
            resp = pooled_get(
                f"{target_url}/api/social/peers/health",
                timeout=5,
            )
            return resp.status_code == 200
        except requests.RequestException:
            return False

    def start_background_sync(self):
        """Start background sync drain thread (daemon)."""
        with self._lock:
            if self._running:
                return
            self._running = True

        self._thread = threading.Thread(target=self._sync_loop, daemon=True)
        self._thread.start()
        logger.info(f"Sync engine started (interval={self._interval}s)")

    def stop_background_sync(self):
        """Stop the background sync thread."""
        with self._lock:
            self._running = False
        if self._thread:
            self._thread.join(timeout=10)

    def _wd_heartbeat(self):
        """Send heartbeat to watchdog between potentially blocking operations."""
        try:
            from security.node_watchdog import get_watchdog
            wd = get_watchdog()
            if wd:
                wd.heartbeat('sync_engine')
        except Exception:
            pass

    def _sync_loop(self):
        """Background loop: periodically drain sync queue."""
        while self._running:
            time.sleep(self._interval)
            if not self._running:
                break
            self._wd_heartbeat()
            try:
                self._do_sync_drain()
            except Exception as e:
                logger.debug(f"Sync drain error: {e}")
            self._wd_heartbeat()

    def _do_sync_drain(self):
        """Attempt to drain queued items to target."""
        from .models import get_db

        target_url = SyncEngine.parent_tier_url()
        if not target_url:
            return

        if not self.is_connected_to(target_url):
            return

        db = get_db()
        node_id = SyncEngine.canonical_node_id()

        # Adopt rows stamped with a PREVIOUS identity so they can finally
        # drain.  sync_queue is this node's OUTBOUND queue — every row in it
        # is ours by construction — but the drain filters on node_id, so any
        # row written under an older id (legacy key-prefix, or a rotated key)
        # was unreachable forever.  Measured here: 40 rows across three dead
        # prefixes, none matching the current identity.  One idempotent
        # re-stamp fixes the backlog and is a no-op once converged.
        try:
            from .models import SyncQueue
            adopted = db.query(SyncQueue).filter(
                SyncQueue.node_id != node_id,
                SyncQueue.status.in_(['queued', 'failed']),
            ).update({'node_id': node_id}, synchronize_session=False)
            if adopted:
                logger.info(
                    "Sync: adopted %d queued row(s) from a previous node "
                    "identity into %s", adopted, node_id)
                db.commit()
        except Exception as e:
            db.rollback()
            logger.debug(f"Sync queue re-stamp skipped: {e}")

        try:
            result = self.drain_queue(db, node_id, target_url, self._batch_size)
            if result['sent'] > 0:
                logger.info(f"Sync: drained {result['sent']} items to {target_url}")
            db.commit()
        except Exception as e:
            db.rollback()
            logger.debug(f"Sync drain error: {e}")
        finally:
            db.close()

        # After the queue's drain, so nothing here can stop it.
        self._resend_agents_of_signed_in_account(target_url)

    def _resend_agents_of_signed_in_account(self, target_url):
        """Re-send the finished agents of the account signed in on this node
        that are not on central's list (resend_unsettled_agents), once per
        account per process, on the first drain tick its parent answers.

        The account is HEVOLVE_OWNER_USER_ID, which a desktop's sign-in and
        sign-out set (Nunba sync_owner_identity_env), so a sign-in after boot
        is picked up on the next tick.  Nothing starts while this node holds
        no login of that account for ``target_url`` (central_login_for: a
        cloud id, a central's origin, a node that is not central), and the
        account is then tried again on a later tick.  Off this loop's
        thread: each agent is up to three calls to central."""
        from integrations.agent_engine.capability_setup import setup_owner
        owner = setup_owner()
        if not owner or owner in self._agents_resent_for:
            return
        if not central_login_for(owner, target_url):
            return
        self._agents_resent_for.add(owner)
        from core.platform_paths import get_recipe_prompts_dir
        threading.Thread(target=resend_unsettled_agents,
                         args=(get_recipe_prompts_dir(), owner),
                         name=f'agent-resend-{owner}', daemon=True).start()

    @staticmethod
    def parent_tier_url() -> str:
        """Canonical parent-tier node URL this node syncs UP to — central, else
        regional (empty on a flat/standalone node).  SINGLE resolver shared by
        the drain loop (_do_sync_drain) and federation's C4 content-retrieval
        fallback, so "where is my parent" has one source, not two.

        Env always wins (explicit operator config).  When neither env var is
        set — every flat desktop install — fall back to the first LIVE genesis
        central (core.superadmins.resolve_reachable_central).  Measured
        2026-08-07: queue_entity had been gating+queuing public posts on every
        install while this returned '' fleet-wide, so nothing ever drained;
        central's sync ingress (/api/social/hierarchy/sync via azurekong)
        answers 200 and was simply never dialed.  Offline installs still get
        '' (resolver returns '' when no central answers) and keep their exact
        prior no-parent behaviour."""
        explicit = (os.environ.get('HEVOLVE_CENTRAL_URL', '')
                    or os.environ.get('HEVOLVE_REGIONAL_URL', ''))
        if explicit:
            return explicit
        try:
            from core.superadmins import resolve_reachable_central
            return resolve_reachable_central()
        except Exception:
            return ''

    @staticmethod
    def get_queue_stats(db, node_id: str) -> Dict:
        """Get sync queue statistics for a node."""
        from .models import SyncQueue

        queued = db.query(SyncQueue).filter_by(
            node_id=node_id, status='queued').count()
        in_progress = db.query(SyncQueue).filter_by(
            node_id=node_id, status='in_progress').count()
        completed = db.query(SyncQueue).filter_by(
            node_id=node_id, status='completed').count()
        failed = db.query(SyncQueue).filter_by(
            node_id=node_id, status='failed').count()

        return {
            'queued': queued,
            'in_progress': in_progress,
            'completed': completed,
            'failed': failed,
            'total_pending': queued + in_progress,
        }


def recipe_sync_route(user_id):
    """Where this node syncs an agent's recipe bundle, and as whom:
    ``(base_url, bearer)`` for core.recipe_sync's push_recipe/pull_recipe.

    base_url is this node's parent (SyncEngine.parent_tier_url), '' on
    central, which has none.  bearer is the login this node holds for its
    account ``user_id``: that users row's api_token, where a desktop's
    sign-in stores the person's Hevolve token (Nunba /api/storage/set).
    Central proves that token with Kong (security.middleware.
    _admit_hevolve_login), so the bundle is stored as that person's.

    The token is a person's credential, so it goes only where it can be
    proven and nowhere else (review rv_fcaee, must-fix 2): to a central,
    never a regional parent, and only for an account central numbers.  That
    rule is central_login_for's; its origin half, is_central_origin, also
    decides where Nunba's cloud-agent turn may send a bearer.
    """
    from security.key_delegation import get_node_tier
    if get_node_tier() == 'central':
        return '', ''
    base = SyncEngine.parent_tier_url()
    return base, central_login_for(user_id, base)


def central_login_for(user_id, url):
    """The Hevolve login this node holds for account ``user_id``, to send
    to ``url``; '' when it may not go there.

    The login is that users row's api_token, where a desktop's sign-in
    stores the person's Hevolve token (Nunba /api/storage/set); central
    proves it with Kong (security.middleware._admit_hevolve_login).  It is
    a person's credential, so it goes only where it can be proven: to a
    central (is_central_origin), for an account central numbers -- a cloud
    id, ASCII digits only (any other users row, a uuid, holds this node's
    own token, not a Hevolve login) -- and only from a node that is not
    central itself.  The login is never logged, nor the URL.

    A central address with whitespace or a control character in it (a
    HEVOLVE_CENTRAL_URL, HEVOLVE_REGIONAL_URL or HEVOLVE_CENTRAL_DB_URL
    pasted with a newline) is refused like any other non-central, and that
    is said in the log, naming the setting that supplied it: it is a setting
    to fix, not a parent that is meant to get no login.  Said once per
    process per setting (every sync reads it again).
    """
    user_id = str(user_id or '')
    if not (user_id.isascii() and user_id.isdigit()):
        return ''
    mismatch = central_origin_mismatch(url)
    if mismatch:
        if mismatch == 'characters':
            setting = _setting_that_names(url)
            if setting not in _whitespace_said:
                _whitespace_said.add(setting)
                logger.warning(
                    "the login of account %s is not sent: %s has whitespace "
                    "or a control character in it", user_id,
                    setting or 'the address it was to go to')
        return ''
    from security.key_delegation import get_node_tier
    if get_node_tier() == 'central':
        return ''
    try:
        from .models import User, db_session
        with db_session(commit=False) as db:
            row = db.query(User).filter(User.id == user_id).first()
            return (row.api_token or '') if row else ''
    except Exception:
        logger.warning("the stored login of account %s could not be read; "
                       "nothing is sent for it", user_id, exc_info=True)
        return ''


#: The settings central_login_for has already said have whitespace in them
#: (None for an address no setting supplied): once per process each.
_whitespace_said = set()

#: The settings a central address central_login_for is handed comes from:
#: the parent (SyncEngine.parent_tier_url) and the agent list's DB
#: (core.config_cache.get_central_db_url).
_ADDRESS_SETTINGS = ('HEVOLVE_CENTRAL_URL', 'HEVOLVE_REGIONAL_URL',
                     'HEVOLVE_CENTRAL_DB_URL')


def _setting_that_names(url):
    """The setting whose value ``url`` is (a trailing / aside), or None."""
    url = str(url or '').rstrip('/')
    for name in _ADDRESS_SETTINGS:
        value = os.environ.get(name)
        if value and value.rstrip('/') == url:
            return name
    return None


def is_central_origin(url):
    """True when ``url`` is served by a central: its origin is the origin
    of one of HARTOS's genesis centrals (core.superadmins.ALL_CENTRAL_URLS,
    the list resolve_reachable_central picks from) or of the operator's
    HEVOLVE_CENTRAL_URL.  The path is not the server, so it is not read.

    Decided from the parsed URL (_origin), never its text: a central named
    in the path or in userinfo, or a look-alike host, is not one.  Why a URL
    is not one is central_origin_mismatch's answer."""
    return central_origin_mismatch(url) == ''


def central_origin_mismatch(url):
    """'' when ``url`` is served by a central (is_central_origin); else the
    one word for what about it is not a central's, for a log line or a
    miss reason that must never carry the URL itself: 'characters'
    (whitespace or a control character in it), 'userinfo', 'scheme' (a
    central's host on another scheme), 'port' (a central's host and scheme
    on another port) or 'host'."""
    from core.superadmins import ALL_CENTRAL_URLS
    origin, why = _origin(url)
    if origin is None:
        return why
    configured = os.environ.get('HEVOLVE_CENTRAL_URL', '')
    known = [o for o, _why in (_origin(c) for c in (*ALL_CENTRAL_URLS, configured)
                               if c) if o]
    if origin in known:
        return ''
    same_host = [o for o in known if o[1] == origin[1]]
    if not same_host:
        return 'host'
    if not any(o[0] == origin[0] for o in same_host):
        return 'scheme'
    return 'port'


#: The port a scheme's URL means when it names none.
_DEFAULT_PORTS = {'http': 80, 'https': 443}


def _origin(url):
    """``((scheme, host, port), '')`` of an http(s) ``url``, or ``(None,
    why)`` when it has no origin a credential may be sent to, ``why`` being
    central_origin_mismatch's word for what is wrong with it.

    The scheme is the URL's own: an https central is not reached over http,
    as the exact-URL rule this replaces held.  Hosts compare without case,
    and one trailing dot (the DNS root) is the same host; two are no host.
    A scheme's default port written out is the same as none; any other
    port is its own origin, so a central on it is one only when its URL
    names that port.  A URL carrying userinfo (anything before an @ in the
    authority) has no origin, whichever side of the @ names a central.

    A URL holding whitespace or a control character anywhere has no origin
    either: urlsplit cleans some of them away (a tab or newline inside the
    host, leading spaces), so the URL it judged would not be the text a
    caller then sends.  Refused rather than cleaned, so the URL approved is
    always the URL called.
    """
    from urllib.parse import urlsplit
    url = str(url or '')
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f for c in url):
        return None, 'characters'
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = parts.hostname or ''
    except ValueError:      # a bracketed host that is no IPv6 address
        return None, 'host'
    try:
        port = parts.port
    except ValueError:      # a port that is no number, or out of range
        return None, 'port'
    if '@' in parts.netloc:
        return None, 'userinfo'
    if scheme not in _DEFAULT_PORTS:
        return None, 'scheme' if url else 'host'
    if host.endswith('.'):
        host = host[:-1]
    if not host or host.endswith('.'):
        return None, 'host'
    return (scheme, host, _DEFAULT_PORTS[scheme] if port is None else port), ''


def list_agent_on_central(record, user_id, login):
    """Put a finished agent in its creator's agent list on central -- the
    list the phone reads (Hevolve_Database /getprompt_userid) -- and return
    the id central gave it, or None.

    The row goes WITHOUT a prompt id: a desktop id (11-13 digits) fits
    neither central's prompt.prompt_id (int(11)) nor the phone's Integer
    (measured 2026-11-20), so central's createpromptlist numbers it, and a
    later send finds the same row by name and account.  It stays in
    Creation Mode until its bundle is stored (mark_agent_ready_on_central).
    The call carries the creator's login; Kong checks it on /db.  Nothing
    is sent for an account central does not number or a login this node
    does not hold.  sync_agent_to_parent passes only the login
    central_login_for gives for this URL (get_central_db_url)."""
    try:
        account = int(str(user_id))
    except (TypeError, ValueError):
        return None
    name = str(record.get('name') or '').strip()
    goal = str(record.get('goal') or '').strip()
    if not login or not name or not goal:
        return None
    from core.config_cache import get_central_db_url
    from core.http_pool import pooled_post
    base = (get_central_db_url() or '').rstrip('/')
    if not base:
        return None
    headers = {'Authorization': f'Bearer {login}'}
    row = {'name': name, 'prompt': goal, 'user_id': account,
           'is_active': True, 'image_url': record.get('image_url') or ''}
    # The creator's public/private choice (hart_intelligence_entry
    # _stamp_agent_public), when the record names one.  Central's row is
    # public by default (Hevolve_Database Prompt.is_public); its list call
    # keeps this once its createprompt2 schema carries is_public.
    if isinstance(record.get('is_public'), bool):
        row['is_public'] = record['is_public']
    try:
        resp = pooled_post(f'{base}/createpromptlist',
                           json={'listprompts': [row]}, headers=headers,
                           timeout=(3, 10))
        if not 200 <= resp.status_code < 300:
            logger.warning("agent list: central refused agent %r of account %s "
                           "(status %s)", name, account, resp.status_code)
            return None
        ids = (resp.json() or {}).get('prompt_ids') or []
        central_id = int(ids[0]) if ids else None
    except Exception as e:
        logger.warning("agent list: agent %r of account %s not listed: %s",
                       name, account, type(e).__name__)
        return None
    return central_id


#: Central's prompt.prompt_id is a MySQL INT: an id past this is a desktop
#: id (11-13 digits, list_agent_on_central), never one of central's rows.
_CENTRAL_PROMPT_ID_MAX = 2147483647

#: The largest id a phone that reads 64-bit ids holds (a Java/Kotlin Long).
_PHONE_LONG_ID_MAX = 2 ** 63 - 1


def _prompt_id_up_to(prompt_id, most) -> Optional[int]:
    """``prompt_id`` as an int from 1 to ``most``, else None: no number at
    all (an agent saved under a UUID), or past what the reader holds."""
    try:
        pid = int(str(prompt_id))
    except (TypeError, ValueError):
        return None
    return pid if 0 < pid <= most else None


def central_prompt_id(prompt_id) -> Optional[int]:
    """``prompt_id`` as an int when it can be one of central's ids (1 ..
    _CENTRAL_PROMPT_ID_MAX), else None: a desktop id, or no number at all.
    A phone reads prompt_id as that same 32-bit int (Android
    CustomChatViewResponse), so its list is held to it too (get_prompts)."""
    return _prompt_id_up_to(prompt_id, _CENTRAL_PROMPT_ID_MAX)


def phone_reads_big_ids(device_public_key) -> bool:
    """Whether the phone holding ``device_public_key`` said, in the signed
    HELLO its device link was opened with, that it reads agent ids as 64-bit
    numbers (link.capabilities['prompt_id_bits'] == 64, #346).

    The link is the one that key opened: its peer_id is the key's
    consent_service.device_fingerprint, the key the API gate verified for
    the request (g.device_public_key).  So a call over the LAN with the
    device token reads the same as a call over the link.  Nothing the
    request itself says counts.  No key, no link, any other value, or a
    lookup that fails: False, the 32-bit list."""
    if not device_public_key:
        return False
    try:
        from core.peer_link.link_manager import get_link_manager
        from integrations.social.consent_service import device_fingerprint
        link = get_link_manager().get_device_link(device_fingerprint(device_public_key))
        capabilities = getattr(link, 'capabilities', None)
    except Exception as e:
        # A failed lookup is a real failure (the phone gets the 32-bit list),
        # so it is seen, as mobile_adapter's lookup failure is (rv_346 F1).
        # Every agent list a phone asks for looks it up, so a lookup that
        # keeps failing warns once, with its traceback, and is then counted
        # until one works (rv_346b Finding A).
        log_repeated_failure(logger, ('phone_link_lookup',), e,
                             "agent list: the phone's device link was not read",
                             'it gets the 32-bit list')
        return False
    failure_cleared(('phone_link_lookup',))
    return isinstance(capabilities, dict) and capabilities.get('prompt_id_bits') == 64


def one_card_per_agent(prompts, id_of=lambda row: row.get('prompt_id')) -> list:
    """``prompts`` with each agent once, under this node's own id.

    An agent made on this node keeps its own id here, and central lists it
    under the row central numbered for it (list_agent_on_central): two rows,
    one agent.  The row sync recorded as an agent's central copy
    (core.recipe_sync.recorded_central_ids, kept by push_recipe) is left
    out when that agent is listed too; a row whose recorded id is its own
    id stays.  Nothing is matched by name.  ``id_of`` reads a row's id: a
    page row's ``prompt_id`` by default, ``lambda row: row[0]`` for the
    ``(prompt_id, record)`` pairs of core.prompt_files.local_agent_prompts.

    The lists that pass here: the page's /prompts and /prompts/public,
    Nunba's /agents/sync (the page merges it into its list by prompt_id), a
    phone that said it reads 64-bit ids (agents_for_phone), the agents an
    agent may ask (agentic_router._agents_a_person_may_ask), the router's
    agent catalogue (agentic_router._build_agent_catalog) and MCP
    list_agents (#346 forward fix, rv_346).  A2A discovery
    (google_a2a.dynamic_agent_registry) does not: peers know central's id,
    so leaving it out there is the owner's decision."""
    from core.recipe_sync import recorded_central_ids
    recorded = recorded_central_ids()
    if not recorded:
        return prompts
    listed = {str(id_of(p)) for p in prompts}
    copies = {central for own, central in recorded.items()
              if own in listed and central != own}
    return [p for p in prompts if str(id_of(p)) not in copies]


def agents_for_phone(prompts, device_public_key) -> list:
    """The agent list a person's phone gets (get_prompts' device branch):
    the rows whose id the phone can hold, by the width its HELLO declared.

    A phone that reads 64-bit ids (phone_reads_big_ids) gets each agent once
    (one_card_per_agent), up to a Long.  Any other phone gets the rows a
    32-bit int holds (central_prompt_id): one desktop id failed its whole
    list (review of 07a6d6307, F1).  An id that is no number (an agent saved
    under a UUID) fails either phone's list, so neither gets it."""
    if not phone_reads_big_ids(device_public_key):
        return [p for p in prompts if central_prompt_id(p.get('prompt_id')) is not None]
    return [p for p in one_card_per_agent(prompts)
            if _prompt_id_up_to(p.get('prompt_id'), _PHONE_LONG_ID_MAX) is not None]


def _central_row_of(prompt_id, account, login):
    """``prompt_id`` as an int when central's prompt list already holds it
    as ``account``'s row (core.recipe_sync.central_prompt_row), else None.
    A desktop id is not asked about; a row of another account, no row, or a
    store that cannot be read is None, and the agent is listed as before."""
    pid = central_prompt_id(prompt_id)
    if pid is None:
        return None
    from core.recipe_sync import central_prompt_row
    row = central_prompt_row(pid, bearer=login)
    if row is None or str(row.get('user_id')) != str(account):
        return None
    logger.info("recipe sync: agent %s is already central's row for account "
                "%s; its bundle goes there", pid, account)
    return pid


def mark_agent_ready_on_central(central_id, login):
    """Take a listed agent out of Creation Mode on central
    (update_agent_prompt), as CREATE's completion does for every agent
    (create_recipe.update_agent_creation_to_db), with the creator's login.
    True when central took it."""
    from core.config_cache import get_central_db_url
    from core.http_pool import pooled_patch
    base = (get_central_db_url() or '').rstrip('/')
    if not (base and login and central_id is not None):
        return False
    try:
        done = pooled_patch(
            f'{base}/update_agent_prompt?prompt_id={central_id}',
            headers={'Authorization': f'Bearer {login}'}, timeout=(3, 10))
        if 200 <= done.status_code < 300:
            return True
        logger.warning("agent list: agent %s stays in Creation Mode on "
                       "central (status %s)", central_id, done.status_code)
    except Exception as e:
        logger.warning("agent list: agent %s stays in Creation Mode on "
                       "central: %s", central_id, type(e).__name__)
    return False


def sync_agent_to_parent(prompts_dir, prompt_id, record, force=False):
    """Send a finished agent to this node's parent, as its creator: its row
    in the creator's agent list on central (the row central already numbers
    for it, _central_row_of, else a new one, list_agent_on_central), then
    its recipe bundle to the parent HARTOS under that row's id
    (core.recipe_sync.push_recipe).  The one path for both CREATE's
    completion (create_recipe.update_agent_creation_to_db) and re-sending
    an agent made before this worked (``force=True``).

    The agent leaves Creation Mode on central only once its bundle is
    stored (mark_agent_ready_on_central): a refused push leaves no
    finished-looking agent without a recipe on the phone's list (review
    rv_fcaee, must-fix 3).  A local-only agent (decision U4(c);
    marketing_tools.is_local_only, e.g. her Reel Studio agent) sends
    nothing.  True when the parent stored the bundle.

    An agent whose files have not changed since a send that was stored and
    settled is not sent again (core.recipe_sync.settled_since_last_push):
    every finish used to list it on central once more (review rv_e97b of
    fcaee0425).  ``force`` sends it anyway.

    "Its creator" is the account the agent belongs to
    (core.prompt_files.agent_account): the owner who adopted it
    (adopt_agent), else the account that built it."""
    from core.prompt_files import agent_account
    from core.recipe_sync import (
        note_settled, push_recipe, settled_since_last_push)
    from integrations.agent_engine.marketing_tools import is_local_only
    record = record or {}
    if is_local_only(record.get('goal_tags')):
        logger.info("recipe sync: agent %s is local-only; nothing of it is "
                    "sent", prompt_id)
        return False
    if not force and settled_since_last_push(prompts_dir, prompt_id):
        logger.debug("recipe sync: agent %s unchanged since it was stored "
                     "and listed; nothing sent", prompt_id)
        return True
    creator = agent_account(record)
    parent, login = recipe_sync_route(creator)
    # The agent list is central's DB, a URL of its own that
    # HEVOLVE_CENTRAL_DB_URL may point anywhere: the login goes there only
    # by the same rule, central_login_for of that URL.
    from core.config_cache import get_central_db_url
    list_login = central_login_for(creator,
                                   (get_central_db_url() or '').rstrip('/'))
    central_id = None
    if parent and login and list_login:
        # An agent central already numbers for this account (the phone's
        # own row, built here under its id) keeps that id: its bundle goes
        # there and the row leaves Creation Mode.  Walk 11-23: row 82 built
        # here was listed again as 345, and 82 stayed in Creation Mode.
        central_id = _central_row_of(prompt_id, creator, list_login)
        if central_id is None:
            central_id = list_agent_on_central(record, creator, list_login)
    if central_id is None:
        logger.warning("recipe sync: agent %s is not on central's list "
                       "(parent=%s, login held=%s, login for the list=%s); "
                       "its bundle is not sent", prompt_id, bool(parent),
                       bool(login), bool(list_login))
    stored = push_recipe(prompts_dir, prompt_id, user_id=creator,
                         central_url=parent if central_id is not None else '',
                         bearer=login, force=force, as_prompt_id=central_id)
    if (stored and central_id is not None
            and mark_agent_ready_on_central(central_id, list_login)):
        note_settled(prompt_id)
    return stored


def resend_unsettled_agents(prompts_dir, user_id):
    """Send account ``user_id``'s finished agents that are not settled on
    central through sync_agent_to_parent with ``force=True``, and return
    ``[(prompt_id, stored)]`` for the agents sent.

    CREATE's completion sends an agent since fcaee0425 (11-20), and nothing
    sent the ones finished before it: walk 11-23, "Singing Agent Rhyme and
    Sing Along" (built 10-30) was never on the phone's list.

    Only the agents that are ``user_id``'s (core.prompt_files
    .agent_account: built by it, or adopted by it through adopt_agent), and
    sync_agent_to_parent sends each as that account, with that account's
    own login (central_login_for), so another account's agent never goes.
    Finished: every flow of the record has its flow recipe on disk
    (core.flow_recipe_optimizer.recipe_exists, the file
    create_recipe.all_flows_completed waits for).  Not settled:
    core.recipe_sync.settled_since_last_push.  Idempotent: a settled agent
    is not sent again, and central's list takes a re-sent agent as its
    existing row (createpromptlist matches name and account)."""
    from core.flow_recipe_optimizer import recipe_exists
    from core.prompt_files import agent_account, local_agent_prompts
    from core.recipe_sync import settled_since_last_push
    user_id = str(user_id or '')
    agents = local_agent_prompts(prompts_dir)
    faces_from_central_copies(agents, user_id)
    sent = []
    for prompt_id, record in agents:
        if agent_account(record) != user_id:
            continue
        flows = record.get('flows') or []
        if not flows or not all(recipe_exists(prompt_id, flow, prompts_dir)
                                for flow in range(len(flows))):
            continue
        if settled_since_last_push(prompts_dir, prompt_id):
            continue
        try:
            stored = sync_agent_to_parent(prompts_dir, prompt_id, record,
                                          force=True)
        except Exception as e:
            logger.warning("agent list: agent %s of account %s was not "
                           "re-sent: %s", prompt_id, user_id,
                           type(e).__name__)
            stored = False
        sent.append((prompt_id, stored))
    if sent:
        logger.info("agent list: re-sent %d finished agent(s) of account %s "
                    "that were not on central's list; %d stored",
                    len(sent), user_id, sum(1 for _p, ok in sent if ok))
    return sent


#: How long faces_from_central_copies waits for the face writer to be loaded
#: (the entry module still importing at boot), and how often it looks.
WRITER_WAIT_S = 300.0
WRITER_POLL_S = 10.0


def faces_from_central_copies(agents, user_id):
    """Give each of account ``user_id``'s agents that has no face the face its
    central copy here has, and return the ids given one.  ``agents`` is
    local_agent_prompts' ``[(prompt_id, record)]``; a record given a face is
    updated in it too.

    The central copy is the row sync recorded for the agent
    (core.recipe_sync.recorded_central_ids), pulled back beside the original.
    The list shows the original only (one_card_per_agent, #346).  On 6 Dec
    the faces were put on ten such copies (344, 347-355), and the list showed
    their originals with the stock face (#219; owner 10 Dec: "sync not syncing
    avatar and idle video?").

    This covers only the case with no conflict: the copy has a face, the
    original has none, and both are the account's.  A face the original
    already has is never replaced here.  Which face wins when both have one
    waits for the owner's answer: it needs a face change time, the person who
    set it and an enforced flag, which no record holds yet.  The face is
    written by the one writer of a face onto an agent's record already here
    (hart_intelligence_entry._restamp_agent_face), reached through
    core.safe_hartos_attr.  The pass runs once per account per process
    (SyncEngine._resend_agents_of_signed_in_account), on its own thread, and
    may start before the entry module has finished loading: it waits for the
    writer up to WRITER_WAIT_S, and with none by then nothing is written until
    the next start of this process (review of #219, finding 1)."""
    from core.prompt_files import agent_account
    from core.recipe_sync import recorded_central_ids
    from core.teacher_avatar import avatar_id_from
    user_id = str(user_id or '')
    pairs = recorded_central_ids()
    if not pairs:
        return []
    by_id = {str(pid): record for pid, record in agents}
    given = []
    restamp = None
    for own, central in pairs.items():
        original, copy = by_id.get(own), by_id.get(central)
        if (original is None or copy is None or own == central
                or agent_account(original) != user_id
                or agent_account(copy) != user_id
                or avatar_id_from(original.get('teacher_avatar_id')) is not None):
            continue
        face = avatar_id_from(copy.get('teacher_avatar_id'))
        if face is None:
            continue
        if restamp is None:
            from core.safe_hartos_attr import safe_hartos_attr
            waited = 0.0
            restamp = safe_hartos_attr('_restamp_agent_face')
            while restamp is None and waited < WRITER_WAIT_S:
                time.sleep(WRITER_POLL_S)
                waited += WRITER_POLL_S
                restamp = safe_hartos_attr('_restamp_agent_face')
            if restamp is None:
                logger.warning("agent faces: the face writer was not loaded "
                               "after %.0f s; no face given from a central "
                               "copy until the next start", waited)
                return given
        try:
            if restamp(own, face):
                original['teacher_avatar_id'] = face
                given.append(own)
        except Exception as e:
            logger.warning("agent faces: agent %s was not given face %s from "
                           "its central copy %s: %s", own, face, central,
                           type(e).__name__)
    if given:
        logger.info("agent faces: %d agent(s) of account %s given the face "
                    "their central copy has: %s", len(given), user_id,
                    ', '.join(given))
    return given


def adopt_agent(prompts_dir, prompt_id):
    """Make agent ``prompt_id``, built on this desktop by another local
    account, the agent of the account signed in here (HEVOLVE_OWNER_USER_ID):
    its record gets ``adopted_by``, which core.prompt_files.agent_account
    reads before ``creator_user_id``.  creator_user_id is kept, so who built
    it stays on file, and removing the field undoes the adoption.  On the
    owner's word only (2026-11-23: "yes adopt", for one agent,
    1794540972213).

    Returns '' when the agent is the owner's (adopted now, adopted before,
    or built by them), else why it is not adopted; nothing is written then:
      * nobody is signed in on this desktop;
      * the id names no agent record here;
      * another account adopted it;
      * another Hevolve account built it (a cloud id: another person);
      * a phone on this desktop is allowed as the account that built it
        (#306: that phone acts here as its own account, so its agents stay
        its own), or the consent store that says so cannot be read."""
    import json
    import re
    from core.file_cache import atomic_json_write
    from core.prompt_files import agent_account
    from integrations.agent_engine.capability_setup import setup_owner
    owner = setup_owner()
    pid = str(prompt_id or '')
    if not owner:
        return (f"agent {pid} is not adopted: nobody is signed in on this "
                f"desktop (HEVOLVE_OWNER_USER_ID is empty)")
    if not re.fullmatch(r'[A-Za-z0-9-]+', pid):
        return f"agent {pid!r} is not adopted: that is not an agent id"
    path = os.path.join(prompts_dir, f'{pid}.json')
    try:
        with open(path, encoding='utf-8') as f:
            record = json.load(f)
    except FileNotFoundError:
        return f"agent {pid} is not adopted: there is no record of it here"
    except (OSError, ValueError) as e:
        return (f"agent {pid} is not adopted: its record could not be read "
                f"({type(e).__name__})")
    if not isinstance(record, dict):
        return f"agent {pid} is not adopted: its record is not an agent"
    if agent_account(record) == owner:
        return ''
    adopter = str(record.get('adopted_by') or '')
    if adopter:
        return (f"agent {pid} is not adopted: account {adopter} adopted it, "
                f"and it is not taken from them")
    builder = str(record.get('creator_user_id') or '')
    if builder.isascii() and builder.isdigit():
        return (f"agent {pid} is not adopted: Hevolve account {builder} "
                f"built it, another person's account, not this desktop's "
                f"owner {owner}")
    try:
        from .models import UserConsent, db_session
        with db_session(commit=False) as db:
            phone = db.query(UserConsent.id).filter(
                UserConsent.user_id == owner,
                UserConsent.consent_type == 'device_access',
                UserConsent.paired_user_id == builder,
                UserConsent.granted == True,  # noqa: E712 (SQL)
                UserConsent.revoked_at.is_(None),
            ).first()
    except Exception as e:
        return (f"agent {pid} is not adopted: whether a phone on this desktop "
                f"is allowed as account {builder} could not be read "
                f"({type(e).__name__})")
    if phone is not None:
        return (f"agent {pid} is not adopted: a phone on this desktop is "
                f"allowed as account {builder}, which built it, and that "
                f"phone's agents stay its own")
    record['adopted_by'] = owner
    atomic_json_write(path, record)
    logger.info("agent %s (built by account %s) is now account %s's",
                pid, builder or '<none>', owner)
    return ''


# ── Unified sync registry (the single source of truth) ───────────────────────
# Each syncable entity is ONE SyncEntity.  The receiver dispatch + (later phases)
# the producer + real-time transport all read from here — never an if/elif
# ladder or a second producer.  P1: the 3 existing entities; gate/serialize/
# topic land in P2+.  Op names are the existing wire ops (backward-compatible).
# Producer-side gate/serialize/match per entity — REUSE the canonical helpers
# (privacy.is_public, federation._outbox_message/_agent_message,
# ConsentService.check_consent), lazy-imported so the registry has no import-time
# cycle.  queue_entity drives off these; there is no second producer.
def _post_gate(db, obj, demander):
    from .privacy import is_public
    return is_public((obj or {}).get('privacy'))


def _post_serialize(db, obj):
    from .federation import federation
    return federation._outbox_message(obj)


def _agent_gate(db, obj, demander):
    # An agent its creator made private is offered to no one, whatever the
    # owner's public_exposure consent (on whenever autonomous marketing is):
    # core.prompt_files.made_private, from Nunba's create form.  Read where the
    # savers write (get_recipe_prompts_dir, the one resolver, as
    # hart_intelligence_entry PROMPTS_DIR).
    try:
        from core.platform_paths import get_recipe_prompts_dir
        from core.prompt_files import made_private
        if made_private(get_recipe_prompts_dir(), getattr(obj, 'agent_id', None)):
            return False
    except ImportError as e:
        logger.debug("agent gate: the private-agent check is unavailable: %s", e)
    from .consent_service import ConsentService
    return ConsentService.check_consent(
        db, getattr(obj, 'owner_id', None), 'public_exposure')


def _agent_serialize(db, obj):
    from .federation import federation
    return federation._agent_message(db, obj)


def _community_model():
    from .models import Community
    return Community


def _community_gate(db, obj, demander):
    # public communities replicate (discoverable); private stay local
    return not getattr(obj, 'is_private', False)


def _community_serialize(db, obj):
    from .federation import federation
    return federation._entity_message(db, 'community', obj.to_dict())


def _membership_model():
    from .models import CommunityMembership
    return CommunityMembership


def _membership_gate(db, obj, demander):
    # sync membership of PUBLIC communities only (private membership is private)
    from .models import Community
    c = db.query(Community).filter_by(
        id=getattr(obj, 'community_id', None)).first()
    return bool(c) and not c.is_private


def _membership_serialize(db, obj):
    from .federation import federation
    return federation._entity_message(db, 'community_membership', obj.to_dict())


def _encounter_model():
    from .models import Encounter
    return Encounter


# Encounters are PII (who met whom) AND carry precise location (lat/lng).
# Central replication is OFF unless the user opts in via cloud_egress consent,
# and the LOCATION fields (lat/lng/location_label) are NEVER synced.
_ENCOUNTER_SYNC_FIELDS = ['user_a_id', 'user_b_id', 'context_type', 'context_id',
                         'encounter_count', 'bond_level', 'is_mutual_aware']


def _cloud_egress_ok(db, user_id) -> bool:
    """Canonical PII-egress gate: True iff ``user_id`` opted into central /
    off-node replication of their private social data.  ONE home for the
    cloud_egress + 'social_sync' scope literal, reused by every PII entity
    (encounter / resonance / friend).  Fail-closed for a missing/None user_id."""
    from .consent_service import ConsentService
    return ConsentService.check_consent(db, user_id, 'cloud_egress',
                                        scope='social_sync')


def _encounter_gate(db, obj, demander):
    # An encounter reveals BOTH parties' social-graph participation, so it leaves
    # the node ONLY if EACH party opted in via cloud_egress consent — fail-closed
    # if either is absent or withheld. (Gating on user_a_id alone — the
    # lexicographic-MIN of the pair, set by record_encounter's sorted() — leaked
    # the OTHER party's participation whenever only the min-id user had consented.)
    a = getattr(obj, 'user_a_id', None)
    b = getattr(obj, 'user_b_id', None)
    return bool(a) and bool(b) and _cloud_egress_ok(db, a) and _cloud_egress_ok(db, b)


def _encounter_serialize(db, obj):
    from .federation import federation
    d = obj.to_dict()
    data = {'id': d.get('id')}
    for f in _ENCOUNTER_SYNC_FIELDS:
        data[f] = d.get(f)          # location columns deliberately excluded
    return federation._entity_message(db, 'encounter', data)


def _resonance_model():
    from .models import ResonanceWallet
    return ResonanceWallet


def _resonance_gate(db, obj, demander):
    # the spark wallet is financial PII — central backup is OFF unless the user
    # opts in via cloud_egress consent (fail-closed)
    return _cloud_egress_ok(db, getattr(obj, 'user_id', None))


def _resonance_serialize(db, obj):
    from .federation import federation
    data = obj.to_dict()            # keyed by user_id; balance fields
    data['updated_at'] = (obj.updated_at.isoformat()
                          if getattr(obj, 'updated_at', None) else None)
    return federation._entity_message(db, 'resonance', data)


def _friend_gate(db, obj, demander):
    # friendships are PII (the social graph) — central backup only with the
    # initiator's cloud_egress consent (fail-closed)
    return _cloud_egress_ok(db, (obj or {}).get('initiator_id'))


def _friend_serialize(db, obj):
    # obj is already the friendship dict (raw-SQL row has no to_dict)
    from .federation import federation
    return federation._entity_message(db, 'friendship', obj)


SYNC_ENTITIES: Dict[str, SyncEntity] = {
    'sync_post': SyncEntity(
        op='sync_post', apply=SyncEngine._handle_sync_post,
        # Identify a post dict by STABLE fields, never 'privacy' — Post.to_dict
        # OMITS that key when privacy is NULL (the default-public case), so a
        # 'privacy' in o match silently dropped EVERY default-public post (all of
        # them when the privacy flag is off). The gate (_post_gate→is_public,
        # where is_public(None)=True) decides public-vs-private.
        match=lambda o: isinstance(o, dict) and 'content_type' in o and 'author_id' in o,
        gate=_post_gate, serialize=_post_serialize,
        owner=lambda o: o.get('author_id')),
    'register_agent': SyncEntity(
        op='register_agent', apply=SyncEngine._handle_sync_agent,
        match=lambda o: getattr(o, 'user_type', None) == 'agent',
        gate=_agent_gate, serialize=_agent_serialize),
    'sync_community': SyncEntity(
        op='sync_community', apply=SyncEngine._handle_sync_community,
        match=lambda o: getattr(o, '__tablename__', None) == 'communities',
        gate=_community_gate, serialize=_community_serialize,
        owner=lambda o: getattr(o, 'creator_id', None)),
    'sync_membership': SyncEntity(
        op='sync_membership', apply=SyncEngine._handle_sync_membership,
        match=lambda o: getattr(o, '__tablename__', None) == 'community_memberships',
        gate=_membership_gate, serialize=_membership_serialize),
    'sync_encounter': SyncEntity(
        op='sync_encounter', apply=SyncEngine._handle_sync_encounter,
        match=lambda o: getattr(o, '__tablename__', None) == 'encounters',
        gate=_encounter_gate, serialize=_encounter_serialize),
    'sync_resonance': SyncEntity(
        op='sync_resonance', apply=SyncEngine._handle_sync_resonance,
        match=lambda o: getattr(o, '__tablename__', None) == 'resonance_wallets',
        gate=_resonance_gate, serialize=_resonance_serialize),
    'sync_friendship': SyncEntity(
        op='sync_friendship', apply=SyncEngine._handle_sync_friendship,
        match=lambda o: isinstance(o, dict) and 'user_a_id' in o and 'status' in o,
        gate=_friend_gate, serialize=_friend_serialize,
        owner=lambda o: o.get('initiator_id')),
    'sync_user': SyncEntity(
        op='sync_user', apply=SyncEngine._handle_sync_user),
}

# The ONE op→handler dispatch the receiver uses: every entity's apply, PLUS the
# non-entity operations (token/blocklist mutations + log-only acks), all
# normalised to a (db, payload) callable so receive_sync_batch stays branchless.
OP_DISPATCH: Dict[str, Callable] = {op: e.apply for op, e in SYNC_ENTITIES.items()}
OP_DISPATCH.update({
    'revoke_token': lambda db, payload: SyncEngine._handle_revoke_token(payload),
    'sync_blocklist': lambda db, payload: SyncEngine._handle_sync_blocklist(payload),
    'update_stats': lambda db, payload: logger.info("Sync: received stats update from child"),
    'register_node': lambda db, payload: logger.info("Sync: received node registration from child"),
    'coding_task_assign': lambda db, payload: logger.info("Sync: received coding task assignment from parent"),
    'coding_submission': lambda db, payload: logger.info("Sync: received coding submission from child"),
})


# Module-level singleton
sync_engine = SyncEngine()
