DEPT_EQUIV_GROUPS: list[set[str]] = [
    {"Language & Diplomacy학부", "Language & Diplomacy전공"},
    {"Language & Trade학부", "Language & Trade전공"},
    {"경제학부", "경제학전공"},
    {"경영대학", "경영학부", "경영학전공"},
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


def has_syllabus_content(course: dict) -> bool:
    texts = [course.get("primary_overview") or "", *[
        item.get("content") or "" for item in course.get("primary_weekly", [])
    ]]
    placeholders = {"", "tba", "tbd", "추후공지", "추후안내", "미정", "-"}
    return any("".join(text.lower().split()).strip(".") not in placeholders for text in texts)


def course_tier(main_major: str | None, double_major: str | None, department: str) -> str:
    if is_same_major(main_major, department):
        return "본전공"
    if is_same_major(double_major, department):
        return "이중(부)전공"
    return "타전공"
