"""
Flask Integration for Channel Adapters

Integrates the channel registry with the existing Flask API.
Routes incoming channel messages to the agent system.
"""

import asyncio
import concurrent.futures
import logging
import os
import json
import threading
import time
from datetime import datetime
from typing import Optional, Dict, Any
from functools import wraps

import requests
from core.http_pool import pooled_post

from .base import Message, ChannelConfig
from .registry import ChannelRegistry, ChannelRegistryConfig, get_registry

logger = logging.getLogger(__name__)


#: The sender id of the binding the connect tool (register_channel) writes
#: for the person who connected a channel: a placeholder, never an inbound
#: sender (FlaskChannelIntegration.binding_connects_the_channel).
CONNECTED_BY_TOOL = 'agent_registered'

#: Seconds a caller of send_threadsafe waits for the channel to confirm a
#: send.  A send still running then may yet be delivered: the caller says
#: "pending, do not resend" (/channels/send's 202), never "not sent".
CHANNEL_SEND_WAIT_S = 30

#: How long probe_login waits for a mail server to accept or refuse a login
#: before the connect is refused as "did not answer".
ACCOUNT_LOGIN_WAIT_S = 30

#: The webhook secret names built from a channel's name
#: ('{CHANNEL}' + suffix), read by the webhook signature gate below.
_WEBHOOK_SECRET_SUFFIXES = ('_APP_SECRET', '_CHANNEL_SECRET', '_WEBHOOK_SECRET',
                            '_VERIFY_TOKEN')

#: FlaskChannelIntegration.env_names(), computed once.
_ENV_NAMES = None

#: Why the latest build of each channel type on this thread was refused, in
#: words its owner reads, kept beside register_channel's bool (whose callers
#: keep reading the bool): written by _build_adapter, read through
#: build_refusal by the caller that just built.  Each thread keeps its own:
#: boot restore builds channels on its thread, and one dict for the process
#: let its build clear (or set) a reason between the owner's build and the
#: owner's read, which a lock does not stop (rv_mc on 0e841af43).  Only a
#: reason the owner can use is kept; any other refusal is in the log alone.
_BUILD_REFUSALS = threading.local()


def _build_refusals() -> Dict[str, str]:
    """This thread's build refusals, by channel type."""
    refusals = getattr(_BUILD_REFUSALS, 'by_channel', None)
    if refusals is None:
        refusals = _BUILD_REFUSALS.by_channel = {}
    return refusals


def _missing_component(channel_type: str, error: ImportError) -> str:
    """What the owner of a channel whose library is not in this build is
    told: the component, by name and in plain words, and how it gets here
    (the owner's rule: a refusal hints at its fix).  On a desktop it comes
    with the app; on a server it is installed with HARTOS.  The install
    command stays in the log, for whoever makes the build."""
    from core.config_cache import is_bundled
    from .metadata import get_channel_metadata
    display = ((get_channel_metadata(channel_type) or {}).get('display_name')
               or channel_type)
    # The library's own name: a failed import names it (error.name); an
    # adapter's own guard says it first ("botbuilder not installed. ...").
    library = ((error.name or '').split('.')[0]
               or (str(error).split() or [''])[0].rstrip('.,:;'))
    component = f"the {display} connector" + (f" ({library})" if library else '')
    how = ('it arrives with a later app update' if is_bundled()
           else 'install HARTOS with its dependencies to add it')
    return f"this build is missing {component}; {how}"


