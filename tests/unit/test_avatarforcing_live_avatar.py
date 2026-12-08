"""The live talking-avatar stream rides the reply's TTS bundle (avatarforcing_tool).

add_live_avatar is the one place both TTS publishers (hart_intelligence_entry's
_tts_synthesize_and_publish and Nunba's _fire_nunba_tts) give a reply a face.
These pin what a client receives and what it costs the reply: the stream only on
a video turn of an avatar with a portrait while the model runs, the audio always
kept, the phone's URL absolute, never more than SESSION_BUDGET_S added to the
audio publish, the model set up in the background only where it can run (a GPU
with room) and never in a storm, and the lifecycle's crash count untouched until
a session was really made.
"""
import json
import threading
import time
from concurrent.futures import Future
from pathlib import Path

import pytest

from integrations.service_tools import avatarforcing_tool as af
from integrations.service_tools import runtime_manager as rm


class _Resp:
    def __init__(self, code, body):
        self.status_code, self._body = code, body

    def json(self):
        return self._body


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    monkeypatch.setattr(af, '_portraits', {})
    monkeypatch.setattr(af, '_setup', {'started_at': 0.0, 'failed': False, 'future': None})
    monkeypatch.setattr(af, '_owners', af.OrderedDict())
    monkeypatch.setattr(af, '_backoff', {'until': 0.0})
    accessed = []
    import integrations.service_tools.model_lifecycle as ml
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager',
                        lambda: type('M', (), {'notify_access': lambda self, t: accessed.append(t)})())
    return accessed


@pytest.fixture
def bundle():
    return {
        'text': ['hello'], 'generated_audio_url': '/tts/audio/a.wav',
        'request_id': 'r1', 'action': 'TTS',
        'video_link': {'aud_url': 'http://192.168.0.5:5000/tts/audio/a.wav',
                       'request_id': 'r1', 'action': 'TTS', 'is_cartoon': True,
                       'priority': 0},
    }


@pytest.fixture
def audio(tmp_path):
    a = tmp_path / 'a.wav'
    a.write_bytes(b'wav')
    return str(a)


@pytest.fixture
def running(monkeypatch, tmp_path):
    """The model is running on port 4321 and avatar 7 has a portrait."""
    face = tmp_path / 'face.png'
    face.write_bytes(b'png')
    posts = []
    monkeypatch.setattr(rm.runtime_tool_manager, 'tool_enabled', lambda t: True)
    monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_port', lambda t: 4321)
    monkeypatch.setattr(af, '_can_run_here', lambda rtm: True)
    lookups = []
    monkeypatch.setattr('core.teacher_avatar.image_reference',
                        lambda a: lookups.append(a) or (str(face) if a == 7 else None))

    def post(url, timeout=None, json=None):
        posts.append((url, timeout, json))
        return _Resp(200, {'sid': 'abcdef012345', 'stream': '/live.mp4?sid=abcdef012345',
                           'frames': 243, 'fps': 25})
    monkeypatch.setattr('core.http_pool.pooled_post_once', post)
    return type('Running', (), {'posts': posts, 'lookups': lookups, 'face': face})


def test_video_turn_gets_the_stream_and_keeps_the_audio(bundle, running, audio, clean_state):
    assert af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video',
                              phone_base='http://192.168.0.5:5000/')
    assert bundle['generated_video_url'] == '/avatar/live/abcdef012345.mp4'
    assert bundle['video_seconds'] == 9.72  # 243 frames at 25 fps, the sidecar's own rate
    link = bundle['video_link']
    assert link['video'] == 'http://192.168.0.5:5000/avatar/live/abcdef012345.mp4'
    assert link['stream'] == 'live'
    # today's Android app plays `video` only when is_cartoon is False, with no device token:
    # the flag stays, so it keeps playing the voice over the idle avatar
    assert link['is_cartoon'] is True
    assert link['aud_url'] == 'http://192.168.0.5:5000/tts/audio/a.wav'
    assert bundle['generated_audio_url'] == '/tts/audio/a.wav'
    url, timeout, body = running.posts[0]
    assert url == 'http://127.0.0.1:4321/session'
    assert timeout <= af.SESSION_BUDGET_S
    assert body['audio_url'] == Path(audio).resolve().as_uri()   # the sidecar reads it itself
    assert body['image_url'] == Path(running.face).resolve().as_uri()
    assert clean_state == ['avatarforcing']  # a real session keeps the model from the idle sweep
    json.dumps(bundle)  # still publishable


