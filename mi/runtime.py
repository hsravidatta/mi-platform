"""Runtime settings managed from the MI Cockpit Admin pages.

Precedence: a value saved in the Cockpit (table mi_setting) > environment / .env > built-in default.
Secrets are encrypted at rest (Fernet; key derived from SESSION_SECRET, or SETTINGS_KEY if set).
Every process (api, worker, intake) re-applies saved settings every few seconds, so most changes take effect without a
restart. Users, roles and the Entra ID mapping also live in the database (imported once from config/access.yaml and
COCKPIT_USERS), so they are edited in the Cockpit too.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from mi import db
from mi.config import Settings, _pairs, settings

_BASE = Settings()        # environment / built-in values, before any Cockpit overrides

log = logging.getLogger("mi.runtime")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS mi_setting (
  key TEXT PRIMARY KEY,
  value JSONB NOT NULL,
  updated_by TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS mi_setting_audit (
  id BIGSERIAL PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  actor TEXT NOT NULL,
  area TEXT NOT NULL,
  item TEXT NOT NULL,
  change TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mi_role (
  id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  approve_max_tier INT NOT NULL DEFAULT 0,
  approve_domains JSONB NOT NULL DEFAULT '[]',
  can JSONB NOT NULL DEFAULT '[]',
  builtin BOOLEAN NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS mi_user (
  login TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  team TEXT NOT NULL DEFAULT '',
  upn TEXT,
  role TEXT NOT NULL,
  admin BOOLEAN NOT NULL DEFAULT false,
  enabled BOOLEAN NOT NULL DEFAULT true,
  password_hash TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_login TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS mi_user_upn ON mi_user (lower(upn)) WHERE upn IS NOT NULL AND upn <> '';
CREATE TABLE IF NOT EXISTS mi_health_check (
  id BIGSERIAL PRIMARY KEY,
  ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  connector TEXT NOT NULL,
  status TEXT NOT NULL,
  latency_ms INT,
  message TEXT
);
CREATE INDEX IF NOT EXISTS mi_health_check_conn ON mi_health_check (connector, id DESC);
CREATE TABLE IF NOT EXISTS mi_health_state (
  connector TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  since TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_ts TIMESTAMPTZ NOT NULL DEFAULT now(),
  latency_ms INT,
  message TEXT,
  failures INT NOT NULL DEFAULT 0
);
"""


# ------------------------------------------------------------------ setting definitions
@dataclass
class Def:
    key: str
    group: str
    label: str
    kind: str = "str"            # str | secret | bool | int | float | select | url | text | json
    attr: str | None = None      # attribute on mi.config.settings
    env: str | None = None
    help: str = ""
    options: list[str] = field(default_factory=list)
    default: Any = None


