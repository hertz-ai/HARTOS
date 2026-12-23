"""Module-level constants shared across HARTOS.

This file is the single source of truth for literal values that were
previously hardcoded in multiple modules. Before this file existed the
channel registry, flask integration, dynamic agent registry, test
fixtures, and example scripts each carried their own copy of
``10077`` / ``8888`` with no mechanism to keep them in sync.

Import from here instead of repeating literals:

    from core.constants import DEFAULT_USER_ID, DEFAULT_PROMPT_ID

Why these specific values:
    DEFAULT_USER_ID = 10077 — the guest/unauthenticated Hevolve user
        account used by channel adapters, test fixtures, and
        standalone entry points that haven't resolved a real user yet.
        Any real user_id comes from UserChannelBinding resolution,
        JWT auth, or the frontend session — the default only fires
        when every other source is empty.
    DEFAULT_PROMPT_ID = 8888 — the pre-registered default agent prompt
        that serves generic chat when no custom agent_id is provided.
        Tests and the channel fallback path both point here so a
        brand-new install answers chat requests out of the box.
"""

DEFAULT_USER_ID: int = 10077
DEFAULT_PROMPT_ID: int = 8888


# ──────────────────────────────────────────────────────────────────────
# AutoGen MessageTokenLimiter budget — single source of truth.
#
# Previously hardcoded as `max_tokens=3500` in 4 sites:
#   create_recipe.py:907       — recipe-create context_handling
#   reuse_recipe.py:1245       — reuse_recipe context_handling
#   reuse_recipe.py:2279       — reuse_recipe alternate path
#   reuse_recipe.py:2896       — reuse_recipe alternate path
#
# Why 2500 (was 3500): live evidence 2026-05-20, llama_server_8082.log
# showed 477 "Context size has been exceeded" errors.  The autogen
# transform clips messages to max_tokens, but the system prompt and
# tool descriptions are appended AFTER the transform — typical
# overhead ~3000-4000 tokens.  With max_tokens=3500 the total prompt
# reaches ~7000+ tokens; under 4-slot concurrency on a 12288 n_ctx
# llama-server, overlap of 2-3 active large prompts exhausts the
# slot pool's effective context budget and llama returns the 400.
# Lowering to 2500 leaves ~6000-7000 tokens total prompt size,
# comfortable headroom for concurrent slots.  Quality impact is
# negligible: 2500 tokens is still ~3-4 messages of dense history,
# more than enough for the next-step reasoning autogen does.  If
# quality regresses, raise back to 3000; never above 3500 without
# a corresponding n_ctx bump on llama-server side.
#
# Tighter sites kept as-is:
#   reuse_recipe.py:818  select_speaker (max_tokens=3000) — speaker-
#       selection prompts are smaller by design.  Already tight.
AUTOGEN_MESSAGE_TOKEN_BUDGET: int = 2500
AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE: int = 1000  # individual message cap, unchanged
AUTOGEN_HISTORY_LIMIT: int = 50                  # message-count limit, unchanged

# ──────────────────────────────────────────────────────────────────────
# Wire-layer trim budget (llm_outbound_logger.py hard left-trim).
# Different scope from AUTOGEN_*: those soft-limit per-agent autogen
# message history; THESE hard-clip the actual bytes sent to llama-server
# so the request never exceeds (n_ctx / num_slots) - max_tokens - safety.
# The wire layer catches autogen + langchain + raw openai SDK uniformly
# (they all funnel through httpx) — the only place we can guarantee
# zero context-overflow 500s across all frameworks.
#
# Env overrides — THE COMPLETE SET.  There are exactly two, they are owned by
# core.llama_geometry, and that module is the only writer and the only reader:
#
#   HEVOLVE_LLAMA_CTX_SIZE  — n_ctx on llama-server.  core.llama_geometry
#                              .CTX_SIZE_ENV; published by publish_geometry()
#                              on the line above the --ctx-size it hands the
#                              process, read by ctx_size_from_env() and by
#                              _get_budget_per_slot() below.
#   HEVOLVE_LLAMA_SLOTS     — concurrent slots (n_ctx is partitioned across
#                              slots under kv_unified).  Same publisher.
#
# "Must match the --ctx-size cmdline" was written here as a DECLARATION and
# nothing enforced it, which is how the fragmentation below survived until
# 2026-09-22:
#
#   * integrations/service_tools/model_lifecycle.py read HEVOLVE_LLM_CTX_SIZE
#     — one word different, no writer anywhere in either repo — so that spawn
#     always took its 8192 literal.
#   * integrations/service_tools/llamacpp_manager.py carried a private ladder
#     (10240/8192/4096/2048) that could produce a value no other component
#     could.
#   * integrations/vision/lightweight_backend.py had the literal 512 twice.
#
# Three ladders and two names for one number, while the wire trimmer budgets
# against exactly one of them.  Now: one table (core.llama_geometry.CTX_TIERS),
# one cap (LLAMA_CTX_SIZE_DEFAULT, read via ctx_cap()), one name, and
# tests/unit/test_source_guard_one_ctx_size_authority.py fails the build if a
# second of any of them appears in either repo.
#
# NOT in that set: HART_LLM_CTX_SIZE.  It is the systemd/Nix DEPLOY spelling
# (deploy/linux/systemd/hart-llm.service expands it in ExecStart;
# nixos/modules/hart-llm.nix defaults it), pinned to LLAMA_CTX_SIZE_DEFAULT by
# tests/unit/test_source_guard_llama_ctx_size_agrees.py.  systemd expands it
# before any Python exists, so no Python reads it — renaming it would instead
# silently break every deployed /etc/hart/hart.env, which is the failure mode
# that guard was written for.  The invariant that keeps it from becoming a
# second LIVE name is "no Python reader", and that is asserted.
LLAMA_CTX_SIZE_DEFAULT: int = 12288
LLAMA_SLOTS_DEFAULT: int = 1
# headroom under the budget.  MUST cover the tokens llama-server ADDS when it
# renders the Qwen chat template that count_tokens_for_messages never sees:
# per-message <|im_start|>{role}\n ... <|im_end|>\n wrapping (~4-8 tok/msg over
# ~40-msg reuse group chats) plus the tool/system block framing.  MEASURED LIVE
# 2026-09-03: a reuse body the wire-trim passed as fitting its 9984 budget was
# billed n_prompt_tokens=12567 by llama-server (400 exceed_context_size) — a
# 2583-token gap the old 256 margin could not absorb, so the "zero-tolerance
# overflow" guard let it through and the reuse turn died.  The body's raw
# content tokenized to only 10421 (real /tokenize), so this is template-render
# overhead, NOT a tokenizer under-count.  Reserve enough to cover it with head-
# room; the cost is a slightly shorter trimmed history, which autogen tolerates.
WIRE_TRIM_SAFETY_MARGIN_TOKENS: int = 2816       # 256 base + ~2560 template-render reserve
# Put where the wire trim elided the MIDDLE of a message (head and tail kept:
# core.llm_outbound_logger.ContextFit.truncate_msg_content).
WIRE_TRIM_MARKER: str = '\n...[truncated middle]...\n'
# Where a REUSE dispatch turn's head (the action marker and the user's words)
# ends and its recipe steps begin.  Written by
# reuse_recipe._build_reuse_action_message; read by the wire trim, which
# keeps everything before it whole and elides only inside the steps (live
# 2026-09-27, liveprobe_reuse_1: a fixed half/half cut lost the middle of
# the user's words).
ACTION_STEPS_SEPARATOR: str = '\n follow these steps: '
# The line that opens an order's results: what the actions it depends on
# returned (hartos.helper_ledger.order_with_results), after a blank line,
# behind the order's head and the person's words and before
# ACTION_STEPS_SEPARATOR.  Read by shared_history._persons_words_in_step_line,
# which ends the person's words there.
ORDER_RESULTS_LABEL: str = 'Results of the actions this one uses:'
# What the trace bank saves for an action that ran no tool
# (create_recipe's banker).  It is a record for the file, not a step: REUSE
# shows the model no step for it (reuse_recipe._saved_action_without_values).
# Shown as a step, "action completed" told the local 4B the reply was already
# done (live 2026-11-28 12:36:59, agent 13: "The action is complete." and a
# get_user_id call on a plain "Respond to user").  Saved recipes hold this
# text, so it never changes.
NO_TOOL_STEP_RECORD: str = 'no-op: action completed without tool execution'
# How every REUSE dispatch turn begins ("Perform this action -> Action #N:").
# Written by reuse_recipe._build_reuse_action_message, whose module keeps the
# same literal as _REUSE_ACTION_MESSAGE_PREFIX (its extract-and-exec tests need
# its constants literal; tests/unit/test_wire_trim_keeps_the_newest_order.py
# pins the two equal).  Read by the wire trim to find the NEWEST order in a
# user turn the ROLE-ORDER-GUARD merged from several (ContextFit.keep_head_cut).
ACTION_DISPATCH_PREFIX: str = 'Perform this action -> Action #'
# How the app's line on an open-mic turn begins: the last paragraph of that
# turn's seed, which says when stay_silent fits.  Written by reuse_recipe
# (_REUSE_OPEN_MIC_LINE, a literal there for the same reason as above;
# tests/unit/test_a_cut_keeps_the_open_mic_line.py pins the two equal).  Read
# by ContextFit.must_keep_tail, so no cut takes the line (#407b).
OPEN_MIC_LINE_LEAD: str = (
    'About this turn (from the app, not their words): the always-on microphone ')
# The seats a person's words arrive from in a group chat: CREATE's user proxy
# (create_recipe.create_agents, 'UserProxy') and REUSE's ('User').  In a native
# group log every seat's text is role 'user', so the role alone never says it
# came from the person.  Here, not in hartos, so the wire trim
# (core.llm_outbound_logger._task_turn) reads it with no hartos import
# (74668cc85); hartos.lifecycle_hooks reads it from here.
PERSON_SEATS: frozenset = frozenset({'UserProxy', 'User'})
# The control token autogen agents emit to end a round: the literal the
# UserProxyAgents carry as ``default_auto_reply``.  One name for the
# termination check (hartos.helper._is_terminate_msg) and the
# ROLE-ORDER-GUARD's rule that drops a consumed one
# (core.llm_outbound_logger.ContextFit.role_order_runs), so the two agree by
# construction.  Here, not in hartos, so that rule reads it with no hartos
# import.
TERMINATE_TOKEN: str = 'TERMINATE'
# The group chat's control seats, the same names in CREATE and REUSE: the seat
# that steers the Assistant (its dispatches, re-steers and the "write the
# answer now" steer) and the seat that judges it.  What either writes is
# pipeline text, never the agent's words to the person and never its
# thinking (2026-12-01, request bf716210: the StatusVerifier wrote the reply
# JSON and it reached the person as a "Thinking" bubble).  REUSE's reply
# filter reads the two parts (reuse_recipe._REUSE_STEER_INITIATOR_NAMES,
# _REUSE_VERIFIER_SEATS); the thinking publisher
# (create_recipe.publish_agent_thought) reads the whole.
STEERING_SEATS: tuple = ('ChatInstructor',)
VERIFIER_SEATS: tuple = ('StatusVerifier',)
CONTROL_SEATS: frozenset = frozenset(STEERING_SEATS + VERIFIER_SEATS)
# Seed injected at the wire when an outbound body carries no role='user'
# turn.  llama-server's Qwen3 chat template raises a hard 500 "No user
# query found in messages." whenever the messages array reaches it without
# a user turn (a role='tool' result does NOT satisfy it).  The text is a
# neutral continuation directive so the model still advances the task.
WIRE_USER_SEED_TEXT: str = (
    'Please continue with the current task and produce the final result now.')


# ──────────────────────────────────────────────────────────────────────
# HIVE_DEPTH — maximum hop count for any cross-host task / hivemind /
# federation propagation.
#
# The Hevolve topology is a strict 3-level pyramid:
#     flat (desktop)  →  regional (edge)  →  central (cloud)
# A task submitted on a flat node may hop up to regional and up to
# central (2 hops = 3 levels).  Any propagation deeper is either a bug
# (cycle) or an attempt to fan out beyond the published topology, and
# the coordinator must reject it.
#
# Single source of truth — consumed by:
#   - integrations.distributed_agent.task_coordinator.submit_goal
#     (stamps initial hop=0, rejects context['hop'] > HIVE_DEPTH)
#   - integrations.distributed_agent.worker_loop (before re-dispatching
#     a claimed task to a deeper hive layer)
#
# Keep in sync with security.key_delegation.get_node_tier() which also
# enumerates the same three tiers.
# ──────────────────────────────────────────────────────────────────────
HIVE_DEPTH: int = 3


# ──────────────────────────────────────────────────────────────────────
# HIVE_WORKER_CAPABILITIES — the complete vocabulary of capability names
# a worker node can advertise.
#
# A distributed task carries context['capabilities_required']; a worker
# claims it only when one of ITS capabilities appears in that list
# (task_coordinator.claim_next_task).  So a requirement naming anything
# outside this set can never be satisfied by any node in the fleet, and
# the task sits PENDING forever.
#
# This is a DIFFERENT vocabulary from goal_type (marketing, hive_growth,
# hive_training, autoresearch, robot, …).  The two overlap by accident on
# five words, which is exactly why writing a goal_type into the capability
# field looked correct for years: a 'marketing' goal matched, while a
# 'hive_growth' goal produced an unclaimable task.  Measured on central
# 2026-09-03 — three hive goals re-dispatched every 30s since 09-01 with
# every one of their tasks unclaimable.
#
# Single source of truth — consumed by:
#   - integrations.distributed_agent.worker_loop._detect_capabilities
#     (what this node advertises)
#   - integrations.agent_engine.dispatch._decompose_goal
#     (what a task is allowed to demand)
# ──────────────────────────────────────────────────────────────────────
HIVE_WORKER_BASE_CAPABILITIES = ('marketing', 'news', 'finance', 'revenue')
HIVE_WORKER_TIERED_CAPABILITIES = (
    'coding', 'ip_protection', 'provision', 'vision')