def test_page_base_makes_the_page_url_absolute(bundle, running, audio):
    af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video',
                       phone_base='https://node.example', page_base='https://node.example')
    assert bundle['generated_video_url'] == 'https://node.example/avatar/live/abcdef012345.mp4'


@pytest.mark.parametrize('mode', ['audio', 'text', None, 'VIDEO'])
def test_only_a_video_turn_is_seen(bundle, running, audio, mode):
    before = json.dumps(bundle, sort_keys=True)
    assert not af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode=mode)
    assert json.dumps(bundle, sort_keys=True) == before
    assert running.posts == [] and running.lookups == []  # nothing looked up or started


def test_no_avatar_or_no_portrait_is_heard_only(bundle, running, audio):
    assert not af.add_live_avatar(bundle, audio_path=audio, avatar_id=None, media_mode='video')
    assert not af.add_live_avatar(bundle, audio_path=audio, avatar_id=8, media_mode='video')
    assert 'generated_video_url' not in bundle
    assert running.posts == []


def test_the_portrait_is_looked_up_once_per_conversation(bundle, running, audio):
    for _ in range(3):
        af.add_live_avatar(dict(bundle), audio_path=audio, avatar_id=7, media_mode='video')
    assert running.lookups == [7]


def test_model_still_loading_is_heard_and_marks_nothing(bundle, running, audio, monkeypatch, clean_state):
    monkeypatch.setattr('core.http_pool.pooled_post_once',
                        lambda *a, **k: _Resp(503, {'error': 'loading'}))
    assert not af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video')
    assert bundle['video_link']['is_cartoon'] is True
    assert clean_state == []  # the lifecycle's crash count is not reset by a failed session


def test_sidecar_failure_never_breaks_the_reply(bundle, running, audio, monkeypatch):
    def boom(*a, **k):
        raise ConnectionError('refused')
    monkeypatch.setattr('core.http_pool.pooled_post_once', boom)
    assert not af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video')
    assert 'video' not in bundle['video_link']


