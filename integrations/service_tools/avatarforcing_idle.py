"""An avatar's IDLE face: 60 s of quiet breathing spoken by its portrait, made by the same AvatarForcing
model as the live face, so idle and live look like one person.

Owner 2026-11-27: "60 seconds of idle video using the same no volume audio that is used in central";
"idle face video link gets created at agent creation time ... set when we get agent list".  Central's
MakeItTalk idle filler is its Blank.wav (60.0 s, every sample 0) spoken by the portrait (MakeItTalk
task_c.py:2094), posted as the avatar's filler_type 'idle'.  Owner 2026-12-02: "we can add some sounds
so that the agnet need not be fully idle in idle video"; "just create an audio with some sighs and
feeble audio and replace the silent audio that gets sent".  So the idle clip is spoken over quiet
breathing with a sigh every few breaths (_idle_sound), written once here at the rate the engine reads,
and the clip carries that sound.

How a clip is made (design: review hartos-17 GO, MUSTs I1-I8):
  * want_clip(avatar) is asked where the agent list is built (an agent with a face that has no clip for
    its current portrait): at creation, on sync, on a portrait change and at boot alike, from ONE
    predicate, with no stored queue, so a restart loses nothing.
  * The job runs only while the face model is already running (it never starts the model: a video turn
    does that through the lifecycle's own decision, and it never stamps the face as used, so it never
    keeps a 4.8 GB model loaded for itself; while a clip renders it holds the model in use WITHOUT
    stamping it, _in_use_hold, so no eviction takes the model from under the clip: live 6 Dec
    23:24:39 the idle sweep unloaded it mid-clip, #170), and only when it is quiet (_quiet_enough): no turn
    being served (core.foreground.foreground_active: /chat's mark_view), nobody at the computer
    (dispatch.person_using_the_machine, the yield gate's one definition), no chat in the last
    IDLE_QUIET_S (the reply's voice and face are still being made after the handler returns; read
    from the yield gate's own last-chat stamps, dispatch.seconds_since_user_chat), and no reply's
    face being made (avatarforcing_tool.live_face_open).  It does NOT wait for the 10-minute chat
    cooldown: the face is evicted 600 s after its last live reply, so that window would almost never
    open (review hartos-17, 27 Nov).  The turn signal is polled while the clip is read, and any turn
    -- voice or video -- stops the read at once; the sidecar's save after the last byte
    (_wait_until_kept, at most SAVE_WAIT_S) is not interrupted and stays held.  A clip a turn
    interrupted stays wanted, and each retry waits twice as long (IDLE_RETRY_S up to
    IDLE_BACKOFF_MAX_S) until one completes.  It is the lowest-priority GPU work: it starts only when
    quiet, never keeps the model loaded and yields to every turn; only while one clip renders is the
    model held from eviction.
  * It is a normal sidecar session: POST /session with the idle sound and the portrait, then this module
    reads GET /live.mp4?sid (a viewer is what starts generation) and discards the bytes.  The sidecar's
    save_stream keeps every COMPLETE stream as <sid>.mp4, so when the read ends the file is there; it
    is renamed (same folder, no copy) to idle_<avatar>_<portrait mtime_ns>_<IDLE_SOUND>_<IDLE_RENDER>.mp4, and that
    avatar's older clips are removed.  The sound is in the name, so a clip made over another sound (every
    clip made over silence before 12-02) is made again.  A clip of an earlier sound or render is never
    served (stored_clip; build #40 walk W40: a cold open played the drifting pre-#241 clip); until the
    new one is kept the agent lists no idle clip, as an agent whose clip was never made.
  * cancel_idle() stops a clip being made, so a live reply never waits behind it -- also one whose
    session is still being opened (the POST in flight).  Its stream is then incomplete, nothing is
    kept, and the next listing asks again.
  * The agent list carries it with the live face's own link builder (avatarforcing_tool.face_links):
    an absolute ``video_link`` a phone can play and a same-origin ``page_link`` for the page.

A WARM session (warm_session) uses the same session path for a different job: right after a video
turn's setup brought the face model up, one 2 s session for that turn's avatar, so the
person's next reply starts warm.  It is not idle work: it skips the quiet period and the presence
gate (the person just asked for this face) and keeps nothing; it still yields to a turn being
served or a reply's face, and cancel_idle stops it.  One session at a time goes through this
module, warm or clip.
"""
import contextlib
import logging
import os
import threading
import time
import wave
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

