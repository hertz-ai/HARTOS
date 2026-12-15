"""A teacher avatar's image and voice, looked up by its avatar id.

Central's schema (Hevolve_Database sql/models.py) keys a character's look AND
its voice by the avatar: a ``teacher_avatar`` row carries ``image_url`` and a
``voice_id``, and ``voice_id`` names the ``voice_sample`` row whose
``voice_sample_url`` is the recording a cloning TTS engine speaks from.
Android uploads the two through MakeItTalk /upload_image/ and /upload_audio/
under one request_id, and the database links them.

ONE LOOKUP. It lived inline in the Generate_video tool (core/agent_tools.py),
the only reader of an avatar's voice until a spoken reply needed the same
answer.  It moved here unchanged, so a video and a spoken reply resolve an
avatar identically; a second copy is how the two would drift.

IDS (owner ruling 2026-09-14). ``teacher_avatar_id`` is the AVATAR id: one
avatar can front many agents, and ``prompt_id`` is the agent.  One agent can
also speak as several avatars (a story agent voices its characters), so a
voice is chosen per utterance, by that utterance's avatar id, never per agent.
"""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Optional

from core.http_pool import pooled_get

logger = logging.getLogger(__name__)

#: The largest avatar id a client can carry: Android types teacher_avatar_id
#: as a Java Integer (AbstractChatActivity.java, VirtualTeacherResponse.java).
MAX_AVATAR_ID = 2 ** 31 - 1
#: The first avatar id a Nunba node hands out for an avatar made on it (Nunba
#: routes/db_routes.py LOCAL_AVATAR_ID_BASE: central's ids are in the thousands,
#: so a local id is one central never issues).  Such an id is never asked of
#: central (review rv_face2 B).
LOCAL_AVATAR_ID_BASE = 1_000_000_000
#: A default-path lookup is remembered this long (a found avatar) and this long
#: (none found), so a spoken reply's voice lookup does not ask the store, and on
#: a desktop central too, on every reply (review rv_face2 B).  An avatar that
#: lands late (an async toonify on central) can stay unseen up to the miss time,
#: plus avatarforcing_tool's own 60 s portrait-miss memo: about 2 minutes.
LOOKUP_TTL_S = 600.0
LOOKUP_MISS_TTL_S = 60.0
LOOKUPS_KEPT = 512
#: (avatar id, this node's store, central's store) -> (answer, monotonic time):
#: keyed by the stores too, so a sign-in or an operator override is never
#: answered from the other store's memory.
_lookups = {}
_lookups_lock = threading.Lock()
#: How long a listing (GET /prompts) waits for its portraits, all together
#: (lookup_avatars).  Review rv_36c0 F1 on 3628e3fcb: one after another, an
#: avatar central does not answer cost up to http_pool.DEFAULT_TIMEOUT each.
LISTING_BUDGET_S = 2.0
_listing_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='avatar-lookup')


