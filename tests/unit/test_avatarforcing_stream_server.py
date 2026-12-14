"""The AvatarForcing sidecar's session rules (servers/avatarforcing/stream_server.py), without
the model: torch, PyAV, OpenCV and the engine are stubbed, the HTTP handler is the real one.

Pinned here:
  * a finished reply's stream is remembered by (portrait version, audio) and the same words in
    the same face are replayed from memory with no generation -- only a complete stream, never
    a stopped or broken one; a re-saved portrait or other words never match; the memory is
    bounded;
  * DELETE (a viewer leaving) stops generation only when no other viewer is watching (another
    tab, the same user's phone).
"""
import http.client
import importlib.util
import json
import os
import sys
import threading
import types
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.unit.module_swap import swap_modules  # noqa: E402

SERVER = (Path(__file__).resolve().parents[2] / 'integrations' / 'service_tools' / 'servers'
          / 'avatarforcing' / 'stream_server.py')
AUDIO = np.linspace(-0.5, 0.5, 16000, dtype=np.float32)  # one second


@pytest.fixture(scope='module')
def ss(tmp_path_factory):
    """stream_server imported with its heavy imports stubbed; cwd and sys.path restored."""
    rl = types.ModuleType('realtime_lowvram')
    rl.FPS, rl.SR, rl.SPF = 25, 16000, 640
    rl.FaceCropper = MagicMock()
    rl.load_audio = lambda path: AUDIO.copy()
    rl.load_video_25fps = rl.to_tensor = MagicMock()
    stubs = {name: MagicMock() for name in ('av', 'cv2', 'torch', 'omegaconf', 'lowvram',
                                            'lowvram.engine', 'lowvram.session')}
    stubs['realtime_lowvram'] = rl
    cwd, path = os.getcwd(), list(sys.path)
    model_dir = tmp_path_factory.mktemp('avatarforcing_model')
    try:
        with swap_modules(stubs), \
                patch.dict(os.environ, {'AVATARFORCING_MODEL_DIR': str(model_dir)}):
            spec = importlib.util.spec_from_file_location('_stream_server_under_test', SERVER)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
    finally:
        os.chdir(cwd)
        sys.path[:] = path
    return mod


@pytest.fixture(autouse=True)
def fresh(ss):
    ss.SESSIONS.clear()
    ss.STREAM_MEMO.clear()
    yield
    ss.SESSIONS.clear()
    ss.STREAM_MEMO.clear()


@pytest.fixture
def face(tmp_path):
    p = tmp_path / 'face.png'
    p.write_bytes(b'png-1')
    return p


@pytest.fixture
def reply(tmp_path):
    p = tmp_path / 'reply.wav'
    p.write_bytes(b'wav')
    return p


def _session(ss, reply, face):
    return ss.new_session({}, reply.as_uri(), face.as_uri())


# ── the same words in the same face are replayed, with no GPU ──────────────────

def test_a_reply_heard_before_in_this_face_is_replayed(ss, reply, face):
    first = _session(ss, reply, face)
    assert first['buf'] is None  # never heard: it will be generated
    ss.remember_stream(first['memo'], [b'moov', b'frag'])
    again = _session(ss, reply, face)
    buf = again['buf']
    assert buf is not None and buf.done and buf.complete
    assert buf.chunks == [b'moov', b'frag']
    assert again['sid'] != first['sid']


def test_a_re_saved_portrait_never_matches(ss, reply, face):
    ss.remember_stream(_session(ss, reply, face)['memo'], [b'moov'])
    face.write_bytes(b'png-2, a new photo')
    assert _session(ss, reply, face)['buf'] is None


def test_other_words_never_match(ss, reply, face, monkeypatch):
    ss.remember_stream(_session(ss, reply, face)['memo'], [b'moov'])
    monkeypatch.setattr(ss, 'load_audio', lambda p: AUDIO[::-1].copy())
    assert _session(ss, reply, face)['buf'] is None


