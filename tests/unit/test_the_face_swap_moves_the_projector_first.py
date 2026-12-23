"""The face's swap moves the 4B's vision projector to the CPU first, and back the moment room returns.

Owner, 12-02 ~11:00 IST: "The face's swap moves the 4B projector to the CPU at 1024 px first; the 0.8B
pauses (captions on the 4B) only if it still doesn't fit. Both revert the moment room returns."

Live trigger, build #20, 12-02 10:47:09: the News agent's video turn came out voice-only with "Swap
failed for video_gen-avatarforcing: no evictable GPU model".  The card held 7,391 of 8,192 MiB: the 4B
with its projector on the GPU 4,785 MiB (booked under 'llm'), the 0.8B 1,355 and the speech worker
1,251; 801 MiB were free and the face needs about 1 GB.

What these tests pin (D:/claude_scratch/66e67cad/design_1201/projector_offload.md, D1-D4 rev 3, and
hartos-91's B1/B2):
  * B1: the swap asks the 4B's ladder with its own room counted (free + _allocations['llm'] - the
    face's need), starting below its current mode, and gets 'cpu_projector', not 'cpu_only';
  * B2: the restart holds the target mode's room from before the stop until the new server books, so
    a face asking during the restart gets free minus that reserve, and the 4B comes back in
    'cpu_projector' with both fitting;
  * the 4B moves back up when the face unloads, at its own gap between requests;
  * the mode reaches the spawn as config['run_mode'] (D3);
  * the face's own ladder answers as before.

Real VRAMManager, real ModelOrchestrator._attempt_swap, real ModelLifecycleManager (_restart_llm and
the swap).  Stand-ins: the GPU reading (a card model in MiB), Nunba's LlamaConfig (its stop and start
move the card model), the 4B's request scheduler and the person's notice channel.

    python -m pytest tests/unit/test_the_face_swap_moves_the_projector_first.py --noconftest -q
"""
import importlib
import json
import sys
import threading
import time
import types

import pytest

vmod = importlib.import_module('integrations.service_tools.vram_manager')
mc = importlib.import_module('integrations.service_tools.model_catalog')
mo = importlib.import_module('integrations.service_tools.model_orchestrator')
ma = importlib.import_module('integrations.service_tools.media_agent')
ml = importlib.import_module('integrations.service_tools.model_lifecycle')

FACE = 'video_gen-avatarforcing'

# The 10:47 reading (build #20), in MiB as nvidia-smi gives it.
FREE_MIB = 801
LLM_MIB = 4785            # the 4B with its projector on the GPU, the ledger's 'llm' row
CAPTION_MIB = 1355        # the 0.8B
SPEECH_MIB = 1251         # faster-whisper medium
# This machine's own projector numbers: the file on disk and the CUDA compute buffer its server logged
# at a GPU start (~/.trueflow/models/mmproj-Qwen3.5-4B-F16.gguf; llama_server_8082.log.old
# "alloc_compute_meta: CUDA0 compute buffer size = 223.30 MiB").
MMPROJ_BYTES = 672_423_616
PROJ_COMPUTE_MIB = 223.30
PROJ_MIB = MMPROJ_BYTES / 1024 ** 2 + PROJ_COMPUTE_MIB
SHARE_GB = PROJ_MIB / 1024
# The face's measured CUDA peak (vram_manager's MODE_HEADROOM_GB note: 0.535 GB).
FACE_PEAK_GB = 0.535
# System RAM free on the 12-01 CPU-encode rerun that worked (projector_offload.md: 14.9 GB), and
# the allocation the first try could not make when RAM was short: "failed to allocate CPU buffer
# of size 672405504".
FREE_RAM_GB = 14.9
FAILED_ALLOCATION_BYTES = 672_405_504


def _gb(mib):
    return mib / 1024


class _Card:
    """The 8 GB card: what is free, and what the 4B's server holds on it now."""

    def __init__(self):
        self.free_mib = FREE_MIB
        self.llm_mib = LLM_MIB


class _Scheduler:
    """The 4B's request scheduler (core.llama_scheduler): what is in flight to it now, and the
    move's hold of it (#322: close_if_idle, reopen)."""

    def __init__(self):
        self.in_flight = 0
        self.closed = False

    def stats(self):
        return {'n_slots': 1, 'in_flight': self.in_flight, 'waiting': 0}

    def close_if_idle(self):
        if self.in_flight or self.closed:
            return False
        self.closed = True
        return True

    def reopen(self):
        self.closed = False


