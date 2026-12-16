#!/bin/sh
# upload-to-cloud.sh — νυχτερινό ανέβασμα του φακέλου Invoicebook του Synology (DS218) στο cloud (POSIX sh / DSM).
# Τρέχει ΣΤΟ DS218 από το DSM «Task Scheduler» (βλ. README.md). Κανένα PC δεν χρειάζεται rclone.conf ή tokens:
# τα PC γράφουν μόνο στον NAS (backup βάσης στο κλείσιμο + PDF), το cloud το αναλαμβάνει εδώ.
#
# Ασφάλεια (ΜΗΝ το χαλάσεις):
#  - ΜΟΝΟ ΑΝΤΙΓΡΑΦΗ προς το cloud: `rclone copy` — ΠΟΤΕ `sync`/`move`/`--delete*` (σβήσιμο στον NAS ή λάθος πηγή
#    δεν πρέπει ποτέ να σβήνει τίποτα στο cloud).
#  - Πριν από ΟΤΙΔΗΠΟΤΕ ελέγχει ότι οι πηγές διαβάζονται και δεν είναι άδειες και ότι το cloud απαντά — αλλιώς σταματά.
#  - Ανεβαίνουν ΜΟΝΟ: backup/ (snapshots βάσης .db.gz) και pdf_store/ (PDF). ΔΕΝ ανεβαίνουν τα εβδομαδιαία zip του
#    pdf_store (backup/pdf_store_archives) ούτε το αντίγραφο backup/pdf_store (διπλότυπο του ζωντανού pdf_store).
#  - Τα tokens μένουν ΜΟΝΟ στο rclone.conf του NAS και ΜΟΝΟ του ΝΕΟΥ ξεχωριστού λογαριασμού cloud (όχι των παλιών).
#
# Ρυθμίσεις με μεταβλητές περιβάλλοντος (όλες προαιρετικές):
#   SRC_BASE      φάκελος Invoicebook στον NAS (προεπιλογή /volume1/DS218/Projects/Invoicebook — επιβεβαιώθηκε στο DS218 2026-12-16)
#   REMOTE        remote του rclone με «:» στο τέλος (προεπιλογή «mega:»)· κενό = τοπική διαδρομή (για δοκιμές)
#   REMOTE_PATH   φάκελος μέσα στο cloud (προεπιλογή invoicebook)
#   RCLONE_BIN    εκτελέσιμο rclone (προεπιλογή /volume1/tools/rclone)
#   RCLONE_CONF   αρχείο ρυθμίσεων (προεπιλογή /volume1/tools/rclone.conf — το ~/.rclone.conf ΔΕΝ δουλεύει στο DS218)
#   STATUS_DIR    φάκελος κατάστασης/log (προεπιλογή /volume1/tools/invoicebook-upload)
#   BWLIMIT       όριο ταχύτητας, π.χ. 8M (προεπιλογή: κανένα)
#   TRANSFERS     παράλληλες μεταφορές (προεπιλογή 4)
#
# Έξοδος: 0 ΟΚ · 1 σφάλμα σε κάποια μεταφορά · 2 πηγή δεν διαβάζεται · 3 πηγή άδεια · 4 το cloud δεν απαντά · 5 τρέχει ήδη άλλη εκτέλεση

set -u

SRC_BASE="${SRC_BASE:-/volume1/DS218/Projects/Invoicebook}"
REMOTE="${REMOTE-mega:}"            # «-» (όχι «:-»): κενό = τοπική διαδρομή (δοκιμές)
REMOTE_PATH="${REMOTE_PATH:-invoicebook}"
RCLONE="${RCLONE_BIN:-/volume1/tools/rclone}"
CONF="${RCLONE_CONF:-/volume1/tools/rclone.conf}"
STATUS_DIR="${STATUS_DIR:-/volume1/tools/invoicebook-upload}"
BWLIMIT="${BWLIMIT:-}"
TRANSFERS="${TRANSFERS:-4}"
DST="${REMOTE}${REMOTE_PATH}"
LOG="${LOG_FILE:-$STATUS_DIR/upload.log}"

mkdir -p "$STATUS_DIR"
ts() { date '+%Y-%m-%d %H:%M:%S'; }
log() { echo "$(ts) $*" | tee -a "$LOG"; }

