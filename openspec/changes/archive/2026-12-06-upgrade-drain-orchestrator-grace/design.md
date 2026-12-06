# Design

## Context

- Motivação no proposal (incidente do upgrade rc.52, 06/12/2026).
- O loop do orquestrador (`run_adaptive_census_cycles --loop`) trata SIGTERM
  marcando um flag consultado no topo de cada iteração: um sinal durante um
  ciclo de censo deixa a extração em voo terminar. O que abandonou o ciclo foi
  o prazo padrão de 10 s do `docker compose stop` (SIGKILL, exit 137).
- O subprocesso de `extract_census` já possui teto de 80 min (`timeout=4800` em
  `apps/census/management/commands/extract_census.py`), e o Playwright possui
  timeouts por passo (até 3 min). Porém, a iteração inteira do `run_loop` não
  tem teto único e pode encadear D-1 (`[01:00, 05:00)`), materialização de
  estatísticas, intraday hourly recovery, `run_single_cycle` (varredura de ~630
  prontuários + processamento da foto em ~10–14 min) e `_sleep(1800)` em
  `failure_backoff`. Além disso, sem sleep interrompível e checagem entre
  etapas, um SIGTERM durante `failure_backoff` ou durante D-1/hourly pode
  bloquear até 30 min ou ainda iniciar um novo ciclo de censo.
- Já existem e não mudam: a recuperação de runs travados
  (`recover_stale_ingestion_runs`, `deploy/README.md` §7.4–7.6: dry-run,
  `--apply`, disjuntor de 20 candidatos, limite padrão de 120 min para
  `census_extraction`), o preflight de janela, a unit de retomada
  (`sirhosp-resume-producers.service`) e o gate final de produtores.
- No caminho `compose.prod.yml`, `deploy/systemd/sirhosp-census-orchestrator.service`
  define `TimeoutStopSec=30`, que mataria o `ExecStop` antes do `stop_grace_period:
30m` se não fosse alinhado.
- O asset Compose hospitalar é imutável por release (hash no runbook); qualquer
  chave nova entra pela próxima release.

## Goals / Non-Goals

**Goals:**

- O desligamento do orquestrador durante um ciclo conclua o ciclo em voo, sem
  depender de o operador escolher o momento da parada.
- O loop responda rapidamente ao sinal de parada quando ocioso, em
  `failure_backoff` ou entre etapas pré-ciclo (D-1 / hourly), sem iniciar um
  novo ciclo após receber SIGTERM/SIGINT.
- A drenagem do upgrade volte a ser determinística no caso normal e tenha um
  caminho explícito, limitado e registrado no caso do run órfão.
- A regra do prazo de parada seja imposta pelo asset e fixada por teste, não
  por memória de runbook.

**Non-Goals:**

- Abortar uma extração de censo já em voo ao receber SIGTERM.
- Esperar ociosidade antes de parar (coordenação nova entre operador e loop).
- Automatizar a recuperação de runs travados dentro do upgrade ou reduzir seus
  limites padrão.
- Qualquer mudança em schema, timers, workers, `sirhosp-resume-producers.service`
  ou domínio clínico.

## Decisions

### D1 — Prazo de parada declarado nos assets Compose e alinhado na unit systemd

`stop_grace_period: 30m` no serviço `census_orchestrator` de
`compose.hospital.yml` e de `compose.prod.yml`, acompanhado do alinhamento de
`TimeoutStopSec=1860` (31 min, acima do grace de 30 min) em
`deploy/systemd/sirhosp-census-orchestrator.service`, fixados por asserção em
`tests/unit/test_release_hospital_deploy.py` e
`tests/unit/test_prod_orchestrator_runtime_io.py`.

Alternativas rejeitadas: (a) mudar o loop para abortar o ciclo no SIGTERM —
descartaria a extração já paga e criaria mais um estado parcial a tratar;
(b) apenas documentar `stop -t` no runbook — continua dependendo de memória;
o asset é o lever. O runbook ainda usa `-t` explícito por robustez (ver D3),
mas a fonte da verdade é o asset.

### D2 — Valor do prazo: 30 minutos

Cobre 2× o pior caso observado (~14 min) e a recuperação horária intradiária
em voo, com margem para um ciclo lento. O custo é o teto de espera de
`docker compose stop census_orchestrator` (e da recriação em `up -d`, que usa
o mesmo prazo) quando um ciclo está em voo — dentro das 2,5 h que a janela
segura do preflight já reserva para a pausa. Se produção observar ciclos
longos recorrentes, o valor é recalibrado pela mesma change que os registrar.

### D3 — Runbook: timeout explícito e rede de segurança limitada

A seção canônica "Disciplina de upgrade" em `deploy/README.md` (que os
runbooks por release copiam) passa a prescrever:

1. `docker compose stop -t 1800 census_orchestrator` (mesmo valor do grace do
   serviço; explícito para não depender de a versão do Compose aplicar
   `stop_grace_period` ao `stop` e para proteger o container antigo durante o
   upgrade da própria release que introduz a chave).
