"""Measure local B-04 analysis using pinned public source and synthetic limit cases."""

import argparse
import json
import math
import os
import platform
import statistics
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.analyzers.analyzer import PythonCodeAnalyzer
from app.schemas.models import AnalysisResult, ChangedFile, PullRequestData

SNAPSHOT = Path(__file__).resolve().parents[1] / "tests/fixtures/b04_p0_review_snapshot.json"


@dataclass(frozen=True)
class Case:
    name: str
    pr: PullRequestData
    diagnostics: tuple[str, ...] = ()
    findings: int = 0
    context_chars: int | None = None
    status: str = "complete"


def _added_file(index: int, source: str) -> ChangedFile:
    lines = source.splitlines(keepends=True)
    return ChangedFile(
        path=f"generated/case_{index:03d}.py",
        status="added",
        patch=f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}" for line in lines),
        new_content=source,
    )


def _synthetic_pr(sources: list[str]) -> PullRequestData:
    return PullRequestData(
        repository="demo/coderisk",
        number=1,
        title="Synthetic B-04 budget case",
        base_ref="main",
        head_ref="benchmark",
        base_sha="b" * 40,
        head_sha="a" * 40,
        files=[_added_file(index, source) for index, source in enumerate(sources)],
        fetched_at=datetime(2026, 12, 8, tzinfo=UTC),
    )


def _context_source(chars: int) -> str:
    prefix = "def collect(items=[]):\n    # "
    suffix = "\n    return items"
    return prefix + "x" * (chars - len(prefix) - len(suffix)) + suffix + "\n"


def _source_bytes(size: int) -> str:
    prefix = "def collect(items=[]):\n    return items\n# "
    # UTF-8 bytes differ from code-point count, including close to the byte limit.
    payload_bytes = size - len(prefix.encode("utf-8")) - 1
    return prefix + "测" * (payload_bytes // 3) + "x" * (payload_bytes % 3) + "\n"


def _cases() -> list[Case]:
    actual = PullRequestData.model_validate_json(SNAPSHOT.read_text(encoding="utf-8"))
    mutable = "def collect(items=[]):\n    return items\n"
    return [
        Case("public_pr11", actual),
        Case("files_10", _synthetic_pr([mutable] * 10), findings=10),
        Case(
            "files_11",
            _synthetic_pr([mutable] * 11),
            ("PYTHON_FILE_LIMIT",),
            10,
            status="partial",
        ),
        Case("findings_100", _synthetic_pr([mutable * 100]), findings=100),
        Case(
            "findings_101",
            _synthetic_pr([mutable * 101]),
            ("FINDING_LIMIT",),
            100,
            status="partial",
        ),
        Case(
            "context_50000",
            _synthetic_pr([_context_source(10_000)] * 5),
            findings=5,
            context_chars=50_000,
        ),
        Case(
            "context_50001",
            _synthetic_pr([_context_source(10_000)] * 4 + [_context_source(10_001)]),
            ("PR_CONTEXT_LIMIT",),
            5,
            40_000,
            status="partial",
        ),
        Case("source_204800_bytes", _synthetic_pr([_source_bytes(204_800)]), findings=1),
        Case(
            "source_204801_bytes",
            _synthetic_pr([_source_bytes(204_801)]),
            ("SOURCE_SIZE_LIMIT",),
            status="failed",
        ),
    ]


def _check(case: Case, result: AnalysisResult) -> None:
    if result.head_sha != case.pr.head_sha:
        raise RuntimeError(f"{case.name}: unexpected result SHA")
    diagnostics = tuple(d.code for d in result.diagnostics)
    if (result.status, diagnostics, len(result.findings)) != (
        case.status,
        case.diagnostics,
        case.findings,
    ):
        raise RuntimeError(
            f"{case.name}: unexpected outcome {result.status}, {diagnostics}, "
            f"{len(result.findings)} findings"
        )
    if case.context_chars is not None and (
        sum(len(f.context) for f in result.functions) != case.context_chars
    ):
        raise RuntimeError(f"{case.name}: unexpected retained function context size")


def measure(case: Case, repeat: int) -> dict:
    analyzer = PythonCodeAnalyzer()
    reference = analyzer.analyze(case.pr)
    _check(case, reference)
    serialized = reference.model_dump_json()
    samples_ms = []
    for _ in range(repeat):
        start = time.perf_counter_ns()
        result = analyzer.analyze(case.pr)
        samples_ms.append((time.perf_counter_ns() - start) / 1_000_000)
        if result.model_dump_json() != serialized:
            raise RuntimeError(f"{case.name}: non-deterministic analysis result")

    return {
        "case": case.name,
        "files": len(case.pr.files),
        "source_bytes": sum(
            len(text.encode("utf-8"))
            for file in case.pr.files
            for text in (file.old_content or "", file.new_content or "")
        ),
        "status": reference.status,
        "diagnostics": [d.code for d in reference.diagnostics],
        "findings": len(reference.findings),
        "retained_context_chars": sum(len(f.context) for f in reference.functions),
        "p50_ms": round(statistics.median(samples_ms), 3),
        "p95_ms": round(sorted(samples_ms)[math.ceil(repeat * 0.95) - 1], 3),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=30)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")

    report = {
        "environment": {
            "python": platform.python_version(),
            "os": platform.system(),
            "machine": platform.machine(),
            "logical_cpus": os.cpu_count(),
        },
        "repeat_per_case": args.repeat,
        "cases": [measure(case, args.repeat) for case in _cases()],
    }
    output = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(exist_ok=True, parents=True)
        with args.output.open("x", encoding="utf-8") as file:
            file.write(output + "\n")
    else:
        print(output)


if __name__ == "__main__":
    main()
