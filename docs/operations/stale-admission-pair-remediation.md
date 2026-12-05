# Remediação de Pares Simples de Internação Duplicada — Runbook Operacional

> **Status: COMPLETO NO CÓDIGO — planejamento local (RSDP-S1), conferência na
> fonte (RSDP-S2), operação de domínio reversível (RSDP-S3) e apply limitado
> com canário e rollback de lote (RSDP-S4).**
>
> Esta entrega contém:
>
> - planejamento local e agregado do cohort simples, sem login, escrita ou
>   jobs (RSDP-S1);
> - conferência na fonte por invocação explícita e limitada, que faz leitura
>   autenticada do histórico do paciente e devolve apenas contadores
>   sanitizados, sem persistir nada (RSDP-S2);
> - a operação de domínio do merge confirmado com conclusão reversível dos
>   casos de suspeita do par (RSDP-S3), verificada apenas em banco de teste
>   sintético;
> - o apply limitado, atômico e reversível pela CLI, com cap de cinco pares,
>   referência explícita a canário desta operação para lotes de até vinte,
>   recaptura obrigatória, revalidação sob locks e audit de lote (RSDP-S4),
>   verificado exclusivamente com fixtures sintéticas.
>
> A existência do apply **não autoriza** executá-lo sobre dados reais. Deploy,
> janela de manutenção, backup/restaurabilidade conferidos, pause/drain de
> writers e execução em produção são autorizações operacionais separadas e
> nenhuma delas é automatizada pelo comando. Nenhum exemplo deste documento
> autoriza execução real. A conferência de dados reais e o apply pertencem ao
> ambiente autorizado de produção; nenhum dado real é transferido para
> prompts, ferramentas de desenvolvimento ou evidências.

## 1. Objetivo e escopo

A operação de remediação trata do cohort simples de internações duplicadas: um
par de linhas canônicas do mesmo paciente, do mesmo sistema de origem e da
mesma data local de admissão (`America/Bahia`), com início de admissão
idêntico e conhecido, uma linha aberta e uma fechada com período válido, e pelo
menos um caso de suspeita (`StaleAdmissionCase`) aberto ligado a uma das duas
linhas.

Ficam fora desta operação, por decisão de design:

- grupos com três ou mais linhas canônicas;
- pares sem início idêntico, com duas linhas abertas, com duas fechadas ou com
  período fechado inválido;
- pares sem caso de suspeita aberto;
- pares com pendência clínica ativa em qualquer das linhas;
- pares com conflito de relação singleton, de alias ou com descendentes já
  merged;
- qualquer fallback para os demais cohorts do backfill histórico de altas,
  óbitos ou saídas espelhadas.

Os números agregados de uma investigação anterior não são allowlist nem prova
de elegibilidade: o cohort é sempre recalculado no banco local no momento da
execução.

## 2. Ordem, limite e exclusões

Os grupos candidatos são avaliados em ordem determinística pelo menor PK do
par. `--limit` limita os **pares inspecionados**, não apenas os elegíveis:
candidatos recusados consomem o limite e não são repostos por candidatos
posteriores. Sem `--limit`, o planejamento local inspeciona até 20 pares; um
`--limit` positivo explícito pode ampliar essa inspeção local, permitindo
alcançar pares elegíveis após recusas anteriores. Apenas valores não positivos
ou não inteiros são recusados. O teto de 20 pares dos modos de fonte e
aplicação pertence a esses modos, não é ampliado por este planejamento local e
permanece intacto.

Cada grupo inspecionado recebe um único motivo constante de exclusão, avaliado
nesta ordem:

| Código                        | Motivo                                                                |
| ----------------------------- | --------------------------------------------------------------------- |
| `complex_group`               | o grupo tem três ou mais linhas canônicas                             |
| `pair_shape`                  | o grupo não tem exatamente uma linha aberta e uma fechada             |
| `distinct_admission_start`    | os inícios das duas linhas não são idênticos e conhecidos             |
| `invalid_closed_period`       | a saída da linha fechada é anterior ao início                         |
| `missing_open_case`           | não há caso de suspeita aberto nas duas linhas                        |
| `active_pending_item`         | há pendência clínica ativa em uma das linhas                          |
| `singleton_relation_conflict` | uma relação singleton do registry do merge ocupa as duas linhas       |
| `alias_conflict`              | a chave da linha de maior PK já é alias de uma internação fora do par |
| `merged_descendant`           | uma das linhas já é destino de merge de outra linha                   |

Alias da chave da linha de maior PK pertencente a qualquer uma das duas linhas
do par não é conflito: o merge move os aliases da linha incorporada para a
canônica antes de garantir a chave. O conflito permanece apenas quando o alias
pertence a uma internação fora do par.

Exclusões são apenas contadas. A operação não repara vínculos, não altera
pendências, não remove nem mescla linhas e não muda `updated_at` de nenhum
registro.

## 3. Planejamento local (default e `--dry-run`)

```bash
uv run python manage.py remediate_stale_admission_pairs
uv run python manage.py remediate_stale_admission_pairs --dry-run --limit 10
uv run python manage.py remediate_stale_admission_pairs --help
```

A saída é exclusivamente agregada. Exemplo real de execução em banco sintético
com três grupos (um elegível, um complexo e um sem caso aberto):

```text
stale-pair plan: mode=dry-run limit=20 candidate_groups=3 inspected=3 eligible=1 excluded=2 truncated=false
exclusion reason=complex_group count=1
exclusion reason=missing_open_case count=1
plan_items=1
Nothing was mutated (dry-run default).
```

Leitura dos campos:

