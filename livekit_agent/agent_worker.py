import asyncio
import json
import logging
import os
import re
import threading
import traceback
import uuid
import wave
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv

from livekit import agents, api, rtc
from livekit.agents import AgentServer, AgentSession, Agent, RunContext, function_tool
from livekit.plugins import deepgram, openai, silero

try:
    from livekit.plugins import assemblyai as assemblyai_plugin
except ImportError:
    assemblyai_plugin = None

import database
import knowledge_base
from llm_observer import SessionObserver
from runtime_policy import ConversationState, analyze_turn, apply_kb_match
from tool_registry import check_tool_execution, make_tool_spec, mark_tool_executed
import pricing_config  # Keep for backward compatibility
import pricing_production  # New production-ready pricing system

_CAMPAIGN_VAR_RE = re.compile(r"\(([_a-zA-Z][_a-zA-Z0-9]*)\)|\{([_a-zA-Z][_a-zA-Z0-9]*)\}")

def _apply_dynamic_vars(text: str, variables: dict) -> str:
    if not text or not variables:
        return text
    out = text
    for key, value in variables.items():
        sval = str(value)
        out = out.replace(f"({key})", sval)
        out = out.replace(f"{{{key}}}", sval)
    return out

logger = logging.getLogger("agent-worker")

_LEAKED_TOOL_NAMES = (
    "end_call", "transfer_call", "collect_phone_dtmf",
    "get_current_time", "calculate", "web_search", "lookup_weather",
)
_LEAKED_TOOL_RE = re.compile(
    r"\bfunctions\.\w+\s*\([^)]*\)"
    r"|<function[^>]*>.*?</function>"
    r"|<\|[a-zA-Z_]\w*\|>"
    r"|\b(?:" + "|".join(_LEAKED_TOOL_NAMES) + r")\s*\([^)]*\)",
    re.IGNORECASE | re.DOTALL,
)

_CODELIKE_RE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9_/\- .]+$")
_DIGIT_SPEECH = {
    "0": "zero", "1": "one", "2": "two", "3": "three", "4": "four",
    "5": "five", "6": "six", "7": "seven", "8": "eight", "9": "nine",
}
_DIGIT_SPEECH_HI = {
    "0": "शून्य", "1": "एक", "2": "दो", "3": "तीन", "4": "चार",
    "5": "पाँच", "6": "छह", "7": "सात", "8": "आठ", "9": "नौ",
}

# FIX #4: Add Hindi letter pronunciation for room codes
_LETTER_SPEECH_HI = {
    "A": "ए", "B": "बी", "C": "सी", "D": "डी", "E": "ई", "F": "एफ",
    "G": "जी", "H": "एच", "I": "आई", "J": "जे", "K": "के", "L": "एल",
    "M": "एम", "N": "एन", "O": "ओ", "P": "पी", "Q": "क्यू", "R": "आर",
    "S": "एस", "T": "टी", "U": "यू", "V": "वी", "W": "डब्ल्यू",
    "X": "एक्स", "Y": "वाई", "Z": "ज़ेड",
}


def _speakable_code(value: str, language: str = "en") -> str:
    """
    Return a TTS-friendly rendering of alphanumeric codes.
    
    FIX #4: Now supports Hindi pronunciation for both letters and digits.

    Examples (English):
      S1207 -> S, one, two, zero, seven
      HDU004 -> H, D, U, zero, zero, four
      
    Examples (Hindi):
      S1207 -> एस, एक, दो, शून्य, सात
      HDU004 -> एच, डी, यू, शून्य, शून्य, चार
    """
    raw = str(value or "").strip()
    if not raw or not _CODELIKE_RE.match(raw):
        return raw
    
    # FIX: Match both "hi" and "hinglish" for Hindi pronunciation
    lang_lower = str(language or "").lower()
    is_hindi = lang_lower.startswith("hi") or "hinglish" in lang_lower
    digit_speech = _DIGIT_SPEECH_HI if is_hindi else _DIGIT_SPEECH
    letter_speech = _LETTER_SPEECH_HI if is_hindi else {}
    
    parts = re.findall(r"[A-Za-z]+|\d+|[_/\-]+", raw)
    spoken: list[str] = []
    for part in parts:
        if part.isalpha():
            if len(part) <= 6 and part.upper() == part:
                # Spell out acronyms letter by letter
                if is_hindi:
                    spoken.extend(letter_speech.get(ch, ch) for ch in part.upper())
                else:
                    spoken.extend(part.upper())
            else:
                spoken.append(part)
        elif part.isdigit():
            spoken.extend(digit_speech.get(d, d) for d in part)
        elif part:
            spoken.append(",")
    out = ", ".join(spoken)
    out = re.sub(r"\s*,\s*", ", ", out)
    out = re.sub(r"(,\s*)+", ", ", out).strip(" ,")
    return out or raw


def _speech_hints_for_record(record: dict, language: str = "en", require_confirmation: bool = False) -> dict:
    """
    Generate speech hints for a KB record.
    
    FIX #2: Add confirmation prompt for room numbers.
    FIX #4: Use language-appropriate pronunciation with consistency enforcement.
    """
    hints: dict = {}
    if not isinstance(record, dict):
        return hints
    
    for key, value in record.items():
        if isinstance(value, str):
            spoken = _speakable_code(value, language=language)
            if spoken and spoken != value:
                hints[key] = spoken
    
    # FIX #2 & #4: Add confirmation instruction with pronunciation consistency
    if require_confirmation:
        if language.startswith("hi"):
            hints["confirmation_required"] = "कृपया पुष्टि करें - क्या यह सही है?"
            # FIX #4: Enforce consistent Hindi pronunciation for ALL letters and digits
            hints["pronunciation_instruction"] = (
                "IMPORTANT: When speaking room codes in Hindi/Hinglish, use ONLY Hindi pronunciation "
                "for ALL letters and digits. Do not mix English and Hindi. "
                "Example: 'S1207' should be 'एस, एक, दो, शून्य, सात' (all Hindi), "
                "NOT 'S, 1, दो, 0, 7' (mixed). Use the provided speech hints exactly."
            )
        else:
            hints["confirmation_required"] = "Please confirm - is this correct?"
            hints["pronunciation_instruction"] = (
                "When speaking room codes, use the provided pronunciation exactly as given in the speech hints."
            )
    
    return hints


def _speakable_codes_in_text(text: str, language: str = "en") -> str:
    """Force compact room/code strings into digit-by-digit speech."""
    def _replace(match: re.Match) -> str:
        raw = match.group(0)
        spoken = _speakable_code(raw, language=language)
        return spoken if spoken and spoken != raw else raw

    return re.sub(r"\b[A-Z]{1,6}\d{2,8}\b", _replace, str(text or ""))


_HINGLISH_TTS_WORDS = {
    "namaste": "नमस्ते",
    "aapko": "आपको",
    "aapka": "आपका",
    "aapki": "आपकी",
    "aapke": "आपके",
    "aap": "आप",
    "ab": "अब",
    "kya": "क्या",
    "kaunsi": "कौन सी",
    "kaunsa": "कौन सा",
    "kaun": "कौन",
    "chahiye": "चाहिए",
    "chahti": "चाहिए",
    "chahte": "चाहते",
    "hain": "हैं",
    "hai": "है",
    "ho": "हो",
    "bataiye": "बताइए",
    "batayiye": "बताइए",
    "batayenge": "बताएंगे",
    "bata": "बता",
    "batani": "बतानी",
    "main": "मैं",
    "mein": "में",
    "liye": "लिए",
    "aur": "और",
    "ji": "जी",
    "haan": "हाँ",
    "nahi": "नहीं",
    "nahin": "नहीं",
    "theek": "ठीक",
    "kal": "कल",
    "shaam": "शाम",
    "subah": "सुबह",
    "raat": "रात",
    "baje": "बजे",
    "tak": "तक",
    "se": "से",
    "naam": "नाम",
    "liya": "लिया",
    "karna": "करना",
    "karne": "करने",
    "karogi": "करना है",
    "karoge": "करना है",
    "karengi": "करना है",
    "karenge": "करना है",
    "kar": "कर",
    "dijiye": "दीजिए",
    "zaroori": "जरूरी",
}

_HINGLISH_TTS_PHRASES = (
    ("karna chahti hain", "करना है"),
    ("karna chahte hain", "करना है"),
    ("chahti hain", "चाहिए"),
    ("chahte hain", "चाहिए"),
    ("chahte hai", "चाहिए"),
    ("ke liye", "के लिए"),
    ("note kar liya", "note कर लिया"),
    ("book karna hai", "book करना है"),
    ("book karna hain", "book करना है"),
    ("phone number bataiye", "phone number बताइए"),
    ("contact phone number bataiye", "contact phone number बताइए"),
)

_GENDERED_HINDI_TTS_REPLACEMENTS = (
    (r"\bआप\s+(.{0,28}?)\s+करना\s+चाहती\s+हैं\b", r"क्या \1 करना है"),
    (r"\bआप\s+(.{0,28}?)\s+करना\s+चाहते\s+हैं\b", r"क्या \1 करना है"),
    (r"\bआप\s+(.{0,28}?)\s+करोगी\b", r"क्या \1 करना है"),
    (r"\bआप\s+(.{0,28}?)\s+करोगे\b", r"क्या \1 करना है"),
    (r"\bकरना\s+चाहती\s+हैं\b", "करना है"),
    (r"\bकरना\s+चाहते\s+हैं\b", "करना है"),
    (r"\bचाहती\s+हैं\b", "चाहिए"),
    (r"\bचाहते\s+हैं\b", "चाहिए"),
    (r"\bकरेंगी\b", "करना है"),
    (r"\bकरेंगे\b", "करना है"),
    (r"\bकरोगी\b", "करना है"),
    (r"\bकरोगे\b", "करना है"),
)


def _normalize_voice_text(text: str, language: str = "en") -> str:
    """
    BOLNA.AI OPTIMIZATION: Minimal text normalization - only critical fixes.
    
    Reduced from 50+ regex operations to just 3 essential ones.
    Over-normalization corrupts natural speech and adds latency.
    """
    out = str(text or "")

    # Only fix currency symbols that TTS reads awkwardly
    out = re.sub(r"\b(?:rs\.?|inr)\s*([0-9][0-9,]*)", r"\1", out, flags=re.IGNORECASE)
    out = re.sub(r"₹\s*([0-9][0-9,]*)", r"\1", out)

    # Only fix time ranges for Hindi (most critical for comprehension)
    if str(language or "").startswith("hi"):
        out = re.sub(r"\b9\s*AM\s*(?:-|to|se)\s*9\s*PM\b", "सुबह 9 से रात 9 तक", out, flags=re.IGNORECASE)
    
    # Let TTS handle everything else naturally - no aggressive word/phrase replacement
    return out


def _is_recording_notice(text: str) -> bool:
    return analyze_turn(text).is_recording_notice


def _is_user_end_call_request(text: str) -> bool:
    return analyze_turn(text).intent == "end_call"


_HI_DIGIT_WORDS = {
    "0": "शून्य",
    "1": "एक",
    "2": "दो",
    "3": "तीन",
    "4": "चार",
    "5": "पाँच",
    "6": "छह",
    "7": "सात",
    "8": "आठ",
    "9": "नौ",
}


def _phone_readback_text(number: str, language: str = "hi") -> str:
    """Return a safe spoken phone readback. Never pronounce pairs as Hindi numbers."""
    digits = "".join(ch for ch in str(number or "") if ch.isdigit())[:10]
    if not digits:
        return ""
    pairs = [digits[i:i + 2] for i in range(0, len(digits), 2)]
    if str(language or "").lower().startswith("en"):
        spoken_pairs = [" ".join(pair) for pair in pairs]
        return f"{', '.join(spoken_pairs)} — is that correct?"
    spoken_pairs = [" ".join(_HI_DIGIT_WORDS.get(ch, ch) for ch in pair) for pair in pairs]
    return f"{', '.join(spoken_pairs)} — सही है?"


def _runtime_required_fields(config: dict) -> list[str]:
    """Read required runtime fields from agent config, with safe defaults."""
    if not isinstance(config, dict):
        return []
    runtime_cfg = config.get("runtime") if isinstance(config.get("runtime"), dict) else {}
    value = runtime_cfg.get("required_fields") or config.get("required_fields")
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item or "").strip()]
    return []


def _initial_voice_language(config: dict) -> str:
    """Choose the initial voice language mode without changing TTS identity."""
    stt_lang = str((config or {}).get("stt_language") or "").strip().lower()
    language_policy = str(((config or {}).get("runtime") or {}).get("language_policy") or "").strip().lower()
    if language_policy in {"hinglish", "hi", "en"}:
        return "hinglish" if language_policy == "hinglish" else language_policy
    if stt_lang in {"multi", "hi-en", "hinglish", "en-in"}:
        return "hinglish"
    if stt_lang.startswith("hi"):
        return "hi"
    if stt_lang.startswith("en"):
        return "en"
    return "unknown"


def _has_submit_webhook(config: dict) -> bool:
    tools_config = config.get("tools") if isinstance(config, dict) else None
    if not isinstance(tools_config, dict):
        return False
    return any(bool(wh.get("name") and wh.get("url")) for wh in tools_config.get("webhooks", []) or [])


def _infer_runtime_required_fields(config: dict, structured_kb=None) -> list[str]:
    explicit = _runtime_required_fields(config)
    if explicit:
        return explicit
    if structured_kb is None or not _has_submit_webhook(config):
        return []
    try:
        names = [str(name or "").lower() for name in structured_kb.kb_names()]
    except Exception:
        names = []
    fields: list[str] = []
    if any("room" in name for name in names):
        fields.append("room")
    if any("service" in name or "cervice" in name for name in names):
        fields.append("service")
    return fields


def _update_runtime_from_kb_match(session, kb_name: str, record: dict) -> None:
    try:
        state = session.userdata.get("runtime_state")
        if not isinstance(state, ConversationState):
            return
        field = apply_kb_match(state, kb_name, record)
        if field:
            logger.info(
                "[RuntimeState] matched field=%s state=%s missing=%s record_keys=%s",
                field,
                state.current_state,
                state.missing_fields(),
                sorted((record or {}).keys()),
            )
    except Exception as e:
        logger.debug(f"[RuntimeState] KB match update failed: {e}")


def _mark_runtime_submitting(session, tool_name: str) -> None:
    try:
        state = session.userdata.get("runtime_state")
        if isinstance(state, ConversationState):
            state.mark_submitting(tool_name)
            logger.info("[RuntimeState] submitting tool=%s missing=%s", tool_name, state.missing_fields())
    except Exception as e:
        logger.debug(f"[RuntimeState] submitting update failed: {e}")


def _mark_runtime_submitted(session, tool_name: str) -> None:
    try:
        state = session.userdata.get("runtime_state")
        if isinstance(state, ConversationState):
            state.mark_submitted(tool_name)
            logger.info("[RuntimeState] submitted tool=%s state=%s", tool_name, state.current_state)
    except Exception as e:
        logger.debug(f"[RuntimeState] submitted update failed: {e}")


def _runtime_submit_block_reason(session) -> str | None:
    try:
        state = session.userdata.get("runtime_state")
        if isinstance(state, ConversationState):
            return state.submit_block_reason()
    except Exception as e:
        logger.debug(f"[RuntimeState] submit guard failed: {e}")
    return None


def _set_runtime_field(session, name: str, value: object) -> None:
    try:
        state = session.userdata.get("runtime_state")
        if isinstance(state, ConversationState):
            state.set_field(name, value)
            logger.info("[RuntimeState] captured field=%s state=%s missing=%s", name, state.current_state, state.missing_fields())
    except Exception as e:
        logger.debug(f"[RuntimeState] field update failed: {e}")


def _update_language_from_current_speech(session, user_text: str) -> None:
    """
    BOLNA.AI OPTIMIZATION: Simplified language detection - no complex switching.
    
    Detect language once at start, then maintain consistency throughout the call.
    This prevents jarring voice/accent changes mid-conversation.
    """
    try:
        userdata = getattr(session, "userdata", {})
        
        # Only detect language if not already set (first utterance)
        if userdata.get("preferred_language") == "unknown":
            turn = analyze_turn(user_text, current_language="unknown")
            
            if turn.language in ("en", "hi", "hinglish"):
                userdata["preferred_language"] = turn.language
                userdata["voice_language_mode"] = turn.language
                
                # Update runtime state language
                state = userdata.get("runtime_state")
                if isinstance(state, ConversationState):
                    state.preferred_language = turn.language
                    
                logger.info(f"[LanguageAdapt] Set language to {turn.language} (locked for call)")
        # Language is now locked for the duration of the call - no mid-call switching
    except Exception as e:
        logger.debug(f"[LanguageAdapt] Language detection failed: {e}")


