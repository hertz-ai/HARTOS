"""An agent's idle face is not mute: its clip is made over quiet breathing with a sigh now and then,
not over 60 s of zeros.  Owner 12-02: "we can add some sounds so that the agnet need not be fully
idle in idle video"; "just create an audio with some sighs and feeble audio and replace the silent
audio that gets sent"."""
import math
import os
import wave
from array import array

from tests.unit.test_an_avatar_gets_its_idle_face import (  # noqa: F401 (fixtures)
    _sidecar, _warm_ready, clean_job, idle, out, portrait)

RATE = 16000
WIN = RATE // 10  # 100 ms


def _samples(path):
    with wave.open(str(path), 'rb') as w:
        shape = (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes())
        return shape, array('h', w.readframes(w.getnframes()))


def _levels(data):
    """The loudest sample of each 100 ms."""
    return [max(abs(s) for s in data[i:i + WIN]) for i in range(0, len(data), WIN)]


def _dbfs(amplitude):
    return 20 * math.log10(max(amplitude, 1) / 32768)


def _breaths(levels, peak):
    """Each stretch where the level rises from quiet to audible: its loudest 100 ms."""
    quiet, loud = peak / 20, peak / 6
    found, now = [], None
    for lv in levels:
        if now is None and lv > loud:
            now = lv
        elif now is not None:
            now = max(now, lv)
            if lv < quiet:
                found.append(now)
                now = None
    return found + ([now] if now is not None else [])


def test_the_idle_sound_is_sixty_seconds_at_the_engines_rate_written_once(out):
    path = idle._idle_sound()
    shape, _ = _samples(path)
    assert shape == (1, 2, RATE, idle.IDLE_SECONDS * RATE) and idle.IDLE_SECONDS == 60
    before = os.stat(path).st_mtime_ns
    assert idle._idle_sound() == path and os.stat(path).st_mtime_ns == before
    assert path.parent == out.parent  # an input beside the output folder, never served


def test_the_idle_sound_breathes_and_sighs_feebly(out):
    _, data = _samples(idle._idle_sound())
    levels = _levels(data)
    peak = max(levels)
    assert -45 < _dbfs(peak) < -20  # heard when listened for; never louder than a whisper
    breaths = _breaths(levels, peak)
    assert 8 <= len(breaths) <= 25, breaths  # a resting breath every few seconds, not a hiss
    typical = sorted(breaths)[len(breaths) // 2]
    sighs = [b for b in breaths if b >= 1.6 * typical]
    assert 2 <= len(sighs) < len(breaths) / 2, (typical, breaths)  # a sigh now and then
    # quiet at both ends, so the clip loops with no click
    assert levels[0] < peak / 20 and levels[-1] < peak / 20


def test_a_clip_and_a_warm_session_send_the_idle_sound(out, portrait, monkeypatch):
    posted = _sidecar(monkeypatch, out)
    assert idle.make_clip(7, 4321) is not None
    assert posted[0]['audio_url'] == idle._idle_sound().resolve().as_uri()
    posted.clear()
    _warm_ready(monkeypatch)
    assert idle.warm_session(7, 4321) is True
    assert posted[0]['audio_url'] == idle._idle_sound(idle.WARM_SECONDS).resolve().as_uri()
    _, warm = _samples(idle._idle_sound(idle.WARM_SECONDS))
    assert len(warm) == idle.WARM_SECONDS * RATE


def test_a_clip_made_over_the_old_silence_is_made_again_and_replaces_it(out, portrait, monkeypatch):
    """Every agent's clip made before this was made over zeros, under the portrait's name alone;
    it is never served (build #40 W40: an older render drifts), and removed when the new one is kept."""
    silent = out / f'idle_7_{os.stat(portrait).st_mtime_ns}.mp4'
    silent.write_bytes(b'silent')
    assert idle.stored_clip(7) is None
    posted = _sidecar(monkeypatch, out)
    got = idle.make_clip(7, 4321)
    assert posted and got is not None and got != silent and got.read_bytes() == b'idle-face'
    assert not silent.exists() and idle.stored_clip(7) == got
    assert idle.make_clip(7, 4321) == got and len(posted) == 1  # kept: not made a third time
