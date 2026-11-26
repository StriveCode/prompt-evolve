"""Agent 模式的文件约定：由编码 Agent（及其子代理）代替模型接口生成输出、代替裁判接口给出评审。

<ws>/agent/gen/<version>/prompt.md              该版本提示词的副本
<ws>/agent/gen/<version>/inputs/<case>.txt      用例输入
<ws>/agent/gen/<version>/outputs/<case>.<n>.txt 生成者写入的输出（n 是第几次重复）
<ws>/agent/judge/<batch>/task-<i>.md            打乱顺序、不含版本信息的评审任务
<ws>/agent/judge/<batch>/verdict-<i>.json       评审者写入的结论
<ws>/agent/judge/<batch>/map.json               任务序号到 (version, case, repeat) 的对应，只给脚本用
"""
from __future__ import annotations

import json
from pathlib import Path

CALIBRATION = "calibration"


def gen_dir(ws: Path, version: str) -> Path:
    return ws / "agent" / "gen" / version


def output_path(ws: Path, version: str, case_id: str, repeat: int) -> Path:
    return gen_dir(ws, version) / "outputs" / f"{case_id}.{repeat}.txt"


def judge_batches(ws: Path) -> list[Path]:
    return sorted(p for p in (ws / "agent" / "judge").glob("b[0-9][0-9][0-9]") if (p / "map.json").exists())


def find_verdict(ws: Path, version: str, case_id: str, repeat: int) -> Path | None:
    """最近一个登记了该样本的评审批次里的结论文件；还没写出时返回 None。"""
    for batch in reversed(judge_batches(ws)):
        for index, item in json.loads((batch / "map.json").read_text(encoding="utf-8")).items():
            if (item["version"], item["case_id"], int(item["repeat"])) == (version, case_id, int(repeat)):
                path = batch / f"verdict-{index}.json"
                return path if path.exists() else None
    return None
