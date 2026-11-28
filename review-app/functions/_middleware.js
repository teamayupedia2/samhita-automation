// Runs before every request (static files and /api): HTTP basic auth, one login per reviewer.
export async function onRequest({request, env, next, data}) {
  const users = Object.fromEntries(
    (env.REVIEW_USERS || '').split(',').filter(Boolean).map((p) => p.trim().split(/:(.*)/s).slice(0, 2)),
  )
  const [u, p] = atob((request.headers.get('Authorization') || '').split(' ')[1] || '').split(/:(.*)/s)
  if (!(u && users[u] !== undefined && users[u] === p)) {
    return new Response('Login required', {status: 401, headers: {'WWW-Authenticate': 'Basic realm="Samhita review"'}})
  }
  // Basic-auth credentials are sent automatically by the browser, so block cross-site writes.
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    const origin = request.headers.get('Origin')
    if (origin && origin !== new URL(request.url).origin) return new Response('Bad origin', {status: 403})
  }
  data.reviewer = u
  return next()
}
