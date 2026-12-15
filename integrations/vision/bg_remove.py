"""An avatar photo loses its background: the person cut out, the background made transparent.

Owner 2026-12-02: "the avatr upload is not doing BG removal?" - "the same model that is used in
makeittalk".  12-03: MakeItTalk's remove_bg code is PycharmProjects/backgroundremover (U^2-Net),
and it "shd be packaged within our code and model management of hartos".  Which of its models
central's live service runs could not be read (the service was down on 12-03); of its three,
u2net_human_seg cut people cleanest in a side-by-side the owner was shown
(nunba_builds/bg_models_1203.html), so it is the one used here.  As every model HARTOS uses as
a tool:

  * the network is HARTOS code (integrations/vision/u2net.py, vendored with its MIT notice);
  * the weights are a model-catalog row (BG_MODEL_ID, model_type 'bg_remove') that model setup
    fetches on need through the orchestrator's 'bg_remove' loader (BgRemoveLoader below), into
    model_storage (the one place models live) and through its one Hugging Face fetch; loaded on
    the CPU and evicted by the lifecycle when idle; nothing is bundled or fetched by hand;
  * the file is trusted by its content (BG_SHA256, BG_BYTES): the mirror is one person's account,
    and it holds byte for byte the u2net_human_seg.pth the backgroundremover checkout carries;
  * the photo as sent is kept whenever the cut cannot be made (no model here yet, offline, a
    photo over the one decode limit, an error), so an upload is never held up or failed by it.

The cut is backgroundremover's own (bg.remove without alpha matting: detect.predict, then
naive_cutout): the network's mask, scaled to the photo, is the alpha, and the background is left
transparent, with nothing stored under its clear pixels, as the avatars MakeItTalk made are.
Owner 2026-12-07: "we shd have transparent background which worked for existing avatrs" and
"for the next build switch it", after a side-by-side of one face and one speech on white, on
transparent and on the photo as sent (claude_scratch/60687043/bgcmp_1207): the face moved the
same on all three; AvatarForcing reads the portrait with cv2.imread, which drops the alpha, so
it sees the clear pixels as black, and the hair edge fades into that more cleanly than into
white.  The device link's size bound shrinks a transparent avatar as a PNG
(frame_store.shrink_frame keep_alpha), so it still reaches a phone.  It replaces the white
backdrop of 12-03 (owner 12-01 face-image rule: "plain background").
"""
import logging
import threading
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

BG_MODEL_ID = 'bg_remove-u2net-human-seg'
BG_REPO = 'SumeetShanbhag/u2net-human-seg'
BG_FILE = 'u2net_human_seg.pth'
#: u2net_human_seg.pth as backgroundremover/models/u2haa..u2had join it (MakeItTalk's copy),
#: the same bytes as the file in BG_REPO (its LFS sha256, read 2026-12-03).
BG_SHA256 = '13f0396e3f6fbc1d7ab55a8558640bef306a59b9110a5c595eb949ff69cf2414'
BG_BYTES = 176315793
#: The weights' own licence: xuebinqin/U-2-Net, where u2net_human_seg was published.
BG_LICENSE = 'apache-2.0'
#: The network's input side (backgroundremover's RescaleT(320)).
NET_SIDE = 320
#: How long an upload waits for the model to load when its weights are on disk (~2 s to read
#: 176 MB and build the network).  With no weights on disk an upload does not wait at all: the
#: fetch goes on in model setup and this photo is kept as sent.
LOAD_WAIT_S = 15.0

_lock = threading.Lock()
_ready = threading.Event()
_net = None


def model_dir() -> Path:
    """This row's folder in model storage (model_storage.get_tool_dir)."""
    from integrations.service_tools.model_storage import model_storage
    return model_storage.get_tool_dir(BG_MODEL_ID)


def model_path() -> Path:
    return model_dir() / BG_FILE


def weights_trusted(path) -> bool:
    """True when the file at ``path`` is the pinned weights (size, then sha256)."""
    path = Path(path)
    try:
        if path.stat().st_size != BG_BYTES:
            return False
    except OSError:
        return False
    from security.audit_trail import sha256_file
    digest, _size = sha256_file(path)
    return digest == BG_SHA256


def _build_net(path: Path):
    import torch
    from integrations.vision.u2net import U2NET
    net = U2NET(3, 1)
    net.load_state_dict(torch.load(str(path), map_location='cpu', weights_only=True))
    net.eval()
    return net