- `candidate_groups`: grupos com duas ou mais linhas canônicas no banco local;
- `inspected`: grupos efetivamente avaliados dentro do limite;
- `eligible` e `plan_items`: pares simples elegíveis no conjunto inspecionado;
- `excluded`: grupos inspecionados que ficaram fora, somando as linhas
  `exclusion reason=... count=...`;
- `truncated`: `true` quando existem grupos candidatos além do limite
  inspecionado.

Com `--limit 1` no mesmo banco, a saída mostra `inspected=1 eligible=0
excluded=1 truncated=true`: o primeiro grupo (o complexo, de menor PK) consome
o limite e não é substituído pelo elegível seguinte.

`--limit` não positivo ou não inteiro é recusado antes de qualquer efeito, com
mensagem explícita. Um `--limit` positivo maior que 20 amplia apenas a inspeção
local: em um banco com 20 grupos recusados anteriores e um par elegível
seguinte, `--limit 21` inspeciona e conta esse par, enquanto o default
`--limit 20` retorna `eligible=0 truncated=true`. Em ambos os casos as recusas
consomem o orçamento e não são repostas.

Garantias do modo local:

- nenhum login, sessão Playwright, requisição ou login no sistema fonte;
- nenhuma escrita: internações, pacientes, casos de suspeita, pendências,
  relações, aliases, auditoria de merge e eventos de conciliação permanecem
  intactos;
- nenhuma fila, job, follow-up ou sumário é criado ou enfileirado;
- nenhuma alteração de frescor, `discharge_date`, `updated_at` ou estado de
  caso;
- a saída não contém nome de paciente, prontuário, chave de origem, data
  individual de internação nem conteúdo clínico;
- `--confirm-source` seleciona o modo da seção 4 e `--apply` o modo da seção 6;
  ambos são recusados se os argumentos não forem completos.

## 4. Conferência na fonte (`--confirm-source --limit N`)

A conferência responde a uma pergunta operacional restrita: **o histórico do
paciente na fonte mostra exatamente um episódio fechado, na data local do par,
com início e saída idênticos ao período já espelhado localmente?** Ela não
corrige dados, não aplica merge, não grava o snapshot capturado e não agenda
nada. É leitura autenticada na fonte, não escrita clínica.

```bash
uv run python manage.py remediate_stale_admission_pairs --confirm-source --limit 5
uv run python manage.py remediate_stale_admission_pairs --help
```

Regras de invocação, validadas antes de qualquer acesso ao banco ou à fonte:

- `--limit N` é obrigatório no modo de conferência, inteiro positivo e no
  máximo 20 (teto dos modos com acesso à fonte);
- `--confirm-source` não combina com `--dry-run` nem com `--apply`;
- `N` limita os **pares inspecionados** do mesmo planejamento local da seção 2:
  candidatos recusados consomem o limite e **não** são repostos por candidatos
  posteriores.

Saída típica (banco sintético, dois pares elegíveis, um confirmado):

```text
stale-pair plan: mode=confirm-source limit=2 candidate_groups=2 inspected=2 eligible=2 excluded=0 truncated=false
plan_items=2
source confirmation: checked=2 confirmed=1 refused=1
confirmation reason=precision_or_period_mismatch count=1
Nothing was persisted (source confirmation only).
```

Leitura dos campos:

- `checked`: pares classificados na rodada, incluindo os recusados antes de
  qualquer consulta à fonte (`pair_changed`); não significa que a fonte foi
  consultada para todos;
- `confirmed`: pares com evidência completa, fresca e compatível;
- `refused`: pares recusados, somando as linhas `confirmation reason=...`;
- `confirmation reason=...`: motivo constante, nunca identificadores.

A saída é exclusivamente agregada: não contém prontuário, identificador de
paciente, chave de origem, data individual de internação, nome, conteúdo
capturado nem texto bruto de exceção. O conteúdo lido permanece apenas na
memória do processo autorizado; a ferramenta não cria screenshots, traces,
PDFs nem dumps de HTML ou JSON de paciente.

**Acesso autenticado e auditoria do sistema fonte.** A conferência faz login
com as credenciais operacionais já usadas pela ingestão, dentro de um browser
e perfil exclusivos desta operação (`stale-pair-confirmation`), encerrados ao
final de cada invocação, inclusive em erro. Esse acesso pode gerar registros de
auditoria/log de acesso no próprio sistema fonte. Não há escrita clínica por
este comando, mas a leitura é rastreável no sistema de origem.

**Concorrência.** As invocações dos modos com acesso à fonte são serializadas
por um advisory lock PostgreSQL próprio desta operação. Se outra invocação já
detém o lock, a execução é recusada imediatamente, sem espera indefinida e sem
abrir sessão na fonte:

```text
source confirmation: result=refused reason=source_lock_held (another invocation already holds the operation lock; no source access was attempted.)
```

No apply a linha é `stale-pair apply: result=refused reason=source_lock_held`.
Repetir mais tarde é a ação esperada; não existe opção para forçar a execução
concorrente.

**Falhas.** Erros de fonte por candidato (tempo esgotado, navegação
interrompida) recusam apenas aquele candidato, contado como `source_error`, sem
mutação e sem repasse. Falhas sistêmicas — bootstrap/login, sessão perdida ou
contrato de completude inutilizável — abortam a invocação inteira:

```text
source confirmation: aborted=true reason=source_session_failed
```

No apply a linha equivalente é `source capture: aborted=true
reason=source_session_failed`. Nenhum contador parcial é tratado como
conferência válida: corrigir sessão/credenciais e repetir a invocação é o único
caminho. Mensagens são constantes e sanitizadas; nenhum texto bruto de exceção
é exposto.

## 5. Conferência: completude, identidade, período e frescor

