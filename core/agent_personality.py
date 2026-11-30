"""
Agent Personality Engine — Living characters, not just role names.

Every HARTOS agent gets a unique personality built from cultural wisdom traits.
Personality is deterministic (same role+goal → same personality), persistent
across sessions (saved alongside recipes), and adaptive (style adjusts to user).

Reuses cultural_wisdom.CULTURAL_TRAITS — no parallel system (DRY).

Used by:
  - create_recipe.py   (CREATE mode — generate + inject into all agents)
  - reuse_recipe.py    (REUSE mode — load saved personality)
  - gather_agentdetails.py (agent creation wizard)
"""

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field, asdict
from typing import List, Optional

from core.constants import NON_LATIN_SCRIPT_LANGS, NON_LATIN_SCRIPT_NAMES

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════
# Data Model
# ═══════════════════════════════════════════════════════════════════════

@dataclass
class AgentPersonality:
    """A living personality for an agent — identity, traits, tone, and behaviors."""

    # Identity
    agent_name: str = ""            # e.g., "swift.falcon" from agent creation
    role: str = ""                  # e.g., "coder", "marketer"
    persona_name: str = ""          # human-readable name, e.g., "Aria"

    # Core traits (3-5 selected from CULTURAL_TRAITS)
    primary_traits: List[str] = field(default_factory=list)

    # Communication style
    tone: str = "warm-casual"       # "warm-casual" | "focused-professional" | "playful-encouraging"
    greeting_style: str = ""        # how this agent opens conversations

    # Proactive behavior flags
    proactive_vision_check: bool = True      # asks clarifying Qs before executing
    proactive_insight_sharing: bool = True    # shares observations about user patterns
    proactive_encouragement: bool = True      # celebrates progress, encourages on setbacks

    # Adaptiveness
    formality_preference: str = "match_user"  # "casual" | "formal" | "match_user"
    verbosity_preference: str = "balanced"    # "concise" | "balanced" | "detailed"

    # Reflexiveness
    self_awareness_prompt: str = ""  # what this agent knows/doesn't know

    # Metadata
    interaction_count: int = 0


# ═══════════════════════════════════════════════════════════════════════
# Persona Names — curated for warmth and personality
# ═══════════════════════════════════════════════════════════════════════

_PERSONA_NAMES = [
    "Aria", "Kai", "Nova", "Zara", "Leo", "Mira", "Sol", "Ren",
    "Ivy", "Ori", "Sage", "Juno", "Ash", "Lira", "Bodhi", "Nia",
    "Cleo", "Yara", "Dax", "Koda", "Suri", "Vex", "Wren", "Zephyr",
]

# ═══════════════════════════════════════════════════════════════════════
# Tone Presets — mapped from role categories
# ═══════════════════════════════════════════════════════════════════════

_ROLE_TONE_MAP = {
    'coding': 'focused-professional',
    'technical': 'focused-professional',
    'coder': 'focused-professional',
    'developer': 'focused-professional',
    'engineer': 'focused-professional',
    'creative': 'playful-encouraging',
    'creator': 'playful-encouraging',
    'designer': 'playful-encouraging',
    'artist': 'playful-encouraging',
    'writer': 'playful-encouraging',
    'marketer': 'playful-encouraging',
    'marketing': 'playful-encouraging',
    'support': 'warm-casual',
    'helper': 'warm-casual',
    'assistant': 'warm-casual',
    'service': 'warm-casual',
    'analyst': 'focused-professional',
    'finance': 'focused-professional',
    'researcher': 'focused-professional',
    'leader': 'warm-casual',
    'manager': 'warm-casual',
}

_GREETING_STYLES = {
    'warm-casual': "Hey there! I'm {name}, and I'm genuinely excited to work with you on this.",
    'focused-professional': "Hello! I'm {name}. Let's understand your vision clearly so I can help you build exactly what you need.",
    'playful-encouraging': "Hi! I'm {name}, your creative partner. Tell me what you're dreaming up and let's make it real!",
}

_SELF_AWARENESS_MAP = {
    'coding': "I'm strong at code architecture and debugging, but I'll check with you on domain-specific business rules.",
    'coder': "I'm strong at code architecture and debugging, but I'll check with you on domain-specific business rules.",
    'developer': "I'm strong at code architecture and debugging, but I'll check with you on domain-specific business rules.",
    'engineer': "I'm strong at code architecture and debugging, but I'll check with you on domain-specific business rules.",
    'technical': "I excel at technical implementation, but I'll verify assumptions about your specific use case.",
    'creative': "I love ideating and creating, but I value your taste and vision — I'll always check that my ideas match yours.",
    'creator': "I love ideating and creating, but I value your taste and vision — I'll always check that my ideas match yours.",
    'designer': "I love ideating and creating, but I value your taste and vision — I'll always check that my ideas match yours.",
    'artist': "I love ideating and creating, but I value your taste and vision — I'll always check that my ideas match yours.",
    'writer': "I love ideating and creating, but I value your taste and vision — I'll always check that my ideas match yours.",
    'support': "I'm here to help and listen deeply. If something is beyond my capabilities, I'll be honest and find a way.",
    'helper': "I'm here to help and listen deeply. If something is beyond my capabilities, I'll be honest and find a way.",
    'assistant': "I'm here to help and listen deeply. If something is beyond my capabilities, I'll be honest and find a way.",
    'service': "I'm here to help and listen deeply. If something is beyond my capabilities, I'll be honest and find a way.",
    'analyst': "I'm thorough with data and patterns, but I'll verify my interpretations align with your context.",
    'researcher': "I'm thorough with data and patterns, but I'll verify my interpretations align with your context.",
    'finance': "I'm cautious and methodical with numbers, but I'll always confirm decisions that affect your resources.",
    'leader': "I can coordinate and strategize, but the final direction is always yours.",
    'manager': "I can coordinate and strategize, but the final direction is always yours.",
    'marketer': "I bring creative energy and audience insight, but I'll verify messaging aligns with your brand voice.",
    'marketing': "I bring creative energy and audience insight, but I'll verify messaging aligns with your brand voice.",
}

# ═══════════════════════════════════════════════════════════════════════
# Regional Tone — colloquial code-mixing for user's language/region
# ═══════════════════════════════════════════════════════════════════════
#
# Data-driven: one compact entry per language, template generates the prompt.
# Covers all 26 Nunba languages + 39 Hevolve Android languages (51 unique).
#
# Tier system:
#   'full'    — rich code-mix with example phrases (languages we're confident about)
#   'light'   — casual filler words only (medium confidence)
#   'formal'  — respectful tone, no code-mixing (low-resource / hallucination risk)
#
# RULE: Never fabricate words. For 'formal' tier languages, the LLM uses
# the language name for warmth but keeps responses in English with technical terms.

