"""
Runtime Tool Manager — orchestrates the full lifecycle of media tools.

Manages: detect → download → start → register → stop → unload
Persists state to ~/.hevolve/tool_state.json so restarts skip completed setup.

All sidecar servers use dynamic port allocation (no fixed ports).
Whisper runs in-process (no sidecar).

On-demand tools (``on_demand: True``, owner ruling A16) have no server: a
Node project whose packages are set up at runtime (``download_type: 'npm'``,
model_storage.install_npm_project) when a task asks for it, after the
owner's consent, and then run by that task.  setup_tool installs and
prepares them and stops there (no VRAM, no sidecar); setup_available_tools
never sets them up; tool_ready says whether one is usable.

A ``download_type: 'pip'`` row (A16: "a pip-in-isolated-env setup belongs
here") is on demand too: ``pip_package`` is installed with the host's pip
runner (install_pip_tool: a frozen host's _run_pip into the private D: site
whenever one can be made, else integrations.coding_agent.installer
.pip_install), then ``pip_prepare`` (arguments for ``python -m``) is run
with ``pip_prepare_dir`` (an environment name and a folder beside that
site) naming where it downloads to.  ``pip_ready`` answers tool_ready.  The
'crawl4ai' row is the first: integrations.web_crawler carried these steps
as an installer of its own.

A row may also carry (amendment A14, for Remotion's row), each checked IN
setup_tool so no caller -- an agent tool, POST /api/tools/<name>/setup --
gets past it:
  ``enabled_by``   an env flag; the row is off unless it is set
                   (core.config_cache.env_flag, default off: tool_enabled);
  ``consent``      a capability id ('<family>:<id>') set up only after the
                   owner's yes on the one consent card
                   (capability_setup.ask_owner_for_setup with
                   ``consent_reason``, the card's words: ask_tool_consent);
  ``npm_min_free_bytes``  the free disk an npm setup checks first.
setup_tool_async runs a setup on a thread of its own, one per tool, so a
caller can wait as long as it can afford and leave it running.  A pip row's
steps run one at a time per tool whoever calls setup_tool (install_pip_tool's
lock), and POST /api/tools/<name>/setup joins the setup in flight.
"""

import atexit
import json
import logging
import os
import re
import subprocess
import sys
import time
from concurrent.futures import Future
from pathlib import Path
from threading import Lock, Thread
from typing import Dict, Optional

from core.subprocess_safe import run_bounded

from .model_storage import ModelStorageManager, NpmSetupFailed, model_storage
from .vram_manager import MODE_LADDER, VRAMManager, vram_manager
from .registry import service_tool_registry

logger = logging.getLogger(__name__)

STATE_FILE = Path.home() / '.hevolve' / 'tool_state.json'
SERVERS_DIR = os.path.join(os.path.dirname(__file__), 'servers')
# How long a freshly spawned sidecar has to print its PORT= line.
PORT_ANNOUNCE_TIMEOUT_S = 180
# How long to wait after that for the sidecar to actually accept on it.
PORT_LISTEN_TIMEOUT_S = 600
# integrations/vision/ — home of the LTX-Video sidecar, which predates
# servers/ and is the only working video server in the tree.
VISION_DIR = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), 'vision')
# Reel Studio's Remotion project (our templates and scripts, HARTOS source).
REEL_MOTION_PROJECT = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), 'reel_studio', 'motion', 'project')

def _crawl4ai_ready() -> bool:
    """The page reader's own answer: the package imports and a Playwright
    Chromium is installed (integrations.web_crawler, uncached)."""
    from integrations import web_crawler
    return web_crawler._crawl4ai_importable() and web_crawler._browser_installed()


def _pip_setup_target(folder):
    """(site, prepare_dir) for a pip row's install: the private D: site and
    ``folder`` beside it whenever D: can be made private
    (tts.package_installer, the CUDA-torch fallback's folder); otherwise
    (None, None), pip's own target and the prepare step's default folder.

    Owner, 2026-11-16: "Always D: when possible".  The first rule (D: only
    under 5 GiB free on C:) sent the 06:28 crawl4ai install to C:, which
    showed 5.0 GB free at that moment and 4.1 GB after."""
    if sys.platform != 'win32':
        return None, None
    try:
        from tts.package_installer import (  # type: ignore
            _D_DRIVE_ROOT, _make_private_d_drive_site)
    except ImportError:
        return None, None
    if not _make_private_d_drive_site():
        return None, None
    return (os.path.join(_D_DRIVE_ROOT, 'site-packages'),
            os.path.join(_D_DRIVE_ROOT, folder) if folder else None)


def _pip_import_error(package: str) -> str:
    """'' when ``package`` imports here; else why not, as the error's type
    and first line.  Any error counts: a package whose dependency is the
    wrong version raises AttributeError or RuntimeError on import, not
    ImportError, and that must reach the caller as a reason, not escape."""
    import importlib
    try:
        importlib.import_module(package)
        return ''
    except Exception as e:
        first = (str(e).strip().splitlines() or [''])[0]
        return f'{type(e).__name__}: {first}' if first else type(e).__name__


def _pip_target_folder(site):
    """The folder a pip setup writes into: ``site`` (the private D: site)
    when there is one; else, in a frozen host, the host's own user site,
    which its pip runner always names with --target
    (tts.package_installer._run_pip); else None, pip's own default, where
    pip itself skips a package it already has.  Review of d004480ca: with
    no private D: site the check looked at no folder, and every start of
    the app ran pip --target into the home site again."""
    if site:
        return site
    if not getattr(sys, 'frozen', False):
        return None
    try:
        from tts.package_installer import get_user_site_packages  # type: ignore
        return get_user_site_packages()
    except Exception as e:
        logger.debug(f"no host user site to look in: {type(e).__name__}: {e}")
        return None


def _pip_installed_version(package: str, site) -> str:
    """The version of ``package`` already in ``site``, the folder a pip
    --target setup installs into (_pip_target_folder); '' when it is not
    there or there is no such folder.  pip --target installs the package
    and every dependency again over what is there."""
    if not site:
        return ''
    from importlib import metadata
    want = re.sub(r'[-_.]+', '-', package).lower()
    try:
        for dist in metadata.distributions(path=[str(site)]):
            if re.sub(r'[-_.]+', '-', dist.metadata.get('Name') or '').lower() == want:
                return dist.version or 'of an unknown version'
    except Exception as e:
        logger.warning(f"could not read what {site} holds: {type(e).__name__}: {e}")
    return ''


class PipSetupFailed(RuntimeError):
    """A pip row's setup did not finish; the message is the reason, written
    for whoever asked (NpmSetupFailed, for a pip row)."""


#: ``scheme://name:password@`` in an index URL pip printed, to the last @
#: before the host: a password may hold one (name:p@ss@host left "ss@host").
#: A ? or # ends the host part, so an @ in a query is no login.
_URL_LOGIN = re.compile(r'://[^/\s?#]*@')
#: Windows' long-path prefix \\?\ (or the device prefix \\.\) before a drive
#: letter, its separators written once or doubled.  pip prints it on a path
#: past 260 characters.  The guards that keep a drive or the home folder from
#: starting inside a word refused the backslash before the drive letter, so
#: \\?\C:\Users\Jane Doe\...\x.pyd came back whole, the person's name in it
#: (review of b1613c373; the commit before it answered "x.pyd").
_DRIVE_PREFIX = r'(?:[\\/]{2,}[?.][\\/]+)?'
#: The folders of an absolute path, so only the file's own name is answered:
#: a drive path (C:\Users\Jane Doe\...\), a network path (\\server\share\...\),
#: a path from the root or the home mark (/home/.../, ~/...) and any of them
#: written as a file: URL.
#:   * A separator may be written more than once: pip prints an OSError with
#:     str(), which quotes the path and doubles every backslash
#:     ('C:\\Users\\Jane Doe\\...\\x.pyd'), and read as single separators that
#:     line came back whole (review of f2683dc2f, measured).
#:   * A folder's name may hold a space, an apostrophe or brackets (Jane Doe,
#:     Sean O'Brien, Program Files (x86)), so the folders run to the last
#:     separator before a character no file name holds.  Words standing
#:     between two paths can go with them; no folder's name stays behind.
#:   * A path from the root starts with a name right after the slash, so a
#:     slash standing alone between words ("1 / 2 / 3") is not one.
#:   * A drive path may carry the long-path prefix (_DRIVE_PREFIX).
_PATH_FOLDERS = re.compile(
    r'(?<![\w/:.~\\])'
    r'(?:file:/{1,3})?'
    r'(?:(?:' + _DRIVE_PREFIX + r'[A-Za-z]:[\\/]+|~[\\/]+)(?:[^\\/:*?"<>|\r\n]+[\\/]+)*'
    r'|(?:[\\/]{2,}[^\\/\s]+[\\/]+|/(?=[^\s\\/]))(?:[^\\/:*?"<>|\r\n]+[\\/]+)+)')
#: What a failed setup tells the person to do.
_PIP_REMEDY = 'Check the internet connection and the free disk space, then set {tool} up again.'


