import { escapeHtml, _lock, attachAutocomplete } from '../../../js/utils.js';

// ── ΑΝΤΙΓΡΑΦΑ ΑΣΦΑΛΕΙΑΣ ──────────────────────────────────────────────────────
// Port από intake-tool/js/backup.js (ήδη δουλεμένο εκεί, με backend/backup.py ήδη
// αντιγραμμένο στο invoicebook από τη Φάση 1 του backup-on-close). Το progress overlay
// κατά το κλείσιμο ζει στο js/main-app.js (global, όχι εδώ) — ήδη ported εκεί.

let currentPaths = [];
let currentRemotes = [];

function pathRowHtml(value) {
  return `
    <div class="picker-row" data-bk-path-row style="margin-bottom:8px;">
      <input type="text" data-bk-path-input placeholder="π.χ. D:\\Backups\\invoicebook, \\\\NAS\\share\\..., ή mega:invoicebook-backup" value="${escapeHtml(value || '')}" style="flex:1; min-width:280px;">
      <button type="button" class="btn btn-outline btn-sm" data-bk-pick>📁 Επιλογή</button>
      <span class="items-remove-btn" data-bk-remove-row title="Αφαίρεση">✕</span>
    </div>`;
}
attachAutocomplete(document.getElementById('bk-paths-list'), '[data-bk-path-input]', () => currentRemotes);

function wireRow(row) {
  row.querySelector('[data-bk-pick]').addEventListener('click', async () => {
    if (!window.api?.openDir) return;
    const dir = await window.api.openDir();
    if (dir) row.querySelector('[data-bk-path-input]').value = dir;
  });
  row.querySelector('[data-bk-remove-row]').addEventListener('click', () => row.remove());
}

function renderPathsList() {
  const el = document.getElementById('bk-paths-list');
  el.innerHTML = (currentPaths.length ? currentPaths : ['']).map(pathRowHtml).join('');
  el.querySelectorAll('[data-bk-path-row]').forEach(wireRow);
}

document.getElementById('bk-add-path-btn').addEventListener('click', () => {
  const list = document.getElementById('bk-paths-list');
  list.insertAdjacentHTML('beforeend', pathRowHtml(''));
  wireRow(list.lastElementChild);
});

function readPathsFromForm() {
  return Array.from(document.querySelectorAll('#bk-paths-list [data-bk-path-input]'))
    .map(inp => inp.value.trim())
    .filter(Boolean);
}

async function renderRemotesTable() {
  const el = document.getElementById('bk-remotes-table');
  try {
    const remotes = await pyCall('list_remotes_detail') || [];
    currentRemotes = remotes.map(r => r.remote);
    if (!remotes.length) {
      el.innerHTML = `<p class="muted-sm">Δεν υπάρχουν rclone remotes — πάτησε "+ Νέο Remote".</p>`;
      return;
    }
    const typeLabels = { mega: 'Mega', drive: 'Google Drive', dropbox: 'Dropbox', onedrive: 'OneDrive', s3: 'Amazon S3', b2: 'Backblaze B2' };
    el.innerHTML = `
      <div class="table-wrap">
        <table>
          <thead><tr><th>Όνομα</th><th>Πάροχος</th><th></th></tr></thead>
          <tbody>${remotes.map(r => `
            <tr>
              <td class="mono">${escapeHtml(r.remote)}</td>
              <td class="muted-sm">${escapeHtml(typeLabels[r.type] || r.type)}</td>
              <td><button class="btn btn-danger btn-sm" data-bk-del-remote="${escapeHtml(r.name)}">Διαγραφή</button></td>
            </tr>`).join('')}
          </tbody>
        </table>
      </div>`;
    el.querySelectorAll('[data-bk-del-remote]').forEach(btn => btn.addEventListener('click', () => {
      App.confirmDelete(`Διαγραφή remote "${btn.dataset.bkDelRemote}";`, async () => {
        const r = await pyCall('delete_remote', { name: btn.dataset.bkDelRemote });
        if (!r?.ok) { App.toast('Σφάλμα: ' + (r?.error || 'άγνωστο'), 'fail'); return; }
        renderRemotesTable();
      });
    }));
  } catch (e) {
    el.innerHTML = `<p style="color:var(--danger);">Σφάλμα: ${escapeHtml(e.message)}</p>`;
  }
}

