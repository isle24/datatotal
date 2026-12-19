#!/bin/sh
set -eu

. ./server/entrypoint_helpers.sh

assert_eq() {
  actual="$1"
  expected="$2"
  name="$3"
  if [ "$actual" != "$expected" ]; then
    echo "FAIL: $name: expected $expected, got $actual" >&2
    exit 1
  fi
}

assert_eq "$(APP_PORT=8088 resolve_go_collector_port)" "18088" "default collector port"
assert_eq "$(APP_PORT=18088 resolve_go_collector_port)" "18089" "collector port avoids APP_PORT"
assert_eq "$(APP_PORT=8088 GO_COLLECTOR_PORT=19000 resolve_go_collector_port)" "19000" "custom collector port"
assert_eq "$(APP_PORT=19000 GO_COLLECTOR_PORT=19000 resolve_go_collector_port)" "19001" "custom collector port avoids APP_PORT"

unset ENABLE_PACKET_CAPTURE GO_COLLECTOR_ENABLED COLLECTOR_MODE COLLECTOR_PROFILE
go_capture_enabled
ENABLE_PACKET_CAPTURE=" Yes " GO_COLLECTOR_ENABLED=1 go_capture_enabled
for value in false 0 no off ""; do
  if ENABLE_PACKET_CAPTURE="$value" go_capture_enabled; then echo "FAIL: capture disabled"; exit 1; fi
  if GO_COLLECTOR_ENABLED="$value" go_capture_enabled; then echo "FAIL: Go disabled"; exit 1; fi
done
if COLLECTOR_MODE=OFF go_capture_enabled; then exit 1; fi
if COLLECTOR_MODE=Python go_capture_enabled; then exit 1; fi
if COLLECTOR_PROFILE=Low go_capture_enabled; then exit 1; fi

echo "entrypoint helper tests passed"
