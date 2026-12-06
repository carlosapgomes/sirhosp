# UDG-S2 — Responsividade do `run_loop` a sinais (sleep interrompível + fronteiras)

## Identity e objetivo

- Change: `upgrade-drain-orchestrator-grace`.
- Tasks: [grupo 2](../tasks.md#2-udg-s2--responsividade-do-run_loop-a-sinais-sleep-interrompível--fronteiras).
- Estado: aprovado para execução neste plano; independente de `UDG-S1`.
- Entrega: o loop do orquestrador (`run_adaptive_census_cycles --loop` e
  `orchestration.run_loop`) acorda imediatamente em `SIGTERM`/`SIGINT` durante
  esperas ociosas ou `failure_backoff` e não inicia novo `run_single_cycle`
  quando o sinal chega durante D-1 ou intraday hourly recovery, preservando a
  conclusão de ciclo já em voo.

## Read first

- `AGENTS.md` e `PROJECT_CONTEXT.md` na raiz.
- [Proposal](../proposal.md) e [Design D5](../design.md).
- [Delta runtime](../specs/production-census-orchestrator-runtime/spec.md).
- `apps/census/management/commands/run_adaptive_census_cycles.py`.
- `apps/census/orchestration.py` (`run_loop`).
- `tests/unit/test_adaptive_census_orchestrator.py` (especialmente testes de
  `failure_backoff`, `controlled_stop` e `inspect.signature(run_loop)`).

## Requirements e evidência

| ID  | Comportamento                                                                              | Evidência planejada                                                   |
| --- | ------------------------------------------------------------------------------------------ | --------------------------------------------------------------------- |
| R1  | `stop_requested` após D-1 ou hourly recovery encerra o loop sem iniciar `run_single_cycle` | Testes unitários em `test_adaptive_census_orchestrator.py`            |
| R2  | `stop_requested` após falha de ciclo evita dormir `failure_backoff`                        | Teste unitário em `test_adaptive_census_orchestrator.py`              |
| R3  | `Command._handle_loop` usa `threading.Event.wait` interrompível em `SIGTERM`               | Teste unitário cronometrado em `test_adaptive_census_orchestrator.py` |

## Expected blast radius

- `apps/census/management/commands/run_adaptive_census_cycles.py`
- `apps/census/orchestration.py`
- `tests/unit/test_adaptive_census_orchestrator.py`

Não alterar `extract_census.py`, `process_census_snapshot.py`, schema, Compose
ou testes existentes baseados em `controlled_stop` / `mock_sleep`.

## Failing-before plan

TDD (RED antes de GREEN): adicionar os 4 testes comportamentais em
`tests/unit/test_adaptive_census_orchestrator.py`, executar a suíte focada e
registrar o RED antes de editar `run_adaptive_census_cycles.py` e
`orchestration.py`.

## Implementation constraints

- Preservar `should_stop` sendo chamado **apenas uma vez** no topo de cada
  iteração (testes existentes usam `controlled_stop` com contador de chamadas).
- Usar parâmetro keyword-only opcional `stop_requested: Callable[[], bool] | None = None`
  em `run_loop`.
- Continuar passando a duração total a `_sleep(...)` (não quebrar
  `mock_sleep.assert_called_once_with(1800)`).
- Manter `_should_stop` sincronizado no módulo do comando para compatibilidade.

## Validation

- **Focused (diagnóstico rápido):**
  `uv run --no-sync pytest -q tests/unit/test_adaptive_census_orchestrator.py tests/unit/test_orchestrator_intraday_hourly.py tests/unit/test_orchestrator_quiet_window_d1.py tests/unit/test_orchestrator_daily_statistics.py`

## Acceptance criteria

- [ ] R1: `SIGTERM` durante D-1 ou hourly encerra sem novo `run_single_cycle`.
- [ ] R2: `SIGTERM` durante falha encerra sem dormir `failure_backoff`.
- [ ] R3: `_stop_event.wait` acorda imediatamente no `SIGTERM`.
- [ ] Todos os testes existentes de `run_loop` e do comando continuam verdes.

## Escalation conditions

Retornar `BLOCKED_NEEDS_DECISION` se algum teste existente quebrar por
incompatibilidade estrutural ou se houver necessidade de alterar `extract_census`.

## Evidence report

Produzir `/tmp/sirhosp-slice-UDG-S2-report.md` conforme `AGENTS.md` §13.

## Worker handoff

Implementar somente este slice, sem alterar `tasks.md`, criar commit, push,
merge ou archive. Retornar `READY_FOR_REVIEW` com
`REPORT_PATH=/tmp/sirhosp-slice-UDG-S2-report.md`.
