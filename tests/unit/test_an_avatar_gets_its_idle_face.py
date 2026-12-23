"""An avatar's idle face: 60 s of quiet breathing spoken by its portrait, by the live face's own model
(owner 27 Nov: "60 seconds of idle video using the same no volume audio that is used in central";
12-02: "replace the silent audio that gets sent" with "some sighs and feeble audio")."""
import contextlib
import importlib
import itertools
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.unit.face_start_marks import start_marks as _start_marks

idle = importlib.import_module('integrations.service_tools.avatarforcing_idle')
af = importlib.import_module('integrations.service_tools.avatarforcing_tool')


@pytest.fixture(autouse=True)
def clean_job(monkeypatch):
    """The module's one job record starts each test empty (backoff, interruption)."""
    monkeypatch.setattr(idle, '_job', {'thread': None, 'sid': None, 'port': None, 'posting': False,
                                       'cancel': False, 'interrupted': False, 'stopped': False,
                                       'backoff_s': 0.0})


@pytest.fixture
def out(monkeypatch, tmp_path):
    monkeypatch.setenv('HEVOLVE_MODEL_DIR', str(tmp_path / 'models'))
    d = tmp_path / 'models' / 'avatarforcing' / 'output'
    d.mkdir(parents=True)
    return d


@pytest.fixture
def portrait(tmp_path, monkeypatch):
    p = tmp_path / 'face.png'
    p.write_bytes(b'png')
    monkeypatch.setattr(af, '_portrait', lambda a: str(p) if a == 7 else None)
    return p


class _Post:
    def __init__(self, sid='abcdef012345', status=200):
        self.status_code, self._sid = status, sid

    def json(self):
        return {'sid': self._sid}


class _Stream:
    """GET /live.mp4: the sidecar writes <sid>.mp4 as the read ends when the stream completes."""
    def __init__(self, out, sid, complete=True):
        self.out, self.sid, self.complete = out, sid, complete

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_content(self, n):
        yield b'x' * 10
        if self.complete:
            (self.out / f'{self.sid}.mp4').write_bytes(b'idle-face')


def _sidecar(monkeypatch, out, complete=True, sid='abcdef012345'):
    posted = []
    monkeypatch.setattr('core.http_pool.pooled_post_once',
                        lambda url, timeout=None, json=None: posted.append(json) or _Post(sid))
    import requests
    monkeypatch.setattr(requests, 'get', lambda url, **k: _Stream(out, sid, complete))
    return posted


# The idle sound itself (owner 12-02: breathing and sighs, no longer 60 s of zeros) is pinned in
# tests/unit/test_an_idle_face_breathes.py.


def test_a_clip_is_made_kept_under_its_portrait_version_and_replaces_the_old_one(out, portrait,
                                                                                 monkeypatch):
    old = out / 'idle_7_1.mp4'
    old.write_bytes(b'old')
    posted = _sidecar(monkeypatch, out)
    got = idle.make_clip(7, 4321)
    # #241: re-anchored at the breath pauses; the name tells it from a drifting render, so every
    # agent's clip is made once more
    # #259: the render also ends on its frame 0 (a seamless loop), so every clip is made once more
    assert got == out / f'idle_7_{os.stat(portrait).st_mtime_ns}_breath_anchored_looped.mp4' and got.read_bytes() == b'idle-face'
    assert not old.exists() and not (out / 'abcdef012345.mp4').exists()
    assert posted[0]['audio_url'].endswith('idle_breath_60s.wav')
    assert posted[0]['reanchor_s'] == idle.REANCHOR_S == 6.0
    assert posted[0]['image_url'] == Path(portrait).resolve().as_uri()
    assert idle.stored_clip(7) == got


def test_a_clip_of_an_earlier_render_is_never_served(out, portrait, monkeypatch):
    """Build #40 walk W40, 10 Dec 14:59 IST: a cold open played the pre-#241 clip (sharpness 117 -> ~25,
    mouth wide open) because the newest clip of ANY render was served until the new one was made, at
    15:18 when the desk went quiet.  Only a clip of this sound and this render is served; until it is
    kept the agent lists no idle clip and /avatar/idle answers 404, so the page shows what it shows
    with none."""
    monkeypatch.setattr(idle, 'want_clip', lambda a: None)
    mt = os.stat(portrait).st_mtime_ns
    for name in (f'idle_7_{mt}.mp4', f'idle_7_{mt}_breath.mp4', f'idle_7_{mt}_breath_anchored.mp4'):
        (out / name).write_bytes(b'drifting')
    assert idle.stored_clip(7) is None
    assert idle.with_idle_face([], 42, 7) == []
    kept = out / idle.clip_name(7, portrait)
    kept.write_bytes(b'held')
    assert idle.stored_clip(7) == kept


def test_an_incomplete_stream_keeps_nothing(out, portrait, monkeypatch):
    _sidecar(monkeypatch, out, complete=False)
    assert idle.make_clip(7, 4321) is None
    assert idle.stored_clip(7) is None


def test_a_clip_already_made_for_this_portrait_is_not_made_again(out, portrait, monkeypatch):
    (out / idle.clip_name(7, portrait)).write_bytes(b'kept')
    monkeypatch.setattr('core.http_pool.pooled_post_once',
                        lambda *a, **k: pytest.fail('no new session for a kept clip'))
    assert idle.make_clip(7, 4321).read_bytes() == b'kept'


def test_no_portrait_no_clip(out, portrait):
    assert idle.make_clip(8, 4321) is None


def test_a_live_reply_stops_a_clip_being_made(monkeypatch):
    import requests
    deleted = []
    monkeypatch.setattr(requests, 'delete', lambda url, **k: deleted.append((url, k['params'])))
    monkeypatch.setitem(idle._job, 'sid', 'abcdef012345')
    monkeypatch.setitem(idle._job, 'port', 4321)
    assert idle.cancel_idle() is True
    assert deleted == [('http://127.0.0.1:4321/live.mp4', {'sid': 'abcdef012345'})]
    monkeypatch.setitem(idle._job, 'sid', None)
    assert idle.cancel_idle() is False


def test_a_live_reply_during_the_idle_post_stops_the_session_it_opens(out, portrait, monkeypatch):
    """rv_face2 A3 race: the idle sid is known only after its POST; a live request in that window is
    remembered and the session is stopped the moment its sid is known, never read to the end."""
    import requests
    deleted, read = [], []

    def post(url, timeout=None, json=None):
        idle.cancel_idle()  # a live reply arrives while the idle session is being opened
        return _Post('abcdef012345')
    monkeypatch.setattr('core.http_pool.pooled_post_once', post)
    monkeypatch.setattr(requests, 'delete', lambda url, **k: deleted.append(k['params']['sid']))
    monkeypatch.setattr(requests, 'get', lambda url, **k: read.append(url) or _Stream(out, 'x'))
    assert idle.make_clip(7, 4321) is None
    assert deleted == ['abcdef012345'] and read == []


class _LateSave(_Stream):
    """The sidecar keeps a complete stream AFTER the viewer's last byte (save, then running=False)."""
    def iter_content(self, n):
        yield b'x' * 10


def _health_then_saved(monkeypatch, out, sid):
    asked = []

    class _H:
        def __init__(self, running):
            self.running = running

        def json(self):
            return {'ok': True, 'ready': True, 'running': self.running}

    def get(url, timeout=None):
        asked.append(url)
        if len(asked) == 2:  # the save lands while the reader waits
            (out / f'{sid}.mp4').write_bytes(b'face')
        return _H(running=len(asked) < 3)
    monkeypatch.setattr('core.http_pool.pooled_get', get)
    return asked