A conferência só confirma um par quando **todas** as condições abaixo valem.
A ordem de avaliação é fixa: completude, identidade, frescor, unicidade do
episódio e precisão do período. Uma tabela parcial nunca parece única.

Completude (prova estrutural; `len(rows)` não é prova):

| Código                        | Condição recusada                                                                                                                                     |
| ----------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `source_capture_empty`        | a listagem não tem nenhuma linha de internação                                                                                                        |
| `source_capture_paginated`    | há página adicional, próximo habilitado, página ativa não é a primeira ou estado de paginação incerto (inclusive sem paginador e sem total declarado) |
| `source_total_mismatch`       | o total declarado pela tabela difere das linhas consideradas                                                                                          |
| `source_rows_skipped`         | uma linha de internação renderizada não foi lida pelo parser canônico                                                                                 |
| `source_table_truncated`      | a tabela usa scroll virtual/truncamento sem prova de cobertura total                                                                                  |
| `source_format_unexpected`    | tabela ausente, linha de formato inesperado ou aviso de vazio não reconhecido                                                                         |
| `source_identity_unconfirmed` | a identidade do paciente exibida na fonte não confere com o prontuário                                                                                |
| `source_error`                | a leitura daquele candidato falhou (timeout, navegação, sessão)                                                                                       |

Não há paginação automática: uma listagem paginada é recusada, não seguida.
Com paginador, só a primeira/única página é aceita: índice de página conhecido
igual a zero, exatamente um link e próximo desabilitado. Sem paginador, a
cobertura precisa de um total declarado igual às linhas consideradas; sem
paginador e sem total confiável a listagem é recusada como cobertura não
comprovada, nunca tratada como página única.

Identidade: o prontuário lido na tela de dados do paciente precisa coincidir com
o prontuário solicitado pela regra de normalização já usada pela extração. Uma
busca bem-sucedida não confirma identidade.

Período e unicidade:

| Código                         | Condição recusada                                                            |
| ------------------------------ | ---------------------------------------------------------------------------- |
| `episode_not_found`            | nenhum episódio na data local do par (outras datas não substituem)           |
| `episode_ambiguous`            | mais de um episódio na data local do par                                     |
| `episode_open`                 | o episódio está aberto, sem saída explícita na fonte                         |
| `precision_or_period_mismatch` | início ou saída divergem, ou a precisão disponível não sustenta a comparação |

Regras do período: exatamente um episódio na data local do par; início e saída
explícitos, normalizados pelo contrato do espelho (célula somente-data vira
meia-noite local); início igual ao início comum do par e saída igual à da linha
fechada local. Se a fonte só oferece data e o par local tem hora, a conferência
recusa `precision_or_period_mismatch`: **não** inventa hora nem sobrescreve um
valor mais preciso.

Frescor:

| Código                      | Condição recusada                                           |
| --------------------------- | ----------------------------------------------------------- |
| `capture_before_inspection` | evidência capturada antes da inspeção local desta invocação |
| `capture_from_future`       | instante de captura no futuro                               |
| `capture_expired`           | captura com mais de dez minutos no momento da decisão       |

Uma conferência anterior **não** é autorização reutilizável: cada invocação
captura novamente e a evidência só vale para a mesma invocação, paciente e
data. Nenhum campo local (`updated_at`, status de run, `conclusive_no_exit`) é
usado como prova de fonte.

Estado local divergente: se o par planejado deixar de ter a forma simples
confirmada entre o planejamento e a leitura local, ele é recusado como
`pair_changed`, não é consultado na fonte e nada é alterado.

Garantias da conferência:

- nenhuma escrita local: internações, pacientes, casos de suspeita,
  pendências, relações, aliases, auditoria de merge e eventos de conciliação
  permanecem intactos, com timestamps inalterados;
- nenhum `IngestionRun`, snapshot de internações, enriquecimento de
  setor/leito, fallback de Atendimentos, follow-up ou sumário é criado;
- o domínio recebe apenas evidência normalizada; seletores e objetos Playwright
  ficam no conector de ingestão;
- a sessão é exclusiva da operação e encerrada em sucesso e em erro;
- nenhuma credencial, cookie, HTML ou dado de paciente é registrado em log,
  saída ou relatório.

## 6. Apply limitado (`--apply`)

O apply é a única operação desta ferramenta que altera dados. Ele recaptura a
fonte e aplica apenas o subconjunto confirmado, como **um único lote atômico e
reversível**. A conferência anterior não é reaproveitada: o apply sempre abre
uma nova sessão e captura novamente.

### 6.1 Invocação e modo

```bash
uv run python manage.py remediate_stale_admission_pairs --help

# Canário: até cinco pares inspecionados, sem referência anterior.
uv run python manage.py remediate_stale_admission_pairs \
  --apply --limit 5 \
  --label "rsdp-canario-AAAA-MM-DD" \
  --backup-ref "bkp-identificador-do-backup" \
  --maintenance-confirmed

# Lote posterior: mais de cinco e até vinte pares, com o UUID de um lote
# desta mesma operação, íntegro, não revertido e com 1-5 merges.
uv run python manage.py remediate_stale_admission_pairs \
  --apply --limit 20 \
  --label "rsdp-lote-AAAA-MM-DD-01" \
  --backup-ref "bkp-identificador-do-backup" \
  --maintenance-confirmed \
  --validated-canary "UUID-DO-LOTE-CANARIO"
```

Validação, sempre **antes** de qualquer sessão na fonte ou escrita:

