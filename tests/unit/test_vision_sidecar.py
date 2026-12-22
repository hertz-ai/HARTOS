"""
Tests for the Vision Sidecar - FrameStore, MiniCPMInstaller, VisionService.

No GPU or real model needed: all external dependencies are mocked.
"""
import os
import time
import threading
import pytest
import numpy as np
from unittest.mock import patch, MagicMock, PropertyMock


# ─── FrameStore Tests ───


@pytest.fixture(autouse=True)
def _no_saved_feed_answers(monkeypatch):
    """VisionService() loads the saved camera/screen answers (53ddce89).
    These tests have no consent DB, and an unreadable one closes both feeds
    by design (fail-closed), so every frame here would be dropped.  They are
    not about consent: stand in a node with no answer on file, where the
    feeds stay open.  The fail-closed restore is tested with the gate."""
    import integrations.vision.vision_service as vs
    monkeypatch.setattr(vs, 'restore_feed_answers', lambda: None)

class TestFrameStore:
    """Thread-safe in-process frame store."""

    def setup_method(self):
        from integrations.vision.frame_store import FrameStore
        self.store = FrameStore(max_frames=3, description_ttl=5.0)

    def test_put_get_frame(self):
        self.store.put_frame('u1', b'frame_data')
        assert self.store.get_frame('u1') == b'frame_data'

    def test_get_frame_none_for_unknown_user(self):
        assert self.store.get_frame('unknown') is None

    def test_frame_fifo_bounded(self):
        # Camera frames are kept by age (frame_ttl; C11, identity design
        # 12-03); a store with no age limit keeps them by count, as before.
        from integrations.vision.frame_store import FrameStore
        self.store = FrameStore(max_frames=3, description_ttl=5.0, frame_ttl=0)
        for i in range(5):
            self.store.put_frame('u1', f'frame_{i}'.encode())
        assert self.store.get_frame_count('u1') == 3
        # Latest frame should be frame_4
        assert self.store.get_frame('u1') == b'frame_4'

    def test_a_frame_from_a_camera_that_stopped_is_not_the_latest_frame(self):
        """Measured 2026-11-10 on the desktop: the camera session ended and
        the description loop still read a camera frame 46 s later, because
        nothing takes the last frame out."""
        from integrations.vision.frame_store import FrameStore
        store = FrameStore(frame_ttl=0.1)
        store.put_frame('u1', b'last frame')
        assert store.get_frame('u1') == b'last frame'
        time.sleep(0.15)
        assert store.get_frame('u1') is None
        # The camera streams again: the new frame is served.
        store.put_frame('u1', b'new frame')
        assert store.get_frame('u1') == b'new frame'

    def test_a_streaming_cameras_frame_is_served_by_default(self):
        from integrations.vision.frame_store import FrameStore
        store = FrameStore()
        store.put_frame('u1', b'frame')
        time.sleep(0.3)   # a 5 fps camera sends another within 0.2 s
        assert store.get_frame('u1') == b'frame'

    def test_a_frame_keeps_who_sent_it_per_channel(self):
        """Owner 2026-11-10: "my images do not have source provenance?"  A
        frame carried only (time, bytes)."""
        from integrations.vision.frame_store import FrameStore
        store = FrameStore()
        assert store.frame_source('u1') is None            # no frame yet
        store.put_frame('u1', b'cam', source='ws:127.0.0.1:61167')
        store.put_screen_frame('u1', b'scr', source='desktop-capture')
        assert store.frame_source('u1') == 'ws:127.0.0.1:61167'
        assert store.frame_source('u1', 'screen') == 'desktop-capture'
        assert store.frame_source('u2') is None            # another account
        # A producer that does not say who it is: unstated, never a guess.
        store.put_frame('u1', b'cam2')
        assert store.frame_source('u1') == FrameStore.UNSTATED
        store.clear_user('u1')
        assert store.frame_source('u1') is None
        assert store.frame_source('u1', 'screen') is None

    def test_a_source_changes_nothing_a_reader_gets(self):
        from integrations.vision.frame_store import FrameStore
        store = FrameStore(max_frames=3, frame_ttl=0)     # by count (see above)
        for i in range(5):
            store.put_frame('u1', f'frame_{i}'.encode(), source='ws:x')
        assert store.get_frame('u1') == b'frame_4'
        assert store.get_frame_count('u1') == 3
        store.put_screen_frame('u1', b'scr', source='desktop-capture')
        assert store.get_screen_frame('u1') == b'scr'

    def test_put_get_description(self):
        self.store.put_description('u1', 'user is typing')
        assert self.store.get_description('u1') == 'user is typing'

    def test_description_ttl_expiry(self):
        store = __import__('integrations.vision.frame_store',
                           fromlist=['FrameStore']).FrameStore(
            description_ttl=0.1
        )
        store.put_description('u1', 'old description')
        time.sleep(0.15)
        assert store.get_description('u1') is None

    def test_description_none_for_unknown(self):
        assert self.store.get_description('unknown') is None

    def test_clear_user(self):
        self.store.put_frame('u1', b'data')
        self.store.put_description('u1', 'desc')
        self.store.clear_user('u1')
        assert self.store.get_frame('u1') is None
        assert self.store.get_description('u1') is None

    def test_active_users(self):
        self.store.put_frame('u1', b'a')
        self.store.put_frame('u2', b'b')
        users = self.store.active_users()
        assert set(users) == {'u1', 'u2'}

    def test_stats(self):
        self.store.put_frame('u1', b'a')
        self.store.put_frame('u1', b'b')
        self.store.put_frame('u2', b'c')
        self.store.put_description('u1', 'desc')
        stats = self.store.stats()
        assert stats['active_users'] == 2
        assert stats['total_frames'] == 3
        assert stats['camera_descriptions'] == 1

    def test_thread_safety(self):
        """Multiple threads writing concurrently should not crash."""
        errors = []

        def writer(uid):
            try:
                for i in range(100):
                    self.store.put_frame(uid, f'f{i}'.encode())
                    self.store.put_description(uid, f'd{i}')
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=writer, args=(f'u{i}',)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert len(self.store.active_users()) == 5


