# Proposal

## Why

No upgrade rc.51→rc.52 (06/12/2026) o `docker compose stop census_orchestrator`
matou um ciclo de censo seis minutos depois de ele começar: o loop do
orquestrador só consulta o flag de parada no início de cada iteração (um
SIGTERM deixaria a extração em voo terminar), mas o prazo padrão de 10 s do
`stop` enviou SIGKILL (exit 137) e o run `3765376` ficou órfão — `running`,
sem worker e sem heartbeat. A drenagem exigida pelo runbook (`0 0`) só foi
alcançada 2 h depois, com a intervenção manual documentada
(`recover_stale_ingestion_runs`), e um orquestrador retomado com esse run
órfão teria ficado bloqueado (`Cycle blocked: Active runs`), sem censo novo.
Valor operacional para diretoria, qualidade e gestão de prontuários: a pausa
de upgrade passa a preservar o ciclo em voo em vez de descartá-lo, a drenagem
volta a ser determinística (restante do ciclo em voo + drenagem normal do lote
aberto, de ~30–90 min, sem ficar bloqueada por run órfão até o limite de stale
de 120 min) e a série de censo e de estatísticas diárias fica menos exposta a
buracos causados pela própria manutenção.

## What Changes

- Prazo de parada explícito para o serviço `census_orchestrator` no Compose
  (`compose.hospital.yml` e `compose.prod.yml` com `stop_grace_period: 30m`,
  dimensionado para cobrir uma iteração em voo com pior caso observado ~14 min)
  e alinhamento de `TimeoutStopSec=1860` em
  `deploy/systemd/sirhosp-census-orchestrator.service`, para que o desligamento
  gracioso conclua o ciclo em voo antes do SIGKILL.
- Responsividade a `SIGTERM`/`SIGINT` no loop do orquestrador
  (`apps/census/management/commands/run_adaptive_census_cycles.py` e
  `apps/census/orchestration.py`): sleep interrompível via `threading.Event`
  (evita espera de até 30 min em `failure_backoff` ou 60 s ocioso) e checagem
  de parada entre etapas (D-1 / hourly) antes de iniciar um novo
  `run_single_cycle`.
- Runbook de upgrade (seção canônica "Disciplina de upgrade" em
  `deploy/README.md`, copiada pelos runbooks por release): parar o orquestrador
  com `stop -t 1800`; esperar a drenagem `0 0`; e, como rede de segurança
  explícita e limitada, se restar um run `running` sem heartbeat bloqueando a
  drenagem (respeitando o limite padrão documentado de 120 min para
  `census_extraction`), aplicar `recover_stale_ingestion_runs --dry-run` →
  `--apply` somente quando os candidatos forem exatamente o(s) run(s) órfão(s)
  da pausa (parando para decisão humana caso contrário), registrando o run
  recuperado no evidence pack.
- Testes de contrato nos arquivos corretos (`test_release_hospital_deploy.py`,
  `test_prod_orchestrator_runtime_io.py`,
  `test_deploy_orchestrator_dedicated_guidance.py` e teste com recorte de
  seção para `deploy/README.md`) e testes comportamentais do loop em
  `test_adaptive_census_orchestrator.py`.
- Registro da lição no evidence pack da rc.52 (já feito) e na disciplina de
  upgrade (esta change).

Não-objetivos: não interromper ou abortar uma extração de censo já em voo ao
receber SIGTERM; não pausar writers automaticamente; não alterar limites da
recuperação de runs travados; não criar nova unit systemd, timer ou migração;
não alterar `summary_worker`, workers persistentes, schema ou qualquer
comportamento clínico.

## Capabilities

### New Capabilities

(nenhuma)

### Modified Capabilities

- `production-census-orchestrator-runtime`: novo requisito — o desligamento do
  serviço do orquestrador tem prazo que cobre uma iteração em voo (com
  `TimeoutStopSec` compatível na unit do `compose.prod.yml`), de modo que o
  SIGTERM conclua o ciclo corrente em vez de abandoná-lo, e o loop responde
  rapidamente ao sinal quando ocioso, em `failure_backoff` ou entre etapas
  pré-ciclo.
- `release-image-hospital-deploy`: novo requisito — o procedimento de upgrade
  pausa os produtores sem matar nem abandonar um ciclo de censo em voo, com
  drenagem determinística e recuperação explícita de run órfão como rede de
  segurança limitada.

## Impact

- `compose.hospital.yml`, `compose.prod.yml` e
  `deploy/systemd/sirhosp-census-orchestrator.service`: nova chave
  `stop_grace_period: 30m` no `census_orchestrator` (o asset `compose.hospital.yml`
  muda de hash e entra na próxima release) e `TimeoutStopSec=1860` na unit.
- `apps/census/management/commands/run_adaptive_census_cycles.py` e
  `apps/census/orchestration.py`: sleep interrompível e checagem de parada
  entre etapas pré-ciclo, sem alterar o contrato de conclusão do ciclo em voo.
- `deploy/README.md` (seção 5 do orquestrador e seção "Disciplina de upgrade",
  copiada pelos runbooks por release `docs/releases/<versão>-upgrade.md`).
- Testes de contrato de deployment (`test_release_hospital_deploy.py`,
  `test_prod_orchestrator_runtime_io.py`,
  `test_deploy_orchestrator_dedicated_guidance.py`,
  `test_deploy_upgrade_discipline_guidance.py`) e unitários do orquestrador
  (`test_adaptive_census_orchestrator.py`).
- Operação: `docker compose stop census_orchestrator` e a recriação em `up -d`
  passam a poder levar até 30 min quando um ciclo está em voo (ganho líquido:
  evita o run órfão e a espera de 120 min do stale recovery). Desligamento ou
  reboot do host continua sujeito ao `shutdown-timeout` do `dockerd` (padrão
  15 s), não garantido por `stop_grace_period: 30m`. Risco residual: extração
  travada além de 30 min ainda produz run órfão, coberto pela rede de segurança
  documentada (elegível após 120 min com limites padrão).
