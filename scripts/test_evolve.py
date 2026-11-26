"""evolve.py 的确定性自测：用本地假 runner 代替模型。运行：python3 -m unittest test_evolve.py"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evolve  # noqa: E402

# 假 runner：提示词里写了哪些"能力词"，就能答对哪些用例；输入含 CRASH 时模拟平台故障。
FAKE_RUNNER = """
import json, os, sys
payload = json.load(sys.stdin)
prompt, text = payload["prompt"], payload["case"]["input"]
if "CRASH" in text and "稳定" not in prompt:
    sys.exit("provider down")
open(os.environ["PE_TRACE_FILE"], "w").write("trace for " + payload["case"]["id"])
print("答案:" + text.upper() if text in prompt else "不知道")
"""


def case(cid, split="dev", text=None):
    text = text or cid
    return {"id": cid, "split": split, "input": text, "checks": [{"type": "contains", "value": text.upper()}]}


class EvolveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name) / "ws"
        self.run_cli("init", "--out", str(self.ws))
        (self.ws / "fake_runner.py").write_text(FAKE_RUNNER, encoding="utf-8")
        cfg = json.loads((self.ws / "evolve.json").read_text())
        cfg["runner"]["command"] = [sys.executable, "fake_runner.py"]
        cfg["gate"]["min_cases"] = 2
        cfg["stop"]["max_stale_rounds"] = 2
        (self.ws / "evolve.json").write_text(json.dumps(cfg))
        self.write_cases([case("a"), case("b"), case("c"), case("f1", "final"), case("f2", "final")])
        self.write_prompt("v000", "知识: a")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = evolve.main(list(argv))
        return code, out.getvalue() + err.getvalue()

    def write_cases(self, cases):
        (self.ws / "cases.jsonl").write_text("".join(json.dumps(c) + "\n" for c in cases), encoding="utf-8")

    def write_prompt(self, version, text):
        (self.ws / "prompts" / f"{version}.md").write_text(text, encoding="utf-8")

    def propose(self, text, hypothesis="h"):
        code, out = self.run_cli("propose", "--ws", str(self.ws), "--hypothesis", hypothesis)
        self.assertEqual(code, 0, out)
        version = evolve.versions(self.ws)[-1]
        self.write_prompt(version, text)
        return version

    def gate(self, version):
        return self.run_cli("gate", "--ws", str(self.ws), "--cand", version)

    def ledger(self, kind):
        return [e for e in evolve.read_ledger(self.ws) if e["event"] == kind]

    def test_accept_then_reject_regression_and_stop(self):
        code, out = self.run_cli("eval", "--ws", str(self.ws))
        self.assertEqual(code, 0, out)
        self.assertIn("平均分 0.333", out)

        code, out = self.run_cli("failures", "--ws", str(self.ws))
        self.assertIn("=== b", out)
        self.assertIn("trace for b", out)
        self.assertNotIn("=== a", out)

        v1 = self.propose("知识: a b")
        code, out = self.gate(v1)
        self.assertEqual(code, 0, out)
        self.assertIn("accept", out)
        self.assertNotIn("没有候选还能通过门控", out)
        self.assertEqual(evolve.best_version(evolve.read_ledger(self.ws)), v1)
        # 基线复用了第一次 eval，没有重跑
        self.assertEqual(len([d for d in evolve.run_dirs(self.ws) if "-v000-" in d.name]), 1)

        # 新通过 c 但丢了 a：平均分不变且有回退，舍弃
        v2 = self.propose("知识: b c")
        code, out = self.gate(v2)
        self.assertIn("reject", out)
        self.assertEqual(self.ledger("gate")[-1]["regressed"], ["a"])
        self.assertEqual(evolve.best_version(evolve.read_ledger(self.ws)), v1)

        # 同一候选不能重复抽样
        code, out = self.gate(v2)
        self.assertEqual(code, 2)

        v3 = self.propose("知识: b")
        code, out = self.gate(v3)
        self.assertIn("连续 2 轮无增益", out)

    def test_platform_failure_is_inconclusive(self):
        self.write_cases([case("a"), case("x", text="CRASH")])
        v1 = self.propose("知识: a CRASH")
        code, out = self.gate(v1)
        self.assertIn("inconclusive", out)
        self.assertEqual(evolve.best_version(evolve.read_ledger(self.ws)), "v000")
        self.assertEqual(evolve.stop_state(evolve.read_ledger(self.ws), evolve.load_config(self.ws))[0], 0)

    def test_baseline_reruns_when_cases_change(self):
        self.run_cli("eval", "--ws", str(self.ws))
        self.write_cases([case("a"), case("b"), case("d")])
        code, out = self.gate(self.propose("知识: a b d"))
        self.assertIn("先重跑基线", out)
        self.assertIn("accept", out)
        self.assertIn("没有候选还能通过门控", out)

    def test_relative_workspace_path(self):
        import os
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.ws.parent)
        code, out = self.run_cli("eval", "--ws", "ws")
        self.assertEqual(code, 0, out)
        self.assertIn("平台无效样本 0", out)
        self.assertIn("trace for a", evolve.load_results(evolve.run_dirs(self.ws)[-1])[0]["trace"])

    def test_baseline_near_ceiling_is_called_out(self):
        self.write_prompt("v000", "知识: a b c")
        code, out = self.run_cli("eval", "--ws", str(self.ws))
        self.assertIn("任何候选都无法通过门控", out)

    def test_status_names_the_next_step(self):
        def step():
            return self.run_cli("status", "--ws", str(self.ws))[1].split("下一步：")[1]
        self.assertIn("补全评估标准", step())
        (self.ws / "criteria.json").unlink()
        self.assertIn("跑基线", step())
        self.run_cli("eval", "--ws", str(self.ws))
        self.assertIn("failures", step())
        self.gate(self.propose("知识: a b c"))
        self.assertIn("执行 final", step())
        self.run_cli("final", "--ws", str(self.ws))
        self.assertIn("已完成", step())

    def test_local_runner_script_change_invalidates_baseline(self):
        self.run_cli("eval", "--ws", str(self.ws))
        runner = self.ws / "fake_runner.py"
        runner.write_text(runner.read_text() + "\n# changed\n", encoding="utf-8")
        code, out = self.gate(self.propose("知识: a b"))
        self.assertIn("先重跑基线", out)

    def test_evaluated_prompt_is_frozen(self):
        self.run_cli("eval", "--ws", str(self.ws))
        self.write_prompt("v000", "知识: a b c")
        code, out = self.run_cli("eval", "--ws", str(self.ws))
        self.assertEqual(code, 2)
        self.assertIn("不能原地修改", out)

    def test_final_runs_once_and_stays_sealed(self):
        code, out = self.run_cli("eval", "--ws", str(self.ws), "--split", "final")
        self.assertEqual(code, 2)
        self.gate(self.propose("知识: a b c f1"))
        code, out = self.run_cli("final", "--ws", str(self.ws))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.ledger("final")[0]["paired"]["improved"], 1)
        final_run = [d.name for d in evolve.run_dirs(self.ws) if d.name.endswith("-final")][-1]
        code, out = self.run_cli("failures", "--ws", str(self.ws), "--run", final_run)
        self.assertEqual(code, 2)
        code, out = self.run_cli("final", "--ws", str(self.ws))
        self.assertEqual(code, 2)

    def test_checks_and_scorer_command(self):
        cases = {"id": "j", "split": "dev", "input": "x", "checks": [
            {"type": "json_valid"}, {"type": "json_equals", "path": "a.0", "value": 1},
            {"type": "not_regex", "value": "sorry"}, {"type": "max_chars", "value": 5}]}
        cfg = evolve.load_config(self.ws)
        result = evolve.score_output(cfg, self.ws, cases, '{"a": [1]}', 'v000', 1)
        self.assertEqual(result["score"], 0.75)
        self.assertFalse(result["pass"])
        self.assertEqual(result["reasons"], ["未通过 max_chars(5)"])

        (self.ws / "scorer.py").write_text(
            'import json,sys\np=json.load(sys.stdin)\nprint(json.dumps({"score":0.8 if p["output"] else 0,"reason":"r"}))')
        cfg["scorer"]["command"] = [sys.executable, "scorer.py"]
        result = evolve.score_output(cfg, self.ws, {"id": "s", "input": "x"}, "out", "v000", 1)
        self.assertEqual((result["score"], result["pass"]), (0.8, True))
        cfg["scorer"]["command"] = [sys.executable, "-c", "print('not json')"]
        self.assertEqual(evolve.score_output(cfg, self.ws, {"id": "s", "input": "x"}, "out", "v000", 1)["status"], "scorer_error")

    def test_invalid_cases_are_rejected_before_running(self):
        self.write_cases([case("a"), case("a")])
        code, out = self.run_cli("eval", "--ws", str(self.ws))
        self.assertEqual(code, 2)
        self.assertIn("重复", out)
        self.assertEqual(evolve.run_dirs(self.ws), [])

    def test_calibrate_reports_scorer_trust(self):
        (self.ws / "scorer.py").write_text(
            'import json,sys\np=json.load(sys.stdin)\nprint(json.dumps({"score":1 if "好" in p["output"] else 0,"reason":"没有好"}))')
        cfg = json.loads((self.ws / "evolve.json").read_text())
        cfg["scorer"] = {"command": [sys.executable, "scorer.py"]}
        (self.ws / "evolve.json").write_text(json.dumps(cfg))
        self.write_cases([{"id": "a", "split": "dev", "input": "a"}, case("f", "final")])
        rows = [("好1", True), ("好2", True), ("好3", True), ("坏1", False), ("坏2", False), ("其实不错", True)]
        (self.ws / "calibration.jsonl").write_text(
            "".join(json.dumps({"case_id": "a", "output": o, "human_pass": h, "labeler": "assistant"}) + "\n" for o, h in rows))
        code, out = self.run_cli("calibrate", "--ws", str(self.ws))
        self.assertEqual(code, 0, out)
        self.assertIn("5/6", out)
        self.assertIn("误杀", out)
        self.assertTrue(self.ledger("calibrate")[-1]["trusted"])
        self.assertIn("全部是 Agent 自己打的", out)
        cfg["scorer"]["min_agreement"] = 0.9
        (self.ws / "evolve.json").write_text(json.dumps(cfg))
        code, out = self.run_cli("calibrate", "--ws", str(self.ws))
        self.assertIn("不可信", out)
        # scorer 配置变了，旧的校准结论不再适用
        self.assertFalse(evolve.scorer_calibration(evolve.read_ledger(self.ws), evolve.load_config(self.ws), self.ws)["trusted"])

    def test_runner_exec_passes_files_to_a_command(self):
        (self.ws / "agent_cli.py").write_text(
            "import sys\nprompt, text, out = (open(sys.argv[1]).read(), open(sys.argv[2]).read(), sys.argv[3])\n"
            "print('log line', file=sys.stderr)\nopen(out, 'w').write('答案:' + text.upper() if text in prompt else '不知道')")
        cfg = json.loads((self.ws / "evolve.json").read_text())
        cfg["runner"]["command"] = [sys.executable, "{skill}/runner_exec.py", "--cwd", str(self.ws), "--read-output-file", "--",
                                    sys.executable, "agent_cli.py", "{prompt_file}", "{input_file}", "{output_file}"]
        (self.ws / "evolve.json").write_text(json.dumps(cfg))
        code, out = self.run_cli("eval", "--ws", str(self.ws))
        self.assertEqual(code, 0, out)
        self.assertIn("平均分 0.333", out)
        self.assertIn("平台无效样本 0", out)
        results = evolve.load_results(evolve.run_dirs(self.ws)[-1])
        self.assertIn("log line", results[0]["trace"])

    def test_chat_runner_and_judge_against_stub_endpoint(self):
        import http.server
        import os
        import threading
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, self.headers["Authorization"], body))
                content = '好的 {"reason": "贴题", "score": 0.9}' if body["model"] == "judge-m" else "播报：" + body["messages"][-1]["content"]
                data = json.dumps({"model": body["model"], "usage": {"total_tokens": 7},
                                   "choices": [{"finish_reason": "stop", "message": {"content": content}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = {"PE_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1", "PE_API_KEY": "secret-key",
               "PE_MODEL": "target-m", "PE_JUDGE_MODEL": "judge-m", "PE_MAX_TOKENS": "64"}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k) for k in env])
        cfg = json.loads((self.ws / "evolve.json").read_text())
        cfg["runner"]["command"] = [sys.executable, "{skill}/runner_chat.py"]
        cfg["scorer"] = {"command": [sys.executable, "{skill}/judge_chat.py"], "rubric_file": "rubric.md"}
        (self.ws / "evolve.json").write_text(json.dumps(cfg))
        (self.ws / "rubric.md").write_text("通用标准：语气得体", encoding="utf-8")
        self.write_cases([{"id": "a", "split": "dev", "input": "晴", "rubric": "要贴题", "expected": "播报：晴",
                           "checks": [{"type": "contains", "value": "播报"}]}])
        self.write_prompt("v000", "天气是 {{input}}，请播报")
        code, out = self.run_cli("eval", "--ws", str(self.ws))
        self.assertEqual(code, 0, out)
        self.assertIn("平台无效样本 0", out)
        result = evolve.load_results(evolve.run_dirs(self.ws)[-1])[0]
        self.assertEqual(result["output"], "播报：天气是 晴，请播报")
        self.assertAlmostEqual(result["score"], 0.95)
        self.assertEqual(seen[0][0], "/v1/chat/completions")
        self.assertEqual(seen[0][2]["max_tokens"], 64)
        self.assertIn('"total_tokens": 7', result["trace"])
        self.assertNotIn("secret-key", json.dumps(result))
        judge_message = seen[1][2]["messages"][0]["content"]
        self.assertIn("要贴题", judge_message)
        self.assertIn("通用标准：语气得体", judge_message)
        self.assertNotIn("v000", judge_message)
        self.assertNotIn("请播报\n", judge_message.split("## 待评输出")[0])

    def test_agent_mode_generation_and_blind_judging(self):
        cfg = json.loads((self.ws / "evolve.json").read_text())
        cfg["runner"]["command"] = [sys.executable, "{skill}/runner_agent.py"]
        cfg["scorer"] = {"command": [sys.executable, "{skill}/judge_agent.py"], "rubric_file": "rubric.md"}
        (self.ws / "evolve.json").write_text(json.dumps(cfg))
        (self.ws / "rubric.md").write_text("输出里有答案就给 1 分", encoding="utf-8")
        self.write_cases([{"id": "a", "split": "dev", "input": "a"}, {"id": "b", "split": "dev", "input": "b"},
                          {"id": "f", "split": "final", "input": "f"}])
        v1 = self.propose("知识: a b")

        def generate(version):  # 扮演生成子代理
            root = self.ws / "agent" / "gen" / version
            prompt = (root / "prompt.md").read_text()
            for item in (root / "inputs").iterdir():
                text = item.read_text()
                (root / "outputs" / f"{item.stem}.1.txt").write_text("答案:" + text.upper() if text in prompt else "不知道")

        def judge():  # 扮演评审子代理：只看任务文件
            for batch in sorted((self.ws / "agent" / "judge").iterdir()):
                for task in batch.glob("task-*.md"):
                    body = task.read_text()
                    self.assertNotIn("v00", body.split("---")[0])
                    verdict = batch / task.name.replace("task-", "verdict-").replace(".md", ".json")
                    good = "答案" in body.split("## 待评输出")[1]
                    verdict.write_text(json.dumps({"score": 1 if good else 0, "reason": "没有答案"}))

        code, out = self.run_cli("eval", "--ws", str(self.ws))
        self.assertIn("runner_error", out)  # 还没生成
        code, out = self.run_cli("final", "--ws", str(self.ws))
        self.assertIn("final 无结论", out)  # 输出没齐时不消耗唯一的一次 final
        self.assertEqual(self.ledger("final"), [])
        code, out = self.run_cli("export", "--ws", str(self.ws), "--version", "v000", "--version", v1)
        self.assertIn("待生成 4 份", out)
        generate("v000"), generate(v1)
        code, out = self.run_cli("export", "--ws", str(self.ws), "--judge", "--version", "v000", "--version", v1)
        self.assertIn("待评审 4 份", out)
        judge()
        code, out = self.run_cli("export", "--ws", str(self.ws), "--judge", "--version", "v000")
        self.assertIn("没有待评审的输出", out)
        code, out = self.gate(v1)
        self.assertEqual(code, 0, out)
        self.assertIn("平均分 0.500 → 1.000", out)
        self.assertIn("accept", out)

    def criteria(self, *argv):
        return self.run_cli("criteria", *argv, "--ws", str(self.ws))

    def test_criteria_draft_inject_check_confirm_and_freeze(self):
        code, out = self.run_cli("confirm-criteria", "--ws", str(self.ws), "--by", "PM")
        self.assertEqual(code, 2)
        self.assertIn("还没有任何要求", out)

        self.criteria("set", "--goal", "回答输入里的问题", "--scoring", "checks 全过才算通过")
        # Agent 起草三条，用户注入一条并改写其中一条
        for dim, method, where in (("形式", "机检", "contains"), ("正确", "评审", "rubric 第 1 段"), ("取舍", "机检", "contains")):
            code, out = self.criteria("add", "--requirement", f"{dim}要求", "--dimension", dim, "--method", method, "--where", where)
            self.assertIn("待用户确认", out)
        code, out = self.criteria("add", "--origin", "user", "--requirement", "不许出现不知道", "--dimension", "取舍",
                                  "--method", "机检", "--where", "not_contains", "--replaces", "R3")
        self.assertIn("用户注入", out)

        code, out = self.run_cli("confirm-criteria", "--ws", str(self.ws), "--by", "PM")
        self.assertEqual(code, 2)
        for expected in ("用户还没看过：R1, R2", "维度「完整」没有任何要求", "没有配置 scorer.command"):
            self.assertIn(expected, out)

        code, out = self.criteria("add", "--requirement", "覆盖全部问题", "--dimension", "完整", "--method", "暂不评")
        self.assertEqual(code, 2)
        self.criteria("add", "--requirement", "覆盖全部问题", "--dimension", "完整", "--method", "暂不评", "--where", "每条输入只有一个问题")
        self.criteria("decide", "--id", "R1", "--decision", "已接受")
        self.criteria("decide", "--id", "R2", "--decision", "已否决", "--note", "不需要评审")
        self.criteria("add", "--origin", "user", "--requirement", "答案与输入一致", "--dimension", "正确", "--method", "机检", "--where", "contains")
        self.criteria("decide", "--all-pending", "--decision", "已接受")

        code, out = self.criteria("show")
        self.assertIn("## 用户注入的标准", out)
        self.assertIn("被 R4 取代", out)
        self.assertIn("没有。可以请用户确认。", out)
        self.assertEqual((self.ws / "criteria.md").read_text(), out.rstrip("\n") + "\n")

        self.run_cli("eval", "--ws", str(self.ws))
        code, out = self.gate(self.propose("知识: a b"))
        self.assertIn("未经用户确认", out)
        self.assertIsNone(self.ledger("gate")[-1]["criteria_confirmed_by"])

        code, out = self.run_cli("confirm-criteria", "--ws", str(self.ws), "--by", "PM")
        self.assertEqual(code, 0, out)
        self.assertEqual((self.ledger("criteria")[-1]["user_items"], self.ledger("criteria")[-1]["agent_items"]), (2, 2))
        code, out = self.run_cli("status", "--ws", str(self.ws))
        self.assertIn("已由 PM 确认", out)

        # 用户又注入一条：旧确认失效，旧基线不再同条件
        self.criteria("add", "--origin", "user", "--requirement", "不超过一行", "--dimension", "形式", "--method", "机检", "--where", "max_chars")
        code, out = self.gate(self.propose("知识: a b c"))
        self.assertIn("未经用户确认", out)
        self.assertIn("先重跑基线", out)

    def test_quickstart_demo_runs_end_to_end(self):
        import shutil
        import subprocess
        if shutil.which("bash") is None:
            self.skipTest("需要 bash")
        demo = Path(evolve.__file__).resolve().parent.parent / "examples" / "quickstart" / "demo.sh"
        proc = subprocess.run(["bash", str(demo), str(Path(self.tmp.name) / "demo-ws")], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.count("门控结论：保留"), 2)
        self.assertEqual(proc.stdout.count("门控结论：舍弃"), 1)
        self.assertIn("final 配对：平均分 0.167 → 1.000", proc.stdout)
        self.assertIn("下一步：已完成", proc.stdout)


if __name__ == "__main__":
    unittest.main()
