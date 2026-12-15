# A-03 · 任务协调与真实查询

手动 HTTP 提交与 A-02 Webhook 复用协调器。受理先提交固定 PR 快照与任务，再安排进程内执行。GET 从 SQLite 读取持久化任务与报告。公共模型和事务端口已确认，详见 [Q-05](decisions.md#q05)。

## 装配与运行

- 默认 `CODERISK_MOCK_ENABLED=true`。GET 使用内置示例，手动 POST 返回 503。
- 设置 `CODERISK_MOCK_ENABLED=false` 后，GET 使用 `CODERISK_REVIEW_DB`，本地默认是仓库根目录的 `reviews.sqlite3`。目录应已存在且服务有写权限。已有数据在缺少提交依赖时仍可查询。
- 新任务需要可信服务端的 `CODERISK_GITHUB_TOKEN` 和仓库允许列表。SQLite 模式默认装配 B-03 的 `PythonCodeAnalyzer()`，仍可通过 `create_app(settings, analyzer=...)` 注入其他实现。令牌由 FastAPI 生命周期管理的 HTTP 客户端使用。离线演示注入使用 `httpx.MockTransport` 的 A-01 网关。
- C 的接入点是 `create_app(settings, reviewer=...)`。未传 reviewer 时使用 C-01 Fake，新任务和报告会带 `is_mock=true`。此时 `completed` 表示 Fake 调用完成，报告带 `MOCK_REVIEWER` 诊断。
- Webhook 继续配置独立的投递数据库和密钥。Docker 镜像使用 `/var/lib/coderisk` 保存两库，Compose 的 `coderisk-data` 卷挂载该目录。

## 复现本地 P0 审查

先按 [README](../README.md#本地启动) 安装后端依赖，在本次检出的仓库根目录启动离线后端。使用独立数据库文件，便于重复查看受理结果。

```powershell
New-Item -ItemType Directory -Force work | Out-Null
$env:PYTHONPATH = (Resolve-Path backend).Path
.\.venv\Scripts\python.exe backend/tests/p0_demo.py --db work/p0-demo.sqlite3
```

另开终端，在 `frontend` 目录执行 `npm ci` 和 `npm run dev`，访问 `http://127.0.0.1:5173`。提交 `demo/repo` 的 PR `1`，若任务仍在排队或审查中，点击刷新详情。完成后可看到 `PY-DEFAULT-001`、两侧 SHA 与 Mock 标记。提交 `unlisted/repo` 的 PR `1` 可查看真实的 403 错误和请求编号。

保持后端运行，在 `frontend` 目录运行真实本地浏览器测试。Windows 使用已安装的 Edge，其他平台需预先安装 Playwright Chromium。

```powershell
$env:CODERISK_API_TARGET = "http://127.0.0.1:8000"
$env:CODERISK_P0_E2E = "1"
npm run test:browser -- e2e/p0-review.spec.ts
```

该浏览器测试通过 Vite 代理访问本地 FastAPI。离线网络边界在 A-01 的 HTTP 客户端，PR 元数据、Diff 和 blob 来自合成响应。协调器执行 B-03，将静态发现与 C-01 Mock 报告提交到 SQLite。退出演示服务并用同一数据库重启，已完成的任务仍可查询。

## 接入正式 Reviewer

C 已提供 Q-05 兼容的 `AIReviewer` 和[正式模型入口](live-model-setup.md)。使用 `CODERISK_AI_PROVIDER` 选择模型，DeepSeek 读取 `CODERISK_LLM_*`，Qwen 读取独立的 `CODERISK_QWEN_*`；API 地址由适配器固定。main.py 通过 `reviewer_factory` 创建独立模型客户端，并随应用生命周期关闭。也可注入 `reviewer=...`，此时客户端由调用方管理。正式报告保留任务 ID、base/head 与有效静态发现，模型失败时保留诊断与降级结果。

## 写入和执行

1. A-01 核对固定 SHA 并返回 `PullRequestData`。任务库对 GitHub 逻辑仓库名按大小写不敏感处理。SQLite 以 `(repository, pr_number, base_sha, head_sha)` 唯一约束和 `INSERT … ON CONFLICT DO NOTHING` 去重。首次写入同时保存任务与完整快照，提交成功后才返回受理。
2. 进程内一次执行一个任务。`claim` 使用写事务认领 `queued`，在同一事务校验并读出快照，再转换为 `running`。并发或重复调用至多认领一次。B 在工作线程运行，C 由异步调用等待，默认 Reviewer 超时为 60 秒。
3. 分析整体失败直接生成失败报告。分析部分受限或 Reviewer 失败、超时、响应非法时写入 `degraded`，保留已有静态发现和限制说明。协调器校验分析 head 和报告 task ID、base/head、Mock 标志。
4. `finish(report)` 从数据库取得 running 任务，校验关联后在同一行、同一事务写入报告与终态。SQLite 约束要求终态有报告。写入失败时保留此前已提交的状态。列表按首次受理顺序倒序，total 与分页数据在同一读事务内读取。
5. A-02 保持原有验签、筛选和 delivery 事务。协调器先找已有快照。未命中时只有 GitHub 快照与事件 SHA 均相符才受理，否则返回 409。投递库保存成功前失败，重投依靠任务库唯一键复用原任务。任务库代码无需取得投递库的写锁。

## 运行边界

报告提交后可进入 [A-04 第一阶段评论发布](a04-comment-publication.md)。评论状态独立持久化。

202 表示持久化受理。进程终止后，已完成的任务和报告仍可查询。[A-04 第二阶段](a04-retry-recovery.md)在确认执行者已退出后恢复遗留 queued/running，并按任务 ID 与固定快照处理受保护的重试。

任务表及快照格式在本阶段首次引入，已有 A-02 投递库无需迁移。早期注入 Fake Coordinator 形成的投递记录仍指向当时的模拟任务，因此正式联调应使用与正式任务库配对的投递文件。快照含原始源码，报告可能包含证据片段。数据库文件同样需要受控访问。Q-04 尚无已冻结的自动清理期限，本阶段不自动清理。

已提供离线 HTTP 和浏览器复现入口，并通过显式模型入口完成 4 条合成样例的真实 DeepSeek 验证。授权 GitHub 仓库的完整审查、真实 Qwen 与 Docker 部署仍待验收。
