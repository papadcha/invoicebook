# ═══ ΑΝΤΙΓΡΑΦΟ από το ExpVault+ branch v3, commit d83bed5 (backend/presence.py) ═══
# ΚΟΙΝΟΣ ΚΩΔΙΚΑΣ: κάθε αλλαγή εδώ ΠΡΕΠΕΙ να περνά και στο ExpVault+ (και αντίστροφα) — βλ. CLAUDE.md.
# Διαφορές από το πρωτότυπο: καμία.
# + 2026-12-24: λίστα `heartbeat_paths` (προορισμοί ΜΟΝΟ για παρουσία/δικαίωμα)· _destinations(data_only=False) (ίδια αλλαγή στο ExpVault+ v3).
"""
presence.py — heartbeat-based presence detection over the same rclone remote
used for DB backup/sync (backend/backup.py).

Each install periodically writes its own <computer>__<user>.json under
<destination>/presence/ for EVERY configured destination (local/NAS folder and
rclone remote); get_presence_status() merges them and reports whether any
destination could actually be read (state 'ok' vs 'unknown'/'unconfigured').
"""
import os
import json
import re
import socket
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import backup  # RCLONE_BIN, get_config(), _is_rclone()

RCLONE_BIN = backup.RCLONE_BIN
PRESENCE_SUBDIR = 'presence'


def _sanitize(name: str) -> str:
    return re.sub(r'[^A-Za-z0-9_-]', '_', name or '') or 'machine'


def _identity() -> dict:
    user = os.environ.get('USERNAME') or os.environ.get('USER') or 'άγνωστος'
    computer = socket.gethostname() or 'machine'
    return {'user': user, 'computer': computer}


def whoami() -> dict:
    """Δημόσιο wrapper της _identity() για το bridge — ώστε ο renderer να μπορεί
    να εξαιρέσει το δικό του heartbeat όταν υπολογίζει αν υπάρχει *άλλος*
    συνδεδεμένος χρήστης."""
    return _identity()


def _destinations(data_only: bool = False) -> list:
    """Οι προορισμοί του heartbeat/δικαιώματος, με σειρά: [τοπικός φάκελος / NAS, rclone remote, ...].
    Κάθε στοιχείο: {'kind': 'folder'|'rclone', 'base': <διαδρομή>} (+ 'heartbeat_only': True για όσους προέρχονται
    από τη λίστα `heartbeat_paths`). Κενές διαδρομές παραλείπονται.

    Λίστα `paths`: προορισμοί δεδομένων — backup, συγχρονισμός βάσης, PDF αδειών, ΚΑΙ heartbeat/δικαίωμα.
    Λίστα `heartbeat_paths`: ΜΟΝΟ heartbeat/δικαίωμα (παρουσία, lease, αιτήματα παράδοσης) — καμία βάση, PDF ή backup.
    data_only=True επιστρέφει μόνο τους προορισμούς δεδομένων (για dbsync). Όποιος προορισμός υπάρχει και στις δύο
    λίστες μένει προορισμός δεδομένων."""
    cfg = backup.get_config()
    paths = cfg.get('paths') or ['', '']
    out = []
    seen = set()
    for p in paths:
        p = (p or '').strip()
        if not p:
            continue
        seen.add(p)
        out.append({'kind': 'rclone' if backup._is_rclone(p) else 'folder', 'base': p})
    if not data_only:
        for p in cfg.get('heartbeat_paths') or []:
            p = (p or '').strip()
            if not p or p in seen:
                continue
            seen.add(p)
            out.append({'kind': 'rclone' if backup._is_rclone(p) else 'folder', 'base': p, 'heartbeat_only': True})
    return out


def _label(dest: dict) -> str:
    return dest['base']


def _folder_presence_dir(dest: dict) -> Path:
    return Path(dest['base']) / PRESENCE_SUBDIR


def _rclone_presence_dir(dest: dict) -> str:
    return f"{dest['base'].rstrip('/')}/{PRESENCE_SUBDIR}"


def _write_one(dest: dict, filename: str, payload: dict) -> dict:
    """Γράφει το heartbeat σε έναν προορισμό. Επιστρέφει {'ok': bool, 'error'?}."""
    if dest['kind'] == 'folder':
        err = backup._unreachable_error(dest['base'])
        if err:
            return {'ok': False, 'error': err}
        try:
            d = _folder_presence_dir(dest)
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / (filename + '.tmp')
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, d / filename)
            return {'ok': True}
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False,
                                          encoding='utf-8') as tmp:
            json.dump(payload, tmp, ensure_ascii=False)
            tmp_path = tmp.name
        r = subprocess.run(
            [RCLONE_BIN, 'copyto', tmp_path, f"{_rclone_presence_dir(dest)}/{filename}"],
            capture_output=True, text=True, timeout=30
        )
        if r.returncode != 0:
            return {'ok': False, 'error': r.stderr.strip() or r.stdout.strip() or 'rclone απέτυχε'}
        return {'ok': True}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'Timeout (30s)'}
    except FileNotFoundError:
        return {'ok': False, 'error': 'rclone δεν βρέθηκε στο σύστημα'}
    except Exception as e:
        return {'ok': False, 'error': str(e)}
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


