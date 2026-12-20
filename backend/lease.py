# ═══ ΑΝΤΙΓΡΑΦΟ από το ExpVault+ branch v3, commit d83bed5 (backend/lease.py) ═══
# ΚΟΙΝΟΣ ΚΩΔΙΚΑΣ: κάθε αλλαγή εδώ ΠΡΕΠΕΙ να περνά και στο ExpVault+ (και αντίστροφα) — βλ. CLAUDE.md.
# Διαφορές από το πρωτότυπο: μόνο το όνομα του αρχείου στο docstring (invoicebook_presync_).
# + 2026-12-15: AUTO_EXPIRE (το δικαίωμα δεν λήγει αυτόματα όταν False) + holder_stale_seconds (περάστηκε στο ExpVault+ v3).
# + 2026-12-15: ΠΑΡΑΔΟΣΗ ΜΕ ΑΙΤΗΜΑ (request_takeover/poll, takeover_request.json) (περάστηκε στο ExpVault+ v3).
# + 2026-12-15: προστασία κενής βάσης — load_newer(force), force_push(), σφάλμα guard στο _state['sync'] (περάστηκε στο ExpVault+ v3).
# + 2026-12-16: ΑΠΟΔΟΧΗ ΠΑΡΑΔΟΣΗΣ από τον κάτοχο (answer_handover, handover_request) (ίδια αλλαγή στο ExpVault+ v3).
# + 2026-12-20: pull_block — αν δεν φορτωθεί η νεότερη βάση του NAS μετά από ανάληψη, δεν επιτρέπεται εγγραφή· _upload_ok δέχεται 'remote_newer' (ίδια αλλαγή και στα δύο repos).
"""
lease.py — δικαίωμα καταχώρησης (write lease): ένας μόνο υπολογιστής γράφει κάθε φορά.

Γιατί: ο συγχρονισμός γίνεται με ολόκληρο το αρχείο βάσης και ο αύξων αριθμός του βιβλίου είναι
νομικά διαδοχικός — δύο ταυτόχρονοι γράφοντες δίνουν τον ίδιο αριθμό σε διαφορετικές εγγραφές.

Πώς: το δικαίωμα είναι ένα μικρό αρχείο <προορισμός>/lease/lease.json (όνομα υπολογιστή, χρήστης,
χρόνοι) που γράφεται σε ΟΛΟΥΣ τους προορισμούς που απαντούν (τοπικός φάκελος/NAS και rclone), ίδιοι
με του heartbeat (βλ. presence._destinations()). Κανένα δεδομένο βιβλίου δεν πηγαίνει εκεί.

Ηλικία δικαιώματος (και λήξη όταν AUTO_EXPIRE): για φάκελο/NAS η ηλικία = ώρα τροποποίησης ΤΟΥ ΠΡΟΟΡΙΣΜΟΥ μείον ώρα ενός probe αρχείου που
γράφεται εκείνη τη στιγμή στον ίδιο προορισμό — δεν εξαρτάται από τα ρολόγια των υπολογιστών.
Για rclone χρησιμοποιείται ο χρόνος μέσα στο αρχείο (ρολόι του κατόχου) σε σχέση με το τοπικό ρολόι.

Καταστάσεις (mode):
  'disabled' — δεν έχει οριστεί προορισμός· δεν εφαρμόζεται έλεγχος (ένας υπολογιστής)
  'mine'     — έχω το δικαίωμα· επιτρέπεται η καταχώρηση
  'other'    — το κρατά άλλος· μόνο προβολή
  'free'     — κανείς δεν το κρατά και δεν το έχω πάρει ακόμα· μόνο προβολή μέχρι την απόκτηση
  'unknown'  — υπάρχουν προορισμοί αλλά κανένας δεν απαντά· μόνο προβολή
  'checking' — ο πρώτος έλεγχος της εκκίνησης δεν έχει ολοκληρωθεί ακόμα· μόνο προβολή (μόνο ένδειξη UI)
Μετά από ανάληψη (takeover) από άλλον ο προηγούμενος κάτοχος μένει 'other' και ΔΕΝ το ξαναπαίρνει
αυτόματα (lost=True) — μόνο με ρητή απόκτηση, ώστε να μη γράψει πάνω από νεότερη βάση.
"""
import os
import json
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import backup
import dbsync
import presence

