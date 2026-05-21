"""SQLite database module — shared by token_server and agent_worker."""

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime

_raw_db_path = os.getenv("SQLITE_DB_PATH", "./data/hireagent.db")
DB_PATH = os.path.abspath(_raw_db_path)

_local = threading.local()


def _safe_json_loads(raw: str | None, fallback):
    try:
        if raw is None:
            return fallback
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return fallback


def get_connection():
    """Get a thread-local SQLite connection with WAL mode."""
    if not hasattr(_local, "conn") or _local.conn is None:
        os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
        _local.conn = sqlite3.connect(DB_PATH, timeout=10)
        _local.conn.row_factory = sqlite3.Row
        _local.conn.execute("PRAGMA journal_mode=WAL")
        _local.conn.execute("PRAGMA foreign_keys=ON")
    return _local.conn


def init_db():
    """Create tables if they don't exist."""
    conn = get_connection()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            name TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS org_users (
            id TEXT PRIMARY KEY,
            email TEXT UNIQUE,
            name TEXT NOT NULL,
            role TEXT NOT NULL,
            parent_id TEXT REFERENCES org_users(id),
            created_by TEXT REFERENCES org_users(id),
            auth_provider TEXT NOT NULL DEFAULT 'local',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_org_users_parent ON org_users(parent_id);
        CREATE INDEX IF NOT EXISTS idx_org_users_role ON org_users(role);

        CREATE TABLE IF NOT EXISTS agents (
            id TEXT PRIMARY KEY,
            data TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS agent_versions (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            version_number INTEGER NOT NULL,
            stage TEXT NOT NULL DEFAULT 'draft',
            data TEXT NOT NULL,
            changelog TEXT,
            test_report TEXT,
            created_by TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            promoted_at TEXT,
            UNIQUE(agent_id, version_number)
        );
        CREATE INDEX IF NOT EXISTS idx_agent_versions_agent ON agent_versions(agent_id, version_number);
        CREATE INDEX IF NOT EXISTS idx_agent_versions_stage ON agent_versions(agent_id, stage);

        CREATE TABLE IF NOT EXISTS call_history (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            data TEXT NOT NULL,
            cost_data TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS llm_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT,
            agent_id TEXT,
            agent_name TEXT,
            room_name TEXT,
            model TEXT,
            provider TEXT,
            role TEXT,
            prompt TEXT,
            completion TEXT,
            status TEXT DEFAULT 'success',
            error_message TEXT,
            ttft_ms REAL,
            total_latency_ms REAL,
            input_tokens INTEGER,
            output_tokens INTEGER,
            hallucination_score REAL,
            hallucination_reason TEXT,
            sequence_id INTEGER,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE INDEX IF NOT EXISTS idx_llm_obs_agent ON llm_observations(agent_id);
        CREATE INDEX IF NOT EXISTS idx_llm_obs_status ON llm_observations(status);
        CREATE INDEX IF NOT EXISTS idx_llm_obs_created ON llm_observations(created_at);

        CREATE TABLE IF NOT EXISTS structured_kb_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id TEXT NOT NULL,
            kb_name TEXT NOT NULL,
            record_data TEXT NOT NULL,
            search_text TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_skb_agent_kb ON structured_kb_records(agent_id, kb_name);
        CREATE INDEX IF NOT EXISTS idx_skb_search ON structured_kb_records(agent_id, kb_name, search_text);

        CREATE TABLE IF NOT EXISTS structured_kb_metadata (
            agent_id TEXT NOT NULL,
            kb_name TEXT NOT NULL,
            schema_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            PRIMARY KEY (agent_id, kb_name)
        );

        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS inbound_routes (
            id TEXT PRIMARY KEY,
            phone_number TEXT NOT NULL,
            normalized_phone TEXT NOT NULL UNIQUE,
            agent_id TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT 'livekit_sip',
            enabled INTEGER NOT NULL DEFAULT 1,
            livekit_trunk_id TEXT,
            livekit_dispatch_rule_id TEXT,
            data TEXT NOT NULL DEFAULT '{}',
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_inbound_routes_agent ON inbound_routes(agent_id);
        CREATE INDEX IF NOT EXISTS idx_inbound_routes_phone ON inbound_routes(normalized_phone);

        CREATE TABLE IF NOT EXISTS recording_analyses (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            file_path TEXT NOT NULL,
            duration_seconds REAL,
            transcript TEXT,
            analysis TEXT,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS campaigns (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            name TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            from_number TEXT,
            failure_webhook_url TEXT,
            status TEXT NOT NULL DEFAULT 'scheduled',
            schedule_at TEXT,
            csv_columns TEXT,
            total_contacts INTEGER DEFAULT 0,
            processed_contacts INTEGER DEFAULT 0,
            success_contacts INTEGER DEFAULT 0,
            failed_contacts INTEGER DEFAULT 0,
            last_error TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            started_at TEXT,
            completed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_campaigns_user ON campaigns(user_id);
        CREATE INDEX IF NOT EXISTS idx_campaigns_status ON campaigns(status);
        CREATE INDEX IF NOT EXISTS idx_campaigns_schedule ON campaigns(schedule_at);

        CREATE TABLE IF NOT EXISTS campaign_contacts (
            id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
            contact_number TEXT NOT NULL,
            variables TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            provider_call_id TEXT,
            provider_response TEXT,
            last_error TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            attempted_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_campaign_contacts_campaign ON campaign_contacts(campaign_id);
        CREATE INDEX IF NOT EXISTS idx_campaign_contacts_status ON campaign_contacts(status);

        CREATE TABLE IF NOT EXISTS flow_templates (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT,
            category TEXT DEFAULT 'marketing',
            channels_json TEXT,
            trigger_type TEXT DEFAULT 'event',
            nodes_json TEXT NOT NULL,
            edges_json TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_flow_templates_active ON flow_templates(is_active);
        CREATE INDEX IF NOT EXISTS idx_flow_templates_sort ON flow_templates(sort_order);

        CREATE TABLE IF NOT EXISTS journey_flows (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT,
            status TEXT NOT NULL DEFAULT 'draft',
            template_id TEXT,
            entry_channel TEXT DEFAULT 'whatsapp',
            trigger_type TEXT DEFAULT 'manual',
            trigger_config_json TEXT,
            nodes_json TEXT NOT NULL,
            edges_json TEXT NOT NULL,
            settings_json TEXT,
            metrics_json TEXT,
            activepieces_flow_id TEXT,
            activepieces_project_id TEXT,
            activepieces_sync_status TEXT DEFAULT 'not_synced',
            activepieces_synced_at TEXT,
            activepieces_last_error TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            published_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_journey_flows_user ON journey_flows(user_id);
        CREATE INDEX IF NOT EXISTS idx_journey_flows_status ON journey_flows(status);

        CREATE TABLE IF NOT EXISTS journey_flow_runs (
            id TEXT PRIMARY KEY,
            flow_id TEXT NOT NULL REFERENCES journey_flows(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL,
            run_mode TEXT NOT NULL DEFAULT 'test',
            source TEXT NOT NULL DEFAULT 'local',
            external_run_id TEXT,
            status TEXT NOT NULL DEFAULT 'completed',
            summary_json TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            started_at TEXT,
            finished_at TEXT,
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_journey_flow_runs_flow ON journey_flow_runs(flow_id);

        CREATE TABLE IF NOT EXISTS activepieces_settings (
            user_id TEXT PRIMARY KEY,
            base_url TEXT,
            api_key TEXT,
            project_id TEXT,
            folder_id TEXT,
            is_enabled INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS chatwoot_settings (
            user_id TEXT PRIMARY KEY,
            base_url TEXT,
            api_access_token TEXT,
            account_id TEXT,
            inbox_id TEXT,
            is_enabled INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS knowledge_bases (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            rag_id TEXT NOT NULL,
            status TEXT DEFAULT 'processed',
            file_name TEXT,
            file_path TEXT,
            created_by TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_knowledge_bases_rag_id ON knowledge_bases(rag_id);

        CREATE TABLE IF NOT EXISTS billing_plans (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT,
            currency TEXT NOT NULL DEFAULT 'INR',
            amount_monthly INTEGER NOT NULL DEFAULT 0,
            amount_yearly INTEGER,
            razorpay_plan_id_monthly TEXT,
            razorpay_plan_id_yearly TEXT,
            monthly_credits INTEGER NOT NULL DEFAULT 0,
            limits_json TEXT,
            features_json TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_billing_plans_active ON billing_plans(is_active);
        CREATE INDEX IF NOT EXISTS idx_billing_plans_sort ON billing_plans(sort_order);

        CREATE TABLE IF NOT EXISTS customer_subscriptions (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            plan_id TEXT NOT NULL REFERENCES billing_plans(id),
            billing_interval TEXT NOT NULL DEFAULT 'monthly',
            status TEXT NOT NULL DEFAULT 'inactive',
            razorpay_subscription_id TEXT,
            current_start TEXT,
            current_end TEXT,
            cancel_at_cycle_end INTEGER NOT NULL DEFAULT 0,
            cancelled_at TEXT,
            next_renewal_at TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_subscriptions_user ON customer_subscriptions(user_id);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_subscriptions_razorpay
            ON customer_subscriptions(razorpay_subscription_id)
            WHERE razorpay_subscription_id IS NOT NULL;

        CREATE TABLE IF NOT EXISTS billing_transactions (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            plan_id TEXT NOT NULL,
            billing_interval TEXT NOT NULL DEFAULT 'monthly',
            amount INTEGER NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'INR',
            status TEXT NOT NULL DEFAULT 'pending',
            razorpay_payment_id TEXT,
            razorpay_subscription_id TEXT,
            razorpay_signature TEXT,
            failure_reason TEXT,
            metadata TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_billing_tx_user ON billing_transactions(user_id);
        CREATE INDEX IF NOT EXISTS idx_billing_tx_status ON billing_transactions(status);
        CREATE INDEX IF NOT EXISTS idx_billing_tx_sub ON billing_transactions(razorpay_subscription_id);

        CREATE TABLE IF NOT EXISTS billing_invoices (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            subscription_id TEXT REFERENCES customer_subscriptions(id),
            transaction_id TEXT REFERENCES billing_transactions(id),
            amount INTEGER NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT 'INR',
            status TEXT NOT NULL DEFAULT 'open',
            period_start TEXT,
            period_end TEXT,
            provider_invoice_id TEXT,
            provider_payment_id TEXT,
            invoice_number TEXT,
            invoice_url TEXT,
            metadata TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_billing_inv_user ON billing_invoices(user_id);
        CREATE INDEX IF NOT EXISTS idx_billing_inv_sub ON billing_invoices(subscription_id);

        CREATE TABLE IF NOT EXISTS payment_methods (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT 'razorpay',
            provider_method_id TEXT,
            type TEXT,
            brand TEXT,
            last4 TEXT,
            is_default INTEGER NOT NULL DEFAULT 0,
            metadata TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_payment_methods_user ON payment_methods(user_id);

        CREATE TABLE IF NOT EXISTS ai_test_runs (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            scenario_type TEXT DEFAULT 'custom',
            scenario_label TEXT DEFAULT '',
            result TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_ai_test_runs_agent ON ai_test_runs(agent_id);
        CREATE INDEX IF NOT EXISTS idx_ai_test_runs_created ON ai_test_runs(created_at);

        CREATE TABLE IF NOT EXISTS billing_webhook_events (
            id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            event_type TEXT,
            payload TEXT,
            signature TEXT,
            processed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_billing_webhook_provider ON billing_webhook_events(provider, created_at);

        CREATE TABLE IF NOT EXISTS tool_executions (
            id TEXT PRIMARY KEY,
            agent_id TEXT,
            call_id TEXT,
            room_name TEXT,
            tool_name TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            payload_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            response_status INTEGER,
            response_text TEXT,
            error_message TEXT,
            attempts INTEGER NOT NULL DEFAULT 1,
            next_retry_at TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            completed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_tool_exec_agent ON tool_executions(agent_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_tool_exec_call ON tool_executions(call_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_tool_exec_status ON tool_executions(status, updated_at);

        CREATE TABLE IF NOT EXISTS kb_lookup_events (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            kb_name TEXT NOT NULL,
            query TEXT NOT NULL,
            normalized_query TEXT,
            matched INTEGER NOT NULL DEFAULT 0,
            match_type TEXT,
            confidence REAL DEFAULT 0,
            ambiguous INTEGER NOT NULL DEFAULT 0,
            record_summary TEXT,
            candidates_json TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_kb_lookup_agent ON kb_lookup_events(agent_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_kb_lookup_match ON kb_lookup_events(agent_id, kb_name, matched, ambiguous);
    """)

    # Migration: add role column to users table (idempotent)
    try:
        conn.execute("ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'analyst'")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # Column already exists

    def _ensure_column(table_name: str, column_name: str, column_def: str):
        cols = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        existing = {str(c["name"]) for c in cols}
        if column_name in existing:
            return
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_def}")
        conn.commit()

    # Journey flow sync metadata (idempotent for old DBs)
    _ensure_column("journey_flows", "activepieces_flow_id", "TEXT")
    _ensure_column("journey_flows", "activepieces_project_id", "TEXT")
    _ensure_column("journey_flows", "activepieces_sync_status", "TEXT DEFAULT 'not_synced'")
    _ensure_column("journey_flows", "activepieces_synced_at", "TEXT")
    _ensure_column("journey_flows", "activepieces_last_error", "TEXT")

    # Journey flow runs execution metadata (idempotent for old DBs)
    _ensure_column("journey_flow_runs", "source", "TEXT DEFAULT 'local'")
    _ensure_column("journey_flow_runs", "external_run_id", "TEXT")
    _ensure_column("journey_flow_runs", "started_at", "TEXT")
    _ensure_column("journey_flow_runs", "finished_at", "TEXT")
    _ensure_column("journey_flow_runs", "updated_at", "TEXT DEFAULT (datetime('now'))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_journey_flow_runs_external ON journey_flow_runs(external_run_id)")

    # Campaign outcome breakdown columns (idempotent for old DBs)
    _ensure_column("campaign_contacts", "call_outcome", "TEXT")
    _ensure_column("campaigns", "completed_contacts", "INTEGER DEFAULT 0")
    _ensure_column("campaigns", "busy_contacts", "INTEGER DEFAULT 0")
    _ensure_column("campaigns", "no_answer_contacts", "INTEGER DEFAULT 0")
    _ensure_column("tool_executions", "attempts", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column("tool_executions", "next_retry_at", "TEXT")
    _ensure_column("call_history", "cost_data", "TEXT")
    _ensure_agent_versions_table()
    _ensure_kb_lookup_events_table()

    conn.commit()


# ─── Settings ─────────────────────────────────────────────────────

def get_setting(key: str) -> str | None:
    conn = get_connection()
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(key: str, value: str):
    conn = get_connection()
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')",
        (key, value),
    )
    conn.commit()


def get_all_settings() -> dict:
    conn = get_connection()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    return {row["key"]: row["value"] for row in rows}


# ─── Inbound Call Routes ──────────────────────────────────────────

def _row_to_inbound_route(row) -> dict:
    rec = dict(row)
    rec["enabled"] = bool(rec.get("enabled"))
    rec["data"] = _safe_json_loads(rec.get("data"), {})
    return rec


def save_inbound_route(route: dict) -> dict:
    conn = get_connection()
    route_id = route.get("id") or str(uuid.uuid4())[:12]
    data = route.get("data") or {}
    conn.execute(
        """
        INSERT INTO inbound_routes
            (id, phone_number, normalized_phone, agent_id, provider, enabled,
             livekit_trunk_id, livekit_dispatch_rule_id, data)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(normalized_phone) DO UPDATE SET
            phone_number=excluded.phone_number,
            agent_id=excluded.agent_id,
            provider=excluded.provider,
            enabled=excluded.enabled,
            livekit_trunk_id=excluded.livekit_trunk_id,
            livekit_dispatch_rule_id=excluded.livekit_dispatch_rule_id,
            data=excluded.data,
            updated_at=datetime('now')
        """,
        (
            route_id,
            route["phone_number"],
            route["normalized_phone"],
            route["agent_id"],
            route.get("provider") or "livekit_sip",
            1 if route.get("enabled", True) else 0,
            route.get("livekit_trunk_id") or "",
            route.get("livekit_dispatch_rule_id") or "",
            json.dumps(data),
        ),
    )
    conn.commit()
    return get_inbound_route_by_number(route["normalized_phone"], enabled_only=False) or {**route, "id": route_id}


def get_inbound_route(route_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM inbound_routes WHERE id = ?", (route_id,)).fetchone()
    return _row_to_inbound_route(row) if row else None


def get_inbound_route_by_number(normalized_phone: str, enabled_only: bool = True) -> dict | None:
    conn = get_connection()
    if enabled_only:
        row = conn.execute(
            "SELECT * FROM inbound_routes WHERE normalized_phone = ? AND enabled = 1",
            (normalized_phone,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM inbound_routes WHERE normalized_phone = ?",
            (normalized_phone,),
        ).fetchone()
    return _row_to_inbound_route(row) if row else None


def get_all_inbound_routes() -> list[dict]:
    conn = get_connection()
    rows = conn.execute("SELECT * FROM inbound_routes ORDER BY created_at DESC").fetchall()
    return [_row_to_inbound_route(row) for row in rows]


def delete_inbound_route(route_id: str) -> bool:
    conn = get_connection()
    cur = conn.execute("DELETE FROM inbound_routes WHERE id = ?", (route_id,))
    conn.commit()
    return cur.rowcount > 0


# ─── Agent CRUD ───────────────────────────────────────────────────

AGENT_VERSION_STAGES = {"draft", "staging", "production", "archived"}


def _ensure_agent_versions_table():
    conn = get_connection()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS agent_versions (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            version_number INTEGER NOT NULL,
            stage TEXT NOT NULL DEFAULT 'draft',
            data TEXT NOT NULL,
            changelog TEXT,
            test_report TEXT,
            created_by TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            promoted_at TEXT,
            UNIQUE(agent_id, version_number)
        );
        CREATE INDEX IF NOT EXISTS idx_agent_versions_agent ON agent_versions(agent_id, version_number);
        CREATE INDEX IF NOT EXISTS idx_agent_versions_stage ON agent_versions(agent_id, stage);
    """)
    conn.commit()


def _row_to_agent_version(row) -> dict:
    data = _safe_json_loads(row["data"], {})
    test_report = _safe_json_loads(row["test_report"], None)
    return {
        "id": row["id"],
        "agent_id": row["agent_id"],
        "version_number": row["version_number"],
        "stage": row["stage"],
        "data": data,
        "changelog": row["changelog"] or "",
        "test_report": test_report,
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "promoted_at": row["promoted_at"],
    }


def get_all_agents() -> list[dict]:
    conn = get_connection()
    rows = conn.execute("SELECT id, data FROM agents ORDER BY created_at").fetchall()
    return [json.loads(row["data"]) for row in rows]


def get_agent(agent_id: str) -> dict | None:
    import logging
    logger = logging.getLogger("database")
    conn = get_connection()
    logger.debug(f"[DB] get_agent('{agent_id}') using DB_PATH={DB_PATH}")
    row = conn.execute("SELECT data FROM agents WHERE id = ?", (agent_id,)).fetchone()
    if row:
        logger.debug(f"[DB] Found agent '{agent_id}'")
    else:
        # Debug: list all agent IDs
        all_rows = conn.execute("SELECT id FROM agents").fetchall()
        all_ids = [r["id"] for r in all_rows]
        logger.warning(f"[DB] Agent '{agent_id}' NOT FOUND. Available IDs: {all_ids}")
    return json.loads(row["data"]) if row else None


def save_agent(agent_id: str, data: dict):
    conn = get_connection()
    conn.execute(
        "INSERT INTO agents (id, data) VALUES (?, ?) "
        "ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=datetime('now')",
        (agent_id, json.dumps(data)),
    )
    conn.commit()


def get_agent_versions(agent_id: str) -> list[dict]:
    _ensure_agent_versions_table()
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM agent_versions WHERE agent_id = ? ORDER BY version_number DESC",
        (agent_id,),
    ).fetchall()
    return [_row_to_agent_version(row) for row in rows]


def get_agent_version(agent_id: str, version_id_or_stage: str) -> dict | None:
    _ensure_agent_versions_table()
    conn = get_connection()
    row = conn.execute(
        """
        SELECT * FROM agent_versions
        WHERE agent_id = ? AND (id = ? OR stage = ?)
        ORDER BY version_number DESC
        LIMIT 1
        """,
        (agent_id, version_id_or_stage, version_id_or_stage),
    ).fetchone()
    return _row_to_agent_version(row) if row else None


def create_agent_version(
    agent_id: str,
    data: dict | None = None,
    *,
    stage: str = "draft",
    changelog: str = "",
    created_by: str | None = None,
    test_report: dict | None = None,
) -> dict:
    stage = (stage or "draft").lower()
    if stage not in AGENT_VERSION_STAGES:
        raise ValueError(f"Invalid agent version stage: {stage}")
    if data is None:
        data = get_agent(agent_id)
    if not data:
        raise ValueError(f"Agent not found: {agent_id}")

    _ensure_agent_versions_table()
    conn = get_connection()
    row = conn.execute(
        "SELECT COALESCE(MAX(version_number), 0) + 1 AS next_version FROM agent_versions WHERE agent_id = ?",
        (agent_id,),
    ).fetchone()
    version_number = int(row["next_version"] or 1)
    version_id = str(uuid.uuid4())[:12]

    if stage in ("staging", "production"):
        conn.execute(
            "UPDATE agent_versions SET stage = 'archived' WHERE agent_id = ? AND stage = ?",
            (agent_id, stage),
        )

    conn.execute(
        """
        INSERT INTO agent_versions
            (id, agent_id, version_number, stage, data, changelog, test_report, created_by, promoted_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, CASE WHEN ? IN ('staging', 'production') THEN datetime('now') ELSE NULL END)
        """,
        (
            version_id,
            agent_id,
            version_number,
            stage,
            json.dumps(data),
            changelog,
            json.dumps(test_report) if test_report is not None else None,
            created_by,
            stage,
        ),
    )
    conn.commit()
    created = get_agent_version(agent_id, version_id)
    return created or {}


def promote_agent_version(
    agent_id: str,
    version_id: str,
    stage: str,
    *,
    changelog: str = "",
    promoted_by: str | None = None,
    test_report: dict | None = None,
) -> dict:
    stage = (stage or "").lower()
    if stage not in ("staging", "production"):
        raise ValueError("Stage must be staging or production")

    _ensure_agent_versions_table()
    conn = get_connection()
    source = conn.execute(
        "SELECT * FROM agent_versions WHERE agent_id = ? AND id = ?",
        (agent_id, version_id),
    ).fetchone()
    if not source:
        raise ValueError(f"Agent version not found: {version_id}")

    conn.execute(
        "UPDATE agent_versions SET stage = 'archived' WHERE agent_id = ? AND stage = ?",
        (agent_id, stage),
    )
    conn.execute(
        """
        UPDATE agent_versions
        SET stage = ?,
            changelog = COALESCE(NULLIF(?, ''), changelog),
            test_report = COALESCE(?, test_report),
            created_by = COALESCE(?, created_by),
            promoted_at = datetime('now')
        WHERE agent_id = ? AND id = ?
        """,
        (
            stage,
            changelog,
            json.dumps(test_report) if test_report is not None else None,
            promoted_by,
            agent_id,
            version_id,
        ),
    )
    conn.commit()
    promoted = get_agent_version(agent_id, version_id)
    if promoted and stage == "production":
        production_data = dict(promoted.get("data") or {})
        production_data["id"] = agent_id
        production_data["agent_version"] = promoted["version_number"]
        production_data["agent_version_id"] = promoted["id"]
        production_data["agent_stage"] = "production"
        save_agent(agent_id, production_data)
        promoted["data"] = production_data
    return promoted or {}


def get_agent_for_runtime(agent_id: str) -> dict | None:
    production = get_agent_version(agent_id, "production")
    if production and production.get("data"):
        data = dict(production["data"])
        data["id"] = agent_id
        data["agent_version"] = production["version_number"]
        data["agent_version_id"] = production["id"]
        data["agent_stage"] = "production"
        return data
    agent = get_agent(agent_id)
    if agent:
        agent = dict(agent)
        agent.setdefault("agent_stage", "draft")
    return agent


def delete_agent(agent_id: str) -> bool:
    conn = get_connection()
    _ensure_agent_versions_table()
    conn.execute("DELETE FROM agent_versions WHERE agent_id = ?", (agent_id,))
    cur = conn.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
    conn.commit()
    return cur.rowcount > 0


# ─── AI Test Runs ─────────────────────────────────────────────────

def save_test_run(run_id: str, agent_id: str, scenario_type: str, scenario_label: str, result: dict):
    conn = get_connection()
    conn.execute(
        "INSERT INTO ai_test_runs (id, agent_id, scenario_type, scenario_label, result) VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(id) DO UPDATE SET result=excluded.result",
        (run_id, agent_id, scenario_type, scenario_label, json.dumps(result)),
    )
    conn.commit()


def get_test_runs(agent_id: str, limit: int = 20) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT id, agent_id, scenario_type, scenario_label, result, created_at"
        " FROM ai_test_runs WHERE agent_id = ? ORDER BY created_at DESC LIMIT ?",
        (agent_id, limit),
    ).fetchall()
    out = []
    for r in rows:
        rec = dict(r)
        rec["result"] = _safe_json_loads(rec.get("result"), {})
        out.append(rec)
    return out


# ─── User CRUD ────────────────────────────────────────────────────

def get_user_by_email(email: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    return dict(row) if row else None


def get_user_by_id(user_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return dict(row) if row else None


def create_user(user_id: str, email: str, password_hash: str, name: str, role: str = "analyst"):
    conn = get_connection()
    conn.execute(
        "INSERT INTO users (id, email, password_hash, name, role) VALUES (?, ?, ?, ?, ?)",
        (user_id, email, password_hash, name, role),
    )
    conn.commit()


def update_user_role(user_id: str, role: str):
    conn = get_connection()
    conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
    conn.commit()


# ─── Org User Hierarchy (RBAC) ───────────────────────────────────

def get_org_user(user_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM org_users WHERE id = ?", (user_id,)).fetchone()
    return dict(row) if row else None


def list_org_users() -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM org_users ORDER BY datetime(created_at) ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def upsert_org_user_from_auth(
    user_id: str,
    email: str | None,
    name: str,
    role: str,
    auth_provider: str = "keycloak",
):
    """Upsert org user from an authenticated token without overriding hierarchy links."""
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO org_users (id, email, name, role, auth_provider, is_active)
        VALUES (?, ?, ?, ?, ?, 1)
        ON CONFLICT(id) DO UPDATE SET
            email=excluded.email,
            name=excluded.name,
            role=excluded.role,
            auth_provider=excluded.auth_provider,
            is_active=1,
            updated_at=datetime('now')
        """,
        (user_id, email, name, role, auth_provider),
    )
    conn.commit()


def create_org_user(
    user_id: str,
    email: str | None,
    name: str,
    role: str,
    parent_id: str | None = None,
    created_by: str | None = None,
    auth_provider: str = "keycloak",
):
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO org_users (id, email, name, role, parent_id, created_by, auth_provider, is_active)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (user_id, email, name, role, parent_id, created_by, auth_provider),
    )
    conn.commit()


def update_org_user(user_id: str, data: dict) -> dict | None:
    conn = get_connection()
    allowed = ("email", "name", "role", "parent_id", "created_by", "auth_provider", "is_active")
    sets, params = [], []
    for key in allowed:
        if key in data:
            sets.append(f"{key} = ?")
            params.append(data[key])
    if not sets:
        return get_org_user(user_id)
    sets.append("updated_at = datetime('now')")
    params.append(user_id)
    conn.execute(f"UPDATE org_users SET {', '.join(sets)} WHERE id = ?", params)
    conn.commit()
    return get_org_user(user_id)


def delete_org_user(user_id: str) -> bool:
    conn = get_connection()
    cur = conn.execute("DELETE FROM org_users WHERE id = ?", (user_id,))
    conn.commit()
    return cur.rowcount > 0


def get_org_descendant_ids(root_user_id: str) -> list[str]:
    """Return recursive descendants for a given org user id (excluding root)."""
    conn = get_connection()
    descendants: list[str] = []
    queue = [root_user_id]
    seen = {root_user_id}
    while queue:
        parent = queue.pop(0)
        rows = conn.execute("SELECT id FROM org_users WHERE parent_id = ?", (parent,)).fetchall()
        for row in rows:
            child_id = row["id"]
            if child_id in seen:
                continue
            seen.add(child_id)
            descendants.append(child_id)
            queue.append(child_id)
    return descendants


# ─── Call History ─────────────────────────────────────────────────

def save_call(call_id: str, agent_id: str, data: dict, cost_data: dict | None = None):
    conn = get_connection()
    conn.execute(
        "INSERT INTO call_history (id, agent_id, data, cost_data) VALUES (?, ?, ?, ?)",
        (call_id, agent_id, json.dumps(data, default=str), json.dumps(cost_data) if cost_data else None),
    )
    conn.commit()


def get_calls_for_agent(agent_id: str, limit: int = 20) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT id, data, cost_data FROM call_history WHERE agent_id = ? ORDER BY created_at DESC LIMIT ?",
        (agent_id, limit),
    ).fetchall()
    result = []
    for row in rows:
        call = json.loads(row["data"])
        call["call_id"] = row["id"]
        if row["cost_data"]:
            call["cost_data"] = json.loads(row["cost_data"])
        result.append(call)
    return result


def get_all_calls(limit: int = 50) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT id, data, cost_data FROM call_history ORDER BY created_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    result = []
    for row in rows:
        call = json.loads(row["data"])
        call["call_id"] = row["id"]
        if row["cost_data"]:
            call["cost_data"] = json.loads(row["cost_data"])
        result.append(call)
    return result


def get_call(call_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT id, data, cost_data FROM call_history WHERE id = ?", (call_id,)).fetchone()
    if row:
        call = json.loads(row["data"])
        call["call_id"] = row["id"]
        if row["cost_data"]:
            call["cost_data"] = json.loads(row["cost_data"])
        return call
    return None


def save_call_update(call_id: str, data: dict, cost_data: dict | None = None):
    """Update an existing call record's data and optionally cost data."""
    conn = get_connection()
    if cost_data is not None:
        conn.execute(
            "UPDATE call_history SET data = ?, cost_data = ? WHERE id = ?",
            (json.dumps(data, default=str), json.dumps(cost_data), call_id),
        )
    else:
        conn.execute(
            "UPDATE call_history SET data = ? WHERE id = ?",
            (json.dumps(data, default=str), call_id),
        )
    conn.commit()


def update_call_cost(call_id: str, cost_data: dict):
    """Update only the cost data for a call."""
    conn = get_connection()
    conn.execute(
        "UPDATE call_history SET cost_data = ? WHERE id = ?",
        (json.dumps(cost_data), call_id),
    )
    conn.commit()


# ─── Tool Executions / Idempotency ─────────────────────────────────────────

def _ensure_tool_executions_table():
    conn = get_connection()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS tool_executions (
            id TEXT PRIMARY KEY,
            agent_id TEXT,
            call_id TEXT,
            room_name TEXT,
            tool_name TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            payload_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            response_status INTEGER,
            response_text TEXT,
            error_message TEXT,
            attempts INTEGER NOT NULL DEFAULT 1,
            next_retry_at TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            completed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_tool_exec_agent ON tool_executions(agent_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_tool_exec_call ON tool_executions(call_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_tool_exec_status ON tool_executions(status, updated_at);
    """)
    conn.commit()


def get_tool_execution(idempotency_key: str) -> dict | None:
    _ensure_tool_executions_table()
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM tool_executions WHERE idempotency_key = ?",
        (idempotency_key,),
    ).fetchone()
    return dict(row) if row else None


def begin_tool_execution(
    *,
    agent_id: str,
    call_id: str,
    room_name: str,
    tool_name: str,
    idempotency_key: str,
    payload: dict,
) -> dict:
    """Create or resume a tool execution.

    Returns a dict with:
      allowed: bool
      reason: str
      record: dict

    Existing success/pending records block duplicate external calls.
    Existing failed records are moved back to pending and allowed as retries.
    """
    _ensure_tool_executions_table()
    conn = get_connection()
    existing = get_tool_execution(idempotency_key)
    if existing:
        status = str(existing.get("status") or "")
        if status in {"success", "pending"}:
            return {"allowed": False, "reason": f"existing_{status}", "record": existing}
        conn.execute(
            """
            UPDATE tool_executions
            SET status='pending',
                payload_json=?,
                error_message=NULL,
                response_status=NULL,
                response_text=NULL,
                attempts=COALESCE(attempts, 0) + 1,
                updated_at=datetime('now'),
                completed_at=NULL
            WHERE idempotency_key=?
            """,
            (json.dumps(payload, ensure_ascii=False, default=str), idempotency_key),
        )
        conn.commit()
        return {"allowed": True, "reason": "retry_failed", "record": get_tool_execution(idempotency_key)}

    execution_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO tool_executions
        (id, agent_id, call_id, room_name, tool_name, idempotency_key, payload_json, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
        """,
        (
            execution_id,
            agent_id,
            call_id,
            room_name,
            tool_name,
            idempotency_key,
            json.dumps(payload, ensure_ascii=False, default=str),
        ),
    )
    conn.commit()
    return {"allowed": True, "reason": "created", "record": get_tool_execution(idempotency_key)}


def finish_tool_execution(
    idempotency_key: str,
    *,
    status: str,
    response_status: int | None = None,
    response_text: str | None = None,
    error_message: str | None = None,
) -> dict | None:
    _ensure_tool_executions_table()
    conn = get_connection()
    conn.execute(
        """
        UPDATE tool_executions
        SET status=?,
            response_status=?,
            response_text=?,
            error_message=?,
            updated_at=datetime('now'),
            completed_at=datetime('now')
        WHERE idempotency_key=?
        """,
        (status, response_status, response_text, error_message, idempotency_key),
    )
    conn.commit()
    return get_tool_execution(idempotency_key)


def list_retryable_tool_executions(limit: int = 20, max_attempts: int = 3) -> list[dict]:
    _ensure_tool_executions_table()
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM tool_executions
        WHERE status = 'failed'
          AND COALESCE(attempts, 0) < ?
          AND (next_retry_at IS NULL OR next_retry_at <= datetime('now'))
        ORDER BY updated_at ASC
        LIMIT ?
        """,
        (int(max_attempts), int(limit)),
    ).fetchall()
    return [dict(row) for row in rows]


# ─── KB Lookup Events / Health ────────────────────────────────────

def _ensure_kb_lookup_events_table():
    conn = get_connection()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS kb_lookup_events (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            kb_name TEXT NOT NULL,
            query TEXT NOT NULL,
            normalized_query TEXT,
            matched INTEGER NOT NULL DEFAULT 0,
            match_type TEXT,
            confidence REAL DEFAULT 0,
            ambiguous INTEGER NOT NULL DEFAULT 0,
            record_summary TEXT,
            candidates_json TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_kb_lookup_agent ON kb_lookup_events(agent_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_kb_lookup_match ON kb_lookup_events(agent_id, kb_name, matched, ambiguous);
    """)
    conn.commit()


def save_kb_lookup_event(
    *,
    agent_id: str,
    kb_name: str,
    query: str,
    normalized_query: str | None = None,
    matched: bool = False,
    match_type: str | None = None,
    confidence: float = 0.0,
    ambiguous: bool = False,
    record_summary: str | None = None,
    candidates: list[dict] | None = None,
) -> dict:
    _ensure_kb_lookup_events_table()
    conn = get_connection()
    event_id = str(uuid.uuid4())[:12]
    conn.execute(
        """
        INSERT INTO kb_lookup_events
            (id, agent_id, kb_name, query, normalized_query, matched, match_type,
             confidence, ambiguous, record_summary, candidates_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            agent_id,
            kb_name,
            query,
            normalized_query,
            1 if matched else 0,
            match_type,
            float(confidence or 0.0),
            1 if ambiguous else 0,
            record_summary,
            json.dumps(candidates or []),
        ),
    )
    conn.commit()
    return {"id": event_id}


def get_kb_lookup_health(agent_id: str | None = None, kb_name: str | None = None, limit: int = 20) -> dict:
    _ensure_kb_lookup_events_table()
    conn = get_connection()
    where = []
    params: list = []
    if agent_id:
        where.append("agent_id = ?")
        params.append(agent_id)
    if kb_name:
        where.append("kb_name = ?")
        params.append(kb_name)
    where_sql = "WHERE " + " AND ".join(where) if where else ""

    totals = conn.execute(
        f"""
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN matched = 1 THEN 1 ELSE 0 END) AS matched,
            SUM(CASE WHEN matched = 0 THEN 1 ELSE 0 END) AS no_match,
            SUM(CASE WHEN ambiguous = 1 THEN 1 ELSE 0 END) AS ambiguous,
            AVG(confidence) AS avg_confidence
        FROM kb_lookup_events
        {where_sql}
        """,
        params,
    ).fetchone()

    def _grouped(extra_where: str) -> list[dict]:
        extra = f"{where_sql} AND {extra_where}" if where_sql else f"WHERE {extra_where}"
        rows = conn.execute(
            f"""
            SELECT query, normalized_query, kb_name, COUNT(*) AS count, MAX(created_at) AS last_seen_at
            FROM kb_lookup_events
            {extra}
            GROUP BY kb_name, normalized_query, query
            ORDER BY count DESC, last_seen_at DESC
            LIMIT ?
            """,
            [*params, limit],
        ).fetchall()
        return [dict(row) for row in rows]

    total = int(totals["total"] or 0)
    matched_count = int(totals["matched"] or 0)
    return {
        "total": total,
        "matched": matched_count,
        "no_match": int(totals["no_match"] or 0),
        "ambiguous": int(totals["ambiguous"] or 0),
        "match_rate": round(matched_count / total, 3) if total else 0.0,
        "avg_confidence": round(float(totals["avg_confidence"] or 0.0), 3),
        "top_no_match": _grouped("matched = 0 AND ambiguous = 0"),
        "top_ambiguous": _grouped("ambiguous = 1"),
    }


def find_call_by_call_sid(call_sid: str) -> dict | None:
    """Find a call record by IVR call_sid (stored inside data JSON)."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT id, data FROM call_history ORDER BY created_at DESC LIMIT 50"
    ).fetchall()
    for row in rows:
        call = json.loads(row["data"])
        if call.get("call_sid") == call_sid:
            call["call_id"] = row["id"]
            return call
    return None


# ─── LLM Observations ────────────────────────────────────────────

def save_llm_observation(obs: dict):
    """Insert an LLM observation record."""
    conn = get_connection()
    conn.execute(
        """INSERT INTO llm_observations
           (run_id, agent_id, agent_name, room_name, model, provider, role,
            prompt, completion, status, error_message,
            ttft_ms, total_latency_ms, input_tokens, output_tokens,
            hallucination_score, hallucination_reason, sequence_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            obs.get("run_id"), obs.get("agent_id"), obs.get("agent_name"),
            obs.get("room_name"), obs.get("model"), obs.get("provider"),
            obs.get("role"), obs.get("prompt"), obs.get("completion"),
            obs.get("status", "success"), obs.get("error_message"),
            obs.get("ttft_ms"), obs.get("total_latency_ms"),
            obs.get("input_tokens"), obs.get("output_tokens"),
            obs.get("hallucination_score"), obs.get("hallucination_reason"),
            obs.get("sequence_id"),
        ),
    )
    conn.commit()


def get_llm_observations(
    agent_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict]:
    """Query LLM observations with optional filters."""
    conn = get_connection()
    clauses, params = [], []
    if agent_id:
        clauses.append("agent_id = ?")
        params.append(agent_id)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM llm_observations {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    ).fetchall()
    return [dict(r) for r in rows]


def get_llm_observation_stats(agent_id: str | None = None) -> dict:
    """Aggregate stats: counts, avg latency, error rate, hallucination rate."""
    conn = get_connection()
    where_clause = "WHERE agent_id = ?" if agent_id else ""
    params = (agent_id,) if agent_id else ()

    row = conn.execute(
        f"""SELECT
                COUNT(*) as total,
                SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) as successes,
                SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) as errors,
                AVG(total_latency_ms) as avg_latency_ms,
                AVG(ttft_ms) as avg_ttft_ms,
                MIN(total_latency_ms) as min_latency_ms,
                MAX(total_latency_ms) as max_latency_ms,
                AVG(CASE WHEN hallucination_score IS NOT NULL THEN hallucination_score END) as avg_hallucination_score,
                SUM(CASE WHEN hallucination_score > 0.7 THEN 1 ELSE 0 END) as high_hallucination_count,
                SUM(input_tokens) as total_input_tokens,
                SUM(output_tokens) as total_output_tokens
            FROM llm_observations {where_clause}""",
        params,
    ).fetchone()
    return dict(row) if row else {}


def get_llm_latency_timeseries(agent_id: str | None = None, limit: int = 200) -> list[dict]:
    """Get latency data points for charting."""
    conn = get_connection()
    where_clause = "WHERE agent_id = ?" if agent_id else ""
    params = (agent_id,) if agent_id else ()
    rows = conn.execute(
        f"""SELECT created_at, total_latency_ms, ttft_ms, model, status, hallucination_score
            FROM llm_observations {where_clause}
            ORDER BY created_at DESC LIMIT ?""",
        (*params, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def get_llm_model_breakdown(agent_id: str | None = None) -> list[dict]:
    """Breakdown by model: count, avg latency, error rate."""
    conn = get_connection()
    where_clause = "WHERE agent_id = ?" if agent_id else ""
    params = (agent_id,) if agent_id else ()
    rows = conn.execute(
        f"""SELECT model,
                COUNT(*) as count,
                AVG(total_latency_ms) as avg_latency_ms,
                AVG(ttft_ms) as avg_ttft_ms,
                SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) as errors,
                SUM(input_tokens) as total_input_tokens,
                SUM(output_tokens) as total_output_tokens
            FROM llm_observations {where_clause}
            GROUP BY model ORDER BY count DESC""",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def clear_llm_observations(agent_id: str | None = None) -> int:
    """Delete LLM observations. If agent_id is given, only delete for that agent. Returns count deleted."""
    conn = get_connection()
    if agent_id:
        cur = conn.execute("DELETE FROM llm_observations WHERE agent_id = ?", (agent_id,))
    else:
        cur = conn.execute("DELETE FROM llm_observations")
    conn.commit()
    return cur.rowcount


# ─── Recording Analyses ──────────────────────────────────────────

def save_recording_analysis(record: dict):
    conn = get_connection()
    conn.execute(
        """INSERT INTO recording_analyses (id, user_id, filename, file_path, duration_seconds, transcript, analysis, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            record["id"], record["user_id"], record["filename"], record["file_path"],
            record.get("duration_seconds"), record.get("transcript"),
            json.dumps(record["analysis"]) if record.get("analysis") else None,
            record.get("status", "pending"),
        ),
    )
    conn.commit()


def get_recording_analyses(user_id: str) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM recording_analyses WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,),
    ).fetchall()
    result = []
    for row in rows:
        d = dict(row)
        if d.get("analysis"):
            try:
                d["analysis"] = json.loads(d["analysis"])
            except (json.JSONDecodeError, TypeError):
                pass
        result.append(d)
    return result


def get_recording_analysis(record_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM recording_analyses WHERE id = ?", (record_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    if d.get("analysis"):
        try:
            d["analysis"] = json.loads(d["analysis"])
        except (json.JSONDecodeError, TypeError):
            pass
    return d


def update_recording_analysis(record_id: str, data: dict):
    conn = get_connection()
    sets, params = [], []
    for key in ("transcript", "analysis", "status", "duration_seconds"):
        if key in data:
            sets.append(f"{key} = ?")
            if key == "analysis":
                params.append(json.dumps(data[key]) if data[key] else None)
            else:
                params.append(data[key])
    if not sets:
        return
    params.append(record_id)
    conn.execute(f"UPDATE recording_analyses SET {', '.join(sets)} WHERE id = ?", params)
    conn.commit()


# ─── Knowledge Base CRUD ─────────────────────────────────────────

def create_knowledge_base(data: dict) -> dict:
    conn = get_connection()
    kb_id = data.get("id") or str(uuid.uuid4())[:12]
    conn.execute(
        """INSERT INTO knowledge_bases
           (id, name, rag_id, status, file_name, file_path, created_by)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            kb_id,
            data["name"],
            data["rag_id"],
            data.get("status", "processed"),
            data.get("file_name"),
            data.get("file_path"),
            data.get("created_by"),
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM knowledge_bases WHERE id = ?", (kb_id,)).fetchone()
    return dict(row)


def get_knowledge_base(kb_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM knowledge_bases WHERE id = ?", (kb_id,)).fetchone()
    return dict(row) if row else None


def list_knowledge_bases(user_id: str | None = None) -> list[dict]:
    conn = get_connection()
    if user_id:
        rows = conn.execute(
            "SELECT * FROM knowledge_bases WHERE created_by = ? ORDER BY datetime(created_at) DESC",
            (user_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM knowledge_bases ORDER BY datetime(created_at) DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_knowledge_bases_by_ids(kb_ids: list[str]) -> list[dict]:
    if not kb_ids:
        return []
    conn = get_connection()
    placeholders = ",".join("?" for _ in kb_ids)
    rows = conn.execute(
        f"SELECT * FROM knowledge_bases WHERE id IN ({placeholders})",
        kb_ids,
    ).fetchall()
    lookup = {r["id"]: dict(r) for r in rows}
    return [lookup[k] for k in kb_ids if k in lookup]


def delete_knowledge_base(kb_id: str) -> bool:
    conn = get_connection()
    cur = conn.execute("DELETE FROM knowledge_bases WHERE id = ?", (kb_id,))
    conn.commit()
    return cur.rowcount > 0


# ─── Customer CRUD ───────────────────────────────────────────────

def find_or_create_customer(phone: str | None = None, email: str | None = None, name: str | None = None) -> dict:
    """Lookup by phone then email, create if not found."""
    conn = get_connection()
    row = None
    if phone:
        row = conn.execute("SELECT * FROM customers WHERE phone = ?", (phone,)).fetchone()
    if not row and email:
        row = conn.execute("SELECT * FROM customers WHERE email = ?", (email,)).fetchone()
    if row:
        return dict(row)
    cid = str(uuid.uuid4())[:12]
    conn.execute(
        "INSERT INTO customers (id, phone, email, name) VALUES (?, ?, ?, ?)",
        (cid, phone, email, name or phone or email or "Unknown"),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone())


def get_customer(customer_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
    return dict(row) if row else None


def get_all_customers() -> list[dict]:
    conn = get_connection()
    rows = conn.execute("SELECT * FROM customers ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]


def search_customers(q: str) -> list[dict]:
    conn = get_connection()
    like = f"%{q}%"
    rows = conn.execute(
        "SELECT * FROM customers WHERE name LIKE ? OR phone LIKE ? OR email LIKE ? ORDER BY created_at DESC",
        (like, like, like),
    ).fetchall()
    return [dict(r) for r in rows]


def update_customer(customer_id: str, data: dict) -> dict | None:
    conn = get_connection()
    sets, params = [], []
    for key in ("phone", "email", "name", "metadata"):
        if key in data:
            sets.append(f"{key} = ?")
            params.append(json.dumps(data[key]) if key == "metadata" else data[key])
    if not sets:
        return get_customer(customer_id)
    params.append(customer_id)
    conn.execute(f"UPDATE customers SET {', '.join(sets)} WHERE id = ?", params)
    conn.commit()
    return get_customer(customer_id)


def delete_customer(customer_id: str) -> bool:
    conn = get_connection()
    row = conn.execute("SELECT id FROM customers WHERE id = ?", (customer_id,)).fetchone()
    if not row:
        return False
    try:
        conn.execute("BEGIN")
        conv_rows = conn.execute(
            "SELECT id FROM conversations WHERE customer_id = ?",
            (customer_id,),
        ).fetchall()
        conv_ids = [r["id"] for r in conv_rows]
        if conv_ids:
            placeholders = ",".join("?" for _ in conv_ids)
            conn.execute(
                f"DELETE FROM messages WHERE conversation_id IN ({placeholders})",
                conv_ids,
            )
            conn.execute("DELETE FROM conversations WHERE customer_id = ?", (customer_id,))
        cur = conn.execute("DELETE FROM customers WHERE id = ?", (customer_id,))
        conn.commit()
        return cur.rowcount > 0
    except Exception:
        conn.rollback()
        raise


# ─── Conversation CRUD ───────────────────────────────────────────

def find_or_create_conversation(agent_id: str, customer_id: str) -> dict:
    """Upsert on unique (agent_id, customer_id) index."""
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM conversations WHERE agent_id = ? AND customer_id = ?",
        (agent_id, customer_id),
    ).fetchone()
    if row:
        return dict(row)
    cid = str(uuid.uuid4())[:12]
    conn.execute(
        "INSERT INTO conversations (id, agent_id, customer_id) VALUES (?, ?, ?)",
        (cid, agent_id, customer_id),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM conversations WHERE id = ?", (cid,)).fetchone())


def get_conversation(conversation_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
    return dict(row) if row else None


def get_conversations_for_customer(customer_id: str) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM conversations WHERE customer_id = ? ORDER BY updated_at DESC",
        (customer_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_conversations_for_agent(agent_id: str) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM conversations WHERE agent_id = ? ORDER BY updated_at DESC",
        (agent_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def update_conversation_preview(conversation_id: str, preview: str):
    conn = get_connection()
    conn.execute(
        "UPDATE conversations SET last_message_preview = ?, updated_at = datetime('now') WHERE id = ?",
        (preview, conversation_id),
    )
    conn.commit()


# ─── Message CRUD ────────────────────────────────────────────────

def save_message(conversation_id: str, role: str, content: str, source: str = "chat", call_id: str | None = None) -> dict:
    conn = get_connection()
    mid = str(uuid.uuid4())[:12]
    conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, source, call_id) VALUES (?, ?, ?, ?, ?, ?)",
        (mid, conversation_id, role, content, source, call_id),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM messages WHERE id = ?", (mid,)).fetchone())


def get_messages(conversation_id: str, limit: int = 100) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM ("
        "  SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at DESC LIMIT ?"
        ") ORDER BY created_at ASC",
        (conversation_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def get_messages_for_call(call_id: str) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM messages WHERE call_id = ? ORDER BY created_at ASC",
        (call_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# ─── Campaign CRUD ───────────────────────────────────────────────

def create_campaign(campaign: dict, contacts: list[dict]) -> dict:
    conn = get_connection()
    campaign_id = campaign.get("id") or str(uuid.uuid4())[:12]
    try:
        conn.execute("BEGIN")
        conn.execute(
            """INSERT INTO campaigns
               (id, user_id, name, agent_id, from_number, failure_webhook_url, status, schedule_at, csv_columns, total_contacts)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                campaign_id,
                campaign["user_id"],
                campaign["name"],
                campaign["agent_id"],
                campaign.get("from_number"),
                campaign.get("failure_webhook_url"),
                campaign.get("status", "scheduled"),
                campaign.get("schedule_at"),
                json.dumps(campaign.get("csv_columns") or []),
                len(contacts),
            ),
        )
        for c in contacts:
            cid = str(uuid.uuid4())[:12]
            conn.execute(
                """INSERT INTO campaign_contacts
                   (id, campaign_id, contact_number, variables, status)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    cid,
                    campaign_id,
                    c["contact_number"],
                    json.dumps(c.get("variables") or {}),
                    "pending",
                ),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_campaign(campaign_id)


def get_campaign(campaign_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    try:
        d["csv_columns"] = json.loads(d.get("csv_columns") or "[]")
    except (json.JSONDecodeError, TypeError):
        d["csv_columns"] = []
    return d


def list_campaigns(user_id: str, limit: int = 100) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM campaigns WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()
    result = []
    for row in rows:
        d = dict(row)
        try:
            d["csv_columns"] = json.loads(d.get("csv_columns") or "[]")
        except (json.JSONDecodeError, TypeError):
            d["csv_columns"] = []
        result.append(d)
    return result


def get_campaign_contact(contact_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM campaign_contacts WHERE id = ?", (contact_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    try:
        d["variables"] = json.loads(d.get("variables") or "{}")
    except (json.JSONDecodeError, TypeError):
        d["variables"] = {}
    return d


def list_campaign_contacts(campaign_id: str, limit: int = 500) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM campaign_contacts WHERE campaign_id = ? ORDER BY created_at ASC LIMIT ?",
        (campaign_id, limit),
    ).fetchall()
    result = []
    for row in rows:
        d = dict(row)
        try:
            d["variables"] = json.loads(d.get("variables") or "{}")
        except (json.JSONDecodeError, TypeError):
            d["variables"] = {}
        result.append(d)
    return result


def get_due_campaigns() -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM campaigns WHERE status IN ('scheduled','running') ORDER BY created_at ASC"
    ).fetchall()
    result = []
    for row in rows:
        d = dict(row)
        try:
            d["csv_columns"] = json.loads(d.get("csv_columns") or "[]")
        except (json.JSONDecodeError, TypeError):
            d["csv_columns"] = []
        result.append(d)
    return result


def set_campaign_running(campaign_id: str):
    conn = get_connection()
    conn.execute(
        "UPDATE campaigns SET status = 'running', started_at = COALESCE(started_at, datetime('now')) WHERE id = ?",
        (campaign_id,),
    )
    conn.commit()


def set_campaign_run_now(campaign_id: str):
    conn = get_connection()
    conn.execute(
        "UPDATE campaigns SET status = 'running', schedule_at = datetime('now'), started_at = COALESCE(started_at, datetime('now')) WHERE id = ?",
        (campaign_id,),
    )
    conn.commit()


def set_campaign_completed(campaign_id: str):
    conn = get_connection()
    conn.execute(
        "UPDATE campaigns SET status = 'completed', completed_at = datetime('now') WHERE id = ?",
        (campaign_id,),
    )
    conn.commit()


def set_campaign_failed(campaign_id: str, error: str):
    conn = get_connection()
    conn.execute(
        "UPDATE campaigns SET status = 'failed', last_error = ?, completed_at = datetime('now') WHERE id = ?",
        (error, campaign_id),
    )
    conn.commit()


def claim_next_campaign_contact(campaign_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute(
        "SELECT id FROM campaign_contacts WHERE campaign_id = ? AND status = 'pending' ORDER BY created_at ASC LIMIT 1",
        (campaign_id,),
    ).fetchone()
    if not row:
        return None
    contact_id = row["id"]
    cur = conn.execute(
        "UPDATE campaign_contacts SET status = 'processing', updated_at = datetime('now'), attempted_at = datetime('now') WHERE id = ? AND status = 'pending'",
        (contact_id,),
    )
    if cur.rowcount == 0:
        conn.commit()
        return None
    conn.commit()
    return get_campaign_contact(contact_id)


def update_campaign_contact_result(
    contact_id: str,
    status: str,
    provider_call_id: str | None = None,
    provider_response: str | None = None,
    error: str | None = None,
    call_outcome: str | None = None,
):
    conn = get_connection()
    conn.execute(
        """UPDATE campaign_contacts
           SET status = ?, provider_call_id = COALESCE(?, provider_call_id),
               provider_response = COALESCE(?, provider_response),
               last_error = ?, call_outcome = COALESCE(?, call_outcome),
               updated_at = datetime('now')
           WHERE id = ?""",
        (status, provider_call_id, provider_response, error, call_outcome, contact_id),
    )
    conn.commit()


def recount_campaign(campaign_id: str):
    conn = get_connection()
    row = conn.execute(
        """SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status IN ('dialed', 'completed') THEN 1 ELSE 0 END) AS success_count,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_count,
                SUM(CASE WHEN status NOT IN ('pending', 'processing') THEN 1 ELSE 0 END) AS processed_count,
                SUM(CASE WHEN call_outcome = 'completed' THEN 1 ELSE 0 END) AS completed_count,
                SUM(CASE WHEN call_outcome = 'busy' THEN 1 ELSE 0 END) AS busy_count,
                SUM(CASE WHEN call_outcome = 'no-answer' THEN 1 ELSE 0 END) AS no_answer_count
           FROM campaign_contacts
           WHERE campaign_id = ?""",
        (campaign_id,),
    ).fetchone()
    conn.execute(
        """UPDATE campaigns
           SET total_contacts = ?,
               processed_contacts = ?,
               success_contacts = ?,
               failed_contacts = ?,
               completed_contacts = ?,
               busy_contacts = ?,
               no_answer_contacts = ?
           WHERE id = ?""",
        (
            int(row["total"] or 0),
            int(row["processed_count"] or 0),
            int(row["success_count"] or 0),
            int(row["failed_count"] or 0),
            int(row["completed_count"] or 0),
            int(row["busy_count"] or 0),
            int(row["no_answer_count"] or 0),
            campaign_id,
        ),
    )
    conn.commit()


def delete_campaign(campaign_id: str) -> bool:
    """Delete a campaign and all its contacts (CASCADE). Returns True if deleted."""
    conn = get_connection()
    cur = conn.execute("DELETE FROM campaigns WHERE id = ?", (campaign_id,))
    conn.commit()
    return cur.rowcount > 0


def export_campaign_contacts(campaign_id: str) -> list[dict]:
    """Return all contacts for a campaign with full details for CSV export."""
    conn = get_connection()
    rows = conn.execute(
        """SELECT contact_number, status, last_error, attempted_at, provider_call_id
           FROM campaign_contacts WHERE campaign_id = ? ORDER BY created_at ASC""",
        (campaign_id,),
    ).fetchall()
    return [dict(row) for row in rows]


# ─── Flow Builder ────────────────────────────────────────────────

DEFAULT_FLOW_TEMPLATES = [
    {
        "id": "abandoned-cart-recovery",
        "name": "Abandoned Cart Recovery",
        "description": "Recover abandoned carts with staged reminders and discount logic.",
        "category": "marketing",
        "channels": ["whatsapp", "email", "sms"],
        "trigger_type": "event",
        "sort_order": 10,
        "is_active": 1,
        "nodes": [
            {"id": "trigger", "type": "trigger", "title": "Cart Abandoned Trigger", "channel": "whatsapp", "config": {"event": "cart_abandoned", "delay_minutes": 20}},
            {"id": "message_1", "type": "message", "title": "Reminder Message", "channel": "whatsapp", "config": {"template": "You left items in your cart. Complete checkout now."}},
            {"id": "condition_1", "type": "condition", "title": "Cart Value Check", "channel": "whatsapp", "config": {"rule": "cart_value >= 1500"}},
            {"id": "message_2", "type": "message", "title": "Discount Follow-up", "channel": "whatsapp", "config": {"template": "Use code SAVE10 in the next 2 hours."}},
            {"id": "goal", "type": "goal", "title": "Order Placed", "channel": "whatsapp", "config": {"goal_event": "order_placed"}},
        ],
        "edges": [
            {"id": "e1", "source": "trigger", "target": "message_1", "condition": ""},
            {"id": "e2", "source": "message_1", "target": "condition_1", "condition": ""},
            {"id": "e3", "source": "condition_1", "target": "message_2", "condition": "true"},
            {"id": "e4", "source": "message_2", "target": "goal", "condition": ""},
        ],
    },
    {
        "id": "cod-to-prepaid",
        "name": "COD To Prepaid Conversion",
        "description": "Convert COD orders to prepaid using incentive nudges.",
        "category": "marketing",
        "channels": ["whatsapp", "sms"],
        "trigger_type": "event",
        "sort_order": 20,
        "is_active": 1,
        "nodes": [
            {"id": "trigger", "type": "trigger", "title": "COD Order Placed", "channel": "whatsapp", "config": {"event": "cod_order_created"}},
            {"id": "message_1", "type": "message", "title": "Offer Prepaid Upgrade", "channel": "whatsapp", "config": {"template": "Pay now and get free shipping + priority dispatch."}},
            {"id": "action_1", "type": "action", "title": "Generate Payment Link", "channel": "whatsapp", "config": {"action": "create_payment_link"}},
            {"id": "goal", "type": "goal", "title": "Prepaid Completed", "channel": "whatsapp", "config": {"goal_event": "payment_completed"}},
        ],
        "edges": [
            {"id": "e1", "source": "trigger", "target": "message_1", "condition": ""},
            {"id": "e2", "source": "message_1", "target": "action_1", "condition": ""},
            {"id": "e3", "source": "action_1", "target": "goal", "condition": ""},
        ],
    },
    {
        "id": "post-purchase-cross-sell",
        "name": "Post Purchase Cross-sell",
        "description": "Send personalized add-on recommendations after delivery.",
        "category": "retention",
        "channels": ["whatsapp", "email", "webpush"],
        "trigger_type": "event",
        "sort_order": 30,
        "is_active": 1,
        "nodes": [
            {"id": "trigger", "type": "trigger", "title": "Order Delivered", "channel": "whatsapp", "config": {"event": "order_delivered", "delay_hours": 12}},
            {"id": "condition_1", "type": "condition", "title": "Customer Segment Check", "channel": "whatsapp", "config": {"rule": "segment in ['vip','repeat']"}},
            {"id": "message_1", "type": "message", "title": "Cross-sell Recommendation", "channel": "whatsapp", "config": {"template": "Based on your last purchase, these add-ons fit perfectly."}},
            {"id": "goal", "type": "goal", "title": "Second Purchase", "channel": "whatsapp", "config": {"goal_event": "order_placed"}},
        ],
        "edges": [
            {"id": "e1", "source": "trigger", "target": "condition_1", "condition": ""},
            {"id": "e2", "source": "condition_1", "target": "message_1", "condition": "true"},
            {"id": "e3", "source": "message_1", "target": "goal", "condition": ""},
        ],
    },
]


def _map_flow_template(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    d["channels"] = _safe_json_loads(d.get("channels_json"), [])
    d["nodes"] = _safe_json_loads(d.get("nodes_json"), [])
    d["edges"] = _safe_json_loads(d.get("edges_json"), [])
    d["is_active"] = bool(d.get("is_active", 1))
    return d


def _map_journey_flow(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    d["trigger_config"] = _safe_json_loads(d.get("trigger_config_json"), {})
    d["nodes"] = _safe_json_loads(d.get("nodes_json"), [])
    d["edges"] = _safe_json_loads(d.get("edges_json"), [])
    d["settings"] = _safe_json_loads(d.get("settings_json"), {})
    d["metrics"] = _safe_json_loads(d.get("metrics_json"), {})
    return d


def _map_journey_flow_run(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    d["summary"] = _safe_json_loads(d.get("summary_json"), {})
    return d


def seed_default_flow_templates():
    conn = get_connection()
    for template in DEFAULT_FLOW_TEMPLATES:
        conn.execute(
            """
            INSERT INTO flow_templates
                (id, name, description, category, channels_json, trigger_type, nodes_json, edges_json, is_active, sort_order)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                description=excluded.description,
                category=excluded.category,
                channels_json=excluded.channels_json,
                trigger_type=excluded.trigger_type,
                nodes_json=excluded.nodes_json,
                edges_json=excluded.edges_json,
                is_active=excluded.is_active,
                sort_order=excluded.sort_order,
                updated_at=datetime('now')
            """,
            (
                template["id"],
                template.get("name") or template["id"],
                template.get("description"),
                template.get("category") or "marketing",
                json.dumps(template.get("channels") or []),
                template.get("trigger_type") or "event",
                json.dumps(template.get("nodes") or []),
                json.dumps(template.get("edges") or []),
                1 if template.get("is_active", 1) else 0,
                int(template.get("sort_order") or 0),
            ),
        )
    conn.commit()


def list_flow_templates(active_only: bool = True) -> list[dict]:
    conn = get_connection()
    if active_only:
        rows = conn.execute(
            "SELECT * FROM flow_templates WHERE is_active = 1 ORDER BY sort_order ASC, datetime(created_at) ASC"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM flow_templates ORDER BY sort_order ASC, datetime(created_at) ASC"
        ).fetchall()
    return [_map_flow_template(r) for r in rows]


def get_flow_template(template_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM flow_templates WHERE id = ?", (template_id,)).fetchone()
    return _map_flow_template(row) if row else None


def create_journey_flow(data: dict) -> dict:
    conn = get_connection()
    flow_id = data.get("id") or f"flow_{uuid.uuid4().hex[:10]}"
    conn.execute(
        """
        INSERT INTO journey_flows
            (id, user_id, name, description, status, template_id, entry_channel, trigger_type, trigger_config_json, nodes_json, edges_json, settings_json, metrics_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            flow_id,
            data["user_id"],
            data.get("name") or "Untitled Flow",
            data.get("description"),
            data.get("status") or "draft",
            data.get("template_id"),
            data.get("entry_channel") or "whatsapp",
            data.get("trigger_type") or "manual",
            json.dumps(data.get("trigger_config") or {}),
            json.dumps(data.get("nodes") or []),
            json.dumps(data.get("edges") or []),
            json.dumps(data.get("settings") or {}),
            json.dumps(data.get("metrics") or {}),
        ),
    )
    conn.commit()
    return get_journey_flow(flow_id)  # type: ignore[return-value]


def get_journey_flow(flow_id: str, user_id: str | None = None) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM journey_flows WHERE id = ?", (flow_id,)).fetchone()
    if not row:
        return None
    flow = _map_journey_flow(row)
    if user_id and flow.get("user_id") != user_id:
        return None
    return flow


def list_journey_flows(user_id: str, limit: int = 200) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM journey_flows
        WHERE user_id = ?
        ORDER BY datetime(updated_at) DESC, datetime(created_at) DESC
        LIMIT ?
        """,
        (user_id, limit),
    ).fetchall()
    return [_map_journey_flow(r) for r in rows]


def list_journey_flows_by_trigger(trigger_type: str) -> list:
    """Get all published flows with a specific trigger type."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM journey_flows WHERE status='published' AND trigger_type=?",
        (trigger_type,),
    ).fetchall()
    return [_map_journey_flow(r) for r in rows]


def update_journey_flow(flow_id: str, user_id: str, updates: dict) -> dict | None:
    existing = get_journey_flow(flow_id, user_id=user_id)
    if not existing:
        return None
    merged = {**existing, **updates}
    conn = get_connection()
    conn.execute(
        """
        UPDATE journey_flows
        SET name = ?,
            description = ?,
            status = ?,
            template_id = ?,
            entry_channel = ?,
            trigger_type = ?,
            trigger_config_json = ?,
            nodes_json = ?,
            edges_json = ?,
            settings_json = ?,
            metrics_json = ?,
            updated_at = datetime('now')
        WHERE id = ? AND user_id = ?
        """,
        (
            merged.get("name") or "Untitled Flow",
            merged.get("description"),
            merged.get("status") or "draft",
            merged.get("template_id"),
            merged.get("entry_channel") or "whatsapp",
            merged.get("trigger_type") or "manual",
            json.dumps(merged.get("trigger_config") or {}),
            json.dumps(merged.get("nodes") or []),
            json.dumps(merged.get("edges") or []),
            json.dumps(merged.get("settings") or {}),
            json.dumps(merged.get("metrics") or {}),
            flow_id,
            user_id,
        ),
    )
    conn.commit()
    return get_journey_flow(flow_id, user_id=user_id)


def publish_journey_flow(flow_id: str, user_id: str) -> dict | None:
    conn = get_connection()
    conn.execute(
        """
        UPDATE journey_flows
        SET status = 'published',
            published_at = datetime('now'),
            updated_at = datetime('now')
        WHERE id = ? AND user_id = ?
        """,
        (flow_id, user_id),
    )
    conn.commit()
    return get_journey_flow(flow_id, user_id=user_id)


def update_journey_flow_sync(flow_id: str, user_id: str, updates: dict) -> dict | None:
    existing = get_journey_flow(flow_id, user_id=user_id)
    if not existing:
        return None
    merged = {**existing, **(updates or {})}
    conn = get_connection()
    conn.execute(
        """
        UPDATE journey_flows
        SET activepieces_flow_id = ?,
            activepieces_project_id = ?,
            activepieces_sync_status = ?,
            activepieces_synced_at = ?,
            activepieces_last_error = ?,
            updated_at = datetime('now')
        WHERE id = ? AND user_id = ?
        """,
        (
            merged.get("activepieces_flow_id"),
            merged.get("activepieces_project_id"),
            merged.get("activepieces_sync_status") or "not_synced",
            merged.get("activepieces_synced_at"),
            merged.get("activepieces_last_error"),
            flow_id,
            user_id,
        ),
    )
    conn.commit()
    return get_journey_flow(flow_id, user_id=user_id)


def duplicate_journey_flow(flow_id: str, user_id: str) -> dict | None:
    src = get_journey_flow(flow_id, user_id=user_id)
    if not src:
        return None
    clone = create_journey_flow(
        {
            "user_id": user_id,
            "name": f"{src.get('name', 'Flow')} Copy",
            "description": src.get("description"),
            "status": "draft",
            "template_id": src.get("template_id"),
            "entry_channel": src.get("entry_channel") or "whatsapp",
            "trigger_type": src.get("trigger_type") or "manual",
            "trigger_config": src.get("trigger_config") or {},
            "nodes": src.get("nodes") or [],
            "edges": src.get("edges") or [],
            "settings": src.get("settings") or {},
            "metrics": src.get("metrics") or {},
        }
    )
    return clone


def create_journey_flow_run(
    flow_id: str,
    user_id: str,
    run_mode: str = "test",
    source: str = "local",
    external_run_id: str | None = None,
    status: str = "completed",
    summary: dict | None = None,
    created_at: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
) -> dict:
    conn = get_connection()
    run_id = f"frun_{uuid.uuid4().hex[:10]}"
    conn.execute(
        """
        INSERT INTO journey_flow_runs
            (id, flow_id, user_id, run_mode, source, external_run_id, status, summary_json, created_at, started_at, finished_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')), ?, ?, datetime('now'))
        """,
        (
            run_id,
            flow_id,
            user_id,
            run_mode,
            source,
            external_run_id,
            status,
            json.dumps(summary or {}),
            created_at,
            started_at,
            finished_at,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM journey_flow_runs WHERE id = ?", (run_id,)).fetchone()
    if row:
        return _map_journey_flow_run(row)
    return {
        "id": run_id,
        "flow_id": flow_id,
        "user_id": user_id,
        "run_mode": run_mode,
        "source": source,
        "external_run_id": external_run_id,
        "status": status,
        "summary": summary or {},
        "created_at": created_at or datetime.utcnow().isoformat(),
        "started_at": started_at,
        "finished_at": finished_at,
    }


def get_journey_flow_run(run_id: str, user_id: str | None = None) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM journey_flow_runs WHERE id = ?", (run_id,)).fetchone()
    if not row:
        return None
    mapped = _map_journey_flow_run(row)
    if user_id and mapped.get("user_id") != user_id:
        return None
    return mapped


def update_journey_flow_run(run_id: str, user_id: str, updates: dict) -> dict | None:
    existing = get_journey_flow_run(run_id, user_id=user_id)
    if not existing:
        return None
    merged = {**existing, **(updates or {})}
    conn = get_connection()
    conn.execute(
        """
        UPDATE journey_flow_runs
        SET run_mode = ?,
            source = ?,
            external_run_id = ?,
            status = ?,
            summary_json = ?,
            started_at = ?,
            finished_at = ?,
            updated_at = datetime('now')
        WHERE id = ? AND user_id = ?
        """,
        (
            merged.get("run_mode") or "test",
            merged.get("source") or "local",
            merged.get("external_run_id"),
            merged.get("status") or "completed",
            json.dumps(merged.get("summary") or {}),
            merged.get("started_at"),
            merged.get("finished_at"),
            run_id,
            user_id,
        ),
    )
    conn.commit()
    return get_journey_flow_run(run_id, user_id=user_id)


def upsert_external_journey_flow_run(
    flow_id: str,
    user_id: str,
    external_run_id: str,
    run_mode: str,
    status: str,
    summary: dict | None,
    created_at: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
) -> dict:
    conn = get_connection()
    row = conn.execute(
        """
        SELECT * FROM journey_flow_runs
        WHERE flow_id = ? AND user_id = ? AND external_run_id = ?
        LIMIT 1
        """,
        (flow_id, user_id, external_run_id),
    ).fetchone()
    if row:
        existing_id = str(row["id"])
        updated = update_journey_flow_run(
            existing_id,
            user_id,
            {
                "run_mode": run_mode,
                "source": "activepieces",
                "external_run_id": external_run_id,
                "status": status,
                "summary": summary or {},
                "started_at": started_at,
                "finished_at": finished_at,
            },
        )
        return updated or _map_journey_flow_run(row)
    return create_journey_flow_run(
        flow_id=flow_id,
        user_id=user_id,
        run_mode=run_mode,
        source="activepieces",
        external_run_id=external_run_id,
        status=status,
        summary=summary or {},
        created_at=created_at,
        started_at=started_at,
        finished_at=finished_at,
    )


def list_journey_flow_runs(flow_id: str, user_id: str, limit: int = 20) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM journey_flow_runs
        WHERE flow_id = ? AND user_id = ?
        ORDER BY datetime(created_at) DESC
        LIMIT ?
        """,
        (flow_id, user_id, limit),
    ).fetchall()
    return [_map_journey_flow_run(row) for row in rows]


def get_activepieces_settings(user_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM activepieces_settings WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["is_enabled"] = bool(d.get("is_enabled", 0))
    return d


def upsert_activepieces_settings(user_id: str, updates: dict) -> dict:
    existing = get_activepieces_settings(user_id) or {"user_id": user_id}
    merged = {**existing, **(updates or {})}
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO activepieces_settings
            (user_id, base_url, api_key, project_id, folder_id, is_enabled, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
        ON CONFLICT(user_id) DO UPDATE SET
            base_url=excluded.base_url,
            api_key=excluded.api_key,
            project_id=excluded.project_id,
            folder_id=excluded.folder_id,
            is_enabled=excluded.is_enabled,
            updated_at=datetime('now')
        """,
        (
            user_id,
            merged.get("base_url"),
            merged.get("api_key"),
            merged.get("project_id"),
            merged.get("folder_id"),
            1 if bool(merged.get("is_enabled")) else 0,
        ),
    )
    conn.commit()
    return get_activepieces_settings(user_id) or {"user_id": user_id, "is_enabled": False}


def get_chatwoot_settings(user_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM chatwoot_settings WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["is_enabled"] = bool(d.get("is_enabled", 0))
    return d


def upsert_chatwoot_settings(user_id: str, updates: dict) -> dict:
    existing = get_chatwoot_settings(user_id) or {"user_id": user_id}
    merged = {**existing, **(updates or {})}
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO chatwoot_settings
            (user_id, base_url, api_access_token, account_id, inbox_id, is_enabled, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
        ON CONFLICT(user_id) DO UPDATE SET
            base_url=excluded.base_url,
            api_access_token=excluded.api_access_token,
            account_id=excluded.account_id,
            inbox_id=excluded.inbox_id,
            is_enabled=excluded.is_enabled,
            updated_at=datetime('now')
        """,
        (
            user_id,
            merged.get("base_url"),
            merged.get("api_access_token"),
            merged.get("account_id"),
            merged.get("inbox_id"),
            1 if bool(merged.get("is_enabled")) else 0,
        ),
    )
    conn.commit()
    return get_chatwoot_settings(user_id) or {"user_id": user_id, "is_enabled": False}


# ─── Billing / Pricing ───────────────────────────────────────────

DEFAULT_BILLING_PLANS = [
    {
        "id": "starter",
        "name": "Starter",
        "description": "For trying out Hireagent.",
        "currency": "INR",
        "amount_monthly": 0,
        "amount_yearly": 0,
        "monthly_credits": 50,
        "limits": {"max_agents": 1, "max_calls_per_month": 100, "max_campaigns_per_month": 1},
        "features": ["1 agent", "Basic analytics", "Community support"],
        "sort_order": 10,
        "is_active": 1,
    },
    {
        "id": "growth",
        "name": "Growth",
        "description": "For growing support teams.",
        "currency": "INR",
        "amount_monthly": 1900,
        "amount_yearly": 19000,
        "monthly_credits": 500,
        "limits": {"max_agents": 5, "max_calls_per_month": 2000, "max_campaigns_per_month": 20},
        "features": ["5 agents", "Campaigns", "Knowledge base", "Priority support"],
        "sort_order": 20,
        "is_active": 1,
    },
    {
        "id": "scale",
        "name": "Scale",
        "description": "For high-volume operations.",
        "currency": "INR",
        "amount_monthly": 4900,
        "amount_yearly": 49000,
        "monthly_credits": 1500,
        "limits": {"max_agents": 20, "max_calls_per_month": 15000, "max_campaigns_per_month": 100},
        "features": ["20 agents", "Advanced analytics", "Webhook automation", "SLA support"],
        "sort_order": 30,
        "is_active": 1,
    },
]


def _map_billing_plan(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    d["limits"] = _safe_json_loads(d.get("limits_json"), {})
    d["features"] = _safe_json_loads(d.get("features_json"), [])
    d["is_active"] = bool(d.get("is_active", 1))
    return d


def seed_default_billing_plans():
    for plan in DEFAULT_BILLING_PLANS:
        upsert_billing_plan(plan["id"], plan)


def list_billing_plans(active_only: bool = True) -> list[dict]:
    conn = get_connection()
    if active_only:
        rows = conn.execute(
            "SELECT * FROM billing_plans WHERE is_active = 1 ORDER BY sort_order ASC, datetime(created_at) ASC"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM billing_plans ORDER BY sort_order ASC, datetime(created_at) ASC"
        ).fetchall()
    return [_map_billing_plan(r) for r in rows]


def get_billing_plan(plan_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM billing_plans WHERE id = ?", (plan_id,)).fetchone()
    return _map_billing_plan(row) if row else None


def upsert_billing_plan(plan_id: str, data: dict) -> dict:
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO billing_plans
        (id, name, description, currency, amount_monthly, amount_yearly,
         razorpay_plan_id_monthly, razorpay_plan_id_yearly, monthly_credits,
         limits_json, features_json, is_active, sort_order, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(id) DO UPDATE SET
            name=excluded.name,
            description=excluded.description,
            currency=excluded.currency,
            amount_monthly=excluded.amount_monthly,
            amount_yearly=excluded.amount_yearly,
            razorpay_plan_id_monthly=excluded.razorpay_plan_id_monthly,
            razorpay_plan_id_yearly=excluded.razorpay_plan_id_yearly,
            monthly_credits=excluded.monthly_credits,
            limits_json=excluded.limits_json,
            features_json=excluded.features_json,
            is_active=excluded.is_active,
            sort_order=excluded.sort_order,
            updated_at=datetime('now')
        """,
        (
            plan_id,
            data.get("name") or plan_id.title(),
            data.get("description", ""),
            data.get("currency", "INR"),
            int(data.get("amount_monthly") or 0),
            int(data.get("amount_yearly")) if data.get("amount_yearly") is not None else None,
            data.get("razorpay_plan_id_monthly"),
            data.get("razorpay_plan_id_yearly"),
            int(data.get("monthly_credits") or 0),
            json.dumps(data.get("limits") or {}),
            json.dumps(data.get("features") or []),
            1 if data.get("is_active", True) else 0,
            int(data.get("sort_order") or 0),
        ),
    )
    conn.commit()
    return get_billing_plan(plan_id)


def _map_subscription_row(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    d["cancel_at_cycle_end"] = bool(d.get("cancel_at_cycle_end", 0))
    d["is_active"] = d.get("status") in ("active", "trialing", "cancel_requested")
    return d


def get_user_subscription(user_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute(
        """
        SELECT s.*, p.name AS plan_name, p.currency AS plan_currency,
               p.amount_monthly, p.amount_yearly, p.monthly_credits,
               p.limits_json, p.features_json
        FROM customer_subscriptions s
        LEFT JOIN billing_plans p ON p.id = s.plan_id
        WHERE s.user_id = ?
        LIMIT 1
        """,
        (user_id,),
    ).fetchone()
    if not row:
        return None
    out = _map_subscription_row(row)
    out["plan_limits"] = _safe_json_loads(out.get("limits_json"), {})
    out["plan_features"] = _safe_json_loads(out.get("features_json"), [])
    return out


def upsert_user_subscription(
    user_id: str,
    plan_id: str,
    billing_interval: str = "monthly",
    status: str = "active",
    razorpay_subscription_id: str | None = None,
    current_start: str | None = None,
    current_end: str | None = None,
    cancel_at_cycle_end: bool = False,
    cancelled_at: str | None = None,
    next_renewal_at: str | None = None,
) -> dict:
    conn = get_connection()
    existing = conn.execute(
        "SELECT id FROM customer_subscriptions WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if existing:
        sub_id = existing["id"]
        conn.execute(
            """
            UPDATE customer_subscriptions
            SET plan_id = ?,
                billing_interval = ?,
                status = ?,
                razorpay_subscription_id = COALESCE(?, razorpay_subscription_id),
                current_start = COALESCE(?, current_start),
                current_end = COALESCE(?, current_end),
                cancel_at_cycle_end = ?,
                cancelled_at = ?,
                next_renewal_at = ?,
                updated_at = datetime('now')
            WHERE id = ?
            """,
            (
                plan_id,
                billing_interval,
                status,
                razorpay_subscription_id,
                current_start,
                current_end,
                1 if cancel_at_cycle_end else 0,
                cancelled_at,
                next_renewal_at,
                sub_id,
            ),
        )
    else:
        sub_id = "sub_" + str(uuid.uuid4())[:12]
        conn.execute(
            """
            INSERT INTO customer_subscriptions
            (id, user_id, plan_id, billing_interval, status, razorpay_subscription_id,
             current_start, current_end, cancel_at_cycle_end, cancelled_at, next_renewal_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sub_id,
                user_id,
                plan_id,
                billing_interval,
                status,
                razorpay_subscription_id,
                current_start,
                current_end,
                1 if cancel_at_cycle_end else 0,
                cancelled_at,
                next_renewal_at,
            ),
        )
    conn.commit()
    return get_user_subscription(user_id)


def update_subscription_by_razorpay_id(razorpay_subscription_id: str, updates: dict) -> dict | None:
    conn = get_connection()
    row = conn.execute(
        "SELECT id, user_id FROM customer_subscriptions WHERE razorpay_subscription_id = ?",
        (razorpay_subscription_id,),
    ).fetchone()
    if not row:
        return None
    sets = []
    params = []
    allowed = {
        "status": "status",
        "cancel_at_cycle_end": "cancel_at_cycle_end",
        "cancelled_at": "cancelled_at",
        "next_renewal_at": "next_renewal_at",
        "current_start": "current_start",
        "current_end": "current_end",
    }
    for key, column in allowed.items():
        if key in updates:
            sets.append(f"{column} = ?")
            if key == "cancel_at_cycle_end":
                params.append(1 if updates[key] else 0)
            else:
                params.append(updates[key])
    if not sets:
        return get_user_subscription(row["user_id"])
    sets.append("updated_at = datetime('now')")
    params.append(row["id"])
    conn.execute(
        f"UPDATE customer_subscriptions SET {', '.join(sets)} WHERE id = ?",
        params,
    )
    conn.commit()
    return get_user_subscription(row["user_id"])


def get_subscription_by_razorpay_id(razorpay_subscription_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute(
        """
        SELECT s.*, p.name AS plan_name, p.currency AS plan_currency,
               p.amount_monthly, p.amount_yearly, p.monthly_credits,
               p.limits_json, p.features_json
        FROM customer_subscriptions s
        LEFT JOIN billing_plans p ON p.id = s.plan_id
        WHERE s.razorpay_subscription_id = ?
        LIMIT 1
        """,
        (razorpay_subscription_id,),
    ).fetchone()
    if not row:
        return None
    out = _map_subscription_row(row)
    out["plan_limits"] = _safe_json_loads(out.get("limits_json"), {})
    out["plan_features"] = _safe_json_loads(out.get("features_json"), [])
    return out


def list_billing_subscriptions(user_ids: list[str] | None = None, limit: int = 200, q: str | None = None) -> list[dict]:
    conn = get_connection()
    params: list = []
    where = []
    if user_ids is not None:
        if not user_ids:
            return []
        placeholders = ",".join("?" for _ in user_ids)
        where.append(f"s.user_id IN ({placeholders})")
        params.extend(user_ids)
    if q:
        where.append("(u.name LIKE ? OR u.email LIKE ?)")
        like = f"%{q.strip()}%"
        params.extend([like, like])
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    params.append(limit)
    rows = conn.execute(
        f"""
        SELECT s.*, p.name AS plan_name, p.currency, p.amount_monthly, p.amount_yearly,
               u.name AS user_name, u.email AS user_email, u.role AS user_role
        FROM customer_subscriptions s
        LEFT JOIN billing_plans p ON p.id = s.plan_id
        LEFT JOIN org_users u ON u.id = s.user_id
        {where_sql}
        ORDER BY datetime(s.updated_at) DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [_map_subscription_row(r) for r in rows]


def create_billing_transaction(
    user_id: str,
    plan_id: str,
    billing_interval: str,
    amount: int,
    currency: str = "INR",
    metadata: dict | None = None,
) -> dict:
    conn = get_connection()
    txn_id = "btxn_" + str(uuid.uuid4())[:12]
    conn.execute(
        """
        INSERT INTO billing_transactions
        (id, user_id, plan_id, billing_interval, amount, currency, status, metadata)
        VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
        """,
        (txn_id, user_id, plan_id, billing_interval, int(amount), currency, json.dumps(metadata or {})),
    )
    conn.commit()
    return get_billing_transaction(txn_id)


def get_billing_transaction(transaction_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM billing_transactions WHERE id = ?", (transaction_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["metadata"] = _safe_json_loads(d.get("metadata"), {})
    return d


def update_billing_transaction(transaction_id: str, updates: dict) -> dict | None:
    conn = get_connection()
    allowed = (
        "status",
        "razorpay_payment_id",
        "razorpay_subscription_id",
        "razorpay_signature",
        "failure_reason",
        "metadata",
    )
    sets: list[str] = []
    params: list = []
    for key in allowed:
        if key in updates:
            sets.append(f"{key} = ?")
            value = updates[key]
            if key == "metadata" and not isinstance(value, str):
                value = json.dumps(value or {})
            params.append(value)
    if not sets:
        return get_billing_transaction(transaction_id)
    sets.append("updated_at = datetime('now')")
    params.append(transaction_id)
    conn.execute(
        f"UPDATE billing_transactions SET {', '.join(sets)} WHERE id = ?",
        params,
    )
    conn.commit()
    return get_billing_transaction(transaction_id)


def list_billing_transactions(user_id: str, limit: int = 100) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT t.*, p.name AS plan_name
        FROM billing_transactions t
        LEFT JOIN billing_plans p ON p.id = t.plan_id
        WHERE t.user_id = ?
        ORDER BY datetime(t.created_at) DESC
        LIMIT ?
        """,
        (user_id, limit),
    ).fetchall()
    out = []
    for row in rows:
        d = dict(row)
        d["metadata"] = _safe_json_loads(d.get("metadata"), {})
        out.append(d)
    return out


def create_billing_invoice(
    user_id: str,
    subscription_id: str | None,
    transaction_id: str | None,
    amount: int,
    currency: str = "INR",
    status: str = "open",
    period_start: str | None = None,
    period_end: str | None = None,
    provider_invoice_id: str | None = None,
    provider_payment_id: str | None = None,
    invoice_number: str | None = None,
    invoice_url: str | None = None,
    metadata: dict | None = None,
) -> dict:
    conn = get_connection()
    invoice_id = "inv_" + str(uuid.uuid4())[:12]
    conn.execute(
        """
        INSERT INTO billing_invoices
        (id, user_id, subscription_id, transaction_id, amount, currency, status,
         period_start, period_end, provider_invoice_id, provider_payment_id,
         invoice_number, invoice_url, metadata)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            invoice_id,
            user_id,
            subscription_id,
            transaction_id,
            int(amount),
            currency,
            status,
            period_start,
            period_end,
            provider_invoice_id,
            provider_payment_id,
            invoice_number,
            invoice_url,
            json.dumps(metadata or {}),
        ),
    )
    conn.commit()
    return get_billing_invoice(invoice_id)


def get_billing_invoice(invoice_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM billing_invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["metadata"] = _safe_json_loads(d.get("metadata"), {})
    return d


def list_billing_invoices(user_id: str, limit: int = 100) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM billing_invoices
        WHERE user_id = ?
        ORDER BY datetime(created_at) DESC
        LIMIT ?
        """,
        (user_id, limit),
    ).fetchall()
    out = []
    for row in rows:
        d = dict(row)
        d["metadata"] = _safe_json_loads(d.get("metadata"), {})
        out.append(d)
    return out


def upsert_payment_method(
    user_id: str,
    provider: str,
    provider_method_id: str | None,
    method_type: str | None,
    brand: str | None,
    last4: str | None,
    is_default: bool = True,
    metadata: dict | None = None,
) -> dict:
    conn = get_connection()
    if is_default:
        conn.execute("UPDATE payment_methods SET is_default = 0 WHERE user_id = ?", (user_id,))

    existing = None
    if provider_method_id:
        existing = conn.execute(
            "SELECT id FROM payment_methods WHERE user_id = ? AND provider = ? AND provider_method_id = ?",
            (user_id, provider, provider_method_id),
        ).fetchone()

    if existing:
        method_id = existing["id"]
        conn.execute(
            """
            UPDATE payment_methods
            SET type = ?, brand = ?, last4 = ?, is_default = ?, metadata = ?, updated_at = datetime('now')
            WHERE id = ?
            """,
            (
                method_type,
                brand,
                last4,
                1 if is_default else 0,
                json.dumps(metadata or {}),
                method_id,
            ),
        )
    else:
        method_id = "pm_" + str(uuid.uuid4())[:12]
        conn.execute(
            """
            INSERT INTO payment_methods
            (id, user_id, provider, provider_method_id, type, brand, last4, is_default, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                method_id,
                user_id,
                provider,
                provider_method_id,
                method_type,
                brand,
                last4,
                1 if is_default else 0,
                json.dumps(metadata or {}),
            ),
        )
    conn.commit()
    return get_payment_method(method_id)


def get_payment_method(method_id: str) -> dict | None:
    conn = get_connection()
    row = conn.execute("SELECT * FROM payment_methods WHERE id = ?", (method_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["is_default"] = bool(d.get("is_default", 0))
    d["metadata"] = _safe_json_loads(d.get("metadata"), {})
    return d


def list_payment_methods(user_id: str) -> list[dict]:
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM payment_methods
        WHERE user_id = ?
        ORDER BY is_default DESC, datetime(created_at) DESC
        """,
        (user_id,),
    ).fetchall()
    return [get_payment_method(r["id"]) for r in rows]


def save_billing_webhook_event(
    provider: str,
    event_type: str | None,
    payload: dict,
    signature: str | None = None,
    processed: bool = False,
    event_id: str | None = None,
) -> str:
    conn = get_connection()
    webhook_id = event_id or ("whk_" + str(uuid.uuid4())[:12])
    conn.execute(
        """
        INSERT OR REPLACE INTO billing_webhook_events
        (id, provider, event_type, payload, signature, processed)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (webhook_id, provider, event_type, json.dumps(payload), signature, 1 if processed else 0),
    )
    conn.commit()
    return webhook_id


def mark_billing_webhook_processed(webhook_id: str):
    conn = get_connection()
    conn.execute(
        "UPDATE billing_webhook_events SET processed = 1 WHERE id = ?",
        (webhook_id,),
    )
    conn.commit()


def get_usage_snapshot(user_id: str) -> dict:
    conn = get_connection()
    now = datetime.utcnow()
    cycle_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    cycle_end = now
    cycle_start_sql = cycle_start.strftime("%Y-%m-%d %H:%M:%S")

    # Agent ownership is stored inside agents.data JSON.
    agent_rows = conn.execute("SELECT data FROM agents").fetchall()
    owned_agent_ids: list[str] = []
    for row in agent_rows:
        data = _safe_json_loads(row["data"], {})
        if data.get("owner_user_id") == user_id and data.get("id"):
            owned_agent_ids.append(data["id"])

    agents_used = len(owned_agent_ids)

    calls_used = 0
    if owned_agent_ids:
        placeholders = ",".join("?" for _ in owned_agent_ids)
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS c
            FROM call_history
            WHERE agent_id IN ({placeholders})
              AND datetime(created_at) >= datetime(?)
            """,
            [*owned_agent_ids, cycle_start_sql],
        ).fetchone()
        calls_used = int(row["c"] or 0)

    row = conn.execute(
        """
        SELECT COUNT(*) AS c
        FROM campaigns
        WHERE user_id = ?
          AND datetime(created_at) >= datetime(?)
        """,
        (user_id, cycle_start_sql),
    ).fetchone()
    campaigns_used = int(row["c"] or 0)

    return {
        "cycle_start": cycle_start.isoformat(),
        "cycle_end": cycle_end.isoformat(),
        "agents_used": agents_used,
        "calls_used": calls_used,
        "campaigns_used": campaigns_used,
    }


# ─── Structured KB (DB-backed) ───────────────────────────────────────────────

def skb_upsert(agent_id: str, kb_name: str, records: list[dict], schema: dict | None = None) -> int:
    """
    Store structured KB records in SQLite.
    Each record is stored with a flattened search_text for fast LIKE queries.
    Replaces all existing records for this agent+kb_name.
    Returns count of records stored.
    """
    conn = get_connection()
    # Delete existing records for this KB
    conn.execute(
        "DELETE FROM structured_kb_records WHERE agent_id = ? AND kb_name = ?",
        (agent_id, kb_name),
    )
    if schema is not None:
        conn.execute(
            """
            INSERT INTO structured_kb_metadata (agent_id, kb_name, schema_json)
            VALUES (?, ?, ?)
            ON CONFLICT(agent_id, kb_name) DO UPDATE SET
                schema_json=excluded.schema_json,
                updated_at=datetime('now')
            """,
            (agent_id, kb_name, json.dumps(schema, ensure_ascii=False)),
        )
    # Insert new records
    match_fields = set()
    alias_fields = {"aliases", "alias", "synonyms", "keywords"}
    if isinstance(schema, dict):
        match_fields.update(str(f) for f in schema.get("match_fields", []) if str(f).strip())
        alias_fields.update(str(f) for f in schema.get("alias_fields", []) if str(f).strip())
    for record in records:
        # Build search_text: configured match fields when provided, otherwise all strings.
        search_parts = []
        items = record.items() if not match_fields else ((k, record.get(k)) for k in match_fields)
        for _field, v in items:
            if isinstance(v, str) and v.strip() and v.lower() not in ("nan", "none", "null"):
                search_parts.append(v.lower().strip())
            elif isinstance(v, list):
                search_parts.extend(str(x).lower().strip() for x in v if str(x).strip())
        for field in alias_fields:
            v = record.get(field)
            if isinstance(v, str) and v.strip():
                search_parts.append(v.lower().strip())
            elif isinstance(v, list):
                search_parts.extend(str(x).lower().strip() for x in v if str(x).strip())
        search_text = " | ".join(search_parts)
        conn.execute(
            "INSERT INTO structured_kb_records (agent_id, kb_name, record_data, search_text) VALUES (?, ?, ?, ?)",
            (agent_id, kb_name, json.dumps(record, ensure_ascii=False), search_text),
        )
    conn.commit()
    return len(records)


def skb_delete(agent_id: str, kb_name: str) -> bool:
    """Delete all records for a KB."""
    conn = get_connection()
    cur = conn.execute(
        "DELETE FROM structured_kb_records WHERE agent_id = ? AND kb_name = ?",
        (agent_id, kb_name),
    )
    conn.execute(
        "DELETE FROM structured_kb_metadata WHERE agent_id = ? AND kb_name = ?",
        (agent_id, kb_name),
    )
    conn.commit()
    return cur.rowcount > 0


def skb_list_kbs(agent_id: str) -> list[dict]:
    """List all KB names and record counts for an agent."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT kb_name, COUNT(*) as record_count FROM structured_kb_records WHERE agent_id = ? GROUP BY kb_name",
        (agent_id,),
    ).fetchall()
    return [{"kb_name": row["kb_name"], "record_count": row["record_count"]} for row in rows]


def skb_get_all(agent_id: str, kb_name: str) -> list[dict]:
    """Return all records for a KB."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT record_data FROM structured_kb_records WHERE agent_id = ? AND kb_name = ?",
        (agent_id, kb_name),
    ).fetchall()
    return [json.loads(row["record_data"]) for row in rows]


def skb_get_schema(agent_id: str, kb_name: str) -> dict:
    """Return schema metadata for a structured KB."""
    conn = get_connection()
    row = conn.execute(
        "SELECT schema_json FROM structured_kb_metadata WHERE agent_id = ? AND kb_name = ?",
        (agent_id, kb_name),
    ).fetchone()
    if not row:
        return {}
    return _safe_json_loads(row["schema_json"], {})


def skb_search(agent_id: str, kb_name: str, query: str, limit: int = 5) -> list[dict]:
    """
    Search KB records using SQLite LIKE on the search_text field.
    Returns up to `limit` matching records, ordered by relevance (most fields matched).
    """
    conn = get_connection()
    q = query.lower().strip()

    # Build LIKE patterns for each word in the query
    words = [w for w in q.split() if len(w) >= 2]
    if not words:
        return []

    # Try exact phrase match first
    rows = conn.execute(
        "SELECT record_data FROM structured_kb_records WHERE agent_id = ? AND kb_name = ? AND search_text LIKE ? LIMIT ?",
        (agent_id, kb_name, f"%{q}%", limit),
    ).fetchall()
    if rows:
        return [json.loads(r["record_data"]) for r in rows]

    # Try each word individually, collect all matches, rank by how many words matched
    all_rows = conn.execute(
        "SELECT record_data, search_text FROM structured_kb_records WHERE agent_id = ? AND kb_name = ?",
        (agent_id, kb_name),
    ).fetchall()

    scored = []
    for row in all_rows:
        st = row["search_text"]
        score = sum(1 for w in words if w in st)
        if score > 0:
            scored.append((score, json.loads(row["record_data"])))

    # Sort by score descending, return top results
    scored.sort(key=lambda x: x[0], reverse=True)
    return [r for _, r in scored[:limit]]
