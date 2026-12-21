import type { NextConfig } from "next";

const isDev = process.env.NODE_ENV !== 'production';

// Production-compatible CSP: allows Next.js hydration, next-themes inline script,
// Tailwind/Radix inline styles, data:/blob: thumbnails/video/canvas, WebSockets,
// and same-origin service worker without exposing object/embed/frame vectors.
const contentSecurityPolicy = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${isDev ? " 'unsafe-eval'" : ''}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "media-src 'self' blob: data:",
  "connect-src 'self' ws: wss:",
  "font-src 'self' data:",
  "worker-src 'self'",
  "frame-ancestors 'self'",
  "base-uri 'self'",
  "form-action 'self'",
  "object-src 'none'",
].join('; ');

const securityHeaders = [
  { key: 'Content-Security-Policy', value: contentSecurityPolicy },
  { key: 'X-Frame-Options', value: 'SAMEORIGIN' },
  { key: 'X-Content-Type-Options', value: 'nosniff' },
  { key: 'Referrer-Policy', value: 'strict-origin-when-cross-origin' },
  { key: 'Permissions-Policy', value: 'camera=(), microphone=(), geolocation=(), interest-cohort=()' },
  { key: 'Cross-Origin-Opener-Policy', value: 'same-origin' },
];

const nextConfig: NextConfig = {
  // Enable standalone output for Docker deployment (Story P10-2.2)
  // Creates a minimal production bundle that includes only necessary files
  output: 'standalone',
  images: {
    // Disable image optimization for self-hosted deployments
    // This allows images from any hostname (localhost, IP, custom domain)
    unoptimized: true,
    dangerouslyAllowSVG: true,
  },
  async headers() {
    return [
      {
        source: '/(.*)',
        headers: securityHeaders,
      },
    ];
  },
  // Proxy API requests to the backend so the browser stays on the frontend origin.
  // HTTP requests, including those handled by server.js (HTTPS), are passed to
  // Next's request handler, which applies this rewrite. server.js only
  // intercepts WebSocket upgrades. Leave NEXT_PUBLIC_API_URL empty so the
  // browser uses these same-origin URLs (required for SameSite=lax cookies).
  async rewrites() {
    const backendUrl = process.env.BACKEND_URL || process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';
    return [
      {
        source: '/api/v1/:path*',
        destination: `${backendUrl}/api/v1/:path*`,
      },
    ];
  },
};

export default nextConfig;
