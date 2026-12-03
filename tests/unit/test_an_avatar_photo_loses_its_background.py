"""An avatar photo loses its background on upload, by a model HARTOS manages.

Owner 2026-12-02: "the avatr upload is not doing BG removal?" - "the same model that is used in
makeittalk".  12-03: the live path is PycharmProjects/backgroundremover (U^2-Net, its
u2net_human_seg weights), and it "shd be packaged within our code and model management of hartos".
So: the network is vendored in HARTOS (integrations/vision/u2net.py, MIT), the weights are a
model-catalog row the orchestrator's 'bg_remove' loader fetches on need and trusts by content
(sha256, as the speaker row does), nothing is bundled, and the person's photo is kept as sent
when the model cannot run.  The cut-out goes onto a plain white backdrop (owner 12-01 face-image
rule: "plain background"), so every surface - page, phone, face engine - gets a solid image.
"""
import hashlib
import importlib
import os

import numpy as np
import pytest
from PIL import Image

from tests.unit.test_catalog_populators import fresh_catalog

bg = importlib.import_module('integrations.vision.bg_remove')
catalog_mod = importlib.import_module('integrations.service_tools.model_catalog')
orch_mod = importlib.import_module('integrations.service_tools.model_orchestrator')


def _photo(path, size=(240, 320)):
    """A portrait-shaped photo: a bright face-sized block on a busy background."""
    w, h = size
    rng = np.random.default_rng(1)
    arr = rng.integers(0, 255, (h, w, 3), dtype=np.uint8)  # busy background
    arr[h // 4: 3 * h // 4, w // 4: 3 * w // 4] = (200, 150, 120)  # the person
    Image.fromarray(arr).save(path)
    return path


def _person_mask(h, w):
    """What the network answers for _photo: 1 on the person, 0 elsewhere."""
    m = np.zeros((h, w), dtype=np.float32)
    m[h // 4: 3 * h // 4, w // 4: 3 * w // 4] = 1.0
    return m


class TestTheModelIsHartosManaged:
    def test_it_is_a_catalog_row_set_up_on_need_and_never_on_the_gpu(self):
        cat = fresh_catalog()
        assert cat._populate_bg_remove_models() == 1
        row = cat.get(bg.BG_MODEL_ID)
        assert row.model_type == catalog_mod.ModelType.BG_REMOVE
        assert row.source == 'huggingface' and row.files == {'model': bg.BG_FILE}
        assert row.repo_id == bg.BG_REPO
        assert row.supports_cpu and not row.supports_gpu
        assert f'license:{bg.BG_LICENSE}' in row.tags
        assert cat._populate_bg_remove_models() == 0  # once

    def test_its_type_is_listed_with_a_label(self):
        assert catalog_mod.MODEL_TYPES['bg_remove'] == catalog_mod.ModelType.BG_REMOVE.label

    def test_the_orchestrator_has_its_loader(self):
        assert orch_mod.HARTOS_LOADERS['bg_remove'] == ('integrations.vision.bg_remove',
                                                        'BgRemoveLoader')

    def test_the_weights_are_the_makeittalk_files_pinned_by_content(self):
        # u2net_human_seg.pth as PycharmProjects/backgroundremover/models/u2haa..u2had join it
        assert bg.BG_SHA256 == '13f0396e3f6fbc1d7ab55a8558640bef306a59b9110a5c595eb949ff69cf2414'
        assert bg.BG_BYTES == 176315793


class TestTheWeightsAreTrustedByContent:
    def test_a_file_with_another_hash_is_refused(self, tmp_path, monkeypatch):
        f = tmp_path / 'u2net_human_seg.pth'
        f.write_bytes(b'not the model')
        assert bg.weights_trusted(f) is False

    def test_the_pinned_file_is_accepted(self, tmp_path, monkeypatch):
        f = tmp_path / 'u2net_human_seg.pth'
        f.write_bytes(b'the model')
        monkeypatch.setattr(bg, 'BG_SHA256', hashlib.sha256(b'the model').hexdigest())
        monkeypatch.setattr(bg, 'BG_BYTES', len(b'the model'))
        assert bg.weights_trusted(f) is True


class TestTheCutout:
    @pytest.fixture
    def net(self, monkeypatch):
        """The network stubbed: it sees the photo and answers the person's mask."""
        calls = []

        def predict(rgb):
            calls.append(rgb.shape)
            return _person_mask(*rgb.shape[:2])
        monkeypatch.setattr(bg, '_predict_mask', predict)
        monkeypatch.setattr(bg, '_model_ready', lambda: True)
        return calls

    def test_the_background_becomes_plain_white_and_the_person_stays(self, tmp_path, net):
        src = _photo(tmp_path / 'face.jpg')
        out = bg.remove_background(src)
        assert out is not None and out != src
        img = np.asarray(Image.open(out).convert('RGB')).astype(int)
        h, w = img.shape[:2]
        assert (h, w) == (320, 240)  # same size as sent
        assert np.all(img[2, 2] >= 245) and np.all(img[h - 3, w - 3] >= 245)  # corners white
        assert tuple(img[h // 2, w // 2]) == (200, 150, 120)  # the person untouched
        assert net, 'the photo went through the network'

    def test_the_photo_as_sent_is_kept(self, tmp_path, net):
        src = _photo(tmp_path / 'face.jpg')
        before = open(src, 'rb').read()
        bg.remove_background(src)
        assert open(src, 'rb').read() == before

    def test_the_edge_is_soft_not_a_hard_cut(self, tmp_path, net):
        src = _photo(tmp_path / 'face.jpg')
        alpha = bg.person_alpha(np.asarray(Image.open(src).convert('RGB')))
        assert alpha.dtype == np.uint8 and alpha.min() == 0 and alpha.max() == 255
        h, w = alpha.shape
        row = alpha[h // 2, :]
        assert 0 < np.count_nonzero((row > 0) & (row < 255)), 'a refined edge has partial alpha'

    def test_no_model_here_keeps_the_photo_as_sent(self, tmp_path, monkeypatch):
        """Offline, or the weights not set up yet: the upload is never held or failed by it."""
        monkeypatch.setattr(bg, '_model_ready', lambda: False)
        src = _photo(tmp_path / 'face.jpg')
        assert bg.remove_background(src) is None

    def test_a_model_error_keeps_the_photo_as_sent(self, tmp_path, monkeypatch):
        monkeypatch.setattr(bg, '_model_ready', lambda: True)

        def broken(rgb):
            raise RuntimeError('boom')
        monkeypatch.setattr(bg, '_predict_mask', broken)
        src = _photo(tmp_path / 'face.jpg')
        assert bg.remove_background(src) is None
        assert os.path.exists(src)
