// Answers the page's /api/tab with a request of its own.
self.onactivate = event => event.waitUntil(clients.claim());
self.onfetch = event => {
  if (event.request.url.includes('/api/tab')) event.respondWith(fetch('/api/legacy'));
};
