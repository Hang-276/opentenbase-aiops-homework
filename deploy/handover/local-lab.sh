#!/usr/bin/env bash
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
mode=${1:-demo}
owner=opentenbase-course-handover-v1
instance=otb-handover-course-v1
dbimage=local/otb-handover-db:5.21.8-v1
runner=local/otb-handover-client:1
upstream=ef0cb27fe28aef9816e95c95dbf7d2b94beb4496
artifact=opentenbase-5.21.8-i.x86_64.tar.gz
die() { echo "$*" >&2; exit 1; }
case "$mode" in
  --dry-run) cat <<'PLAN'
OpenTenBase 5.21.8 linux/amd64; one centralized data node at 127.0.0.1:11000 inside isolated Docker networking.
Mac: dedicated Colima otb-agentops (no default context switch). Linux: local Docker Unix socket.
Verify upstream SHA-256; create or reuse the labelled otb-handover-course-v1 container.
Start a restricted local SQL lab. Run the Python driver with separate observer and operator identities.
Save each attempt under evidence/live-runs/ with its stage, exit code and available case evidence.
PLAN
    exit 0 ;;
  vision-worker) exec 3>&1 1>&2 ;;
  vision-inspect) [[ $# == 2 && $2 =~ ^[0-9a-f]{16}$ ]] || die "Supply one 16-digit lowercase hexadecimal request ID" ;;
  demo|up|stop|--verify-artifacts) ;;
  *) die "Usage: $0 [demo|up|stop|vision-worker|vision-inspect ID|--dry-run|--verify-artifacts]" ;;
esac
work=''
record_dir=''
stage=prepare
diagnostic=''
if [[ "$mode" == demo ]]; then
  mkdir -p "$root/evidence/live-runs"
  record_dir=$(mktemp -d "$root/evidence/live-runs/run-XXXXXXXX")
  echo "Live run: $record_dir" >&2
  printf '{"status":"running","pass":null,"stage":"prepare","exit_code":null}\n' > "$record_dir/run.json"
