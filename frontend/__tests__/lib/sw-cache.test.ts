import { describe, it, expect, vi, afterEach } from 'vitest';
import { clearServiceWorkerCaches } from '@/lib/sw-cache';

describe('clearServiceWorkerCaches', () => {
  const originalServiceWorker = Object.getOwnPropertyDescriptor(navigator, 'serviceWorker');
  const originalCaches = Object.getOwnPropertyDescriptor(window, 'caches');

  afterEach(() => {
    if (originalServiceWorker) {
      Object.defineProperty(navigator, 'serviceWorker', originalServiceWorker);
    } else {
      delete (navigator as unknown as Record<string, unknown>).serviceWorker;
    }
    if (originalCaches) {
      Object.defineProperty(window, 'caches', originalCaches);
    } else {
      delete (window as unknown as Record<string, unknown>).caches;
    }
  });

  it('posts CLEAR_CACHES to the active service worker controller and clears CacheStorage', async () => {
    const postMessage = vi.fn();
    Object.defineProperty(navigator, 'serviceWorker', {
      configurable: true,
      value: { controller: { postMessage } },
    });

    const deleteCache = vi.fn().mockResolvedValue(true);
    Object.defineProperty(window, 'caches', {
      configurable: true,
      value: {
        keys: vi.fn().mockResolvedValue(['api-v2.0.0', 'images-v2.0.0']),
        delete: deleteCache,
      },
    });

    await clearServiceWorkerCaches();

    expect(postMessage).toHaveBeenCalledWith({ type: 'CLEAR_CACHES' });
    expect(deleteCache).toHaveBeenCalledWith('api-v2.0.0');
    expect(deleteCache).toHaveBeenCalledWith('images-v2.0.0');
  });

  it('falls back to registration.active when controller is null', async () => {
    const postMessage = vi.fn();
    Object.defineProperty(navigator, 'serviceWorker', {
      configurable: true,
      value: {
        controller: null,
        getRegistration: vi.fn().mockResolvedValue({ active: { postMessage } }),
      },
    });

    await clearServiceWorkerCaches();

    expect(postMessage).toHaveBeenCalledWith({ type: 'CLEAR_CACHES' });
  });

  it('fails open when serviceWorker and caches APIs throw', async () => {
    Object.defineProperty(navigator, 'serviceWorker', {
      configurable: true,
      value: {
        controller: {
          postMessage: vi.fn(() => {
            throw new Error('SW postMessage failed');
          }),
        },
      },
    });
    Object.defineProperty(window, 'caches', {
      configurable: true,
      value: {
        keys: vi.fn().mockRejectedValue(new Error('Storage blocked')),
        delete: vi.fn(),
      },
    });

    await expect(clearServiceWorkerCaches()).resolves.toBeUndefined();
  });
});
