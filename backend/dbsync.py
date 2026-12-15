# ═══ ΑΝΤΙΓΡΑΦΟ από το ExpVault+ branch v3, commit d83bed5 (backend/dbsync.py) ═══
# ΚΟΙΝΟΣ ΚΩΔΙΚΑΣ: κάθε αλλαγή εδώ ΠΡΕΠΕΙ να περνά και στο ExpVault+ (και αντίστροφα) — βλ. CLAUDE.md.
# Διαφορές από το πρωτότυπο: όνομα αρχείων invoicebook_*· αφαιρέθηκαν οι κλήσεις backup._restore_adeies/_backup_adeies (αντίγραφα αδειών: μόνο ExpVault+).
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


def is_dirty() -> bool:
    ls = _load_local()
    if not ls:
        return True          # ποτέ δεν συγχρονίστηκε: οτιδήποτε υπάρχει τοπικά είναι «δικό μας»
    cur = _db_stat()
    return cur['db_mtime_ns'] != ls.get('db_mtime_ns') or cur['db_size'] != ls.get('db_size')


# ── απομακρυσμένη κατάσταση ─────────────────────────────────────────────────

def _folder_dests() -> list:
    return [d for d in presence._destinations() if d['kind'] == 'folder']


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
    return {'status': 'in_sync', 'dirty': dirty, 'pending': dirty, **info}


def pull() -> dict:
    """Φορτώνει τη νεότερη βάση από τον NAS. Η τρέχουσα τοπική κρατιέται ΠΑΝΤΑ ως
    invoicebook_presync_<ώρα>.db (στο φάκελο δεδομένων) — δεν γίνεται συγχώνευση."""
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


def push() -> dict:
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
                               'by': f"{ident['user']} ({ident['computer']})", 'db_size': size}, fh,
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