@pytest.fixture
def world(tmp_path, monkeypatch):
    # This machine's measured rows, as the manager keeps them on disk: the face's 'gpu' peak, and the
    # projector's share of the 4B, which Nunba records at a GPU start of the 4B.
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'agent_data').mkdir()
    (tmp_path / 'agent_data' / 'vram_measured.json').write_text(json.dumps({'__modes__': {
        'avatarforcing@gpu': {'peak_gb': FACE_PEAK_GB, 'rtf': [],
                              'declared': list(vmod.VRAM_BUDGETS['avatarforcing'])},
        'llm_main@cpu_projector': {'peak_gb': 0.0, 'rtf': [], 'share_gb': SHARE_GB},
    }}), encoding='utf-8')
    card = _Card()
    vm = vmod.VRAMManager()
    vm.detect_gpu = lambda: {'cuda_available': True, 'metal_available': False,
                             'total_gb': 8.0, 'free_gb': _gb(card.free_mib)}
    vm.get_free_vram = lambda: _gb(card.free_mib)
    vm.refresh_gpu_info = lambda *a, **k: vm.detect_gpu()
    vm._allocations['llm'] = _gb(LLM_MIB)
    vm._allocations['vlm_caption'] = _gb(CAPTION_MIB)
    vm._allocations['whisper_medium'] = _gb(SPEECH_MIB)
    monkeypatch.setattr(vmod, 'vram_manager', vm)

    # Nunba's LlamaConfig, as the restart drives it: its stop frees the 4B's memory, its start takes
    # what the mode keeps on the GPU and books 'llm' once it serves.
    w = types.SimpleNamespace(card=card, vm=vm, starts=[], configs=[], notices=[],
                              during_start=lambda: None, started=threading.Event(),
                              stop_acts=True, serving=True, free_ram_gb=FREE_RAM_GB,
                              own_calls=[], own_call_timeout=2.0, served_by_another=False)
    # The system RAM free, through the manager's one reader of it (_free_ram_gb).
    monkeypatch.setattr(vmod, '_free_ram_gb', lambda: w.free_ram_gb)

    class _LlamaConfig:
        def __init__(self):
            self.config = {'use_gpu': True, 'server_port': 8082}
            w.configs.append(self)

        def set_run_mode(self, mode):
            self.config['run_mode'] = mode
            self.config['use_gpu'] = mode != 'cpu_only'

        def say_where_the_chat_model_goes(self):
            vm.llm_start_began(self.config.get('run_mode'))
            return self.config.get('run_mode')

        def _chat_model_start_ended(self, started, mode=None):
            vm.llm_start_ended(bool(started), mode=mode)

        def stop_server(self):
            if not w.stop_acts:          # the port's server could not be stopped
                return
            card.free_mib += card.llm_mib
            card.llm_mib = 0
            w.serving = False
            vm._allocations.pop('llm', 0)

        def check_server_running(self, port=None):
            return w.serving

        def _save_config(self):
            pass

        def start_server(self, model_preset=None):
            # Nunba's start_server says its mode and closes what it said itself (479c110b), as
            # served only when this start spawned the server (rv_324a M1).
            said = self.say_where_the_chat_model_goes()
            spawned = False
            try:
                spawned = self._spawn()
                return True
            finally:
                if said:
                    self._chat_model_start_ended(spawned, said)

        def _spawn(self):
            """True when this start spawned the server; False when it reused one on the port."""
            if w.served_by_another:      # another start's server came up on the port meanwhile
                w.serving = True
            if w.serving:                # a server on the port is reused, as Nunba does
                return False
            mode = self.config.get('run_mode') or ('gpu' if self.config.get('use_gpu')
                                                   else 'cpu_only')
            w.during_start()
            w.serving = True
            held = {'gpu': LLM_MIB, 'cpu_projector': LLM_MIB - PROJ_MIB}.get(mode, 0)
            card.free_mib -= held
            card.llm_mib = held
            if held:
                vm._allocations['llm'] = _gb(held)
            w.starts.append(mode)
            w.started.set()
            # The start's own call to the server it started: Nunba's "Quick benchmark" POST
            # (llama_config.start_server), which in the desktop process goes through the outbound
            # hook's slot (core.llm_outbound_logger, timeout 120 s) on the move's own thread.
            # Only the real queue has slots; the stand-in above has none (rv_806b F1).
            sched = importlib.import_module('core.llama_scheduler').get_scheduler()
            if hasattr(sched, 'slot'):
                t0 = time.monotonic()
                with sched.slot('the-start-s-benchmark', 'user',
                                timeout=w.own_call_timeout) as tok:
                    w.own_calls.append((tok is not None, round(time.monotonic() - t0, 2)))
            return True

    llama_pkg = types.ModuleType('llama')
    llama_cfg = types.ModuleType('llama.llama_config')
    llama_cfg.LlamaConfig = _LlamaConfig
    # Nunba's one writer of the 'llm' row (llama_config.book_llm_vram).
    llama_cfg.book_llm_vram = lambda vm_, gb, measured_file=None: vm_._allocations.__setitem__(
        'llm', gb)
    llama_pkg.llama_config = llama_cfg
    monkeypatch.setitem(sys.modules, 'llama', llama_pkg)
    monkeypatch.setitem(sys.modules, 'llama.llama_config', llama_cfg)

    sched = _Scheduler()
    w.sched = sched
    monkeypatch.setattr(importlib.import_module('core.llama_scheduler'), 'get_scheduler',
                        lambda: sched)
    lui = importlib.import_module('integrations.agent_engine.liquid_ui_service')
    monkeypatch.setattr(lui, 'push_agent_ui',
                        lambda agent_id, component, user_id=None: w.notices.append(
                            (component['title'], component['message'])) or True)

    cat = mc.ModelCatalog(catalog_path=str(tmp_path / 'model_catalog.json'))
    ma.populate_videogen_catalog(cat)
    orch = mo.ModelOrchestrator(catalog=cat)
    orch._get_compute_state = lambda: {'vram_free_gb': _gb(card.free_mib), 'ram_free_gb': 20.0,
                                       'gpu_available': True}
    monkeypatch.setattr(mo, '_orchestrator_instance', orch)
    monkeypatch.setattr(mo.time, 'sleep', lambda s: None)    # _attempt_swap's settle wait
    monkeypatch.setattr(ml, 'LIFECYCLE_STATE_FILE', tmp_path / 'lifecycle_state.json')
    mlm = ml.ModelLifecycleManager()
    mlm._emit_event = lambda *a, **k: None
    monkeypatch.setattr(ml, 'get_model_lifecycle_manager', lambda: mlm)
    w.cat, w.orch, w.mlm, w.face = cat, orch, mlm, cat.get(FACE)
    return w