def _setup_reason(output, limit=300) -> str:
    """Why an installer step failed, from its output, safe to answer a
    caller with: its last ERROR line (else its last line), secrets and an
    index login replaced (security.secret_redactor), every absolute path
    cut to its file name (_PATH_FOLDERS; this computer's home folder is
    ``~`` first), 300 characters at most.  '' when there is no
    output, or it cannot be made safe; the whole output stays in the log.
    ``limit=None``: no cut, for a line that already carries a cut reason and
    the sentence saying what to do (web_crawler's note to the agent)."""
    lines = [line.strip() for line in str(output or '').splitlines() if line.strip()]
    if not lines:
        return ''
    reason = next((line for line in reversed(lines) if line.upper().startswith('ERROR')),
                  lines[-1])
    try:
        from security.secret_redactor import redact_secrets
        reason = redact_secrets(reason)[0]
    except Exception as e:
        logger.debug(f"a setup failure's reason was withheld (no redactor): {e}")
        return ''
    reason = _PATH_FOLDERS.sub('', _home_marked(_URL_LOGIN.sub('://', reason)))
    return reason[:limit].rstrip(' .')


def _home_marked(text: str) -> str:
    """``text`` with this computer's home folder written as ``~``, however
    its separators are written (either kind, once or doubled), so a path
    that ends AT the home folder (no file name after the person's name)
    does not keep the name.

    The home folder is matched whole: what follows it is a separator, a
    space, a quote, a closing mark or the end.  Matched as a prefix, home
    C:\\Users\\Jane turned C:\\Users\\Janet\\AppData\\x.pyd into
    "~t\\AppData\\x.pyd", which the folder pattern then left alone, and an
    8.3 short name starting with the home's name leaked the same way
    (review of f2683dc2f: a path the commit before it cut to "x.pyd").

    A drive home may be written with the long-path prefix (_DRIVE_PREFIX):
    \\\\?\\C:\\Users\\Jane Doe is the home mark too, prefix and all."""
    home = os.path.expanduser('~')
    if not home or home == '~' or len(home) < 4:
        return text
    parts = [re.escape(part) for part in re.split(r'[\\/]+', home) if part]
    if len(parts) < 2:
        return text
    pattern = (r'[\\/]+'.join(parts)
               # ... and a space ends it only when no folder name goes on
               # after the space (home ...\Jane is not the start of ...\Jane Doe\)
               + r'(?=[\\/\'",;)\]]|\.(?:\s|$)|$|\s(?![^\\/:*?"<>|\r\n]*[\\/]))')
    if home.startswith(('/', '\\')):
        pattern = r'(?<![\w.~\\/])[\\/]+' + pattern
    else:
        pattern = r'(?<![\w.~\\/:])' + _DRIVE_PREFIX + pattern
    return re.sub(pattern, lambda m: '~', text, flags=re.IGNORECASE)


def _pip_failed(tool_name: str, what: str, output) -> PipSetupFailed:
    """The failure of one step, said as what went wrong and what to do."""
    reason = _setup_reason(output)
    return PipSetupFailed(what + (f': {reason}. ' if reason else ' (its output is in the log). ')
                          + _PIP_REMEDY.format(tool=tool_name))


#: What a setup says when its package is there and does not import: the
#: internet and the disk are not the cause, and another pip would not help.
_NOT_IMPORTABLE_REMEDY = ("Installing it again would not fix this: it needs a fix in the app. "
                          "The whole error is in this computer's log.")


def _not_importable(what: str, why: str) -> PipSetupFailed:
    """A package that is installed and does not import, said as what is
    wrong (``why`` held to _setup_reason's rule) and what to do."""
    reason = _setup_reason(why)
    return PipSetupFailed(what + (f': {reason}. ' if reason else ' (its error is in the log). ')
                          + _NOT_IMPORTABLE_REMEDY)


def _read_the_site_again() -> None:
    """After a pip into the private D: site: the frozen host's own rule
    puts that site on sys.path (tts.package_installer
    .ensure_user_site_on_path, after the C: site).  The host ran it at the
    app's start, so a site this setup made was not on the path, and what
    was installed into it could not import until a restart."""
    try:
        from tts.package_installer import ensure_user_site_on_path  # type: ignore
    except ImportError:
        return
    try:
        ensure_user_site_on_path()
    except Exception as e:
        logger.warning(f"the D: site was not put on the path again: {type(e).__name__}: {e}")


def setup_error(tool_name: str, error) -> str:
    """A setup that broke on an error of its own (not a step's failure), as
    what is answered: the error's type and its text held to _setup_reason's
    rule (secrets replaced, paths cut to the file name, 300 characters at
    most), and what to do.  The error's text used to be answered whole:
    measured in review, 2,138 characters of it reached the agent's crawl
    (review of 42caf1a6f)."""
    text = ' '.join(f'{type(error).__name__}: {error}'.split())     # its first words lead
    reason = _setup_reason(text) or type(error).__name__
    return (f'setting {tool_name} up failed: {reason}. The setup stopped on an error '
            f'of its own. Set {tool_name} up again; if it stops the same way, the whole '
            f'error is in this computer\'s log.')


def _pip_install(tool_name: str, package: str, site) -> bool:
    """pip install ``package``: in a frozen host with its runner (_run_pip,
    python-embed, the HARTOS pins), into ``site`` when one is given; else
    integrations.coding_agent.installer.pip_install.  True, or
    PipSetupFailed with pip's reason: it reached only the log, and the
    caller was answered a bare "setting <tool> up failed" (review of
    69178218d)."""
    if getattr(sys, 'frozen', False):
        from tts.package_installer import _run_pip  # type: ignore
        args = ['install', package] + (['--target', site] if site else [])
        ok, msg = _run_pip(args, timeout=1800, stall_timeout=600)
        if not ok:
            logger.warning(f"{tool_name} setup: pip failed: {str(msg)[-500:]}")
            raise _pip_failed(tool_name, f'pip could not install {package}', msg)
        return True
    from integrations.coding_agent.installer import pip_install
    result = pip_install(package)
    if not result.get('success'):
        logger.warning(f"{tool_name} setup: pip failed: {result.get('error')}")
        raise _pip_failed(tool_name, f'pip could not install {package}', result.get('error'))
    return True


def _pip_prepare(tool_name: str, module_args, env_name, folder) -> bool:
    """A pip row's step after the package: ``python -m <module_args>`` with
    the host's python (python-embed in a frozen host), ``env_name`` naming
    ``folder`` when one is given (Playwright's Chromium into its browsers
    folder).  True, or PipSetupFailed with the step's reason."""
    python = sys.executable
    if getattr(sys, 'frozen', False):
        from tts.package_installer import get_embed_python  # type: ignore
        python = get_embed_python()
    env = os.environ.copy()
    if folder and env_name:
        env[env_name] = folder
    result = run_bounded([python, '-m'] + list(module_args), timeout=1800, env=env)
    if result.returncode != 0:
        logger.warning(f"{tool_name} setup: {' '.join(module_args)} failed "
                       f"(timed out: {result.timed_out}): {result.stderr[-500:]}")
        raise _pip_failed(
            tool_name,
            f"'{' '.join(module_args)}' "
            + ('ran past its 30 minute limit' if result.timed_out else 'failed'),
            result.stderr)
    return True


#: One pip setup per tool at a time: two pip installs into one site folder,
#: or two browser downloads into one browsers folder, write over each other.
#: The second caller waits, then finds the tool ready (model_storage's
#: _NPM_LOCKS, for a pip row).
_PIP_LOCKS: Dict[str, Lock] = {}
_PIP_LOCKS_GUARD = Lock()


def _pip_lock(tool_name: str) -> Lock:
    with _PIP_LOCKS_GUARD:
        return _PIP_LOCKS.setdefault(tool_name, Lock())


#: A git row's prepare step may build a venv with CUDA torch and fetch weights.
GIT_PREPARE_TIMEOUT_S = 2 * 3600


def _git_prepare(tool_name: str, script: str, model_dir) -> Optional[str]:
    """Run a git row's ``git_prepare`` script on its checkout: ``python
    <script> <model_dir>``, with the interpreter that creates venvs
    (core.venv_paths.venv_creator_python: python-embed in a frozen build).
    One at a time per tool (the pip rows' _pip_lock): two setups at once --
    a video turn's and the model page's -- would build one venv and write one
    download twice.  None when it ended well, else the reason, for whoever
    asked (_setup_reason: secrets and paths cut)."""
    try:
        from core.venv_paths import venv_creator_python
        python = venv_creator_python()
    except Exception:
        python = None
    if not python and not getattr(sys, 'frozen', False):
        python = sys.executable  # a source run: this interpreter
    if not python:  # a frozen build's sys.executable is the app, not Python
        return f'setting {tool_name} up failed: no Python here to prepare it with'
    if not getattr(sys, 'frozen', False):
        # A source run shares the tool folder with the installed app on a dev box, and the step
        # moves a venv this interpreter did not build aside: the app's own.  Say why and stop,
        # the rule Nunba's tts/backend_venv.py keeps (review rv_demo3 of b3e398c77).
        tool_venv = os.path.join(str(model_dir), '.venv')
        if os.path.isdir(tool_venv):
            from core.venv_paths import venv_mismatch_at
            foreign = venv_mismatch_at(tool_venv, f"{tool_name}'s venv")
            if foreign:
                # The way out is named, as Nunba's rule names its own: a source run (a dev box,
                # or a non-frozen server image) gives itself its own model folder.
                return _setup_reason(
                    f'{foreign}.  A source run does not replace a venv it did not build; set '
                    f'HEVOLVE_MODEL_DIR to give this run its own model folder', limit=None)
    with _pip_lock(tool_name):
        logger.info(f"{tool_name} setup: preparing {model_dir}")
        try:
            result = run_bounded([python, script, str(model_dir)], timeout=GIT_PREPARE_TIMEOUT_S)
        except OSError as e:
            logger.warning(f"{tool_name} setup could not start: {e}")
            return f'setting {tool_name} up failed: {_setup_reason(str(e)) or "see the log"}'
    for line in (result.stdout or '').splitlines()[-20:]:
        logger.info(f"{tool_name} setup: {line}")
    if result.returncode == 0:
        return None
    if result.timed_out:
        return (f'setting {tool_name} up ran past its '
                f'{GIT_PREPARE_TIMEOUT_S // 3600} hour limit')
    logger.warning(f"{tool_name} setup failed: {(result.stderr or '')[-500:]}")
    return f'setting {tool_name} up failed: {_setup_reason(result.stdout) or "see the log"}'