def test_a_re_anchored_idle_render_never_replays_a_plain_one(ss, reply, face):
    """#241 (rv_241 F2): an idle clip (~13 MB) is remembered like a reply.  A sidecar still up from
    before re-anchoring would otherwise hand the drifted render back for the same sound and face."""
    ss.remember_stream(_session(ss, reply, face)['memo'], [b'moov'])
    anchored = ss.new_session({}, reply.as_uri(), face.as_uri(), reanchor_s=6.0)
    assert anchored['buf'] is None and anchored['reanchor'] == 150  # 6 s at 25 fps
    assert _session(ss, reply, face)['buf'] is not None  # a plain request still replays
    assert _session(ss, reply, face)['reanchor'] is None


def test_the_memory_is_bounded(ss, monkeypatch):
    monkeypatch.setattr(ss, 'STREAM_MEMO_BYTES', 400)
    for i in range(5):
        ss.remember_stream(('face', str(i)), [b'x' * 90])
    assert list(ss.STREAM_MEMO) == [('face', str(i)) for i in (1, 2, 3, 4)]  # the oldest went
    ss.remember_stream(('face', 'long'), [b'x' * 101])  # over a quarter of the room: not kept
    assert ('face', 'long') not in ss.STREAM_MEMO


class TestOnlyACompleteStreamIsRemembered:

    def _generate(self, ss, monkeypatch, reply, face, *, complete=True, cancel=False, frames=None):
        sess = _session(ss, reply, face)
        buf = ss.LiveBuffer()

        def blocks(ctx, b, session, t_req, audio, user_audio, user_frame, T, demo, **how):  # how: #241/#129
            b.write(b'moov')
            b.write(b'frag')
            b.complete = complete
            ss.STATE['frames_sent'] = T if frames is None else frames
            if cancel:
                b.cancel.set()
        monkeypatch.setattr(ss, '_generate_blocks', blocks)
        monkeypatch.setattr(ss, 'face_reference', lambda ctx, path: 'ref')
        ctx = {'eng': MagicMock(), 'cur_ref': 'ref'}
        ss.generate(ctx, buf, 1, 0.0, sess)
        return sess

    def test_complete(self, ss, monkeypatch, reply, face):
        sess = self._generate(ss, monkeypatch, reply, face)
        assert ss.STREAM_MEMO[sess['memo']][0] == [b'moov', b'frag']

    @pytest.mark.parametrize('kw', [{'cancel': True}, {'complete': False}, {'frames': 3}],
                             ids=['every viewer left', 'the encoder died', 'cut short'])
    def test_never_a_stopped_or_broken_one(self, ss, monkeypatch, reply, face, kw):
        self._generate(ss, monkeypatch, reply, face, **kw)
        assert ss.STREAM_MEMO == {}


@pytest.mark.parametrize('reanchor_s, given', [(6.0, {'reanchor_every': 150, 'settle': True}),
                                                (None, {'settle': True}), ('demo', {})],
                         ids=['an idle clip re-anchors (#241) and ends on its frame 0 (#259 loop seam)',
                              'a reply ends on the portrait (#129)',
                              'the /view demo is as it was'])
def test_the_render_is_told_how_to_hold_and_end_the_face(ss, monkeypatch, reply, face, reanchor_s,
                                                          given):
    ctx = {'eng': MagicMock(), 'cur_ref': 'ref', 'ref': 'ref', 'avatar_audio': AUDIO,
           'user_audio': AUDIO, 'user_frame': None, 'T': 25}
    sess = (None if reanchor_s == 'demo'
            else ss.new_session({}, reply.as_uri(), face.as_uri(), reanchor_s=reanchor_s))
    seen = []
    monkeypatch.setattr(ss, '_generate_blocks', lambda *a, **kw: seen.append(kw))
    monkeypatch.setattr(ss, 'face_reference', lambda ctx, path: 'ref')
    ss.generate(ctx, ss.LiveBuffer(), 1, 0.0, sess)
    assert seen == [given]


# ── over HTTP: a replay generates nothing; a stop waits for the last viewer ───