document.getElementById('bk-new-remote-btn').addEventListener('click', async () => {
  if (!window.api?.openRcloneTerminal) return;
  const r = await window.api.openRcloneTerminal();
  if (!r.ok) { App.toast(r.error, 'fail'); return; }
  App.toast('Ρύθμισε το remote στο παράθυρο τερματικού που άνοιξε, μετά γύρνα εδώ.', 'ok');
});

async function renderHistory() {
  const el = document.getElementById('bk-history');
  const paths = readPathsFromForm();
  if (!paths.length) {
    el.innerHTML = `<p class="muted-sm">Όρισε τουλάχιστον έναν προορισμό για να δεις ιστορικό.</p>`;
    return;
  }
  el.innerHTML = paths.map(p => `<p class="muted-sm">Φόρτωση — ${escapeHtml(p)}...</p>`).join('');
  const sections = [];
  for (const p of paths) {
    let rows = '';
    try {
      const backups = await pyCallStrict('list_backups', { folder: p }) || [];
      if (!backups.length) {
        rows = `<tr><td colspan="3" class="muted-sm" style="text-align:center; padding:10px;">Δεν υπάρχουν αντίγραφα ακόμα</td></tr>`;
      } else {
        rows = backups.slice(0, 10).map(b => `
          <tr>
            <td class="mono">${escapeHtml(b.ts)}</td>
            <td class="muted-sm" style="text-align:right;">${b.size_kb} KB</td>
            <td style="text-align:right;"><button class="btn btn-outline btn-sm" data-bk-restore="${escapeHtml(b.path)}">Επαναφορά</button></td>
          </tr>`).join('');
      }
    } catch (e) {
      rows = `<tr><td colspan="3" style="color:var(--danger);">Σφάλμα: ${escapeHtml(e.message)}</td></tr>`;
    }
    sections.push(`
      <div style="margin-bottom:16px;">
        <p class="muted-sm" style="font-weight:600;">${escapeHtml(p)}</p>
        <div class="table-wrap">
          <table><thead><tr><th>Ημερομηνία</th><th></th><th></th></tr></thead><tbody>${rows}</tbody></table>
        </div>
      </div>`);
  }
  el.innerHTML = sections.join('');
  el.querySelectorAll('[data-bk-restore]').forEach(btn => btn.addEventListener('click', () => {
    const backupPath = btn.dataset.bkRestore;
    App.confirmDelete(
      `Επαναφορά από αυτό το αντίγραφο; Τα τρέχοντα δεδομένα θα αντικατασταθούν (κρατείται αυτόματο αντίγραφο ασφαλείας πριν, δεν αναιρείται μετά). Η εφαρμογή θα ξαναφορτωθεί.`,
      async () => {
        try {
          const r = await pyCallStrict('restore_backup', { path: backupPath });
          if (r.ok) {
            App.toast('✅ Επαναφορά ολοκληρώθηκε — επανεκκίνηση...', 'ok');
            setTimeout(() => window.location.reload(), 1200);
          }
        } catch (e) {
          App.toast('Σφάλμα επαναφοράς: ' + e.message, 'fail');
        }
      }
    );
  }));
}

