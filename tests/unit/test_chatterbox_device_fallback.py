"""Chatterbox loads on the device its own torch can use.

RCA 2026-11-29 (installed Nunba, Windows, RTX 2060): the chatterbox_turbo
venv held torch 2.6.0, the CPU-only build PyPI serves on Windows, and
_load_turbo() always asked for device='cuda', so the worker died at startup
with "AssertionError: Torch not compiled with CUDA enabled" -- reproduced by
running gpu_worker with that venv's python.  The engine was then demoted and
never spoke.  The device now comes from gpu_worker.worker_torch_device(),
which asks the worker's own torch.
"""
from __future__ import annotations

import os
import sys
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))


def _fake_torch(cuda: bool):
    torch = types.ModuleType('torch')
    torch.cuda = types.SimpleNamespace(is_available=lambda: cuda)
    return torch


def _fake_chatterbox(calls):
    class _Model:
        @classmethod
        def from_pretrained(cls, device):
            calls.append(device)
            return cls()

    pkg = types.ModuleType('chatterbox')
    turbo = types.ModuleType('chatterbox.tts_turbo')
    turbo.ChatterboxTurboTTS = _Model
    tts = types.ModuleType('chatterbox.tts')
    tts.ChatterboxMultilingualTTS = _Model
    return {'chatterbox': pkg, 'chatterbox.tts_turbo': turbo, 'chatterbox.tts': tts}


def _fake_safetensors():
    st = types.ModuleType('safetensors')
    st_torch = types.ModuleType('safetensors.torch')
    st_torch.load_file = lambda path, device=None: {}
    st.torch = st_torch
    return {'safetensors': st, 'safetensors.torch': st_torch}


@pytest.mark.parametrize('cuda, expected', [(False, 'cpu'), (True, 'cuda')])
def test_worker_torch_device_follows_the_workers_torch(monkeypatch, cuda, expected):
    monkeypatch.setitem(sys.modules, 'torch', _fake_torch(cuda))
    from integrations.service_tools.gpu_worker import worker_torch_device
    assert worker_torch_device() == expected


def test_worker_torch_device_without_torch_is_cpu(monkeypatch):
    monkeypatch.setitem(sys.modules, 'torch', None)  # import torch -> ImportError
    from integrations.service_tools.gpu_worker import worker_torch_device
    assert worker_torch_device() == 'cpu'


@pytest.mark.parametrize('loader', ['_load_turbo', '_load_ml'])
@pytest.mark.parametrize('cuda, expected', [(False, 'cpu'), (True, 'cuda')])
def test_chatterbox_loads_on_the_device_torch_can_use(monkeypatch, loader, cuda, expected):
    calls = []
    monkeypatch.setitem(sys.modules, 'torch', _fake_torch(cuda))
    for name, mod in {**_fake_chatterbox(calls), **_fake_safetensors()}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    from integrations.service_tools import chatterbox_tool
    getattr(chatterbox_tool, loader)()
    assert calls == [expected]


def test_synth_reports_the_device_the_model_is_on(monkeypatch, tmp_path):
    from integrations.service_tools import chatterbox_tool

    class _Model:
        sr = 24000
        device = 'cpu'

        def generate(self, text, **kw):
            return 'wav'

    monkeypatch.setattr(chatterbox_tool, '_save_wav_with_padding', lambda wav, sr, out: 1.0)
    out = str(tmp_path / 'o.wav')
    assert chatterbox_tool._synthesize_turbo(_Model(), {'text': 'hi', 'output_path': out})['device'] == 'cpu'
    assert chatterbox_tool._synthesize_ml(_Model(), {'text': 'hi', 'output_path': out})['device'] == 'cpu'
