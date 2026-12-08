"""
Unit tests for the 4 subsystem catalog populators.

Each test uses a fresh ModelCatalog instance backed by a temp file so
there is zero interaction with the real on-disk catalog or any singleton.

Populators under test:
  - populate_tts_catalog    (integrations.channels.media.tts_router)
  - populate_stt_catalog    (integrations.service_tools.whisper_tool)
  - populate_vlm_catalog    (integrations.vision.lightweight_backend)
  - populate_videogen_catalog (integrations.service_tools.media_agent)
"""

import os
import tempfile
import pytest

from integrations.service_tools.model_catalog import ModelCatalog, ModelType


# ─── Helpers ────────────────────────────────────────────────────────────────

def fresh_catalog() -> ModelCatalog:
    """Return a ModelCatalog that reads/writes to a throw-away temp file.

    The file does not exist yet, so _load() is a no-op and the catalog
    starts completely empty.
    """
    tmp = tempfile.NamedTemporaryFile(suffix='.json', delete=False)
    tmp.close()
    os.unlink(tmp.name)          # remove so the catalog sees "no file"
    return ModelCatalog(catalog_path=tmp.name)


def live_tts_count() -> int:
    """One catalog entry per code-shipped TTS registry engine.

    Derived from the live registry, never hardcoded: the engine ladder is
    tuned over time and a magic number here goes stale silently (it sat at
    12 while the registry grew to 15 — piper/makeittalk returned, the
    European/CJK ladder landed).  Reads the module attribute at call time
    so it also reflects the post-populate registry state.
    """
    from integrations.channels.media import tts_router
    return len(tts_router.ENGINE_REGISTRY)


# ═══════════════════════════════════════════════════════════════════════════
# TTS — populate_tts_catalog
# ═══════════════════════════════════════════════════════════════════════════

