#!/usr/bin/env bash
# ==============================================================================
# Deploy do Cloud Run Job de Spend Caps no Google Cloud
# ==============================================================================
set -euo pipefail

PROJECT_ID="geo-security-monitoring"
REGION="southamerica-east1"
JOB_NAME="spend-caps-job"
SERVICE_ACCOUNT="spend-caps-sa@geo-security-monitoring.iam.gserviceaccount.com"
IMAGE_URI="southamerica-east1-docker.pkg.dev/geo-security-monitoring/cloud-run-source-deploy/spend-caps-job:latest"

echo "============================================================"
echo "🚀 Fazendo build e deploy do Cloud Run Job [${JOB_NAME}]..."
echo "   Projeto Executor: ${PROJECT_ID}"
echo "   Região          : ${REGION}"
echo "   Service Account : ${SERVICE_ACCOUNT}"
echo "============================================================"

gcloud run jobs deploy "${JOB_NAME}" \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --image="${IMAGE_URI}" \
  --service-account="${SERVICE_ACCOUNT}" \
  --set-env-vars="SPEND_CAP_LIMIT=500,CURRENCY=BRL,QUOTA_PROJECT=geo-security-monitoring,DRY_RUN=true" \
  --max-retries=0 \
  --task-timeout=3600s \
  --memory=1Gi \
  --cpu=1 \
  --quiet

echo ""
echo "✅ Cloud Run Job [${JOB_NAME}] deployado com sucesso!"
echo "👉 Para executar manualmente via CLI:"
echo "   gcloud run jobs execute ${JOB_NAME} --project=${PROJECT_ID} --region=${REGION}"
echo ""
echo "👉 Para acompanhar os logs estruturados no Google Cloud Logging:"
echo "   gcloud logging read 'resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"${JOB_NAME}\"' --project=${PROJECT_ID} --limit=50 --format=\"json\""
