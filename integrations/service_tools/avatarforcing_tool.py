"""AvatarForcing -- an avatar's face speaking a reply, as a live stream in the reply's bundle.

Service: integrations/service_tools/servers/avatarforcing_server.py, a RuntimeToolManager
sidecar (port read with get_tool_port).  POST /session takes the reply's TTS audio (already in
the avatar's cloned voice) and the avatar's portrait, as files on this machine, and answers at
once with the session's stream: ONE fragmented MP4 (H.264 + AAC) that plays while its frames
are still being made -- through Media Source Extensions on the page, as a plain URL in a
phone's player.  About 1 GB of VRAM; faster than real time on a free RTX 3070 Laptop GPU.

A spoken reply reaches every client in one bundle (the TTS publish in
hart_intelligence_entry._tts_synthesize_and_publish, and Nunba's fallback publisher).
add_live_avatar puts the stream into that same bundle: ``generated_video_url`` +
``video_seconds`` for the page (same origin), and in the phone's ``video_link``
``video`` (absolute, on the address this node advertises) with ``stream: 'live'``.  The
phone's link keeps ``is_cartoon: True`` and ``aud_url``: the Android app in the field plays
``video`` only for ``is_cartoon: False`` and its video player sends no device token (its audio
player does), so flipping the flag would leave a phone silent on a video turn.  An app that
knows ``stream: 'live'`` plays the face with its token and falls back to ``aud_url``.  A reply it cannot give a face within
SESSION_BUDGET_S -- not a video turn, no portrait, the model not running or busy -- is
published with its audio alone, never later than that.
"""

import logging
import os
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from threading import Timer
from typing import Optional

logger = logging.getLogger(__name__)

TOOL = 'avatarforcing'

#: Where this node serves a session's stream (Nunba main.py relays it to the sidecar, which
#: listens on loopback only): the page plays it same-origin, a phone at the advertised base.
STREAM_PATH = '/avatar/live/{sid}.mp4'

#: The longest a reply's audio publish waits for its face.  The portrait lookup, a first
#: portrait download and the session all run on one worker thread; past the budget the reply
#: goes out with its audio alone and the worker finishes its lookup for the next turn (a
#: session it opens late is never watched, so it never generates).
SESSION_BUDGET_S = 2.0
#: The sidecar answers POST /session from memory (the face crop runs when the stream starts).
SESSION_POST_TIMEOUT_S = 2.0
#: A portrait found is reused for this long, so a conversation looks it up once; an avatar
#: with none (or a lookup that failed) is asked again only after PORTRAIT_MISS_TTL_S.
PORTRAIT_TTL_S = 600.0
PORTRAIT_MISS_TTL_S = 60.0

#: Between two setups started by video turns: each clones, builds a venv, starts a sidecar and
#: loads ~1 GB, and a node where the model crashes or cannot run would otherwise repeat that
#: on every reply.  Longer after a failure.
SETUP_RETRY_S = 120.0
SETUP_RETRY_AFTER_FAILURE_S = 600.0
#: A sidecar that is up but does not answer POST /session (hung, or busy past its timeout)
#: is not asked again for this long: every video turn would otherwise pay the whole post
#: timeout before its audio goes out (review rv_9a3a).  Its turns are heard meanwhile.
SIDECAR_BACKOFF_S = 30.0

_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='avatar-session')
_lock = threading.Lock()
_portraits = {}  # avatar id -> (local path, found at)
_setup = {'started_at': 0.0, 'failed': False, 'future': None}
_backoff = {'until': 0.0}  # the sidecar did not answer: not asked again before this time
#: sid -> the user whose turn it is: only that user (or this machine) may watch or stop it.
_owners = OrderedDict()
OWNERS_KEPT = 256
#: Turns whose audio already went out at SESSION_BUDGET_S (logged "no face within"): the
#: worker's own reason for one of them, when it comes, is logged at DEBUG, so a heard turn
#: says why once at INFO (review rv_g6).
_late = deque(maxlen=64)


def _say(request_id, reason: str) -> None:
    """The one line saying why a turn is heard: INFO, or DEBUG for a turn already logged as
    past the budget."""
    log = logger.debug if (request_id is not None and request_id in _late) else logger.info
    log(f"{TOOL}: request {request_id} heard, not seen: {reason}")


def face_links(path: str, *, page_base: str = '', phone_base: str = '') -> tuple:
    """(the page's URL, a phone's URL) of a face path this node serves: the ONE builder, used by the
    live bundle (add_live_avatar) and the idle filler (avatarforcing_idle).  The page's is same-origin
    when ``page_base`` is empty (its loopback origin is what the LAN gate trusts); a phone's is
    absolute on the address this node advertises."""
    return (f"{(page_base or '').rstrip('/')}{path}", f"{(phone_base or '').rstrip('/')}{path}")


def face_output_dir() -> Path:
    """The face sidecar's output folder, where a finished face is kept (stream_server.save_stream):
    <the engine's folder>/output, inside the model folder RuntimeToolManager gives the sidecar
    (model_storage.get_tool_dir: under an earlier root when the engine was set up before the
    models folder moved, #149 review rv_149 C1)."""
    from .model_storage import model_storage
    return model_storage.get_tool_dir(TOOL) / 'output'


def _owner_file(sid) -> Optional[Path]:
    """Where a stream's owner is kept beside its face, or None for a sid that is not one."""
    import re
    if not isinstance(sid, str) or not re.fullmatch(r'[0-9a-f]{12}', sid):
        return None
    return face_output_dir() / f'{sid}.owner'


def _write_owner_record(sid, record: dict) -> bool:
    """Write ``<sid>.owner`` (JSON).  The one writer of the file; True when it is on disk."""
    path = _owner_file(sid)
    if path is None:
        return False
    try:
        import json
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(path.name + '.part')
        part.write_text(json.dumps(record), encoding='utf-8')
        os.replace(part, path)
        return True
    except OSError as e:
        logger.info(f"{TOOL}: owner record of {sid} not kept on disk ({e})")
        return False


_MALFORMED = object()  # a record that names nobody: removed by settle_faces, never blocks the rest


