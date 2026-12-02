# S4 — Integração e superfície

## Identity e objetivo

- ID: `DSBS-S4`; change: `daily-statistics-boundary-substitution`.
- Tasks: [grupo 4](../tasks.md#4-slice-integração-e-superfície-dsbss4).
- Estado: proposto; executar somente após S1–S3 aceitos.
- Objetivo: provar na superfície real do produto o contrato completo — página
  com badge de substituição, data default inalterada e export autenticado com
  cabeçalho de qualidade.

## Read first

- `AGENTS.md` na raiz.
- [Design D6 e D7](../design.md).
- [Delta de spec](../specs/daily-statistics-reporting/spec.md).
- `apps/statistics_reports/templates/statistics_reports/daily_report.html`
  (badges de quality existentes) e `presentation.py`
  (`default_report_date`).
- Testes de integração existentes de `/statistics/` e do export.

## Requirements e evidência planejada

| ID  | Entrega observável                                                                   | Evidência planejada         |
| --- | ------------------------------------------------------------------------------------ | --------------------------- |
| R1  | Página `/statistics/` renderiza o badge do code de substituição para dia substituído | Integração HTTP autenticada |
| R2  | Data default segue a regra atual (ontem completo, inclusive substituído)             | Integração                  |
| R3  | Export autenticado contém o cabeçalho de qualidade em todas as planilhas do ZIP      | Integração baixando o ZIP   |

## Expected blast radius

Testes de integração; ajustes pontuais em `presentation.py` apenas se a
composição da projeção precisar expor o campo dedicado ao export. Sem mudança
de template (badges existentes renderizam strings).

## Condições de bloqueio

- Se a página exigir mudança de template além do que os badges existentes
  cobrem → avaliar com o operador antes (pode ser P2 fora do escopo).