def _model_ready() -> bool:
    """True when the model is loaded.  When it is not, model setup is asked for it; with the
    weights on disk this waits up to LOAD_WAIT_S for the load, and with none it answers False
    at once (a fresh install or offline: an upload never waits on a fetch)."""
    if _net is not None:
        return True
    on_disk = model_path().is_file()
    try:
        from integrations.service_tools import model_orchestrator
        model_orchestrator.get_orchestrator().ensure_loaded_async('bg_remove', caller='bg_remove')
    except Exception:
        logger.warning('bg_remove: model setup could not be asked for the background model',
                       exc_info=True)
        return False
    return on_disk and _ready.wait(LOAD_WAIT_S) and _net is not None


def _predict_mask(rgb):
    """The network's person mask for an HxWx3 uint8 photo, NET_SIDE square, float32 in
    [0, 1] (backgroundremover detect.predict: resize, normalise, the first output, min-max)."""
    import cv2
    import numpy as np
    import torch
    net = _net
    if net is None:
        raise RuntimeError('the background model is not loaded')
    x = cv2.resize(rgb, (NET_SIDE, NET_SIDE), interpolation=cv2.INTER_AREA).astype(np.float32)
    x /= max(float(x.max()), 1.0)
    x = (x - np.array([0.485, 0.456, 0.406], np.float32)) / np.array([0.229, 0.224, 0.225],
                                                                     np.float32)
    with torch.inference_mode():
        d = net(torch.from_numpy(x.transpose(2, 0, 1)).unsqueeze(0))[0][0, 0].numpy()
    lo, hi = float(d.min()), float(d.max())
    return (d - lo) / (hi - lo) if hi > lo else np.zeros_like(d)


def person_alpha(rgb):
    """The person's alpha for an HxWx3 uint8 photo: the network's mask scaled to the photo,
    HxW uint8 (backgroundremover naive_cutout: mask.resize(img.size, LANCZOS))."""
    import numpy as np
    from PIL import Image
    h, w = rgb.shape[:2]
    mask = np.clip(np.asarray(_predict_mask(rgb), dtype=np.float32), 0.0, 1.0)
    small = Image.fromarray(np.rint(mask * 255).astype(np.uint8), mode='L')
    return np.asarray(small.resize((w, h), Image.LANCZOS))


def remove_background(src) -> Optional[Path]:
    """A copy of the photo at ``src`` with its background made transparent (RGBA, the
    network's mask as the alpha, nothing stored under the clear pixels: backgroundremover's
    naive_cutout), written next to it as <stem>_nobg.png; None, and the photo is kept as sent,
    when the cut cannot be made.  The file at ``src`` is never changed."""
    src = Path(src)
    try:
        import numpy as np
        from PIL import Image, ImageOps

        from integrations.vision import frame_store
        with Image.open(src) as img:
            w, h = img.size                    # the header's claim; nothing decoded yet
            if w * h > frame_store.MAX_FRAME_PIXELS:
                logger.info('bg_remove: %s claims %dx%d, over the decode limit; kept as sent',
                            src.name, w, h)
                return None
            if not _model_ready():             # after the size: an oversize photo never waits
                logger.info('bg_remove: the background model is not ready; %s kept as sent',
                            src.name)
                return None
            photo = ImageOps.exif_transpose(img).convert('RGB')
        alpha = person_alpha(np.asarray(photo))
        cut = Image.composite(photo.convert('RGBA'), Image.new('RGBA', photo.size, 0),
                              Image.fromarray(alpha, mode='L'))
        dst = src.with_name(f'{src.stem}{CUTOUT_SUFFIX}')
        # Written whole or not at all (rv_279 N1): current_cutout replaces a portrait already in
        # use, and a torn file would read as a transparent cut-out and cost the agent its face.
        import io

        from core.file_cache import atomic_bytes_write
        buf = io.BytesIO()
        cut.save(buf, format='PNG')
        atomic_bytes_write(str(dst), buf.getvalue())
    except Exception:
        logger.warning('bg_remove: the background of %s could not be removed; kept as sent',
                       src.name, exc_info=True)
        return None
    try:
        from integrations.service_tools.model_lifecycle import get_model_lifecycle_manager
        get_model_lifecycle_manager().notify_access(BG_MODEL_ID)
    except Exception:
        logger.debug('bg_remove: the use was not stamped', exc_info=True)
    logger.info('bg_remove: %s cut out, its background transparent, as %s', src.name, dst.name)
    return dst


