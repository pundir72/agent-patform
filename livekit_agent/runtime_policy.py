"""
Runtime policy primitives shared by all voice agents.

This module intentionally has no LiveKit dependency. It contains deterministic
conversation helpers that can be unit-tested and reused across thousands of
agents, instead of relying on prompt wording for critical behavior.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import re
from typing import Literal

logger = logging.getLogger("runtime-policy")


LanguageCode = Literal["en", "hi", "hinglish", "unknown"]
IntentName = Literal[
    "approve",
    "reject",
    "repeat",
    "correct",
    "end_call",
    "callback",
    "unknown",
]


_DEVANAGARI_RE = re.compile(r"[\u0900-\u097f]")
_LATIN_WORD_RE = re.compile(r"[a-zA-Z]{2,}")

_RECORDING_NOTICES = {
    "recorded",
    "being recorded",
    "this call is now being recorded",
    "this call is being recorded",
    "call is now being recorded",
    "call is being recorded",
}

_APPROVE_PHRASES = (
    "yes", "yeah", "yep", "correct", "right", "ok", "okay", "fine",
    "go ahead", "submit", "do it", "please do", "that is fine",
    "haan", "han", "theek", "thik", "sahi", "bilkul", "dal do", "daal do",
    "हाँ", "हां", "जी हाँ", "जी हां", "ठीक", "सही", "बिल्कुल", "डाल दो", "कर दो",
)
_REJECT_PHRASES = (
    "no", "nope", "wrong", "incorrect", "cancel", "reject", "stop",
    "do not submit", "don't submit", "dont submit", "not submit",
    "nahi", "nahin", "galat", "mat karo", "mat karna",
    "नहीं", "नही", "गलत", "मत करो", "मत करना", "कैंसल", "रद्द",
)
_REPEAT_PHRASES = (
    "repeat", "say again", "again", "summary", "what did you say",
    "one by one", "1 by 1", "slowly",
    "फिर से", "दोबारा", "repeat", "summary", "क्या बोला", "एक एक",
)
_CORRECT_PHRASES = (
    "actually", "change", "correction", "correct it", "i mean", "not that",
    "मतलब", "बदल", "सुधार", "असल", "नहीं वो",
)
_END_CALL_PHRASES = (
    # English
    "cut the call", "end the call", "hang up", "disconnect the call",
    "disconnect call", "you can cut", "please cut", "close the call",
    "goodbye", "bye", "bye bye", "good bye", "alvida", "alwida",
    "thank you bye", "thanks bye", "ok bye", "okay bye",
    # Hindi/Hinglish
    "call काट", "कॉल काट", "फोन काट", "call कट", "कॉल कट", "कॉल बंद",
    "धन्यवाद", "शुक्रिया", "shukriya", "dhanyavaad", "dhanyavad",
    "बाय", "अलविदा", "alvida bye", "thank you alvida",
    "bas", "bas karo", "बस", "बस करो", "enough", "thats all",
)
_CALLBACK_PHRASES = (
    "call back", "callback", "call me back", "can you call",
    "कॉल बैक", "call back कर", "callback कर",
)


@dataclass
class RuntimeTurn:
    raw_text: str
    normalized_text: str
    language: LanguageCode
    intent: IntentName
    is_recording_notice: bool = False


@dataclass
class ConversationState:
    """Minimal reusable state container for production call flows."""

    flow: str = "generic"
    current_state: str = "START"
    preferred_language: LanguageCode = "unknown"
    required_fields: list[str] = field(default_factory=list)
    collected_fields: dict[str, object] = field(default_factory=dict)
    submitted: bool = False
    ended: bool = False
    submission_attempts: int = 0
    last_submit_tool: str = ""
    # FIX #2: Track pending room confirmation
    pending_room_confirmation: dict | None = None
    repeated_question_count: int = 0

    def set_field(self, name: str, value: object) -> None:
        if name:
            self.collected_fields[name] = value
            self.advance()

    def missing_fields(self) -> list[str]:
        return [f for f in self.required_fields if not self.collected_fields.get(f)]

    def can_submit(self) -> bool:
        return not self.submitted and not self.missing_fields()

    def submit_block_reason(self) -> str | None:
        """
        Check if submission should be blocked.
        
        FIX: Don't block if user has updated fields after initial submission.
        This allows corrections like "actually, change room to X" to work.
        """
        if self.submitted:
            # Check if this is a re-submission with updated data
            # If submission_attempts was reset to 0, it means fields were updated
            if self.submission_attempts == 0:
                # Fields were updated after submission, allow re-submission
                return None
            return "duplicate_submission"
        missing = self.missing_fields()
        if missing:
            return "missing_fields:" + ",".join(missing)
        return None

    def advance(self) -> str:
        """Advance coarse state from collected fields and terminal flags."""
        if self.ended:
            self.current_state = "ENDING"
        elif self.submitted:
            self.current_state = "SUBMITTED"
        elif self.can_submit():
            self.current_state = "FINAL_CONFIRMATION"
        elif self.required_fields:
            missing = self.missing_fields()
            if missing:
                self.current_state = f"COLLECT_{missing[0].upper()}"
            else:
                self.current_state = "FINAL_CONFIRMATION"
        elif self.current_state == "START":
            self.current_state = "ASK_REQUIRED_FIELDS"
        return self.current_state

    def mark_submitting(self, tool_name: str = "") -> str:
        self.submission_attempts += 1
        self.last_submit_tool = str(tool_name or "")
        self.current_state = "SUBMITTING"
        return self.current_state

    def mark_submitted(self, tool_name: str = "") -> str:
        if tool_name:
            self.last_submit_tool = str(tool_name)
        self.submitted = True
        self.current_state = "SUBMITTED"
        return self.current_state

    def mark_submit_failed(self) -> str:
        return self.advance()

    def mark_ended(self) -> str:
        self.ended = True
        self.current_state = "ENDING"
        return self.current_state
    
    def allow_field_update(self, field_name: str) -> bool:
        """
        Check if a field can be updated.
        
        FIX: Allow updates to fields even after submission if user explicitly corrects.
        This handles the case where user says "actually, change room to X" after submission.
        
        Returns True if update is allowed, False if submission is final.
        """
        # If not yet submitted, always allow updates
        if not self.submitted:
            return True
        
        # If submitted but user wants to correct a field, allow it
        # This will reset the submission state
        return True
    
    def update_field_after_submission(self, field_name: str, value: object) -> None:
        """
        Update a field after submission has occurred.
        
        FIX: When user corrects a field after submission, reset submission state
        and allow re-submission with updated data.
        """
        if not self.submitted:
            # Not yet submitted, just set normally
            self.set_field(field_name, value)
            return
        
        # User is correcting after submission - reset submission state
        self.submitted = False
        self.submission_attempts = 0
        self.collected_fields[field_name] = value
        
        # Advance to confirmation state
        self.advance()
        
        logger.info(
            f"[RuntimeState] Field '{field_name}' updated after submission. "
            f"Reset to state={self.current_state} for re-confirmation."
        )


def field_name_for_kb(kb_name: str, record: dict | None = None) -> str | None:
    """Map a structured KB name/record shape to a generic runtime field name."""
    name = normalize_for_policy(kb_name).replace(" ", "")
    record = record or {}
    if "room" in name or any(k in record for k in ("room_number", "room_id")):
        return "room"
    if "salon" in name or any(k in record for k in ("salon_name", "salon_id")):
        return "salon"
    if "service" in name or "cervice" in name or any(k in record for k in ("service_name", "service_id")):
        return "service"
    return name or None


def apply_kb_match(state: ConversationState, kb_name: str, record: dict) -> str | None:
    """
    Apply a KB match to the conversation state.
    
    FIX #2: For room matches, require explicit confirmation before accepting.
    This prevents incorrect room assignments from STT ambiguities like "12:07" → "S1220".
    
    FIX #5: Allow field updates even after submission if user explicitly corrects.
    """
    field = field_name_for_kb(kb_name, record)
    if not field:
        return None
    
    # FIX #5: Check if this is an update after submission
    if state.submitted and field in state.collected_fields:
        # User is correcting a field after submission
        logger.info(
            f"[RuntimeState] User correcting '{field}' after submission. "
            f"Allowing update and resetting submission state."
        )
        state.update_field_after_submission(field, record)
        return field
    
    # FIX #2: Room matches require confirmation (DISABLED for hospital bot)
    # Hospital bot flow doesn't ask for room confirmation, so accept immediately
    # For flows that need confirmation, this can be enabled via flow-specific config
    if field == "room" and state.flow == "salon_appointment":
        # Only salon appointments require room confirmation
        state.pending_room_confirmation = record
        state.current_state = "CONFIRMING_ROOM"
        return field
    
    # All other fields (including room for hospital bot) are accepted immediately
    state.set_field(field, record)
    return field


def confirm_room(state: ConversationState, confirmed: bool) -> bool:
    """
    FIX #2: Handle room confirmation response.
    
    Returns True if room was confirmed and set, False otherwise.
    """
    if not state.pending_room_confirmation:
        return False
    
    if confirmed:
        # User confirmed - accept the room
        state.set_field("room", state.pending_room_confirmation)
        state.pending_room_confirmation = None
        state.current_state = "COLLECTING"
        return True
    else:
        # User rejected - clear pending and ask again
        state.pending_room_confirmation = None
        state.current_state = "COLLECTING"
        return False


def normalize_for_policy(text: str) -> str:
    """Normalize transcript for language, intent, and trace decisions."""
    t = str(text or "").strip()
    t = re.sub(r"\b(\d{1,2}):(\d{2})\b", lambda m: (m.group(1).lstrip("0") or "0") + m.group(2), t)
    t = re.sub(r"[^\w\s\u0900-\u097f']", " ", t.lower())
    return " ".join(t.split())


def is_recording_notice(text: str) -> bool:
    t = re.sub(r"[^\w\s]", "", str(text or "").lower()).strip()
    return t in _RECORDING_NOTICES


def detect_language(text: str, current: LanguageCode = "unknown") -> LanguageCode:
    """
    Enhanced language detection with better Hindi/English/Hinglish classification.
    
    Returns:
        - "en": Pure English
        - "hi": Pure Hindi (Devanagari script)
        - "hinglish": Mixed Hindi-English (code-switching)
        - current: If unable to detect, preserve current language
    """
    raw = str(text or "").strip()
    if not raw:
        return current if current in ("en", "hi", "hinglish") else "unknown"
    
    lower = raw.lower()
    
    # Explicit language switch requests (highest priority)
    if "english only" in lower or "talk in english" in lower or "speak in english" in lower:
        return "en"
    if "hindi only" in lower or "sirf hindi" in lower or "सिर्फ हिंदी" in raw or "सिर्फ हिन्दी" in raw:
        return "hi"
    
    # Check for explicit Hindi/Hinglish mentions
    if "hindi" in lower or "हिंदी" in raw or "हिन्दी" in raw:
        return "hinglish" if _LATIN_WORD_RE.search(raw) else "hi"
    
    # Character-based detection
    has_devanagari = bool(_DEVANAGARI_RE.search(raw))
    has_latin = bool(_LATIN_WORD_RE.search(raw))
    
    # Count Devanagari vs Latin characters for better classification
    devanagari_count = len(_DEVANAGARI_RE.findall(raw))
    latin_words = _LATIN_WORD_RE.findall(raw)
    latin_word_count = len([w for w in latin_words if len(w) > 1])  # Ignore single chars
    
    # Pure Hindi: Only Devanagari script
    if has_devanagari and not has_latin:
        return "hi"
    
    # Hinglish: Mix of both scripts
    if has_devanagari and has_latin:
        # If significant Devanagari content, it's Hinglish
        if devanagari_count >= 3:
            return "hinglish"
        # If mostly Latin with few Devanagari chars, might be English with Hindi words
        if latin_word_count > devanagari_count * 2:
            return "hinglish"
        return "hinglish"
    
    # Romanized Hindi/Hinglish detection (Latin script but Hindi words)
    hindi_romanized_patterns = [
        r"\b(haan|han|nahi|nahin|nai|hai|hain|tha|the|thi|thi)\b",
        r"\b(chahiye|chahie|chaiye|batao|bataiye|bataye|karo|karna)\b",
        r"\b(theek|thik|sahi|galat|acha|accha|achha)\b",
        r"\b(kya|kaise|kahan|kab|kyun|kaun|kitna|kitne)\b",
        r"\b(mujhe|tumhe|aapko|humko|unko|isko|usko)\b",
        r"\b(ji|sir|madam|bhai|didi)\b",
        r"\b(abhi|phir|baad|pehle|ab|fir)\b",
    ]
    
    hindi_word_count = sum(1 for pattern in hindi_romanized_patterns if re.search(pattern, lower))
    
    # If we found romanized Hindi words
    if hindi_word_count > 0:
        # If current is English and only 1-2 Hindi words, stay in English (might be borrowed words)
        if current == "en" and hindi_word_count <= 2 and latin_word_count > 5:
            return "en"
        # Otherwise it's Hinglish
        return "hinglish"
    
    # Pure English: Only Latin script, no Hindi indicators
    if has_latin and not has_devanagari and hindi_word_count == 0:
        return "en"
    
    # Fallback: preserve current language if it's valid
    return current if current in ("en", "hi", "hinglish") else "unknown"


def _contains_any(text: str, phrases: tuple[str, ...]) -> bool:
    return any(phrase in text for phrase in phrases)


def detect_intent(text: str) -> IntentName:
    normalized = normalize_for_policy(text)
    raw_lower = str(text or "").lower()
    joined = f"{normalized} {raw_lower}"
    if _contains_any(joined, _END_CALL_PHRASES):
        return "end_call"
    if _contains_any(joined, _CALLBACK_PHRASES):
        return "callback"
    if _contains_any(joined, _REJECT_PHRASES):
        return "reject"
    if _contains_any(joined, _REPEAT_PHRASES):
        return "repeat"
    if _contains_any(joined, _CORRECT_PHRASES):
        return "correct"
    if _contains_any(joined, _APPROVE_PHRASES):
        return "approve"
    return "unknown"


def analyze_turn(text: str, current_language: LanguageCode = "unknown") -> RuntimeTurn:
    normalized = normalize_for_policy(text)
    recording_notice = is_recording_notice(text)
    return RuntimeTurn(
        raw_text=str(text or ""),
        normalized_text=normalized,
        language=detect_language(text, current_language),
        intent="unknown" if recording_notice else detect_intent(text),
        is_recording_notice=recording_notice,
    )
