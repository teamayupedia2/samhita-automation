// Same API as the old Express server.js, as a Cloudflare Pages Function.
// Variables (Pages > Settings > Variables and secrets): SANITY_PROJECT_ID, SANITY_TOKEN, REVIEW_USERS
// Optional: SANITY_DATASET (default production), SAMPLE_SIZE (default 5)

const json = (body, status = 200) =>
  new Response(JSON.stringify(body), {status, headers: {'Content-Type': 'application/json'}})

const LIST = `*[_type == "chapter" && aiBatch.reviewStatus == "unreviewed" && !(_id in path("drafts.**"))]
  | order(aiBatch.generatedAt asc){_id, title, "units": aiBatch.units, "flagged": aiBatch.flagged}`
const FIELDS = '_key, citation, verseNumber, mula, sandhiviccheda, anvaya, translations, analysisMeta, anvayaMeta'
const CH = `*[_id == $id][0]{_id, _rev, title, "hasDraft": count(*[_id == "drafts." + ^._id]) > 0,
  "units": coalesce(verses[coalesce(isGrouped, false) == false]{"kind": "verses", ${FIELDS}}, [])
         + coalesce(groups[]{"kind": "groups", ${FIELDS}}, [])}`

const isAi = (m) => typeof m?.source === 'string' && m.source.startsWith('ai-') && m.reviewStatus === 'unreviewed'
const aiUnits = (d) => d.units.filter((u) => isAi(u.analysisMeta) || isAi(u.anvayaMeta))
const flagsOf = (u) => [...(u.analysisMeta?.qualityFlags || []), ...(u.anvayaMeta?.qualityFlags || [])]

function pick(units, n) { // flagged units first, then random
  const flagged = units.filter((u) => flagsOf(u).length)
  const rest = units.filter((u) => !flagsOf(u).length)
  for (let i = rest.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [rest[i], rest[j]] = [rest[j], rest[i]] }
  return [...flagged, ...rest].slice(0, n)
}

export async function onRequest({request, env, data}) {
  const P = env.SANITY_PROJECT_ID, T = env.SANITY_TOKEN, D = env.SANITY_DATASET || 'production'
  const base = `https://${P}.api.sanity.io/v2024-01-01`
  const sq = async (query, params = {}) => {
    const qs = new URLSearchParams({query})
    for (const [k, v] of Object.entries(params)) qs.set(`$${k}`, JSON.stringify(v))
    const r = await fetch(`${base}/data/query/${D}?${qs}`, {headers: {Authorization: `Bearer ${T}`}})
    if (!r.ok) throw new Error(`Sanity ${r.status}: ${await r.text()}`)
    return (await r.json()).result
  }
  const mutate = async (mutations) => {
    const r = await fetch(`${base}/data/mutate/${D}`, {
      method: 'POST', headers: {Authorization: `Bearer ${T}`, 'Content-Type': 'application/json'}, body: JSON.stringify({mutations}),
    })
    if (!r.ok) throw new Error(`Sanity ${r.status}: ${await r.text()}`)
  }

  const decide = async (id, action) => {
    const d = await sq(CH, {id})
    if (!d) return json({error: 'Chapter not found'}, 404)
    if (d.hasDraft) return json({error: 'This chapter has an open Studio draft. Publish or discard it first.'}, 409)
    const now = new Date().toISOString()
    const set = {}, unset = []
    for (const u of aiUnits(d)) {
      const b = `${u.kind}[_key=="${u._key}"]`
      for (const m of ['analysisMeta', 'anvayaMeta']) {
        if (!isAi(u[m])) continue
        if (action === 'approve') {
          set[`${b}.${m}.reviewStatus`] = 'approved'
          set[`${b}.${m}.reviewedBy`] = data.reviewer
          set[`${b}.${m}.reviewedAt`] = now
          set[`${b}.${m}.qualityFlags`] = [...(u[m].qualityFlags || []), 'sample-approved']
        } else {
          unset.push(`${b}.${m}`, `${b}.${m === 'analysisMeta' ? 'sandhiviccheda' : 'anvaya'}`)
        }
      }
      if (action === 'reject') {
        const all = u.translations || []
        const keep = all.filter((t) => !String(t.author || '').startsWith('AI ('))
        if (keep.length !== all.length) set[`${b}.translations`] = keep
      }
    }
    Object.assign(set, {'aiBatch.reviewStatus': action === 'approve' ? 'approved' : 'rejected', 'aiBatch.reviewedBy': data.reviewer, 'aiBatch.reviewedAt': now})
    await mutate([
      {patch: {id: d._id, ifRevisionID: d._rev, setIfMissing: {aiBatch: {}}}},
      {patch: {id: d._id, set, ...(unset.length ? {unset} : {})}},
    ])
    return json({ok: true})
  }

  try {
    const path = new URL(request.url).pathname.replace(/\/+$/, '')
    if (!P || !T) throw new Error('Set SANITY_PROJECT_ID and SANITY_TOKEN in Cloudflare Pages settings')
    let m
    if (request.method === 'GET' && path === '/api/chapters') return json(await sq(LIST))
    if (request.method === 'GET' && (m = path.match(/^\/api\/chapters\/([^/]+)\/sample$/))) {
      const d = await sq(CH, {id: decodeURIComponent(m[1])})
      if (!d) return json({error: 'Chapter not found'}, 404)
      const units = aiUnits(d)
      return json({title: d.title, total: units.length, sample: pick(units, Number(env.SAMPLE_SIZE || 5)).map((u) => ({...u, flags: flagsOf(u)}))})
    }
    if (request.method === 'POST' && (m = path.match(/^\/api\/chapters\/([^/]+)\/(approve|reject)$/)))
      return await decide(decodeURIComponent(m[1]), m[2])
    return json({error: 'Not found'}, 404)
  } catch (e) {
    return json({error: e.message}, 500)
  }
}
