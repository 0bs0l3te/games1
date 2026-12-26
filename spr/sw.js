// sw.js: serves the split gamedata files as if they were whole files.
// Pieces are <path>.part001... (or .part000...), 19,922,944 bytes each, except the last.
const PIECE = 19922944;
const EXTRA = [{ path: 'bootpack', size: 134177298 }];

let indexPromise = null;

function loadIndex() {
  if (!indexPromise) {
    indexPromise = fetch(new URL('gamedata/list.json', self.location), { cache: 'no-store' })
      .then(r => r.json())
      .then(data => {
        const m = new Map();
        for (const f of data.files.concat(EXTRA)) {
          if (f.size <= PIECE) continue; // whole files are served as they are
          const abs = new URL('gamedata/' + f.path, self.location);
          m.set(abs.pathname, {
            size: f.size,
            base: abs.href,
            count: Math.ceil(f.size / PIECE),
            start: undefined,
            etag: '"' + f.size + '"',
            type: 'application/octet-stream',
          });
        }
        return m;
      })
      .catch(err => { indexPromise = null; throw err; });
  }
  return indexPromise;
}

async function pieceUrl(entry, k) {
  if (entry.start === undefined) {
    const zero = await fetch(entry.base + '.part000', { method: 'HEAD' });
    entry.start = zero.ok ? 0 : 1;
  }
  return entry.base + '.part' + String(entry.start + k).padStart(3, '0');
}

function streamRange(entry, start, end) {
  return new ReadableStream({
    async start(controller) {
      try {
        for (let k = Math.floor(start / PIECE); k <= Math.floor(end / PIECE); k++) {
          const from = Math.max(start, k * PIECE) - k * PIECE;
          const to = Math.min(end, k * PIECE + PIECE - 1) - k * PIECE;
          const url = await pieceUrl(entry, k);
          const r = await fetch(url, { headers: { Range: `bytes=${from}-${to}` } });
          if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`);
          const bytes = new Uint8Array(await r.arrayBuffer());
          controller.enqueue(r.status === 206 ? bytes : bytes.subarray(from, to + 1));
        }
        controller.close();
      } catch (err) {
        controller.error(err);
      }
    },
  });
}

async function handle(request, url) {
  const index = await loadIndex();
  const entry = index.get(url.pathname);
  if (!entry || (request.method !== 'GET' && request.method !== 'HEAD')) return fetch(request);

  let start = 0, end = entry.size - 1, partial = false;
  const range = request.headers.get('Range');
  const m = range && /^bytes=(\d*)-(\d*)$/.exec(range.trim());
  if (m && (m[1] || m[2])) {
    if (m[1]) {
      start = Number(m[1]);
      if (m[2]) end = Math.min(Number(m[2]), entry.size - 1);
    } else {
      start = Math.max(0, entry.size - Number(m[2]));
    }
    if (start > end || start >= entry.size) {
      return new Response(null, { status: 416, headers: { 'Content-Range': `bytes */${entry.size}` } });
    }
    partial = true;
  }

  const headers = {
    'Content-Type': entry.type,
    'Content-Length': String(end - start + 1),
    'Accept-Ranges': 'bytes',
    'ETag': entry.etag,
  };
  if (partial) headers['Content-Range'] = `bytes ${start}-${end}/${entry.size}`;
  const status = partial ? 206 : 200;
  if (request.method === 'HEAD') return new Response(null, { status, headers });
  return new Response(streamRange(entry, start, end), { status, headers });
}

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));

self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin || !url.pathname.startsWith('/gamedata/')) return;
  event.respondWith(handle(event.request, url));
});