from collections.abc import Sequence
from fractions import Fraction
from math import lcm, prod
from pathlib import Path


_STEPS = {
    "compact": (16,),
    "wide": (64,),
    "irregular": (16, 32, 48, 80, 112),
}
_CASES = {9: (5, 7), 64: (5, 21, 37, 53), 10000: (157, 8043)}


def _i64(value: int) -> int:
    if not -(1 << 63) <= value < (1 << 63):
        raise OverflowError(f"dispatch polynomial needs more than int64_t: {value}")
    return value


def _evaluate(coeffs, x):
    value = 0
    for c in reversed(coeffs):
        value = value * x + c
    return value


def _interpolate(hits: dict[int, int]) -> tuple[list[int], int]:
    # Coefficients in ascending powers. The basis vanishes at all earlier keys.
    q = []
    basis = [1]
    for key, offset in hits.items():
        weight = (Fraction(offset) - _evaluate(q, key)) / _evaluate(basis, key)
        q.append(Fraction(0))
        for i, c in enumerate(basis):
            q[i] += weight * c
        # Multiply the basis by (x - key).
        basis.append(0)
        for i in range(len(basis) - 1, 0, -1):
            basis[i] = basis[i - 1] - key * basis[i]
        basis[0] *= -key

    while len(q) > 1 and not q[-1]:
        q.pop()
    scale = _i64(lcm(*(c.denominator for c in q)))
    return [_i64(int(c * scale)) for c in q], scale


def polynomial(size: int, keys: Sequence[int], offsets: Sequence[int]) -> str:
    """Emit C++ for 0 <= k < size, rejecting unsafe signed arithmetic."""
    hits = dict(zip(keys, offsets, strict=True))
    if not hits or len(hits) != len(keys):
        raise ValueError("expected one or more distinct keys")
    if not 0 < size <= 1 << 32 or any(not 0 <= k < size for k in keys):
        raise ValueError("keys must be inside the uint32_t dispatch domain")
    if any(offset < 0 for offset in offsets):
        raise ValueError("handler offsets must be nonnegative")

    q, scale = _interpolate(hits)
    # Smallest positive integer C with Q(x) - C * P(x)^2 < 0 on every miss.
    penalty = 1
    for x in range(size):
        if x not in hits:
            p = prod(x - key for key in keys)
            penalty = max(penalty, _evaluate(q, x) // (p * p) + 1)
    _i64(penalty)

    # Mirror the emitted evaluation order, including products before additions.
    for x in range(size):
        value = q[-1]
        for i in range(len(q) - 2, -1, -1):
            value = _i64(_i64(value * x) + q[i])
        p = 1
        for key in keys:
            p = _i64(p * _i64(x - key))
        result = _i64(value - _i64(_i64(p * p) * penalty))
        if x in hits:
            if result != hits[x] * scale:
                raise ValueError(f"incorrect dispatch numerator {result} at key {x}")
        elif result >= 0:
            raise ValueError(f"unexpected handler at key {x}")

    def literal(c: int) -> str:
        return "INT64_MIN" if c == -(1 << 63) else str(c)

    lines = [
        f"static constexpr int64_t scale{size} = {scale};",
        f"inline int64_t poly{size}(uint32_t k) {{",
        "    const int64_t x = k;",
        f"    int64_t q = {literal(q[-1])};",
    ]
    for i in range(len(q) - 2, -1, -1):
        lines.append(f"    q = q * x + ({literal(q[i])});")
    factors = " * ".join(f"(x - {key})" for key in keys)
    lines.extend([
        f"    const int64_t p = {factors};",
        f"    return q - p * p * {penalty};",
        "}",
    ])
    return "\n".join(lines)


def generate(out: Path, layout: str) -> None:
    steps = _STEPS[layout]
    asm = [".text", ".p2align 6"]
    header = ['extern "C" {']
    names = [f"h{i}" for i in range(65)]
    offsets = [0]
    for i, name in enumerate(names):
        header.append(f"int {name}(const Obj *, const Obj *);")
        asm.extend([
            f".globl {name}",
            f".hidden {name}",
            f".type {name}, @function",
            f"{name}:",
            f"    movl ${i}, %eax",
            "    ret",
            f".size {name}, . - {name}",
        ])
        if i < 64:
            step = steps[i % len(steps)]
            asm.append(f".org {name} + {step}, 0x90")
            if i:  # h1 is the base; h0 is the default.
                offsets.append(offsets[-1] + step)

    asm.append('.section .note.GNU-stack,"",@progbits')
    header.extend([
        "}",
        "static constexpr Fn handlers[65] = {" + ", ".join(names) + "};",
        "static constexpr int64_t offsets[64] = {" + ", ".join(map(str, offsets)) + "};",
        "// For k in [0, N), polyN(k) < 0 means default. Otherwise divide by scaleN.",
    ])
    for size, keys in _CASES.items():
        header.append(polynomial(size, keys, offsets[:len(keys)]))

    (out / "handlers.S").write_text("\n".join(asm) + "\n")
    (out / "generated.h").write_text("\n".join(header) + "\n")
