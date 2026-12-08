"""C-03 evidence gate. A checked candidate is still not proof that a risk is real."""

from dataclasses import dataclass

from app.analyzers.diff import parse_patch
from app.core.errors import ModuleError
from app.reviewers.provider import ReviewDraft
from app.schemas.models import (
    AnalysisResult,
    Diagnostic,
    ErrorDetail,
    Finding,
    PullRequestData,
    SourceLocation,
)


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _fits(text: str, limit: int) -> bool:
    try:
        return len(text) <= limit and len(text.encode("utf-8")) <= limit
    except UnicodeEncodeError:
        return False


@dataclass(frozen=True)
class CheckedReview:
    """Internal result, not a publishable ReviewReport or a new public task status."""

    findings: tuple[Finding, ...]
    diagnostics: tuple[Diagnostic, ...]
    incomplete: bool


@dataclass(frozen=True)
class _Side:
    lines: list[str]
    changed: set[int]


def check_review(
    pr: PullRequestData,
    analysis: AnalysisResult,
    draft: ReviewDraft | None,
    *,
    model_error: ErrorDetail | None = None,
) -> CheckedReview:
    """Validate quotes/locations/change scope, then conservatively deduplicate.

    Reuses B-01's pure file-level parser; never runs PR code or asks a model.
    None means a model failure and requires an explicit safe error. Report/status
    assembly uses the shared degraded contract; never turn incomplete into success.
    """
    if analysis.head_sha != pr.head_sha:
        raise ModuleError(
            "ANALYSIS_SHA_MISMATCH", "Analysis does not match the PR", status_code=422
        )
    if analysis.status == "failed":
        raise ModuleError("ANALYSIS_FAILED", "Cannot review a failed analysis", status_code=422)
    if (draft is None) != (model_error is not None):
        raise ValueError("Provide a draft or an explicit model error, exclusively")
    diagnostics = [item.model_copy(deep=True) for item in analysis.diagnostics]
    incomplete = analysis.status != "complete"

    def diagnose(code: str, path: str | None = None) -> None:
        nonlocal incomplete
        incomplete = True
        # No source, model prose, raw exception or credential is copied into messages.
        diagnostics.append(
            Diagnostic(code=code, message="Review coverage is incomplete", path=path)
        )

    sides: dict[tuple[str, str], _Side] = {}
    claimed: set[tuple[str, str]] = set()
    for file in pr.files:
        old_path = file.previous_path or file.path
        if not (file.path.endswith(".py") or old_path.endswith(".py")):
            continue
        patch = file.patch
        if patch is not None and not _fits(patch, 1_048_576):
            diagnose("EVIDENCE_PATCH_LIMIT", file.path)
            continue
        parsed = parse_patch(file.path, patch, truncated=file.patch_truncated)
        if parsed.diagnostics:
            diagnose("EVIDENCE_PATCH_INCOMPLETE", file.path)
        if (file.status == "added" and parsed.removed_line_numbers) or (
            file.status == "removed" and parsed.added_line_numbers
        ):
            diagnose("EVIDENCE_SIDE_INVALID", file.path)
        for side, path, content, exists in (
            ("old", old_path, file.old_content, file.status != "added"),
            ("new", file.path, file.new_content, file.status != "removed"),
        ):
            if not exists or not path.endswith(".py"):
                continue
            if side == "old" and file.status == "renamed" and file.previous_path is None:
                diagnose("EVIDENCE_OLD_PATH_MISSING", path)
                continue
            key = (side, path)
            if key in claimed:
                sides.pop(key, None)
                diagnose("EVIDENCE_PATH_AMBIGUOUS", path)
                continue
            claimed.add(key)
            if content is None:
                diagnose("EVIDENCE_SOURCE_MISSING", path)
                continue
            if not _fits(content, 204_800):
                diagnose("EVIDENCE_SOURCE_LIMIT", path)
                continue
            lines = _lf(content).split("\n")
            if lines[-1] == "":
                lines.pop()
            mismatch = False
            changed = set()
            for hunk in parsed.hunks:
                for line in hunk.lines:
                    number = line.old_line_no if side == "old" else line.new_line_no
                    if number is None:
                        continue
                    if number < 1 or number > len(lines) or lines[number - 1] != line.text:
                        mismatch = True
                    if line.kind == ("removed" if side == "old" else "added"):
                        changed.add(number)
            if mismatch:
                diagnose("EVIDENCE_DIFF_SOURCE_MISMATCH", path)
                continue
            sides[key] = _Side(lines, changed)

    # B's function contexts are usable only if their entire range matches source
    # and contains a known edit. Do not accept stale/forged context as evidence.
    scopes: dict[tuple[str, str], list[SourceLocation]] = {}
    for function in analysis.functions:
        loc = function.location
        key = (loc.side, loc.path)
        source = sides.get(key)
        if source is None or loc.end_line > len(source.lines):
            diagnose("EVIDENCE_FUNCTION_INVALID", loc.path)
            continue
        actual = "\n".join(source.lines[loc.start_line - 1 : loc.end_line])
        if _lf(function.context).removesuffix("\n") != actual:
            diagnose("EVIDENCE_FUNCTION_INVALID", loc.path)
            continue
        if any(loc.start_line <= line <= loc.end_line for line in source.changed):
            scopes.setdefault(key, []).append(loc)

    def valid(finding: Finding) -> bool:
        loc = finding.location
        key = (loc.side, loc.path)
        source = sides.get(key)
        if source is None or loc.end_line > len(source.lines):
            return False
        actual = "\n".join(source.lines[loc.start_line - 1 : loc.end_line]).strip()
        evidence = _lf(finding.evidence).strip()
        if not actual or not evidence:
            return False
        if finding.source == "static":
            # B bounds its literal excerpt, while location covers the whole AST
            # construct. Source/patch/range/scope checks still apply to that range.
            if evidence not in actual:
                return False
        elif loc.end_line - loc.start_line + 1 > 50 or evidence != actual:
            # AI must quote its complete claimed range, per the prompt contract.
            return False
        direct = any(loc.start_line <= line <= loc.end_line for line in source.changed)
        contextual = any(
            scope.start_line <= loc.start_line <= loc.end_line <= scope.end_line
            for scope in scopes.get(key, [])
        )
        return direct or contextual

    candidates = [item.model_copy(deep=True) for item in analysis.findings]
    if draft is None:
        diagnose("MODEL_REVIEW_UNAVAILABLE")
        # The public ErrorDetail contract requires caller-sanitized messages;
        # preserve only the error code here, not arbitrary remote message text.
        diagnostics.append(Diagnostic(code=model_error.code, message="Model review did not finish"))
    else:
        candidates.extend(Finding(**item.model_dump(), source="ai") for item in draft.findings)
    kept: list[Finding] = []
    seen = set()
    rule_categories = {
        "PY-EVAL-001": "unsafe_dynamic_execution",
        "PY-EXEC-001": "unsafe_dynamic_execution",
        "PY-DEFAULT-001": "mutable_default_argument",
        "PY-EXCEPT-001": "bare_except",
    }
    for index, finding in enumerate(candidates):
        upstream = index < len(analysis.findings)
        if (upstream and finding.source != "static") or not valid(finding):
            diagnose(
                "STATIC_FINDING_REJECTED" if upstream else "AI_FINDING_REJECTED",
                finding.location.path,
            )
            continue
        loc = finding.location
        identity = (
            finding.category,
            loc.path,
            loc.side,
            loc.start_line,
            loc.end_line,
            _lf(finding.evidence).strip(),
        )
        if identity in seen:
            continue
        if finding.source == "ai":
            # A model often quotes a whole function for an existing rule hit.
            # Only fold a known rule category with ONE verified contained anchor.
            # Ambiguous multiple anchors and other categories remain independent.
            anchors = [
                item
                for item in kept
                if item.source == "static"
                and rule_categories.get(item.rule_id) == item.category == finding.category
                and (item.location.path, item.location.side) == (loc.path, loc.side)
                and loc.start_line
                <= item.location.start_line
                <= item.location.end_line
                <= loc.end_line
                and _lf(item.evidence).strip() in _lf(finding.evidence).strip()
            ]
            if len(anchors) == 1:
                notice = Diagnostic(
                    code="DUPLICATE_FINDING_MERGED",
                    message="AI candidate grouped with one static rule anchor; static kept",
                    path=loc.path,
                )
                if notice not in diagnostics:
                    diagnostics.append(notice)
                continue
        seen.add(identity)
        kept.append(finding.model_copy(deep=True))
    return CheckedReview(tuple(kept), tuple(diagnostics), incomplete)
