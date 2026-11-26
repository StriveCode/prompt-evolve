#!/usr/bin/env python3
"""演示用的假模型：不调用任何接口，只按提示词里有没有某句话来决定输出。

它让 quickstart 不需要 key 就能把流程走一遍。分数只用来演示门控怎么工作，不代表任何真实效果。
"""
import json
import sys

payload = json.load(sys.stdin)
prompt, question = payload["prompt"], payload["case"]["input"]
opening = "结论：可以办理。" if "先给结论" in prompt else f"您好，关于「{question}」这个问题，"
# 没有长度要求时，问题越长回答越啰嗦
padding = 2 if "不超过" in prompt or len(question) <= 4 else 14
sys.stdout.write(opening + "请按页面提示操作。" * padding)