def _face_need(w):
    return w.vm.mode_need_gb('avatarforcing', 'gpu')


# ── B1: the step down counts the 4B's own room ────────────────────────────────────────────────────

def test_the_cpu_projector_need_is_the_4b_s_need_less_this_machine_s_projector(world):
    """D1: no constant 864 MiB; the share is this machine's mmproj file plus its logged compute
    buffer, recorded where the manager keeps its measurements."""
    gpu_need = world.vm.mode_need_gb('llm_main', 'gpu')
    assert gpu_need == pytest.approx(vmod.VRAM_BUDGETS['llm_main'][0])
    assert world.vm.mode_need_gb('llm_main', 'cpu_projector') == pytest.approx(gpu_need - SHARE_GB)
    assert vmod.MODE_LADDER['llm_main'] == ('gpu', 'cpu_projector', 'cpu_only')


def test_on_the_10_47_card_the_4b_s_ladder_answers_cpu_projector(world):
    """B1 by the numbers: free 0.78 + the 4B's own 4.67 - the face's 1.0 = 4.45 GB, and the
    projector-off 4B needs 4.3 - 0.84 = 3.46.  Without its own room counted, nothing but the whole
    CPU 'fits' (hartos-91's B1)."""
    vm = world.vm
    assert _face_need(world) == pytest.approx(1.0)         # the face's measured mode row
    assert vm.suggest_offload_mode('llm_main', need='async') == 'cpu_only'
    assert vm.suggest_offload_mode('llm_main', need='async', running=True, below='gpu',
                                   leave_gb=_face_need(world)) == 'cpu_projector'


def test_the_face_s_swap_moves_the_projector_and_evicts_nothing(world):
    """The 10:47 swap through the real _attempt_swap: before, "no evictable GPU model" and a
    voice-only turn; now the 4B restarts with its projector on the CPU and the face fits."""
    assert world.orch._attempt_swap(world.face, world.orch._get_compute_state()) is True
    assert world.starts == ['cpu_projector']
    # Nothing was evicted; the step is given back by the one give-back path, the swap queue
    # (rv_proj Q5/Q12, owner "zero parallel mechanisms"), keyed as the load's undo asks for it.
    assert [(e['name'], e['device'], e['evicted_for']) for e in world.mlm._swap_queue] == [
        ('llm', 'gpu', FACE)]
    assert _gb(world.card.free_mib) >= _face_need(world)  # the face fits beside it now
    assert world.vm.llm_mode() == 'cpu_projector'
    # Said in words, through the existing rerouting notice (owner 11-29), never "getting ready".
    assert [title for title, _ in world.notices] == ['Rerouting compute']
    assert 'CPU' in world.notices[0][1] and 'getting ready' not in world.notices[0][1].lower()


