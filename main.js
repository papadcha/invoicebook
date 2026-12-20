const { app, BrowserWindow, dialog, ipcMain, shell } = require('electron');
const { spawn } = require('child_process');
const path = require('path');
const os = require('os');
const fs = require('fs');

let mainWindow = null;
let pythonProcess = null;
let pendingRequests = {};
let reqCounter = 0;
let bridgeReady = false;
let queuedMessages = [];

// BACKEND_DIR is where the backend *code* lives (bridge.py, database.py) —
// this never changes. DATA_DIR is where the *data* (db, pdf_store) lives:
// the OS user-data dir once packaged, or next to the backend folder during
// unpackaged dev runs so it's easy to find/inspect/reset.
const BACKEND_DIR = path.join(__dirname, 'backend');
const DATA_DIR = app.isPackaged ? app.getPath('userData') : BACKEND_DIR;
// INVOICES_DB_PATH is the same override intake-tool and report-tool honour, so
// one launcher (intake-tool's launch-portable.ps1) can point all three at the
// same db, e.g. on the external drive. pdf_store always lives next to the db.
const DB_PATH = process.env.INVOICES_DB_PATH || path.join(DATA_DIR, 'invoicebook.db');
// INVOICEBOOK_PDF_DIR: ρητή θέση του pdf_store (π.χ. στον NAS)· περνά αυτούσιο και στο Python.
// Ρύθμιση ανά υπολογιστή (σελίδα Ρυθμίσεις → «Φάκελος PDF»): δεν ταξιδεύει με τη βάση ούτε με το backup config.
const PC_CONFIG_PATH = path.join(DATA_DIR, 'pc_config.json');
function readPcConfig() {
  try { return JSON.parse(fs.readFileSync(PC_CONFIG_PATH, 'utf8')); } catch { return {}; }
}
const DEFAULT_PDF_DIR = path.join(path.dirname(DB_PATH), 'pdf_store');
// «Φάκελος InvoiceBook στον NAS» (pc_config.nasDir): ο φάκελος PDF παράγεται ως <γονικός>\pdf_store (και ο προορισμός backup ως
// <γονικός>\backup, βλ. backend/backup.py `set_nas_dir`) — πάντα αδέλφια, ώστε να μην μπλέκονται.
function nasPdfDir(cfg) { return cfg.nasDir ? path.join(cfg.nasDir, 'pdf_store') : ''; }
const PDF_STORE_DIR = process.env.INVOICEBOOK_PDF_DIR || nasPdfDir(readPcConfig()) || readPcConfig().pdfDir || DEFAULT_PDF_DIR;

function writePcConfig(cfg) {
  fs.writeFileSync(PC_CONFIG_PATH, JSON.stringify(cfg, null, 2), 'utf8');
}

// Αυτόματες ενημερώσεις από τα GitHub Releases (μόνο στην εγκατεστημένη εφαρμογή): η νέα έκδοση κατεβαίνει
// στο παρασκήνιο και εγκαθίσταται όταν κλείσει το πρόγραμμα.
let autoUpdater = null;
let updateState = { status: 'idle', version: null, error: null };

function setUpdateState(patch) {
  updateState = { ...updateState, ...patch };
  mainWindow?.webContents.send('update-state', updateState);
}

function setupAutoUpdater() {
  if (!app.isPackaged) return;
  autoUpdater = require('electron-updater').autoUpdater;
  autoUpdater.autoDownload = true;
  autoUpdater.autoInstallOnAppQuit = true;
  autoUpdater.on('checking-for-update', () => setUpdateState({ status: 'checking', error: null }));
  autoUpdater.on('update-not-available', () => setUpdateState({ status: 'current' }));
  autoUpdater.on('update-available', info => setUpdateState({ status: 'downloading', version: info.version }));
  autoUpdater.on('update-downloaded', info => setUpdateState({ status: 'ready', version: info.version }));
  autoUpdater.on('error', err => {
    console.error('[Update]', err.message);
    if (updateState.status !== 'ready') setUpdateState({ status: 'error', error: err.message });
  });
  checkForUpdates();
  setInterval(checkForUpdates, 4 * 60 * 60 * 1000);
}

