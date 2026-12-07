"""A model whose experts sit in system RAM: its engram, its MTP and its context.

Owner, 2026-12-04: "we need to start supporting qwen4 35B A3B via quant within
5GB VRAM" and "hope we will setup with engram added to framework similar to
mtp and vison projector in model management".  His answers: MTP OFF when the
experts are in RAM (--cpu-moe; measured 09-25 at 6.5 tok/s against 12.6-15.2
without it), UD-Q3_K_XL as a fixed preset.  Design:
F:/claude_scratch/3a9b530c/design_1204/qwen4_engram_design.md.

Four answers, all in model_catalog beside moe_offload_args, asked at the spawn
points that already ask it:

  * engram_args -- the engram n-gram table (Qwen4's per_layer_token_embd, the
    repo's second shard) is passed as ``--ple FILE -ot per_layer_token_embd=CPU``,
    only to a llama-server whose --help lists --ple, asked the way MTP is;
  * mtp_spec_args -- every caller says whether the experts are in RAM, and
    then MTP stays off;
  * experts_in_ram -- the one reader of moe_offload_args' answer;
  * non_expert_bytes -- what a context size is measured against: the
    non-expert bytes while the experts are in RAM, not the whole file.  A
    19 GiB MoE on a card with 5 GiB free was sized as if all 19 GiB sat on it,
    which is negative headroom and the smallest tier (4096), under the ~8K
    tool schema.

The GGUF reader, the --help probe, the GPU reading and Popen are the injected
boundaries; nothing here writes a GiB-scale file or starts a process.
"""
import os
import sys
import types
from types import SimpleNamespace

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

os.environ.setdefault('HEVOLVE_DB_PATH', ':memory:')

import integrations.service_tools.model_catalog as mc  # noqa: E402

GIB = 1024 ** 3

# Qwen4-35B-A3B UD-Q3_K_XL shard 1: 19,360,743,520 bytes (HF API, 12-04).
# The non-expert share is not measured yet; 2.0 GiB stands in for it.
QWEN4_BYTES = 19_360_743_520
QWEN4_NON_EXPERT = 2 * GIB
ENGRAM = 'engram-Qwen4-35B-A3B-IQ4_NL.gguf'

_HELP_NEW = ('--spec-type none,draft-simple,draft-mtp,ngram-simple\n'
             '--shard, --ple FNAME,...   extra GGUF shards to load\n')
_HELP_MTP_ONLY = '--spec-type none,draft-simple,draft-mtp,ngram-simple\n'


def qwen4_facts(mtp=True):
    return {'architecture': 'qwen4moe', 'weight_bytes': QWEN4_BYTES,
            'moe': True, 'experts_total': 256, 'experts_used': 8,
            'expert_bytes': QWEN4_BYTES - QWEN4_NON_EXPERT,
            'non_expert_bytes': QWEN4_NON_EXPERT, 'block_count': 40,
            'mtp': mtp, 'mtp_layers': 1 if mtp else 0}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv('HEVOLVE_LLAMA_MTP_N', raising=False)
    mc._server_help_cache.clear()
    yield
    mc._server_help_cache.clear()


@pytest.fixture
def binary(tmp_path):
    b = tmp_path / 'llama-server.exe'
    b.write_bytes(b'x')
    return str(b)


def _help(monkeypatch, text, calls=None):
    def probe(cmd, timeout=10.0, **kw):
        if calls is not None:
            calls.append(list(cmd))
        return None if text is None else SimpleNamespace(
            returncode=0, stdout=text, stderr='')
    monkeypatch.setattr('core.subprocess_safe.run_probe', probe)


def _facts(monkeypatch, facts):
    monkeypatch.setattr(mc, 'read_gguf_facts', lambda path: dict(facts))


# -- engram_args -------------------------------------------------------------

