"""GitHub 总体评论发布器，由调用方管理认证客户端。"""

import asyncio
import hashlib
import json
import re
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import Field, ValidationError, model_validator

from app.core.errors import ModuleError
from app.integrations.github import (
    API_ROOT,
    GitHubGateway,
    _get_json,
    _http_error,
    _validate_number,
    _validate_repository,
)
from app.schemas.models import CommitSHA, PullRequestData, RepositoryName, ReviewReport, Schema
from app.services.contracts import ReserveCommentWrite

MARKER = "<!-- coderisk:summary:v1 -->"
STATE_PREFIX = "<!-- coderisk:report:v1 "
MAX_BODY_BYTES = 60_000


class CommentState(Schema):
    task_id: UUID
    repository: RepositoryName = Field(max_length=255)
    pr_number: int = Field(gt=0, strict=True)
    base_sha: CommitSHA
    head_sha: CommitSHA
    generated_at: datetime

    @model_validator(mode="after")
    def aware_time(self):
        if self.generated_at.tzinfo is None or self.generated_at.utcoffset() is None:
            raise ValueError("Publication requires an aware timestamp")
        return self


def _state(pr: PullRequestData, report: ReviewReport) -> CommentState:
    return CommentState(
        task_id=report.task_id,
        repository=pr.repository.lower(),
        pr_number=pr.number,
        base_sha=report.base_sha,
        head_sha=report.head_sha,
        generated_at=report.generated_at,
    )


def _block(value: str, maximum: int) -> str:
    # All untrusted text stays inside an unbreakable Markdown code fence: no
    # rendered HTML, links, image embeds or @mentions from PR/model prose.
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = "".join(c for c in value if c in "\n\t" or ord(c) >= 32)
    value = value.encode("utf-8", errors="replace").decode("utf-8")
    if len(value) > maximum:
        value = value[:maximum] + "\n[内容已截断]"
    fence = "`" * max(3, 1 + max((len(s) for s in re.findall(r"`+", value)), default=0))
    return f"{fence}text\n{value}\n{fence}\n"


def render_summary(pr: PullRequestData, report: ReviewReport) -> str:
    if (
        report.is_mock
        or report.status == "failed"
        or (report.base_sha, report.head_sha) != (pr.base_sha, pr.head_sha)
    ):
        raise ModuleError(
            "REPORT_NOT_PUBLISHABLE", "Report cannot be rendered for publication", status_code=422
        )
    state = _state(pr, report)
    metadata = STATE_PREFIX + state.model_dump_json() + " -->"
    status = "审查不完整（degraded）" if report.status == "degraded" else "审查已完成"
    body = f"{MARKER}\n{metadata}\n\n## CodeRisk 风险审查\n\n**{status}**\n\n"
    body += (
        f"任务：`{report.task_id}`\n\nBase：`{report.base_sha}`\n\nHead：`{report.head_sha}`\n\n"
    )
    body += "候选问题须人工复核；空发现不代表代码正确或安全。\n\n### 摘要\n\n"
    body += _block(report.summary, 2000)
    if report.diagnostics or report.error:
        body += "\n### 限制与诊断\n\n"
        details = [f"{d.code}: {d.message}" for d in report.diagnostics[:5]]
        if report.error:
            # ErrorDetail messages follow the caller-sanitized public contract.
            details.append(f"{report.error.code}: {report.error.message}")
        body += _block("\n".join(details), 2000)
        if len(report.diagnostics) > 5:
            body += "其余诊断请在任务报告中查看。\n"
    footer = "\n---\n本评论是受限摘要，请按任务 ID 在 Dashboard 查询完整报告。\n"
    count = 0
    for item in report.findings:
        loc = item.location
        section = f"\n### 候选问题 {count + 1}\n\n"
        severity = {"low": "低风险", "medium": "中风险", "high": "高风险", "critical": "严重"}[
            item.severity.value
        ]
        source = "静态规则" if item.source == "static" else "AI 候选意见"
        section += _block(
            f"{severity} | {source}\n"
            f"{loc.path}:{loc.start_line}-{loc.end_line} ({loc.side})\n"
            f"{item.category}\n规则：{item.rule_id or '-'}",
            1400,
        )
        for label, text, limit in (
            ("原因", item.reason, 1600),
            ("代码证据", item.evidence, 4000),
            ("建议", item.suggestion, 1600),
        ):
            section += f"\n**{label}**\n\n" + _block(text, limit)
        if len((body + section + footer).encode("utf-8")) > MAX_BODY_BYTES - 300:
            break
        body += section
        count += 1
    body += f"\n已展示 {count}/{len(report.findings)} 条候选问题。\n"
    return body + footer


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _uncertain() -> ModuleError:
    return ModuleError(
        "GITHUB_PUBLICATION_UNCERTAIN",
        "Publication outcome is uncertain; reconcile existing comments before retrying",
        retryable=True,
    )