@pytest.fixture
def server(ss):
    srv = ThreadingHTTPServer(('127.0.0.1', 0), ss.make_handler({'ready': True}))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def _request(port, method, path, body=None):
    c = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    headers = {'Content-Type': 'application/json'} if body is not None else {}
    c.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


@pytest.mark.parametrize('extra, frames', [({'reanchor_s': 6}, 150), ({'reanchor_s': 0.5}, 50),
                                           ({}, None)],
                         ids=['idle clip', 'held to at least 2 s', 'a reply'])
def test_a_session_request_carries_its_re_anchor_interval(ss, server, reply, face, extra, frames):
    status, data = _request(server, 'POST', '/session',
                            body={'audio_url': reply.as_uri(), 'image_url': face.as_uri(), **extra})
    assert status == 200
    assert ss.SESSIONS[json.loads(data)['sid']]['reanchor'] == frames


def test_a_replayed_stream_is_served_without_generating(ss, server, reply, face, monkeypatch):
    ss.remember_stream(_session(ss, reply, face)['memo'], [b'moov', b'frag'])
    sess = _session(ss, reply, face)
    monkeypatch.setattr(ss, 'generate', MagicMock(side_effect=AssertionError('generated')))
    status, data = _request(server, 'GET', f"/live.mp4?sid={sess['sid']}")
    assert status == 200 and data == b'moovfrag'


@pytest.mark.parametrize('viewers, stopped', [(2, False), (1, True), (0, True)])
def test_a_stop_ends_generation_only_for_the_last_viewer(ss, server, viewers, stopped):
    buf = ss.LiveBuffer()
    buf.viewers = viewers
    ss.SESSIONS['abcdef012345'] = {'sid': 'abcdef012345', 'buf': buf}
    status, data = _request(server, 'DELETE', '/live.mp4?sid=abcdef012345', body={})
    assert status == 200
    assert json.loads(data)['stopped'] is stopped
    assert buf.cancel.is_set() is stopped


def test_a_stop_before_the_stream_started_means_it_never_will(ss, server):
    ss.SESSIONS['abcdef012345'] = {'sid': 'abcdef012345', 'buf': None}
    status, data = _request(server, 'DELETE', '/live.mp4?sid=abcdef012345', body={})
    assert status == 200 and json.loads(data) == {'stopped': True}
    buf = ss.SESSIONS['abcdef012345']['buf']
    assert buf.done and buf.cancel.is_set()


def test_a_finished_stream_is_kept_whole_for_its_replay(ss, tmp_path, monkeypatch):
    """A reply's face is kept like its voice (owner 2026-11-26): only a complete stream reaches
    save_stream, written under a .part name and then renamed, so a reader never sees half of one."""
    monkeypatch.setattr(ss, 'OUTPUT_DIR', str(tmp_path))
    path = ss.save_stream('abcdef012345', [b'ab', b'cd'])
    assert Path(path) == tmp_path / 'abcdef012345.mp4'
    assert Path(path).read_bytes() == b'abcd'
    assert not (tmp_path / 'abcdef012345.mp4.part').exists()
    assert ss.save_stream(None, [b'x']) is None and ss.save_stream('abcdef012345', []) is None


def test_a_disk_that_refuses_loses_only_the_replay(ss, tmp_path, monkeypatch):
    monkeypatch.setattr(ss, 'OUTPUT_DIR', str(tmp_path / 'file-not-dir'))
    (tmp_path / 'file-not-dir').write_bytes(b'')  # makedirs fails: a file is in the way
    assert ss.save_stream('abcdef012345', [b'ab']) is None


