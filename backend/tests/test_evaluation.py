from pathlib import Path

import pytest

from app.reviewers.evaluation import Dataset, Label, Prediction, Predictions, evaluate, score
from app.reviewers.prompts import PROMPT_VERSION
from app.reviewers.provider import ReviewDraft
from app.schemas.models import Finding

DATASET = Path(__file__).parents[1] / "evaluation/cases.json"


@pytest.fixture
def dataset():
    return Dataset.model_validate_json(DATASET.read_text("utf-8"))


def test_baseline_exposes_blind_spots_and_coverage_instead_of_perfect_score(dataset):
    result = evaluate(dataset)
    assert result["case_count"] == 21
    rows = {r["case_id"]: r for r in result["results"]}
    assert rows["eval_input"]["metrics"]["matched"] == 1
    assert rows["shadowed_eval"]["metrics"]["unmatched_predictions"] == 1
    assert rows["shadowed_factory"]["metrics"]["unmatched_predictions"] == 1
    assert rows["empty_average"]["metrics"]["missed_labels"] == 1
    assert rows["invalid_python"]["analysis_status"] == "failed"
    assert all(row["analysis_contract_match"] for row in rows.values())
    assert not rows["invalid_python"]["quality_scored"]
    assert result["summary"][0]["evaluated_cases"] == 20
    assert result["summary"][0]["unusable_cases"] == 1
    assert {r["method"] for r in result["inputs"]} == {"diff_only", "context"}
    assert not any(r["case_id"] == "invalid_python" for r in result["inputs"])
    for row in result["inputs"]:
        request = row["request"]
        assert "old_content" not in request["messages"][1]["content"]
        assert "new_content" not in request["messages"][1]["content"]


def prediction(dataset, method="context"):
    result = evaluate(dataset)
    request = next(
        r for r in result["inputs"] if r["case_id"] == "eval_input" and r["method"] == method
    )
    finding = next(r for r in result["results"] if r["case_id"] == "eval_input")["findings"][0]
    draft = ReviewDraft(
        summary="Offline response",
        findings=[{k: v for k, v in finding.items() if k not in ("source", "rule_id")}],
    )
    return Prediction(
        case_id="eval_input",
        method=method,
        model="offline-model",
        input_sha256=request["input_sha256"],
        draft=draft,
        elapsed_seconds=0.1,
    )


def test_reviewed_status_requires_independent_records(dataset):
    data = dataset.model_dump()
    data["label_status"] = "reviewed"
    with pytest.raises(ValueError):
        Dataset.model_validate(data)
    data["reviewed_by"] = ["B", "C"]
    data["version"] = "c04-reviewed-v1"
    assert Dataset.model_validate(data).label_status == "reviewed"


@pytest.mark.parametrize("method", ["diff_only", "context"])
def test_replay_scores_ai_and_fused_findings_separately(dataset, method):
    item = prediction(dataset, method)
    batch = Predictions(
        dataset_version=dataset.version, prompt_version=PROMPT_VERSION, predictions=[item]
    )
    result = evaluate(dataset, batch)
    row = result["results"][-1]
    assert row["metrics"]["matched"] == 1
    assert row["raw_ai_candidates"] == 1 and row["usage"] is None
    assert row["ai_only_metrics"]["matched"] == 1
    assert row["verified_ai_candidates"] == 1
    assert not row["gate_incomplete"]
    assert result["summary"][-1]["evaluated_cases"] == 1
    assert result["summary"][-1]["available_cases"] == 20


@pytest.mark.parametrize("case", ["hash", "dataset", "prompt", "unknown", "duplicate"])
def test_replay_rejects_wrong_experiment_identity(dataset, case):
    item = prediction(dataset)
    batch = Predictions(
        dataset_version=dataset.version, prompt_version=PROMPT_VERSION, predictions=[item]
    )
    if case == "hash":
        item.input_sha256 = "0" * 64
    elif case == "dataset":
        batch.dataset_version = "wrong"
    elif case == "prompt":
        batch.prompt_version = "wrong"
    elif case == "unknown":
        item.case_id = "unknown"
    else:
        batch.predictions.append(item.model_copy(deep=True))
    with pytest.raises(ValueError):
        evaluate(dataset, batch)


def test_false_evidence_is_rejected_before_quality_matching(dataset):
    item = prediction(dataset, "diff_only")
    item.draft.findings[0].evidence = "invented"
    batch = Predictions(
        dataset_version=dataset.version, prompt_version=PROMPT_VERSION, predictions=[item]
    )
    row = evaluate(dataset, batch)["results"][-1]
    assert row["gate_incomplete"] and row["metrics"]["missed_labels"] == 1
    assert "AI_FINDING_REJECTED" in row["diagnostics"]


def test_matching_is_one_to_one_and_handles_broad_quotes(dataset):
    row = next(r for r in evaluate(dataset)["results"] if r["case_id"] == "two_calls")
    findings = [Finding.model_validate(f) for f in row["findings"]]
    labels = next(c.labels for c in dataset.cases if c.id == "two_calls")
    broad = findings[0].model_copy(deep=True)
    broad.location.end_line = 4
    assert score(labels, [broad])["missed_labels"] == 1
    assert score(labels, [broad, findings[0]])["matched"] == 2
    assert (
        score([Label.model_validate(labels[0].model_dump())], [findings[0], findings[0]])[
            "unmatched_predictions"
        ]
        == 1
    )
