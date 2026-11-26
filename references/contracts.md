# 工作区、评估标准、runner 与 scorer 合同

## 工作区

```
<ws>/
  evolve.json          运行条件、门控与停止条件
  criteria.json        评估标准：目标、计分方式、逐条要求（由 criteria 命令读写）
  criteria.md          从 criteria.json 生成的核对视图，不手改
  cases.jsonl          用例，一行一条
  calibration.jsonl    可选：人工判过好坏的输出，用来校准 scorer
  prompts/v000.md      基线；v001… 是候选，评测过的版本不能原地修改
  agent/gen/<version>/ Agent 模式：prompt.md、inputs/<case>.txt、outputs/<case>.<n>.txt
  agent/judge/b001/    Agent 模式：task-<i>.md、verdict-<i>.json、map.json
  runs/r001-v000-dev/  每次评测的冻结证据：prompt.md、cases.jsonl、conditions.json、results.jsonl、summary.json、traces/
  ledger.jsonl         追加式账本：init / criteria / eval / calibrate / propose / gate / final
```

当前最优版本由账本推出：最后一次 `accept` 的候选，没有则是 `v000`。

## cases.jsonl

| 字段 | 必填 | 含义 |
|---|---|---|
| `id` | 是 | 字母、数字、`._-`；真实来源已有 ID 时直接沿用 |
| `split` | 是 | `dev` 用于反复评测和归因；`final` 封存，只在冻结后评一次 |
| `input` | 是 | 字符串或 JSON；保持线上入口归一化后的真实形状 |
| `checks` | 否 | 确定性检查列表，见下表 |
| `expected` | 否 | 标准答案，交给裁判作参考，也会出现在失败报告里 |
| `rubric` | 否 | 这条用例自己的评分标准，交给裁判 |
| `notes` | 否 | 给归因的人看的备注 |

每条用例至少要有 `checks`，或者 `evolve.json` 配了 `scorer.command`。两者都有时，分数取平均，全部通过才算通过。

| check | `value` | 通过条件 |
|---|---|---|
| `contains` / `not_contains` | 字符串 | 输出包含 / 不包含；可加 `"ignore_case": true` |
| `regex` / `not_regex` | 正则 | 能 / 不能搜到 |
| `equals` | 字符串 | 去首尾空白后相等 |
| `json_valid` | 无 | 输出整体是合法 JSON |
| `json_equals` | 任意 JSON 值，另给 `path`（如 `result.items.0.type`） | 该路径的值相等 |
| `max_chars` / `min_chars` | 整数 | 输出长度上限 / 下限 |

## evolve.json

```json
{
  "runner": {"command": ["python3", "{skill}/runner_chat.py"], "timeout_seconds": 180},
  "scorer": {"command": null, "timeout_seconds": 180, "pass_threshold": 0.7, "min_agreement": 0.8, "rubric_file": null},
  "repeats": 1,
  "concurrency": 4,
  "gate": {"min_delta": 0.02, "max_regressions": 0, "min_cases": 8},
  "stop": {"max_rounds": 10, "max_stale_rounds": 3}
}
```

- `{skill}` 展开为本 Skill 的 `scripts/` 目录。命令在工作区目录下执行。
- `runner.note`：可选的自由文本，写明实际用了什么模型或生成者；它属于运行条件，会留在每次 run 的 `conditions.json` 里。
- `scorer.rubric_file`：评分标准文件，相对工作区；`judge_chat.py` 和 Agent 模式的评审任务都读它。
- `repeats`：每条用例跑几次。输出不稳定时调到 3，按用例取平均后再配对。
- `stop.max_rounds`、`stop.max_stale_rounds`：已决轮次上限、连续无增益上限。当前最优版本距满分不足 `gate.min_delta` 时也会提示停止。
- `gate.min_delta`：按用例平均后的分数增益门槛。`max_regressions`：允许多少条用例的通过率下降。`min_cases` 只触发提示，不阻断。
- 改动 `runner`、`scorer`、`repeats`、dev 用例、评估标准，或命令里以相对路径引用的工作区内 runner / scorer 脚本后，旧的基线 run 不再同条件，`gate` 会自动重跑基线。

## criteria.json

```json
{
  "goal": "这份提示词要产出什么",
  "scoring": "计分方式与通过线",
  "items": [
    {"id": "R1", "requirement": "一句用户读得懂的要求", "dimension": "正确|取舍|完整|形式",
     "method": "机检|评审|暂不评", "where": "落点或不评原因", "source": "出自哪里",
     "origin": "agent|user", "decision": "待确认|已接受|已否决", "note": ""}
  ]
}
```

`origin` 为 `user` 的条目登记时就是"已接受"；`agent` 起草的条目是"待确认"，由用户决定后改为"已接受"或"已否决"。被 `--replaces` 取代的条目记为"已否决"并注明取代它的编号。

## 评估标准的冻结与确认

评估标准指三类文件的原文：`criteria.json`、`scorer.rubric_file` 指向的评分标准、`scorer.command` 里以相对路径写出的工作区内脚本。每次 run 把它们的全文存进 `conditions.json`，比较时逐字比较。

- `confirm-criteria --by <确认人>` 在账本里记一条 `criteria` 事件，带确认人、当时的标准全文，以及用户注入和 Agent 起草的条数。存在下列情况时拒绝登记：没写目标或计分方式、没有任何要求、还有待确认的条目、某个维度没有要求、暂不评没写原因、有评审类要求但没配 scorer。
- 标准改动后，旧的 `criteria` 确认和 `calibrate` 结论都不再匹配，需要重新执行；`gate` 会重跑基线。
- `gate` 和 `final` 事件记录 `criteria_confirmed_by`（未确认为 null）；`gate` 事件另记 `calibration_labelers`。