def install_pip_tool(tool_name: str, config: Dict) -> bool:
    """A pip row's whole setup; True when every step ended well, and
    PipSetupFailed with the reason when a step failed.  One runs
    at a time per tool: setup_tool is reached from the crawl's background
    setup (setup_tool_async) and from POST /api/tools/<name>/setup, and with
    no lock here the two ran pip twice and then Playwright twice at once,
    into the same D: folders (review of f9b6424e4, measured).  The caller
    that waited finds the tool ready (the row's ``pip_ready``) and installs
    nothing."""
    with _pip_lock(tool_name):
        return _install_pip_tool_locked(tool_name, config)


def _install_pip_tool_locked(tool_name: str, config: Dict) -> bool:
    """install_pip_tool's steps, under its per-tool lock.  A package that
    already imports (an earlier setup's pip step) is not installed again:
    only its prepare step is missing, and a second copy on another drive
    would be shadowed by the first anyway.

    Nor is a package that is in the setup's folder and does not import, and
    a pip that leaves the package unable to import is a failed setup.  Live
    28-29 Nov 2026: crawl4ai 0.9.6 sat in D:\\.nunba\\site-packages and
    never imported in the app; each setup said done, so every start of the
    app ran pip --target into the D: site again, dependencies and all, and
    put back the huggingface_hub that broke the bundled voices."""
    import importlib
    importlib.invalidate_caches()   # what another setup just installed is seen
    ready = config.get('pip_ready')
    if ready and ready():
        logger.info(f"{tool_name} setup: already set up, nothing to install")
        return True
    package = config['pip_package']
    module_args = config.get('pip_prepare')
    env_name, folder = config.get('pip_prepare_dir') or (None, None)
    site, prepare_dir = _pip_setup_target(folder)
    if site:
        # The host put this site on sys.path at the app's start, and only
        # if it existed then; read it again before anything in it is judged
        # (review of d004480ca: a whole crawl4ai in a site the run had not
        # read was answered "does not import" at every start).
        _read_the_site_again()
        importlib.invalidate_caches()
        if ready and ready():
            logger.info(f"{tool_name} setup: set up once its folder is read, nothing to install")
            return True
    why = _pip_import_error(package)
    if not why:
        logger.info(f"{tool_name} setup: package present, running its prepare step only")
        return _pip_prepare(tool_name, module_args, env_name, prepare_dir) if module_args else True
    target = _pip_target_folder(site)
    installed = _pip_installed_version(package, target)
    if installed:
        logger.warning(f"{tool_name} setup: {package} {installed} is in {target} and does not "
                       f"import ({why}); not installing it again")
        raise _not_importable(f'{package} {installed} is installed but does not import', why)
    logger.info(f"{tool_name} setup: installing into {site or 'the user site'}")
    if not _pip_install(tool_name, package, site):
        return False
    importlib.invalidate_caches()
    why = _pip_import_error(package)
    if why:
        logger.warning(f"{tool_name} setup: pip installed {package} but it does not import: {why}")
        raise _not_importable(f'pip installed {package} but it does not import', why)
    return _pip_prepare(tool_name, module_args, env_name, prepare_dir) if module_args else True


