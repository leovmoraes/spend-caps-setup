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
  $0                            # Modo Interativo com Busca / Autodetecção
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

# 3. Descoberta e Seleção da Billing Account (com suporte a busca e colagem de ID)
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
        echo -e "ℹ️  Você tem acesso a ${GREEN}${TOTAL_CONTAS}${NC} contas de faturamento."

        while [ -z "${BILLING_ID}" ]; do
            echo ""
            read -rp "👉 Cole o ID da Billing (ex: 010376-645C95-AD0D8A) ou digite parte do nome para buscar: " ENTRADA
            ENTRADA_LIMPA=$(echo "${ENTRADA}" | xargs)

            # Se o usuário colou diretamente o ID (com ou sem hífens)
            if [[ "${ENTRADA_LIMPA}" =~ ^[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}$ ]]; then
                BILLING_ID="${ENTRADA_LIMPA}"
                echo -e "✅ Billing Account selecionada: ${GREEN}${BILLING_ID}${NC}"
                break
            fi

            if [ -z "${ENTRADA_LIMPA}" ]; then
                echo -e "${YELLOW}Por favor, informe um termo de busca ou cole o ID da conta.${NC}"
                continue
            fi

            # Filtra as contas pelo termo digitado (case insensitive)
            MATCHES=()
            for item in "${BILLING_ACCOUNTS[@]}"; do
                if echo "${item}" | grep -iq "${ENTRADA_LIMPA}"; then
                    MATCHES+=("${item}")
                fi
            done

            TOTAL_MATCHES=${#MATCHES[@]}
            if [ "${TOTAL_MATCHES}" -eq 0 ]; then
                echo -e "${YELLOW}⚠️ Nenhuma conta encontrada com o termo '${ENTRADA_LIMPA}'. Tente novamente.${NC}"
            elif [ "${TOTAL_MATCHES}" -eq 1 ]; then
                BILLING_ID=$(echo "${MATCHES[0]}" | awk '{print $1}')
                NOME_CONTA=$(echo "${MATCHES[0]}" | cut -f2- -d' ')
                echo -e "✅ Conta localizada: ${GREEN}${BILLING_ID}${NC} (${NOME_CONTA})"
            else
                echo -e "\nEncontradas ${GREEN}${TOTAL_MATCHES}${NC} contas com o termo '${ENTRADA_LIMPA}':"
                for i in "${!MATCHES[@]}"; do
                    B_ID=$(echo "${MATCHES[$i]}" | awk '{print $1}')
                    B_NAME=$(echo "${MATCHES[$i]}" | cut -f2- -d' ')
                    echo "  [$((i + 1))] ${B_ID} - ${B_NAME}"
                done
                read -rp "Digite o número da conta desejada: " NUM_ESCOLHA
                if [[ "${NUM_ESCOLHA}" =~ ^[0-9]+$ ]] && [ "${NUM_ESCOLHA}" -ge 1 ] && [ "${NUM_ESCOLHA}" -le "${TOTAL_MATCHES}" ]; then
                    INDICE=$((NUM_ESCOLHA - 1))
                    BILLING_ID=$(echo "${MATCHES[$INDICE]}" | awk '{print $1}')
                    NOME_CONTA=$(echo "${MATCHES[$INDICE]}" | cut -f2- -d' ')
                    echo -e "✅ Selecionado: ${GREEN}${BILLING_ID}${NC} (${NOME_CONTA})"
                else
                    echo -e "${RED}Opção inválida.${NC}"
                fi
            fi
        done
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

# 5. Listagem prévia dos projetos vinculados à Billing Account
echo -e "\n🔍 Buscando projetos vinculados à conta ${GREEN}${BILLING_ID}${NC}..."
mapfile -t PROJETOS < <(gcloud billing projects list --billing-account="$BILLING_ID" --filter="billingEnabled=true" --format="value(projectId)")
TOTAL_PROJ=${#PROJETOS[@]}

if [ "${TOTAL_PROJ}" -eq 0 ]; then
    echo -e "${YELLOW}⚠️ Nenhum projeto ativo com faturamento habilitado foi encontrado nesta conta.${NC}"
    exit 0
fi

echo -e "Encontrados ${GREEN}${TOTAL_PROJ}${NC} projetos ativos vinculados a esta conta:"
for i in "${!PROJETOS[@]}"; do
    printf "  [%2d] %s\n" "$((i + 1))" "${PROJETOS[$i]}"
done
echo ""

# 6. Definição da Moeda, Limite e Projetos a Ignorar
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
    read -rp "👉 Projetos a IGNORAR (copie da lista acima, separados por espaço, ou Enter para nenhum): " IGNORE_PROJECTS
fi

# Contabiliza quantos serão processados
PROJETOS_PROCESSAR=0
PROJETOS_IGNORADOS=0
for PID in "${PROJETOS[@]}"; do
    if [[ " $IGNORE_PROJECTS " == *" $PID "* ]]; then
        PROJETOS_IGNORADOS=$((PROJETOS_IGNORADOS + 1))
    else
        PROJETOS_PROCESSAR=$((PROJETOS_PROCESSAR + 1))
    fi
done

echo -e "\n${YELLOW}--- Parâmetros Definidos ---${NC}"
echo -e "Billing Account  : ${GREEN}${BILLING_ID}${NC}"
echo -e "Spend Cap Limite : ${GREEN}${CURRENCY} ${LIMIT_UNITS},00 / mês${NC} (por serviço/projeto)"
echo -e "Total Projetos   : ${GREEN}${TOTAL_PROJ}${NC} (${PROJETOS_PROCESSAR} a aplicar, ${PROJETOS_IGNORADOS} a ignorar)"
if [ -n "${IGNORE_PROJECTS}" ]; then
    echo -e "Projetos Ignorar : ${YELLOW}${IGNORE_PROJECTS}${NC}"
fi
echo -e "----------------------------"

read -rp "Deseja prosseguir com a aplicação dos Spend Caps? (s/N): " CONFIRMAR
if [[ ! "${CONFIRMAR}" =~ ^[sS]$ ]]; then
    echo "Operação cancelada."
    exit 0
fi

# 7. Execução
TOKEN=$(gcloud auth print-access-token)

# Obtém a lista completa de orçamentos e spend caps existentes em JSON
echo -e "\n🔍 Carregando orçamentos existentes na Billing Account..."
BUDGETS_JSON=$(gcloud billing budgets list --billing-account="$BILLING_ID" --format="json" 2>/dev/null || echo "[]")

echo -e "🚀 Iniciando aplicação dos Spend Caps..."

for PID in "${PROJETOS[@]}"; do
    if [[ " $IGNORE_PROJECTS " == *" $PID "* ]]; then
        echo -e "⏭️  [IGNORADO] ${PID}"
        continue
    fi

    # Tenta obter o projectNumber (se o operador tiver roles/viewer no projeto)
    PNUM=$(gcloud projects describe "$PID" --format="value(projectNumber)" 2>/dev/null || true)

    # Se PNUM estiver vazio, tenta extrair de orçamentos já existentes nesta billing account que referenciem o PID
    if [ -z "$PNUM" ] && [ -n "$BUDGETS_JSON" ]; then
        PNUM=$(echo "$BUDGETS_JSON" | grep -o "projects/[0-9]\+" | head -n 1 | cut -d'/' -f2 || true)
    fi

    TARGET_PROJECT="${PNUM:-$PID}"

    for SVC in "Gemini|services/AEFD-7695-64FA" "Vertex AI|services/C7E2-9256-1C43"; do
        SVC_NAME="${SVC%%|*}"
        SVC_ID="${SVC##*|}"
        
        # Nome padrão conciso para respeitar o limite máximo de 60 caracteres da API de Budgets do GCP:
        BNAME="Geo - Cap ${SVC_NAME} - ${PID}"
        if [ ${#BNAME} -gt 60 ]; then
            BNAME="${BNAME:0:60}"
        fi

        # Verificação inteligente e universal:
        # Detecta se já existe QUALQUER orçamento/spend cap para este projeto e este serviço,
        # seja pelo nome, pelo Project ID, pelo Project Number ou pelo sufixo do projeto no displayName
        EXISTING_BUDGET_NAME=""
        if command -v jq &>/dev/null; then
            EXISTING_BUDGET_NAME=$(echo "$BUDGETS_JSON" | jq -r --arg pid "$PID" --arg pnum "$PNUM" --arg svc "$SVC_ID" --arg bname "$BNAME" '
                .[]? | select(
                    (.displayName == $bname) or
                    (
                        (.budgetFilter.services[]? == $svc) and
                        (
                            (.budgetFilter.projects[]? == ("projects/" + $pid)) or
                            ($pnum != "" and .budgetFilter.projects[]? == ("projects/" + $pnum)) or
                            (.displayName | test($pid))
                        )
                    )
                ) | .displayName
            ' 2>/dev/null | head -n 1)
        fi

        # Fallback se jq não estiver instalado ou não encontrou via jq:
        if [ -z "$EXISTING_BUDGET_NAME" ]; then
            if echo "$BUDGETS_JSON" | grep -q "\"$BNAME\"" || \
               (echo "$BUDGETS_JSON" | grep -q "$PID" && echo "$BUDGETS_JSON" | grep -q "$SVC_ID"); then
                EXISTING_BUDGET_NAME="$BNAME"
            fi
        fi

        if [ -n "$EXISTING_BUDGET_NAME" ]; then
            echo -e "ℹ️  [JA EXISTE SPEND CAP] ${SVC_NAME} - ${PID} (Orçamento: \"${EXISTING_BUDGET_NAME}\")"
            continue
        fi

        PAYLOAD=$(cat <<EOF
{
  "displayName": "$BNAME",
  "budgetFilter": {
    "projects": ["projects/$TARGET_PROJECT"],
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
        elif echo "$BODY" | grep -q "Overlap detected"; then
            OVERLAP_NAME=$(echo "$BODY" | grep -o "cost view '[^']*'" | cut -d"'" -f2 || true)
            echo -e "ℹ️  [JA EXISTE SPEND CAP] ${SVC_NAME} - ${PID} (Orçamento: \"${OVERLAP_NAME:-Existente}\")"
        else
            echo -e "${RED}❌ [$CODE] ${BNAME}${NC}"
            echo -e "   Motivo: ${BODY}"
        fi
    done
done

echo -e "\n${GREEN}Processo concluído com sucesso!${NC}"
