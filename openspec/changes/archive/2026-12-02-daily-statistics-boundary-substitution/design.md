# Design: daily-statistics-boundary-substitution

## Contexto

- `apps/statistics_reports/selection.py` seleciona abertura/fechamento/âncora
  de forma determinística e read-only; dias sem fronteira viram
  `incomplete_reasons` (`missing_accepted_opening_census`,
  `missing_accepted_closing_census`, `closing_not_distinct_from_opening`).
- `materialization.py` materializa somente dias completos;
  `IncompleteStatisticalDayError` carrega os motivos estruturados; o comando
  `materialize_daily_statistics` recusa (`--date`) ou reporta e segue
  (`--finalize`); o caminho automático é o `census_orchestrator` chamando
  `--date <D-1>` na janela silenciosa, `--finalize` é o fallback manual.
- **Semântica dos instantes (parecer de consultoria, 01/12)**: a derivação
  inteira (`events.py`, constraint de detecção, matching clínico) opera
  sobre `captured_at` (observação) e deve permanecer assim; janelas,
  pools e estabilidade operam sobre `finished_at` (aceite). A seleção não
  deve introduzir segmentos que exijam segunda ordenação na derivação —
  a 3B garante isso por construção (sem interiores noturnos). Em produção,
  `captured_at` e `finished_at` são carimbados na mesma transação com
  diferença de milissegundos (`extract_census.py`), o que torna a inversão
  dos instantes uma corrida rara; a guard fail-closed de monotonicidade
  fica registrada como tarefa própria (tasks, grupo 5).
- Degradação operacional já existe: `OPERATIONAL_QUALITY_CODE_ALLOWLIST`
  (`d1_recovery_incomplete`, `d1_recovery_not_confirmed`) declarados pelo
  chamador, persistidos em `quality_warnings_json` como **lista de strings**,
  consumidos por `_quality_codes` (`dict.fromkeys`), `_token`
  (`",".join`), `presentation.py` (`tuple[str, ...]`) e renderizados como
  badges em `daily_report.html`. O export XLSX (**ZIP com uma planilha por
  setor**) hoje não inclui quality codes.
- Incidente 29–30/11/2026: pausa de 19 h cruzou as duas janelas. A pausa
  começou às 15:58 de 29/11: a abertura de 29/11 foi observada (só o
  fechamento faltou) e o fechamento de 30/11 existiu (ciclo das ~21:35;
  só a abertura faltou). Com a fórmula confirmada (abertura mesmo-dia,
  fechamento mesmo-dia ou travessia coordenada em [00:00, 01:00) de D+1):
  **29/11 seria recuperado** — fechamento substituído pela foto das 14:41
  (gap 5 h 19, dentro do cap; sem candidata de travessia — a primeira foto
  pós-pausa concluiu às 11:44 de 30/11, fora da janela [00:00, 01:00));
  **30/11 permaneceria sem relatório** — abertura candidata às 11:44
  (gap 8 h 44, fora do cap). A change teria cortado o dano do incidente
  pela metade; a prevenção de pausas longas segue sendo a disciplina de
  upgrade (`75af56a`).

## Decisões (operador, 01/12/2026; travessia coordenada acrescentada após rediscussão)

### D1 — Substituição: detecção intrínseca na seleção

Os codes `d1_*` descrevem eventos externos ao dado (desfecho de tentativa D-1),
por isso são declarados pelo chamador. A fronteira substituída é propriedade
**intrínseca** do dia (a seleção conhece as fotos disponíveis) — detectá-la na
seleção elimina o risco de o chamador esquecer a declaração e publica sempre
com o código. Vale igualmente para `--date` (adaptativo) e `--finalize`
(manual).

### D2 — Cap: 6 horas, configurável, fail-closed

- Setting `STATISTICS_BOUNDARY_SUBSTITUTION_MAX_HOURS` (prefixo alinhado a
  `STATISTICS_*`), default `6`, **tipo inteiro** (0–11, como
  `STATISTICS_FINALIZATION_LOOKBACK_DAYS`); cadência ~2 h → 6 h ≈ 3 ciclos
  perdidos.
- `0` desliga a substituição (fail-closed original).
- Valores inválidos (negativos, não numéricos, ≥ 12) são **recusados** com
  erro explícito no momento da materialização — nunca silently default. O
  teto de 12 h impede sobreposição das faixas de busca e inversão temporal
  (`abertura ≥ fechamento`), protegendo a constraint
  `ck_daily_statistics_event_detection_order`.
