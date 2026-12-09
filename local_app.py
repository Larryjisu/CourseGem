import csv
from functools import wraps
import os
import shutil
import sys
import io
import json
import re
import subprocess
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from typing import Any

from plan_codex import RecommendationTiming, run_plan_turn
from siwc import ChatGPTConnection
from course_majors import course_tier, has_syllabus_content

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, HttpUrl, ValidationError

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "data" / "index" / "courses_clean.json"
EXPORT_DIR = BASE_DIR / "exports"
MINES_FILE = EXPORT_DIR / "mines.json"

EXPORT_DIR.mkdir(parents=True, exist_ok=True)

with open(INDEX_FILE, "r", encoding="utf-8") as f:
    META = json.load(f)

DEPARTMENTS: list[str] = META.get("departments", [])
COURSE_BY_CODE: dict[str, dict[str, Any]] = {c["base_code"]: c for c in META.get("courses", [])}

app = FastAPI(title="HUFS 전공 큐레이터 로컬 앱")
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
app.mount("/assets", StaticFiles(directory=BASE_DIR / "assets"), name="assets")
STORE_LOCK = threading.RLock()
CHATGPT = ChatGPTConnection(EXPORT_DIR)
app.include_router(CHATGPT.router)


@app.middleware("http")
async def protect_local_requests(request: Request, call_next):
    origin = request.headers.get("origin")
    if request.method not in {"GET", "HEAD", "OPTIONS"} and origin and origin != str(request.base_url).rstrip("/"):
        return JSONResponse({"detail": "로컬 앱 화면에서 요청해 주세요."}, status_code=403)
    return await call_next(request)



