# Google Cloud Spend Caps Automator (Gemini API & Vertex AI)

Script de automação para criação em massa de **Spend Caps** (limites rígidos de gastos com interrupção de serviço) para os serviços **Gemini API** e **Vertex AI** em projetos Google Cloud.

---

## 🛡️ Contexto de Segurança e Vetor de Ameaça

Com a popularização de modelos avançados de IA Generativa (como a família **Gemini**), agentes maliciosos têm voltado seus esforços para sequestro de recursos de IA (*AI Token Hijacking* / *Denial of Wallet*):

### O Cenário Real de Ataque
1. **Ponto de Entrada:** Uma aplicação ou web server exposto na internet sofre invasão por exploração de vulnerabilidade comum (RCE, SSRF, injeção).
2. **Movimentação Lateral:** Uma vez dentro da VM (ex: Compute Engine), o invasor descobre a **Default Compute Service Account** vinculada à máquina — que frequentemente possui permissão excessiva (`roles/editor`).
3. **Escalação e Persistência:** A partir dessa Service Account (ou de chaves JSON sem prazo de expiração), o atacante gera novas **Google Cloud API Keys** com acesso total aos serviços do projeto.
4. **Consumo Desenfreado:** Em poucas horas, scripts automatizados realizam chamadas massivas contra modelos como **Gemini** e **Vertex AI**.
5. **Impacto:** O consumo atinge **centenas de milhares ou milhões de reais** em pouquíssimo tempo.

### Outro Vetor Comum: Chaves de API Vazadas
Desenvolvedores acidentalmente publicam chaves de API do Google Cloud em repositórios públicos (GitHub, GitLab) ou pastas compartilhadas. Bots vasculham a internet continuamente em busca dessas credenciais para consumir IA generativa de graça à custa da vítima.

### Estratégia de Defesa em Camadas (Defense-in-Depth)

Para blindar os ambientes de clientes, recomendamos uma abordagem em **duas frentes complementares**:

