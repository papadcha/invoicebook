// ── ΔΙΚΑΙΩΜΑ ΚΑΤΑΧΩΡΗΣΗΣ (lease) + ΣΥΓΧΡΟΝΙΣΜΟΣ ΒΑΣΗΣ ───────────────────────────
// Προσαρμογή του js/lease.js του ExpVault+ (v3) στο InvoiceBook.
// Ένας μόνο υπολογιστής γράφει κάθε φορά. Το bridge (backend/bridge.py) απορρίπτει τις εγγραφές όταν
// δεν έχεις το δικαίωμα· εδώ δείχνουμε την κατάσταση και τα κουμπιά απόκτησης/ανάληψης/φόρτωσης.
// Το polling διαβάζει την τελευταία γνωστή κατάσταση (χωρίς I/O στον προορισμό) — η ανανέωση και ο
// συγχρονισμός της βάσης τρέχουν στη main διεργασία κάθε ~90″ (backend/lease.py, backend/dbsync.py).
import { escapeHtml } from './utils.js';

let _last = null;
let _seenDataVersion = null;
let _seenRequest = null;
let _refused = false;
let _lock = null;          // κατάσταση κλειδώματος του υπολογιστή (lock_status)
let _update = null;
window.api.getAppMode().then(m => { _update = m.update; if (_last) _render(_last); });
window.api.onUpdateState(u => { _update = u; if (_last) _render(_last); });

function _fmtWhen(iso) {
  const d = new Date(iso);
  return isNaN(d) ? '' : d.toLocaleString('el-GR', { dateStyle: 'short', timeStyle: 'short' });
}

function _row(text, btn = '') {
  return `<div class="lease-row"><div style="flex:1;min-width:0;">${text}</div>${btn}</div>`;
}

// Μετά από αυτόματη/ρητή φόρτωση νεότερης βάσης: ξαναφορτώνονται τα lookups και η ανοιχτή σελίδα.
async function _reloadCurrentPage() {
  try {
    await window.reloadLookups?.();
    if (window.AppState?.currentPage) await window.navigateTo(window.AppState.currentPage);
  } catch (e) { console.error('[lease] reload:', e); }
}

