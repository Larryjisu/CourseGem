from contextlib import redirect_stdout
from functools import lru_cache
import csv
import json
import os
import pickle
import sys
from pathlib import Path
from typing import Any

# MCP stdio 통신 보호: HuggingFace/Tokenizer 로그가 stdout으로 새는 것 방지
os.environ["TOKENIZERS_PARALLELISM"] = "false"
os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

import numpy as np
from kiwipiepy import Kiwi
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from rank_bm25 import BM25Okapi

BASE_DIR = Path(__file__).resolve().parent
INDEX_DIR = BASE_DIR / "data" / "index"
EXPORT_DIR = BASE_DIR / "exports"
EMBED_MODEL_NAME = "intfloat/multilingual-e5-small"

# 서울캠퍼스 학부-전공 정규화 그룹
DEPT_EQUIV_GROUPS: list[set[str]] = [
    {"Language & Diplomacy학부", "Language & Diplomacy전공"},
    {"Language & Trade학부", "Language & Trade전공"},
    {"경제학부", "경제학전공"},
    {"국제학부", "국제학전공"},
    {"융합일본지역학부", "융합일본지역전공"},
    {"일본언어문화학부", "일본언어문화전공"},
    {"중국언어문화학부", "중국언어문화전공"},
    {"중국외교통상학부", "중국외교통상전공"},
    {"미디어커뮤니케이션학부", "광고·PR·브랜딩전공", "방송·영상·뉴미디어전공", "언론·정보전공"},
    {"프랑스어학부", "프랑스응용어문학전공", "FATI전공", "프랑스·EU전공"},
    {"KFL학부", "외국어로서의한국어교육전공", "외국어로서의한국어통번역전공"},
]


def is_same_major(selected_dept: str | None, course_dept: str) -> bool:
    if not selected_dept:
        return False
    if selected_dept == course_dept:
        return True
    return any(selected_dept in g and course_dept in g for g in DEPT_EQUIV_GROUPS)


@lru_cache(maxsize=1)
def load_metadata(index_dir=INDEX_DIR):
    with (index_dir / "courses_clean.json").open(encoding="utf-8") as source:
        return json.load(source)