async function renderPdfArchiveList() {
  const el = document.getElementById('bk-pdf-archive-list');
  const paths = readPathsFromForm();
  if (!paths.length) {
    el.innerHTML = `<p class="muted-sm">Όρισε τουλάχιστον έναν προορισμό για να δεις πλήρη αρχεία.</p>`;
    return;
  }
  const sections = [];
  for (const p of paths) {
    let rows = '';
    try {
      const archives = await pyCallStrict('list_pdf_archives', { folder: p }) || [];
      if (!archives.length) {
        rows = `<tr><td colspan="3" class="muted-sm" style="text-align:center; padding:10px;">Δεν υπάρχει πλήρες αρχείο ακόμα</td></tr>`;
      } else {
        rows = archives.map(a => `
          <tr>
            <td class="mono">${escapeHtml(a.ts)}</td>
            <td class="muted-sm" style="text-align:right;">${a.size_mb} MB</td>
            <td style="text-align:right;"><button class="btn btn-outline btn-sm" data-pdf-restore="${escapeHtml(a.path)}">Επαναφορά</button></td>
          </tr>`).join('');
      }
    } catch (e) {
      rows = `<tr><td colspan="3" style="color:var(--danger);">Σφάλμα: ${escapeHtml(e.message)}</td></tr>`;
    }
    sections.push(`
      <div style="margin-bottom:16px;">
        <p class="muted-sm" style="font-weight:600;">${escapeHtml(p)}</p>
        <div class="table-wrap">
          <table><thead><tr><th>Ημερομηνία</th><th></th><th></th></tr></thead><tbody>${rows}</tbody></table>
        </div>
      </div>`);
  }
  el.innerHTML = sections.join('');
  el.querySelectorAll('[data-pdf-restore]').forEach(btn => btn.addEventListener('click', () => {
    const archivePath = btn.dataset.pdfRestore;
    App.confirmDelete(
      `Επαναφορά ολόκληρου του pdf_store από αυτό το αρχείο; Ο τρέχων φάκελος pdf_store θα αντικατασταθεί (κρατείται σαν ".prerestore" δίπλα, δεν διαγράφεται αυτόματα). Η εφαρμογή θα ξαναφορτωθεί.`,
      async () => {
        try {
          const r = await pyCallStrict('restore_pdf_store', { path: archivePath });
          if (r.ok) {
            App.toast('✅ Επαναφορά pdf_store ολοκληρώθηκε — επανεκκίνηση...', 'ok');
            setTimeout(() => window.location.reload(), 1200);
          } else {
            App.toast('Σφάλμα επαναφοράς: ' + (r.error || 'άγνωστο'), 'fail');
          }
        } catch (e) {
          App.toast('Σφάλμα επαναφοράς: ' + e.message, 'fail');
        }
      }
    );
  }));
}

document.getElementById('bk-pdf-archive-now-btn').addEventListener('click', async () => {
  const btn = document.getElementById('bk-pdf-archive-now-btn');
  const unlock = _lock(btn);
  try {
    const r = await pyCallStrict('run_pdf_archive_now', {});
    const created = (r.results || []).filter(x => x.ok && x.path).length;
    const errs = (r.results || []).filter(x => !x.ok).map(x => x.error).join(' | ');
    if (errs) App.toast('Σφάλμα: ' + errs, 'fail');
    else App.toast(created ? `Δημιουργήθηκαν ${created} πλήρη αρχεία` : 'Ήδη ενημερωμένο, τίποτα νέο', 'ok');
    renderPdfArchiveList();
  } catch (e) {
    App.toast('Σφάλμα: ' + e.message, 'fail');
  } finally {
    unlock();
  }
});

document.getElementById('bk-save-btn').addEventListener('click', async () => {
  const paths = readPathsFromForm();
  const maxKeep = parseInt(document.getElementById('bk-maxkeep').value, 10) || 20;
  const unlock = _lock(document.getElementById('bk-save-btn'));
  try {
    const heartbeat_paths = document.getElementById('bk-hbpath').value.split('\n').map(s => s.trim()).filter(Boolean);
    await pyCallStrict('save_backup_config', { paths, max_keep: maxKeep, heartbeat_paths });
    App.toast('Οι ρυθμίσεις αποθηκεύτηκαν', 'ok');
    document.getElementById('bk-maxkeep-label').textContent = maxKeep;
    renderHistory();
    renderPdfArchiveList();
  } catch (e) {
    App.toast('Σφάλμα: ' + e.message, 'fail');
  } finally {
    unlock();
  }
});

