# Parse the entire transaction before any child can consume the SSH script.
{
set -e
archive=$1
revision=$2
expected=$3
APP=/opt/grabber
trap 'rm -f "$archive"' 0
if [ -n "$expected" ] && [ "$(cat "$APP/REVISION")" != "$expected" ]; then
  echo "Deployment stopped: production changed since diagnosis"
  exit 1
fi
incident_dir=${APP}-release-incidents
phase=staging
record_failure() {
  (
    umask 027
    install -d -m 0700 -o grabber -g grabber "$incident_dir" &&
    tmp=$(mktemp "$incident_dir/.release.XXXXXX") &&
    printf '%s %s\n' "$revision" "$phase" > "$tmp" &&
    chown grabber:grabber "$tmp" && chmod 600 "$tmp" &&
    mv -fT "$tmp" "$incident_dir/$revision.${tmp##*.}"
  ) || echo "Could not record release failure" >&2
}
trap 'status=$?; rm -f "$archive"; if [ "$status" -ne 0 ] && [ "$phase" != superseded ]; then record_failure; fi' 0
python3 "$APP.next/pi/release.py" verify "$APP.next" >/dev/null
python3 - "$APP.next" "$archive" "$revision" <<'CHECK_REUSE'
from pathlib import Path
import json,sys,tarfile,time
old=json.loads((Path(sys.argv[1])/'RELEASE.json').read_text())
with tarfile.open(sys.argv[2],'r:gz') as archive:
    new=json.load(archive.extractfile('RELEASE.json'))
assert old['revision']=='0ee7a78d3889737008056babc9a6e848f4ddf0fc'
assert new['revision']==sys.argv[3]
a,b=old['files'],new['files'];assert set(a)==set(b)
changed=sorted(name for name in a if a[name]!=b[name])
assert set(changed)=={'tests/personal_collections_browser.py','tests/job_progress_ui.js'},changed
proof={'recorded_at':time.time(),'validated_revision':old['revision'],'resumed_revision':new['revision'],'changed_shipped_files':changed,'unchanged_shipped_files':len(a)-len(changed),'application_sources_identical':True,'resume_checkpoint':'personal_collections_browser; prior set-e transaction passed every earlier check'}
Path('/tmp/grabber-ui-reuse-'+new['revision']+'.json').write_text(json.dumps(proof,indent=2)+'\n')
print(json.dumps(proof))
CHECK_REUSE
tar xzf "$archive" -C "$APP.next"
rm -f "$archive"
chown -R grabber:grabber "$APP.next"
cd "$APP.next"
python3 pi/release.py verify "$APP.next" >/dev/null
sudo -u grabber "$APP/venv/bin/python" pi/release.py dependencies requirements-pi.txt
sudo -u grabber "$APP/venv/bin/python" -m pip check
node tests/job_progress_ui.js
echo '== resumed unchanged application after corrected acceptance fixture'
sudo -u grabber "$APP/venv/bin/python" tests/personal_collections_browser.py
sudo -u grabber "$APP/venv/bin/python" tests/sub_pause_browser.py
sudo -u grabber "$APP/venv/bin/python" tests/casting_browser.py "$APP.next"
sudo -u grabber "$APP/venv/bin/python" tests/download_fallback.py --local-http
for test in tests/heal_regression_*.py; do
  if [ -f "$test" ]; then sudo -u grabber "$APP/venv/bin/python" "$test"; fi
done
sudo -u grabber "$APP/venv/bin/python" tests/smoke.py "$APP.next"
python3 pi/release.py verify "$APP.next" >/dev/null
if [ -n "$expected" ] && [ "$(cat "$APP/REVISION")" != "$expected" ]; then
  echo "Deployment stopped: production changed during validation"
  phase=superseded
  exit 1
fi

echo "== promote and verify"
phase=promotion
rm -rf "$APP.prev"
mkdir -p "$APP.prev"
files='grabber.py index.html refresh_metadata.py requirements-pi.txt shiguang tests pi static REVISION RELEASE.json'
if [ -f "$APP.next/send-to-pi.shortcut" ]; then files="$files send-to-pi.shortcut"; fi
for f in $files; do
  if [ -e "$APP/$f" ]; then cp -a "$APP/$f" "$APP.prev/"; fi
done
if [ -f "$APP/VERIFICATION.json" ]; then cp -a "$APP/VERIFICATION.json" "$APP.prev/"; fi
rollback() {
  trap - 0 HUP INT TERM
  set +e
  echo "Verification failed: restoring application, static assets and revision"
  cd "$APP"
  for f in $files VERIFICATION.json; do
    rm -rf "$APP/$f"
    if [ -e "$APP.prev/$f" ]; then cp -a "$APP.prev/$f" "$APP/"; fi
  done
  systemctl restart grabber
  systemctl restart grabber-worker
  systemctl is-active grabber grabber-worker
  record_failure
  exit 1
}
trap rollback 0 HUP INT TERM
systemctl stop grabber-worker grabber
for f in $files; do rm -rf "$APP/$f"; cp -a "$APP.next/$f" "$APP/"; done
rm -f "$APP/VERIFICATION.json"
systemctl restart grabber
web_ok=0
for i in $(seq 1 20); do
  if [ "$(curl --max-time 5 -s -o /dev/null -w '%{http_code}' localhost:8088/)" = 200 ]; then web_ok=1; break; fi
  sleep 1
done
[ "$web_ok" = 1 ] || exit 1
started=$(date +%s)
phase=health_checks
systemctl restart grabber-worker
passed=0
# Cold database reads can delay the CPU pool's first heartbeat beyond a minute.
for i in $(seq 1 40); do
  sleep 3
  if systemctl is-active -q grabber grabber-worker &&
     python3 "$APP/pi/release.py" health "$APP" --since "$started" > "$APP/VERIFICATION.json.tmp"; then
    passed=$((passed + 1))
    if [ "$passed" -ge 3 ]; then break; fi
  else
    passed=0
  fi
done
[ "$passed" -ge 3 ] || exit 1
mv "$APP/VERIFICATION.json.tmp" "$APP/VERIFICATION.json"
trap - 0 HUP INT TERM
echo "Verified release $revision (three consecutive checks)"
} </dev/null
