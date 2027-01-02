"""Run fixed, synthetic comparisons. A missing local encoder leaves lexical controls intact."""

import argparse
import asyncio
import json
import platform
from pathlib import Path

from . import retrieval, triage
from .common import Report, provenance, verify


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minilm", type=Path, help="local MiniLM export directory")
    parser.add_argument("--e5", type=Path, help="local multilingual E5 export directory")
    parser.add_argument("--only", choices=("retrieval", "triage"))
    args = parser.parse_args()
    verify()
    report: Report = {
        "protocol": 2,
        "dataset": "synthetic only",
        "implementation": provenance(),
        "python": platform.python_version(),
        "platform": platform.system(),
        "processor": platform.processor(),
    }
    if args.only != "retrieval":
        report["triage"] = triage.run()
    if args.only != "triage":
        models = {"lsa": None, "minilm": args.minilm, "e5": args.e5}
        report["retrieval"] = asyncio.run(retrieval.run(models))
        report["alias_slice"] = asyncio.run(retrieval.alias_slice())
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