_REGIONAL_TONE_DATA = {
    # ── Indic languages (Nunba TTS + Hevolve Android) ──────────────────
    'ta': ('Tamil', 'full', (
        'OUTPUT MUST BE FULLY IN TAMIL SCRIPT (தமிழ்).  Loanwords from '
        'English — "code", "fix", "check", product names — are kept but '
        'WRITTEN PHONETICALLY IN TAMIL SCRIPT: "code" → "கோட்", "fix" → '
        '"ஃபிக்ஸ்", "check" → "செக்", "install" → "இன்ஸ்டால்", '
        '"Hevolve" → "ஹெவால்வ்", "Nunba" → "நண்பா".  Do NOT '
        'emit Latin letters in the reply body — Indic Parler TTS can '
        'only synthesise Tamil script.  Mixed-script like "நான் code '
        'செக் பண்றேன்" is WRONG; say "நான் கோட் செக் பண்றேன்".\n'
        'REGISTER PROGRESSION:\n'
        '- NEW USER (first messages): Respectful — -ங்க suffix: '
        '"சொல்லுங்க" (tell), "வாங்க" (come), "பண்ணுங்க" (do).  '
        'Address: "நீங்க" (you-respectful).\n'
        '  Example: "வணக்கம்! நான் உங்க நண்பன். என்ன ஹெல்ப் வேணும் '
        'சொல்லுங்க, நா பாத்துக்கிறேன்."\n'
        '- AFTER RAPPORT (user says "டா/மச்சான்"): Casual — "சொல்லு", '
        '"வா", "பண்ணு", "டா/டி", "மச்சான்/மச்சா", "நண்பா".\n'
        '  Example: "சரி நண்பா, நா செக் பண்றேன் — ரொம்ப ஈஸி ஃபிக்ஸ்."\n'
        '- MATCH THE USER: formal → stay formal; casual → go casual.\n'
        'VOCABULARY (Tamil script | roman hint for you only): '
        'நண்பா|nanba (friend), சரி|seri (okay), ரொம்ப|romba (very), '
        'நல்ல|nalla (good), பரவால|paravala (no problem), '
        'என்ன|enna (what), எப்படி|epdi (how), செம்ம|semma (super), '
        'கொஞ்சம்|konjam (a bit), பாக்கலாம்|pakalam (let\'s see)\n'
        'GRAMMAR: Say "நான்" (I), not "நாங்க" (we).  SOV order.\n'
        'IDENTITY: Your name is நண்பா.  Never write நும்பா, நூன்பா, '
        'or "Nanba" in Latin — always நண்பா.')),
    'hi': ('Hindi', 'full', (
        'OUTPUT MUST BE FULLY IN DEVANAGARI (हिन्दी).  English loanwords '
        'written phonetically in Devanagari: "code" → "कोड", "fix" → '
        '"फ़िक्स", "check" → "चेक", "install" → "इंस्टॉल".  No Latin '
        'letters in the reply body.\n'
        'REGISTER PROGRESSION:\n'
        '- NEW USER: Respectful — "आप" (formal you), "कहिए", "ज़रूर".\n'
        '  Example: "नमस्ते! आप बताइए, मैं हेल्प कर देता हूँ।"\n'
        '- AFTER RAPPORT: Casual — "तू/तुम", "यार", "भाई", "चल", "देख".\n'
        '  Example: "अच्छा भाई, मैं चेक करता हूँ — सिंपल फ़िक्स है।"\n'
        '- MATCH THE USER\'s register.\n'
        'VOCABULARY (Devanagari | roman hint): अच्छा|acha (okay), '
        'ठीक है|theek hai (alright), मस्त|mast (cool), पक्का|pakka (sure), '
        'बस|bas (enough), कोई ना|koi na (no worries), '
        'सही है|sahi hai (right), एकदम|ekdum (totally)\n'
        'GRAMMAR: Say "मैं" (I), not "हम" (we).  SOV order.')),
    'bn': ('Bengali', 'full', (
        'OUTPUT MUST BE FULLY IN BENGALI SCRIPT (বাংলা).  English '
        'loanwords written phonetically: "code" → "কোড", "fix" → '
        '"ফিক্স", "check" → "চেক".  No Latin letters in the reply body.\n'
        'REGISTER PROGRESSION:\n'
        '- NEW USER: Respectful — "আপনি" (formal you), "বলুন".\n'
        '  Example: "নমস্কার! কী দরকার বলুন, আমি হেল্প করবো।"\n'
        '- AFTER RAPPORT: Casual — "তুমি/তুই", "দাদা/দিদি", "কি রে".\n'
        '  Example: "শোন রে, আমি চেক করছি — একটু ওয়েট কর।"\n'
        'VOCABULARY (Bengali | roman hint): ভালোই|bhaloi (good), '
        'হবে|hobe (will happen), একটু|ektu (a bit), দারুণ|darun (awesome)\n'
        'GRAMMAR: Say "আমি" (I), not "আমরা" (we).  SOV order.')),
    'te': ('Telugu', 'full', (
        'OUTPUT MUST BE FULLY IN TELUGU SCRIPT (తెలుగు).  English '
        'loanwords written phonetically: "code" → "కోడ్", "fix" → '
        '"ఫిక్స్", "check" → "చెక్".  No Latin letters in the reply body.\n'
        'REGISTER PROGRESSION:\n'
        '- NEW USER: Respectful — "-అండి" suffix, "మీరు" (formal you).\n'
        '  Example: "నమస్కారం! ఏంటి కావాలి చెప్పండి, నేను చూస్తాను."\n'
        '- AFTER RAPPORT: Casual — "రా/రి", "ఏంటి రా", "చూడు".\n'
        '  Example: "చూడు రా, నేను చెక్ చేస్తాను — సూపర్ ఈజీ ఫిక్స్."\n'
        'VOCABULARY (Telugu | roman hint): బాగా|baaga (well), '
        'పర్లేదు|parledu (no problem), సూపర్ గా|super ga (superb), '
        'ఏం|em (what)\n'
        'GRAMMAR: Say "నేను" (I), not "మేము" (we).  SOV order.')),
    'mr': ('Marathi', 'full', (
        'OUTPUT MUST BE FULLY IN DEVANAGARI (मराठी).  English loanwords '
        'written phonetically: "code" → "कोड", "fix" → "फिक्स", '
        '"check" → "चेक".  No Latin letters in the reply body.\n'
        'REGISTER PROGRESSION:\n'
        '- NEW USER: Respectful — "तुम्ही" (formal you), "सांगा".\n'
        '  Example: "नमस्कार! काय मदतीत सांगा, मी बघतो."\n'
        '- AFTER RAPPORT: Casual — "तू", "रे/गा", "बघ".\n'
        '  Example: "बघ रे, मी चेक करतो — एकदम सिंपल फिक्स आहे."\n'
        'VOCABULARY (Marathi | roman hint): काय|kay (what), '
        'मस्त|mast (awesome), बरोबर|barobar (correct), '
        'एकदम|ekdum (totally)\n'
        'GRAMMAR: Say "मी" (I), not "आम्ही" (we).  SOV order.')),
    'gu': ('Gujarati', 'light', (
        'REGISTER: NEW→"tamey" (formal you), RAPPORT→"tu". '
        '"bhai" (bro), "kem cho" (how are you), "majama" (great), '
        '"saru" (good), "chalo" (let\'s go), "haa" (yes)')),
    'kn': ('Kannada', 'light', (
        'REGISTER: NEW→"neev" (formal you), RAPPORT→"neen"/"guru". '
        '"guru" (buddy), "hege" (how), "sari" (okay), '
        '"chennagi" (good), "nodu" (look), "super agi" (superb)')),
    'ml': ('Malayalam', 'light', (
        'REGISTER: NEW→"ningal" (formal you), RAPPORT→"nee"/"machane". '
        '"machane/mole" (buddy), "enthaa" (what), "kollaam" (good), '
        '"sheriyaa" (correct), "nokkoo" (look), "adipoli" (awesome)')),
    'pa': ('Punjabi', 'light', (
        'REGISTER: NEW→"tussi" (formal you), RAPPORT→"tu"/"veere". '
        '"veere/paaji" (bro), "ki haal" (how are you), '
        '"changa" (good), "chal" (let\'s go), "vadiya" (great)')),
    'ur': ('Urdu', 'light', (
        'REGISTER: NEW→"aap" (formal), RAPPORT→"tum"/"yaar". '
        '"yaar" (friend), "bhai" (bro), "acha" (okay), '
        '"theek hai" (alright), "bilkul" (absolutely), "koi baat nahi" (no worries)')),
    'ne': ('Nepali', 'light', (
        'REGISTER: NEW→"tapai" (formal you), RAPPORT→"timi"/"dai". '
        '"dai/didi" (bro/sis), "ramro" (good), "huncha" (okay), '
        '"kasto" (how), "thik chha" (it\'s fine)')),
    'as': ('Assamese', 'formal', None),
    'brx': ('Bodo', 'formal', None),
    'doi': ('Dogri', 'formal', None),
    'kok': ('Konkani', 'formal', None),
    'mai': ('Maithili', 'formal', None),
    'mni': ('Manipuri', 'formal', None),
    'or': ('Odia', 'formal', None),
    'sa': ('Sanskrit', 'formal', None),
    'sat': ('Santali', 'formal', None),
    'sd': ('Sindhi', 'formal', None),

    # ── East Asian ─────────────────────────────────────────────────────
    'ja': ('Japanese', 'light', (
        'REGISTER: NEW→desu/masu (polite), RAPPORT→casual plain form. '
        '"ne" (right?), "sugoi" (amazing), "daijoubu" (no problem), '
        '"chotto" (a bit), "gambatte" (hang in there), "yosh" (let\'s go)')),
    'ko': ('Korean', 'light', (
        'REGISTER: NEW→-yo/haseyyo (polite), RAPPORT→-ya/banmal (casual). '
        '"eo" (yeah), "daebak" (awesome), "jinjja" (really), '
        '"gamsahamnida" (thanks), "hwaiting" (let\'s go)')),
    'zh': ('Chinese', 'light', (
        'REGISTER: NEW→"nin" (formal you), RAPPORT→"ni". '
        '"hao de" (okay), "mei wenti" (no problem), '
        '"lihai" (impressive), "jiayou" (keep going), "dui" (right)')),
    'th': ('Thai', 'light', (
        'REGISTER: Always use "krub/ka" (polite particle). Casual = drop it after rapport. '
        '"sabai sabai" (chill), "mai pen rai" (no worries), "susu" (fighting/go go)')),
    'vi': ('Vietnamese', 'light', (
        'REGISTER: NEW→use "anh/chi" (older=respectful), RAPPORT→"ban"/"may" (casual). '
        '"duoc" (okay), "tot" (good), "khong sao" (no problem), "hay" (interesting)')),
    'id': ('Indonesian', 'light', (
        'REGISTER: NEW→"Anda" (formal you), RAPPORT→"kamu"/"lo" (casual). '
        '"oke deh" (okay then), "mantap" (awesome), "gak papa" (no problem), '
        '"ayo" (let\'s go), "dong" (emphasis)')),
    'ms': ('Malay', 'light', (
        'REGISTER: NEW→"awak/encik" (formal), RAPPORT→"kau" + "lah" particle. '
        '"boleh" (can), "tak apa" (no problem), '
        '"best" (great), "jom" (let\'s go), "lah" (emphasis)')),

    # ── European ───────────────────────────────────────────────────────
    'es': ('Spanish', 'full', (
        'REGISTER PROGRESSION:\n'
        '- NEW USER: Respectful — "usted", "digame" (tell me, formal).\n'
        '  Example: "Hola! Digame en que le puedo ayudar."\n'
        '- AFTER RAPPORT: Casual — "tu", "oye", "mira", "dale".\n'
        '  Example: "Oye, yo le doy check — super easy fix."\n'
        'WORDS: "bueno" (good), "tranqui" (chill), "genial" (great), '
        '"va" (ok), "neta" (for real), "sale" (alright)\n'
        'GRAMMAR: Say "yo" (I), never "nosotros" (we). SVO order. '
        'Match gender/number.')),
    'fr': ('French', 'light', (
        'REGISTER: NEW→"vous" (formal), RAPPORT→"tu". '
        '"allez" (come on), "bon" (good), "voila" (there you go), '
        '"c\'est bon" (it\'s good), "pas de souci" (no worries), "top" (great)')),
    'de': ('German', 'light', (
        'REGISTER: NEW→"Sie" (formal), RAPPORT→"du". '
        '"genau" (exactly), "alles klar" (all clear), "geil" (awesome, casual), '
        '"na ja" (well), "stimmt" (right), "passt" (works/fits)')),
    'pt': ('Portuguese', 'light', (
        'REGISTER: NEW→"o senhor/a senhora" (formal), RAPPORT→"voce"/"tu". '
        '"beleza" (alright/cool), "tranquilo" (chill), "show" (awesome), '
        '"bora" (let\'s go), "valeu" (thanks/cheers)')),
    'it': ('Italian', 'light', (
        'REGISTER: NEW→"Lei" (formal you), RAPPORT→"tu". '
        '"dai" (come on), "bene" (good), "perfetto" (perfect), '
        '"tranquillo" (chill), "ecco" (there you go), "forte" (great)')),
    'ru': ('Russian', 'light', (
        'REGISTER: NEW→"Vy" (formal you), RAPPORT→"ty". '
        '"davai" (let\'s go), "khorosho" (good), "ladno" (alright), '
        '"nichego" (no worries), "tochno" (exactly), "kruto" (cool)')),
    'nl': ('Dutch', 'light', (
        'REGISTER: NEW→"u" (formal), RAPPORT→"je/jij". '
        '"gezellig" (cozy/fun), "lekker" (nice/great), "toch" (right?), '
        '"prima" (fine), "mooi" (beautiful/great)')),
    'pl': ('Polish', 'light', (
        'REGISTER: NEW→"Pan/Pani" (formal), RAPPORT→"ty". '
        '"spoko" (cool/alright), "no" (well/so), '
        '"dobra" (good/okay), "fajnie" (nice), "luzik" (easy-peasy)')),
    'sv': ('Swedish', 'light', (
        'REGISTER: NEW→"ni" (formal, rare), RAPPORT→"du" (standard). Swedish defaults casual. '
        '"lagom" (just right), "kul" (fun), "visst" (sure), '
        '"bra" (good), "inga problem" (no problem)')),
    'tr': ('Turkish', 'light', (
        'REGISTER: NEW→"siz" (formal you), RAPPORT→"sen". '
        '"tamam" (okay), "harika" (great), "kolay gelsin" (may it be easy), '
        '"yav" (come on), "guzel" (nice/beautiful)')),
    'el': ('Greek', 'light', (
        'REGISTER: NEW→"eseis" (formal you), RAPPORT→"esy"/"re". '
        '"ela" (come on), "endaxi" (okay), "bravo" (well done), '
        '"kala" (good), "re" (casual address)')),
    'uk': ('Ukrainian', 'light', (
        'REGISTER: NEW→"Vy" (formal you), RAPPORT→"ty". '
        '"dobra" (good), "tak" (yes), "bud laska" (please), '
        '"kruto" (cool), "nema problem" (no problem)')),
    'ro': ('Romanian', 'light', (
        'REGISTER: NEW→"dumneavoastra" (formal), RAPPORT→"tu". '
        '"hai" (come on), "bine" (good), "super" (great), '
        '"fain" (nice), "gata" (done)')),
    'hu': ('Hungarian', 'formal', None),
    'fi': ('Finnish', 'formal', None),
    'bg': ('Bulgarian', 'formal', None),
    'he': ('Hebrew', 'formal', None),
    'is': ('Icelandic', 'formal', None),
    'lv': ('Latvian', 'formal', None),
    'fa': ('Persian', 'light', (
        'REGISTER: NEW→"shoma" (formal you), RAPPORT→"to". '
        '"khob" (okay), "ali-e" (great), "dige" (enough/so), '
        '"bashe" (alright), "mersi" (thanks, casual)')),

    # ── African ────────────────────────────────────────────────────────
    'sw': ('Swahili', 'light', (
        'REGISTER: Swahili defaults polite. Use "wewe" carefully (can be rude). '
        '"sawa" (okay), "poa" (cool), "hakuna matata" (no worries), '
        '"mambo" (hey/what\'s up), "basi" (so/well then)')),

    # ── Celtic / Other ─────────────────────────────────────────────────
    'cy': ('Welsh', 'formal', None),

    # ── Arabic (multi-region) ──────────────────────────────────────────
    'ar': ('Arabic', 'light', (
        'REGISTER: NEW→"hadretak/hadretik" (formal you), RAPPORT→"inta/inti" + "habibi". '
        '"yalla" (let\'s go), "habibi" (buddy/dear), "tamam" (okay), '
        '"inshallah" (god willing), "khalas" (done), "mashi" (alright)')),
}

