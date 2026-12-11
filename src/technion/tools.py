"""LiveKit function tools for the Technion agent (read-only)."""

from livekit.agents import ToolError, function_tool

from . import auth, cheesefork, creds, moodle, sap
from .browser import NotLoggedInError


def _wrap(err: Exception) -> ToolError:
    if isinstance(err, NotLoggedInError | LookupError | ValueError | PermissionError):
        return ToolError(str(err))
    return ToolError(f"{type(err).__name__}: {err}")


@function_tool
async def technion_login(name: str | None = None) -> dict:
    """Log the user into Technion Moodle and SAP with their saved Microsoft account.

    Call this when another tool says the user is not logged in. If the result is
    need_code, ask the user for the six digit code from their authenticator app and
    pass it to technion_submit_code. If it is need_approval, tell the user to approve
    the sign-in on their phone and enter the number shown, then call
    technion_finish_approval.

    Args:
        name: The user's first name as saved in the credentials file. Optional if only one person is saved.
    """
    try:
        return await auth.start_login(name)
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def technion_save_login(name: str, email: str, password: str) -> str:
    """Save a person's Microsoft login on this machine so they can be logged in later.

    Only use when the user explicitly asks to save or update their login. Never say
    or repeat the password back, and never include it in a spoken reply.

    Args:
        name: The person's first name, used to find the login later.
        email: Their Technion Microsoft email address.
        password: Their Microsoft password, exactly as given.
    """
    try:
        creds.add(name.strip(), email.strip(), password)
    except Exception as e:
        raise ToolError(f"Could not save the login ({type(e).__name__}).") from None
    return f"Saved the login for {name.strip()}."


@function_tool
async def technion_submit_code(code: str) -> dict:
    """Finish the Technion login by entering the user's authenticator code.

    Args:
        code: The six digit verification code the user read out, as digits.
    """
    try:
        return await auth.submit_code(code)
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def technion_finish_approval() -> dict:
    """Finish the Technion login once the user approved it on their phone."""
    try:
        return await auth.finish_approval()
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def moodle_upcoming_deadlines(days: int = 14) -> list[dict]:
    """List the user's upcoming Moodle assignments, quizzes and deadlines.

    Args:
        days: How many days ahead to look.
    """
    try:
        return await moodle.upcoming(days)
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def moodle_list_courses() -> list[dict]:
    """List the Moodle courses the user is currently enrolled in, with their ids."""
    try:
        return await moodle.courses()
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def moodle_course_announcements(course_id: int) -> str:
    """Read the recent announcements of a Moodle course.

    Args:
        course_id: Moodle course id from moodle_list_courses.
    """
    try:
        return await moodle.announcements(course_id)
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def sap_grades() -> str:
    """Read the user's grades from the SAP student portal."""
    try:
        return await sap.read_app(["ציונים", "Grades", "גיליון"])
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def sap_schedule() -> str:
    """Read the user's registered courses and weekly schedule from SAP."""
    try:
        return await sap.read_app(["מערכת שעות", "Schedule", "רישום", "Registration"])
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def sap_list_apps() -> list[str]:
    """List every app available in the user's SAP portal."""
    try:
        return await sap.list_apps()
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def sap_read_app(keyword: str) -> str:
    """Open a SAP portal app by (part of) its title and read what it shows.

    Use for anything beyond grades and schedule, such as exams or tuition.
    Read-only: never submits anything.

    Args:
        keyword: Part of the app's title, in Hebrew or English.
    """
    try:
        return await sap.read_app([keyword])
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def sap_course_details(course_number: str) -> str:
    """Read a course's official SAP page for the current semester.

    Args:
        course_number: The Technion course number, e.g. 234117.
    """
    try:
        semester = await cheesefork.current_semester()
        num = cheesefork.normalize_course(course_number)
        return await sap.course_page(num, semester)
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def find_course(query: str) -> list[dict]:
    """Search the course catalogue by name or number.

    Args:
        query: Part of a course name (Hebrew) or a course number.
    """
    try:
        return await cheesefork.search_courses(query)
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def course_info(course_number: str) -> dict:
    """Course details from CheeseFork: lecturers, prerequisites, exam dates, schedule.

    Args:
        course_number: The Technion course number, e.g. 234117.
    """
    try:
        return await cheesefork.course_info(course_number)
    except Exception as e:
        raise _wrap(e) from e


@function_tool
async def course_grade_stats(course_number: str) -> list[dict]:
    """Past final-grade statistics for a course (average, median, pass rate).

    Args:
        course_number: The Technion course number, e.g. 234117.
    """
    try:
        return await cheesefork.histograms(course_number)
    except Exception as e:
        raise _wrap(e) from e


TECHNION_TOOLS = [
    technion_save_login,
    technion_login,
    technion_submit_code,
    technion_finish_approval,
    moodle_upcoming_deadlines,
    moodle_list_courses,
    moodle_course_announcements,
    sap_grades,
    sap_schedule,
    sap_list_apps,
    sap_read_app,
    sap_course_details,
    find_course,
    course_info,
    course_grade_stats,
]
