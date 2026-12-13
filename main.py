"""
Cloud Run Job: Automated Daily Governance of Google Cloud Spend Caps
=====================================================================
Protects organizations and resellers from unexpected AI charges (Denial of Wallet / Token Hijacking):
1. Dynamic discovery of billing accounts and active projects.
2. Automated enforcement of monthly Spend Caps on AI services (Gemini API & Vertex AI).
3. Auto-restoration of accidentally deleted or altered spend caps.
4. Conflict detection: Preserves existing customer budget alerts without modification (Golden Rule).
5. Continuous audit logging to BigQuery and local JSONL ledger.
6. Daily executive HTML email reports via SMTP.
"""

import os
import sys
import json
import time
import random
import logging
import re
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any, Tuple, Set
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import google.auth
import google.auth.transport.requests
import requests

# ==============================================================================
# 1. Configuration and Environment Variables
# ==============================================================================
EXECUTION_ID = os.getenv("EXECUTION_ID", f"daily-run-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}")
ORGANIZATION_NAME = os.getenv("ORGANIZATION_NAME", "Cloud Governance")
QUOTA_PROJECT = os.getenv("QUOTA_PROJECT", "").strip()
DEFAULT_SPEND_CAP_LIMIT = int(os.getenv("DEFAULT_SPEND_CAP_LIMIT", "500"))
CURRENCY = os.getenv("CURRENCY", "USD").strip()
DRY_RUN = os.getenv("DRY_RUN", "false").lower() in ("true", "1", "yes")
MAX_ACCOUNTS = int(os.getenv("MAX_ACCOUNTS", "0"))  # 0 = process all
TARGET_BILLING_ACCOUNTS = os.getenv("TARGET_BILLING_ACCOUNTS", "").strip()
PACING_SECONDS = float(os.getenv("PACING_SECONDS", "0.25"))
SPEND_CAP_PREFIX = os.getenv("SPEND_CAP_PREFIX", "Cap").strip()

# BigQuery Audit Configuration
BQ_AUDIT_PROJECT = os.getenv("BQ_AUDIT_PROJECT", "").strip()
BQ_AUDIT_DATASET = os.getenv("BQ_AUDIT_DATASET", "gcp_governance").strip()
BQ_AUDIT_TABLE = os.getenv("BQ_AUDIT_TABLE", "tb_spend_caps_status").strip()
BQ_CS_VIEW = os.getenv("BQ_CS_VIEW", "").strip()  # Optional: view for CS / Account Executive mapping
LEDGER_FILE = os.getenv("LEDGER_FILE", "spend_caps_ledger.jsonl").strip()

# Reseller / Hierarchy Filtering (Optional: comma-separated master account IDs)
# e.g.: "010000-000000-000000,020000-000000-000000"
raw_masters = os.getenv("MASTER_BILLING_ACCOUNTS", "").strip()
MASTER_BILLING_ACCOUNTS = {
    b.strip() if b.strip().startswith("billingAccounts/") else f"billingAccounts/{b.strip()}"
    for b in raw_masters.split(",") if b.strip()
}

# SMTP Email Configuration
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
EMAIL_RECIPIENT = os.getenv("EMAIL_RECIPIENT", "").strip()
EMAIL_SENDER_NAME = os.getenv("EMAIL_SENDER_NAME", f"{ORGANIZATION_NAME} Automation").strip()

TARGET_SERVICES = [
    {"name": "Gemini API", "id": "services/AEFD-7695-64FA"},
    {"name": "Vertex AI", "id": "services/C7E2-9256-1C43"}
]

# ==============================================================================
# 2. Structured Cloud Logging Formatter
# ==============================================================================
class GoogleCloudLoggingFormatter(logging.Formatter):
    """Formats logs in JSON for automated ingestion by Google Cloud Logging."""
    def format(self, record: logging.LogRecord) -> str:
        log_payload = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "logging.googleapis.com/sourceLocation": {
                "file": record.pathname,
                "line": record.lineno,
                "function": record.funcName
            },
            "execution_id": EXECUTION_ID,
            "service": "spend-caps-automator"
        }
        if hasattr(record, "billing_account_id"):
            log_payload["billing_account_id"] = record.billing_account_id
        if hasattr(record, "project_id"):
            log_payload["project_id"] = record.project_id
        if hasattr(record, "service_name"):
            log_payload["service_name"] = record.service_name
        if hasattr(record, "status"):
            log_payload["status"] = record.status

        return json.dumps(log_payload, ensure_ascii=False)

logger = logging.getLogger("spend_caps_automator")
logger.setLevel(logging.INFO)
handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(GoogleCloudLoggingFormatter())
logger.handlers = [handler]

