# ═══ ΑΝΤΙΓΡΑΦΟ από το ExpVault+ branch v3, commit d83bed5 (backend/dbsync.py) ═══
# ΚΟΙΝΟΣ ΚΩΔΙΚΑΣ: κάθε αλλαγή εδώ ΠΡΕΠΕΙ να περνά και στο ExpVault+ (και αντίστροφα) — βλ. CLAUDE.md.
# Διαφορές από το πρωτότυπο: όνομα αρχείων invoicebook_*· αφαιρέθηκαν οι κλήσεις backup._restore_adeies/_backup_adeies (αντίγραφα αδειών: μόνο ExpVault+).
# + 2026-12-15: ΠΡΟΣΤΑΣΙΑ ΚΕΝΗΣ/ΑΠΟΚΟΜΜΕΝΗΣ ΒΑΣΗΣ (GUARD_TABLES, SCHEMA_CHECK, _guard) (περάστηκε στο ExpVault+ v3).
# + 2026-12-16: κενή βάση νέου υπολογιστή δεν θεωρείται «με αλλαγές» — _is_blank() (περάστηκε στο ExpVault+ v3).
# + 2026-12-24: _folder_dests μόνο από προορισμούς δεδομένων (`paths`)· οι `heartbeat_paths` δεν δέχονται βάση (ίδια αλλαγή στο ExpVault+ v3).
# + 2026-12-25: `check()` — προορισμός δεδομένων που έμεινε πίσω (`lagging`) θεωρείται εκκρεμές ανέβασμα (ίδια αλλαγή στο ExpVault+ v3, commit 322851b).
#   Το αρχείο δεν περιέχει τίποτα ειδικό για μία εφαρμογή: οι πίνακες/ο έλεγχος σχήματος ορίζονται από το bridge.py της καθεμιάς.
"""
dbsync.py — συγχρονισμός της βάσης μέσω φακέλου NAS (ένας γράφων τη φορά, βλ. lease.py).

Στον προορισμό (ΜΟΝΟ φάκελοι/NAS — ποτέ rclone/cloud) υπάρχει:
    <προορισμός>/sync/invoicebook_current.db   η τελευταία ανεβασμένη βάση
    <προορισμός>/sync/state.json            {version, uploaded, by, db_size}
Το state.json γράφεται ΤΕΛΕΥΤΑΙΟ· όποιος το διαβάζει βρίσκει πάντα πλήρη βάση.

Τοπικά, <data>/sync_state.json: {version, db_mtime_ns, db_size} της βάσης όπως ήταν στον τελευταίο
συγχρονισμό. «Βρώμικη» (dirty) = η τοπική βάση άλλαξε από τότε (ώρα τροποποίησης/μέγεθος).

Κανόνες:
  • ανέβασμα: μόνο ο κάτοχος του δικαιώματος και μόνο αν δεν υπάρχει νεότερη βάση στον NAS·
  • φόρτωση νεότερης: αυτόματα όταν η τοπική δεν έχει αλλαγές· αλλιώς (σύγκρουση) μόνο με ρητή
    επιλογή του χειριστή — η τοπική κρατιέται πάντα χωριστά (invoicebook_presync_<ώρα>.db), χωρίς συγχώνευση.
"""
import json
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import backup
import presence

# ── Προστασία κενής/αποκομμένης βάσης (12 στο TODO.md) ─────────────────────────
# Ορίζονται από το bridge.py της εφαρμογής (όχι εδώ, για να μένει το αρχείο κοινό):
#   GUARD_TABLES: πίνακες των οποίων το πλήθος γραμμών δεν πρέπει να «πέσει» (π.χ. ('tbl_invoices',))
#   SCHEMA_CHECK: callable(path) -> None | μήνυμα σφάλματος (π.χ. «βάση νεότερης έκδοσης από την εφαρμογή»)
GUARD_TABLES = ()
SCHEMA_CHECK = None
GUARD_MIN_RATIO = 0.8     # η νέα βάση πρέπει να έχει ≥ 80% των γραμμών της βάσης που θα αντικαταστήσει
GUARD_MIN_BASE = 10       # κάτω από 10 γραμμές στη βάση αναφοράς δεν εφαρμόζεται ο λόγος (μόνο «όχι κενή»)
SYNC_SUBDIR = 'sync'
DB_FILE = 'invoicebook_current.db'
STATE_FILE = 'state.json'
LOCAL_STATE = Path(backup.DB_PATH).parent / 'sync_state.json'


