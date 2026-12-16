# -*- coding: utf-8 -*-
"""
database.py — SQLite access layer για το InvoiceBook.

DB_NAME ορίζεται δυναμικά από το bridge.py πριν κληθεί initialize_database().
"""
import sqlite3
import os
import re
import sys
import json
import shutil
import unicodedata
import hashlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

DB_NAME = None       # ορίζεται από bridge.py
PDF_STORE_DIR = None  # ορίζεται από bridge.py — φάκελος όπου "υιοθετούνται" τα PDF

_local_db_dir = os.path.dirname(os.path.abspath(__file__ + '/../database'))
# Στο πακεταρισμένο bridge.exe τα .sql μπαίνουν μέσα στο bundle (bridge.spec) — αλλιώς δίπλα στο backend/.
_SQL_DIR = (os.path.join(sys._MEIPASS, 'database') if getattr(sys, 'frozen', False)
            else os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'database'))
SCHEMA_PATH = os.path.join(_SQL_DIR, 'schema.sql')
MIGRATIONS_DIR = _SQL_DIR

CURRENT_SCHEMA_VERSION = 10

migration_files = {
    1: os.path.join(MIGRATIONS_DIR, 'migration_001_initial_schema.sql'),
    2: os.path.join(MIGRATIONS_DIR, 'migration_002_generalize_invoices.sql'),
    3: os.path.join(MIGRATIONS_DIR, 'migration_003_invoice_reviews.sql'),
    4: os.path.join(MIGRATIONS_DIR, 'migration_004_dismissed_merge_candidates.sql'),
    5: os.path.join(MIGRATIONS_DIR, 'migration_005_pdf_hashes.sql'),
    6: os.path.join(MIGRATIONS_DIR, 'migration_006_invoice_exports.sql'),
    7: os.path.join(MIGRATIONS_DIR, 'migration_007_invoice_ref_docs.sql'),
    8: os.path.join(MIGRATIONS_DIR, 'migration_008_export_receipts.sql'),
    9: os.path.join(MIGRATIONS_DIR, 'migration_009_description_changes.sql'),
    10: os.path.join(MIGRATIONS_DIR, 'migration_010_description_rules.sql'),
}


def _now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _get_schema_version(conn):
    try:
        row = conn.execute('SELECT MAX(version) as v FROM tbl_schema_version').fetchone()
        return row['v'] or 0
    except sqlite3.OperationalError:
        return 0


def _run_migration_sql(conn, sql_path, version):
    with open(sql_path, 'r', encoding='utf-8') as f:
        sql = f.read()
    conn.executescript(sql)
    conn.execute(
        'INSERT OR REPLACE INTO tbl_schema_version (version, applied_at, description) VALUES (?, ?, ?)',
        (version, _now(), f'Auto-migration {version}')
    )
    conn.commit()


def initialize_database():
    is_fresh = not os.path.exists(DB_NAME) or os.path.getsize(DB_NAME) == 0
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    try:
        if is_fresh:
            with open(SCHEMA_PATH, 'r', encoding='utf-8') as f:
                schema = f.read()
            conn.executescript(schema)
            conn.execute(
                'INSERT INTO tbl_schema_version (version, applied_at, description) VALUES (?, ?, ?)',
                (CURRENT_SCHEMA_VERSION, _now(), f'Initial schema (full v{CURRENT_SCHEMA_VERSION})')
            )
            conn.commit()
            return

        ver = _get_schema_version(conn)
        if ver >= CURRENT_SCHEMA_VERSION:
            return

        for v in range(ver + 1, CURRENT_SCHEMA_VERSION + 1):
            sql_path = migration_files.get(v)
            if not sql_path:
                raise RuntimeError(f'Λείπει αρχείο migration για την έκδοση {v}')
            _run_migration_sql(conn, sql_path, v)
    finally:
        conn.close()


# ── ΠΡΟΜΗΘΕΥΤΕΣ ──────────────────────────────────────────────────────────────

def get_all_suppliers():
    with get_db() as conn:
        rows = conn.execute('SELECT * FROM tbl_suppliers ORDER BY name').fetchall()
        return [dict(r) for r in rows]


def add_supplier(name, vat_number=None, notes=None):
    with get_db() as conn:
        cur = conn.execute(
            'INSERT INTO tbl_suppliers (name, vat_number, notes) VALUES (?, ?, ?)',
            (name, vat_number or None, notes)
        )
        return cur.lastrowid


def update_supplier(supplier_id, name, vat_number=None, notes=None):
    """Μετονομασία προμηθευτή: αν το όνομα άλλαξε, τα ήδη-συνδεδεμένα PDF όλων των
    τιμολογίων του ξαναμετονομάζονται (_sync_pdf_filename) ώστε να μη μείνουν με το
    παλιό, πλέον λάθος όνομα -- ίδιο σκεπτικό με το update_invoice (βλ. εκεί)."""
    with get_db() as conn:
        old = conn.execute('SELECT name FROM tbl_suppliers WHERE id=?', (supplier_id,)).fetchone()
        conn.execute(
            'UPDATE tbl_suppliers SET name=?, vat_number=?, notes=? WHERE id=?',
            (name, vat_number or None, notes, supplier_id)
        )
        if old and old['name'] != name:
            for row in conn.execute(
                    'SELECT id FROM tbl_invoices WHERE supplier_id=?', (supplier_id,)).fetchall():
                _sync_pdf_filename(conn, row['id'])


def delete_supplier(supplier_id):
    with get_db() as conn:
        used = conn.execute(
            'SELECT COUNT(*) as c FROM tbl_invoices WHERE supplier_id=?', (supplier_id,)
        ).fetchone()['c']
        if used:
            raise ValueError('Δεν μπορεί να διαγραφεί — υπάρχουν τιμολόγια αυτού του προμηθευτή')
        conn.execute('DELETE FROM tbl_suppliers WHERE id=?', (supplier_id,))


# Ορφανός = καμία αναφορά από το tbl_invoices.supplier_id (μοναδικό FK προς
# tbl_suppliers) -- συμβαίνει π.χ. όταν διορθώνεται το όνομα προμηθευτή σε ένα
# τιμολόγιο (νέα εγγραφή φτιάχνεται, η παλιά μένει χωρίς καμία χρήση) ή όταν
# διαγράφεται το τελευταίο τιμολόγιο ενός προμηθευτή. Ίδιο μοτίβο με
# _ORPHAN_MACHINE_WHERE παρακάτω, απλά ένα μόνο FK εδώ αντί για δύο.
_ORPHAN_SUPPLIER_WHERE = 'NOT EXISTS (SELECT 1 FROM tbl_invoices i WHERE i.supplier_id = s.id)'


def get_orphan_suppliers():
    with get_db() as conn:
        rows = conn.execute(
            f'SELECT s.id, s.name, s.vat_number, s.notes FROM tbl_suppliers s '
            f'WHERE {_ORPHAN_SUPPLIER_WHERE} ORDER BY s.name'
        ).fetchall()
    return [dict(r) for r in rows]


def delete_orphan_suppliers(ids):
    """Ίδιο μοτίβο με delete_orphan_machines -- διαγράφει ΜΟΝΟ όσα από τα ids είναι
    ακόμα ορφανά τη στιγμή της διαγραφής, ώστε ένας προμηθευτής που απέκτησε
    τιμολόγιο μετά τη φόρτωση της λίστας να μη χαθεί."""
    ids = [int(i) for i in ids]
    if not ids:
        return {'deleted': 0, 'skipped': 0}
    placeholders = ','.join('?' * len(ids))
    with get_db() as conn:
        cur = conn.execute(
            f'DELETE FROM tbl_suppliers WHERE id IN ({placeholders}) AND id IN '
            f'(SELECT s.id FROM tbl_suppliers s WHERE {_ORPHAN_SUPPLIER_WHERE})',
            ids
        )
    return {'deleted': cur.rowcount, 'skipped': len(ids) - cur.rowcount}


# ── ΑΠΟΡΡΙΦΘΕΝΤΑ (Παράβλεψη) MERGE CANDIDATES — κοινό σε suppliers/machines/description ──
# Το "Παράβλεψη" στο UI έδειχνε να δουλεύει αλλά ήταν καθαρά τοπικό στο DOM -- η
# επόμενη φόρτωση της λίστας ξανάβρισκε το ίδιο candidate, αφού καμία απόφαση δεν
# καταγραφόταν. Ίδιο σκεπτικό με tbl_invoice_reviews: ανθρώπινη απόφαση δεν πρέπει
# να χάνεται όταν η αυτόματη ανίχνευση ξανατρέξει.

def _load_dismissed_keys(kind):
    with get_db() as conn:
        rows = conn.execute(
            'SELECT candidate_key FROM tbl_dismissed_merge_candidates WHERE kind=?', (kind,)
        ).fetchall()
    return {r['candidate_key'] for r in rows}


def dismiss_merge_candidate(kind, candidate_key):
    with get_db() as conn:
        conn.execute(
            'INSERT OR IGNORE INTO tbl_dismissed_merge_candidates (kind, candidate_key, dismissed_at) VALUES (?, ?, ?)',
            (kind, candidate_key, _now())
        )


# ── ΣΥΓΧΩΝΕΥΣΗ ΠΡΟΜΗΘΕΥΤΩΝ (dedup) ────────────────────────────────────────────

_SUPPLIER_NAME_STOPWORDS = {
    'αφοι', 'αφων', 'σια', 'υιοι', 'υιος', 'υιου', 'υιων',
    'ανωνυμη', 'εταιρια', 'εταιρειας', 'ομορρυθμη', 'ετερορρυθμη',
    'ιδιωτικη', 'κεφαλαιουχικη', 'περιορισμενης', 'ευθυνης', 'ike',
}


def _normalize_greek(s):
    # Ίδια λογική με το normalizeGreek() του js/import.js (intake-tool):
    # NFD + αφαίρεση διακριτικών + πεζά + τελικό ς -> σ, ώστε τα tokens να
    # ταιριάζουν ανεξάρτητα από τόνους/κεφαλαία.
    if not s:
        return ''
    decomposed = unicodedata.normalize('NFD', s)
    stripped = ''.join(c for c in decomposed if unicodedata.category(c) != 'Mn')
    return stripped.lower().replace('ς', 'σ').strip()


def _name_tokens(s):
    return {
        w for w in re.split(r'[^a-zα-ω0-9]+', _normalize_greek(s))
        if len(w) >= 3 and w not in _SUPPLIER_NAME_STOPWORDS
    }


def _vat_checksum_valid(vat):
    """Έλεγχος ψηφίου-ελέγχου ελληνικού ΑΦΜ (mod-11 -> mod-10 επί των πρώτων 8
    ψηφίων, το 9ο ψηφίο είναι το check digit). None αν το ΑΦΜ δεν είναι
    ελέγξιμο (λείπει/όχι ακριβώς 9 ψηφία), αλλιώς True/False."""
    if not vat or not re.fullmatch(r'\d{9}', vat):
        return None
    digits = [int(c) for c in vat]
    total = sum(d * (2 ** (8 - i)) for i, d in enumerate(digits[:8]))
    return (total % 11) % 10 == digits[8]


def _hamming_close_vat(a, b):
    if not a or not b or len(a) != len(b) or len(a) < 8:
        return False
    diff = sum(1 for x, y in zip(a, b) if x != y)
    return 0 < diff <= 2


