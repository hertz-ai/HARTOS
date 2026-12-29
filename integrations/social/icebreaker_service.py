"""
HevolveSocial - Icebreaker drafting service (closes #399).

Pure-function service that produces a short, personalized opener for
a match: a mutual-like BLE encounter, or a GPS proximity match both
people revealed (its Encounter row, context_type='proximity').  Used by:

  * The seeded `encounter_icebreaker_agent` goal — when the match
    WAMP topic fires, the goal's recipe calls draft_icebreaker(...)
    to generate the candidate text, then publishes to the
    com.hevolve.encounter.icebreaker WAMP topic for user approval.
  * The /api/social/encounter/icebreaker/draft REST endpoint — when
    the SPA wants to inspect / edit a draft before calling the
    existing /icebreaker/approve endpoint.

Design contract (project_encounter_icebreaker.md §9):

  1. Input: a match_id (server-side rows already validated as
     mutual-like) plus a SQLAlchemy session.  Output: a dict with
     `draft`, `rationale`, `alt_drafts`, `length`.
  2. NEVER auto-sends — the caller is responsible for routing the
     draft to the user-approval surface.
  3. Length is capped at ENCOUNTER_DRAFT_MAX_CHARS at the service
     boundary; longer outputs are truncated with a sentence-aware
     trim, never rejected (a returned draft must always be usable).
  4. Deterministic fallback: when no LLM callback is supplied OR the
     LLM raises, falls back to a neutral template populated from
     the peer's opt-in vibe_tags.  This ensures the encounter
     feature works on offline / cold-boot machines.
  5. No PII surface: the draft text only mentions the peer's
     OPT-IN public-facing fields (vibe_tags only while the peer's
     interests_discoverable is true, see vibe_tags_others_may_see;
     avatar_style).  Never
     references the peer's user_id, real name, location, or any
     stored memory_graph entry that wasn't tagged shared.

Constitutional / cultural-wisdom gating happens in the caller (the
seeded goal's `constitutional_gates: [no_autosend, consent_required,
trust_quarantine_check, cultural_wisdom_filter]`), not here.  Drafting
is a pure generator — the gate stack wraps it.

Sending what the person approved (approve_icebreaker) and recording a
decline (decline_icebreaker) live here too, below the drafting.  Drafting
never calls them; /icebreaker/approve and /icebreaker/decline do.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from core.constants import ENCOUNTER_DRAFT_MAX_CHARS

from .models import DiscoverablePref, Encounter, ProximityMatch

logger = logging.getLogger('hevolve_social')


# ──────────────────────────────────────────────────────────────────────
# Edge / cloud topology gate.
#
# Drafting reads the user's memory_graph + runs LLM inference with
# their personal context.  Allowed unconditionally on user-trusted
# edge zones (flat = single machine; regional = LAN cluster).  On
# central topology (cloud), drafting is consent-gated rather than
# prohibited — if the user explicitly opted into cloud-capability
# for this feature (UserConsent row, consent_type='cloud_capability'
# with scope='*' or 'encounter_icebreaker', granted=True, revoked_at
# IS NULL), drafting is allowed; otherwise PermissionError.
#
# Callers inject the consent check as a callable so the service
# stays pure (no DB-shape coupling).  encounter_api.icebreaker_draft
# wires the real UserConsent query; tests pass a deterministic
# lambda.
# ──────────────────────────────────────────────────────────────────────


def _topology() -> str:
    """Return current node tier, defaulting to 'flat' on any error.

    Wraps security.key_delegation.get_node_tier so a missing security
    package (HARTOS minimal-install) doesn't break drafting on the
    one topology it's most likely deployed in (flat).
    """
    try:
        from security.key_delegation import get_node_tier
        return get_node_tier()
    except Exception:  # noqa: BLE001
        return 'flat'


# ──────────────────────────────────────────────────────────────────────
# Templates — neutral fallbacks used when no LLM is available.
#
# Stored as a tuple so iteration order is stable for the alt_drafts
# slot, and so dirty mutation by callers doesn't drift the list.
# ──────────────────────────────────────────────────────────────────────

_NEUTRAL_TEMPLATES: tuple[str, ...] = (
    "Hey — nice to actually be across the room from you.",
    "Hi! Funny how the room got smaller for a second there.",
    "Hello — I noticed you noticed.  Wanted to say hi properly.",
)

_VIBE_TEMPLATES: tuple[str, ...] = (
    "Hey — saw the {tag} thing.  Same.  Nice to meet you properly.",
    "Hi!  I think we share the {tag} corner of the universe.",
    "Hello.  {tag}, huh?  Curious how you got into it.",
)


# ──────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────


def _trim_to_cap(text: str, cap: int = ENCOUNTER_DRAFT_MAX_CHARS) -> str:
    """Sentence-aware trim — never returns >cap chars.  Prefers ending
    on a sentence boundary; falls back to a hard cut with an ellipsis
    if no boundary exists in range."""
    if not text:
        return text
    text = text.strip()
    if len(text) <= cap:
        return text
    # Look for the last sentence boundary inside cap.
    boundary = -1
    for sep in ('. ', '? ', '! ', '\n'):
        idx = text.rfind(sep, 0, cap)
        if idx > boundary:
            boundary = idx + len(sep) - 1  # keep the separator char
    if boundary > 0:
        return text[: boundary + 1].rstrip()
    # Hard cut with ellipsis (never exceed cap).
    return text[: max(0, cap - 1)].rstrip() + '…'


def _pick_shared_tag(
    a_tags: list[str], b_tags: list[str],
) -> Optional[str]:
    """Pick the single shared vibe tag to anchor the draft.  If no
    overlap, fall back to the peer's first tag (so the draft can
    still be vibe-flavored).  Returns None when neither side has
    any tags (→ neutral template)."""
    a_set = {str(t).lower() for t in (a_tags or [])}
    for t in b_tags or []:
        if str(t).lower() in a_set:
            return str(t)
    if b_tags:
        return str(b_tags[0])
    if a_tags:
        return str(a_tags[0])
    return None


def vibe_tags_others_may_see(pref: Optional[DiscoverablePref]) -> list[str]:
    """The tags on a user's persona card that anyone OTHER than that user
    may see: all of them while the user's interests_discoverable is true,
    none otherwise.  The one rule every reader that shows a user's tags to
    someone else goes through (the sighting swipe card, the icebreaker
    draft and its LLM context).  Turning the BLE broadcast on is not a yes
    to sharing interests."""
    if pref is None or not pref.interests_discoverable:
        return []
    return list(pref.vibe_tags or [])


def _peer_id_for(match, viewer_uid: str) -> Optional[str]:
    if match.user_a_id == viewer_uid:
        return match.user_b_id
    if match.user_b_id == viewer_uid:
        return match.user_a_id
    return None


ICEBREAKER_KINDS = ('ble', 'proximity')


def find_icebreaker_match(db_session, match_id: str, kind: str = 'ble'):
    """The Encounter row an icebreaker is about, so BLE and GPS keep their
    icebreaker state in one place.  ``match_id`` is the Encounter id for a
    BLE match (context_type='ble'), or the ProximityMatch id for a GPS
    match: its Encounter is the one ProximityService.reveal_self records
    when both people reveal (context_type='proximity', context_id=<the
    ProximityMatch id>).  A GPS match still pending names nobody, so it
    can't be broken into yet, and an expired one is gone (the same rule
    ProximityService.get_matches lists by).  Returns None when there is no
    such row."""
    if kind == 'proximity':
        live = db_session.query(ProximityMatch.id).filter(
            ProximityMatch.id == match_id,
            ProximityMatch.status == 'matched',
            ProximityMatch.expires_at > datetime.utcnow(),
        ).first()
        if live is None:
            return None
        q = db_session.query(Encounter).filter_by(
            context_type='proximity', context_id=match_id,
        )
    else:
        q = db_session.query(Encounter).filter_by(
            id=match_id, context_type='ble',
        )
    return q.first()


# ──────────────────────────────────────────────────────────────────────
# Public API
# ──────────────────────────────────────────────────────────────────────


def draft_icebreaker(
    match_id: str,
    viewer_user_id: str,
    db_session,
    llm_callback: Optional[Callable[[dict], str]] = None,
    cloud_consent_check: Optional[Callable[[str], bool]] = None,
    topology: Optional[str] = None,
    kind: str = 'ble',
) -> dict:
    """Produce a draft icebreaker for the given match, viewed from the
    side of `viewer_user_id`.

    Args:
        match_id: Encounter.id of a row with context_type='ble', or,
                  when kind='proximity', ProximityMatch.id of a GPS
                  match both people have revealed (status 'matched').
        viewer_user_id: the user requesting the draft (must be one of
                        match.user_a_id / user_b_id).
        db_session: SQLAlchemy session.
        llm_callback: optional callable taking a context dict and
                      returning a draft string.  When supplied + non-
                      raising, its output is used as the primary draft;
                      its failure is logged and the deterministic
                      template is used instead (NEVER the bare error).
        cloud_consent_check: optional callable taking a user_id and
                      returning True iff that user has explicitly
                      consented to cloud-capability for this feature
                      (UserConsent row, consent_type='cloud_capability'
                      with scope='*' or 'encounter_icebreaker',
                      granted=True, revoked_at IS NULL).
                      Required when this process is running in
                      central topology — drafting reads memory_graph
                      + runs LLM with personal context, so cloud
                      execution requires explicit per-user opt-in.
                      Ignored on flat / regional (user-trusted edge).

    Returns:
        {
          'draft':       str,      # primary draft, ≤ ENCOUNTER_DRAFT_MAX_CHARS
          'rationale':   str,      # one-line why-this-tag explanation
          'alt_drafts':  list[str],# 2 alternates, also length-capped
          'length':      int,      # len(draft)
          'shared_tag':  str|None, # tag the draft was anchored on
          'source':      'llm'|'template',
        }

    Raises:
        ValueError: when match_id doesn't exist (or, for a GPS match,
                    isn't matched yet), or viewer_user_id isn't one of
                    the match parties.
        PermissionError: when running in central topology and the
                    viewer hasn't opted into cloud-capability for
                    this feature (consent-gated, not prohibited).
    """
    tier = topology if topology is not None else _topology()
    if tier == 'central':
        ok = bool(
            cloud_consent_check
            and cloud_consent_check(viewer_user_id)
        )
        if not ok:
            raise PermissionError(
                "central-topology drafting requires user "
                "cloud_capability consent for encounter_icebreaker",
            )

    match = find_icebreaker_match(db_session, match_id, kind)
    if match is None:
        raise ValueError(f"{kind} match {match_id} not found")
    peer_uid = _peer_id_for(match, viewer_user_id)
    if peer_uid is None:
        raise ValueError(
            f"viewer {viewer_user_id} is not a party in match {match_id}",
        )

    peer_pref = db_session.query(DiscoverablePref).filter_by(
        user_id=peer_uid,
    ).first()
    viewer_pref = db_session.query(DiscoverablePref).filter_by(
        user_id=viewer_user_id,
    ).first()
    peer_tags = vibe_tags_others_may_see(peer_pref)
    # The viewer's own tags are theirs to see, whatever their flag says.
    viewer_tags = list(viewer_pref.vibe_tags or []) if viewer_pref else []
    shared = _pick_shared_tag(viewer_tags, peer_tags)

    context = {
        'match_id': match_id,
        'peer_user_id': peer_uid,
        'peer_vibe_tags': peer_tags,
        'viewer_vibe_tags': viewer_tags,
        'shared_tag': shared,
        'avatar_style': peer_pref.avatar_style if peer_pref else None,
    }

    primary = None
    source = 'template'
    if llm_callback is not None:
        try:
            cand = llm_callback(context)
            if isinstance(cand, str) and cand.strip():
                primary = _trim_to_cap(cand)
                source = 'llm'
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                'icebreaker llm_callback failed for match=%s: %s',
                match_id, exc,
            )

    if primary is None:
        primary = _trim_to_cap(_render_template(shared, 0))

    alt_drafts = [
        _trim_to_cap(_render_template(shared, i))
        for i in (1, 2)
    ]
    rationale = (
        f"anchored on shared interest '{shared}'"
        if shared
        else 'neutral opener — no shared vibe tags to anchor on'
    )

    return {
        'draft': primary,
        'rationale': rationale,
        'alt_drafts': alt_drafts,
        'length': len(primary),
        'shared_tag': shared,
        'source': source,
        # The other person: the route names their chat from it without
        # looking the match up a second time (review of #147).
        'peer_user_id': peer_uid,
    }


def _render_template(shared_tag: Optional[str], index: int) -> str:
    """Pick template[index] and substitute the shared tag if present."""
    if shared_tag:
        templates = _VIBE_TEMPLATES
        return templates[index % len(templates)].format(tag=shared_tag)
    return _NEUTRAL_TEMPLATES[index % len(_NEUTRAL_TEMPLATES)]


# ──────────────────────────────────────────────────────────────────────
# Sending or declining an opener.  Takes the session, whether DMs are on
# and the tenant from the caller, and returns the result or raises; the
# route picks the status code and publishes.
# ──────────────────────────────────────────────────────────────────────


class IcebreakerMatchNotFound(Exception):
    """No such match, or the person is not one of its two people."""


class IcebreakerNeedsDM(Exception):
    """A GPS match's opener goes only to the DM, and DMs are off."""


