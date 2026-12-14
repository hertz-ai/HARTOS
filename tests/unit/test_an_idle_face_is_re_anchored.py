"""An idle face is re-anchored to its portrait at the breath pauses (#241), and a spoken reply's face
ends on the portrait (#129, design_241 Addendum A).

Owner, 10 Dec ~04:50 IST: "im saying i asked u to add breathing to avoid the drift for reanchoring
with sou d".  A 60 s idle render drifted from ~20 s (head turned, eyes up, blur; on some faces an
open mouth): the engine remembers only its last 38 frames, so nothing holds the portrait's pose
over a long render.  Now a whole render given ``reanchor_every`` runs the session's own start again
(reset + a first block from the portrait) at a breath pause at least that many frames after the last
anchor (at twice that with no pause), and glides the face from its last pose to the new one over
GLIDE_FRAMES.  A reply (no ``reanchor_every``) keeps exactly today's schedule.

Owner, 12-03 (#129): "make end frame gradually match the start frames".  The reply face used to end
wherever its motion had drifted, so the page's fade onto the idle clip's frame 0 showed two faces.
Now a reply (``settle``) ends with a GLIDE_FRAMES tail (1.08 s since #129 on build #40) that glides to the portrait's own motion code r_s,
and an idle render opens on r_s: one picture at both ends.  r_s, never 0: 0 is LIA's canonical frame,
not the portrait (rv_241A F1), so the fake engine's r_s, first block and drift are all different.
Design D:/claude_scratch/60687043/design_241.md; reviews rv_241 (F1, F2) and rv_241A (F1-F4).
"""
import importlib
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.unit.test_one_face_stream_per_spoken_reply import (  # noqa: E402,F401
    SPF, SR, _covered, _Engine, _frames, _Reply, _run, _speech, session, torch)

idle = importlib.import_module('integrations.service_tools.avatarforcing_idle')

T60 = 1500  # the owner's 60 s idle clip, in frames
R_S = -5.0  # the portrait's own motion code in the fakes: not 0, not any block's value


class _Portrait(_Engine):
    """The fake engine with the portrait's motion code (engine.set_reference sets r_s)."""
    r_s = torch.full((1, 2), R_S)


def _breath():
    """The idle clip's own 60 s sound (rv_241B F1): the product's seeded breathing, as the engine reads it."""
    return np.frombuffer(idle._breathing(60, idle.AUDIO_RATE), '<i2').astype(np.float32) / 32768


def _anchors(spans):
    """The re-anchored blocks: a whole 50-frame block after the first one."""
    return [t for t, t_end in spans if t > 0 and t_end - t == _Engine.F]


def test_a_breathing_idle_render_re_anchors_in_the_pauses(session):
    eng = _Portrait()
    audio = _breath()
    spans, _ = _run(session, eng, audio, T60, reanchor_every=150)
    anchors = _anchors(spans)
    assert anchors, spans
    assert eng.resets == 1 + len(anchors)  # each anchor is the session's own start again
    for t in anchors:  # every one lands where the breath rests
        assert np.abs(audio[t * SPF:(t + _Engine.blk) * SPF]).max() <= 1e-3, t
    assert all(b - a >= 150 for a, b in zip([0] + anchors, anchors))
    assert all(t + _Engine.F <= T60 for t in anchors)
    plain, _ = _run(session, _Engine(), audio, T60)
    assert _covered(spans) == _covered(plain) == T60  # contiguous, and it ends where it always did


def test_with_no_pause_it_re_anchors_at_twice_the_interval(session):
    spans, _ = _run(session, _Portrait(), np.full(60 * SR, 0.1, dtype=np.float32), T60,
                    reanchor_every=150)
    assert _anchors(spans) == [300, 600, 900, 1200]
    assert _covered(spans) == T60


def test_an_anchor_never_runs_past_the_clip(session):
    T = 1520
    spans, _ = _run(session, _Portrait(), np.zeros(int(T / 25 * SR), dtype=np.float32), T,
                    reanchor_every=150)
    anchors = _anchors(spans)
    assert anchors[-1] == 1350 and all(t + _Engine.F <= T for t in anchors)
    assert _covered(spans) == T


def test_a_reply_keeps_todays_schedule(session):
    eng = _Engine()  # no r_s read: a reply without settle touches nothing new
    spans, _ = _run(session, eng, _breath(), T60)
    assert eng.resets == 1 and _anchors(spans) == []
    assert _covered(spans) == T60


class _Moving(_Portrait):
    """Distinct latents so every glide can be seen: the session's first block is FIRST, each next
    block one step further along (the drift), a re-anchor's first block ANCHOR; every latent the
    decoder is given is recorded (what the eye sees)."""
    FIRST, ANCHOR = 300.0, 1000.0

    def __init__(self):
        super().__init__()
        self.steps, self.firsts, self.decoded = 0, 0, []

    def first_block(self, awa, uwa, user_rd):
        self.firsts += 1
        return torch.full((1, self.F, 2), self.FIRST if self.firsts == 1 else self.ANCHOR)

    def next_block(self, awa, uwa, user_rd):
        self.steps += 1
        return torch.full((1, self.blk, 2), float(self.steps))

    def decode_to_cpu(self, lat):
        self.decoded.append(lat[0, :, 0].clone())
        return super().decode_to_cpu(lat)

    def frames(self):
        """Every decoded latent, in order (the first block arrives in chunks)."""
        return [float(x) for d in self.decoded for x in d]