def avatar_id_from(value) -> Optional[int]:
    """The avatar id a request carries, or None when it carries none.

    Clients send a number or a numeric string, and Android leaves the key out
    when it has none.  Zero or a negative number never names an avatar, and
    anything that is not a plain number (a bool, a name, an object) is not an
    avatar id.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        number = int(value.strip())
    else:
        return None
    return number if 0 < number <= MAX_AVATAR_ID else None


def lookup_avatar(avatar_id, database_url: Optional[str] = None, stale_ok: bool = False) -> dict:
    """An avatar's image and voice sample. Never raises.

    Returns ``{'image_url', 'voice_id', 'audio_sample_url', 'openvoice', 'gender'}``.
    ``gender`` is the face's gender the image model read after the upload
    ('female' | 'male', Nunba teacher_avatar.gender, #128), else None: a row
    with none (central's rows, a face still being described, one the model
    could not tell) or a failed lookup.  None means no preference, never 'male'.
    The rest:
      * the image lookup failing for any reason (unreachable, an error, or
        ``null`` for an unknown or inactive id): image_url None, openvoice
        True, and no voice lookup;
      * an avatar with no voice_id: audio_sample_url and voice_id None;
      * the voice lookup failing: audio_sample_url and voice_id None.
    ``voice_id`` is ``int(voice_id)`` when truthy, else None: exactly what
    Generate_video posted before this moved here.

    With no ``database_url``, this node's database is asked first
    (get_db_url).  On a desktop that is the local Nunba store, which holds
    only the avatars made on it; a phone's agent carries CENTRAL avatar ids
    (Android and the web create them there), so when this node finds no image
    the central store is asked too (get_central_db_url), and the avatar and
    its voice come from where it was found.  A caller that names its
    ``database_url`` (Generate_video) is answered from that one store, as
    before.  On central itself the two are the same store and it is asked once.

    ``stale_ok`` (lookup_avatars only): a face found before whose memory time
    has passed is answered from memory at once and asked for again behind the
    caller (#141 #160).
    """
    if database_url:
        return _lookup_avatar_at(avatar_id, database_url)
    now = time.monotonic()
    from core.config_cache import get_db_url
    try:
        from core.config_cache import get_central_db_url
        central = get_central_db_url()
    except Exception:
        central = ''
    number = avatar_id_from(avatar_id)
    key = (number if number is not None else str(avatar_id), get_db_url() or '', central or '')
    with _lookups_lock:
        hit = _lookups.get(key)
    if hit is not None:
        answer, at = hit
        ttl = LOOKUP_TTL_S if answer['image_url'] is not None else LOOKUP_MISS_TTL_S
        if now - at < ttl:
            return dict(answer)
        if stale_ok and answer['image_url'] is not None:
            # A listing shows a face it found before and asks the store again behind it.  It used to
            # wait for the store, at most LISTING_BUDGET_S, and a busy node listed agents with no face
            # (#141 #160, owner 12-06 "faces flip stock<->own between refreshes").
            try:
                _listing_pool.submit(lookup_avatar, avatar_id)
            except RuntimeError as e:  # the pool is shut down (interpreter exit)
                logger.debug("background avatar refresh skipped: %s", e)
            return dict(answer)
    answer = _lookup_default(avatar_id)
    with _lookups_lock:
        _lookups[key] = (dict(answer), now)
        while len(_lookups) > LOOKUPS_KEPT:
            _lookups.pop(next(iter(_lookups)))
    return answer


def forget(avatar_id) -> None:
    """Drop this avatar's remembered default-path lookups, so the next one asks
    the store again.  For a field written after the upload: the face's gender
    lands seconds after /upload/image answered (#128), and without this the
    first replies would read the memory of the row without it for up to
    LOOKUP_TTL_S.  Never raises."""
    number = avatar_id_from(avatar_id)
    if number is None:
        return
    with _lookups_lock:
        for key in [k for k in _lookups if k[0] == number]:
            _lookups.pop(key, None)


def lookup_avatars(avatar_ids, budget_s: Optional[float] = None) -> dict:
    """lookup_avatar for a listing's avatars: ``{avatar id: answer}``.  Never raises.

    Each distinct avatar id is asked once, all at the same time, through
    lookup_avatar (its cache is the one cache), and the answers back within
    ``budget_s`` (default LISTING_BUDGET_S) are returned.  A lookup still
    running then is left out of this answer; it finishes on the pool and its
    answer is in lookup_avatar's cache for the next caller.  A face found
    before is answered from that cache at once, even past its memory time, and
    asked for again behind the listing (stale_ok, #141 #160).  What is no
    avatar id (avatar_id_from) is not asked."""
    budget = LISTING_BUDGET_S if budget_s is None else budget_s
    ids = []
    for value in avatar_ids or ():
        number = avatar_id_from(value)
        if number is not None and number not in ids:
            ids.append(number)
    if not ids:
        return {}
    asked = {}
    for number in ids:
        try:
            asked[_listing_pool.submit(lookup_avatar, number, stale_ok=True)] = number
        except RuntimeError:  # the pool is shut down (interpreter exit)
            break
    done, _ = wait(asked, timeout=budget)
    answers = {}
    for future in done:
        try:
            answers[asked[future]] = future.result()
        except Exception:
            logger.debug(f"avatar {asked[future]}: portrait lookup failed", exc_info=True)
    return answers


def _lookup_default(avatar_id) -> dict:
    """This node's store, then central for a central id this node does not hold."""
    from core.config_cache import get_db_url
    local = get_db_url() or 'https://mailer.hertzai.com'
    avatar = _lookup_avatar_at(avatar_id, local)
    if avatar['image_url'] is not None:
        return avatar
    number = avatar_id_from(avatar_id)
    if number is not None and number >= LOCAL_AVATAR_ID_BASE:
        return avatar  # made on a Nunba node: central never issued it
    try:
        from core.config_cache import get_central_db_url
        central = get_central_db_url()
    except Exception:
        central = ''
    if central and central.rstrip('/') != local.rstrip('/'):
        found = _lookup_avatar_at(avatar_id, central)
        if found['image_url'] is not None:
            return found
    return avatar


#: The genders an avatar row may carry (Nunba teacher_avatar.gender, #128); anything else is None.
AVATAR_GENDERS = ('female', 'male')


def _lookup_avatar_at(avatar_id, database_url: str) -> dict:
    """lookup_avatar against one store (the rules above)."""
    avatar = {'image_url': None, 'voice_id': None,
              'audio_sample_url': None, 'openvoice': False, 'gender': None}
    try:
        res = pooled_get(f"{database_url}/get_image_by_id/{avatar_id}").json()
        avatar['image_url'] = res["image_url"]
        gender = str(res.get('gender') or '').strip().lower()
        avatar['gender'] = gender if gender in AVATAR_GENDERS else None
        voice_id = res.get('voice_id')
    except Exception:
        avatar['openvoice'] = True
        return avatar
    if voice_id is not None:
        try:
            sample = pooled_get(
                f"{database_url}/get_voice_sample_id/{voice_id}").json()
            avatar['audio_sample_url'] = sample.get("voice_sample_url")
            avatar['voice_id'] = int(voice_id) if voice_id else None
        except Exception:
            avatar['audio_sample_url'] = None
            avatar['voice_id'] = None
    return avatar


def image_reference(avatar_id) -> Optional[str]:
    """Local path of an avatar's portrait, for a talking-avatar model.

    The image half of voice_reference: the same lookup, and the same two
    resolvers for the URL (this node's ``/uploads/...``, or an ``http(s)``
    URL downloaded once and cached).  None when the avatar has no image or
    it cannot be had.
    """
    url = lookup_avatar(avatar_id).get('image_url')
    if not url or not isinstance(url, str):
        return None
    if url.startswith('/uploads/'):
        from integrations.learning.book_pipeline import resolve_upload_url
        path = resolve_upload_url(url)
        if not path:
            return None
        # A cut-out made onto white before 7 Dec is made again, transparent (#279).
        from integrations.vision.bg_remove import current_cutout
        return str(current_cutout(path))
    if url.startswith(('http://', 'https://')):
        from integrations.agent_engine.video_orchestrator import download_asset
        return download_asset(url, 'images')
    logger.info(f"avatar {avatar_id}: image URL {url!r} is neither an "
                f"/uploads/ path nor http(s); no face for it")
    return None


def voice_reference(avatar_id) -> Optional[str]:
    """Local path of an avatar's recorded voice, for a cloning TTS engine.

    None when the avatar has no voice, or its recording cannot be had.  The
    URL becomes a file through the helpers that already do that:
      * this node's own ``/uploads/...`` URL: book_pipeline.resolve_upload_url,
        the one strict resolver (no traversal, no drive letters, no UNC);
      * an ``http(s)`` URL, as central's rows carry:
        video_orchestrator.download_asset, which downloads once and then
        serves its cache.
    """
    url = lookup_avatar(avatar_id).get('audio_sample_url')
    if not url or not isinstance(url, str):
        return None
    if url.startswith('/uploads/'):
        from integrations.learning.book_pipeline import resolve_upload_url
        path = resolve_upload_url(url)
        return str(path) if path else None
    if url.startswith(('http://', 'https://')):
        from integrations.agent_engine.video_orchestrator import download_asset
        return download_asset(url, 'audio')
    logger.info(f"avatar {avatar_id}: voice sample URL {url!r} is neither "
                f"an /uploads/ path nor http(s); speaking without it")
    return None