DEFS: list[Def] = [
    # ServiceNow
    Def("itsm_adapter", "servicenow", "Mode", "select", "itsm_adapter", "ITSM_ADAPTER", "mock = built-in emulator, pdi = your instance", ["mock", "pdi"]),
    Def("snow_url", "servicenow", "Instance URL", "url", "snow_url", "SNOW_INSTANCE_URL", "https://devNNNNNN.service-now.com (no trailing path)"),
    Def("snow_user", "servicenow", "Integration user", "str", "snow_user", "SNOW_USER", "Basic auth user, e.g. mi.integration"),
    Def("snow_password", "servicenow", "Password", "secret", "snow_password", "SNOW_PASSWORD"),
    Def("snow_timeout", "servicenow", "Timeout (s)", "int", "snow_timeout", "SNOW_TIMEOUT", "per request", default=20),
    Def("snow_close_code", "servicenow", "Resolution code", "str", "snow_close_code", "SNOW_CLOSE_CODE",
        "used when the platform resolves an incident; blank = read from the instance (Solution provided on new releases)"),
    Def("snow_mi_query", "servicenow", "Which incidents are major incidents", "str", "snow_mi_query", "SNOW_MI_QUERY",
        "encoded query the MI intake agent sweeps every minute (and at start-up), on top of watching every change; "
        "default: active P1s and anything proposed/accepted in the MIM Workbench"),
    # OpsRamp
    Def("opsramp_url", "opsramp", "API base URL", "url", "opsramp_url", "OPSRAMP_BASE_URL", "https://<tenant>.api.opsramp.com"),
    Def("opsramp_tenant", "opsramp", "Tenant ID", "str", "opsramp_tenant", "OPSRAMP_TENANT_ID"),
    Def("opsramp_client_id", "opsramp", "Client ID (key)", "str", "opsramp_client_id", "OPSRAMP_CLIENT_ID"),
    Def("opsramp_client_secret", "opsramp", "Client secret", "secret", "opsramp_client_secret", "OPSRAMP_CLIENT_SECRET"),
    # SolarWinds
    # ServiceNow modules
    Def("snow_mod_change", "servicenow", "Module · Change Management", "bool", "snow_mod_change", "SNOW_MOD_CHANGE",
        "read change_request: recent changes for the Context agent, changes linked to an MI (read only)"),
    Def("snow_mod_problem", "servicenow", "Module · Problem Management", "bool", "snow_mod_problem", "SNOW_MOD_PROBLEM",
        "read open problems / known errors; create the problem record with the RCA"),
    Def("rca_problem_mode", "servicenow", "RCA → problem record", "select", None, "RCA_PROBLEM_MODE",
        "existing_or_create = use the problem the MIM process opened for the MI (incident.problem_id or "
        "first_reported_by_task), else open one · existing_only = never open one · create = always open a new one · off",
        ["existing_or_create", "existing_only", "create", "off"], default="existing_or_create"),
    Def("rca_problem_attach", "servicenow", "Attach the RCA report to the problem", "bool", None, "RCA_PROBLEM_ATTACH",
        "uploads RCA-<INC>.html (with the fishbone) through the Attachment API; replaced when the RCA is regenerated",
        default=True),
    Def("rca_problem_fields", "servicenow", "Write the RCA into problem fields", "bool", None, "RCA_PROBLEM_FIELDS",
        "cause_notes (root cause, five whys), fix_notes (resolution), work note with preventive actions", default=True),
    Def("snow_mod_itom", "servicenow", "Module · ITOM (CMDB + Event Management alerts)", "bool", "snow_mod_itom", "SNOW_MOD_ITOM",
        "read cmdb_ci / cmdb_rel_ci and em_alert (ITOM Health)"),
    # Dynatrace
    Def("dynatrace_url", "dynatrace", "Environment URL", "url", "dynatrace_url", "DYNATRACE_URL",
        "https://<environment-id>.live.dynatrace.com (or your Managed /e/<id>)"),
    Def("dynatrace_token", "dynatrace", "API token", "secret", "dynatrace_token", "DYNATRACE_API_TOKEN",
        "scopes: problems.read, entities.read"),
    # AppDynamics
    Def("appd_url", "appdynamics", "Controller URL", "url", "appd_url", "APPD_URL", "https://<account>.saas.appdynamics.com"),
    Def("appd_account", "appdynamics", "Account name", "str", "appd_account", "APPD_ACCOUNT"),
    Def("appd_client_id", "appdynamics", "API client name", "str", "appd_client_id", "APPD_CLIENT_ID",
        "Administration → API Clients; role with read access"),
    Def("appd_client_secret", "appdynamics", "API client secret", "secret", "appd_client_secret", "APPD_CLIENT_SECRET"),
    # Splunk
    Def("splunk_url", "splunk", "Management URL", "url", "splunk_url", "SPLUNK_URL", "https://<splunk>:8089 (REST API port)"),
    Def("splunk_token", "splunk", "Authentication token", "secret", "splunk_token", "SPLUNK_TOKEN",
        "Settings → Tokens; the user needs search rights on the index"),
    Def("splunk_index", "splunk", "Index to search", "str", "splunk_index", "SPLUNK_INDEX", "e.g. main or app_logs"),
    # LiteLLM
    Def("llm_mode", "litellm", "LLM mode", "select", "llm_mode", "LLM_MODE", "rules = no model calls", ["rules", "live", "record", "replay"]),
    Def("litellm_url", "litellm", "LiteLLM base URL", "url", "litellm_url", "LITELLM_BASE_URL", "without /v1"),
    Def("litellm_key", "litellm", "LiteLLM API key", "secret", "litellm_key", "LITELLM_API_KEY"),
    Def("model_fast", "litellm", "Alias: fast", "str", "model_fast", "LITELLM_MODEL_FAST", "model name or alias in LiteLLM"),
    Def("model_reasoning", "litellm", "Alias: reasoning", "str", "model_reasoning", "LITELLM_MODEL_REASONING"),
    Def("llm_prices", "litellm", "Prices for cost estimates", "json", None, "LLM_PRICES",
        'USD per 1M tokens, input and output, by model name or alias; "*" for any other. '
        'e.g. {"mi-fast": [0.25, 1.25], "mi-reasoning": [3, 15]}. Empty = no cost shown.', default="{}"),
    # Impersonation (act as another user), regulated
    Def("imp_enabled", "impersonation", "Allow impersonation", "bool", None, "IMP_ENABLED",
        "admins can act as another user (demos of several personas, support). Off by default", default=False),
    Def("imp_impersonators", "impersonation", "Who may impersonate", "str", None, "IMP_IMPERSONATORS",
        "comma-separated admin logins; empty = every admin. Never someone who is themselves impersonated"),
    Def("imp_targets", "impersonation", "Whom", "select", None, "IMP_TARGETS",
        "non_admins (default) · demo_users = local/demo accounts only · all (admins too)",
        ["non_admins", "demo_users", "all"], default="non_admins"),
    Def("imp_consent", "impersonation", "Consent", "select", None, "IMP_CONSENT",
        "consent = the person must accept in the Cockpit within 10 min (people can pre-consent in their profile) · "
        "notify = they are told (Cockpit and e-mail) · none", ["consent", "notify", "none"], default="consent"),
    Def("imp_max_minutes", "impersonation", "Maximum duration (minutes)", "int", None, "IMP_MAX_MINUTES",
        "the session returns to the admin's own identity after this", default=30),
    Def("imp_allow_decisions", "impersonation", "Allow decisions while impersonating", "bool", None, "IMP_ALLOW_DECISIONS",
        "approve, reject, declare, resolve, post updates as the person (recorded as 'X as Y'); off = view and chat only",
        default=False),
    # Runbooks in a separate Git repository (lab / dev / test)
    Def("rbgit_mode", "rbgit", "Runbooks from Git", "select", None, "RBGIT_MODE",
        "live = your repository · emulator = a local repository seeded with the sample runbooks · off = knowledge/runbooks "
        "in the platform's own repository", ["live", "emulator", "off"], default="emulator"),
    Def("rbgit_url", "rbgit", "Repository URL", "str", None, "RBGIT_URL",
        "https://github.com/northwind/mi-runbooks.git or git@github.com:northwind/mi-runbooks.git"),
    Def("rbgit_branch", "rbgit", "Branch", "str", None, "RBGIT_BRANCH", "", default="main"),
    Def("rbgit_path", "rbgit", "Folder", "str", None, "RBGIT_PATH", "runbooks are the .md files in this folder", default="runbooks"),
    Def("rbgit_username", "rbgit", "HTTPS user name", "str", None, "RBGIT_USERNAME",
        "x-access-token (GitHub) · oauth2 (GitLab) · any (Azure DevOps)", default="x-access-token"),
    Def("rbgit_token", "rbgit", "HTTPS token", "secret", None, "RBGIT_TOKEN", "read (pull) and write (push) on the repository"),
    Def("rbgit_token_vault", "rbgit", "…or token from the vault", "str", None, "RBGIT_TOKEN_VAULT", "vault secret with a 'token' field"),
    Def("rbgit_ssh_vault", "rbgit", "SSH key from the vault", "str", None, "RBGIT_SSH_VAULT", "for git@… URLs: vault secret with an ssh_key (deploy key)"),
    Def("rbgit_push", "rbgit", "Upload from the Cockpit", "select", None, "RBGIT_PUSH",
        "direct = commit to the branch · branch = a new branch per runbook, for a pull/merge request", ["direct", "branch"], default="direct"),
    Def("rbgit_author_name", "rbgit", "Commit author (fallback)", "str", None, "RBGIT_AUTHOR_NAME",
        "used when the signed-in admin has no name; normally the admin is the author", default="MI platform"),
    Def("rbgit_author_email", "rbgit", "Commit author e-mail (fallback)", "str", None, "RBGIT_AUTHOR_EMAIL", "",
        default="mi-platform@northwind.example"),
    Def("rbgit_webhook_secret", "rbgit", "Webhook secret", "secret", None, "RBGIT_WEBHOOK_SECRET",
        "GitHub/GitLab push webhook to <cockpit>/api/hooks/git with this secret: runbooks are pulled on every push"),
    # Knowledge: your RAG agent (it indexes Confluence, SharePoint, wikis…)
    Def("rag_mode", "knowledge", "RAG agent", "select", None, "RAG_MODE",
        "live = your RAG agent · emulator = built-in demo agent over the sample documents · off", ["live", "emulator", "off"], default="emulator"),
    Def("rag_url", "knowledge", "RAG agent URL", "url", None, "RAG_URL", "base URL of the agent (its agent card is at /.well-known/agent-card.json)",
        default="http://localhost:8960"),
    Def("rag_protocol", "knowledge", "Protocol", "select", None, "RAG_PROTOCOL",
        "a2a = JSON-RPC message/send with skill 'retrieve' (like the LOB agents) · rest = POST /v1/retrieve", ["a2a", "rest"], default="a2a"),
    Def("rag_api_key", "knowledge", "RAG agent API key", "secret", None, "RAG_API_KEY", "sent as X-API-Key"),
    Def("rag_top_k", "knowledge", "Results per question", "int", None, "RAG_TOP_K", "", default=5),
    Def("kn_in_context", "knowledge", "Context agent adds knowledge to each MI", "bool", None, "KN_IN_CONTEXT", "", default=True),
    Def("kn_in_qa", "knowledge", "@mi answers questions from knowledge", "bool", None, "KN_IN_QA",
        "war-room questions that aren't about the MI's own status", default=True),
    Def("kn_in_rca", "knowledge", "RCA lists the knowledge consulted", "bool", None, "KN_IN_RCA", "", default=True),
    # MI ownership
    Def("owner_request_timeout_min", "ownership", "Owner's time to answer a request (minutes)", "int", None,
        "OWNER_REQUEST_TIMEOUT_MIN", "after this a MIM manager who asked may take over, with a reason; admins may at any time",
        default=10),
    # Vault (secrets for remediation)
    Def("vault_provider", "vault", "Where secrets are kept", "select", None, "VAULT_PROVIDER",
        "local = encrypted in the platform's database · hashicorp = HashiCorp Vault / OpenBao (KV v2) · "
        "azure = Azure Key Vault", ["local", "hashicorp", "azure"], default="local"),
    Def("vault_addr", "vault", "Vault address", "url", None, "VAULT_ADDR", "https://vault.northwind.example:8200"),
    Def("vault_namespace", "vault", "Namespace", "str", None, "VAULT_NAMESPACE", "Vault Enterprise / HCP only, e.g. admin/itops"),
    Def("vault_auth", "vault", "Sign-in", "select", None, "VAULT_AUTH", "token, or AppRole (recommended)",
        ["token", "approle"], default="token"),
    Def("vault_token", "vault", "Token", "secret", None, "VAULT_TOKEN", "a periodic token with read/list on the prefix"),
    Def("vault_approle_mount", "vault", "AppRole mount", "str", None, "VAULT_APPROLE_MOUNT", "", default="approle"),
    Def("vault_role_id", "vault", "AppRole role ID", "str", None, "VAULT_ROLE_ID"),
    Def("vault_secret_id", "vault", "AppRole secret ID", "secret", None, "VAULT_SECRET_ID"),
    Def("vault_kv_mount", "vault", "KV v2 mount", "str", None, "VAULT_KV_MOUNT", "", default="secret"),
    Def("vault_prefix", "vault", "Path prefix", "str", None, "VAULT_PREFIX",
        "secrets live at <mount>/data/<prefix><name>; the policy only needs this prefix", default="mi-platform/"),
    Def("azure_kv_url", "vault", "Azure Key Vault URL", "url", None, "AZURE_KV_URL", "https://<name>.vault.azure.net"),
    Def("azure_kv_tenant", "vault", "Azure tenant ID", "str", None, "AZURE_KV_TENANT"),
    Def("azure_kv_client_id", "vault", "Azure client ID", "str", None, "AZURE_KV_CLIENT_ID",
        "app registration with the 'Key Vault Secrets User' role (Officer to save from here)"),
    Def("azure_kv_client_secret", "vault", "Azure client secret", "secret", None, "AZURE_KV_CLIENT_SECRET"),
    # AWX / Ansible Automation Platform
    Def("awx_mode", "awx", "AWX integration", "select", None, "AWX_MODE",
        "live = your AWX / Ansible Automation Platform · emulator = built-in demo AWX (lab hosts) · "
        "off = remediation runs through the built-in executor only", ["live", "emulator", "off"], default="emulator"),
    Def("awx_url", "awx", "AWX URL", "url", None, "AWX_URL",
        "https://awx.northwind.example (AAP 2.4+: the controller URL; the platform adds /api/v2 or /api/controller/v2)",
        default="http://localhost:8900"),
    Def("awx_api_prefix", "awx", "API path", "select", None, "AWX_API_PREFIX",
        "/api/v2 for AWX and AAP ≤ 2.4 controller; /api/controller/v2 through the AAP 2.5 gateway",
        ["/api/v2", "/api/controller/v2"], default="/api/v2"),
    Def("awx_token", "awx", "OAuth2 token", "secret", None, "AWX_TOKEN",
        "a token for a user with Execute on the mapped job templates and Read on the inventory"),
    Def("awx_token_vault", "awx", "…or token from the vault", "str", None, "AWX_TOKEN_VAULT",
        "name of a vault secret with a 'token' field; wins over the token above"),
    Def("awx_inventory", "awx", "Inventory", "str", None, "AWX_INVENTORY",
        "the AWX inventory the platform may target (name); hosts outside it are never touched", default="MI Lab"),
    Def("awx_organization", "awx", "Organization", "str", None, "AWX_ORGANIZATION",
        "where the platform creates machine credentials it pushes from the vault", default="Northwind"),
    Def("awx_job_timeout_min", "awx", "Job timeout (minutes)", "int", None, "AWX_JOB_TIMEOUT_MIN",
        "a job still running after this is cancelled and the step fails", default=15),
    # Remediation guard rails
    # AWX job template catalog, kept locally for the Runbook agent (docs/16 §11)
    Def("awx_catalog_label", "awxcatalog", "Templates the platform may use: label", "str", None, "AWX_CATALOG_LABEL",
        "only job templates with this label are catalogued (empty = every template the AWX user can read)",
        default="mi-remediation"),
    Def("awx_catalog_delta_s", "awxcatalog", "Check AWX for changes every (seconds)", "int", None, "AWX_CATALOG_DELTA_S",
        "reads AWX's activity stream since the last change seen: one small call", default=60),
    Def("awx_catalog_full_hours", "awxcatalog", "Full comparison every (hours)", "int", None, "AWX_CATALOG_FULL_HOURS",
        "safety net: re-reads every template", default=24),
    Def("awx_catalog_webhook_secret", "awxcatalog", "Webhook token", "secret", None, "AWX_CATALOG_WEBHOOK_SECRET",
        "AWX notification (webhook) on project update success sends it as the X-MI-Token header; the platform then "
        "syncs at once"),
    Def("rem_check_mode", "remediation", "Dry run (check mode) before approval", "bool", None, "REM_CHECK_MODE",
        "AWX runs the job in check mode on the targets; the approver sees what would change", default=True),
    Def("rem_canary", "remediation", "Canary host first", "bool", None, "REM_CANARY",
        "one host first, verified, before the rest", default=True),
    Def("rem_batch_size", "remediation", "Batch size after the canary", "int", None, "REM_BATCH_SIZE",
        "hosts per AWX job; a target group can lower it", default=5),
    Def("rem_stop_on_failure", "remediation", "Stop and roll back on the first failed batch", "bool", None,
        "REM_STOP_ON_FAILURE", "runs the mapped rollback template on the failed batch", default=True),
    Def("rem_cmdb_check", "remediation", "CMDB impact check", "select", None, "REM_CMDB_CHECK",
        "real_only = Lab hosts may run without being in the MI's CMDB impact (dev / test machines) · all = every host "
        "must be in the impact", ["real_only", "all"], default="real_only"),
    Def("rem_allow_real", "remediation", "Allow hosts marked Real", "bool", None, "REM_ALLOW_REAL",
        "master switch: off = only Lab hosts are ever touched, whatever the target groups say", default=False),
    # War-room Action agent
    Def("warroom_action_enabled", "agentbehaviour", "War-room Action agent", "bool", None, "WARROOM_ACTION_ENABLED",
        "reads war-room messages for 'ticket can be closed', 'restarted', 'please roll back', 'update the execs', "
        "'need a DBA' and proposes the next step to the MI owner", default=True),
    Def("warroom_action_ack", "agentbehaviour", "Acknowledge in the war room", "bool", None, "WARROOM_ACTION_ACK",
        "the agent says in the chat what it understood and that the owner confirms in the Cockpit", default=True),
    Def("warroom_action_auto_monitoring", "agentbehaviour", "Move to Monitoring by itself", "bool", None,
        "WARROOM_ACTION_AUTO_MONITORING", "when someone reports a fix as done; resolving always needs a person",
        default=False),
    # OpenTelemetry (the platform's own telemetry)
    Def("otel_enabled", "telemetry", "Export telemetry", "bool", "otel_enabled", "OTEL_ENABLED", "send the platform's traces, metrics and logs over OTLP"),
    Def("otel_endpoint", "telemetry", "OTLP endpoint", "url", "otel_endpoint", "OTEL_ENDPOINT",
        "collector or vendor base URL without /v1/…, e.g. http://otel-collector:4318 (HTTP) or http://otel-collector:4317 (gRPC)"),
    Def("otel_protocol", "telemetry", "Protocol", "select", "otel_protocol", "OTEL_PROTOCOL", "", ["http/protobuf", "grpc"]),
    Def("otel_headers", "telemetry", "Headers", "secret", "otel_headers", "OTEL_HEADERS",
        "comma-separated key=value, e.g. Authorization=Api-Token …, x-honeycomb-team=…, DD-API-KEY=…"),
    Def("otel_traces", "telemetry", "Traces", "bool", "otel_traces", "OTEL_TRACES", "HTTP in/out, Postgres, Redis, Temporal workflows and activities"),
    Def("otel_metrics", "telemetry", "Metrics", "bool", "otel_metrics", "OTEL_METRICS", "HTTP, MIs, approvals, integration health, AI tokens, events, e-mail"),
    Def("otel_logs", "telemetry", "Logs", "bool", "otel_logs", "OTEL_LOGS", "Python logs at INFO and above"),
    Def("otel_sample_ratio", "telemetry", "Trace sample ratio", "float", "otel_sample_ratio", "OTEL_SAMPLE_RATIO", "1 = every trace, 0.1 = 10 %"),
    Def("otel_insecure", "telemetry", "gRPC without TLS", "bool", "otel_insecure", "OTEL_INSECURE", "only for an in-cluster collector"),
    Def("otel_environment", "telemetry", "Environment name", "str", "otel_environment", "OTEL_ENVIRONMENT", "resource attribute deployment.environment.name"),
    # Outgoing e-mail
    Def("email_mode", "email", "Send e-mail with", "select", "email_mode", "EMAIL_MODE",
        "smtp = your relay or Exchange Online SMTP AUTH (the emulator by default); graph = the sender's own Microsoft 365 "
        "mailbox (Mail.Send, delegated); off = no e-mail", ["smtp", "graph", "off"]),
    Def("email_allowed_domains", "email", "Allowed recipient domains", "str", "email_allowed_domains", "EMAIL_ALLOWED_DOMAINS",
        "comma-separated, e.g. northwind.example, northwind.co.uk. Empty = the domains of registered users. "
        "Anything else is refused, whoever sends it"),
    Def("email_from", "email", "From address", "str", "email_from", "EMAIL_FROM", "SMTP only; must be allowed to send on your relay"),
    Def("email_from_name", "email", "From name", "str", "email_from_name", "EMAIL_FROM_NAME"),
    Def("smtp_host", "email", "SMTP host", "str", "smtp_host", "SMTP_HOST", "e.g. smtp.office365.com or your relay"),
    Def("smtp_port", "email", "SMTP port", "int", "smtp_port", "SMTP_PORT", "587 with STARTTLS, 465 with SSL, 25 on an internal relay"),
    Def("smtp_security", "email", "SMTP security", "select", "smtp_security", "SMTP_SECURITY", "", ["starttls", "ssl", "none"]),
    Def("smtp_user", "email", "SMTP user", "str", "smtp_user", "SMTP_USER", "empty for an unauthenticated internal relay"),
    Def("smtp_password", "email", "SMTP password", "secret", "smtp_password", "SMTP_PASSWORD"),
    # Microsoft 365 / Teams (delegated Graph)
    Def("m365_mode", "teams", "Teams integration", "select", "m365_mode", "M365_MODE",
        "live = your tenant via each MIM manager's Microsoft 365 token; emulator = built-in demo Teams; off = webhook only",
        ["live", "emulator", "off"]),
    Def("m365_read_messages", "teams", "Read channel messages into the war room", "bool", "m365_read_messages",
        "M365_READ_MESSAGES", "needs ChannelMessage.Read.All (admin consent once). Turn off if not granted, or Connect fails"),
    Def("m365_read_transcripts", "teams", "Read war-room meeting transcripts", "bool", "m365_read_transcripts",
        "M365_READ_TRANSCRIPTS", "needs OnlineMeetingTranscript.Read.All (admin consent once). Uploading a transcript always works"),
    Def("m365_scopes_at_signin", "teams", "Ask for Teams permissions at Cockpit sign-in", "bool", "m365_scopes_at_signin",
        "M365_SCOPES_AT_SIGNIN", "one sign-in for both; if your tenant blocks user consent, sign-in itself would fail"),
    Def("m365_sn_field_warroom", "teams", "ServiceNow field: war-room channel link", "str", "m365_sn_field_warroom",
        "M365_SN_FIELD_WARROOM", "on the MI incident; filled by ServiceNow when it creates the Teams channel"),
    Def("m365_sn_field_meeting", "teams", "ServiceNow field: war-room meeting join link", "str", "m365_sn_field_meeting",
        "M365_SN_FIELD_MEETING", "the meeting ServiceNow schedules in the war-room channel (blank: found from its invite "
        "posted in the channel); transcripts are read after the meeting ends"),
    Def("m365_default_warroom", "teams", "Default war-room channel link", "str", "m365_default_warroom",
        "M365_DEFAULT_WARROOM_LINK", "used when ServiceNow gives none and nobody sets one for the MI"),
    Def("m365_default_exec", "teams", "Default exec channel link", "str", "m365_default_exec", "M365_DEFAULT_EXEC_LINK",
        "the standing executive-leadership channel; the MIM manager can paste a different one on each MI"),
    Def("graph_url", "teams", "Emulator Graph URL", "url", "graph_url", "GRAPH_URL", "only used in emulator mode"),
    # Teams fallbacks
    Def("teams_url_warroom", "teams", "Fallback Workflows URL: war room", "secret", "teams_url_warroom", "TEAMS_WORKFLOW_URL_WARROOM", "the URL contains a signature: treated as a secret"),
    Def("teams_url_exec", "teams", "Fallback Workflows URL: exec", "secret", "teams_url_exec", "TEAMS_WORKFLOW_URL_EXEC"),
    Def("teams_hmac_warroom", "teams", "Outgoing webhook token: war-room team", "secret", "teams_hmac_warroom",
        "TEAMS_OUTGOING_HMAC_WARROOM", "the team your MIM / war-room channel is in (any name). In Teams: Manage team → "
        "Apps → Create an outgoing webhook, callback URL <public address>/teams/outgoing/warroom, then paste the security "
        "token Teams shows here. There @MI does everything: status, summary, approve/reject, and notes go to the war room"),
    Def("teams_hmac_exec", "teams", "Outgoing webhook token: exec team", "secret", "teams_hmac_exec",
        "TEAMS_OUTGOING_HMAC_EXEC", "the team your executive / leadership channel is in (any name). Callback URL "
        "<public address>/teams/outgoing/exec. Read-only there: @MI answers status and summary <INC>, nothing else"),
    Def("teams_hmac", "teams", "Outgoing webhook token: single team (older setup)", "secret", "teams_hmac",
        "TEAMS_OUTGOING_HMAC", "only when one team holds both channels: callback URL <public address>/teams/outgoing "
        "(full commands). Leave empty when you use the two tokens above"),
    Def("teams_approvers", "teams", "Teams name → Cockpit login (exceptions only)", "text", "teams_approvers", "TEAMS_APPROVERS",
        "leave empty when people sign in to the Cockpit with the same Entra ID they use in Teams: they are matched by "
        "their Entra identity. Only for someone with a different identity: Teams name:cockpit login, comma-separated, "
        "e.g. Priya Nair:priya.nair"),
    # Salesforce
    # Sign-in
    Def("auth_entra_enabled", "signin", "Microsoft Entra ID sign-in", "bool", "auth_entra_enabled", "AUTH_ENTRA_ENABLED"),
    Def("entra_tenant_id", "signin", "Directory (tenant) ID", "str", "entra_tenant_id", "ENTRA_TENANT_ID"),
    Def("entra_client_id", "signin", "Application (client) ID", "str", "entra_client_id", "ENTRA_CLIENT_ID"),
    Def("entra_client_secret", "signin", "Client secret", "secret", "entra_client_secret", "ENTRA_CLIENT_SECRET"),
    Def("auth_entra_simulate", "signin", "Show 'Simulate Entra sign-in' (demo only)", "bool", "auth_entra_simulate", "AUTH_ENTRA_SIMULATE"),
    Def("entra.default_role", "signin", "Default role for unlisted Entra users", "select", None, None, "", [], "elt_viewer"),
    Def("entra.allow_unlisted", "signin", "Allow Entra users not in the user list", "bool", None, None, "if off, only listed users or mapped app roles/groups get in", default=True),
    Def("entra.app_roles", "signin", "App role → MI role", "json", None, None, "", default={}),
    Def("entra.groups", "signin", "Group (object ID or name) → MI role", "json", None, None, "", default={}),
    # Network
    Def("https_proxy", "network", "HTTPS proxy", "str", None, "HTTPS_PROXY", "http://proxy.corp:8080; used for ServiceNow, OpsRamp, Entra, Teams, LiteLLM"),
    Def("http_proxy", "network", "HTTP proxy", "str", None, "HTTP_PROXY"),
    Def("no_proxy", "network", "No proxy for", "str", None, "NO_PROXY", "internal names are always added: the platform's "
        "services, and on Kubernetes every *.svc and *.cluster.local name and the API server. Add RDS / ElastiCache / "
        "in-VPC names here if they must not go through the proxy"),
    Def("tls_verify", "network", "Verify TLS certificates", "bool", "tls_verify", "TLS_VERIFY", "turn off only to diagnose", default=True),
    Def("ca_bundle_pem", "network", "Extra CA certificates (PEM)", "text", None, "CA_BUNDLE_PEM", "paste your corporate root/intercepting CA if TLS inspection is used"),
    # General / health
    Def("public_base_url", "general", "Public base URL", "url", "public_base_url", "PUBLIC_BASE_URL", "used in Teams links and the Entra redirect URI"),
    Def("brand_name", "general", "Product name", "str", "brand_name", "BRAND_NAME",
        "shown in the header, the browser tab and the login page (white-labelling)"),
    Def("brand_show_name", "general", "Show the name next to the logo", "bool", "brand_show_name", "BRAND_SHOW_NAME",
        "turn off when the logo already contains the name"),
    # Audit & sign-in governance
    Def("signin_lock_after", "audit", "Lock a local account after (failed sign-ins in a row)", "int", None, "SIGNIN_LOCK_AFTER",
        "0 = never lock. Entra ID accounts use Entra's own smart lock-out", default=5),
    Def("signin_lock_minutes", "audit", "Lock for (minutes)", "int", None, "SIGNIN_LOCK_MINUTES",
        "counted from the last failed attempt; an admin can unlock sooner in Governance → Sign-ins", default=15),
    Def("audit_siem_url", "audit", "Forward to SIEM (webhook URL)", "url", None, "AUDIT_SIEM_URL",
        "every audit and sign-in record is posted here in order, so a copy lives outside the platform. Empty = off. "
        "Splunk HEC: https://splunk:8088/services/collector/event"),
    Def("audit_siem_format", "audit", "Format", "select", None, "AUDIT_SIEM_FORMAT",
        "json = an array of records; splunk_hec = Splunk HTTP Event Collector events", ["json", "splunk_hec"], default="json"),
    Def("audit_siem_token", "audit", "Token", "secret", None, "AUDIT_SIEM_TOKEN",
        "sent as 'Bearer <token>' (json) or 'Splunk <token>' (HEC)"),
    Def("comms_exec_ai", "agentbehaviour", "AI rewrites the executive update", "bool", None, "COMMS_EXEC_AI",
        "off: the executive update is exactly the template (Admin → Agents → Message templates) filled with facts; "
        "on: the AI rewrites it for business readers (keeping numbers, names and times)", default=False),
    Def("comms_timezone", "general", "Time zone for update times", "str", "comms_timezone", "COMMS_TIMEZONE",
        "IANA name used in war-room and exec updates, e.g. Asia/Kolkata, Europe/Berlin, UTC"),
    Def("demo_speed", "general", "Demo speed (business time ÷ wall time)", "float", "demo_speed", "DEMO_SPEED"),
    # Performance & scale (live: read on every pass, no restart)
    Def("comms_workers", "scale", "Comms agent: MIs prepared in parallel", "int", None, "COMMS_WORKERS",
        "each 20-second pass; raise when hundreds of MIs run", default=8),
    Def("context_per_tick", "scale", "Context agent: packs refreshed per pass", "int", None, "CONTEXT_PER_TICK",
        "stalest first; each pack queries ServiceNow, OpsRamp, Dynatrace, AppDynamics and Splunk", default=10),
    Def("dash_cards", "scale", "Dashboard: full MI cards", "int", None, "DASH_CARDS",
        "the rest are counted in the stage × priority grid", default=12),
    Def("health_interval_s", "health", "Health check interval (s)", "int", "health_interval_s", "HEALTH_INTERVAL_S", "", default=60),
    Def("health_fail_threshold", "health", "Failures before alerting", "int", "health_fail_threshold", "HEALTH_FAIL_THRESHOLD", "consecutive failed checks", default=2),
    Def("health_notify_teams", "health", "Post integration alerts to Teams", "bool", "health_notify_teams", "HEALTH_NOTIFY_TEAMS", "", default=True),
]
# What people call each integration in this company (e.g. ServiceNow = "DSNow" or "IRIS"). Shown everywhere instead
# of the product name: Cockpit, timeline, Teams posts, work notes. Blank = the product name.
PRODUCTS = {"servicenow": "ServiceNow", "teams": "Microsoft Teams", "opsramp": "OpsRamp", "dynatrace": "Dynatrace",
            "splunk": "Splunk", "appdynamics": "AppDynamics"}
