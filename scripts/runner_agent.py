#!/usr/bin/env python3
"""Agent 模式 runner：读取编码 Agent 事先写好的输出文件，不调用任何模型接口。

先用 `evolve.py export` 导出生成任务，由子代理按提示词处理每条输入并写出结果，再执行 eval / gate。
输出文件缺失时按平台无效样本处理。
"""
import json
import os
import sys
from pathlib import Path

from agent_files import output_path

case = json.load(sys.stdin)["case"]
path = output_path(Path.cwd(), os.environ["PE_VERSION"], case["id"], int(os.environ["PE_REPEAT"]))
if not path.exists():
    sys.exit(f"还没有生成输出：{path}（先执行 export 并让子代理写出该文件）")
sys.stdout.write(path.read_text(encoding="utf-8"))
