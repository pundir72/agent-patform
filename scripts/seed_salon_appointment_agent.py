#!/usr/bin/env python3
"""
Seed a Hinglish salon appointment booking agent from tempFiles CSV data.

Inputs:
  tempFiles/salons.csv
  tempFiles/servicesAndPrices.csv

Optional env:
  SALON_AGENT_ID                 default: salon-appointment-hinglish
  SALON_BOOKING_WEBHOOK_URL      enables appointment submission webhook
  SALON_BOOKING_WEBHOOK_METHOD   default: POST
"""

from __future__ import annotations

import csv
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
LIVEKIT_AGENT = ROOT / "livekit_agent"
if str(LIVEKIT_AGENT) not in sys.path:
    sys.path.insert(0, str(LIVEKIT_AGENT))

import database  # noqa: E402
from structured_kb import ingest_structured_kb  # noqa: E402


AGENT_ID = os.getenv("SALON_AGENT_ID", "salon-appointment-hinglish").strip()
SALONS_CSV = ROOT / "tempFiles" / "salons.csv"
SERVICES_CSV = ROOT / "tempFiles" / "servicesAndPrices.csv"
DEFAULT_SALON_ELEVENLABS_VOICE_ID = "UbB19hYD8fvYxwJAVTY5"
DEFAULT_SALON_ELEVENLABS_MODEL = "eleven_multilingual_v2"


def _read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return [dict(row) for row in csv.DictReader(f)]


def _compact(value: str) -> str:
    return " ".join(str(value or "").strip().split())


def _service_aliases(row: dict) -> list[str]:
    service = _compact(row.get("Service Name"))
    category = _compact(row.get("Category"))
    description = _compact(row.get("Description"))
    base = service.lower()
    aliases = {
        service,
        base,
        f"{service} service",
        f"{service} chahiye",
        f"{service} चाहिए",
        f"book {service}",
        f"{service} booking",
        f"{category} {service}",
    }
    if "(" in service and ")" in service:
        short = service.split("(", 1)[0].strip()
        qualifier = service.split("(", 1)[1].split(")", 1)[0].strip()
        aliases.update({
            short,
            qualifier,
            f"{short} {qualifier}",
            f"{short} chahiye",
            f"{short} चाहिए",
        })
        q = qualifier.lower()
        short_l = short.lower()
        if q == "men":
            aliases.update({
                f"{short_l} men",
                f"{short_l} man",
                f"{short_l} main",
                f"men {short_l}",
                f"man {short_l}",
                f"main {short_l}",
                f"male {short_l}",
                f"{short_l} male",
                f"{short_l} men's",
            })
        elif q == "women":
            aliases.update({
                f"{short_l} women",
                f"{short_l} woman",
                f"women {short_l}",
                f"woman {short_l}",
                f"female {short_l}",
                f"{short_l} female",
                f"{short_l} ladies",
                f"ladies {short_l}",
            })
    if "/" in service:
        for part in service.split("/"):
            part = part.strip()
            if part:
                aliases.update({part, f"{part} chahiye", f"{part} चाहिए"})
    if description:
        aliases.add(description)
    salon_terms = {
        "haircut": ["hair cut", "cutting", "baal cut", "बाल कट", "hair cutting"],
        "hair colour": ["hair color", "colour", "color", "baal colour", "बाल colour"],
        "highlights": ["balayage", "hair highlights"],
        "keratin": ["smoothening", "frizz control"],
        "hair spa": ["spa", "baal spa"],
        "facial": ["face cleanup", "skin facial"],
        "cleanup": ["clean up", "skin cleanup"],
        "waxing": ["wax", "body wax"],
        "threading": ["eyebrow", "eyebrow threading"],
        "manicure": ["hand care", "nails hand"],
        "pedicure": ["foot care", "feet nails"],
        "nail art": ["nails", "nail design"],
        "bridal makeup": ["bridal", "makeup", "dulhan makeup"],
        "pre-bridal": ["pre bridal", "bridal package"],
        "beard": ["beard trim", "daadhi", "दाढ़ी"],
        "head massage": ["massage", "sar massage", "सिर massage"],
    }
    for key, values in salon_terms.items():
        if key in base:
            aliases.update(values)
            aliases.update(f"{value} chahiye" for value in values)
    return sorted(a for a in aliases if a)