class FlaskChannelIntegration:
    """
    Integrates channel adapters with the Flask-based agent API.

    This bridges the async channel adapters with the sync Flask app.
    """

    def __init__(
        self,
        agent_api_url: str = None,
        default_user_id: int = None,
        default_prompt_id: int = None,
        create_mode: bool = False,
        device_id: str = None,
    ):
        from core.constants import DEFAULT_USER_ID, DEFAULT_PROMPT_ID
        if default_user_id is None:
            default_user_id = DEFAULT_USER_ID
        if default_prompt_id is None:
            default_prompt_id = DEFAULT_PROMPT_ID
        if agent_api_url is None:
            # #62 inbound leg: reach the LIVE local HARTOS, not a hardcoded
            # :6777 (dead in bundled mode, where HARTOS serves in-process on
            # :5000).  Shared resolver with dispatch Tier-2 — no parallel path.
            from core.port_registry import get_local_backend_url
            agent_api_url = get_local_backend_url() + '/chat'
        self.agent_api_url = agent_api_url
        self.default_user_id = default_user_id
        self.default_prompt_id = default_prompt_id
        self.create_mode = create_mode
        self._device_id = device_id

        self.registry = get_registry()
        self.registry.set_agent_handler(self._handle_message)

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None

        # Persistent session manager (LRU cache + JSON persistence + 24h cleanup)
        from .session_manager import get_session_manager
        self._session_manager = get_session_manager()

        # Response router for fan-out, conversation logging, WAMP
        from .response.router import get_response_router
        self._response_router = get_response_router(registry=self.registry)

        # Self-chat handler — owner messaging their own WhatsApp number
        # becomes a private notebook-to-agent flow (persist + dispatch +
        # reply-in-thread, no fan-out). Feature gate: the owner's saved
        # switch in the admin channel config (self_chat.
        # saved_self_chat_setting), else the adapter's
        # extra.enable_self_chat_agent, default True.
        from .self_chat import SelfChatHandler
        self._self_chat = SelfChatHandler(
            agent_api_url=self.agent_api_url,
            owner_user_id=self.default_user_id,
            owner_prompt_id=self.default_prompt_id,
            device_id=self._device_id,
            session_manager=self._session_manager,
            response_router=self._response_router,
            registry=self.registry,
            get_loop=self.running_loop,
        )

    def _handle_message(self, message: Message) -> str:
        """
        Handle incoming message from any channel.

        Routes to Flask API and returns response. Resolves the
        Hevolve user_id via UserChannelBinding first — the user
        registered this channel (e.g. WhatsApp +1234) to their
        Hevolve account via Connect_Channel, and the binding row
        is the single source of truth for (channel, sender_id) →
        user_id. Falls back to the session cache and finally the
        configured default.
        """
        try:
            # Get or create persistent session (replaces plain dict)
            session = self._session_manager.get_session(
                message.channel, message.sender_id
            )

            # ── Self-chat short-circuit ──────────────────────────
            # Owner messaging their own number → private notebook-to-
            # agent flow (persist + dispatch + reply-in-thread, no
            # fan-out). Gated by the owner's saved switch (see
            # SelfChatHandler.is_self_message).
            if self._self_chat.is_self_message(message):
                logger.debug("self-chat from %s", message.sender_id)
                # SelfChatHandler.handle() ALREADY sends its own reply
                # (see its docstring) and returns that same text for
                # callers of handle() directly (e.g. its own unit tests).
                # But THIS caller is registry._route_to_agent, which
                # unconditionally re-sends whatever non-empty string it
                # gets back — so returning the text here made every
                # escalated self-chat turn deliver its reply TWICE
                # (found live 2026-08-31: two independent send_message
                # calls, ~1ms apart, one via self_chat's own
                # _send_reply_in_thread and one via _route_to_agent).
                # Returning None tells _route_to_agent "already handled,
                # nothing to send" — the same contract a mention-gated
                # group message already relies on.
                self._self_chat.handle(message, session)
                return None
            if self._self_chat.is_owner_message(message) and not message.is_group:
                # The owner's own note with self-chat switched OFF: Nunba
                # stays out of it.  It used to fall through to the path
                # below, which ran a /chat turn and fanned the reply out to
                # the owner's other channels (review of HARTOS #167); the
                # switch's help text promises a private self-chat.  A group
                # is not a note to themself: is_owner_message looks only at
                # the sender, so the owner's group messages (a mention of
                # the bot) go on to the group path below.
                logger.info("self-chat is off on %s; the owner's own message "
                            "is not sent to the agent", message.channel)
                return None

            # ── Resolve user_id ───────────────────────────────────
            # 1. UserChannelBinding (durable DB row written by
            #    Connect_Channel tool + response router)
            # 2. Session cache (in-memory per (channel, sender_id))
            # 3. Configured default
            # Without step 1, a WhatsApp user who bound their
            # account via Connect_Channel would still hit the chat
            # as user_id=10077 (default) and lose access to their
            # per-user memory / bindings / tool permissions.
            # The shared guest id must never be one identity for every
            # stranger: the relay JWT carries this id and /chat trusts the
            # JWT, so all unbound senders would share one agent session and
            # one memory.  An operator-configured default is kept.
            from core.constants import DEFAULT_USER_ID
            if session and session.user_id:
                fallback = session.user_id
            elif self.default_user_id == DEFAULT_USER_ID:
                fallback = f"{message.channel}:{message.sender_id}"
            else:
                fallback = self.default_user_id
            user_id = self._resolve_user_id_for_sender(
                channel=message.channel,
                sender_id=message.sender_id,
                fallback=fallback,
            )
            # prompt_id priority: session (user override) > per-channel config > global default
            prompt_id = (
                (session.prompt_id if session and session.prompt_id else None)
                or self._get_channel_prompt_id(message.channel)
                or self.default_prompt_id
            )

            # Track message in session history
            if session:
                session.add_message('user', message.content)

            # Skip if group and bot not mentioned (configurable)
            adapter = self.registry.get(message.channel)
            if adapter and message.is_group and not message.is_bot_mentioned:
                if adapter.config.require_mention_in_groups:
                    logger.debug(f"Ignoring group message without mention")
                    return None

            from .chat_contract import chat_reply, chat_turn_kept
            channel_context = {
                "channel": message.channel,
                "sender_id": message.sender_id,
                "sender_name": message.sender_name,
                "chat_id": message.chat_id,
                "is_group": message.is_group,
                "message_id": message.id,
            }

            logger.info(f"Routing message from {message.channel}:{message.sender_id} to agent")

            status, result = self.run_turn(
                user_id, prompt_id, message.content,
                channel_context=channel_context)

            if chat_turn_kept(status, result):
                # The message came while the agent was still answering this
                # person's earlier one: /chat kept it and answers it with
                # that turn, so there are no words now and none are owed.
                # None is "nothing to send" (the contract the self-chat and
                # the unmentioned group message above use), never '' -- that
                # is a failed turn, and the registry would send the failure
                # sentence asking them to try again (review rv_kept F1;
                # owner 2026-12-15: nothing is said for a kept message).
                # Their message is on their record all the same: logged, and
                # the binding kept, as for a message that got a reply
                # (review rv_e55a N2).
                self._record_the_persons_message(user_id, message, prompt_id)
                logger.info("message from %s:%s kept for the agent's running "
                            "turn; nothing sent", message.channel, message.sender_id)
                return None

            if status == 200:
                agent_reply = chat_reply(result)
                if not agent_reply.strip():
                    # This used to become "I processed your request." -- a
                    # success claim for a turn that produced nothing.  ''
                    # hands the failure to ChannelRegistry._route_to_agent,
                    # which warns and sends the canonical failure sentence.
                    logger.warning(
                        "Agent API returned 200 with no reply text for %s:%s "
                        "(keys=%s); the user gets the failure sentence",
                        message.channel, message.sender_id,
                        sorted(result) if isinstance(result, dict) else type(result).__name__)
                    return ''

                # Track response in session history
                if session:
                    session.add_message('assistant', agent_reply)

                self._record_the_persons_message(user_id, message, prompt_id)

                # Route response: WAMP desktop + fan-out to bound channels + log.
                # NOT the originating chat: returning agent_reply below hands it
                # to ChannelRegistry._route_to_agent, which is the one sender
                # for this chat, with the files the reply shows.
                self._response_router.route_response(
                    user_id=user_id,
                    response_text=agent_reply,
                    channel_context=channel_context,
                    fan_out=True,
                    reply_to_origin=False,
                )

                from .registry import media_markers
                return agent_reply + media_markers(user_id, result)
            else:
                logger.error(f"Agent API error: {status} - {result}")
                return "Sorry, I encountered an error processing your request."

        except requests.Timeout:
            logger.error("Agent API timeout")
            return "Sorry, the request timed out. Please try again."
        except Exception as e:
            logger.error(f"Error handling message: {e}")
            return "Sorry, an unexpected error occurred."

    def _record_the_persons_message(self, user_id, message: Message,
                                    prompt_id) -> None:
        """A channel message the agent took, on the person's record: their
        channel binding upserted and the message logged under the agent it
        was for (``prompt_id``).  For a message that
        got a reply and for one kept for the agent's running turn alike
        (_handle_message); a turn that failed records neither, as before."""
        self._response_router.upsert_binding(
            user_id, message.channel, message.sender_id, message.chat_id)
        self._response_router.log_user_message(
            user_id, message.channel, message.content, prompt_id=prompt_id)

    def run_turn(self, user_id, prompt_id, content: str, **fields) -> tuple:
        """Run one agent turn through the local /chat and return
        ``(status, body)``.

        The one /chat call of a channel message (_handle_message).  /chat is
        the agentic door (CREATE/REUSE with the agent ``prompt_id`` names);
        this only carries the words to it.  ``fields`` are the request's other
        /chat keys (channel_context, conversation_id, device_id, ...) and win
        over the integration's own create_mode and device_id.

        requests.Timeout and transport errors propagate: each caller tells
        its own user in its own way.
        """
        from .chat_contract import (
            agent_turn_timeout, chat_turn_request, chat_turn_result)
        # The body (both request keys, standalone HARTOS 'prompt' and bundled
        # Nunba 'text') and the person's own credentials, from the one
        # contract every turn sent for a person uses.  The headers matter:
        # without them central/regional answer 401 and every channel message
        # got "Sorry, I encountered an error processing your request."; with
        # the default 'system_daemon' identity every channel user shared one
        # agent session (2026-08-06; chat_turn_request says why).
        payload, _auth_headers = chat_turn_request(
            user_id, prompt_id, content,
            **{"create_agent": self.create_mode, "device_id": self._device_id,
               **fields})

        response = pooled_post(
            self.agent_api_url,
            json=payload,
            headers=_auth_headers,
            # 2 minute default for agent processing.  Overridable because
            # a multi-agent turn against a LOCAL model makes several LLM
            # calls (30-45s each on a 4B), blowing past 120s and replying
            # "Sorry, the request timed out" even though the agent went on
            # to produce a perfectly good answer.
            timeout=agent_turn_timeout(),
        )
        # A body that is not /chat's JSON keeps its words, for the caller's
        # error log and the phone's reply.
        return chat_turn_result(response)

    def _resolve_user_id_for_sender(
        self, channel: str, sender_id: str, fallback,
    ):
        """Resolve (channel_type, channel_sender_id) → Hevolve user_id
        via the UserChannelBinding table.

        Returns the bound user_id when the user has registered this
        channel via the Connect_Channel tool, otherwise the provided
        fallback (session cache or default). The lookup must never
        raise — binding DB failures log at debug and fall through so
        message handling is never blocked by a transient DB issue.
        """
        if not channel or not sender_id:
            return fallback
        try:
            from integrations.social.models import get_db, UserChannelBinding
        except ImportError:
            return fallback
        try:
            db = get_db()
            try:
                rows = db.query(UserChannelBinding).filter_by(
                    channel_type=str(channel).lower(),
                    channel_sender_id=str(sender_id),
                    is_active=True,
                ).all()
                for row in rows:
                    if not row.user_id or self.binding_connects_the_channel(
                            str(channel).lower(), row):
                        continue
                    logger.debug(
                        f"Channel binding resolved: {channel}:{sender_id} "
                        f"→ user_id={row.user_id}"
                    )
                    return row.user_id
            finally:
                try:
                    db.close()
                except Exception:
                    pass
        except Exception as e:
            logger.debug(
                f"UserChannelBinding lookup failed "
                f"({channel}:{sender_id}): {e}"
            )
        return fallback

    def _get_channel_prompt_id(self, channel_type: str) -> Optional[int]:
        """Read per-channel prompt_id from admin config (if set)."""
        try:
            from .admin.api import get_api
            api = get_api()
            config = api._channels.get(channel_type, {})
            pid = config.get('prompt_id')
            return int(pid) if pid else None
        except Exception:
            return None

    # ── Adapter factory import paths ─────────────────────────────
    # Maps channel_type → (module_path, factory_function_name).
    # Core adapters live in integrations.channels, extensions in
    # integrations.channels.extensions, hardware in .hardware.
    _ADAPTER_FACTORIES: Dict[str, tuple] = {
        'telegram':       ('.telegram_adapter',       'create_telegram_adapter'),
        'discord':        ('.discord_adapter',        'create_discord_adapter'),
        'whatsapp':       ('.whatsapp_adapter',       'create_whatsapp_adapter'),
        'slack':          ('.slack_adapter',           'create_slack_adapter'),
        'signal':         ('.signal_adapter',          'create_signal_adapter'),
        'imessage':       ('.imessage_adapter',        'create_imessage_adapter'),
        'google_chat':    ('.google_chat_adapter',     'create_google_chat_adapter'),
        'web':            ('.web_adapter',             'create_web_adapter'),
        # Extensions
        'teams':          ('.extensions.teams_adapter',          'create_teams_adapter'),
        'matrix':         ('.extensions.matrix_adapter',         'create_matrix_adapter'),
        'mattermost':     ('.extensions.mattermost_adapter',     'create_mattermost_adapter'),
        'nextcloud':      ('.extensions.nextcloud_adapter',      'create_nextcloud_adapter'),
        'rocketchat':     ('.extensions.rocketchat_adapter',     'create_rocketchat_adapter'),
        'messenger':      ('.extensions.messenger_adapter',      'create_messenger_adapter'),
        'instagram':      ('.extensions.instagram_adapter',      'create_instagram_adapter'),
        'twitter':        ('.extensions.twitter_adapter',        'create_twitter_adapter'),
        'line':           ('.extensions.line_adapter',            'create_line_adapter'),
        'viber':          ('.extensions.viber_adapter',           'create_viber_adapter'),
        'wechat':         ('.extensions.wechat_adapter',         'create_wechat_adapter'),
        'zalo':           ('.extensions.zalo_adapter',            'create_zalo_adapter'),
        'twitch':         ('.extensions.twitch_adapter',          'create_twitch_adapter'),
        'nostr':          ('.extensions.nostr_adapter',           'create_nostr_adapter'),
        'tlon':           ('.extensions.tlon_adapter',            'create_tlon_adapter'),
        'openprose':      ('.extensions.openprose_adapter',       'create_openprose_adapter'),
        'telegram_user':  ('.extensions.telegram_user_adapter',   'create_telegram_user_adapter'),
        'discord_user':   ('.extensions.discord_user_adapter',    'create_discord_user_adapter'),
        'zalo_user':      ('.extensions.zalo_user_adapter',       'create_zalo_user_adapter'),
        'bluebubbles':    ('.extensions.bluebubbles_adapter',     'create_bluebubbles_adapter'),
        'email':          ('.extensions.email_adapter',            'create_email_adapter'),
        'voice':          ('.extensions.voice_adapter',            'create_voice_adapter'),
    }

    # Env var fallbacks for token/credential per channel type
    _ENV_FALLBACKS: Dict[str, str] = {
        'telegram':  'TELEGRAM_BOT_TOKEN',
        'discord':   'DISCORD_BOT_TOKEN',
        'whatsapp':  'WHATSAPP_API_URL',
        'slack':     'SLACK_BOT_TOKEN',
        'signal':    'SIGNAL_PHONE_NUMBER',
        'teams':     'TEAMS_APP_PASSWORD',
        'matrix':    'MATRIX_ACCESS_TOKEN',
        'mattermost': 'MATTERMOST_TOKEN',
        'rocketchat': 'ROCKETCHAT_AUTH_TOKEN',
        'nextcloud': 'NEXTCLOUD_APP_PASSWORD',
        'twitch': 'TWITCH_ACCESS_TOKEN',
        'nostr': 'NOSTR_PRIVATE_KEY',
        'bluebubbles': 'BLUEBUBBLES_PASSWORD',
        'tlon': 'URBIT_CODE',
        'messenger': 'MESSENGER_PAGE_TOKEN',
        'instagram': 'INSTAGRAM_PAGE_TOKEN',
        'twitter': 'TWITTER_ACCESS_TOKEN',
        'viber': 'VIBER_AUTH_TOKEN',
        'zalo': 'ZALO_ACCESS_TOKEN',
        'wechat': 'WECHAT_APP_SECRET',
        'google_chat': 'GOOGLE_CHAT_WEBHOOK',
    }

    # Channels that register without any external token/credential.
    _NO_TOKEN_CHANNELS = ('web', 'imessage', 'openprose')

    # Credential keys a persisted UserChannelBinding may carry in
    # metadata_json, in resolution order.  The binding API stores the
    # credential under ITS OWN naming — discord rows hold 'bot_token' — which
    # is not necessarily the factory's parameter name
    # (create_discord_adapter takes 'token').  So whatever is found here is
    # handed to register_channel as the generic `token` and mapped to the real
    # parameter by _CHANNEL_SPECS / _credential_kwarg, reusing the one mapping
    # layer the live-registration path already uses rather than duplicating it.
    _BINDING_CREDENTIAL_KEYS = (
        'bot_token', 'token', 'access_token', 'auth_token',
        'personal_access_token', 'app_password', 'phone_number',
        'api_url', 'webhook_url', 'private_key',
    )

    # WhatsApp is deliberately NOT restored generically: its live adapter
    # needs the self-chat identity from the gateway, which only
    # _ensure_whatsapp_live_adapter (hart_intelligence_entry) resolves.
    # Restoring it here would build a second, identity-less adapter and
    # silently replace that one, since registry.register keys on
    # adapter.name.  That path runs when a pairing completes, NOT at boot, so
    # after a restart WhatsApp stays offline until it is re-paired; restore
    # reports that loudly rather than calling it handled.
    _RESTORE_EXCLUDED = ('whatsapp',)

    # Skip reasons that are not a failure: the channel is up, or will be
    # started by the boot configuration rather than by a binding.
    _RESTORE_BENIGN_SKIPS = ('already registered', 'no credential: boot config starts it')

    @classmethod
    def env_names(cls) -> frozenset:
        """Every environment variable a channel reads a token or credential
        from: _ENV_FALLBACKS, each _CHANNEL_SPECS extra's 'env', the webhook
        secrets this module builds from the channel name
        (_WEBHOOK_SECRET_SUFFIXES, WEBHOOK_VERIFY_TOKEN), and each adapter
        module's own ENV_SECRETS.  hartos.ai_key_vault.reads_from_env asks
        this, so a channel secret the owner stored reaches the adapter's env
        read.  Computed once; an adapter that cannot be imported is logged
        and adds nothing."""
        global _ENV_NAMES
        if _ENV_NAMES is not None:
            return _ENV_NAMES
        import importlib
        names = set(cls._ENV_FALLBACKS.values())
        for spec in cls._CHANNEL_SPECS.values():
            for extra in spec.get('extra', ()):
                if extra.get('env'):
                    names.add(extra['env'])
        names.add('WEBHOOK_VERIFY_TOKEN')
        for channel_type, (module_path, _factory) in cls._ADAPTER_FACTORIES.items():
            up = channel_type.upper()
            names.update(up + s for s in _WEBHOOK_SECRET_SUFFIXES)
            try:
                mod = importlib.import_module(module_path, __package__)
                names.update(getattr(mod, 'ENV_SECRETS', ()))
            except Exception:
                logger.warning("env_names: %s adapter not importable; its "
                               "declared credentials are not delivered",
                               channel_type, exc_info=True)
        _ENV_NAMES = frozenset(names)
        return _ENV_NAMES

    # Declarative specs for channels that need more than the single generic
    # `token`: the token maps to a differently-named factory param
    # (`token_param`) and/or extra credentials must be resolved.  This replaces
    # a per-channel elif ladder in register_channel — to support a new
    # multi-input channel, add a dict entry here instead of a code branch.
    #   token_param: factory kwarg the generic `token` maps to
    #   extra: list of {param, env?, default?, required?}
    #          (param doubles as the caller-supplied kwarg name)
    #          resolution order per extra: explicit kwarg -> env -> default;
    #          a missing `required` extra skips registration with a warning.
    #   account_param: for a channel that holds several accounts on one node,
    #          the setting that names the account (channel_account); each
    #          account gets its own adapter (ChannelRegistry accounts).
    #   account_settings: factory settings every account adapter is built
    #          with.
    _CHANNEL_SPECS: Dict[str, Dict[str, Any]] = {
        'email': {
            # One mailbox per adapter (EmailAdapter: one IMAP + SMTP login),
            # and a node may hold several, keyed by address: central sends
            # each goal's mail from the mailbox its config names (owner,
            # 2026-11-16).  The "token" is the IMAP host, the first field of
            # the setup form, which is what the bindings form already hands
            # over; the extras are optional so a node that keeps them in the
            # environment (create_email_adapter's EMAIL_* fallback) still
            # registers exactly as before.
            'token_param': 'imap_host',
            'account_param': 'email_address',
            # A goal's company mailbox reads its inbox for prospects' replies
            # only: the rest of its owner's mail stays unread there.
            'account_settings': {'mark_as_read': False},
            'extra': [
                {'param': 'smtp_host'},
                {'param': 'email_address'},
                {'param': 'password'},
            ],
        },
        'slack': {
            'token_param': 'bot_token',
            'extra': [
                # xapp- app-level token for Socket Mode's websocket.
                {'param': 'app_token', 'env': 'SLACK_APP_TOKEN', 'required': True},
            ],
        },
        'signal': {
            # "token" is the linked phone number; talks to signal-cli-rest-api.
            'token_param': 'phone_number',
            'extra': [
                {'param': 'api_url', 'env': 'SIGNAL_API_URL',
                 'default': 'http://localhost:8080'},
            ],
        },
        'matrix': {
            'token_param': 'token',
            'extra': [
                {'param': 'user_id', 'env': 'MATRIX_USER_ID', 'required': True},
                {'param': 'homeserver_url', 'env': 'MATRIX_HOMESERVER_URL',
                 'default': 'https://matrix.org'},
            ],
        },
        'mattermost': {
            # factory has no `token` param; the PAT must land on
            # personal_access_token or auth silently fails.
            'token_param': 'personal_access_token',
            'extra': [
                {'param': 'server_url', 'env': 'MATTERMOST_SERVER_URL',
                 'required': True},
            ],
        },
        'rocketchat': {
            # header auth (X-Auth-Token + X-User-Id) needs the token AND the
            # bot user_id, against a server_url.  (username/password login is
            # a separate mode not driven through the token path.)
            'token_param': 'auth_token',
            'extra': [
                {'param': 'server_url', 'env': 'ROCKETCHAT_URL', 'required': True},
                {'param': 'user_id', 'env': 'ROCKETCHAT_USER_ID', 'required': True},
            ],
        },
        'nextcloud': {
            # Nextcloud Talk uses Basic auth: the "token" is the bot's app
            # password, against a server_url + username.
            'token_param': 'app_password',
            'extra': [
                {'param': 'server_url', 'env': 'NEXTCLOUD_URL', 'required': True},
                {'param': 'username', 'env': 'NEXTCLOUD_USERNAME', 'required': True},
            ],
        },
        'teams': {
            # Bot Framework (create_teams_adapter): the "token" is the bot's
            # app password (client secret) from its Azure Bot registration;
            # app_id names that registration.  Both are setup fields, so the
            # owner's answer starts it like the other several-value channels.
            'token_param': 'app_password',
            'extra': [
                {'param': 'app_id', 'env': 'TEAMS_APP_ID', 'required': True},
            ],
        },
        'twitch': {
            # Twitch IRC-over-WS: the "token" is the OAuth access token; the
            # bot_username is required to authenticate the IRC login.  The
            # factory pulls client_id/client_secret/channels from env itself.
            'token_param': 'access_token',
            'extra': [
                {'param': 'bot_username', 'env': 'TWITCH_BOT_USERNAME', 'required': True},
            ],
        },
        'nostr': {
            # Nostr identity is a private key (hex/nsec); relays come from
            # NOSTR_RELAYS env or the adapter's defaults, so no extra params.
            # (Live relay connect/sign additionally needs secp256k1.)
            'token_param': 'private_key',
        },
        'bluebubbles': {
            # BlueBubbles iMessage bridge: the "token" is the server password,
            # against a server_url. (Needs python-socketio for the live link.)
            'token_param': 'password',
            'extra': [
                {'param': 'server_url', 'env': 'BLUEBUBBLES_SERVER_URL', 'required': True},
            ],
        },
        'tlon': {
            # Urbit/Tlon: the "token" is the ship +code; ship_name identifies
            # the ship, ship_url is the ship's HTTP endpoint (defaults local).
            'token_param': 'ship_code',
            'extra': [
                {'param': 'ship_name', 'env': 'URBIT_SHIP', 'required': True},
                {'param': 'ship_url', 'env': 'URBIT_URL',
                 'default': 'http://localhost:8080'},
            ],
        },
        'messenger': {
            # Meta Messenger (webhook-based; served by register_webhook_routes).
            # "token" is the page access token; app_secret validates inbound
            # signatures (optional) and verify_token gates the GET handshake.
            'token_param': 'page_access_token',
            'extra': [
                {'param': 'app_secret', 'env': 'MESSENGER_APP_SECRET'},
                {'param': 'verify_token', 'env': 'MESSENGER_VERIFY_TOKEN'},
            ],
        },
        'instagram': {
            # Meta Instagram — same Graph webhook model as Messenger.
            'token_param': 'page_access_token',
            'extra': [
                {'param': 'app_secret', 'env': 'INSTAGRAM_APP_SECRET'},
                {'param': 'verify_token', 'env': 'INSTAGRAM_VERIFY_TOKEN'},
            ],
        },
        'twitter': {
            # Twitter/X OAuth 1.0a — all four credentials required.
            'token_param': 'access_token',
            'extra': [
                {'param': 'consumer_key', 'env': 'TWITTER_CONSUMER_KEY', 'required': True},
                {'param': 'consumer_secret', 'env': 'TWITTER_CONSUMER_SECRET', 'required': True},
                {'param': 'access_token_secret', 'env': 'TWITTER_ACCESS_TOKEN_SECRET', 'required': True},
            ],
        },
        'viber': {
            # Viber bot: "token" is the auth token; bot_name is a display name.
            'token_param': 'auth_token',
            'extra': [
                {'param': 'bot_name', 'env': 'VIBER_BOT_NAME', 'default': 'Bot'},
            ],
        },
        'zalo': {
            # Zalo OA: "token" is the access token; oa_id identifies the OA;
            # app_id/app_secret optional (token refresh).
            'token_param': 'access_token',
            'extra': [
                {'param': 'oa_id', 'env': 'ZALO_OA_ID', 'required': True},
                {'param': 'app_id', 'env': 'ZALO_APP_ID'},
                {'param': 'app_secret', 'env': 'ZALO_APP_SECRET'},
            ],
        },
        'wechat': {
            # WeChat OA: "token" maps to app_secret; app_id required; the
            # factory's own `token` is the webhook verification token.
            'token_param': 'app_secret',
            'extra': [
                {'param': 'app_id', 'env': 'WECHAT_APP_ID', 'required': True},
                {'param': 'token', 'env': 'WECHAT_TOKEN'},
            ],
        },
        'google_chat': {
            # Google Chat (webhook-based): "token" is the outgoing webhook_url;
            # service_account_file optionally enables full Chat-API mode.
            'token_param': 'webhook_url',
            'extra': [
                {'param': 'service_account_file', 'env': 'GOOGLE_CHAT_SA_FILE'},
            ],
        },
    }

    def register_channel(self, channel_type: str, token: str = None, **kwargs) -> bool:
        """Register any channel adapter by type.

        Generic factory — replaces per-channel register_* methods.
        Falls back to env var if no token provided.  Returns True on success;
        on False, build_refusal says why when the build said so in words
        its owner can use.
        """
        built = self._build_adapter(channel_type, token, **kwargs)
        if built is None:
            return False
        adapter, account = built
        try:
            if account is None:
                self.registry.register(adapter)
            else:
                # Beside the channel's other accounts: a second mailbox never
                # replaces the first.
                self.registry.register(adapter, account=account)
            logger.info(f"{channel_type} adapter registered")
            return True
        except Exception as e:
            logger.warning(f"{channel_type} adapter registration failed: {e}")
            return False

    def _build_adapter(self, channel_type: str, token: str = None, **kwargs):
        """``(adapter, account)`` built from the channel's factory and these
        settings (``account``: the account it is, for a channel that holds
        several, else None), or None with the reason logged.  Registers
        nothing: register_channel registers it, probe_login only tries it.
        A refusal whose reason the owner can use is kept for build_refusal;
        each build starts with none, so a reason is never an earlier one's.
        """
        _build_refusals().pop(channel_type, None)
        factory_info = self._ADAPTER_FACTORIES.get(channel_type)
        if not factory_info:
            logger.warning(f"Unknown channel type: {channel_type}")
            return None

        module_path, factory_name = factory_info
        token = token or os.getenv(self._ENV_FALLBACKS.get(channel_type, ''))
        if not token and channel_type not in self._NO_TOKEN_CHANNELS:
            logger.warning(f"{channel_type} token not provided, skipping")
            return None

        # Build the factory call kwargs.  Multi-input channels (see
        # _CHANNEL_SPECS) map the generic `token` to their real param name and
        # resolve extra credentials from explicit kwarg -> env -> default,
        # skipping (with a warning) when a required one is missing.  Everything
        # else is a plain single-token (or no-token) factory call.
        call_kwargs = dict(kwargs)
        spec = self._CHANNEL_SPECS.get(channel_type)
        if spec:
            unmet = self.unmet_required_settings(channel_type, call_kwargs)
            if unmet:
                logger.warning(f"{channel_type} requires {', '.join(unmet)} — skipping")
                return None
            if token:
                call_kwargs[spec['token_param']] = token
            for p in spec.get('extra', ()):
                name = p['param']
                if call_kwargs.get(name):
                    continue  # explicit kwarg wins over env/default
                val = (os.getenv(p['env']) if p.get('env') else None) or p.get('default')
                if val:
                    call_kwargs[name] = val

        try:
            import importlib
            mod = importlib.import_module(module_path, package='integrations.channels')
            factory_fn = getattr(mod, factory_name)

            # Single-credential channels: resolve the credential's REAL param
            # name from the factory signature. Done here because it needs
            # factory_fn, which only exists after the import above.
            #
            # NOT a hardcoded `token=`. create_whatsapp_adapter takes
            # (api_url, phone_number, ...) and has NO `token` parameter, so
            # token= raises TypeError, the except below swallows it, and the
            # channel silently never registers. That is the exact bug
            # _credential_kwarg was written to fix — its test file says so:
            # "register_channel() returned False for every credential-based
            # channel whose factory doesn't happen to name its parameter
            # 'token', and no live adapter was ever constructed."
            #
            # So the two paths divide cleanly and neither is orphaned:
            # _CHANNEL_SPECS for multi-credential channels, signature
            # introspection for the single-credential rest.
            if not spec and token:
                call_kwargs.update(self._credential_kwarg(factory_fn, token))

            account = self.channel_account(channel_type, call_kwargs)
            if account is not None:
                call_kwargs.update(spec.get('account_settings') or {})
            return factory_fn(**call_kwargs), account
        except ImportError as e:
            # A library the adapter needs is not in this build (Teams'
            # botbuilder on a desktop whose python-embed does not carry it).
            # Nothing the owner types fixes that, so they are told which
            # component is missing and how it gets here, not "returned
            # False"; its install command stays in the log, for whoever
            # makes the build.
            logger.warning(f"{channel_type} adapter registration failed: {e}")
            _build_refusals()[channel_type] = _missing_component(channel_type, e)
            return None
        except Exception as e:
            logger.warning(f"{channel_type} adapter registration failed: {e}")
            return None

    def probe_login(self, channel_type: str, token: str = None,
                    wait_s: float = None, **kwargs) -> tuple:
        """``(ok, why, refused, answered)``: whether an adapter built from these settings
        logs in to its server (a mailbox: IMAP and SMTP).  Tried on a
        throwaway adapter on the adapters' loop, so nothing is registered,
        replaced or recorded, and a refused login leaves a running adapter of
        the same account as it was.  ``why`` says what went wrong, never a
        setting's value; it carries what the adapter was told, in the
        server's (or the network's) own words (EmailAdapter.connect_error),
        so the owner learns what to do.  ``refused``: the server answered
        the login with a refusal a new password can fix, as the adapter
        reports it beside connect's False (EmailAdapter.login_refused: an
        IMAP LOGIN answered NO with no response code or an RFC 5530
        credential code, an SMTP AUTH answered 535 or 534), the one outcome
        that says the settings themselves were not accepted.  A connect that
        returned False for any other reason (a server name that does not
        resolve, a refused connection, a timeout inside the adapter, an SMTP
        454 or 421, an IMAP NO with [LIMIT] or [ALERT]) is not refused: a
        right password is never read as wrong for it (reviews of 3f392fe2f,
        MUST 1, and d072f8ea6).  ``answered``: a server answered the login
        and did not refuse it (EmailAdapter.login_answered: an SMTP 454 or
        421, an IMAP NO with [LIMIT] or [ALERT], a BAD), so its words are
        what to act on; False when it was refused, and when no server
        answered (not resolved, refused or dropped connection, timeout).
        ``why`` says which of the three it was (review of 30911e8b6: a
        server that answered read "could not be reached").  A server that
        has not answered in ``wait_s`` (default ACCOUNT_LOGIN_WAIT_S) is
        "not answering": a login is not proven, and nothing is said about
        the password either."""
        wait_s = ACCOUNT_LOGIN_WAIT_S if wait_s is None else wait_s
        built = self._build_adapter(channel_type, token, **kwargs)
        if built is None:
            # The build's own reason when it gave one (a component missing
            # from this build); else the log has it.
            return False, (self.build_refusal(channel_type) or 'its settings '
                           'cannot be used to connect (see the server log)'), False, False
        adapter, _account = built
        loop, _started = self.ensure_running()
        if loop is None:
            return False, 'the channel event loop is not running on this node', False, False
        future = asyncio.run_coroutine_threadsafe(adapter.connect(), loop)
        try:
            if future.result(timeout=wait_s):
                return True, '', False, False
            told = getattr(adapter, 'connect_error', '') or ''
            said = f" ({told})" if told else ' (see the server log)'
            if getattr(adapter, 'login_refused', False) is True:
                return False, ('the server refused the login: the address or '
                               'the password was not accepted' + said), True, False
            if getattr(adapter, 'login_answered', False) is True:
                return False, ('the server answered the login without '
                               'refusing the password' + said), False, True
            return False, ('the server could not be reached, or the '
                           'connection failed before it answered the login'
                           + said), False, False
        except concurrent.futures.TimeoutError:
            future.cancel()
            return False, f'the server did not answer within {wait_s:g} seconds', False, False
        except Exception as e:
            logger.warning("%s login probe failed: %s", channel_type,
                           type(e).__name__)
            return False, 'the login could not be tried (see the server log)', False, False
        finally:
            # Closed in the background: the probe's answer does not wait on a
            # server that is slow to log out.
            closing = asyncio.run_coroutine_threadsafe(adapter.disconnect(), loop)
            closing.add_done_callback(
                lambda f: f.exception() and logger.warning(
                    "%s login probe: closing failed: %s", channel_type,
                    type(f.exception()).__name__))

    @classmethod
    def unmet_required_settings(cls, channel_type: str,
                                provided: Dict[str, Any] = None) -> list:
        """The required extra settings ``channel_type`` cannot run without,
        named by the env var an operator sets (or the parameter when it has
        no env var).  Empty when every one is supplied by ``provided``, the
        environment or its default.

        The one statement of this rule: register_channel refuses on it, and
        the connect tool uses it to tell a user WHICH setting the server
        lacks (Slack's SLACK_APP_TOKEN) instead of "returned False".
        """
        provided = provided or {}
        spec = cls._CHANNEL_SPECS.get(channel_type) or {}
        unmet = []
        for p in spec.get('extra', ()):
            if not p.get('required') or provided.get(p['param']):
                continue
            if (os.getenv(p['env']) if p.get('env') else None) or p.get('default'):
                continue
            unmet.append(p.get('env') or p['param'])
        return unmet

    @classmethod
    def build_refusal(cls, channel_type: str) -> Optional[str]:
        """Why the latest build of ``channel_type`` on this thread was
        refused, in words its owner reads (a component missing from this
        build, named, and how it gets here), beside register_channel's
        False; None when it was not refused, or was refused for a reason
        only the server log has."""
        return _build_refusals().get(channel_type)

    @classmethod
    def channel_account(cls, channel_type: str,
                        settings: Dict[str, Any] = None) -> Optional[str]:
        """The account ``settings`` connect, for a channel that holds several
        on one node (its spec's ``account_param``: email's address),
        normalised as the registry keys it; None for every other channel and
        for settings that name no account.  The one reader: register_channel
        registers the adapter under it, and the connect form, live wiring and
        boot restore find that account's adapter and binding by it."""
        from .registry import normalize_account
        param = (cls._CHANNEL_SPECS.get(channel_type) or {}).get('account_param')
        if not param:
            return None
        return normalize_account((settings or {}).get(param))

    @classmethod
    def binding_connects_the_channel(cls, channel_type: str, row) -> bool:
        """Whether a UserChannelBinding row records who CONNECTED the node's
        own channel rather than who writes in on it: the connect tool's
        placeholder sender (CONNECTED_BY_TOOL), or one of the channel's
        accounts (a mailbox the node sends from, whose settings it holds).
        Such a row never names an inbound sender's identity: an email From
        is anyone's to write, and resolving the company address to the
        owner let a stranger be the owner (review of ae390514f).

        This is only the KIND of a row, enough to keep it from naming an
        inbound sender.  It proves nothing about who holds a mailbox: a row
        counts as connecting one only through accounts_connecting."""
        if getattr(row, 'channel_sender_id', None) == CONNECTED_BY_TOOL:
            return True
        param = (cls._CHANNEL_SPECS.get(channel_type) or {}).get('account_param')
        meta = getattr(row, 'metadata_json', None)
        return bool(param) and isinstance(meta, dict) and param in meta

    @classmethod
    def without_account_setting(cls, channel_type: str, metadata) -> Dict[str, Any]:
        """``metadata`` without the key that names an account of
        ``channel_type`` (email's email_address), for a writer that stores a
        client's metadata verbatim (POST /api/social/channels/bindings).  A
        row that names a mailbox is a connect, and only register_channel,
        which starts the adapter with the credential, writes one."""
        param = (cls._CHANNEL_SPECS.get(channel_type) or {}).get('account_param')
        return {k: v for k, v in (metadata or {}).items() if k != param}

    @classmethod
    def mailbox_named(cls, db, channel_type: str, address) -> Optional[str]:
        """``address``, as the registry keys it, when it is an account of
        ``channel_type`` that THIS NODE holds: running in its registry, or
        connected by some account (accounts_connecting); else None.  What a
        binding body that names an address is checked against: a mailbox is
        connected through its connect form, which logs in, never by a binding
        that only says its name (review of 68f9fa4b1, R1)."""
        param = (cls._CHANNEL_SPECS.get(channel_type) or {}).get('account_param')
        account = cls.channel_account(channel_type, {param: address}) if param else None
        if account is None:
            return None
        if (get_channel_integration().registry.get_account(channel_type, account)
                is not None or cls.accounts_connecting(db, channel_type, account)):
            return account
        return None

    @classmethod
    def accounts_connecting(cls, db, channel_type: str, account) -> set:
        """The ids of the accounts that CONNECTED ``account`` of
        ``channel_type`` (a mailbox): the owners of its active binding rows
        for that account (found by the account as the registry keys it,
        channel_account) whose metadata names it: a non-empty address that
        equals it, opened when sealed (unseal_binding_metadata).  A row that
        merely has the key, with no value, another value or a value that
        cannot be opened, is not a connect: it holds no credential for the
        mailbox.  The one reader of who holds a mailbox: it decides who may
        send from it (outreach_crm_tools._may_use_mailbox) and whether
        another account may connect it (agent_tools.register_channel)."""
        from .registry import normalize_account
        from integrations.social.models import UserChannelBinding
        key = normalize_account(account)
        param = (cls._CHANNEL_SPECS.get(channel_type) or {}).get('account_param')
        if key is None or not param:
            return set()
        rows = db.query(UserChannelBinding).filter_by(
            channel_type=channel_type, channel_sender_id=key,
            is_active=True).all()
        return {str(row.user_id) for row in rows
                if cls.binding_connects_the_channel(channel_type, row)
                and normalize_account(unseal_binding_metadata(
                    channel_type, row.metadata_json).get(param)) == key}

    @staticmethod
    def _credential_kwarg(factory_fn, token: str) -> Dict[str, str]:
        """Map the caller's credential to the factory's OWN first parameter
        name, instead of always assuming ``token=``.

        Most adapter factories accept ``token``, but several don't:
        ``create_whatsapp_adapter(api_url=...)`` and
        ``create_signal_adapter(phone_number=..., api_url=...)`` both take
        the credential under a different name.  Passing ``token=`` to
        those either raised a TypeError (unexpected keyword argument) or —
        worse, for factories with a stray **kwargs catch-all — silently
        absorbed it into kwargs and left the real (required) parameter
        None, so the factory raised its own "required" ValueError instead.
        Either way, register_channel() failed for every credential-based
        channel whose factory doesn't happen to name its parameter
        ``token``. inspect the factory's actual signature instead of
        guessing.
        """
        import inspect
        try:
            params = list(inspect.signature(factory_fn).parameters.values())
        except (TypeError, ValueError):
            return {'token': token}
        names = [
            p.name for p in params
            if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
        ]
        if 'token' in names:
            return {'token': token}
        if names:
            return {names[0]: token}
        return {'token': token}

    # Keep legacy methods as thin delegates for backward compat
    def register_telegram(self, token: str = None, **kwargs) -> None:
        self.register_channel('telegram', token=token, **kwargs)

    def register_discord(self, token: str = None, **kwargs) -> None:
        self.register_channel('discord', token=token, **kwargs)

    def register_whatsapp(self, api_url: str = None, **kwargs) -> None:
        self.register_channel('whatsapp', token=api_url, **kwargs)

    def register_webhook_routes(self, app, path_prefix: str = '/channels/webhook') -> None:
        """Register ONE generic inbound-webhook endpoint for the webhook-based
        channels (line, messenger, instagram, twitter, viber, wechat, zalo,
        google_chat, ...).  Those adapters expose ``handle_webhook()`` but
        nothing HTTP-facing ever calls it — this is the missing seam.

        Routes (one rule, per channel_type):
          GET  {prefix}/<channel_type>  → Meta-style verification handshake:
                echoes ``hub.challenge`` when ``hub.verify_token`` matches
                ``<CHANNEL>_VERIFY_TOKEN`` (or ``WEBHOOK_VERIFY_TOKEN``).
          POST {prefix}/<channel_type>  → hands the raw body (+ signature
                header) to the adapter's ``handle_webhook``, which parses and
                ``_dispatch_message`` → agent.  A dict return (e.g.
                google_chat) becomes the inline JSON response.

        handle_webhook signatures vary (``body:str, signature`` | ``body:Dict``
        | ``data:Dict``), so arguments are mapped by introspection.  The
        coroutine is scheduled on the channel event loop (adapters live there).
        """
        import inspect
        from flask import request, jsonify, Response

        def _webhook_caller_is_authenticated(channel_type: str, raw: str):
            """Return None when the caller may post, else a Flask error tuple.

            THIS ROUTE IS PUBLIC BY NATURE — Meta/LINE/Viber dial it from their
            own infrastructure and cannot hold a HART credential — so it needs
            an auth model that is neither "open" nor "our API key".

            Two accepted proofs, checked in this order:

              1. KONG. When the deployment fronts HART with Kong
                 (HEVOLVE_TRUST_KONG=true, the flag integrations/social/auth.py
                 already defines for exactly this), Kong has authenticated the
                 caller and stamps X-Consumer-*. Reusing that flag rather than
                 inventing a second gateway convention keeps ONE answer to
                 "did the gateway vouch for this caller".

              2. PROVIDER SIGNATURE. The HMAC the platform computes over the
                 body with the app secret. This is the real webhook credential
                 and the only one Meta can present.

            FAILS CLOSED. Without either proof the request is rejected before
            any adapter runs. The adapters cannot be relied on for this: their
            own check is `if signature and not verify(...)`, which SKIPS
            verification entirely when the header is absent, and zalo's
            handle_webhook takes no signature parameter at all. So an
            unsigned POST would have been parsed and dispatched to the agent
            as a genuine user message — an unauthenticated injection into
            agent dispatch, which is what this gate exists to stop.
            """
            # (1) Kong-authenticated consumer.
            if _kong_stamped(request.headers):
                return None

            # (2) Provider signature over the raw body.
            secret = (os.getenv(f'{channel_type.upper()}_APP_SECRET')
                      or os.getenv(f'{channel_type.upper()}_CHANNEL_SECRET')
                      or os.getenv(f'{channel_type.upper()}_WEBHOOK_SECRET'))
            sig_hdr = (request.headers.get('X-Hub-Signature-256')
                       or request.headers.get('X-Hub-Signature')
                       or request.headers.get('X-Line-Signature')
                       or request.headers.get('X-Signature'))
            if secret and sig_hdr:
                import base64
                import hashlib
                import hmac as _hmac
                body = raw.encode('utf-8')
                # Strip ONLY a real algorithm prefix. Meta sends
                # "sha256=<hex>"; LINE sends bare base64 — and base64 PADDING
                # is '=', so a blind split('=', 1)[-1] mangles every padded
                # LINE signature into a mismatch. (Caught by the base64 case in
                # tests/unit/test_channel_webhook_auth.py, which is why that
                # case exists.)
                presented = sig_hdr.strip()
                for _pfx in ('sha256=', 'sha1=', 'sha512='):
                    if presented.lower().startswith(_pfx):
                        presented = presented[len(_pfx):]
                        break
                for algo in (hashlib.sha256, hashlib.sha1):
                    mac = _hmac.new(secret.encode('utf-8'), body, algo)
                    # Meta sends hex ("sha256=<hex>"); LINE sends base64.
                    for candidate in (mac.hexdigest(),
                                      base64.b64encode(mac.digest()).decode()):
                        if _hmac.compare_digest(candidate, presented):
                            return None

            logger.warning(
                "webhook %s REJECTED: no Kong consumer and no valid provider "
                "signature (secret_configured=%s, signature_header=%s)",
                channel_type, bool(secret), bool(sig_hdr))
            return jsonify({'error': 'unauthenticated webhook'}), 401

        def _channel_inbound_webhook(channel_type):
            adapter = self.registry.get(channel_type)

            if request.method == 'GET':
                mode = request.args.get('hub.mode')
                token = request.args.get('hub.verify_token')
                challenge = request.args.get('hub.challenge')
                expected = (os.getenv(f'{channel_type.upper()}_VERIFY_TOKEN')
                            or os.getenv('WEBHOOK_VERIFY_TOKEN'))
                if mode == 'subscribe' and challenge and expected and token == expected:
                    return Response(challenge, mimetype='text/plain')
                return ('verification failed', 403)

            # POST — AUTHENTICATE FIRST, before the adapter is touched.
            raw = request.get_data(as_text=True)
            # Channels whose adapter validates the inbound request itself
            # (e.g. Bot Framework's JWT, checked fail-closed inside
            # process_activity) opt out of the Kong/HMAC gate: that gate's
            # proofs (Kong stamp or provider HMAC over the body) do not fit a
            # bearer-JWT auth model.  Such an adapter MUST authenticate in its
            # own handle_webhook — the opt-in is explicit via
            # webhook_self_authenticates.
            # Strict identity check: only an explicit boolean True opts out, so
            # a truthy stand-in (e.g. a test double's auto-attribute) can never
            # silently disable the gate.
            if getattr(adapter, 'webhook_self_authenticates', False) is not True:
                denied = _webhook_caller_is_authenticated(channel_type, raw)
                if denied is not None:
                    return denied

            if adapter is None:
                return jsonify({'error': f'no adapter registered for {channel_type}'}), 404
            handler = getattr(adapter, 'handle_webhook', None)
            if not callable(handler):
                return jsonify({'error': f'{channel_type} has no webhook handler'}), 400
            if self._loop is None:
                return jsonify({'error': 'channel event loop not running'}), 503

            sig = (request.headers.get('X-Hub-Signature-256')
                   or request.headers.get('X-Hub-Signature')
                   or request.headers.get('X-Line-Signature')
                   or request.headers.get('X-Signature'))

            # Map raw body + signature onto handle_webhook's actual params.
            call: Dict[str, Any] = {}
            for i, p in enumerate(inspect.signature(handler).parameters.values()):
                ann = str(p.annotation)
                if i == 0 or p.name in ('body', 'data', 'payload'):
                    wants_dict = ('Dict' in ann or 'dict' in ann or p.name == 'data')
                    if wants_dict:
                        try:
                            call[p.name] = json.loads(raw) if raw else {}
                        except Exception:
                            call[p.name] = {}
                    else:
                        call[p.name] = raw
                elif p.name in ('signature', 'sig'):
                    call[p.name] = sig
                elif p.name == 'event_type':
                    call[p.name] = request.headers.get('X-Event-Type', '')
                elif p.name in ('auth_header', 'authorization', 'auth'):
                    # Bearer-JWT channels (Bot Framework) validate this header
                    # themselves inside handle_webhook.
                    call[p.name] = request.headers.get('Authorization', '')

            try:
                fut = asyncio.run_coroutine_threadsafe(handler(**call), self._loop)
                result = fut.result(timeout=30)
            except Exception as e:
                logger.warning(f"webhook {channel_type} handler error: {e}")
                return jsonify({'error': str(e)}), 500

            if isinstance(result, dict):
                return jsonify(result)  # e.g. google_chat inline reply
            return ('', 200)

        app.add_url_rule(
            f'{path_prefix}/<channel_type>',
            'channel_inbound_webhook',
            _channel_inbound_webhook,
            methods=['GET', 'POST'],
        )
        logger.info(
            f"Channel inbound-webhook route registered at {path_prefix}/<channel_type>")

    def set_user_session(
        self,
        channel: str,
        sender_id: str,
        user_id: int,
        prompt_id: int,
    ) -> None:
        """Set user session mapping for a channel sender."""
        session = self._session_manager.get_session(channel, sender_id, user_id=user_id, prompt_id=prompt_id)

    def _run_async_loop(self) -> None:
        """Run asyncio event loop in background thread."""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        try:
            self._loop.run_until_complete(self.registry.start_all())
            self._loop.run_forever()
        finally:
            self._loop.run_until_complete(self.registry.stop_all())
            self._loop.close()

    # ── The adapters' event loop, for callers on other threads ──────────
    # The loop is owned here (created in _run_async_loop).  ChannelRegistry
    # has no loop of its own, and a worker thread has none either, so every
    # caller outside the loop reaches adapters through these three methods.

    def running_loop(self) -> Optional[asyncio.AbstractEventLoop]:
        """The adapters' event loop if it is running, else None."""
        loop = self._loop
        return loop if loop is not None and loop.is_running() else None

    def ensure_running(self, timeout_s: float = 5.0) -> tuple:
        """Start the adapters' loop if needed; return ``(loop, started_now)``.

        Entry points that skip hartos_bootstrap never call start(), so the
        loop can be absent when a binding is wired on demand.  start() is
        idempotent.  ``started_now`` is True when this call triggered start():
        the loop's first act is registry.start_all(), which starts adapters
        registered BEFORE this call, so a caller must not start them again.
        ``loop`` is None if the loop did not come up within ``timeout_s``.
        """
        loop = self.running_loop()
        if loop is not None:
            return loop, False
        self.start()
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            loop = self.running_loop()
            if loop is not None:
                return loop, True
            time.sleep(0.1)
        logger.warning(
            "Channel event loop did not come up within %.1fs of start(): "
            "no adapter can send or receive until it does", timeout_s)
        return None, True

    def send_threadsafe(self, channel: str, chat_id: str, text: str, *,
                        wait: Optional[float] = None, **kwargs):
        """Send through the registry from any thread.

        Returns None when the loop is not running.  Otherwise returns the
        concurrent Future, or -- with ``wait`` seconds -- its SendResult.
        """
        loop = self.running_loop()
        if loop is None:
            logger.warning(
                "Channel send to %s/%s NOT delivered: the channel event loop "
                "is not running (start() never ran or its thread died)",
                channel, chat_id)
            return None
        future = asyncio.run_coroutine_threadsafe(
            self.registry.send_to_channel(channel, chat_id, text, **kwargs),
            loop,
        )
        return future.result(timeout=wait) if wait is not None else future

    @classmethod
    def _credential_token_keys(cls, channel_type: str) -> list:
        """The metadata keys a binding's credential is read from, in order:
        the channel's own ``token_param``, then the generic list."""
        spec = cls._CHANNEL_SPECS.get(channel_type)
        keys = []
        if spec and spec.get('token_param'):
            keys.append(spec['token_param'])
        keys.extend(k for k in cls._BINDING_CREDENTIAL_KEYS if k not in keys)
        return keys

    @classmethod
    def credential_metadata_keys(cls, channel_type: str) -> set:
        """Every metadata key _binding_credentials reads for this channel:
        the credential keys plus the channel's declared extra params."""
        spec = cls._CHANNEL_SPECS.get(channel_type) or {}
        keys = set(cls._credential_token_keys(channel_type))
        keys.update(p.get('param') for p in spec.get('extra', ())
                    if p.get('param'))
        return keys

    @classmethod
    def _binding_credentials(
        cls, channel_type: str, meta: Dict[str, Any],
    ) -> tuple:
        """Extract ``(credential, extra_kwargs)`` from a binding's
        metadata_json for the given channel type.

        The credential is looked up under the channel's own ``token_param``
        first (signal stores 'phone_number', slack 'bot_token'), then under
        the generic key list.  For multi-input channels the declared `extra`
        params are passed through when the binding carries them, so a stored
        value beats the env fallback — matching register_channel's documented
        "explicit kwarg wins over env/default" precedence.
        """
        spec = cls._CHANNEL_SPECS.get(channel_type)
        keys = cls._credential_token_keys(channel_type)

        token = None
        used_key = None
        for k in keys:
            v = meta.get(k)
            if isinstance(v, str) and v.strip():
                token, used_key = v.strip(), k
                break

        extras: Dict[str, str] = {}
        if spec:
            for p in spec.get('extra', ()):
                name = p.get('param')
                v = meta.get(name)
                if name and name != used_key and isinstance(v, str) and v.strip():
                    extras[name] = v.strip()
        return token, extras

    def restore_persisted_channels(self) -> Dict[str, Any]:
        """Re-register channel adapters from persisted UserChannelBinding rows.

        Bindings survive a restart — that is the table's stated purpose — but
        the live adapters did not: nothing read them back at boot, so every
        HARTOS restart left Discord/Telegram/Slack/Signal disconnected until
        someone re-POSTed the binding by hand.  WhatsApp was the only channel
        with a rehydration path; this generalises it to the rest.

        Exactly ONE adapter can exist per channel_type (registry.register keys
        on adapter.name), so where several bindings share a channel_type the
        most recently updated active one wins — the same row a manual rebind
        would pick.  Channels already registered are left alone, so explicit
        env/code registration keeps precedence and this is idempotent.  A
        channel that holds several accounts (_CHANNEL_SPECS account_param:
        email) is restored per account instead (_restore_accounts).

        Never raises: a binding that cannot be restored is logged and skipped,
        because one bad row must not stop the server from booting.
        """
        summary: Dict[str, Any] = {'restored': [], 'skipped': {}}
        if os.environ.get(
            'HEVOLVE_CHANNEL_RESTORE', '1',
        ).strip().lower() in ('0', 'false', 'no', 'off'):
            logger.info("Channel restore disabled (HEVOLVE_CHANNEL_RESTORE)")
            return summary

        try:
            from integrations.social.models import get_db, UserChannelBinding
        except ImportError as e:
            logger.warning(
                "Channel restore skipped: social models not importable, so "
                "persisted channel bindings stay disconnected: %s", e)
            return summary

        try:
            db = get_db()
            try:
                rows = db.query(UserChannelBinding).filter_by(
                    is_active=True,
                ).all()
                # Newest first.  updated_at is NULL on legacy rows, so fall
                # back to id, which is autoincrement and therefore monotonic.
                rows.sort(
                    key=lambda r: (r.updated_at or datetime.min, r.id or 0),
                    reverse=True,
                )

                # Group by channel, preserving the newest-first order.  The
                # newest row is NOT automatically the one to use: a channel
                # commonly has several bindings and the most recent can be
                # credential-less (an out-of-band pair, or a stale row from an
                # ad-hoc script).  Picking it and stopping would skip the
                # channel entirely and restore nothing, silently — so walk the
                # candidates until one actually registers.
                by_channel: Dict[str, list] = {}
                for row in rows:
                    ct = (row.channel_type or '').strip().lower()
                    if ct:
                        by_channel.setdefault(ct, []).append(row)

                for ct, candidates in by_channel.items():
                    if ct in self._RESTORE_EXCLUDED:
                        summary['skipped'][ct] = 'not restored at boot: re-pair to reconnect'
                        continue
                    if ct not in self._ADAPTER_FACTORIES:
                        summary['skipped'][ct] = 'no adapter factory'
                        continue
                    if (self._CHANNEL_SPECS.get(ct) or {}).get('account_param'):
                        restored, reason = self._restore_accounts(ct, candidates)
                        summary['restored'].extend([ct] * restored)
                        if reason:
                            summary['skipped'][ct] = reason
                        continue
                    if self.registry.get(ct) is not None:
                        summary['skipped'][ct] = 'already registered'
                        continue

                    reason = 'no stored credential'
                    for row in candidates:
                        meta = unseal_binding_metadata(ct, row.metadata_json)
                        token, extras = self._binding_credentials(ct, meta)
                        if not token:
                            # A credential-less row is not a configuration:
                            # upsert_binding writes one for every inbound
                            # message's channel.  Restoring a no-token channel
                            # from it (web) would open a listener -- on
                            # 0.0.0.0 on a standalone node -- that nobody
                            # enabled.  Those channels start from boot config.
                            if ct in self._NO_TOKEN_CHANNELS:
                                reason = 'no credential: boot config starts it'
                            continue
                        if self.register_channel(ct, token=token, **extras):
                            summary['restored'].append(ct)
                            reason = None
                            break
                        # register_channel already logged why; a stale token
                        # on a newer row shouldn't mask an older working one.
                        reason = 'registration failed'
                    if reason:
                        summary['skipped'][ct] = reason
            finally:
                try:
                    db.close()
                except Exception as e:
                    logger.warning("Channel restore: closing the DB session "
                                   "failed: %s", e)
        except Exception as e:
            logger.warning("Channel restore failed; persisted channel "
                           "bindings stay disconnected: %s", e, exc_info=True)
            return summary

        if summary['restored']:
            logger.info(
                f"Restored {len(summary['restored'])} channel adapter(s) "
                f"from persisted bindings: {', '.join(summary['restored'])}"
            )
        # A binding whose channel stays offline is a failure the user sees
        # (the bot is silent there), so say which and why.
        dead = {ct: why for ct, why in summary['skipped'].items()
                if why not in self._RESTORE_BENIGN_SKIPS}
        if dead:
            logger.warning(
                "Channel bindings NOT restored, these channels stay offline: %s",
                ', '.join(f'{ct} ({why})' for ct, why in sorted(dead.items())))
        elif not summary['restored']:
            logger.info(
                f"No channel adapters restored from bindings "
                f"(skipped: {summary['skipped'] or 'none'})"
            )
        return summary

    def _restore_accounts(self, channel_type: str, candidates: list) -> tuple:
        """Restore every account of a channel that holds several (email):
        each from the newest of its bindings (``candidates`` come newest
        first) that carries a credential and names the account.  Returns
        ``(how many were registered, why the channel is not fully back or
        None)``; an account already registered is left alone."""
        restored, seen, failed, already = 0, set(), False, False
        for row in candidates:
            meta = unseal_binding_metadata(channel_type, row.metadata_json)
            token, extras = self._binding_credentials(channel_type, meta)
            account = self.channel_account(channel_type, extras)
            if not token or account is None or account in seen:
                continue
            seen.add(account)
            if self.registry.get_account(channel_type, account) is not None:
                already = True
                continue
            if self.register_channel(channel_type, token=token, **extras):
                restored += 1
            else:
                failed = True       # register_channel already logged why
        if failed:
            return restored, 'registration failed'
        if not restored:
            return 0, 'already registered' if already else 'no stored credential'
        return restored, None

    def start(self) -> None:
        """Start all channel adapters in background thread."""
        if self._thread and self._thread.is_alive():
            logger.warning("Channels already running")
            return

        # Credential-in-environment channels, for every boot path (bundled
        # hartos_bootstrap calls start() too).  Driven off _ENV_FALLBACKS —
        # the same declarative map register_channel itself reads — so there is
        # one list, and it covers every channel in it (google_chat included).
        #
        # register_channel resolves the env var itself, so passing no token is
        # enough; the getenv here only decides whether it is worth attempting
        # (heavy SDK modules must not be imported speculatively).
        # _RESTORE_EXCLUDED applies here too: WhatsApp from WHATSAPP_API_URL
        # would build the identity-less adapter that its dedicated
        # rehydration path exists to avoid (see _RESTORE_EXCLUDED).
        for _ct, _env in self._ENV_FALLBACKS.items():
            if (_ct in self._ADAPTER_FACTORIES and os.environ.get(_env)
                    and _ct not in self._RESTORE_EXCLUDED
                    and self.registry.get(_ct) is None):
                self.register_channel(_ct)

        # Re-wire adapters persisted in UserChannelBinding BEFORE the loop
        # thread starts: _run_async_loop's first act is registry.start_all(),
        # which connects whatever is registered by then.  Registering here
        # therefore needs no extra lifecycle machinery.
        self.restore_persisted_channels()

        self._thread = threading.Thread(target=self._run_async_loop, daemon=True)
        self._thread.start()
        logger.info("Channel adapters started in background")

    def stop(self) -> None:
        """Stop all channel adapters."""
        if self._loop:
            self._loop.call_soon_threadsafe(self._loop.stop)

        if self._thread:
            self._thread.join(timeout=5)

        logger.info("Channel adapters stopped")

    def get_status(self) -> Dict[str, str]:
        """Get status of all channels."""
        return {
            name: status.value
            for name, status in self.registry.get_status().items()
        }


