"""
Cross-platform data directory resolution for Nunba / HARTOS.

Returns the correct data root for each platform:
    Windows:  ~/Documents/Nunba
    macOS:    ~/Library/Application Support/Nunba
    Linux:    ~/.config/nunba
    HARTOS OS (embedded): /var/lib/hartos  (or HARTOS_DATA_DIR env var)

Override with NUNBA_DATA_DIR env var for any custom deployment.

Usage:
    from core.platform_paths import get_data_dir, get_db_path, get_agent_data_dir
    data_root = get_data_dir()          # e.g. ~/Documents/Nunba on Windows
    db_path   = get_db_path()           # .../data/hevolve_database.db
    agent_dir = get_agent_data_dir()    # .../data/agent_data
"""

import os
import sys
import time

_IS_WINDOWS = sys.platform == 'win32'
_IS_MACOS = sys.platform == 'darwin'
_IS_LINUX = sys.platform.startswith('linux')

_cached_data_dir = None


def get_data_dir() -> str:
    """Return the platform-appropriate Nunba data root directory.

    Priority:
        1. NUNBA_DATA_DIR env var (explicit override)
        2. HARTOS_DATA_DIR env var (embedded OS / custom deployment)
        3. Platform default

    Under pytest a result that is the owner's real data root is swapped for
    a per-process temp dir; see _off_the_real_root_under_test.
    """
    global _cached_data_dir
    if _cached_data_dir is not None:
        return _cached_data_dir

    # 1. Explicit override, 2. HARTOS OS deployment override,
    # 3 + 4. embedded HARTOS OS, else the platform default.
    resolved = (os.environ.get('NUNBA_DATA_DIR', '').strip()
                or os.environ.get('HARTOS_DATA_DIR', '').strip()
                or _platform_default_data_dir())
    guarded = _off_the_real_root_under_test(resolved, _platform_default_data_dir())
    # A frozen build is never swapped.  Under test, sys.frozen is a patch that
    # ends with the test: caching its real root would hand it to every later
    # test in the process, so that answer is not kept.
    if not (under_test() and _is_frozen()):
        _cached_data_dir = guarded
    return guarded


def default_models_root() -> str:
    """Where model storage keeps model weights when no models folder was chosen:
    ~/.hevolve/models.

    model_storage.DEFAULT_BASE_DIR is built from it, and Nunba's
    desktop/models_location.py names it as the earlier root when the person
    moves their models folder (#149).  Older stores still spell this path
    themselves (speaker_turns, voiceprint, hf_model_resolver, model_onboarding,
    the luxtts / neutts / pocket_tts tools, gpu_worker's default); they do not
    follow a chosen folder yet.  This module imports nothing heavy.
    """
    return os.path.join(os.path.expanduser('~'), '.hevolve', 'models')


def _platform_default_data_dir(home=None) -> str:
    """The data root a person's own install uses, ignoring overrides and cache.

    ``home``: the home folder it sits in, by default this process's.  A test
    run's home is a private folder, and its identity tripwire
    (tests/real_state_guard.py) names the person's own here."""
    # Embedded HARTOS OS (systemd service, no home dir)
    if _IS_LINUX and os.path.isfile('/etc/hartos-release'):
        return '/var/lib/hartos'
    home = home or os.path.expanduser('~')
    if _IS_WINDOWS:
        return os.path.join(home, 'Documents', 'Nunba')
    if _IS_MACOS:
        return os.path.join(home, 'Library', 'Application Support', 'Nunba')
    # Linux / other Unix
    xdg = os.environ.get('XDG_DATA_HOME', '').strip()
    if xdg:
        return os.path.join(xdg, 'nunba')
    return os.path.join(home, '.config', 'nunba')


_pytest_data_dir = None


def under_test() -> bool:
    """Is this a test process?  The ONE test predicate: the data-root guard
    below, the background-services default (config_cache.
    should_start_background_services) and the real-hive guard
    (superadmins.real_centrals_allowed) all read it.  "pytest is imported";
    see the residual noted in _off_the_real_root_under_test."""
    return 'pytest' in sys.modules


def _is_frozen() -> bool:
    """A frozen (installed) build: cx_Freeze sets sys.frozen."""
    return bool(getattr(sys, 'frozen', False))