def get_suppliers_with_invalid_vat():
    """Δύο ξεχωριστές κατηγορίες: `bad_checksum` (ΑΦΜ με σωστό μήκος -- 9 ψηφία μετά
    από _normalize_vat -- αλλά λάθος ψηφίο ελέγχου, άρα σίγουρα λάθος καταχωρημένο) και
    `bad_length` (δεν βγαίνουν καθόλου 9 ψηφία -- συνήθως typo/OCR error, αλλά θα
    μπορούσε να είναι και γνήσιο αλλοδαπό ΑΦΜ που το ελληνικό mod-11 checksum δεν το
    ελέγχει καν, γι' αυτό μένει ξεχωριστή, λιγότερο σίγουρη κατηγορία)."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, name, vat_number, notes FROM tbl_suppliers "
            "WHERE vat_number IS NOT NULL AND TRIM(vat_number) <> '' ORDER BY name"
        ).fetchall()
    bad_checksum, bad_length = [], []
    for r in rows:
        norm = _normalize_vat(r['vat_number'])
        if norm and re.fullmatch(r'\d{9}', norm):
            if _vat_checksum_valid(norm) is False:
                bad_checksum.append(dict(r))
        else:
            bad_length.append(dict(r))
    return {'bad_checksum': bad_checksum, 'bad_length': bad_length}


def get_supplier_merge_candidates():
    """Υποψήφιοι προς συγχώνευση προμηθευτές, σε δύο βαθμίδες εμπιστοσύνης:
    STRONG (κοντινά ΑΦΜ όπου το checksum λύνει ποιο είναι σωστό, ΚΑΙ επιπλέον
    υπάρχει έστω κι ελάχιστη ομοιότητα ονόματος) και MEDIUM (επικάλυψη
    ονόματος μόνο, μετά από φιλτράρισμα κοινών tokens).

    Σκόπιμα ΔΕΝ αρκεί μόνο του το ΑΦΜ-hamming-closeness+checksum για STRONG:
    τα ΑΦΜ απονέμονται περίπου διαδοχικά από την εφορία, άσχετα με το όνομα
    της επιχείρησης — δύο εντελώς άσχετοι προμηθευτές μπορεί να έχουν τυχαία
    ΑΦΜ που διαφέρουν κατά 1-2 ψηφία (επιβεβαιώθηκε στην πράξη σε δοκιμή πάνω
    σε αντίγραφο της πραγματικής βάσης — δύο εντελώς διαφορετικές επωνυμίες
    βγήκαν σαν "STRONG" πριν προστεθεί αυτός ο περιορισμός). Το checksum
    χρησιμεύει ΜΟΝΟ για να λύσει ΠΟΙΟ από δύο ήδη-υποψήφια (λόγω ονόματος)
    ΑΦΜ είναι το σωστό — ίδια χρήση με το πώς δούλεψε διαδραστικά με τον
    χρήστη στο χειροκίνητο sweep του 2026-09-05."""
    suppliers = get_all_suppliers()

    name_freq = {}
    tokens_by_id = {}
    for s in suppliers:
        toks = _name_tokens(s['name'])
        tokens_by_id[s['id']] = toks
        for t in toks:
            name_freq[t] = name_freq.get(t, 0) + 1
    # tokens που εμφανίζονται σε >3 προμηθευτές είναι πολύ γενικά (μικρά
    # ονόματα/οικογενειακοί όροι) για να μετράνε σαν σήμα ομοιότητας.
    common_tokens = {t for t, c in name_freq.items() if c > 3}

    candidates = []
    for i, a in enumerate(suppliers):
        for b in suppliers[i + 1:]:
            toks_a = tokens_by_id[a['id']] - common_tokens
            toks_b = tokens_by_id[b['id']] - common_tokens
            overlap = toks_a & toks_b
            min_size = min(len(toks_a), len(toks_b))
            name_match = bool(overlap) and (len(overlap) >= 2 or (len(overlap) == 1 and min_size <= 1))

            vat_resolved = None
            a_vat, b_vat = a.get('vat_number'), b.get('vat_number')
            if a_vat and b_vat and _hamming_close_vat(a_vat, b_vat):
                a_valid = _vat_checksum_valid(a_vat)
                b_valid = _vat_checksum_valid(b_vat)
                if a_valid is True and b_valid is False:
                    vat_resolved = (a, b, a_vat)
                elif b_valid is True and a_valid is False:
                    vat_resolved = (b, a, b_vat)

            if vat_resolved and overlap:
                keep, merge, vat = vat_resolved
                candidates.append(_merge_candidate(keep, merge, 'STRONG',
                    f'ΑΦΜ διαφέρει λίγα ψηφία (checksum επιβεβαιώνει {vat}) '
                    f'+ κοινά tokens ονόματος: {", ".join(sorted(overlap))}'))
            elif name_match:
                # Ο προμηθευτής με το μεγαλύτερο id θεωρείται πιο πρόσφατος·
                # προτείνεται σαν "προς συγχώνευση" απλά ως προεπιλογή — ο
                # χρήστης μπορεί να αντιστρέψει κατεύθυνση στο UI.
                keep, merge = (a, b) if a['id'] < b['id'] else (b, a)
                candidates.append(_merge_candidate(keep, merge, 'MEDIUM',
                    f'κοινά tokens ονόματος: {", ".join(sorted(overlap))}'))

    dismissed = _load_dismissed_keys('supplier')
    candidates = [c for c in candidates if c['dismiss_key'] not in dismissed]

    tier_order = {'STRONG': 0, 'MEDIUM': 1}
    candidates.sort(key=lambda c: tier_order[c['tier']])
    return candidates


def _merge_candidate(keep, merge, tier, reason):
    return {
        'keep_id': keep['id'], 'keep_name': keep['name'], 'keep_vat': keep.get('vat_number'),
        'merge_id': merge['id'], 'merge_name': merge['name'], 'merge_vat': merge.get('vat_number'),
        'tier': tier, 'reason': reason,
        'dismiss_key': f"{keep['id']}:{merge['id']}",
    }


def get_supplier_merge_preview(keep_id, merge_id):
    with get_db() as conn:
        rows = conn.execute(
            'SELECT id, doc_number, doc_date, total_amount FROM tbl_invoices '
            'WHERE supplier_id=? ORDER BY doc_date', (merge_id,)
        ).fetchall()
    return {'invoice_count': len(rows), 'invoices': [dict(r) for r in rows]}


def merge_suppliers(keep_id, merge_id):
    """Τα reassigned τιμολόγια μετονομάζουν το ήδη-συνδεδεμένο PDF τους στο
    ΝΕΟ (keep_id) όνομα προμηθευτή (_sync_pdf_filename) -- πριν αυτό, ένα bulk
    merge προμηθευτών άφηνε πίσω δεκάδες PDF με το πλέον-λάθος, παλιό όνομα."""
    if keep_id == merge_id:
        raise ValueError('Δεν μπορεί να συγχωνευτεί προμηθευτής με τον εαυτό του')
    with get_db() as conn:
        reassigned_ids = [r['id'] for r in conn.execute(
            'SELECT id FROM tbl_invoices WHERE supplier_id=?', (merge_id,)
        ).fetchall()]
        conn.execute(
            'UPDATE tbl_invoices SET supplier_id=? WHERE supplier_id=?',
            (keep_id, merge_id)
        )
        for invoice_id in reassigned_ids:
            _sync_pdf_filename(conn, invoice_id)
        conn.execute('DELETE FROM tbl_suppliers WHERE id=?', (merge_id,))
    return {'reassigned_invoices': len(reassigned_ids)}


def get_description_merge_candidates():
    """Ομάδες περιγραφών (tbl_invoice_items.description) που κανονικοποιούνται στο ίδιο
    κλειδί μέσω _normalize_machine_code — ΙΔΙΑ λογική με _canonicalize_description, που
    ήδη εμποδίζει νέα διπλότυπα στο write path. Εδώ βρίσκουμε clusters σε ΗΔΗ υπάρχοντα
    δεδομένα. Ομαδοποίηση με hash σε (category, normalized_code) — O(n), όχι pairwise
    (5.382 distinct descriptions θα ήταν ~14.5M ζεύγη pairwise, πολύ ακριβό)."""
    with get_db() as conn:
        rows = conn.execute(
            'SELECT category, description, COUNT(*) as cnt FROM tbl_invoice_items '
            'WHERE category IS NOT NULL AND description IS NOT NULL '
            'GROUP BY category, description'
        ).fetchall()

    groups = {}
    for r in rows:
        norm = _normalize_machine_code(r['description'])
        if not norm or len(norm) < 3:
            continue
        groups.setdefault((r['category'], norm), []).append(
            {'description': r['description'], 'count': r['cnt']}
        )

    dismissed = _load_dismissed_keys('description')
    candidates = []
    for (category, norm), variants in groups.items():
        if len(variants) < 2:
            continue
        variants.sort(key=lambda v: -v['count'])
        keep, rest = variants[0], variants[1:]
        others = []
        for v in rest:
            key = _description_dismiss_key(category, keep['description'], v['description'])
            if key in dismissed:
                continue
            others.append({**v, 'dismiss_key': key})
        if not others:
            continue
        candidates.append({
            'category': category,
            'keep': keep['description'], 'keep_count': keep['count'],
            'variants': others,
            'affected_rows': sum(v['count'] for v in others),
        })
    candidates.sort(key=lambda c: -c['affected_rows'])
    return candidates


def _description_dismiss_key(category, keep, variant):
    # Hash αντί για απλό join -- η περιγραφή είναι ελεύθερο κείμενο, μπορεί να
    # περιέχει οποιονδήποτε χαρακτήρα (ασφαλές διαχωριστικό ΔΕΝ εγγυάται μοναδικότητα).
    raw = f'{category}\x1f{keep}\x1f{variant}'
    return hashlib.sha1(raw.encode('utf-8')).hexdigest()


def merge_item_descriptions(category, keep, merge_list):
    if not merge_list:
        raise ValueError('Καμία τιμή προς συγχώνευση')
    with get_db() as conn:
        total = 0
        for m in merge_list:
            if m == keep:
                continue
            cur = conn.execute(
                'UPDATE tbl_invoice_items SET description=? WHERE category=? AND description=?',
                (keep, category, m)
            )
            total += cur.rowcount
    return {'updated_rows': total}


def search_item_descriptions(query, limit=300):
    """Αναζήτηση διακριτών περιγραφών γραμμών (category, description) για τον καθαρισμό
    περιγραφών (tab «Περιγραφές» της Διαχείρισης) -- μόνο ανάγνωση, δεν αλλάζει τίποτα.
    Η αναζήτηση δουλεύει στο ΙΔΙΟ κανονικοποιημένο κλειδί με το _canonicalize_description
    (κεφαλαία/τόνοι/κενά/παύλες/ελληνικά-λατινικά ίδια γράμματα αγνοούνται), άρα «παλετ»
    πιάνει «ΠΑΛΕΤΕΣ 80X1.20» και «Παλέτες»· πολλές λέξεις = όλες πρέπει να υπάρχουν, με
    οποιαδήποτε σειρά. Περιλαμβάνει και γραμμές ΧΩΡΙΣ κατηγορία (category NULL), που η λίστα
    υποψηφίων ομαδοποιήσεων αγνοεί. Κάθε αποτέλεσμα: ένα (category, description)."""
    tokens = [t for t in (_normalize_machine_code(w) for w in (query or '').split()) if t]
    if not tokens or sum(len(t) for t in tokens) < 2:
        return {'groups': [], 'total': 0, 'truncated': False}

    with get_db() as conn:
        rows = conn.execute(
            '''SELECT t.category AS category, t.description AS description, i.supplier_id AS supplier_id,
                      COALESCE(s.name, '—') AS supplier, COUNT(*) AS line_count,
                      COUNT(DISTINCT t.invoice_id) AS invoice_count,
                      MIN(i.doc_date) AS date_min, MAX(i.doc_date) AS date_max,
                      SUM(t.value) AS value_sum, MIN(t.unit_price) AS price_min, MAX(t.unit_price) AS price_max
               FROM tbl_invoice_items t
               JOIN tbl_invoices i ON i.id = t.invoice_id
               LEFT JOIN tbl_suppliers s ON s.id = i.supplier_id
               WHERE t.description IS NOT NULL AND t.description != ''
               GROUP BY t.category, t.description, i.supplier_id'''
        ).fetchall()

    key_cache = {}
    groups = {}
    for r in rows:
        desc = r['description']
        key = key_cache.get(desc)
        if key is None:
            key = key_cache[desc] = _normalize_machine_code(desc)
        if not all(t in key for t in tokens):
            continue
        g = groups.setdefault((r['category'], desc), {
            'category': r['category'], 'description': desc, 'line_count': 0, 'invoice_count': 0,
            'date_min': None, 'date_max': None, 'value_sum': 0.0,
            'price_min': None, 'price_max': None, 'suppliers': [],
        })
        g['line_count'] += r['line_count']
        g['invoice_count'] += r['invoice_count']  # ένα τιμολόγιο έχει έναν προμηθευτή -- δεν διπλομετράται
        g['value_sum'] += r['value_sum'] or 0.0
        for field, pick in (('date_min', min), ('price_min', min), ('date_max', max), ('price_max', max)):
            v = r[field]
            if v is not None:
                g[field] = v if g[field] is None else pick(g[field], v)
        g['suppliers'].append((r['supplier'], r['line_count']))

    out = []
    for g in groups.values():
        sups = sorted(g['suppliers'], key=lambda x: -x[1])
        g['supplier_count'] = len(sups)
        g['suppliers'] = [name for name, _ in sups[:3]]
        g['value_sum'] = round(g['value_sum'], 2)
        out.append(g)
    # κατηγορία (NULL τελευταία), μετά περισσότερες γραμμές πρώτα
    out.sort(key=lambda g: (g['category'] is None, g['category'] or '', -g['line_count'], g['description']))
    return {'groups': out[:limit], 'total': len(out), 'truncated': len(out) > limit}


def preview_description_change(items, new_description=None, new_category=None):
    """Προεπισκόπηση (ΜΟΝΟ ανάγνωση) αλλαγής περιγραφής/κατηγορίας σε επιλεγμένες ομάδες
    (category, description): πόσες γραμμές/τιμολόγια θα αλλάξουν πραγματικά -- ομάδες που ήδη
    έχουν την τιμή-στόχο δεν μετράνε. Η εφαρμογή (με αναίρεση) είναι ξεχωριστό βήμα."""
    new_description = (new_description or '').strip() or None
    new_category = (new_category or '').strip() or None
    if not items:
        raise ValueError('Δεν επιλέχθηκε καμία περιγραφή')
    if new_description is None and new_category is None:
        raise ValueError('Δώσε νέα περιγραφή ή νέα κατηγορία')

    selected_lines = 0
    change_lines = 0
    change_invoices = set()
    categories = set()
    unchanged_groups = 0
    with get_db() as conn:
        for it in items:
            cat, desc = it.get('category') or None, it.get('description')
            rows = conn.execute(
                'SELECT id, invoice_id FROM tbl_invoice_items WHERE category IS ? AND description = ?',
                (cat, desc)
            ).fetchall()
            selected_lines += len(rows)
            categories.add(cat)
            same_desc = new_description is None or desc == new_description
            same_cat = new_category is None or cat == new_category
            if same_desc and same_cat:
                unchanged_groups += 1
                continue
            change_lines += len(rows)
            change_invoices.update(r['invoice_id'] for r in rows)
    return {
        'selected_groups': len(items), 'selected_lines': selected_lines,
        'lines_to_change': change_lines, 'invoices_to_change': len(change_invoices),
        'unchanged_groups': unchanged_groups,
        'current_categories': sorted(categories, key=lambda c: (c is None, c or '')),
        'new_description': new_description, 'new_category': new_category,
    }


def apply_description_change(items, new_description=None, new_category=None, expected_lines=None):
    """Εφαρμόζει νέα περιγραφή και/ή κατηγορία στις επιλεγμένες ομάδες (category, description)
    -- σε ΜΙΑ συναλλαγή, καταγράφοντας ανά γραμμή την παλιά τιμή (tbl_description_change_items) ώστε
    να αναιρείται (undo_description_change). Ομάδες που ήδη έχουν την τιμή-στόχο δεν αγγίζονται.
    expected_lines: ο αριθμός γραμμών της προεπισκόπησης· αν τα δεδομένα άλλαξαν στο μεταξύ,
    αρνείται (ξανακάνε προεπισκόπηση) αντί να αλλάξει κάτι που ο χρήστης δεν είδε.
    Όπως και η παλιά ενοποίηση, δεν πειράζει updated_at τιμολογίου (αλλάζει μόνο κείμενο γραμμής)."""
    new_description = (new_description or '').strip() or None
    new_category = (new_category or '').strip() or None
    if not items:
        raise ValueError('Δεν επιλέχθηκε καμία περιγραφή')
    if new_description is None and new_category is None:
        raise ValueError('Δώσε νέα περιγραφή ή νέα κατηγορία')

    with get_db() as conn:
        rows = []  # (item_id, invoice_id, old_description, old_category)
        for it in items:
            cat, desc = it.get('category') or None, it.get('description')
            if (new_description is None or desc == new_description) and (new_category is None or cat == new_category):
                continue  # ήδη στην τιμή-στόχο
            rows += [(r['id'], r['invoice_id'], desc, cat) for r in conn.execute(
                'SELECT id, invoice_id FROM tbl_invoice_items WHERE category IS ? AND description = ?', (cat, desc))]
        if not rows:
            raise ValueError('Δεν υπάρχει τίποτα προς αλλαγή (όλες οι επιλεγμένες έχουν ήδη την τιμή-στόχο ή δεν βρέθηκαν γραμμές)')
        if expected_lines is not None and len(rows) != expected_lines:
            raise ValueError(
                f'Τα δεδομένα άλλαξαν από την προεπισκόπηση (περίμενα {expected_lines} γραμμές, βρέθηκαν {len(rows)}) — '
                'κάνε ξανά προεπισκόπηση.')

        cur = conn.execute(
            'INSERT INTO tbl_description_changes (created_at, new_description, new_category, line_count) VALUES (?, ?, ?, ?)',
            (_now(), new_description, new_category, len(rows)))
        change_id = cur.lastrowid
        conn.executemany(
            'INSERT INTO tbl_description_change_items (change_id, item_id, old_description, old_category) VALUES (?, ?, ?, ?)',
            [(change_id, item_id, old_desc, old_cat) for item_id, _, old_desc, old_cat in rows])
        for item_id, _, old_desc, old_cat in rows:
            conn.execute('UPDATE tbl_invoice_items SET description = ?, category = ? WHERE id = ?',
                         (new_description or old_desc, new_category or old_cat, item_id))
    return {'change_id': change_id, 'updated_rows': len(rows),
            'updated_invoices': len({inv for _, inv, _, _ in rows})}


def list_description_changes(limit=20):
    """Οι πιο πρόσφατες αλλαγές περιγραφών (νεότερη πρώτα), με δείγμα των παλιών τιμών."""
    with get_db() as conn:
        out = []
        for c in conn.execute('SELECT * FROM tbl_description_changes ORDER BY id DESC LIMIT ?', (limit,)).fetchall():
            olds = conn.execute(
                '''SELECT old_category, old_description, new_description, COUNT(*) AS n FROM tbl_description_change_items
                   WHERE change_id = ? GROUP BY old_category, old_description, new_description ORDER BY n DESC''',
                (c['id'],)).fetchall()
            out.append({
                'id': c['id'], 'created_at': c['created_at'], 'new_description': c['new_description'],
                'new_category': c['new_category'], 'line_count': c['line_count'], 'undone_at': c['undone_at'],
                'note': c['note'],
                'old_groups': [{'category': o['old_category'], 'description': o['old_description'],
                                'new_description': o['new_description'], 'count': o['n']} for o in olds[:5]],
                'old_group_count': len(olds),
            })
        return out


def delete_description_change(change_id):
    """Σβήνει ΜΙΑ αλλαγή από το ιστορικό (και τις εγγραφές αναίρεσής της, ON DELETE CASCADE). Δεν αγγίζει τα
    δεδομένα των γραμμών -- μόνο χάνεται η δυνατότητα αναίρεσης αυτής της αλλαγής."""
    with get_db() as conn:
        ch = conn.execute('SELECT id, undone_at FROM tbl_description_changes WHERE id = ?', (change_id,)).fetchone()
        if not ch:
            raise ValueError('Η αλλαγή δεν βρέθηκε')
        n = conn.execute('SELECT COUNT(*) AS n FROM tbl_description_change_items WHERE change_id = ?', (change_id,)).fetchone()['n']
        conn.execute('DELETE FROM tbl_description_changes WHERE id = ?', (change_id,))
    return {'deleted_changes': 1, 'deleted_items': n, 'was_undone': bool(ch['undone_at'])}


def purge_description_changes(only_undone=False, older_than_days=None, dry_run=False):
    """Μαζική εκκαθάριση ιστορικού -- ΜΟΝΟ όταν την ζητήσει ο χρήστης (καμία αυτόματη διαγραφή). Σβήνει τις αλλαγές που
    ταιριάζουν σε ΟΠΟΙΟΔΗΠΟΤΕ από τα κριτήρια: «αναιρεμένες» ή «παλιότερες από Ν ημέρες». dry_run: μόνο μετράει.
    Δεν αγγίζει τα δεδομένα των γραμμών· χάνεται η δυνατότητα αναίρεσης των αλλαγών που σβήνονται."""
    conds, params = [], []
    if only_undone:
        conds.append('undone_at IS NOT NULL')
    if older_than_days not in (None, ''):
        try:
            days = int(older_than_days)
        except (TypeError, ValueError):
            raise ValueError('Οι ημέρες πρέπει να είναι ακέραιος αριθμός')
        if days < 1:
            raise ValueError('Οι ημέρες πρέπει να είναι τουλάχιστον 1')
        conds.append('created_at < ?')
        params.append((datetime.now(timezone.utc) - timedelta(days=days)).isoformat())
    if not conds:
        raise ValueError('Διάλεξε κριτήριο: αναιρεμένες ή παλιότερες από Ν ημέρες')
    where = ' OR '.join(conds)
    with get_db() as conn:
        ids = [r['id'] for r in conn.execute(f'SELECT id FROM tbl_description_changes WHERE {where}', params)]
        items = 0
        if ids:
            marks = ','.join('?' * len(ids))
            items = conn.execute(f'SELECT COUNT(*) AS n FROM tbl_description_change_items WHERE change_id IN ({marks})', ids).fetchone()['n']
            if not dry_run:
                conn.execute(f'DELETE FROM tbl_description_changes WHERE id IN ({marks})', ids)
    return {'changes': len(ids), 'items': items, 'dry_run': bool(dry_run)}


def undo_description_change(change_id):
    """Αναιρεί μια αλλαγή περιγραφής. Ασφαλής: επαναφέρει μόνο γραμμές που ΕΞΑΚΟΛΟΥΘΟΥΝ να έχουν
    ακριβώς την τιμή που έβαλε η αλλαγή· αν η γραμμή άλλαξε από τότε (π.χ. νεότερη αλλαγή ή χειροκίνητη
    διόρθωση) δεν την πειράζει, και αν χάθηκε (σβήστηκε/ξαναγράφτηκε το τιμολόγιο) την αναφέρει."""
    with get_db() as conn:
        ch = conn.execute('SELECT * FROM tbl_description_changes WHERE id = ?', (change_id,)).fetchone()
        if not ch:
            raise ValueError('Η αλλαγή δεν βρέθηκε')
        if ch['undone_at']:
            raise ValueError('Η αλλαγή έχει ήδη αναιρεθεί')
        reverted = changed_since = 0
        for it in conn.execute('SELECT * FROM tbl_description_change_items WHERE change_id = ?', (change_id,)).fetchall():
            cur = conn.execute('SELECT description, category FROM tbl_invoice_items WHERE id = ?', (it['item_id'],)).fetchone()
            if not cur:
                continue  # δεν θα έφτανε εδώ λόγω CASCADE, αλλά ας μην σπάσει αν τα FK είναι κλειστά
            # νέα τιμή ανά γραμμή (κανόνας αντικατάστασης, migration 010) αλλιώς της αλλαγής (009)
            applied_desc = it['new_description'] or ch['new_description'] or it['old_description']
            applied_cat = it['new_category'] or ch['new_category'] or it['old_category']
            if cur['description'] != applied_desc or cur['category'] != applied_cat:
                changed_since += 1
                continue
            conn.execute('UPDATE tbl_invoice_items SET description = ?, category = ? WHERE id = ?',
                         (it['old_description'], it['old_category'], it['item_id']))
            reverted += 1
        conn.execute('UPDATE tbl_description_changes SET undone_at = ? WHERE id = ?', (_now(), change_id))
        missing = ch['line_count'] - reverted - changed_since
    return {'reverted': reverted, 'changed_since': changed_since, 'missing': max(missing, 0)}


# ── ΚΑΝΟΝΕΣ ΑΝΤΙΚΑΤΑΣΤΑΣΗΣ ΠΕΡΙΓΡΑΦΩΝ (regex) ─────────────────────────────────
# Ένας κανόνας = Python re.sub(pattern, replacement) πάνω στην περιγραφή. Χρησιμοποιείται (α) μία φορά πάνω
# σε επιλεγμένες περιγραφές (καθαρισμός, με προεπισκόπηση «παλιά → νέα» και αναίρεση) και (β) ως ΜΟΝΙΜΟΣ κανόνας
# (tbl_description_rules) σε κάθε νέα καταχώριση γραμμής, ώστε το πρότυπο (π.χ. «ΒΙΔΕΣ ΑΤΣ. ΕΞ.») να κρατιέται.

def _compile_rule(pattern):
    if not (pattern or '').strip():
        raise ValueError('Δώσε μοτίβο (regex)')
    try:
        return re.compile(pattern)
    except re.error as e:
        raise ValueError(f'Μη έγκυρο μοτίβο (regex): {e}')


def _apply_description_rules(conn, description):
    """Εφαρμόζει τους ενεργούς μόνιμους κανόνες με τη σειρά id. Ανθεκτικό: ένας χαλασμένος κανόνας
    προσπερνιέται (δεν σπάει την καταχώριση)· ο πίνακας μπορεί να λείπει σε βάση που δεν έχει περάσει migration."""
    try:
        rules = conn.execute('SELECT pattern, replacement FROM tbl_description_rules WHERE active = 1 ORDER BY id').fetchall()
    except sqlite3.OperationalError:
        return description
    for r in rules:
        try:
            description = re.sub(r['pattern'], r['replacement'], description)
        except (re.error, IndexError):
            continue
    return description


def _all_description_groups(conn):
    """Όλα τα διακριτά (category, description) της βάσης -- για κανόνα «σε όλη τη βάση» (scope_all)."""
    return [{'category': r['category'], 'description': r['description']} for r in conn.execute(
        "SELECT DISTINCT category, description FROM tbl_invoice_items WHERE description IS NOT NULL AND description != ''")]


def _rule_changes(conn, items, pattern, replacement):
    """[(category, old, new, [(item_id, invoice_id)])] μόνο για περιγραφές που ΑΛΛΑΖΟΥΝ."""
    rx = _compile_rule(pattern)
    out = []
    for it in items:
        cat, desc = it.get('category') or None, it.get('description')
        if not desc:
            continue
        try:
            new = rx.sub(replacement or '', desc)
        except (re.error, IndexError) as e:
            raise ValueError(f'Μη έγκυρη αντικατάσταση: {e}')
        if new == desc or not new.strip():
            continue
        rows = [(r['id'], r['invoice_id']) for r in conn.execute(
            'SELECT id, invoice_id FROM tbl_invoice_items WHERE category IS ? AND description = ?', (cat, desc))]
        out.append((cat, desc, new, rows))
    return out


def preview_description_rule(items, pattern, replacement, scope_all=False):
    """Προεπισκόπηση (ΜΟΝΟ ανάγνωση) κανόνα: λίστα «παλιά → νέα» ανά περιγραφή που αλλάζει, και αν η νέα
    περιγραφή υπάρχει ήδη στην ίδια κατηγορία (τότε οι γραμμές ενώνονται με υπάρχουσα).
    scope_all: ο κανόνας εφαρμόζεται σε ΟΛΕΣ τις περιγραφές της βάσης (αγνοεί τα items)."""
    if not items and not scope_all:
        raise ValueError('Δεν επιλέχθηκε καμία περιγραφή')
    with get_db() as conn:
        if scope_all:
            items = _all_description_groups(conn)
        changes = _rule_changes(conn, items, pattern, replacement)
        listing, lines, invoices = [], 0, set()
        for cat, old, new, rows in changes:
            existing = conn.execute(
                'SELECT COUNT(*) AS n FROM tbl_invoice_items WHERE category IS ? AND description = ?', (cat, new)).fetchone()['n']
            lines += len(rows)
            invoices.update(inv for _, inv in rows)
            listing.append({'category': cat, 'old': old, 'new': new, 'line_count': len(rows), 'merges_into_existing': existing})
    # Επιλεγμένες που ΔΕΝ ταίριαξαν (για να φαίνεται ΓΙΑΤΙ -- π.χ. κυριολεκτικό regex έναντι «έξυπνης» αναζήτησης)·
    # στο scope_all θα ήταν χιλιάδες, οπότε μόνο ο αριθμός.
    changed_keys = {(cat, old) for cat, old, _, _ in changes}
    unchanged = [] if scope_all else [{'category': it.get('category') or None, 'description': it.get('description')}
                                       for it in items if ((it.get('category') or None), it.get('description')) not in changed_keys]
    return {'selected_groups': len(items), 'groups_to_change': len(changes), 'lines_to_change': lines,
            'invoices_to_change': len(invoices), 'unchanged_groups': len(items) - len(changes),
            'changes': listing[:500], 'truncated': len(listing) > 500, 'unchanged': unchanged[:200]}


def apply_description_rule(items, pattern, replacement, expected_lines=None, save_rule_name=None, scope_all=False):
    """Εφαρμόζει τον κανόνα στις επιλεγμένες περιγραφές -- σε ΜΙΑ συναλλαγή, με καταγραφή της παλιάς ΚΑΙ της
    νέας τιμής ανά γραμμή (αναίρεση όπως η apply_description_change). save_rule_name: αποθήκευση και ως
    ΜΟΝΙΜΟΣ κανόνας για νέες καταχωρήσεις (tbl_description_rules). scope_all: σε ΟΛΕΣ τις περιγραφές της βάσης."""
    if not items and not scope_all:
        raise ValueError('Δεν επιλέχθηκε καμία περιγραφή')
    with get_db() as conn:
        if scope_all:
            items = _all_description_groups(conn)
        changes = _rule_changes(conn, items, pattern, replacement)
        total = sum(len(rows) for _, _, _, rows in changes)
        if total == 0:
            raise ValueError('Ο κανόνας δεν αλλάζει καμία από τις επιλεγμένες περιγραφές')
        if expected_lines is not None and total != expected_lines:
            raise ValueError(f'Τα δεδομένα άλλαξαν από την προεπισκόπηση (περίμενα {expected_lines} γραμμές, '
                             f'βρέθηκαν {total}) — κάνε ξανά προεπισκόπηση.')
        cur = conn.execute(
            'INSERT INTO tbl_description_changes (created_at, new_description, new_category, line_count, note) '
            'VALUES (?, NULL, NULL, ?, ?)', (_now(), total, f'Κανόνας: {pattern}  →  {replacement}'))
        change_id = cur.lastrowid
        invoices = set()
        for cat, old, new, rows in changes:
            for item_id, inv in rows:
                conn.execute(
                    'INSERT INTO tbl_description_change_items (change_id, item_id, old_description, old_category, new_description) '
                    'VALUES (?, ?, ?, ?, ?)', (change_id, item_id, old, cat, new))
                conn.execute('UPDATE tbl_invoice_items SET description = ? WHERE id = ?', (new, item_id))
                invoices.add(inv)
        rule_id = None
        if save_rule_name and save_rule_name.strip():
            rule_id = conn.execute(
                'INSERT INTO tbl_description_rules (name, pattern, replacement, created_at) VALUES (?, ?, ?, ?)',
                (save_rule_name.strip(), pattern, replacement or '', _now())).lastrowid
    return {'change_id': change_id, 'updated_rows': total, 'updated_groups': len(changes),
            'updated_invoices': len(invoices), 'saved_rule_id': rule_id}


def list_description_rules():
    with get_db() as conn:
        return [dict(r) for r in conn.execute('SELECT * FROM tbl_description_rules ORDER BY id').fetchall()]


def add_description_rule(name, pattern, replacement):
    _compile_rule(pattern)
    if not (name or '').strip():
        raise ValueError('Δώσε όνομα κανόνα')
    with get_db() as conn:
        return {'id': conn.execute(
            'INSERT INTO tbl_description_rules (name, pattern, replacement, created_at) VALUES (?, ?, ?, ?)',
            (name.strip(), pattern, replacement or '', _now())).lastrowid}


def set_description_rule_active(rule_id, active):
    with get_db() as conn:
        cur = conn.execute('UPDATE tbl_description_rules SET active = ? WHERE id = ?', (1 if active else 0, rule_id))
        if not cur.rowcount:
            raise ValueError('Ο κανόνας δεν βρέθηκε')


def delete_description_rule(rule_id):
    with get_db() as conn:
        cur = conn.execute('DELETE FROM tbl_description_rules WHERE id = ?', (rule_id,))
        if not cur.rowcount:
            raise ValueError('Ο κανόνας δεν βρέθηκε')


# ── ΤΙΜΟΛΟΓΙΑ ─────────────────────────────────────────────────────────────────

def _pdf_name_set():
    """Τα ονόματα των αρχείων του pdf_store με ΕΝΑ scandir. Σε δίκτυο (NAS/SMB) κάθε
    os.path.exists ανά τιμολόγιο είναι ξεχωριστός γύρος προς τον server (~1 ms τοπικά,
    δεκάδες ms εκτός LAN)· για λίστες χιλιάδων γραμμών το σύνολο κοστίζει μία κλήση."""
    if not PDF_STORE_DIR or not os.path.isdir(PDF_STORE_DIR):
        return set()
    with os.scandir(PDF_STORE_DIR) as it:
        return {e.name for e in it}


def _pdf_available(filename, available=None):
    """available: προϋπολογισμένο σύνολο από _pdf_name_set() — περνάει ΠΑΝΤΑ σε βρόχους."""
    if not filename or not PDF_STORE_DIR:
        return False
    if available is not None:
        return filename in available
    return os.path.exists(os.path.join(PDF_STORE_DIR, filename))


def _row_to_invoice(conn, row):
    inv = dict(row)
    inv['pdf_available'] = _pdf_available(inv.get('source_pdf_filename'))
    items = conn.execute(
        'SELECT * FROM tbl_invoice_items WHERE invoice_id=? ORDER BY id', (inv['id'],)
    ).fetchall()
    inv['items'] = [dict(i) for i in items]
    return inv


def get_invoices(date_from=None, date_to=None, supplier_id=None):
    with get_db() as conn:
        q = '''SELECT i.*, s.name as supplier_name FROM tbl_invoices i
               LEFT JOIN tbl_suppliers s ON s.id = i.supplier_id WHERE 1=1'''
        params = []
        if date_from:
            q += ' AND i.doc_date >= ?'
            params.append(date_from)
        if date_to:
            q += ' AND i.doc_date <= ?'
            params.append(date_to)
        if supplier_id:
            q += ' AND i.supplier_id = ?'
            params.append(supplier_id)
        q += ' ORDER BY i.doc_date DESC, i.id DESC'
        rows = conn.execute(q, params).fetchall()
        available = _pdf_name_set()
        out = []
        for r in rows:
            d = dict(r)
            d['pdf_available'] = _pdf_available(d.get('source_pdf_filename'), available)
            out.append(d)
        return out


def get_invoice(invoice_id):
    with get_db() as conn:
        row = conn.execute('SELECT * FROM tbl_invoices WHERE id=?', (invoice_id,)).fetchone()
        if not row:
            raise ValueError('Το τιμολόγιο δεν βρέθηκε')
        return _row_to_invoice(conn, row)


def _find_duplicate(conn, header, exclude_id=None):
    """Ελέγχει αν υπάρχει ήδη τιμολόγιο με ίδιο (doc_number, doc_date, supplier_id).
    Ο προμηθευτής συγκρίνεται ήδη-resolved ως id (μέσω _find_or_create_supplier),
    οπότε δεν χρειάζεται ξεχωριστή κανονικοποίηση ονόματος εδώ (σε αντίθεση με του
    πρώην fuel domain's _find_duplicate, που συνέκρινε raw supplier_name string)."""
    doc_number = header.get('doc_number')
    doc_date = header.get('doc_date')
    supplier_id = header.get('supplier_id')
    if not doc_number or not doc_date or not supplier_id:
        return None
    rows = conn.execute(
        'SELECT * FROM tbl_invoices WHERE doc_number=? AND doc_date=? AND supplier_id=?',
        (doc_number, doc_date, supplier_id)
    ).fetchall()
    for row in rows:
        if exclude_id is not None and row['id'] == exclude_id:
            continue
        if _is_distinct_document(row['doc_type'], row['total_amount'],
                                 header.get('doc_type'), header.get('total_amount')):
            continue
        return row
    return None


def _is_distinct_document(type_a, total_a, type_b, total_b):
    """Δύο παραστατικά με ίδιο προμηθευτή/αριθμό/ημερομηνία είναι ΞΕΧΩΡΙΣΤΑ (όχι διπλότυπα)
    όταν διαφέρουν ΚΑΙ ο τύπος ΚΑΙ το σύνολο -- π.χ. ΤΔΑ 612 (34,72€) και ΤΠΥ 612 (372€) του
    ΔΙΔΗ, 02/04/2025: οι δύο σειρές έχουν ξεχωριστή αρίθμηση και βγήκαν με τον ίδιο αριθμό
    (2026-10-09). Ο τύπος μόνος του δεν αρκεί: μια διπλή σάρωση του ίδιου χαρτιού με αλλαγμένη
    ανάγνωση τύπου έχει το ίδιο σύνολο και πρέπει να πιάνεται. Λείπει τύπος ή σύνολο → διπλότυπο."""
    type_a, type_b = canonical_doc_type(type_a), canonical_doc_type(type_b)
    if not type_a or not type_b or type_a == type_b:
        return False
    try:
        return round(float(total_a), 2) != round(float(total_b), 2)
    except (TypeError, ValueError):
        return False


def _insert_invoice(conn, header, items):
    duplicate = _find_duplicate(conn, header)
    if duplicate is not None:
        raise ValueError(
            f'Πιθανό διπλότυπο — υπάρχει ήδη τιμολόγιο id={duplicate["id"]} '
            f'({duplicate["doc_date"]}, σύνολο {duplicate["total_amount"]}) με ίδιο '
            f'αριθμό παραστατικού, ημερομηνία και προμηθευτή.'
        )
    now = _now()
    cur = conn.execute(
        '''INSERT INTO tbl_invoices
           (supplier_id, doc_type, doc_number, doc_date, doc_time, customer_name, customer_vat,
            customer_doy, customer_address, customer_phone,
            net_amount, vat_amount, total_amount, payment_method, notes, source_pdf_filename,
            created_at, updated_at, ref_doc_number, ref_doc_date, own_doc_number)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
        (header.get('supplier_id'), canonical_doc_type(header.get('doc_type')), header.get('doc_number'),
         header['doc_date'], header.get('doc_time'), header.get('customer_name'),
         header.get('customer_vat'), header.get('customer_doy'), header.get('customer_address'),
         header.get('customer_phone'), header.get('net_amount'), header.get('vat_amount'),
         header.get('total_amount'), header.get('payment_method'), header.get('notes'),
         header.get('source_pdf_filename'), now, now,
         canonical_ref_doc(header.get('ref_doc_number')), canonical_ref_date(header.get('ref_doc_date')),
         canonical_own_doc(header.get('own_doc_number')))
    )
    invoice_id = cur.lastrowid
    for it in (items or []):
        conn.execute(
            '''INSERT INTO tbl_invoice_items
               (invoice_id, code, description, unit, quantity, unit_price, value, vat_pct,
                category, machine_id, efk_eligible)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (invoice_id, it.get('code'), it.get('description') or '', canonical_unit(it.get('unit')),
             it.get('quantity'), it.get('unit_price'), it.get('value'), it.get('vat_pct'),
             it.get('category'), it.get('machine_id'), bool(it.get('efk_eligible')))
        )
    return invoice_id


def add_invoice(header, items=None):
    with get_db() as conn:
        return _insert_invoice(conn, header, items)


def update_invoice(invoice_id, header, items=None):
    """items με 'id' (υπάρχουσα γραμμή) γίνονται UPDATE in-place — κρατάει
    σταθερό το id ώστε τυχόν tbl_bulk_pools.invoice_item_id FK να μην κοπεί
    (ON DELETE CASCADE θα διέγραφε αθόρυβα το ιστορικό διαμοιρασμού). items
    χωρίς 'id' εισάγονται ως νέα. Γραμμές που υπήρχαν αλλά δεν εμφανίζονται
    καθόλου στη νέα λίστα διαγράφονται — ίδια συμπεριφορά "πλήρης
    αντικατάσταση" με πριν για callers που δεν στέλνουν ποτέ 'id' (π.χ. το
    ήδη υπάρχον native UI του invoicebook).

    source_pdf_filename: αν το header ΔΕΝ έχει καθόλου το κλειδί, κρατιέται το
    υπάρχον -- το native invoice form του invoicebook δεν το στέλνει, και πριν
    κάθε αποθήκευση από εκεί μηδένιζε σιωπηλά τη σύνδεση (το αρχείο έμενε ορφανό
    στο pdf_store). Ρητό None (π.χ. _resolve_header) συνεχίζει να σημαίνει «χωρίς PDF».

    Μετά το header update, το ήδη-συνδεδεμένο PDF (αν υπάρχει) μετονομάζεται αυτόματα
    στο pdf_store ώστε το filename να συνεχίζει να ταιριάζει με προμηθευτή/ημερομηνία/
    αρ.παραστατικού (βλ. _sync_pdf_filename) -- έτσι μια διόρθωση π.χ. λάθος προμηθευτή
    δεν αφήνει πίσω ένα PDF με το παλιό, πλέον λάθος όνομα."""
    with get_db() as conn:
        if 'source_pdf_filename' not in header:
            row = conn.execute('SELECT source_pdf_filename FROM tbl_invoices WHERE id=?', (invoice_id,)).fetchone()
            header = {**header, 'source_pdf_filename': row['source_pdf_filename'] if row else None}
        # Τα πεδία σχετικών παραστατικών (migration 007) που ο caller δεν στέλνει ΜΕΝΟΥΝ ως έχουν
        # (ίδιο μοτίβο με το source_pdf_filename) — αλλιώς ένα edit από διαδρομή που δεν τα ξέρει θα τα έσβηνε.
        missing_ref = [k for k in ('ref_doc_number', 'ref_doc_date', 'own_doc_number') if k not in header]
        if missing_ref:
            row = conn.execute('SELECT ref_doc_number, ref_doc_date, own_doc_number FROM tbl_invoices WHERE id=?',
                               (invoice_id,)).fetchone()
            header = {**header, **{k: (row[k] if row else None) for k in missing_ref}}
        duplicate = _find_duplicate(conn, header, exclude_id=invoice_id)
        if duplicate is not None:
            raise ValueError(
                f'Πιθανό διπλότυπο — υπάρχει ήδη τιμολόγιο id={duplicate["id"]} '
                f'({duplicate["doc_date"]}, σύνολο {duplicate["total_amount"]}) με ίδιο '
                f'αριθμό παραστατικού, ημερομηνία και προμηθευτή.'
            )
        conn.execute(
            '''UPDATE tbl_invoices SET
               supplier_id=?, doc_type=?, doc_number=?, doc_date=?, doc_time=?,
               customer_name=?, customer_vat=?, customer_doy=?, customer_address=?, customer_phone=?,
               net_amount=?, vat_amount=?, total_amount=?,
               payment_method=?, notes=?, source_pdf_filename=?, updated_at=?,
               ref_doc_number=?, ref_doc_date=?, own_doc_number=?
               WHERE id=?''',
            (header.get('supplier_id'), canonical_doc_type(header.get('doc_type')), header.get('doc_number'),
             header['doc_date'], header.get('doc_time'), header.get('customer_name'),
             header.get('customer_vat'), header.get('customer_doy'), header.get('customer_address'),
             header.get('customer_phone'), header.get('net_amount'), header.get('vat_amount'),
             header.get('total_amount'), header.get('payment_method'), header.get('notes'),
             header.get('source_pdf_filename'), _now(),
             canonical_ref_doc(header.get('ref_doc_number')), canonical_ref_date(header.get('ref_doc_date')),
             canonical_own_doc(header.get('own_doc_number')), invoice_id)
        )
        _sync_pdf_filename(conn, invoice_id)

        keep_ids = set()
        for it in (items or []):
            item_id = it.get('id')
            if item_id:
                conn.execute(
                    '''UPDATE tbl_invoice_items SET code=?, description=?, unit=?, quantity=?,
                       unit_price=?, value=?, vat_pct=?, category=?, machine_id=?, efk_eligible=?
                       WHERE id=? AND invoice_id=?''',
                    (it.get('code'), it.get('description') or '', canonical_unit(it.get('unit')), it.get('quantity'),
                     it.get('unit_price'), it.get('value'), it.get('vat_pct'), it.get('category'),
                     it.get('machine_id'), bool(it.get('efk_eligible')), item_id, invoice_id)
                )
                keep_ids.add(item_id)
            else:
                cur = conn.execute(
                    '''INSERT INTO tbl_invoice_items
                       (invoice_id, code, description, unit, quantity, unit_price, value, vat_pct,
                        category, machine_id, efk_eligible)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (invoice_id, it.get('code'), it.get('description') or '', canonical_unit(it.get('unit')),
                     it.get('quantity'), it.get('unit_price'), it.get('value'), it.get('vat_pct'),
                     it.get('category'), it.get('machine_id'), bool(it.get('efk_eligible')))
                )
                keep_ids.add(cur.lastrowid)

        existing_ids = {r['id'] for r in conn.execute(
            'SELECT id FROM tbl_invoice_items WHERE invoice_id=?', (invoice_id,)
        ).fetchall()}
        for stale_id in existing_ids - keep_ids:
            conn.execute('DELETE FROM tbl_invoice_items WHERE id=?', (stale_id,))


def delete_invoice(invoice_id):
    """Διαγράφει ολόκληρο το τιμολόγιο (header + όλες τις γραμμές του, μέσω
    ON DELETE CASCADE). Μπλοκάρει αν κάποια bulk γραμμή του έχει ήδη
    διαμοιρασμό σε μηχανήματα (tbl_allocations) — το cascade θα το έσβηνε
    αθόρυβα μαζί (ίδιος κίνδυνος με το παλιό update_invoice bug, βλ. πάνω),
    κι αυτό είναι πραγματικό ιστορικό κατανάλωσης, όχι απλά staging data.

    Σβήνει ΚΑΙ το PDF του από το pdf_store (μετά το commit), εκτός αν το ίδιο
    αρχείο το χρησιμοποιεί κι άλλο τιμολόγιο -- πριν έμενε ορφανό σε κάθε
    διαγραφή (βλ. 3 ορφανά 2026-09-23)."""
    with get_db() as conn:
        row = conn.execute('SELECT source_pdf_filename FROM tbl_invoices WHERE id=?', (invoice_id,)).fetchone()
        pdf_filename = row['source_pdf_filename'] if row else None
        alloc_count = conn.execute(
            '''SELECT COUNT(*) FROM tbl_allocations a
               JOIN tbl_bulk_pools p ON p.id = a.pool_id
               JOIN tbl_invoice_items it ON it.id = p.invoice_item_id
               WHERE it.invoice_id = ?''', (invoice_id,)
        ).fetchone()[0]
        if alloc_count:
            raise ValueError(
                f'Δεν διαγράφεται — υπάρχουν {alloc_count} καταχωρημένοι διαμοιρασμοί σε '
                f'μηχανήματα πάνω σε bulk γραμμή αυτού του τιμολογίου. Αναίρεσε πρώτα τους '
                f'διαμοιρασμούς (tab Αποθέματα προς Διαμοιρασμό) αν πραγματικά χρειάζεται διαγραφή.'
            )
        conn.execute('DELETE FROM tbl_invoices WHERE id=?', (invoice_id,))
    return {'pdf_deleted': pdf_filename if _remove_stored_pdf_if_unreferenced(pdf_filename) else None}


def delete_invoice_item(item_id):
    """Διαγράφει ΜΙΑ γραμμή τιμολογίου (όχι όλο το τιμολόγιο) — π.χ. όταν μια
    γραμμή αποδεικνύεται εντελώς λάθος/διπλή κατά τη διόρθωση, όχι απλά με
    λάθος τιμές. Ίδιος έλεγχος ασφαλείας με το delete_invoice: μπλοκάρει αν η
    γραμμή έχει ήδη bulk διαμοιρασμό σε μηχανήματα."""
    with get_db() as conn:
        alloc_count = conn.execute(
            '''SELECT COUNT(*) FROM tbl_allocations a
               JOIN tbl_bulk_pools p ON p.id = a.pool_id
               WHERE p.invoice_item_id = ?''', (item_id,)
        ).fetchone()[0]
        if alloc_count:
            raise ValueError(
                f'Δεν διαγράφεται — υπάρχουν {alloc_count} καταχωρημένοι διαμοιρασμοί σε '
                f'μηχανήματα πάνω σε αυτή τη bulk γραμμή. Αναίρεσε πρώτα τους διαμοιρασμούς '
                f'(tab Αποθέματα προς Διαμοιρασμό) αν πραγματικά χρειάζεται διαγραφή.'
            )
        conn.execute('DELETE FROM tbl_invoice_items WHERE id=?', (item_id,))


def split_invoice_item(item_id, splits):
    """Διασπά μία γραμμή τιμολογίου σε πολλές (π.χ. 4 τεμάχια φίλτρου που πήγαν σε 2
    διαφορετικά μηχανήματα, 2+2) — `splits` = [{'machine_name', 'quantity', 'value'}, ...],
    μήκους >=2. Πριν αγγιχτεί η βάση, απορρίπτει αν sum(quantity)/sum(value) δεν
    ταιριάζουν ΑΚΡΙΒΩΣ (μικρή float ανοχή) με την αρχική γραμμή -- πραγματικό bug που
    βρέθηκε χειροκίνητα σε ένα από τα 3 πρώτα split (invoice 1306, "U12+", 2026-09-17):
    ξεχάστηκε να μειωθεί η αρχική ποσότητα/αξία, το άθροισμα δεν ταίριαζε πια με το
    header total, εντοπίστηκε μόνο αργότερα από reconciliation check. Το πρώτο split
    γίνεται UPDATE στην ΙΔΙΑ γραμμή (id σταθερό, ίδιο σκεπτικό με το update_invoice's
    "preserves item ids on purpose") -- τα υπόλοιπα INSERT νέων γραμμών, αντιγράφοντας
    code/description/unit/vat_pct/category/efk_eligible από την αρχική."""
    if len(splits) < 2:
        raise ValueError('Χρειάζονται τουλάχιστον 2 διαχωρισμοί για split')

    with get_db() as conn:
        item = conn.execute('SELECT * FROM tbl_invoice_items WHERE id=?', (item_id,)).fetchone()
        if not item:
            raise ValueError(f'Δεν βρέθηκε γραμμή id={item_id}')

        pool = conn.execute(
            'SELECT id FROM tbl_bulk_pools WHERE invoice_item_id=?', (item_id,)
        ).fetchone()
        if pool:
            raise ValueError(
                'Δεν διασπάται -- αυτή η γραμμή είναι bulk/έχει ήδη διαμοιρασμό. '
                'Χρησιμοποίησε το tab Αποθέματα προς Διαμοιρασμό αντ\' αυτού.'
            )

        total_qty = sum(s['quantity'] for s in splits)
        total_val = sum(s['value'] for s in splits)
        if item['quantity'] is not None and abs(total_qty - item['quantity']) > 0.001:
            raise ValueError(
                f'Το άθροισμα ποσοτήτων ({total_qty}) δεν ταιριάζει με την αρχική '
                f'ποσότητα ({item["quantity"]})'
            )
        if item['value'] is not None and abs(total_val - item['value']) > 0.01:
            raise ValueError(
                f'Το άθροισμα αξιών ({total_val}) δεν ταιριάζει με την αρχική '
                f'αξία ({item["value"]})'
            )

        new_ids = [item_id]
        first = splits[0]
        machine_id0 = _find_or_create_machine(conn, first.get('machine_name'))
        unit_price0 = (first['value'] / first['quantity']) if first['quantity'] else None
        conn.execute(
            'UPDATE tbl_invoice_items SET quantity=?, unit_price=?, value=?, machine_id=? WHERE id=?',
            (first['quantity'], unit_price0, first['value'], machine_id0, item_id)
        )
        for s in splits[1:]:
            machine_id = _find_or_create_machine(conn, s.get('machine_name'))
            unit_price = (s['value'] / s['quantity']) if s['quantity'] else None
            cur = conn.execute(
                '''INSERT INTO tbl_invoice_items
                   (invoice_id, code, description, unit, quantity, unit_price, value, vat_pct,
                    category, machine_id, efk_eligible)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (item['invoice_id'], item['code'], item['description'], item['unit'],
                 s['quantity'], unit_price, s['value'], item['vat_pct'],
                 item['category'], machine_id, item['efk_eligible'])
            )
            new_ids.append(cur.lastrowid)

        return {'ok': True, 'item_ids': new_ids}


# ── PDF ΣΑΡΩΜΕΝΩΝ ΤΙΜΟΛΟΓΙΩΝ ──────────────────────────────────────────────────
# "Υιοθέτηση" — το αρχείο ΜΕΤΑΚΙΝΕΙΤΑΙ (όχι αντιγραφή) μέσα στο pdf_store της
# εφαρμογής, ώστε να μην εξαρτόμαστε από το αν θα μείνει εκεί που ήταν αρχικά.

_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*]')


