#!/usr/bin/env python3
"""默认 runner：把提示词和一条用例发给 OpenAI 兼容接口，正文写到 stdout。

环境变量：PE_BASE_URL（含 /v1）、PE_API_KEY、PE_MODEL；可选 PE_MAX_TOKENS、PE_EXTRA_BODY（JSON）、PE_HTTP_TIMEOUT。
提示词含 `{{input}}` 时替换后作为单条 user 消息；否则提示词作 system、用例 input 作 user。
"""
import json
import sys

from chat_client import chat, env, write_trace

payload = json.load(sys.stdin)
prompt, case_input = payload["prompt"], payload["case"]["input"]
text_input = case_input if isinstance(case_input, str) else json.dumps(case_input, ensure_ascii=False)
if "{{input}}" in prompt:
    messages = [{"role": "user", "content": prompt.replace("{{input}}", text_input)}]
else:
    messages = [{"role": "system", "content": prompt}, {"role": "user", "content": text_input}]
text, trace = chat(env("PE_MODEL"), messages)
write_trace(trace)
if trace["finish_reason"] == "length":
    print("输出因 max_tokens 截断", file=sys.stderr)
sys.stdout.write(text)