function _render(st) {
  const el = document.getElementById('lease-banner');
  if (!el) return;
  _last = st;

  if (st && typeof st.data_version === 'number') {
    if (_seenDataVersion !== null && st.data_version > _seenDataVersion) _reloadCurrentPage();
    _seenDataVersion = st.data_version;
  }

  const rows = [];
  const sy = (st && st.sync) || {};
  const ho = st && st.handover;

  // Κάτοχος: αίτημα παράδοσης που περιμένει απάντηση.
  const rq = st && st.handover_request;
  if (rq) {
    rows.push(_row(
      `📨 <b>Ο ${escapeHtml(rq.from || 'άλλος χρήστης')} ζητά το δικαίωμα καταχώρησης.</b> Αν δεν απαντήσεις σε ${rq.remaining}″ θα παραδοθεί αυτόματα.`,
      `<button class="btn btn-sm btn-outline" onclick="leaseAnswer(true)">Παράδοση</button> ` +
      `<button class="btn btn-sm btn-outline" onclick="leaseAnswer(false)">Όχι τώρα</button>`));
    if (rq.id !== _seenRequest) {
      _seenRequest = rq.id;
      window.App.toast('📨 Ο ' + (rq.from || 'άλλος χρήστης') + ' ζητά το δικαίωμα καταχώρησης — δες το μήνυμα πάνω', 'warn');
    }
  }

  // Κάτοχος: υπενθύμιση μετά από «Όχι τώρα», αλλιώς κουμπί για να αφήσει το δικαίωμα.
  if (st && st.mode === 'mine' && st.can_write && !rq) {
    if (st.declined) {
      rows.push(_row(`✋ <b>Ο ${escapeHtml(st.declined.from || 'άλλος χρήστης')} περιμένει το δικαίωμα</b> (απάντησες «Όχι τώρα»).`,
        `<button class="btn btn-sm btn-outline" onclick="leaseHandNow()">Παράδοση τώρα</button>`));
    } else {
      rows.push(_row('✏️ Έχεις το δικαίωμα καταχώρησης.',
        `<button class="btn btn-sm btn-outline" onclick="leaseGiveUp()">Άφησε το δικαίωμα</button>`));
    }
  }
  // Αναλαμβάνων: μας παραδόθηκε αργότερα, μετά από «Όχι τώρα».
  if (_refused && ho && ho.status === 'done' && st.can_write) window.App.toast('✅ Ο ' + (ho.holder || 'κάτοχος') + ' σου παρέδωσε το δικαίωμα καταχώρησης', 'ok');
  _refused = !!ho && ho.status === 'refused';

  if (_update && _update.status === 'ready') {
    rows.push(_row(`⬆️ <b>Η έκδοση ${escapeHtml(_update.version)} κατέβηκε</b> — θα εγκατασταθεί όταν κλείσεις το πρόγραμμα.`));
  }
  const locked = !!(_lock && _lock.locked);
  if (locked) {
    rows.push(_row('🔒 <b>Κλειδωμένο — μόνο ανάγνωση.</b> Αναζήτηση και προβολή κανονικά· για καταχώρηση πάτα «Ξεκλείδωμα».',
      `<button class="btn btn-sm btn-outline" onclick="lockUnlock()">Ξεκλείδωμα</button>`));
  } else if (_lock && _lock.mode === 'unlocked') {
    rows.push(_row(`🔓 <b>Ξεκλείδωτο.</b> Κλειδώνει μόνο του όταν κλείσεις το πρόγραμμα ή μετά από ${_lock.lock_after_minutes}′ χωρίς ενέργεια.`,
      `<button class="btn btn-sm btn-outline" onclick="lockNow()">Κλείδωμα τώρα</button>`));
  }
  if (_lock && _lock.relock_in !== null && _lock.relock_in !== undefined) {
    rows.push(_row(_lock.relock_reason === 'admin'
      ? `⏳ <b>Ο διαχειριστής όρισε τον υπολογιστή ως κλειδωμένο</b> — κλειδώνει σε ${_lock.relock_in}″ (αν είναι ανοιχτή φόρμα, μόλις κλείσει).`
      : `⏳ <b>Κλειδώνει σε ${_lock.relock_in}″</b> λόγω αδράνειας· κάνε οποιαδήποτε ενέργεια για να μείνει ξεκλείδωτο.`));
  }
  if (_lock && _lock.error) rows.push(_row('⚠️ <b>Δεν κλείδωσε:</b> ' + escapeHtml(_lock.error)));

  // 'disabled' = δεν έχει οριστεί προορισμός (ένας υπολογιστής)· τότε δεν εμφανίζεται τίποτα.
  if (st && st.mode !== 'disabled') {
    if (locked) {
      // κλειδωμένος: καμία ενέργεια δικαιώματος (ούτε «Ανάληψη»)· μόνο η φόρτωση νεότερης βάσης παρακάτω
    } else if (ho && ho.status === 'waiting') {
      rows.push(_row(`⏳ <b>Αίτημα παράδοσης</b> στον ${escapeHtml(ho.holder || 'κάτοχο')} — αναμονή (${ho.elapsed}/${ho.timeout}″)…`));
    } else if (!st.can_write && !st.sync_block && !st.pull_block) {
      if (st.mode === 'other') {
        const gave = st.handover_in ? ' (το παρέδωσες εσύ — η βάση ανέβηκε στον NAS)' : '';
        const stale = st.holder_stale_seconds ? `<div style="font-size:12px;opacity:.85;margin-top:2px;">⚠️ Δεν έχει δώσει σημείο ζωής εδώ και ${Math.round(st.holder_stale_seconds / 60)} λεπτά — ίσως είναι κλειστός ή χωρίς δίκτυο. Με την «Ανάληψη» θα ζητηθεί παράδοση και, αν δεν απαντήσει, θα γίνει αναγκαστική ανάληψη.</div>` : '';
        rows.push(_row(`🔒 <b>Μόνο προβολή</b> — το δικαίωμα καταχώρησης το έχει ο ${escapeHtml(st.holder || 'άλλος χρήστης')}${gave}.${stale}`,
          `<button class="btn btn-sm btn-outline" onclick="leaseTakeover()">Ανάληψη</button>`));
      } else if (st.mode === 'checking') {
        rows.push(_row('⏳ <b>Έλεγχος δικαιώματος καταχώρησης…</b> (προσωρινά μόνο προβολή)'));
      } else if (st.mode === 'unknown') {
        let t = '🔒 <b>Μόνο προβολή</b> — κανένας προορισμός (NAS/cloud) δεν απαντά, δεν μπορώ να επαληθεύσω ότι δεν γράφει άλλος.';
        const errs = (st.destinations || []).map(d => d.error).filter(Boolean);
        if (errs.length) t += `<div style="font-size:12px;opacity:.85;margin-top:2px;">${errs.map(escapeHtml).join(' · ')}</div>`;
        rows.push(_row(t, `<button class="btn btn-sm btn-outline" onclick="leaseAcquire()">Επανέλεγχος</button>`));
      } else {
        rows.push(_row('🔒 <b>Μόνο προβολή</b> — δεν έχεις ακόμα το δικαίωμα καταχώρησης (κανείς άλλος δεν γράφει αυτή τη στιγμή).',
          `<button class="btn btn-sm btn-outline" onclick="leaseAcquire()">Απόκτηση δικαιώματος</button>`));
      }
    }

    // Νεότερη βάση στον NAS ενώ υπάρχουν τοπικές αλλαγές που δεν έχουν ανέβει.
    if (sy.status === 'conflict') {
      const by = sy.remote_by ? ` από ${escapeHtml(sy.remote_by)}` : '';
      const when = sy.remote_uploaded ? ` (${escapeHtml(_fmtWhen(sy.remote_uploaded))})` : '';
      rows.push(_row(
        `🔄 <b>Βρέθηκε νεότερη βάση στον NAS</b>${by}${when}. Η τοπική βάση έχει αλλαγές που δεν έχουν ανέβει· ` +
        `με τη φόρτωση η τοπική αποθηκεύεται χωριστά (<code>invoicebook_presync_…db</code>) και <b>δεν συγχωνεύεται</b>.`,
        `<button class="btn btn-sm btn-outline" onclick="syncLoad()">Φόρτωση νεότερης</button>`));
    } else if (st.pull_block) {
      // Έχουμε το δικαίωμα αλλά η νεότερη βάση του NAS δεν φορτώθηκε — δεν επιτρέπεται εγγραφή στην παλιά.
      rows.push(_row(
        `🔄 <b>Δεν φορτώθηκε η νεότερη βάση του NAS — μόνο προβολή μέχρι να φορτωθεί.</b> Δεν έχεις τοπικές αλλαγές που θα χαθούν.` +
        `<div style="font-size:12px;opacity:.85;margin-top:2px;">${escapeHtml(sy.pull_error || '')}</div>`,
        `<button class="btn btn-sm btn-outline" onclick="syncLoad()">Φόρτωση νεότερης</button>`));
    } else if (st.can_write && sy.guard_error) {
      rows.push(_row(
        `🛡️ <b>Η βάση δεν ανέβηκε στον NAS (προστασία)</b> — ${escapeHtml(sy.guard_error)}`,
        `<button class="btn btn-sm btn-outline" onclick="syncPushForce()">Ανέβασμα παρ' όλα αυτά</button>`));
    } else if (st.can_write && sy.pending && (sy.status === 'unreachable' || sy.status === 'error')) {
      rows.push(_row('⚠️ <b>Υπάρχουν αλλαγές που δεν έχουν ανεβεί στον NAS</b> — θα ανέβουν αυτόματα όταν επανέλθει.'));
    }
  }

  if (!rows.length) { el.style.display = 'none'; return; }
  el.innerHTML = rows.join('');
  el.style.display = 'flex';
}