# ==============================================================================
# 3. HTTP Client with Exponential Backoff and Quota Routing
# ==============================================================================
class GCPClient:
    def __init__(self, quota_project: Optional[str] = None):
        self.quota_project = quota_project or ""
        self.creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        self.auth_req = google.auth.transport.requests.Request()
        self.refresh_token()

    def refresh_token(self):
        self.creds.refresh(self.auth_req)
        self.token = self.creds.token
        self.token_expiry = self.creds.expiry

    def get_headers(self, custom_quota_project: Optional[str] = None) -> Dict[str, str]:
        if not self.token or not self.creds.valid:
            self.refresh_token()
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json"
        }
        qp = custom_quota_project if custom_quota_project is not None else self.quota_project
        if qp:
            headers["X-Goog-User-Project"] = qp
        return headers

    def request_with_backoff(
        self,
        method: str,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
        max_retries: int = 5,
        base_delay: float = 1.0,
        billing_id: str = "",
        project_id: str = "",
        custom_quota_project: Optional[str] = None
    ) -> requests.Response:
        """Executes HTTP requests with Exponential Backoff and Full Jitter for 429 and 5xx."""
        for attempt in range(1, max_retries + 1):
            headers = self.get_headers(custom_quota_project=custom_quota_project)
            try:
                resp = requests.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=payload,
                    timeout=30
                )
                if resp.status_code == 401:
                    logger.warning("Token expired (401), refreshing credentials...")
                    self.refresh_token()
                    headers = self.get_headers(custom_quota_project=custom_quota_project)
                    resp = requests.request(method=method, url=url, headers=headers, json=payload, timeout=30)

                if resp.status_code not in (429, 500, 502, 503, 504):
                    return resp

                delay = min(30.0, (base_delay * (2 ** (attempt - 1))) + random.uniform(0.1, 0.8))
                logger.warning(
                    f"HTTP {resp.status_code}. Retry {attempt}/{max_retries}. Backoff {delay:.2f}s...",
                    extra={"billing_account_id": billing_id, "project_id": project_id}
                )
                time.sleep(delay)

            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                delay = min(30.0, (base_delay * (2 ** (attempt - 1))) + random.uniform(0.1, 0.8))
                logger.warning(
                    f"Network error/timeout: {e}. Retry {attempt}/{max_retries}. Backoff {delay:.2f}s...",
                    extra={"billing_account_id": billing_id, "project_id": project_id}
                )
                time.sleep(delay)

        return requests.request(method=method, url=url, headers=self.get_headers(), json=payload, timeout=30)

    def run_bigquery_query(self, query: str) -> List[Dict[str, Any]]:
        """Runs a BigQuery query via REST API if BQ_AUDIT_PROJECT is configured."""
        if not BQ_AUDIT_PROJECT:
            return []
        url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{BQ_AUDIT_PROJECT}/queries"
        payload = {"query": query, "useLegacySql": False}
        resp = self.request_with_backoff("POST", url, payload=payload, custom_quota_project=BQ_AUDIT_PROJECT)
        if resp.status_code != 200:
            logger.error(f"Error querying BigQuery (HTTP {resp.status_code}): {resp.text}")
            return []

        data = resp.json()
        schema_fields = [f["name"] for f in data.get("schema", {}).get("fields", [])]
        rows = []
        for r in data.get("rows", []):
            values = [v.get("v") for v in r.get("f", [])]
            rows.append(dict(zip(schema_fields, values)))

        # Handle pagination
        page_token = data.get("pageToken")
        job_id = data.get("jobReference", {}).get("jobId")
        while page_token and job_id:
            page_url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{BQ_AUDIT_PROJECT}/queries/{job_id}?pageToken={page_token}"
            page_resp = self.request_with_backoff("GET", page_url, custom_quota_project=BQ_AUDIT_PROJECT)
            if page_resp.status_code != 200:
                break
            page_data = page_resp.json()
            for r in page_data.get("rows", []):
                values = [v.get("v") for v in r.get("f", [])]
                rows.append(dict(zip(schema_fields, values)))
            page_token = page_data.get("pageToken")

        return rows

