"""
Cloud Run Job: Automação de Spend Caps (Gemini API & Vertex AI) para Google Cloud
=================================================================================
Executa a proteção em massa de contas e projetos com:
- Logs estruturados no Google Cloud Logging
- Exponential Backoff e Full Jitter para resiliência de cotas (HTTP 429/503)
- Pacing preventivo de chamadas de API
- Verificação rigorosa de idempotência (1 GET por conta de faturamento)
- Auditoria contínua gravada em BigQuery (tb_spend_caps_status) e Ledger local
"""

import os
import sys
import csv
import json
import time
import uuid
import random
import logging
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any, Tuple

import google.auth
import google.auth.transport.requests
import requests

# ==============================================================================
# 1. Configurações e Variáveis de Ambiente
# ==============================================================================
EXECUTION_ID = os.getenv("EXECUTION_ID", f"exec-{uuid.uuid4().hex[:8]}")
QUOTA_PROJECT = os.getenv("QUOTA_PROJECT", "geo-security-monitoring")
SPEND_CAP_LIMIT = int(os.getenv("SPEND_CAP_LIMIT", "500"))
CURRENCY = os.getenv("CURRENCY", "BRL")
CSV_FILE = os.getenv("CSV_FILE", "contas_grupo_seguro_cap_500.csv")
DRY_RUN = os.getenv("DRY_RUN", "false").lower() in ("true", "1", "yes")
MAX_ACCOUNTS = int(os.getenv("MAX_ACCOUNTS", "0"))  # 0 = todas
TARGET_BILLING_ACCOUNTS = os.getenv("TARGET_BILLING_ACCOUNTS", "").strip()
PACING_SECONDS = float(os.getenv("PACING_SECONDS", "0.25"))

BQ_AUDIT_PROJECT = os.getenv("BQ_AUDIT_PROJECT", "projeto-faturamento-geral")
BQ_AUDIT_DATASET = os.getenv("BQ_AUDIT_DATASET", "faturamento_refinado")
BQ_AUDIT_TABLE = os.getenv("BQ_AUDIT_TABLE", "tb_spend_caps_status")
LEDGER_FILE = os.getenv("LEDGER_FILE", "spend_caps_ledger.jsonl")

TARGET_SERVICES = [
    {"name": "Gemini API", "id": "services/AEFD-7695-64FA"},
    {"name": "Vertex AI", "id": "services/C7E2-9256-1C43"}
]

# ==============================================================================
# 2. Configuração de Logs Estruturados para o Google Cloud Logging
# ==============================================================================
class GoogleCloudLoggingFormatter(logging.Formatter):
    """
    Formata logs em JSON compatível com o padrão do Google Cloud Logging.
    O Cloud Run ingere esse JSON no stdout e preenche severity, jsonPayload, etc.
    """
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
        # Inclui metadados extras se fornecidos no logging
        if hasattr(record, "billing_account_id"):
            log_payload["billing_account_id"] = record.billing_account_id
        if hasattr(record, "project_id"):
            log_payload["project_id"] = record.project_id
        if hasattr(record, "service_name"):
            log_payload["service_name"] = record.service_name
        if hasattr(record, "status"):
            log_payload["status"] = record.status

        return json.dumps(log_payload, ensure_ascii=False)

logger = logging.getLogger("spend_caps")
logger.setLevel(logging.INFO)
handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(GoogleCloudLoggingFormatter())
logger.handlers = [handler]

