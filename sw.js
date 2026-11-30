/* Service worker — offline cache (app shell). Bump CACHE to force update. */
const CACHE = 'cardpay-v17';
const ASSETS = [
  './',
  './index.html',
  './css/styles.css',
  './js/i18n.js',
  './js/db.js',
  './js/xlsx.js',
  './js/account.js',
  './js/ledger.js',
  './js/app.js',
  './js/seed.js',
  './manifest.webmanifest',
  './icons/icon.svg',
];

self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

// Network-first for same-origin (so deploys update), cache fallback for offline.
self.addEventListener('fetch', (e) => {
  if (e.request.method !== 'GET') return;
  const url = new URL(e.request.url);
  if (url.origin !== self.location.origin) return;
  // Never cache or fake API calls: they carry the household's private data and login
  // state, which must not outlive a logout or be replayed offline.
  if (url.pathname.startsWith('/api/')) return;
  e.respondWith(
    fetch(e.request)
      .then((res) => {
        const copy = res.clone();
        caches.open(CACHE).then((c) => c.put(e.request, copy)).catch(() => {});
        return res;
      })
      // ignoreSearch: pages ask for app.js?v=14 while the precache holds app.js
      .catch(() => caches.match(e.request, { ignoreSearch: true }).then((c) => c || caches.match('./index.html')))
  );
});