# ==============================================================================
# 4. Audit & Telemetry Manager
# ==============================================================================
class AuditManager:
    def __init__(self, gcp_client: GCPClient, project_id: str, dataset: str, table: str, ledger_path: str):
        self.client = gcp_client
        self.project_id = project_id
        self.dataset = dataset
        self.table = table
        self.ledger_path = ledger_path
        self.buffer: List[Dict[str, Any]] = []

    def record(
        self,
        billing_id: str,
        billing_name: str,
        project_id: str,
        service_id: str,
        service_name: str,
        limit: int,
        currency: str,
        status: str,
        budget_name: str,
        http_code: int = 200,
        error_msg: str = ""
    ):
        ts = datetime.now(timezone.utc).isoformat()
        entry = {
            "execution_id": EXECUTION_ID,
            "timestamp": ts,
            "billing_account_id": billing_id,
            "billing_account_name": billing_name,
            "project_id": project_id,
            "service_id": service_id,
            "service_name": service_name,
            "spend_cap_limit": limit,
            "currency": currency,
            "status": status,
            "budget_display_name": budget_name,
            "http_code": http_code,
            "error_message": error_msg
        }

        # Local append to ledger
        try:
            with open(self.ledger_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.warning(f"Could not write to local ledger: {e}")

        if self.project_id:
            self.buffer.append(entry)
            if len(self.buffer) >= 200:
                self.flush_to_bigquery()

    def flush_to_bigquery(self):
        if not self.buffer or not self.project_id:
            return

        url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{self.project_id}/datasets/{self.dataset}/tables/{self.table}/insertAll"
        payload = {
            "kind": "bigquery#tableDataInsertAllRequest",
            "rows": [{"json": row} for row in self.buffer]
        }
        resp = self.client.request_with_backoff("POST", url, payload=payload, custom_quota_project=self.project_id)
        if resp.status_code == 200:
            insert_resp = resp.json()
            errors = insert_resp.get("insertErrors", [])
            if errors:
                logger.error(f"BigQuery streaming insert partial errors: {errors[:2]}")
            else:
                logger.info(f"Successfully streamed {len(self.buffer)} records to BigQuery.")
        else:
            logger.error(f"Failed to stream audit records to BigQuery (HTTP {resp.status_code}): {resp.text}")

        self.buffer = []

# ==============================================================================
# 5. Core Discovery and Governance Helpers
# ==============================================================================
def discover_active_subaccounts(client: GCPClient) -> List[Tuple[str, str]]:
    """Dynamically discovers all open billing accounts (or sub-accounts if MASTER_BILLING_ACCOUNTS is defined)."""
    url = "https://cloudbilling.googleapis.com/v1/billingAccounts?pageSize=1000"
    resp = client.request_with_backoff("GET", url)
    if resp.status_code != 200:
        logger.error(f"Error listing billing accounts (HTTP {resp.status_code}): {resp.text}")
        return []

    data = resp.json()
    subaccounts = []
    for acc in data.get("billingAccounts", []):
        if not acc.get("open", False):
            continue

        if MASTER_BILLING_ACCOUNTS:
            if acc.get("name") in MASTER_BILLING_ACCOUNTS:
                continue
            master = acc.get("masterBillingAccount")
            if master not in MASTER_BILLING_ACCOUNTS:
                continue

        bid = acc["name"].replace("billingAccounts/", "").strip()
        name = acc.get("displayName", "").strip()
        subaccounts.append((bid, name))

    subaccounts.sort(key=lambda x: x[1])
    return subaccounts

def get_billing_projects(client: GCPClient, billing_id: str) -> List[str]:
    """Lists all active billing-enabled projects under the billing account."""
    url = f"https://cloudbilling.googleapis.com/v1/billingAccounts/{billing_id}/projects"
    resp = client.request_with_backoff("GET", url, billing_id=billing_id)
    if resp.status_code != 200:
        logger.error(f"Error listing projects for billing account {billing_id} (HTTP {resp.status_code}): {resp.text}")
        return []

    data = resp.json()
    projects = []
    for p in data.get("projectBillingInfo", []):
        if p.get("billingEnabled", False) and "projectId" in p:
            projects.append(p["projectId"])
    return projects

def get_billing_budgets(client: GCPClient, billing_id: str) -> List[Dict[str, Any]]:
    """Fetches all budgets in the billing account with pagination."""
    budgets: List[Dict[str, Any]] = []
    page_token = None
    while True:
        url = f"https://billingbudgets.googleapis.com/v1/billingAccounts/{billing_id}/budgets?pageSize=100"
        if page_token:
            url += f"&pageToken={page_token}"
        resp = client.request_with_backoff("GET", url, billing_id=billing_id)
        if resp.status_code != 200:
            logger.error(f"Error fetching budgets for account {billing_id} (HTTP {resp.status_code}): {resp.text}")
            break
        data = resp.json()
        budgets.extend(data.get("budgets", []))
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return budgets

def build_project_mappings(budgets: List[Dict[str, Any]]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Builds bidirectional mapping between project_id and project_number from existing budgets."""
    pid_to_num: Dict[str, str] = {}
    num_to_pid: Dict[str, str] = {}
    for b in budgets:
        dname = b.get("displayName", "")
        p_refs = b.get("budgetFilter", {}).get("projects", [])
        for pref in p_refs:
            pnum = pref.replace("projects/", "").strip()
            m = re.search(r"(?:Cap|Spend Cap) (?:Gemini API|Vertex AI) - (.+)$", dname)
            if m:
                pid = m.group(1).strip()
                pid_to_num[pid] = pnum
                num_to_pid[pnum] = pid
            elif " - " in dname:
                possible_pid = dname.rsplit(" - ", 1)[-1].strip()
                if possible_pid and not possible_pid.isdigit():
                    pid_to_num[possible_pid] = pnum
                    num_to_pid[pnum] = possible_pid

    return pid_to_num, num_to_pid

def check_existing_spend_cap(
    budgets: List[Dict[str, Any]],
    project_id: str,
    service_id: str,
    project_num: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Checks whether an active Spend Cap (.spendCap != None) already exists for the project and service."""
    p_ref_id = f"projects/{project_id}"
    p_ref_num = f"projects/{project_num}" if project_num else None

    for b in budgets:
        if not b.get("spendCap"):
            continue

        b_filter = b.get("budgetFilter", {})
        services = b_filter.get("services", [])
        if service_id not in services:
            continue

        projects = b_filter.get("projects", [])
        if p_ref_id in projects or (p_ref_num and p_ref_num in projects):
            return b

        dname = b.get("displayName", "")
        if dname.endswith(f" - {project_id}") or f" - {project_id}" in dname:
            return b

    return None

def find_conflicting_alert_budget(
    budgets: List[Dict[str, Any]],
    project_id: str,
    service_id: str,
    project_num: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Checks whether a non-spend-cap Alert budget created by the customer conflicts with this scope."""
    p_ref_id = f"projects/{project_id}"
    p_ref_num = f"projects/{project_num}" if project_num else None

    for b in budgets:
        if b.get("spendCap"):
            continue

        b_filter = b.get("budgetFilter", {})
        services = b_filter.get("services", [])
        if service_id not in services:
            continue

        projects = b_filter.get("projects", [])
        if p_ref_id in projects or (p_ref_num and p_ref_num in projects):
            return b

        dname = b.get("displayName", "")
        if dname.endswith(f" - {project_id}") or f" - {project_id}" in dname:
            return b

    return None

def create_spend_cap(
    client: GCPClient,
    billing_id: str,
    project_id: str,
    service_id: str,
    budget_name: str,
    limit: int,
    currency: str
) -> Tuple[int, str]:
    """Creates a Spend Cap budget via Billing Budgets API with state CONFIGURED."""
    url = f"https://billingbudgets.googleapis.com/v1/billingAccounts/{billing_id}/budgets"
    payload = {
        "displayName": budget_name,
        "budgetFilter": {
            "projects": [f"projects/{project_id}"],
            "services": [service_id],
            "calendarPeriod": "MONTH",
            "creditTypesTreatment": "EXCLUDE_ALL_CREDITS"
        },
        "amount": {
            "specifiedAmount": {
                "currencyCode": currency,
                "units": str(limit)
            }
        },
        "thresholdRules": [
            {"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"},
            {"thresholdPercent": 0.8, "spendBasis": "CURRENT_SPEND"},
            {"thresholdPercent": 1.0, "spendBasis": "CURRENT_SPEND"}
        ],
        "notificationsRule": {
            "enableProjectLevelRecipients": True
        },
        "spendCap": {
            "inputState": "CONFIGURED"
        }
    }

    resp = client.request_with_backoff("POST", url, payload=payload, billing_id=billing_id, project_id=project_id)
    return resp.status_code, resp.text

def load_cs_mapping(client: GCPClient) -> Dict[str, str]:
    """Loads account-to-representative/CS mapping if BQ_CS_VIEW is configured."""
    if not BQ_CS_VIEW or not BQ_AUDIT_PROJECT:
        return {}

    logger.info(f"Loading representative/CS mapping from {BQ_CS_VIEW}...")
    q = f"""
    SELECT billing_account_id, cs_responsavel
    FROM (
      SELECT billing_account_id, cs_responsavel,
             ROW_NUMBER() OVER (PARTITION BY billing_account_id ORDER BY COUNT(*) DESC) as rn
      FROM `{BQ_CS_VIEW}`
      WHERE cs_responsavel IS NOT NULL AND billing_account_id IS NOT NULL
      GROUP BY billing_account_id, cs_responsavel
    )
    WHERE rn = 1
    """
    rows = client.run_bigquery_query(q)
    cs_map: Dict[str, str] = {}
    for r in rows:
        bid = r.get("billing_account_id", "").strip()
        cs = r.get("cs_responsavel", "").strip()
        if bid and cs:
            cs_map[bid] = cs
    logger.info(f"Representative mapping: {len(cs_map)} accounts mapped.")
    return cs_map

# ==============================================================================
# 6. Executive Email Reporting via SMTP
# ==============================================================================
def send_executive_email_smtp(subject: str, html_content: str) -> bool:
    """Dispatches executive report via configured SMTP server."""
    if not SMTP_USER or not SMTP_PASSWORD or not EMAIL_RECIPIENT:
        logger.warning("SMTP configuration incomplete (SMTP_USER, SMTP_PASSWORD, or EMAIL_RECIPIENT missing). Skipping email.")
        return False

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"{EMAIL_SENDER_NAME} <{SMTP_USER}>"
        msg["To"] = EMAIL_RECIPIENT

        part_html = MIMEText(html_content, "html", "utf-8")
        msg.attach(part_html)

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)

        logger.info(f"📧 Executive report sent successfully to {EMAIL_RECIPIENT}.")
        return True
    except Exception as e:
        logger.error(f"Failed to send email via SMTP: {e}")
        return False

def generate_email_html(
    execution_id: str,
    start_time: str,
    duration_str: str,
    stats: Dict[str, Any],
    new_projects_protected: List[Dict[str, Any]],
    reapplied_caps: List[Dict[str, Any]],
    conflicts_alert: List[Dict[str, Any]],
    unlinked_projects: List[Dict[str, Any]]
) -> str:
    """Generates a responsive executive HTML email report."""
    total_protected_display = f"{stats.get('spend_caps_ja_existentes', 0):,}".replace(",", ".")
    total_projects_display = f"{stats.get('projetos_analisados', 0):,}".replace(",", ".")

    html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>GCP Governance Spend Caps Report</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f7fafc; margin: 0; padding: 24px; color: #2d3748; }}
    .container {{ max-width: 960px; margin: 0 auto; background: #ffffff; border-radius: 8px; border: 1px solid #e2e8f0; overflow: hidden; }}
    .header {{ background: #1a365d; padding: 24px 32px; color: #ffffff; }}
    .header h1 {{ margin: 0 0 6px 0; font-size: 20px; font-weight: 600; }}
    .header-meta {{ font-size: 13px; color: #cbd5e0; }}
    .content {{ padding: 28px 32px; }}
    .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin-bottom: 28px; }}
    .kpi-card {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 14px 16px; text-align: center; }}
    .kpi-val {{ font-size: 24px; font-weight: 700; color: #2b6cb0; margin-bottom: 4px; }}
    .kpi-lbl {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; color: #718096; font-weight: 600; }}
    .section-title {{ font-size: 16px; font-weight: 600; margin: 28px 0 12px 0; color: #1a202c; border-bottom: 2px solid #edf2f7; padding-bottom: 8px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-bottom: 24px; }}
    th {{ background: #f7fafc; color: #4a5568; font-weight: 600; text-align: left; padding: 10px 12px; border-bottom: 2px solid #e2e8f0; font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; }}
    td {{ padding: 10px 12px; border-bottom: 1px solid #edf2f7; vertical-align: middle; }}
    .alert-row {{ background-color: #fffaf0; }}
    .tag-danger {{ background: #fed7d7; color: #9b2c2c; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: 600; }}
    .tag-warning {{ background: #feebc8; color: #9c4221; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: 600; }}
    .tag-success {{ background: #c6f6d5; color: #22543d; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: 600; }}
    .tag-neutral {{ background: #e2e8f0; color: #4a5568; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: 600; }}
    .footer {{ background: #f7fafc; padding: 16px 32px; font-size: 12px; color: #a0aec0; border-top: 1px solid #e2e8f0; text-align: center; }}
    code {{ background: #edf2f7; padding: 2px 5px; border-radius: 4px; font-family: monospace; font-size: 12px; color: #4a5568; }}
  </style>
</head>
<body>
<div class="container">
  <div class="header">
    <h1>🛡️ {ORGANIZATION_NAME} — Spend Caps Governance Report</h1>
    <div class="header-meta">Execution: <code>{execution_id}</code> | Started: {start_time} | Duration: {duration_str}</div>
  </div>
  <div class="content">
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-val">{stats.get('contas_total', 0)}</div>
        <div class="kpi-lbl">Billing Accounts</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-val">{stats.get('contas_com_projetos', 0)}</div>
        <div class="kpi-lbl">Accounts w/ Active Projects</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-val">{total_projects_display}</div>
        <div class="kpi-lbl">Analyzed Projects</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-val" style="color: #2f855a;">{total_protected_display}</div>
        <div class="kpi-lbl">Active Spend Caps</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-val" style="color: #2b6cb0;">{len(new_projects_protected)}</div>
        <div class="kpi-lbl">New Protected Projects</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-val" style="color: #d69e2e;">{len(reapplied_caps)}</div>
        <div class="kpi-lbl">Restored Spend Caps</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-val" style="color: #e53e3e;">{len(conflicts_alert)}</div>
        <div class="kpi-lbl">Budget Alert Conflicts</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-val" style="color: #718096;">{len(unlinked_projects)}</div>
        <div class="kpi-lbl">Unlinked Projects</div>
      </div>
    </div>
"""

    if conflicts_alert:
        html += """
    <div class="section-title">🚨 Action Required: Projects Blocked by Existing Client Budget Alerts</div>
    <p style="font-size: 13px; color: #4a5568; margin-bottom: 12px;">
      The projects below have existing customer alert budgets without spend caps, causing an overlap conflict.
      <strong>Per Golden Rule, customer budgets were NOT modified.</strong> Coordination with account manager/CS is recommended.
    </p>
    <table>
      <thead>
        <tr>
          <th>Billing Account</th>
          <th>Billing ID</th>
          <th>Account Lead / CS</th>
          <th>Project</th>
          <th>Service</th>
          <th>Conflicting Client Budget</th>
          <th>Action</th>
        </tr>
      </thead>
      <tbody>
"""
        for item in conflicts_alert:
            cs_name = item.get("cs_responsavel", "Unassigned")
            html += f"""
        <tr class="alert-row">
          <td><strong>{item['billing_name']}</strong></td>
          <td><code>{item['billing_id']}</code></td>
          <td><strong>{cs_name}</strong></td>
          <td><code>{item['project_id']}</code></td>
          <td>{item['service_name']}</td>
          <td><em>{item.get('conflicting_budget', 'N/A')}</em></td>
          <td><span class="tag-danger">ALIGN CLIENT</span></td>
        </tr>
"""
        html += "</tbody></table>"

    if reapplied_caps:
        html += f"""
    <div class="section-title">🛡️ Restored Spend Caps (Previously Deleted by User or Accidentally)</div>
    <table>
      <thead>
        <tr>
          <th>Billing Account</th>
          <th>Billing ID</th>
          <th>Project</th>
          <th>Service</th>
          <th>Restored Limit</th>
          <th>Status</th>
        </tr>
      </thead>
      <tbody>
"""
        for item in reapplied_caps:
            html += f"""
        <tr>
          <td>{item['billing_name']}</td>
          <td><code>{item['billing_id']}</code></td>
          <td><code>{item['project_id']}</code></td>
          <td>{item['service_name']}</td>
          <td><strong>{CURRENCY} {DEFAULT_SPEND_CAP_LIMIT}</strong></td>
          <td><span class="tag-warning">RESTORED</span></td>
        </tr>
"""
        html += "</tbody></table>"

    if new_projects_protected:
        html += f"""
    <div class="section-title">🚀 Newly Protected Projects</div>
    <table>
      <thead>
        <tr>
          <th>Billing Account</th>
          <th>Billing ID</th>
          <th>Project</th>
          <th>Service</th>
          <th>Applied Limit</th>
          <th>Status</th>
        </tr>
      </thead>
      <tbody>
"""
        for item in new_projects_protected:
            html += f"""
        <tr>
          <td>{item['billing_name']}</td>
          <td><code>{item['billing_id']}</code></td>
          <td><code>{item['project_id']}</code></td>
          <td>{item['service_name']}</td>
          <td><strong>{CURRENCY} {DEFAULT_SPEND_CAP_LIMIT}</strong></td>
          <td><span class="tag-success">PROTECTED</span></td>
        </tr>
"""
        html += "</tbody></table>"

    if unlinked_projects:
        html += """
    <div class="section-title">📂 Unlinked / Closed Projects Since Last Run</div>
    <table>
      <thead>
        <tr>
          <th>Billing Account</th>
          <th>Billing ID</th>
          <th>Account Lead / CS</th>
          <th>Project</th>
          <th>Status</th>
        </tr>
      </thead>
      <tbody>
"""
        for item in unlinked_projects:
            cs_name = item.get("cs_responsavel", "Unassigned")
            html += f"""
        <tr>
          <td>{item['billing_name']}</td>
          <td><code>{item['billing_id']}</code></td>
          <td><strong>{cs_name}</strong></td>
          <td><code>{item['project_id']}</code></td>
          <td><span class="tag-neutral">UNLINKED</span></td>
        </tr>
"""
        html += "</tbody></table>"

    if not conflicts_alert and not reapplied_caps and not new_projects_protected:
        html += """
    <div style="background: #f0fff4; border: 1px solid #c6f6d5; border-radius: 6px; padding: 20px; text-align: center; color: #22543d; margin: 20px 0;">
      <h3 style="margin: 0 0 8px;">🎉 Environment 100% Compliant & Protected!</h3>
      <p style="margin: 0; font-size: 13px;">All projects maintain their active spend caps without conflicts or unexpected modifications.</p>
    </div>
"""

    html += f"""
  </div>
  <div class="footer">
    {ORGANIZATION_NAME} | GCP Spend Caps Automator & Cost Governance
  </div>
</div>
</body>
</html>
"""
    return html

# ==============================================================================
# 7. Main Workflow
# ==============================================================================
def main():
    start_time_dt = datetime.now(timezone.utc)
    start_time_str = start_time_dt.strftime("%Y-%m-%d %H:%M:%S UTC")

    logger.info(
        f"🚀 Starting Spend Caps Daily Governance Automator | Execution: {EXECUTION_ID}",
        extra={"status": "STARTING"}
    )

    gcp_client = GCPClient(quota_project=QUOTA_PROJECT)
    audit = AuditManager(
        gcp_client=gcp_client,
        project_id=BQ_AUDIT_PROJECT,
        dataset=BQ_AUDIT_DATASET,
        table=BQ_AUDIT_TABLE,
        ledger_path=LEDGER_FILE
    )

    # 1. Load historical protection if BigQuery audit is configured
    historically_protected_pairs: Set[str] = set()
    known_projects_by_bid: Dict[str, Set[str]] = {}

    if BQ_AUDIT_PROJECT:
        logger.info("Loading historical protection records from BigQuery...")
        q_protected = f"""
        SELECT DISTINCT project_id, service_id
        FROM `{BQ_AUDIT_PROJECT}.{BQ_AUDIT_DATASET}.{BQ_AUDIT_TABLE}`
        WHERE status IN ('ACTIVE', 'ALREADY_EXISTS', 'NEW_PROJECT_PROTECTED', 'REAPPLIED_AFTER_DELETION')
          AND project_id != 'N/A'
        """
        rows = gcp_client.run_bigquery_query(q_protected)
        historically_protected_pairs = {
            f"{r['project_id']}:{r['service_id']}" for r in rows if r.get("project_id") and r.get("service_id")
        }

        q_known = f"""
        SELECT DISTINCT billing_account_id, project_id
        FROM `{BQ_AUDIT_PROJECT}.{BQ_AUDIT_DATASET}.{BQ_AUDIT_TABLE}`
        WHERE project_id != 'N/A'
          AND timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 14 DAY)
        """
        known_rows = gcp_client.run_bigquery_query(q_known)
        for r in known_rows:
            bid = r.get("billing_account_id", "").strip()
            pid = r.get("project_id", "").strip()
            if bid and pid:
                known_projects_by_bid.setdefault(bid, set()).add(pid)

    # 2. Load Representative / CS Mapping (Optional)
    cs_map = load_cs_mapping(gcp_client)

    # 3. Discover Active Billing Accounts
    accounts = discover_active_subaccounts(gcp_client)
    logger.info(f"Discovered {len(accounts)} active billing accounts.")

    if TARGET_BILLING_ACCOUNTS:
        targets = [b.strip() for b in TARGET_BILLING_ACCOUNTS.split(",") if b.strip()]
        accounts = [(bid, name) for (bid, name) in accounts if bid in targets]
        logger.info(f"TARGET_BILLING_ACCOUNTS filter applied: {len(accounts)} accounts selected.")

    if MAX_ACCOUNTS > 0:
        accounts = accounts[:MAX_ACCOUNTS]
        logger.info(f"MAX_ACCOUNTS filter applied: processing up to {MAX_ACCOUNTS} accounts.")

    stats = {
        "contas_total": len(accounts),
        "contas_com_projetos": 0,
        "projetos_analisados": 0,
        "spend_caps_criados": 0,
        "spend_caps_ja_existentes": 0,
        "spend_caps_erros": 0
    }

    new_projects_protected: List[Dict[str, Any]] = []
    reapplied_caps: List[Dict[str, Any]] = []
    conflicts_alert: List[Dict[str, Any]] = []
    unlinked_projects: List[Dict[str, Any]] = []

    # 4. Process Each Billing Account
    for idx, (billing_id, billing_name) in enumerate(accounts, 1):
        current_projects = get_billing_projects(gcp_client, billing_id)
        current_project_set = set(current_projects)

        # Check for unlinked projects
        known_set = known_projects_by_bid.get(billing_id, set())
        for unlinked_pid in (known_set - current_project_set):
            unlinked_projects.append({
                "billing_id": billing_id,
                "billing_name": billing_name,
                "project_id": unlinked_pid,
                "cs_responsavel": cs_map.get(billing_id, "Unassigned")
            })
            audit.record(
                billing_id=billing_id,
                billing_name=billing_name,
                project_id=unlinked_pid,
                service_id="N/A",
                service_name="N/A",
                limit=0,
                currency=CURRENCY,
                status="PROJECT_UNLINKED",
                budget_name="N/A",
                http_code=200,
                error_msg="Project unlinked or deleted from billing account"
            )

        if not current_projects:
            audit.record(
                billing_id=billing_id,
                billing_name=billing_name,
                project_id="N/A",
                service_id="N/A",
                service_name="N/A",
                limit=DEFAULT_SPEND_CAP_LIMIT,
                currency=CURRENCY,
                status="NO_PROJECTS",
                budget_name="N/A",
                http_code=200,
                error_msg="No active projects with billing enabled"
            )
            continue

        stats["contas_com_projetos"] += 1
        budgets = get_billing_budgets(gcp_client, billing_id)
        pid_to_num, num_to_pid = build_project_mappings(budgets)

        for pid in current_projects:
            stats["projetos_analisados"] += 1
            pnum = pid_to_num.get(pid)
            for svc in TARGET_SERVICES:
                svc_name = svc["name"]
                svc_id = svc["id"]
                budget_name = f"{SPEND_CAP_PREFIX} - Cap {svc_name} - {pid}"[:60]
                pair_key = f"{pid}:{svc_id}"

                existing_budget = check_existing_spend_cap(budgets, pid, svc_id, project_num=pnum)
                if existing_budget:
                    stats["spend_caps_ja_existentes"] += 1
                    audit.record(
                        billing_id=billing_id,
                        billing_name=billing_name,
                        project_id=pid,
                        service_id=svc_id,
                        service_name=svc_name,
                        limit=DEFAULT_SPEND_CAP_LIMIT,
                        currency=CURRENCY,
                        status="ALREADY_EXISTS",
                        budget_name=existing_budget.get("displayName", budget_name),
                        http_code=200
                    )
                    continue

                was_previously_protected = pair_key in historically_protected_pairs
                target_status = "REAPPLIED_AFTER_DELETION" if was_previously_protected else "NEW_PROJECT_PROTECTED"

                if DRY_RUN:
                    conflicting_alert = find_conflicting_alert_budget(budgets, pid, svc_id, project_num=pnum)
                    if conflicting_alert:
                        conflicting_budget_name = conflicting_alert.get("displayName", "Unnamed Alert")
                        logger.warning(
                            f"[DRY-RUN CONFLICT] {budget_name} blocked by client budget alert: '{conflicting_budget_name}'",
                            extra={"billing_account_id": billing_id, "project_id": pid, "status": "CONFLICT_ALERT_BUDGET"}
                        )
                        audit.record(
                            billing_id=billing_id,
                            billing_name=billing_name,
                            project_id=pid,
                            service_id=svc_id,
                            service_name=svc_name,
                            limit=DEFAULT_SPEND_CAP_LIMIT,
                            currency=CURRENCY,
                            status="CONFLICT_ALERT_BUDGET",
                            budget_name=budget_name,
                            http_code=400,
                            error_msg=f"[DRY-RUN] Blocked by client alert budget: '{conflicting_budget_name}'"
                        )
                        conflicts_alert.append({
                            "billing_name": billing_name,
                            "billing_id": billing_id,
                            "project_id": pid,
                            "service_name": svc_name,
                            "conflicting_budget": conflicting_budget_name,
                            "cs_responsavel": cs_map.get(billing_id, "Unassigned")
                        })
                    else:
                        stats["spend_caps_criados"] += 1
                        logger.info(
                            f"[DRY-RUN] Would create {budget_name} ({target_status})",
                            extra={"billing_account_id": billing_id, "project_id": pid, "status": target_status}
                        )
                        audit.record(
                            billing_id=billing_id,
                            billing_name=billing_name,
                            project_id=pid,
                            service_id=svc_id,
                            service_name=svc_name,
                            limit=DEFAULT_SPEND_CAP_LIMIT,
                            currency=CURRENCY,
                            status=target_status,
                            budget_name=budget_name,
                            http_code=200
                        )
                    continue

                time.sleep(PACING_SECONDS)

                code, resp_text = create_spend_cap(
                    client=gcp_client,
                    billing_id=billing_id,
                    project_id=pid,
                    service_id=svc_id,
                    budget_name=budget_name,
                    limit=DEFAULT_SPEND_CAP_LIMIT,
                    currency=CURRENCY
                )

                if code == 200:
                    stats["spend_caps_criados"] += 1
                    logger.info(
                        f"✅ [{code}] {budget_name} created ({target_status})",
                        extra={"billing_account_id": billing_id, "project_id": pid, "status": target_status}
                    )
                    audit.record(
                        billing_id=billing_id,
                        billing_name=billing_name,
                        project_id=pid,
                        service_id=svc_id,
                        service_name=svc_name,
                        limit=DEFAULT_SPEND_CAP_LIMIT,
                        currency=CURRENCY,
                        status=target_status,
                        budget_name=budget_name,
                        http_code=code
                    )

                    report_item = {
                        "billing_name": billing_name,
                        "billing_id": billing_id,
                        "project_id": pid,
                        "service_name": svc_name,
                        "budget_name": budget_name,
                        "cs_responsavel": cs_map.get(billing_id, "Unassigned")
                    }
                    if was_previously_protected:
                        reapplied_caps.append(report_item)
                    else:
                        new_projects_protected.append(report_item)

                elif "Overlap detected" in resp_text:
                    conflicting_budget_name = ""
                    conflicting_budget_id = ""

                    m_name = re.search(r"existing cost view '([^']+)'", resp_text)
                    if m_name:
                        conflicting_budget_name = m_name.group(1).strip()
                    m_id = re.search(r"\(ID: ([^\)]+)\)", resp_text)
                    if m_id:
                        conflicting_budget_id = m_id.group(1).strip()

                    conflicting_budget = None
                    for b in budgets:
                        b_name = b.get("name", "")
                        b_id = b_name.split("/")[-1] if "/" in b_name else b_name
                        if conflicting_budget_id and b_id == conflicting_budget_id:
                            conflicting_budget = b
                            break
                        if conflicting_budget_name and b.get("displayName") == conflicting_budget_name:
                            conflicting_budget = b
                            break

                    if not conflicting_budget and conflicting_budget_id:
                        b_url = f"https://billingbudgets.googleapis.com/v1/billingAccounts/{billing_id}/budgets/{conflicting_budget_id}"
                        b_resp = gcp_client.request_with_backoff("GET", b_url, billing_id=billing_id)
                        if b_resp.status_code == 200:
                            conflicting_budget = b_resp.json()

                    if not conflicting_budget:
                        conflicting_budget = find_conflicting_alert_budget(budgets, pid, svc_id, project_num=pnum)

                    is_existing_spend_cap = False
                    if conflicting_budget and conflicting_budget.get("spendCap"):
                        is_existing_spend_cap = True
                    elif conflicting_budget_name and (
                        conflicting_budget_name.startswith(f"{SPEND_CAP_PREFIX} - Cap ") or
                        conflicting_budget_name.startswith("Cap ") or
                        conflicting_budget_name.startswith("Spend Cap")
                    ):
                        is_existing_spend_cap = True

                    if is_existing_spend_cap:
                        stats["spend_caps_ja_existentes"] += 1
                        resolved_name = (conflicting_budget.get("displayName", conflicting_budget_name)
                                         if conflicting_budget else conflicting_budget_name)
                        logger.info(
                            f"ℹ️ [EXISTING SPEND CAP] {budget_name} already protected under '{resolved_name}'",
                            extra={"billing_account_id": billing_id, "project_id": pid, "status": "ALREADY_EXISTS"}
                        )
                        audit.record(
                            billing_id=billing_id,
                            billing_name=billing_name,
                            project_id=pid,
                            service_id=svc_id,
                            service_name=svc_name,
                            limit=DEFAULT_SPEND_CAP_LIMIT,
                            currency=CURRENCY,
                            status="ALREADY_EXISTS",
                            budget_name=resolved_name or budget_name,
                            http_code=200
                        )
                        continue

                    # GOLDEN RULE: Never alter client budget. Flag for alignment.
                    if not conflicting_budget_name and conflicting_budget:
                        conflicting_budget_name = conflicting_budget.get("displayName", "Unnamed Alert")
                    if not conflicting_budget_name:
                        conflicting_budget_name = "Client Alert Budget"

                    logger.warning(
                        f"⚠️ [CLIENT BUDGET CONFLICT] {budget_name} blocked by client budget: '{conflicting_budget_name}'",
                        extra={"billing_account_id": billing_id, "project_id": pid, "status": "CONFLICT_ALERT_BUDGET"}
                    )
                    audit.record(
                        billing_id=billing_id,
                        billing_name=billing_name,
                        project_id=pid,
                        service_id=svc_id,
                        service_name=svc_name,
                        limit=DEFAULT_SPEND_CAP_LIMIT,
                        currency=CURRENCY,
                        status="CONFLICT_ALERT_BUDGET",
                        budget_name=budget_name,
                        http_code=code,
                        error_msg=f"Blocked by customer alert budget: '{conflicting_budget_name}'"
                    )
                    conflicts_alert.append({
                        "billing_name": billing_name,
                        "billing_id": billing_id,
                        "project_id": pid,
                        "service_name": svc_name,
                        "conflicting_budget": conflicting_budget_name,
                        "cs_responsavel": cs_map.get(billing_id, "Unassigned")
                    })

                else:
                    stats["spend_caps_erros"] += 1
                    logger.error(
                        f"❌ [{code}] Failed to create {budget_name}: {resp_text[:180]}",
                        extra={"billing_account_id": billing_id, "project_id": pid, "status": "FAILED"}
                    )
                    audit.record(
                        billing_id=billing_id,
                        billing_name=billing_name,
                        project_id=pid,
                        service_id=svc_id,
                        service_name=svc_name,
                        limit=DEFAULT_SPEND_CAP_LIMIT,
                        currency=CURRENCY,
                        status="FAILED",
                        budget_name=budget_name,
                        http_code=code,
                        error_message=resp_text[:250]
                    )

        if idx % 25 == 0 or idx == len(accounts):
            logger.info(f"Progress: [{idx}/{len(accounts)}] accounts processed.")

    # 5. Flush Audit Records
    audit.flush_to_bigquery()

    end_time_dt = datetime.now(timezone.utc)
    duration_secs = int((end_time_dt - start_time_dt).total_seconds())
    duration_str = f"{duration_secs // 60}m {duration_secs % 60}s"

    logger.info(f"🏁 Execution finished in {duration_str}. Stats: {json.dumps(stats, ensure_ascii=False)}")

    # 6. Dispatch Email
    email_html = generate_email_html(
        execution_id=EXECUTION_ID,
        start_time=start_time_str,
        duration_str=duration_str,
        stats=stats,
        new_projects_protected=new_projects_protected,
        reapplied_caps=reapplied_caps,
        conflicts_alert=conflicts_alert,
        unlinked_projects=unlinked_projects
    )

    email_subject = f"[{ORGANIZATION_NAME}] Daily Spend Caps Governance Report — {datetime.now().strftime('%Y-%m-%d')}"
    if conflicts_alert:
        email_subject += f" — ⚠️ {len(conflicts_alert)} Alert Conflict(s)"
    elif reapplied_caps or new_projects_protected:
        email_subject += f" — 🛡️ {len(reapplied_caps) + len(new_projects_protected)} Protected"
    else:
        email_subject += " — ✅ 100% Compliant"

    send_executive_email_smtp(
        subject=email_subject,
        html_content=email_html
    )

if __name__ == "__main__":
    main()
