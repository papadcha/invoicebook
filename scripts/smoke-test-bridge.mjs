#!/usr/bin/env node
// Δοκιμή του πακεταρισμένου bridge.exe σε προσωρινούς φακέλους (ψεύτικος NAS — δεν αγγίζει πραγματικά δεδομένα):
// ελληνικά μέσω stdin/stdout, σχήμα βάσης από το bundle, αναφορά ΕΦΚ, και δύο «υπολογιστές» με κοινό NAS.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const exe = path.resolve(process.argv[2] || 'dist/bridge/bridge.exe');
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'ib-smoke-'));
const nas = path.join(tmp, 'nas');
fs.mkdirSync(path.join(nas, 'pdf_store'), { recursive: true });

function start(name) {
  const dir = path.join(tmp, name);
  fs.mkdirSync(dir);
  const p = spawn(exe, [], { cwd: dir, env: { ...process.env, INVOICEBOOK_DATA_DIR: dir,
    INVOICES_DB_PATH: path.join(dir, 'invoicebook.db'), INVOICEBOOK_PDF_DIR: path.join(nas, 'pdf_store'),
    COMPUTERNAME: name } });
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
  const merged = fs.readdirSync(path.join(nas, 'pdf_store')).filter(f => f.endsWith('.pdf'));
  check(merged.length === 1, 'ένωση πολυσέλιδων PDF (pypdf) στον φάκελο PDF του NAS');
  console.log('SMOKE TEST OK');
} catch (e) {
  console.error(e.message);
  process.exitCode = 1;
} finally {
  await A.stop(); await B.stop();
  fs.rmSync(tmp, { recursive: true, force: true });
}
