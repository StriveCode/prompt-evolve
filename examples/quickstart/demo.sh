#!/usr/bin/env bash
# 一分钟试跑：用假模型把 prompt-evolve 的完整流程走一遍，不需要任何 key。
# 用法：bash examples/quickstart/demo.sh [工作区目录]
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
ws="${1:-$(mktemp -d)/ws}"
pe() { python3 "$here/../../scripts/evolve.py" "$@"; }
step() { printf '\n\033[1m━━ %s\033[0m\n' "$1"; }

step "1. 建工作区，接上假模型"
pe init --out "$ws" --prompt "$here/base.md" --cases "$here/cases.jsonl"
python3 - "$ws/evolve.json" "$here/fake_model.py" <<'PY'
import json, sys
path, model = sys.argv[1:]
cfg = json.load(open(path, encoding="utf-8"))
cfg["runner"]["command"] = ["python3", model]
json.dump(cfg, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
PY

step "2. 评估标准：Agent 起草三条，用户注入一条，用户核对后确认"
pe criteria set --ws "$ws" --goal "电商客服回答买家的售后问题" --scoring "两条机检都通过才算这条用例通过" >/dev/null
pe criteria add --ws "$ws" --requirement "先给结论，再解释" --dimension 取舍 --method 机检 --where "contains 结论：" --source "店铺客服规范"
pe criteria add --ws "$ws" --requirement "答复与店铺政策一致" --dimension 正确 --method 暂不评 --where "演示里没有政策原文可对照" >/dev/null
pe criteria add --ws "$ws" --requirement "问到的每一点都回答" --dimension 完整 --method 暂不评 --where "演示输入都只有一个问题" >/dev/null
pe criteria add --ws "$ws" --origin user --requirement "每条回复不超过 60 字" --dimension 形式 --method 机检 --where "max_chars 60"
pe criteria decide --ws "$ws" --all-pending --decision 已接受 --note "用户：这三条可以"
pe confirm-criteria --ws "$ws" --by "店长"

step "3. 跑基线，看失败"
pe eval --ws "$ws"
pe failures --ws "$ws" --limit 1

step "4. 第一轮：假设「没要求先给结论」→ 保留"
pe propose --ws "$ws" --hypothesis "提示词没要求先给结论。补一句。" >/dev/null
printf '你是电商客服，回答买家的售后问题。先给结论再解释，结论以「结论：」开头。\n' > "$ws/prompts/v001.md"
pe gate --ws "$ws" --cand v001

step "5. 第二轮：改长度时把「先给结论」弄丢了 → 有回退，舍弃"
pe propose --ws "$ws" --hypothesis "回复太长，改成强调简短。" >/dev/null
printf '你是电商客服，回答买家的售后问题。回复要简短，不超过 60 字。\n' > "$ws/prompts/v002.md"
pe gate --ws "$ws" --cand v002

step "6. 第三轮：在最优版本上只补长度要求 → 保留"
pe propose --ws "$ws" --hypothesis "保留原有要求，只补一句长度上限。" >/dev/null
printf '你是电商客服，回答买家的售后问题。先给结论再解释，结论以「结论：」开头。整条回复不超过 60 字。\n' > "$ws/prompts/v003.md"
pe gate --ws "$ws" --cand v003

step "7. 封存集只评一次，然后看账本"
pe final --ws "$ws"
pe status --ws "$ws"
printf '\n工作区留在：%s\n' "$ws"