- Propagação: `config/settings.py`, `compose.hospital.yml` (ambiente
  compartilhado `x-app-environment`), `deploy/systemd/sirhosp-daily-statistics.service`
  (`-e` explícito, como `STATISTICS_ACTIVATION_DATE`, com
  `Environment=STATISTICS_BOUNDARY_SUBSTITUTION_MAX_HOURS=6` antes do
  `EnvironmentFile` — o valor nunca chega vazio ao container) e
  `.env.example`.

### D3 — Semântica: abertura mesmo-dia; fechamento com travessia coordenada

- **Abertura substituída (nunca para trás)**: fotografia aceita concluída no
  **mesmo dia local, após 03:00**, mais próxima de 03:00 (gap = conclusão −
  03:00). Nunca usa foto do dia anterior: a abertura de D “roubaria” a
  transição que já pertence a D−1 (dupla contagem).
- **Fechamento substituído** — dois pools, vence o menor gap (decisão do
  operador, 01/12, Opção 3B da consultoria — fecha a zona morta do
  straddler):
  - **mesmo dia**: fotografia concluída **antes da meia-noite de D**
    (gap = max(0, 20:00 − conclusão)). Inclui o straddler iniciado antes
    das 20:00 e concluído em [20:00, 00:00): gap 0, substituto legítimo
    marcado com `boundary_closing_substituted` — a regra institucional de
    fechamento real (`started_at >= 20:00`) permanece explícita e
    auditável;
  - **travessia coordenada**: fotografia concluída em **[00:00, 01:00) de
    D+1** (gap = conclusão − 00:00). Uma foto às 00:30 (gap 0,5 h) vence
    uma foto das 18:00 (gap 2 h) — mais fiel ao limite real do dia.
  - **Sem interiores noturnos por construção** (prova da consultoria): no
    pool mesmo-dia o gap decresce com a conclusão (e é 0 em
    [20:00, 00:00), onde o desempate "mais recente" escolhe a última) — a
    vencedora é sempre a **última foto aceita de D**; na travessia o gap
    cresce — a vencedora é sempre a **primeira foto de [00:00, 01:00)**.
    Nos dois casos não existe foto entre o fechamento de D e a abertura
    de D+1: a noite permanece par direto na derivação e `events.py`
    permanece intacto (orientado a `captured_at`, como toda a derivação
    existente).
- **Janela de travessia limitada a 01:00 por estabilidade**: toda
  materialização de D ocorre ≥ 01:00 de D+1 (janela silenciosa
  [01:00, 05:00) do caminho adaptativo e fallbacks posteriores), então os
  candidatos já estão todos concluídos quando o dia fecha —
  re-materializações preservam a fotografia (invariante “preserva a mesma
  fotografia censitária de fechamento” da spec principal). Caso de borda
  manual: `--date` executado antes de 01:00 de D+1 pode ver um conjunto
  menor de candidatos; re-execução posterior pode publicar revisão com foto
  mais próxima (revisão auditável) — o caminho adaptativo nunca dispara
  antes de 01:00.
- **Coordenação entre dias (partição)**: a fotografia de fechamento de D —
  real ou substituída, de qualquer pool — encerra a corrente de D e assume
  o papel de **âncora de D+1** (âncora forçada, mesmo se a abertura
  seguinte iniciou antes da sua conclusão; no caso real isso já ocorre
  naturalmente); a abertura de D+1 é o primeiro censo da sua janela
  **estritamente posterior a ela**. A corrente de fotografias permanece estritamente crescente
  (âncora < abertura < fechamento < abertura seguinte) e **cada transição
  entre fotos consecutivas pertence a exatamente um dia** — a travessia
  desloca a fronteira D/D+1, nunca duplica nem deixa lacuna.
- **Mecanismo da descoberta de consumo (decisão do operador, 01/12)**: a
  seleção de D+1 **reavalia a substituição de D puramente sobre os censos
  aceitos** (`IngestionRun`), sem ler `DailyStatisticsReport` — mantém a
  seleção desacoplada e determinística, inclusive sob materialização fora
  de ordem (`--date` manual). X conta como consumida **somente quando a
  janela de D a seleciona como fechamento substituído** (D completo); se D
  permanece incompleto (ex.: sem abertura), X segue disponível como
  abertura real de D+1. Se o cap mudar entre materializações, a reavaliação
  usa o cap corrente e uma divergência vira revisão auditável do dia
  seguinte.
