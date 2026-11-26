# prompt-evolve

让编码 Agent（Claude Code、Codex 等）**对着用例调提示词，而不是凭感觉调**的一个 Skill。

调提示词的时间大多花在"改完不知道好没好"。prompt-evolve 把这件事变成一个有账可查的循环：每轮只验证一个假设，只有在同条件下复测确实变好、且没有把别的用例改坏，改动才会留下。

```mermaid
flowchart LR
    A[建立评估标准<br/>Agent 起草 · 你核对 · 你注入] --> B[跑基线]
    B --> C[读失败<br/>归因]
    C --> D[提出一个假设<br/>做最小改动]
    D --> E{配对复测<br/>有增益且无回退?}
    E -- 是 --> F[保留为新的最优]
    E -- 否 --> G[舍弃]
    F --> C
    G --> C
    C -- 触顶 / 连续无增益 / 轮次用完 --> H[封存集评一次<br/>交付结论]
```

## 一分钟试跑（不需要 key）

```bash
git clone https://github.com/StriveCode/prompt-evolve.git prompt-evolve && cd prompt-evolve
bash examples/quickstart/demo.sh
```

它用一个假模型把完整流程走一遍：建标准、跑基线、三轮改写、封存集。最后打印的账本（节选）正好是这个工具要做的事：

```text
v000 → v001  accept   0.250 → 0.750（+0.500）  回退 0   假设：提示词没要求先给结论。补一句。
v001 → v002  reject   0.750 → 0.500（-0.250）  回退 4   假设：回复太长，改成强调简短。      ← 改长度时把"先给结论"弄丢了
v001 → v003  accept   0.750 → 1.000（+0.250）  回退 0   假设：保留原有要求，只补一句长度上限。
final 封存集  v000 0.167  →  v003 1.000
```

第二轮单看"回复变短了"像是改对了，但它让 4 条原本通过的用例变成不通过，所以被舍弃。假模型的分数只用来演示流程，不代表任何真实效果。

## 它和"让模型帮我改好一点"有什么不同

| | 直接让模型改 | prompt-evolve |
|---|---|---|
| 怎么知道变好了 | 看一两个例子的感觉 | 固定用例、固定打分，基线和候选配对比较 |
| 评估标准谁定 | 没有明确标准 | Agent 起草，你逐条核对，你可以随时加自己的标准 |
| 改坏了别的地方 | 通常发现不了 | 逐条用例对比，回退超过允许数就舍弃 |
| 什么时候停 | 改到满意或放弃 | 触顶、连续无增益或轮次用完时自动提示 |
| 是否过拟合 | 不知道 | 留一份封存用例，方案冻结后只评一次 |
| 事后能否复查 | 不能 | 每次运行的提示词、用例、输出、打分和结论都留档 |

## 三方分工

| 谁 | 做什么 |
|---|---|
| **你** | 决定标准：核对 Agent 起草的每一条，加上你自己的要求，确认后才算数 |
| **编码 Agent** | 起草评估标准、读失败找原因、改写提示词 |
| **脚本** | 跑用例、打分、配对比较、门控、记账（`scripts/evolve.py`，纯 Python 标准库） |

## 安装

需要 Python 3.10+，没有第三方依赖。把整个目录放进编码 Agent 的 skills 目录：

```bash
git clone https://github.com/StriveCode/prompt-evolve.git ~/.claude/skills/prompt-evolve          # Claude Code，个人
git clone https://github.com/StriveCode/prompt-evolve.git <项目>/.claude/skills/prompt-evolve     # 或者放进某个项目
```

然后对 Agent 说"用 prompt-evolve 调一下这份提示词"。它会先给你一份起草好的评估标准，等你核对。

自测：`cd scripts && python3 -m unittest test_evolve.py`

## 你需要准备什么

