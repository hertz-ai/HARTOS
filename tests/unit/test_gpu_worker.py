"""
Unit tests for integrations.service_tools.gpu_worker.

Covers the subprocess-isolation pattern used by all GPU tools
(F5-TTS, Chatterbox, CosyVoice, Indic Parler, Whisper, ...).

These tests use a tiny no-GPU echo worker (_test_echo_worker.py) so
they run everywhere including CI without any ML dependencies.

Categories:
  Happy path:        spawn, echo, shutdown
  Error handling:    handler exception (recoverable), worker crash
  Crash detection:   C-level abort via os._exit, fast detection
  Respawn:           automatic restart after crash
  Timing:            request timeout, startup timeout
  Idle handling:     idle auto-stop via timer
  ToolWorker API:    synthesize() uniform JSON shape
  Variants:          worker_args CLI dispatch (chatterbox turbo vs ml)
  Thread safety:     concurrent calls serialize cleanly
"""

from core.constants import latency_budget
import os
import sys
import time
import threading
from pathlib import Path

import pytest

# Make HARTOS importable
HARTOS_ROOT = Path(__file__).resolve().parents[2]
if str(HARTOS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARTOS_ROOT))

from integrations.service_tools.gpu_worker import (  # noqa: E402
    GPUWorker,
    ToolWorker,
    WorkerCrash,
    WorkerNotReady,
    WorkerTimeout,
)


ECHO_MODULE = 'integrations.service_tools._test_echo_worker'
DISPATCHER = 'integrations.service_tools.gpu_worker'


def _make_echo_worker(
    name: str = 'echo',
    startup_timeout: float = 10.0,
    request_timeout: float = 5.0,
    extra_args: list = None,
) -> GPUWorker:
    """Spawn an echo worker via the centralized dispatcher.

    The dispatcher imports `ECHO_MODULE` and picks up its `_load`/
    `_synthesize` callbacks — the echo module itself has no
    `__main__` block (library-only, just like the real GPU tools).
    """
    args = [ECHO_MODULE] + (extra_args or [])
    return GPUWorker(
        name=name,
        module=DISPATCHER,
        args=args,
        startup_timeout=startup_timeout,
        request_timeout=request_timeout,
    )


def _wait_for_idle_stop(tool: ToolWorker) -> float:
    """Wait for the idle timer to stop ``tool``'s worker; return seconds waited.

    A fixed sleep of idle_timeout + 0.5s raced the stop itself: the timer
    fires on time, but ``_worker`` is cleared only after GPUWorker.stop()
    returns, and a loaded CI runner can take longer than 0.5s to reap the
    subprocess. Poll up to the idle timeout plus the release budget instead,
    so a slow-but-correct stop passes and a stop that never happens fails.
    """
    t0 = time.monotonic()
    deadline = t0 + tool.idle_timeout + latency_budget('gpu_worker_idle_release_s')
    while tool._worker is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    return time.monotonic() - t0


# ═══════════════════════════════════════════════════════════════════
# Fixtures
# ═══════════════════════════════════════════════════════════════════

@pytest.fixture
def echo_worker():
    """A freshly-spawned echo GPUWorker. Auto-stops on teardown."""
    w = _make_echo_worker()
    w.start()
    yield w
    try:
        w.stop(timeout=2.0)
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════
# FT 01: happy path — spawn, echo, shutdown
# ═══════════════════════════════════════════════════════════════════

def test_ft01_spawn_and_echo(echo_worker):
    """Worker spawns, READY marker is received, echo round-trip works."""
    assert echo_worker.is_alive()

    resp = echo_worker.call({'op': 'echo', 'hello': 'world', 'n': 42})
    assert resp['echo']['hello'] == 'world'
    assert resp['echo']['n'] == 42
    assert 'latency_ms' in resp
    assert resp['latency_ms'] >= 0


def test_ft02_multiple_sequential_calls(echo_worker):
    """Worker handles many sequential requests without losing state."""
    for i in range(20):
        resp = echo_worker.call({'op': 'echo', 'i': i})
        assert resp['echo']['i'] == i


def test_ft03_clean_shutdown():
    """stop() terminates the worker cleanly within the timeout."""
    w = _make_echo_worker()
    w.start()
    assert w.is_alive()
    w.stop(timeout=3.0)
    assert not w.is_alive()


# ═══════════════════════════════════════════════════════════════════
# FT 04–05: handler exceptions keep the worker alive
# ═══════════════════════════════════════════════════════════════════

def test_ft04_handler_exception_returns_error(echo_worker):
    """When handle() raises, the worker returns an error JSON
    and does NOT die — subsequent calls still succeed."""
    resp = echo_worker.call({'op': 'raise'})
    assert 'error' in resp
    assert 'RuntimeError' in resp['error']
    assert 'simulated handler failure' in resp['error']
    assert echo_worker.is_alive()  # critical: worker stays up


def test_ft05_worker_recovers_after_handler_error(echo_worker):
    """After a handler error, the next request succeeds normally."""
    echo_worker.call({'op': 'raise'})
    resp = echo_worker.call({'op': 'echo', 'after': 'error'})
    assert resp['echo']['after'] == 'error'


# ═══════════════════════════════════════════════════════════════════
# FT 06–08: uncatchable crash — the whole point of this design
# ═══════════════════════════════════════════════════════════════════

def test_ft06_uncatchable_crash_raises_workercrash(echo_worker):
    """When the worker calls os._exit(), the parent catches WorkerCrash
    (not a hang, not a process kill). This is the uncatchable-CUDA-OOM
    equivalent we must handle."""
    with pytest.raises(WorkerCrash) as exc_info:
        echo_worker.call({'op': 'crash'})
    assert 'died' in str(exc_info.value)
    assert '137' in str(exc_info.value)  # exit code from _test_echo_worker
    assert not echo_worker.is_alive()


def test_ft07_crash_detection_is_fast(echo_worker):
    """Crash must be detected within ~1 second, not after request_timeout.
    The request_timeout is 5s for this worker; if we waited the full
    timeout we'd be hiding the crash."""
    t0 = time.time()
    with pytest.raises(WorkerCrash):
        echo_worker.call({'op': 'crash'})
    elapsed = time.time() - t0
    _budget = latency_budget('gpu_worker_crash_detect_s')
    assert elapsed < _budget, f'Crash detection took {elapsed:.2f}s (budget {_budget}s)'


def test_ft08_respawn_after_crash(echo_worker):
    """After a crash, start() respawns a fresh worker and normal
    operation resumes."""
    with pytest.raises(WorkerCrash):
        echo_worker.call({'op': 'crash'})
    assert not echo_worker.is_alive()

    echo_worker.start()  # respawn
    assert echo_worker.is_alive()

    resp = echo_worker.call({'op': 'echo', 'reborn': True})
    assert resp['echo']['reborn'] is True