def _rising(xs):
    return all(a < b for a, b in zip(xs, xs[1:]))


def test_the_face_glides_from_its_last_pose_to_the_portrait(session):
    eng = _Moving()
    _run(session, eng, np.zeros(60 * SR, dtype=np.float32), T60, reanchor_every=150)
    i = next(k for k, d in enumerate(eng.decoded) if k > 0 and len(d) == eng.F)
    before, block = float(eng.decoded[i - 1][-1]), eng.decoded[i]
    glide = session.GLIDE_FRAMES
    assert 0 < glide < eng.F
    assert float(block[0]) == before  # no jump: frame 0 is the face where it was
    assert _rising([float(x) for x in block[:glide + 1]])  # every frame moves toward the portrait
    assert all(float(x) == eng.ANCHOR for x in block[glide:])  # then the new block as made


def test_an_idle_clip_opens_on_the_portrait(session):
    """Addendum A item 2: the idle clip's frame 0 is the portrait's own code r_s exactly, the same
    picture a reply's face now ends on; it glides into the first block over GLIDE_FRAMES."""
    eng = _Moving()
    _run(session, eng, np.zeros(60 * SR, dtype=np.float32), T60, reanchor_every=150)
    first, glide = eng.frames()[:eng.F], session.GLIDE_FRAMES
    assert first[0] == R_S
    assert _rising(first[:glide + 1])
    assert all(x == eng.FIRST for x in first[glide:])


def test_a_reply_face_ends_on_the_portrait(session):
    """Addendum A item 1: after the reply's last block, a GLIDE_FRAMES tail glides from the last pose to r_s;
    its last frame is r_s exactly.  The tail is a whole block for the encoder (same keys)."""
    eng = _Moving()
    audio = _speech(3.0)  # 75 frames: blocks to 80, then the tail
    spans, blocks = _run(session, eng, audio, 75, settle=True)
    glide = session.GLIDE_FRAMES
    assert spans[-1] == (80, 80 + glide) and _covered(spans) == 80 + glide
    tail, before = [float(x) for x in eng.decoded[-1]], float(eng.decoded[-2][-1])
    assert len(tail) == glide and tail[-1] == R_S
    assert _rising([-x for x in [before] + tail])  # every tail frame moves toward the portrait
    assert set(blocks[-1]) == set(blocks[-2]) and blocks[-1]['frames'].shape[0] == glide


def test_an_idle_clip_ends_on_its_own_frame_0(session):
    """#259 (build #40, fixer O's frame read of idle_1000000043_..._anchored.mp4): the page loops the
    idle clip, and its last frame (the generated pose) was 28.3 mae from frame 0 (the portrait r_s): a
    jump at every loop.  Rendered as stream_server asks for an idle clip (re-anchored + settle), its
    last frame is its first."""
    eng = _Moving()
    spans, _ = _run(session, eng, np.zeros(60 * SR, dtype=np.float32), T60, reanchor_every=150,
                    settle=True)
    frames = eng.frames()
    assert frames[0] == R_S and frames[-1] == frames[0]
    assert _covered(spans) == T60 + session.GLIDE_FRAMES  # the 60 s, then the glide home


def test_a_reply_settles_on_the_portrait_gently(session):
    """#129 on build #40 (walk W40, fixer-M's frame match 10 Dec): the page plays the whole tail, and the
    walker still saw a jump: the generated face sits far from the portrait from its first block on
    (stored reply 73fc3012b2c9 vs idle frame 0: mae 22 at frame 0, 25 at its end), and a 15-frame tail
    moved it up to 8.8 per frame against ~1.8 for the idle face's own motion.  The tail now takes ~1 s:
    no frame moves more than 6% of the way, and the face reaches idle at most 0.5 s later than before."""
    eng = _Moving()
    _run(session, eng, _speech(3.0), 75, settle=True)
    tail, before = [float(x) for x in eng.decoded[-1]], float(eng.decoded[-2][-1])
    path = [before] + tail
    steps = [abs(b - a) / abs(R_S - before) for a, b in zip(path, path[1:])]
    assert tail[-1] == R_S and max(steps) <= 0.06, max(steps)
    assert len(tail) <= 15 + 12  # 0.6 s before, at most 0.5 s more


def test_the_spoken_part_of_a_reply_is_unchanged_by_its_tail(session):
    """The tail comes after the last block: the voice-time frames (the mouth) are what they were."""
    plain, settled = _Moving(), _Moving()
    _run(session, plain, _speech(3.0), 75)
    _run(session, settled, _speech(3.0), 75, settle=True)
    assert settled.frames()[:80] == plain.frames()
    assert plain.frames()[0] == plain.FIRST  # a reply still opens as it always did


def test_no_tail_when_the_viewers_left(session):
    """An open reply whose viewers left (grow -> None) ends where it stopped: no tail."""
    whole, left = _Reply(_speech(2.4)), _Reply(_speech(2.4), cancel_after=2)
    spans, _ = _run(session, _Moving(), whole.audio, _frames(2.4), grow=whole.grow, settle=True)
    assert spans[-1][1] == 60 + session.GLIDE_FRAMES
    spans, _ = _run(session, _Moving(), left.audio, _frames(2.4), grow=left.grow, settle=True)
    assert spans[-1][1] == 60
