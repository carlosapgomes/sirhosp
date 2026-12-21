# Tasks

RSDP-S1 aceito após execução autorizada de `/slice-loop`, uma correção e
review final sem P0/P1/P2. RSDP-S2–S4 continuam propostos e não executados.
Referências canônicas: [proposal.md](proposal.md), [design.md](design.md),
os três deltas em `specs/` e `AGENTS.md`. Contratos fresh em `slices/`;
a decomposição não modifica as decisões de produto/design.

| Ordem | Slice                                                 | Entrega verificável                        | Dependência   |
| ----- | ----------------------------------------------------- | ------------------------------------------ | ------------- |
| 1     | [RSDP-S1](slices/slice-001-planejamento-local.md)     | CLI local read-only                        | Nenhuma       |
| 2     | [RSDP-S2](slices/slice-002-confirmacao-fonte.md)      | CLI de confirmação sem persistência        | S1 aceito     |
| 3     | [RSDP-S3](slices/slice-003-merge-casos-reversivel.md) | Merge opt-in e reversão dos casos no banco | S2 aceito     |
| 4     | [RSDP-S4](slices/slice-004-apply-limitado.md)         | Apply por lote limitado e reversível       | S1–S3 aceitos |

S1–S3 mantêm apply da nova CLI indisponível/recusado até S4. S3 entrega a
capacidade transacional verificada de fonte sintética a merge/audit/rollback;
S4 integra sua exposição operacional com as proteções de lote. Cada grupo
inclui seus testes, verification e documentação, sem adiá-los ao gate final.

Nenhuma tarefa autoriza consulta ao portal real, deploy ou apply em produção.
Fixtures, DOMs e dados de verification devem ser exclusivamente sintéticos.

## 1. RSDP-S1 — Cohort simples e planejamento local

Contrato de todas as tarefas deste grupo:
[slice-001-planejamento-local.md](slices/slice-001-planejamento-local.md).

- [x] 1.1 Implementar com TDD a descoberta determinística do cohort de D1:
      dois canônicos, mesmo paciente/sistema/data local e início exato, uma
      aberta, uma fechada válida e caso aberto; verificar exclusão de grupos
      triplos, datas distintas, dois abertos e ausência de caso em testes de
      query/persistência.
- [x] 1.2 Implementar preflight das relações sem mutação: pendência clínica
      ativa, singleton/alias conflitante e estado merged incompatível são
      recusados com motivos constantes; provar em testes que eventos,
      relações e timestamps permanecem intactos após planejamento.
- [x] 1.3 Entregar o modo default/`--dry-run` do comando de D2 com limite de
      candidatos e saída agregada; verificar ausência de login e de writes
      em integração e a ajuda com
      `uv run python manage.py remediate_stale_admission_pairs --help`.
- [x] 1.4 Iniciar o runbook de D7 com escopo, exclusões e dry-run; executar
      `./scripts/test-in-container.sh unit`, os testes de integração do
      comando e `./scripts/markdown-lint.sh`, registrando resultados.

## 2. RSDP-S2 — Confirmação na fonte sem persistência

Contrato de todas as tarefas deste grupo:
[slice-002-confirmacao-fonte.md](slices/slice-002-confirmacao-fonte.md).

- [x] 2.1 Implementar com TDD o provedor one-shot de D3 usando a sessão e
      navegação operacional, com perfil exclusivo, cleanup e identidade
      conferida; verificar com doubles/DOM sintéticos que não chama o writer,
      não cria runs nem agenda follow-ups, inclusive em falhas.
- [x] 2.2 Adicionar prova explícita de completude no caminho de confirmação;
      testar tabela completa, paginação adicional, total inconsistente,
      linhas ignoradas, identidade divergente, HTML inesperado e captura
      vazia, sem alterar o comportamento regular do extrator.
- [x] 2.3 Implementar a decisão pura específica do par: unicidade na data,
      período e precisão compatíveis, saída explícita e TTL de dez minutos;
      provar recusa de outro episódio, saída ausente/divergente, captura
      expirada/futura, ambiguidade e uso indevido de `updated_at` como prova.
