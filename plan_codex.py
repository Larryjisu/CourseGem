import json
import os
import queue
import subprocess
import threading
import time


class RecommendationTiming:
    prefix = "소요 시간 · "
    kinds = {
        "webSearch": "웹 검색",
        "web_search": "웹 검색",
        "mcpToolCall": "로컬 조회",
        "mcp_tool_call": "로컬 조회",
    }

    def __init__(self):
        self.start = time.monotonic()
        self.started = {}
        self.intervals = {}
        self.unmeasured = set()

    def observe(self, item, completed):
        kind = self.kinds.get(item.get("type"))
        if not kind or (kind == "로컬 조회" and item.get("server") != "hufs-curator"):
            return None
        identifier = item.get("id")
        now = time.monotonic()
        if not completed:
            self.started[identifier] = now
            return None
        began = self.started.pop(identifier, None)
        duration = item.get("durationMs", item.get("duration_ms"))
        if isinstance(duration, (int, float)) and duration >= 0:
            began = max(self.start, now - duration / 1000)
        if began is None:
            self.unmeasured.add(kind)
        else:
            self.intervals.setdefault(kind, []).append((began, now))
        return kind

    @staticmethod
    def _elapsed(intervals):
        total = 0.0
        previous_end = float("-inf")
        for start, end in sorted(intervals):
            total += max(0, end - max(start, previous_end))
            previous_end = max(previous_end, end)
        return total

    def summary(self):
        total = time.monotonic() - self.start
        intervals = [interval for values in self.intervals.values() for interval in values]
        remaining = max(0, total - self._elapsed(intervals))
        values = []
        for kind in ("웹 검색", "로컬 조회"):
            if kind in self.unmeasured:
                values.append(f"{kind} 시간 일부 미측정")
            else:
                values.append(f"{kind} {self._elapsed(self.intervals.get(kind, [])):.1f}초")
        return self.prefix + " · ".join([
            f"전체 {total:.1f}초", *values, f"그 외 Codex 대기·처리 {remaining:.1f}초",
        ])


def run_plan_turn(executable, cwd, settings, token, prompt, timeout, progress, on_tool_completed=None):
    provider = "model_providers.openai_chatgpt_plan"
    configuration = {
        "model_provider": "openai_chatgpt_plan",
        f"{provider}.name": "ChatGPT plan",
        f"{provider}.base_url": "https://api.openai.com/v1",
        f"{provider}.env_key": "ACCESS_TOKEN",
        f"{provider}.wire_api": "responses",
        f"{provider}.requires_openai_auth": False,
        f"{provider}.supports_websockets": False,
        **settings,
    }
    command = [executable, "app-server", "--listen", "stdio://"]
    for key, value in configuration.items():
        command.extend(("-c", f"{key}={json.dumps(value)}"))
    timing = RecommendationTiming()
    with subprocess.Popen(
        command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
        env={**os.environ, "ACCESS_TOKEN": token}, creationflags=subprocess.CREATE_NO_WINDOW,
    ) as process:
        messages = queue.Queue()

        def reader():
            try:
                for line in process.stdout:
                    try:
                        messages.put(json.loads(line))
                    except ValueError:
                        continue
            finally:
                messages.put(None)

        threading.Thread(target=reader, daemon=True).start()

        def send(message):
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()

        deadline = time.monotonic() + timeout
        send({"id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "hufs_curator", "title": "HUFS Curator", "version": "3.1"},
        }})
        thread_id = turn_id = final = None
        message_deltas = {}
        try:
            while time.monotonic() < deadline:
                try:
                    message = messages.get(timeout=max(0, deadline - time.monotonic()))
                except queue.Empty:
                    break
                if message is None:
                    raise RuntimeError("ChatGPT 플랜 연결이 실행 중 종료됐습니다.")
                mid, method = message.get("id"), message.get("method")
                params = message.get("params") or {}
                if mid is not None and method:
                    send({"id": mid, "error": {"code": -32601, "message": "Interactive requests are unsupported"}})
                elif mid is not None and "error" in message:
                    raise RuntimeError(f"Codex 요청 실패 ({message['error'].get('code', 'unknown')}).")
                elif mid == 1:
                    send({"method": "initialized"})
                    send({"id": 2, "method": "thread/start", "params": {
                        "cwd": str(cwd), "approvalPolicy": "never", "sandbox": "read-only",
                        "model": os.getenv("HUFS_CHATGPT_PLAN_MODEL", "gpt-6.1-sol"),
                    }})
                elif mid == 2:
                    thread_id = message["result"]["thread"]["id"]
                    send({"id": 3, "method": "turn/start", "params": {
                        "threadId": thread_id, "input": [{"type": "text", "text": prompt}],
                    }})
                elif mid == 3:
                    turn_id = message["result"]["turn"]["id"]
                elif method == "item/agentMessage/delta" and params.get("threadId") == thread_id and params.get("turnId") == turn_id:
                    message_deltas.setdefault(params["itemId"], []).append(params["delta"])
                elif method in {"item/started", "item/completed"} and params.get("threadId") == thread_id and params.get("turnId") == turn_id:
                    item = params.get("item", {})
                    completed = method == "item/completed"
                    if completed and on_tool_completed:
                        on_tool_completed(item)
                    kind = timing.observe(item, completed)
                    if completed and item.get("type") == "agentMessage":
                        final = item.get("text")
                    if kind:
                        status = "실패" if item.get("error") or item.get("status") == "failed" else "완료"
                        progress.append(f"{kind} {status}")
                elif method == "turn/completed" and params.get("threadId") == thread_id:
                    if params["turn"]["id"] != turn_id:
                        continue
                    if params["turn"]["status"] != "completed":
                        error = params["turn"].get("error") or {}
                        detail = " ".join(str(error.get("message") or "").replace(token, "[redacted]").split())[:240]
                        raise RuntimeError(f"ChatGPT 플랜 요청 실패. {detail}" if detail else "ChatGPT 플랜 요청이 완료되지 않았습니다.")
                    if not final and message_deltas:
                        final = "".join(message_deltas[next(reversed(message_deltas))])
                    if not final:
                        raise RuntimeError("ChatGPT 플랜이 응답 본문을 반환하지 않았습니다.")
                    return final
            raise RuntimeError("ChatGPT 플랜 요청이 제한 시간을 초과했습니다.")
        finally:
            progress.append(timing.summary())
            if process.poll() is None:
                process.terminate()