function checkForUpdates() {
  if (!autoUpdater || ['downloading', 'ready'].includes(updateState.status)) return;
  autoUpdater.checkForUpdates().catch(() => {});   // το σφάλμα φτάνει και στο on('error')
}

// Επανεκκίνηση μετά από αλλαγή ρύθμισης του υπολογιστή. Η ενημέρωση δεν πρέπει να τρέξει πάνω στη νέα
// διεργασία: αναβάλλεται για το επόμενο κανονικό κλείσιμο.
function relaunchApp() {
  if (autoUpdater) autoUpdater.autoInstallOnAppQuit = false;
  setTimeout(() => { app.relaunch(); mainWindow?.close(); }, 300);
}

// A missing db is NOT silently created empty when an explicit path was given or
// when running from the repo: on a fresh machine invoicebook.db doesn't come
// with the git clone, and a new empty db would have the user entering invoices
// into the wrong file without noticing. Only a packaged first run (userData)
// legitimately starts empty. INVOICEBOOK_ALLOW_NEW_DB=1 to start one on purpose.
function missingDbError() {
  const mustExist = !!process.env.INVOICES_DB_PATH || !app.isPackaged;
  if (!mustExist || process.env.INVOICEBOOK_ALLOW_NEW_DB === '1') return null;
  if (fs.existsSync(DB_PATH) && fs.statSync(DB_PATH).size > 0) return null;
  return `Δεν βρέθηκε η βάση τιμολογίων:\n\n${DB_PATH}\n\n` +
    'Δεν δημιουργείται αυτόματα νέα κενή βάση. Αν τα δεδομένα είναι σε φορητό δίσκο, ' +
    'ξεκίνα με το launch-portable.ps1 του intake-tool (-App invoicebook).\n' +
    'Για σκόπιμα νέα βάση: INVOICEBOOK_ALLOW_NEW_DB=1.';
}

function getPythonPath() {
  return os.platform() === 'win32' ? 'python' : 'python3';
}

function startBridge() {
  fs.mkdirSync(DATA_DIR, { recursive: true });

  const backendDir = BACKEND_DIR;
  const bridgeEnv = {
    ...process.env,
    PYTHONUNBUFFERED: '1',
    INVOICEBOOK_DATA_DIR: DATA_DIR,
    INVOICES_DB_PATH: DB_PATH,
    INVOICEBOOK_PDF_DIR: PDF_STORE_DIR,
  };

  // Εγκατεστημένη εφαρμογή: το PyInstaller bridge.exe (χωρίς Python στον υπολογιστή) και το rclone του πακέτου.
  const exeName = os.platform() === 'win32' ? 'bridge.exe' : 'bridge';
  const bridgeExe = app.isPackaged ? path.join(process.resourcesPath, 'bridge', exeName) : null;
  if (app.isPackaged) {
    const rclone = path.join(process.resourcesPath, 'rclone', 'rclone.exe');
    if (fs.existsSync(rclone)) bridgeEnv.INTAKE_TOOL_RCLONE_PATH = rclone;
  }

  const cmd = bridgeExe || getPythonPath();
  const args = bridgeExe ? [] : [path.join(backendDir, 'bridge.py')];
  console.log(`[Bridge] Starting: ${cmd} ${args.join(' ')} (db: ${DB_PATH})`);

  pythonProcess = spawn(cmd, args, {
    cwd: bridgeExe ? DATA_DIR : backendDir,
    stdio: ['pipe', 'pipe', 'pipe'],
    env: bridgeEnv,
  });

  let buffer = '';
  // setEncoding (StringDecoder) αντί για data.toString() ανά κομμάτι: αλλιώς ένας
  // πολυbyte χαρακτήρας (ελληνικά = 2 bytes) που κόβεται στο όριο δύο chunks γίνεται «��».
  pythonProcess.stdout.setEncoding('utf8');
  pythonProcess.stdout.on('data', (data) => {
    buffer += data;
    const lines = buffer.split('\n');
    buffer = lines.pop();
    for (const line of lines) {
      if (!line.trim()) continue;
      try {
        const msg = JSON.parse(line);
        if (msg.ready) {
          console.log('[Bridge] Ready');
          bridgeReady = true;
          for (const m of queuedMessages) pythonProcess.stdin.write(m + '\n');
          queuedMessages = [];
          continue;
        }
        const pending = pendingRequests[msg.id];
        if (pending) {
          delete pendingRequests[msg.id];
          if (msg.error) pending.reject(new Error(msg.error));
          else pending.resolve(msg.result);
        }
      } catch (e) {
        console.error('[Bridge] JSON parse error:', line);
      }
    }
  });

  pythonProcess.stderr.on('data', d => console.error('[Bridge ERR]', d.toString().trim()));
  pythonProcess.on('exit', (code) => {
    console.log(`[Bridge] Exited with code ${code}`);
    if (mainWindow && code !== 0) {
      dialog.showErrorBox('Σφάλμα', `Το Python process τερματίστηκε (κωδικός ${code}).`);
    }
  });
}

