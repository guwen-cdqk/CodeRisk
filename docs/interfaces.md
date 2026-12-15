# 数据与接口约定

更新：2026-12-05。本文解释接口用途和共同约定，字段与签名以 [models.py](../backend/app/schemas/models.py) 和 [contracts.py](../backend/app/services/contracts.py) 为准。
修改公共接口由 C 协调，A/B/C/D 中受影响的消费方共同评审，同步文档、fixture 和 TS 类型。

## 1. 各模块传什么数据

| 对象 | 含义 | 谁填写，谁使用 |
|---|---|---|
| PullRequestData / ChangedFile | 仓库、PR、base/head、文件 Diff 和必要全文 | A → B/C |
| AnalysisResult / ChangedFunction | 受影响函数、上下文、静态发现和分析限制 | B → A/C |
| Finding / SourceLocation | 问题类型、严重程度、位置、证据、原因、建议、来源 | B/C → 报告/A/D |
| ReviewTask | 一次工作的标识、快照、状态与发布状态 | A → D |
| ReviewReport | 一次工作的最终结果，包含发现、诊断或错误 | C；上游失败由 A 组装 → A/D |
| Diagnostic | 处理限制，例如缺少全文或语法错误，不等于代码风险 | B/C → A/D |
| CreateReviewRequest / TaskList | 提交输入 / 分页查询结果 | D → A / A → D |
| ErrorDetail / ErrorResponse | 安全错误内容 / 带 request_id 的 HTTP 错误 | 模块/A → 调用方/D |

任务在排队时也存在；报告生成前不能伪造空成功结果。`findings=[]` 不代表代码正确或安全。
模型使用 extra=forbid，新增字段必须更新公共模型，不能任意往响应里塞数据。

## 2. 位置、快照与状态的公共规则

1. PR 数据绑定固定 base/head SHA（40 位小写十六进制），不能混用新文件内容与旧 Diff。
2. 路径采用仓库相对 POSIX 格式，例如 `src/payment.py`；去掉 a/b 前缀，禁止绝对路径、盘符、反斜杠、空段或 `..`。
3. 行号从 1 开始，含两端，end_line 不小于 start_line。new 对应 head，old 对应 base；删除行使用 old，重命名旧侧使用 previous_path。
4. patch 是 unified diff，不是完整 Python 文件；None 表示不可用，截断必须说明。没有全文时 B 返回诊断，不假装完整分析。
5. 时间由实现者使用带时区 UTC；当前模型并未全面拒绝外部传入无时区时间，需要保持此约定。
6. 静态与 AI 发现分别标 source=static/ai。C 保留有效静态发现并去重，不能让模型随意抹掉证据。