class IcebreakerRefused(Exception):
    """This side already sent, declined, or is sending right now."""


def _now_dt() -> datetime:
    return datetime.utcnow()


def _icebreaker_payload_init() -> dict[str, Any]:
    """Initial JSON payload for a fresh BLE encounters row."""
    return {
        'icebreaker_a': {
            'status': 'pending', 'text': None,
            'sent_at': None, 'decline_reason': None,
        },
        'icebreaker_b': {
            'status': 'pending', 'text': None,
            'sent_at': None, 'decline_reason': None,
        },
        'map_pin_visible': True,
    }


def _icebreaker_side_for(match, uid: str) -> Optional[str]:
    """Return 'a' or 'b' for which side of the match `uid` represents."""
    if match.user_a_id == uid:
        return 'a'
    if match.user_b_id == uid:
        return 'b'
    return None


ICEBREAKER_SOURCE = 'encounter_icebreaker'

# One send per side of a match, across every worker and process: the
# sender first claims the send on the match row itself with one
# conditional UPDATE (_claim_icebreaker_send: status 'sending', only while
# the row is still as it read it), committed before the DM is touched.
# A second Send that read the row before the claim matches no row and is
# refused; one that reads it after finds 'sending' and is refused.  The
# DM cannot share a transaction with the match (ConversationService.create
# and send_message commit on their own), so a row lock alone was released
# before the opener was posted (review of #147); the claim is committed
# state, so it holds on SQLite, MySQL and PostgreSQL alike.  A claim whose
# sender died is taken over after ICEBREAKER_SENDING_FOR; the DM check
# (_icebreaker_dm) then finds an opener it already posted.
ICEBREAKER_SENDING_FOR = timedelta(minutes=2)


