"""Under 10 GB of GPU memory there is no draft model, so no draft call.

Owner decision (review of HARTOS #165, 22 Dec): with no HEVOLVE_DRAFT_LLM_URL
the draft is the MAIN model, and a box under 10 GB has no draft model of its
own.  It used to send the draft classifier prompt to the main llama-server
anyway; on a box with no GPU that came back empty after its whole wait
(measured: 18 of 18 draft calls cut at 30 s with reply_len 0) and the same
turn then ran on the main model.  Now ``_check_draft_first_gates`` returns the
existing "no draft" result and the turn goes straight to the casual chat.
"""
import os
import sys
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

MAIN_URL = 'http://127.0.0.1:8080/v1'
DRAFT_URL = 'http://127.0.0.1:8090/v1'


def _vram_manager_module():
    """The module, not the singleton: integrations.service_tools re-exports the
    VRAMManager instance under the same name, which shadows the submodule in a
    ``from integrations.service_tools import vram_manager``."""
    import importlib
    return importlib.import_module('integrations.service_tools.vram_manager')


class TestCurrentGpuTier:

    @pytest.mark.parametrize('gpu, expected', [
        ({'total_gb': 0.0, 'cuda_available': False}, 'none'),
        ({'total_gb': 8.0, 'cuda_available': True}, 'standard'),
        ({'total_gb': 12.0, 'cuda_available': True}, 'full'),
        ({'total_gb': 24.0, 'cuda_available': True}, 'ultra'),
        ({}, 'none'),
        # A Mac: Metal, unified memory as total_gb, no CUDA (detect_gpu's
        # darwin branch).  Its GPU is a GPU here (review of HARTOS #165).
        ({'total_gb': 16.0, 'cuda_available': False, 'metal_available': True}, 'full'),
        ({'total_gb': 8.0, 'cuda_available': False, 'metal_available': True}, 'standard'),
    ])
    def test_tier_comes_from_the_vram_manager_reading(self, monkeypatch, gpu, expected):
        vm = _vram_manager_module()
        monkeypatch.setattr(vm.vram_manager, 'detect_gpu', lambda: gpu)
        assert vm.current_gpu_tier().value == expected


@pytest.fixture
def dispatcher(monkeypatch):
    from integrations.agent_engine.model_registry import (
        ModelBackend,
        ModelRegistry,
        ModelTier,
    )
    from integrations.agent_engine.speculative_dispatcher import SpeculativeDispatcher
    reg = ModelRegistry()
    reg.register(ModelBackend(
        model_id='qwen3.5-0.8b-draft', display_name='Draft tier',
        tier=ModelTier.DRAFT,
        config_list_entry={'model': 'm', 'api_key': 'dummy',
                           'base_url': MAIN_URL, 'price': [0, 0]},
        avg_latency_ms=300.0, accuracy_score=0.45, cost_per_1k_tokens=0.0,
        is_local=True))
    # The draft server answers: only the new gate can stop the call.
    monkeypatch.setattr(SpeculativeDispatcher, '_draft_server_alive',
                        lambda self: True)
    d = SpeculativeDispatcher(model_registry=reg)
    d._dispatch_to_model = MagicMock(return_value='')
    return d


def _box(monkeypatch, *, kind='local', draft_url=MAIN_URL, gpu=None,
         gpu_error=None):
    """This node: its LLM kind, its draft URL and its GPU reading."""
    import core.autogen_config as ac
    import core.port_registry as pr
    vm = _vram_manager_module()
    monkeypatch.setattr(ac, 'resolve_llm_backend', lambda: (kind, {'model': 'm'}))
    monkeypatch.setattr(pr, 'get_local_llm_url', lambda: MAIN_URL)
    monkeypatch.setattr(pr, 'get_local_draft_url', lambda: draft_url)

    def _detect():
        if gpu_error is not None:
            raise gpu_error
        return gpu
    monkeypatch.setattr(vm.vram_manager, 'detect_gpu', _detect)


def _turn(dispatcher):
    return dispatcher.dispatch_draft_first(prompt='hi there', user_id='u1')


NO_GPU = {'total_gb': 0.0, 'cuda_available': False}
GPU_8GB = {'total_gb': 8.0, 'cuda_available': True}
GPU_12GB = {'total_gb': 12.0, 'cuda_available': True}
GPU_24GB = {'total_gb': 24.0, 'cuda_available': True}
MAC_8GB = {'total_gb': 8.0, 'cuda_available': False, 'metal_available': True}
MAC_16GB = {'total_gb': 16.0, 'cuda_available': False, 'metal_available': True}


class TestNoDraftCallUnder10GB:

    @pytest.mark.parametrize('gpu', [NO_GPU, GPU_8GB, MAC_8GB])
    def test_under_10gb_the_turn_gets_the_no_draft_result_and_no_call(
            self, dispatcher, monkeypatch, gpu):
        _box(monkeypatch, gpu=gpu)
        out = _turn(dispatcher)
        assert out['error'] == 'no_draft_model'
        assert out['response'] == ''
        assert out['delegate'] == 'none'
        dispatcher._dispatch_to_model.assert_not_called()

    @pytest.mark.parametrize('gpu', [GPU_12GB, GPU_24GB, MAC_16GB])
    def test_at_10gb_or_more_the_draft_call_is_made(self, dispatcher, monkeypatch, gpu):
        _box(monkeypatch, gpu=gpu)
        out = _turn(dispatcher)
        assert out.get('error') != 'no_draft_model'
        dispatcher._dispatch_to_model.assert_called_once()

    def test_a_separate_draft_server_is_called_under_10gb(self, dispatcher, monkeypatch):
        """HEVOLVE_DRAFT_LLM_URL names a draft of its own: that is a draft model."""
        _box(monkeypatch, draft_url=DRAFT_URL, gpu=GPU_8GB)
        _turn(dispatcher)
        dispatcher._dispatch_to_model.assert_called_once()

    def test_an_api_node_is_called_whatever_the_local_gpu(self, dispatcher, monkeypatch):
        """Its draft is the configured API; the local GPU says nothing about it."""
        _box(monkeypatch, kind='api', gpu=NO_GPU)
        _turn(dispatcher)
        dispatcher._dispatch_to_model.assert_called_once()

    def test_an_unreadable_gpu_keeps_the_draft_call(self, dispatcher, monkeypatch):
        _box(monkeypatch, gpu_error=RuntimeError('nvidia-smi hung'))
        _turn(dispatcher)
        dispatcher._dispatch_to_model.assert_called_once()

