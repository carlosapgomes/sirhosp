# AGENTS.md

## 1. Stack e versões

- **Backend:** Python 3.12 · `uv` · Django 5.x · PostgreSQL (persistência clínica e coordenação de jobs; **sem Celery/Redis na fase 1**).
- **Frontend:** Django Templates + HTMX + Bootstrap.
- **Ingestão e PDF:** Playwright + Python · PyMuPDF.
- **Execução programada:** `systemd services` e `timers` (`deploy/README.md`, `deploy/systemd/`).
- **Workflow:** OpenSpec + plugin `openspec-flow` (`openspec-slice-loop` / `openspec-change-loop`).

## 2. Comandos de validação (Quality Gate)

Caminho oficial (containerizado — `POSTGRES_HOST=db` só resolve na rede Docker Compose):

```bash
./scripts/test-in-container.sh check
./scripts/test-in-container.sh unit
./scripts/test-in-container.sh integration
./scripts/test-in-container.sh lint
./scripts/test-in-container.sh typecheck

# Fronteiras arquiteturais entre apps (import-linter)
uv run lint-imports

# Gate completo (check + unit + lint + typecheck — não inclui integration)
./scripts/test-in-container.sh quality-gate
```

- Quando a change afetar persistência, queries, management commands ou fronteiras entre componentes, execute `./scripts/test-in-container.sh integration` separadamente.
- Execução host-only (`uv run pytest -q tests/unit`) é **somente diagnóstico local**, nunca gate oficial.
- **Markdown obrigatório:** todo `.md` criado ou alterado deve passar sem erros por `./scripts/markdown-lint.sh` (`.markdownlint-cli2.yaml`). É proibido usar `markdownlint-disable`; corrija a causa raiz ou use `./scripts/markdown-format.sh --changed`.

## 3. Operação local e jobs

```bash
# Setup
uv sync
uv run playwright install chromium
cp .env.example .env
git config core.hooksPath .githooks

# Servidor local
uv run python manage.py migrate
uv run python manage.py runserver
```

Jobs operacionais principais (`deploy/README.md`):

- Orquestrador adaptativo de censo: `uv run python manage.py run_adaptive_census_cycles --loop`
- Worker contínuo de ingestão: `uv run python manage.py process_ingestion_runs --loop --sleep-seconds 5`
- Pipeline de sumários: `uv run python manage.py process_summary_runs --pipeline --loop`
- Comandos pontuais: `extract_census`, `process_census_snapshot`, `run_due_jobs`, `sync_current_inpatients`, `extract_medical_evolutions`, `extract_prescriptions`, `refresh_admission_summaries`.

## 4. Arquitetura e constraints

- **Monólito modular Django** na fase 1; não introduzir Celery, Redis ou microserviços sem ADR/OpenSpec.
- Manter separação entre **portal web**, **domínio clínico**, **conectores de ingestão** e **processamento textual/LLM**.
- Separar estritamente **modo laboratório** (scraping exploratório) do caminho operacional de produção; detalhes instáveis do sistema fonte não vazam para o domínio.
- Lógica de negócio em serviços/modelos de domínio — nunca em views, templates ou management commands.
- **Build the Lever / YAGNI:** quando um erro recorrente ou invariante arquitetural puder ser imposto mecanicamente (lint, tipo, constraint, teste, check), prefira enforcement estrutural à instrução textual — mas não crie tooling especulativo para problemas hipotéticos.

## 5. Política de testes e verification

- **TDD preferencial** (`RED -> GREEN -> REFACTOR`) sempre que houver test seam determinístico (regras de negócio, parsers, services, queries, persistência, bugs reproduzíveis). Teste comportamento e contratos, não detalhes privados.
- Quando um teste unitário RED for artificial, produza **failing-before evidence** reproduzível na superfície mais próxima (integração, CLI, Playwright ou verification) e justifique.
- **Verificação do portal implantado (`docs/dev-verification.md`):** camada complementar sob demanda (`scripts/verify_portal.py`, skill `verify-sirhosp`), nunca exigida pelo CI; exige janela dev autorizada, dataset fictício confirmado, workers parados e preflight `doctor`.
- **Conferência pós-deploy em produção:** apenas leitura, autorização e renderização — nunca criar dados de teste em produção.

## 6. Workflow OpenSpec e execução (`openspec-flow`)

- Fluxo padrão: `propose -> design -> slices verticais (openspec-vertical-change-writer) -> execução (openspec-change-loop ou openspec-slice-loop) -> revisão humana -> archive`.
- O protocolo determinístico de worker fresh, reviewer read-only, snapshots pré/pós-review, limite de 2 rodadas por slice e 1 reparo final pertence ao plugin `openspec-flow` — não duplique esse protocolo nos slices.
- **Um único controller por fase:** não ative `openspec-apply-change` nem `poteto-mode` completo como controller durante um loop aprovado (antes da aprovação de design, workflows investigativos como `poteto-mode`/`architect`/`why` são livres; durante execução, apenas disciplinas estreitas como TDD e _smallest correct change_).
- Ao surgir ambiguidade material ou decisão não prevista (produto, arquitetura, persistência, segurança, privacidade ou comportamento clínico), pare imediatamente com `NEEDS_HUMAN_DECISION`.
- Ao arquivar changes, atualize `PROJECT_CONTEXT.md` editando o snapshot no lugar apenas se arquitetura, invariantes ou fluxos ativos mudarem.

## 7. Segurança e dados clínicos (PHI/PII)

- Software destinado a ambiente hospitalar: use **exclusivamente dados sintéticos ou anonimizados** em desenvolvimento.
- Nunca versionar nem inserir dados reais de pacientes, PDFs reais, dumps ou credenciais em código, testes, fixtures, prompts, relatórios, logs, screenshots, vídeos, traces ou commits.
- Mudanças que afetem interpretação clínica, priorização, exposição de dados, integridade ou auditabilidade exigem especificação e aprovação explícitas no OpenSpec.

## 8. Git e publicação

- Workers e reviewers nunca atualizam `tasks.md`, criam commits, fazem push, merge ou archive.
- Commits atômicos por slice são feitos apenas pelo controller após `ACCEPTED`, quando autorizado.
- `git push`, `merge`, `deploy` e `openspec archive` exigem autorização explícita.

## 9. Anti-patterns proibidos

- Colocar lógica de negócio complexa em views, templates ou management commands.
- Misturar código exploratório/laboratório Playwright no caminho de produção.
- Persistir textos clínicos brutos fora da modelagem/versionamento definidos ou versionar arquivos de debug com dados sensíveis.
- Rodar dois controllers de implementação simultaneamente ou reabrir silenciosamente decisões aprovadas no OpenSpec.
- Usar `markdownlint-disable` em vez de corrigir o Markdown.
- Declarar slice concluído sem rodar os gates containerizados oficiais ou confundir "testes passaram" com verificação de runtime quando exigida.