# ── τοπική κατάσταση ─────────────────────────────────────────────────────────

def _db_stat():
    st = os.stat(backup.DB_PATH)
    return {'db_mtime_ns': st.st_mtime_ns, 'db_size': st.st_size}


def _load_local() -> dict:
    try:
        with open(LOCAL_STATE, 'r', encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_local(version: int, stat: dict):
    with open(LOCAL_STATE, 'w', encoding='utf-8') as fh:
        json.dump({'version': int(version), **stat}, fh)


def _is_blank() -> bool:
    """True μόνο αν υπάρχουν όλοι οι GUARD_TABLES και είναι όλοι άδειοι."""
    if not GUARD_TABLES:
        return False
    try:
        return all(n == 0 for n in _counts(str(backup.DB_PATH)).values())
    except Exception:
        return False


def is_dirty() -> bool:
    ls = _load_local()
    if not ls:
        # ποτέ δεν συγχρονίστηκε: οτιδήποτε υπάρχει τοπικά είναι «δικό μας» — εκτός από την ολόκενη βάση
        # νέου υπολογιστή, που πρέπει να φορτώσει μόνη της του NAS αντί να βγει σύγκρουση.
        return not _is_blank()
    cur = _db_stat()
    return cur['db_mtime_ns'] != ls.get('db_mtime_ns') or cur['db_size'] != ls.get('db_size')


# ── απομακρυσμένη κατάσταση ─────────────────────────────────────────────────

def _folder_dests() -> list:
    # Μόνο οι προορισμοί δεδομένων (`paths`)· οι `heartbeat_paths` δεν δέχονται βάση ούτε PDF αδειών.
    return [d for d in presence._destinations(data_only=True) if d['kind'] == 'folder']


def _sync_dir(dest) -> Path:
    return Path(dest['base']) / SYNC_SUBDIR


def _read_remote(dest) -> dict:
    """{'ok': bool, 'state': dict|None, 'error'?}"""
    err = backup._unreachable_error(dest['base'])
    if err:
        return {'ok': False, 'state': None, 'error': err}
    try:
        if not Path(dest['base']).exists():
            return {'ok': False, 'state': None, 'error': f"Ο φάκελος «{dest['base']}» δεν βρέθηκε."}
        f = _sync_dir(dest) / STATE_FILE
        if not f.exists():
            return {'ok': True, 'state': None}
        with open(f, 'r', encoding='utf-8') as fh:
            return {'ok': True, 'state': json.load(fh)}
    except Exception as e:
        return {'ok': False, 'state': None, 'error': str(e)}


def _best_remote():
    """(dest, state, reads) — ο προορισμός με τη μεγαλύτερη έκδοση από όσους απαντούν."""
    reads = [(d, _read_remote(d)) for d in _folder_dests()]
    best_d, best_s = None, None
    for d, r in reads:
        s = r.get('state')
        if r['ok'] and s and (best_s is None or s.get('version', 0) > best_s.get('version', 0)):
            best_d, best_s = d, s
    return best_d, best_s, reads


def _counts(path: str) -> dict:
    """{πίνακας: πλήθος γραμμών | None αν ο πίνακας λείπει} για τους GUARD_TABLES· άνοιγμα μόνο ανάγνωσης."""
    out = {}
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True)
    try:
        for t in GUARD_TABLES:
            try:
                out[t] = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            except sqlite3.Error:
                out[t] = None
    finally:
        conn.close()
    return out


