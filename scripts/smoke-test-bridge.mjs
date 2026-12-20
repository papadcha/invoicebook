#!/usr/bin/env node
// Δοκιμή του πακεταρισμένου bridge.exe σε προσωρινούς φακέλους (ψεύτικος NAS — δεν αγγίζει πραγματικά δεδομένα):
// ελληνικά μέσω stdin/stdout, σχήμα βάσης από το bundle, αναφορά ΕΦΚ, και δύο «υπολογιστές» με κοινό NAS.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const exe = path.resolve(process.argv[2] || 'dist/bridge/bridge.exe');
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'ib-smoke-'));
// Όπως στον πραγματικό NAS: ο φάκελος backup και ο φάκελος PDF είναι ΑΔΕΛΦΙΑ μέσα στον ίδιο γονικό (nasRoot).
const nasRoot = path.join(tmp, 'nas');
const nas = path.join(nasRoot, 'backup');
const pdfDir = path.join(nasRoot, 'pdf_store');
fs.mkdirSync(nas, { recursive: true });
fs.mkdirSync(pdfDir, { recursive: true });

function start(name, extraEnv = {}) {
  const dir = path.join(tmp, name);
  fs.mkdirSync(dir, { recursive: true });
  const p = spawn(exe, [], { cwd: dir, env: { ...process.env, INVOICEBOOK_DATA_DIR: dir,
    INVOICES_DB_PATH: path.join(dir, 'invoicebook.db'), INVOICEBOOK_PDF_DIR: pdfDir,
    COMPUTERNAME: name, INVOICEBOOK_LOCK: 'off', ...extraEnv } });
  let buf = '', n = 0, err = '';
  const waiting = new Map();
  let ready;
  const isReady = new Promise((res, rej) => { ready = res; p.on('exit', c => rej(new Error(`bridge τερμάτισε (${c}): ${err}`))); });
  p.stdout.setEncoding('utf8');
  p.stderr.on('data', d => { err += d; });
  p.stdout.on('data', d => {
    buf += d;
    const lines = buf.split('\n'); buf = lines.pop();
    for (const l of lines) {
      if (!l.trim()) continue;
      const m = JSON.parse(l);
      if (m.ready) ready(); else waiting.get(m.id)?.(m);
    }
  });
  const call = async (cmd, payload = {}) => {
    await isReady;
    const id = ++n;
    const m = await new Promise((res, rej) => {
      const t = setTimeout(() => rej(new Error(`timeout ${cmd}`)), 60000);
      waiting.set(id, x => { clearTimeout(t); res(x); });
      p.stdin.write(JSON.stringify({ id, cmd, payload }) + '\n');
    });
    if (m.error) throw new Error(`${cmd}: ${m.error}\n${m.trace || ''}`);
    return m.result;
  };
  return { call, stop: () => new Promise(r => { p.removeAllListeners('exit'); p.on('exit', r); p.stdin.end(); p.kill(); }) };
}

