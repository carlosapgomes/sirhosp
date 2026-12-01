#!/usr/bin/env bash
# =============================================================================
# SIRHOSP — Preflight de upgrade: janela segura para pausar produtores
#               (host-level, somente leitura, fail-closed)
#
# Gate executado ANTES de parar os produtores em todo upgrade hospitalar
# (runbook em deploy/README.md). Recusa iniciar a pausa fora da janela em que
# a interrupção dos produtores não pode cruzar uma janela de fronteira do
# relatório estatístico diário.
#
# Motivação registrada: o upgrade rc.51 (29/11/2026) iniciou às 15:58, perdeu
# a sessão do operador e deixou os produtores parados por 19h — cruzou a
# janela de fechamento [20:00, 00:00) de 29/11 e a de abertura
# [00:00, 03:00) de 30/11. Dia sem censo de fronteira aceito é dia
# permanentemente sem estatística (missing_accepted_opening/closing_census).
#
# Janelas de fronteira (America/Bahia, apps/statistics_reports/selection.py):
#   abertura  [00:00, 03:00)   fechamento [20:00, 00:00)
#
# Pausa de upgrade: 0,5–2,5h observadas (drenagem de 29–89 min + backup +
# pull + migrate + up + validação). A janela segura considera o pior caso:
#
#   seguro iniciar a pausa: [03:00, 17:30)  (17:30 + 2,5h = 20:00)
#
# Uso: upgrade-preflight.sh [--force]
#
# Verificações (todas somente leitura):
#
#   safe_window      hora local America/Bahia dentro de [03:00, 17:30);
#                    fora dela recusa (exit 1). --force declara que o
#                    operador assume a responsabilidade explícita de retomar
#                    os produtores antes da próxima janela de fronteira;
#   orchestrator_up  há um produto a pausar (serviço em execução);
#   db_healthy       o container db está healthy (pré-condição do backup).
#
# Saídas:
#   0  seguro iniciar a pausa;
#   1  recusado (fora da janela, produtores já parados ou db não saudável);
#   2  ambiente inválido.
#
# Este script não altera estado. A regra é mecânica de propósito: a lição do
# rc.51 virou enforcement, não lembrança de runbook.
# =============================================================================

set -euo pipefail

HOSPITAL_DIR="/srv/apps/prisma"
COMPOSE_FILE="compose.hospital.yml"

SAFE_START="0300" # 03:00 America/Bahia
SAFE_END="1730"   # 17:30 America/Bahia (pior caso de 2,5h antes de 20:00)

FORCE=0
FAILURES=0

log() { printf '[upgrade-preflight] %s\n' "$*"; }
fail() {
    printf '[upgrade-preflight] FALHA: %s\n' "$*" >&2
    FAILURES=$((FAILURES + 1))
}

finish() { exit "$1"; }

usage() {
    grep '^# Uso:' "$0" | head -n1 | sed 's/^# Uso: //'
}

now_hm() {
    TZ=America/Bahia date +%H%M
}

check_safe_window() {
    local now
    now="$(now_hm)"
    if [ "${now}" -ge "${SAFE_START}" ] && [ "${now}" -lt "${SAFE_END}" ]; then
        log "safe_window: ${now} dentro de [${SAFE_START}, ${SAFE_END}) America/Bahia."
        return
    fi
    if [ "${FORCE}" -eq 1 ]; then
        log "safe_window: ${now} FORA da janela [${SAFE_START}, ${SAFE_END}) — --force declarado; o operador assume retomar os produtores antes da próxima fronteira (20:00 ou 03:00)."
        return
    fi
    fail "safe_window: ${now} America/Bahia está fora de [${SAFE_START}, ${SAFE_END}). Iniciar a pausa agora pode cruzar a janela de fronteira do relatório diário (abertura [00:00,03:00), fechamento [20:00,00:00)) e causar dias permanentemente sem estatística. Use --force somente se você garante a retomada antes da fronteira."
}

check_orchestrator_up() {
    local status_line
    status_line="$(
        docker compose --env-file .env -f "$COMPOSE_FILE" \
            ps --format '{{.Name}} {{.Status}}' census_orchestrator 2>/dev/null \
            | head -n1
    )"
    case "${status_line}" in
        *" Up "*)
            log "orchestrator_up: ${status_line}"
            ;;
        "")
            fail "orchestrator_up: serviço census_orchestrator não encontrado (saída vazia)."
            ;;
        *)
            fail "orchestrator_up: ${status_line} — produtores já estão parados; não há upgrade a iniciar."
            ;;
    esac
}

check_db_healthy() {
    local status_line
    status_line="$(
        docker compose --env-file .env -f "$COMPOSE_FILE" \
            ps --format '{{.Name}} {{.Status}}' db 2>/dev/null \
            | head -n1
    )"
    case "${status_line}" in
        *" (healthy)"*)
            log "db_healthy: ${status_line}"
            ;;
        "")
            fail "db_healthy: serviço db não encontrado (saída vazia)."
            ;;
        *)
            fail "db_healthy: ${status_line} — backup de upgrade exige db healthy."
            ;;
    esac
}

main() {
    case "${1:-}" in
        --force) FORCE=1 ;;
        "") : ;;
        -h|--help) usage; finish 0 ;;
        *) usage >&2; finish 2 ;;
    esac

    cd "${HOSPITAL_DIR}" 2>/dev/null || {
        log "FALHA: execute a partir de ${HOSPITAL_DIR}." >&2
        finish 2
    }
    if [ ! -f "${COMPOSE_FILE}" ] || [ ! -f .env ]; then
        log "FALHA: ${COMPOSE_FILE}/.env ausentes em ${HOSPITAL_DIR}." >&2
        finish 2
    fi

    check_safe_window
    check_orchestrator_up
    check_db_healthy

    if [ "${FAILURES}" -gt 0 ]; then
        log "REPROVADO: não inicie a pausa de produtores."
        finish 1
    fi
    log "APROVADO: seguro iniciar a pausa de produtores."
    finish 0
}

main "$@"