function callPython(cmd, payload = {}, timeoutMs = 120000) {
  return new Promise((resolve, reject) => {
    const id = ++reqCounter;
    pendingRequests[id] = { resolve, reject };
    const msg = JSON.stringify({ id, cmd, payload });
    if (bridgeReady) pythonProcess.stdin.write(msg + '\n');
    else queuedMessages.push(msg);
    setTimeout(() => {
      if (pendingRequests[id]) {
        delete pendingRequests[id];
        reject(new Error(`Timeout: ${cmd}`));
      }
    }, timeoutMs);
  });
}

// Το backup μπορεί να αργήσει πολύ περισσότερο από το τυπικό 120s όριο σε αργό
// cloud remote (βλ. backend/backup.py) — ίδιο μοτίβο με το intake-tool.
const RUN_BACKUP_TIMEOUT_MS = 45 * 60 * 1000; // 45 λεπτά
// Το ίδιο ισχύει και για το χειροκίνητο "Δημιουργία Τώρα" του PDF archive:
// backup.py's _do_pdf_archive κάνει rclone copyto με ΔΙΚΟ ΤΟΥ timeout 1800s (30')
// ΑΝΑ προορισμό (π.χ. Z: + pcloud: + mega: = ως 90' συνολικά για ένα ~1.5GB+ zip) —
// χωρίς αυτό, το προεπιλεγμένο 120s όριο του callPython εδώ έκανε timeout πολύ πριν
// τελειώσει το backend, δείχνοντας ψευδές "κόλλημα" ενώ το bridge.py συνέχιζε σιωπηλά
// να δουλεύει στο παρασκήνιο και μπλόκαρε κάθε επόμενη εντολή (ακόμα και το κλείσιμο
// του app) μέχρι να τελειώσει -- βλ. TODO/DONE 2026-09-30.
const RUN_PDF_ARCHIVE_TIMEOUT_MS = RUN_BACKUP_TIMEOUT_MS;

