"""Self-chat handler — treat an owner's "Message Yourself" thread
as a private notebook-to-agent channel.

When the Nunba owner messages their own WhatsApp number (sender_id ==
owner_phone), we skip UserChannelBinding lookup and pairing flow
entirely, persist the message to the MemoryGraph, dispatch to the
owner's default agent, and reply in the same thread. Replies are NOT
fanned out to other bound channels — the self-chat is private by
design.

CLAUDE.md gates:
  * Gate 2 (DRY): uses existing MemoryGraph + response router; no
    parallel memory or send path is introduced.
  * Gate 3 (SRP): detection + routing only. Does NOT own the chat
    pipeline, the agent API, or WAMP push — it calls into them.
  * Gate 4 (no parallel paths): one caller (FlaskChannelIntegration).
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional, TYPE_CHECKING

import requests
from core.http_pool import pooled_post

if TYPE_CHECKING:  # avoid runtime import cycle
    from .base import Message
    from .registry import ChannelRegistry
    from .session_manager import SessionManager
    from .response.router import ChannelResponseRouter

logger = logging.getLogger(__name__)


# E.164 digits only. Strips "+", "@c.us", "@s.whatsapp.net", spaces, dashes,
# and a trailing ":<device_id>" before the domain (own_jid/own_lid from the
# gateway's own-identity lookup include it, e.g. "...:25@lid" /
# "...:25@s.whatsapp.net", but a message's own chat/sender id usually
# doesn't — so both forms must reduce to the same bare id to compare).
_PHONE_STRIP = re.compile(r"[+\-\s]|:\d+@[a-z.]+$|@[a-z.]+$", re.IGNORECASE)

# saved_self_chat_setting runs for every inbound message: an unreadable
# admin config is logged once, not once per message.
_saved_setting_warned = False


def _switch_value(value) -> bool | None:
    """A saved switch read by the one boolean reader, core.config_cache.
    flag_value: a bool, a number, or a word ("false", "0", "off", ...).
    None when it says neither, so an unreadable value falls back to the
    adapter's setting.  Review of #167: the string "false" read as ON."""
    from core.config_cache import flag_value
    return flag_value(value, None)


def saved_self_chat_setting(channel: str) -> bool | None:
    """The owner's saved self-chat switch for ``channel``, or None.

    The Add Channel wizard (POST /channels) saves it in the channel's admin
    config (``config.enable_self_chat_agent``); PUT /channels/<type>
    (``existing.update(data)``) saves it at the top level of the entry, so
    both are read, ``config`` first.  The WhatsApp adapter is built at
    pairing time, before that config exists, so its own ``config.extra``
    never carries the owner's answer; this reads the saved one at message
    time, the way FlaskChannelIntegration._get_channel_prompt_id reads the
    per-channel prompt.  None when nothing readable is saved or the admin
    config cannot be read.
    """
    global _saved_setting_warned
    try:
        from .admin.api import get_api
        entry = (getattr(get_api(), "_channels", None) or {}).get(channel)
    except Exception:
        if not _saved_setting_warned:
            _saved_setting_warned = True
            logger.warning("self-chat: saved channel settings unreadable; "
                           "using the adapter's setting", exc_info=True)
        return None
    if not isinstance(entry, dict):
        return None
    config = entry.get("config")
    if isinstance(config, dict):
        value = _switch_value(config.get("enable_self_chat_agent"))
        if value is not None:
            return value
    return _switch_value(entry.get("enable_self_chat_agent"))


def normalize_phone(s: Optional[str]) -> str:
    """Reduce a phone / JID / LID to its pure digit form for equality checks.

    Examples:
        "+1 555 123 4567"            -> "15551234567"
        "15551234567@c.us"           -> "15551234567"
        "15551234567@s.whatsapp.net" -> "15551234567"
        "15551234567:25@s.whatsapp.net" -> "15551234567"
        "73203573633275@lid"         -> "73203573633275"
        "73203573633275:25@lid"      -> "73203573633275"
    """
    if not s:
        return ""
    return _PHONE_STRIP.sub("", str(s)).strip()


