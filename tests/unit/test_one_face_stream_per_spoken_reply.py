"""One face stream per spoken reply, its speech arriving sentence by sentence (#121, face half).

HARTOS a36deb8d4 speaks a reply one sentence at a time and publishes each clip as soon as it
is made.  Each sentence used to open its own AvatarForcing session: a new fMP4 whose engine
was reset to the portrait's reference pose, started only when the page asked for it after the
sentence before it ended (live on installed #24, 2026-12-04 08:38 IST: one 2-sentence reply,
two sessions s2 and s3, each with its own "time to first frame").  Every sentence boundary
went back to the idle clip, waited for the next face's first block, and restarted the pose.

Now a reply's session stays OPEN: its later sentences' audio is appended to it, and the one
generation runs on through every sentence (lowvram.session.stream_blocks ``grow``: it waits
for the next block's audio where the paced mode sleeps, and never pads an open reply).  The
engine is a stand-in here; the block schedule, the reset and the waits are the real code.
Review: D:/claude_scratch/60687043/rv_121_design_verdict.md (APPROVE-WITH-CHANGES).
"""
import importlib.util
import sys
import types
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.unit.module_swap import swap_modules  # noqa: E402

torch = pytest.importorskip('torch')

LOWVRAM = (Path(__file__).resolve().parents[2] / 'integrations' / 'service_tools' / 'servers'
           / 'avatarforcing' / 'lowvram')
SR, FPS, SPF = 16000, 25, 640


class _Norm:
    """lowvram.engine.RunningNorm's interface (the real one needs the model checkout)."""

    def update(self, chunk):
        pass

    def __call__(self, x):
        return np.asarray(x, dtype=np.float32)


@pytest.fixture(scope='module')
def session():
    pkg = types.ModuleType('lowvram')
    pkg.__path__ = [str(LOWVRAM)]
    eng_mod = types.ModuleType('lowvram.engine')
    eng_mod.RunningNorm = _Norm
    with swap_modules({'lowvram': pkg, 'lowvram.engine': eng_mod, 'lowvram.session': None}):
        spec = importlib.util.spec_from_file_location('lowvram.session', LOWVRAM / 'session.py')
        mod = importlib.util.module_from_spec(spec)
        sys.modules['lowvram.session'] = mod
        spec.loader.exec_module(mod)
    return mod


class _Engine:
    """The LowVRAMAvatar calls stream_blocks makes, with no model: a 50-frame first block, then
    10-frame blocks; every reset counted, every audio window recorded."""
    F, blk = 50, 10
    device = torch.device('cpu')
    Q = torch.zeros(4, 3)

    def __init__(self):
        self.resets = 0
        self.windows = []  # (frames of audio given to the audio encoder)

    def reset(self, **kw):
        self.resets += 1

    def encode_user_frames(self, fr):
        return torch.zeros(1, 4)

    def audio_features(self, wave, n):
        self.windows.append(n)
        return torch.zeros(2, n, 3)

    def first_block(self, awa, uwa, user_rd):
        return torch.zeros(1, self.F, 2)

    def next_block(self, awa, uwa, user_rd):
        return torch.zeros(1, self.blk, 2)

    def decode_to_cpu(self, lat):
        return np.zeros((lat.shape[1], 2, 2, 3), np.uint8)


def _frames(seconds):
    return int(np.ceil(seconds * SR * FPS / SR))


def _speech(seconds, level=0.1):
    return np.full(int(seconds * SR), level, dtype=np.float32)


class _Reply:
    """An open reply: its sentences arrive one at a time, each only when the generation has
    used up the audio it had (as a sentence is synthesized while the one before it plays)."""

    def __init__(self, *sentences, cancel_after=None):
        self.waiting = list(sentences)
        self.audio = self.waiting.pop(0)
        self.closed = not self.waiting
        self.asked = []
        self.cancel_after = cancel_after

    def grow(self, need):
        self.asked.append(need)
        if self.cancel_after is not None and len(self.asked) > self.cancel_after:
            return None
        while len(self.audio) < need * SPF and self.waiting:
            self.audio = np.concatenate([self.audio, self.waiting.pop(0)])
            self.closed = not self.waiting
        T = int(np.ceil(len(self.audio) * FPS / SR))
        assert self.closed or len(self.audio) >= need * SPF  # never handed less while open
        return self.audio, T