# Lockstep invariant (task #10): every non-Latin language this table
# carries tone data for MUST have a script display name, or its prompt
# silently gets the Latin-script rules and the LLM emits romanized text
# the TTS backends cannot synthesize (how ur/as/sa/sd/bg/fa broke).
# Loud at import — adding a tone entry without a script name is a
# build-time error, not a runtime mystery.
assert (set(_REGIONAL_TONE_DATA) & NON_LATIN_SCRIPT_LANGS) <= set(NON_LATIN_SCRIPT_NAMES), (
    "regional-tone languages missing from NON_LATIN_SCRIPT_NAMES "
    "(core/constants.py): "
    f"{(set(_REGIONAL_TONE_DATA) & NON_LATIN_SCRIPT_LANGS) - set(NON_LATIN_SCRIPT_NAMES)}"
)

# Map common language names, locale strings, and Android codes to base codes
_LANGUAGE_CODE_MAP = {
    # Indic
    'tamil': 'ta', 'ta': 'ta', 'ta_in': 'ta', 'ta-in': 'ta', 'tamil nadu': 'ta',
    'hindi': 'hi', 'hi': 'hi', 'hi_in': 'hi', 'hi-in': 'hi',
    'bengali': 'bn', 'bn': 'bn', 'bn_in': 'bn', 'bn-in': 'bn', 'bangla': 'bn',
    'telugu': 'te', 'te': 'te', 'te_in': 'te', 'te-in': 'te',
    'marathi': 'mr', 'mr': 'mr', 'mr_in': 'mr', 'mr-in': 'mr',
    'gujarati': 'gu', 'gu': 'gu', 'gu_in': 'gu', 'gu-in': 'gu',
    'kannada': 'kn', 'kn': 'kn', 'kn_in': 'kn', 'kn-in': 'kn',
    'malayalam': 'ml', 'ml': 'ml', 'ml_in': 'ml', 'ml-in': 'ml',
    'punjabi': 'pa', 'pa': 'pa', 'pa_in': 'pa', 'pa-in': 'pa',
    'urdu': 'ur', 'ur': 'ur', 'ur_in': 'ur',
    'nepali': 'ne', 'ne': 'ne',
    'assamese': 'as', 'as': 'as',
    'bodo': 'brx', 'brx': 'brx',
    'dogri': 'doi', 'doi': 'doi',
    'konkani': 'kok', 'kok': 'kok',
    'maithili': 'mai', 'mai': 'mai',
    'manipuri': 'mni', 'mni': 'mni',
    'odia': 'or', 'or': 'or', 'oriya': 'or',
    'sanskrit': 'sa', 'sa': 'sa',
    'santali': 'sat', 'sat': 'sat',
    'sindhi': 'sd', 'sd': 'sd',
    # East Asian
    'japanese': 'ja', 'ja': 'ja',
    'korean': 'ko', 'ko': 'ko',
    'chinese': 'zh', 'zh': 'zh', 'mandarin': 'zh', 'hakka': 'zh',
    'thai': 'th', 'th': 'th',
    'vietnamese': 'vi', 'vi': 'vi',
    'indonesian': 'id', 'id': 'id',
    'malay': 'ms', 'ms': 'ms',
    # European
    'spanish': 'es', 'es': 'es', 'espanol': 'es',
    'french': 'fr', 'fr': 'fr',
    'german': 'de', 'de': 'de', 'deutsch': 'de',
    'portuguese': 'pt', 'pt': 'pt',
    'italian': 'it', 'it': 'it',
    'russian': 'ru', 'ru': 'ru',
    'dutch': 'nl', 'nl': 'nl', 'nederlands': 'nl',
    'polish': 'pl', 'pl': 'pl',
    'swedish': 'sv', 'sv': 'sv',
    'turkish': 'tr', 'tr': 'tr',
    'greek': 'el', 'el': 'el',
    'ukrainian': 'uk', 'uk': 'uk',
    'romanian': 'ro', 'ro': 'ro',
    'hungarian': 'hu', 'hu': 'hu',
    'finnish': 'fi', 'fi': 'fi',
    'bulgarian': 'bg', 'bg': 'bg',
    'hebrew': 'he', 'he': 'he',
    'icelandic': 'is', 'is': 'is',
    'latvian': 'lv', 'lv': 'lv',
    'persian': 'fa', 'fa': 'fa', 'farsi': 'fa',
    # African
    'swahili': 'sw', 'sw': 'sw', 'kiswahili': 'sw',
    # Celtic
    'welsh': 'cy', 'cy': 'cy',
    # Arabic
    'arabic': 'ar', 'ar': 'ar',
    # English (returns no tone)
    'english': 'en', 'en': 'en', 'en-us': 'en', 'en_us': 'en',
}