def _update_booking_fields_from_text(session, text: str) -> None:
    """Best-effort deterministic capture for simple appointment fields."""
    try:
        state = session.userdata.get("runtime_state")
        if not isinstance(state, ConversationState):
            return
        required = set(state.required_fields or [])
        if not required:
            return
        raw = str(text or "").strip()
        normalized = normalize_for_policy(raw)

        if "customer_phone" in required:
            try:
                from ivr_bridge import normalize_stt_phone_text
                phone_text = normalize_stt_phone_text(raw)
            except Exception:
                phone_text = raw
            digits = "".join(ch for ch in phone_text if ch.isdigit())
            if len(digits) >= 10:
                state.set_field("customer_phone", digits[:10])

        if "customer_name" in required and not state.collected_fields.get("customer_name"):
            name_patterns = (
                r"\bmy name is\s+(.{2,40})$",
                r"\bi am\s+(.{2,40})$",
                r"\bthis is\s+(.{2,40})$",
                r"(?:मेरा नाम|नाम)\s+(.{2,40})$",
            )
            for pattern in name_patterns:
                match = re.search(pattern, raw, flags=re.IGNORECASE)
                if match:
                    name = re.sub(r"[^\w\s\u0900-\u097f'.-]", "", match.group(1)).strip()
                    if name:
                        state.set_field("customer_name", name)
                    break

        if "appointment_datetime" in required and not state.collected_fields.get("appointment_datetime"):
            date_words = (
                "today", "tomorrow", "tonight", "morning", "afternoon", "evening",
                "am", "pm", "a.m", "p.m", "monday", "tuesday", "wednesday",
                "thursday", "friday", "saturday", "sunday",
                "आज", "कल", "परसों", "सुबह", "दोपहर", "शाम", "रात", "बजे", "तारीख",
            )
            has_time = bool(re.search(r"\b\d{1,2}\s*(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)?\b", raw, flags=re.IGNORECASE))
            if has_time and any(word in normalized or word in raw for word in date_words):
                state.set_field("appointment_datetime", raw)
    except Exception as e:
        logger.debug(f"[RuntimeState] booking field capture failed: {e}")



def _accumulate_phone_digits(session, new_text: str) -> str:
    """
    Accumulate phone number digits across multiple user turns.
    Handles incremental number building like:
      Turn 1: "9 9 5 3"
      Turn 2: "double 2"
      Turn 3: "0 4 8 7"
    Result: "9953220487"
    """
    try:
        from ivr_bridge import normalize_stt_phone_text
        
        userdata = getattr(session, "userdata", {})
        
        # Get accumulated digits from previous turns
        accumulated = userdata.get("phone_digits_buffer", "")
        
        # Normalize new text
        normalized_new = normalize_stt_phone_text(new_text)
        digits_new = "".join(c for c in normalized_new if c.isdigit())
        
        # Append to buffer
        accumulated += digits_new
        userdata["phone_digits_buffer"] = accumulated
        
        logger.info(f"[PhoneAccumulator] Buffer: '{accumulated}' (added {len(digits_new)} digits)")
        
        # If we have 10+ digits, extract phone number
        if len(accumulated) >= 10:
            phone = accumulated[:10]
            userdata["phone_digits_buffer"] = ""  # Clear buffer
            logger.info(f"[PhoneAccumulator] Complete phone number: {phone}")
            return phone
        
        return accumulated
        
    except Exception as e:
        logger.debug(f"[PhoneAccumulator] Error: {e}")
        return ""


def _clear_phone_buffer(session):
    """Clear the phone number accumulation buffer."""
    try:
        userdata = getattr(session, "userdata", {})
        userdata["phone_digits_buffer"] = ""
        logger.debug("[PhoneAccumulator] Buffer cleared")
    except Exception:
        pass

# ── STT phone-number normalisation ─────────────────────────────────────────
# FIXED v6: handles double/triple on multi-digit groups, MM noise stripping,
# and correct first-digit-only expansion rule.

import re

_FAREWELL_PHRASES = (
    "goodbye", "good bye", "bye bye", "have a great day", "have a nice day",
    "talk to you later", "take care", "thanks for calling", "thank you for calling",
    "अलविदा", "शुक्रिया", "नमस्ते",
    "दिन शुभ रहे", "आपका दिन शुभ",
    "phir milenge", "phir baat", "shukriya", "dhanyavaad",
    # More specific farewell patterns — not just "धन्यवाद" alone (too broad)
    "धन्यवाद। truefitt", "धन्यवाद, अपना", "धन्यवाद। अपना",
    "take care, goodbye", "take care. goodbye",
)


def _last_assistant_is_farewell(transcript: list) -> bool:
    if not transcript:
        return False
    last = transcript[-1]
    if last.get("role") != "agent":
        return False
    text = (last.get("text") or "").lower()
    return any(p in text for p in _FAREWELL_PHRASES)


_HARD_FAREWELL_PHRASES = (
    "goodbye", "good bye", "bye bye",
    "have a great day", "have a nice day", "have a good day",
    "take care", "talk to you later",
    "अलविदा", "दिन शुभ हो", "शुभ दिन",
    "दिन शुभ रहे", "आपका दिन शुभ", "शुभ रहे",
    "धन्यवाद। truefitt", "शुक्रिया। आपका",
    "phir milenge",
)


def _is_hard_farewell(text: str) -> bool:
    if not text:
        return False
    t = text.lower()
    return any(p in t for p in _HARD_FAREWELL_PHRASES)


try:
    from livekit.plugins import anthropic
except ImportError:
    anthropic = None

try:
    from livekit.plugins import google
except ImportError:
    google = None

try:
    from livekit.plugins import elevenlabs
except ImportError:
    elevenlabs = None

try:
    from livekit.plugins import cartesia
except ImportError:
    cartesia = None

try:
    from bakbak_tts import RayaTTS as BakBakTTS
except ImportError:
    BakBakTTS = None

try:
    from livekit.plugins.turn_detector.multilingual import MultilingualModel as _TurnDetectorMultilingual
except ImportError:
    _TurnDetectorMultilingual = None

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_THIS_DIR, ".env"), override=True)


class KeyRotator:
    def __init__(self, keys: list[str]) -> None:
        self._keys = [k.strip() for k in keys if k.strip()]
        if not self._keys:
            raise ValueError("KeyRotator: no API keys provided")
        self._index = 0
        self._lock = threading.Lock()
        logger.info(f"[KeyRotator] Loaded {len(self._keys)} key(s)")

    def next(self) -> str:
        with self._lock:
            key = self._keys[self._index]
            self._index = (self._index + 1) % len(self._keys)
            return key

    @classmethod
    def from_env(cls, multi_var: str, single_var: str) -> "KeyRotator":
        raw = os.getenv(multi_var, "").strip()
        if raw:
            keys = [k.strip() for k in raw.split(",") if k.strip()]
        else:
            single = os.getenv(single_var, "").strip()
            keys = [single] if single else []
        return cls(keys)


_deepgram_rotator: KeyRotator | None = None
_openrouter_rotator: KeyRotator | None = None


def get_deepgram_rotator() -> KeyRotator:
    global _deepgram_rotator
    if _deepgram_rotator is None:
        _deepgram_rotator = KeyRotator.from_env("DEEPGRAM_API_KEYS", "DEEPGRAM_API_KEY")
    return _deepgram_rotator


def get_openrouter_rotator() -> KeyRotator:
    global _openrouter_rotator
    if _openrouter_rotator is None:
        _openrouter_rotator = KeyRotator.from_env("OPENROUTER_API_KEYS", "OPENROUTER_API_KEY")
    return _openrouter_rotator


database.init_db()
server = AgentServer()

_VAD: silero.VAD | None = None


def get_vad() -> silero.VAD:
    global _VAD
    if _VAD is None:
        _VAD = silero.VAD.load(
            min_silence_duration=0.4,    # was 0.7s — detect end of speech faster
            min_speech_duration=0.15,    # was 0.2s — accept shorter utterances
            prefix_padding_duration=0.2, # was 0.3s
            activation_threshold=0.6,
            max_buffered_speech=60.0,    # was 8.0s — 8s caused VAD overflow on long turns, dropping audio
        )
    return _VAD


_TURN_DETECTOR = None


def get_turn_detector():
    global _TURN_DETECTOR
    if _TurnDetectorMultilingual is None:
        return None
    if _TURN_DETECTOR is None:
        try:
            _TURN_DETECTOR = _TurnDetectorMultilingual()
        except Exception as e:
            logger.warning(f"[TurnDetector] init failed: {e}")
            _TURN_DETECTOR = None
    return _TURN_DETECTOR


_HTTP_CLIENT: httpx.AsyncClient | None = None


async def get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0),
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
    return _HTTP_CLIENT


async def switch_stt_for_number_capture(session, entering: bool,
                                         original_language: str,
                                         original_model: str) -> bool:
    """Switch Deepgram STT for number capture while respecting user's language preference.
    FIXED: update_options(stt=...) removed in LiveKit agents v2.
    Uses set_stt() if available, falls back to _stt direct assignment.
    FIXED: Respects user's explicit language preference (English-only, Hindi-only, etc.)
    """
    try:
        # Get user's explicit language preference
        userdata = getattr(session, "userdata", {})
        preferred_lang = userdata.get("preferred_language", "hi")
        language_locked = userdata.get("language_locked", False)
        
        if entering:
            # Use user's preferred language for number capture if locked
            capture_lang = preferred_lang if language_locked else "hi"
            
            # For English-only users, use English STT for numbers
            if capture_lang == "en":
                capture_lang = "en-US"
            elif capture_lang == "hinglish":
                capture_lang = "hi"  # Hinglish → Hindi for better number recognition
            
            new_stt = deepgram.STT(
                model="nova-3",
                language=capture_lang,
                smart_format=True,
                numerals=True,
                no_delay=True,
            )
            logger.info(f"[STT-Switch] Entering number capture → nova-3/{capture_lang} (user pref: {preferred_lang}, locked: {language_locked})")
        else:
            restore_lang = original_language or "hi"
            restore_model = (
                original_model
                if original_model and "whisper" not in original_model.lower()
                else "nova-3"
            )
            new_stt = deepgram.STT(
                model=restore_model,
                language="hi" if restore_lang == "multi" else restore_lang,
                smart_format=True,
                numerals=True,
                no_delay=True,
            )
            logger.info(f"[STT-Switch] Restoring → {restore_lang}/{restore_model}")

        # Try all available APIs in order
        if hasattr(session, 'set_stt') and callable(session.set_stt):
            await session.set_stt(new_stt)
            logger.info("[STT-Switch] Used session.set_stt()")
            return True
        elif hasattr(session, 'update_options'):
            try:
                await session.update_options(stt=new_stt)
                logger.info("[STT-Switch] Used session.update_options(stt=)")
                return True
            except TypeError:
                pass  # stt kwarg removed in this version
        if hasattr(session, '_stt'):
            session._stt = new_stt
            logger.info("[STT-Switch] Used session._stt direct assignment")
            return True

        logger.warning("[STT-Switch] No STT switch API found — STT unchanged")
        return False

    except Exception as e:
        logger.warning(f"[STT-Switch] Failed: {e}")
        return False


@function_tool()
async def get_current_time(context: RunContext) -> str:
    """Get the current date and time in IST (Indian Standard Time)."""
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    ist = now + timedelta(hours=5, minutes=30)
    return ist.strftime("Current IST time: %Y-%m-%d %H:%M:%S. Day: %A.")


def _validate_appointment_datetime(appointment_datetime: str, current_time: datetime) -> tuple[bool, str]:
    """
    Validate that appointment date/time is in the future.
    
    Returns:
        (is_valid, error_message)
    """
    if not appointment_datetime or not isinstance(appointment_datetime, str):
        return True, ""  # Let LLM handle missing/invalid format
    
    text = appointment_datetime.lower().strip()
    
    # Quick check for obvious past indicators
    past_indicators = ["yesterday", "last week", "last month", "ago", "कल था", "पिछले"]
    if any(indicator in text for indicator in past_indicators):
        return False, "Cannot book appointments in the past. Please provide a future date and time."
    
    # Check for "today" with time - need to validate time hasn't passed
    if "today" in text or "आज" in text:
        # Extract time if present
        import re
        time_match = re.search(r'(\d{1,2})\s*(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?', text, re.IGNORECASE)
        if time_match:
            hour = int(time_match.group(1))
            minute = int(time_match.group(2) or 0)
            meridiem = (time_match.group(3) or "").lower()
            
            # Convert to 24-hour format
            if meridiem and 'pm' in meridiem and hour != 12:
                hour += 12
            elif meridiem and 'am' in meridiem and hour == 12:
                hour = 0
            
            # Get current IST time
            from datetime import timedelta
            ist_now = current_time + timedelta(hours=5, minutes=30)
            
            # Check if time has passed
            if hour < ist_now.hour or (hour == ist_now.hour and minute <= ist_now.minute):
                return False, f"The time {time_match.group(0)} has already passed today. Please choose a future time."
    
    # If we can't determine it's past, allow it (LLM will handle complex parsing)
    return True, ""


@function_tool()
async def calculate(context: RunContext, expression: str) -> str:
    """Evaluate a math expression."""
    import ast, operator
    ops = {
        ast.Add: operator.add, ast.Sub: operator.sub,
        ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow, ast.USub: operator.neg, ast.Mod: operator.mod,
    }
    def _eval(node):
        if isinstance(node, ast.Expression): return _eval(node.body)
        elif isinstance(node, ast.Constant): return node.value
        elif isinstance(node, ast.BinOp): return ops[type(node.op)](_eval(node.left), _eval(node.right))
        elif isinstance(node, ast.UnaryOp): return ops[type(node.op)](_eval(node.operand))
        else: raise ValueError(f"Unsupported: {ast.dump(node)}")
    try:
        return f"{expression} = {_eval(ast.parse(expression, mode='eval'))}"
    except Exception as e:
        return f"Could not calculate '{expression}': {e}"


@function_tool()
async def web_search(context: RunContext, query: str) -> str:
    """Search the web for current information."""
    try:
        client = await get_http_client()
        resp = await client.get("https://api.duckduckgo.com/",
            params={"q": query, "format": "json", "no_html": "1", "skip_disambig": "1"})
        data = resp.json()
        if data.get("AbstractText"):
            return f"Search result for '{query}': {data['AbstractText']}"
        topics = data.get("RelatedTopics", [])
        results = [t["Text"] for t in topics[:3] if isinstance(t, dict) and t.get("Text")]
        return (f"Search results for '{query}':\n" + "\n".join(f"- {r}" for r in results)) if results else f"No results for '{query}'."
    except Exception as e:
        return f"Search failed: {e}"


@function_tool()
async def lookup_weather(context: RunContext, location: str) -> str:
    """Get current weather for a location."""
    try:
        client = await get_http_client()
        resp = await client.get(f"https://wttr.in/{location}", params={"format": "j1"})
        data = resp.json()
        current = data.get("current_condition", [{}])[0]
        return (f"Weather in {location}: {current.get('weatherDesc',[{}])[0].get('value','?')}, "
                f"{current.get('temp_F','?')}°F ({current.get('temp_C','?')}°C), "
                f"humidity {current.get('humidity','?')}%, wind {current.get('windspeedMiles','?')} mph.")
    except Exception as e:
        return f"Could not get weather for {location}: {e}"


async def _drain_audio_and_disconnect(session, room, label: str = "EndCall",
                                       session_closed_event=None) -> bool:
    # Guard against concurrent teardown (e.g. end_call tool + farewell auto-hangup racing).
    ud = getattr(session, "userdata", None) if session else None
    if isinstance(ud, dict):
        if ud.get("_teardown_started"):
            logger.info(f"[{label}] Teardown already in progress — skipping duplicate")
            return False
        ud["_teardown_started"] = True

    # BOLNA.AI OPTIMIZATION: Minimal wait for final TTS (<500ms total)
    # Wait for final TTS before deleting the LiveKit room. Deleting the room
    # sends SIP BYE immediately, so skipping this cuts off "thank you/goodbye".
    should_wait_for_final_audio = label in ("EndCall", "FarewellAuto", "SilenceFarewell")
    if should_wait_for_final_audio or label not in ("SilenceHangup",):
        try:
            saw_active_state = False
            # OPTIMIZED: 3 iterations (300ms) instead of 8 (1.6s) - Bolna.ai standard
            for _ in range(3):
                await asyncio.sleep(0.1)
                state = getattr(session, "agent_state", None) if session else None
                if state is None:
                    break
                state_text = str(state).lower()
                if state_text in ("speaking", "thinking"):
                    saw_active_state = True
                    continue
                if saw_active_state:
                    break

            # OPTIMIZED: 150ms grace period (total ~450ms) - Bolna.ai level latency
            await asyncio.sleep(0.15 if should_wait_for_final_audio else 0.1)
        except Exception as e:
            logger.warning(f"[{label}] drain wait failed: {e}")

    # ── Step 1: Delete the room FIRST (sends SIP BYE immediately) ──────────
    deleted = False
    if room:
        room_name = room.name
        try:
            lk = api.LiveKitAPI(
                url=os.getenv("LIVEKIT_URL", ""),
                api_key=os.getenv("LIVEKIT_API_KEY", ""),
                api_secret=os.getenv("LIVEKIT_API_SECRET", ""),
            )
            await lk.room.delete_room(api.DeleteRoomRequest(room=room_name))
            await lk.aclose()
            logger.info(f"[{label}] Room {room_name} deleted via server API (SIP BYE sent)")
            deleted = True
        except Exception as e:
            logger.warning(f"[{label}] Server API delete failed, falling back: {e}")
            try:
                await room.disconnect()
                logger.info(f"[{label}] Room disconnected after drain")
                deleted = True
            except Exception as e2:
                logger.warning(f"[{label}] room.disconnect failed: {e2}")

    # ── Step 2: Close the session (stops SDK pipelines) ────────────────────
    if session is not None:
        try:
            await asyncio.wait_for(session.aclose(), timeout=3.0)
        except (asyncio.TimeoutError, Exception) as e:
            logger.debug(f"[{label}] session.aclose: {e}")

    # ── Step 3: Unblock the entrypoint ─────────────────────────────────────
    if session_closed_event is not None:
        session_closed_event.set()

    return deleted


@function_tool()
async def end_call(context: RunContext) -> str:
    """End the current call when conversation is complete."""
    ud = context.userdata or {}
    # Check if teardown already started (e.g. farewell auto-hangup racing with tool call)
    if isinstance(ud, dict) and ud.get("_teardown_started"):
        logger.info("[EndCall] Teardown already in progress — skipping duplicate end_call")
        return "Call ended."
    logger.info("[EndCall] Agent requested end call — deleting room")
    room = ud.get("room") if isinstance(ud, dict) else None
    if room is None:
        room = getattr(context.session, "room", None) or getattr(context, "room", None)
    session = getattr(context, "session", None)
    session_closed_event = ud.get("session_closed_event") if isinstance(ud, dict) else None
    await _drain_audio_and_disconnect(session, room, label="EndCall",
                                      session_closed_event=session_closed_event)
    return "Call ended."


