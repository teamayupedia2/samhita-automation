#!/bin/sh
# Runs the daily job once a day at RUN_AT (container clock, default 09:00 UTC) - forever.
# 09:00 UTC is after the Gemini daily quota reset (midnight Pacific) all year round.
RUN_AT="${RUN_AT:-09:00}"
[ "$RUN_ON_START" = "1" ] && python /app/sanity_ai_daily.py --run --no-notify
while true; do
  now=$(date +%s)
  next=$(date -d "today $RUN_AT" +%s)
  [ "$next" -le "$now" ] && next=$(date -d "tomorrow $RUN_AT" +%s)
  echo "next run: $(date -d @$next)"
  sleep $((next - now))
  python /app/sanity_ai_daily.py --run --no-notify || echo "job run failed"
done