def _sanitize_filename(name):
    return _INVALID_FILENAME_CHARS.sub('_', name)


def _build_pdf_filename(conn, invoice_id):
    """Ανθρωπο-αναγνώσιμο όνομα 'yyyy.mm.dd Προμηθευτής (Αρ.Παραστ).pdf' — πρώην
    fuel domain's μοτίβο (βλ. intake-tool), υιοθετημένο εδώ αντί του παλιού
    '{id}_{original_name}' ώστε τα PDF να είναι browsable από τον χειριστή (π.χ. για
    τον φάκελο ΕΦΚ), όχι μόνο εσωτερικά αναγνωρίσιμα."""
    row = conn.execute(
        '''SELECT i.doc_date, i.doc_number, s.name as supplier_name
           FROM tbl_invoices i LEFT JOIN tbl_suppliers s ON s.id = i.supplier_id
           WHERE i.id=?''', (invoice_id,)
    ).fetchone()
    if not row:
        raise ValueError('Το τιμολόγιο δεν βρέθηκε')
    date = (row['doc_date'] or '').replace('/', '-')
    parts = date.split('-')
    date_part = '.'.join(parts) if len(parts) == 3 else (date or 'agnosti-imerominia')
    supplier = _sanitize_filename((row['supplier_name'] or 'Άγνωστος Προμηθευτής').strip())
    doc_number = row['doc_number']
    base = f'{date_part} {supplier}'
    if doc_number:
        base += f' ({_sanitize_filename(str(doc_number))})'
    return base + '.pdf'