@function_tool()
async def collect_phone_dtmf(context: RunContext) -> str:
    """Collect customer phone number via keypad (DTMF)."""
    try:
        session = context.session
        plivo_session = getattr(session, '_plivo_session', None)
        if not plivo_session:
            return "DTMF not available — ask user to speak number"
        collected: asyncio.Future = asyncio.get_running_loop().create_future()
        async def on_done(number: str):
            if not collected.done(): collected.set_result(number)
        await plivo_session.start_dtmf_collection(on_done)
        number = await asyncio.wait_for(collected, timeout=30.0)
        return f"Customer phone number collected: {number}"
    except asyncio.TimeoutError:
        return "Timeout — user did not enter number"
    except Exception as e:
        return f"DTMF collection failed: {e}"


@function_tool()
async def transfer_call(context: RunContext, reason: str) -> str:
    """Transfer the call to a human agent."""
    try:
        session = context.session
        plivo_session = getattr(session, '_plivo_session', None)
        if not plivo_session:
            return ("TRANSFER_UNAVAILABLE: Cannot transfer on this channel. "
                    "Help the user yourself or provide a contact number instead.")
        transfer_number = session._config.get("transfer_phone_number") if hasattr(session, '_config') else None
        if not transfer_number:
            transfer_number = os.getenv("TRANSFER_PHONE_NUMBER", "")
        if not transfer_number:
            return "No transfer number configured"
        success = await plivo_session.transfer_call(transfer_number)
        return f"Call transferred to {transfer_number}" if success else "Transfer failed"
    except Exception as e:
        return f"Transfer failed: {e}"


BUILTIN_TOOLS = {
    "get_current_time": get_current_time,
    "calculate": calculate,
    "web_search": web_search,
    "lookup_weather": lookup_weather,
    "collect_phone_dtmf": collect_phone_dtmf,
    "transfer_call": transfer_call,
}
_PHONE_ONLY_TOOLS = {"collect_phone_dtmf"}


def _sanitize_json_schema(schema: dict) -> dict:
    """Fix common JSON schema issues that cause OpenAI 400 errors.

    - array type missing 'items' → add items: {type: string}
    - Recurses into nested properties and array items.
    """
    if not isinstance(schema, dict):
        return schema
    result = dict(schema)
    if result.get("type") == "array" and "items" not in result:
        result["items"] = {"type": "string"}
    if "properties" in result and isinstance(result["properties"], dict):
        result["properties"] = {
            k: _sanitize_json_schema(v)
            for k, v in result["properties"].items()
        }
    if "items" in result and isinstance(result["items"], dict):
        result["items"] = _sanitize_json_schema(result["items"])
    return result


def create_webhook_tool(webhook_config: dict):
    name = webhook_config["name"]
    description = webhook_config.get("description", f"Call the {name} webhook")
    url = webhook_config["url"]
    method = webhook_config.get("method", "POST").upper()
    custom_params = webhook_config.get("parameters")
    if custom_params and isinstance(custom_params, dict) and custom_params.get("properties"):
        # Sanitize the schema to fix array-without-items and other OpenAI 400 triggers
        sanitized_props = {
            k: _sanitize_json_schema(v)
            for k, v in custom_params["properties"].items()
        }
        params_schema = {"type": "object", "properties": sanitized_props, "required": custom_params.get("required", [])}
    else:
        params_schema = {"type": "object", "properties": {"data": {"type": "string", "description": "Data to send"}}, "required": ["data"]}
    raw_schema = {"name": name, "description": description, "type": "object", "parameters": params_schema}
    idempotency_fields = webhook_config.get("idempotency_fields")
    if not isinstance(idempotency_fields, list):
        idempotency_fields = ["hco_id", "room_id", "service_id"]
    tool_spec = make_tool_spec(name, params_schema, idempotency_fields=idempotency_fields)

    async def webhook_handler(context: RunContext, raw_arguments: dict) -> str:
        room_name = ""
        try: room_name = context.session.room.name
        except Exception: pass
        payload = {"tool_name": name, "room_name": room_name, **raw_arguments}
        persisted_payload = {
            **payload,
            "_retry_url": url,
            "_retry_method": method,
        }
        tool_state = None
        
        # DATETIME VALIDATION: Check appointment_datetime before webhook execution
        appointment_datetime = raw_arguments.get("appointment_datetime")
        if appointment_datetime:
            current_time = datetime.now(timezone.utc)
            is_valid, error_msg = _validate_appointment_datetime(appointment_datetime, current_time)
            if not is_valid:
                logger.warning(f"[WebhookTool:{name}] Appointment datetime validation failed: {error_msg}")
                return error_msg
        
        block_reason = _runtime_submit_block_reason(context.session)
        if block_reason:
            logger.warning(f"[WebhookTool:{name}] Runtime guard blocked submit: {block_reason}")
            return (
                f"Webhook '{name}' blocked by runtime guard: {block_reason}. "
                "Ask for the missing information or do not submit again if already submitted."
            )
        executed_keys = context.session.userdata.setdefault("executed_tool_keys", set())
        call_id = room_name or str(id(context.session))
        tool_check = check_tool_execution(
            spec=tool_spec,
            payload=payload,
            call_id=call_id,
            executed_keys=executed_keys,
        )
        if not tool_check.allowed:
            logger.warning(
                "[WebhookTool:%s] Tool registry blocked execution: reason=%s key=%s missing=%s",
                name,
                tool_check.reason,
                tool_check.idempotency_key,
                tool_check.missing,
            )
            return (
                f"Webhook '{name}' blocked by tool registry: {tool_check.reason}. "
                "Do not claim the request was submitted."
            )
        persistent_execution = None
        try:
            agent_id = ""
            try:
                agent_id = str(context.session.userdata.get("agent_id") or "")
            except Exception:
                agent_id = ""
            persistent_execution = await asyncio.to_thread(
                database.begin_tool_execution,
                agent_id=agent_id,
                call_id=call_id,
                room_name=room_name,
                tool_name=name,
                idempotency_key=tool_check.idempotency_key,
                payload=persisted_payload,
            )
            if not persistent_execution.get("allowed"):
                reason = str(persistent_execution.get("reason") or "duplicate")
                logger.warning(
                    "[WebhookTool:%s] Persistent idempotency blocked execution: reason=%s key=%s",
                    name,
                    reason,
                    tool_check.idempotency_key,
                )
                return (
                    f"Webhook '{name}' blocked by persistent idempotency: {reason}. "
                    "Do not claim the request was submitted again."
                )
        except Exception as e:
            logger.warning(f"[WebhookTool:{name}] Persistent idempotency unavailable, using session guard: {e}")
        try:
            tool_state = context.session.userdata.setdefault("tool_activity", {})
            now = asyncio.get_running_loop().time()
            tool_state["active_count"] = int(tool_state.get("active_count") or 0) + 1
            tool_state["last_started_at"] = now
            tool_state["last_tool_name"] = name
            tool_state["last_idempotency_key"] = tool_check.idempotency_key
            tool_state["post_tool_followup_done"] = False
            _mark_runtime_submitting(context.session, name)
        except Exception:
            tool_state = None
        try:
            logger.info(
                f"[WebhookTool:{name}] Calling {method} {url} "
                f"payload_keys={sorted(payload.keys())}"
            )
            client = await get_http_client()
            resp = await (client.get(url, params={k: str(v) for k, v in payload.items()}) if method == "GET" else client.post(url, json=payload))
            logger.info(f"[WebhookTool:{name}] Response {resp.status_code}: {resp.text[:300]!r}")
            if 200 <= int(resp.status_code) < 300:
                try:
                    await asyncio.to_thread(
                        database.finish_tool_execution,
                        tool_check.idempotency_key,
                        status="success",
                        response_status=int(resp.status_code),
                        response_text=resp.text[:2000],
                    )
                except Exception as e:
                    logger.warning(f"[WebhookTool:{name}] Could not persist success: {e}")
                mark_tool_executed(executed_keys, tool_check.idempotency_key)
                _mark_runtime_submitted(context.session, name)
            else:
                try:
                    await asyncio.to_thread(
                        database.finish_tool_execution,
                        tool_check.idempotency_key,
                        status="failed",
                        response_status=int(resp.status_code),
                        response_text=resp.text[:2000],
                    )
                except Exception as e:
                    logger.warning(f"[WebhookTool:{name}] Could not persist HTTP failure: {e}")
            return f"Webhook '{name}' responded ({resp.status_code}): {resp.text[:1000]}"
        except Exception as e:
            logger.warning(f"[WebhookTool:{name}] Failed: {e}")
            try:
                await asyncio.to_thread(
                    database.finish_tool_execution,
                    tool_check.idempotency_key,
                    status="failed",
                    error_message=str(e)[:1000],
                )
            except Exception as persist_err:
                logger.warning(f"[WebhookTool:{name}] Could not persist exception failure: {persist_err}")
            return f"Webhook '{name}' failed: {e}"
        finally:
            if tool_state is not None:
                try:
                    tool_state["active_count"] = max(0, int(tool_state.get("active_count") or 1) - 1)
                    tool_state["last_completed_at"] = asyncio.get_running_loop().time()
                    tool_state["last_tool_name"] = name
                    tool_state["post_tool_followup_done"] = False
                except Exception:
                    pass

    webhook_handler.__name__ = name
    return function_tool(name=name, description=description, raw_schema=raw_schema)(webhook_handler)


def create_knowledge_base_tool(config: dict):
    agent_id = config.get("id", "") if isinstance(config, dict) else str(config)
    agent_name = config.get("name", "this agent") if isinstance(config, dict) else "this agent"

    # Build a dynamic description from the actual KB document titles.
    # This tells the LLM exactly what information is available so it knows when to call the tool.
    kb_topics = ""
    if agent_id:
        try:
            docs = knowledge_base.list_documents(agent_id)
            if docs:
                titles = [d["title"] for d in docs if d.get("title")][:8]  # cap at 8
                if titles:
                    kb_topics = " Topics covered: " + "; ".join(titles) + "."
        except Exception:
            pass  # fallback to generic description if KB listing fails

    description = (
        f"Search the knowledge base for {agent_name}."
        f"{kb_topics} "
        "Call this tool BEFORE answering ANY factual question — "
        "never answer from memory. Always use retrieved information."
    )

    raw_schema = {
        "name": "search_knowledge_base",
        "description": description,
        "type": "object",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The customer's question or the information being looked up",
                }
            },
            "required": ["query"],
        },
    }

    async def search_knowledge_base(context: RunContext, raw_arguments: dict) -> str:
        query = str((raw_arguments or {}).get("query") or "").strip()
        if not query:
            return ""
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(knowledge_base.query_knowledge_base, config, query, max_results=5),
                timeout=8.0,
            )
            return result or "No relevant information found in the knowledge base."
        except asyncio.TimeoutError:
            logger.warning(f"[KB] search_knowledge_base timed out for query: {query[:60]!r}")
            return "Knowledge base lookup timed out. Please try again."
        except Exception as e:
            logger.warning(f"[KB] search_knowledge_base error: {e}")
            return ""

    search_knowledge_base.__name__ = "search_knowledge_base"
    return function_tool(
        name="search_knowledge_base",
        description=description,
        raw_schema=raw_schema,
    )(search_knowledge_base)


def make_stt(provider: str, model: str, language: str | None = None):
    lang = language or "en"
    if provider == "deepgram":
        kwargs = dict(smart_format=True, no_delay=True, numerals=True)
        if lang == "multi":
            # nova-3 with hi handles Hinglish (Hindi+English code-switching) naturally
            return deepgram.STT(model="nova-3", language="hi", **kwargs)
        return deepgram.STT(model=model, language=lang, **kwargs)
    if provider == "openai":
        if lang == "multi":
            return openai.STT(model=model if model else "whisper-1")
        return openai.STT(model=model if model else "whisper-1", language=lang)
    if provider == "assemblyai":
        if assemblyai_plugin is None:
            logger.warning("[STT] livekit-plugins-assemblyai not installed — falling back to deepgram")
            return deepgram.STT(model="nova-3", language=lang)
        if lang in ("hi", "multi", "hi-en"):
            stt_model = "universal-streaming-multilingual"
        else:
            stt_model = model if model in (
                "universal-streaming-english",
                "universal-streaming-multilingual",
                "u3-rt-pro",
            ) else "universal-streaming-english"
        logger.info(f"[STT] AssemblyAI: model={stt_model!r} (lang={lang!r})")
        # sample_rate=16000 is required — LiveKit resamples from 48kHz to match
        kwargs = dict(sample_rate=16000)
        if stt_model == "universal-streaming-multilingual":
            kwargs["language_detection"] = True
        return assemblyai_plugin.STT(model=stt_model, **kwargs)
    return deepgram.STT(model=model, language=lang)


def make_llm(provider: str, model: str, temperature: float = 0.7, max_tokens: int | None = None):
    if provider == "anthropic" and anthropic is not None:
        return anthropic.LLM(model=model, temperature=temperature, max_tokens=max_tokens)
    if provider == "google" and google is not None:
        return google.LLM(model=model, temperature=temperature)
    if provider == "openrouter":
        try: api_key = get_openrouter_rotator().next()
        except ValueError: api_key = os.getenv("OPENROUTER_API_KEY", "")
        or_model = model or "openai/gpt-4o-mini"
        return openai.LLM.with_openrouter(model=or_model, api_key=api_key, temperature=temperature)
    # OpenAI LLM doesn't accept max_tokens at initialization - only model and temperature
    return openai.LLM(model=model, temperature=temperature)


def _resolve_elevenlabs_voice_id(voice_hint: str | None) -> str:
    v = str(voice_hint or "").strip()
    if v and " " not in v and v.replace("_", "").replace("-", "").isalnum():
        return v
    return os.getenv("ELEVENLABS_VOICE_ID", "").strip()


def _validate_elevenlabs_voice_id(vid: str) -> bool:
    """Quick synchronous check — returns False if the voice ID is obviously invalid.
    A valid ElevenLabs voice ID is 20 alphanumeric characters.
    This catches stale/deleted IDs before they cause call failures.
    """
    if not vid:
        return False
    # ElevenLabs voice IDs are exactly 20 alphanumeric chars
    clean = vid.replace("_", "").replace("-", "")
    if not clean.isalnum():
        return False
    # Length check: ElevenLabs IDs are typically 20 chars
    if len(vid) < 10 or len(vid) > 30:
        return False
    return True


def make_tts(provider: str, voice: str, elevenlabs_voice_id: str = None, elevenlabs_model: str = None, tts_speed_value: float = 1.0, elevenlabs_stability: float = 0.5, elevenlabs_style: float = 0.2):
    if provider == "elevenlabs" and elevenlabs is not None:
        vid = _resolve_elevenlabs_voice_id(elevenlabs_voice_id) or _resolve_elevenlabs_voice_id(voice)
        if not vid:
            logger.warning("[TTS] ElevenLabs selected but no voice ID found — falling back to OpenAI TTS")
            return openai.TTS(voice="coral")
        if not _validate_elevenlabs_voice_id(vid):
            logger.warning(f"[TTS] ElevenLabs voice_id={vid!r} looks invalid — falling back to OpenAI TTS")
            return openai.TTS(voice="coral")
        model = elevenlabs_model or "eleven_turbo_v2_5"
        speed = max(0.5, min(2.0, float(tts_speed_value or 1.0)))
        logger.info(f"[TTS] ElevenLabs: voice_id={vid!r} model={model!r}")
        return elevenlabs.TTS(
            voice_id=vid, model=model, streaming_latency=2,
            voice_settings=elevenlabs.VoiceSettings(
                stability=max(0.0, min(1.0, float(elevenlabs_stability or 0.5))),
                similarity_boost=0.75,
                style=max(0.0, min(1.0, float(elevenlabs_style or 0.2))),
                speed=speed,
            ),
        )
    if provider == "cartesia" and cartesia is not None:
        return cartesia.TTS(voice=voice)
    if provider == "bakbak":
        if BakBakTTS is None: return openai.TTS(voice="coral")
        bakbak_key = os.getenv("BAKBAK_API_KEY", "").strip()
        if not bakbak_key: return openai.TTS(voice="coral")
        return BakBakTTS(api_key=bakbak_key, voice_id=voice or "ananya", speed=tts_speed_value)
    if provider == "deepgram":
        return deepgram.TTS(model=voice if voice.startswith("aura") else "aura-2-andromeda-en")
    LEGACY_VOICES = {"alloy", "echo", "fable", "onyx", "nova", "shimmer"}
    try:
        return openai.TTS(voice=voice, model="tts-1")
    except TypeError:
        return openai.TTS(voice=voice, model="tts-1")