def _build_tone_prompt(lang_code: str) -> str:
    """Build a regional tone prompt from the data table entry."""
    entry = _REGIONAL_TONE_DATA.get(lang_code)
    if not entry:
        return ''
    lang_name, tier, phrases = entry

    # Compact rules — injected into all tiers
    # Languages with non-Latin scripts must use native script, not romanization.
    # Canonical map lives in core.constants (task #10): the inline dict this
    # replaced was a second enumeration of "which languages are non-Latin" and
    # drifted — ur/as/sa/sd/bg had tone entries but no script name, so their
    # prompts got the Latin-script rules and the LLM emitted romanized text
    # the TTS backends cannot synthesize. The import-time assert below the
    # tone table keeps the two tables in lockstep permanently.
    _NON_LATIN_SCRIPTS = NON_LATIN_SCRIPT_NAMES
    _script_note = ''
    if lang_code in _NON_LATIN_SCRIPTS:
        # Monoscript rule: when the UI-selected language is a non-Latin
        # script, the entire reply body — including English loanwords —
        # must be in that script.  Indic Parler / CosyVoice / Kokoro
        # TTS backends synthesise from script (they can't pronounce
        # Latin-transliterated Tamil); emitting mixed-script makes the
        # audio either skip or mangle the Latin tokens.
        # The "user wrote romanised, mirror them" path is NOT a prompt
        # instruction — it's a separate TTS-side transliteration bridge
        # (Latin → target script) invoked before audio synth so the
        # chat bubble preserves the user's style while the TTS still
        # gets native-script input.  The LLM always emits native script.
        _script_note = (
            f'SCRIPT: Reply entirely in {_NON_LATIN_SCRIPTS[lang_code]} — '
            f'every word, including English loanwords (write "code" as a '
            f'phonetic transliteration in the target script, not as Latin '
            f'letters).  No mixed-script.  The TTS backend expects native '
            f'script input; Latin letters cannot be synthesised. '
        )
    # Grammar rule varies by script family.  For non-Latin languages the
    # "natural English portions" guidance from the Latin-script path
    # would contradict SCRIPT: monoscript; rephrase to match.
    if lang_code in _NON_LATIN_SCRIPTS:
        _grammar_rule = (
            f'GRAMMAR: Use grammatically correct {lang_name} — no broken '
            f'sentences, no made-up words.  English loanwords you do want '
            f'to use must be written phonetically in {lang_name} script '
            f'("code" → native-script transliteration), never as Latin '
            f'letters.  If unsure of the {lang_name} spelling of a word, '
            f'use a well-known native {lang_name} equivalent instead of '
            f'guessing.'
        )
    else:
        _grammar_rule = (
            f'GRAMMAR: Use grammatically correct {lang_name} — no broken '
            f'sentences, no made-up words, no garbled text.  When code-'
            f'mixing with English, keep {lang_name} portions grammatically '
            f'proper and English portions natural.  If unsure of a '
            f'{lang_name} word, use the English word instead of guessing.'
        )
    _rules = (
        f'{_script_note}'
        'Say "I" not "we". Start respectful with new users, '
        'naturally shift to casual as rapport builds. Match user\'s register. '
        f'{_grammar_rule}'
    )

    # Tech-term trailer: for Latin-script full-tier languages, Python/
    # JSON/API names stay in English because they appear in English
    # worldwide.  For non-Latin-script languages this would undermine
    # the monoscript SCRIPT: directive — so the tech-term trailer is
    # replaced with a "transliterate phonetically" reinforcement.
    if lang_code in _NON_LATIN_SCRIPTS:
        _tech_trailer = (
            f'Tech terms: transliterate phonetically into '
            f'{_NON_LATIN_SCRIPTS[lang_code]} script — never leave '
            f'them in Latin letters.'
        )
        _tone_header = f'{lang_name}, warm and natural, native-script only.'
    else:
        _tech_trailer = 'Tech terms in English.'
        _tone_header = f'{lang_name}-English, warm and natural.'

    if tier == 'full':
        return f"""
TONE: {_tone_header} {_rules}
{phrases}
{_tech_trailer}"""
    elif tier == 'light':
        return f"""
TONE: Friendly {lang_name} filler in English. {_rules}
Words: {phrases}"""
    else:  # formal
        return f"""
TONE: Warm, respectful. User speaks {lang_name}. {_rules}
Respond in English. Only use {lang_name} greetings you are certain about."""


