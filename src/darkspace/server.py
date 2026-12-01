"""MCP tools for D2L Brightspace."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from darkspace.auth import Session, refresh_session
from darkspace.client import Brightspace, BrightspaceError, Config, utc_iso
from darkspace.documents import UnsupportedDocument, html_to_text, to_text
from darkspace.lti import NavLink, find_links, is_lti_url, read_tool_page
from darkspace.passkey import load_passkey

COURSE_OFFERING_TYPE_ID = 3
LINK_TOPIC_TYPE = 3
MAX_FILE_BYTES = 30 * 1024 * 1024
DEFAULT_MAX_CHARS = 40_000
MAX_SYLLABUS_ATTEMPTS = 4
TEXT_CACHE_SECONDS = 600
TEXT_CACHE_SIZE = 16

SYLLABUS_TITLE = re.compile(r"syllab", re.IGNORECASE)
COURSE_INFO_TITLE = re.compile(
    r"course\s+(outline|information|info|overview|policies|policy)", re.IGNORECASE
)

SUBMISSION_STATUS = {0: "unsubmitted", 1: "submitted", 2: "draft", 3: "published"}
ENTITY_KIND = {
    "D2L.LE.Dropbox.Dropbox": "assignment",
    "D2L.LE.Quizzing.Quiz": "quiz",
    "D2L.LE.Discussions.Topic": "discussion",
    "D2L.LE.Content.ContentObject.TopicCO": "content",
    "D2L.LE.Grades.GradeObject": "grade",
}

mcp = MCPServer(
    name="darkspace",
    instructions=(
        "Read data from D2L Brightspace for the signed-in user. "
        "Call list_courses first: course_id in the other tools is the OrgUnit Id it returns. "
        "Use get_syllabus for the syllabus of a course, and read_topic for the text "
        "of other course files. Dates are UTC ISO 8601."
    ),
)

READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)

_client: Brightspace | None = None


def client() -> Brightspace:
    global _client
    if _client is None:
        config = Config.from_env()
        refresh = None
        if not config.token and not config.cookies:
            session = Session.load(config.base_url)
            if session is None and load_passkey() is None:
                raise BrightspaceError(
                    "No credentials. Run `darkspace login` or `darkspace passkey import`, "
                    "or set BRIGHTSPACE_TOKEN or BRIGHTSPACE_COOKIE."
                )
            config = replace(config, cookies=session.cookies if session else {})
            refresh = partial(refresh_session, config.base_url)
        _client = Brightspace(config, refresh=refresh)
    return _client


def rich_text(value: Any) -> str | None:
    """Return plain text from a Valence RichText object or a string."""
    if not value:
        return None
    if isinstance(value, str):
        text = html_to_text(value) if "<" in value else value
    else:
        text = value.get("Text") or ""
        if not text.strip() and value.get("Html"):
            text = html_to_text(value["Html"])
    return text.strip() or None


def compact(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if v is not None and v != []}


def absolute_url(url: str | None) -> str | None:
    if not url or "://" in url:
        return url
    return client().config.base_url + "/" + url.lstrip("/")


async def _my_courses(include_inactive: bool) -> list[dict[str, Any]]:
    bs = client()
    params: dict[str, Any] = {"orgUnitTypeId": COURSE_OFFERING_TYPE_ID}
    if not include_inactive:
        params["isActive"] = "true"
    return await bs.paged(await bs.lp("enrollments/myenrollments/"), params)


@mcp.tool(annotations=READ)
async def whoami() -> dict[str, Any]:
    """Show the Brightspace user that the credentials belong to."""
    bs = client()
    me = await bs.get(await bs.lp("users/whoami"))
    return compact(
        {
            "id": me.get("Identifier"),
            "name": f"{me.get('FirstName', '')} {me.get('LastName', '')}".strip(),
            "unique_name": me.get("UniqueName"),
            "pronouns": me.get("Pronouns"),
        }
    )


@mcp.tool(annotations=READ)
async def list_courses(include_inactive: bool = False) -> list[dict[str, Any]]:
    """List the courses the user is enrolled in.

    Set include_inactive to also get past or inactive courses.
    """
    courses = []
    for item in await _my_courses(include_inactive):
        unit, access = item.get("OrgUnit", {}), item.get("Access", {})
        courses.append(
            compact(
                {
                    "course_id": unit.get("Id"),
                    "name": unit.get("Name"),
                    "code": unit.get("Code"),
                    "role": access.get("ClasslistRoleName"),
                    "is_active": access.get("IsActive"),
                    "can_access": access.get("CanAccess"),
                    "start_date": access.get("StartDate"),
                    "end_date": access.get("EndDate"),
                    "last_accessed": access.get("LastAccessed"),
                    "url": absolute_url(unit.get("HomeUrl")),
                }
            )
        )
    return courses


@mcp.tool(annotations=READ)
async def get_announcements(
    course_id: int, since: str | None = None, limit: int = 20
) -> list[dict[str, Any]]:
    """Get the announcements (news items) of a course, newest first.

    since: optional UTC ISO 8601 date-time. Only items after it are returned.
    """
    bs = client()
    params = {}
    if since:
        try:
            moment = datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError as exc:
            raise BrightspaceError(f"since is not an ISO 8601 date-time: {since}") from exc
        params["since"] = utc_iso(moment if moment.tzinfo else moment.replace(tzinfo=UTC))
    items = await bs.get(await bs.le(f"{course_id}/news/"), params)
    items.sort(key=lambda n: n.get("StartDate") or n.get("CreatedDate") or "", reverse=True)
    return [
        compact(
            {
                "id": n.get("Id"),
                "title": n.get("Title"),
                "date": n.get("StartDate") or n.get("CreatedDate"),
                "pinned": n.get("IsPinned") or None,
                "body": rich_text(n.get("Body")),
                "attachments": [a.get("FileName") for a in n.get("Attachments") or []],
            }
        )
        for n in items[:limit]
    ]


def _toc_topic(topic: dict[str, Any]) -> dict[str, Any]:
    return compact(
        {
            "topic_id": topic.get("TopicId"),
            "title": topic.get("Title"),
            "type": topic.get("TypeIdentifier"),
            "url": absolute_url(topic.get("Url")),
            "unread": topic.get("Unread") or None,
            "start_date": topic.get("StartDateTime"),
            "end_date": topic.get("EndDateTime"),
        }
    )


def _toc_module(module: dict[str, Any]) -> dict[str, Any]:
    return compact(
        {
            "module_id": module.get("ModuleId"),
            "title": module.get("Title"),
            "topics": [_toc_topic(t) for t in module.get("Topics") or []],
            "modules": [_toc_module(m) for m in module.get("Modules") or []],
        }
    )


@mcp.tool(annotations=READ)
async def get_course_content(course_id: int) -> list[dict[str, Any]]:
    """Get the table of contents of a course: modules with their topics.

    Use read_topic, get_topic or download_topic_file with a topic_id from the result.
    """
    bs = client()
    toc = await bs.get(await bs.le(f"{course_id}/content/toc"))
    return [_toc_module(m) for m in toc.get("Modules") or []]


@mcp.tool(annotations=READ)
async def get_topic(course_id: int, topic_id: int) -> dict[str, Any]:
    """Get the details of one content topic, including its description and due date."""
    bs = client()
    topic = await bs.get(await bs.le(f"{course_id}/content/topics/{topic_id}"))
    return compact(
        {
            "topic_id": topic.get("Id"),
            "title": topic.get("Title"),
            "topic_type": topic.get("TopicType"),
            "url": absolute_url(topic.get("Url")),
            "description": rich_text(topic.get("Description")),
            "start_date": topic.get("StartDate"),
            "end_date": topic.get("EndDate"),
            "due_date": topic.get("DueDate"),
            "parent_module_id": topic.get("ParentModuleId"),
            "is_external": topic.get("OpenAsExternalResource") or None,
        }
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
async def download_topic_file(
    course_id: int, topic_id: int, directory: str | None = None
) -> dict[str, Any]:
    """Download the file of a content topic to the local disk and return its path.

    directory: optional target folder. The default is BRIGHTSPACE_DOWNLOAD_DIR
    or ~/Downloads/darkspace.
    """
    bs = client()
    target = Path(directory).expanduser() if directory else bs.config.download_dir
    path = await bs.download(
        await bs.le(f"{course_id}/content/topics/{topic_id}/file"),
        target,
        fallback_name=f"topic-{topic_id}",
    )
    return {"path": str(path), "size_bytes": path.stat().st_size}


def _check_paging(offset: int, max_chars: int) -> None:
    if offset < 0:
        raise BrightspaceError("offset must be 0 or more.")
    if not 1_000 <= max_chars <= 200_000:
        raise BrightspaceError("max_chars must be from 1000 to 200000.")


_text_cache: dict[str, tuple[float, str, dict[str, Any]]] = {}


async def _cached_text(
    key: str, produce: Callable[[], Awaitable[tuple[str, dict[str, Any]]]]
) -> tuple[str, dict[str, Any]]:
    """Keep converted text for a short time, so that the next parts do not fetch it again."""
    now = time.monotonic()
    for old in [k for k, (at, _, _) in _text_cache.items() if now - at > TEXT_CACHE_SECONDS]:
        del _text_cache[old]
    if key not in _text_cache:
        text, meta = await produce()
        while len(_text_cache) >= TEXT_CACHE_SIZE:
            del _text_cache[next(iter(_text_cache))]
        _text_cache[key] = (now, text, meta)
    _, text, meta = _text_cache[key]
    return text, meta


def _text_part(text: str, offset: int, max_chars: int) -> dict[str, Any]:
    part = text[offset : offset + max_chars]
    end = offset + len(part)
    return compact(
        {
            "text": part,
            "total_chars": len(text),
            "next_offset": end if end < len(text) else None,
        }
    )


async def _file_text(url: str) -> tuple[str, dict[str, Any]]:
    async def produce() -> tuple[str, dict[str, Any]]:
        fetched = await client().fetch(url, MAX_FILE_BYTES)
        try:
            text = await asyncio.to_thread(
                to_text, fetched.content, fetched.content_type, fetched.filename
            )
        except UnsupportedDocument as exc:
            raise BrightspaceError(f"{exc} Use download_topic_file to get the file.") from exc
        if not text:
            raise BrightspaceError(
                "The file has no text. It can be a scanned PDF or an image. "
                "Use download_topic_file to get the file."
            )
        return text, compact({"file_name": fetched.filename or None})

    return await _cached_text(url, produce)


async def _tool_text(url: str) -> tuple[str, dict[str, Any]]:
    async def produce() -> tuple[str, dict[str, Any]]:
        bs = client()
        page = await read_tool_page(bs.config.base_url, bs.cookies, url)
        return page.text, {"tool_url": page.url}

    return await _cached_text(url, produce)


@mcp.tool(annotations=READ)
async def read_topic(
    course_id: int, topic_id: int, offset: int = 0, max_chars: int = DEFAULT_MAX_CHARS
) -> dict[str, Any]:
    """Read the text of a content topic: HTML pages, PDF, Word (.docx), PowerPoint (.pptx)
    and text files.

    Long text comes in parts. If the result has next_offset, call again with
    offset=next_offset. For a link to another site, the result has the URL and no text.
    """
    _check_paging(offset, max_chars)
    bs = client()
    topic = await bs.get(await bs.le(f"{course_id}/content/topics/{topic_id}"))
    url = absolute_url(topic.get("Url"))
    result = compact(
        {
            "topic_id": topic.get("Id"),
            "title": topic.get("Title"),
            "url": url,
            "description": rich_text(topic.get("Description")) if offset == 0 else None,
        }
    )
    if topic.get("TopicType") == LINK_TOPIC_TYPE:
        if not is_lti_url(url, bs.config.base_url):
            result["note"] = "This topic is a link to another site. darkspace cannot read it."
            return result
        text, meta = await _tool_text(url)
    else:
        text, meta = await _file_text(await bs.le(f"{course_id}/content/topics/{topic_id}/file"))
    result.update(meta)
    result.update(_text_part(text, offset, max_chars))
    return result


def _syllabus_candidates(
    modules: list[dict[str, Any]], path: tuple[str, ...] = (), inherited: int = 0
) -> list[dict[str, Any]]:
    """Return the topics that can be the syllabus, best match first."""
    found = []
    for module in modules:
        title = module.get("Title") or ""
        module_score = max(
            inherited,
            4 if SYLLABUS_TITLE.search(title) else 1 if COURSE_INFO_TITLE.search(title) else 0,
        )
        for topic in module.get("Topics") or []:
            topic_title = topic.get("Title") or ""
            score = max(
                module_score,
                6 if SYLLABUS_TITLE.search(topic_title) else 0,
                2 if COURSE_INFO_TITLE.search(topic_title) else 0,
            )
            if score:
                is_file = str(topic.get("TypeIdentifier", "")).lower() == "file"
                found.append(
                    {
                        "score": score + is_file,
                        "is_file": is_file,
                        "topic_id": topic.get("TopicId"),
                        "title": topic_title,
                        "module": " / ".join((*path, title)),
                        "type": topic.get("TypeIdentifier"),
                        "url": absolute_url(topic.get("Url")),
                    }
                )
        found += _syllabus_candidates(module.get("Modules") or [], (*path, title), module_score)
    found.sort(key=lambda c: -c["score"])
    return found


def _candidate_summary(candidate: dict[str, Any]) -> dict[str, Any]:
    return compact({k: candidate.get(k) for k in ("topic_id", "title", "module", "type")})


async def _course_overview(course_id: int) -> dict[str, Any]:
    bs = client()
    try:
        return await bs.get(await bs.le(f"{course_id}/overview"))
    except BrightspaceError:
        return {}


async def _navbar_links(course_id: int, strict: bool) -> list[NavLink]:
    bs = client()
    if not bs.cookies:
        if strict:
            raise BrightspaceError("Reading the navigation bar needs a login session.")
        return []
    try:
        html = await bs.get_html(f"/d2l/home/{course_id}")
    except BrightspaceError:
        if strict:
            raise
        return []
    return find_links(html, bs.config.base_url, SYLLABUS_TITLE)


SyllabusSource = Literal["auto", "content", "navbar", "overview"]


@mcp.tool(annotations=READ)
async def get_syllabus(
    course_id: int,
    source: SyllabusSource = "auto",
    offset: int = 0,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    """Find the syllabus of a course and return its text.

    darkspace looks in these sources:
    - content: topics and modules with a title such as "Syllabus" or "Course information".
      It reads files (HTML, PDF, Word, PowerPoint) and LTI tool links.
    - navbar: the "Syllabus" link in the course navigation bar. This is usually
      Simple Syllabus. darkspace opens it in a headless browser, which takes some seconds.
    - overview: the file attached to the course overview.
    With source="auto", darkspace reads the best match: a content file named "Syllabus",
    then the navbar link, then the other matches. The result lists the other sources;
    to read one, call again with that source, or use read_topic for a content topic.

    Long text comes in parts. If the result has next_offset, call get_syllabus again with
    the same arguments and offset=next_offset.
    """
    _check_paging(offset, max_chars)
    bs = client()
    use = {"content", "navbar", "overview"} if source == "auto" else {source}
    toc, overview, navbar = await asyncio.gather(
        bs.get(await bs.le(f"{course_id}/content/toc")),
        _course_overview(course_id),
        _navbar_links(course_id, strict=source == "navbar"),
    )
    candidates = _syllabus_candidates(toc.get("Modules") or [])
    lti_topics = [
        c for c in candidates if not c["is_file"] and is_lti_url(c["url"], bs.config.base_url)
    ]
    files = [c for c in candidates if c["is_file"]]

    attempts: list[tuple[dict[str, Any], partial[Awaitable[tuple[str, dict[str, Any]]]]]] = []

    def add_topics(items: list[dict[str, Any]]) -> None:
        for c in items:
            if c["is_file"]:
                url = f"{course_id}/content/topics/{c['topic_id']}/file"
                attempts.append((c, partial(_le_file_text, url)))
            else:
                attempts.append((c, partial(_tool_text, c["url"])))

    if "content" in use:
        add_topics([c for c in files if c["score"] >= 6])
    if "navbar" in use:
        for link in [link for link in navbar if link.is_lti][:1]:
            label = {"source": "navbar", "title": link.text, "url": link.url}
            attempts.append((label, partial(_tool_text, link.url)))
    if "content" in use:
        add_topics([c for c in lti_topics if c["score"] >= 6])
    if "overview" in use and overview.get("HasAttachment"):
        label = {"source": "overview", "title": "Course overview attachment"}
        attempts.append((label, partial(_le_file_text, f"{course_id}/overview/attachment")))
    if "content" in use:
        add_topics([c for c in files if c["score"] < 6])
        add_topics([c for c in lti_topics if c["score"] < 6])
    if source == "overview" and not attempts:
        raise BrightspaceError("The course overview of this course has no file.")
    if source == "navbar" and not attempts:
        raise BrightspaceError("The navigation bar of this course has no syllabus link.")

    first_page = offset == 0
    result: dict[str, Any] = {
        "course_id": course_id,
        "overview": rich_text(overview.get("Description")) if first_page else None,
    }
    skipped = []
    used = None
    browser_failed = False
    for label, read in attempts[:MAX_SYLLABUS_ATTEMPTS]:
        uses_browser = read.func is _tool_text
        if uses_browser and browser_failed:
            continue
        try:
            text, meta = await read()
        except BrightspaceError as exc:
            browser_failed = browser_failed or uses_browser
            skipped.append({"title": label["title"], "reason": str(exc)})
            continue
        used = label
        result.update(found=True, source=label.get("source", "content"))
        result.update(_candidate_summary(label) if "topic_id" in label else {})
        result.update(title=label["title"], url=label.get("url"))
        result.update(meta)
        result.update(_text_part(text, offset, max_chars))
        break
    else:
        link = next((c for c in candidates if not c["is_file"]), None)
        result["found"] = False
        result["note"] = (
            "No readable syllabus found. Use get_course_content to see the modules, "
            "then read_topic to read a topic."
        )
        if link:
            result["note"] += f" A link named {link['title']!r} goes to {link['url']}."

    if first_page:
        chosen = used.get("topic_id") if used else None
        result["other_candidates"] = [
            _candidate_summary(c) for c in candidates if c["topic_id"] != chosen
        ][:10]
        result["navbar_links"] = [
            {"text": link.text, "url": link.url}
            for link in navbar
            if not (used and used.get("url") == link.url)
        ]
        result["skipped"] = skipped
    return compact(result)


async def _le_file_text(path: str) -> tuple[str, dict[str, Any]]:
    bs = client()
    return await _file_text(await bs.le(path))


async def _my_submission(course_id: int, folder_id: int) -> dict[str, Any]:
    bs = client()
    try:
        entries = await bs.get(
            await bs.le(f"{course_id}/dropbox/folders/{folder_id}/submissions/mysubmissions/")
        )
    except BrightspaceError as exc:
        return {"error": str(exc)}
    if not entries:
        return {"status": "unsubmitted"}
    entry = entries[0]
    submissions = entry.get("Submissions") or []
    feedback = entry.get("Feedback") or {}
    dates = [s["SubmissionDate"] for s in submissions if s.get("SubmissionDate")]
    return compact(
        {
            "status": SUBMISSION_STATUS.get(entry.get("Status"), entry.get("Status")),
            "submission_count": len(submissions),
            "last_submitted": max(dates, default=None),
            "files": [f.get("FileName") for s in submissions for f in s.get("Files") or []],
            "score": feedback.get("Score"),
            "graded_symbol": feedback.get("GradedSymbol"),
            "is_graded": feedback.get("IsGraded"),
            "feedback": rich_text(feedback.get("Feedback")),
        }
    )


@mcp.tool(annotations=READ)
async def list_assignments(
    course_id: int, include_submissions: bool = True
) -> list[dict[str, Any]]:
    """List the assignments (dropbox folders) of a course with due dates and instructions.

    With include_submissions, each item also has the user's own submission status and feedback.
    """
    bs = client()
    folders = await bs.get(await bs.le(f"{course_id}/dropbox/folders/"))
    results = []
    for f in folders:
        availability = f.get("Availability") or {}
        assessment = f.get("Assessment") or {}
        results.append(
            compact(
                {
                    "assignment_id": f.get("Id"),
                    "name": f.get("Name"),
                    "due_date": f.get("DueDate"),
                    "start_date": availability.get("StartDate"),
                    "end_date": availability.get("EndDate"),
                    "out_of": assessment.get("ScoreDenominator"),
                    "instructions": rich_text(f.get("CustomInstructions")),
                    "attachments": [a.get("FileName") for a in f.get("Attachments") or []],
                    "links": [
                        compact({"name": link.get("LinkName"), "url": link.get("Href")})
                        for link in f.get("LinkAttachments") or []
                    ],
                }
            )
        )
    if include_submissions and results:
        submissions = await asyncio.gather(
            *(_my_submission(course_id, r["assignment_id"]) for r in results)
        )
        for result, submission in zip(results, submissions, strict=True):
            result["submission"] = submission
    results.sort(key=lambda r: r.get("due_date") or "9999")
    return results


@mcp.tool(annotations=READ)
async def get_grades(course_id: int) -> dict[str, Any]:
    """Get the user's released grades in a course and the final grade if released."""
    bs = client()
    values, final = await asyncio.gather(
        bs.get(await bs.le(f"{course_id}/grades/values/myGradeValues/")),
        bs.get(await bs.le(f"{course_id}/grades/final/values/myGradeValue")),
        return_exceptions=True,
    )
    if isinstance(values, BaseException):
        raise values

    def grade(value: dict[str, Any]) -> dict[str, Any]:
        return compact(
            {
                "name": value.get("GradeObjectName"),
                "grade_item_id": value.get("GradeObjectIdentifier"),
                "type": value.get("GradeObjectTypeName"),
                "displayed": value.get("DisplayedGrade"),
                "points": value.get("PointsNumerator"),
                "points_out_of": value.get("PointsDenominator"),
                "weighted": value.get("WeightedNumerator"),
                "weighted_out_of": value.get("WeightedDenominator"),
                "comments": rich_text(value.get("Comments")),
                "last_modified": value.get("LastModified"),
            }
        )

    return compact(
        {
            "items": [grade(v) for v in values or []],
            "final": grade(final) if isinstance(final, dict) and final else None,
        }
    )


