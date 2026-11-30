"""
DiarizationService - manages the speaker diarization sidecar subprocess.

Mirrors VisionService's MiniCPM management pattern:
    DiarizationService.start()
        +-> diarization_server subprocess (WebSocket, port from env)
        +-> Readiness detection via stdout signal
        +-> atexit cleanup to prevent orphan processes
"""
import atexit
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Dict, Optional

logger = logging.getLogger('hevolve_diarization')


def _hf_token() -> str:
    """The Hugging Face token the sidecar loads its gated models with:
    hartos.ai_key_vault.hf_token, the one lookup (the environment, then the
    owner's vault), else the 'huggingface' key of config.json here or in
    ~/.hevolve, as before; '' when there is none.  start() used to read
    HEVOLVE_HF_TOKEN from the environment itself, so a token kept only in
    the vault left diarization switched off."""
    from hartos.ai_key_vault import hf_token
    token = hf_token()
    if token:
        return token
    for cfg_path in [
        'config.json',
        os.path.join(
            os.path.expanduser('~'), '.hevolve', 'config.json'),
    ]:
        if os.path.isfile(cfg_path):
            try:
                import json
                with open(cfg_path) as f:
                    cfg = json.load(f)
                token = cfg.get('huggingface', '')
                if token:
                    return token
            except Exception:
                pass
    return ''


def _vault_refusal() -> str:
    """Why the owner's vault cannot give the token, or '' when it can be
    read.  hartos.ai_key_vault.hf_token answers '' both for "no token
    stored" and for "the vault could not be read", and the two need
    different words from start().

    The vault's own state says which (AIKeyVault.unavailable, from
    SecretsManager: no HEVOLVE_MASTER_KEY for the vault on disk, or a key
    that does not open it).  A locked vault does not raise: it answers ''
    like an empty one, so waiting for an error named nothing (review of
    996bdd897).  A lookup that does raise is named by its error, with
    secrets replaced by security.secret_redactor; if that cannot be done,
    by the error's type alone.  Never a value from the vault."""
    import hartos.ai_key_vault as vault
    try:
        store = vault.get_ai_key_vault()
        store.get_tool_key(vault.HF_TOKEN_KEY)
        closed = getattr(store, 'unavailable', None)
        return str(closed() or '') if callable(closed) else ''
    except Exception as e:
        try:
            from security.secret_redactor import redact_secrets
            return (redact_secrets(str(e))[0] or type(e).__name__)[:120]
        except Exception:
            return type(e).__name__