DEFS += [Def(f"alias_{g}", g, "Display name (alias)", "str", None, f"ALIAS_{g.upper()}",
             f"what people here call {name}, e.g. {'DSNow or IRIS' if g == 'servicenow' else 'a short internal name'}; "
             f"shown everywhere instead of '{name}'. Blank = {name}") for g, name in PRODUCTS.items()]
ALIAS_RE = r"^[\w][\w .&()/+\-]{0,29}$"
BY_KEY = {d.key: d for d in DEFS}


_alias_cache: dict = {"t": 0.0, "v": {}}


def aliases() -> dict[str, str]:
    """{product name: alias} for the integrations that have one (cached 10 s; cleared when settings change)."""
    if time.time() - _alias_cache["t"] < 10:
        return _alias_cache["v"]
    try:
        raw = _raw()
    except Exception:
        return {}
    out = {}
    for g, name in PRODUCTS.items():
        a = (get(f"alias_{g}", raw) or "").strip()
        if a and a != name:
            out[name] = a
    _alias_cache.update(t=time.time(), v=out)
    return out


def brand(text: str, al: dict[str, str] | None = None) -> str:
    """Replace product names with the company's aliases in human-readable text. Idempotent: text that already is the
    alias is left alone, even when the alias contains the product name (e.g. 'ServiceNow Prod')."""
    if not text:
        return text
    al = aliases() if al is None else al
    for name, a in al.items():
        pats = [rf"\b{re.escape(name)}\b"] + ([r"\bTeams\b"] if name == "Microsoft Teams" else [])
        parts = text.split(a)
        for p in pats:
            parts = [re.sub(p, a, x) for x in parts]
        text = a.join(parts)
    return text
    al = aliases() if al is None else al
    for name, a in al.items():
        text = re.sub(rf"\b{re.escape(name)}\b", a, text)
        if name == "Microsoft Teams":
            text = re.sub(r"\bTeams\b", a, text)
    return text
