# PROJECT_CONTEXT.md

> **Snapshot vivo do estado atual do SIRHOSP.** Ao arquivar changes, edite este arquivo _no lugar_ apenas quando arquitetura, invariantes ou fluxos operacionais mudarem. O histórico detalhado de changes vive em `openspec/changes/archive/`, `openspec/specs/` e `docs/adr/`.

## 1. Propósito e fontes autoritativas

Contexto técnico e de domínio para retomada rápida e onboarding com contexto zero.

| Artefato                                        | Autoridade sobre                                                                  |
| ----------------------------------------------- | --------------------------------------------------------------------------------- |
| `AGENTS.md`                                     | Stack, quality gates containerizados, política de testes, workflow, PHI e commits |
| `openspec/specs/` (60+ specs)                   | Comportamento atualmente especificado do produto                                  |
| `openspec/changes/`                             | Contrato ativo durante implementação e `archive/` para histórico                  |
| `docs/adr/` (`ADR-0001` a `ADR-0013`)           | Decisões arquiteturais duradouras e rationale                                     |
| `docs/architecture.md`                          | Visão estrutural inicial e justificativa da fase 1                                |
| `deploy/README.md` e `deploy/systemd/`          | Topologia de operação, serviços e timers `systemd`                                |
| `docs/dev-verification.md` e `docs/operations/` | Runbooks de verificação dev e remediação operacional                              |

**Resolução de conflitos:** não use "o arquivo mais novo vence". Identifique qual artefato tem autoridade sobre aquela natureza de informação (`AGENTS.md` para execução, `openspec/specs/` para comportamento vigente, ADR ativa para arquitetura, change aprovada durante implementação). Se persistir ambiguidade, trate como decisão pendente (`NEEDS_HUMAN_DECISION`).

## 2. Sistema e escopo

**SIRHOSP — Sistema Interno de Relatórios Hospitalares:** extração automatizada de dados clínicos do sistema fonte hospitalar, persistência controlada em PostgreSQL e disponibilização de consultas, busca textual, indicadores operacionais e sumários clínicos para gestão, qualidade, jurídico, diretoria e gestão de prontuários.

- Foco da fase 1: pacientes internados, censo, movimentações/altas/óbitos, evoluções médicas, prescrições, pendências, estatísticas diárias, busca clínica (PostgreSQL FTS) e sumários progressivos de internação.
- Autenticação local (`admin` e `user`), sem presumir exposição irrestrita de dados clínicos a qualquer perfil: autorização, finalidade e rastreabilidade são exigidas por feature.
- O MVP `resumo-evolucoes-clinicas` é apenas referência de reaproveitamento técnico, não arquitetura normativa.

## 3. Mapa de módulos (`apps/`)

- `apps/core/` — utilitários transversais, configurações compartilhadas e base estrutural.
- `apps/accounts/` — autenticação local, perfis (`admin`/`user`) e autoatendimento de perfil.
- `apps/patients/` — espelho de pacientes e dados demográficos.
- `apps/admissions/` — modelo longitudinal de internações, resolução de duplicidade, movimentações, reconciliação de saídas e detecção de internações obsoletas (`ADR-0002`, `ADR-0009`).
- `apps/census/` — extração e processamento de snapshots do censo, catálogo temporal de capacidade/leitos, ocupação por setor e orquestração adaptativa (`ADR-0003` a `ADR-0007`, `ADR-0010`).
- `apps/bed_management/` — portal Gestão de Leitos (leitos disponíveis do último censo aceito, extração/reconciliação de solicitações de transferência interna com auditoria do grupo `Gestão de Leitos` e sugestões `RESERVA INTERNA` com compatibilidade de gênero do quarto).
- `apps/clinical_docs/` — ledger canônico de eventos/documentos clínicos, evoluções e prescrições (`ADR-0002`).
- `apps/deaths/` e `apps/discharges/` — rastreamento diário de óbitos, altas e indicadores pós-alta médica.
- `apps/pending_items/` — pendências de internados e portal operacional correspondente.
- `apps/search/` — busca textual clínica via PostgreSQL Full Text Search.
- `apps/summaries/` — sumários progressivos de internação assistidos por LLM com rastreabilidade de entrada, versão de prompt, resultado e custo de provedor.
- `apps/statistics_reports/` — projeção diária materializada/versionada de relatórios estatísticos e finalização coordenada pela drenagem adaptativa (`ADR-0011`, `ADR-0012`).
- `apps/ingestion/` — conectores Playwright/PyMuPDF, workers de ingestão persistentes, recuperação de runs estagnados, métricas de runs e caracterização de falhas de fullsync (`ADR-0008`, `docs/operations/persistent-worker-rollout.md`).
- `apps/upstream_api/` — camada de leitura/API upstream (`docs/upstream-api.md`).
- `apps/services_portal/` — portal web Django (SSR + HTMX + Bootstrap), navegação por serviços/setores, dashboards e fluxos de visualização.

## 4. Restrições arquiteturais duradouras

Salvo decisão explícita registrada em ADR/OpenSpec:

- **Monólito modular Django** na fase 1 (`ADR-0001`): sem Celery, sem Redis e sem microserviços.
- **PostgreSQL** como eixo de persistência clínica e coordenação operacional básica (tabelas de runs, advisory locks / `SKIP LOCKED`, FTS).
- **Separação rígida de camadas:** portal web ≠ domínio clínico ≠ conectores de ingestão ≠ processamento textual/LLM; modo laboratório isolado do caminho de produção.
- **Rastreabilidade de LLM:** entrada, versão de prompt/lógica, resultado, vínculo ao dado de origem e custo/estado permanecem auditáveis.
- **Privacidade clínica:** nunca usar ou versionar dados reais de pacientes em prompts, fixtures, testes, logs, screenshots, traces ou relatórios.

## 5. Fluxos operacionais e verificação

- **Censo adaptativo:** `run_adaptive_census_cycles --loop` dispara ciclos quando a fila de ingestão está drenada e coordena recuperação D-1 e finalização estatística (`ADR-0010`, `ADR-0012`).
- **Ingestão contínua:** `process_ingestion_runs --loop --sleep-seconds 5` consome runs enfileirados em sessão persistente.
- **Sumários:** `process_summary_runs --pipeline --loop`.
- **Verificação do portal dev (`docs/dev-verification.md`):** camada complementar sob demanda (`scripts/verify_portal.py doctor/open/status/close/run` + skill `verify-sirhosp`), fora do CI; exige janela dev autorizada, dataset fictício confirmado e workers parados.

## 6. ADRs de referência rápida

- `ADR-0001`: Monólito Django + PostgreSQL + jobs agendados (sem Celery/Redis).
- `ADR-0002` / `ADR-0009`: Modelagem canônica de eventos clínicos, identidade longitudinal e reconciliação de saídas.
- `ADR-0003` a `ADR-0007`: Catálogo temporal de capacidade, particionamento etário, realidade oficial vs legado e ocupação v4/v5.
- `ADR-0008`: Caracterização de falhas de fullsync.
- `ADR-0010` / `ADR-0012`: Recuperação D-1 e finalização estatística orquestradas pelo ciclo adaptativo.
- `ADR-0011`: Projeção diária materializada e versionada para relatórios estatísticos.
- `ADR-0013`: Pendências de reconciliação de abril e agosto de 2026 declaradas ruído do sistema fonte.
