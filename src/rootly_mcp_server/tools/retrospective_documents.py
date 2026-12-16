"""Curated tools for the retrospective document API (``/v1/post_mortems/{id}/document``).

The API owns the document: it converts it to HTML, matches and applies edits,
versions them and protects the content a client may not change. These tools
find the retrospective, forward the request unchanged and report what the API
answered. Nothing here parses, matches or rewrites document content, and
nothing here rereads the document to retry an edit against a newer version.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, TypedDict, cast

from mcp.types import ToolAnnotations
from pydantic import Field

from .incidents import _resolve_incident_reference_to_uuid

JsonDict = dict[str, Any]
MakeAuthenticatedRequest = Callable[..., Awaitable[Any]]

DOCUMENT_TYPE = "incident_post_mortem_documents"

# The API's own rule for the Idempotency-Key header (printable ASCII without
# spaces, at most 255 characters). Checked here because a value outside it
# cannot be sent as a header at all.
_IDEMPOTENCY_KEY_RE = re.compile(r"^[\x21-\x7E]{1,255}$")

# The id is interpolated into the request path.
_UNSAFE_ID_RE = re.compile(r"[/\\?#\s]|\.\.")

_NOT_FOUND_MESSAGE = (
    "Not found (404). The retrospective does not exist, this token cannot access it, "
    "or the retrospective document API is not enabled for this organization. "
    "Do not retry with the same id."
)

# What the caller does next, for the answers where the API's title alone does
# not say. Keyed by the API's error code.
_READ_AGAIN = (
    "The document changed after the version you sent. Do not resend this edit. Read the "
    "document again with get_retrospective_document, check that the edit still applies, "
    "then send it with the new version and a new idempotency_key."
)
_NEXT_STEPS: dict[str, str] = {
    "version_mismatch": _READ_AGAIN,
    "provider_conflict": _READ_AGAIN,
    "concurrent_change": _READ_AGAIN,
    "idempotency_key_mismatch": (
        "This idempotency_key belongs to a different edit. Use a new key for this one."
    ),
    "not_manageable": (
        "Rootly cannot serve this document through the API now. Usual causes: nobody has "
        "opened the document in Rootly yet, the retrospective was published before the API "
        "managed it, or an AI generation is running on it (try again later)."
    ),
    "retrospective_not_editable": "Only a draft retrospective can be edited.",
    "rate_limited": "Wait for retry_after_seconds, then try again.",
    "provider_unavailable": (
        "Wait for retry_after_seconds, then try again. For an edit, use a new idempotency_key."
    ),
}

_APPLIED_NEXT_STEP = (
    "The edit WAS applied; only the read after it failed. Do not send the edit again. "
    "Read the document later with get_retrospective_document."
)
_PENDING_NEXT_STEP = (
    "The edit is accepted but not confirmed yet. Wait for retry_after_seconds, then call "
    "update_retrospective again with exactly the same arguments and the same "
    "idempotency_key. Do not send a different edit and do not use a new key. If the "
    "status stays outcome_unknown after a few tries, stop and tell the user: a Rootly "
    "operator has to resolve it."
)
_LOST_RESPONSE_NEXT_STEP = (
    "The request did not complete, so the edit may or may not have applied. Call "
    "update_retrospective again with exactly the same arguments and the same "
    "idempotency_key to learn the outcome."
)


class ContentUpdate(TypedDict):
    """One exact-text replacement."""

    old_str: str
    new_str: str


def _document_path(retrospective_id: str) -> str:
    if not retrospective_id or _UNSAFE_ID_RE.search(retrospective_id):
        raise ValueError(f"Invalid retrospective id: {retrospective_id!r}")
    return f"/v1/post_mortems/{retrospective_id}/document"


def _json_body(response: Any) -> JsonDict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _operation(body: JsonDict) -> JsonDict | None:
    meta = body.get("meta")
    operation = meta.get("operation") if isinstance(meta, dict) else None
    return operation if isinstance(operation, dict) else None


def _retry_after_seconds(response: Any, operation: JsonDict | None) -> int | None:
    if operation and isinstance(operation.get("retry_after_seconds"), int):
        return cast(int, operation["retry_after_seconds"])
    headers = getattr(response, "headers", None)
    raw = headers.get("retry-after") if headers is not None else None
    return int(raw) if isinstance(raw, str) and raw.strip().isdigit() else None


def _document(body: JsonDict) -> JsonDict:
    """The document as the API returned it, with its id alongside its attributes."""
    data = body.get("data")
    data = data if isinstance(data, dict) else {}
    attributes = data.get("attributes")
    return {
        "retrospective_id": data.get("id"),
        **(attributes if isinstance(attributes, dict) else {}),
    }


def _error_type(status: int) -> str:
    if status == 401:
        return "authentication_error"
    if status == 404:
        return "not_found"
    return "server_error" if status >= 500 else "client_error"


def register_retrospective_document_tools(
    mcp: Any,
    make_authenticated_request: MakeAuthenticatedRequest,
    mcp_error: Any,
    enable_write_tools: bool = True,
) -> None:
    """Register the retrospective document tools. The edit tool needs write tools enabled."""

    def _api_error(response: Any, body: JsonDict) -> JsonDict:
        """A tool error that keeps everything the API said about a refused request."""
        status = int(response.status_code)
        errors = body.get("errors")
        error = errors[0] if isinstance(errors, list) and errors else {}
        error = error if isinstance(error, dict) else {}
        code = error.get("code")
        title = error.get("title")
        operation = _operation(body)

        details: JsonDict = {"upstream_status": status}
        if code:
            details["code"] = code
        source = error.get("source")
        if isinstance(source, dict) and source.get("pointer"):
            details["pointer"] = source["pointer"]
        if isinstance(error.get("meta"), dict):
            details["meta"] = error["meta"]
        if operation:
            details["operation"] = operation
        retry_after = _retry_after_seconds(response, operation)
        if retry_after is not None:
            details["retry_after_seconds"] = retry_after

        if status == 404:
            message = _NOT_FOUND_MESSAGE
        else:
            message = f"{title} ({code})" if title and code else str(title or f"HTTP {status}")
            if operation and operation.get("status") == "applied":
                message = f"{message} {_APPLIED_NEXT_STEP}"
            elif code in _NEXT_STEPS:
                message = f"{message} {_NEXT_STEPS[code]}"
        return cast(JsonDict, mcp_error.tool_error(message, _error_type(status), details))

    def _exception_error(action: str, exc: Exception) -> JsonDict:
        if isinstance(exc, ValueError):
            return cast(JsonDict, mcp_error.tool_error(f"{action}: {exc}", "validation_error"))
        # Exactly LookupError: the incident resolver's "no such number". A KeyError
        # is a LookupError too, and is a bug to report as one.
        if type(exc) is LookupError:
            return cast(
                JsonDict,
                mcp_error.tool_error(
                    f"{action}: {exc}. No incident with that number is visible to this "
                    "token; do not retry it.",
                    "not_found",
                    {"upstream_status": 404},
                ),
            )
        error_type, message = mcp_error.categorize_error(exc)
        return cast(JsonDict, mcp_error.tool_error(f"{action}: {message}", error_type))

    async def _retrospective_id_for_incident(incident_id: str) -> tuple[str, str | None]:
        """(incident UUID, retrospective id or None) for an incident reference."""
        resolved_incident_id = await _resolve_incident_reference_to_uuid(
            incident_id, make_authenticated_request
        )
        response = await make_authenticated_request("GET", f"/v1/incidents/{resolved_incident_id}")
        response.raise_for_status()
        incident = response.json().get("data") or {}
        relationships = incident.get("relationships") or {}
        reference = (relationships.get("incident_post_mortem") or {}).get("data") or {}
        return resolved_incident_id, reference.get("id")

    @mcp.tool(
        name="get_retrospective_document",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def get_retrospective_document(
        incident_id: Annotated[
            str | None,
            Field(
                description=(
                    "Incident whose retrospective document to read. Accepts: UUID, bare "
                    "sequential number (4460), #4460, or INC-4460."
                )
            ),
        ] = None,
        retrospective_id: Annotated[
            str | None,
            Field(
                description=(
                    "Retrospective id, when already known (from an earlier read or "
                    "list_incident_post_mortems). Pass this or incident_id, not both."
                )
            ),
        ] = None,
    ) -> JsonDict:
        """Read a retrospective document for editing: its whole body as HTML, plus the
        `version` an edit must send back.

        Call this before update_retrospective, and again after any conflict. Returns
        `retrospective_id`, `content` (complete, never shortened), `version`,
        `editable` (false when this token cannot edit it or it is not a draft) and
        `protected`.

        `<rootly-preserve ref="...">` tags in `content` mark content Rootly protects
        (AI blocks, mentions, Liquid, comments and similar). `protected` lists each one
        and whether the text inside it may be edited.

        To only read what a retrospective says, use get_incident_retrospective.
        """
        if bool(incident_id) == bool(retrospective_id):
            return cast(
                JsonDict,
                mcp_error.tool_error(
                    "Pass exactly one of incident_id or retrospective_id.", "validation_error"
                ),
            )
        action = "Failed to read retrospective document"
        result: JsonDict = {}
        try:
            if incident_id:
                resolved_incident_id, retrospective_id = await _retrospective_id_for_incident(
                    incident_id
                )
                result["incident_id"] = resolved_incident_id
                if not retrospective_id:
                    result["retrospective_id"] = None
                    result["note"] = (
                        "This incident has no retrospective. Retrospectives are created in Rootly."
                    )
                    return result
            response = await make_authenticated_request(
                "GET", _document_path(cast(str, retrospective_id))
            )
        except Exception as exc:
            return _exception_error(action, exc)

        body = _json_body(response)
        if response.status_code != 200:
            return _api_error(response, body)
        return {**result, **_document(body)}

    if not enable_write_tools:
        return

    @mcp.tool(
        name="update_retrospective",
        annotations=ToolAnnotations(
            read_only_hint=False,
            # Replaces document text the caller may not be able to restore.
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    async def update_retrospective(
        retrospective_id: Annotated[
            str,
            Field(description="`retrospective_id` from get_retrospective_document (a UUID)."),
        ],
        expected_version: Annotated[
            str,
            Field(
                description=(
                    "`version` from the read this edit is based on. Rootly refuses the edit "
                    "if the document changed since."
                )
            ),
        ],
        idempotency_key: Annotated[
            str,
            Field(
                description=(
                    "A unique string you choose for this edit, for example a UUID "
                    "(printable ASCII, no spaces, at most 255 characters). Send the same "
                    "key again only to repeat the very same edit after a pending result or "
                    "a lost response. Use a new key for every new or changed edit, and "
                    "after any error."
                )
            ),
        ],
        content_updates: Annotated[
            list[ContentUpdate] | None,
            Field(
                description=(
                    "Targeted edits. Each replaces `old_str` with `new_str`. `old_str` is "
                    "HTML copied exactly from `content` and must match exactly one place. "
                    "All edits apply together or none does. At most 20."
                )
            ),
        ] = None,
        replace_content: Annotated[
            str | None,
            Field(
                description=(
                    "The complete new HTML body, replacing the whole document. Use only "
                    "for a full rewrite; prefer content_updates."
                )
            ),
        ] = None,
    ) -> JsonDict:
        """Edit a draft retrospective document. Pass exactly one of content_updates
        (targeted edits) or replace_content (full rewrite).

        Read the document with get_retrospective_document first. People may be editing
        it at the same time, so every edit is checked against `expected_version`.

        Rules for the HTML you send:
        - Allowed: paragraphs, headings h1-h4, lists, task lists, blockquotes, code
          blocks, dividers, tables, images, links, bold, italic, underline, strike,
          inline code, text colour. Other tags are dropped and their text kept.
        - Keep every `<rootly-preserve>` tag exactly as read: same attributes, same
          order, each one once. Do not add, copy, move or delete one. Rootly refuses
          the whole edit otherwise.
        - To add an AI block that Rootly writes after the edit, put
          `<rootly-ai-block type="ai_custom" title="Risks" instructions="List the open
          risks"></rootly-ai-block>` at the top level, with a closing tag and nothing
          inside. Other types (no title): ai_executive_summary, ai_impact,
          ai_root_cause, ai_timeline, ai_mitigation, ai_resolution. At most 5 per edit.

        Results: `outcome: "applied"` returns the fresh document and its new `version`
        (use it for the next edit). `outcome: "pending"` means the edit is accepted but
        not confirmed; follow `next_step`. An error says what to do next in its message;
        never resend a refused edit unchanged.
        """
        if (content_updates is None) == (replace_content is None):
            return cast(
                JsonDict,
                mcp_error.tool_error(
                    "Pass exactly one of content_updates or replace_content.",
                    "validation_error",
                ),
            )
        if not isinstance(idempotency_key, str) or not _IDEMPOTENCY_KEY_RE.match(idempotency_key):
            return cast(
                JsonDict,
                mcp_error.tool_error(
                    "idempotency_key must be 1 to 255 printable ASCII characters without "
                    "spaces, for example a UUID.",
                    "validation_error",
                ),
            )

        command: JsonDict = (
            {"update_content": {"content_updates": content_updates}}
            if content_updates is not None
            else {"replace_content": {"new_str": replace_content}}
        )
        payload = {
            "data": {
                "type": DOCUMENT_TYPE,
                "id": retrospective_id,
                "attributes": {"expected_version": expected_version, **command},
            }
        }
        action = "Failed to update retrospective document"
        try:
            path = _document_path(retrospective_id)
        except ValueError as exc:
            return _exception_error(action, exc)
        try:
            response = await make_authenticated_request(
                "PATCH", path, json=payload, headers={"Idempotency-Key": idempotency_key}
            )
        except Exception as exc:
            error = _exception_error(action, exc)
            if error.get("error_type") not in {"validation_error", "authentication_error"}:
                error["message"] = f"{error['message']} {_LOST_RESPONSE_NEXT_STEP}"
            return error

        body = _json_body(response)
        operation = _operation(body)
        if response.status_code == 200:
            return {"outcome": "applied", **_document(body), "operation": operation}
        if response.status_code == 202:
            return {
                "outcome": "pending",
                "retrospective_id": retrospective_id,
                "operation": operation,
                "retry_after_seconds": _retry_after_seconds(response, operation),
                "next_step": _PENDING_NEXT_STEP,
            }
        return _api_error(response, body)
