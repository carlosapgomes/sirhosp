# SG — Guarda fail-closed de monotonicidade da cadeia

## Identity e objetivo

- ID: `DSBS-SG`; change: `daily-statistics-boundary-substitution`.
- Tasks: [grupo 5](../tasks.md#5-guarda-fail-closed-de-monotonicidade-da-cadeia-dsbs-sg).
- Estado: proposto; executar somente após S1 aceito (a guarda protege a
  cadeia que S1 seleciona).
- Objetivo: execuções concorrentes de extração que produzam
  `previous.captured_at > photograph.captured_at` em pares consecutivos da
  cadeia recusam com erro explícito em vez de degradar silenciosamente o
  matching clínico (intervalo `(not_before, at]` vazio) ou explodir com
  `IntegrityError` opaco no `bulk_create` (constraint
  `ck_daily_statistics_event_detection_order`).

## Read first

- `AGENTS.md` na raiz.
- [Design D3](../design.md) — semântica dos instantes (captura × conclusão) e
  o registro do caso.
- `apps/statistics_reports/events.py` (`_census_chain`, `_build_event` ~1253,
  `_derive_exits`).
- `apps/statistics_reports/models.py` (constraint ~493).
- `apps/census/management/commands/extract_census.py` (232–280): em produção
  `captured_at` e `finished_at` são carimbados na mesma transação — a
  inversão exige corrida de milissegundos entre processos concorrentes.

## Requirements e evidência planejada

| ID  | Entrega observável                                                                                                                    | Evidência planejada                        |
| --- | ------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------ |
| R1  | Cadeia com inversão de `captured_at` entre pares consecutivos recusa com `EventDerivationError` explícito (mensagem técnica, sem PHI) | Unitário com fotos sintéticas invertidas   |
| R2  | Cadeias válidas (monotônicas) permanecem idênticas — nenhuma mudança de comportamento                                                 | Unitário de regressão                      |
| R3  | A guarda não altera a semântica de seleção nem de derivação (apenas falha fechado)                                                    | Revisão do diff (só a checagem adicionada) |

## Expected blast radius

Apenas `apps/statistics_reports/events.py` (a checagem em `_census_chain`) e
seu teste unitário. Nenhuma outra camada.

## Condições de bloqueio

- Se a checagem exigir mudar a ordenação da cadeia ou os instantes de
  detecção — parar e escalar (semântica clínica, decisão de design).