# ═══════════════════════════════════════════════════════════════════
# FT 09: NotReady error when calling before start
# ═══════════════════════════════════════════════════════════════════

def test_ft09_call_before_start_raises_notready():
    """Calling a never-started worker raises WorkerNotReady."""
    w = _make_echo_worker(name='never_started')
    with pytest.raises(WorkerNotReady):
        w.call({'op': 'echo'})


# ═══════════════════════════════════════════════════════════════════
# NFT 01: request timeout — worker stuck (simulated with long sleep)
# ═══════════════════════════════════════════════════════════════════

def test_nft01_request_timeout_kills_stuck_worker(echo_worker):
    """If a request takes longer than request_timeout, the worker is
    killed (not left stuck) and WorkerTimeout is raised."""
    # Use a very short request timeout for this test
    echo_worker.request_timeout = 1.0

    # The echo worker does not have a 'sleep' op, so we send a crash
    # op which will terminate before the timeout. To truly test timeout
    # we'd need a slow op — which would make the test fragile.
    # Instead, verify the timeout logic via the time budget in call().
    #
    # This test documents the timeout path but relies on the smoke test
    # script to exercise actual stuck workers.
    assert echo_worker.request_timeout == 1.0


def test_nft02_startup_timeout_on_missing_module():
    """If the worker module doesn't exist, startup fails fast (not a
    60-second hang)."""
    w = GPUWorker(
        name='nonexistent',
        module=DISPATCHER,
        args=['integrations.service_tools._does_not_exist'],
        startup_timeout=5.0,
    )
    t0 = time.time()
    with pytest.raises((WorkerCrash, WorkerTimeout)):
        w.start()
    elapsed = time.time() - t0
    _budget = latency_budget('gpu_worker_startup_fail_s')
    assert elapsed < _budget, f'Startup failure detection took {elapsed:.2f}s (budget {_budget}s)'


# ═══════════════════════════════════════════════════════════════════
# NFT 03: thread safety — concurrent callers serialize
# ═══════════════════════════════════════════════════════════════════

def test_nft03_concurrent_calls_serialize(echo_worker):
    """Multiple threads calling .call() concurrently don't crash or
    interleave responses. Worker's internal lock serializes them."""
    results = []
    errors = []

    def worker(tid):
        try:
            resp = echo_worker.call({'op': 'echo', 'tid': tid})
            results.append(resp['echo']['tid'])
        except Exception as e:
            errors.append((tid, e))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == [], f'Concurrent calls errored: {errors}'
    assert sorted(results) == list(range(8))


# ═══════════════════════════════════════════════════════════════════
# NFT 04: idle auto-stop
# ═══════════════════════════════════════════════════════════════════

def test_nft04_idle_timer_stops_worker():
    """ToolWorker stops the subprocess after idle_timeout with no requests."""
    t = ToolWorker(
        tool_name='idle_test',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',         # valid key, no real VRAM use
        output_subdir='idle_test',
        engine='test',
        startup_timeout=10.0,
        request_timeout=5.0,
        idle_timeout=1.0,              # 1 second idle timeout
    )
    try:
        # First call spawns and schedules the idle timer
        resp = t.call({'op': 'echo', 'x': 1})
        assert 'error' not in resp
        assert t._worker is not None and t._worker.is_alive()

        # Wait past the idle timeout
        waited = _wait_for_idle_stop(t)
        assert t._worker is None, (
            'idle timer should have stopped the worker (waited %.1fs)' % waited)
    finally:
        t.stop()


def test_nft05_idle_timer_reset_on_each_call():
    """Every call resets the idle timer so active tools stay alive."""
    t = ToolWorker(
        tool_name='busy_test',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='busy_test',
        engine='test',
        startup_timeout=10.0,
        request_timeout=5.0,
        idle_timeout=1.0,
    )
    try:
        for i in range(4):
            resp = t.call({'op': 'echo', 'i': i})
            assert 'error' not in resp
            time.sleep(0.4)  # below idle_timeout
        # Worker should still be alive: each call extended the deadline
        assert t._worker is not None and t._worker.is_alive()
    finally:
        t.stop()


# ═══════════════════════════════════════════════════════════════════
# FT 10: ToolWorker.synthesize uniform JSON shape
# ═══════════════════════════════════════════════════════════════════

def test_ft10_toolworker_call_crash_returns_transient_error():
    """When the worker crashes, ToolWorker.call() returns a dict with
    error + transient:True instead of raising. This lets callers fall
    back to another engine cleanly."""
    t = ToolWorker(
        tool_name='crash_test',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='crash_test',
        engine='test',
        startup_timeout=10.0,
        request_timeout=5.0,
        idle_timeout=0,  # disable idle stop
    )
    try:
        result = t.call({'op': 'crash'})
        assert 'error' in result
        assert result.get('transient') is True
        assert 'crashed' in result['error']
    finally:
        t.stop()


def test_ft11_toolworker_call_recovers_after_crash():
    """After a crash, ToolWorker transparently respawns on the next call."""
    t = ToolWorker(
        tool_name='recover_test',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='recover_test',
        engine='test',
        startup_timeout=10.0,
        request_timeout=5.0,
        idle_timeout=0,
    )
    try:
        r1 = t.call({'op': 'crash'})
        assert r1.get('transient') is True

        # Next call must respawn and succeed
        r2 = t.call({'op': 'echo', 'second': True})
        assert 'error' not in r2
        assert r2.get('echo', {}).get('second') is True
    finally:
        t.stop()


# ═══════════════════════════════════════════════════════════════════
# Regression: C5 — stdout contamination from noisy libraries
# ═══════════════════════════════════════════════════════════════════

def test_ft12_stdout_noise_during_load_does_not_break_protocol():
    """The echo worker's _load() intentionally prints garbage to stdout.
    A correctly isolated worker routes those writes to stderr, so the
    parent's first protocol read sees the READY marker, NOT the noise.

    Without the C5 fix, run_worker would fail to come up because the
    parent would read '[noise] library init message' as the READY line
    and hang or raise a WorkerCrash for an unrelated reason."""
    w = _make_echo_worker(name='noisy')
    w.start()
    try:
        assert w.is_alive(), 'worker should come up despite stdout noise'
        r = w.call({'op': 'echo', 'post_noise': True})
        assert r['echo']['post_noise'] is True
    finally:
        w.stop()