def _read_owner_record(path):
    """A ``.owner`` record as ``{user, request_id, started_at, audited}``; None when it cannot be read
    now (a disk error: tried again later); _MALFORMED when it never will be.  The first format (the
    user id as plain text, before the record carried the audit fields) still reads: its request id
    is unknown and its start is the file's time."""
    try:
        text = Path(path).read_text(encoding='utf-8')
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    import json
    try:
        rec = json.loads(text)
    except ValueError:
        user = text.strip()
        if not user or any(c.isspace() for c in user) or len(user) > 128:
            return _MALFORMED
        return {'user': user, 'request_id': None, 'started_at': mtime, 'audited': False}
    if isinstance(rec, (int, str)) and not isinstance(rec, bool):
        # the first format: a numeric user id parses as a JSON number (review rv_face2 D1)
        user = str(rec).strip()
        if not user or any(c.isspace() for c in user) or len(user) > 128:
            return _MALFORMED
        return {'user': user, 'request_id': None, 'started_at': mtime, 'audited': False}
    if not isinstance(rec, dict):
        return _MALFORMED
    try:
        started = float(rec.get('started_at') or mtime)
    except (TypeError, ValueError):
        started = mtime
    user = rec.get('user')
    return {'user': None if user in (None, '') else str(user),
            'request_id': rec.get('request_id'), 'agent_id': rec.get('agent_id'),
            'started_at': started, 'audited': rec.get('audited') is True}


def _remember_owner(sid, user, request_id=None) -> None:
    """The ONE writer of a stream's owner (review hartos-17 MUST 2): the in-memory map, which is a
    read-through cache, and ``<sid>.owner`` beside the face, written at the session's start, so a kept
    face is still its owner's after a restart.  The record is also the face's audit source (MUST 4):
    ``{user, request_id, started_at, audited}``, settled by settle_faces.  A disk that refuses loses
    only the restart case and the audit line, logged."""
    owner = None if user is None else str(user)
    with _lock:
        _owners[sid] = owner
        while len(_owners) > OWNERS_KEPT:
            _owners.popitem(last=False)
    try:  # the agent the turn was bound to, kept on disk so a restart keeps it (rv_face2 D3)
        from security.audit_trail import bound
        agent_id = bound(request_id).get('agent_id')
    except Exception:
        agent_id = None
    _write_owner_record(sid, {'user': owner, 'request_id': None if request_id is None else str(request_id),
                              'agent_id': agent_id, 'started_at': time.time(), 'audited': False})


def _being_made(path, rec, now) -> bool:
    """A reply's face session still being made, by its owner record ``path`` / ``rec``: no finished
    ``<sid>.mp4``, and a ``.part`` on disk or a start younger than STALE_PART_S: the AUDIT's
    conservative rule (settle_faces leaves such a session for later).  Not "being made now":
    live_face_open asks the sidecar."""
    from core.spoken_media import STALE_PART_S
    sid = path.stem
    if path.with_name(f'{sid}.mp4').is_file():
        return False
    return path.with_name(f'{sid}.mp4.part').exists() or now - rec['started_at'] <= STALE_PART_S


#: A reply's face whose session is open but whose viewer has not started reading it yet: the sidecar
#: generates only for a reader, so /health says not running for these few seconds.  An owner record
#: this young counts as a face being made (review hartos-17); the audit's own window (STALE_PART_S,
#: an hour) is far too long for "now" and stays settle_faces' alone.
FACE_START_GRACE_S = 30.0


def live_face_open() -> bool:
    """True while a talking face is being made on this node, so an idle clip waits for it
    (avatarforcing_idle; review hartos-17: never compete with a reply's face).  Asked before the
    idle job opens its own session, never during it.

    The sidecar's own answer first: GET /health ``running`` (it makes one stream at a time).  Then
    the gap before a reply's viewer starts reading: an owner record younger than FACE_START_GRACE_S
    with no finished face.  A sidecar that is down or does not answer: no face is being made."""
    port = sidecar_port()
    if not port:
        return False
    try:
        from core.http_pool import pooled_get
        if (pooled_get(f'http://127.0.0.1:{port}/health', timeout=2).json() or {}).get('running'):
            return True
    except Exception:
        return False
    now = time.time()
    try:
        owners = list(face_output_dir().glob('*.owner'))
    except OSError:
        return False
    for path in owners:
        try:
            rec = _read_owner_record(path)
            if (isinstance(rec, dict) and not rec.get('audited')
                    and now - rec['started_at'] <= FACE_START_GRACE_S
                    and not path.with_name(f'{path.stem}.mp4').is_file()):
                return True
        except Exception:
            continue
    return False


def settle_faces() -> int:
    """Put every finished face session on the audit trail once (review hartos-17 MUST 4).  Called by
    the lifecycle's disk phase BEFORE it prunes, so no face is pruned unaudited.  For each ``.owner``
    not yet audited: a ``<sid>.mp4`` (renamed into place only when complete) is recorded 'complete'
    with its hash; no face and no ``.part`` after STALE_PART_S is recorded 'stopped' (the person saw
    its frames live), with no hash.  Then the record is marked audited by its one writer.  The number
    recorded; never raises."""
    try:
        from security.audit_trail import record, sha256_file
    except Exception as e:
        logger.debug(f"{TOOL}: no audit trail here ({e}); faces not settled")
        return 0
    done = 0
    try:
        owners = list(face_output_dir().glob('*.owner'))
    except OSError:
        return 0
    now = time.time()
    for path in owners:
        try:  # one record never blocks the rest (review hartos-17)
            rec = _read_owner_record(path)
            if rec is _MALFORMED or _owner_file(path.stem) is None:
                # still on the trail, with no owner, before it goes (review rv_face2 D2)
                face = path.with_name(f'{path.stem}.mp4')
                sha, size = sha256_file(face) if face.is_file() else (None, None)
                record('video_out', direction='out', ref=str(face) if face.is_file() else None,
                       sha256=sha, size=size, mime='video/mp4', model=TOOL,
                       outcome='unknown_owner', sid=path.stem)
                logger.warning(f"{TOOL}: owner record {path.name} names nobody; recorded and removed")
                path.unlink()
                continue
            if rec is None or rec['audited']:
                continue
            sid = path.stem
            face = path.with_name(f'{sid}.mp4')
            if face.is_file():
                outcome, ref = 'complete', str(face)
            elif _being_made(path, rec, now):
                continue  # still being made, or stopped too recently to tell
            else:
                outcome, ref = 'stopped', None
            # hashed HERE, before it is marked audited: phase 6 prunes right after this, and the
            # writer's own later read could find the file gone (review rv_face2 D4)
            sha, size = sha256_file(ref) if ref else (None, None)
            record('video_out', direction='out', ref=ref, sha256=sha, size=size, mime='video/mp4',
                   model=TOOL, request_id=rec['request_id'], user_id=rec['user'],
                   agent_id=rec.get('agent_id'), outcome=outcome, sid=sid)
            rec['audited'] = True  # record() queues and logs rather than raises: it is called
            if _write_owner_record(sid, rec):
                done += 1
        except Exception as e:
            logger.warning(f"{TOOL}: face {path.name} not settled: {type(e).__name__}: {e}")
    return done