INTERNAL_NO_PROXY = "localhost,127.0.0.1,::1,postgres,redis,nats,temporal,api,worker,intake,mock-servicenow,mock-opsramp,mock-observability,mock-graph," \
                    "lab-sap,lab-sfdc,lab-monitor,mock-awx,mock-rag,lab-linux-1,lab-linux-2,agent-erp,agent-network,agent-security,agent-cloud,nginx," \
                    ".svc,.cluster.local,.internal"   # Kubernetes: nats.nats.svc, temporal-frontend.temporal.svc, …
if os.environ.get("KUBERNETES_SERVICE_HOST"):           # the Kubernetes API server's own address
    INTERNAL_NO_PROXY += "," + os.environ["KUBERNETES_SERVICE_HOST"]
_env_snapshot = {k: os.environ.get(k) for k in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy")}


# ------------------------------------------------------------------ secrets
def _fernet():
    from cryptography.fernet import Fernet
    seed = os.environ.get("SETTINGS_KEY") or settings.session_secret
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("mi-settings:" + seed).encode()).digest()))


def encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode()


def decrypt(token: str) -> str:
    return _fernet().decrypt(token.encode()).decode()


def mask(value: str | None) -> str:
    if not value:
        return ""
    return "•••• " + value[-4:] if len(value) > 8 else "••••"


