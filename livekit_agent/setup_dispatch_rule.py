"""One-time script to create the SIP dispatch rule for inbound calls.
Run after trunks are already created.

Usage:
    python setup_dispatch_rule.py
"""
import asyncio, json, os, sys
from dotenv import load_dotenv
load_dotenv()

LIVEKIT_URL        = os.getenv("LIVEKIT_URL", "").replace("ws://", "http://").replace("wss://", "https://")
LIVEKIT_API_KEY    = os.getenv("LIVEKIT_API_KEY", "")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "")
INBOUND_TRUNK_ID   = os.getenv("LIVEKIT_SIP_INBOUND_TRUNK_ID", "ST_MeLtx3AJtoRG")
DEFAULT_AGENT_ID   = os.getenv("DEFAULT_INBOUND_AGENT_ID", "planters-01")


async def main():
    from livekit import api as lkapi
    lk = lkapi.LiveKitAPI(url=LIVEKIT_URL, api_key=LIVEKIT_API_KEY, api_secret=LIVEKIT_API_SECRET)
    try:
        print(f"Creating dispatch rule for trunk {INBOUND_TRUNK_ID}, agent={DEFAULT_AGENT_ID} ...")
        rule = await lk.sip.create_sip_dispatch_rule(
            lkapi.CreateSIPDispatchRuleRequest(
                rule=lkapi.SIPDispatchRule(
                    dispatch_rule_individual=lkapi.SIPDispatchRuleIndividual(
                        room_prefix="sip-inbound-",
                        pin="",
                    )
                ),
                trunk_ids=[INBOUND_TRUNK_ID],
                metadata=json.dumps({"agent_id": DEFAULT_AGENT_ID}),
            )
        )
        print(f"  Dispatch rule created: {rule.sip_dispatch_rule_id}")
        print()
        print("=" * 60)
        print("SUCCESS. Add to .env:")
        print(f"  LIVEKIT_SIP_TRUNK_ID=ST_L5nQXGRLCGp9")
        print(f"  LIVEKIT_SIP_INBOUND_TRUNK_ID={INBOUND_TRUNK_ID}")
        print("Then restart: docker compose up -d bolna")
        print("=" * 60)
    except Exception as e:
        print(f"ERROR: {e}")
        sys.exit(1)
    finally:
        await lk.aclose()

asyncio.run(main())
