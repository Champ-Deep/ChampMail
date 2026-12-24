#!/bin/sh
# Puts a database copy back: restore.sh <name>.dump. See docs/production.md.
# The copy is loaded beside the live database and takes its place only when it is complete.
# The old database stays, under the name that is printed at the end.
set -eu
[ $# = 1 ] || { echo "usage: restore.sh <name>.dump" >&2; exit 2; }
copy="/backups/$1"
old="champmail_before_$(date -u +%Y%m%d%H%M%S)"
pg_restore -l "$copy" >/dev/null
dropdb --if-exists champmail_new   # left by a restore that failed
createdb champmail_new
pg_restore --exit-on-error -d champmail_new "$copy"
psql -qX -v ON_ERROR_STOP=1 -d postgres <<SQL
BEGIN;
ALTER DATABASE champmail RENAME TO $old;
ALTER DATABASE champmail_new RENAME TO champmail;
COMMIT;
SQL
echo "restored $1, the database from before is $old"
