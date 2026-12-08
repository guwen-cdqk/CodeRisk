# GitHub 总体评论发布器

本轮由 C 接手报告排版与 GitHub 评论创建/更新。实现位于 `backend/app/integrations/github_comments.py`；`PublishingGitHubGateway` 继承 A-01 的只读获取器，实现现有 `GitHubGateway.publish_report(pr, report) -> str` 端口。

默认 main 已使用该完整网关，PR 获取行为不变。**现有协调器尚未在 finish 后自动调用发布端口，也没有持久化发布状态的新方法。** A 继续负责这两步及发布重试/中断恢复；本轮没有替换调度和数据库流程，没有向真实 PR 发送评论。

## 调用与凭证

发布器使用调用方提供的、已带认证头的 HTTPX AsyncClient；与 A-01 一样，调用方负责生命周期。不调用模型、不创建任务、不写数据库、不关闭外部传入的 client。

```python
from app.integrations.github_comments import PublishingGitHubGateway
from app.services.contracts import GitHubGateway

# authenticated_client 已在应用生命周期内创建；不要在 PR 数据中提供 token/endpoint。
publisher: GitHubGateway = PublishingGitHubGateway(
    authenticated_client,
    allowed_repositories=frozenset({"owner/repo"}),
)
# 先从任务库取得固定快照与已保存报告，再调用：
# comment_url = await publisher.publish_report(pr, report)
```

保持同一发布器实例处理发布/对账，禁止为了绕过不确定状态每次重建实例。客户端应禁用传输层自动重试。默认网关实例由 main 生命周期管理；测试和单独脚本显式传入同类实例。

首版通过 `GET /user` 识别当前评论作者，因此支持 PAT 和用户访问令牌，暂不支持 GitHub App installation token 的身份识别。推荐限定测试仓库的 fine-grained PAT，PR 读写和原 A-01 所需的源码读取权限；不要扩大到所有仓库。官方说明：[用户身份](https://docs.github.com/en/rest/users/users#get-the-authenticated-user)、[总体评论 API](https://docs.github.com/en/rest/issues/comments)。

## 发布行为

1. 在网络请求前复验报告和快照，拒绝白名单外仓库、Mock、failed、双 SHA 不匹配和无时区时间。
2. 检查当前 PR 打开且非 Draft，repository/编号/base/head 均匹配；通过 `/user` 取得当前作者 ID。
3. 分页查找当前作者且首行为 `<!-- coderisk:summary:v1 -->` 的评论，验证第二行版本化元数据和 GitHub URL。正文中的引用标记、其他作者和普通人工评论不修改。不删除评论。
4. 没有已有评论则 POST，有且只有一条则更新同一评论；正文相同时只返回原 URL。多个同身份系统评论或损坏元数据报错，交由人工/恢复流程核对。
5. 已发布时间更新的报告不被旧报告覆盖；同一时间但不同任务无法比较时也拒绝。返回或写入前再次检查 PR 快照；无法对 GitHub 的 PR 更新与评论写入做跨资源原子锁，正文始终标出完整双 SHA。

摘要显示 completed/degraded、任务 ID、base/head、限制、候选的位置/原因/证据/建议，强调人工复核和空发现不保证安全。所有 PR/模型文本放入动态长度代码围栏，避免执行 HTML、嵌入链接图片或发出 @mentions。正文限制在 60,000 UTF-8 字节，字段和候选数量受限时说明截断；没有公开 Dashboard 地址就不拼 localhost 链接。

## 失败和幂等边界

同一实例串行发布，整个操作（含等待锁）受现有 GitHub 总超时限制。默认最多 10 页、每页 100 条；达到上限仍无法确认列表结束时拒绝写入。

写请求没有自动重试。POST 超时、取消、408/5xx、异常成功响应或成功响应超限，都可能表示远端已完成写入。实例保留“不确定创建”标记；再次调用先查列表，若已找到评论就对账/更新，仍未找到则返回不确定错误，不盲目再 POST。明确的 4xx 拒绝可以在权限/限流问题解决后重新调用。PATCH 是已知评论的更新，失败后同样先读现状。

该保护只限当前实例和进程；A 必须持久化发布阶段/不确定状态，并在重启后处理，不能将重建客户端视为安全重发许可。不承诺多 worker 或严格 exactly-once。若创建请求可能尚在远端执行，列表暂时为空不能证明“没有发布”。

| 错误 | A 的接入建议 |
|---|---|
| REPORT_NOT_PUBLISHABLE | Mock/失败报告不发布，保留 not_requested |
| STALE_SNAPSHOT / STALE_REPORT | 跳过可识别的过时结果，记录原因，不覆盖新结果 |
| GITHUB_FORBIDDEN / GITHUB_NOT_FOUND | 发布失败，报告仍可读，检查权限与资源 |
| GITHUB_RATE_LIMITED / GITHUB_TIMEOUT | 保留失败原因，按阶段对账后再重试 |
| GITHUB_PUBLICATION_UNCERTAIN | 可能已写入，先持久化未知结果并查询，不能直接重发创建 |
| GITHUB_COMMENT_AMBIGUOUS / GITHUB_COMMENT_STATE_INVALID / GITHUB_COMMENT_LIMIT | 不写入，核对重复/被编辑评论或分页预算 |

错误消息不包含远端响应正文、token 或源码。`retryable=true` 表示可恢复/可对账，不表示允许无条件再发 POST。

## A 还需接什么

- 为协调器提供明确的发布依赖；`finish(report)` 成功后，使用同任务的已保存 report 和 snapshot 调用本端口。不要在保存失败时发布。
- 保存 publication_status 的 pending/published/failed（或跳过后的 not_requested），按需保存 URL 和独立发布错误；公开字段变化须同步 Schema/TS/fixture。
- **不要把发布错误塞进现有 task.error。** 该字段与 report.error 对齐，查询时有一致性校验；应另建发布错误字段/记录，不能破坏已保存报告。
- 发布重试仅用原报告，不重新调用 B/模型；跨进程/重启的对账、恢复和过时检查仍由 A-04 管理。

## 验证范围

新增 37 项离线测试，覆盖创建/更新、并发重复、分页、人工评论/身份保护、CRLF、过时和歧义、403/429、POST/PATCH 超时对账、取消、总超时、响应上限和安全排版。另用真实 A-01/B/正式 Reviewer/SQLite 组合验证先保存再发布；GitHub 与模型输入均为合成数据。发布失败不会改变已保存报告。

全量 588 项后端测试通过；未使用真实 GitHub 凭证发评论、未新增模型调用。真实仓库发布验收须在指定 PR 和权限确认后另做，不将模拟结果标为真实成功。
