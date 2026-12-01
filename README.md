<div align="center">

# Chatly

**Atendimento de WhatsApp com agentes de IA, CRM integrado e automações, em produção.**

[![Produção](https://img.shields.io/badge/produção-app.chatly.ia.br-22c55e)](https://app.chatly.ia.br)
![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![Django](https://img.shields.io/badge/Django-6-092E20?logo=django&logoColor=white)
![Nuxt](https://img.shields.io/badge/Nuxt-4-00DC82?logo=nuxt.js&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-pgvector-4169E1?logo=postgresql&logoColor=white)
![Celery](https://img.shields.io/badge/Celery-Redis-37814A?logo=celery&logoColor=white)
![Testes](https://img.shields.io/badge/testes-888-brightgreen)

</div>

O Chatly é uma plataforma SaaS multiempresa em que equipes comerciais atendem leads de WhatsApp com um **agente de IA configurável**. O agente conversa, qualifica, consulta a base de conhecimento, usa ferramentas (CRM, arquivos, APIs externas) e passa a conversa para um humano na hora certa. Tudo o que acontece aparece em tempo real no painel da equipe e no Pipedrive.

Está em produção desde julho de 2026, atendendo empresas reais em [app.chatly.ia.br](https://app.chatly.ia.br) e em uma instância dedicada de cliente, com deploy automático para os dois servidores.

---

## Em números

| | |
|---|---|
| **888** testes automatizados no backend, rodando no CI contra Postgres, Redis e MinIO reais | **~31 mil** linhas de código (18k Python, 13k Vue/TypeScript) |
| **140+** endpoints REST, documentados em OpenAPI | **30** modelos de domínio em **7** apps Django |
| **12** tasks assíncronas no Celery | **2** provedores de LLM (Anthropic e OpenAI) por agente |

## O que a plataforma faz

**Agentes de IA**
- Prompt, modelo, credencial e horário de atendimento (várias faixas por dia) configuráveis por agente.
- **RAG** com `pgvector`: documentos da empresa viram embeddings e entram no contexto de cada resposta.
- **Memória por contato**, atualizada a cada conversa, mais campos personalizados preenchidos pela própria IA.
- Entende **áudio** (transcrição), **imagem** e **figurinha**.
- **Ferramentas nativas**: transferir para atendente, agendar retomada, salvar dado, etiquetar, enviar arquivo, criar negócio e anotar no CRM. Também aceita **ferramentas HTTP personalizadas**, criadas pela empresa no painel, com confirmação do cliente antes de executar quando a ação exige.
- **Playground** no painel: testa o agente com contato fictício e ferramentas simuladas, sem enviar nada.
- Respostas divididas em várias mensagens curtas, com pausa entre elas, como uma pessoa no WhatsApp.

**Canais de WhatsApp**
- **Oficial** (Cloud API da Meta): IA, templates (editor in-app com mídia), campanhas agendadas, janela de 24h e status de entrega.
- **Pessoal** (gateway não oficial OpenWA): o número do próprio atendente, 1:1 e manual, numa bolha de chat flutuante. Fica isolado por decisão de projeto: sem IA e sem disparo em massa.

**CRM (Pipedrive), nos dois sentidos**
- Negócio novo no Pipedrive abre a conversa no WhatsApp sozinho, com template por valor de campo, filtros e sequência de até 10 follow-ups.
- A IA cria o negócio e mantém **uma única anotação fixada** no card, que se atualiza a cada conversa.
- Webhooks de entrada sincronizam contatos, com deduplicação sob concorrência e quebra de loop de eco.
- Tela de auditoria da integração, com reprocessamento.

**Automações e campanhas**
- Editor visual de fluxos (Vue Flow): condições, coleta de dados, esperas, etiquetas, requisições HTTP e ações no Pipedrive.
- Campanhas com importação de CSV (mapeamento de colunas, normalização Unicode), público por grupos de etiquetas, rascunho, agendamento e custo estimado.

**Produto SaaS**
- Multiempresa com convites e papéis, planos, período de teste e bloqueio por pagamento (HTTP 402).
- Painel em tempo real via **Server-Sent Events**.

## Arquitetura

```mermaid
flowchart LR
    Meta[WhatsApp Cloud API] -- webhook --> API
    OpenWA[Gateway OpenWA] -- webhook HMAC --> API
    Pipedrive -- webhook --> API
    SPA[Painel Nuxt 4] -- REST + JWT --> API
    API -- SSE --> SPA

    subgraph Servidor
        Caddy[Caddy TLS] --> API[Django + Ninja]
        API --> PG[(Postgres + pgvector)]
        API --> Redis[(Redis)]
        Redis --> Worker[Celery worker]
        Worker --> PG
        API --> MinIO[(MinIO privado)]
    end

    Worker --> LLM[Anthropic / OpenAI via Agno]
    Worker --> Meta
    Worker --> Pipedrive
    API & Worker -. erros, traces .-> Sentry
```

O backend segue camadas bem definidas, e todo código novo respeita a mesma divisão:

| Camada | Responsabilidade |
|---|---|
| `api/endpoints/` | Só HTTP: valida o payload, resolve a empresa do usuário e delega |
| `apps/<domínio>/services.py` | Regra de negócio, em funções puras de módulo |
| `apps/<domínio>/tasks.py` | Trabalho assíncrono (IA, envios, follow-ups, campanhas) |
| `whatsapp.py`, `pipedrive.py`, `gateway.py` | **Únicos** pontos que falam HTTP com terceiros |
| `core/exceptions.py` | Erros de domínio (`NotFound`, `Conflict`, `GatewayError`...) traduzidos para status HTTP em um único handler |

## Problemas reais que este código resolve

Os trechos mais interessantes do projeto vieram de incidentes em produção e de detalhes de APIs externas:

- **Idempotência com um gateway que decide o ID.** O OpenWA só devolve o ID da mensagem na resposta do envio, e o webhook de eco pode chegar antes. Envio e webhook convergem com `update_or_create` / `get_or_create` pelo ID externo, então nenhuma mensagem duplica nem se perde.
- **Envio parcial sem repetição.** Uma resposta dividida em várias mensagens pode falhar no meio. O retry do Celery recebe só as partes que faltam e nunca reenvia o que o cliente já recebeu.
- **Erro do LLM que parecia resposta.** O framework de agentes devolvia o erro do provedor (ex.: 529 da Anthropic) como texto comum, e ele chegou a ser enviado a um cliente. Agora o status da execução é verificado: erro vira retry e, esgotadas as tentativas, silêncio.
- **Criptografia que quebrou um filtro.** Campos sensíveis são cifrados com Fernet, que usa IV aleatório, então `filter()` por eles nunca casa. Isso já derrubou o pipeline de webhooks uma vez e hoje é uma regra documentada do projeto.
- **Concorrência em webhooks de CRM.** Webhooks simultâneos do Pipedrive criavam contatos duplicados. Hoje a deduplicação aguenta concorrência e as mudanças feitas pelo próprio Chatly são marcadas para não voltarem como eco.
- **Proteção de custo da IA.** Limite de respostas por hora por contato e uma ferramenta que encerra o atendimento automático diante de abuso, para ninguém queimar tokens provocando o bot.
- **Áudio do navegador.** A nota de voz gravada no Chrome chegava muda no WhatsApp. O áudio passou a ser convertido no backend com ffmpeg (`first_pts=0`) antes do envio.

## Segurança e privacidade

- **Multi-tenant por padrão:** todo recurso é resolvido pelo escopo da empresa do usuário autenticado.
- **Segredos cifrados em repouso** (chaves de API de LLM e CRM) com `EncryptedTextField`.
- **Webhooks autenticados:** HMAC-SHA256 sobre o corpo cru, conferido antes do parse.
- **Mídia privada:** MinIO sem acesso público, servido só por URL assinada com validade.
- **Observabilidade sem vazar conversas:** o Sentry recebe erros, traces e métricas dos agentes de IA (modelo, tokens, latência, ferramentas chamadas), com corpo de requisição, variáveis locais, SQL e conteúdo de prompt e resposta **desligados**. Os contatos aparecem só como `contact-<id>`.

## DevOps

- **CI no GitHub Actions:** a suíte do backend roda contra Postgres + pgvector, Redis, MinIO e ffmpeg reais, e o frontend é gerado (`nuxt generate`) em todo push.
- **Deploy contínuo em matriz:** com o CI verde na `main`, o mesmo commit vai por SSH para todos os servidores, com imagem marcada pelo SHA. Rollback em um comando.
- **Docker Compose** para dev e produção. Caddy com TLS automático, healthcheck na API e worker que só sobe com a API saudável.
- **Backup diário** do Postgres com retenção, e procedimento de restauração documentado.
- **Release tracking:** cada erro no Sentry mostra o deploy que o introduziu.

## Stack

| | |
|---|---|
| **Backend** | Python 3.13, Django 6, django-ninja-extra, JWT, Celery, `uv` |
| **IA** | Agno, Anthropic Claude, OpenAI, pgvector (RAG), Groq (transcrição) |
| **Frontend** | Nuxt 4 (SPA), Vue 3, Nuxt UI 4, Tailwind, Vue Flow |
| **Dados** | PostgreSQL 17 + pgvector, Redis, MinIO (S3) |
| **Integrações** | WhatsApp Cloud API (Meta), OpenWA, Pipedrive |
| **Infra** | Docker Compose, Caddy, GitHub Actions, Sentry |

## Rodando localmente

Pré-requisitos: Docker e Docker Compose.

```bash
# crie backend/.env com as variáveis obrigatórias (ver CLAUDE.md, seção Configuração)
docker compose up -d                   # db, redis, minio, openwa, api e worker
cd frontend && npm install && npm run dev
```

- API e documentação interativa: http://localhost:8000/api/docs
- Console do MinIO: http://localhost:9001
- Testes: `docker compose exec api python manage.py test`

As variáveis obrigatórias estão descritas em [`CLAUDE.md`](CLAUDE.md#configuração). Sem uma delas, a API não sobe.

## Estrutura

```
backend/
  core/          settings, celery, exceções de domínio, campo cifrado, storage privado
  api/           instância NinjaExtraAPI e routers por recurso
  apps/
    accounts/    usuário por email, convites
    companies/   empresas, membros, planos e trial
    agents/      agentes, credenciais, documentos (RAG), ferramentas, arquivos
    chats/       WhatsApp oficial: contatos, mensagens, campanhas, templates, SSE
    personal/    WhatsApp pessoal via OpenWA
    crm/         integração Pipedrive
    automations/ motor de fluxos
    ai.py        wrapper do Agno: geração, memória, resumo, transcrição, tracing
frontend/app/
  pages/         conversas, contatos, agentes, automações, campanhas, templates...
  components/    editor de fluxos, painel do Pipedrive, widget de chat...
  composables/   useApi, useCompany, useChatEvents (SSE), usePersonalChat
deploy/          Caddy e backup
```

---

<div align="center">

Feito por **Matheus Hack**

</div>