def make_agent(config: dict, has_kb: bool = False, structured_kb=None) -> Agent:
    tools = [end_call, transfer_call]
    if config.get("tools_enabled", False):
        tools_config = config.get("tools")
        if tools_config and isinstance(tools_config, dict):
            builtin = tools_config.get("builtin", {})
            for tool_key, tool_fn in BUILTIN_TOOLS.items():
                if tool_key in _PHONE_ONLY_TOOLS: continue
                if tool_fn in tools: continue
                if builtin.get(tool_key, False):
                    tools.append(tool_fn)
            for wh in tools_config.get("webhooks", []):
                if wh.get("name") and wh.get("url"):
                    tools.append(create_webhook_tool(wh))
        else:
            for tool_key, tool_fn in BUILTIN_TOOLS.items():
                if tool_key not in _PHONE_ONLY_TOOLS and tool_fn not in tools:
                    tools.append(tool_fn)
    if has_kb:
        tools.append(create_knowledge_base_tool(config))

    # ── Generic Structured KB tool — works for ANY kb_name, ANY data type ────
    # One tool handles all structured KBs: rooms, services, products, SKUs, etc.
    # The LLM extracts the natural language entity; the backend resolves the ID.
    if structured_kb is not None and structured_kb.has_structured_kb():
        kb_names = structured_kb.kb_names()
        kb_summary = structured_kb.summary()
        _skb_ref = structured_kb

        # Build a description that lists available KBs so the LLM knows what to look up
        kb_list_desc = ", ".join(
            f"'{name}' ({count} records)" for name, count in kb_summary.items()
        )
        kb_fields_desc = "; ".join(
            f"'{name}': fields={structured_kb.get_fields(name)}, schema={structured_kb.get_schema(name)}"
            for name in kb_names
        )

        raw_schema_skb = {
            "name": "lookup_structured_kb",
            "description": (
                f"Look up exact data from a structured knowledge base. "
                f"Available KBs: {kb_list_desc}. "
                f"Fields per KB — {kb_fields_desc}. "
                "Use this to resolve any entity (room number, service name, product, SKU, etc.) "
                "to its internal IDs or metadata. "
                "The LLM must NEVER guess IDs — always call this tool to look them up. "
                "Call this tool silently without speaking a filler message first. "
                "For the first lookup, pass the user's latest exact phrase for that entity. "
                "If that returns not_found and the user spoke in a different language than the KB, "
                "retry once with a concise English meaning of the same phrase. "
                "Do not replace one entity with a different related entity."
            ),
            "type": "object",
            "parameters": {
                "type": "object",
                "properties": {
                    "kb_name": {
                        "type": "string",
                        "description": f"Which KB to search. One of: {kb_names}",
                        "enum": kb_names,
                    },
                    "query": {
                        "type": "string",
                        "description": (
                            "The natural language entity to look up. First use the user's exact words. "
                            "If that fails for a non-English phrase, retry with a concise English meaning "
                            "of the same entity, not a different related entity. "
                            "Examples: 'ER05', 'AC काम नहीं कर रहा है', 'AC not working', "
                            "'iPhone 15', 'Zone A'"
                        ),
                    },
                },
                "required": ["kb_name", "query"],
            },
        }

        async def lookup_structured_kb(context: RunContext, raw_arguments: dict) -> str:
            kb_name = str((raw_arguments or {}).get("kb_name") or "").strip()
            query   = str((raw_arguments or {}).get("query") or "").strip()
            if not kb_name or not query:
                return "Both kb_name and query are required."

            def _recent_user_texts(limit: int = 4, for_room_codes: bool = False) -> list[str]:
                """
                Get recent user utterances.
                
                FIX #3: For service matching, only use current turn to prevent context bleeding.
                For room codes, use multiple turns since STT may fragment them.
                """
                texts: list[str] = []
                try:
                    history = getattr(context.session, "history", None)
                    if not history:
                        return texts
                    if hasattr(history, "items") and not callable(history.items):
                        messages = list(history.items)
                    elif hasattr(history, "messages") and callable(history.messages):
                        messages = list(history.messages())
                    else:
                        messages = []
                    for msg in reversed(messages):
                        if getattr(msg, "role", "") != "user":
                            continue
                        text = getattr(msg, "text_content", "") or ""
                        if not text and hasattr(msg, "content"):
                            for part in (msg.content or []):
                                if isinstance(part, str):
                                    text += part
                                elif hasattr(part, "text"):
                                    text += part.text
                        text = text.strip()
                        if text:
                            texts.append(text)
                        if len(texts) >= limit:
                            break
                except Exception as e:
                    logger.debug(f"[STRUCTURED-KB] Could not read recent user text: {e}")
                
                # FIX #3: Only combine turns for room codes (which can be fragmented by STT)
                # For services, return only current turn to prevent context bleeding
                if not for_room_codes:
                    return texts[:1]  # Only current turn for services
                
                combined: list[str] = []
                # Try short rolling windows for room codes. LiveKit may split a spoken code:
                #   "My room number is s" + "1 02:07"
                # The structured matcher can repair the combined phrase.
                for size in range(2, min(4, len(texts)) + 1):
                    window = list(reversed(texts[:size]))
                    joined = " ".join(t for t in window if t).strip()
                    if joined:
                        combined.append(joined)
                return texts + combined

            def _is_city_list_query(text: str) -> bool:
                normalized = re.sub(r"[^\w\s\u0900-\u097f]", " ", str(text or "").lower())
                normalized = " ".join(normalized.split())
                if normalized in {"all", "city", "cities", "available cities", "all cities", "locations", "branches"}:
                    return True
                city_words = ("city", "cities", "location", "locations", "branch", "branches", "available")
                hindi_question_words = ("कौन", "कौनसी", "कौन कौन", "किस")
                hindi_place_words = ("शहर", "सिटी", "cities", "city", "लोकेशन", "ब्रांच", "उपलब्ध", "available")
                return (
                    any(word in normalized for word in city_words)
                    and any(word in normalized for word in ("available", "which", "what", "all", "कौन", "किस"))
                ) or (
                    any(word in normalized for word in hindi_question_words)
                    and any(word in normalized for word in hindi_place_words)
                )

            def _aggregate_city_list() -> dict | None:
                records = _skb_ref.get_all(kb_name)
                if not records:
                    return None
                cities: dict[str, dict] = {}
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    city = str(record.get("city") or record.get("City") or "").strip()
                    if not city:
                        continue
                    key = city.lower()
                    entry = cities.setdefault(key, {"city": city, "salon_count": 0, "salons": []})
                    entry["salon_count"] += 1
                    salon_name = str(record.get("salon_name") or record.get("Salon Name") or "").strip()
                    if salon_name and len(entry["salons"]) < 3:
                        entry["salons"].append(salon_name)
                if not cities:
                    return None
                city_list = sorted(cities.values(), key=lambda item: item["city"].lower())
                return {
                    "status": "aggregate",
                    "aggregate_type": "city_list",
                    "kb_name": kb_name,
                    "count": len(city_list),
                    "cities": city_list,
                    "speech_hints": {
                        "instruction": (
                            "Answer directly with the city names. Do not ask the user to provide a city "
                            "when they are asking which cities are available."
                        )
                    },
                }

            def _rating_value(record: dict) -> float | None:
                if not isinstance(record, dict):
                    return None
                raw = record.get("rating")
                if raw is None:
                    raw = record.get("Rating")
                match = re.search(r"\d+(?:\.\d+)?", str(raw or ""))
                if not match:
                    return None
                try:
                    return float(match.group(0))
                except ValueError:
                    return None

            def _is_rating_rank_query(text: str) -> bool:
                normalized = re.sub(r"[^\w\s\u0900-\u097f]", " ", str(text or "").lower())
                normalized = " ".join(normalized.split())
                if not normalized:
                    return False
                rating_words = (
                    "rating", "rated", "review", "reviews", "best", "highest", "top",
                    "अच्छा", "अच्छी", "बढ़िया", "बढिया", "सबसे", "रेटिंग",
                )
                return any(word in normalized for word in rating_words)

            def _aggregate_rating_ranking(texts: list[str]) -> dict | None:
                """BUG FIX #2: Enhanced rating extraction and explicit inclusion in response"""
                records = _skb_ref.get_all(kb_name)
                if not records:
                    return None
                ranked: list[tuple[float, dict]] = []
                for record in records:
                    value = _rating_value(record)
                    if value is not None:
                        ranked.append((value, record))
                if not ranked:
                    return None

                haystack = _normalize_entity_text(" ".join(t for t in texts if t))
                filter_fields = ("city", "City", "salon_name", "Salon Name", "address", "Address", "status", "Status")
                filtered: list[tuple[float, dict]] = []
                for value, record in ranked:
                    for field in filter_fields:
                        raw = str(record.get(field) or "").strip()
                        if raw and re.search(r"(?:^|\s)" + re.escape(_normalize_entity_text(raw)) + r"(?:\s|$)", haystack):
                            filtered.append((value, record))
                            break
                if filtered:
                    ranked = filtered

                ranked.sort(key=lambda item: item[0], reverse=True)
                
                # BUG FIX #2: Explicitly include rating in response text
                top_records = ranked[:5]
                top_rating = top_records[0][0] if top_records else None
                
                # Build explicit rating summary for LLM
                rating_summary = ""
                if top_rating:
                    rating_summary = f"Top rating: {top_rating:.1f}/5. "
                    if len(top_records) > 1:
                        rating_summary += f"Found {len(top_records)} options with ratings. "
                
                return {
                    "status": "aggregate",
                    "aggregate_type": "rating_ranking",
                    "kb_name": kb_name,
                    "count": len(top_records),
                    "records": [record for _, record in top_records],
                    "top_rating": top_rating,  # Explicit rating field
                    "rating_summary": rating_summary,  # Human-readable summary
                    "speech_hints": {
                        "instruction": (
                            f"{rating_summary}"
                            "Answer from these records only. Mention the highest-rated option first "
                            "with its rating, city/locality if present, and ask if the caller wants to use it. "
                            "The rating field is available in every record - use it."
                        )
                    },
                }

            def _normalize_entity_text(value: str) -> str:
                value = str(value or "").lower()
                value = re.sub(r"[^\w\s\u0900-\u097f]", " ", value)
                return " ".join(value.split())

            def _service_terms(record: dict) -> set[str]:
                terms: set[str] = set()
                if not isinstance(record, dict):
                    return terms
                for key in ("service_name", "Service Name", "description", "Description"):
                    raw = str(record.get(key) or "").strip()
                    if not raw:
                        continue
                    base = _normalize_entity_text(raw)
                    if len(base) >= 4:
                        terms.add(base)
                    if "(" in raw:
                        short = _normalize_entity_text(raw.split("(", 1)[0])
                        if len(short) >= 4:
                            terms.add(short)
                aliases = record.get("aliases") or record.get("Aliases") or []
                if isinstance(aliases, str):
                    aliases = [aliases]
                if isinstance(aliases, list):
                    for alias in aliases:
                        alias_norm = _normalize_entity_text(str(alias))
                        if len(alias_norm) >= 4:
                            terms.add(alias_norm)
                if "haircut" in terms:
                    terms.add("hair cut")
                return terms

            def _aggregate_service_matches(texts: list[str]) -> dict | None:
                records = _skb_ref.get_all(kb_name)
                if not records:
                    return None
                haystack = _normalize_entity_text(" ".join(t for t in texts if t))
                if not haystack:
                    return None
                matches: list[dict] = []
                seen: set[str] = set()
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    service_name = str(record.get("service_name") or record.get("Service Name") or "").strip()
                    if not service_name:
                        continue
                    for term in sorted(_service_terms(record), key=len, reverse=True):
                        if re.search(r"(?:^|\s)" + re.escape(term) + r"(?:\s|$)", haystack):
                            key = service_name.lower()
                            if key not in seen:
                                seen.add(key)
                                matches.append(record)
                            break
                if len(matches) < 2:
                    return None
                return {
                    "status": "aggregate",
                    "aggregate_type": "service_matches",
                    "kb_name": kb_name,
                    "count": len(matches),
                    "records": matches,
                    "speech_hints": {
                        "instruction": (
                            "Answer every matched service with its price_range and duration_mins. "
                            "Do not say a matched service is unavailable."
                        )
                    },
                }

            # FIX #3: Use different context windows for different KB types
            # Room codes: use multi-turn (STT may fragment them)
            # Services: use only current turn (prevent context bleeding)
            is_room_kb = "room" in kb_name.lower()
            recent_texts = _recent_user_texts(for_room_codes=is_room_kb)
            
            if "salon" in kb_name.lower() and any(_is_city_list_query(t) for t in [query] + recent_texts):
                aggregate = _aggregate_city_list()
                if aggregate:
                    return json.dumps(aggregate)
            if any(_is_rating_rank_query(t) for t in [query] + recent_texts):
                aggregate = _aggregate_rating_ranking([query] + recent_texts)
                if aggregate:
                    return json.dumps(aggregate)
            
            # FIX #3: For services, only use current query to prevent context bleeding
            if "service" in kb_name.lower():
                aggregate = _aggregate_service_matches([query])  # Only current query
                if aggregate:
                    return json.dumps(aggregate)

            # Prefer exact entities found in the caller's latest words. This
            # protects us when the LLM rewrites "patient transfer on wheelchair"
            # into a different but related service such as "wheelchair required".
            # FIX #3: For services, only check current turn
            search_texts = [query] if "service" in kb_name.lower() else recent_texts
            
            # FIX #2 & #4: Get current language for speech hints
            userdata = getattr(context.session, "userdata", {})
            current_lang = userdata.get("preferred_language", "en")
            is_room_kb = "room" in kb_name.lower()
            
            for user_text in search_texts:
                result = _skb_ref.lookup_mentioned_entity(kb_name, user_text)
                if result:
                    _update_runtime_from_kb_match(context.session, kb_name, result)
                    return json.dumps({
                        "status": "matched",
                        "record": result,
                        "speech_hints": _speech_hints_for_record(result, language=current_lang, require_confirmation=is_room_kb),
                    })

            detailed = _skb_ref.lookup_detailed(kb_name, query)
            result = detailed.get("record") if isinstance(detailed, dict) else None
            if result:
                _update_runtime_from_kb_match(context.session, kb_name, result)
                return json.dumps({
                    "status": "matched",
                    "record": result,
                    "confidence": detailed.get("confidence"),
                    "match_type": detailed.get("match_type"),
                    "speech_hints": _speech_hints_for_record(result, language=current_lang, require_confirmation=is_room_kb),
                })
            if isinstance(detailed, dict) and detailed.get("ambiguous"):
                return json.dumps({
                    "status": "ambiguous",
                    "query": query,
                    "kb_name": kb_name,
                    "candidates": detailed.get("candidates", []),
                })
            return json.dumps({"status": "not_found", "query": query, "kb_name": kb_name})

        lookup_structured_kb.__name__ = "lookup_structured_kb"
        tools.append(function_tool(
            name="lookup_structured_kb",
            description=raw_schema_skb["description"],
            raw_schema=raw_schema_skb,
        )(lookup_structured_kb))
        logger.info(f"[STRUCTURED-KB] Added generic lookup tool — KBs: {kb_summary}")

    webhook_tool_names: list[str] = []
    tools_config_for_rules = config.get("tools")
    if isinstance(tools_config_for_rules, dict):
        for wh in tools_config_for_rules.get("webhooks", []) or []:
            if wh.get("name") and wh.get("url"):
                webhook_tool_names.append(str(wh.get("name")))

    try:
        from prompt_builder import build_prompt
        system_prompt = build_prompt(config, channel="web")
    except ImportError:
        system_prompt = config.get("system_prompt", "You are a helpful voice AI assistant.")

    if has_kb:
        system_prompt += ("\n\nYou have access to a `search_knowledge_base` tool. "
                          "Call it with the user's question to retrieve relevant answers.")
    system_prompt += ("\n\nWhen your task is complete and you have said goodbye, "
                      "immediately call the end_call tool. Do not wait for the user to hang up. "
                      "Never write function call syntax as text — always invoke tools through the tool-calling mechanism."
                      "\n\nPHONE NUMBER RULES (critical):"
                      "\n- When confirming a phone number, NEVER pronounce digit pairs as full numbers. Do not say तिहत्तर for 73, सत्ताईस for 27, or पचासी for 85."
                      "\n- Speak every digit separately. You may group two digits with a pause, but each digit must remain separate."
                      "\n- Correct format for 9953220487: 'नौ नौ, पाँच तीन, दो दो, शून्य चार, आठ सात — सही है?'"
                      "\n- Do NOT use '...' or dashes between digits — just natural speech rhythm with commas."
                      "\n- Always end the readback with a confirmation question: 'सही है?' or 'ठीक है?'"
                      "\n- If a system message gives you an exact phone readback phrase, say that phrase exactly and do not rewrite it."
                      "\n- While the customer is still giving partial digits, do not speak. Wait until the full 10-digit number is available."
                      "\n- After the user confirms, move to the next step immediately.")
    system_prompt += ("\n\nLANGUAGE LOCK RULE:"
                      "\n- CRITICAL: Detect the user's language preference from their FIRST message and LOCK to that language for the ENTIRE conversation."
                      "\n- If user's first message is in English → Reply in PURE ENGLISH for the entire call (no Hindi/Hinglish mixing)."
                      "\n- If user's first message is in Hindi/Hinglish → Reply in HINGLISH (natural Hindi-English mix) for the entire call."
                      "\n- Once locked, DO NOT switch languages unless user EXPLICITLY requests: 'speak in English only', 'reply in Hindi', etc."
                      "\n- Keep one consistent voice identity and accent for the entire call. Do not sound like a different agent when the language changes."
                      "\n- For Hinglish mode: Use simple Hindi/Hinglish sentence structure with common English domain words like salon, appointment, service, booking, haircut, etc."
                      "\n- For English mode: Use pure English with Indian customer-support accent. No Hindi words, no Devanagari script."
                      "\n- Maintain the same warm Indian customer-support accent and persona in all languages. Do not switch into American/British English or overly formal textbook Hindi."
                      "\n- If user speaks in a different language than their initial preference, still reply in their LOCKED language (don't auto-switch)."
                      "\n- For Hindi/Hinglish replies, write Hindi words in Devanagari script, not romanized Hindi. Keep domain terms, names, IDs, and service names in English where natural."
                      "\n- Avoid roman Hindi spellings like 'aap', 'kya', 'hain', 'chahiye', 'batayenge'. Write 'आप', 'क्या', 'हैं', 'चाहिए', 'बताएंगे'."
                      "\n- Never assume the caller's gender. Use respectful gender-neutral Hindi/Hinglish. Avoid 'चाहती हैं', 'चाहते हैं', 'करोगी', 'करोगे', 'करेंगी', and 'करेंगे'. Prefer 'कौन सी service चाहिए?', 'appointment book करनी है?', 'Confirm कर दूँ?', or 'किस salon का number चाहिए?'.")

    if structured_kb is not None and structured_kb.has_structured_kb():
        system_prompt += (
            "\n\nSTRUCTURED KB RESOLUTION RULES:"
            "\n- For room numbers, service names, product codes, IDs, or any exact entity, always use lookup_structured_kb before deciding."
            "\n- Structured KB lookups must be silent: do not say 'one moment', 'checking', 'देख रही हूँ', or any filler before or between lookup_structured_kb calls."
            "\n- After lookup_structured_kb returns a record, immediately continue with the next useful question, final confirmation, or ticket submission."
            "\n- First call lookup_structured_kb with the user's exact words."
            "\n- If lookup_structured_kb returns no match and the user spoke in Hindi, Hinglish, or another non-English language, retry once with the concise English meaning of the same phrase."
            "\n- Example: if 'AC काम नहीं कर रहा है' returns no match, retry with 'AC not working'."
            "\n- If lookup_structured_kb returns a JSON object, treat it as the source of truth and continue the workflow immediately."
            "\n- If lookup_structured_kb returns status='aggregate', answer from that aggregate directly. Do not ask the user for the same category again."
            "\n- If the user asks which cities, branches, locations, or areas are available, call lookup_structured_kb with kb_name='salons' and query='available cities', then list the returned city names."
            "\n- If lookup_structured_kb returns aggregate_type='service_matches', answer every record returned with its price_range and duration_mins. Do not say a returned service is unavailable."
            "\n- If lookup_structured_kb returns aggregate_type='rating_ranking', answer from those records only and mention the top rating. Never say rating is unavailable when returned records contain a rating."
            "\n- If the user asks for any field that exists in the structured DB, such as rating, phone, address, hours, status, services, duration, or price, answer from lookup_structured_kb. Do not claim you do not have it after a record or aggregate is returned."
            "\n- For spoken prices, do not say 'Rs', 'INR', or 'rupees'. Say the numbers naturally, for example 'price 150 से 400' or 'कीमत 150 से 400 है'."
            "\n- If the caller gives multiple entities in one stretch, such as room number plus service/problem, resolve each one before asking another question."
            "\n- Example: if the latest user speech contains both 'S1207' and 'AC खराब', look up the room, then look up the service/problem from the same user speech; do not ask 'what service?' again."
            "\n- Do not ask the user to repeat or confirm an entity after lookup_structured_kb returns a record."
            "\n- Never invent or transform a room code yourself. Accept a room only from lookup_structured_kb matched record values."
            "\n- If the caller corrects a room and lookup_structured_kb does not return a room record, say you could not find that room and ask for it again once."
            "\n- Never say an entity was not found if lookup_structured_kb returned a record."
            "\n- Ask for the entity again only after both the exact lookup and same-meaning English retry return no match."
            "\n- If the repeated entity still does not match, stop looping and offer human help or an alternate support path."
            "\n- For caller-facing confirmation, use the caller's own problem words or a short natural phrase, not the backend/internal service_name."
            "\n- For spoken output, use speech_hints when present. Keep record values unchanged for APIs and ticket submission."
            "\n- Preserve comma-separated speech_hints exactly in patient-facing speech; each comma is a short pause."
            "\n- Always say room numbers one character at a time in patient-facing speech, from the first confirmation onward."
            "\n- Never say compact room codes like 'S1207' or 'HDU004' out loud. Say 'S, one, two, zero, seven' and 'H, D, U, zero, zero, four'."
            "\n- If the user asks to repeat, clarify, or say the room number one by one, repeat only the one-by-one form."
            "\n- When saying alphanumeric codes without speech_hints, spell letters and digits separately: S1207 as 'S, one, two, zero, seven', HDU004 as 'H, D, U, zero, zero, four'."
            "\n- Never pronounce code digits as times, dates, or large numbers. Do not say twelve, thirteen, twenty, or O/oh for code digits; say each digit as one separate word. In Hindi, say 0 as शून्य."
        )

    if webhook_tool_names:
        names_text = ", ".join(webhook_tool_names)
        system_prompt += (
            "\n\nWEBHOOK SUBMISSION RULES (critical):"
            f"\n- Available webhook submit tool(s): {names_text}."
            "\n- After the caller confirms the final room/service/request, you MUST call the appropriate webhook submit tool before saying the request is submitted."
            "\n- If all required room/service details are known and the caller says yes, ok, okay, fine, go ahead, thanks, bye, हाँ, हां, ठीक है, or similar, treat it as approval to submit."
            "\n- A goodbye/thanks near final confirmation is not a cancellation. Submit first, then close politely."
            "\n- Never say the request is cancelled/rejected unless the caller explicitly says cancel, reject, do not submit, no, नहीं, or गलत after the final confirmation."
            "\n- Never say 'request submit ho gayi', 'submitted', 'done', or goodbye until the webhook tool returns a success response."
            "\n- Never call end_call before the webhook submit tool has returned success."
            "\n- If the webhook tool fails, apologize briefly and do not say the request was submitted."
        )
    else:
        system_prompt += (
            "\n\nNO SUBMISSION WEBHOOK RULES (critical):"
            "\n- There is no live submit/booking webhook available for this agent."
            "\n- Do NOT say booking confirmed, appointment confirmed, request submitted, done, or successfully booked."
            "\n- After collecting details and user confirmation, say only that the appointment request is prepared and the salon team will confirm availability."
            "\n- If the user expects a booking, be transparent: 'मैंने request तैयार कर दी है; salon team availability confirm करेगी.'"
        )

    _has_dtmf = any(getattr(t, "__name__", "") == "collect_phone_dtmf" or getattr(t, "name", "") == "collect_phone_dtmf" for t in tools)
    if _has_dtmf:
        _stt_lang = config.get("stt_language", "en") or "en"
        if _stt_lang in ("hi", "multi"):
            system_prompt += ("\n\nजब customer का phone number चाहिए हो, बोलो: "
                              "'अपना 10 digit phone number keypad से enter करें, और # दबाएं।' "
                              "फिर तुरंत collect_phone_dtmf tool call करो।")
        else:
            system_prompt += ("\n\nWhen you need the customer's phone number, say: "
                              "'Please enter your 10-digit phone number on the keypad and press #.' "
                              "Then immediately call the collect_phone_dtmf tool.")

    logger.info(f"[Agent] Creating agent '{config.get('name', '?')}' with {len(tools)} tools, system_prompt ({len(system_prompt)} chars): '{system_prompt[:80]}...'")

    class ConfiguredAssistant(Agent):
        def __init__(self) -> None:
            super().__init__(instructions=system_prompt, tools=tools)
            self._capturing_number = False
            self._number_captured = False
            # Only enable phone number capture for agents that explicitly opt in.
            # Agents like EMR Ticket Bot that collect room numbers / ticket IDs
            # must NOT have this enabled — it would swallow their short inputs.
            self._phone_capture_enabled: bool = bool(config.get("track_phone_collection", False))
            _cfg_lang = config.get("stt_language") or "en"
            _cfg_model = config.get("stt_model") or ""
            if "whisper" in _cfg_model.lower():
                _cfg_model = "nova-3"
            self._original_language = _cfg_lang
            self._original_model = _cfg_model or "nova-3"
            # Digit accumulator — collects fragments across turns when user
            # speaks number in chunks ("Double 9... 53... double 2... 0487").
            self._digit_acc: str = ""
            self._digit_acc_ts: float = 0.0
            self._base_instructions = system_prompt
            self._language_override: str = ""  # Stores language instruction override

        async def on_user_turn_completed(self, turn_ctx, new_message):
            try:
                content = new_message.content
                if not content:
                    return
                text = "".join(c for c in content if isinstance(c, str))
                if not text.strip():
                    return

                if _is_recording_notice(text):
                    try:
                        if hasattr(new_message, "content") and isinstance(new_message.content, list):
                            new_message.content = []
                        elif hasattr(new_message, "content"):
                            new_message.content = ""
                    except Exception:
                        pass
                    logger.info(f"[Agent] Suppressed recording notice turn: {text[:60]!r}")
                    return

                if not self._capturing_number:
                    _update_language_from_current_speech(self.session, text)
                    return

                if not self._phone_capture_enabled:
                    _update_language_from_current_speech(self.session, text)
                    return

                # Check INFO_REQUEST on ORIGINAL text BEFORE normalization
                # so "pricing बता दो" doesn't get mangled to "pricing बता 2"
                original_text_lower = text.lower().strip()
                # Language preference requests should NOT exit number capture
                LANGUAGE_REQUESTS = [
                    "english only", "hindi only", "speak in english", "speak in hindi",
                    "talk in english", "talk in hindi", "reply in english", "reply in hindi",
                    "english में", "hindi में", "अंग्रेजी में", "हिंदी में",
                    "can you speak", "please speak", "i want english", "i want hindi",
                ]
                
                # Check if this is just a language preference (keep in capture mode)
                is_language_request = any(req in original_text_lower for req in LANGUAGE_REQUESTS)
                
                INFO_REQUEST_TRIGGERS = [
                    "बताओ", "बताना", "बता दो", "बता दीजिए", "दीजिए", "दे दो",
                    "branch", "salon", "shop", "store", "दुकान", "सेलून",
                    "1 by 1", "one by one", "एक एक", "slowly", "धीरे",
                    "सही से", "ठीक से", "फिर से", "again", "repeat",
                    "pricing", "price", "kitna", "कितना", "बताइए",
                    "membership", "details", "information",  # Added common context words
                ]
                # Also exit if user is clearly having a normal conversation (no digits at all
                # and sentence is longer than 4 words — not a phone number fragment)
                word_count = len(original_text_lower.split())
                has_no_digits = not any(c.isdigit() for c in original_text_lower)
                is_long_sentence = word_count >= 5
                # Don't exit if this is just a language preference request
                is_info_request_pre = (
                    has_no_digits
                    and not is_language_request  # NEW: Keep capturing if language request
                    and (any(t in original_text_lower for t in INFO_REQUEST_TRIGGERS) or is_long_sentence)
                )
                if is_info_request_pre:
                    self._capturing_number = False
                    self._number_captured = False
                    self._digit_acc = ""
                    self._digit_acc_ts = 0.0
                    logger.info(f"[STT-Switch] Info request (pre-norm) → exiting capture mode: {text[:60]!r}")
                    _update_language_from_current_speech(self.session, text)
                    await switch_stt_for_number_capture(self.session, entering=False,
                        original_language=self._original_language, original_model=self._original_model)
                    return

                # BUG FIX #4: Ensure phone number normalization is always applied
                # Normalize FIRST — expand double/triple, fix time-format artifacts.
                try:
                    from ivr_bridge import normalize_stt_phone_text
                    text = normalize_stt_phone_text(text)
                    logger.debug(f"[PhoneNormalize] Applied normalization: {original_text_lower[:40]} → {text[:40]}")
                except Exception as e:
                    logger.warning(f"[PhoneNormalize] Normalization failed: {e} - using raw text")
                    # Fallback: basic double/triple expansion if import fails
                    text = re.sub(r'\b(double|dbl)\s+(\d)', lambda m: m.group(2) * 2, text, flags=re.IGNORECASE)
                    text = re.sub(r'\b(triple|treble)\s+(\d)', lambda m: m.group(2) * 3, text, flags=re.IGNORECASE)

                digit_str = "".join(c for c in text if c.isdigit())
                digit_count = len(digit_str)
                
                # Use accumulation buffer for incremental number building
                accumulated_phone = _accumulate_phone_digits(self.session, text)
                if len(accumulated_phone) >= 10:
                    # We have a complete phone number from accumulated digits
                    digit_str = accumulated_phone
                    digit_count = len(digit_str)
                    logger.info(f"[PhoneAccumulator] Using accumulated phone: {digit_str}")

                text_lower = text.lower().strip()
                REJECTION_TRIGGERS = ["नहीं", "नही", "गलत", "wrong", "nahi", "galat", "सही नहीं"]
                is_rejection = any(t in text_lower for t in REJECTION_TRIGGERS)
                CONFIRMATION_TRIGGERS = [
                    "हाँ", "हां", "सही है", "सही", "correct", "yes", "ठीक है", "ठीक",
                    "right", "ok", "okay", "बिल्कुल", "जी हाँ", "जी हां", "जी",
                    "bilkul", "theek", "haan",
                ]
                if is_rejection:
                    self._number_captured = False
                    self._digit_acc = ""
                    self._digit_acc_ts = 0.0
                    self.session.userdata.pop("required_phone_readback", None)
                    self.session.userdata.pop("captured_phone_number", None)
                    self.session.userdata.pop("last_confirmed_phone_number", None)
                    _set_runtime_field(self.session, "customer_phone", None)
                    logger.info("[STT-Switch] Number rejected → clearing accumulator, staying in capture mode")
                    if digit_count == 0:
                        try:
                            if hasattr(new_message, "content") and isinstance(new_message.content, list):
                                new_message.content = []
                            elif hasattr(new_message, "content"):
                                new_message.content = ""
                        except Exception:
                            pass
                        return

                is_confirmation = (
                    self._number_captured
                    and any(t in text_lower for t in CONFIRMATION_TRIGGERS)
                    and not is_rejection
                )
                if is_confirmation:
                    self._capturing_number = False
                    self._number_captured = False
                    self._digit_acc = ""
                    self._digit_acc_ts = 0.0
                    # Clear ALL phone capture state to prevent readback loop
                    self.session.userdata.pop("required_phone_readback", None)
                    self.session.userdata.pop("captured_phone_number", None)
                    self.session.userdata.pop("suppress_next_assistant_audio", None)
                    # Set flag to indicate confirmation is complete
                    self.session.userdata["phone_confirmation_complete"] = True
                    captured_phone = self.session.userdata.get("last_confirmed_phone_number")
                    if captured_phone:
                        _set_runtime_field(self.session, "customer_phone", captured_phone)
                    _update_language_from_current_speech(self.session, text)
                    phone_confirmed_text = "PHONE_CONFIRMED. Continue with the next booking step."
                    try:
                        if hasattr(new_message, "content") and isinstance(new_message.content, list):
                            new_message.content = [phone_confirmed_text]
                        elif hasattr(new_message, "content"):
                            new_message.content = phone_confirmed_text
                    except Exception:
                        pass
                    logger.info(f"[STT-Switch] Number confirmed ✓ → restoring STT to '{self._original_language}'")
                    await switch_stt_for_number_capture(self.session, entering=False,
                        original_language=self._original_language, original_model=self._original_model)
                    return

                # Post-normalization info request check (for cases with digits mixed in)
                INFO_REQUEST_TRIGGERS_POST = [
                    "branch", "salon", "shop", "store",
                    "1 by 1", "one by one", "slowly", "again", "repeat",
                ]
                is_info_request = (
                    digit_count == 0
                    and any(t in text_lower for t in INFO_REQUEST_TRIGGERS_POST)
                )
                if is_info_request:
                    self._capturing_number = False
                    self._number_captured = False
                    self._digit_acc = ""
                    self._digit_acc_ts = 0.0
                    logger.info(f"[STT-Switch] Info request (post-norm) → exiting capture mode: {text[:60]!r}")
                    _update_language_from_current_speech(self.session, text)
                    await switch_stt_for_number_capture(self.session, entering=False,
                        original_language=self._original_language, original_model=self._original_model)
                    return

                if digit_count >= 10:
                    # Full number in one chunk — accept directly.
                    self._digit_acc = ""
                    self._digit_acc_ts = 0.0
                    self._number_captured = True
                    # Rewrite the message content to clean digits so LLM sees "9953220487"
                    clean = digit_str[:10]
                    phone_language = self.session.userdata.get("preferred_language") or self._original_language
                    readback = _phone_readback_text(clean, phone_language)
                    try:
                        if hasattr(new_message, "content") and isinstance(new_message.content, list):
                            new_message.content = [
                                "PHONE_CAPTURED. Say this exact phone readback and nothing else: "
                                f"{readback}"
                            ]
                        elif hasattr(new_message, "content"):
                            new_message.content = (
                                "PHONE_CAPTURED. Say this exact phone readback and nothing else: "
                                f"{readback}"
                            )
                    except Exception:
                        pass
                    self.session.userdata["captured_phone_number"] = clean
                    self.session.userdata["last_confirmed_phone_number"] = clean
                    self.session.userdata["required_phone_readback"] = readback
                    logger.info(f"[STT-Switch] 10-digit number received ({digit_count}d) → {clean!r}")
                elif 1 <= digit_count < 10:
                    # Fragmented — accumulate across turns.
                    import time as _time
                    _now = _time.monotonic()
                    if _now - self._digit_acc_ts > 8.0:
                        self._digit_acc = ""  # reset if > 8s gap (was 5s — too aggressive)
                    self._digit_acc += digit_str
                    self._digit_acc_ts = _now
                    acc_len = len(self._digit_acc)
                    # Safety: if accumulator exceeds 12 digits, it's garbage — reset
                    if acc_len > 12:
                        self._digit_acc = digit_str  # start fresh with current chunk
                        acc_len = len(self._digit_acc)
                        logger.info(f"[STT-Switch] Accumulator overflow — reset to current chunk: {self._digit_acc!r}")
                    logger.info(f"[STT-Switch] Partial number (chunk={digit_count}d, acc={self._digit_acc!r} {acc_len}d) → waiting for more")

                    if acc_len >= 10:
                        # Assembled enough digits — treat as complete.
                        clean = self._digit_acc[:10]
                        self._digit_acc = ""
                        self._digit_acc_ts = 0.0
                        self._number_captured = True
                        phone_language = self.session.userdata.get("preferred_language") or self._original_language
                        readback = _phone_readback_text(clean, phone_language)
                        # Rewrite message so LLM sees clean 10-digit number.
                        try:
                            if hasattr(new_message, "content") and isinstance(new_message.content, list):
                                new_message.content = [
                                    "PHONE_CAPTURED. Say this exact phone readback and nothing else: "
                                    f"{readback}"
                                ]
                            elif hasattr(new_message, "content"):
                                new_message.content = (
                                    "PHONE_CAPTURED. Say this exact phone readback and nothing else: "
                                    f"{readback}"
                                )
                        except Exception:
                            pass
                        self.session.userdata["captured_phone_number"] = clean
                        self.session.userdata["last_confirmed_phone_number"] = clean
                        self.session.userdata["required_phone_readback"] = readback
                        logger.info(f"[STT-Switch] Number assembled from fragments → {clean!r}")
                    else:
                        # Not enough yet — suppress this turn so agent doesn't respond
                        # to a partial number mid-collection.
                        self.session.userdata["suppress_next_assistant_audio"] = True
                        try:
                            if hasattr(new_message, "content") and isinstance(new_message.content, list):
                                new_message.content = []
                            elif hasattr(new_message, "content"):
                                new_message.content = ""
                        except Exception:
                            pass
                        return

            except Exception as e:
                logger.warning(f"[Agent] on_user_turn_completed error: {e}")

        async def tts_node(self, text, model_settings):
            _end_call_leaked = False
            async def _filtered(src):
                nonlocal _end_call_leaked
                # Check if phone confirmation is complete - skip any pending readbacks
                phone_confirmed = getattr(self.session, "userdata", {}).get("phone_confirmation_complete", False)
                if phone_confirmed:
                    # Clear the flag after using it once
                    self.session.userdata.pop("phone_confirmation_complete", None)
                    # Skip any forced readback and proceed with normal flow
                    async for chunk in src:
                        cleaned = _LEAKED_TOOL_RE.sub("", chunk)
                        if cleaned != chunk:
                            if "end_call" in chunk: _end_call_leaked = True
                            logger.warning(f"[Agent] Stripped leaked tool call: {chunk!r}")
                            cleaned = cleaned.strip()
                        preferred_language = getattr(self.session, "userdata", {}).get("preferred_language")
                        speech_lang = "hi" if (
                            any("\u0900" <= ch <= "\u097f" for ch in cleaned)
                            or preferred_language in ("hi", "hinglish")
                        ) else "en"
                        cleaned = _speakable_codes_in_text(cleaned, language=speech_lang)
                        cleaned = _normalize_voice_text(cleaned, language=speech_lang)
                        if cleaned: yield cleaned
                    return
                
                forced_phone_readback = getattr(self.session, "userdata", {}).get("required_phone_readback")
                suppress_audio = bool(getattr(self.session, "userdata", {}).pop("suppress_next_assistant_audio", False))
                if forced_phone_readback:
                    yielded = False
                    async for _chunk in src:
                        if not yielded:
                            yielded = True
                            yield str(forced_phone_readback)
                    return
                if suppress_audio:
                    async for _chunk in src:
                        pass
                    return
                async for chunk in src:
                    cleaned = _LEAKED_TOOL_RE.sub("", chunk)
                    if cleaned != chunk:
                        if "end_call" in chunk: _end_call_leaked = True
                        logger.warning(f"[Agent] Stripped leaked tool call: {chunk!r}")
                        cleaned = cleaned.strip()
                    preferred_language = getattr(self.session, "userdata", {}).get("preferred_language")
                    speech_lang = "hi" if (
                        any("\u0900" <= ch <= "\u097f" for ch in cleaned)
                        or preferred_language in ("hi", "hinglish")
                    ) else "en"
                    cleaned = _speakable_codes_in_text(cleaned, language=speech_lang)
                    cleaned = _normalize_voice_text(cleaned, language=speech_lang)
                    if cleaned: yield cleaned
            async for frame in super().tts_node(_filtered(text), model_settings):
                yield frame
            if _end_call_leaked:
                try:
                    room = getattr(self.session, "room", None)
                    await _drain_audio_and_disconnect(self.session, room, label="LeakedEndCall")
                except Exception as e:
                    logger.warning(f"[Agent] Auto-disconnect after leaked end_call failed: {e}")

    return ConfiguredAssistant()


