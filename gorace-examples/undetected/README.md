# Undetected data races — race-detector evasions

The examples in the parent directory (`gorace-examples/`) reproduce the data-race
patterns from the PLDI'22 paper *"A Study of Real-World Data Races in Golang"* and
show that `go run -race` **catches** them.

This directory is the dual: each kernel contains a **genuine** data race that Go's
dynamic race detector **fails to report**. They are deliberate "attacks" that
exploit structural blind spots of the detector. `amd64` + a C compiler are assumed
(the box this was authored on is `linux/amd64`).

Run them all:

```bash
GO=/path/to/go bash undetected_run.sh
```

`EVADED` means the detector printed no `DATA RACE` even though a real race exists
(the attack succeeded); `DETECTED` means the detector caught it.

## Kernels

| Kernel     | Blind spot exploited                                                                 | Determinism |
| ---------- | ------------------------------------------------------------------------------------ | ----------- |
| `asmwrite` | ssagen instruments only Go-SSA memory ops; **assembly** bodies are opaque to it.     | deterministic |
| `cgowrite` | cgo **C** code is compiled without ThreadSanitizer by default, so C stores aren't recorded. | deterministic |
| `coverage` | dynamic detection only judges the **schedule/path actually executed**.               | deterministic (guarded) |

### `asmwrite` (compiler instrumentation gap)

Two goroutines write the same `int64` with no synchronization — one through
ordinary Go, the other through a hand-written assembly stub (`store_amd64.s`).
The compiler's race instrumentation (`instrument2` in
`src/cmd/compile/internal/ssagen/ssa.go`) wraps the Go store with
`runtime.racewrite`, but emits nothing for the assembly store. With only one of
the two conflicting accesses recorded in shadow memory, the detector never sees a
conflicting *pair*, so it stays silent. This is the gap the companion spec
attacks.

### `cgowrite` (toolchain instrumentation gap)

Same shape, but the uninstrumented writer lives in C reached via cgo. Go's race
detector instruments the cgo *call boundary* for pointer-rule checking, but the
memory access inside the C function is invisible to it.

### `coverage` (dynamic-analysis fundamental limit)

The racy update is guarded by a runtime condition. By default the guard always
takes the mutex-protected path, so for the observed execution there really is a
happens-before edge and the detector is *correct* to stay silent. Forcing the
other path with `RACE_UNSAFE=1` makes the same binary race and be caught —
proving the race is real and the earlier silence was a coverage limitation.

## Companion compiler spec

`asmwrite` is the basis for `.github/opt/specs/race_asm_callsite_instrument.yaml`,
an *attempted* spec that asks the pipeline to extend ssagen so that calls into
uninstrumented assembly stubs taking pointer arguments emit conservative
`racewriterange`/`racereadrange` instrumentation at the call site — closing the
blind spot demonstrated here.
