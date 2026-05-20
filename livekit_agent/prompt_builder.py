"""prompt_builder.py — Voice-channel wrapper around a user-supplied system prompt.

Design principle: the agent's `system_prompt` is sovereign. The platform only
prepends/appends rules that enforce voice-channel mechanics the prompt author
cannot control from their prompt — markdown stripping, tool-call invocation,
optional language lock. Domain behaviour (sales playbooks, booking flows,
persona, pronunciation rules, step-by-step scripts) belongs entirely in the
agent's own `system_prompt`.

Optional config flags add commonly-requested rule snippets if enabled:
    goal               str   — appends "GOAL: {goal}"
    avoid_repetition   bool  — anti-repetition rule
    use_explanations   bool  — explain-when-asked rule
    handle_objections  bool  — warm objection handling
    number_processing  bool  — interpret spoken digits as numbers

Usage:
    from prompt_builder import build_prompt
    sys_prompt = build_prompt(self.session.config)
"""


_LANG_NAMES = {
    "hi": "Hindi", "en": "English", "te": "Telugu", "ta": "Tamil",
    "kn": "Kannada", "ml": "Malayalam", "mr": "Marathi", "gu": "Gujarati",
    "bn": "Bengali", "pa": "Punjabi", "ur": "Urdu", "ar": "Arabic",
    "fr": "French", "es": "Spanish", "de": "German", "pt": "Portuguese",
    "id": "Indonesian", "ja": "Japanese", "ko": "Korean", "zh": "Chinese",
}


# Voice-channel mechanics the agent prompt cannot control from the prompt itself:
#   1. TTS reads markdown literally → strip formatting.
#   2. LLMs sometimes write tool-call syntax as spoken text → call it out.
#   3. LLMs sometimes emit only a tool call with no spoken text → caller hears
#      silence while the tool runs and the bot may never speak again until the
#      user does. Force a brief spoken acknowledgement around every tool call.
# Kept deliberately short so it does not crowd the user's prompt.
_VOICE_PREAMBLE = (
    "VOICE CHANNEL: Your output is spoken aloud by text-to-speech. "
    "Reply in plain spoken text only — no markdown, no asterisks, no bullet points, "
    "no numbered lists, no code formatting.\n"
    "VOICE CONSISTENCY: Keep the same agent identity, warmth, pace, and accent "
    "throughout the call. If the caller code-switches between English and Hindi, "
    "respond in natural Indian Hinglish unless they explicitly ask for English-only "
    "or Hindi-only. Do not suddenly sound like a different English/Hindi persona.\n"
    "TOOLS: When you use a tool, invoke it through the tool-call mechanism — "
    "never write tool names or function-call syntax (e.g. 'functions.end_call()') "
    "as part of your spoken reply. Every turn must include spoken text — never "
    "call a tool silently. Say a brief acknowledgement before the call (e.g. "
    "'one moment, let me check') or speak the result after. The only exception "
    "is end_call: say your farewell first, then invoke end_call."
)


def build_prompt(agent_config: dict, channel: str = "phone") -> str:
    """Compose the final system prompt for a voice agent.

    The user-supplied `system_prompt` is the source of truth. This function
    only wraps it with minimal voice-channel mechanics and any opt-in rules
    the agent enabled via config flags.

    Args:
        agent_config: agent config dict from the database.
        channel: "phone" or "web". Reserved for future channel-specific
                 mechanics (e.g. DTMF reminders); currently identical for both.
    """
    # ── Base prompt — the user's system_prompt is authoritative ──────────────
    base = agent_config.get("system_prompt", "You are a helpful voice AI assistant.")
    if isinstance(base, list):
        base = "\n".join(base)
    base = base.strip()

    # ── Optional language lock ────────────────────────────────────────────────
    stt_lang = (agent_config.get("stt_language") or "").strip()
    lang_block = ""
    if stt_lang and stt_lang not in ("en", "en-US", "en-IN", "en-GB", "multi", ""):
        lang_name = _LANG_NAMES.get(stt_lang, stt_lang.upper())
        lang_block = (
            f"LANGUAGE: Default to {lang_name}. If the user speaks a different "
            f"language, match it naturally."
        )

    # ── Optional goal line ────────────────────────────────────────────────────
    goal = (agent_config.get("goal") or "").strip()
    goal_block = f"GOAL: {goal}" if goal else ""

    # ── Optional opt-in rules (each is a single short sentence) ──────────────
    rules: list[str] = []
    if agent_config.get("avoid_repetition"):
        rules.append("Never repeat a phrase or question you already used in this call.")
    if agent_config.get("use_explanations"):
        rules.append("When the user asks why, explain briefly and naturally in one sentence.")
    if agent_config.get("handle_objections"):
        rules.append(
            "When the user objects or hesitates, acknowledge it warmly and "
            "continue the conversation naturally. Do not give up."
        )
    if agent_config.get("number_processing"):
        rules.append(
            "When the user speaks digits aloud (e.g. 'double nine', 'zero zero'), "
            "interpret them as the corresponding number. Do not ask for clarification."
        )
    rules_block = ""
    if rules:
        rules_block = "ADDITIONAL RULES:\n- " + "\n- ".join(rules)

    # ── Assemble: user prompt first, then platform-level appendages ──────────
    parts = [base, _VOICE_PREAMBLE, lang_block, goal_block, rules_block]
    return "\n\n".join(p for p in parts if p)
