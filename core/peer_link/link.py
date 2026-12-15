"""
PeerLink — persistent WebSocket connection to a single peer.

Trust-boundary-aware encryption:
  SAME_USER: Your own devices — ANY network (LAN, WAN, regional).
             No encryption (plain WebSocket). Trust based on authenticated
             user identity (same user_id), NOT network proximity.
             LAN discovered via UDP beacon; WAN discovered via compute_mesh
             or gossip when user_id matches.
  PEER:      Another user's device. E2E encrypted (AES-256-GCM session key).
             They cannot inspect your payload.
  RELAY:     Traffic passing through intermediate node. E2E encrypted.
             Relay sees only opaque bytes.

Wire format:
  Text frame:   {"ch":"gossip","id":"msg123","d":{...}}
  Binary frame: [1B channel_id][4B msg_id_hash][payload bytes]

  For PEER/RELAY trust: entire frame is AES-256-GCM encrypted before sending.
  For SAME_USER: sent as-is (plain).

Session lifecycle:
  1. WebSocket connect (ws:// for LAN, wss:// for WAN)
  2. Handshake: exchange node identity (Ed25519 pub key + X25519 pub key)
  3. If PEER/RELAY: ECDH key exchange -> derive session_key
  4. Mutual Ed25519 signature verification
  5. Exchange capabilities (GPU, models, tier)
  6. Ready — multiplexed channels active

  Key rotation: new ECDH every 3600 seconds (forward secrecy)
"""
import hashlib
import json
import logging
import os
import struct
import threading
import time
import uuid
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger('hevolve.peer_link')


def _enforcement_mode() -> str:
    """This node's enforcement mode, from the ONE resolver that owns it.

    ``security.master_key.get_enforcement_mode`` defaults to 'hard' and says
    why: hard is the correct default for Sybil resistance, and soft or warn
    are for local dev.  Both handshake checks below used to read
    ``os.environ.get('HEVOLVE_ENFORCEMENT_MODE') == 'hard'`` instead, which
    inverts that default -- with the variable unset the comparison is False,
    so an unsigned handshake was ACCEPTED on exactly the nodes that had never
    been configured.  Measured 2026-09-21: unset on the owner's main desktop
    (process, machine and user scopes all empty) and on the laptop at
    192.168.0.15, so both were accepting unsigned handshakes while every
    other caller of get_enforcement_mode() on the same machine read 'hard'.

    Fail-CLOSED on a resolver that cannot be reached: a node that cannot
    determine its own posture must not assume the weakest one.
    """
    try:
        from security.master_key import get_enforcement_mode
        return get_enforcement_mode()
    except Exception as e:
        logger.warning(
            "peer_link: enforcement mode unreadable (%s); assuming 'hard'", e)
        return 'hard'


def _enforcement_is_hard() -> bool:
    return _enforcement_mode() == 'hard'


#: Consecutive immediate empty receives before `_receive_loop` calls the link
#: dead. With a 60s recv timeout, a healthy idle link produces one per minute,
#: so reaching this many in quick succession means the socket is not blocking at
#: all. Sized well above any plausible burst of genuine timeouts.
_MAX_EMPTY_RECVS = 100

#: Requests a link answers at once (frames flagged 'rq', see _answer_request).
#: Each runs on its own thread so a slow handler cannot stall the receive loop;
#: this bounds how many a connected peer can start.  Past it a request is
#: dropped unanswered and the sender's own timeout applies, as it would with a
#: busy node.
_MAX_CONCURRENT_REQUESTS = 8

#: Channels whose handlers do real work for the asking peer and whose result is
#: only useful as a reply.  A frame there that does not ask for a reply (no
#: 'rq') is ignored, so a peer cannot start that work inline on the receive
#: thread, outside the bound above, with nobody waiting for the result.
_REQUEST_ONLY_CHANNELS = frozenset({'compute'})

#: A peer leaving says so on 'control' before it closes: link.close() sends
#: 'bye', a phone's PeerLinkClient.disconnect() sends 'disconnect'.  On a relay
#: socket this frame, sealed, is the only close that ends a link (relay.py
#: ignores a bare close once the link is sealed).
_GOODBYE_TYPES = frozenset({'bye', 'disconnect'})


def _is_recv_timeout(exc: BaseException) -> bool:
    """Is this exception "no message arrived in time", as opposed to a real fault?

    THE DISTINCTION IS LOAD-BEARING, so it is one function with one caller
    (`_ws_recv`) rather than an inline guess. A timeout is the normal idle case
    and must keep the receive loop running; ANY other error means the link is
    finished and must reach `_receive_loop`'s handler so the link is retired.
    Getting this backwards is what burned a CPU core for hours on the live node.

    Matched by TYPE NAME, not by isinstance, deliberately: the two supported
    WebSocket libraries raise different types, either may be absent (the
    connect() path falls back between them), and importing them here to build an
    isinstance tuple would create an import that the rest of this module does
    not need and that would fail on a node carrying only the other one.

      websockets      -> TimeoutError (builtin; socket.timeout is an alias of it
                         since 3.10, so the builtin covers both)
      websocket-client -> WebSocketTimeoutException
    """
    if isinstance(exc, TimeoutError):          # covers socket.timeout on 3.10+
        return True
    return type(exc).__name__ in ('WebSocketTimeoutException', 'TimeoutError')


class TrustLevel(Enum):
    SAME_USER = 'same_user'   # Own devices on ANY network (LAN + WAN + regional) — no encryption
    PEER = 'peer'             # Other user's device — E2E mandatory
    RELAY = 'relay'           # Through intermediate — E2E mandatory

    def trust_rank(self) -> int:
        """Numeric rank for trust comparison (higher = more trusted).

        G9: Used by the trust ratchet to prevent downgrade attacks.
        """
        return _TRUST_RANKS.get(self, 0)


# Trust ordering: RELAY < PEER < SAME_USER
_TRUST_RANKS = {
    TrustLevel.RELAY: 0,
    TrustLevel.PEER: 1,
    TrustLevel.SAME_USER: 2,
}


class LinkState(Enum):
    DISCONNECTED = 'disconnected'
    CONNECTING = 'connecting'
    HANDSHAKING = 'handshaking'
    CONNECTED = 'connected'
    CLOSING = 'closing'


# Channel IDs for binary frames — single source of truth is CHANNEL_REGISTRY
# in core.peer_link.channels. Re-exported here for backwards compatibility.
from core.peer_link.channels import (  # noqa: E402
    CHANNEL_IDS, CHANNEL_NAMES, device_may_send, device_send_types, device_unasked_types)

#: Verifies a phone's device_token from a HELLO (HARTOS #111): callable(token, peer_address)
#: -> the verdict shape of integrations.social.auth.verify_device_jwt, plus
#: 'peer_id' (the key's fingerprint) on 'ok'.  Injected by the host at boot
#: (PeerLinkManager.set_device_verifier, next to the API gate), the way
#: MessageBus.set_http_transport is: core must not import integrations.  No
#: verifier means a device HELLO is refused -- fail closed.
_DEVICE_VERIFIER: Optional[Callable[[str, str], dict]] = None


def set_device_verifier(fn: Optional[Callable[[str, str], dict]]) -> None:
    global _DEVICE_VERIFIER
    _DEVICE_VERIFIER = fn


#: Asks the owner about a peer that proved no identity: callable(peer_id,
#: address) -> True when the owner has already said yes to this peer, False
#: when they have not (the ask is filed and the card is in front of them).
#: Injected beside _DEVICE_VERIFIER and for the same reason -- core must not
#: import integrations.
#:
#: WHY an unsigned handshake asks instead of just refusing.  Enforcement mode
#: is a flag, and a flag that gates something useful must not decide alone:
#: before this, an unset flag ACCEPTED the stranger silently, and merely
#: fixing the default would have REFUSED them just as silently.  Both are the
#: same defect -- the owner is never shown a decision made on their behalf --
#: and the owner ruled against it: "do not gulp, the consent shd be shown
#: when a flag gates a useful logic" (2026-09-21).  The device path 60 lines
#: below has always worked this way: a phone whose key is not yet granted
#: files an ask and is refused THIS time, and the owner's Allow admits it on
#: the next attempt.  Measured 11:22:36 that day -- consent.request emitted
#: for device_access, two clients targeted, then "Device HELLO refused:
#: pending".  This is that same shape for the peer that never proved
#: anything, so one refusal in this function does not gulp while its
#: neighbour asks.
#:
#: No hook installed means refuse -- fail closed, like the device verifier.
_PEER_ADMISSION_ASK: Optional[Callable[[str, str], bool]] = None


