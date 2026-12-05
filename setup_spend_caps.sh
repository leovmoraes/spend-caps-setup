#!/usr/bin/env bash
# ==============================================================================
# Script de Automação de Spend Cap (Gemini API & Vertex AI) para Google Cloud
# ==============================================================================
set -uo pipefail

# Cores para formatação de saída no terminal
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BLUE='\033[0;34m'
NC='\033[0m'

# Variáveis configuráveis
BILLING_ID=""
QUOTA_PROJECT=""
LIMIT_UNITS=""
CURRENCY=""
IGNORE_PROJECTS=""

exibir_ajuda() {
    cat << EOF
Uso: $0 [OPÇÕES]

Opções:
  -b, --billing-id ID_BILLING   ID da Billing Account (ex: 01XXXX-XXXXXX-XXXXXX)
  -l, --limit VALOR             Valor do Spend Cap em moeda inteira (ex: 1, 50, 100)
  -c, --currency MOEDA          Código da moeda (ex: BRL, USD). Padrão: BRL
  -q, --quota-project PROJETO   Projeto para cobrança de cota da API (opcional)
  -i, --ignore "p1 p2"          Lista de IDs de projetos para ignorar (separados por espaço)
  -h, --help                    Exibe esta ajuda

Exemplos:
  $0                            # Modo Interativo (Assistente guiado)
  $0 -b 01A2B3-4C5D6E-7F8G9H -l 50 -c BRL
  $0 -b 01A2B3-4C5D6E-7F8G9H -l 1 -i "projeto-prod-1 projeto-prod-2"
EOF
    exit 0
}

# 1. Leitura de flags de linha de comando
while [[ $# -gt 0 ]]; do
    case "$1" in
        -b|--billing-id) BILLING_ID="$2"; shift 2 ;;
        -l|--limit) LIMIT_UNITS="$2"; shift 2 ;;
        -c|--currency) CURRENCY="$2"; shift 2 ;;
        -q|--quota-project) QUOTA_PROJECT="$2"; shift 2 ;;
        -i|--ignore) IGNORE_PROJECTS="$2"; shift 2 ;;
        -h|--help) exibir_ajuda ;;
        *) echo -e "${RED}Opção inválida: $1${NC}"; exibir_ajuda ;;
    esac
done

echo -e "${BLUE}============================================================${NC}"
echo -e "${BLUE}        CONFIGURAÇÃO DE SPEND CAPS EM MASSA (GCP)           ${NC}"
echo -e "${BLUE}        (Proteção de custos: Gemini API & Vertex AI)        ${NC}"
echo -e "${BLUE}============================================================${NC}"

# 2. Validações preliminares
if ! command -v gcloud &> /dev/null || ! command -v curl &> /dev/null; then
    echo -e "${RED}❌ Erro: 'gcloud' e 'curl' precisam estar instalados.${NC}"
    exit 1
fi

ACCOUNT_ATUAL=$(gcloud config get-value account 2>/dev/null || true)
if [ -z "${ACCOUNT_ATUAL}" ]; then
    echo -e "${RED}❌ Erro: Nenhuma conta autenticada no gcloud. Execute 'gcloud auth login'.${NC}"
    exit 1
fi
echo -e "👤 Autenticado como: ${GREEN}${ACCOUNT_ATUAL}${NC}"