# ==============================================================================
# 3. Gerenciador de Credenciais e Requisições HTTP com Exponential Backoff
# ==============================================================================
class GCPClient:
    def __init__(self, quota_project: str):
        self.quota_project = quota_project
        self.creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        self.auth_req = google.auth.transport.requests.Request()
        self.refresh_token()

    def refresh_token(self):
        self.creds.refresh(self.auth_req)
        self.token = self.creds.token
        self.token_expiry = self.creds.expiry

    def get_headers(self) -> Dict[str, str]:
        if not self.token or not self.creds.valid:
            self.refresh_token()
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json"
        }
        if self.quota_project:
            headers["X-Goog-User-Project"] = self.quota_project
        return headers

    def request_with_backoff(
        self,
        method: str,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
        max_retries: int = 5,
        base_delay: float = 1.0,
        billing_id: str = "",
        project_id: str = ""
    ) -> requests.Response:
        """
        Executa requisições HTTP com Exponential Backoff e Full Jitter para 429 e 5xx.
        """
        for attempt in range(1, max_retries + 1):
            headers = self.get_headers()
            try:
                resp = requests.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=payload,
                    timeout=30
                )
                
                # Se recebeu 401 Unauthorized, tenta renovar token uma vez
                if resp.status_code == 401:
                    logger.warning("Token expirado (401), renovando credenciais...")
                    self.refresh_token()
                    headers = self.get_headers()
                    resp = requests.request(method=method, url=url, headers=headers, json=payload, timeout=30)

                # Se sucesso ou erro de validação de negócio (ex: 400 Overlap), retorna direto
                if resp.status_code not in (429, 500, 502, 503, 504):
                    return resp

                # Erros transitórios de cota ou servidor -> Backoff
                delay = min(30.0, (base_delay * (2 ** (attempt - 1))) + random.uniform(0.1, 0.8))
                logger.warning(
                    f"HTTP {resp.status_code} recebido ({resp.text[:120]}). Tentativa {attempt}/{max_retries}. Backoff de {delay:.2f}s...",
                    extra={"billing_account_id": billing_id, "project_id": project_id}
                )
                time.sleep(delay)

            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                delay = min(30.0, (base_delay * (2 ** (attempt - 1))) + random.uniform(0.1, 0.8))
                logger.warning(
                    f"Falha de rede/timeout: {e}. Tentativa {attempt}/{max_retries}. Backoff de {delay:.2f}s...",
                    extra={"billing_account_id": billing_id, "project_id": project_id}
                )
                time.sleep(delay)

        # Se esgotou retries, tenta uma última chamada
        return requests.request(method=method, url=url, headers=self.get_headers(), json=payload, timeout=30)