@mcp.tool(annotations=READ)
async def get_upcoming(
    days: int = 14, days_back: int = 0, course_ids: list[int] | None = None
) -> list[dict[str, Any]]:
    """Get calendar events (due dates, quizzes, course events) across courses, sorted by start.

    days: how many days ahead to look. days_back: how many days in the past to include.
    course_ids: optional. The default is all active courses.
    Items that teachers did not put on the calendar do not show here; use
    list_assignments or list_quizzes for one course.
    """
    bs = client()
    if not course_ids:
        course_ids = [c["OrgUnit"]["Id"] for c in await _my_courses(include_inactive=False)]
    if not course_ids:
        return []
    now = datetime.now(UTC)
    url = await bs.le("calendar/events/myEvents/")
    batches = [course_ids[i : i + 100] for i in range(0, len(course_ids), 100)]
    pages = await asyncio.gather(
        *(
            bs.object_list(
                url,
                {
                    "orgUnitIdsCSV": ",".join(map(str, batch)),
                    "startDateTime": utc_iso(now - timedelta(days=days_back)),
                    "endDateTime": utc_iso(now + timedelta(days=days)),
                },
            )
            for batch in batches
        )
    )
    events = []
    for e in (e for page in pages for e in page):
        entity = e.get("AssociatedEntity") or {}
        entity_type = entity.get("AssociatedEntityType")
        events.append(
            compact(
                {
                    "title": e.get("Title"),
                    "kind": ENTITY_KIND.get(entity_type, entity_type or "event"),
                    "course_id": e.get("OrgUnitId"),
                    "course": e.get("OrgUnitName"),
                    "course_code": e.get("OrgUnitCode"),
                    "start": e.get("StartDateTime"),
                    "end": e.get("EndDateTime"),
                    "all_day": e.get("IsAllDayEvent") or None,
                    "entity_id": entity.get("AssociatedEntityId"),
                    "location": e.get("LocationName"),
                    "description": rich_text(e.get("Description")),
                    "url": absolute_url(e.get("CalendarEventViewUrl") or entity.get("Link")),
                }
            )
        )
    events.sort(key=lambda ev: ev.get("start") or "")
    return events