- **Cascata quando X era a única foto da janela de D+1** (decisão do
  operador, 01/12): D+1 cai na **substituição de abertura** — abertura =
  próxima foto aceita (ex.: 03:10, gap 10 min), com
  `boundary_opening_substituted` e **âncora = X**. Partição íntegra: D
  termina em X; D+1 conta X→abertura (noite) e abertura→fechamento.
- **Guarda do cap zero**: com `cap = 0`, nenhum pool é avaliado — substituição desligada por completo (inclui foto concluída exatamente à
  00:00:00 de D+1, cujo gap 0 jamais é testado).
- Desempate determinístico: menor gap vence; empate exato de gap entre
  pools (ex.: 19:30 mesmo-dia vs. 00:30 travessia, ambos 0,5 h) → vence a
  **mais recente** (a travessia); empate final → **maior pk** (observação
  mais tardia na varredura, consistente com o `_winner_key` da foto
  upstream).
- Straddler (iniciado 19:55, concluído 20:05): não é fechamento real
  (`started_at >= 20:00`), mas **é** candidato mesmo-dia com gap 0 — fecha
  a zona morta que antes o deixava órfão entre a regra real e o pool.
- Caso degenerado documentado: duas fotos de travessia com `finished_at`
  idêntico ao microssegundo — o desempate por maior pk deixa a de menor pk
  sem papel; na produção os ciclos de censo são sequenciais (um por vez),
  tornando o caso praticamente impossível.

### D4 — Distinção e emissão tardia dos codes

Ordem: fronteiras reais → substituição das ausentes → **distinção** → só
então emissão dos codes. Se a candidata substituta for a mesma fotografia da
fronteira oposta (incluindo dia com uma única foto elegível para as duas
substituições), o dia permanece incompleto e **nenhum code é emitido** — os
warnings de substituição são descartados quando a distinção falha, nunca
retidos em dia recusado.

### D5 — Persistência: codes continuam strings; detalhe em campo dedicado

- `quality_warnings_json` **permanece estritamente `list[str]`** com os codes
  `boundary_opening_substituted`/`boundary_closing_substituted` — contrato
  atual intacto (`_quality_codes` com `dict.fromkeys`, `_token` com
  `",".join`, `tuple[str, ...]` na apresentação, badges `{{ code }}` no
  template).
- Detalhe estruturado (fronteira, `run_id` da fotografia, `gap_hours`) em
  **campo novo aditivo** `boundary_substitutions_json` (JSONField, default
  lista vazia) — migration aditiva sem perda.
- `gap_hours` serializado com precisão fixa (1 casa decimal, ex. `5.3`) para
  legibilidade; o campo dedicado **não** entra no `source_fingerprint` (o
  code na lista de warnings já o representa — mudanças de detalhe não
  forçam revisão).

### D6 — Export: cabeçalho de qualidade em cada planilha

- Cada XLSX do ZIP ganha, no cabeçalho (após Data/Revisão), a linha de
  qualidade: todos os quality codes da revisão; para os de substituição, o
  gap vindo do campo dedicado (ex. `boundary_closing_substituted (gap 5.3h)`).
- Dia sem codes: marcador explícito (ex. `Qualidade do período: sem
degradação registrada`) — nunca silêncio.
- O cabeçalho não altera a contagem de `StatisticsExportLog.row_count`.

### D7 — Data default inalterada

A regra existente se mantém: default = ontem quando ontem está completo
(inclusive com fronteira substituída), com o **banner de qualidade já
existente** visível. Nenhuma modificação ao requirement "Seletor de data usa o
último dia completo seguro"; dias substituídos não são excluídos do default —
a degradação é anunciada, não escondida.

## Impacto por camada

- **Domínio clínico**: nenhuma regra de derivação/entrada/saída muda — a
  substituição troca **qual** fotografia delimita o dia, com degradação
  marcada; derivações seguem idênticas; a âncora de D+1 pode ser a foto
  consumida pela travessia de D (D3) — transições seguem contadas uma única
  vez.
- **Banco**: migration aditiva (campo `boundary_substitutions_json`); novo
  setting; nenhuma constraint nova.
- **Scraping**: nada muda (sem extração retroativa).
- **Operação (fase 1)**: sem novo serviço, worker, timer ou dependência;
  default 6 h por env propagado em Compose e systemd; `0` restaura o
  fail-closed original. Simplicidade preservada: mudança contida em
  seleção/materialização, campo novo, export e runbooks de env.

## Riscos residuais

- Consumidor que ignora o banner/cabeçalho — mitigado por D6 (página e export)
  e pelos codes persistidos.
- Cap mal calibrado — default 6 h + ajuste por env; revisar após os primeiros
  dias substituídos em produção.
