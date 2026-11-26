#!/usr/bin/env python3
"""命令行 runner：把候选提示词交给一个已有命令（Agent 的 replay/fixture CLI、自写脚本）去跑。

用法（写在 evolve.json 的 runner.command 里）：
  ["python3", "{skill}/runner_exec.py", "--cwd", "/abs/path/to/your-agent", "--", "npm", "run", "replay", "--",
   "--prompt", "{prompt_file}", "--input", "{input_file}"]

`--` 之后的命令里可用占位符：
  {prompt_file}  本次 run 冻结的候选提示词文件
  {input_file}   临时文件，内容是用例 input（字符串原样写入，其余写成 JSON）
  {case_file}    临时文件，内容是完整用例 JSON
  {output_file}  临时文件路径；配合 --read-output-file 让命令把结果写到这里
  {case_id}      用例 id

默认取命令的 stdout 作为输出。命令的 stderr 会进入 trace，供失败归因使用。
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile

parser = argparse.ArgumentParser()
parser.add_argument("--cwd", help="命令的工作目录，例如目标 Agent 的包目录")
parser.add_argument("--read-output-file", action="store_true", help="从 {output_file} 读取输出，而不是 stdout")
parser.add_argument("command", nargs=argparse.REMAINDER)
args = parser.parse_args()
command = args.command[1:] if args.command[:1] == ["--"] else args.command
if not command:
    sys.exit("runner_exec.py：`--` 之后需要一条命令")

payload = json.load(sys.stdin)
case = payload["case"]
with tempfile.TemporaryDirectory(prefix="prompt-evolve-") as tmp:
    input_file, case_file, output_file = (os.path.join(tmp, n) for n in ("input.txt", "case.json", "output.txt"))
    with open(input_file, "w", encoding="utf-8") as fh:
        fh.write(case["input"] if isinstance(case["input"], str) else json.dumps(case["input"], ensure_ascii=False))
    with open(case_file, "w", encoding="utf-8") as fh:
        json.dump(case, fh, ensure_ascii=False)
    values = {"prompt_file": os.environ["PE_PROMPT_FILE"], "input_file": input_file, "case_file": case_file,
              "output_file": output_file, "case_id": case["id"]}
    resolved = command
    for key, value in values.items():
        resolved = [part.replace("{" + key + "}", value) for part in resolved]
    proc = subprocess.run(resolved, cwd=args.cwd, capture_output=True, text=True)
    sys.stderr.write(proc.stderr[-8000:])
    if proc.returncode != 0:
        sys.exit(proc.returncode)
    if args.read_output_file:
        if not os.path.exists(output_file):
            sys.exit("命令没有写出 {output_file}")
        with open(output_file, encoding="utf-8") as fh:
            sys.stdout.write(fh.read())
    else:
        sys.stdout.write(proc.stdout)
