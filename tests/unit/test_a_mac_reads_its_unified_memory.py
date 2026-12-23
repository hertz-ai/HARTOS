"""A Mac's GPU reading is its unified memory, not the all-zero reading.

THE LIVE FAILURE THIS ENCODES (2026-11-17, Nunba on an M4 16 GB):

    Dynamic context size: 4096 (VRAM free=0.000GiB ...)
    llama 400: request (4288 tokens) exceeds the available context (4096 tokens)

A Mac has neither nvidia-smi nor rocm-smi, so _probe_gpu latched the
"no vendor tools" all-zero reading and returned before its own macOS Metal
branch, which reads psutil for exactly this case.  free_gb was 0.0 on every
Mac.  Review of Nunba #76 (29 Nov): fix it here, once, not with a second
reader in Nunba.
"""

import sys
from types import SimpleNamespace
from unittest.mock import patch

import integrations.service_tools.vram_manager  # noqa: F401

vm = sys.modules['integrations.service_tools.vram_manager']

GIB = 1024 ** 3


def _manager():
    mgr = vm.VRAMManager.__new__(vm.VRAMManager)
    mgr._gpu_info = None
    mgr._vendor_tools_absent = None
    return mgr


def _probe(platform):
    mgr = _manager()
    memory = SimpleNamespace(total=16 * GIB, available=9 * GIB)
    with patch.object(vm.sys, 'platform', platform), \
            patch('shutil.which', return_value=None), \
            patch('psutil.virtual_memory', return_value=memory), \
            patch('core.subprocess_safe.run_bounded') as run:
        info = mgr._probe_gpu()
    return mgr, info, run


def test_a_mac_without_vendor_tools_reads_its_unified_memory():
    mgr, info, run = _probe('darwin')
    assert info['metal_available'] is True
    assert info['total_gb'] == 16.0
    assert info['free_gb'] == 9.0
    assert info['cuda_available'] is False
    assert mgr._gpu_info is info
    run.assert_not_called()          # still no vendor probe on a Mac


def test_a_linux_or_windows_host_without_vendor_tools_still_reads_zero():
    for platform in ('linux', 'win32'):
        mgr, info, run = _probe(platform)
        assert info['free_gb'] == 0.0 and info['total_gb'] == 0.0, platform
        assert not info.get('metal_available'), platform
        run.assert_not_called()


# ── the fit check counts a Mac's one pool once (review of #178) ─────────
# With the Metal reading, the orchestrator passed psutil's available RAM as
# both the GPU's free memory and free system RAM, and gguf_fits_gpu checks a
# MoE's experts against the second (or adds the two): a Mac with 9 GB
# available was told a 4 GB attention + 8 GB experts MoE fits on the GPU.

from integrations.service_tools.model_catalog import (  # noqa: E402
    ModelEntry, gguf_fits_gpu)


def _moe(vram_gb=4.0, ram_gb=8.0):
    return ModelEntry(id='moe-4-8', name='MoE 4+8', model_type='llm',
                      backend='llama.cpp', vram_gb=vram_gb, ram_gb=ram_gb,
                      supports_cpu=False, capabilities={'moe': True})


def _mac_compute_state(available_gb=9.0):
    from integrations.service_tools.model_orchestrator import ModelOrchestrator
    orch = ModelOrchestrator.__new__(ModelOrchestrator)
    mgr, info, _run = _probe('darwin')      # the real Metal reading
    memory = SimpleNamespace(total=16 * GIB, available=available_gb * GIB)
    with patch.object(vm, 'vram_manager', mgr), \
            patch('psutil.virtual_memory', return_value=memory), \
            patch.object(mgr, 'detect_gpu', return_value=info), \
            patch.object(mgr, 'get_free_vram', return_value=available_gb), \
            patch.object(mgr, 'get_allocations_display', return_value={}):
        return orch._get_compute_state()


def test_a_mac_reports_one_pool():
    cs = _mac_compute_state(9.0)
    assert cs['gpu_type'] == 'metal' and cs['gpu_available']
    assert cs['unified_memory'] is True
    assert cs['vram_free_gb'] == 9.0 and cs['ram_free_gb'] == 9.0


def test_a_4_plus_8_gb_moe_is_refused_on_9_gb_of_unified_memory():
    cs = _mac_compute_state(9.0)
    fit = _moe().matches_compute(cs['vram_free_gb'], cs['ram_free_gb'],
                                 cs['gpu_available'], cs['unified_memory'])
    assert fit != 'gpu', fit
    assert not gguf_fits_gpu(9.0, 9.0, gpu_available=True, moe=True,
                             vram_need_gb=4.0, ram_need_gb=8.0,
                             unified_memory=True)
    # Before the file is read (split unknown): 12 GB whole, not 9 + 9.
    assert not gguf_fits_gpu(9.0, 9.0, gpu_available=True, moe=True,
                             whole_need_gb=12.0, unified_memory=True)


def test_it_fits_once_the_one_pool_holds_both():
    cs = _mac_compute_state(12.5)
    assert _moe().matches_compute(cs['vram_free_gb'], cs['ram_free_gb'],
                                  cs['gpu_available'],
                                  cs['unified_memory']) == 'gpu'


def test_a_dense_model_on_a_mac_is_judged_as_before():
    assert gguf_fits_gpu(9.0, 9.0, gpu_available=True, moe=False,
                         vram_need_gb=8.0, ram_need_gb=8.0,
                         unified_memory=True)


def test_a_card_with_its_own_vram_still_uses_both_pools():
    """CUDA: attention in VRAM, experts in system RAM, as before."""
    assert gguf_fits_gpu(9.0, 9.0, gpu_available=True, moe=True,
                         vram_need_gb=4.0, ram_need_gb=8.0)
    assert _moe().matches_compute(9.0, 9.0, True) == 'gpu'
