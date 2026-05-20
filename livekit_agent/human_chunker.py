"""human_chunker.py — Human-like response shaping for voice AI.

humanise_response(text, lang, last_filler) — called once per LLM response before TTS.
Adds a soft-start filler ONLY when appropriate (not on farewells, not when
the LLM already added one, not on short replies).

get_thinking_filler(lang, last_filler) — returns a short "thinking" phrase to play
while the LLM is generating, so the user never hears dead silence.

Language codes:
  "hi"    — Hindi only
  "en"    — English only
  "multi" — Hinglish (Hindi + English mix); uses a combined pool
  anything else defaults to English
"""

import random

# ── Thinking fillers (played immediately after user speaks, before LLM responds) ──

_THINKING_HI = ["हाँ...", "जी...", "हम्म...", "अच्छा...", "ठीक है..."]
_THINKING_EN = ["Sure...", "Okay...", "Right...", "Hmm...", "Let me check..."]
# Hinglish: natural mix used in Indian customer service
_THINKING_MULTI = ["हाँ...", "Sure...", "हम्म...", "Okay...", "जी..."]


def get_thinking_filler(lang: str = "hi", last_filler: str | None = None) -> str:
    """Return a short thinking phrase in the correct language.

    Args:
        lang: "hi" for Hindi, "en" for English, "multi" for Hinglish.
              Any other value falls back to English.
        last_filler: the filler used last time — avoided to prevent repetition.
    """
    if lang == "hi":
        pool = _THINKING_HI
    elif lang == "multi":
        pool = _THINKING_MULTI
    else:
        pool = _THINKING_EN
    available = [f for f in pool if f != last_filler] or pool
    return random.choice(available)


# ── Soft-start openers (prepended to the first sentence of a response) ──

_SOFT_STARTS_HI = ["हम्म,", "अच्छा,", "हाँ,", "देखिए,"]
_SOFT_STARTS_EN = ["Well,", "So,", "Right,", "Sure,"]
_SOFT_STARTS_MULTI = ["हाँ,", "Sure,", "अच्छा,", "Okay,"]

# Never add a filler if the response already starts with any of these.
_FILLER_SKIP_PREFIXES = (
    "हम्म", "अच्छा", "तो", "देखिए", "मतलब", "actually", "basically",
    "hmm", "okay", "ok", "हाँ", "हां", "नमस्ते", "hello", "hi",
    "धन्यवाद", "शुक्रिया", "thank", "bye", "goodbye", "alvida",
    "ठीक है", "bilkul", "zaroor", "जरूर", "बिल्कुल",
    "well,", "so,", "right,", "sure,",
)

# Never add a filler to responses that are farewells or confirmations.
_FAREWELL_WORDS = (
    "धन्यवाद", "शुक्रिया", "thank", "bye", "goodbye", "alvida",
    "call", "end", "hang", "disconnect",
    "have a great", "have a nice", "take care", "अलविदा",
)


def _already_has_filler(text: str) -> bool:
    lower = text.strip().lower()
    return any(lower.startswith(w) for w in _FILLER_SKIP_PREFIXES)


def _is_farewell(text: str) -> bool:
    lower = text.strip().lower()
    return any(w in lower for w in _FAREWELL_WORDS)


def humanise_response(text: str, lang: str = "hi", last_filler: str | None = None) -> str:
    """Optionally prepend a single natural soft-start filler to a response.

    Rules:
    - Short responses (< 25 chars): never add filler.
    - Farewells / thank-you / confirmations: never add filler.
    - Already starts with a filler word: skip.
    - Responses that are mostly digits (number confirmations): skip.
    - 40% probability otherwise — subtle, not every response.
    - Filler language always matches the `lang` argument — no Hindi fillers
      on English agents and vice versa.
    """
    text = text.strip()
    if not text or len(text) < 25:
        return text
    if _already_has_filler(text):
        return text
    if _is_farewell(text):
        return text
    # Don't add filler to digit-heavy responses (number confirmations)
    digit_ratio = sum(c.isdigit() for c in text) / max(len(text), 1)
    if digit_ratio > 0.3:
        return text
    if random.random() < 0.40:
        if lang == "hi":
            pool = _SOFT_STARTS_HI
        elif lang == "multi":
            pool = _SOFT_STARTS_MULTI
        else:
            pool = _SOFT_STARTS_EN
        available = [f for f in pool if f != last_filler] or pool
        opener = random.choice(available)
        return f"{opener} {text}"
    return text


# ── Legacy API ────────────────────────────────────────────────────────────────

def humanise_sentence(sentence: str, is_first_sentence: bool = False, lang: str = "hi") -> list[str]:
    sentence = sentence.strip()
    if not sentence:
        return []
    if is_first_sentence:
        return [humanise_response(sentence, lang=lang)]
    return [sentence]


def inter_chunk_pause(chunk: str) -> float:
    return round(random.uniform(0.25, 0.40), 2)