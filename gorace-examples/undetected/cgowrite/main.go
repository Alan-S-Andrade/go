// Command cgowrite is a second synthetic "attack" on Go's data-race detector.
//
// As with the asm kernel, there is a genuine write/write race on `shared`, but
// `go run -race` reports nothing. Here one writer mutates the shared location
// from C (via cgo). By default cgo C code is compiled by the system C compiler
// WITHOUT ThreadSanitizer instrumentation, so the C store is never recorded in
// the race detector's shadow memory. With only the Go-side write instrumented,
// no conflicting pair is ever observed and the race stays invisible.
//
// (Go's race detector instruments the cgo *call boundary* for pointer-rule
// checking, but not the memory accesses performed inside the C function.)
package main

/*
#include <stdint.h>

static void cStore(int64_t *p, int64_t v) { *p = v; }
*/
import "C"

import (
	"fmt"
	"sync"
	"unsafe"
)

func main() {
	var shared int64
	var wg sync.WaitGroup
	wg.Add(2)

	// Writer A: mutates `shared` from uninstrumented C.
	go func() {
		defer wg.Done()
		for i := int64(0); i < 2_000_000; i++ {
			C.cStore((*C.int64_t)(unsafe.Pointer(&shared)), C.int64_t(i))
		}
	}()

	// Writer B: mutates the SAME location from ordinary (instrumented) Go, with
	// no synchronization relative to writer A. A real data race.
	go func() {
		defer wg.Done()
		for i := int64(0); i < 2_000_000; i++ {
			shared = -i
		}
	}()

	wg.Wait()
	fmt.Println("final:", shared)
}