LEASE_SUBDIR = 'lease'
LEASE_FILE = 'lease.json'
PROBE_FILE = '.probe'
REQUEST_FILE = 'takeover_request.json'   # αίτημα παράδοσης: γράφεται από τον αναλαμβάνοντα, διαβάζεται από τον κάτοχο
HANDOVER_ANSWER = 45     # δευτερόλεπτα που έχει ο κάτοχος να απαντήσει («Παράδοση» / «Όχι τώρα»)· χωρίς απάντηση παραδίδεται αυτόματα
HANDOVER_TIMEOUT = 75    # αναμονή του αναλαμβάνοντα πριν την ανάληψη με force (> HANDOVER_ANSWER· το presync δίχτυ μένει)
REQUEST_MAX_AGE = 90     # ηλικία αιτήματος (ώρα προορισμού) πάνω από την οποία θεωρείται εγκαταλελειμμένο
TTL_SECONDS = 300        # χωρίς ανανέωση πάνω από αυτό = «παλιό» δικαίωμα (το heartbeat ανανεώνει κάθε ~90s)
# AUTO_EXPIRE=True (προεπιλογή, όπως το ExpVault+): ένα δικαίωμα χωρίς ανανέωση > TTL_SECONDS θεωρείται ελεύθερο και
# το παίρνει όποιος το ζητήσει. AUTO_EXPIRE=False (ορίζεται από το bridge της εφαρμογής, π.χ. InvoiceBook): το δικαίωμα
# μένει στον κάτοχο μέχρι κλείσιμο ή παράδοση ΑΚΟΜΑ ΚΑΙ αν χαθεί η επαφή — άλλος μπορεί να το πάρει ΜΟΝΟ με ρητό αίτημα
# παράδοσης που λήγει σε HANDOVER_TIMEOUT″ και γίνεται αναγκαστική ανάληψη (ποτέ αυτόματα). Η ένδειξη «παλιό» (stale) φαίνεται στο UI.
AUTO_EXPIRE = True
# RELEASE_REQUIRES_UPLOAD=False (προεπιλογή, όπως το ExpVault+): το release() αφήνει το δικαίωμα ακόμα κι αν το ανέβασμα απέτυχε.
# True (ορίζεται από το bridge, InvoiceBook): αποτυχία ανεβάσματος (ή σύγκρουση) = το δικαίωμα ΔΕΝ αφήνεται και η τοπική βάση
# μένει «βρώμικη» — ο κάτοχος το κρατά και ξαναδοκιμάζει στον επόμενο κύκλο/άνοιγμα.
RELEASE_REQUIRES_UPLOAD = False

_TOKEN = uuid.uuid4().hex   # ξεχωριστό ανά διεργασία bridge
_state = {'mode': None, 'lost': False, 'holder': None, 'error': None,
          'destinations': [], 'checked': None,
          'sync': None, 'sync_block': False, 'pull_block': False, 'data_version': 0, 'acquired': None, 'holder_stale': None,
          'handover': None,      # αναλαμβάνων: {'status': waiting|done|forced|refused, 'holder', 'to', 'started'}
          'handover_request': None,  # κάτοχος: αίτημα που περιμένει απάντηση {'from', 'id', 'deadline'}
          'declined': None,      # κάτοχος που απάντησε «Όχι τώρα»: {'to', 'from'} — υπενθύμιση με «Παράδοση τώρα»
          'handover_in': None}   # κάτοχος που παρέδωσε: {'to': ετικέτα αναλαμβάνοντα}


# ── βοηθητικά ────────────────────────────────────────────────────────────────

def _log(msg: str):
    """Μικρό αρχείο καταγραφής δίπλα στη βάση (lease_log.txt) για διάγνωση του δικαιώματος. Ποτέ δεν πετάει σφάλμα."""
    try:
        f = Path(dbsync.LOCAL_STATE).parent / 'lease_log.txt'
        if f.exists() and f.stat().st_size > 500_000:
            os.replace(f, f.with_name('lease_log.old.txt'))
        with open(f, 'a', encoding='utf-8') as fh:
            fh.write(f"{datetime.now().isoformat(sep=' ', timespec='seconds')} {msg}\n")
    except Exception:
        pass


def _refusal_name(req: dict) -> str:
    """Νέο όνομα για κάθε άρνηση: ένα αρχείο που ξαναγράφεται μπορεί να διαβαστεί παλιό από την cache του SMB."""
    stamp = ''.join(ch for ch in str(req.get('requested', '')) if ch.isdigit())
    return f"takeover_refused_{str(req.get('token', ''))[:12]}_{stamp}.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _me() -> dict:
    ident = presence.whoami()
    holder = f"{presence._sanitize(ident['computer'])}__{presence._sanitize(ident['user'])}"
    return {'holder': holder, 'user': ident['user'], 'computer': ident['computer']}


def _payload(me: dict, acquired: str) -> dict:
    return {**me, 'token': _TOKEN, 'acquired': acquired, 'renewed': _now_iso()}


def _label(me_or_lease: dict) -> str:
    return f"{me_or_lease.get('user', '?')} ({me_or_lease.get('computer', '?')})"


def _parse_iso(s: str):
    try:
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


# ── ανάγνωση / εγγραφή ανά προορισμό ────────────────────────────────────────

def _folder_dir(dest) -> Path:
    return Path(dest['base']) / LEASE_SUBDIR


