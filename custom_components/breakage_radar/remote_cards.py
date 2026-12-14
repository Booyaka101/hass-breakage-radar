"""Opt-in GitHub source archive fetcher for minified-only Marketplace/HACS cards."""

from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any

import aiohttp

from .const import FETCH_TIMEOUT

#: Ceiling for a single downloaded GitHub repository tarball (64 MiB).
MAX_REMOTE_TARBALL_BYTES = 64 * 1024 * 1024

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/+~-]+$")


def valid_repo_slug(full_name: str) -> bool:
    """True when ``full_name`` is a safe ``owner/repo`` slug without path traversal."""
    if not isinstance(full_name, str) or not _REPO_SLUG_RE.fullmatch(full_name):
        return False
    owner, repo = full_name.split("/", 1)
    return owner not in {".", ".."} and repo not in {".", ".."}


def candidate_card_refs(version: str, installed_commit: str = "") -> list[str]:
    """Return safe GitHub git refs for an installed card version/commit."""
    refs: list[str] = []
    ver = (version or "").strip()
    commit = (installed_commit or "").strip()

    if ver and _SAFE_REF_RE.fullmatch(ver) and ".." not in ver:
        if _COMMIT_SHA_RE.fullmatch(ver):
            refs.append(ver)
        else:
            refs.append(f"refs/tags/{ver}")
            if not ver.startswith("v"):
                refs.append(f"refs/tags/v{ver}")
            elif len(ver) > 1:
                refs.append(f"refs/tags/{ver.lstrip('v')}")
    if commit and _COMMIT_SHA_RE.fullmatch(commit):
        refs.append(commit)

    seen: set[str] = set()
    return [ref for ref in refs if not (ref in seen or seen.add(ref))]


def _parse_retry_after(headers: Any, default_seconds: int = 900) -> int:
    raw = None
    if headers is not None and hasattr(headers, "get"):
        raw = headers.get("Retry-After")
    if raw is not None:
        try:
            seconds = int(str(raw).strip())
            return max(60, min(seconds, 3600))
        except ValueError:
            pass
    return default_seconds


async def _read_bounded_body(response: Any, max_bytes: int) -> bytes | None:
    content = getattr(response, "content", None)
    if content is not None and hasattr(content, "iter_chunked"):
        chunks: list[bytes] = []
        total = 0
        async for chunk in content.iter_chunked(65536):
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    if hasattr(response, "read"):
        data = await response.read()
        return data if len(data) <= max_bytes else None
    return None


