# A-04 第一阶段 · GitHub 总体评论

## 启用

发布默认关闭。有发布授权时，在 SQLite 模式设置 `CODERISK_GITHUB_PUBLISH_ENABLED=true`，配置仓库允许列表和专用自动化账号的 `CODERISK_GITHUB_TOKEN`。凭证须支持读取当前 PR 和 `GET /user`，以及新增、编辑该账号的 PR 总体评论。本阶段以 `/user` 返回的数字账号 ID 识别作者。仅能使用安装令牌的 GitHub App 部署仍需适配。各发布进程使用同一个 SQLite 文件和同一个自动化身份。

新完成并已保存的非 Mock `completed`、`degraded` 报告自动请求发布。`degraded` 评论明确说明审查不完整。评论复用已合并适配器的受限摘要，包含任务 ID、两侧 SHA、诊断与候选问题证据。非可信文本在 Markdown 代码围栏内，且不拼接本机链接。

## 发布顺序与状态

1. 协调器先提交报告和审查终态。新表 `review_publications` 按 PR 保证仅一个活跃发布者。同一事务把任务的发布状态写为 `pending`，审查状态保持原值。同 PR 不同快照的后续发布者最多等待 50 秒，然后记录 `PUBLICATION_BUSY`。
2. [已合并的网关](github-summary-comments.md)核实账号、分页查询评论，仅认首行稳定标记 `<!-- coderisk:summary:v1 -->` 且作者 ID 与认证身份相同的评论。找不到时新增，找到一条时更新或复用相同正文。发现多条同一身份的标记评论时记录冲突并停止，保留现有评论。超过分页边界无法确认结果时也停止。
3. 写入前持久化正文摘要作为写入意图，再读取当前 PR 的 base/head 和状态。快照不一致、关闭或 Draft 记录 `STALE_SNAPSHOT`。已有更新报告时记录 `STALE_REPORT`。这些任务的发布状态为 `not_requested`。GitHub 的快照读取与评论写入是两个请求，正文始终携带对应的两个 SHA。
4. 对确认尚未发送的写入请求，可以在重查评论和 PR 后再试一次。可能已经发送的请求只通过重新列出评论核对作者、标记和正文。仍无法确认时，发布状态为 `failed` 并保留写入意图。以后同 PR 须先观察到该意图对应的评论正文，才可发起其他写入。
5. GitHub 确认后，SQLite 一次提交 `published`、评论 URL 和锁释放。明确拒绝时记录 `failed` 和错误码。报告和审查终态始终由 A-03 按自身事务提交。发布回执数据库写入失败或进程退出时，`pending` 与活跃认领留待第二阶段恢复。既有 `review_tasks` schema 和 HTTP DTO 维持兼容，回执 URL 与错误码暂存在 SQLite。

SQLite 负责同一部署内的串行与持久化防重复。GitHub 评论接口不提供跨读取与写入的原子条件，因此授权验收需使用共享数据库与固定自动化账号。[A-04 第二阶段](a04-retry-recovery.md)提供受保护的重试入口、执行锁和中断对账。

## 离线验证

`pytest backend/tests/test_review_publication.py` 使用临时 SQLite 和 `httpx.MockTransport`，覆盖 FastAPI 装配、并发快照、权限失败、降级发布、SHA 变化、超时确认与数据库故障。没有向真实 PR 发布评论。GitHub 端点和权限见[评论接口](https://docs.github.com/en/rest/issues/comments)及[认证用户接口](https://docs.github.com/en/rest/users/users#get-the-authenticated-user)。