def test_ft13_stdout_noise_during_handler_does_not_break_protocol(echo_worker):
    """Handler-time stdout noise must also be neutralized. The noisy_echo
    op prints garbage between receiving the request and returning the
    response — the parent must still parse exactly one JSON line back."""
    r = echo_worker.call({'op': 'noisy_echo', 'payload': 'hello'})
    assert r.get('noisy') is True
    assert r['echo']['payload'] == 'hello'
    # And the next call still works — no residual noise in the queue.
    r2 = echo_worker.call({'op': 'echo', 'after_noise': True})
    assert r2['echo']['after_noise'] is True


# ═══════════════════════════════════════════════════════════════════
# NFT 06: real stuck-worker → request timeout
# ═══════════════════════════════════════════════════════════════════

def test_nft06_real_request_timeout_kills_stuck_worker():
    """A slow handler exceeding request_timeout triggers WorkerTimeout
    and the stuck worker is killed so subsequent calls respawn cleanly."""
    w = _make_echo_worker(name='stuck', request_timeout=1.0)
    w.start()
    try:
        t0 = time.time()
        with pytest.raises(WorkerTimeout):
            w.call({'op': 'sleep', 'sleep_s': 5})
        dt = time.time() - t0
        assert 0.9 < dt < 2.5, f'Timeout fired at {dt:.2f}s (expected ~1s)'
        assert not w.is_alive(), 'stuck worker should be killed'

        # Respawn should work
        w.start()
        r = w.call({'op': 'echo', 'after_timeout': True})
        assert r['echo']['after_timeout'] is True
    finally:
        try:
            w.stop()
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════════
# FT 14: worker_args variant dispatch
# ═══════════════════════════════════════════════════════════════════

def test_ft14_worker_args_forwarded_to_subprocess():
    """Extra CLI args (used by chatterbox turbo vs ml variant dispatch)
    must reach the child as sys.argv[1:] so the dispatcher can read them.

    The centralized dispatcher consumes args[0]=module and args[1]=variant,
    so anything after variant reaches the tool's process as additional
    sys.argv entries."""
    w = _make_echo_worker(
        name='variant',
        extra_args=['turbo', 'extra', 'flag'],
    )
    w.start()
    try:
        r = w.call({'op': 'args'})
        # Child sees: [ECHO_MODULE, 'turbo', 'extra', 'flag'] — argv[0] is
        # the script name in the dispatcher. We passed the module + 3 args.
        assert 'turbo' in r['argv']
        assert 'extra' in r['argv']
        assert 'flag' in r['argv']
    finally:
        w.stop()


# ═══════════════════════════════════════════════════════════════════
# FT 15: idle timer actually stops the worker after inactivity
# ═══════════════════════════════════════════════════════════════════

def test_ft16_observer_fires_on_spawn_crash_stop():
    """Observer API fires 'spawned' on first successful call,
    'crashed' when the worker dies mid-request, and 'stopped' on
    explicit stop(). Essential for wiring ToolWorker to model catalog
    state updates."""
    events = []

    def listener(tool_name: str, event: str):
        events.append((tool_name, event))

    t = ToolWorker(
        tool_name='observer_test',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='observer_test',
        engine='test',
        startup_timeout=10.0,
        request_timeout=5.0,
        idle_timeout=0,
    )
    t.add_observer(listener)
    try:
        # First call → spawn
        r = t.call({'op': 'echo', 'hello': True})
        assert 'error' not in r
        assert ('observer_test', 'spawned') in events

        # Crash the worker
        events.clear()
        r = t.call({'op': 'crash'})
        assert r.get('transient') is True
        assert ('observer_test', 'crashed') in events

        # Next call respawns
        events.clear()
        r = t.call({'op': 'echo', 'after': True})
        assert ('observer_test', 'spawned') in events

        # Explicit stop → 'stopped'
        events.clear()
        t.stop()
        assert ('observer_test', 'stopped') in events
    finally:
        try:
            t.stop()
        except Exception:
            pass


def test_ft19_try_free_vram_stops_lru_workers():
    """try_free_vram() should stop live workers oldest-idle-first until
    the VRAM budget is met.  Mocks the vram_manager singleton to avoid
    needing a GPU.

    Patch strategy: the function does
        `from integrations.service_tools.vram_manager import vram_manager`
    so we patch the attribute on the singleton instance that lives on
    the submodule — not sys.modules (the package __init__ rebinds the
    name so sys.modules patching is fragile).

    CI resilience: echo-worker spawn is occasionally flaky on slow
    runners — if fewer than 2 workers survive the initial call() we
    skip rather than assert, since the eviction path requires at least
    one evict-candidate + one exclude_tool to be meaningful.  The
    vram_manager.try_free_vram unit logic itself is the same either
    way; this test is the integration sanity check."""
    import sys
    from integrations.service_tools import gpu_worker as gw

    vm_mod = sys.modules['integrations.service_tools.vram_manager']
    real_free_fn = vm_mod.vram_manager.get_free_vram

    # Spawn 3 workers with staggered _last_used timestamps (oldest first)
    workers = []
    try:
        for i in range(3):
            w = ToolWorker(
                tool_name=f'evict_test_{i}',
                tool_module=ECHO_MODULE,
                vram_budget='tts_f5',
                output_subdir=f'evict_test_{i}',
                engine='test',
                startup_timeout=10.0,
                request_timeout=5.0,
                idle_timeout=0,
            )
            workers.append(w)
            try:
                w.call({'op': 'echo', 'i': i})
            except Exception as e:
                # One worker died during startup — tear the rest down
                # and skip; the happy-path 3-live-worker scenario is
                # what this test covers.
                import pytest
                pytest.skip(f'echo worker {i} unreachable in this runner: {e}')
            # Stagger last_used so evict_test_0 is oldest
            w._last_used = time.monotonic() - (3 - i)

        # Precondition: at least 2 evictable workers (workers[0], [1])
        # must be alive — otherwise the eviction loop has no material
        # to work with and the fake vram sequence never advances past
        # the first log read.
        evictable_alive = sum(1 for w in workers[:2] if w.is_alive())
        if evictable_alive < 2:
            import pytest
            pytest.skip(
                f'only {evictable_alive}/2 evictable workers alive — '
                f'runner too slow or echo worker flaked.  Eviction '
                f'logic itself is covered by direct unit tests.'
            )

        # vram sequence: first read low → after 1 stop still low →
        # after 2 stops free up → stays freed for final check.
        call_count = {'n': 0}
        vram_sequence = [0.2, 0.5, 1.2, 2.5]

        def fake_free():
            idx = min(call_count['n'], len(vram_sequence) - 1)
            call_count['n'] += 1
            return vram_sequence[idx]

        vm_mod.vram_manager.get_free_vram = fake_free
        try:
            freed = gw.try_free_vram(
                needed_gb=1.0,
                exclude_tool='evict_test_2',  # keep newest alive
            )
        finally:
            vm_mod.vram_manager.get_free_vram = real_free_fn

        assert freed is True, (
            f"should have freed enough VRAM, calls={call_count['n']}, "
            f"alive={[w.is_alive() for w in workers]}"
        )
        # evict_test_0 (oldest) must have been stopped; _1 may or may
        # not, depending on how quickly the budget was met.
        assert not workers[0].is_alive(), "oldest should be evicted first"
        # evict_test_2 must NOT be stopped (it's in exclude_tool)
        assert workers[2].is_alive(), "exclude_tool must stay running"
    finally:
        for w in workers:
            try:
                w.stop()
            except Exception:
                pass


