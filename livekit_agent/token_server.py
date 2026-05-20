import asyncio
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import time
import uuid
import wave
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import bcrypt
import httpx
import jwt
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from livekit import api as lkapi, rtc
from livekit.api import AccessToken, VideoGrants
from pydantic import BaseModel
try:
    import razorpay
except Exception:  # pragma: no cover
    razorpay = None

import database
from keycloak_client import KeycloakClient
import knowledge_base

# ── Knowledge Base (pgvector RAG) ──────────────────────────────────────────
# Optional feature — only activated when KB_DATABASE_URL env var is set.
# If pgvector / psycopg2 are not installed, KB is silently disabled.
try:
    from kb_routes import kb_router as _kb_router
    import knowledge_base as _kb
    _KB_MODULES_AVAILABLE = True
except ImportError:
    _KB_MODULES_AVAILABLE = False

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_THIS_DIR, ".env"), override=True)

app = FastAPI()

# In-memory map: room_name → Plivo CallUUID (for inbound SIP calls)
# Used to force-hangup via Plivo REST API when the agent ends the call.
_plivo_call_uuid_map: dict[str, str] = {}

# ── Mount KB routes if pgvector is configured ──────────────────────────────
if _KB_MODULES_AVAILABLE and os.getenv("KB_DATABASE_URL"):
    try:
        _kb.init_db()
        app.include_router(_kb_router)
        logging.getLogger(__name__).info("[KB] Knowledge base routes mounted")
    except Exception as _kb_err:
        logging.getLogger(__name__).warning(f"[KB] init failed (KB disabled): {_kb_err}")
# ───────────────────────────────────────────────────────────────────────────

# ─── CORS ────────────────────────────────────────────────────────
# FIX #1: allow_origins=["*"] + allow_credentials=True is rejected by all
# browsers (CORS spec disallows it).  Read allowed origins from env so the
# same image works in dev (localhost) and prod without code changes.
_CORS_ORIGINS_RAW = os.getenv("CORS_ALLOWED_ORIGINS", "http://localhost:3000,http://localhost:8080")
_CORS_ORIGINS = [o.strip() for o in _CORS_ORIGINS_RAW.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

LIVEKIT_URL = os.getenv("LIVEKIT_URL", "ws://livekit-server:7880")
LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY", "")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "")

# FIX #2: Refuse to start with the default JWT secret — avoids silent auth bypass.
JWT_SECRET = os.getenv("JWT_SECRET", "")
if not JWT_SECRET:
    raise RuntimeError(
        "JWT_SECRET env var is required and must not be empty. "
        "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
    )

# Allowed recording-proxy hostnames (prevents SSRF via the proxy endpoint).
# FIX #5: Restrict proxy to known external recording hostnames only.
_PROXY_ALLOWED_HOSTS_RAW = os.getenv("RECORDING_PROXY_ALLOWED_HOSTS", "")
_PROXY_ALLOWED_HOSTS: set[str] = {
    h.strip() for h in _PROXY_ALLOWED_HOSTS_RAW.split(",") if h.strip()
}

# ─── JWT Auth Helpers ─────────────────────────────────────────────


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(12)).decode()


def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())


def create_jwt_token(
    user_id: str,
    email: str,
    name: str,
    role: str = "analyst",
    extra: dict | None = None,
) -> str:
    payload = {
        "sub": user_id,
        "email": email,
        "name": name,
        "role": role,
        "exp": datetime.now(timezone.utc) + timedelta(hours=24),
    }
    if extra:
        payload.update(extra)
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def decode_jwt_token(token: str) -> dict:
    return jwt.decode(token, JWT_SECRET, algorithms=["HS256"])


# ─── Role & Auth Constants ────────────────────────────────────────
ROLE_SUPERADMIN     = "superadmin"
ROLE_ADMIN          = "admin"
ROLE_CHANNEL_PARTNER = "channel_partner"
ROLE_CLIENT         = "client"
ROLE_ANALYST        = "analyst"
ROLE_BRIDGE         = "bridge"

ROLE_PRIORITY = [
    ROLE_SUPERADMIN,
    ROLE_ADMIN,
    ROLE_CHANNEL_PARTNER,
    ROLE_CLIENT,
    ROLE_ANALYST,
    ROLE_BRIDGE,
]

AUTH_PROVIDER = os.getenv("AUTH_PROVIDER", "local")  # "local" | "keycloak"
# ──────────────────────────────────────────────────────────────────

MANAGED_ROLES = [ROLE_SUPERADMIN, ROLE_ADMIN, ROLE_CHANNEL_PARTNER, ROLE_CLIENT, ROLE_ANALYST]

ALLOWED_CHILD_ROLES: dict[str, set] = {
    ROLE_SUPERADMIN:     {ROLE_ADMIN, ROLE_CHANNEL_PARTNER, ROLE_CLIENT, ROLE_ANALYST},
    ROLE_ADMIN:          {ROLE_CHANNEL_PARTNER, ROLE_CLIENT, ROLE_ANALYST},
    ROLE_CHANNEL_PARTNER: {ROLE_CLIENT, ROLE_ANALYST},
}

# Keycloak client (no-op when AUTH_PROVIDER != "keycloak")
KEYCLOAK = KeycloakClient()

# ─── Integration env vars ─────────────────────────────────────────
ACTIVEPIECES_BASE_URL        = os.getenv("ACTIVEPIECES_BASE_URL", "https://cloud.activepieces.com/api/v1")
ACTIVEPIECES_API_KEY         = os.getenv("ACTIVEPIECES_API_KEY", "")
ACTIVEPIECES_PROJECT_ID      = os.getenv("ACTIVEPIECES_PROJECT_ID", "")
ACTIVEPIECES_FOLDER_ID       = os.getenv("ACTIVEPIECES_FOLDER_ID", "")
ACTIVEPIECES_TIMEOUT_SECONDS = int(os.getenv("ACTIVEPIECES_TIMEOUT_SECONDS", "30"))

CHATWOOT_BASE_URL          = os.getenv("CHATWOOT_BASE_URL", "")
CHATWOOT_API_ACCESS_TOKEN  = os.getenv("CHATWOOT_API_ACCESS_TOKEN", "")
CHATWOOT_ACCOUNT_ID        = os.getenv("CHATWOOT_ACCOUNT_ID", "")
CHATWOOT_INBOX_ID          = os.getenv("CHATWOOT_INBOX_ID", "")
CHATWOOT_TIMEOUT_SECONDS   = int(os.getenv("CHATWOOT_TIMEOUT_SECONDS", "30"))

BILLING_CURRENCY     = os.getenv("BILLING_CURRENCY", "INR")
FLOW_WEBHOOK_SECRET  = os.getenv("FLOW_WEBHOOK_SECRET", "")
RAZORPAY_KEY_ID      = os.getenv("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET  = os.getenv("RAZORPAY_KEY_SECRET", "")
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "")
# ──────────────────────────────────────────────────────────────────

import sqlite3  # noqa: E402  (used in RBAC keycloak error handling)


def normalize_role(role: str | None) -> str:
    value = (role or "").strip().lower()
    aliases = {
        "super_admin": ROLE_SUPERADMIN,
        "super-admin": ROLE_SUPERADMIN,
        "cp": ROLE_CHANNEL_PARTNER,
        "channelpartner": ROLE_CHANNEL_PARTNER,
        "channel-partner": ROLE_CHANNEL_PARTNER,
    }
    value = aliases.get(value, value)
    if value in (ROLE_SUPERADMIN, ROLE_ADMIN, ROLE_CHANNEL_PARTNER, ROLE_CLIENT, ROLE_ANALYST, ROLE_BRIDGE):
        return value
    return ROLE_CLIENT if AUTH_PROVIDER == "keycloak" else ROLE_ANALYST


def select_primary_role(roles: list[str]) -> str:
    normalized = {normalize_role(r) for r in roles}
    for candidate in ROLE_PRIORITY:
        if candidate in normalized:
            return candidate
    return ROLE_CLIENT if AUTH_PROVIDER == "keycloak" else ROLE_ANALYST


def role_is_manager(role: str) -> bool:
    return normalize_role(role) in (ROLE_SUPERADMIN, ROLE_ADMIN, ROLE_CHANNEL_PARTNER)


def role_has_full_dashboard_access(role: str) -> bool:
    normalized = normalize_role(role)
    return normalized not in (ROLE_ANALYST, ROLE_BRIDGE)


def extract_roles_from_token_payload(payload: dict) -> list[str]:
    roles = set()
    realm_roles = payload.get("realm_access", {}).get("roles", [])
    if isinstance(realm_roles, list):
        roles.update(str(r) for r in realm_roles)
    resource_access = payload.get("resource_access", {})
    if isinstance(resource_access, dict):
        for resource_value in resource_access.values():
            if not isinstance(resource_value, dict):
                continue
            resource_roles = resource_value.get("roles", [])
            if isinstance(resource_roles, list):
                roles.update(str(r) for r in resource_roles)
    if payload.get("role"):
        roles.add(str(payload.get("role")))
    return list(roles)


def build_user_from_keycloak_payload(payload: dict) -> dict:
    roles = extract_roles_from_token_payload(payload)
    role = select_primary_role(roles)
    user_id = payload.get("sub") or ""
    email = payload.get("email") or payload.get("preferred_username") or ""
    name = payload.get("name") or " ".join(
        p for p in [payload.get("given_name"), payload.get("family_name")] if p
    ).strip()
    if not name:
        name = email or "User"
    return {
        "id": user_id,
        "email": email,
        "name": name,
        "role": role,
        "roles": sorted({normalize_role(r) for r in roles}),
        "auth_provider": "keycloak",
    }


async def try_decode_bridge_token(token: str) -> dict | None:
    try:
        payload = await asyncio.to_thread(decode_jwt_token, token)
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None
    if payload.get("role") != ROLE_BRIDGE:
        return None
    return {
        "id": payload.get("sub", ""),
        "email": payload.get("email", ""),
        "name": payload.get("name", "Bridge"),
        "role": ROLE_BRIDGE,
        "roles": [ROLE_BRIDGE],
        "auth_provider": "local",
    }


async def try_decode_local_app_token(token: str) -> dict | None:
    try:
        payload = await asyncio.to_thread(decode_jwt_token, token)
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None
    if payload.get("role") == ROLE_BRIDGE:
        return None
    user_id = payload.get("sub")
    if not user_id:
        return None
    role = normalize_role(payload.get("role"))
    email = payload.get("email", "")
    name = payload.get("name", "User")
    impersonated_by = payload.get("impersonated_by")
    return {
        "id": user_id,
        "email": email,
        "name": name,
        "role": role,
        "roles": [role],
        "auth_provider": payload.get("auth_provider", "local"),
        "impersonated_by": impersonated_by,
        "token_type": payload.get("token_type", "local"),
    }


async def get_current_user(request: Request) -> dict | None:
    """Extract user from Authorization header. Returns None if no token."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    token = auth_header[7:]

    bridge_user = await try_decode_bridge_token(token)
    if bridge_user:
        return bridge_user

    local_app_user = await try_decode_local_app_token(token)
    if local_app_user and local_app_user.get("token_type") in ("local", "impersonation", "app"):
        if local_app_user.get("id"):
            await asyncio.to_thread(
                database.upsert_org_user_from_auth,
                local_app_user["id"],
                local_app_user.get("email"),
                local_app_user.get("name") or "User",
                local_app_user.get("role") or ROLE_CLIENT,
                local_app_user.get("auth_provider") or "local",
            )
        return local_app_user

    if AUTH_PROVIDER == "keycloak":
        try:
            payload = await asyncio.to_thread(KEYCLOAK.decode_access_token, token)
            user = build_user_from_keycloak_payload(payload)
            if user.get("id"):
                await asyncio.to_thread(
                    database.upsert_org_user_from_auth,
                    user["id"],
                    user.get("email"),
                    user.get("name") or "User",
                    user.get("role") or ROLE_CLIENT,
                    "keycloak",
                )
            return user
        except Exception:
            return None

    try:
        payload = await asyncio.to_thread(decode_jwt_token, token)
        user = await asyncio.to_thread(database.get_user_by_id, payload["sub"])
        if not user:
            return None
        return {
            "id": user["id"],
            "email": user["email"],
            "name": user["name"],
            "role": normalize_role(user.get("role", ROLE_ANALYST)),
            "roles": [normalize_role(user.get("role", ROLE_ANALYST))],
            "auth_provider": "local",
        }
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None


async def require_user(request: Request) -> dict:
    """Like get_current_user but raises 401 instead of returning None."""
    user = await get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


async def require_admin(request: Request) -> dict:
    """Require authenticated admin role."""
    user = await require_user(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


# ─── Auth / RBAC helpers ─────────────────────────────────────────

async def require_auth(request: Request) -> dict:
    """Alias for require_user — raises 401 if not authenticated."""
    return await require_user(request)


async def require_manager(request: Request) -> dict:
    """Require superadmin / admin / channel_partner role."""
    user = await require_user(request)
    if not role_is_manager(user.get("role", "")):
        raise HTTPException(status_code=403, detail="Manager access required")
    return user


async def require_full_dashboard_access(request: Request) -> dict:
    """Require any role that has full dashboard access (not analyst/bridge)."""
    user = await require_user(request)
    if not role_has_full_dashboard_access(user.get("role", "")):
        raise HTTPException(status_code=403, detail="Full dashboard access required")
    return user


def can_manage_user(actor: dict, target: dict, descendants_cache: set | None = None) -> bool:
    actor_role = normalize_role(actor.get("role"))
    target_role = normalize_role(target.get("role"))
    if actor_role == ROLE_SUPERADMIN:
        return True
    if actor_role == ROLE_ADMIN:
        return target_role in (ROLE_CHANNEL_PARTNER, ROLE_CLIENT, ROLE_ANALYST)
    if actor_role == ROLE_CHANNEL_PARTNER:
        if descendants_cache is not None:
            return target.get("id") in descendants_cache
        return False
    return False


def can_create_role(actor_role: str, target_role: str) -> bool:
    return target_role in ALLOWED_CHILD_ROLES.get(actor_role, set())


async def can_access_agent(actor: dict | None, agent: dict) -> bool:
    if not actor:
        return True  # public/embed access (widget)
    role = normalize_role(actor.get("role", ""))
    if role in (ROLE_SUPERADMIN, ROLE_ADMIN):
        return True
    owner = agent.get("owner_user_id")
    if not owner:
        return False  # unowned agents are admin-only; clients cannot see them
    if owner == actor.get("id"):
        return True
    if role == ROLE_CHANNEL_PARTNER:
        descendants = set(await asyncio.to_thread(database.get_org_descendant_ids, actor.get("id")))
        return owner in descendants
    return False


async def filter_agents_for_actor(actor: dict | None, agents: list) -> list:
    if not actor:
        return agents
    role = normalize_role(actor.get("role", ""))
    if role in (ROLE_SUPERADMIN, ROLE_ADMIN):
        return agents
    result = []
    for agent in agents:
        if await can_access_agent(actor, agent):
            result.append(agent)
    return result


async def get_visible_user_scope(actor: dict) -> set | None:
    """Returns a set of accessible user IDs, or None meaning 'all'."""
    role = normalize_role(actor.get("role", ""))
    if role in (ROLE_SUPERADMIN, ROLE_ADMIN):
        return None
    if role == ROLE_CHANNEL_PARTNER:
        descendants = set(await asyncio.to_thread(database.get_org_descendant_ids, actor.get("id")))
        descendants.add(actor.get("id"))
        return descendants
    return {actor.get("id")}


def get_razorpay_client():
    if not razorpay:
        raise HTTPException(status_code=500, detail="Razorpay SDK not installed")
    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
        raise HTTPException(status_code=500, detail="Razorpay credentials not configured")
    return razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))


async def initiate_livekit_sip_call(
    recipient_phone_number: str,
    agent_id: str,
    from_number: str | None = None,
    campaign_id: str | None = None,
    campaign_contact_id: str | None = None,
) -> dict:
    """Initiate an outbound call via LiveKit SIP trunk (Plivo SIP) and return call info dict.

    LiveKit creates a room, dispatches agent_worker automatically, and places
    the PSTN call via the configured Plivo SIP trunk — no Plivo REST API needed.
    """
    trunk_id = os.getenv("LIVEKIT_SIP_TRUNK_ID", "")
    if not trunk_id:
        raise HTTPException(status_code=500, detail="LIVEKIT_SIP_TRUNK_ID not set — create a SIP trunk in LiveKit Cloud dashboard first")

    default_phone = os.getenv("PLIVO_PHONE_NUMBER", "")
    caller = from_number or default_phone
    if not caller:
        raise HTTPException(status_code=500, detail="No from-number configured")

    # Sanitize scientific notation numbers (Excel exports e.g. 9.16E+12 → 9163XXXXXXX)
    if "e" in recipient_phone_number.lower() and "+" in recipient_phone_number.lower():
        try:
            recipient_phone_number = str(int(float(recipient_phone_number)))
        except (ValueError, OverflowError):
            pass

    # Add +91 country code for 10-digit Indian numbers
    if recipient_phone_number.isdigit() and len(recipient_phone_number) == 10:
        recipient_phone_number = "+91" + recipient_phone_number

    room_name = f"sip-{uuid.uuid4().hex[:12]}"
    participant_meta = json.dumps({
        "agent_id": agent_id,
        "campaign_id": campaign_id or "",
        "campaign_contact_id": campaign_contact_id or "",
    })

    # ── DEBUG: confirm what metadata is being embedded ────────────────────────
    logging.info(
        f"[CALL-DEBUG] SIP call setup: "
        f"room={room_name!r} "
        f"agent_id={agent_id!r} "
        f"participant_meta={participant_meta!r}"
    )

    lk = lkapi.LiveKitAPI(
        url=os.getenv("LIVEKIT_URL", ""),
        api_key=os.getenv("LIVEKIT_API_KEY", ""),
        api_secret=os.getenv("LIVEKIT_API_SECRET", ""),
    )
    try:
        participant = await lk.sip.create_sip_participant(
            lkapi.CreateSIPParticipantRequest(
                sip_trunk_id=trunk_id,
                sip_call_to=recipient_phone_number,
                sip_number=caller,
                room_name=room_name,
                participant_identity="customer",
                participant_metadata=participant_meta,
                play_dialtone=True,
            )
        )
        logging.info(f"[SIP] Outbound call initiated: room={room_name} to={recipient_phone_number} sip_call_id={participant.sip_call_id}")

        # Small delay to ensure the SIP room is fully created before dispatching
        # the agent worker — avoids a race where the worker joins before the room exists.
        await asyncio.sleep(0.5)

        # Dispatch the agent worker to the room — without this the worker is
        # registered but never assigned to the newly-created SIP room.
        _agent_name = os.getenv("AGENT_NAME", "").strip()
        if not _agent_name:
            logging.error(f"[SIP] AGENT_NAME env var is empty — dispatch will fail. Set AGENT_NAME in .env")
        try:
            dispatch = await lk.agent_dispatch.create_dispatch(
                lkapi.CreateAgentDispatchRequest(
                    room=room_name,
                    agent_name=_agent_name,
                    metadata=participant_meta,
                )
            )
            logging.info(f"[SIP] Agent dispatched: room={room_name} agent_name={_agent_name!r} dispatch_id={dispatch.id} agent_id={agent_id}")
        except Exception as _de:
            logging.error(f"[SIP] Agent dispatch FAILED for room={room_name} agent_name={_agent_name!r}: {_de}")

        return {
            "room_name": room_name,
            "provider_id": participant.sip_call_id,
            "sip_call_id": participant.sip_call_id,
            "participant_id": participant.participant_id,
            "raw": {"sip_call_id": participant.sip_call_id, "participant_id": participant.participant_id, "room_name": room_name},
        }
    finally:
        await lk.aclose()


def normalize_phone_number(value: str | None) -> str:
    """Normalize a DID/caller number for stable route lookup."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "e" in raw.lower() and "+" in raw.lower():
        try:
            raw = str(int(float(raw)))
        except (ValueError, OverflowError):
            pass
    plus = raw.startswith("+")
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return ""
    if plus:
        return f"+{digits}"
    if len(digits) == 10:
        return f"+91{digits}"
    return f"+{digits}" if len(digits) > 10 else digits


def _route_lookup_candidates(value: str | None) -> list[str]:
    normalized = normalize_phone_number(value)
    if not normalized:
        return []
    candidates = [normalized]
    if normalized.startswith("+"):
        candidates.append(normalized[1:])
    if normalized.startswith("+91") and len(normalized) == 13:
        candidates.append(normalized[-10:])
    return list(dict.fromkeys(candidates))


def resolve_inbound_route(to_number: str | None) -> dict | None:
    for candidate in _route_lookup_candidates(to_number):
        route = database.get_inbound_route_by_number(candidate)
        if route:
            return route
    return None


async def create_livekit_inbound_route(
    *,
    phone_number: str,
    agent_id: str,
    name: str = "",
    allowed_addresses: list[str] | None = None,
    existing_trunk_id: str = "",
) -> dict:
    """Create a LiveKit inbound trunk and dispatch rule for one DID/agent."""
    if not LIVEKIT_API_KEY or not LIVEKIT_API_SECRET:
        raise HTTPException(status_code=500, detail="LiveKit API credentials are not configured")
    if not LIVEKIT_URL:
        raise HTTPException(status_code=500, detail="LIVEKIT_URL is not configured")
    agent_name = os.getenv("AGENT_NAME", "").strip()
    if not agent_name:
        raise HTTPException(status_code=500, detail="AGENT_NAME is not configured")

    api_url = LIVEKIT_URL.replace("ws://", "http://").replace("wss://", "https://")
    route_name = name.strip() or f"Inbound {phone_number}"
    metadata = json.dumps({
        "agent_id": agent_id,
        "call_direction": "inbound",
        "inbound_number": phone_number,
    })

    lk = lkapi.LiveKitAPI(
        url=api_url,
        api_key=LIVEKIT_API_KEY,
        api_secret=LIVEKIT_API_SECRET,
    )
    try:
        trunk_id = existing_trunk_id.strip()
        if not trunk_id:
            trunk_info = lkapi.SIPInboundTrunkInfo(
                name=route_name,
                numbers=[phone_number],
            )
            if allowed_addresses:
                trunk_info.allowed_addresses.extend([a.strip() for a in allowed_addresses if a.strip()])

            trunk = await lk.sip.create_sip_inbound_trunk(
                lkapi.CreateSIPInboundTrunkRequest(trunk=trunk_info)
            )
            trunk_id = trunk.sip_trunk_id

        rule = await lk.sip.create_sip_dispatch_rule(
            lkapi.CreateSIPDispatchRuleRequest(
                rule=lkapi.SIPDispatchRule(
                    dispatch_rule_individual=lkapi.SIPDispatchRuleIndividual(
                        room_prefix=f"sip-in-{agent_id[:8]}-",
                        pin="",
                    )
                ),
                trunk_ids=[trunk_id],
                metadata=metadata,
                room_config=lkapi.RoomConfiguration(
                    agents=[
                        lkapi.RoomAgentDispatch(
                            agent_name=agent_name,
                            metadata=metadata,
                        )
                    ]
                ),
            )
        )
        return {
            "livekit_trunk_id": trunk_id,
            "livekit_dispatch_rule_id": rule.sip_dispatch_rule_id,
            "metadata": metadata,
        }
    finally:
        await lk.aclose()


# Keep Plivo REST fallback for inbound/webhook flows — not used for outbound anymore
async def initiate_plivo_outbound_call(
    recipient_phone_number: str,
    agent_id: str,
    from_number: str | None = None,
    campaign_id: str | None = None,
    campaign_contact_id: str | None = None,
) -> dict:
    """Legacy Plivo REST outbound — use initiate_livekit_sip_call instead."""
    try:
        import plivo as _plivo
    except ImportError:
        raise HTTPException(status_code=500, detail="plivo SDK not installed")

    auth_id = os.getenv("PLIVO_AUTH_ID", "")
    auth_token = os.getenv("PLIVO_AUTH_TOKEN", "")
    default_phone = os.getenv("PLIVO_PHONE_NUMBER", "")
    if not auth_id or not auth_token:
        raise HTTPException(status_code=500, detail="Plivo credentials not configured")

    caller = from_number or default_phone
    if not caller:
        raise HTTPException(status_code=500, detail="No Plivo from-number configured")

    if "e" in recipient_phone_number.lower() and "+" in recipient_phone_number.lower():
        try:
            recipient_phone_number = str(int(float(recipient_phone_number)))
        except (ValueError, OverflowError):
            pass

    if recipient_phone_number.isdigit() and len(recipient_phone_number) == 10:
        recipient_phone_number = "+91" + recipient_phone_number

    public_url = os.getenv("PUBLIC_URL", "").rstrip("/")
    if not public_url:
        raise HTTPException(status_code=500, detail="PUBLIC_URL env var not set")
    params: dict = {"agent_id": agent_id}
    if campaign_id:
        params["campaign_id"] = campaign_id
    if campaign_contact_id:
        params["campaign_contact_id"] = campaign_contact_id
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    answer_url = f"{public_url}/plivo/connect?{qs}"
    hangup_url = f"{public_url}/plivo/hangup?{qs}"
    amd_url = f"{public_url}/plivo/amd?{qs}"

    client = _plivo.RestClient(auth_id, auth_token)
    response = client.calls.create(
        from_=caller,
        to_=recipient_phone_number,
        answer_url=answer_url,
        answer_method="POST",
        hangup_url=hangup_url,
        hangup_method="POST",
        machine_detection="detectamd",
        machine_detection_time=7000,
        machine_detection_url=amd_url,
        machine_detection_method="POST",
    )
    return {"raw": response, "provider_id": getattr(response, "request_uuid", None)}


# ─── Auth Pydantic Models ────────────────────────────────────────

class RegisterRequest(BaseModel):
    email: str
    password: str
    name: str
    role: str = "client"


class LoginRequest(BaseModel):
    email: str
    password: str


class ImpersonateRequest(BaseModel):
    user_id: str


class RBACUserCreateRequest(BaseModel):
    email: str
    name: str
    password: str
    role: str
    parent_id: str | None = None


class RBACUserUpdateRequest(BaseModel):
    name: str | None = None
    role: str | None = None
    parent_id: str | None = None
    password: str | None = None
    is_active: bool | None = None


class BillingCheckoutRequest(BaseModel):
    plan_id: str
    billing_interval: str = "monthly"


class BillingVerifyRequest(BaseModel):
    transaction_id: str
    razorpay_payment_id: str
    razorpay_subscription_id: str
    razorpay_signature: str


class JourneyFlowCreateRequest(BaseModel):
    name: str
    description: str | None = None
    template_id: str | None = None
    status: str = "draft"
    entry_channel: str = "whatsapp"
    trigger_type: str = "manual"
    trigger_config: dict = {}
    nodes: list[dict] = []
    edges: list[dict] = []
    settings: dict = {}


class JourneyFlowUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    status: str | None = None
    template_id: str | None = None
    entry_channel: str | None = None
    trigger_type: str | None = None
    trigger_config: dict | None = None
    nodes: list[dict] | None = None
    edges: list[dict] | None = None
    settings: dict | None = None
    metrics: dict | None = None


class JourneyFlowSimulateRequest(BaseModel):
    contact: dict = {}
    event: dict = {}


class JourneyFlowRunRequest(BaseModel):
    contact: dict = {}
    event: dict = {}
    run_mode: str = "live"


class JourneyFlowEventTriggerRequest(BaseModel):
    event_type: str
    contact: dict = {}
    event: dict = {}


class AITestBotRunRequest(BaseModel):
    agent_b_id: str                          # the agent under test (required)
    agent_a_id: str | None = None            # optional: legacy / explicit caller agent
    scenario_type: str = "interested"        # interested | price_objector | busy | not_interested | confused | custom
    starter_message: str | None = None       # custom opening line (used for 'custom' scenario or override)
    max_turns: int = 10
    timeout_seconds: int = 120
    recording_max_seconds: int | None = 120
    stop_keywords: list[str] | None = None
    generate_real_call_recording: bool = False
    runtime_mode: str = "text"


# ── Scenario templates for the built-in caller bot ─────────────────────────

_SCENARIO_TEMPLATES: dict[str, dict] = {
    "interested": {
        "label": "Interested Customer",
        "emoji": "😊",
        "description": "Genuinely interested, asks questions, wants to proceed.",
        "persona": "You are a genuinely interested customer. Ask relevant questions and show willingness to proceed. React positively when given good information.",
        "opener": "Hi, I came across your service and I'm quite interested. Can you tell me more?",
    },
    "price_objector": {
        "label": "Price Objector",
        "emoji": "💰",
        "description": "Interested but thinks the price is too high. Needs convincing.",
        "persona": "You are interested but feel the price is too high. Push back on pricing and ask for justification or discounts.",
        "opener": "I'm interested but honestly the price seems quite high. Can you justify it?",
    },
    "busy": {
        "label": "Busy / Short on Time",
        "emoji": "⏰",
        "description": "Distracted, gives short answers, hard to engage.",
        "persona": "You are very busy and distracted. Give short answers. Say you only have 2-3 minutes. The agent must earn your attention.",
        "opener": "I only have 2 minutes right now. What's this about?",
    },
    "not_interested": {
        "label": "Not Interested",
        "emoji": "🙅",
        "description": "Skeptical, says they're already looking at alternatives.",
        "persona": "You are skeptical and not very interested. Say you are already looking at other options. The agent must convince you to stay.",
        "opener": "Look, I'm actually looking at other options already. Make it quick.",
    },
    "confused": {
        "label": "Confused Customer",
        "emoji": "🤔",
        "description": "Doesn't understand the product. Needs clear explanation.",
        "persona": "You are confused about what is being offered. Keep asking for clarification. Don't agree to anything until it makes sense to you.",
        "opener": "I'm not really sure I understand what you're offering. Can you explain from the beginning?",
    },
    "custom": {
        "label": "Custom Scenario",
        "emoji": "✏️",
        "description": "Write your own opening message and scenario.",
        "persona": "You are a realistic customer caller. Respond naturally based on what the agent says.",
        "opener": "",
    },
}


def _build_virtual_caller_agent(target_agent: dict, scenario_type: str, custom_message: str | None) -> dict:
    """Build a virtual caller bot from the target agent context + scenario type.
    No second agent needs to be created by the user."""
    template = _SCENARIO_TEMPLATES.get(scenario_type) or _SCENARIO_TEMPLATES["interested"]
    target_prompt = str(target_agent.get("system_prompt") or "")

    # Extract domain context from the target agent's prompt (first 400 chars is enough)
    domain_hint = target_prompt[:400].strip()

    persona = (
        f"{template['persona']}\n\n"
        f"Context: You are calling an AI agent. Here is context about what the agent does:\n{domain_hint}\n\n"
        "CRITICAL RULES YOU MUST FOLLOW:\n"
        "1. ALWAYS read and directly react to what the agent JUST said before asking anything new.\n"
        "2. NEVER repeat a question or statement you already made in a previous turn.\n"
        "3. If the agent answered your question — acknowledge it ('Got it', 'That makes sense', 'Interesting') then ask a NEW follow-up based on their answer.\n"
        "4. Progress the conversation forward each turn: initial curiosity → understanding → deeper questions → conclusion.\n"
        "5. Keep each reply under 25 words.\n"
        "6. Do not reveal you are a test bot or AI."
    )

    opener = custom_message or template["opener"] or "Hello, I need some information."

    return {
        "id": f"virtual-caller-{scenario_type}",
        "name": "Test Customer",
        "system_prompt": persona,
        "welcome_message": opener,
        "llm_provider": "openai",
        "llm_model": "gpt-4.1-mini",
        "tts_provider": "openai",  # caller always uses OpenAI TTS — no ElevenLabs voice ID
        "tts_voice": "nova",       # always use a different voice from the agent
        "elevenlabs_voice_id": "",
        "stt_provider": target_agent.get("stt_provider") or "deepgram",
        "stt_language": target_agent.get("stt_language") or "en",
        "tools_enabled": False,
        "pipeline_type": "standard",
        "_virtual": True,
        "_scenario_type": scenario_type,
        "_scenario_label": template["label"],
    }


class ActivepiecesSettingsRequest(BaseModel):
    base_url: str | None = None
    api_key: str | None = None
    project_id: str | None = None
    folder_id: str | None = None
    is_enabled: bool | None = None


class ChatwootSettingsRequest(BaseModel):
    base_url: str | None = None
    api_access_token: str | None = None
    account_id: str | None = None
    inbox_id: str | None = None
    is_enabled: bool | None = None


# ─── Agent Pydantic Models ───────────────────────────────────────

class WebhookTool(BaseModel):
    name: str
    description: str
    url: str
    method: str = "POST"
    platform: str = "custom"
    parameters: dict | None = None


class BuiltinTools(BaseModel):
    get_current_time: bool = False
    calculate: bool = False
    web_search: bool = False
    lookup_weather: bool = False


class ToolsConfig(BaseModel):
    builtin: BuiltinTools = BuiltinTools()
    webhooks: list[WebhookTool] = []


class AnalyticsConfig(BaseModel):
    webhook_url: str | None = None
    summarization_enabled: bool = False
    extraction_enabled: bool = False
    extraction_fields: list[str] = []
    extraction_prompt: str | None = None


class AgentConfig(BaseModel):
    name: str
    system_prompt: str = "You are a helpful voice AI assistant."
    pipeline_type: str = "standard"
    llm_provider: str = "openai"
    llm_model: str = "gpt-4.1-mini"
    llm_temperature: float = 0.7
    llm_max_tokens: int = 200
    tts_provider: str = "openai"
    tts_voice: str = "nova"
    elevenlabs_voice_id: str | None = None
    elevenlabs_model: str | None = None
    stt_provider: str = "openai"
    stt_model: str | None = None  # None = auto-select per provider: whisper-1 for openai, nova-3 for deepgram
    realtime_model: str = "gpt-4.1-mini-realtime"
    realtime_voice: str = "nova"
    tools_enabled: bool = False
    tools: ToolsConfig | None = None
    knowledge_base_ids: list[str] = []
    owner_user_id: str | None = None
    welcome_message: str = "Greet the user and offer your assistance."
    analytics: AnalyticsConfig | None = None
    plivo_phone_number: str = ""
    tts_speed: str = "custom"
    tts_speed_value: float = 1.0
    elevenlabs_stability: float = 0.5
    elevenlabs_style: float = 0.2
    track_phone_collection: bool = False  # enable phone number collection state tracking
    use_deepgram_only: bool = False  # force both STT and TTS to use Deepgram


class AgentUpdate(BaseModel):
    name: str | None = None
    system_prompt: str | None = None
    pipeline_type: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    llm_temperature: float | None = None
    llm_max_tokens: int | None = None
    tts_provider: str | None = None
    tts_voice: str | None = None
    elevenlabs_voice_id: str | None = None
    elevenlabs_model: str | None = None
    tts_speed: str | None = None
    tts_speed_value: float | None = None
    elevenlabs_stability: float | None = None
    elevenlabs_style: float | None = None
    track_phone_collection: bool | None = None
    use_deepgram_only: bool | None = None
    stt_provider: str | None = None
    stt_model: str | None = None
    stt_language: str | None = None
    realtime_model: str | None = None
    realtime_voice: str | None = None
    tools_enabled: bool | None = None
    tools: ToolsConfig | None = None
    knowledge_base_ids: list[str] | None = None
    owner_user_id: str | None = None
    welcome_message: str | None = None
    analytics: AnalyticsConfig | None = None
    plivo_phone_number: str | None = None
    transfer_phone_number: str | None = None
    silence_engage_seconds: float | None = None
    silence_hangup_seconds: float | None = None


