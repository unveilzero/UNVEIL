#!/usr/bin/env bash
# Check the command room on a cloud-hosted UNVEIL: the separate container that
# agent commands run in.
#   bash deploy/cloud/check-box.sh
# It sends one harmless command the same way the app does and reports what
# that command could see and reach, with and without the exit. Then it reads
# the networks of the room and of the exit proxy, the host list and the last
# records of the proxy. Nothing is changed.
set -uo pipefail
cd "$(dirname "$0")/../.."
compose=(docker compose --env-file deploy/cloud/.env -f docker-compose.yml -f deploy/cloud/docker-compose.cloud.yml)

"${compose[@]}" exec -T odysseus python - <<'PY' || exit 1
import os, subprocess, sys

from src import containment
from src.command_room import client

settings = containment._room_settings()
if settings is None:
    print("RESULT: the command room is not set up yet (no secret). Run: bash update.sh")
    sys.exit(1)
answer = client.ping(*settings, timeout=5)
if answer is None:
    print("RESULT: the command room did not answer. It may still be starting; try again in a minute.")
    sys.exit(1)
if not answer.get("room"):
    print("RESULT: the command room is running but cannot build a private space for commands.")
    print("Agent commands stay refused. Send this output for the next step.")
    sys.exit(1)

workspace = (answer.get("workspaces") or [""])[0]
room_port = client.address(settings[0])[1]
probe = (
    "echo files-at-top: $(ls / | tr '\\n' ' ');"
    "echo app-folder: $( [ -e /app/app.py ] && echo VISIBLE || echo hidden );"
    "echo database-and-keys: $( ls /app/data 2>/dev/null | grep -Eqv '^agent_workspace$' && echo VISIBLE || echo hidden );"
    "echo settings-in-environment: $(env | grep -Ec 'UNVEIL|ODYSSEUS|KEY|TOKEN|PASSWORD|SECRET');"
    "echo other-processes: $(ls /proc 2>/dev/null | grep -c '^[0-9]');"
    f"echo network: $( bash -c 'exec 3<>/dev/tcp/127.0.0.1/{room_port}' 2>/dev/null && echo REACHABLE || echo none );"
    "echo exit-with-no-approval: $( { [ -e /run/exit ] || [ -n \"${https_proxy:-}${HTTPS_PROXY:-}\" ]; } && echo VISIBLE || echo hidden );"
)
env = {"PATH": os.environ.get("PATH", ""), "UNVEIL_ROOM_URL": settings[0], "UNVEIL_ROOM_TOKEN": settings[1]}


def in_room(shell, command, *options):
    return subprocess.run(
        [sys.executable, "-I", containment._ROOM_CLIENT, "--workspace", workspace, "--timeout", "20",
         *options, "--", shell, "-c", command],
        env=env, capture_output=True, text=True, timeout=40)


done = in_room("/bin/sh", probe)
if done.returncode != 0:
    print("RESULT: the test command did not run.")
    print((done.stderr or "").strip()[:400])
    sys.exit(1)

print(done.stdout.strip())
lines = done.stdout
exposed = "VISIBLE" in lines or "REACHABLE" in lines or "settings-in-environment: 0" not in lines
print("RESULT:", "PROBLEM, the room can see or reach more than it should. Send this output." if exposed
      else "the command room works. Commands run with no app files, no database, no keys, no settings and no network.")
if exposed:
    sys.exit(1)

if not answer.get("exit"):
    print("RESULT: PROBLEM, the room has no exit. The exit proxy may still be starting; try again in a minute.")
    sys.exit(1)
named = "named-but-not-on-the-list.example.org"
other = "not-named.example.org"


def answer_for(host):
    """The answer of the exit to a test command that named ``named`` and asks for ``host``."""
    asked = in_room(
        "/bin/bash",
        "exec 3<>/dev/tcp/127.0.0.1/${https_proxy##*:};"
        f" printf 'CONNECT {host}:443 HTTP/1.1\\r\\n\\r\\n' >&3; head -1 <&3",
        "--exit", named)
    print("exit:", (asked.stdout.strip() or asked.stderr.strip())[:200])
    return asked.stdout


unlisted_refused = f"403 exit proxy: host {named} is not on the host list" in answer_for(named)
print("RESULT:", "the exit works. A host that is not on the list is refused." if unlisted_refused
      else "PROBLEM, the exit did not refuse a host that is not on the list. Send this output.")
unnamed_refused = f"403 exit proxy: host {other} is not a host that this command named" in answer_for(other)
print("RESULT:", "a command reaches only the hosts that it named." if unnamed_refused
      else "PROBLEM, the exit did not refuse a host that the command did not name. Send this output.")
sys.exit(0 if unlisted_refused and unnamed_refused else 1)
PY

room_id="$("${compose[@]}" ps -q room)"
if [ -z "$room_id" ]; then
  echo "RESULT: PROBLEM, the room container was not found. Send this output."
  exit 1
fi
for network in $(docker inspect -f '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}' "$room_id"); do
  if [ "$(docker network inspect -f '{{.Internal}}' "$network")" != "true" ]; then
    echo "RESULT: PROBLEM, the room container is on a network with a route out ($network). Send this output."
    exit 1
  fi
done
echo "RESULT: the room container is only on networks with no route out."

exit_id="$("${compose[@]}" ps -q exit)"
if [ -z "$exit_id" ]; then
  echo "RESULT: PROBLEM, the exit proxy container was not found. Send this output."
  exit 1
fi
exit_networks="$(docker inspect -f '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}' "$exit_id")"
case "${exit_networks% }" in
  *" "*|"") exit_alone=no ;;
  *_exit) exit_alone=yes ;;
  *) exit_alone=no ;;
esac
if [ "$exit_alone" != yes ]; then
  echo "RESULT: PROBLEM, the exit proxy is not on its own network alone ($exit_networks). Send this output."
  exit 1
fi
echo "RESULT: the exit proxy is on its own network only."

echo "Hosts on the exit list:"
grep -Ev '^[[:space:]]*(#|$)' deploy/cloud/exit/hosts.txt || echo "  (none: no command can get out)"
echo "Last records of the exit proxy:"
"${compose[@]}" exec -T exit tail -n 5 /var/lib/unveil-exit/records.jsonl 2>/dev/null || echo "  (no record yet)"