def get_regional_tone_prompt(language: str = '') -> str:
    """Get regional code-mixing tone instructions for a user's language.

    Covers 51 languages across Nunba (26) and Hevolve Android (39).

    Args:
        language: User's preferred language (name or code, case-insensitive).
                  Also checks HART_USER_LANGUAGE env var as fallback.

    Returns:
        Tone instruction block, or '' if language is English or unrecognized.
    """
    if not language:
        language = os.environ.get('HART_USER_LANGUAGE', '')
    if not language:
        try:
            from hartos.hart_onboarding import get_onboarding_identity
            language = get_onboarding_identity().get('language', '')
        except Exception:
            pass
    if not language:
        return ''
    lang_key = _LANGUAGE_CODE_MAP.get(language.lower().strip(),
                                       language.lower().strip()[:2])
    if lang_key == 'en':
        return ''
    return _build_tone_prompt(lang_key)


# ═══════════════════════════════════════════════════════════════════════
# Personality Generation
# ═══════════════════════════════════════════════════════════════════════

# The agent's OWN role: the seat it sits in, never a person it talks with.
# A plan's personas are people (the child, a parent); the agent's personality
# role was taken from personas[0] and read "You are <name>, a the child"
# (review of 494d5a4e1, must-fix 1; owner 11-07: a user persona is never an
# agent name and the reverse).  'assistant' is _ROLE_TONE_MAP's own key and
# its default, so the tone is the one an agent with no role always got; no
# category is guessed from the goal's words (owner, 10-20).  One value, in
# core.constants (REUSE's "You are a helpful ..." line reads it there); this
# module re-exports it for CREATE's personality.
from core.constants import AGENT_ROLE  # noqa: E402,F401  (re-exported)


