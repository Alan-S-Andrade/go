#!/usr/bin/env python3
"""
gen_random_go.py -- deterministic random Go program generator for differential
compiler testing of the Crivo2 SSA optimization patches (BCE / prove pass).

Each generated program is a self-contained `package main` that:
  * builds slices through random *non-dominating* control flow (if / else-if /
    switch / nested blocks) so the SSA `Phi` of `SliceMake` nodes the BCE patch
    targets actually appears;
  * indexes / slices / ranges those slices, reads `len`/`cap`, and accumulates an
    integer checksum;
  * is ALWAYS in-bounds (indices are taken modulo the live length) so it never
    panics -- a runtime panic would be identical on both compilers and only adds
    noise, whereas we want *output divergence* to mean a real miscompile;
  * uses only fixed compile-time inputs, so a correct compiler MUST print the same
    checksum regardless of optimization. Any baseline-vs-patched divergence in the
    printed output is therefore a miscompilation.

The generator is seeded, so a failing program is fully reproducible from its seed.
Stdlib only. Output is written as `<outdir>/prog_<seed>.go`, one file per seed.

Usage:
    gen_random_go.py --out DIR --count N [--start-seed S] [--funcs-min A] [--funcs-max B]
"""
from __future__ import annotations

import argparse
import os
import random
import sys

# ── Leaf expressions that are always valid ints ──────────────────────────────

def _const(rng: random.Random) -> str:
    return str(rng.randint(-9, 99))


class Gen:
    def __init__(self, rng: random.Random):
        self.rng = rng
        self.fn_counter = 0

    # A safe in-bounds read into slice `name` at int expression `idxexpr`,
    # via the package-level at() helper (never panics, even on empty slices).
    def _safe_index(self, name: str, idxexpr: str) -> str:
        return f"at({name}, {idxexpr})"

    # Build a slice via random non-dominating control flow -> Phi(SliceMake...).
    # Every branch is safe-by-construction: slice high bounds are clamped with
    # imin(.., len(src)) and make sizes use constant-modulo (never %len, which
    # would divide by zero on an empty input), so the program never panics and a
    # differing printed checksum can only mean a miscompilation.
    def _build_slice(self, src: str, n: str) -> list[str]:
        """Return lines that assign `var s []int` from random control flow."""
        rng = self.rng
        kind = rng.randint(0, 3)
        L = ["\tvar s []int"]
        if kind == 0:  # if / else  (else branch proves n <= len(src))
            L += [
                f"\tif {n} > len({src}) {{",
                f"\t\ts = make([]int, {n})",
                "\t} else {",
                f"\t\ts = {src}[:{n}]",
                "\t}",
            ]
        elif kind == 1:  # if / else-if / else (3-way)
            L += [
                f"\tif {n} < len({src}) {{",
                f"\t\ts = {src}[:{n}]",
                f"\t}} else if len({src}) > 0 {{",
                f"\t\ts = {src}[len({src})-1:]",
                "\t} else {",
                f"\t\ts = make([]int, {n}%17+1)",
                "\t}",
            ]
        elif kind == 2:  # switch
            L += [
                f"\tswitch {n} % 3 {{",
                "\tcase 0:",
                f"\t\ts = make([]int, {n}%13+1)",
                "\tcase 1:",
                f"\t\ts = {src}[:imin({n}, len({src}))]",
                "\tdefault:",
                f"\t\ts = append([]int(nil), {src}...)",
                "\t}",
            ]
        else:  # nested + cap usage
            L += [
                f"\tif cap({src}) > {n} {{",
                f"\t\tif {n}%2 == 0 {{",
                f"\t\t\ts = {src}[:imin({n}+1, len({src}))]",
                "\t\t} else {",
                f"\t\t\ts = make([]int, {n}%11+1)",
                "\t\t}",
                "\t} else {",
                f"\t\ts = {src}[:]",
                "\t}",
            ]
        return L

    def func(self) -> tuple[str, str]:
        """Emit one //go:noinline func returning int; return (name, definition)."""
        rng = self.rng
        name = f"f{self.fn_counter}"
        self.fn_counter += 1
        n = str(rng.randint(0, 12))
        lines = [
            "//go:noinline",
            f"func {name}(src []int) int {{",
        ]
        lines += self._build_slice("src", n)
        lines += [
            "\tacc := 0",
            # known-guarded first-element access (the canonical BCE-through-join shape)
            f"\tif {n} > 0 && len(s) > 0 {{",
            "\t\tacc += s[0]",
            "\t}",
            "\tfor i := 0; i < len(s); i++ {",
            "\t\tacc += s[i] * (i + 1)",
            "\t}",
        ]
        # a few extra randomly-indexed reads (always in-bounds)
        for _ in range(rng.randint(1, 3)):
            j = rng.randint(0, 9)
            lines.append(f"\t{{ j := {j}; acc += {self._safe_index('s', 'j')} }}")
        # a nested re-slice + range
        lines += [
            "\tif len(s) > 1 {",
            "\t\tt := s[1:]",
            "\t\tfor j := 0; j < len(t); j++ {",
            "\t\t\tacc -= t[j] % 7",
            "\t\t}",
            "\t}",
            f"\treturn acc + {_const(rng)}",
            "}",
        ]
        return name, "\n".join(lines)


