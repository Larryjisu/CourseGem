import json
import os
import queue
import subprocess
import threading
import time


def run_plan_turn(executable, cwd, settings, token, prompt, timeout, progress):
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
                elif method == "item/completed" and params.get("threadId") == thread_id and params.get("turnId") == turn_id:
                    item = params.get("item", {})
                    if item.get("type") == "agentMessage":
                        final = item.get("text")
                    elif item.get("type") in {"mcpToolCall", "webSearch"}:
                        progress.append("강의계획서 조회 또는 웹 검색 완료")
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
            if process.poll() is None:
                process.terminate()
