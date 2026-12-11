# Technion agent: operations and how to run them

All operations are read-only. Status key: **verified** = run against the real
site; **seen** = found by clicking through the live portal but not yet automated;
**blocked** = fails today (reason given); **not built** = idea, no code.

Every session starts logged out. Before the first Moodle or SAP request:
`technion_login()` (no arguments uses the saved login; the first time, ask the student to spell their email and password and pass both) → if it returns `need_code`, ask the user for the six digit
authenticator code → `technion_submit_code(code)`. One login covers Moodle and SAP.
Never say or repeat a password. CheeseFork needs no login.

---

## Moodle (moodle26.technion.ac.il, needs login)

All data comes from Moodle's own AJAX service or the rendered page, through the
logged-in browser. The host changes every academic year: override with `MOODLE_URL`.

All operations found: upcoming deadlines, enrolled courses, course announcements,
single event/assignment details, Moodle gradebook per course, course files and
sections, forum posts beyond announcements, calendar export, recordings (Panopto).

### Top 5

1. **Upcoming deadlines** — `moodle_upcoming_deadlines(days=14)` — **verified**
   - Calls `core_calendar_get_action_events_by_timesort` for now → now + days.
   - Returns title, course, due time, link. Say the due date in plain words.
   - Empty list means nothing due in that window, not an error.
2. **List my courses** — `moodle_list_courses()` — **verified**
   - Calls `core_course_get_enrolled_courses_by_timeline_classification`
     (`inprogress`). Returns id, name, link.
   - Use first whenever the user names a course: map their words to the `id`.
3. **Course announcements** — `moodle_course_announcements(course_id)` — **verified**
   - Opens the course page, picks the forum named like announcements/news
     (הודעות, חדשות), else the first forum, and reads its page text.
   - "(עדיין לא פורסמו הודעות)" means the forum has no posts yet.
4. **Assignment / event details** — **not built**
   - Plan: take the `url` from an upcoming deadline, open it in the session,
     return the description and submission status from `#region-main`.
5. **Course grades in Moodle** — **not built**
   - Plan: `gradereport_user_get_grade_items` via the same AJAX call, or read
     `/grade/report/user/index.php?id=<course_id>`. Many courses grade outside
     Moodle, so an empty gradebook is normal.

---

## SAP student portal (portalex.technion.ac.il, needs login + visible Chrome)

SAP NetWeaver Portal with the student pages inside nested iframes (not a Fiori
launchpad). Entry: `https://portalex.technion.ac.il/irj/portal/external`.
The server **drops headless browsers**, so the agent runs a visible Chrome window.

Navigation: top tab **Campus** → inner menu (right to left): Students (registered),
My Home, Degree completion, Registration, Student services, Students,
Online Course Catalog, Student-worker timesheets. Apps are tiles; clicking one
opens it inside the portal.

All operations found: **Students** row — My courses and course deregistration,
My grades, Degree requirements tracking, Course catalog and registration.
**Student services** — my requests and certificates, update personal details,
degree completion, request course replacement, request to add courses, graduation
check. **Timesheets** (student workers). Anything that registers, deregisters,
submits or edits is out of scope (read-only).

The tools in `tools.py` named `sap_*` still target a Fiori launchpad and will not
work on this portal until rewritten to the steps below.

### Top 5

