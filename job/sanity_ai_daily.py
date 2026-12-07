#!/usr/bin/env python3
"""
sanity_ai_daily.py - daily job for the Samhita Sanity dataset.

For each chapter that still has verses/groups with an empty `sandhiviccheda`
or `anvaya`, it asks Gemini (then DeepSeek as fallback) for sandhi-viccheda,
anvaya and a translation, then writes the result into the LIVE (published)
fields with reviewStatus = "unreviewed". It keeps going chapter after chapter
until the daily quota of every key is used up (or --max-chapters is reached),
then emails the reviewers the next N chapters to check (default 1).

SAFE BY DESIGN
  * Only EMPTY fields are filled. Existing text is never overwritten.
  * A chapter is written only when ALL its units are done (partial work is
    cached in .ai_cache/ and resumed next run).
  * Chapters that have an open Studio draft are skipped (avoids clobbering).
  * Writes use ifRevisionID, so a concurrent edit makes the write fail instead
    of being silently overwritten.

COMMANDS
  python sanity_ai_daily.py --plan            # how many chapters fit today?
  python sanity_ai_daily.py --run             # generate + notify
  python sanity_ai_daily.py --run --max-chapters 5 --review-chapters 2
  python sanity_ai_daily.py --run --no-notify   # WhatsApp/n8n sends the review message
  python sanity_ai_daily.py --notify-only

ENV (see CONFIG below)
  SANITY_PROJECT_ID  SANITY_DATASET  SANITY_TOKEN (editor token)
  GEMINI_API_KEYS=k1,k2   DEEPSEEK_API_KEYS=k1,k2   PROVIDERS=gemini,deepseek
  GEMINI_MODEL  DEEPSEEK_MODEL  GEMINI_RPM  GEMINI_RPD  DEEPSEEK_RPM
  BATCH_SIZE=8  TRANSLATION_LANGS=English,Hindi  CHAPTER_FILTER='samhitaCode=="CS"'
  STUDIO_URL  REVIEWERS=a@x.com,b@y.com  SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASS MAIL_FROM
  REVIEW_CHAPTERS_PER_DAY=1   MAX_CHAPTERS_PER_RUN=0 (0 = as many as quota allows)
"""
import argparse
import json
import math
import os
import re
import smtplib
import sys
import time
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

import requests

def _load_settings_file():
    """job/settings.env (NAME=value lines) fills in anything not already set in the environment."""
    f = Path(os.environ.get("SETTINGS_FILE") or Path(__file__).with_name("settings.env"))
    if not f.is_file():
        return
    for line in f.read_text("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip("\"'")
        if k and not os.environ.get(k):            # real environment variables (secrets) win
            os.environ[k] = v


_load_settings_file()


def E(name, default=None):
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def _split(v):
    return [x.strip() for x in (v or "").split(",") if x.strip()]


# ------------------------------------------------------------------ CONFIG
PROJECT = E("SANITY_PROJECT_ID")
DATASET = E("SANITY_DATASET", "production")
TOKEN = E("SANITY_TOKEN")
API_VER = "2024-01-01"
STUDIO_URL = E("STUDIO_URL", "").rstrip("/")
EXTRA_FILTER = E("CHAPTER_FILTER", "")          # extra GROQ condition, e.g. samhitaCode == "CS"
BATCH = int(E("BATCH_SIZE", "8"))                # verses per AI request (bigger = more chapters/day)
LANGS = _split(E("TRANSLATION_LANGS", "English"))
PROVIDERS = _split(E("PROVIDERS", "gemini,deepseek"))
KEYS = {"gemini": _split(E("GEMINI_API_KEYS")), "deepseek": _split(E("DEEPSEEK_API_KEYS"))}
MODELS = {"gemini": E("GEMINI_MODEL", "gemini-3.8-flash"), "deepseek": E("DEEPSEEK_MODEL", "deepseek-chat")}
# Models tried in this order on the SAME key before moving to the next key (quota is per model).
MODEL_CHAIN = {"gemini": [MODELS["gemini"]] + [m for m in _split(E("GEMINI_FALLBACK_MODELS")) if m != MODELS["gemini"]],
               "deepseek": [MODELS["deepseek"]]}
RPM = {"gemini": int(E("GEMINI_RPM", "5")), "deepseek": int(E("DEEPSEEK_RPM", "30"))}
GEMINI_RPD = int(E("GEMINI_RPD", "0"))           # per key/project, from AI Studio > Rate limit
CACHE = Path(E("CACHE_DIR", ".ai_cache"))
WRITE_CHUNK = int(E("WRITE_CHUNK_UNITS", "100"))      # units per Sanity write (Sanity rejects bodies > 4 MB)
# REDO_SOURCE=ayureader -> ALSO regenerate (overwrite) translations whose author, and sandhi/anvaya whose
# meta.source, contain this text (case-insensitive). Empty = normal mode (only empty fields are filled).
REDO = re.sub(r"[^a-z0-9 _.-]", "", (E("REDO_SOURCE", "") or "").lower()).strip()

# Thresholds calibrated on the 20 hand-verified verses (sandhi 0.98-1.06, anvaya 0.94-1.13).
SANDHI_RATIO = (0.90, 1.20)
ANVAYA_RATIO = (0.80, 1.30)


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ SANITY
def _api():
    return f"https://{PROJECT}.api.sanity.io/v{API_VER}"


def _auth():
    return {"Authorization": f"Bearer {TOKEN}"}


def groq(query, params=None):
    q = {"query": query}
    for k, v in (params or {}).items():
        q[f"${k}"] = json.dumps(v)
    r = requests.get(f"{_api()}/data/query/{DATASET}", params=q, headers=_auth(), timeout=60)
    r.raise_for_status()
    return r.json()["result"]