class TestPopulateTtsCatalog:
    """Tests for populate_tts_catalog from integrations.channels.media.tts_router."""

    # The exact contents of ENGINE_REGISTRY change as the ladder is tuned —
    # the count is DERIVED from the live registry (a hardcoded 12 here went
    # stale against a 15-engine registry, task #16) and EXPECTED_IDS pins
    # only the load-bearing IDs as a subset check.
    @property
    def EXPECTED_COUNT(self):
        return live_tts_count()

    EXPECTED_IDS = {
        'tts-chatterbox-turbo',
        'tts-cosyvoice3',
        'tts-f5-tts',
        'tts-indic-parler',
        'tts-omnivoice',
        'tts-chatterbox-ml',
        'tts-pocket-tts',
        'tts-kokoro',
        'tts-espeak',
        # Back in the default registry since the model unification:
        # piper (bundled in-process CPU fallback, tool_module=None) and
        # makeittalk (cloud) — both dispatch in-process/engine-specific,
        # not via the tool_module or reflection shapes.
        'tts-piper',
        'tts-makeittalk',
    }

    # These IDs must also appear as keys in ModelOrchestrator._CATALOG_TO_VRAM_KEY
    # (the subset that have GPU VRAM > 0). Kokoro is GPU_PREFERRED with
    # vram_key='tts_kokoro', so it registers a VRAM budget entry too.
    GPU_IDS_IN_VRAM_KEY = {
        'tts-chatterbox-turbo',
        'tts-f5-tts',
        'tts-indic-parler',
        'tts-cosyvoice3',
        'tts-chatterbox-ml',
        'tts-kokoro',
    }

    @pytest.fixture
    def catalog(self):
        return fresh_catalog()

    @pytest.fixture
    def populated(self, catalog):
        from integrations.channels.media.tts_router import populate_tts_catalog
        populate_tts_catalog(catalog)
        return catalog

    # ── entry count ─────────────────────────────────────────────────────────

    def test_correct_number_of_entries(self, catalog):
        from integrations.channels.media.tts_router import populate_tts_catalog
        added = populate_tts_catalog(catalog)
        assert added == self.EXPECTED_COUNT

    def test_all_expected_ids_registered(self, populated):
        registered = {e.id for e in populated.list_all()}
        assert self.EXPECTED_IDS.issubset(registered), (
            f"Missing IDs: {self.EXPECTED_IDS - registered}"
        )

    # ── IDs use hyphens not underscores ─────────────────────────────────────

    def test_ids_use_hyphens_not_underscores(self, populated):
        tts_entries = populated.list_by_type('tts')
        bad = [e.id for e in tts_entries if '_' in e.id.lstrip('tts-')]
        assert bad == [], (
            f"TTS catalog IDs must not contain underscores: {bad}"
        )

    def test_known_hyphen_ids_exist(self, populated):
        """Spot-check the most important IDs exist with hyphens."""
        for expected_id in ('tts-chatterbox-turbo', 'tts-f5-tts',
                            'tts-indic-parler', 'tts-chatterbox-ml'):
            assert populated.get(expected_id) is not None, (
                f"Expected catalog entry '{expected_id}' not found"
            )

    # ── IDs match _CATALOG_TO_VRAM_KEY ──────────────────────────────────────

    def test_gpu_ids_match_catalog_to_vram_key(self, populated):
        from integrations.service_tools.model_orchestrator import ModelOrchestrator
        vram_key_map = ModelOrchestrator._CATALOG_TO_VRAM_KEY
        for mid in self.GPU_IDS_IN_VRAM_KEY:
            assert mid in vram_key_map, (
                f"GPU TTS entry '{mid}' missing from _CATALOG_TO_VRAM_KEY"
            )

    # ── idempotency ──────────────────────────────────────────────────────────

    def test_idempotent_second_call_adds_zero(self, catalog):
        from integrations.channels.media.tts_router import populate_tts_catalog
        first = populate_tts_catalog(catalog)
        second = populate_tts_catalog(catalog)
        assert first == self.EXPECTED_COUNT
        assert second == 0, (
            "Second populate_tts_catalog call should add 0 (already registered)"
        )

    def test_idempotent_total_count_unchanged(self, catalog):
        from integrations.channels.media.tts_router import populate_tts_catalog
        populate_tts_catalog(catalog)
        count_after_first = len(catalog.list_all())
        populate_tts_catalog(catalog)
        count_after_second = len(catalog.list_all())
        assert count_after_first == count_after_second

    # ── ModelType.TTS ────────────────────────────────────────────────────────

    def test_all_entries_have_tts_type(self, populated):
        tts_entries = populated.list_by_type('tts')
        assert len(tts_entries) == self.EXPECTED_COUNT
        for entry in tts_entries:
            assert entry.model_type == ModelType.TTS, (
                f"Entry {entry.id} has model_type={entry.model_type!r}, expected TTS"
            )

    # ── language_priority populated ──────────────────────────────────────────

    def test_english_preference_in_language_priority(self, populated):
        """chatterbox_turbo, pocket_tts should all have 'en' in language_priority."""
        english_engines = ['tts-chatterbox-turbo', 'tts-pocket-tts']
        for mid in english_engines:
            entry = populated.get(mid)
            assert entry is not None
            assert 'en' in entry.language_priority, (
                f"{mid} should have 'en' in language_priority"
            )

    def test_hindi_preference_in_language_priority(self, populated):
        """indic_parler and chatterbox_ml should have 'hi' in language_priority."""
        hindi_engines = ['tts-indic-parler', 'tts-chatterbox-ml']
        for mid in hindi_engines:
            entry = populated.get(mid)
            assert entry is not None
            assert 'hi' in entry.language_priority, (
                f"{mid} should have 'hi' in language_priority"
            )

    def test_chatterbox_turbo_en_is_top_priority(self, populated):
        """chatterbox_turbo is ranked 0 (first) in the English preference list."""
        entry = populated.get('tts-chatterbox-turbo')
        assert entry is not None
        # rank 0 in LANG_ENGINE_PREFERENCE['en'] → language_priority['en'] == 0
        assert entry.language_priority.get('en') == 0

    # ── regression: the catalog↔registry round trip must be lossless ─────────

    def test_repeated_populates_are_nondestructive(self):
        """populate → registry-refresh → populate must not degrade module state.

        Regression for task #16: `_catalog_entry_to_spec` used to (a) strip
        'tts-' without restoring underscores, dash-mangling registry keys so
        every LANG_ENGINE_PREFERENCE lookup missed → language_priority={} on
        each populate after the first, (b) drop the in-process seed engines
        (piper/makeittalk) from registry AND persisted catalog, and (c) zero
        dispatch-identity fields populate does not persist.  Two populates
        into fresh catalogs in ONE process is exactly the failing shape.
        """
        from integrations.channels.media import tts_router as tr

        first_cat = fresh_catalog()
        first_added = tr.populate_tts_catalog(first_cat)
        first_lp = {e.id: dict(e.language_priority)
                    for e in first_cat.list_by_type('tts')}
        # Self-check the baseline is meaningful ({} == {} must not pass).
        assert first_lp['tts-chatterbox-turbo'].get('en') == 0

        second_cat = fresh_catalog()
        second_added = tr.populate_tts_catalog(second_cat)
        second_lp = {e.id: dict(e.language_priority)
                     for e in second_cat.list_by_type('tts')}

        assert second_added == first_added
        assert second_lp == first_lp
        # Registry keys stay underscore-canonical (they must match the
        # names in LANG_ENGINE_PREFERENCE) and dispatch identity survives
        # the refresh for both dispatch shapes.
        assert all('-' not in k for k in tr.ENGINE_REGISTRY)
        assert tr.ENGINE_REGISTRY['chatterbox_turbo'].tool_module, (
            "refresh must not strip a seed engine's tool_module")
        assert 'piper' in tr.ENGINE_REGISTRY, (
            "in-process seed engine dropped by the registry refresh")

    def test_populate_preserves_persisted_seed_entries(self):
        """A second populate over the SAME catalog must not unregister seed
        engines whose caps lack tool_module (piper/makeittalk) — the ingest
        pre-pass used to reject + unregister them from the persisted catalog
        on every boot (task #16)."""
        from integrations.channels.media import tts_router as tr

        cat = fresh_catalog()
        tr.populate_tts_catalog(cat)
        assert cat.get('tts-piper') is not None
        again = tr.populate_tts_catalog(cat)
        assert again == 0
        assert cat.get('tts-piper') is not None, (
            "ingest pre-pass unregistered a code-shipped in-process engine")
        assert cat.get('tts-makeittalk') is not None


# ═══════════════════════════════════════════════════════════════════════════
# STT — populate_stt_catalog
# ═══════════════════════════════════════════════════════════════════════════

