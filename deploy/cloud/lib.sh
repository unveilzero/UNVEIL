# Shared by the cloud scripts. Read it from the UNVEIL folder.
ENV_FILE="deploy/cloud/.env"

compose() {
  docker compose --env-file "$ENV_FILE" -f docker-compose.yml -f deploy/cloud/docker-compose.cloud.yml "$@"
}

# Start the containers and return when the app answers. If the app stops or
# gives no answer, show the end of its log and exit with 1.
start_and_wait() {
  local state first="" problem="The app did not answer."
  local ask='import http.client, sys
c = http.client.HTTPConnection("127.0.0.1", 7000, timeout=5)
c.request("GET", "/login")
sys.exit(c.getresponse().status != 200)'
  compose up -d
  echo "Waiting for the app to answer. This can take some minutes."
  for _ in $(seq 150); do
    if compose exec -T odysseus python -c "$ask" >/dev/null 2>&1; then
      return
    fi
    # Empty without a container that runs. The number grows with each restart.
    state="$(compose ps -q odysseus | xargs -r docker inspect -f '{{.State.Status}} {{.RestartCount}}')"
    first="${first:-$state}"
    if [[ "$state" != "running "* || "$state" != "$first" ]]; then
      problem="The app stopped at start."
      break
    fi
    sleep 2
  done
  echo "$problem The end of its log:" >&2
  compose logs --no-color --tail 40 odysseus >&2
  echo "UNVEIL is not ready. $problem Correct the cause, then run: bash update.sh" >&2
  exit 1
}
