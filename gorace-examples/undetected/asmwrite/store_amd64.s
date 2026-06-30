#include "textflag.h"

// func asmStore(p *int64, v int64)
//
// A plain store of v into *p. Because this body is assembly, the Go compiler's
// race instrumentation (ssagen) emits no racewrite around the store below — the
// detector therefore never sees this write, which is the whole point of the
// kernel.
TEXT ·asmStore(SB), NOSPLIT, $0-16
	MOVQ p+0(FP), AX
	MOVQ v+8(FP), CX
	MOVQ CX, (AX)
	RET
