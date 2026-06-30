package main

import (
	"runtime"
	"sync"
)

//go:noinline
func processJob(job int) {
	if job == -1 {
		panic("unreachable")
	}
}

func main() {
	jobs := [2]int{1, 2}
	var job int
	var wg sync.WaitGroup
	start := make(chan struct{})

	for _, next := range jobs {
		job = next
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			for i := 0; i < 100000; i++ {
				processJob(job)
			}
		}()
	}

	close(start)
	for i := 0; i < 100000; i++ {
		job = jobs[i%len(jobs)]
		runtime.Gosched()
	}
	wg.Wait()
}