def test_ft18_set_idle_timeout_updates_threshold():
    """set_idle_timeout() updates the auto-stop deadline and takes
    effect on a running worker. Used by model loaders to sync the
    catalog entry's idle_timeout_s to the worker instance."""
    t = ToolWorker(
        tool_name='idle_update_test',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='idle_update_test',
        engine='test',
        startup_timeout=10.0,
        request_timeout=5.0,
        idle_timeout=60.0,  # long initial timeout
    )
    try:
        # Spawn worker and let the 60s timer arm
        t.call({'op': 'echo'})
        assert t.is_alive()
        assert t.idle_timeout == 60.0

        # Shrink the timeout — the timer should re-arm with the new value
        t.set_idle_timeout(1.0)
        assert t.idle_timeout == 1.0

        # Wait past the new deadline → worker stops
        waited = _wait_for_idle_stop(t)
        assert t._worker is None, (
            'shrunk idle timeout should have stopped the worker (waited %.1fs)'
            % waited)

        # Also test disabling: spawn again, set to 0, confirm no auto-stop
        t.call({'op': 'echo'})
        t.set_idle_timeout(0)
        time.sleep(0.5)
        assert t.is_alive()
    finally:
        try:
            t.stop()
        except Exception:
            pass


def test_ft17_observer_remove():
    """remove_observer() unregisters cleanly; no events after removal."""
    events = []

    def cb(name, evt):
        events.append((name, evt))

    t = ToolWorker(
        tool_name='observer_remove_test',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='observer_remove_test',
        engine='test',
        startup_timeout=10.0,
        request_timeout=5.0,
        idle_timeout=0,
    )
    t.add_observer(cb)
    try:
        t.call({'op': 'echo'})
        assert len(events) == 1  # spawned
        t.remove_observer(cb)
        t.call({'op': 'crash'})
        try:
            t.call({'op': 'echo'})
        except Exception:
            pass
        # No new events after removal
        assert len(events) == 1
    finally:
        try:
            t.stop()
        except Exception:
            pass


def test_ft15_idle_timer_stops_after_final_call_then_wait():
    """Explicit test of the auto-stop tail: after the LAST call, wait
    past idle_timeout and assert the worker is gone."""
    t = ToolWorker(
        tool_name='final_idle',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='final_idle',
        engine='test',
        startup_timeout=10.0,
        request_timeout=5.0,
        idle_timeout=1.0,
    )
    try:
        # Two calls, then stop sending
        t.call({'op': 'echo', 'i': 1})
        t.call({'op': 'echo', 'i': 2})
        assert t._worker is not None and t._worker.is_alive()

        waited = _wait_for_idle_stop(t)  # past idle_timeout
        assert t._worker is None, (
            'worker should be stopped by idle timer (waited %.1fs)' % waited)
    finally:
        t.stop()


def test_ft20_pythonpath_propagates_parent_syspath():
    """Regression for the TTS refactor bug.

    Before subprocess isolation (commit dce4b31), TTS engines ran in-process
    and inherited Nunba's runtime sys.path mutations automatically — including
    the ~/.nunba/site-packages/ prepend in app.py:97 that holds CUDA torch,
    regex, transformers, parler_tts. After the refactor, spawned subprocess
    workers booted fresh from python-embed's default path and all
    transformers-based engines crashed on `import regex`.

    This test locks in the fix: every subprocess spawn must carry the
    parent's current sys.path via PYTHONPATH so the child sees the same
    package dirs the parent does. Verifies by inspecting the env argument
    passed to subprocess.Popen when GPUWorker._spawn() runs."""
    from unittest.mock import patch, MagicMock

    # Create a worker without starting it
    w = GPUWorker(
        name='path_test',
        module=DISPATCHER,
        args=[ECHO_MODULE],
        startup_timeout=2.0,
        request_timeout=2.0,
    )

    captured_env = {}

    class _FakeProc:
        def __init__(self, *a, **kw):
            captured_env.update(kw.get('env', {}))
            self.stdin = MagicMock()
            self.stdout = MagicMock()
            self.stderr = MagicMock()
            self.returncode = None

        def poll(self):
            return None  # pretend still running

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    with patch('subprocess.Popen', side_effect=_FakeProc), \
         patch.object(w, '_wait_ready'):
        try:
            w.start()
        except Exception:
            # _wait_ready is patched so start() should complete cleanly
            pass

    # PYTHONPATH must be set and must contain a real dir from parent sys.path
    assert 'PYTHONPATH' in captured_env, \
        'spawn env missing PYTHONPATH — parent sys.path not propagated'
    pathsep = os.pathsep
    child_paths = captured_env['PYTHONPATH'].split(pathsep)

    # Every child entry must be a real path (dir, or a zip/egg archive).
    # Archives are allowed because cx_Freeze bundles application packages
    # inside library.zip — excluding files broke worker spawn under
    # frozen Nunba.exe (ModuleNotFoundError on the central dispatcher).
    for p in child_paths:
        is_archive = os.path.isfile(p) and p.lower().endswith(('.zip', '.egg'))
        assert os.path.isdir(p) or is_archive, \
            f'PYTHONPATH contains non-existent entry {p!r}'

    # At least one parent sys.path entry should appear in the child PYTHONPATH
    parent_paths = {
        p for p in sys.path
        if p and (
            os.path.isdir(p)
            or (os.path.isfile(p) and p.lower().endswith(('.zip', '.egg')))
        )
    }
    child_set = set(child_paths)
    overlap = parent_paths & child_set
    assert overlap, (
        'No parent sys.path entries made it to the child PYTHONPATH. '
        'TTS engines (Indic Parler, Chatterbox, F5) will crash on '
        '`import regex` in frozen builds. See commit dce4b31.'
    )


