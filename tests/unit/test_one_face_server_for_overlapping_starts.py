"""Two starts of the face's sidecar at the same moment bring up ONE server.

The face's reply path sets the face up through ModelOrchestrator.load (fold review F-D3-1,
383d1afd1), whose generic loader started the sidecar with RuntimeToolManager.setup_tool.  The
setup route (POST /api/tools/avatarforcing/setup) starts it with setup_tool_async, whose per-tool
Future is the one thing that joins overlapping setups: _start_sidecar checks _is_server_alive and
then spawns, and registers the port only after the child announces it.  So a face reply and the
route at the same moment spawned TWO servers; RTM kept the second, and the first ran on untracked,
holding GPU memory on an 8 GB card (rv_36c0, verdict_383d1afd.md, probe_383d_overlap.py: 2
servers; the route twice: 1).

Real here: avatarforcing_tool._start_setup / _begin_load, ModelOrchestrator.load / _dispatch_load
/ _load_generic, RuntimeToolManager.setup_tool / setup_tool_async / _start_sidecar and its port
read and listen wait.  Stood in, boundaries only (as the probe): the consent and enable flag, the
download, the GPU readings, the compute state, the VRAM ledger, the Python resolver, tool
registration, hooks, and subprocess.Popen (a child that listens on a real localhost port and
announces PORT= after a delay, as a sidecar does before its heavy imports).
"""
import importlib
import socket
import sys
import threading
import time

import pytest

rm = importlib.import_module('integrations.service_tools.runtime_manager')
mo = importlib.import_module('integrations.service_tools.model_orchestrator')
mc = importlib.import_module('integrations.service_tools.model_catalog')
ma = importlib.import_module('integrations.service_tools.media_agent')
af = importlib.import_module('integrations.service_tools.avatarforcing_tool')

TOOL = 'avatarforcing'


class _Pipe:
    def __init__(self, first=None, delay=0.0):
        self._first, self._delay = first, delay

    def readline(self):
        if self._first is not None:
            time.sleep(self._delay)
            line, self._first = self._first, None
            return line
        time.sleep(0.05)
        return ''

    def read(self):
        return ''

    def close(self):
        pass


@pytest.fixture
def node(tmp_path, monkeypatch):
    """The real RTM singleton and a real orchestrator, with only the boundaries stood in."""
    spawned = []

    class FakeSidecar:
        def __init__(self, args, **kw):
            self.sock = socket.socket()
            self.sock.bind(('127.0.0.1', 0))
            self.sock.listen(8)
            self.port = self.sock.getsockname()[1]
            self.pid = 40000 + len(spawned)
            self.returncode = None
            self.stdout = _Pipe(f'PORT={self.port}\n', delay=1.0)
            self.stderr = _Pipe()
            spawned.append(self)

        def poll(self):
            return None

        def kill(self):
            self.sock.close()

        terminate = kill

        def wait(self, timeout=None):
            return 0

    rtm = rm.runtime_tool_manager
    for name, value in {
        'tool_enabled': lambda t: True,
        'ask_tool_consent': lambda t: 'granted',
        '_resolve_python_for': lambda t: sys.executable,
        '_register_tool_at_port': lambda t, p: None,
        '_notify_hooks': lambda *a, **k: None,
        '_processes': {}, '_ports': {}, '_setups': {},
    }.items():
        monkeypatch.setattr(rtm, name, value)
    monkeypatch.setattr(rtm.storage, 'is_downloaded', lambda t: True)
    monkeypatch.setattr(rtm.storage, 'get_tool_dir', lambda t: tmp_path / t)
    for name, value in {
        'suggest_offload_mode': lambda t, need=None: 'gpu',
        'can_fit': lambda t: True,
        'allocate': lambda t: True,
        'detect_gpu': lambda *a, **k: {'cuda_available': True},
    }.items():
        monkeypatch.setattr(rtm.vram, name, value)
    monkeypatch.setattr(rm, '_git_prepare', lambda *a, **k: None)
    monkeypatch.setattr(rm.subprocess, 'Popen', FakeSidecar)
    cat = mc.ModelCatalog(catalog_path=str(tmp_path / 'model_catalog.json'))
    ma.populate_videogen_catalog(cat)
    orch = mo.ModelOrchestrator(catalog=cat)
    orch._get_compute_state = lambda: {'vram_free_gb': 8.0, 'ram_free_gb': 16.0,
                                       'gpu_available': True}
    orch._register_vram = lambda e, f: True
    orch._register_lifecycle = lambda e: None
    orch._register_service_tool = lambda e: None
    orch._release_vram = lambda e: None
    monkeypatch.setattr(mo, '_orchestrator_instance', orch)
    monkeypatch.setattr(mc, 'get_catalog', lambda: cat)
    monkeypatch.setattr(af, '_warm_when_ready', lambda rtm_, port, aid: None)
    monkeypatch.setattr(af, '_setup', {'future': None, 'started_at': 0.0, 'failed': False})
    yield rtm, spawned
    rtm.vram.start_ended(af.TOOL)  # the patched warm never ends the setup's start mark
    for child in spawned:
        child.kill()


def _together(a, b):
    out = {}
    threads = [threading.Thread(target=lambda k=k, f=f: out.__setitem__(k, f()))
               for k, f in (('a', a), ('b', b))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return out


def test_a_face_reply_and_the_setup_route_at_once_start_one_server(node):
    rtm, spawned = node

    def face_reply():
        af._start_setup(rtm, 'r1', 7)
        return af._setup['future'].result(timeout=25)

    def setup_route():  # POST /api/tools/avatarforcing/setup (hart_intelligence_entry)
        return rtm.setup_tool_async(TOOL).result(timeout=25)

    out = _together(face_reply, setup_route)
    assert len(spawned) == 1, [c.port for c in spawned]
    assert rtm._ports.get(TOOL) == spawned[0].port  # the one server is the one RTM tracks
    assert out['a'] is not None and out['b'].get('running') is True  # both callers were served
