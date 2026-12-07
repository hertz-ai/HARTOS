"""
Model Storage Manager — centralized model storage at ~/.hevolve/models/

Tracks all downloaded models (git repos, HuggingFace weights, npm projects
set up at runtime) in a single manifest.json so the user can see where their
disk space is going and the RuntimeToolManager can skip re-downloads.

Pattern from: integrations/vision/minicpm_installer.py
"""

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from core.node_bin import find_node, find_npm
from core.platform_paths import default_models_root, free_bytes
from core.subprocess_safe import run_bounded

logger = logging.getLogger(__name__)

#: Bounds on the two steps of an npm project's setup (install_npm_project):
#: ``npm install`` and the project's prepare script (which may download a
#: browser).  A step past its bound is killed and the setup fails.
NPM_INSTALL_TIMEOUT_S = 900.0
NPM_PREPARE_TIMEOUT_S = 900.0
#: Directories of an npm project that are never copied or fingerprinted.
_NPM_SKIP_DIRS = frozenset({'node_modules', '__pycache__'})
#: In a tool dir: the project files the last setup copied there (sorted
#: '/'-separated relative paths), so the next setup removes the ones the
#: project no longer has (_mirror_npm_project).
NPM_COPIED_LIST = '.hart_project_files.json'
#: One npm setup per tool directory at a time (two npm installs in one
#: folder corrupt it); the second caller waits, then finds the receipt.
_NPM_LOCKS: Dict[str, threading.Lock] = {}
_NPM_LOCKS_GUARD = threading.Lock()


class NpmSetupFailed(RuntimeError):
    """An npm project could not be set up; the message says why in words a
    person can be told (Node.js missing, npm install failed, timed out)."""

DEFAULT_BASE_DIR = Path(default_models_root())

# Back-compat alias.  Import-time constant, so it does NOT see a
# HEVOLVE_MODEL_DIR set after this module is imported — call
# get_base_dir() instead of reading this.
BASE_DIR = DEFAULT_BASE_DIR
MANIFEST_FILE = BASE_DIR / 'manifest.json'


def get_base_dir() -> Path:
    """Return the model-storage root, honouring ``HEVOLVE_MODEL_DIR``.

    THE single resolver for "where models live".  gpu_worker's
    ToolWorker._get_output_dir already read HEVOLVE_MODEL_DIR to place a
    tool's ``output/`` subdirectory, but ModelStorageManager pinned
    ~/.hevolve/models unconditionally — so the env var moved a tool's
    OUTPUT while its WEIGHTS still landed on the home drive.  Measured
    2026-09-21 on this box: C: had 23 GB free against F:'s 468 GB, and
    every production caller constructs RuntimeToolManager() with
    defaults, so a 10 GB download had no way to be steered off C:.
    Resolved here once; gpu_worker imports this instead of re-reading
    the variable.

    An unset/blank value keeps the historical default, so existing
    installs do not move.
    """
    raw = os.environ.get('HEVOLVE_MODEL_DIR', '').strip()
    if not raw:
        return DEFAULT_BASE_DIR
    return Path(os.path.expanduser(raw))


def earlier_base_dirs() -> List[Path]:
    """The roots models lived in before the person chose the current one, in
    the order they are looked in: ``HEVOLVE_MODEL_DIR_EARLIER``, a list joined
    with os.pathsep, which the app sets beside HEVOLVE_MODEL_DIR when it moves
    the models folder (Nunba desktop/models_location.py).  Unset, nothing is
    looked for anywhere but the current root, so a run that only points
    HEVOLVE_MODEL_DIR somewhere (a test, an operator) never reads another."""
    from core.platform_paths import _off_the_real_root_under_test
    raw = os.environ.get('HEVOLVE_MODEL_DIR_EARLIER', '')
    # A test process that inherited the app's variable (a pytest an agent runs
    # from inside Nunba) is kept off the person's real models folder: the one
    # under-test guard swaps the real root for a scratch one (review rv_149 M6).
    return [Path(_off_the_real_root_under_test(
                os.path.expanduser(p.strip()), default_models_root(), 'earlier_models'))
            for p in raw.split(os.pathsep) if p.strip()]