class DiarizationService:
    """Manages the speaker diarization WebSocket sidecar.

    Starts diarization_server.py as a subprocess, waits for readiness,
    and provides lifecycle management (start/stop/health/status).
    """

    def __init__(self, port: int = None):
        from core.port_registry import get_port
        self._port = int(os.environ.get('HEVOLVE_DIARIZATION_PORT', port or get_port('diarization')))
        self._process: Optional[subprocess.Popen] = None
        self._running = False
        self._ready = False

    # ─── Public API ───

    def start(self):
        """Start the diarization sidecar (non-blocking)."""
        if self._running:
            logger.warning("DiarizationService already running")
            return

        # Check if whisperx is available before starting subprocess
        if not self._is_whisperx_available():
            logger.info(
                "whisperx not installed - diarization sidecar disabled")
            self._off_reason = 'off: whisperx is not installed'
            return

        # Check HF token
        hf_token = _hf_token()
        if not hf_token:
            # Every place _hf_token reads, named; no token is ever logged.
            # The sidecar is started once, when the app starts, so a token
            # stored afterwards is found at the next start.
            refusal = _vault_refusal()
            if refusal:
                logger.warning(
                    "No HuggingFace token - diarization sidecar disabled. "
                    "The vault could not be read (%s): a token stored there "
                    "is not found until it can be. Unlock the vault (it "
                    "opens with the HEVOLVE_MASTER_KEY it was saved with), "
                    "or set the HEVOLVE_HF_TOKEN env var, or put the token "
                    "under 'huggingface' in ~/.hevolve/config.json; then "
                    "restart the app.", refusal)
                self._off_reason = 'off: the vault could not be read (%s)' % refusal
                return
            logger.warning(
                "No HuggingFace token - diarization sidecar disabled. "
                "Store it in the vault as HEVOLVE_HF_TOKEN (POST "
                "/api/credentials/submit on this computer, key_name "
                "HEVOLVE_HF_TOKEN), or set the HEVOLVE_HF_TOKEN env var, or "
                "put it under 'huggingface' in ~/.hevolve/config.json; "
                "then restart the app.")
            self._off_reason = 'off: no Hugging Face token'
            return

        # Started: whatever left an earlier start() off no longer holds
        # (it came back in the status after a later stop()).
        self._off_reason = ''
        self._running = True
        self._start_subprocess(hf_token)

        atexit.register(self._cleanup_subprocess)

        # Wait for readiness in background
        threading.Thread(
            target=self._wait_for_ready,
            daemon=True, name='diarization-wait',
        ).start()

        logger.info("DiarizationService starting...")

    def stop(self):
        """Stop the diarization sidecar."""
        self._running = False
        self._ready = False
        if self._process:
            self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()
            self._process = None
            logger.info("Diarization sidecar stopped")

    def is_ready(self) -> bool:
        """Check if the sidecar is ready to accept connections."""
        return self._ready and self._running

    @property
    def port(self) -> int:
        """Actual bound port (may differ from requested if dynamic)."""
        return self._port

    @property
    def ws_url(self) -> str:
        """WebSocket URL for connecting to the sidecar."""
        return f'ws://localhost:{self._port}'

    def get_status(self) -> Dict:
        """Return service status for health dashboards."""
        alive = (
            self._process is not None
            and self._process.poll() is None
        )
        status = {
            'running': self._running,
            'ready': self._ready,
            'alive': alive,
            'port': self._port,
        }
        # Why start() started nothing (no token, a vault that cannot be
        # read): a sidecar that is off is not one that is starting.
        reason = getattr(self, '_off_reason', '')
        if reason and not self._running:
            status['reason'] = reason
        return status

    # ─── Internal ───

    def _is_whisperx_available(self) -> bool:
        """Check if whisperx is importable."""
        try:
            import whisperx  # noqa: F401
            return True
        except ImportError:
            return False

    def _start_subprocess(self, hf_token=None):
        """Launch the diarization server as a subprocess.  It reads its
        token from HEVOLVE_HF_TOKEN in its environment: the one start()
        found (``hf_token``; looked up here when not given) is put there,
        as gpu_worker does for its workers; the lookup reads the environment
        first, so a token named there is the one passed on.  A token the
        owner stored in the vault used to reach the sidecar only when the
        vault had also put it in os.environ."""
        # In frozen builds (cx_Freeze), sys.executable is Nunba.exe — using it
        # with -m would launch a full GUI instance instead of the module.
        # core.venv_paths.venv_creator_python is the one answer to "which
        # python runs a worker" (python-embed beside the resolved app binary
        # when frozen, sys.executable from source).
        from core.venv_paths import python_embed_dir, venv_creator_python
        python_exe = venv_creator_python()
        if not python_exe:
            python_exe = sys.executable
            logger.warning(
                "no python interpreter under %s — "
                "diarization sidecar may not start correctly", python_embed_dir())

        cmd = [
            python_exe, '-m',
            'integrations.audio.diarization_server',
            '--port', str(self._port),
        ]
        logger.info(f"Starting diarization sidecar: {' '.join(cmd)}")

        _popen_kw = dict(stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if sys.platform == 'win32':
            _popen_kw['creationflags'] = subprocess.CREATE_NO_WINDOW
        env = os.environ.copy()
        token = hf_token if hf_token is not None else _hf_token()
        if token:
            env['HEVOLVE_HF_TOKEN'] = token
        self._process = subprocess.Popen(cmd, env=env, **_popen_kw)
        # Die with this process (core.child_lifecycle).
        from core.child_lifecycle import bind_to_parent
        bind_to_parent(self._process)

    def _wait_for_ready(self, timeout: float = 180):
        """Read stdout for DIARIZATION_READY signal.

        The server prints 'DIARIZATION_READY:<port>' after model load.
        Timeout is generous (180s) because model download can be slow.
        """
        if not self._process or not self._process.stdout:
            return

        start = time.time()
        try:
            for line in self._process.stdout:
                if time.time() - start > timeout:
                    logger.error(
                        f"Diarization sidecar not ready after {timeout}s")
                    break

                decoded = line.decode('utf-8', errors='replace').strip()
                if decoded.startswith('DIARIZATION_READY'):
                    # Parse actual port (for dynamic allocation)
                    parts = decoded.split(':')
                    if len(parts) >= 2:
                        try:
                            self._port = int(parts[1])
                        except ValueError:
                            pass
                    self._ready = True
                    # Set env var so AudioProcessor finds it
                    os.environ['HEVOLVE_DIARIZATION_URL'] = self.ws_url
                    logger.info(
                        f"Diarization sidecar ready on port {self._port}")
                    break

                if not self._running:
                    break
        except Exception as e:
            logger.debug(f"Stdout read error: {e}")

        if not self._ready:
            # Check if process crashed
            if self._process.poll() is not None:
                logger.error(
                    f"Diarization sidecar crashed "
                    f"(exit code {self._process.returncode})")
                self._running = False

    def _cleanup_subprocess(self):
        """atexit handler - kill orphan subprocess."""
        if self._process and self._process.poll() is None:
            try:
                self._process.terminate()
                self._process.wait(timeout=3)
            except Exception:
                try:
                    self._process.kill()
                except Exception:
                    pass


# The credentials this module reads from the environment.  A value the
# owner stored in the vault is delivered there for these names
# (hartos.ai_key_vault.reads_from_env); tests/unit/
# test_env_secrets_declared.py fails on a secret read not declared.
ENV_SECRETS = (
    'HEVOLVE_HF_TOKEN',
)
