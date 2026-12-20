# -*- coding: utf-8 -*-
"""
computers.py — κλείδωμα υπολογιστών («ανάγνωση μόνο» που ξεκλειδώνει ο χρήστης και ξανακλειδώνει μόνη της).

Η λίστα ζει στον NAS: <φάκελος προορισμού>/admin/computers.json και τη γράφει ΜΟΝΟ ο διαχειριστής (PIN) από την
οθόνη Ρυθμίσεις. Κάθε υπολογιστής την διαβάζει στον τακτικό κύκλο (~90″) και κρατά αντίγραφο τοπικά.

Καταστάσεις υπολογιστή:
  'free'     — ελεύθερος: δουλεύει όπως πριν (δικαίωμα καταχώρησης κ.λπ.)·
  'locked'   — κλειδωμένος: ανάγνωση μόνο, δεν παίρνει ποτέ το δικαίωμα καταχώρησης·
  'unlocked' — κλειδωμένος υπολογιστής που τον ξεκλείδωσε ο χρήστης (μόνο στη μνήμη: στο επόμενο άνοιγμα ξανά 'locked').
Ξανακλείδωμα: στο κλείσιμο (νέα εκκίνηση), μετά από lock_after_minutes χωρίς καμία ενέργεια, ή όταν ο διαχειριστής
κλειδώσει έναν ελεύθερο υπολογιστή — πάντα με προειδοποίηση, ανέβασμα της βάσης και άφημα του δικαιώματος.

Υπολογιστής που δεν είναι στη λίστα (ή χωρίς λίστα) ανοίγει κλειδωμένος. INVOICEBOOK_LOCK=off: χωρίς κλείδωμα (δοκιμές).
Δεν αλλάζει τα κοινά αρχεία lease/presence/dbsync — τα χρησιμοποιεί μόνο.
"""
import os
import re
import json
import time
import hashlib
import hmac
import secrets
from datetime import datetime, timezone
from pathlib import Path

import backup
import presence
import lease
import dbsync

ADMIN_SUBDIR = 'admin'
LIST_FILE = 'computers.json'
DEFAULT_MINUTES = 30
WARN_SECONDS = 60            # προειδοποίηση πριν το αυτόματο κλείδωμα
_AUTOMATIC = {               # εντολές που δεν είναι ενέργεια του χρήστη (δεν μετρούν για αδράνεια)
    'whoami', 'send_heartbeat', 'list_presence', 'get_presence_status', 'lease_tick', 'lease_status', 'lease_poll',
    'lease_close_prepare', 'sync_load',
}

_s = {'mode': 'locked', 'list': None, 'source': 'none', 'last_activity': time.monotonic(), 'due': None,
      'reason': None, 'error': None}


def _computer() -> str:
    return presence.whoami()['computer']


def _cache_path() -> Path:
    return Path(backup.DATA_DIR) / 'computers_cache.json'


def _folders() -> list:
    return [d for d in presence._destinations() if d['kind'] == 'folder']


def _read_list():
    """(λίστα, πηγή): η νεότερη από τους φακέλους NAS, αλλιώς το τοπικό αντίγραφο, αλλιώς None."""
    best = None
    for d in _folders():
        try:
            data = json.loads((Path(d['base']) / ADMIN_SUBDIR / LIST_FILE).read_text(encoding='utf-8'))
            if isinstance(data, dict) and (best is None or str(data.get('updated', '')) > str(best.get('updated', ''))):
                best = data
        except Exception:
            continue
    if best is not None:
        try:
            _cache_path().write_text(json.dumps(best, ensure_ascii=False), encoding='utf-8')
        except Exception:
            pass
        return best, 'nas'
    try:
        return json.loads(_cache_path().read_text(encoding='utf-8')), 'cache'
    except Exception:
        return None, 'none'


def _disabled() -> bool:
    return os.environ.get('INVOICEBOOK_LOCK', '').lower() == 'off'


def _entry(lst, name: str):
    for k, v in ((lst or {}).get('computers') or {}).items():
        if k.upper() == name.upper():
            return v
    return None


def listed_locked() -> bool:
    """Τι λέει η λίστα για αυτόν τον υπολογιστή (χωρίς λίστα ή χωρίς εγγραφή: κλειδωμένος)."""
    if _disabled():
        return False
    lst = _s['list']
    e = _entry(lst, _computer())
    if e is not None:
        return bool(e.get('locked', True))
    return bool((lst or {}).get('default_locked', True))