2. Espera da drenagem até `0 0` (tempo restante do ciclo em voo + drenagem
   normal do lote aberto).
3. Se a drenagem persistir com um run `running` sem heartbeat: executar
   `recover_stale_ingestion_runs --dry-run`; com os limites padrão
   (`census_extraction` = 120 min em `apps/ingestion/stale_recovery.py`), um
   run órfão após estourar o grace de 30 min só se torna candidato ao atingir
   120 min de idade. Quando os candidatos forem exatamente o(s) run(s) órfão(s)
   da pausa, aplicar `--apply` com os limites padrão e registrar o
   identificador e o resultado no evidence pack da release; se houver qualquer
   outro candidato, parar para decisão humana.

Alternativa rejeitada: chamar a recuperação automaticamente ao fim de um
timeout fixo ou reduzir o limite de 120 min no runbook — esconderia a decisão
ou aumentaria risco de falso positivo.

### D4 — Onde o texto vive

Um único lugar canônico (`deploy/README.md`); os runbooks por release o
copiam, como já fazem com o preflight, a retomada e o gate. A lição do rc.52
fica registrada no evidence pack da rc.52 (já feito) e referenciada na
disciplina.

### D5 — Responsividade a parada no loop sem abortar ciclo em voo

O comportamento de deixar o ciclo em voo concluir ao receber SIGTERM é
preservado, mas corrigem-se duas fontes de atraso desnecessário no `run_loop`:

1. Em `apps/census/management/commands/run_adaptive_census_cycles.py`, o handler
   de sinal passa a sinalizar um `threading.Event` (`_stop_event`, mantendo
   `_should_stop` sincronizado para compatibilidade), e `_handle_loop` passa
   `sleep_fn=lambda seconds: _stop_event.wait(timeout=seconds)` e
   `stop_requested=_stop_event.is_set` para `run_loop`. Assim, esperas ociosas
   (`sleep_seconds`) e `failure_backoff` (`1800 s`) acordam imediatamente no
   `SIGTERM`/`SIGINT`.
2. Em `apps/census/orchestration.py::run_loop`, adiciona-se o parâmetro
   keyword-only opcional `stop_requested: Callable[[], bool] | None = None`
   (preservando o contrato de `should_stop` para testes existentes que usam
   contadores por iteração). O helper `_is_stop_requested()` é consultado após
   o bloco D-1, após `intraday hourly recovery` (antes de `run_single_cycle`) e
   antes dos `_sleep(...)` de bloqueio/backoff, evitando iniciar um novo ciclo
   de censo ou dormir 30 min de backoff após o sinal de parada ter chegado.

## Impacto

- **Domínio clínico:** nenhum. Nenhum dado clínico, regra, priorização ou
  interpretação muda.
- **Scraping:** nenhum seletor, fluxo ou timeout de extração muda; o efeito é
  que uma extração em voo durante a pausa passa a ser concluída (uma foto a
  mais consistente) em vez de abandonada.
- **Banco:** nenhuma migration; efeito apenas operacional (menos runs órfãos
  em `running`).
- **Operação:** pausa de upgrade mais previsível no caso normal; `stop` pode
  bloquear até 30 min quando há ciclo em voo, e sai imediatamente quando
  ocioso ou em backoff. Desligamento/reboot do host continua limitado pelo
  `shutdown-timeout` do `dockerd` (padrão 15 s). Simplicidade da fase 1
  preservada: uma chave no Compose, ajuste pequeno no loop, alinhamento de
  `TimeoutStopSec` e texto de runbook; nenhum serviço, timer ou dependência
  nova.

## Risks / Trade-offs

- [Extração travada além de 30 min é morta e vira run órfão] → rede de
  segurança documentada (D3), com dry-run e limite padrão (elegível após
  120 min para `census_extraction`).
- [`stop` ou recriação do container bloqueiam até 30 min em ciclo ativo] →
  dentro da janela segura `[03:00, 17:30)` (preflight reserva até 2,5 h,
  embora margem perto de 17:30 seja apertada quando somada à drenagem de
  30–90 min do lote seguinte).
- [Valor de 30 min mal calibrado] → spec exige ≥ 2× o pior caso observado;
  recalibrar pela mesma change que registrar ciclos mais longos.
- [Operador pular o dry-run e aplicar com candidatos inesperados] → o texto
  exige a parada para decisão humana; a recuperação mantém o disjuntor de 20.
- [Rollout] → o `stop_grace_period` do Compose entra na próxima release, mas o
  `stop -t 1800` explícito no runbook da release seguinte já protege o
  container antigo durante aquele upgrade.
- [Reboot do host] → limitado pelo `shutdown-timeout` do `dockerd` (não
  coberto por `stop_grace_period: 30m`).

## Migration Plan

1. Entra na próxima release: o asset Compose muda de hash e o runbook da
   release registra o novo valor.
2. O novo prazo vale a partir da recriação do container do orquestrador no
   upgrade dessa release (e o `-t 1800` do runbook já protege a parada do
   container anterior).
3. Rollback: por imagem e Compose da release anterior, como hoje; a chave
   ausente volta ao comportamento antigo (10 s).