1. **My registered courses** — Campus → Students → "הקורסים שלי וביטול רישום לקורס"
   — **seen (opens and lists this semester's courses)**
   - Tab "מקצועות": course name, number, credit points, status (e.g. final
     registration). Each row has a delete icon: **never click it**.
   - Read the rows; report names, numbers, credits.
2. **My exams** — same app, second tab "בחינות" — **seen (tab exists, not read)**
   - Gives exam dates for the registered courses. Cross-check with CheeseFork
     `course_info` (`exam_a`, `exam_b`).
3. **Degree requirements tracking** — Students row → "מעקב דרישות התואר שלי"
   — **seen (not opened yet)**
   - Expected: credits earned versus required per category. Verify before relying.
4. **My grades** — Students row → "הציונים שלי" — **blocked**
   - Fails on this account with "could not load the SAP UI5 component" (reproduced
     twice in a normal Chrome, so it is a portal-side problem, not automation).
   - Fall back to `grades.technion.ac.il` (separate site, redirects to login);
     its grade sheet has not been mapped.
5. **Course catalog lookup** — Online Course Catalog / `sap_course_details`
   — **seen**
   - Prefer CheeseFork for course facts (faster, no login). Use the SAP page only
     for official details CheeseFork lacks. URL scheme (from CheeseFork):
     `…/ovv/?sap-language=HE#/details/<year>/<200+sem-1>/SM/<8-digit course>`.

---

## CheeseFork (cheesefork.cf, public, no login)

Data: semester catalogue exported from SAP at
`https://sap.cheesefork.cf/courses_<year>_<200+sem-1>.min.js`; grade statistics from
`https://michael-maltsev.github.io/technion-histograms/<8-digit course>/index.min.json`.
Course numbers are 8 digits; pass spoken numbers as digits, zero padding is added.

All operations found: course search, course details, schedule and groups, exam
dates, grade statistics by semester, lecturers by semester, student reviews, other
semesters' catalogues.

### Top 5

1. **Find a course** — `find_course(query)` — **verified**
   - Matches part of the Hebrew name or the number in the current semester.
   - Returns up to 8 hits; ask the user which one if several fit.
2. **Course details** — `course_info(course_number)` — **verified**
   - Prerequisites, staff, credits, faculty, short syllabus, full group schedule
     (day, time, building, room, teacher).
3. **Exam dates** — part of `course_info` — **verified**
   - `exam_a`, `exam_b` (dd-mm-yyyy). Say dates in words. Missing means not set yet.
4. **Past grade statistics** — `course_grade_stats(course_number)` — **verified**
   - Last four semesters: students, pass percent, average, median, lecturer.
   - Only exists for courses whose students shared histograms. "No shared grade
     histograms" is the answer for the rest.
5. **Compare lecturers over time** — derived from #4 — **verified data, no tool**
   - Group the same output by `lecturer` and compare averages. Report it as
     information only; averages differ by semester difficulty.
   - Student reviews are **not available**: CheeseFork keeps them behind a login.

---

# Tool reference (what each function tool can do)

All tools live in `src/technion/tools.py` and are registered on the agent through
`TECHNION_TOOLS` (imported in `src/agent.py`). Each wraps a module in
`src/technion/`; line numbers are the `def` line. Errors reach the model as
`ToolError` with a short message (`not logged in`, `unknown name`, `no such course`).

**Read-only guarantee:** no tool registers, deregisters, submits, edits or sends
anything on Moodle, SAP or CheeseFork. The only write anywhere is
`technion_login` saving the login to a local file on this machine.

## Login (module `auth.py`, `creds.py`)

| Tool (tools.py line) | Signature | What it does | Status |
|---|---|---|---|
| `technion_login` (:15) | `(email: str \| None = None, password: str \| None = None) -> dict` | With no arguments, uses the saved login. With both, saves them as the single "default" login in `~/.technion-agent/credentials.json` (plain text, owner-only) and logs in. Opens Moodle's "Technion Account" sign-in and types them. Returns `{"status": "logged_in"}`, `{"status": "need_code"}`, or `{"status": "need_approval", "number": "NN"}`. | **verified** (need_code path) |
| `technion_submit_code` (:37) | `(code: str) -> dict` | Types the six digit code, waits for Microsoft's answer. Returns `logged_in`, or `need_code` with `error` if rejected. Codes expire in about 30 seconds: enter promptly. | **verified** |
| `technion_finish_approval` (:50) | `() -> dict` | For accounts that use "approve on phone, tap this number": waits up to 60 s for the approval, then returns `logged_in`. | **untested** (the tested account uses codes) |

Notes: there is one saved login per machine (no per-person names). A spoken
password passes through speech-to-text, the model and session logs. Sessions are
never saved to disk; the browser closes when the agent session ends (`agent.py`
shutdown callback). One login covers Moodle and SAP.

## Moodle (module `moodle.py`)

| Tool | Signature | Returns | Status |
|---|---|---|---|
| `moodle_upcoming_deadlines` (:59) | `(days: int = 14) -> list[dict]` | up to 30 events: `title`, `course`, `due` (e.g. "Tuesday 15/12 23:59"), `url` | **verified** |
| `moodle_list_courses` (:72) | `() -> list[dict]` | in-progress courses: `id`, `name`, `url` | **verified** |
| `moodle_course_announcements` (:81) | `(course_id: int) -> str` | first 2500 characters of the announcements forum page | **verified** |

Moodle was verified with the earlier headless browser; the agent now uses a visible
Chrome (needed for SAP), so re-run these once after the next login.

## SAP (module `sap.py`) — **all five currently broken**

They were written for a Fiori launchpad. This portal is SAP NetWeaver with nested
frames, so every one of these fails (`no SAP app matches`, or a timeout waiting
for tiles). They need rewriting to the navigation in the SAP section above before
use.

| Tool | Signature | Intended | Real status |
|---|---|---|---|
| `sap_grades` (:94) | `() -> str` | grades | **blocked**: the portal's "My grades" app errors for this account |
| `sap_schedule` (:103) | `() -> str` | registered courses and schedule | rewrite to "My courses" app (opens fine) |
| `sap_list_apps` (:112) | `() -> list[str]` | list portal tiles | rewrite: tiles are inside frames under Campus |
| `sap_read_app` (:121) | `(keyword: str) -> str` | open a tile by title, read text | rewrite as above |
| `sap_course_details` (:137) | `(course_number: str) -> str` | SAP course page for this semester | unverified URL scheme (taken from CheeseFork's links) |

## CheeseFork (module `cheesefork.py`, no login)

| Tool | Signature | Returns | Status |
|---|---|---|---|
| `find_course` (:152) | `(query: str) -> list[dict]` | up to 8 matches in the current semester: `course_number`, `name`, `faculty`, `credits` | **verified** |
| `course_info` (:165) | `(course_number: str) -> dict` | summary plus `semester`, `prerequisites`, `staff`, `exam_a`, `exam_b`, `syllabus` (600 chars), `schedule[]` (`group`, `type`, `day`, `time`, `building`, `room`, `teacher`) | **verified** |
| `course_grade_stats` (:178) | `(course_number: str) -> list[dict]` | last 4 semesters: `semester`, `lecturer`, `students`, `passPercent`, `average`, `median` | **verified** |

Limits: current semester only (the module function takes a `semester` argument,
the tool does not expose it); histograms exist only for courses students shared;
student reviews are not public.

## Files, setup and known gaps

- Code: `auth.py` (Microsoft login), `browser.py` (one in-memory Chrome per agent
  session, visible window; `TECHNION_HEADLESS=1` forces headless, which SAP rejects),
  `creds.py`, `config.py` (`MOODLE_URL`, `SAP_URL`, `TECHNION_CREDS_FILE`).
- Needs: Google Chrome installed, `playwright` (in `pyproject.toml`), Python 3.13
  (the project forbids 3.15, which is what `uv` picks by default here).
- Saved login: the agent asks for it on first use; or add one by hand with
  `uv run --python 3.13 python -m technion.creds add default <email>` in a normal terminal.
- Not done: SAP tool rewrite, Moodle assignment details and gradebook, a
  `grades.technion.ac.il` tool, the `Dockerfile` (no Chrome, so cloud deploy
  won't work), the simulation scenario run (needs `lk cloud auth`).
