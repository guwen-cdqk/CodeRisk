"""Offline C-04 baseline and model-response replay. No network or credentials."""

import argparse
import hashlib
import json
from difflib import unified_diff
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from app.analyzers.analyzer import PythonCodeAnalyzer
from app.reviewers.evidence import check_review
from app.reviewers.prompts import PROMPT_VERSION, build_model_input
from app.reviewers.provider import ReviewDraft, TokenUsage
from app.schemas.models import (
    AnalysisResult,
    ChangedFile,
    Finding,
    PullRequestData,
    Schema,
    SourceLocation,
)


class Label(Schema):
    category: str = Field(min_length=1)
    location: SourceLocation


class Case(Schema):
    id: str = Field(pattern=r"^[a-z0-9_-]+$")
    description: str
    old_source: str | None = None
    new_source: str | None
    labels: list[Label] = Field(default_factory=list)
    expected_analysis_status: Literal["complete", "partial", "failed"] = "complete"
    note: str

    @model_validator(mode="after")
    def labels_exist(self):
        for label in self.labels:
            text = self.old_source if label.location.side == "old" else self.new_source
            if (
                text is None
                or label.location.path != "sample.py"
                or label.location.end_line > len(text.splitlines())
            ):
                raise ValueError("Label must refer to the synthetic source")
        return self


class Dataset(Schema):
    version: str
    label_status: Literal["c_seed_awaiting_b_review", "reviewed"]
    reviewed_by: list[str] = Field(default_factory=list)
    cases: list[Case] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_cases(self):
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("Duplicate case ID")
        if self.label_status == "reviewed" and not {"B", "C"} <= set(self.reviewed_by):
            raise ValueError("Reviewed labels require B and C review records")
        return self


class Prediction(Schema):
    case_id: str
    method: Literal["diff_only", "context"]
    model: str = Field(min_length=1, max_length=128)
    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    draft: ReviewDraft
    elapsed_seconds: float = Field(ge=0, allow_inf_nan=False)
    usage: TokenUsage | None = None
    temperature: float = Field(default=0, ge=0, le=2, allow_inf_nan=False)
    max_output_tokens: int = Field(default=2048, ge=128, le=8192)


class Predictions(Schema):
    dataset_version: str
    prompt_version: str
    predictions: list[Prediction]


def snapshot(case: Case) -> PullRequestData:
    old, new = case.old_source, case.new_source

    def sha(text):
        return hashlib.sha256((text or "").encode()).hexdigest()[:40]

    return PullRequestData(
        repository="synthetic/coderisk",
        number=1,
        title=case.id,
        base_ref="base",
        head_ref="head",
        base_sha=sha(old),
        head_sha=sha(new),
        files=[
            ChangedFile(
                path="sample.py",
                status="added" if old is None else "removed" if new is None else "modified",
                old_content=old,
                new_content=new,
                patch="".join(
                    unified_diff((old or "").splitlines(True), (new or "").splitlines(True))
                ),
            )
        ],
    )


def method_analysis(analysis: AnalysisResult, method: str) -> AnalysisResult:
    if method == "context":
        return analysis
    return AnalysisResult(
        head_sha=analysis.head_sha, status=analysis.status, diagnostics=analysis.diagnostics
    )


def score(labels: list[Label], findings: list[Finding]) -> dict:
    """One-to-one maximum matching by category/side/path and contained label range.

    A broad quote cannot earn multiple true positives. This does not grade reasons.
    """
    owners: dict[int, int] = {}

    def assign(index, visited):
        finding = findings[index]
        for j, label in enumerate(labels):
            a, b = finding.location, label.location
            if (
                j in visited
                or finding.category != label.category
                or (a.path, a.side) != (b.path, b.side)
                or not a.start_line <= b.start_line <= b.end_line <= a.end_line
            ):
                continue
            visited.add(j)
            if j not in owners or assign(owners[j], visited):
                owners[j] = index
                return True
        return False

    for index in range(len(findings)):
        assign(index, set())
    tp = len(owners)
    return {
        "matched": tp,
        "unmatched_predictions": len(findings) - tp,
        "missed_labels": len(labels) - tp,
    }