document.getElementById('bk-now-btn').addEventListener('click', async () => {
  const unlock = _lock(document.getElementById('bk-now-btn'));
  try {
    const r = await pyCallStrict('run_backup', {});
    if (r.ok) {
      const dur = r.total_elapsed_sec != null ? ` (${r.total_elapsed_sec}δ)` : '';
      App.toast('Backup ολοκληρώθηκε' + dur, 'ok');
    } else {
      const errs = (r.results || [])
        .flatMap(x => [x.db, x.pdf_store])
        .filter(x => x && !x.ok)
        .map(x => x.error)
        .join(' | ');
      App.toast('Σφάλμα backup: ' + (errs || r.error || 'άγνωστο'), 'fail');
    }
    renderLastStatus(await pyCall('get_backup_config'));
    renderHistory();
    renderPdfArchiveList();
  } catch (e) {
    App.toast('Σφάλμα: ' + e.message, 'fail');
  } finally {
    unlock();
  }
});

function renderLastStatus(cfg) {
  const el = document.getElementById('bk-last-status');
  if (!cfg?.last_backup) { el.style.display = 'none'; return; }
  const ok = cfg.last_status !== 'error';
  el.style.display = '';
  const dur = cfg.last_duration_sec != null ? ` (διάρκεια: ${cfg.last_duration_sec}δ)` : '';
  el.textContent = (ok ? '✅ ' : '⚠ ') + `Τελευταίο backup: ${cfg.last_backup}${dur}`;
  el.style.color = ok ? '' : 'var(--danger)';
}

async function renderManualSnapshots() {
  const el = document.getElementById('manual-snap-status');
  const warn = document.getElementById('manual-snap-warning');
  try {
    const s = await pyCallStrict('list_manual_snapshots', {});
    document.getElementById('manual-snap-keep-label').textContent = s.keep;
    el.textContent = s.count
      ? `${s.count} αρχεία, ${s.size_mb} MB — παλιότερο: ${s.oldest}, πιο πρόσφατο: ${s.newest}`
      : 'Κανένα αρχείο αυτή τη στιγμή.';
    warn.style.display = s.warn ? '' : 'none';
  } catch (e) {
    el.textContent = 'Σφάλμα: ' + e.message;
    warn.style.display = 'none';
  }
}

document.getElementById('manual-snap-clean-btn').addEventListener('click', async () => {
  const unlock = _lock(document.getElementById('manual-snap-clean-btn'));
  try {
    const r = await pyCallStrict('prune_manual_snapshots', {});
    App.toast(r.deleted ? `Διαγράφηκαν ${r.deleted} παλιά αντίγραφα` : 'Ήδη μέσα στο όριο, τίποτα να καθαριστεί', 'ok');
    await renderManualSnapshots();
  } catch (e) {
    App.toast('Σφάλμα: ' + e.message, 'fail');
  } finally {
    unlock();
  }
});

function renderEnabledState(enabled) {
  document.getElementById('bk-enabled').checked = enabled !== false;
  document.getElementById('bk-disabled-note').style.display = enabled === false ? '' : 'none';
}

document.getElementById('bk-enabled').addEventListener('change', async (e) => {
  const enabled = e.target.checked;
  try {
    await pyCallStrict('set_backup_enabled', { enabled });
    renderEnabledState(enabled);
    App.toast(enabled ? 'Backup-on-close ενεργό σε αυτό το μηχάνημα' : 'Backup-on-close απενεργοποιήθηκε σε αυτό το μηχάνημα', 'ok');
  } catch (err) {
    e.target.checked = !enabled;
    App.toast('Σφάλμα: ' + err.message, 'fail');
  }
});