def test_a_stream_kept_after_its_last_byte_is_still_found(out, portrait, monkeypatch):
    """Live on build #9, 29 Nov 01:46:51: the warm session's read ended, no <sid>.mp4 yet, "not
    completed" -- and the file landed a moment later and was left behind.  The reader now waits
    for the sidecar's own running=False before it looks."""
    import requests
    monkeypatch.setattr('core.http_pool.pooled_post_once', lambda *a, **k: _Post('abcdef012345'))
    monkeypatch.setattr(requests, 'get', lambda url, **k: _LateSave(out, 'abcdef012345'))
    asked = _health_then_saved(monkeypatch, out, 'abcdef012345')
    got = idle.make_clip(7, 4321)
    assert got == out / idle.clip_name(7, portrait) and got.read_bytes() == b'face'
    assert len(asked) == 3 and all(u.endswith('/health') for u in asked)
    # and a warm session removes its file instead of leaving it behind
    asked.clear()
    monkeypatch.setattr(idle, '_turn_in_flight', lambda: False)
    monkeypatch.setattr(af, 'live_face_open', lambda: False)
    assert idle.warm_session(7, 4321) is True
    assert not (out / 'abcdef012345.mp4').exists()


def test_a_stopped_stream_does_not_wait(out, portrait, monkeypatch):
    import requests
    monkeypatch.setattr('core.http_pool.pooled_post_once', lambda *a, **k: _Post('abcdef012345'))
    monkeypatch.setattr(requests, 'delete', lambda url, **k: None)

    class _Cut(_Stream):
        def iter_content(self, n):
            idle.cancel_idle('a live reply')
            yield b'x'
    monkeypatch.setattr(requests, 'get', lambda url, **k: _Cut(out, 'abcdef012345'))
    monkeypatch.setattr('core.http_pool.pooled_get', lambda *a, **k: pytest.fail('no wait after a stop'))
    assert idle.make_clip(7, 4321) is None


# ── the warm session after a setup (#43; review of the warm design, 28 Nov) ─────────────────────

def _warm_ready(monkeypatch, turn=False, live=False):
    monkeypatch.setattr(idle, '_turn_in_flight', lambda: turn)
    monkeypatch.setattr(af, 'live_face_open', lambda: live)
    # a warm is never a reply: never live_session's path (its .owner, notify_access, back-off)
    monkeypatch.setattr(af, 'live_session', lambda *a, **k: pytest.fail('a warm is not a reply'))
    monkeypatch.setattr(af, '_remember_owner', lambda *a, **k: pytest.fail('a warm has no owner'))


def test_a_warm_session_runs_for_a_kept_clips_avatar_and_keeps_nothing(out, portrait, monkeypatch):
    """Build #8: the first reply after a load reached its first frame in 1.0-2.7 s, later ones in
    0.4-0.5 s.  One short silent session for the turn's avatar warms it; nothing of it is kept."""
    clip = out / idle.clip_name(7, portrait)
    clip.write_bytes(b'kept')  # an idle clip already made does not skip the warm
    posted = _sidecar(monkeypatch, out)
    _warm_ready(monkeypatch)
    backoff = dict(af._backoff)
    assert idle.warm_session(7, 4321) is True
    assert posted[0]['audio_url'].endswith(f'idle_breath_{idle.WARM_SECONDS}s.wav')
    assert posted[0]['image_url'] == Path(portrait).resolve().as_uri()
    assert 'reanchor_s' not in posted[0]  # a 2 s warm-up has nothing to drift (#241)
    assert not (out / 'abcdef012345.mp4').exists() and clip.read_bytes() == b'kept'
    assert list(out.glob('*.owner')) == [] and af._backoff == backoff
    assert idle._job['sid'] is None and idle._job['posting'] is False


def test_a_warm_session_is_skipped_while_a_turn_or_a_reply_face_runs(out, portrait, monkeypatch):
    monkeypatch.setattr('core.http_pool.pooled_post_once',
                        lambda *a, **k: pytest.fail('no warm session now'))
    _warm_ready(monkeypatch, turn=True)
    assert idle.warm_session(7, 4321) is False
    _warm_ready(monkeypatch, live=True)
    assert idle.warm_session(7, 4321) is False


def test_a_person_at_the_computer_does_not_skip_the_warm(out, portrait, monkeypatch):
    """They just asked for this face; the idle clip's presence and quiet gates are not the warm's."""
    _sidecar(monkeypatch, out)
    _warm_ready(monkeypatch)
    monkeypatch.setattr(idle, '_person_at_the_machine', lambda: True)
    monkeypatch.setattr(idle, '_seconds_since_user_chat', lambda: 1.0)
    assert idle.warm_session(7, 4321) is True


def test_a_live_reply_stops_a_warm_session_being_read(out, portrait, monkeypatch):
    import requests
    deleted = []
    monkeypatch.setattr(requests, 'delete', lambda url, **k: deleted.append(k['params']['sid']))

    class _Interrupted(_Stream):
        def iter_content(self, n):
            idle.cancel_idle('a live reply')  # the reply arrives mid-read; the stream ends incomplete
            yield b'x'
    monkeypatch.setattr('core.http_pool.pooled_post_once', lambda *a, **k: _Post('abcdef012345'))
    monkeypatch.setattr(requests, 'get', lambda url, **k: _Interrupted(out, 'abcdef012345'))
    _warm_ready(monkeypatch)
    assert idle.warm_session(7, 4321) is False
    assert deleted == ['abcdef012345']


def test_one_session_at_a_time_and_a_busy_idle_clip_stays_wanted(out, portrait, monkeypatch):
    """cancel_idle knows one session: a second one is not opened beside it.  An idle clip that finds
    a warm running counts as interrupted (kept wanted); a warm that finds a clip running just skips."""
    monkeypatch.setattr('core.http_pool.pooled_post_once',
                        lambda *a, **k: pytest.fail('no second session'))
    _warm_ready(monkeypatch)
    monkeypatch.setitem(idle._job, 'sid', 'running01')
    assert idle.warm_session(7, 4321) is False and idle._job['interrupted'] is False
    assert idle.make_clip(7, 4321) is None and idle._job['interrupted'] is True


def test_a_setup_a_video_turn_started_warms_its_avatar_once_the_model_is_ready(monkeypatch):
    """_start_setup's success: wait for /health ready, then one warm session for the turn's avatar;
    a failed setup warms nothing."""
    import concurrent.futures
    import threading
    import types
    warmed, health = [], iter([{'ready': False}, {'ready': True}])

    class _Health:
        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body
    monkeypatch.setattr('core.http_pool.pooled_get', lambda url, timeout=None: _Health(next(health)))
    monkeypatch.setattr(idle, 'warm_session', lambda aid, port: warmed.append((aid, port)) or True)
    monkeypatch.setattr(af, '_can_run_here', lambda rtm: True)
    monkeypatch.setattr(af, '_setup', {'future': None, 'started_at': 0.0, 'failed': False})
    started = []

    def _thread(*a, **k):  # the module's own threads only, really run and joined below
        t = threading.Thread(*a, **k)
        started.append(t)
        return t
    monkeypatch.setattr(af, 'threading', types.SimpleNamespace(Thread=_thread))

    def run_setup(result):
        fut = concurrent.futures.Future()
        monkeypatch.setattr(af, '_begin_load', lambda: fut)  # the orchestrator's load (F-D3-1)

        class _Rtm:
            vram = _start_marks()

            def get_tool_port(self, tool):
                return 5123

            def has_live_process(self, tool):
                return True
        af._setup['started_at'] = 0.0
        af._start_setup(_Rtm(), 'req1', 7)
        fut.set_result(result)

    run_setup(object())  # the row, loaded
    for t in started:
        t.join(timeout=10)
    assert warmed == [(7, 5123)] and [t.name for t in started] == ['avatar-warm']
    warmed.clear()
    run_setup(None)  # not loaded: no room it could make
    assert warmed == [] and len(started) == 1


