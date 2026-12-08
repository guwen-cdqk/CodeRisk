import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.analyzers.python_ast import locate_changed_functions
from app.core.errors import ModuleError
from app.reviewers.deepseek import DeepSeekProvider
from app.reviewers.evidence import check_review
from app.reviewers.prompts import build_model_input
from app.reviewers.provider import ReviewDraft, ReviewerSettings
from app.schemas.models import AnalysisResult, ErrorDetail, PullRequestData, Severity


@pytest.fixture
def inputs():
    sample = json.loads((Path(__file__).parent / "fixtures/review_example.json").read_text("utf-8"))
    pr = PullRequestData.model_validate(sample["pull_request"])
    analysis = AnalysisResult.model_validate(sample["analysis"])
    # Exercise B-02's actual LF contexts, not only the manually annotated fixture.
    analysis.functions = list(locate_changed_functions(pr.files[0]).functions)
    draft = ReviewDraft(
        summary="Unverified candidate",
        findings=[analysis.findings[0].model_dump(exclude={"source", "rule_id"})],
    )
    return pr, analysis, draft


def test_static_precedence_and_input_isolation(inputs):
    pr, analysis, draft = inputs
    before = [item.model_dump() for item in inputs]
    draft.findings[0].severity = Severity.CRITICAL
    result = check_review(pr, analysis, draft)
    assert not result.incomplete and len(result.findings) == 1
    assert result.findings[0].source == "static" and result.findings[0].severity == "high"
    result.findings[0].suggestion = "changed by consumer"
    assert analysis.model_dump() == before[1]
    assert check_review(pr, analysis, draft).findings[0].suggestion != "changed by consumer"


@pytest.mark.parametrize(
    "case", ["path", "side", "line", "quote", "whole_file", "no_source", "mismatch", "no_patch"]
)
def test_rejects_unverifiable_ai_claims(inputs, case):
    pr, analysis, draft = inputs
    analysis.findings.clear()
    item = draft.findings[0]
    if case == "path":
        item.location.path = "invented.py"
    elif case == "side":
        item.location.side = "old"
    elif case == "line":
        item.location.start_line = item.location.end_line = 999
    elif case == "quote":
        item.evidence = "invented PRIVATE_SOURCE"
    elif case == "whole_file":
        item.location.start_line = 1  # Quote only covers line 2, not the claimed range.
    elif case == "no_source":
        pr.files[0].new_content = None
    elif case == "mismatch":
        pr.files[0].new_content = "def parse(text):\n    return different(text)\n"
    elif case == "no_patch":
        pr.files[0].patch = None
    result = check_review(pr, analysis, draft)
    assert result.incomplete and not result.findings
    assert "AI_FINDING_REJECTED" in {item.code for item in result.diagnostics}
    assert "PRIVATE_SOURCE" not in str(result.diagnostics)


def test_deleted_and_renamed_old_side(inputs):
    pr, analysis, draft = inputs
    file = pr.files[0]
    file.path, file.previous_path, file.status = "src/new.py", "src/parser.py", "renamed"
    analysis.functions.clear()
    analysis.findings.clear()
    item = draft.findings[0]
    item.location.side = "old"
    item.evidence = "return text"
    result = check_review(pr, analysis, draft)
    assert not result.incomplete and result.findings[0].location.path == "src/parser.py"
    item.location.path = "src/new.py"
    assert not check_review(pr, analysis, draft).findings
    file.status = "removed"
    file.path = "src/parser.py"
    file.previous_path = None
    file.new_content = None
    file.patch = "@@ -1,2 +0,0 @@\n-def parse(text):\n-    return text\n"
    item.location.path = file.path
    assert check_review(pr, analysis, draft).findings[0].location.side == "old"


def test_unchanged_line_requires_verified_changed_function(inputs):
    pr, analysis, draft = inputs
    analysis.findings.clear()
    item = draft.findings[0]
    item.location.start_line = item.location.end_line = 1
    item.evidence = "def parse(text):"
    assert check_review(pr, analysis, draft).findings
    analysis.functions.clear()
    assert not check_review(pr, analysis, draft).findings
    analysis.functions = list(locate_changed_functions(pr.files[0]).functions)
    for function in analysis.functions:
        function.context = "forged function context"
    result = check_review(pr, analysis, draft)
    assert not result.findings and result.incomplete


def test_valid_ai_finding_is_server_labelled_and_deduplicated(inputs):
    pr, analysis, draft = inputs
    analysis.findings.clear()
    draft.findings.append(draft.findings[0].model_copy(deep=True))
    result = check_review(pr, analysis, draft)
    assert not result.incomplete and len(result.findings) == 1
    assert result.findings[0].source == "ai" and result.findings[0].rule_id is None