def _claim_icebreaker_send(db_session, match, side: str):
    """Mark this side's opener 'sending' on the match row, read fresh, with
    one conditional UPDATE that matches only while the row is still as read
    (its latest_at, which every write to the row moves, compared as the
    database's own text of it so no driver's datetime rounding can make it
    differ).  ``(None, side_state)`` when this request won the send
    (committed; side_state is this side's state before the claim), else
    ``(why not, None)``: the 409 the caller gives."""
    payload, stamp = _read_icebreaker_payload(db_session, match)
    side_state = dict(payload.get(f'icebreaker_{side}') or {})
    if side_state.get('status') in {'sent', 'declined'}:
        return f"icebreaker already {side_state.get('status')}", None
    if _sending_now(side_state):
        return 'icebreaker already being sent', None
    now = _now_dt()
    sending = dict(side_state, status='sending', sending_since=now.timestamp())
    if not _write_icebreaker_side(db_session, match, side, sending, payload,
                                  stamp, now):
        return 'icebreaker already being sent', None
    return None, side_state


def _read_icebreaker_payload(db_session, match):
    """``(payload, stamp)`` read fresh from the match row; stamp is its
    latest_at as the database's own text."""
    from sqlalchemy import String, cast
    payload, stamp = db_session.query(
        Encounter.payload, cast(Encounter.latest_at, String)).filter(
        Encounter.id == match.id).one()
    return dict(payload or _icebreaker_payload_init()), stamp


