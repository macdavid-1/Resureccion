/* Minimal service worker: it makes the app installable as a PWA and lets the
   network handle every request. It caches nothing, so updates arrive at once. */
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
