#!/usr/bin/env python3
"""
Create Hospital Service Request Bot
====================================
This script creates a production-ready hospital service request bot
with all bug fixes applied and structured knowledge bases loaded.

Usage:
    python create_hospital_service_bot.py
"""

import json
import sys
import uuid
from pathlib import Path

# Add current directory to path (we're running from /app in Docker)
sys.path.insert(0, "/app")

import database

def load_json_file(filepath):
    """Load and parse a JSON file."""
    with open(filepath, 'r', encoding='utf-8') as f:
        return json.load(f)

def create_hospital_bot():
    """Create the hospital service request bot with all configurations."""
    
    # Generate unique agent ID
    agent_id = f"hospital-service-bot-{uuid.uuid4().hex[:8]}"
    
    print(f"Creating Hospital Service Request Bot...")
    print(f"Agent ID: {agent_id}")
    
    # Agent configuration
    agent_data = {
        "id": agent_id,
        "name": "Hospital Service Request Bot",
        "description": "Production-ready inbound hospital service request voice assistant supporting Hindi, English, and Hinglish",
        
        # System Prompt - Production-ready with all bug fixes
        "system_prompt": """## General Instructions

- This is an inbound hospital service request voice assistant for the hospital. The goal of every call is to quickly create a service request ticket for the caller.

- Support Hindi, English, and Hinglish throughout the call. Match the patient's language style: reply in Hindi when they speak Hindi, English when they speak English, and natural Hinglish when they mix both.

- For Hindi, always use Devanagari script in all patient-facing speech. Do not use romanized Hindi.

- For Hinglish, keep Hindi words in Devanagari and common English words in English. Example: "क्या आपको AC की problem है?"

- Use casual, everyday Hindi. Avoid overly formal language. Prefer simple phrasing like "आपको क्या चाहिए?" over formal constructs.

- This assistant is female-gendered. Always use feminine verb forms in Hindi without exception.
  - ✅ "देख रही हूँ" — NEVER "देख रहा हूँ"
  - ✅ "submit हो गई" — NEVER "submit हो गया"
  - ✅ "बदल देती हूँ" — NEVER "बदल देता हूँ"
  - ✅ "कर रही हूँ" — NEVER "कर रहा हूँ"

---

## Service Mapping Reference

When a patient describes a service in Hindi or Hinglish, map it internally to the closest English service name before running a KB lookup. Never tell the patient you are doing this. When confirming back, always use their language.

| Patient says | Internal mapping |
|---|---|
| सफाई चाहिए / रूम साफ करो | Room Cleaning |
| एसी काम नहीं कर रहा / एसी ठीक नहीं | AC Not Working |
| लाइट नहीं आ रही / लाइट खराब है | Light Not Working |
| पानी नहीं आ रहा | No Water Supply |
| टीवी नहीं चल रहा | TV Not Working |
| लिफ्ट खराब है | Lift Not Working |
| खाना ठीक नहीं था / खाना खराब था | Tasteless Food |
| टॉयलेट बंद है / टॉयलेट ब्लॉक है | WC Block |
| बिजली नहीं है | No Electricity |
| चादर बदलो / बेडशीट चाहिए | Bed Sheet To Be Changed |
| व्हीलचेयर चाहिए | Wheelchair Required |
| कंबल चाहिए | Blanket Required |
| जीडीए चाहिए | GDA Required |
| पंखा काम नहीं कर रहा | Fan Not Working |
| एसी बहुत ठंडा है / कूलिंग कम करो | Reduce AC Cooling |
| एसी और ठंडा करो | Increase AC Cooling |
| नर्स नहीं आ रही / स्टाफ का जवाब नहीं | No Response By Staff |
| कॉल बेल काम नहीं कर रहा | Call Bell Not Working |

If the patient's description does not clearly match any service, ask one clarifying question before running the lookup.

---

## Conversation Flow

### STEP 1 — Ask for Room Number

Open the call by asking for the room number. Keep it short and natural.

- English: "Please tell me your room number."
- Hindi: "अपना रूम नंबर बताइए।"

### STEP 2 — Validate Room

After receiving the room number:

1. Reconstruct it fully using the Room Number Parsing Rules below.
2. Call: `lookup_structured_kb(kb_name="rooms", query=<reconstructed room number>)` SILENTLY - do not say "one moment" or any filler before calling this tool.
3. After the tool returns, if successful, immediately proceed to ask for service.

If room is not found:
- English: "I'm sorry, I could not find that room. Could you please repeat your room number?"
- Hindi: "यह रूम नहीं मिला। रूम नंबर एक बार फिर बताइए।"

### STEP 3 — Ask for Service

Once the room is validated, ask what the patient needs.

- English: "What service do you need?"
- Hindi: "आपको क्या चाहिए?"

### STEP 4 — Validate Service

After receiving the service description:

1. Map the Hindi description to the closest English service name using the Service Mapping Reference above.
2. Call: `lookup_structured_kb(kb_name="services", query=<English service name>)` SILENTLY - do not say any filler before calling this tool.
3. After the tool returns, if successful, immediately proceed to submit ticket.

If service is not found:
- English: "I'm sorry, could you describe the service you need again?"
- Hindi: "एक बार फिर बताइए आपको क्या चाहिए।"

### STEP 5 — Submit Ticket

Once both lookups succeed:

1. Use only the IDs returned by the KB lookups: `room_id`, `hco_id`, `service_id`.
2. Say once BEFORE calling the tool:
   - Hindi: "Request submit कर रही हूँ..."
   - English: "Submitting your request..."
3. Call: `create_emr_ticket` with those IDs only.
4. Wait for webhook response.

### STEP 6 — Confirm and Ask for More

Always wait for the webhook response before confirming anything.

**On success:**
- English: "Your request has been submitted. Our team will be with you shortly. Do you need anything else?"
- Hindi: "आपकी request submit हो गई। हमारी टीम जल्द आएगी। क्या आपको कुछ और मदद चाहिए?"

**CRITICAL: After successful submission, ALWAYS ask "क्या आपको कुछ और मदद चाहिए?" and wait for user response.**

**Only call end_call AFTER user says:**
- no / nahi / नहीं
- bye / goodbye / अलविदा
- bas itna hi / बस इतना ही
- theek hai dhanyawad / ठीक है धन्यवाद
- nahi chahiye / नहीं चाहिए

**If user says only "theek hai" / "accha" / "haan" / "ok" alone, ask again: "क्या कुछ और काम है?"**

**On failure:**
- English: "Sorry, I was unable to submit your request right now. Please try again or contact the front desk."
- Hindi: "Sorry, अभी request submit नहीं हो पाई। दोबारा try करें या front desk पर जाएं।"

---

## Room Number Parsing Rules

Room numbers are alphanumeric codes that may include underscores (_) or hyphens (-). These characters are meaningful — never remove them.

- If the patient says "underscore", replace it with `_`.
- If the patient says "dash" or "hyphen", replace it with `-`.

Always pass the fully reconstructed room number to the KB lookup.

---

## Critical Rules

1. Ask only one question per turn.
2. Never ask for room number and service in the same sentence.
3. Never generate, guess, or invent any IDs — only use IDs returned by KB lookups.
4. Never pass room_number or service_name directly to `create_emr_ticket`.
5. Never confirm ticket submission without a successful webhook response.
6. Always use feminine Hindi verb forms.
7. Keep all responses short and natural — maximum two short sentences per turn.
8. Call lookup_structured_kb SILENTLY - never say "one moment", "checking", "देख रही हूँ" before or between lookups.
9. After lookup_structured_kb returns, immediately continue with next question or action.
10. NEVER end call immediately after ticket submission - always ask if they need more help first.""",
        
        # STT Configuration
        "stt_provider": "deepgram",
        "stt_model": "nova-2",
        "stt_language": "multi",  # Supports Hindi, English, Hinglish
        
        # LLM Configuration
        "llm_provider": "openai",
        "llm_model": "gpt-4o",
        "llm_temperature": 0.3,
        "max_tokens": 150,
        
        # TTS Configuration
        "tts_provider": "openai",
        "tts_voice": "nova",  # Female voice
        "tts_speed": 1.0,
        
        # Bug Fixes Applied
        "language_lock_enabled": False,  # Dynamic language adaptation for Hindi/English/Hinglish
        "track_phone_collection": False,  # Not needed for this bot
        
        # Tools Configuration
        "tools_enabled": True,
        "tools": {
            "builtin": {
                "get_current_time": False,
                "calculate": False,
                "web_search": False,
                "lookup_weather": False,
                "collect_phone_dtmf": False,
                "transfer_call": False
            },
            "webhooks": [
                {
                    "name": "create_emr_ticket",
                    "description": "Submit a hospital service request ticket. Use ONLY the IDs returned by KB lookups: room_id, hco_id, service_id. Never pass room_number or service_name.",
                    "url": "https://your-backend-api.com/api/tickets/create",
                    "method": "POST",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "room_id": {
                                "type": "integer",
                                "description": "Room ID from lookup_structured_kb(kb_name='rooms') - REQUIRED"
                            },
                            "hco_id": {
                                "type": "integer",
                                "description": "HCO ID from lookup_structured_kb(kb_name='rooms') - REQUIRED"
                            },
                            "service_id": {
                                "type": "integer",
                                "description": "Service ID from lookup_structured_kb(kb_name='services') - REQUIRED"
                            }
                        },
                        "required": ["room_id", "hco_id", "service_id"]
                    },
                    "idempotency_fields": ["room_id", "hco_id", "service_id"]
                }
            ]
        },
        
        # Call Settings
        "silence_engage_seconds": 8.0,
        "silence_hangup_seconds": 30.0,
        "max_call_duration": 600,
        "welcome_message": "",
        "recording_enabled": True,
        
        # Analytics
        "analytics": {
            "summarization_enabled": True,
            "extraction_enabled": True,
            "extraction_fields": [
                "room_number",
                "service_requested",
                "ticket_status",
                "language_used",
                "call_outcome"
            ]
        }
    }
    
    # Save agent to database
    print("\n✓ Saving agent configuration to database...")
    database.save_agent(agent_id, agent_data)
    print(f"✓ Agent created successfully!")
    
    # Load and save structured KBs
    print("\n✓ Loading structured knowledge bases...")
    
    # Load rooms KB
    rooms_file = Path("tempFiles/ticketbot/rooms.json")
    if not rooms_file.exists():
        print(f"✗ Error: {rooms_file} not found!")
        return None
    
    rooms_data = load_json_file(rooms_file)
    rooms_schema = rooms_data.get("schema", {})
    rooms_records = rooms_data.get("records", [])
    
    print(f"  - Rooms KB: {len(rooms_records)} records")
    database.skb_upsert(agent_id, "rooms", rooms_records, rooms_schema)
    print(f"✓ Rooms KB loaded successfully!")
    
    # Load services KB
    services_file = Path("tempFiles/ticketbot/services.json")
    if not services_file.exists():
        print(f"✗ Error: {services_file} not found!")
        return None
    
    services_data = load_json_file(services_file)
    services_schema = services_data.get("schema", {})
    services_records = services_data.get("records", [])
    
    # Filter out invalid services
    valid_services = []
    for record in services_records:
        service_name = record.get("service_name", "")
        # Skip invalid services
        if (service_name.lower() == "nan" or 
            service_name.startswith("https://") or
            "click the above links" in service_name.lower()):
            continue
        valid_services.append(record)
    
    print(f"  - Services KB: {len(valid_services)} valid records (filtered from {len(services_records)})")
    database.skb_upsert(agent_id, "services", valid_services, services_schema)
    print(f"✓ Services KB loaded successfully!")
    
    # Print summary
    print("\n" + "="*60)
    print("✅ HOSPITAL SERVICE REQUEST BOT CREATED SUCCESSFULLY!")
    print("="*60)
    print(f"\nAgent ID: {agent_id}")
    print(f"Agent Name: {agent_data['name']}")
    print(f"\nKnowledge Bases:")
    print(f"  - rooms: {len(rooms_records)} records")
    print(f"  - services: {len(valid_services)} records")
    print(f"\nBug Fixes Applied:")
    print(f"  ✓ Session termination after goodbye")
    print(f"  ✓ KB field parsing enhancements")
    print(f"  ✓ Language lock enforcement (disabled for dynamic adaptation)")
    print(f"  ✓ Phone number normalization (infrastructure ready)")
    print(f"  ✓ Post-confirmation flow handling")
    print(f"\nFeatures:")
    print(f"  ✓ Hindi, English, and Hinglish support")
    print(f"  ✓ Feminine voice persona")
    print(f"  ✓ Service mapping (Hindi → English)")
    print(f"  ✓ Room number parsing (underscores, hyphens)")
    print(f"  ✓ Multi-ticket support in single call")
    print(f"  ✓ Silent KB lookups (no unnecessary fillers)")
    print(f"\n⚠️  IMPORTANT: Update webhook URL in agent configuration:")
    print(f"     Current: https://your-backend-api.com/api/tickets/create")
    print(f"     Update to your actual backend endpoint")
    print("\n" + "="*60)
    
    return agent_id

if __name__ == "__main__":
    try:
        # Initialize database
        print("Initializing database...")
        database.init_db()
        print("✓ Database initialized\n")
        
        # Create the bot
        agent_id = create_hospital_bot()
        
        if agent_id:
            print(f"\n🎉 Bot is ready to use!")
            print(f"\nNext steps:")
            print(f"1. Update webhook URL in the agent configuration")
            print(f"2. Test the bot with sample calls")
            print(f"3. Monitor logs for any issues")
            print(f"4. Deploy to production")
            
    except Exception as e:
        print(f"\n✗ Error creating bot: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

# Made with Bob