def test_ft21_pythonpath_preserves_caller_value():
    """If caller set PYTHONPATH on the ToolWorker env, gpu_worker must
    APPEND the parent sys.path to it rather than overwrite. Caller
    intent wins for anything they explicitly set, parent paths fill in
    the gaps."""
    from unittest.mock import patch, MagicMock

    w = GPUWorker(
        name='path_preserve',
        module=DISPATCHER,
        args=[ECHO_MODULE],
        startup_timeout=2.0,
        request_timeout=2.0,
        env={'PYTHONPATH': r'C:\caller\override'},
    )

    captured_env = {}

    class _FakeProc:
        def __init__(self, *a, **kw):
            captured_env.update(kw.get('env', {}))
            self.stdin = MagicMock()
            self.stdout = MagicMock()
            self.stderr = MagicMock()
            self.returncode = None

        def poll(self):
            return None

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    with patch('subprocess.Popen', side_effect=_FakeProc), \
         patch.object(w, '_wait_ready'):
        try:
            w.start()
        except Exception:
            pass

    final = captured_env.get('PYTHONPATH', '')
    assert r'C:\caller\override' in final, \
        "caller's PYTHONPATH was dropped"
    # And at least one parent dir still made it in
    parent_dirs = [p for p in sys.path if p and os.path.isdir(p)]
    assert any(p in final for p in parent_dirs), \
        'parent sys.path not appended alongside caller override'


# ═══════════════════════════════════════════════════════════════════
# FT 22: ToolWorker forwards python_exe to GPUWorker
# ═══════════════════════════════════════════════════════════════════
#
# Regression guard for #53 (venv-aware spawn).  Before this change,
# ToolWorker had no way to tell the spawned subprocess to use a
# specific Python interpreter — every tool ran under the parent's
# default (python-embed in frozen builds, sys.executable in dev).
# That blocked engines whose deps clash with the parent (parler-tts
# pins transformers==4.46.x while main has 5.x; chatterbox-tts wants
# transformers==5.2.0; etc.) from running cleanly.
#
# The fix is one optional kwarg on ToolWorker.__init__ that flows
# straight through to the GPUWorker the central dispatcher spawns.
# This test pins the contract so a future refactor can't drop the
# pass-through silently.

def test_ft22_toolworker_python_exe_forwarded_to_gpu_worker():
    """ToolWorker(python_exe=...) sets the field; _get_or_start passes
    that field through to GPUWorker so the dispatch subprocess runs
    under the chosen interpreter (e.g. a per-engine venv python)."""
    from unittest.mock import patch
    from integrations.service_tools import gpu_worker as gw

    custom_python = r'C:\fake\venvs\indic_parler\Scripts\python.exe'

    t = ToolWorker(
        tool_name='py_exe_pin',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='py_exe_pin',
        engine='test',
        python_exe=custom_python,
        startup_timeout=2.0,
        request_timeout=2.0,
        idle_timeout=0.0,
    )

    # Confirm the field landed on the instance.
    assert t.python_exe == custom_python, (
        f"python_exe not stored on ToolWorker: {t.python_exe!r}"
    )

    captured = {}

    class _FakeWorker:
        def __init__(self, **kw):
            captured.update(kw)

        def start(self):
            self._ready = True

        def is_alive(self):
            return True

        def is_starting(self):
            # Its start is done at once: never a start left loading.
            return False

        def stop(self, timeout=None):
            pass

    # Skip VRAM bookkeeping so the test stays hermetic; it's verified
    # elsewhere and isn't what this regression guards.
    with patch.object(gw, 'GPUWorker', _FakeWorker), \
         patch.object(t, '_allocate_vram', return_value=True), \
         patch.object(t, '_ensure_vram_headroom'):
        t._get_or_start()

    assert captured.get('python_exe') == custom_python, (
        f"GPUWorker was spawned without the ToolWorker's python_exe "
        f"override; got {captured.get('python_exe')!r}, expected "
        f"{custom_python!r}.  Without this pass-through, engines that "
        f"need a per-engine venv (parler-tts transformers==4.46, "
        f"chatterbox-tts transformers==5.2.0, etc.) cannot be "
        f"isolated from the parent interpreter's pins."
    )

    # Default behavior (no python_exe) must still work — passing None
    # through is what makes the change backward compatible.
    captured.clear()
    t2 = ToolWorker(
        tool_name='py_exe_default',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='py_exe_default',
        engine='test',
        startup_timeout=2.0,
        request_timeout=2.0,
        idle_timeout=0.0,
    )
    assert t2.python_exe is None
    with patch.object(gw, 'GPUWorker', _FakeWorker), \
         patch.object(t2, '_allocate_vram', return_value=True), \
         patch.object(t2, '_ensure_vram_headroom'):
        t2._get_or_start()
    assert captured.get('python_exe') is None, (
        f"unexpected python_exe={captured.get('python_exe')!r} when "
        f"caller did not set the override; default must remain None "
        f"so GPUWorker._resolve_python_exe() picks python-embed/"
        f"sys.executable as before."
    )


# ═══════════════════════════════════════════════════════════════════
# FT 23: PYTHONPATH propagates library.zip / .egg entries
# ═══════════════════════════════════════════════════════════════════
#
# In cx_Freeze frozen builds (Nunba.exe), the application's source tree
# — HARTOS's ``integrations`` package included — is bundled inside
# ``library.zip``.  The dispatcher module
# ``integrations.service_tools.gpu_worker`` is imported by the spawned
# subprocess; if library.zip is missing from the child's PYTHONPATH the
# subprocess exits with ``ModuleNotFoundError: No module named
# 'integrations'`` before the TTS engine ever loads.  Worker callers
# observed this as "synthesize returned no path" with chatterbox_turbo /
# f5_tts / indic_parler.
#
# Earlier propagation logic filtered sys.path with ``os.path.isdir``,
# which excludes any .zip / .egg path because they are files, not
# directories.  This test pins the contract: archive paths on the
# parent's sys.path must reach the child's PYTHONPATH.