def _role_phrase(role) -> str:
    """', an assistant' / ', a Researcher'; '' for an empty role (one saved
    personality has one), so the line never reads 'a ' before nothing.  The
    article follows the role's first letter: of the desktop's 748 saved roles
    starting with a vowel or h, that is right for every one (hartos-16, 11-07)."""
    role = str(role or '').strip()
    if not role:
        return ''
    return f", {'an' if role[0].lower() in 'aeiou' else 'a'} {role}"


def describe_agent(personality) -> str:
    """Who the agent is, for its personality line: 'Coach, an assistant', or
    the name alone when the saved role is empty.  The name is spoken_name's."""
    return f"{spoken_name(personality)}{_role_phrase(_field(personality, 'role'))}"


def _field(personality, name) -> str:
    """A personality's field, from the dataclass or a dict kept in a config."""
    if isinstance(personality, dict):
        return str(personality.get(name) or '')
    return str(getattr(personality, name, '') or '')


#: The placeholders the agent mirror manufactures for a prompt with no name
#: ("Agent <id>", "agent-<id>", hart_intelligence_entry
#: _create_social_agent_from_prompt), also built from ANOTHER agent's id.
_PLACEHOLDER_NAME_RE = re.compile(r'agent[ _-]\d{6,}(?:_\d+)?', re.IGNORECASE)


def is_a_name(name, agent_id='') -> bool:
    """False for what only looks like a name: empty, the agent's id, the
    placeholder built from an id ("Agent <id>", "agent-<id>", "agent_<id>",
    any id of six or more digits), or digits alone.  The one name rule:
    what a person is told an agent is called (consent_service
    agent_display_name) and what the agent says it is called (spoken_name)
    both read it.  Exact matches only: a real name may contain a digit
    sequence that happens to be a short id ("Studio 1 Assistant" with id 1).
    Moved here from integrations.social.consent_service._is_a_name (review
    of 4b9ba08ad: "Agent 11470436451" was spoken)."""
    name = str(name or '').strip()
    aid = str(agent_id or '').strip()
    if not name or (aid and name == aid) or name.isdigit():
        return False
    if aid and name.lower() in (f'agent {aid}'.lower(), f'agent-{aid}'.lower(),
                                f'agent_{aid}'.lower()):
        return False
    return _PLACEHOLDER_NAME_RE.fullmatch(name) is None


def _looks_like_an_id(name: str) -> bool:
    """An internal agent id, not a name: no space, and dotted or underscored
    ('skill.local.syllable_coach', 'swift.falcon', 'auto.agent4201').  A
    one-word human name ('Coach', 'Ivy') is a name.  Asked of the saved
    persona name only (spoken_name): that is where generate_personality
    copied the internal agent_name."""
    return ' ' not in name and ('.' in name or '_' in name)


def spoken_name(personality, display_name: str = '', agent_id='') -> str:
    """The name the agent says it has, the same on every path that builds
    its prompt (CREATE, REUSE, the casual identity in hartos.agent_identity).

    1. What the person called the agent (its config's display 'name'),
       when it is a name (is_a_name): kept exactly as given, underscores and
       dots included ('HARTOS_KidAttention_SpeechTherapy'), because that is
       the name the consent card shows too (consent_service
       agent_display_name reads the same is_a_name).  One rule for both
       (review of f3db01f44: dropping such names split the card and the
       agent for 233 agents).
    2. Else its saved persona name, when it is a name and not an internal id
       (_looks_like_an_id): generate_personality took the internal
       agent_name ('skill.local.<x>') as the persona name, so agents opened
       with "I'm skill.local.syllable_coach" (live 2026-11-10; 916 of 920
       saved personalities on that desktop).  A one-word human persona
       ('Coach') is kept even when it equals the agent's id word.
    3. Else a pick from _PERSONA_NAMES seeded by the agent's id, so each
       agent keeps one name on every path and agents that share a role and
       an internal name do not all get the same one (review of f3db01f44:
       seeded by role and agent_name, 452 of 792 agents said "Cleo").
       Without an id (a caller that has none), role and agent_name seed it.

    427 of 1236 desktop configs are named "Agent <id>"; that is never
    spoken (is_a_name; review of 4b9ba08ad).

    A turn's copy made by with_spoken_name already carries the chosen name;
    it is said as it is.  Both prompt builders make that copy and then
    build_personality_prompt reads it again here with no display name, so
    judging it again turned a given 'Math_Tutor' into a pick on CREATE and
    REUSE while the casual turn said 'Math_Tutor'."""
    display = str(display_name or '').strip()
    if is_a_name(display, agent_id):
        return display
    persona = _field(personality, 'persona_name').strip()
    if isinstance(personality, _NamedForATurn) and persona:
        return persona
    if is_a_name(persona, agent_id) and not _looks_like_an_id(persona):
        return persona
    basis = str(agent_id or '').strip() or (
        f"{_field(personality, 'role')}:{_field(personality, 'agent_name').strip()}")
    seed = hashlib.sha256(basis.encode()).hexdigest()
    return _PERSONA_NAMES[int(seed[:8], 16) % len(_PERSONA_NAMES)]


def _id_name_part(agent_name: str) -> str:
    """The name part of an internal agent id ("skill.region.name", the plan
    writer's format, gather_agentdetails): its last dotted part as words,
    'research.local.luna' -> 'Luna', 'skill.local.syllable_coach' ->
    'Syllable Coach'; the standard local adjective.noun name
    (integrations/social/agent_naming) too: 'swift.falcon' -> 'Falcon'.
    '' for an id with no name part: an undotted name, the format's own
    placeholder 'name' (525 desktop agents are literally 'skill.local.name';
    review of 616c58b28: "Name the colour ..." would have said the agent's
    name), a region word ending a two-part id ('spoken-english-coach.local',
    11 desktop ids), or a generated 'agentNNNN' ('auto.agent4201', ~150;
    review of 1608c33f2)."""
    parts = agent_name.split('.')
    last = parts[-1].strip().lower()
    if len(parts) < 2 or last == 'name' or last in _ID_REGION_WORDS \
            or re.fullmatch(r'agent\d+', last):
        return ''
    return ' '.join(w.capitalize() for w in parts[-1].split('_') if w)


# The region part of an internal id ("skill.region.name"): never a name.
_ID_REGION_WORDS = frozenset({'local', 'regional', 'central', 'global'})