| 东西 | 说明 |
|---|---|
| 一份提示词 | 要调的那份，作为基线 |
| 真实输入 | 至少 8 条用来调（dev），另留几条封存（final） |
| 你对好坏的判断 | 你在意的标准；最好再给 6 条以上你判过好坏的真实输出 |
| 一种运行方式 | 模型接口，或者让 Agent 的子代理代跑（见下文） |

## 评估标准：Agent 起草，你核对，你注入

这是整个流程里最重要的一步。标准不可信，后面的循环只会把提示词改向打分器的偏好。

1. **Agent 起草**：从已有的人工判断、你给的样例、提示词的修改记录和正文里，把要求逐条列出来。每条标明两件事：

   | 维度 | 问什么 |
   |---|---|
   | 正确 | 有没有说错、说反、编造 |
   | 取舍 | 该有的有没有，不该有的有没有 |
   | 完整 | 关键内容有没有漏 |
   | 形式 | 格式、字段、人称、措辞 |

   | 评法 | 含义 |
   |---|---|
   | 机检 | 程序能直接判断 |
   | 评审 | 需要理解内容才能判断 |
   | 暂不评 | 这次不评，必须写原因 |

2. **你核对**：逐条说接受或否决。你没表态的保持"待确认"，不会被当成已接受。
3. **你注入**：你说的任何标准直接生效，和 Agent 起草的冲突时以你的为准。随时可以加，包括进化开始之后。

你用自然语言说就行，Agent 负责登记：

> R1 到 R5 接受，R7 不要。再加一条：每次回复不超过 200 字。R4 改成"必须先给结论再给理由"。

你核对时看到的清单长这样：

```text
## 用户注入的标准（优先于 Agent 起草的内容）
| R4 | 每条回复不超过 60 字 | 形式 | 机检 | max_chars 60 | 已接受 |

## Agent 起草、等用户确认
| R1 | 先给结论，再解释     | 取舍 | 机检   | contains 结论：            | 待确认 |
| R2 | 答复与店铺政策一致   | 正确 | 暂不评 | 没有政策原文可对照          | 待确认 |

## 确认前还要解决
- 有 2 条 Agent 起草的要求用户还没看过：R1, R2
- 维度「完整」没有任何要求；确实不适用也要登记一条「暂不评」并写明原因
```

脚本会拦住这些情况：还有待确认的条目、四个维度里有没覆盖的、暂不评没写原因。标准确认后任何改动都会让旧确认失效，并从基线重跑。你也可以让 Agent 自行决定、不逐条看，那样每次结论都会注明"未经用户确认"。

## 两种运行方式

**接口模式**：通过 OpenAI 兼容的 `/chat/completions` 调模型。

```bash
export PE_BASE_URL=https://<你的接口地址>/v1
export PE_API_KEY=<你的 key>      # 只从环境变量读取，不会写进任何文件
export PE_MODEL=<模型名>
```

**Agent 模式**：不调任何接口，由编码 Agent 派子代理来生成输出和评审。适合没有接口、接口限流，或者想先把流程走通的时候。评审任务会打乱顺序、去掉版本信息，评审者看不出哪份是改写前、哪份是改写后。

要调的如果是某个 Agent 里的提示词，可以用 `runner_exec.py` 包住它自己的回放命令，评测的就是它实际运行时的行为。

## 命令行速览

通常由 Agent 来执行这些命令；你也可以自己跑。

