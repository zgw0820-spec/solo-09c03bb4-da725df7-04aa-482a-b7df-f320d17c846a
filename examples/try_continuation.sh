#!/usr/bin/env bash
# Exercise the continuation-permit API end to end. Start the service first:
#   docker compose up --build
# or locally:
#   uvicorn app.main:app --port 8000
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
API="${BASE_URL}/api/v1/continuation"

pick() { python3 -c "import json,sys; d=json.load(sys.stdin); print(json.dumps({k:d.get(k) for k in sys.argv[1:]}, ensure_ascii=False, indent=2))" "$@"; }

echo "== 0) health =="
curl -sS "${BASE_URL}/health"; echo

echo
echo "== 1) register drill 'line-a' (frozen config + offset range [-20,20]) =="
# A fresh run: drop any drill left over from a previous invocation.
curl -sS -o /dev/null -X DELETE "${API}/drills/line-a" || true
curl -sS -o /dev/null -X DELETE "${API}/drills/line-b-disjoint" || true
curl -sS -X POST "${API}/drills" -H 'Content-Type: application/json' \
  --data @"${DIR}/drill_line_a.json" \
  | pick drill_id continuation_enabled verified_offset_range_us common_gate_window_min_length_us

echo
echo "== 2) a drill with no common gate window must be refused for continuation =="
curl -sS -X POST "${API}/drills" -H 'Content-Type: application/json' \
  --data @"${DIR}/drill_disabled_no_common_window.json" \
  | pick drill_id continuation_enabled disable_reasons

echo
echo "== 3) trusted sample: offset [0,0] us, 1000 ppm at monotonic 10000 us =="
curl -sS -X POST "${API}/drills/line-a/samples" -H 'Content-Type: application/json' \
  --data @"${DIR}/sample_trusted.json" | pick accepted action evidence_seq

echo
echo "== 4) permit at enqueue 12000 us -> allowed, latest send time 29000 us =="
curl -sS -X POST "${API}/drills/line-a/permits" -H 'Content-Type: application/json' \
  --data @"${DIR}/permit_allowed.json" \
  | pick permit reason enqueue_time_us latest_permitted_send_time_us evidence_seq expansion

echo
echo "== 5) same query with a mismatched evidence sequence -> 409, must retry =="
curl -sS -o /tmp/permit_409.json -w 'HTTP %{http_code}\n' \
  -X POST "${API}/drills/line-a/permits" -H 'Content-Type: application/json' \
  --data '{"enqueue_time_us":12000,"expected_evidence_seq":42}'
cat /tmp/permit_409.json | pick permit reason retryable evidence_seq

echo
echo "== 6) clock jump observed at 14000 us (sample at 15000) -> sending stops =="
curl -sS -X POST "${API}/drills/line-a/samples" -H 'Content-Type: application/json' \
  --data @"${DIR}/sample_jump.json" | pick accepted action evidence_seq jump_barrier_us
curl -sS -X POST "${API}/drills/line-a/permits" -H 'Content-Type: application/json' \
  --data @"${DIR}/permit_stopped_after_jump.json" | pick permit reason latest_permitted_send_time_us

echo
echo "== 7) a late OLDER sample cannot replace newer evidence =="
curl -sS -X POST "${API}/drills/line-a/samples" -H 'Content-Type: application/json' \
  --data @"${DIR}/sample_late_old.json" | pick accepted action reason evidence_seq

echo
echo "== 8) strictly later trusted sample (18000 us) -> recovery, sending resumes =="
curl -sS -X POST "${API}/drills/line-a/samples" -H 'Content-Type: application/json' \
  --data @"${DIR}/sample_recovery.json" | pick accepted action evidence_seq jump_barrier_us
curl -sS -X POST "${API}/drills/line-a/permits" -H 'Content-Type: application/json' \
  --data @"${DIR}/permit_recovered.json" \
  | pick permit reason enqueue_time_us latest_permitted_send_time_us

echo
echo "== 9) drill status and counters =="
curl -sS "${API}/drills/line-a" | pick continuation_enabled evidence_seq jump_barrier_us counters