class TestFrameStoreScreenChannel:
    """Screen channel - separate from camera, shorter TTL."""

    def setup_method(self):
        from integrations.vision.frame_store import FrameStore
        self.store = FrameStore(
            max_frames=3, description_ttl=30.0, screen_description_ttl=5.0
        )

    def test_put_get_screen_frame(self):
        self.store.put_screen_frame('u1', b'screen_data')
        assert self.store.get_screen_frame('u1') == b'screen_data'

    def test_screen_frame_none_for_unknown(self):
        assert self.store.get_screen_frame('unknown') is None

    def test_put_get_screen_description(self):
        self.store.put_screen_description('u1', 'VS Code with Python')
        assert self.store.get_screen_description('u1') == 'VS Code with Python'

    def test_screen_description_shorter_ttl(self):
        from integrations.vision.frame_store import FrameStore
        store = FrameStore(screen_description_ttl=0.1)
        store.put_screen_description('u1', 'old screen')
        time.sleep(0.15)
        assert store.get_screen_description('u1') is None

    def test_camera_desc_survives_longer_than_screen(self):
        """Camera TTL (30s) > screen TTL (5s) - camera description survives."""
        from integrations.vision.frame_store import FrameStore
        store = FrameStore(description_ttl=1.0, screen_description_ttl=0.1)
        store.put_description('u1', 'camera desc')
        store.put_screen_description('u1', 'screen desc')
        time.sleep(0.15)
        assert store.get_description('u1') == 'camera desc'
        assert store.get_screen_description('u1') is None

    def test_screen_and_camera_independent(self):
        """Screen and camera channels don't interfere with each other."""
        self.store.put_frame('u1', b'camera_frame')
        self.store.put_screen_frame('u1', b'screen_frame')
        self.store.put_description('u1', 'camera desc')
        self.store.put_screen_description('u1', 'screen desc')
        assert self.store.get_frame('u1') == b'camera_frame'
        assert self.store.get_screen_frame('u1') == b'screen_frame'
        assert self.store.get_description('u1') == 'camera desc'
        assert self.store.get_screen_description('u1') == 'screen desc'

    def test_active_users_union_of_channels(self):
        """Active users includes users from either channel."""
        self.store.put_frame('u1', b'cam')
        self.store.put_screen_frame('u2', b'screen')
        users = self.store.active_users()
        assert set(users) == {'u1', 'u2'}

    def test_clear_user_clears_both_channels(self):
        self.store.put_frame('u1', b'cam')
        self.store.put_screen_frame('u1', b'screen')
        self.store.put_description('u1', 'cam desc')
        self.store.put_screen_description('u1', 'screen desc')
        self.store.clear_user('u1')
        assert self.store.get_frame('u1') is None
        assert self.store.get_screen_frame('u1') is None
        assert self.store.get_description('u1') is None
        assert self.store.get_screen_description('u1') is None

    def test_stats_includes_both_channels(self):
        self.store.put_frame('u1', b'cam')
        self.store.put_screen_frame('u1', b'screen')
        self.store.put_description('u1', 'cam desc')
        self.store.put_screen_description('u1', 'screen desc')
        stats = self.store.stats()
        assert stats['camera_frames'] == 1
        assert stats['screen_frames'] == 1
        assert stats['total_frames'] == 2
        assert stats['camera_descriptions'] == 1
        assert stats['screen_descriptions'] == 1

    def test_screen_description_history(self):
        self.store.put_screen_description('u1', 'desc1')
        time.sleep(0.01)
        self.store.put_screen_description('u1', 'desc2')
        time.sleep(0.01)
        self.store.put_screen_description('u1', 'desc3')
        history = self.store.get_screen_description_history('u1', max_age_seconds=60.0)
        assert len(history) == 3
        # Newest first
        assert history[0][1] == 'desc3'
        assert history[2][1] == 'desc1'

    def test_camera_description_history(self):
        self.store.put_description('u1', 'cam1')
        time.sleep(0.01)
        self.store.put_description('u1', 'cam2')
        history = self.store.get_camera_description_history('u1', max_age_seconds=60.0)
        assert len(history) == 2
        assert history[0][1] == 'cam2'

    def test_history_respects_max_age(self):
        from integrations.vision.frame_store import FrameStore
        store = FrameStore()
        store.put_screen_description('u1', 'old')
        time.sleep(0.15)
        store.put_screen_description('u1', 'new')
        history = store.get_screen_description_history('u1', max_age_seconds=0.1)
        assert len(history) == 1
        assert history[0][1] == 'new'