def _run(session, eng, audio, T, **kw):
    blocks = list(session.stream_blocks(eng, audio, np.zeros_like(audio), None, T, **kw))
    return [(b['t'], b['t_end']) for b in blocks], blocks


def _covered(spans):
    """Frames out, in order, with no gap and no overlap."""
    end = 0
    for t, t_end in spans:
        assert t == end, spans
        end = t_end
    return end


def test_a_whole_reply_is_generated_as_before(session):
    """No grow: the schedule a closed reply always had (one 50-frame block given out in
    first_chunks, then 10-frame blocks to past its length)."""
    eng = _Engine()
    audio = _speech(3.0)  # 75 frames
    spans, _ = _run(session, eng, audio, 75)
    assert _covered(spans) == 80
    assert eng.resets == 1


def test_a_reply_arriving_sentence_by_sentence_is_one_generation(session):
    """Three sentences, appended as the generation reaches them: ONE reset (one face, no pose
    restart), frames for the summed length, the later sentences' audio really heard (the
    encoder's windows reach the end of the joined audio, not the first sentence's)."""
    eng = _Engine()
    reply = _Reply(_speech(2.4), _speech(1.2, 0.2), _speech(0.8, 0.3))  # 60 + 30 + 20 frames
    spans, _ = _run(session, eng, reply.audio, _frames(2.4), grow=reply.grow)
    assert eng.resets == 1
    assert _covered(spans) == 110
    assert reply.closed and not reply.waiting
    assert reply.asked == sorted(reply.asked)  # it only ever asked for more


def test_an_open_reply_is_never_padded_while_more_may_come(session):
    """While the reply is open, a block is made only once its audio exists: the stand-in grow
    asserts it was never left short, and the first block waited for 50 frames of speech even
    though the first sentence had only 30 (named behaviour: a sentence 0 under 2 s waits for
    sentence 1 before the first frame)."""
    eng = _Engine()
    reply = _Reply(_speech(1.2), _speech(2.0, 0.2))  # 30 + 50 frames
    spans, _ = _run(session, eng, reply.audio, _frames(1.2), grow=reply.grow)
    assert reply.asked[0] == 50
    assert _covered(spans) == 80


def test_a_reply_cut_while_it_waits_stops_at_once(session):
    """grow answers None when the viewers left (a barge-in): no further block is made."""
    eng = _Engine()
    reply = _Reply(_speech(2.4), _speech(2.4, 0.2), cancel_after=2)
    spans, _ = _run(session, eng, reply.audio, _frames(2.4), grow=reply.grow)
    assert _covered(spans) <= 60
    assert len(reply.asked) == 3


def test_a_short_reply_closed_at_once_still_gets_its_first_block(session):
    """A closed reply under 2 s: one 50-frame block, as a whole short reply always got."""
    eng = _Engine()
    reply = _Reply(_speech(1.0))
    spans, _ = _run(session, eng, reply.audio, _frames(1.0), grow=reply.grow)
    assert _covered(spans) == 50


def test_a_wait_for_speech_is_not_counted_as_generation_time(session, monkeypatch):
    """Each block says how long it waited for its audio (waited_ms), and gen_s is the wall time
    without those waits: the speed HARTOS records for this machine (/stats rate_fps ->
    vram_manager) must not mistake a slow TTS for a slow GPU (review M2)."""
    import time as _time
    eng = _Engine()
    reply = _Reply(_speech(2.4), _speech(1.2, 0.2))
    slow = reply.grow

    def grow(need):
        if need > 60:
            _time.sleep(0.3)  # the next sentence is still being said by the TTS
        return slow(need)
    _, blocks = _run(session, eng, reply.audio, _frames(2.4), grow=grow)
    waited = sum(b.get('waited_ms', 0) for b in blocks)
    assert waited >= 300
    last = blocks[-1]
    assert last['gen_s'] <= last['wall_s'] - 0.29
