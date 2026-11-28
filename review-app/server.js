// Serves the built app and proxies Sanity so the write token never reaches the browser.
// Run: SANITY_PROJECT_ID=.. SANITY_TOKEN=.. REVIEW_USERS="alice:pass1,bob:pass2" node server.js
import express from 'express'
import path from 'node:path'
import {fileURLToPath} from 'node:url'

const {SANITY_PROJECT_ID: P, SANITY_DATASET: D = 'production', SANITY_TOKEN: T, REVIEW_USERS = '', PORT = 3000, SAMPLE_SIZE = '5'} = process.env
if (!P || !T || !REVIEW_USERS) throw new Error('Set SANITY_PROJECT_ID, SANITY_TOKEN and REVIEW_USERS')
const users = Object.fromEntries(REVIEW_USERS.split(',').filter(Boolean).map((p) => p.trim().split(/:(.*)/s).slice(0, 2)))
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

const LIST = `*[_type == "chapter" && aiBatch.reviewStatus == "unreviewed" && !(_id in path("drafts.**"))]
  | order(aiBatch.generatedAt asc){_id, title, "units": aiBatch.units, "flagged": aiBatch.flagged}`
const FIELDS = '_key, citation, verseNumber, mula, sandhiviccheda, anvaya, translations, analysisMeta, anvayaMeta'
const CH = `*[_id == $id][0]{_id, _rev, title, "hasDraft": count(*[_id == "drafts." + ^._id]) > 0,
  "units": coalesce(verses[coalesce(isGrouped, false) == false]{"kind": "verses", ${FIELDS}}, [])
         + coalesce(groups[]{"kind": "groups", ${FIELDS}}, [])}`

const isAi = (m) => typeof m?.source === 'string' && m.source.startsWith('ai-') && m.reviewStatus === 'unreviewed'
const aiUnits = (d) => d.units.filter((u) => isAi(u.analysisMeta) || isAi(u.anvayaMeta))
const flagsOf = (u) => [...(u.analysisMeta?.qualityFlags || []), ...(u.anvayaMeta?.qualityFlags || [])]

function pick(units, n) {   // flagged units first, then random
  const flagged = units.filter((u) => flagsOf(u).length)
  const rest = units.filter((u) => !flagsOf(u).length)
  for (let i = rest.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [rest[i], rest[j]] = [rest[j], rest[i]] }
  return [...flagged, ...rest].slice(0, n)
}

const app = express()
app.use((req, res, next) => {   // HTTP basic auth: one login per reviewer (name is stored as reviewedBy)
  const [u, p] = Buffer.from((req.headers.authorization || '').split(' ')[1] || '', 'base64').toString().split(/:(.*)/s)
  if (u && users[u] !== undefined && users[u] === p) { req.reviewer = u; return next() }
  res.set('WWW-Authenticate', 'Basic realm="Samhita review"').status(401).send('Login required')
})
const wrap = (fn) => (req, res) => fn(req, res).catch((e) => res.status(500).json({error: e.message}))

app.get('/api/chapters', wrap(async (req, res) => res.json(await sq(LIST))))

app.get('/api/chapters/:id/sample', wrap(async (req, res) => {
  const d = await sq(CH, {id: req.params.id})
  if (!d) return res.status(404).json({error: 'Chapter not found'})
  const units = aiUnits(d)
  res.json({title: d.title, total: units.length, sample: pick(units, Number(SAMPLE_SIZE)).map((u) => ({...u, flags: flagsOf(u)}))})
}))

const decide = (action) => wrap(async (req, res) => {
  const d = await sq(CH, {id: req.params.id})
  if (!d) return res.status(404).json({error: 'Chapter not found'})
  if (d.hasDraft) return res.status(409).json({error: 'This chapter has an open Studio draft. Publish or discard it first.'})
  const now = new Date().toISOString()
  const set = {}, unset = []
  for (const u of aiUnits(d)) {
    const b = `${u.kind}[_key=="${u._key}"]`
    for (const m of ['analysisMeta', 'anvayaMeta']) {
      if (!isAi(u[m])) continue
      if (action === 'approve') {
        set[`${b}.${m}.reviewStatus`] = 'approved'
        set[`${b}.${m}.reviewedBy`] = req.reviewer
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
  Object.assign(set, {'aiBatch.reviewStatus': action === 'approve' ? 'approved' : 'rejected', 'aiBatch.reviewedBy': req.reviewer, 'aiBatch.reviewedAt': now})
  await mutate([
    {patch: {id: d._id, ifRevisionID: d._rev, setIfMissing: {aiBatch: {}}}},
    {patch: {id: d._id, set, ...(unset.length ? {unset} : {})}},
  ])
  res.json({ok: true})
})
app.post('/api/chapters/:id/approve', decide('approve'))
app.post('/api/chapters/:id/reject', decide('reject'))

app.use(express.static(path.join(path.dirname(fileURLToPath(import.meta.url)), 'dist')))
app.listen(PORT, () => console.log(`Review app on :${PORT}`))