# ==============================================================================
# 4. Auditoria e Sincronização com BigQuery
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
        http_code: int,
        error_msg: Optional[str] = None
    ):
        entry = {
            "execution_id": EXECUTION_ID,
            "timestamp": datetime.now(timezone.utc).isoformat(),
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
        
        # 1. Salva no Ledger Local imediatamente
        try:
            with open(self.ledger_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.error(f"Erro ao salvar no ledger local: {e}")

        # 2. Adiciona no buffer do BigQuery
        self.buffer.append({"json": entry})
        if len(self.buffer) >= 20:
            self.flush_to_bigquery()

    def flush_to_bigquery(self):
        if not self.buffer:
            return
        
        url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{self.project_id}/datasets/{self.dataset}/tables/{self.table}/insertAll"
        payload = {
            "kind": "bigquery#tableDataInsertAllRequest",
            "rows": self.buffer
        }
        
        resp = self.client.request_with_backoff("POST", url, payload=payload)
        if resp.status_code == 200:
            res_data = resp.json()
            insert_errors = res_data.get("insertErrors", [])
            if insert_errors:
                logger.error(f"Erros de inserção no BigQuery: {insert_errors}")
            else:
                logger.info(f"Sincronizados {len(self.buffer)} registros de auditoria com BigQuery ({self.table}).")
        else:
            logger.error(f"Falha ao enviar registros para o BigQuery (HTTP {resp.status_code}): {resp.text}")
        
        self.buffer.clear()

# ==============================================================================
# 5. Lógica de Automação de Spend Caps
# ==============================================================================
def load_target_accounts(csv_path: str) -> List[Tuple[str, str]]:
    """Lê as contas seguras a partir do arquivo CSV."""
    accounts = []
    if not os.path.exists(csv_path):
        logger.error(f"Arquivo CSV não encontrado: {csv_path}")
        return accounts

    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            bid = row.get("billing_account_id", "").strip().replace('"', '')
            name = row.get("display_name", "").strip().replace('"', '')
            if bid:
                accounts.append((bid, name))
    return accounts

def get_billing_projects(client: GCPClient, billing_id: str) -> List[str]:
    """Lista todos os projetos com faturamento ativo vinculados à billing account."""
    url = f"https://cloudbilling.googleapis.com/v1/billingAccounts/{billing_id}/projects"
    resp = client.request_with_backoff("GET", url, billing_id=billing_id)
    if resp.status_code != 200:
        logger.error(f"Erro ao listar projetos da conta {billing_id} (HTTP {resp.status_code}): {resp.text}")
        return []

    data = resp.json()
    projects = []
    for p in data.get("projectBillingInfo", []):
        if p.get("billingEnabled", False) and "projectId" in p:
            projects.append(p["projectId"])
    return projects

def get_billing_budgets(client: GCPClient, billing_id: str) -> List[Dict[str, Any]]:
    """Carrega todos os orçamentos existentes na Billing Account (Único GET em memória)."""
    url = f"https://billingbudgets.googleapis.com/v1/billingAccounts/{billing_id}/budgets"
    resp = client.request_with_backoff("GET", url, billing_id=billing_id)
    if resp.status_code != 200:
        logger.error(f"Erro ao buscar orçamentos da conta {billing_id} (HTTP {resp.status_code}): {resp.text}")
        return []
    return resp.json().get("budgets", [])

def check_existing_spend_cap(
    budgets: List[Dict[str, Any]],
    project_id: str,
    service_id: str,
    expected_display_name: str
) -> Optional[str]:
    """
    Verifica em memória se já existe um Spend Cap ativo (.spendCap != None)
    para o projeto e serviço fornecido.
    """
    p_ref = f"projects/{project_id}"
    for b in budgets:
        # Só conta como Spend Cap se spendCap estiver configurado
        if not b.get("spendCap"):
            continue
        
        disp_name = b.get("displayName", "")
        if disp_name == expected_display_name:
            return disp_name
            
        b_filter = b.get("budgetFilter", {})
        services = b_filter.get("services", [])
        projects = b_filter.get("projects", [])
        
        if service_id in services and p_ref in projects:
            return disp_name or "Spend Cap Existente"
            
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
    """Cria o Spend Cap via Google Cloud Billing Budgets API."""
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

# ==============================================================================
# 6. Fluxo Principal de Execução
# ==============================================================================
def main():
    logger.info(
        f"🚀 Iniciando Spend Caps Automator | Execução: {EXECUTION_ID}",
        extra={"status": "STARTING"}
    )
    logger.info(f"Parâmetros: Limite={CURRENCY} {SPEND_CAP_LIMIT}, Quota Project={QUOTA_PROJECT}, DryRun={DRY_RUN}, CSV={CSV_FILE}")

    gcp_client = GCPClient(quota_project=QUOTA_PROJECT)
    audit = AuditManager(
        gcp_client=gcp_client,
        project_id=BQ_AUDIT_PROJECT,
        dataset=BQ_AUDIT_DATASET,
        table=BQ_AUDIT_TABLE,
        ledger_path=LEDGER_FILE
    )

    accounts = load_target_accounts(CSV_FILE)
    if not accounts:
        logger.error("Nenhuma conta carregada para processamento. Encerrando.")
        return

    # Filtro específico por contas (TARGET_BILLING_ACCOUNTS)
    if TARGET_BILLING_ACCOUNTS:
        targets = [b.strip() for b in TARGET_BILLING_ACCOUNTS.split(",") if b.strip()]
        filtered = [(bid, name) for (bid, name) in accounts if bid in targets]
        if not filtered:
            filtered = [(b, "Manual Target") for b in targets]
        accounts = filtered
        logger.info(f"Filtro TARGET_BILLING_ACCOUNTS ativo: selecionada(s) {len(accounts)} conta(s): {[a[0] for a in accounts]}")

    if MAX_ACCOUNTS > 0:
        logger.info(f"Filtro MAX_ACCOUNTS ativo: processando as primeiras {MAX_ACCOUNTS} contas de {len(accounts)}.")
        accounts = accounts[:MAX_ACCOUNTS]

    logger.info(f"Total de contas de faturamento a processar: {len(accounts)}")

    stats = {
        "contas_total": len(accounts),
        "contas_com_projetos": 0,
        "projetos_analisados": 0,
        "spend_caps_criados": 0,
        "spend_caps_ja_existentes": 0,
        "spend_caps_erros": 0
    }

    for idx, (billing_id, billing_name) in enumerate(accounts, 1):
        logger.info(
            f"[{idx}/{len(accounts)}] Analisando Conta: {billing_id} ({billing_name})...",
            extra={"billing_account_id": billing_id}
        )

        # 1. Busca projetos ativos da conta
        projects = get_billing_projects(gcp_client, billing_id)
        if not projects:
            logger.info(
                f"ℹ️ Conta {billing_id} não possui projetos com faturamento ativo.",
                extra={"billing_account_id": billing_id}
            )
            audit.record(
                billing_id=billing_id,
                billing_name=billing_name,
                project_id="N/A",
                service_id="N/A",
                service_name="N/A",
                limit=SPEND_CAP_LIMIT,
                currency=CURRENCY,
                status="NO_PROJECTS",
                budget_name="N/A",
                http_code=200,
                error_msg="Nenhum projeto ativo com faturamento"
            )
            continue

        stats["contas_com_projetos"] += 1
        logger.info(f"Encontrados {len(projects)} projetos na conta {billing_id}: {projects}", extra={"billing_account_id": billing_id})

        # 2. Carrega orçamentos existentes (apenas 1 chamada GET para toda a conta!)
        budgets = get_billing_budgets(gcp_client, billing_id)

        # 3. Processa cada projeto e serviço
        for pid in projects:
            stats["projetos_analisados"] += 1
            for svc in TARGET_SERVICES:
                svc_name = svc["name"]
                svc_id = svc["id"]
                budget_name = f"Geo - Cap {svc_name} - {pid}"[:60]

                # Checa se já existe Spend Cap ativo
                existing = check_existing_spend_cap(budgets, pid, svc_id, budget_name)
                if existing:
                    stats["spend_caps_ja_existentes"] += 1
                    logger.info(
                        f"ℹ️ [JA EXISTE] {svc_name} - {pid} (Orçamento: '{existing}')",
                        extra={"billing_account_id": billing_id, "project_id": pid, "service_name": svc_name, "status": "ALREADY_EXISTS"}
                    )
                    audit.record(
                        billing_id=billing_id,
                        billing_name=billing_name,
                        project_id=pid,
                        service_id=svc_id,
                        service_name=svc_name,
                        limit=SPEND_CAP_LIMIT,
                        currency=CURRENCY,
                        status="ALREADY_EXISTS",
                        budget_name=existing,
                        http_code=200
                    )
                    continue

                # Modo Dry-Run (Simulação)
                if DRY_RUN:
                    stats["spend_caps_criados"] += 1
                    logger.info(
                        f"[DRY-RUN] Criaria Spend Cap: {budget_name} ({CURRENCY} {SPEND_CAP_LIMIT})",
                        extra={"billing_account_id": billing_id, "project_id": pid, "service_name": svc_name, "status": "DRY_RUN"}
                    )
                    audit.record(
                        billing_id=billing_id,
                        billing_name=billing_name,
                        project_id=pid,
                        service_id=svc_id,
                        service_name=svc_name,
                        limit=SPEND_CAP_LIMIT,
                        currency=CURRENCY,
                        status="DRY_RUN",
                        budget_name=budget_name,
                        http_code=200
                    )
                    continue

                # Pacing preventivo de escrita
                time.sleep(PACING_SECONDS)

                # Cria o Spend Cap na API
                code, resp_text = create_spend_cap(
                    client=gcp_client,
                    billing_id=billing_id,
                    project_id=pid,
                    service_id=svc_id,
                    budget_name=budget_name,
                    limit=SPEND_CAP_LIMIT,
                    currency=CURRENCY
                )

                if code == 200:
                    stats["spend_caps_criados"] += 1
                    logger.info(
                        f"✅ [200 OK] {budget_name} (Spend Cap Ativado)",
                        extra={"billing_account_id": billing_id, "project_id": pid, "service_name": svc_name, "status": "ACTIVE"}
                    )
                    audit.record(
                        billing_id=billing_id,
                        billing_name=billing_name,
                        project_id=pid,
                        service_id=svc_id,
                        service_name=svc_name,
                        limit=SPEND_CAP_LIMIT,
                        currency=CURRENCY,
                        status="ACTIVE",
                        budget_name=budget_name,
                        http_code=code
                    )
                elif "Overlap detected" in resp_text:
                    stats["spend_caps_ja_existentes"] += 1
                    logger.info(
                        f"ℹ️ [OVERLAP/JA EXISTE] {budget_name}",
                        extra={"billing_account_id": billing_id, "project_id": pid, "service_name": svc_name, "status": "ALREADY_EXISTS"}
                    )
                    audit.record(
                        billing_id=billing_id,
                        billing_name=billing_name,
                        project_id=pid,
                        service_id=svc_id,
                        service_name=svc_name,
                        limit=SPEND_CAP_LIMIT,
                        currency=CURRENCY,
                        status="ALREADY_EXISTS",
                        budget_name=budget_name,
                        http_code=code,
                        error_msg=resp_text[:200]
                    )
                else:
                    stats["spend_caps_erros"] += 1
                    logger.error(
                        f"❌ [{code}] Falha ao criar {budget_name}: {resp_text[:180]}",
                        extra={"billing_account_id": billing_id, "project_id": pid, "service_name": svc_name, "status": "FAILED"}
                    )
                    audit.record(
                        billing_id=billing_id,
                        billing_name=billing_name,
                        project_id=pid,
                        service_id=svc_id,
                        service_name=svc_name,
                        limit=SPEND_CAP_LIMIT,
                        currency=CURRENCY,
                        status="FAILED",
                        budget_name=budget_name,
                        http_code=code,
                        error_msg=resp_text[:250]
                    )

    # Flush final para o BigQuery
    audit.flush_to_bigquery()

    logger.info(
        f"🏁 Execução concluída com sucesso! Estatísticas: {json.dumps(stats, ensure_ascii=False)}",
        extra={"status": "FINISHED"}
    )

if __name__ == "__main__":
    main()
