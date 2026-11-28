# Samhita automation – GitHub + Cloudflare version

| Piece | Where it runs | Cost |
|---|---|---|
| Daily AI job (`job/`) | **GitHub Actions** (cron, `.github/workflows/daily.yml`) | free |
| Review website (`review-app/`) | **Cloudflare Pages** + Pages Functions (login, Sanity proxy) | free |
| WhatsApp message | GitHub Action step `job/notify_whatsapp.py` (replaces n8n) | needs an Evolution API server (see below) |

The old Docker/n8n files are kept as an alternative; you don't need them for this setup.

## 1. Push to GitHub
Create a repo and push this folder (`.env` is git-ignored; never commit secrets).
Public repo = unlimited free Actions minutes. Private repo = 2,000 min/month, and a run that waits on
Gemini's 5 requests/minute can take hours, so use a public repo or set `MAX_CHAPTERS_PER_RUN`.

## 2. GitHub Actions (daily job)
Repo → Settings → Secrets and variables → Actions.

**Secrets:** `SANITY_PROJECT_ID`, `SANITY_TOKEN`, `GEMINI_API_KEYS`, `DEEPSEEK_API_KEYS`
(WhatsApp only: `EVOLUTION_APIKEY`)

**Variables (optional, defaults in the workflow):** `SANITY_DATASET`, `PROVIDERS`, `GEMINI_MODEL`, `GEMINI_RPM`,
`BATCH_SIZE`, `TRANSLATION_LANGS`, `CHAPTER_FILTER`, `MAX_CHAPTERS_PER_RUN`
(WhatsApp only: `EVOLUTION_URL`, `EVOLUTION_INSTANCE`, `REVIEWER_NUMBERS` e.g. `919999999999,918888888888`, `APP_URL`)

Then Actions tab → "Samhita daily AI job" → **Run workflow** once to test. After that it runs daily at 09:00 UTC.
Progress is cached between runs, so a quota stop resumes the next day.
Note: GitHub pauses scheduled workflows after 60 days without repo activity; re-enable with one click.

## 3. Cloudflare Pages (review website)
Dashboard → Workers & Pages → Create → Pages → Connect to Git → pick the repo, then:
- Root directory: `review-app`
- Build command: `npm run build`
- Build output directory: `dist`

Do NOT add a `wrangler.toml` to the repo: it locks the dashboard's variables.
After the first deploy: Settings → Variables and secrets (Production) → add
`SANITY_PROJECT_ID` (Text), `SANITY_TOKEN` (Secret) and `REVIEW_USERS` (Text), e.g. `alice:pass1,bob:pass2`
(letters/digits only, no spaces, no commas inside passwords). Optional: `SANITY_DATASET`, `SAMPLE_SIZE`.
Redeploy. Opening the site shows a browser login popup; the username is saved as `reviewedBy`.
If the page says "Setup problem: REVIEW_USERS is not set", the variable did not reach the deployment.
Your site is `https://<project>.pages.dev` - set that as `APP_URL`.

## 4. WhatsApp (Evolution API)
Evolution API keeps a live WhatsApp Web session, so it must run on a normal server/VPS (it cannot run on
GitHub or Cloudflare). If you already have it running, just set the variables in step 2.
Don't want a server at all? Run the job without `--no-notify` and set the SMTP_* / REVIEWERS secrets to get
the review link by email instead (the script already supports that).
If you'd rather keep n8n, set `N8N_WEBHOOK_URL` / `N8N_WEBHOOK_SECRET` secrets and import `n8n/samhita_whatsapp_review.json`.

## 5. Sanity schema
Add the `aiBatch` field to `chapter` as before.
