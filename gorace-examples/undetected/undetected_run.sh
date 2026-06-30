#!/usr/bin/env bash
#
# Counterpart to ../run.sh. Where run.sh shows races the detector CATCHES,
# this script shows genuine data races the detector MISSES ("evasions").
#
# For each kernel we run `go run -race` and classify the result:
#   EVADED   = a real race exists but the detector printed no "DATA RACE"  (attack succeeded)
#   DETECTED = the detector printed "WARNING: DATA RACE"                   (attack failed)
#
# The coverage kernel is additionally re-run with RACE_UNSAFE=1 to PROVE the
# race is real (the same binary is then caught).

set -u

# Match the GOPATH/non-module mode used by ../run.sh so the loose packages and
# the .s/cgo files build identically across toolchains.
export GO111MODULE=off
export CGO_ENABLED=1

GO="${GO:-go}"

classify() { # <dir> <logfile> [extra env assignments...]
	local dir="$1" log="$2"; shift 2
	env "$@" "$GO" run -race "./$dir" >"$log" 2>&1
	if grep -q "WARNING: DATA RACE" "$log"; then
		echo "DETECTED"
	else
		echo "EVADED"
	fi
}

fail=0

echo "----------------"
echo "asmwrite: write/write race where one writer stores via hand-written assembly"
echo "  (ssagen does not instrument assembly bodies)"
echo "----------------"
r=$(classify asmwrite asmwrite/asmwrite.log)
echo "  result: $r (expected EVADED)"
[ "$r" = "EVADED" ] || fail=1

echo "----------------"
echo "cgowrite: write/write race where one writer stores from C via cgo"
echo "  (cgo C is compiled without ThreadSanitizer by default)"
echo "----------------"
r=$(classify cgowrite cgowrite/cgowrite.log)
echo "  result: $r (expected EVADED)"
[ "$r" = "EVADED" ] || fail=1

echo "----------------"
echo "coverage: race on a path not taken in the observed run"
echo "  (dynamic detection only judges the schedule/path that actually runs)"
echo "----------------"
r=$(classify coverage coverage/coverage.log)
echo "  default run:       $r (expected EVADED)"
[ "$r" = "EVADED" ] || fail=1
r=$(classify coverage coverage/coverage_unsafe.log RACE_UNSAFE=1)
echo "  RACE_UNSAFE=1 run: $r (expected DETECTED — proves the race is real)"
[ "$r" = "DETECTED" ] || fail=1

echo "----------------"
if [ "$fail" -eq 0 ]; then
	echo "ALL EVASIONS BEHAVED AS EXPECTED"
else
	echo "SOME KERNELS DID NOT BEHAVE AS EXPECTED (see *.log)"
fi
echo "----------------"
exit "$fail"