def _guard(new_path: str, ref_counts: dict, what: str):
    """Έλεγχος περιεχομένου ΠΡΙΝ αντικατασταθεί/ανέβει βάση. Επιστρέφει None αν είναι εντάξει,
    αλλιώς μήνυμα σφάλματος. ref_counts: πλήθη της βάσης που θα αντικατασταθεί (ή None = καμία αναφορά).
      • κατεστραμμένο αρχείο (quick_check) ή νεότερο/ασύμβατο σχήμα (SCHEMA_CHECK) → απόρριψη·
      • λείπει πίνακας από τους GUARD_TABLES → απόρριψη·
      • κενή ενώ η αναφορά έχει γραμμές, ή < GUARD_MIN_RATIO της αναφοράς → απόρριψη."""
    try:
        conn = sqlite3.connect(Path(new_path).resolve().as_uri() + '?mode=ro', uri=True)
        try:
            qc = conn.execute('PRAGMA quick_check').fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as e:
        return f'{what}: δεν διαβάζεται ως βάση ({e}).'
    if qc != 'ok':
        return f'{what}: αποτυχία ελέγχου ακεραιότητας ({qc}).'
    if SCHEMA_CHECK:
        err = SCHEMA_CHECK(new_path)
        if err:
            return f'{what}: {err}'
    if not GUARD_TABLES:
        return None
    new = _counts(new_path)
    for t, n in new.items():
        if n is None:
            return f'{what}: λείπει ο πίνακας «{t}» — δεν μοιάζει με βάση της εφαρμογής.'
    if not ref_counts:
        return None
    for t, n in new.items():
        ref = ref_counts.get(t)
        if not ref:
            continue
        if n == 0:
            return f'{what}: ο πίνακας «{t}» είναι κενός ενώ η βάση που θα αντικατασταθεί έχει {ref} γραμμές.'
        if ref >= GUARD_MIN_BASE and n < ref * GUARD_MIN_RATIO:
            return (f'{what}: ο πίνακας «{t}» έχει {n} γραμμές έναντι {ref} στη βάση που θα αντικατασταθεί '
                    f'(λιγότερο από {int(GUARD_MIN_RATIO * 100)}%).')
    return None


