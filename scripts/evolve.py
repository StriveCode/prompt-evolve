#!/usr/bin/env python3
"""prompt-evolve：提示词自进化的确定性底座。

脚本只做可重复的部分：按固定用例跑提示词版本、打分、配对比较、门控、记账。
读失败归因与改写提示词由调用本 Skill 的编码 Agent 完成。只依赖标准库，Python 3.10+。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))
from agent_files import CALIBRATION, find_verdict, gen_dir, judge_batches, output_path  # noqa: E402

SPLITS = ("dev", "final")
INVALID_STATUSES = ("runner_error", "runner_timeout", "scorer_error")
CHECK_TYPES = (
    "contains", "not_contains", "regex", "not_regex", "equals",
    "json_valid", "json_equals", "max_chars", "min_chars",
)
TRACE_LIMIT = 20000

DEFAULT_CONFIG = {
    "runner": {"command": ["python3", "{skill}/runner_chat.py"], "timeout_seconds": 180},
    "scorer": {"command": None, "timeout_seconds": 180, "pass_threshold": 0.7, "min_agreement": 0.8, "rubric_file": None},
    "repeats": 1,
    "concurrency": 4,
    "gate": {"min_delta": 0.02, "max_regressions": 0, "min_cases": 8},
    "stop": {"max_rounds": 10, "max_stale_rounds": 3},
}

EXAMPLE_CASES = [
    {"id": "example-dev-1", "split": "dev", "input": "把这里换成一条真实输入",
     "checks": [{"type": "contains", "value": "必须出现的内容"}, {"type": "max_chars", "value": 200}],
     "notes": "示例，开始前整份替换为真实用例"},
    {"id": "example-final-1", "split": "final", "input": "封存用例：只在方案冻结后评测一次",
     "checks": [{"type": "not_regex", "value": "不应出现的模式"}]},
]


DIMENSIONS = {
    "正确": "内容是否忠实于输入，有没有说错、说反、编造",
    "取舍": "该有的有没有，不该有的有没有",
    "完整": "关键内容有没有漏",
    "形式": "格式、字段、长度、人称、措辞等约定",
}
METHODS = ("机检", "评审", "暂不评")
DECISIONS = ("待确认", "已接受", "已否决")


class UserError(Exception):
    pass


# ---------- 工作区读写 ----------

def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def load_config(ws: Path) -> dict:
    path = ws / "evolve.json"
    if not path.exists():
        raise UserError(f"找不到 {path}，先执行 init")
    cfg = json.loads(path.read_text(encoding="utf-8"))
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    for key, value in cfg.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(value)
        else:
            merged[key] = value
    if not merged["runner"].get("command"):
        raise UserError("evolve.json 缺少 runner.command")
    if int(merged["repeats"]) < 1:
        raise UserError("repeats 至少为 1")
    return merged


def load_cases(path: Path) -> list[dict]:
    if not path.exists():
        raise UserError(f"找不到用例文件 {path}")
    cases, seen = [], set()
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            case = json.loads(line)
        except json.JSONDecodeError as exc:
            raise UserError(f"cases.jsonl 第 {lineno} 行不是合法 JSON：{exc}") from exc
        cid = case.get("id")
        if not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", cid):
            raise UserError(f"第 {lineno} 行：id 必须是由字母、数字、._- 组成的字符串")
        if cid in seen:
            raise UserError(f"用例 id 重复：{cid}")
        seen.add(cid)
        if case.get("split") not in SPLITS:
            raise UserError(f"用例 {cid}：split 必须是 dev 或 final")
        if "input" not in case:
            raise UserError(f"用例 {cid}：缺少 input")
        for check in case.get("checks", []):
            if check.get("type") not in CHECK_TYPES:
                raise UserError(f"用例 {cid}：未知 check 类型 {check.get('type')!r}，可用：{', '.join(CHECK_TYPES)}")
            if check["type"] != "json_valid" and "value" not in check:
                raise UserError(f"用例 {cid}：check {check['type']} 缺少 value")
            if check["type"] in ("regex", "not_regex"):
                try:
                    re.compile(check["value"])
                except re.error as exc:
                    raise UserError(f"用例 {cid}：正则无法编译：{exc}") from exc
        cases.append(case)
    return cases


def read_ledger(ws: Path) -> list[dict]:
    path = ws / "ledger.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def append_ledger(ws: Path, event: dict) -> None:
    with (ws / "ledger.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": now(), **event}, ensure_ascii=False) + "\n")


def prompt_path(ws: Path, version: str) -> Path:
    path = ws / "prompts" / f"{version}.md"
    if not path.exists():
        raise UserError(f"找不到提示词版本 {path}")
    return path


def versions(ws: Path) -> list[str]:
    return sorted(p.stem for p in (ws / "prompts").glob("v[0-9][0-9][0-9].md"))


def best_version(ledger: list[dict]) -> str:
    best = "v000"
    for event in ledger:
        if event.get("event") == "gate" and event.get("verdict") == "accept":
            best = event["cand"]
    return best


def run_dirs(ws: Path) -> list[Path]:
    return sorted(p for p in (ws / "runs").glob("r[0-9]*") if (p / "summary.json").exists())


def load_summary(run_dir: Path) -> dict:
    return json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))


def load_results(run_dir: Path) -> list[dict]:
    return [json.loads(line) for line in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines() if line]


def resolve_run(ws: Path, run_id: str) -> Path:
    run_dir = ws / "runs" / run_id
    if not (run_dir / "summary.json").exists():
        raise UserError(f"找不到已完成的 run：{run_id}")
    return run_dir


# ---------- 打分 ----------

def json_lookup(text: str, dotted: str):
    value = json.loads(text)
    for part in [p for p in dotted.split(".") if p]:
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def run_check(check: dict, output: str) -> tuple[bool, str]:
    kind, value = check["type"], check.get("value")
    text = output.lower() if check.get("ignore_case") and isinstance(value, str) else output
    needle = value.lower() if check.get("ignore_case") and isinstance(value, str) else value
    if kind == "contains":
        ok = needle in text
    elif kind == "not_contains":
        ok = needle not in text
    elif kind in ("regex", "not_regex"):
        found = re.search(value, output, re.IGNORECASE if check.get("ignore_case") else 0) is not None
        ok = found if kind == "regex" else not found
    elif kind == "equals":
        ok = text.strip() == str(needle).strip()
    elif kind == "max_chars":
        ok = len(output) <= int(value)
    elif kind == "min_chars":
        ok = len(output) >= int(value)
    else:
        try:
            if kind == "json_valid":
                json.loads(output)
                ok = True
            else:
                ok = json_lookup(output, check.get("path", "")) == value
        except (ValueError, KeyError, IndexError, TypeError):
            ok = False
    label = kind if value is None else f"{kind}({json.dumps(value, ensure_ascii=False)})"
    if check.get("path"):
        label += f"@{check['path']}"
    return ok, label


def expand(command: list[str]) -> list[str]:
    return [part.replace("{skill}", str(SCRIPTS_DIR)) for part in command]


def score_output(cfg: dict, ws: Path, case: dict, output: str, version: str, repeat: int) -> dict:
    """返回 {status, score, pass, reasons}。checks 与 scorer 命令都存在时取平均分、全部通过才算通过。"""
    parts, passes, reasons = [], [], []
    checks = case.get("checks") or []
    if checks:
        outcomes = [run_check(check, output) for check in checks]
        parts.append(sum(ok for ok, _ in outcomes) / len(outcomes))
        passes.append(all(ok for ok, _ in outcomes))
        reasons += [f"未通过 {label}" for ok, label in outcomes if not ok]
    scorer = cfg["scorer"]
    if scorer.get("command"):
        try:
            proc = subprocess.run(
                expand(scorer["command"]), input=json.dumps({"case": case, "output": output}, ensure_ascii=False),
                capture_output=True, text=True, timeout=scorer["timeout_seconds"], cwd=ws,
                env={**os.environ, "PE_VERSION": version, "PE_CASE_ID": case["id"], "PE_REPEAT": str(repeat)},
            )
            if proc.returncode != 0:
                raise ValueError(f"exit {proc.returncode}: {proc.stderr.strip()[-500:]}")
            verdict = json.loads(proc.stdout)
            score = float(verdict["score"])
            if not 0 <= score <= 1:
                raise ValueError(f"score 超出 0..1：{score}")
        except subprocess.TimeoutExpired:
            return {"status": "scorer_error", "score": 0.0, "pass": False, "reasons": ["scorer 超时"]}
        except (ValueError, KeyError, TypeError) as exc:
            return {"status": "scorer_error", "score": 0.0, "pass": False, "reasons": [f"scorer 输出无效：{exc}"]}
        parts.append(score)
        ok = bool(verdict["pass"]) if "pass" in verdict else score >= scorer["pass_threshold"]
        passes.append(ok)
        if verdict.get("reason") and not ok:
            reasons.append(f"scorer：{verdict['reason']}")
    if not parts:
        raise UserError(f"用例 {case['id']} 没有 checks，evolve.json 也没有 scorer.command，无法打分")
    return {"status": "ok", "score": sum(parts) / len(parts), "pass": all(passes), "reasons": reasons}


# ---------- 执行 ----------

def run_one(cfg: dict, ws: Path, run_dir: Path, version: str, prompt: str, case: dict, repeat: int) -> dict:
    trace_file = run_dir / "traces" / f"{case['id']}.{repeat}.txt"
    env = {**os.environ, "PE_PROMPT_FILE": str(run_dir / "prompt.md"), "PE_TRACE_FILE": str(trace_file),
           "PE_VERSION": version, "PE_CASE_ID": case["id"], "PE_REPEAT": str(repeat)}
    record = {"case_id": case["id"], "repeat": repeat}
    started = time.monotonic()
    try:
        proc = subprocess.run(
            expand(cfg["runner"]["command"]), input=json.dumps({"prompt": prompt, "case": case}, ensure_ascii=False),
            capture_output=True, text=True, timeout=cfg["runner"]["timeout_seconds"], env=env, cwd=ws,
        )
    except subprocess.TimeoutExpired:
        return {**record, "status": "runner_timeout", "score": 0.0, "pass": False, "output": "",
                "reasons": [f"runner 超过 {cfg['runner']['timeout_seconds']}s"],
                "latency_ms": int((time.monotonic() - started) * 1000)}
    except OSError as exc:
        return {**record, "status": "runner_error", "score": 0.0, "pass": False, "output": "",
                "reasons": [f"runner 无法启动：{exc}"], "latency_ms": 0}
    record["latency_ms"] = int((time.monotonic() - started) * 1000)
    trace = trace_file.read_text(encoding="utf-8", errors="replace") if trace_file.exists() else ""
    if proc.stderr.strip():
        trace = (trace + "\n[stderr]\n" + proc.stderr.strip()).strip()
    if trace:
        record["trace"] = trace[-TRACE_LIMIT:]
    if proc.returncode != 0:
        return {**record, "status": "runner_error", "score": 0.0, "pass": False, "output": proc.stdout,
                "reasons": [f"runner exit {proc.returncode}: {proc.stderr.strip()[-300:]}"]}
    output = proc.stdout.strip()
    return {**record, "output": output, **score_output(cfg, ws, case, output, version, repeat)}


def load_criteria(ws: Path) -> dict:
    path = ws / "criteria.json"
    if not path.exists():
        raise UserError(f"找不到 {path}；用 init 建的工作区会自带，旧工作区可以新建一个 {{\"goal\": \"\", \"scoring\": \"\", \"items\": []}}")
    return json.loads(path.read_text(encoding="utf-8"))


def live_items(criteria: dict) -> list[dict]:
    return [item for item in criteria["items"] if item["decision"] != "已否决"]


def criteria_problems(criteria: dict, cfg: dict) -> list[str]:
    """确认之前必须解决的问题。"""
    problems = []
    items = live_items(criteria)
    if not criteria.get("goal", "").strip():
        problems.append("还没写这份提示词要产出什么（criteria set --goal）")
    if not criteria.get("scoring", "").strip():
        problems.append("还没写计分方式与通过线（criteria set --scoring）")
    if not items:
        problems.append("还没有任何要求")
    pending = [item["id"] for item in items if item["decision"] == "待确认"]
    if pending:
        problems.append(f"有 {len(pending)} 条 Agent 起草的要求用户还没看过：{', '.join(pending)}")
    for name in DIMENSIONS:
        if not any(item["dimension"] == name for item in items):
            problems.append(f"维度「{name}」没有任何要求；确实不适用也要登记一条「暂不评」并写明原因")
    for item in items:
        if item["method"] == "暂不评" and not item.get("where", "").strip():
            problems.append(f"{item['id']} 标为暂不评但没写原因")
    if any(item["method"] == "评审" for item in items) and not cfg["scorer"].get("command"):
        problems.append("有需要评审的要求，但 evolve.json 没有配置 scorer.command")
    return problems


def render_criteria(criteria: dict, cfg: dict) -> str:
    def table(items: list[dict]) -> list[str]:
        rows = ["| 编号 | 要求 | 维度 | 评法 | 落点或不评原因 | 来源 | 状态 |", "|---|---|---|---|---|---|---|"]
        for item in items:
            cells = [item["id"], item["requirement"], item["dimension"], item["method"], item.get("where", ""),
                     item.get("source", ""), item["decision"] + (f"（{item['note']}）" if item.get("note") else "")]
            rows.append("| " + " | ".join(str(c).replace("|", "｜").replace("\n", " ") for c in cells) + " |")
        return rows

    items = criteria["items"]
    groups = [
        ("用户注入的标准（优先于 Agent 起草的内容）", [i for i in items if i["origin"] == "user" and i["decision"] != "已否决"]),
        ("Agent 起草、等用户确认", [i for i in items if i["origin"] == "agent" and i["decision"] == "待确认"]),
        ("Agent 起草、用户已接受", [i for i in items if i["origin"] == "agent" and i["decision"] == "已接受"]),
        ("已否决或被取代", [i for i in items if i["decision"] == "已否决"]),
    ]
    lines = ["# 评估标准", "", "本文件由 `evolve.py criteria` 从 criteria.json 生成，用来阅读和核对；修改请用命令，不要手改。", "",
             "## 这份提示词要产出什么", "", criteria.get("goal", "").strip() or "（未填）", "",
             "## 计分与通过线", "", criteria.get("scoring", "").strip() or "（未填）", ""]
    for title, group in groups:
        if group:
            lines += [f"## {title}", ""] + table(group) + [""]
    lines += ["## 维度覆盖", "", "| 维度 | 问什么 | 机检 | 评审 | 暂不评 |", "|---|---|---|---|---|"]
    for name, question in DIMENSIONS.items():
        cells = [", ".join(i["id"] for i in live_items(criteria) if i["dimension"] == name and i["method"] == m) or "—" for m in METHODS]
        lines.append(f"| {name} | {question} | " + " | ".join(cells) + " |")
    problems = criteria_problems(criteria, cfg)
    lines += ["", "## 确认前还要解决", ""] + ([f"- {problem}" for problem in problems] or ["没有。可以请用户确认。"])
    return "\n".join(lines) + "\n"


def save_criteria(ws: Path, criteria: dict, cfg: dict) -> None:
    (ws / "criteria.json").write_text(json.dumps(criteria, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (ws / "criteria.md").write_text(render_criteria(criteria, cfg), encoding="utf-8")


def standard_snapshot(cfg: dict, ws: Path) -> dict:
    """评估标准的全部文本：criteria.json、评分标准文件，以及 scorer 命令里位于工作区内的脚本。按原文比较，改一个字都算变了。"""
    names = ["criteria.json"]
    if cfg["scorer"].get("rubric_file"):
        names.append(cfg["scorer"]["rubric_file"])
    names += local_files(cfg["scorer"].get("command"), ws)
    return {name: (ws / name).read_text(encoding="utf-8") for name in dict.fromkeys(names) if (ws / name).is_file()}


def local_files(command: list[str] | None, ws: Path) -> list[str]:
    """命令里以相对路径写出、确实位于工作区内的文件（自写的 runner / scorer 脚本）。"""
    return [part for part in (command or []) if "{skill}" not in part and not Path(part).is_absolute() and (ws / part).is_file()]


def condition_snapshot(cfg: dict, ws: Path) -> dict:
    runner_files = {name: (ws / name).read_text(encoding="utf-8") for name in local_files(cfg["runner"]["command"], ws)}
    return {"runner": cfg["runner"], "runner_files": runner_files, "scorer": cfg["scorer"], "repeats": cfg["repeats"],
            "standard": standard_snapshot(cfg, ws)}


def criteria_confirmation(ledger: list[dict], cfg: dict, ws: Path) -> dict | None:
    """针对当前这份标准原文的确认记录；标准改过之后旧确认不再适用。"""
    current = standard_snapshot(cfg, ws)
    for event in reversed(ledger):
        if event.get("event") == "criteria" and event.get("standard") == current:
            return event
    return None


def print_criteria_state(ws: Path, cfg: dict, ledger: list[dict]) -> str | None:
    confirmation = criteria_confirmation(ledger, cfg, ws)
    if confirmation:
        print(f"评估标准：已由 {confirmation['confirmed_by']} 确认（{confirmation['ts']}）")
        return confirmation["confirmed_by"]
    if not (ws / "criteria.json").is_file():
        print("评估标准：没有 criteria.json，标准的来源和覆盖范围无据可查")
    else:
        print("评估标准：当前版本未经用户确认。结论只能算筛选；交付时写明标准由谁定")
    return None


def guard_frozen_prompt(ws: Path, version: str) -> None:
    current = prompt_path(ws, version).read_text(encoding="utf-8")
    for run_dir in run_dirs(ws):
        if load_summary(run_dir)["version"] == version and (run_dir / "prompt.md").read_text(encoding="utf-8") != current:
            raise UserError(f"{version} 已被 {run_dir.name} 评测过，内容不能原地修改；用 propose 另开新版本")


def execute(ws: Path, cfg: dict, version: str, split: str, only: list[str] | None = None) -> Path:
    guard_frozen_prompt(ws, version)
    all_cases = load_cases(ws / "cases.jsonl")
    cases = [c for c in all_cases if c["split"] == split]
    if only:
        missing = set(only) - {c["id"] for c in cases}
        if missing:
            raise UserError(f"{split} 集里没有这些用例：{', '.join(sorted(missing))}")
        cases = [c for c in cases if c["id"] in only]
    if not cases:
        raise UserError(f"{split} 集没有用例")
    for case in cases:
        if not case.get("checks") and not cfg["scorer"].get("command"):
            raise UserError(f"用例 {case['id']} 没有 checks，evolve.json 也没有 scorer.command，无法打分")
    src = prompt_path(ws, version)
    prompt = src.read_text(encoding="utf-8")
    number = max([int(p.name[1:4]) for p in (ws / "runs").glob("r[0-9][0-9][0-9]-*")] + [0]) + 1
    run_dir = ws / "runs" / f"r{number:03d}-{version}-{split}"
    (run_dir / "traces").mkdir(parents=True)
    shutil.copyfile(src, run_dir / "prompt.md")
    with (run_dir / "cases.jsonl").open("w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(c, ensure_ascii=False, sort_keys=True) + "\n" for c in cases)
    (run_dir / "conditions.json").write_text(json.dumps(condition_snapshot(cfg, ws), ensure_ascii=False, indent=2), encoding="utf-8")
    jobs = [(case, rep) for case in cases for rep in range(1, cfg["repeats"] + 1)]
    with ThreadPoolExecutor(max_workers=max(1, int(cfg["concurrency"]))) as pool:
        results = list(pool.map(lambda job: run_one(cfg, ws, run_dir, version, prompt, job[0], job[1]), jobs))
    with (run_dir / "results.jsonl").open("w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in results)
    summary = summarize(run_dir.name, version, split, bool(only), results)
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    append_ledger(ws, {"event": "eval", **{k: summary[k] for k in
                  ("run", "version", "split", "partial", "cases", "samples", "mean_score", "pass_rate", "invalid")}})
    return run_dir


def per_case(results: list[dict]) -> dict[str, dict]:
    grouped: dict[str, list[dict]] = {}
    for r in results:
        grouped.setdefault(r["case_id"], []).append(r)
    return {cid: {"score": sum(r["score"] for r in rs) / len(rs),
                  "pass_rate": sum(bool(r["pass"]) for r in rs) / len(rs),
                  "invalid": sum(r["status"] in INVALID_STATUSES for r in rs)}
            for cid, rs in grouped.items()}


def summarize(run: str, version: str, split: str, partial: bool, results: list[dict]) -> dict:
    cases = per_case(results)
    statuses: dict[str, int] = {}
    for r in results:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    return {
        "run": run, "version": version, "split": split, "partial": partial,
        "cases": len(cases), "samples": len(results),
        "mean_score": round(sum(c["score"] for c in cases.values()) / len(cases), 4),
        "pass_rate": round(sum(c["pass_rate"] for c in cases.values()) / len(cases), 4),
        "all_pass_cases": sum(c["pass_rate"] == 1 for c in cases.values()),
        "invalid": sum(statuses.get(s, 0) for s in INVALID_STATUSES),
        "statuses": statuses,
        "median_latency_ms": sorted(r.get("latency_ms", 0) for r in results)[len(results) // 2],
    }


def print_summary(summary: dict) -> None:
    print(f"run {summary['run']}  版本 {summary['version']}  {summary['split']} 集"
          f"{'（部分用例，不能用于门控）' if summary['partial'] else ''}")
    print(f"  用例 {summary['cases']}  样本 {summary['samples']}  平均分 {summary['mean_score']:.3f}  "
          f"通过率 {summary['pass_rate']:.3f}  全通过用例 {summary['all_pass_cases']}/{summary['cases']}")
    print(f"  平台无效样本 {summary['invalid']}  状态分布 {summary['statuses']}  中位延迟 {summary['median_latency_ms']}ms")


def print_headroom(summary: dict, gate: dict) -> None:
    """基线离满分的距离小于门槛时，没有候选能通过门控，继续改写只是空转。"""
    headroom = 1 - summary["mean_score"]
    if summary["split"] == "dev" and not summary["partial"] and not summary["invalid"] and headroom < gate["min_delta"]:
        print(f"  注意：平均分距满分只剩 {headroom:.3f}，小于门槛 min_delta={gate['min_delta']}，任何候选都无法通过门控。"
              "这份提示词在当前用例和打分下已近上限：补更难的真实用例、换更有区分度的信号，或者到此为止。")


# ---------- 配对比较与门控 ----------

def sign_test(wins: int, losses: int) -> float:
    n = wins + losses
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(wins, losses) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def compare(base_dir: Path, cand_dir: Path) -> dict:
    base, cand = per_case(load_results(base_dir)), per_case(load_results(cand_dir))
    if set(base) != set(cand):
        raise UserError(f"{base_dir.name} 与 {cand_dir.name} 的用例集合不同，不能配对比较")
    rows = [{"case_id": cid, "base": base[cid]["score"], "cand": cand[cid]["score"],
             "delta": cand[cid]["score"] - base[cid]["score"],
             "base_pass": base[cid]["pass_rate"], "cand_pass": cand[cid]["pass_rate"]} for cid in sorted(base)]
    wins = sum(r["delta"] > 1e-9 for r in rows)
    losses = sum(r["delta"] < -1e-9 for r in rows)
    return {
        "base_run": base_dir.name, "cand_run": cand_dir.name, "cases": len(rows),
        "base_mean": round(sum(r["base"] for r in rows) / len(rows), 4),
        "cand_mean": round(sum(r["cand"] for r in rows) / len(rows), 4),
        "delta": round(sum(r["delta"] for r in rows) / len(rows), 4),
        "wins": wins, "losses": losses, "ties": len(rows) - wins - losses,
        "sign_test_p": round(sign_test(wins, losses), 4),
        "improved": [r["case_id"] for r in rows if r["cand_pass"] > r["base_pass"]],
        "regressed": [r["case_id"] for r in rows if r["cand_pass"] < r["base_pass"]],
        "base_invalid": sum(c["invalid"] for c in base.values()),
        "cand_invalid": sum(c["invalid"] for c in cand.values()),
    }


def decide(cmp: dict, gate: dict) -> tuple[str, list[str]]:
    if cmp["base_invalid"] or cmp["cand_invalid"]:
        return "inconclusive", [f"存在平台无效样本（基线 {cmp['base_invalid']}，候选 {cmp['cand_invalid']}），"
                                "先排除 runner/scorer 故障再重跑，本轮不计入进化轮次"]
    reasons = []
    if cmp["delta"] < gate["min_delta"]:
        reasons.append(f"平均分增益 {cmp['delta']:+.3f} 低于门槛 {gate['min_delta']}")
    if len(cmp["regressed"]) > gate["max_regressions"]:
        reasons.append(f"回退用例 {len(cmp['regressed'])} 个，超过允许的 {gate['max_regressions']} 个：{', '.join(cmp['regressed'])}")
    return ("reject", reasons) if reasons else ("accept", [f"平均分增益 {cmp['delta']:+.3f}，回退 {len(cmp['regressed'])} 个"])


def print_compare(cmp: dict, gate: dict) -> None:
    print(f"配对比较  基线 {cmp['base_run']} → 候选 {cmp['cand_run']}  用例 {cmp['cases']}")
    print(f"  平均分 {cmp['base_mean']:.3f} → {cmp['cand_mean']:.3f}（{cmp['delta']:+.3f}）  "
          f"胜/负/平 {cmp['wins']}/{cmp['losses']}/{cmp['ties']}  符号检验 p={cmp['sign_test_p']}")
    print(f"  新通过 {cmp['improved'] or '无'}")
    print(f"  回退   {cmp['regressed'] or '无'}")
    if cmp["cases"] < gate["min_cases"]:
        print(f"  注意：用例数 {cmp['cases']} 少于 {gate['min_cases']}，结论只能作为筛选，不能当作稳定结论")


def reusable_run(ws: Path, cfg: dict, version: str, split: str) -> Path | None:
    cases = [c for c in load_cases(ws / "cases.jsonl") if c["split"] == split]
    expected_cases = "".join(json.dumps(c, ensure_ascii=False, sort_keys=True) + "\n" for c in cases)
    for run_dir in reversed(run_dirs(ws)):
        summary = load_summary(run_dir)
        if (summary["version"] == version and summary["split"] == split and not summary["partial"]
                and summary["invalid"] == 0
                and (run_dir / "cases.jsonl").read_text(encoding="utf-8") == expected_cases
                and json.loads((run_dir / "conditions.json").read_text(encoding="utf-8")) == condition_snapshot(cfg, ws)):
            return run_dir
    return None


# ---------- 子命令 ----------

def cmd_init(args) -> None:
    ws = Path(args.out)
    if (ws / "evolve.json").exists():
        raise UserError(f"{ws} 已经是一个工作区")
    (ws / "prompts").mkdir(parents=True, exist_ok=True)
    (ws / "runs").mkdir(exist_ok=True)
    if args.prompt:
        shutil.copyfile(args.prompt, ws / "prompts" / "v000.md")
    else:
        (ws / "prompts" / "v000.md").write_text("把这里换成要进化的基线提示词。\n", encoding="utf-8")
    if args.cases:
        load_cases(Path(args.cases))
        shutil.copyfile(args.cases, ws / "cases.jsonl")
    else:
        (ws / "cases.jsonl").write_text(
            "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in EXAMPLE_CASES), encoding="utf-8")
    (ws / "evolve.json").write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    save_criteria(ws, {"goal": "", "scoring": "", "items": []}, DEFAULT_CONFIG)
    append_ledger(ws, {"event": "init", "source_prompt": args.prompt, "source_cases": args.cases})
    print(f"工作区已创建：{ws}")
    print("下一步：用 criteria 命令起草评估标准、收入用户注入的标准并请用户确认（confirm-criteria），补全 cases.jsonl（dev 与 final 两个切分），"
          "确认 evolve.json 的 runner 与 scorer，再执行 eval --version v000")


def cmd_eval(args) -> None:
    ws = Path(args.ws)
    cfg = load_config(ws)
    if args.repeats:
        cfg["repeats"] = args.repeats
    if args.split == "final":
        raise UserError("final 集只能通过 final 子命令在方案冻结后评测一次")
    only = [c for c in args.cases.split(",") if c] if args.cases else None
    summary = load_summary(execute(ws, cfg, args.version, "dev", only))
    print_summary(summary)
    print_headroom(summary, cfg["gate"])


def scorer_calibration(ledger: list[dict], cfg: dict, ws: Path) -> dict | None:
    """最近一次与当前 scorer 配置和评估标准原文都一致的校准记录。"""
    standard = standard_snapshot(cfg, ws)
    for event in reversed(ledger):
        if event.get("event") == "calibrate" and event.get("scorer") == cfg["scorer"] and event.get("standard") == standard:
            return event
    return None


def cmd_calibrate(args) -> None:
    ws = Path(args.ws)
    cfg = load_config(ws)
    cases = {c["id"]: c for c in load_cases(ws / "cases.jsonl")}
    path = Path(args.file) if args.file else ws / "calibration.jsonl"
    if not path.exists():
        raise UserError(f"找不到校准文件 {path}；每行一条 {{\"case_id\", \"output\", \"human_pass\"}}")
    samples = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    for i, sample in enumerate(samples, 1):
        case = cases.get(sample.get("case_id"))
        if case is None:
            raise UserError(f"校准第 {i} 行：没有用例 {sample.get('case_id')!r}")
        if case["split"] != "dev":
            raise UserError(f"校准第 {i} 行：final 集用例不参与校准")
        if not isinstance(sample.get("human_pass"), bool) or not isinstance(sample.get("output"), str):
            raise UserError(f"校准第 {i} 行：需要字符串 output 和布尔 human_pass")
        if not isinstance(sample.get("labeler"), str) or not sample["labeler"].strip():
            raise UserError(f"校准第 {i} 行：需要 labeler，写明这条好坏是谁判的（人名、角色，或 assistant）")
    if not samples:
        raise UserError("校准文件为空")
    with ThreadPoolExecutor(max_workers=max(1, int(cfg["concurrency"]))) as pool:
        scored = list(pool.map(lambda job: score_output(cfg, ws, cases[job[1]["case_id"]], job[1]["output"].strip(), CALIBRATION, job[0]),
                               enumerate(samples, 1)))
    errors = sum(r["status"] != "ok" for r in scored)
    agree = sum(r["status"] == "ok" and r["pass"] == s["human_pass"] for r, s in zip(scored, samples))
    false_pass = [(s, r) for s, r in zip(samples, scored) if r["status"] == "ok" and r["pass"] and not s["human_pass"]]
    false_fail = [(s, r) for s, r in zip(samples, scored) if r["status"] == "ok" and not r["pass"] and s["human_pass"]]
    agreement = agree / len(samples)
    human_pass = sum(s["human_pass"] for s in samples)
    balanced = len(samples) >= 6 and 0 < human_pass < len(samples)
    trusted = errors == 0 and balanced and agreement >= cfg["scorer"]["min_agreement"]
    print(f"校准样本 {len(samples)}（人工判好 {human_pass} / 判坏 {len(samples) - human_pass}）  "
          f"与人工一致 {agree}/{len(samples)}={agreement:.2f}  scorer 故障 {errors}")
    for i, (sample, result) in enumerate(zip(samples, scored), 1):
        print(f"  #{i} {sample['case_id']}  人工 {'好' if sample['human_pass'] else '坏'}  "
              f"scorer {'好' if result['pass'] else '坏'}  分数 {result['score']:.2f}  {result['status']}")
    for title, rows in (("scorer 放过了人工判坏的输出", false_pass), ("scorer 误杀了人工判好的输出", false_fail)):
        for sample, result in rows:
            print(f"  {title}：{sample['case_id']}  分数 {result['score']:.2f}  "
                  f"{clip('；'.join(result['reasons']) or '无原因', 600)}  输出：{clip(sample['output'], 120)}")
    if not balanced:
        print("  样本不足以下结论：至少 6 条，且人工判好与判坏都要有")
    print(f"结论：{'可信，可以用它做门控' if trusted else '不可信，先改评分标准或 checks 再校准；此时进化只会空转'}"
          f"（门槛 {cfg['scorer']['min_agreement']}）")
    labelers = sorted({s["labeler"].strip() for s in samples})
    print(f"标签由 {'、'.join(labelers)} 判定" + ("；全部是 Agent 自己打的，一致只说明 scorer 与 Agent 的判断一致" if labelers == ["assistant"] else ""))
    append_ledger(ws, {"event": "calibrate", "scorer": cfg["scorer"], "standard": standard_snapshot(cfg, ws),
                       "labelers": labelers, "samples": len(samples), "agreement": round(agreement, 4),
                       "false_pass": len(false_pass), "false_fail": len(false_fail), "errors": errors, "trusted": trusted})


def clip(text, limit: int) -> str:
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + f"…（共 {len(text)} 字，已截断）"


def cmd_failures(args) -> None:
    ws = Path(args.ws)
    if args.run:
        run_dir = resolve_run(ws, args.run)
    else:
        dev_runs = [d for d in run_dirs(ws) if load_summary(d)["split"] == "dev"]
        if not dev_runs:
            raise UserError("还没有 dev run")
        run_dir = dev_runs[-1]
    summary = load_summary(run_dir)
    if summary["split"] != "dev":
        raise UserError("final 集的逐例结果不用于归因和改写，避免封存集回流到提示词")
    cases = {c["id"]: c for c in load_cases(run_dir / "cases.jsonl")}
    grouped: dict[str, list[dict]] = {}
    for r in load_results(run_dir):
        grouped.setdefault(r["case_id"], []).append(r)
    failing = sorted((cid for cid, rs in grouped.items() if not all(r["pass"] for r in rs)),
                     key=lambda cid: sum(r["score"] for r in grouped[cid]) / len(grouped[cid]))
    print_summary(summary)
    print(f"未全通过用例 {len(failing)} 个；全通过 {len(grouped) - len(failing)} 个"
          f"（改写时要保住）：{sorted(set(grouped) - set(failing)) or '无'}")
    for cid in failing[: args.limit]:
        case, rs = cases[cid], grouped[cid]
        worst = min(rs, key=lambda r: r["score"])
        print(f"\n=== {cid}  通过 {sum(bool(r['pass']) for r in rs)}/{len(rs)}  状态 {worst['status']}  分数 {worst['score']:.2f}")
        print(f"[输入] {clip(case['input'], args.max_chars)}")
        for key in ("expected", "rubric", "notes"):
            if case.get(key):
                print(f"[{key}] {clip(case[key], args.max_chars)}")
        print(f"[输出] {clip(worst.get('output', ''), args.max_chars)}")
        print(f"[失分原因] {'；'.join(worst.get('reasons') or ['（scorer 未给出原因）'])}")
        if worst.get("trace"):
            print(f"[trace 末段] {worst['trace'][-args.max_chars:]}")
    if len(failing) > args.limit:
        print(f"\n其余 {len(failing) - args.limit} 个未展示：{failing[args.limit:]}（用 --limit 调整）")


def as_text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def export_generation(ws: Path, cfg: dict, cases: list[dict], versions_: list[str], split: str) -> None:
    pending = []
    for version in versions_:
        guard_frozen_prompt(ws, version)
        prompt = prompt_path(ws, version).read_text(encoding="utf-8")
        root = gen_dir(ws, version)
        (root / "inputs").mkdir(parents=True, exist_ok=True)
        (root / "outputs").mkdir(exist_ok=True)
        if (root / "prompt.md").exists() and (root / "prompt.md").read_text(encoding="utf-8") != prompt:
            raise UserError(f"{version} 已导出过生成任务，内容不能原地修改；用 propose 另开新版本")
        (root / "prompt.md").write_text(prompt, encoding="utf-8")
        for case in cases:
            (root / "inputs" / f"{case['id']}.txt").write_text(as_text(case["input"]), encoding="utf-8")
            for repeat in range(1, cfg["repeats"] + 1):
                out = output_path(ws, version, case["id"], repeat)
                if not out.exists():
                    pending.append((root / "prompt.md", root / "inputs" / f"{case['id']}.txt", out))
    print(f"待生成 {len(pending)} 份输出。每份交给一个全新上下文的子代理，只给它下面三个路径：")
    print("  把「提示词」当作系统指令处理「输入」，把最终输出原样写到「输出」；不读工作区里的其他文件，不解释，不加围栏。")
    for prompt_file, input_file, out in pending:
        print(f"- 提示词 {prompt_file}\n  输入   {input_file}\n  输出   {out}")


def export_judging(ws: Path, cfg: dict, cases: list[dict], versions_: list[str], calibration: bool) -> None:
    rubric_file = cfg["scorer"].get("rubric_file")
    rubric = (ws / rubric_file).read_text(encoding="utf-8").strip() if rubric_file else ""
    items, missing = [], 0
    if calibration:
        by_id = {c["id"]: c for c in load_cases(ws / "cases.jsonl")}
        path = ws / "calibration.jsonl"
        if not path.exists():
            raise UserError(f"找不到校准文件 {path}")
        samples = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        items = [(CALIBRATION, by_id[s["case_id"]], i, s["output"]) for i, s in enumerate(samples, 1)]
    for version in versions_:
        for case in cases:
            for repeat in range(1, cfg["repeats"] + 1):
                out = output_path(ws, version, case["id"], repeat)
                if out.exists():
                    items.append((version, case, repeat, out.read_text(encoding="utf-8")))
                else:
                    missing += 1
    items = [item for item in items if find_verdict(ws, item[0], item[1]["id"], item[2]) is None]
    for _, case, _, _ in items:
        if not rubric and not case.get("rubric"):
            raise UserError(f"用例 {case['id']} 没有 rubric，evolve.json 也没有 scorer.rubric_file")
    if missing:
        print(f"注意：{missing} 份输出还没有生成，未纳入本批评审")
    if not items:
        print("没有待评审的输出")
        return
    random.shuffle(items)  # 打乱后评审者无法从顺序或路径判断版本
    batch = ws / "agent" / "judge" / f"b{len(judge_batches(ws)) + 1:03d}"
    batch.mkdir(parents=True)
    mapping = {}
    for index, (version, case, repeat, output) in enumerate(items, 1):
        verdict = batch / f"verdict-{index}.json"
        sections = [part for part in (rubric, str(case.get("rubric") or "")) if part]
        sections.append("## 任务输入\n" + as_text(case["input"]))
        if case.get("expected"):
            sections.append("## 参考答案\n" + as_text(case["expected"]))
        sections.append("## 待评输出\n" + (output.strip() or "（空输出）"))
        sections.append(f"---\n按评分标准给出结论，写成 JSON 文件：{verdict}\n"
                        '评分标准没有规定格式时，用 {"score": 0 到 1 的小数, "reason": "指出具体原文和依据"}。')
        (batch / f"task-{index}.md").write_text("\n\n".join(sections) + "\n", encoding="utf-8")
        mapping[str(index)] = {"version": version, "case_id": case["id"], "repeat": repeat}
    (batch / "map.json").write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"待评审 {len(items)} 份，批次 {batch}。每份交给一个全新上下文的子代理，只给它任务文件路径：")
    print("  读任务文件，按其中的评分标准评审，把结论写到文件末尾指定的 JSON 路径；不读工作区里的其他文件。")
    for index in range(1, len(items) + 1):
        print(f"- {batch / f'task-{index}.md'}")


def cmd_export(args) -> None:
    ws = Path(args.ws)
    cfg = load_config(ws)
    cases = [c for c in load_cases(ws / "cases.jsonl") if c["split"] == args.split]
    versions_ = args.version or []
    if args.judge:
        if not versions_ and not args.calibration:
            raise UserError("export --judge 需要 --version 或 --calibration")
        export_judging(ws, cfg, cases, versions_, args.calibration)
    else:
        if not versions_:
            raise UserError("export 需要 --version")
        export_generation(ws, cfg, cases, versions_, args.split)


def cmd_propose(args) -> None:
    ws = Path(args.ws)
    ledger = read_ledger(ws)
    parent = args.parent or best_version(ledger)
    src = prompt_path(ws, parent)
    existing = versions(ws)
    new = f"v{int(existing[-1][1:]) + 1:03d}"
    shutil.copyfile(src, ws / "prompts" / f"{new}.md")
    append_ledger(ws, {"event": "propose", "version": new, "parent": parent, "hypothesis": args.hypothesis})
    print(f"已从 {parent} 复制出 {new}：{ws / 'prompts' / (new + '.md')}")
    print(f"按假设改这个文件，再执行 gate --cand {new}")
    advice = stop_state(ledger, load_config(ws))[2]
    if advice or stop_reached_ceiling(ws, load_config(ws), ledger):
        print(f"注意：已经到了停止条件（{advice or '当前最优版本距满分不足门槛'}），这个候选大概率无法通过门控")


def cmd_gate(args) -> None:
    ws = Path(args.ws)
    cfg = load_config(ws)
    ledger = read_ledger(ws)
    base = best_version(ledger)
    cand = args.cand
    if cand == base:
        raise UserError(f"{cand} 已是当前最优版本")
    if any(e.get("event") == "gate" and e.get("cand") == cand and e.get("verdict") in ("accept", "reject") for e in ledger):
        raise UserError(f"{cand} 已有门控结论；想再试就 propose 新版本，不重复抽样同一候选")
    if prompt_path(ws, cand).read_text(encoding="utf-8") == prompt_path(ws, base).read_text(encoding="utf-8"):
        raise UserError(f"{cand} 与 {base} 内容相同，还没有改动")
    calibration = scorer_calibration(ledger, cfg, ws) if cfg["scorer"].get("command") else None
    confirmed_by = print_criteria_state(ws, cfg, ledger)
    if cfg["scorer"].get("command") and not (calibration and calibration["trusted"]):
        print("注意：当前 scorer 命令没有通过 calibrate 校准，本轮结论的可信度未知")
    base_dir = None if args.rerun_base else reusable_run(ws, cfg, base, "dev")
    if base_dir is None:
        print(f"基线 {base} 没有同条件的 dev run，先重跑基线")
        base_dir = execute(ws, cfg, base, "dev")
    cand_dir = execute(ws, cfg, cand, "dev")
    print_summary(load_summary(base_dir))
    print_headroom(load_summary(base_dir), cfg["gate"])
    print_summary(load_summary(cand_dir))
    cmp = compare(base_dir, cand_dir)
    print_compare(cmp, cfg["gate"])
    verdict, reasons = decide(cmp, cfg["gate"])
    hypothesis = next((e.get("hypothesis") for e in reversed(ledger)
                       if e.get("event") == "propose" and e.get("version") == cand), None)
    append_ledger(ws, {"event": "gate", "base": base, "cand": cand, "verdict": verdict, "reasons": reasons,
                       "hypothesis": hypothesis, "gate": cfg["gate"], "criteria_confirmed_by": confirmed_by,
                       "calibration_labelers": calibration.get("labelers") if calibration else None,
                       "scorer_calibrated": bool(calibration and calibration["trusted"]) if cfg["scorer"].get("command") else None,
                       **cmp})
    label = {"accept": "保留", "reject": "舍弃", "inconclusive": "无结论"}[verdict]
    print(f"\n门控结论：{label}（{verdict}）— {'；'.join(reasons)}")
    print(f"当前最优版本：{best_version(read_ledger(ws))}")
    print_stop_advice(ws, cfg)


def stop_state(ledger: list[dict], cfg: dict) -> tuple[int, int, str | None]:
    decided = [e for e in ledger if e.get("event") == "gate" and e.get("verdict") in ("accept", "reject")]
    stale = 0
    for event in reversed(decided):
        if event["verdict"] != "reject":
            break
        stale += 1
    advice = None
    if any(e.get("event") == "final" for e in ledger):
        advice = "final 集已评测，本工作区的进化到此结束；继续调优需要新的封存集"
    elif stale >= cfg["stop"]["max_stale_rounds"]:
        advice = f"连续 {stale} 轮无增益，达到停止条件；保留阴性结论，回头检查用例、scorer 或失败分类，而不是继续改写"
    elif len(decided) >= cfg["stop"]["max_rounds"]:
        advice = f"已完成 {len(decided)} 轮，达到轮次上限"
    return len(decided), stale, advice


def print_stop_advice(ws: Path, cfg: dict) -> None:
    ledger = read_ledger(ws)
    rounds, stale, advice = stop_state(ledger, cfg)
    if advice is None:
        best = best_version(ledger)
        runs = [load_summary(d) for d in run_dirs(ws)]
        runs = [r for r in runs if r["version"] == best and r["split"] == "dev" and not r["partial"] and not r["invalid"]]
        if runs and 1 - runs[-1]["mean_score"] < cfg["gate"]["min_delta"]:
            advice = (f"当前最优 {best} 的 dev 平均分 {runs[-1]['mean_score']:.3f}，距满分不足门槛 {cfg['gate']['min_delta']}，"
                      "没有候选还能通过门控；冻结方案，进入 final")
    print(f"已决轮次 {rounds}/{cfg['stop']['max_rounds']}，连续无增益 {stale}/{cfg['stop']['max_stale_rounds']}")
    if advice:
        print(f"停止：{advice}")


def cmd_criteria(args) -> None:
    ws = Path(args.ws)
    cfg = load_config(ws)
    criteria = load_criteria(ws)
    by_id = {item["id"]: item for item in criteria["items"]}
    if args.action == "add":
        for name in ("requirement", "dimension", "method"):
            if not getattr(args, name):
                raise UserError(f"criteria add 需要 --{name}")
        if args.method == "暂不评" and not args.where:
            raise UserError("暂不评的要求用 --where 写明原因")
        if args.replaces and args.replaces not in by_id:
            raise UserError(f"没有要求 {args.replaces}")
        new_id = f"R{max([int(i[1:]) for i in by_id] + [0]) + 1}"
        criteria["items"].append({
            "id": new_id, "requirement": args.requirement, "dimension": args.dimension, "method": args.method,
            "where": args.where or "", "source": args.source or "", "origin": args.origin,
            # 用户自己注入的就是用户的判断；Agent 起草的要等用户看过
            "decision": "已接受" if args.origin == "user" else "待确认", "note": args.note or "",
        })
        if args.replaces:
            by_id[args.replaces].update(decision="已否决", note=f"被 {new_id} 取代")
        print(f"已登记 {new_id}（{'用户注入' if args.origin == 'user' else 'Agent 起草，待用户确认'}）")
    elif args.action == "decide":
        ids = [i["id"] for i in criteria["items"] if i["decision"] == "待确认"] if args.all_pending else \
            [i for i in (args.id or "").split(",") if i]
        if not ids or not args.decision:
            raise UserError("criteria decide 需要 --id R1,R2（或 --all-pending）和 --decision")
        for item_id in ids:
            if item_id not in by_id:
                raise UserError(f"没有要求 {item_id}")
            by_id[item_id]["decision"] = args.decision
            if args.note:
                by_id[item_id]["note"] = args.note
        print(f"已记录用户对 {', '.join(ids)} 的决定：{args.decision}")
    elif args.action == "set":
        if args.goal is None and args.scoring is None:
            raise UserError("criteria set 需要 --goal 或 --scoring")
        if args.goal is not None:
            criteria["goal"] = args.goal
        if args.scoring is not None:
            criteria["scoring"] = args.scoring
    if args.action != "show":
        save_criteria(ws, criteria, cfg)
    if args.action == "show":
        print(render_criteria(criteria, cfg))
    elif args.action == "set":
        print(f"已更新。给用户核对的视图：{ws / 'criteria.md'}")


def cmd_confirm_criteria(args) -> None:
    ws = Path(args.ws)
    cfg = load_config(ws)
    criteria = load_criteria(ws)
    problems = criteria_problems(criteria, cfg)
    if problems:
        raise UserError("评估标准还不能确认：\n" + "\n".join(f"  - {problem}" for problem in problems))
    save_criteria(ws, criteria, cfg)
    standard = standard_snapshot(cfg, ws)
    items = live_items(criteria)
    append_ledger(ws, {"event": "criteria", "confirmed_by": args.by, "note": args.note, "standard": standard,
                       "user_items": sum(i["origin"] == "user" for i in items),
                       "agent_items": sum(i["origin"] == "agent" for i in items)})
    print(f"已记录：{args.by} 确认了当前评估标准（{'、'.join(standard)}）。之后改动其中任何一份都需要重新确认，旧基线也会重跑")


def next_step(ws: Path, cfg: dict, ledger: list[dict], cases: list[dict]) -> str:
    if any(e.get("event") == "final" for e in ledger):
        return "已完成。向用户交付：最终提示词与 diff、dev / final 成绩、每轮假设与结论、标准由谁定"
    if (ws / "criteria.json").is_file():
        problems = criteria_problems(load_criteria(ws), cfg)
        if problems:
            return f"补全评估标准（criteria show 查看还差什么）：{problems[0]}"
        if criteria_confirmation(ledger, cfg, ws) is None:
            return "把 criteria show 的内容给用户核对，用户确认后执行 confirm-criteria；用户明确让你自行决定时可以直接往下"
    best = best_version(ledger)
    summaries = [load_summary(d) for d in run_dirs(ws)]
    if not any(r["version"] == best and r["split"] == "dev" and not r["partial"] and not r["invalid"] for r in summaries):
        return f"跑基线：eval --version {best}（Agent 模式先 export，生成与评审完成后再 eval）"
    if stop_state(ledger, cfg)[2] or stop_reached_ceiling(ws, cfg, ledger):
        has_final = any(c["split"] == "final" for c in cases)
        return "停止改写。" + ("执行 final（只能一次）" if has_final and best != "v000" else "没有被保留的候选或没有封存用例，直接向用户交付结论")
    return "下一轮：failures 读失败并归因 → propose 登记一个假设并改写 → gate"


def stop_reached_ceiling(ws: Path, cfg: dict, ledger: list[dict]) -> bool:
    best = best_version(ledger)
    runs = [load_summary(d) for d in run_dirs(ws)]
    runs = [r for r in runs if r["version"] == best and r["split"] == "dev" and not r["partial"] and not r["invalid"]]
    return bool(runs) and 1 - runs[-1]["mean_score"] < cfg["gate"]["min_delta"]


def cmd_status(args) -> None:
    ws = Path(args.ws)
    cfg = load_config(ws)
    ledger = read_ledger(ws)
    cases = load_cases(ws / "cases.jsonl")
    print(f"工作区 {ws}  用例 dev {sum(c['split'] == 'dev' for c in cases)} / final {sum(c['split'] == 'final' for c in cases)}"
          f"  版本 {len(versions(ws))} 个  当前最优 {best_version(ledger)}")
    print_criteria_state(ws, cfg, ledger)
    for event in ledger:
        if event.get("event") == "gate":
            print(f"  {event['ts']}  {event['base']} → {event['cand']}  {event['verdict']:<12} "
                  f"{event['base_mean']:.3f} → {event['cand_mean']:.3f}（{event['delta']:+.3f}）"
                  f"  回退 {len(event['regressed'])}  假设：{event.get('hypothesis') or '未记录'}")
        elif event.get("event") == "final":
            scores = "  ".join(f"{version} {result['mean_score']:.3f}（通过率 {result['pass_rate']:.3f}，{result['cases']} 例）"
                               for version, result in event["results"].items())
            print(f"  {event['ts']}  final 封存集  {scores}")
    print_stop_advice(ws, cfg)
    print(f"下一步：{next_step(ws, cfg, ledger, cases)}")


def cmd_final(args) -> None:
    ws = Path(args.ws)
    cfg = load_config(ws)
    ledger = read_ledger(ws)
    if any(e.get("event") == "final" for e in ledger):
        raise UserError("final 集已经评测过一次。封存集只评一次；要继续调优请准备新的封存用例并另开工作区")
    best = best_version(ledger)
    confirmed_by = print_criteria_state(ws, cfg, ledger)
    results, dirs = {}, {}
    for version in dict.fromkeys(["v000", best]):
        dirs[version] = execute(ws, cfg, version, "final")
        summary = load_summary(dirs[version])
        print_summary(summary)
        results[version] = {k: summary[k] for k in ("run", "cases", "samples", "mean_score", "pass_rate", "invalid")}
    if any(result["invalid"] for result in results.values()):
        # 平台故障不能消耗唯一的一次封存集评测
        print("final 无结论：存在平台无效样本（runner / scorer 故障，或 Agent 模式下输出、评审结论还没齐）。"
              "本次不记入账本；排除故障后重新执行 final")
        return
    event = {"event": "final", "best": best, "results": results, "criteria_confirmed_by": confirmed_by}
    if best != "v000":
        cmp = compare(dirs["v000"], dirs[best])
        print(f"final 配对：平均分 {cmp['base_mean']:.3f} → {cmp['cand_mean']:.3f}（{cmp['delta']:+.3f}）  "
              f"胜/负/平 {cmp['wins']}/{cmp['losses']}/{cmp['ties']}  符号检验 p={cmp['sign_test_p']}  "
              f"新通过 {len(cmp['improved'])}  回退 {len(cmp['regressed'])}")
        event["paired"] = {k: cmp[k] for k in ("delta", "wins", "losses", "ties", "sign_test_p")}
        event["paired"].update(improved=len(cmp["improved"]), regressed=len(cmp["regressed"]))
    else:
        print("没有被保留的候选，final 只记录基线成绩")
    append_ledger(ws, event)
    print(f"方案已冻结。最终提示词：{prompt_path(ws, best)}；逐例结果留在 runs/ 供审计，不再用于改写")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="创建工作区")
    p.add_argument("--out", required=True)
    p.add_argument("--prompt", help="基线提示词文件，复制为 prompts/v000.md")
    p.add_argument("--cases", help="已有的 cases.jsonl")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("eval", help="在 dev 集上评测一个版本")
    p.add_argument("--ws", required=True)
    p.add_argument("--version", default="v000")
    p.add_argument("--split", default="dev")
    p.add_argument("--repeats", type=int)
    p.add_argument("--cases", help="逗号分隔的用例 id，只用于快速试跑")
    p.set_defaults(fn=cmd_eval)

    p = sub.add_parser("calibrate", help="用人工判定过的输出检验 scorer 是否可信")
    p.add_argument("--ws", required=True)
    p.add_argument("--file", help="默认 <ws>/calibration.jsonl")
    p.set_defaults(fn=cmd_calibrate)

    p = sub.add_parser("failures", help="列出 dev run 的失败用例、输出、失分原因与 trace")
    p.add_argument("--ws", required=True)
    p.add_argument("--run")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--max-chars", type=int, default=1500)
    p.set_defaults(fn=cmd_failures)

    p = sub.add_parser("export", help="Agent 模式：导出生成任务或评审任务，由子代理完成后再 eval / gate")
    p.add_argument("--ws", required=True)
    p.add_argument("--version", action="append", help="可重复")
    p.add_argument("--split", default="dev", choices=SPLITS)
    p.add_argument("--judge", action="store_true", help="导出评审任务（打乱顺序、不含版本信息）")
    p.add_argument("--calibration", action="store_true", help="与 --judge 合用：导出校准样本的评审任务")
    p.set_defaults(fn=cmd_export)

    p = sub.add_parser("propose", help="从当前最优版本复制出新候选并登记假设")
    p.add_argument("--ws", required=True)
    p.add_argument("--hypothesis", required=True, help="这次改动针对哪类失败、预期改变什么")
    p.add_argument("--parent")
    p.set_defaults(fn=cmd_propose)

    p = sub.add_parser("gate", help="候选与当前最优版本同条件配对复测，有增益才保留")
    p.add_argument("--ws", required=True)
    p.add_argument("--cand", required=True)
    p.add_argument("--rerun-base", action="store_true")
    p.set_defaults(fn=cmd_gate)

    p = sub.add_parser("criteria", help="评估标准：Agent 起草、用户注入、用户逐条决定、查看")
    p.add_argument("action", choices=("add", "decide", "set", "show"))
    p.add_argument("--ws", required=True)
    p.add_argument("--origin", choices=("agent", "user"), default="agent", help="user 表示这条标准是用户给的")
    p.add_argument("--requirement")
    p.add_argument("--dimension", choices=tuple(DIMENSIONS))
    p.add_argument("--method", choices=METHODS)
    p.add_argument("--where", help="落在哪个 check／规则／评分标准段落；暂不评时写原因")
    p.add_argument("--source", help="这条要求出自哪里")
    p.add_argument("--replaces", help="用这条取代已有的某条，例如用户改写了 Agent 起草的要求")
    p.add_argument("--id", help="decide 用，逗号分隔")
    p.add_argument("--all-pending", action="store_true", help="decide 用：对全部待确认的要求记同一个决定")
    p.add_argument("--decision", choices=("已接受", "已否决"))
    p.add_argument("--note")
    p.add_argument("--goal")
    p.add_argument("--scoring")
    p.set_defaults(fn=cmd_criteria)

    p = sub.add_parser("confirm-criteria", help="登记用户对当前评估标准的确认")
    p.add_argument("--ws", required=True)
    p.add_argument("--by", required=True, help="确认人（人名或角色）；不要替用户填")
    p.add_argument("--note")
    p.set_defaults(fn=cmd_confirm_criteria)

    p = sub.add_parser("status", help="查看账本、当前最优版本与停止条件")
    p.add_argument("--ws", required=True)
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("final", help="方案冻结后在封存集上评测一次")
    p.add_argument("--ws", required=True)
    p.set_defaults(fn=cmd_final)

    args = parser.parse_args(argv)
    for name in ("ws", "out"):  # runner 与 scorer 在工作区目录下执行，路径必须是绝对的
        if getattr(args, name, None):
            setattr(args, name, str(Path(getattr(args, name)).resolve()))
    try:
        args.fn(args)
    except UserError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
