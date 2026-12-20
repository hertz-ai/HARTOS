"""A server started on the process's loop keeps listening after clients reset.

Live 2026-12-18 (installed Nunba, build #57): at 21:31 IST one accept on :5000
failed with WinError 64, a client that reset before the accept finished.  The
Proactor loop serving :5000 then closed its LISTENING socket for good (CPython
3.12 proactor_events._start_serving closes it on any accept OSError).  Every
caption save and every page call failed with 10061 until the restart 70
minutes later, while the server thread kept logging as if nothing happened.

HARTOS already meant every loop in the process to be a selector loop (the
policy lines at the top of hart_intelligence_entry), but Nunba started its
server before that module was imported, so :5000 got the default Proactor
loop.  core.event_loop.use_selector_loop_policy() is the one home of that
choice, and every entry calls it before its first loop.

Each case runs in a fresh interpreter: the policy is process state, and this
test process has already imported modules that set it.
"""
import os
import subprocess
import sys
import textwrap

import pytest

_HARTOS_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

# The live recipe: the loop is busy while two clients connect and reset
# (SO_LINGER 0), then a fresh client asks for one byte back.  Started the way
# Nunba's app.py starts :5000, with asyncio.run on the policy's loop.
_SERVE_AFTER_RESETS = textwrap.dedent('''
    import asyncio, socket, struct, sys, time

    asyncio.set_event_loop_policy(None)          # the interpreter's default
    if sys.argv[1] == 'entry':
        from core.event_loop import use_selector_loop_policy
        use_selector_loop_policy()

    def reset_clients(port, n):
        for _ in range(n):
            c = socket.socket()
            c.settimeout(2)
            try:
                c.connect(('127.0.0.1', port))
            except OSError:
                c.close()
                continue
            c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                         struct.pack('hh', 1, 0))
            c.close()

    async def echo(reader, writer):
        try:
            writer.write(await reader.read(1))
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    async def main():
        server = await asyncio.start_server(echo, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]

        def busy():
            reset_clients(port, 2)
            time.sleep(0.3)

        asyncio.get_running_loop().call_soon(busy)
        await asyncio.sleep(1.0)
        try:
            r, w = await asyncio.wait_for(
                asyncio.open_connection('127.0.0.1', port), 5)
            w.write(b'x')
            await w.drain()
            served = (await asyncio.wait_for(r.read(1), 5)) == b'x'
            w.close()
        except (OSError, asyncio.TimeoutError):
            served = False
        server.close()
        print('LOOP', type(asyncio.get_running_loop()).__name__)
        print('SERVED', served)

    asyncio.run(main())
''')

_POLICY_AFTER_CALLS = textwrap.dedent('''
    import asyncio, sys

    asyncio.set_event_loop_policy(None)
    if sys.argv[1] == 'elsewhere':
        sys.platform = 'linux'
    from core.event_loop import use_selector_loop_policy
    use_selector_loop_policy()
    first = asyncio.get_event_loop_policy()
    use_selector_loop_policy()
    second = asyncio.get_event_loop_policy()
    print('POLICY', type(first).__name__)
    print('SAME', first is second)
''')


def _run(script, mode):
    out = subprocess.run(
        [sys.executable, '-c', script, mode], cwd=_HARTOS_ROOT,
        capture_output=True, text=True, timeout=60)
    lines = dict(line.split(' ', 1) for line in out.stdout.splitlines()
                 if ' ' in line)
    return out, lines


def _why(out):
    return f'rc={out.returncode}\nstdout:\n{out.stdout}\nstderr:\n{out.stderr[-2000:]}'


windows_only = pytest.mark.skipif(
    sys.platform != 'win32', reason='the Proactor loop exists only on Windows')


@windows_only
def test_the_default_windows_loop_loses_its_listener_to_two_resets():
    """The recipe is real: without the call, the listener dies as it did live.

    If a later CPython stops closing the listener on an accept error, this
    fails, and the call is no longer what keeps :5000 alive.
    """
    out, got = _run(_SERVE_AFTER_RESETS, 'default')
    assert got.get('LOOP') == 'ProactorEventLoop', _why(out)
    assert got.get('SERVED') == 'False', _why(out)


@windows_only
def test_a_server_on_the_entry_loop_keeps_listening_after_two_resets():
    out, got = _run(_SERVE_AFTER_RESETS, 'entry')
    assert got.get('SERVED') == 'True', _why(out)


@windows_only
def test_a_second_call_keeps_the_policy_the_first_one_set():
    """hart_intelligence_entry calls it again after Nunba's entry has; a new
    policy object would drop the loop the first one gave the main thread."""
    out, got = _run(_POLICY_AFTER_CALLS, 'win32')
    assert got.get('POLICY') == 'WindowsSelectorEventLoopPolicy', _why(out)
    assert got.get('SAME') == 'True', _why(out)


def test_off_windows_the_policy_is_left_alone():
    out, got = _run(_POLICY_AFTER_CALLS, 'elsewhere')
    assert got.get('POLICY') not in (None, 'WindowsSelectorEventLoopPolicy'), _why(out)
    assert got.get('SAME') == 'True', _why(out)