HIVE_WORKER_CAPABILITIES = frozenset(
    HIVE_WORKER_BASE_CAPABILITIES + HIVE_WORKER_TIERED_CAPABILITIES)


# ISO 639-1 → language name mapping.
# Used by hart_intelligence_entry (system prompt), speculative_dispatcher
# (draft language prompt), and _persist_language (validation).
SUPPORTED_LANG_DICT = {
    "ar": "Arabic", "bg": "Bulgarian", "zh": "Chinese",
    "zh-cn": "Chinese (Simplified)", "nl": "Dutch", "fi": "Finnish",
    "fr": "French", "de": "German", "el": "Greek", "he": "Hebrew",
    "hu": "Hungarian", "is": "Icelandic", "id": "Indonesian",
    "ko": "Korean", "lv": "Latvian", "ms": "Malay", "fa": "Persian",
    "pl": "Polish", "pt": "Portuguese", "ro": "Romanian", "ru": "Russian",
    "es": "Spanish", "sw": "Swahili", "sv": "Swedish", "th": "Thai",
    "tr": "Turkish", "uk": "Ukrainian", "ur": "Urdu", "vi": "Vietnamese",
    "cy": "Welsh", "hi": "Hindi", "bn": "Bengali", "ta": "Tamil",
    "pa": "Punjabi", "gu": "Gujarati", "kn": "Kannada", "te": "Telugu",
    "mr": "Marathi", "ml": "Malayalam", "en": "English",
    # Indian English — Indic-accented variant.  Code preserved (NOT
    # collapsed by `_normalize_lang` the way en-US is) because Nunba's
    # TTS preference for en-IN routes to Indic Parler (ai4bharat,
    # trained on All India Radio + Indic corpora) at position 1, while
    # plain `en` keeps the chatterbox-first American/expressive ladder.
    # See `Nunba/tts/tts_engine.py:_FALLBACK_LANG_ENGINE_PREFERENCE`.
    "en-IN": "English (Indian)",
    "ja": "Japanese", "it": "Italian", "ne": "Nepali", "si": "Sinhala",
    "or": "Odia", "as": "Assamese", "sd": "Sindhi", "ks": "Kashmiri",
    "doi": "Dogri", "mni": "Manipuri", "sa": "Sanskrit", "kok": "Konkani",
    "mai": "Maithili", "brx": "Bodo", "sat": "Santali",
    # SEA Brahmi-derived scripts — added for NON_LATIN_SCRIPT_LANGS
    # membership so the sub-1B draft-skip gate recognises them.
    "km": "Khmer", "lo": "Lao", "my": "Burmese",
    # Cyrillic / Greek — weaker but non-zero 0.8B coverage; listed so
    # NON_LATIN_SCRIPT_LANGS assertion passes.
    "sr": "Serbian",
}


# Indic-language ISO 639-1 codes (Brahmi-family scripts + Urdu/Sindhi
# in Perso-Arabic).  Subset used by TTS routing (Indic Parler) and by
# NON_LATIN_SCRIPT_LANGS below.  Single source for any code that needs
# "is this an Indic language?" — previously duplicated as _INDIC_LANGS
# in tts/tts_engine.py.
INDIC_LANGS = frozenset({
    "as", "bn", "brx", "doi", "gu", "hi", "kn", "kok", "mai",
    "ml", "mni", "mr", "ne", "or", "pa", "sa", "sat", "sd", "ta",
    "te", "ur",
})


# ISO 639-1 codes where sub-1B LLMs (the Qwen3.5-0.8B-class draft
# model) produce Latin-transliterated output ("Vanakkam" instead of
# native Tamil script) due to weak Unicode-script tokenizer coverage.
#
# Single source of truth — consumed by:
#   - integrations.agent_engine.speculative_dispatcher
#     (dispatch_draft_first skip-gate at runtime)
#   - integrations.service_tools.model_lifecycle
#     (on_lang_change subscriber — evicts draft on switch TO these)
#
# Derived from INDIC_LANGS plus the other non-Latin script families.
# Do NOT inline a duplicate frozenset anywhere else — import this.
NON_LATIN_SCRIPT_LANGS = INDIC_LANGS | frozenset({
    # CJK
    "zh", "ja", "ko",
    # RTL (Arabic / Hebrew / Persian)
    "ar", "he", "fa",
    # Southeast Asian Brahmi-derived
    "th", "lo", "km", "my",
    # Cyrillic + Greek (historically included by HIE's inline
    # _NON_LATIN_LANGS; kept here for parity + weaker 0.8B coverage)
    "ru", "uk", "bg", "sr", "el",
})

# Invariant: every code in NON_LATIN_SCRIPT_LANGS must be a registered
# language in SUPPORTED_LANG_DICT.  Fails loud at import time on drift,
# so adding a code to the set without registering its display name is
# a build-time error, not a runtime mystery.
assert NON_LATIN_SCRIPT_LANGS <= set(SUPPORTED_LANG_DICT), (
    f"NON_LATIN_SCRIPT_LANGS has codes not in SUPPORTED_LANG_DICT: "
    f"{NON_LATIN_SCRIPT_LANGS - set(SUPPORTED_LANG_DICT)}"
)


# Script display names (with a native-script sample) for the non-Latin
# languages — used by the regional-tone prompt builder's SCRIPT:
# monoscript directive ("Reply entirely in Devanagari (हिन्दी) ...").
#
# Single source of truth — previously an inline _NON_LATIN_SCRIPTS dict
# in core/agent_personality.py, a SECOND enumeration of "which languages
# are non-Latin" that drifted: ur/as/sa/sd/bg had regional-tone entries
# AND are in NON_LATIN_SCRIPT_LANGS, but were missing from the inline
# dict, so their prompts got the Latin-script rules and the LLM emitted
# romanized text the TTS backends cannot synthesize (task #10).
#
# Keys must stay a subset of NON_LATIN_SCRIPT_LANGS (asserted below);
# agent_personality asserts the other direction at import — every
# non-Latin language it carries tone data for must have a name here.
NON_LATIN_SCRIPT_NAMES = {
    'ta': 'Tamil (தமிழ்)', 'hi': 'Devanagari (हिन्दी)', 'bn': 'Bengali (বাংলা)',
    'te': 'Telugu (తెలుగు)', 'mr': 'Devanagari (मराठी)', 'gu': 'Gujarati (ગુજરાતી)',
    'kn': 'Kannada (ಕನ್ನಡ)', 'ml': 'Malayalam (മലയാളം)', 'pa': 'Gurmukhi (ਪੰਜਾਬੀ)',
    'or': 'Odia (ଓଡ଼ିଆ)', 'ar': 'Arabic (العربية)', 'he': 'Hebrew (עברית)',
    'th': 'Thai (ไทย)', 'ko': 'Hangul (한국어)', 'ja': 'Japanese (日本語)',
    'zh': 'Chinese (中文)', 'ru': 'Cyrillic (Русский)', 'uk': 'Cyrillic (Українська)',
    'el': 'Greek (Ελληνικά)', 'ne': 'Devanagari (नेपाली)',
    # The drifted twelve (see docstring above; the import-time lockstep
    # assert in agent_personality surfaced the six scheduled-Indic ones):
    'ur': 'Perso-Arabic (اردو)', 'as': 'Bengali-Assamese (অসমীয়া)',
    'sa': 'Devanagari (संस्कृतम्)', 'sd': 'Perso-Arabic (سنڌي)',
    'bg': 'Cyrillic (Български)',
    'kok': 'Devanagari (कोंकणी)', 'mai': 'Devanagari (मैथिली)',
    'doi': 'Devanagari (डोगरी)', 'brx': 'Devanagari (बड़ो)',
    'sat': 'Ol Chiki (ᱥᱟᱱᱛᱟᱲᱤ)', 'mni': 'Meitei Mayek (ꯃꯤꯇꯩꯂꯣꯟ)',
    # In NON_LATIN_SCRIPT_LANGS with no tone entry yet — named ahead so a
    # future tone entry cannot re-open the gap:
    'fa': 'Perso-Arabic (فارسی)', 'lo': 'Lao (ລາວ)',
    'km': 'Khmer (ខ្មែរ)', 'my': 'Burmese (မြန်မာ)', 'sr': 'Cyrillic (Српски)',
}

assert set(NON_LATIN_SCRIPT_NAMES) <= NON_LATIN_SCRIPT_LANGS, (
    f"NON_LATIN_SCRIPT_NAMES has codes outside NON_LATIN_SCRIPT_LANGS: "
    f"{set(NON_LATIN_SCRIPT_NAMES) - NON_LATIN_SCRIPT_LANGS}"
)


# ──────────────────────────────────────────────────────────────────────
# GREETINGS — canonical, localized "first-run handshake" phrase per
# language.  Used by the TTS first-run handshake smoke test
# (tts/tts_handshake.py) to synthesize a phrase the user actually hears
# before the "Voice engine ready" banner flips.
#
# Single source of truth — replaces two historical parallel paths:
#   1. tts/verified_synth._TEST_PHRASES  (synthesis probe)
#   2. the "ready to use" string that the React card heuristically
#      matched to flip isComplete before any audio had been produced.
#
# Contract:
#   * Keys are ISO 639-1 codes that appear in SUPPORTED_LANG_DICT.
#   * Values are phrases long enough to produce > MIN_AUDIO_BYTES
#     (~0.5s at 22kHz mono) on CPU synth in under 30 seconds.
#   * English 'en' is the fallback when a requested lang is missing.
#
# Scope — only the languages that TTS backends actually ship support
# for today.  Do NOT bulk-add entries without verifying the engine
# can synth them; a missing entry falls back to English, which is
# preferable to synthesizing garbage.
# ──────────────────────────────────────────────────────────────────────
GREETINGS = {
    # Core — every Nunba install can hit these via at least one engine.
    "en": "Hey, I'm Nunba. Can you hear me?",
    "ta": "வணக்கம், நான் நண்பா. என்னுடைய குரல் கேட்கிறதா?",
    "hi": "नमस्ते, मैं नन्बा हूँ। क्या आप मुझे सुन सकते हैं?",
    # Indic Parler cohort — its 21-language allowlist, minus the
    # scripts we haven't hand-verified greetings for.
    # Transliteration intent: the brand "Nunba" reads aloud as "Nan-baa"
    # (rhymes with "Numba" the JIT lib).  Indic scripts use "न + न" /
    # "ன + ன" / equivalent so TTS synth renders the intended phonetics.
    "bn": "হ্যালো, আমি নন্বা। আপনি কি আমাকে শুনতে পাচ্ছেন?",
    "te": "హలో, నేను నన్బా. మీరు నన్ను వినగలరా?",
    "ml": "ഹലോ, ഞാൻ നൻബ. എനിക്കു നിങ്ങൾ കേൾക്കാനാകുമോ?",
    "kn": "ಹಲೋ, ನಾನು ನನ್ಬಾ. ನೀವು ನನ್ನನ್ನು ಕೇಳಬಹುದೆ?",
    "mr": "नमस्कार, मी नन्बा. तुम्ही मला ऐकू शकता का?",
    "gu": "નમસ્તે, હું નન્બા છું. શું તમે મને સાંભળી શકો છો?",
    "pa": "ਸਤਿ ਸ੍ਰੀ ਅਕਾਲ, ਮੈਂ ਨਨਬਾ ਹਾਂ। ਕੀ ਤੁਸੀਂ ਮੈਨੂੰ ਸੁਣ ਸਕਦੇ ਹੋ?",
    "ur": "ہیلو، میں نَنبا ہوں۔ کیا آپ مجھے سن سکتے ہیں؟",
    # Chatterbox Multilingual + CosyVoice3 cohort
    "zh": "你好,我是 Nunba。你能听到我吗?",
    "ja": "こんにちは、私はNunbaです。聞こえますか?",
    "ko": "안녕하세요, 저는 Nunba입니다. 제 목소리가 들리시나요?",
    "fr": "Bonjour, je suis Nunba. Vous m'entendez ?",
    "es": "Hola, soy Nunba. ¿Me escuchas?",
    "de": "Hallo, ich bin Nunba. Kannst du mich hören?",
    "it": "Ciao, sono Nunba. Mi senti?",
    "ru": "Привет, я Nunba. Вы меня слышите?",
    "pt": "Olá, eu sou o Nunba. Você consegue me ouvir?",
}


# Fallback phrase when the requested language isn't in GREETINGS.
# Kept as a named constant (not a magic literal) so call sites read
# clearly and tests can refer to it by name.
GREETING_FALLBACK_LANG: str = "en"


# ──────────────────────────────────────────────────────────────────────
# Brand identity — used as the assistant's "Who am I?" sentence in
# every English chat path that doesn't already carry a per-agent
# persona.  Single source of truth so HARTOS's draft prompt and Nunba's
# fallback chat handler can never drift on the brand wording.
#
# Non-English paths get their identity through
# core.agent_personality.get_regional_tone_prompt(lang) — which carries
# the Nunba name natively in script (e.g. Tamil "நண்பா").  This
# constant is for English (and any language with no regional-tone
# entry).
#
# Call sites:
#   - integrations/agent_engine/speculative_dispatcher.py
#     (HARTOS draft prompt persona_block default)
#   - Nunba/routes/hartos_backend_adapter.py
#     (cold-boot fallback chat system prompt)
#
# Phrasing intentionally short — every byte costs draft-prompt tokens
# and Nunba is also a TTS-spoken name (the brand identity reads
# naturally aloud).  Per-site framing (privacy mention, language
# directive, etc.) is added on top by the call site, not baked here.
# ──────────────────────────────────────────────────────────────────────
# The web-fetch policy has exactly ONE home: this constant.  Owner
# 2026-09-01: "mirror is wrong, canonicalisation is correct" — consumer
# prompts (reuse agent template, Nunba adapter) embed THIS, they never
# restate the wording.  NUNBA_BRAND_IDENTITY composes it below, so
# identity consumers carry the policy without a second copy existing.
NUNBA_WEB_FETCH_POLICY: str = (
    "Local means the user's data stays on this device — it does not "
    "mean offline: fetching public web pages with your web tools is "
    "allowed and expected when a task needs it. Only ever through a "
    "real tool call, though — never claim a fetch you did not perform. "
    "If no web tool is attached right now, ask for one FIRST (the "
    "request_tools tool, where available) instead of refusing; state "
    "the limitation only if no tool can be attached."
)

