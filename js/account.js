/* Accounts: login / first-run setup / invite screens, plus the Account, Gmail and
   Members sections of Settings. Loaded before app.js; uses its helpers (h, t, toast,
   openModal, fetchTimeout, syncUrl...) only at call time. */
'use strict';

const Session = {
  user: null,          // {id, username, displayName, role} when logged in
  gmail: null,         // {connected, email, hasDob, lastSyncAt, lastError}
  gmailWebReady: false,
  household: 1,        // number of accounts in the household
  secure: true,        // false when the server says login would be refused (plain http)
  pulled: false,       // shared state adopted from the server this session (gates pushes)
};
const canWrite = () => !!Session.user && Session.user.role !== 'viewer';
const isOwner = () => !!Session.user && Session.user.role === 'owner';

// JSON call to our own server. POSTs carry the CSRF header the server requires.
async function api(path, { method = 'GET', body, timeout = 15000 } = {}) {
  const opts = { method, credentials: 'same-origin', headers: {} };
  if (method !== 'GET') {
    opts.headers['X-CardPay'] = '1';
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body || {});
  }
  const resp = await fetchTimeout(syncUrl(path), timeout, opts);
  let data = {};
  try { data = await resp.json(); } catch (_) { /* non-JSON (old server / proxy page) */ }
  if (resp.status === 401 && Session.user && !/^api\/(me|login|password)$/.test(path)) onAuthLost();
  return { ok: resp.ok && data.ok !== false, status: resp.status, data };
}

function applyMe(d) {
  Session.user = d.user;
  Session.gmail = d.gmail || null;
  Session.gmailWebReady = !!d.gmailWebReady;
  Session.household = d.household || 1;
}

// 'ok' (logged in) | 'login' | 'setup' | 'offline' (no server reachable, or an old one)
async function checkAuth() {
  try {
    const r = await api('api/me', { timeout: 6000 });
    if (r.ok) { applyMe(r.data); return 'ok'; }
    if (r.status === 401) {
      Session.secure = r.data.secure !== false;
      return r.data.setupNeeded ? 'setup' : 'login';
    }
  } catch (_) { /* offline */ }
  return 'offline';
}

async function refreshMe() {
  try { const r = await api('api/me'); if (r.ok) applyMe(r.data); } catch (_) {}
}

function onAuthLost() {
  Session.user = null; Session.pulled = false;
  showAuthScreen('login');
}

// ---------- full-screen auth forms ----------
function setAuthMode(on) { document.body.classList.toggle('auth-mode', on); }

function authInput(type, name, attrs = {}) {
  return h('input', Object.assign({ class: 'input', type, name, id: 'auth-' + name, required: true }, attrs));
}