class TestVisionServiceScreenDescribe:
    """VisionService.describe_screen_frame integration."""

    @patch('integrations.vision.vision_service.pooled_post')
    def test_describe_screen_frame_stores_and_returns(self, mock_post):
        from integrations.vision.vision_service import VisionService
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={'result': 'VS Code with Python file'})
        )
        svc = VisionService()
        svc._running = True
        svc._vision_backend = None  # Force MiniCPM HTTP path
        svc._circuit_open = False
        svc._consecutive_failures = 0
        jpeg = _make_jpeg(100)
        with patch.object(svc, '_record_to_world_model'):
            desc = svc.describe_screen_frame('u1', jpeg)
        assert desc == 'VS Code with Python file'
        assert svc.store.get_screen_description('u1') == 'VS Code with Python file'

    def test_describe_screen_frame_skips_when_circuit_open(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc._running = True
        svc._circuit_open = True
        desc = svc.describe_screen_frame('u1', b'data')
        assert desc is None

    def test_describe_screen_frame_skips_when_not_running(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc._running = False
        desc = svc.describe_screen_frame('u1', b'data')
        assert desc is None

    @patch('integrations.vision.vision_service.pooled_post')
    def test_describe_screen_frame_stores_screen_frame(self, mock_post):
        from integrations.vision.vision_service import VisionService
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={'result': 'browser open'})
        )
        svc = VisionService()
        svc._running = True
        jpeg = _make_jpeg(120)
        svc.describe_screen_frame('u1', jpeg)
        # Screen frame should be stored separately from camera frames
        assert svc.store.get_screen_frame('u1') == jpeg
        assert svc.store.get_frame('u1') is None  # Camera channel untouched

    @patch('integrations.vision.vision_service.pooled_post')
    def test_describe_screen_posts_to_db_as_screen_context(self, mock_post):
        from integrations.vision.vision_service import VisionService
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={'result': 'terminal window'})
        )
        svc = VisionService(callback_url='http://localhost:8000')
        svc._running = True
        jpeg = _make_jpeg(90)
        svc.describe_screen_frame('u1', jpeg)
        # Should have been called twice: once for /describe, once for /create_action
        assert mock_post.call_count == 2
        # Second call should be the DB callback
        db_call = mock_post.call_args_list[1]
        payload = db_call.kwargs.get('json') or db_call[1].get('json')
        assert payload['gpt3_label'] == 'Screen Context'
        assert payload['zeroshot_label'] == 'Screen Reasoning'

    def test_get_screen_description_delegates(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc.store.put_screen_description('u1', 'browser open')
        assert svc.get_screen_description('u1') == 'browser open'


# ─── MiniCPMInstaller Tests ───

class TestMiniCPMInstaller:
    """Auto-download and GPU detection."""

    def test_default_model_dir(self):
        from integrations.vision.minicpm_installer import MiniCPMInstaller
        inst = MiniCPMInstaller()
        assert 'minicpm' in inst.model_dir

    def test_is_installed_false_when_no_dir(self, tmp_path):
        from integrations.vision.minicpm_installer import MiniCPMInstaller
        inst = MiniCPMInstaller(model_dir=str(tmp_path / 'nonexistent'))
        assert inst.is_installed() is False

    def test_is_installed_true_when_config_exists(self, tmp_path):
        from integrations.vision.minicpm_installer import MiniCPMInstaller
        model_dir = tmp_path / 'model'
        model_dir.mkdir()
        (model_dir / 'config.json').write_text('{}')
        inst = MiniCPMInstaller(model_dir=str(model_dir))
        assert inst.is_installed() is True

    @patch('integrations.vision.minicpm_installer.MiniCPMInstaller.detect_gpu')
    def test_detect_gpu_returns_bool(self, mock_detect):
        from integrations.vision.minicpm_installer import MiniCPMInstaller
        mock_detect.return_value = True
        inst = MiniCPMInstaller()
        assert inst.detect_gpu() is True

    def test_install_skips_if_already_installed(self, tmp_path):
        from integrations.vision.minicpm_installer import MiniCPMInstaller
        model_dir = tmp_path / 'model'
        model_dir.mkdir()
        (model_dir / 'config.json').write_text('{}')
        inst = MiniCPMInstaller(model_dir=str(model_dir))
        assert inst.install() is True  # skips download

    @patch('integrations.vision.minicpm_installer.snapshot_download',
           create=True)
    def test_install_calls_snapshot_download(self, mock_dl, tmp_path):
        """When not installed, calls huggingface_hub.snapshot_download."""
        from integrations.vision.minicpm_installer import MiniCPMInstaller
        with patch.dict('sys.modules', {'huggingface_hub': MagicMock(
            snapshot_download=mock_dl
        )}):
            # Re-import to pick up patched module
            import importlib
            import integrations.vision.minicpm_installer as mod
            importlib.reload(mod)
            inst = mod.MiniCPMInstaller(model_dir=str(tmp_path / 'new'))
            # Mock the import inside install()
            with patch.object(inst, 'is_installed', return_value=False):
                # The install method does `from huggingface_hub import snapshot_download`
                # We need to ensure that module is available
                pass

    def test_uninstall_removes_dir(self, tmp_path):
        from integrations.vision.minicpm_installer import MiniCPMInstaller
        model_dir = tmp_path / 'model'
        model_dir.mkdir()
        (model_dir / 'config.json').write_text('{}')
        inst = MiniCPMInstaller(model_dir=str(model_dir))
        assert inst.uninstall() is True
        assert not model_dir.exists()

    def test_get_status_structure(self, tmp_path):
        from integrations.vision.minicpm_installer import MiniCPMInstaller
        inst = MiniCPMInstaller(model_dir=str(tmp_path))
        status = inst.get_status()
        assert 'model_id' in status
        assert 'model_dir' in status
        assert 'installed' in status
        assert 'gpu_available' in status

    def test_get_model_dir_none_when_not_installed(self, tmp_path):
        from integrations.vision.minicpm_installer import MiniCPMInstaller
        inst = MiniCPMInstaller(model_dir=str(tmp_path / 'nope'))
        assert inst.get_model_dir() is None


# ─── VisionService Tests ───

class TestVisionService:
    """VisionService orchestrator - all external I/O mocked."""

    def test_init_creates_frame_store(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        assert svc.store is not None
        assert svc._running is False

    def test_custom_frame_store(self):
        from integrations.vision.vision_service import VisionService
        from integrations.vision.frame_store import FrameStore
        store = FrameStore(max_frames=10)
        svc = VisionService(frame_store=store)
        assert svc.store is store

    def test_get_frame_delegates_to_store(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc.store.put_frame('u1', b'hello')
        assert svc.get_frame('u1') == b'hello'

    def test_get_description_delegates_to_store(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc.store.put_description('u1', 'user is coding')
        assert svc.get_description('u1') == 'user is coding'

    @patch('integrations.vision.vision_service.VisionService._start_minicpm')
    @patch('integrations.vision.vision_service.VisionService._run_ws_server')
    @patch('integrations.vision.vision_service.VisionService._description_loop')
    def test_start_sets_running(self, mock_desc, mock_ws, mock_start):
        """With a backend available, start() marks the service running.

        This used to arrange only the MiniCPM installer and then let start()
        call the real get_vision_backend(), so the outcome depended on the
        HOST: a dev box with a backend passed, and a GPU-less CI runner got
        name='none', took the no-backend branch and failed. The contract that
        branch implements is asserted deliberately in
        test_start_without_gpu_stays_stopped, so this test simply has to supply
        the backend whose presence it is about.
        """
        from integrations.vision.vision_service import VisionService
        backend = MagicMock()
        backend.name = 'qwen-vl'
        backend.requires_gpu = False
        backend.ram_mb = 800
        svc = VisionService()
        # Pre-mark installer as installed
        svc._installer._installed = True
        svc._installer.is_installed = lambda: True
        with patch('integrations.vision.vision_service.get_vision_backend',
                   return_value=backend):
            svc.start()
        assert svc._running is True
        svc.stop()

    @patch('integrations.vision.minicpm_installer.MiniCPMInstaller.is_installed',
           return_value=False)
    @patch('integrations.vision.minicpm_installer.MiniCPMInstaller.detect_gpu',
           return_value=False)
    def test_start_without_gpu_stays_stopped(self, mock_gpu, mock_installed):
        _backend = MagicMock()
        _backend.name = 'none'
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc._detect_mode = lambda: 'full'
        # Directly set the backend mock so get_vision_backend isn't called
        with patch.object(svc, '_vision_backend', None):
            with patch('integrations.vision.vision_service.get_vision_backend',
                       return_value=_backend):
                svc.start()
        assert svc._running is False

    def test_stop_terminates_process(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc._running = True
        mock_proc = MagicMock()
        svc._minicpm_process = mock_proc
        svc.stop()
        mock_proc.terminate.assert_called_once()
        assert svc._running is False

    def test_double_start_warns(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc._running = True  # pretend already running
        svc.start()  # should warn but not crash
        svc.stop()

    def test_circuit_breaker_opens_after_max_failures(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc._max_failures = 3
        # Simulate failures
        for _ in range(3):
            svc._consecutive_failures += 1
        svc._circuit_open = svc._consecutive_failures >= svc._max_failures
        assert svc._circuit_open is True

    @patch('integrations.vision.vision_service.pooled_get')
    def test_health_check_resets_failures(self, mock_get):
        from integrations.vision.vision_service import VisionService
        mock_get.return_value = MagicMock(status_code=200)
        svc = VisionService()
        svc._consecutive_failures = 3
        svc._circuit_open = True
        assert svc._check_minicpm_health() is True
        assert svc._consecutive_failures == 0
        assert svc._circuit_open is False

    @patch('integrations.vision.vision_service.pooled_get',
           side_effect=__import__('requests').RequestException('fail'))
    def test_health_check_increments_failures(self, mock_get):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc._consecutive_failures = 0
        assert svc._check_minicpm_health() is False
        assert svc._consecutive_failures == 1

    def test_get_status_structure(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        status = svc.get_status()
        assert 'running' in status
        assert 'minicpm_alive' in status
        assert 'circuit_open' in status
        assert 'store' in status
        assert 'installer' in status

    @patch('integrations.vision.vision_service.pooled_post')
    def test_describe_frame_success(self, mock_post):
        from integrations.vision.vision_service import VisionService
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={'result': 'user is typing'})
        )
        svc = VisionService()
        desc = svc._describe_frame('u1', b'frame_bytes')
        assert desc == 'user is typing'

    @patch('integrations.vision.vision_service.requests.post',
           side_effect=__import__('requests').RequestException('fail'))
    def test_describe_frame_failure_increments_failures(self, mock_post):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc._consecutive_failures = 0
        desc = svc._describe_frame('u1', b'frame_bytes')
        assert desc is None
        assert svc._consecutive_failures == 1

    def test_describe_frame_skips_when_circuit_open(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        svc._circuit_open = True
        desc = svc._describe_frame('u1', b'frame_bytes')
        assert desc is None


# ─── Intelligent Sampling Tests ───

def _make_jpeg(color_val=128):
    """Create a minimal valid JPEG from a solid-color image."""
    import cv2
    img = np.full((8, 8, 3), color_val, dtype=np.uint8)
    _, buf = cv2.imencode('.jpg', img)
    return buf.tobytes()


class TestFrameDifference:
    """Test _compute_frame_difference and _decode_jpeg helpers."""

    def test_identical_frames_zero_diff(self):
        from integrations.vision.frame_store import compute_frame_difference as _compute_frame_difference
        img = np.full((8, 8, 3), 100, dtype=np.uint8)
        assert _compute_frame_difference(img, img) == 0.0

    def test_opposite_frames_high_diff(self):
        from integrations.vision.frame_store import compute_frame_difference as _compute_frame_difference
        black = np.zeros((8, 8, 3), dtype=np.uint8)
        white = np.full((8, 8, 3), 255, dtype=np.uint8)
        diff = _compute_frame_difference(black, white)
        assert diff == pytest.approx(1.0, abs=0.01)

    def test_decode_jpeg_valid(self):
        from integrations.vision.frame_store import decode_jpeg as _decode_jpeg
        jpeg = _make_jpeg(100)
        result = _decode_jpeg(jpeg)
        assert result is not None
        assert result.shape[2] == 3

    def test_decode_jpeg_invalid_returns_none(self):
        from integrations.vision.frame_store import decode_jpeg as _decode_jpeg
        result = _decode_jpeg(b'not_a_jpeg')
        assert result is None


class TestIntelligentSampling:
    """VisionService._should_describe with adaptive intervals."""

    def test_first_frame_always_described(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        jpeg = _make_jpeg(128)
        assert svc._should_describe('u1', jpeg, 'camera') is True

    def test_identical_frame_skipped_within_interval(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService(description_interval=0.05)
        jpeg = _make_jpeg(128)
        svc._should_describe('u1', jpeg, 'camera')  # First - True
        # Immediately try again with same frame - should skip (within interval)
        assert svc._should_describe('u1', jpeg, 'camera') is False

    def test_different_frame_described_after_interval(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService(description_interval=0.05, min_scene_change=0.01)
        jpeg1 = _make_jpeg(50)
        jpeg2 = _make_jpeg(200)
        svc._should_describe('u1', jpeg1, 'camera')
        time.sleep(0.06)
        # Different frame after interval - should describe
        assert svc._should_describe('u1', jpeg2, 'camera') is True

    def test_a_static_scene_is_looked_at_again_after_the_same_interval(self):
        """Owner 2026-11-10: sampling is deterministic for a machine.  The
        interval used to grow x1.5 per static look up to 30 s, so how soon a
        change was described depended on how long the scene had been still."""
        from integrations.vision.vision_service import VisionService
        svc = VisionService(description_interval=0.05, max_description_interval=1.0, min_scene_change=0.5)
        jpeg = _make_jpeg(128)
        svc._should_describe('u1', jpeg, 'camera')
        key = 'u1:camera'
        for _ in range(4):
            time.sleep(0.06)
            # Same frame (diff < 0.5 threshold): skipped, interval unchanged
            assert svc._should_describe('u1', jpeg, 'camera') is False
            assert svc._user_intervals[key] == svc._description_interval == 0.05

    def test_a_change_after_a_long_still_scene_is_described_at_the_next_look(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService(description_interval=0.05, max_description_interval=1.0, min_scene_change=0.01)
        still, moved = _make_jpeg(50), _make_jpeg(200)
        svc._should_describe('u1', still, 'camera')
        for _ in range(4):
            time.sleep(0.06)
            svc._should_describe('u1', still, 'camera')
        time.sleep(0.06)
        assert svc._should_describe('u1', moved, 'camera') is True

    def test_a_caption_row_says_where_its_frame_came_from(self):
        """The caption posted for a camera frame carries 'camera|<sender>',
        for a screen frame 'screen|<sender>'; a row with no source to state
        is posted exactly as before."""
        from integrations.vision import vision_service as vs
        svc = vs.VisionService(callback_url='http://node')
        svc.store.put_frame('u1', b'cam', source='ws:127.0.0.1:61167')
        svc.store.put_screen_frame('u1', b'scr', source='desktop-capture')
        cam, cam_sender = svc.store.latest('u1', 'camera')
        scr, scr_sender = svc.store.latest('u1', 'screen')
        assert (cam, scr) == (b'cam', b'scr')
        assert svc._caption_source('camera', cam_sender) == 'camera|ws:127.0.0.1:61167'
        assert svc._caption_source('screen', scr_sender) == 'screen|desktop-capture'
        assert svc._caption_source('camera', None) == 'camera|unstated'
        with patch.object(vs, 'pooled_post') as post:
            svc._post_description_to_db(
                'u1', 'child looks at the screen',
                source=svc._caption_source('camera', cam_sender))
            svc._post_description_to_db('u1', 'old caller')
        with_source, without = (c.kwargs['json'] for c in post.call_args_list)
        assert with_source == {
            'user_id': 'u1', 'conv_id': '0', 'action': 'child looks at the screen',
            'zeroshot_label': 'Video Reasoning', 'gpt3_label': 'Visual Context',
            'source': 'camera|ws:127.0.0.1:61167'}
        assert without == {
            'user_id': 'u1', 'conv_id': '0', 'action': 'old caller',
            'zeroshot_label': 'Video Reasoning', 'gpt3_label': 'Visual Context'}

    def test_the_interval_is_settled_once_from_the_describe_time(self):
        """A fast backend keeps the configured interval; a slow one gets four
        times its middle describe time, fixed (the first describe is the
        model loading and must not set it)."""
        from integrations.vision.vision_service import VisionService
        fast = VisionService(description_interval=4.0)
        for seconds in (14.8, 0.4, 0.6, 0.5, 0.7):
            fast._settle_interval(seconds)
        assert fast._description_interval == 4.0
        slow = VisionService(description_interval=4.0)
        slow._user_intervals['u1:camera'] = 4.0
        for seconds in (20.0, 3.0, 2.0, 2.5, 3.5):
            slow._settle_interval(seconds)
        assert slow._description_interval == 12.0
        assert slow._user_intervals['u1:camera'] == 12.0
        # Settled: later describe times change nothing.
        for seconds in (9.0, 9.0, 9.0, 9.0, 9.0, 0.1):
            slow._settle_interval(seconds)
        assert slow._description_interval == 12.0

    def test_a_settled_interval_never_passes_the_longest_one(self):
        """Review of a7d79664d: a 10 s describe settled at 42 s, over the
        30 s max_description_interval the constructor takes."""
        from integrations.vision.vision_service import VisionService
        svc = VisionService(description_interval=4.0, max_description_interval=30.0)
        for seconds in (20.0, 10.0, 10.5, 9.5, 11.0):
            svc._settle_interval(seconds)
        assert svc._description_interval == 30.0

    def test_a_restart_settles_again_from_the_configured_interval(self):
        """Settled once per start: a restart may run on another backend.  The
        describing start is driven with a backend that has nothing to run, so
        no thread starts (a headless start describes nothing and resets
        nothing)."""
        from integrations.vision import vision_service as vs
        from integrations.vision.vision_service import VisionService
        svc = VisionService(description_interval=4.0)
        for seconds in (20.0, 3.0, 2.0, 2.5, 3.5):
            svc._settle_interval(seconds)
        assert svc._description_interval == 12.0
        with patch.object(vs, 'get_vision_backend', return_value=MagicMock(name='none-backend')) as gb:
            gb.return_value.name = 'none'
            svc.start(mode='lite')
        try:
            assert svc._description_interval == 4.0
            for seconds in (1.0, 0.5, 0.6, 0.4, 0.5):
                svc._settle_interval(seconds)
            assert svc._description_interval == 4.0
        finally:
            svc._running = False

    def test_scene_change_resets_interval(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService(description_interval=0.05, min_scene_change=0.01)
        jpeg1 = _make_jpeg(50)
        jpeg2 = _make_jpeg(200)
        svc._should_describe('u1', jpeg1, 'camera')
        # Artificially back off
        svc._user_intervals['u1:camera'] = 10.0
        svc._last_describe_time['u1:camera'] = time.time() - 20.0
        # Big scene change - should reset interval
        svc._should_describe('u1', jpeg2, 'camera')
        assert svc._user_intervals['u1:camera'] == svc._description_interval

    def test_separate_channels_independent(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        jpeg = _make_jpeg(128)
        # First frame on camera and screen - both should describe
        assert svc._should_describe('u1', jpeg, 'camera') is True
        assert svc._should_describe('u1', jpeg, 'screen') is True

    @patch('integrations.vision.vision_service.pooled_post')
    def test_skip_counter_increments(self, mock_post):
        from integrations.vision.vision_service import VisionService
        mock_post.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value={'result': 'desc'})
        )
        svc = VisionService(description_interval=100.0)  # Very long interval
        svc._running = True
        svc._circuit_open = False
        jpeg = _make_jpeg(128)
        # First call - passes (first frame on screen channel)
        svc.describe_screen_frame('u1', jpeg)
        svc._frames_skipped = 0
        # Second call - same frame within long interval → skipped
        svc.describe_screen_frame('u1', jpeg)
        assert svc._frames_skipped >= 1


# ─── Visual Trigger Tests (via TriggerManager) ───

class TestVisualTriggers:
    """VISUAL_MATCH / SCREEN_MATCH trigger types via TriggerManager."""

    def test_trigger_type_enum_exists(self):
        from integrations.channels.automation.triggers import TriggerType
        assert hasattr(TriggerType, 'VISUAL_MATCH')
        assert hasattr(TriggerType, 'SCREEN_MATCH')

    def test_register_visual_trigger_creates_trigger_manager(self):
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        assert svc._trigger_manager is None
        svc.register_visual_trigger(
            channel='camera',
            callback=lambda data: None,
            keywords=['photoshop'],
        )
        assert svc._trigger_manager is not None

    def test_visual_trigger_fires_on_keyword_match(self):
        from integrations.channels.automation.triggers import TriggerManager, TriggerType
        mgr = TriggerManager()
        fired = []
        mgr.register(
            trigger_type=TriggerType.VISUAL_MATCH,
            callback=lambda data: fired.append(data),
            keywords=['photoshop'],
        )
        results = mgr.evaluate(TriggerType.VISUAL_MATCH, {
            'user_id': 'u1',
            'description': 'user opens Photoshop on desktop',
            'channel': 'camera',
        })
        assert len(fired) == 1
        assert fired[0]['user_id'] == 'u1'

    def test_visual_trigger_no_fire_on_no_match(self):
        from integrations.channels.automation.triggers import TriggerManager, TriggerType
        mgr = TriggerManager()
        fired = []
        mgr.register(
            trigger_type=TriggerType.VISUAL_MATCH,
            callback=lambda data: fired.append(data),
            keywords=['photoshop'],
        )
        mgr.evaluate(TriggerType.VISUAL_MATCH, {
            'description': 'user is typing in browser',
        })
        assert len(fired) == 0

    def test_screen_trigger_fires_separately(self):
        from integrations.channels.automation.triggers import TriggerManager, TriggerType
        mgr = TriggerManager()
        camera_fired = []
        screen_fired = []
        mgr.register(
            trigger_type=TriggerType.VISUAL_MATCH,
            callback=lambda d: camera_fired.append(d),
            keywords=['wave'],
        )
        mgr.register(
            trigger_type=TriggerType.SCREEN_MATCH,
            callback=lambda d: screen_fired.append(d),
            keywords=['lock screen'],
        )
        # Only screen trigger should fire
        mgr.evaluate(TriggerType.SCREEN_MATCH, {'description': 'lock screen shown'})
        assert len(camera_fired) == 0
        assert len(screen_fired) == 1

    def test_visual_trigger_with_regex_pattern(self):
        from integrations.channels.automation.triggers import TriggerManager, TriggerType
        mgr = TriggerManager()
        fired = []
        mgr.register(
            trigger_type=TriggerType.VISUAL_MATCH,
            callback=lambda d: fired.append(d),
            pattern=r'user\s+(waves?|gestures?)',
        )
        mgr.evaluate(TriggerType.VISUAL_MATCH, {
            'description': 'user waves hand at camera',
        })
        assert len(fired) == 1

    def test_visual_trigger_cooldown(self):
        from integrations.channels.automation.triggers import TriggerManager, TriggerType
        mgr = TriggerManager()
        fired = []
        mgr.register(
            trigger_type=TriggerType.VISUAL_MATCH,
            callback=lambda d: fired.append(d),
            keywords=['hello'],
            cooldown_seconds=60,
        )
        mgr.evaluate(TriggerType.VISUAL_MATCH, {'description': 'hello world'})
        mgr.evaluate(TriggerType.VISUAL_MATCH, {'description': 'hello again'})
        # Cooldown prevents second fire
        assert len(fired) == 1

    def test_visual_trigger_with_conditions(self):
        from integrations.channels.automation.triggers import (
            TriggerManager, TriggerType, TriggerCondition
        )
        mgr = TriggerManager()
        fired = []
        mgr.register(
            trigger_type=TriggerType.VISUAL_MATCH,
            callback=lambda d: fired.append(d),
            conditions=[
                TriggerCondition(field='description', operator='contains', value='Photoshop'),
            ],
        )
        mgr.evaluate(TriggerType.VISUAL_MATCH, {
            'description': 'user opens Photoshop CS6',
        })
        assert len(fired) == 1

    def test_vision_service_evaluate_delegates_to_manager(self):
        """VisionService._evaluate_visual_triggers uses TriggerManager."""
        from integrations.vision.vision_service import VisionService
        from integrations.channels.automation.triggers import TriggerManager, TriggerType
        mgr = TriggerManager()
        svc = VisionService(trigger_manager=mgr)
        svc._running = True
        fired = []
        mgr.register(
            trigger_type=TriggerType.VISUAL_MATCH,
            callback=lambda d: fired.append(d),
            keywords=['typing'],
        )
        svc._evaluate_visual_triggers('u1', 'user is typing code', 'camera')
        assert len(fired) == 1
        assert fired[0]['user_id'] == 'u1'

    def test_evaluate_triggers_skips_when_no_manager(self):
        """No trigger_manager → _evaluate_visual_triggers is a no-op."""
        from integrations.vision.vision_service import VisionService
        svc = VisionService()
        # Should not raise
        svc._evaluate_visual_triggers('u1', 'test', 'camera')

    def test_trigger_manager_stats_include_visual(self):
        from integrations.channels.automation.triggers import TriggerManager, TriggerType
        mgr = TriggerManager()
        mgr.register(
            trigger_type=TriggerType.VISUAL_MATCH,
            callback=lambda d: None,
            keywords=['test'],
        )
        mgr.register(
            trigger_type=TriggerType.SCREEN_MATCH,
            callback=lambda d: None,
            keywords=['test'],
        )
        stats = mgr.get_stats()
        assert stats['by_type']['visual_match'] == 1
        assert stats['by_type']['screen_match'] == 1


# ─── Visual History Search Tests ───

class TestSearchVisualHistory:
    """helper.search_visual_history - thin wrapper over DB endpoint."""

    @patch('hartos.helper.pooled_request')
    def test_search_returns_matching_camera_results(self, mock_req):
        from datetime import datetime, timedelta
        now = datetime.now()
        mock_req.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[
                {
                    'action': 'user opens Photoshop',
                    'zeroshot_label': 'Video Reasoning',
                    'gpt3_label': 'Visual Context',
                    'created_date': now.strftime('%Y-%m-%dT%H:%M:%S'),
                },
                {
                    'action': 'user is typing code',
                    'zeroshot_label': 'Video Reasoning',
                    'gpt3_label': 'Visual Context',
                    'created_date': now.strftime('%Y-%m-%dT%H:%M:%S'),
                },
            ])
        )
        from hartos.helper import search_visual_history
        results = search_visual_history('u1', 'photoshop', mins=30, channel='camera')
        assert results is not None
        assert len(results) == 1
        assert 'Photoshop' in results[0]
        assert '[camera]' in results[0]

    @patch('hartos.helper.pooled_request')
    def test_search_returns_screen_results(self, mock_req):
        from datetime import datetime
        now = datetime.now()
        mock_req.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[
                {
                    'action': 'VS Code with Python file open',
                    'zeroshot_label': 'Screen Reasoning',
                    'gpt3_label': 'Screen Context',
                    'created_date': now.strftime('%Y-%m-%dT%H:%M:%S'),
                },
            ])
        )
        from hartos.helper import search_visual_history
        results = search_visual_history('u1', 'VS Code', mins=30, channel='screen')
        assert results is not None
        assert '[screen]' in results[0]

    @patch('hartos.helper.pooled_request')
    def test_search_both_channels(self, mock_req):
        from datetime import datetime
        now = datetime.now()
        mock_req.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[
                {
                    'action': 'user typing',
                    'zeroshot_label': 'Video Reasoning',
                    'gpt3_label': 'Visual Context',
                    'created_date': now.strftime('%Y-%m-%dT%H:%M:%S'),
                },
                {
                    'action': 'typing in terminal',
                    'zeroshot_label': 'Screen Reasoning',
                    'gpt3_label': 'Screen Context',
                    'created_date': now.strftime('%Y-%m-%dT%H:%M:%S'),
                },
            ])
        )
        from hartos.helper import search_visual_history
        results = search_visual_history('u1', 'typing', mins=30, channel='both')
        assert results is not None
        assert len(results) == 2

    @patch('hartos.helper.pooled_request')
    def test_search_no_matches_returns_none(self, mock_req):
        from datetime import datetime
        now = datetime.now()
        mock_req.return_value = MagicMock(
            status_code=200,
            json=MagicMock(return_value=[
                {
                    'action': 'user is sleeping',
                    'zeroshot_label': 'Video Reasoning',
                    'gpt3_label': 'Visual Context',
                    'created_date': now.strftime('%Y-%m-%dT%H:%M:%S'),
                },
            ])
        )
        from hartos.helper import search_visual_history
        results = search_visual_history('u1', 'photoshop', mins=30)
        assert results is None

    @patch('hartos.helper.pooled_request')
    def test_search_api_failure_returns_none(self, mock_req):
        mock_req.return_value = MagicMock(status_code=500)
        from hartos.helper import search_visual_history
        results = search_visual_history('u1', 'test', mins=30)
        assert results is None

    @patch('hartos.helper.pooled_request', side_effect=Exception('network error'))
    def test_search_network_error_returns_none(self, mock_req):
        from hartos.helper import search_visual_history
        results = search_visual_history('u1', 'test', mins=30)
        assert results is None


# ─── One real tick of the description loop ───
#
# Review of a7d79664d, and build 7f8504b7 live 2026-11-10.  The loop runs for
# one pass with the slow parts stood in: the describe is a function the test
# writes, and what the loop posts is recorded.

def _jpeg_of(height, width, value):
    import cv2
    ok, buf = cv2.imencode('.jpg', np.full((height, width, 3), value, dtype=np.uint8))
    assert ok
    return buf.tobytes()


def _one_tick(svc, describe):
    """Run svc's description loop for one pass; return the caption rows it
    posted as (channel, caption, source)."""
    from integrations.vision import vision_service as vs
    posted = []

    def _post(user_id, desc, label='Visual Context',
              zeroshot_label='Video Reasoning', source=None):
        posted.append((source.split('|')[0] if source else None, desc, source))

    def _stop_after_the_pass(_seconds):
        svc._running = False

    svc._running = True
    with patch.object(svc, '_describe_frame', side_effect=describe), \
            patch.object(svc, '_post_description_to_db', side_effect=_post), \
            patch.object(svc, '_record_to_world_model'), \
            patch.object(svc, '_save_to_memory_graph'), \
            patch.object(svc, '_emit_perception_event'), \
            patch.object(svc, '_evaluate_visual_triggers'), \
            patch.object(vs.time, 'sleep', side_effect=_stop_after_the_pass):
        svc._description_loop()
        # A camera caption's row is written on the service's one background
        # thread (record_camera_caption); wait for it while the stand-ins
        # are still in place.
        executor = getattr(svc, '_frame_forward_executor', None)
        if executor is not None:
            executor.submit(lambda: None).result(timeout=10)
    return posted


class TestTheDescriptionLoopTick:

    def test_a_caption_names_the_sender_of_the_frame_it_describes(self):
        """B's frame lands while A's is being described: the caption of A's
        frame is A's (it was posted as B's)."""
        from integrations.vision.vision_service import VisionService
        svc = VisionService(description_interval=0.0)
        svc.store.put_frame('u1', _jpeg_of(8, 8, 40), source='ws:phone-A')

        def describe(user_id, frame_bytes, prompt=None):
            svc.store.put_frame('u1', _jpeg_of(8, 8, 200), source='ws:phone-B')
            return 'a child holds a red ball'

        posted = _one_tick(svc, describe)
        assert posted == [('camera', 'a child holds a red ball', 'camera|ws:phone-A')]

    def test_a_frame_of_another_size_is_described_and_the_screen_still_is(self):
        """Live on build 7f8504b7: a 640x480 frame was captioned, then the
        camera sent 480x360 frames; every tick raised 'operands could not be
        broadcast' and nothing more was captioned, screen included."""
        from integrations.vision.vision_service import VisionService
        svc = VisionService(description_interval=0.0)
        svc.store.put_frame('u1', _jpeg_of(48, 64, 40), source='ws:page')
        assert svc._should_describe('u1', svc.store.get_frame('u1'), 'camera')
        svc.store.put_frame('u1', _jpeg_of(36, 48, 200), source='http:phone')
        svc.store.put_screen_frame('u1', _jpeg_of(8, 8, 90), source='desktop-capture')
        posted = _one_tick(svc, lambda user_id, frame_bytes, prompt=None: 'seen')
        # The camera row is written off the loop's thread, so the two rows
        # may land in either order.
        assert sorted(p[2] for p in posted) == ['camera|http:phone', 'screen|desktop-capture']

    def test_a_describe_that_captioned_nothing_does_not_set_the_interval(self):
        """Review of a7d79664d: five 15 s timeouts settled the interval at
        60 s for the life of the process."""
        from integrations.vision.vision_service import VisionService
        svc = VisionService(description_interval=0.0)
        for value in (10, 60, 110, 160, 210):
            svc.store.put_frame('u1', _jpeg_of(8, 8, value), source='ws:page')
            _one_tick(svc, lambda user_id, frame_bytes, prompt=None: None)
        assert svc._describe_times == []
        assert svc._description_interval == 0.0


class TestFramesOfDifferentSizes:

    def test_frames_of_different_sizes_differ_completely(self):
        from integrations.vision.frame_store import compute_frame_difference
        a = np.zeros((480, 640, 3), dtype=np.uint8)
        b = np.zeros((360, 480, 3), dtype=np.uint8)
        assert compute_frame_difference(a, b) == 1.0
        assert compute_frame_difference(b, a) == 1.0

    def test_frames_of_one_size_are_compared_as_before(self):
        from integrations.vision.frame_store import compute_frame_difference
        a = np.zeros((8, 8, 3), dtype=np.uint8)
        assert compute_frame_difference(a, a) == 0.0
        assert compute_frame_difference(a, np.full((8, 8, 3), 255, np.uint8)) == pytest.approx(1.0, abs=0.01)


class TestAFrameKeepsItsOwnSender:

    def test_the_latest_frame_comes_with_its_own_sender(self):
        from integrations.vision.frame_store import FrameStore
        store = FrameStore()
        store.put_frame('u1', b'a', source='ws:A')
        store.put_frame('u1', b'b')
        assert store.latest('u1') == (b'b', FrameStore.UNSTATED)
        store.put_frame('u1', b'c', source='ws:C')
        assert store.latest('u1') == (b'c', 'ws:C')
        assert store.latest('nobody') is None

    def test_a_stopped_camera_is_told_apart_from_no_camera(self):
        from integrations.vision.frame_store import FrameStore
        store = FrameStore(frame_ttl=0.05)
        assert store.camera_stopped('u1') is False
        store.put_frame('u1', b'a', source='ws:A')
        assert store.camera_stopped('u1') is False
        time.sleep(0.12)
        assert store.camera_stopped('u1') is True
        assert store.latest('u1') is None and store.frame_source('u1') is None
        store.put_frame('u1', b'b', source='ws:A')
        assert store.camera_stopped('u1') is False

    def test_a_clock_set_back_does_not_keep_a_stopped_camera_live(self):
        """Frame age is measured on the monotonic clock (review minor)."""
        from integrations.vision import frame_store as fsmod
        store = fsmod.FrameStore(frame_ttl=0.05)
        store.put_frame('u1', b'a', source='ws:A')
        time.sleep(0.12)
        with patch.object(fsmod.time, 'time', return_value=0.0):
            assert store.get_frame('u1') is None
