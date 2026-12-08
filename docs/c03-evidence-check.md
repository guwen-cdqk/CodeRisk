# C-03：证据门禁与结果合并

[文档导航](../README.md#documentation) · [C 的任务](roles/c-ai-review.md) · [C-02 模型适配](c02-model-adapter.md)

## 当前已完成

[evidence.py](../backend/app/reviewers/evidence.py) 提供 `check_review(pr, analysis, draft)`，
把 C-02 的模型草稿与静态发现核对后合并，返回 C 内部的 CheckedReview。
它包含 findings、diagnostics 和 incomplete，不是 ReviewReport，不决定 HTTP/任务状态，不保存或发布结果。
本分支已与 main 的 A-03 同步，新增
[AIReviewer](../backend/app/reviewers/ai_reviewer.py) 组装正式报告，见下节。
2026-12-05，Q-05 已按负责人授权完成统一验证，A-03 已合并到 main。本分支提供正式 Reviewer 与模型适配代码；默认入口仍为 FakeReviewer。2026-12-08 已通过[显式模型入口](live-model-setup.md)完成 4 条合成样例的真实 DeepSeek 验证。

## 正式 Reviewer 与 A 的调用

`AIReviewer(provider, settings).review(task_id, pr, analysis)` 实现公共端口，依次执行输入整理、模型调用、结构复验、证据门禁及报告组装。
使用传入快照填写 task_id/base_sha/head_sha；不抓取 PR、不创建任务、不写数据库、不发布评论。

- 完整分析且候选意见通过校验：completed；空发现不等于安全。
- 分析 partial、输入受限、模型不可用/超时/输出非法、丢弃无效发现：degraded，保留核实后的静态发现和诊断。
- SHA 不一致或整体分析失败：调用模型前抛安全 ModuleError，和 FakeReviewer 一致；A 对整体分析失败生成 failed 报告。
- 取消信号向上传播，不生成伪完成报告；不自动重试，避免重复计费。

不直接发布模型 summary；报告摘要由系统生成并说明候选性质。模型错误只保留已知安全错误码和通用说明。
返回 is_mock=false 表示使用正式 Reviewer，而非 C-01 Fake；离线测试注入的假模型只用于测试，不得将这些报告发布。
模型 ID、提示词版本、token 用量仍保留在 provider 内部回复中，本阶段不擅自扩展公共报告元数据。

独立异步调用方式（模型调用是否允许由 provider 配置控制，默认关闭）：

```python
import httpx
from app.reviewers.ai_reviewer import AIReviewer
from app.reviewers.deepseek import DeepSeekProvider
from app.reviewers.provider import ReviewerSettings

async def review_once(task_id, pr, analysis):
    settings = ReviewerSettings()
    async with httpx.AsyncClient() as client:
        engine = AIReviewer(DeepSeekProvider(client, settings), settings)
        return await engine.review(task_id, pr, analysis)
```

A 的正式装配用 `create_app(..., reviewer=engine)`，但须让 HTTP client 在应用运行期间有效并在生命周期退出时关闭。
本次不修改 A 的 main.py 或自动替换默认 Fake。真实调用还需确认凭证、费用和发送范围。

[test_ai_reviewer.py](../backend/tests/test_ai_reviewer.py) 包含独立调用和 A-03 的 HTTP→协调器→C→SQLite→查询联调：
验证正常、部分分析、模型失败、无效证据、整体分析失败，以及重启后仍能读取报告。该文件的上游和模型均为合成 stub。

[B/C 联调测试](../backend/tests/test_b03_reviewer_integration.py) 进一步使用真实 B-03 分析器、正式 C Reviewer 和 A-03 HTTP/SQLite 流程；
DeepSeek、Qwen 适配器使用 MockTransport，不发起外网请求。覆盖正常完成、旧侧源码缺失、模型限流、虚构 AI 证据、重复提交和重启读取。
这验证内部模块及模型协议能组合运行，尚不代表真实 GitHub/LLM 闭环或模型质量实验。

## 检查什么

1. 分析的 head SHA 必须与 PR 一致；整体分析失败时停止，不把它当作空成功。
2. 路径必须出现在 PR 对应代码侧。重命名的 old 侧使用 previous_path；新增文件没有 old 侧，删除文件没有 new 侧。
3. 引用行段必须存在于该侧全文。AI 引用最长 50 行，证据必须完整引用该行段；B 的静态规则位置覆盖整个语法构造，允许提供该范围内的非空连续字面摘录（B 默认最多 3 行、400 字符），不套用 AI 的 50 行限制。两者均统一 CRLF/CR 为 LF，忽略整段首尾空白，保留内部内容和缩进。
4. 引用必须直接包含已知变更行，或完整落在 B 提供且包含变更行的函数范围内。函数上下文也要与实际全文一致。
5. Diff 中所有已解析的对应侧行必须与全文一致，否则不使用该侧；路径冲突、缺失全文和超限均诊断，不猜测。

复用已合并 B-01 的纯函数 `parse_patch` 获取变更行和诊断，不重写 Diff 引擎；这是 C 对 B 的单向辅助函数依赖。
B 不依赖 C，A 仍通过公共 AIReviewer 接口装配，不需要了解此内部实现。
函数归属消费 B-02 的结果并核对源码，没有在 C 再做一套 AST 分析。跨函数/跨文件的间接影响暂不推断。

当前本地防护初值：每侧源码最多 200 KiB，每文件 patch 最多 1 MiB，不能 UTF-8 编码的输入拒绝；
AI 引用行段最多 50 行。这不是已冻结的 Q-03 产品预算。截断或损坏 Diff 可保留已知且能核对的结果，但 incomplete=true。

## 合并和失败

静态发现也必须通过证据校验，来源错误或证据无效时丢弃并诊断；有效静态发现先保留，AI 不得覆盖其严重程度或建议。
先合并类别、路径、侧、起止行号及规范化证据完全相同的发现，保留第一个。
对 B 的三类已知规则，AI 引用包含同类别、路径、侧的唯一静态锚点及其字面证据时保留原静态发现，追加 `DUPLICATE_FINDING_MERGED` 信息诊断，不单独导致降级。多个锚点、未知规则、不同类别或未包含位置不自动归并；无效 AI 证据先拒绝。
这是有限位置分组，不证明原因语义等价，宽泛意见仍需人工判断。边界、回归和后续评估见 [C-04](c04-evaluation.md)。

模型失败时使用 `check_review(pr, analysis, None, model_error=ErrorDetail(...))`。
会保留核实后的静态发现，追加失败诊断并设置 incomplete=true，即使静态发现为空也一样。
传入的错误必须遵守公共 ErrorDetail 脱敏约定；本层不复制其 message，只保留 code。
不转发模型 summary，避免把模型的“安全/通过”表述直接当作系统结论。

输入和输出深拷贝隔离；输出中的公共 Pydantic Finding 仍可变，不承诺递归不可变。
证据能核对只证明引用存在且与变更相关，不能证明模型原因、严重程度或修改建议正确，仍需人工复核。

## 提示词与测试

提示词升级为 review-v2，明确要求证据与所报行段对应；厂商适配器继续只做格式校验，证据校验是后置步骤。
调用方应传同一份固定 base/head PR；当前 AnalysisResult 只有 head，无法在本层独立验证 B 的 base 身份。
完整快照字段、degraded 与报告原子保存遵循已确认的 [Q-05](decisions.md#q05)，本模块未另改公共模型或端口。

```powershell
.\.venv\Scripts\python -m pytest backend/tests/test_ai_reviewer.py backend/tests/test_evidence.py backend/tests/test_model_provider.py backend/tests/test_reviewer.py
```

[专项测试](../backend/tests/test_evidence.py) 使用共同样例和 B-02 实际函数上下文，覆盖虚构文件/行号、错侧、错证据、
旧侧删除与重命名、上下文真实性、静态优先去重、模型失败、部分覆盖、路径歧义和输入隔离。
全部离线，无需 Key，不执行待审源码，不代表已获得真实模型效果结论。