class PublishingGitHubGateway(GitHubGateway):
    """基于认证账号发布总体评论，应用入口可注入持久化写入回调。"""

    def __init__(self, *args, max_comment_pages: int = 10, **kwargs):
        super().__init__(*args, **kwargs)
        if type(max_comment_pages) is not int or not 1 <= max_comment_pages <= 20:
            raise ValueError("Comment page budget must be between 1 and 20")
        self._max_comment_pages = max_comment_pages
        self._publication_lock = asyncio.Lock()
        self._uncertain_creates: set[tuple[str, int]] = set()

    async def check_current_snapshot(self, pr: PullRequestData) -> None:
        _validate_repository(pr.repository)
        _validate_number(pr.number)
        if pr.repository.casefold() not in self._allowed:
            raise ModuleError(
                "REPOSITORY_NOT_ALLOWED", "Repository is not allowed", status_code=403
            )
        await self._current(pr)

    async def reconcile_publication(self, pr: PullRequestData, digest: str) -> str | None:
        """只读取并核对当前自动化身份名下的唯一总体评论。"""
        try:
            async with asyncio.timeout(self._limits.snapshot_timeout):
                try:
                    await self.check_current_snapshot(pr)
                except ModuleError as error:
                    if error.code != "STALE_SNAPSHOT":
                        raise
                    # 只读确认历史写入时允许 PR 已经推进或关闭。
                comments = await self._owned_comments(pr, await self._actor())
                if len(comments) == 1:
                    comment, _ = comments[0]
                    if _digest(comment["body"]) == digest:
                        return comment["html_url"]
                return None
        except TimeoutError:
            raise ModuleError("GITHUB_TIMEOUT", "Publication reconciliation timed out") from None

    async def _actor(self) -> int:
        user = await _get_json(self._client, "/user", limits=self._limits)
        if not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0:
            raise ModuleError("GITHUB_INVALID_RESPONSE", "Authenticated user is unavailable")
        return user["id"]

    async def _current(self, pr: PullRequestData) -> None:
        data = await _get_json(
            self._client, f"/repos/{pr.repository}/pulls/{pr.number}", limits=self._limits
        )
        try:
            if (
                type(data["number"]) is not int
                or data["number"] != pr.number
                or data["base"]["repo"]["full_name"].casefold() != pr.repository.casefold()
            ):
                raise ModuleError("GITHUB_INVALID_RESPONSE", "PR identity does not match")
            matches = (data["base"]["sha"], data["head"]["sha"]) == (pr.base_sha, pr.head_sha)
            active = (
                data["state"] == "open"
                and data["draft"] is False
                and data.get("merged") is not True
            )
        except (KeyError, TypeError, AttributeError):
            raise ModuleError("GITHUB_INVALID_RESPONSE", "PR metadata is incomplete") from None
        if not matches or not active:
            raise ModuleError(
                "STALE_SNAPSHOT",
                "PR state or snapshot no longer matches the report",
                status_code=409,
            )

    def _comment(self, data: dict, pr: PullRequestData, actor: int) -> CommentState:
        try:
            if (
                type(data["id"]) is not int
                or data["id"] <= 0
                or type(data["user"]["id"]) is not int
                or data["user"]["id"] != actor
            ):
                raise ValueError
            url = urlsplit(data["html_url"])
            expected = {
                f"/{pr.repository}/pull/{pr.number}",
                f"/{pr.repository}/issues/{pr.number}",
            }
            if (
                url.scheme != "https"
                or url.netloc != "github.com"
                or url.query
                or url.path.casefold() not in {s.casefold() for s in expected}
                or url.fragment != f"issuecomment-{data['id']}"
            ):
                raise ValueError
            first, second, *_ = data["body"].splitlines()
            if (
                first != MARKER
                or not second.startswith(STATE_PREFIX)
                or not second.endswith(" -->")
            ):
                raise ValueError
            state = CommentState.model_validate_json(second[len(STATE_PREFIX) : -4])
            if (state.repository.casefold(), state.pr_number) != (
                pr.repository.casefold(),
                pr.number,
            ):
                raise ValueError
            return state
        except (KeyError, TypeError, ValueError, AttributeError, ValidationError):
            raise ModuleError(
                "GITHUB_COMMENT_STATE_INVALID", "System comment data is invalid"
            ) from None

    async def _owned_comments(
        self, pr: PullRequestData, actor: int
    ) -> list[tuple[dict, CommentState]]:
        found = []
        for page in range(1, self._max_comment_pages + 1):
            data = await _get_json(
                self._client,
                f"/repos/{pr.repository}/issues/{pr.number}/comments",
                params={"per_page": 100, "page": page},
                limits=self._limits,
            )
            if not isinstance(data, list) or len(data) > 100:
                raise ModuleError("GITHUB_INVALID_RESPONSE", "Comment list is invalid")
            for comment in data:
                if not isinstance(comment, dict):
                    raise ModuleError("GITHUB_INVALID_RESPONSE", "Comment list is invalid")
                author, body = comment.get("user"), comment.get("body")
                if (
                    isinstance(author, dict)
                    and type(author.get("id")) is int
                    and author.get("id") == actor
                    and isinstance(body, str)
                    and body.splitlines()[:1] == [MARKER]
                ):
                    found.append((comment, self._comment(comment, pr, actor)))
            if len(data) < 100:
                return found
        raise ModuleError(
            "GITHUB_COMMENT_LIMIT", "Comment pagination budget reached; no write performed"
        )

    async def _write(
        self,
        method: str,
        path: str,
        body: str,
        pr: PullRequestData,
        actor: int,
        comment_id: int | None,
    ) -> str:
        key = (pr.repository.casefold(), pr.number)
        if method == "POST":
            self._uncertain_creates.add(key)
        try:
            async with self._client.stream(
                method,
                API_ROOT + path,
                json={"body": body},
                headers={
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=self._limits.request_timeout,
                follow_redirects=False,
            ) as response:
                rejected = (
                    response.status_code not in (200, 201, 408) and response.status_code < 500
                )
                if rejected:
                    self._uncertain_creates.discard(key)  # Definite rejection; no comment created.
                if not rejected and response.status_code != (201 if method == "POST" else 200):
                    raise _uncertain()
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > self._limits.max_response_bytes:
                        if rejected:
                            raise _http_error(response.status_code, response.headers, b"")
                        raise _uncertain()
                    raw.extend(chunk)
                if rejected:
                    raise _http_error(response.status_code, response.headers, bytes(raw))
            try:
                data = json.loads(raw)
                self._comment(data, pr, actor)
                if data["body"] != body or (comment_id is not None and data["id"] != comment_id):
                    raise ValueError
            except (TypeError, ValueError, KeyError, ModuleError):
                raise _uncertain() from None
            self._uncertain_creates.discard(key)
            return data["html_url"]
        except (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout):
            self._uncertain_creates.discard(key)
            raise ModuleError(
                "GITHUB_WRITE_NOT_SENT", "Could not send the comment write", retryable=True
            ) from None
        except httpx.RequestError:
            raise _uncertain() from None

    async def publish_report(
        self,
        pr: PullRequestData,
        report: ReviewReport,
        *,
        reserve_write: ReserveCommentWrite | None = None,
    ) -> str:
        if not isinstance(pr, PullRequestData) or not isinstance(report, ReviewReport):
            raise ModuleError(
                "INVALID_PUBLICATION_INPUT", "Publication input is invalid", status_code=422
            )
        _validate_repository(pr.repository)
        _validate_number(pr.number)
        if pr.repository.casefold() not in self._allowed:
            raise ModuleError(
                "REPOSITORY_NOT_ALLOWED", "Repository is not allowed", status_code=403
            )
        try:
            # Revalidate unchecked model_copy/mutations before any network operation.
            pr = PullRequestData.model_validate(pr.model_dump(warnings=False))
            report = ReviewReport.model_validate(report.model_dump(warnings=False))
            _state(pr, report)
        except (ValueError, TypeError):
            raise ModuleError(
                "INVALID_PUBLICATION_INPUT", "Publication input is invalid", status_code=422
            ) from None
        if (
            report.is_mock
            or report.status == "failed"
            or (report.base_sha, report.head_sha) != (pr.base_sha, pr.head_sha)
        ):
            raise ModuleError(
                "REPORT_NOT_PUBLISHABLE",
                "Report cannot be published for this snapshot",
                status_code=422,
            )
        key = (pr.repository.casefold(), pr.number)
        try:
            async with asyncio.timeout(self._limits.snapshot_timeout):
                async with self._publication_lock:
                    return await self._publish(pr, report, key, reserve_write)
        except TimeoutError:
            if reserve_write is not None or key in self._uncertain_creates:
                raise _uncertain() from None
            raise ModuleError("GITHUB_TIMEOUT", "Publication timed out", retryable=True) from None

    async def _publish(
        self,
        pr: PullRequestData,
        report: ReviewReport,
        key: tuple[str, int],
        reserve_write: ReserveCommentWrite | None,
    ) -> str:
        await self._current(pr)
        actor = await self._actor()
        comments = await self._owned_comments(pr, actor)
        if len(comments) > 1:
            raise ModuleError(
                "GITHUB_COMMENT_AMBIGUOUS",
                "Multiple system comments require reconciliation",
                status_code=409,
            )
        body = render_summary(pr, report)
        if comments:
            comment, state = comments[0]
            if state.generated_at > report.generated_at or (
                state.generated_at == report.generated_at and state.task_id != report.task_id
            ):
                raise ModuleError(
                    "STALE_REPORT",
                    "A newer or incomparable report is already published",
                    status_code=409,
                )
        else:
            comment = None

        same_body = comment is not None and comment["body"] == body
        if reserve_write is not None:
            reserved = await reserve_write(
                report.task_id,
                _digest(comment["body"]) if comment else None,
                None if same_body else _digest(body),
            )
            await self._current(pr)
            if not reserved:
                raise _uncertain()
        else:
            if comment is None and key in self._uncertain_creates:
                raise _uncertain()
            await self._current(pr)
        if comment:
            self._uncertain_creates.discard(key)
            if same_body:
                return comment["html_url"]
            method, path, comment_id = (
                "PATCH",
                f"/repos/{pr.repository}/issues/comments/{comment['id']}",
                comment["id"],
            )
        else:
            method, path, comment_id = (
                "POST",
                f"/repos/{pr.repository}/issues/{pr.number}/comments",
                None,
            )

        if reserve_write is None:
            return await self._write(method, path, body, pr, actor, comment_id)
        try:
            return await self._write(method, path, body, pr, actor, comment_id)
        except ModuleError as error:
            if error.code not in ("GITHUB_WRITE_NOT_SENT", "GITHUB_PUBLICATION_UNCERTAIN"):
                raise
            if error.code == "GITHUB_WRITE_NOT_SENT":
                # 只有确认未发送时才可再写，先重新核对评论和快照。
                found = await self._owned_comments(pr, actor)
                await self._current(pr)
                current_comments = [item for item, _ in found]
                if len(current_comments) == 1 and current_comments[0]["body"] == body:
                    return current_comments[0]["html_url"]
                if current_comments != ([comment] if comment is not None else []):
                    raise ModuleError(
                        "GITHUB_COMMENT_AMBIGUOUS", "The comment changed before retry"
                    ) from None
                try:
                    return await self._write(method, path, body, pr, actor, comment_id)
                except ModuleError as retry_error:
                    if retry_error.code != "GITHUB_PUBLICATION_UNCERTAIN":
                        raise
            return await self._confirm_write(pr, actor, body, comment_id)

    async def _confirm_write(
        self, pr: PullRequestData, actor: int, body: str, comment_id: int | None
    ) -> str:
        # 可能写入时只读回核实。SQLite 在无法确认时保留意图。
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(0.2)
            try:
                found = await self._owned_comments(pr, actor)
            except ModuleError:
                continue
            if len(found) == 1:
                comment, _ = found[0]
                if comment["body"] == body and (comment_id is None or comment["id"] == comment_id):
                    self._uncertain_creates.discard((pr.repository.casefold(), pr.number))
                    return comment["html_url"]
        raise _uncertain()
