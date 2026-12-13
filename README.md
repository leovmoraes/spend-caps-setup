# Google Cloud Spend Caps Automator & FinOps Circuit Breaker

Automated governance, spend cap enforcement, and conflict detection for Google Cloud billing accounts and projects (including Vertex AI and Gemini API cost controls).

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/docker-%230db7ed.svg?logo=docker&logoColor=white)](https://www.docker.com/)
[![Google Cloud](https://img.shields.io/badge/Google%20Cloud-%234285F4.svg?logo=google-cloud&logoColor=white)](https://cloud.google.com/)

---

## 🎯 Overview

As generative AI workloads (Vertex AI, Gemini models, embeddings) expand across enterprise Google Cloud estates, unmanaged API consumption poses significant financial exposure. Standard billing alerts warn teams after spend thresholds have been exceeded, but proactive governance requires structured spend cap policies, continuous drift detection, and automated alerting.

**Google Cloud Spend Caps Automator** acts as a FinOps monitoring and enforcement circuit breaker:
1. **Discovers Billing Accounts & Active Budgets**: Scans target billing accounts to catalog all active projects and budgets via Google Cloud Billing APIs.
2. **Detects Spend Cap Conflicts**: Compares target contractual or policy spend limits against configured budgets, immediately flagging discrepancies (missing spend caps, misaligned thresholds, or unmonitored accounts).
3. **Multi-Channel Auditing**: Streams execution telemetry directly to Google BigQuery audit tables and logs locally in structured JSONL format.
4. **Rich HTML Executive Digest**: Delivers an automated email report with an interactive FinOps KPI scoreboard, coverage percentage, conflict breakdown, and Account Owner / Customer Success references for rapid triage.

---

## 🏗️ Architecture

```mermaid
flowchart TD
    subgraph Trigger["Trigger"]
        SCHED["Cloud Scheduler<br/>Cron Job"]
    end

    subgraph Compute["Execution Environment (Cloud Run Job / Container)"]
        JOB["Spend Caps Automator Engine<br/>(main.py)"]
    end

    subgraph Security["Secret Manager"]
        SEC["SMTP Credentials<br/>(smtp-password / app-password)"]
    end

    subgraph GCP["Google Cloud APIs"]
        BILLING["Cloud Billing and Budgets API<br/>Account Discovery and Budget Inspection"]
        BQ_AUDIT[("BigQuery Audit Table<br/>Execution Logs and Drift History")]
        BQ_CS[("BigQuery CS / Owner View<br/>Account Mapping and Contacts")]
    end

    subgraph Delivery["Notification and Alerting"]
        SMTP["Google Workspace / SMTP Relay"]
        FINOPS["FinOps and Operations Teams<br/>Executive HTML Report"]
    end

    SCHED -->|"HTTP Trigger"| JOB
    JOB -->|"Fetch Secrets"| SEC
    JOB -->|"List Accounts and Budgets"| BILLING
    JOB -->|"Enrich Account Owners"| BQ_CS
    JOB -->|"Stream Audit Records"| BQ_AUDIT
    JOB -->|"Send Alert Digest"| SMTP
    SMTP --> FINOPS
```

---

## 🚀 Key Features

- **Automated Drift & Conflict Detection**: Identifies accounts where spend caps do not match configured thresholds or where projects operate without budget ceilings.
- **Account Owner / CS Alignment**: Joins billing account metadata with CRM or customer mapping views in BigQuery to attribute alerts directly to responsible stakeholders.
- **Resilient Multi-Method Auth**: Supports Google Application Default Credentials (ADC), Workload Identity Federation, Service Account Keys, or ambient gcloud tokens.
- **Configurable Audit Persistence**: Seamlessly writes run status to BigQuery (`tb_spend_caps_status`) with fallback to local JSONL ledgers.
- **Zero-Dependency Core**: Built with minimal external dependencies (`google-auth`, `requests`) for rapid, lightweight container builds and fast startup times.
- **Interactive Bash CLI**: Includes `spend-caps-setup.sh` for guided local provisioning and budget initialization across projects.

---

## 📊 Executive Email Digest & KPIs

Every automated run produces a structured HTML summary sent to designated operations and FinOps recipients:

| Metric | Description |
| :--- | :--- |
| **Total Active Accounts** | Count of all non-closed billing accounts scanned across the organization. |
| **Accounts With Spend Caps** | Accounts with active, verified budget caps. |
| **Accounts Without Spend Caps** | Accounts lacking formal budget limits (action item for security/FinOps). |
| **Spend Cap Coverage (%)** | Percentage of active accounts guarded by automated spend caps. |
| **Detected Conflicts** | Detailed table of accounts where existing limits differ from policy limits, complete with owner/CS routing. |

---

## ⚙️ Configuration & Environment Variables

Create a `.env` file based on [`.env.example`](file://.env.example):

```bash
# Target Billing Accounts (comma-separated, without 'billingAccounts/' prefix)
TARGET_BILLING_ACCOUNTS=01ABCD-123456-789XYZ,02CDEF-987654-321UVW

# Budget naming convention prefix
BUDGET_DISPLAY_NAME_PREFIX=[FINOPS-SPEND-CAP]

# Notification Email (SMTP)
ALERT_EMAIL_RECIPIENTS=finops@example.com,cloud-ops@example.com
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=finops-automation@example.com

# Secret Manager for SMTP Password
SECRET_SMTP_NAME=projects/your-finops-project/secrets/smtp-alert-password/versions/latest

# Optional: BigQuery Auditing & Enrichment
BQ_AUDIT_PROJECT=your-finops-project
BQ_AUDIT_DATASET=finops_governance
BQ_AUDIT_TABLE=tb_spend_caps_status
# Optional CRM / Owner lookup view
BQ_CS_VIEW=your-finops-project.crm_data.vw_account_owners
```

---

## 🛠️ Quick Start

### 1. Local Run

```bash
# Clone repository
git clone https://github.com/leovmoraes/spend-caps-setup.git
cd spend-caps-setup

# Set up virtual environment
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# Configure environment
cp .env.example .env
# Edit .env with your settings

# Authenticate with Google Cloud
gcloud auth application-default login

# Run automator
python3 main.py
```

### 2. Interactive CLI

For ad-hoc project onboarding and budget cap provisioning:

```bash
chmod +x spend-caps-setup.sh
./spend-caps-setup.sh
```

### 3. Container Deployment (Cloud Run Job)

Build and deploy as a scheduled Cloud Run Job:

```bash
# 1. Build and push container
PROJECT_ID="your-finops-project"
REGION="us-central1"
IMAGE="gcr.io/${PROJECT_ID}/spend-caps-automator:latest"

gcloud builds submit --tag ${IMAGE} .

# 2. Create Cloud Run Job
gcloud run jobs create spend-caps-job \
    --project=${PROJECT_ID} \
    --region=${REGION} \
    --image=${IMAGE} \
    --set-env-vars="TARGET_BILLING_ACCOUNTS=01ABCD-123456-789XYZ,ALERT_EMAIL_RECIPIENTS=finops@example.com" \
    --service-account="finops-automator@${PROJECT_ID}.iam.gserviceaccount.com"

# 3. Schedule via Cloud Scheduler (e.g. Daily at 07:00 UTC)
gcloud scheduler jobs create http spend-caps-daily \
    --project=${PROJECT_ID} \
    --location=${REGION} \
    --schedule="0 7 * * *" \
    --time-zone="UTC" \
    --uri="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/spend-caps-job:run" \
    --http-method=POST \
    --oauth-service-account-email="finops-scheduler@${PROJECT_ID}.iam.gserviceaccount.com"
```

---

## 🔒 Security & IAM Permissions

The execution service account requires minimal, least-privilege roles:

| Role | Purpose |
| :--- | :--- |
| `roles/billing.viewer` | Read billing accounts and project linkages across target billing IDs. |
| `roles/billing.costsManager` | Inspect and configure Billing Budgets. |
| `roles/secretmanager.secretAccessor` | Read the SMTP alert password secret. |
| `roles/bigquery.dataEditor` *(Optional)* | Stream audit rows to `tb_spend_caps_status`. |
| `roles/bigquery.user` *(Optional)* | Execute query against Account Owner / CS reference view. |

---

## 📄 License

Distributed under the Apache 2.0 License. See `LICENSE` for more information.
