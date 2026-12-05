# Google Cloud Spend Caps Automator (Gemini API & Vertex AI)

Script de automação para criação em massa de **Spend Caps** (limites rígidos de gastos com interrupção de serviço) para os serviços **Gemini API** e **Vertex AI** em projetos Google Cloud.

---

## 🎯 Objetivo

Evitar custos inesperados em ambientes de desenvolvimento, homologação ou laboratório. Ao atingir o teto orçamentário configurado (ex: R$ 1,00/mês), o Google Cloud impõe o Spend Cap e **pausa preventivamente o consumo da API** até o próximo ciclo de faturamento.

---

## 📋 Pré-requisitos

O usuário/operador que executar o script precisa de:

1. **Permissões no Google Cloud:**
   - **Billing Account Costs Manager** (`roles/billing.costsManager`) ou **Billing Account Administrator** (`roles/billing.admin`) na Conta de Faturamento.
   - Acesso de visualização (`roles/viewer` ou superior) nos projetos aos quais o Spend Cap será aplicado.
2. **Ferramentas:**
   - [Google Cloud CLI (`gcloud`)](https://cloud.google.com/sdk/docs/install) instalado e autenticado.
   - `curl` e `bash`.
   - *(Dica: Se executar direto pelo **Google Cloud Shell**, todas as ferramentas e autenticação já vêm prontas!)*

---

## 🚀 Como Executar

### 1. Clonar ou Baixar o Script
No terminal ou Cloud Shell:
```bash
chmod +x spend-caps-setup.sh
```

### 2. Modo Interativo (Recomendado para Clientes)
Basta executar o script sem argumentos. Um assistente amigável irá guiar o processo:
```bash
./spend-caps-setup.sh
```

O assistente irá:
1. Listar e permitir escolher a Conta de Faturamento.
2. Identificar automaticamente o projeto para cota da API.
3. Solicitar a moeda desejada (Padrão: `BRL`).
4. Solicitar o valor limite mensal em unidades inteiras (Padrão: `1` = R$ 1,00).
5. Permitir listar projetos que **não** devem receber a trava (ex: projetos de produção).
6. Pedir confirmação antes de aplicar.

---

### 3. Modo Automatizado / Linha de Comando (Flags)

Também é possível passar os parâmetros diretamente:

```bash
# Exemplo 1: Limite de R$ 1,00 para uma Billing Account específica
./spend-caps-setup.sh -b 010376-645C95-AD0D8A -l 1 -c BRL

# Exemplo 2: Limite de R$ 50,00 ignorando projetos de produção
./spend-caps-setup.sh -b 010376-645C95-AD0D8A -l 50 -c BRL -i "projeto-prod-1 projeto-prod-2"
```

#### Parâmetros disponíveis:
| Flag | Descrição | Exemplo |
| :--- | :--- | :--- |
| `-b, --billing-id` | ID da Cloud Billing Account | `01XXXX-XXXXXX-XXXXXX` |
| `-l, --limit` | Teto mensal em moeda inteira | `1` (para R$ 1,00) ou `50` |
| `-c, --currency` | Código da Moeda ISO 4217 | `BRL`, `USD` |
| `-i, --ignore` | Lista de IDs de projetos a ignorar | `"proj-a proj-b"` |
| `-q, --quota-project` | Projeto para cobrança da API de Budgets | `meu-projeto-admin` |
| `-h, --help` | Exibe o menu de ajuda | |

---

## ⚙️ Regras Técnicas do Spend Cap (API v1)

O script utiliza a API oficial `billingbudgets.googleapis.com/v1` em conformidade estrita com o schema `GoogleCloudBillingBudgetsV1SpendCap`:

- **Gatilhos de Notificação Obrigatórios:** 50%, 80% e 100% do consumo atual (`CURRENT_SPEND`).
- **Destinatários:** Notificações direcionadas aos administradores e proprietários do projeto (`enableProjectLevelRecipients: true`).
- **Serviços Cobertos:**
  - `Gemini API`: `services/AEFD-7695-64FA`
  - `Vertex AI`: `services/C7E2-9256-1043`
- **Tratamento de Créditos:** `EXCLUDE_ALL_CREDITS` (garante que o limite avalia o consumo real).
- **Estado Inicial:** `CONFIGURED` (ativo imediatamente após a criação).

---

## ❓ Perguntas Frequentes (FAQ)

### Como remover ou aumentar o limite de um projeto depois?
Acesse o **Google Cloud Console** > **Faturamento (Billing)** > **Orçamentos e alertas (Budgets & alerts)**. Localize o orçamento nomeado como `Spend Cap [Serviço] - [Projeto]` e edite o valor ou exclua a trava.

### O script sobrescreve orçamentos existentes?
Não. Ele verifica se já existe um orçamento com o nome `Spend Cap [Serviço] - [Projeto]`. Se já existir, ele pula para o próximo sem alterar o atual.
