"""Public CheeseFork data: course catalogue (SAP export) and grade histograms."""

import json
import re
from datetime import date

import aiohttp

HOME = "https://cheesefork.cf"
HISTOGRAMS = "https://michael-maltsev.github.io/technion-histograms"

_courses: dict[str, dict[str, dict]] = {}
_semesters: dict[str, dict[str, str]] | None = None


def normalize_course(number: str) -> str:
    digits = re.sub(r"\D", "", number)
    if not digits:
        raise ValueError(f"'{number}' is not a course number")
    return digits.zfill(8)


async def _get(url: str) -> str:
    async with aiohttp.ClientSession() as s, s.get(url) as r:
        if r.status != 200:
            raise LookupError(f"{url} returned {r.status}")
        return await r.text()


async def current_semester() -> str:
    """The semester CheeseFork would show now: ongoing, else the next one."""
    global _semesters
    if _semesters is None:
        html = await _get(HOME)
        block = re.search(r"var availableSemesters = (\{.*?\});", html, re.S)
        if not block:
            raise LookupError("could not read CheeseFork's semester list")
        _semesters = json.loads(block.group(1))
    today = date.today().isoformat()
    valid = {k: v for k, v in _semesters.items() if not k.endswith("_")}
    upcoming = sorted(k for k, v in valid.items() if v["end"] >= today)
    return upcoming[0] if upcoming else max(valid)


async def _catalogue(semester: str) -> dict[str, dict]:
    if semester not in _courses:
        year, sem = semester[:4], int(semester[4:])
        url = f"https://sap.cheesefork.cf/courses_{year}_{sem - 1 + 200}.min.js"
        raw = await _get(url)
        data = json.loads(raw.split("=", 1)[1].strip().rstrip(";"))
        _courses[semester] = {c["general"]["מספר מקצוע"]: c for c in data}
    return _courses[semester]


def _summary(c: dict) -> dict:
    g = c["general"]
    return {
        "course_number": g["מספר מקצוע"],
        "name": g["שם מקצוע"],
        "faculty": g.get("פקולטה"),
        "credits": g.get("נקודות"),
    }


async def search_courses(query: str, limit: int = 8) -> list[dict]:
    cat = await _catalogue(await current_semester())
    q = query.strip().lower()
    hits = [
        _summary(c)
        for num, c in cat.items()
        if q in c["general"]["שם מקצוע"].lower() or q in num
    ]
    return hits[:limit]


async def course_info(number: str, semester: str | None = None) -> dict:
    semester = semester or await current_semester()
    num = normalize_course(number)
    course = (await _catalogue(semester)).get(num)
    if not course:
        raise LookupError(f"course {num} is not offered in semester {semester}")
    g = course["general"]
    return {
        **_summary(course),
        "semester": semester,
        "prerequisites": g.get("מקצועות קדם"),
        "staff": g.get("אחראים"),
        "exam_a": g.get("מועד א"),
        "exam_b": g.get("מועד ב"),
        "syllabus": (g.get("סילבוס") or "")[:600],
        "schedule": [
            {
                "group": s.get("קבוצה"),
                "type": s.get("סוג"),
                "day": s.get("יום"),
                "time": s.get("שעה"),
                "building": s.get("בניין"),
                "room": s.get("חדר"),
                "teacher": s.get("מרצה/מתרגל"),
            }
            for s in course["schedule"]
        ],
    }


async def histograms(number: str, last_n: int = 4) -> list[dict]:
    num = normalize_course(number)
    try:
        data = json.loads(await _get(f"{HISTOGRAMS}/{num}/index.min.json"))
    except LookupError:
        raise LookupError(f"no shared grade histograms for course {num}") from None
    out = []
    for sem in sorted(data, reverse=True)[:last_n]:
        d = data[sem]
        final = d.get("Finals") or d.get("Final_A") or d.get("Exam_A") or {}
        out.append(
            {
                "semester": sem,
                "lecturer": next(
                    (p["name"] for p in d.get("Staff", []) if "אחראי" in p["title"]),
                    None,
                ),
                **{
                    k: final.get(k)
                    for k in ("students", "passPercent", "average", "median")
                },
            }
        )
    return out
