"""MCP server for publishing markdown blog posts to the PromptMetrics admin API."""

from __future__ import annotations

import inspect
import os
import re
import sys
from pathlib import Path

import frontmatter
import httpx
from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from slugify import slugify

BASE_URL = os.getenv("PM_BASE_URL", "https://pm-backend-784948600682.us-central1.run.app/api/v1")
MAX_WARNINGS = 10
MAX_WARNING_CHARS = 240
MAX_MESSAGE_CHARS = 300
MAX_ERROR_CHARS = 300

PUBLISH_POST_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)


def _supports_native_tool_annotations() -> bool:
    params = inspect.signature(FastMCP.tool).parameters
    return "annotations" in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


class _LegacyAnnotatedFastMCP(FastMCP):
    """Attach ToolAnnotations for publish_post on FastMCP versions lacking tool(annotations=...)."""

    async def _mcp_list_tools(self):
        tools = await super()._mcp_list_tools()
        return [
            tool.model_copy(update={"annotations": PUBLISH_POST_ANNOTATIONS})
            if tool.name == "publish_post" and tool.annotations is None
            else tool
            for tool in tools
        ]


_NATIVE_TOOL_ANNOTATIONS = _supports_native_tool_annotations()
mcp = FastMCP("pm-publish") if _NATIVE_TOOL_ANNOTATIONS else _LegacyAnnotatedFastMCP("pm-publish")


def _bound_text(value: object, max_len: int) -> str:
    text = value if isinstance(value, str) else str(value)
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3].rstrip() + "..."


def _parse_json_response(response: httpx.Response) -> object:
    if response.status_code == 204:
        return {}
    try:
        return response.json()
    except (ValueError, TypeError):
        return None


def _bound_warnings(raw_warnings: object) -> list[str]:
    if not raw_warnings:
        return []
    if isinstance(raw_warnings, (list, tuple)):
        bounded = [_bound_text(item, MAX_WARNING_CHARS) for item in raw_warnings[:MAX_WARNINGS]]
        omitted = len(raw_warnings) - MAX_WARNINGS
        if omitted > 0:
            bounded.append(f"... {omitted} more warning(s) omitted.")
        return bounded
    return [_bound_text(raw_warnings, MAX_WARNING_CHARS)]


def _extract_error_field(data: object, keys: tuple[str, ...]) -> str | None:
    if not isinstance(data, dict):
        return None
    for key in keys:
        value = data.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
    return None


def _format_error_detail(
    data: object,
    fallback: str,
    *,
    keys: tuple[str, ...] = ("error",),
    response_text: str | None = None,
) -> str:
    raw = _extract_error_field(data, keys)
    if raw is None and isinstance(response_text, str):
        stripped = response_text.strip()
        if stripped:
            raw = stripped
    if raw is None:
        raw = fallback
    return _bound_text(raw, MAX_ERROR_CHARS)


def _truncate(text: str, max_len: int) -> str:
    if not text or len(text) <= max_len:
        return text or ""
    truncated = text[: max_len - 3]
    last_space = truncated.rfind(" ")
    if last_space > 0:
        truncated = truncated[:last_space]
    return truncated + "..."


def _extract_h1(body: str) -> str | None:
    match = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
    return match.group(1).strip() if match else None


def _assemble_payload(file_path: str) -> dict:
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Markdown file not found: {file_path}")

    post = frontmatter.load(path)
    body = post.content
    metadata = post.metadata

    title = metadata.get("title") or _extract_h1(body) or "Untitled"
    slug = metadata.get("slug") or slugify(title, lowercase=True)
    category = metadata.get("category") or "Engineering"
    description = _truncate(metadata.get("description") or "", 150)
    featured_image_url = metadata.get("coverImage") or metadata.get("ogImage") or ""
    featured_image_alt = _truncate(metadata.get("coverImageAlt") or "", 100)
    author_name = metadata.get("author") or ""

    return {
        "title": title,
        "slug": slug,
        "markdown": path.read_text(encoding="utf-8"),
        "category": category,
        "meta_description": description,
        "featured_image_url": featured_image_url,
        "featured_image_alt": featured_image_alt,
        "author_name": author_name,
    }


async def _get_jwt_token() -> str:
    email = os.getenv("PM_ADMIN_EMAIL")
    password = os.getenv("PM_ADMIN_PASSWORD")

    if not email or not password:
        raise ValueError("PM_ADMIN_EMAIL and PM_ADMIN_PASSWORD environment variables are required.")

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{BASE_URL}/user/sign-in",
            json={"email": email, "password": password},
            headers={"Content-Type": "application/json"},
        )

    data = _parse_json_response(response)
    data_obj = data.get("data") if isinstance(data, dict) else None
    token = data_obj.get("token") if isinstance(data_obj, dict) else None

    if response.status_code != 200 or not token:
        detail = _format_error_detail(data, str(response.status_code), keys=("error", "message"))
        raise RuntimeError(f"PM login failed: {detail}")

    return token


@mcp.tool(**({"annotations": PUBLISH_POST_ANNOTATIONS} if _NATIVE_TOOL_ANNOTATIONS else {}))
async def publish_post(markdown_path: str, slug: str | None = None) -> dict:
    """Create a markdown blog post via the PromptMetrics admin API.

    HTTP 201 reports post creation only; public publication status is unverified.
    The returned ``post_url`` prefers the editor link (``editUrl``) and falls back
    to the returned ``url``. This is a non-idempotent write: retrying may create
    an additional post, so avoid automatic retries.

    Args:
        markdown_path: Absolute path to the markdown file to publish.
        slug: Optional slug override. If omitted, derived from frontmatter or title.
    """
    payload = _assemble_payload(markdown_path)
    if slug:
        payload["slug"] = slug

    jwt = os.getenv("PM_ADMIN_JWT") or await _get_jwt_token()

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{BASE_URL}/admin/post/from-markdown",
            json=payload,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {jwt}"},
        )

    data = _parse_json_response(response)

    if response.status_code == 201:
        raw_post = data.get("data") if isinstance(data, dict) else None
        post = raw_post if isinstance(raw_post, dict) else {}
        raw_message = data.get("message") if isinstance(data, dict) else None
        message = _bound_text(raw_message, MAX_MESSAGE_CHARS) if raw_message else "Post created"
        return {
            "success": True,
            "message": message,
            "post_url": post.get("editUrl") or post.get("url") or "",
            "read_time_minutes": post.get("read_time_minutes"),
            "warnings": _bound_warnings(data.get("warnings") if isinstance(data, dict) else None),
        }

    if response.status_code == 401:
        raise RuntimeError(f"PM publish auth failed: {_format_error_detail(data, 'Invalid token')}")
    if response.status_code == 403:
        raise RuntimeError(f"PM publish forbidden: {_format_error_detail(data, 'Admin required')}")
    if response.status_code == 400:
        raise RuntimeError(f"PM publish validation error: {_format_error_detail(data, 'Bad request')}")

    detail = _format_error_detail(
        data,
        f"HTTP {response.status_code}",
        response_text=getattr(response, "text", None),
    )
    raise RuntimeError(f"PM publish failed ({response.status_code}): {detail}")


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