def _write_icebreaker_side(db_session, match, side: str, side_state: dict,
                           payload: dict, stamp, now) -> bool:
    """One conditional UPDATE of this side's state, only while the row is
    still as _read_icebreaker_payload read it.  False when it is not."""
    from sqlalchemy import String, cast
    unchanged = (Encounter.latest_at.is_(None) if stamp is None
                 else cast(Encounter.latest_at, String) == stamp)
    won = db_session.query(Encounter).filter(
        Encounter.id == match.id, unchanged,
    ).update({Encounter.payload: {**payload, f'icebreaker_{side}': side_state},
              Encounter.latest_at: now},
             synchronize_session=False) == 1
    db_session.commit()
    # Read again where it is next used, never written back whole.
    db_session.expire(match)
    return won


def _record_icebreaker_side(db_session, match, side: str,
                            side_state: dict) -> None:
    """Write this side's state and keep the other side's as it is now: the
    other person may have sent or declined while this one was sending."""
    for _ in range(10):
        payload, stamp = _read_icebreaker_payload(db_session, match)
        if _write_icebreaker_side(db_session, match, side, side_state,
                                  payload, stamp, _now_dt()):
            return
    raise RuntimeError('the match row kept changing')


def _release_icebreaker_claim(db_session, match, side: str,
                              side_state: dict) -> None:
    """Undo _claim_icebreaker_send when no opener went out, so the person
    can send again without waiting ICEBREAKER_SENDING_FOR."""
    _record_icebreaker_side(db_session, match, side, side_state)