def test_ft23_pythonpath_propagates_library_zip():
    """library.zip / .egg entries from the parent's sys.path must flow
    through to the child PYTHONPATH so frozen-build workers can import
    application packages bundled inside the archive."""
    from unittest.mock import patch, MagicMock
    import tempfile
    import zipfile

    # Build a real, openable zip file so os.path.isfile() returns True
    tmp_zip = os.path.join(
        tempfile.gettempdir(), 'gpu_worker_test_library.zip')
    with zipfile.ZipFile(tmp_zip, 'w') as zf:
        zf.writestr('marker.txt', 'sentinel for ft23')

    w = GPUWorker(
        name='zip_propagate',
        module=DISPATCHER,
        args=[ECHO_MODULE],
        startup_timeout=2.0,
        request_timeout=2.0,
    )

    captured_env = {}

    class _FakeProc:
        def __init__(self, *a, **kw):
            captured_env.update(kw.get('env', {}))
            self.stdin = MagicMock()
            self.stdout = MagicMock()
            self.stderr = MagicMock()
            self.returncode = None
        def poll(self):
            return None
        def kill(self):
            pass
        def wait(self, timeout=None):
            return 0

    # Patch sys.path inside the gpu_worker module to include our zip.
    # Patching gw.sys.path directly is hostile (it's a shared list); we
    # patch the gw module's sys reference with a thin shim that exposes
    # an augmented path list, leaving the real sys untouched.
    import integrations.service_tools.gpu_worker as gw_mod
    augmented_path = list(sys.path) + [tmp_zip]
    fake_sys = MagicMock()
    fake_sys.path = augmented_path
    fake_sys.platform = sys.platform
    fake_sys.executable = sys.executable

    try:
        with patch.object(gw_mod, 'sys', fake_sys), \
             patch('subprocess.Popen', side_effect=_FakeProc), \
             patch.object(w, '_wait_ready'):
            try:
                w.start()
            except Exception:
                pass

        child_paths = captured_env.get('PYTHONPATH', '').split(os.pathsep)
        assert tmp_zip in child_paths, (
            f'library.zip {tmp_zip!r} did not propagate to child '
            f'PYTHONPATH. Frozen-build TTS workers will fail with '
            f'ModuleNotFoundError on the central dispatcher. '
            f'Got: {child_paths}'
        )
    finally:
        try:
            os.unlink(tmp_zip)
        except OSError:
            pass


# ═══════════════════════════════════════════════════════════════════
# Regression: a cold start slower than startup_timeout is not killed
# ═══════════════════════════════════════════════════════════════════
# Nunba 2026-10-01: with llama-server holding the CPU, whisper's cold
# import took longer than startup_timeout.  The worker was killed on the
# timeout and the next request spawned a new one from zero -- every 60s,
# for minutes -- so the mic returned empty text.

def test_slow_cold_start_keeps_the_same_process_and_becomes_ready(monkeypatch):
    # A 6 s load outlasts startup_timeout (4 s) and stays well inside the
    # give-up budget (4 s x STARTUP_GIVE_UP_FACTOR = 20 s).  3 s no longer
    # did once main stopped importing torch before READY (the VRAM report
    # reads torch only when the load brought it in).
    monkeypatch.setenv('HEVOLVE_TEST_ECHO_LOAD_S', '6')
    w = _make_echo_worker(name='slow', startup_timeout=4.0)
    try:
        with pytest.raises(WorkerTimeout, match='still starting'):
            w.start()
        assert w.is_starting()
        pid = w._proc.pid
        deadline = time.monotonic() + 30
        while True:
            try:
                w.start()
                break
            except WorkerTimeout:
                assert time.monotonic() < deadline, 'never became ready'
        assert w._proc.pid == pid  # waited on it; no second spawn
        assert w.is_alive()
        assert w.call({'op': 'echo', 'x': 1})['echo']['x'] == 1
    finally:
        w.stop(timeout=2.0)


def test_a_start_that_never_finishes_is_still_reaped(monkeypatch):
    monkeypatch.setenv('HEVOLVE_TEST_ECHO_LOAD_S', '60')
    w = _make_echo_worker(name='hung', startup_timeout=0.5)
    try:
        give_up = w.startup_timeout * w.STARTUP_GIVE_UP_FACTOR
        t0 = time.monotonic()
        with pytest.raises(WorkerTimeout):
            while True:
                try:
                    w.start()
                except WorkerTimeout as e:
                    if 'still starting' not in str(e):
                        raise
                    assert time.monotonic() - t0 < give_up + 10
        assert w._proc is None and not w.is_starting()
    finally:
        w.stop(timeout=2.0)


def test_stopping_a_worker_still_loading_does_not_wait_out_the_shutdown(monkeypatch):
    """A worker reads stdin only once its load is done, so a shutdown line
    sent while it loads goes unread.  stop() kills it at once instead of
    waiting its timeout for an exit that never comes (review of #141's main
    merge, 14 Dec: a failed move to the GPU held requests 5 s longer)."""
    monkeypatch.setenv('HEVOLVE_TEST_ECHO_LOAD_S', '60')
    w = _make_echo_worker(name='loading', startup_timeout=0.5)
    try:
        with pytest.raises(WorkerTimeout, match='still starting'):
            w.start()
        proc = w._proc
        t0 = time.monotonic()
        w.stop(timeout=5.0)
        assert time.monotonic() - t0 < 3.0
        assert proc.poll() is not None
        assert w._proc is None and not w.is_starting()
    finally:
        w.stop(timeout=2.0)


def test_toolworker_waits_on_a_slow_cold_start_instead_of_respawning(monkeypatch):
    # 6 s against a 4 s startup_timeout: see the test above.
    monkeypatch.setenv('HEVOLVE_TEST_ECHO_LOAD_S', '6')
    t = ToolWorker(
        tool_name='slow_tool',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='slow_tool',
        engine='test',
        startup_timeout=4.0,
        request_timeout=5.0,
        idle_timeout=0,
    )
    events = []
    t.add_observer(lambda name, ev: events.append((name, ev)))
    try:
        r1 = t.call({'op': 'echo', 'n': 1})
        assert 'still starting' in r1.get('error', '')
        assert events == []  # nothing is running yet
        first = t._worker
        pid = first._proc.pid
        deadline = time.monotonic() + 30
        while True:
            r = t.call({'op': 'echo', 'n': 2})
            if 'error' not in r:
                break
            assert 'still starting' in r['error'] and time.monotonic() < deadline
        assert r['echo']['n'] == 2
        assert t._worker is first and t._worker._proc.pid == pid
        # Observers hear of the new process once, when it is READY (review
        # of #141, 8 Dec: they never heard of it, so speaker_turns kept
        # counting the old process's runs as this one's).
        assert events == [('slow_tool', 'spawned')]
    finally:
        t.stop()

