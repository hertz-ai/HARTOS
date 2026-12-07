"""When a failure that keeps repeating is worth a log line.

A check that runs every few seconds and keeps failing wrote one line each
time: VisionService's camera ask, every 2 s per socket, about 1,800 lines an
hour (review of 2f0c28a14).  The rule here: the first failure is logged in
full, then one summary line every ``every_s`` seconds saying how many more
there were, until the check works again.

    n = repeated_failure(('camera_wanted', user_id), 300)
    if n == 0:      # the first failure: log it in full
    elif n:         # n failures since the last line: log one summary
    # None: say nothing
    ...
    failure_cleared(('camera_wanted', user_id))   # it worked

log_repeated_failure writes those lines from inside the caller's except
block, at REPEATED_FAILURE_SUMMARY_S.  It is the one writer for vision's
repeating steps, the watcher matcher and the LiveKit peer-video hand-off
(review of 6fc2272a9: two hand-written copies and a silent ``pass``).

The state is one small entry per key that is failing now; a key that works
again is removed.
"""
import threading
import time
from typing import Hashable, Optional

#: While a repeating step keeps failing, one summary line this often, after
#: the first failure's own line (log_repeated_failure).
REPEATED_FAILURE_SUMMARY_S = 300.0

_lock = threading.Lock()
_failing = {}  # key -> [monotonic time of the last line, failures since it]


def repeated_failure(key: Hashable, every_s: float) -> Optional[int]:
    """Count one failure of ``key``.  Returns 0 for the first failure since
    the key last worked (log it in full), the number of failures since the
    last line once ``every_s`` seconds have passed (log one summary), and
    None otherwise (log nothing)."""
    now = time.monotonic()
    with _lock:
        state = _failing.get(key)
        if state is None:
            _failing[key] = [now, 0]
            return 0
        state[1] += 1
        if now - state[0] < every_s:
            return None
        count, state[0], state[1] = state[1], now, 0
        return count


def failure_cleared(key: Hashable) -> None:
    """``key`` worked: its next failure is a first one again."""
    with _lock:
        _failing.pop(key, None)


def log_repeated_failure(log, key: Hashable, error: BaseException,
                         failed: str, instead: str) -> None:
    """Log one failure of a step that repeats (a check every few seconds,
    a side step of every caption), on ``log``: the first with its reason
    and traceback, then one summary line every REPEATED_FAILURE_SUMMARY_S
    saying how many more there were and the last reason, while it keeps
    failing.  The caller calls failure_cleared(key) when the step works,
    so its next failure is logged in full again.  ``failed`` names what
    failed ("Screen capture failed"), ``instead`` what happens instead
    ("the tick is skipped")."""
    more = repeated_failure(key, REPEATED_FAILURE_SUMMARY_S)
    if more == 0:
        log.warning(f"{failed} ({type(error).__name__}: {error}); {instead}",
                    exc_info=error)
    elif more:
        log.warning(f"{failed} {more} more times, last with "
                    f"{type(error).__name__}: {error}; {instead}")