slept = []


def _worker_with(monkeypatch, out, portrait, here, port=4321, make=None):
    made = []
    slept.clear()
    monkeypatch.setattr(idle, '_sidecar_port', lambda: port)
    monkeypatch.setattr(idle, '_quiet_enough', lambda: not here.pop(0) if here else True)
    monkeypatch.setattr(idle.time, 'sleep', lambda s: slept.append(s))
    monkeypatch.setattr(idle, 'make_clip', make or (lambda aid, p: made.append(aid)))
    idle._wanted.clear()
    idle._wanted.add(7)
    idle._worker()
    return made


def test_the_clip_waits_while_a_turn_is_served(out, portrait, monkeypatch):
    """rv_face2 A3 / hartos-17 ruling: the turn-in-flight signal, not a quiet check of its own."""
    made = _worker_with(monkeypatch, out, portrait, here=[True, True, False])
    assert made == [7]


def test_a_clip_a_turn_stopped_stays_wanted_and_is_made_in_the_next_pause(out, portrait, monkeypatch):
    calls = []

    def make(aid, port):
        calls.append(aid)
        if len(calls) == 1:
            idle._job['interrupted'] = True  # what cancel_idle marks when a turn stops the clip
        return None
    _worker_with(monkeypatch, out, portrait, here=[], make=make)
    assert calls == [7, 7] and idle._wanted == set()


def test_a_clip_that_failed_is_not_retried_until_the_next_listing(out, portrait, monkeypatch):
    calls = []
    _worker_with(monkeypatch, out, portrait, here=[], make=lambda aid, p: calls.append(aid))
    assert calls == [7] and idle._wanted == set()


def test_the_gate_is_a_turn_in_flight_not_the_ten_minute_chat_cooldown(monkeypatch):
    """hartos-17 ruling: should_yield_to_user's 600 s cooldown outlasts the face (evicted 600 s after
    its last reply), so the clip would never be made.  Only a turn being served now holds it."""
    from core import foreground
    monkeypatch.setattr(foreground, '_yield_gate', lambda: True)  # chatted a minute ago
    monkeypatch.setattr(foreground, 'foreground_active', lambda: False)
    assert idle._turn_in_flight() is False
    monkeypatch.setattr(foreground, 'foreground_active', lambda: True)
    assert idle._turn_in_flight() is True


def test_the_gate_fails_closed(monkeypatch):
    """No gate wired in this process, or a signal that cannot be read: a turn is assumed."""
    from core import foreground
    monkeypatch.setattr(foreground, 'foreground_active', lambda: False)
    monkeypatch.setattr(foreground, '_yield_gate', None)
    assert idle._turn_in_flight() is True
    monkeypatch.setattr(foreground, '_yield_gate', lambda: False)
    monkeypatch.setattr(foreground, 'foreground_active',
                        lambda: (_ for _ in ()).throw(OSError('marker dir')))
    assert idle._turn_in_flight() is True


class _LongStream(_Stream):
    """A clip still being generated: chunks until the sidecar is told to stop."""
    def __init__(self, out, sid, stopped):
        super().__init__(out, sid, complete=False)
        self.stopped = stopped

    def iter_content(self, n):
        for _ in range(50):
            if self.stopped:
                return
            yield b'x' * 10


def test_a_turn_starting_while_a_clip_is_read_stops_it_at_once(out, portrait, monkeypatch):
    """hartos-17 ruling: the signal is polled during the ~41 s read; a VOICE turn (which never reaches
    live_session's cancel_idle) stops the clip too.  Nothing is kept; the clip stays wanted."""
    import requests
    stopped = []
    monkeypatch.setattr('core.http_pool.pooled_post_once',
                        lambda url, timeout=None, json=None: _Post('abcdef012345'))
    monkeypatch.setattr(requests, 'get', lambda url, **k: _LongStream(out, 'abcdef012345', stopped))
    monkeypatch.setattr(requests, 'delete', lambda url, **k: stopped.append(k['params']['sid']))
    clock = itertools.count(0, 2)
    monkeypatch.setattr(idle.time, 'monotonic', lambda: next(clock))
    turns = [False, False, True]
    monkeypatch.setattr(idle, '_turn_in_flight', lambda: turns.pop(0) if turns else True)
    idle._job['interrupted'] = False
    assert idle.make_clip(7, 4321) is None
    assert stopped == ['abcdef012345'] and idle._job['interrupted'] is True
    assert idle.stored_clip(7) is None
    idle._job['interrupted'] = False


def test_the_face_is_never_started_for_an_idle_clip_and_the_wish_is_kept(out, portrait, monkeypatch):
    made = _worker_with(monkeypatch, out, portrait, here=[], port=None)
    assert made == [] and idle._wanted == {7}
    idle._wanted.clear()


def test_a_clip_kept_for_this_portrait_is_not_made_again_by_the_worker(out, portrait, monkeypatch):
    (out / idle.clip_name(7, portrait)).write_bytes(b'kept')
    assert _worker_with(monkeypatch, out, portrait, here=[]) == []


def test_finding_a_clip_creates_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv('HEVOLVE_MODEL_DIR', str(tmp_path / 'm'))
    assert idle.stored_clip(7) is None
    assert not (tmp_path / 'm').exists()


# ── the agent list carries it ───────────────────────────────────────────────────────────────

def test_a_kept_clip_is_the_agents_first_idle_filler_before_centrals(out, monkeypatch):
    """One link builder (rv_face2 A1): a phone gets an absolute link, the page a same-origin one."""
    monkeypatch.setattr(idle, 'want_clip', lambda a: None)
    (out / f'idle_7_5_{idle.IDLE_SOUND}_{idle.IDLE_RENDER}.mp4').write_bytes(b'kept')
    central = {'type': 'idle', 'video_link': 'https://central.test/idle.mp4'}
    got = idle.with_idle_face([central], 42, 7, phone_base='http://192.168.0.10:5000/')
    assert got == [{'type': 'idle', 'video_link': 'http://192.168.0.10:5000/avatar/idle/42.mp4',
                    'page_link': '/avatar/idle/42.mp4', 'source': 'local_face'}, central]


def test_no_address_for_a_phone_means_no_phone_link(out, monkeypatch):
    """hartos-17: with no advertisable base, the filler carries the page's link only, never a relative
    video_link a phone would read against whatever host it listed through."""
    monkeypatch.setattr(idle, 'want_clip', lambda a: None)
    (out / f'idle_7_5_{idle.IDLE_SOUND}_{idle.IDLE_RENDER}.mp4').write_bytes(b'kept')
    got = idle.with_idle_face([], 42, 7, phone_base='')
    assert got == [{'type': 'idle', 'page_link': '/avatar/idle/42.mp4', 'source': 'local_face'}]


_ENTRY = os.path.join(os.path.dirname(__file__), '..', '..', 'hart_intelligence_entry.py')


def _prompts_client(merge, central=None):
    """GET /prompts from its shipping source: hart_intelligence_entry cannot be imported in a unit
    test (it boots the runtime and dials the network: rv_face2's socket seal refused 3 attempts), so
    get_prompts is lifted out by AST and run on a fresh Flask app with the names it reads supplied,
    as test_prompts_list_excludes_proposed_plans does."""
    import ast
    import json as _json
    import flask
    with open(_ENTRY, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'get_prompts']
    assert len(nodes) == 1
    app = flask.Flask('idle_face_listing_test')
    ns = {'app': app, 'request': flask.request, 'jsonify': flask.jsonify, 'g': flask.g, 'os': os,
          'json': _json, 'PROMPTS_DIR': 'unused', 'CENTRAL_DB_URL': central,
          '_merge_prompts_with_cloud': merge}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), _ENTRY, 'exec'), ns)
    return app.test_client()