def minutes() -> int:
    try:
        return max(1, int((_s['list'] or {}).get('lock_after_minutes', DEFAULT_MINUTES)))
    except (TypeError, ValueError):
        return DEFAULT_MINUTES


def is_locked() -> bool:
    return _s['mode'] == 'locked'


def refresh():
    """Διαβάζει τη λίστα και εφαρμόζει αλλαγές της κατάστασης. Καλείται σε κάθε κύκλο."""
    _s['list'], _s['source'] = _read_list()
    wants_locked = listed_locked()
    if _s['mode'] == 'free' and wants_locked:
        if _s['due'] is None:
            _s['due'], _s['reason'] = time.monotonic() + WARN_SECONDS, 'admin'
    elif _s['mode'] == 'locked' and not wants_locked:
        _s['mode'] = 'free'                      # ο διαχειριστής τον έκανε ελεύθερο
        lease._state['lost'] = False
        lease.acquire()
    elif _s['mode'] == 'unlocked' and not wants_locked:
        _s['mode'] = 'free'                      # δεν χρειάζεται πια ξανακλείδωμα
        _s['due'] = None
    if _s['mode'] == 'unlocked' and _s['due'] is None and \
            time.monotonic() - _s['last_activity'] > minutes() * 60:
        _s['due'], _s['reason'] = time.monotonic() + WARN_SECONDS, 'idle'


def start():
    """Στην εκκίνηση του bridge, πριν τον πρώτο κύκλο δικαιώματος."""
    _s['list'], _s['source'] = _read_list()
    _s['mode'] = 'locked' if listed_locked() else 'free'
    if _s['mode'] == 'locked':
        lease._state['lost'] = True              # δεν παίρνει ποτέ το δικαίωμα μόνο του


def note_activity(cmd: str):
    """Ενέργεια του χρήστη: μηδενίζει την αδράνεια και ακυρώνει προειδοποίηση αδράνειας."""
    if cmd in _AUTOMATIC or cmd.startswith('lock_'):
        return
    _s['last_activity'] = time.monotonic()
    if _s['reason'] == 'idle':
        _s['due'], _s['reason'] = None, None


def status() -> dict:
    due = _s['due']
    return {
        'mode': _s['mode'], 'locked': _s['mode'] == 'locked', 'computer': _computer(),
        'source': _s['source'], 'pin_set': bool(((_s['list'] or {}).get('pin') or {}).get('hash')),
        'lock_after_minutes': minutes(), 'enabled': not _disabled(),
        'relock_in': max(0, int(due - time.monotonic())) if due else None, 'relock_reason': _s['reason'],
        'error': _s['error'],
    }


def tick() -> dict:
    try:
        refresh()
    except Exception as e:
        _s['error'] = str(e)
    return status()


def unlock() -> dict:
    """Ο χρήστης ξεκλειδώνει (χωρίς PIN) για όσο δουλεύει: παίρνει το δικαίωμα καταχώρησης αν είναι ελεύθερο."""
    if _s['mode'] == 'locked':
        _s['mode'] = 'unlocked'
        _s['last_activity'] = time.monotonic()
        _s['due'], _s['reason'] = None, None
        lease._state['lost'] = False
        lease.acquire()
    return status()


def relock() -> dict:
    """Ανεβάζει τη βάση, αφήνει το δικαίωμα και περνά σε ανάγνωση μόνο. Αν το ανέβασμα αποτύχει, ΔΕΝ κλειδώνει
    (θα έχανε αλλαγές): μένει ξεκλείδωτος και φαίνεται το σφάλμα."""
    _s['error'] = None
    if _s['mode'] in ('unlocked', 'free'):
        st = lease.get_status()
        if st.get('mode') == 'mine':
            if dbsync.is_dirty():
                out = lease.give_up()
                if out.get('release_error'):
                    _s['error'] = out['release_error']
                    _s['due'] = time.monotonic() + 5 * WARN_SECONDS      # ξαναδοκιμάζει αργότερα
                    return status()
            else:
                # Τοπικός έλεγχος: καμία αλλαγή που δεν έχει ανέβει — δεν υπάρχει τίποτα να χαθεί. Κλειδώνει ακόμα κι αν ο
                # NAS δεν απαντά (το δικαίωμα που δεν αφέθηκε ελευθερώνεται με την παράδοση/το επόμενο κλείσιμο).
                lease.give_up()
        lease._state['lost'] = True
        _s['mode'], _s['due'], _s['reason'] = 'locked', None, None
    return status()