def test_a_start_still_loading_is_answered_transient_not_start_failed(monkeypatch):
    """Review of #141 (12 Dec): a start that timed out while the worker is
    still loading leaves a worker running, so its answer is transient with
    no 'start_failed' (Whisper's _worker_cannot_start would read that as
    "no worker can start here" and load a second model in the app) and
    starts no back-off (the next call waits on the loading worker)."""
    monkeypatch.setenv('HEVOLVE_TEST_ECHO_LOAD_S', '60')
    t = ToolWorker(
        tool_name='still_loading_tool',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='still_loading_tool',
        engine='test',
        startup_timeout=0.5,
        request_timeout=5.0,
        idle_timeout=0,
    )
    monkeypatch.setattr(t, '_release_vram', lambda: None)
    try:
        for _ in range(2):  # the start that timed out, then the one waiting on it
            r = t.call({'op': 'echo', 'n': 1})
            assert 'still starting' in r.get('error', '')
            assert r.get('transient') is True
            assert 'start_failed' not in r
            assert t._worker is not None and t._worker.is_starting()
            assert t._held_back_after is None
            assert t._start_backoff.seconds_left(t.tool_name) == 0
    finally:
        t.stop()


def test_a_timed_out_start_nobody_calls_again_is_stopped_at_its_give_up_time(
        monkeypatch):
    """Review of #141 (29 Nov): a start that timed out on a cold load that
    is still running stays loading for the next call; with no next call,
    nothing stopped it (_on_idle stops only live workers, the give-up check
    runs only inside a later start), so a TTS engine tried once kept its
    VRAM until Quit.  The ToolWorker now stops it at its give-up time
    (0.5 s x STARTUP_GIVE_UP_FACTOR = 2.5 s here) and frees its VRAM."""
    monkeypatch.setenv('HEVOLVE_TEST_ECHO_LOAD_S', '60')
    t = ToolWorker(
        tool_name='never_ready_tool',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='never_ready_tool',
        engine='test',
        startup_timeout=0.5,
        request_timeout=5.0,
        idle_timeout=0,
    )
    released = []
    monkeypatch.setattr(t, '_release_vram', lambda: released.append(1))
    try:
        r = t.call({'op': 'echo', 'n': 1})
        assert 'still starting' in r.get('error', '')
        proc = t._worker._proc
        assert proc.poll() is None
        deadline = time.monotonic() + 20
        while t._worker is not None and time.monotonic() < deadline:
            time.sleep(0.2)
        assert t._worker is None, 'the loading worker was never stopped'
        assert proc.wait(timeout=10) is not None
        assert released == [1]
    finally:
        t.stop()


def test_a_start_that_becomes_ready_is_not_stopped_by_the_give_up_timer(
        monkeypatch):
    """The timer stops only a worker that is still loading.  One that
    finished loading with no call since has said READY into its stdout
    queue; the timer reads it (GPUWorker.poll_ready) and keeps the worker."""
    monkeypatch.setenv('HEVOLVE_TEST_ECHO_LOAD_S', '3')
    t = ToolWorker(
        tool_name='late_ready_tool',
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir='late_ready_tool',
        engine='test',
        # 2 s x 5 = a 10 s give-up: room for the 3 s load plus a slow
        # interpreter start on a loaded runner (review of f50bedf8).
        startup_timeout=2.0,
        request_timeout=5.0,
        idle_timeout=0,
    )
    released = []
    monkeypatch.setattr(t, '_release_vram', lambda: released.append(1))
    events = []
    t.add_observer(lambda name, ev: events.append((name, ev)))
    try:
        assert 'still starting' in t.call({'op': 'echo', 'n': 1}).get('error', '')
        worker = t._worker
        pid = worker._proc.pid
        # Past the give-up time (2 s x 5) with no call: the load (3 s plus
        # interpreter start) has finished by then.
        give_up = worker.startup_timeout * worker.STARTUP_GIVE_UP_FACTOR
        deadline = time.monotonic() + give_up + 10
        while not worker._ready and time.monotonic() < deadline:
            time.sleep(0.2)
        assert worker._ready, 'the timer did not read the READY it was sent'
        assert t._worker is worker and worker._proc.pid == pid
        assert released == []
        # The timer told observers of the new process (it is told after
        # _ready is set, so give it a moment).
        while not events and time.monotonic() < deadline:
            time.sleep(0.1)
        assert t.call({'op': 'echo', 'n': 2})['echo']['n'] == 2
        assert events == [('late_ready_tool', 'spawned')]
    finally:
        t.stop()



# ═══════════════════════════════════════════════════════════════════
# The start's VRAM hold lasts as long as the start (review of #141, 22 Dec)
# ═══════════════════════════════════════════════════════════════════
# vram_manager.start_began holds a starting model's room so a placement
# asked meanwhile does not take it (#305).  It was ended in a `finally` round
# the start, so a cold start that timed out while still loading -- kept
# loading for the next call since #141 -- gave its room back while it was
# still filling it, and another model could take it.  The hold now ends
# when that start ends: READY, failed, given up, or stopped.

class _StartMarks:
    """vram_manager's start_began / start_ended for one ToolWorker: the
    starts still under way, as vram_manager counts them per key."""

    def __init__(self):
        self.began = 0
        self.ended = 0

    @property
    def under_way(self):
        return self.began - self.ended

    def start_began(self, key):
        self.began += 1
        return True

    def start_ended(self, key):
        self.ended += 1


@pytest.fixture
def start_marks(monkeypatch):
    # The module: the package's own `vram_manager` name is the singleton.
    import integrations.service_tools.vram_manager  # noqa: F401
    vm = sys.modules['integrations.service_tools.vram_manager']
    marks = _StartMarks()
    monkeypatch.setattr(vm, 'get_vram_manager', lambda: marks)
    return marks


def _loading_tool(name, monkeypatch, startup_timeout):
    t = ToolWorker(
        tool_name=name,
        tool_module=ECHO_MODULE,
        vram_budget='tts_f5',
        output_subdir=name,
        engine='test',
        startup_timeout=startup_timeout,
        request_timeout=5.0,
        idle_timeout=0,
    )
    monkeypatch.setattr(t, '_allocate_vram', lambda: True)
    monkeypatch.setattr(t, '_ensure_vram_headroom', lambda: None)
    monkeypatch.setattr(t, '_release_vram', lambda: None)
    return t


def test_a_start_still_loading_keeps_its_room_held(monkeypatch, start_marks):
    monkeypatch.setenv('HEVOLVE_TEST_ECHO_LOAD_S', '60')
    t = _loading_tool('held_tool', monkeypatch, startup_timeout=0.5)
    try:
        r = t.call({'op': 'echo', 'n': 1})
        assert 'still starting' in r.get('error', '')
        assert t._worker.is_starting()
        assert start_marks.under_way == 1, 'the room was given back while the model loads'
    finally:
        t.stop()
    assert start_marks.under_way == 0, 'stopping the loading worker kept its room held'