def test_a_face_replayed_from_the_memo_is_kept_under_its_new_sid_too(ss, reply, face, tmp_path,
                                                                      monkeypatch):
    """rv_face2 D5: a session answered from the memo never generates, so save_stream in generate()
    never ran for it, and its audit settled 'stopped' though it was shown whole.  It is kept at once,
    like a made face, so it is replayable and settles 'complete'."""
    monkeypatch.setattr(ss, 'OUTPUT_DIR', str(tmp_path))
    ss.remember_stream(_session(ss, reply, face)['memo'], [b'moov', b'frag'])
    sess = _session(ss, reply, face)
    for t in threading.enumerate():  # written off the request thread
        if t.name == 'keep-face':
            t.join(5)
    kept = tmp_path / f"{sess['sid']}.mp4"
    assert kept.read_bytes() == b'moovfrag'


# ── an open reply: ONE session, its later sentences appended (#121 face half) ──
# A reply spoken sentence by sentence (HARTOS a36deb8d4) opened one session per sentence: a new
# stream, the engine reset to the portrait's pose, started only after the sentence before it
# ended (installed #24, 12-04 08:38 IST: one 2-sentence reply, sessions s2 and s3).  Now the
# reply's first sentence opens a session that stays open; each later sentence's audio is
# appended to it, and the last (or HARTOS's close) closes it.

def _open(ss, reply, face):
    return ss.new_session({}, reply.as_uri(), face.as_uri(), open_reply=True)


def test_an_open_reply_is_never_answered_from_the_memo(ss, reply, face):
    """Its first sentence alone may match a remembered short reply ("Hello."): an open session
    is generated, and its memo key is named only when it closes (review: no memo hit at open)."""
    ss.remember_stream(_session(ss, reply, face)['memo'], [b'moov'])
    sess = _open(ss, reply, face)
    assert sess['buf'] is None and sess['memo'] is None
    assert sess['open'] and not sess['closed']


def test_a_sentence_appended_grows_the_reply(ss, reply, face):
    sess = _open(ss, reply, face)
    assert sess['T'] == 25
    out = ss.append_audio(sess['sid'], reply.as_uri(), final=False)
    assert out == {'sid': sess['sid'], 'frames': 50, 'fps': 25, 'closed': False}
    assert len(sess['audio']) == 32000


def test_the_close_names_the_memo_over_the_whole_reply(ss, reply, face):
    sess = _open(ss, reply, face)
    ss.append_audio(sess['sid'], reply.as_uri(), final=False)
    out = ss.append_audio(sess['sid'], None, final=True)  # a close with no new speech
    assert out['closed'] and sess['closed'] and out['frames'] == 50
    assert sess['memo'] == ss._memo_key(sess['image'], np.concatenate([AUDIO, AUDIO]))


def test_a_closed_unknown_or_cancelled_reply_takes_no_more(ss, reply, face):
    assert ss.append_audio('abcdef012345', reply.as_uri(), final=False) is None
    sess = _open(ss, reply, face)
    ss.append_audio(sess['sid'], None, final=True)
    assert ss.append_audio(sess['sid'], reply.as_uri(), final=False) is None
    cut = _open(ss, reply, face)
    cut['buf'] = ss.LiveBuffer()
    cut['buf'].cancel.set()  # the person cut in: its viewers left
    assert ss.append_audio(cut['sid'], reply.as_uri(), final=False) is None


def test_the_generation_waits_for_the_next_sentence(ss, reply, face):
    sess = _open(ss, reply, face)
    buf = ss.LiveBuffer()
    got = {}
    th = threading.Thread(target=lambda: got.setdefault('r', ss.wait_for_audio(sess, buf, 40)))
    th.start()
    th.join(0.4)
    assert th.is_alive()  # 25 frames heard, 40 asked, the reply open: it waits
    ss.append_audio(sess['sid'], reply.as_uri(), final=False)
    th.join(5)
    audio, T = got['r']
    assert T == 50 and len(audio) == 32000


def test_a_wait_ends_when_the_viewers_leave(ss, reply, face):
    sess = _open(ss, reply, face)
    buf = ss.LiveBuffer()
    threading.Timer(0.2, buf.cancel.set).start()
    assert ss.wait_for_audio(sess, buf, 40) is None