// ── ΕΞΑΓΩΓΗ / ΕΙΣΑΓΩΓΗ ΡΥΘΜΙΣΕΩΝ BACKUP ───────────────────────────────────────
// Βλ. backend/backup.py (export_config / preview_config_import / apply_config_import). Χωρίς μυστικά στο αρχείο.

document.getElementById('bk-folders-only').addEventListener('change', async (e) => {
  const enabled = e.target.checked;
  try {
    await pyCallStrict('set_close_backup_folders_only', { enabled });
    App.toast(enabled ? 'Το backup στο κλείσιμο γράφει μόνο σε φακέλους/NAS' : 'Το backup στο κλείσιμο γράφει σε όλους τους προορισμούς', 'ok');
  } catch (err) {
    e.target.checked = !enabled;
    App.toast('Σφάλμα: ' + err.message, 'fail');
  }
});

document.getElementById('bk-cfg-export-btn').addEventListener('click', async () => {
  const path = await window.api.saveJsonFile('invoicebook-backup-config.json');
  if (!path) return;
  try {
    const r = await pyCallStrict('export_backup_config', { path });
    App.toast(`Εξαγωγή ολοκληρώθηκε (${r.paths} προορισμοί)`, 'ok');
  } catch (err) {
    App.toast('Σφάλμα εξαγωγής: ' + err.message, 'fail');
  }
});

document.getElementById('bk-cfg-import-btn').addEventListener('click', async () => {
  const panel = document.getElementById('bk-cfg-import-panel');
  const path = await window.api.openJsonFile();
  if (!path) return;
  let prev;
  try {
    prev = await pyCallStrict('preview_backup_config_import', { path });
  } catch (err) {
    App.toast('Σφάλμα: ' + err.message, 'fail');
    return;
  }
  const rows = prev.paths.map((p, i) => `
    <div style="display:flex; align-items:flex-start; gap:8px; margin-bottom:6px;">
      <input type="checkbox" data-cfg-pick="${i}" ${p.ok ? 'checked' : ''} style="width:auto; margin-top:3px;">
      <div style="flex:1; min-width:0;">
        <div>${p.ok ? '✅' : '⚠️'} <code>${escapeHtml(p.path)}</code> <span class="muted-sm">(${p.kind === 'rclone' ? 'cloud' : 'φάκελος/NAS'})</span></div>
        ${p.error ? `<div class="muted-sm" style="color:#a16207;">${escapeHtml(p.error)}</div>` : ''}
      </div>
    </div>`).join('') || '<p class="muted-sm">Το αρχείο δεν περιέχει προορισμούς.</p>';
  const st = prev.settings;
  panel.innerHTML = `
    <div style="border:1px solid var(--border); border-radius:8px; padding:14px;">
      <div style="font-weight:600; margin-bottom:8px;">Εισαγωγή από ${escapeHtml(prev.file.exported_from || '—')} (${escapeHtml(prev.file.exported_at || '—')})</div>
      <div class="muted-sm" style="margin-bottom:8px;">Διάλεξε ποιους προορισμούς θα κρατήσεις — οι τωρινοί προορισμοί <b>αντικαθίστανται</b> από την επιλογή σου.</div>
      ${rows}
      <div style="display:flex; align-items:center; gap:8px; margin:12px 0;">
        <input type="checkbox" id="bk-cfg-apply-settings" checked style="width:auto;">
        <label for="bk-cfg-apply-settings" style="margin:0;">Εφαρμογή και των ρυθμίσεων: αντίγραφα ανά προορισμό ${st.max_keep}, backup-on-close ${st.enabled ? 'ενεργό' : 'ανενεργό'}, μόνο φάκελοι/NAS στο κλείσιμο: ${st.close_backup_folders_only ? 'ναι' : 'όχι'}</label>
      </div>
      <div class="form-actions">
        <button type="button" class="btn btn-primary btn-sm" id="bk-cfg-apply-btn">Εφαρμογή</button>
        <button type="button" class="btn btn-outline btn-sm" id="bk-cfg-cancel-btn">Άκυρο</button>
      </div>
    </div>`;
  panel.style.display = '';
  document.getElementById('bk-cfg-cancel-btn').addEventListener('click', () => { panel.style.display = 'none'; panel.innerHTML = ''; });
  document.getElementById('bk-cfg-apply-btn').addEventListener('click', async () => {
    const selected = [...panel.querySelectorAll('[data-cfg-pick]')]
      .filter(c => c.checked).map(c => prev.paths[Number(c.dataset.cfgPick)].path);
    const applySettings = document.getElementById('bk-cfg-apply-settings').checked;
    try {
      const r = await pyCallStrict('apply_backup_config_import', { path, selected_paths: selected, apply_settings: applySettings });
      panel.style.display = 'none'; panel.innerHTML = '';
      App.toast(`Εισαγωγή ολοκληρώθηκε (${r.paths} προορισμοί)${r.saved_copy ? ' — το προηγούμενο αρχείο κρατήθηκε ως ' + r.saved_copy : ''}`, 'ok');
      await loadBackupSettings();
    } catch (err) {
      App.toast('Σφάλμα εισαγωγής: ' + err.message, 'fail');
    }
  });
});