async def run_call_analysis(transcript_text: str, duration_seconds: int, agent_name: str) -> dict | None:
    openai_api_key = os.getenv("OPENAI_API_KEY", "")
    if not openai_api_key or not transcript_text.strip():
        return None
    analysis_prompt = """Analyze this voice call transcript and return a JSON object with:
{"call_score":<0-100>,"talk_ratio":<0-100>,"outcome":"<string>","sentiment_trajectory":[{"time_pct":<0-100>,"sentiment":<20-100>,"label":"<optional>"}],"conversation_phases":[{"phase":"<name>","start_pct":<0-100>,"end_pct":<0-100>,"time_seconds":<int>}],"key_moments":[{"time_pct":<0-100>,"title":"<short>","description":"<1-2 sentences>","type":"positive|negative|neutral"}],"keywords":[{"phrase":"<keyword>","count":<int>,"impact":"HIGH|MEDIUM|NEUTRAL"}],"missing_keywords":"<optional>","summary":"<2-3 sentences>","strengths":["<strength>"],"improvements":["<improvement>"]}
Return ONLY valid JSON."""
    try:
        client = await get_http_client()
        resp = await client.post("https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {openai_api_key}", "Content-Type": "application/json"},
            json={"model": "gpt-4.1-mini", "messages": [
                {"role": "system", "content": analysis_prompt},
                {"role": "user", "content": f"Agent: {agent_name}\nDuration: {duration_seconds}s\n\nTranscript:\n{transcript_text}"}],
                "max_tokens": 2000, "temperature": 0.2})
        raw = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "")
        try: return json.loads(raw)
        except json.JSONDecodeError:
            cleaned = raw.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.split("\n", 1)[-1]
                if cleaned.endswith("```"): cleaned = cleaned[:-3].strip()
            return json.loads(cleaned)
    except Exception as e:
        logger.error(f"[Analytics] Call analysis failed: {e}")
        return None