def test_a_reply_whose_speech_stops_coming_is_closed(ss, reply, face, monkeypatch):
    """A backstop only (HARTOS closes every reply it opens): an open reply that gets no speech
    and no close for OPEN_REPLY_IDLE_S is closed, so it never holds the GPU."""
    monkeypatch.setattr(ss, 'OPEN_REPLY_IDLE_S', 0.3)
    sess = _open(ss, reply, face)
    audio, T = ss.wait_for_audio(sess, ss.LiveBuffer(), 40)
    assert T == 25 and sess['closed']


def test_an_open_reply_is_generated_once_and_remembered_whole(ss, monkeypatch, reply, face):
    sess = _open(ss, reply, face)
    buf = ss.LiveBuffer()
    seen = {}

    def blocks(ctx, b, session, t_req, audio, user_audio, user_frame, T, demo, grow=None, **how):
        seen['grow'] = grow
        ss.append_audio(sess['sid'], reply.as_uri(), final=True)
        assert grow(50)[1] == 50
        b.write(b'moov')
        b.complete = True
        ss.STATE['frames_sent'] = 50
    monkeypatch.setattr(ss, '_generate_blocks', blocks)
    monkeypatch.setattr(ss, 'face_reference', lambda ctx, path: 'ref')
    ss.generate({'eng': MagicMock(), 'cur_ref': 'ref'}, buf, 1, 0.0, sess)
    assert seen['grow'] is not None
    assert ss.STREAM_MEMO[sess['memo']][0] == [b'moov']


def test_over_http_an_open_reply_takes_sentences_and_a_close(ss, server, reply, face):
    status, data = _request(server, 'POST', '/session', {
        'audio_url': reply.as_uri(), 'image_url': face.as_uri(), 'open': True})
    assert status == 200
    sid = json.loads(data)['sid']
    status, data = _request(server, 'POST', f'/session/{sid}/audio', {'audio_url': reply.as_uri()})
    assert status == 200 and json.loads(data)['frames'] == 50
    status, data = _request(server, 'POST', f'/session/{sid}/audio', {'final': True})
    assert status == 200 and json.loads(data)['closed'] and ss.SESSIONS[sid]['closed']
    status, _ = _request(server, 'POST', f'/session/{sid}/audio', {'audio_url': reply.as_uri()})
    assert status == 404  # closed: quietly refused, never an error HARTOS backs off for


def test_the_speed_reported_leaves_out_waits_for_speech(ss):
    """/stats rate_fps is what HARTOS records as this machine's face speed: a block's wait for
    the next sentence (gen_s, lowvram.session) is not generation time (review M2)."""
    srv = ThreadingHTTPServer(('127.0.0.1', 0), ss.make_handler({'ready': False}))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        ss.STATE['blocks'] = [{'t': i * 10, 't_end': i * 10 + 10, 'gpu_ms': 100.0, 'latency_ms': 0.0,
                               'wall_s': i * 1.0, 'gen_s': i * 0.4} for i in range(8)]
        status, data = _request(srv.server_address[1], 'GET', '/stats')
        assert status == 200
        assert json.loads(data)['rate_fps'] == pytest.approx(50 / 2.0)
    finally:
        ss.STATE['blocks'] = []
        srv.shutdown()
        srv.server_close()


def test_a_second_replay_of_the_same_face_is_linked_not_copied(ss, reply, face, tmp_path, monkeypatch):
    """rv_face2: every replay wrote a full copy; a replay of a face already kept is a hard link."""
    import os
    monkeypatch.setattr(ss, 'OUTPUT_DIR', str(tmp_path))
    monkeypatch.setattr(ss, '_KEPT_BY_MEMO', {})
    key = _session(ss, reply, face)['memo']
    ss.remember_stream(key, [b'moov', b'frag'])
    first = ss.keep_replay('aaaaaaaaaaaa', key, [b'moov', b'frag'])
    second = ss.keep_replay('bbbbbbbbbbbb', key, [b'moov', b'frag'])
    assert os.path.samefile(first, second)
    assert open(second, 'rb').read() == b'moovfrag'

