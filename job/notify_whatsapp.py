"""Replacement for the n8n workflow: sends the daily review link over WhatsApp (Evolution API)
and marks the chapters as notified. Runs as a step in the GitHub Action."""
import os
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from sanity_ai_daily import groq, mutate, log

E = os.environ.get
N = int(E("REVIEW_CHAPTERS_PER_DAY", "1"))
EVO, INSTANCE, KEY = E("EVOLUTION_URL", "").rstrip("/"), E("EVOLUTION_INSTANCE"), E("EVOLUTION_APIKEY")
APP = E("APP_URL", "").rstrip("/")
NUMBERS = [x.strip() for x in E("REVIEWER_NUMBERS", "").split(",") if x.strip()]

Q = f"""{{"queue": *[_type == "chapter" && aiBatch.reviewStatus == "unreviewed" && !defined(aiBatch.notifiedAt)
    && !(_id in path("drafts.**"))] | order(aiBatch.generatedAt asc)[0...{N}]
    {{_id, title, "units": aiBatch.units, "flagged": aiBatch.flagged}},
  "backlog": count(*[_type == "chapter" && aiBatch.reviewStatus == "unreviewed" && !(_id in path("drafts.**"))])}}"""


def main():
    if not EVO:
        log("whatsapp: EVOLUTION_URL not set in job/settings.env, skipping (n8n or email handles notification)")
        return
    if not (INSTANCE and KEY and NUMBERS and APP):
        sys.exit("Set EVOLUTION_INSTANCE, REVIEWER_NUMBERS, APP_URL in job/settings.env and the EVOLUTION_APIKEY secret")
    res = groq(Q)
    queue = res["queue"]
    if not queue:
        log("whatsapp: nothing to review today")
        return
    lines = [f"• {c['title']} ({c['units']} units, {c['flagged']} flagged)\n{APP}/?chapter={quote(c['_id'], safe='')}" for c in queue]
    text = (f"📖 Samhita review – {len(queue)} chapter(s) today\n(unreviewed backlog: {res['backlog']})\n\n"
            + "\n\n".join(lines) + "\n\nOpen the link, check the random shlokas, then Approve or Reject.")
    sent = 0
    for i, number in enumerate(NUMBERS):
        if i:
            time.sleep(4)
        try:
            r = requests.post(f"{EVO}/message/sendText/{INSTANCE}", json={"number": number, "text": text},
                              headers={"apikey": KEY}, timeout=60)
            r.raise_for_status()
            sent += 1
        except Exception as e:
            log(f"whatsapp to {number} failed: {e}")
    if sent:
        now = datetime.now(timezone.utc).isoformat()
        mutate([{"patch": {"id": c["_id"], "set": {"aiBatch.notifiedAt": now}}} for c in queue])
        log(f"whatsapp sent to {sent}/{len(NUMBERS)} reviewers")
    else:
        sys.exit("no WhatsApp message could be sent")


if __name__ == "__main__":
    main()