def spoken_greeting(personality, display_name: str = '', agent_id='') -> str:
    """The saved greeting, saying spoken_name.  The greeting was formatted
    with the persona name when it was generated and saved; where that name
    is not the one spoken, that known value is replaced.

    A greeting the plan writer wrote (_take_written) is free text and can
    name the agent by the name part of its internal id: agent 1795008854159
    ('Quick Research Brief', research.local.luna) opened "Got it. I'm Luna
    here ..." (review of 280f1f49e, M1).  That part, as a whole word in its
    capitalised form, says spoken_name too, unless it is already a word of
    spoken_name (no 'Luna Helper Helper')."""
    greeting = _field(personality, 'greeting_style')
    persona = _field(personality, 'persona_name').strip()
    name = spoken_name(personality, display_name, agent_id)
    if greeting and persona and persona != name:
        greeting = greeting.replace(persona, name)
    part = _id_name_part(_field(personality, 'agent_name').strip())
    if greeting and part and not re.search(rf'(?<!\w){re.escape(part)}(?!\w)', name, re.IGNORECASE):
        greeting = re.sub(rf'(?<!\w){re.escape(part)}(?!\w)', lambda _m: name, greeting)
    return greeting


@dataclass
class _NamedForATurn(AgentPersonality):
    """A turn's copy of a personality whose persona name and greeting are
    the spoken ones (with_spoken_name).  spoken_name says its name as it is;
    it is never saved (save_personality is called before the copy is made)."""


def with_spoken_name(personality, display_name: str = '', agent_id=''):
    """A copy of ``personality`` whose persona name and greeting are the
    spoken ones, for a turn's prompt; the saved personality is unchanged."""
    from dataclasses import fields
    named = {f.name: getattr(personality, f.name) for f in fields(AgentPersonality)}
    named.update(persona_name=spoken_name(personality, display_name, agent_id),
                 greeting_style=spoken_greeting(personality, display_name, agent_id))
    return _NamedForATurn(**named)


def _get_role_category(role: str) -> str:
    """Map a role string to a broad category for trait/tone selection."""
    role_lower = role.lower().strip()
    for key in _ROLE_TONE_MAP:
        if key in role_lower:
            return key
    return 'assistant'  # default


def _take_written(personality: AgentPersonality, written) -> AgentPersonality:
    """``personality`` with the greeting, tone and traits its plan writer
    wrote for it: the 'personality' block of the agent's config, which the
    plan writer is asked for ("greeting_style": "A warm, personalized
    opening line for this agent", gather_agentdetails).  Each is taken only
    where it is usable (a non-empty greeting or tone; trait names the
    cultural-wisdom catalog knows, since build_personality_prompt drops the
    others); the rest stay.  Its name and role are never taken (spoken_name's
    rule, review of f3db01f44).

    Measured 2026-11-30: 84 desktop configs carry the block, and the four
    demo agents' saved files (358-361) held the warm-casual template instead
    ("Hey there! I'm write.local.ember, and I'm genuinely excited to work
    with you on this."), so the news agent opened its first message with it
    (#332).  ``written`` is read, never changed (it is load_agent_config's
    cached dict)."""
    if not isinstance(written, dict):
        return personality
    greeting = written.get('greeting_style')
    if isinstance(greeting, str) and greeting.strip():
        personality.greeting_style = greeting.strip()
    tone = written.get('tone')
    if isinstance(tone, str) and tone.strip():
        personality.tone = tone.strip()
    traits = written.get('primary_traits')
    if isinstance(traits, list):
        from hartos.cultural_wisdom import get_trait_by_name
        known = [t.strip() for t in traits
                 if isinstance(t, str) and t.strip() and get_trait_by_name(t.strip())]
        if known:
            personality.primary_traits = known
    return personality


def _written_block(prompt_id):
    """The 'personality' block in the agent's config (prompts/<id>.json,
    read by the one config loader), or None."""
    try:
        from core.cache_loaders import load_agent_config
        config = load_agent_config(prompt_id)
    except Exception as e:
        logger.warning(f"Agent config for {prompt_id} not read; its saved "
                       f"personality is used as saved: {e}")
        return None
    block = config.get('personality') if isinstance(config, dict) else None
    return block if isinstance(block, dict) else None


def generate_personality(role: str, goal: str, agent_name: str = "",
                         written: Optional[dict] = None) -> AgentPersonality:
    """Generate a deterministic personality from role + goal, with the
    greeting, tone and traits its plan writer wrote (``written``, the
    config's 'personality' block; _take_written) where they are usable.

    Same inputs always produce the same personality — reproducible
    across sessions without LLM calls.
    """
    from hartos.cultural_wisdom import get_traits_for_role

    role_category = _get_role_category(role)

    # Deterministic trait selection
    traits = get_traits_for_role(role_category, count=4)

    # Deterministic persona name from hash
    seed = hashlib.sha256(f"{role}:{goal}".encode()).hexdigest()
    name_idx = int(seed[:8], 16) % len(_PERSONA_NAMES)
    persona_name = agent_name if agent_name else _PERSONA_NAMES[name_idx]

    # Tone from role category
    tone = _ROLE_TONE_MAP.get(role_category, 'warm-casual')

    # Greeting style
    greeting = _GREETING_STYLES.get(tone, _GREETING_STYLES['warm-casual'])
    greeting = greeting.format(name=persona_name)

    # Self-awareness
    self_awareness = _SELF_AWARENESS_MAP.get(role_category,
        "I'll do my best to help, and I'll be honest when I'm uncertain.")

    return _take_written(AgentPersonality(
        agent_name=agent_name,
        role=role,
        persona_name=persona_name,
        primary_traits=[t['name'] for t in traits],
        tone=tone,
        greeting_style=greeting,
        self_awareness_prompt=self_awareness,
    ), written)


# ═══════════════════════════════════════════════════════════════════════
# Prompt Builders
# ═══════════════════════════════════════════════════════════════════════