export async function refreshLeaseBanner() {
  const lk = await window.pyCall('lock_status');
  if (lk) _lock = lk;
  // Αυτόματο κλείδωμα (αδράνεια ή εντολή διαχειριστή): όχι όσο είναι ανοιχτό παράθυρο φόρμας με δεδομένα.
  if (_lock && _lock.relock_in === 0 && !document.querySelector('.modal-overlay.open')) {
    const r = await window.pyCall('lock_relock');
    if (r) _lock = r;
  }
  const st = await window.pyCall('lease_status');
  if (st) _render(st);
}

export function lockUnlock() {
  window.App.confirmDelete(
    'Θα ξεκλειδώσεις τον υπολογιστή για καταχώρηση. Ξανακλειδώνει μόνος του όταν κλείσεις το πρόγραμμα ή μετά από ώρα χωρίς ενέργεια. Να ξεκλειδώσει;',
    async () => {
      try {
        _lock = await window.pyCallStrict('lock_unlock');
        await refreshLeaseBanner();
        if (_last && !_last.can_write && _last.mode === 'other') window.App.toast('Ξεκλείδωσε — το δικαίωμα καταχώρησης το έχει άλλος υπολογιστής (δες το μήνυμα πάνω)', 'warn');
        else window.App.toast('🔓 Ξεκλείδωτο', 'ok');
      } catch (e) { window.App.toast('⚠️ ' + e.message, 'error'); }
    });
}