- `--apply` não combina com `--dry-run` nem com `--confirm-source`;
- `--limit` é obrigatório, inteiro positivo e no máximo 20;
- `--label` e `--backup-ref` precisam ser não vazios após remover espaços;
- `--maintenance-confirmed` é obrigatório;
- sem `--validated-canary`, o limite máximo é **5** pares inspecionados;
- acima de 5 e até 20, `--validated-canary` é obrigatório e precisa resolver
  um lote desta operação com 1 a 5 merges, íntegro e não revertido;
- acima de 20 é sempre recusado;
- `--validated-canary` sempre é validado quando informado, mesmo com limite
  até 5.

O comando **não verifica o conteúdo do backup**. `--backup-ref` é uma
referência textual do operador; a conferência de que o backup existe e é
restaurável é um checkpoint humano da seção 8, não uma checagem automática.
`--label` e `--backup-ref` são registrados apenas no audit; a saída não os
reproduz.

### 6.2 Cap, canário e recusas da referência

O cap de cinco não é uma sugestão: sem referência a canário desta operação, o
planejamento inspeciona no máximo cinco pares. Para inspecionar de seis a
vinte, a referência precisa ser o `batch_uuid` de um lote aplicado por esta
mesma operação que:

- contenha de 1 a 5 operações de merge (1-5 merges);
- tenha todos os itens marcados com o identificador fixo desta operação;
- não tenha nenhum item revertido;
- continue íntegro (cada linha incorporada ainda aponta para a canônica).

Não liberam o cap: UUID inexistente, lote do backfill histórico de altas,
óbitos ou saídas espelhadas, lote de outra operação, lote vazio ou com zero
merges, lote com qualquer item revertido, payload malformado e lote desta
operação com mais de cinco merges. A referência é a **atestação explícita do
operador** de que conferiu o canário; não existe aprovação implícita por
existir qualquer lote no banco.

Lotes desta remediação também não elevam o cap do backfill histórico geral:
`count_prior_backfill_batches()` e `current_apply_cap()` ignoram os lotes
marcados com o identificador fixo desta operação. O cap histórico (50/100)
continua válido apenas para os cohorts do backfill geral.

A referência é reconferida **dentro da transação do lote**, depois dos locks
das internações do subconjunto: as linhas de operação do canário são travadas
em ordem de PK e permanecem travadas até o commit. Um rollback concorrente do
canário, portanto, ou já concluiu antes da reconferência (e o lote é
abortado), ou espera o commit do lote — ele não consegue concluir entre a
reconferência e a escrita. A validação anterior à transação é apenas a recusa
antecipada.

### 6.3 Recaptura, lock e pré-condições locais

Para cada par inspecionado o apply:

1. relê o estado local e recusa como `pair_changed` se a forma simples deixou
   de valer;
1. guarda uma assinatura estrutural do par e de **todos** os casos de suspeita
   ligados às duas linhas (campos, `updated_at`, `merged_into_id`,
   propriedade e estado dos casos);
1. recusa o par, sem abrir a fonte, quando existe trabalho equivalente
   `queued`/`running` para o mesmo paciente (`active_ingestion_run`):
   `admissions_only`, `full_sync` ou `full_admission_sync`;
1. abre uma única sessão exclusiva e lê a fonte para os pares restantes; um
   erro por candidato é `source_error`; uma falha sistêmica aborta a
   invocação inteira.

O `--limit` é de pares **inspecionados**: recusas consomem o orçamento e não
são repostas. Nenhum candidato adicional é incluído para compensar recusas.

A invocação é serializada pelo advisory lock específico desta operação;
contenção recusa imediatamente (`reason=source_lock_held`) sem abrir sessão.

### 6.4 Uma transação, locks e revalidação antes do primeiro merge

Depois das capturas, o apply abre **uma transação para todo o subconjunto
confirmado** e, antes de qualquer merge:

- trava todas as internações do subconjunto por PK e todos os casos de
  suspeita por PK, em ordem determinística;
- revalida a assinatura estrutural do par e dos casos;
- recalcula o grupo canônico do paciente/sistema/data local e exige exatamente
  as duas linhas originais — uma terceira linha canônica já visível na consulta
  para o mesmo paciente e data **aborta o lote**, não apenas alterações nos
  dois PKs;
- reaplica as exclusões de D1 (forma do par, caso aberto, pendência clínica
  ativa, singleton, alias e descendente merged);
- revalida a ausência de trabalho equivalente ativo já registrado;
- revalida a confirmação fresca: paciente, data local, unicidade do episódio,
  início/saída idênticos e TTL de dez minutos;
- relê o relógio e reconfere o TTL **imediatamente antes de cada merge**, não
  uma única vez para o lote inteiro: o tempo gasto nas revalidações e nos
  merges anteriores não pode expirar uma captura e ainda autorizar escrita.

As consultas de grupo e de trabalho ativo são pontuais (leitura no instante da
revalidação sob os locks), não um isolamento serializável contra escritores
concorrentes: os locks das duas internações não bloqueiam o INSERT de uma
terceira linha nem uma enqueue para o mesmo paciente. Uma terceira linha ou
uma enqueue criada/commitada depois da consulta pode não ser vista e não é
detectada por este lote. A janela exige os writers de internações, evidências,
casos e relações parados e drenados, e as enqueues coordenadas antes do apply
(seção 8); a revalidação é uma rede de segurança contra o que já estava
visível, não detecção universal de toda escrita concorrente.

O Playwright nunca espera com locks de linha: a sessão é encerrada antes de a
transação do lote começar. Qualquer divergência, expiração ou falha de um merge
reverte **o lote inteiro**, com zero merges, zero casos alterados e zero
audits. Não há rollback parcial nem "aplicar os que deram certo" depois da
captura.

### 6.5 Resultado honesto