def mutate(mutations):
    r = requests.post(f"{_api()}/data/mutate/{DATASET}", headers=_auth(),
                      json={"mutations": mutations}, timeout=300)
    if r.status_code >= 400:
        raise RuntimeError(f"Sanity mutate {r.status_code}: {r.text[:400]}")


EMPTY = '(!defined({f}) || {f} == "")'
_NEED = 'defined(mula) && mula != "" && (' + EMPTY.format(f="sandhiviccheda") + " || " + EMPTY.format(f="anvaya") + ")"
if REDO:
    _NEED = ('defined(mula) && mula != "" && ((' + EMPTY.format(f="sandhiviccheda") + " || " + EMPTY.format(f="anvaya") + ")"
             + f' || count(translations[lower(author) match "*{REDO}*"]) > 0'
             + f' || lower(analysisMeta.source) match "*{REDO}*" || lower(anvayaMeta.source) match "*{REDO}*")')
PENDING_Q = f"""*[_type == "chapter" && !(_id in path("drafts.**")) {('&& (' + EXTRA_FILTER + ')') if EXTRA_FILTER else ''}]
 {{_id, title, samhitaCode, sthana, chapter,
   "units": count(verses[coalesce(isGrouped, false) == false && {_NEED}]) + count(groups[{_NEED}])}}
 [units > 0] | order(samhitaCode asc, sthana asc, chapter asc)"""

_UNIT_FIELDS = "mula, sandhiviccheda, anvaya, analysisMeta{source}, anvayaMeta{source}, translations[]{_key, language, author}"
CHAPTER_Q = f"""*[_id == $id][0]{{_id, _rev, title,
 "hasDraft": count(*[_id == "drafts." + ^._id]) > 0,
 verses[]{{_key, citation, verseNumber, isGrouped, {_UNIT_FIELDS}}},
 groups[]{{_key, citation, {_UNIT_FIELDS}}}}}"""


def _is_redo_src(text):
    return bool(REDO) and REDO in (text or "").lower()


def redo_translation(t):
    return _is_redo_src(t.get("author"))


def redo_sandhi(u):
    return _is_redo_src((u.get("analysisMeta") or {}).get("source"))


def redo_anvaya(u):
    return _is_redo_src((u.get("anvayaMeta") or {}).get("source"))


def needs(u):
    if not (u.get("mula") or "").strip():
        return False
    if not ((u.get("sandhiviccheda") or "").strip() and (u.get("anvaya") or "").strip()):
        return True
    return bool(REDO) and (redo_sandhi(u) or redo_anvaya(u) or any(redo_translation(t) for t in (u.get("translations") or [])))


# ------------------------------------------------------------------ PROMPT
SYSTEM = """You are an expert in Sanskrit grammar and the Ayurvedic Samhitas (Charaka, Sushruta, Ashtanga Hridaya, etc.).
For every verse you receive (Devanagari), return:
  sandhiviccheda - the verse with sandhi undone. Words separated by single spaces, compound members joined by a hyphen.
    Restore the underlying letters: visarga (सः not स), final म् for anusvara (देहम् not देहं), avagraha (अ), undo
    consonant/vowel sandhi. Keep the SAME line breaks as the input verse. Keep the closing danda marks (।, ॥).
  anvaya - prose order. Rejoin compounds (no hyphens). Subordinate/relative clause (यत्र, यथा, यः) first, then the
    main clause; inside a clause: subject with its modifiers, other karakas, predicate, verb last. Words not in the
    verse that are needed to complete the sense go in round brackets, e.g. (भवति), (पुरुषेण). End with ।
  translations - an object with one entry per requested language, a faithful sentence or two, no commentary.
  uncertain - true if you are unsure about the split, a compound, or the reading; otherwise false.
Never invent words that are not in the verse (except bracketed supplied words in the anvaya).
Return ONLY JSON: {"results":[{"key":"...","sandhiviccheda":"...","anvaya":"...","translations":{"English":"..."},"uncertain":false}]}

Examples (verified by a scholar):
mula: आयुः कामयमानेन धर्मार्थसुखसाधनम् ।\\nआयुर्वेदोपदेशेषु विधेयः परमादरः ॥
sandhiviccheda: आयुः कामयमानेन धर्म-अर्थ-सुख-साधनम्\\nआयुः-वेद-उपदेशेषु विधेयः परम-आदरः ॥
anvaya: धर्मार्थसुखसाधनम् आयुः कामयमानेन (पुरुषेण) आयुर्वेदोपदेशेषु परमादरः विधेयः।

mula: आयुर्हिताहितं व्याधेर्निदानं शमनं तथा ।\\nविद्यते यत्र विद्वद्भिः स आयुर्वेद उच्यते ॥
sandhiviccheda: आयुः हित-अहितम् व्याधेः निदानम् शमनम् तथा\\nविद्यते यत्र विद्वद्भिः सः आयुः-वेदः उच्यते ॥
anvaya: यत्र आयुः हिताहितम् तथा व्याधेः निदानम् शमनम् विद्यते, सः विद्वद्भिः आयुर्वेदः उच्यते।"""


# ------------------------------------------------------------------ VALIDATION
def _norm(s):
    return re.sub(r"[\s\-()\u0964\u0965|,;:.\d]", "", s or "")


def _outside_brackets(s):
    return re.sub(r"\([^)]*\)", "", s or "")