def test_a_slow_face_never_holds_the_audio_past_the_budget(bundle, running, audio, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(af, 'SESSION_BUDGET_S', 0.3)
    monkeypatch.setattr('core.teacher_avatar.image_reference',
                        lambda a: release.wait(5) and None)  # a portrait download that hangs
    try:
        t = time.monotonic()
        assert not af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video')
        assert time.monotonic() - t < 1.0
        assert 'generated_video_url' not in bundle
    finally:
        release.set()  # the shared worker is free for the next test whatever happened
        # ...once the released lookup has finished: it caches its miss for avatar 7
        # (_portrait), and finishing after this test's end it landed in the NEXT test's fresh
        # _portraits, which then read avatar 7 as having no portrait (CI on 92243eaa4,
        # 2026-12-06 19:01Z: test_bundle_without_a_phone_link_gets_none got False).  The
        # worker is one thread, so a no-op submitted now runs only after the released lookup.
        _drain()


def test_bundle_without_a_phone_link_gets_none(running, audio):
    """Nunba's fallback publisher sends no phone bundle: the page gets the stream, and no
    phone link is made up (one without aud_url would play the app's error video)."""
    payload = {'generated_audio_url': '/tts/audio/a.wav', 'request_id': 'r2', 'action': 'TTS'}
    assert af.add_live_avatar(payload, audio_path=audio, avatar_id=7, media_mode='video',
                              phone_base='http://10.0.0.2:5000')
    assert payload['generated_video_url'] == '/avatar/live/abcdef012345.mp4'
    assert 'video_link' not in payload


class TestAutoSetup:
    @pytest.fixture
    def not_running(self, monkeypatch, tmp_path):
        face = tmp_path / 'face.png'
        face.write_bytes(b'png')
        calls = []
        monkeypatch.setattr(rm.runtime_tool_manager, 'tool_enabled', lambda t: True)
        monkeypatch.setattr(rm.runtime_tool_manager, 'get_tool_port', lambda t: None)
        monkeypatch.setattr('core.teacher_avatar.image_reference', lambda a: str(face) if a == 7 else None)
        monkeypatch.setattr(rm.runtime_tool_manager.vram, 'suggest_offload_mode', lambda t, need=None: 'gpu')
        monkeypatch.setattr(rm.runtime_tool_manager.vram, 'detect_gpu', lambda: {'cuda_available': True})

        def begin_load():  # the orchestrator's load of the face's row (F-D3-1); None: not loaded
            calls.append('avatarforcing')
            f = Future()
            f.set_result(None)
            return f
        monkeypatch.setattr(af, '_begin_load', begin_load)
        return calls

    def test_starts_once_then_waits(self, bundle, audio, not_running, monkeypatch):
        assert not af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video')
        assert not_running == ['avatarforcing']
        for _ in range(3):
            af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video')
        assert not_running == ['avatarforcing']  # no storm
        # a failed one waits the longer window, whatever happened
        monkeypatch.setitem(af._setup, 'started_at', time.time() - af.SETUP_RETRY_S - 1)
        af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video')
        assert not_running == ['avatarforcing']
        monkeypatch.setitem(af._setup, 'started_at', time.time() - af.SETUP_RETRY_AFTER_FAILURE_S - 1)
        af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video')
        assert not_running == ['avatarforcing', 'avatarforcing']

    def test_a_short_gpu_asks_the_orchestrator_to_make_room(self, bundle, audio, not_running,
                                                             monkeypatch):
        """Fold review F-D3-1: no room NOW is not 'cannot run here'; the orchestrator's load
        swaps an idle model out (build #12, 11-29: two video turns heard beside whisper)."""
        monkeypatch.setattr(rm.runtime_tool_manager.vram, 'suggest_offload_mode', lambda t, need=None: 'cpu_only')
        af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video')
        assert not_running == ['avatarforcing']

    def test_never_on_a_mac_whose_metal_the_advisor_calls_gpu(self, bundle, audio, not_running, monkeypatch):
        monkeypatch.setattr(rm.runtime_tool_manager.vram, 'detect_gpu',
                            lambda: {'cuda_available': False, 'metal_available': True})
        lookups = []
        monkeypatch.setattr('core.teacher_avatar.image_reference', lambda a: lookups.append(a))
        af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video')
        assert not_running == []  # the engine is CUDA-only
        assert lookups == []      # and no portrait lookup holds the audio for nothing

    def test_never_for_an_avatar_without_a_portrait(self, bundle, audio, not_running):
        af.add_live_avatar(bundle, audio_path=audio, avatar_id=8, media_mode='video')
        assert not_running == []

    def test_switched_off_model_is_never_set_up(self, bundle, audio, not_running, monkeypatch):
        monkeypatch.setattr(rm.runtime_tool_manager, 'tool_enabled', lambda t: False)
        af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video')
        assert not_running == []


def test_the_sidecar_is_not_offered_to_agents(monkeypatch, caplog):
    """The reply pipeline drives it; an agent tool would hand agents a URL that plays nowhere.
    Known on purpose (no "No tool wrapper" warning), registered as nothing."""
    from integrations.service_tools.registry import service_tool_registry
    registered = []
    monkeypatch.setattr(service_tool_registry, 'register_tool', lambda info: registered.append(info))
    monkeypatch.setattr(service_tool_registry, 'unregister_tool', lambda name: None)
    with caplog.at_level('WARNING'):
        rm.runtime_tool_manager._register_tool_at_port('avatarforcing', 4321)
    assert registered == []
    assert 'No tool wrapper' not in caplog.text


def test_a_talking_avatar_is_not_an_installed_text_to_video_model(monkeypatch):
    """generate_media(video) on a node whose only video_gen model is the talking avatar says
    "offline" (worth installing one), not "installed but busy" (hartos-3a F4's distinction)."""
    from integrations.service_tools import media_agent
    from integrations.service_tools.model_catalog import ModelCatalog

    cat = ModelCatalog.__new__(ModelCatalog)
    rows = [type('E', (), {'downloaded': True, 'capabilities': {'talking_head': True, 'txt2vid': False}})()]
    monkeypatch.setattr(cat, 'list_by_type', lambda t: rows if t == 'video_gen' else [], raising=False)
    monkeypatch.setattr('integrations.service_tools.model_catalog.get_catalog', lambda: cat)
    assert media_agent._node_has_any('video_gen')
    assert not media_agent._node_has_any('video_gen', 'txt2vid')
    assert media_agent._node_has_any('video_gen', 'talking_head')


class TestImageReference:
    """core.teacher_avatar.image_reference: the portrait as a local file."""

    def _avatar(self, monkeypatch, url):
        import core.teacher_avatar as ta
        monkeypatch.setattr(ta, 'lookup_avatar', lambda a, database_url=None: {'image_url': url})
        return ta

    def test_this_nodes_upload(self, monkeypatch, tmp_path):
        f = tmp_path / 'x.png'
        f.write_bytes(b'png')
        ta = self._avatar(monkeypatch, '/uploads/avatars/x.png')
        monkeypatch.setattr('integrations.learning.book_pipeline.resolve_upload_url',
                            lambda u: f if u == '/uploads/avatars/x.png' else None)
        assert ta.image_reference(5) == str(f)

    def test_central_url_is_downloaded_as_an_image(self, monkeypatch):
        ta = self._avatar(monkeypatch, 'https://cdn.example/x.png')
        seen = []
        monkeypatch.setattr('integrations.agent_engine.video_orchestrator.download_asset',
                            lambda u, kind: seen.append((u, kind)) or '/cache/x.png')
        assert ta.image_reference(5) == '/cache/x.png'
        assert seen == [('https://cdn.example/x.png', 'images')]

    @pytest.mark.parametrize('url', [None, '', 'C:/Windows/x.png', 'file:///etc/passwd', 42])
    def test_anything_else_has_no_face(self, monkeypatch, url):
        ta = self._avatar(monkeypatch, url)
        assert ta.image_reference(5) is None


# ── one node, several users (regional) and the cost of a sidecar that does not answer ──

def test_the_stream_belongs_to_the_turns_user(bundle, running, audio):
    assert af.stream_owner('abcdef012345') is None
    assert af.add_live_avatar(bundle, audio_path=audio, avatar_id=7, media_mode='video',
                              user_id=42)
    assert af.stream_owner('abcdef012345') == '42'
    af.add_live_avatar(dict(bundle), audio_path=audio, avatar_id=7, media_mode='video')
    assert af.stream_owner('abcdef012345') is None  # a turn without a user: this machine only


def test_owners_are_bounded(monkeypatch):
    monkeypatch.setattr(af, 'OWNERS_KEPT', 3)
    for i in range(5):
        with af._lock:
            af._owners[f'{i:012x}'] = str(i)
            while len(af._owners) > af.OWNERS_KEPT:
                af._owners.popitem(last=False)
    assert list(af._owners) == [f'{i:012x}' for i in (2, 3, 4)]


def test_a_sidecar_that_does_not_answer_is_not_asked_again_for_the_backoff(bundle, running, audio,
                                                                         monkeypatch):
    calls = []

    def hung(url, timeout=None, json=None):
        calls.append(url)
        raise TimeoutError('read timed out')
    monkeypatch.setattr('core.http_pool.pooled_post_once', hung)
    assert not af.add_live_avatar(dict(bundle), audio_path=audio, avatar_id=7, media_mode='video')
    assert len(calls) == 1
    t = time.monotonic()
    assert not af.add_live_avatar(dict(bundle), audio_path=audio, avatar_id=7, media_mode='video')
    assert time.monotonic() - t < 0.05 and len(calls) == 1, 'the next turn waits for nothing'
    monkeypatch.setattr(af, '_backoff', {'until': 0.0})  # the back-off is over
    assert not af.add_live_avatar(dict(bundle), audio_path=audio, avatar_id=7, media_mode='video')
    assert len(calls) == 2


def test_a_lookup_that_timed_out_before_it_started_never_runs(bundle, running, audio, monkeypatch):
    """The one worker is busy past the budget: the next reply's lookup is cancelled, so no
    session is opened for a reply that already went out heard."""
    monkeypatch.setattr(af, 'SESSION_BUDGET_S', 0.3)
    release, asked = threading.Event(), []

    def slow(a):
        asked.append(a)
        if a == 7:
            release.wait(5)  # a first portrait download that hangs
        return str(running.face)
    monkeypatch.setattr('core.teacher_avatar.image_reference', slow)
    try:
        assert not af.add_live_avatar(dict(bundle), audio_path=audio, avatar_id=7, media_mode='video')
        assert not af.add_live_avatar(dict(bundle), audio_path=audio, avatar_id=9, media_mode='video')
    finally:
        release.set()
    af._worker.submit(lambda: None).result(5)  # the worker has drained
    assert asked == [7], 'the cancelled lookup of avatar 9 never ran'
    assert len(running.posts) == 1  # only avatar 7's late session


# ── one face per spoken reply (#121 face half) ───────────────────────────────────
# A reply spoken sentence by sentence (HARTOS a36deb8d4) called add_live_avatar once per
# sentence, and each call opened its own session: a new stream, the engine reset to the
# portrait's pose, a new first-frame wait (installed #24, 12-04 08:38 IST: one 2-sentence reply,
# sessions s2 and s3).  Now the reply's _bg holds ONE handle (``face``): the first sentence whose
# session opens owns the face, every later sentence's speech is appended to it without waiting,
# every bundle carries the same stream, and the reply's end closes it.

@pytest.fixture
def sentences(tmp_path):
    """One reply's three sentence clips: real WAV headers, 1.0, 2.0 and 0.5 s."""
    import wave
    out = []
    for i, seconds in enumerate((1.0, 2.0, 0.5)):
        p = tmp_path / f's{i}.wav'
        with wave.open(str(p), 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b'\0\0' * int(16000 * seconds))
        out.append(str(p))
    return out


def _say(bundle, face, path, index, final):
    b = json.loads(json.dumps(bundle))
    ok = af.add_live_avatar(b, audio_path=path, avatar_id=7, media_mode='video',
                            phone_base='http://192.168.0.5:5000', face=face, part=(index, final))
    return ok, b


def _drain():
    af._worker.submit(lambda: None).result(5)


def test_a_reply_spoken_sentence_by_sentence_gets_one_face(bundle, running, sentences):
    face = {}
    said = [_say(bundle, face, p, i, i == 2) for i, p in enumerate(sentences)]
    _drain()
    opens = [p for p in running.posts if p[0].endswith('/session')]
    appends = [p for p in running.posts if p[0].endswith('/audio')]
    assert len(opens) == 1 and opens[0][2]['open'] is True
    assert [a[0] for a in appends] == ['http://127.0.0.1:4321/session/abcdef012345/audio'] * 2
    assert [a[2]['audio_url'] for a in appends] == [Path(p).resolve().as_uri() for p in sentences[1:]]
    assert [a[2]['final'] for a in appends] == [False, True]
    assert all(ok for ok, _ in said)
    assert {b['generated_video_url'] for _, b in said} == {'/avatar/live/abcdef012345.mp4'}
    assert {b['video_link']['video'] for _, b in said} == {
        'http://192.168.0.5:5000/avatar/live/abcdef012345.mp4'}
    lengths = [b['video_seconds'] for _, b in said]
    assert lengths[1] == pytest.approx(lengths[0] + 2.0) and lengths[2] == pytest.approx(lengths[0] + 2.5)


def test_a_later_sentence_never_waits_for_the_sidecar(bundle, running, sentences, monkeypatch):
    face = {}
    _say(bundle, face, sentences[0], 0, False)
    gate = threading.Event()
    real = af._append_audio if hasattr(af, '_append_audio') else None

    def slow(*a, **k):
        gate.wait(5)
        return real(*a, **k)
    monkeypatch.setattr(af, '_append_audio', slow)
    t = time.monotonic()
    ok, b = _say(bundle, face, sentences[1], 1, False)
    assert ok and time.monotonic() - t < 0.2
    gate.set()
    _drain()


def test_a_reply_whose_face_the_sidecar_dropped_is_heard_with_no_back_off(bundle, running, sentences,
                                                                          monkeypatch):
    """A barge-in (or the sidecar's own close) ends the open session: the append answers 404.
    The rest of that reply is heard, quietly; the next turn's face is not refused for 30 s."""
    face = {}
    _say(bundle, face, sentences[0], 0, False)
    base = running.posts

    def post(url, timeout=None, json=None):
        base.append((url, timeout, json))
        return _Resp(404, {'error': 'no open reply with that sid'})
    monkeypatch.setattr('core.http_pool.pooled_post_once', post)
    _say(bundle, face, sentences[1], 1, False)
    _drain()
    ok, b = _say(bundle, face, sentences[2], 2, True)
    _drain()
    assert not ok and 'generated_video_url' not in b
    assert len([p for p in base if p[0].endswith('/audio')]) == 1  # nothing more was sent
    assert af._backoff['until'] == 0.0


def test_the_end_of_a_reply_closes_its_face_once(bundle, running, sentences):
    """The last sentences gave no audio, so no clip was marked final: _bg's close ends the face
    (review C1).  A second close, or a close after the final sentence, sends nothing."""
    face = {}
    _say(bundle, face, sentences[0], 0, False)
    _say(bundle, face, sentences[1], 1, False)
    af.close_live_avatar(face)
    af.close_live_avatar(face)
    _drain()
    closes = [p for p in running.posts if p[0].endswith('/audio') and p[2].get('final')]
    assert len(closes) == 1 and 'audio_url' not in closes[0][2]
    done = {}
    _say(bundle, done, sentences[0], 0, False)
    _say(bundle, done, sentences[1], 1, True)
    _drain()  # its last sentence's append (marked final) has gone
    n = len(running.posts)
    af.close_live_avatar(done)
    _drain()
    assert len(running.posts) == n
    af.close_live_avatar({})  # a reply that never had a face: nothing to close
    af.close_live_avatar(None)


def test_a_reply_of_one_clip_opens_a_closed_session_as_before(bundle, running, sentences):
    face = {}
    ok, b = _say(bundle, face, sentences[0], 0, True)
    _drain()
    assert ok
    assert 'open' not in running.posts[0][2]
    assert not [p for p in running.posts if p[0].endswith('/audio')]


def test_the_first_sentence_whose_face_opens_owns_the_reply(bundle, running, sentences, monkeypatch):
    """Sentence 0's face missed the budget (its session, if it opens late, is never appended to);
    sentence 1 opens the reply's face and the rest append to that one (review M4)."""
    monkeypatch.setattr(af, 'SESSION_BUDGET_S', 0.3)
    # live_session reads the sidecar's /stats first (a real local GET); a refused connection on
    # Windows can outlast this short budget on its own.
    monkeypatch.setattr(af, '_record_last_run', lambda port: None)
    release, sids = threading.Event(), iter(['aaaaaaaaaaaa', 'bbbbbbbbbbbb'])
    posts = []

    def post(url, timeout=None, json=None):
        posts.append((url, json))
        if url.endswith('/session'):
            sid = next(sids)
            if sid == 'aaaaaaaaaaaa':
                release.wait(5)  # a sidecar busy past the budget
            return _Resp(200, {'sid': sid, 'frames': 25, 'fps': 25})
        return _Resp(200, {'sid': 'bbbbbbbbbbbb', 'frames': 75, 'fps': 25, 'closed': False})
    monkeypatch.setattr('core.http_pool.pooled_post_once', post)
    face = {}
    try:
        ok0, b0 = _say(bundle, face, sentences[0], 0, False)
    finally:
        release.set()
    _drain()
    ok1, b1 = _say(bundle, face, sentences[1], 1, False)
    ok2, b2 = _say(bundle, face, sentences[2], 2, True)
    _drain()
    assert not ok0 and ok1 and ok2, posts
    assert b1['generated_video_url'] == b2['generated_video_url'] == '/avatar/live/bbbbbbbbbbbb.mp4'
    assert [u for u, _ in posts if u.endswith('/audio')] == [
        'http://127.0.0.1:4321/session/bbbbbbbbbbbb/audio']


def test_an_open_reply_holds_the_face_until_it_closes(monkeypatch, tmp_path):
    """The in-use hold was bounded by the first sentence's length: on a reply still being spoken
    it let go mid-reply and the model could be evicted under it (review M3).  While the reply is
    open the hold stays; once closed, its bound is the whole reply's length."""
    import contextlib
    import integrations.service_tools.model_lifecycle as ml
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: type(
        'M', (), {'inference_guard': lambda self, t: contextlib.nullcontext()})())
    monkeypatch.setattr(af, '_measured_rtf', lambda: 10.0)  # bound = 2 * seconds / 10 + grace
    monkeypatch.setattr(af, 'HOLD_START_GRACE_S', 0.05)
    monkeypatch.setattr(af, 'face_output_dir', lambda: tmp_path)
    monkeypatch.setattr('core.http_pool.pooled_get', lambda url, timeout=None: _Resp(
        200, {'running': True, 'sid': 'abcdef012345'}))
    reply = {'sid': 'abcdef012345', 'frames': 25, 'closed': False}
    hold = threading.Thread(target=af._hold_while_streaming,
                            args=(4321, 'abcdef012345', 25, 25), kwargs={'reply': reply}, daemon=True)
    hold.start()
    hold.join(1.6)
    assert hold.is_alive(), 'let go of an open reply after its first sentence'
    reply['closed'] = True
    hold.join(2.0)
    assert not hold.is_alive()