def _sync_pdf_filename(conn, invoice_id):
    """Μετά από αλλαγή προμηθευτή/ημερομηνίας/αρ.παραστατικού, το ήδη-συνδεδεμένο
    PDF στο pdf_store μπορεί να μην ταιριάζει πια με τη σύμβαση του
    _build_pdf_filename -- το `update_invoice` το τρέχει μετά από ΚΑΘΕ header
    update ώστε το όνομα αρχείου να μένει σωστό/browsable (βλ. ΓΚΟΥΜΑΣ→ΧΙΟΥΜΑΣ,
    2026-09-25: η αλλαγή προμηθευτή δεν μετονόμαζε το PDF, χρειάστηκε χειροκίνητη
    διόρθωση). Ήσυχα δεν κάνει τίποτα αν δεν υπάρχει καταχωρημένο PDF ή το ίδιο
    το αρχείο λείπει από τον δίσκο -- δεν είναι δουλειά αυτής της συνάρτησης να
    το ξαναδημιουργήσει, μόνο να το κρατήσει σωστά ονομασμένο."""
    row = conn.execute(
        'SELECT source_pdf_filename FROM tbl_invoices WHERE id=?', (invoice_id,)
    ).fetchone()
    old_filename = row['source_pdf_filename'] if row else None
    if not old_filename or not PDF_STORE_DIR:
        return
    old_path = os.path.join(PDF_STORE_DIR, old_filename)
    if not os.path.isfile(old_path):
        return
    new_filename = _build_pdf_filename(conn, invoice_id)
    if new_filename == old_filename:
        return

    stem, ext = os.path.splitext(new_filename)
    dest_path = os.path.join(PDF_STORE_DIR, new_filename)
    counter = 2
    while os.path.exists(dest_path) or conn.execute(
            'SELECT 1 FROM tbl_invoices WHERE source_pdf_filename=? AND id<>? LIMIT 1',
            (os.path.basename(dest_path), invoice_id)).fetchone() is not None:
        dest_path = os.path.join(PDF_STORE_DIR, f'{stem} ({counter}){ext}')
        counter += 1

    os.replace(old_path, dest_path)
    conn.execute(
        'UPDATE tbl_invoices SET source_pdf_filename=? WHERE id=?',
        (os.path.basename(dest_path), invoice_id)
    )


def _same_path(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _in_pdf_store(path):
    return _same_path(os.path.dirname(os.path.abspath(path)), PDF_STORE_DIR)


def _remove_stored_pdf_if_unreferenced(filename):
    """Σβήνει ένα αρχείο του pdf_store ΜΟΝΟ αν κανένα τιμολόγιο δεν το αναφέρει.
    Επιστρέφει True αν σβήστηκε."""
    if not filename or not PDF_STORE_DIR or os.path.basename(filename) != filename:
        return False
    with get_db() as conn:
        if conn.execute('SELECT 1 FROM tbl_invoices WHERE source_pdf_filename=? LIMIT 1', (filename,)).fetchone():
            return False
        conn.execute('DELETE FROM tbl_pdf_hashes WHERE filename=?', (filename,))
    path = os.path.join(PDF_STORE_DIR, filename)
    if os.path.isfile(path):
        os.remove(path)
        return True
    return False


def attach_pdf(invoice_id, source_path):
    """Επισυνάπτει/αντικαθιστά το PDF ενός τιμολογίου στο pdf_store, με όνομα από
    το _build_pdf_filename. Τρεις περιπτώσεις που πριν άφηναν ορφανά/λάθος ονόματα
    (βλ. Τριαντόπουλος 904, 2026-09-23):
    - Αντικατάσταση: το ΠΡΟΗΓΟΥΜΕΝΟ αρχείο του τιμολογίου σβήνεται (αν δεν το
      χρησιμοποιεί άλλο τιμολόγιο) και δεν «πιάνει» το τελικό όνομα -> όχι "(2)".
    - Πηγή ήδη μέσα στο pdf_store (π.χ. ορφανό αρχείο): μετονομάζεται στη θέση
      του, δεν μετράει ως σύγκρουση με τον εαυτό του -> όχι "(3)".
    - Πηγή που είναι το PDF ΑΛΛΟΥ τιμολογίου: αντιγράφεται, δεν μετακινείται
      (αλλιώς θα έμενε εκείνο χωρίς αρχείο)."""
    if not PDF_STORE_DIR:
        raise RuntimeError('PDF_STORE_DIR δεν έχει οριστεί')
    if not os.path.isfile(source_path):
        raise ValueError(f'Το αρχείο δεν βρέθηκε: {source_path}')
    os.makedirs(PDF_STORE_DIR, exist_ok=True)

    with get_db() as conn:
        row = conn.execute('SELECT source_pdf_filename FROM tbl_invoices WHERE id=?', (invoice_id,)).fetchone()
        if not row:
            raise ValueError('Το τιμολόγιο δεν βρέθηκε')
        old_filename = row['source_pdf_filename']
        filename = _build_pdf_filename(conn, invoice_id)
        src_name = os.path.basename(source_path) if _in_pdf_store(source_path) else None
        src_used_by_other = bool(src_name) and conn.execute(
            'SELECT 1 FROM tbl_invoices WHERE source_pdf_filename=? AND id<>? LIMIT 1', (src_name, invoice_id)
        ).fetchone() is not None
        old_used_by_other = bool(old_filename) and conn.execute(
            'SELECT 1 FROM tbl_invoices WHERE source_pdf_filename=? AND id<>? LIMIT 1', (old_filename, invoice_id)
        ).fetchone() is not None

    # Η πηγή περνάει πρώτα από προσωρινό όνομα, ώστε ούτε η ίδια ούτε το παλιό αρχείο
    # να «πιάνουν» το τελικό όνομα κατά την επιλογή του.
    # Σε δίκτυο (NAS) ένα διακοπτόμενο αντίγραφο θα άφηνε κομμένο αρχείο με το τελικό όνομα·
    # γι' αυτό: αντιγραφή σε προσωρινό όνομα → έλεγχος μεγέθους → μετονομασία. Η πηγή
    # σβήνεται ΜΟΝΟ αφού η μετονομασία πετύχει (αποτυχία = η πηγή μένει άθικτη).
    # Πηγή ήδη μέσα στο pdf_store: απλή μετονομασία στον ίδιο φάκελο (ατομική, χωρίς αντίγραφο).
    tmp_path = os.path.join(PDF_STORE_DIR, f'_attach_tmp_{invoice_id}.pdf')
    in_store_rename = (not src_used_by_other) and _in_pdf_store(source_path)
    if in_store_rename:
        os.replace(source_path, tmp_path)
    else:
        try:
            shutil.copy2(source_path, tmp_path)
            if os.path.getsize(tmp_path) != os.path.getsize(source_path):
                raise IOError(f'Ελλιπές αντίγραφο PDF (μέγεθος διαφέρει): {source_path}')
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    try:
        old_path = os.path.join(PDF_STORE_DIR, old_filename) if old_filename else None
        stem, ext = os.path.splitext(filename)
        dest_path = os.path.join(PDF_STORE_DIR, filename)
        counter = 2
        # Το παλιό αρχείο του ΙΔΙΟΥ τιμολογίου δεν είναι σύγκρουση -- αντικαθίσταται.
        # (Μια πηγή που ήταν ήδη στο canonical όνομά της -- π.χ. ορφανό PDF, 2026-09-21 --
        # βρίσκεται πλέον στο tmp_path, οπότε δεν «πιάνει» το όνομα ούτε αυτή.)
        while os.path.exists(dest_path) and not (
                old_path and not old_used_by_other and _same_path(dest_path, old_path)):
            dest_path = os.path.join(PDF_STORE_DIR, f'{stem} ({counter}){ext}')
            counter += 1
        os.replace(tmp_path, dest_path)
    except Exception:
        if in_store_rename:
            if os.path.exists(tmp_path) and not os.path.exists(source_path):
                os.replace(tmp_path, source_path)
        elif os.path.exists(tmp_path):
            os.remove(tmp_path)   # η πηγή δεν έχει αγγιχτεί -- μένει στη θέση της
        raise
    if not in_store_rename and not src_used_by_other:
        os.remove(source_path)    # «μετακίνηση»: η πηγή φεύγει μόνο μετά την επιτυχή μετονομασία
    stored_name = os.path.basename(dest_path)

    with get_db() as conn:
        conn.execute(
            'UPDATE tbl_invoices SET source_pdf_filename=?, updated_at=? WHERE id=?',
            (stored_name, _now(), invoice_id)
        )
        conn.execute('DELETE FROM tbl_pdf_hashes WHERE filename=?', (stored_name,))
    if old_filename and old_filename != stored_name:
        _remove_stored_pdf_if_unreferenced(old_filename)
    return stored_name


# ── ΜΟΝΑΔΕΣ ΜΕΤΡΗΣΗΣ: κανονικό σύνολο + ενοποίηση παραλλαγών ──────────────────
# Το IMPORT_PROMPT ζητάει μόνο L / kg / ΤΕΜ (ελληνικά) / m, αλλά στην πράξη μπήκαν και
# οπτικά ίδιες παραλλαγές με διαφορετικούς χαρακτήρες (321 γραμμές «TEM» με λατινικά,
# imports 29/8–15/9, «KG», «Μ» ελληνικό) — χωρίζουν κάθε άθροισμα/φίλτρο ανά μονάδα στα δύο.
# canonical_unit() τρέχει σε ΚΑΘΕ εγγραφή γραμμής, ώστε να μην ξαναμπαίνουν· οι ήδη
# υπάρχουσες ενοποιούνται από το εργαλείο «Μονάδες» (get_unit_variants/merge_units).
CANONICAL_UNITS = ('L', 'kg', 'ΤΕΜ', 'm')

# Κλειδί: κεφαλαία, χωρίς τόνους/τελείες/κενά, ελληνικά ομοιόμορφα → λατινικά (ίδιο
# _GREEK_LATIN_HOMOGLYPHS με τα μηχανήματα), ώστε «ΤΕΜ»/«TEM»/«τεμ.» να δίνουν το ίδιο.
_UNIT_ALIASES = {
    'L': 'L', 'LT': 'L', 'LTR': 'L', 'LTRS': 'L', 'LITRE': 'L', 'LITER': 'L',
    'ΛIT': 'L', 'ΛITPA': 'L', 'ΛITPO': 'L', 'ΛT': 'L',
    'KG': 'kg', 'KGS': 'kg', 'KIΛ': 'kg', 'KIΛA': 'kg', 'KIΛO': 'kg', 'KΓ': 'kg',
    'TEM': 'ΤΕΜ', 'TEMAXIA': 'ΤΕΜ', 'TEMAXIO': 'ΤΕΜ', 'TMX': 'ΤΕΜ', 'PCS': 'ΤΕΜ', 'PC': 'ΤΕΜ',
    'M': 'm', 'MET': 'm', 'METP': 'm', 'METPA': 'm', 'METPO': 'm', 'MTP': 'm',
}


def _unit_key(unit):
    u = unicodedata.normalize('NFD', unit or '')
    u = ''.join(c for c in u if unicodedata.category(c) != 'Mn').upper()
    return re.sub(r'[.\s]', '', u).translate(_GREEK_LATIN_HOMOGLYPHS)


def canonical_unit(unit):
    """Η κανονική μορφή μιας γνωστής παραλλαγής (TEM→ΤΕΜ, KG→kg, Μ→m)· άγνωστη μονάδα
    (π.χ. m3) μένει όπως ήρθε, κενή → None."""
    if unit is None or not str(unit).strip():
        return None
    unit = str(unit).strip()
    if unit in CANONICAL_UNITS:
        return unit
    return _UNIT_ALIASES.get(_unit_key(unit), unit)


# Όμοια οπτικά λατινικά/κυριλλικά γράμματα → ελληνικά, για τιμές που είναι ΚΥΡΙΩΣ ελληνικό κείμενο
# (π.χ. doc_type «ΔΕΛΤΙΟ ΑΠΟΣТОΛΗΣ» με κυριλλικά Т/О που έβγαλε το AI). Πεζά: μόνο το ο.
_TO_GREEK_HOMOGLYPHS = str.maketrans({
    **dict(zip('ABEHIKMNOPTXYZ', 'ΑΒΕΗΙΚΜΝΟΡΤΧΥΖ')),
    **dict(zip('АВЕНІКМОРТХУ', 'ΑΒΕΗΙΚΜΟΡΤΧΥ')),
    'o': 'ο', 'о': 'ο',
})


# Γνωστές παραλλαγές του ίδιου τίτλου → κανονική μορφή (κλειδί: κεφαλαία χωρίς τόνους).
# Προστίθενται ΜΟΝΟ επιβεβαιωμένα ίδια παραστατικά (2026-10-01: «ΔΕΛΤΙΟ ΑΠΟΣΤΟΛΗΣ» = «Δελτίο
# Αποστολής»)· άγνωστη τιμή μένει όπως ήρθε, δεν γίνεται εικασία.
_DOC_TYPE_ALIASES = {
    'ΔΕΛΤΙΟ ΑΠΟΣΤΟΛΗΣ': 'Δελτίο Αποστολής',
}


def _doc_type_key(doc_type):
    nfd = unicodedata.normalize('NFD', doc_type)
    return ''.join(c for c in nfd if unicodedata.category(c) != 'Mn').upper()


def canonical_doc_type(doc_type):
    """Καθαρίζει το doc_type: trim, μονά κενά και — μόνο σε λέξεις που περιέχουν ήδη ελληνικά
    γράμματα — αντικατάσταση όμοιων λατινικών/κυριλλικών με ελληνικά. Καθαρά λατινικό κείμενο
    μένει όπως ήρθε· δεν γίνεται καμία σημασιολογική ενοποίηση (πεζά/κεφαλαία κ.λπ.)."""
    if doc_type is None:
        return None
    doc_type = re.sub(r'\s+', ' ', str(doc_type)).strip()
    if not doc_type:
        return None
    # Ανά λέξη: διορθώνεται μόνο λέξη που ΜΙΞΕΙ ελληνικά με όμοια λατινικά/κυριλλικά — μια
    # ολόκληρη λατινική λέξη (π.χ. «POS») μένει ανέγγιχτη.
    doc_type = ' '.join(
        w.translate(_TO_GREEK_HOMOGLYPHS) if re.search(r'[Α-Ωα-ωΆ-Ώά-ώ]', w) else w
        for w in doc_type.split(' ')
    )
    return _DOC_TYPE_ALIASES.get(_doc_type_key(doc_type), doc_type)


def canonical_ref_doc(value):
    """«Σχετ. Παραστατικό» όπως τυπώνεται (π.χ. «ΔΙΧΝ - 19586») → «ΔΙΧΝ 19586»: μονά κενά, χωρίς
    παύλα μεταξύ προθέματος και αριθμού (ίδια μορφή με του expvault). Κενό → None."""
    if value is None or not str(value).strip():
        return None
    return re.sub(r'\s+', ' ', re.sub(r'\s*[-–]\s*', ' ', str(value))).strip()


def canonical_own_doc(value):
    """Δικό μας Δ.Α. επιστροφής: όπως το canonical_ref_doc + χωρίς μηδενικά μπροστά από τον
    αριθμό («ΔΕ 010» → «ΔΕ 10»), ώστε ο ίδιος αριθμός να γράφεται πάντα ίδια."""
    value = canonical_ref_doc(value)
    if value is None:
        return None
    m = re.match(r'^(\D+?)\s*0*(\d+)$', value)
    return f'{m.group(1).strip()} {int(m.group(2))}' if m else value


def canonical_ref_date(value):
    """«6/3/2026» ή «06-03-2026» → «2026-03-06» (ISO, όπως doc_date)· ήδη-ISO μένει, κενό → None,
    ό,τι δεν αναγνωρίζεται μένει όπως ήρθε."""
    if value is None or not str(value).strip():
        return None
    value = str(value).strip()
    m = re.match(r'^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})$', value)
    return f'{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}' if m else value


def _unit_script(unit):
    has_latin = bool(re.search(r'[A-Za-z]', unit))
    has_greek = bool(re.search(r'[Α-Ωα-ωΆ-Ώά-ώ]', unit))
    return 'μικτά' if has_latin and has_greek else 'λατινικά' if has_latin else 'ελληνικά' if has_greek else ''


def get_unit_variants():
    """Μονάδες εκτός του κανονικού συνόλου, με πλήθος γραμμών, προτεινόμενη κανονική
    (αν είναι γνωστή παραλλαγή) και σε ποιες κατηγορίες εμφανίζονται. Όχι όσες έχουν
    «Παράβλεψη» (kind 'unit', key = η ίδια η μονάδα)."""
    dismissed = _load_dismissed_keys('unit')
    with get_db() as conn:
        rows = conn.execute(
            """SELECT unit, COUNT(*) AS n, GROUP_CONCAT(DISTINCT COALESCE(category, '—')) AS cats
               FROM tbl_invoice_items WHERE unit IS NOT NULL AND TRIM(unit) <> ''
               GROUP BY unit ORDER BY n DESC"""
        ).fetchall()
    out = []
    for r in rows:
        if r['unit'] in CANONICAL_UNITS or r['unit'] in dismissed:
            continue
        suggested = canonical_unit(r['unit'])
        out.append({
            'unit': r['unit'], 'count': r['n'], 'script': _unit_script(r['unit']),
            'suggested': suggested if suggested in CANONICAL_UNITS else None,
            'categories': (r['cats'] or '').split(','), 'dismiss_key': r['unit'],
        })
    return out


def merge_units(from_unit, to_unit):
    """Όλες οι γραμμές (και τα αποθέματα προς διαμοιρασμό) με μονάδα from_unit → to_unit.
    Μόνο προς κανονική μονάδα — αλλιώς θα δημιουργούσε νέα παραλλαγή."""
    if to_unit not in CANONICAL_UNITS:
        raise ValueError(f'Η μονάδα-στόχος πρέπει να είναι μία από: {", ".join(CANONICAL_UNITS)}')
    if from_unit == to_unit:
        raise ValueError('Ίδια μονάδα')
    with get_db() as conn:
        items = conn.execute('UPDATE tbl_invoice_items SET unit=? WHERE unit=?', (to_unit, from_unit)).rowcount
        pools = conn.execute('UPDATE tbl_bulk_pools SET unit=? WHERE unit=?', (to_unit, from_unit)).rowcount
    return {'items': items, 'pools': pools}


# ── ΙΣΤΟΡΙΚΟ ΕΞΑΓΩΓΩΝ προς εξωτερικά συστήματα (γενικό, target = σύστημα) ──────

def record_invoice_exports(target, invoice_ids, file_name=None, export_id=None, lines_by_invoice=None):
    """Καταγράφει μια εξαγωγή. export_id = αναγνωριστικό της εξαγωγής (γράφεται και στο αρχείο), lines_by_invoice =
    {invoice_id: [{'onoma','posotita'}]} — τι ακριβώς εξήχθη, για σύγκριση με το αποδεικτικό εισαγωγής."""
    now = _now()
    lines_by_invoice = lines_by_invoice or {}
    with get_db() as conn:
        conn.executemany(
            'INSERT INTO tbl_invoice_exports (invoice_id, target, exported_at, file_name, export_id, lines_json) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            [(int(i), target, now, file_name, export_id,
              json.dumps(lines_by_invoice[i], ensure_ascii=False) if i in lines_by_invoice else None)
             for i in invoice_ids]
        )
    return now