def test_the_step_down_waits_for_the_4b_s_gap_between_requests(world):
    """D4 rev 3: no request to the 4B in flight; the reply the face will speak is already written."""
    world.sched.in_flight = 1
    result = {}
    t = threading.Thread(target=lambda: result.setdefault(
        'swapped', world.orch._attempt_swap(world.face, world.orch._get_compute_state())))
    t.start()
    time.sleep(0.4)
    assert world.starts == []                 # a request is in flight: not yet
    world.sched.in_flight = 0
    t.join(timeout=10)
    assert result.get('swapped') is True and world.starts == ['cpu_projector']


def _the_real_queue(world, monkeypatch):
    """The 4B's one admission queue itself (core.llama_scheduler.LlamaScheduler), one slot."""
    ls = importlib.import_module('core.llama_scheduler')
    sched = ls.LlamaScheduler(n_slots=1)
    monkeypatch.setattr(ls, 'get_scheduler', lambda: sched)
    world.sched = sched
    return sched


def test_no_call_reaches_the_4b_while_it_moves(world, monkeypatch):
    """#322, live 19 Dec 02:04 IST (tablet, Syllable Coach, request e2f9075b): the step down looked
    at the 4B's gap, the restart began at 02:04:54.449, and the turn's next call (its status check)
    was admitted at .516; the stop at .788 cut it (ReadError 10054), and the person got a second
    bubble after the real reply, "I hit an internal snag finishing that."  The look was not a hold.
    Now the move holds the queue from its look until the new server serves: a call that arrives
    meanwhile waits for its slot as on a full server, then goes to the moved server."""
    sched = _the_real_queue(world, monkeypatch)
    seen = {}

    def the_turns_next_call():
        token = sched.acquire('e2f9075b', 'user', timeout=10)
        seen.update(token=token, serving=world.serving, starts=list(world.starts))
        sched.release(token)

    callers = []

    def a_call_arrives_while_the_server_is_down():
        caller = threading.Thread(target=the_turns_next_call)
        caller.start()
        callers.append(caller)
        threading.Event().wait(0.3)          # the start takes its time (22 s live)
        seen['admitted_during_the_move'] = 'token' in seen

    world.during_start = a_call_arrives_while_the_server_is_down
    assert world.orch._attempt_swap(world.face, world.orch._get_compute_state()) is True
    callers[0].join(timeout=10)
    assert seen['admitted_during_the_move'] is False, 'a call reached the 4B while it moved'
    assert seen['token'] is not None, 'the waiting call never got its slot after the move'
    assert seen['serving'] is True and seen['starts'] == ['cpu_projector'], (
        f'the waiting call went before the moved server served: {seen}')


def test_a_move_that_does_not_happen_opens_the_queue_again(world, monkeypatch):
    """The stop could not act, so the restart is refused: the queue the move held opens again."""
    sched = _the_real_queue(world, monkeypatch)
    world.stop_acts = False
    assert world.orch._attempt_swap(world.face, world.orch._get_compute_state()) is False
    token = sched.acquire('after', 'user', timeout=0.2)
    assert token is not None, 'the queue stayed closed after a move that did not happen'
    sched.release(token)


def test_the_move_up_holds_the_queue_too(world, monkeypatch):
    """The give-back (_restore_chat_model) is the same restart: it holds the queue the same way."""
    _step_down(world)
    _face_loads(world)
    _face_unloads(world)
    sched = _the_real_queue(world, monkeypatch)
    seen = {}

    def a_call_arrives_while_the_server_is_down():
        # A person's call comes on its own thread, never the move's (the move's thread is in the
        # restart): only the move's own calls go through its hold (rv_806b F1).
        caller = threading.Thread(target=lambda: seen.__setitem__(
            'token', sched.acquire('later-turn', 'user', timeout=0.2)))
        caller.start()
        caller.join(5)

    world.during_start = a_call_arrives_while_the_server_is_down
    world.mlm._process_swap_queue()
    assert world.starts == ['cpu_projector', 'gpu']
    assert seen['token'] is None, 'a call reached the 4B while it moved back up'
    token = sched.acquire('after', 'user', timeout=0.2)
    assert token is not None, 'the queue stayed closed after the move up'
    sched.release(token)