def get_install_dir():
    """The installed (frozen) app's own folder, or None when running from
    source.  cx_Freeze runs the app as sys.executable inside it; on the
    desktop that is C:\\Program Files (x86)\\HevolveAI\\Nunba, and it is
    also the process cwd there.  Nothing a person or an agent works on
    lives in it."""
    if not _is_frozen():
        return None
    return os.path.dirname(os.path.abspath(sys.executable))


def is_within(path, root) -> bool:
    """Whether ``path`` is ``root`` or inside it, as normalised absolute paths.

    A sibling that only shares the prefix (``data_x`` beside ``data``) is not
    inside: a bare ``startswith(root)`` let one through on the channel media
    path (review of 78e38420d, 2026-10-25).  False when either is empty and
    for a path on another drive.  Resolve symlinks first (realpath) when the
    path comes from untrusted text."""
    if not path or not root:
        return False
    try:
        p = os.path.normcase(os.path.abspath(str(path)))
        r = os.path.normcase(os.path.abspath(str(root)))
        return os.path.commonpath([p, r]) == r
    except ValueError:      # different drives on Windows
        return False


def is_inside_install_dir(path) -> bool:
    """Whether ``path`` is the installed app's own folder or inside it.
    False when running from source, and for a path on another drive."""
    install = get_install_dir()
    if not install:
        return False
    return is_within(path, install)


def _off_the_real_root_under_test(path: str, real: str, label: str = '') -> str:
    """`path`, or a per-process temp dir when a test would use `real`, one of
    the owner's real roots (the data root; the macOS log root).  `label`
    names the temp subdir standing in for a root other than the data root.

    The ONE test guard for everything under the owner's roots: identity, keys,
    databases, recipes, logs. Every resolver in this module goes through it,
    so each writer that asks this module for a path is covered, including
    ones added later; tests/unit/test_identity_is_hermetic.py fails on a
    shipped module that builds ~/Documents/Nunba itself.

    Importing integrations.social.peer_discovery builds a GossipProtocol at
    module level, which reads and can write node_id.json. On 2026-09-23 an
    uncommitted identity change ran that code under test and replaced the
    owner's desktop id (46329c87, the one central had verified) with a fresh
    one. On 2026-09-27 a test wrote fake autoresearch rows into the owner's
    agent_data/coding_benchmarks.db, which get_best_tool learns from and
    export_learning_delta sends to hive peers; the guard then covered the
    identity alone.

    A test that points the data dir somewhere of its own (monkeypatch,
    NUNBA_DATA_DIR to a tmp path) is left alone; only the real root is
    swapped out. Same shape as models.py's DB_PATH guard (828562872).

    The test is "pytest is imported", and the installed Nunba ships pytest in
    lib/, so a swap there would put a person's DB, recipes and memories in a
    dir deleted at exit.  Two limits: a frozen build is NEVER swapped, and
    every swap logs a WARNING naming both paths, so a mis-fire in a source
    run is visible rather than silent.  No shipped HARTOS module imports
    pytest (tests/unit/test_identity_is_hermetic.py fails if one starts to).
    """
    global _pytest_data_dir
    if not under_test() or _is_frozen():
        return path
    if os.path.normcase(os.path.abspath(path)) != os.path.normcase(os.path.abspath(real)):
        return path
    if _pytest_data_dir is None:
        import atexit
        import shutil
        import tempfile
        _pytest_data_dir = tempfile.mkdtemp(prefix='hartos_test_data_')
        atexit.register(shutil.rmtree, _pytest_data_dir, ignore_errors=True)
    swapped = os.path.join(_pytest_data_dir, label) if label else _pytest_data_dir
    import logging
    logging.getLogger('hevolve.platform').warning(
        "pytest is imported: %s is the owner's real root, using %s instead "
        '(removed at exit)', path, swapped)
    return swapped


def get_identity_data_dir() -> str:
    """Data root for this node's identity: node_id and key material.

    The data root itself. The name stays because the identity callers
    (peer_discovery, node_integrity) and their tests use it; the test guard
    lives in get_data_dir, once.
    """
    return get_data_dir()


def get_db_dir() -> str:
    """Return the data/ subdirectory (databases, caches)."""
    return os.path.join(get_data_dir(), 'data')


def get_db_path(filename: str = 'hevolve_database.db') -> str:
    """Return full path to a database file inside data/."""
    return os.path.join(get_db_dir(), filename)


def get_agent_data_dir() -> str:
    """Return the agent_data/ subdirectory."""
    return os.path.join(get_db_dir(), 'agent_data')