def stream_owner(sid):
    """The user a stream belongs to, or None (unknown or forgotten).  The map first; after a restart
    the map is empty, so the owner kept beside the face is read (and cached)."""
    with _lock:
        if sid in _owners:
            return _owners[sid]
    path = _owner_file(sid)
    if path is None:
        return None
    rec = _read_owner_record(path)
    if rec is None or rec is _MALFORMED:
        return None
    owner = rec['user']
    with _lock:
        _owners[sid] = owner
        while len(_owners) > OWNERS_KEPT:
            _owners.popitem(last=False)
    return owner


def sidecar_port() -> Optional[int]:
    """The running sidecar's loopback port, else None."""
    from .runtime_manager import runtime_tool_manager
    return runtime_tool_manager.get_tool_port(TOOL)


def _portrait(avatar_id) -> Optional[str]:
    """The avatar's portrait as a local file (core.teacher_avatar.image_reference), cached:
    found, for PORTRAIT_TTL_S; not found, for PORTRAIT_MISS_TTL_S (so an unreachable portrait
    does not hold every video turn's audio for the whole budget)."""
    now = time.time()
    with _lock:
        hit = _portraits.get(avatar_id)
    if hit:
        path, at = hit
        if path and now - at < PORTRAIT_TTL_S and Path(path).is_file():
            return path
        if not path and now - at < PORTRAIT_MISS_TTL_S:
            return None
    from core.teacher_avatar import image_reference
    try:
        path = image_reference(avatar_id)
    except Exception as e:
        logger.debug(f"{TOOL}: portrait of avatar {avatar_id} unread: {e}")
        path = None
    with _lock:
        _portraits[avatar_id] = (path, now)
    return path


def _room_report(rtm) -> str:
    """Why _can_run_here said no, for the log: CUDA, the advisor's answer, and the free VRAM
    it decided on with that reading's age.  Only what the advisor already read (the
    vram_manager memo, the card's own nvidia-smi figure): a log line never reads the card
    -- no second nvidia-smi path (rv_g6: a plain subprocess.run flashed a console window
    under Nunba.exe) and no refresh either (rv_g6 on 8f9616fd4: a refresh from the face
    worker could hold it up to the probe's 15 s timeout, raced the memo's blank-and-reread,
    and changed what other decisions read next)."""
    try:
        cuda = bool((rtm.vram.detect_gpu() or {}).get('cuda_available'))
        mode = rtm.vram.suggest_offload_mode(TOOL, need='live')
        read = rtm.vram.get_free_vram()
        floor = rtm.vram.mode_need_gb(TOOL, 'gpu')
    except Exception as e:
        return f"the GPU check failed ({type(e).__name__}: {e})"
    if getattr(rtm.vram, '_gpu_info', None) is None:
        free = "no reading yet"  # never a stale zero
    else:
        taken = getattr(rtm.vram, '_gpu_info_ts', 0) or 0
        age = f"read {time.monotonic() - taken:.0f} s ago" if taken else "age unknown"
        free = f"free {read} GB ({age})"
    need = f"; a gpu start needs {floor:.2f} GB free" if floor else ""
    return (f"cuda={cuda}, live mode answer {mode!r} (a live face needs gpu or a mode measured at "
            f"real time here{need}), {free}")


#: The engine placement a sidecar reports in /stats -> the mode it is (vram_manager.MODE_LADDER).
def _mode_of(engine) -> Optional[str]:
    if not isinstance(engine, dict):
        return None
    audio_cpu = engine.get('audio_device') == 'cpu'
    ft_cpu = engine.get('ft_device') == 'cpu'
    if not audio_cpu and not ft_cpu:
        return 'gpu'
    if audio_cpu and not ft_cpu:
        return 'cpu_audio'
    if audio_cpu and ft_cpu and engine.get('cpu_int8'):
        return 'cpu_audio_ft_int8'
    return None


#: The sidecar session last measured, so one finished session is recorded once.
_measured_session = {'n': None}
#: A real-time factor is frames made per frame shown; the engine streams at 25 fps.
STREAM_FPS = 25.0


def _record_last_run(port) -> None:
    """Record the last finished session of the running sidecar (its CUDA peak and speed, against
    the mode it reports) in vram_manager's measured store, so the next mode choice is MEASURED on
    this machine.  One local GET with a short timeout; any failure records nothing."""
    try:
        from core.http_pool import pooled_get
        st = pooled_get(f'http://127.0.0.1:{port}/stats', timeout=0.5).json()
        mode = _mode_of(st.get('engine'))
        n = st.get('session')
        if not mode or n is None or n == _measured_session['n'] or st.get('running'):
            return
        _measured_session['n'] = n
        peak = (st.get('cuda_peak_mb') or 0) / 1024.0 or None
        # A sidecar's first session runs cold (the warm session after setup, or a first reply:
        # face detection, set_reference, first-run GPU work); its speed is not this machine's
        # speed, and counted it pulled the live gate toward "heard" on every setup (review of the
        # typical-speed gate, 29 Nov).  Its CUDA peak is still a real peak.
        rtf = None if n == 1 else ((st.get('rate_fps') or 0) / STREAM_FPS or None)
        from .runtime_manager import runtime_tool_manager as rtm
        rtm.vram.record_mode_measurement(TOOL, mode, peak_gb=peak, rtf=rtf)
    except Exception as e:
        logger.debug(f"{TOOL}: last run not measured: {e}")


def _gpu_given_up_to() -> Optional[str]:
    """The id of a model on the GPU that the face gives the GPU up to (its catalog row's
    gpu_yields_to, the orchestrator's own gpu_yielded_to), or None.  The live orchestrator only:
    with none in this process, or no row, nothing is given up."""
    try:
        from . import model_orchestrator
        from .model_catalog import get_catalog
        from .runtime_manager import TOOL_CONFIGS
        orch = getattr(model_orchestrator, '_orchestrator_instance', None)
        row_id = (TOOL_CONFIGS.get(TOOL) or {}).get('catalog_id')
        entry = get_catalog().get(row_id) if orch is not None and row_id else None
        holder = orch.gpu_yielded_to(entry) if entry is not None else None
        return holder.id if holder is not None else None
    except Exception as e:
        logger.debug(f"{TOOL}: GPU yield rule not read: {e}")
        return None


#: Seconds between two "the face is off" notices about the same model: one per stretch, not one per
#: turn.
FACE_OFF_NOTICE_EVERY_S = 300.0
_face_off_told = {}


