#!/usr/bin/env python3
"""可选 scorer：用模型按评分标准给输出打 0..1 分。

评分标准来自 evolve.json 的 scorer.rubric_file（相对工作区；没配时回落环境变量 PE_JUDGE_RUBRIC_FILE）和用例自己的
`rubric`；两者都有时一起给出。写在 scorer.rubric_file 里的标准会随评估标准一起冻结。
用例的 `expected` 作为参考答案提供。模型用 PE_JUDGE_MODEL（缺省回落 PE_MODEL），其余环境变量同 runner_chat.py。
裁判看不到被评测的提示词和版本号。使用前先用 evolve.py calibrate 在人工判过好坏的输出上校准。
"""
import json
import os
import re
import sys

from chat_client import chat, env

payload = json.load(sys.stdin)
case, output = payload["case"], payload["output"]
rubric_parts = []
rubric_file = None
if os.path.exists("evolve.json"):  # scorer 在工作区目录下执行
    with open("evolve.json", encoding="utf-8") as fh:
        rubric_file = (json.load(fh).get("scorer") or {}).get("rubric_file")
rubric_file = rubric_file or os.environ.get("PE_JUDGE_RUBRIC_FILE")
if rubric_file:
    with open(rubric_file, encoding="utf-8") as fh:
        rubric_parts.append(fh.read().strip())
if case.get("rubric"):
    rubric_parts.append(str(case["rubric"]))
if not rubric_parts:
    sys.exit(f"用例 {case['id']} 没有 rubric，evolve.json 也没有 scorer.rubric_file")

sections = [
    "你是评审。按评分标准判断下面这份输出完成任务的质量，只依据标准和给出的材料。",
    "## 评分标准\n" + "\n\n".join(rubric_parts),
    "## 任务输入\n" + (case["input"] if isinstance(case["input"], str) else json.dumps(case["input"], ensure_ascii=False)),
]
if case.get("expected"):
    expected = case["expected"]
    sections.append("## 参考答案\n" + (expected if isinstance(expected, str) else json.dumps(expected, ensure_ascii=False)))
sections.append("## 待评输出\n" + (output or "（空输出）"))
sections.append('只返回一个 JSON 对象：{"reason": "指出具体原文和依据的一两句话", "score": 0 到 1 之间的小数}')

text, _ = chat(env("PE_JUDGE_MODEL", os.environ.get("PE_MODEL")), [{"role": "user", "content": "\n\n".join(sections)}])
match = re.search(r"\{.*\}", text, re.DOTALL)
if not match:
    sys.exit(f"裁判没有返回 JSON：{text[:300]}")
verdict = json.loads(match.group(0))
json.dump({"score": max(0.0, min(1.0, float(verdict["score"]))), "reason": str(verdict.get("reason", ""))},
          sys.stdout, ensure_ascii=False)
