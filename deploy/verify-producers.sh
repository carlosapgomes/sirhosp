#!/usr/bin/env bash
# =============================================================================
# SIRHOSP — Verificação pós-upgrade: produtores retomados
#               (host-level, somente leitura, fail-closed)
#
# Gate obrigatório do FINAL de todo upgrade hospitalar (runbook em
# deploy/README.md): reprova o upgrade quando os produtores de dados não
# voltaram ao ar. Motivação registrada: o upgrade rc.51 (29/11/2026) perdeu a
# sessão do operador no passo de retomada e deixou os produtores parados por
# 19h, o que eliminou o censo de fechamento de 29/11 e o de abertura de
# 30/11 — lacuna permanente nas estatísticas diárias (dias recusados com
# missing_accepted_opening_census / missing_accepted_closing_census).
#
# Uso: verify-producers.sh
#
# Verificações (todas somente leitura):
#
#   orchestrator_up     o container do serviço census_orchestrator está
#                       executando (docker compose ps);
#   timer_active        sirhosp-stale-reconciliation.timer está ativo no
#                       systemd (cadência horária de reconciliação).
#
# Saídas:
#   0  produtores no ar;
#   1  verificação reprovada (mensagem por checagem);
#   2  ambiente inválido (não executar de /srv/apps/prisma ou Compose
#      inacessível).
#
# Este script nunca altera estado: não inicia, não para, não recria. Ele
# apenas PROVA que a retomada aconteceu. A retomada em si — sobrevivente a
# quedas de sessão — é a unidade sirhosp-resume-producers.service.
# =============================================================================

set -euo pipefail

HOSPITAL_DIR="/srv/apps/prisma"
COMPOSE_FILE="compose.hospital.yml"

FAILURES=0

log() { printf '[verify-producers] %s\n' "$*"; }
fail() {
    printf '[verify-producers] FALHA: %s\n' "$*" >&2
    FAILURES=$((FAILURES + 1))
}

finish() {
    if [ "$1" -eq 0 ]; then
        log "OK: produtores retomados (orchestrator + timer ativos)."
    fi
    exit "$1"
}

check_orchestrator_up() {
    local status_line
    status_line="$(
        docker compose --env-file .env -f "$COMPOSE_FILE" \
            ps --format '{{.Name}} {{.Status}}' census_orchestrator 2>/dev/null \
            | head -n1
    )"
    if [ -z "${status_line}" ]; then
        fail "orchestrator_up: serviço census_orchestrator não encontrado no Compose (saída vazia)."
        return
    fi
    case "${status_line}" in
        *" Up "*)
            log "orchestrator_up: ${status_line}"
            ;;
        *)
            fail "orchestrator_up: ${status_line} — container não está executando."
            ;;
    esac
}

check_timer_active() {
    if systemctl is-active --quiet sirhosp-stale-reconciliation.timer; then
        log "timer_active: sirhosp-stale-reconciliation.timer ativo."
    else
        fail "timer_active: sirhosp-stale-reconciliation.timer não está ativo (systemctl is-active)."
    fi
}

main() {
    cd "${HOSPITAL_DIR}" 2>/dev/null || {
        log "FALHA: execute a partir de ${HOSPITAL_DIR}." >&2
        exit 2
    }
    if [ ! -f "${COMPOSE_FILE}" ] || [ ! -f .env ]; then
        log "FALHA: ${COMPOSE_FILE}/.env ausentes em ${HOSPITAL_DIR}." >&2
        exit 2
    fi

    check_orchestrator_up
    check_timer_active

    if [ "${FAILURES}" -gt 0 ]; then
        log "REPROVADO: upgrade concluído SEM produtores — retome com 'systemctl start sirhosp-resume-producers.service' e reexecute este gate."
        finish 1
    fi
    finish 0
}

main "$@"