#: What remove_background names a cut-out: <stem of the photo as sent> + this.
CUTOUT_SUFFIX = '_nobg.png'
#: The photos an upload keeps beside its cut-out (Nunba upload_routes _save_file).
_PHOTO_SUFFIXES = ('.png', '.jpg', '.jpeg', '.webp', '.bmp')
_redo_lock = threading.Lock()


def current_cutout(path) -> Path:
    """The cut-out at ``path`` as remove_background makes it now.  Until 7 Dec (81f03b48f) the
    remover laid the person on plain white, in a PNG with no alpha; the face engine animated
    that white, so those agents' idle clips and video replies came out on white (owner 13 Dec:
    "white idle and background videos when bg removal is on").  Such a cut-out is made again,
    once, from the photo as sent that the upload kept beside it (<stem>.<ext>), by
    remove_background: the same transparent background as every cut-out since, under the same
    name, so the agent's image_url is unchanged and its idle clip (keyed by the portrait's
    mtime, avatarforcing_idle) is made again.  Any other file, a cut-out that has its alpha,
    one whose photo is gone, or one that cannot be cut now, is answered as it is."""
    path = Path(path)
    if not path.name.endswith(CUTOUT_SUFFIX):
        return path
    with _redo_lock:            # two video turns of one agent cut it once
        try:
            from PIL import Image
            with Image.open(path) as img:
                if 'A' in img.getbands() or 'transparency' in img.info:
                    return path
        except Exception:
            logger.debug('bg_remove: %s could not be read; used as it is', path.name, exc_info=True)
            return path
        stem = path.name[:-len(CUTOUT_SUFFIX)]
        photo = next((p for p in (path.with_name(stem + s) for s in _PHOTO_SUFFIXES)
                      if p.is_file()), None)
        if photo is None:
            logger.info('bg_remove: %s was cut onto white before 7 Dec and its photo is gone; '
                        'used as it is', path.name)
            return path
        logger.info('bg_remove: %s was cut onto white before 7 Dec; cutting %s again',
                    path.name, photo.name)
        cut = remove_background(photo)
        return Path(cut) if cut else path


try:
    from integrations.service_tools.model_orchestrator import ModelLoader as _LoaderBase
except Exception:        # the orchestrator is optional in a bare test import
    _LoaderBase = object


class BgRemoveLoader(_LoaderBase):
    """The model-setup loader for model_type 'bg_remove' (the orchestrator calls download /
    load / validate; see ModelOrchestrator.register_loader)."""

    def is_downloaded(self, entry) -> bool:
        return model_path().is_file() and model_path().stat().st_size > 0

    def download(self, entry) -> bool:
        """Fetch the pinned file through model storage's one Hugging Face fetch.  A file that
        is not the pin, fetched or already on disk, is deleted and refused."""
        if not self.is_downloaded(entry):
            from integrations.service_tools.model_storage import model_storage
            if model_storage.download_hf_model(BG_MODEL_ID, BG_REPO,
                                               allow_patterns=[BG_FILE]) is None:
                return False
        return self._verified()

    def _verified(self) -> bool:
        """True when the file on disk is the pinned one; else it is removed."""
        if not self.is_downloaded(None):
            return False
        if weights_trusted(model_path()):
            return True
        logger.warning('bg_remove: %s is not the pinned background model; removed and not '
                       'loaded', model_path())
        try:
            model_path().unlink()
        except OSError:
            logger.warning('bg_remove: the unpinned file could not be removed', exc_info=True)
        return False

    def load(self, entry, run_mode: str = 'cpu') -> bool:
        global _net
        if not self.download(entry):
            return False
        try:
            net = _build_net(model_path())
        except Exception:
            logger.warning('bg_remove: the background model did not load', exc_info=True)
            return False
        with _lock:
            _net = net
            _ready.set()
        return True

    def unload(self, entry) -> None:
        global _net
        with _lock:
            _ready.clear()
            _net = None

    def is_loaded(self, entry) -> bool:
        return _net is not None

    def validate(self, entry) -> tuple:
        """A fixed grey photo must give a mask of the network's side."""
        import numpy as np
        if _net is None:
            return (False, 'background model not loaded')
        mask = _predict_mask(np.full((NET_SIDE, NET_SIDE, 3), 128, dtype=np.uint8))
        return (mask.shape == (NET_SIDE, NET_SIDE), f'mask of {mask.shape}')