## runner 合同

一次调用处理一条用例的一次重复。

- stdin：`{"prompt": "<候选提示词全文>", "case": {…完整用例…}}`
- stdout：模型或 Agent 的最终输出
- 退出码非 0 或超时：记为平台无效样本（`runner_error` / `runner_timeout`），不当作提示词的失败
- 环境变量：`PE_PROMPT_FILE`（本次 run 冻结的提示词文件）、`PE_TRACE_FILE`（可写；内容进入失败报告）、`PE_VERSION`、`PE_CASE_ID`、`PE_REPEAT`
- stderr 也会并入 trace

trace 写什么最有用：实际请求体（model、max tokens、thinking 等 wire config）、finish reason、usage、工具调用与报错。不要写凭据。

### 随附的 runner

**`runner_chat.py`**：单次调用提示词，OpenAI 兼容 `/chat/completions`。

| 环境变量 | 含义 |
|---|---|
| `PE_BASE_URL` | 含 `/v1` 的基地址 |
| `PE_API_KEY` | 只从环境读取，不落盘 |
| `PE_MODEL` | 被调优的模型 |
| `PE_MAX_TOKENS`、`PE_EXTRA_BODY`、`PE_HTTP_TIMEOUT` | 可选；`PE_EXTRA_BODY` 是并入请求体的 JSON（如 thinking、temperature），默认不传 temperature |
| `PE_MAX_ATTEMPTS` | 可选，默认 4。限流（429）、上游暂时不可用、5xx 和网络错误按 8s、16s、32s 退避重试；失败的尝试记入 trace 的 `failed_attempts`。重试耗时计入 runner 超时，接口不稳时调大 `timeout_seconds`、调低 `concurrency` |

提示词含 `{{input}}` 时，替换后作为单条 user 消息；否则提示词作 system，用例 `input` 作 user。

**`runner_exec.py`**：把候选提示词交给一条已有命令，适合 Agent 的 replay / fixture CLI。

```json
"runner": {"command": ["python3", "{skill}/runner_exec.py", "--cwd", "/abs/path/to/your-agent",
                       "--", "npm", "run", "--silent", "replay", "--", "--prompt-file", "{prompt_file}", "--input", "{input_file}"],
           "timeout_seconds": 600}
```

占位符：`{prompt_file}`、`{input_file}`、`{case_file}`、`{output_file}`、`{case_id}`。命令把结果写文件时加 `--read-output-file`。目标 CLI 需要能从参数或环境变量接收提示词文件；它只能读固定路径时，写一个小包装脚本把 `{prompt_file}` 复制到该 Agent 的**配置副本**再启动，并把 `concurrency` 设为 1。

**`runner_agent.py`**：Agent 模式。读取 `agent/gen/<version>/outputs/<case>.<n>.txt`，文件不存在时以非 0 退出。

## scorer 合同

- stdin：`{"case": {…}, "output": "<runner 输出>"}`
- 环境变量：`PE_VERSION`、`PE_CASE_ID`、`PE_REPEAT`；校准时 `PE_VERSION` 为 `calibration`，`PE_REPEAT` 是样本在校准文件里的行号
- stdout：`{"score": 0..1, "pass": 可选布尔, "reason": "失分原因"}`；没给 `pass` 时按 `score >= pass_threshold` 判定
- 退出码非 0、超时或输出不合法：记为 `scorer_error`，属于平台无效样本

`reason` 会原样进入失败报告，是归因的主要材料，写具体原文和依据。

**`judge_chat.py`**：按评分标准让模型打分。标准来自 `scorer.rubric_file`（没配时回落环境变量 `PE_JUDGE_RUBRIC_FILE`）和 / 或用例的 `rubric`；模型用 `PE_JUDGE_MODEL`（缺省回落 `PE_MODEL`）。裁判只看到标准、任务输入、参考答案和待评输出，看不到提示词和版本。

**`judge_agent.py`**：Agent 模式。按 `PE_VERSION`、`PE_CASE_ID`、`PE_REPEAT` 在 `agent/judge/*/map.json` 里找到对应的结论文件，要求其中有 `score`。自写 scorer 需要读结构化结论时，用 `agent_files.find_verdict(ws, version, case_id, repeat)` 取文件路径。评分标准文件由 `scorer.rubric_file`（相对工作区）指定。

## calibration.jsonl

```json
{"case_id": "dev-012", "output": "一份真实输出", "human_pass": true, "labeler": "PM"}
```

只接受 dev 用例。至少 6 条，判好与判坏都要有。`labeler` 必填，写明这条好坏是谁判的；由编码 Agent 自己判时写 `assistant`。`calibrate` 列出每条样本的人工判定、scorer 判定和分数，并报告一致率、放过的坏输出和误杀的好输出；一致率达到 `scorer.min_agreement` 才标记为可信。改了 scorer 配置或评估标准后需要重新校准。

## 门控结论

| 结论 | 条件 | 后果 |
|---|---|---|
| `accept` | 平均分增益 ≥ `min_delta`，且通过率下降的用例数 ≤ `max_regressions` | 候选成为当前最优 |
| `reject` | 上述任一条不满足 | 最优版本不变，计入连续无增益 |
| `inconclusive` | 基线或候选存在平台无效样本 | 不计入轮次；排除故障后对同一候选重新执行 `gate` |

符号检验 p 值随结果打印，用来判断增益是否可能只是噪声；它不参与门控。

`final` 遇到平台无效样本时同样不下结论，也不记入账本，可以在排除故障后重新执行；成功记入账本后不能再执行。
