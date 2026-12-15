"""One-shot end-to-end check for the six agentic fixes. Run AFTER restarting Nunba.

    python verify_agentic_after_restart.py

Silent by design: every probe sends media_mode="text" so audio_mode is False and
nothing is spoken (#716 - probes were being read aloud by TTS).

Covers the two things that are code-verified but not yet user-visible-verified:
  CREATE  a config that claims "completed" must actually carry actions (ec7af78a)
  REUSE   a reuse turn must reach the agent without PydanticUserError (a4208301)

Exit 0 = both user-visible behaviours confirmed. Exit 1 = something still broken,
and it prints which.

WHICH COPY THIS ACTUALLY TESTS. Measured 2026-08-29 from the live process's own
tracebacks: all 68 `reuse_recipe.py` frames in gui_app.log are the REPO copy
(C:/Users/sathi/PycharmProjects/HARTOS/), zero are the bundle. So on a dev box a
RESTART is enough to pick up a repo commit. The bundled copy under
python-embed/Lib/site-packages is a SEPARATE artifact and was still stale when
this was written (AST-confirmed: it carries the real `from __future__ import
annotations` that a4208301 removed). A FAIL here on an INSTALLED build therefore
means the bundle needs rebuilding, not that the fix is wrong.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
from core.health_probe import probe_llm, probe_nunba_flask  # noqa: E402
from core.platform_paths import get_installed_log_dir, get_prompts_dir  # noqa: E402
from core.port_registry import (  # noqa: E402
    get_local_draft_url, get_local_llm_url, get_port)

# Where this machine's app, recipes and logs are, asked of the resolvers the
# app itself uses rather than this PC's literals: the app's flask port
# (HART_FLASK_PORT, OS mode), this platform's data root (NUNBA_DATA_DIR), and
# the log folder the installed build writes (NUNBA_LOG_DIR points it at a dev
# run's logs-dev).  Not followed: a desktop Nunba started with --port or
# NUNBA_PORT (Nunba's own name for this port), and HART OS's Nunba, which
# listens on a unix socket.
BASE = "http://127.0.0.1:%d" % get_port('flask')
PROMPTS = get_prompts_dir()
LOGS = get_installed_log_dir()


class ProbeTimeout(Exception):
    """The turn did not answer in time - reported, never raised as a traceback.

    Chat turns here have a measured median around 70s and a cold first turn can
    be far worse, so a timeout is a real outcome to report, not a crash."""


def post(path, body, timeout=420):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except (TimeoutError, urllib.error.URLError, OSError) as e:
        raise ProbeTimeout("%s after %ss: %s" % (path, timeout, e)) from None


_LOG_FILES = ("gui_app.log", "server.log")


def log_offsets():
    """Byte offset of each log's end, so a later read returns only new bytes.

    An earlier version of this file tracked position with the LENGTH of a
    fixed-size tail window.  Both windows are the same size once the file is
    bigger than the window, so `tail()[before:]` sliced a 793,567-char window
    by 793,567 and always yielded ''.  Every "0 errors in this window" verdict
    it printed was counted over an empty string.
    """
    off = {}
    for name in _LOG_FILES:
        try:
            off[name] = os.path.getsize(os.path.join(LOGS, name))
        except OSError:
            off[name] = 0
    return off


def log_since(offsets):
    """Everything appended to the logs since `offsets` was taken."""
    out = []
    for name in _LOG_FILES:
        p = os.path.join(LOGS, name)
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                f.seek(offsets.get(name, 0))
                out.append(f.read())
        except OSError:
            pass
    return "\n".join(out)


def llama_urls():
    """Where each llama role is served, from the resolvers the app uses.

    The draft role is HEVOLVE_DRAFT_LLM_URL, else the main server: the
    caption port is not a draft (get_local_draft_url's docstring, measured
    2026-09-05).  Asking from a script has the resolvers' side effects: this
    process's HEVOLVE_LOCAL_LLM_URL is set, and a loopback field of
    ~/.nunba/llama_config.json that differs from the URL a server answers on
    is rewritten to it."""
    return {'main': get_local_llm_url(), 'draft': get_local_draft_url()}


#: Why a run can need a role: the draft is this script's own gate from #720
#: (reuse short-circuited on the busy guard without it).
_ROLE_NOTES = {
    'draft': "reuse needs the draft role answering (see #720). Without it "
             "reuse short-circuits on the busy guard and this run proves "
             "nothing.",
}


def preflight(required=('draft',)):
    """The app and the llama roles answer, asked through core.health_probe,
    the one "is it up" probe.  `required` names the roles this run cannot do
    without; a role no resolver names fails rather than passing unchecked.
    Each server is asked once, even when it serves both roles.  The one
    preflight for both live scripts (agent_tool_harness passes
    required=('main',))."""
    print("== preflight ==")
    app = probe_nunba_flask()
    if app.get('status') != 'up':
        print("  app        : port %s %s %s" % (
            app.get('port'), app.get('status'), app.get('error', '')))
        return False
    print("  app        : port %s up" % app.get('port'))
    urls = llama_urls()
    status = {}
    for url in dict.fromkeys(urls.values()):
        status[url] = probe_llm(url=url).get('status')
        roles = [r for r, u in urls.items() if u == url]
        optional = '' if status[url] == 'up' or set(roles) & set(required) \
            else ' (optional here)'
        print("  llama %-10s: %s %s%s" % ('+'.join(roles), url, status[url], optional))
    ok = True
    for role in required:
        if status.get(urls.get(role)) != 'up':
            ok = False
            if role in _ROLE_NOTES:
                print("     ->", _ROLE_NOTES[role])
            elif role not in urls:
                print("     -> no resolver names a role %r" % role)
    return ok


def _is_standby(reply):
    """True if `reply` is the dispatcher's standby placeholder, not an answer.

    Imported from the dispatcher rather than copied, so it cannot drift from
    the string the product actually emits.
    """
    try:
        from integrations.agent_engine.speculative_dispatcher import (
            _REFUSAL_STANDBY_REPLY as standby)
    except Exception:
        return False   # cannot compare - let the other assertions decide

    def norm(s):
        return str(s).strip().rstrip(".… ").casefold()

    return norm(reply) == norm(standby)


def check_create():
    try:
        return _check_create()
    except ProbeTimeout as e:
        print("  FAIL: create turn timed out ->", e)
        return False


def _check_create():
    print("\n== CREATE: a 'completed' config must carry actions (ec7af78a) ==")
    rid = "verify-create-%d" % int(time.time())
    before = log_offsets()
    r = post("/chat", {"text": "Build me an agent that reads a text file and "
                               "writes a one-line summary.",
                       "user_id": "verify", "create_agent": True,
                       "media_mode": "text", "request_id": rid})
    pid = r.get("prompt_id")
    print("  turn 1 ->", str(r.get("text"))[:90])
    if not pid:
        print("  FAIL: no prompt_id returned")
        return False
    for msg in ("Role: File Summarizer. Actions: 1) read the file, "
                "2) write a one-line summary, 3) save it.",
                "Yes, that is correct, proceed."):
        r = post("/chat", {"text": msg, "user_id": "verify", "create_agent": True,
                           "prompt_id": pid, "media_mode": "text", "request_id": rid})
        print("  turn   ->", str(r.get("text"))[:90])

    new = log_since(before)
    n_exc = new.count("Exception on /chat")
    last = str(r.get("text") or "")

    cfg_path = os.path.join(PROMPTS, "%s.json" % pid)
    if not os.path.exists(cfg_path):
        # "No config" is the FIXED behaviour only when the gate actually asked
        # for more detail.  It is ALSO what a crash, a timeout or a dead LLM
        # produces, so absence alone cannot be read as a pass - that is the
        # same mistake the reuse check made (see 0b274da9).
        if n_exc:
            print("  FAIL: no config and /chat raised %d time(s) - the turn "
                  "died, it did not decline to build" % n_exc)
            return False
        if _is_standby(last) or len(last.strip()) < 15:
            print("  FAIL: no config and no real ask either; last reply was "
                  "%r" % last[:80])
            return False
        print("  PASS: no config, and the gate asked for more detail instead "
              "of saving an empty agent - that is ec7af78a working")
        return True
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)
    flows = cfg.get("flows") or []
    n_actions = sum(len(fl.get("actions") or []) for fl in flows if isinstance(fl, dict))
    print("  saved status=%r  actions=%d" % (cfg.get("status"), n_actions))
    if str(cfg.get("status")).lower() == "completed" and n_actions == 0:
        print("  FAIL: still saving 'completed' with zero actions (the #718 defect)")
        return False
    print("  PASS: no completed-with-zero-actions config")
    return True


def check_reuse():
    try:
        return _check_reuse()
    except ProbeTimeout as e:
        print("  FAIL: reuse turn timed out ->", e)
        return False


def _check_reuse():
    print("\n== REUSE: reach the agent with no PydanticUserError (a4208301) ==")
    reusable = [n[:-len("_0_recipe.json")] for n in os.listdir(PROMPTS)
                if re.match(r"^\d+_0_recipe\.json$", n)]
    if not reusable:
        # Not a benign skip.  #718 IS "agents get saved without a flow recipe",
        # so zero reusable agents is the defect's own signature, and reporting
        # PASS here would certify a path that was never exercised.
        print("  FAIL: no agent has a _0_recipe.json, so reuse cannot be "
              "tested at all - that is #718's signature, not a clean box")
        return False
    pid = reusable[0]
    before = log_offsets()
    rid = "verify-reuse-%d" % int(time.time())
    r = None
    for attempt in range(6):
        r = post("/chat", {"text": "In one sentence, what is your purpose?",
                           "user_id": "verify", "prompt_id": int(pid),
                           "media_mode": "text", "request_id": rid})
        if r.get("error") != "local_llm_starting":
            break
        print("  attempt %d: local_llm_starting, retrying" % (attempt + 1))
    reply = str(r.get("text") or "")
    print("  agent %s ->" % pid, reply[:90])

    new = log_since(before)
    print("  new log bytes in this window:", len(new))
    n_pyd = new.count("PydanticUserError")
    n_exc = new.count("Exception on /chat")
    print("  PydanticUserError frames: %d ; /chat exceptions: %d" % (n_pyd, n_exc))
    if n_pyd:
        print("  FAIL: tool registration is still crashing (a4208301 not loaded)")
        return False
    if n_exc:
        print("  FAIL: /chat raised during this turn")
        return False
    if r.get("error") == "local_llm_starting":
        print("  FAIL: never got past the busy guard - is the draft role "
              "answering? (#720)")
        return False

    # Absence of a traceback is NOT an answer.  The dispatcher's documented
    # failure mode (speculative_dispatcher.py:1257) is that the user is left
    # holding the standby placeholder with nothing ever replacing it, so that
    # exact string must be rejected rather than counted as a reply.
    if _is_standby(reply):
        print("  FAIL: got the standby placeholder, not an answer "
              "(the real reply never arrived)")
        return False
    if len(reply.strip()) < 15:
        print("  FAIL: reply too short to be an answer: %r" % reply)
        return False
    print("  PASS: reuse answered, zero PydanticUserError, no /chat exception")
    return True


if __name__ == "__main__":
    if not preflight():
        print("\nPREFLIGHT FAILED - fix the above first; results would be meaningless.")
        sys.exit(1)
    results = {"create": check_create(), "reuse": check_reuse()}
    print("\n==== SUMMARY ====")
    for k, v in results.items():
        print("  %-7s %s" % (k, "PASS" if v else "FAIL"))
    sys.exit(0 if all(results.values()) else 1)