Sucesso com pares recusados na captura é reportado como sucesso misto; o
subconjunto aplicado é o confirmado, e o número de recusas aparece na saída.
Zero elegíveis gera **zero operações e nenhum audit**, com um resultado
explícito de que nada foi aplicado (nunca um batch UUID fictício que pudesse
ser usado como canário):

```text
source capture: checked=1 confirmed=0 refused=1
capture reason=source_error count=1
stale-pair apply: operation=stale-admission-pair-remediation batch_uuid=none merges=0 refused=1
Nothing was mutated (no eligible pair was confirmed in this invocation).
```

Um lote aplicado informa o identificador fixo da operação, o `batch_uuid` e os
contadores:

```text
source capture: checked=2 confirmed=1 refused=1
capture reason=precision_or_period_mismatch count=1
stale-pair apply: operation=stale-admission-pair-remediation batch_uuid=00000000-0000-0000-0000-000000000000 merges=1 refused=1
```

Os UUIDs acima são ilustrativos; use sempre o `batch_uuid` real da saída. A
saída não contém prontuário, nome, identificador de paciente, chave de origem,
data individual de internação, texto clínico, conteúdo capturado ou texto bruto
de exceção.

Falhas do lote são sanitizadas e constantes:

```text
stale-pair apply: aborted=true reason=batch_precondition_failed
stale-pair apply: aborted=true reason=batch_failed
```

Em ambos os casos nada do lote foi commitado. Corrigir a causa (janela,
concorrência, sessão, TTL ou estado local) e repetir a invocação é o caminho;
não existe opção para forçar um lote parcial.

### 6.6 Audit e reversão do lote

Cada merge do lote cria um `AdmissionMergeOperation` dentro da mesma transação,
com as transições dos casos no payload existente `stale_cases`. O sub-payload
de procedência já existente `backfill` recebe, além de `batch_uuid` e
`item_order`:

- `operation`: identificador fixo `stale-admission-pair-remediation`;
- `label`: label do operador;
- `backup_ref`: referência do backup;
- `validated_canary`: UUID do canário, quando houve referência.

O payload permanece aninhado em `backfill`; **não** existe chave de nível
superior nova, e a iteração do registry de relações e a coleta/reversão de lote
em `backfill.py` continuam válidas. Labels e referências são textuais e não
devem conter dados de paciente.

A reversão usa os comandos existentes (seção 7):

```bash
uv run python manage.py rollback_admission_reconciliation --batch UUID
uv run python manage.py rollback_admission_reconciliation --operation UUID
```

A reversão por lote é all-or-nothing e inclui os casos concluídos; qualquer
mutação posterior incompatível recusa o lote inteiro. A reversão é destrutiva
para o estado aplicado e exige autorização operacional própria. Ela não é
executada automaticamente pelo comando de apply.

## 7. Auditoria e reversão do merge confirmado (RSDP-S3)

O merge confirmado é sempre registrado em um único `AdmissionMergeOperation`,
criado dentro da mesma transação do merge.

### 7.1 O que a auditoria registra

- o estado estrutural antes/depois das duas internações (`before_state`),
  sem identidade de paciente;
- o manifesto de relações do merge, com a disposição de cada relação do
  registry (repoint ou keep);
- a entrada existente `stale_cases` (disposição `keep-attached-to-merged-row`)
  pode trazer a seção versionada `case_transitions`, gravada na criação do
  audit e nunca editada depois:
  - `version`: versão do payload de transições (atualmente `2`);
  - `cases`: a fronteira auditada — todos os casos ligados a qualquer uma das
    duas linhas no momento do merge, inclusive os que já estavam resolvidos
    antes, cada um com `case_id`, `admission_id` de propriedade e o estado
    pós-merge (`resolved_at`, `resolution_reason`, `updated_at`);
  - `resolved`: para cada caso concluído pelo merge, `case_id` e o estado
    anterior (`resolved_at`, `resolution_reason`, `updated_at`).

A versão `1` (que registrava apenas os identificadores dos casos) não é
aceita pelo rollback: sem propriedade e estado gravados, a fronteira não pode
ser verificada e a reversão é recusada em vez de adivinhar o estado esperado.

Não há nova chave de relação no nível superior do manifesto e não há dado de
paciente, texto clínico, chave de origem ou prontuário no payload.

### 7.2 Conclusão dos casos do par

Com o opt-in da remediação, e somente quando o episódio canônico resultante
está fechado com saída válida, os casos ainda abertos ligados a **qualquer
uma das duas linhas** são resolvidos como `exit_confirmed` na mesma transação
do merge. A FK do caso (`admission_id`) é preservada, nenhum caso é apagado e
casos já resolvidos ficam intocados. Se o episódio canônico resultante não
estiver fechado, a operação é recusada de forma atômica antes de qualquer
mutação; nada é mesclado nem resolvido nesse caso.

### 7.3 Precondições de reversão e drift

Antes de reverter, o rollback trava as internações do par e os casos de
suspeita ligados a elas, e confere:

- as precondições já existentes do merge (campos, `merged_into`, relações
  transferidas, aliases e relações mantidas);
- a propriedade de cada caso registrado (o caso continua ligado à linha
  registrada do par), inclusive os já resolvidos antes do merge;
- o estado pós-operação de cada caso registrado (mesmos `resolved_at`,
  `resolution_reason` e `updated_at` gravados em `after`), inclusive os já
  resolvidos antes do merge;
- o conjunto de casos ligados às duas linhas do par (nada de caso novo,
  removido ou reparentado desde o merge).

