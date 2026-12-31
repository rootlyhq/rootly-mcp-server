"""Incident tool registration for Rootly MCP server."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from html import unescape
from typing import Annotated, Any, Literal, cast, get_args

from mcp.types import ToolAnnotations
from pydantic import AliasChoices, Field

from ..smart_utils import SolutionExtractor, TextSimilarityAnalyzer

logger = logging.getLogger(__name__)

JsonDict = dict[str, Any]
MakeAuthenticatedRequest = Callable[..., Awaitable[Any]]
StripHeavyNestedData = Callable[[JsonDict], JsonDict]
GenerateRecommendation = Callable[[JsonDict], str]

# Every retrospective in a list carries its whole document and the API enforces
# no ceiling: page[size]=1000 returns about 1.1 million tokens. The page size is
# the only lever, and this is the only place it exists.
RETROSPECTIVE_PAGE_SIZE_DEFAULT = 5
RETROSPECTIVE_PAGE_SIZE_MAX = 10
# Mean document length across a live page of 100.
RETROSPECTIVE_MEAN_DOCUMENT_CHARS = 7_500
# A retrospective's Timeline is a minute-by-minute event log: a median 33% of
# the document across a live page of 25, and the part an agent browsing a list
# least needs. Dropping it from list results is both cheaper and safer than
# cutting the end, which took the Impact, 5 Whys and corrective actions with it
# -- the conclusions are always last. `get_incident_retrospective` returns the
# document whole, Timeline included.
# Only these count as the Timeline. A substring test removed "Timeline and
# Impact" whole, taking the Impact findings with it -- the opposite of the
# point. The asymmetry is deliberate: failing to recognise a Timeline costs
# tokens, removing the wrong section costs the answer, so an unrecognised
# heading is left in place.
RETROSPECTIVE_TIMELINE_TITLES = frozenset(
    {"timeline", "incident timeline", "timeline of events", "event timeline"}
)
# Boundaries come from the opening tag's prefix alone. Pairing `<hN>` with `</hN>` made
# the title's length decide whether a heading counted: unbounded, an unmatched
# tag rescanned the rest of the document once per tag (4,000 of them took
# 1.35s); bounded, a heading carrying more than the bound in markup stopped
# being recognised and the section under it was swallowed by a Timeline above.
# Matching opens only is linear and sees every heading, whatever it contains.
#
# h1-h6, not h1-h3, so a deeper heading still ends a section. IGNORECASE
# because HTML tag names are, and pasted content carries `<H2>`.
_RETROSPECTIVE_HEADING_OPEN = re.compile(r"<h([1-6])\b", re.IGNORECASE)
# How far past an opening tag to look for the title. Only recognition depends
# on this -- a heading whose text starts beyond it is still a boundary, it just
# will not be read as the Timeline.
RETROSPECTIVE_HEADING_MAX_CHARS = 300


def _heading_title(content: str, start: int) -> str:
    """The text of the heading whose tag begins at *start*.

    Walks past the tag's attributes to the closing `>`, then reads a bounded
    window of text. Everything here is bounded, so a tag that is never closed
    costs a fixed amount rather than a scan of the rest of the document.
    """
    window = content[start : start + RETROSPECTIVE_HEADING_MAX_CHARS]
    tag_end = window.find(">")
    if tag_end == -1:
        return ""
    window = window[tag_end + 1 :]
    window = re.split(r"</h[1-6]\s*>", window, maxsplit=1, flags=re.IGNORECASE)[0]
    return re.sub(r"<[^>]*>", "", unescape(window)).strip()


def _is_timeline_heading(title: str) -> bool:
    """Whether a heading names the Timeline, ignoring emoji and punctuation."""
    normalized = re.sub(r"[^a-z ]", " ", title.lower())
    return " ".join(normalized.split()) in RETROSPECTIVE_TIMELINE_TITLES


def _comment_spans(content: str) -> list[tuple[int, int]]:
    """Where HTML comments sit, so a heading inside one is not a boundary.

    A commented-out `<h2>Timeline</h2>` would otherwise start a removal that
    swallows everything after it.

    Scanned with `find` rather than a regex: `<!--.*?-->` rescans the rest of
    the document for every unterminated `<!--`, which is the same quadratic
    shape the heading pattern had. This walks each character once.
    """
    spans: list[tuple[int, int]] = []
    cursor = 0
    while (start := content.find("<!--", cursor)) != -1:
        end = content.find("-->", start + 4)
        if end == -1:
            spans.append((start, len(content)))
            break
        spans.append((start, end + 3))
        # Past the opener either way: an edit that let `end` sit behind `start`
        # would otherwise rescan the same comment forever on a document a
        # caller controls.
        cursor = max(end + 3, start + 4)
    return spans


def _drop_timeline_sections(content: str) -> tuple[str, int]:
    """Remove any Timeline section, returning the content and chars removed.

    Best effort: a document with no headings, or a template that names the
    section something else, comes back untouched and the size cap below still
    applies.
    """
    # Both sequences run left to right, so one walk over each decides which
    # headings sit inside a comment. Testing every span per heading was
    # headings x comments: 8,000 of each took 1.7s.
    commented = _comment_spans(content)
    span_index = 0
    headings: list[tuple[int, int, str]] = []
    for match in _RETROSPECTIVE_HEADING_OPEN.finditer(content):
        position = match.start()
        while span_index < len(commented) and commented[span_index][1] <= position:
            span_index += 1
        if span_index < len(commented) and commented[span_index][0] <= position:
            continue
        headings.append((position, int(match.group(1)), _heading_title(content, position)))
    if not headings:
        return content, 0

    spans = []
    for index, (start, level, title) in enumerate(headings):
        if not _is_timeline_heading(title):
            continue
        # A Timeline that heads each event with a deeper heading ends at the
        # next one at its own level or above, not at its first event.
        end = len(content)
        for next_start, next_level, _ in headings[index + 1 :]:
            if next_level <= level:
                end = next_start
                break
        spans.append((start, end))
    if not spans:
        return content, 0

    # Overlapping spans would double-count. In practice they are always nested
    # rather than partial -- a Timeline starting inside another span must be
    # deeper than it, so whatever ends the outer span ends the inner one too --
    # which means no input can tell this branch apart from leaving it out. It
    # stays because the slicing below walks forward and would duplicate content
    # if that ever stopped holding, and no test can cover it.
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    kept, cursor = [], 0
    for start, end in merged:
        kept.append(content[cursor:start])
        cursor = end
    kept.append(content[cursor:])
    trimmed = "".join(kept)
    return trimmed, len(content) - len(trimmed)


# The page cap bounds how many documents come back, not how large each one is,
# so one long retrospective can still swamp the budget the cap protects. Live
# published documents run to 43,712 characters (median 11,931), well past the
# mean above -- a full page of those is about 110k tokens. Each document is
# truncated to this many characters, with the cut marked on the record; the
# whole document is one `get_incident_retrospective` call away.
RETROSPECTIVE_CONTENT_MAX_CHARS = 12_000
INCIDENT_SEARCH_FIELDS = (
    "id,title,summary,status,created_at,updated_at,url,started_at,retrospective_progress_status"
)
INCIDENT_LIST_FIELDS = (
    "id,sequential_id,title,summary,status,severity,created_at,updated_at,url,"
    "started_at,resolved_at,retrospective_progress_status"
)
INCIDENT_REFERENCE_FIELDS = "id,sequential_id"
# Every sort GET /v1/incidents accepts. Models ask for "-started_at" to get the
# latest incidents, which created/updated alone rejected (ROOTLY-MCP-5).
IncidentSort = Literal[
    "created_at",
    "-created_at",
    "updated_at",
    "-updated_at",
    "started_at",
    "-started_at",
    "in_triage_at",
    "-in_triage_at",
    "mitigated_at",
    "-mitigated_at",
    "resolved_at",
    "-resolved_at",
]
INCIDENT_SORT_DESCRIPTION = (
    "Sort order for incidents; a leading '-' sorts newest first. Supported values: "
    + ", ".join(get_args(IncidentSort))
)
INCIDENT_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
INCIDENT_SEQUENTIAL_REF_RE = re.compile(r"^(?:#|INC-)?(\d+)$", re.IGNORECASE)


ADJUSTMENTS_KEY = "argument_adjustments"


class _ArgumentClamp:
    """Moves numeric arguments into range instead of refusing the call.

    These bounds used to be pydantic constraints, which turned an answerable
    request into a failure: asking for 20 results when the ceiling is 10 got a
    validation error rather than 10 results. The ceiling stays in each argument
    description so callers still see it, and every adjustment is reported on the
    result so nobody is left believing they received more than they did.
    """

    def __init__(self) -> None:
        self.notes: list[str] = []

    def __call__(
        self,
        name: str,
        value: int,
        *,
        minimum: int | None = None,
        maximum: int | None = None,
    ) -> int:
        used = value
        if minimum is not None and used < minimum:
            used = minimum
        if maximum is not None and used > maximum:
            used = maximum
        if used != value:
            self.notes.append(
                f"{name}={value} is outside the supported range; used {used} instead."
            )
        return used

    def apply(self, result: JsonDict) -> JsonDict:
        """Record the adjustments, leaving an unadjusted call's result untouched."""
        if self.notes:
            result[ADJUSTMENTS_KEY] = self.notes
        return result


def _team_key(value: str) -> str:
    """Compare team names and slugs ignoring case and -/_/space separators."""
    return " ".join(re.split(r"[\s_-]+", value.lower())).strip()


def _split_csv_values(value: str) -> list[str]:
    """Split comma-separated values into a normalized list."""
    return [part.strip() for part in value.split(",") if part.strip()]


def _normalize_optional_text(value: str | None) -> str | None:
    """Normalize optional text inputs by trimming whitespace and empty values."""
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def _extract_incident_severity(severity_value: Any) -> str | None:
    """Normalize severity values from Rootly API responses into a compact string."""
    if severity_value is None:
        return None
    if isinstance(severity_value, str):
        return severity_value
    if isinstance(severity_value, dict):
        if severity_value.get("slug") or severity_value.get("name"):
            return cast(str | None, severity_value.get("slug") or severity_value.get("name"))
        severity_data = severity_value.get("data")
        if isinstance(severity_data, dict):
            attributes = severity_data.get("attributes") or {}
            if isinstance(attributes, dict):
                return cast(str | None, attributes.get("slug") or attributes.get("name"))
    return None


