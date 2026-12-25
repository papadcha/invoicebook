# -*- coding: utf-8 -*-
"""
bridge.py — Python IPC bridge για το InvoiceBook.
Διαβάζει JSON commands από stdin, εκτελεί, γράφει JSON response στο stdout.
"""
import sys
import io
import json
import os
import re
import csv
import traceback

# UTF-8 για stdin/stdout/stderr — κρίσιμο στα Windows, βλ. expvault/backend/bridge.py
if hasattr(sys.stdin, 'buffer'):
    sys.stdin = io.TextIOWrapper(sys.stdin.buffer, encoding='utf-8', errors='replace')
if hasattr(sys.stdout, 'buffer'):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8',
                                   errors='replace', line_buffering=True)
if hasattr(sys.stderr, 'buffer'):
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8',
                                   errors='replace', line_buffering=True)

_data_dir = os.environ.get(
    'INVOICEBOOK_DATA_DIR',
    os.path.dirname(os.path.abspath(__file__))
)
os.makedirs(_data_dir, exist_ok=True)
DB_PATH = os.environ.get('INVOICES_DB_PATH') or os.path.join(_data_dir, 'invoicebook.db')

import database
import expvault_export
import efk_report
import nitrochem_pdf
import delivery_notes
import backup
database.DB_NAME = DB_PATH
# INVOICEBOOK_PDF_DIR: ρητή θέση του pdf_store (π.χ. φάκελος στον NAS)· αλλιώς δίπλα στη βάση.
database.PDF_STORE_DIR = os.environ.get('INVOICEBOOK_PDF_DIR') or os.path.join(os.path.dirname(DB_PATH), 'pdf_store')
database.initialize_database()
backup.DB_PATH = DB_PATH
backup.PDF_STORE_DIR = database.PDF_STORE_DIR
backup.DATA_DIR = os.path.dirname(DB_PATH)

# presence/lease/dbsync: ΑΝΤΙΓΡΑΦΟ από το ExpVault+ (βλ. CLAUDE.md). ΠΡΕΠΕΙ να γίνουν import ΜΕΤΑ τον
# ορισμό του backup.DB_PATH — το dbsync διαβάζει το backup.DB_PATH κατά το import.
import presence
import lease
import dbsync
import computers

# Το δικαίωμα καταχώρησης ΔΕΝ λήγει αυτόματα: μένει στον κάτοχο μέχρι κλείσιμο ή παράδοση (κανόνας χρήστη,
# TODO.md «ΑΠΟΦΑΣΗ ΣΧΕΔΙΑΣΜΟΥ»)· κάτοχος που χάθηκε → ρητό αίτημα παράδοσης + αναγκαστική ανάληψη μετά το timeout.
lease.AUTO_EXPIRE = False
# Κλείσιμο: αποτυχία ανεβάσματος της βάσης (ή σύγκρουση) = το δικαίωμα ΔΕΝ αφήνεται (TODO.md Φάση 3).
lease.RELEASE_REQUIRES_UPLOAD = True
computers.start()      # κλειδωμένος υπολογιστής: δεν παίρνει το δικαίωμα μόνος του (πριν τον πρώτο κύκλο)


def _schema_check(path):
    """Προστασία συγχρονισμού βάσης: απορρίπτει βάση νεότερου σχήματος από όσο ξέρει αυτή η έκδοση
    (θα έσπαγε η εφαρμογή) ή χωρίς πίνακα εκδόσεων σχήματος."""
    import sqlite3
    conn = sqlite3.connect(os.path.abspath(path))
    try:
        v = conn.execute('SELECT MAX(version) FROM tbl_schema_version').fetchone()[0]
    except sqlite3.Error:
        return 'δεν έχει πίνακα εκδόσεων σχήματος (tbl_schema_version).'
    finally:
        conn.close()
    if v is not None and v > database.CURRENT_SCHEMA_VERSION:
        return (f'η βάση είναι σχήματος v{v}, νεότερου από αυτό που ξέρει αυτή η έκδοση της εφαρμογής '
                f'(v{database.CURRENT_SCHEMA_VERSION}) — ενημέρωσε την εφαρμογή.')
    return None


# Προστασία κενής/αποκομμένης βάσης στο dbsync (κοινός κώδικας — οι ρυθμίσεις ανά εφαρμογή μπαίνουν εδώ)
dbsync.GUARD_TABLES = ('tbl_invoices', 'tbl_invoice_items', 'tbl_suppliers')
dbsync.SCHEMA_CHECK = _schema_check