class TestPopulateSttCatalog:
    """Tests for populate_stt_catalog from integrations.service_tools.whisper_tool."""

    # 6 faster-whisper + 6 sherpa-onnx = 12 total
    EXPECTED_COUNT = 12

    EXPECTED_IDS = {
        # faster-whisper (primary engine, CTranslate2)
        'stt-faster-whisper-tiny',
        'stt-faster-whisper-base',
        'stt-faster-whisper-small',
        'stt-faster-whisper-medium',
        'stt-faster-whisper-turbo',     # large-v3-turbo, #358 (owner 12-07)
        'stt-faster-whisper-large',
        # sherpa-onnx (lightweight ONNX)
        'stt-sherpa-moonshine-tiny',
        'stt-sherpa-moonshine-base',
        'stt-sherpa-whisper-tiny',
        'stt-sherpa-whisper-base',
        'stt-sherpa-whisper-small',
        'stt-sherpa-whisper-medium',
    }

    @pytest.fixture
    def catalog(self):
        return fresh_catalog()

    @pytest.fixture
    def populated(self, catalog):
        from integrations.service_tools.whisper_tool import populate_stt_catalog
        populate_stt_catalog(catalog)
        return catalog

    # ── entry count ─────────────────────────────────────────────────────────

    def test_correct_number_of_entries(self, catalog):
        from integrations.service_tools.whisper_tool import populate_stt_catalog
        added = populate_stt_catalog(catalog)
        assert added == self.EXPECTED_COUNT

    def test_all_expected_ids_registered(self, populated):
        registered = {e.id for e in populated.list_all()}
        assert self.EXPECTED_IDS.issubset(registered), (
            f"Missing IDs: {self.EXPECTED_IDS - registered}"
        )

    # ── specific IDs ────────────────────────────────────────────────────────

    def test_faster_whisper_base_exists(self, populated):
        assert populated.get('stt-faster-whisper-base') is not None

    def test_sherpa_moonshine_tiny_exists(self, populated):
        assert populated.get('stt-sherpa-moonshine-tiny') is not None

    def test_sherpa_whisper_medium_exists(self, populated):
        assert populated.get('stt-sherpa-whisper-medium') is not None

    # ── idempotency ──────────────────────────────────────────────────────────

    def test_idempotent_second_call_adds_zero(self, catalog):
        from integrations.service_tools.whisper_tool import populate_stt_catalog
        first = populate_stt_catalog(catalog)
        second = populate_stt_catalog(catalog)
        assert first == self.EXPECTED_COUNT
        assert second == 0

    def test_idempotent_total_count_unchanged(self, catalog):
        from integrations.service_tools.whisper_tool import populate_stt_catalog
        populate_stt_catalog(catalog)
        before = len(catalog.list_all())
        populate_stt_catalog(catalog)
        after = len(catalog.list_all())
        assert before == after

    # ── ModelType.STT ────────────────────────────────────────────────────────

    def test_all_entries_have_stt_type(self, populated):
        stt_entries = populated.list_by_type('stt')
        assert len(stt_entries) == self.EXPECTED_COUNT
        for entry in stt_entries:
            assert entry.model_type == ModelType.STT, (
                f"Entry {entry.id} has model_type={entry.model_type!r}, expected STT"
            )

    # ── sherpa-onnx entries are CPU-only (vram_gb == 0) ─────────────────────

    def test_sherpa_entries_have_zero_vram(self, populated):
        sherpa_ids = [mid for mid in self.EXPECTED_IDS if 'sherpa' in mid]
        for mid in sherpa_ids:
            entry = populated.get(mid)
            assert entry is not None
            assert entry.vram_gb == 0.0, (
                f"{mid} should have vram_gb=0.0 (CPU-only ONNX)"
            )

    def test_faster_whisper_large_has_highest_vram(self, populated):
        """faster-whisper-large has 3.0 GB — the most VRAM of all STT models."""
        entry = populated.get('stt-faster-whisper-large')
        assert entry is not None
        assert entry.vram_gb == 3.0

    def test_faster_whisper_tiny_has_low_vram(self, populated):
        """faster-whisper-tiny has 0.0 GB (runs on CPU)."""
        entry = populated.get('stt-faster-whisper-tiny')
        assert entry is not None
        assert entry.vram_gb == 0.0


# ═══════════════════════════════════════════════════════════════════════════
# VLM — populate_vlm_catalog
# ═══════════════════════════════════════════════════════════════════════════