const check = (cond, label) => { if (!cond) throw new Error('ΑΠΕΤΥΧΕ: ' + label); console.log('  ok  ' + label); };
const NAME = 'ΔΟΚΙΜΑΣΤΙΚΟΣ ΠΡΟΜΗΘΕΥΤΗΣ Άλφα';
const A = start('PC-A'), B = start('PC-B');
try {
  await A.call('save_backup_config', { paths: [nas], max_keep: 3 });
  // Φάκελος PDF και φάκελοι backup: ούτε ίδιοι ούτε ο ένας μέσα στον άλλο (βλ. backup.folder_conflict)
  {
    const cfgPaths = async () => (await A.call('get_backup_config')).paths;
    const listing = d => fs.readdirSync(d).sort().join('|');
    const rejectsSave = async (paths, label) => {
      const r = await A.call('save_backup_config', { paths, max_keep: 3 }).then(() => '', e => e.message);
      check(r.includes('ΔΕΝ αποθηκεύτηκαν'), 'απορρίπτεται backup σε ' + label);
      check(JSON.stringify(await cfgPaths()) === JSON.stringify([nas]), 'η ρύθμιση δεν άλλαξε μετά την απόρριψη (' + label + ')');
    };
    await rejectsSave([nasRoot], 'γονικό φάκελο που περιέχει το pdf_store (το περιστατικό 2026-12-17)');
    await rejectsSave([nasRoot + '\\'], 'γονικό φάκελο με τελική κάθετο');
    await rejectsSave([nasRoot.toUpperCase()], 'γονικό φάκελο με άλλα κεφαλαία/πεζά');
    await rejectsSave([pdfDir], 'τον ίδιο τον φάκελο PDF');
    await rejectsSave([path.join(pdfDir, 'backup')], 'φάκελο μέσα στον φάκελο PDF');
    await rejectsSave([path.join(nas, '..', 'pdf_store')], 'τον φάκελο PDF μέσω ..');
    await rejectsSave([nas, nasRoot], 'λίστα με έναν σωστό και έναν συγκρουόμενο προορισμό');
    await A.call('save_backup_config', { paths: [nas, nas + '2', 'mega:invoicebook-backup'], max_keep: 3 });
    check((await cfgPaths()).length === 3, 'επιτρέπονται: αδελφός φάκελος, φάκελος με κοινό πρόθεμα (backup2), rclone remote');
    await A.call('save_backup_config', { paths: [nas], max_keep: 3 });
    check((await A.call('get_backup_config')).conflicts.length === 0, 'σωστή ρύθμιση: καμία σύγκρουση');
    const bad = await A.call('check_pdf_dir', { dir: path.join(nas, 'pdfs') });
    check(!bad.ok && bad.errors.length === 1, 'check_pdf_dir: φάκελος PDF μέσα στον προορισμό backup απορρίπτεται');
    check(!(await A.call('check_pdf_dir', { dir: nas })).ok, 'check_pdf_dir: φάκελος PDF ίδιος με τον προορισμό backup απορρίπτεται');
    check((await A.call('check_pdf_dir', { dir: pdfDir })).ok, 'check_pdf_dir: ο σωστός φάκελος PDF επιτρέπεται');

    // «Φάκελος InvoiceBook στον NAS»: ένας γονικός φάκελος → παράγονται <γονικός>/pdf_store και <γονικός>/backup
    const nas2 = path.join(tmp, 'nas2');
    const badNas = async (dir, label) => { const r = await A.call('check_nas_dir', { dir }); check(!r.ok && r.errors.length > 0, 'φάκελος NAS: απορρίπτεται ' + label); };
    await badNas(nas, 'φάκελος που τελειώνει σε «backup» (λάθος επίπεδο)');
    await badNas(pdfDir, 'φάκελος που τελειώνει σε «pdf_store» (λάθος επίπεδο)');
    await badNas(nas + '\\', 'το «backup» με τελική κάθετο');
    await badNas(path.join(tmp, 'δεν-υπάρχει'), 'φάκελος που δεν υπάρχει');
    await badNas('relative\\path', 'σχετική διαδρομή');
    await badNas('mega:invoicebook', 'rclone remote');
    await badNas('', 'κενό');
    fs.mkdirSync(nas2);
    const nr = await A.call('set_nas_dir', { dir: nas2 });
    check(nr.ok === false && nr.need_create.length === 2 && !fs.existsSync(path.join(nas2, 'backup')), 'φάκελος NAS χωρίς υποφακέλους: ζητά επιβεβαίωση και δεν δημιουργεί τίποτα');
    await A.call('save_backup_config', { paths: [nas, 'mega:invoicebook-backup'], max_keep: 3 });
    const cr = await A.call('set_nas_dir', { dir: nas2, create: true });
    check(cr.ok && fs.existsSync(path.join(nas2, 'backup')) && fs.existsSync(path.join(nas2, 'pdf_store')), 'με επιβεβαίωση: δημιουργούνται backup και pdf_store');
    const c1 = await A.call('get_backup_config');
    check(c1.paths[0] === path.join(nas2, 'backup') && c1.paths.length === 3 && c1.paths.includes(nas) && c1.paths.includes('mega:invoicebook-backup'),
      'ο παραγόμενος προορισμός μπαίνει πρώτος, οι υπόλοιποι (NAS, rclone) μένουν');
    check(c1.nas_dir === nas2 && c1.conflicts.length === 0, 'η ρύθμιση φακέλου NAS αποθηκεύτηκε χωρίς συγκρούσεις');
    const rmv = await A.call('save_backup_config', { paths: [nas], max_keep: 3 }).then(() => '', e => e.message);
    check(rmv.includes('ορίζεται από τον «Φάκελο InvoiceBook στον NAS»'), 'ο παραγόμενος προορισμός δεν αφαιρείται από τη λίστα');
    await A.call('save_backup_config', { paths: [...c1.paths, nas + '3'], max_keep: 3 });
    check((await A.call('get_backup_config')).paths.length === 4, 'με τον παραγόμενο προορισμό μέσα, η αποθήκευση άλλων αλλαγών επιτρέπεται');
    const nr2 = await A.call('set_nas_dir', { dir: nasRoot });
    const c2 = await A.call('get_backup_config');
    check(nr2.ok && c2.paths[0] === nas && !c2.paths.includes(path.join(nas2, 'backup')) && c2.paths.filter(x => x === nas).length === 1,
      'αλλαγή γονικού: ο παλιός παραγόμενος προορισμός αντικαθίσταται, χωρίς διπλότυπα');
    await A.call('save_backup_config', { paths: [...c2.paths, path.join(nas2, 'pdf_store', 'sub')], max_keep: 3 });
    const cx = await A.call('check_nas_dir', { dir: nas2 });
    check(!cx.ok && cx.errors.some(e => e.includes('pdf_store')), 'χειροκίνητος προορισμός μέσα στον παραγόμενο φάκελο PDF: απορρίπτεται ο γονικός');
    await A.call('clear_nas_dir');
    const c3 = await A.call('get_backup_config');
    check(!c3.nas_dir && c3.paths.includes(nas), 'καθάρισμα: φεύγει μόνο η σύνδεση με τον γονικό, οι προορισμοί μένουν');
    await A.call('save_backup_config', { paths: [nas], max_keep: 3 });
    check(JSON.stringify(await cfgPaths()) === JSON.stringify([nas]), 'η ρύθμιση επανήλθε για τα επόμενα βήματα');

    // Εισαγωγή ρυθμίσεων με συγκρουόμενη διαδρομή
    const exp = path.join(tmp, 'export.json');
    await A.call('export_backup_config', { path: exp });
    const ej = JSON.parse(fs.readFileSync(exp, 'utf8')); ej.paths = [nasRoot];
    fs.writeFileSync(exp, JSON.stringify(ej));
    const pv = await A.call('preview_backup_config_import', { path: exp });
    check(pv.paths.length === 1 && !pv.paths[0].ok, 'προεπισκόπηση εισαγωγής: η συγκρουόμενη διαδρομή σημαίνεται ως μη έγκυρη');
    const ap = await A.call('apply_backup_config_import', { path: exp, selected_paths: [nasRoot], apply_settings: true }).then(() => '', e => e.message);
    check(ap.includes('ΔΕΝ εφαρμόστηκε') && JSON.stringify(await cfgPaths()) === JSON.stringify([nas]), 'εισαγωγή ρυθμίσεων: απορρίπτεται και η ρύθμιση μένει ως είχε');

    // Ήδη αποθηκευμένη κακή ρύθμιση (π.χ. από παλιά έκδοση): η εκτέλεση backup ΔΕΝ γράφει ΤΙΠΟΤΑ
    const cfgFile = path.join(tmp, 'PC-A', 'backup_config.json');
    const good = fs.readFileSync(cfgFile);
    fs.writeFileSync(cfgFile, JSON.stringify({ paths: [nasRoot], max_keep: 3, enabled: true }));
    try {
      const before = { root: listing(nasRoot), pdf: listing(pdfDir), bk: listing(nas) };
      check((await A.call('get_backup_config')).conflicts.length === 1, 'αποθηκευμένη κακή ρύθμιση: εμφανίζεται ως σύγκρουση');
      const rb = await A.call('run_backup', { reason: 'smoke' });
      check(rb.ok === false && rb.results[0].skipped === 'conflict', 'αποθηκευμένη κακή ρύθμιση: το backup παραλείπει τον προορισμό');
      check(before.root === listing(nasRoot) && before.pdf === listing(pdfDir) && before.bk === listing(nas),
        'αποθηκευμένη κακή ρύθμιση: δεν γράφτηκε κανένα αρχείο σε γονικό/pdf_store/backup');
      const pa = await A.call('run_pdf_archive_now');
      check(before.root === listing(nasRoot) && before.pdf === listing(pdfDir), 'αποθηκευμένη κακή ρύθμιση: ούτε το αρχείο PDF (zip) γράφτηκε');
    } finally { fs.writeFileSync(cfgFile, good); }
    check(JSON.stringify(await cfgPaths()) === JSON.stringify([nas]), 'η σωστή ρύθμιση επανήλθε');
  }
  await A.call('lease_tick');
  await A.call('add_supplier', { name: NAME, vat_number: null, notes: '' });
  check((await A.call('get_suppliers')).some(s => s.name === NAME), 'ελληνικά πήγαινε-έλα και σχήμα βάσης');
  await A.call('lease_tick');
  check(fs.existsSync(path.join(nas, 'sync', 'invoicebook_current.db')), 'ο 1ος υπολογιστής ανεβάζει τη βάση στον NAS');

  await B.call('save_backup_config', { paths: [nas], max_keep: 3 });
  await B.call('lease_tick');
  check((await B.call('get_suppliers')).some(s => s.name === NAME), 'νέος υπολογιστής φορτώνει μόνος του τη βάση του NAS');

  const out = path.join(tmp, 'efk');
  fs.mkdirSync(out);
  const rep = await A.call('generate_efk_report', { output_dir: out, date_from: '2026-01-01', date_to: '2026-12-31', rate_per_kiloliter: 100 });
  check(fs.statSync(rep.pdf_path).size > 1000 && fs.statSync(rep.xlsx_path).size > 1000, 'αναφορά ΕΦΚ (XLSX + PDF)');
  const pdfs = ['a.pdf', 'b.pdf'].map(f => path.join(tmp, f));
  pdfs.forEach(f => fs.copyFileSync(rep.pdf_path, f));
  await A.call('merge_documents', { staging_ids: [], pdf_paths_in_order: pdfs,
    header: { supplier_name: NAME, doc_number: '1', doc_date: '2026-01-15' },
    items: [{ description: 'ΔΟΚΙΜΗ', quantity: 1, unit_price: 1, line_total: 1 }] });
  const merged = fs.readdirSync(pdfDir).filter(f => f.endsWith('.pdf'));
  check(merged.length === 1, 'ένωση πολυσέλιδων PDF (pypdf) στον φάκελο PDF του NAS');
  // Κλείδωμα υπολογιστών: ο διαχειριστής (PIN) κλειδώνει τον PC-C· εκείνος δεν παίρνει το δικαίωμα, ο χρήστης
  // τον ξεκλειδώνει χωρίς PIN, και το ξανακλείδωμα ανεβάζει τη βάση και αφήνει το δικαίωμα.
  await A.call('lease_release');
  const host = os.hostname();
  const rejects = async (p, cmd, payload, label) => check((await p.call(cmd, payload).then(() => '', e => e.message)) !== '', label);
  await rejects(A, 'lock_save_list', { computers: [] }, 'λίστα κλειδώματος: χωρίς PIN δεν αποθηκεύεται');
  await A.call('lock_save_list', { new_pin: '1234', lock_after_minutes: 30, computers: [{ computer: host, locked: true }] });
  await rejects(A, 'lock_save_list', { pin: '9999', computers: [] }, 'λίστα κλειδώματος: λάθος PIN απορρίπτεται');
  fs.mkdirSync(path.join(tmp, 'PC-C'));
  fs.writeFileSync(path.join(tmp, 'PC-C', 'backup_config.json'), JSON.stringify({ paths: [nas], max_keep: 3 }));
  const C = start('PC-C', { INVOICEBOOK_LOCK: 'on' });
  try {
    check((await C.call('lock_status')).locked, 'κλειδωμένος υπολογιστής: ανοίγει κλειδωμένος');
    const st = await C.call('lease_tick');
    check(!st.can_write && st.mode !== 'mine', 'κλειδωμένος: δεν παίρνει το ελεύθερο δικαίωμα');
    check((await C.call('get_suppliers')).some(s => s.name === NAME), 'κλειδωμένος: βλέπει τη βάση του NAS');
    for (const [cmd, payload] of [['add_supplier', { name: 'Χ' }], ['lease_acquire', {}], ['lease_takeover', {}],
      ['save_backup_config', { paths: [] }], ['run_backup', {}]]) {
      await rejects(C, cmd, payload, `κλειδωμένος: απορρίπτεται η ${cmd}`);
    }
    await C.call('lock_unlock');
    check((await C.call('lease_status')).can_write, 'ξεκλείδωμα χωρίς PIN: παίρνει το δικαίωμα');
    await C.call('add_supplier', { name: 'ΞΕΚΛΕΙΔΩΜΕΝΟΣ' });
    const rl = await C.call('lock_relock');
    check(rl.locked && !rl.error, 'ξανακλείδωμα: κλειδώνει και ανεβάζει τη βάση');
    check(!(await C.call('lease_status')).can_write, 'ξανακλείδωμα: αφήνει το δικαίωμα');
    await A.call('lease_tick');
    check((await A.call('get_suppliers')).some(s => s.name === 'ΞΕΚΛΕΙΔΩΜΕΝΟΣ'), 'η καταχώρηση του ξεκλειδωμένου έφτασε στον NAS');
    // Ξεκλείδωμα χωρίς καμία καταχώρηση + NAS που δεν απαντά: δεν υπάρχει τίποτα να χαθεί, άρα κλειδώνει κανονικά.
    await A.call('lease_release');
    await C.call('lock_unlock');
    check((await C.call('lease_status')).can_write, 'ξεκλείδωμα χωρίς αλλαγές: παίρνει το δικαίωμα');
    fs.renameSync(nas, nas + '-off');
    try {
      const r2 = await C.call('lock_relock');
      check(r2.locked && !r2.error, 'NAS εκτός σύνδεσης και καμία αλλαγή: κλειδώνει χωρίς σφάλμα');
    } finally { fs.renameSync(nas + '-off', nas); }
  } finally { await C.stop(); }

  // Ανάληψη όταν η λήψη της νεότερης βάσης αποτυγχάνει: ο νέος κάτοχος ΔΕΝ γράφει πάνω στην παλιά τοπική βάση.
  await A.call('lease_acquire');
  await A.call('add_supplier', { name: 'ΠΡΙΝ ΤΗΝ ΑΝΑΛΗΨΗ' });
  const rel = await A.call('lease_release');
  check(!rel.release_error, 'ο προηγούμενος κάτοχος ανεβάζει και αφήνει το δικαίωμα');
  const nasDb = path.join(nas, 'sync', 'invoicebook_current.db');
  const good = fs.readFileSync(nasDb);
  fs.writeFileSync(nasDb, Buffer.from('δεν είναι βάση sqlite'));
  try {
    const tk = await B.call('lease_takeover');
    check(tk.pull_block && !tk.can_write, 'ανάληψη με αποτυχία λήψης: μπλοκάρει την εγγραφή');
    check((await B.call('add_supplier', { name: 'ΠΑΝΩ ΣΤΗΝ ΠΑΛΙΑ' }).then(() => '', e => e.message)) !== '', 'ανάληψη με αποτυχία λήψης: απορρίπτεται η καταχώρηση');
  } finally { fs.writeFileSync(nasDb, good); }
  const sl = await B.call('sync_load');
  check(sl.load_result?.ok && sl.can_write && !sl.pull_block, 'μετά τη φόρτωση της νεότερης βάσης επιτρέπεται η εγγραφή');
  check((await B.call('get_suppliers')).some(x => x.name === 'ΠΡΙΝ ΤΗΝ ΑΝΑΛΗΨΗ'), 'ο νέος κάτοχος βλέπει τις αλλαγές του προηγούμενου');
  await B.call('add_supplier', { name: 'ΜΕΤΑ ΤΗΝ ΑΝΑΛΗΨΗ' });
  console.log('SMOKE TEST OK');
} catch (e) {
  console.error(e.message);
  process.exitCode = 1;
} finally {
  await A.stop(); await B.stop();
  fs.rmSync(tmp, { recursive: true, force: true });
}
