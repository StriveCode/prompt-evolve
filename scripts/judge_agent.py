#!/usr/bin/env python3
"""Agent 模式 scorer：读取评审子代理写好的结论文件，不调用任何模型接口。

结论文件是 `{"score": 0..1, "reason": "…", "pass": 可选}`。先用 `evolve.py export --judge` 导出评审任务。
结论缺失或不合法时按 scorer 故障处理。
"""
import json
import os
import sys
from pathlib import Path

from agent_files import find_verdict

case = json.load(sys.stdin)["case"]
path = find_verdict(Path.cwd(), os.environ["PE_VERSION"], case["id"], int(os.environ["PE_REPEAT"]))
if path is None:
    sys.exit(f"还没有评审结论：{os.environ['PE_VERSION']} {case['id']}（先执行 export --judge 并让评审子代理写出结论）")
verdict = json.loads(path.read_text(encoding="utf-8"))
result = {"score": float(verdict["score"]), "reason": str(verdict.get("reason", ""))}
if "pass" in verdict:
    result["pass"] = bool(verdict["pass"])
json.dump(result, sys.stdout, ensure_ascii=False)