async function loadBackupSettings() {
  const cfg = await pyCall('get_backup_config') || { paths: [], max_keep: 20 };
  currentPaths = cfg.paths || [];
  document.getElementById('bk-hbpath').value = (cfg.heartbeat_paths ?? []).join('\n');
  document.getElementById('bk-maxkeep').value = cfg.max_keep ?? 20;
  document.getElementById('bk-maxkeep-label').textContent = cfg.max_keep ?? 20;
  renderEnabledState(cfg.enabled);
  document.getElementById('bk-folders-only').checked = cfg.close_backup_folders_only === true;
  const cf = document.getElementById('bk-conflicts');
  if (cf) {
    cf.style.display = (cfg.conflicts && cfg.conflicts.length) ? '' : 'none';
    cf.textContent = (cfg.conflicts && cfg.conflicts.length)
      ? '⛔ Ρύθμιση που δεν επιτρέπεται — το backup ΔΕΝ θα γράψει σε αυτούς τους προορισμούς μέχρι να διορθωθούν: ' + cfg.conflicts.join(' ')
      : '';
  }
  renderPathsList();
  // Ο προορισμός που παράγεται από τον «Φάκελο InvoiceBook στον NAS» δεν αλλάζει/αφαιρείται από εδώ
  if (cfg.nas_dir && cfg.nas_backup) {
    document.querySelectorAll('#bk-paths-list [data-bk-path-row]').forEach(row => {
      const i = row.querySelector('[data-bk-path-input]');
      if (i.value !== cfg.nas_backup) return;
      i.readOnly = true;
      i.title = 'Παράγεται από τον «Φάκελο InvoiceBook στον NAS» (παραπάνω)';
      row.querySelector('[data-bk-pick]').style.display = 'none';
      row.querySelector('[data-bk-remove-row]').style.display = 'none';
    });
  }
  renderLastStatus(cfg);
  await renderRemotesTable();
  await renderHistory();
  await renderPdfArchiveList();
  await renderManualSnapshots();
}

loadBackupSettings();

