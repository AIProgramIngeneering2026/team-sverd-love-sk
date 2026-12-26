#!/usr/bin/env bash
# Demonstration against the local demo app. Does not mutate an existing Job.
set -euo pipefail

base="${BOOKSCOUT_API_URL:-http://127.0.0.1:8000}"
token="${BOOKSCOUT_API_TOKEN:-local-demo-token}"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

request() {
  curl --silent --show-error --fail -H "Authorization: Bearer $token" "$@"
}
json_field() {
  python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}

request "$base/health/ready"
echo
key="$(python3 -c 'import uuid; print(uuid.uuid4())')"
request -X POST "$base/jobs" -H "Idempotency-Key: $key" -H 'Content-Type: application/json' \
  -d '{"operation":"books.search","parameters":{"isbn":"9785170900008"}}' > "$tmp/job"
jid="$(json_field job_id < "$tmp/job")"
request "$base/jobs/$jid/result" > "$tmp/before-result"
request "$base/jobs/$jid/analysis" > "$tmp/no-analysis"
request -X POST "$base/jobs/$jid/analysis" > "$tmp/proposal"
pid="$(json_field proposal_id < "$tmp/proposal")"
decision='{"choice":"accept","comment":"Сравню предложения вручную"}'
request -X PUT "$base/proposals/$pid/decision" -H 'Content-Type: application/json' \
  -d "$decision" > "$tmp/first"
request -X PUT "$base/proposals/$pid/decision" -H 'Content-Type: application/json' \
  -d "$decision" > "$tmp/replay"
request "$base/jobs/$jid" > "$tmp/after-job"
request "$base/jobs/$jid/result" > "$tmp/after-result"
request "$base/jobs/$jid/analysis" > "$tmp/read"
python3 - "$tmp" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
def read(name): return json.loads((p / name).read_text())
assert read("no-analysis")["analysis"] is None
assert read("proposal")["status"] == "pending" and read("proposal")["decision"] is None
assert read("first") == read("replay") == read("read")["analysis"]
assert read("job") == read("after-job")
assert read("before-result") == read("after-result")
print(json.dumps(read("first"), ensure_ascii=False, indent=2))
print("OK: decision replay and original Job unchanged")
PY
