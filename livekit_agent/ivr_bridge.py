"""IVR Solutions WebSocket Bridge.

Implements the Twilio-like streaming protocol used by ivrsolutions.in:
  connected → start → media* → stop
  (bidirectional: mark, clear, dtmf)

Audio format: SLIN — 16-bit, 8kHz, mono PCM little-endian, base64-encoded.

Primary pipeline: OpenAI Realtime API (low-latency, built-in VAD, tool calling).
Fallback pipeline: Whisper STT → gpt-4.1-mini → OpenAI TTS (for non-realtime paths).
"""

import array
import asyncio
import base64
import io
import json
import logging
import os
import re
import struct
import time
import uuid
import wave
from datetime import datetime, timezone

import httpx
import openai
from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

# Knowledge base RAG — imported lazily so missing pgvector doesn't crash
# the whole bridge if KB is not configured for a given deployment.
try:
    import knowledge_base as _kb
    _KB_AVAILABLE = True
except ImportError:
    _KB_AVAILABLE = False

import database
import knowledge_base

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("ivr-bridge")

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

# ── STT output normaliser ─────────────────────────────────────────────────────
# Deepgram/Whisper routinely mishear spoken phone-number shorthands when the
# language is Hindi or Hinglish:
#   "double 6"  → "2 6"  or "do 6"   (Hindi "do" = 2)
#   "triple 8"  → "3 8"  or "tin 8"
# We correct these BEFORE the text reaches the LLM so the agent always sees the
# intended digit sequence rather than a spurious "2" or "3".
#
# Strategy:
#   1. Replace explicit words first (double/triple/twice/thrice).
#   2. Detect the STT artifact: a lone digit 2 or 3 sitting between other digits
#      where it likely represents "double" / "triple".  We only fire this heuristic
#      when the whole utterance looks like a phone-number context (≥ 6 digits).
_WORD_DOUBLE = re.compile(
    r'\b(double|dbl|dubble|doble)\s+(\d)', re.IGNORECASE
)
_WORD_TRIPLE = re.compile(
    r'\b(triple|treble)\s+(\d)', re.IGNORECASE
)
# Hindi "do" (2) before a single digit in a digit-heavy utterance
_HINDI_DO_DIGIT = re.compile(r'\bdo\s+(\d)\b', re.IGNORECASE)
# Artifact: bare "2" sandwiched between digits, e.g. "975383 2 623"
_ARTIFACT_2 = re.compile(r'(?<=\d)\s+2\s+(\d)')
# Artifact: bare "3" sandwiched between digits (triple)
_ARTIFACT_3 = re.compile(r'(?<=\d)\s+3\s+(\d)')

# Background noise / TV-radio pattern filter used by _is_background_noise().
# Matches phrases that are clearly not directed at the agent.
_NOISE_RE = re.compile(
    r'(?i)('
    r'this call is (now )?being recorded'
    r'|breaking news'
    r'|stay tuned'
    r'|we will be right back'
    r'|subscribe (to|for)'
    r'|like (and )?share'
    r'|weather (update|forecast|report)'
    r'|news (update|alert|flash)'
    r'|live (coverage|update|stream)'
    r'|toll[- ]free number'
    r'|please hold'
    r'|your call (is|will be) (important|answered)'
    r'|all (our|of our) (agents|representatives) (are|is)'
    r')',
)


def _digit_count(text: str) -> int:
    return len(re.findall(r'\d', text))


def normalize_stt_phone_text(text: str) -> str:
    """Expand spoken phone-number shorthands mangled by STT.

    Handles:
    - Single Hindi digit words: नौ → 9, आठ → 8 etc.
    - Compound Hindi number words: निन्यानवे → 99, तिरपन → 53, बाईस → 22 etc.
    - English digit words: nine → 9, double → repeat
    - Filler word stripping: aur, and, ka, mera, number etc.
    - double/triple expansion
    - Time-format hallucination: "02:04" → "204"
    """
    import re as _re
    original = text

    # ── Single digit words (Hindi + English) ─────────────────────────────────
    _SINGLE_DIGIT = {
        # Hindi
        "शून्य": "0", "ज़ीरो": "0", "जीरो": "0",
        "एक": "1",
        "दो": "2",
        "तीन": "3",
        "चार": "4",
        "पाँच": "5", "पांच": "5",
        "छह": "6", "छः": "6", "छे": "6",
        "सात": "7",
        "आठ": "8",
        "नौ": "9",
        # English — standard
        "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
        "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
        # English — STT mishearings / homophones
        "oh": "0",       # "oh" said instead of "zero"
        "o": "0",        # single letter O
        "to": "2",       # "two" → "to" (common STT error)
        "too": "2",      # "two" → "too"
        "for": "4",      # "four" → "for"
        "fore": "4",     # "four" → "fore"
        "ate": "8",      # "eight" → "ate"
        "niner": "9",    # military/aviation "nine"
        "won": "1",      # "one" → "won"
        "tree": "3",     # "three" in some accents
        "fiver": "5",    # informal "five"
        "sixer": "6",    # informal "six"
        "sev": "7",      # short "seven"
        "nin": "9",      # short "nine"
    }

    # ── Compound Hindi number words → 2-digit strings ────────────────────────
    # These are how Indians naturally say phone number pairs:
    # "निन्यानवे तिरपन बाईस शून्य चार सात" = 99 53 22 0 4 7 → 9953220487
    _COMPOUND = {
        # Tens
        "दस": "10", "ग्यारह": "11", "बारह": "12", "तेरह": "13",
        "चौदह": "14", "पंद्रह": "15", "सोलह": "16", "सत्रह": "17",
        "अठारह": "18", "उन्नीस": "19",
        "बीस": "20", "इक्कीस": "21", "बाईस": "22", "तेईस": "23",
        "चौबीस": "24", "पच्चीस": "25", "छब्बीस": "26", "सत्ताईस": "27",
        "अट्ठाईस": "28", "उनतीस": "29",
        "तीस": "30", "इकतीस": "31", "बत्तीस": "32", "तैंतीस": "33",
        "चौंतीस": "34", "पैंतीस": "35", "छत्तीस": "36", "सैंतीस": "37",
        "अड़तीस": "38", "उनतालीस": "39",
        "चालीस": "40", "इकतालीस": "41", "बयालीस": "42", "तैंतालीस": "43",
        "चवालीस": "44", "पैंतालीस": "45", "छियालीस": "46", "सैंतालीस": "47",
        "अड़तालीस": "48", "उनचास": "49",
        "पचास": "50", "इक्यावन": "51", "बावन": "52", "तिरपन": "53",
        "चौवन": "54", "पचपन": "55", "छप्पन": "56", "सत्तावन": "57",
        "अट्ठावन": "58", "उनसठ": "59",
        "साठ": "60", "इकसठ": "61", "बासठ": "62", "तिरसठ": "63",
        "चौंसठ": "64", "पैंसठ": "65", "छियासठ": "66", "सड़सठ": "67",
        "अड़सठ": "68", "उनहत्तर": "69",
        "सत्तर": "70", "इकहत्तर": "71", "बहत्तर": "72", "तिहत्तर": "73",
        "चौहत्तर": "74", "पचहत्तर": "75", "छिहत्तर": "76", "सतहत्तर": "77",
        "अठहत्तर": "78", "उनासी": "79",
        "अस्सी": "80", "इक्यासी": "81", "बयासी": "82", "तिरासी": "83",
        "चौरासी": "84", "पचासी": "85", "छियासी": "86", "सत्तासी": "87",
        "अट्ठासी": "88", "नवासी": "89",
        "नब्बे": "90", "इक्यानवे": "91", "बानवे": "92", "तिरानवे": "93",
        "चौरानवे": "94", "पचानवे": "95", "छियानवे": "96", "सत्तानवे": "97",
        "अट्ठानवे": "98", "निन्यानवे": "99",
        # Common alternate spellings / STT variants
        "निन्यानबे": "99", "नव्वे": "90",
        "सतानवे": "97", "सतावन": "57", "सताईस": "27",  # STT often drops the double-t
        "उनचालीस": "39", "उनचास": "49", "उनसठ": "59",
        "इकतालीस": "41", "इकसठ": "61", "इकहत्तर": "71",
        "पैंतीस": "35", "पैंसठ": "65", "पैंतालीस": "45",
        "तैंतीस": "33", "तैंतालीस": "43",
    }

    # ── Filler words to strip ─────────────────────────────────────────────────
    # NOTE: "or" removed — it can be misheard as "0" in some accents.
    # NOTE: "no" removed — user might say "no" as part of a number correction.
    _FILLERS = _re.compile(
        r'\b(aur|and|ka|ki|ke|mera|meri|number|num|'
        r'नंबर|नम्बर|मेरा|मेरी|और|का|की|के|है|हैं|wala|wali|pe|par|'
        r'phir|फिर|matlab|मतलब|yani|यानी|'
        r'my|is|the|a|an|it|this|that|please|bata|batao|dena|dijiye|chahiye)\b',
        _re.IGNORECASE,
    )

    # Step 0: Strip filler words
    text = _FILLERS.sub(' ', text).strip()

    # Step 1: Fix time-format hallucination BEFORE any expansion.
    # STT sometimes transcribes spoken digits as a time: "two zero four" → "02:04".
    # Strip the colon and the leading zero padding from the hour part.
    # "02:04" → "204" (user said "two zero four"), "2:04" → "204"
    # BUT: if preceded by "double" or "triple", split it: "double 02:04" → "double 0 204"
    def _fix_time_format(m):
        prefix = m.group(1) if m.lastindex >= 1 else ""
        hour = m.group(2) if m.lastindex >= 2 else m.group(1)
        minute = m.group(3) if m.lastindex >= 3 else m.group(2)
        
        # If preceded by double/triple, split the time into separate digits
        if prefix:
            # "double 02:04" → "double 0 2 0 4" (so double can apply to first digit)
            hour_digits = ' '.join(hour.lstrip('0') or '0')
            minute_digits = ' '.join(minute)
            return f"{prefix} {hour_digits} {minute_digits}"
        else:
            # Normal time format: "02:04" → "204"
            before = hour.lstrip("0") or "0"
            return before + minute
    
    # First handle double/triple followed by time format
    text = _re.sub(r'\b(double|triple|dbl|treble|dubble|doble|tiple|tripple)\s+(\d{1,2}):(\d{2})\b',
                   _fix_time_format, text, flags=_re.IGNORECASE)
    # Then handle standalone time formats
    text = _re.sub(r'\b(\d{1,2}):(\d{2})\b', _fix_time_format, text)

    # Step 2: Replace word digits FIRST so "double nine" → "double 9" before expansion.
    def _replace_number_words(t):
        words = t.split()
        result = []
        for w in words:
            clean = w.strip(".,।!?")
            if clean in _COMPOUND:
                result.append(_COMPOUND[clean])
            elif clean.lower() in _SINGLE_DIGIT:
                result.append(_SINGLE_DIGIT[clean.lower()])
            else:
                result.append(w)
        return " ".join(result)

    text = _replace_number_words(text)

    # Step 3: Expand double/triple AFTER word replacement so "double nine" → "double 9" → "99"
    # Updated to handle any length digit sequences, not just 1-4 digits
    def _expand_double(m):
        token = m.group(2)
        # For single digit: "double 9" → "99"
        # For multi-digit: "double 973583" → "9973583" (repeat first digit only)
        return token * 2 if len(token) == 1 else token[0] * 2 + token[1:]
    def _expand_triple(m):
        token = m.group(2)
        # For single digit: "triple 8" → "888"
        # For multi-digit: "triple 123" → "1113123" (repeat first digit only)
        return token * 3 if len(token) == 1 else token[0] * 3 + token[1:]

    # Match any sequence of digits after double/triple (changed from \d{1,4} to \d+)
    text = _re.sub(r'\b(double|dbl|dubble|doble|dup|dupe)\s+(\d+)\b', _expand_double, text, flags=_re.IGNORECASE)
    text = _re.sub(r'\b(triple|treble|tiple|tripple)\s+(\d+)\b', _expand_triple, text, flags=_re.IGNORECASE)
    # Run a second pass to handle chained doubles: "double double 5" → "double 55" → "5555"
    text = _re.sub(r'\b(double|dbl|dubble|doble|dup|dupe)\s+(\d+)\b', _expand_double, text, flags=_re.IGNORECASE)
    text = _re.sub(r'\b(triple|treble|tiple|tripple)\s+(\d+)\b', _expand_triple, text, flags=_re.IGNORECASE)

    # Step 4: Hindi "do X" → XX
    if _digit_count(text) >= 5:
        text = _HINDI_DO_DIGIT.sub(lambda m: m.group(1) * 2, text)

    # Step 5: Strip all non-digit characters if result looks like a phone number
    digits_only = _re.sub(r'[^\d]', '', text)
    if 8 <= len(digits_only) <= 12:
        if digits_only != _re.sub(r'[^\d]', '', original):
            logger.info(f"[STT-normalise] {original!r} → {digits_only!r}")
        return digits_only

    # Step 6: Artifact lone-2/3 between digits (double/triple STT artifact)
    candidate = _ARTIFACT_2.sub(lambda m: m.group(1) * 2, text)
    if _digit_count(candidate) == 10 and _digit_count(text) != 10:
        text = candidate
    candidate = _ARTIFACT_3.sub(lambda m: m.group(1) * 3, text)
    if _digit_count(candidate) == 10 and _digit_count(text) != 10:
        text = candidate

    if text != original:
        logger.info(f"[STT-normalise] {original!r} → {text!r}")
    return text


def normalize_tts_text(text: str) -> str:
    """Normalize text before sending to TTS for better pronunciation.

    Fixes:
    1. Phone numbers — groups into 5+5 format so TTS reads them naturally
       e.g. "9876543210" → "98765 43210" (how humans say Indian numbers)
    2. Spaced digit sequences — regroups them into the same format.
    """
    import re as _re

    # 5+5 grouping: "9876543210" → "98765 43210"
    def _group_phone(m):
        d = m.group(0)
        return f"{d[:5]} {d[5:]}"

    text = _re.sub(r'\b(\d{10})\b', _group_phone, text)

    # Also fix already-spaced digit sequences like "9 8 7 6 5 4 3 2 1 0"
    def _regroup_spaced(m):
        digits = _re.sub(r'\s+', '', m.group(0))
        if len(digits) == 10:
            return f"{digits[:5]} {digits[5:]}"
        return m.group(0)

    text = _re.sub(r'\b(\d\s+){9}\d\b', _regroup_spaced, text)

    return text
# ─────────────────────────────────────────────────────────────────────────────

# FIX #17: Module-level shared httpx client with connection pooling.
# Avoids creating a new TCP connection per TTS/webhook call (latency + fd leak).
_HTTP_CLIENT: httpx.AsyncClient | None = None


async def get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
        )
    return _HTTP_CLIENT


# ─── Audio Utilities ──────────────────────────────────────────────