# Δικαίωμα καταχώρησης: όταν ο υπολογιστής ΔΕΝ το έχει (μόνο προβολή) επιτρέπονται μόνο οι εντολές
# ανάγνωσης και όσες δεν αγγίζουν τη βάση. Fail-closed: κάθε εντολή που δεν αναγνωρίζεται ως
# ανάγνωση απορρίπτεται, ώστε μια νέα εντολή εγγραφής να μην παρακάμπτει σιωπηλά τον έλεγχο.
_READ_PREFIXES = ('get_', 'list_', 'find_', 'search_', 'preview_', 'parse_')
_ALWAYS_ALLOWED = {
    # lease / presence
    'whoami', 'send_heartbeat', 'list_presence', 'get_presence_status',
    'lease_tick', 'lease_status', 'lease_acquire', 'lease_takeover', 'lease_release', 'sync_load', 'sync_push_force',
    'lease_request_takeover', 'lease_poll', 'lease_close_prepare', 'lease_handover_answer', 'lease_give_up', 'lease_hand_now',
    'lock_status', 'lock_tick', 'lock_unlock', 'lock_relock', 'lock_get_list', 'lock_save_list',   # κλείδωμα υπολογιστών (computers.py)
    # δεν γράφουν στη βάση: εξαγωγές/αναφορές σε αρχείο, ρυθμίσεις backup του PC
    'generate_efk_report', 'expvault_export_preview',
    'save_backup_config', 'set_backup_enabled', 'delete_remote', 'run_pdf_archive_now', 'check_pdf_dir', 'check_nas_dir', 'set_nas_dir', 'clear_nas_dir',
    'export_backup_config', 'apply_backup_config_import', 'set_close_backup_folders_only',   # μόνο τοπικό backup_config.json
    # run_backup: το χειροκίνητο backup επιτρέπεται και σε αναγνώστη (το backup-on-close του αναγνώστη παραλείπεται από το main.js)
    'run_backup',
}
# Ρητά ΜΠΛΟΚΑΡΙΖΟΝΤΑΙ (γράφουν στη βάση): expvault_export_write / expvault_import_receipt_load
# (καταγράφουν εξαγωγές), restore_backup, restore_pdf_store, κάθε add_/update_/delete_/merge_/confirm_/...

# Κλείδωμα υπολογιστή (backend/computers.py): ο κλειδωμένος υπολογιστής δεν παίρνει ΠΟΤΕ το δικαίωμα καταχώρησης
# και δεν αλλάζει τίποτα — ούτε βάση, ούτε προορισμούς, ούτε αντίγραφα. Φορτώνει όμως τη νεότερη βάση.
# Ο χρήστης τον ξεκλειδώνει με lock_unlock· ξανακλειδώνει μόνος του (κλείσιμο, αδράνεια, ή εντολή διαχειριστή).
_LOCKED_ALLOWED = {
    'whoami', 'send_heartbeat', 'list_presence', 'get_presence_status',
    'lease_tick', 'lease_status', 'lease_poll', 'lease_close_prepare', 'lease_release', 'sync_load',
    'generate_efk_report', 'expvault_export_preview', 'export_backup_config', 'check_pdf_dir', 'check_nas_dir',
    'lock_status', 'lock_tick', 'lock_unlock', 'lock_relock', 'lock_get_list', 'lock_save_list',
}


def _blocked_in_view_only(cmd):
    if computers.is_locked():
        return not (cmd in _LOCKED_ALLOWED or cmd.startswith(_READ_PREFIXES))
    if cmd in _ALWAYS_ALLOWED or cmd.startswith(_READ_PREFIXES):
        return False
    return not lease.can_write()


def _view_only_message():
    if computers.is_locked():
        return 'Ο υπολογιστής είναι κλειδωμένος (ανάγνωση μόνο) — πάτα «Ξεκλείδωμα» για να καταχωρήσεις. Η αλλαγή δεν έγινε.'
    st = lease.get_status()
    if st['mode'] == 'other' and st['holder']:
        return f"Μόνο προβολή — το δικαίωμα καταχώρησης το έχει ο {st['holder']}. Η αλλαγή δεν έγινε."
    if st['mode'] == 'unknown':
        return 'Μόνο προβολή — κανένας προορισμός (NAS/cloud) δεν απαντά και δεν μπορώ να επαληθεύσω ότι δεν γράφει άλλος. Η αλλαγή δεν έγινε.'
    return 'Μόνο προβολή — δεν έχεις το δικαίωμα καταχώρησης. Η αλλαγή δεν έγινε.'