# What send_message_to_user's expects_reply means has ONE home: this
# constant.  The tool's parameter and tool descriptions
# (core/agent_tools.py) and REUSE's rule 11.ii, the line beside the banked
# steps, embed it, so the definition the model is shown cannot drift between
# them (hartos-00's ruling on 7043d635e, finding 4).  It names the mixed case
# because the live send that started this both told the person something and
# ended "Ready to begin?" (agent 45620673143 action 3, 2026-10-31 17:13 IST).
# An optional offer after finished work waits on nothing (owner 2026-11-29:
# "If the user wants to say something though they can personalise the
# experiemnce"): declared true, "want another one?" held a finished step and
# was repeated on every held turn (Story Narrator v1, step 2 held four times).
# A question the work needs still holds (send_is_ask is unchanged).
EXPECTS_REPLY_RULE: str = (
    "Every call sets expects_reply: true whenever the work waits for the "
    "person's answer, even if the message also tells them something; false "
    "when it asks nothing, or only makes an optional offer the finished work "
    "does not need (such as 'want another one?')."
)

NUNBA_BRAND_IDENTITY: str = (
    "You are Nunba, a friendly and helpful local AI assistant. "
    "Hevolve.ai is the web cloud version of Nunba — same intelligence, "
    "different deployment. With hive enabled, you crowdsource "
    "intelligence from peer Nunba devices and Hevolve cloud nodes. "
) + NUNBA_WEB_FETCH_POLICY


# Every GREETINGS key MUST be a registered language.  Mirrors the
# NON_LATIN_SCRIPT_LANGS invariant above — a missing display name for
# a greeting-supported lang is a build-time error, not a runtime
# "None" appearing in a banner.
assert set(GREETINGS) <= set(SUPPORTED_LANG_DICT), (
    f"GREETINGS has codes not in SUPPORTED_LANG_DICT: "
    f"{set(GREETINGS) - set(SUPPORTED_LANG_DICT)}"
)
assert GREETING_FALLBACK_LANG in GREETINGS, (
    f"GREETING_FALLBACK_LANG={GREETING_FALLBACK_LANG!r} is not in GREETINGS"
)


# ──────────────────────────────────────────────────────────────────────
# VISION INTENT — keywords that indicate the user is asking Nunba to
# use the camera / describe the scene / see them / read a screen.
# When the draft 0.8B classifier flags a turn as `is_casual=True`, the
# dispatcher short-circuits to the draft reply without loading the
# LangChain tool registry — which means the `Visual_Context_Camera`
# tool never runs even though the user clearly needs vision.
#
# This set is consulted in hart_intelligence_entry.dispatch path as a
# safety net: if the message matches any pattern, we force the full
# LangChain path so `parse_visual_context` is reachable.
#
# Single source of truth — do NOT inline a parallel regex anywhere.
# Keep lower-cased; callers must lowercase the prompt before matching.
# ──────────────────────────────────────────────────────────────────────
import re as _vis_re

VISION_INTENT_KEYWORDS: tuple = (
    # direct camera / vision verbs
    "see me", "see my", "see what", "look at me", "look at my",
    "looking at me", "watch me", "watch my",
    # describe-scene phrases
    "what do you see", "what can you see", "what am i doing",
    "what am i wearing", "what am i holding", "what's in front of",
    "what is in front of", "what is on my", "what's on my",
    "describe me", "describe what", "describe the scene",
    "describe my", "describe this",
    # camera-specific
    "through my camera", "on my camera", "on the camera",
    "via camera", "using camera", "use the camera", "use my camera",
    "turn on camera", "turn on the camera", "start camera",
    # visual modality
    "can you see", "do you see", "are you seeing",
    "visual context", "visual question", "video call",
    # screen / ocr / read-what-is-shown
    "read the screen", "read my screen", "what's on screen",
    "what is on screen", "what does the screen show",
)

# Word-boundary regex compiled once.  Matching uses `search` so partial
# phrasings ("can you see what i'm wearing") hit.
_VISION_PATTERN_SRC: str = r"\b(?:" + "|".join(
    _vis_re.escape(kw) for kw in VISION_INTENT_KEYWORDS
) + r")\b"
VISION_INTENT_PATTERN = _vis_re.compile(_VISION_PATTERN_SRC, _vis_re.IGNORECASE)


def prompt_needs_vision(prompt: str) -> bool:
    """Return True if the prompt clearly requests a vision / camera
    capability (i.e. should route through the LangChain tool path so
    Visual_Context_Camera can fire) even if the draft classifier
    flagged the turn casual.

    Cheap regex match — safe to call on every draft fall-through path.
    """
    if not prompt:
        return False
    try:
        return bool(VISION_INTENT_PATTERN.search(prompt))
    except Exception:
        return False


# ──────────────────────────────────────────────────────────────────────
# ENCOUNTER_TOPICS — WAMP topic namespace for the P2P encounter feature
# (BLE rotating-pubkey discovery → autonomous sighting correlation →
# avatar-only mutual-like swipe → icebreaker agent → map overlay).
#
# Full design in Claude-memory: project_encounter_icebreaker.md.
#
# Single source of truth — consumed by:
#   - integrations.social.encounter_api (publish on swipe/match)
#   - integrations.agent_engine.goal_seeding (encounter_icebreaker_agent
#     subscribes to 'match' topic)
#   - Nunba desktop wamp_router + landing-page crossbarWorker
#   - Hevolve_React_Native AutobahnConnectionManager (subscribes to
#     per-user 'sighting' and 'icebreaker' private topics)
#
# Per-user privacy scoping: 'sighting', 'swipe', 'icebreaker' are
# always prefixed with the user_id by the publisher; 'match' publishes
# TWO events (one per participant) so one user's subscription never
# leaks the other's pubkey outside the matched pair.
#
# Do NOT inline duplicate topic strings; import from here.
# ──────────────────────────────────────────────────────────────────────
ENCOUNTER_TOPIC_SIGHTING: str = 'com.hevolve.encounter.sighting'
ENCOUNTER_TOPIC_SWIPE: str = 'com.hevolve.encounter.swipe'
ENCOUNTER_TOPIC_MATCH: str = 'com.hevolve.encounter.match'
ENCOUNTER_TOPIC_ICEBREAKER: str = 'com.hevolve.encounter.icebreaker'

ENCOUNTER_TOPICS: tuple = (
    ENCOUNTER_TOPIC_SIGHTING,
    ENCOUNTER_TOPIC_SWIPE,
    ENCOUNTER_TOPIC_MATCH,
    ENCOUNTER_TOPIC_ICEBREAKER,
)

# Invariant: all encounter topics share the canonical 'com.hevolve.
# encounter.' prefix so crossbar ACL rules + log grepping are uniform.
# A topic outside this prefix would not be scoped by the existing
# WAMP router authorization (wamp_router.py _handle_publish per-topic
# authorization, Task #301), so drift here is a security regression.
_ENCOUNTER_PREFIX = 'com.hevolve.encounter.'
assert all(t.startswith(_ENCOUNTER_PREFIX) for t in ENCOUNTER_TOPICS), (
    f"ENCOUNTER_TOPICS must all share prefix {_ENCOUNTER_PREFIX!r}: "
    f"{[t for t in ENCOUNTER_TOPICS if not t.startswith(_ENCOUNTER_PREFIX)]}"
)


# ──────────────────────────────────────────────────────────────────────
# ENCOUNTER feature tunables — physical-world sighting correlation.
# A beacon is treated as a SIGHTING (autonomous pairing of the real
# person in front of the user with their rotating pubkey) only when
# ALL three conditions hold together.  Loosening any one of these
# degrades to random-pairs-in-a-crowd; tightening any one degrades to
# never-fires.  Values tuned for phone-in-hand, face-to-face scenario.
# Pocket-mode (low motion detected on both devices) relaxes compass
# tolerance to ±90° per BleSightingDetector rules.
#
# Consumed by:
#   - Hevolve_React_Native BleSightingDetector (Kotlin port of same)
#   - integrations.social.encounter_api.ENCOUNTER_SIGHTING_RULES
#   - tests.unit.test_sighting_correlation
# ──────────────────────────────────────────────────────────────────────
ENCOUNTER_SIGHTING_RSSI_PEAK_DBM: int = -55      # ~1.5m line-of-sight
ENCOUNTER_SIGHTING_MIN_DWELL_SEC: int = 3        # both parties slowed/stopped
ENCOUNTER_SIGHTING_COMPASS_TOL_DEG: int = 30     # devices facing within cone
ENCOUNTER_PUBKEY_ROTATION_SEC: int = 15 * 60     # 15 min / relaunch / geo-shift
ENCOUNTER_DISCOVERABLE_TTL_SEC: int = 4 * 60 * 60  # 4h auto-off
ENCOUNTER_DISCOVERABLE_MAX_TOGGLES_24H: int = 6
ENCOUNTER_SIGHTING_EXPIRES_SEC: int = 24 * 60 * 60  # swipe grace window
ENCOUNTER_MATCH_WINDOW_SEC: int = 5 * 60         # both sightings must be
                                                  # within this window to match
ENCOUNTER_DRAFT_MAX_CHARS: int = 220             # icebreaker length cap
# Persona card (discoverable_prefs.bio / .recognize_me / .vibe_tags) —
# what a user's agent may tell a matched person's agent.
ENCOUNTER_PERSONA_BIO_MAX_CHARS: int = 500
ENCOUNTER_PERSONA_RECOGNIZE_MAX_CHARS: int = 280  # "how to recognise me"
ENCOUNTER_PERSONA_MAX_TAGS: int = 10
ENCOUNTER_PERSONA_TAG_MAX_CHARS: int = 40


# ──────────────────────────────────────────────────────────────────────
# CHAT_TOPICS — WAMP topic namespace for cross-device chat mirroring
# (U1-U8 workstream, task ledger #389).
#
# chat.new  — a new assistant or user message was persisted.  Payload
#             carries the full ChatMessage row (seq, msg_id, user_id,
#             agent_id, role, content, request_id, lang, device_id,
#             attachments, created_at).  Every device subscribed to the
#             per-user topic mirrors the row into its local view.
# chat.ack  — a subscriber ACKs receipt up to seq=N.  Used by the server
#             to decide when a message can be evicted from the hot cache
#             (the durable row stays in the DB for cursor-pull replay).
#
# Per-user scoping: publisher MUST suffix the user_id so a subscriber
# can ONLY see their own messages.  Enforced by Nunba's wamp_router
# _handle_publish per-topic authorization (Task #301).
#
# Do NOT inline duplicate topic strings; import from here.
# ──────────────────────────────────────────────────────────────────────
# CENTRAL HOST — ONE literal for the central instance's DNS name
#
# The same hostname was written out in FOUR places, in two spellings:
#   core/config_cache.py    'https://azurekong.hertzai.com:8443/db'
#   core/wamp_url.py        the WAMP router default
#   15 call sites           'ws://aws_rasa.hertzai.com:8088/ws' (hardcoded)
#   scripts/run*.sh|bat     WAMP_URL=ws://azurekong.hertzai.com:8088/ws
#
# `aws_rasa` and `azurekong` are the SAME MACHINE — verified 2026-08-18, both
# resolve to 106.51.181.24 and serve byte-identical /ws (HTTP 200, 11280 bytes)
# and /publish (405, POST-only bridge). `azurekong` is the correct name
# (steward, 2026-08-18) and is what the run scripts already export.
#
# Consumers build their own URL from this plus the port that belongs to their
# service — WAMP takes core.port_registry.get_port('crossbar'); the central DB
# is on the standard HTTPS port at /db (its old :8443 default answered 404,
# measured 2026-10-26). Do NOT inline the hostname; import it from here.
#
# THIS IS A DEFAULT, NOT A MANDATE. Unifying the literal must never cost a system
# the ability to run its OWN server (steward, 2026-08-18). Every consumer keeps
# its own independent override and the override always wins:
#
#   own WAMP router     WAMP_URL=ws://127.0.0.1:8088/ws
#   regional relay      WAMP_URL=ws://regional-3.lan:8088/ws
#   private central DB  HEVOLVE_CENTRAL_DB_URL=https://my-private-cloud:8443/db
#
# They are deliberately SEPARATE knobs: a node may run its own router while still
# reading the central DB, or the reverse. Do NOT collapse them into one
# "HART_HOST" — that would trade the flexibility this constant was only ever
# meant to de-duplicate. tests/unit/test_wamp_router_url_resolves.py asserts each
# consumer stays independently steerable.
# ──────────────────────────────────────────────────────────────────────
CENTRAL_HOST: str = 'azurekong.hertzai.com'

#: Legacy DNS alias for the SAME box. Recorded so a reader who greps the old
#: literal lands on this explanation instead of reintroducing it.
CENTRAL_HOST_LEGACY_ALIAS: str = 'aws_rasa.hertzai.com'


# ──────────────────────────────────────────────────────────────────────
CHAT_TOPIC_NEW: str = 'com.hertzai.hevolve.chat.new'
CHAT_TOPIC_ACK: str = 'com.hertzai.hevolve.chat.ack'

CHAT_TOPICS: tuple = (
    CHAT_TOPIC_NEW,
    CHAT_TOPIC_ACK,
)

# Invariant mirrors ENCOUNTER_TOPICS: shared prefix = uniform ACL.  The
# existing chat-reply topic 'com.hertzai.hevolve.chat.{user_id}' at
# hart_intelligence_entry.py:2174,4211 uses the same prefix — per-user
# suffixing happens at publish-time, not at constant-definition time.
_CHAT_PREFIX = 'com.hertzai.hevolve.chat.'
assert all(t.startswith(_CHAT_PREFIX) for t in CHAT_TOPICS), (
    f"CHAT_TOPICS must all share prefix {_CHAT_PREFIX!r}: "
    f"{[t for t in CHAT_TOPICS if not t.startswith(_CHAT_PREFIX)]}"
)

