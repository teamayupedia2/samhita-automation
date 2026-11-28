// Runs before every request: HTTP basic auth, one login per reviewer (REVIEW_USERS="alice:pass1,bob:pass2").
export async function onRequest({request, env, next, data}) {
  const raw = (env.REVIEW_USERS || '').trim()
  if (!raw) {
    return new Response('Setup problem: REVIEW_USERS is not set for this deployment. Add it under Settings > Variables and secrets (Production) and redeploy.', {status: 500})
  }
  const users = {}
  for (const pair of raw.split(',')) {
    const i = pair.indexOf(':')
    if (i > 0) users[pair.slice(0, i).trim()] = pair.slice(i + 1).trim()
  }
  let u = '', p = ''
  try {
    const dec = atob((request.headers.get('Authorization') || '').split(' ')[1] || '')
    const i = dec.indexOf(':')
    if (i > 0) { u = dec.slice(0, i); p = dec.slice(i + 1) }
  } catch {}
  if (!(u && Object.hasOwn(users, u) && users[u] === p)) {
    return new Response('Login required', {status: 401, headers: {'WWW-Authenticate': 'Basic realm="Samhita review"'}})
  }
  if (request.method !== 'GET' && request.method !== 'HEAD') {   // block cross-site writes
    const origin = request.headers.get('Origin')
    if (origin && origin !== new URL(request.url).origin) return new Response('Bad origin', {status: 403})
  }
  data.reviewer = u
  return next()
}