def get_invoice_exports(target):
    """{invoice_id: {...}} -- η ΤΕΛΕΥΤΑΙΑ εξαγωγή κάθε τιμολογίου προς το target (exported_at, file_name, export_id,
    import_status/imported_at/import_note/receipt_file του αποδεικτικού εισαγωγής) και πόσες φορές έχει εξαχθεί."""
    with get_db() as conn:
        rows = conn.execute(
            '''SELECT invoice_id, exported_at, file_name, export_id, import_status, imported_at, import_note, receipt_file
               FROM tbl_invoice_exports WHERE target=? ORDER BY exported_at, id''', (target,)
        ).fetchall()
    out = {}
    for r in rows:
        prev = out.get(r['invoice_id'], {'count': 0})
        out[r['invoice_id']] = {
            'exported_at': r['exported_at'], 'file_name': r['file_name'], 'count': prev['count'] + 1,
            'export_id': r['export_id'], 'import_status': r['import_status'], 'imported_at': r['imported_at'],
            'import_note': r['import_note'], 'receipt_file': r['receipt_file'],
        }
    return out


def get_export_rows(export_id):
    """Οι γραμμές ιστορικού μιας εξαγωγής (μία ανά τιμολόγιο) — για τη σύγκριση με το αποδεικτικό εισαγωγής."""
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            'SELECT id, invoice_id, target, lines_json FROM tbl_invoice_exports WHERE export_id=?', (export_id,)
        ).fetchall()]


def set_export_import_status(row_id, status, imported_at, note, receipt_file):
    with get_db() as conn:
        conn.execute(
            'UPDATE tbl_invoice_exports SET import_status=?, imported_at=?, import_note=?, receipt_file=? WHERE id=?',
            (status, imported_at, note, receipt_file, row_id)
        )


def mark_exports_imported(target, invoice_ids, note):
    """Χειροκίνητη επιβεβαίωση εισαγωγής για την ΤΕΛΕΥΤΑΙΑ εξαγωγή κάθε τιμολογίου (π.χ. εξαγωγές που έγιναν πριν υπάρξει
    αποδεικτικό και ελέγχθηκαν με άλλον τρόπο). Γράφει import_status='ok' και το σχόλιο. Επιστρέφει πόσα σημειώθηκαν."""
    n = 0
    now = _now()
    with get_db() as conn:
        for inv in invoice_ids:
            row = conn.execute(
                'SELECT id FROM tbl_invoice_exports WHERE target=? AND invoice_id=? ORDER BY exported_at DESC, id DESC LIMIT 1',
                (target, int(inv))
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE tbl_invoice_exports SET import_status='ok', imported_at=?, import_note=?, receipt_file=NULL WHERE id=?",
                    (now, note, row['id'])
                )
                n += 1
    return n


# ── ΑΡΧΕΙΑ PDF: ορφανά / χαμένα / ίδιο PDF σε πολλά τιμολόγια (Layer 1 dedup) ──
# Layer 1 = ίδιο ΑΚΡΙΒΩΣ αρχείο (SHA256), συμπληρωματικό του Layer 2 (_find_duplicate:
# αρ. παραστατικού+ημερομηνία+προμηθευτής), που χάνει διπλοκαταχωρήσεις όταν το OCR
# διαβάσει διαφορετικά τον αριθμό (βρέθηκαν 3 τέτοιες 2026-09-23, π.χ. «236»/«Κ2 236»).
# ΔΕΝ πιάνει ξανα-σαρώσεις του ίδιου χαρτιού (διαφορετικά bytes). Hash μόνο για αρχεία
# που μοιράζονται μέγεθος με κάποιο άλλο -- ίδιο περιεχόμενο => ίδιο μέγεθος, οπότε τα
# περισσότερα αρχεία δεν χρειάζεται καν να διαβαστούν.

_PDF_TMP_PREFIXES = ('_merge_tmp_', '_attach_tmp_')


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _store_pdf_files():
    """{filename: (size, mtime)} για τα PDF του pdf_store (χωρίς προσωρινά)."""
    if not PDF_STORE_DIR or not os.path.isdir(PDF_STORE_DIR):
        return {}
    files = {}
    for entry in os.scandir(PDF_STORE_DIR):
        if (entry.is_file() and entry.name.lower().endswith('.pdf')
                and not entry.name.startswith(_PDF_TMP_PREFIXES)):
            st = entry.stat()
            files[entry.name] = (st.st_size, st.st_mtime)
    return files


def _cached_hashes(conn, files, names):
    """sha256 για τα names (αρχεία του pdf_store), μέσω tbl_pdf_hashes -- ξαναδιαβάζει
    ένα αρχείο μόνο αν άλλαξε μέγεθος/mtime."""
    cache = {r['filename']: r for r in conn.execute('SELECT * FROM tbl_pdf_hashes').fetchall()}
    out = {}
    for name in names:
        size, mtime = files[name]
        c = cache.get(name)
        if c and c['size'] == size and c['mtime'] == mtime:
            out[name] = c['sha256']
            continue
        sha = _sha256_file(os.path.join(PDF_STORE_DIR, name))
        conn.execute('INSERT OR REPLACE INTO tbl_pdf_hashes (filename, size, mtime, sha256) VALUES (?, ?, ?, ?)',
                     (name, size, mtime, sha))
        out[name] = sha
    return out


def _invoice_pdf_refs(conn):
    rows = conn.execute(
        """SELECT i.id, i.doc_date, i.doc_number, i.total_amount, i.source_pdf_filename,
                  s.name as supplier_name
           FROM tbl_invoices i LEFT JOIN tbl_suppliers s ON s.id = i.supplier_id
           WHERE i.source_pdf_filename IS NOT NULL AND i.source_pdf_filename <> ''
           ORDER BY i.doc_date, i.id"""
    ).fetchall()
    refs = {}
    for r in rows:
        refs.setdefault(r['source_pdf_filename'], []).append(dict(r))
    return refs


def get_pdf_store_report():
    """Ορφανά αρχεία (κανένα τιμολόγιο δεν τα αναφέρει), τιμολόγια με PDF που λείπει,
    και ομάδες τιμολογίων με ΙΔΙΟ ακριβώς PDF (όχι όσες έχουν «Παράβλεψη»)."""
    files = _store_pdf_files()
    dismissed = _load_dismissed_keys('pdf')
    with get_db() as conn:
        refs = _invoice_pdf_refs(conn)
        by_size = {}
        for name, (size, _) in files.items():
            by_size.setdefault(size, []).append(name)
        to_hash = [n for group in by_size.values() if len(group) > 1 for n in group]
        hashes = _cached_hashes(conn, files, to_hash)
        # καθάρισμα cache από αρχεία που δεν υπάρχουν πια
        for (name,) in conn.execute('SELECT filename FROM tbl_pdf_hashes').fetchall():
            if name not in files:
                conn.execute('DELETE FROM tbl_pdf_hashes WHERE filename=?', (name,))

    existing_refs = [f for f in refs if f in files]
    by_hash = {}
    for name in existing_refs:
        if name in hashes:
            by_hash.setdefault(hashes[name], []).append(name)

    orphans = []
    for name in sorted(set(files) - set(refs)):
        same = by_hash.get(hashes.get(name), [])
        orphans.append({
            'filename': name, 'size': files[name][0], 'mtime': files[name][1],
            # ίδιο περιεχόμενο με το PDF κάποιου τιμολογίου -> ασφαλές να σβηστεί
            'same_as_invoices': [inv for f in same for inv in refs[f]],
        })

    missing = [inv for f in sorted(set(refs) - set(files)) for inv in refs[f]]

    duplicates = []
    for sha, names in by_hash.items():
        invoices = [inv for f in names for inv in refs[f]]
        if len(invoices) > 1 and sha not in dismissed:
            duplicates.append({'dismiss_key': sha, 'invoices': invoices})
    # Πολλά τιμολόγια στο ΙΔΙΟ όνομα αρχείου με μοναδικό μέγεθος (χωρίς hash) --
    # επίσης «ίδιο PDF».
    for name in existing_refs:
        if name not in hashes and len(refs[name]) > 1 and f'name:{name}' not in dismissed:
            duplicates.append({'dismiss_key': f'name:{name}', 'invoices': refs[name]})
    duplicates.sort(key=lambda g: g['invoices'][0]['doc_date'] or '')

    return {'total_files': len(files), 'orphans': orphans, 'missing': missing, 'duplicates': duplicates}


def delete_orphan_pdfs(filenames):
    """Σβήνει ΜΟΝΟ όσα από τα filenames είναι ακόμα ορφανά τη στιγμή της διαγραφής."""
    deleted = [f for f in filenames if _remove_stored_pdf_if_unreferenced(f)]
    return {'deleted': len(deleted), 'skipped': len(filenames) - len(deleted)}


def find_invoices_with_same_pdf(paths):
    """Layer 1 έλεγχος πριν την καταχώρηση: τιμολόγια των οποίων το PDF είναι ΙΔΙΟ
    ακριβώς αρχείο με κάποιο από τα paths (source_pdf_path ενός staging row --
    string ή λίστα σελίδων).

    Επιστρέφει {'matches': [...], 'unverified_paths': [...]} -- πριν 2026-09-28
    επέστρεφε γυμνή λίστα matches και αγνοούσε ΣΙΩΠΗΛΑ paths που δεν υπήρχαν πια
    στον δίσκο (π.χ. το staging row έδειχνε σε ήδη καθαρισμένο/μετακινημένο
    ενδιάμεσο αρχείο) -- αυτό επέτρεψε 3 πραγματικά διπλότυπα τιμολόγια να
    καταχωρηθούν χωρίς ΚΑΜΙΑ προειδοποίηση στο UI, ενώ το ίδιο batch σωστά
    προειδοποίησε για τα υπόλοιπα 4 του οποίου το αρχείο υπήρχε ακόμα. Το
    caller (import.js) πρέπει τώρα να προειδοποιεί ξεχωριστά όταν κάτι δεν
    μπόρεσε καν να ελεγχθεί, αντί να το προσπερνάει σαν "κανένα διπλότυπο"."""
    if isinstance(paths, str):
        paths = [paths]
    all_paths = [p for p in (paths or []) if p]
    existing = [p for p in all_paths if os.path.isfile(p)]
    unverified = [p for p in all_paths if p not in existing]
    matches = []
    if existing:
        files = _store_pdf_files()
        with get_db() as conn:
            refs = _invoice_pdf_refs(conn)
            for p in existing:
                size = os.path.getsize(p)
                candidates = [n for n in refs if n in files and files[n][0] == size]
                if not candidates:
                    continue
                sha = _sha256_file(p)
                hashes = _cached_hashes(conn, files, candidates)
                for name in candidates:
                    if hashes[name] == sha:
                        matches.extend(dict(inv, matched_path=p) for inv in refs[name])
    return {'matches': matches, 'unverified_paths': unverified}


def get_invoice_items_by_category(category=None, date_from=None, date_to=None):
    """Μία γραμμή ανά αποτέλεσμα (item), με τα header πεδία του τιμολογίου του
    "flattened" πάνω — ισοδύναμο του πρώην fuel domain's list_invoices(), αλλά σε
    επίπεδο γραμμής (ένα τιμολόγιο μπορεί να συνεισφέρει 0, 1 ή πολλές γραμμές
    στην ίδια κατηγορία). Χρησιμοποιείται από τα tabs Καύσιμα/Επισκευές/... του
    intake-tool για αναζήτηση/περιήγηση/διόρθωση ανά κατηγορία. category=None
    (ή κενό) = καμία στήλωση κατηγορίας — "Όλες" στο UI.
    LEFT JOIN (όχι JOIN) στα items: ένα confirmed τιμολόγιο μπορεί νόμιμα να
    έχει 0 γραμμές (π.χ. staging χωρίς αναγνώσιμο περιεχόμενο, βλ. #9870
    2026-08-26) — με INNER JOIN ένα τέτοιο τιμολόγιο ήταν μόνιμα αόρατο σε
    αυτή τη λίστα παρόλο που υπήρχε κανονικά στη βάση."""
    with get_db() as conn:
        q = '''SELECT it.id as item_id, it.code, it.description, it.unit, it.quantity,
                      it.unit_price, it.value, it.vat_pct, it.category, it.machine_id,
                      it.efk_eligible, m.name as machine_name,
                      i.id as invoice_id, i.doc_type, i.doc_number, i.doc_date, i.doc_time,
                      i.customer_name, i.customer_vat, i.customer_doy, i.customer_address,
                      i.customer_phone, i.net_amount, i.vat_amount, i.total_amount,
                      i.payment_method, i.notes, i.source_pdf_filename, i.created_at,
                      s.name as supplier_name, s.vat_number as supplier_vat
               FROM tbl_invoices i
               LEFT JOIN tbl_invoice_items it ON it.invoice_id = i.id
               LEFT JOIN tbl_suppliers s ON s.id = i.supplier_id
               LEFT JOIN tbl_machines m ON m.id = it.machine_id
               WHERE 1=1'''
        params = []
        if category:
            q += ' AND it.category = ?'
            params.append(category)
        if date_from:
            q += ' AND i.doc_date >= ?'
            params.append(date_from)
        if date_to:
            q += ' AND i.doc_date <= ?'
            params.append(date_to)
        q += ' ORDER BY i.doc_date DESC, i.id DESC'
        rows = conn.execute(q, params).fetchall()
        available = _pdf_name_set()
        out = []
        for r in rows:
            d = dict(r)
            d['pdf_available'] = _pdf_available(d.get('source_pdf_filename'), available)
            out.append(d)
        return out


def list_categories():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT category FROM tbl_invoice_items WHERE category IS NOT NULL AND category != '' ORDER BY category"
        ).fetchall()
        return [r['category'] for r in rows]


# ── ΜΗΧΑΝΗΜΑΤΑ / ΣΤΟΧΟΙ ΔΙΑΜΟΙΡΑΣΜΟΥ ──────────────────────────────────────────
# Απλή λίστα, ίδιο μοτίβο με tbl_suppliers — "Μπιτόνι"/"Απόθεμα" είναι απλά μία
# ακόμα εγγραφή εδώ, όχι πραγματικό μηχάνημα· ο χειριστής προσθέτει ό,τι βολεύει.

def list_machines():
    with get_db() as conn:
        rows = conn.execute('SELECT * FROM tbl_machines ORDER BY name').fetchall()
        return [dict(r) for r in rows]


# Ελληνικά κεφαλαία γράμματα οπτικά πανομοιότυπα με λατινικά (π.χ. πληκτρολόγιο
# σε ελληνικά διάταξη κατά την πληκτρολόγηση πινακίδας μηχανήματος) -- χωρίς
# αυτό, "NHY 7148" (λατινικά) και "ΝΗΥ 7148" (ελληνικά, ίδια εμφάνιση) γίνονται
# δύο ξεχωριστές εγγραφές στο tbl_machines (βλ. dedup sweep, 111 εγγραφές αντί
# για τις πραγματικές μηχανές).
_GREEK_LATIN_HOMOGLYPHS = str.maketrans({
    'Α': 'A', 'Β': 'B', 'Ε': 'E', 'Ζ': 'Z', 'Η': 'H', 'Ι': 'I', 'Κ': 'K',
    'Μ': 'M', 'Ν': 'N', 'Ο': 'O', 'Ρ': 'P', 'Τ': 'T', 'Υ': 'Y', 'Χ': 'X',
})


def _normalize_machine_code(name):
    """Κωδικός μηχανήματος χωρίς μορφοποίηση (κενά/παύλες/παρενθέσεις) και χωρίς
    διάκριση Ελληνικών/Λατινικών ομοιόμορφων γραμμάτων, ώστε "NHY 7148",
    "NHY-7148", "NHY7148", "ΝΗΥ 7148", "ΝΗΥ7148" να αναγνωρίζονται ως το ΙΔΙΟ
    μηχάνημα. Σκόπιμα ΔΕΝ πιάνει γράμματα που απλώς μοιάζουν οπτικά χωρίς να
    είναι το ίδιο γράμμα σε άλλο αλφάβητο (π.χ. "ΝΠΥ" έναντι "ΝΗΥ" -- πιθανό
    typo, όχι σίγουρο ταίριασμα) -- αυτά μένουν για το χειροκίνητο dedup sweep."""
    s = unicodedata.normalize('NFD', name or '')
    s = ''.join(c for c in s if unicodedata.category(c) != 'Mn')
    s = s.upper().translate(_GREEK_LATIN_HOMOGLYPHS)
    return re.sub(r'[^A-Z0-9Α-Ω]', '', s)


def _find_or_create_machine(conn, name):
    if not name:
        return None
    row = conn.execute('SELECT id FROM tbl_machines WHERE name=?', (name,)).fetchone()
    if row:
        return row['id']
    norm = _normalize_machine_code(name)
    if norm:
        for r in conn.execute('SELECT id, name FROM tbl_machines').fetchall():
            if _normalize_machine_code(r['name']) == norm:
                return r['id']
    cur = conn.execute('INSERT INTO tbl_machines (name) VALUES (?)', (name,))
    return cur.lastrowid


def get_machine_merge_candidates():
    """Υποψήφια μηχανήματα προς συγχώνευση -- ΜΟΝΟ exact-normalized-match (ίδιο
    equivalence class με _normalize_machine_code/_find_or_create_machine), σε
    αντίθεση με το supplier tool: το tbl_machines δεν έχει καμία δεύτερη
    ταυτοποίηση σαν το ΑΦΜ, άρα κανένα STRONG tier δεν είναι δυνατό. Η
    πραγματική αξία του dedup sweep 2026-09-06 ήταν κυρίως fuzzy/σημασιολογικό
    ταίριασμα (διάβασμα PDF) -- ρητά εκτός αυτοματισμού, ίδιο με το OCR-
    substitution tier του description/supplier tool. Αναμένονται λίγα ή
    καθόλου αποτελέσματα σε ήδη καθαρισμένα δεδομένα -- το χειροκίνητο merge-
    by-id παραμένει ο κύριος τρόπος χρήσης εδώ."""
    machines = list_machines()
    groups = {}
    for m in machines:
        norm = _normalize_machine_code(m['name'])
        if not norm:
            continue
        groups.setdefault(norm, []).append(m)

    dismissed = _load_dismissed_keys('machine')
    candidates = []
    for group in groups.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda m: m['id'])
        keep, rest = group[0], group[1:]
        others = [
            {'id': o['id'], 'name': o['name'], 'dismiss_key': f"{keep['id']}:{o['id']}"}
            for o in rest if f"{keep['id']}:{o['id']}" not in dismissed
        ]
        if not others:
            continue
        candidates.append({
            'keep_id': keep['id'], 'keep_name': keep['name'],
            'others': others,
        })
    return candidates


