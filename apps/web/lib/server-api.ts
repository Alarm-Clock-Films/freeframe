/**
 * Where the web *server* reaches the API.
 *
 * This is NOT `NEXT_PUBLIC_API_URL`. That one is written for the browser — a
 * public domain, or a LAN address — and inside the web container
 * `localhost:8000` is the web container itself, not the API. `API_INTERNAL_URL`
 * is the server-to-server address (`http://api:8000` under compose). It falls
 * back to the public one so a deployment that has not set it, and any setup
 * where both happen to be the same host, keeps working.
 *
 * Shared by the branding fetch, the short-share-link lookup and `proxy.ts`.
 */
export const INTERNAL_API_URL =
  process.env.API_INTERNAL_URL ||
  process.env.NEXT_PUBLIC_API_URL ||
  'http://localhost:8000'

/** Long enough for a slow container start, short enough not to hold a page. */
export const SERVER_FETCH_TIMEOUT_MS = 3000

/**
 * On Vercel, NEXT_PUBLIC_API_URL is the relative `/api`, which a server-side
 * fetch cannot resolve on its own. The API answers on the same domain, so the
 * read goes to the address the visitor used: that one is public and reachable
 * by definition, since the request for this page just came through it.
 *
 * Guessing the address from Vercel's variables instead was unreliable. They
 * can name a `*.vercel.app` address that sits behind Vercel's deployment
 * protection while the custom domain is public, and then every read came back
 * 401. A failed read is never cached, so it failed on every page load, and the
 * sign-in screen stayed hidden until the browser's own fetch landed.
 *
 * The Vercel address is kept only as the fallback for when there is no request
 * to read the address from.
 */
const VERCEL_HOST =
  (process.env.VERCEL_ENV === 'production' && process.env.VERCEL_PROJECT_PRODUCTION_URL) ||
  process.env.VERCEL_URL
const VERCEL_API_URL = VERCEL_HOST ? `https://${VERCEL_HOST}/api` : undefined

const PUBLIC_API_URL = process.env.NEXT_PUBLIC_API_URL

/** The scheme and host this request arrived on, or null outside a request. */
async function requestOrigin(): Promise<string | null> {
  try {
    // Imported here, not at the top: proxy.ts imports this module too.
    const { headers } = await import('next/headers')
    const h = await headers()
    const host = (h.get('x-forwarded-host') ?? h.get('host'))?.split(',')[0].trim()
    if (!host) return null
    const proto = (h.get('x-forwarded-proto') ?? 'https').split(',')[0].trim()
    return `${proto}://${host}`
  } catch {
    // `next build`, tests: there is no request.
    return null
  }
}

/**
 * Where the web server reaches the API, most direct first. Use this rather than
 * `INTERNAL_API_URL` for a server-side fetch: on Vercel that one is the
 * relative `/api`, which `fetch` cannot resolve without a request origin.
 */
export async function serverApiBase(): Promise<string> {
  if (process.env.API_INTERNAL_URL) return process.env.API_INTERNAL_URL
  if (PUBLIC_API_URL?.startsWith('/')) {
    const origin = await requestOrigin()
    if (origin) return `${origin}${PUBLIC_API_URL}`
  }
  return VERCEL_API_URL || PUBLIC_API_URL || 'http://localhost:8000'
}