def _int_id(payload, key='id'):
    try:
        val = int(payload.get(key))
    except (TypeError, ValueError):
        raise ValueError(f'Μη έγκυρο {key}: αναμένεται ακέραιος')
    if val <= 0:
        raise ValueError(f'Μη έγκυρο {key}: αναμένεται θετικός ακέραιος')
    return val


_CITE_RE = re.compile(r'\[cite:\s*[0-9,\s]+\]')


def _load_ai_json_text(text):
    """Καθαρίζει γνωστές παραξενιές σε ωμό JSON που έρχεται από AI chat (Gemini κ.ά.)
    πριν το json.load -- βλ. TODO/DONE 2026-09-30, batch NITROCHEM/ΛΑΤΟΜΕΙΑ ΓΑΛΑΤΙΣΤΑΣ:
    (1) inline citation markers όπως "[cite: 4]" που το Gemini μπερδεύει ΜΕΣΑ σε
    πεδία (ΑΦΜ, αριθμό παραστατικού κ.λπ.), χαλώντας τα δεδομένα σιωπηλά αν δεν
    αφαιρεθούν· (2) markdown code fence (```json ... ```) και οτιδήποτε άλλο κείμενο
    πριν/μετά το JSON (π.χ. ένα ξεχασμένο κλείσιμο ``` σε αρχείο που αποθηκεύτηκε
    αυτούσιο από το Gemini) -- το raw_decode διαβάζει μόνο το πρώτο έγκυρο JSON value
    και αγνοεί ό,τι ακολουθεί, αντί να σκάει με "Extra data"."""
    text = _CITE_RE.sub('', text).strip()
    text = re.sub(r'^```[a-zA-Z]*\s*', '', text)
    try:
        return json.JSONDecoder().raw_decode(text)[0]
    except json.JSONDecodeError as e:
        raise ValueError(_explain_json_error(text, e)) from e


def _explain_json_error(text, err):
    """Κατανοητό μήνυμα για άκυρο JSON από AI chat. Το συχνότερο αίτιο είναι ΚΟΜΜΕΝΟ
    αρχείο (η απάντηση του Gemini σταμάτησε στη μέση, ή κατέβηκε πριν ολοκληρωθεί) --
    τότε το σφάλμα του parser ("Expecting property name…") δεν λέει τίποτα χρήσιμο.
    Βλ. DONE.md 2026-10-07: 2 από 4 αρχεία κόπηκαν αμέσως μετά το πεδίο notes."""
    stripped = text.rstrip()
    if err.pos >= len(stripped) - 1 or not stripped.endswith((']', '}')):
        # Μετράμε πόσα τιμολόγια του array διαβάζονται ολόκληρα πριν το κόψιμο.
        complete = 0
        start = text.find('[')
        if start != -1:
            dec, pos = json.JSONDecoder(), start + 1
            while True:
                while pos < len(text) and text[pos] in ' \t\r\n,':
                    pos += 1
                try:
                    _, pos = dec.raw_decode(text, pos)
                    complete += 1
                except json.JSONDecodeError:
                    break
        return (f'Το JSON είναι κομμένο — η απάντηση του Gemini σταμάτησε στη μέση. '
                f'Διαβάστηκαν {complete} πλήρη τιμολόγια, το επόμενο είναι ατελές. '
                f'Ξαναζήτησέ το από το Gemini με το ίδιο αίτημα και κατέβασέ το '
                f'αφού ολοκληρωθεί η απάντηση (να κλείνει με «]»).')
    return f'Μη έγκυρο JSON (γραμμή {err.lineno}, στήλη {err.colno}): {err.msg}'


def _parse_import_file(file_path):
    """Επιστρέφει λίστα από dict (ένα ανά τιμολόγιο), με προαιρετικό 'items'."""
    ext = os.path.splitext(file_path)[1].lower()
    if ext == '.pdf':
        # Ηλεκτρονικό PDF NITROCHEM (text layer) — deterministic parser, χωρίς AI.
        return [nitrochem_pdf.parse_pdf(file_path)]
    if ext == '.json':
        with open(file_path, 'r', encoding='utf-8') as f:
            data = _load_ai_json_text(f.read())
        if isinstance(data, dict):
            data = data.get('invoices', [])
        return data
    if ext == '.csv':
        rows = []
        with open(file_path, 'r', encoding='utf-8-sig', newline='') as f:
            reader = csv.DictReader(f)
            for r in reader:
                rows.append({k: (v if v != '' else None) for k, v in r.items()})
        return rows
    raise ValueError(f'Μη υποστηριζόμενος τύπος αρχείου: {ext}')


