"""A full disk on an idle box must not walk every process.

Live 12-03 (py-spy on the running app): thread compute_optimizer_monitor was
the only active+gil thread, inside snapshot() -> _collect_top_processes ->
iter_processes -> psutil.process_iter, for 10-17 s every ~62-73 s while the
app sat idle.  Every other Python thread (agent turns, the visual poll) froze
for that long.  The cause: C: sat over DISK_HIGH_THRESHOLD, the walk's own
gate opened on ANY breach, and the 60 s cooldown was the only brake.

The walk's only reader is the CPU branch of _suggest_optimizations; the RAM,
swap and disk branches never read top_processes.  So a non-CPU breach walks
for nobody.  These tests drive the real snapshot() with psutil mocked at the
boundary.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from types import SimpleNamespace  # noqa: E402
from unittest.mock import MagicMock, patch  # noqa: E402

import pytest  # noqa: E402

import core.compute_optimizer as co  # noqa: E402


def _psutil(cpu=10.0, ram=50.0, swap=10.0, disk=50.0):
    ps = MagicMock()
    ps.cpu_percent.return_value = cpu
    ps.virtual_memory.return_value = SimpleNamespace(
        percent=ram, used=8 * (1024 ** 3), total=16 * (1024 ** 3))
    ps.swap_memory.return_value = SimpleNamespace(
        percent=swap, total=4 * (1024 ** 3))
    ps.disk_usage.return_value = SimpleNamespace(percent=disk)
    ps.disk_io_counters.return_value = None
    ps.net_io_counters.return_value = None
    proc = MagicMock()
    proc.info = {'pid': 7, 'name': 'hot.exe',
                 'cpu_percent': 55.0, 'memory_percent': 2.0}
    ps.process_iter.return_value = [proc]
    return ps


def _snapshot_with(ps):
    with patch.object(co, '_try_import_psutil', return_value=ps), \
            patch.object(co, 'should_yield_to_user', return_value=False), \
            patch.object(co, '_try_detect_gpu',
                         return_value={'cuda_available': False}):
        return co.ComputeOptimizer().snapshot()


@pytest.mark.parametrize('breach', [
    {'disk': 95.0},   # the live 12-03 case: C: over 90% on an idle app
    {'ram': 95.0},
    {'swap': 95.0},
])
def test_a_breach_that_is_not_cpu_does_not_walk_every_process(breach):
    ps = _psutil(cpu=10.0, **breach)
    snap = _snapshot_with(ps)
    assert ps.process_iter.call_count == 0, (
        "a %s-only breach walked every process; nothing reads that list "
        "unless the CPU is hot" % next(iter(breach)))
    assert snap.top_processes == []


def test_a_cpu_breach_still_walks_and_names_the_hot_process():
    ps = _psutil(cpu=99.0, disk=95.0)
    snap = _snapshot_with(ps)
    assert ps.process_iter.call_count == 1
    assert snap.top_processes and snap.top_processes[0]['name'] == 'hot.exe'
