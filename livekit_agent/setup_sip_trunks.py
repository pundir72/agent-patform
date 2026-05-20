"""Run this script ONCE to create both outbound and inbound SIP trunks in LiveKit.

Usage:
    python setup_sip_trunks.py

After running:
  - Update LIVEKIT_SIP_TRUNK_ID in .env with the printed outbound trunk ID
  - Update LIVEKIT_SIP_INBOUND_TRUNK_ID in .env with the printed inbound trunk ID
  - Restart the bolna container
"""

import asyncio
import json
import os
import sys

from dotenv import load_dotenv

load_dotenv()

LIVEKIT_URL        = os.getenv("LIVEKIT_URL", "").replace("ws://", "http://").replace("wss://", "https://")
LIVEKIT_API_KEY    = os.getenv("LIVEKIT_API_KEY", "")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "")
PLIVO_AUTH_ID      = os.getenv("PLIVO_AUTH_ID", "")
PLIVO_AUTH_TOKEN   = os.getenv("PLIVO_AUTH_TOKEN", "")
PLIVO_PHONE_NUMBER = os.getenv("PLIVO_PHONE_NUMBER", "")
DEFAULT_AGENT_ID   = os.getenv("DEFAULT_INBOUND_AGENT_ID", "planters-01")


async def main():
    missing = [k for k, v in {
        "LIVEKIT_URL": LIVEKIT_URL,
        "LIVEKIT_API_KEY": LIVEKIT_API_KEY,
        "LIVEKIT_API_SECRET": LIVEKIT_API_SECRET,
        "PLIVO_AUTH_ID": PLIVO_AUTH_ID,
        "PLIVO_AUTH_TOKEN": PLIVO_AUTH_TOKEN,
        "PLIVO_PHONE_NUMBER": PLIVO_PHONE_NUMBER,
    }.items() if not v]
    if missing:
        print(f"ERROR: Missing env vars: {', '.join(missing)}")
        sys.exit(1)

    from livekit import api as lkapi

    lk = lkapi.LiveKitAPI(
        url=LIVEKIT_URL,
        api_key=LIVEKIT_API_KEY,
        api_secret=LIVEKIT_API_SECRET,
    )

    try:
        # ── 1. Outbound trunk (LiveKit → Plivo → customer) ───────────────────
        print("Creating OUTBOUND SIP trunk (LiveKit → Plivo → PSTN) ...")
        outbound = await lk.sip.create_outbound_trunk(
            lkapi.CreateSIPOutboundTrunkRequest(
                trunk=lkapi.SIPOutboundTrunkInfo(
                    name="Plivo Outbound",
                    address="sip.plivo.com",
                    numbers=[PLIVO_PHONE_NUMBER],
                    auth_username=PLIVO_AUTH_ID,
                    auth_password=PLIVO_AUTH_TOKEN,
                )
            )
        )
        outbound_id = outbound.sip_trunk_id
        print(f"  Outbound trunk created: {outbound_id}")

        # ── 2. Inbound trunk (Plivo → LiveKit → agent) ───────────────────────
        print("Creating INBOUND SIP trunk (Plivo → LiveKit) ...")
        inbound = await lk.sip.create_inbound_trunk(
            lkapi.CreateSIPInboundTrunkRequest(
                trunk=lkapi.SIPInboundTrunkInfo(
                    name="Plivo Inbound",
                    numbers=[PLIVO_PHONE_NUMBER],
                )
            )
        )
        inbound_id = inbound.sip_trunk_id
        print(f"  Inbound trunk created: {inbound_id}")

        # ── 3. Dispatch rule (each inbound call gets its own room) ───────────
        # SIPDispatchRuleIndividual creates a new room per call with room_prefix.
        print(f"Creating dispatch rule (default agent: {DEFAULT_AGENT_ID}) ...")
        rule = await lk.sip.create_sip_dispatch_rule(
            lkapi.CreateSIPDispatchRuleRequest(
                rule=lkapi.SIPDispatchRule(
                    dispatch_rule_individual=lkapi.SIPDispatchRuleIndividual(
                        room_prefix="sip-inbound-",
                        pin="",
                    )
                ),
                trunk_ids=[inbound_id],
                metadata=json.dumps({"agent_id": DEFAULT_AGENT_ID}),
            )
        )
        print(f"  Dispatch rule created: {rule.sip_dispatch_rule_id}")

        # ── Done ─────────────────────────────────────────────────────────────
        print()
        print("=" * 60)
        print("SUCCESS. Update your .env with these values:")
        print(f"  LIVEKIT_SIP_TRUNK_ID={outbound_id}")
        print(f"  LIVEKIT_SIP_INBOUND_TRUNK_ID={inbound_id}")
        print()
        print("Then restart: docker compose up -d bolna")
        print("=" * 60)

    except Exception as e:
        print(f"ERROR: {e}")
        sys.exit(1)
    finally:
        await lk.aclose()


if __name__ == "__main__":
    asyncio.run(main())