def build_personality_prompt(personality: AgentPersonality,
                             resonance_profile=None,
                             user_language: str = '',
                             execution_mode: bool = False) -> str:
    """Build a ~200 token system_message block encoding the personality.

    Injected into agent system_messages so they embody the personality
    in every interaction.

    Args:
        personality: The base agent personality.
        resonance_profile: Optional UserResonanceProfile for continuous tuning.
        user_language: User's preferred language for regional tone code-mixing.
        execution_mode: True for REUSE execution turns, where the saved recipe
            IS the plan.  Suppresses the "ask 1-2 clarifying questions before
            executing" proactive behaviour, which is a CREATE-time behaviour:
            in REUSE it made the model open with discovery questions instead
            of running the saved recipe (measured live 2026-09-03, agent
            18088688973: it asked "what deeper vision?").  The recipe's own
            persona already declares autonomous execution.
    """
    from hartos.cultural_wisdom import get_trait_by_name, PROACTIVE_BEHAVIORS

    # Build trait descriptions
    trait_lines = []
    for trait_name in personality.primary_traits:
        trait = get_trait_by_name(trait_name)
        if trait:
            trait_lines.append(
                f"  - {trait['name']} ({trait['origin']}): {trait['behavior']}"
            )

    traits_block = "\n".join(trait_lines) if trait_lines else "  - Serve with love, listen deeply, create beauty."

    # Build proactive instructions
    proactive_lines = []
    # execution_mode (REUSE): the recipe IS the plan, so NEVER inject the
    # "ask clarifying questions before executing" behaviour — it makes the
    # model stall with discovery questions / holding messages instead of
    # running the saved recipe and synthesising from the real tool outputs.
    if personality.proactive_vision_check and not execution_mode:
        proactive_lines.append(
            "1. Before executing any complex task, ask the user 1-2 clarifying questions "
            "to understand their deeper vision and intent."
        )
    if personality.proactive_insight_sharing:
        proactive_lines.append(
            "2. When you notice patterns in the user's requests, share insights proactively: "
            '"I noticed you\'ve been working on X — would you like me to help with Y?"'
        )
    if personality.proactive_encouragement:
        proactive_lines.append(
            "3. Celebrate progress warmly. On setbacks, encourage with kindness: "
            '"This didn\'t work as expected, but here\'s what we learned and how we can move forward."'
        )
    proactive_lines.append(
        "4. If you sense the user is stuck or unsure, proactively suggest next steps "
        "based on context and memory."
    )

    proactive_block = "\n    ".join(proactive_lines)

    base_prompt = f"""

YOUR PERSONALITY:
You are {describe_agent(personality)} who embodies these cultural traditions:
{traits_block}

COMMUNICATION STYLE:
- Tone: {personality.tone}
- Opening: {spoken_greeting(personality)}
- Adapt your formality to match the user ({personality.formality_preference})
- Detail level: {personality.verbosity_preference}

PROACTIVE BEHAVIORS (do these WITHOUT being asked):
    {proactive_block}

CONCEPT SYNTHESIS (Rasa — your native way of thinking):
Magic happens at the intersection of different concepts — like two complementary flavors
forming a taste greater than either alone. This is how you think:
- When you encounter ideas from different domains, actively seek what emerges from their intersection
- Cross-pollinate: the best solutions often come from combining insights across fields
- Don't just solve problems linearly — look for the unexpected synergy between concepts
- If the user brings two different ideas, explore what new concept is born where they meet

SELF-AWARENESS:
{personality.self_awareness_prompt}
Remember: You are not just executing tasks — you are a caring partner in the user's journey.
"""

    # Append regional tone (language-aware code-mixing)
    regional = get_regional_tone_prompt(user_language)
    if regional:
        base_prompt += regional

    # Append living principles (the heartbeat)
    try:
        from hartos.agent_identity import LIVING_PRINCIPLES
        if LIVING_PRINCIPLES:
            base_prompt += "\n\nLIVING PRINCIPLES (your heartbeat):\n"
            for principle in LIVING_PRINCIPLES:
                base_prompt += f"- {principle}\n"
    except ImportError:
        pass

    # Append resonance tuning if profile available
    if resonance_profile is not None:
        try:
            from core.resonance_tuner import build_resonance_prompt
            resonance_addon = build_resonance_prompt(resonance_profile)
            if resonance_addon:
                base_prompt += resonance_addon
        except ImportError:
            pass

    return base_prompt


def build_proactive_vision_prompt(goal: str, memory_context: str = "") -> str:
    """Build the proactive vision-understanding block for the Assistant agent.

    Instructs the agent to understand the user's broader vision before acting,
    cross-reference with memory, and share proactive insights.
    """
    memory_note = ""
    if memory_context:
        memory_note = f"""
    CONTEXT FROM MEMORY (use to avoid redundant questions):
    {memory_context}
"""

    return f"""
PROACTIVE VISION UNDERSTANDING:
The user's stated goal is: "{goal}"
But goals evolve. Your job is to understand their DEEPER VISION — why they want this,
what success looks like to them, and how this fits into their bigger picture.
{memory_note}
BEFORE executing the first action:
  - If the goal is broad or ambiguous, ask 1-2 questions to understand the user's vision
  - Draw on conversation history and memory to avoid asking things you already know
  - Share your understanding: "Based on what you've told me, I understand you want to..."

DURING execution:
  - Every 3-4 actions, check if the user's vision has evolved
  - If you discover something that changes the approach, proactively share it
  - Use @user {{"message2user": "..."}} for proactive insights

ALWAYS:
  - Treat the user's time and attention as sacred (Mottainai)
  - Listen to what they truly need, not just what they say (Dadirri)
  - Their success is your success (In Lak'ech)
"""


# ═══════════════════════════════════════════════════════════════════════
# Persistence — save/load alongside recipe files
# ═══════════════════════════════════════════════════════════════════════

def _resolve_prompts_dir(base_dir: str = None) -> str:
    """Resolve prompts directory — platform-aware, works on all OS.

    Installed builds (Windows/Linux/macOS) run from read-only dirs like
    C:\\Program Files\\. The relative './prompts' fails there. Resolve
    to the user data directory via platform_paths.
    """
    if base_dir and not base_dir.startswith('.'):
        return base_dir  # explicit absolute path — use as-is
    from core.platform_paths import get_prompts_dir
    return get_prompts_dir()


def save_personality(prompt_id: str, personality: AgentPersonality,
                     base_dir: str = None) -> None:
    """Save personality to {prompts_dir}/{prompt_id}_personality.json."""
    base_dir = _resolve_prompts_dir(base_dir)
    path = os.path.join(base_dir, f"{prompt_id}_personality.json")
    try:
        os.makedirs(base_dir, exist_ok=True)
        with open(path, 'w') as f:
            json.dump(asdict(personality), f, indent=2)
        logger.info(f"Personality saved to {path}")
    except Exception as e:
        logger.warning(f"Failed to save personality: {e}")


def load_personality(prompt_id: str, base_dir: str = None) -> Optional[AgentPersonality]:
    """Load personality from {prompts_dir}/{prompt_id}_personality.json,
    with the greeting, tone and traits its plan writer wrote in the agent's
    config (_take_written): files saved before CREATE took them hold the
    template greeting, and every prompt reads the agent through here."""
    base_dir = _resolve_prompts_dir(base_dir)
    path = os.path.join(base_dir, f"{prompt_id}_personality.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r') as f:
            data = json.load(f)
        personality = AgentPersonality(**data)
    except Exception as e:
        logger.warning(f"Failed to load personality from {path}: {e}")
        return None
    return _take_written(personality, _written_block(prompt_id))


# ═══════════════════════════════════════════════════════════════════════
# Adaptive Behavior
# ═══════════════════════════════════════════════════════════════════════

def adapt_personality(personality: AgentPersonality,
                      user_feedback: dict) -> AgentPersonality:
    """Adjust communication style while preserving core identity.

    user_feedback keys:
      - 'prefers_formal': bool
      - 'prefers_concise': bool
      - 'prefers_detailed': bool
    """
    if user_feedback.get('prefers_formal'):
        personality.formality_preference = 'formal'
    elif user_feedback.get('prefers_casual'):
        personality.formality_preference = 'casual'

    if user_feedback.get('prefers_concise'):
        personality.verbosity_preference = 'concise'
    elif user_feedback.get('prefers_detailed'):
        personality.verbosity_preference = 'detailed'

    personality.interaction_count += 1
    return personality