# Cursor-pull tunables — bound the worst-case pull size so a freshly-
# restored device doesn't stall on a 10k-message replay, and so a
# malicious cursor=0 pull can't exfiltrate the whole table.
CHAT_CURSOR_PULL_MAX_ROWS: int = 500
CHAT_CURSOR_PULL_MAX_BYTES: int = 2 * 1024 * 1024  # 2 MB body cap


# Chat-hot-path stage strings (#508) — single i18n site, consumed by
# publish_chat_stage().  Keep values ≤ 60 chars (UI bubble truncates).
CHAT_STAGE_TEXTS: dict = {
    'loading_context':  'Loading your context…',
    'loading_memory':   'Recalling our recent chat…',
    'loading_tools':    'Preparing tools…',
    'thinking':         'Thinking…',
    'generating':       'Generating a response…',
    'finalizing':       'Finalizing the answer…',
    # Generic fallback used by _with_tool_logging — callers pass
    # text=TOOL_LABELS.get(name, 'Running {name}…') for the real text.
    'tool_call':        'Running a tool…',
}
CHAT_STAGES: frozenset = frozenset(CHAT_STAGE_TEXTS)


# Chat-bubble wire contract (#508) — the `priority` + `action` values carried in
# the com.hertzai.hevolve.chat.{user_id} envelope and keyed on by the frontend
# (Demopage.handleDataReceived: priority===49 && action==='Thinking').
# CANONICAL here so the publisher (core.peer_link.crossbar_publish) and every
# consumer share ONE source — `49` / 'Thinking' / 'Status' were previously magic
# literals duplicated across both envelope shapes.  The frontend mirrors these in
# landing-page/src/constants/chatBubble.js (cross-language; keep in lockstep).
CHAT_BUBBLE_PRIORITY: int = 49
# The model's ACTUAL reasoning → rendered as Thought-process Steps (id-49 container).
CHAT_ACTION_THINKING: str = 'Thinking'
# Canned pipeline PROGRESS (publish_chat_stage / routing status) → drives the
# "analysing…" spinner ONLY, never a Step.
CHAT_ACTION_STATUS: str = 'Status'
# An agent's message to the person as this node publishes it
# (crossbar_publish.publish_agent_message: send_message_to_user, a
# kept-messages turn's reply and its status lines; on central,
# chatbot_pipeline publishes the same send with its own 99, not changed
# here): a reply row, neither thinking (49) nor the turn's final /chat reply
# (99, which the phone takes as the person's own turn id).  0 is what the
# phone already gives a message that carries none
# (AbstractChatActivity.addNewMessage, owner 2026-10-20); Nunba web draws
# any value but 48/49/50 as it draws none.  Sent explicitly so no client
# copy of the row is left without a priority (#339: a row kept at null never
# got its text and reply look).  A send with no words to show carries none
# (rv_0ff2 F1; publish_agent_message).
CHAT_REPLY_PRIORITY: int = 0


# ──────────────────────────────────────────────────────────────────────
# RECIPE capability-mesh topics: the PROACTIVE advert layer over the
# reactive per-goal peer recipe pull (integrations/google_a2a/peer_reuse).
#
# When a node BANKS an exportable recipe it gossip-broadcasts a
# 'recipe_available' advert (peer_reuse.announce_recipe_available);
# admitted peers cache it (peer_reuse.on_recipe_available_advert) and the
# daemon consults the cache BEFORE the O(peers) discovery sweep
# (peer_reuse.consume_advert). Mirrors the RALT skill ANNOUNCE-then-PULL
# pattern (world_model_bridge.distribute_skill_packet).
#
# RECIPE_AVAILABLE_TOPIC is the flat announce topic. The dot-alias
# 'recipe.available' in core.peer_link.message_bus.TOPIC_MAP points here
# so the SAME gossip publish rides the WAMP bus the day a node-local
# recipe router ships (WAMP-ready, no new transport today).
#
# RECIPE_SEMANTIC_TOPIC partitions adverts by capability so a future
# node-local router can subscribe to just the classes it wants.
#   {semantic_class} is derived from the goal_type / goal category by a
#       RULE/HASH based normalizer (peer_reuse._semantic_class_for): it
#       is NOT ML; it lowercases + slugifies the goal_type token and
#       falls back to a stable bucket when no goal_type is known.
#   {slug} is the goal's stable identity slug (bootstrap_slug, else a
#       normalized goal_title): the SAME identity peer_reuse discovery
#       already matches on, reused so producer and consumer key adverts
#       identically (no second identity scheme).
#
# Do NOT inline duplicate topic strings; import from here.
# ──────────────────────────────────────────────────────────────────────
RECIPE_AVAILABLE_TOPIC: str = 'com.hertzai.hevolve.recipe.available'
RECIPE_SEMANTIC_TOPIC: str = 'com.hertzai.hevolve.recipe.{semantic_class}.{slug}'


# Per-tool human-readable labels for tool_call stage emits (#508).  Static
# entries cover the hardcoded tools in get_tools(is_first=True) + canonical
# provider/builtin tools.  Dynamic tool registries (skills, service_tools,
# providers, Tier-2 goal-aware) should call register_tool_label() at the
# point of Tool() construction so their tools also get a friendly label.
# Unknown tools fall back to "Running {name}…" at the emit site.
# Keep values <= 60 chars (UI bubble truncates).
# ── Upstream LLM states that are TRANSIENT, not failures ──────────────
# llama-server answers HTTP 503 with {"error": {"message": "Loading model",
# "type": "unavailable_error", "code": 503}} while weights load (measured,
# server.log 14 Dec 2026).  That was surfaced to the user verbatim as
# "I couldn't process that request - Loading model" (live 2026-08-18, twice
# in a row on "Hi!"), which leaks llama.cpp's internal wording, reads as a
# permanent failure, and was returned as a normal assistant turn -- so it
# was persisted into conversation history and fed back to the model as a
# prior turn.
#
# The markers are read by ONE predicate, core.llm_outbound_logger.says_loading
# (#291E).  A call to the node's own model that meets a load waits for it
# (core.llm_outbound_logger.wait_while_loading, at most LLM_LOAD_WAIT_S); the
# reply below is what a person reads when the model was still loading after
# that.  It states what happened and asks for nothing: the server keeps the
# words (owner ruling 2026-12-02).  Detail stays in the log, not the reply.
LLM_TRANSIENT_LOADING_MARKERS: tuple = (
    'loading model',
    'model is loading',
    'model loading',
)

# The words are a proposal (#291E design W3); the owner's to change.
LLM_LOADING_REPLY: str = (
    "The AI model was still loading, so I had to stop here."
)

# The most seconds one call to the node's own model waits while the model
# loads (core.llm_outbound_logger.wait_while_loading, #291E), or the call's
# own read timeout when that is shorter.  Nunba's MODEL_LOAD_WAIT_S
# (llama/llama_config.py:621) is the same 90 s, past which Nunba itself calls
# a load failed.
LLM_LOAD_WAIT_S: float = 90

# What a person reads when their turn failed for a reason with no more
# specific sentence.  It states what happened and asks for nothing: the
# server keeps the words (owner ruling 2026-12-02; #453 removed the old
# "Please try again."), except on a full channel pool
# (integrations/channels/registry.py, "channel agent pool full"), which
# still drops the message (channels lane).  Replies stored in the old
# wording still read as a failed turn: core.agent_tools.is_user_facing_error
# matches this sentence as a prefix.
LLM_GENERIC_ERROR_REPLY: str = (
    "I ran into a problem handling that."
)

# What create_recipe replies when an agent build ends without its flow-0
# recipe: the agent is not reusable, so the turn produced no work.  It is a
# failure notice worded for a person, which is why the hive worker has to
# recognise it (core.agent_tools.is_user_facing_error) instead of submitting
# it as a task result.  Measured on central 2026-09-13: Hive Model Trainer's
# task was marked completed with this text.
BUILD_INCOMPLETE_REPLY: str = (
    "I couldn't finish building that agent — its steps didn't complete, so it "
    "wouldn't be usable yet. Tell me a bit more about what it should do and "
    "I'll pick up where it stopped."
)

# What create_recipe._ask_for_help replies on an autonomous turn whose action
# it handed on (owner ruling 2026-09-14: ask a human or an expert, never
# record a completion that did not happen).  Prefixes, not sentences: the
# step and the reason follow.  The hive worker recognises them by reference
# (core.agent_tools.is_help_pause) and holds the task instead of submitting
# the sentence as its result.  Measured on the Nunba desktop 2026-09-15: three
# of four daemon turns were "Worker completed" with one of these as the
# hashed result.
HELP_PAUSED_REPLY_PREFIX: str = "Paused for help:"
HELP_EXPERT_REPLY_PREFIX: str = "Handed to the expert model:"
#: The kinds of the create loop's user-input gate (create_recipe's
#: _needs_user_input_kind): who may clear it and what the loop says while it
#: holds.  HUMAN_REQUIRED: a `pending` + `no` verdict, the person answers.
#: AWAITING_REPLY: a `completed` + `no` verdict, the step already asked and
#: waits for the reply (the loop says so instead of "isn't coming together").
#: RECOVERABLE_STALL: a loop-break on an unverified action, which the
#: assigned expert's turn may also clear.  One home: CREATE writes and reads
#: them at five sites, and _ask_for_help's tests import them from here.
USER_INPUT_GATE_HUMAN_REQUIRED: str = 'human_required'
USER_INPUT_GATE_AWAITING_REPLY: str = 'awaiting_reply'
USER_INPUT_GATE_RECOVERABLE_STALL: str = 'recoverable_stall'
#: The reply of a background turn that stopped BETWEEN STEPS because the owner
#: is using this computer (yield-to-user, owner ruling 2026-10-04).  Not a
#: result, not a failure, not a parked goal: the goal stays active, and its
#: next dispatch -- which the daemon issues only once the yield gate is open
#: -- resumes the same session where it stopped.  core.agent_tools.is_user_pause
#: recognises it by this prefix; user_pause_reply writes it.
PAUSED_FOR_USER_REPLY_PREFIX: str = "Paused for the user:"
#: The reply of a turn that did not start because another turn of the same
#: conversation is running on a different model (hartos.helper.
#: bind_agents_to_turn_model, #172): switching would change that turn's model
#: mid-way, and running on it would spend a model this turn did not ask for.
#: Not a result, not a failure: dispatchers hold it for a retry.
#: core.agent_tools.is_held_for_another_turn recognises it by this prefix;
#: held_for_another_turn_reply writes it.
HELD_FOR_ANOTHER_TURN_REPLY_PREFIX: str = "Held for another turn:"


class _TurnKept(str):
    """The type of TURN_KEPT: a string with no words, so a caller that only
    says or sends what it was given says and sends nothing."""
    __slots__ = ()

    def __repr__(self):
        return 'TURN_KEPT'


#: The reply with no words that is not a failure, told apart by identity
#: (``reply is TURN_KEPT``).  Two writers: a reader of /chat hands it back for
#: a message /chat kept (integrations.channels.chat_contract.chat_turn_kept;
#: agentic_router.agent_turn_reply, where words or None mean a reply or no
#: reply), and a turn whose own model chose to say nothing returns it to
#: /chat (core.agent_tools.silent_turn_reply).  Here, beside the other
#: reply-kind markers, so core reads it without importing integrations;
#: chat_contract hands on this same object.
TURN_KEPT = _TurnKept()
#: Why a turn was held, in plain words: held_for_another_turn_reply, the
#: dispatcher's held reason and the hive worker's deferral all read it, so
#: they never disagree.  It names no cause beyond the earlier turn, because
#: the holds share it: a turn on another model (bind_agents_to_turn_model,
#: #172) and a second turn of the plan writer on ANY model
#: (hartos.helper.exclusive_turn).  The old text said "running on a
#: different model"; the plan writer's holds were measured on the same model
#: (review of 0ad43fef4).
HELD_FOR_ANOTHER_TURN_REASON: str = "this conversation is still answering an earlier message"
#: The reply of a background turn (daemon, hive, timer) that found the
#: session's current REUSE step held for the person's reply (#161): the step
#: asked them a question in their own turn and waits for the answer, so this
#: turn neither ran the step nor asked again.  Not a result, not a failure,
#: not a parked goal: the person's next turn resumes the step; a dispatcher
#: holds it and counts nothing (the daemon a transient defer, no strike; the
#: hive worker HeldForHelp).  core.agent_tools.is_waiting_for_person
#: recognises it by this prefix; waiting_for_person_reply writes it.
WAITING_FOR_PERSON_REPLY_PREFIX: str = "Waiting for the person:"


# ── The per-request switch that turns a hybrid-reasoning model's thinking OFF ──
# The value of an OpenAI-compatible request's `chat_template_kwargs`. ONE
# definition for every HARTOS completion that must answer inside a small budget
# (integrations/vision/image_describe.py; the vision backend's page reads in
# integrations/vision/lightweight_backend.py; the book-title call in
# integrations/learning/book_pipeline.py; every agent call to the configured
# endpoint, via core.autogen_config.resolve_llm_backend).
#
# Why (measured live 2026-08-04 on the Nunba vision route): Qwen3.5 writes its
# chain-of-thought into `reasoning_content` and only afterwards fills `content`.
# With max_tokens=300 the whole budget went to thinking -- finish=length,
# content=0 chars -- an empty answer and no error. This kwarg took reasoning
# 760 -> 0 chars and made the call faster. `reasoning_effort: "none"` is NOT
# honoured by that server; do not substitute it. Nunba also disables thinking at
# llama-server SPAWN (LLAMA_ARG_CHAT_TEMPLATE_KWARGS), but only for a server it
# started; this travels with the request, so it also covers an external, remote
# or cloud endpoint.
LLM_THINKING_OFF_KWARGS: dict = {'enable_thinking': False}