class AudioResampler:
    """Resample between 8 kHz and 24 kHz PCM16 little-endian."""

    @staticmethod
    def upsample_8k_to_24k(pcm_8k: bytes) -> bytes:
        """3× polyphase upsample from 8 kHz to 24 kHz."""
        import numpy as np
        if not pcm_8k:
            return b""
        s = np.frombuffer(pcm_8k, dtype=np.int16).astype(np.float32)

        upsampled = np.zeros(len(s) * 3, dtype=np.float32)
        upsampled[::3] = s

        M = 70
        fc = 3800.0 / (24000.0 / 2.0)
        n = np.arange(M + 1)
        h = np.sinc(2 * fc * (n - M / 2))
        h *= np.blackman(M + 1)
        h *= 3.0
        h /= h.sum()

        padded = np.pad(upsampled, (M // 2, M // 2), mode="edge")
        filtered = np.convolve(padded, h, mode="valid")[: len(upsampled)]
        return np.clip(filtered, -32768, 32767).astype(np.int16).tobytes()

    @staticmethod
    def downsample_24k_to_8k(pcm_24k: bytes) -> bytes:
        """3× downsample from 24 kHz to 8 kHz with FIR anti-aliasing filter."""
        import numpy as np
        if not pcm_24k:
            return b""
        s = np.frombuffer(pcm_24k, dtype=np.int16).astype(np.float32)

        fc = 3200.0 / 12000.0
        M = 30
        n = np.arange(M + 1)
        h = np.sinc(2 * fc * (n - M / 2))
        h *= np.blackman(M + 1)
        h /= h.sum()

        padded = np.pad(s, (M // 2, M // 2), mode="edge")
        filtered = np.convolve(padded, h, mode="valid")[: len(s)]
        decimated = filtered[::3]
        return np.clip(decimated, -32768, 32767).astype(np.int16).tobytes()

    @staticmethod
    def pcm_to_wav_bytes(pcm: bytes, sample_rate: int = 8000) -> bytes:
        """Wrap raw PCM16 mono in a WAV container for Whisper STT."""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm)
        return buf.getvalue()

    @staticmethod
    def rms(pcm: bytes) -> float:
        """Compute RMS energy of PCM16 bytes (for simple VAD)."""
        if not pcm:
            return 0.0
        samples = array.array("h", pcm)
        return (sum(s * s for s in samples) / len(samples)) ** 0.5


def _normalize_pcm(pcm: bytes, target_rms: float = 3000.0, max_gain: float = 8.0) -> bytes:
    """TASK 4: Normalize PCM16 audio before sending to Deepgram STT.

    - Soft-clips samples that exceed 90% of int16 max to prevent hard clipping.
    - Applies gain to bring RMS up to target_rms (default 3000) so quiet voices
      are amplified to a level Deepgram's VAD reliably detects.
    - Caps gain at max_gain (8×) to avoid amplifying pure noise into speech.
    """
    import numpy as np
    if not pcm:
        return pcm
    s = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    # Soft-clip: reduce samples above 90% of max to prevent hard clipping
    clip_thresh = 32767 * 0.9
    s = np.where(s > clip_thresh, clip_thresh + (s - clip_thresh) * 0.1, s)
    s = np.where(s < -clip_thresh, -clip_thresh + (s + clip_thresh) * 0.1, s)
    # Normalize gain
    current_rms = float(np.sqrt(np.mean(s ** 2))) if len(s) > 0 else 0.0
    if current_rms > 50:  # don't amplify silence
        gain = min(target_rms / current_rms, max_gain)
        s = s * gain
    return np.clip(s, -32768, 32767).astype(np.int16).tobytes()


class StreamingDownsampler:
    """Stateful 3× FIR downsampler (24 kHz → 8 kHz) for real-time streaming."""

    def __init__(self) -> None:
        import numpy as np
        from scipy.signal import lfilter_zi

        M = 62
        fc = 3200.0 / 12000.0
        n = np.arange(M + 1)
        h = np.sinc(2 * fc * (n - M / 2))
        h *= np.blackman(M + 1)
        h /= h.sum()
        self._h = h.astype(np.float32)
        self._zi = lfilter_zi(h, [1.0]).astype(np.float32) * 0.0
        self._phase = 0

    def process(self, pcm_24k: bytes) -> bytes:
        """Filter and decimate a chunk of 24 kHz PCM; return 8 kHz PCM."""
        import numpy as np
        from scipy.signal import lfilter

        if not pcm_24k:
            return b""
        s = np.frombuffer(pcm_24k, dtype=np.int16).astype(np.float32)

        filtered, self._zi = lfilter(self._h, [1.0], s, zi=self._zi)

        indices = np.arange(self._phase, len(filtered), 3)
        decimated = filtered[indices]
        self._phase = int((self._phase - len(filtered)) % 3)

        if len(decimated) == 0:
            return b""
        return np.clip(decimated, -32768, 32767).astype(np.int16).tobytes()


# ─── Realtime Pipeline ────────────────────────────────────────────


class RealtimePipeline:
    """Bridge IVR audio ↔ OpenAI Realtime API (gpt-4o-realtime-preview)."""

    def __init__(self, session: "IVRCallSession"):
        self.session = session
        self.client = openai.AsyncOpenAI(api_key=OPENAI_API_KEY)
        self._mgr = None
        self._conn = None
        self._recv_task: asyncio.Task | None = None
        self._response_watchdog_task: asyncio.Task | None = None
        self._pending_tools: dict[str, dict] = {}
        self._downsampler = StreamingDownsampler()
        self._last_user_audio_time: float = 0.0  # updated each time user audio arrives
        self._last_response_time: float = 0.0    # updated when agent audio starts

    async def start(self) -> None:
        config = self.session.config
        raw_model = config.get("realtime_model", "")
        if not raw_model or raw_model in ("gpt-4.1-mini-realtime", "gpt-4.1-mini-realtime-preview"):
            model = "gpt-4.1-mini-realtime-preview"
        elif "realtime" not in raw_model:
            model = "gpt-4.1-mini-realtime-preview"
        else:
            model = raw_model
        logger.info(f"[Realtime:{self.session.call_id}] Connecting to {model}")

        self._mgr = self.client.realtime.connect(model=model)
        self._conn = await self._mgr.__aenter__()

        tools = self._build_tools()

        # Wait for session.created
        evt = await asyncio.wait_for(self._conn.recv(), timeout=10)
        logger.info(f"[Realtime:{self.session.call_id}] {evt.type}")

        # FIX #8: Use the correct OpenAI Realtime API session.update schema.
        # The previous nested audio.input/audio.output structure was wrong —
        # the API uses flat top-level fields for voice, turn_detection, etc.
        _sys = config.get("system_prompt", "You are a helpful voice AI assistant.")
        if isinstance(_sys, list):
            _sys = "\n".join(_sys)
        _stt_lang = config.get("stt_language", "")
        _STT_LANG_NAMES = {
            "hi": "Hindi", "te": "Telugu", "ta": "Tamil", "kn": "Kannada",
            "ml": "Malayalam", "mr": "Marathi", "gu": "Gujarati", "bn": "Bengali",
            "pa": "Punjabi", "ur": "Urdu", "ar": "Arabic", "fr": "French",
            "es": "Spanish", "de": "German", "pt": "Portuguese",
        }
        if _stt_lang and _stt_lang not in ("en", "en-US", "en-IN", "en-GB", "multi"):
            _lang_name = _STT_LANG_NAMES.get(_stt_lang, _stt_lang.upper())
            _sys += (
                f"\n\nLANGUAGE INSTRUCTION: You MUST always respond in {_lang_name}. "
                f"Do not switch to English under any circumstances unless the user explicitly speaks English. "
                f"Your welcome message and all responses must be in {_lang_name}."
            )
        session_cfg: dict = {
            "instructions": _sys,
            "modalities": ["audio", "text"],
            "voice": config.get("realtime_voice", config.get("tts_voice", "alloy")),
            "input_audio_format": "pcm16",
            "output_audio_format": "pcm16",
            "input_audio_transcription": {"model": "whisper-1"},
            "turn_detection": {
                "type": "server_vad",
                "threshold": 0.6,           # was 0.5 — less sensitive, fewer echo/noise triggers
                "prefix_padding_ms": 300,
                "silence_duration_ms": 1500, # was 1000 — 1s cuts off mid-sentence on PSTN; 1.5s safer
                "create_response": True,
                "interrupt_response": True,
            },
        }
        if tools:
            session_cfg["tools"] = tools
            session_cfg["tool_choice"] = "auto"

        await self._conn.send({"type": "session.update", "session": session_cfg})

        # Wait for session.updated confirmation
        evt2 = await asyncio.wait_for(self._conn.recv(), timeout=10)
        logger.info(f"[Realtime:{self.session.call_id}] {evt2.type}")

        self._recv_task = asyncio.create_task(self._recv_loop())
        self._response_watchdog_task = asyncio.create_task(self._response_watchdog())
        self._last_response_time = time.monotonic()  # initialise so watchdog doesn't fire before welcome
        logger.info(f"[Realtime:{self.session.call_id}] Session configured")

    async def send_audio(self, pcm_8k: bytes) -> None:
        if not self._conn:
            logger.error(f"[Realtime:{self.session.call_id}] Connection not established!")
            return
        if not pcm_8k:
            return
        if not hasattr(self, '_first_audio_logged'):
            logger.info(f"[Realtime:{self.session.call_id}] First audio chunk: {len(pcm_8k)} bytes")
            self._first_audio_logged = True

        # Micro-batch: accumulate 3 inbound chunks before sending to Realtime API.
        # Reduces input_audio_buffer.append call rate by 3× with no quality impact.
        if not hasattr(self, '_rt_audio_buf'):
            self._rt_audio_buf = bytearray()
            self._rt_audio_chunk_count = 0
        self._rt_audio_buf.extend(pcm_8k)
        self._rt_audio_chunk_count += 1
        if self._rt_audio_chunk_count < 3:
            return  # keep accumulating

        pcm_24k = AudioResampler.upsample_8k_to_24k(bytes(self._rt_audio_buf))
        self._rt_audio_buf.clear()
        self._rt_audio_chunk_count = 0
        b64 = base64.b64encode(pcm_24k).decode()
        await self._conn.input_audio_buffer.append(audio=b64)
        self._last_user_audio_time = time.monotonic()

    async def generate_welcome(self) -> None:
        # welcome_message is the literal opening line. Legacy default
        # ("Greet the user...") is a meta-instruction, not a greeting — treat
        # as unset so the system prompt drives the first turn.
        welcome = (self.session.config.get("welcome_message") or "").strip()
        if welcome == "Greet the user and offer your assistance.":
            welcome = ""

        if welcome:
            # Force verbatim output — without this, the model creatively
            # generates a greeting and may leak internal context (e.g.
            # "hello from bolna", "inbound voice") into the spoken output.
            safe_welcome = json.dumps(welcome, ensure_ascii=False)
            instructions = (
                "Your very first sentence MUST be exactly this and only this — "
                "no preamble, no additions, no translations, no extra greetings: "
                f"{safe_welcome}"
            )
            await self._conn.response.create(response={"instructions": instructions})
        else:
            # No welcome configured — let the system prompt drive the opener.
            await self._conn.response.create(response={})
        self._last_response_time = time.monotonic()
        self.session.is_agent_speaking = True

    async def _response_watchdog(self) -> None:
        """Fire if user audio arrived but no agent response started within 6s.

        OpenAI Realtime API occasionally drops a response silently (network
        hiccup, tool timeout, or server-side VAD glitch). Without a watchdog
        the session freezes — user says 'hello' repeatedly with no reply.
        On timeout: trigger a new response with a re-engagement instruction.
        """
        while True:
            await asyncio.sleep(1.0)
            _ua = self._last_user_audio_time
            _ra = self._last_response_time
            if (
                _ua > 0
                and not self.session.is_agent_speaking
                and self._conn is not None
                and (_ua > _ra)  # user audio arrived AFTER last response
                and (time.monotonic() - _ua) >= 6.0
            ):
                logger.warning(
                    f"[Realtime:{self.session.call_id}] Response watchdog: "
                    f"no response {time.monotonic() - _ua:.1f}s after user audio — re-triggering"
                )
                self._last_user_audio_time = time.monotonic()  # prevent rapid re-fires
                try:
                    lang = getattr(self.session, '_detected_lang', 'en')
                    re_prompt = (
                        "माफ़ करें, कुछ technical issue हुई। क्या आप दोबारा बोल सकते हैं?"
                        if lang in ("hi", "multi")
                        else "Sorry, I missed that. Could you please repeat?"
                    )
                    await self._conn.response.create(response={"instructions": re_prompt})
                    self._last_response_time = time.monotonic()
                except Exception as e:
                    logger.error(f"[Realtime:{self.session.call_id}] Watchdog re-trigger failed: {e}")

    async def close(self) -> None:
        if self._response_watchdog_task:
            self._response_watchdog_task.cancel()
            try:
                await self._response_watchdog_task
            except asyncio.CancelledError:
                pass
        if self._recv_task:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except asyncio.CancelledError:
                pass
        # FIX #10: Exit the async context manager properly to close the connection
        # and release the underlying websocket/resources held by the SDK manager.
        if self._mgr is not None:
            try:
                await self._mgr.__aexit__(None, None, None)
            except Exception:
                pass
        elif self._conn is not None:
            try:
                await self._conn.close()
            except Exception:
                pass

    async def _recv_loop(self) -> None:
        try:
            while True:
                evt = await self._conn.recv()
                await self._handle_event(evt)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[Realtime:{self.session.call_id}] Recv loop error: {e}")

    async def _handle_event(self, evt) -> None:
        t = evt.get("type") if isinstance(evt, dict) else getattr(evt, "type", "")

        def _get(obj, key, default=None):
            if isinstance(obj, dict):
                return obj.get(key, default)
            return getattr(obj, key, default)

        if t == "response.audio.delta":
            delta_b64 = _get(evt, "delta", "")
            if delta_b64:
                pcm_24k = base64.b64decode(delta_b64)
                if pcm_24k:
                    pcm_8k = self._downsampler.process(pcm_24k)
                    if pcm_8k:
                        # Micro-batch realtime output: accumulate chunks and send
                        # when ≥3 ready OR 30ms has elapsed — reduces WS messages
                        # by ~3× while keeping latency under 30ms.
                        if not hasattr(self, "_rt_out_buf"):
                            self._rt_out_buf = []
                            self._rt_out_last_flush = time.monotonic()
                        self._rt_out_buf.append(pcm_8k)
                        _now = time.monotonic()
                        if len(self._rt_out_buf) >= 3 or (_now - self._rt_out_last_flush) > 0.03:
                            merged = b"".join(self._rt_out_buf)
                            self._rt_out_buf = []
                            self._rt_out_last_flush = _now
                            await self.session._send_audio_to_ivr(merged)
                self._last_response_time = time.monotonic()  # watchdog: response is alive
                self.session.is_agent_speaking = True

        elif t == "response.audio.done":
            # Flush any buffered realtime audio before marking agent as done
            if hasattr(self, "_rt_out_buf") and self._rt_out_buf:
                merged = b"".join(self._rt_out_buf)
                self._rt_out_buf = []
                await self.session._send_audio_to_ivr(merged, flush=True)
            self.session.is_agent_speaking = False

        elif t == "response.audio_transcript.done":
            text = _get(evt, "transcript", "")
            if text:
                self.session.transcript_log.append({
                    "role": "agent",
                    "text": text,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })

        elif t == "conversation.item.input_audio_transcription.completed":
            text = _get(evt, "transcript", "")
            if text:
                self.session.transcript_log.append({
                    "role": "user",
                    "text": text,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })

        elif t == "input_audio_buffer.speech_started":
            # OpenAI's server-side VAD fires on PSTN noise and echo — too aggressive
            # for telephony.  Our StandardPipeline barge-in (RMS × 2.5 + 3 frames +
            # 150ms duration + 500ms TTS grace) is the authoritative interrupt path.
            logger.debug(f"[Realtime:{self.session.call_id}] Ignored speech_started (using local barge-in)")

        elif t == "response.function_call_arguments.delta":
            call_id = _get(evt, "call_id", "")
            if call_id not in self._pending_tools:
                self._pending_tools[call_id] = {
                    "name": _get(evt, "name", ""),
                    "call_id": call_id,
                    "args_raw": "",
                }
            self._pending_tools[call_id]["args_raw"] += _get(evt, "delta", "")

        elif t == "response.function_call_arguments.done":
            call_id = _get(evt, "call_id", "")
            tool_info = self._pending_tools.pop(call_id, None)
            if tool_info:
                tool_info["name"] = _get(evt, "name", tool_info["name"])
                tool_info["args_raw"] = _get(evt, "arguments", tool_info["args_raw"])
                asyncio.create_task(self._execute_tool(tool_info))

        elif t == "error":
            err_obj = _get(evt, "error", evt)
            logger.error(f"[Realtime:{self.session.call_id}] API error: {err_obj}")

    async def _execute_tool(self, tool_info: dict) -> None:
        name = tool_info["name"]
        call_id = tool_info["call_id"]
        try:
            args = json.loads(tool_info.get("args_raw", "{}"))
        except json.JSONDecodeError:
            args = {}

        logger.info(f"[Realtime:{self.session.call_id}] Tool call: {name}({args})")
        result = await self._run_tool(name, args)
        logger.info(f"[Realtime:{self.session.call_id}] Tool result: {result[:200]}")

        await self._conn.send({
            "type": "conversation.item.create",
            "item": {
                "type": "function_call_output",
                "call_id": call_id,
                "output": result,
            },
        })
        await self._conn.send({"type": "response.create"})

    async def _run_tool(self, name: str, args: dict) -> str:
        config = self.session.config
        tools_config = config.get("tools") or {}
        webhooks = tools_config.get("webhooks", [])

        import re as _re
        def _safe(n): return _re.sub(r'[^a-zA-Z0-9_-]', '_', n).strip('_') or "webhook_tool"
        webhook = next((w for w in webhooks if _safe(w.get("name", "")) == name), None)
        if webhook:
            url = webhook["url"]
            method = webhook.get("method", "POST").upper()
            payload = {"tool_name": webhook["name"], **args}  # original name in payload
            try:
                client = await get_http_client()
                if method == "GET":
                    resp = await client.get(url, params={k: str(v) for k, v in payload.items()})
                else:
                    resp = await client.post(url, json=payload)
                return resp.text[:2000]
            except Exception as e:
                return f"Tool '{name}' failed: {e}"

        return await self._run_builtin(name, args)

    async def _run_builtin(self, name: str, args: dict) -> str:
        if name == "end_call":
            if getattr(self.session, '_transferred', False):
                logger.info(f"[Realtime:{self.session.call_id}] end_call blocked — call already transferred")
                return "Call has been transferred to a human agent."
            await self.session._end_call()
            return "Call ended."
        if name == "transfer_call":
            reason = (args or {}).get("reason", "")
            transfer_number = (
                self.session.config.get("transfer_phone_number")
                or os.getenv("TRANSFER_PHONE_NUMBER", "")
            )
            if not transfer_number:
                return "No transfer number configured."
            logger.info(f"[Realtime:{self.session.call_id}] Transfer requested — reason: {reason} → {transfer_number}")
            # self.session is PlivoCallSession — call transfer directly
            if hasattr(self.session, 'transfer_call'):
                await self.session.transfer_call(transfer_number)
            else:
                logger.warning(f"transfer_call method not found on session — transfer skipped")
            return f"Call transferred to {transfer_number}."
        if name == "get_current_time":
            now = datetime.now(timezone.utc)
            return now.strftime("Current UTC time: %Y-%m-%d %H:%M:%S. Day: %A.")
        if name == "calculate":
            import ast, operator as op
            ops = {
                ast.Add: op.add, ast.Sub: op.sub, ast.Mult: op.mul,
                ast.Div: op.truediv, ast.Pow: op.pow, ast.USub: op.neg,
            }
            def _eval(node):
                if isinstance(node, ast.Expression): return _eval(node.body)
                if isinstance(node, ast.Constant): return node.value
                if isinstance(node, ast.BinOp): return ops[type(node.op)](_eval(node.left), _eval(node.right))
                if isinstance(node, ast.UnaryOp): return ops[type(node.op)](_eval(node.operand))
                raise ValueError("Unsupported")
            expr = args.get("expression", "")
            try:
                return f"{expr} = {_eval(ast.parse(expr, mode='eval'))}"
            except Exception as e:
                return f"Could not calculate '{expr}': {e}"
        if name == "web_search":
            query = args.get("query", "")
            try:
                client = await get_http_client()
                r = await client.get("https://api.duckduckgo.com/",
                    params={"q": query, "format": "json", "no_html": "1"})
                data = r.json()
                if data.get("AbstractText"):
                    return data["AbstractText"]
                topics = [t["Text"] for t in data.get("RelatedTopics", [])[:3]
                          if isinstance(t, dict) and t.get("Text")]
                return "\n".join(topics) if topics else f"No results for '{query}'"
            except Exception as e:
                return f"Search failed: {e}"
        if name == "lookup_weather":
            loc = args.get("location", "")
            try:
                client = await get_http_client()
                r = await client.get(f"https://wttr.in/{loc}", params={"format": "j1"})
                data = r.json()
                cur = data.get("current_condition", [{}])[0]
                return (f"Weather in {loc}: "
                        f"{cur.get('weatherDesc', [{}])[0].get('value', '?')}, "
                        f"{cur.get('temp_F', '?')}°F ({cur.get('temp_C', '?')}°C)")
            except Exception as e:
                return f"Could not get weather: {e}"
        if name == "search_knowledge_base":
            query = args.get("query", "")
            return await knowledge_base.query_knowledge_base(self.session.config, query, max_results=5)
        return f"Unknown tool: {name}"

    def _build_tools(self) -> list:
        config = self.session.config
        tools_config = config.get("tools") or {}

        # end_call is ALWAYS available regardless of tools_enabled flag
        result = [{
            "type": "function",
            "name": "end_call",
            "description": "Hang up and end the phone call immediately. Call this as soon as the conversation is complete.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        }]

        if not config.get("tools_enabled", False):
            return result

        builtin = tools_config.get("builtin", {})
        builtin_defs = {
            "get_current_time": ("Get the current date and time.", {}),
            "calculate": ("Evaluate a math expression.", {
                "expression": {"type": "string", "description": "Math expression"}
            }),
            "web_search": ("Search the web for information.", {
                "query": {"type": "string", "description": "Search query"}
            }),
            "lookup_weather": ("Get current weather for a location.", {
                "location": {"type": "string", "description": "City name"}
            }),
        }
        for key, (desc, props) in builtin_defs.items():
            if builtin.get(key, False):
                result.append({
                    "type": "function",
                    "name": key,
                    "description": desc,
                    "parameters": {
                        "type": "object",
                        "properties": props,
                        "required": list(props.keys()),
                    },
                })

        for wh in tools_config.get("webhooks", []):
            if not (wh.get("name") and wh.get("url")):
                continue
            params = wh.get("parameters") or {}
            # Sanitize tool name: OpenAI requires ^[a-zA-Z0-9_-]+$
            import re as _re
            safe_name = _re.sub(r'[^a-zA-Z0-9_-]', '_', wh["name"]).strip('_') or "webhook_tool"
            result.append({
                "type": "function",
                "name": safe_name,
                "description": wh.get("description", f"Call {wh['name']}"),
                "parameters": {
                    "type": "object",
                    "properties": params.get("properties", {}),
                    "required": params.get("required", []),
                },
            })

        return result


# ─── Deepgram Live Streaming STT ─────────────────────────────────


class DeepgramLiveSTT:
    """Persistent Deepgram WebSocket connection for real-time streaming STT.

    Replaces the batch HTTP transcription with a continuous WebSocket stream.
    Deepgram's server-side VAD (endpointing) fires speech_final events which
    are ~800ms faster than our local silence-frame counter.

    Usage:
        dg = DeepgramLiveSTT(api_key, "hi", "nova-3",
                             on_speech_final=self._on_dg_speech_final,
                             on_interim=self._on_dg_interim,
                             call_id=self.session.call_id)
        await dg.start()
        await dg.send_audio(pcm_8k)   # call from send_audio()
        await dg.close()              # call from pipeline.close()
    """

    WS_URL = "wss://api.deepgram.com/v1/listen"

    def __init__(
        self,
        api_key: str,
        language: str,
        model: str,
        on_speech_final,    # async () -> None
        on_interim=None,    # async (text: str) -> None — optional early trigger
        on_speech_started=None,  # async () -> None — Deepgram VAD detected speech
        call_id: str = "",
    ):
        self._api_key = api_key
        self._language = language
        self._model = model
        self._on_speech_final = on_speech_final
        self._on_interim = on_interim
        self._on_speech_started = on_speech_started
        self._call_id = call_id
        self._audio_queue: asyncio.Queue = asyncio.Queue(maxsize=300)
        self._running = False
        self._conn_task: asyncio.Task | None = None

    async def start(self) -> None:
        self._running = True
        self._conn_task = asyncio.create_task(self._connection_loop())

    async def send_audio(self, pcm_8k: bytes) -> None:
        if not self._running or not pcm_8k:
            return
        try:
            self._audio_queue.put_nowait(pcm_8k)
        except asyncio.QueueFull:
            pass  # drop if too far behind — better than blocking

    async def close(self) -> None:
        self._running = False
        if self._conn_task and not self._conn_task.done():
            self._conn_task.cancel()
            try:
                await self._conn_task
            except asyncio.CancelledError:
                pass

    # ── internals ─────────────────────────────────────────────────

    async def _connection_loop(self) -> None:
        delay = 1.0
        while self._running:
            try:
                await self._run_connection()
                delay = 1.0
            except asyncio.CancelledError:
                break
            except Exception as e:
                if self._running:
                    logger.warning(
                        f"[DG-Live:{self._call_id}] Connection lost: {e} — retry in {delay:.1f}s"
                    )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 8.0)

    async def _run_connection(self) -> None:
        try:
            import websockets as _ws
        except ImportError:
            logger.error("[DG-Live] 'websockets' not installed — streaming STT unavailable")
            self._running = False
            return

        # TASK 1: Aggressive endpointing (300ms) fires speech_final faster.
        # vad_events=true gives us SpeechStarted/UtteranceEnd events for watchdog.
        # utterance_end_ms=1000 — if no speech_final after 1s of silence, force one.
        # TASK 6: smart_format=true + numerals=true — "double 9" → "99", "zero" → "0".
        params = (
            f"encoding=linear16&sample_rate=8000&channels=1"
            f"&language={self._language}&model={self._model}"
            f"&endpointing=300"
            f"&interim_results=true"
            f"&vad_events=true"
            f"&utterance_end_ms=1000"
            f"&smart_format=true&numerals=true&filler_words=false"
        )
        url = f"{self.WS_URL}?{params}"
        headers = {"Authorization": f"Token {self._api_key}"}

        async with _ws.connect(
            url,
            additional_headers=headers,
            ping_interval=20,
            ping_timeout=10,
            close_timeout=5,
        ) as ws:
            logger.info(
                f"[DG-Live:{self._call_id}] Connected "
                f"(lang={self._language}, model={self._model})"
            )
            # Post-reconnect cooldown: suppress the first 1.5s of STT results.
            # After a reconnect, Deepgram may transcribe ambient/background audio
            # that was buffered during the connection drop. Discarding results for
            # 1.5s prevents noise from triggering a spurious LLM turn.
            self._reconnect_suppress_until = time.monotonic() + 1.5
            send_task = asyncio.create_task(self._send_loop(ws))
            recv_task = asyncio.create_task(self._recv_loop(ws))
            try:
                done, pending = await asyncio.wait(
                    [send_task, recv_task],
                    return_when=asyncio.FIRST_EXCEPTION,
                )
                for t in pending:
                    t.cancel()
                    try:
                        await t
                    except (asyncio.CancelledError, Exception):
                        pass
                # Re-raise any exception from completed tasks
                for t in done:
                    if not t.cancelled() and t.exception():
                        raise t.exception()
            except asyncio.CancelledError:
                send_task.cancel()
                recv_task.cancel()
                raise

    async def _send_loop(self, ws) -> None:
        while self._running:
            try:
                chunk = await asyncio.wait_for(self._audio_queue.get(), timeout=5.0)
                await ws.send(chunk)
            except asyncio.TimeoutError:
                # Send KeepAlive so Deepgram doesn't close the connection
                try:
                    await ws.send(json.dumps({"type": "KeepAlive"}))
                except Exception:
                    break
            except Exception as e:
                logger.debug(f"[DG-Live:{self._call_id}] Send error: {e}")
                break

    async def _recv_loop(self, ws) -> None:
        async for raw in ws:
            if not self._running:
                break
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue

            if data.get("type") == "UtteranceEnd":
                # Deepgram fires this when utterance_end_ms of silence passes
                # with no speech_final — force-fire our callback with whatever
                # transcript was last seen (stored in _last_interim).
                last = getattr(self, "_last_interim", "").strip()
                if last:
                    logger.info(f"[DG-Live:{self._call_id}] UtteranceEnd fallback: {last!r}")
                    self._last_interim = ""
                    asyncio.create_task(self._on_speech_final(last))
                continue

            if data.get("type") == "SpeechStarted":
                # Track that Deepgram's VAD detected real speech — used by STT watchdog.
                # This is the authoritative signal: only set when Deepgram itself
                # confirms speech, not just when RMS crosses a threshold.
                self._last_speech_started = time.monotonic()
                # Notify the pipeline so it can update its watchdog trigger time.
                if hasattr(self, "_on_speech_started") and self._on_speech_started:
                    asyncio.create_task(self._on_speech_started())
                continue

            if data.get("type") != "Results":
                continue

            alts = (data.get("channel") or {}).get("alternatives", [])
            transcript = (alts[0].get("transcript", "") if alts else "").strip()
            if not transcript:
                continue

            is_final = data.get("is_final", False)
            speech_final = data.get("speech_final", False)

            if speech_final:
                # Utterance complete — definitive trigger
                self._last_interim = ""  # clear — no longer needed for UtteranceEnd
                # Suppress results during post-reconnect cooldown window
                if time.monotonic() < getattr(self, "_reconnect_suppress_until", 0):
                    logger.info(f"[DG-Live:{self._call_id}] Post-reconnect suppressed: {transcript!r}")
                    continue
                logger.info(f"[DG-Live:{self._call_id}] speech_final: {transcript!r}")
                asyncio.create_task(self._on_speech_final(transcript))
            elif is_final and self._on_interim:
                # Chunk finalised but utterance still continuing.
                # Fire early LLM for any meaningful phrase (> 8 chars), not just questions.
                # This catches "mujhe 8mm ka glass chahiye" style statements too.
                if len(transcript) > 12:
                    logger.info(f"[DG-Live:{self._call_id}] early trigger (is_final): {transcript!r}")
                    asyncio.create_task(self._on_interim(transcript))
            else:
                # Store latest interim for UtteranceEnd fallback
                self._last_interim = transcript


# ─── Standard Pipeline ────────────────────────────────────────────



# ─── Filler & Backchannel Module ─────────────────────────────────────────────
#
# Feature 1 — Thinking fillers: while the LLM generates its first token, the
#   bot plays a short filler phrase ("hmm", "haan ji", etc.) so the user hears
#   something immediately instead of dead air. Language is auto-detected from
#   the conversation history.
#
# Feature 2 — Backchannel detection: when the user says a short affirmative
#   ("hmm", "aahaa", "han", "yes", "okay") we recognise it as a backchannel
#   (not a real question) and respond with a brief acknowledgement rather than
#   a full LLM turn — saves ~1.5s of latency.
# ─────────────────────────────────────────────────────────────────────────────

# Backchannel patterns — short user utterances that are NOT real questions.
# These are exact-match after lowercasing + stripping punctuation.
# Keep entries short — anything the user says that is purely an acknowledgement
# with no new information or question in it.
_BACKCHANNELS_HI = {
    "हाँ", "हा", "हां", "हान", "हम्म", "हम", "अच्छा",
    "समझ गया", "समझा", "बताओ", "बताइए", "हाँ बताओ", "ओके",
    "जी", "जी हाँ", "जी हां", "हाँ हाँ",
}
_BACKCHANNELS_EN = {
    "hmm", "mm", "mmm", "mhm", "uh huh", "uhuh",
    "i see", "go on", "go ahead", "tell me",
}
# Hinglish — common mixed-language backchannels
# NOTE: "सही है", "ठीक है", "sahi hai", "theek hai", "okay", "sure", "yes", "right"
# are intentionally excluded — they are confirmations, not backchannels.
# When a user says these after a booking/confirmation, the LLM should proceed, not wait.
_BACKCHANNELS_MULTI = _BACKCHANNELS_HI | _BACKCHANNELS_EN | {
    "haan", "han", "acha", "achha",
}

# Backchannel acknowledgement responses — short, natural, no LLM needed.
# Varied so the agent doesn't sound like a broken record.
_BC_RESPONSES_HI = [
    "जी।",
    "हाँ, बताइए।",
    "जी, बोलिए।",
    "हाँ।",
    "अच्छा।",
]
_BC_RESPONSES_EN = [
    "Sure.",
    "Go ahead.",
    "Yes?",
    "I'm listening.",
    "Of course.",
]
_BC_RESPONSES_MULTI = [
    "हाँ, बोलिए।",
    "Sure, go ahead।",
    "जी।",
    "Yes, tell me।",
    "Haan, bataiye।",
]

import random

# ── LLM filler stripper ───────────────────────────────────────────────────────
# The LLM sometimes generates its own thinking filler as the first sentence
# ("Let me check...", "Sure...", "Great!", "Okay...") before the real answer.
# Since our pipeline already plays a thinking filler separately, we strip these
# to avoid the user hearing two fillers back-to-back and a 2-second gap.
_LLM_FILLER_PREFIXES = (
    "let me check", "let me look", "sure", "great!", "great,", "okay,", "okay.",
    "of course", "certainly", "absolutely", "no problem",
    "one moment", "just a moment", "hold on",
)

def _strip_llm_filler(text: str) -> str:
    """Remove a leading LLM-generated filler sentence if present."""
    stripped = text.strip()
    lower = stripped.lower()
    for prefix in _LLM_FILLER_PREFIXES:
        if lower.startswith(prefix):
            # Only strip if it's a short standalone filler (≤ 5 words)
            # to avoid stripping real content that starts with "Sure, ..."
            first_sentence_end = -1
            for sep in (". ", "! ", "? ", ".\n", "!\n", "?\n"):
                idx = stripped.find(sep)
                if idx != -1 and (first_sentence_end == -1 or idx < first_sentence_end):
                    first_sentence_end = idx + len(sep)
            if first_sentence_end > 0:
                first_sentence = stripped[:first_sentence_end].strip()
                if len(first_sentence.split()) <= 5:
                    remainder = stripped[first_sentence_end:].strip()
                    if remainder:
                        logger.debug(f"[TTS] Stripped LLM filler: {first_sentence!r}")
                        return remainder
            break
    return stripped

def _detect_lang_from_text(text: str) -> str:
    """
    Enhanced language detection supporting 'en', 'hi', and 'multi' (Hinglish).
    
    Returns:
        - 'hi': Pure Hindi (significant Devanagari script)
        - 'multi': Hinglish (mixed Hindi-English)
        - 'en': Pure English
    """
    import re
    
    if not text or not text.strip():
        return "en"
    
    # Count Devanagari characters
    devanagari_count = sum(1 for c in text if '\u0900' <= c <= '\u097F')
    
    # Count Latin words (excluding single characters and numbers)
    latin_words = re.findall(r'\b[a-zA-Z]{2,}\b', text)
    latin_word_count = len(latin_words)
    
    # Count romanized Hindi words
    hindi_romanized = re.findall(
        r'\b(haan|han|nahi|nahin|hai|tha|chahiye|batao|karo|theek|thik|'
        r'sahi|kya|kaise|mujhe|aapko|ji|abhi|phir|acha|achha)\b',
        text.lower()
    )
    hindi_romanized_count = len(hindi_romanized)
    
    total_chars = len(text.strip())
    
    # Pure Hindi: Significant Devanagari, minimal Latin
    if devanagari_count > max(total_chars * 0.15, 3) and latin_word_count < 3:
        return "hi"
    
    # Hinglish: Mix of Devanagari and Latin, or romanized Hindi with English
    if devanagari_count > 0 and latin_word_count > 0:
        return "multi"
    
    if hindi_romanized_count >= 2 and latin_word_count > 0:
        return "multi"
    
    # Pure English: No Devanagari, no romanized Hindi indicators
    if devanagari_count == 0 and hindi_romanized_count == 0:
        return "en"
    
    # Fallback: if some Devanagari but not enough for pure Hindi
    if devanagari_count > 0:
        return "multi"
    
    return "en"


def _detect_conv_language(history: list[dict]) -> str:
    """
    Detect dominant language from recent conversation history.
    
    Analyzes last 8 turns (4 exchanges) to determine if conversation is:
    - 'en': English
    - 'hi': Hindi
    - 'multi': Hinglish (code-switching)
    
    Prioritizes recent turns over older ones.
    """
    if not history:
        return "en"
    
    # Get recent messages (last 8 turns)
    recent = [m.get("content", "") for m in history[-8:]
              if isinstance(m.get("content"), str) and m.get("content", "").strip()]
    
    if not recent:
        return "en"
    
    # Detect language for each recent turn
    lang_votes = {"en": 0, "hi": 0, "multi": 0}
    
    for i, msg in enumerate(recent):
        detected = _detect_lang_from_text(msg)
        # Weight recent messages more heavily (last message gets 2x weight)
        weight = 2 if i == len(recent) - 1 else 1
        lang_votes[detected] += weight
    
    # Determine dominant language
    # If multi (Hinglish) is detected, prefer it over pure languages
    if lang_votes["multi"] > 0:
        return "multi"
    
    # Otherwise return the language with most votes
    if lang_votes["hi"] > lang_votes["en"]:
        return "hi"
    
    return "en"

def _is_backchannel(text: str) -> bool:
    """Return True if the utterance is a pure acknowledgement with no new content.

    Guards:
    - Must be 4 words or fewer — longer utterances always go to the LLM.
    - Must be an exact match (after normalising) against the backchannel sets.
    - Any utterance containing a '?' is never a backchannel.
    """
    t = text.strip().lower().rstrip(".,!।")
    if not t or "?" in t:
        return False
    # Word-count guard — real questions/statements are longer
    if len(t.split()) > 4:
        return False
    return t in _BACKCHANNELS_MULTI


def _pick_backchannel_response(lang: str) -> str:
    """Return a random backchannel acknowledgement in the correct language.

    Never raises — falls back to English pool if lang is unrecognised.
    """
    if lang == "hi":
        pool = _BC_RESPONSES_HI
    elif lang == "multi":
        pool = _BC_RESPONSES_MULTI
    else:
        pool = _BC_RESPONSES_EN
    return random.choice(pool) if pool else "Yes?"

def _is_garbage_stt(text: str) -> bool:
    """Detect truly empty or degenerate STT output.

    Only rejects blank / single-character results. English sentences are NOT
    rejected here — Hinglish callers ask questions in English all the time
    ("what is the price?", "is this stainless steel?"). Noise filtering is
    handled downstream by _is_background_noise in _handle_transcript.
    """
    return not text or len(text.strip()) < 2


def _is_background_noise(text: str) -> bool:
    """Detect utterances that are clearly background TV/radio noise, not user speech.

    Two strategies:
    1. Pattern match for known TV/background phrases
    2. Very short single-word utterances that are common noise artifacts
       and don't make sense as standalone responses (e.g. "Maths.", "Sports.")
    """
    t = text.strip()
    if not t:
        return True

    # Pattern match for TV/radio noise
    if bool(_NOISE_RE.search(t)):
        return True

    # Single-word utterances that are clearly not directed at the agent
    # (subject nouns with no context — background conversation fragments)
    if len(t.split()) == 1:
        word = t.lower().rstrip(".,!?")
        _noise_words = {
            "maths", "math", "sports", "cricket", "football", "news",
            "music", "song", "movie", "film", "serial", "drama",
            # "hello" and "hi" intentionally excluded — they are valid re-engagement
            # signals when the user is trying to get the bot's attention after silence.
        }
        if word in _noise_words:
            return True

    return False


class StandardPipeline:
    """STT (Deepgram/Whisper) → LLM (chat completions) → TTS (ElevenLabs/OpenAI/gTTS)."""

    # TASK 2: Lower thresholds — PSTN noise sits at RMS 150-450, real speech at 500+.
    # Reducing SPEECH_RMS_THRESHOLD to 350 catches soft/distant voices without
    # triggering on background noise. SILENCE_RMS_THRESHOLD stays at 120.
    SILENCE_RMS_THRESHOLD = 100   # was 120 — PSTN noise floor is ~50-80 RMS
    SPEECH_RMS_THRESHOLD  = 300   # was 350 — catches softer/distant voices on PSTN
    SILENCE_FRAMES_END    = 6     # was 8 — 120ms silence is enough to end a short word
    MIN_SPEECH_FRAMES     = 5     # was 12 — 5×20ms=100ms catches "bye","yes","ok","no"
    MAX_UTTERANCE_FRAMES  = 400

    def __init__(self, session: "IVRCallSession"):
        self.session = session
        self.client = openai.AsyncOpenAI(api_key=OPENAI_API_KEY)
        self.history: list[dict] = []
        self._audio_buf = bytearray()
        self._silence_frames = 0
        self._speech_frames = 0
        self._total_frames = 0
        self._is_speaking = False
        self._processing = False
        self._closed = False
        self._last_rms_log = 0
        self._barge_in_frames = 0  # consecutive high-RMS frames during agent speech
        self._speech_peak_rms: float = 0.0  # highest RMS seen in current utterance
        # Time-based VAD flush: Plivo outbound calls (tracks=["inbound"]) use
        # VAD-gated streaming — silence packets are never sent, only speech.
        # Without silence frames the SILENCE_FRAMES_END counter never reaches 3,
        # so the utterance is never flushed to STT. We track the last SPEECH
        # frame time and force-flush if speech has accumulated but no new speech
        # frame has arrived for 800 ms (indicating the user stopped talking).
        # Important: we track speech frames, not all audio, so background noise
        # doesn't keep resetting the timer and preventing the flush.
        self._last_speech_frame_time: float = 0.0  # 0 = no speech seen yet
        self._vad_flush_task: asyncio.Task | None = None
        self._collecting_phone: bool = False  # extended VAD timeout during phone collection
        self._is_first_turn: bool = True  # extended VAD timeout for first user turn
        self._consecutive_empty_stt: int = 0  # count of consecutive empty STT results
        self._is_responding: bool = False  # True while LLM+TTS response is in flight
        self._is_user_speaking: bool = False  # True while user audio is actively flowing
        self._last_transcript_time: float = 0.0  # debounce: ignore transcripts within 0.5s
        self._last_llm_call_time: float = 0.0   # rate limit: minimum 0.3s between LLM calls
        self._last_barge_in_time: float = 0.0   # cooldown between barge-in triggers
        self._barge_in_start_time: float = 0.0  # when current barge-in streak started
        self._tts_start_time: float = 0.0       # when current TTS sentence started
        self._respond_lock: asyncio.Lock = asyncio.Lock()  # prevents duplicate LLM starts
        self._dg_live: DeepgramLiveSTT | None = None  # set in start() for deepgram provider
        # TASK 3: High-RMS fallback — if audio energy is high but no transcript
        # arrives within 1.5s, prompt the user to repeat.
        self._last_transcript_received: float = 0.0   # updated on every speech_final
        self._high_rms_start: float = 0.0             # when sustained high-RMS began
        # TASK 7: _dg_speech_started_time is set ONLY when Deepgram fires SpeechStarted.
        # This is the authoritative "user is speaking" signal for the watchdog —
        # much more reliable than RMS thresholds on PSTN audio.
        self._dg_speech_started_time: float = 0.0
        # TASK 5: Audio send buffer — accumulate ~160ms (8 × 20ms chunks) before
        # sending to Deepgram. Avoids fragmented 20ms packets that confuse VAD.
        self._dg_send_buf: bytearray = bytearray()
        self._dg_send_chunks: int = 0
        _DG_SEND_BATCH = 8   # 8 × 20ms = 160ms per Deepgram send
        self._DG_SEND_BATCH = _DG_SEND_BATCH
        # TASK 7: STT watchdog task handle
        self._stt_watchdog_task: asyncio.Task | None = None
        self._last_user_input: str = ""   # dedup: skip identical consecutive transcripts
        self._last_grace_drop_time: float = 0.0   # last time a transcript was grace-dropped
        self._last_high_rms_time: float = 0.0    # last time RMS > 2× speech threshold (clear speech, not PSTN noise)
        self._pending_grace_text: str = ""         # grace-dropped text scheduled for retry
        self._grace_drop_count: int = 0            # per-call counter; grep "grace-drop #" to see volume

        # ── Filler dedup state — reset per pipeline instance (i.e. per call).
        # Prevents the same filler/opener/retry phrase repeating back-to-back.
        self._last_thinking_filler: str | None = None   # thinking filler before LLM
        self._last_response_filler: str | None = None   # soft-start opener on first sentence
        self._last_retry_prompt: str | None = None      # empty-STT retry phrase

        # ── Confirmation repeat guard
        self._last_confirmation_hash: str | None = None
        self._confirmation_repeat_count: int = 0
        self._MAX_CONFIRMATION_REPEATS: int = 2
        # Truncate second sentence after details_sent fires (prevents "कुछ और जानना है?" loop)
        self._truncate_after_details_sent: bool = False

        # KB context for the current turn — set in _handle_transcript, consumed
        # in _llm_stream_and_synthesize, then cleared.  Never added to self.history
        # so stale retrieval from a previous query cannot drift into future turns.
        self._current_kb_ctx: str | None = None

        # Bot repetition circuit breaker — detects when the bot loops on the same response.
        # _last_bot_prefix stores normalized first 50 chars of the last assistant response.
        # If the next response matches (exact or fuzzy ≥70% token overlap), _bot_repeat_count increments.
        # When >= 2, _build_state_reminder injects a mandatory recovery directive.
        # Also tracks short acknowledgment phrases ("samajh gaya", "okay", etc.) to catch
        # soft loops where the exact text varies but the semantic content is identical.
        self._bot_repeat_count: int = 0
        self._last_bot_prefix: str = ""
        self._recent_bot_short_phrases: list[str] = []  # last 6 short (≤4 word) bot utterances

        # Post-question extended VAD — set True when agent's last response ended with "?".
        # Cleared on the next user transcript.  Used by _vad_silence_watchdog to give
        # the user extra time to think before flushing their partial speech.
        self._agent_asked_question: bool = False
        # Qualification injection counter — tracks how many turns we've asked for
        # material/thickness so the wording-variation hint kicks in after the 1st ask.
        self._qual_inject_count: int = 0

        # ── Conversation state — lightweight flags the pipeline tracks itself.
        # Only active when the agent config has "track_phone_collection": true.
        # This avoids injecting sales-specific state into booking/support agents.
        _track = bool(self.session.config.get("track_phone_collection", False))
        self._track_phone_collection: bool = _track
        self._conv_state = {
            "number_collected": False,   # True once user has spoken their number
            "number_refused": False,     # True once user explicitly refused to give number
            "number_invalid": False,     # True when last spoken number failed validation
            "details_sent": False,       # True once agent confirmed sending details
            "call_ended": False,         # True once end_call has been invoked
            "confirmed_material": None,  # Material user confirmed (MS/SS/aluminium etc.)
            "confirmed_thickness": None, # Thickness user stated (e.g. "2mm", "20mm")
            "reuse_scenario": False,     # True when user mentions an existing machine to reuse
            "escalation_requested": False,  # True once user explicitly asked for human agent
            "trust_concern_raised": False,  # True once user raised fraud/scam/fake concern
            "callback_requested": None,     # Stores extracted time string when user asks for callback
            "callback_time_known": False,   # True when an explicit time was extracted (not just full text)
            "exit_requested": False,        # True when user says bye/goodbye/alvida — force end_call
            "number_just_collected": False, # One-turn flag: set when number captured this turn, cleared next
            "number_invalid_count": 0,      # How many times user gave an invalid number — max 3 then give up
            "conv_stage": "qualifying",     # qualifying → recommending → collecting → closing
        }

        # Digit accumulator — collects fragments across multiple STT turns when
        # the user speaks their number in chunks ("Double 9... 53... 0487").
        # Resets if > 4s between chunks (user started over) or on collection complete.
        self._digit_accumulator: str = ""
        self._digit_acc_timeout: float = 0.0

    async def start(self) -> None:
        # Build system prompt — use prompt_builder if available, else raw config value.
        try:
            from prompt_builder import build_prompt
            sys_prompt = build_prompt(self.session.config, channel="phone")
        except ImportError:
            sys_prompt = self.session.config.get("system_prompt", "You are a helpful voice AI assistant.")
        if isinstance(sys_prompt, list):
            sys_prompt = "\n".join(sys_prompt)

        # prompt_builder wraps the user's system_prompt with a minimal
        # voice-channel preamble (markdown/tool-call hygiene) plus optional
        # language lock, goal, and opt-in rule flags. Domain behaviour lives
        # entirely in the agent's own system_prompt — do not append extra
        # rules here, they would contradict the user prompt.
        self.history = [{"role": "system", "content": sys_prompt}]

        # ── Deepgram Live Streaming STT ────────────────────────────────────
        stt_provider = self.session.config.get("stt_provider", "openai")
        deepgram_key = os.getenv("DEEPGRAM_API_KEY", "")
        if stt_provider == "deepgram" and deepgram_key:
            _raw_lang = self.session.config.get("stt_language", "hi")
            _is_multi = _raw_lang == "multi"
            dg_lang = "hi" if _is_multi else _raw_lang
            stt_model = self.session.config.get("stt_model", "nova-2-phonecall")
            dg_model = "nova-3" if (_is_multi or stt_model == "nova-2-phonecall") else stt_model
            self._dg_live = DeepgramLiveSTT(
                api_key=deepgram_key,
                language=dg_lang,
                model=dg_model,
                on_speech_final=self._on_dg_speech_final,
                on_interim=None,  # disabled — only speech_final triggers response
                on_speech_started=self._on_dg_speech_started,
                call_id=self.session.call_id,
            )
            await self._dg_live.start()
            logger.info(
                f"[Standard:{self.session.call_id}] Deepgram Live STT started "
                f"(lang={dg_lang}, model={dg_model})"
            )
            # TASK 7: Start STT watchdog for Deepgram path
            self._stt_watchdog_task = asyncio.create_task(self._stt_watchdog())
        # ──────────────────────────────────────────────────────────────────

        # VAD watchdog only needed for batch STT (OpenAI/Whisper) path
        if not self._dg_live:
            self._vad_flush_task = asyncio.create_task(self._vad_silence_watchdog())

    async def _vad_silence_watchdog(self) -> None:
        """Force-flush accumulated speech if no new speech frame arrives for 800 ms.

        Required for Plivo outbound calls: Plivo sends VAD-gated audio only
        (no silence frames), so SILENCE_FRAMES_END never triggers naturally.
        We track the last time a speech-energy frame arrived. Once 800 ms pass
        with no new speech frame, we treat it as end-of-utterance and flush.

        Using speech-frame time (not all-audio time) means background noise
        packets do NOT reset the timer — only real speech resets it.
        """
        while True:
            await asyncio.sleep(0.15)
            if self._collecting_phone and self._track_phone_collection:
                VAD_FLUSH_TIMEOUT = 2.5  # extra time for digit dictation
            elif self._is_first_turn:
                VAD_FLUSH_TIMEOUT = 2.0  # first greeting response
            elif self._agent_asked_question:
                VAD_FLUSH_TIMEOUT = 2.0  # user thinking after a question
            else:
                VAD_FLUSH_TIMEOUT = 1.5  # normal turns (was 1.0 — too aggressive)
            min_frames = self.MIN_SPEECH_FRAMES if self._speech_peak_rms >= 600 else self.MIN_SPEECH_FRAMES + 3
            if (
                self._is_speaking
                and not self._processing
                and not self.session.is_agent_speaking
                and self._speech_frames >= min_frames
                and self._last_speech_frame_time > 0
                and (time.monotonic() - self._last_speech_frame_time) >= VAD_FLUSH_TIMEOUT
            ):
                logger.info(
                    f"[Standard:{self.session.call_id}] VAD flush: "
                    f"{self._speech_frames} frames, timeout={VAD_FLUSH_TIMEOUT}s, "
                    f"peak_rms={self._speech_peak_rms:.0f}"
                )
                peak_rms = self._speech_peak_rms  # capture before reset zeroes it
                audio = bytes(self._audio_buf)
                self._reset_vad()
                self._processing = True
                asyncio.create_task(self._process_utterance(audio, peak_rms))

    async def close(self) -> None:
        self._closed = True
        if self._vad_flush_task and not self._vad_flush_task.done():
            self._vad_flush_task.cancel()
        if self._stt_watchdog_task and not self._stt_watchdog_task.done():
            self._stt_watchdog_task.cancel()
        if self._dg_live:
            await self._dg_live.close()

    async def say(self, text: str) -> None:
        """Speak a short phrase directly — used by silence watchdog for mid-silence prompts."""
        if not self.session._cancel_tts.is_set() and not self.session.is_agent_speaking:
            await self._synthesize(text)

    # ── Deepgram Live callbacks ────────────────────────────────────

    async def _stt_watchdog(self) -> None:
        """STT watchdog — fires if SpeechStarted arrived but speech_final never came.

        The watchdog previously fired during normal TTS playback because
        _dg_speech_started_time was never set. Now it only triggers when:
          - Deepgram fired SpeechStarted (_dg_speech_started_time > 0)
          - No speech_final received since then (last_transcript < start_time)
          - Agent is NOT speaking (so we're not in TTS playback)
          - Not already processing a transcript
          - 5s have elapsed since SpeechStarted (increased from 3s — natural speech
            can easily run 3-5s without a Deepgram speech_final)
          - User audio has been quiet for 1.5s (if speech energy is still arriving,
            the user is still speaking — don't interrupt them mid-sentence)
          - At least 1.5s since TTS ended (echo/barge-in grace window)
        When it fires, it synthesizes a natural re-prompt and resets the gate.
        """
        while True:
            await asyncio.sleep(0.5)
            if self._closed:
                break
            started = self._dg_speech_started_time
            _now = time.monotonic()
            # Don't fire if user spoke audio recently — may still be mid-utterance
            _silence_since_speech = _now - max(
                self.session._last_user_speech_time, 0.0
            )
            if (
                started > 0
                and not self.session.is_agent_speaking
                and not self._processing
                and not self._is_responding                               # don't fire while LLM is generating a response
                and self._last_transcript_received < started
                and (_now - started) >= 5.0                               # was 3.0 — too short for natural speech
                and (_now - self.session._agent_speech_end_time) > 1.5   # echo grace after TTS ends
                and (_now - self._last_barge_in_time) > 2.0              # grace after barge-in cancels TTS
                and _silence_since_speech > 1.5                           # user has gone quiet — not mid-sentence
                and (_now - self._last_grace_drop_time) > 3.0            # a real utterance was heard recently; don't say "couldn't hear"
                and (_now - self._last_high_rms_time) > 2.0              # no clear speech audio in last 2s — avoids false "can't hear" when audio is arriving
            ):
                logger.warning(
                    f"[Standard:{self.session.call_id}] STT watchdog: "
                    f"SpeechStarted {time.monotonic() - started:.1f}s ago but no speech_final — re-prompting"
                )
                self._dg_speech_started_time = 0.0  # reset gate before synthesizing
                lang = _detect_conv_language(self.history) if self.history else "en"
                re_prompt = (
                    "माफ़ करें, आपकी आवाज़ नहीं सुन पाया। क्या आप दोबारा बोल सकते हैं?"
                    if lang in ("hi", "multi")
                    else "Sorry, I didn't catch that. Could you please repeat?"
                )
                await self.say(re_prompt)

    async def _on_dg_speech_started(self) -> None:
        """Called by DeepgramLiveSTT when Deepgram's VAD fires SpeechStarted.

        This is the primary interrupt path for the Deepgram STT route — more
        reliable than RMS-based barge-in because Deepgram has already confirmed
        the audio is real speech, not echo or background noise.
        Cancels in-progress TTS immediately so the bot yields to the user.
        """
        self._is_user_speaking = True
        _now = time.monotonic()
        self.session._last_user_speech_time = _now
        # Set the watchdog gate — cleared when speech_final arrives or watchdog fires
        self._dg_speech_started_time = _now
        # Do NOT cancel TTS if call is already ending — the goodbye/callback
        # confirmation audio must play fully before the line is disconnected.
        if self._conv_state.get("call_ended"):
            return
        if self.session.is_agent_speaking:
            logger.info(f"[Standard:{self.session.call_id}] SpeechStarted → yielding to user (cancelling TTS)")
            self.session._cancel_tts.set()
            await self.session._send_clear()
            self.session.is_agent_speaking = False
            self._is_responding = False
            self._barge_in_frames = 0
            self._barge_in_start_time = 0.0
            self._last_barge_in_time = _now  # watchdog: don't re-fire immediately after barge-in

    async def _on_dg_speech_final(self, text: str) -> None:
        """Called by DeepgramLiveSTT when an utterance is complete (speech_final=true).

        This replaces the batch STT → _process_utterance path.  Deepgram's
        server-side endpointing (~800ms) is faster than our local VAD (~2.5s).
        """
        self._last_transcript_received = time.monotonic()  # TASK 7: reset watchdog
        self._high_rms_start = 0.0                         # TASK 3: reset fallback timer
        self._dg_speech_started_time = 0.0                 # TASK 7: clear speech-started gate
        # A speech_final from Deepgram is definitive proof the user was speaking.
        # Update the session silence watchdog clock so it doesn't falsely fire
        # mid-speech when RMS is low (soft voice, PSTN compression, etc.).
        self.session._last_user_speech_time = time.monotonic()
        await self._handle_transcript(text, source="deepgram-live")

    async def _on_dg_interim(self, text: str) -> None:
        """Optional early LLM trigger for is_final chunks ending in '?'.

        Only fires if _is_responding is False — the _handle_transcript guard
        prevents duplicate responses if speech_final arrives shortly after.
        """
        if self._is_responding:
            return
        logger.info(f"[Standard:{self.session.call_id}] Early trigger (interim?): {text!r}")
        await self._handle_transcript(text, source="deepgram-interim")

    def _build_state_reminder(self) -> str:
        """Minimal state facts injected before every LLM turn.
        Only injects phone-collection state when track_phone_collection is enabled.
        Language-aware — frustration/farewell hints match the conversation language.
        """
        s = self._conv_state
        lang = _detect_conv_language(self.history)
        _stage = s.get("conv_stage", "qualifying")
        lines: list[str] = [f"[CALL STATE — stage: {_stage}]"]
        if s.get("call_ended"):
            lines.append("- Call ended.")
            return "\n".join(lines)

        # Exit intent — CRITICAL: user said bye/goodbye/alvida. Override everything.
        if s.get("exit_requested"):
            _farewell_ex = "धन्यवाद, अलविदा!" if lang in ("hi", "multi") else "Thank you, goodbye!"
            lines.append(
                f"- CRITICAL: User has said goodbye/bye/alvida — they are ending the call. "
                f"Say ONE short farewell (e.g. '{_farewell_ex}') then IMMEDIATELY call end_call. "
                "Do NOT ask any question. Do NOT mention material, thickness, or phone number. "
                "Do NOT continue the conversation. Just farewell + end_call."
            )
            return "\n".join(lines)

        # Escalation — highest priority after exit
        if s.get("escalation_requested"):
            lines.append(
                "- CRITICAL: User has explicitly requested to speak to a human agent. "
                "You MUST call transfer_call(reason='human_requested') RIGHT NOW. "
                "Do NOT continue the sales pitch. Do NOT ask for a phone number. "
                "Say one short acknowledgement like 'जी, मैं आपको हमारे एजेंट से connect कर रहा हूँ' "
                "then immediately call transfer_call."
            )
            return "\n".join(lines)

        # Trust/fraud concern — second highest priority after escalation
        if s.get("trust_concern_raised"):
            lines.append(
                "- IMPORTANT: User has raised a fraud or trust concern. "
                "You MUST address this directly FIRST before anything else. "
                "Reassure them: mention that the company is registered/verified, "
                "give one concrete trust signal (e.g. GST number, years in business, "
                "known clients, or physical office location if available in KB context). "
                "Only continue the conversation after the user's concern is addressed. "
                "Do NOT ask for the phone number while this concern is unresolved."
            )

        # Callback confirmation — ensure time/date is echoed back explicitly.
        # Early-return after injecting these messages so qualification gates (material/
        # thickness unknown) do NOT override the callback flow and cause the bot to
        # ignore the user's exit request and keep asking product questions.
        if s.get("callback_requested"):
            _cb_time = s["callback_requested"]
            if s.get("callback_time_known"):
                lines.append(
                    f"- User has requested a callback at: '{_cb_time}'. "
                    "You MUST repeat the exact time/date back to confirm, e.g.: "
                    f"'ठीक है, मैं आपको {_cb_time} call करूंगा — ध्यान रखूंगा।' "
                    "Do NOT just say 'okay' — explicitly restate the time so the user knows it was noted. "
                    "Then say a brief farewell and call end_call. "
                    "Do NOT ask about material, thickness, or phone number — the user is ending the call."
                )
                return "\n".join(lines)  # stop here — no qualification gates after a confirmed callback
            else:
                lines.append(
                    "- User indicated they are busy or asked for a callback but did NOT give a specific time. "
                    "Your ONLY next action is to ask: 'ठीक है Sir, कब call करूं? कौन सा time सही रहेगा?' "
                    "Do NOT proceed or ask for a phone number — wait for the user to specify a time."
                )
                return "\n".join(lines)  # stop here — no qualification gates while waiting for callback time

        # Phone collection state — only for agents that opted in
        if self._track_phone_collection:
            if s.get("number_just_collected"):
                # Extract the digit string from the most recent user message for read-back
                _last_user_text = next(
                    (m["content"] for m in reversed(self.history) if m.get("role") == "user" and m.get("content")),
                    "",
                )
                _digits_readback = "".join(c for c in _last_user_text if c.isdigit())[:12]
                _rb_fmt = f"{_digits_readback[:5]} {_digits_readback[5:]}" if len(_digits_readback) >= 10 else _digits_readback
                lines.append(
                    f"- User JUST gave their phone number this turn. "
                    f"IMMEDIATELY read it back to confirm: 'आपका नंबर {_rb_fmt} है, सही है?' "
                    "Wait for their yes/okay before saying you will send details. "
                    "Do NOT skip the read-back — this is the most important step for trust."
                )
            elif s.get("number_collected"):
                lines.append(
                    "- Phone number already collected and confirmed. "
                    "Say you will send the details on WhatsApp, then ask ONCE: 'कुछ और जानना है?' "
                    "If user says no / ठीक है / okay → say goodbye and call end_call. "
                    "Do NOT repeat 'कुछ और जानना है?' if already asked once this call."
                )
            if s.get("number_refused"):
                lines.append(
                    "- User explicitly refused to share their number. Do NOT ask again. "
                    "Say: 'कोई बात नहीं, आप हमें WhatsApp पर मैसेज कर सकते हैं' then call end_call."
                )
            if s.get("number_invalid"):
                _inv_count = s.get("number_invalid_count", 1)
                if _inv_count >= 2:
                    lines.append(
                        "- The user has given an invalid number more than once. "
                        "Ask them to say each digit individually and slowly: "
                        "'कोई बात नहीं, क्या आप एक-एक नंबर बोल सकते हैं? जैसे — 9, 8, 7...'"
                    )
                else:
                    lines.append(
                        "- The number the user just gave was not a valid 10-digit mobile number. "
                        "Politely ask them to repeat it clearly: "
                        "'माफ़ करें, क्या आप अपना 10 अंकों का मोबाइल नंबर दोबारा बोल सकते हैं?'"
                    )
            # Only inject the "not yet collected" warning when the agent has already
            # tried to send details without having the number — not proactively every turn.
            if s.get("details_sent") and not s.get("number_collected"):
                lines.append("- You said you would send details but do NOT have the number yet. Ask for it once, naturally.")

        # ── Confirmed context — ALWAYS inject first so the LLM never forgets ────
        # Placed before all gates so corrections and confirmations are visible
        # regardless of which gate fires next.
        if s.get("confirmed_material"):
            mat = s["confirmed_material"]
            if "," in mat:
                lines.append(
                    f"- Confirmed materials: {mat}. "
                    "Address ALL of them — do NOT narrow to just one."
                )
            else:
                lines.append(
                    f"- Confirmed material: {mat}. "
                    "Do NOT revert to any earlier material."
                )
        if s.get("confirmed_thickness"):
            lines.append(
                f"- Confirmed thickness: {s['confirmed_thickness']}. "
                "User already stated this — do NOT ask again."
            )

        # ── Comparison/explanation query — always answer directly ─────────────
        _last_user_msg = next(
            (m["content"] for m in reversed(self.history)
             if m.get("role") == "user" and m.get("content")),
            "",
        ).lower()
        _comparison_signals = [
            "kyun nahi", "kyu nahi", "kyun nahin",
            "vs ", " vs", "versus", "difference", "better than", "compared",
            "limitation", "drawback", "disadvantage", "problem with",
            "why not", "why can't", "explain",
            "क्यों नहीं", "समझाइए", "समझाओ",
        ]
        if any(sig in _last_user_msg for sig in _comparison_signals):
            lines.append(
                "- STAGE: User asked a comparison/explanation question. "
                "Answer it directly in 1-2 sentences. Do NOT push to WhatsApp. "
                "Do NOT ask for material, thickness, or phone number until this is answered."
            )
            return "\n".join(lines)  # user intent takes priority over any gate

        # ── Query-pending gate — EARLY RETURN before qualification ────────────
        # If the user has open questions (price, warranty, process, etc.) in the
        # last 3 turns, answer them FIRST. Do NOT inject qualification directives
        # while the user is mid-question — it causes the bot to ignore questions.
        if self._track_phone_collection and not s.get("number_collected") and not s.get("number_refused"):
            _recent_user_msgs = [
                m["content"] for m in self.history[-10:]
                if m.get("role") == "user" and m.get("content")
            ][-3:]
            _combined_recent = " ".join(_recent_user_msgs).lower()
            _question_signals = [
                "?",
                "kya", "kaisa", "kaise", "kyun", "kab", "kitna", "kitni", "kaun",
                "क्या", "कैसे", "कैसा", "क्यों", "कब", "कितना", "कितनी", "कौन",
                "बताइए", "बताओ", "समझाइए", "बताना", "बताए",
                "price", "cost", "rate", "warranty", "guarantee",
                "kitne ka", "kitni ki", "kitna hai", "kitni hai",
                "how much", "how long", "how many", "what is", "tell me",
            ]
            if any(sig in _combined_recent for sig in _question_signals):
                lines.append(
                    "- STAGE: User has pending questions. Answer them COMPLETELY first. "
                    "Do NOT ask for material, thickness, or phone number until all questions are fully answered. "
                    "Finish the answer, STOP, and wait for the user's reaction."
                )
                return "\n".join(lines)  # skip all gates below — answer the question first

            # Minimum-turn guard — don't push for number before at least 2 exchanges
            _user_turn_count = sum(1 for m in self.history if m.get("role") == "user")
            _min_turns = self.session.config.get("min_turns_before_number", 2)
            if _user_turn_count < _min_turns:
                lines.append(
                    f"- Only {_user_turn_count} user turn(s) so far. "
                    "Do NOT ask for the phone number yet — complete the discovery first."
                )

            # Multi-material guard
            _mat = s.get("confirmed_material", "")
            if _mat and "," in _mat:
                _asst_recent = " ".join(
                    m.get("content", "") for m in self.history[-6:]
                    if m.get("role") == "assistant" and m.get("content")
                ).lower()
                _mat_short_keys = {
                    "stainless steel (ss)": ["stainless", " ss "],
                    "mild steel (ms)": ["mild steel", " ms "],
                    "aluminium": ["aluminium", "aluminum"],
                    "gold": ["gold"], "silver": ["silver"],
                    "copper": ["copper"], "iron": ["iron"],
                }
                _unaddressed = []
                for _m in _mat.split(","):
                    _m_key = _m.strip().lower()
                    _keys = _mat_short_keys.get(_m_key, [_m_key])
                    if not any(k in _asst_recent for k in _keys):
                        _unaddressed.append(_m.strip())
                if _unaddressed:
                    lines.append(
                        f"- Address these materials FIRST before asking for the number: {', '.join(_unaddressed)}."
                    )

            # Qualification gate — max 3 attempts then give up and let the LLM
            # handle it conversationally. Beyond 3 asks the user is either not
            # listening or the value is being captured under a different pattern.
            _MAX_QUAL = 3
            _has_mat = bool(s.get("confirmed_material"))
            _has_thick = bool(s.get("confirmed_thickness"))
            _qual_count = getattr(self, "_qual_inject_count", 0)
            if not _has_mat and _qual_count < _MAX_QUAL:
                self._qual_inject_count = _qual_count + 1
                _mat_hint = (
                    "Ask what material they are cutting (vary your wording each time)."
                    if _qual_count >= 1
                    else "Ask what material they need to cut."
                )
                lines.append(
                    f"- QUALIFICATION: Material unknown (attempt {_qual_count + 1}/{_MAX_QUAL}). "
                    f"{_mat_hint} Do NOT ask for the phone number before this is answered."
                )
            elif not _has_thick and _qual_count < _MAX_QUAL:
                self._qual_inject_count = _qual_count + 1
                _thick_hint = (
                    "Ask the sheet thickness (vary your wording each time)."
                    if _qual_count >= 1
                    else "Ask the sheet thickness in mm."
                )
                lines.append(
                    f"- QUALIFICATION: Thickness unknown (attempt {_qual_count + 1}/{_MAX_QUAL}). "
                    f"{_thick_hint} Do NOT ask for the phone number before this is answered."
                )
            elif _has_mat and _has_thick:
                self._qual_inject_count = 0
                lines.append(
                    f"- STAGE: Qualification complete (material={s['confirmed_material']}, "
                    f"thickness={s['confirmed_thickness']}). "
                    "Give a concise recommendation, then ask for the phone number naturally."
                )

        # Reuse / existing-machine advisory directive
        if s.get("reuse_scenario") and s.get("confirmed_material"):
            lines.append(
                "- CONSULTATIVE ALERT: User has an existing machine they want to reuse. "
                "Before asking for the phone number, give a direct comparison: explain whether "
                "their existing machine (oxyfuel/plasma) can handle the current job, "
                "and why the recommended machine is better or different for this material/thickness. "
                "Be specific — don't just say 'laser is better'. Give one concrete reason "
                "(e.g. 'Oxyfuel oxidizes copper, laser gives clean cut'). "
                "This is the user's key decision point — answer it before pushing to WhatsApp."
            )

        # Frustration detection — language-matched keywords
        user_msgs = " ".join(
            m.get("content", "") for m in self.history[-4:] if m.get("role") == "user"
        ).lower()
        _frustration_hi = ["already", "bata chuka", "bataya", "kitni baar", "bata diya", "phir se",
                           "baar baar", "dobara mat", "pehle bata", "पहले बता", "बार बार"]
        _frustration_en = ["already told", "said that", "stop asking", "asked before",
                           "how many times", "i already", "told you"]
        _frustration_kws = _frustration_hi if lang in ("hi", "multi") else _frustration_en
        if any(w in user_msgs for w in _frustration_kws):
            lines.append("- User frustrated about repetition. Do not ask again.")

        # Bot repetition loop recovery — fires when bot has sent same opening 2+ times in a row
        if self._bot_repeat_count >= 2:
            lines.append(
                "- CRITICAL: You are stuck in a repetition loop — your last responses were identical. "
                "Do NOT say the same thing again. Acknowledge the confusion briefly and ask one simple "
                "open question to reset: 'माफ़ करें, क्या आप दोबारा बता सकते हैं?' or 'Sorry, could you repeat that?'"
            )

        # Farewell guard — language-matched
        if lang in ("hi", "multi"):
            lines.append("- Only call end_call after an explicit farewell: 'bye', 'theek hai', 'alvida', 'dhanyawad', 'shukriya'. A simple 'हां जी', 'okay', 'haan' is NOT a farewell.")
        else:
            lines.append("- Only call end_call after an explicit farewell: 'bye', 'goodbye', 'thank you', 'that's all'. A simple 'yes', 'okay', 'sure' is NOT a farewell.")
        return "\n".join(lines)

    def _classify_intents(self, text: str) -> dict:
        """Classify user intent from a single transcript turn.

        Returns a dict of _conv_state fields to update. Only detected intents
        are included — callers merge the result into _conv_state.
        Centralises all keyword-based intent detection so each keyword list
        lives in exactly one place. Called once per transcript.
        """
        tl = text.strip().lower()
        lang = _detect_conv_language(self.history)
        result: dict = {}

        # ── Escalation ────────────────────────────────────────────────────────
        if not self._conv_state.get("escalation_requested"):
            _esc_kws = [
                "human chahiye", "insaan se baat", "real person", "agent se baat",
                "manager se baat", "manager chahiye", "representative se baat",
                "kisi insaan", "aadmi se baat", "banda se baat",
                "transfer karo", "transfer kar do", "transfer kijiye",
                "human agent", "live agent", "customer care",
                "इंसान से बात", "मानव से बात", "एजेंट से बात", "मैनेजर से बात",
                "असली इंसान", "इंसान चाहिए", "मानव चाहिए",
                "speak to human", "talk to human", "talk to a person",
                "speak to a person", "connect to human", "want a human",
                "get me a human", "real agent", "live person",
            ]
            if any(kw in tl for kw in _esc_kws):
                result["escalation_requested"] = True

        # ── Trust / fraud concern ─────────────────────────────────────────────
        if not self._conv_state.get("trust_concern_raised"):
            _trust_kws = [
                "fraud", "scam", "fake", "dhoka", "thagi", "thag", "nakli",
                "asli hai", "real hai", "genuine hai", "sach bata",
                "trust nahi", "bharosa nahi", "vishwas nahi",
                "jhooth", "jhooth bol", "cheat", "loot", "loot rahe",
                "galat company", "company kaisi", "verified", "registered",
                "फ्रॉड", "धोखा", "ठगी", "नकली", "असली", "विश्वास नहीं",
                "भरोसा नहीं", "झूठ", "लूट",
                "is this fraud", "is this fake", "are you real",
                "not trustworthy", "not legitimate", "how do i know",
                "verify your company", "real company",
            ]
            if any(kw in tl for kw in _trust_kws):
                result["trust_concern_raised"] = True

        # ── Callback request ──────────────────────────────────────────────────
        if not self._conv_state.get("callback_requested"):
            _cb_kws = [
                "call back", "callback", "baad mein call", "baad mein baat",
                "baad mein karo", "baad call karna", "kal call", "kal karna",
                "thodi der baad", "free hoga", "free ho jaunga", "free ho jaungi",
                "abhi busy", "busy hoon", "busy hai", "busy ho", "busy hun",
                "busy hu", "busy tha", "busy thi", "busy hoo", "busy",
                "call me", "call karo", "phone karo", "ring karo",
                "call tomorrow", "tomorrow call", "call me tomorrow",
                "call after", "call later", "call me later",
                "kal subah", "kal shaam", "kal dopahar", "kal raat",
                "kal baat", "kal milte", "baad mein",
                "बाद में", "कल call", "कल करना", "थोड़ी देर बाद",
                "अभी busy", "busy हूं", "busy हूँ",
            ]
            if any(kw in tl for kw in _cb_kws):
                _time_patterns = [
                    r'\d{1,2}\s*(?:baje|bajke|pm|am|PM|AM|बजे|बजे के बाद)',
                    r'(?:kal|parso|agle hafte|shaam|subah|dopahar|raat)',
                    r'(?:tomorrow|day after|next week|evening|morning|afternoon|night)',
                    r'after\s+\d{1,2}',
                    r'\d{1,2}\s*(?:minute|ghante|hour|घंटे|मिनट)',
                ]
                _time_found = None
                for pat in _time_patterns:
                    m = re.search(pat, tl, re.IGNORECASE)
                    if m:
                        _time_found = m.group(0).strip()
                        break
                result["callback_requested"] = _time_found or text.strip()
                result["callback_time_known"] = bool(_time_found)

        # ── Exit intent ───────────────────────────────────────────────────────
        if not self._conv_state.get("exit_requested") and not self._conv_state.get("call_ended"):
            _exit_kws = [
                "bye", "bye bye", "goodbye", "good bye",
                "alvida", "अलविदा", "alvida ji",
                "dhanyawad", "धन्यवाद", "shukriya", "शुक्रिया",
                "theek hai bye", "ठीक है bye", "ठीक है बाय",
                "ok bye", "okay bye", "chal bye", "chalo bye",
                "band karo call", "call khatam", "call band karo",
                "baad mein dekhte", "baad mein karunga", "baad mein karungi",
                "rakhta hoon", "rakhti hoon", "rakhtaa hoon",
                "phone rakh", "call rakh",
            ]
            _exit_words = tl.rstrip(".,!।?").split()
            if len(_exit_words) <= 5 and any(
                tl.rstrip(".,!।?") == kw or tl.rstrip(".,!।?").startswith(kw)
                for kw in _exit_kws
            ):
                result["exit_requested"] = True

            # Hang-up phrases — longer utterances containing these anywhere
            if not result.get("exit_requested"):
                _hangup_phrases = [
                    "hang up", "hangup", "hang-up",
                    "call hang up", "call ko hang", "call cut karo", "call cut kar",
                    "call band kar", "band karo call", "call khatam kar",
                    "phone rakh do", "rakh do phone", "phone band kar",
                    "call rakho", "call rakh do",
                ]
                if any(ph in tl for ph in _hangup_phrases):
                    result["exit_requested"] = True

        return result

    async def _retry_grace_transcript(self, text: str, retry_delay: float) -> None:
        """Re-submit a grace-dropped transcript after the grace window expires.

        Called via asyncio.ensure_future so the caller returns immediately.
        Aborts if a newer transcript has already superseded this one.
        """
        await asyncio.sleep(max(0.0, retry_delay))
        if self._pending_grace_text != text:
            return  # a newer transcript processed successfully — discard this retry
        self._pending_grace_text = ""
        logger.info(f"[Standard:{self.session.call_id}] Grace retry: reprocessing held transcript: {text!r}")
        await self._handle_transcript(text, source="grace-retry")

    async def _handle_transcript(self, text: str, source: str = "stt") -> None:
        """Common post-STT handler: KB injection → backchannel → LLM → TTS.

        Called from both the batch STT path (_process_utterance_inner) and
        the streaming STT path (_on_dg_speech_final / _on_dg_interim).
        """
        if getattr(self.session, '_dtmf_mode', False):
            return

        # Don't process new input if the session is already shutting down.
        if not getattr(self.session, '_running', True):
            return

        # Drop any transcript that arrives after end_call has been invoked —
        # prevents a late STT result from triggering a second goodbye response.
        if self._conv_state.get("call_ended"):
            logger.info(f"[Standard:{self.session.call_id}] Dropping transcript — call already ended: {text!r}")
            return

        text = normalize_stt_phone_text(text.strip())
        if not text:
            return

        # Filter background TV/radio noise before any processing
        if _is_background_noise(text):
            logger.info(f"[Standard:{self.session.call_id}] Background noise filtered: {text!r}")
            return

        # Dedup: skip if this is the same as the last user input (STT repeat artifact).
        # NOTE: _last_user_input is set AFTER the grace check, not here — otherwise a
        # grace-dropped transcript writes _last_user_input and its own retry gets eaten
        # by this guard (the retry arrives with identical text and looks like a duplicate).
        if text == self._last_user_input and self._last_user_input and source != "grace-retry":
            logger.info(f"[Standard:{self.session.call_id}] Skipping duplicate input: {text!r}")
            return

        # Debounce: if another transcript (interim or final) already triggered
        # a response within the last 0.8s, drop this one — it's a near-duplicate.
        # Prevents the race where interim fires at t=0 and speech_final at t=0.3s,
        # both passing the _is_responding=False guard before either sets it True.
        now = time.monotonic()
        if now - self._last_transcript_time < 0.5 and self._is_responding:
            logger.info(
                f"[Standard:{self.session.call_id}] Debounced duplicate transcript "
                f"(Δ={now - self._last_transcript_time:.2f}s, source={source})"
            )
            return

        # Post-response grace period — after agent finishes speaking, wait before
        # accepting the next transcript.
        # Was 0.4s / 0.8s — halved now that Fix #1 retries grace-dropped transcripts,
        # so the grace window only adds latency to the retry, not total loss.
        _grace = 0.4 if self._agent_asked_question else 0.2
        since_agent_done = now - self.session._agent_speech_end_time
        if since_agent_done < _grace and not self._is_first_turn and source != "grace-retry":
            _retry_delay = _grace - since_agent_done
            self._grace_drop_count += 1
            logger.warning(
                f"[Standard:{self.session.call_id}] Grace-drop #{self._grace_drop_count}: "
                f"holding transcript (agent done {since_agent_done:.2f}s ago, "
                f"grace={_grace:.2f}s, retry in {_retry_delay:.2f}s): {text!r}"
            )
            self._last_grace_drop_time = now
            self._pending_grace_text = text
            # Do NOT write _last_user_input here — the retry must not be blocked by dedup.
            asyncio.ensure_future(self._retry_grace_transcript(text, _retry_delay))
            return

        # Dedup write — placed after the grace check so a grace-dropped transcript
        # does not poison the dedup guard for its own retry.
        self._last_user_input = text

        self._last_transcript_time = now
        self._pending_grace_text = ""  # a newer transcript made it through — cancel any pending retry
        self._is_user_speaking = False  # utterance complete
        self._agent_asked_question = False  # user responded — clear the extended VAD flag
        # Reset short-phrase loop tracker on every new user turn — the pattern
        # is only meaningful when the bot emits the same phrase repeatedly in a row.
        self._recent_bot_short_phrases.clear()

        logger.info(f"[Standard:{self.session.call_id}] STT ({source}): {text!r}")
        self.session.transcript_log.append({
            "role": "user", "text": text,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        self.history.append({"role": "user", "content": text})
        self._is_first_turn = False

        if self._track_phone_collection:
            if self._collecting_phone:
                _digits = sum(c.isdigit() for c in text)
                _tl = text.strip().lower()
                _lang = _detect_conv_language(self.history)

                # Unambiguous refusals only — "पहले बताओ" is a DELAY not a refusal.
                # "नहीं" alone is too broad — only refuse when paired with number context.
                _refusal_hi = [
                    "nahi dunga", "nahi dena", "mat lo", "nahi bataunga", "nahi bataungi",
                    "whatsapp nahi", "number nahi", "number nahi dunga",
                    "नहीं दूंगा", "नहीं दूंगी", "नहीं बताऊंगा", "नहीं चाहिए",
                ]
                _refusal_en = ["no number", "not giving", "won't share", "don't want to share"]
                _refusal_kws = _refusal_hi if _lang in ("hi", "multi") else _refusal_en

                # User changed mind and is now willing to give number — clear refusal
                _willing_kws = [
                    "number lo", "number lelo", "number de deta", "number de deti",
                    "bata deta", "bata deti", "le lo number", "number chahiye",
                    "नंबर लो", "नंबर ले लो", "नंबर दे देता", "नंबर दे देती",
                ]

                if any(kw in _tl for kw in _refusal_kws):
                    self._collecting_phone = False
                    self._digit_accumulator = ""
                    self._conv_state["number_refused"] = True
                    logger.info(f"[Standard:{self.session.call_id}] Number refusal (in phone mode): {text!r}")
                else:
                    _same_kws = [
                        "same number", "same wala number", "same hi number",
                        "wahi number", "wohi number", "wahi wala", "wohi wala",
                        "usi number", "usi pe", "uspe", "is number pe", "isi number",
                    ]
                    _digit_str = "".join(c for c in text if c.isdigit())
                    _digit_count = len(_digit_str)
                    if any(kw in _tl for kw in _same_kws):
                        # "same number" references the caller ID — always valid
                        self._collecting_phone = False
                        self._digit_accumulator = ""
                        self._conv_state["number_collected"] = True
                        self._conv_state["number_invalid"] = False
                        self._conv_state["number_invalid_count"] = 0
                        self._conv_state["number_just_collected"] = True
                        logger.info(f"[Standard:{self.session.call_id}] Number collected (same): {text!r}")
                    elif _digit_count >= 8 and _digit_count <= 12:
                        # Full number in one chunk — accept directly.
                        self._collecting_phone = False
                        self._digit_accumulator = ""
                        self._conv_state["number_collected"] = True
                        self._conv_state["number_invalid"] = False
                        self._conv_state["number_invalid_count"] = 0
                        self._conv_state["number_just_collected"] = True
                        logger.info(f"[Standard:{self.session.call_id}] Number collected ({_digit_count}d): {text!r}")
                    elif 0 < _digit_count < 8:
                        # FRAGMENTED INPUT — user is speaking the number in chunks.
                        # Accumulate digits across STT turns until we reach 10.
                        # Reset accumulator if > 4s since last chunk (user started over).
                        _now = time.monotonic()
                        if _now - self._digit_acc_timeout > 4.0:
                            self._digit_accumulator = ""
                        self._digit_accumulator += _digit_str
                        self._digit_acc_timeout = _now
                        _acc_len = len(self._digit_accumulator)
                        logger.info(
                            f"[Standard:{self.session.call_id}] Digit fragment: "
                            f"{text!r} → acc={self._digit_accumulator!r} ({_acc_len}d)"
                        )
                        if _acc_len >= 10:
                            # Accumulated enough digits — treat as complete number.
                            # Use exactly 10 digits (trim if slightly over due to noise).
                            final_number = self._digit_accumulator[:10]
                            self._collecting_phone = False
                            self._digit_accumulator = ""
                            self._conv_state["number_collected"] = True
                            self._conv_state["number_invalid"] = False
                            self._conv_state["number_invalid_count"] = 0
                            self._conv_state["number_just_collected"] = True
                            # Replace the fragmented text with the clean number so the
                            # LLM sees "9953220487" not "double 9 53 double 2 0487".
                            text = final_number
                            # Update history — replace the last user message with clean number
                            if self.history and self.history[-1].get("role") == "user":
                                self.history[-1]["content"] = final_number
                            logger.info(
                                f"[Standard:{self.session.call_id}] Number assembled from "
                                f"fragments: {final_number!r}"
                            )
                        else:
                            # Not enough digits yet — don't trigger LLM, wait for more.
                            # Return early so the agent doesn't respond to a partial number.
                            return
                    elif _digit_count > 12:
                        # Too many digits — invalid, retry
                        self._digit_accumulator = ""
                        _retry = self._conv_state.get("number_invalid_count", 0) + 1
                        self._conv_state["number_invalid_count"] = _retry
                        if _retry >= 3:
                            self._collecting_phone = False
                            self._conv_state["number_refused"] = True
                            logger.warning(
                                f"[Standard:{self.session.call_id}] Number retries exhausted "
                                f"({_retry}x invalid) — treating as refusal: {text!r}"
                            )
                        else:
                            self._conv_state["number_invalid"] = True
                            logger.warning(
                                f"[Standard:{self.session.call_id}] Number rejected "
                                f"({_digit_count}d, attempt {_retry}/3): {text!r}"
                            )
                    else:
                        logger.info(f"[Standard:{self.session.call_id}] Phone mode: no digits in '{text[:40]}'")

            elif not self._conv_state.get("number_collected"):
                _digit_str = "".join(c for c in text if c.isdigit())
                _digit_count = len(_digit_str)
                if 8 <= _digit_count <= 12:
                    self._conv_state["number_collected"] = True
                    self._conv_state["number_invalid"] = False
                    self._conv_state["number_invalid_count"] = 0
                    self._conv_state["number_just_collected"] = True
                    logger.info(f"[Standard:{self.session.call_id}] Number auto-detected ({_digit_count}d): {text!r}")
                elif _digit_count > 12 or (0 < _digit_count < 8):
                    # Auto-detected bad number — enter phone collection mode for retry
                    _retry = self._conv_state.get("number_invalid_count", 0) + 1
                    self._conv_state["number_invalid_count"] = _retry
                    self._conv_state["number_invalid"] = True
                    self._collecting_phone = True
                    logger.warning(
                        f"[Standard:{self.session.call_id}] Number auto-detect rejected "
                        f"({_digit_count}d, attempt {_retry}/3) — entering collection mode: {text!r}"
                    )

            # Detect number update request
            if self._conv_state.get("number_collected"):
                _tl = text.strip().lower()
                _update_kws = [
                    "number update", "number change", "number galat", "galat number",
                    "number wrong", "wrong number", "number badlo", "number badal",
                    "number correct", "sahi number", "number theek",
                    "नंबर गलत", "गलत नंबर", "नंबर बदलो", "नंबर update",
                ]
                if any(kw in _tl for kw in _update_kws):
                    self._conv_state["number_collected"] = False
                    self._conv_state["details_sent"] = False
                    self._collecting_phone = True
                    logger.info(f"[Standard:{self.session.call_id}] Number update requested: {text!r}")

            # Detect explicit number/WhatsApp refusal (outside phone collection mode)
            # Only unambiguous refusals — "नहीं" alone or "पहले" alone are too broad.
            if not self._conv_state.get("number_collected") and not self._conv_state.get("number_refused"):
                _tl = text.strip().lower()
                _lang = _detect_conv_language(self.history)
                _refusal_hi = [
                    "nahi dunga", "nahi dena", "mat lo", "nahi bataunga", "nahi bataungi",
                    "whatsapp nahi", "number nahi", "number nahi dunga",
                    "नहीं दूंगा", "नहीं दूंगी", "नहीं बताऊंगा", "नहीं चाहिए",
                ]
                _refusal_en = [
                    "no number", "not giving", "won't share", "don't want to share",
                ]
                _refusal_kws = _refusal_hi if _lang in ("hi", "multi") else _refusal_en
                if any(kw in _tl for kw in _refusal_kws):
                    self._conv_state["number_refused"] = True
                    logger.info(f"[Standard:{self.session.call_id}] Number refusal detected: {text!r}")

            # Reset number_refused if user signals willingness to share number
            if self._conv_state.get("number_refused"):
                _tl = text.strip().lower()
                _willing_kws = [
                    "number lo", "number lelo", "number de deta", "number de deti",
                    "bata deta", "bata deti", "le lo number", "number chahiye",
                    "nahi nahi chahiye kya", "number nahi liya", "number nahi loge",
                    "नंबर लो", "नंबर ले लो", "नंबर दे देता", "नंबर दे देती",
                    "नंबर नहीं चाहिए क्या", "नंबर नहीं लिया",
                ]
                _digits = sum(c.isdigit() for c in text)
                if any(kw in _tl for kw in _willing_kws) or _digits >= 8:
                    self._conv_state["number_refused"] = False
                    self._collecting_phone = True
                    logger.info(f"[Standard:{self.session.call_id}] Number refusal cleared — user willing: {text!r}")

        # ── Material detection — always update on every turn to honour corrections ──
        # The guard `if not confirmed_material` was the original bug: once steel was
        # set it never updated even when the user said "nahi, copper chahiye".
        # Now we always scan, so "copper" on turn 5 overwrites "steel" from turn 2.
        # Multi-material: if the user mentions 2+ materials we store a comma list.
        _tl_mat = text.strip().lower()
        _material_map = {
            "stainless steel": "Stainless Steel (SS)",
            "ss": "Stainless Steel (SS)",
            "mild steel": "Mild Steel (MS)",
            "ms": "Mild Steel (MS)",
            "aluminium": "Aluminium",
            "aluminum": "Aluminium",
            "एल्युमिनियम": "Aluminium",
            "स्टेनलेस स्टील": "Stainless Steel (SS)",
            "माइल्ड स्टील": "Mild Steel (MS)",
            "gold": "Gold",
            "सोना": "Gold",
            "silver": "Silver",
            "चाँदी": "Silver",
            "copper": "Copper",
            "तांबा": "Copper",
            "iron": "Iron",
            "लोहा": "Iron",
        }
        _detected_materials: list[str] = []
        for kw, mat in _material_map.items():
            if kw in _tl_mat and mat not in _detected_materials:
                _detected_materials.append(mat)
        if _detected_materials:
            _new_mat = ", ".join(_detected_materials)
            _old_mat = self._conv_state.get("confirmed_material")
            if _new_mat != _old_mat:
                self._conv_state["confirmed_material"] = _new_mat
                logger.info(
                    f"[Standard:{self.session.call_id}] Material updated: "
                    f"{_old_mat!r} → {_new_mat!r}"
                )

        # ── Thickness detection ───────────────────────────────────────────────
        # Numeric + unit (primary): "2mm", "20 millimeter", "0.5 inch", etc.
        # Qualitative (secondary): "얇ी/얇ा/얇e/얇" → "thin", "मोटी/मोटा/thick" → "thick"
        # These cover cases where the user doesn't say a precise number.
        _thickness_match = re.search(
            r'(\d+(?:\.\d+)?)\s*'
            r'(mm|millimeter|millimetre|cm|centimeter|centimetre|inch|inches|"'
            r'|मिमी|सेमी|इंच)',
            text, re.IGNORECASE,
        )
        if not _thickness_match:
            # Qualitative thickness: patli/patla/thin/thick/moti/mota
            _qual_thick_map = [
                (r'(patli|patla|thin|patal|पतली|पतला)', "thin (~1-2mm)"),
                (r'(moti|mota|thick|heavy gauge|मोटी|मोटा)', "thick (>5mm)"),
                (r'(medium|moderate|beech mein|बीच में)', "medium (~3-4mm)"),
            ]
            for _pat, _label in _qual_thick_map:
                if re.search(_pat, text, re.IGNORECASE):
                    _thickness_match = type('_M', (), {'group': lambda self, n: _label})()
                    break
        if _thickness_match:
            _thick_val = _thickness_match.group(0).strip()
            _old_thick = self._conv_state.get("confirmed_thickness")
            if _thick_val != _old_thick:
                self._conv_state["confirmed_thickness"] = _thick_val
                logger.info(
                    f"[Standard:{self.session.call_id}] Thickness updated: "
                    f"{_old_thick!r} → {_thick_val!r}"
                )

        # ── Reuse / existing-machine scenario detection ───────────────────────
        if not self._conv_state.get("reuse_scenario"):
            _tl_reuse = text.strip().lower()
            _reuse_kws = [
                "reuse", "existing machine", "pehle se hai", "पहले से है",
                "already have", "purani machine", "पुरानी machine",
                "oxyfuel hai", "oxyfuel machine", "plasma hai", "plasma machine",
                "already using", "use kar raha", "use kar rahe", "istemal kar",
            ]
            if any(kw in _tl_reuse for kw in _reuse_kws):
                self._conv_state["reuse_scenario"] = True
                logger.info(f"[Standard:{self.session.call_id}] Reuse scenario detected: {text!r}")

        # ── Intent classification — single pass, all high-priority intents ──────
        _intents = self._classify_intents(text)
        _high_priority_new = False
        for _k, _v in _intents.items():
            if _k not in self._conv_state or not self._conv_state[_k]:
                self._conv_state[_k] = _v
                logger.info(f"[Standard:{self.session.call_id}] Intent detected — {_k}={_v!r} from: {text!r}")
                if _k in ("escalation_requested", "exit_requested"):
                    _high_priority_new = True

        # ── Interrupt in-flight response for escalation / exit ───────────────
        # When the user says "human agent" or "bye" while the agent is speaking
        # or generating a response, we must act NOW — not wait for the next turn.
        # 1. Cancel TTS immediately so the user stops hearing the old response.
        # 2. Clear _is_responding so this transcript is NOT dropped at the guard
        #    below, and instead proceeds to a fresh LLM call with the CRITICAL
        #    escalation/exit directive injected at the top by _build_state_reminder.
        if _high_priority_new:
            if self.session.is_agent_speaking:
                logger.info(
                    f"[Standard:{self.session.call_id}] High-priority intent — "
                    f"cancelling in-flight TTS"
                )
                self.session._cancel_tts.set()
                await self.session._send_clear()
                self.session.is_agent_speaking = False
            if self._is_responding:
                logger.info(
                    f"[Standard:{self.session.call_id}] High-priority intent — "
                    f"resetting _is_responding for fresh LLM call"
                )
                self._is_responding = False

        # ── Conversation stage machine ────────────────────────────────────────
        # Advances automatically; never goes backwards.
        _stage = self._conv_state.get("conv_stage", "qualifying")
        _has_mat = bool(self._conv_state.get("confirmed_material"))
        _has_thick = bool(self._conv_state.get("confirmed_thickness"))
        _has_num = bool(self._conv_state.get("number_collected"))
        if _stage == "qualifying" and (_has_mat or _has_thick):
            # Move to recommending once we have any product context
            self._conv_state["conv_stage"] = "recommending"
            logger.info(f"[Standard:{self.session.call_id}] Stage: qualifying → recommending")
        elif _stage == "recommending" and self._track_phone_collection:
            # Move to collecting once we've had 2+ turns in recommending
            _asst_turns = sum(1 for m in self.history if m.get("role") == "assistant")
            if _asst_turns >= 3:
                self._conv_state["conv_stage"] = "collecting"
                logger.info(f"[Standard:{self.session.call_id}] Stage: recommending → collecting")
        elif _stage in ("collecting", "recommending") and _has_num:
            self._conv_state["conv_stage"] = "closing"
            logger.info(f"[Standard:{self.session.call_id}] Stage: → closing")

        # ── Clear number_just_collected flag from previous turn ──────────────
        # This one-turn flag is used by _build_state_reminder to inject a read-back
        # directive exactly once. Reset it at the start of each new turn.
        if self._conv_state.get("number_just_collected"):
            self._conv_state["number_just_collected"] = False

        # ── RAG: fetch KB context for this turn ─────────────────────
        # Stored in self._current_kb_ctx (a temp field), NOT appended to
        # self.history.  _llm_stream_and_synthesize injects it into the
        # per-turn messages copy and then clears it.  This prevents stale
        # retrieval from old queries from persisting across turns and causing
        # guidance drift (e.g. the LLM seeing a copper-context response when
        # the user is now asking about silver).
        agent_id = self.session.config.get("id", "")
        self._current_kb_ctx = None  # clear any leftover from a dropped turn

        def _needs_kb_lookup(utterance: str, conversation_history: list) -> bool:
            import re as _re
            t = utterance.strip()
            if len(t) < 15:
                return False
            if _re.fullmatch(r'[\d\s\-+.,]+', t):
                return False
            confirm_re = _re.compile(
                r'^(हाँ|हां|हा|हाँ जी|हां जी|yes|no|ok|okay|ठीक है|ठीक|bilkul|'
                r'correct|done|bye|नहीं|nahi|sahi hai|sahi|confirm|theek|'
                r'thank you|thanks|धन्यवाद|शुक्रिया|goodbye|alvida)\b',
                _re.IGNORECASE,
            )
            if confirm_re.match(t.lower()):
                return False
            user_turns = sum(1 for m in conversation_history if m.get("role") == "user")
            if user_turns == 1:
                return True
            if len(t) < 15 and user_turns <= 3:
                return False
            return True

        if _KB_AVAILABLE and agent_id and _needs_kb_lookup(text, self.history):
            try:
                kb_ctx = await asyncio.wait_for(
                    asyncio.to_thread(_kb.build_kb_context, agent_id, text),
                    timeout=4.0,
                )
                if kb_ctx:
                    self._current_kb_ctx = kb_ctx  # temp — injected per-turn, not persisted
            except asyncio.TimeoutError:
                logger.warning(f"[KB] retrieval timed out — skipping")
            except Exception as _kb_exc:
                logger.warning(f"[KB] retrieval failed: {_kb_exc}")
        # ───────────────────────────────────────────────────────────

        if _is_backchannel(text):
            lang = _detect_conv_language(self.history)
            bc_reply = _pick_backchannel_response(lang)
            logger.info(f"[Standard:{self.session.call_id}] Backchannel: {text!r} → {bc_reply!r}")
            # Remove the backchannel from LLM history — pure noise, not real content.
            # Keep it in transcript_log so the call record is accurate.
            if self.history and self.history[-1].get("role") == "user":
                self.history.pop()
            if bc_reply:
                self.session.transcript_log.append({
                    "role": "agent", "text": bc_reply,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
                self.session._cancel_tts.clear()
                await self._synthesize(bc_reply)
            return

        if self._is_responding:
            logger.info(f"[Standard:{self.session.call_id}] Already responding — dropping duplicate utterance")
            self._current_kb_ctx = None  # discard — this turn is dropped
            return

        # Global LLM rate limit — prevent thundering-herd under high traffic
        _now = time.monotonic()
        if _now - self._last_llm_call_time < 0.3:
            logger.info(
                f"[Standard:{self.session.call_id}] LLM rate-limited "
                f"(Δ={_now - self._last_llm_call_time:.2f}s < 0.3s)"
            )
            self._current_kb_ctx = None  # discard — this turn is dropped
            return
        self._last_llm_call_time = _now

        self.session._cancel_tts.clear()
        self._is_responding = True
        try:
            await asyncio.sleep(0.15)
            # Only drop if user is MID-utterance (SpeechStarted fired but no speech_final yet).
            # _dg_speech_started_time > 0 means Deepgram confirmed speech is ongoing.
            # If speech_final already arrived (_dg_speech_started_time == 0), process it.
            if self._dg_speech_started_time > 0:
                logger.info(f"[Standard:{self.session.call_id}] User speaking during response delay — dropping")
                return
            if not self.session._cancel_tts.is_set() and not self.session.is_agent_speaking:
                try:
                    from human_chunker import get_thinking_filler
                    _lang = _detect_conv_language(self.history)
                    _last = self._last_thinking_filler
                    _filler = get_thinking_filler(_lang, _last)
                    self._last_thinking_filler = _filler
                    await self._synthesize(_filler)
                except Exception:
                    pass
            if not self.session._cancel_tts.is_set():
                await self._llm_stream_and_synthesize()
        finally:
            self._is_responding = False

    async def send_audio(self, pcm_8k: bytes) -> None:
        rms = AudioResampler.rms(pcm_8k)

        self._last_rms_log += 1
        if self._last_rms_log >= 150:  # log every ~3s instead of every 1s
            logger.debug(
                f"[Standard:{self.session.call_id}] RMS={rms:.0f} "
                f"speech={self._speech_frames} silence={self._silence_frames} "
                f"speaking={self._is_speaking} processing={self._processing}"
            )
            self._last_rms_log = 0

        # ── Deepgram Live streaming path ────────────────────────────────────
        if self._dg_live:
            if self.session.is_agent_speaking:
                _now = time.monotonic()
                # Task 3: ignore first 500ms of TTS (echo / self-play window)
                if _now - self._tts_start_time < 0.25:  # was 0.5 — 250ms is enough; 500ms was blocking early barge-in
                    return
                # Task 4: elevated threshold during agent speech (2.5×) rejects echo/noise
                _barge_thresh = self.SPEECH_RMS_THRESHOLD * 2.5
                if rms > _barge_thresh:
                    if self._barge_in_frames == 0:
                        self._barge_in_start_time = _now  # Task 2: record streak start
                    self._barge_in_frames += 1
                else:
                    self._barge_in_frames = 0
                    self._barge_in_start_time = 0.0
                # Tasks 1+2+5: 3 consecutive frames AND 150ms duration AND 500ms cooldown
                if (self._barge_in_frames >= 3
                        and (_now - self._barge_in_start_time) > 0.15
                        and (_now - self._last_barge_in_time) > 0.5):
                    self._last_barge_in_time = _now
                    self.session._cancel_tts.set()
                    await self.session._send_clear()
                    self.session.is_agent_speaking = False
                    self._is_responding = False
                    self._barge_in_frames = 0
                    self._barge_in_start_time = 0.0
                    logger.info(
                        f"[Standard:{self.session.call_id}] Barge-in (streaming) "
                        f"RMS={rms:.0f} frames={self._barge_in_frames}"
                    )
                return  # don't feed TTS playback audio into Deepgram
            # Echo suppress — skip audio for 300ms after agent speech ends
            since_last_tts = time.monotonic() - self.session._agent_speech_end_time
            if since_last_tts < 0.30:
                return

            # Track high-RMS audio for watchdog gating only (not for VAD logic).
            # Threshold 2× SPEECH_RMS_THRESHOLD (600) avoids PSTN noise (150-300).
            if rms > self.SPEECH_RMS_THRESHOLD * 2:
                self._last_high_rms_time = time.monotonic()

            # On the Deepgram Live path _is_user_speaking and _last_user_speech_time
            # are set authoritatively by _on_dg_speech_started / _on_dg_speech_final.
            # Updating them from raw RMS caused PSTN noise floor (150-300 RMS) to
            # continuously reset the watchdog timer, preventing the STT watchdog from
            # ever firing when the user was genuinely silent.
            # Only clear _is_user_speaking if stuck True (dg_speech_started_time == 0
            # means no active Deepgram utterance) and RMS has been silent for 2s.
            if self._is_user_speaking and self._dg_speech_started_time == 0.0:
                _silence_for = time.monotonic() - self.session._last_user_speech_time
                if _silence_for > 2.0:
                    self._is_user_speaking = False

            # TASK 4: Normalize PCM before sending to Deepgram.
            # Soft-clip to prevent clipping distortion, then normalize to 70% of max.
            pcm_8k = _normalize_pcm(pcm_8k)

            # TASK 5: Buffer 8 × 20ms = 160ms before sending to Deepgram.
            # Avoids fragmented 20ms packets that confuse Deepgram's VAD.
            self._dg_send_buf.extend(pcm_8k)
            self._dg_send_chunks += 1
            if self._dg_send_chunks >= self._DG_SEND_BATCH:
                await self._dg_live.send_audio(bytes(self._dg_send_buf))
                self._dg_send_buf.clear()
                self._dg_send_chunks = 0
            return
        # ── Batch VAD path (OpenAI/Whisper or Deepgram HTTP fallback) ───────

        if self.session.is_agent_speaking:
            _now = time.monotonic()
            # Task 3: ignore first 500ms of TTS (echo / self-play window)
            if _now - self._tts_start_time < 0.25:  # was 0.5 — 250ms is enough; 500ms was blocking early barge-in
                return
            # Task 4: elevated threshold (2.5×) rejects echo and background noise
            _barge_thresh = self.SPEECH_RMS_THRESHOLD * 2.5
            if rms > _barge_thresh:
                if self._barge_in_frames == 0:
                    self._barge_in_start_time = _now  # Task 2: record streak start
                self._barge_in_frames += 1
                # Buffer audio so we don't lose the first words after barge-in
                self._audio_buf.extend(pcm_8k)
                self._speech_frames += 1
                self._last_speech_frame_time = _now
                if rms > self._speech_peak_rms:
                    self._speech_peak_rms = rms
            else:
                self._barge_in_frames = 0
                self._barge_in_start_time = 0.0
            # Tasks 1+2+5: 3 consecutive frames AND 150ms duration AND 500ms cooldown
            if (self._barge_in_frames >= 3
                    and (_now - self._barge_in_start_time) > 0.15
                    and (_now - self._last_barge_in_time) > 0.5):
                self._last_barge_in_time = _now
                self.session._cancel_tts.set()
                await self.session._send_clear()
                self.session.is_agent_speaking = False
                self._is_responding = False
                self._barge_in_frames = 0
                self._barge_in_start_time = 0.0
                self._is_speaking = True  # VAD continues for the user's utterance
                logger.info(
                    f"[Standard:{self.session.call_id}] User interrupted agent "
                    f"RMS={rms:.0f} frames={self._barge_in_frames}"
                )
            return

        since_last_tts = time.monotonic() - self.session._agent_speech_end_time
        if since_last_tts < 0.30:  # 300ms echo suppress — prevents TTS re-ingestion
            self._reset_vad()
            return

        if self._processing:
            return

        if rms > self.SILENCE_RMS_THRESHOLD:
            self._speech_frames += 1
            self._silence_frames = 0
            self._last_speech_frame_time = time.monotonic()  # VAD flush watchdog uses this
            if rms > self._speech_peak_rms:
                self._speech_peak_rms = rms

            if not self._is_speaking:
                logger.info(f"[Standard:{self.session.call_id}] SPEECH STARTED - RMS: {rms:.1f}")
                self._is_speaking = True
            self.session._last_user_speech_time = time.monotonic()

            self._audio_buf.extend(pcm_8k)
            self._total_frames += 1

        else:
            self._silence_frames += 1
            if self._is_speaking:
                self._audio_buf.extend(pcm_8k)
                self._total_frames += 1

                should_process = False
                reason = ""

                # Short-word threshold: MIN_SPEECH_FRAMES (5) always; for borderline-energy
                # utterances (peak < 300), require 2 extra frames to filter noise bursts.
                min_frames = self.MIN_SPEECH_FRAMES if self._speech_peak_rms >= 300 else self.MIN_SPEECH_FRAMES + 2

                if self._silence_frames >= self.SILENCE_FRAMES_END and self._speech_frames >= min_frames:
                    should_process = True
                    reason = "silence detected"
                elif self._total_frames >= self.MAX_UTTERANCE_FRAMES and self._speech_frames >= min_frames:
                    should_process = True
                    reason = f"max length ({self._total_frames} frames)"
                elif self._silence_frames >= self.SILENCE_FRAMES_END and self._speech_frames < min_frames:
                    logger.info(
                        f"[Standard:{self.session.call_id}] Discarding short audio: "
                        f"{self._speech_frames} frames (peak_rms={self._speech_peak_rms:.0f})"
                    )
                    self._reset_vad()
                    return

                if should_process and not self._processing:
                    logger.info(
                        f"[Standard:{self.session.call_id}] ✓ PROCESSING UTTERANCE: "
                        f"{self._speech_frames} speech frames, reason: {reason}"
                    )
                    peak_rms = self._speech_peak_rms  # capture before reset zeroes it
                    audio = bytes(self._audio_buf)
                    self._reset_vad()
                    # FIX #6: Set _processing BEFORE creating the task so that
                    # concurrent send_audio() calls can't double-trigger processing.
                    # The finally block in _process_utterance guarantees it resets.
                    self._processing = True
                    asyncio.create_task(self._process_utterance(audio, peak_rms))

    def _reset_vad(self):
        self._audio_buf.clear()
        self._speech_frames = 0
        self._silence_frames = 0
        self._is_speaking = False
        self._total_frames = 0
        self._last_rms_log = 0
        self._barge_in_frames = 0
        self._speech_peak_rms = 0.0

    async def _process_utterance(self, pcm_8k: bytes, peak_rms: float = 0.0) -> None:
        try:
            await asyncio.wait_for(self._process_utterance_inner(pcm_8k, peak_rms), timeout=20.0)
        except asyncio.TimeoutError:
            logger.error(f"[Standard:{self.session.call_id}] _process_utterance timed out — recovering")
            try:
                # Ask LLM to generate a natural retry prompt in the agent's own language/style
                import openai as _oai
                client = _oai.AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY", ""))
                system_prompt = self.session.config.get("system_prompt", "")
                resp = await asyncio.wait_for(
                    client.chat.completions.create(
                        model="gpt-4.1-mini",
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": "Generate a very short natural phrase (max 8 words) asking the user to repeat themselves because you did not understand. Match the language, tone and gender from your system prompt. Return ONLY the phrase, nothing else."},
                        ],
                        max_tokens=30,
                        temperature=0.3,
                    ),
                    timeout=5.0,
                )
                retry_text = resp.choices[0].message.content.strip() if resp.choices else ""
                if retry_text:
                    await self._synthesize(retry_text)
            except Exception:
                pass
        except Exception as e:
            import traceback
            logger.error(
                f"[Standard:{self.session.call_id}] Utterance error: "
                f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
            )
        finally:
            # FIX #6: Always reset the flag — even if create_task raises synchronously.
            self._processing = False

    async def _process_utterance_inner(self, pcm_8k: bytes, peak_rms: float = 0.0) -> None:
        # Do not process speech while waiting for DTMF input
        if getattr(self.session, '_dtmf_mode', False):
            logger.info(f"[Standard:{self.session.call_id}] Skipping STT — DTMF mode active")
            return

        # Reject utterances where peak RMS never exceeded threshold — background noise
        # accumulates frames but stays quiet; no point hitting STT API.
        # 200 = well above PSTN noise floor (50-150) but catches soft/compressed voices.
        # Old value was 400, which was silently discarding "bye", "yes", "ok" from
        # soft-spoken users on PSTN where RMS rarely exceeds 300.
        if peak_rms < 200:
            logger.info(
                f"[Standard:{self.session.call_id}] Rejecting low-energy utterance "
                f"(peak_rms={peak_rms:.0f} < 200)"
            )
            return

        # ── STT ─────────────────────────────────────────────────────────────
        # FIX #15: Rewrite as if/elif so the openai block can't accidentally
        # overwrite a successful deepgram result, and the fallback is explicit.
        stt_provider = self.session.config.get("stt_provider", "openai")
        # Resolve stt_model per provider — a None or Whisper model name on a
        # Deepgram agent means the user never set it explicitly, so pick the
        # correct Deepgram default rather than passing "whisper-1" to Deepgram.
        _raw_stt_model = self.session.config.get("stt_model") or ""
        if stt_provider == "deepgram":
            _whisper_name = "whisper" in _raw_stt_model.lower()
            stt_model = _raw_stt_model if (_raw_stt_model and not _whisper_name) else "nova-3"
        else:
            stt_model = _raw_stt_model if _raw_stt_model else "whisper-1"
        text = ""

        if stt_provider == "deepgram":
            deepgram_key = os.getenv("DEEPGRAM_API_KEY", "")
            if not deepgram_key:
                logger.warning(
                    f"[Standard:{self.session.call_id}] Deepgram key not configured — falling back to OpenAI"
                )
                stt_provider = "openai"  # fall through to elif below
            else:
                wav = AudioResampler.pcm_to_wav_bytes(pcm_8k, sample_rate=8000)
                stt_language = self.session.config.get("stt_language", "hi")
                # "multi" = Hinglish — use nova-3 with language=hi.
                # nova-3 with language=hi handles mixed Hindi+English (Hinglish) natively.
                # detect_language=true causes HTTP 400 "Invalid query string" with nova-3.
                _is_multi = stt_language == "multi"
                deepgram_lang = "hi" if _is_multi else stt_language
                effective_model = (
                    "nova-3" if (_is_multi or (stt_model == "nova-2-phonecall" and stt_language != "en"))
                    else stt_model
                )
                _lang_param = f"language={deepgram_lang}"
                try:
                    client = await get_http_client()
                    resp = await client.post(
                        f"https://api.deepgram.com/v1/listen"
                        f"?model={effective_model}&smart_format=true"
                        f"&numerals=true&punctuate=true&{_lang_param}&filler_words=false",
                        headers={
                            "Authorization": f"Token {deepgram_key}",
                            "Content-Type": "audio/wav",
                        },
                        content=wav,
                    )
                    if resp.status_code != 200:
                        logger.error(
                            f"[Standard:{self.session.call_id}] Deepgram HTTP {resp.status_code} "
                            f"(model={effective_model}, lang={stt_language}): {resp.text[:300]} "
                            f"— falling back to OpenAI"
                        )
                        stt_provider = "openai"  # fall through
                    else:
                        result = resp.json()
                        channel = result.get("results", {}).get("channels", [{}])[0]
                        text = (
                            channel
                            .get("alternatives", [{}])[0]
                            .get("transcript", "")
                            .strip()
                        )
                        if _is_multi:
                            detected_lang = channel.get("detected_language", "unknown")
                            logger.info(
                                f"[Standard:{self.session.call_id}] Deepgram detected language: "
                                f"{detected_lang} | transcript: {text!r}"
                            )
                except Exception as e:
                    logger.error(
                        f"[Standard:{self.session.call_id}] Deepgram STT failed: {e} — falling back to OpenAI"
                    )
                    stt_provider = "openai"  # fall through

        # Use elif so we only hit this if deepgram was not available or failed
        if stt_provider == "openai":
            wav = AudioResampler.pcm_to_wav_bytes(pcm_8k, sample_rate=8000)
            _raw_lang = self.session.config.get("stt_language") or None
            # "multi" is not a valid ISO-639-1 code for Whisper — pass "hi" instead
            stt_language = "hi" if _raw_lang == "multi" else _raw_lang
            try:
                create_kwargs = dict(
                    file=("audio.wav", wav, "audio/wav"),
                    model=stt_model if "whisper" in stt_model else "whisper-1",
                )
                if stt_language:
                    create_kwargs["language"] = stt_language
                resp = await self.client.audio.transcriptions.create(**create_kwargs)
                text = resp.text.strip()
                if _is_garbage_stt(text):
                    logger.info(f"[Standard:{self.session.call_id}] OpenAI STT garbage rejected: {text!r}")
                    return
            except Exception as e:
                logger.error(f"[Standard:{self.session.call_id}] OpenAI Whisper STT failed: {e}")
                return

        if not text:
            logger.info(f"[Standard:{self.session.call_id}] STT: empty — skipping")
            self._consecutive_empty_stt += 1
            if self._consecutive_empty_stt >= 2:
                self._consecutive_empty_stt = 0
                lang = _detect_conv_language(self.history)
                # Language-matched prompts — varied so they don't repeat identically.
                # "multi" (Hinglish) uses a mixed pool.
                _retry_hi    = ["जी?", "हाँ?", "बोलिए?", "सुन नहीं पाया, फिर से बोलिए।"]
                _retry_en    = ["Sorry, could you say that again?", "I didn't catch that.", "Pardon?", "Could you repeat that?"]
                _retry_multi = ["जी? Please repeat.", "हाँ? Say that again.", "Sorry, didn't catch that।"]
                if lang == "hi":
                    pool = _retry_hi
                elif lang == "multi":
                    pool = _retry_multi
                else:
                    pool = _retry_en
                _last_retry = self._last_retry_prompt
                available = [p for p in pool if p != _last_retry] or pool
                retry_text = random.choice(available)
                self._last_retry_prompt = retry_text
                asyncio.create_task(self._synthesize(retry_text))
            return
        self._consecutive_empty_stt = 0

        # Delegate all post-STT logic (KB, backchannel, LLM, TTS) to _handle_transcript
        # so the streaming path (_on_dg_speech_final) and the batch path share one implementation.
        await self._handle_transcript(text, source=stt_provider)

    async def _llm_stream_and_synthesize(self) -> None:
        """Stream LLM tokens and synthesize sentence-by-sentence for low latency.

        TTS runs in a parallel worker task so the LLM token stream is never
        blocked waiting for audio to finish playing.  Sentences are queued in
        order and played sequentially by the worker.
        """
        config = self.session.config
        model = config.get("llm_model", "gpt-4.1-mini")
        tools = self._build_tools()

        from human_chunker import humanise_response, get_thinking_filler

        # Detect conversation language once — used for both soft-start fillers
        # and humanise_response so the correct language pool is always picked.
        _conv_lang = _detect_conv_language(self.history)

        # TTS worker — speaks the FIRST sentence immediately for low latency,
        # then collects remaining sentences and speaks them as one follow-up call.
        # This gives fast first-word latency without per-sentence stutter.
        tts_queue: asyncio.Queue[str | None] = asyncio.Queue()

        async def _tts_worker():
            first_sentence: str | None = None
            rest: list[str] = []

            while True:
                text = await tts_queue.get()
                if text is None:
                    tts_queue.task_done()
                    break
                if first_sentence is None:
                    first_sentence = text
                else:
                    rest.append(text)
                tts_queue.task_done()

            if not first_sentence or self.session._cancel_tts.is_set():
                return

            _last_rf = self._last_response_filler
            # Strip LLM-generated filler from the start of the first sentence
            # so we don't play two fillers back-to-back (our filler + LLM's filler).
            first_sentence = _strip_llm_filler(first_sentence)

            # Confirmation repeat guard — if the full response is nearly identical
            # to the last one, count it. After _MAX_CONFIRMATION_REPEATS, replace
            # with a short acknowledgement instead of the full block.
            # Uses both exact hash AND semantic key (first 60 chars stripped of fillers)
            # to catch cases where filler prefix changes but core content is the same.
            import hashlib as _hl
            import re as _re_rep
            _full_resp = first_sentence + " ".join(rest)
            # Semantic key: strip leading filler words, lowercase, first 60 chars
            _sem_key = _re_rep.sub(r'^(हम्म|अच्छा|ठीक है|जी|हाँ|sure|okay|right)[,।\s]+', '', _full_resp.strip().lower())[:60]
            _resp_hash = _hl.md5(_sem_key.encode()).hexdigest()
            if _resp_hash == self._last_confirmation_hash:
                self._confirmation_repeat_count += 1
                if self._confirmation_repeat_count >= self._MAX_CONFIRMATION_REPEATS:
                    lang = _detect_conv_language(self.history)
                    if lang == "hi":
                        first_sentence = "जी, समझ गया।"
                    elif lang == "multi":
                        first_sentence = "जी, noted।"
                    else:
                        first_sentence = "Got it."
                    rest = []
                    logger.info(f"[Standard:{self.session.call_id}] Semantic repeat #{self._confirmation_repeat_count} — truncated")
            else:
                self._last_confirmation_hash = _resp_hash
                self._confirmation_repeat_count = 0

            first_text = humanise_response(first_sentence, lang=_conv_lang, last_filler=_last_rf)
            if first_text != first_sentence:
                self._last_response_filler = first_text.split(",")[0] + ","

            # If details_sent is True, drop any queued second sentence on every turn —
            # prevents "कुछ और जानकारी चाहिए" appearing after the closing thank-you.
            # The flag stays True for the rest of the call so every subsequent response
            # is also truncated to one sentence.
            if self._conv_state.get("details_sent"):
                if self._truncate_after_details_sent:
                    self._truncate_after_details_sent = False
                rest = []
                logger.info(f"[Standard:{self.session.call_id}] Post-details: truncating to first sentence only")
            try:
                await asyncio.wait_for(self._synthesize(first_text), timeout=10.0)
            except Exception as _e:
                logger.error(f"[Standard:{self.session.call_id}] TTS error (first): {_e}")
                return

            # Speak remaining sentences as one call (no filler — already spoken).
            if rest and not self.session._cancel_tts.is_set():
                remainder = " ".join(rest)
                try:
                    await asyncio.wait_for(self._synthesize(remainder), timeout=15.0)
                except Exception as _e:
                    logger.error(f"[Standard:{self.session.call_id}] TTS error (rest): {_e}")

        tts_task = asyncio.create_task(_tts_worker())

        # Consume and clear the KB context for this turn.  Done once here so
        # retry iterations (the for-loop below) reuse the same context rather
        # than fetching again — and so it's definitely cleared after the call.
        kb_ctx_this_turn = self._current_kb_ctx
        self._current_kb_ctx = None

        import re as _re_loop
        def _normalise(t: str) -> str:
            return _re_loop.sub(r'[^a-zऀ-ॿ0-9 ]', '', t.lower()).strip()
        def _token_overlap(a: str, b: str) -> float:
            ta = set(a.split()); tb = set(b.split())
            if not ta or not tb: return 0.0
            return len(ta & tb) / max(len(ta), len(tb))

        try:
            for _ in range(5):
                # Build state reminder — appended as a user-role note so it works
                # correctly with all models. Mid-conversation system messages are
                # not well-supported and some models treat them as user turns anyway.
                state_reminder = self._build_state_reminder()
                messages = self.history.copy()
                # Inject KB context for this turn only — never into self.history so
                # it cannot bleed across turns and cause context/recommendation drift.
                if kb_ctx_this_turn:
                    messages.append({"role": "system", "content": kb_ctx_this_turn})
                if state_reminder:
                    messages.append({"role": "user", "content": f"[SYSTEM NOTE — do not read aloud]\n{state_reminder}"})

                stream = await asyncio.wait_for(
                    self.client.chat.completions.create(
                        model=model,
                        messages=messages,
                        stream=True,
                        temperature=config.get("llm_temperature", 0.7),
                        max_tokens=config.get("llm_max_tokens", 150),
                        **({"tools": tools, "tool_choice": "auto"} if tools else {}),
                    ),
                    timeout=10.0,
                )

                full_text = ""
                buf = ""
                pending: dict[int, dict] = {}
                _first_sentence_checked = False
                _stream_aborted = False
                _intercepted_recovery: str = ""

                async for chunk in stream:
                    if _stream_aborted:
                        break
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta

                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            p = pending.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                            if tc.id:
                                p["id"] = tc.id
                            if tc.function:
                                if tc.function.name:
                                    p["name"] += tc.function.name
                                if tc.function.arguments:
                                    p["arguments"] += tc.function.arguments

                    if delta.content:
                        buf += delta.content
                        full_text += delta.content

                        while True:
                            end = -1
                            # Include Devanagari danda (।) for Hindi/Indian language sentence splits
                            for sep in (". ", "? ", "! ", "... ", ".\n", "?\n", "!\n", "। ", "।\n", "? ", "! "):
                                i = buf.find(sep)
                                if i != -1 and (end == -1 or i < end):
                                    end = i + len(sep)
                            if end > 4:
                                sentence = buf[:end].strip()
                                buf = buf[end:]
                                # Predictive repeat check — intercept first sentence before TTS.
                                # If the opening matches the previous response (exact or ≥75% token
                                # overlap) and the bot has already repeated once, abort this LLM
                                # response immediately and synthesise a recovery phrase instead.
                                if not _first_sentence_checked:
                                    _first_sentence_checked = True
                                    _cand = _normalise(sentence[:60])
                                    if (
                                        self._bot_repeat_count >= 1
                                        and _cand
                                        and self._last_bot_prefix
                                        and (
                                            _cand == self._last_bot_prefix
                                            or _token_overlap(_cand, self._last_bot_prefix) >= 0.75
                                        )
                                    ):
                                        self._bot_repeat_count += 1
                                        logger.warning(
                                            f"[Standard:{self.session.call_id}] Predictive repeat "
                                            f"interception (#{self._bot_repeat_count}): {_cand!r}"
                                        )
                                        _lang = _detect_conv_language(self.history)
                                        _intercepted_recovery = (
                                            "ठीक है sir, क्या आप थोड़ा और बता सकते हैं — "
                                            "आप किस material और thickness के लिए machine चाहते हैं?"
                                            if _lang in ("hi", "multi")
                                            else "Could you tell me a bit more — what material "
                                            "and thickness are you working with?"
                                        )
                                        await tts_queue.put(_intercepted_recovery)
                                        _stream_aborted = True
                                        break  # exit inner while True
                                if not _stream_aborted and sentence and not self.session._cancel_tts.is_set():
                                    await tts_queue.put(sentence)
                            elif len(buf) > 150 and not self.session._cancel_tts.is_set():
                                # Partial sentence fallback — only fires when the LLM
                                # produces a very long run without any punctuation (>150 chars).
                                # Raised from 80 to 150 to prevent splitting mid-sentence
                                # on normal 1-2 sentence responses.
                                await tts_queue.put(buf.strip())
                                buf = ""
                                break
                            else:
                                break
                    if _stream_aborted:
                        break  # exit outer async-for loop

                # Aborted early due to predictive repeat — add recovery to history and stop.
                if _stream_aborted:
                    self.history.append({"role": "assistant", "content": _intercepted_recovery})
                    self.session.transcript_log.append({
                        "role": "agent", "text": _intercepted_recovery,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    })
                    self._last_bot_prefix = _normalise(_intercepted_recovery[:60])
                    self._agent_asked_question = _intercepted_recovery.rstrip().endswith("?")
                    return

                if buf.strip() and not self.session._cancel_tts.is_set():
                    await tts_queue.put(buf.strip())

                if full_text:
                    self.history.append({"role": "assistant", "content": full_text})
                    self.session.transcript_log.append({
                        "role": "agent", "text": full_text,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    })

                    # Reactive tracker — updates _bot_repeat_count/_last_bot_prefix for the
                    # next turn's predictive check. Also catches soft loops (short phrases
                    # repeated ≥3x) that prediction misses when wording varies slightly.
                    _bot_prefix = _normalise(full_text[:60])
                    _is_repeat = False
                    if _bot_prefix and self._last_bot_prefix:
                        # Exact normalized match OR ≥75% token overlap
                        if _bot_prefix == self._last_bot_prefix or _token_overlap(_bot_prefix, self._last_bot_prefix) >= 0.75:
                            _is_repeat = True

                    # Short-phrase loop: ≤4 words, same phrase ≥3 times in last 6 turns
                    _words = full_text.strip().split()
                    if len(_words) <= 4:
                        _short = _normalise(full_text.strip())
                        self._recent_bot_short_phrases.append(_short)
                        self._recent_bot_short_phrases = self._recent_bot_short_phrases[-6:]
                        if self._recent_bot_short_phrases.count(_short) >= 3:
                            _is_repeat = True
                            logger.warning(
                                f"[Standard:{self.session.call_id}] Short-phrase loop detected: {_short!r}"
                            )

                    if _is_repeat:
                        self._bot_repeat_count += 1
                        logger.warning(
                            f"[Standard:{self.session.call_id}] Bot repetition "
                            f"#{self._bot_repeat_count}: {_bot_prefix!r}"
                        )
                    else:
                        self._bot_repeat_count = 0
                    self._last_bot_prefix = _bot_prefix

                    # Post-question VAD extension — if agent just asked a question,
                    # extend the VAD flush timeout on the next user turn so a thinking
                    # pause doesn't prematurely cut the user's response.
                    _ft_stripped = full_text.rstrip()
                    self._agent_asked_question = (
                        _ft_stripped.endswith("?") or _ft_stripped.endswith("？")
                    )

                    fl = full_text.lower()
                    # Detect phone number ask → extend VAD timeout
                    if self._track_phone_collection:
                        phone_keywords = [
                            "number बोलिए", "number बताइए", "अपना number",
                            "phone number", "whatsapp number", "keypad से press",
                        ]
                        if any(kw in fl for kw in phone_keywords):
                            self._collecting_phone = True
                            self._digit_accumulator = ""   # fresh collection
                            self._digit_acc_timeout = 0.0

                        # Detect "details bhejta hun" → mark details_sent
                        # Only fires when track_phone_collection is enabled — avoids
                        # false positives on booking/support agents that also say "भेज देता हूँ"
                        _send_kws = [
                            "details bhej","details send","bhej deta","bhej deti",
                            "bhej dunga","bhej dungi","bhej diya","whatsapp kar",
                            "whatsapp pe bhej","whatsapp par","message kar",
                            "भेज देता","भेज देती","भेज दूंगा","भेज दूंगी","भेज दिया",
                        ]
                        if any(kw in fl for kw in _send_kws) and not self._conv_state.get("details_sent"):
                            if self._conv_state.get("number_collected"):
                                self._conv_state["details_sent"] = True
                                logger.info(f"[Standard:{self.session.call_id}] State: details_sent=True")
                                # Signal TTS worker to drop any queued second sentence —
                                # after "भेज देता हूँ" the agent should close, not ask "कुछ और जानना है?"
                                self._truncate_after_details_sent = True
                            elif not self._conv_state.get("exit_requested") and not self._conv_state.get("call_ended"):
                                self._collecting_phone = True
                                logger.info(f"[Standard:{self.session.call_id}] Agent said 'send' without number — re-activating phone collection")

                if not pending:
                    return

                tc_list = [
                    {
                        "id": p["id"], "type": "function",
                        "function": {"name": p["name"], "arguments": p["arguments"]},
                    }
                    for p in (pending[k] for k in sorted(pending))
                ]
                self.history.append({
                    "role": "assistant",
                    "content": full_text or None,
                    "tool_calls": tc_list,
                })
                for tc in tc_list:
                    try:
                        args = json.loads(tc["function"]["arguments"])
                    except json.JSONDecodeError:
                        args = {}
                    result = await self._run_tool(tc["function"]["name"], args)
                    self.history.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": result,
                    })
                    # If end_call was invoked, stop immediately — don't generate another LLM turn.
                    if tc["function"]["name"] == "end_call":
                        self._conv_state["call_ended"] = True
                        return
        finally:
            # Signal TTS worker to drain and stop, then wait for all audio to finish
            await tts_queue.put(None)
            await tts_task

    async def _llm_turn(self) -> str:
        """Non-streaming LLM turn used by generate_welcome."""
        config = self.session.config
        model = config.get("llm_model", "gpt-4.1-mini")
        tools = self._build_tools()

        for _ in range(5):
            resp = await self.client.chat.completions.create(
                model=model,
                messages=self.history,
                stream=False,
                temperature=config.get("llm_temperature", 0.7),
                max_tokens=config.get("llm_max_tokens", 150),
                **({"tools": tools, "tool_choice": "auto"} if tools else {}),
            )
            msg = resp.choices[0].message

            if msg.tool_calls:
                self.history.append({"role": "assistant", "content": None,
                                     "tool_calls": [tc.model_dump() for tc in msg.tool_calls]})
                for tc in msg.tool_calls:
                    try:
                        args = json.loads(tc.function.arguments)
                    except json.JSONDecodeError:
                        args = {}
                    result = await self._run_tool(tc.function.name, args)
                    self.history.append({"role": "tool", "tool_call_id": tc.id, "content": result})
                continue

            text = (msg.content or "").strip()
            if text:
                self.history.append({"role": "assistant", "content": text})
                self.session.transcript_log.append({
                    "role": "agent", "text": text,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
            return text
        return ""

    @staticmethod
    def _detect_language(text: str) -> str:
        import re
        devanagari = re.findall(r"[\u0900-\u097F]", text)
        return "hi" if len(devanagari) > max(len(text) * 0.05, 2) else "en"

    @staticmethod
    def _mp3_to_pcm24k(mp3_bytes: bytes) -> bytes:
        import io
        import av
        import numpy as np

        container = av.open(io.BytesIO(mp3_bytes))
        resampler = av.AudioResampler(format="s16", layout="mono", rate=24000)
        frames: list[np.ndarray] = []
        for frame in container.decode(audio=0):
            for rf in resampler.resample(frame):
                frames.append(rf.to_ndarray().flatten())
        for rf in resampler.resample(None):
            frames.append(rf.to_ndarray().flatten())
        if not frames:
            return b""
        return np.concatenate(frames).astype(np.int16).tobytes()

    async def _synthesize(self, text: str) -> None:
        self.session.is_agent_speaking = True
        self._tts_start_time = time.monotonic()  # Task 3: grace-period start
        # Notify session that a new agent turn is starting — resets turn
        # recording accumulator so all ElevenLabs chunks in this sentence
        # share one wall-clock anchor (no inter-chunk gaps in recording).
        if hasattr(self.session, "start_agent_turn"):
            self.session.start_agent_turn()
        try:
            tts_provider = self.session.config.get("tts_provider", "openai")
            if tts_provider == "elevenlabs":
                try:
                    await asyncio.wait_for(self._synthesize_elevenlabs(text), timeout=10.0)
                except asyncio.TimeoutError:
                    logger.warning(
                        f"[Standard:{self.session.call_id}] ElevenLabs timeout — falling back to OpenAI TTS"
                    )
                    tts_voice = self.session.config.get("tts_voice", "nova")
                    await self._synthesize_openai_streaming(text, tts_voice)
            elif tts_provider == "google":
                await self._synthesize_google(text)
            else:
                tts_voice = self.session.config.get("tts_voice", "nova")
                await self._synthesize_openai_streaming(text, tts_voice)
        except Exception as e:
            logger.error(f"[Standard:{self.session.call_id}] TTS error: {e}")
        finally:
            # Drain any remaining audio still in the output buffer
            await self.session._send_audio_to_ivr(flush=True)
            # Flush the turn buffer to the recording before clearing speaking flag
            if hasattr(self.session, "end_agent_turn"):
                self.session.end_agent_turn()
            self.session.is_agent_speaking = False

    async def _synthesize_elevenlabs(self, text: str) -> None:
        """ElevenLabs streaming TTS — real Indian accent, first audio in ~300ms."""
        api_key = os.getenv("ELEVENLABS_API_KEY", "")
        voice_id = (
            self.session.config.get("elevenlabs_voice_id")
            or self.session.config.get("tts_voice_id")
            or os.getenv("ELEVENLABS_VOICE_ID", "")
        )
        # eleven_flash_v2_5 = ~75ms TTFB (vs 500-800ms for multilingual_v2).
        # Flash supports Hindi/Hinglish natively. Use it unless the caller
        # explicitly overrides to a slower model for higher quality.
        elevenlabs_model = self.session.config.get("elevenlabs_model", "eleven_flash_v2_5")
        if not api_key or not voice_id:
            logger.error(
                f"[Standard:{self.session.call_id}] ElevenLabs: "
                "ELEVENLABS_API_KEY or ELEVENLABS_VOICE_ID not set — falling back to OpenAI TTS"
            )
            tts_voice = self.session.config.get("tts_voice", "alloy")
            await self._synthesize_openai_streaming(text, tts_voice)
            return

        url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream"
        # optimize_streaming_latency=4 = max latency reduction; no style/speaker_boost
        # which add server-side processing time and are inaudible over 8kHz PSTN.
        params = {"output_format": "pcm_24000", "optimize_streaming_latency": 4}
        # TTS Speed — numeric value takes priority (set by slider/input in dashboard)
        # Legacy label fallback for backward compatibility
        _raw_speed = self.session.config.get("tts_speed_value")
        if _raw_speed is not None:
            try:
                tts_speed_value = float(_raw_speed)
                tts_speed_value = max(0.5, min(2.0, tts_speed_value))
            except (ValueError, TypeError):
                tts_speed_value = 1.0
        else:
            tts_speed_label = str(self.session.config.get("tts_speed") or "normal").strip().lower()
            tts_speed_map = {"slow": 0.75, "normal": 1.0, "fast": 1.2, "rapid": 1.4}
            tts_speed_value = tts_speed_map.get(tts_speed_label, 1.0)

        text = normalize_tts_text(text)

        # Read per-agent voice settings — fall back to sensible conversational defaults.
        # stability: 0.5 = natural variation (0.0 = very variable, 1.0 = robotic/consistent)
        # style: 0.2 = slight expressiveness (0.0 = completely flat, 1.0 = very dramatic)
        _stability = float(self.session.config.get("elevenlabs_stability") or 0.5)
        _stability = max(0.0, min(1.0, _stability))
        _style = float(self.session.config.get("elevenlabs_style") or 0.2)
        _style = max(0.0, min(1.0, _style))

        payload = {
            "text": text,
            "model_id": elevenlabs_model,
            "voice_settings": {
                "stability": _stability,
                "similarity_boost": 0.80,
                "style": _style,
                "use_speaker_boost": False,
                "speed": tts_speed_value,
            },
        }
        headers = {"xi-api-key": api_key, "Content-Type": "application/json"}

        logger.info(f"[Standard:{self.session.call_id}] ElevenLabs TTS: {text[:80]!r}")
        http_client = await get_http_client()
        async with http_client.stream("POST", url, params=params, json=payload, headers=headers) as resp:
            if resp.status_code != 200:
                # No audio sent yet — safe to fall back to OpenAI TTS
                body = await resp.aread()
                logger.warning(
                    f"[Standard:{self.session.call_id}] ElevenLabs HTTP {resp.status_code} — "
                    f"falling back to OpenAI TTS. Detail: {body[:150]}"
                )
                tts_voice = self.session.config.get("tts_voice", "nova")
                await self._synthesize_openai_streaming(text, tts_voice)
                return
            # Batch audio chunks to ~200ms before sending.
            audio_batch = bytearray()
            audio_started = False  # track whether any audio has been sent to caller
            try:
                async for chunk in resp.aiter_bytes(chunk_size=4800):
                    if self.session._cancel_tts.is_set():
                        break
                    if chunk:
                        pcm_8k = AudioResampler.downsample_24k_to_8k(chunk)
                        if pcm_8k:
                            audio_batch.extend(pcm_8k)
                            if len(audio_batch) >= 1600:  # ~200ms at 8kHz/16bit
                                await self.session._send_audio_to_ivr(bytes(audio_batch), skip_dsp=True)
                                audio_batch.clear()
                                audio_started = True
            except Exception as _stream_err:
                # Mid-stream error — if audio has already started playing, do NOT
                # switch to a different voice (jarring for the caller). Just stop.
                if audio_started:
                    logger.warning(
                        f"[Standard:{self.session.call_id}] ElevenLabs mid-stream error "
                        f"(audio already playing — not switching voice): {_stream_err}"
                    )
                    return
                # No audio sent yet — safe to fall back
                logger.warning(
                    f"[Standard:{self.session.call_id}] ElevenLabs stream error before audio — "
                    f"falling back to OpenAI TTS: {_stream_err}"
                )
                tts_voice = self.session.config.get("tts_voice", "nova")
                await self._synthesize_openai_streaming(text, tts_voice)
                return
            # Flush any remaining audio
            if audio_batch and not self.session._cancel_tts.is_set():
                await self.session._send_audio_to_ivr(bytes(audio_batch), skip_dsp=True)

    async def _synthesize_openai_streaming(self, text: str, voice: str) -> None:
        """OpenAI TTS with streaming — starts playing first chunk in ~300ms."""
        CHUNK = 4800  # 100ms @ 24kHz 16-bit mono = 4800 bytes
        OPENAI_VALID_VOICES = {"nova", "shimmer", "echo", "onyx", "fable", "alloy", "ash", "sage", "coral"}
        openai_voice = voice if voice in OPENAI_VALID_VOICES else "nova"
        text = normalize_tts_text(text)
        logger.info(f"[Standard:{self.session.call_id}] OpenAI TTS ({openai_voice}): {text[:80]!r}")
        try:
            async with self.client.audio.speech.with_streaming_response.create(
                model="tts-1", voice=openai_voice, input=text, response_format="pcm"
            ) as resp:
                # Batch two 100ms chunks → 200ms per WebSocket send.
                # Reduces WS message rate ~2× vs sending each chunk individually.
                audio_batch = bytearray()
                async for chunk in resp.iter_bytes(chunk_size=CHUNK):
                    if self.session._cancel_tts.is_set():
                        break
                    if chunk:
                        pcm_8k = AudioResampler.downsample_24k_to_8k(chunk)
                        if pcm_8k:
                            audio_batch.extend(pcm_8k)
                            if len(audio_batch) >= 1600:  # ~200ms at 8kHz/16bit
                                await self.session._send_audio_to_ivr(bytes(audio_batch))
                                audio_batch.clear()
                if audio_batch and not self.session._cancel_tts.is_set():
                    await self.session._send_audio_to_ivr(bytes(audio_batch))
        except Exception as e:
            logger.error(f"[Standard:{self.session.call_id}] OpenAI TTS error: {e}")

    async def _synthesize_google(self, text: str) -> None:
        """gTTS fallback: Indian English / Hindi."""
        import io
        from gtts import gTTS

        lang = self._detect_language(text)
        tld = "co.in" if lang == "en" else "com"
        loop = asyncio.get_event_loop()

        def _make_mp3() -> bytes:
            buf = io.BytesIO()
            gTTS(text=text, lang=lang, tld=tld, slow=False).write_to_fp(buf)
            return buf.getvalue()

        logger.info(f"[Standard:{self.session.call_id}] gTTS ({lang}): {text[:60]!r}")
        mp3_bytes = await loop.run_in_executor(None, _make_mp3)
        pcm_24k = self._mp3_to_pcm24k(mp3_bytes)
        pcm_8k = AudioResampler.downsample_24k_to_8k(pcm_24k)
        if not self.session._cancel_tts.is_set():
            await self.session._send_audio_to_ivr(pcm_8k)

    async def generate_welcome(self) -> None:
        # welcome_message is the literal opening line. The legacy default
        # ("Greet the user...") is a meta-instruction, not a greeting — fall
        # back to a real greeting so the bot doesn't read the instruction aloud.
        welcome_text = (self.session.config.get("welcome_message") or "").strip()
        if not welcome_text or welcome_text == "Greet the user and offer your assistance.":
            welcome_text = "Hello! How can I help you today?"
        # Speak the configured welcome message verbatim — do NOT pass it through
        # the LLM as a user message, which caused the LLM to *respond* to the
        # greeting instead of *saying* it (e.g. "आप कैसे हैं?" → LLM replies
        # "मैं ठीक हूँ, धन्यवाद" rather than speaking the welcome text itself).
        self.history.append({"role": "assistant", "content": welcome_text})
        self.session._cancel_tts.clear()
        await self._synthesize(welcome_text)

    async def _run_tool(self, name: str, args: dict) -> str:
        if name == "end_call":
            if getattr(self.session, '_transferred', False):
                logger.info(f"[Standard:{self.session.call_id}] end_call blocked — call already transferred")
                return "Call has been transferred to a human agent."
            # Set flag immediately so any new transcripts arriving during the TTS wait
            # are dropped by _build_state_reminder and do NOT trigger another LLM turn.
            self._conv_state["call_ended"] = True
            # Step 1: Wait up to 3s for TTS to START (goodbye audio may not have begun yet)
            logger.info(f"[Standard:{self.session.call_id}] end_call: waiting for TTS to start...")
            for _ in range(30):
                await asyncio.sleep(0.1)
                if self.session.is_agent_speaking:
                    break
            # Step 2: Wait for TTS to fully FINISH playing
            logger.info(f"[Standard:{self.session.call_id}] end_call: waiting for TTS to finish...")
            for _ in range(80):
                await asyncio.sleep(0.2)
                if not self.session.is_agent_speaking:
                    break
            # Step 3: Short buffer so last audio bytes reach caller's ear
            await asyncio.sleep(0.5)
            logger.info(f"[Standard:{self.session.call_id}] end_call: TTS done, hanging up")
            await self.session._end_call()
            return "Call ended."
        if name == "transfer_call":
            reason = (args or {}).get("reason", "")
            transfer_number = (
                self.session.config.get("transfer_phone_number")
                or os.getenv("TRANSFER_PHONE_NUMBER", "")
            )
            _lang = _detect_conv_language(self.history)
            _transfer_msg = (
                "बिल्कुल! मैं आपको हमारी sales team से connect कर रही हूँ। एक moment please."
                if _lang in ("hi", "multi")
                else "Sure! Connecting you to our team right away. One moment please."
            )
            _no_number_msg = (
                "मैं आपको हमारी team से connect कर रही हूँ। एक moment please."
                if _lang in ("hi", "multi")
                else "Let me connect you to our team. One moment please."
            )
            if not transfer_number:
                logger.warning(f"[Standard:{self.session.call_id}] transfer_call called but no transfer_phone_number configured")
                await self._synthesize(_no_number_msg)
                return "No transfer number configured."
            logger.info(f"[Standard:{self.session.call_id}] Transfer requested — reason: {reason} → {transfer_number}")
            await self._synthesize(_transfer_msg)
            await asyncio.sleep(1.5)
            # self.session is PlivoCallSession — call transfer directly
            if hasattr(self.session, 'transfer_call'):
                try:
                    await self.session.transfer_call(transfer_number)
                    # Stop the pipeline from listening after transfer
                    await asyncio.sleep(2.0)
                    await self.session._end_call()
                except Exception as _xfer_err:
                    logger.error(
                        f"[Standard:{self.session.call_id}] transfer_call failed: {_xfer_err}",
                        exc_info=True,
                    )
                    _fail_msg = (
                        "माफ़ करें, अभी transfer नहीं हो पाया। लेकिन मैं आपकी मदद कर सकता हूँ।"
                        if _lang in ("hi", "multi")
                        else "Sorry, the transfer failed. But I'm here to help you directly."
                    )
                    await self._synthesize(_fail_msg)
                    self._conv_state["escalation_requested"] = False
            else:
                # Transfer not supported on this session type — tell the user
                # and continue the conversation instead of silently hanging up.
                logger.warning(f"[Standard:{self.session.call_id}] transfer_call method not found — informing user and continuing")
                _unavailable_msg = (
                    "माफ़ करें, अभी transfer की सुविधा available नहीं है। लेकिन मैं आपकी मदद कर सकता हूँ।"
                    if _lang in ("hi", "multi")
                    else "I'm sorry, live transfer isn't available right now, but I'm here to help you directly."
                )
                await self._synthesize(_unavailable_msg)
                self._conv_state["escalation_requested"] = False
            return f"Call transferred to {transfer_number}."
        config = self.session.config
        tools_cfg = config.get("tools") or {}
        webhooks = tools_cfg.get("webhooks", [])
        import re as _re
        def _safe(n): return _re.sub(r'[^a-zA-Z0-9_-]', '_', n).strip('_') or "webhook_tool"
        webhook = next((w for w in webhooks if _safe(w.get("name", "")) == name), None)
        if webhook:
            url = webhook["url"]
            method = webhook.get("method", "POST").upper()
            payload = {"tool_name": webhook["name"], **args}  # original name in payload
            try:
                client = await get_http_client()
                if method == "GET":
                    resp = await client.get(url, params={k: str(v) for k, v in payload.items()})
                else:
                    resp = await client.post(url, json=payload)
                return resp.text[:2000]
            except Exception as e:
                return f"Tool '{name}' failed: {e}"
        return f"Unknown tool: {name}"

    def _build_tools(self) -> list:
        config = self.session.config

        # FIX #9: end_call must ALWAYS be first in the list regardless of tools_enabled.
        # The previous code reset result=[] when tools_enabled=True, dropping end_call.
        end_call_tool = {
            "type": "function",
            "function": {
                "name": "end_call",
                "description": "Hang up and end the phone call immediately. Call this as soon as the conversation is complete.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        }

        transfer_call_tool = {
            "type": "function",
            "function": {
                "name": "transfer_call",
                "description": (
                    "Transfer the call to a human agent. Use this ONLY when the user "
                    "explicitly asks to speak to a human, manager, agent, or real person. "
                    "Do NOT call this for pricing questions — answer those from the KB. "
                    "Examples: 'mujhe kisi insaan se baat karni hai', 'transfer karo', "
                    "'manager se baat karni hai', 'speak to a human'."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "reason": {
                            "type": "string",
                            "description": "Reason for transfer: human_requested, complaint, escalation",
                        }
                    },
                    "required": ["reason"],
                },
            },
        }

        if not config.get("tools_enabled", False):
            # transfer_call is available if transfer_phone_number is configured
            if config.get("transfer_phone_number") or os.getenv("TRANSFER_PHONE_NUMBER", ""):
                return [end_call_tool, transfer_call_tool]
            return [end_call_tool]

        result = [end_call_tool]  # Start with end_call, then add the rest
        if config.get("transfer_phone_number") or os.getenv("TRANSFER_PHONE_NUMBER", ""):
            result.append(transfer_call_tool)
        tools_cfg = config.get("tools") or {}
        builtin = tools_cfg.get("builtin", {})
        builtin_specs = {
            "get_current_time": {
                "description": "Get current date and time.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
            "calculate": {
                "description": "Evaluate a math expression.",
                "parameters": {
                    "type": "object",
                    "properties": {"expression": {"type": "string"}},
                    "required": ["expression"],
                },
            },
            "web_search": {
                "description": "Search the web.",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            },
            "lookup_weather": {
                "description": "Get current weather.",
                "parameters": {
                    "type": "object",
                    "properties": {"location": {"type": "string"}},
                    "required": ["location"],
                },
            },
        }
        for key, spec in builtin_specs.items():
            if builtin.get(key, False):
                result.append({"type": "function", "function": {"name": key, **spec}})

        import re as _re
        for wh in tools_cfg.get("webhooks", []):
            if not (wh.get("name") and wh.get("url")):
                continue
            safe_name = _re.sub(r'[^a-zA-Z0-9_-]', '_', wh["name"]).strip('_') or "webhook_tool"
            params = wh.get("parameters") or {}
            result.append({
                "type": "function",
                "function": {
                    "name": safe_name,
                    "description": wh.get("description", f"Call {wh['name']}"),
                    "parameters": {
                        "type": "object",
                        "properties": params.get("properties", {}),
                        "required": params.get("required", []),
                    },
                },
            })
        return result

    async def close(self) -> None:
        pass


# ─── IVR Call Session ─────────────────────────────────────────────


class IVRCallSession:
    """Manages a single IVR Solutions phone call."""

    BUFFER_SIZE = 6  # 6×20ms = 120ms batches → fewer pipeline calls, smoother VAD

    # FIX #7: Cap the rolling audio recording buffer at MAX_RECORDING_CHUNKS.
    # At 8kHz/20ms chunks, 30 minutes = 90,000 chunks.  Cap at 60 min = 180,000
    # chunks but also limit by bytes to keep RAM bounded.
    MAX_RECORDING_BYTES = 60 * 1024 * 1024  # 60 MB per track maximum

    def __init__(self, websocket: WebSocket, agent_config: dict):
        self.ws = websocket
        self.config = agent_config
        self.call_id = str(uuid.uuid4())[:12]
        self.stream_sid: str | None = None
        self.call_sid: str | None = None

        self._media_buf: list[bytes] = []
        self._chunk_count = 0
        self._seq = 0
        self._running = True
        self._cancel_tts = asyncio.Event()
        self.is_agent_speaking = False
        self._agent_speech_end_time: float = 0.0
        self._last_user_speech_time: float = time.monotonic()
        self.transcript_log: list[dict] = []
        self.call_start: datetime | None = None
        self._pending_marks: set[str] = set()
        self.pipeline: RealtimePipeline | StandardPipeline | None = None

        # FIX #7: Track total bytes to enforce memory cap on recording buffers
        self._user_audio_chunks: list[tuple[int, bytes]] = []
        self._agent_audio_chunks: list[tuple[int, bytes]] = []
        self._user_recording_bytes: int = 0
        self._agent_recording_bytes: int = 0
        self._recording_start: float = time.monotonic()  # set immediately so welcome is recorded

        # Audio output buffer — accumulate PCM before sending as one WS media event.
        # Sends when: (a) >= 8000 bytes (5×1600, ≈500ms), OR
        #             (b) >40ms since last send (prevents audio sticking in buffer),
        #             OR (c) flush=True at sentence end.
        self._audio_out_buf: bytearray = bytearray()
        self._last_audio_send_time: float = 0.0

    # ── Public entry point ─────────────────────────────────────────

    async def run(self) -> None:
        self.call_start = datetime.now(timezone.utc)
        logger.info(f"[IVR:{self.call_id}] Session started for agent '{self.config.get('name')}'")
        try:
            await self._send_connected()
            await self._receive_loop()
        except WebSocketDisconnect:
            logger.info(f"[IVR:{self.call_id}] WebSocket disconnected")
        except Exception as e:
            logger.error(f"[IVR:{self.call_id}] Session error: {e}", exc_info=True)
        finally:
            await self._cleanup()

    # ── Protocol helpers ───────────────────────────────────────────

    async def _send_connected(self) -> None:
        await self.ws.send_json({"event": "connected"})
        logger.info(f"[IVR:{self.call_id}] Sent connected")

    def _process_telephony_audio(self, pcm_8k: bytes) -> bytes:
        """PSTN telephony DSP for maximum voice clarity."""
        try:
            import numpy as np
            from scipy import signal as _signal

            if not pcm_8k or len(pcm_8k) < 4:
                return pcm_8k or b""

            samples = np.frombuffer(pcm_8k, dtype=np.int16).astype(np.float32)

            if not hasattr(self, "_dsp_state"):
                sos_bp = _signal.butter(4, [300, 3400], btype="band", fs=8000, output="sos")
                b_pk, a_pk = _signal.iirpeak(2500, 8.0, fs=8000)
                self._dsp_state = {
                    "sos_bp": sos_bp,
                    "bp_zi": _signal.sosfilt_zi(sos_bp) * 0.0,
                    "b_pk": b_pk,
                    "a_pk": a_pk,
                    "pk_zi": _signal.lfilter_zi(b_pk, a_pk) * 0.0,
                    "compressor_env": 0.0,
                    "threshold": 32768.0 * (10 ** (-18.0 / 20.0)),
                    "attack_c": float(np.exp(-1.0 / (0.005 * 8000))),
                    "release_c": float(np.exp(-1.0 / (0.050 * 8000))),
                }

            state = self._dsp_state

            samples, state["bp_zi"] = _signal.sosfilt(state["sos_bp"], samples, zi=state["bp_zi"])

            boosted, state["pk_zi"] = _signal.lfilter(
                state["b_pk"], state["a_pk"], samples, zi=state["pk_zi"]
            )
            samples = samples + 0.25 * boosted

            # Vectorised envelope follower via scipy.signal.lfilter (runs in C).
            abs_s = np.abs(samples).astype(np.float64)
            env_prev = float(state["compressor_env"])
            a_c = state["attack_c"]
            r_c = state["release_c"]
            att_env, _ = _signal.lfilter([1.0 - a_c], [1.0, -a_c], abs_s, zi=np.array([env_prev]))
            rel_env, _ = _signal.lfilter([1.0 - r_c], [1.0, -r_c], abs_s, zi=np.array([env_prev]))
            envs = np.where(abs_s >= np.roll(abs_s, 1), att_env, rel_env).astype(np.float32)
            state["compressor_env"] = float(envs[-1])

            threshold = state["threshold"]
            gain = np.where(
                envs > threshold,
                (threshold / np.maximum(envs, 1e-6)) ** 0.5,
                1.0,
            )
            samples = samples * gain

            peak_limit = 32768.0 * (10 ** (-1.0 / 20.0))
            peak = np.abs(samples).max()
            if peak > peak_limit:
                samples = peak_limit * np.tanh(samples / peak_limit)

            return np.clip(samples, -32768, 32767).astype(np.int16).tobytes()
        except Exception as e:
            logger.warning(f"[IVR:{self.call_id}] DSP error: {e}, using raw audio")
            return pcm_8k

    async def _send_audio_to_ivr(
        self, pcm_8k: bytes = b"", skip_dsp: bool = False, flush: bool = False
    ) -> None:
        """Buffer outbound PCM and send as a single media event + mark per batch.

        Accumulates up to 6 × 1600-byte chunks (≈600ms) before sending, which
        cuts WebSocket message rate from ~5/sec to ~1-2/sec and removes jitter.

        Pass flush=True to drain the buffer immediately (called from _synthesize
        finally so the last partial chunk is always sent before is_agent_speaking
        is cleared).
        """
        if pcm_8k:
            if not skip_dsp:
                pcm_8k = self._process_telephony_audio(pcm_8k)
            if pcm_8k:
                # Record as soon as bytes arrive (not at flush time) so the
                # recording has the same per-chunk DSP state that was applied.
                if self._agent_recording_bytes < self.MAX_RECORDING_BYTES:
                    offset_samples = int((time.monotonic() - self._recording_start) * 8000)
                    self._agent_audio_chunks.append((offset_samples, pcm_8k))
                    self._agent_recording_bytes += len(pcm_8k)
                self._audio_out_buf.extend(pcm_8k)

        _now = time.monotonic()
        # Send when: flush requested, buffer >= 5 chunks (≈500ms), OR 40ms timeout
        should_send = (
            flush
            or len(self._audio_out_buf) >= 8000
            or (_now - self._last_audio_send_time) > 0.04
        )

        if not should_send or not self._audio_out_buf:
            return

        # On barge-in, discard buffered audio rather than sending it
        if self._cancel_tts.is_set():
            self._audio_out_buf.clear()
            return

        data = bytes(self._audio_out_buf)
        self._audio_out_buf.clear()
        self._last_audio_send_time = _now

        try:
            self._seq += 1
            await self.ws.send_json({
                "event": "media",
                "streamSid": self.stream_sid,
                "media": {"payload": base64.b64encode(data).decode()},
            })
            self._seq += 1
            mark_id = f"m-{self._seq}"
            self._pending_marks.add(mark_id)
            await self.ws.send_json({
                "event": "mark",
                "streamSid": self.stream_sid,
                "mark": {"name": mark_id},
            })
            self._agent_speech_end_time = time.monotonic()
        except Exception as e:
            logger.warning(f"[IVR:{self.call_id}] Send audio error: {e}")

    async def _end_call(self) -> None:
        logger.info(f"[IVR:{self.call_id}] end_call tool → hanging up")
        self._running = False
        try:
            await self.ws.close()
        except Exception:
            pass

    async def _send_clear(self) -> None:
        """Send IVR clear event, preceded by a 50ms linear fade-out of buffered audio.

        A hard clear with audio still in the buffer causes a mid-syllable pop/click.
        Fading the last 50ms (400 samples) to silence before clearing eliminates this.
        """
        try:
            if self._audio_out_buf:
                _buf = bytes(self._audio_out_buf)
                self._audio_out_buf.clear()
                _n_samples = len(_buf) // 2
                if _n_samples > 0:
                    # Fade the last 50ms (400 samples). If buffer is shorter, fade all of it.
                    _FADE_SAMPLES = min(400, _n_samples)
                    _fade_start = _n_samples - _FADE_SAMPLES
                    samples = list(struct.unpack_from(f"<{_n_samples}h", _buf))
                    for i in range(_FADE_SAMPLES):
                        gain = 1.0 - (i + 1) / _FADE_SAMPLES  # 1.0 → 0.0
                        samples[_fade_start + i] = int(samples[_fade_start + i] * gain)
                    _buf = struct.pack(f"<{_n_samples}h", *samples)
                    await self.ws.send_json({
                        "event": "media",
                        "streamSid": self.stream_sid,
                        "media": {"payload": base64.b64encode(_buf).decode()},
                    })
            if self.stream_sid:
                await self.ws.send_json({"event": "clear", "streamSid": self.stream_sid})
        except Exception:
            pass

    # ── Receive loop ───────────────────────────────────────────────

    async def _receive_loop(self) -> None:
        while self._running:
            try:
                raw = await self.ws.receive_text()
            except WebSocketDisconnect:
                break
            except Exception as e:
                logger.info(f"[IVR:{self.call_id}] Receive error: {e}")
                break

            try:
                packet = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning(f"[IVR:{self.call_id}] Non-JSON message: {raw[:100]}")
                continue

            event = packet.get("event")
            if event == "start":
                await self._handle_start(packet)
            elif event == "media":
                await self._handle_media(packet)
            elif event == "dtmf":
                await self._handle_dtmf(packet)
            elif event == "mark":
                await self._handle_mark(packet)
            elif event == "stop":
                logger.info(f"[IVR:{self.call_id}] Stop event received")
                self._running = False
            elif event == "connected":
                pass
            else:
                logger.info(f"[IVR:{self.call_id}] Unknown event: {event} — {raw[:200]}")

    # ── Event handlers ─────────────────────────────────────────────

    async def _handle_start(self, packet: dict) -> None:
        start = packet.get("start", {})
        self.stream_sid = (
            start.get("streamSid") or start.get("stream_sid") or
            packet.get("streamSid") or packet.get("stream_sid", "")
        )
        self.call_sid = start.get("callSid") or start.get("call_sid", "")
        self.caller_phone = start.get("from") or start.get("callFrom") or start.get("caller") or None
        media_fmt = start.get("mediaFormat") or start.get("media_format", {})
        logger.info(
            f"[IVR:{self.call_id}] Start: stream_sid={self.stream_sid!r} "
            f"call_sid={self.call_sid!r} format={media_fmt} "
            f"full_packet={json.dumps(packet)[:300]}"
        )
        await self._init_pipeline()
        await self._send_welcome()
        asyncio.create_task(self._silence_watchdog())

    async def _handle_media(self, packet: dict) -> None:
        media = packet.get("media", {})
        payload = media.get("payload", "")
        if not payload:
            return

        if not hasattr(self, '_first_media_logged'):
            logger.info(f"[IVR:{self.call_id}] First media packet received, payload length: {len(payload)}")
            self._first_media_logged = True

        pcm = base64.b64decode(payload)
        now = time.monotonic()
        # FIX #7: Only record user audio if under the memory cap
        if self._user_recording_bytes < self.MAX_RECORDING_BYTES:
            offset_samples = int((now - self._recording_start) * 8000)
            self._user_audio_chunks.append((offset_samples, pcm))
            self._user_recording_bytes += len(pcm)

        self._media_buf.append(pcm)
        self._chunk_count += 1

        if self._chunk_count >= self.BUFFER_SIZE:
            merged = b"".join(self._media_buf)
            self._media_buf = []
            self._chunk_count = 0
            if self.pipeline:
                asyncio.create_task(self.pipeline.send_audio(merged))
            else:
                logger.error(f"[IVR:{self.call_id}] Pipeline not initialized!")

    async def _handle_dtmf(self, packet: dict) -> None:
        digit = packet.get("dtmf", {}).get("digit", "")
        logger.info(f"[IVR:{self.call_id}] DTMF: {digit}")

    async def _handle_mark(self, packet: dict) -> None:
        name = packet.get("mark", {}).get("name", "")
        self._pending_marks.discard(name)
        if not self._pending_marks:
            self.is_agent_speaking = False

    # ── Pipeline initialization ────────────────────────────────────

    async def _init_pipeline(self) -> None:
        llm_provider = self.config.get("llm_provider", "openai")
        pipeline_type = self.config.get("pipeline_type", "standard")
        # pipeline_type from dashboard takes priority; fall back to legacy use_realtime flag
        if pipeline_type == "realtime":
            use_realtime = True
        elif pipeline_type == "standard":
            use_realtime = False
        else:
            # legacy: agents without pipeline_type set use use_realtime flag
            use_realtime = (
                llm_provider == "openai"
                and self.config.get("use_realtime", False)
            )
        if use_realtime:
            self.pipeline = RealtimePipeline(self)
        else:
            self.pipeline = StandardPipeline(self)
        await self.pipeline.start()
        logger.info(
            f"[IVR:{self.call_id}] Pipeline: {'realtime' if use_realtime else 'standard'}"
        )

    async def _send_welcome(self) -> None:
        try:
            await self.pipeline.generate_welcome()
        except Exception as e:
            logger.error(f"[IVR:{self.call_id}] Welcome error: {e}", exc_info=True)

    async def _silence_watchdog(self) -> None:
        """Two-tier silence handler: re-prompt once at the midpoint, hang up at full timeout.

        Tier 1 — at hangup_after/2 seconds: speak a language-matched re-prompt
                  ("सर, क्या आप सुन पा रहे हैं?") and reset _last_user_speech_time
                  so the user gets another full window to respond.
        Tier 2 — at hangup_after seconds after the re-prompt: hang up.

        The countdown only starts after the agent finishes speaking (POST_AGENT_GRACE).
        _last_user_speech_time is only updated by real user speech — never by agent audio.
        """
        hangup_after = self.config.get("hangup_after_silence", 25)
        if hangup_after <= 0:
            return

        # Grace period after agent finishes speaking before countdown starts.
        POST_AGENT_GRACE = 6.0
        # Fire the re-prompt at half the hangup window.
        reprompt_after = hangup_after / 2

        # Wait for bot to finish its welcome message before starting watchdog
        await asyncio.sleep(5.0)

        agent_finished_at: float | None = None
        reprompt_sent: bool = False

        while self._running:
            await asyncio.sleep(1.0)
            if not self._running:
                break

            # While agent is speaking or processing, reset the grace timer
            # but do NOT touch _last_user_speech_time — that's only for real user speech.
            if self.is_agent_speaking or (self.pipeline and getattr(self.pipeline, '_processing', False)):
                agent_finished_at = None
                reprompt_sent = False  # reset so we can re-prompt on next silence window
                continue

            # Track when agent finished speaking
            if agent_finished_at is None:
                agent_finished_at = time.monotonic()

            # Don't start countdown until grace period has passed
            if (time.monotonic() - agent_finished_at) < POST_AGENT_GRACE:
                continue

            since_last_user = time.monotonic() - self._last_user_speech_time

            # Tier 1: re-prompt once at the midpoint
            if since_last_user > reprompt_after and not reprompt_sent:
                reprompt_sent = True
                lang = "hi"
                if self.pipeline:
                    try:
                        from helpers.language_detector import _detect_conv_language  # noqa
                        lang = _detect_conv_language(getattr(self.pipeline, 'history', []))
                    except Exception:
                        pass
                if lang in ("hi", "multi"):
                    reprompt_text = "सर, क्या आप सुन पा रहे हैं?"
                else:
                    reprompt_text = "Hello, are you still there?"
                logger.info(
                    f"[IVR:{self.call_id}] Silence re-prompt at {since_last_user:.0f}s: {reprompt_text!r}"
                )
                if self.pipeline:
                    try:
                        await self.pipeline.say(reprompt_text)
                    except Exception:
                        pass
                # Reset the speech timer so the user gets a fresh window to reply
                self._last_user_speech_time = time.monotonic()
                continue

            # Tier 2: hang up after the full window expires post-reprompt
            if since_last_user > hangup_after:
                logger.info(
                    f"[IVR:{self.call_id}] Silence watchdog: "
                    f"no user speech for {since_last_user:.0f}s — hanging up"
                )
                await self._end_call()
                break

    # ── Cleanup ────────────────────────────────────────────────────

    async def _cleanup(self) -> None:
        logger.info(f"[IVR:{self.call_id}] Cleaning up")
        if self.pipeline:
            try:
                await self.pipeline.close()
            except Exception:
                pass

        call_end = datetime.now(timezone.utc)
        duration = int((call_end - self.call_start).total_seconds()) if self.call_start else 0
        room_name = f"ivr-{self.call_id}"

        recording_file = None
        RECORDINGS_DIR = "/tmp/recordings"
        os.makedirs(RECORDINGS_DIR, exist_ok=True)
        has_user = len(self._user_audio_chunks) > 0
        has_agent = len(self._agent_audio_chunks) > 0
        logger.info(
            f"[IVR:{self.call_id}] Audio chunks: "
            f"user={len(self._user_audio_chunks)} ({self._user_recording_bytes//1024}KB), "
            f"agent={len(self._agent_audio_chunks)} ({self._agent_recording_bytes//1024}KB)"
        )

        if has_user or has_agent:
            try:
                import numpy as np

                max_sample = 0
                for offset, pcm in self._user_audio_chunks:
                    end = offset + len(pcm) // 2
                    if end > max_sample:
                        max_sample = end
                for offset, pcm in self._agent_audio_chunks:
                    end = offset + len(pcm) // 2
                    if end > max_sample:
                        max_sample = end

                if max_sample > 0:
                    user_track = np.zeros(max_sample, dtype=np.int16)
                    agent_track = np.zeros(max_sample, dtype=np.int16)

                    for offset, pcm in self._user_audio_chunks:
                        samples = np.frombuffer(pcm, dtype=np.int16)
                        end = min(offset + len(samples), max_sample)
                        chunk_len = end - offset
                        if chunk_len > 0:
                            user_track[offset:end] = samples[:chunk_len]

                    for offset, pcm in self._agent_audio_chunks:
                        samples = np.frombuffer(pcm, dtype=np.int16)
                        end = min(offset + len(samples), max_sample)
                        chunk_len = end - offset
                        if chunk_len > 0:
                            agent_track[offset:end] = samples[:chunk_len]

                    stereo = np.empty(max_sample * 2, dtype=np.int16)
                    stereo[0::2] = agent_track
                    stereo[1::2] = user_track

                    recording_path = os.path.join(RECORDINGS_DIR, f"{room_name}.wav")
                    with wave.open(recording_path, "wb") as wf:
                        wf.setnchannels(2)
                        wf.setsampwidth(2)
                        wf.setframerate(8000)
                        wf.writeframes(stereo.tobytes())
                    recording_file = recording_path
                    size_kb = os.path.getsize(recording_path) // 1024
                    duration_sec = max_sample / 8000
                    logger.info(
                        f"[IVR:{self.call_id}] Recording saved: "
                        f"{size_kb}KB stereo WAV ({duration_sec:.1f}s)"
                    )
            except Exception as e:
                logger.error(f"[IVR:{self.call_id}] Failed to save recording: {e}")

        try:
            agent_id = self.config.get("id", "")
            agent_name = self.config.get("name", "")
            model = self.config.get("realtime_model", "gpt-4.1-mini-realtime-preview")
            for i, entry in enumerate(self.transcript_log):
                if entry.get("role") == "agent":
                    prompt = ""
                    for j in range(i - 1, -1, -1):
                        if self.transcript_log[j].get("role") == "user":
                            prompt = self.transcript_log[j].get("text", "")
                            break
                    obs = {
                        "run_id": room_name,
                        "agent_id": agent_id,
                        "agent_name": agent_name,
                        "room_name": room_name,
                        "model": model,
                        "provider": "openai",
                        "role": "assistant",
                        "prompt": prompt[:4000] if prompt else None,
                        "completion": entry.get("text", "")[:4000],
                        "status": "success",
                        "error_message": None,
                        "ttft_ms": None,
                        "total_latency_ms": None,
                        "input_tokens": len(prompt) // 4 if prompt else None,
                        "output_tokens": len(entry.get("text", "")) // 4,
                        "hallucination_score": None,
                        "hallucination_reason": None,
                        "sequence_id": i,
                    }
                    database.save_llm_observation(obs)
            logger.info(f"[IVR:{self.call_id}] LLM observations saved")
        except Exception as e:
            logger.error(f"[IVR:{self.call_id}] Failed to save LLM observations: {e}")

        call_record = {
            "room_name": room_name,
            "agent_id": self.config.get("id", ""),
            "agent_name": self.config.get("name", ""),
            "call_start": self.call_start.isoformat() if self.call_start else "",
            "call_end": call_end.isoformat(),
            "duration_seconds": duration,
            "transcript": self.transcript_log,
            "summary": None,
            "source": "ivr_solutions",
            "call_sid": self.call_sid,
            "stream_sid": self.stream_sid,
            "recording_file": recording_file,
        }
        try:
            database.save_call(self.call_id, self.config.get("id", ""), call_record)
            logger.info(f"[IVR:{self.call_id}] Call record saved ({duration}s)")
        except Exception as e:
            logger.error(f"[IVR:{self.call_id}] Failed to save call record: {e}")

        if self.transcript_log:
            asyncio.create_task(self._run_analysis(call_record))

    async def _run_analysis(self, call_record: dict) -> None:
        transcript_text = "\n".join(
            f"{e.get('role','?')}: {e.get('text','')}"
            for e in self.transcript_log
        )
        duration = call_record.get("duration_seconds", 0)
        agent_name = self.config.get("name", "Agent")
        analysis = None

        # Try LLM-based analysis first
        try:
            import openai as _oai
            client = _oai.AsyncOpenAI(api_key=OPENAI_API_KEY)
            analysis_prompt = (
                "Analyze this voice call transcript and return JSON with: "
                "call_score(0-100), outcome, summary(2-3 sentences), "
                "strengths(list), improvements(list). Return ONLY valid JSON."
            )
            resp = await client.chat.completions.create(
                model="gpt-4.1-mini",
                messages=[
                    {"role": "system", "content": analysis_prompt},
                    {"role": "user", "content": (
                        f"Agent: {agent_name}\nDuration: {duration}s\n\n{transcript_text}"
                    )},
                ],
                max_tokens=600, temperature=0.2,
            )
            raw = resp.choices[0].message.content or ""
            try:
                analysis = json.loads(raw)
            except json.JSONDecodeError:
                cleaned = raw.strip().lstrip("```json").lstrip("```").rstrip("```").strip()
                analysis = json.loads(cleaned)
            logger.info(f"[IVR:{self.call_id}] LLM analysis saved")
        except Exception as e:
            logger.warning(f"[IVR:{self.call_id}] LLM analysis failed ({e}), using rule-based fallback")

        # Rule-based fallback — always produces analytics even without LLM
        if not analysis:
            turns = self.transcript_log
            user_turns = [t for t in turns if t.get("role") == "user"]
            agent_turns = [t for t in turns if t.get("role") == "agent"]
            user_words = sum(len(t.get("text", "").split()) for t in user_turns)
            agent_words = sum(len(t.get("text", "").split()) for t in agent_turns)
            total_words = user_words + agent_words or 1
            talk_ratio = round(user_words / total_words, 2)
            score = min(100, max(30, 50 + len(turns) * 3 + min(duration // 10, 20)))
            outcome = "Completed" if duration > 30 else "Short call"
            # Build a brief summary from the last few agent lines
            last_lines = [t.get("text", "") for t in agent_turns[-3:] if t.get("text")]
            summary = " ".join(last_lines)[:300] or f"Call lasted {int(duration)}s with {len(turns)} exchanges."
            analysis = {
                "call_score": score,
                "outcome": outcome,
                "summary": summary,
                "talk_ratio": talk_ratio,
                "strengths": ["Call connected successfully"],
                "improvements": ["Enable OpenAI API credits for detailed AI analysis"],
                "rule_based": True,
            }

        call_record["analysis"] = analysis
        call_record["post_call_analysis"] = analysis
        call_record["summary"] = analysis.get("summary") or call_record.get("summary")
        try:
            database.save_call_update(self.call_id, call_record)
            logger.info(f"[IVR:{self.call_id}] Analysis saved (rule_based={analysis.get('rule_based', False)})")
        except Exception as e:
            logger.error(f"[IVR:{self.call_id}] Failed to save analysis: {e}")

        # POST to analytics webhook URL if configured
        analytics_cfg = self.config.get("analytics") or {}
        webhook_url = analytics_cfg.get("webhook_url", "").strip()
        if webhook_url and (webhook_url.startswith("http://") or webhook_url.startswith("https://")):
            try:
                # Run extractions if configured
                extractions = {}
                fields = [f.strip() for f in (analytics_cfg.get("extraction_fields") or []) if f.strip()]
                if analytics_cfg.get("extraction_enabled") and fields:
                    try:
                        import openai as _oai
                        transcript_text = "\n".join(
                            f"{e.get('role','?')}: {e.get('text','')}"
                            for e in self.transcript_log
                        )
                        ext_prompt = (
                            f"Extract the following fields from this call transcript: {', '.join(fields)}. "
                            "Return ONLY a JSON object with those keys. Use null if a value was not mentioned."
                        )
                        ext_client = _oai.AsyncOpenAI(api_key=OPENAI_API_KEY)
                        ext_resp = await ext_client.chat.completions.create(
                            model="gpt-4.1-mini",
                            messages=[
                                {"role": "system", "content": ext_prompt},
                                {"role": "user", "content": transcript_text},
                            ],
                            max_tokens=300, temperature=0.0,
                        )
                        raw_ext = (ext_resp.choices[0].message.content or "").strip()
                        raw_ext = raw_ext.lstrip("```json").lstrip("```").rstrip("```").strip()
                        extractions = json.loads(raw_ext)
                        logger.info(f"[IVR:{self.call_id}] Extractions: {extractions}")
                    except Exception as ex:
                        logger.warning(f"[IVR:{self.call_id}] Extraction failed: {ex}")

                webhook_payload = {
                    "call_id": self.call_id,
                    "agent_id": self.config.get("id", ""),
                    "agent_name": self.config.get("name", ""),
                    "duration_seconds": call_record.get("duration_seconds", 0),
                    "transcript": self.transcript_log,
                    "analysis": analysis,
                    "summary": call_record.get("summary", ""),
                    "call_start": call_record.get("call_start", ""),
                    "extractions": extractions,
                }
                http_client = await get_http_client()
                resp = await http_client.post(webhook_url, json=webhook_payload, timeout=10)
                logger.info(f"[IVR:{self.call_id}] Analytics webhook posted → {resp.status_code}")
            except Exception as e:
                logger.warning(f"[IVR:{self.call_id}] Analytics webhook failed: {e}")