def test_the_start_s_own_call_goes_through_the_hold_of_its_own_move(world, monkeypatch):
    """rv_806b F1 (HARTOS 806bbf374 REJECTED): the move closes the queue, then the start of the
    moved server makes its own call to it (Nunba's "Quick benchmark", on the move's own thread,
    through the outbound hook's slot).  It waited in the queue its own move had closed, 120 s, then
    went unscheduled: every move took 120 s, and a person's call made meanwhile waited as long.
    The start's own call goes through at once, on the step down and on the give-back; a person's
    call still waits for the moved server (test_no_call_reaches_the_4b_while_it_moves)."""
    sched = _the_real_queue(world, monkeypatch)
    assert world.orch._attempt_swap(world.face, world.orch._get_compute_state()) is True
    _face_loads(world)
    _face_unloads(world)
    world.mlm._process_swap_queue()
    assert world.starts == ['cpu_projector', 'gpu']
    assert [granted for granted, _ in world.own_calls] == [True, True], (
        f"the start's own call waited in the queue its own move closed: {world.own_calls}")
    assert all(took < 1.0 for _, took in world.own_calls), world.own_calls
    token = sched.acquire('after', 'user', timeout=0.2)
    assert token is not None, 'the queue stayed closed after the moves'
    sched.release(token)


def test_a_stop_that_could_not_act_is_no_move_and_is_not_announced(world):
    """The old server still serves after the stop (its port's socket table could not be read):
    the start would adopt it in its old mode, so the restart fails, nothing is said, and the
    swap goes on to its next lever."""
    world.stop_acts = False
    assert world.orch._attempt_swap(world.face, world.orch._get_compute_state()) is False
    assert world.notices == []
    assert world.card.llm_mib == LLM_MIB                  # the 4B never moved


def test_a_refused_restart_keeps_the_4b_s_booking_so_the_next_step_down_is_asked(world):
    """rv_proj MUST FIX 2: the refusal left 'llm' released while the old server still held its
    memory, so every later step down stopped at "holds no GPU room" (the 10:47 failure again)."""
    world.stop_acts = False
    assert world.orch._attempt_swap(world.face, world.orch._get_compute_state()) is False
    assert world.vm.get_allocations().get('llm') == pytest.approx(_gb(LLM_MIB))
    world.stop_acts = True                                # the next time the stop can act
    assert world.orch._attempt_swap(world.face, world.orch._get_compute_state()) is True
    assert world.starts == ['cpu_projector']


# ── RAM: the projector on the CPU needs its RAM free (projector_offload.md D5) ────────────────────

def test_with_ram_too_short_for_the_projector_the_4b_does_not_step(world):
    """12-01: the first CPU encode failed, "failed to allocate CPU buffer of size 672405504", while
    RAM was short.  With that much free, the projector's share (its file plus its recorded compute
    buffer, 0.84 GB) and the headroom do not fit: cpu_projector is refused although the VRAM
    fits, and the swap goes on to its next lever."""
    world.free_ram_gb = FAILED_ALLOCATION_BYTES / 1024 ** 3
    assert world.vm.suggest_offload_mode('llm_main', need='async', running=True, below='gpu',
                                         leave_gb=_face_need(world)) == 'cpu_only'
    assert world.orch._attempt_swap(world.face, world.orch._get_compute_state()) is False
    assert world.starts == [] and world.notices == []


def test_with_the_rerun_s_free_ram_the_4b_steps(world):
    """The rerun that worked had 14.9 GB free; the RAM need is the share plus headroom."""
    world.free_ram_gb = SHARE_GB + vmod.MODE_HEADROOM_GB
    assert world.vm.suggest_offload_mode('llm_main', need='async', running=True, below='gpu',
                                         leave_gb=_face_need(world)) == 'cpu_projector'


def test_a_step_that_would_not_free_enough_moves_nothing_and_never_the_whole_4b(world):
    """The ladder's fall-through 'cpu_only' is not a step: the 4B never goes to the CPU whole for
    room (the 0.8B pause is the next lever, avatar-lowvram's)."""
    world.card.free_mib = 0
    world.vm.record_mode_measurement('avatarforcing', 'gpu', peak_gb=1.5)   # needs 1.8 GB now
    assert world.orch._attempt_swap(world.face, world.orch._get_compute_state()) is False
    assert world.starts == []
    assert world.notices == []


# ── B2: the restart holds the room ────────────────────────────────────────────────────────────────