def gen_program(seed: int, funcs_min: int, funcs_max: int) -> str:
    rng = random.Random(seed)
    g = Gen(rng)
    nfuncs = rng.randint(funcs_min, funcs_max)
    defs = []
    names = []
    for _ in range(nfuncs):
        nm, body = g.func()
        names.append(nm)
        defs.append(body)

    # Deterministic, fixed inputs -> output must be optimization-invariant.
    inputs = []
    for _ in range(rng.randint(2, 5)):
        ln = rng.randint(0, 16)
        elems = ", ".join(_const(rng) for _ in range(ln))
        inputs.append(f"[]int{{{elems}}}")

    main_lines = ["func main() {", "\tsum := 0"]
    for src in inputs:
        for nm in names:
            main_lines.append(f"\tsum += {nm}({src})")
    main_lines += ['\tfmt.Println(sum)', "}"]

    parts = [
        "// Code generated by gen_random_go.py; DO NOT EDIT.",
        f"// seed={seed}",
        "package main",
        "",
        'import "fmt"',
        "",
        "func imin(a, b int) int {",
        "\tif a < b {",
        "\t\treturn a",
        "\t}",
        "\treturn b",
        "}",
        "",
        "// at is a panic-free indexed read used by the generated bodies.",
        "func at(s []int, i int) int {",
        "\tif len(s) == 0 {",
        "\t\treturn 0",
        "\t}",
        "\ti %= len(s)",
        "\tif i < 0 {",
        "\t\ti += len(s)",
        "\t}",
        "\treturn s[i]",
        "}",
        "",
        "\n\n".join(defs),
        "",
        "\n".join(main_lines),
        "",
    ]
    return "\n".join(parts)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic random Go program generator.")
    ap.add_argument("--out", required=True, help="output directory for prog_<seed>.go")
    ap.add_argument("--count", type=int, default=200, help="number of programs")
    ap.add_argument("--start-seed", type=int, default=1, help="first seed (inclusive)")
    ap.add_argument("--funcs-min", type=int, default=2)
    ap.add_argument("--funcs-max", type=int, default=6)
    args = ap.parse_args(argv)

    os.makedirs(args.out, exist_ok=True)
    for k in range(args.count):
        seed = args.start_seed + k
        src = gen_program(seed, args.funcs_min, args.funcs_max)
        with open(os.path.join(args.out, f"prog_{seed}.go"), "w", encoding="utf-8") as f:
            f.write(src)
    print(f"generated {args.count} programs into {args.out} (seeds {args.start_seed}..{args.start_seed + args.count - 1})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