class TestPopulateVlmCatalog:
    """Tests for populate_vlm_catalog from integrations.vision.lightweight_backend."""

    # qwen3vl, qwen08b (caption), minicpm-v2, mobilevlm, clip = 5 entries
    EXPECTED_COUNT = 5

    EXPECTED_IDS = {
        'vlm-qwen3vl',
        'vlm-qwen08b',
        'vlm-minicpm-v2',
        'vlm-mobilevlm',
        'vlm-clip',
    }

    @pytest.fixture
    def catalog(self):
        return fresh_catalog()

    @pytest.fixture
    def populated(self, catalog):
        from integrations.vision.lightweight_backend import populate_vlm_catalog
        populate_vlm_catalog(catalog)
        return catalog

    # ── entry count ─────────────────────────────────────────────────────────

    def test_correct_number_of_entries(self, catalog):
        from integrations.vision.lightweight_backend import populate_vlm_catalog
        added = populate_vlm_catalog(catalog)
        assert added == self.EXPECTED_COUNT

    def test_all_expected_ids_registered(self, populated):
        registered = {e.id for e in populated.list_all()}
        assert self.EXPECTED_IDS.issubset(registered), (
            f"Missing IDs: {self.EXPECTED_IDS - registered}"
        )

    # ── ModelType.VLM ────────────────────────────────────────────────────────

    def test_all_entries_have_vlm_type(self, populated):
        vlm_entries = populated.list_by_type('vlm')
        assert len(vlm_entries) == self.EXPECTED_COUNT
        for entry in vlm_entries:
            assert entry.model_type == ModelType.VLM, (
                f"Entry {entry.id} has model_type={entry.model_type!r}, expected VLM"
            )

    # ── VRAM requirements ────────────────────────────────────────────────────

    def test_minicpm_has_nonzero_vram(self, populated):
        """MiniCPM-V-2 is a GPU model and requires 4 GB VRAM."""
        entry = populated.get('vlm-minicpm-v2')
        assert entry is not None
        assert entry.vram_gb > 0, (
            "vlm-minicpm-v2 should require GPU VRAM (vram_gb > 0)"
        )
        assert entry.vram_gb == 4.0

    def test_mobilevlm_has_zero_vram(self, populated):
        """MobileVLM runs on CPU via ONNX Runtime — no GPU VRAM needed."""
        entry = populated.get('vlm-mobilevlm')
        assert entry is not None
        assert entry.vram_gb == 0.0, (
            "vlm-mobilevlm is CPU-only and should have vram_gb=0.0"
        )

    def test_clip_has_zero_vram(self, populated):
        """CLIP ViT-B/16 runs on CPU — no GPU VRAM needed."""
        entry = populated.get('vlm-clip')
        assert entry is not None
        assert entry.vram_gb == 0.0

    def test_qwen3vl_has_nonzero_vram(self, populated):
        """Qwen3-VL requires 4 GB VRAM."""
        entry = populated.get('vlm-qwen3vl')
        assert entry is not None
        assert entry.vram_gb == 4.0

    # ── GPU vs CPU support flags ──────────────────────────────────────────────

    def test_minicpm_is_gpu_only(self, populated):
        entry = populated.get('vlm-minicpm-v2')
        assert entry.supports_gpu is True
        assert entry.supports_cpu is False

    def test_mobilevlm_is_cpu_only(self, populated):
        entry = populated.get('vlm-mobilevlm')
        assert entry.supports_gpu is False
        assert entry.supports_cpu is True

    def test_clip_is_cpu_only(self, populated):
        entry = populated.get('vlm-clip')
        assert entry.supports_gpu is False
        assert entry.supports_cpu is True

    # ── idempotency ──────────────────────────────────────────────────────────

    def test_idempotent_second_call_adds_zero(self, catalog):
        from integrations.vision.lightweight_backend import populate_vlm_catalog
        first = populate_vlm_catalog(catalog)
        second = populate_vlm_catalog(catalog)
        assert first == self.EXPECTED_COUNT
        assert second == 0

    def test_idempotent_total_count_unchanged(self, catalog):
        from integrations.vision.lightweight_backend import populate_vlm_catalog
        populate_vlm_catalog(catalog)
        before = len(catalog.list_all())
        populate_vlm_catalog(catalog)
        after = len(catalog.list_all())
        assert before == after


# ═══════════════════════════════════════════════════════════════════════════
# VideoGen — populate_videogen_catalog
# ═══════════════════════════════════════════════════════════════════════════

class TestPopulateVideoGenCatalog:
    """Tests for populate_videogen_catalog from integrations.service_tools.media_agent."""

    # wan2gp + ltx2 + avatarforcing (the live talking avatar) = 3 entries
    EXPECTED_COUNT = 3

    EXPECTED_IDS = {
        'video_gen-wan2gp',
        'video_gen-ltx2',
        'video_gen-avatarforcing',
    }

    @pytest.fixture
    def catalog(self):
        return fresh_catalog()

    @pytest.fixture
    def populated(self, catalog):
        from integrations.service_tools.media_agent import populate_videogen_catalog
        populate_videogen_catalog(catalog)
        return catalog

    # ── entry count ─────────────────────────────────────────────────────────

    def test_correct_number_of_entries(self, catalog):
        from integrations.service_tools.media_agent import populate_videogen_catalog
        added = populate_videogen_catalog(catalog)
        assert added == self.EXPECTED_COUNT

    def test_all_expected_ids_registered(self, populated):
        registered = {e.id for e in populated.list_all()}
        assert self.EXPECTED_IDS.issubset(registered), (
            f"Missing IDs: {self.EXPECTED_IDS - registered}"
        )

    # ── ModelType.VIDEO_GEN ───────────────────────────────────────────────────

    def test_all_entries_have_video_gen_type(self, populated):
        vg_entries = populated.list_by_type('video_gen')
        assert len(vg_entries) == self.EXPECTED_COUNT
        for entry in vg_entries:
            assert entry.model_type == ModelType.VIDEO_GEN, (
                f"Entry {entry.id} has model_type={entry.model_type!r}, expected VIDEO_GEN"
            )

    # ── VRAM: wan2gp requires more than ltx2 ────────────────────────────────

    def test_wan2gp_requires_more_vram_than_ltx2(self, populated):
        wan2gp = populated.get('video_gen-wan2gp')
        ltx2 = populated.get('video_gen-ltx2')
        assert wan2gp is not None
        assert ltx2 is not None
        assert wan2gp.vram_gb > ltx2.vram_gb, (
            f"wan2gp ({wan2gp.vram_gb} GB) should require more VRAM than "
            f"ltx2 ({ltx2.vram_gb} GB)"
        )

    def test_wan2gp_vram_is_8gb(self, populated):
        entry = populated.get('video_gen-wan2gp')
        assert entry.vram_gb == 8.0

    def test_ltx2_vram_is_4gb(self, populated):
        entry = populated.get('video_gen-ltx2')
        assert entry.vram_gb == 4.0

    # ── CPU offload ───────────────────────────────────────────────────────────

    def test_wan2gp_does_not_support_cpu(self, populated):
        entry = populated.get('video_gen-wan2gp')
        assert entry.supports_cpu is False

    def test_ltx2_supports_cpu_offload(self, populated):
        entry = populated.get('video_gen-ltx2')
        assert entry.supports_cpu is True
        assert entry.supports_cpu_offload is True

    # ── AvatarForcing: a live talking avatar, never a text-to-video pick ────

    def test_avatarforcing_is_a_1gb_gpu_streaming_talking_head(self, populated):
        entry = populated.get('video_gen-avatarforcing')
        assert entry.vram_gb == 1.0
        assert entry.supports_cpu is False
        assert entry.capabilities.get('talking_head') is True
        assert entry.capabilities.get('streaming') is True

    def test_avatarforcing_is_never_chosen_for_text_to_video(self, populated):
        """media_agent._select_video_tool asks for txt2vid; a talking avatar
        needs a face and speech, so it must never be that answer."""
        entry = populated.get('video_gen-avatarforcing')
        assert not entry.capabilities.get('txt2vid')
        assert not entry.capabilities.get('img2vid')

    # ── idempotency ──────────────────────────────────────────────────────────

    def test_idempotent_second_call_adds_zero(self, catalog):
        from integrations.service_tools.media_agent import populate_videogen_catalog
        first = populate_videogen_catalog(catalog)
        second = populate_videogen_catalog(catalog)
        assert first == self.EXPECTED_COUNT
        assert second == 0

    def test_idempotent_total_count_unchanged(self, catalog):
        from integrations.service_tools.media_agent import populate_videogen_catalog
        populate_videogen_catalog(catalog)
        before = len(catalog.list_all())
        populate_videogen_catalog(catalog)
        after = len(catalog.list_all())
        assert before == after


