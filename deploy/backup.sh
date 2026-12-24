#!/bin/sh
# Copies the database to /backups at start and then once a day, and drops copies older than KEEP_DAYS.
# A copy gets its .dump name only when it is complete, and old ones go only after a new one is there.
umask 077
rm -f /backups/champmail-*.part   # left when a copy was cut off
trap 'exit 0' TERM INT
while :; do
  name="/backups/champmail-$(date -u +%Y%m%dT%H%M%SZ)"
  if pg_dump -Fc -f "$name.part" && pg_restore -l "$name.part" >/dev/null; then
    mv "$name.part" "$name.dump"
    find /backups -name 'champmail-*.dump' -mtime "+$KEEP_DAYS" -delete
    echo "saved $name.dump"
    wait=86400
  else
    rm -f "$name.part"
    echo "backup failed, trying again in 10 minutes" >&2
    wait=600
  fi
  sleep "$wait" &
  wait $!
done
