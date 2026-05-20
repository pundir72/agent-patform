# Production Issues - Fix Implementation Plan

## Issues Identified from QA Feedback

### Issue 1: Language Inconsistency (P0 - Critical)
**Problem**: Bot switches languages even after user explicitly requests English-only
- User says "talk in English only" but bot later switches to Hindi
- Root cause: Language locking mechanism overrides dynamic adaptation

**User's Requirement**: Bot should dynamically match whatever language the user is currently speaking
- If user speaks Hindi → bot responds in Hindi
- If user speaks English → bot responds in English
- No language locking - always adapt to current user speech

**Fix Location**: `livekit_agent/agent_worker.py` lines 386-437
**Changes**:
1. Remove language locking mechanism (`language_locked` flag)
2. Remove `_locked_language_instruction()` function
3. Remove `_ensure_language_lock_from_text()` function
4. Remove `_apply_locked_language_to_message()` function
5. Keep dynamic language detection in `detect_language()` but remove locking behavior

---

### Issue 2: Immediate Room Confirmation (P1 - High)
**Problem**: Bot confirms room number without asking user first
- Matched "12:07" to "S1220" instead of "S1207"
- User had to correct the bot

**Fix Location**: `livekit_agent/runtime_policy.py` - `apply_kb_match()` function
**Changes**:
1. Add confirmation requirement for room matches
2. Set state to "confirming_room" instead of directly accepting
3. Add confirmation prompt in speech hints

---

### Issue 3: Service Disambiguation (P0 - Critical)
**Problem**: "GDA for patient MRI" matched to wrong service "Not Met With Patient"
- Context bleeding from previous utterances ("No no actually...")
- KB matching on word "not" from old conversation

**Fix Location**: `livekit_agent/agent_worker.py` lines 1481-1520, 1723-1735
**Changes**:
1. Modify `_recent_user_texts()` to only return the CURRENT turn (limit=1)
2. Remove rolling window logic that combines multiple turns
3. For service matching, use only the current query, not conversation history
4. Keep multi-turn logic only for room codes (which can be fragmented by STT)

---

### Issue 4: Room Number Pronunciation (P2 - Medium)
**Problem**: Room numbers spelled in English even in Hindi conversations
- "H, D, U, zero, zero, four" instead of "एच, डी, यू, शून्य, शून्य, चार"

**Fix Location**: `livekit_agent/agent_worker.py` lines 67-95
**Changes**:
1. Add Hindi letter pronunciation dictionary
2. Update `_speakable_code()` to use Hindi letters when language is Hindi
3. Ensure proper pronunciation for both letters and digits in Hindi

---

## Implementation Order

1. **Fix 1: Remove Language Locking** (Most Critical)
2. **Fix 3: Fix Service Context Bleeding** (Most Critical)
3. **Fix 2: Add Room Confirmation** (High Priority)
4. **Fix 4: Add Hindi Pronunciation** (Medium Priority)

---

## Testing Checklist

After implementing fixes:
- [ ] Test dynamic language switching (Hindi → English → Hindi)
- [ ] Test room number confirmation flow
- [ ] Test service matching with complex queries
- [ ] Test Hindi pronunciation of room codes
- [ ] Verify no regression in existing functionality