def serialized(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        with STORE_LOCK:
            return handler(*args, **kwargs)
    return wrapped


def run_codex(prompt, out_file, phase):
    JOB_STATE["phase"] = phase
    executable = os.getenv("HUFS_CODEX")
    if not executable and os.name == "nt":
        npm_bin = Path(os.getenv("APPDATA", "")) / "npm" / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai"
        executable = next(
            (str(path) for path in npm_bin.glob("codex-win32-*/vendor/*/bin/codex.exe")),
            shutil.which("codex.exe"),
        )
    executable = executable or shutil.which("codex")
    if not executable:
        raise FileNotFoundError("codex")
    prefix = "mcp_servers.hufs-curator"
    interpreter = Path(sys.executable)
    console_python = interpreter.with_name("python.exe")
    if interpreter.name.lower() == "pythonw.exe" and console_python.is_file():
        interpreter = console_python
    mcp_settings = {
        f"{prefix}.command": str(interpreter),
        f"{prefix}.args": [str(BASE_DIR / "mcp_server.py")],
        f"{prefix}.tool_timeout_sec": 360,
        f"{prefix}.env_vars": ["HF_HOME", "HF_HUB_OFFLINE", "OMP_NUM_THREADS", "MKL_NUM_THREADS"],
        f"{prefix}.enabled_tools": ["list_departments", "find_courses_with_evidence"],
        f"{prefix}.default_tools_approval_mode": "auto",
        f"{prefix}.env.HUFS_SEARCH_MODE": os.getenv("HUFS_SEARCH_MODE", "hybrid"),
        f"{prefix}.env.HUFS_OTHER_MAJORS_ONLY": "1",
    }
    use_tools = phase in {"matching", "collecting_jobs", "courses"}
    settings = {
        **mcp_settings,
        f"{prefix}.enabled": phase in {"matching", "courses"},
        "features.apps": False,
        "web_search": "live" if phase in {"matching", "collecting_jobs"} else "disabled",
        "model_reasoning_effort": "low",
    }
    token = CHATGPT.access_token()
    if token:
        reply = run_plan_turn(executable, BASE_DIR, {
            **settings,
            "shell_environment_policy.exclude": ["ACCESS_TOKEN"],
        }, token, prompt, 900 if phase == "matching" else 180, JOB_STATE["logs"])
        out_file.write_text(reply, encoding="utf-8")
        return

    command = [
        executable, "exec", "--skip-git-repo-check", "--sandbox", "read-only",
        "--model", os.getenv("HUFS_CODEX_MODEL", "gpt-5.6-luna"),
        *(argument for key, value in settings.items() for argument in ("-c", f"{key}={json.dumps(value)}")),
        *(["--json"] if use_tools else []),
        "--output-last-message", str(out_file), "-",
    ]
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    timeout_sec = 900 if phase == "matching" else 180

    timing = RecommendationTiming() if use_tools else None
    proc = subprocess.Popen(
        command,
        cwd=BASE_DIR,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        proc.stdin.write(prompt)
        proc.stdin.close()
    except OSError:
        pass

    output_lines: list[str] = []

    def _stream_reader():
        for raw_line in proc.stdout:
            clean = raw_line.rstrip()
            if clean:
                if timing:
                    try:
                        event = json.loads(clean)
                    except ValueError:
                        event = {}
                    event_type = event.get("type") if isinstance(event, dict) else None
                    if event_type in {"item.started", "item.completed"}:
                        item = event.get("item", {})
                        kind = timing.observe(item, event_type == "item.completed")
                        if not kind:
                            continue
                        status = "실패" if item.get("error") or item.get("status") == "failed" else "완료"
                        clean = f"{kind} {status}"
                    elif event_type in {"error", "turn.failed"}:
                        clean = str(event.get("message") or (event.get("error") or {}).get("message") or "Codex 요청 실패")
                    elif event_type:
                        continue
                output_lines.append(clean)
                JOB_STATE["logs"].append(clean)
                if len(JOB_STATE["logs"]) > 160:
                    JOB_STATE["logs"] = JOB_STATE["logs"][-160:]

    reader = threading.Thread(target=_stream_reader, daemon=True)
    reader.start()

    try:
        rc = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        reader.join(timeout=2)
        if timing:
            JOB_STATE["logs"].append(timing.summary())
        raise RuntimeError(f"Codex 응답 시간이 {timeout_sec}초를 초과해 중단되었습니다.")

    reader.join(timeout=2)
    if timing:
        JOB_STATE["logs"].append(timing.summary())
    if rc:
        last = next((line.strip() for line in reversed(output_lines) if line.strip()), "")
        raise RuntimeError(f"Codex 실행 실패 ({rc}). {last[:300]}")


JOB_STATE: dict[str, Any] = {
    "running": False,
    "mine_id": None,
    "phase": None,
    "logs": [],
    "error": None,
    "started_at": None,
}


DEFAULT_SKILL_COUNT = 3
MAX_SKILL_COUNT = 5
DEFAULT_JOB_SOURCES = 3
MAX_JOB_SOURCES = 5


def has_indexed_courses(result: dict[str, Any]) -> bool:
    return any(
        isinstance(course, dict)
        and isinstance(course.get("base_code"), str)
        and course["base_code"] in COURSE_BY_CODE
        and COURSE_BY_CODE[course["base_code"]].get("is_active", True)
        for key in ("hard_skills", "soft_skills")
        for skill in (result.get(key) or [])
        if isinstance(skill, dict)
        for course in (skill.get("courses") or [])
    )


def is_other_major_course(code: str, profile: dict[str, Any]) -> bool:
    course = COURSE_BY_CODE.get(code)
    return bool(
        course and course.get("is_active", True) and has_syllabus_content(course) and (
            course.get("group_type", 0) != 0
            or course_tier(profile["main_major"], profile.get("double_major"), course["department"]) == "타전공"
        )
    )


def validated_job_sources(items: Any) -> list[dict[str, str]]:
    if items is None:
        return []
    if not isinstance(items, list):
        raise RuntimeError("채용공고 출처를 확인할 수 없습니다.")
    sources = {}
    for item in items:
        title = item.get("title") if isinstance(item, dict) else None
        url = item.get("url") if isinstance(item, dict) else None
        if not isinstance(title, str) or not title.strip() or not isinstance(url, str):
            raise RuntimeError("채용공고 제목이나 원문 링크가 올바르지 않습니다.")
        try:
            link = HttpUrl(url)
        except ValidationError as error:
            raise RuntimeError("채용공고 원문 링크가 올바르지 않습니다.") from error
        if link.username or link.password:
            raise RuntimeError("채용공고 원문 링크가 올바르지 않습니다.")
        domains = ("linkareer.com", "inthiswork.com", "wanted.co.kr", "zighang.com", "jumpit.saramin.co.kr")
        host = link.host or ""
        if not any(host == domain or host.endswith("." + domain) for domain in domains):
            raise RuntimeError("채용공고는 링커리어·인디스워크·원티드·직행·점핏에서 확인해 주세요.")
        normalized = str(link).split("#", 1)[0]
        source = {"title": title.strip(), "url": normalized}
        if item.get("basis") in ("본문", "검색 결과 발췌"):
            source["basis"] = item["basis"]
        sources.setdefault(normalized, source)
    if len(sources) > MAX_JOB_SOURCES:
        raise RuntimeError(f"참고한 채용공고는 최대 {MAX_JOB_SOURCES}개까지 저장할 수 있습니다. 다시 시도해 주세요.")
    return list(sources.values())


def validated_job_evidence(items: Any, sources: list[dict[str, str]]) -> list[dict[str, str]]:
    sources_by_url = {source["url"]: source for source in sources}
    evidence = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        duty, url = item.get("duty"), item.get("url")
        if not isinstance(duty, str) or not duty.strip() or not isinstance(url, str):
            continue
        try:
            normalized = str(HttpUrl(url)).split("#", 1)[0]
        except ValidationError:
            continue
        source = sources_by_url.get(normalized)
        if source:
            evidence.setdefault((normalized, duty.strip()), {**source, "duty": duty.strip()})
    return list(evidence.values())


def merge_recommended_courses(result: dict[str, Any]) -> dict[str, str]:
    """Keep one card per course and preserve its equivalent alternatives."""
    representatives = []
    aliases = {}
    for key in ("hard_skills", "soft_skills"):
        for skill in result.get(key, []):
            unique = []
            for course in skill.get("courses", []):
                code = course["base_code"]
                alternatives = course.get("alternative_codes")
                course["alternative_codes"] = list(dict.fromkeys(
                    alt for alt in (alternatives if isinstance(alternatives, list) else [])
                    if isinstance(alt, str) and alt != code and alt in COURSE_BY_CODE
                    and COURSE_BY_CODE[alt].get("is_active", True)
                ))
                syllabus = COURSE_BY_CODE.get(code, {})
                weeks = {
                    re.sub(r"[^\w]", "", entry["content"].casefold())
                    for entry in syllabus.get("primary_weekly", [])
                    if len(entry.get("content") or "") >= 12
                }
                for existing, existing_weeks in representatives:
                    same_code = code == existing["base_code"]
                    shared = len(weeks & existing_weeks)
                    same_content = shared >= 5 and shared >= 0.85 * max(len(weeks), len(existing_weeks))
                    equivalent = code in existing["alternative_codes"] or existing["base_code"] in course["alternative_codes"]
                    if same_code or same_content or equivalent:
                        existing["related_skills"] = list(dict.fromkeys([
                            *existing["related_skills"], skill["name"], *course.get("related_skills", []),
                        ]))
                        existing["alternative_codes"] = list(dict.fromkeys(
                            alt for alt in [*existing["alternative_codes"], code, *course["alternative_codes"]]
                            if alt != existing["base_code"]
                        ))
                        aliases[code] = existing["base_code"]
                        break
                else:
                    course["related_skills"] = list(dict.fromkeys([
                        skill["name"], *course.get("related_skills", []),
                    ]))
                    aliases[code] = code
                    representatives.append((course, weeks))
                    unique.append(course)
            skill["courses"] = unique
    for course, _ in representatives:
        course["alternative_codes"] = [
            code for code in course["alternative_codes"] if aliases.get(code, None) != code
        ]
        course["alternatives"] = [
            {"base_code": code, "course_name": COURSE_BY_CODE[code]["course_name"],
             "department": COURSE_BY_CODE[code]["department"]}
            for code in course["alternative_codes"]
        ]
    return aliases


def load_store() -> dict[str, Any]:
    if not MINES_FILE.exists():
        default = {
            "profile": {
                "main_major": "",
                "double_major": None,
                "current_grade": "",
            },
            "profile_configured": False,
            "mines": [],
        }
        save_store(default)
        return default
    with open(MINES_FILE, "r", encoding="utf-8") as f:
        store = json.load(f)
    if "profile_configured" not in store:
        profile = store["profile"]
        used_legacy_defaults = profile == {
            "main_major": "국제통상학과", "double_major": "경영학전공", "current_grade": "2학년",
        }
        store["profile_configured"] = bool(profile.get("main_major")) and (
            not used_legacy_defaults
            or any(not mine["id"].startswith("demo_") for mine in store["mines"])
        )
    for mine in store["mines"]:
        phase = mine["phase"]
        if phase == "completed" and not has_indexed_courses(mine):
            mine.update(phase="failed", retry_phase="matching")
        elif phase == "completed":
            merge_recommended_courses(mine)
        if phase == "matching" and not (
            JOB_STATE["running"] and JOB_STATE["mine_id"] == mine["id"]
        ):
            mine.update(phase="failed", retry_phase="matching")
        if phase in {"clarifying", "waiting_answers"} or (
            phase == "failed" and mine.get("retry_phase") == "clarifying"
        ):
            mine["phase"] = "ready"
    return store


def save_store(data: dict[str, Any]) -> None:
    tmp = MINES_FILE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(MINES_FILE)


def extract_json_from_file_or_text(path: Path, logs: list[str]) -> dict[str, Any] | None:
    if path.exists():
        try:
            raw = path.read_text(encoding="utf-8").strip()
            raw = re.sub(r"^```json\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()
            return json.loads(raw)
        except Exception:
            pass
    joined = "\n".join(logs)
    matches = re.findall(r"\{[\s\S]*\}", joined)
    for m in reversed(matches):
        try:
            return json.loads(m)
        except Exception:
            continue
    return None


def collect_job_postings(career: str, out_file: Path) -> list[dict[str, Any]]:
    prompt = f"""
희망 진로 {json.dumps(career, ensure_ascii=False)}의 공개 채용공고를 수집한다.
검색은 한 번만 수행한다. 검색어에
(site:linkareer.com OR site:inthiswork.com OR site:wanted.co.kr OR site:zighang.com OR site:jumpit.saramin.co.kr)
를 넣고 직무명과 채용 담당업무를 검색한다.
검색 결과에서 후보를 하나씩 열어 담당업무와 요구 지식을 읽는다.
유효한 공고 3개를 확보하거나 서로 다른 공고 5개 열람을 시도할 때까지 진행한다.
첫 공고에서 실패하면 다음 후보를 연다. 검색 결과가 소진되면 그 사실을 기록한다.
제목과 검색 요약만으로 업무를 작성하지 않는다. 각 공고에서 읽은 담당업무 발췌를 duties에,
요구 지식을 knowledge에 넣는다. 실패한 열람도 attempts에 포함한다.
JSON 객체만 출력한다.
{{"attempts":[{{"title":"공고 제목","url":"공고 링크","status":"읽음|접근실패|본문없음|중복"}}],
"postings":[{{"title":"공고 제목","url":"공고 링크","duties":["읽은 담당업무 발췌"],
"knowledge":["읽은 요구 지식 발췌"]}}],"results_exhausted":false}}
""".strip()
    postings = []
    for attempt in range(2):
        out_file.unlink(missing_ok=True)
        run_codex(prompt, out_file, "collecting_jobs")
        data = extract_json_from_file_or_text(out_file, JOB_STATE["logs"])
        if not isinstance(data, dict):
            raise RuntimeError("채용공고 수집 결과를 읽을 수 없습니다.")
        attempts = data.get("attempts")
        attempts = attempts if isinstance(attempts, list) else []
        attempted = validated_job_sources(attempts)
        attempted_urls = {item["url"] for item in attempted}
        for item in data.get("postings", []):
            if not isinstance(item, dict):
                continue
            sources = validated_job_sources([item])
            duties = item.get("duties")
            if sources[0]["url"] in attempted_urls and isinstance(duties, list):
                duties = [text.strip() for text in duties if isinstance(text, str) and text.strip()]
                if duties:
                    postings.append({**sources[0], "duties": duties, "knowledge": [
                        text for text in item.get("knowledge", []) if isinstance(text, str)
                    ]})
        postings = list({item["url"]: item for item in postings}.values())[:3]
        if len(postings) >= 3 or len(attempted) >= 5 or data.get("results_exhausted") is True:
            break
        prompt += "\n이전 수집 결과:\n" + json.dumps(data, ensure_ascii=False)
        prompt += "\n이전에 연 URL을 반복하지 말고 같은 검색 결과의 미확인 후보를 열어라. 추가 검색은 하지 마라."
    if not postings:
        raise RuntimeError("담당업무를 읽을 수 있는 공고를 확보하지 못했습니다. 공고 수집을 다시 시도해 주세요.")
    return postings


def _run_codex_phase2(mine_id: str, profile: dict[str, Any]) -> None:
    started = time.monotonic()
    out_file = EXPORT_DIR / f"tmp_p2_{mine_id}.json"
    out_file.unlink(missing_ok=True)

    store = load_store()
    mine = next((m for m in store["mines"] if m["id"] == mine_id), None)
    if not mine:
        JOB_STATE["running"] = False
        return

    JOB_STATE.update({
        "running": True,
        "mine_id": mine_id,
        "phase": "matching",
        "logs": ["희망 진로를 분석하고 강의계획서를 확인하는 중입니다."],
        "error": None,
    })

    questions = mine.get("questions", [])
    answers = mine.get("answers")
    if answers is None:
        # Earlier releases collected the whole response in one message.
        answers = [m["text"] for m in mine["messages"][1:] if m.get("role") == "user"]
    transcript = list(zip(questions, answers)) if len(questions) == len(answers) else answers
    career = mine["messages"][0]["text"] if mine["messages"] else mine["career_goal"]
    prior_answers = f"\n- 이전 버전에서 남긴 답변: {json.dumps(transcript, ensure_ascii=False)}" if answers else ""
    prompt = f"""
너는 한국외대 서울캠퍼스 전공 큐레이터 에이전트다. 다음 하네스 규칙을 따르라.
{(BASE_DIR / 'HARNESS.md').read_text(encoding='utf-8')}
- 본전공: {profile['main_major']}
- 이중(부)전공: {profile.get('double_major') or '없음'}
- 현재 학년: {profile['current_grade']}
- 학생이 입력한 희망 진로: {json.dumps(career, ensure_ascii=False)}{prior_answers}
- 추천 범위: 본전공과 이중(부)전공의 전공과목을 제외하고 타전공과 교양에서 추천한다. 위 두 전공을 검색 도구에 그대로 전달하라.
- 진로가 넓게 제시되면 실제 업무의 여러 영역을 고르게 다룬다. 관심사가 구체적이면 관련 업무에 우선순위를 주되, 그 일을 적용하는 데 필요한 인접 업무도 고려한다.

[필수 절차]
- 결과 설명은 추천 근거만 간결하게 작성한다. connection과 rationale에는 활용 한계나 다루지 않는 내용을 나열하지 마라. 수강 제한은 caution에 유지한다.
- 이 추천의 목적은 본전공·이중전공 밖에서 진로에 새로운 지식과 관점을 더할 과목을 발견하는 것이다. 수집한 공고의 업무에서 필요한 지식 또는 업무 속 문제를 뽑고, 이를 다른 분야의 학문적 개념에 연결한 뒤 학습 목표와 검색어로 변환하라. 각 learning_goals에 need(필요 지식 또는 문제), concept(학문적 개념), connection(업무에서 활용할 상황)을 기록하라. 공고에서 읽은 업무와 여기서 추론한 연결을 구분하라. 익숙한 전공 과목의 번역명보다 새로운 방법·관점을 제공하는 후보를 우선하되 수업 근거가 없는 연결을 만들지 마라.
- 과목 검색어에는 강의계획서에 나올 수업 활동, 분석 방법, 과제 또는 산출물을 넣어라. 예를 들어 '리서치 결과를 전달한다'는 업무는 '사례 분석 보고서 작성'이나 '팀 프로젝트 발표·토론'으로 찾는다. 분야가 과제의 적합성을 좌우하면 '시장조사 보고서 작성'처럼 주제도 함께 넣어라. 여러 활동이 필요하면 검색어를 나눠 같은 호출에 넣어라.
- 과목을 고를 때는 먼저 각 목표에서 수업 근거가 가장 강한 과목 한 개씩을 확보하라. 그다음 목표에 도움이 되는 다른 방법, 기초, 실습을 제공할 때만 최대 두 과목을 더 골라라. 같은 내용을 가르치는 과목은 대체 과목으로 연결하라. 직접 후보가 없어도 수업 활동이 업무에 옮겨 쓰일 수 있으면 근거와 적용 범위를 설명하고, 확인된 근거가 약하면 비워라.
1. 먼저 희망 직무의 채용공고를 공개 웹에서 한 번 검색하라. 링커리어(linkareer.com), 인디스워크(inthiswork.com), 원티드(wanted.co.kr), 직행(zighang.com), 점핏(jumpit.saramin.co.kr)에서만 찾는다. 직무명과 '채용 담당업무' 뒤에 (site:linkareer.com OR site:inthiswork.com OR site:wanted.co.kr OR site:zighang.com OR site:jumpit.saramin.co.kr)를 붙여 한 번 검색하라. 이름이 포괄적이면 검색어는 넓게 유지하고 신입·인턴 및 직무가 가까운 공고를 우선하라. 공고 본문을 기본 {DEFAULT_JOB_SOURCES}개까지 열고, 중복·접근 불가·담당업무 누락 시 같은 결과에서 보충하라. 유효한 공고가 {DEFAULT_JOB_SOURCES}개 모이거나 열람 시도 {MAX_JOB_SOURCES}개에 도달하면 멈춰라. 담당업무를 확인한 공고만 job_sources에 기록하라.
   학생이 위 5개 사이트의 공고 링크를 넣었으면 먼저 열어 담당업무를 읽고, 담당업무를 읽을 수 있으면 입력된 공고를 근거로 진행하라. 첫 사이트에서 본문을 읽을 수 없으면 위 5개 사이트의 다른 공고를 같은 검색 결과에서 검토하라. 검색 결과에 특정 공고의 담당업무 본문이 직접 인용되어 있고 제목과 공고 링크가 함께 확인되면 그 발췌도 근거로 사용할 수 있다. 제목·키워드만 보고 업무를 추정하지 마라. job_sources의 basis에 "본문" 또는 "검색 결과 발췌"를 기록하라.
   반복해서 확인한 업무에 우선순위를 두고, 한 공고의 업무는 해당 공고의 사례로 설명하라. 확인한 담당업무와 요구 역량을 바탕으로 하드·소프트 합산 기본 {DEFAULT_SKILL_COUNT}개, 최대 {MAX_SKILL_COUNT}개를 도출하라. 역량마다 출발점인 공고 업무를 job_evidence의 duty에 요약하고 같은 공고의 URL을 넣어라. 확인한 공고가 없으면 job_sources와 job_evidence를 빈 배열로 남기고 학생 입력에 기반한 잠정 추천임을 표시하라.
2. 직무에서 실제로 하는 일과 내리는 결정을 먼저 파악하라. 그 일을 수행하는 데 필요한 기초 지식, 분석·수행 방법, 직무 분야 지식, 결과 적용 중 관련 있는 내용을 서로 다른 학습 목표로 나눠라. 화면에 표시하는 역량 수는 유지하되, 학습 목표는 4~6개를 권장하며 필요에 따라 조정하라. 검색어 하나에 학습 목표 하나의 구체적인 강의 주제만 담아 `skill_queries` 한 배열로 `find_courses_with_evidence`를 정확히 한 번 호출하라. 앱에서 받은 전공명을 그대로 사용하며, 학과명이 없거나 불확실할 때만 `list_departments`를 호출하라.
3. 각 학습 목표의 후보를 고르기 전에 `syllabuses`의 과목 제목을 모두 읽고 같은 주제를 가리키는 제목을 식별하라. 한·영 번역명, 띄어쓰기, 숫자·괄호, 'Introduction to', '개론', '입문'은 비교의 단서로 사용하라. 예를 들어 계량경제학(1), 계량경제학, Introduction to Econometrics는 코드나 학과가 달라도 함께 비교해야 한다. 개요와 주차별 내용이 같은 핵심 내용을 가르치면 하나만 대표로 고르고, 같은 목표에서 서로 대체할 수 있는 나머지 과목 코드는 대표의 alternative_codes에 넣어라. 제목이 비슷해도 심화 주제나 선후수강 근거가 구체적으로 다르면 별개로 선택할 수 있다. 대표는 학습 목표와의 관련성, 수강 조건, 학생 수준을 기준으로 고른다. 전체 목록에서 대체 과목은 추천 수에 넣지 말고 대표 코드만 learning_goals에 넣어라. 같은 대표가 여러 역량에 맞으면 related_skills에 기록하라. 근거가 있는 과목으로 핵심 학습 목표를 두루 충족시키고, 근거가 없는 목표는 course_codes를 빈 배열로 남겨라.
4. 목표마다 최대 3개를 연결하라. 입문은 기초 개념, 심화는 방법·도구 연습, 실전은 실제 사례·프로젝트 적용을 기준으로 정하고, 배치 이유를 stage_reason에 남겨라. 권장 학년은 참고하고 선수과목은 명시된 경우만 언급하라. 직접 가르치는 과목에 더해 필요한 기초, 다른 방법, 실습·응용 과목을 고려하라. 같은 과목이 여러 목표에서 근거를 제공하면 여러 목표에 연결할 수 있다. 과목 선택은 첫 강의계획서 응답에 들어 있는 후보만 대상으로 한다. 그 안에서 적합한 후보가 부족하면 확인된 개수로 마무리하라. 과목을 보충하기 위한 추가 도구 호출, 셸 명령, 로컬 파일 읽기는 하지 마라.
최종 응답으로 아래 형식의 JSON만 출력하라.

{{
  "summary": "희망 진로를 바탕으로 도출한 수강 전략 2~3문장",
  "job_sources": [{{"title": "실제 참고한 채용공고 제목", "url": "https://원문-링크", "basis": "본문|검색 결과 발췌"}}],
  "learning_goals": [{{"need": "필요 지식 또는 업무 문제", "concept": "연결한 학문적 개념", "connection": "배우는 내용이 직무에 도움이 되는 이유 한 문장", "name": "학습 목표", "course_codes": ["해당 목표를 충족하는 최종 추천 과목 코드"]}}],
  "hard_skills": [
    {{
      "name": "스킬명 (예: 국제통상법·계약)",
      "description": "이 스킬이 필요한 이유 1문장",
      "job_evidence": [{{"url": "job_sources에 적은 원문 URL", "duty": "공고에서 확인한 담당업무 요약"}}],
      "courses": [
        {{
          "base_code": "과목코드",
          "course_name": "과목명",
          "tier": "본전공|이중(부)전공|타전공",
          "department": "개설학과",
          "grade": "2",
          "credit": 3,
          "stage": "입문|심화|실전",
          "stage_reason": "이 난이도에 배치한 강의계획서 근거",
          "rationale": "강의계획서 원문 기반 추천 이유 1~2문장",
          "related_skills": ["이 과목과 연결된 다른 역량 이름"],
          "alternative_codes": ["동일한 내용을 배우는 대체 과목 코드"],
          "caution": "수강제한 비고 (없으면 빈 문자열)"
        }}
      ]
    }}
  ],
  "soft_skills": [
    {{
      "name": "스킬명 (예: 협상·설득 커뮤니케이션)",
      "description": "설명 1문장",
      "job_evidence": [{{"url": "job_sources에 적은 원문 URL", "duty": "공고에서 확인한 담당업무 요약"}}],
      "courses": [ ...동일 구조... ]
    }}
  ]
}}
""".strip()

    try:
        postings = collect_job_postings(career, out_file)
        JOB_STATE["logs"].append(f"담당업무를 확인한 공고 {len(postings)}개로 과목을 찾습니다.")
        prompt += "\n[앱에서 확보한 공고]\n" + json.dumps(postings, ensure_ascii=False)
        prompt += "\n공고 수집은 완료됐다. 위 공고만 근거로 사용하고 웹을 다시 검색하지 마라. job_sources에는 위 링크만 넣어라."
        out_file.unlink(missing_ok=True)
        run_codex(prompt, out_file, "courses")

        parsed = extract_json_from_file_or_text(out_file, JOB_STATE["logs"])
        if not isinstance(parsed, dict):
            raise RuntimeError("스킬·과목 매칭 JSON 결과를 생성하지 못했습니다.")
        job_sources = validated_job_sources(parsed.get("job_sources"))
        allowed_urls = {posting["url"] for posting in postings}
        if not job_sources or any(source["url"] not in allowed_urls for source in job_sources):
            raise RuntimeError("추천의 공고 출처가 수집한 공고와 일치하지 않습니다. 다시 시도해 주세요.")
        for key in ("hard_skills", "soft_skills"):
            skills = parsed.get(key)
            parsed[key] = [
                {**skill, "job_evidence": validated_job_evidence(skill.get("job_evidence"), job_sources), "courses": [
                    {**item, "tier": "타전공", "department": COURSE_BY_CODE[item["base_code"]]["department"],
                     "course_name": COURSE_BY_CODE[item["base_code"]]["course_name"],
                     "alternative_codes": [
                         code for code in item["alternative_codes"]
                         if isinstance(code, str) and is_other_major_course(code, profile)
                     ] if isinstance(item.get("alternative_codes"), list) else [],
                     "related_skills": [
                        name for name in item.get("related_skills", []) if isinstance(name, str)
                    ] if isinstance(item.get("related_skills"), list) else []}
                    for item in (skill.get("courses") or [])
                    if isinstance(item, dict) and isinstance(item.get("base_code"), str)
                    and is_other_major_course(item["base_code"], profile)
                ]}
                for skill in (skills if isinstance(skills, list) else [])
                if isinstance(skill, dict) and isinstance(skill.get("name"), str)
            ]
        skill_count = len(parsed["hard_skills"]) + len(parsed["soft_skills"])
        if skill_count > MAX_SKILL_COUNT:
            raise RuntimeError(f"추천 역량이 한도인 {MAX_SKILL_COUNT}개를 초과했습니다. 기존 답변으로 다시 시도할 수 있습니다.")
        aliases = merge_recommended_courses(parsed)
        goals = parsed.get("learning_goals")
        learning_goals = [
            {"name": goal["name"].strip(),
             **{key: goal[key].strip() for key in ("need", "concept", "connection")
                if isinstance(goal.get(key), str)},
             "course_codes": list(dict.fromkeys(
                aliases[code] for code in goal["course_codes"] if isinstance(code, str) and code in aliases
            ))[:3]}
            for goal in (goals if isinstance(goals, list) else [])
            if isinstance(goal, dict) and isinstance(goal.get("name"), str) and goal["name"].strip()
            and isinstance(goal.get("course_codes"), list)
        ]
        if not has_indexed_courses(parsed):
            raise RuntimeError("강의계획서에서 확인할 수 있는 타전공 과목을 찾지 못했습니다. 진로 입력으로 다시 시도할 수 있습니다.")

        with STORE_LOCK:
            store = load_store()
            for m in store["mines"]:
                if m["id"] == mine_id:
                    m["phase"] = "completed"
                    m["summary"] = parsed.get("summary", "")
                    m["job_sources"] = job_sources
                    m["other_majors_only"] = True
                    m["learning_goals"] = learning_goals
                    m["elapsed_seconds"] = round(time.monotonic() - started, 1)
                    m["timing_summary"] = f"전체 소요 시간 · {m['elapsed_seconds']:.1f}초 (공고 수집 포함)"
                    m["recommendation_timing"] = next(
                        (line for line in reversed(JOB_STATE["logs"]) if line.startswith(RecommendationTiming.prefix)),
                        "",
                    )
                    m["hard_skills"] = parsed.get("hard_skills", [])
                    m["soft_skills"] = parsed.get("soft_skills", [])
                    m["messages"].append({
                        "role": "agent",
                        "type": "result",
                        "summary": m["summary"],
                    })
                    break
            save_store(store)
        JOB_STATE["logs"].append("[완료] 하드/소프트 스킬 과목 매칭 및 그래프 반영 완료.")
    except FileNotFoundError:
        JOB_STATE["error"] = "'codex' 명령어를 찾을 수 없습니다."
    except Exception as e:
        JOB_STATE["error"] = str(e)
    finally:
        out_file.unlink(missing_ok=True)
        with STORE_LOCK:
            if JOB_STATE["error"]:
                store = load_store()
                for mine in store["mines"]:
                    if mine["id"] == mine_id:
                        mine.update(phase="failed", retry_phase="matching")
                        save_store(store)
                        break
            JOB_STATE["running"] = False


# --- API Models ---
class ProfileUpdate(BaseModel):
    main_major: str
    double_major: str | None = None
    current_grade: str = "2학년"


class NewMineRequest(BaseModel):
    prompt: str


@app.get("/api/state")
@serialized
def get_state():
    store = load_store()
    return {
        "departments": DEPARTMENTS,
        "profile": store["profile"],
        "profile_configured": store["profile_configured"],
        "mines": store["mines"],
        "job": {
            "running": JOB_STATE["running"],
            "mine_id": JOB_STATE["mine_id"],
            "phase": JOB_STATE["phase"],
            "logs": JOB_STATE["logs"][-35:],
            "error": JOB_STATE["error"],
            "elapsed_sec": round(time.time() - JOB_STATE["started_at"], 1) if JOB_STATE["running"] and JOB_STATE["started_at"] else None,
        },
    }


@app.post("/api/profile")
@serialized
def update_profile(req: ProfileUpdate):
    if req.main_major not in DEPARTMENTS:
        raise HTTPException(422, "본전공을 선택해 주세요.")
    if req.double_major and (req.double_major not in DEPARTMENTS or req.double_major == req.main_major):
        raise HTTPException(422, "이중(부)전공은 본전공과 다른 학과를 선택해 주세요.")
    if req.current_grade not in {"1학년", "2학년", "3학년", "4학년"}:
        raise HTTPException(422, "현재 학년을 선택해 주세요.")
    store = load_store()
    store["profile"] = req.model_dump()
    store["profile_configured"] = True
    save_store(store)
    return {"status": "ok", "profile": store["profile"]}


@app.post("/api/mines")
@serialized
def create_mine(req: NewMineRequest):
    if JOB_STATE["running"]:
        raise HTTPException(status_code=409, detail="현재 Codex 에이전트가 작업 중입니다.")
    text = req.prompt.strip()
    if len(text) < 2:
        raise HTTPException(status_code=400, detail="계획이나 희망 진로를 2자 이상 입력해 주세요.")

    store = load_store()
    if not store["profile_configured"]:
        raise HTTPException(409, "먼저 내 정보를 입력해 주세요.")
    next_num = len(store["mines"]) + 1
    mine_id = f"mine_{uuid.uuid4().hex[:6]}"
    new_mine = {
        "id": mine_id,
        "title": f"Mine {next_num}",
        "career_goal": text[:28],
        "phase": "matching",
        "messages": [{"role": "user", "text": text}],
        "summary": "",
        "hard_skills": [],
        "soft_skills": [],
    }
    store["mines"].append(new_mine)
    save_store(store)

    JOB_STATE.update(running=True, mine_id=mine_id, phase="matching", logs=[], error=None, started_at=time.time())
    t = threading.Thread(target=_run_codex_phase2, args=(mine_id, store["profile"]), daemon=True)
    t.start()
    return {"mine": new_mine}


@app.post("/api/mines/{mine_id}/retry")
@serialized
def retry_mine(mine_id: str):
    if JOB_STATE["running"]:
        raise HTTPException(status_code=409, detail="현재 Codex 에이전트가 작업 중입니다.")
    store = load_store()
    mine = next((m for m in store["mines"] if m["id"] == mine_id), None)
    if not mine:
        raise HTTPException(status_code=404, detail="Mine을 찾을 수 없습니다.")
    if mine["phase"] not in {"failed", "ready"}:
        raise HTTPException(409, "추천을 이어서 시작할 수 없는 Mine입니다.")
    mine["phase"] = "matching"
    save_store(store)
    JOB_STATE.update(running=True, mine_id=mine_id, phase="matching", logs=[], error=None, started_at=time.time())
    t = threading.Thread(target=_run_codex_phase2, args=(mine_id, store["profile"]), daemon=True)
    t.start()
    return {"status": "retrying"}


@app.delete("/api/mines/{mine_id}")
@serialized
def delete_mine(mine_id: str):
    if JOB_STATE["running"] and JOB_STATE["mine_id"] == mine_id:
        raise HTTPException(409, "작업 중인 Mine입니다.")
    store = load_store()
    store["mines"] = [m for m in store["mines"] if m["id"] != mine_id]
    save_store(store)
    return {"status": "deleted"}


@app.post("/api/demo")
@serialized
def load_demo_mines():
    """스케치 기반 UX 즉시 미리보기용 샘플 데이터 적재."""
    store = load_store()
    demo_mines = [
        {
            "id": "demo_mine_1",
            "title": "Mine 1",
            "career_goal": "국제통상전문가",
            "phase": "completed",
            "questions": [
                "1Q. 어느 지역이나 통상 이슈에 관심이 있나요?",
                "2Q. 동아시아 통상 문제를 통상법으로 분석하고 싶나요, 거시경제와 환율로 분석하고 싶나요?",
                "3Q. 통상법과 거시경제 과목을 들을 때 어떤 수업 언어를 선호하나요?",
            ],
            "messages": [
                {"role": "user", "text": "국제통상전문가 되고파"},
                {"role": "agent", "type": "questions", "questions": [
                    "1Q. 어느 지역이나 통상 이슈에 관심이 있나요?",
                ]},
                {"role": "user", "text": "다자 통상과 동아시아에 관심 있어요."},
                {"role": "agent", "type": "questions", "questions": [
                    "2Q. 동아시아 통상 문제를 통상법으로 분석하고 싶나요, 거시경제와 환율로 분석하고 싶나요?",
                ]},
                {"role": "user", "text": "통상법과 거시·환율을 함께 공부하고 싶어요."},
                {"role": "agent", "type": "questions", "questions": [
                    "3Q. 통상법과 거시경제 과목을 들을 때 어떤 수업 언어를 선호하나요?",
                ]},
                {"role": "user", "text": "영어 위주로 듣고 싶어요."},
                {"role": "agent", "type": "result", "summary": "1Q~3Q 답변을 바탕으로 다자 통상법·거시경제 하드스킬과 협상·이슈 토론 소프트스킬을 2~4학년 단계로 묶었습니다."},
            ],
            "summary": "1Q~3Q 답변을 바탕으로 다자 통상법·거시경제 하드스킬과 협상·이슈 토론 소프트스킬을 2~4학년 단계로 묶었습니다.",
            "hard_skills": [
                {
                    "name": "통상법·계약",
                    "description": "국제물품매매계약(CISG)과 다자 통상규범 해석 역량",
                    "courses": [
                        {"base_code": "D012322", "course_name": "International Contract Law", "tier": "본전공", "department": "국제통상학과", "grade": "2", "credit": "3", "stage": "입문", "rationale": "국제무역에서 중요한 역할을 하는 국제물품매매계약에 초점을 맞춘다. 특히 국제물품매매계약에 관한 유엔협약의 여러 조항을 학습하고 적용한다.", "caution": "1전공생 수강 불가 / 1전공자만"},
                    ],
                },
                {
                    "name": "경제·국제금융",
                    "description": "무역이론·관세·환율 및 국제수지 구조 분석",
                    "courses": [
                        {"base_code": "D023574", "course_name": "International Trade Theory", "tier": "본전공", "department": "국제통상학과", "grade": "2", "credit": "3", "stage": "입문", "rationale": "이 과목은 국제무역을 이해할 수 있도록 이론과 무역정책을 소개하는 것을 목적으로 합니다. 구체적으로 왜 국가간 무역이 발생하는가? 어떤 재화들이 교환되는가? 그것이 자원배분과 경제의 후생에 미치는 영향은 무엇인가? 국제무역과 관련된 정부 정책은 무엇이 있으며 어떤 효과를 기대하는가? 등", "caution": "1전공생 수강 불가 / 1전공자만"},
                        {"base_code": "D013043", "course_name": "국제금융론", "tier": "이중(부)전공", "department": "경영학전공", "grade": "3", "credit": "3", "stage": "심화", "rationale": "본 강좌는 수강생들이 국제금융시장의 구조와 운용방식을 이해하고 국제금융시장에서 활용되는 수단에 대한 지식을 습득하는 것을 목표로 하고 있다. 그리고 학습한 내용을 현실에서 발생하는 국제금융 관련 이슈와 연관지어 생각하고 원리를 적용하는 것을 지향하고 있다. 이를 위하여 국제금융시장에 참", "caution": "사전, 선착순 수강신청: 1전공자만 / 변경기간 학부 홈페이지 참고"},
                    ],
                },
            ],
            "soft_skills": [
                {
                    "name": "협상·설득",
                    "description": "통상협상 사례 토론 및 영문 정책 논증 역량",
                    "courses": [
                        {"base_code": "D013851", "course_name": "International Conflict and Game Theory", "tier": "본전공", "department": "국제통상학과", "grade": "3", "credit": "3", "stage": "실전", "rationale": "이 과목은 게임이론의 기초를 소개한다. 학생들은 전략적 상황을 식별하고 모형화하며, 자기 이익을 추구하는 의사결정자들의 행동을 토대로 균형 결과를 도출하는 법을 배운다. 주요 주제는 전략형 게임, 동적 게임, 반복게임, 베이즈 게임이다.", "caution": ""},
                    ],
                },
            ],
        },
        {
            "id": "demo_mine_2",
            "title": "Mine 2",
            "career_goal": "채권 트레이더",
            "phase": "completed",
            "questions": [],
            "messages": [
                {"role": "user", "text": "채권 트레이더·리스크 관리 쪽 로드맵 짜줘"},
                {"role": "agent", "type": "result", "summary": "금리·채권 가격결정과 ALM·파생상품 헤지 중심으로 본전공·이중전공·경제학 타전공을 연결했습니다."},
            ],
            "summary": "금리·채권 가격결정과 ALM·파생상품 헤지 중심으로 본전공·이중전공·경제학 타전공을 연결했습니다.",
            "hard_skills": [
                {
                    "name": "경제·국제금융",
                    "description": "금리·이자율 기간구조와 거시 금융시장 이해 (Mine 1과 공통 브리지)",
                    "courses": [
                        {"base_code": "D024111", "course_name": "금융시장과금융기관", "tier": "타전공", "department": "경제학전공", "grade": "4", "credit": "3", "stage": "심화", "rationale": "[리스크] 2008년 글로벌 금융위기 이후 각 국의 규제 당국은 은행, 증권 등의 금융기관에 대해 보다 엄격한 리스크 관리 체계를 수립하고 이를 이행할 것을 강제하고 있다. 이는 적극적인 투자와 더불어 소극적인 투자, 즉 리스크 관리에 대한 필요성과 중요성이 강조되는 추세를 의미한다. ", "caution": "전자칠판, 수강제한없음"},
                    ],
                },
                {
                    "name": "파생·리스크관리",
                    "description": "선물·선도 헤지 및 VaR 기반 리스크 측정",
                    "courses": [
                        {"base_code": "D033701", "course_name": "파생금융상품론", "tier": "이중(부)전공", "department": "경영학전공", "grade": "3", "credit": "3", "stage": "심화", "rationale": "금융 파생증권에 대한 기초 이해를 제공하는 과목이다. 다양한 파생증권의 시장 작동 방식과 상품 특성, 가격 결정 방법을 다룬다. 가치평가 모형과 거래전략이 이론과 실무에서 갖는 의미도 탐구한다. 거래 실습을 통해 거래 기술을 익히고, 수업에서 배운 내용을 실제 시장에 적용한다.", "caution": "사전, 선착순 수강신청: 1전공자,이중전공자만 / 변경기간 학부 홈페이지 참고 / 사전, 선착순 수강신청: 1전공자만 / 변경기간 학부 홈페이지 참고"},
                    ],
                },
            ],
            "soft_skills": [
                {
                    "name": "위기대응·의사결정",
                    "description": "불확실성 하의 포트폴리오 판단 및 리스크 커뮤니케이션",
                    "courses": [],
                },
            ],
        },
    ]
    existing_ids = {m["id"] for m in store["mines"]}
    for demo in demo_mines:
        if demo["id"] not in existing_ids:
            demo["title"] = f"Mine {len(store['mines']) + 1}"
            store["mines"].append(demo)
    save_store(store)
    return {"status": "ok"}


@app.get("/api/courses/{base_code}")
def get_course_detail(base_code: str):
    c = COURSE_BY_CODE.get(base_code)
    if not c:
        raise HTTPException(status_code=404, detail="과목을 찾을 수 없습니다. (데모 코드이거나 미등록 코드)")
    return c


@app.get("/api/mines/{mine_id}/export.csv")
def export_mine_csv(mine_id: str):
    store = load_store()
    mine = next((m for m in store["mines"] if m["id"] == mine_id), None)
    if not mine:
        raise HTTPException(status_code=404, detail="Mine을 찾을 수 없습니다.")

    buf = io.StringIO()
    buf.write("\ufeff")
    w = csv.writer(buf)
    w.writerow(["스킬구분", "스킬명", "단계", "이수구분", "과목코드", "과목명", "개설학과", "학년", "학점", "추천근거", "주의사항"])
    for cat, key in [("하드스킬", "hard_skills"), ("소프트스킬", "soft_skills")]:
        for sk in mine.get(key, []):
            for c in sk.get("courses", []):
                w.writerow([
                    cat, sk.get("name", ""), c.get("stage", ""), c.get("tier", ""),
                    c.get("base_code", ""), c.get("course_name", ""), c.get("department", ""),
                    c.get("grade", ""), c.get("credit", ""), c.get("rationale", ""), c.get("caution", ""),
                ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={mine['title'].replace(' ', '_')}.csv"},
    )


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>HUFS Curator</title>
  <meta name="theme-color" content="#0e172a" />
  <meta name="color-scheme" content="dark" />
  <script src="/assets/tailwind.js"></script>
  <script src="/assets/d3.min.js"></script>
  <style>
    ::-webkit-scrollbar { width: 6px; height: 6px; }
    ::-webkit-scrollbar-thumb { background: #334155; border-radius: 999px; }
    .node-label { pointer-events: none; user-select: none; }
  </style>
</head>
<body class="bg-[#0e172a] text-slate-100 h-screen overflow-hidden flex">

  <!-- 왼쪽 접이식 사이드바 -->
  <aside id="sidebar" class="w-64 shrink-0 bg-slate-950 border-r border-slate-800 flex flex-col transition-all duration-200">
    <div class="p-4 border-b border-slate-800 flex items-center justify-between">
      <div>
        <div class="text-sm font-bold text-white tracking-tight">HUFS Curator</div>
        <div class="text-[11px] text-emerald-400">Local Codex Agent</div>
      </div>
      <button onclick="openProfileModal()" title="전공·학년 설정"
        class="rounded-lg border border-slate-700 px-2 py-1 text-[11px] text-slate-300 hover:border-emerald-500">
        내 정보
      </button>
    </div>

    <div class="px-3 pt-3">
      <button onclick="selectView('graph')" id="nav-graph"
        class="w-full flex items-center justify-between rounded-xl px-3 py-2.5 text-sm font-semibold transition">
        <span>Ask · [Graph]</span>
        <span class="text-[10px] text-emerald-400">Main</span>
      </button>
    </div>

    <div class="px-4 pt-4 pb-1 text-[11px] font-semibold text-slate-500 uppercase tracking-wider">My Mines</div>
    <nav id="mineNav" class="flex-1 overflow-y-auto px-3 space-y-1 pb-4"></nav>

    <div class="p-3 border-t border-slate-800 text-[11px] text-slate-400 space-y-1.5">
      <div id="profileBadge" class="truncate text-slate-300"></div>
      <button onclick="loadDemo()" class="w-full rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-800 py-1.5 text-[11px] text-slate-400">
        샘플 그래프 미리보기
      </button>
    </div>
  </aside>

  <!-- 오른쪽 메인 영역 -->
  <div class="flex-1 flex flex-col min-w-0 h-screen">
    <!-- 상단 바 -->
    <header class="h-14 shrink-0 border-b border-slate-800 bg-[#0e172a]/90 px-4 flex items-center justify-between">
      <div class="flex items-center gap-3">
        <button onclick="toggleSidebar()" title="사이드바 접기/펼치기"
          class="rounded-lg border border-slate-700 hover:border-emerald-500 px-2.5 py-1 text-xs text-slate-300">
          ◧
        </button>
        <h1 id="viewTitle" class="text-sm font-bold text-white">[Graph]</h1>
        <span id="viewSub" class="text-xs text-slate-400 hidden sm:inline"></span>
      </div>
      <div class="flex items-center gap-2">
        <button id="chatgptConnect" type="button" onclick="connectChatGPT()" class="rounded-lg border border-slate-700 px-3 py-1 text-xs text-slate-100">Continue with ChatGPT</button>
        <div id="headerActions" class="flex items-center gap-2"></div>
      </div>
    </header>

    <!-- 중앙 콘텐츠 (Graph 또는 Mine 뷰) -->
    <main class="flex-1 relative overflow-hidden flex flex-col">
      <!-- 1. Graph 뷰 -->
      <div id="graphView" class="flex-1 relative">
        <svg id="graphSvg" class="w-full h-full"></svg>
        <div id="graphEmpty" class="hidden absolute inset-0 flex flex-col items-center justify-center text-center p-6 pointer-events-none">
          <p class="text-base font-bold text-slate-200">아직 생성된 진로 그래프가 없습니다</p>
          <p class="text-xs text-slate-400 mt-1.5 max-w-sm">
            아래 입력창에 "국제통상전문가 되고파"처럼 계획을 입력하거나, 왼쪽 하단 '샘플 그래프 미리보기'를 눌러 UX를 바로 확인해 보세요.
          </p>
        </div>
        <!-- 그래프 노드 클릭 시 팝업 카드 -->
        <div id="skillPopup" class="hidden absolute top-4 right-4 w-80 max-h-[70%] overflow-y-auto rounded-2xl bg-slate-900/95 border border-slate-700 p-4 shadow-2xl">
          <div class="flex justify-between items-start">
            <div>
              <span id="spCat" class="text-[10px] font-bold px-2 py-0.5 rounded-full"></span>
              <h3 id="spName" class="text-sm font-bold text-white mt-1.5"></h3>
            </div>
            <button onclick="document.getElementById('skillPopup').classList.add('hidden')" class="text-xs text-slate-400">✕</button>
          </div>
          <p id="spDesc" class="text-xs text-slate-400 mt-1.5"></p>
          <div id="spCourses" class="mt-3 space-y-2"></div>
        </div>
      </div>

      <!-- 2. Mine 뷰 (1Q~3Q + 2열 하드/소프트스킬) -->
      <div id="mineView" class="hidden flex-1 overflow-y-auto p-5 space-y-5 max-w-5xl w-full mx-auto"></div>

      <!-- 실시간 Codex 로그 바 -->
      <div id="liveLogBar" class="hidden shrink-0 border-t border-slate-800 bg-slate-950 px-4 py-2.5">
        <ol id="recommendationSteps" aria-label="추천 진행 단계" aria-live="polite" class="grid grid-cols-3 gap-2 mb-3"></ol>
        <div class="flex items-center justify-between text-xs">
          <span class="font-bold text-emerald-400 animate-pulse" id="liveLogTitle">Codex 에이전트 실행 중...</span>
          <button onclick="document.getElementById('liveLogPre').classList.toggle('hidden')" class="text-[11px] text-slate-400 underline">로그 펼치기/접기</button>
        </div>
        <pre id="liveLogPre" class="mt-2 text-[11px] text-slate-400 font-mono max-h-32 overflow-y-auto whitespace-pre-wrap"></pre>
      </div>
    </main>

    <!-- 하단 고정 입력창 ("너의 계획을 알려줘") -->
    <footer class="shrink-0 border-t border-slate-800 bg-slate-950/95 p-3">
      <div class="max-w-3xl mx-auto flex gap-2">
        <input id="planInput" type="text"
          placeholder="너의 계획을 알려줘"
          onkeydown="if(event.key==='Enter' && !event.isComposing) handleSend()"
          class="flex-1 rounded-xl bg-slate-900 border border-slate-700 px-4 py-3 text-sm text-white placeholder-slate-500 focus:border-[#12b981] focus:outline-none" />
        <button id="sendBtn" onclick="handleSend()"
          class="rounded-xl bg-[#12b981] hover:bg-emerald-400 px-5 py-3 text-sm font-bold text-slate-950 disabled:opacity-40">
          ↵
        </button>
      </div>
    </footer>
  </div>

  <!-- 전공·학년 설정 모달 -->
  <div id="profileModal" role="dialog" aria-modal="true" aria-labelledby="profileTitle" class="hidden fixed inset-0 z-40 bg-black/70 flex items-center justify-center p-4">
    <div class="bg-slate-900 border border-slate-700 rounded-2xl max-w-md w-full p-5 space-y-4">
      <div class="flex justify-between items-center">
        <h3 id="profileTitle" class="text-sm font-bold text-white">내 정보</h3>
        <button id="profileClose" onclick="closeProfileModal()" class="text-xs text-slate-400">닫기 ✕</button>
      </div>
      <p class="text-xs text-slate-400">전공과 학년을 바탕으로 수강 로드맵을 만들어요.</p>
      <div class="space-y-3">
        <div>
          <label for="pMain" class="block text-xs text-slate-400 mb-1">본전공</label>
          <select id="pMain" class="w-full rounded-lg bg-slate-950 border border-slate-700 px-3 py-2 text-sm"></select>
        </div>
        <div>
          <label for="pDouble" class="block text-xs text-slate-400 mb-1">이중(부)전공 (선택)</label>
          <select id="pDouble" class="w-full rounded-lg bg-slate-950 border border-slate-700 px-3 py-2 text-sm"></select>
        </div>
        <div>
          <label for="pGrade" class="block text-xs text-slate-400 mb-1">현재 학년</label>
          <select id="pGrade" class="w-full rounded-lg bg-slate-950 border border-slate-700 px-3 py-2 text-sm">
            <option value="">학년 선택</option><option>1학년</option><option>2학년</option><option>3학년</option><option>4학년</option>
          </select>
        </div>
      </div>
      <p id="profileError" role="alert" class="hidden text-xs text-red-300"></p>
      <button id="profileSave" onclick="saveProfile()" class="w-full rounded-xl bg-[#12b981] py-2.5 text-sm font-bold text-slate-950">저장</button>
    </div>
  </div>

  <!-- 강의계획서 원문 모달 -->
  <div id="syllabusModal" class="hidden fixed inset-0 z-50 bg-black/75 flex items-center justify-center p-4">
    <div class="bg-slate-900 border border-slate-700 rounded-2xl max-w-2xl w-full max-h-[85vh] overflow-y-auto p-6">
      <div class="flex justify-between items-start">
        <div>
          <h3 id="sTitle" class="text-lg font-bold text-white"></h3>
          <p id="sSub" class="text-xs text-slate-400 mt-0.5"></p>
        </div>
        <button onclick="document.getElementById('syllabusModal').classList.add('hidden')" class="text-xs text-slate-400">닫기 ✕</button>
      </div>
      <div id="sNote" class="hidden mt-3 rounded-lg bg-amber-950/60 border border-amber-700/50 p-3 text-xs text-amber-200"></div>
      <div class="mt-4">
        <h4 class="text-xs font-bold text-emerald-400">교과목 개요</h4>
        <p id="sOverview" class="mt-1 text-sm text-slate-200 whitespace-pre-line leading-relaxed"></p>
      </div>
      <div class="mt-4">
        <h4 class="text-xs font-bold text-emerald-400">주차별 강의 내용</h4>
        <ul id="sWeekly" class="mt-1.5 space-y-1 text-xs text-slate-300"></ul>
      </div>
      <div class="mt-5 text-right">
        <a id="sLink" target="_blank" class="inline-block rounded-lg bg-[#12b981] px-4 py-2 text-xs font-bold text-slate-950">공식 강의계획서 열기 ↗</a>
      </div>
    </div>
  </div>

<script>
function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]
  ));
}
let STATE = { departments: [], profile: {}, mines: [], job: {} };
let CURRENT_VIEW = 'graph'; // 'graph' or mine_id
let MINE_DISPLAY_MODE = 'roadmap';
let POLL_TIMER = null;

async function refreshChatGPT() {
  try {
    const response = await fetch('/api/chatgpt');
    if (!response.ok) return;
    const status = await response.json();
    const button = document.getElementById('chatgptConnect');
    button.textContent = status.connected ? 'ChatGPT 연결됨' : 'Continue with ChatGPT';
    button.title = status.error || '';
  } catch {}
}

async function connectChatGPT() {
  try {
    const response = await fetch('/api/chatgpt/connect', { method: 'POST' });
    if (!response.ok) throw new Error((await response.json()).detail);
    const button = document.getElementById('chatgptConnect');
    button.textContent = '브라우저에서 승인 중';
    const watch = setInterval(async () => {
      await refreshChatGPT();
      const status = await fetch('/api/chatgpt').then(response => response.json()).catch(() => ({}));
      if (status.connected || status.error) {
        clearInterval(watch);
        if (status.error) alert(status.error);
      }
    }, 3000);
    setTimeout(() => clearInterval(watch), 600000);
  } catch (error) {
    alert(error.message || 'ChatGPT 연결을 시작하지 못했습니다.');
  }
}

refreshChatGPT();

async function fetchState() {
  const res = await fetch('/api/state');
  STATE = await res.json();
  renderSidebar();
  renderCurrentView();
  renderJobBar();
  if (!STATE.profile_configured && document.getElementById('profileModal').classList.contains('hidden')) {
    openProfileModal();
  }

  if (STATE.job.running && !POLL_TIMER) {
    POLL_TIMER = setInterval(fetchState, 1500);
  } else if (!STATE.job.running && POLL_TIMER) {
    clearInterval(POLL_TIMER);
    POLL_TIMER = null;
  }
}

function toggleSidebar() {
  const sb = document.getElementById('sidebar');
  sb.classList.toggle('hidden');
}

function selectView(viewId) {
  CURRENT_VIEW = viewId;
  document.getElementById('skillPopup').classList.add('hidden');
  renderSidebar();
  renderCurrentView();
}

function renderSidebar() {
  const p = STATE.profile || {};
  document.getElementById('profileBadge').textContent = STATE.profile_configured
    ? `${p.main_major} ${p.double_major ? '· ' + p.double_major : ''} (${p.current_grade})`
    : '내 정보 미입력';

  const navGraph = document.getElementById('nav-graph');
  navGraph.className = `w-full flex items-center justify-between rounded-xl px-3 py-2.5 text-sm font-semibold transition ${
    CURRENT_VIEW === 'graph' ? 'bg-slate-800 text-white border border-slate-700' : 'text-slate-400 hover:bg-slate-900'
  }`;

  const nav = document.getElementById('mineNav');
  nav.innerHTML = (STATE.mines || []).map(m => {
    const active = CURRENT_VIEW === m.id;
    return `
      <div class="group flex items-center justify-between rounded-xl px-3 py-2 cursor-pointer transition ${
        active ? 'bg-slate-800 text-white border border-slate-700' : 'text-slate-400 hover:bg-slate-900'
      }" onclick="selectView('${m.id}')">
        <div class="min-w-0">
          <div class="text-xs font-bold">${esc(m.title)}</div>
          <div class="text-[11px] truncate ${active ? 'text-emerald-400' : 'text-slate-500'}">${esc(m.career_goal)}</div>
        </div>
        <button onclick="event.stopPropagation(); deleteMine('${m.id}')" title="삭제"
          class="opacity-0 group-hover:opacity-100 text-[11px] text-slate-500 hover:text-red-400 px-1">✕</button>
      </div>
    `;
  }).join('');
}

function renderCurrentView() {
  const graphView = document.getElementById('graphView');
  const mineView = document.getElementById('mineView');
  const actions = document.getElementById('headerActions');
  const input = document.getElementById('planInput');

  if (CURRENT_VIEW === 'graph') {
    graphView.classList.remove('hidden');
    mineView.classList.add('hidden');
    document.getElementById('viewTitle').textContent = '[Graph]';
    document.getElementById('viewSub').textContent = '진로 노드 클릭 → Mine 이동 · 스킬 노드 클릭 → 매칭 과목 보기';
    actions.innerHTML = '';
    input.placeholder = '너의 계획을 알려줘 (새 Mine 생성: 예) 국제통상전문가 되고파)';
    renderGraph();
    return;
  }

  const mine = STATE.mines.find(m => m.id === CURRENT_VIEW);
  if (!mine) { selectView('graph'); return; }

  graphView.classList.add('hidden');
  mineView.classList.remove('hidden');
  document.getElementById('viewTitle').textContent = `[${mine.title}] ${mine.career_goal}`;
  document.getElementById('viewSub').textContent =
    mine.phase === 'ready' ? '추천 시작 가능' : (mine.phase === 'completed' ? '스킬 매칭 완료' : (mine.phase === 'failed' ? '작업 중단 · 다시 시도할 수 있어요' : 'Codex 처리 중...'));

  actions.innerHTML = mine.phase === 'completed' ? `
    <div class="flex rounded-lg border border-slate-700 overflow-hidden text-xs">
      <button onclick="MINE_DISPLAY_MODE='skills'; renderCurrentView()" class="px-2.5 py-1 ${MINE_DISPLAY_MODE==='skills'?'bg-emerald-500 text-slate-950 font-bold':'bg-slate-900 text-slate-300'}">하드/소프트 2열</button>
      <button onclick="MINE_DISPLAY_MODE='roadmap'; renderCurrentView()" class="px-2.5 py-1 ${MINE_DISPLAY_MODE==='roadmap'?'bg-emerald-500 text-slate-950 font-bold':'bg-slate-900 text-slate-300'}">난이도별 로드맵</button>
    </div>
    <a href="/api/mines/${mine.id}/export.csv" class="rounded-lg bg-slate-800 border border-slate-700 px-3 py-1 text-xs font-semibold text-emerald-400">CSV</a>
  ` : '';

  input.placeholder = '새로 추천받을 진로나 관심사를 입력해줘';

  renderMineDetail(mine);
}

function tierColor(tier) {
  if (tier === '본전공') return 'bg-sky-950 text-sky-300 border-sky-800';
  if (tier === '이중(부)전공') return 'bg-emerald-950 text-emerald-300 border-emerald-800';
  return 'bg-amber-950 text-amber-300 border-amber-800';
}

function renderMineDetail(mine) {
  const el = document.getElementById('mineView');
  let html = '';

  // 대화 내역 (사용자 말풍선 + 1Q~3Q)
  for (const msg of (mine.messages || [])) {
    if (msg.role === 'user') {
      html += `
        <div class="flex justify-end">
          <div class="rounded-2xl rounded-tr-sm bg-slate-800 border border-slate-700 px-4 py-2.5 text-sm text-white max-w-xl">
            ${esc(msg.text)}
          </div>
        </div>`;
    } else if (msg.type === 'questions') {
      html += `
        <div class="rounded-2xl bg-slate-900/90 border border-slate-800 p-5 space-y-3">
          <div class="text-xs font-semibold text-emerald-400">${esc(msg.intro || '진로 질문')}</div>
          <div class="space-y-2.5">
            ${(msg.questions || []).map(q => `<div class="rounded-xl bg-slate-950 border border-slate-800 px-4 py-3 text-sm text-slate-200">${esc(q)}</div>`).join('')}
          </div>
        </div>`;
    }
  }

  if (mine.phase === 'ready' || mine.phase === 'failed') {
    const ready = mine.phase === 'ready';
    html += `
      <div class="rounded-2xl bg-red-950/40 border border-red-800/70 p-4 flex items-center justify-between gap-3">
        <div>
          <div class="text-xs font-bold ${ready ? 'text-slate-200' : 'text-red-300'}">${ready ? '이 기록으로 추천을 시작할 수 있어요' : '작업이 중단되었습니다'}</div>
        </div>
        <button onclick="retryMine('${mine.id}')" class="shrink-0 rounded-xl bg-emerald-500 hover:bg-emerald-400 px-3.5 py-2 text-xs font-bold text-slate-950">
          ${ready ? '추천 시작' : '다시 시도'}
        </button>
      </div>`;
  }

  // Phase 2 완료 결과
  if (mine.phase === 'completed') {
    const allCourses = [...(mine.hard_skills || []), ...(mine.soft_skills || [])]
      .flatMap(skill => skill.courses || []);
    const courseByCode = new Map(allCourses.map(course => [course.base_code, course]));
    const showJobEvidence = skill => (skill.job_evidence || [])
      .filter(item => /^https?:\/\//i.test(item.url)).map(item => `
        <p class="mt-1 text-xs text-slate-400">${esc(item.duty)}
          <a href="${esc(item.url)}" target="_blank" rel="noopener noreferrer" class="underline">${esc(item.title)}</a>
        </p>`).join('');
    html += `
      <div class="rounded-2xl bg-slate-900 border border-emerald-900/60 p-4">
        <div class="text-xs font-bold text-emerald-400">${mine.other_majors_only ? '희망 진로에 맞춘 타전공 추천' : '희망 진로에 맞춘 추천 전략'}</div>
        <p class="mt-1.5 text-sm text-slate-200 leading-relaxed">${esc(mine.summary || '')}</p>
        ${mine.timing_summary ? `<p class="mt-2 text-xs text-slate-400">${esc(mine.timing_summary)}</p>` : ''}
        ${mine.learning_goals?.length ? `
          <div class="mt-3 text-xs text-slate-300">
            <div class="font-semibold">내 진로와 다른 분야의 연결</div>
            <ul class="mt-1 space-y-1">${mine.learning_goals.map(goal => `
              <li class="py-2 border-b border-slate-800">
                ${goal.need ? `<div>필요 지식·업무 문제 · ${esc(goal.need)}</div>` : ''}
                ${goal.concept ? `<div class="mt-1 text-emerald-400">연결 개념 · ${esc(goal.concept)}</div>` : ''}
                <div class="mt-1">${esc(goal.name)} · ${goal.course_codes.map(code => courseByCode.get(code))
                .filter(Boolean).map(course => `<button class="underline" data-code="${esc(course.base_code)}" onclick="openSyllabus(this.dataset.code)">${esc(course.course_name)}</button>`)
                .join(' · ') || '근거가 확인된 추천 과목 없음'}</div>
                ${goal.connection ? `<div class="mt-1 text-slate-400">추천 근거 · ${esc(goal.connection)}</div>` : ''}</li>
            `).join('')}</ul>
          </div>` : ''}
        ${mine.job_sources?.length ? `
          <details class="mt-2 text-xs text-slate-300">
            <summary>참고한 채용공고 ${mine.job_sources.length}개</summary>
            <ul class="mt-2 space-y-1">
              ${mine.job_sources.filter(source => /^https?:\/\//i.test(source.url)).map(source =>
                `<li><a href="${esc(source.url)}" target="_blank" rel="noopener noreferrer" class="underline">${esc(source.title)}</a>${source.basis ? ` · ${esc(source.basis)}` : ''}</li>`
              ).join('')}
            </ul>
          </details>` : mine.job_sources ? '<p class="mt-2 text-xs text-slate-400">담당업무를 확인한 채용공고가 없어 진로 입력을 바탕으로 추천했어요.</p>' : ''}
      </div>`;

    if (MINE_DISPLAY_MODE === 'roadmap') {
      html += `<div class="rounded-2xl bg-slate-900/80 border border-slate-800 p-4 space-y-4">
        <h3 class="text-sm font-bold text-white">채용 업무와 필요한 역량</h3>
        ${[['하드스킬', mine.hard_skills], ['소프트스킬', mine.soft_skills]].map(([label, skills]) =>
          (skills || []).map(skill => `<div>
            <div class="text-xs font-semibold text-emerald-400">${label} · ${esc(skill.name)}</div>
            <p class="mt-1 text-xs text-slate-300">${esc(skill.description || '')}</p>
            ${showJobEvidence(skill)}
          </div>`).join('')
        ).join('')}
      </div>`;
    }

    if (MINE_DISPLAY_MODE === 'skills') {
      // 스케치 그대로: [하드스킬] / [소프트스킬] 2열 배치
      const renderSkillCol = (title, badgeCls, skills) => `
        <div class="rounded-2xl bg-slate-900/80 border border-slate-800 p-4 space-y-4">
          <div class="flex items-center justify-between border-b border-slate-800 pb-2.5">
            <h3 class="text-sm font-bold text-white">[${title}]</h3>
            <span class="text-[11px] px-2 py-0.5 rounded-full ${badgeCls}">${(skills || []).length}개 역량</span>
          </div>
          ${(skills || []).map((sk, idx) => `
            <div class="space-y-2">
              <div class="text-sm font-bold text-slate-100">${idx + 1}. ${esc(sk.name)}</div>
              <p class="text-xs text-slate-400">${esc(sk.description || '')}</p>
              ${showJobEvidence(sk)}
              <div class="space-y-2 pl-2 border-l-2 border-slate-800">
                ${(sk.courses || []).map(c => `
                  <div onclick="openSyllabus(this.dataset.code)" data-code="${esc(c.base_code)}" class="cursor-pointer rounded-xl bg-slate-950 border border-slate-800 hover:border-emerald-500 p-3 transition">
                    <div class="flex items-center justify-between gap-2">
                      <span class="text-xs font-bold text-white">${esc(c.course_name)}</span>
                      <span class="text-[10px] px-2 py-0.5 rounded-full border ${tierColor(c.tier)}">${esc(c.tier)}</span>
                    </div>
                    <div class="mt-1 text-[11px] text-slate-400">${esc(c.department)} · ${esc(c.grade || '-')}학년 · ${esc(c.credit || '-')}학점 · <span class="text-emerald-400">${esc(c.stage || '')}</span></div>
                    <p class="mt-1.5 text-xs text-slate-300 leading-relaxed">${esc(c.rationale || '')}</p>
                    ${c.related_skills?.length > 1 ? `<p class="mt-1 text-xs text-slate-400">관련 역량 · ${esc(c.related_skills.join(' · '))}</p>` : ''}
                    ${c.alternatives?.length ? `<div class="mt-1 text-xs text-slate-400">대체 과목 · ${c.alternatives
                      .map(alt => `<button type="button" class="underline" data-code="${esc(alt.base_code)}"
                        onclick="event.stopPropagation(); openSyllabus(this.dataset.code)">${esc(alt.course_name)} (${esc(alt.department)})</button>`)
                      .join(' · ')}</div>` : ''}
                    ${c.caution ? `<p class="mt-1 text-[11px] text-amber-300">⚠ ${esc(c.caution)}</p>` : ''}
                  </div>
                `).join('') || `<div class="text-xs text-slate-500">${allCourses
                  .filter(course => course.related_skills?.includes(sk.name))
                  .map(course => esc(course.course_name)).join(' · ') || '매칭 과목 없음'}</div>`}
              </div>
            </div>
          `).join('')}
        </div>`;

      html += `
        <div class="grid gap-5 md:grid-cols-2">
          ${renderSkillCol('하드스킬', 'bg-emerald-950 text-emerald-400', mine.hard_skills)}
          ${renderSkillCol('소프트스킬', 'bg-indigo-950 text-indigo-300', mine.soft_skills)}
        </div>`;
    } else {
      // 학년/난도별 로드맵 뷰
      const stages = ['입문', '심화', '실전'];
      const allCourses = [];
      for (const [cat, key] of [['하드스킬', 'hard_skills'], ['소프트스킬', 'soft_skills']]) {
        for (const sk of (mine[key] || [])) {
          for (const c of (sk.courses || [])) {
            const stage = stages.find(label => (c.stage || '').includes(label)) || '미분류';
            allCourses.push({ ...c, stage, skill_name: sk.name, skill_cat: cat });
          }
        }
      }
      if (allCourses.some(c => c.stage === '미분류')) stages.push('미분류');
      html += `<div class="space-y-4">` + stages.map(st => {
        const list = allCourses.filter(c => c.stage === st);
        return `
          <div class="rounded-2xl bg-slate-900/80 border border-slate-800 p-4">
            <h3 class="text-sm font-bold text-emerald-400 mb-3">${st} 단계 (${list.length}과목)</h3>
            <div class="grid gap-3 md:grid-cols-2">
              ${list.map(c => `
                <div onclick="openSyllabus(this.dataset.code)" data-code="${esc(c.base_code)}" class="cursor-pointer rounded-xl bg-slate-950 border border-slate-800 hover:border-emerald-500 p-3.5">
                  <div class="flex justify-between items-start gap-2">
                    <span class="text-sm font-bold text-white">${esc(c.course_name)}</span>
                    <span class="text-[10px] px-2 py-0.5 rounded-full border ${tierColor(c.tier)}">${esc(c.tier)}</span>
                  </div>
                  <div class="mt-1 text-xs text-slate-400">${esc(c.department)} · ${esc(c.grade || '-')}학년 · [${esc(c.skill_cat)}] ${esc(c.skill_name)}</div>
                  <p class="mt-1.5 text-xs text-slate-300">${esc(c.rationale || '')}</p>
                  ${typeof c.stage_reason === 'string' && c.stage_reason ? `<p class="mt-1 text-xs text-slate-400">배치 근거 · ${esc(c.stage_reason)}</p>` : ''}
                  ${c.caution ? `<p class="mt-1 text-xs text-amber-300">${esc(c.caution)}</p>` : ''}
                </div>
              `).join('') || '<div class="text-xs text-slate-500">해당 단계 과목 없음</div>'}
            </div>
          </div>`;
      }).join('') + `</div>`;
    }
  }

  el.innerHTML = html;
}

function renderGraph() {
  const svg = d3.select('#graphSvg');
  svg.selectAll('*').remove();

  const mines = STATE.mines || [];
  const emptyEl = document.getElementById('graphEmpty');
  if (mines.length === 0) {
    emptyEl.classList.remove('hidden');
    return;
  }
  emptyEl.classList.add('hidden');

  const container = document.getElementById('graphView');
  const width = container.clientWidth || 900;
  const height = container.clientHeight || 600;

  const nodesMap = new Map();
  const links = [];
  const mineColors = ['#12b981', '#f59e0b', '#38bdf8', '#a78bfa', '#fb7185'];

  mines.forEach((m, idx) => {
    const color = mineColors[idx % mineColors.length];
    nodesMap.set(m.id, {
      id: m.id,
      type: 'mine',
      label: m.title,
      sub: `[${esc(m.career_goal)}]`,
      color,
      radius: 22,
      mine: m,
    });

    const allCourses = [...(m.hard_skills || []), ...(m.soft_skills || [])]
      .flatMap(skill => skill.courses || []);
    const addSkill = (sk, cat) => {
      const skillId = `skill_${sk.name.trim()}`;
      const courses = allCourses.filter(course => course.related_skills
        ? course.related_skills.includes(sk.name)
        : (sk.courses || []).includes(course));
      if (!nodesMap.has(skillId)) {
        nodesMap.set(skillId, {
          id: skillId,
          type: 'skill',
          category: cat,
          label: sk.name,
          sub: `[${cat}]`,
          color: cat === '하드스킬' ? '#34d399' : '#818cf8',
          radius: 11,
          description: sk.description || '',
          courses,
        });
      } else {
        const existing = nodesMap.get(skillId);
        const existingCodes = new Set(existing.courses.map(course => course.base_code));
        existing.courses.push(...courses.filter(course => !existingCodes.has(course.base_code)));
        existing.radius = Math.min(18, existing.radius + 3);
      }
      links.push({ source: m.id, target: skillId, color });
    };

    (m.hard_skills || []).forEach(sk => addSkill(sk, '하드스킬'));
    (m.soft_skills || []).forEach(sk => addSkill(sk, '소프트스킬'));
  });

  const nodes = Array.from(nodesMap.values());
  const g = svg.append('g');
  svg.call(d3.zoom().scaleExtent([0.4, 2.5]).on('zoom', (e) => g.attr('transform', e.transform)));

  const sim = d3.forceSimulation(nodes)
    .force('link', d3.forceLink(links).id(d => d.id).distance(125))
    .force('charge', d3.forceManyBody().strength(-380))
    .force('center', d3.forceCenter(width / 2, height / 2))
    .force('collide', d3.forceCollide().radius(d => d.radius + 26));

  const link = g.append('g').selectAll('line').data(links).join('line')
    .attr('stroke', '#334155').attr('stroke-width', 1.8).attr('stroke-opacity', 0.85);

  const node = g.append('g').selectAll('g').data(nodes).join('g')
    .style('cursor', 'pointer')
    .call(d3.drag()
      .on('start', (e, d) => { if (!e.active) sim.alphaTarget(0.3).restart(); d.fx = d.x; d.fy = d.y; })
      .on('drag', (e, d) => { d.fx = e.x; d.fy = e.y; })
      .on('end', (e, d) => { if (!e.active) sim.alphaTarget(0); d.fx = null; d.fy = null; })
    )
    .on('click', (e, d) => {
      if (d.type === 'mine') selectView(d.id);
      else showSkillPopup(d);
    });

  node.append('circle')
    .attr('r', d => d.radius)
    .attr('fill', d => d.type === 'mine' ? '#0e172a' : d.color)
    .attr('stroke', d => d.color)
    .attr('stroke-width', d => d.type === 'mine' ? 3 : 2);

  node.append('text')
    .attr('class', 'node-label')
    .attr('dy', d => d.radius + 15)
    .attr('text-anchor', 'middle')
    .attr('fill', '#f8fafc')
    .attr('font-size', d => d.type === 'mine' ? '12px' : '11px')
    .attr('font-weight', d => d.type === 'mine' ? '700' : '500')
    .text(d => d.label);

  node.append('text')
    .attr('class', 'node-label')
    .attr('dy', d => d.radius + 29)
    .attr('text-anchor', 'middle')
    .attr('fill', d => d.type === 'mine' ? d.color : '#94a3b8')
    .attr('font-size', '10px')
    .text(d => d.sub);

  sim.on('tick', () => {
    link.attr('x1', d => d.source.x).attr('y1', d => d.source.y)
        .attr('x2', d => d.target.x).attr('y2', d => d.target.y);
    node.attr('transform', d => `translate(${d.x},${d.y})`);
  });
}

function showSkillPopup(d) {
  document.getElementById('spCat').textContent = d.category;
  document.getElementById('spCat').className = `text-[10px] font-bold px-2 py-0.5 rounded-full ${
    d.category === '하드스킬' ? 'bg-emerald-950 text-emerald-400' : 'bg-indigo-950 text-indigo-300'
  }`;
  document.getElementById('spName').textContent = d.label;
  document.getElementById('spDesc').textContent = d.description || '';
  const list = document.getElementById('spCourses');
  list.innerHTML = (d.courses || []).map(c => `
    <div onclick="openSyllabus(this.dataset.code)" data-code="${esc(c.base_code)}" class="cursor-pointer rounded-xl bg-slate-950 border border-slate-800 hover:border-emerald-500 p-2.5">
      <div class="text-xs font-bold text-white">${esc(c.course_name)}</div>
      <div class="text-[11px] text-slate-400 mt-0.5">${esc(c.department)} · ${esc(c.tier)} · ${esc(c.stage || '')}</div>
    </div>
  `).join('') || '<div class="text-xs text-slate-500">연결된 과목이 아직 없습니다.</div>';
  document.getElementById('skillPopup').classList.remove('hidden');
}

function renderJobBar() {
  const bar = document.getElementById('liveLogBar');
  const job = STATE.job || {};
  const stage = job.phase === 'collecting_jobs' ? 0 : 1;
  const steps = [
    ['채용공고 확인', '담당업무와 요구 지식을 읽어요'],
    ['과목 탐색·검토', '다른 분야와 연결하고 수업 근거를 확인해요'],
    ['추천 완성', '난이도별 로드맵을 보여드려요']
  ];
  document.getElementById('recommendationSteps').innerHTML = steps.map(([title, detail], index) => {
    const done = index < stage;
    const active = index === stage;
    const color = done ? 'border-emerald-800 bg-emerald-950/40' :
      active ? 'border-emerald-400 bg-slate-800' : 'border-slate-800 bg-slate-900';
    return `<li class="rounded-xl border p-3 ${color}" ${active ? 'aria-current="step"' : ''}>
      <div class="text-xs font-semibold ${active ? 'text-emerald-300' : 'text-slate-300'}">
        <span class="${active && !job.error ? 'animate-pulse' : ''}">${done ? '✓' : active ? '●' : '○'}</span> ${title}
      </div><p class="mt-1 text-xs text-slate-400">${detail}</p>
    </li>`;
  }).join('');
  document.getElementById('sendBtn').disabled = !!job.running || !STATE.profile_configured;

  if (job.running || job.error) {
    bar.classList.remove('hidden');
    const sec = job.elapsed_sec != null ? ` (${Math.floor(job.elapsed_sec)}초 경과)` : '';
    document.getElementById('liveLogTitle').textContent = job.error
      ? `오류: ${job.error}`
      : `${stage === 0 ? '채용공고에서 담당업무를 확인하고 있어요' : '진로와 연결되는 과목을 검토하고 있어요'}${sec}`;
    const pre = document.getElementById('liveLogPre');
    pre.textContent = (job.logs || []).join('\n');
    pre.scrollTop = pre.scrollHeight;
  } else {
    bar.classList.add('hidden');
  }
}

async function handleSend() {
  const input = document.getElementById('planInput');
  const text = input.value.trim();
  if (!STATE.profile_configured) { openProfileModal(); return; }
  if (!text || STATE.job.running) return;
  input.value = '';

  const res = await fetch('/api/mines', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ prompt: text })
  });
  if (!res.ok) return alert((await res.json()).detail);
  const data = await res.json();
  CURRENT_VIEW = data.mine.id;
  await fetchState();
}

async function retryMine(id) {
  const res = await fetch(`/api/mines/${id}/retry`, { method: 'POST' });
  if (!res.ok) return alert((await res.json()).detail);
  await fetchState();
}

async function deleteMine(id) {
  await fetch(`/api/mines/${id}`, { method: 'DELETE' });
  if (CURRENT_VIEW === id) CURRENT_VIEW = 'graph';
  await fetchState();
}

async function loadDemo() {
  await fetch('/api/demo', { method: 'POST' });
  CURRENT_VIEW = 'graph';
  await fetchState();
}

function openProfileModal() {
  const p = STATE.profile || {};
  const mSel = document.getElementById('pMain');
  const dSel = document.getElementById('pDouble');
  const configured = STATE.profile_configured;
  document.getElementById('profileTitle').textContent = configured ? '내 정보 수정' : '내 정보 입력';
  document.getElementById('profileClose').classList.toggle('hidden', !configured);
  document.getElementById('profileError').classList.add('hidden');
  mSel.innerHTML = '<option value="">본전공 선택</option>' + STATE.departments.map(d => `<option value="${esc(d)}" ${d === p.main_major ? 'selected' : ''}>${esc(d)}</option>`).join('');
  dSel.innerHTML = '<option value="">선택 안 함</option>' + STATE.departments.map(d => `<option value="${esc(d)}" ${d === p.double_major ? 'selected' : ''}>${esc(d)}</option>`).join('');
  mSel.value = configured ? (p.main_major || '') : '';
  dSel.value = configured ? (p.double_major || '') : '';
  document.getElementById('pGrade').value = configured ? (p.current_grade || '') : '';
  document.getElementById('profileModal').classList.remove('hidden');
  mSel.focus();
}

function closeProfileModal() {
  if (STATE.profile_configured) document.getElementById('profileModal').classList.add('hidden');
}

async function saveProfile() {
  const errorBox = document.getElementById('profileError');
  const button = document.getElementById('profileSave');
  button.disabled = true;
  errorBox.classList.add('hidden');
  try {
    const res = await fetch('/api/profile', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        main_major: document.getElementById('pMain').value,
        double_major: document.getElementById('pDouble').value || null,
        current_grade: document.getElementById('pGrade').value,
      }),
    });
    if (!res.ok) throw new Error((await res.json()).detail || '내 정보를 저장하지 못했습니다.');
    await fetchState();
    closeProfileModal();
    document.getElementById('planInput').focus();
  } catch (error) {
    errorBox.textContent = error.message || '내 정보를 저장하지 못했습니다.';
    errorBox.classList.remove('hidden');
  } finally {
    button.disabled = false;
  }
}

async function openSyllabus(code) {
  const res = await fetch(`/api/courses/${code}`);
  if (!res.ok) return alert((await res.json()).detail);
  const c = await res.json();
  document.getElementById('sTitle').textContent = c.course_name;
  document.getElementById('sSub').textContent = `${esc(c.department)} · ${c.base_code} · ${esc(c.credit)}학점 · ${esc(c.grade)}학년`;
  const note = document.getElementById('sNote');
  if (c.combined_notes) { note.textContent = '수강 비고: ' + c.combined_notes; note.classList.remove('hidden'); }
  else { note.classList.add('hidden'); }
  document.getElementById('sOverview').textContent = c.primary_overview || '등록된 개요가 없습니다.';
  document.getElementById('sWeekly').innerHTML = (c.primary_weekly || []).map(w =>
    `<li class="border-b border-slate-800 py-1"><strong class="text-white">${esc(w.week)}주:</strong> ${esc(w.content)}</li>`
  ).join('') || '<li class="text-slate-500">주차별 내용 미등록</li>';
  document.getElementById('sLink').href = /^https?:\/\//i.test(c.primary_url || '') ? c.primary_url : '#';
  document.getElementById('syllabusModal').classList.remove('hidden');
}

fetchState();
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
def index_page():
    return HTML_PAGE


def _find_desktop_browser() -> str | None:
    if os.name != "nt":
        return None
    candidates = [
        shutil.which("msedge.exe"),
        shutil.which("chrome.exe"),
        str(Path(os.getenv("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        str(Path(os.getenv("PROGRAMFILES", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        str(Path(os.getenv("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        str(Path(os.getenv("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        str(Path(os.getenv("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe"),
    ]
    for path in candidates:
        if path and Path(path).is_file():
            return path
    return None


def _wait_for_server(port: int, timeout: float = 15.0) -> None:
    import socket
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return
        except OSError:
            time.sleep(0.15)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("HUFS_PORT", "8765"))
    url = f"http://127.0.0.1:{port}"
    log_file = EXPORT_DIR / "app_error.log"

    def _open_app():
        _wait_for_server(port)
        browser = _find_desktop_browser()
        if browser and os.getenv("HUFS_BROWSER_MODE") != "tab":
            profile_dir = EXPORT_DIR / ".app_profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            cmd = [
                browser,
                f"--app={url}",
                f"--user-data-dir={profile_dir}",
                "--window-size=1320,860",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-features=msEdgeSidebarV2",
            ]
            launched_at = time.time()
            try:
                proc = subprocess.Popen(cmd)
                proc.wait()
                # 전용 앱 창을 사용자가 닫으면 로컬 서버도 자동 종료
                if time.time() - launched_at > 3.0:
                    os._exit(0)
                return
            except Exception:
                pass
        webbrowser.open(url)

    threading.Thread(target=_open_app, daemon=True).start()
    try:
        uvicorn.run(app, host="127.0.0.1", port=port, log_config=None, access_log=False)
    except Exception as exc:
        log_file.write_text(f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
        raise