# ------------------------------------------------------------------ passwords (scrypt)
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}"


def check_password(pw: str, stored: str | None) -> bool:
    try:
        _, n, r, p, salt, h = (stored or "").split("$")
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return secrets.compare_digest(got, base64.b64decode(h))
    except Exception:
        return False


# ------------------------------------------------------------------ store
def init() -> None:
    db.q(SCHEMA_SQL)
    _import_access()
    from mi import m365, profile, workflowdef
    from mi.agents import registry as agent_registry
    from mi import skills as _skills, tool_catalog as _tools
    _tools.init()                                  # before the agents: their allow-lists may name catalog tools
    agent_registry.init()
    _skills.init()                                 # adds mi_agent.skills; loads bundled skills
    workflowdef.init()
    m365.init()
    profile.init()
    from mi.agents import context as _ctx
    _ctx.init()
    from mi.agents import comms as _comms
    _comms.init()
    from mi import brand as _brand
    _brand.init()
    from mi import usage as _usage
    db.q(_usage.SQL)
    from mi import mailer as _mailer
    db.q(_mailer.SQL)
    from mi.agents import actions as _actions
    db.q(_actions.SQL)
    from mi import impersonation as _imp
    db.q(_imp.SQL)
    from mi import knowledge as _kn
    db.q(_kn.SQL)
    from mi import ownership as _own
    db.q(_own.SQL)
    from mi import remediation as _rem, vault as _vault
    db.q(_vault.SQL)
    db.q(_rem.SQL)
    from mi import governance as _gov             # after impersonation: the audit chain covers its column
    _gov.init()


