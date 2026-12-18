"""
Channel Registry

Manages all channel adapters and provides unified access.
Handles routing messages to/from the agent system.
"""

import asyncio
import concurrent.futures
import inspect
import logging
import os
import re
import threading
from typing import Dict, Optional, Callable, Any, List
from dataclasses import dataclass, field
from core.config_cache import env_int
from core.port_registry import get_port

from .base import (
    ChannelAdapter,
    ChannelConfig,
    ChannelStatus,
    Message,
    SendResult,
    MediaAttachment,
)

logger = logging.getLogger(__name__)

# Agent turns are synchronous and can run for minutes (a local multi-agent turn
# is several sequential LLM calls).  _route_to_agent runs ON the adapter's own
# asyncio loop -- for Discord that is discord.py's gateway loop, which also
# drives the heartbeat coroutine.  Calling the handler inline there blocks the
# whole loop, so discord.py logs "Shard ID None heartbeat blocked for more than
# N seconds", the gateway drops, and the reply has no live connection left to
# be delivered on.  Observed live 2026-08-10: heartbeat blocked 150s+ on a
# single greeting.
#
# Offloading is safe: the handler (flask_integration._handle_message) uses no
# Flask app context -- it reaches /chat over HTTP, which builds its own context
# server-side.  That was the open question that deferred this fix; it was
# verified, not assumed.
#
# Bounded rather than the default executor so a burst of channel traffic cannot
# spawn unbounded threads; workers are named so they are identifiable in the
# SIGUSR1 all-thread dump.
_AGENT_HANDLER_POOL = concurrent.futures.ThreadPoolExecutor(
    # env_int, not int(): a junk or zero value used to make this module fail
    # to import, taking every channel adapter down with it.
    max_workers=env_int('HEVOLVE_CHANNEL_AGENT_WORKERS', 4, minimum=1),
    thread_name_prefix='channel-agent',
)

# The pool bounds its THREADS, not its queue: ThreadPoolExecutor queues
# without limit, so a flood of channel messages piled up behind four
# multi-minute turns and the last in line was answered long after its sender
# gave up.  This bounds turns in flight (running + waiting); past it a
# message is answered at once with the canonical failure sentence instead of
# joining the back of the line.  Released when the worker FINISHES, not when
# the awaiting coroutine stops waiting.
_AGENT_HANDLER_MAX_IN_FLIGHT = _AGENT_HANDLER_POOL._max_workers * 8
_agent_handler_slots = threading.BoundedSemaphore(_AGENT_HANDLER_MAX_IN_FLIGHT)


def _send_accepts(send, **kwargs) -> bool:
    """Whether ``send`` can be called with these keyword arguments.

    Asked BEFORE the call rather than read from a TypeError after it: an
    adapter's own TypeError, raised after its message went out, used to be
    taken for "no media kwarg" and the reply was sent a second time."""
    try:
        inspect.signature(send).bind(**kwargs)
        return True
    except TypeError:
        return False
    except ValueError:  # no signature to read: offer the call as before
        return True

# ``[[MEDIA:<path>]]`` — the contract between whoever has a file for the
# person (a /chat reply's files: media_markers; a tool's own) and the channel
# reply path.  The marker is stripped from the text and becomes a real
# MediaAttachment on the SAME channel the request arrived on.  Only
# files under the app's own data dir are honoured: the marker text
# passes through an LLM, so an arbitrary path here would let a prompted
# model attach any file on disk to an outbound message.
_MEDIA_MARKER = re.compile(r"\[\[MEDIA:([^\[\]]+)\]\]")

_MEDIA_MIME = {
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.webp': 'image/webp', '.gif': 'image/gif', '.pdf': 'application/pdf',
    '.mp4': 'video/mp4', '.mov': 'video/quicktime', '.m4v': 'video/x-m4v',
    '.webm': 'video/webm', '.mp3': 'audio/mpeg', '.ogg': 'audio/ogg',
}


def media_kind(name):
    """``(mime, MessageType)`` of the file ``name`` names (a path or a URL;
    case is ignored, and so are a URL's query string and fragment), or None
    for a type no channel is sent.  The one rule for what kind of attachment
    a file is: the reply path's [[MEDIA:]] markers and the marketing tools'
    posts read it.  A path is a name as it stands: '?' and '#' are ordinary
    characters in a file name, and cutting at them dropped "clip#1.mp4" from
    the reply path (review of f8fdb9c64)."""
    from .base import MessageType
    base = str(name or '')
    if '://' in base:
        base = base.split('?', 1)[0].split('#', 1)[0]
    mime = _MEDIA_MIME.get(os.path.splitext(base)[1].lower())
    if mime is None:
        return None
    return mime, (MessageType.IMAGE if mime.startswith('image')
                  else MessageType.VIDEO if mime.startswith('video')
                  else MessageType.AUDIO if mime.startswith('audio')
                  else MessageType.DOCUMENT)


