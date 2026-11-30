/* Daily ledger: spending that isn't on a credit card (cash, QR, transfer, e-wallet, debit).
   Entries live on the device first (IndexedDB 'ledger', keyed by a client-generated id)
   and sync to the server row by row, so adding offline is safe and never duplicates.
   Loaded before app.js; uses its helpers (h, t, money, State, rerender...) at call time. */
'use strict';

const LEDGER_METHODS = ['cash', 'qr', 'transfer', 'ewallet', 'debit', 'other'];
const METHOD_ICON = { cash: '💵', qr: '📱', transfer: '🏦', ewallet: '👛', debit: '💳', other: '•' };
// Same defaults as the server's first migration, so the app works before the first sync.
const DEFAULT_CATEGORIES = [
  ['food', 'อาหาร', 'Food', '🍜'], ['groceries', 'ของใช้/ซูเปอร์', 'Groceries', '🛒'],
  ['transport', 'เดินทาง', 'Transport', '🚗'], ['utilities', 'ค่าน้ำไฟ/บิล', 'Bills & utilities', '💡'],
  ['rent', 'ค่าเช่า/บ้าน', 'Rent & home', '🏠'], ['kids', 'ลูก', 'Kids', '🧸'],
  ['health', 'สุขภาพ', 'Health', '💊'], ['shopping', 'ช้อปปิ้ง', 'Shopping', '🛍️'],
  ['entertainment', 'บันเทิง', 'Entertainment', '🎬'], ['other', 'อื่นๆ', 'Other', '📦'],
].map(([id, nameTh, nameEn, icon], i) => ({ id, nameTh, nameEn, icon, sort: (i + 1) * 10, hidden: false }));

const Ledger = { categories: DEFAULT_CATEGORIES, members: [], syncing: false, lastError: null };