A-03 经 Q-05 确认，Task、Report 必填 `base_sha`，并支持终态 `degraded`。Task 另有 `queued`、`running`，Task 与 Report 共享 `completed`、`failed`、`degraded` 终态。
`failed` 必须有 error，`completed` 禁止有 error，`degraded` 必须有 diagnostics，可带 error。AnalysisResult 仍携带 head，调用时由 A 传入固定的完整快照。
发布状态独立为 not_requested/pending/published/failed。评论失败不反转已经保存的审查结果。
完整快照、字段、状态及事务端口已确认，验证依据和本次授权方式见 [Q-05](decisions.md#q05)。

## 3. Python 模块调用

下面是公共 Protocol 摘要。详细签名见 [契约代码](../backend/app/services/contracts.py)。

| Protocol / 方法 | 输入 → 输出 | 实现者与边界 |
|---|---|---|
| PullRequestSource.fetch_pull_request | repository、number → PullRequestData | A-01，按固定 SHA 获取数据 |
| GitHubGateway.publish_report | PR、已保存报告、可选写入回调 → 已确认的评论 URL | [PublishingGitHubGateway](github-summary-comments.md)，A-04 装配时传入持久化写入回调 |
| GitHubGateway.check_current_snapshot / reconcile_publication | 固定 PR 或待确认摘要 → 校验结果或已确认评论 URL | A-04，只读核对当前快照或已发生的发布 |
| CodeAnalyzer.analyze | PullRequestData → AnalysisResult | B，同步本地解析，不网络请求、不执行代码、不写库 |
| AIReviewer.review | task_id、PR、分析结果 → ReviewReport | C，异步模型 I/O，不获取 PR/创建任务/存库/发布 |
| ReviewCoordinator.submit | CreateReviewRequest → ReviewTask | A，取得快照、去重并安排执行 |
| ReviewCoordinator.run | task_id → 无返回值，保存状态和结果 | A，加载固定快照，调用 B/C |
| ReviewRepository.create_if_absent | queued 任务和 PR 快照 → (任务, 是否新建) | A，同一事务保存任务与快照 |
| ReviewRepository.find_snapshot / get_snapshot | 完整快照键 / task_id → 任务 / 快照 | A，Webhook 优先复用，A-04 可按任务查快照 |
| ReviewRepository.claim | task_id → (running 任务, 固定快照) 或 None | A，只认领 queued 任务 |
| ReviewRepository.finish | ReviewReport → 无返回值 | A，校验当前 running 任务，原子保存报告和终态 |
| ReviewRepository.get_task / list_tasks / get_report | 任务标识或分页 → 任务、列表或报告 | A，读取已提交数据 |
| ReviewRepository.claim_publication / reserve_comment_write / finish_publication | 已保存的任务、写入意图、发布结果 | A-04，提交发布状态、按 PR 互斥并隔离不确定写入 |
| ReviewRepository.retry_review / retry_publication / confirm_publication | 任务、尝试编号或可核实的发布意图 | A-04，归档前次报告、认领发布重试或确认历史回执 |

B 的同步分析由 A 放在线程执行；async 本身不会自动把 CPU 工作变快。装配层可以导入具体实现，其他模块只依赖公共类型和约定。
可预期失败使用 ModuleError，错误 message 必须脱敏。个别文件受限用 partial+diagnostics，整体无法分析用 failed；A 不在整体分析失败后继续调模型。

## 4. HTTP 行为

| 路径 | A-03 行为 |
|---|---|
| GET /health | 200，status/service/mode。mode 为 mock、unconfigured 或 real，real 表示已装配快照网关与分析器 |
| GET /api/v1/tasks?limit=20&offset=0 | 真实模式按受理顺序倒序。limit 1–100，offset 0 到 2⁶³−1，超界返回 422 |
| GET /api/v1/tasks/{task_id} | 已保存任务，任务不存在时返回 404 TASK_NOT_FOUND |
| GET /api/v1/tasks/{task_id}/report | 当前尝试报告。任务不存在返回 404，报告未就绪返回 409。可传 ?attempt=N 读取历史报告 |
| POST /api/v1/reviews | 输入 repository/pr_number。持久化受理后返回 202 ReviewTask，按完整快照复用任务。提交依赖缺失时返回 503 NOT_CONFIGURED |
| POST /api/v1/webhooks/github | 合法待审事件在任务与 delivery 均已保存后返回 202。详见 [A-02](a02-github-webhook.md) |
| POST /api/v1/tasks/{task_id}/retry | Bearer 认证，scope 为 review 或 publication，持久化后返回 202。见 [A-04 第二阶段](a04-retry-recovery.md) |

Mock 模式的 GET 保留内置示例。真实模式的 GET 查询 SQLite，提交依赖缺失时仍可读取历史。
手动提交只接收仓库和 PR 编号，凭证、允许列表由服务端配置，GitHub API 主机由 A-01 固定。
发布复用现有 `publication_status`。新增 `publication_error_code` 表达独立错误，`attempt` 和 `publication_attempt` 区分各次受理。回执与发布错误不改变审查 `status` 或 `error`。详见 [A-04 第一阶段](a04-comment-publication.md)。

错误统一为：

```json
{"error":{"code":"TASK_NOT_FOUND","message":"Task not found","retryable":false},"request_id":"00000000-0000-4000-8000-000000000001"}
```

X-Request-ID 响应头与错误体相同，由服务端生成。TypeScript 类型和详情页已同步 base SHA、降级状态和报告读取逻辑，并通过页面测试及本地后端联调。

<a id="fake-reviewer"></a>

## 5. C-01：复用共同样例和 Fake Reviewer

共同数据保存在 [review_example.json](../backend/tests/fixtures/review_example.json)：
task 供页面展示，pull_request 供 A/B 使用，analysis 是人工标注的合成结果，report 是固定时间的 Mock 展示样例。
这不是运行分析器或模型得到的结果。修改样例时同步测试，避免各模块维护不同版本。

后端安装后，从仓库根目录运行以下代码，不需要 Key：

```python
import asyncio
import json
from pathlib import Path

from app.reviewers.fake import FakeReviewer
from app.schemas.models import AnalysisResult, PullRequestData, ReviewReport, ReviewTask
from app.services.contracts import AIReviewer

sample = json.loads(Path("backend/tests/fixtures/review_example.json").read_text("utf-8"))
task = ReviewTask.model_validate(sample["task"])
pr = PullRequestData.model_validate(sample["pull_request"])
analysis = AnalysisResult.model_validate(sample["analysis"])
reviewer: AIReviewer = FakeReviewer()
report = asyncio.run(reviewer.review(task.id, pr, analysis))
assert report.is_mock and report.task_id == task.id
assert report.base_sha == pr.base_sha and report.head_sha == pr.head_sha
assert report.findings == analysis.findings
assert ReviewReport.model_validate_json(report.model_dump_json()) == report
print(report.model_dump_json(indent=2))
```

A 在自己的异步协调器中使用 `await reviewer.review(task.id, pr, analysis)`，不要在已有事件循环内调用 asyncio.run。
Fake 对不匹配 SHA 抛 ANALYSIS_SHA_MISMATCH，对整体分析 failed 抛 ANALYSIS_FAILED；两者都是不可重试的 ModuleError（422）。
正常返回 is_mock=true，深拷贝上游发现和诊断，不生成新的 AI 发现，不检查证据真实性，也不执行任何 PR 内容。

partial 输入保留结果并追加 MOCK_PARTIAL_ANALYSIS；summary 明确不完整。此时 completed 仅表示 Fake 调用完成，不代表真实 AI 或完整覆盖。
通过 A-03 协调器调用时，partial 分析会将最终报告与任务标为 degraded；独立调用 Fake 的 completed 只表示模拟调用结束。所有 Mock 结果仅供联调，不得当成真实审查结论发布。
真实调用的 generated_at 使用当前时间；JSON 中 report 的时间固定供展示，不能假定完整 JSON 每次字节相同。

默认 HTTP 使用 MockReadStore。关闭 Mock 后，A-03 默认使用 SQLite 与 B-03 分析器；配置快照来源后，POST /reviews 可持久化受理任务。默认 Reviewer 仍为 Fake，正式模型入口见下文，GitHub 评论发布尚未完成。

## 6. C-02：模型草稿是 C 的内部接口

`build_model_input(pr, analysis) -> ModelInput` 整理有限输入；`await ModelProvider.generate(input) -> ModelReply` 返回未经证据校验的 ReviewDraft 和可用的 token 用量。
具体字段、错误和使用限制见 [C-02 说明](c02-model-adapter.md)。它不替代公共 AIReviewer，也不返回 ReviewReport。
C 模块沿用已合并 A-03 的公共契约，没有自行新增 Schema 字段；确认记录见 Q-05。

## 7. C-03：后置证据门禁

`check_review(pr, analysis, draft, model_error=None) -> CheckedReview` 是 C 内部接口，消费 C-02 草稿，
核对引用和变更关联，保留有效静态发现并去重。模型失败传 draft=None 和安全 ErrorDetail。
返回 findings、diagnostics、incomplete；不返回公共 ReviewReport、不决定任务状态。
边界与例外见 [C-03 说明](c03-evidence-check.md)，不能把 incomplete=true 直接标记 completed。

## 8. C-03：正式 AIReviewer

`app.reviewers.ai_reviewer.AIReviewer` 实现公共 `review(task_id, pr, analysis) -> ReviewReport`，
消费上述 provider 和门禁，填写固定双 SHA 与 completed/degraded。预检失败按 Fake 相同契约抛 ModuleError。
取消向上抛出；A 负责整体 failed、任务认领、保存、查询和发布。构造及离线验证见 [C-03 说明](c03-evidence-check.md)。
本分支 C 实现已基于已合并 A-03 集成，使用[显式模型工厂入口](live-model-setup.md)完成 4 条合成样例的真实 DeepSeek 调用；真实 GitHub 闭环与质量评估尚未完成。