# ═══════════════════════════════════════════════════════════════════════════
# Integration — ModelCatalog.populate_from_subsystems()
# ═══════════════════════════════════════════════════════════════════════════

class TestPopulateFromSubsystems:
    """Integration test: populate_from_subsystems() calls all built-in populators.

    Expected totals from the built-in _populate_* methods (no extra
    application-registered populators):
        TTS      : derived from the live ENGINE_REGISTRY (see
                   live_tts_count — a hardcoded count here went stale)
        LLM      : 10  (qwen3.5 ladder 0.8b/2b/4b/9b/27b/35b-a3b,
                        qwen3.6-35b-a3b, Tiel-Coder-35b-a3b, the MTP build of
                        that same Tiel (separate upstream repo, own file
                        names, carries the blk.40.nextn head), and
                        qwen3-2b-text; _populate_llm_models is the
                        documented single source of truth for the ladder)
        STT      : 11  (5 faster-whisper + 6 sherpa-onnx)
        VLM      :  5  (qwen3vl, qwen08b caption, minicpm-v2, mobilevlm, clip)
        Embodied :  3  (Qwen-RobotSuite: RobotManip/RobotWorld/RobotNav)
        VideoGen :  3  (wan2gp, ltx2, avatarforcing)
        AudioGen :  2  (acestep, diffrhythm)
        Phonetic :  1  (phonetic-xlsr53, design 1125 C1; Pasketti retired 12-08)

    The per-type counts are deliberate CONTRACT PINS: the populators are
    themselves the single source of truth (nothing external to derive
    from), so adding/removing a model must be acknowledged here — that is
    the drift this class exists to catch (it caught the LLM + embodied
    subsystems landing unacknowledged, task #16).
    """

    EXPECTED_LLM_COUNT = 10  # +1: llm-tiel-coder-35b-a3b-mtp (2026-09-22)
    EXPECTED_STT_COUNT = 12  # +1: stt-faster-whisper-turbo (2026-12-07, #358)
    EXPECTED_VLM_COUNT = 5  # +1 for qwen08b caption model
    EXPECTED_EMBODIED_COUNT = 3  # Qwen-RobotSuite foundation models
    EXPECTED_VIDEOGEN_COUNT = 3  # +1: avatarforcing, the live talking avatar
    EXPECTED_AUDIOGEN_COUNT = 2  # acestep + diffrhythm
    EXPECTED_PHONETIC_COUNT = 1  # phonetic-xlsr53 (owner 12-08 "Swap to XLSR-53")
    # The speaker-voiceprint row (CAM++, 19 Nov) was never added to this sum,
    # so the total below read 50 against 51 rows until 30 Nov.
    EXPECTED_SPEAKER_COUNT = 1
    EXPECTED_SPEAKER_TURNS_COUNT = 1  # Nemotron-3-Diarization (owner 30 Nov)
    EXPECTED_BG_REMOVE_COUNT = 1  # U^2-Net human seg, the avatar-photo cut (owner 3 Dec)

    @property
    def EXPECTED_TTS_COUNT(self):
        return live_tts_count()

    @property
    def EXPECTED_TOTAL(self):
        return (
            self.EXPECTED_TTS_COUNT
            + self.EXPECTED_LLM_COUNT
            + self.EXPECTED_STT_COUNT
            + self.EXPECTED_VLM_COUNT
            + self.EXPECTED_EMBODIED_COUNT
            + self.EXPECTED_VIDEOGEN_COUNT
            + self.EXPECTED_AUDIOGEN_COUNT
            + self.EXPECTED_PHONETIC_COUNT
            + self.EXPECTED_SPEAKER_COUNT
            + self.EXPECTED_SPEAKER_TURNS_COUNT
            + self.EXPECTED_BG_REMOVE_COUNT
        )

    @pytest.fixture
    def populated_catalog(self):
        cat = fresh_catalog()
        cat.populate_from_subsystems()
        return cat

    def test_tts_entries_present(self, populated_catalog):
        tts = populated_catalog.list_by_type('tts')
        assert len(tts) == self.EXPECTED_TTS_COUNT, (
            f"Expected {self.EXPECTED_TTS_COUNT} TTS entries, got {len(tts)}"
        )

    def test_stt_entries_present(self, populated_catalog):
        stt = populated_catalog.list_by_type('stt')
        assert len(stt) == self.EXPECTED_STT_COUNT, (
            f"Expected {self.EXPECTED_STT_COUNT} STT entries, got {len(stt)}"
        )

    def test_vlm_entries_present(self, populated_catalog):
        vlm = populated_catalog.list_by_type('vlm')
        assert len(vlm) == self.EXPECTED_VLM_COUNT, (
            f"Expected {self.EXPECTED_VLM_COUNT} VLM entries, got {len(vlm)}"
        )

    def test_llm_entries_present(self, populated_catalog):
        llm = populated_catalog.list_by_type('llm')
        assert len(llm) == self.EXPECTED_LLM_COUNT, (
            f"Expected {self.EXPECTED_LLM_COUNT} LLM entries, got {len(llm)}"
        )

    def test_embodied_entries_present(self, populated_catalog):
        emb = populated_catalog.list_by_type('embodied')
        assert len(emb) == self.EXPECTED_EMBODIED_COUNT, (
            f"Expected {self.EXPECTED_EMBODIED_COUNT} embodied entries, got {len(emb)}"
        )

    def test_videogen_entries_present(self, populated_catalog):
        vg = populated_catalog.list_by_type('video_gen')
        assert len(vg) == self.EXPECTED_VIDEOGEN_COUNT, (
            f"Expected {self.EXPECTED_VIDEOGEN_COUNT} VideoGen entries, got {len(vg)}"
        )

    def test_audiogen_entries_present(self, populated_catalog):
        ag = populated_catalog.list_by_type('audio_gen')
        assert len(ag) == self.EXPECTED_AUDIOGEN_COUNT, (
            f"Expected {self.EXPECTED_AUDIOGEN_COUNT} AudioGen entries, got {len(ag)}"
        )

    def test_phonetic_entries_present(self, populated_catalog):
        ph = populated_catalog.list_by_type('phonetic')
        assert len(ph) == self.EXPECTED_PHONETIC_COUNT, (
            f"Expected {self.EXPECTED_PHONETIC_COUNT} phonetic entries, got {len(ph)}"
        )

    def test_total_entry_count(self, populated_catalog):
        total = len(populated_catalog.list_all())
        assert total == self.EXPECTED_TOTAL, (
            f"Expected {self.EXPECTED_TOTAL} total entries after populate_from_subsystems, "
            f"got {total}"
        )

    def test_populate_from_subsystems_idempotent(self):
        cat = fresh_catalog()
        first = cat.populate_from_subsystems()
        second = cat.populate_from_subsystems()
        assert first == self.EXPECTED_TOTAL
        assert second == 0, (
            "Second populate_from_subsystems() call should add 0 entries"
        )

    def test_no_duplicate_ids(self, populated_catalog):
        all_entries = populated_catalog.list_all()
        ids = [e.id for e in all_entries]
        assert len(ids) == len(set(ids)), (
            f"Duplicate IDs found: {[x for x in ids if ids.count(x) > 1]}"
        )

    def test_all_entries_have_valid_model_type(self, populated_catalog):
        valid_types = {mt.value for mt in ModelType}
        for entry in populated_catalog.list_all():
            assert str(entry.model_type) in valid_types, (
                f"Entry {entry.id} has unrecognised model_type: {entry.model_type!r}"
            )