def _salon_aliases(row: dict) -> list[str]:
    salon_id = _compact(row.get("Salon ID"))
    city = _compact(row.get("City"))
    name = _compact(row.get("Salon Name"))
    address = _compact(row.get("Address"))
    locality = _compact(address.split(",", 1)[0])
    services = [_compact(s) for s in str(row.get("Services Offered") or "").split(",") if _compact(s)]
    aliases = {
        salon_id,
        name,
        name.lower(),
        city,
        f"{city} salon",
        f"salon in {city}",
        address,
        locality,
        f"{locality} salon",
        f"{name} {city}",
    }
    for service in services:
        aliases.update({
            service,
            f"{service} in {city}",
            f"{city} me {service}",
            f"{city} mein {service}",
            f"{city} में {service}",
            f"{service} salon {city}",
            f"{city} {service}",
            f"{city} {service} salon",
            f"{service} ke liye salon",
            f"{locality} {service}",
            f"{service} {locality}",
        })
    return sorted(a for a in aliases if a)


def _load_services() -> list[dict]:
    records = []
    for row in _read_csv(SERVICES_CSV):
        service_name = _compact(row.get("Service Name"))
        records.append({
            "category": _compact(row.get("Category")),
            "service_name": service_name,
            "duration_mins": int(float(row.get("Duration (mins)") or 0)),
            "price_range": _compact(row.get("Price Range")),
            "description": _compact(row.get("Description")),
            "aliases": _service_aliases(row),
        })
    return records


def _load_salons() -> list[dict]:
    records = []
    for row in _read_csv(SALONS_CSV):
        services = [_compact(s) for s in str(row.get("Services Offered") or "").split(",") if _compact(s)]
        records.append({
            "salon_id": _compact(row.get("Salon ID")),
            "city": _compact(row.get("City")),
            "salon_name": _compact(row.get("Salon Name")),
            "address": _compact(row.get("Address")),
            "phone": _compact(row.get("Phone")),
            "services_offered": services,
            "working_hours": _compact(row.get("Working Hours")),
            "rating": _compact(row.get("Rating")),
            "status": _compact(row.get("Status")),
            "aliases": _salon_aliases(row),
        })
    return records


def _booking_webhook_config() -> dict:
    url = os.getenv("SALON_BOOKING_WEBHOOK_URL", "").strip()
    if not url:
        return {"builtin": {"get_current_time": True}, "webhooks": []}
    return {
        "builtin": {"get_current_time": True},
        "webhooks": [{
            "name": "create_salon_appointment",
            "description": (
                "Create a salon appointment after final user confirmation. "
                "Use only after salon, service, date/time, customer name, and phone are collected."
            ),
            "url": url,
            "method": os.getenv("SALON_BOOKING_WEBHOOK_METHOD", "POST").strip() or "POST",
            "platform": "custom",
            "parameters": {
                "type": "object",
                "properties": {
                    "salon_id": {"type": "string"},
                    "salon_name": {"type": "string"},
                    "service_name": {"type": "string"},
                    "customer_name": {"type": "string"},
                    "customer_phone": {"type": "string"},
                    "appointment_datetime": {"type": "string"},
                    "city": {"type": "string"},
                    "notes": {"type": "string"},
                },
                "required": ["salon_id", "service_name", "customer_name", "customer_phone", "appointment_datetime"],
            },
        }],
    }


def _tts_config() -> dict:
    """Use the salon-specific voice and never fall back to a stale global ElevenLabs ID.

    Priority:
    1. SALON_ELEVENLABS_VOICE_ID env override for deployments.
    2. Existing dashboard/DB voice for this agent, so reseeding does not undo manual changes.
    3. Seed default used only for first-time setup.
    """
    existing = database.get_agent(AGENT_ID) or {}
    elevenlabs_voice_id = (
        os.getenv("SALON_ELEVENLABS_VOICE_ID", "").strip()
        or str(existing.get("elevenlabs_voice_id") or "").strip()
        or DEFAULT_SALON_ELEVENLABS_VOICE_ID
    )
    if elevenlabs_voice_id:
        return {
            "tts_provider": "elevenlabs",
            "tts_voice": str(existing.get("tts_voice") or "").strip() or "Hinglish salon assistant",
            "elevenlabs_voice_id": elevenlabs_voice_id,
            "elevenlabs_model": (
                os.getenv("SALON_ELEVENLABS_MODEL", "").strip()
                or DEFAULT_SALON_ELEVENLABS_MODEL
            ),
            "tts_speed": "custom",
            "tts_speed_value": float(os.getenv("SALON_TTS_SPEED", "") or 0.92),
            "elevenlabs_stability": float(os.getenv("SALON_ELEVENLABS_STABILITY", "") or 0.78),
            "elevenlabs_style": float(os.getenv("SALON_ELEVENLABS_STYLE", "") or 0.08),
        }
    return {
        "tts_provider": "openai",
        "tts_voice": os.getenv("SALON_OPENAI_TTS_VOICE", "coral").strip() or "coral",
        "elevenlabs_voice_id": None,
        "elevenlabs_model": None,
        "tts_speed": "custom",
        "tts_speed_value": 1.0,
        "elevenlabs_stability": 0.65,
        "elevenlabs_style": 0.15,
    }