def _read_one(dest: dict) -> dict:
    """Διαβάζει τα heartbeat ενός προορισμού.
    Επιστρέφει {'ok': bool, 'users': [...], 'error'?}. Φάκελος presence/ που δεν υπάρχει ακόμα
    = ok με άδεια λίστα· προορισμός που δεν απαντά = ok False (ΟΧΙ «δεν υπάρχει κανείς»)."""
    def _parse(folder: Path) -> list:
        out = []
        for f in folder.glob('*.json'):
            try:
                with open(f, 'r', encoding='utf-8') as fh:
                    data = json.load(fh)
                if data.get('user') and data.get('last_seen'):
                    out.append({
                        'user': data.get('user', ''),
                        'computer': data.get('computer', ''),
                        'last_seen': data.get('last_seen', ''),
                    })
            except Exception:
                continue  # αγνόησε κατεστραμμένο/μερικώς-γραμμένο αρχείο
        return out

    if dest['kind'] == 'folder':
        err = backup._unreachable_error(dest['base'])
        if err:
            return {'ok': False, 'users': [], 'error': err}
        try:
            base = Path(dest['base'])
            ferr = backup._folder_error(dest['base'])
            if ferr:
                return {'ok': False, 'users': [], 'error': ferr}
            d = _folder_presence_dir(dest)
            return {'ok': True, 'users': _parse(d) if d.exists() else []}
        except Exception as e:
            return {'ok': False, 'users': [], 'error': str(e)}

    with tempfile.TemporaryDirectory() as tmp_dir:
        try:
            r = subprocess.run(
                [RCLONE_BIN, 'copy', _rclone_presence_dir(dest), tmp_dir, '--include', '*.json'],
                capture_output=True, text=True, timeout=60
            )
        except Exception as e:
            return {'ok': False, 'users': [], 'error': str(e)}
        # Κωδικός 3 = «ο φάκελος δεν βρέθηκε»: ο προορισμός απαντά, απλώς κανείς δεν έχει
        # στείλει ακόμα heartbeat. Οποιοσδήποτε άλλος μη μηδενικός κωδικός = δεν απαντά.
        if r.returncode == 3:
            return {'ok': True, 'users': []}
        if r.returncode != 0:
            return {'ok': False, 'users': [], 'error': r.stderr.strip() or 'rclone απέτυχε'}
        return {'ok': True, 'users': _parse(Path(tmp_dir))}


def send_heartbeat() -> dict:
    dests = _destinations()
    if not dests:
        return {'ok': True, 'skipped': True, 'reason': 'no_destination_configured'}

    ident = _identity()
    payload = {
        'user': ident['user'],
        'computer': ident['computer'],
        'last_seen': datetime.now(timezone.utc).isoformat(timespec='seconds'),
    }
    filename = f"{_sanitize(ident['computer'])}__{_sanitize(ident['user'])}.json"
    results = []
    for d in dests:
        r = _write_one(d, filename, payload)
        r['destination'] = _label(d)
        results.append(r)
    return {'ok': any(r['ok'] for r in results), 'destinations': results}


def get_presence_status() -> dict:
    """Συγκεντρωτική εικόνα: ενωμένοι χρήστες από όλους τους προορισμούς (για κάθε χρήστη
    υπερισχύει το νεότερο last_seen) και κατάσταση ελέγχου.

    state:
      'unconfigured' — δεν έχει οριστεί κανένας προορισμός (δεν μπορώ να ελέγξω)
      'unknown'      — υπάρχουν προορισμοί αλλά κανένας δεν απαντά (δεν μπορώ να ελέγξω)
      'ok'           — απάντησε τουλάχιστον ένας· 'partial' True αν κάποιος δεν απάντησε
    Ποτέ 'ok' χωρίς πραγματική ανάγνωση από κάποιον προορισμό."""
    dests = _destinations()
    if not dests:
        return {'state': 'unconfigured', 'users': [], 'destinations': []}

    merged = {}
    statuses = []
    for d in dests:
        r = _read_one(d)
        statuses.append({'destination': _label(d), 'kind': d['kind'], 'ok': r['ok'],
                         'error': r.get('error')})
        for u in r['users']:
            key = (u['user'], u['computer'])
            if key not in merged or u['last_seen'] > merged[key]['last_seen']:
                merged[key] = u

    n_ok = sum(1 for s in statuses if s['ok'])
    return {
        'state': 'ok' if n_ok else 'unknown',
        'partial': 0 < n_ok < len(statuses),
        'users': list(merged.values()),
        'destinations': statuses,
    }


def list_presence() -> list:
    """Συμβατότητα με τον παλιό renderer: μόνο η λίστα χρηστών."""
    return get_presence_status()['users']