def _sending_now(side_state: dict) -> bool:
    """True while another request's claim on this side's send is live."""
    if side_state.get('status') != 'sending':
        return False
    since = side_state.get('sending_since') or 0
    return (_now_dt().timestamp() - since
            < ICEBREAKER_SENDING_FOR.total_seconds())


def _icebreaker_dm(db_session, viewer_uid: str,
                   peer_uid: str) -> Optional[str]:
    """The DM between the two people when the viewer has already sent an
    icebreaker in it, else None.  Breaking the ice twice would only
    repeat an opener the other person already has; ordinary messages in
    the DM do not count.  Only asked while DMs are on (the caller's flag).
    A failing lookup raises: answering "not sent" on an error could send
    the opener twice."""
    from .conversation_service import ConversationService
    conv_id = ConversationService.find_dm(db_session, viewer_uid, peer_uid)
    if conv_id and ConversationService.has_message_from(
            db_session, conv_id, viewer_uid, ICEBREAKER_SOURCE):
        return conv_id
    return None


def _send_icebreaker_as_dm(db_session, viewer_uid: str, peer_uid: str,
                           text_val: str, tenant_id=None) -> str:
    """Open (or reuse) the DM with the peer and post the approved
    icebreaker as the viewer's message.  Returns the conversation id.
    Raises ConversationError when the DM can't be had (e.g. a block)."""
    from .conversation_service import ConversationService
    conv = ConversationService.create(
        db_session, kind='dm', member_ids=[viewer_uid, peer_uid],
        created_by=viewer_uid, tenant_id=tenant_id,
    )
    ConversationService.send_message(
        db_session, conv['id'], viewer_uid, text_val,
        metadata={'source': ICEBREAKER_SOURCE},
        tenant_id=tenant_id,
    )
    return conv['id']


