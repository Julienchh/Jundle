const SHELL_CACHE = "bandle-shell-v33";
const AUDIO_CACHE = "bandle-audio-v10";
const PREFETCH_CACHE = "bandle-prefetch-v1";
const SHELL_ASSETS = [
  "/play",
  "/index.html",
  "/style.css",
  "/app.js",
  "/manifest.json",
  "/icon.svg",
  "/icon-192.png",
  "/icon-512.png",
  "/icons/drums.svg",
  "/icons/bass.svg",
  "/icons/guitar.svg",
  "/icons/piano.svg",
  "/icons/keys_guitar.svg",
  "/icons/other.svg",
  "/icons/vocals.svg",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((k) => k !== SHELL_CACHE && k !== AUDIO_CACHE && k !== PREFETCH_CACHE)
          .map((k) => caches.delete(k))
      )
    ).then(() => self.clients.claim())
  );
});

async function serveRangeFromCache(request, cachedResponse) {
  const rangeHeader = request.headers.get("range");
  if (!rangeHeader) return cachedResponse;

  const buf = await cachedResponse.arrayBuffer();
  const total = buf.byteLength;
  const match = /bytes=(\d+)-(\d*)/.exec(rangeHeader);
  if (!match) return cachedResponse;

  const start = Math.min(Number(match[1]), Math.max(0, total - 1));
  const end = match[2] ? Math.min(Number(match[2]), total - 1) : total - 1;
  const chunk = buf.slice(start, end + 1);

  return new Response(chunk, {
    status: 206,
    statusText: "Partial Content",
    headers: {
      "Content-Type": cachedResponse.headers.get("Content-Type") || "audio/mp4",
      "Content-Range": `bytes ${start}-${end}/${total}`,
      "Content-Length": String(chunk.byteLength),
      "Accept-Ranges": "bytes",
    },
  });
}

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;
  const url = new URL(request.url);

  // Cache Google Fonts stylesheets & font files for full offline typography
  if (url.origin === "https://fonts.googleapis.com" || url.origin === "https://fonts.gstatic.com") {
    event.respondWith(
      caches.open(SHELL_CACHE).then(async (cache) => {
        const cached = await cache.match(request);
        if (cached) return cached;
        try {
          const fresh = await fetch(request);
          if (fresh.ok) cache.put(request, fresh.clone());
          return fresh;
        } catch {
          return new Response("", { status: 503 });
        }
      })
    );
    return;
  }

  if (url.origin !== self.location.origin) return;

  // Never intercept live SSE / API, full-song Range streaming (/data/full/), or the public /view screen
  if (
    url.pathname.startsWith("/api/") ||
    url.pathname.startsWith("/data/full/") ||
    url.pathname === "/view" ||
    url.pathname.startsWith("/view.")
  ) {
    return;
  }

  // Audio tracks: cache-first across permanent offline cache + rolling 10-track prefetch buffer
  if (url.pathname.includes("/data/tracks/") && url.pathname.endsWith(".m4a")) {
    event.respondWith(
      (async () => {
        const audioCache = await caches.open(AUDIO_CACHE);
        const hit = await audioCache.match(url.href);
        if (hit) return serveRangeFromCache(request, hit);
        const prefetchCache = await caches.open(PREFETCH_CACHE);
        const preHit = await prefetchCache.match(url.href);
        if (preHit) return serveRangeFromCache(request, preHit);
        return fetch(request);
      })()
    );
    return;
  }

  // Catalog JSON: network-first, fallback to offline cache.
  if (url.pathname.endsWith("/data/catalog.json")) {
    event.respondWith(
      caches.open(AUDIO_CACHE).then(async (cache) => {
        try {
          const fresh = await fetch(request, { cache: "no-store" });
          if (fresh.ok) cache.put(url.href, fresh.clone());
          return fresh;
        } catch {
          const cached = await cache.match(url.href);
          if (cached) return cached;
          return new Response(JSON.stringify({ tracks: [], offlineError: true }), {
            status: 503,
            headers: { "Content-Type": "application/json" },
          });
        }
      })
    );
    return;
  }

  // App shell: network-first with cache fallback so NAS updates roll out automatically.
  event.respondWith(
    caches.open(SHELL_CACHE).then(async (cache) => {
      try {
        const fresh = await fetch(request);
        if (fresh.ok) cache.put(request, fresh.clone());
        return fresh;
      } catch {
        const cached = await cache.match(request);
        if (cached) return cached;
        if (request.mode === "navigate") {
          const fallback = (await cache.match("/play")) || (await cache.match("/index.html"));
          if (fallback) return fallback;
        }
        return new Response("Offline", { status: 503 });
      }
    })
  );
});