@mcp.tool(annotations=READ)
async def list_quizzes(course_id: int) -> list[dict[str, Any]]:
    """List the quizzes of a course with availability, due date, attempts and time limit."""
    bs = client()
    quizzes = await bs.object_list(await bs.le(f"{course_id}/quizzes/"))
    results = []
    for q in quizzes:
        attempts = q.get("AttemptsAllowed") or {}
        limit = q.get("SubmissionTimeLimit") or {}
        results.append(
            compact(
                {
                    "quiz_id": q.get("QuizId"),
                    "name": q.get("Name"),
                    "is_active": q.get("IsActive"),
                    "start_date": q.get("StartDate"),
                    "end_date": q.get("EndDate"),
                    "due_date": q.get("DueDate"),
                    "attempts_allowed": "unlimited"
                    if attempts.get("IsUnlimited")
                    else attempts.get("NumberOfAttemptsAllowed"),
                    "time_limit_minutes": limit.get("TimeLimitValue")
                    if limit.get("IsEnforced")
                    else None,
                    "description": rich_text((q.get("Description") or {}).get("Text")),
                    "instructions": rich_text((q.get("Instructions") or {}).get("Text")),
                }
            )
        )
    results.sort(key=lambda r: r.get("due_date") or r.get("end_date") or "9999")
    return results