- [x] 2.4 Conectar `--confirm-source --limit N`, limites, lock específico e
      erros sanitizados; testar que falha sistêmica aborta e que candidatos
      recusados não são repostos além de N; estender o runbook distinguindo
      leitura autenticada de apply e registrar
      `./scripts/test-in-container.sh unit` e integração do comando.

## 3. RSDP-S3 — Merge e conclusão reversível dos casos

Contrato de todas as tarefas deste grupo:
[slice-003-merge-casos-reversivel.md](slices/slice-003-merge-casos-reversivel.md).

- [x] 3.1 Estender o merge por opt-in conforme D5, resolvendo casos abertos
      das duas linhas com `exit_confirmed` no audit criado pela operação;
      provar com TDD os dois sentidos de canônica, casos já resolvidos
      intocados, FKs KEEP preservadas e rollback transacional em falha.
- [x] 3.2 Implementar o payload opcional/versionado sob `stale_cases` e o
      rollback de D6; testes devem restaurar casos e relações juntos e
      recusar drift, caso removido/reparentado ou novo caso incompatível,
      sem reversão parcial.
- [x] 3.3 Verificar regressões do merge/rollback legados, registry, aliases,
      eventos clínicos, sumários e demais relações existentes; payloads sem
      a extensão e callers sem opt-in devem manter seus contratos, cobertos
      por testes unitários e transacionais.
- [x] 3.4 Documentar no runbook as fronteiras de auditoria e a reversão com
      `uv run python manage.py rollback_admission_reconciliation --batch UUID`;
      validar o comando em fixtures e executar
      `./scripts/test-in-container.sh unit`, integração afetada e markdown
      lint, com evidência de restauração e recusa por drift.

## 4. RSDP-S4 — Apply limitado e protocolo operacional

Contrato de todas as tarefas deste grupo:
[slice-004-apply-limitado.md](slices/slice-004-apply-limitado.md).

- [x] 4.1 Implementar com TDD as precondições de D2/D4: apply explícito,
      limit positivo, label, backup-ref, manutenção atestada, cap cinco e
      referência a canário íntegro desta operação para subir até vinte;
      provar que erros falham antes de login/writes e que outros lotes não
      autorizam o cap.
- [x] 4.2 Integrar recaptura fora da transação, assinatura estrutural,
      detecção de trabalho ativo, locks e revalidação antes do lote atômico;
      provar em integração TTL vencido, estado concorrente alterado, terceiro
      canônico inserido, falha no segundo merge e zero elegíveis, sem
      commits parciais ou falso canário.
- [x] 4.3 Integrar identificação desta operação e referências ao audit de
      lote existente; preservar os caps do backfill geral e a compatibilidade
      do rollback por operação/lote, demonstradas em regressões e em uma
      execução sintética completa de apply e reversão.
- [x] 4.4 Completar o runbook de D7 com backup conferido, imagem imutável,
      pause/drain, profile isolado, canário cinco, checkpoints, lotes vinte,
      validação agregada e retomada; verificar exemplos contra `--help` e
      testes do comando, sem usar produção como verification de dev.
- [x] 4.5 Executar `./scripts/test-in-container.sh unit` e
      `./scripts/test-in-container.sh integration`; registrar prova sintética
      de redução da fila ativa, conservação de vínculos e rollback integral,
      sem alteração dos cohorts excluídos ou geração de sumários.

## 5. Gate final e revisão humana

Fechamento transversal pelo controller após aceite de S1–S4, não um quinto
slice de implementação. Não autoriza produção nem substitui revisão humana.

- [x] 5.1 No estado final, executar
      `./scripts/test-in-container.sh quality-gate`, integração completa e
      `./scripts/markdown-lint.sh`; registrar resultados e repetir os gates
      afetados após qualquer reparo conforme `AGENTS.md`.
- [x] 5.2 Executar
      `openspec validate remediate-stale-admission-duplicate-pairs --strict`;
      confrontar requirements com evidências e confirmar que os artefatos
      continuam coerentes, sem decisão material pendente.
- [x] 5.3 Entregar para revisão humana o código, evidências sintéticas e
      runbook, deixando comprovado que nenhuma consulta real, deploy ou
      remediação de produção foi executada pelo workflow de implementação.