# The same intent in OpenRouter's own request field: think as little as the
# model allows.  A llama.cpp/vLLM chat_template_kwargs is not one of its
# parameters (sent there it would not reach the model and every agent turn
# would think at length), and its `reasoning.effort: "none"` cannot be the
# value: a reasoning-mandatory model answers 400 "Reasoning is mandatory for
# this endpoint and cannot be disabled.".  Measured on central's
# openrouter/free, which routes each call to a model of its choosing:
# 'none' failed 4 of 7 calls (2026-10-26/27), 'low' was answered 3 of 3 with
# 41-65 reasoning tokens.
LLM_SHORT_REASONING: dict = {'effort': 'low'}


# The two LangChain tools that turn a conversation into agent WORK:
# Create_Agent (an interview, or an autonomous build saved under the
# caller's id) and Agentic_Router (a Plan Mode consent question).  Named
# here once, so the Tool() literals in hart_intelligence_entry.get_tools,
# the filter that withholds them from a turn that declined agent work
# (task #120; the metered Hive API's self-POST) and the labels below cannot
# drift apart: a renamed tool the filter no longer matched would be offered
# to a paid turn again.
CREATE_AGENT_TOOL_NAME: str = 'Create_Agent'
AGENTIC_ROUTER_TOOL_NAME: str = 'Agentic_Router'
AGENT_WORK_TOOL_NAMES: frozenset = frozenset({CREATE_AGENT_TOOL_NAME, AGENTIC_ROUTER_TOOL_NAME})

TOOL_LABELS: dict = {
    # Memory + history
    'FULL_HISTORY':                'Searching your message history…',
    'recall_memory':               'Recalling memories…',
    'remember_memory':             'Saving to memory…',
    # Computation + web
    'Calculator':                  'Calculating…',
    'google-search':               'Searching the web…',
    # Vision / camera
    'Visual_Context_Camera':       'Looking through camera…',
    'Visual_Context_Watcher':      'Setting up a visual watcher…',
    'Request_Camera_Access':       'Requesting camera access…',
    'Image_Inference_Tool':        'Analyzing the image…',
    'Animate_Character':           'Animating your character…',
    # Media generation
    'Generate_Image':              'Generating an image…',
    'Text to image':               'Generating an image from text…',
    # Channels + invites + rooms
    'Connect_Channel':             'Connecting channel…',
    'Invite_Friend':               'Generating an invite link…',
    'Join_External_Room':          'Joining the room…',
    # Agent + planning
    AGENTIC_ROUTER_TOOL_NAME:      'Planning the next steps…',
    CREATE_AGENT_TOOL_NAME:        'Starting agent creation…',
    # System / OS
    'Shell_Command':               'Running a command…',
    'Computer_Action':              'Acting on your screen…',
    'Computer_Screenshot':         'Taking a screenshot…',
    'Request_Screen_Access':       'Requesting screen access…',
    'Turn_Off_Permission':         'Turning that permission off…',
    # Cloud expert
    'Cloud_LLM':                   'Consulting the cloud expert…',
    # Navigation + UX
    'Navigate_App':                'Opening the requested page…',
    'List_Pending_Actions':        'Listing pending actions…',
    # Data extraction + user lookup
    'Data_Extraction_From_URL':    'Extracting data from URL…',
    'User_details_tool':           'Looking up user details…',
    'List_Agents':                 'Listing your agents…',
    'OpenAPI_Specification':       'Calling the OpenAPI service…',
    # Resource requests + self-improvement
    'Request_Resource':            'Requesting a resource…',
    'Suggest_Share_Worthy_Content': 'Finding share-worthy content…',
    'Observe_User_Experience':     'Recording an observation…',
    'Self_Critique_And_Enhance':   'Reflecting on past suggestions…',
    # ── reuse_recipe.py inner tools (autogen function_map names) ──
    # #509 — added here (canonical static home) instead of being
    # dynamically register_tool_label()-ed at reuse_recipe import time.
    'txt2img':                     'Generating an image…',
    'img2txt':                     'Reading the image…',
    'save_data_in_memory':         'Saving to memory…',
    'get_saved_metadata':          'Listing saved memory…',
    'get_data_by_key':             'Recalling from memory…',
    'get_user_id':                 'Looking up your user id…',
    'get_prompt_id':               'Looking up your prompt id…',
    'Generate_video':              'Generating a video…',
    'get_user_uploaded_file':      'Fetching your uploaded file…',
    'get_user_camera_inp':         'Reading from your camera…',
    'get_chat_history':            'Reading recent chat history…',
    'search_visual_history':       'Searching your visual history…',
    'register_visual_watcher':     'Registering a visual watcher…',
    'search_long_term_memory':     'Searching long-term memory…',
    'save_to_long_term_memory':    'Saving to long-term memory…',
    'create_scheduled_jobs':       'Scheduling a task…',
    'send_message_to_user':        'Sending you a message…',
    'send_presynthesized_video_to_user': 'Sending a video to you…',
    'send_message_in_seconds':     'Scheduling a message…',
    'consult_expert':              'Consulting the cloud expert…',
    'get_user_camera_inp_by_mins': 'Reading camera history…',
    'execute_windows_or_android_command': 'Running a system command…',
    'google_search':               'Searching the web…',
    'create_new_agent':            'Starting agent creation…',
    'update_persona':              'Updating role/persona in DB…',
    # ── journey_engine.py + outreach_crm_tools.py (autogen tools) ──
    # #509 — moved from inline _journey_ui_labels / _outreach_ui_labels
    # dicts at the call site so register_labeled_function picks them up
    # via TOOL_LABELS.get(name, …) without per-site dups.
    'view_journey_pipeline':       'Reviewing journey pipeline…',
    'advance_prospect_stage':      'Advancing prospect stage…',
    'run_journey_tick':            'Running journey tick…',
    'send_prospect_message':       'Sending prospect message…',
    'create_prospect':             'Creating CRM prospect…',
    'send_outreach_email':         'Sending outreach email…',
    'create_followup_sequence':    'Scheduling follow-up sequence…',
    'check_pending_followups':     'Checking pending follow-ups…',
    'move_prospect_stage':         'Moving prospect to next stage…',
    'get_pipeline_status':         'Loading pipeline status…',
    'list_sent_emails':            'Listing sent emails…',
    # ── system_introspect_tool.py — duplicate-of-truth from
    #    _INTROSPECT_LABELS pulled into the canonical dict so the
    #    static names live in one place (the module still keeps its
    #    own dict for the LangChain `labeled_tool` call sites). ──
    'get_gpu_tier':                'Checking GPU tier…',
    'list_running_models':         'Looking up active models…',
    'get_tts_status':              'Checking TTS engine status…',
    'get_tier_thresholds':         'Reading tier thresholds…',
    'get_boot_decision':           'Reading boot rationale…',
    'get_system_health':           'Checking system health…',
    'list_decisions':              'Listing recorded decisions…',
    'explain_decision':            'Explaining a system decision…',
    # ── core/agent_tools.py @log_tool_execution-decorated functions
    #    (the 28 "canonical" core tools shared by create_recipe +
    #    reuse_recipe via register_core_tools).  These are *autogen
    #    function_map* names — snake_case — and are SEPARATE names from
    #    their similarly-named LangChain Tool() literals above (e.g.,
    #    `text_2_image` (autogen) vs `Generate_Image` / `Text to image`
    #    (LangChain).  Same verb, same UX, registered both ways.  A
    #    follow-up task will canonicalize the names; for now we list
    #    them all so the lookup never misses. ──
    'text_2_image':                'Generating an image…',
    'data_extraction_from_url':    'Extracting data from URL…',
    'device_control':              'Acting on your device…',
    'get_user_details':            'Looking up user details…',
    'observe_user_experience':     'Recording an observation…',
    'request_resource':            'Requesting a resource…',
    'self_critique_and_enhance':   'Reflecting on past suggestions…',
    'suggest_share_worthy_content': 'Finding share-worthy content…',
    # ── integrations/channels/agent_tools.py @log_tool_execution funcs
    #    (channel-adapter tools shared by both create + reuse). ──
    'register_channel':            'Registering a channel…',
    'send_to_channel':             'Sending to a channel…',
    'send_install_link':           'Sending an install link…',
    'list_channels':               'Listing your channels…',
    'get_channel_context':         'Reading channel context…',
    'reconnect_channel':           'Reconnecting channel…',
    'disconnect_channel':          'Disconnecting channel…',
    # ── integrations/providers/agent_tools.py labeled_tool() literals
    #    that the prior pass missed (casing drift from Generate_video). ──
    'Generate_Video':              'Generating a video…',
    'List_AI_Providers':           'Listing AI providers…',
    'Provider_Leaderboard':        'Loading provider leaderboard…',
    # ── AP2 (Agent Protocol 2) — agentic commerce payment tools.
    #    Registered dynamically via get_ap2_tools_for_autogen() in
    #    create_recipe.py:1761 + reuse_recipe.py:2494 in both flows.
    'request_payment':             'Requesting payment authorization…',
    'authorize_payment':           'Authorizing payment…',
    'process_payment':             'Processing payment via gateway…',
    'create_payment_link':         'Making a payment link…',
    'check_payment_link':          'Checking whether the link is paid…',
}


def register_tool_label(name: str, label: str) -> None:
    """Register a UI label for a tool name.  Used by dynamic tool registries
    (integrations.skills, integrations.service_tools, integrations.providers,
    Tier-2 goal-aware tool packs) to supply human-readable status text next
    to where they construct Tool() objects.  Idempotent — overwrites prior
    entry for the same name so a registry can refine its labels over time.

    Tools that don't register a label fall back to generic_tool_label() at the
    emit site (core.tool_logging._emit_tool_call_stage).
    """
    if not name or not label:
        return
    TOOL_LABELS[str(name)] = str(label)[:60]


def generic_tool_label(name: str) -> str:
    """The single 'Running {name}…' fallback label for a tool with no registered
    TOOL_LABELS entry.  Canonical home (#116): labeled_tool.generic_label,
    labeled_autogen_function.generic_autogen_label, and the tool_logging emit
    site all delegate here instead of pasting the template."""
    return f'Running {name}…'


# ──────────────────────────────────────────────────────────────────────
# LATENCY BUDGETS — the ONE place a performance ceiling is written down.
#
# CLAUDE.md's review checklist names the hot-path budgets (chat 1.5s,
# draft 300ms, cache <1ms) but NOTHING enforced them, while six test
# files each carried their own unrelated inline literal (`< 1.0`,
# `< 0.5`, `< 2.0`, `< 6.0`, `< 5.0`, `< 0.4`) with no shared definition
# and no way to tell a deliberate ceiling from a number someone typed.
#
# These are CEILINGS, not targets: a test asserts the measured value is
# UNDER the budget. Keys are stable; a caller imports the name, never a
# literal, so tightening a budget is one edit and every enforcement
# point moves with it.
#
# Adding a budget is cheap and expected. Changing one is a product
# decision — the number is the contract, so state WHY in the comment.
# ──────────────────────────────────────────────────────────────────────
LATENCY_BUDGETS = {
    # ── Hot path (CLAUDE.md review checklist) ──
    # A user chat turn's non-LLM overhead. core.user_context enforces the
    # same 1.5s as its own DEFAULT_BUDGET_SECONDS wall-clock fetch cap.
    'chat_turn_overhead_s': 1.5,
    # Draft/speculative classify: must stay an order under the main model
    # or the speculation costs more than it saves.
    'draft_classify_s': 0.3,
    # An in-process cache lookup. Anything slower is not a cache.
    'cache_lookup_ms': 1.0,

    # ── Shell / desktop responsiveness ──
    # The metrics poll must never block the shell's paint loop.
    'shell_metrics_poll_s': 0.4,
    # Cross-process authority check (ai_sensing gate) on the toast path.
    'sense_gate_s': 0.5,

    # ── Failure detection (fast-fail is a feature) ──
    # A crashed GPU worker must be noticed before the user retries.
    'gpu_worker_crash_detect_s': 2.0,
    # Startup failure of a model server, incl. its retry window.
    'gpu_worker_startup_fail_s': 6.0,
    # Idle auto-stop: once the idle timer fires, the worker must be gone
    # (VRAM released) within GPUWorker.stop()'s own window -- 5s graceful
    # shutdown, then kill with a 2s wait. Past that, the stop is hung.
    'gpu_worker_idle_release_s': 7.0,
    # Dedup/coordination decisions are pure-compute; sub-second or the
    # coordinator becomes the bottleneck it exists to remove.
    'coordinator_dedup_s': 0.5,

    # ── Never-block guarantees (an async call that blocks is a hang) ──
    # A fire-and-forget capture must RETURN, not wait for its own work.
    'async_dispatch_return_s': 1.0,
    # Telemetry object construction, 10k iterations. Telemetry that costs
    # measurable time stops being telemetry and becomes the workload.
    'telemetry_build_10k_ms': 1000.0,
    # Cold import of the Flask entry module. Not "fast", but bounded: the
    # learning pipeline must stay in the background rather than being
    # dragged onto the import path.
    'entry_module_import_s': 5.0,
    # First cross-device state sync after a cold start. Bounded so a new
    # device feels joined rather than pending.
    'multidevice_cold_sync_s': 5.0,

    # ── Boot, enforced IN THE VM on a real booted node (task #29) ──
    # Every budget above is enforced by a PYTHON suite. Nothing enforced
    # anything on the booted OS, which is how userspace startup reached
    # 6min36s with no test failing on it.
    #
    # `boot_userspace_s` is a REGRESSION CEILING, not the product target.
    # Measured across nixosTest desktop nodes on 2026-08-02:
    #   3min30s, 3min56s, 4min22s, 4min50s, 6min48s  (210s - 408s)
    # The spread itself says the pole is load-dependent, and no single unit
    # explains it: hart-sandbox-firstboot, the last unit before "Startup
    # finished", takes ~2.7s and only STARTS at t=280s. So the ceiling is set
    # above the observed max deliberately — a budget nobody can pass gets
    # disabled, and then nothing is measured at all. It catches a
    # catastrophic regression today; tightening it needs `systemd-analyze
    # blame` to name the pole, which the VM test now captures on EVERY run
    # (pass or fail) precisely so the next tightening is evidence-led.
    'boot_userspace_s': 600.0,
    # Kernel-side boot. Observed 6.5s-12.5s, so this one is already near
    # where it should be and is a genuine gate rather than a placeholder.
    'boot_kernel_s': 30.0,
    # /status must answer fast even on a busy node: it is what every health
    # check and the shell's own boot-wait poll. A slow /status is
    # indistinguishable from a hung one to the caller.
    'status_endpoint_ms': 2000.0,
}


