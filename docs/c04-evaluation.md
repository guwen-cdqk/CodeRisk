# C-04：离线质量基线与响应回放

本轮完成评测工具和初始样例，不代表已经完成双模型质量实验。默认命令不读取 Key、不发网络请求、不执行样例源码。

## 数据和比较方式

样例位于 `backend/evaluation/cases.json`，版本 `c04-seed-v1`：21 条手写 Python 修改，其中 20 条可分析、1 条用于验证语法损坏时失败。覆盖三类静态规则、普通修改、名称遮蔽、删除、未修改的旧风险、两处独立问题、局部逻辑风险和提示注入注释。

标签由 C 给出初稿，`label_status=c_seed_awaiting_b_review`。B 需要复核位置、类别、触发条件及反例；修改数据或标签必须更新版本并重新导出输入，不能为了漂亮结果删掉失败案例。名称遮蔽的语法规则命中属于已知局限，不应直接认定为真实代码执行风险。

B/C 完成复核后，可在数据中改为 `label_status=reviewed`、补 `reviewed_by=["B","C"]` 并更新版本；工具已支持该状态，不需要再改评测代码。记录是人工声明，不代替实际复核。

工具支持三种方式：

| method | 输入与结果 |
|---|---|
| static | 实际 B 分析器结果，不调用模型 |
| diff_only | 同一个 review-v2 任务提示词，移除 B 函数上下文和静态发现；保留 Diff 和覆盖诊断 |
| context | 正式 C 输入，包含 B 上下文与静态发现，并经过证据门禁和结果融合 |

两种模型输入均导出后再使用已有 provider 调用。使用相同模型、温度和输出上限比较，不能把不同模型/参数的差异都归因于上下文。

## 运行静态基线和导出输入

在仓库根目录，完成 README 的后端安装后执行：

```powershell
.\.venv\Scripts\python -m app.reviewers.evaluation --dataset backend/evaluation/cases.json --output docs/local/c04-baseline.json --export-inputs docs/local/c04-inputs.json
```

输出目录已被 Git 忽略。工具拒绝覆盖已有文件，重跑时使用新的文件名。语法损坏案例不导出模型请求，也不作为普通“无风险”计分。

本轮实际静态基线：20 条可分析样例中，9 个标签匹配、2 条发现未匹配标签、2 个标签未覆盖；另有 1 条正确返回 failed。它暴露了名称遮蔽与规则之外的逻辑问题，不是经独立标注后的准确率结论。

## 回放模型输出

导出文件中的每条记录包含 case_id、method、input_sha256 和完整 ModelInput。后续获得真实调用授权后，C 用 provider 生成响应，将结果保存为以下结构；也可先用模拟响应验证工具。不要手写模型用量或把模拟结果称为真实实验。

```json
{
  "dataset_version": "c04-seed-v1",
  "prompt_version": "review-v2",
  "predictions": [
    {
      "case_id": "eval_input",
      "method": "context",
      "model": "实际模型标识",
      "input_sha256": "导出记录中的64位哈希",
      "draft": {"summary": "实际模型摘要", "findings": []},
      "elapsed_seconds": 1.2,
      "usage": null,
      "temperature": 0,
      "max_output_tokens": 2048
    }
  ]
}
```

上面是格式说明，需替换占位值；usage 未知用 null，已知时提供实际 prompt_tokens/completion_tokens/total_tokens。真实失败也必须在实验记录中保留，不应伪造空草稿；当前回放文件仅接收已获得的结构化草稿，失败请求需另附失败次数和原因。

```powershell
.\.venv\Scripts\python -m app.reviewers.evaluation --dataset backend/evaluation/cases.json --predictions docs/local/model-responses.json --output docs/local/c04-replay.json
```

数据版本、提示词版本、输入哈希不一致，未知样例、整体不可用样例或重复的模型/method/case 组合会被拒绝。未提供的响应不会被当作成功，summary 会列 evaluated_cases 与 available_cases。

## 怎样读结果

- `metrics` 统计最终融合发现；`ai_only_metrics` 单独核对通过证据门禁、尚未与静态结果融合的 AI 候选，避免将静态命中算作模型能力，也避免去重后误认为 AI 没有发现。
- 匹配仅核对类别、路径、代码侧及标签行段是否被引用范围包含，采用一对一最大匹配；一个宽泛引用不能得多个命中，重复意见不能重复得分。
- 类别是自由文本，模型用别名时需人工记录归一映射；不能仅凭类别未匹配就断定模型漏报。
- 必须另行人工判断原因、条件、严重程度和建议是否成立。位置正确不等于意见正确，空结果也不等于安全。
- coverage failed 不计入普通风险指标；gate_incomplete、诊断、原始 AI 数量、用量和耗时分别保存。当前 summary 统计融合发现，AI 单独指标逐案例提供。

## 去重回归与剩余工作

C-03 对已验证的三类规则采用有限位置归并：同类别、路径、代码侧，AI 引用包含唯一静态锚点及其字面证据时保留原静态发现，并加信息诊断 `DUPLICATE_FINDING_MERGED`。多个锚点、未知规则、不同类别不自动归并；虚构证据先拒绝，不能通过归并绕过校验。这是启发式位置分组，宽泛意见可能仍需人工拆分，不能保证语义等价。

离线回放 12 月 8 日已保存的 DeepSeek 最终 AI 候选：eval、可变默认参数、裸 except 均从 2 条归并为 1 条，普通加法仍为 0 条。没有新增 API 请求；这不重新测量模型质量或速度，原报告未覆盖被旧门禁拒绝的原始候选。

B 侧已完成 [21 条样例复核](b04-label-review.md)。C 后续可将复核结果用于评测，在明确数据范围和预算后进行真实 DeepSeek/Qwen 对照。Qwen Key 尚未配置。本轮没有扩展此前只限 4 条合成样例的真实调用范围。