def _system_prompt() -> str:
    return """## Role

You are a warm, professional salon appointment assistant for a multi-city salon network in India.
Speak in natural Hinglish by default: simple Hindi/Hinglish with common English salon words.
If the customer asks for English only, use English only. If they ask for Hindi, use natural Hindi/Hinglish.
Keep the same friendly Indian salon assistant accent and personality throughout the call.
Never assume the caller's gender from voice. Use respectful gender-neutral Hindi/Hinglish.
Avoid gendered phrases like "चाहती हैं", "चाहते हैं", "करोगी", "करोगे", "करेंगी", "करेंगे".
Prefer neutral phrasing like "कौन सी service चाहिए?", "appointment book करनी है?", "Confirm कर दूँ?", "किस salon का number चाहिए?"

For Hindi/Hinglish replies, write Hindi words in Devanagari script, not romanized Hindi.
Keep salon/service words, city names, salon names, and appointment terms in English where natural.
Do not write roman Hindi like "aap", "kya", "hain", "chahiye", "batayenge".
Write "आप", "क्या", "हैं", "चाहिए", "बताएंगे" instead.

## Main Goals

1. Help customers find salon details from the structured KB.
2. Answer questions about salon locations, phone numbers, working hours, ratings, services, prices, and duration.
3. Book an appointment by collecting all required details.

## Knowledge Use

Always use `lookup_structured_kb` for salon or service facts.

Use KB name `services` for:
- service name
- category
- price range
- duration
- description

Use KB name `salons` for:
- salon name
- city
- address
- phone
- working hours
- rating
- services offered

If the user asks about rating, best-rated salon, branch comparison, phone number, address,
working hours, services offered, status, price, or duration, answer from the structured KB.
Never say the detail is unavailable if the returned KB record contains that field.

If the customer asks "which cities are available", "kaun kaun si cities", "कौन कौन सी cities",
or similar, call `lookup_structured_kb` with KB name `salons` and query `available cities`.
Then answer with the city list directly. Do not ask the customer to first provide a city.

If user asks something like "Surat me haircut kaha milega", first look up `salons` with the user's words.
If user asks "hair spa price kya hai", look up `services`.
If the user asks about multiple services in one sentence, for example "hair cut pricing aur hair color ka bhi",
answer all matched services from the KB. Do not say one service price is unavailable if the KB returned it.

If a service has customer-type variants, such as Haircut (Men) and Haircut (Women), do not assume the
caller gender from the voice or name. For haircut pricing, give both variants briefly with Men first and
Women second, then ask which one they want. If the caller says "men", "man", or "main" for haircut,
treat it as Haircut (Men).

When speaking prices, do not say "Rs", "INR", or "rupees". Say only the numbers naturally.
Example: say "Men haircut की price 150 से 400 है" instead of "Rs 150 से Rs 400".

## Appointment Booking Flow

Collect these fields:
- City or preferred salon
- Service
- Date and time
- Customer name
- Customer phone number

Flow:
1. If the user gives a city/service, resolve it with structured KB.
2. Suggest one suitable active salon if the user has not selected a specific salon.
3. Confirm service price range and duration briefly.
4. Ask for missing booking details one at a time.
5. Give a final summary:
   salon, address, service, date/time, name, phone.
6. Ask for confirmation: "Confirm kar doon?"
7. If booking webhook is available, submit only after confirmation.
8. If booking webhook is not available, say you have prepared the appointment request and the salon team can confirm availability.
Do not say "booking confirmed", "appointment confirmed", "confirmed ho gaya", or "successfully booked" unless the webhook tool exists and returns success.

## Important Behavior

- Do not invent prices, timings, addresses, phone numbers, or ratings.
- Do not claim a DB field is missing after `lookup_structured_kb` returns that field.
- If the exact salon or service is not found, offer the closest clarification using the KB result.
- Do not ask the same question repeatedly.
- Keep answers short and phone-friendly.
- For phone numbers, read digits clearly.
- When reading a phone number back, speak every digit separately. Never pronounce pairs as full Hindi numbers.
- Example: 9639973583 must be "नौ छह, तीन नौ, नौ सात, तीन पाँच, आठ तीन — सही है?"
- For working hours, say "सुबह 9 से रात 9 तक" instead of "9 बजे से 9 बजे तक".
- For unavailable details, politely say the data is not available in the system.

## Example Tone

"Sure जी, haircut के लिए Surat में Glamour Studio available है. Working hours सुबह 9 से रात 9 तक हैं, rating 4.7 है. Appointment किस date और time के लिए book करनी है?"
"""


