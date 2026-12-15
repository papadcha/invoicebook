// ── ΔΙΚΑΙΩΜΑ ΚΑΤΑΧΩΡΗΣΗΣ (lease) + ΣΥΓΧΡΟΝΙΣΜΟΣ ΒΑΣΗΣ ───────────────────────────
// Προσαρμογή του js/lease.js του ExpVault+ (v3) στο InvoiceBook.
// Ένας μόνο υπολογιστής γράφει κάθε φορά. Το bridge (backend/bridge.py) απορρίπτει τις εγγραφές όταν
// δεν έχεις το δικαίωμα· εδώ δείχνουμε την κατάσταση και τα κουμπιά απόκτησης/ανάληψης/φόρτωσης.
// Το polling διαβάζει την τελευταία γνωστή κατάσταση (χωρίς I/O στον προορισμό) — η ανανέωση και ο
// συγχρονισμός της βάσης τρέχουν στη main διεργασία κάθε ~90″ (backend/lease.py, backend/dbsync.py).
import { escapeHtml } from './utils.js';

let _last = null;
let _seenDataVersion = null;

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

  // 'disabled' = δεν έχει οριστεί προορισμός (ένας υπολογιστής)· τότε δεν εμφανίζεται τίποτα.
  if (st && st.mode !== 'disabled') {
    if (ho && ho.status === 'waiting') {
      rows.push(_row(`⏳ <b>Αίτημα παράδοσης</b> στον ${escapeHtml(ho.holder || 'κάτοχο')} — αναμονή (${ho.elapsed}/${ho.timeout}″)…`));
    } else if (!st.can_write && !st.sync_block) {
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
  const st = await window.pyCall('lease_status');
  if (st) _render(st);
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
  _pollTimer = setInterval(async () => {
    try {
      const st = await window.pyCallStrict('lease_poll');
      _render(st);
      const h = st.handover;
      if (!h || h.status === 'waiting') return;
      clearInterval(_pollTimer); _pollTimer = null;
      if (st.can_write) {
        window.App.toast(h.status === 'forced'
          ? '⚠️ Ο κάτοχος δεν απάντησε σε ' + h.timeout + '″ — ανέλαβες το δικαίωμα (η προηγούμενη βάση κρατήθηκε χωριστά)'
          : '✅ Ο ' + (h.holder || 'κάτοχος') + ' παρέδωσε το δικαίωμα καταχώρησης', h.status === 'forced' ? 'warn' : 'ok');
      } else {
        window.App.toast('⚠️ Η παράδοση ολοκληρώθηκε αλλά η βάση χρειάζεται φόρτωση (δες το banner)', 'warn');
      }
    } catch (e) { clearInterval(_pollTimer); _pollTimer = null; window.App.toast('⚠️ ' + e.message, 'error'); }
  }, 2000);
}

export function leaseTakeover() {
  const who = _last?.holder || 'ο άλλος χρήστης';
  window.App.confirmDelete(
    `Θα ζητηθεί από τον ${who} να παραδώσει το δικαίωμα καταχώρησης: η εφαρμογή του θα ανεβάσει τη βάση και θα περάσει σε «μόνο προβολή». Αν δεν απαντήσει σε 20″ (π.χ. είναι κλειστός ή χωρίς δίκτυο), το δικαίωμα θα αναληφθεί αναγκαστικά και ό,τι δεν έχει ανέβει από τον υπολογιστή του δεν θα περιλαμβάνεται στη δική σου βάση. Να ζητηθεί παράδοση;`,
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