# ═══════════════════════════════════════════════════════════════════════════
# ModelCatalog.override() — cross-populator amendment API (task #330 H5)
# ═══════════════════════════════════════════════════════════════════════════

class TestModelCatalogOverride:
    """Tests for ModelCatalog.override() — the single-writer amendment path.

    override() replaces direct ``entry.field = value`` mutation by populators
    that need to amend another populator's already-registered entry. It
    preserves the catalog's lock + dirty-flag + logging invariants.
    """

    def _entry(self):
        from integrations.service_tools.model_catalog import ModelEntry
        return ModelEntry(
            id='test-model',
            name='Test Model',
            model_type='llm',
            tags=['initial'],
            supports_cpu=False,
            idle_timeout_s=600.0,
        )

    def test_override_updates_fields(self):
        cat = fresh_catalog()
        cat.register(self._entry(), persist=False)
        ok = cat.override('test-model',
                          tags=['a', 'b'],
                          supports_cpu=True,
                          idle_timeout_s=300.0)
        assert ok is True
        entry = cat.get('test-model')
        assert entry.tags == ['a', 'b']
        assert entry.supports_cpu is True
        assert entry.idle_timeout_s == 300.0

    def test_override_missing_model_returns_false(self):
        cat = fresh_catalog()
        ok = cat.override('not-registered', tags=['x'])
        assert ok is False

    def test_override_unknown_field_raises(self):
        cat = fresh_catalog()
        cat.register(self._entry(), persist=False)
        with pytest.raises(ValueError) as ei:
            cat.override('test-model', nonexistent_field=1)
        assert 'nonexistent_field' in str(ei.value)
        # Entry must be untouched on validation failure
        assert cat.get('test-model').tags == ['initial']

    def test_override_sets_dirty_flag(self):
        cat = fresh_catalog()
        cat.register(self._entry(), persist=False)
        cat._dirty = False
        cat.override('test-model', tags=['new'])
        assert cat._dirty is True

    def test_override_persist_false_by_default(self, tmp_path):
        # Default persist=False must not write the JSON file.
        path = tmp_path / 'cat.json'
        cat = ModelCatalog(catalog_path=str(path))
        cat.register(self._entry(), persist=False)
        assert not path.exists()
        cat.override('test-model', tags=['x'])
        assert not path.exists()

    def test_override_persist_true_writes_file(self, tmp_path):
        path = tmp_path / 'cat.json'
        cat = ModelCatalog(catalog_path=str(path))
        cat.register(self._entry(), persist=False)
        cat.override('test-model', persist=True, tags=['x'])
        assert path.exists()

    def test_override_is_concurrent_safe(self):
        # Serialised access under _lock: N override() calls from threads
        # must leave the final entry fully consistent (no torn writes).
        import threading
        cat = fresh_catalog()
        cat.register(self._entry(), persist=False)

        def _worker(i):
            cat.override('test-model',
                         tags=[f'worker-{i}'],
                         idle_timeout_s=float(i))

        threads = [threading.Thread(target=_worker, args=(i,))
                   for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        entry = cat.get('test-model')
        # Final tags must match SOME worker's write (not torn between two).
        assert len(entry.tags) == 1
        assert entry.tags[0].startswith('worker-')
        # idle_timeout_s must be an int-valued float in [0, 19].
        assert 0.0 <= entry.idle_timeout_s <= 19.0


# ═══════════════════════════════════════════════════════════════════════════
# LLM seed ladder — the two invariants recommend_for_hardware() leans on
# ═══════════════════════════════════════════════════════════════════════════

class TestLlmSeedLadder:
    """The LLM rung of the catalog, guarded at the point of the ORIGINAL defect.

    History that makes these load-bearing: populate_from_subsystems seeded
    tts/stt/vlm/embodied/videogen/audiogen and SKIPPED llm.  With the rung
    empty, three ad-hoc ladders grew to fill the vacuum (model_registry.py,
    model_onboarding.MODEL_TIERS, Nunba's models/catalog.py) and drifted a whole
    generation apart -- Qwen2.5 vs Qwen3.5.  So the guard that matters is not
    "no two writers", it is "no rung may be EMPTY": an empty rung is what
    invites the duplicates in the first place.
    """

    def test_llm_rung_is_never_empty(self):
        """THE root-cause guard. If this goes red, the vacuum that produced four
        parallel model ladders has reopened, and the next person to need a model
        list will write a fifth rather than find one here."""
        cat = fresh_catalog()
        cat._populate_llm_models()
        llms = cat.list_by_type('llm')
        assert llms, "the LLM rung is empty -- this is exactly how the four " \
                     "parallel ladders came to exist"
        mains = [e for e in llms if 'main' in (e.purposes or [])]
        drafts = [e for e in llms if 'draft' in (e.purposes or [])]
        assert mains, "no 'main' entry: recommend_for_hardware() would silently " \
                      "fall through to its emergency literal on every box"
        assert drafts, "no 'draft' entry: the speculative dispatcher has no " \
                       "candidate to seed from"

    def test_large_moe_rows_include_their_downloadable_projectors(self):
        """The new 35B choices must remain usable as VLMs, not chat-only rows."""
        cat = fresh_catalog()
        cat._populate_llm_models()
        qwen36 = cat.get('llm-qwen3.6-35b-a3b')
        tiel = cat.get('llm-tiel-coder-35b-a3b')
        assert qwen36.files == {
            'model': 'Qwen3.6-35B-A3B-UD-Q4_K_M.gguf',
            'mmproj': 'mmproj-Qwen3.6-35B-A3B-F16.gguf',
            'mmproj_source': 'mmproj-F16.gguf',
        }
        assert tiel.files == {
            'model': 'Tiel-Coder-35B-A3B-UD-Q4_K_XL.gguf',
            'mmproj': 'mmproj-Tiel-Coder-35B-A3B-BF16.gguf',
            'mmproj_source': 'mmproj-BF16.gguf',
        }
        assert qwen36.capabilities['vision'] is True
        assert tiel.capabilities['vision'] is True

    @pytest.mark.parametrize('need_field', ['vram_gb', 'ram_gb'])
    def test_llm_seed_priority_is_monotonic_with_size(self, need_field):
        """recommend_for_hardware() selects by max(priority, quality_score), NOT
        by size -- priority is an operator override that MAY outrank size (see
        test_ai_setup_step::test_priority_is_allowed_to_outrank_size).

        That flexibility is only safe while the SHIPPED data keeps priority
        aligned with capability.  The moment a small model carries a high
        priority, a 24GB box silently gets handed it instead of the large model
        it could run -- with no error anywhere.  The old ladder could not have
        this bug: its ordering was structurally guaranteed by VRAM thresholds.
        This test is what replaces that structural guarantee.

        Checked on BOTH requirement fields because the two arms key on different
        ones: vram_gb on the GPU arm, ram_gb on the CPU arm.
        """
        cat = fresh_catalog()
        cat._populate_llm_models()
        mains = [e for e in cat.list_by_type('llm') if 'main' in (e.purposes or [])]
        assert len(mains) >= 2, "need at least two entries for ordering to mean anything"

        by_size = sorted(mains, key=lambda e: getattr(e, need_field))
        prios = [e.priority for e in by_size]
        assert prios == sorted(prios), (
            f"priority must not decrease as {need_field} grows.\n"
            + "\n".join(f"  {e.id:<26} {need_field}={getattr(e, need_field):<7} "
                        f"priority={e.priority}" for e in by_size)
            + "\nA higher-priority SMALLER model means a capable box gets "
              "under-served with no error. Either re-order the priorities in "
              "_populate_llm_models, or -- if the override is deliberate -- say "
              "so here and in recommend_for_hardware()'s docstring.")


# ═══════════════════════════════════════════════════════════════════════════
# Phonetic: _populate_phonetic_models (design 1125 C1)
# ═══════════════════════════════════════════════════════════════════════════

class TestPopulatePhoneticCatalog:
    """The phonetic row: its own type, so it is never picked as the
    transcriber, fetched by its own loader from one repo at one revision.
    Owner 2026-12-08, "Swap to XLSR-53": the phone model is the language-
    agnostic wav2vec2 XLSR-53 eSpeak model; Pasketti (English children) is
    retired."""

    ROW = 'phonetic-xlsr53'

    def test_one_row_of_its_own_type(self):
        from integrations.service_tools import phonetic_tool as pt
        cat = fresh_catalog()
        assert cat._populate_phonetic_models() == 1
        assert cat._populate_phonetic_models() == 0
        assert pt.PHONETIC_MODEL_ID == self.ROW
        row = cat.get(self.ROW)
        assert row.model_type == ModelType.PHONETIC == 'phonetic'
        assert row.source == 'huggingface'
        assert row.repo_id == 'facebook/wav2vec2-xlsr-53-espeak-cv-ft' == pt.PHONETIC_REPO
        # The hub's own safetensors conversion of that repo (refs/pr/7, opened by
        # SFconvertbot): its main branch holds only a pickle (pytorch_model.bin).
        assert row.version == '3e836924cfd3b858a0bbdbc1f7ef412105d00446' == pt.PHONETIC_REVISION
        assert row.files == {'model': 'model.safetensors'}
        assert row.backend == 'torch' and row.supports_cpu and row.supports_gpu
        assert row.disk_gb == 1.26

    def test_it_writes_the_sounds_of_any_language_not_words(self):
        cat = fresh_catalog()
        cat._populate_phonetic_models()
        row = cat.get(self.ROW)
        assert row.capabilities == {'phonetic_ipa': True}
        # On the CPU while the CPU keeps up here (owner 11-30; matches_compute). A placement
        # tag beside 'cpu-friendly', not a capability: capabilities are printed into the chat
        # model's prompt and the hive registry (rv_6e20 F2).
        assert 'cpu-when-live' in row.tags
        assert row.languages == ['multilingual']
        assert 'license:apache-2.0' in row.tags

    def test_a_saved_pasketti_row_is_retired(self):
        """rv_design M1 (12-08): an installed catalog saved before the swap holds
        'phonetic-pasketti'.  The stale sweep has no 'phonetic-' prefix and the
        row's tags read as owner-edited, so it stayed, scored the same as the
        new row for a phonetic pick, and came first: the lifecycle then tracked
        the old id while phones() stamped the new one, and the idle sweep
        stopped the worker mid-session.  The populator retires it, as the LLM
        populator retires its unloadable gemma rows."""
        import dataclasses
        cat = fresh_catalog()
        cat._populate_phonetic_models()
        old = dataclasses.replace(
            cat.get(self.ROW), id='phonetic-pasketti', repo_id='drivendata/pasketti-phonetic',
            languages=['en'], tags=['local', 'phonetic', 'cpu-when-live',
                                    'license:bigcode-openrail-m', 'owner-note'])
        cat.register(old, persist=False)
        cat._populate_phonetic_models()
        assert cat.get('phonetic-pasketti') is None
        assert [e.id for e in cat.list_by_type('phonetic')] == [self.ROW]

    def test_a_row_saved_before_the_tag_existed_carries_it_after_the_next_start(self):
        """rv_6e20 F3 on 793adb9f8: the owner's installed catalog (saved 11-29) holds this row
        without 'cpu-when-live', every populator skips a saved row, so after an upgrade the
        model still took the GPU beside the chat model.  A saved row gains the placement tags
        the code gives it; what the owner set on the row stays."""
        import dataclasses
        cat = fresh_catalog()
        cat._populate_phonetic_models()
        fresh = cat.get(self.ROW)
        saved = dataclasses.replace(
            fresh, enabled=False, idle_timeout_s=7,
            tags=[t for t in fresh.tags if t != 'cpu-when-live'] + ['owner-note'])
        cat.register(saved, persist=False)
        assert cat._populate_phonetic_models() == 0
        row = cat.get(self.ROW)
        assert 'cpu-when-live' in row.tags
        assert 'owner-note' in row.tags and row.enabled is False and row.idle_timeout_s == 7
        assert row.tags.count('cpu-when-live') == 1
        assert cat._populate_phonetic_models() == 0
        assert cat.get(self.ROW).tags == row.tags

    def test_its_idle_timeout_is_the_speaker_session_window(self):
        from integrations.audio.voiceprint import IDLE_S
        cat = fresh_catalog()
        cat._populate_phonetic_models()
        assert cat.get(self.ROW).idle_timeout_s == IDLE_S

    def test_the_type_is_listed_with_its_label(self):
        from integrations.service_tools.model_catalog import MODEL_TYPES
        assert MODEL_TYPES['phonetic'] == ModelType.PHONETIC.label