def _listing(monkeypatch, agents):
    from core import prompt_files
    monkeypatch.setattr(prompt_files, 'local_agent_prompts', lambda d: agents)
    monkeypatch.setattr(prompt_files, 'agent_account', lambda data: 'u1')


def test_the_agent_list_puts_the_local_idle_face_before_centrals(monkeypatch):
    """rv_face2 A4 / I5: /prompts step 3 runs AFTER the cloud merge, so the merged agent's central
    fillers are already there and the node's own clip goes first."""
    from core import port_registry
    agent = {'name': 'A', 'goal': 'g', 'status': 'completed', 'teacher_avatar_id': 7, 'fillers': []}
    _listing(monkeypatch, [('42', agent)])
    central = {'type': 'idle', 'video_link': 'https://central.test/idle.mp4'}

    def merge(prompts, url):
        for p in prompts:
            p['fillers'] = list(p['fillers']) + [central]
    monkeypatch.setattr(port_registry, 'get_advertisable_base_url', lambda: 'http://192.168.0.10:5000')
    seen = []

    def with_idle_face(fillers, prompt_id, avatar_id, phone_base=''):
        seen.append(list(fillers))
        return [{'type': 'idle', 'source': 'local_face', 'page_link': f'/avatar/idle/{prompt_id}.mp4',
                 'video_link': f'{phone_base}/avatar/idle/{prompt_id}.mp4'}] + list(fillers)
    monkeypatch.setattr(idle, 'with_idle_face', with_idle_face)
    resp = _prompts_client(merge, central='https://central.test').get('/prompts?user_id=u1')
    assert resp.status_code == 200, resp.get_data(as_text=True)
    fillers = resp.get_json()[0]['fillers']
    assert seen == [[central]]  # called after the merge
    assert [f.get('source') for f in fillers] == ['local_face', None]
    assert fillers[0]['video_link'] == 'http://192.168.0.10:5000/avatar/idle/42.mp4'


def test_a_face_agent_lists_its_avatars_portrait_until_its_idle_clip_is_made(monkeypatch):
    """Live 1 Dec 02:47 IST: Einstein, made through the page's create form, is a face agent by its
    teacher_avatar_id alone (image_url ''), and its idle clip waits for a quiet machine; the page
    falls back to the agent's portrait (utils/idleFace), found none, and kept showing another face.
    The list gives such an agent its avatar's portrait; an image the agent names stays its own, and
    an avatar that cannot be looked up lists as before."""
    from core import port_registry, teacher_avatar
    agents = [('42', {'name': 'E', 'goal': 'g', 'status': 'completed', 'teacher_avatar_id': 7,
                      'image_url': ''}),
              ('43', {'name': 'O', 'goal': 'g', 'status': 'completed', 'teacher_avatar_id': 7,
                      'image_url': 'https://own.test/o.png'}),
              ('44', {'name': 'U', 'goal': 'g', 'status': 'completed', 'teacher_avatar_id': 9})]
    _listing(monkeypatch, agents)
    monkeypatch.setattr(port_registry, 'get_advertisable_base_url', lambda: '')
    monkeypatch.setattr(idle, 'with_idle_face', lambda fillers, *a, **k: list(fillers))
    portraits = {7: '/uploads/avatars/e.jpg'}
    monkeypatch.setattr(teacher_avatar, 'lookup_avatar',
                        lambda aid, *a, **k: {'image_url': portraits.get(int(aid))})
    resp = _prompts_client(lambda prompts, url: None).get('/prompts?user_id=u1')
    assert resp.status_code == 200, resp.get_data(as_text=True)
    got = {p['prompt_id']: p['image_url'] for p in resp.get_json()}
    assert got == {'42': '/uploads/avatars/e.jpg', '43': 'https://own.test/o.png', '44': ''}


def test_a_linked_phone_gets_each_portrait_as_its_links_cloud_url(monkeypatch):
    """Owner 12-02: the tablet showed the stock face on every agent; "when linked hybrid just like
    desktop, when not linked only central".  A linked phone reads this list over the device link
    (mobile_adapter: GET mailer /getprompt_userid/ -> /prompts; the security middleware marks the
    call g.auth_source 'device') and loads each portrait with its image loader through the same
    link, so a path this node serves is the /uploads/ row's cloud URL (aliases.cloud_url_for), the
    card's image_url and the chat's teacher_image_url both; an http(s) image stays as it is.  The
    page's own call (the test above) keeps its same-origin path."""
    import flask
    from core import port_registry, teacher_avatar
    agents = [('42', {'name': 'E', 'goal': 'g', 'status': 'completed', 'teacher_avatar_id': 7,
                      'image_url': ''}),
              ('43', {'name': 'O', 'goal': 'g', 'status': 'completed', 'teacher_avatar_id': 7,
                      'image_url': 'https://own.test/o.png'}),
              ('44', {'name': 'U', 'goal': 'g', 'status': 'completed', 'teacher_avatar_id': 9}),
              # A desktop-made agent's id (13 digits, like Einstein's 1796072370280): the phone
              # reads prompt_id as a 32-bit int, and this one row failed its whole list
              # (review of 07a6d6307, F1: Gson JsonSyntaxException, no agents shown).
              ('1796072370280', {'name': 'D', 'goal': 'g', 'status': 'completed',
                                 'teacher_avatar_id': 7, 'image_url': ''})]
    _listing(monkeypatch, agents)
    monkeypatch.setattr(port_registry, 'get_advertisable_base_url', lambda: '')
    monkeypatch.setattr(idle, 'with_idle_face', lambda fillers, *a, **k: list(fillers))
    portraits = {7: '/uploads/avatars/e.jpg'}
    monkeypatch.setattr(teacher_avatar, 'lookup_avatar',
                        lambda aid, *a, **k: {'image_url': portraits.get(int(aid))})

    def merge(prompts, url):   # central's copy of 42 and 44 carries the stock chat face
        for p in prompts:
            if p['prompt_id'] in ('42', '44'):
                p['teacher_image_url'] = 'https://central.test/stock.png'
    client = _prompts_client(merge, central='https://central.test')
    client.application.before_request(lambda: setattr(flask.g, 'auth_source', 'device'))
    resp = client.get('/prompts?user_id=u1')
    assert resp.status_code == 200, resp.get_data(as_text=True)
    got = {p['prompt_id']: (p['image_url'], p.get('teacher_image_url')) for p in resp.get_json()}
    cloud = 'https://azurekong.hertzai.com/uploads/avatars/e.jpg'
    assert got == {'42': (cloud, cloud),
                   '43': ('https://own.test/o.png', 'https://own.test/o.png'),
                   '44': ('', 'https://central.test/stock.png')}   # no 1796072370280
    for row in resp.get_json():   # every id the phone gets fits its 32-bit int
        assert 0 < int(row['prompt_id']) <= 2147483647
    page = _prompts_client(merge, central='https://central.test').get('/prompts?user_id=u1')
    assert '1796072370280' in [p['prompt_id'] for p in page.get_json()]   # the page lists it


