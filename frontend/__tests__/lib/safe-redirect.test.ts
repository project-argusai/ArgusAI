import { describe, it, expect } from 'vitest';
import { getSafeReturnUrl } from '@/lib/safe-redirect';

describe('getSafeReturnUrl', () => {
  it('returns fallback for null, undefined, or empty values', () => {
    expect(getSafeReturnUrl(null)).toBe('/');
    expect(getSafeReturnUrl(undefined)).toBe('/');
    expect(getSafeReturnUrl('')).toBe('/');
    expect(getSafeReturnUrl('   ', '/events')).toBe('/events');
  });

  it('allows relative same-origin paths including query strings and hashes', () => {
    expect(getSafeReturnUrl('/')).toBe('/');
    expect(getSafeReturnUrl('/events')).toBe('/events');
    expect(getSafeReturnUrl('/events?highlight=123&camera_id=abc#top')).toBe(
      '/events?highlight=123&camera_id=abc#top'
    );
  });

  it('rejects absolute URLs, protocol-relative URLs, backslashes, and schemes', () => {
    expect(getSafeReturnUrl('https://evil.example.com/phish')).toBe('/');
    expect(getSafeReturnUrl('http://evil.example.com')).toBe('/');
    expect(getSafeReturnUrl('//evil.example.com/path')).toBe('/');
    expect(getSafeReturnUrl('/\\evil.example.com')).toBe('/');
    expect(getSafeReturnUrl('javascript:alert(1)')).toBe('/');
    expect(getSafeReturnUrl('events')).toBe('/');
  });

  it('rejects control characters in redirect paths', () => {
    expect(getSafeReturnUrl('/events\r\nSet-Cookie: evil=1')).toBe('/');
    expect(getSafeReturnUrl('/events\0')).toBe('/');
  });
});
