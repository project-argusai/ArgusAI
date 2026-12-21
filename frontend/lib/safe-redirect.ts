/**
 * Validate a post-login returnUrl query parameter to prevent open redirects.
 * Only relative same-origin paths starting with a single "/" are permitted.
 */
export function getSafeReturnUrl(
  raw: string | null | undefined,
  fallback = '/'
): string {
  if (!raw) return fallback;
  const trimmed = raw.trim();
  if (!trimmed.startsWith('/')) return fallback;
  // Reject protocol-relative URLs ("//evil.com") and backslash variants ("/\evil.com")
  if (trimmed.startsWith('//') || trimmed.startsWith('/\\')) return fallback;
  // Reject control characters (newlines, tabs, null bytes)
  if (/[\u0000-\u001F\u007F]/.test(trimmed)) return fallback;
  return trimmed;
}