# 3. Descoberta e Seleção da Billing Account
if [ -z "${BILLING_ID}" ]; then
    echo -e "\n🔍 Buscando Contas de Faturamento acessíveis..."
    mapfile -t BILLING_ACCOUNTS < <(gcloud billing accounts list --filter="open=true" --format="value(name.basename(),displayName)")

    TOTAL_CONTAS=${#BILLING_ACCOUNTS[@]}
    if [ "${TOTAL_CONTAS}" -eq 0 ]; then
        echo -e "${RED}❌ Nenhuma Conta de Faturamento ativa encontrada para o usuário.${NC}"
        exit 1
    elif [ "${TOTAL_CONTAS}" -eq 1 ]; then
        BILLING_ID=$(echo "${BILLING_ACCOUNTS[0]}" | awk '{print $1}')
        NOME_CONTA=$(echo "${BILLING_ACCOUNTS[0]}" | cut -f2- -d' ')
        echo -e "👉 Conta identificada automaticamente: ${GREEN}${BILLING_ID}${NC} (${NOME_CONTA})"
    else
        echo -e "Selecione a Conta de Faturamento:"
        for i in "${!BILLING_ACCOUNTS[@]}"; do
            B_ID=$(echo "${BILLING_ACCOUNTS[$i]}" | awk '{print $1}')
            B_NAME=$(echo "${BILLING_ACCOUNTS[$i]}" | cut -f2- -d' ')
            echo "  [$((i + 1))] ${B_ID} - ${B_NAME}"
        done
        read -rp "Digite o número da conta desejada: " ESCOLHA
        INDICE=$((ESCOLHA - 1))
        BILLING_ID=$(echo "${BILLING_ACCOUNTS[$INDICE]}" | awk '{print $1}')
    fi
fi

# 4. Determinação do Quota Project
if [ -z "${QUOTA_PROJECT}" ]; then
    QUOTA_PROJECT=$(gcloud config get-value project 2>/dev/null || true)
    if [ -z "${QUOTA_PROJECT}" ]; then
        QUOTA_PROJECT=$(gcloud billing projects list --billing-account="${BILLING_ID}" --filter="billingEnabled=true" --limit=1 --format="value(projectId)" 2>/dev/null || true)
    fi
fi

if [ -n "${QUOTA_PROJECT}" ]; then
    echo -e "🔧 Projeto de Quota API: ${GREEN}${QUOTA_PROJECT}${NC}"
    gcloud services enable billingbudgets.googleapis.com --project="${QUOTA_PROJECT}" &>/dev/null || true
fi

# 5. Definição da Moeda e Limite
if [ -z "${CURRENCY}" ]; then
    CURRENCY="BRL"
    read -rp "👉 Informe o código da Moeda [padrão: ${CURRENCY}]: " INPUT_CURRENCY
    CURRENCY="${INPUT_CURRENCY:-$CURRENCY}"
fi

if [ -z "${LIMIT_UNITS}" ]; then
    LIMIT_UNITS="1"
    read -rp "👉 Informe o limite mensal de Spend Cap em ${CURRENCY} [padrão: ${LIMIT_UNITS}]: " INPUT_LIMIT
    LIMIT_UNITS="${INPUT_LIMIT:-$LIMIT_UNITS}"
fi

if [ -z "${IGNORE_PROJECTS}" ]; then
    read -rp "👉 Projetos a IGNORAR (separados por espaço, ou Enter para nenhum): " IGNORE_PROJECTS
fi

echo -e "\n${YELLOW}--- Parâmetros Definidos ---${NC}"
echo -e "Billing Account : ${GREEN}${BILLING_ID}${NC}"
echo -e "Spend Cap Limite: ${GREEN}${CURRENCY} ${LIMIT_UNITS},00 / mês${NC} (por serviço/projeto)"
echo -e "Projetos Ignorar: ${YELLOW}${IGNORE_PROJECTS:-[Nenhum]}${NC}"
echo -e "----------------------------"

read -rp "Deseja prosseguir com a aplicação dos Spend Caps? (s/N): " CONFIRMAR
if [[ ! "${CONFIRMAR}" =~ ^[sS]$ ]]; then
    echo "Operação cancelada."
    exit 0
fi

# 6. Execução
TOKEN=$(gcloud auth print-access-token)
EXISTING=$(gcloud billing budgets list --billing-account="$BILLING_ID" --format="value(displayName)" 2>/dev/null || true)

echo -e "\n🔍 Listando projetos ativos na conta..."
mapfile -t PROJETOS < <(gcloud billing projects list --billing-account="$BILLING_ID" --filter="billingEnabled=true" --format="value(projectId)")

TOTAL_PROJ=${#PROJETOS[@]}
echo -e "Total de projetos encontrados: ${GREEN}${TOTAL_PROJ}${NC}\n"

for PID in "${PROJETOS[@]}"; do
    if [[ " $IGNORE_PROJECTS " == *" $PID "* ]]; then
        echo -e "⏭️  [IGNORADO] ${PID}"
        continue
    fi

    PNUM=$(gcloud projects describe "$PID" --format="value(projectNumber)" 2>/dev/null || true)
    if [[ -z "$PNUM" ]]; then
        echo -e "${YELLOW}⚠️  [SEM PERMISSÃO NO PROJETO] ${PID}${NC}"
        continue
    fi

    for SVC in "Gemini API|services/AEFD-7695-64FA" "Vertex AI|services/C7E2-9256-1043"; do
        SVC_NAME="${SVC%%|*}"
        SVC_ID="${SVC##*|}"
        BNAME="Spend Cap ${SVC_NAME} - ${PID}"

        if echo "$EXISTING" | grep -Fxq "$BNAME"; then
            echo -e "ℹ️  [JA EXISTE] ${BNAME}"
            continue
        fi

        PAYLOAD=$(cat <<EOF
{
  "displayName": "$BNAME",
  "budgetFilter": {
    "projects": ["projects/$PNUM"],
    "services": ["$SVC_ID"],
    "calendarPeriod": "MONTH",
    "creditTypesTreatment": "EXCLUDE_ALL_CREDITS"
  },
  "amount": {
    "specifiedAmount": {
      "currencyCode": "$CURRENCY",
      "units": "$LIMIT_UNITS"
    }
  },
  "thresholdRules": [
    {"thresholdPercent": 0.5, "spendBasis": "CURRENT_SPEND"},
    {"thresholdPercent": 0.8, "spendBasis": "CURRENT_SPEND"},
    {"thresholdPercent": 1.0, "spendBasis": "CURRENT_SPEND"}
  ],
  "notificationsRule": {
    "enableProjectLevelRecipients": true
  },
  "spendCap": {
    "inputState": "CONFIGURED"
  }
}
EOF
)

        AUTH_HEADER="Authorization: Bearer $TOKEN"
        QUOTA_HEADER=""
        [ -n "$QUOTA_PROJECT" ] && QUOTA_HEADER="X-Goog-User-Project: $QUOTA_PROJECT"

        RESP=$(curl -s -w "\n%{http_code}" -X POST \
            "https://billingbudgets.googleapis.com/v1/billingAccounts/${BILLING_ID}/budgets" \
            -H "$AUTH_HEADER" \
            ${QUOTA_HEADER:+-H "$QUOTA_HEADER"} \
            -H "Content-Type: application/json" \
            -d "$PAYLOAD")

        CODE=$(echo "$RESP" | tail -n1)
        BODY=$(echo "$RESP" | sed '$d')

        if [ "$CODE" -eq 200 ]; then
            echo -e "${GREEN}✅ [$CODE] ${BNAME} (Spend Cap Ativo)${NC}"
        else
            echo -e "${RED}❌ [$CODE] ${BNAME}${NC}"
            echo -e "   Motivo: ${BODY}"
        fi
    done
done

echo -e "\n${GREEN}Processo concluído com sucesso!${NC}"
