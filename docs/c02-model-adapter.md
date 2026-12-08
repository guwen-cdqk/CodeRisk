# C-02：模型输入与可选适配器

[文档导航](../README.md#documentation) · [C 的任务](roles/c-ai-review.md) · [接口](interfaces.md)

## 这次做到了哪一步

现在能把 PR 和 B 的分析结果整理成提示词，通过独立适配器请求模型，并检查响应格式。
默认关闭外部调用。离线测试使用合成样例和模拟 HTTP 响应。2026-12-08 已完成 4 条合成样例的真实 DeepSeek 流程验证，尚无正式质量评估；入口和范围见 [正式模型启动](live-model-setup.md)。

这一步的输出是 **ReviewDraft（未经证据校验的草稿）**，不是 ReviewReport。
例如“第 999 行存在风险”只要格式正确，仍可能成为草稿；C-03 必须验证实际文件、行号、证据和变更关联性。
不能把草稿直接存成最终报告或发布到 GitHub。正式工厂入口已通过 AIReviewer 将适配器接入协调流程；默认入口仍为 Mock。

## 从哪里看代码

| 文件 | 用途 |
|---|---|
| [provider.py](../backend/app/reviewers/provider.py) | C 内部的配置、模型输入、草稿、用量与 ModelProvider 接口 |
| [prompts.py](../backend/app/reviewers/prompts.py) | 当前版本 review-v2，按共同数据生成提示词并明确引用行段要求 |
| [deepseek.py](../backend/app/reviewers/deepseek.py) | 可选 DeepSeek HTTP 实现，使用已有 HTTPX 依赖 |
| [qwen.py](../backend/app/reviewers/qwen.py) | Qwen Flash 北京地域适配，独立配置和凭证 |
| [chat_http.py](../backend/app/reviewers/chat_http.py) | 两家共用的 HTTP 限额、超时、错误归一化和 JSON 结构校验 |
| [test_model_provider.py](../backend/tests/test_model_provider.py) | 正常响应、输入限制、异常和数据边界的离线测试 |

调用顺序：`build_model_input(pr, analysis) → ModelProvider.generate(input) → ModelReply.draft`。
同一个 ModelProvider 接口可以替换为测试 fake；当前提供 DeepSeek 与 Qwen 两个显式适配器，没有宣称支持所有兼容服务。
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

C-03 已提供[证据校验、静态结果合并和正式 Reviewer](c03-evidence-check.md)。本分支已按 A-03 的双 SHA/degraded 契约完成离线联调。A-03 已合并到 main；本分支提供正式 Reviewer 与模型适配代码，启动方法见 [正式模型入口](live-model-setup.md)。
公共降级状态遵循已确认的 [Q-05](decisions.md#q05)，C 没有另改一套公共 Schema，也不把失败记为 completed。
A 负责以后装配最终 Reviewer、保存报告和发布评论；D 展示结果与限制；B 继续提供正确的上下文和分析诊断。

实现核对的是 DeepSeek 官方 [Chat API](https://api-docs.deepseek.com/api/create-chat-completion/)、
[JSON 输出](https://api-docs.deepseek.com/guides/json_mode/)和[思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)文档（2026-11-15）。

## Qwen 配置与对照准备（2026-12-05）

Qwen 使用 `QwenSettings` 与 `QwenProvider`，不读取 DeepSeek 的 Key。配置前缀为 `CODERISK_QWEN_`：

| 字段 | 默认值 |
|---|---|
| ENABLED | false，外部调用默认关闭 |
| API_KEY | 未配置，仅从服务端环境或根 .env 读取 |
| MODEL | qwen-flash；也允许 qwen-flash-2025-07-28 快照 |
| WORKSPACE_ID | 未配置；可指定北京业务空间 ID，不能传任意 URL |
| TIMEOUT_SECONDS / MAX_INPUT_CHARS | 30 / 50000 |
| MAX_OUTPUT_TOKENS / MAX_RESPONSE_BYTES | 4096 / 262144 |

本次只支持北京地域。未填业务空间时使用官方仍支持的 `dashscope.aliyuncs.com`；
填入后使用 `{WorkspaceId}.cn-beijing.maas.aliyuncs.com`。不接受网页或 PR 指定 endpoint，不跟随重定向。
JSON 模式显式设置 enable_thinking=false；DeepSeek 使用 thinking.type=disabled，不混用厂商参数。
两家均使用 temperature=0、同一版本提示词、输入/输出限制及证据门禁；这不保证模型输出完全确定。

```python
import httpx
from app.reviewers.ai_reviewer import AIReviewer
from app.reviewers.provider import QwenSettings
from app.reviewers.qwen import QwenProvider

async def review_with_qwen(task_id, pr, analysis):
    settings = QwenSettings()
    async with httpx.AsyncClient() as client:
        return await AIReviewer(QwenProvider(client, settings), settings).review(task_id, pr, analysis)
```

已有 DeepSeek 配置和导入路径保持兼容，两者不会在应用启动时自动启用。HTTP client 由调用方管理生命周期。
[Qwen 离线测试](../backend/tests/test_qwen_provider.py)核对专属参数、凭证隔离、错误与预算、取消和两家在相同合成响应下的 Reviewer 兼容性。
其中“输出一致”只是共用数据/逻辑的验证，不是模型质量相同的实验证据。

真实质量比较尚未开展。后续先确定人工标签与少量样例，固定相同 PR 快照、提示词、非思考模式和预算，
分别记录模型实际返回 ID、提示词版本、输入/输出 tokens、耗时、有效发现、误报/漏报、证据拒绝与失败次数。
原始草稿与门禁后结果分别评估，不能仅比较保留条数或把模型自评当真值；token 单价不同，实际费用按各家用量独立计算。
真实调用前仍需确认代码发送范围和预算，不能用离线 Mock 的结果声称模型效果或费用已验证。

接口依据：阿里云官方 [Chat API](https://help.aliyun.com/zh/model-studio/qwen-api-via-openai-chat-completions)、
[结构化输出](https://help.aliyun.com/zh/model-studio/qwen-structured-output)与 [Qwen Flash](https://help.aliyun.com/zh/model-studio/qwen-flash)。