def handle(cmd, payload):
    payload = payload or {}
    if _blocked_in_view_only(cmd):
        raise ValueError(_view_only_message())
    computers.note_activity(cmd)

    # ── ΠΡΟΜΗΘΕΥΤΕΣ ──────────────────────────────────────────────────────────
    if cmd == 'get_suppliers':
        return database.get_all_suppliers()

    if cmd == 'add_supplier':
        return {'id': database.add_supplier(payload['name'], payload.get('vat_number'), payload.get('notes'))}

    if cmd == 'update_supplier':
        database.update_supplier(_int_id(payload), payload['name'], payload.get('vat_number'), payload.get('notes'))
        return {'ok': True}

    if cmd == 'delete_supplier':
        database.delete_supplier(_int_id(payload))
        return {'ok': True}

    if cmd == 'get_orphan_suppliers':
        return database.get_orphan_suppliers()

    if cmd == 'get_suppliers_with_invalid_vat':
        return database.get_suppliers_with_invalid_vat()

    if cmd == 'delete_orphan_suppliers':
        return database.delete_orphan_suppliers(payload['ids'])

    # ── ΤΙΜΟΛΟΓΙΑ ─────────────────────────────────────────────────────────────
    if cmd == 'get_invoice':
        return database.get_invoice(_int_id(payload))

    if cmd == 'delete_invoice':
        return {'ok': True, **database.delete_invoice(_int_id(payload))}

    if cmd == 'attach_pdf':
        stored_name = database.attach_pdf(_int_id(payload), payload['source_path'])
        return {'source_pdf_filename': stored_name}

    # ── PRESENCE / ΔΙΚΑΙΩΜΑ ΚΑΤΑΧΩΡΗΣΗΣ (lease) ────────────────────────────────
    if cmd == 'send_heartbeat':
        return presence.send_heartbeat()

    if cmd == 'list_presence':
        return presence.list_presence()

    if cmd == 'get_presence_status':
        return presence.get_presence_status()

    if cmd == 'whoami':
        return presence.whoami()

    if cmd == 'lease_status':
        return lease.get_status()

    if cmd == 'lease_tick':
        return lease.tick()

    if cmd == 'lock_status':
        return computers.status()

    if cmd == 'lock_tick':
        return computers.tick()

    if cmd == 'lock_unlock':
        return computers.unlock()

    if cmd == 'lock_relock':
        return computers.relock()

    if cmd == 'lock_get_list':
        return computers.get_list()

    if cmd == 'lock_save_list':
        return computers.save_list(payload)

    if cmd == 'lease_acquire':
        return lease.acquire()

    if cmd == 'lease_takeover':
        return lease.takeover()

    if cmd == 'lease_release':
        return lease.release()

    if cmd == 'lease_request_takeover':
        return lease.request_takeover()

    if cmd == 'lease_handover_answer':
        return lease.answer_handover(bool((payload or {}).get('accept')))

    if cmd == 'lease_give_up':
        return lease.give_up()

    if cmd == 'lease_hand_now':
        return lease.hand_now()

    if cmd == 'lease_poll':
        return lease.poll()

    if cmd == 'lease_close_prepare':
        return lease.close_prepare()

    if cmd == 'sync_load':
        return lease.load_newer(force=bool(payload.get('force')))

    if cmd == 'sync_push_force':
        return lease.force_push()

    # ── ΕΙΣΑΓΩΓΗ ──────────────────────────────────────────────────────────────
    if cmd == 'import_staging_file':
        rows = _parse_import_file(payload['file_path'])
        database.import_staging_rows(rows, batch_label=payload.get('batch_label'), source='csv_import')
        return database.get_staging_batch(batch_label=payload.get('batch_label'), status='pending')

    if cmd == 'get_staging_batch':
        return database.get_staging_batch(payload.get('batch_label'), payload.get('status'))

    if cmd == 'update_staging_row':
        return database.update_staging_row(_int_id(payload), payload['patch'])

    if cmd == 'confirm_staging_row':
        return database.confirm_staging_row(_int_id(payload))

    if cmd == 'reject_staging_row':
        database.reject_staging_row(_int_id(payload))
        return {'ok': True}

    if cmd == 'parse_import_file':
        return _parse_import_file(payload['file_path'])

    if cmd == 'parse_import_files':
        # Πολλά PDF NITROCHEM μαζί — ένα προβληματικό δεν ακυρώνει τα υπόλοιπα (rows + errors).
        return nitrochem_pdf.parse_pdfs(payload['file_paths'])

    if cmd == 'attach_delivery_notes':
        # Δελτία Αποστολής ΔΙΧΝ → πίσω από το PDF του τιμολογίου (apply=False: μόνο προεπισκόπηση)
        return delivery_notes.attach_delivery_notes(
            database, payload['file_paths'], apply=bool(payload.get('apply')))

    if cmd == 'stage_rows':
        return database.import_staging_rows(
            payload['rows'], batch_label=payload.get('batch_label'), source='ocr_extract'
        )

    if cmd == 'find_duplicate_invoice':
        return database.find_duplicate_invoice(payload['header'])

    if cmd == 'merge_documents':
        return {'invoice_id': database.merge_documents(
            payload.get('target_invoice_id'),
            payload.get('staging_ids') or [],
            payload['header'],
            payload['items'],
            payload.get('pdf_paths_in_order') or [],
        )}

    if cmd == 'list_categories':
        return database.list_categories()

    if cmd == 'list_machines':
        return database.list_machines()

    # ── ΣΥΓΧΩΝΕΥΣΕΙΣ ─────────────────────────────────────────────────────────
    if cmd == 'get_supplier_merge_candidates':
        return database.get_supplier_merge_candidates()

    if cmd == 'get_supplier_merge_preview':
        return database.get_supplier_merge_preview(_int_id(payload, 'keep_id'), _int_id(payload, 'merge_id'))

    if cmd == 'merge_suppliers':
        return database.merge_suppliers(_int_id(payload, 'keep_id'), _int_id(payload, 'merge_id'))

    if cmd == 'get_description_merge_candidates':
        return database.get_description_merge_candidates()

    if cmd == 'merge_item_descriptions':
        return database.merge_item_descriptions(payload['category'], payload['keep'], payload['merge_list'])

    if cmd == 'search_item_descriptions':
        return database.search_item_descriptions(payload.get('query'))

    if cmd == 'preview_description_change':
        res = database.preview_description_change(
            payload.get('items') or [], payload.get('new_description'), payload.get('new_category'))
        # Εκρηκτικά: το όνομα υλικού πρέπει να υπάρχει στον κατάλογο του ExpVault+ (βλ. expvault_materials)
        # -- ειδικό για το expvault, γι' αυτό ο έλεγχος ζει εδώ και όχι στο database.py.
        res['warnings'] = []
        target_cats = {expvault_export._norm(c) for c in res['current_categories'] if c}
        if res['new_category']:
            target_cats.add(expvault_export._norm(res['new_category']))
        if (res['new_description'] and expvault_export._norm(expvault_export.CATEGORY) in target_cats
                and not expvault_export.canonical_material(res['new_description'])):
            res['warnings'].append(
                f'Η περιγραφή «{res["new_description"]}» δεν υπάρχει στον κατάλογο υλικών του ExpVault+ — '
                'η εξαγωγή εκρηκτικών θα δείχνει προειδοποίηση «νέο υλικό».')
        return res

    if cmd == 'apply_description_change':
        return database.apply_description_change(
            payload.get('items') or [], payload.get('new_description'), payload.get('new_category'),
            payload.get('expected_lines'))

    if cmd == 'preview_description_rule':
        return database.preview_description_rule(payload.get('items') or [], payload.get('pattern'), payload.get('replacement'),
                                                 bool(payload.get('scope_all')))

    if cmd == 'apply_description_rule':
        return database.apply_description_rule(
            payload.get('items') or [], payload.get('pattern'), payload.get('replacement'),
            payload.get('expected_lines'), payload.get('save_rule_name'), bool(payload.get('scope_all')))

    if cmd == 'list_description_rules':
        return database.list_description_rules()

    if cmd == 'add_description_rule':
        return database.add_description_rule(payload.get('name'), payload.get('pattern'), payload.get('replacement'))

    if cmd == 'set_description_rule_active':
        return database.set_description_rule_active(_int_id(payload, 'rule_id'), bool(payload.get('active')))

    if cmd == 'delete_description_rule':
        return database.delete_description_rule(_int_id(payload, 'rule_id'))

    if cmd == 'list_description_changes':
        return database.list_description_changes()

    if cmd == 'delete_description_change':
        return database.delete_description_change(_int_id(payload, 'change_id'))

    if cmd == 'purge_description_changes':
        return database.purge_description_changes(
            bool(payload.get('only_undone')), payload.get('older_than_days'), bool(payload.get('dry_run')))

    if cmd == 'undo_description_change':
        return database.undo_description_change(_int_id(payload, 'change_id'))

    if cmd == 'get_machine_merge_candidates':
        return database.get_machine_merge_candidates()

    if cmd == 'get_machine_merge_preview':
        return database.get_machine_merge_preview(_int_id(payload, 'keep_id'), _int_id(payload, 'merge_id'))

    if cmd == 'merge_machines':
        return database.merge_machines(_int_id(payload, 'keep_id'), _int_id(payload, 'merge_id'))

    if cmd == 'get_orphan_machines':
        return database.get_orphan_machines()

    if cmd == 'delete_orphan_machines':
        return database.delete_orphan_machines(payload['ids'])

    if cmd == 'get_single_supplier_plate_machines':
        return database.get_single_supplier_plate_machines()

    if cmd == 'get_unit_variants':
        return database.get_unit_variants()

    if cmd == 'merge_units':
        return database.merge_units(payload['from_unit'], payload['to_unit'])

    if cmd == 'get_pdf_store_report':
        return database.get_pdf_store_report()

    if cmd == 'delete_orphan_pdfs':
        return database.delete_orphan_pdfs(payload['filenames'])

    if cmd == 'find_invoices_with_same_pdf':
        return database.find_invoices_with_same_pdf(payload.get('paths'))

    if cmd == 'dismiss_merge_candidate':
        database.dismiss_merge_candidate(payload['kind'], payload['candidate_key'])
        return {'ok': True}

    # ── ΠΕΡΙΗΓΗΣΗ ─────────────────────────────────────────────────────────────
    if cmd == 'list_invoice_items_by_category':
        return database.get_invoice_items_by_category(
            payload.get('category'), payload.get('date_from'), payload.get('date_to')
        )

    if cmd == 'get_flagged_invoices':
        return database.get_flagged_invoices()

    if cmd == 'get_invoice_status_summary':
        return database.get_invoice_status_summary()

    if cmd == 'review_flagged_invoice':
        return database.add_invoice_review(_int_id(payload, 'invoice_id'), payload.get('note'))

    if cmd == 'unreview_flagged_invoice':
        return database.remove_invoice_review(_int_id(payload, 'invoice_id'))

    if cmd == 'add_invoice_from_data':
        return {'id': database.add_invoice_from_data(payload['data'])}

    if cmd == 'update_invoice_from_data':
        return {'id': database.update_invoice_from_data(_int_id(payload), payload['data'])}

    if cmd == 'delete_invoice_item':
        database.delete_invoice_item(_int_id(payload, 'item_id'))
        return {'ok': True}

    if cmd == 'split_invoice_item':
        return database.split_invoice_item(_int_id(payload, 'item_id'), payload['splits'])

    # ── ΑΝΑΦΟΡΕΣ: ΕΦΚ Καυσίμων → μεταφέρθηκε από C:\report-tool (2026-09-26) ────
    if cmd == 'generate_efk_report':
        return efk_report.generate(
            database, payload['date_from'], payload['date_to'], payload['rate_per_kiloliter'],
            payload.get('company') or {}, payload['output_dir'],
        )

    # ── ΕΚΡΗΚΤΙΚΑ → expvault ─────────────────────────────────────────────────
    if cmd == 'expvault_import_receipt_load':
        return expvault_export.load_receipt(database, payload['file_path'])

    if cmd == 'expvault_export_preview':
        return expvault_export.preview(database, payload.get('date_from'), payload.get('date_to'))

    if cmd == 'expvault_export_write':
        return expvault_export.export_to_file(
            database, payload['path'], payload.get('date_from'), payload.get('date_to'),
            payload.get('tipos_overrides'), payload.get('exclude_ids'),
        )

    # ── ΑΝΤΙΓΡΑΦΑ ΑΣΦΑΛΕΙΑΣ (backup-on-close μόνο· καμία σελίδα ρυθμίσεων ακόμα —
    # η διαμόρφωση προορισμών γίνεται από το intake-tool's Ρυθμίσεις, ίδιο αρχείο) ──
    if cmd == 'get_backup_config':
        return backup.get_config()

    if cmd == 'run_backup':
        return backup.run_all_backups(payload.get('reason'), folders_only=bool(payload.get('folders_only')))

    if cmd == 'export_backup_config':
        return backup.export_config(payload['path'])

    if cmd == 'preview_backup_config_import':
        return backup.preview_config_import(payload['path'])

    if cmd == 'apply_backup_config_import':
        return backup.apply_config_import(payload['path'], payload.get('selected_paths') or [], payload.get('apply_settings', True))

    if cmd == 'set_close_backup_folders_only':
        return backup.set_close_backup_folders_only(bool(payload.get('enabled')))

    if cmd == 'check_nas_dir':
        return backup.check_nas_dir(payload.get('dir'))

    if cmd == 'set_nas_dir':
        return backup.set_nas_dir(payload.get('dir'), bool(payload.get('create')))

    if cmd == 'clear_nas_dir':
        return backup.clear_nas_dir()

    if cmd == 'check_pdf_dir':
        return backup.check_pdf_dir(payload.get('dir'))

    if cmd == 'save_backup_config':
        return backup.save_config(payload.get('paths') or [], payload.get('max_keep', 20), payload.get('heartbeat_paths'))

    if cmd == 'set_backup_enabled':
        return backup.set_enabled(payload.get('enabled'))

    if cmd == 'list_backups':
        return backup.list_backups(payload['folder'])

    if cmd == 'restore_backup':
        return backup.restore_backup(payload['path'])

    if cmd == 'list_pdf_archives':
        return backup.list_pdf_archives(payload['folder'])

    if cmd == 'run_pdf_archive_now':
        return backup.run_pdf_archive_now()

    if cmd == 'restore_pdf_store':
        return backup.restore_pdf_store(payload['path'])

    if cmd == 'list_rclone_remotes':
        return backup.list_rclone_remotes()

    if cmd == 'list_remotes_detail':
        return backup.list_remotes_detail()

    if cmd == 'delete_remote':
        return backup.delete_remote(payload['name'])

    if cmd == 'list_manual_snapshots':
        return backup.list_manual_snapshots()

    if cmd == 'prune_manual_snapshots':
        return backup.prune_manual_snapshots()

    # ── ΑΠΟΘΕΜΑΤΑ ΠΡΟΣ ΔΙΑΜΟΙΡΑΣΜΟ ────────────────────────────────────────────
    if cmd == 'list_open_bulk_pools':
        return database.list_open_bulk_pools()

    if cmd == 'list_allocations':
        return database.list_allocations()

    if cmd == 'add_allocation':
        return database.add_allocation(
            _int_id(payload, 'pool_id'), payload.get('machine_name'), payload['quantity'],
            payload['allocation_date'], payload.get('notes')
        )

    if cmd == 'close_bulk_pool':
        database.close_bulk_pool(_int_id(payload, 'pool_id'), payload.get('note'))
        return {'ok': True}

    if cmd == 'delete_bulk_pool':
        database.delete_bulk_pool(_int_id(payload, 'pool_id'))
        return {'ok': True}

    if cmd == 'update_allocation':
        return database.update_allocation(
            _int_id(payload, 'allocation_id'), payload.get('machine_name'), payload['quantity'],
            payload['allocation_date'], payload.get('notes')
        )

    if cmd == 'delete_allocation':
        return database.delete_allocation(_int_id(payload, 'allocation_id'))

    if cmd == 'merge_bulk_pools':
        return database.merge_bulk_pools(_int_id(payload, 'keep_id'), _int_id(payload, 'merge_id'))

    raise ValueError(f'Άγνωστη εντολή: {cmd}')


def main():
    print(json.dumps({'ready': True}))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = None
        try:
            msg = json.loads(line)
            result = handle(msg.get('cmd'), msg.get('payload'))
            print(json.dumps({'id': msg.get('id'), 'result': result}, ensure_ascii=False))
        except Exception as e:
            print(json.dumps({
                'id': msg.get('id') if msg else None,
                'error': str(e),
                'trace': traceback.format_exc(),
            }, ensure_ascii=False))


if __name__ == '__main__':
    main()
