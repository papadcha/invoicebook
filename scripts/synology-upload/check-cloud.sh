#!/bin/sh
# check-cloud.sh — εβδομαδιαίος έλεγχος ότι ό,τι υπάρχει στον NAS υπάρχει και στο cloud (POSIX sh / DSM).
# `rclone check --one-way`: ελέγχει ΜΟΝΟ ότι κάθε αρχείο της πηγής υπάρχει στον προορισμό με ίδιο μέγεθος
# (δεν σημαίνει ότι ο προορισμός δεν έχει επιπλέον αρχεία — σκόπιμο, το ανέβασμα είναι προσθετικό).
# Ίδιες μεταβλητές με το upload-to-cloud.sh. Έξοδος: 0 όλα υπάρχουν · 1 λείπουν/διαφέρουν αρχεία · 2 σφάλμα πρόσβασης.

set -u

SRC_BASE="${SRC_BASE:-/volume1/DS218/Projects/Invoicebook}"
REMOTE="${REMOTE-mega:}"
REMOTE_PATH="${REMOTE_PATH:-invoicebook}"
RCLONE="${RCLONE_BIN:-/volume1/tools/rclone}"
CONF="${RCLONE_CONF:-/volume1/tools/rclone.conf}"
STATUS_DIR="${STATUS_DIR:-/volume1/tools/invoicebook-upload}"
DST="${REMOTE}${REMOTE_PATH}"
LOG="${LOG_FILE:-$STATUS_DIR/check.log}"

mkdir -p "$STATUS_DIR"
ts() { date '+%Y-%m-%d %H:%M:%S'; }
log() { echo "$(ts) $*" | tee -a "$LOG"; }

CONF_ARG=""
if [ -n "$REMOTE" ]; then CONF_ARG="--config $CONF"; fi

RC=0
check() { # check <υποφάκελος> [επιπλέον ορίσματα rclone]
  sub="$1"; shift
  log "→ έλεγχος $sub"
  OUT=$($RCLONE check "$SRC_BASE/$sub" "$DST/$sub" $CONF_ARG --one-way --size-only --log-level ERROR --exclude "@eaDir/**" --exclude "*.ppwritelock" "$@" 2>&1)
  CODE=$?
  if [ "$CODE" -ne 0 ]; then
    log "ΠΡΟΒΛΗΜΑ στο $sub (κωδικός $CODE):"
    echo "$OUT" | tail -20 | tee -a "$LOG"
    # κωδικός 1 = διαφορές/ελλείψεις· 2+ = σφάλμα πρόσβασης
    if [ "$CODE" -ge 2 ]; then RC=2; elif [ "$RC" -eq 0 ]; then RC=1; fi
  fi
}

log "=== Έλεγχος cloud: $SRC_BASE  ->  $DST"
check backup --exclude "pdf_store_archives/**" --exclude "pdf_store/**"
check pdf_store

if [ "$RC" -eq 0 ]; then
  echo "$(ts) OK" > "$STATUS_DIR/last-check.txt"; log "=== ΟΚ: όλα τα αρχεία υπάρχουν στο cloud"
else
  echo "$(ts) FAIL code=$RC" > "$STATUS_DIR/last-check.txt"; log "=== ΠΡΟΒΛΗΜΑ (κωδικός $RC)"
fi
exit "$RC"
