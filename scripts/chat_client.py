"""OpenAI 兼容 chat completions 的最小客户端，供 runner_chat.py 与 judge_chat.py 使用。

凭据只从环境变量读取，不写入 trace、输出或工作区。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request


def env(name: str, fallback: str | None = None) -> str:
    value = os.environ.get(name) or fallback
    if not value:
        sys.exit(f"缺少环境变量 {name}")
    return value


def chat(model: str, messages: list[dict]) -> tuple[str, dict]:
    """返回 (正文, trace)。trace 记录实际请求体与返回的 usage、finish_reason、延迟，不含鉴权头。"""
    body: dict = {"model": model, "messages": messages}
    if os.environ.get("PE_MAX_TOKENS"):
        body["max_tokens"] = int(os.environ["PE_MAX_TOKENS"])
    if os.environ.get("PE_EXTRA_BODY"):
        body.update(json.loads(os.environ["PE_EXTRA_BODY"]))
    request = urllib.request.Request(
        env("PE_BASE_URL").rstrip("/") + "/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {env('PE_API_KEY')}"},
    )
    started = time.monotonic()
    attempts = int(os.environ.get("PE_MAX_ATTEMPTS", "4"))
    failures: list[str] = []
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=float(os.environ.get("PE_HTTP_TIMEOUT", "150"))) as response:
                payload = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            # 限流、上游暂时不可用（有的中转用 403 + exhausted 表示）和服务端错误值得等一等再试；其余 4xx 是请求本身的问题。
            retryable = exc.code in (408, 409, 429) or exc.code >= 500 or "exhausted" in detail
            failures.append(f"HTTP {exc.code}: {detail}")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            retryable = True
            failures.append(f"请求失败：{exc}")
        if not retryable or attempt == attempts:
            sys.exit(f"provider {failures[-1]}（共尝试 {attempt} 次）")
        time.sleep(min(60, 8 * 2 ** (attempt - 1)))
    choice = (payload.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content") or ""
    trace = {
        "request": body,
        "response_model": payload.get("model"),
        "finish_reason": choice.get("finish_reason"),
        "usage": payload.get("usage"),
        "latency_ms": int((time.monotonic() - started) * 1000),
        "failed_attempts": failures,
    }
    return text, trace


def write_trace(trace: dict) -> None:
    path = os.environ.get("PE_TRACE_FILE")
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(trace, fh, ensure_ascii=False, indent=2)