def _raw() -> dict[str, dict]:
    return {r["key"]: r for r in db.q("SELECT key, value, updated_by, updated_at FROM mi_setting")}


def _decode(d: Def, stored: Any) -> Any:
    if d.kind == "secret" and isinstance(stored, dict) and "enc" in stored:
        try:
            return decrypt(stored["enc"])
        except Exception:
            log.warning("cannot decrypt %s (SESSION_SECRET/SETTINGS_KEY changed?)", d.key)
            return None
    return stored


def _cast(d: Def, v: Any) -> Any:
    if v is None:
        return None
    if d.kind == "bool":
        return v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
    if d.kind == "int":
        return int(v)
    if d.kind == "float":
        return float(v)
    if d.kind == "json":
        return v if isinstance(v, (dict, list)) else json.loads(v or "{}")
    return str(v).strip()


def env_value(d: Def) -> Any:
    if d.env and os.environ.get(d.env) not in (None, ""):
        return _cast(d, os.environ[d.env])
    if d.attr and hasattr(_BASE, d.attr):
        v = getattr(_BASE, d.attr)
        return ",".join(f"{k}:{x}" for k, x in v.items()) if isinstance(v, dict) else v
    return d.default


def get(key: str, raw: dict | None = None) -> Any:
    d = BY_KEY[key]
    raw = _raw() if raw is None else raw
    if key in raw:
        return _cast(d, _decode(d, raw[key]["value"]))
    return env_value(d)


