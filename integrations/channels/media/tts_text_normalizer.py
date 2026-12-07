"""
TTS Text Normalizer — expand numbers, currency, units, URLs to spoken form.

Why this exists:
  Modern diffusion-token TTS (OmniVoice, F5, CosyVoice, Indic-Parler) cannot
  pronounce tokens like "Rs.200", "12.5%", "2:30 PM", "https://x.com",
  "Dr.", "kg". They either skip them or produce garbage.  Text MUST be
  normalized to its spoken form BEFORE hitting the synthesizer.

Single converging path:
  Called ONCE from tts_router.synthesize() right after language detection.
  Every TTS engine in the registry benefits — we do not duplicate this
  logic per-engine.

Two-stage strategy:
  1) Rule pass (fast, offline, deterministic) — num2words + regex for
     currency, percent, time, URLs, emails.  <1 ms for short utterances.
  2) LLM fallback (slow, online) — only if rule pass leaves residual
     unspeakable tokens.  Calls model_bus_service.infer() with the local
     0.8B model.  2 s timeout → falls back to rule output.

Cache:
  (sha256(text), lang) → normalized_text, persisted at
  ~/.hevolve/cache/tts_normalize/ so repeated phrases never re-run
  num2words or hit the LLM.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ─── Configuration ─────────────────────────────────────────────────────

# num2words built-in language support (as of 0.5.x).  Missing Indic langs
# (hi, ta, bn, ur, pa, or, as, ml, mr — partially covered; sa never) will
# fall through to LLM normalization when num2words raises NotImplementedError.
NUM2WORDS_LANGS = frozenset({
    'ar', 'az', 'be', 'bg', 'ca', 'cs', 'cy', 'da', 'de', 'el', 'en',
    'eo', 'es', 'et', 'fa', 'fi', 'fr', 'he', 'hr', 'hu', 'hy', 'id',
    'is', 'it', 'ja', 'kn', 'ko', 'kz', 'lt', 'lv', 'nl', 'no', 'pl',
    'pt', 'ro', 'ru', 'sk', 'sl', 'sr', 'sv', 'te', 'th', 'tr', 'uk',
    'vi', 'zh',
    # Added in recent forks — check at call-time since versions vary
    'hi', 'ta', 'gu', 'mr',
})

# Currency symbol → language-keyed spoken form.  Symbols that make it past
# the regex rule pass get replaced with the target-language word; unknown
# languages fall back to English.
CURRENCY_WORDS: dict[str, dict[str, str]] = {
    '$':  {'en': 'dollars', 'hi': 'डॉलर', 'ta': 'டாலர்', 'default': 'dollars'},
    '₹':  {'en': 'rupees',  'hi': 'रुपये', 'ta': 'ரூபாய்', 'default': 'rupees'},
    'Rs': {'en': 'rupees',  'hi': 'रुपये', 'ta': 'ரூபாய்', 'default': 'rupees'},
    '€':  {'en': 'euros',   'hi': 'यूरो',  'ta': 'யூரோ',   'default': 'euros'},
    '£':  {'en': 'pounds',  'hi': 'पाउंड', 'ta': 'பவுண்ட்', 'default': 'pounds'},
    '¥':  {'en': 'yen',     'default': 'yen'},
    '₩':  {'en': 'won',     'default': 'won'},
    '₽':  {'en': 'rubles',  'default': 'rubles'},
}

# Percent and per-mille
PERCENT_WORDS: dict[str, str] = {
    'en': 'percent', 'hi': 'प्रतिशत', 'ta': 'சதவீதம்',
    'bn': 'শতাংশ', 'te': 'శాతం', 'ml': 'ശതമാനം', 'kn': 'ಶೇಕಡಾ',
    'mr': 'टक्के', 'gu': 'ટકા', 'pa': 'ਪ੍ਰਤੀਸ਼ਤ', 'ur': 'فیصد',
    'default': 'percent',
}

# "at" and "dot" words for email/URL spelling
AT_DOT_WORDS: dict[str, tuple[str, str]] = {
    'en': ('at', 'dot'),
    'hi': ('ऐट', 'डॉट'),
    'ta': ('அட்', 'டாட்'),
    'default': ('at', 'dot'),
}

LINK_WORDS: dict[str, str] = {
    'en': 'link', 'hi': 'लिंक', 'ta': 'இணைப்பு',
    'bn': 'লিঙ্ক', 'te': 'లింక్',
    'default': 'link',
}

# Residual-token detector: any Latin digit or uppercase-only 3+ char
# acronym after the rule pass triggers LLM fallback.  Indic scripts in
# this regex set are excluded — their own digits stay unchanged (TTS
# pronounces Devanagari / Tamil / Bengali digits natively).
_RESIDUAL_PATTERN = re.compile(
    r'[0-9]|(?:\b[A-Z]{3,}\b)'
)

_LLM_TIMEOUT_SEC = 2.0
_CACHE_TTL_DAYS = 30


# ─── Markup that is not speech ─────────────────────────────────────────

# The source hint of an agent's chat reply (tts_router.SOURCE_URGENCY key).
CHAT_REPLY_SOURCE = 'chat_response'

_CODE_BLOCK = re.compile(r'```[\s\S]*?```')
_INLINE_CODE = re.compile(r'`[^`]+`')
_MD_LINK = re.compile(r'\[([^\]]+)\]\([^)]+\)')
_URL = re.compile(r'https?://\S+')
# Only a PAIR of marks around words is emphasis, for every source:
# '*well done*', '__strong__', '~~gone~~'.  A lone mark is part of what is
# said: '5*4', '2**3', 'b_ll', 'snake_case', '~5 km' all stay as written
# (review rv_66ba: cutting every mark turned "5*4" into "54" for a child).
# The marks must hug the words and stand clear of other word characters,
# and a name like '__init__.py' is not emphasis.
# An address is read out by rule_normalize and is passed over whole.
_EMPHASIS_PAIR = re.compile(
    r'(?P<keep>[\w.+\-]+@[\w.\-]+\.[A-Za-z]{2,}|https?://\S+)'
    r'|(?<![\w*_~])(?P<mark>[*_~]{1,3})(?=[^\s*_~])(?P<words>.+?)'
    r'(?<=[^\s*_~])(?P=mark)(?![\w*_~]|\.\w)')
# In a chat reply a '#' run is a header mark anywhere.  Lone emphasis marks
# stay now, so a run they are glued to ('#** ') is still taken as one.
_HEADER_ANYWHERE = re.compile(r'#{1,6}(?:\s|(?=[*_~#]+\s))')
# Elsewhere only a '#' run that opens a line is one; marks glued to it
# ('#** Title', '#* one') do not hide it either.
_HEADER_LINE = re.compile(r'(?m)^[ \t]{0,3}#{1,6}(?:[ \t]+|(?=[*_~]+\s))')
_BRACKETED = re.compile(r'\[.*?\]')
# Marks that are never speech, for every source.  Once a lone mark stayed
# ("5*4"), these reached the engine (review rv_66ba of 585586a04 and
# dd76bd64d):
#   - a line made only of marks is a rule between paragraphs or a mark left
#     over: '***', '* * *', '** **'.  A line of underscores alone is a
#     blank to fill in ('____') and stays, unless it stands as a rule
#     (_drop_underscore_rules);
#   - a '*' that opens a line and is followed by a space is a list bullet,
#     the way a model writes a list.  A reply's bullets are also read aloud
#     outside the chat path (Nunba's speak button), so no source keeps them;
#   - a run of two or more '*' or '~' is emphasis that lost its partner
#     ('**Tip:**Use it', 'Great job!** Keep going', '**unclosed bold'),
#     unless letters or digits stand on both sides of it, where it is part
#     of what is said: tight ('2**3'), or, for stars written as a sum, with
#     a space on both sides ('2 ** 3', review rv_537b: "2 3 is 8"; see
#     _drop_stray_run).  A link is passed over whole.
# A single mark, and an underscore anywhere but on such a line, is left to
# _EMPHASIS_PAIR alone: '5*4', 'a * b', 'b_ll', '__init__.py' and '~5 km'
# stay as written.
_MARK_LINE = re.compile(
    r'(?m)^(?=[ \t_]*[*~])[ \t]*[*_~](?:[ \t]*[*_~])*[ \t]*\r?(?:\n|\Z)')
_BULLET_STAR = re.compile(r'(?m)^[ \t]*\*[ \t]+')
_STRAY_RUN = re.compile(
    r'(?P<keep>https?://\S+)|(?<!\*)\*{2,}(?!\*)|(?<!~)~{2,}(?!~)')


def _drop_stray_run(match) -> str:
    """'' for a run of marks that is not part of what is said.  It is said
    when a letter or digit is its nearest neighbour on both sides and it
    sits the same way on both:

      tight    '2**3', 'x**y';
      spaced   stars only, and only as a sum is written: one of the two
               neighbours is a digit ('2 ** 3', 'x ** 2 plus y ** 2'), or
               both are one character long ('a ** b', 'n ** k').  Between
               two words it is emphasis that lost its partner ('Well done
               ** Keep going', 'This is ** bold text ** here'): keeping
               every spaced run had prose stars spoken again (review
               rv_033c).  'base ** exp' is the one sum this gives up.

    Tight on one side only ('job** Keep') is never said.  The next line is
    no neighbour, on either side."""
    if match.group('keep'):
        return match.group(0)
    text, start, end = match.string, match.start(), match.end()
    left, right = start, end
    while left > 0 and text[left - 1] in ' \t':
        left -= 1
    while right < len(text) and text[right] in ' \t':
        right += 1
    if not (left > 0 and right < len(text)
            and text[left - 1].isalnum() and text[right].isalnum()):
        return ''
    spaced = (left < start, right > end)
    if spaced == (False, False):
        return match.group(0)
    if spaced == (True, True) and text[start] == '*':
        before, after = text[left - 1], text[right]
        one_long = (
            (left < 2 or not text[left - 2].isalnum())
            and (right + 1 >= len(text) or not text[right + 1].isalnum()))
        if before.isdigit() or after.isdigit() or one_long:
            return match.group(0)
    return ''


# A line of three or more underscores with an empty line (or the text's
# edge) on both sides is a rule between paragraphs, the way '***' is one:
# "Intro\n\n___\n\nNext" was read "Intro ___ Next" once a line of
# underscores stayed (review rv_033c).  Next to a line of text it is a
# blank to fill in ("Fill in:\n____") and stays, as a blank inside a
# sentence does.
_UNDERSCORE_LINE = re.compile(r'[ \t]*_(?:[ \t]*_){2,}[ \t]*\r?')


def _drop_underscore_rules(text: str) -> str:
    if '_' not in text:
        return text
    lines = text.split('\n')
    kept = []
    for i, line in enumerate(lines):
        if (_UNDERSCORE_LINE.fullmatch(line)
                and (i == 0 or not lines[i - 1].strip())
                and (i == len(lines) - 1 or not lines[i + 1].strip())):
            continue
        kept.append(line)
    return '\n'.join(kept) if len(kept) != len(lines) else text
# Quote marks go from a chat reply; an apostrophe inside a word is a letter
# of it: "we'll" is not "well".
_QUOTE_MARKS = re.compile(r"\"|(?<!\w)'|'(?!\w)")
_EMOJI_RANGES = (
    '\U0001F600-\U0001F64F\U0001F300-\U0001F5FF\U0001F680-\U0001F6FF'
    '\U0001F1E0-\U0001F1FF\U00002702-\U000027B0\U0001F900-\U0001F9FF'
    '\U0001FA00-\U0001FA6F\U0001FA70-\U0001FAFF\U00002600-\U000026FF'
    '\U0000FE00-\U0000FE0F')
# A zero-width joiner goes only as part of an emoji sequence: Indic scripts
# (Tamil, Malayalam, Devanagari, Sinhala ...) use the same character inside
# words, where it decides the conjunct that is written and spoken.
_EMOJI_CHAT = re.compile(
    '[' + _EMOJI_RANGES + ']+(?:\U0000200D[' + _EMOJI_RANGES + ']+)*')
# Outside a chat reply the keycap mark (U+20E3) goes with its selector too,
# so a keycap three is said as "3".
_EMOJI_OR_KEYCAP = _EMOJI_RANGES + '\U000020E3'
_EMOJI = re.compile(
    '[' + _EMOJI_OR_KEYCAP + ']+(?:\U0000200D[' + _EMOJI_OR_KEYCAP + ']+)*')
# <music ...>, <sing ...>, <lyrics> and their closing tags: the speech
# segmenter reads them (Nunba tts/language_segmenter.py), nobody says them.
_SOUND_TAG = re.compile(r'(</?(?:music|sing|lyrics)\b[^<>]*>)', re.IGNORECASE)

# A part written in another language is marked the same way (speech design
# Part A, review 1 MUST 2, 28 Nov 2026).  One grammar, read the same by the
# Nunba segmenter and pinned in both repos by tests/fixtures/
# speech_tags_cases.json:
#   <lang es>Hola</lang>     also <lang=es>, <lang="es">, <lang='es'>
# One form only, under a name that is ours.  A bare <es>, <tr>, <id>, <it>
# or <my-app> is ordinary text: a table row, a placeholder, a C++ type
# (review of 88446fbd3: the bare form ate all of those).
# A <lang ...> or </lang> tag is never shown, whatever is inside it; the
# code is read from inside, and one that cannot be read marks nothing.
# The name is exactly 'lang': white space, '=' or '>' follows it, so
# <lang-switcher> and <language> are other people's tags.
_LANG_MARK = re.compile(r'<(?P<close>/?)lang(?=[\s=>])(?P<inside>[^<>]*)>',
                        re.IGNORECASE)
_LANG_CODE = re.compile(
    r'(?:\s*=\s*|\s+)["\']?(?P<base>[A-Za-z]{2,3})(?:-[A-Za-z0-9]{2,8})*["\']?\s*')
# Every tag the segmenter reads and nobody says or reads: sound and language.
_MEDIA_TAG = re.compile(
    r'(</?(?:music|sing|lyrics)\b[^<>]*>|</?lang(?=[\s=>])[^<>]*>)',
    re.IGNORECASE)
# A whole <music> element: its text describes a mood, nobody's words.
_MUSIC_ELEMENT = re.compile(r'<music\b[^<>]*>.*?</music\s*>',
                            re.IGNORECASE | re.DOTALL)

# What every agent whose reply is heard is told about singing (owner 28 Nov
# 2026: "whenever singing is needed ... regardless of whether agent is
# created with this").  No attributes: a chat reply's quote marks are cut
# before speech (strip_for_speech), and the draft answers in one-line JSON.
# The tags are taken out of what the person reads (words_without_media_tags)
# and sung by the speaker that can sing (Nunba's segmenter); where nothing
# can sing, the words are spoken.
SING_TAG_INSTRUCTION = (
    'If the person asks you to sing, or you answer with a song, rhyme or '
    'lullaby, put the words to be sung between <sing> and </sing> and write '
    'the rest as usual. The tags are not shown; the words inside are sung.')


def _tag_run(tag: 're.Pattern') -> 're.Pattern':
    """One or more removed things in a row (a whole <music> element, or a
    tag matched by ``tag``) with the spaces and tabs around and between
    them."""
    return re.compile(
        r'[ \t]*(?:(?:' + _MUSIC_ELEMENT.pattern + r'|' + tag.pattern
        + r')[ \t]*)+', re.IGNORECASE | re.DOTALL)


_MEDIA_TAG_RUN = _tag_run(_MEDIA_TAG)
_SOUND_TAG_RUN = _tag_run(_SOUND_TAG)


def _cut_tag_run(m: 're.Match') -> str:
    """What a removed run of tags leaves behind.  Only the white space that
    touched a tag is changed; every other space, tab and line of the text
    stays as written, so a code block in the same reply keeps its
    indentation (second review of 88446fbd3: one collapse over the whole
    reply flattened it).

    Nothing at the start or end of the text or at the end of a line; the
    line's own indentation at the start of a line; one space between two
    words that had white space, or that the tag alone kept apart."""
    s, e, whole = m.start(), m.end(), m.string
    if s == 0 or e == len(whole) or whole[e] in '\r\n':
        return ''
    run = m.group(0)
    if whole[s - 1] == '\n':
        return run[:len(run) - len(run.lstrip(' \t'))]
    if run[0] in ' \t' or run[-1] in ' \t':
        return ' '
    return ' ' if whole[s - 1].isalnum() and whole[e].isalnum() else ''


# One whole media element as the Nunba segmenter reads it
# (tts/language_segmenter.py): an open tag, then the nearest close tag of the
# same name, written exactly '</name>'.
_MEDIA_PAIR = re.compile(r'<(music|sing|lyrics)\b[^<>]*>.*?</\1>',
                         re.IGNORECASE | re.DOTALL)


def _media_tags_balanced(text: str) -> bool:
    """True when every media tag in ``text`` is part of a whole element the
    segmenter will read as one: no tag is left once the pairs are taken out.
    A close before its open, a nested pair, or '</sing >' all leave a tag
    that the segmenter would read aloud (review of e7153bb5f, finding 3).
    Language marks are not counted: the segmenter closes an open one at the
    end of the message and drops a stray close."""
    return not _SOUND_TAG.search(_MEDIA_PAIR.sub('', text))


def words_without_media_tags(text: Optional[str],
                             keep_language_marks: bool = False) -> Optional[str]:
    """``text`` with its media tags taken out, for whatever cannot sing or
    play music: the chat text a person reads, and a speaker with no singer.

    A <music> element goes whole; <sing>/<lyrics> tags and language marks
    (<lang es>) go and the words between them stay.  Text with no tag
    comes back exactly as it came, and a line with no tag on it keeps
    every space it had.

    ``keep_language_marks``: for text still on its way to the segmenter,
    which speaks each marked part in its language."""
    if not text or '<' not in text:
        return text
    run = _SOUND_TAG_RUN if keep_language_marks else _MEDIA_TAG_RUN
    if not run.search(text):
        return text
    return run.sub(_cut_tag_run, text)


def language_marked_on_every_word(text: Optional[str]) -> Optional[str]:
    """The base language code ('es' for '<lang es-419>') when every word of
    ``text`` sits inside marks of one language, else None.

    For a speaker that says a whole text with one voice and has no segmenter
    behind it (TTSRouter.synthesize, the recorded-voice path): a reply marked
    whole is spoken in that language.  Marks are paired as the segmenter
    pairs them: an open mark runs to its '</lang>' or to the end of the
    message, '</lang>' closes the nearest open mark, a close with no open is
    dropped.  A <music> element has no words.  A mark whose code cannot be
    read ('<lang español>'), or that no voice ladder of the router knows
    ('<lang zz>', '<lang spa>'), marks nothing, as in the Nunba segmenter:
    the speaker keeps the language it was asked for."""
    if not text or '<' not in text:
        return None
    # The router's own table of languages; it is the only caller.
    from integrations.channels.media.tts_router import LANG_ENGINE_PREFERENCE
    open_marks, seen = [], set()
    for i, part in enumerate(_MEDIA_TAG.split(_MUSIC_ELEMENT.sub(' ', text))):
        if i % 2 == 0:
            if any(ch.isalnum() for ch in part):
                seen.add(open_marks[-1] if open_marks else None)
            continue
        mark = _LANG_MARK.fullmatch(part)
        if mark is None:
            continue   # a sound tag
        if mark.group('close'):
            if open_marks:
                open_marks.pop()
            continue
        code = _LANG_CODE.fullmatch(mark.group('inside'))
        base = code.group('base').lower() if code else None
        open_marks.append(base if base in LANG_ENGINE_PREFERENCE else None)
    if len(seen) == 1:
        return next(iter(seen))
    return None


def speech_runs(text: Optional[str]) -> list:
    """``text`` as the runs a sentence splitter is fed, so a reply can be
    spoken one sentence at a time (Nunba tts.tts_engine.SentencePipeline
    ends a sentence after a run whose words end in '.', '!' or '?').

    A run is a word and the space after it.  A part inside a media tag or a
    language mark is one run, from its open tag to its close, so a sentence
    never ends inside a part that is sung, played or said in another
    language: the segmenter gets that part whole and says it as it said it
    in the whole reply.  A mark left open runs to the end of the text, as
    the segmenter reads it.  A sentence of one word goes with the run after
    it, and a last one with the run before it: the splitter drops a sentence
    too short to say ('No', 'OK'), and no word of the reply may be lost.
    ''.join(runs) is ``text`` without its leading space."""
    runs, word, depth = [], '', 0
    for i, part in enumerate(_MEDIA_TAG.split((text or '').lstrip())):
        if i % 2:
            depth = max(0, depth + (-1 if part.startswith('</') else 1))
        if i % 2 or depth:
            word += part
            continue
        for piece in re.findall(r'\s+|\S+', part):
            word += piece
            if piece.isspace():
                runs.append(word)
                word = ''
    if word:
        runs.append(word)

    def _ends(run):
        return run.rstrip().endswith(('.', '!', '?'))

    fed = []
    for run in runs:
        if fed and _ends(fed[-1]) and (len(fed) == 1 or _ends(fed[-2])):
            fed[-1] += run    # a sentence of one word: with the run after it
        else:
            fed.append(run)
    if len(fed) > 1 and _ends(fed[-2]) and len(fed[-1].split()) == 1:
        last = fed.pop()
        fed[-1] += last  # a last sentence of one word: with the one before
    return fed


def nothing_to_say(text: Optional[str]) -> bool:
    """True when ``text`` holds no letter and no digit: '.', '...', '** **',
    a lone emoji.  Every engine answers such text with no audio.  By
    content, not length: '5' is speech.  isalnum() knows every script."""
    return not any(ch.isalnum() for ch in (text or ''))


def strip_for_speech(text: str, source: Optional[str] = None) -> str:
    """Take out what is written for the eye and cannot be said: code,
    emphasis marks, headers, the address behind a named link, emoji.

    The one place this is decided.  normalize_for_tts runs it first, so
    every speaker gets it; a caller that only needs to know whether anything
    is left to say calls it directly.

    For every source: fenced and inline code go; a named link is said by
    its name; a PAIR of emphasis marks around words goes (_EMPHASIS_PAIR; a
    lone mark stays, so "5*4" and "b_ll" are said as written); a line made
    only of marks, a '*' list bullet and a stray run of '**' or '~~' go
    (_MARK_LINE, _BULLET_STAR, _STRAY_RUN; "2**3" stays); emoji go, and a
    zero-width joiner only when it is part of an emoji.

    ``source`` is the router's context hint.  A chat reply
    (CHAT_REPLY_SOURCE) is cut further, as the chat path cut it: bare links
    are dropped instead of being announced, [bracketed asides] and quote
    marks go (an apostrophe inside a word stays), a '#' run counts as a
    header anywhere, and white space becomes single spaces, after the
    lines were read as lines.

    Every other source keeps its links for rule_normalize to announce and
    keeps its line breaks; only a '#' run that opens a line is a header
    (also with marks glued to it: '#** Title');
    a keycap digit is said as the digit.  Text holding nothing that is cut
    comes back exactly as it came.
    """
    if not text:
        return text
    chat = source == CHAT_REPLY_SOURCE
    out = _CODE_BLOCK.sub('', text)
    out = _INLINE_CODE.sub('', out)
    out = _MD_LINK.sub(r'\1', out)
    if chat:
        out = _URL.sub('', out)
    out = _BULLET_STAR.sub('', out)
    for _ in range(3):      # '**a *b* c**' holds one pair inside another
        cut = _EMPHASIS_PAIR.sub(
            lambda m: m.group('keep') or m.group('words'), out)
        if cut == out:
            break
        out = cut
    if chat:
        out = _HEADER_ANYWHERE.sub('', out)
        out = _BRACKETED.sub('', out)
        out = _QUOTE_MARKS.sub('', out)
        out = _EMOJI_CHAT.sub('', out)
    else:
        out = _HEADER_LINE.sub('', out)
        out = _EMOJI.sub('', out)
    # The other marks that are never speech go last: every cut above reads
    # the text as it was written (a quote mark or a joiner next to a stray
    # run is judged by its real neighbours), and what those cuts leave bare
    # is caught too: the bullet is looked for again because '#* one' opens
    # with one only once the '#' is gone.  All of it before the chat cut
    # joins the lines: a rule and a bullet are known by their line.
    out = _MARK_LINE.sub('', out)
    out = _drop_underscore_rules(out)
    out = _STRAY_RUN.sub(_drop_stray_run, out)
    out = _BULLET_STAR.sub('', out)
    if chat:
        return re.sub(r'\s+', ' ', out).strip()
    if out == text:
        return text
    # Only the gaps the removals left: line breaks stay.
    return re.sub(r'[ \t]{2,}', ' ', out).strip()


# ─── Cache ─────────────────────────────────────────────────────────────

def _cache_dir() -> Path:
    base = Path(
        os.environ.get('HEVOLVE_CACHE_DIR')
        or (Path.home() / '.hevolve' / 'cache' / 'tts_normalize')
    )
    base.mkdir(parents=True, exist_ok=True)
    return base


def _cache_key(text: str, lang: str) -> str:
    h = hashlib.sha256(f'{lang}\x00{text}'.encode('utf-8')).hexdigest()
    return h[:32]


def _cache_get(text: str, lang: str) -> Optional[str]:
    try:
        p = _cache_dir() / f'{_cache_key(text, lang)}.json'
        if not p.exists():
            return None
        age = time.time() - p.stat().st_mtime
        if age > _CACHE_TTL_DAYS * 86400:
            p.unlink(missing_ok=True)
            return None
        return json.loads(p.read_text(encoding='utf-8')).get('normalized')
    except Exception:
        return None


def _cache_put(text: str, lang: str, normalized: str) -> None:
    try:
        p = _cache_dir() / f'{_cache_key(text, lang)}.json'
        tmp = p.with_suffix('.json.tmp')
        tmp.write_text(
            json.dumps({
                'lang': lang,
                'text': text[:200],  # truncated preview only; full text in hash
                'normalized': normalized,
                'ts': time.time(),
            }, ensure_ascii=False),
            encoding='utf-8',
        )
        tmp.replace(p)
    except Exception as e:
        logger.debug(f'tts_normalize cache write failed: {e}')


# ─── Rule pass ─────────────────────────────────────────────────────────

def _currency_word(symbol: str, lang: str) -> str:
    # Normalize "Rs." / "Rs " / "Rs" to the registry key "Rs"
    key = symbol.rstrip('. ').strip()
    entry = CURRENCY_WORDS.get(key) or CURRENCY_WORDS.get(symbol) or {}
    return entry.get(lang) or entry.get('default') or symbol


def _percent_word(lang: str) -> str:
    return PERCENT_WORDS.get(lang) or PERCENT_WORDS['default']


def _link_word(lang: str) -> str:
    return LINK_WORDS.get(lang) or LINK_WORDS['default']


def _at_dot(lang: str) -> tuple[str, str]:
    return AT_DOT_WORDS.get(lang) or AT_DOT_WORDS['default']


def _num_to_words(n: float, lang: str) -> Optional[str]:
    """Convert number to spoken words in target language via num2words.
    Returns None if unsupported.
    """
    if lang not in NUM2WORDS_LANGS:
        return None
    try:
        from num2words import num2words  # type: ignore
    except ImportError:
        return None
    try:
        # num2words doesn't always error on unsupported langs; try and catch
        return num2words(n, lang=lang)
    except (NotImplementedError, KeyError, ValueError):
        return None
    except Exception as e:
        logger.debug(f'num2words failed for {lang}: {e}')
        return None


def _expand_currency_number(match: re.Match, lang: str) -> str:
    """Replace <symbol><amount> with <amount-words> <currency-word>.
    E.g. Rs.200 → "two hundred rupees" (en) or "दो सौ रुपये" (hi).
    """
    symbol = match.group('sym')
    amount_str = match.group('amt').replace(',', '')
    try:
        amount = float(amount_str) if '.' in amount_str else int(amount_str)
    except ValueError:
        return match.group(0)
    words = _num_to_words(amount, lang)
    if words is None:
        words = _num_to_words(amount, 'en') or str(amount)
    return f'{words} {_currency_word(symbol, lang)}'


def _expand_standalone_number(match: re.Match, lang: str) -> str:
    """Replace bare numbers with words.  Falls through to original on failure."""
    raw = match.group(0).replace(',', '')
    try:
        n = float(raw) if '.' in raw else int(raw)
    except ValueError:
        return match.group(0)
    return _num_to_words(n, lang) or _num_to_words(n, 'en') or raw


def _expand_percent(match: re.Match, lang: str) -> str:
    """12.5% → 'twelve point five percent' (or target-lang equivalent)."""
    num_part = match.group('num').replace(',', '')
    try:
        n = float(num_part) if '.' in num_part else int(num_part)
    except ValueError:
        return match.group(0)
    words = _num_to_words(n, lang) or _num_to_words(n, 'en') or num_part
    return f'{words} {_percent_word(lang)}'


def _expand_url(match: re.Match, lang: str) -> str:
    return _link_word(lang)


def _expand_email(match: re.Match, lang: str) -> str:
    at, dot = _at_dot(lang)
    user = match.group('user')
    domain = match.group('domain')
    # Spell the domain dots too ("example.com" → "example dot com")
    domain_spoken = domain.replace('.', f' {dot} ')
    return f'{user} {at} {domain_spoken}'


def _expand_time(match: re.Match, lang: str) -> str:
    """2:30 PM → 'two thirty PM' (EN only — other langs fall through)."""
    if lang != 'en':
        return match.group(0)
    h = int(match.group('h'))
    m = int(match.group('m'))
    ampm = match.group('ampm') or ''
    h_words = _num_to_words(h, 'en') or str(h)
    if m == 0:
        return f'{h_words} o clock{" " + ampm if ampm else ""}'
    m_words = _num_to_words(m, 'en') or str(m)
    return f'{h_words} {m_words}{" " + ampm if ampm else ""}'


def rule_normalize(text: str, lang: str) -> str:
    """Apply all regex-based normalizations.  Deterministic, <1 ms.

    A media tag (_MEDIA_TAG) is passed through as written: its attributes
    are read by the segmenter, and duration='10' must not become 'ten'.
    """
    parts = _MEDIA_TAG.split(text)
    if len(parts) > 1:
        return ''.join(
            part if i % 2 else _rule_normalize_words(part, lang)
            for i, part in enumerate(parts))
    return _rule_normalize_words(text, lang)


def _rule_normalize_words(text: str, lang: str) -> str:
    out = text

    # Emails FIRST (before URL matcher eats the @-host)
    out = re.sub(
        r'(?P<user>[\w.+\-]+)@(?P<domain>[\w.\-]+\.[A-Za-z]{2,})',
        lambda m: _expand_email(m, lang),
        out,
    )

    # URLs
    out = re.sub(
        r'https?://\S+',
        lambda m: _expand_url(m, lang),
        out,
    )

    # Currency: $100 / ₹200 / Rs.200 / €50.25 — optional dot/comma in amount
    out = re.sub(
        r'(?P<sym>\$|₹|€|£|¥|₩|₽|Rs\.?)\s?(?P<amt>[\d,]+(?:\.\d+)?)',
        lambda m: _expand_currency_number(m, lang),
        out,
    )

    # Percent
    out = re.sub(
        r'(?P<num>[\d,]+(?:\.\d+)?)\s?%',
        lambda m: _expand_percent(m, lang),
        out,
    )

    # Time HH:MM with optional AM/PM
    out = re.sub(
        r'\b(?P<h>\d{1,2}):(?P<m>\d{2})\s?(?P<ampm>AM|PM|am|pm)?\b',
        lambda m: _expand_time(m, lang),
        out,
    )

    # Standalone numbers LAST — catches any residual bare digits.
    # Only target ASCII digits; Indic digits (০-৯ ०-९ etc.) stay intact.
    out = re.sub(
        r'\b\d[\d,]*(?:\.\d+)?\b',
        lambda m: _expand_standalone_number(m, lang),
        out,
    )

    return out


# ─── LLM fallback ──────────────────────────────────────────────────────

def _has_residual_tokens(text: str) -> bool:
    """True if rule-normalized text still contains digits or unspoken
    acronyms that TTS would stumble on.
    """
    return bool(_RESIDUAL_PATTERN.search(text))


_BUS = None  # the one bus the fallback below builds (see there)


def _get_model_bus():
    """Resolve the local ModelBus singleton.

    Tries legacy module-level accessors first (used by several other
    call sites), then falls back to constructing ModelBusService lazily.
    Returns None if the model_bus module is absent or construction fails
    — caller MUST handle None gracefully.
    """
    try:
        from integrations.agent_engine import model_bus_service as _mbs
    except ImportError:
        return None
    # Prefer whatever accessor the rest of the codebase agrees on
    for attr in ('get_model_bus', 'get_model_bus_service'):
        fn = getattr(_mbs, attr, None)
        if callable(fn):
            try:
                return fn()
            except Exception as e:
                logger.debug(f'{attr}() failed: {e}')
    # Fallback: construct directly, ONCE.  A new bus starts with no backends,
    # so each call re-ran discovery (its health probes, in a row) before the
    # model was even asked: the likely cause of a clean-up holding a voice
    # reply for 16.6 s (hevolve-66e6's 24 h log audit K8 and review D2,
    # 28 Nov 2026).  One kept bus discovers once, and again on its own when
    # every backend it knows is dead (ModelBusService._route_llm).
    global _BUS
    if _BUS is not None:
        return _BUS
    try:
        _BUS = _mbs.ModelBusService()
        return _BUS
    except Exception as e:
        logger.debug(f'ModelBusService() failed: {e}')
        return None


def _llm_normalize(text: str, lang: str,
                   budget: float = _LLM_TIMEOUT_SEC) -> Optional[str]:
    """Ask the local 0.8B model to expand remaining unspeakable tokens.
    Returns None on timeout, error, or backend absence.

    ``budget`` (seconds): an answer that took longer is not used.  It is NOT
    handed to the bus as a timeout: a leg the bus sees time out is marked
    dead in its class-wide health cache for 15-300 s, so one slow clean-up
    would send every other caller off the local model (hevolve-66e6's review
    D3, 28 Nov 2026).  The wait itself is bounded once the bus takes a
    caller's deadline (theirs, through hartos-91).
    """
    bus = _get_model_bus()
    if bus is None:
        return None

    prompt = (
        f'Normalize the following text for text-to-speech in {lang}.\n'
        f'Expand numbers, currency, units, dates, and abbreviations into '
        f'their spoken form in {lang}.  Keep all other content unchanged. '
        f'Return ONLY the normalized text, no commentary.\n\n'
        f'Text: {text}\n'
        f'Normalized:'
    )

    try:
        t0 = time.time()
        result = bus.infer(
            model_type='llm',
            prompt=prompt,
            options={'max_tokens': min(512, len(text) * 3), 'temperature': 0.0},
        )
        if (time.time() - t0) > budget:
            logger.debug(f'tts_normalize LLM call exceeded {budget:.1f}s — using rule output')
            return None
        if isinstance(result, dict) and 'response' in result:
            response = result['response'].strip()
            # Guard: LLM sometimes echoes the prompt; strip "Normalized:" prefix
            if response.lower().startswith('normalized:'):
                response = response[len('normalized:'):].strip()
            return response or None
        return None
    except Exception as e:
        logger.debug(f'tts_normalize LLM fallback failed: {e}')
        return None


def _llm_normalize_keeping_gaps(part: str, lang: str, deadline: float) -> str:
    """One run of words between media tags, rewritten by the model with the
    white space around it kept (the model's answer comes back stripped, and
    'Hi </sing>' must not become 'Hi</sing>').  The runs of one line share
    one budget, ending at ``deadline`` (time.time()): once it is spent no
    further run is asked.  A run already asked can still wait as long as the
    bus lets it (the bus has no caller deadline yet) and its late answer is
    then not used.  The run as it was when
    the model gives nothing or the budget is spent."""
    words = part.strip()
    left = deadline - time.time()
    out = _llm_normalize(words, lang, left) if words and left > 0.05 else None
    if not out:
        return part
    lead = part[:len(part) - len(part.lstrip())]
    trail = part[len(part.rstrip()):]
    return f'{lead}{out}{trail}'


# ─── Public API ────────────────────────────────────────────────────────

def normalize_for_tts(
    text: str,
    lang: str = 'en',
    use_llm: bool = True,
    source: Optional[str] = None,
) -> str:
    """Normalize text so TTS can pronounce everything.

    Pipeline:
      0. Markup that is not speech goes (strip_for_speech)
      1. Cache lookup → return if hit
      2. Rule pass (num2words + regex)
      3. If residual digits / acronyms remain AND use_llm → LLM pass
      4. Cache the final result

    Args:
        text: Raw text (may contain currency, numbers, URLs, acronyms)
        lang: Target ISO 639-1 language code
        use_llm: If False, skip LLM fallback (faster, but residual tokens
                 may remain).  Use when caller is latency-sensitive.
        source: The router's context hint (tts_router.SOURCE_URGENCY key).
                Decides how links are spoken: see strip_for_speech.

    Returns:
        Normalized text safe for any TTS engine.
    """
    if not text or not text.strip():
        return text

    # Before the cache lookup: the cache is keyed by the text that is said.
    text = strip_for_speech(text, source)
    if not text.strip():
        return text
    # A media tag left open (or closed that never opened) is not read out:
    # the segmenter takes only whole pairs and would say the bare tag, while
    # the chat shows the words (words_without_media_tags).  The words are
    # spoken, unsung (design review 1, item 4, 28 Nov 2026).  A language
    # mark stays: the segmenter still speaks that part in its language.
    if '<' in text and not _media_tags_balanced(text):
        text = words_without_media_tags(text, keep_language_marks=True)

    lang = (lang or 'en').lower().split('-')[0].split('_')[0]

    cached = _cache_get(text, lang)
    if cached is not None:
        return cached

    normalized = rule_normalize(text, lang)

    if use_llm and _has_residual_tokens(normalized):
        parts = _MEDIA_TAG.split(normalized)
        if len(parts) > 1:
            # The model rewrites words only: a media tag reaches the
            # segmenter as written (a rewrite could drop or reword it, and a
            # digit in a tag's own attribute sent the whole line to it).
            deadline = time.time() + _LLM_TIMEOUT_SEC
            normalized = ''.join(
                part if i % 2 or not _has_residual_tokens(part)
                else _llm_normalize_keeping_gaps(part, lang, deadline)
                for i, part in enumerate(parts))
        else:
            llm_out = _llm_normalize(normalized, lang)
            if llm_out:
                normalized = llm_out

    _cache_put(text, lang, normalized)
    return normalized