def test_a_linked_phone_keeps_centrals_list_with_the_desktops_agents(monkeypatch):
    """Owner 12-02 "when linked hybrid just like desktop, when not linked only central", and again
    on the review's F2: "why not hybrid as per my instruction".  Not linked, the phone reads
    central's getprompt_userid: the account's agents and every other account's public one, each
    with its avatar's face and idle videos.  Linked, it got /prompts, whose central leg was
    getprompt_onlyuserid (own rows, no face, no videos): measured for one account, 43 rows where
    central gives 63, all 33 public agents gone (review rv_07a6 F2).  A device caller's central leg
    is the list the phone reads unlinked, through the one merge (the node's copy first, central's
    face and videos grafted onto it).  Owner 12-02 again: "always local + central if internet
    available and only local agents if without internet": the page's call reads the same list,
    and with no internet every caller gets the node's agents only."""
    import copy
    import flask
    from core import port_registry
    # The node's copy of a central-made agent holds no image (the sync writer stores none) and
    # central's record holds its picture, so central's face and idle videos are its own
    # (test_central_face_goes_only_onto_a_copy_showing_it).
    _listing(monkeypatch, [('42', {'name': 'Local', 'goal': 'g', 'status': 'completed'})])
    monkeypatch.setattr(port_registry, 'get_advertisable_base_url', lambda: '')
    media = {'image_url': 'https://central.test/agent.png',
             'teacher_image_url': 'https://central.test/face.png',
             'fillers': [{'type': 'idle', 'video_link': 'https://central.test/idle.mp4'}]}
    lists = {   # as measured on central: the own-rows list carries no face and no videos
        'getprompt_onlyuserid': [{'prompt_id': 42, 'user_id': 'u1'}, {'prompt_id': 50, 'user_id': 'u1'}],
        'getprompt_userid': [dict(prompt_id=42, user_id='u1', **media),
                             dict(prompt_id=50, user_id='u1', **media),
                             dict(prompt_id=60, user_id='u2', **media)]}   # another's public agent
    asked = []

    class _Reply:
        status_code = 200

        def __init__(self, rows):
            self._rows = rows

        def json(self):
            return self._rows

    def pooled_get(url, timeout=None):
        asked.append(url)
        return _Reply(copy.deepcopy(lists[url.split('/')[-2]]))

    ns = _shipping_merge(pooled_get)
    merge = ns['_merge_prompts_with_cloud']

    phone = _prompts_client(merge, central='https://central.test')
    phone.application.before_request(lambda: setattr(flask.g, 'auth_source', 'device'))
    rows = {str(p['prompt_id']): p for p in phone.get('/prompts?user_id=u1').get_json()}
    assert sorted(rows) == ['42', '50', '60']
    assert rows['42']['source'] == 'local'   # the node's copy, not central's
    for pid in ('42', '50', '60'):           # each with central's face and idle videos
        assert rows[pid]['teacher_image_url'] == media['teacher_image_url'], pid
        assert rows[pid]['fillers'] == media['fillers'], pid

    # The desktop page lists the same: owner 12-02 (via avatar-lowvram) "always local + central
    # if internet available and only local agents if without internet".
    page = _prompts_client(merge, central='https://central.test')
    page_rows = {str(p['prompt_id']): p for p in page.get('/prompts?user_id=u1').get_json()}
    assert sorted(page_rows) == ['42', '50', '60']
    assert page_rows['42']['source'] == 'local' and page_rows['60']['source'] == 'cloud'
    # Both reads list the union, from central's account list (a read inside the memory time asks
    # central no more: #343 item 4, rv_i4d F5 pins the lists, not the count).
    assert set(asked) == {'https://central.test/getprompt_userid/?user_id=u1'}

    def no_internet(url, timeout=None):
        raise ConnectionError('central unreachable')
    # A process that has never had central's answer (its memory is its own): the node's agents only.
    offline_merge = _shipping_merge(no_internet)['_merge_prompts_with_cloud']
    offline = _prompts_client(offline_merge, central='https://central.test')
    assert [str(p['prompt_id']) for p in offline.get('/prompts?user_id=u1').get_json()] == ['42']


_MERGE_DEFS = ('_merge_prompts_with_cloud', '_central_prompt_list')
_MERGE_NAMES = ('_CLOUD_MEDIA_FIELDS', '_CENTRAL_LIST_TTL_S')


def _shipping_merge(pooled_get, budget_s=None):
    """_merge_prompts_with_cloud as it ships, with central's list reader and its memory
    (#343 item 4), lifted by AST (the entry module cannot be imported here), with ``pooled_get``
    standing in for the network.  Each lift is a new process's memory.  ``budget_s`` stands in for
    the listing budget (core.teacher_avatar.LISTING_BUDGET_S)."""
    import ast
    import logging
    from core.subprocess_safe import call_bounded
    from core.teacher_avatar import LISTING_BUDGET_S
    from core.ttl_cache import ttl_cached
    with open(_ENTRY, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    body = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in _MERGE_DEFS)
            or (isinstance(n, ast.Assign)
                and any(getattr(t, 'id', '') in _MERGE_NAMES for t in n.targets))]
    assert any(isinstance(n, ast.FunctionDef) and n.name == '_merge_prompts_with_cloud' for n in body)
    ns = {'pooled_get': pooled_get, 'logging': logging, 'call_bounded': call_bounded,
          'ttl_cached': ttl_cached,
          'LISTING_BUDGET_S': LISTING_BUDGET_S if budget_s is None else budget_s}
    exec(compile(ast.Module(body=body, type_ignores=[]), _ENTRY, 'exec'), ns)
    return ns


def test_local_agents_never_wait_on_a_slow_central():
    """Owner 21 Dec on #343: "but local list": every list read waited on central's list (no saved
    copy; pooled_get's 5 s timeout and two retries, ~16 s on a hung central, review rv_i4d Q1), so
    the node's own agents waited with it.  The read waits at most the listing budget
    (core.subprocess_safe.call_bounded) and lists the node's agents; the late answer is kept, and
    the next read lists the union without asking central again.  Central is held on an Event
    (20 s, the read timeout's stand-in) and let go in a finally (review rv_i4c B)."""
    import threading
    import time
    asked = []
    release = threading.Event()

    class _Reply:
        status_code = 200

        def json(self):
            return [{'prompt_id': 60, 'name': 'Central only'}]

    def slow_central(url, timeout=None):
        asked.append(url)
        release.wait(20)
        return _Reply()

    merge = _shipping_merge(slow_central, budget_s=0.2)['_merge_prompts_with_cloud']
    try:
        started = time.monotonic()
        first = merge([{'prompt_id': '42', 'source': 'local'}],
                      'https://central.test/getprompt_userid/?user_id=u1')
        took = time.monotonic() - started
    finally:
        release.set()
    # The budget plus a loaded box's slack (test_one_bounded_wait.SLACK_S), never the 20 s.
    assert took < 5.0, f'the node\'s agents waited {took:.2f} s on central'
    assert [str(p['prompt_id']) for p in first] == ['42']
    # The reader's memory is written on the worker as the answer returns: wait for the worker.
    for worker in [t for t in threading.enumerate() if t.name == 'hart-central-prompts']:
        worker.join(5)
        assert not worker.is_alive(), 'central answered behind the list'
    second = merge([{'prompt_id': '42', 'source': 'local'}], 'https://central.test/getprompt_userid/?user_id=u1')
    assert sorted(str(p['prompt_id']) for p in second) == ['42', '60']
    assert [p['source'] for p in second if str(p['prompt_id']) == '60'] == ['cloud']
    assert len(asked) == 1, 'the late answer is used, not asked for again'


def test_a_refused_central_list_is_not_kept():
    """A central that refuses (non-200) or answers with no list is not remembered: the next read
    asks again and lists central's agents once central answers (rv_i4d F2, rv_i4c C)."""
    replies = [(503, None), (200, {'error': 'x'}), (200, [{'prompt_id': 60}])]
    asked = []

    class _Reply:
        def __init__(self, status, rows):
            self.status_code, self._rows = status, rows

        def json(self):
            return self._rows

    def central(url, timeout=None):
        asked.append(url)
        return _Reply(*replies[min(len(asked), len(replies)) - 1])

    merge = _shipping_merge(central)['_merge_prompts_with_cloud']
    url = 'https://central.test/getprompt_userid/?user_id=u1'
    assert [str(p['prompt_id']) for p in merge([{'prompt_id': '42'}], url)] == ['42']
    assert [str(p['prompt_id']) for p in merge([{'prompt_id': '42'}], url)] == ['42']
    assert sorted(str(p['prompt_id']) for p in merge([{'prompt_id': '42'}], url)) == ['42', '60']
    assert len(asked) == 3


