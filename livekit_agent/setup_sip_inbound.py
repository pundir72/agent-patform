"""Run this script ONCE to create the LiveKit SIP inbound trunk + dispatch rule.

Usage:
    python setup_sip_inbound.py

What it does:
  1. Creates a SIP inbound trunk that accepts calls on your Plivo number.
  2. Creates a dispatch rule so every inbound call gets its own room and
     the agent_worker picks it up automatically.
  3. Prints the inbound trunk ID — add it to .env as LIVEKIT_SIP_INBOUND_TRUNK_ID.
"""

import asyncio
import json
import os
import sys

from dotenv import load_dotenv
from livekit import api as lkapi

load_dotenv()

LIVEKIT_URL    = os.getenv("LIVEKIT_URL", "").replace("ws://", "http://").replace("wss://", "https://")
LIVEKIT_API_KEY    = os.getenv("LIVEKIT_API_KEY", "")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "")
PLIVO_PHONE_NUMBER = os.getenv("PLIVO_PHONE_NUMBER", "")
DEFAULT_AGENT_ID   = os.getenv("DEFAULT_INBOUND_AGENT_ID", "planters-01")


async def main():
    if not all([LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET, PLIVO_PHONE_NUMBER]):
        print("ERROR: Missing LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET or PLIVO_PHONE_NUMBER in .env")
        sys.exit(1)

    lk = lkapi.LiveKitAPI(
        url=LIVEKIT_URL,
        api_key=LIVEKIT_API_KEY,
        api_secret=LIVEKIT_API_SECRET,
    )

    try:
        # ── Step 1: Create inbound SIP trunk ─────────────────────────────────
        print(f"Creating inbound SIP trunk for number {PLIVO_PHONE_NUMBER} ...")
        trunk = await lk.sip.create_sip_inbound_trunk(
            lkapi.CreateSIPInboundTrunkRequest(
                trunk=lkapi.SIPInboundTrunkInfo(
                    name="Plivo Inbound",
                    numbers=[PLIVO_PHONE_NUMBER],
                    # No allowed_addresses set — accepts from any IP (Plivo's IPs vary)
                    # If you want to restrict, add Plivo's SIP IP ranges here.
                )
            )
        )
        inbound_trunk_id = trunk.sip_trunk_id
        print(f"  Inbound trunk created: {inbound_trunk_id}")

        # ── Step 2: Create dispatch rule ──────────────────────────────────────
        # Every inbound call gets a unique room prefixed "sip-inbound-".
        # The agent_id is injected as room metadata so agent_worker knows which
        # agent config to load. Change DEFAULT_AGENT_ID in .env to set the default.
        print(f"Creating dispatch rule (default agent: {DEFAULT_AGENT_ID}) ...")
        rule = await lk.sip.create_sip_dispatch_rule(
            lkapi.CreateSIPDispatchRuleRequest(
                rule=lkapi.SIPDispatchRule(
                    dispatch_rule_direct=lkapi.SIPDispatchRuleDirect(
                        room_prefix="sip-inbound-",
                        pin="",
                    )
                ),
                trunk_ids=[inbound_trunk_id],
                # Metadata is passed to the room and visible to agent_worker
                # as participant.metadata when the SIP participant joins.
                metadata=json.dumps({"agent_id": DEFAULT_AGENT_ID}),
            )
        )
        print(f"  Dispatch rule created: {rule.sip_dispatch_rule_id}")

        # ── Done ─────────────────────────────────────────────────────────────
        print()
        print("=" * 60)
        print("SUCCESS. Add this to your .env file:")
        print(f"  LIVEKIT_SIP_INBOUND_TRUNK_ID={inbound_trunk_id}")
        print()
        print("Then configure Plivo (see instructions below).")
        print("=" * 60)

    finally:
        await lk.aclose()


if __name__ == "__main__":
    asyncio.run(main())
