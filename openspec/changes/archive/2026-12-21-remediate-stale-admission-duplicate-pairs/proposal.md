# Proposal

## Why

A investigação read-only de 05/12/2026 encontrou 136 casos de internação
suspeita ainda abertos: 122 com uma gêmea local fechada de mesmo início,
quatro com duas gêmeas e dez sem esse padrão. Reconsultar o histórico do
paciente não resolve necessariamente a linha suspeita; remediar os pares
simples com evidência fresca reduz trabalho repetitivo para a gestão de
prontuários, preservando os vínculos clínicos e a auditabilidade necessária
à qualidade e ao jurídico.

Os números são uma fotografia agregada, não uma lista aprovada de merges
nem prova de erro do hospital. A elegibilidade deve ser recalculada na
execução; não será inferida alta pela ausência no censo.

## What Changes

- Adicionar operação CLI específica para pares simples ligados a casos
  `StaleAdmissionCase` abertos: planejamento local sem mutação por default,
  conferência explícita na fonte e apply separadamente autorizado.
- Consultar o histórico na fonte sem passar pelo writer normal de
  `admissions_only`: nenhuma criação de internação, enriquecimento de leito,
  run de ingestão, follow-up ou sumário durante a conferência.
- Exigir captura completa, identidade do paciente confirmada e exatamente
  um episódio compatível e fechado na data local; timeout, captura parcial,
  divergência ou ambiguidade nunca autorizam merge.
- Reutilizar o merge canônico existente: menor PK vence, vínculos seguem o
  registry, aliases são preservados e a duplicata é marcada, não apagada.
- Finalizar os casos abertos das duas linhas com `exit_confirmed`, mantendo
  suas FKs e registrando antes/depois no mesmo audit do merge. Rollback
  restaura também esses casos ou recusa integralmente se houver drift.
- Limitar o canário a cinco pares; lotes posteriores a vinte somente com
  referência explícita a canário desta operação validado pelo operador.
- Entregar runbook com backup, janela coordenada, dry-run, conferência,
  canário, checkpoints e rollback. Implementação não executa produção.

### Não objetivos

- Os quatro grupos triplos, os dez casos sem gêmea e qualquer novo grupo
  incompatível ficam fora do apply automático desta operação.
- Não alterar globalmente matching, `conclusive_no_exit`, cooldowns, canary
  de saúde, estatísticas, agendadores ou a política de ausência no censo.
- Não executar o backfill misto de altas/óbitos, fabricar frescor alterando
  `updated_at`, inferir data de alta ou alterar o sistema hospitalar.
- Não reparar automaticamente colisões de relações singleton ou efeitos
  clínicos que não tenham reversão coberta. Pares com pendências clínicas
  ativas ficam fora desta primeira operação.

## Capabilities

### New Capabilities

Nenhuma. A operação especializa capacidades já existentes.

### Modified Capabilities

- `admission-duplicate-resolution`: confirmação fresca não persistente e
  específica do par, com prova de completude e compatibilidade antes do
  merge existente.
- `admission-reconciliation-backfill`: comando dedicado, limites 5/20,
  proteção concorrente, auditoria de lote e rollback sem aplicar outros
  cohorts do backfill histórico.
- `stale-admission-detection`: conclusão auditada e reversível dos casos
  associados ao par remediado, inclusive na linha incorporada, sem alterar
  o congelamento dos demais casos de internações já merged.

## Impact

- Domínio: `apps/patients/admission_merge.py`, integração restrita com os
  mecanismos de lote/rollback em `apps/patients/backfill.py` e novo serviço
  de remediação; não redesenhar o merge geral.
- Ingestão: novo comando `remediate_stale_admission_pairs` e provedor
  one-shot de confirmação usando a navegação/sessão Playwright operacional.
  Se necessário, adicionar prova de completude no caminho de confirmação,
  sem mudar silenciosamente a extração regular.
- Banco: reutilizar `AdmissionMergeOperation` e os campos existentes dos
  casos; payload de auditoria aditivo, sem nova tabela ou migração de dados.
- Operação: documentação em `docs/operations/`, execução em imagem imutável
  com Playwright; sem timer, Celery, Redis ou dependência nova.
- Riscos principais: confundir episódios, confiar em tabela paginada,
  interferência de writers concorrentes, perder relações clínicas ou
  prometer rollback após mutações posteriores. Todos exigem recusa segura,
  testes sintéticos e checkpoints operacionais.
