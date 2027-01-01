"""Repairs issues for integrations and cards that are going to break.

Summary and individual alert issues are fixable directly in Repairs: users can
snooze (30 to 180 days), permanently ignore, trigger a local rescan, or copy a
secret-scrubbed GitHub issue draft.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote_plus

import voluptuous as vol
from homeassistant import const as ha_const
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    CONF_SNOOZE_DAYS,
    CONF_SNOOZE_DOMAINS,
    DOMAIN,
    ISSUE_ID,
    SNOOZE_DAYS_CHOICES,
    SNOOZE_DAYS_DEFAULT,
)
from .services import apply_suppression_options

LEARN_MORE_URL = "https://booyaka101.github.io/hass-breakage-radar/"

BROKEN_ISSUE_PREFIX = "broken_now_"
IMMINENT_ISSUE_PREFIX = "imminent_"
#: Cards get their own prefixes: a card and a domain could share a name, and
#: the wording differs ("card" vs "integration"). Deliberately not extensions
#: of the plain prefixes, so an integration domain that happens to start with
#: "card_" can never be mistaken for one.
BROKEN_CARD_PREFIX = "card_broken_"
IMMINENT_CARD_PREFIX = "card_imminent_"
BROKEN_BLUEPRINT_PREFIX = "blueprint_broken_"
IMMINENT_BLUEPRINT_PREFIX = "blueprint_imminent_"
BROKEN_CONFIG_PREFIX = "config_broken_"
IMMINENT_CONFIG_PREFIX = "config_imminent_"
ALERT_PREFIXES = (BROKEN_ISSUE_PREFIX, IMMINENT_ISSUE_PREFIX)
INDIVIDUAL_ISSUE_PREFIXES = (
    BROKEN_ISSUE_PREFIX,
    IMMINENT_ISSUE_PREFIX,
    BROKEN_CARD_PREFIX,
    IMMINENT_CARD_PREFIX,
    BROKEN_BLUEPRINT_PREFIX,
    IMMINENT_BLUEPRINT_PREFIX,
    BROKEN_CONFIG_PREFIX,
    IMMINENT_CONFIG_PREFIX,
)
_KIND_SINGULAR = {
    "integrations": "integration",
    "cards": "card",
    "blueprints": "blueprint",
    "config_yaml": "config",
}
_YAML_KINDS = frozenset({"blueprint", "blueprints", "config", "config_yaml"})
_SUMMARY_ALERT_BUCKETS = {
    "integrations": ("broken_now", "imminent"),
    "cards": ("broken_now_cards", "imminent_cards"),
    "blueprints": ("broken_now_blueprints", "imminent_blueprints"),
    "config_yaml": ("broken_now_config_yaml", "imminent_config_yaml"),
}
COMPONENT_ACTION_OPTIONS = ("snooze", "ignore", "rescan")

#: Keeps the summary description readable when a lot is scheduled.
MAX_SCHEDULE_LINES = 8
MAX_DOMAINS_PER_LINE = 6
MAX_SUMMARY_RESOLUTIONS = 4
MAX_DRAFT_FINDINGS = 5
PATCH_PACK_SCHEMA = 1
MAX_PATCH_PACK_DIFF_CHARS = 3500

# Issue titles are untrusted text inside Markdown link labels, not markup.
_MARKDOWN_ESCAPES = str.maketrans({char: f"\\{char}" for char in "\\[]()*_`<>"})

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # URL userinfo credentials
    (re.compile(r"(https?://)[^/@\s]+:[^/@\s]+@"), r"\1<redacted>@"),
    # Sensitive query parameters
    (
        re.compile(
            r"([?&](?:token|api_key|apikey|key|secret|password|access_token|auth)=)[^&\s#]+",
            re.IGNORECASE,
        ),
        r"\1<redacted>",
    ),
    # GitHub, OpenAI, Google, JWT, and Bearer/Basic tokens
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,})"), "<redacted-token>"),
    (re.compile(r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), "<redacted-auth>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b"), "<redacted-jwt>"),
    (re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"), "<redacted-key>"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "<redacted-key>"),
    # Generic key=value secrets
    (
        re.compile(
            r"\b(password|api_key|apikey|access_token|secret|token)\s*[:=]\s*['\"]?[^\s,'\";]{6,}['\"]?",
            re.IGNORECASE,
        ),
        r"\1=<redacted>",
    ),
    # Local absolute paths before custom_components/ or www/
    (
        re.compile(r"(?:[A-Za-z]:)?(?:[/\\][^/\s\\]+)+[/\\]((?:custom_components|www)[/\\][^\s`\"']+)"),
        r"\1",
    ),
    # Home/user directories
    (re.compile(r"(?:[A-Za-z]:\\Users\\[^\\\s]+|/(?:home|Users)/[^/\s]+)"), "<home>"),
    # Email addresses
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "<redacted-email>"),
)


def scrub_secrets(text: str) -> str:
    """Redact credentials, tokens, emails, and local user paths from text."""
    cleaned = text
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned.replace("\\", "/") if "custom_components\\" in cleaned or "www\\" in cleaned else cleaned


def build_issue_draft(
    report: dict[str, Any],
    name: str,
    kind: str,
    release: str,
    link: dict[str, Any] | None = None,
) -> str:
    """Build a secret-scrubbed Markdown GitHub issue draft for one warning."""
    if kind in _YAML_KINDS:
        return ""
    component_kind = "card" if kind in ("card", "cards") else "integration"
    installed_version = (
        (report.get("installed_versions") or {}).get(name, "")
        if component_kind == "integration"
        else ""
    )
    ha_version = getattr(ha_const, "__version__", "") or report.get("index_core_version") or "unknown"
    all_details = [
        d
        for d in (report.get("details") or [])
        if d.get("domain") == name and d.get("kind", "integration") == component_kind
    ]
    details = all_details[:MAX_DRAFT_FINDINGS]
    extra_count = len(all_details) - len(details)

    lines = [
        f"### Home Assistant {release} compatibility: `{name}`",
        "",
        f"- **Component:** `{name}` ({component_kind})",
        f"- **Installed version:** {installed_version or 'not detected'}",
        f"- **Home Assistant version:** {ha_version}",
        f"- **Target breaking release:** {release}",
    ]
    if details:
        lines.extend(["", "**Findings:**"])
        for detail in details:
            rel_file = scrub_secrets(str(detail.get("file") or ""))
            line_no = detail.get("line") or 0
            loc = f"`{rel_file}:{line_no}`" if rel_file and line_no else f"`{rel_file}`" if rel_file else ""
            rule_id = detail.get("rule_id") or ""
            msg = scrub_secrets(str(detail.get("message") or "")).strip()
            bullet = f"- `{rule_id}` (breaks in {detail.get('breaks_in', release)})"
            if loc:
                bullet += f" at {loc}"
            if msg:
                bullet += f": {msg}"
            lines.append(bullet)
            if learn_more := scrub_secrets(str(detail.get("learn_more") or "")):
                if learn_more.startswith("http"):
                    lines.append(f"  Reference: {learn_more}")
        if extra_count > 0:
            plural_s = "" if extra_count == 1 else "s"
            lines.append(
                f"- ...and {extra_count} more finding{plural_s} "
                "(see Breakage Radar diagnostics/panel)."
            )
    elif link and link.get("symbol"):
        lines.extend(["", f"**Deprecated symbol:** `{scrub_secrets(str(link['symbol']))}`"])

    draft = "\n".join(lines)
    return scrub_secrets(draft).replace("```", "'''")


def is_verified_patch_pack(pack: Any) -> bool:
    """True when ``pack`` is a schema-1 local Repairs patch pack with verified patches."""
    if not isinstance(pack, dict):
        return False
    if pack.get("schema") != PATCH_PACK_SCHEMA:
        return False
    if pack.get("kind") != "local_repairs_patch_pack":
        return False
    patches = pack.get("patches")
    if not isinstance(patches, list) or not patches:
        return False
    for patch in patches:
        if not isinstance(patch, dict):
            return False
        if not patch.get("path") or not patch.get("unified_diff"):
            return False
        verification = patch.get("verification")
        if not isinstance(verification, dict):
            return False
        if (
            verification.get("verified") is not True
            or verification.get("syntax_ok") is not True
            or verification.get("rescan_ok") is not True
            or verification.get("container_verified") is False
        ):
            return False
    return True


def extract_repair_patch_pack(
    report: dict[str, Any], name: str, kind: str = "integration"
) -> dict[str, Any] | None:
    """Return the verified local Repairs patch pack for ``name``, or None."""
    if kind in ("card", "cards") or kind in _YAML_KINDS:
        return None
    patch_packs = report.get("patch_packs")
    if not isinstance(patch_packs, dict):
        return None
    candidate = patch_packs.get(name)
    return candidate if is_verified_patch_pack(candidate) else None


def format_repair_patch_pack(pack: dict[str, Any] | None) -> str:
    """Format a verified local Repairs patch pack as secret-scrubbed Markdown."""
    if not is_verified_patch_pack(pack):
        return ""
    assert pack is not None
    patches = pack["patches"]
    cleared = [str(r) for r in (pack.get("cleared_rules") or ()) if r]
    backends = [str(b) for b in (pack.get("backends") or ()) if b]
    container_states = {
        (p.get("verification") or {}).get("container_verified") for p in patches
    }
    checks = ["AST syntax", "re-scan clear"]
    if True in container_states:
        checks.append("container check")

    file_count = len(patches)
    header = (
        f"**Verified local patch pack ({file_count} {plural(file_count, 'file')})**\n\n"
        f"Verified checks: {', '.join(checks)}"
    )
    if backends:
        header += f" (engine: {', '.join(backends)})"
    header += "."
    if cleared:
        rules_str = ", ".join(f"`{scrub_secrets(r)}`" for r in cleared[:MAX_DRAFT_FINDINGS])
        header += f" Clears: {rules_str}."

    diffs = "\n".join(str(p.get("unified_diff") or "").rstrip("\n") for p in patches)
    scrubbed_diff = scrub_secrets(diffs).replace("```", "'''")
    if len(scrubbed_diff) > MAX_PATCH_PACK_DIFF_CHARS:
        scrubbed_diff = (
            scrubbed_diff[:MAX_PATCH_PACK_DIFF_CHARS].rstrip()
            + "\n... (diff truncated; export full patch pack via breakage-radar-check --patch-pack-out)"
        )

    return (
        f"{header}\n\n"
        "Local-only patch preview (review and apply locally with `git apply`; "
        "Breakage Radar never opens unsolicited upstream PRs):\n\n"
        f"```diff\n{scrubbed_diff}\n```"
    )


def format_schedule(schedule: list[dict], only: set[str] | None = None) -> str:
    """A dated timeline of what breaks when, as a markdown list.

    A list rather than a code block because Home Assistant renders repair
    descriptions as markdown, and a fenced block scrolls sideways instead of
    wrapping, which hides the integration names on narrow screens.
    """
    lines: list[str] = []
    hidden = 0
    for group in schedule:
        domains = group.get("domains") or []
        if only is not None:
            domains = [d for d in domains if d in only]
        if not domains:
            continue
        if len(lines) >= MAX_SCHEDULE_LINES:
            hidden += len(domains)
            continue
        shown = domains[:MAX_DOMAINS_PER_LINE]
        names = ", ".join(f"`{name}`" for name in shown)
        if len(domains) > len(shown):
            names += f" and {len(domains) - len(shown)} more"
        date_label = f" ({group['release']})" if group.get("when") != "unscheduled" else ""
        lines.append(f"- **{group['due']}**{date_label}: {names}")
    if hidden:
        lines.append(f"- ...and {hidden} more further out.")
    return "\n".join(lines)


def plural(count: int, singular: str, plural_form: str | None = None) -> str:
    """``1 integration`` / ``9 integrations``, since a title cannot say (s)."""
    return singular if count == 1 else (plural_form or f"{singular}s")


def _release_label(hint: dict) -> str:
    return f"[tag {hint['tag']}]({hint['url']}) (integration version {hint['version']})"


def _release_evidence(hint: dict) -> str:
    symbol = (hint.get("symbol") or "").translate(_MARKDOWN_ESCAPES)
    finding = f"the finding for {symbol}" if symbol else "one flagged finding"
    return f"Radar did not detect {finding} in the source for {_release_label(hint)}."


def _closed_issue(report: dict) -> str:
    title = (report.get("title") or "").translate(_MARKDOWN_ESCAPES)
    reason = report.get("state_reason")
    closure = {
        "completed": "GitHub marks it completed, but that does not confirm a release contains a fix.",
        "not_planned": "GitHub marks it not planned.",
        "duplicate": "GitHub marks it as a duplicate. Check the linked issue for progress.",
    }.get(reason if isinstance(reason, str) else "", "Closure alone does not confirm a fix.")
    return f"It was reported and closed: [#{report['number']} {title}]({report['url']}). {closure}"


def _summary_resolutions(report: dict, integrations: set[str], cards: set[str]) -> str:
    """Show useful evidence even before a component gets its own Repairs card."""
    lines = []
    seen: set[tuple[str, str]] = set()
    for detail in report.get("details") or []:
        name = detail["domain"]
        kind = detail.get("kind", "integration")
        key = (kind, name)
        if key in seen or name not in (cards if kind == "card" else integrations):
            continue
        hint = detail.get("release_hint")
        issue = detail.get("upstream_report") or {}
        avail_update = detail.get("available_update_version")
        if hint:
            text = _release_evidence(hint)
        elif avail_update:
            text = f"Update {str(avail_update).translate(_MARKDOWN_ESCAPES)} is available in Home Assistant (rescan after updating to verify)."
        elif issue.get("state") == "closed":
            text = _closed_issue(issue)
        else:
            continue
        seen.add(key)
        suffix = " card" if kind == "card" else ""
        lines.append(f"- `{name}`{suffix}: {text}")
        if len(lines) == MAX_SUMMARY_RESOLUTIONS:
            break
    if not lines:
        return ""
    return (
        "\n\n**Upstream updates**\n\n"
        + "\n".join(lines)
        + "\n\nThe warnings still apply to the installed copies."
    )


def describe_links(link: dict | None) -> str:
    """Where to go next, as markdown.

    Deliberately points at *existing* reports rather than a blank issue form.
    Popular integrations have thousands of users; if each one files "this
    breaks in 2027.5" the maintainer gets the same issue over and over. A
    search for the deprecated symbol lands on the report if there is one, so
    the reader can add a reaction instead of a duplicate, and shows an empty
    result with a New issue button if there is not.
    """
    link = link or {}
    repo_url = (link.get("repo_url") or "").rstrip("/")
    repository = link.get("repository") or "the integration's repository"
    symbol = link.get("symbol") or ""
    learn_more = link.get("learn_more") or ""
    report = link.get("report") or {}
    title = (report.get("title") or "").translate(_MARKDOWN_ESCAPES)
    release_hint = link.get("release_hint")
    available_update = link.get("available_update_version")

    parts: list[str] = []
    if available_update:
        parts.append(
            f"Update `{available_update}` is available in Home Assistant. "
            "Install the update and run a local rescan to verify whether this warning clears."
        )
    if release_hint:
        parts.append(
            f"{_release_evidence(release_hint)} "
            "Check that version in Marketplace or HACS. The warning still applies to your installed copy."
        )
    if not repo_url and not release_hint:
        parts.append(
            "Check the integration's own repository for a newer release, and "
            "its issue tracker before reporting anything."
        )
    elif repo_url and link.get("archived"):
        parts.append(
            f"[{repository}]({repo_url}) is archived. "
            "Plan to replace this integration."
        )
    elif repo_url:
        if not release_hint:
            parts.append(
                f"First check [{repository} releases]({repo_url}/releases) for a version that fixes it."
            )
        if report and report.get("state") == "open":
            parts.append(
                f"It is already reported: [#{report['number']} "
                f"{title}]({report['url']}). Add a reaction there "
                "rather than opening another one."
            )
        elif report and report.get("state") == "closed":
            parts.append(_closed_issue(report))
        elif link.get("issues_enabled") is False:
            parts.append(
                "That repository does not accept issues, so there is nowhere "
                "to report it."
            )
        elif symbol:
            query = quote_plus(f"is:issue {symbol}")
            parts.append(
                f"Before filing, [see whether it is already "
                f"reported]({repo_url}/issues?q={query}). Adding a reaction to "
                "an existing report helps the maintainer more than another "
                "copy of it does."
            )
        else:
            parts.append(
                f"Check [the issue tracker]({repo_url}/issues) "
                "before reporting it, so the maintainer does not get duplicates."
            )
    if learn_more.startswith("http"):
        parts.append(f"[What Home Assistant is changing]({learn_more})")
    elif learn_more:
        parts.append(f"What Home Assistant is changing: `{learn_more}`")
    parts.append("After updating, choose **Scan now** on the Breakage Radar device to check again.")
    return "\n\n".join(parts)


def _unverified(report: dict, kind: str, name: str) -> bool:
    """An ignore is intentional; missing results from an incomplete check are not."""
    part = report.get("repair_verification", {}).get(kind, {})
    if name in report.get("repair_ignored_domains", report.get("ignored_domains", ())):
        return False
    return name in part.get("unchecked", ()) or part.get("discovery_incomplete", False)


def _same_installation(report: dict, kind: str, name: str, verified_version: str) -> bool:
    """Do not carry a warning about a known older version over to its replacement."""
    installed = (report.get("installed_versions") or {}).get(name)
    return kind != "integrations" or not (verified_version and installed) or installed == verified_version


def _with_scan_note(previous: str) -> str:
    note = (
        "\n\n**Not yet rechecked:** The latest scan could not verify this warning. "
        "Open Upgrade preview on the Breakage Radar service page to see what could be checked."
    )
    return previous if previous.endswith(note) else previous + note


def _retain_issue(hass: HomeAssistant, issue_id: str, issue) -> None:
    """Keep a live warning, or leave a stored dismissal alone until a new finding."""
    # Home Assistant only stores the dismissal for nonpersistent issues.
    if (
        issue is None or issue.severity is None or issue.translation_key is None
        or not (issue.data or {}).get("local_evidence")
    ):
        return
    placeholders = dict(issue.translation_placeholders or {})
    placeholders["where"] = _with_scan_note(placeholders.get("where", ""))
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        is_persistent=False,
        severity=issue.severity,
        translation_key=issue.translation_key,
        translation_placeholders=placeholders,
        learn_more_url=issue.learn_more_url,
        data=issue.data,
    )


def _describe_local_yaml(report: dict[str, Any], name: str, kind: str) -> str:
    """Build local-file remediation guidance for blueprint and config YAML findings."""
    target_kind = _KIND_SINGULAR.get(kind, kind)
    matches = [
        d
        for d in (report.get("details") or ())
        if isinstance(d, dict) and d.get("domain") == name and d.get("kind") == target_kind
    ]
    lines: list[str] = []
    for detail in matches[:MAX_DRAFT_FINDINGS]:
        rel_file = scrub_secrets(str(detail.get("file") or name))
        line_no = detail.get("line") or 0
        loc = f"`{rel_file}:{line_no}`" if line_no else f"`{rel_file}`"
        rule_id = scrub_secrets(str(detail.get("rule_id") or ""))
        msg = scrub_secrets(str(detail.get("message") or "")).strip()
        bullet = f"- `{rule_id}` at {loc}" if rule_id else f"- {loc}"
        if msg:
            bullet += f": {msg}"
        lines.append(bullet)
        learn_more = str(detail.get("learn_more") or "")
        if learn_more.startswith("http"):
            lines.append(f"  [What Home Assistant is changing]({learn_more})")
    extra = len(matches) - MAX_DRAFT_FINDINGS
    if extra > 0:
        lines.append(f"- ...and {extra} more {plural(extra, 'finding')} (see diagnostics or panel).")
    parts = ["\n".join(lines)] if lines else []
    if kind == "blueprints":
        parts.append(
            "Check whether the blueprint author published an updated version, or edit the local YAML file directly."
        )
    else:
        parts.append("Update the affected YAML configuration file before upgrading.")
    parts.append("After updating the file, choose **Scan now** on the Breakage Radar device to check again.")
    return "\n\n".join(parts)


def _alert_payload(
    report: dict[str, Any],
    name: str,
    kind: str,
    release: str,
    link: dict[str, Any],
) -> tuple[str, str, dict[str, Any] | None]:
    """Return ``(where_markdown, issue_draft, patch_pack)`` for one alert issue."""
    if kind in _YAML_KINDS:
        return _describe_local_yaml(report, name, kind), "", None
    where = describe_links(link)
    patch_pack = extract_repair_patch_pack(report, name, kind)
    patch_md = format_repair_patch_pack(patch_pack)
    if patch_md:
        where = f"{where}\n\n{patch_md}"
    return where, build_issue_draft(report, name, kind, release, link), patch_pack


@callback
def _async_sync_alert_issues(hass: HomeAssistant, report: dict) -> None:
    """One card per integration, card, blueprint, or YAML file needing attention.

    Everything further out stays in the single summary issue, because Repairs
    has no snooze and a wall of undismissable year-ahead cards just trains
    people to ignore the panel.
    """
    broken: dict[str, str] = report.get("broken_now") or {}
    imminent: dict[str, dict] = report.get("imminent") or {}
    broken_cards: dict[str, str] = report.get("broken_now_cards") or {}
    imminent_cards: dict[str, dict] = report.get("imminent_cards") or {}
    broken_blueprints: dict[str, str] = report.get("broken_now_blueprints") or {}
    imminent_blueprints: dict[str, dict] = report.get("imminent_blueprints") or {}
    broken_config: dict[str, str] = report.get("broken_now_config_yaml") or {}
    imminent_config: dict[str, dict] = report.get("imminent_config_yaml") or {}
    links: dict[str, dict] = report.get("links") or {}
    card_links: dict[str, dict] = report.get("card_links", links)
    installed = report.get("installed_versions") or {}
    due_by_release = {
        group["release"]: group["due"] for group in report.get("schedule") or []
    }

    for prefix, bucket, key, kind in (
        (BROKEN_ISSUE_PREFIX, broken, "integration_broken", "integrations"),
        (BROKEN_CARD_PREFIX, broken_cards, "card_broken", "cards"),
        (BROKEN_BLUEPRINT_PREFIX, broken_blueprints, "blueprint_broken", "blueprints"),
        (BROKEN_CONFIG_PREFIX, broken_config, "config_broken", "config_yaml"),
    ):
        for name, release in bucket.items():
            link = (card_links if prefix == BROKEN_CARD_PREFIX else links).get(name, {}) if kind not in _YAML_KINDS else {}
            where, issue_draft, patch_pack = _alert_payload(report, name, kind, str(release), link)
            placeholders = {
                "domain": name,
                "release": str(release),
                "where": _with_scan_note(where) if _unverified(report, kind, name) else where,
            }
            if prefix == BROKEN_ISSUE_PREFIX:
                placeholders["installed_version"] = (installed.get(name) or "Not detected").translate(_MARKDOWN_ESCAPES)
            if kind not in _YAML_KINDS:
                placeholders["issue_draft"] = issue_draft
            ir.async_create_issue(
                hass,
                DOMAIN,
                f"{prefix}{name}",
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.ERROR,
                data={
                    "local_evidence": True,
                    "verified_version": (installed.get(name) or "") if kind == "integrations" else "",
                    "domain": name,
                    "kind": _KIND_SINGULAR[kind],
                    "release": str(release),
                    **({"has_patch_pack": True} if patch_pack else {}),
                },
                translation_key=key,
                translation_placeholders=placeholders,
                learn_more_url=link.get("repo_url") or LEARN_MORE_URL,
            )

    for prefix, bucket, key, kind in (
        (IMMINENT_ISSUE_PREFIX, imminent, "integration_imminent", "integrations"),
        (IMMINENT_CARD_PREFIX, imminent_cards, "card_imminent", "cards"),
        (IMMINENT_BLUEPRINT_PREFIX, imminent_blueprints, "blueprint_imminent", "blueprints"),
        (IMMINENT_CONFIG_PREFIX, imminent_config, "config_imminent", "config_yaml"),
    ):
        for name, entry in bucket.items():
            link = (card_links if prefix == IMMINENT_CARD_PREFIX else links).get(name, {}) if kind not in _YAML_KINDS else {}
            release = str(entry.get("release", ""))
            days = max(int(entry.get("days", 0)), 0)
            where, issue_draft, patch_pack = _alert_payload(report, name, kind, release, link)
            placeholders = {
                "domain": name,
                "release": release,
                "days": str(days),
                "day_word": plural(days, "day"),
                "due": due_by_release.get(release, release),
                "where": _with_scan_note(where) if _unverified(report, kind, name) else where,
            }
            if prefix == IMMINENT_ISSUE_PREFIX:
                placeholders["installed_version"] = (installed.get(name) or "Not detected").translate(_MARKDOWN_ESCAPES)
            if kind not in _YAML_KINDS:
                placeholders["issue_draft"] = issue_draft
            ir.async_create_issue(
                hass,
                DOMAIN,
                f"{prefix}{name}",
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                data={
                    "local_evidence": True,
                    "verified_version": (installed.get(name) or "") if kind == "integrations" else "",
                    "domain": name,
                    "kind": _KIND_SINGULAR[kind],
                    "release": release,
                    **({"has_patch_pack": True} if patch_pack else {}),
                },
                translation_key=key,
                translation_placeholders=placeholders,
                learn_more_url=link.get("repo_url") or LEARN_MORE_URL,
            )

    async_get = getattr(ir, "async_get", None)
    if async_get is None:
        return
    registry = async_get(hass)
    for issue_domain, issue_id in list(getattr(registry, "issues", {})):
        if issue_domain != DOMAIN:
            continue
        for prefix, kind, current, other_alerts, summarised in (
            (BROKEN_CARD_PREFIX, "cards", broken_cards, imminent_cards, "summarised_cards"),
            (IMMINENT_CARD_PREFIX, "cards", imminent_cards, broken_cards, "summarised_cards"),
            (BROKEN_BLUEPRINT_PREFIX, "blueprints", broken_blueprints, imminent_blueprints, "summarised_blueprints"),
            (IMMINENT_BLUEPRINT_PREFIX, "blueprints", imminent_blueprints, broken_blueprints, "summarised_blueprints"),
            (BROKEN_CONFIG_PREFIX, "config_yaml", broken_config, imminent_config, "summarised_config_yaml"),
            (IMMINENT_CONFIG_PREFIX, "config_yaml", imminent_config, broken_config, "summarised_config_yaml"),
            (BROKEN_ISSUE_PREFIX, "integrations", broken, imminent, "summarised_domains"),
            (IMMINENT_ISSUE_PREFIX, "integrations", imminent, broken, "summarised_domains"),
        ):
            if issue_id.startswith(prefix):
                name = issue_id[len(prefix):]
                if name not in current:
                    if (
                        name not in other_alerts and name not in (report.get(summarised) or ())
                        and _unverified(report, kind, name)
                    ):
                        issue = registry.async_get_issue(DOMAIN, issue_id)
                        evidence = (issue.data or {}) if issue else {}
                        if evidence.get("local_evidence") and _same_installation(
                            report, kind, name, evidence.get("verified_version", ""),
                        ):
                            _retain_issue(hass, issue_id, issue)
                        elif issue and issue.severity is not None:
                            ir.async_delete_issue(hass, DOMAIN, issue_id)
                    else:
                        ir.async_delete_issue(hass, DOMAIN, issue_id)
                break


@callback
def async_sync_issue(hass: HomeAssistant, report: dict) -> None:
    """Create, update or clear the Breakage Radar repairs issues."""
    if report.get("upgrade_preview", {}).get("status") == "scanning":
        return
    _async_sync_alert_issues(hass, report)

    summarised = report.get("summarised_domains") or []
    summarised_cards = report.get("summarised_cards") or []
    summarised_blueprints = report.get("summarised_blueprints") or []
    summarised_config = report.get("summarised_config_yaml") or []
    everything = (
        set(summarised)
        | set(summarised_cards)
        | set(summarised_blueprints)
        | set(summarised_config)
    )
    installed = report.get("installed_versions") or {}
    # A string records the exact integration version; 2 means version not known.
    members = {f"integrations:{name}": installed.get(name) or 2 for name in summarised}
    members.update((f"cards:{name}", 2) for name in summarised_cards)
    members.update((f"blueprints:{name}", 2) for name in summarised_blueprints)
    members.update((f"config_yaml:{name}", 2) for name in summarised_config)
    retained = []
    if report.get("repair_verification") and (registry := ir.async_get(hass)):
        previous = registry.async_get_issue(DOMAIN, ISSUE_ID)
        if previous and previous.data:
            for member in previous.data.keys() - members.keys():
                kind, _, name = member.partition(":")
                own_alerts = _SUMMARY_ALERT_BUCKETS.get(kind, ("broken_now_cards", "imminent_cards"))
                # v1.24 and earlier used 1 even for public-index-only warnings.
                evidence = previous.data[member]
                version = evidence if isinstance(evidence, str) else ""
                if (
                    (evidence == 2 or version) and _unverified(report, kind, name)
                    and _same_installation(report, kind, name, version)
                    and not any(name in report.get(bucket, {}) for bucket in own_alerts)
                ):
                    retained.append((kind, name))
                    members[member] = evidence
    if not members:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_ID)
        return

    schedule = report.get("schedule") or []
    remaining = [
        group
        for group in schedule
        if any(domain in everything for domain in group.get("domains") or [])
    ]
    first = remaining[0] if remaining else None

    integration_count = sum(member.startswith("integrations:") for member in members)
    card_count = sum(member.startswith("cards:") for member in members)
    blueprint_count = sum(member.startswith("blueprints:") for member in members)
    config_count = sum(member.startswith("config_yaml:") for member in members)
    present_kinds = [
        (singular, plural_label, count)
        for singular, plural_label, count in (
            ("integration", "integrations", integration_count),
            ("Lovelace card", "cards", card_count),
            ("blueprint", "blueprints", blueprint_count),
            ("YAML file", "YAML files", config_count),
        )
        if count
    ]
    if len(present_kinds) == 1:
        singular, _, count = present_kinds[0]
        noun = plural(count, singular)
    elif len(present_kinds) == 2:
        noun = f"{present_kinds[0][1]} and {present_kinds[1][1]}"
    else:
        noun = ", ".join(p[1] for p in present_kinds[:-1]) + f" and {present_kinds[-1][1]}"

    resolutions = _summary_resolutions(report, set(summarised), set(summarised_cards))
    unverified = any(_unverified(report, *member.split(":", 1)) for member in members)
    if unverified:
        resolutions = _with_scan_note(resolutions)
    if retained:
        suffixes = {"cards": " (card)", "blueprints": " (blueprint)", "config_yaml": " (YAML)"}
        names = ", ".join(
            name.translate(_MARKDOWN_ESCAPES) + suffixes.get(kind, "")
            for kind, name in sorted(retained)
        )
        resolutions += f"\n\n**Previous warnings awaiting a recheck:** {names}."
    schedule_md = format_schedule(schedule, only=everything)
    if not schedule_md:
        resolutions = resolutions.lstrip("\n")
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_ID,
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        data=members,
        translation_key="integrations_affected_incomplete" if unverified or any(
            group.get("when") == "unscheduled" for group in remaining
        ) else "integrations_affected",
        translation_placeholders={
            "count": str(len(members)),
            "noun": noun,
            "verb": "uses" if len(members) == 1 else "use",
            "earliest": first["release"] if first else "a future release",
            "earliest_due": first["due"] if first else "",
            "schedule": schedule_md,
            "resolution_summary": resolutions,
            "window": str(report.get("alert_window_days") or 0),
            "board_url": LEARN_MORE_URL,
        },
        learn_more_url=LEARN_MORE_URL,
    )


class _BaseRadarRepairFlow(RepairsFlow):
    """Shared suppression and rescan helpers for Breakage Radar repair flows."""

    def __init__(self, data: dict[str, Any] | None) -> None:
        self._data = data or {}

    def _entry_and_coordinator(self) -> tuple[Any, Any]:
        entries = self.hass.config_entries.async_entries(DOMAIN)
        entry = entries[0] if entries else None
        coordinator = (
            self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
            if entry is not None
            else None
        )
        return entry, coordinator

    def _issue_placeholders(self) -> dict[str, str]:
        if (registry := getattr(ir, "async_get", lambda _: None)(self.hass)) is not None:
            issue = registry.async_get_issue(DOMAIN, self.issue_id)
            if issue is not None:
                return dict(issue.translation_placeholders or {})
        return {}

    def _apply_actions(
        self,
        entry: Any,
        coordinator: Any,
        *,
        ignore: list[str],
        snooze: list[str],
        snooze_days: int,
        rescan: bool,
    ) -> None:
        updated = False
        if (ignore or snooze) and entry is not None:
            options = apply_suppression_options(
                entry.options,
                ignore=ignore,
                snooze=snooze,
                snooze_days=snooze_days,
            )
            # Updating options triggers the entry reload listener, which
            # rebuilds Repairs with only the remaining warnings and runs a scan.
            self.hass.config_entries.async_update_entry(entry, options=options)
            updated = True
        if rescan and not updated and coordinator is not None:
            self.hass.async_create_task(coordinator.async_request_scan())

    @staticmethod
    def _snooze_days_selector() -> SelectSelector:
        return SelectSelector(
            SelectSelectorConfig(
                options=[str(days) for days in SNOOZE_DAYS_CHOICES],
                mode=SelectSelectorMode.DROPDOWN,
                translation_key=CONF_SNOOZE_DAYS,
            )
        )


    async def _run_init_step(
        self,
        user_input: dict[str, Any] | None,
        *,
        extract_actions: Any,
        build_placeholders: Any,
        build_schema: Any,
    ) -> dict[str, Any]:
        entry, coordinator = self._entry_and_coordinator()
        errors: dict[str, str] = {}

        if user_input is not None:
            ignore, snooze, rescan = extract_actions(user_input)
            if not ignore and not snooze and not rescan:
                errors["base"] = "no_action_selected"
            else:
                self._apply_actions(
                    entry,
                    coordinator,
                    ignore=ignore,
                    snooze=snooze,
                    snooze_days=int(user_input.get(CONF_SNOOZE_DAYS, SNOOZE_DAYS_DEFAULT)),
                    rescan=rescan,
                )
                return self.async_create_entry(data={})

        return self.async_show_form(
            step_id="init",
            data_schema=build_schema(coordinator),
            description_placeholders=build_placeholders(coordinator),
            errors=errors,
        )


class ManageWarningsRepairFlow(_BaseRadarRepairFlow):
    """Let users ignore, snooze, or rescan directly from the summary Repair."""

    def _open_items(self, coordinator: Any) -> list[str]:
        names = {
            key.split(":", 1)[1]
            for key in self._data
            if ":" in key
        }
        if not names and coordinator is not None:
            report = getattr(coordinator, "data", None) or {}
            names.update(report.get("summarised_domains") or ())
            names.update(report.get("summarised_cards") or ())
            names.update(report.get("summarised_blueprints") or ())
            names.update(report.get("summarised_config_yaml") or ())
        return sorted(names)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Manage the open warnings listed in the summary Repair."""
        def _extract(inp: dict[str, Any]) -> tuple[list[str], list[str], bool]:
            return (
                list(inp.get("ignore_domains") or ()),
                list(inp.get(CONF_SNOOZE_DOMAINS) or ()),
                bool(inp.get("rescan")),
            )

        def _schema(coordinator: Any) -> vol.Schema:
            options_list = self._open_items(coordinator)
            return vol.Schema(
                {
                    vol.Optional("ignore_domains", default=[]): SelectSelector(
                        SelectSelectorConfig(
                            options=options_list,
                            multiple=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(CONF_SNOOZE_DOMAINS, default=[]): SelectSelector(
                        SelectSelectorConfig(
                            options=options_list,
                            multiple=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(CONF_SNOOZE_DAYS, default=str(SNOOZE_DAYS_DEFAULT)): self._snooze_days_selector(),
                    vol.Optional("rescan", default=False): bool,
                }
            )

        return await self._run_init_step(
            user_input,
            extract_actions=_extract,
            build_placeholders=lambda _coord: self._issue_placeholders(),
            build_schema=_schema,
        )


class ComponentWarningRepairFlow(_BaseRadarRepairFlow):
    """Let users snooze, ignore, rescan, or copy an issue draft from an alert Repair."""

    def __init__(self, issue_id: str, data: dict[str, Any] | None) -> None:
        super().__init__(data)
        self._target_issue_id = issue_id

    def _target_identity(self) -> tuple[str, str]:
        if name := str(self._data.get("domain") or ""):
            return name, str(self._data.get("kind") or "integration")
        issue_id = self.issue_id or self._target_issue_id
        for prefix, kind in (
            (BROKEN_CARD_PREFIX, "card"),
            (IMMINENT_CARD_PREFIX, "card"),
            (BROKEN_BLUEPRINT_PREFIX, "blueprint"),
            (IMMINENT_BLUEPRINT_PREFIX, "blueprint"),
            (BROKEN_CONFIG_PREFIX, "config"),
            (IMMINENT_CONFIG_PREFIX, "config"),
            (BROKEN_ISSUE_PREFIX, "integration"),
            (IMMINENT_ISSUE_PREFIX, "integration"),
        ):
            if issue_id.startswith(prefix):
                return issue_id[len(prefix) :], kind
        return "", "integration"

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Manage an individual broken or imminent Repair."""
        domain, kind = self._target_identity()

        def _extract(inp: dict[str, Any]) -> tuple[list[str], list[str], bool]:
            action = str(inp.get("action") or "").strip()
            rescan = bool(inp.get("rescan")) or action == "rescan"
            ignore = [domain] if action == "ignore" and domain else []
            snooze = [domain] if action == "snooze" and domain else []
            return ignore, snooze, rescan

        def _placeholders(coordinator: Any) -> dict[str, str]:
            placeholders = self._issue_placeholders()
            report = getattr(coordinator, "data", None) or {}
            if kind not in _YAML_KINDS and "issue_draft" not in placeholders:
                release = str(self._data.get("release") or placeholders.get("release") or "")
                link = (
                    (report.get("card_links") or {}) if kind == "card" else (report.get("links") or {})
                ).get(domain, {})
                placeholders["issue_draft"] = build_issue_draft(report, domain, kind, release, link)
            return placeholders

        def _schema(_coordinator: Any) -> vol.Schema:
            return vol.Schema(
                {
                    vol.Optional("action"): SelectSelector(
                        SelectSelectorConfig(
                            options=list(COMPONENT_ACTION_OPTIONS),
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key="component_repair_action",
                        )
                    ),
                    vol.Optional(CONF_SNOOZE_DAYS, default=str(SNOOZE_DAYS_DEFAULT)): self._snooze_days_selector(),
                    vol.Optional("rescan", default=False): bool,
                }
            )

        return await self._run_init_step(
            user_input,
            extract_actions=_extract,
            build_placeholders=_placeholders,
            build_schema=_schema,
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create a repair flow for a Breakage Radar summary or alert issue."""
    if issue_id == ISSUE_ID:
        return ManageWarningsRepairFlow(data)
    if issue_id.startswith(INDIVIDUAL_ISSUE_PREFIXES):
        return ComponentWarningRepairFlow(issue_id, data)
    raise NotImplementedError(f"No repair flow for issue {issue_id}")
