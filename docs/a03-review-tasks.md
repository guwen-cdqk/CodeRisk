# A-03 · 任务协调与真实查询

手动 HTTP 提交与 A-02 Webhook 复用协调器。受理先提交固定 PR 快照与任务，再安排进程内执行。GET 从 SQLite 读取持久化任务与报告。公共模型和事务端口已确认，详见 [Q-05](decisions.md#q05)。

## 装配与运行

- 默认 `CODERISK_MOCK_ENABLED=true`。GET 使用内置示例，手动 POST 返回 503。
- 设置 `CODERISK_MOCK_ENABLED=false` 后，GET 使用 `CODERISK_REVIEW_DB`，本地默认是仓库根目录的 `reviews.sqlite3`。目录应已存在且服务有写权限。已有数据在缺少提交依赖时仍可查询。
- 新任务需要可信服务端的 `CODERISK_GITHUB_TOKEN`、仓库允许列表和注入的 `CodeAnalyzer`。B-03 已提供 `PythonCodeAnalyzer()`，使用 `create_app(settings, analyzer=PythonCodeAnalyzer())` 装配；默认入口尚未自动注入分析器，因此直接启动时对新任务返回 503。令牌由 FastAPI 生命周期管理的 HTTP 客户端使用。测试可注入离线 gateway。
- 可以通过 `create_app(settings, analyzer=..., reviewer=...)` 接 C 的实现。未传 reviewer 时使用 C-01 Fake，新任务和报告会带 `is_mock=true`。此时 `completed` 表示 Fake 调用完成，报告带 `MOCK_REVIEWER` 诊断。
- Webhook 继续配置独立的投递数据库和密钥。Docker 镜像使用 `/var/lib/coderisk` 保存两库，Compose 的 `coderisk-data` 卷挂载该目录。

## 写入和执行

1. A-01 核对固定 SHA 并返回 `PullRequestData`。任务库对 GitHub 逻辑仓库名按大小写不敏感处理。SQLite 以 `(repository, pr_number, base_sha, head_sha)` 唯一约束和 `INSERT … ON CONFLICT DO NOTHING` 去重。首次写入同时保存任务与完整快照，提交成功后才返回受理。
2. 进程内一次执行一个任务。`claim` 使用写事务认领 `queued`，在同一事务校验并读出快照，再转换为 `running`。并发或重复调用至多认领一次。B 在工作线程运行，C 由异步调用等待，默认 Reviewer 超时为 60 秒。
3. 分析整体失败直接生成失败报告。分析部分受限或 Reviewer 失败、超时、响应非法时写入 `degraded`，保留已有静态发现和限制说明。协调器校验分析 head 和报告 task ID、base/head、Mock 标志。
4. `finish(report)` 从数据库取得 running 任务，校验关联后在同一行、同一事务写入报告与终态。SQLite 约束要求终态有报告。写入失败时保留此前已提交的状态。列表按首次受理顺序倒序，total 与分页数据在同一读事务内读取。
5. A-02 保持原有验签、筛选和 delivery 事务。协调器先找已有快照。未命中时只有 GitHub 快照与事件 SHA 均相符才受理，否则返回 409。投递库保存成功前失败，重投依靠任务库唯一键复用原任务。任务库代码无需取得投递库的写锁。

## 运行边界

202 表示持久化受理。进程终止后，先前已完成的任务和报告可查询，遗留 queued/running 原样保留。A-04 将继承任务 ID、固定快照、认领及原子完成端口，并处理 interrupted、审查重试、评论发布与单独发布重试。

任务表及快照格式在本阶段首次引入，已有 A-02 投递库无需迁移。早期注入 Fake Coordinator 形成的投递记录仍指向当时的模拟任务，因此正式联调应使用与正式任务库配对的投递文件。快照含原始源码，报告可能包含证据片段。数据库文件同样需要受控访问。Q-04 尚无已冻结的自动清理期限，本阶段不自动清理。

B-03 已通过接口和离线流程验证；正式 C Reviewer 在本地分支完成组合验证，尚未上传。前端已通过本地 HTTP/SQLite 正常与降级报告的桌面、手机验证。授权 GitHub 仓库、真实模型调用和 Docker 部署仍待验收。