// Έλεγχος πριν ανοίξει φόρμα καταχώρησης: αν ο υπολογιστής είναι κλειδωμένος,
// ρωτάει αμέσως για ξεκλείδωμα αντί να αποτύχει στην αποθήκευση. true = σταμάτα.
export function lockedGuard() {
  if (_lock && _lock.locked) { lockUnlock(); return true; }
  return false;
}

export async function lockNow() {
  try {
    _lock = await window.pyCallStrict('lock_relock');
    await refreshLeaseBanner();
    if (_lock.error) window.App.toast('⚠️ Δεν κλείδωσε: ' + _lock.error, 'error');
    else window.App.toast('🔒 Κλειδώθηκε', 'ok');
  } catch (e) { window.App.toast('⚠️ ' + e.message, 'error'); }
}

export async function leaseAcquire() {
  try {
    const st = await window.pyCallStrict('lease_acquire');
    _render(st);
    if (!st.can_write) window.App.toast('⚠️ Δεν ήταν δυνατή η απόκτηση του δικαιώματος καταχώρησης', 'warn');
    else window.App.toast('✅ Έχεις το δικαίωμα καταχώρησης', 'ok');
  } catch (e) { window.App.toast('⚠️ ' + e.message, 'error'); }
}

let _pollTimer = null;

// Μετά το αίτημα παράδοσης: poll ανά 2″ μέχρι να ολοκληρωθεί (done) ή να λήξει το timeout (forced).
function _waitHandover() {
  if (_pollTimer) clearInterval(_pollTimer);
  let busy = false;                       // αργός NAS/cloud: μην τρέχουν δύο polls μαζί (αλλιώς πολλαπλά μηνύματα)
  _pollTimer = setInterval(async () => {
    if (busy) return;
    busy = true;
    try {
      const st = await window.pyCallStrict('lease_poll');
      _render(st);
      const h = st.handover;
      if (!h || h.status === 'waiting') return;
      clearInterval(_pollTimer); _pollTimer = null;
      if (h.status === 'refused') {
        window.App.toast('✋ Ο ' + (h.holder || 'κάτοχος') + ' απάντησε «Όχι τώρα» — το δικαίωμα μένει σε αυτόν', 'warn');
      } else if (st.can_write) {
        window.App.toast(h.status === 'forced'
          ? '⚠️ Ο κάτοχος δεν απάντησε σε ' + h.timeout + '″ — ανέλαβες το δικαίωμα (η προηγούμενη βάση κρατήθηκε χωριστά)'
          : '✅ Ο ' + (h.holder || 'κάτοχος') + ' παρέδωσε το δικαίωμα καταχώρησης', h.status === 'forced' ? 'warn' : 'ok');
      } else {
        window.App.toast('⚠️ Η παράδοση ολοκληρώθηκε αλλά η βάση χρειάζεται φόρτωση (δες το banner)', 'warn');
      }
    } catch (e) { clearInterval(_pollTimer); _pollTimer = null; window.App.toast('⚠️ ' + e.message, 'error'); }
    finally { busy = false; }
  }, 2000);
}

export function leaseTakeover() {
  const who = _last?.holder || 'ο άλλος χρήστης';
  window.App.confirmDelete(
    `Θα ζητηθεί από τον ${who} να παραδώσει το δικαίωμα καταχώρησης: η εφαρμογή του θα ανεβάσει τη βάση και θα περάσει σε «μόνο προβολή». Ο ίδιος μπορεί να απαντήσει «Όχι τώρα». Αν δεν απαντήσει καθόλου, η παράδοση γίνεται αυτόματα· αν σε 75″ δεν υπάρξει καμία ανταπόκριση (π.χ. είναι κλειστός ή χωρίς δίκτυο), το δικαίωμα θα αναληφθεί αναγκαστικά και ό,τι δεν έχει ανέβει από τον υπολογιστή του δεν θα περιλαμβάνεται στη δική σου βάση. Να ζητηθεί παράδοση;`,
    async () => {
      try {
        const st = await window.pyCallStrict('lease_request_takeover');
        _render(st);
        if (st.handover && st.handover.status === 'waiting') _waitHandover();
        else window.App.toast(st.can_write ? '✅ Έχεις το δικαίωμα καταχώρησης' : '⚠️ Η ανάληψη δεν ολοκληρώθηκε', st.can_write ? 'ok' : 'warn');
      } catch (e) { window.App.toast('⚠️ ' + e.message, 'error'); }
    });
}

