"""Every long-lived child server HARTOS spawns is bound to this process.

Nunba quits from the tray with ``os._exit(0)``.  On Windows a child outlives
its parent unless it is in a kill-on-close Job Object, so every server below
kept running after Quit, holding its RAM, VRAM and CPU, and the next launch
reused the stale one (HARTOS #141; measured on a 12 GB CPU-only laptop,
2026-10-01).  ``core.child_lifecycle.bind_to_parent`` puts the child in the
process's one job.  The review of #141 (20 and 29 Nov) named the spawns that
were still unbound: llamacpp_manager, the MiniCPM sidecar, diarization and
runtime_manager; the caption server in lightweight_backend is the same case.
The diarization sidecar itself was deleted on main (69cac5a2), so it is
no longer listed.

A source guard, because each of these spawns a real server (llama-server, a
torch sidecar) that a unit test cannot start.  The behaviour of the binding
itself is tested in test_child_lifecycle.py against a real child process.
"""
import ast
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

# file -> the expression each spawn is assigned to
SPAWNS = {
    'integrations/service_tools/gpu_worker.py': 'self._proc',
    'integrations/service_tools/model_lifecycle.py': 'proc',
    'integrations/service_tools/llamacpp_manager.py': 'proc',
    'integrations/service_tools/runtime_manager.py': 'proc',
    'integrations/vision/vision_service.py': 'self._minicpm_process',
    'integrations/vision/lightweight_backend.py': 'self._server_proc',
}


def _popen_assignments(tree):
    """(target source, statement list, index) for each `X = ...Popen(...)`."""
    for node in ast.walk(tree):
        for field in ('body', 'orelse', 'finalbody'):
            stmts = getattr(node, field, None)
            if not isinstance(stmts, list):
                continue
            for i, stmt in enumerate(stmts):
                if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                        and isinstance(stmt.value, ast.Call)
                        and ast.unparse(stmt.value.func).endswith('Popen')):
                    yield ast.unparse(stmt.targets[0]), stmts, i


@pytest.mark.parametrize('path, target', sorted(SPAWNS.items()))
def test_source_guard_the_spawn_is_bound_right_after_popen(path, target):
    tree = ast.parse((REPO / path).read_text(encoding='utf-8'))
    spawns = [(stmts, i) for t, stmts, i in _popen_assignments(tree) if t == target]
    assert spawns, f'{path}: no `{target} = ...Popen(...)` found'
    for stmts, i in spawns:
        following = stmts[i + 1:i + 4]
        bound = any(
            isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)
            and ast.unparse(s.value.func) == 'bind_to_parent'
            and [ast.unparse(a) for a in s.value.args] == [target]
            for s in following)
        assert bound, (f'{path}: `{target} = ...Popen(...)` is not followed by '
                       f'bind_to_parent({target}); the child would outlive Nunba')