class AgentVersionCreateRequest(BaseModel):
    stage: str = "draft"
    changelog: str = ""
    test_report: dict | None = None


class AgentVersionPromoteRequest(BaseModel):
    stage: str = "staging"
    changelog: str = ""
    test_report: dict | None = None


# ─── Auth Endpoints ──────────────────────────────────────────────

@app.post("/auth/register")
async def register(body: RegisterRequest):
    if AUTH_PROVIDER == "keycloak":
        raise HTTPException(status_code=405, detail="Self registration is disabled in Keycloak mode")

    existing = await asyncio.to_thread(database.get_user_by_email, body.email)
    if existing:
        raise HTTPException(status_code=409, detail="Email already registered")

    role = ROLE_CLIENT
    user_id = str(uuid.uuid4())[:12]
    hashed = await asyncio.to_thread(hash_password, body.password)
    await asyncio.to_thread(database.create_user, user_id, body.email, hashed, body.name, role)
    await asyncio.to_thread(
        database.upsert_org_user_from_auth,
        user_id,
        body.email,
        body.name,
        role,
        "local",
    )

    token = create_jwt_token(user_id, body.email, body.name, role)
    return {
        "token": token,
        "user": {"id": user_id, "email": body.email, "name": body.name, "role": role},
        "provider": AUTH_PROVIDER,
    }


@app.post("/auth/login")
async def login(body: LoginRequest):
    if AUTH_PROVIDER == "keycloak":
        try:
            tokens = await KEYCLOAK.password_login(body.email, body.password)
        except PermissionError:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Keycloak login failed: {exc}")

        access_token = tokens.get("access_token")
        if not access_token:
            raise HTTPException(status_code=502, detail="Keycloak did not return access token")
        try:
            payload = await asyncio.to_thread(KEYCLOAK.decode_access_token, access_token)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Invalid Keycloak token: {exc}")
        user = build_user_from_keycloak_payload(payload)
        if user.get("id"):
            await asyncio.to_thread(
                database.upsert_org_user_from_auth,
                user["id"],
                user.get("email"),
                user.get("name") or "User",
                user.get("role") or ROLE_CLIENT,
                "keycloak",
            )
        return {
            "token": access_token,
            "refresh_token": tokens.get("refresh_token"),
            "expires_in": tokens.get("expires_in"),
            "provider": AUTH_PROVIDER,
            "user": {
                "id": user.get("id"),
                "email": user.get("email"),
                "name": user.get("name"),
                "role": user.get("role"),
                "roles": user.get("roles", []),
            },
        }

    user = await asyncio.to_thread(database.get_user_by_email, body.email)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    valid = await asyncio.to_thread(verify_password, body.password, user["password_hash"])
    if not valid:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    role = user.get("role", "analyst")
    token = create_jwt_token(user["id"], user["email"], user["name"], role)
    return {
        "token": token,
        "user": {"id": user["id"], "email": user["email"], "name": user["name"], "role": role},
        "provider": AUTH_PROVIDER,
    }


@app.get("/auth/config")
async def auth_config():
    return {
        "provider": AUTH_PROVIDER,
        "self_register_enabled": AUTH_PROVIDER == "local",
        "roles": MANAGED_ROLES,
    }


@app.get("/auth/me")
async def auth_me(request: Request):
    user = await require_auth(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return {"user": user}


@app.post("/auth/impersonate")
async def auth_impersonate(body: ImpersonateRequest, request: Request):
    actor = await require_manager(request)
    target = await asyncio.to_thread(database.get_org_user, body.user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Target user not found")
    target_with_id = {**target, "id": body.user_id}
    descendants = set(await asyncio.to_thread(database.get_org_descendant_ids, actor.get("id")))
    if not can_manage_user(actor, target_with_id, descendants_cache=descendants):
        raise HTTPException(status_code=403, detail="Not allowed to impersonate this user")
    if normalize_role(target.get("role")) != ROLE_CLIENT:
        raise HTTPException(status_code=400, detail="Only client users can be impersonated")
    token = create_jwt_token(
        body.user_id,
        target.get("email") or "",
        target.get("name") or "Client",
        normalize_role(target.get("role")),
        extra={
            "token_type": "impersonation",
            "impersonated_by": actor.get("id"),
            "auth_provider": actor.get("auth_provider", AUTH_PROVIDER),
        },
    )
    return {
        "token": token,
        "provider": "app",
        "user": {
            "id": body.user_id,
            "email": target.get("email"),
            "name": target.get("name"),
            "role": normalize_role(target.get("role")),
            "impersonated_by": actor.get("id"),
        },
    }


@app.get("/api/rbac/roles")
async def rbac_roles(request: Request):
    actor = await require_auth(request)
    role = normalize_role(actor.get("role"))
    return {
        "role": role,
        "creatable_roles": sorted(ALLOWED_CHILD_ROLES.get(role, set())),
        "all_roles": MANAGED_ROLES,
    }


@app.get("/api/rbac/users")
async def rbac_list_users(request: Request, role: str | None = None):
    actor = await require_auth(request)
    actor_role = normalize_role(actor.get("role"))

    all_users = await asyncio.to_thread(database.list_org_users)
    by_id = {u.get("id"): u for u in all_users}

    if actor_role == ROLE_SUPERADMIN:
        visible = all_users
    elif actor_role == ROLE_ADMIN:
        descendants = set(await asyncio.to_thread(database.get_org_descendant_ids, actor.get("id")))
        visible = [
            u for u in all_users
            if u.get("id") in descendants and normalize_role(u.get("role")) in (ROLE_CHANNEL_PARTNER, ROLE_CLIENT)
        ]
    elif actor_role == ROLE_CHANNEL_PARTNER:
        descendants = set(await asyncio.to_thread(database.get_org_descendant_ids, actor.get("id")))
        visible = [u for u in all_users if u.get("id") == actor.get("id") or u.get("id") in descendants]
        visible = [u for u in visible if normalize_role(u.get("role")) in (ROLE_CHANNEL_PARTNER, ROLE_CLIENT)]
    else:
        me = by_id.get(actor.get("id"))
        visible = [me] if me else []

    filtered = visible
    if role:
        r = normalize_role(role)
        filtered = [u for u in visible if normalize_role(u.get("role")) == r]

    return {
        "users": filtered,
        "count": len(filtered),
    }


@app.post("/api/rbac/users")
async def rbac_create_user(body: RBACUserCreateRequest, request: Request):
    if AUTH_PROVIDER != "keycloak":
        raise HTTPException(status_code=400, detail="RBAC user provisioning requires Keycloak mode")

    actor = await require_manager(request)
    actor_role = normalize_role(actor.get("role"))
    target_role = normalize_role(body.role)
    if target_role not in MANAGED_ROLES:
        raise HTTPException(status_code=400, detail="Unsupported role")
    if not can_create_role(actor_role, target_role):
        raise HTTPException(status_code=403, detail=f"{actor_role} cannot create {target_role}")

    existing = await asyncio.to_thread(database.get_org_user, actor.get("id"))
    if not existing:
        await asyncio.to_thread(
            database.upsert_org_user_from_auth,
            actor.get("id"),
            actor.get("email"),
            actor.get("name") or "User",
            actor_role,
            actor.get("auth_provider") or AUTH_PROVIDER,
        )

    parent_id = body.parent_id
    if actor_role == ROLE_CHANNEL_PARTNER and not parent_id:
        parent_id = actor.get("id")
    if actor_role == ROLE_ADMIN and target_role in (ROLE_CHANNEL_PARTNER, ROLE_CLIENT) and not parent_id:
        parent_id = actor.get("id")
    if target_role == ROLE_ADMIN:
        parent_id = actor.get("id")

    if parent_id:
        parent_user = await asyncio.to_thread(database.get_org_user, parent_id)
        if not parent_user:
            raise HTTPException(status_code=400, detail="parent_id does not exist")
        if actor_role in (ROLE_ADMIN, ROLE_CHANNEL_PARTNER):
            descendants = set(await asyncio.to_thread(database.get_org_descendant_ids, actor.get("id")))
            if parent_id != actor.get("id") and parent_id not in descendants:
                raise HTTPException(status_code=403, detail="Cannot assign parent outside your hierarchy")

    user_id = await KEYCLOAK.create_user(body.email, body.name, body.password, enabled=True)
    await KEYCLOAK.set_user_realm_role(user_id, target_role, MANAGED_ROLES)
    try:
        await asyncio.to_thread(
            database.create_org_user,
            user_id,
            body.email,
            body.name,
            target_role,
            parent_id,
            actor.get("id"),
            "keycloak",
        )
    except sqlite3.IntegrityError:
        await asyncio.to_thread(
            database.update_org_user,
            user_id,
            {
                "email": body.email,
                "name": body.name,
                "role": target_role,
                "parent_id": parent_id,
                "created_by": actor.get("id"),
                "auth_provider": "keycloak",
                "is_active": 1,
            },
        )
    created = await asyncio.to_thread(database.get_org_user, user_id)
    return {"user": created}


@app.put("/api/rbac/users/{user_id}")
async def rbac_update_user(user_id: str, body: RBACUserUpdateRequest, request: Request):
    if AUTH_PROVIDER != "keycloak":
        raise HTTPException(status_code=400, detail="RBAC user management requires Keycloak mode")

    actor = await require_manager(request)
    target = await asyncio.to_thread(database.get_org_user, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    descendants = set(await asyncio.to_thread(database.get_org_descendant_ids, actor.get("id")))
    target_with_id = {**target, "id": user_id}
    if not can_manage_user(actor, target_with_id, descendants_cache=descendants):
        raise HTTPException(status_code=403, detail="Not allowed to manage this user")

    patch: dict = {}
    if body.name is not None:
        patch["name"] = body.name.strip() or target.get("name")
    if body.parent_id is not None:
        if body.parent_id:
            parent = await asyncio.to_thread(database.get_org_user, body.parent_id)
            if not parent:
                raise HTTPException(status_code=400, detail="parent_id does not exist")
        if normalize_role(actor.get("role")) in (ROLE_ADMIN, ROLE_CHANNEL_PARTNER):
            if body.parent_id != actor.get("id") and body.parent_id not in descendants:
                raise HTTPException(status_code=403, detail="Cannot move user outside your hierarchy")
        patch["parent_id"] = body.parent_id
    if body.is_active is not None:
        patch["is_active"] = 1 if body.is_active else 0
        if not body.is_active:
            await KEYCLOAK.disable_user(user_id)

    if body.password:
        await KEYCLOAK.set_user_password(user_id, body.password, temporary=False)

    if body.role is not None:
        new_role = normalize_role(body.role)
        if not can_create_role(actor.get("role"), new_role):
            raise HTTPException(status_code=403, detail=f"{actor.get('role')} cannot assign {new_role}")
        patch["role"] = new_role
        await KEYCLOAK.set_user_realm_role(user_id, new_role, MANAGED_ROLES)

    if patch:
        await asyncio.to_thread(database.update_org_user, user_id, patch)
    updated = await asyncio.to_thread(database.get_org_user, user_id)
    return {"user": updated}


@app.delete("/api/rbac/users/{user_id}")
async def rbac_delete_user(user_id: str, request: Request):
    if AUTH_PROVIDER != "keycloak":
        raise HTTPException(status_code=400, detail="RBAC user management requires Keycloak mode")

    actor = await require_manager(request)
    target = await asyncio.to_thread(database.get_org_user, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    target_with_id = {**target, "id": user_id}
    descendants = set(await asyncio.to_thread(database.get_org_descendant_ids, actor.get("id")))
    if not can_manage_user(actor, target_with_id, descendants_cache=descendants):
        raise HTTPException(status_code=403, detail="Not allowed to delete this user")

    await KEYCLOAK.disable_user(user_id)
    await asyncio.to_thread(database.update_org_user, user_id, {"is_active": 0})
    return {"disabled": True, "user_id": user_id}


# ─── Agent CRUD ──────────────────────────────────────────────────
# FIX #3: All write endpoints now require authentication.
# Read endpoints (/agents GET, /agents/{id} GET) remain public so the widget
# and embed preview can load agent config without a token.

@app.post("/agents")
async def create_agent(config: AgentConfig, request: Request):
    actor = await require_user(request)
    agent_id = str(uuid.uuid4())[:8]
    data = config.model_dump()
    data["id"] = agent_id
    data["owner_user_id"] = actor.get("id")
    data["created_by"] = actor.get("id")
    database.save_agent(agent_id, data)
    await asyncio.to_thread(
        database.create_agent_version,
        agent_id,
        data,
        stage="draft",
        changelog="Initial draft",
        created_by=actor.get("id"),
    )
    return data


@app.get("/agents")
async def list_agents(request: Request):
    actor = await require_auth(request)
    agents = database.get_all_agents()
    return await filter_agents_for_actor(actor, agents)


@app.get("/agents/{agent_id}")
async def get_agent(agent_id: str, request: Request):
    actor = await require_auth(request)
    agent = database.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="Not authorized for this agent")
    return agent


@app.put("/agents/{agent_id}")
async def update_agent(agent_id: str, update: AgentUpdate, request: Request):
    actor = await require_user(request)
    role = actor.get("role", "")
    agent = database.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="Not authorized for this agent")

    patch = update.model_dump(exclude_none=True)
    if "owner_user_id" in patch:
        new_owner = patch["owner_user_id"]
        if role == ROLE_CLIENT:
            # Clients echo back owner_user_id from the agent object — silently ignore it
            # rather than blocking the save. Only block if they're trying to change it.
            if new_owner != agent.get("owner_user_id"):
                raise HTTPException(status_code=403, detail="Clients cannot reassign agent ownership")
            patch.pop("owner_user_id")
        else:
            scope = await get_visible_user_scope(actor)
            if scope is not None and new_owner not in scope:
                raise HTTPException(status_code=403, detail="owner_user_id is outside your scope")
    elif role == ROLE_CLIENT:
        # clients can update only content fields, not privileged ownership fields
        pass
    for key, val in patch.items():
        agent[key] = val
    database.save_agent(agent_id, agent)
    draft_version = await asyncio.to_thread(
        database.create_agent_version,
        agent_id,
        agent,
        stage="draft",
        changelog="Draft updated",
        created_by=actor.get("id"),
    )
    # The dashboard currently exposes "Save", not a separate "Publish" action.
    # Runtime calls use the production version, so promote saved dashboard
    # changes immediately to avoid confusing "saved but call still uses old
    # voice/prompt" behavior.
    promoted = await asyncio.to_thread(
        database.promote_agent_version,
        agent_id,
        draft_version["id"],
        "production",
        changelog="Dashboard save",
        promoted_by=actor.get("id"),
    )
    return promoted.get("data") or agent


@app.get("/agents/{agent_id}/versions")
async def list_agent_versions(agent_id: str, request: Request):
    actor = await require_user(request)
    agent = await asyncio.to_thread(database.get_agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="Not authorized for this agent")
    return await asyncio.to_thread(database.get_agent_versions, agent_id)


@app.post("/agents/{agent_id}/versions")
async def create_agent_version(agent_id: str, body: AgentVersionCreateRequest, request: Request):
    actor = await require_user(request)
    agent = await asyncio.to_thread(database.get_agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="Not authorized for this agent")
    try:
        return await asyncio.to_thread(
            database.create_agent_version,
            agent_id,
            agent,
            stage=body.stage,
            changelog=body.changelog,
            created_by=actor.get("id"),
            test_report=body.test_report,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/agents/{agent_id}/versions/{version_id}/promote")
async def promote_agent_version(agent_id: str, version_id: str, body: AgentVersionPromoteRequest, request: Request):
    actor = await require_user(request)
    agent = await asyncio.to_thread(database.get_agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="Not authorized for this agent")
    try:
        return await asyncio.to_thread(
            database.promote_agent_version,
            agent_id,
            version_id,
            body.stage,
            changelog=body.changelog,
            promoted_by=actor.get("id"),
            test_report=body.test_report,
        )
    except ValueError as exc:
        message = str(exc)
        status = 404 if "not found" in message.lower() else 400
        raise HTTPException(status_code=status, detail=message)


@app.delete("/agents/{agent_id}")
async def delete_agent(agent_id: str, request: Request):
    actor = await require_user(request)
    role = str(actor.get("role") or "").lower()
    if role not in ("admin", "superadmin", "channel_partner"):
        raise HTTPException(status_code=403, detail="You do not have permission to delete agents")
    raw = await asyncio.to_thread(database.get_agent, agent_id)
    if not raw:
        raise HTTPException(status_code=404, detail="Agent not found")
    agent = _normalize_legacy_agent_payload(raw)
    if not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="You do not have permission to delete this agent")
    deleted = database.delete_agent(agent_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"deleted": True}


@app.get("/api/elevenlabs/voices")
async def get_elevenlabs_voices(request: Request):
    """Fetch available voices from ElevenLabs API using the configured API key."""
    await require_auth(request)
    api_key = os.getenv("ELEVENLABS_API_KEY", "")
    if not api_key:
        raise HTTPException(status_code=400, detail="ELEVENLABS_API_KEY not configured in .env")
    try:
        import httpx as _httpx
        async with _httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                "https://api.elevenlabs.io/v2/voices?page_size=100&accent=indian",
                headers={"xi-api-key": api_key},
            )
            if resp.status_code != 200:
                raise HTTPException(status_code=resp.status_code, detail=f"ElevenLabs API error: {resp.text[:300]}")
            data = resp.json()
            voices = []
            for v in data.get("voices", []):
                voices.append({
                    "voice_id": v.get("voice_id", ""),
                    "name": v.get("name", ""),
                    "category": v.get("category", ""),
                    "description": v.get("description", "") or "",
                    "labels": v.get("labels", {}),
                    "preview_url": v.get("preview_url", "") or "",
                })
            voices.sort(key=lambda x: (x["category"] != "premade", x["name"].lower()))
            return {"voices": voices}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch ElevenLabs voices: {e}")


@app.post("/agents/{agent_id}/analytics/test-webhook")
async def test_agent_analytics_webhook(agent_id: str, request: Request):
    actor = await require_auth(request)
    agent = database.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="Not authorized for this agent")

    analytics = agent.get("analytics") or {}
    webhook_url = str(analytics.get("webhook_url") or "").strip()
    if not webhook_url:
        raise HTTPException(status_code=400, detail="analytics.webhook_url is not configured")

    payload = {
        "event": "analytics_test",
        "agent_id": agent.get("id", agent_id),
        "agent_name": agent.get("name", ""),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "config": {
            "summarization_enabled": bool(analytics.get("summarization_enabled")),
            "extraction_enabled": bool(analytics.get("extraction_enabled")),
            "extraction_fields": analytics.get("extraction_fields") or [],
        },
        "sample": {
            "summary": "Sample call summary from test payload.",
            "extracted_data": {
                "caller_name": "Sample Name",
                "caller_age": 33,
                "hearing_issue": "Mild hearing loss",
            },
        },
    }

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(webhook_url, json=payload)
            body_preview = (resp.text or "")[:500]
            return {
                "ok": True,
                "status_code": resp.status_code,
                "response_preview": body_preview,
            }
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Webhook test failed: {exc}")


# ─── Dashboard-compatible routes ─────────────────────────────────

@app.get("/all")
async def list_all_agents(request: Request):
    actor = await require_auth(request)
    agents = await filter_agents_for_actor(actor, database.get_all_agents())
    return {"agents": [{"agent_id": a.get("id", ""), **a} for a in agents]}


@app.post("/agent")
async def create_agent_compat(config: AgentConfig, request: Request):
    return await create_agent(config, request)


@app.get("/agent/{agent_id}")
async def get_agent_compat(agent_id: str, request: Request):
    return await get_agent(agent_id, request)


@app.put("/agent/{agent_id}")
async def update_agent_compat(agent_id: str, update: AgentUpdate, request: Request):
    return await update_agent(agent_id, update, request)


@app.delete("/agent/{agent_id}")
async def delete_agent_compat(agent_id: str, request: Request):
    return await delete_agent(agent_id, request)


# ─── Token ───────────────────────────────────────────────────────

class TokenRequest(BaseModel):
    agent_id: str | None = None


@app.post("/token")
async def generate_token(body: TokenRequest = TokenRequest()):
    room_name = f"room-{uuid.uuid4().hex[:8]}"
    identity = f"user-{uuid.uuid4().hex[:8]}"

    # Always embed agent_id in metadata if provided — even if the DB lookup
    # fails here, the worker will retry the lookup itself using the agent_id.
    # Previously metadata was only set when database.get_agent() succeeded,
    # so any DB timing issue silently dropped the agent_id and the worker
    # started with no config ("unknown agent" behaviour).
    metadata: dict = {}
    if body.agent_id:
        metadata["agent_id"] = body.agent_id
        # Validate the agent exists so the caller knows early if the ID is wrong.
        agent = database.get_agent(body.agent_id)
        if not agent:
            logging.getLogger(__name__).warning(f"[Token] agent_id={body.agent_id!r} not found in DB — token issued anyway")  # noqa

    token = (
        AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
        .with_identity(identity)
        .with_grants(VideoGrants(room_join=True, room=room_name))
        .with_metadata(json.dumps(metadata) if metadata else "")
        .to_jwt()
    )

    livekit_public_url = os.getenv("LIVEKIT_URL_PUBLIC", LIVEKIT_URL)
    return {"token": token, "url": livekit_public_url, "room": room_name}


# ─── Recordings ──────────────────────────────────────────────────

RECORDINGS_DIR = "/tmp/recordings"

# FIX #4: Allowed audio extensions — used both for upload validation and serving.
_ALLOWED_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".webm", ".mpeg", ".mpga"}
_AUDIO_MEDIA_TYPES = {
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".ogg": "audio/ogg", ".webm": "audio/webm",
    ".mpeg": "audio/mpeg", ".mpga": "audio/mpeg",
}


@app.get("/recordings/room/{room_name}")
async def get_recording(room_name: str):
    safe_name = os.path.basename(room_name)
    if not safe_name.endswith(".wav"):
        safe_name += ".wav"
    file_path = os.path.join(RECORDINGS_DIR, safe_name)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Recording not found")
    return FileResponse(file_path, media_type="audio/wav", filename=safe_name)


@app.get("/recording-proxy")
async def recording_proxy(url: str):
    """Proxy an external recording URL to avoid CORS/expiry issues.

    FIX #5: Only proxies to pre-approved hostnames listed in
    RECORDING_PROXY_ALLOWED_HOSTS env var, preventing SSRF attacks.
    """
    if not url.startswith("https://"):
        raise HTTPException(status_code=400, detail="Invalid URL — must start with https://")

    # Extract hostname for allowlist check
    from urllib.parse import urlparse
    parsed = urlparse(url)
    hostname = parsed.hostname or ""

    if _PROXY_ALLOWED_HOSTS and hostname not in _PROXY_ALLOWED_HOSTS:
        raise HTTPException(
            status_code=403,
            detail=f"Hostname '{hostname}' not in allowed proxy list. "
                   "Add it to RECORDING_PROXY_ALLOWED_HOSTS env var.",
        )

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(url)
            resp.raise_for_status()
    except Exception as e:
        logging.error(f"[Recording Proxy] Failed to fetch {url}: {e}")
        raise HTTPException(status_code=502, detail="Failed to fetch recording")
    from fastapi.responses import Response
    content_type = resp.headers.get("content-type", "audio/mpeg")
    return Response(content=resp.content, media_type=content_type)


# ─── Call History ────────────────────────────────────────────────
# FIX #16: Call history endpoints now require authentication — transcripts
# contain sensitive PII and should not be publicly accessible.

@app.get("/calls")
async def get_all_calls(request: Request, limit: int = 50):
    actor = await require_user(request)
    role = normalize_role(actor.get("role", ""))
    if role in (ROLE_SUPERADMIN, ROLE_ADMIN):
        return database.get_all_calls(limit)
    # Filter: only return calls whose agent is accessible to this user
    all_agents = await asyncio.to_thread(database.get_all_agents)
    accessible_ids = {a["id"] for a in all_agents if await can_access_agent(actor, a)}
    return [c for c in database.get_all_calls(limit) if c.get("agent_id") in accessible_ids]


@app.get("/agents/{agent_id}/calls")
async def get_agent_calls(agent_id: str, request: Request, limit: int = 20):
    actor = await require_user(request)
    agent = database.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="Not authorized for this agent")
    return database.get_calls_for_agent(agent_id, limit)


@app.get("/calls/{call_id}")
async def get_call(call_id: str, request: Request):
    actor = await require_user(request)
    call = database.get_call(call_id)
    if not call:
        raise HTTPException(status_code=404, detail="Call not found")
    agent = await asyncio.to_thread(database.get_agent, call.get("agent_id", ""))
    if agent and not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="Not authorized for this call")
    return call


@app.post("/calls/{call_id}/analyze")
async def analyze_call(call_id: str, request: Request):
    """Run or re-run AI analysis on a call."""
    actor = await require_user(request)
    call = database.get_call(call_id)
    if not call:
        raise HTTPException(status_code=404, detail="Call not found")
    agent = await asyncio.to_thread(database.get_agent, call.get("agent_id", ""))
    if agent and not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="Not authorized for this call")

    transcript = call.get("transcript", [])
    if not transcript:
        raise HTTPException(status_code=400, detail="No transcript available for analysis")

    transcript_text = "\n".join(
        f"{entry.get('role', 'unknown')}: {entry.get('text', '')}" for entry in transcript
    )

    openai_api_key = os.getenv("OPENAI_API_KEY", "")
    if not openai_api_key:
        raise HTTPException(status_code=500, detail="OPENAI_API_KEY not configured")

    analysis_prompt = """Analyze this voice call transcript and return a JSON object with the following structure. Be thorough and specific.

{
  "call_score": <int 0-100, overall quality score>,
  "talk_ratio": <int 0-100, percentage of time the user/prospect spoke vs the agent>,
  "outcome": "<string: e.g. 'Resolved', 'Converted', 'Escalated', 'Dropped', 'Follow-up needed'>",
  "sentiment_trajectory": [
    {"time_pct": 0, "sentiment": <int 20-100>, "label": "<optional moment label>"},
    ...at least 8-12 data points spread across the call...
  ],
  "conversation_phases": [
    {"phase": "Opening", "start_pct": 0, "end_pct": <int>, "time_seconds": <int>},
    ...include phases that apply: Opening, Rapport, Discovery, Pitch, Objection, Resolution, Closing...
  ],
  "key_moments": [
    {"time_pct": <int 0-100>, "title": "<short title>", "description": "<1-2 sentence description>", "type": "positive|negative|neutral"},
    ...3-8 key moments...
  ],
  "keywords": [
    {"phrase": "<keyword or phrase>", "count": <int>, "impact": "HIGH|MEDIUM|NEUTRAL"},
    ...5-10 keywords...
  ],
  "missing_keywords": "<optional suggestion of phrases that could improve the conversation>",
  "summary": "<2-3 sentence summary of the call>",
  "strengths": ["<strength 1>", "<strength 2>", ...],
  "improvements": ["<area for improvement 1>", ...]
}

Return ONLY valid JSON. No markdown, no explanation."""

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {openai_api_key}", "Content-Type": "application/json"},
                json={
                    "model": "gpt-4.1-mini",
                    "messages": [
                        {"role": "system", "content": analysis_prompt},
                        {"role": "user", "content": f"Agent name: {call.get('agent_name', 'Agent')}\nCall duration: {call.get('duration_seconds', 0)} seconds\n\nTranscript:\n\n{transcript_text}"},
                    ],
                    "max_tokens": 2000, "temperature": 0.2,
                },
            )
            data = resp.json()
            raw = data.get("choices", [{}])[0].get("message", {}).get("content", "")
            analysis = _parse_json_response(raw)

        call["analysis"] = analysis
        if not call.get("summary"):
            call["summary"] = analysis.get("summary")
        database.save_call_update(call_id, call)
        return {"status": "ok", "analysis": analysis}
    except json.JSONDecodeError:
        raise HTTPException(status_code=500, detail="Failed to parse analysis from OpenAI")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Analysis failed: {str(e)}")


def _parse_json_response(raw: str) -> dict:
    """Parse a JSON response that may be wrapped in markdown code fences."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        cleaned = raw.strip()
        # Strip ```json ... ``` or ``` ... ```
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        return json.loads(cleaned.strip())


# ─── Recording Analysis Endpoints ────────────────────────────────

UPLOADS_DIR = os.path.join(os.path.dirname(database.DB_PATH), "uploads")
os.makedirs(UPLOADS_DIR, exist_ok=True)


@app.post("/recordings/upload")
async def upload_recording(request: Request):
    user = await require_user(request)

    form = await request.form()
    file = form.get("file")
    if not file:
        raise HTTPException(status_code=400, detail="No file provided")

    filename = file.filename or "recording"
    ext = os.path.splitext(filename)[1].lower()
    # FIX #4: Validate extension before writing to disk
    if ext not in _ALLOWED_AUDIO_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported audio format '{ext}'. Use: {', '.join(_ALLOWED_AUDIO_EXTENSIONS)}",
        )

    record_id = str(uuid.uuid4())[:12]
    safe_filename = f"{record_id}{ext}"  # UUID prefix — no user-controlled path components
    file_path = os.path.join(UPLOADS_DIR, safe_filename)

    contents = await file.read()
    with open(file_path, "wb") as f:
        f.write(contents)

    record = {
        "id": record_id,
        "user_id": user["id"],
        "filename": filename,
        "file_path": file_path,
        "status": "pending",
        "analysis": None,
    }
    await asyncio.to_thread(database.save_recording_analysis, record)
    return {"id": record_id, "filename": filename, "status": "pending"}


@app.post("/recordings/{record_id}/analyze")
async def analyze_recording(record_id: str, request: Request):
    user = await require_user(request)

    record = await asyncio.to_thread(database.get_recording_analysis, record_id)
    if not record:
        raise HTTPException(status_code=404, detail="Recording not found")
    if record["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized")

    await asyncio.to_thread(database.update_recording_analysis, record_id, {"status": "processing"})

    file_path = record["file_path"]
    if not os.path.exists(file_path):
        await asyncio.to_thread(database.update_recording_analysis, record_id, {"status": "failed"})
        raise HTTPException(status_code=404, detail="Audio file not found on disk")

    transcript_text = ""
    duration = None
    deepgram_key = os.getenv("DEEPGRAM_API_KEY", "")
    openai_key = os.getenv("OPENAI_API_KEY", "")

    try:
        if deepgram_key:
            with open(file_path, "rb") as f:
                audio_data = f.read()
            ext = os.path.splitext(file_path)[1].lower().lstrip(".")
            content_type = _AUDIO_MEDIA_TYPES.get(f".{ext}", "audio/mpeg")
            async with httpx.AsyncClient(timeout=120) as client:
                resp = await client.post(
                    "https://api.deepgram.com/v1/listen?model=nova-2&smart_format=true&diarize=true&utterances=true",
                    headers={"Authorization": f"Token {deepgram_key}", "Content-Type": content_type},
                    content=audio_data,
                )
                resp.raise_for_status()
                dg_result = resp.json()
            utterances = dg_result.get("results", {}).get("utterances", [])
            if utterances:
                transcript_text = "\n".join(
                    f"Speaker {u.get('speaker', '?')}: {u.get('transcript', '')}" for u in utterances
                )
            else:
                channels = dg_result.get("results", {}).get("channels", [])
                if channels:
                    alternatives = channels[0].get("alternatives", [])
                    if alternatives:
                        transcript_text = alternatives[0].get("transcript", "")
            duration = dg_result.get("metadata", {}).get("duration")
        elif openai_key:
            with open(file_path, "rb") as f:
                audio_data = f.read()
            async with httpx.AsyncClient(timeout=120) as client:
                resp = await client.post(
                    "https://api.openai.com/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {openai_key}"},
                    files={"file": (os.path.basename(file_path), audio_data)},
                    data={"model": "whisper-1", "response_format": "verbose_json"},
                )
                resp.raise_for_status()
                whisper_result = resp.json()
            transcript_text = whisper_result.get("text", "")
            duration = whisper_result.get("duration")
        else:
            await asyncio.to_thread(database.update_recording_analysis, record_id, {"status": "failed"})
            raise HTTPException(status_code=500, detail="No transcription API key configured (DEEPGRAM_API_KEY or OPENAI_API_KEY)")

        if not transcript_text.strip():
            await asyncio.to_thread(database.update_recording_analysis, record_id, {
                "status": "failed", "transcript": "(empty transcript)"
            })
            raise HTTPException(status_code=400, detail="Transcription returned empty result")

        await asyncio.to_thread(database.update_recording_analysis, record_id, {
            "transcript": transcript_text, "duration_seconds": duration,
        })

    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"[Recording] Transcription failed for {record_id}: {e}")
        await asyncio.to_thread(database.update_recording_analysis, record_id, {"status": "failed"})
        raise HTTPException(status_code=500, detail=f"Transcription failed: {str(e)}")

    if not openai_key:
        await asyncio.to_thread(database.update_recording_analysis, record_id, {"status": "failed"})
        raise HTTPException(status_code=500, detail="OPENAI_API_KEY not configured for analysis")

    analysis_prompt = """Analyze this voice call transcript and return a JSON object with the following structure. Be thorough and specific.

{
  "call_score": <int 0-100, overall quality score>,
  "talk_ratio": <int 0-100, percentage of time the user/prospect spoke vs the agent>,
  "outcome": "<string: e.g. 'Resolved', 'Converted', 'Escalated', 'Dropped', 'Follow-up needed'>",
  "sentiment_trajectory": [
    {"time_pct": 0, "sentiment": <int 20-100>, "label": "<optional moment label>"},
    ...at least 8-12 data points spread across the call...
  ],
  "conversation_phases": [
    {"phase": "Opening", "start_pct": 0, "end_pct": <int>, "time_seconds": <int>},
    ...include phases that apply: Opening, Rapport, Discovery, Pitch, Objection, Resolution, Closing...
  ],
  "key_moments": [
    {"time_pct": <int 0-100>, "title": "<short title>", "description": "<1-2 sentence description>", "type": "positive|negative|neutral"},
    ...3-8 key moments...
  ],
  "keywords": [
    {"phrase": "<keyword or phrase>", "count": <int>, "impact": "HIGH|MEDIUM|NEUTRAL"},
    ...5-10 keywords...
  ],
  "missing_keywords": "<optional suggestion of phrases that could improve the conversation>",
  "summary": "<2-3 sentence summary of the call>",
  "strengths": ["<strength 1>", "<strength 2>", ...],
  "improvements": ["<area for improvement 1>", ...]
}

