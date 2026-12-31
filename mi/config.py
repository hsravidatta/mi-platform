"""Settings from environment variables (see .env.example). No secrets in code."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _pairs(raw: str) -> dict[str, str]:
    """Parse 'a:b,c:d' into {'a': 'b', 'c': 'd'}."""
    out: dict[str, str] = {}
    for item in filter(None, (p.strip() for p in raw.split(","))):
        k, _, v = item.partition(":")
        out[k.strip()] = v.strip()
    return out


def _ds(kind: str) -> str:
    from mi import datastore
    if kind == "pg":
        return datastore.effective_pg(_env("PG_DSN", "postgresql://mi:mi@localhost:5432/mi"))
    return datastore.effective_redis(_env("REDIS_URL", "redis://localhost:6379/0"))


@dataclass
class Settings:
    # infrastructure
    # Postgres and Redis: Admin → Database & cache (datastore file) wins over .env; read once at process start
    pg_dsn_env: str = field(default_factory=lambda: _env("PG_DSN", "postgresql://mi:mi@localhost:5432/mi"))
    redis_url_env: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    pg_dsn: str = field(default_factory=lambda: _ds("pg"))
    redis_url: str = field(default_factory=lambda: _ds("redis"))
    nats_url: str = field(default_factory=lambda: _env("NATS_URL", "nats://localhost:4222"))
    temporal_host: str = field(default_factory=lambda: _env("TEMPORAL_HOST", "localhost:7233"))
    temporal_namespace: str = field(default_factory=lambda: _env("TEMPORAL_NAMESPACE", "default"))
    task_queue: str = field(default_factory=lambda: _env("TASK_QUEUE", "mi"))

    # demo behaviour
    demo_speed: float = field(default_factory=lambda: float(_env("DEMO_SPEED", "30")))
    llm_mode: str = field(default_factory=lambda: _env("LLM_MODE", "rules"))  # rules | live | record | replay

    # ServiceNow (PDI or mock; same Table API)
    snow_url: str = field(default_factory=lambda: _env("SNOW_INSTANCE_URL", "http://localhost:8100"))
    snow_user: str = field(default_factory=lambda: _env("SNOW_USER", "admin"))
    snow_password: str = field(default_factory=lambda: _env("SNOW_PASSWORD", "admin"))
    snow_timeout: int = field(default_factory=lambda: int(_env("SNOW_TIMEOUT", "20")))
    # outbound TLS (Admin → Network): verify certificates; extra CA bundle file written from the Admin page
    tls_verify: bool = field(default_factory=lambda: _env("TLS_VERIFY", "true").lower() != "false")
    ca_bundle: str = ""
    # integration health checks (Admin → Health)
    health_interval_s: int = field(default_factory=lambda: int(_env("HEALTH_INTERVAL_S", "60")))
    health_fail_threshold: int = field(default_factory=lambda: int(_env("HEALTH_FAIL_THRESHOLD", "2")))
    health_notify_teams: bool = field(default_factory=lambda: _env("HEALTH_NOTIFY_TEAMS", "true").lower() != "false")
    itsm_adapter: str = field(default_factory=lambda: _env("ITSM_ADAPTER", "mock"))

    # OpsRamp (emulator or real tenant; same v2 API)
    opsramp_url: str = field(default_factory=lambda: _env("OPSRAMP_BASE_URL", "http://localhost:8200"))
    # Microsoft 365 / Teams via the MIM manager's delegated token (mi/m365.py). emulator = built-in Graph emulator
    m365_mode: str = field(default_factory=lambda: _env("M365_MODE", "emulator"))
    graph_url: str = field(default_factory=lambda: _env("GRAPH_URL", "http://localhost:8600/v1.0"))
    m365_read_messages: bool = field(default_factory=lambda: _env("M365_READ_MESSAGES", "true").lower() == "true")
    m365_read_transcripts: bool = field(default_factory=lambda: _env("M365_READ_TRANSCRIPTS", "true").lower() == "true")
    m365_scopes_at_signin: bool = field(default_factory=lambda: _env("M365_SCOPES_AT_SIGNIN", "false").lower() == "true")
    m365_sn_field_warroom: str = field(default_factory=lambda: _env("M365_SN_FIELD_WARROOM", "u_teams_warroom_url"))
    m365_sn_field_meeting: str = field(default_factory=lambda: _env("M365_SN_FIELD_MEETING", "u_teams_meeting_url"))
    m365_default_warroom: str = field(default_factory=lambda: _env("M365_DEFAULT_WARROOM_LINK", ""))
    m365_default_exec: str = field(default_factory=lambda: _env("M365_DEFAULT_EXEC_LINK", ""))
    # SolarWinds Orion (SWIS REST, Basic auth). Real servers: https://<orion>:17774
    snow_mi_query: str = field(default_factory=lambda: _env(
        "SNOW_MI_QUERY", "active=true^major_incident_state=proposed^ORmajor_incident_state=accepted"
                         "^NQactive=true^priority=1"))
    snow_close_code: str = field(default_factory=lambda: _env("SNOW_CLOSE_CODE", ""))
    # ServiceNow modules (one instance, one integration user)
    snow_mod_change: bool = field(default_factory=lambda: _env("SNOW_MOD_CHANGE", "true").lower() == "true")
    snow_mod_problem: bool = field(default_factory=lambda: _env("SNOW_MOD_PROBLEM", "true").lower() == "true")
    snow_mod_itom: bool = field(default_factory=lambda: _env("SNOW_MOD_ITOM", "true").lower() == "true")
    # Observability (read-only); emulator on :8700 serves all three under /dynatrace, /appd, /splunk
    dynatrace_url: str = field(default_factory=lambda: _env("DYNATRACE_URL", "http://localhost:8700/dynatrace"))
    dynatrace_token: str = field(default_factory=lambda: _env("DYNATRACE_API_TOKEN", "dt0c01.demo-token"))
    appd_url: str = field(default_factory=lambda: _env("APPD_URL", "http://localhost:8700/appd"))
    appd_account: str = field(default_factory=lambda: _env("APPD_ACCOUNT", "customer1"))
    appd_client_id: str = field(default_factory=lambda: _env("APPD_CLIENT_ID", "mi-readonly"))
    appd_client_secret: str = field(default_factory=lambda: _env("APPD_CLIENT_SECRET", "demo"))
    splunk_url: str = field(default_factory=lambda: _env("SPLUNK_URL", "http://localhost:8700/splunk"))
    splunk_token: str = field(default_factory=lambda: _env("SPLUNK_TOKEN", "demo-token"))
    splunk_index: str = field(default_factory=lambda: _env("SPLUNK_INDEX", "main"))
    opsramp_tenant: str = field(default_factory=lambda: _env("OPSRAMP_TENANT_ID", "northwind"))
    opsramp_client_id: str = field(default_factory=lambda: _env("OPSRAMP_CLIENT_ID", "mi-demo-key"))
    opsramp_client_secret: str = field(default_factory=lambda: _env("OPSRAMP_CLIENT_SECRET", "mi-demo-secret"))

    # lab
    lab_sap_url: str = field(default_factory=lambda: _env("LAB_SAP_URL", "http://localhost:8300"))
    lab_sfdc_url: str = field(default_factory=lambda: _env("LAB_SFDC_URL", "http://localhost:8400"))
    lab_token: str = field(default_factory=lambda: _env("LAB_OPS_TOKEN", "lab-dev-token"))

    # LLM via your LiteLLM server (OpenAI-compatible)
    litellm_url: str = field(default_factory=lambda: _env("LITELLM_BASE_URL", ""))
    litellm_key: str = field(default_factory=lambda: _env("LITELLM_API_KEY", ""))
    model_fast: str = field(default_factory=lambda: _env("LITELLM_MODEL_FAST", "mi-fast"))
    model_reasoning: str = field(default_factory=lambda: _env("LITELLM_MODEL_REASONING", "mi-reasoning"))
    cassette_dir: str = field(default_factory=lambda: _env("LLM_CASSETTE_DIR", "recordings"))

    # Outgoing e-mail (RCA reports and other shares). Only allow-listed recipient domains are ever used.
    email_mode: str = field(default_factory=lambda: _env("EMAIL_MODE", "smtp"))        # off | smtp | graph
    smtp_host: str = field(default_factory=lambda: _env("SMTP_HOST", "localhost"))
    smtp_port: int = field(default_factory=lambda: int(_env("SMTP_PORT", "2525")))
    smtp_security: str = field(default_factory=lambda: _env("SMTP_SECURITY", "none"))  # none | starttls | ssl
    smtp_user: str = field(default_factory=lambda: _env("SMTP_USER", ""))
    smtp_password: str = field(default_factory=lambda: _env("SMTP_PASSWORD", ""))
    email_from: str = field(default_factory=lambda: _env("EMAIL_FROM", "mi-cockpit@northwind.example"))
    email_from_name: str = field(default_factory=lambda: _env("EMAIL_FROM_NAME", "MI Cockpit"))
    email_allowed_domains: str = field(default_factory=lambda: _env("EMAIL_ALLOWED_DOMAINS", ""))

    # OpenTelemetry export of the platform's own traces, metrics and logs (Admin → Telemetry)
    otel_enabled: bool = field(default_factory=lambda: _env("OTEL_ENABLED", "false").lower() in ("1", "true", "yes"))
    otel_endpoint: str = field(default_factory=lambda: _env("OTEL_ENDPOINT", _env("OTEL_COLLECTOR_EMU", "")))
    otel_protocol: str = field(default_factory=lambda: _env("OTEL_PROTOCOL", "http/protobuf"))
    otel_headers: str = field(default_factory=lambda: _env("OTEL_HEADERS", ""))
    otel_traces: bool = field(default_factory=lambda: _env("OTEL_TRACES", "true").lower() in ("1", "true", "yes"))
    otel_metrics: bool = field(default_factory=lambda: _env("OTEL_METRICS", "true").lower() in ("1", "true", "yes"))
    otel_logs: bool = field(default_factory=lambda: _env("OTEL_LOGS", "false").lower() in ("1", "true", "yes"))
    otel_sample_ratio: float = field(default_factory=lambda: float(_env("OTEL_SAMPLE_RATIO", "1.0")))
    otel_insecure: bool = field(default_factory=lambda: _env("OTEL_INSECURE", "false").lower() in ("1", "true", "yes"))
    otel_environment: str = field(default_factory=lambda: _env("OTEL_ENVIRONMENT", "prototype"))

    # LOB agents (separate repos, A2A)
    agent_urls: dict[str, str] = field(default_factory=lambda: {
        "erp": _env("AGENT_ERP_URL", "http://localhost:8501"),
        "network": _env("AGENT_NETWORK_URL", "http://localhost:8502"),
        "security": _env("AGENT_SECURITY_URL", "http://localhost:8503"),
        "cloud": _env("AGENT_CLOUD_URL", "http://localhost:8504"),
    })
    a2a_api_key: str = field(default_factory=lambda: _env("A2A_API_KEY", "a2a-dev-key"))
    agent_keys: dict[str, str] = field(default_factory=lambda: _pairs(_env(
        "AGENT_KEYS",
        "agent-erp:erp-dev-key,agent-network:net-dev-key,agent-security:sec-dev-key,agent-cloud:cloud-dev-key",
    )))

    # API / Cockpit
    public_base_url: str = field(default_factory=lambda: _env("PUBLIC_BASE_URL", "http://localhost:8000"))
    api_url: str = field(default_factory=lambda: _env("MI_API_URL", "http://localhost:8000"))
    session_secret: str = field(default_factory=lambda: _env("SESSION_SECRET", "change-me-session-secret"))
    cockpit_users: str = field(default_factory=lambda: _env(
        "COCKPIT_USERS", "priya.nair:demo123:mim_manager,arjun.mehta:demo123:lob_engineer,maria.rossi:demo123:elt_viewer"))
    auth_entra_enabled: bool = field(default_factory=lambda: _env("AUTH_ENTRA_ENABLED", "false").lower() == "true")
    # Microsoft Entra ID (OpenID Connect, authorization code + PKCE). Redirect URI: {PUBLIC_BASE_URL}/auth/entra/callback
    entra_tenant_id: str = field(default_factory=lambda: _env("ENTRA_TENANT_ID", ""))
    entra_client_id: str = field(default_factory=lambda: _env("ENTRA_CLIENT_ID", ""))
    entra_client_secret: str = field(default_factory=lambda: _env("ENTRA_CLIENT_SECRET", ""))
    # demo only: a form that fakes an Entra token (UPN, groups, app roles) to show the role mapping without a tenant
    auth_entra_simulate: bool = field(default_factory=lambda: _env("AUTH_ENTRA_SIMULATE", "false").lower() == "true")

    # Teams (no admin): Workflows webhook out, outgoing webhook in
    teams_url_warroom: str = field(default_factory=lambda: _env("TEAMS_WORKFLOW_URL_WARROOM", ""))
    teams_url_exec: str = field(default_factory=lambda: _env("TEAMS_WORKFLOW_URL_EXEC", ""))
    comms_timezone: str = field(default_factory=lambda: _env("COMMS_TIMEZONE", "UTC"))
    brand_name: str = field(default_factory=lambda: _env("BRAND_NAME", "MI Cockpit"))
    brand_show_name: bool = field(default_factory=lambda: _env("BRAND_SHOW_NAME", "true").lower() == "true")
    teams_hmac: str = field(default_factory=lambda: _env("TEAMS_OUTGOING_HMAC", ""))           # /teams/outgoing (one team)
    teams_hmac_exec: str = field(default_factory=lambda: _env("TEAMS_OUTGOING_HMAC_EXEC", ""))       # /teams/outgoing/exec
    teams_hmac_warroom: str = field(default_factory=lambda: _env("TEAMS_OUTGOING_HMAC_WARROOM", ""))  # /teams/outgoing/warroom
    teams_approvers: dict[str, str] = field(default_factory=lambda: _pairs(_env(
        "TEAMS_APPROVERS", "")))   # only for people whose Teams identity is not their Cockpit one

    def users(self) -> dict[str, tuple[str, str]]:
        out: dict[str, tuple[str, str]] = {}
        for item in filter(None, (p.strip() for p in self.cockpit_users.split(","))):
            parts = item.split(":")
            if len(parts) == 3:
                out[parts[0]] = (parts[1], parts[2])
        return out

    def demo_seconds(self, business_seconds: float) -> float:
        """Convert business time (what the scenario says) to wall-clock seconds."""
        return max(1.0, business_seconds / max(self.demo_speed, 1.0))


settings = Settings()