def build_extraction_prompt(analytics: dict) -> str:
    prompt = str(analytics.get("extraction_prompt") or "").strip()
    if prompt: return prompt
    fields = [str(f).strip() for f in (analytics.get("extraction_fields") or []) if str(f).strip()]
    if not fields: return ""
    return ("Extract the requested fields from this call transcript and return ONLY valid JSON.\n"
            "Use null for unknown values.\n\nFields:\n" + "\n".join(f"- {f}" for f in fields))


async def run_post_call_analytics(config: dict, room_name: str, transcript: list, call_start: datetime, recording_file: str = None):
    analytics = config.get("analytics")
    call_end = datetime.now(timezone.utc)
    duration_seconds = int((call_end - call_start).total_seconds())
    
    # Capture end balances and calculate costs (old system)
    cost_data = None
    try:
        cost_tracker = pricing_config.get_call_tracker(room_name)
        if cost_tracker:
            await cost_tracker.capture_end_balances(duration_seconds)
            cost_data = cost_tracker.calculate_costs()
            pricing_config.end_call_tracking(room_name)
            logger.info(f"[CostTracking] Call {room_name} cost: ₹{cost_data.get('total_inr', 0)}")
        else:
            logger.warning(f"[CostTracking] No tracker found for call {room_name}")
    except Exception as e:
        logger.error(f"[CostTracking] Failed to calculate costs: {e}")
    
    # Calculate and save production pricing
    try:
        calculator = pricing_production.get_cost_calculator(room_name)
        if calculator:
            calculator.set_call_duration(duration_seconds)
            breakdown = calculator.calculate()
            pricing_production.save_cost_to_database(breakdown)
            pricing_production.end_cost_tracking(room_name)
            logger.info(f"[PricingProd] Call {room_name} final cost: ₹{breakdown.total_cost_inr} "
                       f"(STT: ₹{breakdown.stt_cost_inr}, LLM: ₹{breakdown.llm_cost_inr}, "
                       f"TTS: ₹{breakdown.tts_cost_inr}, Tel: ₹{breakdown.telephony_cost_inr})")
        else:
            logger.warning(f"[PricingProd] No calculator found for call {room_name}")
    except Exception as e:
        logger.error(f"[PricingProd] Failed to calculate production costs: {e}", exc_info=True)
    
    MIN_ANALYSIS_DURATION = 10
    skip_analysis = duration_seconds < MIN_ANALYSIS_DURATION
    transcript_text = "\n".join(f"{e.get('role','?')}: {e.get('text','')}" for e in transcript)
    summary = None
    extracted_data = None
    openai_api_key = os.getenv("OPENAI_API_KEY", "")

    if analytics and not skip_analysis:
        if analytics.get("summarization_enabled") and transcript_text.strip():
            try:
                client = await get_http_client()
                resp = await client.post("https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {openai_api_key}", "Content-Type": "application/json"},
                    json={"model": "gpt-4.1-mini", "messages": [
                        {"role": "system", "content": "Summarize this phone conversation. Include key points, outcomes, action items."},
                        {"role": "user", "content": f"Summarize:\n\n{transcript_text}"}],
                        "max_tokens": 500, "temperature": 0.3})
                summary = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "")
            except Exception as e:
                logger.error(f"[Analytics] Summarization failed: {e}")

        extraction_prompt = build_extraction_prompt(analytics)
        if analytics.get("extraction_enabled") and extraction_prompt and transcript_text.strip():
            try:
                client = await get_http_client()
                resp = await client.post("https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {openai_api_key}", "Content-Type": "application/json"},
                    json={"model": "gpt-4.1-mini", "messages": [
                        {"role": "system", "content": "Extract structured data. Return ONLY valid JSON."},
                        {"role": "user", "content": f"Prompt: {extraction_prompt}\n\nTranscript:\n{transcript_text}"}],
                        "max_tokens": 500, "temperature": 0.1})
                raw = resp.json().get("choices", [{}])[0].get("message", {}).get("content", "")
                try: extracted_data = json.loads(raw)
                except json.JSONDecodeError:
                    cleaned = raw.strip()
                    if cleaned.startswith("```"):
                        cleaned = cleaned.split("\n", 1)[-1]
                        if cleaned.endswith("```"): cleaned = cleaned[:-3].strip()
                    try: extracted_data = json.loads(cleaned)
                    except: extracted_data = {"raw_extraction": raw}
            except Exception as e:
                logger.error(f"[Analytics] Extraction failed: {e}")

    call_analysis = None
    if transcript_text.strip() and not skip_analysis:
        try:
            call_analysis = await run_call_analysis(transcript_text, duration_seconds, config.get("name", "Agent"))
            logger.info(f"[Analytics] Call analysis completed for room {room_name}")
        except Exception as e:
            logger.error(f"[Analytics] Call analysis error: {e}")
    elif skip_analysis:
        logger.info(f"[Analytics] Skipping — call too short ({duration_seconds}s)")

    call_record = {
        "room_name": room_name, "agent_id": config.get("id", ""), "agent_name": config.get("name", ""),
        "call_start": call_start.isoformat(), "call_end": call_end.isoformat(),
        "duration_seconds": duration_seconds, "transcript": transcript,
        "summary": summary or (call_analysis.get("summary") if call_analysis else None),
        "extracted_data": extracted_data, "recording_file": recording_file, "analysis": call_analysis,
    }
    call_id = str(uuid.uuid4())[:12]
    agent_id = config.get("id", "")
    try:
        database.save_call(call_id, agent_id, call_record, cost_data)
        logger.info(f"[Analytics] Call record {call_id} stored for room {room_name} with cost data")
    except Exception as e:
        logger.error(f"[Analytics] Failed to store call record: {e}")

    _wh_url = (analytics.get("webhook_url") or "").strip() if analytics else ""
    if _wh_url and (_wh_url.startswith("http://") or _wh_url.startswith("https://")):
        webhook_payload = {
            "event": "call_ended", "call_id": call_id, "room_name": room_name,
            "agent_id": agent_id, "agent_name": config.get("name", ""),
            "call_start": call_start.isoformat(), "call_end": call_end.isoformat(),
            "duration_seconds": duration_seconds, "transcript": transcript_text,
            "transcript_structured": transcript, "summary": summary,
            "extracted_data": extracted_data,
            "analytics_config": {"summarization_enabled": bool(analytics.get("summarization_enabled")),
                                  "extraction_enabled": bool(analytics.get("extraction_enabled")),
                                  "extraction_fields": analytics.get("extraction_fields") or []},
            "recording_file": recording_file,
            "recording_url": f"/recordings/{room_name}.wav" if recording_file else None,
        }
        try:
            client = await get_http_client()
            resp = await client.post(_wh_url, json=webhook_payload)
            logger.info(f"[Analytics] Webhook sent: status={resp.status_code}")
        except Exception as e:
            logger.error(f"[Analytics] Webhook failed: {e}")

    if not skip_analysis:
        try:
            all_flows = await asyncio.to_thread(database.list_journey_flows_by_trigger, "call_ended")
            if all_flows:
                _local_url = os.getenv("PUBLIC_URL", "http://localhost:5001").rstrip("/")
                _flow_secret = os.getenv("FLOW_WEBHOOK_SECRET", "")
                for flow in all_flows:
                    try:
                        client = await get_http_client()
                        await client.post(f"{_local_url}/internal/flow-trigger", json={
                            "flow_id": flow.get("id"), "user_id": flow.get("user_id", ""),
                            "run_mode": "live",
                            "contact": {"agent_id": config.get("id", ""), "room_name": room_name},
                            "event": {"type": "call_ended", "call_id": call_id,
                                      "agent_id": config.get("id", ""), "agent_name": config.get("name", ""),
                                      "duration_seconds": duration_seconds},
                            "secret": _flow_secret}, timeout=5.0)
                    except Exception as _fe:
                        logger.warning(f"[PostCall] Flow trigger failed: {_fe}")
        except Exception as e:
            logger.warning(f"[PostCall] Flow trigger failed: {e}")


