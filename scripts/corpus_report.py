"""Measure pdf2pdfa on a folder of real PDFs.

    python scripts/corpus_report.py CORPUS_DIR REPORT.csv [--levels 1b,2b] [--jobs 4]

Every file is converted WITHOUT validation (what a user without veraPDF gets)
and the output is then validated independently with veraPDF, so a file stamped
PDF/A that is not compliant shows up as "noncompliant" instead of being hidden
by the validation fallback. Ghostscript and veraPDF must be on PATH.

Each conversion runs in its own process: a crash or a hang costs one row.
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile

TIMEOUT = 300


def convert_one(source: str, level: str) -> dict:
    from pdf2pdfa import Converter
    from pdf2pdfa.validator import VeraPDFValidator

    with tempfile.TemporaryDirectory(prefix="pdf2pdfa-corpus-") as tmp:
        output = Path(tmp) / "out.pdf"
        try:
            result = Converter(level=level, validate=False).convert(source, output)
        except Exception as exc:  # the report's job is to record whatever is raised
            return {"outcome": "refused", "detail": f"{type(exc).__name__}: {exc}"[:300]}
        validation = VeraPDFValidator().validate(output, level)
        return {
            "outcome": "compliant" if validation.compliant else "noncompliant",
            "backend": result.backend,
            "detail": " ".join(validation.failed_rules),
        }


def run_one(source: Path, level: str) -> dict:
    row = {"file": source.name, "level": level, "backend": "", "detail": ""}
    try:
        done = subprocess.run(
            [sys.executable, "-I", __file__, "--one", str(source), level],
            capture_output=True, text=True, timeout=TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return row | {"outcome": "timeout"}
    lines = done.stdout.strip().splitlines()
    if done.returncode != 0 or not lines:
        return row | {"outcome": "crash", "detail": done.stderr.strip()[-300:]}
    return row | json.loads(lines[-1])


def main() -> int:
    if sys.argv[1:2] == ["--one"]:
        print(json.dumps(convert_one(sys.argv[2], sys.argv[3])))
        return 0

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("corpus", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--levels", default="1b,2b")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()

    sources = sorted(args.corpus.rglob("*.pdf"))
    work = [(source, level) for level in args.levels.split(",") for source in sources]
    with ThreadPoolExecutor(args.jobs) as pool:
        rows = list(pool.map(lambda item: run_one(*item), work))

    with args.report.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, ["file", "level", "outcome", "backend", "detail"])
        writer.writeheader()
        writer.writerows(rows)

    for level in args.levels.split(","):
        counts = Counter(row["outcome"] for row in rows if row["level"] == level)
        print(level, len(sources), "files:", dict(counts.most_common()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
