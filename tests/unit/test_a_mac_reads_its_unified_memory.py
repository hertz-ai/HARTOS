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