@server.rtc_session(agent_name=os.getenv("AGENT_NAME", ""))
async def my_agent(ctx: agents.JobContext):
    room_name = ctx.room.name
    logger.info(f"[Session] Agent entered room: {room_name}")
    await ctx.connect()

    try:
        participant = await ctx.wait_for_participant()
    except RuntimeError as e:
        logger.info(f"[Session] Room disconnected before participant joined: {e}")
        return
    logger.info(f"[Session] Participant arrived: {participant.identity}, metadata={participant.metadata}")

    config = {}
    _agent_id_from_meta = None

    # Source 1: dispatch/job metadata (available immediately, no race condition)
    try:
        job_meta_raw = getattr(ctx.job, "metadata", None) or ""
        logger.info(f"[CALL-DEBUG] Job metadata raw: {job_meta_raw!r}")
        if job_meta_raw:
            jm = json.loads(job_meta_raw)
            _agent_id_from_meta = jm.get("agent_id") or _agent_id_from_meta
            logger.info(f"[CALL-DEBUG] agent_id from job metadata: {_agent_id_from_meta!r}")
    except Exception as e:
        logger.warning(f"[CALL-DEBUG] Failed to read job metadata: {e}")

    # Source 2: participant metadata (may arrive slightly after join event)
    logger.info(f"[CALL-DEBUG] Participant metadata raw: {participant.metadata!r}")
    for _attempt in range(8):  # up to 8 × 300ms = 2.4s
        raw_meta = participant.metadata
        if raw_meta:
            try:
                md = json.loads(raw_meta)
                agent_id = md.get("agent_id") or _agent_id_from_meta
                logger.info(f"[CALL-DEBUG] Attempt {_attempt+1}: parsed agent_id={agent_id!r} from participant metadata")
                if agent_id:
                    _agent_id_from_meta = agent_id
                    agent_config = database.get_agent_for_runtime(agent_id)
                    logger.info(f"[CALL-DEBUG] DB lookup agent_id={agent_id!r}: {'FOUND name=' + repr(agent_config.get('name')) if agent_config else 'NOT FOUND'}")
                    if agent_config:
                        campaign_contact_id = md.get("campaign_contact_id", "")
                        if campaign_contact_id:
                            contact = database.get_campaign_contact(campaign_contact_id)
                            vars_map = (contact or {}).get("variables") or {}
                            if vars_map:
                                agent_config = dict(agent_config)
                                agent_config["system_prompt"] = _apply_dynamic_vars(agent_config.get("system_prompt", ""), vars_map)
                                agent_config["welcome_message"] = _apply_dynamic_vars(agent_config.get("welcome_message", ""), vars_map)
                        config = agent_config
                        logger.info(
                            f"[CALL-DEBUG] ✓ Agent loaded: id={agent_id!r} "
                            f"name={agent_config.get('name')!r} "
                            f"(attempt {_attempt+1})"
                        )
                        break
                    else:
                        logger.warning(f"[CALL-DEBUG] agent_id={agent_id!r} NOT in DB (attempt {_attempt+1}) — retrying")
                else:
                    logger.warning(f"[CALL-DEBUG] No agent_id in metadata: {md} — stopping retry")
                    break
            except Exception as e:
                logger.error(f"[CALL-DEBUG] Metadata parse error (attempt {_attempt+1}): {e}")
        else:
            if _agent_id_from_meta:
                agent_config = database.get_agent_for_runtime(_agent_id_from_meta)
                logger.info(f"[CALL-DEBUG] Attempt {_attempt+1}: empty participant meta, job meta agent_id={_agent_id_from_meta!r}: {'FOUND' if agent_config else 'NOT FOUND'}")
                if agent_config:
                    config = agent_config
                    logger.info(f"[CALL-DEBUG] ✓ Agent loaded via job metadata: name={agent_config.get('name')!r}")
                    break
            else:
                logger.debug(f"[CALL-DEBUG] Attempt {_attempt+1}: metadata empty, no job meta agent_id — retrying")
        if _attempt < 7:
            await asyncio.sleep(0.3)

    if not config:
        if _agent_id_from_meta:
            logger.error(
                f"[CALL-DEBUG] ✗ FAILED to load agent {_agent_id_from_meta!r} after 8 attempts — "
                f"falling back to defaults. This call will use generic AI assistant."
            )
        else:
            logger.error(
                f"[CALL-DEBUG] ✗ No agent_id found in ANY metadata for room {room_name} — "
                f"falling back to defaults. Check that agent_id is passed in dispatch metadata."
            )

    use_deepgram_only = bool(config.get("use_deepgram_only", False))
    stt_provider = config.get("stt_provider", "deepgram")
    _raw_stt_model = config.get("stt_model") or ""
    if stt_provider == "deepgram":
        stt_model = _raw_stt_model if (_raw_stt_model and "whisper" not in _raw_stt_model.lower()) else "nova-3"
    else:
        stt_model = _raw_stt_model if _raw_stt_model else "whisper-1"
    stt_language = config.get("stt_language") or "en"
    llm_provider = config.get("llm_provider", "openai")
    llm_model = config.get("llm_model", os.getenv("OPENAI_MODEL", "gpt-4.1-mini"))
    llm_temperature = float(config.get("temperature") or 0.7)
    llm_max_tokens = int(config.get("max_tokens")) if config.get("max_tokens") else None
    tts_provider = config.get("tts_provider", "openai")
    tts_voice = config.get("tts_voice", "coral")
    if use_deepgram_only:
        stt_provider = "deepgram"
        stt_model = _raw_stt_model if (_raw_stt_model and "whisper" not in _raw_stt_model.lower()) else "nova-3"
        tts_provider = "deepgram"
        tts_voice = tts_voice if tts_voice.startswith("aura") else "aura-2-andromeda-en"
    elevenlabs_voice_id = config.get("elevenlabs_voice_id") or None
    elevenlabs_model = config.get("elevenlabs_model") or None
    tts_speed_value = float(config.get("tts_speed_value") or 1.0)
    elevenlabs_stability = float(config.get("elevenlabs_stability") or 0.5)
    elevenlabs_style = float(config.get("elevenlabs_style") or 0.2)
    welcome = (config.get("welcome_message") or "").strip()
    if welcome == "Greet the user and offer your assistance.":
        welcome = ""

    initial_voice_language = _initial_voice_language(config)
    _session_kwargs = dict(
        stt=make_stt(stt_provider, stt_model, stt_language),
        llm=make_llm(llm_provider, llm_model, temperature=llm_temperature, max_tokens=llm_max_tokens),
        tts=make_tts(tts_provider, tts_voice, elevenlabs_voice_id=elevenlabs_voice_id,
                     elevenlabs_model=elevenlabs_model, tts_speed_value=tts_speed_value,
                     elevenlabs_stability=elevenlabs_stability, elevenlabs_style=elevenlabs_style),
        vad=get_vad(),
        allow_interruptions=True,
        preemptive_generation=False,  # disabled — KB agents must wait for tool results before speaking
        min_endpointing_delay=0.5,    # was 1.5s — fire LLM 500ms after speech ends
        max_endpointing_delay=2.0,    # was 3.0s — don't wait more than 2s even for long pauses
        min_interruption_words=1,
        min_interruption_duration=0.3,
        false_interruption_timeout=1.0,  # was 1.5s
        userdata={
            "room": ctx.room,
            "agent_instance": None,
            "agent_id": config.get("id", ""),
            "preferred_language": initial_voice_language,
            "voice_language_mode": initial_voice_language,
            "runtime_state": ConversationState(
                flow=str((config.get("runtime") or {}).get("flow") or config.get("template") or "generic"),
                preferred_language=initial_voice_language,
                required_fields=_runtime_required_fields(config),
            ),
        },
    )
    session = AgentSession(**_session_kwargs)
    session_observer = SessionObserver(session, config, room_name)

    call_start = datetime.now(timezone.utc)
    transcript_log = []
    
    # Initialize cost tracking (both old and new systems)
    cost_tracker = pricing_config.start_call_tracking(room_name)
    cost_calculator = pricing_production.start_cost_tracking(room_name)
    
    try:
        await cost_tracker.capture_start_balances()
        logger.info(f"[CostTracking] Started tracking for call {room_name}")
        logger.info(f"[PricingProd] Started production cost calculator for call {room_name}")
    except Exception as e:
        logger.error(f"[CostTracking] Failed to capture start balances: {e}")

    RECORDINGS_DIR = "/tmp/recordings"
    os.makedirs(RECORDINGS_DIR, exist_ok=True)
    recording_path = os.path.join(RECORDINGS_DIR, f"{room_name}.wav")
    user_audio_chunks = bytearray()
    agent_audio_chunks = bytearray()
    recording_active = True
    sample_rate = 48000
    MAX_RECORDING_BYTES = 60 * 1024 * 1024

    @ctx.room.on("track_subscribed")
    def on_track_subscribed(track: rtc.Track, *args):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            participant_identity = args[1].identity if len(args) >= 2 else "unknown"
            logger.info(f"[Recording] Subscribed to user audio from {participant_identity}")
            audio_stream = rtc.AudioStream(track)
            asyncio.create_task(_record_audio(audio_stream, user_audio_chunks, "user"))

    @ctx.room.on("local_track_published")
    def on_local_track_published(publication, *args):
        track = publication.track
        if track and track.kind == rtc.TrackKind.KIND_AUDIO:
            audio_stream = rtc.AudioStream(track)
            asyncio.create_task(_record_audio(audio_stream, agent_audio_chunks, "agent"))

    @ctx.room.on("local_track_subscribed")
    def on_local_track_subscribed(track, *args):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            audio_stream = rtc.AudioStream(track)
            asyncio.create_task(_record_audio(audio_stream, agent_audio_chunks, "agent"))

    async def _record_audio(stream, target_buffer, label):
        nonlocal sample_rate
        frame_count = 0
        try:
            async for event in stream:
                if not recording_active: break
                frame = event.frame
                sample_rate = frame.sample_rate
                if len(target_buffer) < MAX_RECORDING_BYTES:
                    target_buffer.extend(bytes(frame.data))
                frame_count += 1
        except GeneratorExit:
            pass
        except Exception as e:
            if recording_active:
                logger.error(f"[Recording] {label} error: {type(e).__name__}: {e}")

    silence_state: dict = {
        "last_input": None,
        "engaged": False,
        "agent_speaking": False,
        "agent_thinking": False,  # True while LLM is processing (user spoke, agent hasn't replied yet)
        "reengage_count": 0,      # how many times we've re-engaged with no user response
        "last_reengage_at": 0.0,
    }
    silence_task_holder: dict = {"task": None}
    farewell_state: dict = {"task": None}

    import time as _time_mod
    def _mono_time() -> float:
        """Monotonic clock — safe to call from sync or async context."""
        return _time_mod.monotonic()

    def _recent_user_prefers_hindi_or_hinglish() -> bool:
        """Best-effort language choice for deterministic, code-owned prompts."""
        for turn in reversed(transcript_log[-8:]):
            if turn.get("role") != "user":
                continue
            text = str(turn.get("text") or "")
            if any("\u0900" <= ch <= "\u097f" for ch in text):
                return True
            lower = text.lower()
            if any(word in lower for word in (
                "nahi", "nahin", "haan", "ha", "kya", "mera", "meri",
                "mujhe", "room bata", "theek", "thik", "sahi", "chahiye",
            )):
                return True
            return False
        return False

    @session.on("user_input_transcribed")
    def on_user_input(ev):
        try:
            if ev.is_final and ev.transcript:
                text_for_flags = str(ev.transcript or "")
                current_language = session.userdata.get("preferred_language", "unknown")
                runtime_turn = analyze_turn(text_for_flags, current_language=current_language)
                
                # BUG FIX #3: Language lock enforcement at infrastructure level
                # Check if language lock is enabled (default: True to maintain consistent language)
                # Set to False in agent config to allow dynamic language switching
                language_lock_enabled = config.get("language_lock_enabled", True)
                
                # Detect explicit language switch requests
                explicit_switch = any(phrase in text_for_flags.lower() for phrase in [
                    "english only", "speak in english", "reply in english", "talk in english",
                    "hindi only", "speak in hindi", "reply in hindi", "talk in hindi",
                    "hinglish", "hindi english mix", "english mein bolo", "hindi mein bolo"
                ])
                
                # Initialize language on first turn if not set
                if current_language == "unknown" and runtime_turn.language in ("en", "hi", "hinglish"):
                    session.userdata["preferred_language"] = runtime_turn.language
                    session.userdata["voice_language_mode"] = runtime_turn.language
                    session.userdata["language_locked"] = True
                    logger.info(f"[LanguageLock] Initial language set: '{runtime_turn.language}' (locked={language_lock_enabled})")
                    current_language = runtime_turn.language
                
                # Only allow language changes on explicit request when lock is enabled
                if runtime_turn.language in ("en", "hi", "hinglish"):
                    prev_lang = session.userdata.get("preferred_language", "unknown")
                    
                    # Determine if we should update language
                    should_update = False
                    if explicit_switch:
                        # Always honor explicit language switch requests
                        should_update = True
                        session.userdata["language_locked"] = True
                        logger.info(f"[LanguageLock] Explicit switch: {prev_lang} → '{runtime_turn.language}'")
                    elif not language_lock_enabled:
                        # If lock disabled, adapt to user's language dynamically
                        should_update = True
                        if prev_lang != runtime_turn.language:
                            logger.info(f"[LanguageAdapt] Dynamic adaptation: {prev_lang} → '{runtime_turn.language}'")
                    elif not session.userdata.get("language_locked", False):
                        # Lock not yet established, allow natural detection
                        should_update = True
                        if prev_lang != runtime_turn.language:
                            logger.info(f"[LanguageAdapt] Pre-lock detection: {prev_lang} → '{runtime_turn.language}'")
                    else:
                        # Language is locked, ignore automatic switches
                        if prev_lang != runtime_turn.language:
                            logger.info(f"[LanguageLock] Ignoring auto-switch: keeping '{prev_lang}' (detected '{runtime_turn.language}')")
                        # Keep the locked language
                        runtime_turn.language = prev_lang
                    
                    if should_update:
                        session.userdata["preferred_language"] = runtime_turn.language
                        session.userdata["voice_language_mode"] = runtime_turn.language
                        
                        runtime_state = session.userdata.get("runtime_state")
                        if isinstance(runtime_state, ConversationState):
                            runtime_state.preferred_language = runtime_turn.language
                    
                    # Set language instruction prefix based on LOCKED language
                    active_lang = session.userdata.get("preferred_language", runtime_turn.language)
                    if active_lang == "en":
                        lang_prefix = "[RESPOND IN PURE ENGLISH ONLY - NO HINDI/DEVANAGARI/HINGLISH]"
                    elif active_lang == "hi":
                        lang_prefix = "[RESPOND IN PURE HINDI WITH DEVANAGARI SCRIPT - NO ENGLISH]"
                    elif active_lang == "hinglish":
                        lang_prefix = "[RESPOND IN HINGLISH - HINDI-ENGLISH MIX WITH DEVANAGARI]"
                    else:
                        lang_prefix = ""
                    
                    session.userdata["language_instruction_prefix"] = lang_prefix
                    logger.info(f"[LanguageLock] Active language: '{active_lang}' (locked={session.userdata.get('language_locked', False)})")
                session.userdata["last_runtime_turn"] = {
                    "normalized_text": runtime_turn.normalized_text,
                    "language": runtime_turn.language,
                    "intent": runtime_turn.intent,
                    "is_recording_notice": runtime_turn.is_recording_notice,
                }
                runtime_state = session.userdata.get("runtime_state")
                if isinstance(runtime_state, ConversationState):
                    _update_booking_fields_from_text(session, text_for_flags)
                    logger.info(
                        "[RuntimePolicy] turn intent=%s language=%s state=%s missing=%s normalized=%r",
                        runtime_turn.intent,
                        runtime_turn.language,
                        runtime_state.current_state,
                        runtime_state.missing_fields(),
                        runtime_turn.normalized_text[:120],
                    )
                    
                    # CRITICAL FIX: Handle room confirmation when user approves or rejects
                    if runtime_state.current_state == "CONFIRMING_ROOM":
                        from runtime_policy import confirm_room
                        if runtime_turn.intent == "approve":
                            confirm_room(runtime_state, confirmed=True)
                            logger.info("[RoomConfirmation] Room confirmed and moved to collected_fields")
                        elif runtime_turn.intent == "reject":
                            confirm_room(runtime_state, confirmed=False)
                            logger.info("[RoomConfirmation] Room rejected, asking again")

                transcript_log.append({"role": "user", "text": ev.transcript,
                                        "timestamp": datetime.now(timezone.utc).isoformat()})
                silence_state["last_input"] = _mono_time()
                session.userdata["last_user_input_at"] = silence_state["last_input"]
                silence_state["engaged"] = False
                silence_state["last_reengage_at"] = 0.0
                silence_state["agent_thinking"] = True  # LLM is now processing
                silence_state["thinking_since"] = _mono_time()
                silence_state["reengage_count"] = 0     # user responded — reset counter
                
                # BUG FIX #1: Enhanced farewell detection and mutual goodbye handling
                ft = farewell_state.get("task")
                if ft and not ft.done():
                    ft.cancel()
                    logger.info("[FarewellAuto] User spoke after farewell — cancelled auto end_call")
                
                # Check for mutual farewell (both agent and user said goodbye)
                agent_said_farewell = _last_assistant_is_farewell(transcript_log)
                user_said_farewell = runtime_turn.intent == "end_call"
                
                if user_said_farewell:
                    if agent_said_farewell:
                        # Mutual farewell detected - end call immediately
                        logger.info(f"[MutualFarewell] Both said goodbye - ending call: {ev.transcript[:80]!r}")
                        if not session.userdata.get("_teardown_started"):
                            asyncio.create_task(_drain_audio_and_disconnect(
                                session, ctx.room, label="MutualFarewell",
                                session_closed_event=session_closed,
                            ))
                    else:
                        # User said goodbye first - mark it and let agent respond
                        logger.info(f"[UserFarewell] User initiated goodbye: {ev.transcript[:80]!r}")
                        session.userdata["user_said_goodbye"] = True
                        session.userdata["user_goodbye_time"] = _mono_time()
                        # Don't disconnect yet - let agent say goodbye first
                _agent_ref = session.userdata.get("agent_instance")
                if (
                    _agent_ref is not None
                    and getattr(_agent_ref, "_capturing_number", False)
                    and getattr(_agent_ref, "_phone_capture_enabled", False)
                ):
                    try:
                        from ivr_bridge import normalize_stt_phone_text
                        _phone_text = normalize_stt_phone_text(text_for_flags)
                    except Exception:
                        _phone_text = text_for_flags
                    _digits = "".join(ch for ch in _phone_text if ch.isdigit())
                    
                    # CRITICAL FIX: Replace the transcript with normalized version
                    # so the LLM sees "9953220487" instead of "double 953 double 02:04 8 7"
                    if len(_digits) >= 8:  # Looks like a phone number
                        logger.info(f"[STT-Switch] Replacing transcript for LLM: '{text_for_flags}' → '{_phone_text}'")
                        # Update the transcript that will be sent to the LLM
                        ev.transcript = _phone_text
                        text_for_flags = _phone_text
                    
                    if 1 <= len(_digits) < 10:
                        session.userdata["suppress_next_assistant_audio"] = True
                    elif len(_digits) >= 10:
                        _clean = _digits[:10]
                        _phone_language = session.userdata.get("preferred_language") or getattr(_agent_ref, "_original_language", "hi")
                        session.userdata["captured_phone_number"] = _clean
                        session.userdata["last_confirmed_phone_number"] = _clean
                        session.userdata["required_phone_readback"] = _phone_readback_text(
                            _clean, _phone_language
                        )
                        logger.info(f"[STT-Switch] 10-digit number received (10d) → '{_clean}'")
        except Exception as e:
            logger.error(f"[Transcript] User input error: {e}")

    @session.on("conversation_item_added")
    def on_conversation_item(ev):
        try:
            item = ev.item
            role = getattr(item, "role", "unknown")
            if role in ("assistant", "system"):
                text = ""
                if hasattr(item, "text_content"):
                    text = item.text_content
                elif hasattr(item, "content"):
                    for c in item.content:
                        if hasattr(c, "text"): text += c.text
                if text:
                    transcript_log.append({"role": "agent", "text": text,
                                            "timestamp": datetime.now(timezone.utc).isoformat()})
                if role == "assistant":
                    silence_state["last_input"] = _mono_time()
                    silence_state["agent_thinking"] = False  # LLM done — assistant item received
                    tool_state = session.userdata.get("tool_activity")
                    if isinstance(tool_state, dict) and tool_state.get("last_completed_at"):
                        last_user_at = float(session.userdata.get("last_user_input_at") or 0.0)
                        last_tool_at = float(tool_state.get("last_completed_at") or 0.0)
                        if last_tool_at >= last_user_at:
                            tool_state["post_tool_response_at"] = silence_state["last_input"]
                    if text:
                        # Only trigger phone number capture for agents that explicitly
                        # have track_phone_collection=True. This prevents room numbers,
                        # ticket IDs, and other short numeric inputs from being swallowed
                        # by the 10-digit accumulator.
                        _should_capture = config.get("track_phone_collection", False)
                        NUMBER_REQUEST_TRIGGERS = [
                            "whatsapp नंबर बता", "whatsapp number bata", "व्हाट्सएप नंबर बता",
                            "नंबर बता", "number bata", "नंबर दे", "नंबर दीजिए",
                            "दस अंक", "10 अंक", "अंकों का नंबर",
                            "mobile number बता", "phone number बता",
                            "mobile number दीजिए", "phone number दीजिए",
                            "mobile number चाहिए", "phone number चाहिए",
                            "मोबाइल नंबर बता", "मोबाइल नंबर दीजिए", "मोबाइल नंबर चाहिए",
                            "अपना नंबर बता", "अपना number बता",
                            "नंबर बताइए", "number बताइए",
                        ]
                        text_lower_trigger = text.lower()
                        _agent_ref = session.userdata.get("agent_instance")
                        if (_should_capture
                                and _agent_ref is not None
                                and any(t in text_lower_trigger for t in NUMBER_REQUEST_TRIGGERS)
                                and not _agent_ref._capturing_number):
                            _agent_ref._capturing_number = True
                            _agent_ref._number_captured = False
                            _agent_ref._digit_acc = ""
                            _agent_ref._digit_acc_ts = 0.0
                            logger.info(f"[STT-Switch] Number request detected: '{text[:60]}' → switching to nova-3/hi")
                            asyncio.create_task(switch_stt_for_number_capture(
                                session, entering=True,
                                original_language=_agent_ref._original_language,
                                original_model=_agent_ref._original_model))

                    # BUG FIX #1 & #5: Enhanced farewell handling with mutual goodbye detection
                    if text and _is_hard_farewell(text):
                        prev = farewell_state.get("task")
                        if prev and not prev.done(): prev.cancel()
                        
                        # Check if user already said goodbye
                        user_said_goodbye = session.userdata.get("user_said_goodbye", False)
                        user_goodbye_time = session.userdata.get("user_goodbye_time", 0.0)
                        time_since_user_goodbye = _mono_time() - user_goodbye_time if user_goodbye_time > 0 else 999
                        
                        if user_said_goodbye and time_since_user_goodbye < 30.0:
                            # Mutual farewell - both said goodbye within 30 seconds
                            logger.info(f"[MutualFarewell] Agent responded to user goodbye: {text[:80]!r} — ending call")
                            
                            async def _mutual_farewell_cleanup():
                                # Give agent time to finish speaking (2 seconds)
                                await asyncio.sleep(2.0)
                                await _drain_audio_and_disconnect(session, ctx.room, label="MutualFarewell",
                                                                  session_closed_event=session_closed)
                                t = silence_task_holder.get("task")
                                if t and not t.done(): t.cancel()
                                session_closed.set()
                            
                            farewell_state["task"] = asyncio.create_task(_mutual_farewell_cleanup())
                        else:
                            # Agent said goodbye first - wait for user response or timeout
                            logger.info(f"[FarewellAuto] Agent farewell detected: {text[:80]!r} — waiting for user response")
                            session.userdata["agent_said_goodbye"] = True
                            session.userdata["agent_goodbye_time"] = _mono_time()
                            
                            async def _farewell_timeout():
                                # Wait 8 seconds for user to respond
                                await asyncio.sleep(8.0)
                                # Check if user responded with goodbye
                                if not session.userdata.get("user_said_goodbye", False):
                                    logger.info("[FarewellAuto] No user response after agent goodbye — ending call")
                                    await _drain_audio_and_disconnect(session, ctx.room, label="FarewellTimeout",
                                                                      session_closed_event=session_closed)
                                    t = silence_task_holder.get("task")
                                    if t and not t.done(): t.cancel()
                                    session_closed.set()
                            
                            farewell_state["task"] = asyncio.create_task(_farewell_timeout())
                    
                    # BUG FIX #5: Post-confirmation state transition
                    # Detect confirmation completion and provide clear next steps
                    if text:
                        confirmation_complete = session.userdata.get("phone_confirmation_complete", False)
                        if confirmation_complete:
                            # Clear the flag and ensure smooth transition
                            session.userdata.pop("phone_confirmation_complete", None)
                            logger.info("[PostConfirmation] Phone confirmation complete — continuing flow")
                            # Reset silence timer to give agent time to continue
                            silence_state["last_input"] = _mono_time()
                            silence_state["engaged"] = False
        except Exception as e:
            logger.error(f"[Transcript] Conversation item error: {e}")

    session_closed = asyncio.Event()
    # Store in userdata so end_call tool can unblock the entrypoint wait()
    session.userdata["session_closed_event"] = session_closed

    @session.on("close")
    def on_session_close(ev):
        session_closed.set()
        t = silence_task_holder.get("task")
        if t and not t.done(): t.cancel()
        ft = farewell_state.get("task")
        if ft and not ft.done(): ft.cancel()

    @session.on("agent_started_speaking")
    def on_agent_started_speaking(ev=None):
        silence_state["agent_speaking"] = True
        silence_state["agent_thinking"] = False  # LLM done, now speaking
        # Reset silence timer when agent starts speaking — user is listening.
        silence_state["last_input"] = _mono_time()

    @session.on("agent_stopped_speaking")
    def on_agent_stopped_speaking(ev=None):
        silence_state["agent_speaking"] = False
        silence_state["agent_thinking"] = False
        silence_state["engaged"] = False
        # Reset silence timer when agent FINISHES speaking — give user full
        # silence_engage_secs to respond before re-engaging.
        silence_state["last_input"] = _mono_time()

    _agent_id = config.get("id", "")
    _has_kb = False
    _kb_url_set = bool(os.getenv("KB_DATABASE_URL"))
    logger.info(f"[KB] Check: agent_id='{_agent_id}', KB_DATABASE_URL set={_kb_url_set}")
    if _kb_url_set and _agent_id:
        try:
            _has_kb = await asyncio.wait_for(
                asyncio.to_thread(knowledge_base.has_documents, _agent_id), timeout=5.0)
            logger.info(f"[KB] has_documents({_agent_id}) = {_has_kb}")
        except asyncio.TimeoutError:
            logger.warning(f"[KB] has_documents timed out — KB disabled")
        except Exception as _kb_err:
            logger.warning(f"[KB] has_documents check failed: {_kb_err}")

    # ── Structured KB (JSON/CSV exact lookup) — isolated from RAG ────────────
    _structured_kb_session = None
    if _agent_id:
        try:
            from structured_kb import StructuredKBSession
            _structured_kb_session = await asyncio.to_thread(StructuredKBSession, _agent_id)
            if _structured_kb_session.has_structured_kb():
                logger.info(
                    f"[STRUCTURED-KB] Loaded for agent={_agent_id}: "
                    f"{_structured_kb_session.summary()}"
                )
            else:
                _structured_kb_session = None  # no structured KBs — don't add tools
        except Exception as _skb_err:
            logger.warning(f"[STRUCTURED-KB] Load failed: {_skb_err}")
            _structured_kb_session = None

    _agent_instance = make_agent(config, has_kb=_has_kb, structured_kb=_structured_kb_session)
    session.userdata["agent_instance"] = _agent_instance
    session.userdata["structured_kb"] = _structured_kb_session
    _runtime_state = session.userdata.get("runtime_state")
    if isinstance(_runtime_state, ConversationState) and not _runtime_state.required_fields:
        _runtime_state.required_fields = _infer_runtime_required_fields(config, _structured_kb_session)
        _runtime_state.advance()
        logger.info(
            "[RuntimeState] initialized flow=%s required=%s state=%s",
            _runtime_state.flow,
            _runtime_state.required_fields,
            _runtime_state.current_state,
        )
    from livekit.agents import RoomInputOptions
    await session.start(
        room=ctx.room, agent=_agent_instance,
        room_input_options=RoomInputOptions(audio_sample_rate=48000, audio_num_channels=1))

    if welcome:
        await session.say(welcome)
    else:
        await session.generate_reply(instructions=(
            "Begin the conversation now. Follow your system prompt's opening "
            "step exactly — say only what your instructions specify for the "
            "first turn, in the language your instructions specify."))

    silence_engage_secs = float(config.get("silence_engage_seconds") or 8.0)
    silence_hangup_secs = float(config.get("silence_hangup_seconds") or 30.0)

    async def _silence_monitor():
        try:
            while not session_closed.is_set():
                await asyncio.sleep(2.0)
                # Don't count silence while the agent is speaking or thinking.
                # Safety: if agent_thinking has been True for >30s, it's stuck — reset it.
                if silence_state.get("agent_speaking"):
                    continue
                if silence_state.get("agent_thinking"):
                    thinking_since = silence_state.get("thinking_since", _mono_time())
                    if _mono_time() - thinking_since < 30.0:
                        continue
                    # Stuck thinking for >30s — reset
                    logger.warning("[Silence] agent_thinking stuck >30s — resetting")
                    silence_state["agent_thinking"] = False
                tool_state = session.userdata.get("tool_activity") or {}
                if isinstance(tool_state, dict) and int(tool_state.get("active_count") or 0) > 0:
                    continue
                if isinstance(tool_state, dict):
                    last_user_at = float(session.userdata.get("last_user_input_at") or 0.0)
                    last_tool_at = float(tool_state.get("last_completed_at") or 0.0)
                    post_tool_response_at = float(tool_state.get("post_tool_response_at") or 0.0)
                    if (
                        last_user_at > 0.0
                        and last_tool_at > 0.0
                        and last_tool_at >= last_user_at
                        and post_tool_response_at < last_tool_at
                        and _mono_time() - last_tool_at < 15.0
                    ):
                        continue
                _agent_ref = session.userdata.get("agent_instance")
                if (
                    _agent_ref is not None
                    and getattr(_agent_ref, "_capturing_number", False)
                    and getattr(_agent_ref, "_digit_acc", "")
                    and not getattr(_agent_ref, "_number_captured", False)
                ):
                    silence_state["last_input"] = _mono_time()
                    silence_state["engaged"] = False
                    logger.info(
                        "[Silence] waiting for remaining phone digits "
                        f"(have {len(getattr(_agent_ref, '_digit_acc', ''))}d) — skipping re-engage"
                    )
                    continue
                last = silence_state.get("last_input")
                if last is None:
                    continue
                elapsed = _mono_time() - last

                if not silence_state["engaged"] and elapsed >= silence_engage_secs:
                    # Don't re-engage if the last thing the agent said was a farewell
                    if _last_assistant_is_farewell(transcript_log):
                        logger.info(f"[Silence] {elapsed:.1f}s silent after farewell — hanging up")
                        await _drain_audio_and_disconnect(
                            session, ctx.room, label="SilenceFarewell",
                            session_closed_event=session_closed
                        )
                        return

                    # Already re-engaged twice — fall through to hangup branch
                    if silence_state["reengage_count"] >= 2:
                        silence_state["engaged"] = True  # ensure hangup branch fires
                        # fall through to elif below on next iteration
                        continue

                    silence_state["engaged"] = True
                    silence_state["reengage_count"] += 1
                    reengage_started_at = _mono_time()
                    silence_state["last_reengage_at"] = reengage_started_at
                    logger.info(f"[Silence] {elapsed:.1f}s silent — re-engaging user (attempt {silence_state['reengage_count']})")
                    try:
                        silence_state["last_input"] = reengage_started_at
                        last_user_at = float(session.userdata.get("last_user_input_at") or 0.0)
                        last_tool_at = float(tool_state.get("last_completed_at") or 0.0) if isinstance(tool_state, dict) else 0.0
                        if (
                            isinstance(tool_state, dict)
                            and last_user_at > 0.0
                            and last_tool_at > 0.0
                            and last_tool_at >= last_user_at
                            and not tool_state.get("post_tool_followup_done")
                        ):
                            # Global post-tool silence handling: do not ask the LLM
                            # to continue naturally after a webhook/tool call, because
                            # it may repeat the tool's success/submission message.
                            tool_state["post_tool_followup_done"] = True
                            logger.info("[Silence] post-tool silence — sending deterministic follow-up")
                            followup_text = (
                                "क्या आपको कुछ और help चाहिए?"
                                if _recent_user_prefers_hindi_or_hinglish()
                                else "Do you need anything else?"
                            )
                            await session.say(followup_text)
                            latest_user_at = float(session.userdata.get("last_user_input_at") or 0.0)
                            if latest_user_at > reengage_started_at or silence_state.get("agent_thinking"):
                                logger.info("[Silence] re-engage interrupted by user input — keeping call alive")
                                silence_state["engaged"] = False
                                continue
                            silence_state["engaged"] = True
                            silence_state["last_input"] = _mono_time()
                            continue
                        await session.generate_reply(
                            instructions=(
                                "The user has been silent for several seconds after you finished speaking. "
                                "Gently re-engage them with ONE short sentence, "
                                "matching the user's most recent language preference. "
                                "continuing naturally from where the conversation left off. "
                                "If the user asked for English, use English only. "
                                "Do NOT repeat your previous full response. Just one short re-engagement line."
                            )
                        )
                        latest_user_at = float(session.userdata.get("last_user_input_at") or 0.0)
                        if latest_user_at > reengage_started_at or silence_state.get("agent_thinking"):
                            logger.info("[Silence] re-engage interrupted by user input — keeping call alive")
                            silence_state["engaged"] = False
                            continue
                        # After 1st re-engage: reset so 2nd re-engage can fire.
                        # After 2nd re-engage: keep engaged=True so hangup branch fires.
                        if silence_state["reengage_count"] < 2:
                            silence_state["engaged"] = False
                        silence_state["last_input"] = _mono_time()
                    except Exception as e:
                        logger.warning(f"[Silence] re-engage failed: {e}")
                        silence_state["engaged"] = False

                elif silence_state["engaged"] and elapsed >= silence_hangup_secs:
                    last_user_at = float(session.userdata.get("last_user_input_at") or 0.0)
                    last_reengage_at = float(silence_state.get("last_reengage_at") or 0.0)
                    if last_user_at > last_reengage_at:
                        logger.info("[Silence] hangup skipped — user responded after re-engage")
                        silence_state["engaged"] = False
                        continue
                    agent_state = str(getattr(session, "agent_state", "")).lower()
                    if agent_state in ("speaking", "thinking") or silence_state.get("agent_thinking"):
                        continue
                    logger.info(f"[Silence] {elapsed:.1f}s silent after re-engage — hanging up")
                    await _drain_audio_and_disconnect(
                        session, ctx.room, label="SilenceHangup",
                        session_closed_event=session_closed
                    )
                    return

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[Silence] monitor crashed: {e}")

    silence_state["last_input"] = _mono_time()
    silence_task_holder["task"] = asyncio.create_task(_silence_monitor())

    max_duration = int(config.get("max_call_duration", 600))
    try:
        await asyncio.wait_for(session_closed.wait(), timeout=max_duration)
    except asyncio.TimeoutError:
        logger.info(f"[Session] Max duration ({max_duration}s) reached for {room_name}")
        try: await session.aclose()
        except Exception: pass
        session_closed.set()
        try: await ctx.room.disconnect()
        except Exception: pass

    logger.info(f"[Analytics] Session closed for {room_name}. Processing...")
    recording_active = False
    await asyncio.sleep(0.5)

    full_transcript = []
    try:
        history = session.history
        if history:
            if hasattr(history, "items") and not callable(history.items):
                messages = list(history.items)
            elif hasattr(history, "messages") and callable(history.messages):
                messages = history.messages()
            else:
                messages = []
            for msg in messages:
                role = getattr(msg, "role", "unknown")
                if role in ("developer", "system"): continue
                text = ""
                tc = getattr(msg, "text_content", None)
                if tc: text = tc
                elif hasattr(msg, "content") and msg.content:
                    for c in msg.content:
                        if isinstance(c, str): text += c
                if text:
                    full_transcript.append({"role": "user" if role == "user" else "agent",
                                             "text": text, "timestamp": datetime.now(timezone.utc).isoformat()})
    except Exception as e:
        logger.error(f"[Analytics] Error reading session history: {e}")

    if not full_transcript and transcript_log:
        full_transcript = list(transcript_log)

    saved_recording = None
    has_user = len(user_audio_chunks) > 0
    has_agent = len(agent_audio_chunks) > 0
    logger.info(f"[Recording] Audio buffers: user={len(user_audio_chunks)} bytes, agent={len(agent_audio_chunks)} bytes, sample_rate={sample_rate}")

    if has_user or has_agent:
        try:
            import array
            user_samples = array.array("h", bytes(user_audio_chunks)) if user_audio_chunks else array.array("h")
            agent_samples = array.array("h", bytes(agent_audio_chunks)) if agent_audio_chunks else array.array("h")
            max_len = max(len(user_samples), len(agent_samples))
            if max_len > 0:
                if len(user_samples) < max_len: user_samples.extend([0] * (max_len - len(user_samples)))
                if len(agent_samples) < max_len: agent_samples.extend([0] * (max_len - len(agent_samples)))
                stereo = array.array("h", [0] * (max_len * 2))
                for i in range(max_len):
                    stereo[i * 2] = agent_samples[i]
                    stereo[i * 2 + 1] = user_samples[i]
                with wave.open(recording_path, "wb") as wf:
                    wf.setnchannels(2)
                    wf.setsampwidth(2)
                    wf.setframerate(sample_rate)
                    wf.writeframes(stereo.tobytes())
                saved_recording = recording_path
                size_kb = os.path.getsize(recording_path) // 1024
                logger.info(f"[Recording] Saved {size_kb}KB stereo WAV ({max_len/sample_rate:.1f}s)")
        except Exception as e:
            logger.error(f"[Recording] Failed to save WAV: {e}\n{traceback.format_exc()}")

    try:
        await run_post_call_analytics(config, room_name, full_transcript, call_start, saved_recording)
    except Exception as e:
        logger.error(f"[Analytics] Post-call error: {e}\n{traceback.format_exc()}")

    logger.info(f"[Analytics] Post-call processing complete for {room_name}")


if __name__ == "__main__":
    agents.cli.run_app(server)