TOOL = 'avatarforcing'
#: The owner's length, as central's Blank.wav.
IDLE_SECONDS = 60
#: The rate the engine reads (realtime_lowvram SR).
AUDIO_RATE = 16000
#: The idle clip's sound (_idle_sound), named in its file and in every clip made over it (clip_name).
IDLE_SOUND = 'breath'
#: The loudest the idle sound gets (a sigh), in dBFS: feeble, heard when listened for, never louder than
#: a whisper.  A resting breath is about 8 dB under it.
IDLE_PEAK_DBFS = -26.0
#: #241 (owner 10 Dec: the breath was added "to avoid the drift for reanchoring with sound"): the
#: engine remembers ~1.5 s of motion, so a 60 s clip drifted from its portrait (head turned, blur,
#: an open mouth).  The render goes back to the portrait's pose at a breath pause about this often
#: (stream_server reanchor_s -> lowvram.session.stream_blocks reanchor_every).
REANCHOR_S = 6.0
#: Named in the clip's file (clip_name) so a clip rendered before re-anchoring is made once more, and
#: (#259) one that does not end on its own frame 0 (the sidecar's settle tail) too: it jumped at every loop.
IDLE_RENDER = 'anchored_looped'
#: While it is not quiet yet, a wanted clip is looked at again this often (a pause between turns is
#: what a clip needs, so it is not waited out by minutes).
IDLE_RETRY_S = 15.0
#: A clip starts only this long after the person's last chat (review hartos-17, snapshot9): the
#: /chat turn signal ends with the handler, while the reply's voice (the TTS thread) and its face are
#: still being made for a few seconds more, and the person is often reading or thinking.  45 s clears
#: that tail and is still well inside the face's 600 s idle timeout.
IDLE_QUIET_S = 45.0
#: After each clip a turn interrupted, the next attempt waits twice as long, from IDLE_RETRY_S up to
#: this (15, 30, 60, ... 300 s), so a busy conversation costs a few 1-3 s attempts, not one per gap.
#: A completed clip resets it.
IDLE_BACKOFF_MAX_S = 300.0
#: While a clip is read, a turn starting is looked for this often.
TURN_POLL_S = 1.0
#: 60 s of face at the measured 1.46x real time is ~41 s; this bounds a slow GPU.
IDLE_READ_TIMEOUT_S = 300.0
POST_TIMEOUT_S = 5.0
#: After a read ends, how long make_clip waits for the sidecar to report the session finished
#: (_wait_until_kept): saving a 60 s clip is a local file write of ~13 MB.
SAVE_WAIT_S = 10.0
IDLE_PREFIX = 'idle_'
#: A warm session's audio (warm_session): one audio window, the 50 frames at 25 fps the sidecar's
#: audio graph is captured for (stream_server: prepare_graphs(audio_frames=50)); shorter audio is
#: padded to that window (engine.audio_features), so this runs the same kernels a reply does.
WARM_SECONDS = 2
#: Where this node serves an agent's idle face (keyed by AGENT, review hartos-17 I1: one avatar can front
#: several agents, and an agent's visibility is the listing's rule).  The listing carries it through the
#: live face's own builder (avatarforcing_tool.face_links): ``page_link`` same-origin for the desktop
#: page, whose loopback origin is what the LAN gate trusts, and ``video_link`` absolute on the address
#: this node advertises, for a phone -- or no ``video_link`` at all when there is no such address.
IDLE_PATH = '/avatar/idle/{prompt_id}.mp4'

_lock = threading.Lock()
_wanted = set()  # avatar ids waiting for a clip
# 'interrupted': the worker's clip did not run to its end -- a turn stopped it, or the one session
# slot was busy -- so it stays wanted and backs off (the worker's own flag).
# 'stopped': cancel_idle stopped the session being opened or read now (make_clip's own read: a
# stopped stream is not waited for).  Two flags: one meaning per flag (review of the #43 race fix).
_job = {'thread': None, 'sid': None, 'port': None, 'posting': False, 'cancel': False,
        'interrupted': False, 'stopped': False, 'backoff_s': 0.0}