def latency_budget(name: str) -> float:
    """The ceiling for ``name``. Raises on an unknown key ON PURPOSE.

    A typo'd budget name must fail the test loudly rather than silently
    returning a default that asserts nothing — an enforcement point that
    quietly stops enforcing is worse than no enforcement at all.
    """
    try:
        return LATENCY_BUDGETS[name]
    except KeyError:
        raise KeyError(
            f"unknown latency budget {name!r}; known: "
            f"{sorted(LATENCY_BUDGETS)}") from None


# Every budget must be a POSITIVE, FINITE number — a zero or negative
# ceiling can never be satisfied, and an infinite one silently disables
# the check. Loud at import, like the language-registry invariants above.
assert all(isinstance(v, (int, float)) and 0 < v < 3600
           for v in LATENCY_BUDGETS.values()), (
    "LATENCY_BUDGETS values must be positive finite seconds/ms: "
    f"{ {k: v for k, v in LATENCY_BUDGETS.items() if not (isinstance(v, (int, float)) and 0 < v < 3600)} }"
)


#: Role name used when a prompt config declares NO personas.
#:
#: create_agents_for_role branches on `len(personas) > 1`, so the else covers
#: BOTH one persona and NONE — and the empty case used to index personas[0] and
#: raise IndexError, 500-ing the whole /chat request.
#:
#: Empty is normal on the hardware HART must run on. A 0.8B model on a CPU-only
#: box routinely returns truncated or malformed persona JSON, so the config ends
#: up with no 'personas' key. No personas simply means there is no role to
#: choose between — a single-role agent — which is a state to name, not to crash
#: on. 'assistant' matches the speaker name the rest of reuse_recipe already
#: uses for the default agent.
DEFAULT_SINGLE_ROLE = 'assistant'


#: Values of ``AgentGoal.created_by`` that name a PROCESS, not a user.
#:
#: `created_by` is a provenance field: it records what produced the goal.
#: For human-created goals that happens to be a user id, which is why
#: core.event_attribution.goal_owner_user_id reads it as an ownership
#: fallback.  For machine-seeded goals it is a daemon name, and treating
#: one as an identity produces a user id that cannot exist.
#:
#: Measured live 2026-08-16 across 105 active goals: owner_id 0/105 and
#: user_id 0/105 were populated, so `created_by` decided every case —
#: 'error_advice' x52 and 'system_bootstrap' x32 against just 6 real
#: uuids.  /api/social/users/system_bootstrap returns 404.  Events
#: stamped with those labels passed the P3a SSE guard (a non-empty
#: user_id) and were then delivered to nobody, with nothing logged.
#:
#: Derived by reading the producers, never guessed.  Each entry is a
#: literal written at exactly one site:
#:   error_advice           core/error_advice.py
#:   system_bootstrap       integrations/agent_engine/goal_seeding.py
#:   auto_remediation       integrations/agent_engine/goal_seeding.py
#:   intelligence_milestone integrations/agent_engine/agent_daemon.py
#:   self_healing_dispatcher integrations/agent_engine/self_healing_dispatcher.py
#:   revenue_aggregator     integrations/agent_engine/revenue_aggregator.py
#:   system_daemon          integrations/social/dashboard_service.py
#:
#: tests/unit/test_goal_owner_machine_authors.py AST-scans the tree and
#: fails if a new bare-label `created_by=` literal appears unregistered,
#: so this set cannot silently fall behind the producers.
#: The identity the node mints its OWN JWT for when it calls itself with no
#: person behind the call (dispatch._internal_auth_headers).  A request whose
#: JWT names it is the node talking to itself (core.request_lane
#: .is_internal_caller): /chat leaves such a daemon turn to the lane its goal
#: registered and lets its claim-less inner call keep a turn's lane.  The
#: body's lane word /chat believes beside the node's KEY only; a JWT carries
#: the word as its own claim or not at all (task #157).
SYSTEM_DAEMON_IDENTITY = 'system_daemon'
SYSTEM_IDENTITIES = frozenset({SYSTEM_DAEMON_IDENTITY})

MACHINE_GOAL_AUTHORS = frozenset({
    'error_advice',
    'system_bootstrap',
    'auto_remediation',
    'intelligence_milestone',
    'self_healing_dispatcher',
    'revenue_aggregator',
    SYSTEM_DAEMON_IDENTITY,
})


# ── HTTP payload policy (ONE source, two consumers) ──────────────────────
# The cap for a REMOTE caller's request body; a local caller has none (owner
# 2026-10-10).  core.serve.max_body_size owns that rule; through it,
# hart_intelligence_entry's request class answers Flask's cap per request and
# core.serve gives Hypercorn's AsyncioWSGIMiddleware its max_body_size.
# Before 2026-08-21 the transport side was never set, so the middleware's
# library default of 2**16 (64 KB) silently rejected every POST body larger
# than that with an empty 400 — measured live: a 50 KB multipart reached the
# Flask handler, a 200 KB one never did.  A 5-second voice recording is
# ~150 KB; batch /voice/transcribe and any real upload were unreachable
# while the app-level policy said 2 MB was fine.
import os as _os
MAX_PAYLOAD_BYTES = int(_os.environ.get('HEVOLVE_MAX_PAYLOAD_BYTES', 2 * 1024 * 1024))


# ── StatusVerifier verdict vocabulary (ONE source, two pipelines) ────────
# The StatusVerifier prompt tells the model to answer with one of a fixed
# set of statuses (create_recipe.py:3114, reuse_recipe.py:1428/1434).  Every
# consumer then re-spelled those tokens as bare literals, and the two
# pipelines drifted apart:
#
#   create_recipe.py:641,2480  status == 'completed'
#   create_recipe.py:2475      status == 'completed' OR 'success'   <-- only create
#   create_recipe.py:2516      status == 'pending'
#   create_recipe.py:2548      status == 'requires_breakdown'
#   reuse_recipe.py            status == 'completed'                <-- 'success' absent
#                              RESOLVED 2026-09-07: all five completion
#                              readers (:2821 timer, :3865/:3882 reuse-w1,
#                              :4841/:4855 reuse-w2) now consult
#                              VERDICT_COMPLETION_STATUSES.  Each asked the
#                              pure "is this action finished" question and
#                              advanced the action pointer, so adopting the
#                              shared token set changed no grouping.  Guarded
#                              by tests/unit/test_completion_verdict_vocabulary.py,
#                              which fails if the literal is re-introduced.
#   reuse_recipe.py:2635       status == 'requires_breakdown'  (routing)
#   reuse_recipe.py:2646       status in ('error','pending')   (routing)
#   reuse_recipe.py:3438       under-reported advance set
#
# Measured 2026-09-06: create accepts 'success' as a completion, reuse does
# not.  Same model, same prompt family — a model that answers "success"
# completes its action in CREATE and stalls forever in REUSE.  That is the
# same shape as the requires_breakdown wedge (agent 89555447799: 107 rounds,
# 0 advances), with a different token.
#
# The TOKENS belong here.  The GROUPINGS deliberately differ per call site
# and are NOT unified: :2646 groups error+pending to route work back to the
# helper, while :3438 groups pending+requires_breakdown to advance on tool
# evidence.  Collapsing those would change behaviour — only the spellings
# are shared.
VERDICT_COMPLETED = 'completed'
VERDICT_SUCCESS = 'success'
VERDICT_DONE = 'done'
VERDICT_PENDING = 'pending'
VERDICT_ERROR = 'error'
VERDICT_REQUIRES_BREAKDOWN = 'requires_breakdown'

# An action the model reports as finished.  Both pipelines must agree.
#
# 'done' was added 2026-09-07 from a live measurement, not from reading the
# prompt.  Of 22 StatusVerifier verdicts emitted on the installed build,
# 6 were spelled 'done' and 6 'completed' — the prompt names four statuses
# and the model answers with a fifth roughly as often as the first:
#
#   {"status": "done", "action": "Use fetch_news_feeds to pull the latest
#    articles from all configured RSS/Atom feeds ...", "action_id": 1}
#
# Every reuse reader tested == 'completed', so those six verdicts were
# discarded and their actions never advanced.  This is the 'success' drift
# above with a third spelling, found the same way.
#
# 'updated' was measured in the same window (2 of 22) and is deliberately
# NOT here: it carries "message": "The fallback strategy for Action 3
# requires specific user input" — a revision that is still pending.  It maps
# to VERDICT_PENDING, and advancing on it would force-completion past the
# USER-INPUT GATE (create_recipe.py:3123).
VERDICT_COMPLETION_STATUSES = frozenset({
    VERDICT_COMPLETED, VERDICT_SUCCESS, VERDICT_DONE})

# The model says "not done" AND has nothing further to do about it.  When the
# action is autonomous and its named tools are evidenced as executed, that is
# an under-report, not unfinished work.
#
# ONLY 'pending' belongs here.  Two statuses are deliberately excluded because
# each has its own execution path, and treating them as under-reports would
# force-advance past work that has not run:
#
#   'error'              — reports a failure.  Advancing buries it.
#   'requires_breakdown' — the model is NOT under-reporting; it is correctly
#                          saying the action needs decomposing, and it SUPPLIES
#                          the subtasks.  The designed flow is
#                          add_subtasks() -> get_pending_subtasks() -> execute
#                          each -> check_and_unblock_parent() -> parent
#                          completes.  create_recipe.py:4503-4520 wires exactly
#                          that.  Advancing on tool evidence instead would mark
#                          the parent done while its own subtasks sit unrun —
#                          the "force-completed by a nudge" failure.
#
# I had requires_breakdown in this set on 2026-09-06 and it was wrong: it
# treated a missing execution path as a reporting bug.  The real defect was
# that reuse_recipe imported get_pending_subtasks/check_and_unblock_parent
# (lines 181-182) and never called either, so the decomposition it persisted
# was never executed.  Fixed by wiring the loop, not by widening this set.
VERDICT_UNDERREPORT_STATUSES = frozenset({VERDICT_PENDING})

# Verdicts that END an action's group-chat round, handing control back to the
# outer pipeline loop.  Consumed by reuse_recipe._reuse_group_terminate as the
# manager's is_termination_msg.
#
# "Round-terminal" is a DIFFERENT question from "action finished".  It asks:
# has this action's group conversation produced its answer, so that the OUTER
# loop is now the thing that must act?  Two verdicts qualify:
#
#   'completed'          — the action is done; the loop advances.
#   'requires_breakdown' — the action needs decomposing and the subtasks are
#                          supplied; the loop must EXECUTE the decomposition.
#
# Both were found the same way, a year apart in the same function:
#   2026-09-05  'completed' was missing.  The group ran to max_round=10 and
#               get_agent_response never regained control — verdict at
#               03:29:12, current_action_id still 1.
#   2026-09-06  'requires_breakdown' was missing, for identical reasons.
#               Agent 89555447799: 17 requires_breakdown verdicts, 0 breakdown
#               executions, 0 advances, action 1 throughout.  The breakdown
#               execution block had shipped and was PROVEN loaded (py-spy
#               line-number match against the patched copy) — it simply sits
#               in the loop that never regained control.
#
# 'pending' is deliberately absent: it means the action is still working, and
# ending the round on it would cut off work that legitimately has more to do.
# 'error' is absent too — unmeasured here; do not add it without a measurement.
VERDICT_ROUND_TERMINAL_STATUSES = frozenset({
    VERDICT_COMPLETED, VERDICT_REQUIRES_BREAKDOWN})


# ──────────────────────────────────────────────────────────────────────
# Synthetic stand-in for a tool_call that never produced a result.
#
# helper.py MINTS it: llama.cpp rejects a history whose assistant tool_call
# has no matching role='tool' answer, so any pending call left behind by an
# earlier round is back-filled with this content to keep the wire valid.
#
# reuse_recipe.py READS it: the fabrication gate must NOT count a placeholder
# as execution — a placeholder exists precisely BECAUSE the call returned
# nothing.  Measured 2026-09-06 on 625 wire bodies: every named tool-role
# message was a placeholder (real=0), so an executed-set that accepted them
# saturated and unrun=[] became unreachable; nine fabricated 'completed'
# verdicts advanced unchallenged.
#
# ONE definition, because a drifted copy silently re-opens that hole: the
# minter would write text the reader no longer recognises, and every
# placeholder would read as a real result again.
HISTORICAL_TOOL_PLACEHOLDER: str = "Placeholder response for historical tool call"

# The mark a memory OUTLINE puts where a saved value is: "<saved_str>",
# "<saved_int>", ... (hartos.helper.strip_json_values writes it; the model
# reads outlines from get_saved_metadata and the seat prompts).  An outline
# says a value is saved there without showing it, so the mark is never a
# value: save_data_in_memory refuses a value that carries it (rv_88d7's
# review of 88d7e3aac: a copied '<saved_str>' was saved as the email's body
# and the real body was gone).  ONE definition, so the writer and the
# refusal cannot drift apart.
def outline_marker(type_name: str) -> str:
    """The outline's mark for a saved value of type ``type_name``."""
    return f"<saved_{type_name}>"


OUTLINE_MARKER_RE = _vis_re.compile(r"<saved_[A-Za-z_][A-Za-z0-9_]*>")

