# Design

## Context

Ver a motivação e os limites em [proposal.md](proposal.md). A inspeção de
05/12/2026 foi agregada e read-only, na imagem rc.51; os quatro módulos
centrais comparados por hash coincidiam com o checkout. Não houve captura
fresca do portal nem autorização para aplicar merges.

Pontos concretos do código:

- `queue_admissions_only_run` recebe prontuário, não o par suspeito.
  O worker persiste a lista inteira, permite itens ambíguos sem falhar a
  run e dispara follow-ups. Não é um provedor read-only de confirmação.
- `evaluate_and_enqueue_stale_admission_cases` classifica sucesso da run
  com a linha ainda aberta como `conclusive_no_exit`, sem prova do episódio.
- `resolve_admission_identity` prioriza chave/alias. A consolidação legada
  em `services.py` separa abertos e fechados: não elimina esse par misto.
- O cohort de duplicatas de `backfill.py` e o canary usam `updated_at` da
  fechada como proxy de frescor. Os 126 casos com gêmeas não passam nesse
  filtro; o timestamp também pode mudar por enriquecimento de setor/leito.
- `merge_admissions` já preserva o menor PK, registry de relações, aliases
  e audit reversível. `stale_cases` é KEEP; seus casos ficam ligados à linha
  incorporada e o sweep não os resolve automaticamente.
- `read_admissions_rows` lê as linhas renderizadas e ignora algumas linhas
  inválidas. Uma lista retornada, isoladamente, não prova completude nem
  unicidade de episódio em uma tabela paginada.

## Goals / Non-Goals

**Goals:** prover uma operação pequena, limitada e reproduzível para o
cohort simples; separar leitura de fonte de persistência; preservar relações
clínicas e restaurar também os casos no rollback.

**Non-Goals:** não corrigir o matching geral ou o significado global de
`conclusive_no_exit`; não mudar a política clínica de fechamento; não
transformar a remediação em job periódico ou framework de backfill.

## Decisions

### D1 — Cohort específico, recalculado e limitado antes de ler a fonte

Descobrir grupos de internações canônicas por paciente, sistema de origem e
data local de admissão (`America/Bahia`). Só considerar grupos com exatamente
duas linhas, uma aberta e uma fechada, com `admission_date` não nulo e
idêntico nas duas, saída fechada válida e pelo menos um caso aberto ligado
a uma delas. Data local igual sem início idêntico não basta.

Excluir do apply: três ou mais linhas no grupo; outra relação singleton
incompatível segundo o registry; aliases conflitantes; descendentes merged
que tornem a fronteira de rollback insegura; e pendências clínicas `active`
em qualquer linha. A última exclusão evita que esta primeira operação
finalize pendências clínicas cujas revisões exigiriam reversão adicional.
Não mudar o fluxo normal de pendências para contornar a exclusão.

Ordenar deterministicamente pelo menor PK do par. `--limit` limita os
**pares inspecionados**, não só os merges bem-sucedidos; candidatos recusados
não são repostos ilimitadamente. Os 122 observados não são uma allowlist
imutável ou garantia de elegibilidade. Não selecionar outros cohorts do
backfill misto como fallback.

Alternativas rejeitadas: apagar a aberta; copiar a saída por SQL; remover o
filtro de frescor do backfill geral. Todas dispensariam confirmação ou
ampliariam o escopo além da remediação autorizável.

### D2 — Comando dedicado e modos explícitos

Adicionar `uv run python manage.py remediate_stale_admission_pairs`:

| Modo                                                                     | Comportamento                                                    |
| ------------------------------------------------------------------------ | ---------------------------------------------------------------- |
| Default / `--dry-run`                                                    | Planeja no banco, sem escrita nem login na fonte                 |
| `--confirm-source --limit N`                                             | Confere até N pares na fonte, sem escrita no banco               |
| `--apply --limit N --label ... --backup-ref ... --maintenance-confirmed` | Captura novamente a fonte e aplica apenas o subconjunto elegível |

`--dry-run` explícito não combina com os outros modos; `--confirm-source`
não combina com `--apply`. Limit positivo é obrigatório nos modos que
acessam a fonte; nunca maior que vinte. Sem `--validated-canary UUID`, apply
aceita no máximo cinco pares. Para mais de cinco, a referência deve ser a um
lote desta operação com 1–5 merges, íntegro e não revertido, e representa
atestação explícita do operador de que conferiu o canário. Ter um lote
histórico qualquer não aumenta o limite. Reciprocamente, lotes desta
remediação não devem aumentar o cap do backfill histórico geral; distinguir
a origem no payload e preservar a contagem anterior para seus callers.