def _summarize_incident_record(incident: dict[str, Any]) -> dict[str, Any]:
    """Return a compact incident summary suitable for list/query workflows."""
    # `or {}` (not a default) so a present-but-null "attributes" doesn't crash.
    attrs = incident.get("attributes") or {}
    sequential_id = attrs.get("sequential_id")
    incident_number = f"INC-{sequential_id}" if sequential_id is not None else None

    return {
        "incident_id": incident.get("id"),
        "incident_number": incident_number,
        "title": attrs.get("title"),
        "summary": attrs.get("summary"),
        "status": attrs.get("status"),
        "severity": _extract_incident_severity(attrs.get("severity")),
        "started_at": attrs.get("started_at"),
        "resolved_at": attrs.get("resolved_at"),
        "created_at": attrs.get("created_at"),
        "updated_at": attrs.get("updated_at"),
        "retrospective_progress_status": attrs.get("retrospective_progress_status"),
        "url": attrs.get("url"),
    }


# One line per speaker turn instead of one object per word. The API passes
# through raw speech-to-text output, where every word carries its own
# confidence and start/end timestamps -- 125 bytes of JSON per spoken word,
# measured. That shape exists to drive a UI with timestamps synced to video;
# for a model reading a conversation it is 93% overhead. A 40-minute call is
# ~731 KB word-level against ~47 KB collapsed.
TRANSCRIPT_MAX_RECORDINGS_DEFAULT = 3
TRANSCRIPT_MAX_RECORDINGS = 10
TRANSCRIPT_MAX_CHARS = 40_000
# Most recordings in production have no speech at all -- Scribe joined a call
# that never happened. Asking the API for exactly as many recordings as the
# caller wants transcripts for therefore returns nothing useful most of the
# time, so read a full page and keep turning pages until enough recordings
# with speech are found. The page cap bounds the work when an incident has a
# long tail of silent recordings.
TRANSCRIPT_LIST_PAGE_SIZE = 50
TRANSCRIPT_MAX_LIST_PAGES = 5


def _collapse_transcript_segments(transcript: Any) -> list[dict[str, str]]:
    """Turn the API's per-word arrays into one text block per speaker turn."""
    if not isinstance(transcript, list):
        return []
    segments: list[dict[str, str]] = []
    for segment in transcript:
        if not isinstance(segment, dict):
            continue
        words = segment.get("words")
        if isinstance(words, list):
            text = " ".join(
                str(word.get("text", "")) for word in words if isinstance(word, dict)
            ).strip()
        else:
            # Tolerate a future shape that already returns text.
            text = str(segment.get("text") or "").strip()
        if not text:
            continue
        collapsed = {"text": text}
        speaker = segment.get("speaker")
        if speaker:
            collapsed["speaker"] = str(speaker)
        language = segment.get("language")
        if language:
            collapsed["language"] = str(language)
        segments.append(collapsed)
    return segments


def _truncate_transcript_segments(
    segments: list[dict[str, str]], *, budget: int
) -> tuple[list[dict[str, str]], bool]:
    """Keep whole speaker turns until the character budget is spent."""
    kept: list[dict[str, str]] = []
    spent = 0
    for segment in segments:
        length = len(segment["text"])
        if kept and spent + length > budget:
            return kept, True
        kept.append(segment)
        spent += length
        if spent > budget:
            # The first turn alone can exceed the budget; keep it but stop.
            return kept, len(kept) < len(segments)
    return kept, False


def _summarize_recording(recording: dict[str, Any]) -> dict[str, Any]:
    """Recording metadata worth returning, without the signed video URL.

    `video_url` is a presigned S3 link of roughly two kilobytes, mostly AWS
    credential query string, and it expires in an hour. It is dead weight in a
    transcript response.
    """
    attrs = recording.get("attributes") or {}
    return {
        "recording_id": recording.get("id"),
        "platform": attrs.get("platform"),
        "status": attrs.get("status"),
        "started_at": attrs.get("started_at"),
        "ended_at": attrs.get("ended_at"),
        "duration_minutes": attrs.get("duration_minutes"),
        "speaker_count": attrs.get("speaker_count"),
        "word_count": attrs.get("word_count"),
        "summary": attrs.get("transcript_summary"),
    }


def _extract_sequential_id(incident: dict[str, Any]) -> int | None:
    """Extract a numeric sequential incident ID from a Rootly incident record."""
    attrs = incident.get("attributes") or {}
    sequential_id = attrs.get("sequential_id")
    if sequential_id is None:
        return None
    try:
        return int(sequential_id)
    except (TypeError, ValueError):
        return None


def _augment_pagination_error(result: JsonDict, page_number: int) -> JsonDict:
    """Append deep-pagination guidance to a client error from a paged list call.

    The Rootly API rejects deep offset pagination (a large ``page[number]``) with
    a 400. When a paged list request fails with a client error on a page beyond
    the first, point the caller at filters or ``collect_incidents`` instead of
    leaving a bare 400. Advisory only — does not change the error type.
    """
    if (
        page_number > 1
        and result.get("error")
        and result.get("error_type") == "client_error"
        and isinstance(result.get("message"), str)
    ):
        result["message"] += (
            " If you were paging deep, note the API rejects large page numbers; "
            "narrow the query with filters (team, service, severity, date range) "
            "or use collect_incidents instead of a high page_number."
        )
    return result


_MAX_UPSTREAM_REASON_LENGTH = 500


def _upstream_error_detail(exc: Exception) -> tuple[int | None, str | None]:
    """The HTTP status and the API's own explanation from a failed request.

    httpx's message names only the status and URL, so a 422 reached the model
    as "Client error '422 Unprocessable Entity'" with nothing to correct. The
    API explains itself in the body, either JSON:API (`errors[].title/detail`)
    or Rails-style (`{"field": ["message"]}`).
    """
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    status = status if isinstance(status, int) else None
    if response is None:
        return status, None
    try:
        body = response.json()
    except Exception:  # nosec B110 - not JSON; the status alone is reported
        return status, None
    if not isinstance(body, dict):
        return status, None

    messages: list[str] = []
    errors = body.get("errors")
    if isinstance(errors, list):
        for error in errors:
            if not isinstance(error, dict):
                continue
            title = error.get("title")
            detail = error.get("detail")
            source = error.get("source")
            pointer = source.get("pointer") if isinstance(source, dict) else None
            parts = [str(p) for p in (title, detail) if isinstance(p, str) and p]
            if parts:
                text = ": ".join(dict.fromkeys(parts))
                messages.append(f"{text} ({pointer})" if isinstance(pointer, str) else text)
    else:
        for field, value in body.items():
            if isinstance(value, list) and all(isinstance(v, str) for v in value) and value:
                prefix = "" if field == "base" else f"{field} "
                messages.extend(f"{prefix}{v}" for v in value)

    reason = "; ".join(messages)[:_MAX_UPSTREAM_REASON_LENGTH] or None
    return status, reason


def _normalize_incident_reference(reference: str) -> tuple[str, str | int]:
    """Classify and normalize an incident reference."""
    normalized = _normalize_optional_text(reference)
    if normalized is None:
        raise ValueError("Incident reference is required")
    if INCIDENT_UUID_RE.match(normalized):
        return ("uuid", normalized)
    sequential_match = INCIDENT_SEQUENTIAL_REF_RE.match(normalized)
    if sequential_match:
        return ("sequential", int(sequential_match.group(1)))
    # A "direct" reference is interpolated into the request path
    # (/v1/incidents/{ref}), so reject anything that could redirect the target
    # (path traversal, extra segments, query/whitespace injection).
    if (
        "/" in normalized
        or "\\" in normalized
        or ".." in normalized
        or any(char.isspace() for char in normalized)
    ):
        raise ValueError(f"Invalid incident reference: {reference!r}")
    return ("direct", normalized)


# list_incident_roles() without an incident: role definitions are a short
# list, but follow pages so none is unreachable; the cap bounds a runaway.
_ROLE_DEFINITIONS_PAGE_SIZE = 100
_ROLE_DEFINITIONS_MAX_PAGES = 10


async def _resolve_incident_reference_to_uuid(
    incident_reference: str,
    make_authenticated_request: MakeAuthenticatedRequest,
) -> str:
    """Resolve supported incident references to the Rootly incident UUID."""
    reference_kind, normalized_reference = _normalize_incident_reference(incident_reference)
    if reference_kind in {"uuid", "direct"}:
        return cast(str, normalized_reference)

    target_sequential_id = cast(int, normalized_reference)

    # Resolve the human-readable incident number (the 123 in INC-123) directly
    # via the API's filter[sequential_id] rather than walking the incident list.
    # Deep pagination (a high page[number]) is rejected by the API with a 400,
    # so the previous page-scanning approach broke for accounts with enough
    # incidents to push the match onto a deep page.
    response = await make_authenticated_request(
        "GET",
        "/v1/incidents",
        params={
            "filter[sequential_id]": target_sequential_id,
            "page[size]": 1,
            "fields[incidents]": INCIDENT_REFERENCE_FIELDS,
        },
    )
    response.raise_for_status()
    response_data = response.json()
    incidents = cast(list[dict[str, Any]], response_data.get("data", []))

    for incident in incidents:
        # Guard against the filter being ignored/unsupported: only accept an
        # exact sequential_id match so we never resolve to the wrong incident.
        if _extract_sequential_id(incident) == target_sequential_id:
            incident_uuid = incident.get("id")
            if isinstance(incident_uuid, str) and incident_uuid:
                return incident_uuid
            break

    raise LookupError(f"Incident reference not found: INC-{target_sequential_id}")