def _tell_face_off(holder_id: str, user_id=None) -> None:
    """Tell the person the face is off while ``holder_id`` has the GPU (owner 11-29: "informing the
    user saying rerouting compute from this to whatever"; review rv_face2: the turn only logged), at
    most once per FACE_OFF_NOTICE_EVERY_S for the same model.  Sent from its own thread, never on
    the reply's path (review rv_face5 S1: a slow push held the reply's audio), through the
    in-process agent-UI push (liquid_ui_service.push_agent_ui, review rv_face5 M3)."""
    now = time.monotonic()
    if now - _face_off_told.get(holder_id, -1e9) < FACE_OFF_NOTICE_EVERY_S:
        return
    _face_off_told[holder_id] = now

    def _send():
        try:
            from .model_catalog import get_catalog
            from integrations.agent_engine.liquid_ui_service import push_agent_ui
            row = get_catalog().get(holder_id)
            push_agent_ui('system', {
                'type': 'notification',
                'title': 'Rerouting compute',
                'message': (f'The video face is off while {(row.name if row else None) or holder_id} '
                            f'uses the GPU; replies are voice only until that has been idle.'),
                'severity': 'info',
            }, user_id=str(user_id) if user_id else None)
        except Exception:
            logger.exception(f"{TOOL}: the face-off notice was not shown")
    threading.Thread(target=_send, name='avatar-face-off-notice', daemon=True).start()


def _has_cuda(rtm) -> bool:
    """An NVIDIA GPU: the engine is CUDA-only (a Mac's Metal, which the VRAM advisor also calls
    'gpu', cannot run it)."""
    try:
        return bool((rtm.vram.detect_gpu() or {}).get('cuda_available'))
    except Exception as e:
        logger.debug(f"{TOOL}: GPU check failed: {e}")
        return False


def _can_run_here(rtm) -> bool:
    """An NVIDIA GPU with room for the model now (_has_cuda)."""
    if not _has_cuda(rtm):
        return False
    try:
        # a mode a person can watch live: gpu, or an offload mode measured at real time here
        return rtm.vram.suggest_offload_mode(TOOL, need='live') != 'cpu_only'
    except Exception as e:
        logger.debug(f"{TOOL}: GPU check failed: {e}")
        return False


#: How long a warm session (_warm_when_ready) waits for the sidecar's /health ``ready`` after its
#: setup returned: the setup ends when the server is up, and the model then loads in the background.
WARM_READY_WAIT_S = 300.0


#: A sidecar whose /health refuses this many looks in a row (one a second) after its setup has
#: stopped: it announced its port and died while loading the model.
DEAD_AFTER_REFUSALS = 5


def _setup_did_not_finish(why: str) -> None:
    """A setup that returned but whose model never became ready counts as a FAILED setup, so the
    failure back-off (SETUP_RETRY_AFTER_FAILURE_S) applies, not the short one (critic review,
    29 Nov: a sidecar that printed its port and then died was recorded as set up, and every video
    turn started it again)."""
    with _lock:
        _setup['failed'] = True
        _setup['started_at'] = time.time()
    logger.warning(f"{TOOL}: setup failed: {why}; video turns are heard for "
                   f"{SETUP_RETRY_AFTER_FAILURE_S / 60:.0f} min")


def _warm_when_ready(rtm, port, avatar_id) -> None:
    """After a setup returned: wait for the model to finish loading (the sidecar's own /health
    ``ready``).  Ready: the setup is done, and, when a video turn started it, one warm session runs
    for that turn's avatar (avatarforcing_idle.warm_session), so the person's next video reply
    starts warm.  Not ready within WARM_READY_WAIT_S, or a sidecar that stops answering: the setup
    FAILED (_setup_did_not_finish).  Runs on its own daemon thread, never under _lock and never on
    the single session worker, so a real reply is never queued behind it."""
    try:
        _wait_until_ready(rtm, port, avatar_id)
    finally:
        rtm.vram.start_ended(TOOL)  # #305: the setup's start is over, however it ended


def _wait_until_ready(rtm, port, avatar_id) -> None:
    """_warm_when_ready's body."""
    from core.http_pool import pooled_get
    port = port or rtm.get_tool_port(TOOL)
    if not port:
        _setup_did_not_finish("the face server reported no port")
        return
    deadline = time.monotonic() + WARM_READY_WAIT_S
    refused = 0
    said_failed = False
    while time.monotonic() < deadline:
        # The lifecycle restarts a crashed sidecar itself, possibly on a new port: follow it.
        now_port = rtm.get_tool_port(TOOL) or port
        if now_port != port:
            port, refused = now_port, 0
        try:
            ready = (pooled_get(f'http://127.0.0.1:{port}/health', timeout=2).json() or {}).get('ready')
            refused = 0
        except Exception as e:
            ready = False
            # Only a REFUSED connection, or no live process at all, is a dead server: a read
            # timeout is a load holding the GIL (unpickling, prepare_graphs) on a slow machine,
            # not death (review of the fix).  No live process (exited, or the lifecycle popped
            # it) counts too: 15 Dec the dead face's port was polled for 300 s (rv_jvface F3).
            if _refused(e) or not rtm.has_live_process(TOOL):
                refused += 1
            logger.debug(f"{TOOL}: /health not read (refused {refused}): {e}")
            if refused >= DEAD_AFTER_REFUSALS and not said_failed:
                said_failed = True
                _setup_did_not_finish(f"the face server on port {port} stopped before its model "
                                      f"was ready")
                rtm.vram.start_ended(TOOL)  # #305: failed; a lifecycle restart books its own
        if ready:
            if said_failed:  # the lifecycle's restart came up after all
                with _lock:
                    _setup['failed'] = False
            logger.info(f"{TOOL}: ready on port {port}; the next video turn has a face")
            # #305: the model is up; ending the mark moves the ledger revision, so the next
            # placement reads a fresh GPU probe that shows it (rv_305h F1).
            rtm.vram.start_ended(TOOL)
            if avatar_id is not None:
                from .avatarforcing_idle import warm_session
                warm_session(avatar_id, port)
            return
        time.sleep(1.0)
    if not said_failed:
        _setup_did_not_finish(f"the model was not ready within {WARM_READY_WAIT_S:.0f} s "
                              f"(port {port})")


def _refused(error) -> bool:
    """True for a connection the sidecar's port refused (nothing listens); False for a timeout."""
    try:
        import requests
        if isinstance(error, requests.exceptions.Timeout):
            return False
        if isinstance(error, requests.exceptions.ConnectionError):
            return True
    except ImportError as e:
        logger.debug(f"{TOOL}: no requests module, the builtin ConnectionError decides: {e}")
    return isinstance(error, ConnectionError)


