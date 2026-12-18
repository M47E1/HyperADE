// Notification-only worker. Never persist the payload or accept arbitrary navigation targets.
function pushHash(value) {
  if (typeof value !== 'string') return;
  const hash = value.startsWith('/#') ? value.slice(1) : value;
  if (hash === '#inbox') return hash;
  const match = /^#commander\?node=([a-z0-9][a-z0-9_-]{0,31})&adapter=([a-z0-9][a-z0-9_-]{0,31})&thread=([A-Za-z0-9][A-Za-z0-9_-]{0,47})$/.exec(hash);
  if (match && !match.slice(1).some(unsafe)) return hash;
}

function unsafe(text) {
  return /[/\\%]|ticket|token|authorization|cookie|password|passwd|passphrase|secret|key|bearer|session[_-]?id|(?:auth|pwd|credential)\s*[:=]|\b(?:sk-|gh[pousr]_|eyJ)[\w-]+|[0-9a-f]{32}|[a-z0-9_+-]{48}/i.test(text);
}

function display(value, limit) {
  if (typeof value !== 'string' || unsafe(value)) return '';
  return value.replace(/[\x00-\x1f\x7f-\x9f]/g, ' ').trim().slice(0, limit);
}

self.addEventListener('push', event => {
  let data;
  try { data = event.data?.json(); } catch { /* Show only the application name. */ }
  const title = display(data?.title, 100) || 'HyperADE';
  event.waitUntil(self.registration.showNotification(title, {
    body: display(data?.body, 240),
    data: { url: pushHash(data?.url) || '#inbox' },
  }));
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const hash = pushHash(event.notification.data?.url);
  if (!hash) return;
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const client of windows) {
      const url = new URL(client.url);
      if (url.origin !== self.location.origin || url.pathname !== '/' || url.search) continue;
      try {
        await client.focus();
        client.postMessage({ type: 'hyperade.push', hash });
        return;
      } catch { /* A window may have closed while enumerating clients. */ }
    }
    return self.clients.openWindow('/' + hash);
  })());
});