@mcp.tool(annotations=READ)
async def list_discussions(course_id: int) -> list[dict[str, Any]]:
    """List the discussion forums of a course and the topics in each forum."""
    bs = client()
    forums_url = await bs.le(f"{course_id}/discussions/forums/")
    forums = await bs.get(forums_url)
    topic_lists = await asyncio.gather(
        *(bs.get(f"{forums_url}{f['ForumId']}/topics/") for f in forums),
        return_exceptions=True,
    )
    results = []
    for forum, topics in zip(forums, topic_lists, strict=True):
        results.append(
            compact(
                {
                    "forum_id": forum.get("ForumId"),
                    "name": forum.get("Name"),
                    "description": rich_text(forum.get("Description")),
                    "is_locked": forum.get("IsLocked") or None,
                    "topics_error": str(topics) if isinstance(topics, BaseException) else None,
                    "topics": []
                    if isinstance(topics, BaseException)
                    else [
                        compact(
                            {
                                "topic_id": t.get("TopicId"),
                                "name": t.get("Name"),
                                "description": rich_text(t.get("Description")),
                                "due_date": t.get("DueDate"),
                                "start_date": t.get("StartDate"),
                                "end_date": t.get("EndDate"),
                                "is_locked": t.get("IsLocked") or None,
                            }
                        )
                        for t in topics
                    ],
                }
            )
        )
    return results