def set_peer_admission_ask(fn: Optional[Callable[[str, str], bool]]) -> None:
    global _PEER_ADMISSION_ASK
    _PEER_ADMISSION_ASK = fn


#: Whether this node's device services are installed: the verifier above,
#: the mobile adapter (its 'mobile_paths') and the file channel -- what a
#: phone's calls and clips ride on.  A phone keeps the hello_ack's
#: capabilities for its whole session (PeerLinkManager.desktopApiLink reads
#: mobile_paths from them and never asks again), so a HELLO answered before
#: those services exist opens a link that can serve nothing.  Measured
#: 2026-10-19 13:11:57 on the installed desktop: the ack went out 24 s before
#: hartos_bootstrap step 5c advertised mobile_paths, and every Reel Studio
#: turn after it was refused on the phone ("not served (not_answered)")
#: until the link was remade.  Set (ready) unless a boot says otherwise:
#: hartos_bootstrap clears it before its device steps and sets it after
#: them, failing or not, and a device HELLO in between is answered
#: HELLO_REFUSED 'not_ready', which the phone re-dials on
#: (PeerLinkClient.refused -> scheduleReconnect).  A node HELLO is untouched.
_DEVICE_SERVICES_READY = threading.Event()
_DEVICE_SERVICES_READY.set()
#: The refusal a phone hears while the device services are installing.
NOT_READY = 'not_ready'


def device_services_pending() -> None:
    """The device services are being installed: a device HELLO is refused
    NOT_READY until device_services_ready()."""
    _DEVICE_SERVICES_READY.clear()


def device_services_ready() -> None:
    """The device services are installed (or their install is over): device
    HELLOs are answered again."""
    _DEVICE_SERVICES_READY.set()


def device_services_are_ready() -> bool:
    return _DEVICE_SERVICES_READY.is_set()

# Key rotation interval (seconds)
KEY_ROTATION_INTERVAL = 3600

#: X.509 SubjectPublicKeyInfo of an X25519 key: this 12-byte prefix, then the
#: 32-byte key.  An Android phone's JCA key encodes itself that way
#: (PeerLinkCrypto.getX25519PublicHex sent `public.encoded`), while a node sends
#: the raw 32 bytes -- the same split Ed25519 had (PeerLinkCrypto's
#: ED25519_SPKI_PREFIX).
_X25519_SPKI_PREFIX = bytes.fromhex('302a300506032b656e032100')


def _x25519_raw(public_hex: str) -> bytes:
    """A peer's X25519 public key as the 32 bytes X25519PublicKey reads,
    whether it arrived raw or X.509-wrapped."""
    key = bytes.fromhex(public_hex)
    if len(key) == len(_X25519_SPKI_PREFIX) + 32 and key.startswith(_X25519_SPKI_PREFIX):
        return key[len(_X25519_SPKI_PREFIX):]
    return key


def session_key_from(our_private, peer_public_hex: str) -> bytes:
    """The AES-256-GCM session key between our X25519 private key and a
    peer's public key (hex, raw or X.509-wrapped): X25519, then HKDF-SHA256.

    A phone derives the same 32 bytes (PeerLinkCrypto.sessionKeyFrom); one
    fixed-key vector pins both sides (tests/unit/test_peer_link_x25519_vector.py
    here, PeerLinkCryptoX25519InteropTest in the phone repo).
    """
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives import hashes

    shared_secret = our_private.exchange(
        X25519PublicKey.from_public_bytes(_x25519_raw(peer_public_hex)))
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b'hart-peerlink-session-v1',
        info=b'hart-peerlink-v1',
    ).derive(shared_secret)


#: A phone's device token sealed to this node (PeerLinkHandshake): AES-256-GCM
#: under the session key both ends derive from the phone's X25519 key in the
#: HELLO and this node's (session_key_from), nonce first, base64.  The phone
#: learned this node's key meeting it on its LAN (the hello_ack), so on the
#: relay -- where the desktop's router leg can be plaintext ws:// (relay.py
#: falls back when the TLS router is unreachable) -- the token crosses unread.
SEALED_DEVICE_TOKEN = 'device_token_sealed'


#: What a refused device HELLO is answered with, before the socket closes
#: (PeerLink._refuse_device): the reason and the refused HELLO's signature
#: ('answers'), under this node's signature and with its keys, the shape of a
#: hello_ack.  On the relay a phone has no HTTP call
#: to the desktop to learn its state from, so without this every refusal was
#: a 20-second wait for an ack that never came, and a phone whose seal no
#: longer opened re-dialled into that silence forever.
HELLO_REFUSED = 'hello_refused'
#: The reason a seal does not open here: the frame names this node's X25519
#: key, and a phone that pinned this node's Ed25519 key re-seals to it.
SEAL_NOT_OPENED = 'seal_not_opened'


def hello_names_device(hello: dict) -> bool:
    """Does this HELLO come from a phone: a device token, clear or sealed?"""
    return bool(hello.get('device_token') or hello.get(SEALED_DEVICE_TOKEN))


def open_sealed_device_token(sealed: str, peer_x25519_public: str) -> Optional[str]:
    """The device token a phone sealed to this node, or None (logged) when it
    does not open under this node's key."""
    try:
        import base64
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from security.channel_encryption import get_x25519_keypair
        our_private, _ = get_x25519_keypair()
        key = session_key_from(our_private, peer_x25519_public)
        data = base64.b64decode(str(sealed), validate=True)
        if len(data) < 13:  # 12 nonce + at least 1 byte
            raise ValueError('too short to be a sealed token')
        return AESGCM(key).decrypt(data[:12], data[12:], None).decode('utf-8')
    except Exception as e:
        logger.warning(f"A sealed device token did not open under this node's key: {e}")
        return None


def provable_user_id() -> str:
    """The user_id we can actually PROVE to a peer, or ''.

    Deliberately env-only, and deliberately NOT unified with the broader
    lookup in `link_manager._try_auto_upgrade`, which also falls back to
    `get_node_identity()['user_id']`. Those two answer different questions:

      * link_manager asks "is this peer mine?" — a local comparison, so the
        widest identity view is right there.
      * this asks "what can I demonstrate to a stranger?" — and the far side's
        `_verify_same_user_proof` reads HEVOLVE_USER_ID and nothing else, by
        design. `test_returns_false_when_local_user_id_missing` pins that
        fail-closed behaviour: with no env var "we don't even have an identity
        to prove". Widening this to match link_manager would only make us sign
        a value no verifier will ever check.

    So the divergence stays; what must not diverge is REQUESTING a trust level
    we cannot substantiate. `_try_auto_upgrade` gates its SAME_USER request on
    this function for that reason.
    """
    return os.environ.get('HEVOLVE_USER_ID', '')


def owns_same_user_links(user_id: str) -> bool:
    """Does ``user_id`` own this node's SAME_USER node links?

    A SAME_USER node link was proved over ``provable_user_id()`` -- the far
    side verified a signature over exactly that value -- so its far end
    belongs to THIS node's user.  A message naming no user is node-level
    data, which is that same user's.  A message of any other user (a
    regional or multi-user node serving someone who does not own it) is a
    third party's on those links: owner ruling 2026-09-26, egress to a node
    that is "not their node" is scrubbed.
    """
    user_id = str(user_id or '')
    return not user_id or user_id == provable_user_id()