// ---------- helpers ----------
const pad2 = (n) => String(n).padStart(2, '0');
const isoDay = (d) => `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
const todayISO = () => isoDay(new Date());
const nowHM = () => { const d = new Date(); return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`; };
const shiftDay = (day, n) => { const d = new Date(day + 'T12:00:00'); d.setDate(d.getDate() + n); return isoDay(d); };
const dayLabel = (day) => new Date(day + 'T12:00:00').toLocaleDateString(LANG === 'th' ? 'th-TH' : 'en-US',
  { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
const newId = () => (crypto.randomUUID ? crypto.randomUUID() :
  'e' + Date.now().toString(36) + Math.random().toString(36).slice(2, 12));
const catById = (id) => Ledger.categories.find(c => c.id === id) || Ledger.categories.find(c => c.id === 'other') || DEFAULT_CATEGORIES[9];
const catName = (c) => (LANG === 'th' ? c.nameTh : c.nameEn) || c.nameTh;
const memberName = (id) => (Ledger.members.find(m => m.id === id) || {}).displayName || '';
const visibleCats = () => Ledger.categories.filter(c => !c.hidden).sort((a, b) => a.sort - b.sort);

// Who is using the app: the live session, or (offline) the last signed-in user on this device.
function me() {
  if (Session.user) return Session.user;
  try { return JSON.parse(localStorage.getItem('lastUser') || 'null'); } catch (_) { return null; }
}
function rememberUser() {
  if (Session.user) try { localStorage.setItem('lastUser', JSON.stringify(Session.user)); } catch (_) {}
}
const canAddLedger = () => { const u = me(); return !!u && u.role !== 'viewer'; };
const canEditEntry = (e) => { const u = me(); return !!u && u.role !== 'viewer' && (u.role === 'owner' || e.createdBy === u.id); };

// Non-card spending that counts toward totals (card-bill payments are excluded: that money
// is already counted in the card's statement).
const countsAsSpending = (e) => !e.deleted && !e.isCardPayment;
function dailySpendForMonth(month) {
  return (State.ledger || []).filter(e => countsAsSpending(e) && e.day.startsWith(month)).reduce((a, e) => a + e.amount, 0);
}

// ---------- sync ----------
async function loadLedgerMeta() {
  const c = await DB.meta.get('ledgerCategories'); if (c && c.value && c.value.length) Ledger.categories = c.value;
  const m = await DB.meta.get('householdMembers'); if (m && m.value) Ledger.members = m.value;
  const u = me(); if (u && !Ledger.members.some(x => x.id === u.id)) Ledger.members = [...Ledger.members, { id: u.id, displayName: u.displayName }];
}

let _ledgerSyncTimer = null;
function scheduleLedgerSync(ms = 800) { clearTimeout(_ledgerSyncTimer); _ledgerSyncTimer = setTimeout(ledgerSync, ms); }

async function ledgerSync() {
  if (!Session.user || Ledger.syncing) return;
  Ledger.syncing = true;
  let changed = false;
  try {
    // 1. push local changes
    const local = await DB.ledger.all();
    const dirty = local.filter(e => e._dirty);
    const ups = dirty.filter(e => !e.deleted).map(({ _dirty, _syncError, ...e }) => e);
    const dels = dirty.filter(e => e.deleted).map(e => e.id);
    if (ups.length) {
      const r = await api('api/ledger/upsert', { method: 'POST', body: { entries: ups } });
      if (r.ok) {
        for (const id of r.data.saved) { const e = await DB.ledger.get(id); if (e) { e._dirty = false; delete e._syncError; await DB.ledger.save(e); } }
        for (const er of r.data.errors) { const e = er.id && await DB.ledger.get(er.id); if (e) { e._dirty = false; e._syncError = er.error; await DB.ledger.save(e); } }
        changed = true;
      }
    }
    if (dels.length) {
      const r = await api('api/ledger/delete', { method: 'POST', body: { ids: dels } });
      if (r.ok) {
        for (const id of r.data.deleted) await DB.ledger.remove(id);
        for (const er of r.data.errors) { const e = await DB.ledger.get(er.id); if (e) { e.deleted = false; e._dirty = false; e._syncError = er.error; await DB.ledger.save(e); } }
        changed = true;
      }
    }
    // 2. pull everything changed on the server since last time (2 s overlap; applying is idempotent)
    const sinceRec = await DB.meta.get('ledgerSince');
    const since = Math.max(0, ((sinceRec && sinceRec.value) || 0) - 2000);
    const r = await api('api/ledger/changes?since=' + since);
    if (r.ok) {
      for (const s of r.data.entries) {
        const l = await DB.ledger.get(s.id);
        if (l && l._dirty) continue; // a newer local edit is still waiting to be pushed
        if (s.deleted) { if (l) { await DB.ledger.remove(s.id); changed = true; } continue; }
        if (!l || l.updatedAt !== s.updatedAt) { await DB.ledger.save({ ...s, _dirty: false }); changed = true; }
      }
      await DB.meta.set('ledgerSince', r.data.now);
    }
    // 3. categories and household names (for pickers)
    const [cr, mr] = await Promise.all([api('api/categories'), api('api/household')]);
    if (cr.ok) { Ledger.categories = cr.data.categories; await DB.meta.set('ledgerCategories', cr.data.categories); }
    if (mr.ok) { Ledger.members = mr.data.members; await DB.meta.set('householdMembers', mr.data.members); }
    Ledger.lastError = null;
  } catch (e) {
    Ledger.lastError = e.message || String(e); // offline — keep local changes, retry later
  } finally {
    Ledger.syncing = false;
  }
  if (changed && ['daily', 'home'].includes(State.screen)) await rerender();
}

window.addEventListener('online', () => scheduleLedgerSync(300));

async function saveLedgerEntry(e) {
  e._dirty = true;
  await DB.ledger.save(e);
  scheduleLedgerSync();
}

// ---------- Daily screen ----------
function ledgerScreen() {
  if (!State.dailyDay) State.dailyDay = todayISO();
  if (!State.dailyView) State.dailyView = 'day';
  const wrap = h('div', { class: 'screen' });
  wrap.append(h('div', { class: 'seg' }, [
    segBtn('📅 ' + t('daily.day'), State.dailyView === 'day', () => { State.dailyView = 'day'; rerender(); }),
    segBtn('🗓 ' + t('daily.month'), State.dailyView === 'month', () => { State.dailyView = 'month'; State.month = State.dailyDay.slice(0, 7); rerender(); }),
    segBtn('🔍 ' + t('daily.search'), State.dailyView === 'search', () => { State.dailyView = 'search'; rerender(); }),
  ]));
  const pending = (State.ledgerAll || []).filter(e => e._dirty).length;
  if (pending) wrap.append(h('div', { class: 'muted small center' }, '⏳ ' + pending + ' ' + t('daily.pending')));
  if (State.dailyView === 'month') wrap.append(...monthView());
  else if (State.dailyView === 'search') wrap.append(...searchView());
  else wrap.append(...dayView());
  return wrap;
}

function dayView() {
  const day = State.dailyDay;
  const entries = (State.ledger || []).filter(e => e.day === day).sort((a, b) => (b.time || '').localeCompare(a.time || ''));
  const total = entries.filter(countsAsSpending).reduce((a, e) => a + e.amount, 0);
  const els = [];
  els.push(h('div', { class: 'monthpicker' }, [
    h('button', { class: 'mp-btn', onclick: () => { State.dailyDay = shiftDay(day, -1); rerender(); } }, '‹'),
    h('button', { class: 'mp-label', onclick: () => {
      const inp = h('input', { type: 'date', value: day, class: 'hidden-month' });
      inp.addEventListener('change', () => { if (inp.value) { State.dailyDay = inp.value; rerender(); } });
      document.body.append(inp); inp.showPicker ? inp.showPicker() : inp.click(); setTimeout(() => inp.remove(), 60000);
    } }, (day === todayISO() ? t('daily.today') + ' · ' : '') + dayLabel(day)),
    h('button', { class: 'mp-btn', onclick: () => { State.dailyDay = shiftDay(day, 1); rerender(); } }, '›'),
  ]));
  els.push(h('div', { class: 'stat-grid' }, [
    statCard(t('daily.dayTotal'), money(total), 'spend', null, true),
  ]));
  if (canAddLedger()) els.push(quickAdd(day));
  else if (me()) els.push(h('div', { class: 'muted small' }, t('daily.viewerNote')));
  els.push(sectionTitle(t('daily.entries')));
  if (!entries.length) els.push(emptyNote(t('daily.none')));
  entries.forEach(e => els.push(entryRow(e)));
  return els;
}

function quickAdd(day) {
  const amount = h('input', { class: 'input qa-amount', type: 'text', inputmode: 'decimal', placeholder: '฿ ' + t('daily.amount'), autocomplete: 'off' });
  const chips = h('div', { class: 'qa-chips' }, visibleCats().map(c =>
    h('button', { class: 'qa-chip', onclick: async () => {
      const v = parseFloat(String(amount.value).replace(/,/g, ''));
      if (!(v > 0)) { amount.focus(); amount.classList.add('shake'); setTimeout(() => amount.classList.remove('shake'), 400); return toast(t('daily.enterAmount')); }
      const u = me();
      let method = 'cash'; try { method = localStorage.getItem('lastMethod') || 'cash'; } catch (_) {}
      await saveLedgerEntry({
        id: newId(), amount: Math.round(v * 100) / 100, day, time: day === todayISO() ? nowHM() : '',
        merchant: '', categoryId: c.id, method, spenderId: u.id, shared: true, note: '',
        isCardPayment: false, source: 'manual', createdBy: u.id, createdAt: Date.now(), updatedAt: 0, deleted: false,
      });
      toast('✓ ' + money(v) + ' · ' + c.icon + ' ' + catName(c));
      await rerender();
    } }, [h('span', { class: 'qa-ic' }, c.icon), catName(c)])));
  return h('div', { class: 'qa' }, [
    h('div', { class: 'inline-field' }, [amount,
      h('button', { class: 'btn', title: t('daily.addDetailed'), onclick: () => editEntryModal(null, day, amount.value) }, '＋ ' + t('daily.details'))]),
    h('div', { class: 'muted small' }, t('daily.quickHint')),
    chips,
  ]);
}

function entryRow(e, showDay) {
  const c = catById(e.categoryId);
  const sub = [
    showDay ? dayLabel(e.day) : null, e.time || null,
    METHOD_ICON[e.method] + ' ' + t('method.' + e.method),
    Session.household > 1 || Ledger.members.length > 1 ? '👤 ' + memberName(e.spenderId) : null,
    e.shared ? null : t('daily.personal'),
  ].filter(Boolean).join(' · ');
  return h('div', { class: 'row ledger-row' + (e.isCardPayment ? ' muted-row' : ''), onclick: () => editEntryModal(e) }, [
    h('span', { class: 'cdot big ledger-ic' }, c.icon),
    h('div', { class: 'row-main' }, [
      h('div', { class: 'row-title' }, e.merchant || catName(c)),
      h('div', { class: 'row-sub' }, sub),
      e.isCardPayment ? h('div', { class: 'row-sub' }, '💳 ' + t('daily.cardPaymentTag')) : null,
      e.note ? h('div', { class: 'row-sub' }, e.note) : null,
      e._dirty ? h('div', { class: 'row-sub' }, '⏳ ' + t('daily.notSynced')) : null,
      e._syncError ? h('div', { class: 'row-sub warn-text' }, '⚠ ' + e._syncError) : null,
    ]),
    h('div', { class: 'row-amt' }, money(e.amount)),
  ]);
}

function monthView() {
  const month = State.month;
  const entries = (State.ledger || []).filter(e => e.day.startsWith(month));
  const byDay = {};
  entries.filter(countsAsSpending).forEach(e => { byDay[e.day] = (byDay[e.day] || 0) + e.amount; });
  const total = Object.values(byDay).reduce((a, v) => a + v, 0);
  const max = Math.max(1, ...Object.values(byDay));
  const [y, m] = month.split('-').map(Number);
  const first = new Date(y, m - 1, 1);
  const daysIn = new Date(y, m, 0).getDate();
  const cells = [];
  const wd = [...Array(7)].map((_, i) => new Date(2024, 0, 7 + i).toLocaleDateString(LANG === 'th' ? 'th-TH' : 'en-US', { weekday: 'narrow' }));
  wd.forEach(w => cells.push(h('div', { class: 'cal-wd' }, w)));
  for (let i = 0; i < first.getDay(); i++) cells.push(h('div', { class: 'cal-cell empty' }));
  for (let d = 1; d <= daysIn; d++) {
    const day = `${month}-${pad2(d)}`;
    const v = byDay[day] || 0;
    const a = v ? 0.15 + 0.75 * (v / max) : 0;
    cells.push(h('button', { class: 'cal-cell' + (day === todayISO() ? ' today' : ''), style: v ? `background:rgba(239,68,68,${a.toFixed(2)})` : '',
      onclick: () => { State.dailyDay = day; State.dailyView = 'day'; rerender(); } }, [
      h('span', { class: 'cal-d' }, String(d)),
      v ? h('span', { class: 'cal-v' }, v >= 1000 ? (v / 1000).toFixed(v >= 10000 ? 0 : 1) + 'k' : String(Math.round(v))) : null,
    ]));
  }
  // category breakdown
  const byCat = {};
  entries.filter(countsAsSpending).forEach(e => { byCat[e.categoryId] = (byCat[e.categoryId] || 0) + e.amount; });
  const cats = Object.entries(byCat).sort((a, b) => b[1] - a[1]);
  return [
    monthPicker(),
    h('div', { class: 'stat-grid' }, [
      statCard(t('daily.monthTotal'), money(total), 'spend'),
      statCard(t('daily.cardTotal'), money(cardSpendForMonth(month)), 'due'),
      statCard(t('home.allSpending'), money(total + cardSpendForMonth(month)), 'spend', null, true),
    ]),
    h('div', { class: 'cal' }, cells),
    sectionTitle(t('daily.topCats')),
    ...(cats.length ? cats.map(([id, v]) => {
      const c = catById(id);
      return h('div', { class: 'cat-row' }, [
        h('div', { class: 'cat-row-top' }, [h('span', {}, c.icon + ' ' + catName(c)),
          h('strong', {}, money(v) + ' · ' + Math.round(v / total * 100) + '%')]),
        h('div', { class: 'cat-bar' }, h('div', { class: 'cat-bar-fill', style: `width:${Math.max(2, Math.round(v / total * 100))}%` })),
      ]);
    }) : [emptyNote(t('daily.none'))]),
  ];
}

// Card spending for a month as the Home screen counts it (statements minus reimbursed).
function cardSpendForMonth(month) {
  const s = State.spending.filter(x => x.month === month).reduce((a, x) => a + (x.amount || 0), 0);
  return s - (typeof reimbursedFor === 'function' ? reimbursedFor(month) : 0);
}

function searchView() {
  const f = State.dailyFilter || (State.dailyFilter = { q: '', person: '', cat: '', method: '' });
  const results = (State.ledger || []).filter(e => e.day.startsWith(State.month))
    .filter(e => !f.q || ((e.merchant || '') + ' ' + (e.note || '') + ' ' + catName(catById(e.categoryId))).toLowerCase().includes(f.q.toLowerCase()))
    .filter(e => !f.person || String(e.spenderId) === f.person)
    .filter(e => !f.cat || e.categoryId === f.cat)
    .filter(e => !f.method || e.method === f.method)
    .sort((a, b) => (b.day + (b.time || '')).localeCompare(a.day + (a.time || '')));
  const total = results.filter(countsAsSpending).reduce((a, e) => a + e.amount, 0);
  const sel = (key, opts) => h('select', { class: 'input', onchange: (ev) => { f[key] = ev.target.value; rerender(); } },
    [h('option', { value: '' }, t('daily.all')), ...opts.map(([v, label]) => h('option', { value: v, selected: f[key] === v ? true : null }, label))]);
  const q = h('input', { class: 'input', type: 'search', placeholder: t('daily.searchPlaceholder'), value: f.q });
  q.addEventListener('change', () => { f.q = q.value; rerender(); });
  return [
    monthPicker(),
    q,
    h('div', { class: 'filter-grid' }, [
      sel('person', Ledger.members.map(m => [String(m.id), m.displayName])),
      sel('cat', Ledger.categories.map(c => [c.id, c.icon + ' ' + catName(c)])),
      sel('method', LEDGER_METHODS.map(x => [x, METHOD_ICON[x] + ' ' + t('method.' + x)])),
    ]),
    h('div', { class: 'tx-month' }, [h('span', {}, results.length + ' ' + t('daily.results')), h('strong', {}, money(total))]),
    ...(results.length ? results.map(e => entryRow(e, true)) : [emptyNote(t('daily.none'))]),
  ];
}

// ---------- add / edit ----------
function editEntryModal(e, day, presetAmount) {
  const u = me();
  const isNew = !e;
  const editable = isNew ? canAddLedger() : canEditEntry(e);
  e = e ? { ...e } : {
    id: newId(), amount: parseFloat(String(presetAmount || '').replace(/,/g, '')) || '', day: day || todayISO(),
    time: (day || todayISO()) === todayISO() ? nowHM() : '', merchant: '', categoryId: visibleCats()[0]?.id || 'other',
    method: (() => { try { return localStorage.getItem('lastMethod') || 'cash'; } catch (_) { return 'cash'; } })(),
    spenderId: u && u.id, shared: true, note: '', isCardPayment: false, source: 'manual',
    createdBy: u && u.id, createdAt: Date.now(), updatedAt: 0, deleted: false,
  };
  const dis = editable ? null : true;
  const amount = h('input', { class: 'input', type: 'text', inputmode: 'decimal', value: e.amount, disabled: dis });
  const date = h('input', { class: 'input', type: 'date', value: e.day, disabled: dis });
  const time = h('input', { class: 'input', type: 'time', value: e.time || '', disabled: dis });
  const merchant = h('input', { class: 'input', type: 'text', value: e.merchant || '', maxlength: 120, placeholder: t('daily.merchantPh'), disabled: dis });
  const cat = h('select', { class: 'input', disabled: dis }, Ledger.categories.filter(c => !c.hidden || c.id === e.categoryId)
    .map(c => h('option', { value: c.id, selected: c.id === e.categoryId ? true : null }, c.icon + ' ' + catName(c))));
  const method = h('select', { class: 'input', disabled: dis }, LEDGER_METHODS.map(x => h('option', { value: x, selected: x === e.method ? true : null }, METHOD_ICON[x] + ' ' + t('method.' + x))));
  const spender = h('select', { class: 'input', disabled: dis }, Ledger.members.filter(m => !m.disabled || m.id === e.spenderId)
    .map(m => h('option', { value: m.id, selected: m.id === e.spenderId ? true : null }, m.displayName)));
  const shared = h('input', { type: 'checkbox', checked: e.shared ? true : null, disabled: dis });
  const cardPay = h('input', { type: 'checkbox', checked: e.isCardPayment ? true : null, disabled: dis });
  const note = h('textarea', { class: 'input', rows: 2, maxlength: 500, disabled: dis }, e.note || '');
  const err = h('div', { class: 'auth-error' });
  const body = [
    h('div', { class: 'form-grid' }, [field(t('daily.amount') + ' (฿)', amount), field(t('daily.category'), cat)]),
    h('div', { class: 'form-grid' }, [field(t('daily.date'), date), field(t('daily.time'), time)]),
    field(t('daily.merchant'), merchant),
    h('div', { class: 'form-grid' }, [field(t('daily.method'), method), field(t('daily.spender'), spender)]),
    h('label', { class: 'check-row' }, [shared, ' ' + t('daily.shared')]),
    h('label', { class: 'check-row' }, [cardPay, ' ' + t('daily.cardPayment')]),
    h('div', { class: 'muted small' }, t('daily.cardPaymentHint')),
    field(t('daily.note'), note),
    !isNew && e.createdBy && e.createdBy !== (u && u.id) ? h('div', { class: 'muted small' }, t('daily.addedBy') + ' ' + memberName(e.createdBy)) : null,
    err,
  ];
  const footer = [];
  if (!isNew && editable) footer.push(h('button', { class: 'btn danger', onclick: async () => {
    if (!confirm(t('common.confirmDelete'))) return;
    await saveLedgerEntry({ ...e, deleted: true });
    closeModal(); toast(t('common.deleted')); rerender();
  } }, t('common.delete')));
  footer.push(h('button', { class: 'btn', onclick: closeModal }, editable ? t('common.cancel') : t('common.close')));
  if (editable) footer.push(h('button', { class: 'btn primary', onclick: async () => {
    const v = parseFloat(String(amount.value).replace(/,/g, ''));
    if (!(v > 0)) { err.textContent = t('daily.enterAmount'); return; }
    if (!date.value) { err.textContent = t('daily.date'); return; }
    try { localStorage.setItem('lastMethod', method.value); } catch (_) {}
    await saveLedgerEntry({ ...e, amount: Math.round(v * 100) / 100, day: date.value, time: time.value || '',
      merchant: merchant.value.trim(), categoryId: cat.value, method: method.value, spenderId: Number(spender.value),
      shared: shared.checked, isCardPayment: cardPay.checked, note: note.value.trim(), deleted: false });
    closeModal(); toast('✓'); State.dailyDay = date.value; rerender();
  } }, t('common.save')));
  openModal(isNew ? t('daily.add') : (editable ? t('daily.edit') : t('daily.view')), body, footer);
}

// ---------- Settings: categories (owner) ----------
function categoriesSection() {
  if (!isOwner()) return null;
  const wrap = h('div');
  wrap.append(sectionTitle(t('settings.categories')));
  Ledger.categories.slice().sort((a, b) => a.sort - b.sort).forEach(c => {
    wrap.append(h('div', { class: 'row' + (c.hidden ? ' row-disabled' : '') }, [
      h('span', { class: 'cdot big ledger-ic' }, c.icon || '•'),
      h('div', { class: 'row-main' }, [h('div', { class: 'row-title' }, c.nameTh), h('div', { class: 'row-sub' }, c.nameEn)]),
      iconBtn('✎', () => categoryModal(c)),
      h('button', { class: 'btn small', onclick: () => saveCategory({ ...c, hidden: !c.hidden }) }, c.hidden ? t('cat.show') : t('cat.hide')),
    ]));
  });
  wrap.append(h('button', { class: 'btn block', style: 'margin-top:8px', onclick: () => categoryModal(null) }, '＋ ' + t('cat.add')));
  return wrap;
}

async function saveCategory(c) {
  try {
    const r = await api('api/categories', { method: 'POST', body: c });
    if (!r.ok) return toast('⚠ ' + (r.data.error || r.status));
    Ledger.categories = r.data.categories; await DB.meta.set('ledgerCategories', r.data.categories);
    toast('✓'); rerender();
  } catch (_) { toast(t('auth.offline')); }
}

function categoryModal(c) {
  const isNew = !c;
  c = c || { id: 'c' + Date.now().toString(36), nameTh: '', nameEn: '', icon: '🏷️', sort: (Math.max(0, ...Ledger.categories.map(x => x.sort)) + 10), hidden: false };
  const icon = h('input', { class: 'input', type: 'text', value: c.icon, maxlength: 4, style: 'max-width:80px' });
  const th = h('input', { class: 'input', type: 'text', value: c.nameTh, maxlength: 40 });
  const en = h('input', { class: 'input', type: 'text', value: c.nameEn, maxlength: 40 });
  openModal(isNew ? t('cat.add') : t('daily.edit'), [
    field(t('cat.icon'), icon), field(t('cat.nameTh'), th), field(t('cat.nameEn'), en),
  ], [
    h('button', { class: 'btn', onclick: closeModal }, t('common.cancel')),
    h('button', { class: 'btn primary', onclick: async () => {
      if (!th.value.trim()) return toast(t('cat.nameTh'));
      closeModal();
      await saveCategory({ ...c, icon: icon.value.trim(), nameTh: th.value.trim(), nameEn: en.value.trim() || th.value.trim() });
    } }, t('common.save')),
  ]);
}
