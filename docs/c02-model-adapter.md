# C-02：模型输入与可选适配器

[文档导航](../README.md#documentation) · [C 的任务](roles/c-ai-review.md) · [接口](interfaces.md)

## 这次做到了哪一步

现在能把 PR 和 B 的分析结果整理成提示词，通过独立适配器请求模型，并检查响应格式。
默认关闭外部调用。离线测试使用合成样例和模拟 HTTP 响应，没有请求真实模型，也没有验证模型审查质量。

这一步的输出是 **ReviewDraft（未经证据校验的草稿）**，不是 ReviewReport。
例如“第 999 行存在风险”只要格式正确，仍可能成为草稿；C-03 必须验证实际文件、行号、证据和变更关联性。
不能把草稿直接存成最终报告或发布到 GitHub。当前网页和协调入口没有接入这个适配器。

## 从哪里看代码

| 文件 | 用途 |
|---|---|
| [provider.py](../backend/app/reviewers/provider.py) | C 内部的配置、模型输入、草稿、用量与 ModelProvider 接口 |
| [prompts.py](../backend/app/reviewers/prompts.py) | 当前版本 review-v2，按共同数据生成提示词并明确引用行段要求 |
| [deepseek.py](../backend/app/reviewers/deepseek.py) | 可选 DeepSeek HTTP 实现，使用已有 HTTPX 依赖 |
| [test_model_provider.py](../backend/tests/test_model_provider.py) | 正常响应、输入限制、异常和数据边界的离线测试 |

调用顺序：`build_model_input(pr, analysis) → ModelProvider.generate(input) → ModelReply.draft`。
同一个 ModelProvider 接口可以替换为测试 fake 或其他厂商适配器；当前只实现了 DeepSeek，没有宣称已支持所有兼容服务。
其他组员继续调用公共 `AIReviewer.review`，不用依赖这里的厂商实现。

## 哪些数据会发送

- 仓库、PR 编号及固定 base/head SHA。
- Python 文件的路径、重命名前路径、Diff 和缺失/截断标记。
- B 提供的函数上下文、静态发现和诊断，包括部分覆盖说明。

不自动发送文件全文、PR 标题、分支标签或仓库其他文件，也不读取本地仓库源码。
上下文与证据本身仍可能包含敏感内容，真实调用前要确认 Q-02 的代码发送范围。
PR 中的文字统一作为用户数据，不写进系统指令；不提供工具权限、不执行代码、不联网取补充上下文。
这些措施不能保证模型永远不受提示注入影响，最终仍需要证据校验和人工判断。

SHA 不一致、分析整体失败、没有 Python 文件或分析指向 PR 之外的文件会被拒绝。
输入超过字符上限也直接报错，不默默截断后假称完整分析；更精细的上下文选择后续基于实测改进。

## 本地验证，不需要 Key

先按 [README](../README.md#本地启动) 安装后端依赖，在仓库根目录执行：

```powershell
.\.venv\Scripts\python -m pytest backend/tests/test_model_provider.py backend/tests/test_reviewer.py
.\.venv\Scripts\python -m ruff check backend
.\.venv\Scripts\python -m ruff format --check backend
```

适配器接收调用方创建的 `httpx.AsyncClient`，调用方负责关闭它。测试传入 MockTransport，所有 HTTP 都在内存内模拟。
不用安装模型 SDK，也不要求 A/B/D 配置 Key。

## 真实调用前要知道什么

当前候选是 DeepSeek Flash，模型和预算尚未最终确认；选型建议不是质量结论。
提供适配器不代表已批准把任意仓库代码发给厂商，或已确认团队共享实例的访问方案。

配置在仓库根目录 `.env` 或环境变量中读取，字段见 [.env.example](../.env.example)。
已有 `.env` 请手动补字段，不覆盖旧配置；不要在聊天、日志或提交中放 Key。

| 配置 | 当前默认值与含义 |
|---|---|
| CODERISK_LLM_ENABLED | false；必须显式启用才允许该适配器调用 |
| CODERISK_LLM_API_KEY | 未设置；SecretStr 隐藏普通配置打印中的值 |
| CODERISK_LLM_MODEL | deepseek-flash；另允许 deepseek-v4-pro |
| CODERISK_LLM_TIMEOUT_SECONDS | 30 秒，含整个请求的总时限 |
| CODERISK_LLM_MAX_INPUT_CHARS | 50000，系统指令与用户内容的字符总数 |
| CODERISK_LLM_MAX_OUTPUT_TOKENS | 4096，请求的输出上限 |
| CODERISK_LLM_MAX_RESPONSE_BYTES | 262144，解压后 HTTP 响应体上限 |

这些是可调整的本地防护初值，不是已冻结的 Q-03 团队预算，也不是人民币费用上限。
字符数不等于 token 数；成功响应保留厂商返回的 token 用量，但超时也可能已产生费用。
日/月费用上限还需在服务商账户设置并结合实际用量管理。

DeepSeek 地址固定为官方 HTTPS 地址；不接受 PR 或网页传来的 endpoint，不跟随重定向。
使用 JSON 输出模式，显式关闭思考模式以控制首版延迟和输出规模，不启用工具或搜索。
模型返回的空白、截断、工具请求、坏 JSON、未知字段和非法枚举会被拒绝；未知响应元数据不冒充公共报告字段。

失败转换为安全的 ModuleError，不向调用方回传厂商错误正文、原始模型输出或源码。
超时/限流/临时服务错误标为 retryable；认证失败、余额不足和无效输出不自动重试。
所有失败都**不自动重试**，避免重复计费；调用方注入的 HTTP client 也应关闭传输层自动重试。
取消信号向上传播，响应流由适配器关闭，HTTP client 仍由调用方管理。

## 接下来谁做什么

C-03 已提供[证据校验、静态结果合并和正式 Reviewer](c03-evidence-check.md)。本地集成分支基于 A-03 Draft 的双 SHA/degraded 契约完成离线联调，main 尚未因此升级。
公共降级状态仍需受影响方共同评审 [Q-05](decisions.md#q05)，C 没有另改一套公共 Schema，也不把失败记为 completed。
A 负责以后装配最终 Reviewer、保存报告和发布评论；D 展示结果与限制；B 继续提供正确的上下文和分析诊断。

实现核对的是 DeepSeek 官方 [Chat API](https://api-docs.deepseek.com/api/create-chat-completion/)、
[JSON 输出](https://api-docs.deepseek.com/guides/json_mode/)和[思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)文档（2026-11-15）。