def test_the_same_words_said_twice_are_both_in_the_face(bundle, running, sentences):
    """Piper hands back the same file for the same words: the second time is still a sentence of
    its own and goes into the face (review F2 of #121: a file was the key, so it was dropped)."""
    face = {}
    _say(bundle, face, sentences[0], 0, False)
    _say(bundle, face, sentences[1], 1, False)
    _say(bundle, face, sentences[1], 2, True)  # "Yes." again: the same file
    _drain()
    appends = [p for p in running.posts if p[0].endswith('/audio')]
    assert [a[2]['final'] for a in appends] == [False, True]
    assert {a[2]['audio_url'] for a in appends} == {Path(sentences[1]).resolve().as_uri()}


def test_an_append_that_fails_stops_the_session_it_left_open(bundle, running, sentences, monkeypatch):
    """A timeout or a refusal (not "no such open reply") may leave the session open and holding
    the GPU: it is stopped the way a viewer leaving stops it (review F3 of #121)."""
    face = {}
    _say(bundle, face, sentences[0], 0, False)
    stopped = []
    monkeypatch.setattr('integrations.service_tools.avatarforcing_idle._stop_session',
                        lambda port, sid: stopped.append((port, sid)))

    def hung(url, timeout=None, json=None):
        raise TimeoutError('read timed out')
    monkeypatch.setattr('core.http_pool.pooled_post_once', hung)
    _say(bundle, face, sentences[1], 1, False)
    _drain()
    assert stopped == [(4321, 'abcdef012345')]
    assert face['gone'] and af._backoff['until'] == 0.0