def _legacy_documents_root() -> str:
    """~/Documents/Nunba on every platform: where a few files lived before
    they followed the data root (hart_language.json until 2026-09-27).  On
    Windows it IS the platform default data root; on macOS / Linux it is not."""
    return os.path.join(os.path.expanduser('~'), 'Documents', 'Nunba')


def legacy_documents_db_path(filename: str) -> str:
    """Where ``filename`` lived before it moved to get_db_path(), for a
    one-time copy by that file's own reader (core.user_lang).  Read-only use:
    never write or delete here.  Under pytest the owner's real ~/Documents
    tree is swapped like every other real root."""
    real = _legacy_documents_root()
    root = _off_the_real_root_under_test(real, real, 'Documents-Nunba')
    return os.path.join(root, 'data', filename)


def get_uploads_dir() -> str:
    """Return the uploads/ directory: user-uploaded files and what is derived
    from them (book page images).

    The bundled desktop serves this same directory at /uploads/<path> (Nunba's
    serve_upload resolves NUNBA_DATA_DIR, else this module's get_data_dir), so
    a file written here is reachable on the desktop the moment it exists; a
    node without Nunba serves the book images itself
    (integrations/learning/api_books.py).
    """
    return os.path.join(get_data_dir(), 'uploads')


# ── Social secret key (.social_secret_key) ───────────────────────
# SINGLE SOURCE for where the persisted HS256 social/JWT secret lives.
# The WRITER (integrations.social.auth) creates+persists it; the READER
# (security.jwt_manager) reads it. They MUST agree on the locations or a
# token minted by one fails verification by the other (#98e). Both import
# these helpers instead of rebuilding their own candidate lists — which had
# already drifted (dirname(db) vs db/.. ; differing fallback order).

_SOCIAL_KEY_FILENAME = '.social_secret_key'


def _social_key_file(directory: str) -> str:
    """Path of the .social_secret_key leaf inside *directory*."""
    return os.path.join(directory, _SOCIAL_KEY_FILENAME)


def social_secret_key_candidates() -> list:
    """Ordered locations the .social_secret_key may live, highest priority first.

    This is the READER's discovery list (security.jwt_manager iterates it).
    Order:
      1. next to an explicit, absolute HEVOLVE_DB_PATH database file
         (operator-pinned deployment) — omitted when unset/':memory:'/relative
         so we never probe a junk '../.social_secret_key';
      2. the platform data/ dir (bundled desktop + server default);
      3. ./agent_data (source-tree / dev fallback).
    The writer's create-target (`social_secret_key_write_target`) is always a
    member of this list, so the reader's scan always finds a freshly written key.
    """
    out = []
    db_path = os.environ.get('HEVOLVE_DB_PATH', '').strip()
    if db_path and db_path != ':memory:' and os.path.isabs(db_path):
        out.append(_social_key_file(os.path.dirname(db_path)))
    out.append(_social_key_file(get_db_dir()))
    out.append(_social_key_file('agent_data'))
    # Order-preserving de-dup (the db-dir and data-dir can coincide).
    seen, ordered = set(), []
    for p in out:
        norm = os.path.normpath(p)
        if norm not in seen:
            seen.add(norm)
            ordered.append(p)
    return ordered


def social_secret_key_write_target() -> str:
    """Where a NEW .social_secret_key should be created.

    Mirrors the writer's historical priority exactly (preserved to avoid
    relocating — and thereby invalidating — existing keys):
      explicit absolute HEVOLVE_DB_PATH dir  >  data/ dir when bundled/frozen
      >  ./agent_data in a plain source tree.
    Always one of `social_secret_key_candidates()`.
    """
    db_path = os.environ.get('HEVOLVE_DB_PATH', '').strip()
    if db_path and db_path != ':memory:' and os.path.isabs(db_path):
        return _social_key_file(os.path.dirname(db_path))
    if os.environ.get('NUNBA_BUNDLED') or getattr(sys, 'frozen', False):
        return _social_key_file(get_db_dir())
    return _social_key_file('agent_data')


def read_social_secret_key(min_len: int = 32) -> str:
    """Return the first existing, sufficiently long .social_secret_key, else ''.

    Scans `social_secret_key_candidates()` in priority order. A too-short key
    file is skipped (treated as absent) so a corrupt stub never shadows a real
    key further down the list.
    """
    for candidate in social_secret_key_candidates():
        try:
            candidate = os.path.normpath(candidate)
            if os.path.exists(candidate):
                with open(candidate, 'r') as f:
                    key = f.read().strip()
                if len(key) >= min_len:
                    return key
        except Exception:
            continue
    return ''