def save(key: str, value: Any, actor: str) -> None:
    d = BY_KEY[key]
    v = _cast(d, value)
    stored: Any = {"enc": encrypt(v)} if d.kind == "secret" and v else v
    old = get(key)
    db.q("INSERT INTO mi_setting (key, value, updated_by, updated_at) VALUES (%s,%s,%s,now()) "
         "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_by=EXCLUDED.updated_by, updated_at=now()",
         (key, db.j(stored), actor))
    shown = (lambda x: mask(x) if d.kind == "secret" else json.dumps(x, ensure_ascii=False)[:120])
    audit(actor, "setting", key, f"{shown(old)} → {shown(v)}")
    notify()


def reset(key: str, actor: str) -> None:
    db.q("DELETE FROM mi_setting WHERE key=%s", (key,))
    audit(actor, "setting", key, "reset to .env / default")
    notify()


def audit(actor: str, area: str, item: str, change: str) -> None:
    from mi import impersonation
    imp = impersonation.current.get()
    from mi import governance                     # hash-chained, append-only (see mi/governance.py)
    governance.append("mi_setting_audit", {"actor": actor, "area": area, "item": item,
                                           "change": change + (f" [as {actor} by {imp}]" if imp else ""), "impersonator": imp})


def notify() -> None:
    _alias_cache["t"] = 0.0
    try:
        import redis
        redis.Redis.from_url(settings.redis_url).publish("mi:config", "changed")
    except Exception:
        pass
    apply()


def describe() -> list[dict]:
    raw = _raw()
    out = []
    for d in DEFS:
        stored = raw.get(d.key)
        val = get(d.key, raw)
        source = "cockpit" if stored else ("env" if d.env and os.environ.get(d.env) not in (None, "") else "default")
        out.append({"key": d.key, "group": d.group, "label": d.label, "kind": d.kind, "help": d.help,
                    "options": d.options, "source": source,
                    "updated_by": stored["updated_by"] if stored else None,
                    "updated_at": stored["updated_at"] if stored else None,
                    "value": (mask(val) if d.kind == "secret" else val), "is_set": bool(val)})
    return out