@mcp.tool(annotations=READ)
async def get_discussion_posts(
    course_id: int, forum_id: int, topic_id: int, limit: int = 50
) -> list[dict[str, Any]]:
    """Get the posts of a discussion topic, oldest first."""
    bs = client()
    posts = await bs.get(
        await bs.le(f"{course_id}/discussions/forums/{forum_id}/topics/{topic_id}/posts/")
    )
    posts = [p for p in posts if not p.get("IsDeleted")]
    posts.sort(key=lambda p: p.get("DatePosted") or "")
    return [
        compact(
            {
                "post_id": p.get("PostId"),
                "thread_id": p.get("ThreadId"),
                "parent_post_id": p.get("ParentPostId"),
                "author": None if p.get("IsAnonymous") else p.get("PostingUserDisplayName"),
                "subject": p.get("Subject"),
                "date": p.get("DatePosted"),
                "message": rich_text(p.get("Message")),
                "is_read": p.get("IsRead"),
            }
        )
        for p in posts[:limit]
    ]


@mcp.tool(annotations=READ, structured_output=False)
async def api_get(path: str, params: dict[str, str] | None = None) -> Any:
    """Send a raw GET request to any Valence API route and return the JSON.

    Use this when no other tool fits. The path must start with /d2l/api/.
    Write {lp} or {le} in the path to insert the API version,
    for example /d2l/api/le/{le}/123456/grades/.
    Reference: https://docs.valence.desire2learn.com/reference.html
    """
    if not path.startswith("/d2l/api/"):
        raise BrightspaceError("The path must start with /d2l/api/.")
    bs = client()
    if "{lp}" in path:
        path = path.replace("{lp}", await bs.version("lp"))
    if "{le}" in path:
        path = path.replace("{le}", await bs.version("le"))
    return await bs.get(path, params)
