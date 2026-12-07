"""reply_of: what the model reads for one call of a tool a test calls directly.

A tool whose call cannot be done raises core.tool_refusal.ToolRefused
(decision D1, design d2); the executor's one catch hands the model
str(refusal), the refusal's reply.  A test that calls a tool function
directly, not through the autogen executor, reads the same reply through
this helper: the tool's return, or the reply of the ToolRefused it raised.
Any other exception is NOT turned into text here: it propagates, so a test
never passes on an API error read as a refusal.
"""


def reply_of(tool, /, *args, **kwargs):
    """``tool(*args, **kwargs)``'s reply as the model reads it.  ``tool`` is
    positional-only, so a tool's own ``tool=`` keyword (the watcher
    handler's) reaches the tool."""
    from core.tool_refusal import ToolRefused
    try:
        return tool(*args, **kwargs)
    except ToolRefused as refused:
        return str(refused)


def as_the_model_reads(tool):
    """``tool`` answering what the model reads (reply_of on every call),
    keeping its name and signature for tests that register or inspect it."""
    import functools
    return functools.wraps(tool)(lambda *a, **k: reply_of(tool, *a, **k))


def says_what_to_do(reply):
    """Whether a failed reply says what was wrong and what to do: a text
    refusal built by core.tool_refusal.refuse (it carries REFUSAL_MARK), or
    a JSON refusal with a non-empty note.  The tests' reading of what
    core.tool_refusal.refusal_has_hint answered before design d2 deleted it
    (no production code read it once every refusal is a ToolRefused, whose
    problem and fix are required)."""
    import json
    from core.tool_refusal import NOTE_KEY, REFUSAL_MARK
    body = '' if reply is None else str(reply)
    if REFUSAL_MARK in body:
        return True
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    return isinstance(payload, dict) and bool(
        str(payload.get(NOTE_KEY) or '').strip())
