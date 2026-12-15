"""
AIKeyVault — Thin coordination layer for agent credential management.

PRIVACY RULE: Secrets NEVER leave the node that keeps them.
  - Stored only on the node that asked for them (encrypted vault at
    secrets.enc)
  - NEVER sent on by this node: not over federation, gossip, PeerLink or
    WAMP, not to any other node
  - NEVER included in hive deltas, task payloads, or agent responses
  - Credential endpoints accept connections from localhost ONLY, with ONE
    network path in: the owner's answer to a credential ask from their
    phone (POST /api/social/consent with the ask's request_id and the
    value, consent_api._store_owner_credential).  The phone has no vault of
    its own and the ask may be filed on another node (central runs the
    owner's goals), so the value travels from the phone to the node that
    asked, over the account's own signed-in session.  Owner ruling
    2026-11-22: "Yes it can send password over internet."  What keeps it
    safe: only the node's owner (HEVOLVE_OWNER_USER_ID) may answer, only an
    open credential ask (an answered one is closed), never a node secret,
    the value is read back from the vault before the grant, and it is never
    logged or returned.
  - Hive/idle tasks get API keys STRIPPED (see tool_backends.py)
  - Output is redacted by secret_redactor.py (3-layer defense)
  - Even trusted hive nodes never receive the actual secret value

The user's secrets belong to the user, on the node they gave them to, period.

Delegates ALL storage to SecretsManager (security/secrets_manager.py).
Adds:
  - Channel-specific key namespacing (discord + BOT_TOKEN → DISCORD_BOT_TOKEN)
  - Pending credential request tracking (what agents are waiting for)
  - Boot-time env preloading (config_cache.py contract)
  - store_credential() that persists; os.environ only for a name the
    process reads from it (reads_from_env)
  - is_local_request() gate for credential endpoints

Usage:
    from hartos.ai_key_vault import AIKeyVault
    vault = AIKeyVault.get_instance()
    key = vault.get_tool_key('OPENAI_API_KEY')
    token = vault.get_channel_secret('discord', 'BOT_TOKEN')
"""

import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass, asdict
from typing import Dict, List, Optional

logger = logging.getLogger('hevolve_security')

#: How a stored credential appears to the model: {{secret:NAME}}.  The model
#: only ever sees and writes this alias; resolve_aliases puts the real value
#: in where a tool runs and mask_secrets turns it back into the alias on the
#: way out, so the value never enters the model's context, logs or chat.
SECRET_ALIAS_RE = re.compile(r'\{\{secret:([A-Z0-9_]+)\}\}')

#: A stored value shorter than this is not masked: masking every occurrence
#: of "abc" in tool output would mangle ordinary text.
MIN_MASKED_SECRET_LEN = 4

#: Longest credential name: 'secret:' + the name is a consent scope, and
#: UserConsent.scope holds 100 characters.
MAX_CREDENTIAL_NAME_LEN = 90

#: A rejected login asks the owner again (7f3d5468f), but only this many
#: values per credential within CREDENTIAL_ENTRY_WINDOW_S.  After that the
#: agent is told to stop and tell the user: three wrong entries in a day is
#: a problem for the person, not something another card will fix.
MAX_CREDENTIAL_ENTRIES = 3
CREDENTIAL_ENTRY_WINDOW_S = 24 * 3600

# ═══════════════════════════════════════════════════════════════════════
# Pending credential request tracking
# ═══════════════════════════════════════════════════════════════════════


@dataclass
class PendingCredentialRequest:
    """A credential an agent is blocked waiting for."""
    request_id: str
    key_name: str
    resource_type: str   # api_key | channel_secret | token | config
    channel_type: str
    label: str
    description: str
    used_by: str
    requested_at: float


# ═══════════════════════════════════════════════════════════════════════
# AIKeyVault
# ═══════════════════════════════════════════════════════════════════════