def test_a_face_asking_during_the_restart_gets_free_less_the_reserve(world):
    seen = {}

    def face_asks():
        seen['measured'] = world.vm.get_free_vram()
        seen['reserve'] = world.vm.llm_reserve_gb()
        seen['for_face'] = world.vm.free_vram_for('avatarforcing')
        seen['face_fits'] = world.vm.can_fit('avatarforcing')
    world.during_start = face_asks
    assert world.mlm._restart_llm('cpu_projector') is True
    target = vmod.VRAM_BUDGETS['llm_main'][0] - SHARE_GB
    assert seen['measured'] == pytest.approx(_gb(FREE_MIB + LLM_MIB))   # the 4B's memory is free now
    assert seen['reserve'] == pytest.approx(target)                    # ...and held for it
    assert seen['for_face'] == pytest.approx(seen['measured'] - target)
    assert seen['face_fits'] is True
    # The 4B comes back in cpu_projector, and both fit.
    assert world.starts == ['cpu_projector']
    assert world.vm.llm_mode() == 'cpu_projector'
    assert world.vm.llm_reserve_gb() == 0.0
    assert _gb(world.card.free_mib) >= _face_need(world)


def test_the_restart_carries_its_mode_to_the_spawn(world):
    """D3: the mode travels as config['run_mode']; use_gpu stays a read of it."""
    assert world.mlm._restart_llm('cpu_projector') is True
    cfg = world.configs[-1].config
    assert cfg.get('run_mode') == 'cpu_projector'
    assert cfg.get('use_gpu') is True


# ── Moving back up ────────────────────────────────────────────────────────────────────────────────

def _step_down(w):
    assert w.orch._attempt_swap(w.face, w.orch._get_compute_state()) is True
    assert w.starts == ['cpu_projector']


def _face_loads(w):
    """The face's load books its room and its start writes its lifecycle record, as
    _register_vram and _register_lifecycle do (after the step, so its record is the new one)."""
    time.sleep(0.01)
    w.card.free_mib -= 1024
    w.vm._allocations['avatarforcing'] = 1.0
    w.mlm._models['avatarforcing'] = ml.ModelState(
        name='avatarforcing', model_type='video_gen', device=ml.ModelDevice.GPU,
        priority=ml.ModelPriority.WARM, last_access_time=time.time())


def _face_unloads(w):
    w.card.free_mib += 1024
    w.vm._allocations.pop('avatarforcing', None)
    w.mlm._on_tool_stopped('avatarforcing')


@pytest.fixture
def running_loop(world):
    """The lifecycle's own loop (_loop) on its own thread, with a tick interval no test waits out
    (the installed app's is 120 s).  Only phase 12, the swap queue, does real work here."""
    mlm = world.mlm
    for name in ('_refresh_memory_state', '_update_priorities', '_maybe_prune_spoken_media',
                 '_evict_idle_models', '_apply_hive_hints', '_report_to_federation',
                 '_check_process_health', '_wait_for_due_llm_restart', '_process_restart_queue',
                 '_emit_pressure_alerts', '_persist_state_to_disk'):
        setattr(mlm, name, lambda *a, **k: None)
    for name in ('_detect_vram_pressure', '_detect_ram_pressure', '_detect_cpu_pressure',
                 '_detect_disk_pressure'):
        setattr(mlm, name, lambda: False)
    mlm._interval = 3600
    mlm._tick()           # one tick with nothing queued: its first imports are paid here, not
    # inside the time the test allows for the wake (a cold first tick took ~5 s)
    mlm._running = True
    thread = threading.Thread(target=mlm._loop, name='lifecycle-under-test', daemon=True)
    thread.start()
    yield mlm
    mlm._running = False
    wake = getattr(mlm, '_wake', None)
    if wake is not None:
        wake.set()
    thread.join(timeout=15)


def _until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and not pred():
        time.sleep(0.02)
    return pred()


def test_the_4b_moves_back_up_when_the_face_unloads(world, running_loop):
    """Owner 12-02: "Both revert the moment room returns".  The face's unload wakes the
    lifecycle's own loop (sleep_with_heartbeat's wait), so its tick gives the 4B's step back at
    once, not after the tick interval (120 s in the installed app); the unloading caller does not
    run the 6-25 s restart itself (rv_proj verdict_fwd MUST FIX 1)."""
    _step_down(world)
    assert [e['name'] for e in world.mlm._swap_queue] == ['llm']
    _face_loads(world)
    # Which thread runs the 4B's restart.  Until 2026-12-14 this was a 1 s bound on the unload
    # call; in a fresh process the call builds the model catalog once (2.6-3.0 s measured by
    # avatar-lowvram, twice), which is no restart, so the bound failed on a correct product.
    restarted_on = []
    world.during_start = lambda: restarted_on.append(threading.current_thread().name)
    _face_unloads(world)
    assert _until(lambda: world.starts == ['cpu_projector', 'gpu']), (
        f"the 4B did not move back up before the tick interval: {world.starts}")
    assert restarted_on == ['lifecycle-under-test'], (
        f'the unload only wakes the loop; the restart ran on {restarted_on}')
    assert world.vm.llm_mode() == 'gpu'
    assert _until(lambda: list(world.mlm._swap_queue) == [])   # given back: the entry leaves
    assert world.notices[-1][0] == 'Rerouting compute'