def _begin_load() -> Future:
    """The face's catalog row loaded through the orchestrator on a thread of its own; the Future
    gets the row (None: not loaded) or the exception a bug raised.

    Fold review F-D3-1 (hartos-91, 29 Nov): on a GPU short of room, load() makes room with the
    lifecycle's own swap (the idlest evictable model leaves and is given back when the face
    idles); it refuses beside a model the face gives the GPU up to (gpu_yields_to, owner
    2026-11-29), and gives the swap back when the setup fails (RTM.setup_tool, which load() runs
    for this row, refuses a live face that would run on the CPU).  Before, the setup refused on
    a short GPU itself, so the swap was never offered."""
    future: Future = Future()

    def _load():
        try:
            from .model_orchestrator import get_orchestrator
            from .runtime_manager import TOOL_CONFIGS
            row_id = (TOOL_CONFIGS.get(TOOL) or {}).get('catalog_id')
            future.set_result(get_orchestrator().load(row_id) if row_id else None)
        except Exception as e:
            future.set_exception(e)

    # As this thread's request (hartos.threadlocal.carry, the one way to hand work to a worker),
    # as ensure_loaded_async does, so the swap's "Rerouting compute" card knows whose turn it is.
    try:
        from hartos.threadlocal import thread_local_data
        target = thread_local_data.carry(_load)
    except Exception:
        target = _load
    threading.Thread(target=target, name='avatar-setup', daemon=True).start()
    return future


#: The keep's quiet period (#181): its one timer and that timer's number.  #261, read with
#: setdefault/get: 'faces', when each avatar last kept the face (a video turn, its setup, an open),
#: and 'opened', the avatar of the agent the desktop page has open (agent_opened).  _keep_lock only
#: guards these and the flag write, never the module's _lock.
_keep_lock = threading.Lock()
_keep_period = {'timer': None, 'n': 0}


def _keep_face(on: bool, why: str = '', period=None, face=None) -> None:
    """Keep the face loaded while a video agent is in use (#181; owner 12-08: "a video agent in use
    pins the face; every model start/swap sets its priority and a temporary or permanent pin via
    the lifecycle"), or end that keep (``why`` is logged): the lifecycle's own pin, set temporary
    (set_pinned).  Neither the idle sweep nor VRAM pressure takes a pinned face; the keep was
    set_pressure_evict_only, and the open mic's Whisper took the kept face that way (#220, 8 Dec
    22:26:48 IST).  Speech still starts: the placement ladder puts Whisper on the CPU when the
    card is short (whisper_tool._stt_placement).  Not saved: a restart ends it.  Staged when the
    face is not tracked yet, and taken by its record when it starts.  Never raises.

    Each keep (a video turn, the face's start, an agent's open) restarts the quiet period; once
    the person has been silent that long the keep ends, as an open of an agent with no face ends it
    (owner's #181 direction: "after a quiet period using an existing idle constant").  The period is
    voiceprint.IDLE_S, the silence after which a person starts a fresh set of voices; it is longer
    than the face's own idle timeout, so the keep outlasts it.  ``period``: the timer's own number;
    a timer a later keep replaced ends nothing.

    ``face``: the avatar this keep is for (#261), so an open of an agent with no face ends the keep
    only when no other avatar kept it within the quiet period (agent_opened).  An end clears them."""
    with _keep_lock:
        if period is not None and period != _keep_period['n']:
            return
        faces = _keep_period.setdefault('faces', {})
        if not on:
            faces.clear()
        elif face is not None:
            faces[face] = time.time()
        if _keep_period['timer'] is not None:
            _keep_period['timer'].cancel()
        _keep_period['n'] += 1
        _keep_period['timer'] = None
        try:  # the keep first: a quiet period that cannot start never leaves it unset
            from .model_lifecycle import get_model_lifecycle_manager
            get_model_lifecycle_manager().set_pinned(TOOL, on)
        except Exception as e:
            logger.warning(f"{TOOL}: the face's keep was not {'set' if on else 'ended'}: {e}")
            return
        if on:
            try:
                from integrations.audio.voiceprint import IDLE_S
                timer = Timer(IDLE_S, _keep_face, args=(False,), kwargs={
                    'why': f"no use for {IDLE_S:.0f} s", 'period': _keep_period['n']})
                timer.daemon = True
                timer.start()
                _keep_period['timer'] = timer
            except Exception as e:
                logger.warning(f"{TOOL}: the face is kept with no quiet period to end it: {e}")
    if why:
        logger.info(f"{TOOL}: the face is no longer kept: {why}")


def _start_setup(rtm, request_id=None, avatar_id=None) -> None:
    """Set the model up in the background for the video turns after this one (_begin_load: the
    orchestrator's load, which makes room on a short GPU), and not again within SETUP_RETRY_S of
    the last attempt (SETUP_RETRY_AFTER_FAILURE_S after one that failed; a load that returned
    None is a failed one).  Each way out logs why this turn is heard (``request_id`` names it).
    ``avatar_id``: the face this turn asked for; once the setup succeeds and the model is ready,
    one warm session is run for it (_warm_when_ready)."""
    now = time.time()
    vram = rtm.vram
    with _lock:
        wait = SETUP_RETRY_AFTER_FAILURE_S if _setup['failed'] else SETUP_RETRY_S
        # The setup runs from the load until the model is ready (or the setup failed): #305's
        # start mark, begun below and ended by _done / _warm_when_ready.  The load's future alone
        # ended when the server was up, so a turn 120 s on began a second setup while the first
        # was still loading its model (15 Dec 11:51:41, rv_jvface F1).
        running = vram.start_under_way(TOOL)
        since = now - _setup['started_at']
        if running or since < wait:
            _say(request_id, "not running; "
                 + ("its setup is still running" if running else
                    f"the last setup began {since:.0f} s ago, the next may begin after "
                    f"{wait:.0f} s ({'it failed' if _setup['failed'] else 'it ended'})"))
            return
        _setup['started_at'] = now

    def _done(future):
        why = None
        try:
            entry = future.result()
        except Exception as e:
            entry, why = None, f"{type(e).__name__}: {e}"
        failed = entry is None
        with _lock:
            _setup['failed'] = failed
        warming = False
        try:
            if failed:
                logger.warning(f"{TOOL}: setup failed; video turns are heard for "
                               f"{SETUP_RETRY_AFTER_FAILURE_S / 60:.0f} min: "
                               f"{why or 'the orchestrator could not load it (no room it could make, or its setup failed)'}")
            else:
                # Up, not yet ready: the model loads in the background.  The setup counts only
                # once /health says ready (_warm_when_ready); a server that dies first is a
                # failed setup.
                port = rtm.get_tool_port(TOOL)
                logger.info(f"{TOOL}: started on port {port}; loading its model")
                _keep_face(True, face=avatar_id)  # #181: started for a video agent in use
                threading.Thread(target=_warm_when_ready, args=(rtm, port, avatar_id),
                                 name='avatar-warm', daemon=True).start()
                warming = True  # the warm ends the mark
        finally:
            if not warming:  # failed, or no warm thread: nothing else would end it
                vram.start_ended(TOOL)

    _say(request_id, "not running; setting it up for the next video turns")
    vram.start_began(TOOL)
    try:
        future = _begin_load()
    except BaseException:
        vram.start_ended(TOOL)
        raise
    with _lock:
        _setup['future'] = future
    future.add_done_callback(_done)


#: agent_face's answer for an agent this node holds no record of: not known, so never "no face".
_NO_RECORD = object()