def get_coding_workspace_dir() -> str:
    """Return the AutoGen UserProxyAgent code-execution workspace.

    Routes off CWD to a writable user-data path so install-tree CWD
    (e.g. C:\\Program Files (x86)\\HevolveAI\\Nunba) doesn't fail
    `[WinError 5] Access is denied: 'coding'`.
    """
    path = os.path.join(get_db_dir(), 'coding')
    os.makedirs(path, exist_ok=True)
    return path


def get_prompts_dir() -> str:
    """Return the prompts/ subdirectory of the user data dir (bundled desktop)."""
    return os.path.join(get_db_dir(), 'prompts')


def get_recipe_prompts_dir() -> str:
    """Deployment-aware recipe dir — the SINGLE resolver that recipe SAVE
    (helper / create_recipe), REUSE read (cache_loaders), and the daemon
    reuse-CHECK (agent_daemon) MUST all share, so a recipe is written, checked,
    and read in the SAME folder in every deployment mode, with NO extra env:

      - Bundled desktop (sys.frozen / NUNBA_BUNDLED): the install tree is
        read-only (e.g. Program Files), so recipes use the writable user data
        dir (get_prompts_dir() -> ~/Documents/Nunba/data/prompts).
      - Docker / cloud AND local dev: the code dir is writable and is already
        where recipes live (WORKDIR /app/prompts in the container, <repo>/prompts
        in dev), so use the code-relative prompts/.  Docker keeps working as is.

    Mode is auto-detected; everything else falls to the code-relative dir, so
    Docker and dev share one rule and need no flag. The base is computed from
    THIS module's location so every caller resolves the identical path regardless
    of where their own file sits.

    Embedded HART OS (nix) is ALSO a read-only install: the code lives under the
    read-only /nix/store, so it must use the writable data dir exactly like the
    bundled desktop — else hart-backend crashes on boot with
    `OSError: [Errno 30] Read-only file system: '/nix/store/.../prompts'` (caught
    by the floor-lock/supervisor nixosTests). An explicit data-dir env or the OS
    identity marker also qualify; Docker/dev with a writable code tree are
    unaffected (none of these signals fire there).
    """
    if (getattr(sys, 'frozen', False)
            or os.environ.get('NUNBA_BUNDLED')
            or os.environ.get('HARTOS_DATA_DIR')
            or os.environ.get('NUNBA_DATA_DIR')
            or (_IS_LINUX and os.path.isfile('/etc/hartos-release'))
            or os.path.abspath(__file__).startswith('/nix/store/')):
        return get_prompts_dir()
    return os.path.join(os.path.dirname(os.path.dirname(__file__)), 'prompts')


def resolve_recipe_prompts_dir(override: str = None) -> str:
    """`override` if given, else the canonical get_recipe_prompts_dir().

    The "explicit-or-canonical" resolver the recipe daemon modules
    (flow_recipe_reconcile / flow_recipe_optimizer) share for their
    ``prompts_dir=None`` parameter — single-sourced here instead of pasted in
    each module.
    """
    return override or get_recipe_prompts_dir()


def get_log_dir() -> str:
    """Return the platform-appropriate log directory.

    PROVENANCE SEPARATION — an INSTALLED (frozen) build and a developer
    `python main.py` run get DIFFERENT roots.

    Why (2026-08-16): both resolved here, so a dev run and the installed
    Nunba.exe appended to the SAME server.log/gui_app.log.  One traceback
    in that file drew frames from the dev repo AND the installed bundle,
    which made every log-based diagnosis ambiguous and produced two false
    root-cause reports before the collision itself was noticed.

    NOTHING IS DROPPED by this split: every writer still writes
    everything it wrote before.  Only the ROOT differs, by provenance —
    so the two streams stop interleaving and each stays complete.

    The INSTALLED build keeps the documented `logs/` path, so shipped
    installs, support docs and log-collection tooling are unaffected;
    only the dev run is diverted to `logs-dev/`.

    NUNBA_LOG_DIR overrides both — the explicit escape hatch for CI,
    tests, and operators who want the files somewhere else entirely.
    """
    override = os.environ.get('NUNBA_LOG_DIR', '').strip()
    if override:
        return override
    base = get_installed_log_dir()
    # sys.frozen is set by cx_Freeze in the shipped build and is absent
    # from every source run — the one discriminator that needs no config
    # and cannot drift out of sync with how the app was started.
    if not getattr(sys, 'frozen', False):
        base += '-dev'
    return base


