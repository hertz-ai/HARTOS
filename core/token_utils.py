"""Canonical token-count helpers for LLM prompt budgeting.

Single source of truth — replaces inline tiktoken+fallback chains
that were duplicated in:

  * ``integrations.agent_engine.budget_gate.estimate_llm_cost_spark``
    — paid-model cost estimation (gpt-4o, claude-sonnet, etc.).
  * ``core.llm_outbound_logger`` (wire-layer hard left-trim) — local
    llama-server context-overflow guard.
  * ``hart_intelligence_entry`` (multiple sites, lines 1454, 4949,
    5187, 5234) — request/response token bookkeeping.  Pre-existing,
    not migrated in this commit; targeted for follow-up.

Two functions:
  - ``count_tokens_for_text(text, model=None)`` → int
  - ``count_tokens_for_messages(messages, model=None)`` → int

Both prefer the ``tiktoken`` library (accurate for GPT BPE; close enough
for Qwen / Llama-3 BPE since they share most byte-pair patterns).
Fallback to a fast approximation (``chars / 3.5 + 4 overhead/msg``)
when tiktoken is unavailable — the wire-layer chokepoint must work in
cx_Freeze bundles where adding deps is non-trivial; the fallback is
within ~15 % of the tiktoken result for English prose.

Encodings are cached per (model, encoding-name) so successive calls
don't pay the encoding-load cost (~10 ms for cl100k_base).

Within a ``counted_once`` block a text is encoded once: a turn
(core.llm_outbound_logger.with_llm_context), the seats' token limiter and
the wire trim each run in one, so the history they count again on every
call of a turn is encoded once per turn.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
from typing import Any, Callable, List, Optional

logger = logging.getLogger(__name__)

# Tokens per OpenAI message envelope (role + separator).  Matches
# OpenAI's published tokenizer accounting for chat completions.
_TOKENS_PER_MESSAGE_OVERHEAD = 4

# Fast-fallback approximation: avg chars per token across English /
# mixed multilingual content.  Empirical for Qwen and GPT BPE.
# Conservative on purpose — over-estimates by ~10-20 % so budgeting
# leaves headroom.
_CHARS_PER_TOKEN_FALLBACK = 3.5

# Cache the tiktoken encoding object per model.  Loading is ~10ms;
# encoding calls themselves are ~µs so the cache pays off after the
# first call.  ``None`` is a sentinel meaning "tried, tiktoken
# unavailable, use fallback for everything".
_ENC_CACHE: dict = {}
_TIKTOKEN_OK: Optional[bool] = None  # tri-state: None=untested, True/False=tested


def _get_encoding(model: Optional[str] = None):
    """Return a tiktoken encoding object or None if unavailable.

    Single cache for the whole process.  Defaults to ``cl100k_base``
    (GPT-4 / GPT-3.5 turbo's encoding) when no model name is supplied
    or the model is unknown to tiktoken — that's the closest commonly-
    available BPE to what Qwen and Llama use.

    When tiktoken cannot load, that is said once, with its traceback, and
    every count in the process is the approximation from then on.  A model
    name tiktoken does not map logs one debug line, once per name.
    """
    global _TIKTOKEN_OK
    if _TIKTOKEN_OK is False:
        return None
    cache_key = model or '__default__'
    if cache_key in _ENC_CACHE:
        return _ENC_CACHE[cache_key]
    try:
        import tiktoken
        _TIKTOKEN_OK = True
        try:
            enc = tiktoken.encoding_for_model(model) if model else None
        except Exception as e:
            # Expected: tiktoken maps OpenAI's model names only, so any other
            # model is counted as cl100k_base.  Once per name: the encoding
            # is cached under it.
            logger.debug("token count: tiktoken has no encoding for model %r "
                         "(%s); cl100k_base counts it", model, type(e).__name__)
            enc = None
        if enc is None:
            enc = tiktoken.get_encoding('cl100k_base')
        _ENC_CACHE[cache_key] = enc
        return enc
    except Exception:
        logger.warning("token count: tiktoken could not load; every count in "
                       "this process is an approximation", exc_info=True)
        _TIKTOKEN_OK = False
        return None


#: The counts the running counted_once block keeps, None outside one.
_counted_var: 'contextvars.ContextVar[Optional[dict]]' = contextvars.ContextVar(
    'token_utils_counted', default=None)


@contextlib.contextmanager
def counted_once(memo: Optional[dict] = None):
    """Within the block, a text one counter has counted is not counted
    again by it (count_once): count_tokens_for_text's counts, by encoding.

    ``memo`` is the dict that keeps them.  Without one, the block uses the
    enclosing block's, else a dict of its own that goes with the block, so
    a fit run inside a turn shares the turn's counts and one run outside a
    turn still counts each of its texts once.

    A count never changes, only how often a text is encoded.  The memo
    holds each count under its counter's name and a 16-byte BLAKE2b digest
    of the text, never the text."""
    if memo is None:
        memo = _counted_var.get()
        if memo is None:
            memo = {}
    token = _counted_var.set(memo)
    try:
        yield memo
    finally:
        _counted_var.reset(token)


def count_once(text: str, counter: str, count: Callable[[str], int]) -> int:
    """``count(text)``, taken once per ``text`` and ``counter`` inside a
    counted_once block, every time outside one.  ``counter`` names whose
    numbers they are, so two counters that count a text differently never
    answer for each other (core.llm_outbound_logger's TokenLimiter.get_logs
    keeps autogen's own counts apart from these)."""
    memo = _counted_var.get()
    if memo is None:
        return count(text)
    seen = memo.get(counter)
    if seen is None:
        seen = memo.setdefault(counter, {})
    key = hashlib.blake2b(text.encode('utf-8', 'surrogatepass'),
                          digest_size=16).digest()
    n = seen.get(key)
    if n is None:
        n = seen[key] = count(text)
    return n


def _encoded_tokens(enc, s: str) -> int:
    """``s``'s token count under ``enc``, the approximation when ``enc`` is
    None or cannot encode it."""
    if enc is not None:
        try:
            return len(enc.encode(s))
        except Exception as e:
            # Expected: tiktoken refuses a text that holds a special-token
            # string.  The length and the error only, never the text.
            logger.debug("token count: the encoder refused a %d-char text "
                         "(%s); the approximation counts it",
                         len(s), type(e).__name__)
    return max(0, int(len(s) / _CHARS_PER_TOKEN_FALLBACK))


def count_tokens_for_text(text: Any, model: Optional[str] = None) -> int:
    """Count tokens in a single text blob.  Always returns a non-
    negative int; never raises.  Empty / None → 0.  Inside a
    counted_once block each text is encoded once per encoding.
    """
    if not text:
        return 0
    s = text if isinstance(text, str) else str(text)
    enc = _get_encoding(model)
    name = getattr(enc, 'name', None) if enc is not None else None
    if not name:
        return _encoded_tokens(enc, s)
    return count_once(s, name, lambda t: _encoded_tokens(enc, t))


def _content_to_text(content: Any) -> str:
    """OpenAI message ``content`` can be str OR list-of-parts
    (multimodal).  Extract the text portion only — image parts are
    sent as URL refs (tiny) and don't contribute meaningfully to
    prompt-budget pressure.
    """
    if content is None:
        return ''
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ''.join(
            (p.get('text', '') or '') for p in content
            if isinstance(p, dict) and p.get('type') == 'text'
        )
    return str(content)


def count_tokens_for_messages(messages: List[dict],
                              model: Optional[str] = None) -> int:
    """Count tokens for an OpenAI chat-completions ``messages`` array.

    Includes the per-message envelope overhead (4 tokens) plus any
    ``tool_calls`` / ``function_call`` / ``name`` fields that serialize
    into the prompt.  Multimodal-aware (skips image URL bulk).
    """
    total = 0
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        text = _content_to_text(m.get('content'))
        for extra_key in ('tool_calls', 'function_call', 'name'):
            v = m.get(extra_key)
            if v:
                text += json.dumps(v) if not isinstance(v, str) else v
        total += count_tokens_for_text(text, model) + _TOKENS_PER_MESSAGE_OVERHEAD
    return total


# ─── Bounding text to a budget ───────────────────────────────────────────
# One home for cutting text, so the caps agree: the #104 review found two
# storage caps on one constant that disagreed on whether a cut row says so.


def with_short_forms(text: str, forms, fits: Callable[[str], bool]) -> str:
    """``text`` with its long blocks swapped for their short forms, one by one
    in the order given, until ``fits(text)``.

    ``forms`` is (full, short) pairs.  Nothing else of the text changes, so
    it may still not fit when every form is short: the caller decides what
    that means.  Used by the goal prompts (goal_manager._fit_to_served_window)
    and a saved agent's prompt (reuse_recipe.create_agents_for_user)."""
    for full, short in forms:
        if fits(text):
            break
        text = text.replace(full, short)
    return text


def bound_text(text: Any, max_chars: int, mark: str = ' ...[cut]') -> str:
    """``text`` cut to at most ``max_chars`` characters, keeping the head.

    A cut text ends with ``mark``, and the result, mark included, never
    exceeds ``max_chars``, so ``len(t) > max_chars`` finds text that was
    never bounded. ``None`` becomes ``'None'``, as the f-string reads this
    replaced produced.
    """
    s = text if isinstance(text, str) else str(text)
    if len(s) <= max_chars:
        return s
    mark = mark[:max(0, max_chars)]
    return s[:max(0, max_chars - len(mark))] + mark


def truncate_text_to_tokens(text: str, max_tokens: int,
                            model: Optional[str] = None) -> str:
    """``text`` cut to at most ``max_tokens`` tokens, keeping the head."""
    if max_tokens <= 0 or not text:
        return ''
    enc = _get_encoding(model)
    if enc is not None:
        try:
            ids = enc.encode(text)
            return text if len(ids) <= max_tokens else enc.decode(ids[:max_tokens])
        except Exception as e:
            logger.debug("token cut: the encoder refused a %d-char text "
                         "(%s); the approximation cuts it",
                         len(text), type(e).__name__)
    return text[:int(max_tokens * _CHARS_PER_TOKEN_FALLBACK)]


def fit_texts_to_token_budget(texts: List[Any], budget: int,
                              model: Optional[str] = None,
                              mark=None) -> List[str]:
    """Cut ``texts`` so that together they fit ``budget`` tokens.

    Left as they are when they already fit. Otherwise the budget is shared:
    a text shorter than an equal share keeps all of it, and the longer ones
    split what is left equally. For the results of one bundled tool call,
    which count as one message against the context limiter, so a result is
    cut only by what shares its message, never by the bundling alone (#104
    review: an even split cut a search result from 840 to 500 tokens inside
    a bundle that fit).

    ``mark``, when given, is called with a text that is cut and returns what
    ends the cut (a pointer to the whole, or a plain mark); the mark is paid
    for out of that text's own share.  Without it a cut text just ends.
    """
    texts = [t if isinstance(t, str) else str(t) for t in texts]
    counts = [count_tokens_for_text(t, model) for t in texts]
    if sum(counts) <= budget:
        return texts
    caps = [0] * len(texts)
    remaining, left = max(0, budget), len(texts)
    for i in sorted(range(len(texts)), key=lambda j: counts[j]):
        caps[i] = min(counts[i], remaining // left)
        remaining -= caps[i]
        left -= 1
    out = []
    for i, t in enumerate(texts):
        if caps[i] >= counts[i]:
            out.append(t)
        elif mark is None:
            out.append(truncate_text_to_tokens(t, caps[i], model))
        else:
            end = mark(t)
            keep = max(0, caps[i] - count_tokens_for_text(end, model))
            out.append(truncate_text_to_tokens(t, keep, model) + end)
    return out