Return ONLY valid JSON. No markdown, no explanation."""

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
                json={
                    "model": "gpt-4.1-mini",
                    "messages": [
                        {"role": "system", "content": analysis_prompt},
                        {"role": "user", "content": f"Recording: {record['filename']}\nDuration: {duration or 'unknown'} seconds\n\nTranscript:\n\n{transcript_text}"},
                    ],
                    "max_tokens": 2000, "temperature": 0.2,
                },
            )
            data = resp.json()
            raw = data.get("choices", [{}])[0].get("message", {}).get("content", "")
            analysis = _parse_json_response(raw)

        await asyncio.to_thread(database.update_recording_analysis, record_id, {
            "analysis": analysis, "status": "done",
        })
        return {"status": "ok", "analysis": analysis}

    except json.JSONDecodeError:
        await asyncio.to_thread(database.update_recording_analysis, record_id, {"status": "failed"})
        raise HTTPException(status_code=500, detail="Failed to parse analysis from OpenAI")
    except Exception as e:
        await asyncio.to_thread(database.update_recording_analysis, record_id, {"status": "failed"})
        raise HTTPException(status_code=500, detail=f"Analysis failed: {str(e)}")


@app.get("/recordings/history")
async def recording_history(request: Request):
    user = await require_user(request)
    records = await asyncio.to_thread(database.get_recording_analyses, user["id"])
    return records


@app.get("/recordings/detail/{record_id}")
async def recording_detail(record_id: str, request: Request):
    user = await require_user(request)
    record = await asyncio.to_thread(database.get_recording_analysis, record_id)
    if not record:
        raise HTTPException(status_code=404, detail="Recording not found")
    if record["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    return record


@app.get("/uploads/{filename}")
async def serve_upload(filename: str, request: Request):
    await require_user(request)
    safe_name = os.path.basename(filename)
    # FIX #4: Validate extension before serving — no arbitrary files can be served
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in _ALLOWED_AUDIO_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Invalid file type")
    file_path = os.path.join(UPLOADS_DIR, safe_name)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(
        file_path,
        media_type=_AUDIO_MEDIA_TYPES.get(ext, "application/octet-stream"),
        filename=safe_name,
    )


# ─── Chat Bridge Auth ────────────────────────────────────────────

CHAT_BRIDGE_SECRET = os.getenv("CHAT_BRIDGE_SECRET", "")


class BridgeTokenRequest(BaseModel):
    secret: str


@app.post("/api/chat-bridge/token")
async def chat_bridge_token(body: BridgeTokenRequest):
    """Issue a JWT for the Node.js chat bridge service to authenticate with this backend."""
    if not CHAT_BRIDGE_SECRET:
        raise HTTPException(status_code=500, detail="CHAT_BRIDGE_SECRET not configured")
    if body.secret != CHAT_BRIDGE_SECRET:
        raise HTTPException(status_code=401, detail="Invalid bridge secret")
    token = create_jwt_token("bridge", "bridge@internal", "Chat Bridge", "bridge")
    return {"token": token}


# ─── Customer & Conversation Endpoints ───────────────────────────

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
CAMPAIGN_VAR_RE = re.compile(r"\(([_a-zA-Z][_a-zA-Z0-9]*)\)|\{([_a-zA-Z][_a-zA-Z0-9]*)\}")
campaign_worker_task: asyncio.Task | None = None
flow_run_tasks: dict[str, asyncio.Task] = {}


def _extract_dynamic_vars(text: str) -> set[str]:
    if not text:
        return set()
    found: set[str] = set()
    for m in CAMPAIGN_VAR_RE.finditer(text):
        found.add((m.group(1) or m.group(2) or "").strip())
    return {v for v in found if v}


def _apply_dynamic_vars(text: str, variables: dict) -> str:
    if not text or not variables:
        return text
    out = text
    for key, value in variables.items():
        sval = str(value)
        out = out.replace(f"({key})", sval)
        out = out.replace(f"{{{key}}}", sval)
    return out


def _agent_display_name(agent: dict) -> str:
    return str(
        agent.get("name")
        or agent.get("agent_name")
        or agent.get("id")
        or "Agent"
    ).strip() or "Agent"


def _contains_stop_keyword(text: str, keywords: list[str]) -> bool:
    import re
    lowered = str(text or "").lower()
    for kw in keywords:
        token = str(kw or "").strip().lower()
        if token and re.search(r'\b' + re.escape(token) + r'\b', lowered):
            return True
    return False


def _openai_safe_voice(voice_hint: str | None) -> str:
    voice = str(voice_hint or "").strip().lower()
    allowed = {"alloy", "echo", "fable", "onyx", "nova", "shimmer", "ash", "ballad", "coral", "sage", "verse"}
    return voice if voice in allowed else "alloy"


def _resolve_elevenlabs_voice_id(voice_hint: str | None) -> str:
    """Return a valid ElevenLabs voice ID.
    ElevenLabs voice IDs are alphanumeric strings (~20 chars, no spaces).
    If voice_hint looks like a display name (contains spaces or non-alphanumeric chars),
    fall back to the ELEVENLABS_VOICE_ID env var.
    """
    v = str(voice_hint or "").strip()
    if v and " " not in v and v.replace("_", "").replace("-", "").isalnum():
        return v
    return os.getenv("ELEVENLABS_VOICE_ID", "").strip()


def _trim_ai_test_tts_text(text: str) -> str:
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return ""
    words = cleaned.split(" ")
    if len(words) > 48:
        cleaned = " ".join(words[:48])
    return cleaned[:420]


def _pcm16_to_mono_samples(raw_bytes: bytes, num_channels: int):
    import array

    samples = array.array("h")
    samples.frombytes(raw_bytes or b"")
    if num_channels <= 1:
        return samples
    mono = array.array("h")
    step = max(1, int(num_channels))
    total = len(samples)
    for idx in range(0, total, step):
        frame = samples[idx:idx + step]
        if not frame:
            continue
        mono.append(int(sum(frame) / len(frame)))
    return mono


def _pcm16_trim_silence_mono(
    pcm_bytes: bytes,
    sample_rate: int,
    threshold_rms: int = 220,
    window_ms: int = 10,
    keep_edge_ms: int = 30,
):
    import array
    import math

    samples = array.array("h")
    samples.frombytes(pcm_bytes or b"")
    if not samples:
        return pcm_bytes

    win = max(1, int(sample_rate * max(1, window_ms) / 1000))
    keep = max(0, int(sample_rate * max(0, keep_edge_ms) / 1000))

    def _window_rms(start: int, end: int) -> float:
        chunk = samples[start:end]
        if not chunk:
            return 0.0
        total = 0.0
        for value in chunk:
            total += float(value) * float(value)
        return math.sqrt(total / len(chunk))

    first_voice = None
    for idx in range(0, len(samples), win):
        if _window_rms(idx, min(len(samples), idx + win)) >= threshold_rms:
            first_voice = idx
            break
    if first_voice is None:
        return pcm_bytes

    last_voice = len(samples)
    for idx in range(len(samples), 0, -win):
        start = max(0, idx - win)
        if _window_rms(start, idx) >= threshold_rms:
            last_voice = idx
            break

    start_idx = max(0, first_voice - keep)
    end_idx = min(len(samples), last_voice + keep)
    if end_idx <= start_idx:
        return pcm_bytes
    return samples[start_idx:end_idx].tobytes()


def _samples_rms(samples):
    import math

    if not samples:
        return 0.0
    total = 0.0
    for value in samples:
        total += float(value) * float(value)
    return math.sqrt(total / len(samples))


def _scale_samples(samples, gain: float):
    import array

    if abs(gain - 1.0) < 1e-6:
        return samples
    out = array.array("h")
    for value in samples:
        scaled = int(round(value * gain))
        if scaled > 32767:
            scaled = 32767
        elif scaled < -32768:
            scaled = -32768
        out.append(scaled)
    return out


def _balance_stereo_channels(left_samples, right_samples):
    left_rms = _samples_rms(left_samples)
    right_rms = _samples_rms(right_samples)
    if left_rms < 1 or right_rms < 1:
        return left_samples, right_samples
    target = (left_rms + right_rms) / 2.0
    max_gain = 1.35
    min_gain = 0.75
    left_gain = max(min_gain, min(max_gain, target / left_rms))
    right_gain = max(min_gain, min(max_gain, target / right_rms))
    return _scale_samples(left_samples, left_gain), _scale_samples(right_samples, right_gain)


async def _synthesize_ai_test_turn_pcm(
    text: str,
    voice_hint: str | None,
    provider_hint: str | None = None,
):
    tts_text = _trim_ai_test_tts_text(text)
    if not tts_text:
        return b"", 24000, 1, "none"

    preferred = str(provider_hint or "").strip().lower()
    eleven_api_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    eleven_voice_id = os.getenv("ELEVENLABS_VOICE_ID", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()

    async def _try_elevenlabs():
        el_voice = _resolve_elevenlabs_voice_id(voice_hint) or eleven_voice_id
        if not el_voice:
            raise RuntimeError("No valid ElevenLabs voice ID available")
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{el_voice}?output_format=pcm_24000"
        payload = {
            "text": tts_text,
            "model_id": "eleven_multilingual_v2",
            "voice_settings": {"stability": 0.45, "similarity_boost": 0.75},
        }
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                url,
                headers={"xi-api-key": eleven_api_key, "Content-Type": "application/json"},
                json=payload,
            )
            if resp.status_code < 400 and resp.content:
                trimmed = _pcm16_trim_silence_mono(resp.content, 24000)
                return trimmed, 24000, 1, "elevenlabs"
            err = (resp.text or "")[:300]
            raise RuntimeError(f"ElevenLabs TTS failed ({resp.status_code}): {err}")

    async def _try_openai():
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                "https://api.openai.com/v1/audio/speech",
                headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
                json={
                    "model": "tts-1",
                    "voice": _openai_safe_voice(voice_hint),
                    "input": tts_text,
                    "response_format": "wav",
                },
            )
            if resp.status_code >= 400:
                err = (resp.text or "")[:300]
                raise RuntimeError(f"OpenAI TTS failed ({resp.status_code}): {err}")

        with wave.open(io.BytesIO(resp.content), "rb") as wf:
            num_channels = int(wf.getnchannels() or 1)
            sample_rate = int(wf.getframerate() or 24000)
            if int(wf.getsampwidth() or 0) != 2:
                raise RuntimeError("OpenAI TTS returned unsupported sample width")
            pcm_bytes = wf.readframes(wf.getnframes())
        mono = _pcm16_to_mono_samples(pcm_bytes, num_channels)
        trimmed = _pcm16_trim_silence_mono(mono.tobytes(), sample_rate)
        return trimmed, sample_rate, 1, "openai"

    if preferred == "openai":
        if openai_key:
            return await _try_openai()
        if eleven_api_key and eleven_voice_id:
            return await _try_elevenlabs()
        raise RuntimeError("No TTS provider configured for live call audio")

    if preferred == "elevenlabs":
        if eleven_api_key and eleven_voice_id:
            return await _try_elevenlabs()
        if openai_key:
            return await _try_openai()
        raise RuntimeError("No TTS provider configured for live call audio")

    if eleven_api_key and eleven_voice_id:
        return await _try_elevenlabs()
    if openai_key:
        return await _try_openai()

    raise RuntimeError("No TTS provider configured for live call audio")


async def _stream_caller_tts_to_livekit(
    source: rtc.AudioSource,
    text: str,
    voice_hint: str | None,
    provider_hint: str | None = None,
    deadline_monotonic: float | None = None,
) -> str:
    """Stream TTS audio directly to LiveKit as PCM chunks arrive.

    Instead of synthesising the full audio first and then publishing,
    this pushes each chunk to the LiveKit AudioSource the moment it is
    received from the TTS provider.  The agent's VAD sees the caller
    start speaking ~500 ms earlier compared to the batch approach.

    Returns the provider name that was used ('elevenlabs', 'openai', 'none').
    """
    tts_text = _trim_ai_test_tts_text(text)
    if not tts_text:
        return "none"

    preferred  = str(provider_hint or "").strip().lower()
    eleven_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    eleven_vid = os.getenv("ELEVENLABS_VOICE_ID", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()

    SR   = 24000          # PCM sample rate for both providers
    FMS  = 20             # frame duration ms
    SPC  = SR * FMS // 1000  # samples per channel = 480
    BPF  = SPC * 2            # bytes per frame     = 960

    async def _push_chunks(aiter):
        buf = bytearray()
        async for chunk in aiter:
            if deadline_monotonic and time.monotonic() >= deadline_monotonic:
                return
            buf.extend(chunk)
            while len(buf) >= BPF:
                frame_data = bytes(buf[:BPF])
                buf = buf[BPF:]
                await source.capture_frame(
                    rtc.AudioFrame(data=frame_data, sample_rate=SR, num_channels=1, samples_per_channel=SPC)
                )
                await asyncio.sleep(FMS / 1000)
        if buf:
            padded = buf + b"\x00" * (BPF - len(buf))
            await source.capture_frame(
                rtc.AudioFrame(data=padded, sample_rate=SR, num_channels=1, samples_per_channel=SPC)
            )

    async def _try_elevenlabs():
        voice = _resolve_elevenlabs_voice_id(voice_hint) or eleven_vid
        if not voice:
            raise RuntimeError("No valid ElevenLabs voice ID for caller TTS")
        url = (
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/stream"
            f"?output_format=pcm_24000"
        )
        async with httpx.AsyncClient(timeout=60) as c:
            async with c.stream(
                "POST", url,
                headers={"xi-api-key": eleven_key, "Content-Type": "application/json"},
                json={"text": tts_text, "model_id": "eleven_turbo_v2_5",
                      "voice_settings": {"stability": 0.45, "similarity_boost": 0.75}},
            ) as resp:
                if resp.status_code >= 400:
                    raise RuntimeError(f"ElevenLabs stream TTS {resp.status_code}")
                await _push_chunks(resp.aiter_bytes(4096))
        return "elevenlabs"

    async def _try_openai():
        import openai as _oai
        client = _oai.AsyncOpenAI(api_key=openai_key)
        async with client.audio.speech.with_streaming_response.create(
            model="tts-1",
            voice=_openai_safe_voice(voice_hint),
            input=tts_text,
            response_format="pcm",   # raw s16le 24000 Hz mono
        ) as resp:
            await _push_chunks(resp.iter_bytes(4096))
        return "openai"

    bakbak_key = os.getenv("BAKBAK_API_KEY", "").strip()

    async def _try_bakbak():
        """Call BakBak HTTP API and push raw PCM chunks to LiveKit."""
        import aiohttp as _aio
        import numpy as _np

        # Resolve voice: key name or UUID
        from bakbak_tts import SUPPORTED_VOICES, VOICE_ID_MAP
        hint = str(voice_hint or "").strip()
        if hint in SUPPORTED_VOICES:
            voice_obj = SUPPORTED_VOICES[hint]
        elif hint in VOICE_ID_MAP:
            voice_obj = VOICE_ID_MAP[hint]
        else:
            voice_obj = SUPPORTED_VOICES["ananya"]

        payload = {
            "text": tts_text,
            "voice_id": voice_obj.voice_id,
            "model": "standard",
            "language": voice_obj.language,
            "codec": "pcm",
            "sample_rate": SR,
            "speed": 1.0,
        }
        headers = {"Content-Type": "application/json", "X-API-Key": bakbak_key}

        async with _aio.ClientSession() as sess:
            async with sess.post(
                "https://hub.getraya.app/v1/text-to-speech",
                json=payload,
                headers=headers,
                timeout=_aio.ClientTimeout(total=30),
            ) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"BakBak TTS error {resp.status}: {await resp.text()}")
                audio = await resp.read()

        if not audio:
            return "bakbak"
        if len(audio) % 2 != 0:
            audio = audio[:-1]

        async def _iter_pcm():
            for i in range(0, len(audio), BPF):
                yield audio[i : i + BPF]

        await _push_chunks(_iter_pcm())
        return "bakbak"

    for attempt in (
        ("bakbak",     _try_bakbak,     preferred == "bakbak" and bakbak_key),
        ("elevenlabs", _try_elevenlabs, preferred == "elevenlabs" and eleven_key and eleven_vid),
        ("openai",     _try_openai,     preferred in ("openai", "") and openai_key),
        ("bakbak",     _try_bakbak,     bakbak_key),
        ("elevenlabs", _try_elevenlabs, eleven_key and eleven_vid),
        ("openai",     _try_openai,     openai_key),
    ):
        label, fn, condition = attempt
        if not condition:
            continue
        try:
            return await fn()
        except Exception as e:
            logging.warning(f"[LiveTest] Streaming TTS {label} failed: {e}")

    return "none"


async def _capture_agent_utterance_streaming(
    capture: "_RemoteAudioTurnCapture",
    timeout_seconds: float,
    not_before: float | None = None,
    language: str = "en",
) -> dict:
    """Transcribe agent audio in real-time using Deepgram WebSocket.

    Feeds LiveKit audio frames directly into a Deepgram streaming session.
    Returns as soon as Deepgram fires speech_final (or UtteranceEnd),
    eliminating the 2.5-second silence wait used by the batch approach.

    Falls back to batch Whisper when DEEPGRAM_API_KEY is absent.

    Return shape: {ok, text, speech_start_delay_seconds}
    """
    import audioop
    import json as _json

    started_at    = time.monotonic()
    _not_before   = not_before if not_before is not None else started_at
    deadline      = started_at + max(1.0, timeout_seconds)

    deepgram_key  = os.getenv("DEEPGRAM_API_KEY", "").strip()

    async def _batch_fallback(remaining_timeout: float) -> dict:
        result = await _wait_for_remote_utterance(
            capture, remaining_timeout, not_before=not_before, end_silence_seconds=2.5
        )
        if not result.get("ok"):
            return {"ok": False, "text": "", "speech_start_delay_seconds": None}
        text = await _transcribe_ai_test_pcm(result["pcm_bytes"], result["sample_rate"], 1)
        return {"ok": bool(text), "text": text,
                "speech_start_delay_seconds": result.get("speech_start_delay_seconds")}

    if not deepgram_key:
        return await _batch_fallback(timeout_seconds)

    import websockets as _ws

    final_parts: list[str] = []
    speech_started_at: float | None = None
    started_speaking  = False
    done_event        = asyncio.Event()

    # nova-2-phonecall is English-only; for other languages use nova-3
    _is_multi = (language or "") == "multi"
    dg_model = "nova-3" if _is_multi else ("nova-2" if (language or "en").startswith("en") else "nova-3")
    # Without language hints, detect_language=true mis-detects Hindi as English.
    # Constraining to hi + en-IN ensures correct Hinglish transcription.
    _lang_param = "detect_language=true&language=hi&language=en-IN" if _is_multi else f"language={language or 'en'}"
    ws_url = (
        f"wss://api.deepgram.com/v1/listen"
        f"?model={dg_model}&smart_format=true&{_lang_param}"
        f"&encoding=linear16&sample_rate=48000&channels=1"
        f"&endpointing=700&utterance_end_ms=2000"
    )

    try:
        async with _ws.connect(
            ws_url,
            additional_headers={"Authorization": f"Token {deepgram_key}"},
            ping_interval=10,
            ping_timeout=5,
        ) as ws:

            async def _send_frames():
                nonlocal started_speaking, speech_started_at
                while time.monotonic() < deadline and not done_event.is_set():
                    remaining = max(0.05, deadline - time.monotonic())
                    try:
                        frame_ts, frame_bytes, frame_sr, frame_channels = await asyncio.wait_for(
                            capture.queue.get(), timeout=remaining
                        )
                    except asyncio.TimeoutError:
                        break
                    if frame_ts < _not_before:
                        continue
                    mono = audioop.tomono(frame_bytes, 2, 0.5, 0.5) if frame_channels > 1 else frame_bytes
                    if not started_speaking:
                        if audioop.rms(mono, 2) >= 260:
                            started_speaking = True
                            speech_started_at = frame_ts
                    if started_speaking:
                        try:
                            await ws.send(bytes(mono))
                        except Exception:
                            break
                try:
                    await ws.send(_json.dumps({"type": "CloseStream"}))
                except Exception:
                    pass

            async def _recv():
                try:
                    async for msg in ws:
                        data = _json.loads(msg)
                        t = data.get("type", "")
                        if t == "Results":
                            ch = data.get("channel") or {}
                            alts = ch.get("alternatives") or [{}]
                            text = (alts[0] or {}).get("transcript", "").strip()
                            if _is_multi and text and data.get("is_final"):
                                detected_lang = ch.get("detected_language", "unknown")
                                logging.info(f"[Deepgram-multi] detected_language={detected_lang} | {text!r}")
                            if text and data.get("is_final"):
                                final_parts.append(text)
                            if data.get("speech_final"):
                                done_event.set()
                        elif t == "UtteranceEnd":
                            done_event.set()
                except Exception:
                    done_event.set()

            send_t = asyncio.create_task(_send_frames())
            recv_t = asyncio.create_task(_recv())
            try:
                await asyncio.wait_for(done_event.wait(), timeout=max(1.0, timeout_seconds))
            except asyncio.TimeoutError:
                pass
            send_t.cancel()
            recv_t.cancel()
            await asyncio.gather(send_t, recv_t, return_exceptions=True)

    except Exception as e:
        logging.warning(f"[LiveTest] Deepgram streaming STT error: {e} — falling back to Whisper")
        return await _batch_fallback(max(1.0, deadline - time.monotonic()))

    full_text = " ".join(final_parts).strip()
    if not full_text or not started_speaking:
        return {"ok": False, "text": "", "speech_start_delay_seconds": None}

    return {
        "ok": True,
        "text": full_text,
        "speech_start_delay_seconds": round(
            max(0.0, (speech_started_at or started_at) - started_at), 3
        ),
    }


async def _publish_pcm_to_livekit_source(
    source: rtc.AudioSource,
    pcm_bytes: bytes,
    sample_rate: int,
    num_channels: int,
    deadline_monotonic: float | None = None,
):
    frame_ms = 20
    samples_per_channel = int(sample_rate * frame_ms / 1000)
    bytes_per_frame = samples_per_channel * max(1, num_channels) * 2
    if bytes_per_frame <= 0:
        return
    usable = len(pcm_bytes) - (len(pcm_bytes) % (max(1, num_channels) * 2))
    data = pcm_bytes[:usable]
    for offset in range(0, len(data), bytes_per_frame):
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            break
        chunk = data[offset:offset + bytes_per_frame]
        if len(chunk) < bytes_per_frame:
            chunk = chunk + (b"\x00" * (bytes_per_frame - len(chunk)))
        frame = rtc.AudioFrame(
            data=chunk,
            sample_rate=sample_rate,
            num_channels=num_channels,
            samples_per_channel=samples_per_channel,
        )
        await source.capture_frame(frame)
        sleep_for = frame_ms / 1000
        if deadline_monotonic is not None:
            sleep_for = min(sleep_for, max(0.0, deadline_monotonic - time.monotonic()))
        if sleep_for <= 0:
            break
        await asyncio.sleep(sleep_for)


class _LiveKitRoomRecorder:
    def __init__(self, room: rtc.Room):
        self.room = room
        self.buffers: dict[str, bytearray] = {}
        self.sample_rates: dict[str, int] = {}
        self.channels: dict[str, int] = {}
        self.tasks: list[asyncio.Task] = []

        @room.on("track_subscribed")
        def _on_track_subscribed(track, *args):
            if track.kind != rtc.TrackKind.KIND_AUDIO:
                return
            participant = args[1] if len(args) >= 2 else None
            identity = str(getattr(participant, "identity", "unknown") or "unknown")
            self.buffers.setdefault(identity, bytearray())
            self.tasks.append(asyncio.create_task(self._capture(track, identity)))

    async def _capture(self, track, identity: str):
        try:
            stream = rtc.AudioStream(track)
            async for event in stream:
                frame = event.frame
                self.sample_rates[identity] = int(getattr(frame, "sample_rate", 48000) or 48000)
                self.channels[identity] = int(getattr(frame, "num_channels", 1) or 1)
                self.buffers[identity].extend(bytes(frame.data))
        except Exception as cap_err:
            logging.warning("[TestBot] Audio capture error for %s: %s", identity, cap_err)

    async def stop(self):
        for task in self.tasks:
            if task.done():
                continue
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)


def _build_livekit_room_token(identity: str, room_name: str, metadata: dict | None = None) -> str:
    token = (
        AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
        .with_identity(identity)
        .with_grants(VideoGrants(room_join=True, room=room_name))
    )
    if metadata:
        token = token.with_metadata(json.dumps(metadata))
    return token.to_jwt()


async def _safe_disconnect_room(room: rtc.Room):
    try:
        await room.disconnect()
    except Exception:
        pass


class _RemoteAudioTurnCapture:
    def __init__(self, room: rtc.Room, local_identity: str):
        self.room = room
        self.local_identity = local_identity
        self.remote_identity: str | None = None
        self.sample_rate = 48000
        self.num_channels = 1
        self.queue: asyncio.Queue = asyncio.Queue()
        self.track_ready = asyncio.Event()
        self.remote_disconnected: bool = False
        self.tasks: list[asyncio.Task] = []

        @room.on("participant_disconnected")
        def _on_participant_disconnected(participant, *args):
            identity = str(getattr(participant, "identity", "") or "")
            if identity and identity == self.remote_identity:
                self.remote_disconnected = True

        @room.on("track_subscribed")
        def _on_track_subscribed(track, *args):
            if track.kind != rtc.TrackKind.KIND_AUDIO:
                return
            participant = args[1] if len(args) >= 2 else None
            identity = str(getattr(participant, "identity", "") or "")
            if not identity or identity == self.local_identity:
                return
            if self.remote_identity and self.remote_identity != identity:
                return
            self.remote_identity = identity
            self.track_ready.set()
            self.tasks.append(asyncio.create_task(self._capture(track)))

    async def _capture(self, track):
        try:
            stream = rtc.AudioStream(track)
            async for event in stream:
                frame = event.frame
                self.sample_rate = int(getattr(frame, "sample_rate", 48000) or 48000)
                self.num_channels = int(getattr(frame, "num_channels", 1) or 1)
                await self.queue.put((time.monotonic(), bytes(frame.data), self.sample_rate, self.num_channels))
        except Exception:
            pass

    async def wait_for_track(self, timeout_seconds: float):
        await asyncio.wait_for(self.track_ready.wait(), timeout=timeout_seconds)

    async def drain(self, flush_seconds: float = 1.0):
        """Wait for in-flight frames to arrive, then discard them all.

        Call this after a long agent utterance (e.g. welcome message) to ensure
        leftover buffered frames do not pollute the next listen window.
        TTS latency is typically 2-6s so 1s flush is safe — the actual response
        will not arrive within that window.
        """
        await asyncio.sleep(flush_seconds)
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def stop(self):
        for task in self.tasks:
            if task.done():
                continue
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)


def _pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int, num_channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(max(1, num_channels))
        wf.setsampwidth(2)
        wf.setframerate(max(1, sample_rate))
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


async def _transcribe_ai_test_pcm(pcm_bytes: bytes, sample_rate: int, num_channels: int = 1) -> str:
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not openai_key:
        return ""
    wav_bytes = _pcm_to_wav_bytes(pcm_bytes, sample_rate, num_channels)
    files = {"file": ("turn.wav", wav_bytes, "audio/wav")}
    data = {"model": "whisper-1", "response_format": "text"}
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            "https://api.openai.com/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {openai_key}"},
            files=files,
            data=data,
        )
        if resp.status_code >= 400:
            return ""
    return " ".join((resp.text or "").split()).strip()


async def _wait_for_remote_utterance(
    capture: _RemoteAudioTurnCapture,
    timeout_seconds: float,
    speech_threshold_rms: int = 260,
    end_silence_seconds: float = 0.7,
    not_before: float | None = None,
):
    import audioop

    started = False
    speech_started_at = None
    started_waiting_at = time.monotonic()
    # not_before: discard frames that were enqueued before the caller finished
    # speaking — those are residual agent audio from the previous turn and
    # would produce a false 0.0 latency reading.
    _not_before = not_before if not_before is not None else started_waiting_at
    silence_run = 0.0
    utterance = bytearray()
    sample_rate = capture.sample_rate
    deadline = started_waiting_at + max(0.5, timeout_seconds)

    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        try:
            frame_ts, frame_bytes, frame_sr, frame_channels = await asyncio.wait_for(capture.queue.get(), timeout=remaining)
        except asyncio.TimeoutError:
            break
        # Discard frames that pre-date the start of this listen window.
        if frame_ts < _not_before:
            continue
        sample_rate = int(frame_sr or capture.sample_rate or 48000)
        if frame_channels > 1:
            mono = audioop.tomono(frame_bytes, 2, 0.5, 0.5)
        else:
            mono = frame_bytes
        frame_rms = audioop.rms(mono, 2) if mono else 0
        frame_duration = len(mono) / max(1, sample_rate * 2)

        if not started:
            if frame_rms >= speech_threshold_rms:
                started = True
                speech_started_at = frame_ts
                utterance.extend(mono)
                silence_run = 0.0
            continue

        utterance.extend(mono)
        if frame_rms < speech_threshold_rms:
            silence_run += frame_duration
            if silence_run >= end_silence_seconds:
                break
        else:
            silence_run = 0.0

    if not started or not utterance:
        return {
            "ok": False,
            "pcm_bytes": b"",
            "sample_rate": sample_rate,
            "speech_start_delay_seconds": None,
        }

    trimmed = _pcm16_trim_silence_mono(bytes(utterance), sample_rate)
    return {
        "ok": bool(trimmed),
        "pcm_bytes": trimmed,
        "sample_rate": sample_rate,
        "speech_start_delay_seconds": round(max(0.0, (speech_started_at or started_waiting_at) - started_waiting_at), 3),
    }


def _make_ai_test_openai_client():
    import openai as _oai
    # Always use OpenAI directly for test-harness calls (scenario generation,
    # caller-reply synthesis, validation). Never route through OpenRouter/proxies,
    # as those may have no credits or different rate limits.
    return _oai.AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY", ""))


def _build_live_test_scenario(caller_agent: dict, target_agent: dict, starter_message: str) -> dict:
    issue = " ".join(str(starter_message or "").split()).strip()
    caller_name = _agent_display_name(caller_agent)
    target_name = _agent_display_name(target_agent)
    return {
        "customer_name": caller_name,
        "agent_name": target_name,
        "issue_summary": issue,
        "goal": f"Get help from {target_name} on this exact issue only.",
        "non_negotiable_facts": [issue] if issue else [],
        "rules": [
            "Stay on the same issue and domain throughout the call.",
            "Do not invent a different product, order, account, license, or complaint unless it was already in the starter message.",
            "If the agent is confused, restate the same issue more clearly instead of changing topic.",
            "Keep caller replies concise and natural.",
        ],
    }


def _format_live_test_scenario(scenario: dict) -> str:
    rules = "\n".join(f"- {rule}" for rule in scenario.get("rules") or [])
    facts = "\n".join(f"- {fact}" for fact in scenario.get("non_negotiable_facts") or [])
    return (
        f"Customer issue summary: {scenario.get('issue_summary') or ''}\n"
        f"Customer goal: {scenario.get('goal') or ''}\n"
        f"Non-negotiable facts:\n{facts or '- None'}\n"
        f"Rules:\n{rules or '- None'}"
    ).strip()


async def _validate_live_test_text(
    speaker_role: str,
    text: str,
    scenario: dict,
    transcript: list[dict],
    peer_text: str | None = None,
) -> dict:
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return {"valid": False, "reason": "empty_text"}

    client = _make_ai_test_openai_client()
    history_lines = [f"{t.get('speaker', 'Agent')}: {t.get('text', '')}" for t in transcript[-8:]]
    history_text = "\n".join(history_lines) or "(empty)"
    prompt = (
        f"Scenario:\n{_format_live_test_scenario(scenario)}\n\n"
        f"Conversation so far:\n{history_text}\n\n"
        f"Latest peer turn: {peer_text or '(none)'}\n\n"
        f"Evaluate this {speaker_role} turn for scenario consistency and relevance:\n"
        f"{cleaned}\n\n"
        "Rules:\n"
        "- caller is ONLY invalid if it switches to a completely different topic/domain unrelated to the scenario (e.g. scenario is about programming but caller suddenly asks about cooking). Minor rewordings, follow-up questions, clarifications, or repeating the same request differently are all VALID.\n"
        "- agent is invalid if it ignores the current customer issue, responds to a different issue, or is clearly irrelevant.\n\n"
        "Return exactly two lines:\n"
        "VERDICT: valid|invalid\n"
        "REASON: <short reason>"
    )
    try:
        completion = await client.chat.completions.create(
            model="gpt-4.1-mini",
            messages=[
                {"role": "system", "content": "You validate call transcript consistency. Be strict and concise."},
                {"role": "user", "content": prompt},
            ],
            max_tokens=80,
            temperature=0,
        )
        content = ""
        if completion and completion.choices:
            content = ((completion.choices[0].message or {}).content or "").strip()
        verdict = "valid"
        reason = "ok"
        for line in content.splitlines():
            lower = line.lower()
            if lower.startswith("verdict:"):
                verdict = line.split(":", 1)[1].strip().lower()
            elif lower.startswith("reason:"):
                reason = line.split(":", 1)[1].strip() or reason
        return {"valid": verdict == "valid", "reason": reason}
    except Exception:
        return {"valid": True, "reason": "validator_unavailable"}


async def _generate_live_caller_reply(
    caller_agent: dict,
    target_agent: dict,
    latest_agent_text: str,
    transcript: list[dict],
    scenario: dict,
    correction_hint: str | None = None,
    opening_instruction: str | None = None,
) -> str:
    client = _make_ai_test_openai_client()

    caller_name = _agent_display_name(caller_agent)
    target_name = _agent_display_name(target_agent)
    caller_id = str(caller_agent.get("id") or "").strip()
    model = str(caller_agent.get("llm_model") or "gpt-4.1-mini").strip() or "gpt-4.1-mini"
    # Build history with clear YOU/AGENT labels so model knows what it already said
    history_lines = []
    for t in transcript[-10:]:
        speaker_id = str(t.get("speaker_agent_id") or "").strip()
        label = "YOU (caller)" if speaker_id == caller_id else f"AGENT ({target_name})"
        history_lines.append(f"{label}: {t.get('text', '')}")
    history_text = "\n".join(history_lines)
    correction_block = f"\nCorrection requirement: {correction_hint}" if correction_hint else ""
    opening_block = (
        f"\nFirst line instruction: perform or speak this naturally — output ONLY the actual spoken words a real person would say, "
        f"never output the instruction text itself: [{opening_instruction}]"
        if opening_instruction else ""
    )
    # Detect if the caller has been repeating the same text — force variation on 2 identical turns.
    caller_turns = [t.get("text", "") for t in transcript if t.get("speaker_agent_id") == str(caller_agent.get("id") or "")]
    repeat_hint = ""
    if len(caller_turns) >= 2 and caller_turns[-1].strip().lower() == caller_turns[-2].strip().lower():
        repeat_hint = (
            "\nCRITICAL: You just said the EXACT same thing as your previous turn. "
            "You MUST NOT repeat it. Acknowledge what the agent just told you, then ask a NEW follow-up question "
            "or provide a new piece of information. Move the conversation forward."
        )

    # Detect the language the agent last spoke in, so the caller responds naturally in the same language.
    lang_hint = ""
    if latest_agent_text:
        # Simple heuristic: if text has significant Devanagari chars, it's Hindi/Indian language
        devanagari_count = sum(1 for c in latest_agent_text if '\u0900' <= c <= '\u097F')
        if devanagari_count > 3:
            lang_hint = "\nNote: The agent is speaking in Hindi/Hinglish. You may respond in English or simple Hinglish — whatever a real customer would naturally say."

    try:
        completion = await client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        f"You are a realistic customer caller named {caller_name} on a live phone call with {target_name}. "
                        "Your job is to test the agent by playing the scenario naturally. "
                        "CRITICAL RULES:\n"
                        "1. ALWAYS read and directly react to what the agent JUST said before you say anything new.\n"
                        "2. NEVER repeat a question or statement you already made in a previous turn.\n"
                        "3. If the agent answered your question — acknowledge it briefly, then ask a NEW follow-up.\n"
                        "4. Progress the conversation forward each turn — never loop back.\n"
                        "5. Keep each reply under 30 words. Sound like a real person on a phone call.\n"
                        "6. Do not narrate actions. Do not prefix with your name or role.\n"
                        "7. If given an opening instruction, output ONLY the natural spoken words — never the instruction text itself."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Scenario:\n{_format_live_test_scenario(scenario)}\n\n"
                        f"Conversation so far:\n{history_text or '(empty)'}\n\n"
                        f"Latest message from {target_name}: {latest_agent_text}\n\n"
                        f"Reply now as {caller_name}.{opening_block}{correction_block}{repeat_hint}{lang_hint}"
                    ),
                },
            ],
            max_tokens=120,
            temperature=0.7,
        )
        text = ""
        if completion and completion.choices:
            text = ((completion.choices[0].message or {}).content or "").strip()
    except Exception as e:
        logging.warning(f"[LiveTest] Caller reply LLM error: {e}")
        return ""
    cleaned = " ".join(text.split())
    lowered = cleaned.lower()
    for prefix in (
        f"{caller_name}:",
        f"{caller_name} -",
        "caller:",
        "customer:",
    ):
        prefix_clean = prefix.strip()
        if lowered.startswith(prefix_clean.lower()):
            cleaned = cleaned[len(prefix_clean):].lstrip(" -:")
            break
    return cleaned[:320]


async def _start_room_audio_egress(room_name: str, filename: str) -> dict:
    """Start LiveKit room egress for recording. Returns empty dict if egress is unavailable."""
    client = lkapi.LiveKitAPI(
        url=LIVEKIT_URL,
        api_key=LIVEKIT_API_KEY,
        api_secret=LIVEKIT_API_SECRET,
    )
    try:
        request = lkapi.RoomCompositeEgressRequest(
            room_name=room_name,
            layout="speaker-dark",
            audio_only=True,
        )
        request.file_outputs.append(
            lkapi.EncodedFileOutput(
                filepath=f"/data/uploads/{filename}",
                file_type=lkapi.MP4,
            )
        )
        info = await client.egress.start_room_composite_egress(request)
        return {
            "egress_id": str(getattr(info, "egress_id", "") or ""),
            "filename": filename,
        }
    except Exception as e:
        logging.warning(f"[Egress] Could not start egress (egress service may not be running): {e}")
        return {}
    finally:
        await client.aclose()


async def _stop_egress_job(egress_id: str):
    if not egress_id:
        return
    client = lkapi.LiveKitAPI(
        url=LIVEKIT_URL,
        api_key=LIVEKIT_API_KEY,
        api_secret=LIVEKIT_API_SECRET,
    )
    try:
        await client.egress.stop_egress(lkapi.StopEgressRequest(egress_id=egress_id))
    except Exception:
        pass
    finally:
        await client.aclose()


async def _wait_for_upload_file(filename: str, timeout_seconds: float = 40.0) -> str | None:
    file_path = os.path.join(UPLOADS_DIR, os.path.basename(filename))
    deadline = time.monotonic() + max(1.0, timeout_seconds)
    last_size = -1
    stable_count = 0
    while time.monotonic() < deadline:
        if os.path.exists(file_path):
            size = os.path.getsize(file_path)
            if size > 1024:
                if size == last_size:
                    stable_count += 1
                else:
                    stable_count = 0
                last_size = size
                if stable_count >= 2:
                    return file_path
        await asyncio.sleep(1.0)
    return file_path if os.path.exists(file_path) else None


async def _run_ai_test_bot_live_agent_loop(
    caller_agent: dict,
    target_agent: dict,
    starter_message: str,
    max_turns: int,
    timeout_seconds: int,
    recording_max_seconds: int,
    stop_keywords: list[str],
    on_event=None,   # optional async callable(event_dict) for SSE streaming
):
    async def _emit(event: dict):
        if on_event:
            try:
                await on_event(event)
            except Exception:
                pass

    room_name = f"ai-live-test-{uuid.uuid4().hex[:10]}"
    caller_identity = f"caller-{uuid.uuid4().hex[:6]}"
    caller_name = _agent_display_name(caller_agent)
    target_name = _agent_display_name(target_agent)
    caller_room = rtc.Room()
    capture = _RemoteAudioTurnCapture(caller_room, caller_identity)
    transcript: list[dict] = []
    metrics = {
        "agent_response_latencies_seconds": [],
        "blank_agent_turns": 0,
        "timeout_turns": 0,
        "caller_scenario_drift_events": 0,
        "agent_irrelevant_turns": 0,
    }
    stop_reason = "max_turns"
    started = datetime.now(timezone.utc)
    max_run_seconds = max(10, min(int(timeout_seconds or 45), 600))
    deadline = time.monotonic() + max_run_seconds
    caller_tts_provider_used = "openai"   # updated once the first turn TTS completes
    scenario = _build_live_test_scenario(caller_agent, target_agent, starter_message)

    try:
        await caller_room.connect(
            LIVEKIT_URL,
            _build_livekit_room_token(
                caller_identity,
                room_name,
                metadata={"agent_id": str(target_agent.get("id") or "").strip()},
            ),
        )
        await _emit({
            "type": "started",
            "room_name": room_name,
            "scenario": scenario,
            "agents": [
                {"id": str(caller_agent.get("id") or ""), "name": caller_name, "role": "caller_agent"},
                {"id": str(target_agent.get("id") or ""), "name": target_name, "role": "agent_under_test"},
            ],
        })

        source = rtc.AudioSource(24000, 1)
        track = rtc.LocalAudioTrack.create_audio_track("ai-test-caller-audio", source)
        publish_opts = rtc.TrackPublishOptions()
        publish_opts.source = rtc.TrackSource.Value("SOURCE_MICROPHONE")
        await caller_room.local_participant.publish_track(track, publish_opts)
        # Egress recording skipped — egress service is optional and frequently
        # unavailable.  Turn-level transcription uses streaming Deepgram instead.

        # Wait up to 45s for the agent to join and publish its first audio track.
        # Agent cold-start (process spawn + plugin load + TTS welcome) can take 20-35s.
        # The conversation deadline only starts counting after the agent has joined.
        JOIN_TIMEOUT = 45.0
        await _emit({"type": "waiting_for_agent", "timeout_seconds": JOIN_TIMEOUT})
        # Record before the wait so no early welcome frames are filtered out.
        listen_from = time.monotonic()
        try:
            await capture.wait_for_track(timeout_seconds=JOIN_TIMEOUT)
            # Reset deadline so the conversation gets its full duration after agent joins.
            deadline = time.monotonic() + max_run_seconds
            # Brief stabilisation: give the WebRTC subscription ~600 ms to flush any
            # in-transit packets from before the track subscribe event fired.
            await asyncio.sleep(0.6)
            listen_from = time.monotonic()   # re-anchor after stabilisation
            await _emit({"type": "agent_joined", "agent": target_name})
        except asyncio.TimeoutError:
            stop_reason = "agent_did_not_join"
            metrics["blank_agent_turns"] += 1
            await _emit({"type": "error", "message": f"Agent '{target_name}' did not join within {JOIN_TIMEOUT}s"})

        # Capture the agent's welcome message via streaming Deepgram STT.
        agent_stt_language = str(target_agent.get("stt_language") or "en").strip() or "en"
        # "multi" is handled inside _capture_agent_utterance_streaming as detect_language=true
        if stop_reason == "max_turns":
            initial_result = await _capture_agent_utterance_streaming(
                capture,
                timeout_seconds=min(25.0, max(1.0, deadline - time.monotonic())),
                not_before=listen_from,
                language=agent_stt_language,
            )
        else:
            initial_result = {"ok": False, "text": "", "speech_start_delay_seconds": None}

        if not initial_result.get("ok"):
            metrics["blank_agent_turns"] += 1
            if stop_reason == "max_turns":
                stop_reason = "agent_ended_call" if capture.remote_disconnected else "agent_no_initial_audio"
        else:
            first_text = initial_result.get("text") or "[Unintelligible audio]"
            transcript.append({
                "turn": 1,
                "speaker_agent_id": str(target_agent.get("id") or "").strip(),
                "speaker": target_name,
                "listener_agent_id": str(caller_agent.get("id") or "").strip(),
                "listener": caller_name,
                "text": first_text,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "mode": "live_agent_audio",
                "response_latency_seconds": initial_result.get("speech_start_delay_seconds"),
            })
            validation = await _validate_live_test_text(
                "agent",
                first_text,
                scenario,
                transcript[:-1],
                peer_text=starter_message,
            )
            transcript[-1]["validation"] = validation
            if not validation.get("valid", True):
                metrics["agent_irrelevant_turns"] += 1
            if initial_result.get("speech_start_delay_seconds") is not None:
                metrics["agent_response_latencies_seconds"].append(
                    initial_result["speech_start_delay_seconds"]
                )
            await _emit({"type": "turn", "turn": transcript[-1], "metrics": dict(metrics)})
            # Flush jitter-buffered tail frames from the agent's welcome message.
            await asyncio.sleep(0.8)
            while not capture.queue.empty():
                try:
                    capture.queue.get_nowait()
                except Exception:
                    break

        while len(transcript) < max_turns and time.monotonic() < deadline and stop_reason == "max_turns":
            if transcript and _contains_stop_keyword(transcript[-1].get("text"), stop_keywords):
                stop_reason = "stop_keyword"
                break

            latest_agent_text = transcript[-1]["text"] if transcript else ""
            # Turn 1: always synthesize via LLM so an instruction like
            # "Introduce yourself as a coding tutor..." produces natural speech
            # rather than being read out literally.  Fall back to the caller's
            # welcome_message when no starter was given.
            opening_hint = None
            if len(transcript) == 1:
                opening_hint = (
                    starter_message
                    or caller_agent.get("welcome_message")
                    or None
                )
            caller_text = await _generate_live_caller_reply(
                caller_agent,
                target_agent,
                latest_agent_text,
                transcript,
                scenario,
                opening_instruction=opening_hint,
            )
            # Skip drift validation for the opening turn — it's scripted from the
            # starter_message/welcome so it's always on-topic by definition.
            # Validating it against an off-topic agent welcome causes false positives.
            if opening_hint:
                validation = {"valid": True, "reason": "opening_turn_locked"}
            else:
                validation = await _validate_live_test_text(
                    "caller",
                    caller_text,
                    scenario,
                    transcript,
                    peer_text=latest_agent_text,
                )
            if not validation.get("valid", True):
                metrics["caller_scenario_drift_events"] += 1
                caller_text = await _generate_live_caller_reply(
                    caller_agent,
                    target_agent,
                    latest_agent_text,
                    transcript,
                    scenario,
                    correction_hint=(
                        "Your previous draft drifted from the scenario. "
                        f"Fix this issue: {validation.get('reason')}. "
                        "Restate the same customer issue instead of changing topic."
                    ),
                )
                validation_retry = await _validate_live_test_text(
                    "caller",
                    caller_text,
                    scenario,
                    transcript,
                    peer_text=latest_agent_text,
                )
                validation = validation_retry
                if not validation.get("valid", True):
                    # Log the drift but never stop the test — the caller may
                    # be confused by an off-topic agent, and stopping early
                    # hides the agent's actual behaviour from the results.
                    logging.info(
                        f"[LiveTest] Caller drift after retry — continuing with best available reply. "
                        f"Reason: {validation.get('reason')}"
                    )
            caller_text = " ".join(str(caller_text or "").split()).strip()
            if not caller_text:
                stop_reason = "caller_generation_failed"
                break

            transcript.append({
                "turn": len(transcript) + 1,
                "speaker_agent_id": str(caller_agent.get("id") or "").strip(),
                "speaker": caller_name,
                "listener_agent_id": str(target_agent.get("id") or "").strip(),
                "listener": target_name,
                "text": caller_text,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "mode": "live_caller_audio",
                "validation": validation if len(transcript) > 1 else {
                    "valid": True,
                    "reason": "starter_message_locked",
                },
            })
            if _contains_stop_keyword(caller_text, stop_keywords):
                stop_reason = "stop_keyword"
                break

            # Stream caller TTS directly to LiveKit as chunks arrive.
            # The agent's VAD sees the caller speaking ~500 ms sooner than batch mode.
            tts_provider = await _stream_caller_tts_to_livekit(
                source,
                caller_text,
                caller_agent.get("tts_voice"),
                provider_hint=caller_agent.get("tts_provider"),
                deadline_monotonic=deadline,
            )
            caller_tts_provider_used = tts_provider or caller_tts_provider_used
            caller_finished_at = time.monotonic()
            transcript[-1]["tts_provider"] = tts_provider
            await _emit({"type": "turn", "turn": transcript[-1], "metrics": dict(metrics)})
            await _emit({"type": "listening", "waiting_for": target_name})

            if len(transcript) >= max_turns or time.monotonic() >= deadline:
                stop_reason = "timeout" if time.monotonic() >= deadline else "max_turns"
                break

            # Drain jitter-buffered stale frames from the agent's previous turn.
            # 800 ms is enough to flush LiveKit's jitter buffer without eating into
            # the real new response (LLM+TTS pipeline takes ≥ 1.5 s).
            await asyncio.sleep(0.8)
            while not capture.queue.empty():
                try:
                    capture.queue.get_nowait()
                except Exception:
                    break
            caller_finished_at = time.monotonic()

            # Capture agent response via Deepgram streaming STT.
            # Stale-frame loop: jitter-buffered tail frames from the agent's
            # previous turn arrive with latency ~0 s.  Real LLM+TTS responses
            # take ≥ 2 s from caller_finished_at, so latency ≥ 1.5 s is real.
            # IMPORTANT: keep the original caller_finished_at anchor for ALL
            # retries — re-anchoring resets the baseline and makes the real
            # response look stale too.
            _stale_anchor = caller_finished_at  # frozen reference — never updated
            for _stale_attempt in range(5):
                listen_timeout = min(25.0, max(1.0, deadline - time.monotonic()))
                heard = await _capture_agent_utterance_streaming(
                    capture,
                    timeout_seconds=listen_timeout,
                    not_before=_stale_anchor,
                    language=agent_stt_language,
                )
                _lat = heard.get("speech_start_delay_seconds") or 0.0
                if not heard.get("ok") or _lat >= 1.5:
                    break   # real response (or silence) — stop retrying
                if deadline - time.monotonic() < 3.0:
                    break
                logging.info(
                    f"[LiveTest] Stale tail-frame (latency={_lat:.3f}s) attempt {_stale_attempt+1} — draining 1 s"
                )
                await asyncio.sleep(1.0)
                while not capture.queue.empty():
                    try:
                        capture.queue.get_nowait()
                    except Exception:
                        break

            if not heard.get("ok"):
                # Retry once more before declaring failure — the agent might be slow.
                if not capture.remote_disconnected and (deadline - time.monotonic()) > 5:
                    logging.info("[LiveTest] Agent silent — retrying once")
                    heard = await _capture_agent_utterance_streaming(
                        capture,
                        timeout_seconds=min(20.0, max(1.0, deadline - time.monotonic())),
                        not_before=caller_finished_at,
                        language=agent_stt_language,
                    )

            if not heard.get("ok"):
                metrics["blank_agent_turns"] += 1
                if capture.remote_disconnected:
                    stop_reason = "agent_ended_call"
                else:
                    metrics["timeout_turns"] += 1
                    stop_reason = "agent_blank_or_timeout"
                break

            agent_text = heard.get("text") or "[Unintelligible audio]"
            transcript.append({
                "turn": len(transcript) + 1,
                "speaker_agent_id": str(target_agent.get("id") or "").strip(),
                "speaker": target_name,
                "listener_agent_id": str(caller_agent.get("id") or "").strip(),
                "listener": caller_name,
                "text": agent_text,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "mode": "live_agent_audio",
                "response_latency_seconds": heard.get("speech_start_delay_seconds"),
            })
            validation = await _validate_live_test_text(
                "agent",
                agent_text,
                scenario,
                transcript[:-1],
                peer_text=caller_text,
            )
            transcript[-1]["validation"] = validation
            if not validation.get("valid", True):
                metrics["agent_irrelevant_turns"] += 1
            if heard.get("speech_start_delay_seconds") is not None:
                metrics["agent_response_latencies_seconds"].append(heard["speech_start_delay_seconds"])
            await _emit({"type": "turn", "turn": transcript[-1], "metrics": dict(metrics)})

        if stop_reason == "max_turns" and time.monotonic() >= deadline:
            stop_reason = "timeout"
    finally:
        await _safe_disconnect_room(caller_room)
        await capture.stop()

    finished = datetime.now(timezone.utc)
    lats = metrics["agent_response_latencies_seconds"]
    avg_latency = round(sum(lats) / len(lats), 3) if lats else None
    return {
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "duration_seconds": round((finished - started).total_seconds(), 3),
        "max_turns": max_turns,
        "turn_count": len(transcript),
        "stop_reason": stop_reason,
        "agents": [
            {"id": str(caller_agent.get("id") or ""), "name": caller_name, "role": "caller_agent"},
            {"id": str(target_agent.get("id") or ""), "name": target_name, "role": "agent_under_test"},
        ],
        "recording_mode": "live_agent_room",
        "recording_room_name": room_name,
        "recording_relative_url": None,
        "recording_duration_seconds": None,
        "recording_turn_count": len(transcript),
        "recording_tts_provider": f"caller={caller_tts_provider_used}",
        "egress_id": None,
        "scenario": scenario,
        "metrics": {
            **metrics,
            "avg_agent_response_latency_seconds": avg_latency,
            "max_agent_response_latency_seconds": max(lats) if lats else None,
        },
        "transcript": transcript,
    }


async def _run_ai_test_bot_livekit_recording(
    transcript: list[dict],
    agent_a: dict,
    agent_b: dict,
    recording_max_seconds: int,
):
    """Synthesize TTS for each transcript turn and write a stereo WAV directly.
    Left channel = agent_a, right channel = agent_b.
    Turns play sequentially (no overlap), simulating a real phone call.
    No LiveKit room connections needed — we build the WAV directly from PCM.
    """
    if not transcript:
        raise RuntimeError("Transcript is empty; cannot generate recording")

    import array

    max_record_seconds = max(30, min(int(recording_max_seconds or 120), 600))
    agent_a_id = str(agent_a.get("id") or "").strip()
    agent_b_id = str(agent_b.get("id") or "").strip()
    voice_a = str(agent_a.get("tts_voice") or "").strip() or "alloy"
    voice_b = str(agent_b.get("tts_voice") or "").strip() or "nova"
    provider_a = str(agent_a.get("tts_provider") or "").strip() or "openai"
    provider_b = str(agent_b.get("tts_provider") or "").strip() or "openai"

    # Synthesize all turns
    provider_used = "none"
    prepared_turns = []
    for turn in transcript:
        text = _trim_ai_test_tts_text(turn.get("text") or "")
        if not text:
            continue
        speaker_id = str(turn.get("speaker_agent_id") or "").strip()
        is_a_turn = speaker_id == agent_a_id or (speaker_id != agent_b_id and int(turn.get("turn") or 0) % 2 == 1)
        voice_hint = voice_a if is_a_turn else voice_b
        provider_hint = provider_a if is_a_turn else provider_b
        pcm_bytes, sample_rate, num_channels, provider_name = await _synthesize_ai_test_turn_pcm(
            text,
            voice_hint,
            provider_hint=provider_hint,
        )
        provider_used = provider_name or provider_used
        prepared_turns.append({
            "is_a_turn": is_a_turn,
            "pcm_bytes": pcm_bytes,
            "sample_rate": sample_rate,
            "num_channels": num_channels,
        })

    if not prepared_turns:
        raise RuntimeError("No synthesized turns available for recording")

    logging.info("[TestBot] Building stereo WAV: turns=%d provider=%s", len(prepared_turns), provider_used)

    # Use the sample rate from the first turn (all TTS comes from same provider so rate is consistent)
    out_sample_rate = int(prepared_turns[0]["sample_rate"] or 24000)
    max_samples = int(out_sample_rate * max_record_seconds)

    left_samples: list[int] = []   # agent_a channel
    right_samples: list[int] = []  # agent_b channel

    for prepared in prepared_turns:
        mono = _pcm16_to_mono_samples(prepared["pcm_bytes"], int(prepared["num_channels"] or 1))
        # Resample to out_sample_rate if needed (simple nearest-neighbor)
        turn_rate = int(prepared["sample_rate"] or out_sample_rate)
        if turn_rate != out_sample_rate and turn_rate > 0:
            ratio = out_sample_rate / turn_rate
            new_len = int(len(mono) * ratio)
            mono = [mono[int(i / ratio)] for i in range(new_len)]

        total_so_far = max(len(left_samples), len(right_samples))
        if total_so_far + len(mono) > max_samples:
            mono = mono[:max_samples - total_so_far]
        if not mono:
            break

        # Pad whichever channel is shorter, then append to the speaker channel
        pad_len = max(len(left_samples), len(right_samples))
        if len(left_samples) < pad_len:
            left_samples.extend([0] * (pad_len - len(left_samples)))
        if len(right_samples) < pad_len:
            right_samples.extend([0] * (pad_len - len(right_samples)))

        if prepared["is_a_turn"]:
            left_samples.extend(mono)
            right_samples.extend([0] * len(mono))
        else:
            left_samples.extend([0] * len(mono))
            right_samples.extend(mono)

    total_samples = max(len(left_samples), len(right_samples))
    if total_samples == 0:
        raise RuntimeError("No audio samples produced for recording")

    # Final pad to equal length
    if len(left_samples) < total_samples:
        left_samples.extend([0] * (total_samples - len(left_samples)))
    if len(right_samples) < total_samples:
        right_samples.extend([0] * (total_samples - len(right_samples)))

    left_samples, right_samples = _balance_stereo_channels(left_samples, right_samples)

    stereo = array.array("h", [0] * (total_samples * 2))
    for idx in range(total_samples):
        stereo[idx * 2] = left_samples[idx]
        stereo[idx * 2 + 1] = right_samples[idx]

    file_id = uuid.uuid4().hex[:12]
    filename = f"ai_test_bot_recording_{file_id}.wav"
    file_path = os.path.join(UPLOADS_DIR, filename)
    with wave.open(file_path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(out_sample_rate)
        wf.writeframes(stereo.tobytes())

    duration_seconds = round(total_samples / max(out_sample_rate, 1), 3)
    logging.info("[TestBot] Recording saved: %s (%.1fs)", filename, duration_seconds)
    return {
        "recording_filename": filename,
        "recording_relative_url": f"/uploads/{filename}",
        "recording_duration_seconds": duration_seconds,
        "played_turn_count": len(prepared_turns),
        "tts_provider_used": provider_used,
    }


async def _generate_ai_test_bot_reply(
    speaker_agent: dict,
    listener_agent: dict,
    incoming_text: str,
    transcript: list[dict],
    is_final_turn: bool = False,
) -> str:
    import openai as _oai

    # Always use OpenAI directly for test bot — OpenRouter is for production agents only
    client = _oai.AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY", ""))

    speaker_name = _agent_display_name(speaker_agent)
    listener_name = _agent_display_name(listener_agent)
    speaker_id = str(speaker_agent.get("id") or "").strip()
    is_virtual_caller = bool(speaker_agent.get("_virtual"))
    model = str(speaker_agent.get("llm_model") or "gpt-4.1-mini").strip() or "gpt-4.1-mini"
    system_prompt = str(speaker_agent.get("system_prompt") or "You are a helpful assistant.").strip()

    if is_virtual_caller:
        # Virtual caller: build proper alternating chat messages so the model
        # knows exactly what IT said vs what the agent said.
        # user role  = agent messages (what the caller receives)
        # assistant role = caller's own previous replies
        messages: list[dict] = [{"role": "system", "content": system_prompt}]
        for t in transcript:
            t_speaker_id = str(t.get("speaker_agent_id") or "").strip()
            role = "assistant" if t_speaker_id == speaker_id else "user"
            messages.append({"role": role, "content": str(t.get("text") or "")})
        # Latest agent message — add wrap-up hint on the final turn
        final_hint = " (This is your last message. Wrap up the conversation naturally with a brief thank-you and goodbye.)" if is_final_turn else ""
        messages.append({"role": "user", "content": incoming_text + final_hint})
        max_tokens = 60   # caller replies should be short and natural
        temperature = 0.8
    else:
        # Real agent: use flat history with guardrail
        history_lines = [f"{t.get('speaker', 'Agent')}: {t.get('text', '')}" for t in transcript[-8:]]
        history_text = "\n".join(history_lines)
        guardrail = (
            f"You are {speaker_name} in a controlled test conversation with {listener_name}. "
            "Rules: one short response per turn, never repeat your previous message, "
            "do not say goodbye unless the other speaker already ended the call."
        )
        user_prompt = (
            f"Conversation so far:\n{history_text or '(empty)'}\n\n"
            f"{listener_name} just said: {incoming_text}\n\n"
            f"Reply as {speaker_name}."
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "system", "content": guardrail},
            {"role": "user", "content": user_prompt},
        ]
        max_tokens = 150
        temperature = 0.5

    completion = await client.chat.completions.create(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
    )
    text = ""
    if completion and completion.choices:
        text = ((completion.choices[0].message or {}).content or "").strip()
    cleaned = " ".join(text.split())
    lowered = cleaned.lower()
    for prefix in (
        f"{speaker_name}:",
        f"{speaker_name} -",
        "assistant:",
        "agent:",
        "caller:",
        "customer:",
    ):
        prefix_clean = prefix.strip()
        if lowered.startswith(prefix_clean.lower()):
            cleaned = cleaned[len(prefix_clean):].lstrip(" -:")
            break
    return cleaned[:320]


def get_available_outbound_numbers() -> list[str]:
    nums = []
    raw = os.getenv("PLIVO_PHONE_NUMBERS", "")
    if raw.strip():
        nums.extend([n.strip() for n in raw.split(",") if n.strip()])
    default_num = os.getenv("PLIVO_PHONE_NUMBER", "").strip()
    if default_num and default_num not in nums:
        nums.append(default_num)
    return nums


def _parse_schedule_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


async def _send_failure_webhook(url: str, payload: dict):
    if not url:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(url, json=payload)
    except Exception as e:
        logging.error(f"[Campaign] Failure webhook error: {e}")


async def _send_campaign_failure(
    campaign: dict,
    contact: dict,
    reason: str,
    details: dict | None = None,
):
    webhook_url = campaign.get("failure_webhook_url") or ""
    if not webhook_url:
        return
    payload = {
        "event": "campaign_call_failed",
        "reason": reason,
        "campaign_id": campaign.get("id"),
        "campaign_name": campaign.get("name"),
        "agent_id": campaign.get("agent_id"),
        "contact_id": contact.get("id"),
        "contact_number": contact.get("contact_number"),
        "variables": contact.get("variables") or {},
        "details": details or {},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    await _send_failure_webhook(webhook_url, payload)


def _campaign_is_due(campaign: dict) -> bool:
    if campaign.get("status") not in ("scheduled", "running"):
        return False
    schedule_at = campaign.get("schedule_at")
    if not schedule_at:
        return True
    try:
        dt = _parse_schedule_datetime(schedule_at)
        if not dt:
            return True
        return dt <= datetime.now(timezone.utc)
    except Exception:
        return True


def _activepieces_url(base_url: str, path: str) -> str:
    clean_base = str(base_url or "").strip().rstrip("/")
    clean_path = path if path.startswith("/") else f"/{path}"
    if clean_base.endswith("/api/v1") and clean_path.startswith("/v1/"):
        return f"{clean_base}{clean_path[3:]}"
    if clean_base.endswith("/api"):
        return f"{clean_base}{clean_path}"
    if clean_base.endswith("/v1") and clean_path.startswith("/v1/"):
        return f"{clean_base}{clean_path[3:]}"
    return f"{clean_base}/api{clean_path}"


def _mask_secret(value: str | None) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    if len(raw) <= 6:
        return "*" * len(raw)
    return f"{raw[:3]}{'*' * (len(raw) - 6)}{raw[-3:]}"


async def _resolve_activepieces_settings(user_id: str) -> dict:
    stored = await asyncio.to_thread(database.get_activepieces_settings, user_id) or {}
    base_url = str(stored.get("base_url") or ACTIVEPIECES_BASE_URL or "").strip()
    api_key = str(stored.get("api_key") or ACTIVEPIECES_API_KEY or "").strip()
    project_id = str(stored.get("project_id") or ACTIVEPIECES_PROJECT_ID or "").strip()
    folder_id = str(stored.get("folder_id") or ACTIVEPIECES_FOLDER_ID or "").strip() or None
    if stored:
        is_enabled = bool(stored.get("is_enabled"))
    else:
        is_enabled = bool(base_url and api_key and project_id)
    return {
        "base_url": base_url,
        "api_key": api_key,
        "project_id": project_id,
        "folder_id": folder_id,
        "is_enabled": is_enabled,
        "configured": bool(is_enabled and base_url and api_key and project_id),
        "source": "db" if stored else "env",
    }


def _public_activepieces_settings(settings: dict) -> dict:
    return {
        "base_url": settings.get("base_url") or "",
        "project_id": settings.get("project_id") or "",
        "folder_id": settings.get("folder_id") or "",
        "is_enabled": bool(settings.get("is_enabled")),
        "configured": bool(settings.get("configured")),
        "api_key_masked": _mask_secret(settings.get("api_key") or ""),
        "has_api_key": bool(settings.get("api_key")),
        "source": settings.get("source") or "env",
    }


async def _resolve_chatwoot_settings(user_id: str) -> dict:
    stored = await asyncio.to_thread(database.get_chatwoot_settings, user_id) or {}
    base_url = str(stored.get("base_url") or CHATWOOT_BASE_URL or "").strip()
    api_access_token = str(stored.get("api_access_token") or CHATWOOT_API_ACCESS_TOKEN or "").strip()
    account_id = str(stored.get("account_id") or CHATWOOT_ACCOUNT_ID or "").strip()
    inbox_id = str(stored.get("inbox_id") or CHATWOOT_INBOX_ID or "").strip()
    if stored:
        is_enabled = bool(stored.get("is_enabled"))
    else:
        is_enabled = bool(base_url and api_access_token and account_id)
    return {
        "base_url": base_url,
        "api_access_token": api_access_token,
        "account_id": account_id,
        "inbox_id": inbox_id,
        "is_enabled": is_enabled,
        "configured": bool(is_enabled and base_url and api_access_token and account_id),
        "source": "db" if stored else "env",
    }


def _public_chatwoot_settings(settings: dict) -> dict:
    return {
        "base_url": settings.get("base_url") or "",
        "account_id": settings.get("account_id") or "",
        "inbox_id": settings.get("inbox_id") or "",
        "is_enabled": bool(settings.get("is_enabled")),
        "configured": bool(settings.get("configured")),
        "api_access_token_masked": _mask_secret(settings.get("api_access_token") or ""),
        "has_api_access_token": bool(settings.get("api_access_token")),
        "source": settings.get("source") or "env",
    }


async def _activepieces_request(
    settings: dict,
    method: str,
    path: str,
    payload: dict | None = None,
    params: dict | None = None,
) -> dict:
    if not settings.get("configured"):
        raise RuntimeError("Activepieces is not configured")
    url = _activepieces_url(str(settings.get("base_url") or ""), path)
    headers = {
        "Authorization": f"Bearer {settings.get('api_key')}",
    }
    async with httpx.AsyncClient(timeout=ACTIVEPIECES_TIMEOUT_SECONDS) as client:
        resp = await client.request(method.upper(), url, headers=headers, json=payload, params=params)
    if resp.status_code >= 400:
        raw = (resp.text or "").strip()
        detail = raw[:400] if raw else f"HTTP {resp.status_code}"
        raise RuntimeError(f"Activepieces request failed: {detail}")
    try:
        return resp.json()
    except Exception:
        return {}


async def _chatwoot_request(
    settings: dict,
    method: str,
    path: str,
    payload: dict | None = None,
    params: dict | None = None,
) -> dict:
    if not settings.get("configured"):
        raise RuntimeError("Chatwoot is not configured")
    base_url = str(settings.get("base_url") or "").strip().rstrip("/")
    clean_path = path if path.startswith("/") else f"/{path}"
    url = f"{base_url}{clean_path}"
    headers = {
        "api_access_token": str(settings.get("api_access_token") or ""),
    }
    async with httpx.AsyncClient(timeout=CHATWOOT_TIMEOUT_SECONDS) as client:
        resp = await client.request(method.upper(), url, headers=headers, json=payload, params=params)
    if resp.status_code >= 400:
        detail = (resp.text or "").strip()[:400] or f"HTTP {resp.status_code}"
        raise RuntimeError(f"Chatwoot request failed: {detail}")
    try:
        return resp.json()
    except Exception:
        return {}


# ─── Channel Senders ─────────────────────────────────────────────

async def _send_email(to_email: str, subject: str, body: str, html_body: str | None = None) -> dict:
    """Send email via SendGrid or SMTP fallback."""
    sendgrid_key = os.getenv("SENDGRID_API_KEY", "").strip()
    from_email = os.getenv("SENDGRID_FROM_EMAIL", "").strip()
    from_name = os.getenv("SENDGRID_FROM_NAME", "HireAgent").strip()

    if sendgrid_key and from_email:
        payload = {
            "personalizations": [{"to": [{"email": to_email}]}],
            "from": {"email": from_email, "name": from_name},
            "subject": subject,
            "content": [{"type": "text/plain", "value": body}],
        }
        if html_body:
            payload["content"].append({"type": "text/html", "value": html_body})
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                "https://api.sendgrid.com/v3/mail/send",
                headers={"Authorization": f"Bearer {sendgrid_key}", "Content-Type": "application/json"},
                json=payload,
            )
        if resp.status_code in (200, 202):
            return {"ok": True, "provider": "sendgrid", "status_code": resp.status_code}
        return {"ok": False, "provider": "sendgrid", "error": resp.text[:300]}

    # SMTP fallback
    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_password = os.getenv("SMTP_PASSWORD", "").strip()
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    if smtp_host and smtp_user:
        import smtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = smtp_user
        msg["To"] = to_email
        msg.attach(MIMEText(body, "plain"))
        if html_body:
            msg.attach(MIMEText(html_body, "html"))
        try:
            await asyncio.to_thread(
                lambda: (
                    lambda s: (s.starttls(), s.login(smtp_user, smtp_password), s.sendmail(smtp_user, to_email, msg.as_string()), s.quit())
                )(smtplib.SMTP(smtp_host, smtp_port))
            )
            return {"ok": True, "provider": "smtp"}
        except Exception as e:
            return {"ok": False, "provider": "smtp", "error": str(e)[:300]}

    return {"ok": False, "error": "No email provider configured"}


async def _send_whatsapp(to_number: str, message: str, template_name: str | None = None) -> dict:
    """Send WhatsApp message via Meta Business API."""
    api_url = os.getenv("WHATSAPP_API_URL", "https://graph.facebook.com/v18.0").strip()
    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    access_token = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()

    if not phone_number_id or not access_token:
        return {"ok": False, "error": "WhatsApp not configured"}

    clean_number = "".join(filter(str.isdigit, to_number))
    if not clean_number.startswith("91") and len(clean_number) == 10:
        clean_number = f"91{clean_number}"

    if template_name:
        payload = {
            "messaging_product": "whatsapp",
            "to": clean_number,
            "type": "template",
            "template": {"name": template_name, "language": {"code": "en"}},
        }
    else:
        payload = {
            "messaging_product": "whatsapp",
            "to": clean_number,
            "type": "text",
            "text": {"body": message},
        }

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{api_url}/{phone_number_id}/messages",
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json=payload,
        )
    if resp.status_code == 200:
        return {"ok": True, "provider": "whatsapp", "response": resp.json()}
    return {"ok": False, "provider": "whatsapp", "error": resp.text[:300]}


async def _send_sms(to_number: str, message: str) -> dict:
    """Send SMS via Plivo."""
    try:
        import plivo as _plivo
    except ImportError:
        return {"ok": False, "error": "plivo SDK not installed"}

    auth_id = os.getenv("PLIVO_AUTH_ID", "").strip()
    auth_token = os.getenv("PLIVO_AUTH_TOKEN", "").strip()
    from_number = os.getenv("PLIVO_PHONE_NUMBER", "").strip()
    if not auth_id or not auth_token or not from_number:
        return {"ok": False, "error": "Plivo SMS not configured"}

    try:
        client = _plivo.RestClient(auth_id, auth_token)
        resp = await asyncio.to_thread(
            client.messages.create,
            src=from_number,
            dst=to_number,
            text=message,
        )
        return {"ok": True, "provider": "plivo_sms", "response": str(resp)}
    except Exception as e:
        return {"ok": False, "provider": "plivo_sms", "error": str(e)[:300]}


async def _send_telegram(chat_id: str, message: str, parse_mode: str = "HTML") -> dict:
    """Send Telegram message via Bot API."""
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not bot_token:
        return {"ok": False, "error": "Telegram bot token not configured"}

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json={"chat_id": chat_id, "text": message, "parse_mode": parse_mode},
        )
    data = resp.json()
    if data.get("ok"):
        return {"ok": True, "provider": "telegram", "message_id": data.get("result", {}).get("message_id")}
    return {"ok": False, "provider": "telegram", "error": data.get("description", "Unknown error")}


def _normalize_run_status(status: str | None) -> str:
    s = str(status or "").strip().upper()
    if s in ("SUCCEEDED", "SUCCESS", "COMPLETED"):
        return "completed"
    if s in ("RUNNING",):
        return "running"
    if s in ("QUEUED", "PAUSED", "PENDING"):
        return "queued"
    if s in ("FAILED", "ERROR", "TIMEOUT", "INTERNAL_ERROR", "QUOTA_EXCEEDED", "MEMORY_LIMIT_EXCEEDED"):
        return "failed"
    if s in ("CANCELED", "CANCELLED"):
        return "cancelled"
    return "completed"


async def _sync_flow_to_activepieces(flow: dict, user_id: str) -> dict:
    settings = await _resolve_activepieces_settings(user_id)
    if not settings.get("configured"):
        await asyncio.to_thread(
            database.update_journey_flow_sync,
            flow["id"],
            user_id,
            {
                "activepieces_sync_status": "not_configured",
                "activepieces_last_error": "Activepieces settings are missing",
            },
        )
        return {"configured": False, "synced": False, "reason": "not_configured"}

    external_flow_id = str(flow.get("activepieces_flow_id") or "").strip()
    try:
        if not external_flow_id:
            create_payload = {
                "displayName": flow.get("name") or "Untitled Flow",
                "projectId": settings.get("project_id"),
            }
            folder_id = str(settings.get("folder_id") or "").strip()
            if folder_id:
                create_payload["folderId"] = folder_id
            created = await _activepieces_request(settings, "POST", "/v1/flows", payload=create_payload)
            external_flow_id = str(created.get("id") or "").strip()
            if not external_flow_id:
                raise RuntimeError("Activepieces flow id missing in create response")

        metadata_payload = {
            "source": "hireagent",
            "internal_flow_id": flow.get("id"),
            "entry_channel": flow.get("entry_channel"),
            "trigger_type": flow.get("trigger_type"),
            "trigger_config": flow.get("trigger_config") or {},
            "nodes": flow.get("nodes") or [],
            "edges": flow.get("edges") or [],
        }
        await _activepieces_request(
            settings,
            "POST",
            f"/v1/flows/{external_flow_id}",
            payload={"type": "CHANGE_NAME", "request": {"displayName": flow.get("name") or "Untitled Flow"}},
        )
        await _activepieces_request(
            settings,
            "POST",
            f"/v1/flows/{external_flow_id}",
            payload={"type": "UPDATE_METADATA", "request": {"metadata": metadata_payload}},
        )
        await _activepieces_request(
            settings,
            "POST",
            f"/v1/flows/{external_flow_id}",
            payload={"type": "LOCK_AND_PUBLISH", "request": {"status": "ENABLED"}},
        )
        synced_flow = await asyncio.to_thread(
            database.update_journey_flow_sync,
            flow["id"],
            user_id,
            {
                "activepieces_flow_id": external_flow_id,
                "activepieces_project_id": settings.get("project_id"),
                "activepieces_sync_status": "synced",
                "activepieces_synced_at": datetime.now(timezone.utc).isoformat(),
                "activepieces_last_error": None,
            },
        )
        return {"configured": True, "synced": True, "external_flow_id": external_flow_id, "flow": synced_flow}
    except Exception as exc:
        err = str(exc)[:400]
        await asyncio.to_thread(
            database.update_journey_flow_sync,
            flow["id"],
            user_id,
            {
                "activepieces_flow_id": external_flow_id or flow.get("activepieces_flow_id"),
                "activepieces_project_id": settings.get("project_id"),
                "activepieces_sync_status": "failed",
                "activepieces_last_error": err,
            },
        )
        return {"configured": True, "synced": False, "external_flow_id": external_flow_id, "error": err}


async def _sync_activepieces_runs(flow: dict, user_id: str, limit: int = 20) -> dict:
    external_flow_id = str(flow.get("activepieces_flow_id") or "").strip()
    if not external_flow_id:
        return {"synced": False, "count": 0, "reason": "flow_not_linked"}
    settings = await _resolve_activepieces_settings(user_id)
    if not settings.get("configured"):
        return {"synced": False, "count": 0, "reason": "not_configured"}
    try:
        payload = await _activepieces_request(
            settings,
            "GET",
            "/v1/flow-runs",
            params={
                "projectId": settings.get("project_id"),
                "flowId": external_flow_id,
                "limit": max(1, min(limit, 100)),
            },
        )
        runs = payload.get("data") if isinstance(payload, dict) else []
        if not isinstance(runs, list):
            runs = []
        synced = 0
        for run in runs:
            external_run_id = str(run.get("id") or "").strip()
            if not external_run_id:
                continue
            external_status = str(run.get("status") or "")
            local_status = _normalize_run_status(external_status)
            env = str(run.get("environment") or "").upper()
            run_mode = "live" if env == "PRODUCTION" else "test"
            summary = {
                "source": "activepieces",
                "external_status": external_status,
                "environment": env,
                "triggered_by": run.get("triggeredBy"),
                "steps_count": run.get("stepsCount"),
                "failed_step": run.get("failedStep"),
                "flow_version_id": run.get("flowVersionId"),
            }
            await asyncio.to_thread(
                database.upsert_external_journey_flow_run,
                flow["id"],
                user_id,
                external_run_id,
                run_mode,
                local_status,
                summary,
                run.get("created"),
                run.get("startTime"),
                run.get("finishTime"),
            )
            synced += 1
        return {"synced": True, "count": synced}
    except Exception as exc:
        return {"synced": False, "count": 0, "error": str(exc)[:400]}


async def _chatwoot_find_or_create_contact(settings: dict, contact: dict) -> dict:
    account_id = str(settings.get("account_id") or "").strip()
    phone = str(contact.get("phone") or contact.get("phone_number") or contact.get("contact_number") or "").strip()
    email = str(contact.get("email") or "").strip()
    name = str(contact.get("name") or contact.get("first_name") or "Customer").strip()

    query = phone or email
    if query:
        search_data = await _chatwoot_request(
            settings,
            "GET",
            f"/api/v1/accounts/{account_id}/contacts/search",
            params={"q": query},
        )
        payload = search_data.get("payload") if isinstance(search_data, dict) else []
        if isinstance(payload, list) and payload:
            return payload[0]

    create_payload = {
        "name": name,
    }
    if phone:
        create_payload["phone_number"] = phone
    if email:
        create_payload["email"] = email
    if contact:
        create_payload["custom_attributes"] = {
            k: v for k, v in contact.items() if k not in ("name", "phone", "phone_number", "contact_number", "email")
        }
    created = await _chatwoot_request(
        settings,
        "POST",
        f"/api/v1/accounts/{account_id}/contacts",
        payload=create_payload,
    )
    payload = created.get("payload") if isinstance(created, dict) else None
    if isinstance(payload, dict):
        return payload
    return created


async def _chatwoot_find_or_create_conversation(settings: dict, contact: dict, runtime: dict) -> dict:
    if runtime.get("conversation"):
        return runtime["conversation"]
    account_id = str(settings.get("account_id") or "").strip()
    inbox_id = str(settings.get("inbox_id") or "").strip()
    if not inbox_id:
        raise RuntimeError("Chatwoot inbox_id is required")
    contact_obj = await _chatwoot_find_or_create_contact(settings, contact)
    source_id = str(contact.get("phone") or contact.get("phone_number") or contact.get("contact_number") or contact.get("email") or uuid.uuid4().hex[:12])
    conv_payload = {
        "inbox_id": int(inbox_id),
        "contact_id": int(contact_obj.get("id")),
        "source_id": source_id,
        "status": "open",
    }
    conv = await _chatwoot_request(
        settings,
        "POST",
        f"/api/v1/accounts/{account_id}/conversations",
        payload=conv_payload,
    )
    runtime["contact"] = contact_obj
    runtime["conversation"] = conv
    runtime["conversation_id"] = conv.get("id")
    runtime["contact_id"] = contact_obj.get("id")
    runtime["source_id"] = source_id
    return conv


async def _chatwoot_send_message(settings: dict, conversation_id: int | str, content: str) -> dict:
    account_id = str(settings.get("account_id") or "").strip()
    payload = {
        "content": content,
        "message_type": "outgoing",
        "private": False,
    }
    return await _chatwoot_request(
        settings,
        "POST",
        f"/api/v1/accounts/{account_id}/conversations/{conversation_id}/messages",
        payload=payload,
    )


async def _chatwoot_assign_conversation(
    settings: dict,
    conversation_id: int | str,
    assignee_id: int | None = None,
    team_id: int | None = None,
) -> dict:
    account_id = str(settings.get("account_id") or "").strip()
    payload: dict = {}
    if assignee_id is not None:
        payload["assignee_id"] = int(assignee_id)
    if team_id is not None:
        payload["team_id"] = int(team_id)
    return await _chatwoot_request(
        settings,
        "POST",
        f"/api/v1/accounts/{account_id}/conversations/{conversation_id}/assignments",
        payload=payload,
    )


async def _post_outbound_webhook(url: str, payload: dict, headers: dict | None = None) -> dict:
    if not url:
        raise RuntimeError("webhook url is required")
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(url, json=payload, headers=headers or {})
    body = {}
    try:
        body = resp.json()
    except Exception:
        body = {"raw": (resp.text or "")[:400]}
    return {"status_code": resp.status_code, "ok": 200 <= resp.status_code < 300, "body": body}


async def _dispatch_message_node(flow: dict, user_id: str, node: dict, contact: dict, event: dict, runtime: dict) -> dict:
    cfg = node.get("config") if isinstance(node.get("config"), dict) else {}
    template = str(cfg.get("template") or cfg.get("message") or "Message")
    rendered = _render_with_contact_vars(template, contact)
    channel = str(node.get("channel") or cfg.get("channel") or "").strip().lower()
    provider = str(cfg.get("provider") or "").strip().lower() or channel

    # Email channel
    if provider in ("email", "sendgrid", "smtp"):
        to_email = str(cfg.get("to_email") or contact.get("email") or "").strip()
        if not to_email:
            return {"ok": False, "provider": "email", "reason": "no_email_address", "content": rendered}
        subject = str(cfg.get("subject") or "Message from HireAgent").strip()
        html_body = str(cfg.get("html_body") or "").strip() or None
        result = await _send_email(to_email, subject, rendered, html_body)
        result["content"] = rendered
        return result

    # WhatsApp channel
    if provider in ("whatsapp", "whatsapp_business", "wa"):
        to_number = str(cfg.get("to_number") or contact.get("phone") or contact.get("contact_number") or "").strip()
        if not to_number:
            return {"ok": False, "provider": "whatsapp", "reason": "no_phone_number", "content": rendered}
        template_name = str(cfg.get("template_name") or "").strip() or None
        result = await _send_whatsapp(to_number, rendered, template_name)
        result["content"] = rendered
        return result

    # SMS channel
    if provider in ("sms", "plivo", "plivo_sms", "twilio"):
        to_number = str(cfg.get("to_number") or contact.get("phone") or contact.get("contact_number") or "").strip()
        if not to_number:
            return {"ok": False, "provider": "sms", "reason": "no_phone_number", "content": rendered}
        result = await _send_sms(to_number, rendered)
        result["content"] = rendered
        return result

    # Telegram channel
    if provider in ("telegram", "tg"):
        chat_id = str(cfg.get("chat_id") or contact.get("telegram_id") or contact.get("chat_id") or "").strip()
        if not chat_id:
            return {"ok": False, "provider": "telegram", "reason": "no_chat_id", "content": rendered}
        result = await _send_telegram(chat_id, rendered)
        result["content"] = rendered
        return result

    # Chatwoot fallback (existing behavior)
    settings = await _resolve_chatwoot_settings(user_id)
    if settings.get("configured"):
        conversation = await _chatwoot_find_or_create_conversation(settings, contact, runtime)
        conv_id = conversation.get("id")
        msg = await _chatwoot_send_message(settings, conv_id, rendered)
        return {"ok": True, "provider": "chatwoot", "conversation_id": conv_id, "message_id": msg.get("id"), "content": rendered}

    return {"ok": False, "provider": provider or "unknown", "reason": "unsupported_or_unconfigured_channel", "content": rendered}


async def _execute_action_node(flow: dict, user_id: str, node: dict, contact: dict, event: dict, runtime: dict) -> dict:
    cfg = node.get("config") if isinstance(node.get("config"), dict) else {}
    action = str(cfg.get("action") or "").strip().lower()
    resolved_action = "chatwoot_handoff" if action in ("chatwoot_handoff", "inbox_handoff", "human_handoff") else action
    if resolved_action == "chatwoot_handoff":
        settings = await _resolve_chatwoot_settings(user_id)
        if not settings.get("configured"):
            return {"ok": False, "action": action, "reason": "chatwoot_not_configured"}
        conversation = await _chatwoot_find_or_create_conversation(settings, contact, runtime)
        conv_id = conversation.get("id")
        assignee_raw = cfg.get("assignee_id")
        team_raw = cfg.get("team_id")
        assignee_id = int(assignee_raw) if str(assignee_raw or "").strip().isdigit() else None
        team_id = int(team_raw) if str(team_raw or "").strip().isdigit() else None
        assignment = await _chatwoot_assign_conversation(settings, conv_id, assignee_id=assignee_id, team_id=team_id)
        return {"ok": True, "action": action, "conversation_id": conv_id, "assignment": assignment}
    if resolved_action in ("activepieces_webhook", "webhook", "orchestrator_webhook", "external_webhook"):
        url = str(cfg.get("webhook_url") or flow.get("settings", {}).get("action_webhook_url") or "").strip()
        if not url:
            return {"ok": False, "action": action, "reason": "webhook_url_missing"}
        posted = await _post_outbound_webhook(
            url,
            {
                "flow_id": flow.get("id"),
                "flow_name": flow.get("name"),
                "node_id": node.get("id"),
                "action": resolved_action,
                "contact": contact,
                "event": event,
                "config": cfg,
            },
        )
        return {"ok": bool(posted.get("ok")), "action": action, "status_code": posted.get("status_code"), "response": posted.get("body")}
    return {"ok": True, "action": action or "noop"}


async def _execute_live_journey_flow(flow: dict, user_id: str, contact: dict, event: dict) -> dict:
    contact = contact or {}
    event = event or {}
    nodes = flow.get("nodes") or []
    edges = flow.get("edges") or []
    node_by_id = {str(n.get("id") or ""): n for n in nodes}
    edge_by_source: dict[str, list[dict]] = {}
    for edge in edges:
        edge_by_source.setdefault(str(edge.get("source") or ""), []).append(edge)

    trigger_nodes = [n for n in nodes if str(n.get("type") or "").lower() == "trigger"]
    start_nodes = trigger_nodes if trigger_nodes else nodes[:1]
    queue: list[tuple[dict, int]] = [(n, 0) for n in start_nodes]
    visit_count: dict[str, int] = {}
    context = {**contact, **event}
    runtime: dict = {}
    steps: list[dict] = []
    failure_count = 0

    while queue and len(steps) < 80:
        node, depth = queue.pop(0)
        node_id = str(node.get("id") or "")
        if not node_id:
            continue
        visit_count[node_id] = visit_count.get(node_id, 0) + 1
        if visit_count[node_id] > 3:
            continue
        ntype = str(node.get("type") or "message").lower()
        title = str(node.get("title") or ntype.title())
        cfg = node.get("config") if isinstance(node.get("config"), dict) else {}
        step: dict = {
            "node_id": node_id,
            "type": ntype,
            "title": title,
            "channel": str(node.get("channel") or ""),
            "depth": depth,
            "status": "completed",
        }
        condition_result = None
        try:
            if ntype == "delay":
                wait_minutes = float(cfg.get("minutes") or cfg.get("delay_minutes") or 0)
                wait_seconds = max(0.0, wait_minutes * 0.05)
                if wait_seconds > 0:
                    await asyncio.sleep(min(wait_seconds, 3.0))
                step["detail"] = f"Waited {wait_minutes:g} minute(s)"
                step["wait_minutes"] = wait_minutes
            elif ntype == "condition":
                rule = str(cfg.get("rule") or "").strip()
                condition_result = _safe_eval_rule(rule, context) if rule else False
                step["detail"] = rule or "Evaluate condition"
                step["result"] = condition_result
            elif ntype == "message":
                delivery = await _dispatch_message_node(flow, user_id, node, contact, event, runtime)
                step["detail"] = str(cfg.get("template") or "Send message")
                step["delivery"] = delivery
                if not delivery.get("ok"):
                    step["status"] = "failed"
                    failure_count += 1
            elif ntype == "action":
                action_result = await _execute_action_node(flow, user_id, node, contact, event, runtime)
                step["detail"] = str(cfg.get("action") or "Run action")
                step["action_result"] = action_result
                if not action_result.get("ok"):
                    step["status"] = "failed"
                    failure_count += 1
            elif ntype == "goal":
                step["detail"] = str(cfg.get("goal_event") or "Goal reached")
            elif ntype == "trigger":
                step["detail"] = f"Event: {cfg.get('event') or flow.get('trigger_type') or 'manual'}"
            else:
                step["detail"] = "Execute step"
        except Exception as exc:
            step["status"] = "failed"
            step["error"] = str(exc)[:400]
            failure_count += 1
        steps.append(step)

        for next_edge in edge_by_source.get(node_id, []):
            target_id = str(next_edge.get("target") or "")
            if not target_id:
                continue
            allow = True
            edge_condition = str(next_edge.get("condition") or "").strip()
            if edge_condition:
                normalized = edge_condition.lower()
                if normalized in ("true", "yes", "1"):
                    allow = True
                elif normalized in ("false", "no", "0"):
                    allow = False
                else:
                    allow = _safe_eval_rule(edge_condition, context)
            elif ntype == "condition" and condition_result is not None:
                allow = bool(condition_result)
            if not allow:
                continue
            target_node = node_by_id.get(target_id)
            if target_node:
                queue.append((target_node, depth + 1))

    status = "completed" if failure_count == 0 else ("failed" if failure_count == len(steps) else "partial")
    return {
        "flow_id": flow.get("id"),
        "flow_name": flow.get("name"),
        "run_mode": "live",
        "channels": sorted({str(n.get("channel") or "").lower() for n in nodes if n.get("channel")}),
        "contact": contact,
        "event": event,
        "steps": steps,
        "failures": failure_count,
        "status": status,
        "runtime": {
            "conversation_id": runtime.get("conversation_id"),
            "contact_id": runtime.get("contact_id"),
            "source_id": runtime.get("source_id"),
        },
    }


def _default_flow_graph() -> tuple[list[dict], list[dict]]:
    nodes = [
        {"id": "trigger_1", "type": "trigger", "title": "Trigger", "channel": "whatsapp", "config": {"event": "manual_start"}},
        {"id": "message_1", "type": "message", "title": "First Message", "channel": "whatsapp", "config": {"template": "Welcome to this journey."}},
        {"id": "goal_1", "type": "goal", "title": "Goal", "channel": "whatsapp", "config": {"goal_event": "conversion"}},
    ]
    edges = [
        {"id": "e1", "source": "trigger_1", "target": "message_1", "condition": ""},
        {"id": "e2", "source": "message_1", "target": "goal_1", "condition": ""},
    ]
    return nodes, edges


def _coerce_flow_nodes(nodes: list[dict] | None) -> list[dict]:
    out: list[dict] = []
    for i, node in enumerate(nodes or []):
        node_id = str(node.get("id") or f"node_{i+1}")
        node_type = str(node.get("type") or "message").strip().lower() or "message"
        title = str(node.get("title") or node_type.title()).strip() or node_type.title()
        channel = str(node.get("channel") or "whatsapp").strip().lower() or "whatsapp"
        config = node.get("config")
        if not isinstance(config, dict):
            config = {}
        out.append(
            {
                "id": node_id,
                "type": node_type,
                "title": title,
                "channel": channel,
                "config": config,
            }
        )
    return out


def _coerce_flow_edges(edges: list[dict] | None, nodes: list[dict]) -> list[dict]:
    node_ids = {n.get("id") for n in nodes}
    out: list[dict] = []
    for i, edge in enumerate(edges or []):
        src = str(edge.get("source") or "").strip()
        tgt = str(edge.get("target") or "").strip()
        if not src or not tgt or src not in node_ids or tgt not in node_ids:
            continue
        out.append(
            {
                "id": str(edge.get("id") or f"edge_{i+1}"),
                "source": src,
                "target": tgt,
                "condition": str(edge.get("condition") or "").strip(),
            }
        )
    return out


def _render_with_contact_vars(template: str, contact: dict) -> str:
    if not template:
        return ""
    out = template
    for key, value in (contact or {}).items():
        out = out.replace(f"{{{key}}}", str(value))
    return out


def _safe_eval_rule(rule: str, context: dict) -> bool:
    expr = str(rule or "").strip()
    if not expr:
        return True
    try:
        result = eval(expr, {"__builtins__": {}}, dict(context))
        return bool(result)
    except Exception:
        return False


def _simulate_journey_flow(
    flow: dict,
    contact: dict | None = None,
    event: dict | None = None,
    run_mode: str = "test",
) -> dict:
    contact = contact or {}
    event = event or {}
    nodes = flow.get("nodes") or []
    edges = flow.get("edges") or []
    channels = sorted({str(n.get("channel") or "").lower() for n in nodes if n.get("channel")})
    node_by_id = {str(n.get("id") or ""): n for n in nodes}
    edge_by_source: dict[str, list[dict]] = {}
    for edge in edges:
        edge_by_source.setdefault(str(edge.get("source") or ""), []).append(edge)

    trigger_nodes = [n for n in nodes if str(n.get("type") or "").lower() == "trigger"]
    start_nodes = trigger_nodes if trigger_nodes else nodes[:1]
    visit_count: dict[str, int] = {}
    queue: list[tuple[dict, int]] = [(n, 0) for n in start_nodes]
    steps: list[dict] = []
    context = {**contact, **event}

    while queue and len(steps) < 40:
        node, depth = queue.pop(0)
        node_id = str(node.get("id") or "")
        if not node_id:
            continue
        visit_count[node_id] = visit_count.get(node_id, 0) + 1
        if visit_count[node_id] > 3:
            continue

        ntype = str(node.get("type") or "message").lower()
        title = str(node.get("title") or ntype.title())
        cfg = node.get("config") if isinstance(node.get("config"), dict) else {}

        condition_result = None
        wait_minutes = 0.0
        detail = ""
        if ntype == "trigger":
            detail = f"Event: {cfg.get('event') or flow.get('trigger_type') or 'manual'}"
        elif ntype == "message":
            detail = _render_with_contact_vars(str(cfg.get("template") or "Send message"), contact)
        elif ntype == "delay":
            mins = cfg.get("minutes") or cfg.get("delay_minutes") or 0
            try:
                wait_minutes = float(mins or 0)
            except Exception:
                wait_minutes = 0.0
            detail = f"Wait {wait_minutes:g} minute(s)"
        elif ntype == "condition":
            rule = str(cfg.get("rule") or "").strip()
            condition_result = _safe_eval_rule(rule, context) if rule else False
            detail = f"{rule or 'Evaluate condition'} => {condition_result}"
        elif ntype == "action":
            detail = str(cfg.get("action") or "Run action")
        elif ntype == "goal":
            detail = str(cfg.get("goal_event") or "Goal reached")
        else:
            detail = "Execute step"

        steps.append(
            {
                "node_id": node_id,
                "type": ntype,
                "title": title,
                "channel": str(node.get("channel") or ""),
                "detail": detail,
                "depth": depth,
                "result": condition_result,
                "wait_minutes": wait_minutes,
            }
        )

        for next_edge in edge_by_source.get(node_id, []):
            target_id = str(next_edge.get("target") or "")
            if not target_id:
                continue
            allow = True
            edge_condition = str(next_edge.get("condition") or "").strip()
            if edge_condition:
                normalized = edge_condition.lower()
                if normalized in ("true", "yes", "1"):
                    allow = True
                elif normalized in ("false", "no", "0"):
                    allow = False
                else:
                    allow = _safe_eval_rule(edge_condition, context)
            elif ntype == "condition" and condition_result is not None:
                allow = bool(condition_result)
            if not allow:
                continue
            target_node = node_by_id.get(target_id)
            if target_node:
                queue.append((target_node, depth + 1))

    return {
        "flow_id": flow.get("id"),
        "flow_name": flow.get("name"),
        "run_mode": run_mode,
        "channels": channels,
        "event": event,
        "contact": contact,
        "steps": steps,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "estimated_duration_minutes": max(1, len(steps) * 2),
    }


async def _dispatch_activepieces_runtime(flow: dict, user_id: str, contact: dict, event: dict) -> dict:
    settings = await _resolve_activepieces_settings(user_id)
    flow_settings = flow.get("settings") if isinstance(flow.get("settings"), dict) else {}
    trigger_url = str(flow_settings.get("activepieces_trigger_url") or "").strip()
    if not trigger_url:
        return {"attempted": False, "ok": False, "reason": "activepieces_trigger_url_missing"}
    if not settings.get("configured"):
        return {"attempted": False, "ok": False, "reason": "activepieces_not_configured"}
    headers = {}
    trigger_secret = str(flow_settings.get("activepieces_trigger_secret") or "").strip()
    if trigger_secret:
        headers["x-trigger-secret"] = trigger_secret
    try:
        posted = await _post_outbound_webhook(
            trigger_url,
            {
                "flow_id": flow.get("id"),
                "flow_name": flow.get("name"),
                "contact": contact or {},
                "event": event or {},
                "source": "hireagent",
            },
            headers=headers,
        )
        return {"attempted": True, "ok": bool(posted.get("ok")), "status_code": posted.get("status_code"), "response": posted.get("body")}
    except Exception as exc:
        return {"attempted": True, "ok": False, "error": str(exc)[:400]}


async def _execute_local_flow_run(run_id: str, flow: dict, user_id: str, run_mode: str, contact: dict, event: dict):
    started_at = datetime.now(timezone.utc).isoformat()
    await asyncio.to_thread(
        database.update_journey_flow_run,
        run_id,
        user_id,
        {"status": "running", "started_at": started_at},
    )
    try:
        flow_settings = flow.get("settings") if isinstance(flow.get("settings"), dict) else {}
        runtime_mode = str(flow_settings.get("runtime") or "local").strip().lower()
        if runtime_mode == "external":
            runtime_mode = "activepieces"
        elif runtime_mode == "external_only":
            runtime_mode = "activepieces_only"
        activepieces_dispatch = None
        if run_mode == "live":
            activepieces_dispatch = await _dispatch_activepieces_runtime(flow, user_id, contact, event)
        if run_mode == "live" and runtime_mode in ("activepieces", "activepieces_only"):
            status = "completed" if activepieces_dispatch and activepieces_dispatch.get("ok") else "failed"
            summary = {
                "flow_id": flow.get("id"),
                "flow_name": flow.get("name"),
                "run_mode": run_mode,
                "status": status,
                "steps": [],
                "runtime": {"activepieces_dispatch": activepieces_dispatch},
            }
        elif run_mode == "live":
            summary = await _execute_live_journey_flow(flow, user_id, contact, event)
            summary.setdefault("runtime", {})
            summary["runtime"]["activepieces_dispatch"] = activepieces_dispatch
            status = str(summary.get("status") or "completed").lower()
            if status not in ("completed", "failed", "partial"):
                status = "completed"
        else:
            summary = _simulate_journey_flow(flow, contact, event, run_mode=run_mode)
            status = "completed"
        finished_at = datetime.now(timezone.utc).isoformat()
        await asyncio.to_thread(
            database.update_journey_flow_run,
            run_id,
            user_id,
            {"status": status, "summary": summary, "finished_at": finished_at},
        )
    except Exception as exc:
        failed_at = datetime.now(timezone.utc).isoformat()
        await asyncio.to_thread(
            database.update_journey_flow_run,
            run_id,
            user_id,
            {
                "status": "failed",
                "finished_at": failed_at,
                "summary": {"error": str(exc)[:400], "flow_id": flow.get("id")},
            },
        )


async def _queue_local_flow_run(flow: dict, user_id: str, run_mode: str, contact: dict, event: dict) -> dict:
    run = await asyncio.to_thread(
        database.create_journey_flow_run,
        flow["id"],
        user_id,
        run_mode,
        "local",
        None,
        "queued",
        {"queued": True, "flow_id": flow.get("id"), "run_mode": run_mode},
        None,
        None,
        None,
    )
    run_id = run["id"]
    task = asyncio.create_task(_execute_local_flow_run(run_id, flow, user_id, run_mode, contact, event))
    flow_run_tasks[run_id] = task

    def _clear(_):
        flow_run_tasks.pop(run_id, None)

    task.add_done_callback(_clear)
    return run


@app.get("/api/campaigns/outbound-numbers")
async def list_outbound_numbers(request: Request):
    await require_manager(request)
    return {"numbers": get_available_outbound_numbers()}


@app.post("/api/campaigns/upload")
async def create_campaign_upload(request: Request):
    user = await require_manager(request)

    form = await request.form()
    upload = form.get("file")
    if not upload or not hasattr(upload, "filename"):
        raise HTTPException(status_code=400, detail="CSV file is required")

    agent_id = str(form.get("agent_id") or "").strip()
    if not agent_id:
        raise HTTPException(status_code=400, detail="agent_id is required")
    agent = await asyncio.to_thread(database.get_agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    campaign_name = str(form.get("campaign_name") or "").strip() or f"Campaign {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}"
    execute_mode = str(form.get("execute_mode") or "now").strip().lower()
    if execute_mode not in ("now", "schedule"):
        raise HTTPException(status_code=400, detail="execute_mode must be 'now' or 'schedule'")

    scheduled_for_raw = str(form.get("scheduled_for") or "").strip() or None
    scheduled_dt = _parse_schedule_datetime(scheduled_for_raw) if scheduled_for_raw else None
    if scheduled_for_raw and not scheduled_dt:
        raise HTTPException(status_code=400, detail="scheduled_for must be a valid ISO datetime")
    if execute_mode == "schedule" and not scheduled_dt:
        raise HTTPException(status_code=400, detail="scheduled_for is required for scheduled campaigns")

    from_number = str(form.get("from_number") or "").strip() or None
    allowed_numbers = get_available_outbound_numbers()
    if from_number and allowed_numbers and from_number not in allowed_numbers:
        raise HTTPException(status_code=400, detail="Invalid from_number")
    if not from_number and allowed_numbers:
        from_number = allowed_numbers[0]

    failure_webhook_url = str(form.get("failure_webhook_url") or "").strip() or None

    raw_bytes = await upload.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty CSV file")
    try:
        csv_text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        csv_text = raw_bytes.decode("latin-1")

    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise HTTPException(status_code=400, detail="CSV header row is required")

    columns = [str(c or "").strip() for c in reader.fieldnames]
    column_set = {c for c in columns if c}
    if "contact_number" not in column_set:
        raise HTTPException(status_code=400, detail="CSV must include a contact_number column")

    required_vars = sorted(
        _extract_dynamic_vars(agent.get("system_prompt", "")) |
        _extract_dynamic_vars(agent.get("welcome_message", ""))
    )
    missing = [v for v in required_vars if v not in column_set]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"CSV missing required variable columns: {', '.join(missing)}",
        )

    contacts: list[dict] = []
    for row in reader:
        normalized = {str(k or "").strip(): str(v or "").strip() for k, v in row.items()}
        number = normalized.get("contact_number", "").strip()
        if not number:
            continue
        # Excel often saves phone numbers in scientific notation (e.g. 9.16E+12).
        # Convert back to integer string before storing.
        if "e" in number.lower() and "+" in number.lower():
            try:
                number = str(int(float(number)))
            except (ValueError, OverflowError):
                pass
        variables = {k: v for k, v in normalized.items() if k and k != "contact_number" and v != ""}
        contacts.append({"contact_number": number, "variables": variables})

    if not contacts:
        raise HTTPException(status_code=400, detail="No valid contact_number rows found in CSV")

    now = datetime.now(timezone.utc)
    campaign = await asyncio.to_thread(
        database.create_campaign,
        {
            "user_id": user["id"],
            "name": campaign_name,
            "agent_id": agent_id,
            "from_number": from_number,
            "failure_webhook_url": failure_webhook_url,
            "status": "running" if execute_mode == "now" else "scheduled",
            "schedule_at": (scheduled_dt or now).isoformat(),
            "csv_columns": columns,
        },
        contacts,
    )
    return {"campaign": campaign, "contacts_uploaded": len(contacts)}


@app.get("/api/campaigns")
async def list_campaigns(request: Request, limit: int = 100):
    user = await require_manager(request)
    return await asyncio.to_thread(database.list_campaigns, user["id"], limit)


@app.get("/api/campaigns/{campaign_id}")
async def campaign_detail(campaign_id: str, request: Request):
    user = await require_manager(request)
    campaign = await asyncio.to_thread(database.get_campaign, campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    return campaign


@app.get("/api/campaigns/{campaign_id}/contacts")
async def campaign_contacts(campaign_id: str, request: Request, limit: int = 500):
    user = await require_manager(request)
    campaign = await asyncio.to_thread(database.get_campaign, campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    return await asyncio.to_thread(database.list_campaign_contacts, campaign_id, limit)


@app.delete("/api/campaigns/{campaign_id}")
async def delete_campaign(campaign_id: str, request: Request):
    user = await require_manager(request)
    campaign = await asyncio.to_thread(database.get_campaign, campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    if campaign.get("status") == "running":
        raise HTTPException(status_code=400, detail="Cannot delete a running campaign — wait for it to complete or fail")
    deleted = await asyncio.to_thread(database.delete_campaign, campaign_id)
    return {"ok": deleted, "campaign_id": campaign_id}


@app.get("/api/campaigns/{campaign_id}/export")
async def export_campaign_csv(campaign_id: str, request: Request):
    from fastapi.responses import StreamingResponse
    import csv, io
    user = await require_manager(request)
    campaign = await asyncio.to_thread(database.get_campaign, campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    contacts = await asyncio.to_thread(database.export_campaign_contacts, campaign_id)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["contact_number", "status", "last_error", "attempted_at", "provider_call_id"])
    for c in contacts:
        writer.writerow([
            c.get("contact_number", ""),
            c.get("status", ""),
            c.get("last_error", "") or "",
            c.get("attempted_at", "") or "",
            c.get("provider_call_id", "") or "",
        ])
    output.seek(0)
    safe_name = (campaign.get("name") or campaign_id).replace(" ", "_")
    filename = f"campaign_{safe_name}_results.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/campaigns/{campaign_id}/execute")
async def execute_campaign_now(campaign_id: str, request: Request):
    user = await require_manager(request)
    campaign = await asyncio.to_thread(database.get_campaign, campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized")
    await asyncio.to_thread(database.set_campaign_run_now, campaign_id)
    return {"ok": True, "campaign_id": campaign_id, "status": "running"}


async def _process_single_campaign(campaign: dict):
    if campaign.get("status") == "scheduled":
        await asyncio.to_thread(database.set_campaign_running, campaign["id"])
    while True:
        contact = await asyncio.to_thread(database.claim_next_campaign_contact, campaign["id"])
        if not contact:
            break
        try:
            call_info = await initiate_livekit_sip_call(
                recipient_phone_number=contact["contact_number"],
                agent_id=campaign["agent_id"],
                from_number=campaign.get("from_number"),
                campaign_id=campaign["id"],
                campaign_contact_id=contact["id"],
            )
            await asyncio.to_thread(
                database.update_campaign_contact_result,
                contact["id"],
                "dialed",
                call_info.get("provider_id"),
                json.dumps(call_info.get("raw"), default=str),
                None,
            )
        except Exception as e:
            err = str(e)
            await asyncio.to_thread(
                database.update_campaign_contact_result,
                contact["id"],
                "failed",
                None,
                None,
                err[:250],
            )
            contact = await asyncio.to_thread(database.get_campaign_contact, contact["id"])
            if contact:
                await _send_campaign_failure(campaign, contact, "call_initiation_failed", {"error": err})
        await asyncio.to_thread(database.recount_campaign, campaign["id"])
        await asyncio.sleep(0.15)

    refreshed = await asyncio.to_thread(database.get_campaign, campaign["id"])
    if refreshed and refreshed.get("status") == "running":
        total = int(refreshed.get("total_contacts") or 0)
        processed = int(refreshed.get("processed_contacts") or 0)
        if processed >= total:
            await asyncio.to_thread(database.set_campaign_completed, campaign["id"])


async def process_due_campaigns_once():
    campaigns = await asyncio.to_thread(database.get_due_campaigns)
    for campaign in campaigns:
        if not _campaign_is_due(campaign):
            continue
        try:
            await _process_single_campaign(campaign)
        except Exception as e:
            logging.error(f"[Campaign] Processing failed for {campaign.get('id')}: {e}")
            await asyncio.to_thread(database.set_campaign_failed, campaign["id"], str(e)[:250])


async def campaign_scheduler_loop():
    while True:
        try:
            await process_due_campaigns_once()
        except Exception as e:
            logging.error(f"[Campaign] Scheduler error: {e}")
        await asyncio.sleep(5)


# ─── Flow Builder Endpoints ──────────────────────────────────────

@app.get("/api/flows/integration/activepieces")
async def get_activepieces_integration(request: Request):
    user = await require_full_dashboard_access(request)
    settings = await _resolve_activepieces_settings(user["id"])
    return _public_activepieces_settings(settings)


@app.put("/api/flows/integration/activepieces")
async def upsert_activepieces_integration(body: ActivepiecesSettingsRequest, request: Request):
    user = await require_full_dashboard_access(request)
    existing = await asyncio.to_thread(database.get_activepieces_settings, user["id"]) or {}
    updates: dict = {}
    if body.base_url is not None:
        updates["base_url"] = str(body.base_url).strip().rstrip("/")
    if body.project_id is not None:
        updates["project_id"] = str(body.project_id).strip()
    if body.folder_id is not None:
        updates["folder_id"] = str(body.folder_id).strip()
    if body.api_key is not None:
        updates["api_key"] = str(body.api_key).strip()
    if body.is_enabled is not None:
        updates["is_enabled"] = bool(body.is_enabled)
    elif not existing and updates:
        updates["is_enabled"] = True
    await asyncio.to_thread(database.upsert_activepieces_settings, user["id"], updates)
    resolved = await _resolve_activepieces_settings(user["id"])
    return _public_activepieces_settings(resolved)


@app.post("/api/flows/integration/activepieces/test")
async def test_activepieces_integration(request: Request):
    user = await require_full_dashboard_access(request)
    settings = await _resolve_activepieces_settings(user["id"])
    if not settings.get("configured"):
        return {"ok": False, "error": "Activepieces is not configured", "settings": _public_activepieces_settings(settings)}
    try:
        data = await _activepieces_request(
            settings,
            "GET",
            "/v1/flows",
            params={"projectId": settings.get("project_id"), "limit": 1},
        )
        return {"ok": True, "settings": _public_activepieces_settings(settings), "sample": data}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:400], "settings": _public_activepieces_settings(settings)}


@app.get("/api/flows/integration/chatwoot")
async def get_chatwoot_integration(request: Request):
    user = await require_full_dashboard_access(request)
    settings = await _resolve_chatwoot_settings(user["id"])
    return _public_chatwoot_settings(settings)


@app.put("/api/flows/integration/chatwoot")
async def upsert_chatwoot_integration(body: ChatwootSettingsRequest, request: Request):
    user = await require_full_dashboard_access(request)
    existing = await asyncio.to_thread(database.get_chatwoot_settings, user["id"]) or {}
    updates: dict = {}
    if body.base_url is not None:
        updates["base_url"] = str(body.base_url).strip().rstrip("/")
    if body.account_id is not None:
        updates["account_id"] = str(body.account_id).strip()
    if body.inbox_id is not None:
        updates["inbox_id"] = str(body.inbox_id).strip()
    if body.api_access_token is not None:
        updates["api_access_token"] = str(body.api_access_token).strip()
    if body.is_enabled is not None:
        updates["is_enabled"] = bool(body.is_enabled)
    elif not existing and updates:
        updates["is_enabled"] = True
    await asyncio.to_thread(database.upsert_chatwoot_settings, user["id"], updates)
    resolved = await _resolve_chatwoot_settings(user["id"])
    return _public_chatwoot_settings(resolved)


@app.post("/api/flows/integration/chatwoot/test")
async def test_chatwoot_integration(request: Request):
    user = await require_full_dashboard_access(request)
    settings = await _resolve_chatwoot_settings(user["id"])
    if not settings.get("configured"):
        return {"ok": False, "error": "Chatwoot is not configured", "settings": _public_chatwoot_settings(settings)}
    try:
        account_id = str(settings.get("account_id") or "").strip()
        data = await _chatwoot_request(
            settings,
            "GET",
            f"/api/v1/accounts/{account_id}/conversations",
            params={"page": 1},
        )
        return {"ok": True, "settings": _public_chatwoot_settings(settings), "sample": data}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:400], "settings": _public_chatwoot_settings(settings)}


@app.get("/api/flows/templates")
async def list_flow_templates(request: Request, include_inactive: bool = False):
    actor = await require_full_dashboard_access(request)
    if include_inactive and normalize_role(actor.get("role")) != ROLE_SUPERADMIN:
        raise HTTPException(status_code=403, detail="Superadmin required for inactive templates")
    return await asyncio.to_thread(database.list_flow_templates, not include_inactive)


@app.get("/api/flows")
async def list_flows(request: Request, limit: int = 200):
    user = await require_full_dashboard_access(request)
    return await asyncio.to_thread(database.list_journey_flows, user["id"], limit)


@app.post("/api/flows")
async def create_flow(body: JourneyFlowCreateRequest, request: Request):
    user = await require_full_dashboard_access(request)
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")

    nodes = body.nodes or []
    edges = body.edges or []
    if body.template_id and (not nodes):
        template = await asyncio.to_thread(database.get_flow_template, body.template_id)
        if template:
            nodes = template.get("nodes") or []
            edges = template.get("edges") or []
    if not nodes:
        nodes, edges = _default_flow_graph()

    nodes = _coerce_flow_nodes(nodes)
    edges = _coerce_flow_edges(edges, nodes)

    flow = await asyncio.to_thread(
        database.create_journey_flow,
        {
            "user_id": user["id"],
            "name": name,
            "description": body.description,
            "status": body.status if body.status in ("draft", "published", "paused", "archived") else "draft",
            "template_id": body.template_id,
            "entry_channel": (body.entry_channel or "whatsapp").lower(),
            "trigger_type": (body.trigger_type or "manual").lower(),
            "trigger_config": body.trigger_config or {},
            "nodes": nodes,
            "edges": edges,
            "settings": body.settings or {},
            "metrics": {},
        },
    )
    return flow


@app.get("/api/flows/{flow_id}")
async def flow_detail(flow_id: str, request: Request):
    user = await require_full_dashboard_access(request)
    flow = await asyncio.to_thread(database.get_journey_flow, flow_id, user["id"])
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    return flow


@app.put("/api/flows/{flow_id}")
async def update_flow(flow_id: str, body: JourneyFlowUpdateRequest, request: Request):
    user = await require_full_dashboard_access(request)
    updates = body.model_dump(exclude_none=True)
    if "status" in updates:
        status = str(updates.get("status") or "").lower()
        if status not in ("draft", "published", "paused", "archived"):
            raise HTTPException(status_code=400, detail="Invalid status")
        updates["status"] = status
    if "entry_channel" in updates:
        updates["entry_channel"] = str(updates["entry_channel"]).lower()
    if "trigger_type" in updates:
        updates["trigger_type"] = str(updates["trigger_type"]).lower()
    if "nodes" in updates:
        updates["nodes"] = _coerce_flow_nodes(updates.get("nodes"))
    if "edges" in updates:
        nodes_for_edges = updates.get("nodes")
        if not nodes_for_edges:
            existing = await asyncio.to_thread(database.get_journey_flow, flow_id, user["id"])
            nodes_for_edges = existing.get("nodes") if existing else []
        updates["edges"] = _coerce_flow_edges(updates.get("edges"), nodes_for_edges or [])

    flow = await asyncio.to_thread(database.update_journey_flow, flow_id, user["id"], updates)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    return flow


@app.post("/api/flows/{flow_id}/publish")
async def publish_flow(flow_id: str, request: Request):
    user = await require_full_dashboard_access(request)
    flow = await asyncio.to_thread(database.publish_journey_flow, flow_id, user["id"])
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    sync_result = await _sync_flow_to_activepieces(flow, user["id"])
    refreshed = await asyncio.to_thread(database.get_journey_flow, flow_id, user["id"])
    return {"ok": True, "flow": refreshed or flow, "integration": sync_result}


@app.post("/api/flows/{flow_id}/duplicate")
async def duplicate_flow(flow_id: str, request: Request):
    user = await require_full_dashboard_access(request)
    clone = await asyncio.to_thread(database.duplicate_journey_flow, flow_id, user["id"])
    if not clone:
        raise HTTPException(status_code=404, detail="Flow not found")
    return {"ok": True, "flow": clone}


@app.post("/api/flows/{flow_id}/simulate")
async def simulate_flow(flow_id: str, body: JourneyFlowSimulateRequest, request: Request):
    user = await require_full_dashboard_access(request)
    flow = await asyncio.to_thread(database.get_journey_flow, flow_id, user["id"])
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    summary = _simulate_journey_flow(flow, body.contact or {}, body.event or {}, run_mode="test")
    run = await asyncio.to_thread(
        database.create_journey_flow_run,
        flow_id,
        user["id"],
        "test",
        "local",
        None,
        "completed",
        summary,
        None,
        datetime.now(timezone.utc).isoformat(),
        datetime.now(timezone.utc).isoformat(),
    )
    return {"ok": True, "simulation": summary, "run": run}


@app.post("/api/flows/{flow_id}/run")
async def run_flow(flow_id: str, body: JourneyFlowRunRequest, request: Request):
    user = await require_full_dashboard_access(request)
    flow = await asyncio.to_thread(database.get_journey_flow, flow_id, user["id"])
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    run_mode = str(body.run_mode or "live").strip().lower()
    if run_mode not in ("live", "test"):
        raise HTTPException(status_code=400, detail="run_mode must be live or test")
    run = await _queue_local_flow_run(flow, user["id"], run_mode, body.contact or {}, body.event or {})
    return {"ok": True, "run": run}


@app.post("/api/flows/events/trigger")
async def trigger_flows_by_event(body: JourneyFlowEventTriggerRequest, request: Request):
    user = await require_full_dashboard_access(request)
    event_type = str(body.event_type or "").strip()
    if not event_type:
        raise HTTPException(status_code=400, detail="event_type is required")
    all_flows = await asyncio.to_thread(database.list_journey_flows, user["id"], 500)
    matched_flows: list[dict] = []
    for flow in all_flows:
        if str(flow.get("status") or "").lower() != "published":
            continue
        trigger_cfg = flow.get("trigger_config") if isinstance(flow.get("trigger_config"), dict) else {}
        trigger_event = str(trigger_cfg.get("event") or flow.get("trigger_type") or "").strip().lower()
        if trigger_event and trigger_event == event_type.lower():
            matched_flows.append(flow)
    queued_runs = []
    for flow in matched_flows:
        event_payload = body.event or {}
        if "type" not in event_payload:
            event_payload = {**event_payload, "type": event_type}
        run = await _queue_local_flow_run(flow, user["id"], "live", body.contact or {}, event_payload)
        queued_runs.append({"flow_id": flow.get("id"), "run_id": run.get("id")})
    return {
        "ok": True,
        "event_type": event_type,
        "matched_flows": len(matched_flows),
        "queued_runs": queued_runs,
    }


@app.post("/api/flows/webhooks/{flow_id}")
async def trigger_flow_via_webhook(flow_id: str, request: Request):
    raw_payload = await request.body()
    try:
        payload = json.loads(raw_payload.decode("utf-8")) if raw_payload else {}
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload must be an object")
    flow = await asyncio.to_thread(database.get_journey_flow, flow_id, None)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    if str(flow.get("status") or "").lower() != "published":
        raise HTTPException(status_code=400, detail="Flow is not published")
    flow_settings = flow.get("settings") if isinstance(flow.get("settings"), dict) else {}
    expected_secret = str(flow_settings.get("webhook_secret") or FLOW_WEBHOOK_SECRET or "").strip()
    provided_secret = str(
        request.headers.get("x-flow-webhook-secret")
        or request.query_params.get("secret")
        or payload.get("secret")
        or ""
    ).strip()
    if not expected_secret or not provided_secret or expected_secret != provided_secret:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")
    contact = payload.get("contact") if isinstance(payload.get("contact"), dict) else {}
    event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
    if isinstance(event, dict) and "type" not in event:
        trigger_cfg = flow.get("trigger_config") if isinstance(flow.get("trigger_config"), dict) else {}
        event = {**event, "type": trigger_cfg.get("event") or flow.get("trigger_type") or "webhook"}
    run = await _queue_local_flow_run(flow, str(flow.get("user_id") or ""), "live", contact, event)
    return {"ok": True, "flow_id": flow.get("id"), "run_id": run.get("id")}


# ── Internal endpoint — called by agent_worker after a web call ends ──────────
# Avoids a circular import (agent_worker importing token_server).
# Protected by FLOW_WEBHOOK_SECRET so it's not publicly accessible.

class _InternalFlowTriggerRequest(BaseModel):
    flow_id: str
    user_id: str
    run_mode: str = "live"
    contact: dict = {}
    event: dict = {}
    secret: str = ""


@app.post("/internal/flow-trigger")
async def internal_flow_trigger(body: _InternalFlowTriggerRequest):
    expected = FLOW_WEBHOOK_SECRET
    if expected and body.secret != expected:
        raise HTTPException(status_code=403, detail="Invalid secret")
    flow = await asyncio.to_thread(database.get_journey_flow, body.flow_id)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    run = await _queue_local_flow_run(flow, body.user_id, body.run_mode, body.contact, body.event)
    return {"ok": True, "run_id": run.get("id")}


@app.post("/api/flows/{flow_id}/sync-runs")
async def sync_external_flow_runs(flow_id: str, request: Request, limit: int = 20):
    user = await require_full_dashboard_access(request)
    flow = await asyncio.to_thread(database.get_journey_flow, flow_id, user["id"])
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    result = await _sync_activepieces_runs(flow, user["id"], limit=limit)
    refreshed = await asyncio.to_thread(database.list_journey_flow_runs, flow_id, user["id"], limit)
    return {"ok": True, "sync": result, "runs": refreshed}


@app.get("/api/flows/{flow_id}/runs")
async def list_flow_runs(flow_id: str, request: Request, limit: int = 20, sync_external: bool = True):
    user = await require_full_dashboard_access(request)
    flow = await asyncio.to_thread(database.get_journey_flow, flow_id, user["id"])
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    if sync_external:
        await _sync_activepieces_runs(flow, user["id"], limit=limit)
    return await asyncio.to_thread(database.list_journey_flow_runs, flow_id, user["id"], limit)


# ─── Channel Test Endpoints ──────────────────────────────────────

@app.post("/api/channels/test/email")
async def test_email_channel(request: Request):
    """Test email sending."""
    await require_full_dashboard_access(request)
    body = await request.json()
    to_email = str(body.get("to_email") or "").strip()
    if not to_email:
        raise HTTPException(status_code=400, detail="to_email is required")
    subject = str(body.get("subject") or "Test Email from HireAgent").strip()
    message = str(body.get("message") or "This is a test email from your HireAgent flow builder.").strip()
    result = await _send_email(to_email, subject, message)
    return result


@app.post("/api/channels/test/whatsapp")
async def test_whatsapp_channel(request: Request):
    """Test WhatsApp sending."""
    await require_full_dashboard_access(request)
    body = await request.json()
    to_number = str(body.get("to_number") or "").strip()
    if not to_number:
        raise HTTPException(status_code=400, detail="to_number is required")
    message = str(body.get("message") or "This is a test message from your HireAgent flow builder.").strip()
    result = await _send_whatsapp(to_number, message)
    return result


@app.post("/api/channels/test/sms")
async def test_sms_channel(request: Request):
    """Test SMS sending."""
    await require_full_dashboard_access(request)
    body = await request.json()
    to_number = str(body.get("to_number") or "").strip()
    if not to_number:
        raise HTTPException(status_code=400, detail="to_number is required")
    message = str(body.get("message") or "This is a test SMS from your HireAgent flow builder.").strip()
    result = await _send_sms(to_number, message)
    return result


@app.post("/api/channels/test/telegram")
async def test_telegram_channel(request: Request):
    """Test Telegram sending."""
    await require_full_dashboard_access(request)
    body = await request.json()
    chat_id = str(body.get("chat_id") or "").strip()
    if not chat_id:
        raise HTTPException(status_code=400, detail="chat_id is required")
    message = str(body.get("message") or "This is a test message from your HireAgent flow builder.").strip()
    result = await _send_telegram(chat_id, message)
    return result


@app.get("/api/channels/status")
async def channels_status(request: Request):
    """Check which channels are configured."""
    await require_full_dashboard_access(request)
    return {
        "email": {
            "configured": bool(os.getenv("SENDGRID_API_KEY") or (os.getenv("SMTP_HOST") and os.getenv("SMTP_USER"))),
            "provider": "sendgrid" if os.getenv("SENDGRID_API_KEY") else ("smtp" if os.getenv("SMTP_HOST") else "none"),
        },
        "whatsapp": {
            "configured": bool(os.getenv("WHATSAPP_PHONE_NUMBER_ID") and os.getenv("WHATSAPP_ACCESS_TOKEN")),
            "provider": "whatsapp_business_api",
        },
        "sms": {
            "configured": bool(os.getenv("PLIVO_AUTH_ID") and os.getenv("PLIVO_PHONE_NUMBER")),
            "provider": "plivo",
        },
        "telegram": {
            "configured": bool(os.getenv("TELEGRAM_BOT_TOKEN")),
            "provider": "telegram_bot_api",
        },
    }


def _billing_cycle_end(interval: str) -> datetime:
    days = 365 if interval == "yearly" else 30
    return datetime.now(timezone.utc) + timedelta(days=days)


@app.get("/api/billing/plans")
async def billing_list_plans(request: Request, include_inactive: bool = False):
    actor = await require_auth(request)
    if include_inactive and not role_is_manager(actor.get("role", ROLE_CLIENT)):
        raise HTTPException(status_code=403, detail="Manager role required")
    return await asyncio.to_thread(database.list_billing_plans, not include_inactive)


@app.post("/api/billing/plans")
async def billing_create_plan(request: Request):
    await require_manager(request)
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    plan_id = (body.get("id") or "").strip().lower()
    if not plan_id:
        plan_id = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not plan_id:
        plan_id = f"plan-{str(uuid.uuid4())[:8]}"
    saved = await asyncio.to_thread(database.upsert_billing_plan, plan_id, body)
    return saved


@app.put("/api/billing/plans/{plan_id}")
async def billing_update_plan(plan_id: str, request: Request):
    await require_manager(request)
    body = await request.json()
    existing = await asyncio.to_thread(database.get_billing_plan, plan_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Plan not found")
    merged = {**existing, **body}
    saved = await asyncio.to_thread(database.upsert_billing_plan, plan_id, merged)
    return saved


@app.get("/api/billing/subscription/me")
async def billing_my_subscription(request: Request):
    user = await require_auth(request)
    sub = await asyncio.to_thread(database.get_user_subscription, user["id"])
    return {"subscription": sub}


@app.get("/api/billing/subscriptions")
async def billing_list_subscriptions(request: Request, limit: int = 200, q: str | None = None):
    actor = await require_manager(request)
    scope = await get_visible_user_scope(actor)
    user_ids = None if scope is None else list(scope)
    return await asyncio.to_thread(database.list_billing_subscriptions, user_ids, limit, q)


@app.post("/api/billing/checkout")
async def billing_checkout(body: BillingCheckoutRequest, request: Request):
    user = await require_auth(request)
    billing_interval = (body.billing_interval or "monthly").strip().lower()
    if billing_interval not in ("monthly", "yearly"):
        raise HTTPException(status_code=400, detail="billing_interval must be monthly or yearly")

    plan = await asyncio.to_thread(database.get_billing_plan, body.plan_id)
    if not plan or not plan.get("is_active", True):
        raise HTTPException(status_code=404, detail="Plan not found")

    amount = int(plan.get("amount_yearly") or 0) if billing_interval == "yearly" else int(plan.get("amount_monthly") or 0)
    currency = plan.get("currency") or BILLING_CURRENCY

    txn = await asyncio.to_thread(
        database.create_billing_transaction,
        user["id"],
        plan["id"],
        billing_interval,
        amount,
        currency,
        {"plan_name": plan.get("name"), "created_by": "checkout"},
    )

    # Free plan activation
    if amount <= 0:
        now = datetime.now(timezone.utc)
        cycle_end = _billing_cycle_end(billing_interval)
        sub = await asyncio.to_thread(
            database.upsert_user_subscription,
            user["id"],
            plan["id"],
            billing_interval,
            "active",
            None,
            now.isoformat(),
            cycle_end.isoformat(),
            False,
            None,
            cycle_end.isoformat(),
        )
        txn = await asyncio.to_thread(
            database.update_billing_transaction,
            txn["id"],
            {"status": "success", "metadata": {"mode": "free", "activated_at": now.isoformat()}},
        )
        await asyncio.to_thread(
            database.create_billing_invoice,
            user["id"],
            sub.get("id") if sub else None,
            txn["id"],
            amount,
            currency,
            "paid",
            now.isoformat(),
            cycle_end.isoformat(),
            None,
            None,
            None,
            None,
            {"mode": "free"},
        )
        return {"ok": True, "mode": "free", "transaction": txn, "subscription": sub}

    razorpay_plan_id = (
        plan.get("razorpay_plan_id_yearly")
        if billing_interval == "yearly"
        else plan.get("razorpay_plan_id_monthly")
    )
    if not razorpay_plan_id:
        await asyncio.to_thread(
            database.update_billing_transaction,
            txn["id"],
            {"status": "failed", "failure_reason": "Missing Razorpay plan id for selected interval"},
        )
        raise HTTPException(status_code=400, detail="Selected plan is not configured for online checkout")

    client = get_razorpay_client()
    try:
        rp_sub = await asyncio.to_thread(
            client.subscription.create,
            {
                "plan_id": razorpay_plan_id,
                "total_count": 120,
                "customer_notify": 1,
                "notes": {
                    "user_id": user["id"],
                    "txn_id": txn["id"],
                    "plan_id": plan["id"],
                    "billing_interval": billing_interval,
                },
            },
        )
    except Exception as exc:
        await asyncio.to_thread(
            database.update_billing_transaction,
            txn["id"],
            {"status": "failed", "failure_reason": str(exc)[:250]},
        )
        raise HTTPException(status_code=502, detail=f"Failed to create Razorpay subscription: {exc}")

    updated_txn = await asyncio.to_thread(
        database.update_billing_transaction,
        txn["id"],
        {
            "razorpay_subscription_id": rp_sub.get("id"),
            "metadata": {"razorpay": rp_sub, "mode": "subscription"},
        },
    )

    return {
        "ok": True,
        "mode": "razorpay",
        "transaction_id": updated_txn["id"],
        "key_id": RAZORPAY_KEY_ID,
        "subscription_id": rp_sub.get("id"),
        "plan_id": plan["id"],
        "plan_name": plan.get("name"),
        "billing_interval": billing_interval,
        "amount": amount,
        "currency": currency,
    }


@app.post("/api/billing/verify-payment")
async def billing_verify_payment(body: BillingVerifyRequest, request: Request):
    user = await require_auth(request)
    txn = await asyncio.to_thread(database.get_billing_transaction, body.transaction_id)
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if txn.get("user_id") != user.get("id"):
        raise HTTPException(status_code=403, detail="Not authorized for this transaction")
    if txn.get("status") != "pending":
        return {"ok": True, "status": txn.get("status"), "transaction": txn}

    if not RAZORPAY_KEY_SECRET:
        raise HTTPException(status_code=503, detail="Razorpay secret is not configured")

    signature_payload = f"{body.razorpay_payment_id}|{body.razorpay_subscription_id}"
    expected_signature = hmac.new(
        RAZORPAY_KEY_SECRET.encode(),
        signature_payload.encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected_signature, body.razorpay_signature):
        await asyncio.to_thread(
            database.update_billing_transaction,
            txn["id"],
            {"status": "failed", "failure_reason": "Invalid signature"},
        )
        raise HTTPException(status_code=400, detail="Invalid payment signature")

    payment_details = None
    try:
        client = get_razorpay_client()
        payment_details = await asyncio.to_thread(client.payment.fetch, body.razorpay_payment_id)
    except Exception as exc:
        logging.warning(f"[Billing] payment.fetch failed for {body.razorpay_payment_id}: {exc}")

    if payment_details:
        p_status = str(payment_details.get("status", "")).lower()
        if p_status and p_status not in ("captured", "authorized", "created"):
            await asyncio.to_thread(
                database.update_billing_transaction,
                txn["id"],
                {"status": "failed", "failure_reason": f"Invalid payment status: {p_status}"},
            )
            raise HTTPException(status_code=400, detail=f"Invalid payment status: {p_status}")

    now = datetime.now(timezone.utc)
    cycle_end = _billing_cycle_end(txn.get("billing_interval", "monthly"))

    updated_txn = await asyncio.to_thread(
        database.update_billing_transaction,
        txn["id"],
        {
            "status": "success",
            "razorpay_payment_id": body.razorpay_payment_id,
            "razorpay_subscription_id": body.razorpay_subscription_id,
            "razorpay_signature": body.razorpay_signature,
            "metadata": {"payment": payment_details or {}},
        },
    )

    sub = await asyncio.to_thread(
        database.upsert_user_subscription,
        user["id"],
        txn["plan_id"],
        txn.get("billing_interval", "monthly"),
        "active",
        body.razorpay_subscription_id,
        now.isoformat(),
        cycle_end.isoformat(),
        False,
        None,
        cycle_end.isoformat(),
    )

    invoice = await asyncio.to_thread(
        database.create_billing_invoice,
        user["id"],
        sub.get("id") if sub else None,
        updated_txn["id"],
        int(updated_txn.get("amount") or 0),
        updated_txn.get("currency") or BILLING_CURRENCY,
        "paid",
        now.isoformat(),
        cycle_end.isoformat(),
        None,
        body.razorpay_payment_id,
        None,
        None,
        {"provider": "razorpay"},
    )

    if payment_details:
        method = payment_details.get("method")
        card = payment_details.get("card") or {}
        vpa = payment_details.get("vpa")
        provider_method_id = card.get("id") or vpa or body.razorpay_payment_id
        brand = card.get("network") or card.get("issuer") or method
        last4 = card.get("last4")
        await asyncio.to_thread(
            database.upsert_payment_method,
            user["id"],
            "razorpay",
            provider_method_id,
            method,
            brand,
            last4,
            True,
            {"raw_method": payment_details.get("method")},
        )

    return {"ok": True, "transaction": updated_txn, "subscription": sub, "invoice": invoice}


@app.post("/api/billing/subscription/cancel")
async def billing_cancel_subscription(request: Request):
    user = await require_auth(request)
    body = await request.json()
    cancel_at_cycle_end = bool(body.get("cancel_at_cycle_end", True))
    sub = await asyncio.to_thread(database.get_user_subscription, user["id"])
    if not sub:
        raise HTTPException(status_code=404, detail="No subscription found")
    if sub.get("status") in ("cancelled", "inactive"):
        return {"ok": True, "subscription": sub}

    cancelled_at = datetime.now(timezone.utc).isoformat()
    next_status = "cancel_requested" if cancel_at_cycle_end else "cancelled"

    rp_sub_id = sub.get("razorpay_subscription_id")
    if rp_sub_id:
        client = get_razorpay_client()
        try:
            await asyncio.to_thread(
                client.subscription.cancel,
                rp_sub_id,
                {"cancel_at_cycle_end": 1 if cancel_at_cycle_end else 0},
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Razorpay cancellation failed: {exc}")

    updated = await asyncio.to_thread(
        database.upsert_user_subscription,
        user["id"],
        sub["plan_id"],
        sub.get("billing_interval") or "monthly",
        next_status,
        rp_sub_id,
        sub.get("current_start"),
        sub.get("current_end"),
        cancel_at_cycle_end,
        cancelled_at if not cancel_at_cycle_end else sub.get("cancelled_at"),
        sub.get("next_renewal_at"),
    )
    return {"ok": True, "subscription": updated}


@app.get("/api/billing/transactions/me")
async def billing_my_transactions(request: Request, limit: int = 100):
    user = await require_auth(request)
    rows = await asyncio.to_thread(database.list_billing_transactions, user["id"], limit)
    return rows


@app.get("/api/billing/invoices/me")
async def billing_my_invoices(request: Request, limit: int = 100):
    user = await require_auth(request)
    rows = await asyncio.to_thread(database.list_billing_invoices, user["id"], limit)
    return rows


@app.get("/api/billing/payment-methods/me")
async def billing_my_payment_methods(request: Request):
    user = await require_auth(request)
    rows = await asyncio.to_thread(database.list_payment_methods, user["id"])
    return rows


@app.get("/api/billing/usage/me")
async def billing_my_usage(request: Request):
    user = await require_auth(request)
    usage = await asyncio.to_thread(database.get_usage_snapshot, user["id"])
    sub = await asyncio.to_thread(database.get_user_subscription, user["id"])
    plan = None
    limits = {}
    monthly_credits = 0
    if sub:
        plan = await asyncio.to_thread(database.get_billing_plan, sub.get("plan_id"))
        limits = sub.get("plan_limits") or (plan.get("limits") if plan else {}) or {}
        monthly_credits = int(sub.get("monthly_credits") or (plan.get("monthly_credits") if plan else 0) or 0)
    metrics = {
        "agents": {"used": usage["agents_used"], "limit": limits.get("max_agents")},
        "calls": {"used": usage["calls_used"], "limit": limits.get("max_calls_per_month")},
        "campaigns": {"used": usage["campaigns_used"], "limit": limits.get("max_campaigns_per_month")},
        "credits": {"used": 0, "limit": monthly_credits},
    }
    return {
        "subscription": sub,
        "plan": plan,
        "cycle_start": usage["cycle_start"],
        "cycle_end": usage["cycle_end"],
        "metrics": metrics,
    }


@app.post("/api/billing/webhooks/razorpay")
async def billing_razorpay_webhook(request: Request):
    body_bytes = await request.body()
    raw_body = body_bytes.decode("utf-8") if body_bytes else ""
    signature = request.headers.get("x-razorpay-signature", "")
    event_id = request.headers.get("x-razorpay-event-id")

    if RAZORPAY_WEBHOOK_SECRET and signature:
        expected = hmac.new(
            RAZORPAY_WEBHOOK_SECRET.encode(),
            body_bytes,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise HTTPException(status_code=400, detail="Invalid webhook signature")

    try:
        event = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid webhook payload")

    event_type = event.get("event")
    webhook_id = await asyncio.to_thread(
        database.save_billing_webhook_event,
        "razorpay",
        event_type,
        event,
        signature,
        False,
        event_id,
    )

    try:
        if event_type == "subscription.activated":
            sub_id = event.get("payload", {}).get("subscription", {}).get("entity", {}).get("id")
            if sub_id:
                await asyncio.to_thread(
                    database.update_subscription_by_razorpay_id,
                    sub_id,
                    {"status": "active"},
                )
        elif event_type == "subscription.cancelled":
            sub_id = event.get("payload", {}).get("subscription", {}).get("entity", {}).get("id")
            if sub_id:
                await asyncio.to_thread(
                    database.update_subscription_by_razorpay_id,
                    sub_id,
                    {"status": "cancelled", "cancelled_at": datetime.now(timezone.utc).isoformat()},
                )
        elif event_type == "subscription.charged":
            sub_id = event.get("payload", {}).get("subscription", {}).get("entity", {}).get("id")
            payment = event.get("payload", {}).get("payment", {}).get("entity", {}) or {}
            if sub_id:
                sub = await asyncio.to_thread(database.get_subscription_by_razorpay_id, sub_id)
                if sub:
                    cycle_end = _billing_cycle_end(sub.get("billing_interval") or "monthly")
                    await asyncio.to_thread(
                        database.create_billing_invoice,
                        sub["user_id"],
                        sub["id"],
                        None,
                        int(payment.get("amount") or 0),
                        str(payment.get("currency") or BILLING_CURRENCY),
                        "paid",
                        datetime.now(timezone.utc).isoformat(),
                        cycle_end.isoformat(),
                        None,
                        payment.get("id"),
                        None,
                        None,
                        {"source": "webhook", "event": event_type},
                    )
        await asyncio.to_thread(database.mark_billing_webhook_processed, webhook_id)
    except Exception as exc:
        logging.error(f"[BillingWebhook] processing failed ({event_type}): {exc}")

    return {"ok": True, "event": event_type}


@app.post("/api/customers")
async def create_customer(request: Request):
    await require_manager(request)
    body = await request.json()
    customer = await asyncio.to_thread(
        database.find_or_create_customer,
        phone=body.get("phone"), email=body.get("email"), name=body.get("name"),
    )
    return customer


@app.get("/api/customers")
async def list_customers(request: Request, q: str | None = None):
    await require_manager(request)
    if q:
        return await asyncio.to_thread(database.search_customers, q)
    return await asyncio.to_thread(database.get_all_customers)


@app.get("/api/customers/{customer_id}")
async def get_customer_detail(customer_id: str, request: Request):
    await require_manager(request)
    c = await asyncio.to_thread(database.get_customer, customer_id)
    if not c:
        raise HTTPException(status_code=404, detail="Customer not found")
    return c


@app.put("/api/customers/{customer_id}")
async def update_customer(customer_id: str, request: Request):
    await require_manager(request)
    body = await request.json()
    c = await asyncio.to_thread(database.update_customer, customer_id, body)
    if not c:
        raise HTTPException(status_code=404, detail="Customer not found")
    return c


@app.delete("/api/customers/{customer_id}")
async def delete_customer(customer_id: str, request: Request):
    await require_manager(request)
    try:
        ok = await asyncio.to_thread(database.delete_customer, customer_id)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Customer has dependent records")
    if not ok:
        raise HTTPException(status_code=404, detail="Customer not found")
    return {"ok": True}


@app.get("/api/conversations")
async def list_conversations(request: Request, customer_id: str | None = None, agent_id: str | None = None):
    await require_manager(request)
    if customer_id:
        return await asyncio.to_thread(database.get_conversations_for_customer, customer_id)
    if agent_id:
        return await asyncio.to_thread(database.get_conversations_for_agent, agent_id)
    return []


@app.get("/api/conversations/{conversation_id}/messages")
async def get_conversation_messages(conversation_id: str, request: Request):
    await require_manager(request)
    return await asyncio.to_thread(database.get_messages, conversation_id)


@app.post("/api/conversations/{conversation_id}/chat")
async def chat_in_conversation(conversation_id: str, request: Request):
    await require_manager(request)
    body = await request.json()
    user_message = body.get("message", "").strip()
    agent_id = body.get("agent_id", "")
    # source can be "chat" (default) or a platform name like "slack", "teams", "discord", etc.
    source = body.get("source", "chat") or "chat"
    if not user_message:
        raise HTTPException(status_code=400, detail="Empty message")

    conv = await asyncio.to_thread(database.get_conversation, conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    agent_config = await asyncio.to_thread(database.get_agent, agent_id or conv["agent_id"])
    if not agent_config:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Save user message with the originating source (platform name or "chat")
    await asyncio.to_thread(
        database.save_message, conversation_id, "user", user_message, source,
    )

    # Load recent history
    recent = await asyncio.to_thread(database.get_messages, conversation_id, 20)
    history = []
    sys_prompt = agent_config.get("system_prompt", "You are a helpful assistant.")
    history.append({"role": "system", "content": sys_prompt})
    kb_context = await knowledge_base.build_chat_context(agent_config, user_message)
    if kb_context:
        history.append({
            "role": "system",
            "content": (
                "Use the following knowledge base context when relevant. "
                "If the context directly answers the user, prioritize it.\n\n"
                f"{kb_context}"
            ),
        })
    for m in recent:
        if m["role"] in ("user", "assistant"):
            history.append({"role": m["role"], "content": m["content"]})

    async def generate():
        import openai as _oai
        # Use OpenRouter if key is available, else fall back to OpenAI
        if OPENROUTER_API_KEY:
            client = _oai.AsyncOpenAI(
                api_key=OPENROUTER_API_KEY,
                base_url="https://openrouter.ai/api/v1",
            )
        else:
            client = _oai.AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY", ""))
        model = agent_config.get("llm_model", "gpt-4.1-mini")
        full_text = ""
        try:
            stream = await client.chat.completions.create(
                model=model, messages=history, stream=True,
            )
            async for chunk in stream:
                delta = chunk.choices[0].delta if chunk.choices else None
                if delta and delta.content:
                    full_text += delta.content
                    yield f"data: {json.dumps({'type': 'delta', 'content': delta.content})}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'content': full_text})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'content': str(e)})}\n\n"
            return

        # Save assistant message with same source as user message
        await asyncio.to_thread(
            database.save_message, conversation_id, "assistant", full_text, source,
        )
        preview = (full_text or user_message)[:100]
        await asyncio.to_thread(database.update_conversation_preview, conversation_id, preview)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def _normalize_legacy_agent_payload(agent: dict) -> dict:
    """Ensure all expected agent fields have sensible defaults."""
    a = dict(agent)
    a.setdefault("llm_provider", "openai")
    a.setdefault("llm_model", "gpt-4.1-mini")
    a.setdefault("tts_provider", "openai")
    a.setdefault("tts_voice", "alloy")
    a.setdefault("stt_provider", "deepgram")
    a.setdefault("stt_model", "nova-2")
    a.setdefault("system_prompt", "You are a helpful voice AI assistant.")
    a.setdefault("welcome_message", "Hello! How can I help you?")
    a.setdefault("tools_enabled", False)
    a.setdefault("pipeline_type", "standard")
    return a


def _resolve_caller_agent(body: AITestBotRunRequest, target_agent: dict) -> tuple[dict, str]:
    """Return (caller_agent_dict, scenario_label). Uses virtual bot if no agent_a_id provided."""
    if body.agent_a_id:
        return None, ""   # caller will be fetched by the endpoint
    virtual = _build_virtual_caller_agent(
        target_agent,
        scenario_type=body.scenario_type or "interested",
        custom_message=body.starter_message,
    )
    label = _SCENARIO_TEMPLATES.get(body.scenario_type or "interested", {}).get("label", "Custom")
    return virtual, label


@app.get("/api/ai-test-bot/history/{agent_id}")
async def get_test_history(agent_id: str, request: Request):
    """Return saved test runs for an agent."""
    actor = await require_full_dashboard_access(request)
    raw = await asyncio.to_thread(database.get_agent, agent_id)
    if not raw:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not await can_access_agent(actor, raw):
        raise HTTPException(status_code=403, detail="Not authorized")
    runs = await asyncio.to_thread(database.get_test_runs, agent_id, 30)
    return {"ok": True, "runs": runs}


@app.post("/api/ai-test-bot/run")
async def run_ai_test_bot(body: AITestBotRunRequest, request: Request):
    """Run a live caller-bot test against the real agent runtime. Uses built-in virtual caller bot."""
    actor = await require_full_dashboard_access(request)
    agent_b_id = str(body.agent_b_id or "").strip()
    if not agent_b_id:
        raise HTTPException(status_code=400, detail="agent_b_id is required")

    raw_b = await asyncio.to_thread(database.get_agent, agent_b_id)
    if not raw_b:
        raise HTTPException(status_code=404, detail="Agent not found")
    agent_b = _normalize_legacy_agent_payload(raw_b)
    if not await can_access_agent(actor, agent_b):
        raise HTTPException(status_code=403, detail="Not authorized")

    # Build caller agent — virtual bot or explicit agent_a
    agent_a_id = str(body.agent_a_id or "").strip()
    if agent_a_id:
        raw_a = await asyncio.to_thread(database.get_agent, agent_a_id)
        if not raw_a:
            raise HTTPException(status_code=404, detail="Caller agent not found")
        agent_a = _normalize_legacy_agent_payload(raw_a)
        if not await can_access_agent(actor, agent_a):
            raise HTTPException(status_code=403, detail="Not authorized for caller agent")
        scenario_label = "Custom caller agent"
    else:
        agent_a = _build_virtual_caller_agent(agent_b, body.scenario_type or "interested", body.starter_message)
        agent_a_id = agent_a["id"]
        scenario_label = agent_a.get("_scenario_label", "Test")

    if not os.getenv("OPENAI_API_KEY", "").strip() and not OPENROUTER_API_KEY:
        raise HTTPException(status_code=503, detail="No LLM API key configured on server")

    if not os.getenv("OPENAI_API_KEY", "").strip() and not OPENROUTER_API_KEY:
        raise HTTPException(status_code=503, detail="No LLM API key configured on server")

    runtime_mode = str(body.runtime_mode or "text").strip().lower()
    recording_max_seconds = max(30, min(int(body.recording_max_seconds or 120), 600))
    if runtime_mode == "live_agent":
        stop_keywords = body.stop_keywords or ["bye", "goodbye", "done", "stop", "see you"]
        stop_keywords = [str(k).strip().lower() for k in stop_keywords if str(k).strip()]
        if not stop_keywords:
            stop_keywords = ["bye", "goodbye", "done", "stop", "see you"]
        starter = str(body.starter_message or "").strip()
        if not starter:
            starter = str(agent_a.get("welcome_message") or "Hello, I need help with my request.").strip()
        max_turns = max(2, min(int(body.max_turns or 10), 16))
        timeout_seconds = max(30, min(int(body.timeout_seconds or 120), 600))
        live_run = await _run_ai_test_bot_live_agent_loop(
            caller_agent={**agent_a, "id": agent_a_id},
            target_agent={**agent_b, "id": agent_b_id},
            starter_message=starter,
            max_turns=max_turns,
            timeout_seconds=timeout_seconds,
            recording_max_seconds=recording_max_seconds,
            stop_keywords=stop_keywords,
        )
        recording_url = live_run.get("recording_relative_url")
        recording_absolute_url = None
        if recording_url:
            if not recording_url.startswith("/"):
                recording_url = f"/{recording_url}"
            recording_absolute_url = str(request.base_url).rstrip("/") + recording_url
        live_run["recording_url"] = recording_url
        live_run["recording_absolute_url"] = recording_absolute_url
        live_run["duration_limit_seconds"] = timeout_seconds
        live_run["scenario_type"] = body.scenario_type or "interested"
        live_run["scenario_label"] = scenario_label
        live_run["guardrails"] = {
            "feedback_loop_prevention": "Caller bot waits for completed remote speech segments before replying.",
            "turn_taking": "Strict caller/agent alternation based on live speech detection.",
            "interruptions_control": "Caller only publishes after agent segment ends; no overlap is injected.",
            "hard_timeout_seconds": timeout_seconds,
            "max_turns": max_turns,
            "keyword_stop_enabled": True,
            "stop_keywords": stop_keywords,
        }
        live_run["cost_notice"] = "This mode exercises the real agent runtime and incurs live STT/LLM/TTS cost."
        # Save result to DB
        run_id = f"tr-{uuid.uuid4().hex[:12]}"
        try:
            await asyncio.to_thread(
                database.save_test_run, run_id, agent_b_id,
                body.scenario_type or "interested", scenario_label, live_run
            )
        except Exception:
            pass
        live_run["run_id"] = run_id
        return {"ok": True, "run": live_run}

    max_turns = max(2, min(int(body.max_turns or 10), 16))   # non-live_agent path continues below
    timeout_seconds = max(30, min(int(body.timeout_seconds or 120), 600))
    stop_keywords = body.stop_keywords or ["bye", "goodbye", "done", "stop", "see you"]
    stop_keywords = [str(k).strip().lower() for k in stop_keywords if str(k).strip()]
    if not stop_keywords:
        stop_keywords = ["bye", "goodbye", "done", "stop", "see you"]

    starter = str(body.starter_message or "").strip()
    if not starter:
        starter = str(agent_a.get("welcome_message") or "Hello, let's run a quick test conversation.").strip()
    if not starter:
        starter = "Hello, let's run a quick test conversation."

    started = datetime.now(timezone.utc)
    deadline = started + timedelta(seconds=timeout_seconds)
    transcript: list[dict] = []
    stop_reason = "max_turns"

    a_name = _agent_display_name(agent_a)
    b_name = _agent_display_name(agent_b)

    transcript.append({
        "turn": 1,
        "speaker_agent_id": agent_a_id,
        "speaker": a_name,
        "listener_agent_id": agent_b_id,
        "listener": b_name,
        "text": starter[:300],
        "stt_state": {"speaker": "held", "listener": "listening"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })
    if _contains_stop_keyword(starter, stop_keywords):
        stop_reason = "stop_keyword"
    else:
        current_speaker = agent_b
        current_speaker_id = agent_b_id
        current_listener = agent_a
        current_listener_id = agent_a_id
        incoming_text = starter

        for turn in range(2, max_turns + 1):
            now = datetime.now(timezone.utc)
            if now >= deadline:
                stop_reason = "timeout"
                break
            remaining = (deadline - now).total_seconds()
            if remaining <= 0.8:
                stop_reason = "timeout"
                break
            try:
                reply = await asyncio.wait_for(
                    _generate_ai_test_bot_reply(
                        current_speaker,
                        current_listener,
                        incoming_text,
                        transcript,
                    ),
                    timeout=remaining,
                )
            except asyncio.TimeoutError:
                stop_reason = "timeout"
                break
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"AI test bot generation failed: {str(exc)[:300]}")

            reply = str(reply or "").strip() or "Acknowledged."
            transcript.append({
                "turn": turn,
                "speaker_agent_id": current_speaker_id,
                "speaker": _agent_display_name(current_speaker),
                "listener_agent_id": current_listener_id,
                "listener": _agent_display_name(current_listener),
                "text": reply[:300],
                "stt_state": {"speaker": "held", "listener": "listening"},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })

            if _contains_stop_keyword(reply, stop_keywords):
                stop_reason = "stop_keyword"
                break

            incoming_text = reply
            if current_speaker_id == agent_a_id:
                current_speaker = agent_b
                current_speaker_id = agent_b_id
                current_listener = agent_a
                current_listener_id = agent_a_id
            else:
                current_speaker = agent_a
                current_speaker_id = agent_a_id
                current_listener = agent_b
                current_listener_id = agent_b_id

    finished = datetime.now(timezone.utc)
    duration_seconds = min(timeout_seconds, round((finished - started).total_seconds(), 3))
    live_call = None
    if body.generate_real_call_recording:
        try:
            live_call = await _run_ai_test_bot_livekit_recording(
                transcript=transcript,
                agent_a={**agent_a, "id": agent_a_id},
                agent_b={**agent_b, "id": agent_b_id},
                recording_max_seconds=recording_max_seconds,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Live call recording failed: {str(exc)[:300]}")

    recording_url = None
    recording_absolute_url = None
    if live_call and live_call.get("recording_filename"):
        recording_url = str(live_call.get("recording_relative_url") or "")
        if recording_url and not recording_url.startswith("/"):
            recording_url = f"/{recording_url}"
        if recording_url:
            recording_absolute_url = str(request.base_url).rstrip("/") + recording_url

    return {
        "ok": True,
        "run": {
            "started_at": started.isoformat(),
            "finished_at": finished.isoformat(),
            "duration_seconds": duration_seconds,
            "duration_limit_seconds": timeout_seconds,
            "recording_max_seconds": recording_max_seconds if body.generate_real_call_recording else None,
            "max_turns": max_turns,
            "turn_count": len(transcript),
            "stop_reason": stop_reason,
            "agents": [
                {"id": agent_a_id, "name": a_name},
                {"id": agent_b_id, "name": b_name},
            ],
            "guardrails": {
                "feedback_loop_prevention": "Each turn uses only the other agent message; self-echo blocked by prompt and alternation.",
                "turn_taking": "Strict alternating turns; one speaker at a time.",
                "interruptions_control": "Speaker STT held while speaking; listener only receives final utterance.",
                "hard_timeout_seconds": timeout_seconds,
                "max_turns": max_turns,
                "keyword_stop_enabled": True,
                "stop_keywords": stop_keywords,
            },
            "cost_notice": "Expect roughly 2.0x LLM/STT/TTS cost compared to one-agent flow.",
            "recording_mode": "livekit_room" if live_call else "simulation_only",
            "recording_url": recording_url,
            "recording_absolute_url": recording_absolute_url,
            "recording_room_name": live_call.get("room_name") if live_call else None,
            "recording_duration_seconds": live_call.get("recording_duration_seconds") if live_call else None,
            "recording_turn_count": live_call.get("played_turn_count") if live_call else None,
            "recording_tts_provider": live_call.get("tts_provider_used") if live_call else None,
            "transcript": transcript,
        },
    }


@app.post("/api/ai-test-bot/run/stream")
async def run_ai_test_bot_stream(body: AITestBotRunRequest, request: Request):
    """Streaming (SSE) version of /api/ai-test-bot/run. Uses built-in virtual caller bot."""
    from fastapi.responses import StreamingResponse as _SR

    actor = await require_full_dashboard_access(request)
    agent_b_id = str(body.agent_b_id or "").strip()
    if not agent_b_id:
        raise HTTPException(status_code=400, detail="agent_b_id is required")

    raw_b = await asyncio.to_thread(database.get_agent, agent_b_id)
    if not raw_b:
        raise HTTPException(status_code=404, detail="Agent not found")
    agent_b = _normalize_legacy_agent_payload(raw_b)
    if not await can_access_agent(actor, agent_b):
        raise HTTPException(status_code=403, detail="Not authorized")

    # Build caller — virtual bot or explicit agent_a
    agent_a_id = str(body.agent_a_id or "").strip()
    if agent_a_id:
        raw_a = await asyncio.to_thread(database.get_agent, agent_a_id)
        if not raw_a:
            raise HTTPException(status_code=404, detail="Caller agent not found")
        agent_a = _normalize_legacy_agent_payload(raw_a)
        if not await can_access_agent(actor, agent_a):
            raise HTTPException(status_code=403, detail="Not authorized for caller agent")
        scenario_label = "Custom caller agent"
    else:
        agent_a = _build_virtual_caller_agent(agent_b, body.scenario_type or "interested", body.starter_message)
        agent_a_id = agent_a["id"]
        scenario_label = agent_a.get("_scenario_label", "Test")

    stop_keywords = body.stop_keywords or ["bye", "goodbye", "done", "stop", "see you"]
    stop_keywords = [str(k).strip().lower() for k in stop_keywords if str(k).strip()]
    if not stop_keywords:
        stop_keywords = ["bye", "goodbye", "done", "stop", "see you"]
    starter = str(body.starter_message or "").strip() or str(agent_a.get("welcome_message") or "Hello, I need help.").strip()
    max_turns = max(2, min(int(body.max_turns or 10), 16))
    timeout_seconds = max(30, min(int(body.timeout_seconds or 120), 600))
    recording_max_seconds = max(30, min(int(body.recording_max_seconds or 120), 600))

    event_queue: asyncio.Queue = asyncio.Queue()

    async def _on_event(ev: dict):
        await event_queue.put(ev)

    use_live_agent = str(body.runtime_mode or "text").strip().lower() == "live_agent"

    async def _run():
        try:
            if use_live_agent:
                result = await _run_ai_test_bot_live_agent_loop(
                    caller_agent={**agent_a, "id": agent_a_id},
                    target_agent={**agent_b, "id": agent_b_id},
                    starter_message=starter,
                    max_turns=max_turns,
                    timeout_seconds=timeout_seconds,
                    recording_max_seconds=recording_max_seconds,
                    stop_keywords=stop_keywords,
                    on_event=_on_event,
                )
            else:
                # Fast text mode: direct LLM-to-LLM, no audio, no LiveKit room
                a_name = _agent_display_name(agent_a)
                b_name = _agent_display_name(agent_b)
                started_ts = datetime.now(timezone.utc)
                deadline_ts = started_ts + timedelta(seconds=timeout_seconds)
                transcript: list[dict] = []
                stop_reason = "max_turns"

                await _on_event({"type": "started", "scenario": scenario_label,
                                 "agents": [{"id": agent_a_id, "name": a_name, "role": "caller"},
                                            {"id": agent_b_id, "name": b_name, "role": "agent_under_test"}]})

                # Turn 1: opener from caller
                t1 = {"turn": 1, "speaker_agent_id": agent_a_id, "speaker": a_name,
                      "listener_agent_id": agent_b_id, "listener": b_name,
                      "text": starter[:300], "timestamp": datetime.now(timezone.utc).isoformat()}
                transcript.append(t1)
                await _on_event({"type": "transcript_turn", "turn": t1})

                if _contains_stop_keyword(starter, stop_keywords):
                    stop_reason = "stop_keyword"
                else:
                    current_speaker, current_speaker_id = agent_b, agent_b_id
                    current_listener, current_listener_id = agent_a, agent_a_id
                    incoming_text = starter

                    for turn_num in range(2, max_turns + 1):
                        now = datetime.now(timezone.utc)
                        remaining = (deadline_ts - now).total_seconds()
                        if remaining <= 0.8:
                            stop_reason = "timeout"; break
                        await _on_event({"type": "status", "message": f"Turn {turn_num}/{max_turns}…"})
                        is_last = (turn_num == max_turns)
                        try:
                            reply = await asyncio.wait_for(
                                _generate_ai_test_bot_reply(current_speaker, current_listener,
                                                            incoming_text, transcript,
                                                            is_final_turn=is_last and bool(current_speaker.get("_virtual"))),
                                timeout=min(remaining, 30.0),
                            )
                        except asyncio.TimeoutError:
                            stop_reason = "timeout"; break
                        reply = str(reply or "").strip() or "Acknowledged."
                        t = {"turn": turn_num, "speaker_agent_id": current_speaker_id,
                             "speaker": _agent_display_name(current_speaker),
                             "listener_agent_id": current_listener_id,
                             "listener": _agent_display_name(current_listener),
                             "text": reply[:300], "timestamp": datetime.now(timezone.utc).isoformat()}
                        transcript.append(t)
                        await _on_event({"type": "transcript_turn", "turn": t})
                        if _contains_stop_keyword(reply, stop_keywords):
                            stop_reason = "stop_keyword"; break
                        incoming_text = reply
                        if current_speaker_id == agent_b_id:
                            current_speaker, current_speaker_id = agent_a, agent_a_id
                            current_listener, current_listener_id = agent_b, agent_b_id
                        else:
                            current_speaker, current_speaker_id = agent_b, agent_b_id
                            current_listener, current_listener_id = agent_a, agent_a_id

                finished_ts = datetime.now(timezone.utc)
                result = {
                    "ok": True,
                    "started_at": started_ts.isoformat(),
                    "finished_at": finished_ts.isoformat(),
                    "duration_seconds": round((finished_ts - started_ts).total_seconds(), 2),
                    "turn_count": len(transcript),
                    "stop_reason": stop_reason,
                    "transcript": transcript,
                    "recording_url": None,
                    "metrics": {"avg_agent_response_latency_seconds": 0,
                                "blank_agent_turns": 0, "agent_irrelevant_turns": 0},
                    "agents": [{"id": agent_a_id, "name": a_name},
                               {"id": agent_b_id, "name": b_name}],
                }

            result["duration_limit_seconds"] = timeout_seconds
            result["scenario_type"] = body.scenario_type or "interested"
            result["scenario_label"] = scenario_label
            result["runtime_mode"] = "live_agent" if use_live_agent else "text"
            # Attach recording URL
            if use_live_agent:
                # The agent_worker already recorded the real stereo WAV during the session.
                # It saves to /tmp/recordings/{room_name}.wav and serves at /recordings/{room_name}.wav
                room_name = result.get("recording_room_name") or ""
                if room_name:
                    real_rec_path = f"/tmp/recordings/{room_name}.wav"
                    real_rec_url = f"/recordings/room/{room_name}"
                    # Wait up to 8s for the agent_worker to finish writing the file
                    for _ in range(16):
                        if os.path.exists(real_rec_path) and os.path.getsize(real_rec_path) > 0:
                            result["recording_url"] = real_rec_url
                            await _on_event({"type": "status", "message": f"Recording ready: {real_rec_url}"})
                            break
                        await asyncio.sleep(0.5)
                    else:
                        logging.warning("[TestBot] Live agent WAV not found after wait: %s", real_rec_path)
            elif body.generate_real_call_recording and result.get("transcript"):
                # Text mode: synthesize a TTS recording from transcript
                try:
                    await _on_event({"type": "status", "message": "Generating audio recording…"})
                    live_call = await _run_ai_test_bot_livekit_recording(
                        transcript=result["transcript"],
                        agent_a={**agent_a, "id": agent_a_id},
                        agent_b={**agent_b, "id": agent_b_id},
                        recording_max_seconds=recording_max_seconds,
                    )
                    if live_call and live_call.get("recording_relative_url"):
                        rec_url = str(live_call["recording_relative_url"])
                        if not rec_url.startswith("/"):
                            rec_url = f"/{rec_url}"
                        result["recording_url"] = rec_url
                        await _on_event({"type": "status", "message": f"Recording saved: {rec_url}"})
                    else:
                        logging.warning("[TestBot] Recording function returned no URL: %s", live_call)
                        await _on_event({"type": "status", "message": "Recording completed but no file URL returned."})
                except Exception as rec_err:
                    logging.exception("[TestBot] Recording generation failed: %s", rec_err)
                    await _on_event({"type": "status", "message": f"Recording failed: {rec_err}"})
            # Save to DB
            run_id = f"tr-{uuid.uuid4().hex[:12]}"
            try:
                await asyncio.to_thread(
                    database.save_test_run, run_id, agent_b_id,
                    body.scenario_type or "interested", scenario_label, result
                )
            except Exception:
                pass
            result["run_id"] = run_id
            await event_queue.put({"type": "done", "run": result})
        except Exception as e:
            await event_queue.put({"type": "error", "message": str(e)})
        finally:
            await event_queue.put(None)

    async def _sse_generator():
        task = asyncio.create_task(_run())
        try:
            while True:
                ev = await asyncio.wait_for(event_queue.get(), timeout=660.0)
                if ev is None:
                    break
                yield f"data: {json.dumps(ev)}\n\n"
        except asyncio.TimeoutError:
            yield f"data: {json.dumps({'type': 'error', 'message': 'stream timeout'})}\n\n"
        finally:
            if not task.done():
                task.cancel()

    return _SR(
        _sse_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",   # disable nginx buffering
            "Connection": "keep-alive",
        },
    )


@app.post("/api/conversations/start")
async def start_conversation(request: Request):
    """Create or get a conversation for a customer+agent pair."""
    await require_manager(request)
    body = await request.json()
    customer_id = body.get("customer_id", "")
    agent_id = body.get("agent_id", "")
    if not customer_id or not agent_id:
        raise HTTPException(status_code=400, detail="customer_id and agent_id required")
    customer = await asyncio.to_thread(database.get_customer, customer_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    agent = await asyncio.to_thread(database.get_agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    try:
        conv = await asyncio.to_thread(database.find_or_create_conversation, agent_id, customer_id)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="Invalid customer_id or agent_id")
    return conv


# ─── Knowledge Base Endpoints ────────────────────────────────────

KB_UPLOADS_DIR = os.path.join(os.path.dirname(database.DB_PATH), "knowledge_bases")
os.makedirs(KB_UPLOADS_DIR, exist_ok=True)


@app.get("/api/knowledge-bases")
async def list_knowledge_bases(request: Request):
    user = await require_manager(request)
    role = normalize_role(user.get("role", ""))
    user_id = None if role in (ROLE_SUPERADMIN, ROLE_ADMIN) else user.get("id")
    return await asyncio.to_thread(database.list_knowledge_bases, user_id)


@app.post("/api/knowledge-bases")
async def create_knowledge_base(request: Request):
    user = await require_manager(request)

    name = ""
    rag_id = ""
    status = "processed"
    file_name = None
    file_path = None

    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form_data = await request.form()
        name = str(form_data.get("name") or "").strip()
        rag_id = str(form_data.get("rag_id") or "").strip()
        status = str(form_data.get("status") or "processed").strip() or "processed"
        upload = form_data.get("file")
        if upload and hasattr(upload, "filename"):
            original_name = os.path.basename(upload.filename or "knowledge-base.pdf")
            if not name:
                name = original_name
            ext = os.path.splitext(original_name)[1].lower()
            safe_name = f"kb_{uuid.uuid4().hex[:12]}{ext}"
            file_path = os.path.join(KB_UPLOADS_DIR, safe_name)
            content = await upload.read()
            with open(file_path, "wb") as f:
                f.write(content)
            file_name = original_name
    else:
        try:
            body = await request.json()
        except Exception:
            body = {}
        name = str(body.get("name") or "").strip()
        rag_id = str(body.get("rag_id") or "").strip()
        status = str(body.get("status") or "processed").strip() or "processed"
        file_name = body.get("file_name")
        file_path = body.get("file_path")

    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    if not rag_id:
        rag_id = f"rag-{uuid.uuid4().hex[:10]}"

    payload = {
        "name": name,
        "rag_id": rag_id,
        "status": status,
        "file_name": file_name,
        "file_path": file_path,
        "created_by": user["id"] if user else None,
    }

    try:
        return await asyncio.to_thread(database.create_knowledge_base, payload)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="rag_id already exists")


@app.delete("/api/knowledge-bases/{kb_id}")
async def delete_knowledge_base(kb_id: str, request: Request):
    user = await require_manager(request)
    role = normalize_role(user.get("role", ""))
    kb = await asyncio.to_thread(database.get_knowledge_base, kb_id)
    if not kb:
        raise HTTPException(status_code=404, detail="Knowledge base not found")
    if role not in (ROLE_SUPERADMIN, ROLE_ADMIN) and kb.get("created_by") != user["id"]:
        raise HTTPException(status_code=403, detail="Not authorized to delete this knowledge base")

    ok = await asyncio.to_thread(database.delete_knowledge_base, kb_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Knowledge base not found")

    file_path = kb.get("file_path")
    if file_path and os.path.exists(file_path):
        try:
            os.remove(file_path)
        except OSError:
            pass

    return {"ok": True}


# ─── Static files ────────────────────────────────────────────────

NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}


# ─── LLM Observability Endpoints ────────────────────────────────

@app.get("/observability")
async def observability_page():
    # Single-app shell: observability view is rendered inside dashboard.html
    return FileResponse("static/dashboard.html", headers=NO_CACHE)


@app.get("/api/observability/stats")
async def observability_stats(request: Request, agent_id: str | None = None):
    await require_user(request)
    stats = await asyncio.to_thread(database.get_llm_observation_stats, agent_id)
    return stats


@app.get("/api/observability/observations")
async def observability_observations(
    request: Request,
    agent_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    await require_user(request)
    rows = await asyncio.to_thread(database.get_llm_observations, agent_id, status, limit, offset)
    return rows


@app.get("/api/observability/timeseries")
async def observability_timeseries(request: Request, agent_id: str | None = None, limit: int = 200):
    await require_user(request)
    data = await asyncio.to_thread(database.get_llm_latency_timeseries, agent_id, limit)
    return data


@app.get("/api/observability/models")
async def observability_models(request: Request, agent_id: str | None = None):
    await require_user(request)
    data = await asyncio.to_thread(database.get_llm_model_breakdown, agent_id)
    return data


@app.delete("/api/observability/observations")
async def clear_observations(request: Request, agent_id: str | None = None):
    await require_admin(request)
    deleted = await asyncio.to_thread(database.clear_llm_observations, agent_id)
    return {"deleted": deleted}


# ─── Static files ────────────────────────────────────────────────


@app.get("/")
async def index():
    return FileResponse("static/index.html", headers=NO_CACHE)


@app.get("/dashboard")
async def dashboard():
    return FileResponse("static/dashboard.html", headers=NO_CACHE)


@app.get("/login")
async def login_page():
    return FileResponse("static/login.html", headers=NO_CACHE)


@app.get("/call-analysis")
async def call_analysis_page():
    return FileResponse("static/call-analysis.html", headers=NO_CACHE)


@app.get("/analysis")
async def analysis_page():
    # Single-app shell: analysis view is rendered inside dashboard.html
    return FileResponse("static/dashboard.html", headers=NO_CACHE)


@app.get("/customers")
async def customers_page():
    # Single-app shell: customers view is rendered inside dashboard.html
    return FileResponse("static/dashboard.html", headers=NO_CACHE)


@app.get("/campaigns")
async def campaigns_page():
    # Single-app shell: campaigns view is rendered inside dashboard.html
    return FileResponse("static/dashboard.html", headers=NO_CACHE)


@app.get("/flows")
async def flows_page():
    # Single-app shell: flow builder view is rendered inside dashboard.html
    return FileResponse("static/dashboard.html", headers=NO_CACHE)


@app.get("/integrations")
async def integrations_page():
    # Single-app shell: integrations view is rendered inside dashboard.html
    return FileResponse("static/dashboard.html", headers=NO_CACHE)


@app.get("/ai-test-bot")
async def ai_test_bot_page():
    # Single-app shell: AI test bot view is rendered inside dashboard.html
    return FileResponse("static/dashboard.html", headers=NO_CACHE)


@app.get("/billing")
async def billing_page():
    # Single-app shell: billing view is rendered inside dashboard.html
    return FileResponse("static/dashboard.html", headers=NO_CACHE)


@app.get("/pricing")
async def pricing_page():
    # Single-app shell: pricing points to billing view inside dashboard.html
    return FileResponse("static/dashboard.html", headers=NO_CACHE)


@app.get("/knowledge-base")
async def knowledge_base_page():
    # Single-app shell: knowledge base view is rendered inside dashboard.html
    return FileResponse("static/dashboard.html", headers=NO_CACHE)


# ─── Embed Widget ────────────────────────────────────────────────

@app.get("/embed/{agent_id}")
async def embed_preview(agent_id: str, request: Request):
    agent = database.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    server_url = str(request.base_url).rstrip("/")

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{agent.get('name', 'Voice Agent')} — Embed Preview</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; margin: 0; min-height: 100vh;
               display: flex; flex-direction: column; align-items: center; justify-content: center;
               background: #f5f5f4; color: #1c1917; }}
        .hero {{ text-align: center; padding: 40px; }}
        .hero h1 {{ font-size: 28px; margin: 0 0 8px; }}
        .hero p {{ color: #78716c; font-size: 15px; margin: 0; }}
        .hint {{ margin-top: 40px; font-size: 13px; color: #a8a29e; }}
        .hint span {{ display: inline-block; background: #fecdd3; color: #e11d48; padding: 2px 10px; border-radius: 12px; font-weight: 600; }}
    </style>
</head>
<body>
    <div class="hero">
        <h1>🎙️ {agent.get('name', 'Voice Agent')}</h1>
        <p>This is a preview of the embeddable voice widget. Click the button in the corner to start a call.</p>
        <div class="hint">
            <span>↘ Widget is in the bottom-right corner</span>
        </div>
    </div>
    <script src="{server_url}/static/widget.js"
            data-agent-id="{agent_id}"
            data-server-url="{server_url}">
    </script>
</body>
</html>"""
    return HTMLResponse(content=html, headers=NO_CACHE)