def _holds_a_file(tool_dir: Path) -> bool:
    """Whether a tool's directory holds at least one real file (is_downloaded
    says why an empty directory, or one with only an empty output/, is not a
    download).  any() stops at the first file, so a 6 GB tree is not walked."""
    if not tool_dir.exists():
        return False
    return any(p.is_file() for p in tool_dir.rglob("*"))


class ModelStorageManager:
    """Centralized model storage with manifest tracking."""

    def __init__(self, base_dir: Path = None):
        # A base_dir the caller names is kept as named.  Without one the root
        # is get_base_dir()'s answer at the moment it is read (the base_dir
        # property), not at construction: the module singleton below is built
        # at IMPORT, and the app sets HEVOLVE_MODEL_DIR from the person's
        # chosen model folder at start (Nunba desktop/models_location.py), so
        # an import that ran first must not pin the home drive (#149, owner
        # 2026-12-05: "fix em all so that nothing is a constraint coz of
        # storage").
        self._named_base_dir = Path(base_dir) if base_dir else None
        # The directory is created LAZILY, on the first write
        # (_write_manifest, and the per-tool writers that already mkdir with
        # parents=True), never here.  This constructor runs at IMPORT through
        # the module singleton below, and base_dir can be a user path on an
        # external drive (HEVOLVE_MODEL_DIR).  An eager mkdir turned an
        # unplugged drive into "cannot import model_storage", which took
        # vram_manager and Nunba's TTS down with it (2026-09-23).  Nor is
        # there a fallback to the home directory: that would make the
        # person's models "disappear" and could re-download them onto C:.

    # ── Path helpers ──────────────────────────────────────────────

    @property
    def base_dir(self) -> Path:
        """The models root: the one the caller named, else get_base_dir()'s."""
        return self._named_base_dir or get_base_dir()

    @base_dir.setter
    def base_dir(self, value) -> None:
        self._named_base_dir = Path(value) if value else None

    @property
    def manifest_file(self) -> Path:
        """The ledger travels with the root it describes."""
        return self.base_dir / 'manifest.json'

    def is_reachable(self) -> bool:
        """Can models be stored here at all -- as opposed to "none are here"?

        An empty manifest cannot tell those apart: an unplugged external
        drive (HEVOLVE_MODEL_DIR) reads as empty, exactly like a fresh
        install. Only the fresh install means "go download them"; the
        unplugged drive means "the models exist, they are just not
        attached". Callers that would act on "not downloaded" -- fetching
        again, or telling the person a model is missing -- ask this first.

        True when base_dir is a directory, or when its nearest existing
        ancestor is a directory (so the first write can create it). False
        when no ancestor exists (a drive that is not there) or the nearest
        one is a file.
        """
        for candidate in (self.base_dir, *self.base_dir.parents):
            try:
                if candidate.exists():
                    return candidate.is_dir()
            except OSError:
                return False
        return False

    def get_tool_dir(self, tool_name: str) -> Path:
        """Return the storage directory for a given tool.

        A tool already set up under a root the models used to live in
        (earlier_base_dirs: the folders the app names when the person moved
        their models folder) stays there: it is found, run, updated and written
        beside (its output/) where it is, never fetched again (#149: ACE-Step
        and the face engine took ~16 min each to set up).  The earlier roots
        are asked FIRST, so a file a writer puts under the current root for
        such a tool can never turn the answer to an empty folder (review rv_149
        C1).  Every tool not already there goes to the current root.  A caller
        that names its own base_dir gets exactly that folder.  An unplugged
        chosen drive still reads as "not here" (is_reachable): a tool that was
        never under an earlier root is not fetched onto one.
        """
        return self._tool_root(tool_name) / tool_name

    def _tool_root(self, tool_name: str) -> Path:
        """The models root a tool lives under (get_tool_dir's rule): the first
        earlier root that already holds it, else the current root.  A name with
        folders in it ('gguf/<repo>') still answers a root, never a folder in one."""
        base = self.base_dir
        if self._named_base_dir is None:
            for root in earlier_base_dirs():
                if root != base and _holds_a_file(root / tool_name):
                    return root
        return base

    def _manifest_file_for(self, tool_name: str) -> Path:
        """The ledger a tool's receipt is kept in: the manifest of the root the
        tool lives in (_tool_root), so a tool set up before the models folder
        moved keeps its receipt (review rv_149 M5, R2-B2)."""
        return self._tool_root(tool_name) / 'manifest.json'

    # ── Manifest I/O ─────────────────────────────────────────────

    def _read_manifest(self, manifest_file: Optional[Path] = None) -> Dict:
        manifest_file = manifest_file or self.manifest_file
        if manifest_file.exists():
            try:
                return json.loads(manifest_file.read_text())
            except (json.JSONDecodeError, OSError):
                logger.warning("Corrupt manifest.json — resetting")
        return {"tools": {}}

    def _write_manifest(self, data: Dict, manifest_file: Optional[Path] = None) -> None:
        # The one writer that goes straight into a root, so it makes the
        # directory; an unreachable one raises here, honestly (see __init__).
        manifest_file = manifest_file or self.manifest_file
        manifest_file.parent.mkdir(parents=True, exist_ok=True)
        manifest_file.write_text(json.dumps(data, indent=2))

    def get_manifest(self) -> Dict:
        """Return the full manifest: the current root's, with the receipts of
        the tools that still live under an earlier root (get_tool_dir) beside
        it, so a reader asking for a tool's receipt finds it wherever it is."""
        manifest = self._read_manifest()
        if self._named_base_dir is None:
            tools = manifest.setdefault("tools", {})
            for root in earlier_base_dirs():
                earlier = self._read_manifest(root / 'manifest.json').get("tools", {})
                for name, row in earlier.items():
                    if name not in tools and self._tool_root(name) == root:
                        tools[name] = row
        return manifest

    # ── Download state ───────────────────────────────────────────

    def is_downloaded(self, tool_name: str) -> bool:
        """Check if a tool's models are already downloaded.

        The DIRECTORY is the source of truth, not the manifest.  Models can
        arrive by paths that never call mark_downloaded(): measured on a live
        box 2026-08-29, ~/.hevolve/models held 12.3 GB across minicpm (6600MB),
        stt (5347MB), luxtts (342MB) and tts (59MB) with no manifest row, so
        this returned False for all four.  Callers act on that -- runtime_manager
        :126 and :160 gate tool use on it, :209 and :302 report it to the UI,
        and download_hf_model:163 would re-fetch every one of those gigabytes.
        manifest.json stays what its own module docstring calls it, a ledger of
        where disk space went; presence on disk answers "is it downloaded".

        A directory without FILES is not a download.  `tool_dir.mkdir()` runs
        BEFORE each fetch, so a failure leaves an empty directory behind
        (diffrhythm's HF call took a 401 and left one).  Several tools also
        pre-create an `output/` subdirectory, so kokoro/chatterbox/cosyvoice
        each held one empty child dir and nothing else -- a plain
        `any(iterdir())` counts that as content and answers True.  Requiring a
        real file is what separates "downloaded" from "directory exists".
        any() short-circuits on the first hit, so this does not walk a 6 GB
        tree.
        """
        return _holds_a_file(self.get_tool_dir(tool_name))

    def mark_downloaded(self, tool_name: str, source_url: str,
                        size_bytes: int = 0, patterns=None) -> None:
        """Record that a tool's models have been downloaded.

        ``patterns`` is the ``allow_patterns`` the fetch ran with (None =
        the whole repo).  It is recorded because the receipt otherwise
        cannot say WHAT it is a receipt for: a fetch narrowed to
        ``model_index.json`` writes the same row shape as a fetch of the
        full 28 GB pipeline, and the next caller asking for the pipeline
        would be told it already has it.  Self-caught 2026-09-21 — an
        instrument check that pulled 4 config files (2,194 bytes) left a
        row that made the real download a no-op.
        """
        ledger = self._manifest_file_for(tool_name)
        manifest = self._read_manifest(ledger)
        manifest.setdefault("tools", {})[tool_name] = {
            "source_url": source_url,
            "size_bytes": size_bytes,
            "downloaded_at": datetime.now().isoformat(),
            "path": str(self.get_tool_dir(tool_name)),
            "patterns": sorted(patterns) if patterns else None,
        }
        self._write_manifest(manifest, ledger)
        logger.info(f"Marked {tool_name} as downloaded ({size_bytes / 1e9:.2f} GB)")

    # ── Size tracking ────────────────────────────────────────────

    def get_tool_size(self, tool_name: str) -> int:
        """Return total bytes used by a tool's directory."""
        tool_dir = self.get_tool_dir(tool_name)
        if not tool_dir.exists():
            return 0
        total = 0
        for f in tool_dir.rglob('*'):
            if f.is_file():
                total += f.stat().st_size
        return total

    def get_total_size(self) -> int:
        """Return total bytes used by all models."""
        if not self.base_dir.exists():
            return 0
        total = 0
        for f in self.base_dir.rglob('*'):
            if f.is_file():
                total += f.stat().st_size
        return total

    # ── Git clone ────────────────────────────────────────────────

    def clone_repo(self, tool_name: str, repo_url: str,
                   branch: str = None) -> Optional[Path]:
        """Clone (or pull) a git repo into the tool's directory.

        Returns the tool directory on success, None on failure.
        """
        tool_dir = self.get_tool_dir(tool_name)

        if tool_dir.exists() and (tool_dir / '.git').exists():
            # Already cloned — pull latest
            logger.info(f"Pulling latest for {tool_name}...")
            try:
                _git_kwargs = dict(cwd=str(tool_dir), capture_output=True, timeout=120)
                if sys.platform == 'win32':
                    _git_kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
                subprocess.run(['git', 'pull'], **_git_kwargs)
                return tool_dir
            except Exception as e:
                logger.warning(f"git pull failed for {tool_name}: {e}")
                return tool_dir  # still usable

        # Fresh clone
        logger.info(f"Cloning {repo_url} into {tool_dir}...")
        tool_dir.mkdir(parents=True, exist_ok=True)
        cmd = ['git', 'clone', '--depth', '1']
        if branch:
            cmd += ['--branch', branch]
        cmd += [repo_url, str(tool_dir)]

        try:
            _clone_kwargs = dict(capture_output=True, text=True, timeout=300)
            if sys.platform == 'win32':
                _clone_kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
            result = subprocess.run(cmd, **_clone_kwargs)
            if result.returncode != 0:
                logger.error(f"git clone failed: {result.stderr[:300]}")
                return None
            size = self.get_tool_size(tool_name)
            self.mark_downloaded(tool_name, repo_url, size)
            return tool_dir
        except Exception as e:
            logger.error(f"git clone failed for {tool_name}: {e}")
            return None

    # ── HuggingFace download ─────────────────────────────────────

    # A download is "complete" only within this margin of the byte count
    # mark_downloaded() recorded on the run that finished.  Not 1.0: the
    # receipt is written from get_tool_size() AFTER the fetch, so a tool
    # that writes a log line or an output/ file later grows past its own
    # receipt, and a hair under is ordinary filesystem noise.
    _COMPLETE_SIZE_RATIO = 0.99

    def hf_download_is_complete(self, tool_name: str,
                                allow_patterns=None) -> bool:
        """True when the recorded download is still all there on disk.

        ``is_downloaded()`` answers "are there files", which is the right
        question for its callers and must not change (its own docstring
        records why it trusts the disk over the manifest).  It is the
        WRONG question for "may I skip the fetch", because ANY one file
        answers it.  MEASURED 2026-09-21 on this box:
        ~/.hevolve/models/ltx2 carried a manifest row reading
        28,405,153,793 bytes from 2026-04-16 while the directory held
        1,336,240,620 — 4.7% — everything but a stray LoRA having been
        reclaimed by the 2026-09-13 disk-full triage.  is_downloaded()
        said True, so download_hf_model returned early and the 27 GB
        could never come back: an interrupted or pruned fetch was
        permanent, and the tool it belonged to could never start.

        Requiring the receipt AND the bytes makes the repair automatic —
        snapshot_download re-runs and skips the files that survived, so
        resuming costs only what is actually missing.  A tool with files
        but no receipt (weights placed by some other path, the case
        is_downloaded exists for) also re-runs, which is a metadata call
        and no re-transfer.
        """
        row = self._read_manifest(self._manifest_file_for(tool_name)).get("tools", {}).get(tool_name)
        if not row:
            return False
        # A receipt covers only the pattern set it was taken under.  A
        # narrower one (or one from before patterns were recorded, which
        # reads as the whole repo) cannot vouch for a wider request.
        if "patterns" in row:
            want = sorted(allow_patterns) if allow_patterns else None
            if row.get("patterns") != want:
                return False
        recorded = row.get("size_bytes") or 0
        if recorded <= 0:
            # Older receipts carry no size; fall back to presence so we
            # do not re-fetch a download that predates size tracking.
            return self.is_downloaded(tool_name)
        return self.get_tool_size(tool_name) >= recorded * self._COMPLETE_SIZE_RATIO

    def download_hf_model(self, tool_name: str, repo_id: str,
                          **kwargs) -> Optional[Path]:
        """Download a HuggingFace model using snapshot_download.

        Pattern from minicpm_installer.py.
        Returns the tool directory on success, None on failure.
        """
        tool_dir = self.get_tool_dir(tool_name)
        allow_patterns = kwargs.get("allow_patterns")

        if self.hf_download_is_complete(tool_name, allow_patterns):
            logger.info(f"HF model for {tool_name} already downloaded")
            return tool_dir

        tool_dir.mkdir(parents=True, exist_ok=True)

        try:
            from huggingface_hub import snapshot_download
            logger.info(f"Downloading {repo_id} to {tool_dir}...")
            snapshot_download(
                repo_id=repo_id,
                local_dir=str(tool_dir),
                local_dir_use_symlinks=False,
                **kwargs,
            )
            size = self.get_tool_size(tool_name)
            self.mark_downloaded(tool_name, f"hf://{repo_id}", size,
                                 patterns=allow_patterns)
            return tool_dir
        except ImportError:
            logger.error("huggingface_hub not installed. pip install huggingface_hub")
            return None
        except Exception as e:
            # A fetch that cannot reach the Hub must not destroy an install
            # that already works offline.  setup_tool no longer pre-checks
            # is_downloaded for hf tools, so without this an air-gapped or
            # briefly-offline boot would turn every already-present model
            # (whisper, minicpm, ...) into "Download failed".  Degraded, and
            # said so: the files are there, their completeness is unproven.
            if self.is_downloaded(tool_name):
                logger.warning(
                    f"HF download failed for {tool_name}: {e} — keeping the "
                    f"{self.get_tool_size(tool_name) / 1e9:.2f} GB already in "
                    f"{tool_dir}; completeness UNVERIFIED this run"
                )
                return tool_dir
            logger.error(f"HF download failed for {tool_name}: {e}")
            return None

    # ── npm project (Node packages set up at runtime) ────────────
    #
    # Owner ruling A16 (2026-10-14): an optional capability is set up on
    # demand at runtime, into this storage, never packaged into a build.  An
    # npm project is HARTOS's own source (package.json naming exact versions,
    # plus its scripts); the packages it names arrive here through npm, and
    # its prepare script (run with Node afterwards) fetches anything else it
    # needs, such as a headless browser, into the same folder.  The receipt
    # (mark_downloaded) names the project's fingerprint, so a HARTOS update
    # that changes the project sets it up again.

    @staticmethod
    def _npm_project_files(project_dir: str) -> List[str]:
        """The project's files to copy, as sorted relative paths: everything
        but Python files (the project folder is also a Python package, so
        package-data ships it) and the _NPM_SKIP_DIRS."""
        out = []
        for root, dirs, files in os.walk(project_dir):
            dirs[:] = sorted(d for d in dirs if d not in _NPM_SKIP_DIRS)
            for name in files:
                if name.endswith(('.py', '.pyc')):
                    continue
                out.append(os.path.relpath(os.path.join(root, name), project_dir))
        return sorted(out)

    def npm_project_fingerprint(self, project_dir: str) -> str:
        """sha256 over the project's files (each relative path, then its bytes)."""
        digest = hashlib.sha256()
        for rel in self._npm_project_files(project_dir):
            digest.update(rel.replace(os.sep, '/').encode('utf-8') + b'\0')
            with open(os.path.join(project_dir, rel), 'rb') as fh:
                digest.update(fh.read())
            digest.update(b'\0')
        return digest.hexdigest()

    @staticmethod
    def _npm_declares_dependencies(project_dir: str) -> bool:
        """Does the project's package.json name any dependency?  npm makes no
        node_modules for a project that names none.  An unreadable
        package.json counts as naming some (its install then has to show
        them)."""
        try:
            with open(os.path.join(project_dir, 'package.json'), encoding='utf-8') as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            return True
        if not isinstance(doc, dict):
            return True
        return any(doc.get(key) for key in ('dependencies', 'optionalDependencies'))

    def npm_install_is_complete(self, tool_name: str, project_dir: str) -> bool:
        """True when this exact project was set up here and its packages are
        still on disk: the receipt names the project's current fingerprint
        and ``node_modules`` exists (or the project names no dependency, for
        which npm makes none).  A partly finished setup leaves no receipt
        (mark_downloaded is its last step)."""
        row = self._read_manifest(self._manifest_file_for(tool_name)).get("tools", {}).get(tool_name)
        if not row or not os.path.isdir(project_dir):
            return False
        if row.get("source_url") != 'npm:' + self.npm_project_fingerprint(project_dir):
            return False
        return ((self.get_tool_dir(tool_name) / 'node_modules').is_dir()
                or not self._npm_declares_dependencies(project_dir))

    def _mirror_npm_project(self, project_dir: str, tool_dir: Path) -> None:
        """Make the project's files in ``tool_dir`` the source's own.

        Removes each file an earlier setup copied (NPM_COPIED_LIST) that the
        project no longer has, and the folders that leaves empty; writes the
        new list; then copies every project file.  A HARTOS update that
        deletes or renames a file therefore leaves no stale copy behind
        (peer validation of 38a220495).  Only listed files are touched:
        node_modules, the browser a prepare script downloaded there, npm's
        lock file and anything else not copied by a setup stay
        (_remove_listed_files says how a listed path is checked).  The list
        is written before the copy, so a copy that fails half way still
        names every file it may have placed.  Raises OSError.
        """
        files = [rel.replace(os.sep, '/') for rel in self._npm_project_files(project_dir)]
        listing = tool_dir / NPM_COPIED_LIST
        try:
            before = json.loads(listing.read_text(encoding='utf-8'))
        except FileNotFoundError:
            before = []
        except (OSError, ValueError) as e:
            logger.warning("%s is unreadable (%s); no earlier project file is removed",
                           listing, e)
            before = []
        keep = set(files)
        self._remove_listed_files(tool_dir, [rel for rel in (before if isinstance(before, list) else ())
                                             if isinstance(rel, str) and rel not in keep])
        tool_dir.mkdir(parents=True, exist_ok=True)
        listing.write_text(json.dumps(files), encoding='utf-8')
        for rel in files:
            dest = tool_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(os.path.join(project_dir, rel), dest)

    @staticmethod
    def _remove_listed_files(tool_dir: Path, entries: List[str]) -> None:
        """Remove each file an earlier setup listed (NPM_COPIED_LIST) and the
        folders that leaves empty.  Never raises.

        The list is data on disk, not trusted (amendment A24a).  An entry is
        removed only when it resolves -- os.path.realpath, so through links,
        junctions and 8.3 short names; compared after os.path.normcase, so in
        any letter case -- to a FILE strictly inside the tool dir, not inside
        what npm or a prepare script own (_NPM_SKIP_DIRS, resolved the same
        way) and not the list itself.  '.', '', a folder, an absolute path, a
        path on another drive or through a link that leads out is skipped.
        An entry that cannot be checked or removed (OSError, or ValueError
        for a name such as one with a NUL) is logged and skipped, so one bad
        entry never fails the setup -- nor every later one, since the list
        is rewritten only after this runs.  Review of a47b8c883: the lexical,
        case-sensitive guard before this removed node_modules/x/keep.js for
        'Node_Modules/x/keep.js', a file outside the tool dir for an entry
        through a junction, and raised PermissionError for '.'.
        """
        def resolved(path) -> str:
            return os.path.realpath(str(path))

        def inside(path: str, top: str) -> bool:
            """``path`` is ``top`` or below it (both resolved)."""
            path, top = os.path.normcase(path), os.path.normcase(top)
            try:
                return os.path.commonpath([path, top]) == top
            except ValueError:          # another drive, or not comparable
                return False

        root = resolved(tool_dir)
        fenced = [resolved(os.path.join(root, d)) for d in sorted(_NPM_SKIP_DIRS)]
        listing = resolved(os.path.join(root, NPM_COPIED_LIST))
        for rel in entries:
            try:
                path = resolved(os.path.join(root, rel))
                if (not inside(path, root) or os.path.normcase(path) == os.path.normcase(root)
                        or os.path.normcase(path) == os.path.normcase(listing)
                        or any(inside(path, top) for top in fenced)
                        or not os.path.isfile(path)):
                    continue
                os.remove(path)
            except (OSError, ValueError) as e:
                logger.warning("an earlier project file listed as %r in %s was left in place: %s",
                               rel, tool_dir, e)
                continue
            parent = os.path.dirname(path)
            while inside(parent, root) and os.path.normcase(parent) != os.path.normcase(root):
                try:
                    os.rmdir(parent)            # only when empty
                except OSError:
                    break
                parent = os.path.dirname(parent)

    @staticmethod
    def _check_free_disk(tool_dir: Path, need: int) -> None:
        """NpmSetupFailed unless ``need`` bytes are free where ``tool_dir``
        goes (core.platform_paths.free_bytes: its nearest existing folder,
        nothing created to measure it)."""
        try:
            free = free_bytes(tool_dir)
        except OSError as e:
            raise NpmSetupFailed('the free disk where it goes (%s) could not be read: %s'
                                 % (tool_dir, e)) from e
        if free < need:
            raise NpmSetupFailed('setting it up needs about %.1f GB of free disk where it goes '
                                 '(%s) and there is %.1f GB' % (need / 1e9, tool_dir, free / 1e9))

    @staticmethod
    def _npm_lock(tool_dir: Path) -> threading.Lock:
        key = os.path.normcase(os.path.abspath(str(tool_dir)))
        with _NPM_LOCKS_GUARD:
            return _NPM_LOCKS.setdefault(key, threading.Lock())

    @staticmethod
    def _npm_step(cmd: List[str], what: str, cwd: Path, timeout_s: float) -> None:
        """Run one setup step in ``cwd``, bounded; NpmSetupFailed unless it exits 0."""
        env = dict(os.environ, npm_config_update_notifier='false', npm_config_fund='false',
                   npm_config_audit='false')
        try:
            result = run_bounded(cmd, timeout=timeout_s, cwd=str(cwd), env=env,
                                 encoding='utf-8', errors='replace')
        except (OSError, ValueError) as e:
            raise NpmSetupFailed(f'{what} could not be started: {e}') from e
        if result.timed_out:
            logger.warning("%s timed out after %d s in cwd=%s", what, int(timeout_s), cwd)
            raise NpmSetupFailed(f'{what} timed out after {int(timeout_s)} s')
        if result.returncode != 0:
            # The log keeps the step's own words and where it ran (a failure
            # such as EPERM under a read-only install folder diagnoses itself
            # from them); the person is told a short tail.
            logger.warning("%s returned %d in cwd=%s:\n%s", what, result.returncode, cwd,
                           ((result.stdout or '') + (result.stderr or '')).strip()[-2000:]
                           or '<no output>')
            tail = ' '.join((result.stderr or result.stdout or '').split())[-400:]
            raise NpmSetupFailed(f'{what} failed (exit {result.returncode}): {tail}')
        logger.info("%s finished in %s: %s", what, cwd,
                    ' '.join((result.stdout or '').split())[-300:])

    def install_npm_project(self, tool_name: str, project_dir: str, *,
                            prepare: Optional[str] = None,
                            timeout_s: float = NPM_INSTALL_TIMEOUT_S,
                            min_free_bytes: int = 0) -> Path:
        """Set the npm project at ``project_dir`` up in this tool's directory.

        THE npm installer: RuntimeToolManager's npm rows and the WhatsApp
        gateway (integrations/social/whatsapp_supervisor.ensure_baileys_deps,
        with its own storage root) both set up through it.

        Mirrors the project's files there (_mirror_npm_project: copied, and
        files an earlier setup copied that the project no longer has
        removed), runs ``npm install --prefer-offline`` there (bounded by
        ``timeout_s``), then ``node <prepare>`` when the project names a
        prepare script, and records the receipt.  Idempotent: a complete setup of
        this exact project returns at once; one setup per tool directory
        runs at a time.  ``min_free_bytes``: the free disk the setup needs
        where the tool dir goes (core.platform_paths.free_bytes), checked
        before anything is copied (A13/A14: a download checks the disk
        first).  Returns the tool directory; raises NpmSetupFailed
        (not enough free disk, or it cannot be read; no package.json in the
        project; Node.js or npm missing; a step failed or ran past its
        bound; npm made no node_modules for a project that names
        dependencies; the copy failed; any other OSError, such as a
        project file that cannot be read or a receipt that cannot be
        written), leaving no receipt.  NpmSetupFailed is the only error it
        raises for a setup that did not finish (amendment A24b ii).
        """
        tool_dir = self.get_tool_dir(tool_name)
        with self._npm_lock(tool_dir):
            try:
                return self._install_npm_project_locked(tool_name, project_dir, tool_dir,
                                                        prepare, timeout_s, min_free_bytes)
            except OSError as e:
                raise NpmSetupFailed(f'the setup in {tool_dir} could not finish: {e}') from e

    def _install_npm_project_locked(self, tool_name: str, project_dir: str, tool_dir: Path,
                                    prepare: Optional[str], timeout_s: float,
                                    min_free_bytes: int) -> Path:
        """install_npm_project's steps, under its per-folder lock."""
        if self.npm_install_is_complete(tool_name, project_dir):
            return tool_dir
        if not os.path.isfile(os.path.join(project_dir, 'package.json')):
            # npm install in a folder with no package.json walks up to the
            # nearest ancestor that has one and installs there.
            raise NpmSetupFailed('the project at %s has no package.json' % project_dir)
        if min_free_bytes > 0:
            self._check_free_disk(tool_dir, min_free_bytes)
        node, npm = find_node(), find_npm()
        if not node or not npm:
            raise NpmSetupFailed(
                'Node.js is not installed on this computer (%s not found)'
                % ' and '.join(n for n, p in (('node', node), ('npm', npm)) if not p))
        fingerprint = self.npm_project_fingerprint(project_dir)
        try:
            self._mirror_npm_project(project_dir, tool_dir)
        except OSError as e:
            raise NpmSetupFailed(f'the project could not be copied into {tool_dir}: {e}') from e
        # npm on Windows is a .cmd shim; launch_argv is how a shim is run.
        from integrations.coding_agent.installer import launch_argv
        # --prefer-offline: what npm's cache already holds is not fetched
        # again (a re-setup after an update changes little).
        self._npm_step(launch_argv([npm, 'install', '--no-audit', '--no-fund',
                                    '--loglevel=error', '--prefer-offline']),
                       'npm install', tool_dir, timeout_s)
        if not (tool_dir / 'node_modules').is_dir() \
                and self._npm_declares_dependencies(project_dir):
            raise NpmSetupFailed('npm install finished but made no node_modules in %s'
                                 % tool_dir)
        if prepare:
            self._npm_step([node, prepare], prepare, tool_dir, NPM_PREPARE_TIMEOUT_S)
        self.mark_downloaded(tool_name, 'npm:' + fingerprint, self.get_tool_size(tool_name))
        return tool_dir

    # ── Cleanup ──────────────────────────────────────────────────

    def remove_tool(self, tool_name: str) -> bool:
        """Remove a tool's models and manifest entry."""
        # The ledger is the one of the root the tool lives in, asked while the
        # tool is still there to answer it (review rv_149 R2-B3).
        ledger = self._manifest_file_for(tool_name)
        tool_dir = self.get_tool_dir(tool_name)
        if tool_dir.exists():
            shutil.rmtree(tool_dir, ignore_errors=True)

        manifest = self._read_manifest(ledger)
        manifest.get("tools", {}).pop(tool_name, None)
        self._write_manifest(manifest, ledger)

        logger.info(f"Removed {tool_name} from model storage")
        return True


# Global singleton
model_storage = ModelStorageManager()