export function syncLoad() {
  window.App.confirmDelete(
    'Θα φορτωθεί η νεότερη βάση από τον NAS. Η τοπική βάση, με τις αλλαγές που δεν έχουν ανέβει, θα αποθηκευτεί χωριστά στο φάκελο δεδομένων (invoicebook_presync_…db) και δεν θα συγχωνευθεί. Να γίνει φόρτωση;',
    async () => {
      try {
        const st = await window.pyCallStrict('sync_load');
        _render(st);
        const r = st.load_result || {};
        if (r.ok) {
          window.App.toast('✅ Φορτώθηκε η νεότερη βάση' + (r.saved_local ? ' — η τοπική αποθηκεύτηκε χωριστά' : ''), 'ok');
          _reloadCurrentPage();
        } else if (r.guard) {
          // Η προστασία (dbsync._guard) κράτησε τη φόρτωση — ρητή επιβεβαίωση για να προχωρήσει.
          window.App.confirmDelete(
            `${r.error} — Να φορτωθεί παρ' όλα αυτά; (η τοπική βάση αποθηκεύεται χωριστά)`,
            async () => {
              try {
                const st2 = await window.pyCallStrict('sync_load', { force: true });
                _render(st2);
                const r2 = st2.load_result || {};
                window.App.toast(r2.ok ? '✅ Φορτώθηκε η νεότερη βάση' : '⚠️ Η φόρτωση απέτυχε: ' + (r2.error || ''), r2.ok ? 'ok' : 'error');
                if (r2.ok) _reloadCurrentPage();
              } catch (e) { window.App.toast('⚠️ ' + e.message, 'error'); }
            });
        } else {
          window.App.toast('⚠️ Η φόρτωση απέτυχε: ' + (r.error || ''), 'error');
        }
      } catch (e) { window.App.toast('⚠️ ' + e.message, 'error'); }
    });
}

export function syncPushForce() {
  window.App.confirmDelete(
    `Η προστασία κράτησε το ανέβασμα της βάσης (φαίνεται κενή ή πολύ μικρότερη από αυτή στον NAS). Αν ο καθαρισμός ήταν σκόπιμος, το ανέβασμα θα αντικαταστήσει τη βάση του NAS. Να ανέβει παρ' όλα αυτά;`,
    async () => {
      try {
        const st = await window.pyCallStrict('sync_push_force');
        _render(st);
        const r = st.push_result || {};
        window.App.toast(r.ok ? '✅ Η βάση ανέβηκε στον NAS' : '⚠️ Το ανέβασμα απέτυχε: ' + (r.error || ''), r.ok ? 'ok' : 'error');
      } catch (e) { window.App.toast('⚠️ ' + e.message, 'error'); }
    });
}

export async function leaseAnswer(accept) {
  try {
    const st = await window.pyCallStrict('lease_handover_answer', { accept });
    _render(st);
    if (accept && !st.can_write) window.App.toast('✅ Παρέδωσες το δικαίωμα καταχώρησης', 'ok');
    else if (accept) window.App.toast('⚠️ Η παράδοση δεν έγινε: ' + (st.error || ''), 'warn');
  } catch (e) { window.App.toast('⚠️ ' + e.message, 'error'); }
}

async function _leaveLease(cmd, done) {
  try {
    const st = await window.pyCallStrict(cmd);
    _render(st);
    if (st.release_error) window.App.toast('⚠️ ' + st.release_error, 'error');
    else window.App.toast(done, 'ok');
  } catch (e) { window.App.toast('⚠️ ' + e.message, 'error'); }
}

export function leaseHandNow() {
  return _leaveLease('lease_hand_now', '✅ Παρέδωσες το δικαίωμα καταχώρησης');
}

export function leaseGiveUp() {
  window.App.confirmDelete(
    'Θα ανέβει η βάση στον NAS και θα αφήσεις το δικαίωμα καταχώρησης. Θα περάσεις σε «μόνο προβολή» χωρίς να κλείσει το πρόγραμμα. Να αφεθεί;',
    () => _leaveLease('lease_give_up', '✅ Άφησες το δικαίωμα καταχώρησης'));
}