# Περιστροφή log (όχι άπειρη αύξηση): πάνω από ~5 MB κρατιέται ένα παλιό αντίγραφο.
if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 5242880 ]; then mv -f "$LOG" "$LOG.old"; fi

CONF_ARG=""
if [ -n "$REMOTE" ]; then CONF_ARG="--config $CONF"; fi
COMMON="$CONF_ARG --transfers $TRANSFERS --checkers 8 --retries 3 --low-level-retries 10 --timeout 5m --contimeout 30s --log-level INFO --stats-one-line --stats 5m"
if [ -n "$BWLIMIT" ]; then COMMON="$COMMON --bwlimit $BWLIMIT"; fi

fail() { # fail <κωδικός> <κατάσταση> <μήνυμα>
  log "ΣΦΑΛΜΑ: $3"
  echo "$(ts) FAIL $2" > "$STATUS_DIR/last-run.txt"
  exit "$1"
}

# Κλείδωμα: δύο ταυτόχρονες εκτελέσεις (π.χ. το πρώτο πέρασμα ~30′ ακόμα τρέχει) δεν επιτρέπονται· ένα κλείδωμα
# παλαιότερο από 6 ώρες θεωρείται εγκαταλελειμμένο (π.χ. κόπηκε το ρεύμα) και αφαιρείται.
LOCK="$STATUS_DIR/running.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +360 2>/dev/null)" ]; then
    rmdir "$LOCK" 2>/dev/null; mkdir "$LOCK" 2>/dev/null || fail 5 "locked" "δεν πάρθηκε το κλείδωμα"
  else
    log "Παράλειψη: τρέχει ήδη άλλη εκτέλεση ($LOCK)"
    exit 5
  fi
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

START=$(date +%s)
log "=== Έναρξη: $SRC_BASE  ->  $DST"

# 1) Φρουρός πηγής: backup/ και pdf_store/ πρέπει να διαβάζονται ΚΑΙ να μην είναι άδεια.
for d in backup pdf_store; do
  if ! LIST=$($RCLONE lsf "$SRC_BASE/$d" --max-depth 1 --log-level ERROR 2>>"$LOG"); then
    fail 2 "source-unreadable" "δεν διαβάζεται η πηγή ($SRC_BASE/$d) — διακοπή, δεν αγγίχτηκε τίποτα"
  fi
  if [ -z "$LIST" ]; then
    fail 3 "source-empty" "η πηγή ($SRC_BASE/$d) είναι ΑΔΕΙΑ — διακοπή (προστασία)"
  fi
done

# 2) Φρουρός cloud: ο προορισμός πρέπει να απαντά (ο φάκελος δημιουργείται αν λείπει — πρώτη εκτέλεση).
if ! $RCLONE mkdir "$DST" $CONF_ARG --log-level ERROR >>"$LOG" 2>&1; then
  fail 4 "remote-unreachable" "το cloud ($DST) δεν απαντά — διακοπή"
fi

RC=0
run() {
  log "→ $*"
  if ! "$@" >>"$LOG" 2>&1; then
    log "ΣΦΑΛΜΑ: $*"
    RC=1
  fi
}

# 3) Snapshots βάσης — μόνο αντιγραφή, χωρίς τα zip και το διπλότυπο pdf_store του backup
run $RCLONE copy "$SRC_BASE/backup" "$DST/backup" $COMMON --exclude "@eaDir/**" --exclude "*.ppwritelock" --exclude "pdf_store_archives/**" --exclude "pdf_store/**"

# 4) PDF — μόνο αντιγραφή (ποτέ διαγραφή)
run $RCLONE copy "$SRC_BASE/pdf_store" "$DST/pdf_store" $COMMON --exclude "@eaDir/**" --exclude "*.ppwritelock"

ELAPSED=$(( $(date +%s) - START ))
if [ "$RC" -eq 0 ]; then
  echo "$(ts) OK ${ELAPSED}s" > "$STATUS_DIR/last-run.txt"
  log "=== Τέλος ΟΚ (${ELAPSED}s)"
else
  echo "$(ts) FAIL transfer-errors ${ELAPSED}s" > "$STATUS_DIR/last-run.txt"
  log "=== Τέλος με ΣΦΑΛΜΑΤΑ (${ELAPSED}s)"
fi
exit "$RC"
