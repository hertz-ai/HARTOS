"""requires_drawtext skips a test on an ffmpeg that cannot draw text.

CI's distro ffmpeg has no libfreetype, so the end-card test that draws real
text died with ``Filter not found`` instead of skipping the way requires_ffmpeg
skips for no binary.  core.media_bin.ffmpeg_filters is the one place that
knows which filters a binary has; the marker asks it.
"""
import pytest

from core import media_bin
from tests.unit import reel_media_fixtures as fx


@pytest.fixture
def with_ffmpeg(monkeypatch):
    monkeypatch.setattr(fx, 'ffmpeg_available', lambda: True)


def test_a_binary_with_drawtext_is_available(with_ffmpeg, monkeypatch):
    monkeypatch.setattr(media_bin, 'ffmpeg_filters', lambda: frozenset({'scale', 'drawtext'}))
    assert fx.drawtext_available() is True


def test_a_binary_without_drawtext_is_not_available(with_ffmpeg, monkeypatch):
    monkeypatch.setattr(media_bin, 'ffmpeg_filters', lambda: frozenset({'scale', 'concat'}))
    assert fx.drawtext_available() is False


def test_no_binary_is_not_available_and_lists_nothing(monkeypatch):
    monkeypatch.setattr(fx, 'ffmpeg_available', lambda: False)

    def _boom():
        raise AssertionError('must not run ffmpeg when there is none')
    monkeypatch.setattr(media_bin, 'ffmpeg_filters', _boom)
    assert fx.drawtext_available() is False


def test_a_failed_listing_is_not_available(with_ffmpeg, monkeypatch):
    def _fail():
        raise media_bin.FFmpegFailed('ffmpeg -filters failed')
    monkeypatch.setattr(media_bin, 'ffmpeg_filters', _fail)
    assert fx.drawtext_available() is False


def test_the_marker_asks_for_the_filter_render_draws_with(with_ffmpeg, monkeypatch):
    # Sathish, 22 Dec: render names the filter (render.TEXT_FILTER); the marker
    # asks for that name, not its own copy of it.
    from integrations.reel_studio.media import render
    monkeypatch.setattr(render, 'TEXT_FILTER', 'drawtext_renamed')
    monkeypatch.setattr(media_bin, 'ffmpeg_filters',
                        lambda: frozenset({'scale', 'drawtext_renamed'}))
    assert fx.drawtext_available() is True


def test_importing_the_fixtures_declares_render_s_filter():
    # The fixtures pick an ffmpeg at import (requires_ffmpeg, requires_drawtext).
    # Importing them alone, in a fresh process, must already have declared the
    # filter render draws text with, so that pick passes over an ffmpeg without
    # it (Linux imageio-ffmpeg 7.0.2) for one that has it, as production does.
    import os
    import subprocess
    import sys

    from integrations.reel_studio.media import render
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    probe = ('from tests.unit import reel_media_fixtures  # noqa: F401\n'
             'from core import media_bin\n'
             'print("declared:" + ",".join(sorted(media_bin._needed)))')
    done = subprocess.run([sys.executable, '-c', probe], cwd=repo, capture_output=True,
                          text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    line = [ln for ln in done.stdout.splitlines() if ln.startswith('declared:')]
    assert line, done.stdout[-2000:]
    declared = line[-1][len('declared:'):].split(',')
    assert render.TEXT_FILTER in declared