def _read_one(dest: dict) -> dict:
    """{'ok': bool, 'lease': dict|None, 'age': float|None, 'error'?}  — age σε δευτερόλεπτα."""
    if dest['kind'] == 'folder':
        err = backup._unreachable_error(dest['base'])
        if err:
            return {'ok': False, 'lease': None, 'age': None, 'error': err}
        base = Path(dest['base'])
        try:
            if not base.exists():
                return {'ok': False, 'lease': None, 'age': None,
                        'error': f"Ο φάκελος «{dest['base']}» δεν βρέθηκε."}
            d = _folder_dir(dest)
            f = d / LEASE_FILE
            if not f.exists():
                return {'ok': True, 'lease': None, 'age': None}
            # probe: ώρα του προορισμού αυτή τη στιγμή (mtime αρχείου που μόλις γράφτηκε εκεί)
            d.mkdir(parents=True, exist_ok=True)
            probe = d / PROBE_FILE
            probe.write_text(_TOKEN, encoding='utf-8')
            age = max(0.0, probe.stat().st_mtime - f.stat().st_mtime)
            with open(f, 'r', encoding='utf-8') as fh:
                lease = json.load(fh)
            return {'ok': True, 'lease': lease, 'age': age}
        except Exception as e:
            return {'ok': False, 'lease': None, 'age': None, 'error': str(e)}

    remote_file = f"{dest['base'].rstrip('/')}/{LEASE_SUBDIR}/{LEASE_FILE}"
    try:
        r = subprocess.run([presence.RCLONE_BIN, 'cat', remote_file],
                           capture_output=True, text=True, timeout=30)
    except Exception as e:
        return {'ok': False, 'lease': None, 'age': None, 'error': str(e)}
    if r.returncode == 3 or (r.returncode != 0 and 'not found' in (r.stderr or '').lower()):
        return {'ok': True, 'lease': None, 'age': None}
    if r.returncode != 0:
        return {'ok': False, 'lease': None, 'age': None, 'error': r.stderr.strip() or 'rclone απέτυχε'}
    try:
        lease = json.loads(r.stdout)
    except Exception:
        return {'ok': True, 'lease': None, 'age': None}   # κατεστραμμένο = όχι ισχύον
    t = _parse_iso(lease.get('renewed', ''))
    age = max(0.0, datetime.now(timezone.utc).timestamp() - t) if t is not None else None
    return {'ok': True, 'lease': lease, 'age': age}


