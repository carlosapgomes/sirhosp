# Remediação de Pares Simples de Internação Duplicada — Runbook Operacional

> **Status: PARCIAL — apenas planejamento local (RSDP-S1).**
>
> Esta entrega contém somente o modo local e read-only do comando
> `remediate_stale_admission_pairs`: ele identifica e conta os pares simples
> do cohort de remediação, sem login, escrita ou jobs. Conferência na fonte e
> aplicação (`--confirm-source`, `--apply`) **não estão disponíveis** nesta
> entrega; qualquer operação sobre dados reais continua exigindo autorização
> separada e não é coberta por este documento.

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

## 4. Garantias desta entrega

- nenhum login, sessão Playwright, requisição ou login no sistema fonte;
- nenhuma escrita: internações, pacientes, casos de suspeita, pendências,
  relações, aliases, auditoria de merge e eventos de conciliação permanecem
  intactos;
- nenhuma fila, job, follow-up ou sumário é criado ou enfileirado;
- nenhuma alteração de frescor, `discharge_date`, `updated_at` ou estado de
  caso;
- a saída não contém nome de paciente, prontuário, chave de origem, data
  individual de internação nem conteúdo clínico;
- `--apply` e `--confirm-source` não existem neste comando: qualquer uso falha
  no parsing de argumentos, antes de qualquer acesso ao banco ou à fonte.

## 5. Verificação

Gates oficiais em container, com banco isolado e dados sintéticos:

```bash
./scripts/test-in-container.sh check
./scripts/test-in-container.sh unit
./scripts/test-in-container.sh lint
./scripts/test-in-container.sh typecheck
```

Testes específicos desta entrega:

- `tests/unit/test_stale_pair_remediation_planning.py`;
- `tests/integration/test_remediate_stale_admission_pairs_command.py`.

A verificação de runtime usa o comando Django real contra banco de teste
sintético e compara o estado estrutural antes e depois; a mesma comparação
recusa qualquer escrita. Ela cobre também `--limit 21` sobre 20 grupos recusados
anteriores, provando que o par elegível posterior é contabilizado, e o alias da
própria linha de maior PK, provando que ele não gera `alias_conflict`. Nunca
usar produção ou dados reais como verificação de desenvolvimento, nem gravar
dados de pacientes em logs, traces ou relatórios.

## 6. Limites e autorizações pendentes

Conferência na fonte, aplicação, canário, janela de manutenção, backup
verificado e rollback **não fazem parte desta entrega**. Publicar a ferramenta
não autoriza consultar nem alterar pares reais: essas etapas exigem decisão e
autorização operacional separadas, com escopo próprio.
