# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Prepare a point of a fetcher's cases, with a byte-addressed AXI data bus.

The RTL checks positive powers of two but does not reject sub-byte buses.
This preparation enforces the generator-scoped lower side of DATA_BITS.
"""

import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import abc_reader  # noqa: E402


def main():
    match = re.search(r"(?:^|\s)DATA_BITS=([^\s]+)", os.environ["ABC_GENERICS"])
    if match is None:
        # Leave an omitted required parameter for the tools to diagnose.
        return 0
    value = abc_reader.literal(match[1])
    if not isinstance(value, int) or value < 8:
        print("ABC_GENERATE_REFUSED: DATA_BITS must be at least 8 for a byte-addressed AXI bus")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