class AIKeyVault:
    """Agent credential vault — delegates storage to SecretsManager."""

    _instance: Optional['AIKeyVault'] = None
    _cls_lock = threading.Lock()

    def __init__(self):
        self._pending: Dict[str, PendingCredentialRequest] = {}
        # Re-entrant: take_back_answer reads the grants left (_granted_names,
        # which takes it too) and removes the answers under one hold.
        self._lock = threading.RLock()
        self._sm = None  # Lazy — loaded on first use
        # Names stored through store_credential this process: with no
        # HEVOLVE_MASTER_KEY the value lives only in this process's vault
        # cache, which cannot say which of its names the owner entered.
        self._stored: set = set()
        # Values another store keeps (Nunba's desktop vault), handed over by
        # hold_credential: memory only, never persisted, never os.environ.
        self._held: Dict[str, str] = {}
        # Each consent answer's write is recorded in the vault itself
        # (_answer_record, under SecretsManager's ANSWER_RECORD_KEY), not
        # here: a revoke after a restart must still find it.
        # Every credential value this process has known -> its name: each
        # value resolve_aliases handed a tool and each value mask_secrets
        # masked.  Keyed by VALUE and never pruned, so masking never shrinks:
        # a revoke during the call, a locked database or an owner who
        # re-enters a different value leaves the old value masked.  A revoked
        # credential's value therefore stays in this process's memory until
        # restart (it was already in os.environ, where the card put it).
        self._resolved: Dict[str, str] = {}
        # Every name ever read as granted; never pruned, for the same reason.
        self._granted_seen: set = set()

    @classmethod
    def get_instance(cls) -> 'AIKeyVault':
        """Thread-safe singleton (matches hart_intelligence:1796 call)."""
        if cls._instance is None:
            with cls._cls_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset(cls):
        """Clear singleton (testing)."""
        cls._instance = None

    # ── Internal ───────────────────────────────────────────────────

    def _secrets_manager(self):
        """Lazy import to avoid circular imports at boot."""
        if self._sm is None:
            from security.secrets_manager import SecretsManager
            self._sm = SecretsManager.get_instance()
        return self._sm

    @staticmethod
    def _resolve_channel_key(channel_type: str, key_name: str) -> str:
        """Resolve channel + key into env-var name.

        ('discord', 'BOT_TOKEN') → 'DISCORD_BOT_TOKEN'
        ('', 'API_KEY')          → 'API_KEY'
        ('slack', 'SLACK_TOKEN') → 'SLACK_TOKEN'  (no double prefix)
        """
        key_upper = key_name.upper()
        if not channel_type:
            return key_upper
        prefix = channel_type.upper() + '_'
        if key_upper.startswith(prefix):
            return key_upper
        return prefix + key_upper

    # ── Retrieval ──────────────────────────────────────────────────

    def get_tool_key(self, key_name: str) -> str:
        """Get a tool/API key: SecretsManager (environment, then its vault),
        then what another store handed over (hold_credential)."""
        return (self._secrets_manager().get_secret(key_name)
                or self._held.get(key_name, ''))

    def unavailable(self) -> str:
        """Why the stored credentials cannot be read
        (SecretsManager.unavailable: the vault is locked or unreadable), or
        ''.  get_tool_key answers '' for a locked vault and for a key that
        was never stored; this tells them apart."""
        return self._secrets_manager().unavailable()

    def get_channel_secret(self, channel_type: str, key_name: str) -> str:
        """Get a channel-specific secret.

        Resolves name then delegates to SecretsManager.
        """
        resolved = self._resolve_channel_key(channel_type, key_name)
        return self._secrets_manager().get_secret(resolved)

    # ── Storage ────────────────────────────────────────────────────

    def store_credential(self, key_name: str, value: str,
                         channel_type: str = '', *,
                         granted_only: bool = False,
                         answered: Optional[dict] = None) -> str:
        """Store a credential in the vault.  It reaches a tool through its
        {{secret:NAME}} alias; it is put in os.environ too only when the
        process reads that name from its environment (reads_from_env).

        ``granted_only``: a value the owner typed on a consent card's
        answer (consent_api._store_owner_credential, the phone's answer).
        Its {{secret:NAME}} alias and owner_credential resolve it only
        while a grant names it (owner_credential_names); get_tool_key and
        SecretsManager.get_secret read the store and are not gated, so the
        write is recorded and taken back (take_back_answer) when its grant
        fails (the caller) or is revoked (consent_service
        announce_revocation), and the vault's value from before the answer
        comes back.  In this process os.environ is updated only where it
        already held this vault's value; persisted (secrets.enc, when
        HEVOLVE_MASTER_KEY is set), unlike hold_credential's, since the
        node that asked has no desktop vault keeping it.  The record of the
        answer is persisted with it, in the same save (_answer_record), so
        after a restart, when preload_env has put a reads_from_env name in
        os.environ like any vault value, a revoke still takes it back out
        of the vault and os.environ.
        Without ``granted_only`` the name counts as the owner's from now on
        (/api/credentials/submit, localhost only, has no grant to stand for
        it) and the record of any answer for it is dropped: the owner's own
        value is not taken back by a later revoke.

        Returns the resolved key name.  A name it refuses (one the process
        holds and this vault did not store, a node secret, or a channel's
        ask for several values, answers_several_values) is answered the same
        way with nothing written: a caller that must know reads the value
        back (get_tool_key).
        """
        from security.secrets_manager import ANSWER_RECORD_KEY
        resolved = self._resolve_channel_key(channel_type, key_name) \
            if channel_type else key_name.upper()
        if answers_several_values(resolved):
            # A channel's card for several values is answered by them, never
            # by one value under its name: refused as the names below are.
            logger.warning("credential %s not stored: it is a channel's ask "
                           "for several values, answered by those values",
                           resolved)
            return resolved

        with self._lock:
            # Replace the process value only when it is ours: unset, or the
            # value this vault stored.  /api/credentials/submit takes any
            # name, and PATH, HTTPS_PROXY or NUNBA_CI must not be replaced.
            current = os.environ.get(resolved)
            ours = (resolved in self._stored
                    or current == self._secrets_manager()._cache.get(resolved))
            # A node secret is refused the same way, held or not: only the
            # node's own vault preload sets it.
            if (current and not ours) or is_node_secret(resolved):
                # Answered as any store is (the resolved name): an error
                # here told a caller the variable exists (secrets review,
                # the F1 oracle).  Nothing is written; the log says why.
                logger.warning("credential %s not stored: the process holds "
                               "it and this vault did not store it", resolved)
                return resolved
            # An answer's write and its record go in one save, so the file
            # never holds the value without the record of it; a save that
            # raises (set_secrets fills the cache, then a disk error) can be
            # taken back from the cache too.  A newest record that is not
            # what the vault holds now was replaced by another writer since:
            # the records under it no longer say what to put back.
            before = self._secrets_manager()._cache.get(resolved)
            record = self._answer_record()
            changes = {resolved: value}
            if granted_only:
                answers = record.setdefault(resolved, [])
                if answers and answers[-1][0] != before:
                    answers.clear()
                # When it was written: take_back_answer(since=) takes back
                # only the write of the answer that is failing.
                answers.append([value, before, current, time.time()])
                changes[ANSWER_RECORD_KEY] = json.dumps(record)
            elif record.pop(resolved, None) is not None:
                changes[ANSWER_RECORD_KEY] = json.dumps(record) if record else None
            # Persist to encrypted vault: with no record to change, the
            # one-entry write every store implements (set_secret).
            try:
                if len(changes) == 1:
                    self._secrets_manager().set_secret(resolved, value)
                else:
                    self._secrets_manager().set_secrets(changes)
            except RuntimeError:
                # HEVOLVE_MASTER_KEY not set: held in memory only
                logger.warning(
                    f"Vault unavailable, holding {resolved} in memory only "
                    "(will not persist across restarts)"
                )

            # The vault holds it (set_secret fills the cache even when it
            # cannot persist); the environment only for a name the process
            # reads from it.  A card entry named NUNBA_CI or HTTPS_PROXY must
            # never become configuration.
            self._secrets_manager()._cache[resolved] = value
            if reads_from_env(resolved) and (current or not granted_only):
                os.environ[resolved] = value
            if not granted_only:
                self._stored.add(resolved)

            # Clear pending request
            self._pending.pop(resolved, None)

        # Whoever set something aside for want of this key puts it back
        # (the name only, never the value).  A consent answer's value
        # (granted_only) is announced once its grant has committed
        # (consent_api.grant_consent), not here: until then it may still be
        # taken back, and a listener told now brought back a voice whose key
        # was gone again a moment later (review rv_4625).
        if not granted_only:
            announce_credential_stored(resolved)

        # Audit log (key name only, never value).  ``answered``: for a value
        # that came with a consent answer, who gave it and how, as the
        # route that took it says (consent_api._answer_record: answered_by,
        # leg, device, node_id, ask).  It is this one event's detail, written
        # here and nowhere else, once per store, through the log's own
        # redaction of sensitive keys.  Never the value, its length or
        # anything worked out from it.
        try:
            from security.immutable_audit_log import get_audit_log
            get_audit_log().log_event(
                'credential_stored',
                actor_id='ai_key_vault',
                action=f'stored credential {resolved}',
                detail=dict(answered) if answered else None,
            )
        except Exception:
            pass

        logger.info(f"Credential stored: {resolved}")
        return resolved

    def hold_credential(self, key_name: str, value: str) -> None:
        """Hold a value another store keeps, so its alias can resolve here:
        Nunba's desktop vault (export_to_env) hands over what the consent
        card stored instead of putting it in os.environ.  In memory only;
        never the environment.  It resolves once the owner's grant names it
        (owner_credential_names)."""
        if (not key_name or not value or is_node_secret(str(key_name))
                or answers_several_values(str(key_name))):
            return
        with self._lock:
            # Beside the SecretsManager cache, not in it: set_secret writes
            # the whole cache to secrets.enc, and Nunba's vault already keeps
            # this value.
            replaced = self._held.get(str(key_name))
            self._held[str(key_name)] = value
        # A value that replaces another was entered again by the owner.  The
        # first hold of a run is the app handing over what it already had
        # (export_to_env at every start): that is not a key arriving, and
        # announcing it would undo, at each start, what was set aside for a
        # key the site refuses.  The card's own store announces a first
        # entry (Nunba vault_store).
        if replaced is not None and replaced != value:
            announce_credential_stored(str(key_name))

    def release_credential(self, key_name: str) -> None:
        """Drop what hold_credential holds for ``key_name``: the store that
        keeps it removed it (Nunba's Providers page, DELETE).  Without this
        the held copy still answered get_tool_key until a restart.  Every
        on_credential_removed listener is told the name, so what was
        brought back for the key is set aside again."""
        with self._lock:
            self._held.pop(str(key_name), None)
        _tell(_REMOVED_LISTENERS, str(key_name), 'removed')

    def _answer_record(self) -> Dict[str, list]:
        """Each name's consent answers (store_credential granted_only),
        oldest first, as [the value it wrote, the vault's value before it,
        os.environ's value before it, when it was written (time.time();
        absent from an answer 4a1649e21 recorded)]: the vault's own entry
        ANSWER_RECORD_KEY, saved with the values, so it outlives a restart.
        A copy; {} when there is none or it cannot be read."""
        from security.secrets_manager import ANSWER_RECORD_KEY
        raw = self._secrets_manager()._cache.get(ANSWER_RECORD_KEY)
        if not raw:
            return {}
        try:
            record = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("the vault's record of consent answers could not be "
                           "read; no answer can be taken back until the next "
                           "answer rewrites it")
            return {}
        return record if isinstance(record, dict) else {}

    def take_back_answer(self, name: str, revoked: bool = False, *,
                         typed: Optional[str] = None,
                         since: Optional[float] = None) -> int:
        """Take back the newest value a consent answer stored for ``name``
        (store_credential granted_only) and put back what it replaced: the
        vault's value before it, or no value when there was none, and
        os.environ's.  A value that was there before the answer (submitted
        on this computer, or one the node already had) therefore stays; a
        value another store keeps (hold_credential) was never in this one.
        The value and the record go to disk in one save (set_secrets), and
        the record is the vault's own (_answer_record), so a take-back after
        a restart finds the answer as one before it does; os.environ then
        loses what preload_env put there from it.

        ``revoked``: a grant of ``name`` was revoked.  Once no grant names
        it any more (_granted_names; when that cannot be read, the revoke
        is taken as the last), every answer still recorded goes, back to
        the value before the first of them.  The grants left are read and
        the answers removed under one hold of the lock, so an answer stored
        meanwhile waits and stays.  An answer stored before that read whose
        grant commits during it is still removed with the rest: its grant
        then names a credential with no value, which asks again.

        ``typed`` and ``since``: an answer that was refused or whose grant
        failed takes back its OWN write only: the newest recorded answer
        must have written ``typed``, at or after ``since`` (time.time()
        taken before that answer's store).  A store the vault refused (the
        process holds the name: the 409) recorded nothing, so the newest
        record is an earlier answer, perhaps a granted one, and it stays
        (review rv4a1: after a restart a 409 took back the earlier granted
        value, from memory and disk).

        Only while the vault still holds what that answer wrote: a value
        another writer stored since is left as it is.  Returns how many
        answers were taken back.  The value stays masked in this process
        (mask_secrets never shrinks).  When the save fails, readers in this
        process stop getting the value, and the log says whether secrets.enc
        still holds it (until a later save succeeds) or never did."""
        from security.secrets_manager import ANSWER_RECORD_KEY
        sm = self._secrets_manager()
        taken = 0
        with self._lock:
            if revoked:
                try:
                    if name in self._granted_names():
                        return 0
                except Exception:
                    logger.warning("credential %s: the grants left could not "
                                   "be read; its answers are taken back",
                                   name, exc_info=True)
            record = self._answer_record()
            if name not in record:
                return 0        # no answer of it on record: nothing to write
            answers = record[name]
            if typed is not None:
                newest = answers[-1] if answers else None
                if (newest is None or newest[0] != typed or (
                        since is not None
                        and (len(newest) < 4 or newest[3] < since))):
                    return 0    # this answer wrote nothing; earlier ones stay
            held = sm._cache.get(name)
            taken_values = []
            while answers:
                value, before, env_before = answers.pop()[:3]
                if held != value:
                    answers.clear()
                    break
                taken_values.append(value)
                held = before
                if os.environ.get(name) == value:
                    # What os.environ held before the answer; after a
                    # restart, what preload_env would have put there.
                    back = env_before or (before if before
                                          and reads_from_env(name) else None)
                    if back:
                        os.environ[name] = back
                    else:
                        os.environ.pop(name, None)
                taken += 1
                if not revoked:
                    break
            if not answers:
                record.pop(name, None)
            changes = {ANSWER_RECORD_KEY: json.dumps(record) if record else None}
            if taken:
                changes[name] = held
            try:
                sm.set_secrets(changes)
            except RuntimeError as e:
                logger.debug("credential %s: no vault key (%s)", name, type(e).__name__)
            except Exception as e:
                # set_secrets changes the cache before it writes the file,
                # so what a tool reads is put back all the same.  What the
                # file holds is said as it is (SecretsManager.on_disk): a
                # value whose own save failed was never on disk.  The type
                # only: a message could carry a value.
                if any(sm.on_disk(name, v) for v in taken_values):
                    where = ("still holds it until a later save succeeds")
                else:
                    where = ("never held it, so nothing of it is on disk")
                logger.warning("credential %s taken back in this process; "
                               "secrets.enc could not be rewritten (%s) and %s",
                               name, type(e).__name__, where)
        if taken:
            self._announce_take_back(name, taken, revoked)
        return taken

    def _announce_take_back(self, name: str, taken: int, revoked: bool) -> None:
        """A take-back's notices, by the credential's NAME only: the log, one
        audit-trail line (security.audit_trail.record, kind 'action'), and,
        for a revoke, every on_credential_removed listener, whether no value
        is left or the one from before the answer is back.  A refused answer
        or a grant that did not stand was never announced (its store is
        announced once its grant commits), so its take-back tells no
        listener."""
        gone = not self.get_tool_key(name)
        why = 'its grant was revoked' if revoked else 'its grant did not stand'
        left = ('no value is left' if gone
                else 'the value from before the answer is back')
        logger.info("credential %s: %d answer(s) taken back (%s); %s",
                    name, taken, why, left)
        try:
            from integrations.agent_engine.capability_setup import setup_owner
            from security.audit_trail import current_request_id, record
            record('action', direction='sys', actor='system',
                   text=f'the value a consent answer stored for {name} was '
                        f'taken back: {why}; {left}',
                   user_id=setup_owner(),
                   request_id=current_request_id(), via='take_back_answer',
                   name=name, answers=taken, outcome=left)
        except Exception:
            logger.warning("credential %s: its take-back was not put on the "
                           "audit trail", name, exc_info=True)
        if revoked:
            _tell(_REMOVED_LISTENERS, name, 'removed')

    # ── Alias (the only form the model sees) ───────────────────────

    def credential_name(self, key_name: str, channel_type: str = '') -> str:
        """The one name a credential goes by: its vault/env key, its alias and
        its consent scope.  Anything outside [A-Z0-9_] becomes '_' so the
        alias always matches SECRET_ALIAS_RE."""
        resolved = self._resolve_channel_key(channel_type, key_name) \
            if channel_type else str(key_name).upper()
        return re.sub(r'[^A-Z0-9_]', '_', resolved)[:MAX_CREDENTIAL_NAME_LEN]

    def alias_for(self, key_name: str, channel_type: str = '') -> str:
        """The {{secret:NAME}} alias the model uses for a stored credential."""
        return '{{secret:' + self.credential_name(key_name, channel_type) + '}}'

    @classmethod
    def _map_strings(cls, value, fn):
        """Apply ``fn`` to every string inside lists, tuples and dicts."""
        if isinstance(value, str):
            return fn(value)
        if isinstance(value, dict):
            return {k: cls._map_strings(v, fn) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(cls._map_strings(v, fn) for v in value)
        return value

    def owner_credential_names(self, strict: bool = False) -> set:
        """The names of the credentials the owner of this computer entered:
        the only names an alias resolves and "is stored" answers for.

        - what store_credential stored this process (/api/credentials/submit,
          localhost only), and
        - what the owner gave on the consent card: a granted, unrevoked
          'credential' row with scope 'secret:NAME' for this computer's owner
          (HEVOLVE_OWNER_USER_ID).  The card puts the value in Nunba's
          desktop vault (/api/vault/store, which exports it to os.environ)
          and only then grants the row.  The row is the durable,
          cross-process record of "the owner entered NAME": it survives a
          restart, the privacy page lists it, and revoking it stops the
          alias resolving.  The value stores stay where they are; this is
          the one answer to WHICH names are the owner's.

        Never "any environment variable": os.environ also holds API keys,
        database URLs and key material nobody entered for an agent, and an
        alias that reached them let a model (or a page it read) put them in
        a tool URL.  A consent lookup that fails counts no grants, unless
        ``strict``: then it raises, for a caller that must tell "the owner
        has none" from "it cannot be told" (channels.agent_tools
        _owner_value_fingerprint).
        """
        names = set(self._stored)
        try:
            names |= self._granted_names()
        except Exception:
            if strict:
                raise
            logger.warning("credential grants could not be read; only "
                           "credentials stored this session resolve",
                           exc_info=True)
        return names

    def _granted_names(self) -> set:
        """The names the owner granted on the consent card, as the consent
        table says now.  Raises when it cannot be read; each name read is
        also added to _granted_seen, which mask_secrets keeps masking."""
        from integrations.agent_engine.capability_setup import setup_owner
        owner = setup_owner()
        if not owner:
            return set()
        from integrations.social.consent_service import (
            CREDENTIAL_SCOPE_PREFIX, ConsentService)
        from integrations.social.models import db_session
        names = set()
        with db_session(commit=False) as db:
            for row in ConsentService.list_consents(db, owner, 'credential'):
                scope = row.scope or ''
                if (row.granted and row.revoked_at is None
                        and scope.startswith(CREDENTIAL_SCOPE_PREFIX)):
                    # The name the vault keeps it under: a scope written
                    # another way ('secret:site_password') names the same
                    # credential, and its grant row stays as the ask had it,
                    # so the ask it answers closes.
                    names.add(self.credential_name(
                        scope[len(CREDENTIAL_SCOPE_PREFIX):]))
        with self._lock:
            self._granted_seen |= names
        return names

    def owner_credential(self, name: str, names=None) -> str:
        """The value of an owner-entered credential, '' for any other name.

        ``names`` is owner_credential_names(), passed by a caller that asks
        about several names at once.
        """
        if name not in (self.owner_credential_names() if names is None
                        else names):
            return ''
        return self.get_tool_key(name)

    def resolve_aliases(self, value):
        """Replace every alias of an owner-entered credential in ``value``
        with the real value.

        Any other alias (a missing credential, or a name that is only an
        environment variable) is left as written, never as an empty string.
        The grant decides resolution only: every value handed out is
        remembered, and mask_secrets masks it from then on.  A consent read
        that fails resolves no granted name (owner_credential_names).
        """
        names = None

        def _real(match):
            nonlocal names
            if names is None:
                names = self.owner_credential_names()
            real = self.owner_credential(match.group(1), names)
            if not real:
                return match.group(0)
            with self._lock:
                self._resolved[real] = match.group(1)
            return real
        return self._map_strings(value, lambda s: SECRET_ALIAS_RE.sub(_real, s))

    @staticmethod
    def _spellings(real: str) -> set:
        """How a value can come back in a tool's text: as written, as
        json.dumps escapes it (the autogen error envelope), and
        percent-encoded (an HTTP client puts the URL in its exception)."""
        from urllib.parse import quote, quote_plus
        return {real, json.dumps(real)[1:-1], quote(real, safe=''),
                quote_plus(real, safe='')}

    def mask_secrets(self, value):
        """Replace every credential value in ``value`` with its alias.

        "Every credential value" is the union of:
          - every value this process has known (_resolved): each value
            resolve_aliases handed a tool and each value masked before;
          - the current value of every name the owner granted, now or at any
            earlier read (_granted_seen), so a card value that reaches tool
            output without an alias (an env dump, a page echoing it) and a
            re-entered value not yet resolved are masked too;
          - what store_credential stored, and the encrypted vault's own.
        The grant read is best-effort: when it fails, only names never seen
        before are missed, and nothing masked before stops being masked.
        Grants gate resolution; masking never shrinks.  Every spelling in
        _spellings is matched, longest first so a credential that contains
        another is masked whole.
        """
        try:
            self._granted_names()
        except Exception:
            logger.warning("credential grants could not be read; masking "
                           "the credentials already known", exc_info=True)
        from security.secrets_manager import ANSWER_RECORD_KEY
        with self._lock:
            names = (set(self._granted_seen) | set(self._stored)
                     | set(self._secrets_manager()._cache)) - {ANSWER_RECORD_KEY}
        for name in names:
            real = self.get_tool_key(name)
            if real:
                with self._lock:
                    self._resolved.setdefault(real, name)
        with self._lock:
            known = dict(self._resolved)
        pairs = []
        for real, name in known.items():
            if len(real) >= MIN_MASKED_SECRET_LEN:
                alias = '{{secret:' + name + '}}'
                pairs.extend((s, alias) for s in self._spellings(real))
        pairs.sort(key=lambda p: -len(p[0]))

        def _mask(text):
            for real, alias in pairs:
                text = text.replace(real, alias)
            return text
        return self._map_strings(value, _mask) if pairs else value

    # ── Boot Preload ───────────────────────────────────────────────

    def preload_env(self) -> int:
        """Load the vault secrets the process reads from its environment
        (reads_from_env) into os.environ.  Any other vault value (a
        credential entered for an agent) stays in the vault and resolves
        through its alias.

        Called at boot BEFORE config_cache runs.
        Skips keys already present in os.environ.
        Returns count of keys loaded.
        """
        from security.secrets_manager import ANSWER_RECORD_KEY
        sm = self._secrets_manager()
        loaded = 0

        # Load from encrypted vault cache; the answer record is no secret
        for key, value in sm._cache.items():
            if key != ANSWER_RECORD_KEY and key not in os.environ and value and (
                    reads_from_env(key) or is_node_secret(key)):
                os.environ[key] = value
                loaded += 1

        # Bundled mode: also check langchain_config.json next to exe
        if getattr(sys, 'frozen', False):
            exe_dir = os.path.dirname(sys.executable)
            config_path = os.path.join(exe_dir, 'langchain_config.json')
            if os.path.exists(config_path):
                try:
                    import json
                    with open(config_path, 'r') as f:
                        bundled = json.load(f)
                    for key, value in bundled.items():
                        if isinstance(value, str) and key not in os.environ and value:
                            os.environ[key] = value
                            loaded += 1
                except Exception as e:
                    logger.warning(f"Failed to load bundled config: {e}")

        if loaded:
            logger.info(f"AIKeyVault preloaded {loaded} secrets into env")
        return loaded

    # ── Pending Request Tracking ───────────────────────────────────

    def add_pending_request(self, key_name: str,
                            resource_type: str = 'api_key',
                            channel_type: str = '',
                            label: str = '',
                            description: str = '',
                            used_by: str = '') -> str:
        """Register a credential as needed-but-missing.

        Deduplicates by resolved key name. Returns request_id.
        """
        resolved = self._resolve_channel_key(channel_type, key_name) \
            if channel_type else key_name.upper()

        with self._lock:
            existing = self._pending.get(resolved)
            if existing:
                existing.requested_at = time.time()
                return existing.request_id

            req = PendingCredentialRequest(
                request_id=uuid.uuid4().hex,
                key_name=resolved,
                resource_type=resource_type,
                channel_type=channel_type,
                label=label or resolved,
                description=description,
                used_by=used_by,
                requested_at=time.time(),
            )
            self._pending[resolved] = req
            return req.request_id

    def get_pending_requests(self) -> List[dict]:
        """Return all pending credential requests as dicts."""
        with self._lock:
            return [asdict(r) for r in self._pending.values()]

    def clear_pending(self, key_name: str):
        """Remove a pending request by key name."""
        resolved = key_name.upper()
        with self._lock:
            self._pending.pop(resolved, None)

    def has_pending(self, key_name: str) -> bool:
        """Check if a key has a pending request."""
        resolved = key_name.upper()
        with self._lock:
            return resolved in self._pending


#: Modules (not channel adapters) that declare ENV_SECRETS: the credentials
#: they read from the environment.  Channel adapters are found through
#: FlaskChannelIntegration._ADAPTER_FACTORIES.  tests/unit/
#: test_env_secrets_declared.py fails when a module declares ENV_SECRETS and
#: is not listed here, and when a secret env read is declared nowhere.
_ENV_SECRET_MODULES = (
    'hartos.hartos_bootstrap',
    'integrations.agent_engine.erxes_client',
    'integrations.agent_engine.private_repo_access',
    'integrations.ap2.ap2_protocol',
    'integrations.channels.agent_tools',
    'integrations.channels.memory.simplemem_store',
    'integrations.channels.oauth_api',
    'integrations.coding_agent.tool_backends',
    'integrations.commerce.commerce_api',
    'integrations.commerce.mcgroce_client',
    'integrations.service_tools.gh_pr_tool',
    'integrations.social.api_channels',
    'integrations.social.livekit_service',
    'integrations.social.livekit_supervisor',
)

def reads_from_env(name) -> bool:
    """True when this process legitimately reads ``name`` from its
    environment as a credential an owner may enter: an API key in
    security.secrets_manager.SECRET_KEYS (not a node secret), or a name some
    module declares in ENV_SECRETS (channel adapters, gh_pr_tool, ap2,
    livekit...).  Only those vault values are ever put in os.environ;
    anything else the owner entered stays in the vault, and a name declared
    ENV_NOT_FROM_VAULT, or a node secret (is_node_secret), never comes from
    it.

    Read from hartos.env_secrets_manifest.DELIVERABLE, a literal generated
    from the declarations (tests/unit/test_env_secrets_declared.py fails
    when it is stale), so the first call, on Nunba's boot path, imports no
    adapter.  Collecting by import took about 6 s there."""
    from hartos.env_secrets_manifest import DELIVERABLE
    return name in DELIVERABLE


def is_node_secret(name) -> bool:
    """True for the node's own secrets and connection strings
    (security.secrets_manager.NODE_SECRET_KEYS): only the node's vault
    preload sets them; the consent card, /api/credentials/submit,
    /api/vault/store and hold_credential never do, held or not."""
    from hartos.env_secrets_manifest import NODE_SECRETS
    return name in NODE_SECRETS


def answers_several_values(name) -> bool:
    """True for the name of a channel's one ask for all the values it needs
    ('<CHANNEL>_SETUP', integrations.channels.agent_tools.setup_ask_channel).
    That ask is answered by the values themselves, which start the channel
    (consent_api grant_consent ``values``) and are kept on its binding, so
    one value under its name is never a credential: store_credential and
    hold_credential keep none, and request_credential counts none."""
    from integrations.channels.agent_tools import setup_ask_channel
    return setup_ask_channel(name) is not None


# ── Module-level singleton (HARTOS convention) ─────────────────────

_instance: Optional[AIKeyVault] = None
_lock = threading.Lock()


# Told the NAME of a credential each time store_credential keeps one; never
# its value.  A gate that set something aside for want of a key must have a
# way back when the key arrives: Nunba's voice ladder demotes a voice for 7
# days when its repo refuses or lacks the Hugging Face key, and without this
# a key the owner then stored changed nothing until the 7 days ran out
# (review rv_2ae3).  No watcher: the store itself is the event.
#
# A list of its own and not the platform EventBus (core/platform/events.py):
# that bus publishes every topic to the Crossbar bridge when one is
# connected, and which credentials a node holds must not leave the process;
# and it does nothing until the platform is bootstrapped, while a gate's way
# back must not depend on that.
_STORED_LISTENERS: list = []


def on_credential_stored(listener) -> None:
    """Call ``listener(key_name)`` after each credential store_credential
    keeps.  Not called for a store it refuses.  Registering the same
    listener again changes nothing; one that raises is logged and skipped."""
    if listener not in _STORED_LISTENERS:
        _STORED_LISTENERS.append(listener)


def announce_credential_stored(key_name) -> None:
    """Tell every on_credential_stored listener that ``key_name`` is stored:
    store_credential for a value it keeps at once, consent_api.grant_consent
    for a consent answer once its grant has committed, hold_credential when
    the owner enters a held value again, and Nunba's desktop card (POST
    /api/vault/store), which keeps its value in the desktop vault and the
    environment and never passes through store_credential: without that
    caller a voice set aside for want of a key stayed set aside after the
    owner typed the key on the card (review rv_4625).  The one stored
    announcement; the name only, never the value."""
    _tell(_STORED_LISTENERS, key_name, 'stored')


# Told the NAME of a credential when a revoke takes back what consent answers
# stored for it (AIKeyVault.take_back_answer): no value is left, or the one
# from before the answer is back.  on_credential_stored's pair, in the same
# mechanism: a gate that brought something back when the key was announced
# can set it aside again.  Never a value.
_REMOVED_LISTENERS: list = []


def on_credential_removed(listener) -> None:
    """Call ``listener(key_name)`` after a revoke takes back the value a
    consent answer stored for that credential, whether no value is left or
    the earlier one is back, and after release_credential drops a held one:
    the listener checks again.  Registering the
    same listener again changes nothing; one that raises is logged and
    skipped."""
    if listener not in _REMOVED_LISTENERS:
        _REMOVED_LISTENERS.append(listener)


def _tell(listeners, key_name, what) -> None:
    """Call each listener with the credential's name; one that raises is
    logged and skipped."""
    for listener in list(listeners):
        try:
            listener(key_name)
        except Exception as e:
            logger.debug("credential-%s listener failed for %s: %s",
                         what, key_name, e)


def get_ai_key_vault() -> AIKeyVault:
    """Module-level singleton accessor."""
    global _instance
    if _instance is None:
        with _lock:
            if _instance is None:
                _instance = AIKeyVault.get_instance()
    return _instance


# ── Asking the owner for a credential ──────────────────────────────

def _parse_resource_request(text) -> dict:
    """The tool's input: JSON {key_name, label, used_by, description,
    channel_type}, or plain text describing what is needed."""
    import json
    try:
        req = json.loads(text)
    except (ValueError, TypeError):
        req = None
    if isinstance(req, dict):
        return req
    text = str(text or '')
    return {'label': text[:100], 'description': text}


def _reopened(row) -> bool:
    """A row the owner took back with "Allow asking again"
    (ConsentService.reopen): reopened since its last revocation."""
    reopened = getattr(row, 'reopened_at', None)
    return (reopened is not None and row.revoked_at is not None
            and reopened >= row.revoked_at)


def _recent_entries(rows) -> int:
    """How many values the owner typed for this credential in the last
    CREDENTIAL_ENTRY_WINDOW_S (a rolling window): the card's Accept writes
    one granted 'credential' row per value (consent_api.grant_consent,
    append-only), so those rows are the count; no second counter is kept.
    Asks (rows never granted) are not entries, and entries the owner took
    back with "Allow asking again" (_reopened) no longer count."""
    from datetime import datetime, timedelta
    since = datetime.utcnow() - timedelta(seconds=CREDENTIAL_ENTRY_WINDOW_S)
    return sum(1 for row in rows
               if row.granted_at is not None and row.granted_at >= since
               and not _reopened(row))


#: Why the last answer to a credential's ask was not taken, by the vault's
#: name for the credential (consent_api records it; request_credential
#: tells the agent).  Words this code wrote, never anything a caller sent
#: and never the value, with when it happened.  In memory: a restart
#: forgets it, and the ask is then simply still open.
_REFUSED_ANSWERS: Dict[str, tuple] = {}


def note_refused_answer(name: str, reason: str) -> None:
    """An answer to the ask for ``name`` was refused, for ``reason`` (one
    plain sentence).  Owner, 22 Nov 2026: "Real failure reasons should be
    available to the agent so that it can ask correct questions".  The
    caller that sent the answer is told only what its route tells it (a
    neutral 404 for an answer not bound to its ask); the agent that filed
    the ask gets this in its tool result the next time it asks."""
    from datetime import datetime
    _REFUSED_ANSWERS[str(name).upper()] = (str(reason)[:300], datetime.utcnow())


def refused_answer(name: str, since=None) -> str:
    """Why the last answer to ``name``'s ask was not taken; '' when none was
    refused since the last one that was taken.  ``since`` (a naive UTC
    time, when the ask was last sent): a refusal older than that belongs to
    an earlier round of the ask and is not said again."""
    reason, at = _REFUSED_ANSWERS.get(str(name).upper(), ('', None))
    if reason and since is not None and at < since:
        return ''
    return reason


def forget_refused_answer(name: str) -> None:
    """An answer to ``name``'s ask was taken: the earlier refusal is over."""
    _REFUSED_ANSWERS.pop(str(name).upper(), None)


#: What the owner's "I don't have it" on a credential card says, as the
#: owner's words to the agent and as the agent is told them (consent_api
#: decline_consent).
DONT_HAVE_IT = "I don't have it."
#: The longest reply the owner may type on a credential card instead of the
#: value: a few sentences to the agent, not a document.
OWNER_REPLY_MAX = 1000
#: How long the owner's words wait for the asking agent's next credential
#: call.  The agent is told them at once as the owner's chat turn; this is
#: for the call it makes while it answers them.  Words nobody asked for in
#: that time answer nothing later: an ask an hour on shows the card again.
OWNER_REPLY_KEEP_S = 3600

#: What the owner said on a credential's card instead of entering it, by the
#: vault's name for the credential (consent_api records it with the no), with
#: when (time.monotonic).  The owner's own words, never logged.  In memory: a
#: restart forgets them, and the ask is then simply asked again.
_OWNER_REPLIES: Dict[str, tuple] = {}


def note_owner_reply(name: str, words: str) -> None:
    """The owner answered the ask for ``name`` with ``words`` instead of the
    value: the card's "I don't have it", or a reply of their own.
    request_credential tells the asking agent once, within
    OWNER_REPLY_KEEP_S, instead of sending the card again."""
    import time
    _OWNER_REPLIES[str(name).upper()] = (str(words)[:OWNER_REPLY_MAX],
                                         time.monotonic())


def take_owner_reply(name: str) -> str:
    """The owner's words on ``name``'s last card, once: '' when none are
    waiting or they are older than OWNER_REPLY_KEEP_S.  Taken, so the
    agent's next ask after hearing them shows the card again."""
    import time
    words, at = _OWNER_REPLIES.pop(str(name).upper(), ('', None))
    if at is None or time.monotonic() - at > OWNER_REPLY_KEEP_S:
        return ''
    return words


def request_credential(resource_description, agent_id=None, *,
                       tell_alias=True) -> str:
    """Get the agent a credential without the agent ever seeing it.  The
    agent tools (Request_Resource and core.agent_tools request_resource) come
    here through request_credential_for_agent; code that asks for its own
    fixed credential (post_to_channel) calls it directly.

    A stored credential is answered with its {{secret:NAME}} alias.  A
    missing one is asked for through ConsentService, like every other ask:
    one 'credential' row per credential (scope 'secret:NAME') for the owner
    of this computer, whose vault it goes into, and a consent.request the
    consent card shows with a password field.  Accept stores the value and
    grants the row.  The agent is told the alias either way; resolve_aliases
    puts the value in where a tool runs.

    ``tell_alias=False`` is for a tool that uses the value itself once the
    owner enters it (post_to_channel connects the channel with it): the
    agent is told that tool carries on, never the alias, which would invite
    it to pass the credential somewhere itself (review of f8fdb9c64).
    """
    req = _parse_resource_request(resource_description)
    label = str(req.get('label') or req.get('key_name') or 'a credential')[:100]
    used_by = str(req.get('used_by') or 'a tool')
    vault = get_ai_key_vault()
    name = vault.credential_name(req.get('key_name') or label,
                                 req.get('channel_type') or '')
    alias = '{{secret:' + name + '}}'
    if tell_alias:
        use = (f"use {alias} wherever the value is needed: it is filled in "
               f"only when a tool runs, and you never see it. Do not ask for "
               f"it in chat. If signing in with it fails, call this tool again "
               f'with the same key_name and "rejected": true, and the owner is '
               f'asked for it again.')
    else:
        use = (f"{used_by} uses it itself: you never see it and never need "
               f"it. Do not ask for it in chat.")
    # The site refused the stored value: never hand it back, ask again.
    rejected = req.get('rejected') is True
    # A channel's one ask for all the values it needs (its name is
    # '<CHANNEL>_SETUP', agent_tools.setup_ask_channel) names them for the
    # card (ConsentService.request_consent ``fields``) from the channel's own
    # setup form, the list its answer must carry (consent_api); never from
    # the request, so an agent's ask puts no field of its own on a card.
    # Its answer is those values, which start the channel: one value kept
    # under its name (in the vault, the environment, the pending list) is
    # never that answer, so none counts as stored or held, and it is not
    # offered on the pending list, whose one input could not answer it.
    from integrations.channels.agent_tools import setup_ask_channel, setup_fields
    channel = setup_ask_channel(name)
    fields = setup_fields(channel) if channel else None

    stored_answer = f"'{label}' is stored on this computer. To use it, {use}"

    def _pending():
        # The pending list behind /api/credentials/pending.
        if channel:
            return
        vault.add_pending_request(
            key_name=name, resource_type=req.get('resource_type') or 'api_key',
            label=label, description=str(req.get('description') or ''),
            used_by=used_by)

    # Whose vault the value goes into: this computer's owner, as for every
    # other ask of this machine (vlm.safety, capability_setup).
    from integrations.agent_engine.capability_setup import setup_owner
    owner = setup_owner()
    if not owner:
        # Only an owner-entered credential is "stored": answering for any
        # environment variable told the agent which ones exist.
        if vault.owner_credential(name) and not rejected and not channel:
            return stored_answer
        _pending()
        logger.warning("credential %s not asked: HEVOLVE_OWNER_USER_ID is not set",
                       name)
        return (f"Could not ask for '{label}': nobody is signed in on this "
                f"computer who could provide it.")

    # The owner answered the last card with words instead of the value: the
    # agent hears them once, and no card is sent now.  Before the no is read,
    # so the owner's words reach the agent even when that answer stands as a
    # no; a value entered since wins (the words are dropped, "stored" below).
    replied = take_owner_reply(name)
    if replied and not (not rejected and not channel
                        and vault.owner_credential(name)):
        logger.info("credential %s: the owner answered with words instead of "
                    "the value; told to the agent, no card sent", name)
        return (f"The owner did not enter '{label}'. They said instead: "
                f"\"{replied}\" Answer them. Do not ask for '{label}' again "
                f"unless they say they have it now.")

    reason = ' '.join(filter(None, [
        (f"{label} was rejected when {used_by} tried it; enter it again."
         if rejected else f"{label} is needed for {used_by}."),
        str(req.get('description') or '').strip(),
        (f"It is kept encrypted on this computer; the agent only sees {alias}."
         if tell_alias else
         "It is kept encrypted on this computer; the agent never sees it."),
    ]))
    try:
        from integrations.social.consent_service import (
            CREDENTIAL_SCOPE_PREFIX, ConsentService, known_agent_id)
        from integrations.social.models import db_session
        agent = known_agent_id(agent_id)
        scope = CREDENTIAL_SCOPE_PREFIX + name
        # Only reached with no usable value (missing, or rejected), so an
        # earlier Accept does not settle it: ask again unless the owner said
        # no.  request_consent keeps one row, so the card is still one card.
        held = exhausted = False
        entries = 0
        sent_at = None      # when the ask now open was last sent
        with db_session(commit=True) as db:
            # The owner's no wins: an agent told no is not handed the value
            # even when the owner entered it for another agent since.
            declined = ConsentService.declined(db, owner, 'credential',
                                               scope=scope, agent_id=agent)
            # Only an owner-entered credential is "stored": answering for
            # any environment variable told the agent which ones exist.
            stored = (not declined and not rejected and not channel
                      and bool(vault.owner_credential(name)))
            if declined or stored:
                return (f"The owner of this computer said no to providing "
                        f"'{label}'. They can choose \"Allow asking again\" "
                        f"in Privacy settings." if declined else stored_answer)
            rows = [r for r in ConsentService.list_consents(db, owner, 'credential')
                    if r.scope == scope]
            # A name this process already holds that the owner never entered
            # (PATH, HTTPS_PROXY, NUNBA_CI...) is a setting, not a credential:
            # a card for it would make the grant name it an owner credential
            # and {{secret:NAME}} would resolve to the system value.
            # A node secret is never asked for either, held or not.
            held = not channel and (is_node_secret(name) or (
                bool(os.environ.get(name))
                and name not in vault._stored
                and not any(r.granted_at is not None for r in rows)))
            # Asking again is bounded: every value the owner typed is a
            # grant row, so the rows say how often they tried.
            entries = 0 if held else _recent_entries(rows)
            exhausted = entries >= MAX_CREDENTIAL_ENTRIES
            if exhausted and ConsentService.active_grant(
                    db, owner, 'credential', scope) is not None:
                # The value the site refused MAX times stops resolving, and
                # the credential shows on the privacy page, where "Allow
                # asking again" (reopen) is the way back.
                ConsentService.revoke_consent(db, owner, 'credential', scope)
            if held:
                _pending()             # as a name nothing holds would be
            if not (held or exhausted):
                _pending()
                asked = ConsentService.request_consent(
                    db, owner, 'credential', scope=scope, agent_id=agent,
                    reason=reason, reask=True,
                    **({'fields': fields} if fields else {}))
                if asked is not None:
                    sent_at = asked.updated_at or asked.created_at
    except Exception:
        logger.exception("credential %s could not be asked for", name)
        return (f"Could not ask for '{label}': the permission system is "
                f"unavailable.")

    if held:
        # Answered exactly as a name nothing holds is (below): a different
        # answer told the agent the variable exists (secrets review, the F1
        # oracle).  No card, and the alias never resolves to it.
        logger.warning("credential %s not asked: the process already holds it "
                       "and the owner never entered it", name)
    if exhausted:
        logger.info("credential %s: rejected after %d entries, not asked again",
                    name, entries)
        return (f"'{label}' was rejected every time: the owner entered "
                f"{entries} values for it in the last 24 hours and {used_by} "
                f"refused each one, so it is not asked for again until 24 "
                f"hours after the first of them. Stop trying to sign in and "
                f"tell the user that {label} keeps being rejected; when they "
                f"want to try again sooner, they choose \"Allow asking "
                f"again\" for it in Privacy settings.")
    # An answer that came and was not taken is said, with the real reason,
    # so the agent can tell the person what to do instead of waiting.
    refused = refused_answer(name, since=sent_at)
    return (f"Asked the owner of this computer for '{label}' on the consent "
            f"card. Once they enter it, {use}"
            + (f" An answer was sent and not taken: {refused}" if refused else ''))


# ── An agent's ask, before it reaches a person ─────────────────────

#: The input an agent's credential tool takes, and what the tool is for: ONE
#: text, read by core.agent_tools request_resource and the Request_Resource
#: tool in hart_intelligence_entry, so both say the same.  It used to invite
#: "any configuration value", and on 2026-11-02 a background goal asked the
#: owner for 'Hive Network Configuration'.
REQUEST_RESOURCE_INPUT = (
    'JSON: {"resource_type": "api_key", "key_name": "OPENWEATHER_API_KEY", '
    '"label": "OpenWeather API key", '
    '"service": "OpenWeather (openweathermap.org)", "used_by": "the forecast step", '
    '"description": "what you will do with it, in plain words", '
    '"where_to_get": "where the person finds it, e.g. openweathermap.org, My API keys"}')
#: No braces in it: hart_intelligence_entry hands it to LangChain, whose chat
#: agent prompt is an f-string template, so a brace would be read as a slot
#: and every chat turn with tools would fail ("Missing some input keys",
#: live 2026-11-03).  The JSON example stays in REQUEST_RESOURCE_INPUT, which
#: only core.agent_tools reads, as its input's description.
REQUEST_RESOURCE_DESCRIPTION = (
    "Ask the person for a credential of an OUTSIDE service they have an account "
    "with (an API key, a bot token, a login for a website or app) when a step "
    "needs one and it is not stored yet. Say which service, what you will do with "
    "it and where they get it, so they can act on it. The value is kept encrypted "
    "on this computer and you only get an alias that tools fill in. Never ask for "
    "this computer's own settings, network or configuration: it already has them, "
    "and such an ask is not shown to anyone. Input: one JSON object with "
    "resource_type (api_key, token or channel_secret), key_name (for example "
    "OPENWEATHER_API_KEY), label, service, used_by, description (what you will do "
    "with it, in plain words) and where_to_get (where the person finds it).")

#: Seconds the node's own model gets to judge one ask.
_ASK_CHECK_TIMEOUT_S = 20
#: The model first names who gives the person this secret, then answers.
#: Measured 2026-11-03 on the desktop's own model (Qwen3.5-2B): asked for a
#: free-text "YES / NO: reason", it judged right but wrote "NO, because ...",
#: so no exact word ever matched; asked for a bare verdict, it refused 5 of 10
#: real outside-service asks (bot tokens, a Stripe key) as "system
#: credentials".  Naming the issuer first: 0 wrong of 51 asks (27 real, 21
#: made up, 3 sets) once the keys this computer reads skip the check.
#: This question alone decides a refusal.  Folding "is it the person's own
#: account" into it (6a1f2e46d, REJECTED on review 2026-11-03) made the
#: desktop's Qwen3.5-4B refuse 10 of 41 real asks a reviewer wrote (Datadog,
#: B2, S3, a Hugging Face download ...) with no card; this check refused 1.
_ASK_CHECK_PROMPT = (
    "A software agent on a person's computer wants to ask the person to type in a "
    "secret: an API key, token, password or similar.\n"
    "Step 1, issued_by: the outside company, website or app where the person has an "
    "account and gets this secret (for example Telegram, Stripe, AWS, Zoom, their "
    "email provider or online shop). Write NONE only if the secret belongs to the "
    "computer itself or to the agent software (its own settings, network, "
    "configuration, storage, scheduler, model server, node identity, certificates "
    "or internal keys), which the system already has.\n"
    "Step 2, answer: YES if issued_by names a company, website or app; NO if "
    "issued_by is NONE.\nThe request:\n{request}\n")
#: The reply's exact shape, enforced by the server (llama.cpp makes it a
#: grammar; OpenAI-style APIs take it as structured output), so the answer is
#: one of two words and never free text to pattern-match.
_ASK_CHECK_SCHEMA = {
    'type': 'object',
    'properties': {'issued_by': {'type': 'string', 'maxLength': 80},
                   'answer': {'type': 'string', 'enum': ['YES', 'NO']}},
    'required': ['issued_by', 'answer'], 'additionalProperties': False}
#: The second question, put only to an ask the first one lets through: is the
#: stated use done on the person's account at the company it names?  It never
#: refuses; a NO puts ASK_DOUBT_NOTE on the card right after the line naming
#: the key, ahead of the agent's own words, so the person still decides.  The live case (2026-11-03 17:53:49 IST, desktop): an agent that
#: had googled "Hivenet API" five times asked for HIVENET_API_KEY "to monitor
#: idle nodes and onboard models via POST /api/models/onboard", this
#: computer's own work, and the first question passed it (Hivenet is real).
_ASK_USE_PROMPT = (
    "A software agent on a person's computer wants the person to type in a secret "
    "for an outside company, website or app.\n"
    "their_account_used: read what the secret will be used for. YES if that use "
    "is done at that company, on the person's account there (for example posting, "
    "paying, sending, storing or backing up files there, downloading from it, "
    "monitoring or alerting through it, or renting or using its service). NO if "
    "the use is only this computer's own work, with no outside account in it: "
    "monitoring, restarting, configuring or reading its own nodes, hive, peers, "
    "models, memory, GPU, scheduler or settings, or calling its own addresses "
    "such as /api/...\nThe request:\n{request}\n")
_ASK_USE_SCHEMA = {
    'type': 'object',
    'properties': {'their_account_used': {'type': 'string', 'enum': ['YES', 'NO']}},
    'required': ['their_account_used'], 'additionalProperties': False}
#: What the card says first when the second question answers NO.
ASK_DOUBT_NOTE = (
    "Check before you enter anything: what this is for sounds like work this "
    "computer does on its own, which needs no outside key. Enter it only if you "
    "use this service for this.")
_ASK_FIELDS = ('label', 'key_name', 'service', 'used_by', 'description',
               'where_to_get')


def _ask_model(req, prompt, schema, name) -> Optional[dict]:
    """The node's own model's reply to ``prompt`` about ask ``req``, held to
    ``schema`` by the server; None when it cannot be asked or the reply is not
    the asked-for object.  The one stateless JSON call is
    core.llm_json.ask_model_json (the model this node's turns run on, so it
    works where there is no local model too); this only writes the ask out."""
    from core.llm_json import ask_model_json
    request = '\n'.join(f'{key}: {str(req.get(key))[:300]}' for key in _ASK_FIELDS
                        if str(req.get(key) or '').strip())
    return ask_model_json(prompt.format(request=request), schema, name,
                          max_tokens=80, timeout=_ASK_CHECK_TIMEOUT_S)


def _ask_verdict(req) -> Optional[str]:
    """'yes' | 'no' | None: the node's own model's word on whether an outside
    company, website or app gives the person this secret.

    'no' only when both fields say so (issued_by NONE and answer NO); a NO that
    names a company contradicts itself and counts as no answer, as does any
    reply that is not the asked-for object, an error or a model that is down
    (None).  Refusing a real ask costs the person a working agent; asking a
    made-up one costs them a puzzling card, which is what happened before."""
    reply = _ask_model(req, _ASK_CHECK_PROMPT, _ASK_CHECK_SCHEMA, 'credential_ask_check')
    if reply is None:
        return None
    answer = reply.get('answer')
    issuer = str(reply.get('issued_by') or '').strip().upper()
    if answer == 'YES':
        return 'yes'
    if answer == 'NO' and issuer == 'NONE':
        return 'no'
    return None


def _ask_doubted(req) -> bool:
    """True when the node's own model says the stated use is NOT done on the
    person's account at the company it names (this computer's own work).
    False for YES, and for any failure or other reply: a doubt only adds
    ASK_DOUBT_NOTE to a card, so not knowing adds nothing."""
    reply = _ask_model(req, _ASK_USE_PROMPT, _ASK_USE_SCHEMA, 'credential_ask_use')
    return bool(reply) and reply.get('their_account_used') == 'NO'


def request_credential_for_agent(resource_description, agent_id=None) -> str:
    """What an agent's credential tool does (core.agent_tools request_resource
    and Request_Resource in hart_intelligence_entry): request_credential,
    unless no person could act on the ask.

    Owner, 2026-11-02: agents ask for credentials at runtime, while being
    created or in any task, but never for a made-up one "as if everyone else
    understands what it asks for".  Live that day: a background goal asked the
    owner for 'Hive Network Configuration' (hive_network_config, used_by
    network_discovery), names nothing in the code reads.

    A credential this computer's code reads (reads_from_env: API keys, channel
    tokens) or one the owner already stored goes straight on, with no model
    call.  Any other ask is judged by the node's own model (_ask_verdict): YES
    is asked, with the service and where to get it put on the card; NO (no
    outside company gives it out) goes back to the agent with no card; no
    answer (model down, or not the asked-for reply) is asked as before and
    logged.  An ask that goes to the person is put the second question
    (_ask_doubted): when its stated use is this computer's own work, as the
    17:53 IST HIVENET_API_KEY card of 2026-11-03 was, the card says so
    (ASK_DOUBT_NOTE) right after the line naming the key, ahead of the
    agent's own words, and the person decides; it is never refused on that
    alone.  Code that asks for its own fixed credential (post_to_channel, the
    trending-songs job) calls request_credential itself.
    """
    req = _parse_resource_request(resource_description)
    vault = get_ai_key_vault()
    label = str(req.get('label') or req.get('key_name') or 'a credential')[:100]
    # The name request_credential gives it (its own two lines), so a stored or
    # declared credential is recognised as the same one.
    name = vault.credential_name(req.get('key_name') or label,
                                 req.get('channel_type') or '')
    doubted = False
    if not (reads_from_env(name) or vault.owner_credential(name)):
        verdict = _ask_verdict(req)
        if verdict == 'no':
            logger.info("credential %s not asked: no outside company, website or "
                        "app gives it out", name)
            return (f"Did not ask the owner for '{label}': no outside company, "
                    f"website or app gives it out, so no person could find it. "
                    f"Ask a person only for a credential of an outside service "
                    f"they have an account with, and say which service, what you "
                    f"will do with it and where they get it. This computer's own "
                    f"settings, network and configuration need no secret from "
                    f"anyone.")
        if verdict is None:
            logger.warning("credential %s could not be checked (the model gave no "
                           "answer): asked as before", name)
        doubted = _ask_doubted(req)
        if doubted:
            logger.info("credential %s asked with a doubt: its stated use sounds "
                        "like this computer's own work", name)
    # The card shows what the person needs to act on it (request_credential
    # puts the description in the card's reason).
    extra = [f"Service: {req['service']}." if str(req.get('service') or '').strip()
             else '',
             f"Where to get it: {req['where_to_get']}."
             if str(req.get('where_to_get') or '').strip() else '']
    if any(extra) or doubted:
        req = dict(req, description=' '.join(filter(None, [
            ASK_DOUBT_NOTE if doubted else '',
            str(req.get('description') or '').strip()] + extra)))
    return request_credential(json.dumps(req), agent_id=agent_id)


# ── Localhost enforcement ──────────────────────────────────────────

def is_local_request() -> bool:
    """Does the current Flask request come from this machine?

    Credential endpoints MUST reject non-local requests: secrets never leave
    the user's device.  The one rule, core.auth_local._is_local_request
    (review of 291e548df, F3).  It used to be a copy that read remote_addr
    itself, trusted '0.0.0.0' (the bind-any sentinel, never a client
    address; integrations.agent_engine.shell_auth records why that was a
    privilege gap) and honoured NUNBA_CI on an installed build too; the one
    rule keeps the staging container's bypass (ci_trusts_every_caller) for
    builds run from source only.
    """
    from core.auth_local import _is_local_request
    return _is_local_request()


# ── The Hugging Face token ────────────────────────────────────────────
# The vault keeps it as HEVOLVE_HF_TOKEN, a name huggingface_hub does not
# read (it reads HF_TOKEN); a caller passes the value on.  One lookup and one
# gated-weights answer for every caller: the voice worker's start
# (integrations/service_tools/gpu_worker.py) and Nunba's weight download
# (tts/package_installer.py) each carried a copy, Nunba's without the
# ask-once guard (rv_b9, review of Nunba 247c65dc, 2026-11-18).  The words
# are decided here too: how the ask names a voice, and what is said when a
# stored token is refused.  Each caller built its own "the <name> voice"
# from its own name for the engine, and only Nunba had the refused answer.
HF_TOKEN_KEY = 'HEVOLVE_HF_TOKEN'
#: What only the refused-token answer of gated_weights_answer says.  A
#: caller that must tell that answer from a failure that may pass looks for
#: this mark, never for a sentence of its own: the words stay decided here.
#: A token the repo refuses is refused again on the next start, so a voice
#: is set aside after one failed start, as the raw 401 was, not after three
#: (review rv_66ba of 585586a04).  A worker's answer carries it as a field
#: (gated_weights_failure 'key_refused'), which is what Nunba's voice ladder
#: reads; text that only has the sentence is told apart by this mark.
GATED_REFUSED_MARK = f'refused the stored {HF_TOKEN_KEY}'


def hf_token() -> str:
    """The owner's Hugging Face token (environment, then the vault), or ''."""
    try:
        return get_ai_key_vault().get_tool_key(HF_TOKEN_KEY) or ''
    except Exception as e:  # a public repo needs no token: never block one
        # The error's text may quote what the vault holds: it is logged
        # with secrets replaced, or by its type alone.
        try:
            from security.secret_redactor import redact_secrets
            said = redact_secrets(str(e))[0]
        except Exception:
            said = type(e).__name__
        logger.debug("Hugging Face token lookup failed: %s", said)
        return ''


def gated_weights_answer(repo: str, used_by: str = '', *,
                         voice: str = '') -> str:
    """The answer for weights in a gated repo.

    No token stored: "needs <KEY>: ...", after asking the owner for the token
    once (has_pending keeps a second start or download from asking again).
    A catalog row that keeps this answer comes back by itself once the key
    is stored: it reads the ``needs <KEY>:`` prefix
    (ModelEntry.setup_failure_current).

    A token is stored and the repo still refuses: its terms were never
    accepted with that account.  Not "needs" a key, so the row keeps the
    failure and nobody is asked for a key they gave.

    ``voice`` is the engine's registry id
    (integrations.channels.media.tts_router.ENGINE_REGISTRY): the ask names
    the voice the same way whoever hit the gate.  A caller that is not a
    voice says who it is in ``used_by``; one that says neither is named by
    the repo, so the ask never reads "Needed for : ..."."""
    page = f"https://huggingface.co/{repo}"
    if hf_token():
        return (f"{repo} {GATED_REFUSED_MARK}; accept its "
                f"terms at {page} with that account")
    if voice:
        used_by = f'the {voice} voice'
    used_by = used_by or f'the {repo} weights'
    answer = (f"needs {HF_TOKEN_KEY}: {repo} is gated; accept its terms "
              f"at {page}")
    if not get_ai_key_vault().has_pending(HF_TOKEN_KEY):
        request_credential(json.dumps({
            'resource_type': 'api_key',
            'key_name': HF_TOKEN_KEY,
            'label': 'Hugging Face access token',
            'used_by': used_by,
            'description': f"Needed for {used_by}: {answer}",
        }), agent_id=None, tell_alias=False)
    return answer


def gated_weights_failure(repo: str, used_by: str = '', *,
                          voice: str = '') -> dict:
    """gated_weights_answer as a worker's error answer: the same words under
    'error', and what a reader must know as fields, so no reader matches
    the words:

      needs_key    the key the repo wants (HF_TOKEN_KEY), for either answer.
                   Storing that key is what brings the voice back
                   (on_credential_stored).
      key_refused  True when a key is stored and the repo refused it.  The
                   same key is refused on the next start, so one failed
                   start is enough; False while the owner is being asked.
    """
    answer = gated_weights_answer(repo, used_by, voice=voice)
    return {'error': answer, 'needs_key': HF_TOKEN_KEY,
            'key_refused': GATED_REFUSED_MARK in answer}