// ── ΦΑΚΕΛΟΣ PDF (ανά υπολογιστή) ────────────────────────────────────────────
(async () => {
  const input = document.getElementById('pdfdir-input');
  const status = document.getElementById('pdfdir-status');
  const info = await window.api.getPdfDir();
  if (info.nasDir) {                           // ο φάκελος PDF παράγεται από τον φάκελο NAS
    input.disabled = true;
    document.getElementById('pdfdir-pick-btn').disabled = true;
    document.getElementById('pdfdir-save-btn').disabled = true;
    input.value = info.current;
    status.textContent = 'Ορίζεται από τον «Φάκελο InvoiceBook στον NAS» (παραπάνω).';
    return;
  }
  input.value = info.saved;
  input.placeholder = info.default;
  status.textContent = `Σε χρήση τώρα: ${info.current}` + (info.env ? ' (ορίζεται από τη μεταβλητή INVOICEBOOK_PDF_DIR)' : '');
  document.getElementById('pdfdir-pick-btn').addEventListener('click', async () => {
    const dir = await window.api.openDir();
    if (dir) input.value = dir;
  });
  document.getElementById('pdfdir-save-btn').addEventListener('click', async () => {
    const r = await window.api.setPdfDir(input.value);
    if (!r.ok) status.textContent = r.error;
  });
})();

// ── ΛΕΙΤΟΥΡΓΙΑ (ανάγνωση μόνο / PIN) ΚΑΙ ΕΚΔΟΣΗ ────────────────────────────
function showUpdate(version, u) {
  const el = document.getElementById('update-text');
  if (!el) return;
  const extra = {
    checking: 'γίνεται έλεγχος…',
    current: 'είναι η τελευταία',
    downloading: `κατεβαίνει η ${u.version}…`,
    ready: `η ${u.version} θα εγκατασταθεί όταν κλείσεις το πρόγραμμα`,
    error: 'δεν ήταν δυνατός ο έλεγχος για νεότερη',
  }[u.status];
  el.textContent = `InvoiceBook ${version}` + (extra ? ` — ${extra}` : '');
}

(async () => {
  const $ = id => document.getElementById(id);
  const mode = await window.api.getAppMode();
  const status = $('lock-status');
  let rows = [];

  const nowText = r => r.writing ? (r.locked ? '🔓 ξεκλείδωτος — γράφει' : '✏️ γράφει') : '';
  // Η στήλη «Τώρα» ανανεώνεται μόνη της (χωρίς να πειράζει ό,τι πληκτρολογεί ο διαχειριστής)
  setInterval(async () => {
    if (!document.getElementById('lock-table') || !document.querySelector('.lock-now')) return;
    const l = await window.pyCall('lock_get_list').catch(() => null);
    if (!l || !l.rows) return;
    document.querySelectorAll('.lock-now').forEach(td => {
      const r = l.rows.find(x => x.computer === td.dataset.computer);
      td.textContent = r ? nowText(r) : '';
    });
  }, 10000);

  const draw = () => {
    $('lock-table').innerHTML = '<div class="table-wrap"><table><thead><tr><th>Υπολογιστής</th><th>Όνομα</th><th>Κλειδωμένος</th><th>Τώρα</th><th>Τελευταία φορά</th></tr></thead><tbody>' +
      rows.map((r, i) => `<tr><td>${escapeHtml(r.computer)}${r.me ? ' <b>(αυτός)</b>' : ''}</td>` +
        `<td><input type="text" data-i="${i}" class="lock-label" value="${escapeHtml(r.label || '')}" style="width:160px;"></td>` +
        `<td><input type="checkbox" data-i="${i}" class="lock-check" ${r.locked ? 'checked' : ''}>${r.listed ? '' : ' <span class="muted-sm">(νέος)</span>'}</td>` +
        `<td class="lock-now" data-computer="${escapeHtml(r.computer)}">${nowText(r)}</td>` +
        `<td class="muted-sm">${r.last_seen ? new Date(r.last_seen).toLocaleString('el-GR') : '—'}</td></tr>`).join('') + '</tbody></table></div>';
    document.querySelectorAll('.lock-check').forEach(el => el.addEventListener('change', () => { rows[+el.dataset.i].locked = el.checked; }));
    document.querySelectorAll('.lock-label').forEach(el => el.addEventListener('input', () => { rows[+el.dataset.i].label = el.value; }));
  };

  const load = async () => {
    const l = await window.pyCall('lock_get_list');
    if (!l) { status.textContent = 'Δεν ήταν δυνατή η ανάγνωση της λίστας.'; return; }
    rows = l.rows;
    $('lock-minutes').value = l.lock_after_minutes;
    $('lock-pin').style.display = l.pin_set ? '' : 'none';
    $('lock-newpin').placeholder = l.pin_set ? 'Νέο PIN (προαιρετικά, για αλλαγή)' : 'Όρισε PIN (4–12 ψηφία)';
    status.textContent = !l.has_folder ? 'Δεν έχει οριστεί φάκελος NAS στα αντίγραφα ασφαλείας — η λίστα δεν μπορεί να αποθηκευτεί.'
      : l.updated ? `Τελευταία αλλαγή: ${new Date(l.updated).toLocaleString('el-GR')} από ${l.updated_from}.`
      : 'Δεν υπάρχει ακόμα λίστα στον NAS — όλοι οι υπολογιστές ανοίγουν κλειδωμένοι. Όρισε PIN και ποιοι είναι ελεύθεροι.';
    draw();
  };
  await load();

  $('lock-save-btn').addEventListener('click', async () => {
    try {
      await window.pyCallStrict('lock_save_list', { pin: $('lock-pin').value, new_pin: $('lock-newpin').value,
        lock_after_minutes: $('lock-minutes').value, computers: rows });
      $('lock-pin').value = $('lock-newpin').value = '';
      await load();
      status.textContent = 'Αποθηκεύτηκε. Οι υπολογιστές το παίρνουν σε περίπου 90″. ' + status.textContent;
    } catch (e) { status.textContent = e.message; }
  });

  showUpdate(mode.version, mode.update);
  window.api.onUpdateState(u => showUpdate(mode.version, u));
  $('update-check-btn').addEventListener('click', async () => showUpdate(mode.version, await window.api.checkUpdate()));
})();