// Πρέπει να μείνει συγχρονισμένο με τη λίστα `if cmd == '...'` του backend/bridge.py —
// αν προστεθεί νέα εντολή εκεί, πρέπει να προστεθεί και εδώ αλλιώς αποτυγχάνει σιωπηλά.
const ALLOWED_PYTHON_COMMANDS = new Set([
  'get_suppliers', 'add_supplier', 'update_supplier', 'delete_supplier',
  'get_orphan_suppliers', 'delete_orphan_suppliers', 'get_suppliers_with_invalid_vat',
  'get_invoice', 'delete_invoice', 'attach_pdf',
  'import_staging_file', 'get_staging_batch', 'update_staging_row', 'confirm_staging_row', 'reject_staging_row',
  'parse_import_file', 'parse_import_files', 'attach_delivery_notes', 'stage_rows', 'list_categories', 'list_machines',
  'find_duplicate_invoice', 'merge_documents',
  'get_supplier_merge_candidates', 'get_supplier_merge_preview', 'merge_suppliers',
  'get_description_merge_candidates', 'merge_item_descriptions',
  'search_item_descriptions', 'preview_description_change',
  'apply_description_change', 'list_description_changes', 'undo_description_change',
  'preview_description_rule', 'apply_description_rule', 'list_description_rules',
  'add_description_rule', 'set_description_rule_active', 'delete_description_rule',
  'delete_description_change', 'purge_description_changes',
  'get_machine_merge_candidates', 'get_machine_merge_preview', 'merge_machines',
  'get_orphan_machines', 'delete_orphan_machines', 'get_single_supplier_plate_machines',
  'get_unit_variants', 'merge_units',
  'get_pdf_store_report', 'delete_orphan_pdfs', 'find_invoices_with_same_pdf',
  'dismiss_merge_candidate',
  'list_invoice_items_by_category', 'get_flagged_invoices', 'get_invoice_status_summary',
  'review_flagged_invoice', 'unreview_flagged_invoice',
  'add_invoice_from_data', 'update_invoice_from_data', 'delete_invoice_item', 'split_invoice_item',
  'expvault_export_preview', 'expvault_export_write', 'expvault_import_receipt_load',
  'generate_efk_report',
  'get_backup_config', 'run_backup', 'save_backup_config', 'set_backup_enabled', 'check_pdf_dir',
  'list_backups', 'restore_backup', 'list_pdf_archives', 'run_pdf_archive_now',
  'restore_pdf_store', 'list_rclone_remotes', 'list_remotes_detail', 'delete_remote',
  'list_manual_snapshots', 'prune_manual_snapshots',
  'list_open_bulk_pools', 'list_allocations', 'add_allocation', 'close_bulk_pool', 'delete_bulk_pool',
  'update_allocation', 'delete_allocation', 'merge_bulk_pools',
  'send_heartbeat', 'list_presence', 'get_presence_status', 'whoami',
  'lease_status', 'lease_tick', 'lease_acquire', 'lease_takeover', 'lease_release', 'sync_load', 'sync_push_force',
  'lease_request_takeover', 'lease_poll', 'lease_close_prepare', 'lease_handover_answer', 'lease_give_up', 'lease_hand_now',
  'lock_status', 'lock_tick', 'lock_unlock', 'lock_relock', 'lock_get_list', 'lock_save_list',
  'export_backup_config', 'preview_backup_config_import', 'apply_backup_config_import', 'set_close_backup_folders_only',
]);

// Heartbeat + ανανέωση του δικαιώματος καταχώρησης (lease) στον ίδιο κύκλο — ίδιο με το ExpVault+.
// Το lease δεν λήγει από καθυστέρηση του δικτύου μέσα στο TTL (300″)· ο κάτοχος το κρατά μέχρι
// κλείσιμο ή παράδοση (βλ. TODO.md «ΑΠΟΦΑΣΗ ΣΧΕΔΙΑΣΜΟΥ»).
const PRESENCE_INTERVAL_MS = 90 * 1000;
let presenceInterval = null;
let pollInterval = null;
const LEASE_POLL_INTERVAL_MS = 5 * 1000;

function startPresenceHeartbeat() {
  const sendOnce = () => callPython('send_heartbeat')
    .catch(e => console.error('[Presence] heartbeat απέτυχε:', e.message))
    .then(() => callPython('lock_tick'))                 // λίστα κλειδώματος από τον NAS (πριν το δικαίωμα)
    .catch(e => console.error('[Lock] ανανέωση απέτυχε:', e.message))
    .then(() => callPython('lease_tick'))
    .catch(e => console.error('[Lease] ανανέωση απέτυχε:', e.message));
  sendOnce();
  presenceInterval = setInterval(sendOnce, PRESENCE_INTERVAL_MS);

  // Γρήγορος κύκλος (5″) για αιτήματα παράδοσης του δικαιώματος — χωρίς I/O στον NAS όταν δεν υπάρχει αίτημα.
  let polling = false;
  pollInterval = setInterval(() => {
    if (polling) return;
    polling = true;
    callPython('lease_poll').catch(() => {}).finally(() => { polling = false; });
  }, LEASE_POLL_INTERVAL_MS);
}