def test_a_read_never_writes_into_the_kept_central_list():
    """Each central row is copied before it is stamped (rv_i4d F2; core.teacher_avatar hands out
    dict(answer)): the kept list stays central's answer as it came."""
    kept = [{'prompt_id': 60, 'name': 'Central only'}]

    class _Reply:
        status_code = 200

        def json(self):
            return kept

    merge = _shipping_merge(lambda url, timeout=None: _Reply())['_merge_prompts_with_cloud']
    rows = merge([], 'https://central.test/getprompt_userid/?user_id=u1')
    assert rows[0]['source'] == 'cloud'
    assert 'source' not in kept[0] and 'has_recipe' not in kept[0]


def test_central_face_goes_only_onto_a_copy_showing_it():
    """Owner 12-02 and again 12-03: "it shows same image for all agents".  Measured 3 Dec on
    build 421aff1a9, /prompts for one account: all 12 agents made on this desktop that name their
    own avatar (Rumi 368: avatar 1000000051, her portrait under /uploads/avatars) carried central's
    stock teacher_image_url and its stock idle clip, and 14 made here with no face at all carried
    the same; the merge grafted every field the node's copy lacked, and central's copy of an agent
    made here is central's default face (avatar 1802) with no picture of its own.  Central's face
    goes onto the node's copy only when central's record holds a picture of its own and the copy
    shows no other: never onto one naming its own avatar (its face is that avatar's, get_prompts
    step 3).  13, 54, 82 (made on central) hold no image in the node's records, 0 of 1316 do
    (review rv_52f3, F1), and central's records hold their real face and clips.  avatar-lowvram
    12-03: an agent made here shows its own avatar's media or none."""
    import copy
    stock = {'teacher_avatar_id': 1802, 'image_url': '',
             'teacher_image_url': 'https://central.test/stock.png',
             'fillers': [{'type': 'idle', 'video_link': 'https://central.test/stock_idle.mp4'}],
             'video_text': 'stock'}
    own = {'teacher_avatar_id': 2141, 'image_url': 'https://central.test/agent13.png',
           'teacher_image_url': 'https://central.test/face13.png',
           'fillers': [{'type': 'idle', 'video_link': 'https://central.test/idle13.mp4'}],
           'video_text': 'hello'}
    central = [dict(prompt_id=368, **stock), dict(prompt_id=350, **stock),
               dict(prompt_id=13, **own), dict(prompt_id=99, **own)]

    class _Reply:
        status_code = 200

        def json(self):
            return copy.deepcopy(central)
    merge = _shipping_merge(lambda url, timeout=None: _Reply())['_merge_prompts_with_cloud']
    node = [{'prompt_id': '368', 'teacher_avatar_id': 1000000051, 'image_url': '', 'fillers': []},
            {'prompt_id': '350', 'image_url': '', 'fillers': []},
            {'prompt_id': '13', 'image_url': '', 'fillers': []},   # as the sync writer stores it
            {'prompt_id': '99', 'image_url': '/uploads/other.png', 'fillers': []}]
    central.append(dict(prompt_id=77, **own))   # only central lists it
    rows = {str(p['prompt_id']): p for p in merge(node, 'https://central.test/x/')}
    for pid in ('368', '350'):   # its own avatar's face, or none: nothing of central's
        assert not rows[pid].get('teacher_image_url'), pid
        assert rows[pid]['fillers'] == [] and not rows[pid]['image_url'], pid
        assert not rows[pid].get('video_text'), pid
    assert rows['13']['image_url'] == own['image_url']   # central's own picture, face and clips
    assert rows['13']['teacher_image_url'] == own['teacher_image_url']
    assert rows['13']['fillers'] == own['fillers'] and rows['13']['video_text'] == 'hello'
    # A copy showing another picture keeps its own and takes nothing of central's.
    assert rows['99']['image_url'] == '/uploads/other.png' and rows['99']['fillers'] == []
    assert not rows['99'].get('teacher_image_url')
    assert rows['77']['source'] == 'cloud'   # a row only central lists is listed as before


def test_the_list_never_waits_long_for_a_portrait(monkeypatch):
    """Review rv_36c0 F1 on 3628e3fcb: the portraits were looked up in the request, one after
    another, and an avatar central does not answer cost up to 3 s + 15 s each, again every minute.
    The list waits at most teacher_avatar.LISTING_BUDGET_S for all of them together; a portrait
    not back by then is left out of this listing (the lookup finishes and is cached)."""
    import threading
    import time as _time
    from core import port_registry, teacher_avatar
    agents = [('42', {'name': 'E', 'goal': 'g', 'status': 'completed', 'teacher_avatar_id': 7,
                      'image_url': ''}),
              ('45', {'name': 'F', 'goal': 'g', 'status': 'completed', 'teacher_avatar_id': 8,
                      'image_url': ''})]
    _listing(monkeypatch, agents)
    monkeypatch.setattr(port_registry, 'get_advertisable_base_url', lambda: '')
    monkeypatch.setattr(idle, 'with_idle_face', lambda fillers, *a, **k: list(fillers))
    monkeypatch.setattr(teacher_avatar, 'LISTING_BUDGET_S', 0.3)
    central_answers = threading.Event()

    def lookup(aid, *a, **k):
        if int(aid) == 8:
            central_answers.wait(20)          # unreachable central: the read timeout
        return {'image_url': f'/uploads/avatars/{int(aid)}.jpg'}

    monkeypatch.setattr(teacher_avatar, 'lookup_avatar', lookup)
    try:
        started = _time.monotonic()
        resp = _prompts_client(lambda prompts, url: None).get('/prompts?user_id=u1')
        took = _time.monotonic() - started
    finally:
        central_answers.set()
    assert resp.status_code == 200, resp.get_data(as_text=True)
    got = {p['prompt_id']: p['image_url'] for p in resp.get_json()}
    assert got == {'42': '/uploads/avatars/7.jpg', '45': ''}
    # The request's own cost (a cold test client: ~3 s here) plus the budget, never the 20 s
    # the hung lookup would take.
    assert took < 10.0, took


def test_a_list_with_no_face_agent_never_asks_for_the_lan_address(monkeypatch):
    """rv_face2 A: the LAN address is a socket call; a listing with no face agent makes none."""
    from core import port_registry
    _listing(monkeypatch, [('43', {'name': 'V', 'goal': 'g', 'status': 'completed'})])
    monkeypatch.setattr(port_registry, 'get_advertisable_base_url',
                        lambda: pytest.fail('no face agent listed: no LAN lookup'))
    monkeypatch.setattr(idle, 'with_idle_face', lambda *a, **k: pytest.fail('no face: no idle face'))
    resp = _prompts_client(lambda prompts, url: None).get('/prompts?user_id=u1')
    assert resp.status_code == 200 and resp.get_json()[0]['prompt_id'] == '43'


def test_a_face_agent_without_a_clip_asks_for_one_and_lists_as_before(out, monkeypatch):
    asked = []
    monkeypatch.setattr(idle, 'want_clip', asked.append)
    assert idle.with_idle_face([], 42, 7) == []
    assert asked == [7]


