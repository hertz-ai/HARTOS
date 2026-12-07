"""The catalog picks the approved Whisper small (int8_float16) for speech.

Build #20 (12-02) decoded with faster-whisper medium: select_best scores
quality * 100 + priority (+200 on the GPU, +50 on disk), and the STT rows gave
small 0.80 and medium 0.87 at the same priority 50, so medium won (387 to 380)
whenever it fit.  The 12-01 pipeline ablation's approved pick is Whisper small
int8_float16 (owner 12-01: "keep a generic model priority system"): the fix is
data in that one ranking, the small row's priority.

A saved catalog keeps its rows, and the STT populator skipped every saved row,
so an install's rows (all priority 50) would never change.  It now updates
them as the LLM seed does, keeping what the owner set and what the machine
knows.

Real: the STT rows (populate_stt_catalog), ModelCatalog.select_best, the
orchestrator's select_best, faster_whisper_model_size.  Stood in for: the GPU
reading (3.5 GB free), which sizes are on disk, and the capability tier.
"""
import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from integrations.service_tools import whisper_tool as wt  # noqa: E402

mc = importlib.import_module('integrations.service_tools.model_catalog')
mo = importlib.import_module('integrations.service_tools.model_orchestrator')
vm = importlib.import_module('integrations.service_tools.vram_manager')

SMALL, MEDIUM, LARGE = ('stt-faster-whisper-small', 'stt-faster-whisper-medium',
                        'stt-faster-whisper-large')
# #358 (owner 12-07): large-v3-turbo is a registry row so autosetup can fetch
# it for the bench; it is never the live pick until the bench and the owner
# say so.  Its id holds no 'whisper-large-v3': _find_entry_by_name matches by
# substring and the loader reports large-v3 as 'whisper-large-v3'.
TURBO = 'stt-faster-whisper-turbo'


def _remove(root):
    for f in sorted(Path(root).rglob('*'), key=lambda p: len(p.parts), reverse=True):
        f.unlink() if f.is_file() else f.rmdir()
    Path(root).rmdir()


class _Box(unittest.TestCase):
    """The owner's kind of box: an NVIDIA card with ``free_gb`` free, the full
    capability tier, and the STT rows in a catalog of the test's own."""

    def _catalog(self, path=None):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_remove, tmp)
        return mc.ModelCatalog(catalog_path=str(path or tmp / 'model_catalog.json'))

    def _size_on(self, catalog, on_disk, free_gb=3.5):
        for mid in on_disk:
            catalog.get(mid).downloaded = True
        sizes = {wt._CATALOG_ID_TO_FASTER_WHISPER_SIZE[mid] for mid in on_disk}
        with mock.patch.object(mo.ModelOrchestrator, '_scan_downloaded', lambda self: None):
            orch = mo.ModelOrchestrator(catalog=catalog)
        orch._get_compute_state = lambda: {'vram_free_gb': free_gb, 'ram_free_gb': 16.0,
                                           'gpu_available': True}
        with mock.patch.object(catalog, '_get_capability_tier', lambda: 'full'), \
                mock.patch.object(vm.vram_manager, 'llm_reserve_gb', lambda: 0.0), \
                mock.patch('integrations.service_tools.model_orchestrator.get_orchestrator',
                           lambda: orch), \
                mock.patch.object(wt, '_faster_whisper_model_cached', lambda s: s in sizes), \
                mock.patch.object(wt, '_download_in_background', lambda *a, **k: False), \
                mock.patch.dict(os.environ, {'HEVOLVE_STT_MODEL_SIZE': ''}):
            return wt.faster_whisper_model_size()


class TheApprovedSmallIsPicked(_Box):

    def test_small_and_medium_on_disk_with_3_5_gb_free_is_small(self):
        """RED at 6f3c7eb39: medium 87 + 50 + 250 = 387 beat small's 380."""
        catalog = self._catalog()
        wt.populate_stt_catalog(catalog)
        self.assertEqual(self._size_on(catalog, [SMALL, MEDIUM]), 'small')

    def test_with_large_on_disk_too_it_is_still_small(self):
        """The approved pick outranks every bigger size that fits."""
        catalog = self._catalog()
        wt.populate_stt_catalog(catalog)
        self.assertEqual(self._size_on(catalog, [SMALL, MEDIUM, LARGE]), 'small')

    def test_the_ranking_is_data_on_the_small_row(self):
        catalog = self._catalog()
        wt.populate_stt_catalog(catalog)
        small, medium, large = (catalog.get(m) for m in (SMALL, MEDIUM, LARGE))
        for bigger in (medium, large):
            self.assertGreater(small.quality_score * 100 + small.priority,
                               bigger.quality_score * 100 + bigger.priority, bigger.id)
        # The quality scores themselves are unchanged: medium still hears more.
        self.assertGreater(medium.quality_score, small.quality_score)