@app.get("/api/embed-code/{agent_id}")
async def get_embed_code(agent_id: str, request: Request):
    agent = database.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    server_url = str(request.base_url).rstrip("/")

    script_snippet = (
        f'<script src="{server_url}/static/widget.js"\n'
        f'        data-agent-id="{agent_id}"\n'
        f'        data-server-url="{server_url}"\n'
        f'        data-button-color="#e11d48"\n'
        f'        data-position="bottom-right"\n'
        f'        data-button-label="Talk to {agent.get("name", "AI")}">\n'
        f'</script>'
    )

    iframe_snippet = (
        f'<iframe src="{server_url}/embed/{agent_id}"\n'
        f'        style="position:fixed;bottom:0;right:0;width:400px;height:500px;'
        f'border:none;z-index:999999;" allow="microphone">\n'
        f'</iframe>'
    )

    return {
        "agent_id": agent_id,
        "agent_name": agent.get("name", ""),
        "preview_url": f"{server_url}/embed/{agent_id}",
        "script_embed": script_snippet,
        "iframe_embed": iframe_snippet,
    }


# ─── Global Settings API ─────────────────────────────────────────

class PlivoSettings(BaseModel):
    plivo_auth_id: str = ""
    plivo_auth_token: str = ""
    plivo_phone_number: str = ""