# ------------------------------------------------------------------ apply to this process
_ca_file: str | None = None


def apply() -> None:
    """Overlay saved settings onto mi.config.settings and the process environment (proxy, CA)."""
    global _ca_file
    try:
        raw = _raw()
    except Exception as exc:
        log.debug("settings not applied: %s", exc)
        return
    for d in DEFS:
        if not d.attr:
            continue
        v = get(d.key, raw)
        if d.key == "teams_approvers":
            v = _pairs(v or "")
        if v is not None:
            setattr(settings, d.attr, v)
    # proxy: saved value > original environment
    for key, names in (("https_proxy", ("HTTPS_PROXY", "https_proxy")), ("http_proxy", ("HTTP_PROXY", "http_proxy"))):
        v = get(key, raw)
        for n in names:
            if v:
                os.environ[n] = v
            elif _env_snapshot.get(n) is None:
                os.environ.pop(n, None)
    np = ",".join(filter(None, [get("no_proxy", raw) or "", INTERNAL_NO_PROXY]))
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = np
    pem = (get("ca_bundle_pem", raw) or "").strip()
    if pem:
        import certifi
        if _ca_file is None:
            _ca_file = os.path.join(tempfile.gettempdir(), "mi-ca-bundle.pem")
        with open(certifi.where()) as base, open(_ca_file, "w") as out:
            out.write(base.read() + "\n" + pem + "\n")
        settings.ca_bundle = _ca_file
    else:
        settings.ca_bundle = ""
    _access_cache["t"] = 0


def verify() -> Any:
    """httpx 'verify' argument for outbound calls."""
    if not getattr(settings, "tls_verify", True):
        return False
    return getattr(settings, "ca_bundle", "") or True


_started = False


def start_refresher(every: float = 10.0) -> None:
    """Re-apply saved settings periodically (and immediately on a 'mi:config' Redis message)."""
    global _started
    if _started:
        return
    _started = True
    apply()

    def loop() -> None:
        while True:
            time.sleep(every)
            apply()

    def listen() -> None:
        while True:
            try:
                import redis
                ps = redis.Redis.from_url(settings.redis_url).pubsub()
                ps.subscribe("mi:config")
                for m in ps.listen():
                    if m.get("type") == "message":
                        apply()
            except Exception:
                time.sleep(5)

    threading.Thread(target=loop, daemon=True, name="settings-refresh").start()
    threading.Thread(target=listen, daemon=True, name="settings-listen").start()


# ------------------------------------------------------------------ users, roles (DB) + one-time import
_access_cache: dict = {"t": 0, "v": None}


def _import_access() -> None:
    """First start: copy roles, users and the Entra mapping from config/access.yaml, passwords from COCKPIT_USERS.
    Later starts: add roles/users that are new in the file (never overwrite what the Cockpit changed)."""
    from mi import access
    cfg = access.file_config()
    for rid, r in cfg["roles"].items():
        db.q("INSERT INTO mi_role (id, label, description, approve_max_tier, approve_domains, can, builtin) "
             "VALUES (%s,%s,%s,%s,%s,%s,true) ON CONFLICT (id) DO NOTHING",
             (rid, r["label"], r.get("description", ""), r["approve"]["max_tier"], db.j(r["approve"]["domains"]),
              db.j(r.get("can", []))))
    creds = settings.users()
    for u in cfg.get("users", []):
        pw = creds.get(u["login"], (None,))[0]
        db.q("INSERT INTO mi_user (login, name, team, upn, role, admin, password_hash) VALUES (%s,%s,%s,%s,%s,%s,%s) "
             "ON CONFLICT (login) DO NOTHING",
             (u["login"], u["name"], u.get("team", ""), u.get("upn"), u["role"], bool(u.get("admin")),
              hash_password(pw) if pw else None))
    for login, (pw, role) in creds.items():      # .env-only users (not in access.yaml)
        db.q("INSERT INTO mi_user (login, name, role, password_hash) VALUES (%s,%s,%s,%s) ON CONFLICT (login) DO NOTHING",
             (login, login, role if role in cfg["roles"] else "elt_viewer", hash_password(pw)))
    e = cfg.get("entra", {})
    for key, val in (("entra.app_roles", e.get("app_roles", {})), ("entra.groups", e.get("groups", {})),
                     ("entra.default_role", e.get("default_role", "elt_viewer")),
                     ("entra.allow_unlisted", e.get("allow_unlisted", True))):
        db.q("INSERT INTO mi_setting (key, value, updated_by) VALUES (%s,%s,'import: config/access.yaml') "
             "ON CONFLICT (key) DO NOTHING", (key, db.j(val)))


def access_data() -> dict:
    """Roles, users and Entra mapping as one dict (cached for a few seconds)."""
    if _access_cache["v"] and time.time() - _access_cache["t"] < 5:
        return _access_cache["v"]
    from mi import access
    roles = {r["id"]: {"label": r["label"], "description": r["description"],
                       "approve": {"max_tier": r["approve_max_tier"], "domains": r["approve_domains"]}, "can": r["can"],
                       "builtin": r["builtin"]} for r in db.q("SELECT * FROM mi_role ORDER BY approve_max_tier DESC, id")}
    users = db.q("SELECT login, name, team, upn, role, admin, enabled, (password_hash IS NOT NULL) AS has_password, "
                 "last_login, updated_at FROM mi_user ORDER BY role, name")
    raw = _raw()
    v = {"roles": roles, "users": users, "domains": access.file_config().get("domains", {}),
         "entra": {"app_roles": get("entra.app_roles", raw) or {}, "groups": get("entra.groups", raw) or {},
                   "default_role": get("entra.default_role", raw) or "elt_viewer",
                   "allow_unlisted": get("entra.allow_unlisted", raw)}}
    _access_cache.update(t=time.time(), v=v)
    return v


def password_hash(login: str) -> tuple[bool, str | None, bool]:
    """(exists, hash, enabled) for a local login."""
    r = db.q1("SELECT password_hash, enabled FROM mi_user WHERE login=%s", (login,))
    return (bool(r), r["password_hash"] if r else None, r["enabled"] if r else False)