class TestTheEngramIsLoadedOffTheGpu:
    def test_an_engram_on_a_server_that_has_ple_is_loaded_and_kept_off_the_gpu(
            self, monkeypatch, binary):
        _help(monkeypatch, _HELP_NEW)
        assert mc.engram_args('F:/m/' + ENGRAM, binary) == [
            '--ple', 'F:/m/' + ENGRAM, '-ot', 'per_layer_token_embd=CPU']

    def test_no_engram_gives_nothing_and_says_so(self, monkeypatch, binary,
                                                 caplog):
        _help(monkeypatch, _HELP_NEW)
        with caplog.at_level('DEBUG', logger='ModelCatalog'):
            assert mc.engram_args(None, binary) == []
        assert any('engram' in r.getMessage() for r in caplog.records)

    def test_an_old_server_is_never_handed_ple_and_the_log_names_the_build(
            self, monkeypatch, binary, caplog):
        """An unknown flag makes llama-server exit at startup."""
        _help(monkeypatch, _HELP_MTP_ONLY)
        with caplog.at_level('WARNING', logger='ModelCatalog'):
            assert mc.engram_args('F:/m/' + ENGRAM, binary) == []
        said = ' '.join(r.getMessage() for r in caplog.records)
        assert '--ple' in said and '12969' in said

    @pytest.mark.parametrize('why', ['no answer', 'missing binary'])
    def test_a_server_that_cannot_answer_is_treated_as_too_old(
            self, monkeypatch, tmp_path, binary, why):
        _help(monkeypatch, None)
        path = binary if why == 'no answer' else str(tmp_path / 'gone.exe')
        assert mc.engram_args('F:/m/' + ENGRAM, path) == []

    def test_mtp_and_the_engram_ask_the_binary_once_between_them(
            self, monkeypatch, binary):
        """One --help probe per binary answers every flag question."""
        _facts(monkeypatch, qwen4_facts())
        calls = []
        _help(monkeypatch, _HELP_NEW, calls)
        mc.mtp_spec_args('q.gguf', binary, experts_in_ram=False)
        mc.engram_args('F:/m/' + ENGRAM, binary)
        mc.engram_args('F:/m/' + ENGRAM, binary)
        assert len(calls) == 1 and calls[0][-1] == '--help'


# -- mtp_spec_args: where the experts are ------------------------------------

class TestMtpIsOffWhileTheExpertsAreInRam:
    def test_mtp_stays_off_while_the_experts_are_in_ram(self, monkeypatch,
                                                        binary, caplog):
        _facts(monkeypatch, qwen4_facts())
        _help(monkeypatch, _HELP_NEW)
        with caplog.at_level('INFO', logger='ModelCatalog'):
            assert mc.mtp_spec_args('q.gguf', binary, experts_in_ram=True) == []
        assert any('RAM' in r.getMessage() for r in caplog.records)

    def test_mtp_stays_on_when_the_experts_are_on_the_gpu(self, monkeypatch,
                                                          binary):
        _facts(monkeypatch, qwen4_facts())
        _help(monkeypatch, _HELP_NEW)
        assert mc.mtp_spec_args('q.gguf', binary, experts_in_ram=False) == [
            '--spec-type', 'draft-mtp', '--spec-draft-n-max', '3']

    def test_the_override_cannot_turn_mtp_on_with_the_experts_in_ram(
            self, monkeypatch, binary):
        _facts(monkeypatch, qwen4_facts())
        _help(monkeypatch, _HELP_NEW)
        monkeypatch.setenv('HEVOLVE_LLAMA_MTP_N', '3')
        assert mc.mtp_spec_args('q.gguf', binary, experts_in_ram=True) == []

    def test_every_caller_must_say_where_the_experts_are(self, monkeypatch,
                                                         binary):
        _facts(monkeypatch, qwen4_facts())
        _help(monkeypatch, _HELP_NEW)
        with pytest.raises(TypeError):
            mc.mtp_spec_args('q.gguf', binary)


# -- experts_in_ram / non_expert_bytes ---------------------------------------

class TestWhatTheGpuHolds:
    def test_experts_in_ram_reads_the_placement_moe_offload_args_gave(
            self, monkeypatch):
        _facts(monkeypatch, qwen4_facts())
        assert mc.experts_in_ram(mc.moe_offload_args('q.gguf', 5.0)) is True
        assert mc.experts_in_ram(mc.moe_offload_args('q.gguf', 64.0)) is False
        assert mc.experts_in_ram([]) is False
        assert mc.experts_in_ram(None) is False

    def test_with_the_experts_in_ram_the_gpu_holds_the_non_expert_bytes(
            self, monkeypatch):
        _facts(monkeypatch, qwen4_facts())
        assert mc.non_expert_bytes('q.gguf') == QWEN4_NON_EXPERT

    def test_a_split_that_was_not_read_is_not_a_free_model(self, monkeypatch):
        """No measured expert bytes: no answer (the guard mark_downloaded
        keeps), so the caller keeps the whole file and never reads the model
        as nearly free."""
        facts = qwen4_facts()
        facts['expert_bytes'] = 0
        facts['non_expert_bytes'] = 1024
        _facts(monkeypatch, facts)
        assert mc.non_expert_bytes('q.gguf') is None

    @pytest.mark.parametrize('facts', [
        {},                                                   # unreadable
        {'architecture': 'qwen35', 'weight_bytes': 4 * GIB,   # dense
         'moe': False, 'mtp': False}])
    def test_a_file_with_no_expert_split_has_no_answer(self, monkeypatch, facts):
        _facts(monkeypatch, facts)
        assert mc.non_expert_bytes('q.gguf') is None