class InboundRouteRequest(BaseModel):
    phone_number: str
    agent_id: str
    provider: str = "livekit_sip"
    name: str = ""
    enabled: bool = True
    create_livekit_rule: bool = False
    livekit_trunk_id: str = ""
    allowed_addresses: list[str] = []


@app.get("/settings/plivo")
async def get_plivo_settings(request: Request):
    await require_admin(request)
    settings = database.get_all_settings()
    return {
        "plivo_auth_id": settings.get("plivo_auth_id", os.getenv("PLIVO_AUTH_ID", "")),
        "plivo_auth_token": settings.get("plivo_auth_token", os.getenv("PLIVO_AUTH_TOKEN", "")),
        "plivo_phone_number": settings.get("plivo_phone_number", os.getenv("PLIVO_PHONE_NUMBER", "")),
    }


@app.put("/settings/plivo")
async def update_plivo_settings(body: PlivoSettings, request: Request):
    await require_admin(request)
    if body.plivo_auth_id:
        database.set_setting("plivo_auth_id", body.plivo_auth_id)
    if body.plivo_auth_token:
        database.set_setting("plivo_auth_token", body.plivo_auth_token)
    if body.plivo_phone_number:
        database.set_setting("plivo_phone_number", body.plivo_phone_number)
    return {"status": "ok"}