def _media_allowlist_root() -> str:
    from core.platform_paths import get_data_dir
    return os.path.realpath(get_data_dir())


def extract_media_markers(text):
    """Split agent text into (clean_text, [MediaAttachment,...]).

    Markers pointing outside the data dir, at missing files, or at
    unknown types are dropped from the attachment list but still
    stripped from the text (the user should never see raw markers).
    """
    if not text or '[[MEDIA:' not in text:
        return text, []
    from core.platform_paths import is_within
    root = _media_allowlist_root()
    media = []
    for raw in _MEDIA_MARKER.findall(text):
        path = os.path.realpath(raw.strip().strip('"'))
        if not is_within(path, root):
            logger.warning('media marker outside data dir dropped: %s', raw)
            continue
        if not os.path.isfile(path):
            logger.warning('media marker file missing, dropped: %s', path)
            continue
        kind = media_kind(path)
        if kind is None:
            logger.warning('media marker type %s not sendable, dropped',
                           os.path.splitext(path)[1].lower())
            continue
        mime, mtype = kind
        media.append(MediaAttachment(
            type=mtype, file_path=path, mime_type=mime,
            file_name=os.path.basename(path)))
    clean = _MEDIA_MARKER.sub('', text).strip()
    return clean, media


def media_markers(user_id, answer) -> str:
    """The [[MEDIA:]] markers of the files a /chat reply shows ``user_id``
    (its ``media``, core.chat_attachments.take_outbound), to put after the
    reply's words; '' when it shows none.  extract_media_markers reads them
    back on the way out.

    The path is the store's own record of that person's file, never a word of
    the reply: an item they do not hold is left out, and logged."""
    items = answer.get('media') if isinstance(answer, dict) else None
    if not isinstance(items, (list, tuple)):
        return ''
    from core.user_file_store import get_user_file_store
    marked = []
    for item in items:
        xid = item.get('xid') if isinstance(item, dict) else None
        try:
            held = get_user_file_store().resolve(user_id, xid, box='out')
        except (OSError, ValueError) as e:
            logger.warning('a file of the reply to %s could not be read, '
                           'left out: %s', user_id, e)
            continue
        if held is None:
            logger.warning('a file of the reply to %s is not theirs or is '
                           'gone, left out: %s', user_id, xid)
            continue
        marked.append(f'\n[[MEDIA:{held.path}]]')
    return ''.join(marked)


def normalize_account(account) -> Optional[str]:
    """The key an account of a channel is kept under (an email address,
    stripped and lower-cased), or None when ``account`` names none.  The one
    normaliser: the registry stores and looks accounts up through it, so an
    address written two ways is one mailbox."""
    if not isinstance(account, str):
        return None
    return account.strip().lower() or None


@dataclass
class ChannelRegistryConfig:
    """Configuration for channel registry."""
    from core.constants import DEFAULT_USER_ID, DEFAULT_PROMPT_ID
    agent_callback_url: str = None
    default_user_id: int = DEFAULT_USER_ID
    default_prompt_id: int = DEFAULT_PROMPT_ID
    enable_create_mode: bool = False

    def __post_init__(self):
        if self.agent_callback_url is None:
            self.agent_callback_url = f"http://localhost:{get_port('backend')}/chat"


