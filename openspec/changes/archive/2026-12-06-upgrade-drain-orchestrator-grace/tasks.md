# Tasks

## 1. UDG-S1 — Prazo de parada nos assets Compose, unit systemd e guia do orquestrador

Contrato de slice: [slice-001-orchestrator-grace-assets.md](slices/slice-001-orchestrator-grace-assets.md)

- [x] 1.1 TDD (RED): adicionar asserções de contrato em
      `tests/unit/test_release_hospital_deploy.py` (`stop_grace_period >= 30m`
      em `compose.hospital.yml`), `tests/unit/test_prod_orchestrator_runtime_io.py`
      (`stop_grace_period >= 30m` em `compose.prod.yml` e
      `TimeoutStopSec >= 1860` em
      `deploy/systemd/sirhosp-census-orchestrator.service`) e
      `tests/unit/test_deploy_orchestrator_dedicated_guidance.py` (documentação
      do prazo e motivo na seção 5 de `deploy/README.md`); registrar RED com
      `uv run --no-sync pytest -q tests/unit/test_release_hospital_deploy.py tests/unit/test_prod_orchestrator_runtime_io.py tests/unit/test_deploy_orchestrator_dedicated_guidance.py`.
- [x] 1.2 (GREEN): declarar `stop_grace_period: 30m` no serviço
      `census_orchestrator` de `compose.hospital.yml` e `compose.prod.yml`,
      atualizar `TimeoutStopSec=1860` em
      `deploy/systemd/sirhosp-census-orchestrator.service` e documentar o
      prazo/motivo na seção 5 de `deploy/README.md`; confirmar GREEN nos testes
      focados, `./scripts/markdown-lint.sh` sem erros e validar ambos os
      Composes com variáveis sintéticas via `docker compose -f
    compose.hospital.yml config` e `docker compose -f compose.yml -f
    compose.prod.yml --profile orchestrator config`.

## 2. UDG-S2 — Responsividade do `run_loop` a sinais (sleep interrompível + fronteiras)

Contrato de slice: [slice-002-orchestrator-stop-responsiveness.md](slices/slice-002-orchestrator-stop-responsiveness.md)

- [x] 2.1 TDD (RED): adicionar em `tests/unit/test_adaptive_census_orchestrator.py`
      testes comportamentais cobrindo `stop_requested` após D-1 recovery, após
      intraday hourly recovery, antes de entrar em `failure_backoff` e sleep
      interrompível imediato via `threading.Event` em `Command._handle_loop`;
      registrar RED com `uv run --no-sync pytest -q tests/unit/test_adaptive_census_orchestrator.py tests/unit/test_orchestrator_intraday_hourly.py tests/unit/test_orchestrator_quiet_window_d1.py tests/unit/test_orchestrator_daily_statistics.py`.
- [x] 2.2 (GREEN): implementar `_stop_event` (`threading.Event`) e `sleep_fn`
      interrompível em `apps/census/management/commands/run_adaptive_census_cycles.py`
      e `stop_requested` entre etapas e antes dos sleeps em
      `apps/census/orchestration.py::run_loop` (sem quebrar testes existentes
      baseados em `should_stop` / `mock_sleep`); confirmar GREEN na suíte focada.

## 3. UDG-S3 — Disciplina de upgrade em `deploy/README.md` e fechamento

Contrato de slice: [slice-003-upgrade-discipline-runbook.md](slices/slice-003-upgrade-discipline-runbook.md)

- [x] 3.1 TDD (RED): criar `tests/unit/test_deploy_upgrade_discipline_guidance.py`
      recortando estritamente a subseção `### Disciplina de upgrade:` de
      `deploy/README.md` (via helper `_section()`) e exigindo `stop -t 1800`
      em `census_orchestrator`, drenagem `0 0`, fallback
      `recover_stale_ingestion_runs --dry-run` / `--apply` com menção explícita
      ao limite padrão de 120 min para `census_extraction`, parada para decisão
      humana em candidatos inesperados, registro no evidence pack e referência à
      lição da `rc.52` (`3765376`); registrar RED com
      `uv run --no-sync pytest -q tests/unit/test_deploy_upgrade_discipline_guidance.py`.
- [x] 3.2 (GREEN): atualizar a subseção `### Disciplina de upgrade:` em
      `deploy/README.md` (design D3/D4), conferir o registro em
      `docs/releases/2026-12-05_v0.1.0-rc.52.md`, confirmar GREEN no teste e
      `./scripts/markdown-lint.sh` sem erros.
- [x] 3.3 Executar no estado final `./scripts/markdown-lint.sh` e
      `./scripts/test-in-container.sh quality-gate` (`check`, `unit`, `lint`,
      `typecheck`) e registrar o novo `sha256` de `compose.hospital.yml` no
      relatório de encerramento para uso no runbook da próxima release.
