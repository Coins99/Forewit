"""Enforce 90% combined statement/branch coverage for every module in
src/mailbrief/services, in addition to pytest's overall gate."""

import re
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVICES_DIR = ROOT / "src" / "mailbrief" / "services"


def service_paths(services_dir: Path = SERVICES_DIR) -> list[str]:
    """Return coverage report paths for service modules, including nested packages."""
    return sorted(
        f"services/{path.relative_to(services_dir).as_posix()}"
        for path in services_dir.rglob("*.py")
        if path.name != "__init__.py"
    )


def combined_counts(module: ET.Element) -> tuple[int, int]:
    """Covered and total statements plus branches of one coverage.xml ``class``."""
    covered = total = 0
    for line in module.iter("line"):
        total += 1
        covered += int(int(line.attrib["hits"]) > 0)
        condition = line.attrib.get("condition-coverage", "")
        if condition:
            match = re.fullmatch(r"\d+% \((\d+)/(\d+)\)", condition)
            if match is None:
                raise ValueError("Unexpected coverage branch format.")
            covered += int(match[1])
            total += int(match[2])
    return covered, total


def check(report: Path, *, services_dir: Path = SERVICES_DIR) -> list[str]:
    classes = [
        (item.attrib["filename"].replace("\\", "/"), item)
        for item in ET.parse(report).iter("class")
    ]
    failures = []
    for suffix in service_paths(services_dir):
        matches = [item for path, item in classes if path == suffix or path.endswith(f"/{suffix}")]
        if len(matches) != 1:
            failures.append(f"{suffix}: coverage missing or ambiguous")
            continue
        covered, total = combined_counts(matches[0])
        if total == 0 or covered / total < 0.9:
            failures.append(f"{suffix}: {100 * covered / max(total, 1):.2f}% below 90%")
    return failures


def main() -> int:
    failures = check(ROOT / "coverage.xml")
    for failure in failures:
        print(failure)
    if not failures:
        print("Required services meet 90% combined statement/branch coverage.")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