function setupIPC() {
  ipcMain.handle('python', async (event, cmd, payload) => {
    if (!ALLOWED_PYTHON_COMMANDS.has(cmd)) {
      return { ok: false, error: `Άγνωστη εντολή: ${cmd}` };
    }
    try {
      const timeoutMs = cmd === 'run_backup' ? RUN_BACKUP_TIMEOUT_MS
        : cmd === 'run_pdf_archive_now' ? RUN_PDF_ARCHIVE_TIMEOUT_MS
        : undefined;
      return { ok: true, result: await callPython(cmd, payload, timeoutMs) };
    } catch (e) {
      return { ok: false, error: e.message };
    }
  });

  ipcMain.handle('open-import-dialog', async () => {
    const { canceled, filePaths } = await dialog.showOpenDialog(mainWindow, {
      filters: [{ name: 'CSV/JSON', extensions: ['csv', 'json'] }],
      properties: ['openFile'],
    });
    return canceled ? null : filePaths[0];
  });

  ipcMain.handle('open-json-dialog', async () => {
    const { canceled, filePaths } = await dialog.showOpenDialog(mainWindow, {
      filters: [{ name: 'JSON', extensions: ['json'] }],
      properties: ['openFile'],
    });
    return canceled ? null : filePaths[0];
  });

  ipcMain.handle('open-import-pdfs-dialog', async () => {
    const { canceled, filePaths } = await dialog.showOpenDialog(mainWindow, {
      filters: [{ name: 'PDF τιμολογίων NITROCHEM', extensions: ['pdf'] }],
      properties: ['openFile', 'multiSelections'],
    });
    return canceled ? null : filePaths;
  });

  ipcMain.handle('save-json-dialog', async (event, defaultName) => {
    const { canceled, filePath } = await dialog.showSaveDialog(mainWindow, {
      defaultPath: defaultName || 'export.json',
      filters: [{ name: 'JSON', extensions: ['json'] }],
    });
    return canceled ? null : filePath;
  });

  ipcMain.handle('open-pdf-dialog', async () => {
    const { canceled, filePaths } = await dialog.showOpenDialog(mainWindow, {
      filters: [{ name: 'PDF', extensions: ['pdf'] }],
      properties: ['openFile'],
    });
    return canceled ? null : filePaths[0];
  });

  ipcMain.handle('open-stored-file', async (event, filename) => {
    const fullPath = path.join(PDF_STORE_DIR, filename);
    const err = await shell.openPath(fullPath);
    return err ? { ok: false, error: err } : { ok: true };
  });

  ipcMain.handle('open-local-file', async (event, filePath) => {
    const err = await shell.openPath(filePath);
    return err ? { ok: false, error: err } : { ok: true };
  });

  ipcMain.handle('get-pdf-dir', () => ({
    current: PDF_STORE_DIR, default: DEFAULT_PDF_DIR, saved: readPcConfig().pdfDir || '',
    env: !!process.env.INVOICEBOOK_PDF_DIR, nasDir: readPcConfig().nasDir || '',
  }));

  // «Φάκελος InvoiceBook στον NAS»: ένας γονικός φάκελος, παράγονται <γονικός>\pdf_store και <γονικός>\backup.
  // Κενό = επιστροφή στη χειροκίνητη ρύθμιση (οι τρέχοντες προορισμοί/φάκελος PDF μένουν όπως είναι). create=true: δημιουργία των υποφακέλων που λείπουν.
  ipcMain.handle('set-nas-dir', async (event, dir, create) => {
    const value = String(dir || '').trim();
    if (process.env.INVOICEBOOK_PDF_DIR) {
      return { ok: false, error: 'Ο φάκελος PDF ορίζεται από τη μεταβλητή περιβάλλοντος INVOICEBOOK_PDF_DIR — δεν αλλάζει από εδώ.' };
    }
    const cfg = readPcConfig();
    try {
      if (!value) {
        if (!cfg.nasDir) return { ok: true };
        await callPython('clear_nas_dir');
        cfg.pdfDir = nasPdfDir(cfg);           // τα PDF συνεχίζουν να βρίσκονται στον ίδιο φάκελο
        delete cfg.nasDir;
        writePcConfig(cfg);
        relaunchApp();
        return { ok: true };
      }
      const r = await callPython('set_nas_dir', { dir: value, create: !!create });
      if (!r || !r.ok) return { ok: false, needCreate: (r && r.need_create) || [], error: '' };
      delete cfg.pdfDir;                         // ο φάκελος PDF παράγεται πια από τον γονικό
      cfg.nasDir = value;
      writePcConfig(cfg);
      relaunchApp();
      return { ok: true, backup: r.backup, pdf: r.pdf, created: r.created || [] };
    } catch (e) {
      return { ok: false, error: e.message };
    }
  });

  // Αποθηκεύει τον φάκελο PDF (κενό = προεπιλογή) και ξανανοίγει την εφαρμογή για να ισχύσει.
  ipcMain.handle('set-pdf-dir', async (event, dir) => {
    const value = String(dir || '').trim();
    if (readPcConfig().nasDir) {
      return { ok: false, error: 'Ο φάκελος PDF ορίζεται από τον «Φάκελο InvoiceBook στον NAS». Άλλαξέ τον ή καθάρισέ τον πρώτα από εκεί.' };
    }
    if (value && (!path.isAbsolute(value) || !fs.existsSync(value) || !fs.statSync(value).isDirectory())) {
      return { ok: false, error: `Ο φάκελος δεν βρέθηκε: ${value}` };
    }
    // Ο φάκελος PDF δεν πρέπει να είναι ίδιος με φάκελο backup ούτε ο ένας μέσα στον άλλο (fail-closed: αν ο έλεγχος αποτύχει, δεν αλλάζει)
    try {
      const chk = await callPython('check_pdf_dir', { dir: value });
      if (!chk || !chk.ok) return { ok: false, error: 'Ο φάκελος PDF δεν αποθηκεύτηκε: ' + ((chk && chk.errors) || []).join(' ') };
    } catch (e) {
      return { ok: false, error: 'Δεν ήταν δυνατός ο έλεγχος του φακέλου PDF — δεν αποθηκεύτηκε: ' + e.message };
    }
    const cfg = readPcConfig();
    if (value) cfg.pdfDir = value; else delete cfg.pdfDir;
    writePcConfig(cfg);
    relaunchApp();
    return { ok: true };
  });

  ipcMain.handle('get-app-mode', () => ({ version: app.getVersion(), update: updateState }));

  ipcMain.handle('check-update', () => { checkForUpdates(); return updateState; });

  ipcMain.handle('open-dir-dialog', async () => {
    const { canceled, filePaths } = await dialog.showOpenDialog(mainWindow, {
      properties: ['openDirectory', 'createDirectory'],
    });
    return canceled ? null : filePaths[0];
  });

  // Port από intake-tool/main.js — ανοίγει terminal με `rclone config` για να προσθέσει/
  // διαχειριστεί ο χρήστης cloud remotes (OAuth flow δεν μπορεί να τρέξει headless από εδώ).
  // rclone είναι ήδη εγκατεστημένο system-wide σε αυτό το μηχάνημα.
  ipcMain.handle('open-rclone-terminal', async () => {
    function trySpawn(cmd, args, opts = {}) {
      return new Promise((resolve) => {
        try {
          const child = spawn(cmd, args, { detached: true, stdio: 'ignore', ...opts });
          child.on('error', () => resolve(false));
          child.unref();
          setTimeout(() => resolve(true), 200);
        } catch { resolve(false); }
      });
    }
    if (os.platform() === 'win32') {
      const attempts = [
        ['wt.exe', ['powershell', '-NoExit', '-Command', 'rclone config']],
        ['powershell.exe', ['-NoExit', '-Command', 'rclone config']],
        ['cmd.exe', ['/K', 'rclone config']],
      ];
      for (const [cmd, args] of attempts) {
        if (await trySpawn(cmd, args, { shell: false })) return { ok: true };
      }
      return { ok: false, error: 'Δεν βρέθηκε terminal — εκτελέστε χειροκίνητα: rclone config' };
    }
    const attempts = [
      ['x-terminal-emulator', ['-e', 'rclone', 'config']],
      ['xterm', ['-e', 'rclone', 'config']],
    ];
    for (const [cmd, args] of attempts) {
      if (await trySpawn(cmd, args)) return { ok: true };
    }
    return { ok: false, error: 'Δεν βρέθηκε terminal — εκτελέστε χειροκίνητα: rclone config' };
  });

  ipcMain.on('window-minimize', () => mainWindow?.minimize());
  ipcMain.on('window-maximize', () => {
    mainWindow?.isMaximized() ? mainWindow.unmaximize() : mainWindow?.maximize();
  });
  ipcMain.on('window-close', () => mainWindow?.close());
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1280, height: 800,
    minWidth: 1024, minHeight: 700,
    frame: false,
    titleBarStyle: 'hidden',
    backgroundColor: '#0f2040',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
    show: false,
  });

  mainWindow.loadFile(path.join(__dirname, 'index.html'));
  mainWindow.once('ready-to-show', () => mainWindow.show());

  // Port από intake-tool/main.js — backup-on-close. preventDefault() ΠΑΝΤΑ πρώτο πράγμα,
  // synchronously: το 'close' event του Electron είναι synchronous — αν δεν καλέσεις
  // preventDefault() πριν επιστρέψει ο handler (πριν από οποιοδήποτε await), το Electron
  // προχωράει στο default close αμέσως, αγνοώντας τελείως το async backup logic που
  // ακολουθεί (ήδη διορθωμένο bug στο intake-tool, μην το ξαναγράψεις διαφορετικά).
  let _closeInProgress = false;
  let _closeStarted = false;
  mainWindow.on('close', (e) => {
    if (_closeInProgress) return;
    e.preventDefault();
    if (_closeStarted) return;   // δεύτερο πάτημα του Χ όσο τρέχει το κλείσιμο: αγνοείται (αλλιώς διπλό backup)
    _closeStarted = true;

    (async () => {
      // Σειρά κλεισίματος (TODO.md Φάση 3): ανέβασμα βάσης → backup (προαιρετικά ΜΟΝΟ στον NAS) → άφημα δικαιώματος → κλείσιμο.
      //  • αναγνώστης (δεν κρατά το δικαίωμα): κλείνει ΑΜΕΣΩΣ, χωρίς backup — δεν έχει αλλαγές να σώσει·
      //  • αποτυχία ανεβάσματος ή σύγκρουση: το δικαίωμα ΔΕΝ αφήνεται και η εφαρμογή το δείχνει πριν κλείσει.
      let prep = { role: 'single', upload: { ok: true } };
      mainWindow.webContents.send('backup-progress', 'wait');
      // Κλειδωμένος υπολογιστής (ανάγνωση μόνο): κλείνει ΑΜΕΣΩΣ, χωρίς backup — δεν έχει αλλαγές να σώσει.
      let locked = false;
      try { locked = !!(await callPython('lock_status')).locked; } catch {}
      if (!locked) {
        try { prep = await callPython('lease_close_prepare'); } catch (err) {
          console.error('[Lease] close_prepare απέτυχε:', err.message);
        }
      }

      if (!locked && prep.role !== 'viewer') {
        let hasPaths = false;
        let foldersOnly = false;
        try {
          const cfg = await callPython('get_backup_config');
          // enabled !== false -- απουσία του κλειδιού (παλιά config αρχεία, άλλα
          // μηχανήματα) σημαίνει ενεργό, ίδιο σκεπτικό με το backup.py's set_enabled.
          hasPaths = Array.isArray(cfg?.paths) && cfg.paths.some(p => p) && cfg?.enabled !== false;
          // close_backup_folders_only: το backup στο κλείσιμο γράφει ΜΟΝΟ σε φακέλους/NAS (το cloud το κάνει το Synology)
          foldersOnly = cfg?.close_backup_folders_only === true;
        } catch {}

        // Αν η προστασία απέρριψε τη βάση (κενή/αποκομμένη/κατεστραμμένη), ΔΕΝ μπαίνει ούτε στα backups: με την
        // εναλλαγή (max_keep) μερικά κλεισίματα θα εκτόπιζαν τα καλά αντίγραφα. Αποτυχία από δίκτυο/σύγκρουση
        // δεν παραλείπει το backup — εκεί η τοπική βάση είναι καλή και το αντίγραφο χρειάζεται.
        const guardBlocked = prep.upload?.guard === true;

        if (hasPaths && !guardBlocked) {
          mainWindow.webContents.send('backup-progress', 'start');
          try {
            const result = await callPython('run_backup', { folders_only: foldersOnly }, RUN_BACKUP_TIMEOUT_MS);
            mainWindow.webContents.send('backup-progress', 'done', result);
          } catch (err) {
            console.error('[Backup] Error on close:', err.message);
            mainWindow.webContents.send('backup-progress', 'error', { error: err.message });
          }
          await new Promise(r => setTimeout(r, 900));
        }

        // Άφημα του δικαιώματος (μετά το backup), ώστε να μπορεί να πάρει άλλος αμέσως. Το release ξαναελέγχει το ανέβασμα.
        mainWindow.webContents.send('backup-progress', 'wait');
        let releaseError = prep.upload && prep.upload.ok === false ? (prep.upload.error || 'Η βάση δεν ανέβηκε στον NAS.') : null;
        if (!releaseError) {
          try {
            const rel = await callPython('lease_release');
            if (rel && rel.release_error) releaseError = rel.release_error;
          } catch (err) {
            console.error('[Lease] release απέτυχε:', err.message);
          }
        }
        if (releaseError) {
          console.error('[Lease] το δικαίωμα ΔΕΝ αφέθηκε:', releaseError);
          mainWindow.webContents.send('backup-progress', 'error', {
            error: releaseError,
            message: guardBlocked
              ? 'Η προστασία απέρριψε τη βάση: δεν ανέβηκε στον NAS και δεν πάρθηκε backup — το δικαίωμα καταχώρησης παραμένει σε εσένα.'
              : 'Η βάση δεν ανέβηκε στον NAS — το δικαίωμα καταχώρησης παραμένει σε εσένα (θα ανέβει στο επόμενο άνοιγμα).',
          });
          await new Promise(r => setTimeout(r, 4000));
        }
      }

      _closeInProgress = true;
      mainWindow.close();
    })();
  });

  mainWindow.on('closed', () => { mainWindow = null; });
}

app.commandLine.appendSwitch('lang', 'el');

app.whenReady().then(() => {
  const dbError = missingDbError();
  if (dbError) {
    dialog.showErrorBox('Δεν βρέθηκε βάση', dbError);
    app.quit();
    return;
  }
  setupIPC();
  startBridge();
  createWindow();
  startPresenceHeartbeat();
  setupAutoUpdater();
});

app.on('window-all-closed', () => {
  if (presenceInterval) clearInterval(presenceInterval);
  if (pollInterval) clearInterval(pollInterval);
  if (pythonProcess) {
    pythonProcess.stdin.end();
    pythonProcess.kill('SIGTERM');
  }
  setTimeout(() => app.quit(), 300);
});

app.on('activate', () => {
  if (BrowserWindow.getAllWindows().length === 0) createWindow();
});
