# SPDX-License-Identifier: MIT
"""Bounded systematic Reed-Solomon over GF(256); protocol source Fec.cpp."""

from functools import lru_cache


class FecError(ValueError):
    """Invalid or unrecoverable FEC group."""


_exp = [0] * 512
_log = [0] * 256
_x = 1
for _i in range(255):
    _exp[_i] = _x
    _log[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _exp[_i] = _exp[_i - 255]


def _mul(a, b):
    return _exp[_log[a] + _log[b]] if a and b else 0


def _pow(a, n):
    return 1 if not n else _exp[(_log[a] * n) % 255] if a else 0


def _inverse(matrix):
    n = len(matrix)
    a = [list(row) for row in matrix]
    inv = [[int(i == j) for j in range(n)] for i in range(n)]
    for col in range(n):
        pivot = next((r for r in range(col, n) if a[r][col]), None)
        if pivot is None:
            raise FecError("singular matrix")
        a[col], a[pivot] = a[pivot], a[col]
        inv[col], inv[pivot] = inv[pivot], inv[col]
        factor = _exp[255 - _log[a[col][col]]]
        a[col] = [_mul(v, factor) for v in a[col]]
        inv[col] = [_mul(v, factor) for v in inv[col]]
        for r in range(n):
            if r != col and a[r][col]:
                factor = a[r][col]
                a[r] = [v ^ _mul(factor, w) for v, w in zip(a[r], a[col], strict=True)]
                inv[r] = [
                    v ^ _mul(factor, w) for v, w in zip(inv[r], inv[col], strict=True)
                ]
    return tuple(tuple(row) for row in inv)


@lru_cache(maxsize=64)
def _generator(k, row):
    if not 1 <= k <= 64 or not 0 <= row < 256:
        raise FecError("invalid FEC dimensions")
    if row < k:
        return tuple(int(row == c) for c in range(k))
    top = _inverse([[_pow(r, c) for c in range(k)] for r in range(k)])
    return tuple(
        _xor(_mul(_pow(row, j), top[j][c]) for j in range(k)) for c in range(k)
    )


def _xor(values):
    result = 0
    for v in values:
        result ^= v
    return result


def encode(data, row):
    if not isinstance(data, (tuple, list)) or not data or len(data) > 64:
        raise FecError("invalid FEC data")
    if (
        any(not isinstance(x, bytes) or len(x) != len(data[0]) for x in data)
        or len(data[0]) > 65535
    ):
        raise FecError("invalid FEC block")
    coefficients = _generator(len(data), row)
    result = bytearray(len(data[0]))
    for coeff, block in zip(coefficients, data, strict=True):
        for i, value in enumerate(block):
            result[i] ^= _mul(coeff, value)
    return bytes(result)


def recover(blocks, k, length):
    """Return original data blocks; None marks an absent data/parity block."""
    if (
        type(k) is not int
        or not 1 <= k <= 64
        or type(length) is not int
        or not 1 <= length <= 65535
        or not isinstance(blocks, (tuple, list))
        or not k <= len(blocks) <= 255
    ):
        raise FecError("invalid FEC dimensions")
    if any(
        block is not None and (not isinstance(block, bytes) or len(block) != length)
        for block in blocks
    ):
        raise FecError("invalid FEC block")
    rows = [i for i, block in enumerate(blocks) if block is not None][:k]
    if len(rows) < k:
        raise FecError("insufficient FEC blocks")
    matrix = _inverse([_generator(k, row) for row in rows])
    result = list(blocks[:k])
    for i in range(k):
        if result[i] is not None:
            continue
        output = bytearray(length)
        for coefficient, row in zip(matrix[i], rows, strict=True):
            for j, value in enumerate(blocks[row]):
                output[j] ^= _mul(coefficient, value)
        result[i] = bytes(output)
    return result