# -- MODEL_WEIGHT_BYTES ------------------------------------------------------

@pytest.mark.parametrize('name, size', [
    ('Qwen4-35B-A3B-UD-Q3_K_XL-00001-of-00002.gguf', 19_360_743_520),
    (ENGRAM, 11_520_258_240),
    ('mmproj-Qwen4-35B-A3B-F16.gguf', 899_283_200),
])
def test_the_qwen4_files_have_their_hf_sizes_and_say_they_are_not_measured(
        name, size):
    assert mc.model_weight_bytes(name) == size
    prov = mc.model_weight_provenance(name)
    assert prov.startswith('estimate') and 'HF API' in prov
    assert 'not measured' in prov


# -- llamacpp_manager: the onboarding spawn ----------------------------------

@pytest.fixture
def box(monkeypatch, tmp_path):
    """llamacpp_manager on a box whose readings the test sets (the same
    boundaries test_get_optimal_params_asks_the_one_fit_rule mocks)."""
    from integrations.service_tools import llamacpp_manager as lcm
    path = tmp_path / 'Qwen4-35B-A3B-UD-Q3_K_XL-00001-of-00002.gguf'
    path.write_bytes(b'GGUF')
    exe = tmp_path / 'llama-server.exe'
    exe.write_bytes(b'x')
    state = {'gpu': {'name': 'NVIDIA GeForce RTX 3070 Laptop GPU',
                     'total_gb': 8.0, 'free_gb': 5.0, 'cuda_available': True},
             'ram_gb': 32.0, 'facts': qwen4_facts(), 'path': str(path),
             'exe': str(exe)}
    mgr = lcm.LlamaCppManager()
    state['mgr'] = mgr
    monkeypatch.setattr(mgr, '_get_gpu_info', lambda: dict(state['gpu']))
    monkeypatch.setitem(sys.modules, 'psutil', types.SimpleNamespace(
        virtual_memory=lambda: types.SimpleNamespace(
            available=state['ram_gb'] * GIB)))
    monkeypatch.setattr(
        mc, 'read_gguf_facts',
        lambda p: dict(state['facts']) if str(p) == state['path'] else {})

    class _NoResidency:
        def get_by_weight_file(self, p):
            return None

    monkeypatch.setattr(mc, 'get_catalog', lambda: _NoResidency())
    _help(monkeypatch, _HELP_NEW)
    return state


class TestTheOnboardingSpawn:
    def test_ctx_for_a_moe_with_its_experts_in_ram_is_sized_from_what_the_gpu_holds(
            self, box):
        """19 GiB MoE, 5 GiB free: the whole file says negative headroom and
        4096; the 2 GiB the GPU holds leaves 3 GiB."""
        from core.llama_geometry import CTX_TIERS, derive_ctx_size
        p = box['mgr'].get_optimal_params(box['path'])
        assert '--cpu-moe' in p['extra_args']
        assert p['ctx_size'] == derive_ctx_size(5.0, QWEN4_NON_EXPERT / GIB)
        assert p['ctx_size'] != CTX_TIERS[-1][1]

    def _command(self, box, monkeypatch):
        from integrations.service_tools import llamacpp_manager as lcm
        mgr = box['mgr']
        monkeypatch.setattr(mgr, 'get_server_binary', lambda: box['exe'])
        seen = {}

        class _Proc:
            pid = 4242

        def _popen(cmd, **kw):
            seen['cmd'] = cmd
            return _Proc()
        monkeypatch.setattr(lcm.subprocess, 'Popen', _popen)
        assert mgr._spawn_locked(box['path'], 8099) is not None
        return seen['cmd']

    def test_the_spawn_runs_no_mtp_while_the_experts_are_in_ram(
            self, box, monkeypatch):
        cmd = self._command(box, monkeypatch)
        assert '--cpu-moe' in cmd
        assert '--spec-type' not in cmd

    def test_the_spawn_keeps_mtp_when_the_whole_model_fits_the_gpu(
            self, box, monkeypatch):
        box['gpu']['free_gb'] = 64.0
        box['gpu']['total_gb'] = 80.0
        cmd = self._command(box, monkeypatch)
        assert '--cpu-moe' not in cmd
        assert cmd[cmd.index('--spec-type') + 1] == 'draft-mtp'


