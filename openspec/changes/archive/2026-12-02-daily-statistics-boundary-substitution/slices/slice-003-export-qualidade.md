# S3 — Export com cabeçalho de qualidade

## Identity e objetivo

- ID: `DSBS-S3`; change: `daily-statistics-boundary-substitution`.
- Tasks: [grupo 3](../tasks.md#3-slice-export-com-cabeçalho-de-qualidade-dsbss3).
- Estado: proposto; executar somente após S2 aceito.
- Objetivo: cada planilha do export identifica os quality codes da revisão (e
  os gaps de substituição), com marcador explícito quando não há degradação.

## Read first

- `AGENTS.md` na raiz.
- [Design D5 e D6](../design.md).
- [Delta de spec](../specs/daily-statistics-reporting/spec.md) — ADDED
  "Export do relatório diário expõe os códigos de qualidade".
- `apps/statistics_reports/export.py` (ZIP com um XLSX por setor; cabeçalho
  fixo nas linhas 1–2) e `models.py` (`StatisticsExportLog.row_count`).
- `tests/unit/test_statistics_reports_export*` existentes.

## Requirements e evidência planejada

| ID  | Entrega observável                                                      | Evidência planejada                |
| --- | ----------------------------------------------------------------------- | ---------------------------------- |
| R1  | Cabeçalho de qualidade em cada XLSX do ZIP: codes + gap de substituição | Unitários abrindo planilhas do ZIP |
| R2  | Dia sem codes exibe marcador explícito                                  | Unitário                           |
| R3  | `row_count` inalterado pelo cabeçalho                                   | Unitário comparando log de export  |

## Expected blast radius

`apps/statistics_reports/export.py` e seus testes. Nenhuma outra camada.

## Condições de bloqueio

- Descoberta de consumidor do export que exija formato binário estável por
  setor sem espaço para o cabeçalho → parar e escalar.