Validar argumentos, backup-ref/label não vazios e canário antes de login ou
escrita. O comando não verifica o conteúdo do backup: isso é checkpoint
humano do runbook. Labels/referências não devem carregar PHI; sua saída não
os reproduz indiscriminadamente. Output: contadores por código constante de
motivo, UUIDs de lote/operação e resultado; sem prontuários, IDs de pacientes,
chaves de origem, datas individuais de internação ou conteúdo capturado.

### D3 — Confirmação fresca, completa e sem writer

Adicionar provedor one-shot no conector de ingestão, reutilizando
`PlaywrightSessionHandle`, bootstrap, bridge e parsing operacional. Não
instanciar o management command do worker nem chamar seus métodos privados.
O perfil/browser da operação deve ser exclusivo e isolado dos workers.
Login, consulta e cleanup ficam fora de qualquer transação clínica.

A leitura retorna somente em memória: identidade conferida do paciente,
completude da listagem, episódios normalizados e instante real de captura.
Não chamar `persist_admissions_snapshot`, criar `IngestionRun`, executar
fallback de Atendimentos, enriquecer setor/leito ou enfileirar jobs. Não
produzir screenshots, traces, PDFs, dumps de HTML ou JSON de pacientes.
Leituras autenticadas podem gerar logs de acesso no sistema fonte; não são
escritas clínicas por este comando.

Para provar completude, verificar a identidade exibida e a estrutura da
tabela, incluindo total/paginação quando presente. Nesta primeira versão,
tabela com páginas adicionais ou sem comprovação de que todas as linhas
foram consideradas é recusada; não implementar navegação genérica de
paginação. Linha de admissão relevante ignorada pelo parser, tabela
truncada, formato inesperado ou identidade não conferível invalida a
confirmação. Testar esses casos com DOM sintético.

Filtrar episódios pela data local do par só **depois** dessa validação.
Exigir exatamente um episódio nessa data, com início e saída explícitos,
normalizados pelo contrato já usado para o espelho. Para esta operação
restrita, ambos devem coincidir com o início comum e a saída local fechada;
se a granularidade disponível não sustentar essa comparação, recusar
`precision_or_period_mismatch`, sem inventar hora nem sobrescrever um valor
mais preciso. Episódios de outras datas não autorizam o par.

Cada captura só vale para a mesma invocação, paciente e data. Expira em dez
minutos, verificados imediatamente antes da escrita; instante futuro ou
anterior à inspeção local invalida a evidência. Uma conferência prévia não é
arquivo de autorização reutilizável: apply sempre recaptura. A política é
mais restritiva que o merge genérico e não altera a elegibilidade de outros
consumidores de `AdmissionSourceConfirmation`.

Alternativa rejeitada: rodar `admissions_only` e usar seu status ou o
`updated_at` resultante como atestado de fonte. Isso mistura observação com
persistência e não demonstra qual episódio foi conferido.

### D4 — Falhas, concorrência e fronteira atômica

Um advisory lock PostgreSQL específico serializa invocações desta operação
que acessam a fonte; contenção recusa sem aguardar indefinidamente. Ele não
substitui coordenação com writers existentes. Exigir janela de manutenção
atestada pelo operador para apply: orquestrador, workers e jobs que alterem
internações, evidências, casos ou relações devem estar parados/drenados.
Não parar/reiniciar processos automaticamente no comando.

Antes da captura, guardar uma assinatura estrutural do par e dos casos.
Runs equivalentes ainda queued/running impedem apply desse par. Erros de
fonte por candidato deixam-no sem mutação, com motivo sanitizado; falha de
bootstrap/sessão ou contrato sistêmico aborta a invocação. Não incluir
candidatos adicionais para compensar recusas.

Após as capturas, abrir uma transação para todo o subconjunto elegível;
travar internações por PK e casos por PK em ordem determinística. Revalidar
cohort, assinatura, relações, ausência de trabalho concorrente e validade da
confirmação sob os locks, antes de qualquer merge. Alteração concorrente,
expiração ou falha de um merge reverte o lote inteiro. Não manter locks de
linhas enquanto Playwright espera pela fonte.

A aplicação chama o merge existente, com confirmação já validada, e usa o
contexto de lote `backfill_batch_payload` para registrar `batch_uuid`, ordem,
identificador fixo desta operação, label, backup-ref e eventual referência
ao canário. O audit é criado apenas dentro da transação de apply, não na
conferência read-only. Zero elegíveis gera zero operações e nenhum falso
canário validável. O runbook deve distinguir recusas, sucesso vazio e lote
aplicado; não prometer progresso quando todos foram recusados.

### D5 — Casos concluídos no mesmo audit do merge, por opt-in

