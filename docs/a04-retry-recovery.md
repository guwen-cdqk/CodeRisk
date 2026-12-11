# A-04 第二阶段 · 重试与中断恢复

## 执行者与恢复

同一 SQLite 文件只允许一个执行实例。FastAPI 在启动时获取同目录的 `.worker.lock` 操作系统文件锁，持有到后台工作退出并完成恢复检查。锁由进程退出释放。未取得锁的实例只提供查询，受理请求返回 503。部署使用同一个规范化数据库路径，避免硬链接别名和不支持可靠文件锁的共享卷。升级时先停用旧版本执行实例，再启用会检查锁的新版本。运行期间保留锁文件。

持锁的启动或关闭阶段会将遗留 `queued`、`running` 在一个 SQLite 写事务内转为 `failed`，并保存带 `INTERRUPTED` 的报告。恢复只处理本地状态。遗留发布认领转为 `failed` 并释放 `active`。已有 `write_digest` 时继续保留摘要，记录 `GITHUB_PUBLICATION_UNCERTAIN`。没有摘要表示未进入可能写入的阶段，记录 `PUBLICATION_INTERRUPTED`。已确认的 `published` 与 URL 保留。

## 重试接口

`POST /api/v1/tasks/{task_id}/retry` 接收 `{"scope":"review"}` 或 `{"scope":"publication"}`。成功返回 202 与已提交的任务状态。客户端继续读取任务状态。状态冲突、过时 SHA、发布占用或缺少对账证据返回 409。任务不存在返回 404，非法范围返回 422，缺少配置或执行者不可用返回 503。GitHub 验证失败使用统一错误结构。

重试默认关闭。服务端设置 `CODERISK_RETRY_TOKEN` 后，接口要求 `Authorization: Bearer <token>`。浏览器联调需要受保护的反向代理完成团队认证后注入请求头。凭证仅由可信服务端持有。原有提交、查询和部署沿用现有访问约定，共享部署仍需团队访问控制。

- **审查重试**适用于 failed/degraded，沿用原任务标识、固定快照和 Mock 模式。在受理前与实际分析前复核 GitHub 快照。SQLite 在同一事务将前一次报告归档到 `review_attempts`，递增 `attempt` 并将任务重新置为 queued。尝试编号作为受理与后台认领的条件。当前报告在新终态保存后可用。旧报告可通过 `GET /api/v1/tasks/{id}/report?attempt=1` 读取。尚有活动发布或本任务未确认写入时，须先处理该发布。
- **评论重试**只处理发布失败的非 Mock completed/degraded 任务。事务锁定同一 PR，递增 `publication_attempt`，返回 pending 并从库中读取报告。发布任务直接走发布器，跳过分析器与模型。能确定未发送的失败可进行正常发布。有未确认摘要时，仅以 GitHub 上当前账号的唯一标记评论与原摘要作只读对账。完全匹配才确认 published。没有匹配仍保持 failed 并保留摘要，需再次核对或人工处理。写入必须匹配当前快照。对于过时快照，仍可只读确认已发生的历史发布。同 PR 受另一任务的写入意图阻塞时，先单独对账旧评论，确认后可另行重试当前发布。

任务响应新增 `attempt`、`publication_attempt` 和 `publication_error_code`，旧数据读取时有默认值。D 可用 `attempt` 识别尝试，以及历史查询明确展示上一次结果。查询当前报告时，本次尝试处于 queued/running 继续返回 409。发布错误与审查 `error` 独立。