class SelfChatHandler:
    """Routes self-chat messages to a private notebook-to-agent flow.

    Usage from FlaskChannelIntegration._handle_message::

        if self._self_chat.is_self_message(message):
            return self._self_chat.handle(message, session)
    """

    def __init__(
        self,
        *,
        agent_api_url: str,
        owner_user_id: int,
        owner_prompt_id: int,
        device_id: Optional[str],
        session_manager: "SessionManager",
        response_router: "ChannelResponseRouter",
        registry: "ChannelRegistry",
        memory_user_id: Optional[str] = None,
        get_loop=None,
    ) -> None:
        self.agent_api_url = agent_api_url
        self.owner_user_id = owner_user_id
        self.owner_prompt_id = owner_prompt_id
        self.device_id = device_id
        self.session_manager = session_manager
        self.response_router = response_router
        self.registry = registry
        # MemoryGraph user key (defaults to owner user_id stringified)
        self.memory_user_id = memory_user_id or str(owner_user_id)
        # Callable returning the async loop that owns the adapters
        # (FlaskChannelIntegration._loop). Deferred because the loop
        # is spawned in a daemon thread after __init__.
        self._get_loop = get_loop or (lambda: None)

    # ── Detection ─────────────────────────────────────────────────
    def is_self_message(self, message: "Message") -> bool:
        """True iff the owner sent this (is_owner_message) *and* self-chat is
        on (self_chat_enabled).  With it off, the caller drops the owner's
        note instead of treating it as a stranger's turn (review of #167:
        OFF ran a /chat turn and fanned the reply out)."""
        return (self.is_owner_message(message)
                and self.self_chat_enabled(message.channel))

    def self_chat_enabled(self, channel: str) -> bool:
        """The owner's saved switch (saved_self_chat_setting) when there is
        a readable one, else the adapter's
        ``config.extra['enable_self_chat_agent']``, default True."""
        enabled = saved_self_chat_setting(channel)
        if enabled is not None:
            return enabled
        adapter = self.registry.get(channel)
        extra = (getattr(adapter.config, "extra", None) or {}) if adapter else {}
        enabled = _switch_value(extra.get("enable_self_chat_agent"))
        return True if enabled is None else enabled

    def is_owner_message(self, message: Message) -> bool:
        """True iff this message's sender matches the owner's identity as
        configured on the adapter, whether self-chat is on or off.

        Checked against BOTH the owner's phone-based JID and their LID
        (WhatsApp's newer privacy-ID scheme) — for LID-enabled accounts, a
        self-chat's sender/chat id shows up as "<digits>@lid", which will
        never match a phone number no matter how it's normalized, so
        matching phone alone silently never fires for those accounts.
        """
        adapter = self.registry.get(message.channel)
        if adapter is None:
            return False
        extra = getattr(adapter.config, "extra", None) or {}
        owners = [
            extra.get("owner_phone") or extra.get("phone_number"),
            extra.get("owner_lid"),
        ]
        owners = [normalize_phone(o) for o in owners if o]
        if not owners or not message.sender_id:
            return False
        return normalize_phone(message.sender_id) in owners

    # ── Handling ──────────────────────────────────────────────────
    def handle(self, message: "Message", session) -> Optional[str]:
        """Persist → dispatch → reply in-thread. Returns the reply text
        (also already sent via adapter.send_message).

        Returns None on a fatal routing failure (so the outer adapter
        can log + surface a generic error to the user)."""
        # 1. Persist to MemoryGraph (best-effort; never block routing)
        self._persist_note(message)

        # 2. Track in session history (same as normal path)
        if session is not None:
            try:
                session.add_message("user", message.content)
            except Exception:  # noqa: BLE001
                logger.debug("self-chat session.add_message failed", exc_info=True)

        # 3. Dispatch to agent API with is_self_chat marker
        from .chat_contract import (
            chat_request_fields, chat_reply, chat_turn_kept, agent_turn_timeout)
        payload = {
            "user_id": self.owner_user_id,
            "prompt_id": self.owner_prompt_id,
            # Dual /chat contract (standalone 'prompt' + bundled Nunba 'text') —
            # SAME single source FlaskChannelIntegration uses; self-chat is the
            # second inbound path, so it must not drift back to prompt-only.
            **chat_request_fields(message.content),
            "create_agent": False,  # self-chat never needs agent creation
            "device_id": self.device_id,
            "channel_context": {
                "channel": message.channel,
                "sender_id": message.sender_id,
                "sender_name": message.sender_name,
                "chat_id": message.chat_id,
                "is_group": message.is_group,
                "is_self_chat": True,   # lets chat hot path apply notebook heuristics
                "message_id": message.id,
            },
        }
        try:
            # Same env-overridable budget flask_integration._handle_message
            # uses for every other channel (HEVOLVE_CHANNEL_AGENT_TIMEOUT).
            # This was hardcoded to 120 while every other channel already
            # honored the operator-configured value — self-chat turns gave
            # up 1st, 5+ minutes before a slow local multi-agent turn
            # (delegate=local, is_casual=False -> synchronous get_ans, no
            # background-expert delivery leg) could actually finish.
            resp = pooled_post(self.agent_api_url, json=payload,
                               timeout=agent_turn_timeout())
        except requests.Timeout:
            # Found live 2026-08-31: this branch returned without ever
            # calling _send_reply_in_thread (unlike every other return
            # path below), so a timed-out turn delivered NOTHING to the
            # user — not even this message, just silence. The agent
            # keeps running server-side after the client gives up (this
            # inline path has no leg-3-style late-delivery mechanism to
            # catch that), so telling the user now is the only chance.
            logger.error("self-chat agent timeout")
            reply = "(timed out — try again)"
            self._send_reply_in_thread(message, reply)
            return reply
        except Exception as e:  # noqa: BLE001
            logger.error("self-chat agent call failed: %s", e)
            return None

        if resp.status_code != 200:
            logger.error("self-chat agent %s: %s", resp.status_code, resp.text[:200])
            return None

        try:
            body = resp.json() or {}
        except Exception:  # noqa: BLE001
            body = {}
        if chat_turn_kept(resp.status_code, body):
            # The note came while the agent was still answering an earlier
            # one: /chat kept it and answers it with that turn.  Nothing is
            # said for it, not even "✓ noted" (owner 2026-12-15; review
            # rv_a14d F5).  None: nothing was sent, nothing is to be sent.
            # The note is on the owner's record all the same, as a note that
            # got a reply is (review rv_e55a N2).
            self._log_the_note(message)
            logger.info("self-chat note kept for the agent's running turn; "
                        "nothing sent")
            return None
        reply = chat_reply(body)  # 'response' (HARTOS) or 'text' (Nunba)
        reply = reply or "✓ noted"

        # 4. Track assistant turn + log user message (no fan-out: private)
        if session is not None:
            try:
                session.add_message("assistant", reply)
            except Exception:  # noqa: BLE001
                logger.debug("self-chat session.add_message assistant failed",
                             exc_info=True)
        self._log_the_note(message)

        # 5. Reply in the same WhatsApp thread (chat_id = owner @c.us).
        #    We reach into the adapter directly — fan_out=False is
        #    explicit: the self-chat is private and must not leak to
        #    other channels the owner has bound (Telegram, Discord…).
        from .registry import media_markers
        self._send_reply_in_thread(
            message, reply + media_markers(self.owner_user_id, body))
        return reply

    # ── Internals ─────────────────────────────────────────────────
    def _log_the_note(self, message: "Message") -> None:
        """The owner's note on their conversation log, for a note that got a
        reply and for one kept for the agent's running turn alike (handle).
        Never raises: the log is not what the note waits on."""
        try:
            self.response_router.log_user_message(
                self.owner_user_id, message.channel, message.content,
            )
        except Exception:  # noqa: BLE001
            logger.debug("self-chat log_user_message failed", exc_info=True)

    def _persist_note(self, message: "Message") -> None:
        """Write the note to MemoryGraph with memory_type='self_note'."""
        try:
            from core.platform_paths import get_memory_graph_dir
            from integrations.memory.memory_graph import MemoryGraph  # type: ignore
        except Exception:  # noqa: BLE001
            logger.debug("self-chat persist: MemoryGraph unavailable", exc_info=True)
            return
        try:
            session_key = f"self_chat:{self.memory_user_id}"
            db_path = get_memory_graph_dir(session_key)
            mg = MemoryGraph(db_path=db_path, user_id=self.memory_user_id)
            mg.register(
                content=message.content,
                metadata={
                    "memory_type": "self_note",
                    "source_agent": "self_chat",
                    "session_id": session_key,
                    "channel": message.channel,
                    "message_id": message.id,
                },
                context_snapshot=f"Self-chat note via {message.channel}",
            )
        except Exception as e:  # noqa: BLE001
            logger.debug("self-chat persist failed: %s", e)

    def _send_reply_in_thread(self, message: "Message", reply: str) -> None:
        """Send ``reply`` via ``registry.send_reply`` (its words and files)
        onto the integration's asyncio loop. No fan-out — this is a private
        thread.
        """
        adapter = self.registry.get(message.channel)
        if adapter is None:
            logger.warning("self-chat: adapter '%s' gone", message.channel)
            return
        chat_id = message.chat_id or message.sender_id
        coro = self.registry.send_reply(adapter, chat_id, reply)

        loop = self._get_loop()
        if loop is not None and loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(coro, loop)
                return
            except Exception as e:  # noqa: BLE001
                logger.error("self-chat schedule on loop failed: %s", e)

        # Fallback: no running adapter loop — create a short-lived one.
        # Rare path; normal Nunba boot attaches a loop via
        # FlaskChannelIntegration.start().
        try:
            asyncio.run(coro)
        except RuntimeError:
            logger.error("self-chat send dropped — no async loop available")
        except Exception as e:  # noqa: BLE001
            logger.error("self-chat direct-send failed: %s", e)