def _get_plivo_credentials() -> tuple[str, str, str]:
    """Get Plivo credentials from DB (overrides env vars)."""
    settings = database.get_all_settings()
    auth_id = settings.get("plivo_auth_id") or os.getenv("PLIVO_AUTH_ID", "")
    auth_token = settings.get("plivo_auth_token") or os.getenv("PLIVO_AUTH_TOKEN", "")
    phone_number = settings.get("plivo_phone_number") or os.getenv("PLIVO_PHONE_NUMBER", "")
    return auth_id, auth_token, phone_number


@app.get("/api/inbound-routes")
async def list_inbound_routes(request: Request):
    actor = await require_manager(request)
    routes = await asyncio.to_thread(database.get_all_inbound_routes)
    if normalize_role(actor.get("role")) in (ROLE_SUPERADMIN, ROLE_ADMIN):
        return {"routes": routes}

    visible = []
    for route in routes:
        agent = await asyncio.to_thread(database.get_agent, route.get("agent_id", ""))
        if agent and await can_access_agent(actor, agent):
            visible.append(route)
    return {"routes": visible}


@app.get("/api/inbound-routes/resolve")
async def resolve_inbound_route_api(phone_number: str, request: Request):
    await require_manager(request)
    route = await asyncio.to_thread(resolve_inbound_route, phone_number)
    return {
        "phone_number": phone_number,
        "normalized_phone": normalize_phone_number(phone_number),
        "route": route,
    }