def agent_opened(prompt_id) -> None:
    """The desktop page opened agent ``prompt_id`` (#195; owner 12-08: "when the video agent is
    loaded it shd be auto loaded isn;t").  An agent whose record names a face keeps the face
    (_keep_face) and counts as a use; running, the face warms that avatar
    (avatarforcing_idle.warm_session); not running, it is set up (_start_setup, whose ready step
    warms the avatar), behind the start gate a video turn passes (_start_refused).  An agent with
    no face of its own ends the keep, unless another avatar kept it within the quiet period: the
    desktop page's own last open is not counted (#261, owner 10 Dec: the child's video agent on
    the tablet and the desktop user's agent "share the same compute (desktop)"; the tablet speaks
    as the owner's own account, so the person cannot tell them apart, the avatar can).  One this
    node holds no record of changes nothing.  Returns at
    once: the work runs on its own thread, so the caller never waits for it.

    The caller is the desktop page's history load (Nunba GET /conversation, from
    serverChatHistory.restoreServerHistory).  The Android app never makes that request, so an
    agent opened on a phone sends no open (its video turns still keep the face).  The page reopens
    the last agent at startup, so a face agent left open loads the face at every app start."""
    def _open():
        try:
            from core.platform_paths import get_recipe_prompts_dir
            from core.prompt_files import agent_face
            avatar = agent_face(get_recipe_prompts_dir(), prompt_id, no_record=_NO_RECORD)
            if avatar is _NO_RECORD:
                logger.debug(f"{TOOL}: agent {prompt_id} opened: no record of it here; the face "
                             f"is left as it is")
                return
            with _keep_lock:
                faces = _keep_period.setdefault('faces', {})
                # The page has one agent open: the one it leaves no longer keeps the face (a face
                # agent opened puts its own avatar back below, _keep_face(True, face=avatar)).
                faces.pop(_keep_period.get('opened'), None)
                _keep_period['opened'] = avatar
                in_use = []
                if avatar is None and faces:
                    from integrations.audio.voiceprint import IDLE_S
                    in_use = [f for f, at in faces.items() if time.time() - at < IDLE_S]
            if avatar is None:
                if in_use:
                    logger.info(f"{TOOL}: agent {prompt_id} opened, which has no face; the face "
                                f"stays kept: avatar(s) {in_use} in use within the quiet period")
                    return
                _keep_face(False, f"agent {prompt_id} opened, which has no face")
                return
            from .runtime_manager import runtime_tool_manager as rtm
            if not rtm.tool_enabled(TOOL):
                return
            port = rtm.get_tool_port(TOOL)
            why, _ = _start_refused(rtm, port, f"agent {prompt_id} opened")
            if why:
                logger.info(f"{TOOL}: agent {prompt_id} opened: the face cannot start: {why}")
                return
            if port:
                _keep_face(True, face=avatar)
                from .model_lifecycle import get_model_lifecycle_manager
                get_model_lifecycle_manager().notify_access(TOOL, proves_health=False)
                from .avatarforcing_idle import warm_session
                warm_session(avatar, port)
                return
            if not _portrait(avatar):
                logger.info(f"{TOOL}: agent {prompt_id} opened: avatar {avatar} has no portrait here")
                return
            _keep_face(True, face=avatar)
            _start_setup(rtm, f"(agent {prompt_id} opened)", avatar)
        except Exception:
            logger.exception(f"{TOOL}: agent {prompt_id} opened: the face was not set up")
    threading.Thread(target=_open, name='avatar-agent-opened', daemon=True).start()


def _start_refused(rtm, port, label: str) -> tuple:
    """(why, holder): why the face cannot be started now for a video agent, and the model it gives
    the GPU up to, or (None, None) when it runs (``port``) or may be started.  The one start gate
    of a video turn (live_session) and an agent's open (agent_opened; review rv_a37 N1).

    With room the face runs beside a model it gives the GPU up to; short of room it never takes it
    from one (the catalog row's gpu_yields_to, the orchestrator's rule; owner 2026-11-29), and on a
    node with no CUDA GPU it can never run: nothing to set up and no portrait lookup.  Any other GPU
    short of room goes on to the setup, whose orchestrator load makes room (F-D3-1); that is logged
    with the figures the swap is asked to fix, under ``label``."""
    if port or _can_run_here(rtm):
        return None, None
    holder = _gpu_given_up_to()
    if holder or not _has_cuda(rtm):
        return (f"{holder} is loaded and there is no room for the face beside it" if holder
                else f"not running, and it cannot run here ({_room_report(rtm)})"), holder
    logger.info(f"{TOOL}: {label}: short of room now ({_room_report(rtm)}); "
                f"the setup's orchestrator load makes room")
    return None, None


def _not_a_video_turn(media_mode, audio_path, avatar_id) -> Optional[str]:
    """Why a reply is not a video turn with a face to show, or None when it is one."""
    if media_mode != 'video' or not audio_path or avatar_id is None:
        return (f"media_mode={media_mode!r}, audio={'yes' if audio_path else 'none'}, "
                f"avatar={avatar_id!r} (a face needs media_mode 'video', an audio file and an "
                f"avatar)")
    return None


