"""Measures for offline experiments. No addresses, questions or raw predictions in reports."""

import hashlib
import json
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil

HERE = Path(__file__).resolve().parent
type Report = dict[str, Any]


def verify() -> None:
    """Verify the LF-normalized input data, labels and protocols before scoring."""
    if not __debug__:
        raise RuntimeError("Fixture verification requires ordinary Python, without -O")
    for name, digest in json.loads((HERE / "freeze.json").read_text("utf-8")).items():
        payload = (HERE / name).read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError(f"Evaluation input changed: {name}")


def provenance() -> Report:
    """Describe the implementation without tying fixture validity to code changes."""
    root = HERE.parents[2]
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, stderr=subprocess.DEVNULL, text=True
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        commit = None
    # A source archive or a working tree can differ from HEAD.
    files = [
        *HERE.glob("*.py"),
        *HERE.parent.glob("*retrieval*.py"),
        HERE / "uv.lock",
        root / "tests/factories.py",
        root / "src/mailbrief/services/ranking.py",
        root / "src/mailbrief/services/search.py",
        root / "src/mailbrief/storage/related.py",
        root / "src/mailbrief/domain/search.py",
    ]
    digest = hashlib.sha256()
    for file in sorted(files, key=lambda path: path.relative_to(root).as_posix()):
        digest.update(file.relative_to(root).as_posix().encode() + b"\0")
        digest.update(file.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return {"base_commit": commit, "source_sha256": digest.hexdigest()}


def peak_mib() -> float:
    if sys.platform == "win32":
        size = int(psutil.Process().memory_info().peak_wset)
    else:
        import resource

        size = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if platform.system() != "Darwin":
            size *= 1024
    return round(size / (1024 * 1024), 1)


class Timer:
    def __init__(self) -> None:
        self.start = time.perf_counter()
        self.cpu_start = time.process_time()

    def ms(self) -> float:
        return round(1000 * (time.perf_counter() - self.start), 3)

    def report(self) -> Report:
        return {
            "elapsed_ms": self.ms(),
            "cpu_ms": round(1000 * (time.process_time() - self.cpu_start), 3),
            "process_peak_mib": peak_mib(),
        }