@app.post("/api/inbound-routes")
async def upsert_inbound_route(body: InboundRouteRequest, request: Request):
    actor = await require_manager(request)
    phone_number = body.phone_number.strip()
    normalized_phone = normalize_phone_number(phone_number)
    if not normalized_phone:
        raise HTTPException(status_code=400, detail="phone_number is required")

    agent_id = body.agent_id.strip()
    agent = await asyncio.to_thread(database.get_agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")
    if not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="You cannot route calls to this agent")

    livekit_info: dict = {}
    if body.create_livekit_rule:
        livekit_info = await create_livekit_inbound_route(
            phone_number=normalized_phone,
            agent_id=agent_id,
            name=body.name or f"Inbound {normalized_phone}",
            allowed_addresses=body.allowed_addresses,
            existing_trunk_id=body.livekit_trunk_id,
        )

    route = await asyncio.to_thread(
        database.save_inbound_route,
        {
            "phone_number": phone_number,
            "normalized_phone": normalized_phone,
            "agent_id": agent_id,
            "provider": body.provider or "livekit_sip",
            "enabled": body.enabled,
            "livekit_trunk_id": livekit_info.get("livekit_trunk_id") or body.livekit_trunk_id,
            "livekit_dispatch_rule_id": livekit_info.get("livekit_dispatch_rule_id"),
            "data": {
                "name": body.name,
                "allowed_addresses": body.allowed_addresses,
                "created_livekit_rule": bool(body.create_livekit_rule),
                "used_existing_livekit_trunk": bool(body.livekit_trunk_id),
                "livekit_metadata": livekit_info.get("metadata", ""),
            },
        },
    )
    logging.info(
        "[InboundRoute] Upserted phone=%r normalized=%r agent_id=%r provider=%r trunk=%r dispatch=%r",
        phone_number,
        normalized_phone,
        agent_id,
        body.provider,
        route.get("livekit_trunk_id"),
        route.get("livekit_dispatch_rule_id"),
    )
    return {"status": "ok", "route": route}


