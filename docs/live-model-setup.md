# 正式模型入口与本地验证

本分支提供 `app.bootstrap:create_runtime_app`：装配真实 B 分析器、选定的 Reviewer，并由应用生命周期创建与关闭模型 HTTP 客户端。`app.main:app` 继续提供默认 Mock 入口。

## 启动

先按根 README 安装依赖。在仓库根 `.env` 中配置以下字段；不要覆盖已有文件，真实 Key 只写本地。

```dotenv
CODERISK_MOCK_ENABLED=false
CODERISK_AI_PROVIDER=deepseek
CODERISK_LLM_ENABLED=true
CODERISK_LLM_API_KEY=填入真实Key
CODERISK_LLM_MODEL=deepseek-flash
```

使用正式工厂入口：

```powershell
.\.venv\Scripts\python -m uvicorn app.bootstrap:create_runtime_app --factory --reload --no-access-log
```

选择器为 `fake`、`deepseek` 或 `qwen`，默认 fake。选择真实模型时，须关闭 Mock、启用对应厂商并配置 Key；配置不完整时启动失败，不静默换成 Fake。启动不发起模型请求，受理任务后才调用。

Qwen 使用 `CODERISK_AI_PROVIDER=qwen`、`CODERISK_QWEN_ENABLED=true`、`CODERISK_QWEN_API_KEY` 和 `CODERISK_QWEN_MODEL=qwen-flash`，北京地域，独立凭证。只有离线适配验证，尚未进行真实 Qwen 调用。

网页提交真实 PR 还需服务端 `CODERISK_GITHUB_TOKEN` 与 `CODERISK_GITHUB_ALLOWED_REPOSITORIES`，例如允许列表 `["owner/repo"]`。缺少 GitHub 依赖时，新提交返回 503，已有 SQLite 历史仍可查询。模型 Key 不代替 GitHub 凭证。Webhook、评论发布另按 A 的文档配置和实现。

`/health` 的 real 只表示快照来源与分析器已装配，不保证外部 API 连接成功；判断审查结果须查看报告、诊断和 `is_mock`。禁止将真实凭证放入前端。

## 已验证范围（2026-12-08）

- 离线：DeepSeek/Qwen 选择、完成/限流降级、静态结果保存、默认 Mock、缺少配置和客户端关闭。
- 真实 DeepSeek：在负责人批准的 5 元预算内，4 条手写 Python 样例完成 HTTP 受理→B 分析→真实模型→证据门禁→SQLite→报告查询。实际输入 4,336 tokens，输出 713 tokens；按峰时未命中输入 2 元、输出 8 元/百万 tokens 估算 0.014376 元，账单可能因时段/缓存更低。价格来源：[官方价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)。
- 三个风险样例保留静态与 AI 候选，普通加法样例无候选。模型已能看到静态发现，这不是盲测，也不是质量或准确率结论。
- 首次真实验证时，静态和 AI 引用范围不同导致重复。后续 [C-04](c04-evaluation.md) 通过离线回放加入唯一静态锚点归并；其他模糊重复仍可能保留，尚无完整质量结论。

本次使用合成快照，没有访问真实 GitHub、发布评论或验证 Docker。完整本地实验报告、数据库和脚本保留在忽略的本地目录，不随代码上传。