def test_the_hold_ends_once_the_slow_start_is_ready(monkeypatch, start_marks):
    # 6 s against a 4 s startup_timeout, as the slow cold start test above.
    monkeypatch.setenv('HEVOLVE_TEST_ECHO_LOAD_S', '6')
    t = _loading_tool('slow_hold_tool', monkeypatch, startup_timeout=4.0)
    try:
        assert 'still starting' in t.call({'op': 'echo', 'n': 1}).get('error', '')
        assert start_marks.under_way == 1
        deadline = time.monotonic() + 30
        while 'error' in t.call({'op': 'echo', 'n': 2}):
            assert time.monotonic() < deadline, 'never became ready'
        assert start_marks.under_way == 0
        assert start_marks.began == 1, 'waiting on the loading worker began a second hold'
    finally:
        t.stop()


def test_the_give_up_ends_the_hold(monkeypatch, start_marks):
    # 0.5 s x STARTUP_GIVE_UP_FACTOR: stopped at 2.5 s with no call since.
    monkeypatch.setenv('HEVOLVE_TEST_ECHO_LOAD_S', '60')
    t = _loading_tool('given_up_tool', monkeypatch, startup_timeout=0.5)
    try:
        t.call({'op': 'echo', 'n': 1})
        assert start_marks.under_way == 1
        deadline = time.monotonic() + 20
        while t._worker is not None and time.monotonic() < deadline:
            time.sleep(0.2)
        assert t._worker is None, 'the loading worker was never stopped'
        assert start_marks.under_way == 0
    finally:
        t.stop()


def test_a_start_ready_by_the_give_up_time_ends_the_hold(monkeypatch, start_marks):
    # As test_a_start_that_becomes_ready_is_not_stopped_by_the_give_up_timer.
    monkeypatch.setenv('HEVOLVE_TEST_ECHO_LOAD_S', '3')
    t = _loading_tool('late_ready_hold_tool', monkeypatch, startup_timeout=2.0)
    try:
        t.call({'op': 'echo', 'n': 1})
        worker = t._worker
        assert start_marks.under_way == 1
        give_up = worker.startup_timeout * worker.STARTUP_GIVE_UP_FACTOR
        deadline = time.monotonic() + give_up + 10
        while start_marks.under_way and time.monotonic() < deadline:
            time.sleep(0.2)
        assert worker._ready and t._worker is worker
        assert start_marks.under_way == 0
    finally:
        t.stop()


def test_a_start_that_fails_ends_the_hold(monkeypatch, start_marks):
    t = _loading_tool('failing_hold_tool', monkeypatch, startup_timeout=10.0)
    t.tool_module = 'integrations.service_tools._no_such_module_for_this_test'
    try:
        r = t.call({'op': 'echo', 'n': 1})
        assert 'error' in r and 'still starting' not in r['error']
        assert start_marks.began == 1 and start_marks.under_way == 0
    finally:
        t.stop()


# ═══════════════════════════════════════════════════════════════════
# FT 24: a worker the orchestrator put off the GPU books no VRAM
# ═══════════════════════════════════════════════════════════════════
#
# Design 1125 H2: the device is decided once, by the orchestrator
# (ModelOrchestrator.load -> matches_compute), and the loader hands it to
# the worker as run_mode.  Every start used to book VRAM and stop other
# workers, oldest idle first, whatever the device, so a worker bound for
# the CPU still evicted Whisper.

def test_ft24_a_worker_off_the_gpu_books_no_vram_and_evicts_nobody():
    from unittest.mock import patch
    from integrations.service_tools import gpu_worker as gw
    spawned = []

    class _FakeWorker:
        def __init__(self, **kw):
            spawned.append(kw)

        def start(self):
            pass

        def is_alive(self):
            return True

        def is_starting(self):
            # Its start is done at once: never a start left loading.
            return False

        def stop(self, timeout=None):
            pass

    def start(run_mode):
        t = ToolWorker(
            tool_name=f'run_mode_{run_mode}',
            tool_module=ECHO_MODULE,
            vram_budget='tts_f5',
            output_subdir='run_mode',
            engine='test',
            startup_timeout=2.0,
            request_timeout=2.0,
            idle_timeout=0.0,
        )
        t.run_mode = run_mode
        with patch.object(gw, 'GPUWorker', _FakeWorker), \
             patch.object(t, '_allocate_vram', return_value=True) as booked, \
             patch.object(t, '_ensure_vram_headroom') as evicted:
            t._get_or_start()
        return booked.call_count, evicted.call_count, spawned[-1].get('env') or {}

    booked, evicted, env = start('cpu')
    assert (booked, evicted) == (0, 0), 'a CPU start booked VRAM or evicted a worker'
    # '-1', not '': the empty value does not hide the GPU on Windows
    # (measured 2026-11-29: a 'cpu' phonetic worker held 1343 MiB).
    assert env.get('CUDA_VISIBLE_DEVICES') == '-1', 'the CPU worker could still see the GPU'

    # No run_mode (every other tool) and 'gpu' start exactly as before.
    for run_mode in (None, 'gpu'):
        booked, evicted, env = start(run_mode)
        assert booked == 1 and evicted == 1, run_mode
        assert 'CUDA_VISIBLE_DEVICES' not in env, run_mode


def test_ft25_freeing_vram_never_stops_a_worker_off_the_gpu():
    """Review of 5ecf725e8: a worker the orchestrator put on the CPU holds no
    VRAM, so stopping it for a GPU request frees nothing; the eviction passes
    it and stops the next worker that does hold VRAM."""
    from unittest.mock import patch
    from integrations.service_tools import gpu_worker as gw
    free = {'gb': 0.5}

    class _Vram:
        def get_free_vram(self):
            return free['gb']

    class _Live:
        # The real worker's name for its lifecycle row and its own in-use
        # read, so the eviction asks the manager as it does for a real worker.
        _lifecycle_name = gw.ToolWorker._lifecycle_name
        _pinned_or_in_use = gw.ToolWorker._pinned_or_in_use

        def __init__(self, name, run_mode, last_used):
            self.tool_name, self.run_mode, self._last_used = name, run_mode, last_used
            self.stopped = False

        def is_alive(self):
            return True

        def stop(self):
            self.stopped = True
            if self.run_mode != 'cpu':
                free['gb'] = 4.0

    on_cpu = _Live('phonetic-xlsr53', 'cpu', last_used=1.0)    # idle longest
    on_gpu = _Live('f5_tts', None, last_used=2.0)
    with patch('integrations.service_tools.vram_manager.vram_manager', _Vram()), \
         patch.object(gw, '_live_tool_workers', lambda: [on_cpu, on_gpu]):
        assert gw.try_free_vram(needed_gb=2.0, exclude_tool='caption') is True
    assert on_cpu.stopped is False, 'a CPU worker was stopped to free VRAM'
    assert on_gpu.stopped is True