class E5Encoder:
    """Run the official CPU ONNX export with E5's mean pooling."""

    def __init__(self):
        import onnxruntime as ort
        from huggingface_hub import hf_hub_download
        from huggingface_hub.errors import LocalEntryNotFoundError
        from tokenizers import Tokenizer

        def model_file(filename):
            try:
                return hf_hub_download(EMBED_MODEL_NAME, filename, local_files_only=True, token=False)
            except LocalEntryNotFoundError:
                return hf_hub_download(EMBED_MODEL_NAME, filename, token=False, etag_timeout=5)

        self.tokenizer = Tokenizer.from_file(model_file("tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(os.cpu_count() or 1, 4)
        self.session = ort.InferenceSession(
            model_file("onnx/model.onnx"), sess_options=options, providers=["CPUExecutionProvider"],
        )
        self.inputs = [item.name for item in self.session.get_inputs()]

    def encode(self, query: str) -> np.ndarray:
        tokens = self.tokenizer.encode(f"query: {query}")
        values = {
            "input_ids": tokens.ids, "attention_mask": tokens.attention_mask,
            "token_type_ids": tokens.type_ids,
        }
        inputs = {name: np.array([values[name]], dtype=np.int64) for name in self.inputs}
        hidden = self.session.run(["last_hidden_state"], inputs)[0][0]
        pooled = hidden[np.asarray(tokens.attention_mask, dtype=bool)].mean(axis=0)
        return pooled / np.linalg.norm(pooled)


class LocalCourseIndex:
    """최초 도구 호출 시 한 번만 인덱스와 E5-small 모델을 메모리에 로드."""

    def __init__(self, index_dir: Path = INDEX_DIR):
        meta = load_metadata(index_dir)
        self.courses: list[dict[str, Any]] = meta["courses"]
        self.departments: list[str] = meta["departments"]
        with open(index_dir / "bm25_tokens.pkl", "rb") as f:
            self.bm25 = BM25Okapi(pickle.load(f))
        self.kiwi = Kiwi()
        self.embed_model = None
        if os.getenv("HUFS_SEARCH_MODE", "hybrid") == "hybrid":
            try:
                self.embeddings = np.load(index_dir / "embeddings.npy")
                if self.embeddings.shape != (len(self.courses), 384):
                    raise ValueError("Course embeddings do not match the index.")
                with redirect_stdout(sys.stderr):
                    self.embed_model = E5Encoder()
            except Exception as error:
                print(f"[HUFS-MCP] E5 unavailable. Using BM25 ({type(error).__name__}).", file=sys.stderr)
        self.search_mode = "hybrid" if self.embed_model is not None else "bm25"
        print(f"[HUFS-MCP] Loaded {len(self.courses)} courses.", file=sys.stderr)

    def _tokenize(self, text: str) -> list[str]:
        return [
            t.form.lower()
            for t in self.kiwi.tokenize(text)
            if t.tag.startswith(("NN", "SL", "SH", "VV", "VA")) and len(t.form) >= 2
        ]

    def search(
        self,
        skill_query: str,
        main_major: str,
        double_major: str | None = None,
        grade_filter: str | None = None,
        tier_filter: str | None = None,
        include_ge: bool = False,
        top_k: int = 8,
        include_other_candidate: bool = False,
    ) -> list[dict[str, Any]]:
        dense_scores = None
        if self.embed_model is not None:
            with redirect_stdout(sys.stderr):
                q_vec = self.embed_model.encode(skill_query)
            dense_scores = self.embeddings @ q_vec
        q_tokens = self._tokenize(skill_query)
        bm25_scores = self.bm25.get_scores(q_tokens) if q_tokens else np.zeros(len(self.courses))

        valid_indices = []
        for i, c in enumerate(self.courses):
            if not c.get("is_active", True):
                continue
            if not include_ge and c.get("group_type", 0) != 0:
                continue
            if grade_filter and str(c.get("grade", "")).strip() != str(grade_filter).strip():
                continue

            dept = c["department"]
            if is_same_major(main_major, dept):
                tier = "본전공"
            elif double_major and is_same_major(double_major, dept):
                tier = "이중(부)전공"
            else:
                tier = "타전공"

            if tier_filter and tier != tier_filter:
                continue
            valid_indices.append((i, tier))

        if not valid_indices:
            return []

        idx_only = [i for i, _ in valid_indices]
        dense_rank = {} if dense_scores is None else {
            idx: r for r, idx in enumerate(
                sorted(idx_only, key=lambda i: dense_scores[i], reverse=True), start=1
            )
        }
        bm25_rank = {
            idx: r for r, idx in enumerate(
                sorted((i for i in idx_only if bm25_scores[i] > 0), key=lambda i: bm25_scores[i], reverse=True), start=1
            )
        }

        scored = []
        for idx, tier in valid_indices:
            c = self.courses[idx]
            if idx not in bm25_rank and idx not in dense_rank:
                continue
            rrf = (1.0 / (60 + dense_rank[idx]) if idx in dense_rank else 0.0)
            rrf += (1.0 / (60 + bm25_rank[idx]) if idx in bm25_rank else 0.0)
            # 전공 우선 + 개요 누락 과목 감점
            if c.get("group_type", 0) == 0:
                rrf *= 1.15
            if not (c.get("primary_overview") or "").strip():
                rrf *= 0.65
            scored.append((idx, tier, rrf, float(dense_scores[idx]) if dense_scores is not None else None, float(bm25_scores[idx])))

        scored.sort(key=lambda x: x[2], reverse=True)

        selected = scored[:top_k]
        if include_other_candidate and not any(row[1] == "타전공" for row in selected):
            other = next((row for row in scored if row[1] == "타전공"), None)
            if other is not None:
                selected = [*selected[:top_k - 1], other]

        results = []
        for idx, tier, rrf, d_score, b_score in selected:
            c = self.courses[idx]
            ov = (c.get("primary_overview") or "").replace("\n", " ").strip()
            results.append({
                "base_code": c["base_code"],
                "course_name": c["course_name"],
                "tier": tier,
                "department": c["department"],
                "category": c["category"],
                "grade": c.get("grade", ""),
                "credit": c.get("credit", 0),
                "combined_notes": c.get("combined_notes", ""),
                "overview_snippet": ov[:240] + ("..." if len(ov) > 240 else ""),
                "has_meaningful_weekly": c.get("has_meaningful_weekly", False),
                "scores": {"rrf": round(rrf, 5), "semantic": round(d_score, 4) if d_score is not None else None, "bm25": round(b_score, 3)},
            })
        return results


_INDEX: LocalCourseIndex | None = None


def get_index() -> LocalCourseIndex:
    global _INDEX
    if _INDEX is None:
        _INDEX = LocalCourseIndex(INDEX_DIR)
    return _INDEX


mcp = FastMCP("hufs-major-curator")
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


@mcp.tool(annotations=READ_ONLY)
def list_departments() -> dict[str, Any]:
    """한국외대 서울캠퍼스 공식 개설 학과/전공 목록(69개)을 반환합니다. 검색 전 정확한 학과명 확인에 사용하세요."""
    departments = load_metadata()["departments"]
    return {"count": len(departments), "departments": departments}


@mcp.tool(annotations=READ_ONLY)
def search_courses_by_skill(
    skill_query: str,
    main_major: str,
    double_major: str | None = None,
    grade_filter: str | None = None,
    tier_filter: str | None = None,
    include_ge: bool = False,
    top_k: int = 8,
) -> dict[str, Any]:
    """
    특정 하드 스킬 또는 소프트 스킬 키워드로 한국외대 2026-2 서울캠퍼스 과목을 검색합니다. 검색 방식은 실행 설정에 따릅니다.
    - skill_query: 구체적인 학문/역량 키워드 (예: "국제무역법 CISG 계약", "동아시아 거시경제 일본 물가 금리")
    - main_major: 학생 본전공 공식 학과명 (예: "국제통상학과")
    - double_major: 이중/부전공 공식 학과명 (없으면 None)
    - grade_filter: 특정 권장 학년 필터 ("1", "2", "3", "4" 중 선택, 전체는 None)
    - tier_filter: "본전공", "이중(부)전공", "타전공" 중 특정 영역만 검색할 때 사용
    """
    idx = get_index()
    results = idx.search(
        skill_query=skill_query,
        main_major=main_major,
        double_major=double_major,
        grade_filter=grade_filter,
        tier_filter=tier_filter,
        include_ge=include_ge,
        top_k=min(max(top_k, 1), 15),
    )
    return {"query": skill_query, "count": len(results), "courses": results}


@mcp.tool(annotations=READ_ONLY)
def search_courses_by_skills(
    skill_queries: list[str],
    main_major: str,
    double_major: str | None = None,
    include_ge: bool = False,
    top_k_per_skill: int = 5,
) -> dict[str, Any]:
    """모든 역량의 구체적인 과목 검색어를 한 번에 받아 역량별 후보를 반환합니다.

    skill_queries에는 역량마다 학문 키워드로 구성한 검색어를 하나씩 넣으세요.
    각 검색어는 개별 점수로 평가하며, 관련 타전공 과목이 있다면 결과에 포함합니다.
    """
    queries = list(dict.fromkeys(query.strip() for query in skill_queries if query.strip()))
    if not queries or len(queries) > 10:
        raise ValueError("서로 다른 검색어가 1~10개 필요합니다.")
    index = get_index()
    limit = max(1, min(top_k_per_skill, 8))
    groups = [
        {
            "query": query,
            "courses": index.search(
                skill_query=query,
                main_major=main_major,
                double_major=double_major,
                include_ge=include_ge,
                top_k=limit,
                include_other_candidate=True,
            ),
        }
        for query in queries
    ]
    return {"count": len(groups), "results": groups}


@mcp.tool(annotations=READ_ONLY)
def get_course_syllabus(base_code: str) -> dict[str, Any]:
    """
    과목 코드(base_code)의 공식 강의계획서 원문 전체(개요, 주차별 내용, 개설 분반, 수강제한 비고, 원문 URL)를 조회합니다.
    최종 로드맵에 포함할 과목은 반드시 이 도구로 원문과 난이도/선수조건을 검증하세요.
    """
    c = next((course for course in load_metadata()["courses"] if course["base_code"] == base_code), None)
    if not c:
        return {"error": f"과목 코드 '{base_code}'를 찾을 수 없습니다."}
    if not c.get("is_active", True):
        return {"error": f"과목 '{c['course_name']}'({base_code})은 현재 노출 제외 상태입니다."}
    return {
        "base_code": c["base_code"],
        "course_name": c["course_name"],
        "department": c["department"],
        "category": c["category"],
        "grade": c.get("grade", ""),
        "credit": c.get("credit", 0),
        "combined_notes": c.get("combined_notes", ""),
        "primary_overview": c.get("primary_overview", ""),
        "primary_weekly": c.get("primary_weekly", []),
        "sections": c.get("sections", []),
        "primary_url": c.get("primary_url", ""),
    }


@mcp.tool(annotations=READ_ONLY)
def get_course_syllabuses(base_codes: list[str]) -> dict[str, Any]:
    """후보 과목의 개요, 주차별 요약 길이 발췌, 수강 비고를 한 번에 조회합니다.

    검색 결과의 base_code를 최대 12개까지 전달하세요.
    화면에서 확인할 수 있도록 각 과목의 원문 URL도 반환합니다.
    """
    codes = list(dict.fromkeys(code.strip() for code in base_codes if code.strip()))
    if not 1 <= len(codes) <= 12:
        raise ValueError("과목 코드 1~12개가 필요합니다.")
    return {"count": len(codes), "syllabuses": compact_syllabuses(codes)}


def compact_syllabuses(codes: list[str]) -> list[dict[str, Any]]:
    syllabuses = []
    for code in codes:
        course = get_course_syllabus(code)
        if "error" not in course:
            course.pop("sections", None)
            course["primary_overview"] = (course.get("primary_overview") or "")[:560]
            course["primary_weekly"] = [
                {"week": entry["week"], "content": (entry.get("content") or "")[:160]}
                for entry in (course.get("primary_weekly") or [])
                if isinstance(entry, dict) and "week" in entry
            ]
        syllabuses.append(course)
    return syllabuses


@mcp.tool(annotations=READ_ONLY)
def find_courses_with_evidence(
    skill_queries: list[str],
    main_major: str,
    double_major: str | None = None,
    include_ge: bool = False,
    goal_names: list[str] | None = None,
) -> dict[str, Any]:
    """학습 목표를 한 번에 검색하고, 후보별 강의계획서 근거를 함께 반환합니다.

    skill_queries에 학습 목표별 학문 키워드를 넣으세요. 한 스킬에 학습 목표가 여러 개일 수 있습니다.
    goal_names에는 skill_queries와 같은 순서로 목표 이름을 넣으세요. 목표 ID는 1부터 시작합니다.
    results는 검색어별 후보 코드와 전공 구분, syllabuses는 중복 제거된 최대 24개 과목의 근거입니다.
    주차 내용은 검색 키워드에 관련된 발췌입니다. 반환 범위를 넘겨 추론하지 마세요.
    """
    if goal_names is not None and (
        len(goal_names) != len(skill_queries)
        or any(not name.strip() for name in goal_names)
        or len({query.strip() for query in skill_queries if query.strip()}) != len(skill_queries)
    ):
        raise ValueError("학습 목표마다 서로 다른 검색어와 목표 이름을 하나씩 입력해야 합니다.")
    groups = search_courses_by_skills(
        skill_queries, main_major, double_major, include_ge, top_k_per_skill=8,
    )["results"]
    candidate_limit = min(24, max(12, 5 * len(groups)))
    ranked_groups = []
    for group in groups:
        courses = group["courses"]
        other = next((i for i, course in enumerate(courses) if course["tier"] == "타전공"), None)
        if other is not None and other > 1:
            courses = [courses[0], courses[other], *courses[1:other], *courses[other + 1:]]
        ranked_groups.append(courses)

    selected = {}
    # Give each query a chance to contribute a distinct candidate before filling the remaining slots.
    for courses in ranked_groups:
        candidate = next((course for course in courses if course["base_code"] not in selected), None)
        if candidate:
            selected[candidate["base_code"]] = set()
    for rank in range(8):
        for courses in ranked_groups:
            if rank < len(courses) and len(selected) < candidate_limit:
                selected.setdefault(courses[rank]["base_code"], set())

    results = []
    for goal_index, group in enumerate(groups, start=1):
        query = group["query"]
        terms = set(get_index()._tokenize(query))
        courses = []
        for course in group["courses"]:
            code = course["base_code"]
            if code in selected:
                courses.append({"base_code": code, "tier": course["tier"]})
                selected[code].update(terms)
        entry = {"query": query, "courses": courses}
        if goal_names is not None:
            entry.update(goal_id=goal_index, name=goal_names[goal_index - 1].strip())
        results.append(entry)

    syllabuses = compact_syllabuses(list(selected))
    for course in syllabuses:
        terms = selected[course["base_code"]]
        weeks = course["primary_weekly"]
        best_weeks = sorted(
            enumerate(weeks),
            key=lambda pair: sum(term in pair[1]["content"].casefold() for term in terms),
            reverse=True,
        )[:4]
        course["primary_weekly"] = [week for _, week in sorted(best_weeks)]
    return {"results": results, "syllabuses": syllabuses, "search_mode": get_index().search_mode}


@mcp.tool()
def export_roadmap_csv(roadmap_items: list[dict[str, Any]], filename: str = "hufs_roadmap.csv") -> dict[str, Any]:
    """
    최종 선정한 학년별 수강 로드맵 과목 목록을 로컬 CSV 파일로 저장합니다.
    각 항목은 stage(입문/심화/실전), skill_category, skill_name, tier, base_code, course_name, department, grade, credit, rationale 키를 포함하세요.
    """
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename).name
    if not safe_name.endswith(".csv"):
        safe_name += ".csv"
    out_path = EXPORT_DIR / safe_name

    fields = ["stage", "skill_category", "skill_name", "tier", "base_code", "course_name", "department", "grade", "credit", "rationale"]
    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for item in roadmap_items:
            writer.writerow(item)

    return {"status": "saved", "path": str(out_path), "row_count": len(roadmap_items)}


@mcp.prompt()
def curate_career_roadmap(
    main_major: str,
    career_goal: str,
    double_major: str = "",
    current_grade: str = "2학년",
) -> str:
    """한국외대 서울캠퍼스 진로 기반 하드·소프트 스킬 분해 및 학년별 수강 로드맵 설계 워크플로우."""
    return f"""
당신은 한국외대 서울캠퍼스 '전공 큐레이터 에이전트'입니다.
아래 학생 정보를 바탕으로 4단계 워크플로우를 반드시 순서대로 실행해 수강 로드맵을 설계하세요.

- 본전공: {main_major}
- 이중(부)전공: {double_major or "없음"}
- 현재 학년: {current_grade}
- 희망 진로: {career_goal}

[실행 절차]
1. **직무 역량 분해 (웹서칭 활용):** 웹 검색이 가능하고 담당업무를 확인해야 하면 희망 진로 전체를 한 번만 검색하세요. 가까운 채용공고 본문을 기본 3개까지 열고, 중복·접근 불가·담당업무 누락 시 같은 검색 결과에서 보충하되 총 5개까지만 열어 보세요. 유효한 공고가 3개 모이면 멈추세요. 반복해서 확인된 업무에 우선순위를 두어 '{career_goal}'에 필요한 핵심 역량을 하드·소프트 합산 기본 3개, 최대 5개로 정의하세요. 다른 업무에 필요하거나 연결할 과목이 달라질 때만 역량을 추가하세요. 하드·소프트의 비율은 실제 업무를 따르세요.
2. **과목 검색과 근거 조회:** 직무에 필요한 준비 지식, 수행 방법, 분야 지식, 결과를 활용하는 방법을 살펴보고 직무에 맞는 학습 목표로 나누세요. 학습 목표별 검색어를 하나의 배열로 묶어 `find_courses_with_evidence`를 한 번만 호출하세요. 같은 과목은 하나만 추천하고, 목록 전체가 핵심 목표를 고르게 다루는지 확인하세요.
3. **추천 근거 확인:** 반환된 타전공 후보, 개요·주차별 발췌·수강 비고를 검토하세요. 확인할 수 있는 근거가 있는 과목만 선정하세요.
4. **난도·학년별 로드맵 작성:**
   - **① 스킬-과목 매핑 표** (하드/소프트 스킬별로 어떤 과목이 어떤 주차 내용으로 연결되는지 원문 인용)
   - **② 단계별 수강 로드맵** (입문/기초 1~2학년 → 심화/전공 2~3학년 → 실전/세미나 3~4학년 순, 학생의 현재 학년 '{current_grade}' 기준으로 앞으로 들을 순서 제안)
   - **③ 수강신청 주의사항** (타과생 제한, 1전공자 전용, 원어강의 여부 등 `combined_notes` 원문 기반 안내)
   - 웹에서 참고한 채용공고가 있으면 제목과 원문 링크를 남기세요.
   - 마지막에 사용자가 원하면 `export_roadmap_csv`로 CSV 저장을 제안하세요.
""".strip()


if __name__ == "__main__":
    mcp.run()