def evaluate(dataset: Dataset, predictions: Predictions | None = None) -> dict:
    if predictions and (
        predictions.dataset_version != dataset.version
        or predictions.prompt_version != PROMPT_VERSION
    ):
        raise ValueError("Dataset or prompt version mismatch")
    rows, inputs = [], []
    prepared = {}
    analyzer = PythonCodeAnalyzer()
    for case in dataset.cases:
        pr = snapshot(case)
        analysis = analyzer.analyze(pr)
        prepared[case.id] = (case, pr, analysis)
        rows.append(
            {
                "case_id": case.id,
                "method": "static",
                "model": None,
                "analysis_status": analysis.status,
                "quality_scored": analysis.status == "complete",
                "analysis_contract_match": analysis.status == case.expected_analysis_status,
                "diagnostics": [d.code for d in analysis.diagnostics],
                "metrics": score(case.labels, analysis.findings),
                "findings": [f.model_dump(mode="json") for f in analysis.findings],
            }
        )
        if analysis.status != "failed":
            for method in ("diff_only", "context"):
                request = build_model_input(pr, method_analysis(analysis, method))
                payload = request.model_dump(mode="json")
                fingerprint = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
                inputs.append(
                    {
                        "case_id": case.id,
                        "method": method,
                        "input_sha256": fingerprint,
                        "request": payload,
                    }
                )
    requests = {(r["case_id"], r["method"]): r for r in inputs}
    seen = set()
    for prediction in predictions.predictions if predictions else []:
        key = (prediction.model, prediction.method, prediction.case_id)
        if key in seen:
            raise ValueError("Duplicate prediction")
        seen.add(key)
        request = requests.get((prediction.case_id, prediction.method))
        if request is None or request["input_sha256"] != prediction.input_sha256:
            raise ValueError("Unknown, unusable or mismatched input")
        case, pr, analysis = prepared[prediction.case_id]
        checked = check_review(pr, method_analysis(analysis, prediction.method), prediction.draft)
        ai_checked = check_review(
            pr,
            method_analysis(analysis, prediction.method).model_copy(update={"findings": []}),
            prediction.draft,
        )
        findings = list(checked.findings)
        rows.append(
            {
                "case_id": case.id,
                "method": prediction.method,
                "model": prediction.model,
                "input_sha256": prediction.input_sha256,
                "raw_ai_candidates": len(prediction.draft.findings),
                "quality_scored": analysis.status == "complete",
                "gate_incomplete": checked.incomplete,
                "diagnostics": [d.code for d in checked.diagnostics],
                "metrics": score(case.labels, findings),
                "verified_ai_candidates": len(ai_checked.findings),
                "ai_only_metrics": score(case.labels, list(ai_checked.findings)),
                "elapsed_seconds": prediction.elapsed_seconds,
                "usage": prediction.usage.model_dump() if prediction.usage else None,
                "temperature": prediction.temperature,
                "max_output_tokens": prediction.max_output_tokens,
                "findings": [f.model_dump(mode="json") for f in findings],
            }
        )
    groups = {}
    available = sum(analysis.status == "complete" for _, _, analysis in prepared.values())
    for row in rows:
        group = groups.setdefault(
            (row["method"], row["model"]),
            {
                "method": row["method"],
                "model": row["model"],
                "available_cases": available,
                "evaluated_cases": 0,
                "unusable_cases": 0,
                "matched": 0,
                "unmatched_predictions": 0,
                "missed_labels": 0,
            },
        )
        if not row["quality_scored"]:
            group["unusable_cases"] += 1
            continue
        group["evaluated_cases"] += 1
        for metric, value in row["metrics"].items():
            group[metric] += value
    return {
        "dataset_version": dataset.version,
        "prompt_version": PROMPT_VERSION,
        "label_status": dataset.label_status,
        "reviewed_by": dataset.reviewed_by,
        "case_count": len(dataset.cases),
        "warning": (
            "Seed labels need independent review; location matching does not validate reasons. "
            "Missing predictions are not scored as success."
        ),
        "results": rows,
        "summary": list(groups.values()),
        "inputs": inputs,
    }


def write_new(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--predictions", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--export-inputs", type=Path)
    args = parser.parse_args()
    dataset = Dataset.model_validate_json(args.dataset.read_text("utf-8"))
    predictions = (
        Predictions.model_validate_json(args.predictions.read_text("utf-8"))
        if args.predictions
        else None
    )
    result = evaluate(dataset, predictions)
    inputs = result.pop("inputs")
    write_new(args.output, result)
    if args.export_inputs:
        write_new(
            args.export_inputs,
            {
                "dataset_version": dataset.version,
                "prompt_version": PROMPT_VERSION,
                "inputs": inputs,
            },
        )
    print(
        f"Offline evaluation: {len(dataset.cases)} cases, "
        f"{len(result['results'])} rows. No model calls."
    )


if __name__ == "__main__":
    main()