def _snapshot(dest_path: str):
    """Συνεπές αντίγραφο της βάσης (sqlite backup API) — ασφαλές ακόμα κι αν γράφεται εκείνη τη στιγμή."""
    src = sqlite3.connect(str(backup.DB_PATH))
    dst = sqlite3.connect(dest_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


# ── δημόσιες λειτουργίες ────────────────────────────────────────────────────

def check() -> dict:
    """status: 'disabled' | 'unreachable' | 'no_remote' | 'in_sync' | 'remote_newer' | 'conflict'
    pending: υπάρχουν τοπικές αλλαγές που δεν έχουν ανέβει."""
    if not _folder_dests():
        return {'status': 'disabled', 'dirty': False, 'pending': False}
    best_d, best_s, reads = _best_remote()
    dirty = is_dirty()
    if not any(r['ok'] for _, r in reads):
        errs = [r.get('error') for _, r in reads if r.get('error')]
        return {'status': 'unreachable', 'dirty': dirty, 'pending': dirty, 'error': ' · '.join(errs)}
    if best_s is None:
        return {'status': 'no_remote', 'dirty': dirty, 'pending': True}
    local_v = _load_local().get('version', 0)
    remote_v = best_s.get('version', 0)
    info = {'remote_version': remote_v, 'local_version': local_v,
            'remote_by': best_s.get('by'), 'remote_uploaded': best_s.get('uploaded')}
    if remote_v > local_v:
        return {'status': 'conflict' if dirty else 'remote_newer', 'dirty': dirty,
                'pending': dirty, **info}
    # Προορισμός που απαντά αλλά έχει παλαιότερη (ή καθόλου) βάση από την καλύτερη: έμεινε πίσω (π.χ. ήταν εκτός
    # όταν ανέβηκε η τελευταία έκδοση). Θεωρείται εκκρεμές ανέβασμα, ώστε ο κάτοχος να τον ενημερώσει·
    # αλλιώς ένας άλλος υπολογιστής που βασίζεται σε αυτόν θα έβλεπε παλιά βάση.
    lagging = []
    for d, r in reads:
        if not r['ok']:
            continue
        s = r.get('state')
        v = (s or {}).get('version', 0)
        if v < remote_v:
            lagging.append({'destination': d['base'], 'version': v})
    if lagging:
        info['lagging'] = lagging
    return {'status': 'in_sync', 'dirty': dirty, 'pending': dirty or bool(lagging), **info}


def pull(force: bool = False) -> dict:
    """Φορτώνει τη νεότερη βάση από τον NAS. Η τρέχουσα τοπική κρατιέται ΠΑΝΤΑ ως
    invoicebook_presync_<ώρα>.db (στο φάκελο δεδομένων) — δεν γίνεται συγχώνευση.
    Πριν την αντικατάσταση ελέγχεται το περιεχόμενο (_guard)· force=True (ρητή επιλογή χειριστή) το παρακάμπτει
    ΜΟΝΟ για τον έλεγχο πλήθους — όχι για κατεστραμμένο αρχείο."""
    best_d, best_s, _ = _best_remote()
    if best_d is None or best_s is None:
        return {'ok': False, 'error': 'Δεν βρέθηκε βάση στον NAS.'}
    src = _sync_dir(best_d) / DB_FILE
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as t:
            tmp = t.name
        shutil.copy2(src, tmp)
        ok, err = backup._validate_sqlite_file(tmp)
        if not ok:
            return {'ok': False, 'error': err}
        local_counts = _counts(str(backup.DB_PATH)) if (GUARD_TABLES and Path(backup.DB_PATH).exists()) else None
        gerr = _guard(tmp, None if force else local_counts, 'Η βάση του NAS δεν φορτώθηκε')
        if gerr:
            return {'ok': False, 'error': gerr, 'guard': True}
        saved = None
        if Path(backup.DB_PATH).exists():
            ts = datetime.now().strftime(backup.TIMESTAMP_FMT)
            saved = Path(backup.DB_PATH).parent / f'invoicebook_presync_{ts}{backup.EXT}'
            _snapshot(str(saved))
        tmp_dest = Path(backup.DB_PATH).parent / f'.{Path(backup.DB_PATH).name}.tmp_sync'
        shutil.copy2(tmp, tmp_dest)
        os.replace(tmp_dest, backup.DB_PATH)
        _save_local(best_s.get('version', 0), _db_stat())
        result = {'ok': True, 'version': best_s.get('version', 0), 'saved_local': str(saved) if saved else None}
        return result
    except Exception as e:
        return {'ok': False, 'error': str(e)}
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:
                pass


def push(force: bool = False) -> dict:
    """Ανεβάζει την τοπική βάση σε όλους τους φακέλους NAS που απαντούν. ΜΟΝΟ για τον κάτοχο του
    δικαιώματος (το ελέγχει ο καλών)· αρνείται αν υπάρχει νεότερη βάση στον NAS."""
    st = check()
    if st['status'] in ('disabled', 'unreachable'):
        return {'ok': False, 'skipped': True, 'status': st['status'], 'error': st.get('error')}
    if st['status'] in ('remote_newer', 'conflict'):
        return {'ok': False, 'status': st['status'],
                'error': 'Υπάρχει νεότερη βάση στον NAS — δεν ανεβαίνει η τοπική.'}
    if not st['pending'] and st['status'] == 'in_sync':
        return {'ok': True, 'skipped': True, 'status': 'in_sync'}

    version = max(st.get('remote_version', 0), _load_local().get('version', 0)) + 1
    stat_before = _db_stat()       # πριν το snapshot: αλλαγές στο μεταξύ μένουν «εκκρεμείς»
    ident = presence.whoami()
    ts = datetime.now().strftime(backup.TIMESTAMP_FMT)
    uploaded, errors = 0, []
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as t:
            tmp = t.name
        _snapshot(tmp)
        size = os.path.getsize(tmp)
        # Προστασία: δεν ανεβαίνει βάση κενή/αποκομμένη έναντι αυτής που ήδη υπάρχει στον NAS
        # (τα πλήθη της προηγούμενης έκδοσης είναι στο state.json — δεν διαβάζεται η απομακρυσμένη βάση).
        _bd, _bs, _ = _best_remote()
        gerr = _guard(tmp, None if force else (_bs or {}).get('counts'), 'Η τοπική βάση δεν ανέβηκε')
        if gerr:
            return {'ok': False, 'error': gerr, 'guard': True}
        counts = _counts(tmp) if GUARD_TABLES else {}
        for d in _folder_dests():
            r = _read_remote(d)
            if not r['ok']:
                errors.append(r.get('error'))
                continue
            try:
                sd = _sync_dir(d)
                sd.mkdir(parents=True, exist_ok=True)
                dtmp = sd / (DB_FILE + '.tmp')
                shutil.copy2(tmp, dtmp)
                os.replace(dtmp, sd / DB_FILE)
                stmp = sd / (STATE_FILE + '.tmp')
                with open(stmp, 'w', encoding='utf-8') as fh:
                    json.dump({'version': version,
                               'uploaded': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                               'by': f"{ident['user']} ({ident['computer']})", 'db_size': size,
                               'counts': counts}, fh,
                              ensure_ascii=False)
                os.replace(stmp, sd / STATE_FILE)
                uploaded += 1
            except Exception as e:
                errors.append(str(e))
    except Exception as e:
        errors.append(str(e))
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:
                pass
    if uploaded:
        _save_local(version, stat_before)
    return {'ok': uploaded > 0, 'version': version, 'uploaded': uploaded,
            'error': None if uploaded else (' · '.join(e for e in errors if e) or 'Αποτυχία ανεβάσματος')}
