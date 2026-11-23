# C-03：证据门禁与结果合并

[文档导航](../README.md#documentation) · [C 的任务](roles/c-ai-review.md) · [C-02 模型适配](c02-model-adapter.md)

## 当前交付

[evidence.py](../backend/app/reviewers/evidence.py) 提供 `check_review(pr, analysis, draft)`，
把 C-02 的模型草稿与静态发现核对后合并，返回 C 内部的 CheckedReview。
它包含 findings、diagnostics 和 incomplete，不是 ReviewReport，不决定 HTTP/任务状态，不保存或发布结果。
真实模型和 HTTP 流程尚未装配；C-03 的报告组装与公共降级状态仍未完成。

## 检查什么

1. 分析的 head SHA 必须与 PR 一致；整体分析失败时停止，不把它当作空成功。
2. 路径必须出现在 PR 对应代码侧。重命名的 old 侧使用 previous_path；新增文件没有 old 侧，删除文件没有 new 侧。
3. 引用行段必须存在于该侧全文，最长 50 行。证据应完整引用该行段；统一 CRLF/CR 为 LF，忽略整段首尾空白，保留内部内容和缩进。
4. 引用必须直接包含已知变更行，或完整落在 B 提供且包含变更行的函数范围内。函数上下文也要与实际全文一致。
5. Diff 中所有已解析的对应侧行必须与全文一致，否则不使用该侧；路径冲突、缺失全文和超限均诊断，不猜测。

复用已合并 B-01 的纯函数 `parse_patch` 获取变更行和诊断，不重写 Diff 引擎；这是 C 对 B 的单向辅助函数依赖。
B 不依赖 C，A 仍通过公共 AIReviewer 接口装配，不需要了解此内部实现。
函数归属消费 B-02 的结果并核对源码，没有在 C 再做一套 AST 分析。跨函数/跨文件的间接影响暂不推断。

当前本地防护初值：每侧源码最多 200 KiB，每文件 patch 最多 1 MiB，不能 UTF-8 编码的输入拒绝；
引用行段最多 50 行。这不是已冻结的 Q-03 产品预算。截断或损坏 Diff 可保留已知且能核对的结果，但 incomplete=true。

## 合并和失败

静态发现也必须通过证据校验，来源错误或证据无效时丢弃并诊断；有效静态发现先保留，AI 不得覆盖其严重程度或建议。
只合并类别、路径、侧、起止行号及规范化证据完全相同的发现，保留第一个；不同类别/位置/侧分别保留。
这不是语义去重，措辞不同或位置稍有差异的重复问题仍可能保留，后续通过实际样例改进。

模型失败时使用 `check_review(pr, analysis, None, model_error=ErrorDetail(...))`。
会保留核实后的静态发现，追加失败诊断并设置 incomplete=true，即使静态发现为空也一样。
传入的错误必须遵守公共 ErrorDetail 脱敏约定；本层不复制其 message，只保留 code。
不转发模型 summary，避免把模型的“安全/通过”表述直接当作系统结论。

输入和输出深拷贝隔离；输出中的公共 Pydantic Finding 仍可变，不承诺递归不可变。
证据能核对只证明引用存在且与变更相关，不能证明模型原因、严重程度或修改建议正确，仍需人工复核。

## 提示词与测试

提示词升级为 review-v2，明确要求证据与所报行段对应；厂商适配器继续只做格式校验，证据校验是后置步骤。
调用方应传同一份固定 base/head PR；当前 AnalysisResult 只有 head，无法在本层独立验证 B 的 base 身份。
完整快照字段、degraded 与报告原子保存继续由 [Q-05](decisions.md#q05)共同评审，未在本次擅自修改。

```powershell
.\.venv\Scripts\python -m pytest backend/tests/test_evidence.py backend/tests/test_model_provider.py backend/tests/test_reviewer.py
```

[专项测试](../backend/tests/test_evidence.py) 使用共同样例和 B-02 实际函数上下文，覆盖虚构文件/行号、错侧、错证据、
旧侧删除与重命名、上下文真实性、静态优先去重、模型失败、部分覆盖、路径歧义和输入隔离。
全部离线，无需 Key，不执行待审源码，不代表已获得真实模型效果结论。