Qualquer divergência recusa a reversão **inteira**, sem reversão parcial:
nem a internação é reaberta com o caso falsamente resolvido, nem o caso é
restaurado com o merge ainda aplicado. Quando a reversão é aceita, casos,
internações, aliases e relações são restaurados na mesma transação e o
timestamp `updated_at` original de cada caso é devolvido exatamente ao valor
registrado. Payloads antigos, sem a seção `case_transitions`, mantêm o
comportamento legado de reversão (inclusive a regra de aliases sobreviventes).

### 7.4 Comandos de reversão

```bash
uv run python manage.py rollback_admission_reconciliation --batch UUID
uv run python manage.py rollback_admission_reconciliation --operation UUID
```

- `--batch UUID` reverte o lote inteiro, em ordem inversa de aplicação, em uma
  única transação; se qualquer item (merge ou caso) não bater com o estado
  registrado, o lote inteiro permanece intacto, inclusive itens já revertidos
  dentro da transação abortada.
- `--operation UUID` reverte exatamente uma operação de merge (ou um evento de
  conciliação).
- A saída é agregada (`batch_uuid`, contadores e `kind`), sem identidade de
  paciente.

A reversão é destrutiva para o estado aplicado: executá-la sobre um lote real
exige a mesma autorização operacional, janela e backup conferido citados nas
seções anteriores. Nenhuma execução real é autorizada por este documento.

## 8. Protocolo operacional de execução (D7)

Esta seção descreve a ordem operacional. **Publicar a imagem não autoriza
executar.** Cada etapa numerada abaixo exige autorização própria e registro do
operador; o comando não faz deploy, não para/retoma serviços, não cria nem
confere backup e não se auto-invoca.

### 8.1 Publicar imagem imutável

1. Somente após os gates e o aceite da change, publicar a imagem imutável da
   release (tag exata, nunca `latest`) pelo pipeline de build.
1. No host, selecionar a versão pelo `.env` (`SIRHOSP_VERSION`) e baixar a
   imagem. Não copiar arquivos de código avulsos para dentro de containers de
   produção nem executar o comando a partir de uma cópia ad hoc.
1. Validar a configuração sem imprimir a configuração renderizada (ela contém
   credenciais):

```bash
docker compose --env-file .env -f compose.hospital.yml config --quiet
docker compose --env-file .env -f compose.hospital.yml pull
```

### 8.2 Autorizar a janela, conferir o backup e pausar/drenar writers

1. Registrar autorização separada da janela de manutenção (início, fim,
   responsável e escopo). Deploy e execução são autorizações distintas.
1. Conferir que o backup pré-apply existe e é restaurável, pelo procedimento de
   banco vigente. O `--backup-ref` do comando é apenas a referência registrada;
   o comando **não** cria, verifica nem restaura backup.
1. Parar primeiro o orquestrador de censo e o worker de sumários, para não
   enfileirar novos ciclos nem iniciar sumários durante a janela:

```bash
docker compose --env-file .env -f compose.hospital.yml \
  stop census_orchestrator summary_worker
```

1. Drenar a fila de ingestão antes de parar os workers. Confira que não há
   runs `queued`/`running`; se houver, aguarde o worker processar ou trate a
   run conforme o procedimento operacional antes de prosseguir:

```bash
docker compose --env-file .env -f compose.hospital.yml exec -T db \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
  "SELECT status, count(*) FROM ingestion_ingestionrun GROUP BY status;"'
```

1. Com a fila drenada, parar os workers que escrevem internações, evidências,
   casos ou relações:

```bash
docker compose --env-file .env -f compose.hospital.yml stop persistent_worker
```

Se a topologia em uso for a clássica (`compose.yml` + `compose.prod.yml`),
parar também o serviço `worker`. Não iniciar `up` completo: a topologia
hospitalar usa a rede externa e serviços que devem permanecer como estão.

1. O browser e o perfil da operação são exclusivos
   (`stale-pair-confirmation`), vivem no serviço Playwright-capable do Compose
   e são encerrados ao fim de cada invocação. Execute o comando one-shot no
   serviço `historical_recovery` com o perfil `recovery`, que herda a imagem
   imutável, o tmpfs/`shm` e o ambiente do Compose sem expor credenciais:

```bash
docker compose --env-file .env -f compose.hospital.yml \
  --profile recovery run --rm historical_recovery \
  uv run --no-sync python manage.py remediate_stale_admission_pairs --help
```

Não use `docker compose config` para inspecionar credenciais, não copie o
`.env` para logs e não inclua cookies, HTML, prontuários ou conteúdo clínico
em evidências.

1. Uma enqueue já registrada (`queued`/`running`) para o mesmo paciente no
   instante da revalidação sob locks é detectada (`active_ingestion_run`) e
   aborta o lote inteiro. A consulta é pontual: uma enqueue criada depois dela
   não é bloqueada pelos locks das duas internações e pode não ser vista pelo
   lote. Essa revalidação é uma rede de segurança contra o estado já visível,
   não detecção universal; por isso é obrigatório parar e drenar todos os
   writers e coordenar as enqueues antes de iniciar o apply.

### 8.3 Planejar e conferir antes de autorizar o canário

1. Rodar o planejamento local no serviço one-shot e registrar os contadores:

```bash
docker compose --env-file .env -f compose.hospital.yml \
  --profile recovery run --rm historical_recovery \
  uv run --no-sync python manage.py remediate_stale_admission_pairs \
  --dry-run --limit 20
```

1. Rodar a conferência limitada na fonte para os pares do canário, registrando
   motivos e duração. Não relaxar completude, identidade, período ou TTL para
   obter mais merges:

```bash
docker compose --env-file .env -f compose.hospital.yml \
  --profile recovery run --rm historical_recovery \
  uv run --no-sync python manage.py remediate_stale_admission_pairs \
  --confirm-source --limit 5
```