class TurboIsNeverTheLivePick(_Box):
    """#358: select_best adds 200 for a GPU fit and 50 for a model on disk
    (model_catalog select_best).  At priority 50 the turbo row on disk scored
    92 + 50 + 200 + 50 = 392 against small not on disk at 80 + 65 + 200 = 345,
    and faster_whisper_model_size loads what is on disk: a device that fetched
    turbo from the model page first would have decoded with it, unbenched."""

    def test_with_every_size_on_disk_it_is_still_small(self):
        catalog = self._catalog()
        wt.populate_stt_catalog(catalog)
        self.assertEqual(self._size_on(catalog, [SMALL, MEDIUM, LARGE, TURBO]), 'small')

    def test_turbo_on_disk_without_small_is_not_picked(self):
        catalog = self._catalog()
        wt.populate_stt_catalog(catalog)
        self.assertNotEqual(self._size_on(catalog, [TURBO]), 'large-v3-turbo')

    def test_turbo_ranks_below_small_even_with_the_on_disk_bonus(self):
        catalog = self._catalog()
        wt.populate_stt_catalog(catalog)
        small, turbo = catalog.get(SMALL), catalog.get(TURBO)
        self.assertGreater(small.quality_score * 100 + small.priority,
                           turbo.quality_score * 100 + turbo.priority + 50)

    def test_a_large_v3_load_is_not_booked_as_turbo(self):
        catalog = self._catalog()
        wt.populate_stt_catalog(catalog)
        with mock.patch.object(mo.ModelOrchestrator, '_scan_downloaded', lambda self: None):
            orch = mo.ModelOrchestrator(catalog=catalog)
        found = orch._find_entry_by_name('stt', 'whisper-large-v3')
        self.assertNotEqual(getattr(found, 'id', None), TURBO)


class ASavedCatalogGetsTheNewRanking(_Box):
    """This install's model_catalog.json holds the STT rows at priority 50,
    and the populator skipped saved rows (whisper_tool.py:1261-1262)."""

    def _saved(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_remove, tmp)
        path = tmp / 'model_catalog.json'
        old = mc.ModelCatalog(catalog_path=str(path))
        wt.populate_stt_catalog(old)
        for mid in (SMALL, MEDIUM, LARGE):
            row = old.get(mid)
            row.priority = 50                  # the rows as build #20 saved them
        small = old.get(SMALL)
        small.enabled, small.pinned = False, True
        small.idle_timeout_s = 900             # the owner's admin-UI edit
        old._save()
        return path

    def test_populate_updates_the_saved_rows_priority(self):
        """RED at 6f3c7eb39: the saved row kept priority 50."""
        catalog = mc.ModelCatalog(catalog_path=str(self._saved()))
        self.assertEqual(catalog.get(SMALL).priority, 50)
        catalog._claimed_this_run = set()
        wt.populate_stt_catalog(catalog)
        fresh = self._catalog()
        wt.populate_stt_catalog(fresh)
        self.assertEqual(catalog.get(SMALL).priority, fresh.get(SMALL).priority)
        self.assertGreater(catalog.get(SMALL).priority, 50)
        # Claimed, so the stale sweep keeps it.
        self.assertIn(SMALL, catalog._claimed_this_run)

    def test_what_the_owner_set_and_the_machine_knows_is_kept(self):
        """GUARD (the populator skipped saved rows at 6f3c7eb39)."""
        catalog = mc.ModelCatalog(catalog_path=str(self._saved()))
        catalog.get(SMALL).downloaded = True   # as the orchestrator's disk scan finds it
        wt.populate_stt_catalog(catalog)
        small = catalog.get(SMALL)
        self.assertEqual((small.enabled, small.pinned, small.downloaded, small.idle_timeout_s),
                         (False, True, True, 900))


class OneWayUpdatesASavedSeededRow(_Box):
    """rv_stt2 F2 on 1eebeb009: the STT populator copied the LLM seed's
    saved-row update (override the row, carry what the machine measured).
    Both seeds now go through one ModelCatalog method, so a fix to it reaches
    both (owner 12-02: "zero parallel mechanisms")."""

    LLM = 'llm-qwen3.5-4b'

    def test_both_seeds_update_a_saved_row_through_one_catalog_method(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_remove, tmp)
        path = tmp / 'model_catalog.json'
        old = mc.ModelCatalog(catalog_path=str(path))
        old._populate_llm_models()
        wt.populate_stt_catalog(old)
        self.assertTrue(old.record_residency(SMALL, vram_gb=0.9))
        self.assertTrue(old.record_residency(self.LLM, vram_gb=3.1))

        catalog = mc.ModelCatalog(catalog_path=str(path))
        updated = []
        real = mc.ModelCatalog.update_seeded

        def _seen(cat, model_id, **definition):
            updated.append(model_id)
            return real(cat, model_id, **definition)

        with mock.patch.object(mc.ModelCatalog, 'update_seeded', _seen):
            catalog._populate_llm_models()
            wt.populate_stt_catalog(catalog)
        self.assertIn(self.LLM, updated)
        self.assertIn(SMALL, updated)
        # What the machine measured survives both seeds.
        self.assertEqual(catalog.residency(SMALL)['vram_gb'], 0.9)
        self.assertEqual(catalog.residency(self.LLM)['vram_gb'], 3.1)


if __name__ == '__main__':
    unittest.main()