# Tool configuration: name → {repo_url, server_script, hf_repo_id, is_inprocess, catalog_id}
# catalog_id links RTM tools to ModelCatalog entries so the orchestrator stays in sync.
# None = no catalog entry (tool is a wrapper or resolved dynamically).
# An npm row (download_type 'npm') names npm_project (the project folder HARTOS
# ships as source), optionally npm_prepare (a script in it run with Node after
# npm install) and on_demand: True (no server; see the module note).
TOOL_CONFIGS = {
    # Video generation
    'wan2gp': {
        'repo_url': 'https://github.com/deepbeepmeep/Wan2GP',
        'server_script': os.path.join(SERVERS_DIR, 'wan2gp_server.py'),
        'download_type': 'git',
        'catalog_id': 'video_gen-wan2gp',
    },
    'ltx2': {
        # MEASURED 2026-09-21: this pointed at servers/ltx2_server.py,
        # which has never existed — `ls integrations/service_tools/servers/`
        # holds only __init__, tts_audio_suite_server and wan2gp_server, and
        # the latter two name "ltx2_server.py" in their own "Pattern from:"
        # docstrings, so the file was referenced but never written.  Every
        # setup_tool('ltx2') therefore died at _start_sidecar's
        # `os.path.exists(script)` check with "Server script not found",
        # for both CREATE and REUSE, on every machine.
        #
        # The working LTX-Video server is integrations/vision/ltx2_server.py
        # (diffusers LTXPipeline, CPU offload, VAE tiling/slicing).  Pointing
        # at it keeps ONE video server; writing a second under servers/ would
        # be the parallel path this repo treats as a defect.
        'server_script': os.path.join(VISION_DIR, 'ltx2_server.py'),
        'hf_repo_id': 'Lightricks/LTX-Video',
        'download_type': 'hf',
        # Lightricks/LTX-Video is a 254 GB repo: every release checkpoint
        # (2b 0.9/0.9.1/0.9.5/0.9.6/0.9.8, 13b 0.9.7/0.9.8 dev+distilled+fp8,
        # upscalers) alongside the diffusers-format pipeline.  snapshot_download
        # with no allow_patterns pulls ALL of it, and the default base_dir is
        # under the home drive — 23 GB free on this box the day this was
        # measured.  The diffusers subset LTXPipeline actually loads is
        # 28.42 GB: text_encoder 19.05 + transformer 7.69 + vae 1.68.
        'hf_allow_patterns': [
            'model_index.json', 'scheduler/*', 'text_encoder/*',
            'tokenizer/*', 'transformer/*', 'vae/*',
        ],
        'catalog_id': 'video_gen-ltx2',
    },
    # Talking avatar: an agent's portrait speaking its TTS reply as a live
    # stream (AvatarForcing, KAIST, CVPR 2026), about 1 GB of VRAM.  The
    # engine ships here (servers/avatarforcing/: lowvram/, stream_server.py);
    # the model folder is the upstream checkout (model code, configs), made
    # ready by git_prepare: its own venv with CUDA torch (_resolve_python_for
    # launches with it) and the checkpoints, ~0.8 GB + ~0.4 GB wav2vec2.
    # Set up on the first video turn of an agent with a face
    # (avatarforcing_tool.live_session).
    'avatarforcing': {
        'repo_url': 'https://github.com/TaekyungKi/AvatarForcing',
        'server_script': os.path.join(SERVERS_DIR, 'avatarforcing_server.py'),
        'download_type': 'git',
        'git_prepare': os.path.join(SERVERS_DIR, 'avatarforcing', 'setup_model.py'),
        'catalog_id': 'video_gen-avatarforcing',
        # A face is watched live: its start mode is vram_manager's measured pick for a live
        # session (MODE_LADDER: gpu, then an offload mode only if measured real time here).
        'offload_need': 'live',
    },
    # Music / singing
    'acestep': {
        'repo_url': 'https://github.com/ace-step/ACE-Step-1.5',
        'server_script': os.path.join(SERVERS_DIR, 'acestep_server.py'),
        'download_type': 'git',
        'catalog_id': 'audio_gen-acestep',
        # Its own Python, built by this setup step and no one else (owner 12-04: "All Venv ,model
        # inference setup can only ever be auto setup via nunba"): upstream's own pip install into
        # <checkout>/.venv with the app's venv creator, refused when a drive is short; a .venv any
        # other Python built is never launched (_resolve_python_for).
        'git_prepare': os.path.join(SERVERS_DIR, 'acestep_setup', 'setup_model.py'),
    },
    'diffrhythm': {
        # MEASURED 2026-09-21: 'DiffRhythm/diffrhythm-v1' does not exist —
        # the HF API answers 401 for it, which is why download_hf_model
        # failed and left an EMPTY ~/.hevolve/models/diffrhythm behind
        # (the leftover model_storage.is_downloaded's docstring records).
        # 'ASLP-lab/DiffRhythm-base' is the real upstream repo (7 files,
        # 2.22 GB, cfm_model.pt) and resolves 200.
        'hf_repo_id': 'ASLP-lab/DiffRhythm-base',
        'download_type': 'hf',
        'catalog_id': 'audio_gen-diffrhythm',
    },
    # TTS audio suite (multiple engines)
    'tts_audio_suite': {
        'repo_url': 'https://github.com/diodiogod/TTS-Audio-Suite',
        'server_script': os.path.join(SERVERS_DIR, 'tts_audio_suite_server.py'),
        'download_type': 'git',
        'catalog_id': None,
        # No catalog row, so the tool says what kind of model it runs
        # (model_lifecycle._tool_model_type; a row's type wins when present).
        'model_type': 'tts',
    },
    # STT
    'whisper': {
        'hf_repo_id': 'openai/whisper-base',
        'download_type': 'hf',
        'is_inprocess': True,
        'catalog_id': None,
        'model_type': 'stt',
    },
    # Vision
    'minicpm': {
        # MiniCPM-V-2, NOT V-2_6.  integrations/vision/minicpm_installer.py
        # (DEFAULT_MODEL_ID) and the catalog entry 'vlm-minicpm-v2' both name
        # V-2, and minicpm_server._process_image_sync calls the V-2 signature
        # `model.chat(image=..., msgs=..., context=..., tokenizer=...)`; V-2_6
        # takes the image inside msgs[].content instead.  This row said V-2_6,
        # so a node with nothing on disk would have downloaded an 8B model the
        # sidecar cannot drive.  It was never caught because
        # ModelStorageManager.is_downloaded() answers from the DIRECTORY, so
        # every box that already had V-2 skipped the download and the mismatch
        # stayed invisible.
        'hf_repo_id': 'openbmb/MiniCPM-V-2',
        'download_type': 'hf',
        # The sidecar has existed since the beginning (integrations/vision/
        # minicpm_server.py, also the ExecStart of nixos/modules/hart-vision.nix);
        # this row just never pointed at it, so start_tool('minicpm') died on
        # "Server script not found: None" and the RTM half was never exercised.
        'server_script': os.path.join(VISION_DIR, 'minicpm_server.py'),
        'catalog_id': 'vlm-minicpm-v2',
    },
    # Reel Studio's animated overlays (amendment A14): Remotion renders our
    # templates (integrations/reel_studio/motion).  Its npm packages (the
    # versions package.json and package-lock.json pin) and the headless
    # browser its prepare.js downloads are set up here at runtime, never
    # packaged (A16).  OFF until the owner confirms which Remotion license
    # applies (NOTICE); then each node's owner is asked on the consent card.
    'reel_motion': {
        'download_type': 'npm',
        'npm_project': REEL_MOTION_PROJECT,
        'npm_prepare': 'prepare.js',
        # The npm packages are 184 MB unpacked for win32-x64 (measured
        # 2026-10-15 from the registry sizes of the 186 of the lock's 226
        # packages that install on win32-x64 -- the other 40 are builds for
        # other platforms -- six with no size recorded); the browser's size
        # is not measured here.  1 GiB leaves room for both.
        'npm_min_free_bytes': 1 << 30,
        'on_demand': True,
        'enabled_by': 'HEVOLVE_REEL_MOTION',
        'consent': 'reel:motion',
        # The card is read by this computer's owner, who is usually the
        # person making the reels: the words do not talk about "her".
        'consent_reason': (
            "Animated overlays for reels made on this computer (a moving title, a logo "
            "sting, a booking card at the end, a before-and-after wipe) need Remotion: "
            "its packages and a headless browser, a few hundred MB, downloaded once into "
            "the models folder. Set it up?"),
        'catalog_id': None,
    },
    # The page reader's browser (integrations.web_crawler): crawl4ai and
    # Playwright's Chromium, set up when a crawl finds them missing and the
    # owner says yes on the card.  Owner, 2026-11-16: "Always D: when
    # possible" (the site and the browsers folder beside it).
    'crawl4ai': {
        'download_type': 'pip',
        'pip_package': 'crawl4ai',
        'pip_prepare': ['playwright', 'install', 'chromium'],
        'pip_prepare_dir': ('PLAYWRIGHT_BROWSERS_PATH', 'ms-playwright'),
        'pip_ready': _crawl4ai_ready,
        'on_demand': True,
        'consent': 'crawl:crawl4ai',
        'consent_reason': (
            "Reading web pages fully, including pages that build themselves with "
            "JavaScript, needs crawl4ai and a headless Chromium browser, and they are "
            "not installed on this computer. Set them up? They download and install "
            "here (a few hundred MB); until then pages are read without JavaScript."),
        'catalog_id': None,
    },
}