def _write_one(dest: dict, payload: dict) -> dict:
    if dest['kind'] == 'folder':
        err = backup._unreachable_error(dest['base'])
        if err:
            return {'ok': False, 'error': err}
        try:
            d = _folder_dir(dest)
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / (LEASE_FILE + '.tmp')
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, d / LEASE_FILE)
            return {'ok': True}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False, encoding='utf-8') as tmp:
            json.dump(payload, tmp, ensure_ascii=False)
            tmp_path = tmp.name
        r = subprocess.run(
            [presence.RCLONE_BIN, 'copyto', tmp_path,
             f"{dest['base'].rstrip('/')}/{LEASE_SUBDIR}/{LEASE_FILE}"],
            capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return {'ok': False, 'error': r.stderr.strip() or 'rclone απέτυχε'}
        return {'ok': True}
    except Exception as e:
        return {'ok': False, 'error': str(e)}
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


def _delete_one(dest: dict):
    try:
        if dest['kind'] == 'folder':
            (_folder_dir(dest) / LEASE_FILE).unlink(missing_ok=True)
        else:
            subprocess.run([presence.RCLONE_BIN, 'deletefile',
                            f"{dest['base'].rstrip('/')}/{LEASE_SUBDIR}/{LEASE_FILE}"],
                           capture_output=True, text=True, timeout=30)
    except Exception:
        pass


# ── αξιολόγηση ──────────────────────────────────────────────────────────────

def _evaluate(reads: list, me: dict) -> dict:
    """Από τις αναγνώσεις όλων των προορισμών βγάζει {'mode', 'holder'(label|None), 'live_other'}."""
    if not any(r['ok'] for _, r in reads):
        return {'mode': 'unknown', 'holder': None}
    live_other, live_mine, other_age = None, False, 0.0
    for _, r in reads:
        l, age = r.get('lease'), r.get('age')
        if not r['ok'] or not l or age is None:
            continue
        if age >= TTL_SECONDS and AUTO_EXPIRE:
            continue
        if l.get('holder') == me['holder']:
            live_mine = True
        elif live_other is None or l.get('renewed', '') > live_other.get('renewed', ''):
            live_other, other_age = l, age
    _state['holder_stale'] = None
    if live_other:
        if other_age >= TTL_SECONDS:
            _state['holder_stale'] = int(other_age)     # δεν έχει δώσει σημείο ζωής εδώ και τόσα δευτερόλεπτα
        return {'mode': 'other', 'holder': _label(live_other), 'live_other': live_other}
    return {'mode': 'mine' if live_mine else 'free', 'holder': None}


def _read_all() -> list:
    return [(d, _read_one(d)) for d in presence._destinations()]


def _remember(mode: str, holder=None, reads=None, error=None):
    if (mode, holder, error) != (_state['mode'], _state['holder'], _state['error']):
        _log(f"κατάσταση: {mode} holder={holder} error={error}")
    _state['mode'] = mode
    if mode == 'mine':
        _state['handover_in'] = None
    _state['holder'] = holder
    _state['error'] = error
    _state['checked'] = _now_iso()
    if reads is not None:
        _state['destinations'] = [{'destination': d['base'], 'kind': d['kind'], 'ok': r['ok'],
                                   'error': r.get('error')} for d, r in reads]


def _handover_public():
    h = _state['handover']
    if not h:
        return None
    return {'status': h['status'], 'holder': h['holder'],
            'elapsed': int(time.monotonic() - h['started']), 'timeout': HANDOVER_TIMEOUT}


def _request_public():
    p = _state['handover_request']
    if not p or _state['mode'] != 'mine':
        return None
    return {'from': p['from'], 'id': p['id'], 'remaining': max(0, int(p['deadline'] - time.monotonic()))}


def _public() -> dict:
    return {
        # None = δεν έχει γίνει ακόμα ο πρώτος έλεγχος στην εκκίνηση → 'checking' (όχι 'free': δεν το έχουμε επαληθεύσει)
        'mode': _state['mode'] or ('disabled' if not presence._destinations() else 'checking'),
        'can_write': can_write(),
        'lost': _state['lost'],
        'holder': _state['holder'],
        'error': _state['error'],
        'destinations': _state['destinations'],
        'sync': _state['sync'],
        'sync_block': _state['sync_block'],
        'pull_block': _state['pull_block'],
        'data_version': _state['data_version'],
        'checked': _state['checked'],
        'ttl_seconds': TTL_SECONDS,
        'holder_stale_seconds': _state.get('holder_stale'),
        'handover': _handover_public(),
        'handover_in': _state['handover_in'],
        'handover_request': _request_public(),
        'declined': _state['declined'] if _state['mode'] == 'mine' else None,
    }


# ── δημόσιες λειτουργίες ────────────────────────────────────────────────────

def can_write() -> bool:
    if not presence._destinations():
        return True                 # ένας υπολογιστής χωρίς προορισμούς: κανένας έλεγχος
    return _state['mode'] == 'mine' and not _state['sync_block'] and not _state['pull_block']


def get_status() -> dict:
    """Τελευταία γνωστή κατάσταση, χωρίς I/O (φθηνό — για συχνό polling από το UI)."""
    return _public()


def _write_all(reads: list, me: dict, acquired: str) -> int:
    n = 0
    for d, r in reads:
        if not r['ok']:
            continue
        if _write_one(d, _payload(me, acquired))['ok']:
            n += 1
    return n


def _acquire(force: bool = False) -> dict:
    """Παίρνει το δικαίωμα αν είναι ελεύθερο (ή δικό μου)· με force=True το αναλαμβάνει από άλλον."""
    if not presence._destinations():
        _remember('disabled')
        return _public()
    me = _me()
    reads = _read_all()
    ev = _evaluate(reads, me)
    if ev['mode'] == 'unknown':
        _remember('unknown', reads=reads,
                  error='Κανένας προορισμός δεν απαντά — δεν μπορώ να επαληθεύσω το δικαίωμα καταχώρησης.')
        return _public()
    if ev['mode'] == 'other' and not force:
        _remember('other', ev['holder'], reads)
        return _public()

    acquired = _now_iso()
    mine = [r['lease'] for _, r in reads if r.get('lease') and r['lease'].get('holder') == me['holder']
            and r['lease'].get('acquired')]
    if mine and ev['mode'] == 'mine':
        acquired = min(l['acquired'] for l in mine)
    if _write_all(reads, me, acquired) == 0:
        _remember('unknown', reads=reads, error='Δεν ήταν δυνατή η εγγραφή του δικαιώματος σε κανέναν προορισμό.')
        return _public()

    # Έλεγχος μετά την εγγραφή: αν στο μεταξύ έγραψε και άλλος (ταυτόχρονη απόκτηση), αποσύρονται
    # ΚΑΙ ΟΙ ΔΥΟ (σβήνει ο καθένας μόνο ό,τι έγραψε ο ίδιος) και ξαναδοκιμάζουν στον επόμενο κύκλο —
    # ποτέ δύο γράφοντες. Η ανάληψη (force) παραλείπει τον έλεγχο: είναι ρητή επιλογή του χειριστή.
    if not force:
        reads2 = _read_all()
        ev2 = _evaluate(reads2, me)
        if ev2['mode'] == 'other':
            for d, r in reads2:
                if r['ok'] and (r.get('lease') or {}).get('token') == _TOKEN:
                    _delete_one(d)
            _remember('other', ev2['holder'], reads)
            return _public()

    _state['acquired'] = acquired
    _state['lost'] = False
    _remember('mine', None, reads)
    return _public()


def acquire(force: bool = False) -> dict:
    res = _acquire(force)
    _sync_step()
    return _public()


def takeover() -> dict:
    return acquire(force=True)


def _tick() -> dict:
    """Περιοδική κλήση (με το heartbeat): ανανεώνει το δικαίωμα ή ανιχνεύει απώλεια/ελευθέρωση."""
    if not presence._destinations():
        _remember('disabled')
        return _public()
    prev = _state['mode']
    if prev == 'mine':
        me = _me()
        reads = _read_all()
        ev = _evaluate(reads, me)
        if ev['mode'] == 'other':           # κάποιος το πήρε με ανάληψη
            _state['lost'] = True
            _remember('other', ev['holder'], reads)
        elif ev['mode'] == 'unknown':
            _remember('unknown', reads=reads, error='Χάθηκε η επαφή με τους προορισμούς.')
        else:
            _write_all(reads, me, _state.get('acquired') or _now_iso())
            _remember('mine', None, reads)
        return _public()
    if _state['lost']:                      # μετά από ανάληψη: μόνο ρητή απόκτηση
        me = _me()
        reads = _read_all()
        ev = _evaluate(reads, me)
        _remember(ev['mode'] if ev['mode'] != 'mine' else 'free', ev.get('holder'), reads)
        return _public()
    return _acquire()                       # εκκίνηση / επανεμφάνιση προορισμού / ελεύθερο


def tick() -> dict:
    _tick()
    _sync_step()
    return _public()


def _sync_step():
    """Συγχρονισμός βάσης μετά από κάθε έλεγχο δικαιώματος (βλ. dbsync.py):
      • νεότερη βάση στον NAS και καμία τοπική αλλαγή → φόρτωση αυτόματα (σε οποιαδήποτε κατάσταση)·
      • νεότερη βάση ΚΑΙ τοπικές αλλαγές (σύγκρουση) → ο κάτοχος μπλοκάρεται μέχρι ρητή φόρτωση·
      • κάτοχος με τοπικές αλλαγές → ανέβασμα (σε κάθε κύκλο, ~90s)."""
    try:
        st = dbsync.check()
        r = None
        if st['status'] == 'remote_newer':
            r = dbsync.pull()
            if r.get('ok'):
                _state['data_version'] += 1
            st = dbsync.check()
        mode = _state['mode']
        _state['sync_block'] = (mode == 'mine' and st['status'] == 'conflict')
        # Νεότερη βάση στον NAS που ΔΕΝ φορτώθηκε (αποτυχία λήψης/προστασία) ενώ κρατάμε το δικαίωμα: δεν
        # επιτρέπεται εγγραφή πάνω στην παλιά τοπική βάση (θα χάνονταν οι αλλαγές του προηγούμενου κατόχου).
        # Διαφορετικό από το sync_block: δεν υπάρχουν τοπικές αλλαγές, άρα το δικαίωμα μπορεί να αφεθεί.
        _state['pull_block'] = (mode == 'mine' and st['status'] == 'remote_newer')
        if _state['pull_block']:
            st = {**st, 'pull_error': (r or {}).get('error') or 'Η νεότερη βάση του NAS δεν φορτώθηκε.'}
        if mode == 'mine' and not _state['sync_block'] and st['status'] in ('in_sync', 'no_remote') \
                and st.get('pending'):
            pr = dbsync.push()
            st = dbsync.check()
            if pr.get('guard'):      # η προστασία κράτησε το ανέβασμα — φαίνεται στο banner (ρητή παράκαμψη: force_push)
                st = {**st, 'guard_error': pr.get('error')}
        _state['sync'] = st
    except Exception as e:
        _state['sync'] = {'status': 'error', 'error': str(e), 'pending': False}


def load_newer(force: bool = False) -> dict:
    """Ρητή φόρτωση της νεότερης βάσης (σύγκρουση): η τοπική κρατιέται ως invoicebook_presync_<ώρα>.db.
    force=True: ο χειριστής επιβεβαίωσε ρητά τη φόρτωση παρά την προειδοποίηση της προστασίας (dbsync._guard)."""
    r = dbsync.pull(force=force)
    if r.get('ok'):
        _state['data_version'] += 1
        _state['sync_block'] = False
    _sync_step()
    out = _public()
    out['load_result'] = r
    return out


# ── παράδοση με αίτημα ─────────────────────────────────────────────────────
# Αντί για άμεση ανάληψη (force), ο αναλαμβάνων γράφει <προορισμός>/lease/takeover_request.json και ο
# κάτοχος (που το ελέγχει κάθε ~5″ μέσω poll()) ανεβάζει τη βάση, αφήνει το δικαίωμα και περνά σε
# «μόνο προβολή». Αν ο κάτοχος δεν απαντήσει σε HANDOVER_TIMEOUT″ (κλειστός/χωρίς δίκτυο), γίνεται
# ανάληψη με force όπως πριν — το δίχτυ ασφαλείας (presync + έλεγχος περιεχομένου) μένει.
# ΜΟΝΟ φάκελοι/NAS: ένα αίτημα μέσω rclone θα ήταν πολύ αργό για ανάγνωση κάθε 5″.

def _req_dests() -> list:
    return [d for d in presence._destinations() if d['kind'] == 'folder']


def _write_request(me: dict, to_holder: str) -> int:
    n = 0
    payload = {'to': to_holder, 'from': me['holder'], 'from_label': _label(me),
               'token': _TOKEN, 'requested': _now_iso()}
    for d in _req_dests():
        if backup._unreachable_error(d['base']):
            continue
        try:
            ld = _folder_dir(d)
            ld.mkdir(parents=True, exist_ok=True)
            tmp = ld / (REQUEST_FILE + '.tmp')
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            os.replace(tmp, ld / REQUEST_FILE)
            n += 1
        except Exception:
            pass
    return n


def _read_request(dest: dict):
    """(αίτημα|None, ηλικία σε δευτερόλεπτα ως προς την ώρα του προορισμού). Φθηνό όταν δεν υπάρχει αρχείο."""
    try:
        ld = _folder_dir(dest)
        f = ld / REQUEST_FILE
        if not f.exists():
            return None, None
        probe = ld / PROBE_FILE
        probe.write_text(_TOKEN, encoding='utf-8')
        age = max(0.0, probe.stat().st_mtime - f.stat().st_mtime)
        with open(f, 'r', encoding='utf-8') as fh:
            return json.load(fh), age
    except Exception:
        return None, None


def _delete_requests():
    for d in _req_dests():
        try:
            (_folder_dir(d) / REQUEST_FILE).unlink(missing_ok=True)
            for f in _folder_dir(d).glob('takeover_refused_*.json'):
                f.unlink(missing_ok=True)
        except Exception:
            pass


def request_takeover() -> dict:
    """Ζητά παράδοση του δικαιώματος από τον τρέχοντα κάτοχο (μη μπλοκάρουσα· το υπόλοιπο γίνεται στο poll())."""
    if not presence._destinations():
        return _public()
    me = _me()
    reads = _read_all()
    ev = _evaluate(reads, me)
    if ev['mode'] != 'other':
        return acquire()                      # ελεύθερο / δικό μου / άγνωστο: συνηθισμένη απόκτηση
    to_holder = (ev.get('live_other') or {}).get('holder')
    if not to_holder or _write_request(me, to_holder) == 0:
        return acquire(force=True)            # χωρίς φάκελο NAS για αίτημα: όπως πριν
    _log(f"αίτημα παράδοσης προς {to_holder}")
    _state['handover'] = {'status': 'waiting', 'holder': ev['holder'], 'to': to_holder,
                          'started': time.monotonic()}
    return _public()


def _handover_step():
    """Αναλαμβάνων: περιμένει να αδειάσει το δικαίωμα ή λήγει το timeout."""
    h = _state['handover']
    if not h or h['status'] not in ('waiting', 'refused'):
        return
    me = _me()
    if h['status'] == 'refused':
        # μόνο φάκελοι NAS (φθηνή ανάγνωση σε κάθε κύκλο)
        for d in _req_dests():
            lz = _read_one(d).get('lease') or {}
            if lz.get('holder') == me['holder']:
                _acquire()
                if _state['mode'] == 'mine':
                    h['status'] = 'done'
                    _sync_step()
                return
        return
    reads = _read_all()
    ev = _evaluate(reads, me)
    if ev['mode'] == 'mine':
        h['status'] = 'done'
    elif ev['mode'] == 'free':
        _acquire()
        h['status'] = 'done' if _state['mode'] == 'mine' else 'waiting'
    elif _request_refused(me):
        _log(f"διαβάστηκε άρνηση στα {int(time.monotonic() - h['started'])}s")
        h['status'] = 'refused'             # «Όχι τώρα»: καμία αναγκαστική ανάληψη
        _delete_requests()
        return
    elif time.monotonic() - h['started'] >= HANDOVER_TIMEOUT:
        _log(f"ΑΝΑΓΚΑΣΤΙΚΗ ανάληψη: καμία απάντηση σε {HANDOVER_TIMEOUT}s")
        _acquire(force=True)
        h['status'] = 'forced'
    else:
        return
    if h['status'] != 'waiting':
        _delete_requests()
        _sync_step()


def _request_refused(me: dict) -> bool:
    for d in _req_dests():
        req, _ = _read_request(d)
        try:
            if req and req.get('token') == _TOKEN and req.get('from') == me['holder'] \
                    and (req.get('refused') or (_folder_dir(d) / _refusal_name(req)).exists()):
                return True
        except Exception as e:
            _log(f"αποτυχία ανάγνωσης άρνησης: {e}")
    return False


def _pending_request(me: dict):
    """(dest, αίτημα, ηλικία) του πρώτου φρέσκου και αναπάντητου αιτήματος προς εμένα, αλλιώς None."""
    for d in _req_dests():
        req, age = _read_request(d)
        if not req or req.get('to') != me['holder'] or req.get('token') == _TOKEN or req.get('refused'):
            continue
        if age is None or age >= REQUEST_MAX_AGE:
            continue
        try:
            if (_folder_dir(d) / _refusal_name(req)).exists():
                continue
        except Exception:
            pass
        return d, req, age
    return None


def _hand_over(me: dict, req: dict):
    """Ανεβάζει τη βάση, αφήνει το δικαίωμα και περνά σε «μόνο προβολή»."""
    if not _state['sync_block']:
        r = dbsync.push()
        if not _upload_ok(r):
            # Η βάση δεν ανέβηκε (π.χ. προστασία/NAS): ΔΕΝ γίνεται παράδοση — ο αναλαμβάνων θα
            # περάσει από το timeout με force και το presync.
            _state['error'] = 'Αίτημα παράδοσης: η βάση δεν ανέβηκε — ' + str(r.get('error'))
            return
    reads = _read_all()
    for dd, rr in reads:
        if rr['ok'] and (rr.get('lease') or {}).get('holder') == me['holder']:
            _delete_one(dd)
    _log(f"παράδοση σε {req.get('from')}")
    _delete_requests()
    _state['handover_request'] = None
    _state['declined'] = None
    _state['lost'] = True                 # δεν ξαναπαίρνει αυτόματα — μόνο με ρητή απόκτηση
    _state['handover_in'] = {'to': req.get('from_label')}
    _remember('other', req.get('from_label'), reads)


def _holder_step():
    """Κάτοχος: φρέσκο αίτημα → το δείχνει στο UI· αν δεν απαντηθεί σε HANDOVER_ANSWER″, παραδίδει."""
    if _state['mode'] != 'mine':
        _state['handover_request'] = None
        return
    me = _me()
    found = _pending_request(me)
    if not found:
        _state['handover_request'] = None
        return
    _, req, age = found
    rid = f"{req.get('token')}|{req.get('requested')}"
    p = _state['handover_request']
    if not p or p['id'] != rid:
        _state['handover_request'] = {'from': req.get('from_label'), 'id': rid,
                                      'deadline': time.monotonic() + max(0, HANDOVER_ANSWER - age)}
        _log(f"λήφθηκε αίτημα από {req.get('from')} (ηλικία {int(age)}s)")
    elif time.monotonic() >= p['deadline']:
        _hand_over(me, req)


def answer_handover(accept: bool) -> dict:
    """Η απάντηση του κατόχου στο αίτημα: «Παράδοση» (accept) ή «Όχι τώρα»."""
    if _state['mode'] != 'mine':
        return _public()
    me = _me()
    found = _pending_request(me)
    if not found:
        _state['handover_request'] = None
        return _public()
    _, req, _age = found
    if accept:
        _hand_over(me, req)
        return _public()
    for d in _req_dests():
        try:
            ld = _folder_dir(d)
            ld.mkdir(parents=True, exist_ok=True)
            (ld / _refusal_name(req)).write_text('refused', encoding='utf-8')
            _log(f"«Όχι τώρα» προς {req.get('from')} — γράφτηκε {_refusal_name(req)}")
        except Exception as e:
            _state['error'] = str(e)
            _log(f"αποτυχία εγγραφής άρνησης: {e}")
    _state['declined'] = {'to': req.get('from'), 'from': req.get('from_label')}
    _state['handover_request'] = None
    return _public()


def give_up(to: str = None, to_label: str = None) -> dict:
    """Ο κάτοχος αφήνει το δικαίωμα χωρίς να κλείσει την εφαρμογή. Πρώτα ανεβαίνει η βάση· αν αποτύχει,
    το δικαίωμα ΔΕΝ αφήνεται (release_error). Με `to` το δικαίωμα γράφεται απευθείας σε εκείνον."""
    if _state['mode'] != 'mine':
        return _public()
    r = {'ok': False, 'error': 'Υπάρχει νεότερη βάση στον NAS (σύγκρουση).'}
    if not _state['sync_block']:
        try:
            r = dbsync.push()
        except Exception as e:
            r = {'ok': False, 'error': str(e)}
    if not _upload_ok(r):
        out = _public()
        out['release_error'] = 'Η βάση δεν ανέβηκε στον NAS — το δικαίωμα δεν αφέθηκε: ' + str(r.get('error'))
        return out
    me = _me()
    reads = _read_all()
    if to:
        computer, _, user = to.partition('__')
        _write_all(reads, {'holder': to, 'user': user, 'computer': computer}, _now_iso())
    else:
        for d, rr in reads:
            if rr['ok'] and (rr.get('lease') or {}).get('holder') == me['holder']:
                _delete_one(d)
    _delete_requests()
    _state['handover_request'] = None
    _state['declined'] = None
    _state['lost'] = True                 # δεν το ξαναπαίρνει αυτόματα
    _state['handover_in'] = {'to': to_label} if to else None
    _remember('other' if to else 'free', to_label, reads)
    return _public()


def hand_now() -> dict:
    """«Παράδοση τώρα» σε εκείνον που πήρε προηγουμένως «Όχι τώρα»."""
    p = _state['declined']
    if not p:
        return _public()
    return give_up(p['to'], p['from'])


def poll() -> dict:
    """Γρήγορος κύκλος (~5″ από τη main διεργασία + ~2″ από το UI όσο περιμένει): αιτήματα παράδοσης και αναμονή
    αναλαμβάνοντα. Χωρίς I/O στον NAS όταν δεν υπάρχει αίτημα ούτε αναμονή."""
    try:
        _handover_step()
        _holder_step()
    except Exception as e:
        _state['error'] = str(e)
    return _public()


def force_push() -> dict:
    """Ρητό ανέβασμα της τοπικής βάσης παρά την προειδοποίηση της προστασίας (π.χ. σκόπιμος μαζικός καθαρισμός).
    Μόνο για τον κάτοχο του δικαιώματος."""
    if _state['mode'] == 'mine' and not _state['sync_block']:
        r = dbsync.push(force=True)
        _sync_step()
        out = _public()
        out['push_result'] = r
        return out
    return _public()


def _upload_ok(r: dict) -> bool:
    """Το αποτέλεσμα του dbsync.push() σημαίνει ότι η βάση του NAS είναι ενημερωμένη: ανέβηκε, ή ήδη συγχρονισμένη,
    ή δεν υπάρχει φάκελος NAS για συγχρονισμό. ΟΧΙ: «skipped» επειδή ο NAS δεν απαντά (status 'unreachable')."""
    # 'remote_newer': ο NAS έχει νεότερη βάση και δεν υπάρχουν τοπικές αλλαγές (αλλιώς θα ήταν 'conflict') — δεν χάνεται τίποτα
    return bool(r.get('ok')) or r.get('status') in ('in_sync', 'disabled', 'remote_newer')


def close_prepare() -> dict:
    """Πρώτο βήμα του κλεισίματος (βλ. main.js): ο ρόλος καθορίζει τι θα γίνει μετά.
      'single' — δεν υπάρχουν προορισμοί: όπως πριν (backup αν ρυθμίστηκε)·
      'viewer' — δεν κρατώ το δικαίωμα (other/free/checking): κλείσιμο ΑΜΕΣΩΣ, χωρίς backup (δεν έχω αλλαγές να σώσω)·
      'holder' — κρατώ το δικαίωμα (ή έχω χάσει την επαφή 'unknown' με πιθανές τοπικές αλλαγές): ανεβάζει τη βάση τώρα.
    upload: το αποτέλεσμα του ανεβάσματος· ok = η βάση του NAS είναι ενημερωμένη."""
    if not presence._destinations():
        return {'role': 'single', 'upload': {'ok': True}}
    mode = _state['mode']
    if mode not in ('mine', 'unknown'):
        return {'role': 'viewer', 'upload': {'ok': True, 'skipped': True}}
    if _state['sync_block']:
        return {'role': 'holder', 'upload': {'ok': False, 'error': 'Υπάρχει νεότερη βάση στον NAS (σύγκρουση) — δεν ανεβαίνει η τοπική.'}}
    try:
        r = dbsync.push()
    except Exception as e:
        r = {'ok': False, 'error': str(e)}
    return {'role': 'holder', 'upload': {**r, 'ok': _upload_ok(r)}}


def release() -> dict:
    """Αφήνει το δικαίωμα (στο κλείσιμο): πρώτα ανεβάζει τη βάση (αν έχει αλλαγές και δεν υπάρχει
    σύγκρουση)· σβήνει μόνο όσα ανήκουν σε αυτόν τον υπολογιστή.
    Με RELEASE_REQUIRES_UPLOAD: αν το ανέβασμα αποτύχει ή υπάρχει σύγκρουση, το δικαίωμα ΔΕΝ αφήνεται
    (επιστρέφεται release_error)."""
    if not presence._destinations():
        return _public()
    if _state['mode'] == 'mine':
        if _state['sync_block']:
            if RELEASE_REQUIRES_UPLOAD:
                out = _public()
                out['release_error'] = 'Υπάρχει νεότερη βάση στον NAS (σύγκρουση) — το δικαίωμα δεν αφέθηκε.'
                return out
        else:
            try:
                r = dbsync.push()
            except Exception as e:
                r = {'ok': False, 'error': str(e)}
            if RELEASE_REQUIRES_UPLOAD and not _upload_ok(r):
                out = _public()
                out['release_error'] = 'Η βάση δεν ανέβηκε στον NAS — το δικαίωμα δεν αφέθηκε: ' + str(r.get('error'))
                return out
    me = _me()
    for d, r in _read_all():
        if r['ok'] and (r.get('lease') or {}).get('holder') == me['holder']:
            _delete_one(d)
    _remember('free')
    return _public()