```bash
pe() { python3 /path/to/prompt-evolve/scripts/evolve.py "$@"; }

pe init --out ws --prompt 基线提示词.md --cases cases.jsonl     # 建工作区

pe criteria add --ws ws --requirement "…" --dimension 正确 --method 评审 --where "…"    # Agent 起草
pe criteria add --ws ws --origin user --requirement "…" --dimension 形式 --method 机检   # 你注入
pe criteria show --ws ws                                       # 给你核对的清单
pe criteria decide --ws ws --id R1,R2 --decision 已接受         # 记录你的决定
pe confirm-criteria --ws ws --by "你的名字"                     # 确认并冻结

pe eval --ws ws                                                # 跑基线
pe failures --ws ws                                            # 看失败：输入、输出、失分原因、trace
pe propose --ws ws --hypothesis "失败原因是…；改动…；预期…"      # 开一个候选版本，然后编辑它
pe gate --ws ws --cand v001                                    # 配对复测：保留 / 舍弃 / 无结论

pe status --ws ws                                              # 账本、当前最优、是否该停、下一步做什么
pe final --ws ws                                               # 封存集评测，只能成功执行一次
```

不确定进行到哪一步时执行 `status`，它会告诉你下一步。

用例文件一行一条：

```json
{"id": "case-01", "split": "dev", "input": "一条真实输入", "checks": [{"type": "contains", "value": "必须出现的内容"}, {"type": "max_chars", "value": 200}]}
```

内置 9 种机检：`contains`、`not_contains`、`regex`、`not_regex`、`equals`、`json_valid`、`json_equals`、`max_chars`、`min_chars`。需要理解内容的要求交给评审。完整的字段和接口约定见 [references/contracts.md](references/contracts.md)。

## 工作区里有什么

```
ws/
  criteria.json     评估标准（criteria.md 是给人看的视图）
  cases.jsonl       用例
  prompts/          v000 是基线，v001… 是候选；评测过的版本不能再改
  runs/             每次评测的完整证据：提示词、用例、输出、打分
  ledger.jsonl      账本：每一轮的假设、分数和结论，包括被舍弃的
```

你的源提示词全程不会被改动。最终版本写回原处是单独的一步，由你决定。

## 它保证什么

- **同条件比较**：候选和基线用同一批用例、同一种运行方式、同一套标准。条件变了，基线自动重跑。
- **不靠运气**：被舍弃的候选不能重复抽样；想再试要带着新假设另开版本。
- **故障不算失败**：接口报错、超时记为"平台无效样本"，那一轮结论是"无结论"，不计入轮次，也不会消耗封存集的那一次机会。
- **封存集不回流**：封存用例只评一次，逐条结果不能用来归因或再改写。
- **谁定的标准有记录**：标准未经你确认、校准标签全是 Agent 自己打的，都会在每次结论里提示并写进账本。
- **凭据不落盘**：key 只从环境变量读取，不进工作区、trace 或输出。

## 它不保证什么

- **不替你保证标准是对的。** 评估标准有多可信，结论就有多可信。标准全是从提示词本身提取的时候，测的只是"模型有没有照提示词做"，测不出提示词的要求本身对不对。
- **小样本的结论只能当筛选。** 用例少于 8 条时会提示；符号检验的 p 值随结果打印，供你判断增益是不是噪声。
- **只在它测的条件下成立。** 换模型、换用例范围，结论要重新验证。Agent 模式用的子代理模型和你的生产模型不同时，分数只说明相对变化。
- **不是所有问题都该改提示词。** 用例本身缺信息、工具返回结构难用、模型能力不够、接口超时，这些它会帮你分出来，但要到别处去修。

## 文件

| 文件 | 作用 |
|---|---|
| [SKILL.md](SKILL.md) | 给编码 Agent 读的完整操作方法 |
| [references/contracts.md](references/contracts.md) | 工作区、用例、评估标准、runner、scorer 的字段与接口约定 |
| [examples/quickstart/](examples/quickstart/) | 不需要 key 的试跑：假模型、示例用例、`demo.sh` |
| `scripts/evolve.py` | 命令行主程序 |
| `scripts/runner_chat.py`、`judge_chat.py` | 接口模式的运行与评审 |
| `scripts/runner_agent.py`、`judge_agent.py` | Agent 模式的运行与评审 |
| `scripts/runner_exec.py` | 包住一条已有命令来运行 |
| `scripts/test_evolve.py` | 自测 |
