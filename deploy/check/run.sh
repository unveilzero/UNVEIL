#!/usr/bin/env bash
# The containment check of the command room. Run it on a machine with Docker,
# never on the server:
#   bash deploy/check/run.sh RESULTS_FOLDER
# It builds the image from this working copy and starts the room, the exit
# proxy, a listener and a driver on one closed network. It saves one results
# file in RESULTS_FOLDER, which must exist and must be outside the repository.
# At the end it removes its containers and volumes. The exit code is 0 only
# when no line is a FAIL or an ERROR.
set -uo pipefail
cd "$(dirname "$0")/../.."
repo="$(pwd -P)"

stop() {
  echo "ERROR: $1"
  exit 2
}

[ $# -eq 1 ] && [ -d "$1" ] || stop "give a results folder that exists: bash deploy/check/run.sh RESULTS_FOLDER"
results="$(cd "$1" && pwd -P)"
case "$results/" in
  "$repo"/*) stop "the results folder is inside the repository; give a folder outside it" ;;
esac
engine="$(docker version --format '{{.Server.Version}}' 2>/dev/null)" || stop "Docker does not answer"
docker compose version >/dev/null 2>&1 || stop "Docker Compose is not available (need 'docker compose')"
options="$(docker info --format '{{.SecurityOptions}}')" || stop "Docker gave no report of its security options"
case "$options" in
  *name=apparmor*) apparmor=yes ;;
  *) apparmor=no ;;
esac
commit="$(git rev-parse HEAD)" || stop "git gave no commit"
[ -z "$(git status --porcelain)" ] || commit="$commit with local changes"

# A value that is new for each run.
random() {
  od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'
}

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
project="unveil-check-$(printf '%s' "$stamp" | tr 'TZ' 'tz')"
export CHECK_RESULTS_FOLDER="$results" CHECK_RUN="$stamp" CHECK_COMMIT="$commit" CHECK_DOCKER="$engine"
export CHECK_APPARMOR="$apparmor" CHECK_CONTROL_LOOKUP=error CHECK_PROXY_STOPPED=no
export CHECK_KEY="check-key-$(random 16)" CHECK_CANARY="check-canary-$(random 16)" UNVEIL_ROOM_TOKEN="$(random 32)"
compose=(docker compose -p "$project" -f deploy/check/docker-compose.check.yml)
output="$(mktemp)"

# What Docker still holds of this run: containers, volumes and the network.
left() {
  local label="label=com.docker.compose.project=$project"
  docker ps -aq --filter "$label"
  docker volume ls -q --filter "$label"
  docker network ls -q --filter "$label"
}

cleanup() {
  rm -f "$output"
  # A container that is still stopping keeps its volumes for a moment.
  for _ in 1 2 3 4 5; do
    "${compose[@]}" down --volumes --remove-orphans --timeout 5 >/dev/null 2>&1
    [ -z "$(left)" ] && return
    sleep 2
  done
  echo "ERROR: the containers and volumes of the check were not removed. Run: docker compose -p $project down --volumes"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

"${compose[@]}" build room || stop "the image build failed"

# The control of line 10: the same lookup from a normal network.
CHECK_CONTROL_LOOKUP="$(docker run --rm --cap-drop ALL --security-opt no-new-privileges --read-only \
  --entrypoint python unveil-check:local -I /app/deploy/check/driver.py lookup)" || CHECK_CONTROL_LOOKUP=error

"${compose[@]}" up -d --no-build room exit listener || echo "ERROR: a container of the check did not start"
"${compose[@]}" run --rm -T driver main || echo "ERROR: the first part of the driver stopped"
"${compose[@]}" stop --timeout 5 exit && CHECK_PROXY_STOPPED=yes
"${compose[@]}" run --rm -T driver finish | tee "$output" | grep -v '^CHECK-DOCUMENT '
code="${PIPESTATUS[0]}"

saved="$results/run-$stamp.json"
sed -n 's/^CHECK-DOCUMENT //p' "$output" > "$saved"
if [ ! -s "$saved" ]; then
  rm -f "$saved"
  stop "the check gave no results document"
fi
echo "Saved: $saved"
exit "$code"