async function showAuthScreen(mode, extra = {}) {
  setAuthMode(true);
  closeModal();
  $('#screenTitle').textContent = 'Card Notes & Pay';
  view.innerHTML = '';
  const err = h('div', { class: 'auth-error', role: 'alert' });
  const showErr = (m) => { err.textContent = m || ''; };
  const busy = (btn, on) => { btn.disabled = on; btn.classList.toggle('loading', on); };
  const fields = [];
  let title, submitLabel, submit, note = null;

  if (mode === 'setup') {
    title = t('auth.setupTitle');
    submitLabel = t('auth.setupBtn');
    note = t('auth.setupNote');
    fields.push(
      field(t('auth.setupCode'), authInput('text', 'code', { autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false' })),
      field(t('auth.displayName'), authInput('text', 'displayName', { autocomplete: 'name', maxlength: 40 })),
      field(t('auth.username') + ' · ' + t('auth.usernameHint'), authInput('text', 'username', { autocomplete: 'username', autocapitalize: 'off', spellcheck: 'false', pattern: '[A-Za-z0-9._-]{3,32}' })),
      field(t('auth.password') + ' · ' + t('auth.pwHint'), authInput('password', 'password', { autocomplete: 'new-password', minlength: 8 })),
      field(t('auth.password2'), authInput('password', 'password2', { autocomplete: 'new-password', minlength: 8 })),
    );
    submit = async (v) => {
      if (v.password !== v.password2) return showErr(t('auth.pwMismatch'));
      return api('api/setup', { method: 'POST', body: { code: v.code.trim(), displayName: v.displayName, username: v.username, password: v.password } });
    };
  } else if (mode === 'invite') {
    title = t('auth.inviteTitle');
    submitLabel = t('auth.joinBtn');
    let role = null;
    try { const r = await api('api/invite/info', { method: 'POST', body: { token: extra.token } }); if (r.ok) role = r.data.role; else showErr(r.data.error); } catch (_) { showErr(t('auth.offline')); }
    if (role) note = t('auth.inviteRole') + t('role.' + role);
    fields.push(
      field(t('auth.displayName'), authInput('text', 'displayName', { autocomplete: 'name', maxlength: 40 })),
      field(t('auth.username') + ' · ' + t('auth.usernameHint'), authInput('text', 'username', { autocomplete: 'username', autocapitalize: 'off', spellcheck: 'false', pattern: '[A-Za-z0-9._-]{3,32}' })),
      field(t('auth.password') + ' · ' + t('auth.pwHint'), authInput('password', 'password', { autocomplete: 'new-password', minlength: 8 })),
      field(t('auth.password2'), authInput('password', 'password2', { autocomplete: 'new-password', minlength: 8 })),
    );
    submit = async (v) => {
      if (v.password !== v.password2) return showErr(t('auth.pwMismatch'));
      return api('api/invite/accept', { method: 'POST', body: { token: extra.token, displayName: v.displayName, username: v.username, password: v.password } });
    };
  } else {
    title = t('auth.loginTitle');
    submitLabel = t('auth.login');
    fields.push(
      field(t('auth.username'), authInput('text', 'username', { autocomplete: 'username', autocapitalize: 'off', spellcheck: 'false' })),
      field(t('auth.password'), authInput('password', 'password', { autocomplete: 'current-password' })),
    );
    submit = (v) => api('api/login', { method: 'POST', body: { username: v.username.trim(), password: v.password } });
  }

  const btn = h('button', { class: 'btn primary block', type: 'submit' }, submitLabel);
  const form = h('form', { class: 'auth-form', novalidate: true }, [
    h('div', { class: 'auth-logo' }, '💳'),
    h('h2', { class: 'auth-title' }, title),
    note ? h('div', { class: 'muted small' }, note) : null,
    !Session.secure ? h('div', { class: 'auth-warn' }, '🔒 ' + t('auth.needHttps')) : null,
    ...fields, err, btn,
  ]);
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    showErr('');
    const v = Object.fromEntries(new FormData(form).entries());
    busy(btn, true);
    try {
      const r = await submit(v);
      if (!r) return;
      if (!r.ok) return showErr((r.data && r.data.error) || ('HTTP ' + r.status));
      applyMe(r.data);
      await afterLogin();
    } catch (_) {
      showErr(t('auth.offline'));
    } finally { busy(btn, false); }
  });
  view.append(h('div', { class: 'screen auth-screen' }, [form]));
  const first = form.querySelector('input'); if (first) setTimeout(() => first.focus(), 50);
}

async function afterLogin() {
  setAuthMode(false);
  clearHash();
  rememberUser();
  await pullState();
  await loadLedgerMeta();
  scheduleLedgerSync(0);
  await rerender('home');
  toast(t('auth.welcome') + ', ' + Session.user.displayName);
}

function clearHash() {
  if (location.hash) history.replaceState(null, '', location.pathname + location.search);
}

// Reads #invite=..., #gmail=connected|error from the URL (invite links, OAuth return).
function readHash() {
  const p = new URLSearchParams(location.hash.replace(/^#/, ''));
  return { invite: p.get('invite'), gmail: p.get('gmail'), reason: p.get('reason') };
}

// ---------- Settings sections ----------
function roleLabel(r) { return t('role.' + r); }

function accountSection() {
  const wrap = h('div');
  if (!Session.user) {
    wrap.append(sectionTitle(t('settings.account')));
    wrap.append(h('div', { class: 'muted small mb' }, t('auth.offlineNote')));
    wrap.append(h('button', { class: 'btn primary block', onclick: async () => {
      const st = await checkAuth();
      if (st === 'ok') return afterLogin();
      if (st === 'offline') return toast(t('auth.offline'));
      showAuthScreen(st);
    } }, t('auth.login')));
    return wrap;
  }
  const u = Session.user;
  wrap.append(sectionTitle(t('settings.account')));
  wrap.append(h('div', { class: 'row' }, [
    h('span', { class: 'cdot big', style: 'background:var(--primary)' }, (u.displayName || '?').slice(0, 1).toUpperCase()),
    h('div', { class: 'row-main' }, [
      h('div', { class: 'row-title' }, u.displayName),
      h('div', { class: 'row-sub' }, `@${u.username} · ${roleLabel(u.role)}`),
    ]),
  ]));
  wrap.append(h('div', { class: 'btn-pair' }, [
    h('button', { class: 'btn', onclick: changePasswordModal }, '🔑 ' + t('auth.changePw')),
    h('button', { class: 'btn', onclick: logout }, '↩ ' + t('auth.logout')),
  ]));
  return wrap;
}

async function logout() {
  try { await api('api/logout', { method: 'POST' }); } catch (_) {}
  Session.user = null; Session.pulled = false;
  try { localStorage.removeItem('lastUser'); } catch (_) {}
  showAuthScreen('login');
}

function changePasswordModal() {
  const cur = h('input', { class: 'input', type: 'password', autocomplete: 'current-password' });
  const nw = h('input', { class: 'input', type: 'password', autocomplete: 'new-password', minlength: 8 });
  const nw2 = h('input', { class: 'input', type: 'password', autocomplete: 'new-password', minlength: 8 });
  const err = h('div', { class: 'auth-error' });
  openModal(t('auth.changePw'), [
    field(t('auth.currentPw'), cur),
    field(t('auth.newPw') + ' · ' + t('auth.pwHint'), nw),
    field(t('auth.password2'), nw2),
    err,
  ], [
    h('button', { class: 'btn', onclick: closeModal }, t('common.cancel')),
    h('button', { class: 'btn primary', onclick: async () => {
      if (nw.value !== nw2.value) { err.textContent = t('auth.pwMismatch'); return; }
      try {
        const r = await api('api/password', { method: 'POST', body: { current: cur.value, new: nw.value } });
        if (!r.ok) { err.textContent = r.data.error || 'HTTP ' + r.status; return; }
        closeModal(); toast(t('auth.pwChanged'));
      } catch (_) { err.textContent = t('auth.offline'); }
    } }, t('common.save')),
  ]);
}

function gmailSection() {
  if (!canWrite()) return null;
  const g = Session.gmail || {};
  const wrap = h('div');
  wrap.append(sectionTitle(t('settings.gmail')));
  const lines = [h('div', { class: 'row-title' }, g.connected ? '✅ ' + (g.email || t('gmail.connectedLegacy')) : '⚪ ' + t('gmail.notConnected'))];
  if (g.lastSyncAt) lines.push(h('div', { class: 'row-sub' }, t('gmail.lastSync') + ' ' + timeAgo(new Date(g.lastSyncAt * 1000).toISOString())));
  if (g.lastError) lines.push(h('div', { class: 'row-sub warn-text' }, '⚠ ' + g.lastError));
  wrap.append(h('div', { class: 'row' }, [h('div', { class: 'row-main' }, lines)]));

  // Birthdate: write-only. The server never sends it back.
  const dob = h('input', { class: 'input', type: 'text', inputmode: 'numeric', placeholder: 'DD/MM/YYYY', maxlength: 10, autocomplete: 'off' });
  dob.addEventListener('input', () => {
    const d = dob.value.replace(/\D/g, '').slice(0, 8);
    dob.value = [d.slice(0, 2), d.slice(2, 4), d.slice(4)].filter(Boolean).join('/');
  });
  wrap.append(field(t('gmail.dob'), h('div', { class: 'inline-field' }, [dob,
    h('button', { class: 'btn', onclick: async () => {
      try {
        const r = await api('api/gmail/dob', { method: 'POST', body: { dob: dob.value } });
        if (!r.ok) return toast('⚠ ' + (r.data.error || r.status));
        Session.gmail = r.data.gmail; dob.value = ''; toast(t('gmail.dobSaved')); rerender();
      } catch (_) { toast(t('auth.offline')); }
    } }, t('common.save'))])));
  wrap.append(h('div', { class: 'muted small mb' }, (g.hasDob ? t('gmail.dobSaved') : t('gmail.dobMissing')) + ' · ' + t('gmail.dobHint')));

  if (!Session.gmailWebReady) {
    wrap.append(h('div', { class: 'muted small mb' }, 'ⓘ ' + t('gmail.notReady')));
  } else {
    wrap.append(h('button', { class: 'btn primary block', onclick: async () => {
      try {
        const r = await api('api/gmail/connect', { method: 'POST' });
        if (!r.ok) return toast('⚠ ' + (r.data.error || r.status));
        location.href = r.data.url; // Google's consent page; it returns to /api/gmail/callback
      } catch (_) { toast(t('auth.offline')); }
    } }, (g.connected ? '↻ ' + t('gmail.reconnect') : '✉ ' + t('gmail.connect'))));
  }
  if (g.connected) {
    wrap.append(h('button', { class: 'btn danger block', style: 'margin-top:10px', onclick: async () => {
      if (!confirm(t('gmail.confirmDisconnect'))) return;
      try {
        const r = await api('api/gmail/disconnect', { method: 'POST' });
        if (!r.ok) return toast('⚠ ' + (r.data.error || r.status));
        await refreshMe(); toast('✓'); rerender();
      } catch (_) { toast(t('auth.offline')); }
    } }, t('gmail.disconnect')));
  }
  return wrap;
}

async function membersSection() {
  if (!isOwner()) return null;
  const wrap = h('div');
  wrap.append(sectionTitle(t('settings.members')));
  let members = [];
  try { const r = await api('api/members'); if (r.ok) members = r.data.members; } catch (_) {}
  members.forEach(m => {
    const self = m.id === Session.user.id;
    const sel = h('select', { class: 'input role-select', disabled: self ? true : null,
      onchange: async () => {
        const r = await api('api/members/update', { method: 'POST', body: { id: m.id, role: sel.value } });
        toast(r.ok ? '✓' : '⚠ ' + (r.data.error || r.status)); rerender();
      } }, ['owner', 'member', 'viewer'].map(r => h('option', { value: r, selected: r === m.role ? true : null }, roleLabel(r))));
    const sub = [`@${m.username}`];
    if (m.gmail && m.gmail.connected) sub.push('✉ ' + (m.gmail.email || 'Gmail'));
    if (m.disabled) sub.push(t('members.disabled'));
    if (m.gmail && m.gmail.lastError) sub.push('⚠ ' + m.gmail.lastError.slice(0, 80));
    wrap.append(h('div', { class: 'row' + (m.disabled ? ' row-disabled' : '') }, [
      h('div', { class: 'row-main' }, [
        h('div', { class: 'row-title' }, m.displayName + (self ? ` (${t('members.you')})` : '')),
        h('div', { class: 'row-sub' }, sub.join(' · ')),
      ]),
      sel,
      self ? null : h('button', { class: 'btn small', onclick: async () => {
        const r = await api('api/members/update', { method: 'POST', body: { id: m.id, disabled: !m.disabled } });
        toast(r.ok ? '✓' : '⚠ ' + (r.data.error || r.status)); rerender();
      } }, m.disabled ? t('members.enable') : t('members.disable')),
    ]));
  });
  wrap.append(h('button', { class: 'btn primary block', style: 'margin-top:10px', onclick: inviteModal }, '＋ ' + t('members.invite')));
  return wrap;
}

function inviteModal() {
  const make = async (role) => {
    try {
      const r = await api('api/invites', { method: 'POST', body: { role } });
      if (!r.ok) return toast('⚠ ' + (r.data.error || r.status));
      const link = h('input', { class: 'input', readonly: true, value: r.data.url, onclick: (e) => e.target.select() });
      openModal(t('members.invite'), [
        h('div', { class: 'muted small mb' }, `${t('members.link')} · ${roleLabel(role)}`),
        link,
      ], [
        h('button', { class: 'btn', onclick: async () => {
          try { await navigator.clipboard.writeText(r.data.url); toast(t('members.copied')); }
          catch (_) { link.select(); document.execCommand && document.execCommand('copy'); toast(t('members.copied')); }
        } }, t('members.copy')),
        navigator.share ? h('button', { class: 'btn primary', onclick: () => navigator.share({ title: 'Card Notes & Pay', url: r.data.url }).catch(() => {}) }, t('members.share')) : null,
      ]);
    } catch (_) { toast(t('auth.offline')); }
  };
  openModal(t('members.inviteAs'), [
    h('button', { class: 'btn primary block', onclick: () => make('member') }, roleLabel('member') + ' — ' + t('members.memberDesc')),
    h('button', { class: 'btn block', style: 'margin-top:10px', onclick: () => make('viewer') }, roleLabel('viewer') + ' — ' + t('members.viewerDesc')),
  ]);
}
