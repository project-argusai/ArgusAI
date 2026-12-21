/**
 * Clear service worker caches on logout so authenticated API responses,
 * thumbnails, and cached HTML pages do not persist on shared devices.
 * Always fails open so logout never blocks or throws.
 */
export async function clearServiceWorkerCaches(): Promise<void> {
  if (typeof window === 'undefined') return;

  try {
    if ('serviceWorker' in navigator) {
      const controller = navigator.serviceWorker.controller;
      if (controller) {
        controller.postMessage({ type: 'CLEAR_CACHES' });
      } else if (typeof navigator.serviceWorker.getRegistration === 'function') {
        const reg = await navigator.serviceWorker.getRegistration();
        reg?.active?.postMessage({ type: 'CLEAR_CACHES' });
      }
    }
  } catch {
    // Ignore SW messaging failures; fall through to direct CacheStorage cleanup
  }

  try {
    if ('caches' in window && typeof window.caches?.keys === 'function') {
      const cacheNames = await window.caches.keys();
      await Promise.all(cacheNames.map((name) => window.caches.delete(name)));
    }
  } catch {
    // Ignore CacheStorage errors (e.g. restricted/private contexts)
  }
}