async def async_fetch_card_archive(
    session: Any,
    full_name: str,
    refs: list[str],
    *,
    github_token: str = "",
    max_bytes: int = MAX_REMOTE_TARBALL_BYTES,
    timeout_seconds: int = FETCH_TIMEOUT,
) -> dict[str, Any]:
    """Download the first matching GitHub archive for ``full_name`` across ``refs``.

    Returns a structured status dict: ``{"status": "ok"|"not_found"|"rate_limited"|
    "auth_error"|"error", "body": bytes, "ref": str, "retry_after": int, "reason": str}``.
    """
    if session is None or not valid_repo_slug(full_name) or not refs:
        return {
            "status": "error",
            "body": b"",
            "ref": "",
            "retry_after": 0,
            "reason": "Missing HTTP session or valid repository reference",
        }

    headers: dict[str, str] = {"User-Agent": "BreakageRadar"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
        headers["Accept"] = "application/vnd.github+json"

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    for ref in refs:
        if github_token:
            url = f"https://api.github.com/repos/{full_name}/tarball/{ref}"
        else:
            url = f"https://codeload.github.com/{full_name}/tar.gz/{ref}"
        try:
            async with session.get(
                url,
                timeout=timeout,
                headers=headers,
                allow_redirects=True,
            ) as response:
                status = response.status
                resp_headers = getattr(response, "headers", None) or {}
                if status == 200:
                    body = await _read_bounded_body(response, max_bytes)
                    if body is None:
                        return {
                            "status": "error",
                            "body": b"",
                            "ref": ref,
                            "retry_after": 0,
                            "reason": f"GitHub archive for {full_name}@{ref.removeprefix('refs/tags/')} exceeds {max_bytes // (1024 * 1024)} MB cap",
                        }
                    return {
                        "status": "ok",
                        "body": body,
                        "ref": ref,
                        "retry_after": 0,
                        "reason": "",
                    }
                if status == 404:
                    continue
                if _is_rate_limit_response(status, resp_headers):
                    retry_after = _parse_retry_after(resp_headers)
                    return {
                        "status": "rate_limited",
                        "body": b"",
                        "ref": ref,
                        "retry_after": retry_after,
                        "reason": f"GitHub rate limit reached fetching {full_name}; retry later or add a GitHub token",
                    }
                if status in (401, 403):
                    return {
                        "status": "auth_error",
                        "body": b"",
                        "ref": ref,
                        "retry_after": 0,
                        "reason": f"GitHub rejected access to {full_name} (HTTP {status})",
                    }
                return {
                    "status": "error",
                    "body": b"",
                    "ref": ref,
                    "retry_after": 0,
                    "reason": f"GitHub returned HTTP {status} for {full_name}",
                }
        except (TimeoutError, aiohttp.ClientError) as err:
            return {
                "status": "error",
                "body": b"",
                "ref": ref,
                "retry_after": 0,
                "reason": f"Could not fetch GitHub archive for {full_name}: {err}",
            }

    return {
        "status": "not_found",
        "body": b"",
        "ref": refs[0],
        "retry_after": 0,
        "reason": f"GitHub source archive not found for {full_name}@{refs[0].removeprefix('refs/tags/')}",
    }


_JS_ASSET_SUFFIXES = (".js", ".mjs", ".cjs")
_MAX_RELEASE_JSON_BYTES = 2 * 1024 * 1024


def _is_rate_limit_response(status: int, headers: Any) -> bool:
    return status == 429 or (
        status == 403
        and (
            headers.get("X-RateLimit-Remaining") == "0"
            or "Retry-After" in headers
        )
    )


async def async_fetch_release_asset_hashes(
    session: Any,
    full_name: str,
    ref: str,
    *,
    github_token: str = "",
    timeout_seconds: int = FETCH_TIMEOUT,
) -> dict[str, str] | None:
    """Return ``{asset_name.lower(): hex[:16]}`` for JS release assets, or ``None`` if rate-limited."""
    if (
        session is None
        or not valid_repo_slug(full_name)
        or not isinstance(ref, str)
        or not ref.startswith("refs/tags/")
    ):
        return {}
    tag = ref.removeprefix("refs/tags/")
    if not tag:
        return {}

    encoded_tag = urllib.parse.quote(tag, safe="")
    url = f"https://api.github.com/repos/{full_name}/releases/tags/{encoded_tag}"
    headers: dict[str, str] = {
        "User-Agent": "BreakageRadar",
        "Accept": "application/vnd.github+json",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    try:
        async with session.get(
            url,
            timeout=timeout,
            headers=headers,
            allow_redirects=True,
        ) as response:
            status = response.status
            resp_headers = getattr(response, "headers", None) or {}
            if _is_rate_limit_response(status, resp_headers):
                _parse_retry_after(resp_headers)
                return None
            if status != 200:
                return {}
            body = await _read_bounded_body(response, _MAX_RELEASE_JSON_BYTES)
            if body is None:
                return {}
    except (TimeoutError, aiohttp.ClientError):
        return {}

    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    assets = payload.get("assets")
    if not isinstance(assets, list):
        return {}

    hashes: dict[str, str] = {}
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip().lower()
        digest = str(asset.get("digest") or "").strip().lower()
        if not name.endswith(_JS_ASSET_SUFFIXES) or not digest.startswith("sha256:"):
            continue
        hex_part = digest.removeprefix("sha256:")
        if len(hex_part) >= 16 and all(ch in "0123456789abcdef" for ch in hex_part[:16]):
            hashes[name] = hex_part[:16]
    return dict(sorted(hashes.items())[:64])