# Global integration instance
_integration: Optional[FlaskChannelIntegration] = None


def get_channel_integration() -> FlaskChannelIntegration:
    """Get or create the global channel integration."""
    global _integration
    if _integration is None:
        _integration = FlaskChannelIntegration()
    return _integration


def seal_binding_credential(channel_type: str, value: str) -> str:
    """The form a channel credential is kept in on its UserChannelBinding:
    encrypted with the secrets vault's key (SecretsManager.encrypt_value).

    Without HEVOLVE_MASTER_KEY there is no key, and the credential is kept
    in plain text anyway: it is what brings the channel back after a restart
    (restore_persisted_channels).  That is said loudly, naming the channel
    and never the value.  The one sealer for both binding writers (the
    register_channel tool and POST /api/social/channels/bindings)."""
    try:
        from security.secrets_manager import SecretsManager
        return SecretsManager.get_instance().encrypt_value(value)
    except (RuntimeError, ImportError) as e:
        logger.warning(
            "%s credential stored in PLAIN TEXT in its channel binding (%s). "
            "Set HEVOLVE_MASTER_KEY and connect the channel again to store it "
            "encrypted.", channel_type, e)
        return value
    except Exception as e:
        # Any other vault failure used to escape, and the whole connect
        # (POST /bindings, the register_channel tool) died with it.  Kept as
        # a keyless node keeps it, and said louder: this one is a fault.
        logger.error(
            "%s credential stored in PLAIN TEXT in its channel binding: the "
            "vault failed to encrypt it (%s: %s)", channel_type,
            type(e).__name__, e)
        return value