def register_incident_tools(
    mcp: Any,
    make_authenticated_request: MakeAuthenticatedRequest,
    strip_heavy_nested_data: StripHeavyNestedData,
    mcp_error: Any,
    generate_recommendation: GenerateRecommendation,
    enable_write_tools: bool = True,
) -> None:
    """Register incident search and recommendation tools on the MCP server."""

    # Initialize smart analysis tools
    similarity_analyzer = TextSimilarityAnalyzer()
    solution_extractor = SolutionExtractor()

    def _reference_tool_error(action: str, exc: Exception) -> JsonDict:
        """Map an incident-reference operation failure to a consistent tool error.

        Every tool that resolves an incident reference shares this taxonomy:
        a bad/blank reference is a ``validation_error``, an unresolved
        sequential number is ``not_found``, and anything else is categorized by
        ``mcp_error``. Centralized here so the tools can't drift apart.
        """
        if isinstance(exc, ValueError):
            return cast(JsonDict, mcp_error.tool_error(f"{action}: {exc}", "validation_error"))
        if isinstance(exc, LookupError):
            # The API answered: no incident with that number is visible to
            # this token. Recorded as the 404 it is, so telemetry counts it
            # as an answer rather than a server fault.
            return cast(
                JsonDict,
                mcp_error.tool_error(
                    f"{action}: {exc}. No incident with that number is visible to this "
                    "token; do not retry it. Find the incident with search_incidents or "
                    "list_incidents and pass its id.",
                    "not_found",
                    {"upstream_status": 404},
                ),
            )
        error_type, error_message = mcp_error.categorize_error(exc)
        status, reason = _upstream_error_detail(exc)
        if reason:
            error_message = f"{error_message}\nRootly API says: {reason}"
        details = {"upstream_status": status} if status is not None else None
        return cast(
            JsonDict, mcp_error.tool_error(f"{action}: {error_message}", error_type, details)
        )

    async def _resolve_team_names_to_ids(teams: str) -> tuple[str, dict[str, str]]:
        """Resolve comma-separated team names/slugs to Rootly team IDs."""
        requested_teams = _split_csv_values(teams)
        if not requested_teams:
            return "", {}

        resolved_team_ids: list[str] = []
        resolved_team_lookup: dict[str, str] = {}
        unresolved_teams: list[str] = []
        suggestions: dict[str, list[str]] = {}

        for team in requested_teams:
            matched_id = None

            for filter_key, expected_value in (
                ("filter[slug]", team),
                ("filter[name]", team),
            ):
                response = await make_authenticated_request(
                    "GET",
                    "/v1/teams",
                    params={
                        "page[size]": 100,
                        "page[number]": 1,
                        filter_key: team,
                    },
                )
                response.raise_for_status()

                for candidate in response.json().get("data", []):
                    attrs = candidate.get("attributes", {})
                    candidate_value = (
                        attrs.get("slug") if filter_key == "filter[slug]" else attrs.get("name")
                    )
                    if (
                        isinstance(candidate_value, str)
                        and candidate_value.lower() == expected_value.lower()
                    ):
                        matched_id = str(candidate.get("id"))
                        break

                if matched_id:
                    break

            if not matched_id:
                # "storage-access-platform" for a team named "Storage Access
                # Platform": search, then accept only a separator-insensitive
                # exact match. Anything looser is offered, not chosen.
                key = _team_key(team)
                response = await make_authenticated_request(
                    "GET",
                    "/v1/teams",
                    params={"page[size]": 10, "page[number]": 1, "filter[search]": key},
                )
                response.raise_for_status()
                candidates = []
                for candidate in response.json().get("data", []):
                    attrs = candidate.get("attributes", {})
                    name, slug = attrs.get("name"), attrs.get("slug")
                    if key in (_team_key(name or ""), _team_key(slug or "")):
                        matched_id = str(candidate.get("id"))
                        break
                    if isinstance(name, str):
                        candidates.append(f"{name!r} (slug {slug!r})" if slug else repr(name))
                if not matched_id:
                    suggestions[team] = candidates[:5]

            if matched_id:
                resolved_team_ids.append(matched_id)
                resolved_team_lookup[team] = matched_id
            else:
                unresolved_teams.append(team)

        if unresolved_teams:
            hints = [
                f"Closest teams to {team!r}: {', '.join(suggestions[team])}."
                if suggestions[team]
                else f"No team name matches {team!r}."
                for team in unresolved_teams
            ]
            raise ValueError(
                "Could not resolve team names/slugs to team IDs: "
                + ", ".join(unresolved_teams)
                + ". "
                + " ".join(hints)
                + " Pass an exact team name or slug, or team_ids (list_teams lists them)."
            )

        return ",".join(dict.fromkeys(resolved_team_ids)), resolved_team_lookup

    async def _prepare_incident_query_context(
        *,
        query: str,
        teams: str,
        team_ids: str,
        service_ids: str,
        severity: str,
        status: str,
        started_after: str,
        started_before: str,
        custom_field_selected_option_ids: str,
        sort: IncidentSort,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Build shared incident query params and filter metadata for list/collect tools."""
        resolved_team_lookup: dict[str, str] = {}
        resolved_team_ids = team_ids

        if teams:
            resolved_teams_value, resolved_team_lookup = await _resolve_team_names_to_ids(teams)
            if resolved_team_ids and resolved_teams_value:
                combined_team_ids = _split_csv_values(resolved_team_ids) + _split_csv_values(
                    resolved_teams_value
                )
                resolved_team_ids = ",".join(dict.fromkeys(combined_team_ids))
            elif resolved_teams_value:
                resolved_team_ids = resolved_teams_value

        params: dict[str, Any] = {
            "fields[incidents]": INCIDENT_LIST_FIELDS,
            "include": "",
            "sort": sort,
        }

        if query:
            params["filter[search]"] = query
        if resolved_team_ids:
            params["filter[team_ids]"] = resolved_team_ids
        if service_ids:
            params["filter[service_ids]"] = service_ids
        if severity:
            params["filter[severity]"] = severity
        if status:
            params["filter[status]"] = status
        if started_after:
            params["filter[started_at][gte]"] = started_after
        if started_before:
            params["filter[started_at][lte]"] = started_before
        if custom_field_selected_option_ids:
            params["filter[custom_field_selected_option_ids]"] = custom_field_selected_option_ids

        filters = {
            "query": query,
            "teams": teams,
            "team_ids": team_ids,
            "resolved_team_ids": resolved_team_ids,
            "resolved_team_lookup": resolved_team_lookup,
            "service_ids": service_ids,
            "severity": severity,
            "status": status,
            "started_after": started_after,
            "started_before": started_before,
            "custom_field_selected_option_ids": custom_field_selected_option_ids,
            "sort": sort,
        }

        return params, filters

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def list_incidents(
        query: Annotated[
            str,
            Field(description="Optional free-text search across incident titles and summaries"),
        ] = "",
        teams: Annotated[
            str,
            Field(
                description="Comma-separated team names or slugs to filter incidents (e.g., 'Infrastructure,platform-team')"
            ),
        ] = "",
        team_ids: Annotated[
            str,
            Field(
                description="Comma-separated Rootly team IDs to filter incidents (e.g., '123,456')"
            ),
        ] = "",
        service_ids: Annotated[
            str,
            Field(
                description="Comma-separated Rootly service IDs to filter incidents (e.g., 'svc-1,svc-2')"
            ),
        ] = "",
        severity: Annotated[
            str,
            Field(description="Optional severity filter (e.g., critical, high, medium, low)"),
        ] = "",
        status: Annotated[
            str,
            Field(
                description="Optional incident status filter (e.g., started, investigating, resolved)"
            ),
        ] = "",
        started_after: Annotated[
            str,
            Field(description="Filter incidents that started at or after this ISO 8601 timestamp"),
        ] = "",
        started_before: Annotated[
            str,
            Field(description="Filter incidents that started at or before this ISO 8601 timestamp"),
        ] = "",
        custom_field_selected_option_ids: Annotated[
            str,
            Field(
                description="Comma-separated custom field option IDs for structured incident filtering"
            ),
        ] = "",
        sort: Annotated[
            IncidentSort,
            Field(description=INCIDENT_SORT_DESCRIPTION),
        ] = "-created_at",
        page_size: Annotated[
            int,
            Field(
                description="Number of incidents per page (max: 100)",
                # This tool has no separate result cap, so a caller asking to
                # limit the result set means the page size here.
                validation_alias=AliasChoices("page_size", "limit", "max_results"),
            ),
        ] = 25,
        page_number: Annotated[
            int,
            Field(description="Page number to retrieve (1-indexed)"),
        ] = 1,
    ) -> JsonDict:
        """
        🚨 List incidents with structured filters - ESSENTIAL for incident response.

        WHEN TO USE:
        • During incident response to check for related ongoing incidents
        • For shift handoffs to review recent incidents by team/service
        • For post-incident analysis to find patterns by severity/date range
        • For audit workflows requiring specific filtering criteria

        Use this when you need date-range, team, service, severity, or status filters.
        For simple text searches, prefer search_incidents instead.

        Argument caps: page_size <= 100. Values outside the bounds are clamped
        and reported, not rejected.
        """
        clamp = _ArgumentClamp()
        page_size = clamp("page_size", page_size, minimum=1, maximum=100)
        page_number = clamp("page_number", page_number, minimum=1)

        try:
            params, filters = await _prepare_incident_query_context(
                query=query,
                teams=teams,
                team_ids=team_ids,
                service_ids=service_ids,
                severity=severity,
                status=status,
                started_after=started_after,
                started_before=started_before,
                custom_field_selected_option_ids=custom_field_selected_option_ids,
                sort=sort,
            )
        except ValueError as e:
            return cast(JsonDict, mcp_error.tool_error(str(e), "validation_error"))
        except Exception as e:
            error_type, error_message = mcp_error.categorize_error(e)
            return cast(JsonDict, mcp_error.tool_error(error_message, error_type))

        params["page[size]"] = page_size
        params["page[number]"] = page_number

        try:
            response = await make_authenticated_request("GET", "/v1/incidents", params=params)
            response.raise_for_status()

            response_data = strip_heavy_nested_data(response.json())
            incidents = response_data.get("data", [])
            meta = response_data.get("meta", {})

            return clamp.apply(
                {
                    "incidents": [_summarize_incident_record(incident) for incident in incidents],
                    "returned_incidents": len(incidents),
                    "pagination": {
                        "page_size": page_size,
                        "page_number": page_number,
                        "current_page": meta.get("current_page", page_number),
                        "next_page": meta.get("next_page"),
                        "prev_page": meta.get("prev_page"),
                        "total_pages": meta.get("total_pages"),
                        "total_count": meta.get("total_count"),
                        "has_more": meta.get("next_page") is not None,
                    },
                    "filters": filters,
                }
            )
        except Exception as e:
            error_type, error_message = mcp_error.categorize_error(e)
            return _augment_pagination_error(
                cast(JsonDict, mcp_error.tool_error(error_message, error_type)),
                page_number,
            )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def collect_incidents(
        query: Annotated[
            str,
            Field(description="Optional free-text search across incident titles and summaries"),
        ] = "",
        teams: Annotated[
            str,
            Field(
                description="Comma-separated team names or slugs to filter incidents (e.g., 'Infrastructure,platform-team')"
            ),
        ] = "",
        team_ids: Annotated[
            str,
            Field(
                description="Comma-separated Rootly team IDs to filter incidents (e.g., '123,456')"
            ),
        ] = "",
        service_ids: Annotated[
            str,
            Field(
                description="Comma-separated Rootly service IDs to filter incidents (e.g., 'svc-1,svc-2')"
            ),
        ] = "",
        severity: Annotated[
            str,
            Field(description="Optional severity filter (e.g., critical, high, medium, low)"),
        ] = "",
        status: Annotated[
            str,
            Field(
                description="Optional incident status filter (e.g., started, investigating, resolved)"
            ),
        ] = "",
        started_after: Annotated[
            str,
            Field(description="Filter incidents that started at or after this ISO 8601 timestamp"),
        ] = "",
        started_before: Annotated[
            str,
            Field(description="Filter incidents that started at or before this ISO 8601 timestamp"),
        ] = "",
        custom_field_selected_option_ids: Annotated[
            str,
            Field(
                description="Comma-separated custom field option IDs for structured incident filtering"
            ),
        ] = "",
        sort: Annotated[
            IncidentSort,
            Field(description=INCIDENT_SORT_DESCRIPTION),
        ] = "-created_at",
        max_results: Annotated[
            int,
            Field(
                description="Maximum number of compact incident summaries to collect across pages (max: 100)",
                validation_alias=AliasChoices("max_results", "limit"),
            ),
        ] = 50,
        batch_size: Annotated[
            int,
            Field(
                description="Number of incidents to request per upstream page while collecting (min: 10, max: 100)",
            ),
        ] = 25,
    ) -> JsonDict:
        """
        Collect a bounded working set of incidents across multiple pages for audits and analysis.

        Use this instead of list_incidents when you want a compact batch of incidents in one
        tool call, while keeping payload size under control.

        Argument caps: max_results <= 100, batch_size between 10 and 100. Values
        outside those bounds are clamped and reported, not rejected.
        """
        clamp = _ArgumentClamp()
        max_results = clamp("max_results", max_results, minimum=1, maximum=100)
        batch_size = clamp("batch_size", batch_size, minimum=10, maximum=100)

        try:
            params, filters = await _prepare_incident_query_context(
                query=query,
                teams=teams,
                team_ids=team_ids,
                service_ids=service_ids,
                severity=severity,
                status=status,
                started_after=started_after,
                started_before=started_before,
                custom_field_selected_option_ids=custom_field_selected_option_ids,
                sort=sort,
            )
        except ValueError as e:
            return cast(JsonDict, mcp_error.tool_error(str(e), "validation_error"))
        except Exception as e:
            error_type, error_message = mcp_error.categorize_error(e)
            return cast(JsonDict, mcp_error.tool_error(error_message, error_type))

        collected_incidents: list[dict[str, Any]] = []
        page_number = 1
        pages_fetched = 0
        total_matching_count: int | None = None
        results_truncated = False

        try:
            while len(collected_incidents) < max_results:
                page_params = dict(params)
                page_params["page[size]"] = batch_size
                page_params["page[number]"] = page_number

                response = await make_authenticated_request(
                    "GET", "/v1/incidents", params=page_params
                )
                response.raise_for_status()

                response_data = strip_heavy_nested_data(response.json())
                page_incidents = response_data.get("data", [])
                meta = response_data.get("meta", {})
                pages_fetched += 1

                if total_matching_count is None:
                    total_matching_count = meta.get("total_count")

                if not page_incidents:
                    break

                remaining = max_results - len(collected_incidents)
                if len(page_incidents) > remaining:
                    results_truncated = True
                collected_incidents.extend(page_incidents[:remaining])

                next_page = meta.get("next_page")
                if next_page is None:
                    break
                if len(collected_incidents) >= max_results:
                    results_truncated = True
                    break
                page_number = next_page

            if total_matching_count is not None and total_matching_count > len(collected_incidents):
                results_truncated = True

            return clamp.apply(
                {
                    "incidents": [
                        _summarize_incident_record(incident) for incident in collected_incidents
                    ],
                    "returned_incidents": len(collected_incidents),
                    "collection": {
                        "max_results": max_results,
                        "batch_size": batch_size,
                        "pages_fetched": pages_fetched,
                        "total_matching_count": total_matching_count,
                        "results_truncated": results_truncated,
                    },
                    "filters": filters,
                }
            )
        except Exception as e:
            error_type, error_message = mcp_error.categorize_error(e)
            return cast(JsonDict, mcp_error.tool_error(error_message, error_type))

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def search_incidents(
        query: Annotated[
            str, Field(description="Search query to filter incidents by title/summary")
        ] = "",
        page_size: Annotated[int, Field(description="Number of results per page (max: 20)")] = 10,
        page_number: Annotated[
            int, Field(description="Page number to retrieve (use 0 for all pages)")
        ] = 1,
        max_results: Annotated[
            int | None,
            Field(
                description=(
                    "Maximum incidents to return. Max: 10; defaults to 5 when fetching "
                    "all pages, and to page_size when fetching a single page. For larger "
                    "result sets, paginate with page_number > 0 or use collect_incidents."
                ),
                # `limit` is the name callers reach for, and it was the single
                # most common rejected argument on this tool.
                validation_alias=AliasChoices("max_results", "limit"),
            ),
        ] = None,
    ) -> JsonDict:
        """
        Search incidents with flexible pagination control.

        Use page_number=0 to fetch all matching results across multiple pages.
        Use page_number>0 to fetch a specific page.

        max_results (also accepted as `limit`) caps how many incidents come back
        in either mode: across pages when page_number=0, and within the page
        otherwise. Left unset, a single page returns page_size incidents and
        page_number=0 stops at 5.

        Argument caps: page_size <= 20, max_results <= 10. Values outside those
        bounds are clamped and reported, not rejected.
        """
        clamp = _ArgumentClamp()
        page_size = clamp("page_size", page_size, minimum=1, maximum=20)
        page_number = clamp("page_number", page_number, minimum=0)
        # Distinguish a caller-supplied cap from the default: it governs the page
        # size on a single page, and only there when it was actually asked for.
        requested_max_results = (
            None
            if max_results is None
            else clamp("max_results", max_results, minimum=1, maximum=10)
        )
        max_results = 5 if requested_max_results is None else requested_max_results

        # Single page mode
        if page_number > 0:
            # A caller asking for at most N results should not be handed a full
            # page of page_size. This cap previously applied only when fetching
            # all pages, so `limit=5` on the default page returned page_size rows
            # and silently ignored the limit.
            effective_page_size = (
                page_size
                if requested_max_results is None
                else min(page_size, requested_max_results)
            )
            params = {
                "page[size]": effective_page_size,
                "page[number]": page_number,
                "include": "",
                "fields[incidents]": INCIDENT_SEARCH_FIELDS,
            }
            if query:
                params["filter[search]"] = query

            try:
                response = await make_authenticated_request("GET", "/v1/incidents", params=params)
                response.raise_for_status()
                return clamp.apply(strip_heavy_nested_data(response.json()))
            except Exception as e:
                error_type, error_message = mcp_error.categorize_error(e)
                return _augment_pagination_error(
                    cast(JsonDict, mcp_error.tool_error(error_message, error_type)),
                    page_number,
                )

        # Multi-page mode (page_number = 0)
        all_incidents: list[dict[str, Any]] = []
        current_page = 1
        effective_page_size = page_size  # Use requested page size (already limited to max 20)
        max_pages = 10  # Safety limit to prevent infinite loops
        page_error: str | None = None  # Set if a page fetch fails mid-scan

        try:
            while len(all_incidents) < max_results and current_page <= max_pages:
                params = {
                    "page[size]": effective_page_size,
                    "page[number]": current_page,
                    "include": "",
                    "fields[incidents]": INCIDENT_SEARCH_FIELDS,
                }
                if query:
                    params["filter[search]"] = query

                try:
                    response = await make_authenticated_request(
                        "GET", "/v1/incidents", params=params
                    )
                    response.raise_for_status()
                    response_data = response.json()

                    if "data" in response_data:
                        incidents = response_data["data"]
                        if not incidents:
                            # No more incidents available
                            break

                        # Check if we got fewer incidents than requested (last page)
                        if len(incidents) < effective_page_size:
                            all_incidents.extend(incidents)
                            break

                        all_incidents.extend(incidents)

                        # Check metadata if available
                        # `current_page` is nullable in the spec, so a present
                        # null must fall back too (a .get default would not).
                        meta = response_data.get("meta") or {}
                        current_page_meta = meta.get("current_page") or current_page
                        total_pages = meta.get("total_pages")

                        # If we have reliable metadata, use it
                        if total_pages and current_page_meta >= total_pages:
                            break

                        current_page += 1
                    else:
                        break

                except Exception as e:
                    # Re-raise authentication or critical errors for immediate handling
                    if (
                        "401" in str(e)
                        or "Unauthorized" in str(e)
                        or "authentication" in str(e).lower()
                    ):
                        error_type, error_message = mcp_error.categorize_error(e)
                        return cast(JsonDict, mcp_error.tool_error(error_message, error_type))
                    # For other errors, stop paging but flag the result as partial
                    # so callers don't mistake a truncated set for a complete one.
                    _, page_error = mcp_error.categorize_error(e)
                    break

            # Limit to max_results
            if len(all_incidents) > max_results:
                all_incidents = all_incidents[:max_results]

            return clamp.apply(
                strip_heavy_nested_data(
                    {
                        "data": all_incidents,
                        "meta": {
                            "total_fetched": len(all_incidents),
                            "max_results": max_results,
                            "query": query,
                            "pages_fetched": current_page - 1,
                            "page_size": effective_page_size,
                            # True when paging stopped early due to a page error;
                            # the result set is incomplete.
                            "partial": page_error is not None,
                            **({"error": page_error} if page_error else {}),
                        },
                    }
                )
            )
        except Exception as e:
            error_type, error_message = mcp_error.categorize_error(e)
            return cast(JsonDict, mcp_error.tool_error(error_message, error_type))

    @mcp.tool(
        name="get_incident",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def get_incident(
        incident_id: Annotated[
            str,
            Field(
                description=(
                    "Incident reference to retrieve. "
                    "Accepts: UUID, bare sequential number "
                    "(4460), #4460, or INC-4460."
                )
            ),
        ],
    ) -> JsonDict:
        """Retrieve a single incident with PIR-related fields for direct verification."""
        try:
            resolved_incident_id = await _resolve_incident_reference_to_uuid(
                incident_id, make_authenticated_request
            )
            response = await make_authenticated_request(
                "GET", f"/v1/incidents/{resolved_incident_id}"
            )
            response.raise_for_status()

            response_data = response.json()
            if isinstance(response_data.get("data"), dict):
                stripped = strip_heavy_nested_data({"data": [response_data["data"]]})
                response_data["data"] = stripped["data"][0]
            return cast(JsonDict, response_data)
        except Exception as e:
            return _reference_tool_error("Failed to retrieve incident", e)

    @mcp.tool(
        name="get_incident_retrospective",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def get_incident_retrospective(
        incident_id: Annotated[
            str,
            Field(
                description=(
                    "Incident whose retrospective to fetch. "
                    "Accepts: UUID, bare sequential number (4460), "
                    "#4460, or INC-4460."
                )
            ),
        ],
    ) -> JsonDict:
        """Fetch the written retrospective for one incident.

        Answers "what did we learn from INC-4460" in a single call. Returns the
        document's title, content and status alongside the incident it belongs
        to, and reports the incident's retrospective progress so a blank
        document is distinguishable from one nobody has started.

        The route exists only in this direction: `/post_mortems` cannot be
        filtered by incident, and the document carries no reference back to one,
        so the id has to come from the incident's own relationship. Doing that
        here keeps a caller from having to know it. Use
        `list_incident_post_mortems` to search across retrospectives instead.
        """
        try:
            resolved_incident_id = await _resolve_incident_reference_to_uuid(
                incident_id, make_authenticated_request
            )
            incident_response = await make_authenticated_request(
                "GET", f"/v1/incidents/{resolved_incident_id}"
            )
            incident_response.raise_for_status()
            incident = incident_response.json().get("data") or {}
            attributes = incident.get("attributes") or {}
            relationships = incident.get("relationships") or {}

            summary: JsonDict = {
                "incident_id": resolved_incident_id,
                "incident_number": attributes.get("sequential_id"),
                "incident_title": attributes.get("title"),
                "retrospective_progress_status": attributes.get("retrospective_progress_status"),
            }

            reference = (relationships.get("incident_post_mortem") or {}).get("data") or {}
            retrospective_id = reference.get("id")
            if not retrospective_id:
                # Not an error: sub-incidents and unstarted retrospectives carry
                # no relationship, and saying so beats a 404.
                summary["retrospective"] = None
                summary["note"] = (
                    "This incident has no retrospective. The progress status above "
                    "says how far along it is; retrospectives are created in Rootly."
                )
                return summary

            document_response = await make_authenticated_request(
                "GET", f"/v1/post_mortems/{retrospective_id}"
            )
            document_response.raise_for_status()
            document = document_response.json().get("data") or {}
            document_attributes = document.get("attributes") or {}

            summary["retrospective"] = {
                "id": retrospective_id,
                "title": document_attributes.get("title"),
                "content": document_attributes.get("content"),
                "status": document_attributes.get("status"),
                "url": document_attributes.get("url"),
                "started_at": document_attributes.get("started_at"),
                "mitigated_at": document_attributes.get("mitigated_at"),
                "resolved_at": document_attributes.get("resolved_at"),
            }
            return summary
        except Exception as e:
            return _reference_tool_error("Failed to retrieve incident retrospective", e)

    @mcp.tool(
        name="list_incident_post_mortems",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def list_incident_post_mortems(
        page_size: Annotated[
            int,
            Field(
                description=(
                    f"Retrospectives per page (default {RETROSPECTIVE_PAGE_SIZE_DEFAULT}, "
                    f"max {RETROSPECTIVE_PAGE_SIZE_MAX}). Each one carries its document "
                    "minus any Timeline, cut at a size limit if still long, so a large "
                    "page is expensive; narrow with the filters instead of raising this."
                )
            ),
        ] = RETROSPECTIVE_PAGE_SIZE_DEFAULT,
        page_number: Annotated[int, Field(description="Page number, 1-indexed")] = 1,
        status: Annotated[
            str, Field(description="Filter by status, e.g. 'published' or 'draft'")
        ] = "",
        severity: Annotated[str, Field(description="Filter by severity slug")] = "",
        team_ids: Annotated[str, Field(description="Comma-separated team IDs")] = "",
        service_ids: Annotated[str, Field(description="Comma-separated service IDs")] = "",
        created_after: Annotated[
            str, Field(description="Only retrospectives created at or after this ISO date")
        ] = "",
        created_before: Annotated[
            str, Field(description="Only retrospectives created at or before this ISO date")
        ] = "",
        sort: Annotated[
            str, Field(description="Sort order, e.g. '-created_at' for newest first")
        ] = "-created_at",
    ) -> JsonDict:
        """Browse retrospectives across incidents.

        Answers "the last five retrospectives", "published ones for this team
        since June", or "how many are still draft". Each result carries the
        document's analysis -- summary, causes, impact, actions. A recognised
        Timeline is dropped and the record says so with `timeline_omitted`,
        because a minute-by-minute log is a third of a document and rarely what
        a browse is after. What remains is still capped, and a record cut that
        way carries `content_truncated` with its real `content_chars`. Use
        `get_incident_retrospective` for one document whole, Timeline included
        and nothing cut.

        Filtering happens upstream for status, severity, team, service and
        dates. Free-text search is not offered here because the API's search
        matches titles only, and titles are generated from the incident name --
        it cannot find a retrospective by what it says. Use
        `get_incident_retrospective` when the incident is already known.
        """
        try:
            requested_page_size = page_size
            page_size = max(1, min(page_size, RETROSPECTIVE_PAGE_SIZE_MAX))
            params: dict[str, Any] = {
                "page[size]": page_size,
                "page[number]": max(1, page_number),
                "sort": sort,
            }
            if status:
                params["filter[status]"] = status
            if severity:
                params["filter[severity]"] = severity
            # Joined, not a list: a list becomes a repeated query key, which
            # this endpoint matches nothing against. One id worked either way,
            # which is how it went unnoticed.
            if team_ids:
                params["filter[team_ids]"] = ",".join(_split_csv_values(team_ids))
            if service_ids:
                params["filter[service_ids]"] = ",".join(_split_csv_values(service_ids))
            if created_after:
                params["filter[created_at][gte]"] = created_after
            if created_before:
                params["filter[created_at][lte]"] = created_before

            response = await make_authenticated_request("GET", "/v1/post_mortems", params=params)
            response.raise_for_status()
            payload = response.json()

            retrospectives = []
            truncated_count = 0
            timeline_count = 0
            for record in payload.get("data") or []:
                attributes = record.get("attributes") or {}
                content = attributes.get("content")
                entry: JsonDict = {
                    "id": record.get("id"),
                    "incident_id": attributes.get("incident_id"),
                    "title": attributes.get("title"),
                    "status": attributes.get("status"),
                    "content": content,
                    "url": attributes.get("url"),
                    "created_at": attributes.get("created_at"),
                    "published_at": attributes.get("published_at"),
                    "resolved_at": attributes.get("resolved_at"),
                }
                if isinstance(content, str):
                    body, dropped = _drop_timeline_sections(content)
                    if dropped:
                        entry["content"] = body
                        entry["timeline_omitted"] = True
                        timeline_count += 1
                    # The cap is now a backstop: with the Timeline gone only a
                    # couple of documents in a live page of 25 still reach it.
                    if len(body) > RETROSPECTIVE_CONTENT_MAX_CHARS:
                        entry["content"] = body[:RETROSPECTIVE_CONTENT_MAX_CHARS]
                        entry["content_truncated"] = True
                        entry["content_chars"] = len(content)
                        truncated_count += 1
                retrospectives.append(entry)

            total = (payload.get("meta") or {}).get("total_count")
            result: JsonDict = {
                "retrospectives": retrospectives,
                "returned": len(retrospectives),
                "total_matching": total,
                "page_number": max(1, page_number),
                "page_size": page_size,
            }
            if requested_page_size > RETROSPECTIVE_PAGE_SIZE_MAX:
                result["page_size_note"] = (
                    f"Asked for {requested_page_size}, capped at "
                    f"{RETROSPECTIVE_PAGE_SIZE_MAX}. Retrospectives average about "
                    f"{RETROSPECTIVE_MEAN_DOCUMENT_CHARS:,} characters each and the "
                    "upstream enforces no limit, so an uncapped page can exceed a "
                    "whole context window. Filter by team, service, status or date "
                    "to narrow instead."
                )
            if timeline_count:
                # Only claim the analysis survived when nothing was also cut:
                # the size cap runs after the Timeline goes, and it takes the
                # end of the document, where the conclusions are.
                intact = (
                    "The analysis sections are intact; "
                    if not truncated_count
                    else "Some were then cut at the size limit -- see `content_truncated`; "
                )
                result["timeline_note"] = (
                    f"{timeline_count} of {len(retrospectives)} documents have their Timeline "
                    f"omitted and carry `timeline_omitted`. {intact}"
                    "`get_incident_retrospective` returns the document whole."
                )
            if truncated_count:
                result["content_note"] = (
                    f"{truncated_count} of {len(retrospectives)} documents were cut at "
                    f"{RETROSPECTIVE_CONTENT_MAX_CHARS:,} characters and carry "
                    "`content_truncated` with their full `content_chars`. Fetch one whole "
                    "with `get_incident_retrospective` using its `incident_id`."
                )
            if isinstance(total, int) and total > len(retrospectives):
                # Not "its full document": above 12,000 characters the content
                # is cut, and this note would otherwise contradict the record's
                # own `content_truncated`.
                result["note"] = (
                    f"Showing {len(retrospectives)} of {total:,}. Documents are long, so "
                    "page through or filter rather than widening the page."
                )
            return result
        except Exception as e:
            return _reference_tool_error("Failed to list retrospectives", e)

    async def _list_defined_incident_roles() -> JsonDict:
        """The organization's incident role definitions, compacted, every page."""
        try:
            rows: list[dict[str, Any]] = []
            total: Any = None
            page = 1
            while True:
                response = await make_authenticated_request(
                    "GET",
                    "/v1/incident_roles",
                    params={"page[size]": _ROLE_DEFINITIONS_PAGE_SIZE, "page[number]": page},
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    break
                data = payload.get("data")
                rows.extend(row for row in data or [] if isinstance(row, dict))
                meta = payload.get("meta") or {}
                total = meta.get("total_count", total)
                total_pages = meta.get("total_pages")
                more = (
                    page < total_pages
                    if isinstance(total_pages, int)
                    else bool(meta.get("next_page"))
                )
                if not more or not data or page >= _ROLE_DEFINITIONS_MAX_PAGES:
                    break
                page += 1
            roles = []
            for row in rows:
                attrs = row.get("attributes") or {}
                roles.append(
                    {
                        "role_id": row.get("id"),
                        "name": attrs.get("name"),
                        "slug": attrs.get("slug"),
                        "summary": attrs.get("summary"),
                        "enabled": attrs.get("enabled"),
                        "optional": attrs.get("optional"),
                    }
                )
            total_count = total if isinstance(total, int) else len(roles)
            meta_out: dict[str, Any] = {
                "scope": "organization role definitions",
                "total_count": total_count,
                "note": "Pass incident_id to list who holds each role on an incident.",
            }
            if total_count > len(roles):
                meta_out["truncated"] = f"Showing the first {len(roles)} of {total_count} roles."
            return cast(JsonDict, {"data": roles, "meta": meta_out})
        except Exception as e:
            error_type, error_message = mcp_error.categorize_error(e)
            return cast(JsonDict, mcp_error.tool_error(error_message, error_type))

    @mcp.tool(
        name="list_incident_roles",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def list_incident_roles(
        incident_id: Annotated[
            str,
            Field(
                description=(
                    "Incident reference whose role assignments to list. "
                    "Accepts: UUID, bare sequential number (4460), "
                    "#4460, or INC-4460. Omit to list the roles the "
                    "organization defines instead."
                )
            ),
        ] = "",
    ) -> JsonDict:
        """List role assignments for an incident (who is Commander, Scribe, etc.).

        Without `incident_id`, lists the incident roles the organization
        defines (name, slug, summary, enabled), for "what roles do we have?".

        Returns one entry per defined role with role metadata and the assigned
        user (or `user_id: null` for roles that are defined on the incident but
        not yet assigned). Use this to answer questions like "who is the
        incident commander?", "is there a postmortem owner?", or "list all
        roles for INC-4460".

        Implementation note: this wraps `GET /v1/incidents/{id}?include=roles`
        and flattens the JSON:API `included` array of `incident_role_assignments`
        into a flat table so callers don't need to walk the relationships graph.
        """
        if incident_id == "":
            # This tool shadows the generated list_incident_roles, which lists
            # the role definitions; a call without an incident gets those. A
            # blank reference ("   ") is still a bad value, answered below.
            return await _list_defined_incident_roles()
        try:
            resolved_incident_id = await _resolve_incident_reference_to_uuid(
                incident_id, make_authenticated_request
            )
            response = await make_authenticated_request(
                "GET",
                f"/v1/incidents/{resolved_incident_id}",
                params={"include": "roles"},
            )
            response.raise_for_status()

            payload = response.json()
            included = payload.get("included") if isinstance(payload, dict) else None
            assignments: list[dict[str, Any]] = []
            if isinstance(included, list):
                for item in included:
                    if (
                        not isinstance(item, dict)
                        or item.get("type") != "incident_role_assignments"
                    ):
                        continue
                    attrs = item.get("attributes") or {}
                    role_envelope = attrs.get("incident_role") or {}
                    role_data = (
                        role_envelope.get("data") if isinstance(role_envelope, dict) else None
                    ) or {}
                    role_attrs = role_data.get("attributes") or {}
                    user_envelope = attrs.get("user") or {}
                    user_data = (
                        user_envelope.get("data") if isinstance(user_envelope, dict) else None
                    )
                    user_attrs = (
                        user_data.get("attributes") or {} if isinstance(user_data, dict) else {}
                    )
                    role_name = role_attrs.get("name")
                    if isinstance(role_name, str):
                        role_name = role_name.strip() or None
                    assignments.append(
                        {
                            "assignment_id": item.get("id"),
                            "role_id": role_data.get("id"),
                            "role_name": role_name,
                            "role_slug": role_attrs.get("slug"),
                            "role_summary": role_attrs.get("summary"),
                            "user_id": (
                                user_data.get("id") if isinstance(user_data, dict) else None
                            ),
                            "user_email": user_attrs.get("email"),
                            "user_name": user_attrs.get("full_name") or user_attrs.get("name"),
                            "assigned_at": attrs.get("created_at"),
                            "updated_at": attrs.get("updated_at"),
                        }
                    )

            return cast(
                JsonDict,
                {
                    "data": assignments,
                    "meta": {
                        "incident_id": resolved_incident_id,
                        "total_count": len(assignments),
                        "assigned_count": sum(1 for a in assignments if a.get("user_id")),
                        "unassigned_count": sum(1 for a in assignments if not a.get("user_id")),
                    },
                },
            )
        except Exception as e:
            return _reference_tool_error("Failed to list incident roles", e)

    @mcp.tool(
        name="get_incident_meeting_transcripts",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def get_incident_meeting_transcripts(
        incident_id: Annotated[
            str,
            Field(
                description=("Incident UUID or number (e.g. '5185', '#5185', 'INC-5185')."),
                validation_alias=AliasChoices("incident_id", "id"),
            ),
        ],
        max_recordings: Annotated[
            int | None,
            Field(
                description=(
                    f"How many recordings to read transcripts for, newest first. "
                    f"Max: {TRANSCRIPT_MAX_RECORDINGS}; defaults to "
                    f"{TRANSCRIPT_MAX_RECORDINGS_DEFAULT}."
                ),
                validation_alias=AliasChoices("max_recordings", "limit", "max_results"),
            ),
        ] = None,
    ) -> JsonDict:
        """
        Read what was said on an incident's calls (Rootly Meeting Scribe).

        Returns the spoken transcript of each recorded call for the incident, as
        text per speaker turn, alongside Scribe's own summary. Covers Google Meet,
        Zoom and Microsoft Teams calls that Scribe recorded.

        Use this to catch up on a call you missed, or to pull decisions and
        actions out of an incident bridge. Recordings where nobody spoke are
        skipped rather than returned empty.
        """
        clamp = _ArgumentClamp()
        requested = (
            None
            if max_recordings is None
            else clamp(
                "max_recordings",
                max_recordings,
                minimum=1,
                maximum=TRANSCRIPT_MAX_RECORDINGS,
            )
        )
        limit = TRANSCRIPT_MAX_RECORDINGS_DEFAULT if requested is None else requested

        try:
            resolved_incident_id = await _resolve_incident_reference_to_uuid(
                incident_id, make_authenticated_request
            )
        except ValueError as e:
            return cast(JsonDict, mcp_error.tool_error(str(e), "validation_error"))
        except LookupError as e:
            return cast(JsonDict, mcp_error.tool_error(str(e), "not_found"))
        except Exception as e:
            return _reference_tool_error("Failed to resolve incident", e)

        notes: list[str] = []
        readable: list[JsonDict] = []
        skipped_silent = 0
        any_records = False
        pages_read = 0
        more_pages = True

        while more_pages and len(readable) < limit and pages_read < TRANSCRIPT_MAX_LIST_PAGES:
            pages_read += 1
            try:
                listing = await make_authenticated_request(
                    "GET",
                    f"/v1/incidents/{resolved_incident_id}/meeting_recordings",
                    params={
                        "page[size]": TRANSCRIPT_LIST_PAGE_SIZE,
                        "page[number]": pages_read,
                    },
                )
                listing.raise_for_status()
                body = listing.json()
            except Exception as e:
                if readable:
                    # Keep what was already found rather than losing it all.
                    _, error_message = mcp_error.categorize_error(e)
                    notes.append(f"Stopped listing recordings early: {error_message}")
                    break
                error_type, error_message = mcp_error.categorize_error(e)
                return cast(
                    JsonDict,
                    mcp_error.tool_error(
                        f"Failed to list meeting recordings: {error_message}", error_type
                    ),
                )

            records = body.get("data") or []
            any_records = any_records or bool(records)
            for record in records:
                if not isinstance(record, dict):
                    continue
                summary = _summarize_recording(record)
                word_count = summary.get("word_count")
                # A recording where nobody spoke has no transcript to fetch;
                # asking for one costs a request and returns an empty array.
                if isinstance(word_count, int) and word_count == 0:
                    skipped_silent += 1
                    continue
                if not summary.get("recording_id"):
                    continue
                readable.append(summary)
                if len(readable) >= limit:
                    break

            more_pages = bool((body.get("meta") or {}).get("next_page"))

        if more_pages and len(readable) < limit:
            notes.append(
                f"Stopped after scanning {pages_read} page(s) of recordings; "
                "more may exist. Raise max_recordings or query a narrower incident."
            )

        if not any_records:
            return clamp.apply(
                {
                    "incident_id": resolved_incident_id,
                    "recordings": [],
                    "returned_recordings": 0,
                    "notes": ["No Meeting Scribe recordings exist for this incident."],
                }
            )

        # Spend the budget across the calls actually being read, so one long
        # call cannot crowd out the rest.
        per_recording_budget = max(TRANSCRIPT_MAX_CHARS // max(len(readable), 1), 1_000)
        recordings: list[JsonDict] = []

        for summary in readable:
            recording_id = summary["recording_id"]
            try:
                detail = await make_authenticated_request(
                    "GET",
                    f"/v1/meeting_recordings/{recording_id}",
                    params={"include": "transcript"},
                )
                detail.raise_for_status()
                attributes = (detail.json().get("data") or {}).get("attributes") or {}
            except Exception as e:
                _, error_message = mcp_error.categorize_error(e)
                summary["transcript"] = []
                summary["error"] = f"Failed to read transcript: {error_message}"
                recordings.append(summary)
                continue

            segments = _collapse_transcript_segments(attributes.get("transcript"))
            kept, truncated = _truncate_transcript_segments(segments, budget=per_recording_budget)
            summary["transcript"] = kept
            if truncated:
                summary["transcript_truncated"] = True
                notes.append(
                    f"Recording {recording_id} was truncated at "
                    f"{per_recording_budget} characters; "
                    f"{len(segments) - len(kept)} later speaker turn(s) omitted."
                )
            recordings.append(summary)

        if skipped_silent:
            notes.append(
                f"Skipped {skipped_silent} recording(s) with no speech; "
                "Scribe joined but nobody spoke."
            )

        result: JsonDict = {
            "incident_id": resolved_incident_id,
            "recordings": recordings,
            "returned_recordings": len(recordings),
        }
        if notes:
            result["notes"] = notes
        return clamp.apply(result)

    if enable_write_tools:

        @mcp.tool(
            name="create_incident",
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=True,
            ),
        )
        async def create_incident(
            title: Annotated[
                str | None,
                Field(description="Incident title. If omitted, Rootly may autogenerate one."),
            ] = None,
            summary: Annotated[
                str | None,
                Field(description="Incident summary or short description."),
            ] = None,
            severity_id: Annotated[
                str | None,
                Field(description="Optional severity ID to attach to the incident."),
            ] = None,
            service_ids: Annotated[
                str | None,
                Field(description="Comma-separated service IDs to attach to the incident."),
            ] = None,
            team_ids: Annotated[
                str | None,
                Field(description="Comma-separated team IDs to attach to the incident."),
            ] = None,
            environment_ids: Annotated[
                str | None,
                Field(description="Comma-separated environment IDs to attach to the incident."),
            ] = None,
            incident_type_ids: Annotated[
                str | None,
                Field(description="Comma-separated incident type IDs to attach to the incident."),
            ] = None,
            private: Annotated[
                bool | None,
                Field(description="Create the incident as private. Cannot be undone once set."),
            ] = None,
        ) -> JsonDict:
            """Create an incident with a scoped set of fields for agent-driven workflows."""
            normalized_title = _normalize_optional_text(title)
            normalized_summary = _normalize_optional_text(summary)

            if normalized_title is None and normalized_summary is None:
                return cast(
                    JsonDict,
                    mcp_error.tool_error(
                        "Must provide at least one of title or summary",
                        "validation_error",
                    ),
                )

            attributes: dict[str, Any] = {}

            if normalized_title is not None:
                attributes["title"] = normalized_title
            if normalized_summary is not None:
                attributes["summary"] = normalized_summary

            if private is not None:
                attributes["private"] = private

            normalized_severity_id = _normalize_optional_text(severity_id)
            if normalized_severity_id is not None:
                attributes["severity_id"] = normalized_severity_id

            csv_attribute_map = (
                ("service_ids", service_ids),
                ("group_ids", team_ids),
                ("environment_ids", environment_ids),
                ("incident_type_ids", incident_type_ids),
            )
            for attribute_name, raw_value in csv_attribute_map:
                if raw_value is None:
                    continue
                values = _split_csv_values(raw_value)
                if values:
                    attributes[attribute_name] = values

            payload = {
                "data": {
                    "type": "incidents",
                    "attributes": attributes,
                }
            }

            try:
                response = await make_authenticated_request("POST", "/v1/incidents", json=payload)
                response.raise_for_status()

                response_data = response.json()
                if isinstance(response_data.get("data"), dict):
                    stripped = strip_heavy_nested_data({"data": [response_data["data"]]})
                    response_data["data"] = stripped["data"][0]
                return cast(JsonDict, response_data)
            except Exception as e:
                error_type, error_message = mcp_error.categorize_error(e)
                return cast(
                    JsonDict,
                    mcp_error.tool_error(
                        f"Failed to create incident: {error_message}",
                        error_type,
                    ),
                )

        @mcp.tool(
            name="update_incident",
            annotations=ToolAnnotations(
                read_only_hint=False,
                # Overwrites fields (title, summary, status, severity...) whose
                # previous values the caller may not be able to restore.
                destructive_hint=True,
                idempotent_hint=True,
                open_world_hint=True,
            ),
        )
        async def update_incident(
            incident_id: Annotated[
                str,
                Field(
                    description="Incident reference to update: UUID, bare number like 4460, #4460, or INC-4460"
                ),
            ],
            retrospective_progress_status: Annotated[
                str | None,
                Field(
                    description="Unsupported by the public API; supplying this field returns a validation error without updating the incident"
                ),
            ] = None,
            summary: Annotated[
                str | None,
                Field(description="Updated incident summary"),
            ] = None,
            title: Annotated[
                str | None,
                Field(description="Updated incident title"),
            ] = None,
            status: Annotated[
                str | None,
                Field(
                    description=(
                        "Incident status (e.g. started, detected, acknowledged, mitigated, "
                        "resolved, cancelled). Only set this when you intend to change the "
                        "lifecycle status."
                    )
                ),
            ] = None,
            severity_id: Annotated[
                str | None,
                Field(description="Severity ID to set on the incident"),
            ] = None,
            resolution_message: Annotated[
                str | None,
                Field(description="Native resolution message (how the incident was resolved)"),
            ] = None,
            mitigation_message: Annotated[
                str | None,
                Field(description="Native mitigation message (how the incident was mitigated)"),
            ] = None,
            detected_at: Annotated[
                str | None,
                Field(description="When the incident was detected (ISO 8601 timestamp)"),
            ] = None,
            started_at: Annotated[
                str | None,
                Field(description="When the incident started (ISO 8601 timestamp)"),
            ] = None,
            acknowledged_at: Annotated[
                str | None,
                Field(description="When the incident was acknowledged (ISO 8601 timestamp)"),
            ] = None,
            mitigated_at: Annotated[
                str | None,
                Field(description="When the incident was mitigated (ISO 8601 timestamp)"),
            ] = None,
            resolved_at: Annotated[
                str | None,
                Field(description="When the incident was resolved (ISO 8601 timestamp)"),
            ] = None,
            incident_type_ids: Annotated[
                str | None,
                Field(description="Comma-separated incident type IDs to set on the incident"),
            ] = None,
            service_ids: Annotated[
                str | None,
                Field(description="Comma-separated service IDs to set on the incident"),
            ] = None,
            team_ids: Annotated[
                str | None,
                Field(description="Comma-separated team IDs to set on the incident"),
            ] = None,
            environment_ids: Annotated[
                str | None,
                Field(description="Comma-separated environment IDs to set on the incident"),
            ] = None,
            functionality_ids: Annotated[
                str | None,
                Field(description="Comma-separated functionality IDs to set on the incident"),
            ] = None,
        ) -> JsonDict:
            """Update native incident fields via ``PUT /v1/incidents/{id}``.

            Only the arguments you provide are sent, so unspecified fields —
            including the lifecycle ``status`` — are left untouched.
            """
            attributes: dict[str, Any] = {}

            if retrospective_progress_status is not None:
                return cast(
                    JsonDict,
                    mcp_error.tool_error(
                        "retrospective_progress_status is not supported by the public incident "
                        "update API. Change the retrospective status in Rootly. No fields were updated.",
                        "validation_error",
                    ),
                )

            # Text fields: normalize like create_incident so a whitespace-only
            # value isn't sent to the API verbatim.
            text_attribute_map = (
                ("summary", summary),
                ("title", title),
                ("status", status),
                ("severity_id", severity_id),
                ("resolution_message", resolution_message),
                ("mitigation_message", mitigation_message),
                ("detected_at", detected_at),
                ("started_at", started_at),
                ("acknowledged_at", acknowledged_at),
                ("mitigated_at", mitigated_at),
                ("resolved_at", resolved_at),
            )
            for attribute_name, raw_value in text_attribute_map:
                normalized = _normalize_optional_text(raw_value)
                if normalized is not None:
                    attributes[attribute_name] = normalized

            # CSV id lists -> arrays. `team_ids` maps to the native `group_ids`
            # attribute, matching create_incident.
            csv_attribute_map = (
                ("incident_type_ids", incident_type_ids),
                ("service_ids", service_ids),
                ("group_ids", team_ids),
                ("environment_ids", environment_ids),
                ("functionality_ids", functionality_ids),
            )
            for attribute_name, raw_value in csv_attribute_map:
                if raw_value is None:
                    continue
                values = _split_csv_values(raw_value)
                if values:
                    attributes[attribute_name] = values

            if not attributes:
                return cast(
                    JsonDict,
                    mcp_error.tool_error(
                        "Must provide at least one field to update",
                        "validation_error",
                    ),
                )

            payload = {
                "data": {
                    "type": "incidents",
                    "attributes": attributes,
                }
            }

            try:
                if "severity_id" in attributes:
                    # Rootly silently maps unknown IDs to null. Validate before
                    # any write so a typo cannot clear the existing severity.
                    from urllib.parse import quote

                    severity_response = await make_authenticated_request(
                        "GET", f"/v1/severities/{quote(attributes['severity_id'], safe='')}"
                    )
                    if severity_response.status_code == 404:
                        raise ValueError(
                            "Unknown severity_id. Use list_severities to select a valid ID."
                        )
                    severity_response.raise_for_status()
                    severity_data = severity_response.json().get("data")
                    if (
                        not isinstance(severity_data, dict)
                        or severity_data.get("id") != attributes["severity_id"]
                    ):
                        raise ValueError("Unable to verify severity_id; no fields were updated.")
                resolved_incident_id = await _resolve_incident_reference_to_uuid(
                    incident_id, make_authenticated_request
                )
                response = await make_authenticated_request(
                    "PUT", f"/v1/incidents/{resolved_incident_id}", json=payload
                )
                response.raise_for_status()

                response_data = response.json()
                if isinstance(response_data.get("data"), dict):
                    stripped = strip_heavy_nested_data({"data": [response_data["data"]]})
                    response_data["data"] = stripped["data"][0]
                return cast(JsonDict, response_data)
            except Exception as e:
                return _reference_tool_error("Failed to update incident", e)

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def find_related_incidents(
        incident_id: str = "",
        incident_description: str = "",
        similarity_threshold: Annotated[
            float, Field(description="Minimum similarity score (0.0-1.0)", ge=0.0, le=1.0)
        ] = 0.15,
        max_results: Annotated[
            int,
            Field(
                description="Maximum number of related incidents to return (max: 20)",
                validation_alias=AliasChoices("max_results", "limit"),
            ),
        ] = 5,
        status_filter: Annotated[
            str,
            Field(
                description="Filter incidents by status (empty for all, 'resolved', 'investigating', etc.)"
            ),
        ] = "",
    ) -> JsonDict:
        """
        🔍 Find historically similar incidents using ML similarity analysis - CRITICAL for incident response.

        WHEN TO USE:
        • EARLY in incident response to learn from past similar issues
        • When you're unsure about root cause or resolution approach
        • Before escalating to find if this is a known pattern
        • For post-incident analysis to identify recurring issues

        Provide either incident_id OR incident_description (e.g., 'website is down', 'database timeout errors').
        Use status_filter to limit to specific incident statuses or leave empty for all incidents.

        Argument caps: max_results <= 20. Values outside the bounds are clamped
        and reported, not rejected.
        """
        clamp = _ArgumentClamp()
        max_results = clamp("max_results", max_results, minimum=1, maximum=20)

        try:
            target_incident: dict[str, Any] = {}
            resolved_incident_id = ""

            if incident_id:
                # Get the target incident details by ID
                resolved_incident_id = await _resolve_incident_reference_to_uuid(
                    incident_id, make_authenticated_request
                )
                target_response = await make_authenticated_request(
                    "GET", f"/v1/incidents/{resolved_incident_id}"
                )
                target_response.raise_for_status()
                target_incident_data = strip_heavy_nested_data(
                    {"data": [target_response.json().get("data", {})]}
                )
                target_incident = target_incident_data.get("data", [{}])[0]

                if not target_incident:
                    return cast(JsonDict, mcp_error.tool_error("Incident not found", "not_found"))

            elif incident_description:
                # Create synthetic incident for analysis from descriptive text
                target_incident = {
                    "id": "synthetic",
                    "attributes": {
                        "title": incident_description,
                        "summary": incident_description,
                    },
                }
            else:
                return cast(
                    JsonDict,
                    mcp_error.tool_error(
                        "Must provide either incident_id or incident_description",
                        "validation_error",
                    ),
                )

            # Get historical incidents for comparison
            params = {
                "page[size]": 100,  # Get more incidents for better matching
                "page[number]": 1,
                "include": "",
                "fields[incidents]": "id,title,summary,status,created_at,resolved_at,updated_at,url",
            }

            # Only add status filter if specified
            if status_filter:
                params["filter[status]"] = status_filter

            historical_response = await make_authenticated_request(
                "GET", "/v1/incidents", params=params
            )
            historical_response.raise_for_status()
            historical_data = strip_heavy_nested_data(historical_response.json())
            historical_incidents = historical_data.get("data", [])

            # Filter out the target incident itself if it exists
            if incident_id:
                historical_incidents = [
                    inc
                    for inc in historical_incidents
                    if str(inc.get("id")) != str(resolved_incident_id)
                ]

            if not historical_incidents:
                return {
                    "related_incidents": [],
                    "message": "No historical incidents found for comparison",
                    "target_incident": {
                        "id": incident_id or "synthetic",
                        "resolved_incident_id": resolved_incident_id or None,
                        "title": target_incident.get("attributes", {}).get(
                            "title", incident_description
                        ),
                    },
                }

            # Calculate similarities
            similar_incidents = similarity_analyzer.calculate_similarity(
                historical_incidents, target_incident
            )

            # Filter by threshold and limit results
            filtered_incidents = [
                inc for inc in similar_incidents if inc.similarity_score >= similarity_threshold
            ][:max_results]

            # Format response
            related_incidents = []
            for incident in filtered_incidents:
                related_incidents.append(
                    {
                        "incident_id": incident.incident_id,
                        "title": incident.title,
                        "similarity_score": round(incident.similarity_score, 3),
                        "matched_services": incident.matched_services,
                        "matched_keywords": incident.matched_keywords,
                        "resolution_summary": incident.resolution_summary,
                        "resolution_time_hours": incident.resolution_time_hours,
                    }
                )

            return clamp.apply(
                {
                    "target_incident": {
                        "id": incident_id or "synthetic",
                        "resolved_incident_id": resolved_incident_id or None,
                        "title": target_incident.get("attributes", {}).get(
                            "title", incident_description
                        ),
                    },
                    "related_incidents": related_incidents,
                    "total_found": len(filtered_incidents),
                    "similarity_threshold": similarity_threshold,
                    "analysis_summary": f"Found {len(filtered_incidents)} similar incidents out of {len(historical_incidents)} historical incidents",
                }
            )

        except Exception as e:
            return _reference_tool_error("Failed to find related incidents", e)

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def suggest_solutions(
        incident_id: str = "",
        incident_title: str = "",
        incident_description: str = "",
        max_solutions: Annotated[
            int,
            Field(
                description="Maximum number of solution suggestions (max: 10)",
                # Callers reach for max_results here because every neighbouring
                # tool uses that name; it was this tool's only rejected argument.
                validation_alias=AliasChoices("max_solutions", "max_results", "limit"),
            ),
        ] = 3,
        status_filter: Annotated[
            str,
            Field(
                description="Filter incidents by status (default 'resolved', empty for all, 'investigating', etc.)"
            ),
        ] = "resolved",
    ) -> JsonDict:
        """
        💡 Get actionable solution recommendations from similar resolved incidents - KEY for incident response.

        WHEN TO USE:
        • AFTER find_related_incidents to get specific resolution steps
        • When team is stuck on how to resolve the current incident
        • To speed up incident resolution with proven solutions
        • For training new responders on resolution patterns

        Provide either incident_id OR title/description. Defaults to resolved incidents for solution mining.

        Argument caps: max_solutions <= 10. Values outside the bounds are clamped
        and reported, not rejected.
        """
        clamp = _ArgumentClamp()
        max_solutions = clamp("max_solutions", max_solutions, minimum=1, maximum=10)

        try:
            target_incident: dict[str, Any] = {}
            resolved_incident_id = ""

            if incident_id:
                # Get incident details by ID
                resolved_incident_id = await _resolve_incident_reference_to_uuid(
                    incident_id, make_authenticated_request
                )
                response = await make_authenticated_request(
                    "GET", f"/v1/incidents/{resolved_incident_id}"
                )
                response.raise_for_status()
                incident_data = strip_heavy_nested_data({"data": [response.json().get("data", {})]})
                target_incident = incident_data.get("data", [{}])[0]

                if not target_incident:
                    return cast(JsonDict, mcp_error.tool_error("Incident not found", "not_found"))

            elif incident_title or incident_description:
                # Create synthetic incident for analysis
                target_incident = {
                    "id": "synthetic",
                    "attributes": {
                        "title": incident_title,
                        "summary": incident_description,
                    },
                }
            else:
                return cast(
                    JsonDict,
                    mcp_error.tool_error(
                        "Must provide either incident_id or incident_title/description",
                        "validation_error",
                    ),
                )

            # Get incidents for solution mining
            params = {
                "page[size]": 100,  # Max page size; larger values are rejected by the API
                "page[number]": 1,
                "include": "",
            }

            # Only add status filter if specified
            if status_filter:
                params["filter[status]"] = status_filter

            historical_response = await make_authenticated_request(
                "GET", "/v1/incidents", params=params
            )
            historical_response.raise_for_status()
            historical_data = strip_heavy_nested_data(historical_response.json())
            historical_incidents = historical_data.get("data", [])

            # Filter out target incident if it exists
            if incident_id:
                historical_incidents = [
                    inc
                    for inc in historical_incidents
                    if str(inc.get("id")) != str(resolved_incident_id)
                ]

            if not historical_incidents:
                status_msg = f" with status '{status_filter}'" if status_filter else ""
                return {
                    "solutions": [],
                    "message": f"No historical incidents found{status_msg} for solution mining",
                }

            # Find similar incidents
            similar_incidents = similarity_analyzer.calculate_similarity(
                historical_incidents, target_incident
            )

            # Filter to reasonably similar incidents (lower threshold for solution suggestions)
            relevant_incidents = [inc for inc in similar_incidents if inc.similarity_score >= 0.2][
                : max_solutions * 2
            ]

            if not relevant_incidents:
                return {
                    "solutions": [],
                    "message": "No sufficiently similar incidents found for solution suggestions",
                    "suggestion": "This appears to be a unique incident. Consider escalating or consulting documentation.",
                }

            # Extract solutions
            solution_data = solution_extractor.extract_solutions(relevant_incidents)

            # Format response
            return clamp.apply(
                {
                    "target_incident": {
                        "id": incident_id or "synthetic",
                        "resolved_incident_id": resolved_incident_id or None,
                        "title": target_incident.get("attributes", {}).get("title", incident_title),
                        "description": target_incident.get("attributes", {}).get(
                            "summary", incident_description
                        ),
                    },
                    "solutions": solution_data["solutions"][:max_solutions],
                    "insights": {
                        "common_patterns": solution_data["common_patterns"],
                        "average_resolution_time_hours": solution_data["average_resolution_time"],
                        "total_similar_incidents": solution_data["total_similar_incidents"],
                    },
                    "recommendation": generate_recommendation(solution_data),
                }
            )

        except Exception as e:
            return _reference_tool_error("Failed to suggest solutions", e)
