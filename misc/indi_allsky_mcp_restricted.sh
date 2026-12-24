#!/bin/dash
# Experimental forced command. Bind these four trusted paths at staging time.
set -eu
umask 077
ulimit -c 0
[ "$#" = 2 ] && [ "$1" = -c ] && [ "$2" = phase1-stdio ] && [ "${SSH_ORIGINAL_COMMAND-}" = phase1-stdio ] || exit 126
[ ! -t 0 ] && [ ! -t 1 ] || exit 126
root=/opt/indi-allsky-mcp-reviewed
deps=/opt/indi-allsky-mcp-reviewed/deps
site=/opt/indi-allsky-mcp-reviewed/site-packages
db=/var/lib/indi-allsky/indi-allsky.sqlite
cd "$root"
exec /usr/bin/env -i PATH=/usr/bin HOME=/nonexistent LANG=C.UTF-8 OPENBLAS_NUM_THREADS=1 \
    /usr/bin/unshare --user --map-user=65534 --map-group=65534 --net \
    /usr/bin/setpriv --no-new-privs --landlock-access fs \
    --landlock-rule path-beneath:read-file,execute:/usr/bin/python3.13 \
    --landlock-rule path-beneath:read-dir,read-file,execute:/usr/lib \
    --landlock-rule path-beneath:read-file:/dev/null \
    --landlock-rule path-beneath:read-file:/dev/urandom \
    --landlock-rule path-beneath:read-file:/etc/localtime \
    --landlock-rule path-beneath:read-file:/etc/mime.types \
    --landlock-rule "path-beneath:read-dir:$root" \
    --landlock-rule "path-beneath:read-dir,read-file:$root/indi_allsky" \
    --landlock-rule "path-beneath:read-dir,read-file:$deps" \
    --landlock-rule "path-beneath:read-dir,read-file:$site" \
    --landlock-rule "path-beneath:read-file:$db" \
    --landlock-rule "path-beneath:read-file:$db-wal" \
    --landlock-rule "path-beneath:read-file:$db-shm" \
    /usr/bin/python3.13 -IBS -c '
import os,sys
if os.geteuid()!=65534: raise SystemExit(126)
sys.path[:0]=[os.getcwd(),sys.argv.pop(1),sys.argv.pop(1)]
from indi_allsky.mcp.server import main
main()
' "$deps" "$site" --application --live-data --database "$db" --camera-id 1