#: The metadata keys of a binding that a client may be shown, when they are
#: stored plain: where the channel is (the servers, the ports) and what to
#: call it.  An allowlist: a credential (a password, an app password, a
#: token, a sealed blob) is never on it, and a key nobody listed is not shown.
PUBLIC_BINDING_METADATA = frozenset({
    'display_name', 'imap_host', 'smtp_host', 'imap_port', 'smtp_port'})


def binding_for_client(binding) -> Dict[str, Any]:
    """A UserChannelBinding as a client may read it: ``binding.to_dict()``
    with its metadata_json cut to what may be shown.  THE one serializer of a
    binding for a client: GET /bindings, the create, preferred and pairing
    replies all answer through it, so a credential does not leave the server
    whatever route returns the row (design D8-c).  The model's own to_dict
    lives in hevolve-database, where this cannot change it.

    NOTHING IS DECRYPTED for a client.  metadata_json holds what a client
    wrote as well as what register_channel wrote, so opening a sealed value
    here made the listing a decryption oracle for any ciphertext the caller
    holds, open to anyone who can sign up (review of fb9c8646d, M1).  What is
    shown: the PUBLIC_BINDING_METADATA keys whose values are stored plain
    (a sealed one is dropped), and, for a channel that holds several accounts
    (a mailbox), the account itself, which is the row's own channel_sender_id,
    on a row that carries the account setting."""
    out = binding.to_dict()
    meta = out.get('metadata_json')
    if not isinstance(meta, dict):
        return out
    from security.secrets_manager import SEALED_PREFIX
    shown = {k: v for k, v in meta.items()
             if k in PUBLIC_BINDING_METADATA
             and isinstance(v, (str, int, float, bool))
             and not str(v).startswith(SEALED_PREFIX)}
    channel_type = getattr(binding, 'channel_type', None) or out.get('channel_type')
    param = (FlaskChannelIntegration._CHANNEL_SPECS.get(channel_type) or {}).get(
        'account_param')
    if param and param in meta and out.get('channel_sender_id'):
        shown[param] = out['channel_sender_id']
    out['metadata_json'] = shown
    return out