1. **Auditoria de Postura e Higiene de Segurança:**
   Utilize o scanner [**gcp-security-scan**](https://github.com/leovmoraes/gcp-security-scan) para varrer proativamente os projetos, identificando Service Accounts default com permissão de Editor, chaves JSON antigas/sem expiração, APIs liberadas sem restrição e portas públicas expostas.
2. **Contenção Financeira e Circuit Breaker (Este Repositório):**
   Mesmo que ocorra uma invasão ou vazamento de chave, a aplicação em massa de **Spend Caps** funciona como um disjuntor (*circuit breaker*): ao atingir o teto predefinido (ex: R$ 500/mês), a API é sumariamente pausada pelo próprio Google Cloud, estancando o prejuízo financeiro antes que se torne catastrófico.

---

## 🎯 Objetivo

Garantir que todos os projetos vinculados a uma Conta de Faturamento possuam limites máximos de consumo (*hard caps*) nos serviços de IA. Ao atingir o teto mensal configurado, o Google Cloud impõe o Spend Cap e **pausa preventivamente as chamadas das APIs**, emitindo alertas e rejeitando novas inferências até o próximo ciclo ou revisão manual.

---

## 📋 Pré-requisitos e Preparação do Ambiente

Para executar o script com sucesso, certifique-se de atender aos pré-requisitos abaixo:

### 1. Ferramentas Necessárias
- [Google Cloud CLI (`gcloud`)](https://cloud.google.com/sdk/docs/install) instalado e autenticado.
- Utilitários padrão: `bash` e `curl`.
> **💡 Recomendação (Cloud Shell):** Se executar direto pelo **Google Cloud Shell**, todas as ferramentas (`gcloud`, `bash`, `curl`) e a autenticação do seu usuário já vêm instaladas e prontas por padrão!

### 2. Papéis e Permissões IAM
O usuário autenticado precisa ter:
- **Na Conta de Faturamento (Billing Account):**
  - `roles/billing.costsManager` (Billing Account Costs Manager) **OU**
  - `roles/billing.admin` (Billing Account Administrator)
- **Nos Projetos Alvo (para consultar número do projeto):**
  - `roles/viewer` (Viewer / Visualizador) ou superior em cada projeto que receberá a trava.

### 3. Projeto Ativo e Quota Project (Muito Importante!)
As chamadas de API do Cloud Billing Budgets exigem um projeto ativo configurado na sessão do `gcloud` para roteamento de cotas de chamada de API (*Quota Project*).

1. **Definir um projeto ativo no gcloud:**
   ```bash
   gcloud config set project SEU_PROJETO_ID
   ```
   *(Caso não esteja definido, o script tentará automaticamente usar o primeiro projeto elegível vinculado à conta de faturamento selecionada).*

2. **Habilitar a API de Orçamentos (Billing Budgets API):**
   A API `billingbudgets.googleapis.com` deve estar ativada no projeto de cota utilizado:
   ```bash
   gcloud services enable billingbudgets.googleapis.com --project=SEU_PROJETO_ID
   ```
   *(O script também tenta habilitar esta API automaticamente durante a inicialização, desde que o usuário possua permissão de `Service Usage Admin` ou `Owner/Editor` no projeto de quota).*

---

## 🚀 Como Executar

### Opção A: Execução Direta via Cloud Shell (Sem Clonar)
Você pode rodar diretamente com uma linha:
```bash
curl -sO https://raw.githubusercontent.com/geoambiente-gisti/spend-caps-setup/main/spend-caps-setup.sh && chmod +x spend-caps-setup.sh
./spend-caps-setup.sh
```

### Opção B: Clonando o Repositório
```bash
git clone https://github.com/geoambiente-gisti/spend-caps-setup.git
cd spend-caps-setup
chmod +x spend-caps-setup.sh
./spend-caps-setup.sh
```

### 2. Modo Interativo (Recomendado para Clientes e Resellers)
Basta executar o script sem argumentos. O assistente irá guiar o processo:
```bash
./spend-caps-setup.sh
```

O assistente irá:
1. **Identificar sua conta**: Mostra com qual e-mail do GCP você está autenticado.
2. **Localizar a Billing Account**: Se você tiver acesso a centenas de contas (ex: revendedor/partner), permite digitar parte do nome do cliente ou colar diretamente o ID da Billing (ex: `01XXXX-XXXXXX-XXXXXX`).
3. **Listar os projetos**: Exibe a lista numerada de todos os projetos ativos vinculados àquela conta de faturamento.
4. **Configurar moeda e valor**: Define moeda (padrão: `BRL`) e teto mensal (padrão: `1` = R$ 1,00).
5. **Permitir ignorar projetos**: Permite colar projetos (ex: projetos críticos de produção) para que fiquem fora da trava.
6. **Resumo e Confirmação**: Exibe quantos projetos receberão o Spend Cap e solicita confirmação explícita antes de aplicar.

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
  - `Vertex AI`: `services/C7E2-9256-1C43`
- **Tratamento de Créditos:** `EXCLUDE_ALL_CREDITS` (garante que o limite avalia o consumo real).
- **Estado Inicial:** `CONFIGURED` (ativo imediatamente após a criação).

---

## ❓ Perguntas Frequentes (FAQ)

### Como remover ou aumentar o limite de um projeto depois?
Acesse o **Google Cloud Console** > **Faturamento (Billing)** > **Orçamentos e alertas (Budgets & alerts)**. Localize o orçamento nomeado como `Geo-Automation - Spend Cap [Serviço] - [Projeto]` e edite o valor ou exclua a trava.

### O script sobrescreve orçamentos existentes?
Não. Ele verifica se já existe um orçamento com o nome `Geo-Automation - Spend Cap [Serviço] - [Projeto]` (ou o legado `Spend Cap [Serviço] - [Projeto]`). Se já existir, ele pula para o próximo sem alterar o atual nem duplicar.
