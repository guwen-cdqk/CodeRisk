"""B-03 implementation of the synchronous CodeAnalyzer contract."""

from app.analyzers.python_ast import ASTLimits, _analyze_file, _python_paths
from app.analyzers.rules import find_static_issues
from app.schemas.models import AnalysisResult, Diagnostic, PullRequestData


class PythonCodeAnalyzer:
    """Analyze a fixed PR snapshot using local, configurable analysis budgets."""

    def __init__(
        self,
        *,
        ast_limits: ASTLimits | None = None,
        max_python_files: int = 10,
        max_findings: int = 100,
    ) -> None:
        for name, value in (("max_python_files", max_python_files), ("max_findings", max_findings)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.ast_limits = ast_limits if ast_limits is not None else ASTLimits()
        self.max_python_files = max_python_files
        self.max_findings = max_findings

    def analyze(self, pr: PullRequestData) -> AnalysisResult:
        result = AnalysisResult(head_sha=pr.head_sha, status="complete")
        files = sorted(
            (file for file in pr.files if any(_python_paths(file).values())),
            key=lambda file: (file.path, file.previous_path or ""),
        )
        if not files:
            result.diagnostics.append(
                Diagnostic(code="NO_PYTHON_FILES", message="No changed Python files to analyze.")
            )
            return result

        has_coverage = False
        context_left = self.ast_limits.max_total_context_chars
        finding_limit_reached = False
        context_limit_reached = False
        seen_findings: set[tuple[str, int, int, str | None]] = set()
        if len(files) > self.max_python_files:
            result.diagnostics.append(
                Diagnostic(
                    code="PYTHON_FILE_LIMIT",
                    message=f"{len(files) - self.max_python_files} Python files were skipped.",
                )
            )
        for file in files[: self.max_python_files]:
            # ChangedFile validates path syntax, while SourceLocation also caps its length.
            if any(path is not None and len(path) > 1024 for path in _python_paths(file).values()):
                result.diagnostics.append(
                    Diagnostic(code="SOURCE_PATH_LIMIT", message="A Python file path is too long.")
                )
                continue

            analysis, sides = _analyze_file(file, self.ast_limits)
            has_coverage |= analysis.complete or bool(sides)
            for diagnostic in analysis.diagnostics:
                if diagnostic.code == "HUNK_HEADER_INVALID":
                    diagnostic = diagnostic.model_copy(
                        update={"message": "The diff contains an invalid hunk header."}
                    )
                result.diagnostics.append(diagnostic)

            for function in analysis.functions:
                size = len(function.context)
                if size <= context_left:
                    context_left -= size
                    result.functions.append(function)
                elif not context_limit_reached:
                    result.diagnostics.append(
                        Diagnostic(
                            code="PR_CONTEXT_LIMIT",
                            message="Some function contexts exceeded the total PR budget.",
                            path=file.path,
                        )
                    )
                    context_limit_reached = True

            for side in sides:
                if finding_limit_reached:
                    break
                for finding in find_static_issues(side):
                    location = finding.location
                    key = (location.path, location.start_line, location.end_line, finding.rule_id)
                    if key in seen_findings:
                        continue
                    if len(result.findings) == self.max_findings:
                        result.diagnostics.append(
                            Diagnostic(
                                code="FINDING_LIMIT",
                                message="Some static findings exceeded the total PR budget.",
                                path=side.path,
                            )
                        )
                        finding_limit_reached = True
                        break
                    seen_findings.add(key)
                    result.findings.append(finding)

        result.findings.sort(
            key=lambda item: (
                item.location.path,
                item.location.start_line,
                item.location.end_line,
                item.rule_id or "",
            )
        )
        if result.diagnostics:
            result.status = "partial" if has_coverage else "failed"
        return result
