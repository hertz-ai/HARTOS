"""
Singleton event loop management.

Replaces repeated `asyncio.new_event_loop()` calls (7+ across codebase)
with a single reusable event loop.

Before: Each async call creates a new event loop, causing resource leaks.
After:  One event loop per thread, properly managed.
"""

import asyncio
import sys
import threading
import logging

logger = logging.getLogger('hevolve_core')

_thread_loops = threading.local()


def use_selector_loop_policy() -> None:
    """Make every asyncio loop this process creates a selector loop (Windows).

    Every entry calls this before its first loop: Nunba's app.py and main.py
    before they start the :5000 server, hart_intelligence_entry at import.

    Why: on the Windows Proactor loop, one accept that fails ends the whole
    listener.  CPython 3.12 proactor_events._start_serving closes the
    LISTENING socket on any OSError from an accept, and a client that resets
    before the accept finishes gives WinError 64.  Live on 2026-12-18 that
    left Nunba's :5000 closed for 70 minutes while its server thread kept
    running (tests/unit/test_the_server_keeps_listening_after_resets.py
    replays it).  The selector loop keeps listening; Windows drops a
    connection that resets before the accept without telling it, so nothing
    is logged.

    Cost:
    - asyncio subprocesses raise NotImplementedError on a Windows selector
      loop.  That was already true after hart_intelligence_entry was
      imported; web_crawler catches it when the browser cannot start.
    - select() on Windows holds at most 512 sockets, so one loop serves
      about 510 open connections at once; past that the loop dies (measured
      by the review: 505 held clients served, 515 not; with Hypercorn and
      600 held clients :5000 stopped answering).  The Proactor loop had no
      such limit, but it died on the first reset accept.  The app holds
      about 15 connections in normal use.

    The old reason for this policy, "autobahn never joins on Proactor", is
    not the reason now: the review saw autobahn join on a Proactor loop.

    Calling it again keeps the policy object the first call set, so loops
    already handed out stay bound to it.  Off Windows it does nothing.
    """
    if sys.platform != 'win32':
        return
    if isinstance(asyncio.get_event_loop_policy(),
                  asyncio.WindowsSelectorEventLoopPolicy):
        return
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def get_or_create_event_loop() -> asyncio.AbstractEventLoop:
    """
    Get or create an event loop for the current thread.
    Reuses existing loops instead of creating new ones each time.
    """
    # Check for thread-local loop first
    loop = getattr(_thread_loops, 'loop', None)
    if loop is not None and not loop.is_closed():
        return loop

    # Try to get existing loop
    try:
        loop = asyncio.get_event_loop()
        if not loop.is_closed():
            _thread_loops.loop = loop
            return loop
    except RuntimeError:
        pass

    # Create new loop for this thread
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _thread_loops.loop = loop
    logger.debug(f"Created new event loop for thread {threading.current_thread().name}")
    return loop


def run_async(coro):
    """
    Run an async coroutine from synchronous code.
    Uses the singleton event loop for the current thread.
    """
    loop = get_or_create_event_loop()
    return loop.run_until_complete(coro)