# Μορφή ελληνικής πινακίδας: 3 γράμματα ΜΟΝΟ από τα 14 κοινά Ελληνικών/Λατινικών
# (Α Β Ε Ζ Η Ι Κ Μ Ν Ο Ρ Τ Υ Χ — το _normalize_machine_code τα φέρνει ήδη σε λατινικά) + 4
# ψηφία: NHY7148, «ΚΙΗ 2990», «ΝΧΥ-1513» — όχι «CAT 980» (C, 3 ψηφία) ή «NLY 7146» (L δεν
# υπάρχει σε ελληνική πινακίδα). Κανόνας από τον χρήστη 2026-09-23. Ίδιος με το PLATE_RE
# του intake-tool's js/import.js. Οι πινακίδες μηχανημάτων έργων («ΜΕ» + 5 ψηφία) ΣΚΟΠΙΜΑ
# δεν ταιριάζουν: είναι ακριβώς τα δικά μας μηχανήματα-στόχοι, όχι φορτηγά παράδοσης. Αφορά το «μεταφορικό μέσο» λάθος: το Gemini βάζει μερικές φορές ως
# μηχάνημα την πινακίδα του φορτηγού ΠΑΡΑΔΟΣΗΣ του προμηθευτή (πεδία «ΑΡ. ΟΧΗΜΑΤΟΣ»/
# «ΜΕΤΑΦΟΡΙΚΟ ΜΕΣΟ»), όχι το μηχάνημα-στόχο (βλ. ΝΧΥ1513/NLY 7146, sweep 2026-09-17).
_PLATE_RE = re.compile(r'^[ABEZHIKMNOPTYX]{3}\d{4}$')


def _is_plate_code(name):
    return bool(_PLATE_RE.match(_normalize_machine_code(name)))


def get_single_supplier_plate_machines():
    """Μηχανήματα με μορφή πινακίδας που εμφανίζονται σε τιμολόγια ΕΝΟΣ μόνο
    προμηθευτή — το χαρακτηριστικό σημάδι του φορτηγού παράδοσης εκείνου του
    προμηθευτή. Τα πραγματικά οχήματα της εταιρείας (π.χ. NHY7148) εμφανίζονται σε
    πολλούς προμηθευτές. Όχι όσα έχουν «Παράβλεψη» (kind 'plate', key = machine id)."""
    dismissed = _load_dismissed_keys('plate')
    with get_db() as conn:
        machines = [dict(r) for r in conn.execute('SELECT id, name FROM tbl_machines').fetchall()]
        out = []
        for m in machines:
            if not _is_plate_code(m['name']) or str(m['id']) in dismissed:
                continue
            rows = conn.execute(
                '''SELECT i.id AS invoice_id, i.doc_date, i.supplier_id, s.name AS supplier_name,
                          ii.description
                   FROM tbl_invoice_items ii JOIN tbl_invoices i ON i.id = ii.invoice_id
                   LEFT JOIN tbl_suppliers s ON s.id = i.supplier_id
                   WHERE ii.machine_id=? ORDER BY i.doc_date''', (m['id'],)
            ).fetchall()
            if not rows or len({r['supplier_id'] for r in rows}) != 1:
                continue
            descriptions = list(dict.fromkeys(r['description'] for r in rows if r['description']))
            out.append({
                'id': m['id'], 'name': m['name'], 'supplier_name': rows[0]['supplier_name'],
                'line_count': len(rows), 'invoice_count': len({r['invoice_id'] for r in rows}),
                'date_from': rows[0]['doc_date'], 'date_to': rows[-1]['doc_date'],
                'sample_descriptions': descriptions[:5], 'dismiss_key': str(m['id']),
            })
    return out


def get_machine_merge_preview(keep_id, merge_id):
    with get_db() as conn:
        items = conn.execute(
            'SELECT ii.description, ii.category, i.doc_date, i.doc_number '
            'FROM tbl_invoice_items ii JOIN tbl_invoices i ON i.id = ii.invoice_id '
            'WHERE ii.machine_id=? ORDER BY i.doc_date', (merge_id,)
        ).fetchall()
        alloc_count = conn.execute(
            'SELECT COUNT(*) as c FROM tbl_allocations WHERE machine_id=?', (merge_id,)
        ).fetchone()['c']
    return {
        'item_count': len(items), 'allocation_count': alloc_count,
        'items': [dict(r) for r in items[:50]],
    }


def merge_machines(keep_id, merge_id):
    if keep_id == merge_id:
        raise ValueError('Δεν μπορεί να συγχωνευτεί μηχάνημα με τον εαυτό του')
    with get_db() as conn:
        # Δύο FK, όχι ένα -- tbl_allocations (bulk-pool διαμοιρασμός 2ου σταδίου)
        # αναφέρεται σε machine_id ξεχωριστά από τα tbl_invoice_items.
        cur1 = conn.execute('UPDATE tbl_invoice_items SET machine_id=? WHERE machine_id=?', (keep_id, merge_id))
        cur2 = conn.execute('UPDATE tbl_allocations SET machine_id=? WHERE machine_id=?', (keep_id, merge_id))
        conn.execute('DELETE FROM tbl_machines WHERE id=?', (merge_id,))
    return {'reassigned_items': cur1.rowcount, 'reassigned_allocations': cur2.rowcount}


# Ορφανό = καμία αναφορά από ΚΑΝΕΝΑ από τα δύο FK (ίδια δύο με το merge_machines
# παραπάνω). Το merge_machines ήδη διαγράφει το δικό του merge_id -- αυτό καλύπτει
# όλους τους ΑΛΛΟΥΣ δρόμους που αφήνουν μηχάνημα με 0 χρήσεις (χειροκίνητη διόρθωση
# machine_id, διαγραφή τιμολογίου/γραμμής, split-tool).
_ORPHAN_MACHINE_WHERE = (
    'NOT EXISTS (SELECT 1 FROM tbl_invoice_items ii WHERE ii.machine_id = m.id) '
    'AND NOT EXISTS (SELECT 1 FROM tbl_allocations a WHERE a.machine_id = m.id)'
)


def get_orphan_machines():
    with get_db() as conn:
        rows = conn.execute(
            f'SELECT m.id, m.name, m.notes FROM tbl_machines m WHERE {_ORPHAN_MACHINE_WHERE} ORDER BY m.name'
        ).fetchall()
    return [dict(r) for r in rows]


def delete_orphan_machines(ids):
    """Διαγράφει ΜΟΝΟ όσα από τα ids είναι ακόμα ορφανά τη στιγμή της διαγραφής --
    ο έλεγχος ξαναγίνεται μέσα στο ίδιο DELETE, ώστε ένα μηχάνημα που απέκτησε
    γραμμή μετά τη φόρτωση της λίστας (π.χ. από άλλο παράθυρο) να μη χαθεί."""
    ids = [int(i) for i in ids]
    if not ids:
        return {'deleted': 0, 'skipped': 0}
    placeholders = ','.join('?' * len(ids))
    with get_db() as conn:
        cur = conn.execute(
            f'DELETE FROM tbl_machines WHERE id IN ({placeholders}) AND id IN '
            f'(SELECT m.id FROM tbl_machines m WHERE {_ORPHAN_MACHINE_WHERE})',
            ids
        )
    return {'deleted': cur.rowcount, 'skipped': len(ids) - cur.rowcount}


# ── ΕΙΣΑΓΩΓΗ (STAGING) ────────────────────────────────────────────────────────

def _resolve_header(conn, data):
    supplier_id = _find_or_create_supplier(conn, data.get('supplier_name'), data.get('supplier_vat'))
    return {
        'supplier_id': supplier_id,
        'doc_type': data.get('doc_type'),
        'doc_number': data.get('doc_number'),
        'doc_date': data.get('doc_date'),
        'doc_time': data.get('doc_time'),
        'customer_name': data.get('customer_name'),
        'customer_vat': data.get('customer_vat'),
        'customer_doy': data.get('customer_doy'),
        'customer_address': data.get('customer_address'),
        'customer_phone': data.get('customer_phone'),
        'net_amount': data.get('net_amount'),
        'vat_amount': data.get('vat_amount'),
        'total_amount': data.get('total_amount'),
        'payment_method': data.get('payment_method'),
        'notes': data.get('notes'),
        'source_pdf_filename': data.get('source_pdf_filename'),
        # μόνο αν υπάρχουν στο data — αλλιώς το update_invoice διατηρεί ό,τι είναι ήδη αποθηκευμένο
        **{k: data[k] for k in ('ref_doc_number', 'ref_doc_date', 'own_doc_number') if k in data},
    }


def _canonicalize_description(conn, category, description):
    """Ίδια λογική με το _find_or_create_machine (βλ. εκεί) αλλά χωρίς ξεχωριστό
    πίνακα-λεξικό: αντί για "βρες ή φτιάξε" εδώ είναι μόνο "βρες" -- αν ήδη
    υπάρχει γραμμή στην ΙΔΙΑ κατηγορία με description που κανονικοποιείται στο
    ίδιο κλειδί (κενά/παύλες/Ελληνικά-Λατινικά αγνοούνται), επιστρέφει το ήδη
    καταχωρημένο ΑΚΡΙΒΕΣ κείμενο αντί για το νεοεισερχόμενο -- ώστε δύο
    μορφοποιητικά διαφορετικές γραφές του ίδιου προϊόντος να μην ξαναδιχάσουν
    το ίδιο πρόβλημα που είχαμε στα μηχανήματα (βλ. λιπαντικά dedup sweep,
    2026-09-09: "AGRON UTTO SAE 80W 1X18L" έναντι OCR-αλλοιωμένων "AGRON UTTO
    BRE 80W 1X18"/"AGRON SUTTO SAB HOW AXIBL"). Αν δεν βρεθεί τίποτα, μένει
    ΑΝΕΓΓΙΧΤΟ όπως ήρθε -- δεν εφευρίσκουμε νέα μορφή, μόνο ταιριάζουμε με ό,τι
    ήδη υπάρχει (ίδιο conservative tier-1 σκεπτικό)."""
    if not description or not category:
        return description
    exact = conn.execute(
        'SELECT 1 FROM tbl_invoice_items WHERE category=? AND description=? LIMIT 1',
        (category, description)
    ).fetchone()
    if exact:
        return description
    norm = _normalize_machine_code(description)
    if not norm:
        return description
    for r in conn.execute('SELECT DISTINCT description FROM tbl_invoice_items WHERE category=?', (category,)).fetchall():
        if _normalize_machine_code(r['description']) == norm:
            return r['description']
    return description


def _resolve_items(conn, items):
    """machine_id λύνεται από machine_name ΜΟΝΟ όταν το κλειδί υπάρχει (ρητά
    δοσμένο από τον χειριστή/staging JSON) — αλλιώς μένει ό,τι ήδη έχει το item
    dict (π.χ. ήδη-resolved machine_id από γραμμή που διαβάστηκε από τη βάση,
    βλ. update_invoice_from_data). Χωρίς αυτή τη διάκριση, μια αναγγική γραμμή
    θα έχανε το machine_id της κάθε φορά που ενημερώνεται μια ΑΛΛΗ γραμμή του
    ίδιου τιμολογίου."""
    resolved = []
    for it in items:
        r = dict(it)
        if 'machine_name' in r:
            r['machine_id'] = _find_or_create_machine(conn, r.get('machine_name'))
        if r.get('description'):
            # μόνιμοι κανόνες περιγραφής (tbl_description_rules) ΠΡΙΝ την αντιστοίχιση με υπάρχουσα περιγραφή
            r['description'] = _apply_description_rules(conn, r['description'])
        if r.get('description') and r.get('category'):
            r['description'] = _canonicalize_description(conn, r['category'], r['description'])
            # ξανά μετά την αντιστοίχιση: αν η υπάρχουσα περιγραφή που ταίριαξε έχει ακόμα το ΠΑΛΙΟ πρόθεμα
            # (δεν έχει περάσει ο κανόνας από τα παλιά δεδομένα), να μη «διαρρεύσει» στη νέα εγγραφή
            r['description'] = _apply_description_rules(conn, r['description'])
        resolved.append(r)
    return resolved


def _normalize_vat(v):
    """Αγνοεί το πρόθεμα χώρας ("EL") και κενά/παύλες — "EL094119164" και
    "094119164" πρέπει να ταιριάζουν στον ίδιο προμηθευτή (βλ. διπλότυπο
    ΠΑΠΑΝΤΩΝΙΟΥ Α.Β.Ε.Ε., 2026-08-23)."""
    if not v:
        return None
    v = str(v).strip().upper().replace(' ', '').replace('-', '')
    if v.startswith('EL'):
        v = v[2:]
    return v or None


def _find_or_create_supplier(conn, name, vat_number=None):
    """Bug διορθώθηκε 2026-09-24: όταν η εγγραφή βρίσκεται από ΤΑΙΡΙΑΣΜΑ ΟΝΟΜΑΤΟΣ (το
    νέο ΑΦΜ δεν ταίριαξε με καμία υπάρχουσα εγγραφή στο loop παραπάνω), ένα διορθωμένο
    ΑΦΜ χανόταν σιωπηλά -- η συνάρτηση επέστρεφε το ήδη υπάρχον id χωρίς ποτέ να
    ενημερώσει το vat_number του. Αφού το loop παραπάνω ήδη επιβεβαίωσε ότι ΚΑΝΕΝΑΣ
    άλλος προμηθευτής δεν έχει αυτό το ΑΦΜ, είναι ασφαλές να το γράψουμε εδώ (καμία
    σύγκρουση μοναδικότητας)."""
    if not name:
        return None
    row = None
    norm_vat = _normalize_vat(vat_number)
    if norm_vat:
        for r in conn.execute('SELECT id, vat_number FROM tbl_suppliers WHERE vat_number IS NOT NULL'):
            if _normalize_vat(r['vat_number']) == norm_vat:
                row = r
                break
    if not row:
        row = conn.execute('SELECT id, vat_number FROM tbl_suppliers WHERE name=?', (name,)).fetchone()
    if row:
        if vat_number and _normalize_vat(row['vat_number']) != norm_vat:
            conn.execute('UPDATE tbl_suppliers SET vat_number=? WHERE id=?', (vat_number, row['id']))
        return row['id']
    cur = conn.execute(
        'INSERT INTO tbl_suppliers (name, vat_number) VALUES (?, ?)', (name, vat_number or None)
    )
    return cur.lastrowid


def import_staging_rows(rows, batch_label=None, source='csv_import'):
    """rows: λίστα από dict, ένα ανά τιμολόγιο, με προαιρετικό nested 'items'."""
    with get_db() as conn:
        created = []
        for row in rows:
            raw = json.dumps(row, ensure_ascii=False)
            cur = conn.execute(
                '''INSERT INTO tbl_import_staging (batch_label, source, raw_json, status, created_at)
                   VALUES (?, ?, ?, 'pending', ?)''',
                (batch_label, source, raw, _now())
            )
            created.append(cur.lastrowid)
        return created


