"""An avatar photo loses its background on upload, by a model HARTOS manages.

Owner 2026-12-02: "the avatr upload is not doing BG removal?" - "the same model that is used in
makeittalk".  12-03: the live path is PycharmProjects/backgroundremover (U^2-Net, its
u2net_human_seg weights), and it "shd be packaged within our code and model management of hartos".
So: the network is vendored in HARTOS (integrations/vision/u2net.py, MIT), the weights are a
model-catalog row the orchestrator's 'bg_remove' loader fetches on need and trusts by content
(sha256, as the speaker row does), nothing is bundled, and the person's photo is kept as sent
when the model cannot run.  The cut-out keeps its background transparent, as the avatars
MakeItTalk made (owner 12-07: "we shd have transparent background which worked for existing
avatrs", "for the next build switch it"; until then it went onto plain white).  The face engine
reads the clear pixels as black (cv2.imread drops the alpha), which the owner's side-by-side
showed animates the same and edges more cleanly than white.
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

    def test_the_weights_live_where_model_storage_puts_every_model(self):
        """model_storage is the one resolver for where models live (HEVOLVE_MODEL_DIR moves
        them all off a full drive); review of #122 F1: a folder of its own under ~/.hevolve
        would stay behind."""
        from integrations.service_tools.model_storage import model_storage
        assert bg.model_dir() == model_storage.get_tool_dir(bg.BG_MODEL_ID)
        assert bg.model_path() == bg.model_dir() / bg.BG_FILE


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


class TestAnUploadNeverWaitsForADownload:
    @pytest.fixture
    def asked(self, tmp_path, monkeypatch):
        """No weights on disk (a fresh install, or offline); model setup records what it is
        asked for and never loads anything."""
        monkeypatch.setattr(bg, 'model_path', lambda: tmp_path / 'bg_remove' / bg.BG_FILE)
        monkeypatch.setattr(bg, '_net', None)
        calls = []

        class Orch:
            def ensure_loaded_async(self, model_type, caller='unknown', **kw):
                calls.append(model_type)
        monkeypatch.setattr(orch_mod, 'get_orchestrator', lambda: Orch())
        return calls

    def test_setup_is_asked_for_the_model_and_the_photo_goes_on_at_once(self, asked):
        import time
        t0 = time.monotonic()
        assert bg._model_ready() is False
        assert time.monotonic() - t0 < 1.0, 'an upload waited for a 176 MB fetch'
        assert asked == ['bg_remove']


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

    def test_the_background_becomes_transparent_and_the_person_stays(self, tmp_path, net):
        """Owner 12-07: transparent, as the avatars MakeItTalk made (backgroundremover's
        naive_cutout): the clear pixels hold nothing, the person is opaque and untouched."""
        src = _photo(tmp_path / 'face.jpg')
        sent = np.asarray(Image.open(src).convert('RGB')).astype(int)  # as decoded (JPEG)
        out = bg.remove_background(src)
        assert out is not None and out != src and out.suffix == '.png'
        with Image.open(out) as cut:
            assert cut.mode == 'RGBA'
            img = np.asarray(cut).astype(int)
        h, w = img.shape[:2]
        assert (h, w) == (320, 240)  # same size as sent
        assert img[2, 2].tolist() == [0, 0, 0, 0]  # corners clear, nothing under them
        assert img[h - 3, w - 3].tolist() == [0, 0, 0, 0]
        assert img[h // 2, w // 2, 3] == 255  # the person opaque
        assert tuple(img[h // 2, w // 2, :3]) == tuple(sent[h // 2, w // 2])  # and untouched
        assert net, 'the photo went through the network'

    def test_the_face_engine_reads_the_clear_background_as_black(self, tmp_path, net):
        """AvatarForcing reads a portrait with cv2.imread, which drops the alpha: to it the
        clear pixels are black, and the person is as sent (the owner's side-by-side, 12-07)."""
        import cv2
        src = _photo(tmp_path / 'face.jpg')
        sent = np.asarray(Image.open(src).convert('RGB')).astype(int)
        seen = cv2.imread(str(bg.remove_background(src)))
        assert seen.shape == (320, 240, 3)
        assert seen[2, 2].tolist() == [0, 0, 0]
        assert seen[160, 120][::-1].tolist() == sent[160, 120].tolist()  # BGR of the person

    def test_the_photo_as_sent_is_kept(self, tmp_path, net):
        src = _photo(tmp_path / 'face.jpg')
        before = open(src, 'rb').read()
        bg.remove_background(src)
        assert open(src, 'rb').read() == before

    def test_the_networks_mask_is_the_alpha_at_the_photos_size(self, monkeypatch):
        """MakeItTalk's cut (backgroundremover bg.naive_cutout): the network's mask, resized
        to the photo, is the alpha, so its soft edge stays soft."""
        ramp = np.tile(np.linspace(0.0, 1.0, 80, dtype=np.float32), (60, 1))  # 60 x 80
        monkeypatch.setattr(bg, '_predict_mask', lambda rgb: ramp)
        alpha = bg.person_alpha(np.zeros((320, 240, 3), dtype=np.uint8))
        assert alpha.dtype == np.uint8 and alpha.shape == (320, 240)
        row = alpha[160, :]
        assert row[0] < 10 and row[-1] > 245
        assert np.count_nonzero((row > 10) & (row < 245)) > 100, 'the soft edge is kept'

    def test_a_photo_too_large_to_decode_is_kept_as_sent_unread(self, tmp_path, monkeypatch,
                                                                 net):
        """The one decode limit (frame_store.MAX_FRAME_PIXELS, which the size bound after
        the cut applies too) is checked from the header, before a pixel is decoded (review
        of #122 F3, by reading: past it the cut would decode and composite the whole photo
        in the app's process)."""
        from integrations.vision import frame_store
        monkeypatch.setattr(frame_store, 'MAX_FRAME_PIXELS', 100 * 100)
        src = _photo(tmp_path / 'face.jpg')
        assert bg.remove_background(src) is None
        assert net == [], 'the photo was decoded and sent to the network'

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


class TestACutoutMadeOntoWhiteIsMadeAgain:
    """#279 (owner 13 Dec on build #48: "the video background after transparent fix generating
    white idle and background videos when bg removal is on"): the 7 Dec fix (81f03b48f) changed
    only cut-outs made after it.  18 cut-outs on the owner's desktop were made on 6 Dec, onto
    plain white in a PNG with no alpha, and 15 agents use them (agent 13's replies on 12 Dec:
    every corner 255,255,255).  The one portrait lookup the face engine uses
    (core.teacher_avatar.image_reference) now has such a cut-out made again from the photo the
    upload kept beside it, through remove_background, under the same name."""

    @pytest.fixture
    def net(self, monkeypatch):
        calls = []

        def predict(rgb):
            calls.append(rgb.shape)
            return _person_mask(*rgb.shape[:2])
        monkeypatch.setattr(bg, '_predict_mask', predict)
        monkeypatch.setattr(bg, '_model_ready', lambda: True)
        return calls

    @staticmethod
    def _onto_white(photo):
        """A cut-out as the remover made it before 7 Dec: the person on plain white, RGB."""
        arr = np.asarray(Image.open(photo).convert('RGB')).copy()
        h, w = arr.shape[:2]
        keep = _person_mask(h, w) > 0
        arr[~keep] = 255
        dst = photo.with_name(photo.stem + bg.CUTOUT_SUFFIX)
        Image.fromarray(arr).save(dst)
        return dst

    def test_it_is_cut_again_transparent_under_the_same_name(self, tmp_path, net):
        old = self._onto_white(_photo(tmp_path / 'abc_image_52.png'))
        out = bg.current_cutout(old)
        assert out == old
        with Image.open(out) as cut:
            assert cut.mode == 'RGBA'
            img = np.asarray(cut).astype(int)
        assert img[2, 2].tolist() == [0, 0, 0, 0]  # clear, no longer white
        assert net, 'the photo as sent went through the network again'

    def test_the_face_engine_then_reads_black_not_white(self, tmp_path, net):
        import cv2
        old = self._onto_white(_photo(tmp_path / 'abc_image_52.png'))
        assert cv2.imread(str(old))[2, 2].tolist() == [255, 255, 255]  # what agent 13 had
        assert cv2.imread(str(bg.current_cutout(old)))[2, 2].tolist() == [0, 0, 0]

    def test_a_transparent_cutout_is_left_alone(self, tmp_path, net):
        cut = bg.remove_background(_photo(tmp_path / 'face.jpg'))
        net.clear()
        before = open(cut, 'rb').read()
        assert bg.current_cutout(cut) == cut
        assert open(cut, 'rb').read() == before and not net

    def test_a_cutout_whose_photo_is_gone_is_used_as_it_is(self, tmp_path, net):
        photo = _photo(tmp_path / 'gone.png')
        old = self._onto_white(photo)
        photo.unlink()
        assert bg.current_cutout(old) == old and not net
        assert Image.open(old).mode == 'RGB'

    def test_a_cutout_that_cannot_be_cut_now_is_used_as_it_is(self, tmp_path, monkeypatch):
        monkeypatch.setattr(bg, '_model_ready', lambda: False)  # no model here
        old = self._onto_white(_photo(tmp_path / 'abc_image_52.png'))
        assert bg.current_cutout(old) == old
        assert Image.open(old).mode == 'RGB'

    def test_a_photo_that_is_no_cutout_is_never_read(self, tmp_path, net, monkeypatch):
        opened = []
        monkeypatch.setattr(Image, 'open', lambda *a, **k: opened.append(a) or None)
        p = tmp_path / 'x.png'
        assert bg.current_cutout(p) == p and not opened and not net

    def test_the_face_engines_portrait_lookup_asks_for_it(self, tmp_path, net, monkeypatch):
        import core.teacher_avatar as ta
        old = self._onto_white(_photo(tmp_path / 'abc_image_52.png'))
        url = f'/uploads/avatars/{old.name}'
        monkeypatch.setattr(ta, 'lookup_avatar', lambda a, database_url=None: {'image_url': url})
        monkeypatch.setattr('integrations.learning.book_pipeline.resolve_upload_url',
                            lambda u: old if u == url else None)
        assert ta.image_reference(13) == str(old)
        assert Image.open(old).mode == 'RGBA'

    def test_a_cut_that_cannot_be_written_leaves_the_old_portrait_whole(self, tmp_path, net,
                                                                        monkeypatch):
        """rv_279 N1: the redo replaces a portrait in use.  A failed write (a full disk) must
        leave the old file as it was, never a torn file that reads as a transparent cut-out."""
        import core.file_cache as fc
        old = self._onto_white(_photo(tmp_path / 'abc_image_52.png'))
        before = open(old, 'rb').read()
        real = fc._atomic_replace

        def full_disk(path, write, binary):
            def partial(f):
                f.write(b'\x89PNG\r\n\x1a\n')  # the start of a PNG, then the disk is full
                raise OSError(28, 'No space left on device')
            return real(path, partial, binary)
        monkeypatch.setattr(fc, '_atomic_replace', full_disk)
        assert bg.current_cutout(old) == old
        assert open(old, 'rb').read() == before
        assert Image.open(old).mode == 'RGB'
        assert [p.name for p in tmp_path.iterdir() if p.name not in (old.name, 'abc_image_52.png')] == []