def live_session(audio_path, avatar_id, media_mode, request_id=None, user_id=None,
                 open_reply=False) -> Optional[dict]:
    """Start the live stream of one spoken reply: {'sid', 'frames', 'fps'}, or None.

    ``open_reply``: the reply is still being spoken, one sentence at a time; this is its first
    sentence and the session stays open for the rest (_append_audio).  The result also carries
    'view': {'frames', 'closed'}, what the in-use hold watches until the reply closes.

    None, and the reply is heard as audio, unless all of these hold: a video turn
    (``media_mode == 'video'``), an audio file, an avatar whose portrait can be had, and the
    model running and loaded.  An avatar with a portrait on a node where the model is not
    running starts its setup (_start_setup), so the video turns after it are seen; until then,
    and whenever the lifecycle manager has evicted it for other work, a video turn is heard.
    Every None logs, once, why this turn (``request_id``) is heard (review G6: a heard turn
    used to leave no trace of which of these failed).
    """
    why = _not_a_video_turn(media_mode, audio_path, avatar_id)
    if why:
        _say(request_id, why)
        return None
    from .runtime_manager import runtime_tool_manager as rtm
    if not rtm.tool_enabled(TOOL):
        _say(request_id, f"the {TOOL} row is switched off on this node")
        return None
    port = rtm.get_tool_port(TOOL)
    why, holder = _start_refused(rtm, port, f"request {request_id}")
    if why:
        _say(request_id, why)
        if holder:
            _tell_face_off(holder, user_id)
        return None
    face = _portrait(avatar_id)
    if not face:
        _say(request_id, f"avatar {avatar_id} has no portrait here")
        return None
    if not port:
        _start_setup(rtm, request_id, avatar_id)
        return None
    _record_last_run(port)
    try:  # a live reply takes the GPU from an idle clip being made (review hartos-17 I2)
        from .avatarforcing_idle import cancel_idle
        cancel_idle()
    except Exception as e:
        logger.debug(f"{TOOL}: idle clip not stopped: {e}")
    from core.http_pool import pooled_post_once
    try:
        # file: URLs -- the sidecar runs on this machine and reads them itself.
        body = {'audio_url': Path(audio_path).resolve().as_uri(),
                'image_url': Path(face).resolve().as_uri()}
        if open_reply:
            body['open'] = True
        r = pooled_post_once(f'http://127.0.0.1:{port}/session', timeout=SESSION_POST_TIMEOUT_S,
                             json=body)
        if r.status_code == 503:  # still loading the model
            _say(request_id, f"the model is still loading (503 on port {port})")
            return None
        s = r.json()
        if r.status_code != 200 or not s.get('sid'):
            logger.warning(f"{TOOL}: request {request_id} heard, not seen: session refused "
                           f"({r.status_code}): {s.get('error')}")
            return None
    except Exception as e:
        with _lock:
            _backoff['until'] = time.time() + SIDECAR_BACKOFF_S
        logger.warning(f"{TOOL}: request {request_id} heard, not seen: no session for this reply "
                       f"({type(e).__name__}: {e}); video turns are heard for "
                       f"{SIDECAR_BACKOFF_S:.0f} s")
        return None
    try:  # a conversation it is serving keeps the model from the idle sweep
        from .model_lifecycle import get_model_lifecycle_manager
        get_model_lifecycle_manager().notify_access(TOOL)
    except Exception as e:
        logger.debug(f"{TOOL}: lifecycle access not marked: {e}")
    _keep_face(True, face=avatar_id)  # #181: each video turn keeps the face through idle time
    frames, fps = int(s.get('frames') or 0), int(s.get('fps') or 25)
    # A reply still being spoken: the hold watches its view until it closes.  A whole reply's
    # session is started and answered exactly as before.
    view = {'frames': frames, 'closed': False} if open_reply else None
    threading.Thread(target=_hold_while_streaming,
                     args=(port, s['sid'], frames, fps) + ((view,) if view else ()),
                     name='avatar-face-hold', daemon=True).start()
    out = {'sid': s['sid'], 'frames': frames, 'fps': fps}
    if view:
        out['view'] = view
    return out


#: How long the in-use hold waits for a reply's viewer to start reading (the sidecar generates
#: only for a reader); the same grace live_face_open gives a face that has not started yet.
HOLD_START_GRACE_S = FACE_START_GRACE_S
#: Never hold longer than this: the sidecar cuts any one session at its MAX_SESSION_S (300 s),
#: and a reply's face can queue behind one other face (GPU_RUN) before its own.
HOLD_MAX_S = 2 * 300.0 + HOLD_START_GRACE_S
#: The speed a face's own generation is assumed to beat when nothing is measured here yet
#: (a third of real time); a measured speed replaces it (vram_manager.mode_measurement).
HOLD_FLOOR_RTF = 1 / 3


def _measured_rtf() -> float:
    """The face's slowest measured speed on this machine (vram_manager's kept runs, the gpu mode
    a reply runs in), or HOLD_FLOOR_RTF when none is measured; never below a tenth of real time."""
    try:
        from .vram_manager import vram_manager
        rtf = vram_manager.mode_measurement(TOOL, 'gpu')[1]
    except Exception:
        rtf = None
    return max(0.1, rtf or HOLD_FLOOR_RTF)


def _hold_while_streaming(port, sid, frames, fps, reply=None) -> None:
    """Hold the lifecycle's own in-use count (model_lifecycle.inference_guard) while this reply's
    face is being made, so a swap or the headroom sweep never evicts the model mid-reply.
    notify_access alone left the face WARM with no active work, and request_swap may evict that:
    the stream then ends early and the rest of the spoken reply is lost (critic review, 29 Nov).

    Only THIS session counts: the sidecar's /health names the session it is generating ('sid'),
    and another reply's face or an idle clip running is a wait for ours, not ours (review of the
    fix: a shared 'running' let go too early on back-to-back replies).  The hold ends when the
    sidecar keeps the finished face (<sid>.mp4), when ours stops running, when no viewer starts
    within HOLD_START_GRACE_S of the sidecar being free, when ours runs twice as long as the
    measured speed allows, or at HOLD_MAX_S, so a lost viewer never pins the model.

    ``reply``: a reply still being spoken ({'frames', 'closed'}, add_live_avatar's open face).
    Its generation also waits for each next sentence, so while it is open the speed bound does
    not apply; once closed the bound is the whole reply's length (review M3 of #121: bounded by
    the first sentence, the hold let go mid-reply)."""
    try:
        from .model_lifecycle import get_model_lifecycle_manager
        from core.http_pool import pooled_get
        guard = get_model_lifecycle_manager().inference_guard(TOOL)
    except Exception as e:
        logger.debug(f"{TOOL}: in-use hold not taken for {sid}: {e}")
        return

    def own_bound():
        f = (reply.get('frames') or frames) if reply is not None else frames
        seconds = (f / fps) if f and fps else 0.0
        return 2 * seconds / _measured_rtf() + HOLD_START_GRACE_S
    t0 = time.monotonic()
    waited_from = t0  # the start grace runs only while the sidecar is free
    ours_from = None
    kept = face_output_dir() / f'{sid}.mp4'
    with guard:
        while time.monotonic() - t0 < HOLD_MAX_S:
            if kept.is_file():
                return
            try:
                h = pooled_get(f'http://127.0.0.1:{port}/health', timeout=2).json() or {}
            except Exception:
                return  # the sidecar is gone: nothing left to hold for
            now = time.monotonic()
            running = bool(h.get('running'))
            if running and h.get('sid') == sid:
                ours_from = ours_from or now
                if (reply is None or reply.get('closed')) and now - ours_from > own_bound():
                    return  # far slower than this machine measured: never pin the model
            elif ours_from is not None:
                return  # ours ran and ended (its kept file lands a moment later)
            elif running:
                waited_from = now  # another face holds the sidecar: ours waits its turn
            elif now - waited_from > HOLD_START_GRACE_S:
                return  # no viewer came for it
            time.sleep(0.5)


def _wav_seconds(path) -> float:
    """How long a sentence's clip is, read from its header (0.0 when it cannot be read): the
    length a later sentence adds to its reply's face, known without asking the sidecar.  Read
    with soundfile, which also reads the float WAVs some engines write (the standard library's
    wave reads PCM only: review F5 of #121), else wave."""
    try:
        import soundfile
        return float(soundfile.info(str(path)).duration)
    except Exception as e:
        logger.debug(f"{TOOL}: soundfile did not read the clip's length, trying wave: {e}")
    try:
        import wave
        with wave.open(str(path), 'rb') as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        return 0.0