def test_a_kept_clip_is_still_checked_against_the_current_portrait(out, monkeypatch):
    """rv_face2 A2: a portrait change must get a new clip, so the listing always asks the worker."""
    asked = []
    monkeypatch.setattr(idle, 'want_clip', asked.append)
    (out / 'idle_7_5.mp4').write_bytes(b'old portrait')
    idle.with_idle_face([], 42, 7)
    assert asked == [7]


def test_a_voice_agent_gets_no_idle_face_and_asks_nothing(out, monkeypatch):
    monkeypatch.setattr(idle, 'want_clip', lambda a: pytest.fail('no clip for an agent with no face'))
    assert idle.with_idle_face([{'type': 'idle', 'video_link': 'x'}], 42, None) == [
        {'type': 'idle', 'video_link': 'x'}]
    assert idle.with_idle_face(None, 42, 0) == []


def test_the_listing_never_breaks_on_it(monkeypatch):
    monkeypatch.setattr(idle, 'want_clip', lambda a: None)
    monkeypatch.setattr(idle, 'stored_clip', lambda a: (_ for _ in ()).throw(OSError('disk')))
    assert idle.with_idle_face([{'type': 'intro'}], 42, 7) == [{'type': 'intro'}]


# ── hartos-17's ruling (snapshot9): a quiet period, no live face, back off ─────────────────

def _signals(monkeypatch, turn=False, since=None, live=False, person=False):
    monkeypatch.setattr(idle, '_turn_in_flight', lambda: turn)
    monkeypatch.setattr(idle, '_person_at_the_machine', lambda: person)
    monkeypatch.setattr(idle, '_seconds_since_user_chat', lambda: since)
    monkeypatch.setattr(af, 'live_face_open', lambda: live)


def test_a_person_at_the_computer_holds_the_clip(monkeypatch):
    """Build #8, 28 Nov 19:58: a clip rendered while the owner was at Nunba; live audio stuttered."""
    _signals(monkeypatch, since=None, person=True)
    assert idle._quiet_enough() is False
    _signals(monkeypatch, since=None, person=False)
    assert idle._quiet_enough() is True


def test_presence_is_the_yield_gates_one_definition_on_a_thread_with_no_turn(monkeypatch):
    """The idle worker runs on no request id, where background_work_must_yield always answers
    False; the presence read must still see the person through person_using_the_machine."""
    dispatch = importlib.import_module('integrations.agent_engine.dispatch')
    from hartos.threadlocal import thread_local_data
    monkeypatch.setattr(thread_local_data, 'get_request_id', lambda: None)
    monkeypatch.setattr('core.foreground.foreground_active', lambda: False)

    class _Governor:
        def __init__(self, present):
            self.present = present

        def user_present(self):
            return self.present

    monkeypatch.setattr('core.resource_governor.get_governor', lambda: _Governor(True))
    assert dispatch.background_work_must_yield() is False  # why the gate itself is not asked
    assert idle._person_at_the_machine() is True
    monkeypatch.setattr('core.resource_governor.get_governor', lambda: _Governor(False))
    assert idle._person_at_the_machine() is False
    monkeypatch.setattr(dispatch, 'person_using_the_machine',
                        lambda: (_ for _ in ()).throw(RuntimeError('no gate')))
    assert idle._person_at_the_machine() is True  # the check itself broken: no clip, as the chat read does


def test_a_chat_that_just_ended_holds_the_clip_for_the_quiet_period(monkeypatch):
    """The /chat turn signal ends with the handler; the reply's voice and face are made after it."""
    _signals(monkeypatch, since=idle.IDLE_QUIET_S - 1)
    assert idle._quiet_enough() is False
    _signals(monkeypatch, since=idle.IDLE_QUIET_S + 1)
    assert idle._quiet_enough() is True
    _signals(monkeypatch, since=None)  # no chat within the yield gate's cooldown at all
    assert idle._quiet_enough() is True


def test_a_reply_face_being_made_or_a_turn_holds_the_clip(monkeypatch):
    _signals(monkeypatch, since=None, live=True)
    assert idle._quiet_enough() is False
    _signals(monkeypatch, since=None, turn=True)
    assert idle._quiet_enough() is False


def test_the_last_chat_comes_from_the_yield_gates_own_stamps_and_fails_closed(monkeypatch):
    dispatch = importlib.import_module('integrations.agent_engine.dispatch')
    import time as _t
    monkeypatch.setattr(dispatch, '_last_user_chat_at', _t.time() - 30)
    assert 29 <= idle._seconds_since_user_chat() <= 31
    monkeypatch.setattr(dispatch, '_last_user_chat_at', 0.0)
    monkeypatch.setattr('core.foreground.marker_age_s', lambda name, max_age, require_live=True: 12.0)
    assert idle._seconds_since_user_chat() == 12.0  # another process served the chat
    monkeypatch.setattr(dispatch, 'seconds_since_user_chat',
                        lambda: (_ for _ in ()).throw(RuntimeError('no gate')))
    assert idle._seconds_since_user_chat() == 0.0  # unreadable: just chatted, no clip


def test_each_interruption_doubles_the_wait_to_a_cap_and_a_completed_clip_resets_it(
        out, portrait, monkeypatch):
    calls = []

    def make(aid, port):
        calls.append(aid)
        if len(calls) <= 3:
            idle._job['interrupted'] = True
            return None
        return out / 'idle_7_1.mp4'
    _worker_with(monkeypatch, out, portrait, here=[], make=make)
    assert calls == [7, 7, 7, 7]
    assert slept == [idle.IDLE_RETRY_S, 2 * idle.IDLE_RETRY_S, 4 * idle.IDLE_RETRY_S]
    assert idle._job['backoff_s'] == 0.0 and idle._wanted == set()


def test_the_back_off_stops_at_its_cap(out, portrait, monkeypatch):
    calls = []

    def make(aid, port):
        calls.append(aid)
        if len(calls) <= 2:
            idle._job['interrupted'] = True
        return None
    idle._job['backoff_s'] = 240.0
    _worker_with(monkeypatch, out, portrait, here=[], make=make)
    assert slept == [idle.IDLE_BACKOFF_MAX_S, idle.IDLE_BACKOFF_MAX_S]
    assert idle._job['backoff_s'] == idle.IDLE_BACKOFF_MAX_S  # a failure, not a completion: kept


class _Health:
    def __init__(self, running):
        self._running = running

    def json(self):
        return {'ok': True, 'ready': True, 'running': self._running}


def _sidecar_health(monkeypatch, running=False, port=4321, down=False):
    monkeypatch.setattr(af, 'sidecar_port', lambda: port)

    def get(url, timeout=None):
        assert url == f'http://127.0.0.1:{port}/health' and timeout == 2
        if down:
            raise ConnectionError('sidecar down')
        return _Health(running)
    monkeypatch.setattr('core.http_pool.pooled_get', get)


def test_a_face_is_being_made_by_the_sidecars_own_answer(out, monkeypatch):
    """hartos-17: GET /health 'running' (one stream at a time), not a guessed window."""
    monkeypatch.setattr(af, '_owners', af.OrderedDict())
    _sidecar_health(monkeypatch, running=True)
    assert af.live_face_open() is True
    _sidecar_health(monkeypatch, running=False)
    assert af.live_face_open() is False


def test_a_reply_face_opened_but_not_yet_read_counts_for_a_few_seconds(out, monkeypatch):
    """The sidecar generates only for a reader: a just-opened reply reads running=False."""
    monkeypatch.setattr(af, '_owners', af.OrderedDict())
    _sidecar_health(monkeypatch, running=False)
    af._remember_owner('abcdef012345', 42, 'req-1')
    assert af.live_face_open() is True
    (out / 'abcdef012345.mp4').write_bytes(b'face')  # finished
    assert af.live_face_open() is False