def get_staging_batch(batch_label=None, status=None):
    with get_db() as conn:
        q = 'SELECT * FROM tbl_import_staging WHERE 1=1'
        params = []
        if batch_label:
            q += ' AND batch_label=?'
            params.append(batch_label)
        if status:
            q += ' AND status=?'
            params.append(status)
        q += ' ORDER BY id'
        rows = conn.execute(q, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d['data'] = json.loads(d['raw_json'])
            out.append(d)
        return out


def update_staging_row(staging_id, patch):
    """Επιτρέπει διόρθωση πεδίων επικεφαλίδας (π.χ. doc_date όταν το AI/OCR δεν το
    διάβασε) σε μια pending γραμμή εισαγωγής, ΠΡΙΝ το confirm -- το confirm_staging_row
    περνάει το doc_date κατευθείαν σε NOT NULL στήλη, οπότε χωρίς αυτό ο χειριστής
    έμενε κολλημένος σε ένα γενικό σφάλμα SQLite χωρίς τρόπο να το διορθώσει από το UI.
    Ενημερώνει μόνο τα κλειδιά επικεφαλίδας του patch μέσα στο αποθηκευμένο raw_json,
    ποτέ τα 'items' (η επεξεργασία γραμμών γίνεται στην προεπισκόπηση, πριν το staging)."""
    with get_db() as conn:
        row = conn.execute('SELECT raw_json, status FROM tbl_import_staging WHERE id=?', (staging_id,)).fetchone()
        if not row:
            raise ValueError('Η εγγραφή εισαγωγής δεν βρέθηκε')
        if row['status'] != 'pending':
            raise ValueError('Η εγγραφή έχει ήδη επεξεργαστεί')
        data = json.loads(row['raw_json'])
        for key, value in patch.items():
            if key == 'items':
                continue
            data[key] = value
        conn.execute(
            'UPDATE tbl_import_staging SET raw_json=? WHERE id=?',
            (json.dumps(data, ensure_ascii=False), staging_id)
        )
        return data


def confirm_staging_row(staging_id):
    """Καλεί ΚΑΙ το attach_pdf αυτόματα αν το staged JSON έχει source_pdf_path — δεν
    βασιζόμαστε πια αποκλειστικά στο front-end (js/import.js) για αυτό, γιατί οτιδήποτε
    κάνει confirm απευθείας μέσω αυτής της συνάρτησης (π.χ. ένα batch-import script πάνω
    στο bridge, χωρίς να περνάει από το Electron UI) παρέκαμπτε σιωπηλά το attach —
    επαναλαμβανόμενο πρόβλημα, βλ. intake-tool's audit-checkpoint memory. Το attach
    τρέχει ΜΕΤΑ το commit (εκτός του with-block) ώστε μια αποτυχία επισύναψης PDF να μην
    κάνει rollback ένα ήδη επιτυχές confirm — το χειροκίνητο "Επισύναψη" στο UI μένει ως
    fallback αν αποτύχει."""
    with get_db() as conn:
        row = conn.execute('SELECT * FROM tbl_import_staging WHERE id=?', (staging_id,)).fetchone()
        if not row:
            raise ValueError('Η εγγραφή εισαγωγής δεν βρέθηκε')
        if row['status'] != 'pending':
            raise ValueError('Η εγγραφή έχει ήδη επεξεργαστεί')
        data = json.loads(row['raw_json'])
        items = data.pop('items', []) or []
        header = _resolve_header(conn, data)
        resolved_items = _resolve_items(conn, items)
        invoice_id = _insert_invoice(conn, header, resolved_items)

        inserted_item_rows = conn.execute(
            'SELECT id FROM tbl_invoice_items WHERE invoice_id=? ORDER BY id', (invoice_id,)
        ).fetchall()
        for item_row, orig_item in zip(inserted_item_rows, items):
            if orig_item.get('bulk'):
                _create_bulk_pool(conn, item_row['id'], orig_item)

        conn.execute("UPDATE tbl_import_staging SET status='confirmed' WHERE id=?", (staging_id,))

    pdf_attach_error = None
    source_pdf_path = data.get('source_pdf_path')
    if source_pdf_path:
        # source_pdf_path: string (1 σελίδα, ιστορικό σχήμα) ή λίστα από strings σε
        # σειρά σελίδων (πολλές φωτογραφίες/σαρώσεις του ίδιου παραστατικού
        # συνδυάστηκαν σε ένα AI call, βλ. TODO.md) -- και στις δύο περιπτώσεις πρέπει
        # να καταλήξει ΕΝΑ attached PDF στο pdf_store.
        paths_given = source_pdf_path if isinstance(source_pdf_path, list) else [source_pdf_path]
        paths = [p for p in paths_given if p and os.path.exists(p)]
        try:
            if len(paths) == 1:
                attach_pdf(invoice_id, paths[0])
            elif len(paths) > 1:
                # Ίδια μηχανή με το "Εργαλείο ένωσης πολυσέλιδων παραστατικών" -- συγχωνεύει
                # τα N PDF σε ένα πολυσέλιδο πριν το attach, καμία ξεχωριστή λογική εδώ.
                _merge_pdfs_and_attach(invoice_id, paths)
            elif paths_given:
                # Κανένα από τα δοσμένα paths δεν βρέθηκε στο δίσκο (π.χ. μετακινήθηκε/
                # διαγράφηκε στο μεταξύ) -- πριν περνούσε εντελώς απαρατήρητο.
                raise FileNotFoundError('δεν βρέθηκε(αν) στο δίσκο: ' + ', '.join(paths_given))
        except Exception as e:
            # Σκόπιμα ΔΕΝ κάνει raise -- το τιμολόγιο έχει ήδη καταχωρηθεί σωστά (commit
            # παραπάνω) και δεν πρέπει να χαθεί επειδή απέτυχε μόνο η επισύναψη PDF. Το
            # σφάλμα γυρνάει στον caller (βλ. pdf_attach_error) ώστε το UI να το δείξει
            # αντί να χάνεται σιωπηλά σε αυτό το print -- βλ. TODO/DONE 2026-09-30: ένα
            # κλειδωμένο πηγαίο PDF άφησε 10+ τιμολόγια χωρίς PDF, ο χειριστής το έμαθε
            # μόνο τυχαία, ώρες μετά.
            print(f'confirm_staging_row: αποτυχία αυτόματης επισύναψης PDF για invoice '
                  f'{invoice_id} ({paths_given}): {e}', file=sys.stderr)
            pdf_attach_error = str(e)

    return {'invoice_id': invoice_id, 'pdf_attach_error': pdf_attach_error}


def reject_staging_row(staging_id):
    with get_db() as conn:
        row = conn.execute('SELECT status FROM tbl_import_staging WHERE id=?', (staging_id,)).fetchone()
        if not row:
            raise ValueError('Η εγγραφή εισαγωγής δεν βρέθηκε')
        if row['status'] != 'pending':
            raise ValueError('Η εγγραφή έχει ήδη επεξεργαστεί')
        conn.execute("UPDATE tbl_import_staging SET status='rejected' WHERE id=?", (staging_id,))


def add_invoice_from_data(data):
    """Ίδιο raw σχήμα (ονόματα προμηθευτή/μηχανήματος, όχι ids) με
    update_invoice_from_data, αλλά για δημιουργία ΝΕΟΥ τιμολογίου — έτσι το ίδιο
    modal του «Περιήγηση» καλύπτει και τη δημιουργία, χωρίς να χρειάζεται
    ξεχωριστό native create form (βλ. TODO/DONE)."""
    with get_db() as conn:
        header = _resolve_header(conn, data)
        resolved_items = _resolve_items(conn, data.get('items') or [])
    return add_invoice(header, resolved_items)


def update_invoice_from_data(invoice_id, data):
    """Ίδιο raw σχήμα με ένα staging row (ονόματα προμηθευτή/μηχανήματος, όχι
    ids) — το UI της διόρθωσης δεν χρειάζεται δική του λογική resolution.
    data['items'] μπορεί να περιέχει είτε ΜΙΑ γραμμή (παλιό μοτίβο: μόνο αυτή
    που επεξεργάζεται ο χειριστής, με 'id' αν είναι ήδη υπάρχουσα — τυχόν
    άλλες γραμμές του ίδιου τιμολογίου διαβάζονται από τη βάση και μένουν
    αμετάβλητες, ίδιο id, βλ. update_invoice — δεν κόβεται το FK τυχόν bulk
    pool τους) είτε ΟΛΕΣ τις γραμμές μαζί (νέο invoice-editor UI). Γραμμές
    ΧΩΡΙΣ 'id' εισάγονται πάντα ως καινούριες — βλ. bug 2026-08-26: πριν
    αυτή τη διόρθωση, μια γραμμή χωρίς 'id' έχανε αθόρυβα κάθε ίχνος της
    (ποτέ δεν έφτανε στο update_invoice), αφού μόνο απευθείας edited_by_id
    (κλειδωμένο σε υπάρχον id) περνούσε στο merged_items — ήταν λανθάνον
    γιατί το παλιό μονο-γραμμής modal πάντα έστελνε 'id'."""
    with get_db() as conn:
        existing_items = [dict(r) for r in conn.execute(
            'SELECT * FROM tbl_invoice_items WHERE invoice_id=? ORDER BY id', (invoice_id,)
        ).fetchall()]
        submitted_items = data.get('items') or []
        new_items = [it for it in submitted_items if not it.get('id')]
        edited_by_id = {it.get('id'): it for it in submitted_items if it.get('id')}
        merged_items = [edited_by_id.pop(ex['id'], ex) for ex in existing_items]
        for it in edited_by_id.values():
            it = dict(it)
            it.pop('id', None)  # δεν ταίριαξε σε υπάρχουσα γραμμή -> νέα εγγραφή
            merged_items.append(it)
        for it in new_items:
            merged_items.append(dict(it))

        header = _resolve_header(conn, data)
        resolved_items = _resolve_items(conn, merged_items)

    update_invoice(invoice_id, header, resolved_items)
    return invoice_id


# ── ΕΝΩΣΗ ΠΟΛΥΣΕΛΙΔΩΝ ΠΑΡΑΣΤΑΤΙΚΩΝ ────────────────────────────────────────────
# Ένα φυσικό πολυσέλιδο έγγραφο μπορεί να καταλήξει σε πάνω από μία staging
# γραμμή (κάθε σελίδα φωτογραφήθηκε/υποβλήθηκε ξεχωριστά) ή σε ένα ήδη
# confirmed τιμολόγιο (μία σελίδα) + μία ή περισσότερες staging γραμμές (οι
# υπόλοιπες σελίδες) — βλ. intake-tool's DONE.md, 2026-09-07 (DIDIS 284,
# ΚΑΥΚΑΣ 0050928). Οι δύο πραγματικές περιπτώσεις διέφεραν στο αν οι πηγές
# είχαν συμπληρωματικά (disjoint) ή επικαλυπτόμενα items — το UI αφήνει τον
# χειριστή να διαλέξει με checkbox το τελικό σύνολο γραμμών, οπότε εδώ είναι
# πάντα "πλήρης αντικατάσταση" (μέσω update_invoice με items χωρίς 'id'), ποτέ
# append· έτσι δεν χρειάζεται να ξεχωρίζουμε τις δύο περιπτώσεις στον κώδικα.

def find_duplicate_invoice(header):
    """Read-only έλεγχος αν υπάρχει ήδη confirmed τιμολόγιο με ίδιο
    (doc_number, doc_date, προμηθευτή) — ίδιο κριτήριο με το _find_duplicate
    που ήδη μπλοκάρει το confirm_staging_row, αλλά καλέσιμο ΠΡΙΝ την
    προσπάθεια confirm (το UI το καλεί when-clicked σε ΕΝΑ staging row, όχι
    eager για όλη τη λίστα — βλ. σχεδιασμό στο πλάνο). Δεν δημιουργεί ποτέ
    προμηθευτή αν δεν βρεθεί (σε αντίθεση με _find_or_create_supplier) — αν ο
    προμηθευτής δεν υπάρχει καν, σίγουρα δεν υπάρχει διπλότυπο."""
    doc_number = header.get('doc_number')
    doc_date = header.get('doc_date')
    if not doc_number or not doc_date:
        return None
    with get_db() as conn:
        supplier_id = None
        norm_vat = _normalize_vat(header.get('supplier_vat'))
        if norm_vat:
            for r in conn.execute('SELECT id, vat_number FROM tbl_suppliers WHERE vat_number IS NOT NULL'):
                if _normalize_vat(r['vat_number']) == norm_vat:
                    supplier_id = r['id']
                    break
        if supplier_id is None and header.get('supplier_name'):
            row = conn.execute(
                'SELECT id FROM tbl_suppliers WHERE name=?', (header['supplier_name'],)
            ).fetchone()
            if row:
                supplier_id = row['id']
        if supplier_id is None:
            return None
        rows = conn.execute(
            '''SELECT i.id, i.doc_number, i.doc_date, i.doc_type, i.total_amount, s.name as supplier_name
               FROM tbl_invoices i JOIN tbl_suppliers s ON s.id = i.supplier_id
               WHERE i.doc_number=? AND i.doc_date=? AND i.supplier_id=?''',
            (doc_number, doc_date, supplier_id)
        ).fetchall()
        for row in rows:
            if not _is_distinct_document(row['doc_type'], row['total_amount'],
                                         header.get('doc_type'), header.get('total_amount')):
                return dict(row)
        return None


CURRENT_PDF_SENTINEL = '__CURRENT_PDF__'  # στη θέση ενός staging row's source_pdf_path μέσα σε
# pdf_paths_in_order -- σημαίνει "το ήδη-συνδεδεμένο PDF του target τιμολογίου εδώ στη σειρά".
# Resolved server-side (δεν εκθέτουμε ποτέ το πραγματικό PDF_STORE_DIR path στο frontend).


def _merge_pdfs_and_attach(invoice_id, pdf_paths_in_order, old_path=None):
    """Ενώνει τα PDF στη δοσμένη σειρά (λίστα paths -- πραγματικά staging
    source_pdf_path, ή/και το CURRENT_PDF_SENTINEL για το τρέχον PDF του
    invoice) σε ένα πολυσέλιδο αρχείο και το επισυνάπτει μέσω attach_pdf.
    old_path (το ΤΡΕΧΟΝ pdf_store αρχείο του invoice, PRIN από οποιαδήποτε
    header/items ενημέρωση) πρέπει να δοθεί από τον caller -- ΔΕΝ μπορεί να
    ξαναδιαβαστεί εδώ από τη βάση, γιατί το merge_documents καλεί πρώτα
    update_invoice, που ήδη μηδενίζει το source_pdf_filename στήλη (βλ.
    update_invoice_from_data's ίδιο-ακριβώς πρόβλημα, λυμένο εκεί με το
    attach_pdf να τρέχει ΜΕΤΑ). Το ΠΑΛΙΟ αρχείο στο pdf_store διαγράφεται
    πριν το attach_pdf ώστε να μην προσθέσει "(2)" στο όνομα. Τα πηγαία
    αρχεία (πλην του ήδη-διαγραμμένου old_path) διαγράφονται μετά την
    επιτυχή ένωση -- ίδιο pattern με το attach_pdf's "μετακίνηση, όχι
    αντιγραφή" σκεπτικό."""
    if not pdf_paths_in_order:
        return None
    from pypdf import PdfWriter
    old_path = os.path.abspath(old_path) if old_path else None

    resolved_paths = [old_path if p == CURRENT_PDF_SENTINEL else p for p in pdf_paths_in_order]
    if any(p is None for p in resolved_paths):
        raise ValueError('Δεν υπάρχει τρέχον συνδεδεμένο PDF για ένωση σε αυτό το τιμολόγιο')

    # Διαβάζει (writer.append) ΟΛΕΣ τις πηγές -- old_path included, αν είναι μία απ' αυτές --
    # πριν διαγραφεί οτιδήποτε, ώστε το merged αρχείο να μη χάσει σελίδες.
    pdf_paths_in_order = resolved_paths
    writer = PdfWriter()
    for p in pdf_paths_in_order:
        writer.append(p)
    os.makedirs(PDF_STORE_DIR, exist_ok=True)
    tmp_path = os.path.join(PDF_STORE_DIR, f'_merge_tmp_{invoice_id}.pdf')
    with open(tmp_path, 'wb') as f:
        writer.write(f)
    writer.close()

    # Τώρα ασφαλές να καθαρίσουμε τα πηγαία αρχεία -- old_path πάντα (ήδη
    # ενσωματωμένο στο merged αρχείο, αλλιώς θα μπλόκαρε το attach_pdf's
    # naming με "(2)"), και κάθε άλλη πηγή (staging pages) που δεν είναι το
    # ήδη-διαγραμμένο old_path.
    if old_path and os.path.exists(old_path):
        os.remove(old_path)
    for p in pdf_paths_in_order:
        ap = os.path.abspath(p)
        if ap != old_path and os.path.exists(p):
            os.remove(p)

    return attach_pdf(invoice_id, tmp_path)


def merge_documents(target_invoice_id, staging_ids, header, items, pdf_paths_in_order):
    """Ενώνει ένα ή περισσότερα staging rows (και προαιρετικά ένα ήδη
    confirmed τιμολόγιο) σε ΕΝΑ τιμολόγιο — header/items έρχονται ήδη
    οριστικοποιημένα από τον χειριστή (raw shape, ίδιο με ένα staging JSON).
    target_invoice_id=None -> δημιουργείται νέο τιμολόγιο (καθαρό staging+
    staging merge)· δοσμένο -> πλήρης αντικατάσταση των γραμμών του (βλ.
    update_invoice). Τα staging_ids που καταναλώθηκαν μαρκάρονται 'merged'
    (όχι 'rejected' — δεν απορρίφθηκαν ως άχρηστα, ενώθηκαν αλλού)."""
    with get_db() as conn:
        header_resolved = _resolve_header(conn, header)
        items_resolved = _resolve_items(conn, items)
        old_pdf_filename = None
        if target_invoice_id:
            row = conn.execute(
                'SELECT source_pdf_filename FROM tbl_invoices WHERE id=?', (target_invoice_id,)
            ).fetchone()
            old_pdf_filename = row['source_pdf_filename'] if row else None
    old_pdf_path = os.path.join(PDF_STORE_DIR, old_pdf_filename) if old_pdf_filename else None

    if target_invoice_id:
        update_invoice(target_invoice_id, header_resolved, items_resolved)
        invoice_id = target_invoice_id
    else:
        with get_db() as conn:
            invoice_id = _insert_invoice(conn, header_resolved, items_resolved)

    if pdf_paths_in_order:
        _merge_pdfs_and_attach(invoice_id, pdf_paths_in_order, old_path=old_pdf_path)

    with get_db() as conn:
        for sid in (staging_ids or []):
            conn.execute("UPDATE tbl_import_staging SET status='merged' WHERE id=?", (sid,))

    return invoice_id


# ── ΜΑΖΙΚΕΣ ΚΑΤΑΧΩΡΗΣΕΙΣ / ΔΙΑΜΟΙΡΑΣΜΟΣ (2 στάδια) ────────────────────────────
# Στάδιο 1: μια bulk καταχώρηση (π.χ. δεξαμενή πετρελαίου) δημιουργεί ένα
# "απόθεμα προς διαμοιρασμό" με remaining_quantity = όλη η αρχική ποσότητα.
# Στάδιο 2: κατανομές προς μηχανήματα/στόχους αφαιρούν από το remaining μέχρι να
# μηδενίσει — ή να κλείσει με υπόλοιπο + υποχρεωτική σημείωση.

def _create_bulk_pool(conn, invoice_item_id, item_data):
    total = item_data.get('quantity')
    if total is None:
        raise ValueError('Δεν μπορεί να δημιουργηθεί απόθεμα προς διαμοιρασμό χωρίς ποσότητα')
    now = _now()
    conn.execute(
        '''INSERT INTO tbl_bulk_pools
           (invoice_item_id, category, unit, total_quantity, remaining_quantity, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)''',
        (invoice_item_id, item_data.get('category'), canonical_unit(item_data.get('unit')), total, total, now, now)
    )


def list_open_bulk_pools():
    """Κάθε pool κουβαλάει και τη λίστα των ήδη-καταχωρημένων κατανομών του
    (allocations, ανά μηχάνημα/ημερομηνία) -- πριν αυτό δεν φαινόταν πουθενά στο
    UI, μόνο το τελικό remaining_quantity (βλ. TODO.md, σχεδιασμός 2026-09-25)."""
    with get_db() as conn:
        rows = conn.execute(
            '''SELECT p.*, it.description, i.doc_date, i.doc_number, s.name as supplier_name
               FROM tbl_bulk_pools p
               JOIN tbl_invoice_items it ON it.id = p.invoice_item_id
               JOIN tbl_invoices i ON i.id = it.invoice_id
               LEFT JOIN tbl_suppliers s ON s.id = i.supplier_id
               WHERE p.closed = 0
               ORDER BY i.doc_date'''
        ).fetchall()
        pools = [dict(r) for r in rows]
        if not pools:
            return pools
        pool_ids = [p['id'] for p in pools]
        placeholders = ','.join('?' * len(pool_ids))
        alloc_rows = conn.execute(
            f'''SELECT a.*, m.name as machine_name
                FROM tbl_allocations a
                LEFT JOIN tbl_machines m ON m.id = a.machine_id
                WHERE a.pool_id IN ({placeholders})
                ORDER BY a.allocation_date, a.id''',
            pool_ids
        ).fetchall()
        by_pool = {}
        for r in alloc_rows:
            by_pool.setdefault(r['pool_id'], []).append(dict(r))
        for p in pools:
            p['allocations'] = by_pool.get(p['id'], [])
        return pools


def list_allocations():
    """Όλες οι κατανομές (ανοιχτών ΚΑΙ κλειστών αποθεμάτων), μία γραμμή ανά κατανομή —
    χρονολογική λίστα για τις Αναφορές, καμία άθροιση (βλ. TODO.md, ιδέα 2026-09-25)."""
    with get_db() as conn:
        rows = conn.execute(
            '''SELECT a.id, a.pool_id, a.allocation_date, a.quantity, a.notes,
                      m.name AS machine_name, p.unit, p.category, p.closed,
                      it.description, i.doc_number, i.doc_date, s.name AS supplier_name
               FROM tbl_allocations a
               JOIN tbl_bulk_pools p ON p.id = a.pool_id
               JOIN tbl_invoice_items it ON it.id = p.invoice_item_id
               JOIN tbl_invoices i ON i.id = it.invoice_id
               LEFT JOIN tbl_suppliers s ON s.id = i.supplier_id
               LEFT JOIN tbl_machines m ON m.id = a.machine_id
               ORDER BY a.allocation_date DESC, a.id DESC'''
        ).fetchall()
        return [dict(r) for r in rows]


def add_allocation(pool_id, machine_name, quantity, allocation_date, notes=None):
    if quantity is None or quantity <= 0:
        raise ValueError('Η ποσότητα κατανομής πρέπει να είναι θετικός αριθμός')
    with get_db() as conn:
        pool = conn.execute('SELECT * FROM tbl_bulk_pools WHERE id=?', (pool_id,)).fetchone()
        if not pool:
            raise ValueError('Το απόθεμα δεν βρέθηκε')
        if pool['closed']:
            raise ValueError('Το απόθεμα είναι ήδη κλειστό')
        if quantity > pool['remaining_quantity']:
            raise ValueError(
                f'Η ποσότητα ({quantity}) ξεπερνά το διαθέσιμο υπόλοιπο ({pool["remaining_quantity"]})'
            )
        machine_id = _find_or_create_machine(conn, machine_name)
        now = _now()
        conn.execute(
            '''INSERT INTO tbl_allocations (pool_id, machine_id, quantity, allocation_date, notes, created_at)
               VALUES (?, ?, ?, ?, ?, ?)''',
            (pool_id, machine_id, quantity, allocation_date, notes, now)
        )
        remaining = pool['remaining_quantity'] - quantity
        conn.execute(
            'UPDATE tbl_bulk_pools SET remaining_quantity=?, updated_at=? WHERE id=?',
            (remaining, now, pool_id)
        )
        return {'remaining_quantity': remaining}


def update_allocation(allocation_id, machine_name, quantity, allocation_date, notes=None):
    """Διόρθωση μιας ήδη-καταχωρημένης κατανομής (π.χ. λάθος ποσότητα/μηχάνημα) --
    προσαρμόζει το remaining_quantity του pool κατά τη ΔΙΑΦΟΡΑ παλιάς/νέας
    ποσότητας, όχι απλή επανεγγραφή (αλλιώς θα διπλομετρούσε ή θα έχανε ποσότητα)."""
    if quantity is None or quantity <= 0:
        raise ValueError('Η ποσότητα κατανομής πρέπει να είναι θετικός αριθμός')
    with get_db() as conn:
        alloc = conn.execute('SELECT * FROM tbl_allocations WHERE id=?', (allocation_id,)).fetchone()
        if not alloc:
            raise ValueError('Η κατανομή δεν βρέθηκε')
        pool = conn.execute('SELECT * FROM tbl_bulk_pools WHERE id=?', (alloc['pool_id'],)).fetchone()
        delta = quantity - alloc['quantity']
        if delta > pool['remaining_quantity']:
            raise ValueError(
                f'Η νέα ποσότητα ({quantity}) ξεπερνά το διαθέσιμο υπόλοιπο '
                f'({pool["remaining_quantity"] + alloc["quantity"]})'
            )
        machine_id = _find_or_create_machine(conn, machine_name)
        conn.execute(
            '''UPDATE tbl_allocations SET machine_id=?, quantity=?, allocation_date=?, notes=?
               WHERE id=?''',
            (machine_id, quantity, allocation_date, notes, allocation_id)
        )
        remaining = pool['remaining_quantity'] - delta
        conn.execute(
            'UPDATE tbl_bulk_pools SET remaining_quantity=?, updated_at=? WHERE id=?',
            (remaining, _now(), pool['id'])
        )
        return {'remaining_quantity': remaining}


def delete_allocation(allocation_id):
    """Διαγραφή μιας κατανομής -- η ποσότητά της επιστρέφει στο remaining_quantity
    του pool της (ίδιο σκεπτικό με το update_allocation, delta = -quantity)."""
    with get_db() as conn:
        alloc = conn.execute('SELECT * FROM tbl_allocations WHERE id=?', (allocation_id,)).fetchone()
        if not alloc:
            raise ValueError('Η κατανομή δεν βρέθηκε')
        pool = conn.execute('SELECT * FROM tbl_bulk_pools WHERE id=?', (alloc['pool_id'],)).fetchone()
        conn.execute('DELETE FROM tbl_allocations WHERE id=?', (allocation_id,))
        remaining = pool['remaining_quantity'] + alloc['quantity']
        conn.execute(
            'UPDATE tbl_bulk_pools SET remaining_quantity=?, updated_at=? WHERE id=?',
            (remaining, _now(), pool['id'])
        )
        return {'remaining_quantity': remaining}


def merge_bulk_pools(keep_id, merge_id):
    """Ενώνει δύο ανοιχτά pools ΙΔΙΑΣ κατηγορίας/μονάδας -- το σενάριο της
    δεξαμενής: παλιό υπόλοιπο + νέα παραλαβή. Δεν αθροίζει απλώς τον αριθμό --
    μεταφέρει τις ΙΔΙΕΣ τις κατανομές (tbl_allocations.pool_id) στο keep_id, ώστε
    το επιζών pool να κουβαλάει ΟΛΟ το ιστορικό (παλιό+νέο) κάτω από το ίδιο id,
    όχι μόνο το άθροισμα. Καμία αλλαγή schema -- ίδιο μοτίβο με merge_suppliers/
    merge_machines (βλ. TODO.md, σχεδιασμός 2026-09-25)."""
    if keep_id == merge_id:
        raise ValueError('Δεν μπορεί να συγχωνευτεί απόθεμα με τον εαυτό του')
    with get_db() as conn:
        keep = conn.execute('SELECT * FROM tbl_bulk_pools WHERE id=?', (keep_id,)).fetchone()
        merge = conn.execute('SELECT * FROM tbl_bulk_pools WHERE id=?', (merge_id,)).fetchone()
        if not keep or not merge:
            raise ValueError('Το απόθεμα δεν βρέθηκε')
        if keep['closed'] or merge['closed']:
            raise ValueError('Δεν μπορεί να συγχωνευτεί κλειστό απόθεμα')
        if (keep['category'] or '') != (merge['category'] or '') or (keep['unit'] or '') != (merge['unit'] or ''):
            raise ValueError(
                f'Διαφορετική κατηγορία/μονάδα — δεν συγχωνεύονται '
                f'({merge["category"]}/{merge["unit"]} vs {keep["category"]}/{keep["unit"]})'
            )
        conn.execute('UPDATE tbl_allocations SET pool_id=? WHERE pool_id=?', (keep_id, merge_id))
        now = _now()
        conn.execute(
            '''UPDATE tbl_bulk_pools SET total_quantity=total_quantity+?, remaining_quantity=remaining_quantity+?,
               updated_at=? WHERE id=?''',
            (merge['total_quantity'], merge['remaining_quantity'], now, keep_id)
        )
        conn.execute(
            '''UPDATE tbl_bulk_pools SET closed=1, remaining_quantity=0,
               close_note=?, updated_at=? WHERE id=?''',
            (f'Συγχωνεύτηκε στο απόθεμα #{keep_id}', now, merge_id)
        )
        updated = conn.execute('SELECT * FROM tbl_bulk_pools WHERE id=?', (keep_id,)).fetchone()
        return dict(updated)


def close_bulk_pool(pool_id, note=None):
    with get_db() as conn:
        pool = conn.execute('SELECT * FROM tbl_bulk_pools WHERE id=?', (pool_id,)).fetchone()
        if not pool:
            raise ValueError('Το απόθεμα δεν βρέθηκε')
        if pool['remaining_quantity'] > 0 and not note:
            raise ValueError('Απαιτείται σημείωση για κλείσιμο με μη μηδενικό υπόλοιπο')
        conn.execute(
            'UPDATE tbl_bulk_pools SET closed=1, close_note=?, updated_at=? WHERE id=?',
            (note, _now(), pool_id)
        )


def delete_bulk_pool(pool_id):
    """Αναιρεί εντελώς τη σήμανση bulk μιας γραμμής — διαφορετικό από
    close_bulk_pool: εκεί (κλείσιμο) μένει ιστορικό "ήταν bulk, τελείωσε/
    ακυρώθηκε", εδώ διαγράφεται η ίδια η bulk-ότητα σαν να μην είχε ποτέ
    σημανθεί (π.χ. λάθος τσεκάρισμα bulk στο confirm μιας μεμονωμένης
    αγοράς). Επιτρέπεται μόνο αν δεν έχει γίνει ΚΑΜΙΑ κατανομή ποτέ —
    διαφορετικά υπάρχει πραγματικό ιστορικό κατανάλωσης που χάνεται σιωπηλά
    (ίδιος κίνδυνος με delete_invoice/delete_invoice_item)."""
    with get_db() as conn:
        pool = conn.execute('SELECT * FROM tbl_bulk_pools WHERE id=?', (pool_id,)).fetchone()
        if not pool:
            raise ValueError('Το απόθεμα δεν βρέθηκε')
        alloc_count = conn.execute(
            'SELECT COUNT(*) FROM tbl_allocations WHERE pool_id=?', (pool_id,)
        ).fetchone()[0]
        if alloc_count:
            raise ValueError(
                f'Δεν αναιρείται — υπάρχουν {alloc_count} καταχωρημένοι διαμοιρασμοί σε '
                f'μηχανήματα πάνω σε αυτό το απόθεμα. Αν πραγματικά χρειάζεται αναίρεση, '
                f'σβήσε πρώτα τους διαμοιρασμούς.'
            )
        conn.execute('DELETE FROM tbl_bulk_pools WHERE id=?', (pool_id,))


# ── ΑΝΑΦΟΡΕΣ ──────────────────────────────────────────────────────────────────

def get_summary(year=None, month=None):
    with get_db() as conn:
        q = '''SELECT strftime('%Y', doc_date) as yr, strftime('%m', doc_date) as mo,
                      COUNT(*) as invoice_count,
                      SUM(net_amount) as net_total, SUM(vat_amount) as vat_total,
                      SUM(total_amount) as grand_total
               FROM tbl_invoices WHERE 1=1'''
        params = []
        if year:
            q += " AND strftime('%Y', doc_date) = ?"
            params.append(str(year))
        if month:
            q += " AND strftime('%m', doc_date) = ?"
            params.append(f'{int(month):02d}')
        q += ' GROUP BY yr, mo ORDER BY yr DESC, mo DESC'
        rows = conn.execute(q, params).fetchall()
        return [dict(r) for r in rows]


# ── ΕΛΕΓΧΟΣ ΠΟΙΟΤΗΤΑΣ / STATUS ──────────────────────────────────────────────

def add_invoice_review(invoice_id, note=None):
    """Χειροκίνητη επιθεώρηση: ο χρήστης είδε αυτό το flagged τιμολόγιο και το
    αφήνει όπως είναι εν γνώσει του — get_flagged_invoices() θα το δείχνει πλέον
    ως severity='reviewed' ανεξάρτητα τι λέει η αυτόματη ταξινόμηση, μέχρι να
    αναιρεθεί ρητά (remove_invoice_review). Ξεχωριστό από τους αυτόματους
    κανόνες, ώστε μια μελλοντική αλλαγή στο heuristic να μην ξαναχάνει την
    ανθρώπινη απόφαση."""
    with get_db() as conn:
        conn.execute('''
            INSERT INTO tbl_invoice_reviews (invoice_id, note, reviewed_at)
            VALUES (?, ?, ?)
            ON CONFLICT(invoice_id) DO UPDATE SET note=excluded.note, reviewed_at=excluded.reviewed_at
        ''', (invoice_id, note, _now()))
    return {'ok': True}


def remove_invoice_review(invoice_id):
    with get_db() as conn:
        conn.execute('DELETE FROM tbl_invoice_reviews WHERE invoice_id=?', (invoice_id,))
    return {'ok': True}


def get_flagged_invoices():
    """Τιμολόγια με πιθανά προβλήματα δεδομένων, ένα πέρασμα πάνω σε όλα τα
    τιμολόγια — μικρό dataset σε αυτή την κλίμακα, δεν χρειάζεται caching.
    Σειρά προτεραιότητας ανά τιμολόγιο: διπλότυπο > σοβαρό > μέτριο.
    - διπλότυπο: ίδιο (doc_number, doc_date, supplier_id) με άλλο τιμολόγιο
      (ίδια λογική με το _find_duplicate(), εδώ ως group query).
    - σοβαρό: υπάρχει γραμμή με "[ΑΓΝΩΣΤΟ" στην περιγραφή (το placeholder
      μοτίβο για δυσανάγνωστες σαρώσεις) ΚΑΙ με τιμή (value όχι None — αν
      είναι κενή δεν υπάρχει αριθμός να είναι λάθος, πέφτει στο no_value_at_all
      μέτριο παρακάτω αντί να θεωρείται αυτόματα σοβαρό μόνο κι μόνο επειδή η
      περιγραφή λέει "[ΑΓΝΩΣΤΟ"), ή SUM(items.value) αποκλίνει από
      το net_amount πέρα από ό,τι θα μπορούσε να εξηγηθεί ως ΕΞΟΔΑ/μεταφορικά
      (>20€ ή >5% του net_amount — το ΕΞΟΔΑ δεν είναι δικό του πεδίο στη
      βάση, μόνο στο τυπωμένο χαρτί, οπότε αυτό είναι ευριστικό όριο), ή
      net_amount+vat_amount αποκλίνει από το total_amount πέρα από το ίδιο
      όριο (ίδια λογική αναντιστοιχίας, άλλο ζευγάρι πεδίων — βλ. bug
      2026-08-27, τιμολόγια όπου το σύνολο στο χαρτί περιλάμβανε κάτι που
      δεν μπήκε ως ξεχωριστή γραμμή), ή γραμμή με vat_pct=24 σε τιμολόγιο
      πριν την 1/6/2016 (ο συντελεστής ΦΠΑ 24% δεν υπήρχε πριν αυτή την
      ημερομηνία στην Ελλάδα — σχεδόν σίγουρα λάθος ανάγνωση του 23%).
    - μέτριο: μικρότερη αναντιστοιχία εντός του παραπάνω ορίου (πιθανό
      ΕΞΟΔΑ, μη επιβεβαιωμένο) σε οποιοδήποτε από τα δύο ζεύγη πεδίων
      παραπάνω, ή γραμμή με ποσότητα αλλά χωρίς τιμή που δεν είναι γνωστή
      νόμιμη εξαίρεση (ΠΕΡΙΒ.ΕΙΣΦΟΡΑ, ή τιμολόγιο χωρίς net_amount συνολικά
      — price-less delivery note, αναμενόμενο), ή καμία γραμμή με value
      καθόλου (πιθανή σκόπιμη συνοπτική καταχώρηση παλιού migration αντί
      για πραγματικό λάθος — δεν αξίζει το "σοβαρό" μιας πραγματικής
      αριθμητικής αναντιστοιχίας).
    - reviewed: ό,τι κι αν θα έλεγε η αυτόματη ταξινόμηση παραπάνω, αν υπάρχει
      εγγραφή στο tbl_invoice_reviews (add_invoice_review) το τιμολόγιο
      εμφανίζεται πάντα ως "reviewed" — ρητή ανθρώπινη επιβεβαίωση ότι το
      είδε κάποιος και το αφήνει όπως είναι, δεν σιωπά τη σημαία, απλά
      αλλάζει κατηγορία σοβαρότητας."""
    with get_db() as conn:
        invoices = conn.execute('''
            SELECT i.id, i.doc_number, i.doc_date, i.doc_type, i.net_amount, i.vat_amount,
                   i.total_amount, s.name as supplier_name
            FROM tbl_invoices i
            LEFT JOIN tbl_suppliers s ON s.id = i.supplier_id
        ''').fetchall()

        # Ίδιο κριτήριο με το _find_duplicate(): ξεχωριστά παραστατικά (διαφορετικός τύπος ΚΑΙ
        # σύνολο, π.χ. ΤΔΑ/ΤΠΥ του ΔΙΔΗ με ίδιο αριθμό) δεν σημαίνονται ως διπλότυπα.
        dup_groups = {}
        for r in conn.execute('''
            SELECT id, doc_type, total_amount, doc_number, doc_date, supplier_id
            FROM tbl_invoices
            WHERE doc_number IS NOT NULL AND doc_number != ''
        '''):
            dup_groups.setdefault((r['doc_number'], r['doc_date'], r['supplier_id']), []).append(r)
        duplicate_ids = set()
        for group in dup_groups.values():
            for a in group:
                if any(a['id'] != b['id'] and not _is_distinct_document(
                        a['doc_type'], a['total_amount'], b['doc_type'], b['total_amount'])
                       for b in group):
                    duplicate_ids.add(a['id'])

        items_by_invoice = {}
        for it in conn.execute(
            'SELECT invoice_id, description, quantity, value, vat_pct FROM tbl_invoice_items'
        ).fetchall():
            items_by_invoice.setdefault(it['invoice_id'], []).append(it)

        reviews = {
            r['invoice_id']: r for r in
            conn.execute('SELECT invoice_id, note, reviewed_at FROM tbl_invoice_reviews').fetchall()
        }

    flagged = []
    for inv in invoices:
        inv_id = inv['id']
        net_amount = inv['net_amount']
        items = items_by_invoice.get(inv_id, [])
        severity = None
        reason = None
        # Πιστωτικά: το πρόσημο είναι ασυνεπές στη βάση (νέα: αρνητική κεφαλίδα + θετικές
        # γραμμές· παλιά: μικτά) — οι έλεγχοι αναντιστοιχίας συγκρίνουν απόλυτες τιμές,
        # αλλιώς κάθε πιστωτικό βγαίνει «σοβαρό» (διαφορά = 2×ποσό).
        is_credit = 'ΠΙΣΤΩΤΙΚ' in (inv['doc_type'] or '').upper()
        if is_credit and net_amount is not None:
            net_amount = abs(net_amount)

        if inv_id in duplicate_ids:
            severity = 'duplicate'
            reason = 'Διπλότυπο (ίδιο doc_number/ημερομηνία/προμηθευτή)'
        else:
            # Μόνο όταν η "[ΑΓΝΩΣΤΟ" γραμμή ΕΧΕΙ κάποια τιμή (πιθανώς αναξιόπιστη — δεν
            # ξέρουμε αν είναι σωστή) μετράει ως σοβαρό. Αν είναι εντελώς χωρίς τιμή, δεν
            # υπάρχει αριθμός να είναι λάθος — ίδια περίπτωση με το no_value_at_all
            # παρακάτω (π.χ. τιμολόγιο 33, ΜΑΚΡΟ), απλά τυχαίνει η περιγραφή να λέει
            # "[ΑΓΝΩΣΤΟ" αντί για κάτι άλλο — δεν αξίζει διαφορετική κατηγορία σοβαρότητας
            # μόνο γι' αυτό, βλ. bug 2026-08-29 (τιμολόγιο 49061 έδειχνε "σοβαρό" ενώ το
            # 33 με ταυτόσημη ουσιαστικά κατάσταση έδειχνε "μέτριο").
            has_unknown_line = any(
                it['description'] and '[ΑΓΝΩΣΤΟ' in it['description'] and it['value'] is not None
                for it in items
            )
            # Καμία γραμμή με value καθόλου (όχι απλά αναντιστοιχία, ΜΗΔΕΝΙΚΗ ανάλυση) —
            # συνήθως σκόπιμη συνοπτική καταχώρηση παλιού migration (π.χ. τιμολόγιο 33,
            # ΜΑΚΡΟ 0008-007020: 22 πραγματικές γραμμές συμπυκνωμένες σε μία περιγραφή
            # χωρίς ποσά, ενώ η κεφαλίδα είναι σωστή) — να ΜΗΝ βαρύνει σαν "σοβαρό" όπως
            # μια πραγματική αναντιστοιχία αριθμών, βλ. user 2026-08-25.
            no_value_at_all = bool(items) and all(it['value'] is None for it in items)
            diff = None
            if net_amount is not None:
                item_sum = sum(it['value'] for it in items if it['value'] is not None)
                if is_credit:
                    item_sum = sum(abs(it['value']) for it in items if it['value'] is not None)
                diff = abs(item_sum - net_amount)

            # Ίδια λογική με diff (items vs net_amount) παραπάνω, άλλο ζεύγος πεδίων:
            # ό,τι δηλώνει το ίδιο το τιμολόγιο (net+ΦΠΑ) έναντι του καταχωρημένου
            # συνόλου του.
            total_diff = None
            if net_amount is not None and inv['vat_amount'] is not None and inv['total_amount'] is not None:
                if is_credit:
                    total_diff = abs((net_amount + abs(inv['vat_amount'])) - abs(inv['total_amount']))
                else:
                    total_diff = abs((net_amount + inv['vat_amount']) - inv['total_amount'])

            # 24% ΦΠΑ δεν υπήρχε στην Ελλάδα πριν την 1/6/2016 (ήταν 23%) — σχεδόν
            # σίγουρα λάθος ανάγνωση, βλ. bug 2026-08-27.
            impossible_vat_rate = bool(
                inv['doc_date'] and inv['doc_date'] < '2016-06-01' and
                any(it['vat_pct'] == 24 for it in items)
            )

            if has_unknown_line:
                severity = 'severe'
                reason = 'Δυσανάγνωστη/άγνωστη γραμμή'
            elif impossible_vat_rate:
                severity = 'severe'
                reason = 'Γραμμή με ΦΠΑ 24% σε τιμολόγιο πριν την 1/6/2016 (δεν υπήρχε αυτός ο συντελεστής τότε — πιθανό λάθος ανάγνωσης του 23%)'
            elif no_value_at_all and net_amount:
                severity = 'moderate'
                reason = 'Χωρίς αναλυτικές γραμμές αξίας (πιθανή σκόπιμη συνοπτική καταχώρηση, όχι απαραίτητα λάθος)'
            elif diff is not None and diff > max(20.0, 0.05 * net_amount):
                severity = 'severe'
                reason = f'Αναντιστοιχία {diff:.2f}€ (γραμμές έναντι net_amount)'
            elif total_diff is not None and total_diff > max(20.0, 0.05 * net_amount):
                severity = 'severe'
                reason = f'Αναντιστοιχία {total_diff:.2f}€ (net+ΦΠΑ έναντι καταχωρημένου συνόλου)'
            elif diff is not None and diff > 0.01:
                severity = 'moderate'
                reason = f'Μικρή αναντιστοιχία {diff:.2f}€ (πιθανό ΕΞΟΔΑ, μη επιβεβαιωμένο)'
            elif total_diff is not None and total_diff > 0.01:
                severity = 'moderate'
                reason = f'Μικρή αναντιστοιχία {total_diff:.2f}€ (net+ΦΠΑ έναντι συνόλου, μη επιβεβαιωμένο)'
            elif net_amount is not None:
                missing_value_line = any(
                    it['quantity'] is not None and it['value'] is None and
                    (not it['description'] or 'ΕΙΣΦΟΡΑ' not in it['description'])
                    for it in items
                )
                if missing_value_line:
                    severity = 'moderate'
                    reason = 'Γραμμή με ποσότητα χωρίς τιμή'

        if severity:
            review = reviews.get(inv_id)
            if review:
                reason = f'Επιθεωρήθηκε — {reason}' + (f' ({review["note"]})' if review['note'] else '')
                severity = 'reviewed'
            flagged.append({
                'invoice_id': inv_id,
                'doc_number': inv['doc_number'],
                'doc_date': inv['doc_date'],
                'supplier_name': inv['supplier_name'],
                'net_amount': net_amount,
                'severity': severity,
                'reason': reason,
                'reviewed_at': review['reviewed_at'] if review else None,
            })
    return flagged


def get_invoice_status_summary():
    with get_db() as conn:
        total_invoices = conn.execute('SELECT COUNT(*) as c FROM tbl_invoices').fetchone()['c']
        by_category = [dict(r) for r in conn.execute('''
            SELECT category, COUNT(DISTINCT invoice_id) as count
            FROM tbl_invoice_items
            WHERE category IS NOT NULL AND category != ''
            GROUP BY category ORDER BY count DESC
        ''').fetchall()]
    flagged = get_flagged_invoices()
    return {
        'total_invoices': total_invoices,
        'by_category': by_category,
        'flagged_severe': sum(1 for f in flagged if f['severity'] == 'severe'),
        'flagged_moderate': sum(1 for f in flagged if f['severity'] == 'moderate'),
        'flagged_duplicate': sum(1 for f in flagged if f['severity'] == 'duplicate'),
        'flagged_reviewed': sum(1 for f in flagged if f['severity'] == 'reviewed'),
    }