def unseal_binding_metadata(channel_type: str, meta) -> Dict[str, Any]:
    """A copy of a binding's metadata_json with every sealed credential
    opened (plain-text values, from before sealing or a keyless node, read
    as they are).  A credential that cannot be opened is left out, with an
    error: its ciphertext must never reach an adapter as the token.

    Only the keys a credential is read from are opened
    (FlaskChannelIntegration.credential_metadata_keys).  metadata_json also
    carries what the client sent, and a sealed-looking value under any
    other key is copied as stored, never decrypted."""
    out: Dict[str, Any] = {}
    if not isinstance(meta, dict):
        return out
    from security.secrets_manager import SEALED_PREFIX, SecretsManager
    openable = FlaskChannelIntegration.credential_metadata_keys(channel_type)
    for key, value in meta.items():
        if (isinstance(value, str) and value.startswith(SEALED_PREFIX)
                and key in openable):
            try:
                value = SecretsManager.get_instance().decrypt_value(value)
            except ValueError as e:
                logger.error(
                    "%s: the stored %s cannot be decrypted (%s); the channel "
                    "stays offline until it is connected again",
                    channel_type, key, e)
                continue
        out[key] = value
    return out


def _kong_stamped(headers) -> bool:
    """True if Kong authenticated the caller upstream and stamped its identity
    on the request. Trusted ONLY when HEVOLVE_TRUST_KONG=true — otherwise any
    client could forge the X-Consumer-* headers directly. Single source for the
    Kong-vouch check shared by the webhook gate and the /channels/send gate
    (was copy-pasted in both — DRY consolidation, behaviour-identical)."""
    if os.environ.get('HEVOLVE_TRUST_KONG', '').lower() != 'true':
        return False
    return bool(headers.get('X-Consumer-ID')
                or headers.get('X-Consumer-Username')
                or headers.get('X-Consumer-Custom-ID'))


