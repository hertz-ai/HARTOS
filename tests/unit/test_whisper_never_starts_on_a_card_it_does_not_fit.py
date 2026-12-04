"""Whisper never starts on a graphics card it does not fit on.

Measured on build #20 (2026-12-02, voices144, 09:37-09:51 IST,
F:\\claude_scratch\\66e67cad\\build20_live\\nothing_rootcause.md): 67 of 144 clips
got no text because the one speech worker hung for its full 180 s twice, the
8 GB card at 7.9-8.0 GB (two llama-servers ~6 GB beside Whisper).  The app's
own check said "VRAM rejected: whisper_medium won't fit (free=0.8GB)" and the
worker started on the card anyway: _stt_call leaves the worker's run_mode at
None, which gpu_worker reads as a GPU worker (it books, and its child sees
CUDA), and the load picks cuda whenever CTranslate2 sees a device.  Whisper
small does not remove this: its budget row needs 1.0 GB and it was measured at
up to 0.83 GB on that card, with 0.8 GB free.

The rule (design whisper_on_the_ladder.md, in review): the worker is placed
before it starts, by the one placement ladder the speech labeller uses.  These
tests hold only what any placement must give: a worker started on the card
fits there, and a card with room still gets Whisper.

    python -m pytest tests/unit/test_whisper_never_starts_on_a_card_it_does_not_fit.py -q --noconftest
"""
import importlib
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.service_tools import whisper_tool as wt  # noqa: E402

# The package exports the vram_manager INSTANCE under the module's name.
vm = importlib.import_module('integrations.service_tools.vram_manager')

ON_THE_CARD = (None, 'gpu')    # gpu_worker: these book VRAM and see CUDA


class _Worker:
    """The STT worker as _stt_call sees it: not running yet, so this request
    starts it.  Records where it was placed and the size it was asked for."""

    def __init__(self):
        self.run_mode, self.variant, self.vram_budget = None, None, 'whisper_base'
        self.started = []

    def is_alive(self):
        return False

    def call(self, req):
        self.started.append((self.run_mode, req.get('model_size'), self.vram_budget))
        return {'text': '', 'language': 'en'}

    def stop(self):
        pass


class _Card(unittest.TestCase):
    """An NVIDIA card with ``free_gb`` free and nothing else held back; the
    catalog's pick is Whisper small (1eebeb009)."""

    def _start(self, free_gb, cuda=True):
        # Nothing read from this machine: no measured modes, 16 GB of RAM
        # free, and Whisper small's catalog RAM (rv_ladder F9).
        worker = _Worker()
        gpu = {'cuda_available': cuda, 'metal_available': False,
               'name': 'NVIDIA GeForce RTX 3070' if cuda else None,
               'total_gb': 8.0 if cuda else 0.0}
        with mock.patch.object(wt, '_stt_tool', worker), \
                mock.patch.object(wt, '_stt_worker_size', None), \
                mock.patch.object(wt, '_stt_worker_cannot_start', None), \
                mock.patch.object(wt, 'faster_whisper_model_size', lambda: 'small'), \
                mock.patch.object(vm.vram_manager, 'detect_gpu', lambda: gpu), \
                mock.patch.object(vm.vram_manager, 'get_free_vram', lambda: free_gb), \
                mock.patch.object(vm.vram_manager, 'llm_reserve_gb', lambda: 0.0), \
                mock.patch.object(vm.vram_manager, '_mode_row', lambda *a: None), \
                mock.patch.object(vm, '_free_ram_gb', lambda: 16.0), \
                mock.patch.object(vm, '_declared_ram_gb', lambda name: 1.5):
            wt._stt_call({'action': 'transcribe', 'audio_path': 'x.wav'})
        self.assertEqual(len(worker.started), 1, worker.started)
        return worker.started[0]

    def test_a_full_card_does_not_get_whisper_small(self):
        """RED on 843fc0134: the worker starts as a GPU worker (run_mode None)
        with small, on a card with 0.8 GB free.  Now small starts on the CPU,
        the owner's size kept (12-02)."""
        run_mode, size, budget = self._start(free_gb=0.8)
        need = vm.VRAM_BUDGETS[budget][0]
        self.assertFalse(run_mode in ON_THE_CARD and need > 0.8,
                         'started on the card with %.1f GB free, needing %.1f GB '
                         '(run_mode %r, size %r)' % (0.8, need, run_mode, size))
        self.assertEqual((run_mode, size), ('cpu', 'small'))

    def test_a_box_without_cuda_still_hears(self):
        """GUARD (rv_ladder F1): a CPU-only, AMD or macOS box starts Whisper on
        the CPU, as it decodes today; speech input is never switched off."""
        self.assertEqual(self._start(free_gb=0.0, cuda=False)[:2], ('cpu', 'small'))

    def test_a_card_with_room_still_gets_whisper(self):
        """GUARD: 6 GB free, the card is used."""
        run_mode, size, _budget = self._start(free_gb=6.0)
        self.assertIn(run_mode, ON_THE_CARD)
        self.assertEqual(size, 'small')


class TheCpuRungKnowsWhispersRam(unittest.TestCase):
    """rv_ladder F1: the ladder's 'cpu' rung reads a model's RAM from its
    catalog row by the ladder key.  Whisper's key is its budget key
    ('whisper_small') and its row is 'stt-faster-whisper-small', so the rung
    found no row, never passed, and every box would have said 'cpu_only'.  The
    row is found through the orchestrator's one catalog-id to budget-key map."""

    def test_the_budget_key_finds_the_faster_whisper_row(self):
        class _Row:
            ram_gb = 1.5

        class _Catalog:
            def get(self, model_id):
                return _Row() if model_id == 'stt-faster-whisper-small' else None

        with mock.patch('integrations.service_tools.model_catalog.get_catalog', lambda: _Catalog()):
            self.assertEqual(vm._declared_ram_gb('whisper_small'), 1.5)
            self.assertIsNone(vm._declared_ram_gb('no_such_model'))


if __name__ == '__main__':
    unittest.main()
