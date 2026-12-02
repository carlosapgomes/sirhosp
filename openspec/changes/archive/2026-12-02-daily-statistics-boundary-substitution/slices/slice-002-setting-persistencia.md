# S2 — Setting, persistência e materialização

## Identity e objetivo

- ID: `DSBS-S2`; change: `daily-statistics-boundary-substitution`.
- Tasks: [grupo 2](../tasks.md#2-slice-setting-persistência-e-materialização-dsbss2).
- Estado: proposto; executar somente após S1 aceito.
- Objetivo: o cap chega configurável e fail-closed ao runtime; o detalhe da
  substituição persiste em campo novo aditivo; os dois caminhos de
  materialização publicam dias substituídos dentro do cap.

## Read first

- `AGENTS.md` na raiz.
- [Design D1, D2 e D5](../design.md).
- [Delta de spec](../specs/daily-statistics-reporting/spec.md) — requirement
  MODIFIED "Relatórios diários são materializados e versionados" e ADDED
  "Fronteira substituída é degradação persistida e visível" e "Substituição
  não reabre histórico automaticamente".
- `config/settings.py` (`STATISTICS_ACTIVATION_DATE`,
  `STATISTICS_FINALIZATION_LOOKBACK_DAYS` como padrão de setting + validação).
- `apps/statistics_reports/models.py` (`quality_warnings_json` como
  `list[str]`), `materialization.py` (`_quality_codes`, `_token`,
  `source_fingerprint`) e
  `apps/statistics_reports/management/commands/materialize_daily_statistics.py`.
- `compose.hospital.yml` (`x-app-environment`) e
  `deploy/systemd/sirhosp-daily-statistics.service` (`-e` explícito e `Environment=...=6` antes do `EnvironmentFile`).

## Requirements e evidência planejada

| ID  | Entrega observável                                                                                                                                     | Evidência planejada                                                                        |
| --- | ------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------ |
| R1  | Setting `STATISTICS_BOUNDARY_SUBSTITUTION_MAX_HOURS` (**inteiro** 0–11, default 6; `0` desliga; inválido/negativo/não inteiro/≥ 12 recusa fail-closed) | Unitários de validação; erro explícito, sem default silencioso                             |
| R2  | Campo aditivo `boundary_substitutions_json` (fronteira, run, gap com 1 casa)                                                                           | Migration aditiva; re-materialização sem perda; codes continuam strings na lista existente |
| R3  | `--date` e `--finalize` materializam substituídos dentro do cap; além do cap mantém recusa estruturada                                                 | Testes de comando nos dois modos                                                           |
| R4  | Sem backfill: dia recusado antes da mudança só fecha em re-execução explícita                                                                          | Teste de ausência de varredura retroativa                                                  |
| R5  | Propagação do setting em Compose, systemd e `.env.example`                                                                                             | Teste de wiring (padrão do `test_upstream_api_deployment.py`)                              |

## Expected blast radius

`config/settings.py`, `apps/statistics_reports/models.py`, migration nova
em `apps/statistics_reports/migrations/`, `materialization.py`,
`materialize_daily_statistics.py`, `compose.hospital.yml`,
`deploy/systemd/sirhosp-daily-statistics.service`, `.env.example` e testes
desses caminhos. Página e export não mudam neste slice.

## Condições de bloqueio

- Qualquer necessidade de migration destrutiva ou alteração do
  `source_fingerprint` existente → parar e escalar.
