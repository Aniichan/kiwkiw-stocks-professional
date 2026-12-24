#!/usr/bin/env python3
"""Entrypoint deliverable predicted-stocks-week-01 (Python 3.13, stdlib saja).

Grader sandbox (no network, no secrets) menjalankan file ini 2x; tugasnya
hanya menyalin PREDICTED.json ke /output/PREDICTED.json byte-identical.
Sumber: /bot/PREDICTED.json bila ada, selain itu PREDICTED.json di root repo.
Argumen opsional pertama = folder output lain (tes lokal).
Bot trading jalan di VM operator (bot/engine.py), bukan di grader.
"""
import shutil
import sys
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent
    candidates = [Path("/bot/PREDICTED.json"), here / "PREDICTED.json"]
    source = next((c for c in candidates if c.is_file()), None)
    if source is None:
        print("PREDICTED.json tidak ditemukan", file=sys.stderr)
        return 1
    output_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/output")
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / "PREDICTED.json"
    shutil.copyfile(source, destination)
    print(f"PREDICTED.json disalin ke {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
