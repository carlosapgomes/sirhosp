# Remediação de Pares Simples de Internação Duplicada — Runbook Operacional

> **Status: PARCIAL — planejamento local (RSDP-S1), conferência na fonte
> (RSDP-S2) e operação de domínio reversível (RSDP-S3). Aplicação continua
> indisponível.**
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
>   sintético e ainda sem caminho de apply liberado na CLI.
>
> A aplicação (`--apply`), o canário, a janela de manutenção e o backup
> conferido **não estão disponíveis** nesta entrega. O comando de reversão
> (`rollback_admission_reconciliation --batch UUID`) já existe e é a
> ferramenta de rollback da operação, mas não há lote aplicado por esta
> entrega e sua execução sobre dados reais exige autorização própria. Nenhum
> exemplo deste documento autoriza execução sobre dados reais: leitura
> autenticada na fonte, aplicação e reversão exigem autorizações
> operacionais separadas e não são cobertas por esta entrega.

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
- `--apply` e `--confirm-source` não fazem parte deste modo: `--apply` é
  recusado antes de qualquer efeito e `--confirm-source` seleciona o modo da
  seção 4.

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
- `--apply` continua indisponível e é recusado antes de login e de escrita;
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

**Concorrência.** As invocações deste modo são serializadas por um advisory
lock PostgreSQL próprio. Se outra invocação já detém o lock, a execução é
recusada imediatamente, sem espera indefinida e sem abrir sessão na fonte:

```text
source confirmation: result=refused reason=source_lock_held (another invocation already holds the operation lock; no source access was attempted.)
```

Repetir mais tarde é a ação esperada; não existe opção para forçar a execução
concorrente.

**Falhas.** Erros de fonte por candidato (tempo esgotado, navegação
interrompida) recusam apenas aquele candidato, contado como `source_error`, sem
mutação e sem repasse. Falhas sistêmicas — bootstrap/login, sessão perdida ou
contrato de completude inutilizável — abortam a invocação inteira:

```text
source confirmation: aborted=true reason=source_session_failed
```

Nesse caso nenhum contador parcial é tratado como conferência válida: corrigir
sessão/credenciais e repetir a invocação é o único caminho. Mensagens são
constantes e sanitizadas; nenhum texto bruto de exceção é exposto.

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

## 6. Auditoria e reversão do merge confirmado (RSDP-S3)

O merge confirmado é sempre registrado em um único `AdmissionMergeOperation`,
criado dentro da mesma transação do merge. Este slice não libera apply: ele
entrega a operação de domínio completa e reversível que o apply de RSDP-S4
reutilizará.

### 6.1 O que a auditoria registra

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

### 6.2 Conclusão dos casos do par

Com o opt-in da remediação, e somente quando o episódio canônico resultante
está fechado com saída válida, os casos ainda abertos ligados a **qualquer
uma das duas linhas** são resolvidos como `exit_confirmed` na mesma transação
do merge. A FK do caso (`admission_id`) é preservada, nenhum caso é apagado e
casos já resolvidos ficam intocados. Se o episódio canônico resultante não
estiver fechado, a operação é recusada de forma atômica antes de qualquer
mutação; nada é mesclado nem resolvido nesse caso.

### 6.3 Precondições de reversão e drift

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

### 6.4 Comando de reversão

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

## 7. Verificação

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
  sentidos, com conservação de vínculos e conclusão dos casos).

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

A cobertura inclui também `--limit 21` sobre 20 grupos recusados anteriores no
planejamento, o alias da própria linha de maior PK, a listagem paginada que
parece única, o total divergente, a linha ignorada pelo parser, a tabela
truncada, a captura vazia, o paciente divergente, o período divergente, a
captura expirada, o erro de fonte sanitizado, o aborto sistêmico e a contenção
do lock. Nunca usar produção ou dados reais como verificação de
desenvolvimento, nem gravar dados de pacientes em logs, traces ou relatórios.

## 8. Limites e autorizações pendentes

Aplicação, canário, janela de manutenção e backup verificado **não fazem
parte desta entrega**. A operação de domínio reversível de RSDP-S3 foi
verificada apenas em banco de teste sintético; o comando de reversão existe,
mas não há lote aplicado por esta operação. A existência do modo de
conferência também não autoriza consultar pares reais: executar
`--confirm-source` sobre dados de produção exige autorização operacional
própria, com escopo e janela registrados. Publicar a ferramenta não autoriza
alterar nenhum par, e a conferência nunca deve ser apresentada como aprovação
de merge.