1. Conferir `eligible`, `excluded`, `truncated`, os motivos de recusa e o tempo
   da invocação para dimensionar o lote. Não assumir que os 122 casos
   observados na investigação serão elegíveis: o cohort é recalculado e
   inclui pares que a fonte pode recusar.

### 8.4 Autorizar o canário de até cinco

1. Registrar a autorização específica do canário (limite, label, backup-ref e
   responsável).
1. Executar o apply do canário no serviço one-shot:

```bash
docker compose --env-file .env -f compose.hospital.yml \
  --profile recovery run --rm historical_recovery \
  uv run --no-sync python manage.py remediate_stale_admission_pairs \
  --apply --limit 5 \
  --label "rsdp-canario-AAAA-MM-DD" \
  --backup-ref "bkp-identificador-do-backup" \
  --maintenance-confirmed
```

1. Guardar o `batch_uuid` da saída e conferir, no ambiente autorizado:

- unicidade canônica: a linha incorporada está marcada (`merged_into`) e não
  aparece nas listagens clínicas; a canônica está fechada;
- conservação das relações: eventos, aliases e demais vínculos do par seguem
  na canônica, com os casos mantendo sua FK;
- encerramento dos casos: os casos abertos do par estão `exit_confirmed`, sem
  caso novo ou removido;
- audit reversível: o lote tem itens com `operation`, `batch_uuid`,
  `item_order`, `label` e `backup_ref`, e a reversão por lote continua
  disponível.

Consulta estrutural de apoio (sem identidade de paciente; use o UUID real):

```sql
SELECT operation_uuid, canonical_admission_id, merged_admission_id, rolled_back_at
FROM patients_admissionmergeoperation
WHERE relation_manifest #>> '{backfill,batch_uuid}' = 'UUID-DO-LOTE';
```

1. Não prometer "canário global verde": a operação cobre apenas o cohort
   simples desta change e existem outros backlogs independentes. Se qualquer
   verificação do canário falhar, parar e tratar como incidente; não ampliar o
   lote e não "compensar" recusas.

### 8.5 Autorizar lotes posteriores de até vinte, com checkpoint

1. Registrar o UUID do lote de canário validado. A referência é uma atestação
   explícita do operador; não é inferida pelo comando.
1. Para cada lote posterior, autorizar separadamente e repetir o planejamento
   e a conferência limitada. Cada apply recaptura sua própria evidência; a
   conferência anterior não vale como autorização.
1. Executar no máximo vinte pares inspecionados por lote, com pausa e
   checkpoint entre lotes:

```bash
docker compose --env-file .env -f compose.hospital.yml \
  --profile recovery run --rm historical_recovery \
  uv run --no-sync python manage.py remediate_stale_admission_pairs \
  --apply --limit 20 \
  --label "rsdp-lote-AAAA-MM-DD-01" \
  --backup-ref "bkp-identificador-do-backup" \
  --maintenance-confirmed \
  --validated-canary "UUID-DO-LOTE-CANARIO"
```

1. Entre lotes, conferir os contadores, a fila ativa e o audit; qualquer
   divergência interrompe a sequência. Não encadear lotes automaticamente e
   não reaproveitar o UUID do canário para justificar um lote já revertido ou
   com drift.

### 8.6 Verificar a redução da fila ativa

1. O banco não expõe um recorte pronto de "caso aberto do cohort simples":
   a consulta abaixo conta **todos** os casos abertos (total global, incluindo
   grupos excluídos e outros cohorts) e serve apenas como contexto, não como
   medida da operação:

```sql
SELECT count(*) AS open_cases_global FROM patients_staleadmissioncase WHERE resolved_at IS NULL;
```

1. A medida verificável desta operação é por lote: os merges aplicados e ainda
   não revertidos, agrupados pelo `batch_uuid` registrado no payload de
   procedência. Compare com o `eligible`/`excluded` do planejamento e com os
   `merges` reportados na saída de cada apply:

```sql
SELECT relation_manifest -> 'backfill' ->> 'batch_uuid' AS batch_uuid,
       count(*) AS applied_merges
FROM patients_admissionmergeoperation
WHERE relation_manifest -> 'backfill' ->> 'operation' = 'stale-admission-pair-remediation'
  AND rolled_back_at IS NULL
GROUP BY 1
ORDER BY 1;
```

A variação do total global não é atribuível apenas a esta operação: outros
cohorts e grupos excluídos também podem mudar no intervalo. Para o cohort
simples, use `eligible`/`excluded` do planejamento (`--dry-run`) antes e depois
e os merges por lote acima.

1. Os grupos excluídos (triplas, singleton, alias, descendente merged,
   pendência ativa) devem continuar com seus casos abertos e seus vínculos
   intactos. O plano mostra os motivos; a conferência não deve "consertar"
   esses grupos.
1. Não prometer que o backlog global ou o alarme de saúde fique verde: outros
   backlogs e cohorts independentes permanecem fora desta operação. A
   verificação é sobre a fila ativa deste cohort e sobre os lotes registrados.

### 8.7 Retomar writers e tratar sumários depois

1. Retomar apenas os serviços pausados, na ordem inversa, e conferir a saúde e
   os novos ciclos:

```bash
docker compose --env-file .env -f compose.hospital.yml \
  start persistent_worker summary_worker census_orchestrator
```

1. Sumários e refresh são operação posterior e separadamente autorizada.
   Nenhum sumário, follow-up ou refresh é iniciado dentro do lote de merge.
1. Registrar no evidence pack: autorização da janela, referência e
   restaurabilidade do backup, `batch_uuid` de cada lote, UUID do canário
   validado, contadores antes/depois da fila ativa, grupos excluídos
   preservados e eventuais recusas.

