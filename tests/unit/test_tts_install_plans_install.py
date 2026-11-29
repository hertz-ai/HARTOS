"""The NeuTTS Air and XTTS-v2 install plans, as measured to install.

Measured 2026-11-29 with the installed Nunba app's python-embed (3.12,
Windows), driving Nunba's tts.backend_venv.install_into_venv into scratch
venvs:

- neutts_air: PyPI has only an sdist of llama-cpp-python, so pip compiled it
  (long-path failure, then an unimportable scikit-build-core backend, then a
  C++ toolchain would be needed).  The project's prebuilt CPU wheel, put
  first, is taken instead.  neutts -> torchtune 0.6.1 imports
  torchao.dtypes.nf4tensor, which torchao 0.18 removed.
- xtts_v2: coqui-tts 0.28.0 does not depend on torch; from PyTorch 2.9 it
  needs torchcodec (its `codec` extra); TTS.api imports `six`.

These tests read the plans from ENGINE_REGISTRY, the dict Nunba's installer
reads, and parse every entry the way pip does (packaging.requirements).
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

packaging_req = pytest.importorskip('packaging.requirements')
Requirement = packaging_req.Requirement

from integrations.channels.media.tts_router import (  # noqa: E402
    ENGINE_REGISTRY,
    _LLAMA_CPP_PREBUILT_WHEEL,
)


def _reqs(engine_id):
    return [Requirement(spec) for spec in ENGINE_REGISTRY[engine_id].pip_install_plan]


def _by_name(engine_id):
    return {r.name: r for r in _reqs(engine_id)}


@pytest.mark.parametrize('engine_id', sorted(ENGINE_REGISTRY))
def test_every_plan_entry_is_a_requirement_pip_can_parse(engine_id):
    for spec in ENGINE_REGISTRY[engine_id].pip_install_plan:
        Requirement(spec)  # raises InvalidRequirement on a malformed entry


class TestNeuttsAir:
    def test_prebuilt_llama_cpp_wheel_comes_before_neutts(self):
        names = [r.name for r in _reqs('neutts_air')]
        assert names.index('llama-cpp-python') < names.index('neutts')

    def test_the_wheel_is_a_direct_url_limited_to_its_interpreter(self):
        req = Requirement(_LLAMA_CPP_PREBUILT_WHEEL)
        assert req.name == 'llama-cpp-python'
        assert req.url.endswith('-cp312-cp312-win_amd64.whl')
        assert req.marker.evaluate({'sys_platform': 'win32', 'python_version': '3.12'})
        assert not req.marker.evaluate({'sys_platform': 'linux', 'python_version': '3.12'})
        assert not req.marker.evaluate({'sys_platform': 'win32', 'python_version': '3.13'})

    def test_torchao_is_held_below_018_before_neutts(self):
        reqs = _by_name('neutts_air')
        assert '0.17.0' in reqs['torchao'].specifier
        assert '0.18.0' not in reqs['torchao'].specifier
        names = [r.name for r in _reqs('neutts_air')]
        assert names.index('torchao') < names.index('neutts')

    def test_neutts_keeps_its_all_extra(self):
        assert _by_name('neutts_air')['neutts'].extras == {'all'}


class TestXttsV2:
    def test_torch_and_torchaudio_come_before_coqui_tts(self):
        names = [r.name for r in _reqs('xtts_v2')]
        assert names.index('torch') < names.index('coqui-tts')
        assert names.index('torchaudio') < names.index('coqui-tts')

    def test_coqui_tts_takes_its_codec_extra(self):
        assert _by_name('xtts_v2')['coqui-tts'].extras == {'codec'}

    def test_six_is_installed(self):
        assert 'six' in _by_name('xtts_v2')