def face_output_dir() -> Path:
    """The face sidecar's output folder: the one answer, avatarforcing_tool.face_output_dir."""
    from .avatarforcing_tool import face_output_dir as _face_output_dir
    return _face_output_dir()


def _idle_sound(seconds: int = IDLE_SECONDS) -> Path:
    """``seconds`` of the idle sound (_breathing) at AUDIO_RATE, mono 16-bit, written once beside the
    output folder (not in it: it is an input, never served or pruned)."""
    path = face_output_dir().parent / f'idle_{IDLE_SOUND}_{seconds}s.wav'
    want = seconds * AUDIO_RATE
    try:
        with wave.open(str(path), 'rb') as w:
            if w.getnframes() == want and w.getframerate() == AUDIO_RATE:
                return path
    except (OSError, wave.Error, EOFError) as e:
        logger.debug(f"{TOOL} idle: the idle sound is written again: {e}")
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + '.part')
    with wave.open(str(part), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(AUDIO_RATE)
        w.writeframes(_breathing(seconds, AUDIO_RATE))
    os.replace(part, path)
    return path


def _shaped_noise(rng, n: int, rate: int, bands) -> 'np.ndarray':
    """``n`` samples of noise at unit RMS whose spectrum is the sum of ``bands``: (centre Hz, width in
    octaves, weight) bumps on a log-frequency axis -- air through the mouth, coloured by its shape."""
    import numpy as np
    spec = np.fft.rfft(rng.standard_normal(n))
    f = np.maximum(np.fft.rfftfreq(n, 1.0 / rate), 1.0)
    gain = sum(w * np.exp(-0.5 * (np.log2(f / c) / width) ** 2) for c, width, w in bands)
    x = np.fft.irfft(spec * gain, n)
    return x / (np.sqrt(np.mean(x ** 2)) or 1.0)


#: The colours of one breath (_shaped_noise bands): an inhale is bright and airy, an exhale softer and
#: lower, and a sigh's exhale an open "haah" (the vowel's first formants).
_INHALE = ((1400, 1.2, 1.0), (3000, 0.8, 0.5))
_EXHALE = ((600, 1.3, 1.0), (1500, 1.0, 0.4))
_SIGH = ((700, 0.35, 1.0), (1150, 0.35, 0.7), (2500, 0.4, 0.3), (500, 1.5, 0.5))


def _breathing(seconds: int, rate: int) -> bytes:
    """Quiet resting breaths, one every 3-6 s, every 2-5 breaths a deeper one let out as a sigh: PCM16
    mono, the loudest moment at IDLE_PEAK_DBFS.  Breath noise, not a voice, so it fits every agent.
    The same every time (seeded by the length), and quiet at both ends so the clip loops with no
    click; a length too short for one breath (a warm session's) is silent."""
    import numpy as np
    rng = np.random.default_rng(seconds)
    out = np.zeros(int(seconds * rate))
    t, until_sigh = 0.6, int(rng.integers(2, 4))
    while True:
        sigh = until_sigh == 0
        d_in = rng.uniform(1.3, 1.6) if sigh else rng.uniform(0.9, 1.3)
        d_out = rng.uniform(2.0, 2.6) if sigh else rng.uniform(1.3, 1.8)
        if t + d_in + d_out > seconds - 0.4:
            break
        a_in, a_out = (0.55, 1.0) if sigh else (0.3, 0.4)
        i0, m_in = int(t * rate), int(d_in * rate)
        x = np.linspace(0, 1, m_in)
        out[i0:i0 + m_in] += a_in * np.sin(np.pi * x ** 0.8) ** 1.5 * _shaped_noise(rng, m_in, rate, _INHALE)
        o0, m_out = i0 + m_in - int(0.08 * rate), int(d_out * rate)  # the exhale follows at once
        x = np.linspace(0, 1, m_out)
        env = x ** 0.4 * (1 - x) ** 1.8
        out[o0:o0 + m_out] += a_out * env / env.max() * _shaped_noise(
            rng, m_out, rate, _SIGH if sigh else _EXHALE)
        t = (o0 + m_out) / rate + rng.uniform(0.6, 1.4)
        until_sigh = int(rng.integers(2, 5)) if sigh else until_sigh - 1
    peak = np.abs(out).max()
    if peak:
        out *= 10 ** (IDLE_PEAK_DBFS / 20) * 32767 / peak
    return np.round(out).astype('<i2').tobytes()


def clip_name(avatar_id, portrait) -> str:
    """The idle clip's file name for this portrait version, this idle sound and this render."""
    return (f"{IDLE_PREFIX}{int(avatar_id)}_{os.stat(portrait).st_mtime_ns}_{IDLE_SOUND}"
            f"_{IDLE_RENDER}.mp4")


def stored_clip(avatar_id) -> Optional[Path]:
    """The newest idle clip kept for this avatar over this sound and this render (clip_name), or None:
    a clip of an earlier one drifts, so it is never served (W40).  Reads only; makes nothing."""
    try:
        aid = int(avatar_id)
        found = list(face_output_dir().glob(f"{IDLE_PREFIX}{aid}_*_{IDLE_SOUND}_{IDLE_RENDER}.mp4"))
        return max(found, key=lambda p: p.stat().st_mtime) if found else None
    except (OSError, TypeError, ValueError):
        return None


def want_clip(avatar_id) -> None:
    """Ask for this avatar's idle clip; made in the background when the face is running and quiet."""
    from core.teacher_avatar import avatar_id_from
    aid = avatar_id_from(avatar_id)
    if aid is None:
        return
    with _lock:
        _wanted.add(aid)
        if _job['thread'] is not None and _job['thread'].is_alive():
            return
        t = threading.Thread(target=_worker, name='avatar-idle', daemon=True)
        _job['thread'] = t
    t.start()


def cancel_idle(reason: str = 'a live reply') -> bool:
    """Stop the session this module is running (a turn takes the GPU): an idle clip being made, or
    a warm session, also one still being opened.  True when there was one; an idle clip stays
    wanted and is made in the next pause, a warm is simply not run again."""
    with _lock:
        sid, port, posting = _job['sid'], _job['port'], _job['posting']
        if posting:
            _job['cancel'] = True  # make_clip stops it as soon as its sid is known
        if sid or posting:
            _job['interrupted'] = True
            _job['stopped'] = True
    if sid and port:
        _stop_session(port, sid)
    if sid or posting:
        logger.info(f"{TOOL} idle: session {sid or '(opening)'} stopped: {reason}")
    return bool(sid or posting)


def _stop_session(port, sid) -> None:
    try:
        import requests
        requests.delete(f'http://127.0.0.1:{port}/live.mp4', params={'sid': sid}, json={}, timeout=2)
    except Exception as e:
        logger.debug(f"{TOOL} idle: stop of {sid} not delivered: {e}")


def _in_use_hold():
    """The lifecycle's own in-use hold on the face model for an idle clip being made
    (model_lifecycle.inference_guard, the hold a reply's face takes in
    avatarforcing_tool._hold_while_streaming), taken WITHOUT stamping the model used
    (counts_as_use=False): no eviction takes the model from under the clip, and its idle timer stays
    where the last live reply put it, so idle work never keeps the model loaded for itself (the rule
    above; review of #170).  Live 6 Dec 23:24:39 (#170): with no hold the idle sweep unloaded the
    model in the middle of a clip, 600 s after the last reply.  When the lifecycle cannot be reached
    the clip is made without the hold, as before, and says so."""
    try:
        from .model_lifecycle import get_model_lifecycle_manager
        return get_model_lifecycle_manager().inference_guard(TOOL, counts_as_use=False)
    except Exception:
        logger.warning(f"{TOOL} idle: the model's in-use hold could not be taken; the clip is "
                       "made without it, and the idle sweep may unload the model under it",
                       exc_info=True)
        return contextlib.nullcontext()


def _sidecar_port() -> Optional[int]:
    from .runtime_manager import runtime_tool_manager
    return runtime_tool_manager.get_tool_port(TOOL)


def _turn_in_flight() -> bool:
    """A person's turn is being served right now: core.foreground.foreground_active (/chat's
    mark_view; this process's count, or another process's foreground marker).  Fails CLOSED: where
    core.foreground has no yield gate registered (the HARTOS gates are not wired in this process) or
    the signal cannot be read, a turn is assumed and no clip is made (review hartos-17)."""
    try:
        from core import foreground
        if not foreground.yield_gate_registered():
            return True
        return bool(foreground.foreground_active())
    except Exception:
        logger.warning(f"{TOOL} idle: could not tell whether a turn is being served; "
                       "taking one as served, so no idle clip is made now", exc_info=True)
        return True


def _seconds_since_user_chat() -> Optional[float]:
    """Seconds since the person's last chat, from the one source the yield gate's cooldown reads
    (dispatch.seconds_since_user_chat); None when none is that recent.  Fails closed: 0.0 (just
    chatted) when it cannot be read."""
    try:
        from integrations.agent_engine.dispatch import seconds_since_user_chat
        return seconds_since_user_chat()
    except Exception:
        logger.warning(f"{TOOL} idle: could not read when the person last chatted; "
                       "taking it as just now, so no idle clip is made yet", exc_info=True)
        return 0.0


def _person_at_the_machine() -> bool:
    """A person is using this computer: dispatch.person_using_the_machine, the ONE definition the
    yield gate names its person reasons from (a request being served, or input at the desk within
    the governor's idle threshold).  Not dispatch.background_work_must_yield: that one also asks
    whose TURN is running, and this job runs on no turn (no request id), where it always answers
    False.  Measured on build #8, 28 Nov 19:58: a clip rendered while the owner was at Nunba
    talking to the voice orb, and live audio stuttered.  The definition itself reads an
    unreadable foreground or governor as nobody (fail-open, so a broken read never starves the
    clip); only when dispatch cannot be imported at all is someone assumed and no clip made, as
    _seconds_since_user_chat already does.  Input at the desk is the OS probe (120 s threshold):
    a person who only talks to the voice orb is seen through the chat stamp, not here."""
    try:
        from integrations.agent_engine.dispatch import person_using_the_machine
        return person_using_the_machine() is not None
    except Exception:
        logger.warning(f"{TOOL} idle: could not tell whether a person is at the computer; "
                       "taking someone as there, so no idle clip is made yet", exc_info=True)
        return True


def _quiet_enough() -> bool:
    """A clip may start now: no turn being served, nobody at the computer (_person_at_the_machine),
    no chat in the last IDLE_QUIET_S (the reply's voice and face tail, the person reading), and no
    reply's face being made (review hartos-17)."""
    if _turn_in_flight() or _person_at_the_machine():
        return False
    since = _seconds_since_user_chat()
    if since is not None and since < IDLE_QUIET_S:
        return False
    try:
        from .avatarforcing_tool import live_face_open
        return not live_face_open()
    except Exception:
        logger.warning(f"{TOOL} idle: could not tell whether a reply's face is being made; "
                       "taking one as made, so no idle clip is made now", exc_info=True)
        return False


def _worker() -> None:
    from .avatarforcing_tool import _portrait
    while True:
        with _lock:
            if not _wanted:
                _job['thread'] = None
                return
            aid = next(iter(_wanted))
        port = _sidecar_port()
        if not port:  # the face is not running: never started for an idle clip; the wish is kept
            with _lock:
                _job['thread'] = None
            return
        face = _portrait(aid)
        if not face or (face_output_dir() / clip_name(aid, face)).is_file():
            with _lock:  # no portrait, or this portrait's clip is kept already
                _wanted.discard(aid)
            continue
        if not _quiet_enough():
            time.sleep(IDLE_RETRY_S)
            continue
        with _lock:
            _job['interrupted'] = False
        made, wait = None, 0.0
        try:
            made = make_clip(aid, port)
        except Exception as e:
            logger.warning(f"{TOOL} idle: no clip for avatar {aid}: {type(e).__name__}: {e}")
        finally:
            with _lock:
                if _job['interrupted']:  # kept wanted; the next attempt waits longer each time
                    _job['backoff_s'] = (min(IDLE_BACKOFF_MAX_S, _job['backoff_s'] * 2)
                                         if _job['backoff_s'] else IDLE_RETRY_S)
                    wait = _job['backoff_s']
                else:  # made, or failed: not asked again until the next listing
                    _wanted.discard(aid)
                    if made is not None:
                        _job['backoff_s'] = 0.0
                _job['interrupted'] = False
        if wait:
            time.sleep(wait)


def make_clip(avatar_id, port, warm_seconds: Optional[int] = None) -> Optional[Path]:
    """Make this avatar's idle clip now through the running sidecar on ``port``; its path, or None.

    ``warm_seconds`` (warm_session): the same session over that many seconds of the idle sound, made
    only to warm the engine for this portrait; nothing is kept -- the sidecar's saved stream is removed and its
    former path returned, so None still means "did not complete".  One session at a time goes
    through this module: a call while another is being opened or read returns None (an idle clip
    then counts as interrupted and stays wanted)."""
    from .avatarforcing_tool import _portrait
    face = _portrait(avatar_id)
    if not face:
        logger.info(f"{TOOL} idle: avatar {avatar_id} has no portrait here; no idle clip")
        return None
    out = face_output_dir()
    final = out / clip_name(avatar_id, face)
    if not warm_seconds and final.is_file():
        return final
    import requests
    from core.http_pool import pooled_post_once
    with _lock:
        if _job['posting'] or _job['sid']:  # cancel_idle can stop only one session it knows
            if not warm_seconds:
                _job['interrupted'] = True
            return None
        _job.update(posting=True, cancel=False, stopped=False)
    sid, r = None, None
    try:
        body = {'audio_url': _idle_sound(warm_seconds or IDLE_SECONDS).resolve().as_uri(),
                'image_url': Path(face).resolve().as_uri()}
        if not warm_seconds:  # a whole idle clip holds the portrait's pose (#241); a warm is 2 s
            body['reanchor_s'] = REANCHOR_S
        r = pooled_post_once(f'http://127.0.0.1:{port}/session', timeout=POST_TIMEOUT_S, json=body)
        sid = (r.json() or {}).get('sid') if r.status_code == 200 else None
    finally:
        with _lock:  # the sid is known in the same step, so cancel_idle never sees neither
            _job['posting'] = False
            if sid:
                _job.update(sid=sid, port=port)
    if not sid:
        logger.info(f"{TOOL} idle: the sidecar refused the idle session ({r.status_code})")
        return None
    with _lock:
        _job.update(sid=sid, port=port)
        cancelled = _job['cancel']
    if cancelled:  # a live reply arrived while the session was being opened (review rv_face2 A3)
        _stop_session(port, sid)
        with _lock:
            _job.update(sid=None, port=None, cancel=False)
        return None
    # An idle clip holds the model in use, unstamped, while it is made (_in_use_hold); a warm
    # session takes no hold (warm_session: the model is not kept loaded on its account).  A turn
    # seen while the clip is read stops the read (below) and the hold goes after it; the save wait
    # after the last byte (_wait_until_kept, at most SAVE_WAIT_S) stays held.
    with (_in_use_hold() if not warm_seconds else contextlib.nullcontext()):
        try:
            with requests.get(f'http://127.0.0.1:{port}/live.mp4', params={'sid': sid}, stream=True,
                              timeout=(5, IDLE_READ_TIMEOUT_S)) as resp:
                looked = time.monotonic()
                for _chunk in resp.iter_content(65536):
                    now = time.monotonic()
                    if now - looked < TURN_POLL_S:
                        continue
                    looked = now
                    if _turn_in_flight():  # any turn, voice or video, takes the GPU back at once
                        cancel_idle('a turn started')
                        break
        finally:
            with _lock:
                _job.update(sid=None, port=None)
                stopped = _job.get('stopped') or _job['cancel']
        if not stopped:
            _wait_until_kept(port)
    kept = out / f'{sid}.mp4'
    if not kept.is_file():  # stopped (a live reply) or incomplete: nothing kept, asked again later
        logger.info(f"{TOOL} idle: avatar {avatar_id}'s "
                    f"{'warm session' if warm_seconds else 'idle clip'} was not completed"
                    f"{'' if warm_seconds else '; asked again later'}")
        return None
    if warm_seconds:  # made only to warm the engine: never served, never kept
        try:
            kept.unlink()
        except OSError as e:
            logger.debug(f"{TOOL} idle: warm session {sid}'s file not removed: {e}")
        logger.info(f"{TOOL} idle: engine warmed for avatar {avatar_id} (session {sid})")
        return kept
    os.replace(kept, final)
    for old in out.glob(f"{IDLE_PREFIX}{int(avatar_id)}_*.mp4"):
        if old != final:
            try:
                old.unlink()
            except OSError as e:
                logger.debug(f"{TOOL} idle: older idle clip {old.name} not removed: {e}")
    logger.info(f"{TOOL} idle: avatar {avatar_id}'s idle clip kept: {final.name}")
    return final


def warm_session(avatar_id, port) -> bool:
    """One short session for this avatar, right after the face model came up for it
    (avatarforcing_tool._start_setup), so the person's next video reply starts warm: the portrait's
    crop is in the sidecar's REF_CACHE, it is the engine's current reference, and the per-session
    work has run once.  Build #8, 28 Nov: the first reply after a load reached its first frame in
    1.0-2.7 s, later ones in 0.4-0.5 s.

    Through make_clip's own session path (review of the warm design, 28 Nov): no .owner record, so
    no audit row; nothing kept; the model is not stamped as used (it is not kept loaded on this
    session's account); the live face's back-off is never set; and cancel_idle stops it, so a reply
    never waits behind it.  Skipped while a turn is being served or a reply's face is open.  A person
    at the computer does not skip it (they just asked for this face), nor does the idle clip's quiet
    period.  True when the session ran to its end."""
    if _turn_in_flight():
        logger.info(f"{TOOL} idle: no warm session for avatar {avatar_id}: a turn is being served")
        return False
    try:
        from .avatarforcing_tool import live_face_open
        if live_face_open():
            logger.info(f"{TOOL} idle: no warm session for avatar {avatar_id}: a reply's face is open")
            return False
    except Exception:
        logger.warning(f"{TOOL} idle: could not tell whether a reply's face is open; "
                       f"no warm session for avatar {avatar_id}", exc_info=True)
        return False
    try:
        return make_clip(avatar_id, port, warm_seconds=WARM_SECONDS) is not None
    except Exception as e:
        logger.info(f"{TOOL} idle: warm session for avatar {avatar_id} failed: {type(e).__name__}: {e}")
        return False


def _wait_until_kept(port) -> None:
    """Wait for the sidecar to finish the session it just streamed.  It keeps a complete stream
    (stream_server.save_stream) AFTER the viewer's last byte, and only then reports running=False
    on /health; reading <sid>.mp4 at once raced that write.  Live on build #9, 29 Nov 01:46:51: the
    warm session's read ended at .231 and found no file, logged "not completed", and the file
    landed a moment later and was left behind; the idle clip's first attempt on build #8 (19:58:39,
    "not completed; asked again later") looks the same.  Bounded by SAVE_WAIT_S; an unreadable
    /health stops the wait."""
    from core.http_pool import pooled_get
    deadline = time.monotonic() + SAVE_WAIT_S
    while time.monotonic() < deadline:
        try:
            if not (pooled_get(f'http://127.0.0.1:{port}/health', timeout=2).json() or {}).get('running'):
                return
        except Exception:
            return
        time.sleep(0.1)


def with_idle_face(fillers, prompt_id, avatar_id, phone_base: str = '') -> list:
    """An agent's fillers for the agent list, with its idle face first when one is kept (review
    hartos-17 I5: the local clip, by the same model as the live face, before central's MakeItTalk
    one).  An agent with a face but no clip for it yet asks for one (want_clip): this is the ONE place
    the "no clip" predicate is checked, at creation, sync and boot alike.  Never raises."""
    fillers = list(fillers or [])
    try:
        from core.teacher_avatar import avatar_id_from
        aid = avatar_id_from(avatar_id)
        if aid is None or prompt_id in (None, ''):
            return fillers
        want_clip(aid)  # the worker checks this portrait's clip (a new portrait gets a new one)
        if stored_clip(aid) is None:
            return fillers
        from .avatarforcing_tool import face_links
        page_link, phone_link = face_links(IDLE_PATH.format(prompt_id=prompt_id),
                                           phone_base=phone_base)
        filler = {'type': 'idle', 'page_link': page_link, 'source': 'local_face'}
        if phone_link.startswith(('http://', 'https://')):
            # A phone's link only when this node has an address to give it: a relative one would be
            # read against whatever host the phone listed through (review hartos-17).
            filler['video_link'] = phone_link
        return [filler] + fillers
    except Exception as e:
        logger.debug(f"{TOOL} idle: no idle filler for agent {prompt_id}: {e}")
        return fillers
