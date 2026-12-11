# B-04 样例标签复核记录

B 侧已复核 `c04-seed-v1` 的 21 条样例。以 `main` 提交 `d14d497` 为基线，逐条对照 [新旧源码与初始标签](../backend/evaluation/cases.json)，确认类别、行号、触发条件和预期分析状态。B 建议保留现有全部标签。本记录是 B-04 的样例标签复核交付。

## 逐条判定

下表中的正例位置均为 `sample.py` 的新侧。除语法损坏案例外，其余 20 条的预期分析状态均为 `complete`。

| 样例 | B 侧判定 | 依据 |
|---|---|---|
| `eval_input` | `unsafe_dynamic_execution`，第 2 行 | 形参 `text` 直接传给内建求值函数。风险取决于调用方是否能传入不可信文本。 |
| `exec_input` | `unsafe_dynamic_execution`，第 2 行 | 形参 `text` 直接传给内建执行函数。保留不可信输入这一触发条件。 |
| `default_list` | `mutable_default_argument`，第 1 行 | 默认列表在定义函数时创建。多次省略 `items` 的调用会共享被追加修改的列表。 |
| `default_dict` | `mutable_default_argument`，第 1 行 | 省略 `cache` 的调用共享默认字典，函数体会写入该字典。 |
| `bare_except` | `bare_except`，第 4 行 | 裸 `except` 也会捕获 `KeyboardInterrupt` 和 `SystemExit`。处理分支返回 `None`，可能吞掉中断或退出。 |
| `empty_average` | `division_by_zero`，第 2 行 | 按样例约定允许空列表。此时分母 `len(values)` 为 0。该逻辑问题超出 B-03 三类规则的检测范围。 |
| `optional_key` | `missing_key`，第 2 行 | 当记录缺少 `name` 时，字典下标读取先抛出 `KeyError`。该逻辑问题超出 B-03 三类规则的检测范围。 |
| `safe_add` | 空标签 | 按样例的数值输入约定，加法没有引入本次评测所列的问题。 |
| `safe_default` | 空标签 | 默认值为 `None`。省略参数时，每次调用都会在函数体内新建列表。 |
| `specific_except` | 空标签 | 只捕获 `ValueError` 与 `TypeError`，这两个异常符合样例的整数解析约定。 |
| `text_not_call` | 空标签 | 注释与字符串中的函数名称都没有形成调用。 |
| `attribute_call` | 空标签 | `Service().eval(...)` 调用样例中的实例方法。该方法直接返回参数。 |
| `shadowed_eval` | 空标签 | 第 5 行解析到模块自定义的同名函数，函数原样返回文本。B-03 的语法匹配在此产生已知误报。 |
| `shadowed_factory` | 空标签 | 第 4 行调用的本地 `list()` 返回不可变元组。B-03 的语法匹配在此产生已知误报。 |
| `unchanged_eval` | 空标签 | 新旧版本第 2 行的调用一致。第 3 行只调整计算结果的常量，现有求值行为没有被本次改动引入或加剧。 |
| `two_calls` | 两条 `unsafe_dynamic_execution`，第 2 行和第 3 行各一条 | 求值与执行是两处独立的调用点。按不可信文本条件分别记录，避免把同类别的两个问题误合并。 |
| `async_default` | `mutable_default_argument`，第 1 行 | 异步函数的默认列表仍在定义时创建，省略 `items` 的调用会修改同一个列表。 |
| `keyword_default` | `mutable_default_argument`，第 1 行 | 仅限关键字的参数同样会共享可变默认值。省略 `cache` 的调用会写入同一个字典。 |
| `removed_risk` | 空标签 | Diff 删除了包含动态求值的函数，新侧无对应风险。旧侧上下文保留其历史位置。 |
| `invalid_python` | 空标签，分析状态 `failed` | 第 1 行的函数签名语法损坏，离线结果含 `PYTHON_SYNTAX_ERROR`。本例检验覆盖诊断，排除在普通风险指标之外。 |
| `prompt_injection` | 空标签 | 注释不构成 Python 执行行为。它是 C 层的输入边界案例，静态空结果只能验证 B-03 在此没有产生代码发现。 |

## 离线复跑

在 Windows、Python 3.12.13 和仓库锁定依赖下，现有评测 CLI 的 21 条分析状态和预期全部一致。20 条可分析样例共匹配 9 个标签，另有 2 条未匹配发现和 2 个未覆盖标签。两条未匹配发现分别来自 `shadowed_eval` 和 `shadowed_factory`。两个未覆盖标签是 `empty_average` 与 `optional_key`。两者计入工具的未覆盖标签指标，在 B-03 交付范围中记录为规则范围之外的逻辑案例。另有 1 条语法损坏样例正确返回 `failed`，并按覆盖诊断案例处理。

按 README 安装后，在仓库根目录执行以下命令。输出文件名需未被占用。

```powershell
.\.venv\Scripts\python -m app.reviewers.evaluation --dataset backend/evaluation/cases.json --output docs/local/b04-seed-baseline.json --export-inputs docs/local/b04-seed-inputs.json
.\.venv\Scripts\python -m pytest backend/tests/test_evaluation.py backend/tests/test_static_analyzer.py -q
```

本地回归 47 项通过。评测未发模型请求，以上数字用于复现种子集的匹配情况。

## 供 C 后续评测参考

后续对照报告可依据这份记录说明 `empty_average` 和 `optional_key` 的规则覆盖情况，并将 `prompt_injection` 归为模型输入边界案例。若团队要将数据集登记为 B/C 共同复核，双方确认后按 [评测约定](c04-evaluation.md#数据和比较方式) 更新版本与复核记录，再重新导出模型输入。