def quality_flags(mula, sandhi, anvaya, uncertain):
    f = []
    if re.search(r"[A-Za-z]", sandhi + _outside_brackets(anvaya)):
        f.append("latin-chars")
    m = len(_norm(mula)) or 1
    r = len(_norm(sandhi)) / m
    if not SANDHI_RATIO[0] <= r <= SANDHI_RATIO[1]:
        f.append("sandhi-length")
    r = len(_norm(_outside_brackets(anvaya))) / m
    if not ANVAYA_RATIO[0] <= r <= ANVAYA_RATIO[1]:
        f.append("anvaya-length")
    if sandhi.count("\n") < (mula or "").strip().count("\n"):   # fewer lines than the verse = suspicious
        f.append("line-count")
    if uncertain:
        f.append("ai-uncertain")
    return f


def parse_validate(data, ids_to_mula):
    """data: parsed JSON from the model. Raises ValueError if unusable."""
    rows = {r.get("key"): r for r in (data.get("results") or []) if isinstance(r, dict)}
    out = {}
    for key, mula in ids_to_mula.items():
        r = rows.get(key)
        if not r:
            raise ValueError(f"missing result for {key}")
        sandhi = (r.get("sandhiviccheda") or "").replace("\\n", "\n").strip()
        anvaya = (r.get("anvaya") or "").replace("\\n", "\n").strip()
        if not sandhi or not anvaya:
            raise ValueError(f"empty sandhi/anvaya for {key}")
        tr = r.get("translations") if isinstance(r.get("translations"), dict) else {}
        out[key] = {
            "sandhiviccheda": sandhi,
            "anvaya": anvaya,
            "translations": {k: str(v).strip() for k, v in tr.items() if str(v).strip()},
            "flags": quality_flags(mula, sandhi, anvaya, bool(r.get("uncertain"))),
        }
    return out


# ------------------------------------------------------------------ AI PROVIDERS
class KeyDead(Exception):
    """Key is out of daily quota / invalid / no balance: stop using it this run."""


class ModelDead(KeyDead):
    """This model is unusable on this key right now: try the next model.
    cooldown=None -> for the rest of this run (daily quota / not found); seconds -> temporary (overload, timeout)."""

    def __init__(self, msg, cooldown=None, everyone=False):
        super().__init__(msg)
        self.cooldown, self.everyone = cooldown, everyone   # everyone=True: overloaded for all keys, not just this one


class ModelNotFound(ModelDead):
    """Model id does not exist / retired."""


class FatalConfig(Exception):
    """Wrong model name / endpoint: retrying every chapter is pointless, stop the run."""


class Exhausted(Exception):
    """Every key of every provider is used up."""


def klabel(provider, key):
    """'gemini key 2/5' - which key a log line is about (never prints the key itself)."""
    ks = KEYS.get(provider, [])
    return f"{provider} key {ks.index(key) + 1}/{len(ks)}" if key in ks else provider


CUR = {}        # active task: system prompt, answer parser, payload builder (set in the __main__ section below)

STATS = {}      # (provider, key number, model) -> [ok, failed]


def _stat(provider, key, model, ok):
    ks = KEYS.get(provider, [])
    n = ks.index(key) + 1 if key in ks else 0
    STATS.setdefault((provider, n, model), [0, 0])[0 if ok else 1] += 1


def print_stats():
    if not STATS:
        log("summary: no AI request succeeded or failed (nothing was attempted)")
        return
    log("summary of AI requests this run (ok / failed):")
    for (prov, n, model), (ok, bad) in sorted(STATS.items()):
        log(f"   {prov} key {n}  {model:<24} ok {ok:>3}   failed {bad:>3}")


COOLDOWN = int(E("OVERLOAD_COOLDOWN_SECONDS", "60"))   # how long an overloaded model is skipped before retrying


class Pool:
    def __init__(self):
        self.dead, self.last, self.rr = set(), {}, {p: 0 for p in PROVIDERS}
        self.model_cool, self.waited, self.fails = {}, 0.0, {}   # fails: consecutive overloads per (provider, model)
        self.dead_models, self.notfound = {}, set()   # (provider, key, model) -> unusable until time / (provider, model)

    def next(self, provider):
        keys = [k for k in KEYS.get(provider, []) if (provider, k) not in self.dead]
        if not keys:
            return None
        k = keys[self.rr[provider] % len(keys)]
        self.rr[provider] += 1
        return k

    def order(self, provider):
        """Live keys, rotated by one each call so work is spread over all keys."""
        keys = [k for k in KEYS.get(provider, []) if (provider, k) not in self.dead]
        if not keys:
            return []
        i = self.rr[provider] % len(keys)
        self.rr[provider] += 1
        return keys[i:] + keys[:i]

    def pace(self, provider, key):
        wait = self.last.get(key, 0) + 60.0 / max(RPM[provider], 1) - time.time()
        if wait > 0:
            time.sleep(wait)
        self.last[key] = time.time()


POOL = Pool()


NO_THINKING = set()      # models that rejected the thinking setting: retried without it


def _post_gemini(key, system, user, model=None):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model or MODELS['gemini']}:generateContent"
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    level = E("GEMINI_THINKING_LEVEL")          # optional: minimal|low|medium|high (faster/cheaper when "low")
    if level and (model or MODELS["gemini"]) not in NO_THINKING:
        body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": level}
    return requests.post(url, headers={"x-goog-api-key": key}, json=body, timeout=int(E("GEMINI_TIMEOUT", "240")))