# -- model_lifecycle: the direct launch --------------------------------------

def _models_home(monkeypatch, tmp_path, files):
    """A home whose ~/.nunba/models holds ``files`` ({name: size})."""
    home = tmp_path / 'home'
    models = home / '.nunba' / 'models'
    models.mkdir(parents=True)
    for name, size in files.items():
        (models / name).write_bytes(b'GGUF' + bytes(size))
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.setenv('HOME', str(home))
    return models


class TestTheDirectLaunch:
    def test_the_engram_is_found_beside_the_model_like_its_projector(
            self, monkeypatch, tmp_path):
        from integrations.service_tools.model_lifecycle import (
            ModelLifecycleManager)
        models = _models_home(monkeypatch, tmp_path, {
            'Qwen4-35B-A3B-UD-Q3_K_XL-00001-of-00002.gguf': 300,
            ENGRAM: 200,
            'mmproj-Qwen4-35B-A3B-F16.gguf': 100})
        model, projector, engram = ModelLifecycleManager._find_model_files()
        assert model == str(models / 'Qwen4-35B-A3B-UD-Q3_K_XL-00001-of-00002.gguf')
        assert projector == str(models / 'mmproj-Qwen4-35B-A3B-F16.gguf')
        assert engram == str(models / ENGRAM)

    def test_an_engram_is_never_launched_as_the_model(self, monkeypatch,
                                                      tmp_path):
        """The engram is the bigger file here; it is a companion, never the
        model, exactly as a projector is never the model."""
        from integrations.service_tools.model_lifecycle import (
            ModelLifecycleManager)
        models = _models_home(monkeypatch, tmp_path, {
            'Qwen3.5-4B-UD-Q4_K_XL.gguf': 100, ENGRAM: 900})
        model, _projector, engram = ModelLifecycleManager._find_model_files()
        assert model == str(models / 'Qwen3.5-4B-UD-Q4_K_XL.gguf')
        assert engram == str(models / ENGRAM)

    def test_the_command_loads_the_engram_and_runs_no_mtp_with_the_experts_in_ram(
            self, monkeypatch, tmp_path):
        from unittest.mock import patch

        from integrations.service_tools import model_lifecycle as ml
        from integrations.service_tools.vram_manager import vram_manager
        exe = tmp_path / 'llama-server.exe'
        exe.write_bytes(b'x')
        model = tmp_path / 'Qwen4-35B-A3B-UD-Q3_K_XL-00001-of-00002.gguf'
        model.write_bytes(b'GGUF')
        engram = tmp_path / ENGRAM
        engram.write_bytes(b'GGUF')
        monkeypatch.setenv('TEMP', str(tmp_path))         # the launch's log
        monkeypatch.setattr(ml.ModelLifecycleManager, '_find_llama_server_binary',
                            staticmethod(lambda: str(exe)))
        monkeypatch.setattr(ml.ModelLifecycleManager, '_find_model_files',
                            staticmethod(lambda: (str(model), None, str(engram))))
        monkeypatch.setattr(
            mc, 'read_gguf_facts',
            lambda p: qwen4_facts() if str(p) == str(model) else {})
        monkeypatch.setattr(vram_manager, 'get_free_vram', lambda: 5.0)
        _help(monkeypatch, _HELP_NEW)
        mgr = ml.ModelLifecycleManager()
        with patch('core.health_probe.probe_llm',
                   lambda *a, **k: {'status': 'down'}), \
                patch('subprocess.Popen') as popen:
            started = mgr._launch_llama_server_direct('gpu')
        fh = getattr(mgr, '_direct_llama_log_fh', None)
        if fh is not None and not fh.closed:
            fh.close()
        assert started is True
        cmd = popen.call_args.args[0]
        i = cmd.index('--ple')
        assert cmd[i:i + 4] == ['--ple', str(engram), '-ot',
                                'per_layer_token_embd=CPU']
        assert '--cpu-moe' in cmd
        assert '--spec-type' not in cmd