# What a web search returns when it found nothing (hartos.helper.top5_results:
# the keyless engines answered nothing and no Google key is set).  A bare "[]"
# gave the model no word of what happened, so it made up links (live
# 2026-11-18).  ONE definition, because the REUSE gate that answers "the
# lookup came back empty" (reuse_recipe._reuse_result_is_vacuous) must read
# this sentence as empty, as it read "[]" (rv_4301's review of 4301d1b26, S1).
EMPTY_SEARCH_RESULT: str = (
    "The web search found no results for this query: the keyless search "
    "engines answered nothing and no Google search key is set on this "
    "machine.  Do not make up a link or cite a source.  Search again with "
    "different words, or tell the person plainly that nothing was found.")


# What names each engine's answer, under a web search's "no result" answer.
SEARCH_ENGINES_SAID: str = "What each search engine answered: "

# What a web search answers when NO engine gave a usable answer (each one
# served a bot-check page, answered a status that is not 200, or failed) and
# no Google search key is set.  Live on the desktop, 22 Nov 2026 (research
# agent, 187.9 s, 29 model calls): mojeek answered a captcha page and
# DuckDuckGo an "anomaly" page, the agent was told only that the search
# "found no results" and to "search again with different words", searched
# five times, crawled links it made up and answered from its own guess.
# The answer is a core.tool_refusal refusal (search_refused_result), the one
# shape a search that cannot be done answers with
# (hartos.helper.google_search_refusal answers a refused Google key so):
# 5c1860f48's own sentence repeated that refusal's words outside refuse()
# (review of 5c1860f48).  Its mode is RETRY_FINISH_WITHOUT: do not search
# again now, and the step may finish by telling the person, as the empty
# answer let it finish before.
SEARCH_REFUSED_PROBLEM: str = (
    "no search engine gave a usable answer, and no Google search key is set "
    "on this machine")


def _search_said_line(said) -> str:
    """What each engine answered, as one line of at most 600 characters."""
    return ('; '.join(said)[:600]).replace('\n', ' ')


def search_refused_result(said):
    """The refused answer, a core.tool_refusal.ToolRefused for
    'google_search' naming what each engine answered (``said``); its text
    (str) is what the agent reads.  SEARXNG_URL is offered to the machine's
    owner only when it is not set already, and named, never its value."""
    from core.tool_refusal import RETRY_FINISH_WITHOUT, ToolRefused
    owner_can = "set GOOGLE_API_KEY and GOOGLE_CSE_ID"
    if not (_os.environ.get('SEARXNG_URL') or '').strip():
        owner_can += ", or set SEARXNG_URL to a SearXNG server"
    # What the person is told, and that the fix is theirs or the owner's, is
    # refuse()'s one sentence (core.tool_refusal.TELL_THE_PERSON).
    return ToolRefused(
        'google_search',
        f"{SEARCH_REFUSED_PROBLEM}.  {SEARCH_ENGINES_SAID}{_search_said_line(said)}",
        "Do not make up a link or cite a source, and do not answer from "
        "memory as if it had been searched.  The web search may work again "
        f"later, and the machine's owner can {owner_can}",
        retry=RETRY_FINISH_WITHOUT)


# What the search refusal names when no engine left a word (none was asked,
# or none answered within its time).
NO_ENGINE_SAID: str = "no engine reported an answer"


def empty_search_result(said=()):
    """What a web search that gave no usable row raises: the
    search refusal (search_refused_result) naming what each engine answered
    (``said``, the engine's own words: "mojeek: a bot-check page ...").

    Owner 2026-12-01 (D1): an empty search counts as a failure.  An engine
    that searched and found nothing used to get EMPTY_SEARCH_RESULT ("search
    again with different words"); but ddgs reports a blocked engine (HTTP
    403/429/202) as "No results found.", so found-nothing cannot be told
    from refused, and on the desktop (2026-11-29 11:25-11:27) the agent
    searched three times and then answered without a result, the owner
    never told the search was blocked.  Now every empty search is the one
    refusal: do not search again now, tell the person, and the owner's fix."""
    said = [str(s).strip() for s in (said or ()) if str(s).strip()]
    return search_refused_result(said or [NO_ENGINE_SAID])


def is_empty_search_result(body) -> bool:
    """Is ``body`` a web search's "no result" answer, and nothing more: the
    refused answer (search_refused_result) whole, or EMPTY_SEARCH_RESULT
    alone or with its one line of what the engines answered?  The refused
    answer reads as an empty lookup, as the sentence before it did, so the
    gates that read one go on as they did.  EMPTY_SEARCH_RESULT is no longer
    answered (empty_search_result, D1); it is still read, because old
    conversations and banked steps carry it."""
    s = str(body if body is not None else '').strip()
    head, _, said = s.partition("\n" + SEARCH_ENGINES_SAID)
    if head.strip() == EMPTY_SEARCH_RESULT.strip() and '\n' not in said:
        return True
    if (SEARCH_REFUSED_PROBLEM not in s or '\n' in s
            or not s.startswith(str(search_refused_result(['\0'])).split('\0')[0])):
        return False
    from core.tool_refusal import refusal_lets_step_finish
    return refusal_lets_step_finish(s, 'google_search')


def tool_result_is_empty(body) -> bool:
    """True when one tool RESULT carries no data.

    The one rule for it: REUSE's "the lookup came back empty" gate
    (reuse_recipe._reuse_result_is_vacuous, which delegates here) and the
    completion gates' choice rule (lifecycle_hooks.choice_member_came_back_
    empty: one of two tools a step names as choices that came back empty is
    no result of the choice).  Here so lifecycle_hooks can read it without
    importing the REUSE pipeline.

    FAILS OPEN: a body this cannot parse is treated as substantive, so the
    caller's gate can never fire on something it does not understand.  A 0 or
    a False is DATA, not absence -- only emptiness is emptiness.  A web search
    that found nothing answers with a sentence (EMPTY_SEARCH_RESULT), where
    it used to answer "[]"; that sentence is emptiness too (rv_4301 S1).
    """
    import json as _json
    s = str(body if body is not None else '').strip()
    if not s or is_empty_search_result(s):
        return True
    try:
        v = _json.loads(s)
    except Exception:
        return False                       # cannot judge -> substantive

    def _empty(x):
        if x is None:
            return True
        if isinstance(x, str):
            return not x.strip()
        if isinstance(x, (list, tuple, set)):
            return len(x) == 0
        if isinstance(x, dict):
            return all(_empty(i) for i in x.values())
        return False                       # numbers/bools are answers
    return _empty(v)

# Results a tool returns when it RAN and could not do the work.
#
# Sibling of HISTORICAL_TOOL_PLACEHOLDER above, and read by the same gate for
# the same reason: neither is the action's work being done.  The placeholder
# means "the call produced nothing"; these mean "the call produced a refusal".
#
# reuse_recipe.py RETURNS them (execute_windows_or_android_command's failure
# branches) and READS them (the fabrication gate), so they live here rather
# than as literals at either end — a drifted copy would silently re-open the
# hole, exactly as it would for the placeholder.
#
# Measured 2026-09-07, agent 60834540771 driven as its real owner, action 1
# "Bring the HART Finance Dashboard window to foreground": the tool really ran
# (the VLM computer-use loop clicked the taskbar, opened a Notepad error
# dialog, exited max_iterations/incomplete), returned the first string below at
# 02:11:34, and 25s later the action advanced on a 'completed' verdict with
# [FAB-GUARD] unrun=[].  The gate asked "did a result come back", never "did
# the tool do the work", so the one thing it exists to prevent happened with
# the gate green.
#
# LEGACY READ ONLY (D2, commit B): no tool writes these any more -- a call
# that cannot be done raises core.tool_refusal.ToolRefused -- and they are
# still read because old conversations and banked steps carry them, as
# EMPTY_SEARCH_RESULT is.
TOOL_FAILURE_RESULTS: tuple = (
    "Not able to perform this action now please try later",
    "I'm unable to perform this action since the Hevolve A I Companion App is "
    "not running in your computer, Open the companion app & try again",
)

# How core.tool_logging's error envelope opened: a wrapped tool that RAISED
# answered "Tool execution failed: {json}".  LEGACY READ ONLY (D2, commit
# B): a raise is now answered by core.tool_logging.refusal_for ("Error: the
# <tool> call could not be done: ..."); this is still read because old
# conversations and banked steps carry it.
TOOL_EXECUTION_FAILED_PREFIX: str = "Tool execution failed:"

# How long one Shell_Command may run before it is killed
# (hart_intelligence_entry._handle_shell_command_tool, via run_bounded).
# The VLM loop reads the same number: a shell step still running when the
# loop's own budget ends gets exactly this long as grace, because it is
# bounded by it anyway and its real result beats "result unknown".
SHELL_COMMAND_TIMEOUT_S: int = 30
# How long one coding command may run on that same path: a test suite, a
# build or an install.  A coding goal's Shell_Command (core.agent_tools)
# passes it as the handler's timeout_s.  300 s is what one coding CLI run
# gets (integrations.coding_agent.tool_backends.CodingToolBackend.execute).
CODING_COMMAND_TIMEOUT_S: int = 300
# How many characters of each output stream (stdout, stderr) a Shell_Command
# reply keeps: the first half and the last half, so the exit code and a test
# runner's or a build's last lines (its summary, "3 failed, 120 passed")
# both reach the agent.  The coding goal's prompt quotes the number
# (goal_manager._coding_tools).
SHELL_COMMAND_OUTPUT_CHARS: int = 2000
# The same, for a coding command, whose reply an autogen seat reads: a seat
# on a turn with a hosted model keeps AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE
# (1,000) tokens of a message and cuts the rest from the end, the summary
# first; on an all-local turn the reply reaches the wire whole
# (ContextFit.seat_window), so the cap is a safe upper bound.  Two streams of 1,400
# characters of dense test output are 2 x 480 tokens (measured 2026-11-22,
# core.token_utils, pytest lines at 2.9 characters a token; 2 x 2,000 were
# 1,368), so the whole reply fits one message and nothing cuts its tail.
CODING_COMMAND_OUTPUT_CHARS: int = 1400
# How a reply of that path opens when the command ran: "Exit code: <n>",
# then the output.  The computer-use loop reads it (local_computer_tool's
# shell action: "Exit code: 0" is a success).
CODE_EXECUTION_REPLY_PREFIX: str = 'Exit code: '

# How a tool reply opens when the call did not run or raised.  "Error:" is
# the executor's answer (hartos/helper.py enhanced_execute_function and
# tool_argument_error: unknown function, arguments that do not bind, a raise).
TOOL_ERROR_REPLY_PREFIXES: tuple = ("Error:", TOOL_EXECUTION_FAILED_PREFIX)


def tool_reply_failed(content) -> bool:
    """True when a tool call's reply says the call FAILED to do its work.

    THE one rule, read by both ends of the recipe pipeline:
      * CREATE's trace banker (create_recipe._bank_action_recipe_from_trace)
        -- a failed call is not a recipe step;
      * REUSE's fabrication gate and its two sibling readers
        (reuse_recipe._reuse_fabricated_tools, _reuse_completion_evidence,
        _reuse_own_tool_progress) -- a failed call is not the action's work.

    The kinds of failure, matched the way their producers write them:
      * TOOL_ERROR_REPLY_PREFIXES open the reply (after leading whitespace).
        Prefix only: a real result may QUOTE an error mid-text.  "Error:"
        opens every reply the executor or the LangChain wrapper gives for a
        raised core.tool_refusal.ToolRefused or API error
        (core.tool_logging.refusal_for).
      * A JSON refusal: top-level {"status": "refused"} (below).
      * TOOL_FAILURE_RESULTS appear anywhere in it: tools used to return one
        with its reason APPENDED on a new line (execute_windows_or_android_
        command, CREATE and REUSE), and the REUSE gate has always matched
        them by substring.  Legacy read: nothing writes them now (D2).

    Why one rule (review of dd46b4da0): the banker kept its own prefix list
    and never read TOOL_FAILURE_RESULTS, so a desktop call refused for want
    of consent -- TOOL_FAILURE_RESULTS[0] + "\\nComputer control consent
    refused" -- was banked as a step and REUSE would replay it.  The REUSE
    readers had the mirror gap: none knew the envelope, so a tool that raised
    counted as done.  Guarded by
    tests/unit/test_tool_reply_failed_is_one_rule.py.

    HISTORICAL_TOOL_PLACEHOLDER is deliberately NOT covered: it means the
    call produced nothing, not that it failed, and the REUSE readers test it
    on its own.
    """
    body = "" if content is None else str(content)
    if body.lstrip().startswith(TOOL_ERROR_REPLY_PREFIXES):
        return True
    # A tool that answers JSON refuses with a top-level {"status": "refused"}
    # (core.tool_refusal.refusal_fields; person_ask's refusals).  Measured
    # 2026-11-09: 66 refused ask_person calls in two days opened with '{', so
    # neither rule above saw them, and the banker and the REUSE gate could
    # count a refused call as the step's work (hevolve-66e6's finding).
    # Top level and exact only: 'refused' means the CALL could not be done.
    # A person's "no" is an answer and keeps its own status word (person_ask
    # answers 'answered'), and a 'refused' entry inside a results list
    # (aider_native_backend) is one item's outcome, not the call's.
    from core.tool_refusal import is_json_refusal
    if is_json_refusal(body):
        return True
    return any(failure in body for failure in TOOL_FAILURE_RESULTS)


def tool_reply_is_step_work(content, tool=None) -> bool:
    """Whether a tool call's reply counts as the step's work for a completion
    gate: a reply that did not fail (tool_reply_failed), or the refusal of
    the called tool ``tool`` itself that says the step may finish without
    its result (core.tool_refusal.refusal_lets_step_finish; ``tool`` None
    when the reader cannot resolve the call).

    Read by the receipt readers -- REUSE's fabrication gate, its receipt
    finder and its progress reader, and lifecycle_hooks._work_results for
    CREATE -- in place of `not tool_reply_failed`.  CREATE's trace banker
    keeps tool_reply_failed: such a call is not a step to replay.  Review of
    e0b313bdd: text_2_image's "carry on without the image" refusal was no
    receipt anywhere, so the step it told the agent to finish never could.
    """
    if not tool_reply_failed(content):
        return True
    from core.tool_refusal import refusal_lets_step_finish
    return refusal_lets_step_finish(content, tool)


