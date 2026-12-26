# Proposal

## Why

A equipe de **Gestão de Leitos** (NIR) precisa consultar, em um único lugar no Prisma, todos os leitos sem paciente (com sua situação atual e data/hora da última movimentação) e as solicitações de transferência interna pendentes vindas do sistema de origem (`Atender Solicitação de Transferência`). Hoje essa conferência depende de cruzar manualmente o Censo e outra tela paginada no sistema legado, sem sugestões de compatibilidade de leitos `RESERVA INTERNA`, sem rastreabilidade local de atendimento/cancelamento e sem histórico pesquisável de solicitações anteriores.

Esta entrega gera valor operacional direto para a **gestão de leitos, qualidade assistencial e diretoria**, reduzindo o tempo de giro de leitos, prevenindo perdas de acompanhamento de transferências pendentes e criando histórico auditável de decisões locais sem alterar o sistema legado.

## What Changes

- **Novo app modular `apps/bed_management/`**, mantendo `apps/census/` e a página `/beds/` inalterados e respeitando os contratos do `import-linter`.
- **Novo item no menu lateral `Gestão de Leitos` (`/gestao-leitos/`)**, autenticado, com botão de alternância no topo entre **Materno-Infantil** e **Adulto** e duas abas:
  - **`Leitos Disponíveis`**: lista agregada de todos os leitos sem paciente do último censo aceito (`DESOCUPADO`/`VAZIO`, `RESERVA INTERNA`/reservas, `LIMPEZA`, `ISOLAMENTO`), com unidade/enfermaria, código do leito, situação exata reportada pela origem e data/hora da última movimentação (`source_movement_at`, com fallback para `data_movimentacao`).
  - **`Solicitações de Transferência Interna`**: lista de pendentes por padrão e consulta de histórico completo (status, período, setor, especialidade e busca), exibindo nome completo da especialidade via `Specialty`.
- **Extração sistemática de `Atender Solicitação de Transferência`** em `automation/source_system/transfer_requests/` (usando o fluxo validado na Fase 0: clique no menu `tab.addTab("20329", ...)`, `Pesquisar` com filtro padrão `Pendente`, `Exportar para Arquivo` → `XLS (Tudo)` em `.xlsx` nativo lido via `openpyxl`), comando `uv run python manage.py extract_transfer_requests` e execução periódica na cadência do censo.
- **Persistência local, reconciliação e auditoria**: modelos `TransferRequest`, `TransferRequestRevision` (append-only) e `SpecialtyWardMapping` (mapeamento configurável `Especialidade + Acomodação → Setor(es) Destino`, pré-populado a partir de `distribuicaoLeitos .pdf`), com status locais (`pending`, `attended`, `cancelled`, `closed_in_source`), campo de observação (leito destino ou motivo do cancelamento), preservação de decisões locais frente a reextrações e permissão de escrita restrita ao grupo Django **`Gestão de Leitos`**.
- **Motor de sugestões de leitos (`RESERVA INTERNA` + gênero do quarto)**: para cada solicitação pendente, exibe lista de leitos candidatos sem paciente na(s) unidade(s) destino mapeada(s), com rótulo exato `RESERVA INTERNA` e verificação de compatibilidade de gênero comum no quarto (via `Patient.gender`).

### Não-objetivos

- **Escrita no sistema legado:** o SIRHOSP permanece estritamente somente leitura em relação ao AGHU; marcar como `Atendida` ou `Cancelada` grava apenas no banco local.
- **Alteração da tela `/beds/` ou de taxas oficiais de ocupação:** o contrato `bed-status-capacity-view` e os cálculos `occupancy-v5` não são modificados.
- **Reserva automática 1-para-1:** o sistema apresenta uma lista de leitos candidatos compatíveis; a decisão e o registro do leito destino continuam humanos.
- **Celery/Redis:** não são introduzidos; a operação segue o padrão da fase 1 (PostgreSQL + `systemd` / ciclo adaptativo).

### Riscos principais e mitigações

- **Ausência de `Unidade Destino` no export do AGHU:** o `.xlsx` contém apenas 11 colunas (`Unidade Solicitante`, `Esp`, `Acomod.`, etc.). Mitigação: tabela `SpecialtyWardMapping` gerenciável no Django Admin e pré-populada a partir de `distribuicaoLeitos .pdf`.
- **Ausência de ID numérico da solicitação:** mitigação via chave natural determinística `(prontuario_normalizado, requested_at, especialidade_code, acomodacao, unidade_solicitante)` usando precisão de minuto já confirmada na Fase 0 (`DD/MM/YYYY HH:MM`).
- **Variação de nomenclatura de quartos/leitos para inferência de gênero:** mitigação com fallback neutro explícito quando o quarto estiver vazio, for individual ou não permitir determinar gênero comum com segurança.
- **Exposição de PHI/PII durante extração:** o `.xlsx` temporário é processado fora do repositório e removido em `finally`; logs, métricas, testes e fixtures nunca contêm nomes, prontuários ou médicos reais.
- **Indisponibilidade eventual do AGHU na tela de transferências:** o job de extração de transferências é isolado e não bloqueia a coleta nem o processamento do censo.

## Capabilities

### New Capabilities

- `bed-management-portal`: página `Gestão de Leitos` com modos `Materno-Infantil` e `Adulto`, listagem de leitos disponíveis do último censo aceito, extração/reconciliação periódica de solicitações de transferência interna, gestão local de status com histórico auditável e autorização pelo grupo `Gestão de Leitos`, e sugestões de leitos em `RESERVA INTERNA` com compatibilidade de gênero do quarto.

### Modified Capabilities

<!-- Nenhuma capability existente sofre alteração de requisito. -->

## Impact

- **Novo código:** `apps/bed_management/`, `automation/source_system/transfer_requests/`, testes unitários/integração em `tests/`.
- **Arquivos existentes tocados minimamente:** `config/settings.py`, `config/urls.py`, `templates/includes/sidebar.html`, `pyproject.toml` (contratos `import-linter`), e acoplamento isolado no ciclo de censo (`apps/census/orchestration.py` ou timer `systemd` em `deploy/systemd/`).
- **Banco de dados:** 3 novas tabelas (`TransferRequest`, `TransferRequestRevision`, `SpecialtyWardMapping`); nenhuma alteração em tabelas existentes.
- **Dependências:** nenhuma nova biblioteca Python necessária (`openpyxl`, `playwright`, `django-htmx` já estão instaladas).