class ChannelRegistry:
    """
    Central registry for all messaging channel adapters.

    Provides:
    - Unified message routing
    - Channel lifecycle management
    - Agent integration
    """

    def __init__(self, config: ChannelRegistryConfig = None):
        self.config = config or ChannelRegistryConfig()
        self._adapters: Dict[str, ChannelAdapter] = {}
        # Channels that hold several accounts on one node (email: one adapter
        # per mailbox, keyed by its address): channel name -> {account:
        # adapter}.  Kept apart from _adapters, the channel's one node-wide
        # adapter, so get(name) never hands one account's adapter to a caller
        # that names no account (owner, 2026-11-16: a goal's email goes from
        # its own mailbox and never from another company's).
        self._accounts: Dict[str, Dict[str, ChannelAdapter]] = {}
        self._agent_handler: Optional[Callable] = None
        self._running = False

    def register(self, adapter: ChannelAdapter,
                 account: Optional[str] = None) -> None:
        """
        Register a channel adapter.

        Args:
            adapter: Channel adapter instance
            account: the account this adapter is, for a channel that holds
                several (an email address).  It replaces only an adapter of
                the same account; the channel's other accounts and its
                node-wide adapter stay.  None: the channel's one adapter,
                which replaces the one before it.

        An account is a business mailbox a goal sends from, not a chat: it
        is never routed to the chat agent, so nothing ever answers its mail
        automatically.  Its inbound reaches only the handlers attached to it
        (the outreach reply hook).  Review of ae390514f: bound to the agent,
        four unread mails got four automatic replies from the company
        address, and two connected mailboxes answered each other without
        end.
        """
        key = normalize_account(account)
        if key is None:
            if adapter.name in self._adapters:
                logger.warning(f"Replacing existing adapter for {adapter.name}")
            self._adapters[adapter.name] = adapter
            # Set up message routing
            adapter.on_message(self._route_to_agent)
        else:
            accounts = self._accounts.setdefault(adapter.name, {})
            if key in accounts:
                logger.warning("Replacing existing %s adapter for account %s",
                               adapter.name, key)
            accounts[key] = adapter

        logger.info(f"Registered channel adapter: {adapter.name}"
                    + (" (an account)" if key else ""))

        # Wake the realtime router for channels registered AFTER boot.
        # Nunba's _wamp_is_needed() gate runs once at startup, so a channel
        # added later (admin UI, adapter auto-start) left cross-process push
        # on the SSE fallback until restart.  wamp_router.ensure_wamp_running()
        # was written for exactly this and had zero callers, because HARTOS
        # cannot import Nunba -- the shared EventBus is the seam that can
        # cross that boundary.  Same 'web is exempt' rule the boot gate uses.
        # emit_event is best-effort and no-ops when the platform is not
        # bootstrapped, so this stays safe on cloud/regional topologies too.
        if adapter.name != 'web':
            try:
                from core.platform.events import emit_event
                emit_event('channel.registered', {'name': adapter.name})
            except Exception as _e:
                logger.debug("channel.registered emit skipped: %s", _e)

    def unregister(self, channel_name: str,
                   account: Optional[str] = None) -> None:
        """Unregister a channel adapter: the channel's one adapter, or with
        ``account`` only that account's."""
        key = normalize_account(account)
        if key is not None:
            accounts = self._accounts.get(channel_name) or {}
            if accounts.pop(key, None) is not None:
                logger.info(f"Unregistered channel adapter: {channel_name} ({key})")
            if not accounts:
                self._accounts.pop(channel_name, None)
            return
        if channel_name in self._adapters:
            del self._adapters[channel_name]
            logger.info(f"Unregistered channel adapter: {channel_name}")

    def get(self, channel_name: str) -> Optional[ChannelAdapter]:
        """Get adapter by name."""
        return self._adapters.get(channel_name)

    def get_account(self, channel_name: str,
                    account: Optional[str]) -> Optional[ChannelAdapter]:
        """The adapter of one account of a channel (an email address), or
        None when that account is not registered here."""
        key = normalize_account(account)
        if key is None:
            return None
        return (self._accounts.get(channel_name) or {}).get(key)

    def accounts(self, channel_name: str) -> Dict[str, ChannelAdapter]:
        """Every account registered for a channel: {account: adapter}."""
        return dict(self._accounts.get(channel_name) or {})

    def _every_adapter(self) -> List[ChannelAdapter]:
        """Each registered adapter once: the node-wide ones and every
        account's."""
        adapters = list(self._adapters.values())
        for accounts in self._accounts.values():
            adapters.extend(a for a in accounts.values()
                            if all(a is not b for b in adapters))
        return adapters

    def list_channels(self) -> List[str]:
        """List all registered channel names."""
        return list(self._adapters.keys())

    def get_status(self) -> Dict[str, ChannelStatus]:
        """Get status of all channels."""
        return {name: adapter.get_status() for name, adapter in self._adapters.items()}

    def set_agent_handler(self, handler: Callable[[Message], str]) -> None:
        """
        Set the agent handler function.

        This function receives messages and returns agent responses.

        Args:
            handler: Async function (Message) -> str (response)
        """
        self._agent_handler = handler

    async def _route_to_agent(self, message: Message) -> None:
        """
        Route incoming message to agent and send response.

        This is the core integration point between channels and the agent system.
        """
        if not self._agent_handler:
            logger.warning("No agent handler set, ignoring message")
            return

        adapter = self._adapters.get(message.channel)
        if not adapter:
            logger.error(f"No adapter found for channel: {message.channel}")
            return

        try:
            # Send typing indicator
            await adapter.send_typing(message.chat_id)

            # Get response from agent.
            #
            # A synchronous handler MUST NOT be called inline here: this
            # coroutine runs on the adapter's event loop, and a multi-minute
            # agent turn would block the loop (and Discord's heartbeat) for its
            # whole duration.  See _AGENT_HANDLER_POOL above.
            if asyncio.iscoroutinefunction(self._agent_handler):
                response = await self._agent_handler(message)
            else:
                if not _agent_handler_slots.acquire(blocking=False):
                    logger.warning(
                        "channel agent pool full (%d turns in flight); "
                        "answering %s/%s with a retry message instead of "
                        "queueing it", _AGENT_HANDLER_MAX_IN_FLIGHT,
                        message.channel, message.chat_id)
                    from core.constants import LLM_GENERIC_ERROR_REPLY
                    await adapter.send_message(
                        chat_id=message.chat_id,
                        text=LLM_GENERIC_ERROR_REPLY,
                        reply_to=message.id,
                    )
                    return
                logger.debug(
                    "offloading sync agent handler for %s to %s",
                    message.channel, _AGENT_HANDLER_POOL._thread_name_prefix,
                )
                try:
                    _turn = _AGENT_HANDLER_POOL.submit(
                        self._agent_handler, message)
                except BaseException:
                    _agent_handler_slots.release()
                    raise
                _turn.add_done_callback(
                    lambda _f: _agent_handler_slots.release())
                response = await asyncio.wrap_future(_turn)
                if asyncio.iscoroutine(response):
                    response = await response

            # An empty/blank response used to skip send_message entirely, so the
            # user got total silence -- no reply, no error, nothing to retry
            # against.  Observed live 2026-08-10: task-shaped Discord requests
            # returned '' and simply vanished.  Silence is the worst possible
            # failure mode on a chat channel; say something instead.
            if response and str(response).strip():
                await self.send_reply(adapter, message.chat_id, response,
                                      reply_to=message.id)
            elif response is None:
                # None means the handler DELIBERATELY declined this message --
                # currently a group message with no bot mention, skipped under
                # adapter.config.require_mention_in_groups (see
                # flask_integration._handle_message).  That is not a failure and
                # must stay silent.
                #
                # The fallback below originally treated EVERY falsy response as
                # "the agent produced nothing", so the bot answered "I wasn't
                # able to put together a reply for that one." to every
                # unmentioned message in a group -- it spoke on exactly the
                # messages it was configured to ignore.  Seen on a real Discord
                # channel 2026-08-12.
                #
                # '' still means the agent ran and returned nothing, which IS a
                # genuine failure and still gets the fallback.
                logger.debug(
                    "handler declined %s from %s -- no reply intended",
                    message.channel, message.sender_id,
                )
            else:
                logger.warning(
                    "empty agent response for %s from %s -- sending a fallback "
                    "so the user is not left with silence",
                    message.channel, message.sender_id,
                )
                # The canonical failure sentence (core.constants), which
                # is_user_facing_error() recognises -- a caller that must tell
                # a failed turn from real work reads it as a failure.
                from core.constants import LLM_GENERIC_ERROR_REPLY
                await adapter.send_message(
                    chat_id=message.chat_id,
                    text=LLM_GENERIC_ERROR_REPLY,
                    reply_to=message.id,
                )

        except Exception as e:
            logger.error(f"Error routing message to agent: {e}", exc_info=True)
            # Optionally send error message to user
            try:
                await adapter.send_message(
                    chat_id=message.chat_id,
                    text="Sorry, I encountered an error processing your message.",
                    reply_to=message.id,
                )
            except Exception as send_err:
                logger.error(
                    "Could not even tell %s/%s about that error; the user "
                    "got no reply at all: %s", message.channel,
                    message.chat_id, send_err)

    async def send_reply(self, adapter: ChannelAdapter, chat_id: str,
                         response: str, reply_to: Optional[str] = None) -> SendResult:
        """Send an agent's reply on ``adapter``: its words, and the files its
        [[MEDIA:...]] markers name as attachments of the same message.  The
        one way a reply leaves for the chat it answers (_route_to_agent, and
        the owner's self-chat).

        The words are never the price of a file: an adapter that takes no
        file gets the words alone, and so does a channel that refused the
        message with its file (WhatsApp's gateway answers 413 over 5 MB of
        request).  Here and not in send_to_channel: a post whose video was
        refused must not go out as bare words."""
        clean_text, media = extract_media_markers(response)
        # The person reads the words, never a <sing>/<music> tag
        # (owner 28 Nov 2026, singing; design review 1, 2c).
        from integrations.channels.media.tts_text_normalizer import (
            words_without_media_tags)
        reply = dict(
            chat_id=chat_id,
            text=words_without_media_tags(clean_text or response),
            reply_to=reply_to,
            media=media or None,
        )
        if not _send_accepts(adapter.send_message, **reply):
            # An adapter predating the media kwarg still gets the
            # text — never lose the reply over an attachment.
            reply.pop('media')
            logger.warning(
                "%s send_message takes no media kwarg; sending text "
                "only%s", adapter.name,
                f", {len(media)} attachment(s) dropped" if media else "")
        sent = await adapter.send_message(**reply)
        if reply.get('media') and isinstance(sent, SendResult) and not sent.success:
            logger.warning(
                "%s refused a reply with %d file(s) (%s); sending its words "
                "alone", adapter.name, len(media), sent.error)
            sent = await adapter.send_message(**dict(reply, media=None))
        return sent

    async def send_to_channel(
        self,
        channel: str,
        chat_id: str,
        text: str,
        **kwargs
    ) -> SendResult:
        """
        Send a message to a specific channel.

        Args:
            channel: Channel name (telegram, discord, etc.)
            chat_id: Target chat ID
            text: Message text
            **kwargs: Additional arguments (media, buttons, etc.)
        """
        adapter = self._adapters.get(channel)
        if not adapter:
            return SendResult(success=False, error=f"Unknown channel: {channel}")

        if not adapter.is_running():
            return SendResult(success=False, error=f"Channel {channel} not connected")

        # A channel shows the words, never a <sing>/<music> tag: every sender
        # that goes through here (the expert's reply, self-chat, the threadsafe
        # send) is covered at once (review of e7153bb5f, finding 2).
        from integrations.channels.media.tts_text_normalizer import (
            words_without_media_tags)
        return await adapter.send_message(
            chat_id, words_without_media_tags(text), **kwargs)

    async def broadcast(
        self,
        text: str,
        channels: Optional[List[str]] = None,
        chat_ids: Optional[Dict[str, str]] = None,
    ) -> Dict[str, SendResult]:
        """
        Broadcast message to multiple channels.

        Args:
            text: Message text
            channels: List of channels to broadcast to (all if None)
            chat_ids: Dict of channel -> chat_id mappings

        Returns:
            Dict of channel -> SendResult
        """
        results = {}
        target_channels = channels or list(self._adapters.keys())

        for channel in target_channels:
            if channel not in self._adapters:
                results[channel] = SendResult(success=False, error="Unknown channel")
                continue

            chat_id = chat_ids.get(channel) if chat_ids else None
            if not chat_id:
                results[channel] = SendResult(success=False, error="No chat_id for channel")
                continue

            results[channel] = await self.send_to_channel(channel, chat_id, text)

        return results

    async def start_all(self) -> None:
        """Start all registered channel adapters."""
        self._running = True

        adapters = self._every_adapter()
        tasks = [adapter.start() for adapter in adapters]
        await asyncio.gather(*tasks, return_exceptions=True)

        # Log status
        for adapter in adapters:
            name = adapter.name
            status = adapter.get_status()
            if status == ChannelStatus.CONNECTED:
                logger.info(f"Channel {name} started successfully")
            else:
                logger.error(f"Channel {name} failed to start: {status}")

    async def stop_all(self) -> None:
        """Stop all channel adapters."""
        self._running = False

        tasks = [adapter.stop() for adapter in self._every_adapter()]
        await asyncio.gather(*tasks, return_exceptions=True)

        logger.info("All channels stopped")

    def is_running(self) -> bool:
        """Check if registry is running."""
        return self._running


# Global registry instance
_registry: Optional[ChannelRegistry] = None


def get_registry() -> ChannelRegistry:
    """Get or create the global channel registry."""
    global _registry
    if _registry is None:
        _registry = ChannelRegistry()
    return _registry


def set_registry(registry: ChannelRegistry) -> None:
    """Set the global channel registry."""
    global _registry
    _registry = registry