def test_distinct_categories_and_sides_are_preserved(inputs):
    pr, analysis, draft = inputs
    draft.findings[0].category = "different_risk"
    other = draft.findings[0].model_copy(deep=True)
    other.location.side = "old"
    other.evidence = "return text"
    draft.findings.append(other)
    result = check_review(pr, analysis, draft)
    assert len(result.findings) == 3 and not result.incomplete


def test_model_failure_retains_verified_static_results_without_success_claim(inputs):
    pr, analysis, _ = inputs
    result = check_review(
        pr,
        analysis,
        None,
        model_error=ErrorDetail(code="LLM_TIMEOUT", message="PRIVATE_REMOTE_TEXT", retryable=True),
    )
    assert result.incomplete and result.findings == tuple(analysis.findings)
    assert "LLM_TIMEOUT" in {item.code for item in result.diagnostics}
    assert "PRIVATE_REMOTE_TEXT" not in str(result.diagnostics)
    assert not hasattr(result, "status")
    analysis.findings.clear()
    assert check_review(
        pr, analysis, None, model_error=ErrorDetail(code="X", message="X")
    ).incomplete


def test_partial_and_truncated_coverage_remain_incomplete(inputs):
    pr, analysis, draft = inputs
    analysis.status = "partial"
    pr.files[0].patch_truncated = True
    result = check_review(pr, analysis, draft)
    assert result.incomplete and result.findings


def test_invalid_static_evidence_is_not_blindly_trusted(inputs):
    pr, analysis, draft = inputs
    analysis.findings[0].evidence = "fiction"
    result = check_review(pr, analysis, draft)
    assert result.incomplete and result.findings[0].source == "ai"
    assert "STATIC_FINDING_REJECTED" in {item.code for item in result.diagnostics}


def test_empty_valid_draft_is_not_a_safety_guarantee(inputs):
    pr, analysis, draft = inputs
    analysis.findings.clear()
    draft.findings.clear()
    result = check_review(pr, analysis, draft)
    assert not result.findings and not result.incomplete
    assert not hasattr(result, "summary")  # Do not promote unverified model safety claims.


@pytest.mark.parametrize("case", ["sha", "failed"])
def test_upstream_failures_stop_validation(inputs, case):
    if case == "sha":
        inputs[1].head_sha = "c" * 40
    else:
        inputs[1].status = "failed"
    with pytest.raises(ModuleError):
        check_review(*inputs)


def test_ambiguous_duplicate_paths_are_rejected(inputs):
    pr, analysis, draft = inputs
    pr.files.append(pr.files[0].model_copy(deep=True))
    result = check_review(pr, analysis, draft)
    assert result.incomplete and not result.findings
    assert "EVIDENCE_PATH_AMBIGUOUS" in {item.code for item in result.diagnostics}


def test_crlf_is_normalized_without_stripping_indentation_inside_quotes(inputs):
    pr, analysis, draft = inputs
    for file in pr.files:
        file.old_content = file.old_content.replace("\n", "\r\n")
        file.new_content = file.new_content.replace("\n", "\r\n")
    assert not check_review(pr, analysis, draft).incomplete


def test_nonexistent_side_does_not_create_complete_coverage(inputs):
    inputs[0].files[0].status = "added"
    inputs[1].functions.clear()
    result = check_review(*inputs)
    assert result.incomplete and result.findings
    assert "EVIDENCE_SIDE_INVALID" in {item.code for item in result.diagnostics}


def test_mock_http_to_draft_to_evidence_gate(inputs):
    pr, analysis, draft = inputs
    draft.findings[0].category = "additional_risk"
    bad = draft.findings[0].model_copy(deep=True)
    bad.location.start_line = bad.location.end_line = 999
    draft.findings.append(bad)

    def handler(request):
        return httpx.Response(
            200,
            json={
                "model": "synthetic-model",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": draft.model_dump_json(),
                        },
                    }
                ],
            },
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = DeepSeekProvider(
                client,
                ReviewerSettings(
                    _env_file=None,
                    enabled=True,
                    api_key="synthetic-key",
                ),
            )
            reply = await provider.generate(build_model_input(pr, analysis))
            assert len(reply.draft.findings) == 2  # Structure alone accepts line 999.
            return check_review(pr, analysis, reply.draft)

    result = asyncio.run(run())
    assert result.incomplete and len(result.findings) == 2
    assert [item.source for item in result.findings] == ["static", "ai"]
    assert all(item.location.end_line == 2 for item in result.findings)
