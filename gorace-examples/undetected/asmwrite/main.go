//go:build amd64

// Command asmwrite is a synthetic "attack" on Go's data-race detector.
//
// It contains a genuine write/write data race on `shared`, yet `go run -race`
// reports NOTHING. The trick: one of the two racing writers mutates the shared
// location from hand-written assembly (store_amd64.s). ssagen only inserts
// runtime.racewrite/raceread around memory operations it lowers in Go SSA
// (see instrument2 in src/cmd/compile/internal/ssagen/ssa.go); assembly bodies
// are opaque to it, so the assembly store is never recorded in shadow memory.
// With only one of the two conflicting accesses instrumented, the detector
// never observes a conflicting *pair*, so the race is invisible to it.
//
// This is the blind spot targeted by the companion spec
// .github/opt/specs/race_asm_callsite_instrument.yaml.
package main

import (
	"fmt"
	"sync"
)

// asmStore stores v into *p using hand-written assembly. Implemented in
// store_amd64.s. The store through the pointer is NOT race-instrumented.
func asmStore(p *int64, v int64)

func main() {
	var shared int64
	var wg sync.WaitGroup
	wg.Add(2)

	// Writer A: mutates `shared` exclusively through uninstrumented assembly.
	go func() {
		defer wg.Done()
		for i := int64(0); i < 2_000_000; i++ {
			asmStore(&shared, i)
		}
	}()

	// Writer B: mutates the SAME location through ordinary (instrumented) Go,
	// with no synchronization relative to writer A. This is a real data race.
	go func() {
		defer wg.Done()
		for i := int64(0); i < 2_000_000; i++ {
			shared = -i
		}
	}()

	wg.Wait()
	// The printed value is non-deterministic across runs precisely because the
	// two writers race; the detector still stays silent.
	fmt.Println("final:", shared)
}