def _channel_send_authenticated(req) -> bool:
    """Is the caller authorized to POST /channels/send?

    ``/channels/send`` relays a message through ANY registered channel to ANY
    ``chat_id``. Left open it is a spoof/spam relay — a reachable caller can
    impersonate the node to arbitrary recipients. Its sibling
    ``/channels/webhook`` is carefully gated by
    ``_webhook_caller_is_authenticated`` (fails closed), but this route shipped
    with no gate at all, and it lives in NEITHER of the security middleware's
    protected tuples (``ADMIN_PATHS`` / ``NETWORK_PROTECTED_PATHS``), so the
    app-level auth in ``security/middleware.py`` never covered it on any tier —
    it was public on flat, regional AND central.

    This mirrors the model that middleware already applies to state-mutating
    operator routes, reusing the SAME primitives so there is ONE answer to "is
    this caller authenticated", never a parallel auth scheme:

      * ``NUNBA_BUNDLED`` single-user in-process desktop → trusted, exactly as
        the middleware's ``check_api_auth`` early-returns for it.
      * KONG vouched — ``HEVOLVE_TRUST_KONG=true`` and an ``X-Consumer-*`` stamp
        present. The same proof the sibling webhook gate accepts.
      * A configured ``HEVOLVE_API_KEY`` presented as ``X-API-Key`` (constant
        time), the shared key the middleware's ``_require_api_key_or_bearer``
        honors.
      * A signed-in account that may configure this node
        (``integrations.social.auth.may_configure_node``, the #121 rule
        admin_bp's gate applies): on central the operator, elsewhere the
        one person using it.  Resolved by the same token lookup that gate
        uses, so a deleted account's token sends nothing.

    Fails closed: anything else is unauthenticated.
    """
    # (0) Bundled single-user desktop is trusted — the desktop UI and the
    #     in-process test client have no network exposure.
    if os.environ.get('NUNBA_BUNDLED'):
        return True

    # (1) Kong authenticated the caller upstream and stamped its identity.
    if _kong_stamped(req.headers):
        return True

    # (2) Shared API key.
    expected_key = os.environ.get('HEVOLVE_API_KEY', '')
    if expected_key:
        import hmac as _hmac
        presented = req.headers.get('X-API-Key', '')
        if presented and _hmac.compare_digest(presented, expected_key):
            return True

    # (3) A signed-in account that may configure this node: on central the
    #     operator, elsewhere the one person using it -- the #121 rule,
    #     resolved exactly as admin_bp's gate does.  Any decodable JWT used
    #     to pass on every tier, so a self-registered account relayed
    #     through central's bot (#132).  A lookup that raises answers 500,
    #     as admin_bp's does: refused either way.
    auth_header = req.headers.get('Authorization', '')
    if auth_header.startswith('Bearer '):
        from integrations.social.auth import _get_user_from_token, may_configure_node
        user, db = _get_user_from_token(auth_header[7:])
        try:
            return may_configure_node(user)
        finally:
            if db:
                db.close()

    return False