### 8.8 O que foi provado em fixtures e o que só o operador confere

A verificação de desenvolvimento prova, com dados sintéticos: os gates do
comando, a recaptura, a revalidação sob locks, a atomicidade do lote, o audit,
a reversão pelos comandos existentes e a recusa de caps/canários inválidos.
Não é possível provar em fixtures a unicidade canônica dos dados reais, a
conservação real de todas as relações clínicas, a restaurabilidade do backup
real nem a redução real da fila. Essas conferências pertencem ao operador, na
janela autorizada, e devem ser registradas — nunca presumidas.

## 9. Verificação

Gates oficiais em container, com banco isolado e dados sintéticos:

```bash
./scripts/test-in-container.sh check
./scripts/test-in-container.sh unit
./scripts/test-in-container.sh integration
./scripts/test-in-container.sh lint
./scripts/test-in-container.sh typecheck
```

Testes específicos desta entrega:

- `tests/unit/test_stale_pair_remediation_planning.py` (planejamento local);
- `tests/unit/test_stale_pair_confirmation_decision.py` (decisão pura do par);
- `tests/unit/test_stale_pair_source_confirmation.py` (provedor one-shot,
  completude, identidade, taxonomia de falhas e cleanup);
- `tests/unit/test_stale_pair_listing_structure_dom.py` (leitura estrutural,
  parser de linhas e classificador de completude reais sobre uma listagem
  sintética renderizada em Chromium headless local; sem comando e sem
  provedor);
- `tests/integration/test_remediate_stale_admission_pairs_command.py`
  (planejamento, conferência pelo comando real e cadeia ponta a ponta sobre
  DOM renderizado);
- `tests/unit/test_stale_pair_merge_confirmation.py` (ponte pura entre a
  captura confirmada de RSDP-S2 e o contrato de merge, sem Playwright);
- `tests/integration/test_stale_pair_case_merge.py` (merge opt-in nos dois
  sentidos do par, payload de transições sob `stale_cases`, casos já
  resolvidos, ausência de opt-in e falha injetada com zero mutações);
- `tests/integration/test_stale_pair_case_rollback.py` (restauração de casos e
  internações, recusa por caso novo/removido/reparentado/alterado, payload
  legado, comando real de rollback por lote e falha de item sem reversão
  parcial);
- `tests/integration/test_stale_pair_case_remediation_flow.py` (cadeia
  confirmação de RSDP-S2 → merge real → auditoria → reversão real nos dois
  sentidos, com conservação de vínculos e conclusão dos casos);
- `tests/integration/test_stale_pair_apply.py` (CLI real de apply: autorização
  antes de fonte/escrita, caps 5/6/20/21, recusas de canário inexistente,
  histórico, de outra operação, vazio e revertido, recaptura, lote misto,
  audit, reversão por lote e por operação, privacidade e cohorts excluídos);
- `tests/integration/test_stale_pair_apply_revalidation.py` (TTL vencido,
  estado concorrente alterado, terceiro canônico inserido, trabalho ativo,
  falha no segundo merge e trabalho equivalente antes da captura);
- `tests/unit/test_admission_reconciliation_backfill.py` (regressão dos caps
  históricos e prova de que lotes desta remediação não elevam o cap geral).

A verificação de runtime usa o comando Django real contra banco de teste
sintético e compara o estado estrutural antes e depois; a mesma comparação
recusa qualquer escrita. A conferência é coberta em três camadas, todas com
dados sintéticos e sem portal real:

- testes de comando com doubles de sessão e um `frame_pol` roteirizado, que
  devolve payload estrutural e linhas pré-montados para cada cenário de
  decisão;
- teste estrutural em Chromium headless local sobre HTML sintético, que
  executa o JavaScript de completude, o parser de linhas e o classificador
  reais sem passar pelo comando ou pelo provedor;
- verificação integrada ponta a ponta no mesmo arquivo de integração: comando
  real, provedor real (`StalePairSourceConfirmationProvider` e
  `StalePairSourceReader`), ações de navegação e leitura estrutural reais e
  Chromium headless local sobre DOM sintético em memória, substituindo apenas
  `PlaywrightSessionHandle`, `RealHandleBridge` e `resolve_source_credentials`.
  Um par é confirmado e outro é recusado por motivo que decorre do DOM
  renderizado (listagem com segunda página), com a sessão encerrada uma única
  vez em cada cenário.

O apply é verificado com o comando real, banco sintético e apenas a fronteira
de sessão de RSDP-S2 substituída; a falha do segundo merge é injetada no seam
privado do merge e prova a reversão integral do primeiro item. Nenhuma
verificação usa produção, portal real, credenciais reais ou dados de paciente.

## 10. Limites e autorizações pendentes

- O código, os testes e este runbook estão prontos para revisão; **nenhuma
  execução real** foi feita pelo workflow de implementação.
- Deploy, janela, backup/restaurabilidade, pause/drain, execução do canário e
  lotes posteriores são autorizações operacionais separadas, registradas no
  evidence pack; o comando não automatiza nenhuma delas.
- O comando não verifica o conteúdo do backup, não para/retoma serviços e não
  executa rollback automaticamente.
- A existência do modo de conferência não autoriza consultar pares reais;
  executar `--confirm-source` em produção exige autorização própria.
- Publicar a ferramenta não autoriza alterar nenhum par, e a conferência nunca
  deve ser apresentada como aprovação de merge.
- Não prometer canário global verde, redução de todo o backlog ou atualização
  de sumários: o escopo é o cohort simples e os lotes registrados.