class PeerLink:
    """Persistent WebSocket connection to a single peer.

    Encryption is determined by TrustLevel:
    - SAME_USER: plain (your own devices, trusted)
    - PEER/RELAY: AES-256-GCM with session key from X25519 ECDH
    """

    # 'node', or 'device' for a person's phone admitted on its HELLO's
    # device_token (HARTOS #111); user_id is that token's user, '' on a node.
    # Class-level so every reader of a link, and a mock built on the class,
    # sees a node unless the handshake said otherwise.
    kind = 'node'
    user_id = ''
    # True when the transport is shared with strangers (the relay,
    # core.peer_link.relay): the link then carries the X25519/AES-GCM
    # session whatever its trust, and refuses to run without one.
    requires_e2e = False

    def __init__(self, peer_id: str, address: str, trust: TrustLevel,
                 x25519_public_hex: str = '', ed25519_public_hex: str = '',
                 capabilities: Optional[dict] = None):
        self.peer_id = peer_id
        self.address = address  # host:port or ws:// URL
        self.trust = trust
        self.peer_x25519_public = x25519_public_hex
        self.peer_ed25519_public = ed25519_public_hex
        self.capabilities = capabilities or {}
        # A device is that user's own device (SAME_USER trust for delivery)
        # and never a node: channels.py's device policy bounds what it sends
        # and receives, and link_manager keeps it out of node authority, the
        # budget and eviction.
        self.kind = 'node'
        self.user_id = ''
        self.requires_e2e = False
        self._device_channel_warned: set = set()

        # G9: Trust ratchet — once trust is established at a level,
        # it can only be UPGRADED (never downgraded) during this session.
        # Prevents trust downgrade attacks where a MITM claims PEER after
        # SAME_USER was already verified.
        self._min_trust_level: TrustLevel = trust

        self._state = LinkState.DISCONNECTED
        self._ws = None
        self._session_key: Optional[bytes] = None  # AES-256 key (PEER/RELAY only)
        self._session_nonce_counter = 0
        self._key_established_at = 0.0
        self._lock = threading.Lock()
        self._message_handlers: Dict[str, List[Callable]] = {}
        self._pending_responses: Dict[str, threading.Event] = {}
        self._response_data: Dict[str, Any] = {}
        self._recv_thread: Optional[threading.Thread] = None
        self._request_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_REQUESTS)

        # Stats
        self._connected_at = 0.0
        self._last_activity = 0.0
        self._messages_sent = 0
        self._messages_received = 0
        self._bytes_sent = 0
        self._bytes_received = 0

    @property
    def state(self) -> LinkState:
        return self._state

    @property
    def is_connected(self) -> bool:
        return self._state == LinkState.CONNECTED

    @property
    def is_encrypted(self) -> bool:
        """E2E encryption active (PEER/RELAY trust, or a relay transport)."""
        return self._session_key is not None

    def _wants_session_key(self) -> bool:
        """PEER/RELAY trust always; any trust on a shared transport."""
        return self.trust in (TrustLevel.PEER, TrustLevel.RELAY) or self.requires_e2e

    def _encrypting(self) -> bool:
        """Frames after the handshake are sealed with the session key."""
        return self._session_key is not None and self._wants_session_key()

    @property
    def min_trust_level(self) -> TrustLevel:
        """The minimum trust level established during this session (ratchet floor)."""
        return self._min_trust_level

    def set_trust(self, new_trust: TrustLevel) -> bool:
        """Set trust level with ratchet enforcement (G9).

        Trust can only be UPGRADED, never downgraded during a session.
        Returns True if trust was set, False if downgrade was rejected.
        """
        if new_trust.trust_rank() < self._min_trust_level.trust_rank():
            logger.warning(
                f"Trust downgrade REJECTED for {self.peer_id[:8]}: "
                f"{new_trust.value} < {self._min_trust_level.value} (ratchet)")
            return False
        self.trust = new_trust
        # Ratchet upward
        if new_trust.trust_rank() > self._min_trust_level.trust_rank():
            self._min_trust_level = new_trust
            logger.info(
                f"Trust UPGRADED for {self.peer_id[:8]}: → {new_trust.value}")
        return True

    def owned_by(self, user_id: str) -> bool:
        """Is the far end of this link owned by ``user_id``?

        A device is its token's user's; a SAME_USER node is this node's
        user's (``owns_same_user_links``); a PEER or RELAY node is someone
        else's, including an own node that could not prove it.
        """
        user_id = str(user_id or '')
        if self.kind == 'device':
            return bool(user_id) and self.user_id == user_id
        if self.trust != TrustLevel.SAME_USER:
            return False
        return owns_same_user_links(user_id)

    @property
    def idle_seconds(self) -> float:
        # Monotonic: a backward wall-clock jump (RTC/NTP, #24) must never make an
        # idle (dead) link read as fresh — that keeps the idle-prune gate
        # (link_manager) from ever firing and skews the eviction score. The
        # 0.0 sentinel ("never active") still holds under monotonic.
        if self._last_activity == 0:
            return 0
        return time.monotonic() - self._last_activity

    def connect(self) -> bool:
        """Initiate outgoing connection to peer."""
        if self._state != LinkState.DISCONNECTED:
            return self._state == LinkState.CONNECTED

        self._state = LinkState.CONNECTING
        try:
            from core.peer_link.relay import RELAY_ADDRESS_SCHEME
            if self.address.startswith(RELAY_ADDRESS_SCHEME):
                # The peer's inbox on the relay (core.peer_link.relay): the
                # rung that answers from behind any NAT.
                from core.peer_link.relay import get_relay_hub
                hub = get_relay_hub()
                if hub is None or not hub.joined:
                    logger.debug(f"PeerLink relay dial to {self.peer_id[:8]}: "
                                 f"this node is not on the relay")
                    self._state = LinkState.DISCONNECTED
                    return False
                self._ws = hub.dial(self.address[len(RELAY_ADDRESS_SCHEME):])
                self.requires_e2e = True
            else:
                ws_url = self._resolve_ws_url()

                try:
                    import websockets.sync.client as ws_client
                    self._ws = ws_client.connect(ws_url, open_timeout=10,
                                                  close_timeout=5)
                except ImportError:
                    # Fallback: use websocket-client library
                    try:
                        import websocket
                        self._ws = websocket.WebSocket()
                        self._ws.connect(ws_url, timeout=10)
                    except ImportError:
                        logger.warning("No WebSocket library available (need websockets or websocket-client)")
                        self._state = LinkState.DISCONNECTED
                        return False

            self._state = LinkState.HANDSHAKING
            if not self._perform_handshake():
                self.close()
                return False
            self._seal_transport()

            self._state = LinkState.CONNECTED
            self._connected_at = time.monotonic()
            self._last_activity = time.monotonic()

            # Start receive loop
            self._recv_thread = threading.Thread(
                target=self._receive_loop, daemon=True,
                name=f'peerlink-recv-{self.peer_id[:8]}')
            self._recv_thread.start()

            logger.info(f"PeerLink connected to {self.peer_id[:8]} "
                       f"(trust={self.trust.value}, encrypted={self.is_encrypted})")
            return True

        except Exception as e:
            logger.debug(f"PeerLink connect failed to {self.peer_id[:8]}: {e}")
            # Give the socket back: a relay conversation left open counts
            # against the hub's cap, and past it every inbound HELLO is dropped.
            ws, self._ws = self._ws, None
            if ws is not None and hasattr(ws, 'close'):
                try:
                    ws.close()
                except Exception as close_err:
                    logger.debug(f"PeerLink socket close after a failed connect: {close_err}")
            self._state = LinkState.DISCONNECTED
            return False

    def accept(self, ws, handshake_data: dict) -> bool:
        """Accept incoming connection (called by link_manager's WS server)."""
        self._ws = ws
        self._state = LinkState.HANDSHAKING
        # A socket on a shared transport (core.peer_link.relay) says so.
        self.requires_e2e = bool(getattr(ws, 'requires_e2e', False))

        try:
            if not self._complete_handshake(handshake_data):
                self.close()
                return False
            self._seal_transport()

            self._state = LinkState.CONNECTED
            self._connected_at = time.monotonic()
            self._last_activity = time.monotonic()

            self._recv_thread = threading.Thread(
                target=self._receive_loop, daemon=True,
                name=f'peerlink-recv-{self.peer_id[:8]}')
            self._recv_thread.start()

            logger.info(f"PeerLink accepted from {self.peer_id[:8]} "
                       f"(trust={self.trust.value}, encrypted={self.is_encrypted})")
            return True
        except Exception as e:
            # #282: at DEBUG a failed accept of a phone's HELLO was invisible in server.log.
            logger.warning(f"PeerLink accept failed: {e}")
            self._state = LinkState.DISCONNECTED
            return False

    def _seal_transport(self) -> None:
        """Tell a shared transport (core.peer_link.relay) that this link holds
        its session key, so a bare close from the realm no longer ends it."""
        if self.requires_e2e and self._session_key is not None:
            seal = getattr(self._ws, 'seal', None)
            if callable(seal):
                seal()

    def send(self, channel: str, data: dict, wait_response: bool = False,
             timeout: float = 30.0, reply_to: str = '') -> Optional[dict]:
        """Send JSON message on a channel.

        Args:
            channel: Channel name (gossip, federation, compute, etc.)
            data: JSON-serializable dict
            wait_response: If True, block until response received.  The frame
                is flagged ('rq') so the far side's handler return value comes
                back as the reply; without the flag nothing is sent back.
            timeout: Max wait time for response
            reply_to: the id of the request this frame answers ('re').  Set
                only by the receive loop when it returns a handler's result.

        Returns:
            Response dict if wait_response=True, else None
        """
        if not self.is_connected or self._ws is None:
            return None

        msg_id = uuid.uuid4().hex[:12]
        envelope = {
            'ch': channel,
            'id': msg_id,
            'd': data,
        }
        if wait_response:
            envelope['rq'] = 1
        if reply_to:
            envelope['re'] = reply_to
        frame = json.dumps(envelope, separators=(',', ':'))

        frame_bytes = frame.encode('utf-8')

        # Encrypt for PEER/RELAY trust, and on a shared transport
        if self._encrypting():
            frame_bytes = self._encrypt(frame_bytes)

        event = None
        if wait_response:
            event = threading.Event()
            self._pending_responses[msg_id] = event

        try:
            self._ws_send(frame_bytes)
            self._messages_sent += 1
            self._bytes_sent += len(frame_bytes)
            self._last_activity = time.monotonic()
        except Exception as e:
            logger.debug(f"PeerLink send failed: {e}")
            self._pending_responses.pop(msg_id, None)
            self._handle_disconnect()
            return None

        if event:
            event.wait(timeout=timeout)
            self._pending_responses.pop(msg_id, None)
            return self._response_data.pop(msg_id, None)

        return None

    def send_binary(self, channel: str, data: bytes) -> bool:
        """Send binary data on a channel (sensor frames, etc.)."""
        if not self.is_connected or self._ws is None:
            return False

        ch_id = CHANNEL_IDS.get(channel, 0xFF)
        msg_id_bytes = struct.pack('>I', hash(time.time()) & 0xFFFFFFFF)
        frame = bytes([ch_id]) + msg_id_bytes + data

        if self._encrypting():
            frame = self._encrypt(frame)

        try:
            self._ws_send_binary(frame)
            self._messages_sent += 1
            self._bytes_sent += len(frame)
            self._last_activity = time.monotonic()
            return True
        except Exception:
            self._handle_disconnect()
            return False

    def on_message(self, channel: str, handler: Callable) -> None:
        """Register handler for incoming messages on a channel."""
        if channel not in self._message_handlers:
            self._message_handlers[channel] = []
        self._message_handlers[channel].append(handler)

    def _verify_same_user_proof(self, proof: str, peer_public_key: str) -> bool:
        """Verify that the peer is owned by the same user.

        Proof = peer signs our user_id with their Ed25519 key, and we
        verify that their user_id matches ours. This prevents an attacker
        from claiming SAME_USER trust without holding the user's key.
        """
        try:
            from security.node_integrity import verify_message_signature
            # The proof should be a signature of the local user_id
            local_user_id = os.environ.get('HEVOLVE_USER_ID', '')
            if not local_user_id or not peer_public_key:
                return False
            return verify_message_signature(peer_public_key, local_user_id, proof)
        except (ImportError, Exception) as e:
            logger.debug(f"SAME_USER proof verification failed: {e}")
            return False

    def close(self, reason: Optional[str] = None) -> None:
        """Close the connection.  ``reason``: why, said in the 'bye' (a
        phone logs it and redials: PeerLinkClient's 'bye' handler)."""
        if self._state == LinkState.CLOSING:
            return

        # Send bye BEFORE setting state — send() checks is_connected (state==CONNECTED)
        try:
            if self._ws:
                bye = {'type': 'bye'}
                if reason:
                    bye['reason'] = reason
                self.send('control', bye)
        except Exception:
            pass

        self._state = LinkState.CLOSING

        try:
            if self._ws:
                if hasattr(self._ws, 'close'):
                    self._ws.close()
        except Exception:
            pass

        self._ws = None
        self._session_key = None
        self._state = LinkState.DISCONNECTED
        logger.debug(f"PeerLink closed: {self.peer_id[:8]}")

    def get_stats(self) -> dict:
        return {
            'peer_id': self.peer_id,
            'state': self._state.value,
            'trust': self.trust.value,
            'encrypted': self.is_encrypted,
            'connected_seconds': (time.monotonic() - self._connected_at) if self._connected_at else 0,
            'idle_seconds': self.idle_seconds,
            'messages_sent': self._messages_sent,
            'messages_received': self._messages_received,
            'bytes_sent': self._bytes_sent,
            'bytes_received': self._bytes_received,
            'capabilities': self.capabilities,
        }

    # --- Internal: Handshake -------------------------------------------

    def _perform_handshake(self) -> bool:
        """Outgoing handshake: send our identity, receive theirs."""
        try:
            from security.node_integrity import get_public_key_hex, sign_json_payload
            from security.channel_encryption import get_x25519_public_hex
        except ImportError:
            logger.warning("Security modules not available — handshake failed")
            return False

        hello = {
            'type': 'hello',
            'node_id': self.peer_id,  # Will be overwritten with OUR id below
            'ed25519_public': get_public_key_hex(),
            'x25519_public': get_x25519_public_hex(),
            'trust_requested': self.trust.value,
            'protocol_version': 1,
            # SYMMETRY: _complete_handshake on the far side does
            # `self.capabilities = hello_data.get('capabilities', {})`, but nothing
            # ever WROTE this field, so every peer that ACCEPTED a link recorded {}
            # — only the ack direction (hello_ack below) ever carried capabilities.
            # A one-way exchange is not an exchange: the dialer learned the
            # acceptor's GPU/cpu/tier and the acceptor learned nothing, so
            # link_manager's GPU-aware eviction scoring and any capability routing
            # saw an empty dict for exactly half the fleet.
            #
            # This is the SAME read-before-write class this file already fixed once
            # for `user_id_proof` (see the comment in the SAME_USER block below):
            # a receiver read a field no sender wrote, it failed silently, and it
            # looked like "the peer just didn't send it". That one cost every node
            # its multi-device sync recipients. Fixing this BEFORE the inbound
            # listener lands (bootstrap hook #5) matters — with no listener today
            # the blast radius is nil, but the day the accept path goes live this
            # would ship as silent data loss on every inbound link.
            'capabilities': self._get_local_capabilities(),
            'timestamp': time.time(),
        }

        # Get our actual node_id
        try:
            from security.node_integrity import get_node_identity
            identity = get_node_identity()
            hello['node_id'] = identity.get('node_id', '')
        except Exception:
            pass

        # Prove SAME_USER instead of only asking for it.
        #
        # _complete_handshake on the far side reads 'user_id_proof' and grants
        # SAME_USER only when it verifies — but nothing in the codebase ever
        # WROTE that field, so every peer that asked for same_user was demoted
        # to PEER with "SAME_USER trust requested but no valid proof".  Since
        # message_bus._route_peerlink scopes every non-relay topic to
        # SAME_USER, multi-device sync (and the skill broadcast riding it) had
        # no recipients on any node.
        #
        # The signed value is the user_id itself, which is what
        # _verify_same_user_proof checks against ITS local user_id: same user
        # => same string => the signature verifies under our node key, which
        # the outer hello signature already binds to this handshake.
        if self.trust == TrustLevel.SAME_USER:
            try:
                from security.node_integrity import sign_message_hex
                local_user_id = provable_user_id()
                if local_user_id:
                    hello['user_id_proof'] = sign_message_hex(local_user_id)
                else:
                    logger.debug(
                        "SAME_USER requested but HEVOLVE_USER_ID is unset — "
                        "no proof to send, peer will demote us to PEER")
            except Exception as e:
                logger.debug(f"user_id_proof not attached: {e}")

        # Attach pre-trust contract (proves we agreed to hive terms)
        try:
            from security.pre_trust_contract import get_pre_trust_verifier
            from security.node_integrity import get_node_identity
            nid = get_node_identity().get('node_id', '')
            verifier = get_pre_trust_verifier()
            contract = verifier.get_contract(nid)
            if contract:
                hello['trust_contract'] = contract
        except Exception:
            pass  # Contract optional for SAME_USER trust

        hello['signature'] = sign_json_payload(hello)

        # Send hello
        hello_bytes = json.dumps(hello, separators=(',', ':')).encode('utf-8')
        self._ws_send(hello_bytes)

        # Receive hello back
        resp_bytes = self._ws_recv(timeout=10)
        if not resp_bytes:
            return False

        try:
            resp = json.loads(resp_bytes if isinstance(resp_bytes, str)
                            else resp_bytes.decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return False

        if resp.get('type') != 'hello_ack':
            return False

        # Verify their Ed25519 signature
        peer_ed25519 = resp.get('ed25519_public', '')
        peer_sig = resp.pop('signature', '')
        if peer_ed25519 and peer_sig:
            from security.node_integrity import verify_json_signature
            if not verify_json_signature(peer_ed25519, resp, peer_sig):
                logger.warning(f"Handshake signature verification failed for {self.peer_id[:8]}")
                return False
        elif _enforcement_is_hard():
            if not self._owner_admits_unsigned():
                return False
        else:
            logger.warning(
                f"Accepting an UNSIGNED handshake from {self.peer_id[:8]}: "
                f"enforcement is '{_enforcement_mode()}', not 'hard'. This "
                f"peer has proved no identity.")

        # Store peer's keys
        self.peer_ed25519_public = peer_ed25519
        self.peer_x25519_public = resp.get('x25519_public', '')
        self.capabilities = resp.get('capabilities', {})

        # Derive session key for PEER/RELAY trust, and on a shared transport
        if self._wants_session_key() and self.peer_x25519_public:
            self._derive_session_key()
        if self.requires_e2e and self._session_key is None:
            logger.warning(f"PeerLink relay link to {self.peer_id[:8]} refused: "
                           f"no session key, and a relay link is never plaintext")
            return False

        return True

    def _complete_handshake(self, hello_data: dict) -> bool:
        """Incoming handshake: we received their hello, send ack."""
        try:
            from security.node_integrity import (
                get_public_key_hex, sign_json_payload, verify_json_signature)
            from security.channel_encryption import get_x25519_public_hex
        except ImportError:
            return False

        # Verify their signature
        peer_sig = hello_data.pop('signature', '')
        peer_ed25519 = hello_data.get('ed25519_public', '')
        if peer_ed25519 and peer_sig:
            if not verify_json_signature(peer_ed25519, hello_data, peer_sig):
                logger.warning("Incoming handshake signature verification failed")
                return False
        elif _enforcement_is_hard():
            if not self._owner_admits_unsigned():
                return False
        else:
            logger.warning(
                f"Accepting an UNSIGNED incoming handshake from "
                f"{self.address}: enforcement is '{_enforcement_mode()}', not "
                f"'hard'. This peer has proved no identity.")

        self.peer_ed25519_public = peer_ed25519
        self.peer_x25519_public = hello_data.get('x25519_public', '')
        self.capabilities = hello_data.get('capabilities', {})
        # A phone that reads agent ids as 64-bit numbers says so in its HELLO
        # with a flat, signed top-level field (the phone signs flat JSON only,
        # PeerLinkWireFormat.buildHello), kept here with the rest of what the
        # peer said it can do.  Exactly 64 counts; the agent list reads it
        # (sync_engine.phone_reads_big_ids, #346).
        if hello_data.get('prompt_id_bits') == 64 and isinstance(self.capabilities, dict):
            self.capabilities = {**self.capabilities, 'prompt_id_bits': 64}

        # A phone's HELLO carries its device_token (HARTOS #111): the same
        # credential its HTTP calls bear, verified by the same verifier the
        # gate uses.  The signature above bound the HELLO to peer_ed25519;
        # the verdict's key must be that key, so token and socket are one
        # identity.  Only 'ok' admits; pending, denied and invalid close the
        # socket, and the phone learns its state over HTTP, where the ask is
        # filed and paced.  Trust is SAME_USER -- the owner said this device
        # is theirs -- with kind 'device' bounding everything else.
        device_token = hello_data.get('device_token')
        if not device_token and hello_data.get(SEALED_DEVICE_TOKEN):
            device_token = open_sealed_device_token(
                hello_data[SEALED_DEVICE_TOKEN], self.peer_x25519_public)
            if not device_token:
                logger.warning("Device HELLO refused: its sealed token does not open here")
                return self._refuse_device(SEAL_NOT_OPENED, peer_sig)
        if device_token and not _DEVICE_SERVICES_READY.is_set():
            # Answered now, this HELLO would get capabilities that name no
            # mobile_paths, and the phone keeps them for the session
            # (_DEVICE_SERVICES_READY above).  Refused with a reason, the
            # phone re-dials in seconds and meets the installed services.
            logger.info("Device HELLO refused: this node's device services are "
                        "still installing (not_ready); the phone re-dials")
            return self._refuse_device(NOT_READY, peer_sig)
        if device_token:
            refusal = self._device_refusal(peer_ed25519, peer_sig, str(device_token))
            if refusal:
                return self._refuse_device(refusal, peer_sig)
        elif not self._decide_node_trust(hello_data, peer_ed25519):
            return False

        # A shared transport carries nothing in the clear after this ack, so
        # the session key must exist BEFORE the ack goes out: without one the
        # HELLO is refused unanswered.
        if self.requires_e2e:
            if self.peer_x25519_public:
                self._derive_session_key()
            if self._session_key is None:
                logger.warning("PeerLink relay HELLO refused: no session key, "
                               "and a relay link is never plaintext")
                return False

        # Send ack
        ack = {
            'type': 'hello_ack',
            'ed25519_public': get_public_key_hex(),
            'x25519_public': get_x25519_public_hex(),
            'protocol_version': 1,
            'capabilities': self._get_local_capabilities(),
            'timestamp': time.time(),
        }
        ack['signature'] = sign_json_payload(ack)

        ack_bytes = json.dumps(ack, separators=(',', ':')).encode('utf-8')
        self._ws_send(ack_bytes)

        # Derive session key for PEER/RELAY trust (a relay link has one already)
        if (self._session_key is None and self._wants_session_key()
                and self.peer_x25519_public):
            self._derive_session_key()

        return True

    def _owner_admits_unsigned(self) -> bool:
        """Hard enforcement met an unsigned handshake: ask, don't just drop.

        True only when the owner has already said yes to this peer.  False
        refuses THIS attempt -- which is the whole point, since nothing has
        been proved -- but by then the ask is filed and the card is in front
        of them, so an Allow admits the peer on its next try.  That is the
        device path's behaviour (``_device_refusal`` -> 'pending' -> ask ->
        refuse -> granted -> admitted), and these two refusals sit in the
        same function; only one of them used to speak.

        Refuses quietly-but-loggedly when no ask hook is installed, which is
        the fail-closed default and the same rule _DEVICE_VERIFIER follows.
        An ask that raises refuses too: a broken consent path must not
        become an admission path.
        """
        who = self.peer_id[:8] if self.peer_id else self.address
        if _PEER_ADMISSION_ASK is None:
            logger.warning(
                f"Unsigned handshake from {who} refused (hard enforcement); "
                f"the owner was NOT asked -- no admission ask installed. "
                f"This peer has proved no identity.")
            return False
        try:
            if _PEER_ADMISSION_ASK(self.peer_id or '', self.address):
                logger.warning(
                    f"Admitting an UNSIGNED peer {who} at {self.address}: the "
                    f"owner granted it explicitly. It has proved no identity; "
                    f"the grant is on its network address alone.")
                return True
        except Exception as e:
            logger.warning(
                f"Unsigned handshake from {who} refused: the admission ask "
                f"failed ({e}). Refusing is the safe side of a broken ask.")
            return False
        logger.info(
            f"Unsigned handshake from {who} at {self.address} refused (hard "
            f"enforcement); the owner has been asked and can admit it.")
        return False

    def _device_refusal(self, peer_ed25519: str, peer_sig: str, device_token: str) -> str:
        """The verifier's word on a device HELLO (HARTOS #111): 'ok' for the
        key that signed the HELLO opens a SAME_USER link of kind 'device' for
        the token's user and returns ''; anything else, or no verifier,
        returns why it is refused (the verifier's reason, else its own
        status where it gave one: 'pending', 'denied', 'invalid',
        'update_app', 'reallow', 'reallow_denied', 'switch', 'switch_denied';
        'unavailable' when this node
        cannot verify a device now, whichever of its parts failed)."""
        if not (peer_ed25519 and peer_sig):
            logger.warning("Device HELLO without a signed key refused")
            return 'unsigned'
        if _DEVICE_VERIFIER is None:
            logger.warning("Device HELLO refused: no device verifier installed")
            return 'unavailable'
        try:
            verdict = _DEVICE_VERIFIER(device_token, self.address) or {}
        except Exception as e:
            logger.warning(f"Device verifier failed; refusing: {e}")
            return 'unavailable'
        if verdict.get('status') != 'ok':
            # The verdict's reason where it named one (HARTOS #306: the
            # phone is asked about again, 'reallow'; it signed as another
            # account than it was allowed as), so the phone hears why.
            status = str(verdict.get('reason') or verdict.get('status')
                         or 'invalid')
            logger.info(f"Device HELLO refused: {status}")
            return status
        if str(verdict.get('public_key', '')).lower() != str(peer_ed25519).lower():
            logger.warning("Device HELLO refused: token key is not the socket's key")
            return 'key_mismatch'
        user_id = str((verdict.get('payload') or {}).get('user_id') or '')
        if not user_id:
            logger.warning("Device HELLO refused: token names no user")
            return 'no_user'
        self.kind = 'device'
        self.user_id = user_id
        if verdict.get('peer_id'):
            self.peer_id = str(verdict['peer_id'])
        if not self.set_trust(TrustLevel.SAME_USER):
            logger.warning("Trust ratchet rejected SAME_USER for a device (should not happen)")
            return 'trust'
        return ''

    def _refuse_device(self, reason: str, hello_signature: str) -> bool:
        """Answer a refused device HELLO (HELLO_REFUSED) before the socket
        closes, signed like a hello_ack and naming this node's keys, so the
        phone hears why instead of waiting out its ack timeout.  'answers'
        is the refused HELLO's own signature: on the relay anyone in the realm
        can read a conversation, and a refusal replayed into another dial is
        not that dial's answer (the phone checks).  Returns False, the
        refusal, whether or not the answer could be sent."""
        try:
            from security.node_integrity import get_public_key_hex, sign_json_payload
            from security.channel_encryption import get_x25519_public_hex
            frame = {
                'type': HELLO_REFUSED,
                'reason': reason,
                'answers': str(hello_signature or ''),
                'ed25519_public': get_public_key_hex(),
                'x25519_public': get_x25519_public_hex(),
                'timestamp': time.time(),
            }
            frame['signature'] = sign_json_payload(frame)
            self._ws_send(json.dumps(frame, separators=(',', ':')).encode('utf-8'))
        except Exception as e:
            logger.warning(f"Device HELLO refused ({reason}); the refusal was not sent: {e}")
        return False

    def _decide_node_trust(self, hello_data: dict, peer_ed25519: str) -> bool:
        """A node's HELLO: trust decided locally, then its pre-trust contract."""
        # Determine trust LOCALLY — never accept trust_requested from wire.
        # SAME_USER requires proof: peer must present a user_id_signature
        # signed by the same user key we hold. Without proof → PEER.
        # G9: Trust ratchet enforced via set_trust() — cannot downgrade.
        requested_trust = hello_data.get('trust_requested', 'peer')
        if requested_trust == 'same_user':
            # Verify SAME_USER claim cryptographically
            user_proof = hello_data.get('user_id_proof', '')
            if user_proof and self._verify_same_user_proof(user_proof, peer_ed25519):
                if not self.set_trust(TrustLevel.SAME_USER):
                    logger.warning("Trust ratchet rejected SAME_USER (should not happen — upgrade)")
                    return False
            else:
                logger.warning("SAME_USER trust requested but no valid proof — setting PEER")
                if not self.set_trust(TrustLevel.PEER):
                    logger.warning("Trust ratchet rejected PEER downgrade from higher level")
                    return False
        else:
            if not self.set_trust(TrustLevel.PEER):
                logger.warning("Trust ratchet rejected PEER downgrade from higher level")
                return False

        # Verify pre-trust contract for PEER connections
        # SAME_USER (own devices) are exempt — trust is user identity based
        if self.trust != TrustLevel.SAME_USER:
            try:
                from security.pre_trust_contract import (
                    verify_trust_contract, TrustContract,
                    get_pre_trust_verifier,
                )
                contract_data = hello_data.get('trust_contract')
                if contract_data:
                    contract = TrustContract(**{
                        k: v for k, v in contract_data.items()
                        if k in TrustContract.__dataclass_fields__
                    })
                    ok, msg = verify_trust_contract(contract)
                    if not ok:
                        logger.warning(
                            f"Pre-trust contract rejected for "
                            f"{self.peer_id[:8]}: {msg}")
                        return False
                    # Register verified contract
                    get_pre_trust_verifier().register_contract(contract)
                    logger.info(
                        f"Pre-trust contract verified for {self.peer_id[:8]}")
            except ImportError:
                pass  # Module not available — allow legacy connections

        return True

    def _device_may_send(self, channel: str, frame: Any = None,
                         is_request: bool = False) -> bool:
        """Inbound frames from a device link reach a handler only on a
        channel the registry opens to devices, and on a channel that names
        its device frame types only as one of those types sent as a request
        (a turn nobody waits for is never started) -- or as one the channel
        names as sent unasked (a stream's bytes once it is open).  The first
        refusal per channel is logged, the rest are dropped quietly."""
        if self.kind != 'device':
            return True
        if device_may_send(channel, frame):
            if is_request or not device_send_types(channel):
                return True
            if frame.get('type') in device_unasked_types(channel):
                return True
            logger.debug(f"Device {self.peer_id} sent a non-request frame on "
                         f"'{channel}', where a device may only ask; dropped")
            return False
        if channel not in self._device_channel_warned:
            self._device_channel_warned.add(channel)
            logger.warning(f"Device {self.peer_id} sent on '{channel}', "
                           "which devices may not; dropped")
        return False

    def _derive_session_key(self):
        """Derive AES-256-GCM session key from X25519 ECDH."""
        try:
            from security.channel_encryption import get_x25519_keypair

            our_private, _ = get_x25519_keypair()
            self._session_key = session_key_from(our_private, self.peer_x25519_public)

            self._key_established_at = time.monotonic()
            self._session_nonce_counter = 0
            logger.debug(f"Session key derived for {self.peer_id[:8]}")
        except Exception as e:
            logger.warning(f"Session key derivation failed: {e}")
            self._session_key = None

    # --- Internal: Encryption ------------------------------------------

    def _encrypt(self, plaintext: bytes) -> bytes:
        """Encrypt with session key (AES-256-GCM). Prepends nonce."""
        if not self._session_key:
            return plaintext

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        # Check key rotation. Monotonic: a backward wall-clock jump must never
        # DELAY rotation (negative elapsed would read as "not yet due"), which
        # would keep a session key alive past its intended lifetime.
        if (time.monotonic() - self._key_established_at) > KEY_ROTATION_INTERVAL:
            self._derive_session_key()

        nonce = os.urandom(12)
        ct = AESGCM(self._session_key).encrypt(nonce, plaintext, None)
        return nonce + ct  # 12 bytes nonce + ciphertext

    def _decrypt(self, data: bytes) -> Optional[bytes]:
        """Decrypt with session key. Expects nonce prefix."""
        if not self._session_key:
            return data
        if len(data) < 13:  # 12 nonce + at least 1 byte
            return None

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = data[:12]
        ct = data[12:]
        try:
            return AESGCM(self._session_key).decrypt(nonce, ct, None)
        except Exception as e:
            logger.debug(f"Decrypt failed: {e}")
            return None

    # --- Internal: WebSocket I/O ---------------------------------------

    def _resolve_ws_url(self) -> str:
        """Resolve address to WebSocket URL."""
        addr = self.address
        if addr.startswith('ws://') or addr.startswith('wss://'):
            return addr
        # Default: plain WS for LAN, secure for WAN
        if self.trust == TrustLevel.SAME_USER:
            return f'ws://{addr}/peer_link'
        return f'ws://{addr}/peer_link'  # TLS handled at transport level if needed

    def _ws_send(self, data: bytes) -> None:
        """Send bytes over WebSocket (handles different libraries)."""
        if self._ws is None:
            raise ConnectionError("WebSocket not connected")
        if hasattr(self._ws, 'send'):
            self._ws.send(data)

    def _ws_send_binary(self, data: bytes) -> None:
        """Send binary data over WebSocket."""
        if self._ws is None:
            raise ConnectionError("WebSocket not connected")
        if hasattr(self._ws, 'send'):
            # websockets library
            self._ws.send(data)

    def _ws_recv(self, timeout: float = 30.0) -> Optional[bytes]:
        """Receive from WebSocket with timeout. `None` means "nothing this time".

        A TIMEOUT is the only thing that may return None -- it is the normal
        idle case and the caller loops on it. Anything else PROPAGATES, so
        `_receive_loop`'s handler can retire the link.

        This used to be a bare `except Exception: return None`, and it burned a
        whole CPU core on the live node (measured 2026-08-29: one thread at
        98.8%, 400/400 syscall samples in userspace, silent). Once the peer's
        socket closed, `recv` raised ConnectionClosed on EVERY call; this
        swallowed it into None; `_receive_loop` did `continue` with no sleep;
        and the `while self._state == CONNECTED` condition stayed true forever
        because the only thing that clears it is `_handle_disconnect()`, which
        lives in the outer handler this swallow was stealing from.

        Syscall-free is not incidental: on a closed connection the websockets
        sync client answers from its own already-drained buffer, so the loop
        never entered the kernel -- no socket read to see, no sleep to see, and
        nothing logged on either line. That is why it was invisible.
        """
        if self._ws is None:
            return None
        if not hasattr(self._ws, 'recv'):
            return None
        try:
            # websockets sync client takes recv(timeout); websocket-client does
            # not, and raises TypeError -- fall back to its settimeout() form.
            try:
                return self._ws.recv(timeout=timeout)
            except TypeError:
                self._ws.settimeout(timeout)
                return self._ws.recv()
        except Exception as exc:
            if _is_recv_timeout(exc):
                return None
            raise

    def _answer_request(self, channel: str, data: Any, msg_id: str) -> None:
        """Run a channel's handlers for a request whose sender is waiting, and
        send the first handler's dict back as the reply ('re' = the request id).

        No reply when no handler returned a dict.  Callers that wait on a
        channel (dispatch, gossip, hivemind collect) read ANY reply as an
        answer, so an error reply for "nobody handles this" would stop them
        falling back to HTTP; silence leaves their timeout and fallback as they
        were.
        """
        try:
            reply = None
            for handler in self._message_handlers.get(channel, []):
                try:
                    result = handler(channel, data, self.peer_id)
                    if reply is None and isinstance(result, dict):
                        reply = result
                except Exception as e:
                    logger.debug(f"Handler error on {channel}: {e}")
            if reply is None:
                return
            try:
                self.send(channel, reply, reply_to=msg_id)
            except Exception as e:
                logger.debug(f"Reply on {channel} failed: {e}")
        finally:
            self._request_slots.release()

    def _receive_loop(self):
        """Background thread: receive and dispatch messages."""
        # Second line of defence behind _ws_recv's timeout/error split. That
        # split is the fix; this is the guard that makes the WHOLE CLASS of bug
        # impossible, because the failure mode was not "one wrong except" but
        # "a `continue` with nothing bounding it". A recv that returns
        # instantly, forever, must never again become a free-running core.
        #
        # A real 60s timeout makes this counter irrelevant (one empty return per
        # minute, and any message resets it). It only trips when returns are
        # arriving far faster than the timeout allows, which means the socket is
        # not actually waiting -- i.e. it is dead.
        empty_returns = 0
        while self._state == LinkState.CONNECTED and self._ws is not None:
            try:
                raw = self._ws_recv(timeout=60)
                if raw is None:
                    empty_returns += 1
                    if empty_returns >= _MAX_EMPTY_RECVS:
                        logger.warning(
                            "PeerLink %s: %d immediate empty receives -- the "
                            "socket is not blocking, treating the link as dead",
                            self.peer_id[:8], empty_returns)
                        self._handle_disconnect()
                        break
                    continue
                empty_returns = 0

                if isinstance(raw, str):
                    raw = raw.encode('utf-8')

                # Decrypt if needed
                if self._encrypting():
                    decrypted = self._decrypt(raw)
                    if decrypted is None:
                        continue
                    raw = decrypted

                self._messages_received += 1
                self._bytes_received += len(raw)
                self._last_activity = time.monotonic()

                # Try JSON (text message)
                try:
                    msg = json.loads(raw.decode('utf-8') if isinstance(raw, bytes) else raw)
                    channel = msg.get('ch', 'control')
                    msg_id = msg.get('id', '')
                    data = msg.get('d', {})

                    if (channel == 'control' and isinstance(data, dict)
                            and data.get('type') in _GOODBYE_TYPES):
                        logger.debug(f"PeerLink {self.peer_id[:8]} said goodbye")
                        ws = self._ws
                        self._handle_disconnect()
                        if ws is not None and hasattr(ws, 'close'):
                            try:
                                ws.close()
                            except Exception as close_err:
                                logger.debug(f"PeerLink socket close after a goodbye: {close_err}")
                        break

                    if (self.kind == 'device' and channel == 'control'
                            and isinstance(data, dict)
                            and data.get('type') == 'heartbeat'
                            and not data.get('reply')):
                        # Answered: on the relay the phone's socket is to
                        # central, alive whether or not this desktop still is,
                        # so this answer is how the phone knows it is.  Marked
                        # a reply, and a reply is never answered, so a device
                        # that echoes heartbeats cannot start a ping-pong.
                        self.send('control', {'type': 'heartbeat', 'reply': True})

                    # Check if this is a response to a pending request
                    if msg.get('re'):
                        waiter = self._pending_responses.get(msg['re'])
                        if waiter is not None:
                            self._response_data[msg['re']] = data
                            waiter.set()
                        # A reply nobody is waiting on any more (the sender
                        # timed out first) is dropped.  Letting it fall through
                        # would hand a reply dict to the channel's handler as if
                        # it were a request: on 'compute', an inference.
                        continue

                    # Dispatch to handlers
                    if not self._device_may_send(
                            channel, data, bool(msg.get('rq') and msg_id)):
                        continue
                    if msg.get('rq') and msg_id:
                        # The sender is waiting (send(wait_response=True) flags
                        # the frame).  The handler may be slow (inference), so it
                        # runs on its own thread: this loop must keep reading, or
                        # replies to OUR pending requests on this link queue
                        # behind it and their timeouts fire spuriously.
                        if not self._request_slots.acquire(blocking=False):
                            logger.debug(
                                "PeerLink %s: %d requests in flight, dropping "
                                "one on %s", self.peer_id[:8],
                                _MAX_CONCURRENT_REQUESTS, channel)
                            if self.kind == 'device':
                                # A phone hears it at once and goes to the
                                # cloud; a node keeps its own timeout and
                                # fallback, which read any reply as an answer.
                                self.send(channel, {'type': 'busy'}, reply_to=msg_id)
                            continue
                        try:
                            threading.Thread(
                                target=self._answer_request,
                                args=(channel, data, msg_id), daemon=True).start()
                        except Exception as e:
                            # no thread to run it: give the slot back
                            self._request_slots.release()
                            logger.debug(f"Could not start request thread: {e}")
                        continue
                    if channel in _REQUEST_ONLY_CHANNELS:
                        continue
                    for handler in self._message_handlers.get(channel, []):
                        try:
                            handler(channel, data, self.peer_id)
                        except Exception as e:
                            logger.debug(f"Handler error on {channel}: {e}")
                    continue
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass

                # Binary message
                if len(raw) >= 5:
                    ch_id = raw[0]
                    channel = CHANNEL_NAMES.get(ch_id, 'unknown')
                    payload = raw[5:]  # skip channel_id + msg_id_hash
                    if not self._device_may_send(channel):
                        continue
                    handlers = self._message_handlers.get(channel, [])
                    for handler in handlers:
                        try:
                            handler(channel, payload, self.peer_id)
                        except Exception as e:
                            logger.debug(f"Binary handler error on {channel}: {e}")

            except Exception as e:
                if self._state == LinkState.CONNECTED:
                    logger.debug(f"Receive loop error: {e}")
                    self._handle_disconnect()
                break

    def _handle_disconnect(self):
        """Handle unexpected disconnection."""
        if self._state != LinkState.CONNECTED:
            return
        self._state = LinkState.DISCONNECTED
        self._ws = None
        self._session_key = None
        logger.info(f"PeerLink disconnected: {self.peer_id[:8]}")

    @staticmethod
    def _get_local_capabilities() -> dict:
        """Get local node capabilities for handshake.

        Reads the CANONICAL hardware profile
        (``security.system_requirements.get_capabilities()``) rather than
        re-detecting. That profile is built once by ``run_system_check()`` and
        cached in a module global, so this is an O(1) read — no disk walk, no
        GPU probe, and crucially no network probe, which matters because this
        runs inside a connection handshake.

        WHY IT USED TO RE-DETECT, AND WHY THAT WAS WORSE, NOT DIFFERENT: the old
        body called ``os.cpu_count()`` and ``detect_gpu()`` directly and reported
        NO RAM AND NO DISK AT ALL. A peer therefore learned our core count and
        our GPU and nothing whatsoever about memory — while the gossip announce,
        from the same machine in the same minute, advertised a full
        ``hardware_summary`` including ``ram_gb`` via this very profile. One node,
        two answers, and the smaller one on the link layer.

        WIRE COMPATIBILITY IS DELIBERATE. The emitted key names are UNCHANGED —
        ``cpu_count`` / ``gpu`` / ``vram_mb`` / ``tier`` — because they are read by
        peers that may be running older code and by
        ``link_manager._evict_weakest`` (``link.capabilities.get('gpu')``).
        Renaming them to match the profile's own vocabulary would be exactly the
        '#91 wrong-keys' break the comment below records. ``ram_gb`` is ADDED, and
        additive fields are safe: an old peer ignores what it does not read.

        ``tier`` STAYS on ``key_delegation.get_node_tier()`` and must not be
        switched to ``caps.tier``. They are two different tiers that share a word:
        key_delegation's is the TRUST/topology tier (central | regional | local),
        system_requirements' is the CAPABILITY tier (what this box can run). The
        handshake means the former.
        """
        caps = {}
        hw = None
        try:
            from security.system_requirements import get_capabilities
            profile = get_capabilities()
            hw = getattr(profile, 'hardware', None) if profile else None
        except Exception:
            hw = None

        if hw is not None:
            caps['cpu_count'] = hw.cpu_cores or os.cpu_count() or 1
            if hw.ram_gb:
                caps['ram_gb'] = round(hw.ram_gb, 2)
            if getattr(hw, 'cuda_available', False):
                caps['gpu'] = getattr(hw, 'gpu_name', None) or 'GPU'
                caps['vram_mb'] = int(round((hw.gpu_vram_gb or 0) * 1024))
        else:
            # The profile is None until run_system_check() has run (it is called
            # from integrations/social/__init__.py at import). A link that is
            # dialled before that must still advertise SOMETHING true, so fall
            # back to the direct probes — the old behaviour, kept deliberately as
            # a floor rather than as the primary path.
            caps['cpu_count'] = os.cpu_count() or 1
            try:
                from integrations.service_tools.vram_manager import detect_gpu
                gpu = detect_gpu()
                # detect_gpu's contract is {name, total_gb, free_gb,
                # cuda_available} (vram_manager.detect_gpu).  The prior
                # 'available'/'device_name'/'vram_total_mb' keys NEVER existed in
                # that dict, so this block never ran and a GPU node silently
                # advertised NO gpu/vram to its peers (the #91 wrong-keys class;
                # compute_mesh reads it correctly).
                if gpu.get('cuda_available'):
                    caps['gpu'] = gpu.get('name') or 'GPU'
                    caps['vram_mb'] = int(round((gpu.get('total_gb') or 0) * 1024))
            except Exception:
                logger.debug(
                    "peer_link: no cached hardware profile and the GPU probe "
                    "failed — advertising cpu_count only", exc_info=True)

        try:
            from security.key_delegation import get_node_tier
            caps['tier'] = get_node_tier()
        except Exception:
            caps['tier'] = 'flat'

        # The device requests this node answers (a phone's api_request):
        # a phone asks over the link only a node that names them, because
        # one that answers nothing sends no reply at all.  Additive, so an
        # older peer ignores it.
        try:
            from core.peer_link.link_manager import get_link_manager
            manager = get_link_manager()
            answered = manager.device_requests_answered()
            if answered:
                caps['device_requests'] = answered
            for key, value in manager.advertised().items():
                caps.setdefault(key, value)
        except Exception as e:
            logger.debug("peer_link: device requests not advertised: %s", e)
        # Reachable on the relay (core.peer_link.relay): the inbox this node
        # answers at, relay://<inbox>.  A phone that met this node on the LAN
        # keeps it (with the node's key) and reaches the node there from
        # anywhere.  Additive, like device_requests.
        try:
            from core.peer_link.relay import get_relay_hub
            hub = get_relay_hub()
            if hub is not None and hub.joined:
                caps['relay'] = hub.endpoint_id
        except Exception as e:
            logger.debug("peer_link: relay reachability not advertised: %s", e)
        # A device's heartbeat is answered (_receive_loop), so a phone that
        # hears nothing for a few of its heartbeats takes this node for gone
        # (asleep, or off the relay without a goodbye) and sends its calls to
        # the cloud at once.  Additive: a phone waits for an answer only from
        # a node that names it.
        caps['heartbeat_reply'] = True
        # A phone's device token sealed to this node's X25519 key opens here
        # (open_sealed_device_token): a phone that met this node on its LAN
        # seals the token on the relay.  Additive, like heartbeat_reply.
        caps['sealed_hello'] = True
        return caps