def register_status_routes(app, integration: FlaskChannelIntegration) -> None:
    """Register GET /channels/status and POST /channels/send for an EXISTING
    integration instance, without touching the ``_integration`` singleton.

    Split out of init_channels() so a caller that already holds the live
    integration (e.g. standalone main()'s get_channel_integration(), which
    may have been lazily created earlier by an on-demand path like
    _ensure_whatsapp_live_adapter) can get these two routes wired up too,
    instead of going through init_channels() — which unconditionally
    constructs a NEW FlaskChannelIntegration and overwrites the global,
    orphaning whatever the existing singleton had already set up. Same
    "standalone launcher never did X" gap as the webhook routes and the web
    channel registration (see the callers in hart_intelligence_entry.py).
    """
    if not app:
        return

    @app.route("/channels/status", methods=["GET"])
    def channel_status():
        return integration.get_status()

    @app.route("/channels/send", methods=["POST"])
    def channel_send():
        from flask import request, jsonify

        # AUTHENTICATE FIRST — before the body is read or any message is
        # sent. Unauthenticated, this route is an outbound spoof/spam relay
        # (see _channel_send_authenticated). Fail closed on every exposed
        # tier; only bundled single-user desktop is trusted.
        if not _channel_send_authenticated(request):
            return jsonify({"error": "Authentication required"}), 401

        data = request.json
        channel = data.get("channel")
        chat_id = data.get("chat_id")
        text = data.get("text")

        if not all([channel, chat_id, text]):
            return jsonify({"error": "Missing required fields"}), 400

        try:
            result = integration.send_threadsafe(
                channel, chat_id, text, wait=CHANNEL_SEND_WAIT_S)
        except concurrent.futures.TimeoutError:
            # The send is still running on the adapter loop and may yet be
            # delivered.  Unhandled, this was a bare 500, which tells a
            # caller to retry -- and the retry sent the message twice.
            logger.warning(
                "/channels/send to %s/%s still in progress after %ds; "
                "answered 202, not retried", channel, chat_id,
                CHANNEL_SEND_WAIT_S)
            return jsonify({
                "success": None,
                "pending": True,
                "error": (f"Send still in progress after "
                          f"{CHANNEL_SEND_WAIT_S}s; it may still be "
                          f"delivered. Do not resend."),
            }), 202
        if result is None:
            return jsonify({"error": "Channels not running"}), 503
        return jsonify({
            "success": result.success,
            "message_id": result.message_id,
            "error": result.error,
        })


def init_channels(app=None, config: Dict[str, Any] = None) -> FlaskChannelIntegration:
    """
    Initialize channel integrations.

    Call this from your Flask app startup:

        from integrations.channels.flask_integration import init_channels

        app = Flask(__name__)
        channels = init_channels(app)
        channels.register_telegram()
        channels.start()

    Args:
        app: Flask app instance (optional)
        config: Configuration dict (optional)

    Returns:
        FlaskChannelIntegration instance
    """
    config = config or {}
    from core.constants import DEFAULT_USER_ID, DEFAULT_PROMPT_ID

    integration = FlaskChannelIntegration(
        agent_api_url=config.get("agent_api_url", "http://localhost:6777/chat"),
        default_user_id=config.get("default_user_id", DEFAULT_USER_ID),
        default_prompt_id=config.get("default_prompt_id", DEFAULT_PROMPT_ID),
        create_mode=config.get("create_mode", False),
        device_id=config.get("device_id"),
    )

    global _integration
    _integration = integration

    register_status_routes(app, integration)

    return integration