def test_the_4b_moves_back_up_when_the_face_dies(world, running_loop):
    """A face that dies left the GPU too: the death wakes the loop the same way."""
    _step_down(world)
    _face_loads(world)
    world.card.free_mib += 1024                        # its process is gone
    world.vm._allocations.pop('avatarforcing', None)
    world.mlm._handle_dead_process('avatarforcing', 1, 'sidecar')
    assert _until(lambda: world.starts == ['cpu_projector', 'gpu']), (
        f"the 4B did not move back up before the tick interval: {world.starts}")


def test_the_move_up_waits_for_the_4b_s_gap(world):
    _step_down(world)
    _face_loads(world)
    world.sched.in_flight = 1
    _face_unloads(world)
    world.mlm._process_swap_queue()               # a request is in flight: not this tick
    assert world.starts == ['cpu_projector']
    assert [e['name'] for e in world.mlm._swap_queue] == ['llm']
    world.sched.in_flight = 0
    world.mlm._process_swap_queue()               # the next tick, in its gap
    assert world.starts == ['cpu_projector', 'gpu']


def test_a_4b_no_start_here_served_has_nothing_to_give_back(world):
    """llm_mode() is None while no start of the 4B in this process has served: it was started
    elsewhere and adopted, and Nunba's starts that reuse a server end as no start of their own
    (rv_324a M1).  No step down was made from it, so the give-back has nothing to move: it answers
    "already at its best" and starts nothing.  (A step down from it reads it as the ladder's top
    mode: _step_down above.)"""
    assert world.vm.llm_mode() is None
    assert world.mlm._restore_chat_model(wait=False) is True
    assert world.starts == []
    assert world.notices == []


def test_a_restart_whose_start_reused_a_server_moved_nothing(world):
    """rv_324a M1 at the restart (hevolve-66e6, 20 Dec): the stop acted, but by the start another
    start's server served on the port, so this start reused it and spawned nothing.  The restart's
    own end said it served, so llm_mode answered the mode this restart asked for, the move read as
    made, and the person was told of a move that never happened.  Only the start that spawned
    says what serves; the restart's own say only held the room."""
    world.served_by_another = True
    assert world.mlm._move_chat_model('cpu_projector', 'moved to the CPU') is False
    assert world.starts == []
    assert world.vm.llm_mode() is None
    assert world.notices == []
    assert not world.vm.start_under_way('llm_main')


def _a_restart_reuses_the_step_down_s_server(w):
    """Installed #60, 20 Dec 15:24 IST: during the face's step down the watchdog queued a restart
    ('unloaded', which Nunba reads as 'gpu'); its start found the step down's server serving and
    reused it ("Server started by another process, reusing", 15:24:54).  That server keeps its
    cpu_projector room."""
    held = w.card.llm_mib
    w.served_by_another = True
    w.mlm._restart_llm('gpu')
    w.served_by_another = False
    w.card.free_mib -= held           # the server that serves is the step down's, in its room
    w.card.llm_mib = held
    w.vm._allocations['llm'] = _gb(held)


def test_after_a_reused_restart_the_4b_still_moves_back_up_when_the_face_leaves(world):
    """Installed #60, 20 Dec (rv_324a M1): the reused restart's end said 'gpu' served, so when the
    face left (16:49:02) the give-back read "already at its best" and the 4B stayed on the CPU
    projector with an 8K window for the rest of the session.  The mode a spawn gave stays the
    chat model's mode until another spawn serves."""
    _step_down(world)
    _face_loads(world)
    _a_restart_reuses_the_step_down_s_server(world)
    assert world.vm.llm_mode() == 'cpu_projector'
    _face_unloads(world)
    world.mlm._process_swap_queue()
    assert world.starts == ['cpu_projector', 'gpu']
    assert world.vm.llm_mode() == 'gpu'


def test_after_a_reused_restart_a_step_down_never_restarts_into_the_mode_it_has(world):
    """Installed #60, 20 Dec 16:50:56 (hevolve-66e6): with llm_mode reading 'gpu' over a
    cpu_projector server, the face's next step down restarted the 4B 'gpu -> cpu_projector': a
    ~24 s gap with no chat model that freed nothing.  A step down reads the mode the server has,
    so any restart it makes is a move to another mode."""
    _step_down(world)
    _face_loads(world)
    _a_restart_reuses_the_step_down_s_server(world)
    world.mlm.step_chat_model_down(FACE, ['avatarforcing'], 'the face', 0.5)
    assert all(a != b for a, b in zip(world.starts, world.starts[1:])), world.starts
    assert world.vm.llm_mode() == world.starts[-1]


