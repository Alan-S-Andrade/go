// Command coverage demonstrates the most fundamental blind spot of Go's
// dynamic race detector: it only judges the schedule/path that actually runs.
//
// The racy update to `shared` is guarded by a runtime condition. In the default
// run the guard always takes the *synchronized* (mutex) path, so for THIS
// execution there genuinely is a happens-before edge and the detector correctly
// reports nothing — even though an unsynchronized path exists in the same code.
//
// Set RACE_UNSAFE=1 to force the unsynchronized path; the very same binary then
// races and the detector reports it. This proves the race is real and that the
// earlier silence was a coverage limitation, not soundness.
//
//	go run -race .                 # EVADED  (no DATA RACE)
//	RACE_UNSAFE=1 go run -race .   # DETECTED (WARNING: DATA RACE)
package main

import (
	"fmt"
	"os"
	"sync"
)

func main() {
	racy := os.Getenv("RACE_UNSAFE") == "1"

	var shared int
	var mu sync.Mutex
	var wg sync.WaitGroup
	wg.Add(2)

	for g := 0; g < 2; g++ {
		go func() {
			defer wg.Done()
			for i := 0; i < 200_000; i++ {
				if racy {
					shared++ // unsynchronized path: only taken when RACE_UNSAFE=1
				} else {
					mu.Lock()
					shared++
					mu.Unlock()
				}
			}
		}()
	}

	wg.Wait()
	fmt.Println("final:", shared)
}