# ── λίστα υπολογιστών (διαχειριστής) ────────────────────────────────────────

def _hash(pin: str, salt: str) -> str:
    return hashlib.scrypt(str(pin).encode('utf-8'), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1).hex()


def get_list() -> dict:
    """Για τον πίνακα των Ρυθμίσεων: η λίστα (χωρίς PIN) και οι υπολογιστές που έχουν εμφανιστεί στον NAS."""
    lst, source = _read_list()
    lst = lst or {}
    seen = {}
    try:
        for u in presence.get_presence_status().get('users', []):
            seen[u['computer']] = u.get('last_seen')
    except Exception:
        pass
    listed = lst.get('computers') or {}
    names = list(listed.keys()) + [n for n in seen if n.upper() not in {k.upper() for k in listed}]
    me = _computer()
    if me.upper() not in {n.upper() for n in names}:
        names.append(me)
    # Ποιος έχει τώρα το δικαίωμα καταχώρησης (= είναι ξεκλείδωτος/ελεύθερος και γράφει)
    try:
        st = lease.get_status()
        holder = me.upper() if st.get('mode') == 'mine' else str(st.get('holder') or '').upper()
    except Exception:
        holder = ''
    def _writing(n):
        h, u = holder, n.upper()
        return bool(h) and (h == u or h.startswith(presence._sanitize(n).upper() + '__') or h.startswith(u + '__'))
    rows = []
    for n in names:
        e = _entry(lst, n) or {}
        rows.append({'computer': n, 'label': e.get('label', ''), 'listed': _entry(lst, n) is not None,
                     'locked': bool(e.get('locked', lst.get('default_locked', True))),
                     'last_seen': next((v for k, v in seen.items() if k.upper() == n.upper()), None),
                     'writing': _writing(n),
                     'me': n.upper() == me.upper()})
    return {'rows': rows, 'pin_set': bool((lst.get('pin') or {}).get('hash')), 'source': source,
            'lock_after_minutes': int(lst.get('lock_after_minutes', DEFAULT_MINUTES)),
            'updated': lst.get('updated'), 'updated_from': lst.get('updated_from'),
            'has_folder': bool(_folders())}


def save_list(payload: dict) -> dict:
    """Αποθήκευση της λίστας από τον διαχειριστή. Χρειάζεται το PIN· αν δεν υπάρχει ακόμα PIN, ορίζεται με το new_pin."""
    folders = _folders()
    if not folders:
        raise ValueError('Δεν έχει οριστεί φάκελος NAS στα αντίγραφα ασφαλείας — δεν υπάρχει πού να αποθηκευτεί η λίστα.')
    old, _ = _read_list()
    old = old or {}
    pin = (old.get('pin') or {})
    pin_in, new_pin = str(payload.get('pin') or ''), str(payload.get('new_pin') or '')
    if pin.get('hash'):
        if not hmac.compare_digest(_hash(pin_in, pin['salt']), pin['hash']):
            raise ValueError('Λάθος PIN.')
    elif not new_pin:
        raise ValueError('Όρισε πρώτα PIN (4 έως 12 ψηφία).')
    if new_pin:
        if not re.fullmatch(r'\d{4,12}', new_pin):
            raise ValueError('Το νέο PIN πρέπει να έχει 4 έως 12 ψηφία.')
        salt = secrets.token_hex(16)
        pin = {'salt': salt, 'hash': _hash(new_pin, salt)}
    comps = {}
    for r in payload.get('computers') or []:
        name = str(r.get('computer') or '').strip()
        if name:
            comps[name] = {'locked': bool(r.get('locked', True)), 'label': str(r.get('label') or '')[:60]}
    try:
        mins = max(1, min(600, int(payload.get('lock_after_minutes') or DEFAULT_MINUTES)))
    except (TypeError, ValueError):
        mins = DEFAULT_MINUTES
    data = {'version': 1, 'updated': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'updated_from': _computer(), 'pin': pin, 'lock_after_minutes': mins,
            'default_locked': True, 'computers': comps}
    written = 0
    for d in folders:
        try:
            ad = Path(d['base']) / ADMIN_SUBDIR
            ad.mkdir(parents=True, exist_ok=True)
            tmp = ad / (LIST_FILE + '.tmp')
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(tmp, ad / LIST_FILE)
            written += 1
        except Exception:
            continue
    if not written:
        raise ValueError('Δεν ήταν δυνατή η εγγραφή στον NAS.')
    refresh()
    return {'ok': True, 'written': written, 'status': status()}