fi
finish() {
  local rc=$? outcome=failed passed=false detail=null
  trap - EXIT
  if [[ -n "$record_dir" ]]; then
    if [[ "$rc" == 0 ]]; then outcome=completed; passed=true; fi
    if [[ "$rc" != 0 && -z "$diagnostic" ]]; then diagnostic=STAGE_COMMAND_FAILED; fi
    if [[ -n "$diagnostic" ]]; then detail="\"$diagnostic\""; fi
    # Emit only internal codes in this public record.
    if ! printf '{"status":"%s","pass":%s,"stage":"%s","exit_code":%d,"diagnostic":%s}\n' \
        "$outcome" "$passed" "$stage" "$rc" "$detail" > "$record_dir/.run.tmp" ||
        ! mv "$record_dir/.run.tmp" "$record_dir/run.json"; then
      echo "Could not finalize $record_dir/run.json" >&2
      if [[ "$rc" == 0 ]]; then rc=1; fi
    elif [[ "$rc" != 0 ]]; then
      echo "Failed live attempt: $record_dir/run.json (stage=$stage, exit=$rc)" >&2
    fi
  fi
  if [[ -n "$work" ]]; then rm -rf "$work"; fi
  exit "$rc"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
work=$(mktemp -d "${TMPDIR:-/tmp}/otb-handover.XXXXXXXX")
fetch_artifacts() {
  mkdir -p "$work/db/artifacts"
  for name in "$artifact" opentenbase_ctl postgres.conf; do
    if [[ -n ${OTB_ARTIFACT_DIR:-} ]]; then
      cp "$OTB_ARTIFACT_DIR/$name" "$work/db/artifacts/$name"
    else
      curl --fail --silent --show-error --location --http1.1 --retry 2 --retry-all-errors --connect-timeout 10 --max-time 240 \
        "https://raw.githubusercontent.com/OpenTenBase/OpenTenBase-DevEnv/$upstream/$name" \
        -o "$work/db/artifacts/$name"
    fi
  done
  (cd "$work/db/artifacts" && shasum -a 256 -c <<'SHA'
6b4fff1b092fa36ac22290b9be75dfa52367cef546f3c8a136d8cd95d76eb8df  opentenbase-5.21.8-i.x86_64.tar.gz
4daea6064a6230c190cb8ff36f26884ec84cb6c449b0e4c9ab359acc5be03b3c  opentenbase_ctl
e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855  postgres.conf
SHA
  )
}
if [[ "$mode" == --verify-artifacts ]]; then fetch_artifacts; exit; fi
if [[ "$mode" == demo ]]; then
  stage=check_archive_runtime
  command -v python3 >/dev/null || die "Python 3 is required to archive live evidence"
fi
stage=check_docker_cli
command -v docker >/dev/null || die "Docker CLI is required"
if [[ $(uname -s) == Darwin ]]; then
  stage=start_dedicated_vm
  command -v colima >/dev/null || die "Colima is required on macOS (brew install colima docker)"
  if [[ "$mode" == vision-inspect ]]; then
    colima status otb-agentops >/dev/null 2>&1 || die "The dedicated VM is not running"
  elif [[ "$mode" == stop ]]; then
    colima status otb-agentops >/dev/null 2>&1 || { echo "Dedicated VM already stopped"; exit 0; }
  elif ! colima status otb-agentops >/dev/null 2>&1; then
    if [[ -f "${COLIMA_HOME:-$HOME/.colima}/otb-agentops/colima.yaml" ]]; then
      colima start otb-agentops --activate=false --ssh-config=false
    else
      architecture=()
      if [[ $(uname -m) == arm64 ]]; then architecture+=(--arch aarch64 --vm-type vz --vz-rosetta); fi
      colima start otb-agentops ${architecture[@]+"${architecture[@]}"} --runtime docker --cpus 4 --memory 8 \
      --disk 60 --activate=false --ssh-config=false --mount=none
    fi
  fi
  socket="${COLIMA_HOME:-$HOME/.colima}/otb-agentops/docker.sock"
else
  socket=${OTB_DOCKER_SOCKET:-/var/run/docker.sock}
fi
stage=connect_docker
[[ -S "$socket" ]] || die "Local Docker socket missing: $socket"
dock() { env -u DOCKER_CONTEXT -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH docker -H "unix://$socket" "$@"; }
dock info >/dev/null
has_container() { dock container inspect "$instance" >/dev/null 2>&1; }
assert_ownership() {
  local tag
  tag=$(dock inspect -f '{{index .Config.Labels "org.opentenbase.course"}}' "$instance")
  [[ "$tag" == "$owner" ]] || die "Container name conflict; existing container left untouched"
}
client_options=(
    --pull=never --rm --network "container:$instance" --read-only --cap-drop ALL \
    --user 65534:65534 --tmpfs /tmp:rw,noexec,nosuid,mode=1777 \
    -e PGHOST=127.0.0.1 -e PGPORT=11000 -e PGDATABASE=otb_handover_lab \
    -e PGUSER=otb_ho_observer -e PGPASSFILE=/tmp/.pgpass
)
client() { dock run -i "${client_options[@]}" "$runner" "$@"; }
if [[ "$mode" == vision-inspect ]]; then
  assert_ownership
  [[ $(dock inspect -f '{{.State.Running}}' "$instance") == true ]] || die "The dedicated database is stopped"
  dock image inspect "$runner" >/dev/null || die "Run demo to prepare the course client"
  dock exec "$instance" grep '^127[.]0[.]0[.]1:11000:otb_handover_lab:otb_ho_observer:' /root/otb-lab-auth/pgpass | \
    client sh -ec 'umask 077; cat > "$PGPASSFILE"; exec python -m otb_agent handover inspect --request-id "$1"' sh "$2"
  exit
fi
if [[ "$mode" == stop ]]; then
  if has_container; then
    assert_ownership
    if [[ $(dock inspect -f '{{.State.Running}}' "$instance") == true ]]; then
      dock exec -u opentenbase "$instance" bash -ec '
        d=/data/opentenbase/handover-data
        p=/data/opentenbase/install/opentenbase/5.21.8
        export LD_LIBRARY_PATH="$p/lib"
        if [[ -f "$d/.course-configured" ]] && "$p/bin/pg_ctl" status -D "$d" >/dev/null; then
          "$p/bin/pg_ctl" stop -w -m fast -D "$d"
        fi'
      dock stop "$instance"
    fi
  fi
  exit 0
fi
stage=verify_container_ownership
if has_container; then
  assert_ownership
  stage=start_database_container
  dock start "$instance" >/dev/null
else
  stage=verify_artifacts
  fetch_artifacts
  stage=build_database_image
  cp "$root"/deploy/runtime/{Dockerfile.runtime,centos-vault.repo,entrypoint.sh} "$work/db/"
  dock build --platform linux/amd64 -t "$dbimage" -f "$work/db/Dockerfile.runtime" "$work/db"
  stage=create_database_container
  dock run -d --name "$instance" --hostname otb-ho --platform linux/amd64 --network none \
    --label "org.opentenbase.course=$owner" --shm-size 256m "$dbimage" >/dev/null
fi
stage=initialize_database
dock cp "$here/lab.sql" "$instance:/tmp/otb-handover-lab.sql"
dock cp "$here/initialize-node.sh" "$instance:/tmp/otb-handover-init.sh"
dock exec "$instance" bash /tmp/otb-handover-init.sh
[[ "$mode" == up ]] && exit 0
stage=build_client_image
mkdir -p "$work/client"
cp -R "$root/src" "$work/client/"
cp "$root/scripts/demo_handover_live.py" "$here/Dockerfile.client" "$work/client/"
dock build -f "$work/client/Dockerfile.client" -t "$runner" "$work/client"
# Only the host launcher accesses Docker.
if [[ "$mode" == vision-worker ]]; then
  # Load credentials into tmpfs before the JSON exchange on stdin.
  (
    worker_ttl=${OTB_CLASSROOM_WORKER_TTL:-5460}
    [[ "$worker_ttl" =~ ^[1-9][0-9]*$ ]] || die "Invalid classroom worker lifetime"
    worker=$(dock run -d "${client_options[@]}" --init --label "org.opentenbase.course=$owner" \
      "$runner" sleep "$worker_ttl")
    trap 'dock stop -t 2 "$worker" >/dev/null || true' EXIT
    dock exec "$instance" cat /root/otb-lab-auth/pgpass | \
      dock exec -i "$worker" sh -ec 'umask 077; cat > "$PGPASSFILE"'
    dock exec -i -e OTB_LAB_OPERATOR=otb_ho_operator "$worker" python /app/demo_handover_live.py --vision-worker >&3
  )
  exit
fi
stage=run_live_cases
if dock exec "$instance" cat /root/otb-lab-auth/pgpass | \
  client sh -ec 'umask 077; cat > "$PGPASSFILE"; export OTB_LAB_OPERATOR=otb_ho_operator; exec python /app/demo_handover_live.py' \
    > "$work/record.json" 2> "$work/driver.stderr"; then
  driver_rc=0
else
  driver_rc=$?
fi
# Archive only validated fields and public error codes.
if ! diagnostic=$(python3 "$here/archive-live.py" "$work/record.json" "$work/driver.stderr" "$record_dir"); then
  diagnostic=ARCHIVE_FAILED
  if [[ "$driver_rc" == 0 ]]; then driver_rc=1; fi
fi
if [[ "$driver_rc" != 0 ]]; then
  if [[ "$diagnostic" == CASES_PASSED ]]; then diagnostic=CLIENT_PIPELINE_FAILED; fi
  exit "$driver_rc"
fi
if [[ "$diagnostic" != CASES_PASSED ]]; then exit 1; fi
stage=complete
echo "Verified live record: $record_dir/live.json"
