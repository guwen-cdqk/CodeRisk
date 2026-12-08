# B-03 静态规则与统一分析输出

`PythonCodeAnalyzer.analyze(PullRequestData)` 实现同步 `CodeAnalyzer` 端口，返回现有的
`AnalysisResult`。A-03 在 SQLite 模式默认装配该分析器，也支持通过 `create_app(settings, analyzer=...)` 注入替代实现。调用方负责提供同一快照的 Diff 和全文。分析只解析文本。

```python
from app.analyzers.analyzer import PythonCodeAnalyzer
from app.services.contracts import CodeAnalyzer

analyzer: CodeAnalyzer = PythonCodeAnalyzer()
# result = analyzer.analyze(pr)
```

## 规则和证据

| 规则 ID | 匹配范围 | 建议 |
|---|---|---|
| `PY-EXCEPT-001` | 裸 `except:` 的头部 | 捕获当前逻辑能处理的具体异常 |
| `PY-DEFAULT-001` | 普通函数、异步函数及 lambda 的可变默认值。识别 list、dict、set 字面量及推导式，以及直呼 list、dict、set、bytearray | 用 None 作默认值，在函数内初始化 |
| `PY-EVAL-001` | 文本中直接调用名字 `eval` | 按预期格式解析输入，或明确枚举允许的操作 |
| `PY-EXEC-001` | 文本中直接调用名字 `exec` | 用显式逻辑实现所需操作 |

规则沿用 B-02 校验过的 AST 和 Diff 行，只报告头版本中与新增行相交的语法范围，
因此函数内其他未修改行的规则命中、已删除的风险和旧版本位置只作为分析上下文。
顶层匹配同样保留实际行号。删除函数仍可出现在旧侧的函数上下文中。多行构造以
完整行范围判断是否与变更相交。证据是位置范围内最多 3 行、400 字符的字面摘录。
同一位置同一规则只报告一次。

这是语法级分析。属性调用、别名、作用域绑定、调用图和数据流不分析。具名对象
可能遮蔽内建函数，报告表示待核实的候选，不能单凭命中认定代码会执行不可信输入。
元组内嵌可变值、自定义工厂及其他返回可变对象的调用没有纳入默认值规则。

## 输出与预算

- `complete`：适用输入已覆盖。无 Python 文件时给出信息诊断 `NO_PYTHON_FILES`。
- `partial`：至少一侧或一份适用文件得到可用结果，但另有缺失、坏输入或预算限制。保留有效结果。
- `failed`：适用范围整体无法分析。保留诊断，协调器可跳过后续 AI Review。

空 findings 表示已覆盖范围未命中已知规则。缺失或损坏输入不能以空结果表示完整成功。
`head_sha` 始终来自输入快照。文件按仓库相对路径处理，发现按路径、行范围、规则 ID 排序。

默认每个 PR 处理最多 10 个 Python 文件，保留最多 100 条发现，函数上下文总量受
`ASTLimits.max_total_context_chars` 限制。文件级限制沿用 B-02。预算可由可信调用方
配置。达到上限并实际省略内容时返回诊断并保留已经计算的结果。预算默认值用于
本地工程保护，Q-03 的产品预算仍以团队确认结果为准。

```powershell
python -m pytest backend/tests/test_static_analyzer.py -v
python -m pytest backend/tests
python -m ruff check backend
python -m ruff format --check backend
```
