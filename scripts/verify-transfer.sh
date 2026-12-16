#!/usr/bin/env bash
# Requires running Compose with EMPTY database. Does not delete existing data.
set -euo pipefail
id=$(docker compose exec -T app python -c 'from bookscout.sqlite_repository import migrate,SQLiteJobRepository; from bookscout.app import build_dispatcher; from bookscout.tools.builtin import DemoCatalogAdapter; import tempfile; p="/tmp/practice7-source.sqlite3"; import os; os.path.exists(p) and os.unlink(p); migrate(p); j=build_dispatcher(SQLiteJobRepository(p),catalog_adapter=DemoCatalogAdapter()).dispatch("books.search",{"isbn":"9785170900008"}); print(j.id)')
docker compose exec -T app python -m bookscout.transfer /tmp/practice7-source.sqlite3
curl -fsS -H "Authorization: Bearer ${BOOKSCOUT_API_TOKEN:-local-demo-token}" "http://127.0.0.1:8000/jobs/$id"
echo
curl -fsS -H "Authorization: Bearer ${BOOKSCOUT_API_TOKEN:-local-demo-token}" "http://127.0.0.1:8000/jobs/$id/result"
echo
