# B-04 公开 PR 回归与预算基线

## 公开 PR 回归

回放 [CodeRisk PR #11](https://github.com/guwen-cdqk/CodeRisk/pull/11/files) 中的 `backend/app/main.py`。固定样例保存该文件的 [GitHub REST API 补丁](https://api.github.com/repos/guwen-cdqk/CodeRisk/pulls/11/files) 和两个提交中的完整源码，按 A 提供给分析器的 `PullRequestData` 格式存放。补丁两侧的 Git 提交如下。

- 旧侧 `c35c49db589ee9553bb77e11ba41d88360df205b`
- 新侧 `b739dc4293f0ef559083c73898f01c584a1d39c5`

完整输入包含两个变更块。分析状态为 `complete`，旧侧第 39 行、新侧第 40 行起分别定位到 `create_app.lifespan`。顶层导入不归入函数，本次变更没有静态规则命中。另从同一输入模拟 CRLF、变更块截断、旧侧源码缺失、新侧源码错误对应到旧提交，检查能保留的上下文和应报告的诊断。

| 输入 | 回归验收结果 |
|---|---|
| 保存的完整快照 | 状态、SHA、两侧的函数位置与上下文一致，重复分析结果一致 |
| CRLF 补丁和源码 | 与 LF 版本的完整输出一致 |
| 最后一个变更块中途截断 | 返回 `partial` 和 `PATCH_TRUNCATED`、`HUNK_COUNT_MISMATCH`，保留已经验证的新侧函数位置 |
| 旧侧源码缺失 | 返回 `partial` 和 `SOURCE_MISSING`，保留新侧函数位置 |
| 新侧误用旧侧源码 | 返回 `partial` 和 `DIFF_SOURCE_MISMATCH`，保留正确的旧侧函数位置 |

## 默认预算实测

测量基于 `main` 的 `fd6f6f2d28c57f2a44eb9c22bdb829d428c693a5`、Windows x64、Python 3.12.13、AMD Ryzen 7 8845H（16 个逻辑处理器）。每组预热一次，随后用 `perf_counter_ns` 记录 30 次 `PythonCodeAnalyzer.analyze` 的耗时。脚本同时验证分析状态、诊断、发现数量及输出一致性，计时范围为分析器调用。表中为一次本机运行的记录。

| 输入 | 结果 | p50（毫秒） | p95（毫秒） |
|---|---|---:|---:|
| PR #11 原始输入 | `complete`，0 条发现 | 3.155 | 3.612 |
| 10 个 Python 文件 | `complete`，10 条发现 | 0.440 | 0.513 |
| 11 个 Python 文件 | `partial`，`PYTHON_FILE_LIMIT`，10 条发现 | 0.437 | 0.501 |
| 100 条规则命中 | `complete`，保留 100 条 | 3.156 | 3.536 |
| 101 条规则命中 | `partial`，`FINDING_LIMIT`，保留 100 条 | 2.781 | 3.142 |
| 50,000 字符 PR 函数上下文 | `complete`，保留全部上下文 | 0.385 | 0.438 |
| 50,001 字符 PR 函数上下文 | `partial`，`PR_CONTEXT_LIMIT`，保留前 40,000 字符 | 0.381 | 0.410 |
| 单侧源码 204,800 UTF-8 字节 | `complete`，1 条发现 | 0.538 | 0.590 |
| 单侧源码 204,801 UTF-8 字节 | `failed`，`SOURCE_SIZE_LIMIT`，0 条发现 | 0.190 | 0.201 |

达到 PR 上下文上限时，以函数为单位保留上下文。50,001 字符的用例中，第五个函数的上下文整体省略，五条静态发现仍然保留。单侧源码超限的基准用例只有一个新增文件，因此没有可用于分析的源码侧，结果为 `failed`。

## 本地复跑

按 [README](../README.md) 安装后端开发依赖后，在仓库根目录执行以下命令。重复输出时使用新文件名。

```powershell
.\.venv\Scripts\python -m pytest -q backend/tests/test_b04_public_snapshot.py
.\.venv\Scripts\python backend/evaluation/b04_budget_baseline.py --repeat 30 --output docs/local/b04-budget-baseline.json
.\.venv\Scripts\python -m app.reviewers.evaluation --dataset backend/evaluation/cases.json --output docs/local/b04-seed-baseline.json --export-inputs docs/local/b04-seed-inputs.json
.\.venv\Scripts\python -m pytest -q backend/tests
```

样例复核和静态评测记录见 [B-04 样例标签复核](b04-label-review.md)。本轮回归和基准都离线运行。真实 GitHub Webhook 和评论发布的端到端验收属于项目联调。