Adicionar integração explícita/opt-in ao merge para esta remediação,
preservando o comportamento default dos outros callers. Depois de confirmar
que a canônica resultante está fechada, resolver os casos ainda abertos
ligados a **qualquer uma das duas linhas** como `exit_confirmed`, sem mudar
`admission_id` e sem apagar o caso. Casos já resolvidos ficam intocados.
Isso funciona tanto quando a linha aberta é a mais antiga quanto quando é a
incorporada; não depender de um sweep posterior para completar a operação.

Estender a entrada existente `stale_cases` do `relation_manifest` com uma
seção opcional de transições, versionada, contendo IDs estruturais e os
valores antes/depois dos casos alterados (`resolved_at`,
`resolution_reason`, `updated_at`, e a fronteira restante necessária para
verificar drift). Não criar uma nova chave de relação no nível superior,
que quebraria a iteração pelo registry. O payload deve existir na criação
do audit, não ser anexado depois a uma operação já registrada.

A FK KEEP continua preservada. Não atualizar timestamps de internação para
simular captura; o horário da confirmação continua sendo o observado pelo
provedor. Não adicionar nova razão de resolução, tabela ou migração.

### D6 — Rollback completo e compatível

Estender `rollback_admission_merge` para reconhecer o payload opcional de
transições de casos. Antes de reverter, travar e conferir todos os casos
registrados, inclusive propriedade e fronteira pós-operação; novos casos ou
mudança incompatível nas linhas do par impedem a reversão. Restaurar os
casos e as internações/relações na mesma transação. Payloads antigos sem a
seção mantêm o comportamento legado.

Reutilizar `rollback_admission_reconciliation --batch UUID` e o
agrupamento atual de operações. Uma falha em qualquer item deve deixar todo
o lote intacto; nunca deixar merge revertido com caso falsamente resolvido.
Não mudar a regra de aliases sobreviventes do rollback existente, retenção
de audit ou o tratamento genérico de relações KEEP.

Alternativa rejeitada: corrigir casos com um segundo comando ou SQL após o
merge. Isso criaria uma janela inconsistente e um rollback incompleto.

### D7 — Execução e evidência fora do desenvolvimento

Documentar em `docs/operations/stale-admission-pair-remediation.md` a ordem:

1. Publicar imagem imutável com a ferramenta após gates e aceite. Não
   executar o código por cópia ad hoc para dentro de container de produção.
2. Autorizar separadamente a janela, conferir backup/restaurabilidade e
   pausar/drenar writers. Configurar browser/profile exclusivo no serviço
   Playwright-capable do Compose, sem expor credenciais.
3. Executar planejamento e conferência limitada. Conferir motivos e duração
   para dimensionar o lote; não relaxar completude ou TTL para obter merges.
4. Autorizar canário de até cinco, conferir unicidade canônica, conservação
   das relações, encerramento dos casos e audit com possibilidade de
   rollback. Não assumir que 122 serão elegíveis.
5. Registrar o UUID validado; autorizar separadamente lotes de até vinte,
   com pausa e checkpoint entre eles. Cada apply recaptura sua evidência.
6. Verificar redução da fila **ativa**, sem apagamento de históricos, e
   preservar os grupos excluídos. Não prometer canary global verde: há
   outros backlogs independentes.
7. Retomar os writers que foram pausados, conferir novos ciclos e tratar
   atualização de sumários como operação posterior, nunca dentro do merge.

A implementação e seus gates usam exclusivamente dados sintéticos. A
conferência de dados reais fica no ambiente autorizado de produção, sem
transferi-los para prompts, ferramentas de desenvolvimento ou evidências.

## Risks / Trade-offs

- Listagem incompleta pode simular unicidade → recusar paginação e ausência
  de prova de completude, mesmo que reduza o número remediável.
- Confirmação lenta expira antes do lote → limite pequeno, TTL conferido e
  possibilidade de reduzir N; nunca ignorar expiração.
- Writers que não participam do advisory lock → janela de manutenção mais
  revalidação sob locks; qualquer drift detectado reverte o lote.
- Colisão de relação singleton, pendência ativa ou grupo complexo → excluir
  com motivo explícito, sem ampliar esta change para conserto adjacente.
- Reversão após novos writes pode ser insegura → recusa integral e backup
  identificado; não prometer rollback irrestrito.
- Campo `updated_at` não é evidência de origem → timestamp de captura
  independente e assinatura local, sem relaxar o backfill legado.

## Migration Plan

Sem migração de schema ou de dados. O payload novo é aditivo e opt-in;
operações antigas continuam legíveis/reversíveis segundo seu contrato.
Publicar código e runbook antes de qualquer autorização de apply. Se a
implementação exigir persistência nova ou relaxamento de contrato de
identidade, retornar `NEEDS_HUMAN_DECISION`, não adaptar silenciosamente.