def _post_deepseek(key, system, user, model=None):
    body = {
        "model": model or MODELS["deepseek"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_object"},
        "temperature": 0.2,
    }
    return requests.post("https://api.deepseek.com/chat/completions",
                         headers={"Authorization": f"Bearer {key}"}, json=body, timeout=240)


def _extract(provider, j):
    if provider == "gemini":
        text = j["candidates"][0]["content"]["parts"][0]["text"]
    else:
        text = j["choices"][0]["message"]["content"]
    return json.loads(re.sub(r"^```(?:json)?|```$", "", text.strip()).strip())


def request_json(provider, key, user, model=None):
    model = model or MODELS[provider]
    post = _post_gemini if provider == "gemini" else _post_deepseek
    who = f"{klabel(provider, key)} / {model}"
    timeouts = hits5xx = 0
    for attempt in range(3):
        POOL.pace(provider, key)
        try:
            r = post(key, CUR["system"], user, model)
        except requests.exceptions.RequestException as e:      # timeout / connection reset
            timeouts += 1
            log(f"{who}: {type(e).__name__} (no answer in {E('GEMINI_TIMEOUT', '240')}s), attempt {attempt + 1}/3")
            if timeouts >= 2:
                raise ModelDead("timing out", cooldown=COOLDOWN, everyone=True)
            time.sleep(5)
            continue
        if r.status_code == 200:
            return _extract(provider, r.json())
        low = r.text.lower()
        brief = ' '.join(r.text.split())
        if r.status_code == 400 and provider == "gemini" and "thinking" in low and model not in NO_THINKING:
            NO_THINKING.add(model)
            log(f"{who}: does not accept GEMINI_THINKING_LEVEL; retrying without it")
            continue
        if r.status_code == 404:
            raise ModelNotFound(f"not found/retired. {brief[:160]}")
        if r.status_code in (401, 402, 403):
            raise KeyDead(f"HTTP {r.status_code}: {r.text[:150]}")
        if r.status_code == 429 and ("perday" in low or "per day" in low):
            raise ModelDead(f"daily quota used: {brief[:240]}")
        if r.status_code in (500, 502, 503, 504):               # Google-side overload: do not hammer it
            hits5xx += 1
            log(f"{who}: HTTP {r.status_code} Google overloaded (try {hits5xx}/2)")
            if hits5xx >= 2:
                raise ModelDead("overloaded (HTTP %d)" % r.status_code, cooldown=COOLDOWN, everyone=True)
            time.sleep(5)
            continue
        if r.status_code == 429:                                # per-minute limit: wait and retry
            log(f"{who}: HTTP 429 per-minute limit (attempt {attempt + 1}/3): {brief[:160]}")
            time.sleep(min(60, 15 * 2 ** attempt))
            continue
        raise RuntimeError(f"{who}: HTTP {r.status_code}: {r.text[:300]}")
    raise ModelDead("persistently rate-limited", cooldown=COOLDOWN)


FOREVER = 10 ** 9
MAX_BAD = int(E("MAX_BAD_OUTPUTS", "6"))            # unusable AI answers tolerated per batch
MAX_WAIT = int(E("OVERLOAD_WAIT_MINUTES", "30")) * 60     # total time per run to wait out temporary overload


def _unusable_for(provider, key, model):
    """Seconds until this model works again on this key (FOREVER = for the rest of the run)."""
    return max(POOL.dead_models.get((provider, key, model), 0), POOL.model_cool.get((provider, model), 0)) - time.time()


def generate(batch):
    """batch: list of (id, mula). Returns (provider, {id: result}).
    Per key: tries each model of MODEL_CHAIN before moving to the next key. If everything is only
    TEMPORARILY unavailable (overload / per-minute limits) it waits and retries instead of giving up."""
    payload = CUR["payload"](batch)
    ids = dict(batch)
    bad = 0
    while True:
        soonest = None
        for provider in PROVIDERS:
            chain = MODEL_CHAIN[provider]
            bad_output = False
            for key in POOL.order(provider):
                for model in chain:
                    if _unusable_for(provider, key, model) > 0:
                        continue
                    t0 = time.time()
                    try:
                        res = CUR["parse"](request_json(provider, key, payload, model), ids)
                        for r in res.values():
                            r["model"] = model
                        _stat(provider, key, model, True)
                        POOL.fails[(provider, model)] = 0
                        log(f"OK  {klabel(provider, key)} / {model}: {len(batch)} verses in {time.time() - t0:.0f}s")
                        return provider, res
                    except ModelDead as e:
                        _stat(provider, key, model, False)
                        log(f"--  {klabel(provider, key)} / {model} skipped: {e}")
                        if e.cooldown:                          # back off: 1x, 2x, 4x ... up to 15 min while it keeps failing
                            n = POOL.fails[(provider, model)] = POOL.fails.get((provider, model), 0) + 1
                            until = time.time() + min(e.cooldown * 2 ** (n - 1), 900)
                        else:
                            until = time.time() + FOREVER
                        POOL.dead_models[(provider, key, model)] = until
                        if e.everyone and len(chain) > 1:      # overloaded for all keys: let the next model take over
                            POOL.model_cool[(provider, model)] = until
                        if isinstance(e, ModelNotFound):
                            POOL.notfound.add((provider, model))
                            if all((provider, m) in POOL.notfound for m in chain):
                                raise FatalConfig(f"None of the {provider} models exist: {chain}. Set "
                                                  f"{provider.upper()}_MODEL / {provider.upper()}_FALLBACK_MODELS to current model ids.")
                    except KeyDead as e:
                        _stat(provider, key, model, False)
                        log(f"XX  {klabel(provider, key)} retired for this run: {e}")
                        POOL.dead.add((provider, key))
                        break
                    except (ValueError, KeyError, IndexError, json.JSONDecodeError) as e:
                        # model answered, but the JSON was broken/incomplete: try again elsewhere, do not abort
                        _stat(provider, key, model, False)
                        bad += 1
                        log(f"??  {klabel(provider, key)} / {model} unusable answer ({' '.join(str(e).split())[:90]}); "
                            f"retrying elsewhere ({bad}/{MAX_BAD})")
                        if bad >= MAX_BAD:
                            raise RuntimeError(f"AI gave unusable output {bad} times for one batch; chapter skipped for now")
                else:
                    waits = [_unusable_for(provider, key, m) for m in chain]
                    temp = [w for w in waits if w < FOREVER / 2]
                    if temp:                                    # only temporarily unavailable: keep the key
                        soonest = min(temp + ([soonest] if soonest is not None else []))
                    else:
                        log(f"XX  {klabel(provider, key)} retired for this run: every model is used up on it")
                        POOL.dead.add((provider, key))
                if bad_output:
                    break
        if soonest is not None and POOL.waited < MAX_WAIT:
            wait = min(max(soonest, 5), 120)
            POOL.waited += wait
            log(f"all keys/models temporarily overloaded; waiting {int(wait)}s "
                f"({int(POOL.waited / 60)}/{MAX_WAIT // 60} min of waiting used)")
            time.sleep(wait)
            continue
        raise Exhausted()


# ------------------------------------------------------------------ CHAPTER WORK
def _cache_path(cid):
    CACHE.mkdir(exist_ok=True)
    return CACHE / (re.sub(r"[^\w.-]", "_", cid) + ".json")


def build_mutations(ch, units, results, rev=None, batch_meta=None):
    """Fill EMPTY fields (and, in REDO mode, overwrite fields from REDO_SOURCE).
    units: [(id, kind, unit)], results: {id: result}. rev: _rev for ifRevisionID (first write only)."""
    now = datetime.now(timezone.utc).isoformat()
    cid, ensure, sets, inserts = ch["_id"], {}, {}, []
    flagged = 0
    for uid, kind, u in units:
        r = results[uid]
        base = f'{kind}[_key=="{u["_key"]}"]'
        if r["flags"]:
            flagged += 1
        meta = {"source": f"ai-{r['provider']}", "modelVersion": r.get("model") or MODELS[r["provider"]],
                "reviewStatus": "unreviewed", "importedAt": now, "qualityFlags": r["flags"]}
        if not (u.get("sandhiviccheda") or "").strip() or redo_sandhi(u):
            ensure[f"{base}.analysisMeta"] = {}
            sets[f"{base}.sandhiviccheda"] = r["sandhiviccheda"]
            for k, v in meta.items():
                sets[f"{base}.analysisMeta.{k}"] = v
        if not (u.get("anvaya") or "").strip() or redo_anvaya(u):
            ensure[f"{base}.anvayaMeta"] = {}
            sets[f"{base}.anvaya"] = r["anvaya"]
            for k, v in meta.items():
                if k != "modelVersion":
                    sets[f"{base}.anvayaMeta.{k}"] = v
        existing = u.get("translations") or []
        have = {t.get("language") for t in existing}
        for t in existing:                                   # REDO: overwrite the scraped translation in place
            lang = t.get("language")
            if redo_translation(t) and lang in LANGS and r["translations"].get(lang) and t.get("_key"):
                tb = f'{base}.translations[_key=="{t["_key"]}"]'
                sets[f"{tb}.text"] = r["translations"][lang]
                sets[f"{tb}.author"] = f"AI ({r['provider']})"
        items = [{"_key": uuid.uuid4().hex[:12], "_type": "translation", "language": lang,
                  "author": f"AI ({r['provider']})", "text": txt}
                 for lang, txt in r["translations"].items() if lang in LANGS and lang not in have]
        if items:
            ensure[f"{base}.translations"] = []
            inserts.append({"patch": {"id": cid, "insert": {"after": f"{base}.translations[-1]", "items": items}}})
    muts = []
    first = {"id": cid, "ifRevisionID": rev} if rev else {"id": cid}   # revision check only on the first write
    if ensure:
        muts.append({"patch": {**first, "setIfMissing": ensure}})
        if sets:
            muts.append({"patch": {"id": cid, "set": sets}})
    elif sets:
        muts.append({"patch": {**first, "set": sets}})
    muts += inserts
    if batch_meta:
        muts.append({"patch": {"id": cid, "set": {"aiBatch": batch_meta}}})
    return muts, flagged


def write_chapter(ch, units, results):
    """Write in chunks of WRITE_CHUNK units: one huge mutation (1000+ verses) exceeds Sanity's 4 MB limit.
    Already-written units stop matching `needs`, so a failed chunk is simply retried next run."""
    now = datetime.now(timezone.utc).isoformat()
    total_flagged = sum(1 for uid, _, _ in units if results[uid]["flags"])
    providers = sorted({results[uid]["provider"] for uid, _, _ in units})
    batch_meta = {"generatedAt": now, "units": len(units), "flagged": total_flagged,
                  "provider": ",".join(providers), "reviewStatus": "unreviewed"}
    chunks = [units[i:i + WRITE_CHUNK] for i in range(0, len(units), WRITE_CHUNK)]
    for n, part in enumerate(chunks, 1):
        last = n == len(chunks)
        muts, _ = build_mutations(ch, part, results, rev=ch["_rev"] if n == 1 else None,
                                  batch_meta=batch_meta if last else None)
        mutate(muts)
        log(f"  wrote part {n}/{len(chunks)} ({len(part)} units)")
    return total_flagged


def run_chapter(cid):
    ch = groq(CHAPTER_Q, {"id": cid})
    if ch.get("hasDraft"):
        log(f"skip {ch['title']}: open Studio draft")
        return None
    units = [(f"verses:{v['_key']}", "verses", v) for v in (ch.get("verses") or [])
             if not v.get("isGrouped") and needs(v)]
    units += [(f"groups:{g['_key']}", "groups", g) for g in (ch.get("groups") or []) if needs(g)]
    cp = _cache_path(cid + (".redo" if REDO else ""))
    cache = json.loads(cp.read_text("utf-8")) if cp.exists() else {}
    todo = [x for x in units if x[0] not in cache]
    log(f"{ch['title']}: {len(units)} units, {len(todo)} to generate")
    for i in range(0, len(todo), BATCH):
        part = todo[i:i + BATCH]
        provider, res = generate([(uid, u["mula"]) for uid, _, u in part])
        for uid, r in res.items():
            r["provider"] = provider
            cache[uid] = r
        cp.write_text(json.dumps(cache, ensure_ascii=False), "utf-8")   # survive quota stops
    flagged = write_chapter(ch, units, cache)
    cp.unlink(missing_ok=True)
    log(f"  written live: {len(units)} units, {flagged} flagged")
    return {"id": cid, "title": ch["title"], "units": len(units), "flagged": flagged}


# ------------------------------------------------------------------ TEEKA (commentary) TRANSLATION
# Verse/group -> teekas[] -> translations[]. Field names are auto-detected; override with the env vars below
# (run `python job/sanity_ai_daily.py --teeka-inspect` to see the real field names).
TEEKA_ARRAY = E("TEEKA_ARRAY", "teekas")
TEEKA_TRANS_FIELD = E("TEEKA_TRANS_FIELD", "translations")
TEEKA_TEXT_FIELD = E("TEEKA_TEXT_FIELD", "")          # empty = auto: longest Devanagari text field
TEEKA_BATCH = int(E("TEEKA_BATCH", "3"))              # max teekas per AI request
TEEKA_BATCH_CHARS = int(E("TEEKA_BATCH_CHARS", "3500"))  # ...and max Devanagari characters per request
_DEVA = re.compile(r"[\u0900-\u097F]")
_SKIP_FIELD = re.compile(r"vivechan|note|name|author|iast|roman|translit|translation", re.I)

TEEKA_SYSTEM = """You are an expert in Sanskrit and in Ayurvedic commentary literature (teekas) on the Samhitas.
You receive Sanskrit commentary passages (Devanagari). Each comes with the mula (root verse) it comments on, for context only.
For every passage return a faithful translation into each requested language:
  - Translate the WHOLE commentary text, sentence by sentence. Do not summarise, shorten, explain or add anything.
  - Keep quoted words of the mula recognisable (give their meaning in the translation, keep the Sanskrit in brackets
    only when it is a technical term that has no clear equivalent, e.g. vata (वात), ojas).
  - Keep the commentator's structure: statements such as "iti", "athava", "tatha" become natural connectives.
  - English: clear scholarly English. Hindi: clear, standard Hindi in Devanagari (not Hinglish).
  - uncertain: true if the passage is corrupt/ambiguous or you are unsure of the meaning, otherwise false.
Return ONLY JSON: {"results":[{"key":"...","translations":{"English":"...","Hindi":"..."},"uncertain":false}]}"""


def teeka_text(t):
    """Devanagari text of a teeka object (explicit field, else auto-detected)."""
    if TEEKA_TEXT_FIELD:
        return (t.get(TEEKA_TEXT_FIELD) or "").strip()
    best = ""
    for k, v in t.items():
        if isinstance(v, str) and not k.startswith("_") and not _SKIP_FIELD.search(k) and len(_DEVA.findall(v)) > len(_DEVA.findall(best)):
            best = v
    return best.strip()


def teeka_needs(t):
    have = {x.get("language") for x in (t.get(TEEKA_TRANS_FIELD) or []) if (x.get("text") or "").strip()}
    return bool(teeka_text(t)) and any(l not in have for l in LANGS)


def teeka_payload(batch):
    return json.dumps({"languages": LANGS, "teekas": [{"key": k, "mula": m, "teeka": t} for k, (m, t) in batch]},
                      ensure_ascii=False)


def teeka_parse(data, ids):
    rows = {r.get("key"): r for r in (data.get("results") or []) if isinstance(r, dict)}
    out = {}
    for key, (mula, text) in ids.items():
        r = rows.get(key)
        if not r:
            raise ValueError(f"missing result for {key}")
        tr = r.get("translations") if isinstance(r.get("translations"), dict) else {}
        tr = {k: str(v).strip() for k, v in tr.items() if str(v).strip()}
        for lang in LANGS:
            if lang not in tr:
                raise ValueError(f"no {lang} translation for {key}")
        flags, src = [], len(_DEVA.findall(text)) or 1
        for lang, txt in tr.items():
            ratio = len(txt) / src
            if not 0.5 <= ratio <= 6:
                flags.append(f"{lang.lower()}-length")
            dev = len(_DEVA.findall(txt)) / max(len(txt), 1)
            if lang == "English" and dev > 0.25:
                flags.append("english-has-devanagari")
            if lang == "Hindi" and dev < 0.5:
                flags.append("hindi-not-devanagari")
        if r.get("uncertain"):
            flags.append("ai-uncertain")
        out[key] = {"translations": tr, "flags": flags}
    return out


TEEKA_LIST_Q = """*[_type == "chapter" && !(_id in path("drafts.**")) %s]
 {_id, title, samhitaCode, sthana, chapter,
  "n": count(verses[count(%s) > 0]) + count(groups[count(%s) > 0])}[n > 0]
 | order(samhitaCode asc, sthana asc, chapter asc)""" % ("%s", TEEKA_ARRAY, TEEKA_ARRAY)
TEEKA_CHAPTER_Q = """*[_id == $id][0]{_id, _rev, title,
 "hasDraft": count(*[_id == "drafts." + ^._id]) > 0,
 verses[]{_key, mula, %(a)s[]}, groups[]{_key, mula, %(a)s[]}}""" % {"a": TEEKA_ARRAY}


def teeka_chapters():
    extra = f"&& ({EXTRA_FILTER})" if EXTRA_FILTER else ""
    return groq(TEEKA_LIST_Q % extra)


def teeka_units(ch):
    """[(id, kind, parent, teeka)] of teekas that still lack a translation."""
    out = []
    for kind in ("verses", "groups"):
        for p in (ch.get(kind) or []):
            for t in (p.get(TEEKA_ARRAY) or []):
                if t.get("_key") and teeka_needs(t):
                    out.append((f"teeka:{p['_key']}:{t['_key']}", kind, p, t))
    return out


def teeka_mutations(ch, units, results, rev=None):
    cid, ensure, inserts = ch["_id"], {}, []
    for uid, kind, p, t in units:
        r = results[uid]
        base = f'{kind}[_key=="{p["_key"]}"].{TEEKA_ARRAY}[_key=="{t["_key"]}"].{TEEKA_TRANS_FIELD}'
        have = {x.get("language") for x in (t.get(TEEKA_TRANS_FIELD) or []) if (x.get("text") or "").strip()}
        items = [{"_key": uuid.uuid4().hex[:12], "_type": "translation", "language": lang,
                  "author": f"AI ({r['provider']})", "text": txt}
                 for lang, txt in r["translations"].items() if lang in LANGS and lang not in have]
        if items:
            ensure[base] = []
            inserts.append({"patch": {"id": cid, "insert": {"after": f"{base}[-1]", "items": items}}})
    if not inserts:
        return []
    first = {"id": cid, "ifRevisionID": rev} if rev else {"id": cid}
    return [{"patch": {**first, "setIfMissing": ensure}}] + inserts


def run_teeka_chapter(cid):
    ch = groq(TEEKA_CHAPTER_Q, {"id": cid})
    if ch.get("hasDraft"):
        log(f"skip {ch['title']}: open Studio draft")
        return None
    units = teeka_units(ch)
    cp = _cache_path(cid + ".teeka")
    cache = json.loads(cp.read_text("utf-8")) if cp.exists() else {}
    todo = [x for x in units if x[0] not in cache]
    log(f"{ch['title']}: {len(units)} teekas to translate, {len(todo)} to generate")
    i = 0
    while i < len(todo):
        part, chars = [], 0
        while i < len(todo) and len(part) < TEEKA_BATCH and (not part or chars + len(teeka_text(todo[i][3])) <= TEEKA_BATCH_CHARS):
            part.append(todo[i])
            chars += len(teeka_text(todo[i][3]))
            i += 1
        provider, res = generate([(uid, (p.get("mula") or "", teeka_text(t))) for uid, _, p, t in part])
        for uid, r in res.items():
            r["provider"] = provider
            cache[uid] = r
        cp.write_text(json.dumps(cache, ensure_ascii=False), "utf-8")
    flagged = sum(1 for uid, *_ in units if cache[uid]["flags"])
    for n in range(0, len(units), WRITE_CHUNK):
        muts = teeka_mutations(ch, units[n:n + WRITE_CHUNK], cache, rev=ch["_rev"] if n == 0 else None)
        if muts:
            mutate(muts)
            log(f"  wrote teekas {n + 1}-{min(n + WRITE_CHUNK, len(units))}")
    cp.unlink(missing_ok=True)
    log(f"  written live: {len(units)} teeka translations, {flagged} flagged")
    return {"id": cid, "title": ch["title"], "units": len(units), "flagged": flagged}


def teeka_inspect():
    for c in teeka_chapters():
        ch = groq(TEEKA_CHAPTER_Q, {"id": c["_id"]})
        for kind in ("verses", "groups"):
            for p in (ch.get(kind) or []):
                for t in (p.get(TEEKA_ARRAY) or []):
                    short = {k: (v[:60] + "...") if isinstance(v, str) and len(v) > 60 else v for k, v in t.items()}
                    print(f"chapter: {c['title']}  ({kind[:-1]} {p['_key']})")
                    print(json.dumps(short, ensure_ascii=False, indent=2))
                    print("\nDevanagari text field used:", TEEKA_TEXT_FIELD or "(auto)", "->", repr(teeka_text(t)[:80]))
                    print("translations field:", TEEKA_TRANS_FIELD, "| teeka array:", TEEKA_ARRAY)
                    return
    print("No teekas found (check TEEKA_ARRAY).")


# ------------------------------------------------------------------ PLAN
def plan():
    pending = groq(PENDING_Q)
    if not pending:
        print("Nothing pending.")
        return
    reqs = [math.ceil(c["units"] / BATCH) for c in pending]
    avg = sum(reqs) / len(reqs)
    print(f"Pending chapters: {len(pending)}   (batch size {BATCH} verses/request)")
    print(f"Average requests per chapter: {avg:.1f}")
    gkeys = len(KEYS["gemini"])
    if GEMINI_RPD and gkeys:
        budget = int(GEMINI_RPD * gkeys * 0.9)        # 10% headroom for retries
        used = n = 0
        for q in reqs:
            if used + q > budget:
                break
            used += q
            n += 1
        print(f"Gemini budget today: {GEMINI_RPD} RPD x {gkeys} key(s) x 0.9 = {budget} requests")
        print(f"=> about {n} chapter(s) fit today ({used} requests), using the next chapters in order")
        print(f"   pacing at {RPM['gemini']} RPM per key ~ {used * 60 / (RPM['gemini'] * gkeys) / 60:.0f} min")
        print("   (assumes each key is a separate Google project; keys in one project share one quota)")
    else:
        print("Set GEMINI_RPD (AI Studio > Rate limit, per project) and GEMINI_API_KEYS for a daily estimate.")


# ------------------------------------------------------------------ NOTIFY
def notify(n, generated=()):
    q = f"""{{"queue": *[_type == "chapter" && aiBatch.reviewStatus == "unreviewed" && !defined(aiBatch.notifiedAt)
        && !(_id in path("drafts.**"))] | order(aiBatch.generatedAt asc)[0...{int(n)}]
        {{_id, title, "units": aiBatch.units, "flagged": aiBatch.flagged}},
      "backlog": count(*[_type == "chapter" && aiBatch.reviewStatus == "unreviewed" && !(_id in path("drafts.**"))])}}"""
    res = groq(q)
    queue = res["queue"]
    if not queue:
        log("notify: nothing to review today")
        return
    lines = [f"{len(queue)} chapter(s) to review today (backlog of unreviewed chapters: {res['backlog']}):", ""]
    for c in queue:
        link = f"{STUDIO_URL}/intent/edit/id={c['_id']};type=chapter/" if STUDIO_URL else c["_id"]
        lines.append(f"- {c['title']}  ({c['units']} units, {c['flagged']} flagged)  {link}")
    lines += ["", "Open the chapter in Studio and use 'Review AI sample' to check random shlokas and approve or reject."]
    if generated:
        lines += ["", f"Generated by today's run: {len(generated)} chapter(s)."]
    body = "\n".join(lines)
    reviewers = _split(E("REVIEWERS"))
    if reviewers and E("SMTP_HOST"):
        msg = EmailMessage()
        msg["Subject"] = f"Samhita review: {len(queue)} chapter(s) today"
        msg["From"] = E("MAIL_FROM", E("SMTP_USER", "noreply@localhost"))
        msg["To"] = ", ".join(reviewers)
        msg.set_content(body)
        with smtplib.SMTP(E("SMTP_HOST"), int(E("SMTP_PORT", "587"))) as s:
            s.starttls()
            if E("SMTP_USER"):
                s.login(E("SMTP_USER"), E("SMTP_PASS", ""))
            s.send_message(msg)
        log("review email sent to", reviewers)
    else:
        print(body)   # no SMTP configured: just print
    now = datetime.now(timezone.utc).isoformat()
    mutate([{"patch": {"id": c["_id"], "set": {"aiBatch.notifiedAt": now}}} for c in queue])


# ------------------------------------------------------------------ N8N HOOK
def ping_n8n(done):
    """Tell n8n the job finished, so it sends the WhatsApp review message."""
    url = E("N8N_WEBHOOK_URL")
    if not url:
        return
    try:
        r = requests.post(url, json={"generated": len(done)}, timeout=30,
                          headers={E("N8N_WEBHOOK_HEADER", "X-Secret"): E("N8N_WEBHOOK_SECRET", "")})
        r.raise_for_status()
        log("n8n notified")
    except Exception as e:
        log("n8n webhook failed:", e)


CUR.update(system=SYSTEM, parse=parse_validate,
           payload=lambda batch: json.dumps({"languages": LANGS, "verses": [{"key": k, "mula": m} for k, m in batch]},
                                            ensure_ascii=False))


# ------------------------------------------------------------------ MAIN
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--teeka", action="store_true", help="translate teeka (commentary) texts instead of verses")
    ap.add_argument("--teeka-inspect", action="store_true", help="print the field names of one teeka and exit")
    ap.add_argument("--notify-only", action="store_true")
    ap.add_argument("--no-notify", action="store_true", help="skip the email step (use n8n/WhatsApp instead)")
    ap.add_argument("--max-chapters", type=int, default=int(E("MAX_CHAPTERS_PER_RUN", "0")))
    ap.add_argument("--review-chapters", type=int, default=int(E("REVIEW_CHAPTERS_PER_DAY", "1")))
    a = ap.parse_args()
    if not (PROJECT and TOKEN):
        sys.exit("Set SANITY_PROJECT_ID and SANITY_TOKEN")
    if a.teeka_inspect:
        return teeka_inspect()
    if a.plan:
        return plan()
    if a.notify_only:
        return notify(a.review_chapters)
    if not a.run:
        ap.error("choose --plan, --run or --notify-only")
    log("config: " + " | ".join(f"{p}: {len(KEYS[p])} key(s), models {MODEL_CHAIN[p]}" for p in PROVIDERS)
        + f" | batch {BATCH} | languages {LANGS} | thinking {E('GEMINI_THINKING_LEVEL') or 'default'}"
        + f" | timeout {E('GEMINI_TIMEOUT', '240')}s | rpm/key {RPM['gemini']}")
    if REDO:
        log(f"REDO mode: regenerating fields whose source/author contains '{REDO}'")
    teeka_mode = a.teeka or E("TEEKA_MODE") == "1"
    if teeka_mode:
        CUR.update(system=TEEKA_SYSTEM, parse=teeka_parse, payload=teeka_payload)
        log(f"TEEKA mode: translating commentaries into {LANGS}")
    done, failed = [], []
    for c in (teeka_chapters() if teeka_mode else groq(PENDING_Q)):
        if a.max_chapters and len(done) >= a.max_chapters:
            break
        try:
            r = (run_teeka_chapter if teeka_mode else run_chapter)(c["_id"])
            if r:
                done.append(r)
        except Exhausted:
            log("no key/model could answer (daily quota used up, or Google overloaded for too long); stopping. Progress is cached.")
            break
        except FatalConfig as e:
            log("FATAL:", e)
            sys.exit(1)
        except Exception as e:                       # one bad chapter must not stop the rest
            log(f"chapter {c['title']} failed: {e}")
            failed.append(c["title"])
    log(f"chapters completed this run: {len(done)}")
    print_stats()
    if not a.no_notify and not teeka_mode:
        notify(a.review_chapters, done)
    ping_n8n(done)
    if failed:
        log(f"{len(failed)} chapter(s) FAILED: {failed}")
        sys.exit(1)


if __name__ == "__main__":
    main()
