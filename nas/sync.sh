#!/bin/sh
# Garmin sync on the Synology NAS, without a laptop or browser.
#   sh sync.sh setup 'EMAIL' 'PASSWORD'   one-time: save Garmin login, then sync
#   sh sync.sh mfa 123456                 finish the login if Garmin sent a code
#   sh sync.sh                            sync new days (scheduled task)
# Writes /volume1/garmin/data/garmin.db (the file the connector serves).
# Log: sync.log next to this script.
ROOT=${GARMIN_ROOT:-/volume1/garmin}
DIR=$(cd "$(dirname "$0")" && pwd)
APP="$ROOT/app"
DATA="$ROOT/data"
LOG="$DIR/sync.log"
TARBALL=${GARMIN_TARBALL:-https://codeload.github.com/StephanH76/garmin-givemydata/tar.gz/refs/heads/main}
mkdir -p "$DATA"
exec >> "$LOG" 2>&1
echo "== $(date '+%Y-%m-%d %H:%M:%S') sync $1"

# Only one sync at a time
LOCK="$DATA/.sync.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +120 2>/dev/null)" ]; then rmdir "$LOCK"; mkdir "$LOCK"; else echo "another sync is running"; exit 0; fi
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

PY=""
for p in /usr/local/bin/python3 /var/packages/Python3.9/target/usr/bin/python3.9 /usr/bin/python3 /bin/python3 python3; do
  if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys, sqlite3; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then PY="$p"; break; fi
done
if [ -z "$PY" ]; then echo "No Python 3.8+ with sqlite3 found. Install Python 3 in Package Center."; exit 1; fi
echo "Python: $PY ($("$PY" -c 'import sys, sqlite3; print(sys.version.split()[0], "sqlite", sqlite3.sqlite_version)'))"

# Get or update the sync code (public repo, no token needed); keep the old copy if this fails
TMP="$ROOT/app.download"
rm -rf "$TMP"; mkdir -p "$TMP"
if (curl -fsSL "$TARBALL" 2>/dev/null || wget -q -O - "$TARBALL") | tar -xzf - -C "$TMP" 2>/dev/null && [ -f "$TMP"/*/nas/garmin_sync.py ]; then
  rm -rf "$APP"; mv "$TMP"/* "$APP"; rm -rf "$TMP"
  cp "$APP/nas/sync.sh" "$DIR/sync.sh.new" && mv "$DIR/sync.sh.new" "$DIR/sync.sh"
else
  rm -rf "$TMP"; echo "Code update failed - using the existing copy."
fi
[ -f "$APP/nas/garmin_sync.py" ] || { echo "Sync code missing in $APP"; exit 1; }

export GARMIN_DATA_DIR="$DATA"
case "$1" in
  setup)
    [ -n "$2" ] && [ -n "$3" ] || { echo "usage: sh sync.sh setup 'EMAIL' 'PASSWORD'"; exit 1; }
    umask 077
    printf 'GARMIN_EMAIL=%s\nGARMIN_PASSWORD=%s\n' "$2" "$3" > "$DATA/.env"
    rm -f "$DATA/garmin_tokens.json" "$DATA/garmin_sso_state.json" "$DATA/garmin_sso_cookies.txt"
    echo "Garmin login saved in $DATA/.env"
    "$PY" "$APP/nas/garmin_sync.py"
    ;;
  mfa)
    [ -n "$2" ] || { echo "usage: sh sync.sh mfa 123456"; exit 1; }
    "$PY" "$APP/nas/garmin_sync.py" --mfa-code "$2"
    ;;
  *)
    "$PY" "$APP/nas/garmin_sync.py"
    ;;
esac
RC=$?
if [ $RC -eq 0 ]; then
  # Data file for the Hardloop-app -> private draft release (picked up by a daily Claude task)
  "$PY" "$APP/nas/upload_app_data.py" || echo "app data upload failed (sync itself is fine)"
fi
case $RC in
  0) echo "sync ok" ;;
  2) echo "WAITING FOR MFA CODE: run  sh $DIR/sync.sh mfa <code>  within 10 minutes" ;;
  *) echo "sync failed (exit $RC)" ;;
esac
exit $RC