def get_installed_log_dir() -> str:
    """The log directory the INSTALLED (frozen) build writes, whatever this
    process is.  For a reader in a dev run that reports on the installed
    app (get_boot_decision falls back to it); writers use get_log_dir().
    NUNBA_LOG_DIR overrides it as it does get_log_dir."""
    override = os.environ.get('NUNBA_LOG_DIR', '').strip()
    if override:
        return override
    if _IS_MACOS:
        real_logs = os.path.expanduser('~/Library/Logs/Nunba')
        return _off_the_real_root_under_test(real_logs, real_logs, 'Library-Logs')
    # Windows + Linux both nest under the data dir.
    return os.path.join(get_data_dir(), 'logs')


def get_memory_graph_dir(session_key: str = '') -> str:
    """Return the memory_graph/ subdirectory, optionally with session key."""
    base = os.path.join(get_db_dir(), 'memory_graph')
    if session_key:
        return os.path.join(base, session_key)
    return base


def get_simplemem_dir(session_key: str = '') -> str:
    """Return the simplemem_db/ subdirectory, optionally with session key."""
    base = os.path.join(get_db_dir(), 'simplemem_db')
    if session_key:
        return os.path.join(base, session_key)
    return base


def cleanup_old_logs(max_age_days: int = 7, max_total_mb: int = 50):
    """Delete log files older than max_age_days or when total exceeds max_total_mb.

    Called at startup to prevent unbounded log accumulation.
    Safe: only deletes *.log and *.log.* files in the log directory.
    """
    import glob as _glob
    log_dir = get_log_dir()
    if not os.path.isdir(log_dir):
        return
    now = time.time()
    cutoff = now - (max_age_days * 86400)
    log_patterns = [
        os.path.join(log_dir, '*.log'),
        os.path.join(log_dir, '*.log.*'),
    ]
    all_logs = []
    for pat in log_patterns:
        all_logs.extend(_glob.glob(pat))
    # Sort oldest first
    all_logs.sort(key=lambda f: os.path.getmtime(f) if os.path.exists(f) else 0)

    deleted = 0
    # Phase 1: delete files older than max_age_days
    for f in all_logs:
        try:
            if os.path.getmtime(f) < cutoff:
                os.remove(f)
                deleted += 1
        except OSError:
            pass

    # Phase 2: if still over budget, delete oldest until under limit
    remaining = [f for f in all_logs if os.path.exists(f)]
    total_bytes = sum(os.path.getsize(f) for f in remaining if os.path.exists(f))
    max_bytes = max_total_mb * 1024 * 1024
    for f in remaining:
        if total_bytes <= max_bytes:
            break
        try:
            sz = os.path.getsize(f)
            os.remove(f)
            total_bytes -= sz
            deleted += 1
        except OSError:
            pass

    if deleted:
        import logging
        logging.getLogger('hevolve.platform').info(
            f"Log cleanup: deleted {deleted} old log files from {log_dir}")


def ensure_data_dirs():
    """Create all standard data directories if they don't exist.

    Also runs log cleanup on startup to prevent unbounded log accumulation.
    """
    for d in [get_db_dir(), get_agent_data_dir(), get_prompts_dir(),
              get_log_dir(), get_memory_graph_dir(), get_simplemem_dir()]:
        os.makedirs(d, exist_ok=True)
    # Clean old logs on every startup (safe — worst case is a no-op)
    try:
        cleanup_old_logs(max_age_days=7, max_total_mb=50)
    except Exception:
        pass


def free_bytes(path) -> int:
    """Free disk where ``path`` is or will be, in bytes.  THE free-disk
    reading at a path (duplicates inventory D27).

    shutil.disk_usage needs a path that exists, so it is asked of ``path``'s
    nearest existing folder (``path`` itself, or for a file or a folder not
    made yet, the first existing parent); nothing is created to measure it
    (amendment A11b: measuring must not make dirs).  A drive or root that is
    not there is asked anyway, so its OSError says so.  Used by the reel
    pipeline's disk check and model_storage's npm setup."""
    import shutil
    probe = os.path.abspath(os.fspath(path))
    while not os.path.isdir(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    return shutil.disk_usage(probe).free


def reset_cache():
    """Reset the cached data dir (useful for testing)."""
    global _cached_data_dir
    _cached_data_dir = None