def _match_and_side(db_session, match_id: str, uid: str, kind: str):
    match = find_icebreaker_match(db_session, match_id, kind)
    side = _icebreaker_side_for(match, uid) if match else None
    if match is None or side is None:
        raise IcebreakerMatchNotFound('match not found')
    return match, side


def approve_icebreaker(db_session, match_id: str, uid: str, text_val: str,
                       *, kind: str = 'ble', dms_on: bool, tenant_id=None):
    """Send the opener ``uid`` approved, at most once per side.

    ``(match, side, conversation id or None)`` once it is sent.  Raises
    IcebreakerMatchNotFound, IcebreakerNeedsDM, IcebreakerRefused, or
    ConversationError when the DM can't be had (e.g. a block)."""
    match, side = _match_and_side(db_session, match_id, uid, kind)

    # A GPS match's opener goes only to the DM, as before this row held
    # its state: without DMs there is nowhere for it to go.
    if kind == 'proximity' and not dms_on:
        raise IcebreakerNeedsDM('conversations feature flag is off')

    # Two quick taps, or two of central's workers: one wins the claim;
    # a side already sent or declined is refused there too.
    refused, before = _claim_icebreaker_send(db_session, match, side)
    if refused is not None:
        raise IcebreakerRefused(refused)
    try:
        conv_id, sent_before = _send_claimed_icebreaker(
            db_session, match, side, before, uid, text_val, dms_on, tenant_id)
    except Exception:
        db_session.rollback()
        state = (match.payload or {}).get(f'icebreaker_{side}') or {}
        if state.get('status') == 'sending':
            # Not recorded as sent: free the claim.  An opener already
            # posted is found in the DM by the next Send (_icebreaker_dm).
            _release_icebreaker_claim(db_session, match, side, before)
        raise
    if sent_before:
        raise IcebreakerRefused('icebreaker already sent')
    return match, side, conv_id


def _send_claimed_icebreaker(db_session, match, side: str, side_state: dict,
                             uid: str, text_val: str, dms_on: bool,
                             tenant_id):
    """Post the opener and record 'sent'.  ``(conversation id, whether an
    earlier opener was already in the DM)``."""
    side_state = dict(side_state)
    peer_uid = _peer_id_for(match, uid)
    # send_message commits the DM on its own, so the DM and the 'sent'
    # state cannot share a transaction.  The DM goes first (a 'sent'
    # with no DM would leave nothing to retry), and an opener already in
    # the DM counts as sent: if the state write failed after it, the
    # retry records 'sent' instead of posting the opener again.
    conv_id = None
    sent_before = False
    if dms_on:
        conv_id = _icebreaker_dm(db_session, uid, peer_uid)
        sent_before = conv_id is not None
        if not sent_before:
            conv_id = _send_icebreaker_as_dm(
                db_session, uid, peer_uid, text_val, tenant_id)
    side_state['status'] = 'sent'
    side_state.pop('sending_since', None)
    if not sent_before:
        # The opener in the DM is the earlier one; keep this text out.
        side_state['text'] = text_val
        side_state['sent_at'] = _now_dt().timestamp()
    _record_icebreaker_side(db_session, match, side, side_state)
    return conv_id, sent_before


def decline_icebreaker(db_session, match_id: str, uid: str, reason: str,
                       *, kind: str = 'ble'):
    """Record that ``uid`` declined to send.  ``(match, side)``.  Raises
    IcebreakerMatchNotFound or IcebreakerRefused."""
    match, side = _match_and_side(db_session, match_id, uid, kind)
    payload, _ = _read_icebreaker_payload(db_session, match)
    side_state = dict(payload.get(f'icebreaker_{side}') or {})
    if _sending_now(side_state):
        # The opener is on its way: "declined" now would be written over by
        # its "sent".
        raise IcebreakerRefused('icebreaker already being sent')
    side_state['status'] = 'declined'
    side_state['decline_reason'] = reason
    _record_icebreaker_side(db_session, match, side, side_state)
    return match, side