def test_the_4b_stays_down_while_the_face_holds_its_room_even_idle(world):
    """No ping-pong: the room the step made is the face's while it is on the GPU, starting,
    running or idle (an idle face still holds its memory)."""
    _step_down(world)
    assert [e['name'] for e in world.mlm._swap_queue] == ['llm']
    world.mlm._process_swap_queue()               # before the face's record is written
    _face_loads(world)
    world.mlm._process_swap_queue()               # while it runs
    world.mlm._models['avatarforcing'].priority = ml.ModelPriority.IDLE
    world.mlm._process_swap_queue()               # idle, still loaded
    assert world.starts == ['cpu_projector']
    _face_unloads(world)
    world.mlm._process_swap_queue()
    assert world.starts == ['cpu_projector', 'gpu']


def test_a_face_load_that_fails_gives_the_4b_its_room_back_at_once(world):
    """The load's own undo (ModelOrchestrator._undo_swap -> undo_swap) gives the step back."""
    _step_down(world)
    assert [e['name'] for e in world.mlm._swap_queue] == ['llm']
    world.mlm.undo_swap(FACE)
    assert world.starts == ['cpu_projector', 'gpu']
    assert list(world.mlm._swap_queue) == []


# ── A crash while stepped down (rv_proj MUST FIX 3) ───────────────────────────────────────────────

def _crash(w):
    """llama-server dies: its memory is free, its booking released, the watchdog queues it."""
    w.card.free_mib += w.card.llm_mib
    w.card.llm_mib = 0
    w.serving = False
    w.mlm._models['llm'] = ml.ModelState(name='llm', model_type='llm', device=ml.ModelDevice.GPU,
                                         priority=ml.ModelPriority.ACTIVE)
    w.mlm._handle_dead_process('llm', 1, 'llm_server')
    w.mlm._restart_pending['llm']['retry_after'] = 0      # due now
    w.mlm._process_restart_queue()


def test_a_crash_restart_while_the_face_holds_the_room_is_not_on_the_gpu(world):
    _step_down(world)
    _face_loads(world)
    _crash(world)
    assert world.starts[-1] != 'gpu', world.starts
    assert world.starts == ['cpu_projector', 'cpu_projector']


def test_a_crash_restart_after_the_face_left_is_on_the_gpu(world):
    _step_down(world)
    _face_loads(world)
    _face_unloads(world)
    _crash(world)
    assert world.starts[-1] == 'gpu'


# ── The face's own ladder is unchanged ────────────────────────────────────────────────────────────

@pytest.mark.parametrize('free_mib, measured, running, booked, answer', [
    (2048, {}, False, 0.0, 'gpu'),                                     # room: its 'gpu' mode
    (512, {}, False, 0.0, 'cpu_only'),                                 # no room, nothing measured
    (512, {'cpu_audio': (0.10, 1.2)}, False, 0.0, 'cpu_audio'),        # an offload mode that keeps up
    (512, {'cpu_audio': (0.10, 0.6)}, False, 0.0, 'cpu_only'),         # one that does not
    (512, {}, True, 1.0, 'gpu'),                                       # running: its own room counts
])
def test_the_face_s_own_ladder_answers_as_before(world, free_mib, measured, running, booked,
                                                 answer):
    world.card.free_mib = free_mib
    if booked:
        world.vm._allocations['avatarforcing'] = booked
    for mode, (peak, rtf) in measured.items():
        world.vm.record_mode_measurement('avatarforcing', mode, peak_gb=peak, rtf=rtf)
    assert world.vm.suggest_offload_mode('avatarforcing', need='live', running=running) == answer


def test_the_projector_share_is_recorded_and_kept(tmp_path, monkeypatch):
    """Nunba records the share at a GPU start of the 4B; it survives a restart of the app."""
    monkeypatch.chdir(tmp_path)
    vm = vmod.VRAMManager()
    vm.record_mode_measurement('llm_main', 'cpu_projector', share_gb=SHARE_GB)
    again = vmod.VRAMManager()
    assert again.mode_need_gb('llm_main', 'cpu_projector') == pytest.approx(
        vmod.VRAM_BUDGETS['llm_main'][0] - SHARE_GB)
    # Without a share recorded on this machine, the offload mode is never guessed.
    monkeypatch.chdir(tmp_path / 'agent_data')
    assert vmod.VRAMManager().mode_need_gb('llm_main', 'cpu_projector') is None