// ── ΦΑΚΕΛΟΣ INVOICEBOOK ΣΤΟΝ NAS (ανά υπολογιστή) ───────────────────────────
(async () => {
  const input = document.getElementById('nasdir-input');
  const status = document.getElementById('nasdir-status');
  if (!input) return;
  const info = await window.api.getPdfDir();
  input.value = info.nasDir || '';
  status.textContent = info.nasDir
    ? `Σε χρήση: PDF → ${info.nasDir}\\pdf_store · backup → ${info.nasDir}\\backup`
    : (info.env ? 'Ο φάκελος PDF ορίζεται από τη μεταβλητή INVOICEBOOK_PDF_DIR — δεν αλλάζει από εδώ.' : 'Δεν έχει οριστεί (χειροκίνητη ρύθμιση).');
  document.getElementById('nasdir-pick-btn').addEventListener('click', async () => {
    const dir = await window.api.openDir();
    if (dir) input.value = dir;
  });
  document.getElementById('nasdir-save-btn').addEventListener('click', async () => {
    const value = input.value.trim();
    if (!value && info.nasDir && !await App.confirmAsync('Θα επιστρέψεις στη χειροκίνητη ρύθμιση. Οι τρέχοντες προορισμοί και ο φάκελος PDF μένουν όπως είναι. Συνέχεια;')) return;
    let r = await window.api.setNasDir(value, false);
    if (!r.ok && r.needCreate && r.needCreate.length) {
      if (!await App.confirmAsync(`Στον φάκελο «${value}» λείπουν οι υποφάκελοι: ${r.needCreate.join(', ')}. Να δημιουργηθούν;`)) return;
      r = await window.api.setNasDir(value, true);
    }
    if (!r.ok) status.textContent = r.error || 'Δεν αποθηκεύτηκε.';
  });
})();