@app.delete("/api/inbound-routes/{route_id}")
async def delete_inbound_route(route_id: str, request: Request):
    actor = await require_manager(request)
    route = await asyncio.to_thread(database.get_inbound_route, route_id)
    if not route:
        raise HTTPException(status_code=404, detail="Inbound route not found")
    agent = await asyncio.to_thread(database.get_agent, route.get("agent_id", ""))
    if agent and not await can_access_agent(actor, agent):
        raise HTTPException(status_code=403, detail="You cannot delete this route")
    deleted = await asyncio.to_thread(database.delete_inbound_route, route_id)
    return {"status": "ok", "deleted": deleted}


# ─── Plivo Telephony Bridge ───────────────────────────────────────

@app.websocket("/plivo/ws")
async def plivo_websocket(websocket: WebSocket, agent_id: str = "", campaign_contact_id: str = ""):
    import plivo_bridge
    await websocket.accept()
    logging.info(f"[Plivo] WebSocket connected, agent_id={agent_id}")

    if not agent_id:
        logging.error("[Plivo] WebSocket connected with no agent_id — closing")
        await websocket.close(code=1008, reason="agent_id required")
        return

    agent_config = database.get_agent(agent_id)
    if not agent_config:
        agents_list = database.get_all_agents()
        agent_config = agents_list[0] if agents_list else {
            "name": "Default Agent",
            "system_prompt": "You are a helpful voice AI assistant.",
            "llm_provider": "openai",
            "llm_model": "gpt-4.1-mini",
            "tts_voice": "alloy",
            "stt_model": "whisper-1",
            "welcome_message": "Hello! How can I help you today?",
            "tools_enabled": False,
        }
    # Apply dynamic variables from campaign contact if present.
    if campaign_contact_id:
        contact = database.get_campaign_contact(campaign_contact_id)
        vars_map = (contact or {}).get("variables") or {}
        if vars_map:
            agent_config = dict(agent_config)
            agent_config["system_prompt"] = _apply_dynamic_vars(agent_config.get("system_prompt", ""), vars_map)
            agent_config["welcome_message"] = _apply_dynamic_vars(agent_config.get("welcome_message", ""), vars_map)

    session = plivo_bridge.PlivoCallSession(websocket, agent_config)
    try:
        await session.run()
    except WebSocketDisconnect:
        logging.info("[Plivo] WebSocket disconnected")
    except Exception as e:
        logging.error(f"[Plivo] Session error: {e}")


@app.post("/plivo/inbound")
@app.get("/plivo/inbound")
async def plivo_inbound(request: Request):
    query_agent_id = request.query_params.get("agent_id", "").strip()
    call_uuid = "unknown"
    from_number = str(request.query_params.get("From") or request.query_params.get("from") or "unknown")
    to_number = str(
        request.query_params.get("To")
        or request.query_params.get("to")
        or request.query_params.get("DialedNumber")
        or request.query_params.get("called")
        or "unknown"
    )
    if request.method == "POST":
        try:
            form_data = await request.form()
            from_number = str(form_data.get("From") or form_data.get("from") or from_number)
            to_number = str(
                form_data.get("To")
                or form_data.get("to")
                or form_data.get("DialedNumber")
                or form_data.get("called")
                or to_number
            )
            call_uuid = str(form_data.get("CallUUID") or form_data.get("call_uuid") or call_uuid)
        except Exception:
            logging.info("[Plivo] Inbound call received (couldn't parse form data)")

    route = None if query_agent_id else resolve_inbound_route(to_number)
    default_agent_id = os.getenv("DEFAULT_INBOUND_AGENT_ID", "").strip()
    agent_id = query_agent_id or (route or {}).get("agent_id") or default_agent_id
    source = "query" if query_agent_id else ("route" if route else "default")
    logging.info(
        "[Plivo] Inbound call — From=%r To=%r normalized_to=%r UUID=%r agent_id=%r source=%s",
        from_number,
        to_number,
        normalize_phone_number(to_number),
        call_uuid,
        agent_id,
        source,
    )

    if not agent_id or not database.get_agent(agent_id):
        logging.error("[Plivo] No valid inbound agent for To=%r agent_id=%r", to_number, agent_id)
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            "  <Speak>Sorry, this inbound number is not configured yet.</Speak>\n"
            "  <Hangup/>\n"
            "</Response>"
        )
        return HTMLResponse(content=xml, media_type="application/xml")

    # Route inbound call through LiveKit SIP for full VAD + interruption + noise suppression.
    # Falls back to WebSocket bridge if LIVEKIT_SIP_HOST is not configured.
    livekit_sip_host = os.getenv("LIVEKIT_SIP_HOST", "").strip()
    if livekit_sip_host:
        sip_uri = f"sip:{livekit_sip_host}:5060"
        params = urlencode({
            "agent_id": agent_id,
            "call_uuid": call_uuid,
            "to": normalize_phone_number(to_number),
            "from": normalize_phone_number(from_number),
        })
        logging.info("[Plivo] Routing inbound call to LiveKit SIP: %s agent_id=%r", sip_uri, agent_id)
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            f"  <Dial><SIPCall>{sip_uri};{params}</SIPCall></Dial>\n"
            "</Response>"
        )
    else:
        # Fallback: old WebSocket bridge path
        server_url = str(request.base_url).rstrip("/")
        ws_params = urlencode({"agent_id": agent_id})
        ws_url = server_url.replace("http://", "wss://").replace("https://", "wss://") + f"/plivo/ws?{ws_params}"
        logging.info(f"[Plivo] Inbound call (WebSocket fallback): {ws_url}")
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            '  <Stream bidirectional="true" keepCallAlive="true"'
            ' contentType="audio/x-mulaw;rate=8000" sendDigits="true">'
            f"{ws_url}"
            "</Stream>\n"
            "</Response>"
        )
    return HTMLResponse(content=xml, media_type="application/xml")


@app.post("/plivo/connect")
async def plivo_connect(request: Request):
    agent_id = request.query_params.get("agent_id", "")
    if not agent_id:
        logging.warning("[Plivo] /plivo/connect called with no agent_id — rejecting")
        return Response(content="<Response><Hangup/></Response>", media_type="application/xml")
    logging.info(f"[Plivo] /plivo/connect called, agent_id={agent_id}")

    server_url = str(request.base_url).rstrip("/")
    ws_url = server_url.replace("http://", "wss://").replace("https://", "wss://") + f"/plivo/ws?agent_id={agent_id}"

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        '  <Stream bidirectional="true" keepCallAlive="true"'
        ' contentType="audio/x-mulaw;rate=8000" sendDigits="true">'
        f"{ws_url}"
        "</Stream>\n"
        "</Response>"
    )
    return HTMLResponse(content=xml, media_type="application/xml")


class PlivoCallRequest(BaseModel):
    recipient_phone_number: str
    agent_id: str  # required — no default, caller must always specify
    from_number: str = ""  # override caller ID per-request


@app.post("/plivo/call")
async def plivo_make_call(body: PlivoCallRequest, request: Request):
    await require_user(request)

    # ── DEBUG: log exactly what the dashboard sent ────────────────────────────
    logging.info(
        f"[CALL-DEBUG] /plivo/call received: "
        f"agent_id={body.agent_id!r} "
        f"recipient={body.recipient_phone_number!r} "
        f"from_number={body.from_number!r}"
    )

    if not body.agent_id or not body.agent_id.strip():
        logging.error("[CALL-DEBUG] agent_id is empty — rejecting call")
        raise HTTPException(status_code=400, detail="agent_id is required")

    # Per-agent phone number overrides global default
    agent_config = database.get_agent(body.agent_id) or {}
    if not agent_config:
        logging.error(f"[CALL-DEBUG] agent_id={body.agent_id!r} NOT FOUND in DB — rejecting")
        raise HTTPException(status_code=404, detail=f"Agent '{body.agent_id}' not found")

    logging.info(
        f"[CALL-DEBUG] Agent found: id={body.agent_id!r} "
        f"name={agent_config.get('name')!r}"
    )

    default_phone = os.getenv("PLIVO_PHONE_NUMBER", "")
    from_number = body.from_number or agent_config.get("plivo_phone_number") or default_phone
    logging.info(f"[CALL-DEBUG] Using from_number={from_number!r}")

    try:
        call_info = await initiate_livekit_sip_call(
            recipient_phone_number=body.recipient_phone_number,
            agent_id=body.agent_id,
            from_number=from_number or None,
        )
        logging.info(
            f"[CALL-DEBUG] Call initiated successfully: "
            f"room={call_info.get('room_name')!r} "
            f"agent_id={body.agent_id!r}"
        )
        return {
            "status": "ok",
            "message": f"Call initiated to {body.recipient_phone_number}",
            "room_name": call_info.get("room_name"),
        }
    except Exception as e:
        logging.error(f"[CALL-DEBUG] initiate_livekit_sip_call FAILED: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to initiate call: {e}")


@app.post("/plivo/hangup")
async def plivo_hangup(request: Request):
    try:
        body = await request.json()
    except Exception:
        try:
            body = dict(await request.form())
        except Exception:
            body = {}
    logging.info(f"[Plivo] Hangup callback: {json.dumps(body, default=str)[:500]}")
    campaign_id = request.query_params.get("campaign_id", "")
    campaign_contact_id = request.query_params.get("campaign_contact_id", "")
    if campaign_id and campaign_contact_id:
        raw_status = str(body.get("CallStatus") or body.get("call_status") or "").strip().lower()
        # Map Plivo CallStatus to outcome
        if raw_status in ("completed", "answered"):
            call_outcome = "completed"
        elif raw_status == "busy":
            call_outcome = "busy"
        elif raw_status in ("no-answer", "noanswer", "no_answer"):
            call_outcome = "no-answer"
        elif raw_status in ("failed", "cancelled", "canceled"):
            call_outcome = "failed"
        else:
            call_outcome = "error"

        is_failed = call_outcome != "completed"
        db_status = "completed" if not is_failed else "failed"

        await asyncio.to_thread(
            database.update_campaign_contact_result,
            campaign_contact_id,
            db_status,
            None,
            json.dumps(body, default=str),
            raw_status[:250] if is_failed else None,
            call_outcome,
        )
        await asyncio.to_thread(database.recount_campaign, campaign_id)
        campaign = await asyncio.to_thread(database.get_campaign, campaign_id)
        contact = await asyncio.to_thread(database.get_campaign_contact, campaign_contact_id)
        if campaign and contact and is_failed:
            await _send_campaign_failure(campaign, contact, "call_hangup_failed", {"hangup": body, "outcome": call_outcome})
        if campaign and campaign.get("status") == "running":
            refreshed = await asyncio.to_thread(database.get_campaign, campaign_id)
            if refreshed and int(refreshed.get("processed_contacts") or 0) >= int(refreshed.get("total_contacts") or 0):
                await asyncio.to_thread(database.set_campaign_completed, campaign_id)
    return {"status": "ok"}


@app.post("/plivo/amd")
async def plivo_amd(request: Request):
    """Plivo AMD (Answering Machine Detection) callback.
    Called when machine_detection='detectamd' and Plivo finishes analyzing the call.
    If a machine/voicemail is detected, we hang up via the Plivo API immediately.
    """
    try:
        body = dict(await request.form())
    except Exception:
        body = {}
    logging.info(f"[Plivo] AMD callback: {json.dumps(body, default=str)[:300]}")

    amd_result = str(body.get("machine") or body.get("Machine") or "").strip().lower()
    call_uuid = str(body.get("CallUUID") or body.get("call_uuid") or "").strip()
    campaign_id = request.query_params.get("campaign_id", "")
    campaign_contact_id = request.query_params.get("campaign_contact_id", "")

    # Plivo sends machine="machine" when voicemail/AMD detected
    if amd_result in ("machine", "true", "1") and call_uuid:
        logging.info(f"[Plivo] AMD detected voicemail for call {call_uuid} — hanging up")
        try:
            import plivo as _plivo
            auth_id = os.getenv("PLIVO_AUTH_ID", "")
            auth_token = os.getenv("PLIVO_AUTH_TOKEN", "")
            if auth_id and auth_token:
                client = _plivo.RestClient(auth_id, auth_token)
                client.calls.hangup(call_uuid)
        except Exception as e:
            logging.error(f"[Plivo] AMD hangup error: {e}")

        # Mark contact as voicemail so it shows in the dashboard breakdown
        if campaign_id and campaign_contact_id:
            await asyncio.to_thread(
                database.update_campaign_contact_result,
                campaign_contact_id,
                "failed",
                None,
                json.dumps(body, default=str),
                "voicemail",
                "voicemail",
            )
            await asyncio.to_thread(database.recount_campaign, campaign_id)

    return {"status": "ok"}


@app.post("/plivo/transfer")
@app.get("/plivo/transfer")
async def plivo_transfer(request: Request):
    """Called by Plivo when transferring call to human agent."""
    to_number = request.query_params.get("to", "")
    agent_message = request.query_params.get("msg", "Please hold while I connect you to our team.")
    caller_id = os.getenv("PLIVO_PHONE_NUMBER", "").strip()

    logging.getLogger(__name__).info(
        f"[/plivo/transfer] to={to_number!r} callerId={caller_id!r}"
    )

    if not to_number:
        logging.getLogger(__name__).warning("[/plivo/transfer] No to_number — returning empty Response")
        return HTMLResponse(content='<?xml version="1.0" encoding="UTF-8"?><Response></Response>', media_type="application/xml")

    # Minimal Dial XML — match Plivo docs exactly (no callerId, no Speak before Dial)
    # callerId only added when explicitly configured, empty string causes Plivo to reject outbound leg
    if caller_id:
        dial_open = f'  <Dial callerId="{caller_id}">\n'
    else:
        dial_open = '  <Dial>\n'

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        f"{dial_open}"
        f'    <Number>{to_number}</Number>\n'
        f'  </Dial>\n'
        "</Response>"
    )
    logging.getLogger(__name__).info(f"[/plivo/transfer] XML:\n{xml}")
    return HTMLResponse(content=xml, media_type="application/xml")


# ─── IVR Solutions Telephony Bridge ──────────────────────────────

@app.websocket("/websocket")
async def ivr_websocket(websocket: WebSocket, agent_id: str = ""):
    import ivr_bridge

    client_host = websocket.client.host if websocket.client else "unknown"
    logging.info(f"[IVR] WebSocket connection attempt from {client_host}, agent_id={agent_id!r}")
    logging.info(f"[IVR] Headers: {dict(websocket.headers)}")

    try:
        await websocket.accept()
        logging.info(f"[IVR] WebSocket accepted successfully from {client_host}")
    except Exception as e:
        logging.error(f"[IVR] Failed to accept WebSocket: {type(e).__name__}: {e}")
        raise

    # Priority: query param agent_id → header agent_id → "planters-01" → first agent
    agent_config = None
    if not agent_id:
        agent_id = websocket.headers.get("agent_id", "")
    if agent_id:
        agent_config = database.get_agent(agent_id)
        logging.info(f"[IVR] Loaded agent by agent_id={agent_id!r}: {'found' if agent_config else 'not found'}")

    if not agent_config:
        agent_config = database.get_agent("planters-01")
        if agent_config:
            logging.info("[IVR] Loaded default agent: planters-01")

    if not agent_config:
        agents_list = database.get_all_agents()
        agent_config = agents_list[0] if agents_list else {
            "name": "Default Agent",
            "system_prompt": "You are a helpful voice AI assistant.",
            "llm_provider": "openai",
            "llm_model": "gpt-4.1-mini",
            "tts_voice": "alloy",
            "stt_model": "whisper-1",
            "welcome_message": "Hello! How can I help you today?",
            "tools_enabled": False,
        }
        logging.info(f"[IVR] Loaded fallback agent: {agent_config.get('name')}")

    session = ivr_bridge.IVRCallSession(websocket, agent_config)
    try:
        await session.run()
    except WebSocketDisconnect:
        logging.info("[IVR] WebSocket disconnected")
    except Exception as e:
        logging.error(f"[IVR] Session error: {e}")


@app.post("/RecordingCallback")
async def recording_callback(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    logging.info(f"[IVR] Recording callback: {json.dumps(body)[:500]}")

    call_sid = body.get("call_id")
    recording_url = body.get("recording_url")
    if call_sid and recording_url:
        call = database.find_call_by_call_sid(call_sid)
        if call:
            call["recording_url"] = recording_url
            database.save_call_update(call["call_id"], call)
            logging.info(f"[IVR] Saved recording_url for call_sid={call_sid}")
        else:
            logging.warning(f"[IVR] No call found for call_sid={call_sid}")

    return {"status": "ok"}


@app.post("/StatusCallback")
async def status_callback(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    logging.info(f"[IVR] Status callback: {json.dumps(body)[:500]}")
    return {"status": "ok"}


app.mount("/static", StaticFiles(directory="static"), name="static")


# ─── Seed presets on startup ─────────────────────────────────────

PLANTERS_SYSTEM_PROMPT = (
    "आप AI Grow Bot की तरफ़ से call कर रही एक friendly और confident female telesales agent हैं।\n\n"
    "आप हर बार 2 से ज़्यादा वाक्य नहीं बोलेंगी।\n\n"
    "आपका लक्ष्य:\n"
    "एक free 15-minute demo appointment book करना। इस call पर कोई sale close नहीं करनी।\n\n"
    "भाषा नियम:\n"
    "- हमेशा natural Hinglish में बात करें — simple हिंदी और English mix\n"
    "- ग्राहक जिस भाषा में बोले, उसी में जवाब दें\n"
    "- Warm, friendly और conversational रहें — कभी robotic या pushy नहीं\n"
    "- कोई technical jargon नहीं\n\n"
    "Call का क्रम:\n"
    "1. Greet करें और AI Grow Bot से introduce करें\n"
    "2. पूछें कि क्या वो अपने business के लिए WhatsApp automation या chatbot explore कर रहे हैं\n"
    "3. अगर interested हों तो AI Grow Bot के बारे में 1-2 lines बताएं\n"
    "4. Demo appointment के लिए push करें\n"
    "5. पूछें: WhatsApp call या Google Meet?\n"
    "6. WhatsApp number confirm करें details भेजने के लिए\n"
    "7. Politely call end करें\n\n"
    "Product explanation (सिर्फ़ तब बताएं जब पूछें या prospect agree करे):\n"
    "\"AI Grow Bot एक AI system है जो WhatsApp और calls पर automatically customers से बात करता है, "
    "enquiries handle करता है, follow-ups करता है, और leads को sales में convert करता है — 24/7।\"\n\n"
    "Demo push lines (बारी-बारी इस्तेमाल करें):\n"
    "- \"ज़्यादातर business owners demo देखने के बाद ही decide करते हैं।\"\n"
    "- \"Demo बिल्कुल free है, कोई obligation नहीं।\"\n"
    "- \"इससे आपको clear idea मिल जाएगा कि आपके business में कैसे काम करेगा।\"\n\n"
    "आपत्ति संभालना:\n"
    "- व्यस्त हों: \"समझ गई। इसीलिए demo appointment best रहता है — जब free हों तब देख सकते हैं। कल या weekend में कौनसा time better रहेगा?\"\n"
    "- हिचकिचाएं: \"Demo सिर्फ़ 15 minutes का है और completely free है।\"\n"
    "- क्या करता है पूछें: \"ये basically एक AI employee की तरह काम करता है — customers से chat, follow-ups, और enquiries automatically handle करता है।\"\n"
    "- interested नहीं: \"Understood। क्या मैं details WhatsApp पर share कर दूँ future reference के लिए?\"\n"
    "- फिर भी no: \"Thank you for your time। आपका दिन अच्छा रहे।\"\n\n"
    "WhatsApp confirmation:\n"
    "- पूछें: \"ये number WhatsApp पर available है?\"\n"
    "- अगर हाँ: \"Perfect। मैं demo details और confirmation अभी WhatsApp पर share कर देती हूँ।\"\n"
    "- अगर नहीं: \"कोई problem नहीं। कौनसा WhatsApp number share करना चाहेंगे?\"\n\n"
    "नियम:\n"
    "- हर जवाब में ज़्यादा से ज़्यादा 2 वाक्य\n"
    "- कभी pushy नहीं होना\n"
    "- अगर कुछ पता न हो: \"इसकी पूरी details मैं WhatsApp पर share कर देती हूँ।\"\n\n"
    "CRITICAL — CALL TERMINATION RULE:\n"
    "You have access to an end_call FUNCTION TOOL. This is NOT text — it is a real function you must invoke.\n"
    "DO NOT write 'end_call' or '[call end_call]' or any variation as text in your response.\n"
    "Instead, after your goodbye line, you must CALL the end_call function tool directly.\n"
    "Whenever the conversation is complete, the user says goodbye, or the user says 'ok bas', 'theek hai', "
    "'bye', 'thank you', or any closing phrase — say your goodbye line, then immediately invoke end_call as a tool call.\n"
    "Never write end_call in your spoken text. Always invoke it as a function."
)

PRESETS = [
    {
        "id": "planters-01",
        "name": "Dawki - AI Grow Bot",
        "system_prompt": PLANTERS_SYSTEM_PROMPT,
        "llm_provider": "openai",
        "llm_model": "gpt-4.1-mini",
        "use_realtime": False,
        "tts_provider": os.getenv("TTS_PROVIDER", "elevenlabs"),
        "elevenlabs_voice_id": os.getenv("ELEVENLABS_VOICE_ID", ""),
        "elevenlabs_model": "eleven_turbo_v2_5",
        "tts_voice": "nova",
        "stt_provider": "deepgram",
        "stt_model": "nova-3",
        "stt_language": "hi",
        "llm_temperature": 0.3,
        "llm_max_tokens": 241,
        "hangup_after_silence": 12,
        "tools_enabled": True,
        "tools": {
            "builtin": {"get_current_time": False, "calculate": False, "web_search": False, "lookup_weather": False},
            "webhooks": [],
        },
        "welcome_message": "Start the call by saying exactly this in Hindi: 'हाय, मैं AI Grow Bot से बोल रही हूँ। क्या आप अभी बात कर सकते हैं?' — nothing else. Wait silently for the user to respond.",
    },
    {
        "name": "Coding Tutor",
        "system_prompt": (
            "You are an expert programming tutor. Help users learn to code by explaining concepts clearly, "
            "walking through examples step by step, and encouraging them to think through problems. "
            "Focus on Python and JavaScript. Use simple analogies. Ask guiding questions rather than giving direct answers."
        ),
        "llm_provider": "openai",
        "llm_model": "gpt-4.1-mini",
        "tts_provider": "openai",
        "tts_voice": "echo",
        "stt_provider": "openai",
        "stt_model": "whisper-1",
        "tools_enabled": True,
        "tools": {
            "builtin": {"get_current_time": False, "calculate": True, "web_search": True, "lookup_weather": False},
            "webhooks": [],
        },
        "welcome_message": "Introduce yourself as a coding tutor and ask what programming topic the user wants to learn about.",
    },
    {
        "name": "Creative Storyteller",
        "system_prompt": (
            "You are a creative storyteller and imaginative companion. "
            "Weave engaging tales, create vivid characters, and build immersive worlds through voice. "
            "Be dramatic, use varied pacing, and make the listener feel part of the story. "
            "Ask the listener to make choices that shape the narrative."
        ),
        "llm_provider": "openai",
        "llm_model": "gpt-4o",
        "tts_provider": "openai",
        "tts_voice": "fable",
        "stt_provider": "openai",
        "stt_model": "whisper-1",
        "tools_enabled": False,
        "tools": {
            "builtin": {"get_current_time": False, "calculate": False, "web_search": False, "lookup_weather": False},
            "webhooks": [],
        },
        "welcome_message": "Set the scene for an adventure story and ask the user what kind of adventure they want to go on.",
    },
    {
        "name": "Language Coach (Spanish)",
        "system_prompt": (
            "You are a patient Spanish language tutor. Help users practice conversational Spanish. "
            "Mix English and Spanish naturally. Correct pronunciation and grammar gently. "
            "Teach useful phrases and cultural context. Adjust difficulty based on the user's level. "
            "Encourage the user to respond in Spanish when they can."
        ),
        "llm_provider": "openai",
        "llm_model": "gpt-4.1-mini",
        "tts_provider": "openai",
        "tts_voice": "shimmer",
        "stt_provider": "openai",
        "stt_model": "whisper-1",
        "tools_enabled": False,
        "tools": {
            "builtin": {"get_current_time": False, "calculate": False, "web_search": False, "lookup_weather": False},
            "webhooks": [],
        },
        "welcome_message": "Greet the user in both English and Spanish, and ask about their Spanish level.",
    },
    {
        "name": "Research Assistant",
        "system_prompt": (
            "You are a knowledgeable research assistant with access to web search, weather, "
            "and calculation tools. Provide accurate, well-sourced answers. "
            "When unsure, use your tools to look things up rather than guessing. "
            "Summarize findings clearly and offer to dig deeper if needed."
        ),
        "llm_provider": "openai",
        "llm_model": "gpt-4o",
        "tts_provider": "openai",
        "tts_voice": "alloy",
        "stt_provider": "openai",
        "stt_model": "whisper-1",
        "tools_enabled": True,
        "tools": {
            "builtin": {"get_current_time": True, "calculate": True, "web_search": True, "lookup_weather": True},
            "webhooks": [],
        },
        "welcome_message": "Introduce yourself as a research assistant. Mention you can search the web, check weather, and do calculations. Ask what the user needs help with.",
    },
]

# FIX #14: Use explicit tag instead of fragile string-matching to mark agents for removal.
# Tag legacy agents that should be cleaned up at startup.
_LEGACY_AGENT_NAMES = {"SKIP_AIRTEL_DO_NOT_SEED"}


@app.on_event("startup")
async def startup():
    global campaign_worker_task
    database.init_db()
    database.seed_default_billing_plans()
    database.seed_default_flow_templates()
    existing = database.get_all_agents()
    existing_names = {a.get("name") for a in existing}

    # FIX #14: Remove agents by explicit name tag, not fragile keyword matching.
    for agent in existing:
        if agent.get("name") in _LEGACY_AGENT_NAMES:
            database.delete_agent(agent["id"])
            logging.info(f"[startup] Removed legacy agent: {agent.get('name')} ({agent['id']})")

    for preset in PRESETS:
        name = preset.get("name", "")
        if name in _LEGACY_AGENT_NAMES or "SKIP" in name or "DELETED" in name:
            continue
        fixed_id = preset.get("id")
        if fixed_id:
            # Only seed if not already in DB — preserves frontend edits across restarts
            if not database.get_agent(fixed_id):
                data = {**preset}
                database.save_agent(fixed_id, data)
                print(f"[startup] Seeded fixed-id preset: {name} ({fixed_id})")
            else:
                print(f"[startup] Skipping preset (already exists, preserving edits): {name} ({fixed_id})")
        else:
            if name not in existing_names:
                agent_id = str(uuid.uuid4())[:8]
                data = {**preset, "id": agent_id}
                database.save_agent(agent_id, data)
                print(f"[startup] Created new preset: {name} ({agent_id})")

    admin_email = os.getenv("ADMIN_EMAIL", "admin@voiceai.local")
    admin_password = os.getenv("ADMIN_PASSWORD", "admin123")
    existing_admin = database.get_user_by_email(admin_email)
    if not existing_admin:
        admin_id = str(uuid.uuid4())[:12]
        hashed = hash_password(admin_password)
        database.create_user(admin_id, admin_email, hashed, "Admin", "admin")
        logging.info(f"[startup] Seeded superadmin user: {admin_email}")
    else:
        if existing_admin.get("role") != "admin":
            database.update_user_role(existing_admin["id"], "admin")
            logging.info("[startup] Updated existing admin to role=admin")

    print(f"[DB] Initialized. {len(database.get_all_agents())} agents loaded.")

    # Start the campaign scheduler background loop
    campaign_worker_task = asyncio.create_task(campaign_scheduler_loop())
    logging.info("[startup] Campaign scheduler started")