def _put_face(payload: dict, page_url: str, phone_url: str, seconds: float) -> None:
    """The stream a bundle carries: the page's URL and length, and a phone link's live video."""
    payload['generated_video_url'] = page_url
    payload['video_seconds'] = round(seconds, 2)
    link = payload.get('video_link')
    if isinstance(link, dict):
        link['video'] = phone_url
        link['stream'] = 'live'


def _append_audio(face: dict, audio_path, final: bool) -> None:
    """On the session worker (after the open, in sentence order): the next sentence of an open
    reply, or its close (``audio_path`` None).  A sidecar that answers 404 (the reply was cut, or
    its session closed) or does not answer drops the rest of this reply's face quietly: the rest
    is heard, and no back-off is set (one barge-in must not turn faces off for the next turns)."""
    from .runtime_manager import runtime_tool_manager as rtm
    from core.http_pool import pooled_post_once
    sid = face.get('sid')
    port = rtm.get_tool_port(TOOL)
    if not sid or not port:
        face['gone'] = True
        return
    body = {'final': bool(final)}
    if audio_path:
        body['audio_url'] = Path(audio_path).resolve().as_uri()
    status = None
    try:
        r = pooled_post_once(f'http://127.0.0.1:{port}/session/{sid}/audio',
                             timeout=SESSION_POST_TIMEOUT_S, json=body)
        status = r.status_code
        s = r.json() if status == 200 else None
    except Exception as e:
        s = None
        logger.info(f"{TOOL}: reply face {sid}: the rest is heard ({type(e).__name__}: {e})")
    view = face.get('view')
    if not isinstance(s, dict):
        face['gone'] = True
        if isinstance(view, dict):
            view['closed'] = True  # the in-use hold goes by its speed bound from here
        if status != 404:
            # Not "no such open reply" (a timeout, a refusal): the session may still be open and
            # holding the GPU; stop it the way a viewer leaving does (review F3 of #121).
            from .avatarforcing_idle import _stop_session
            _stop_session(port, sid)
        logger.info(f"{TOOL}: reply face {sid}: the sidecar has no open session for it any more; "
                    f"the rest of the reply is heard")
        return
    if isinstance(view, dict):
        view['frames'] = int(s.get('frames') or view.get('frames') or 0)
        if s.get('closed'):
            view['closed'] = True


def close_live_avatar(face) -> None:
    """The end of a reply spoken sentence by sentence (its _bg, in a finally): a face it opened
    and its last sentence did not close is closed now, so the face ends with the speech (review C1
    of #121: when the last sentences give no audio, no clip is marked final).  Idempotent."""
    if not isinstance(face, dict) or not face.get('sid') or face.get('closed') or face.get('gone'):
        return
    face['closed'] = True
    _worker.submit(_append_audio, face, None, True)


def add_live_avatar(payload: dict, *, audio_path, avatar_id, media_mode, user_id=None,
                    phone_base: str = '', page_base: str = '', face=None, part=None) -> bool:
    """Put one reply's live stream into its TTS bundle; True when it did.

    ``payload`` is the bundle as published (generated_audio_url, video_link with aud_url).
    Adds ``generated_video_url`` (``page_base`` + path: a same-origin path for the page,
    absolute when the audio url is) and ``video_seconds``; and to a phone's ``video_link``,
    when the bundle has one: ``video`` (``phone_base`` + path) and ``stream: 'live'``, leaving
    ``is_cartoon`` and ``aud_url`` as they are (see the module note: today's app keeps playing
    the voice).  A bundle without a phone link gets none.  Returns within SESSION_BUDGET_S
    whatever happens, and never raises.

    A reply spoken sentence by sentence (``part`` = (index, final), ``face`` = the reply's own
    handle, held by its _bg) gets ONE face: the first sentence whose session opens (within the
    budget) opens it, every later sentence's speech is appended to it on the worker without
    waiting, and every bundle carries the same stream with the reply's length so far
    (``video_seconds``).  A session opened past the budget is never appended to; the next
    sentence opens the reply's face instead.  close_live_avatar ends it.
    """
    rid = payload.get('request_id') if isinstance(payload, dict) else None
    if isinstance(face, dict) and part is not None and (face.get('sid') or face.get('gone')):
        if face.get('gone') or face.get('closed'):
            return False  # the face ended (dropped, or closed): the rest is heard
        # Every sentence is appended, keyed on its own index: the same words said twice are two
        # sentences (Piper hands back the same file for them), so a file is never the key (review
        # F2 of #121).
        if part[0] not in face['parts']:
            face['parts'].add(part[0])
            face['seconds'] += _wav_seconds(audio_path)
            face['closed'] = bool(part[1])
            _worker.submit(_append_audio, face, audio_path, bool(part[1]))
        _put_face(payload, face['page_url'], face['phone_url'], face['seconds'])
        return True
    open_reply = isinstance(face, dict) and part is not None and not part[1]
    why = _not_a_video_turn(media_mode, audio_path, avatar_id)
    if why:
        logger.info(f"{TOOL}: request {rid} heard, not seen: {why}")
        return False
    if time.time() < _backoff['until']:  # the sidecar did not answer a moment ago
        logger.info(f"{TOOL}: request {rid} heard, not seen: the sidecar did not answer a moment "
                    f"ago ({_backoff['until'] - time.time():.0f} s of back-off left)")
        return False
    future = _worker.submit(live_session, audio_path, avatar_id, media_mode, rid, user_id,
                            open_reply=open_reply)
    try:
        session = future.result(timeout=SESSION_BUDGET_S)
    except FutureTimeout:
        future.cancel()  # not started yet: never opens a session nobody will watch
        if rid is not None:
            _late.append(rid)
        logger.info(f"{TOOL}: request {rid} heard, not seen: no face within "
                    f"{SESSION_BUDGET_S:.0f} s")
        return False
    except Exception as e:
        logger.warning(f"{TOOL}: request {rid} heard, not seen: live avatar skipped: "
                       f"{type(e).__name__}: {e}")
        return False
    if not session:
        return False
    _remember_owner(session['sid'], user_id, rid)
    path = STREAM_PATH.format(sid=session['sid'])
    page_url, phone_url = face_links(path, page_base=page_base, phone_base=phone_base)
    seconds = session['frames'] / max(1, session['fps'])
    _put_face(payload, page_url, phone_url, seconds)
    if open_reply:  # this reply's face: its later sentences are appended to this session
        face.update(sid=session['sid'], page_url=page_url, phone_url=phone_url, seconds=seconds,
                    parts={part[0]}, closed=False, view=session.get('view'))
    return True
