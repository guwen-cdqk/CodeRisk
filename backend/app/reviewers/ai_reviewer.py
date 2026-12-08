"""Official AIReviewer port, integrated locally against the confirmed A-03/Q-05 contract."""

import asyncio
import logging
from uuid import UUID

from app.core.errors import ModuleError
from app.reviewers.evidence import check_review
from app.reviewers.prompts import build_model_input
from app.reviewers.provider import (
    ModelProvider,
    ModelReply,
    ModelSettings,
    ReviewDraft,
    ReviewerSettings,
)
from app.schemas.models import (
    AnalysisResult,
    Diagnostic,
    ErrorDetail,
    PullRequestData,
    ReviewReport,
)

logger = logging.getLogger(__name__)
SAFE_FAILURE_CODES = frozenset(
    {
        "LLM_DISABLED",
        "LLM_NOT_CONFIGURED",
        "LLM_INVALID_INPUT",
        "LLM_TIMEOUT",
        "LLM_UNAVAILABLE",
        "LLM_AUTH_FAILED",
        "LLM_BALANCE_EXHAUSTED",
        "LLM_RATE_LIMITED",
        "LLM_REQUEST_REJECTED",
        "LLM_RESPONSE_TOO_LARGE",
        "LLM_INVALID_RESPONSE",
        "LLM_OUTPUT_TRUNCATED",
        "REVIEW_INPUT_TOO_LARGE",
        "NO_PYTHON_CHANGES",
        "ANALYSIS_PATH_MISMATCH",
    }
)


class AIReviewer:
    """No fetching, scheduling, persistence or publication. Client is caller-owned.

    Production composition explicitly injects a configured provider. Tests inject
    an offline provider; no external service is enabled merely by constructing this.
    """

    def __init__(self, provider: ModelProvider, settings: ModelSettings | None = None) -> None:
        self._provider = provider
        self._settings = (settings or ReviewerSettings()).model_copy(deep=True)

    async def review(
        self, task_id: UUID, pr: PullRequestData, analysis: AnalysisResult
    ) -> ReviewReport:
        # Preserve caller state even if consumer code mutates returned findings.
        pr = pr.model_copy(deep=True)
        analysis = analysis.model_copy(deep=True)
        if analysis.head_sha != pr.head_sha:
            raise ModuleError(
                "ANALYSIS_SHA_MISMATCH", "Analysis does not match the PR snapshot", status_code=422
            )
        if analysis.status == "failed":
            raise ModuleError("ANALYSIS_FAILED", "Cannot review a failed analysis", status_code=422)

        draft = None
        failure = None
        try:
            request = build_model_input(pr, analysis, max_chars=self._settings.max_input_chars)
            async with asyncio.timeout(self._settings.timeout_seconds) as deadline:
                reply = await self._provider.generate(request)
            if deadline.expired():
                raise TimeoutError
            if not isinstance(reply, ModelReply) or not isinstance(reply.draft, ReviewDraft):
                raise ModuleError("LLM_INVALID_RESPONSE", "Invalid model response")
            try:
                # A provider may return mutable or unchecked model_copy() data.
                draft = ReviewDraft.model_validate_json(
                    reply.draft.model_dump_json(warnings=False), strict=True
                )
            except (ValueError, TypeError):
                raise ModuleError("LLM_INVALID_RESPONSE", "Invalid model response") from None
        except TimeoutError:
            failure = ErrorDetail(code="LLM_TIMEOUT", message="AI review timed out", retryable=True)
        except ModuleError as error:
            code = error.code if error.code in SAFE_FAILURE_CODES else "LLM_FAILED"
            failure = ErrorDetail(
                code=code,
                message="AI review did not complete; see review limitations",
                retryable=error.retryable if code != "LLM_FAILED" else False,
            )
        except Exception:
            # Never publish raw SDK/HTTP exception messages or model prose.
            failure = ErrorDetail(code="LLM_FAILED", message="AI review did not complete")

        checked = check_review(pr, analysis, draft, model_error=failure)
        diagnostics = list(checked.diagnostics)
        if analysis.status == "partial" and not any(
            d.code == "ANALYSIS_PARTIAL" for d in diagnostics
        ):
            diagnostics.append(
                Diagnostic(
                    code="ANALYSIS_PARTIAL", message="Input analysis coverage was incomplete"
                )
            )
        diagnostics.append(
            Diagnostic(
                code="EVIDENCE_CHECKED",
                message="Quotes and change scope checked; risk judgments need human review",
            )
        )
        status = "degraded" if checked.incomplete else "completed"
        summary = (
            "审查不完整，已保留可核对的候选发现；请查看限制说明并人工复核。"
            if checked.incomplete
            else "已完成本次受限范围的审查与证据核对；候选问题仍需人工判断。"
        )
        if not checked.findings:
            summary += "未保留候选问题不代表代码正确或安全。"
        report = ReviewReport(
            task_id=task_id,
            base_sha=pr.base_sha,
            head_sha=pr.head_sha,
            status=status,
            summary=summary,
            findings=list(checked.findings),
            diagnostics=diagnostics,
            error=failure,
            is_mock=False,
        )
        logger.info(
            "review_checked task_id=%s status=%s findings=%d", task_id, status, len(report.findings)
        )
        return report