def test_a_stopped_face_does_not_hold_idle_clips_back_for_an_hour(out, monkeypatch):
    """rv_face2's probe: a barge-in DELETE, an audio-mode page that never played it, or nobody
    watching leaves an unaudited .owner with no face; the audit keeps it an hour, "now" does not."""
    monkeypatch.setattr(af, '_owners', af.OrderedDict())
    _sidecar_health(monkeypatch, running=False)
    af._remember_owner('abcdef012345', 42, 'req-1')
    rec = json.loads((out / 'abcdef012345.owner').read_text(encoding='utf-8'))
    rec['started_at'] -= af.FACE_START_GRACE_S + 60
    (out / 'abcdef012345.owner').write_text(json.dumps(rec), encoding='utf-8')
    assert af.live_face_open() is False


def test_a_sidecar_that_is_down_or_silent_is_making_no_face(out, monkeypatch):
    monkeypatch.setattr(af, '_owners', af.OrderedDict())
    af._remember_owner('abcdef012345', 42, 'req-1')  # even with a fresh record
    _sidecar_health(monkeypatch, port=None)
    assert af.live_face_open() is False
    _sidecar_health(monkeypatch, down=True)
    assert af.live_face_open() is False


def test_the_gate_registration_is_read_through_its_public_accessor(monkeypatch):
    from core import foreground
    monkeypatch.setattr(foreground, '_yield_gate', None)
    assert foreground.yield_gate_registered() is False
    monkeypatch.setattr(foreground, '_yield_gate', lambda: False)
    assert foreground.yield_gate_registered() is True


# An idle clip holds the face model in use while it is made (#170) --------------------------------

class _Lifecycle:
    """The lifecycle manager an idle clip reaches: its in-use hold, recorded."""

    def __init__(self, events):
        self.events = events

    @contextlib.contextmanager
    def inference_guard(self, tool, counts_as_use=True):
        self.events.append(('held', tool, counts_as_use))
        try:
            yield
        finally:
            self.events.append(('let go', tool))


def _lifecycle(monkeypatch, events):
    from integrations.service_tools import model_lifecycle
    monkeypatch.setattr(model_lifecycle, 'get_model_lifecycle_manager', lambda: _Lifecycle(events))


def _recorded_read(monkeypatch, out, events, complete=True, sid='abcdef012345'):
    """The sidecar of _sidecar, with each read of its stream recorded among the hold's events."""
    _sidecar(monkeypatch, out, complete, sid)

    class _Read(_Stream):
        def iter_content(self, n):
            events.append(('read', None))
            yield from super().iter_content(n)
    import requests
    monkeypatch.setattr(requests, 'get', lambda url, **k: _Read(out, sid, complete))


def test_an_idle_clip_holds_the_face_model_while_it_is_made(out, portrait, monkeypatch):
    """Live 6 Dec 23:24:39 (#170): a reply had last used the face model at 23:14, so at its 600 s
    idle timeout the sweep unloaded it in the middle of avatar 1000000065's idle clip
    ('ChunkedEncodingError ... forcibly closed'), and the clips still waiting, a new agent's among
    them, were not made.  A clip being made holds the lifecycle's in-use count, as a reply's face
    does (avatarforcing_tool._hold_while_streaming), and lets it go once the clip is kept.  The hold
    is not a use (counts_as_use=False): idle work never keeps the model loaded for itself (the
    module's rule from review hartos-17; review of #170)."""
    events = []
    _lifecycle(monkeypatch, events)
    _recorded_read(monkeypatch, out, events)
    assert idle.make_clip(7, 4321) is not None
    assert events == [('held', 'avatarforcing', False), ('read', None), ('let go', 'avatarforcing')]


def test_an_unfinished_clip_lets_the_hold_go(out, portrait, monkeypatch):
    events = []
    _lifecycle(monkeypatch, events)
    _recorded_read(monkeypatch, out, events, complete=False)
    assert idle.make_clip(7, 4321) is None
    assert events == [('held', 'avatarforcing', False), ('read', None), ('let go', 'avatarforcing')]


def test_a_warm_session_takes_no_hold(out, portrait, monkeypatch):
    """A warm session is not kept loaded on its account (warm_session): no hold is taken for it."""
    events = []
    _lifecycle(monkeypatch, events)
    _recorded_read(monkeypatch, out, events)
    _warm_ready(monkeypatch)
    assert idle.warm_session(7, 4321) is True
    assert events == [('read', None)]


def _unreadable(*_a, **_k):
    raise RuntimeError('the state could not be read')


def _one_warning_with_traceback(warning, words):
    said = [c for c in warning.call_args_list
            if words in str(c.args[0] if c.args else '').lower()]
    assert len(said) == 1, warning.call_args_list
    assert said[0].kwargs.get('exc_info') is True, said[0]


@pytest.fixture
def warning(monkeypatch):
    """The module logger's warning, recorded."""
    w = Mock()
    monkeypatch.setattr(idle.logger, 'warning', w)
    return w


def test_a_lifecycle_out_of_reach_makes_the_clip_without_the_hold_and_says_so(out, portrait,
                                                                               monkeypatch, warning):
    from integrations.service_tools import model_lifecycle
    monkeypatch.setattr(model_lifecycle, 'get_model_lifecycle_manager', _unreadable)
    _sidecar(monkeypatch, out)
    assert idle.make_clip(7, 4321) is not None
    _one_warning_with_traceback(warning, 'in-use hold')


# An idle read that fails says why (hartos-c9's 12-06 10:38Z note; owner 07-15: no exception is
# gulped silently).  Each fallback stays; the failure leaves one warning with its traceback. -------

def test_a_turn_that_cannot_be_read_is_taken_as_served_and_says_so(warning, monkeypatch):
    from core import foreground
    monkeypatch.setattr(foreground, 'yield_gate_registered', _unreadable)
    assert idle._turn_in_flight() is True
    _one_warning_with_traceback(warning, 'turn is being served')


def test_a_last_chat_that_cannot_be_read_is_taken_as_just_now_and_says_so(warning, monkeypatch):
    from integrations.agent_engine import dispatch
    monkeypatch.setattr(dispatch, 'seconds_since_user_chat', _unreadable)
    assert idle._seconds_since_user_chat() == 0.0
    _one_warning_with_traceback(warning, 'last chatted')


def test_a_person_who_cannot_be_read_is_taken_as_there_and_says_so(warning, monkeypatch):
    from integrations.agent_engine import dispatch
    monkeypatch.setattr(dispatch, 'person_using_the_machine', _unreadable)
    assert idle._person_at_the_machine() is True
    _one_warning_with_traceback(warning, 'person is at the computer')


def test_a_reply_face_that_cannot_be_read_holds_the_idle_clip_and_says_so(warning, monkeypatch):
    monkeypatch.setattr(idle, '_turn_in_flight', lambda: False)
    monkeypatch.setattr(idle, '_person_at_the_machine', lambda: False)
    monkeypatch.setattr(idle, '_seconds_since_user_chat', lambda: None)
    monkeypatch.setattr(af, 'live_face_open', _unreadable)
    assert idle._quiet_enough() is False
    _one_warning_with_traceback(warning, "reply's face is being made")


def test_a_reply_face_that_cannot_be_read_skips_the_warm_and_says_so(warning, out, portrait,
                                                                     monkeypatch):
    monkeypatch.setattr('core.http_pool.pooled_post_once',
                        lambda *a, **k: pytest.fail('no warm session when the face cannot be read'))
    monkeypatch.setattr(idle, '_turn_in_flight', lambda: False)
    monkeypatch.setattr(af, 'live_face_open', _unreadable)
    assert idle.warm_session(7, 4321) is False
    _one_warning_with_traceback(warning, "reply's face is open")
