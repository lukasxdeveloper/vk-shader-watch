#!/usr/bin/env python3
"""Mock SPIR-V compiler for tests.

Understands: <source> -o <output>, -I<dir>, -V, and extra flags.
Appends one line per invocation to the file named by VKSW_MOCK_LOG.
Fails (exit 1) when the source contains the token MOCK_FAIL.
"""
import os
import sys
import time


def main() -> int:
    args = sys.argv[1:]
    if "-o" not in args:
        sys.stderr.write("mock: missing -o\n")
        return 2
    i = args.index("-o")
    output = args[i + 1]
    positional = [a for j, a in enumerate(args) if not a.startswith("-") and j != i + 1]
    if not positional:
        sys.stderr.write("mock: missing source\n")
        return 2
    source = positional[0]
    log = os.environ.get("VKSW_MOCK_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(os.path.basename(source) + "\n")
    delay = float(os.environ.get("VKSW_MOCK_DELAY", "0"))
    if delay:
        time.sleep(delay)
    try:
        text = open(source, encoding="utf-8").read()
    except OSError as exc:
        sys.stderr.write(f"mock: cannot read {source}: {exc}\n")
        return 1
    if "MOCK_FAIL" in text:
        sys.stderr.write(f"{source}:3: error: mock syntax error\n")
        return 1
    os.makedirs(os.path.dirname(os.path.abspath(output)), exist_ok=True)
    with open(output, "wb") as fh:
        fh.write(b"\x03\x02\x23\x07MOCKSPV" + text.encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
