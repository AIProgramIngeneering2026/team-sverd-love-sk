#!/usr/bin/env bash
# Run from a clean clone with Docker Compose; no personal credentials.
set -euo pipefail
export BOOKSCOUT_API_TOKEN=local-demo-token POSTGRES_PASSWORD=local-demo-password BOOKSCOUT_CATALOG_MODE=demo
url=http://127.0.0.1:8000
wait_ready() { for i in $(seq 1 60); do if curl -fsS "$url/health/ready"; then echo; return; fi; sleep 2; done; return 1; }
docker compose up -d --build
wait_ready
before=$(docker compose ps -q app)
started=$(docker inspect -f '{{.State.StartedAt}}' "$before")
docker compose stop db
code=$(curl -sS -o /tmp/bookscout-ready.json -w '%{http_code}' "$url/health/ready")
cat /tmp/bookscout-ready.json; echo " HTTP $code"; test "$code" = 503
curl -fsS "$url/health/live"; echo
docker compose start db
wait_ready
test "$before" = "$(docker compose ps -q app)"
test "$started" = "$(docker inspect -f '{{.State.StartedAt}}' "$before")"
echo 'Readiness recovered without application restart'