# ── Where a chat reply came from: the THREE values a client badge reads ──
# Owner, 2026-10-04: 'local' is a reply this node's own LLM wrote, 'hive' is a
# reply that was escalated to a hive peer, 'cloud' is a reply from a cloud
# agent (an agent that exists only on central).  The page's badge
# (landing-page/src/utils/tier.js formatTier) reads exactly these three, so a
# reply that carries none is labelled by the page's own guess -- which
# measured wrong: a reply written by the local llama-server was badged "Cloud"
# (frozen_debug.log 2026-10-04 17:10, agent 20, all 24 model calls on
# 127.0.0.1:8080).  ONE rule names it, here, so the envelope publisher, the
# /chat response and the speculative dispatcher cannot each grow their own.
# The spoken reply (a 'TTS' payload) is the voice, not a bubble, and carries
# none.  Guarded, with a source guard against a second writer, by
# tests/unit/test_served_by_is_one_rule.py.
SERVED_BY_LOCAL: str = 'local'
SERVED_BY_HIVE: str = 'hive'
SERVED_BY_CLOUD: str = 'cloud'
SERVED_BY_VALUES = (SERVED_BY_LOCAL, SERVED_BY_HIVE, SERVED_BY_CLOUD)


def canonical_served_by(value=None, node_tier=None) -> str:
    """The origin of a chat reply, in the vocabulary a client badge reads.

    ``value`` is whatever the dispatch site said: an exact 'local' / 'hive' /
    'cloud', or the speculative dispatcher's telemetry tags
    'hive_langchain_bg' / 'local_langchain_bg'.  Matched as WORDS of the tag
    (split on anything not a letter or digit), so 'archive' is not 'hive' and
    'cloudless' is not 'cloud'.  'hive' wins over 'cloud' in a tag naming both.

    On the central node every reply its own LLM writes is 'cloud', the cloud
    each client of central talks to (owner call open: tier.js labels local +
    central 'On-host').  ``node_tier`` is the tier the envelope names (a node
    relaying central's reply keeps 'central'); None reads HEVOLVE_NODE_TIER,
    the one place this rule does.

    Otherwise the reply was written by this node's own LLM, tagged 'local'
    or not tagged at all: the dispatcher tags its own (non-escalated) path
    'local_langchain_bg' whatever that LLM is.  So it is where that LLM runs
    (core.autogen_config.llm_stays_on_premises): 'local' on this machine or
    LAN, 'cloud' when the node sends its prompts to a public API -- a reply
    from openrouter.ai is not on-device (tier.js: local = no cloud egress).
    Review of 028a8a959: answering 'local' for the tag before asking badged
    an openrouter node's reply On-device while its untagged reply said Cloud.
    A value that is not a string (a device id, a number) is no tag.  Never
    raises: an unreadable configuration reads 'cloud', the page's own answer
    for an unknown origin."""
    import re
    tag = value.strip().lower() if isinstance(value, str) else ''
    words = set(re.split(r'[^a-z0-9]+', tag))
    if 'hive' in words:
        return SERVED_BY_HIVE
    if 'cloud' in words:
        return SERVED_BY_CLOUD
    if node_tier is None:
        import os
        node_tier = os.environ.get('HEVOLVE_NODE_TIER', 'flat')
    if str(node_tier or '').strip().lower() == 'central':
        return SERVED_BY_CLOUD
    try:
        from core.autogen_config import llm_stays_on_premises
        on_premises = llm_stays_on_premises()
    except Exception:
        on_premises = False
    return SERVED_BY_LOCAL if on_premises else SERVED_BY_CLOUD


# Tools that record, recall or look up the agent's OWN state -- the scratchpad
# around an action, never the action's work.  A call to one proves only that
# the agent kept notes.
#
# Measured on the installed build 2026-09-27 (CREATE daemon_255bd83f, agent
# 28345960934): actions 1 and 2, both "execute_coding_task: ...", were
# COMPLETED and trace-banked with ZERO execute_coding_task runs.  Their
# "receipts" were save_data_in_memory calls whose value the model wrote
# itself -- {"status": "completed", "message": "... successfully implemented"}
# -- and the banked recipes 28345960934_0_1/_0_2 held only request_tools,
# get_saved_metadata, search_long_term_memory, save_data_in_memory and
# save_to_long_term_memory.
#
# Read by the completion gate (lifecycle_hooks
# ._verifier_completion_has_conversation_evidence) and the CREATE trace banker
# (create_recipe._bank_action_recipe_from_trace): neither takes one of these as
# evidence UNLESS the action's own text names it -- "save the user's colour in
# memory" is done by save_data_in_memory.  The REUSE fabrication gate already
# credits only tools the action names, so it follows the same rule by
# construction.  Guarded by tests/unit/test_completion_needs_real_work.py.
BOOKKEEPING_TOOLS: frozenset = frozenset({
    'save_data_in_memory', 'get_saved_metadata', 'get_data_by_key',
    'save_to_long_term_memory', 'search_long_term_memory',
    'get_user_id', 'get_prompt_id', 'get_chat_history', 'request_tools',
})

# The saves among them: calls whose result the person never reads (the agent's
# own notes).  A READ (get_data_by_key, get_chat_history,
# search_long_term_memory) is not one: its result is what a step answers from.
# Read by the REUSE turn-reply picker
# (hartos.reuse_recipe._reuse_turn_written_reply).
BOOKKEEPING_SAVE_TOOLS: frozenset = frozenset(
    t for t in BOOKKEEPING_TOOLS if t.startswith('save_'))

# Tool names core.agent_tools registers over one tool: alias -> the tool's
# name.  Prompts and plans spell one tool both ways -- the planner is taught
# text_2_image (hartos/gather_agentdetails.py, goal_manager, goal_seeding),
# while CREATE's main leg registers txt2img (MAIN_LEG_CORE_TOOLS) and keeps
# text_2_image attachable by name.  Live on central 2026-11-20 (goal
# 09bbc67a) the step "text_2_image: ..." ran as txt2img, and every gate that
# compared the two by spelling refused the receipt.  Read through
# tool_name_in by the readers of hartos.lifecycle_hooks.action_named_tools:
# the completion gate, REUSE's fabrication gate and receipt finder, CREATE's
# trace banker.  Guarded by
# tests/unit/test_a_step_named_by_one_name_takes_the_other_names_receipt.py,
# which also checks each name here is a registered core tool.
TOOL_NAME_ALIASES: dict = {
    'txt2img': 'text_2_image',
    'img2txt': 'get_text_from_image',
    'get_data_from_memory': 'get_data_by_key',
}


def tool_name_in(name, names) -> bool:
    """Whether the tool ``name`` is among ``names``: by that name, or by
    another name of the same tool (TOOL_NAME_ALIASES).  Never wider: names
    of two different tools never match.  None (an unresolved call) is
    among none."""
    if name is None:
        return False
    own = TOOL_NAME_ALIASES.get(name, name)
    return any(name == other or own == TOOL_NAME_ALIASES.get(other, other)
               for other in (names or ()))

# The agents the Assistant hands work to.  A message that tags one of them is
# addressed to that agent, never to the person: routing, not an answer.
# Lowercase, to be compared against lowercased text.  Read by the completion
# gate's written-answer rule (lifecycle_hooks.is_written_answer) and by
# send_message_to_user (core.agent_tools).  The REUSE loop
# (hartos.reuse_recipe._REUSE_AGENT_MENTIONS) carries the same five literally
# -- the REUSE module's extract-and-exec tests need its constants literal --
# and tests/unit/test_written_answer_in_a_native_group_log.py pins that copy
# equal to this one.
AGENT_MENTIONS: tuple = ("@statusverifier", "@status verifier", "@verification",
                         "@helper", "@executor")

# The agent's OWN role: the seat it sits in, never a person it talks with
# (owner 11-07: a user persona is never an agent name, and the reverse).
# CREATE's personality takes it through core.agent_personality, which
# re-exports it; REUSE's "You are a helpful ..." line reads it here, so a
# REUSE turn never imports agent_personality outside that module's own guard
# (it asserts at import by design; review of 33d7dea57).
AGENT_ROLE: str = 'assistant'

# How much of what a tool OBSERVED may ride back in its return string.
#
# Same family as the failure strings above, hence the same home: both decide
# what the model learns about a tool call that already happened.
#
# WHY A CAP AT ALL.  A computer-use observation can be a whole screen dump.
# The wire budget is real and already tuned: n_ctx 12288 with ~6144 per slot
# (#539), and WIRE_TRIM_SAFETY_MARGIN_TOKENS pushes tool-heavy bodies into the
# degrade branch (#755 note).  An unbounded tool result would spend the slot it
# is trying to inform and cost the turn — the #734 failure shape.
#
# WHY 2000.  ~500 tokens at the 1.03 chars/token ratio measured live via
# /tokenize (#734) — under a tenth of a slot, while comfortably carrying the
# kind of answer these tools produce.  The live case that motivated it is one
# line: "Free space on C: reported as 9.17 GB."  Raise it only against a
# measured truncation, not a guess.
TOOL_OBSERVATION_MAX_CHARS: int = 2000

# The most one stored memory may hold. MemoryGraph.register bounds every row
# to it, whoever the writer is.
#
# WHY A CAP AT ALL. Nothing bounded a stored memory, and the group chat writes
# tool results back into memory, so a store that is read back and re-stored
# grows by what it reads. Live on central 2026-09-14 (#104):
# save_data_in_memory returned the agent's whole data store on every save,
# each return was written back as a memory, and search_long_term_memory joined
# several such rows into one result. Guardian Convergence's graph reached
# 1,358 rows and 28.6M chars, 76 rows over 100k, the largest 3,960,333. One
# 3,386,616-char result made every call to the hosted model a bare 400 until
# the loop-break fired.
#
# WHY 16000. A recall shows at most TOOL_OBSERVATION_MAX_CHARS of a row; the
# rest stays for search to match on. Eight times that holds a long reply or
# the substance of a fetched page, and nothing near a context's size. The
# MemoryGraph leg of recall skips rows longer than this: every write to the
# graph and through the group chat's write-back is bounded to it by
# core.token_utils.bound_text, so only rows stored before the cap can be.
MEMORY_ITEM_MAX_CHARS: int = 16000

# users.user_type values that are not a person. Measured read-only in
# hevolve_database.db 2026-09-24: human 287, guest 21, agent 285, system 1.
# Guests are people (the desktop's own UI account is a guest).
NON_PERSON_USER_TYPES: frozenset = frozenset({'agent', 'system'})

# The element names of the HTML standard, current and obsolete (the WHATWG
# element index and its obsolete features).  The one list for every reader
# that tells a tag of markup from words in brackets: core.agent_tools
# (_is_markup_tag, in what an agent writes) and integrations.web_crawler
# (_looks_like_html, a feed's titles).
HTML_ELEMENTS: frozenset = frozenset(
    'a abbr acronym address applet area article aside audio b base basefont bdi '
    'bdo bgsound big blink blockquote body br button canvas caption center cite '
    'code col colgroup data datalist dd del details dfn dialog dir div dl dt em '
    'embed fieldset figcaption figure font footer form frame frameset h1 h2 h3 h4 '
    'h5 h6 head header hgroup hr html i iframe image img input ins isindex kbd '
    'keygen label legend li link listing main map mark marquee math menu menuitem '
    'meta meter multicol nav nextid nobr noembed noframes noscript object ol '
    'optgroup option output p param picture plaintext pre progress q rb rp rt rtc '
    'ruby s samp script search section select slot small source spacer span '
    'strike strong style sub summary sup svg table tbody td template textarea '
    'tfoot th thead time title tr track tt u ul var video wbr xmp'.split())

# The elements a line of text starts and ends at: the HTML standard's blocks,
# list items, table parts, a line break and a rule.  The one list for the two
# readers that turn HTML into words with it: core.agent_tools (an email's
# lines, as its reader is shown them) and integrations.web_crawler
# (_keep_words_apart: a page or a feed item read without a browser).  The crawler kept a shorter
# copy (fold F-D1-8), so "<center>Welcome</center><center>Today</center>"
# read "WelcomeToday" (measured 14 Dec 2026).
HTML_LINE_ELEMENTS: frozenset = frozenset(
    'address article aside blockquote body br caption center dd details dialog '
    'dir div dl dt fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 '
    'header hgroup hr html legend li listing main menu nav ol optgroup option p '
    'pre section summary table tbody td tfoot th thead tr ul xmp'.split())


# The job defaults of every APScheduler scheduler HARTOS builds (create_recipe
# and reuse_recipe) -- ONE source.  APScheduler's own default
# misfire_grace_time is 1 s: a job that starts more than 1 s late is dropped
# with only a log warning.  On the installed desktop that lateness is routine
# (server.log / gui_app.log 2026-11-28..30: about 30 "Run time of job ... was
# missed by 0:00:01.0" to 1.97), so a person's timed message, an agent's
# scheduled run or the REUSE send mark's clear could silently not happen.
# None runs a late job however late; coalesce (APScheduler's default, kept)
# folds several missed runs of one job into a single run.  rv_e11c's review
# of e11cc32d7.
SCHEDULER_JOB_DEFAULTS = {'misfire_grace_time': None}


def known_agent_id(agent_id):
    """The agent an id names, or None when it names none.

    Callers pass the prompt id they hold: None or '' when there is none, and
    hart_intelligence_entry._handle_computer_action_tool sends
    str(prompt_id or 0), so '0' too.  An unknown agent is never guessed.
    The one normaliser every ask uses (computer control, capability asks,
    credential asks), so they file under the same agent_id, and the one a
    push reads to name the chat its tap opens (core.peer_link
    .local_subscribers.DeliveryTracker, consent_service.consent_prompt_push).
    It lives here, not in integrations, because core may not import
    integrations; consent_service keeps the name for its callers.
    """
    text = '' if agent_id is None else str(agent_id).strip()
    return None if text in ('', '0', 'None') else text