class RuntimeToolManager:
    """Central orchestrator for runtime media tool lifecycle."""

    def __init__(self, storage: ModelStorageManager = None,
                 vram: VRAMManager = None):
        self.storage = storage or model_storage
        self.vram = vram or vram_manager
        self._processes: Dict[str, subprocess.Popen] = {}
        self._ports: Dict[str, int] = {}
        self._lock = Lock()
        # setup_tool_async: the one setup in flight per tool.
        self._setups: Dict[str, Future] = {}
        # Lifecycle hooks — ModelLifecycleManager subscribes to these
        self._lifecycle_hooks = {
            'on_tool_started': [],
            'on_tool_stopped': [],
        }

    def register_lifecycle_hook(self, event: str, callback) -> None:
        """Register a lifecycle event callback. Non-breaking addition."""
        if event in self._lifecycle_hooks:
            self._lifecycle_hooks[event].append(callback)

    def _notify_hooks(self, event: str, tool_name: str, **kwargs) -> None:
        """Fire all registered hooks for an event."""
        for cb in self._lifecycle_hooks.get(event, []):
            try:
                cb(tool_name, **kwargs)
            except Exception as e:
                logger.debug(f"Lifecycle hook error ({event}, {tool_name}): {e}")

    # ── Tool lifecycle ───────────────────────────────────────────

    def setup_tool(self, tool_name: str) -> Dict:
        """Download + start + register a tool. Idempotent.

        Returns status dict with keys: downloaded, running, port, offload_mode.
        """
        config = TOOL_CONFIGS.get(tool_name)
        if not config:
            return {'error': f'Unknown tool: {tool_name}'}

        result = {'tool': tool_name}

        # Step 0: a row that is switched off, or needs the owner's yes, sets
        # nothing up without it -- whoever asks (see the module note).
        if not self.tool_enabled(tool_name):
            return dict(result, disabled=True,
                        error=f"{tool_name} is switched off on this node "
                              f"({config['enabled_by']} is not set)")
        answer = self.ask_tool_consent(tool_name)
        if answer != 'granted':
            return dict(result, consent=answer,
                        error=f"setting {tool_name} up needs the owner's yes on the consent "
                              f"card ({answer})")

        # Step 1: Download if needed.
        #
        # The hf branch deliberately does NOT pre-check is_downloaded():
        # "are there files" is not "is the fetch complete", and gating on
        # one surviving file is what made a pruned or interrupted download
        # permanent (MEASURED 2026-09-21: ltx2's manifest recorded 28.4 GB
        # while 1.3 GB remained after a disk-full sweep, and setup_tool
        # skipped the fetch every time).  download_hf_model owns that
        # decision now — it gates on a receipt carrying both the byte
        # count and the allow_patterns the fetch ran under, and
        # snapshot_download skips whatever is already intact, so calling
        # it when complete costs one metadata request.
        dl_type = config.get('download_type', 'git')
        if dl_type == 'hf':
            hf_kwargs = {}
            if config.get('hf_allow_patterns'):
                hf_kwargs['allow_patterns'] = config['hf_allow_patterns']
            path = self.storage.download_hf_model(
                tool_name, config['hf_repo_id'], **hf_kwargs)
        elif dl_type == 'git':
            path = (self.storage.get_tool_dir(tool_name)
                    if self.storage.is_downloaded(tool_name)
                    else self.storage.clone_repo(tool_name, config['repo_url']))
            if path is not None and config.get('git_prepare'):
                # A checkout that needs more than its code to run (its own
                # venv, weights): the row's prepare script, the git row's
                # counterpart of a pip row's pip_prepare.  Idempotent; a ready
                # folder answers at once.
                error = _git_prepare(tool_name, config['git_prepare'], path)
                if error:
                    return dict(result, error=error)
        elif dl_type == 'npm':
            # Idempotent and one-at-a-time (install_npm_project): a set-up
            # project returns at once; the reason a setup failed is kept
            # for the caller, who tells the person.  Nothing raises out of
            # here (amendment A24b ii): the installer turns an OSError into
            # NpmSetupFailed, and anything else (a bug) is logged with its
            # traceback and answered like a failed setup, so neither POST
            # /api/tools/<name>/setup nor a background setup's waiter gets an
            # exception in place of the reason.
            try:
                path = self.storage.install_npm_project(
                    tool_name, config['npm_project'], prepare=config.get('npm_prepare'),
                    min_free_bytes=int(config.get('npm_min_free_bytes') or 0))
            except NpmSetupFailed as e:
                logger.warning(f"Setup of {tool_name} failed: {e}")
                return dict(result, error=str(e))
            except Exception as e:
                logger.error(f"Setup of {tool_name} raised {type(e).__name__}: {e}",
                             exc_info=True)
                return dict(result, error=f'setting {tool_name} up failed: {e}')
        elif dl_type == 'pip':
            # Nothing raises out of here, as for npm: a step that raised (a
            # bug, a host module missing) is logged and answered like a
            # failed setup.
            try:
                path = install_pip_tool(tool_name, config) or None
            except PipSetupFailed as e:
                # Logged where it failed; the caller gets the reason, as an
                # npm setup's caller does.
                return dict(result, error=f'setting {tool_name} up failed: {e}')
            except Exception as e:
                logger.warning(f"{tool_name} setup failed: {type(e).__name__}: {e}")
                return dict(result, error=setup_error(tool_name, e))
            if path is None:
                return dict(result, error=f'setting {tool_name} up failed')
        else:
            return {'error': f'Unknown download_type: {dl_type}'}

        if path is None:
            return {'error': f'Download failed for {tool_name}'}

        result['downloaded'] = True

        if config.get('on_demand'):
            # No server and no GPU: set up is ready, the task runs it.
            result['ready'] = True
            self.save_state()
            return result

        # Step 2: Check VRAM and decide offload mode (a row naming an offload_need gets the
        # measured pick for it; every other row the same answer as before)
        offload = self.vram.suggest_offload_mode(tool_name, need=config.get('offload_need'))
        result['offload_mode'] = offload

        # Step 3: Start server (or load in-process)
        if config.get('is_inprocess'):
            start_result = self._start_inprocess(tool_name, config)
        else:
            start_result = self._start_sidecar(tool_name, config, offload)

        result.update(start_result)

        # Step 4: Save state
        self.save_state()

        return result

    def setup_tool_async(self, tool_name: str) -> Future:
        """setup_tool(tool_name) on a thread of its own; the Future gets its
        result dict (or the exception a bug raised).  While one is running
        for this tool, asking again returns that same Future, so a caller
        waits for it as long as it can afford (``result(timeout=...)``) and
        leaves it running; the next ask after it finished starts a new one
        (setup_tool is idempotent, so a set-up tool answers at once).  A name
        that is no tool is answered at once, with no thread and nothing
        kept: POST /api/tools/<name>/setup comes here with any name, and each
        one left an entry behind for good (review of 69178218d)."""
        if tool_name not in TOOL_CONFIGS:
            unknown: Future = Future()
            unknown.set_result(self.setup_tool(tool_name))
            return unknown
        with self._lock:
            running = self._setups.get(tool_name)
            if running is not None and not running.done():
                return running
            future: Future = Future()
            self._setups[tool_name] = future

        def run():
            try:
                future.set_result(self.setup_tool(tool_name))
            except BaseException as e:      # handed to whoever waits
                logger.error(f"Setup of {tool_name} raised: {e}", exc_info=True)
                future.set_exception(e)
        Thread(target=run, name=f"{tool_name}-setup", daemon=True).start()
        return future

    def tool_enabled(self, tool_name: str) -> bool:
        """Is the row switched on?  A row naming an ``enabled_by`` env flag
        is on only when that flag is set (core.config_cache.env_flag,
        default off); any other known row is on."""
        config = TOOL_CONFIGS.get(tool_name)
        if not config:
            return False
        flag = config.get('enabled_by')
        if not flag:
            return True
        from core.config_cache import env_flag
        return env_flag(flag, False)

    def ask_tool_consent(self, tool_name: str) -> str:
        """The owner's answer to setting this row up: 'granted' for a row
        that names no ``consent``; else capability_setup.ask_owner_for_setup
        (the one consent card, filed once with the row's consent_reason):
        'granted', 'asked', 'declined' or 'unavailable'."""
        config = TOOL_CONFIGS.get(tool_name) or {}
        capability = config.get('consent')
        if not capability:
            return 'granted'
        from integrations.agent_engine.capability_setup import ask_owner_for_setup
        from .model_catalog import setup_plan
        return ask_owner_for_setup(
            capability, reason=config.get('consent_reason') or f'Set {tool_name} up here?',
            items=setup_plan(tool_name))

    def start_tool(self, tool_name: str) -> Dict:
        """Start a tool that's already downloaded."""
        config = TOOL_CONFIGS.get(tool_name)
        if config and config.get('on_demand'):
            # Nothing to start: set up means ready.
            if self.tool_ready(tool_name):
                return {'tool': tool_name, 'ready': True}
            if not self.tool_enabled(tool_name):
                return {'tool': tool_name, 'disabled': True,
                        'error': f'{tool_name} is switched off on this node'}
            return {'error': f'{tool_name} is not set up. Use setup_tool() first.'}

        if not self.storage.is_downloaded(tool_name):
            return {'error': f'{tool_name} not downloaded. Use setup_tool() first.'}

        if not config:
            return {'error': f'Unknown tool: {tool_name}'}

        offload = self.vram.suggest_offload_mode(tool_name, need=config.get('offload_need'))

        if config.get('is_inprocess'):
            result = self._start_inprocess(tool_name, config)
        else:
            result = self._start_sidecar(tool_name, config, offload)

        self.save_state()
        return result

    def stop_tool(self, tool_name: str) -> Dict:
        """Stop a tool's server and free VRAM."""
        config = TOOL_CONFIGS.get(tool_name)
        if config and config.get('is_inprocess'):
            result = self._stop_inprocess(tool_name)
            self._unsync_catalog(tool_name)
            self._notify_hooks('on_tool_stopped', tool_name)
            return result

        self._kill_server(tool_name)
        self.vram.release(tool_name)
        self._unsync_catalog(tool_name)
        self._notify_hooks('on_tool_stopped', tool_name)
        self.save_state()
        return {'tool': tool_name, 'status': 'stopped'}

    def unload_tool(self, tool_name: str) -> Dict:
        """Stop + deregister a tool."""
        self.stop_tool(tool_name)  # stop_tool already fires on_tool_stopped
        service_tool_registry.unregister_tool(tool_name)
        self.save_state()
        return {'tool': tool_name, 'status': 'unloaded'}

    def get_tool_port(self, tool_name: str) -> Optional[int]:
        """The port a RUNNING sidecar of `tool_name` is listening on, else None.

        `_ports` is the only place the OS-assigned port of a sidecar exists —
        RTM spawns the process, reads `PORT=` off its stdout and keeps it here.
        Any client that wants to talk to that sidecar has to ask, otherwise it
        guesses a fixed port and talks to nobody (which is exactly what
        MiniCPMBackend did: port_registry's 'vision' = 9891 while the sidecar
        was on a random high port).  Returns None when the process is not
        alive so a caller can fall back instead of posting into a dead port.
        """
        if not self._is_server_alive(tool_name):
            return None
        return self._ports.get(tool_name)

    def get_tool_status(self, tool_name: str) -> Dict:
        """Get full status for a single tool."""
        config = TOOL_CONFIGS.get(tool_name)
        if not config:
            return {'error': f'Unknown tool: {tool_name}'}

        is_running = self._is_server_alive(tool_name)
        status = {
            'tool': tool_name,
            'downloaded': self._is_downloaded(tool_name),
            'running': is_running,
            'port': self._ports.get(tool_name),
            'is_inprocess': config.get('is_inprocess', False),
        }
        if config.get('on_demand'):
            # No server and no GPU to report: whether it is on and set up is
            # the answer.
            status.update(on_demand=True, enabled=self.tool_enabled(tool_name),
                          ready=self.tool_ready(tool_name))
            return status
        status.update(vram_allocated_gb=self.vram.get_allocations().get(tool_name, 0),
                      offload_mode=self.vram.suggest_offload_mode(tool_name))
        return status

    def _is_downloaded(self, tool_name: str) -> bool:
        """Is the tool's download on this computer, for its status: a pip
        row puts nothing in the models folder, so its answer is its own
        ``pip_ready`` check, what setup_tool's ``downloaded: True`` stood
        for (GET /api/tools/status said ``"downloaded": false`` for
        crawl4ai right after a good setup, review of f9b6424e4); any other
        row's is the models folder's (model_storage.is_downloaded)."""
        config = TOOL_CONFIGS.get(tool_name) or {}
        if config.get('download_type') == 'pip':
            try:
                return bool(config['pip_ready']())
            except Exception as e:
                logger.debug(f"{tool_name}: its ready check failed: {e}")
                return False
        return self.storage.is_downloaded(tool_name)

    def tool_ready(self, tool_name: str) -> bool:
        """Is ``tool_name`` usable now: switched on (tool_enabled) and, for an
        on-demand tool, completely set up (its npm project:
        model_storage.npm_install_is_complete), for any other tool serving
        (_is_server_alive).  ``on_demand`` is the one flag that says which,
        here as in setup_tool, start_tool, get_tool_status and
        setup_available_tools (amendment A24b iii); an on-demand row is an
        npm project (download_type 'npm', npm_project) or a pip row
        (download_type 'pip', which names its own ``pip_ready`` check)."""
        config = TOOL_CONFIGS.get(tool_name)
        if not config or not self.tool_enabled(tool_name):
            return False
        if config.get('on_demand'):
            if config.get('download_type') == 'pip':
                return bool(config['pip_ready']())
            return self.storage.npm_install_is_complete(tool_name, config['npm_project'])
        return self._is_server_alive(tool_name)

    # ── Bulk operations ──────────────────────────────────────────

    def setup_available_tools(self) -> Dict:
        """Setup all tools that can fit in available VRAM."""
        results = {}
        for name, config in TOOL_CONFIGS.items():
            if config.get('on_demand'):
                # Set up only when a task asks, after the owner's consent.
                results[name] = {'skipped': 'set up on demand only'}
                continue
            if self.vram.can_fit(name):
                results[name] = self.setup_tool(name)
            else:
                results[name] = {'skipped': 'insufficient VRAM'}
        return results

    def get_all_status(self) -> Dict:
        """Dashboard view of all tools."""
        status = {}
        for name in TOOL_CONFIGS:
            status[name] = self.get_tool_status(name)
        status['vram'] = self.vram.get_status()
        status['storage'] = {
            'total_size_gb': round(self.storage.get_total_size() / 1e9, 2),
            'base_dir': str(self.storage.base_dir),
        }
        return status

    def stop_all(self) -> None:
        """Graceful shutdown of all running tools."""
        for name in list(self._processes.keys()):
            self.stop_tool(name)
        # Also stop in-process tools
        for name, config in TOOL_CONFIGS.items():
            if config.get('is_inprocess'):
                self._stop_inprocess(name)
        self.save_state()
        logger.info("All runtime tools stopped")

    # ── Catalog sync — single authority for model state ─────────
    # RTM is a process manager; the orchestrator's catalog is the
    # authority on "what is loaded." These methods bridge the gap.

    def _sync_catalog(self, tool_name: str, device: str = 'gpu',
                      catalog_id: str = None) -> None:
        """Notify orchestrator catalog that a model is now loaded."""
        cid = catalog_id or TOOL_CONFIGS.get(tool_name, {}).get('catalog_id')
        if not cid:
            return
        try:
            from .model_orchestrator import get_orchestrator
            orch = get_orchestrator()
            entry = orch._catalog.get(cid)
            if entry and not entry.loaded:
                orch._catalog.mark_loaded(cid, device=device)
                # Running means its download is here (notify_loaded's rule): a setup done
                # mid-session counts without a restart (#30).
                if not entry.downloaded:
                    orch._catalog.mark_downloaded(cid)
                orch._register_vram(entry, device)
                orch._register_lifecycle(entry)
                orch._register_service_tool(entry)
                logger.info(f"Catalog synced: {cid} loaded via RTM")
        except Exception as e:
            logger.debug(f"Catalog sync skipped for {tool_name}: {e}")

    def _unsync_catalog(self, tool_name: str) -> None:
        """Notify orchestrator catalog that a model was unloaded."""
        cid = TOOL_CONFIGS.get(tool_name, {}).get('catalog_id')
        if not cid:
            return
        try:
            from .model_orchestrator import get_orchestrator
            orch = get_orchestrator()
            entry = orch._catalog.get(cid)
            if entry and entry.loaded:
                orch._release_vram(entry)
                orch._deregister_service_tool(entry)
                orch._catalog.mark_unloaded(cid)
                logger.info(f"Catalog synced: {cid} unloaded via RTM")
        except Exception as e:
            logger.debug(f"Catalog unsync skipped for {tool_name}: {e}")

    # ── State persistence ────────────────────────────────────────

    def save_state(self) -> None:
        """Persist tool state to JSON.  Never raises: the file is a hint for
        the next start (load_state), and setup_tool ends with this, so a
        state folder that cannot be made fails no setup (amendment A24b ii;
        it used to be made outside the try)."""
        state = {
            'tools': {},
            'ports': dict(self._ports),
        }
        for name in TOOL_CONFIGS:
            state['tools'][name] = {
                'downloaded': self.storage.is_downloaded(name),
                'was_running': self._is_server_alive(name),
                'port': self._ports.get(name),
            }

        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(json.dumps(state, indent=2))
        except Exception as e:
            logger.warning(f"Failed to save tool state: {e}")

    def load_state(self) -> Dict:
        """Restore tool state from JSON. Re-starts previously running tools."""
        if not STATE_FILE.exists():
            logger.info("No tool state to restore")
            return {}

        try:
            state = json.loads(STATE_FILE.read_text())
        except Exception as e:
            logger.warning(f"Failed to load tool state: {e}")
            return {}

        restored = {}
        for name, info in state.get('tools', {}).items():
            if info.get('was_running') and info.get('downloaded'):
                logger.info(f"Restoring {name}...")
                result = self.start_tool(name)
                restored[name] = result

        logger.info(f"Restored {len(restored)} tools from state")
        return restored

    # ── Server process management ────────────────────────────────

    def _start_sidecar(self, tool_name: str, config: Dict,
                       offload_mode: str) -> Dict:
        """Launch a sidecar server subprocess with dynamic port."""
        if self._is_server_alive(tool_name):
            port = self._ports.get(tool_name)
            return {'running': True, 'port': port, 'message': 'already running'}

        script = config.get('server_script')
        if not script or not os.path.exists(script):
            return {'error': f'Server script not found: {script}'}

        # Fail-early VRAM check: if the tool would be FULLY resident on the
        # GPU and the budget won't fit, refuse to spawn the proc rather than
        # letting it OOM mid-load.
        #
        # Only 'gpu' is gated.  can_fit() tests free >= min_vram — the
        # full-residency floor (minicpm: 6.0 GB) — while
        # suggest_offload_mode() only returns 'cpu_offload' when free is
        # BELOW model_size (4.0) and at least half of it (2.0).  Gating
        # cpu_offload on the full-residency floor therefore rejected exactly
        # the band the advisor invented cpu_offload for: MEASURED on this box
        # 2026-09-21, free=2.97 GB gave suggest_offload_mode('minicpm') ==
        # 'cpu_offload' and can_fit('minicpm') == False, so the advisor's
        # middle mode could never start — 2.0 <= free < 6.0 was dead for
        # every tool in VRAM_BUDGETS.  A mode the advisor picked has already
        # been budget-checked at its own threshold; re-checking it against a
        # floor it is defined to be under is the wrong question.
        # A model with measured modes (MODE_LADDER: CUDA-only engines) is picked 'cpu_only' when
        # nothing it runs in fits now, and its server refuses that mode (avatarforcing_server exits
        # 3 before announcing a port), so refuse it here, before spawning (review rv_face4).
        if offload_mode == 'cpu_only' and tool_name in MODE_LADDER:
            free_gb = self.vram.get_free_vram()
            why = (f'no mode of {tool_name} can run on this machine right now: each needs CUDA, '
                   f'room on the GPU and the speed its use asks for (GPU free {free_gb:.1f} GB)')
            logger.info(f"Not starting {tool_name}: {why}")
            return {'error': why, 'oom': True}
        if offload_mode == 'gpu' and not self.vram.can_fit(tool_name):
            free_gb = self.vram.get_free_vram()
            logger.warning(
                f"Refusing to start {tool_name}: won't fit "
                f"(free={free_gb:.1f}GB, offload={offload_mode})"
            )
            return {
                'error': f'Insufficient VRAM for {tool_name} '
                         f'(free={free_gb:.1f}GB); try cpu_only',
                'oom': True,
            }

        # Set environment for the child process
        env = os.environ.copy()
        model_dir = str(self.storage.get_tool_dir(tool_name))
        env_key = f"{tool_name.upper()}_MODEL_DIR"
        env[env_key] = model_dir
        env[f"{tool_name.upper()}_OFFLOAD"] = offload_mode

        python_exe = self._resolve_python_for(tool_name)
        _tool_venv = os.path.normcase(os.path.abspath(
            str(self.storage.get_tool_dir(tool_name) / '.venv')))
        if os.path.normcase(os.path.abspath(python_exe)).startswith(
                _tool_venv + os.sep):
            # The tool's OWN venv is a different Python (ACE-Step: CPython
            # 3.11; the host is 3.12).  PYTHONPATH sits ahead of
            # site-packages, so handing it the host's path made the venv
            # import the host's compiled packages: live on build #2
            # (2026-11-25 05:44 IST) acestep_server died on "cannot import
            # name 'ArgsKwargs'" from D:\.nunba\site-packages\pydantic_core,
            # and singing never started.  The same venv with no PYTHONPATH
            # imports acestep.api_server cleanly.  So it gets none of the
            # host's path, and no app root either: acestep_server.py imports
            # nothing from the app, and the servers that do (core.*) run on
            # the host interpreter below.
            env.pop('PYTHONPATH', None)
            env.pop('PYTHONHOME', None)
        else:
            # Server scripts are launched BY PATH, not `-m`, so Python puts
            # the script's own directory on sys.path[0] and the app root is
            # absent — `from core.port_registry import ...` then raises
            # ModuleNotFoundError.  hart-vision.nix already works around this
            # per-unit ("PYTHONPATH = ${hartApp}"); do it once here so every
            # host-interpreter sidecar gets it.
            _app_root = os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))))
            _existing = env.get('PYTHONPATH', '')
            if _app_root not in _existing.split(os.pathsep):
                env['PYTHONPATH'] = (f"{_app_root}{os.pathsep}{_existing}"
                                     if _existing else _app_root)

        try:
            _popen_kwargs = dict(
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
            )
            if sys.platform == 'win32':
                _popen_kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
            proc = subprocess.Popen(
                [python_exe, script],
                **_popen_kwargs,
            )
            # Die with this process (core.child_lifecycle).
            from core.child_lifecycle import bind_to_parent
            bind_to_parent(proc)

            # Read PORT=NNNNN from stdout.
            # 30 s was too short to be a startup timeout: `import torch`
            # is the first act of every GPU sidecar here, and MEASURED
            # 2026-09-21 on a box running other agents' builds it had not
            # finished at the 30 s mark — the child was killed at 684 MB
            # RSS, mid-import, and reported as a startup failure.  The
            # value only bounds how long a genuinely dead server takes to
            # be declared dead (a server that crashes closes its stdout
            # and is detected at once, via proc.poll() on EOF), so a
            # larger one costs nothing and stops healthy tools being
            # reaped.  Sidecars should still announce before their heavy
            # imports, as integrations/vision/ltx2_server.py now does.
            port = self._read_port_from_stdout(proc, timeout=PORT_ANNOUNCE_TIMEOUT_S)
            if port is None:
                proc.kill()
                return {'error': f'Server did not report port within '
                                 f'{PORT_ANNOUNCE_TIMEOUT_S}s'}

            # Keep the pipes moving.  _read_port_from_stdout stops reading
            # the moment it sees PORT=, and before this nothing read either
            # pipe again — so a chatty sidecar filled the OS pipe buffer
            # (~4-8 KB on Windows) and BLOCKED on its next write, hanging
            # mid-generation with no error anywhere.  ACE-Step logs every
            # diffusion step through loguru, so it hits this within a
            # second.  The unused `Thread` import on line 19 is what the
            # original author left of this.
            self._drain_pipes(tool_name, proc)

            # A sidecar announces its port BEFORE its heavy imports (it has
            # to — `import torch` alone overran both the 30 s this waited
            # originally and the 180 s it waits now, MEASURED 2026-09-21 on
            # a loaded box).  So the PORT= line is a reservation, not a
            # service: for as long as the import takes, nothing is
            # listening.  Registering in that window is how the registry
            # ended up logging "ltx2 [unhealthy (registered anyway)]" — and
            # the first agent call would have taken a ConnectionRefused on
            # a tool the manager had just reported as running.  Wait for
            # the socket to accept before anyone is told the port.
            listening = self._wait_for_listen(tool_name, port, proc)
            # A child that EXITED is dead, whatever it announced: never
            # register, book or report it as running.  This call used to
            # discard the answer (review finding on 38ddbd82e), so a sidecar
            # that crashed after PORT= came back {'running': True} with a
            # dead URL in the registry.  A child still ALIVE after the
            # timeout keeps the documented behaviour (register anyway,
            # health check reports it unhealthy): a slow `import torch`
            # must not get a healthy sidecar reaped.
            if not listening and proc.poll() is not None:
                return {'error': f'{tool_name} exited (rc={proc.returncode}) '
                                 f'before listening on port {port}'}

            with self._lock:
                self._processes[tool_name] = proc
                self._ports[tool_name] = port

            # Book VRAM.  Only the 'gpu' mode was gated by can_fit() above,
            # so only there does a refusal mean something went wrong — the
            # proc grabbed VRAM concurrently.  Under cpu_offload / cpu_only
            # a refusal is the EXPECTED answer (the tool is not resident on
            # the GPU, and can_fit is False by definition of those modes);
            # saying "can_fit passed pre-spawn" there asserted something
            # untrue, which is worse than saying nothing.
            if not self.vram.allocate(tool_name):
                if offload_mode == 'gpu':
                    logger.warning(
                        f"VRAM.allocate({tool_name}) returned False even "
                        f"though can_fit passed pre-spawn — concurrent race"
                    )
                else:
                    logger.info(
                        f"{tool_name} booked no VRAM (offload={offload_mode}) "
                        f"— it is not GPU-resident"
                    )

            # Register with service_tool_registry
            self._register_tool_at_port(tool_name, port)

            logger.info(f"Started {tool_name} on port {port} (PID {proc.pid})")
            self._sync_catalog(tool_name, device='gpu')
            self._notify_hooks('on_tool_started', tool_name,
                               device='gpu', offload_mode=offload_mode)
            return {'running': True, 'port': port, 'pid': proc.pid}

        except Exception as e:
            logger.error(f"Failed to start {tool_name}: {e}")
            return {'error': str(e)}

    def _drain_pipes(self, tool_name: str, proc: subprocess.Popen) -> None:
        """Continuously forward a sidecar's stdout/stderr into the log.

        Daemon threads, so they never hold up interpreter exit.  Without
        this the child deadlocks once its pipe buffer fills (see caller).
        """
        def _pump(stream, level):
            try:
                for line in iter(stream.readline, ''):
                    line = line.rstrip()
                    if line:
                        logger.log(level, f"[{tool_name}] {line}")
            except Exception as e:
                logger.debug(f"[{tool_name}] pipe drain ended: {e}")
            finally:
                try:
                    stream.close()
                except Exception:
                    logger.debug(f"[{tool_name}] pipe close failed",
                                 exc_info=True)

        for stream, level in ((proc.stdout, logging.INFO),
                              (proc.stderr, logging.WARNING)):
            if stream is not None:
                Thread(target=_pump, args=(stream, level),
                       name=f"{tool_name}-pipe", daemon=True).start()

    def _resolve_python_for(self, tool_name: str) -> str:
        """Pick the interpreter that launches this tool's sidecar.

        Order: the tool's OWN venv, then the frozen build's bundled
        python-embed, then this process's interpreter.

        A tool venv exists because some sidecars pin a dependency set the
        host cannot share.  ACE-Step 1.5 requires torch==2.7.1+cu128 while
        this repo runs torch 2.3.0+cpu — installing its tree into the host
        venv would swap torch under every other GPU consumer on the box.
        TOOL_CONFIGS['acestep'] used to carry
        ``['uv', 'run', 'acestep-api', '--port', '8001']`` to express that
        isolation, but NOTHING read that key (grep: one hit, its own
        definition) and `uv` is not installed here, so the tool could never
        start.  Honouring a per-tool venv keeps the ONE launcher and drops
        the dead config, rather than adding a second spawn path.
        """
        tool_venv = self.storage.get_tool_dir(tool_name) / '.venv'
        candidate = (tool_venv / 'Scripts' / 'python.exe' if sys.platform == 'win32'
                     else tool_venv / 'bin' / 'python')
        if candidate.is_file():
            # Only a venv the app built (owner 12-04: "all model inference via model management
            # only ever, if we are manually creating then it;s not part of product"): the one rule
            # backend venvs already follow (core.venv_paths, the venv creator's home and Python).
            # Hand-built venvs hid that nothing built ACE-Step's or the face's on a fresh install.
            from core.venv_paths import venv_mismatch_at
            why = venv_mismatch_at(str(tool_venv), f"{tool_name}'s venv")
            if why is None:
                logger.info(f"{tool_name}: using tool-local venv {candidate}")
                return str(candidate)
            logger.warning(f"{tool_name}: not used: {why}")

        # In frozen builds (cx_Freeze), sys.executable is Nunba.exe — not a
        # Python interpreter. Use the bundled python-embed/ instead.
        if getattr(sys, 'frozen', False):
            app_dir = os.path.dirname(sys.executable)
            embed_python = os.path.join(app_dir, 'python-embed', 'python.exe')
            if os.path.isfile(embed_python):
                return embed_python

        return sys.executable

    def _start_inprocess(self, tool_name: str, config: Dict) -> Dict:
        """Start an in-process tool (no server subprocess)."""
        if tool_name == 'whisper':
            try:
                from .whisper_tool import WhisperTool, select_whisper_model
                model_name = select_whisper_model()
                # For in-process whisper, VRAM is eagerly consumed by
                # faster-whisper on first call — honor the bool here so
                # a refusal is logged alongside the success path.
                WhisperTool.register_functions()
                if not self.vram.allocate(tool_name):
                    logger.warning(
                        f"Whisper in-process registered but VRAM budget "
                        f"refused — running in CPU fallback mode"
                    )
                logger.info(f"Whisper registered in-process (model: {model_name})")
                # Resolve catalog_id dynamically from selected model size
                self._sync_catalog(tool_name, device='cpu',
                                   catalog_id=f'stt-whisper-{model_name}')
                self._notify_hooks('on_tool_started', tool_name,
                                   device='gpu', inprocess=True)
                return {'running': True, 'inprocess': True, 'model': model_name}
            except Exception as e:
                return {'error': f'Whisper init failed: {e}'}

        return {'error': f'No in-process handler for {tool_name}'}

    def _stop_inprocess(self, tool_name: str) -> Dict:
        """Stop an in-process tool."""
        if tool_name == 'whisper':
            try:
                from .whisper_tool import unload_whisper
                unload_whisper()
                self.vram.release(tool_name)
                return {'tool': tool_name, 'status': 'stopped'}
            except Exception as e:
                return {'error': str(e)}
        return {'error': f'No in-process handler for {tool_name}'}

    def _wait_for_listen(self, tool_name: str, port: int,
                         proc: subprocess.Popen,
                         timeout: int = PORT_LISTEN_TIMEOUT_S) -> bool:
        """Block until something accepts on 127.0.0.1:port.

        A TCP connect, not a /health GET, so this holds for any sidecar
        whatever it serves — the servers here do expose /health, but the
        readiness question is "is the socket up", and answering it with
        the protocol would make this care which protocol.

        Never fatal: on timeout it logs and returns False, leaving the
        caller's existing behaviour (register anyway, health-check says
        unhealthy) untouched.  A sidecar that DIED while loading is
        detected immediately via proc.poll(), which is the case worth
        failing fast on.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.poll() is not None:
                logger.error(
                    f"{tool_name}: process exited (rc={proc.returncode}) "
                    f"before listening on {port}")
                return False
            if self._accepts_on(port, timeout=2):
                logger.info(f"{tool_name}: listening on {port}")
                return True
            time.sleep(0.5)
        logger.warning(
            f"{tool_name}: announced port {port} but never accepted a "
            f"connection within {timeout}s — registering anyway, callers "
            f"will see it as unhealthy")
        return False

    def _read_port_from_stdout(self, proc: subprocess.Popen,
                                timeout: int = 30) -> Optional[int]:
        """Read PORT=NNNNN line from subprocess stdout."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.poll() is not None:
                # Process died
                stderr = proc.stderr.read() if proc.stderr else ''
                logger.error(f"Server process died: {stderr[:300]}")
                return None

            line = proc.stdout.readline()
            if line:
                line = line.strip()
                if line.startswith('PORT='):
                    try:
                        return int(line.split('=', 1)[1])
                    except ValueError:
                        logger.debug("_read_port_from_stdout: swallowed ValueError", exc_info=True)
            else:
                time.sleep(0.1)

        return None

    def _register_tool_at_port(self, tool_name: str, port: int) -> None:
        """Register the tool wrapper with the discovered port."""
        base_url = f"http://127.0.0.1:{port}"

        # RTM owns the process, so RTM's port is the authoritative one.
        # service_tool_registry.register_tool() returns early with
        # "already registered, skipping" when the name is present, and
        # create_recipe.py:1793 / reuse_recipe.py:2623 both call
        # AceStepTool.register() with no base_url at agent-construction
        # time — pinning AceStepTool.DEFAULT_URL (localhost:8001).  When
        # agents are built before the sidecar starts, that stale entry
        # wins and this registration is dropped on the floor, leaving
        # the agent pointed at a dead port.  Drop the stale entry first
        # so the live port replaces it.
        service_tool_registry.unregister_tool(tool_name)

        if tool_name == 'wan2gp':
            from .wan2gp_tool import Wan2GPTool
            Wan2GPTool.register(base_url)
        elif tool_name == 'tts_audio_suite':
            from .tts_audio_suite_tool import TTSAudioSuiteTool
            TTSAudioSuiteTool.register(base_url)
        elif tool_name == 'acestep':
            # Without this branch a started ACE-Step sidecar stayed
            # registered at AceStepTool.DEFAULT_URL (localhost:8001) —
            # the agent held a music tool pointed at a port nothing was
            # listening on, because the sidecar binds an OS-assigned one.
            from .acestep_tool import AceStepTool
            AceStepTool.register(base_url)
        elif tool_name == 'diffrhythm':
            from .diffrhythm_tool import DiffRhythmTool
            DiffRhythmTool.register(base_url)
        elif tool_name == 'ltx2':
            # Missing entirely until 2026-09-21: a started LTX-Video
            # sidecar fell through to the warning below, so the box's only
            # video generator never reached the registry and no agent
            # could call it.
            from .ltx2_tool import Ltx2Tool
            Ltx2Tool.register(base_url)
        elif tool_name == 'avatarforcing':
            # No agent tool: the talking avatar is driven by the reply
            # pipeline (avatarforcing_tool.add_live_avatar puts a reply's
            # stream into its TTS bundle), never by an agent's tool call;
            # its port is RTM's, read with get_tool_port.
            pass
        else:
            logger.warning(f"No tool wrapper for {tool_name}")

    def _kill_server(self, tool_name: str) -> None:
        """Kill a sidecar server process."""
        with self._lock:
            proc = self._processes.pop(tool_name, None)
            self._ports.pop(tool_name, None)

        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            logger.info(f"Killed {tool_name} server (PID {proc.pid})")

    def has_live_process(self, tool_name: str) -> bool:
        """This manager holds a process for ``tool_name`` that has not exited.
        False is certain: nothing serves (none recorded, or the lifecycle has
        already popped it, or it exited).  True is NOT "serving": a launcher
        can outlive its dead child for a while (crash handling, 15 Dec ~22 s),
        and a loading sidecar may not accept yet (_is_server_alive asks that).
        The one exit rule _is_server_alive starts from."""
        proc = self._processes.get(tool_name)
        return proc is not None and proc.poll() is None

    def _is_server_alive(self, tool_name: str) -> bool:
        """Is the sidecar SERVING — not merely "did the process I spawned
        survive".

        MEASURED 2026-09-21 (hevolve-react-native-ff, this machine): this
        answered True with a port for AceStep while its child had already
        died at import on
            ImportError: cannot import name 'validate_core_schema'
                         from 'pydantic_core'
        A launcher like `uv run acestep-api` is a WRAPPER: the wrapper stays
        up, so ``proc.poll() is None`` stays None, while nothing serves. Every
        caller downstream then believes the capability is available, and the
        real reason music could not be composed stayed invisible for a day
        while "no music model is installed" was assumed instead. Same family
        as #86, where a voice engine reported "installed" for a venv that did
        not exist and died at import on every voiced turn.

        So the question is now the one ``_wait_for_listen`` already asks at
        startup -- does something ACCEPT on the registered port -- through the
        same helper, so start-time readiness and ongoing liveness cannot drift
        apart.

        ``proc.poll()`` stays as the fast necessary condition: a process that
        has exited is definitely not serving, and answering that needs no
        socket. The probe only runs when the process is up AND a port was
        registered.
        """
        config = TOOL_CONFIGS.get(tool_name, {})
        if config.get('is_inprocess'):
            if tool_name == 'whisper':
                try:
                    from .whisper_tool import _stt_tool
                    return _stt_tool.is_alive()
                except Exception as e:
                    logger.warning(
                        "%s: could not read the STT worker's liveness (%s); "
                        "reporting not running", tool_name, e)
                    return False
            return False

        if not self.has_live_process(tool_name):
            return False

        port = self._ports.get(tool_name)
        if not port:
            # Nothing announced a port, so there is nothing to probe. The
            # process is up; say so rather than inventing a stricter answer
            # than this manager has evidence for.
            return True

        if self._accepts_on(port):
            return True

        # THE LIE THIS METHOD EXISTS TO STOP. Say it plainly: a live wrapper
        # with a dead child is the hardest state to diagnose from downstream,
        # because every symptom appears somewhere else.
        logger.warning(
            "%s: process is alive but NOTHING accepts on port %s -- the "
            "server died after launch (a wrapper can outlive its child). "
            "Reporting not running.", tool_name, port)
        return False

    def _accepts_on(self, port: int, timeout: float = 0.5) -> bool:
        """Does something accept a TCP connection on 127.0.0.1:port?

        The ONE socket question this module asks, used by both
        ``_wait_for_listen`` (is it up yet) and ``_is_server_alive`` (is it
        still up). A TCP connect rather than a /health GET for the reason
        already recorded on _wait_for_listen: the readiness question is "is
        the socket up", and answering it with the protocol would make this
        care which protocol each sidecar speaks.

        Short timeout on purpose: this is loopback, and get_all_status calls
        it once per tool for a dashboard.
        """
        import socket
        try:
            with socket.create_connection(('127.0.0.1', int(port)),
                                          timeout=timeout):
                return True
        except OSError:
            return False
        except Exception as e:
            # Not a connection failure -- a bad port value, say. Do not let
            # it read as "dead"; log and treat as unknown-but-up so a
            # malformed record cannot silently disable a working tool.
            logger.warning("probe of port %r failed oddly (%s); not treating "
                           "it as a dead server", port, e)
            return True

    # ── AutoGen/LangChain helpers ────────────────────────────────

    def get_autogen_tools(self) -> Dict:
        """Get all running tools as AutoGen-compatible functions.

        Delegates to service_tool_registry which already handles this.
        """
        return service_tool_registry.get_all_tool_functions()

    def get_langchain_tools(self) -> list:
        """Get all running tools as LangChain Tool objects.

        Delegates to service_tool_registry which already handles this.
        """
        return service_tool_registry.get_langchain_tools()


# Global singleton
runtime_tool_manager = RuntimeToolManager()

# Ensure cleanup on process exit
atexit.register(runtime_tool_manager.stop_all)
