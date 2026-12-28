#!/usr/bin/env python3
"""Check all waveform actions against an independent reference and ensure no BSS scratch."""
import ctypes as c
from pathlib import Path
import random
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]
wave = root / "src/waveforms"


class Phases(c.Structure):
    _fields_ = [("phases", c.c_int), ("luts", c.POINTER(c.c_uint8)), ("phase_times", c.c_void_p)]


class Trim(c.Structure):
    _fields_ = [(name, c.c_int) for name in ("erase_max", "sat_cut", "white_sat_cut", "hold")]


def reference(data, count, trim):
    transitions = {}
    for to in range(16):
        sat, erase = (2, 1) if to == 15 else (1, 2)
        for fr in range(16):
            shift = 6 - 2 * (fr % 4)
            seq = [(data[f * 64 + to * 4 + fr // 4] >> shift) & 3 for f in range(count)]
            while seq and seq[0] == 0:
                seq.pop(0)
            while seq and seq[-1] == 0:
                seq.pop()
            e = 0
            while e < len(seq) and seq[e] == erase:
                e += 1
            s = e
            while s < len(seq) and seq[s] == sat:
                s += 1
            cut = trim.white_sat_cut if to == 15 else trim.sat_cut
            transitions[to, fr] = (seq[:min(e, trim.erase_max)]
                + seq[e + min(cut, max(0, s - e - 1)):s] + seq[s:])
    longest = max(map(len, transitions.values()))
    size = longest + trim.hold
    if size > count:
        return 0, b""
    out = bytearray(size * 64)
    for (to, fr), seq in transitions.items():
        for f, action in enumerate(seq, longest - len(seq)):
            out[f * 64 + to * 4 + fr // 4] |= action << (6 - 2 * (fr % 4))
    return size, bytes(out)


with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    wrapper = tmp / "tables.c"
    wrapper.write_text('#include "my_waveform_gc.h"\n#include "my_waveform_gl.h"\n')
    flags = ["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-O2", "-fPIC",
             "-I" + str(root / "src"), "-I" + str(wave)]
    obj = tmp / "trim.o"
    subprocess.run(flags + ["-c", str(wave / "my_waveform_trim.c"), "-o", str(obj)], check=True)
    symbols = subprocess.check_output(["nm", "-S", str(obj)], text=True)
    assert not any(line.split()[-2] in ("b", "B") for line in symbols.splitlines() if len(line.split()) >= 3)
    libpath = tmp / "trim.so"
    subprocess.run(flags + ["-shared", str(wrapper), str(obj), "-o", str(libpath)], check=True)
    lib = c.CDLL(str(libpath))
    trim_fn = lib.my_waveform_trim
    trim_fn.argtypes = [c.POINTER(Phases), c.POINTER(Trim), c.POINTER(c.c_uint8)]
    trim_fn.restype = c.c_int

    def check(data, trim):
        count = len(data) // 64
        expected, output = reference(data, count, trim)
        buffer_type = c.c_uint8 * len(data)
        src = buffer_type.from_buffer_copy(data)
        dst = buffer_type(*([0xA5] * len(data)))
        phases = Phases(count, src, None)
        assert trim_fn(c.byref(phases), c.byref(trim), dst) == expected
        assert bytes(dst) == output + bytes([0xA5]) * (len(data) - len(output))
        assert bytes(src) == data
        assert trim_fn(c.byref(phases), c.byref(trim), src) == expected
        assert bytes(src) == output + data[len(output):]
        return expected

    nominal = Trim(11, 5, 0, 3)
    for name, frames in (("my_gc_25_0_data", 36), ("my_gl_25_0_data", 37)):
        data = bytes((c.c_uint8 * (48 * 64)).in_dll(lib, name))
        assert check(data, nominal) == frames
        for t in (Trim(0, 0, 0, 1), Trim(19, 8, 2, 3), Trim(0, 0, 0, 2147483647)):
            check(data, t)
    rng = random.Random(20261228)
    for count in (1, 8, 16, 48, 64):
        check(bytes(count * 64), nominal)
        for _ in range(12):
            # Random sequences with idle margins, including impossible hold lengths.
            data = bytes(64) + rng.randbytes(max(0, count - 2) * 64) + bytes(64) if count >= 2 else bytes(64)
            check(data, Trim(rng.randrange(20), rng.randrange(8), rng.randrange(8), rng.randrange(1, 5)))
    print("GC16/GL16 and synthetic tables match every action; in-place results match; no static BSS scratch")