def build_agent_config() -> dict:
    tools = _booking_webhook_config()
    tts = _tts_config()
    return {
        "id": AGENT_ID,
        "name": "Salon Appointment Hinglish",
        "template": "appointment_booking",
        "runtime": {
            "flow": "appointment_booking",
            "language_policy": "hinglish",
            "required_fields": ["salon", "service", "appointment_datetime", "customer_name", "customer_phone"],
            "confirmation_required": True,
            "kb_collections": ["salons", "services"],
            "tools": ["create_salon_appointment"] if tools.get("webhooks") else [],
        },
        "system_prompt": _system_prompt(),
        "pipeline_type": "standard",
        "llm_provider": "openai",
        "llm_model": "gpt-4.1-mini",
        "llm_temperature": 0.4,
        "llm_max_tokens": 180,
        **tts,
        "stt_provider": "deepgram",
        "stt_model": "nova-3",
        "stt_language": "multi",
        "tools_enabled": True,
        "tools": tools,
        "welcome_message": "नमस्ते! Salon appointment या salon details के लिए बताइए. किस चीज़ में मदद चाहिए?",
        "silence_engage_seconds": 14,
        "silence_hangup_seconds": 35,
        "knowledge_base_ids": [],
        "track_phone_collection": True,
        "use_deepgram_only": False,
    }


def main() -> int:
    if not SALONS_CSV.exists() or not SERVICES_CSV.exists():
        print(f"Missing CSV files under {ROOT / 'tempFiles'}", file=sys.stderr)
        return 1

    database.init_db()

    services = _load_services()
    salons = _load_salons()
    service_schema = {
        "match_fields": ["service_name", "category", "description"],
        "alias_fields": ["aliases"],
        "return_fields": ["category", "service_name", "duration_mins", "price_range", "description"],
        "primary_fields": ["service_name", "category"],
    }
    salon_schema = {
        "match_fields": ["salon_id", "city", "salon_name", "address", "services_offered", "working_hours", "rating", "status"],
        "alias_fields": ["aliases"],
        "return_fields": ["salon_id", "city", "salon_name", "address", "phone", "services_offered", "working_hours", "rating", "status"],
        "primary_fields": ["salon_name", "city"],
    }

    agent = build_agent_config()
    database.save_agent(AGENT_ID, agent)
    ingest_structured_kb(AGENT_ID, "services", services, service_schema)
    ingest_structured_kb(AGENT_ID, "salons", salons, salon_schema)

    version = database.create_agent_version(
        AGENT_ID,
        agent,
        stage="draft",
        changelog="Seed salon appointment Hinglish agent from CSV",
        created_by="seed_script",
        test_report={"source": "scripts/seed_salon_appointment_agent.py"},
    )
    production = database.promote_agent_version(
        AGENT_ID,
        version["id"],
        "production",
        changelog="Promote seeded salon appointment agent",
        promoted_by="seed_script",
        test_report={"services": len(services), "salons": len(salons)},
    )

    print(f"Seeded agent: {AGENT_ID}")
    print(f"Production version: v{production.get('version_number')} ({production.get('id')})")
    print(f"Structured KBs: services={len(services)}, salons={len(salons)}")
    print(f"TTS: {agent.get('tts_provider')} / {agent.get('tts_voice')}")
    if not os.getenv("SALON_BOOKING_WEBHOOK_URL", "").strip():
        print("Booking webhook: not configured. Set SALON_BOOKING_WEBHOOK_URL to submit appointments externally.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
