/* Breakage Radar zero-build admin sidebar panel (<breakage-radar-panel>). */

const PREVIEW_LABELS = {
  scanning: "Checking installed code",
  action_needed: "Blockers found",
  action_needed_incomplete: "Blockers found (coverage incomplete)",
  incomplete: "Check incomplete",
  no_known_blockers: "No known blockers",
  no_blockers_limited: "No blockers found in available checks",
  index_stale: "Index is out of date",
  index_unavailable: "Could not download index",
};

const WHEN_LABELS = {
  broken_now: "Broken now",
  imminent: "Imminent",
  upcoming: "Upcoming",
  unscheduled: "Unscheduled",
  unconfirmed: "Unconfirmed",
};

const COVERAGE_STATE_META = {
  complete: { label: "Complete", badgeClass: "badge-success" },
  limited: { label: "Limited", badgeClass: "badge-warn" },
  stale: { label: "Out of date", badgeClass: "badge-warn" },
  failed: { label: "Check failed", badgeClass: "badge-error" },
  checking: { label: "Checking", badgeClass: "badge-info" },
};

const GAP_STATE_META = {
  not_checked: { label: "Not checked", badgeClass: "badge-error" },
  partial_local: { label: "Partially checked", badgeClass: "badge-warn" },
  public_index_only: {
    label: "Public index only (not checked locally)",
    badgeClass: "badge-info",
  },
};

const INDEX_MATCH_LABELS = {
  hash_match: "Public source verified (hash match)",
  hash_mismatch: "Public index: hash mismatch",
  name_only: "Public source passed (name match)",
  unverified: "Public index: unverified (minified)",
  ambiguous: "Public index: ambiguous match",
  zero_files: "Public index: 0 files scanned",
  stale: "Public index: out of date",
  none: "Public index: no match",
};

const INDEX_MATCH_BADGES = {
  hash_match: "badge-info",
  name_only: "badge-info",
  hash_mismatch: "badge-warn",
  unverified: "badge-warn",
  ambiguous: "badge-warn",
  none: "badge-muted",
  zero_files: "badge-muted",
  stale: "badge-muted",
};

const NEXT_STEP_LABELS = {
  wait_for_scan: "Wait for the scan to finish",
  review_blockers: "Review blockers in the findings table below",
  recheck_after_updates: "Rescan after updating integrations or cards",
  choose_target: "Target release is not set; choose a release in Options",
  retry_download: "Index download failed; check connectivity and rescan",
  wait_for_index: "Index is out of date; try Rescan later",
  check_logs: "Local check failed; inspect Home Assistant logs",
  update_radar: "Unsupported rule; check for a Breakage Radar update",
  review_unchecked_files: "Review coverage gaps below before upgrading",
  review_unknown_deadlines: "Some findings have unknown deadlines; review details below",
  rescan: "No current local check; press Rescan",
  inventory_changed: "Installed components changed; press Rescan",
  review_unconfirmed: "Review unconfirmed matches below",
};

function normalizeKind(rawKind) {
  return (
    rawKind === "card"
    || rawKind === "blueprint"
    || rawKind === "config"
  )
    ? rawKind
    : "integration";
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function safeWebUrl(value) {
  if (typeof value !== "string" || !value) {
    return "";
  }
  try {
    const parsed = new URL(value);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.href;
    }
  } catch {
    return "";
  }
  return "";
}

function formatShortTimestamp(iso, fallback = "Not yet") {
  if (!iso || typeof iso !== "string") {
    return fallback;
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return date.toLocaleString();
}

function scrubDraftText(text) {
  let cleaned = String(text ?? "")
    .replace(/(https?:\/\/)[^/@\s]+:[^/@\s]+@/g, "$1<redacted>@")
    .replace(/([?&](?:token|api_key|apikey|key|secret|password|access_token|auth)=)[^&\s#]+/gi, "$1<redacted>")
    .replace(/\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,})/g, "<redacted-token>")
    .replace(/\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}/gi, "<redacted-auth>")
    .replace(/\beyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b/g, "<redacted-jwt>")
    .replace(/\bsk-[A-Za-z0-9]{16,}\b/g, "<redacted-key>")
    .replace(/\bAIza[0-9A-Za-z_-]{20,}\b/g, "<redacted-key>")
    .replace(/\b(password|api_key|apikey|access_token|secret|token)\s*[:=]\s*['"]?[^\s,'";]{6,}['\"]?/gi, "$1=<redacted>")
    .replace(/(?:[A-Za-z]:)?(?:[/\\][^/\s\\]+)+[/\\]((?:custom_components|www)[/\\][^\s`"']+)/g, "$1")
    .replace(/(?:[A-Za-z]:\\Users\\[^\\\s]+|\/(?:home|Users)\/[^/\s]+)/g, "<home>")
    .replace(/\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g, "<redacted-email>");
  if (cleaned.includes("custom_components\\") || cleaned.includes("www\\")) {
    cleaned = cleaned.replaceAll("\\", "/");
  }
  return cleaned;
}

class BreakageRadarPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._narrow = false;
    this._payload = null;
    this._loading = false;
    this._pendingRefresh = false;
    this._remoteProvenanceOpen = false;
    this._copiedKey = "";
    this._error = "";
    this._notice = "";
    this._busyAction = "";
    this._lastEntityStamp = "";
    this._filters = {
      search: "",
      release: "all",
      severity: "all",
      kind: "all",
    };
  }

  set hass(hass) {
    const firstAttach = !this._hass;
    this._hass = hass;
    this._syncMenuButton();
    const affected = hass?.states?.["sensor.breakage_radar_affected"]?.last_updated || "";
    const preview = hass?.states?.["sensor.breakage_radar_upgrade_preview"]?.last_updated || "";
    const scanning = hass?.states?.["binary_sensor.breakage_radar_scan_in_progress"]?.state || "";
    const stamp = `${affected}|${preview}|${scanning}`;
    if (firstAttach || (stamp !== "||" && stamp !== this._lastEntityStamp)) {
      this._lastEntityStamp = stamp;
      void this._fetchReport();
    }
  }

  _syncMenuButton() {
    const menu = this.shadowRoot?.querySelector?.("ha-menu-button");
    if (menu) {
      menu.hass = this._hass;
      menu.narrow = this._narrow;
    }
  }

  set narrow(value) {
    this._narrow = Boolean(value);
    this._render();
  }

  connectedCallback() {
    this._render();
    if (this._hass && !this._payload && !this._loading) {
      void this._fetchReport();
    }
  }

  async _fetchReport() {
    if (!this._hass || typeof this._hass.callWS !== "function") {
      return;
    }
    if (this._loading) {
      this._pendingRefresh = true;
      return;
    }
    this._loading = true;
    this._error = "";
    this._render();
    try {
      this._payload = await this._hass.callWS({ type: "breakage_radar/get_report" });
    } catch (err) {
      this._error = err?.message || "Failed to load Breakage Radar report.";
    } finally {
      this._loading = false;
      this._render();
      if (this._pendingRefresh) {
        this._pendingRefresh = false;
        void this._fetchReport();
      }
    }
  }

  async _runService(domain, service, serviceData, noticeText) {
    if (!this._hass || typeof this._hass.callService !== "function") {
      return;
    }
    this._busyAction = `${domain}.${service}`;
    this._copiedKey = "";
    this._error = "";
    this._render();
    try {
      await this._hass.callService(domain, service, serviceData);
      this._notice = noticeText;
      await this._fetchReport();
    } catch (err) {
      this._error = err?.message || `Action ${domain}.${service} failed.`;
    } finally {
      this._busyAction = "";
      this._render();
    }
  }

  async _copyIssueDraft(kind, domain, fallbackDetail) {
    const key = `${kind}:${domain}`;
    const drafts = this._payload?.issue_drafts || {};
    let text = drafts[key];
    if (!text && fallbackDetail) {
      const loc = fallbackDetail.line
        ? `${fallbackDetail.file}:${fallbackDetail.line}`
        : fallbackDetail.file || "";
      text = scrubDraftText(
        [
          `### Home Assistant ${fallbackDetail.breaks_in || "upcoming"} compatibility: \`${domain}\``,
          "",
          `- **Component:** \`${domain}\` (${kind})`,
          `- **Rule:** \`${fallbackDetail.rule_id || ""}\``,
          loc ? `- **Location:** \`${loc}\`` : "",
          fallbackDetail.message ? `- **Details:** ${fallbackDetail.message}` : "",
        ]
          .filter(Boolean)
          .join("\n"),
      );
    }
    if (!text) {
      return;
    }
    try {
      if (typeof navigator !== "undefined" && navigator?.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      } else if (typeof document !== "undefined" && document?.createElement && document?.body) {
        const textarea = document.createElement("textarea");
        textarea.value = text;
        textarea.style.position = "fixed";
        textarea.style.opacity = "0";
        document.body.appendChild(textarea);
        textarea.select();
        document.execCommand("copy");
        textarea.remove();
      } else {
        throw new Error("Clipboard API unavailable.");
      }
      this._copiedKey = key;
      this._notice = `Copied scrubbed issue draft for ${domain}.`;
      this._error = "";
    } catch (err) {
      this._error = err?.message || "Could not copy issue draft to clipboard.";
    }
    this._render();
  }

  _restoreFocus(id, selectionStart = null, selectionEnd = null) {
    if (!id) {
      return;
    }
    const target = this.shadowRoot?.getElementById?.(id);
    if (!target || typeof target.focus !== "function") {
      return;
    }
    target.focus();
    if (
      selectionStart !== null
      && selectionEnd !== null
      && typeof target.setSelectionRange === "function"
    ) {
      try {
        target.setSelectionRange(selectionStart, selectionEnd);
      } catch {
        // Ignore input types that do not support selection ranges.
      }
    }
  }

  _hasActiveFilters() {
    return Boolean(
      this._filters.search.trim()
      || this._filters.release !== "all"
      || this._filters.severity !== "all"
      || this._filters.kind !== "all"
    );
  }

  _getFilteredFindings() {
    const report = this._payload?.report || {};
    const details = Array.isArray(report.details) ? report.details : [];
    const query = this._filters.search.trim().toLowerCase();
    return details.filter((item) => {
      const itemKind = normalizeKind(item.kind);
      if (this._filters.kind !== "all" && itemKind !== this._filters.kind) {
        return false;
      }
      if (this._filters.severity !== "all" && item.when !== this._filters.severity) {
        return false;
      }
      if (this._filters.release !== "all" && String(item.breaks_in || "") !== this._filters.release) {
        return false;
      }
      if (query) {
        const haystack = [
          item.domain,
          item.rule_id,
          item.file,
          item.message,
          item.symbol,
          item.breaks_in,
        ]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(query)) {
          return false;
        }
      }
      return true;
    });
  }

  _renderImpactBadges(domain, kind) {
    if (kind === "card") {
      return '<span class="badge badge-muted">Lovelace card</span>';
    }
    if (kind === "blueprint") {
      return '<span class="badge badge-muted">Blueprint</span>';
    }
    if (kind === "config") {
      return '<span class="badge badge-muted">Config YAML</span>';
    }
    const impact = (this._payload?.impact || {})[domain];
    if (!impact) {
      return "";
    }
    const parts = [
      `${impact.entity_count ?? 0} entities`,
      `${impact.device_count ?? 0} devices`,
      `${impact.config_entries ?? 0} entries`,
    ];
    const disabledBadge = impact.disabled
      ? '<span class="badge badge-muted">Disabled</span>'
      : "";
    return `<span class="badge badge-info" title="Household blast radius">${escapeHtml(parts.join(" | "))}</span>${disabledBadge}`;
  }

  _renderRuntimeBadge(domain) {
    const runtime = (this._payload?.runtime_activity || {})[domain];
    if (!runtime || !runtime.count) {
      return "";
    }
    const releases = Array.isArray(runtime.releases) && runtime.releases.length
      ? ` (${runtime.releases.join(", ")})`
      : "";
    const title = `Last seen: ${formatShortTimestamp(runtime.last_seen)}${releases}`;
    return `<span class="badge badge-warn" title="${escapeHtml(title)}">${escapeHtml(`${runtime.count} runtime log${runtime.count === 1 ? "" : "s"}`)}</span>`;
  }

  _renderUpdateTag(detail) {
    const domain = detail.domain;
    const avail = detail.available_update_version
      || (this._payload?.available_updates || {})[domain]
      || "";
    if (!avail) {
      return "";
    }
    return `<span class="badge badge-success">Update ${escapeHtml(avail)} available</span>`;
  }

  _renderCoverageSection(payload, preview, isScanning) {
    if (!payload && this._loading) {
      return "";
    }
    const counts = preview?.coverage_counts && typeof preview.coverage_counts === "object"
      ? preview.coverage_counts
      : null;
    const unchecked = Array.isArray(preview?.unchecked_details) ? preview.unchecked_details : [];
    const coverageState = isScanning ? "checking" : String(preview?.coverage_state || "");
    const stateMeta = COVERAGE_STATE_META[coverageState] || {
      label: coverageState || "Unknown",
      badgeClass: "badge-muted",
    };

    const statsHtml = counts
      ? `
        <div class="summary-grid">
          <div class="stat">
            <div class="stat-label">Checked locally</div>
            <div class="stat-value">${escapeHtml(counts.locally_checked ?? 0)}</div>
          </div>
          <div class="stat">
            <div class="stat-label">Partially checked</div>
            <div class="stat-value">${escapeHtml(counts.partial_local ?? 0)}</div>
          </div>
          <div class="stat">
            <div class="stat-label">Public index only (not checked locally)</div>
            <div class="stat-value">${escapeHtml(counts.public_index_only ?? 0)}</div>
          </div>
          <div class="stat">
            <div class="stat-label">Not checked</div>
            <div class="stat-value">${escapeHtml(counts.not_checked ?? 0)}</div>
          </div>
        </div>`
      : `<p class="muted">${isScanning ? "Local scan in progress; coverage breakdown will update when finished." : "Coverage breakdown will appear after a scan completes."}</p>`;

    const gapRowsHtml = unchecked
      .map((row) => {
        const name = String(row?.name || "");
        const rawKind = String(row?.kind || "");
        const kindLabel = rawKind === "cards" || rawKind === "card"
          ? "Card"
          : rawKind === "blueprints" || rawKind === "blueprint"
            ? "Blueprint"
            : rawKind === "config_yaml" || rawKind === "config"
              ? "Config YAML"
              : rawKind === "integrations" || rawKind === "integration"
                ? "Integration"
                : (rawKind || "Component");
        const gapState = String(row?.state || "not_checked");
        const gapMeta = GAP_STATE_META[gapState] || {
          label: gapState,
          badgeClass: "badge-muted",
        };
        const indexMatch = String(row?.index_match || "none");
        const indexLabel = INDEX_MATCH_LABELS[indexMatch] || `Public index: ${indexMatch}`;
        const indexBadgeClass = INDEX_MATCH_BADGES[indexMatch] || "badge-muted";
        const localSourceBadge = row?.has_local_source
          ? '<span class="badge badge-muted">Local files found</span>'
          : (rawKind === "cards" || rawKind === "card")
            ? '<span class="badge badge-muted">No local files</span>'
            : "";
        const reasonText = String(row?.reason || "");
        const needsOptionsHint =
          reasonText.includes("over the byte limit")
          || (reasonText.includes("minified") && !reasonText.includes("extra minified bundle"));
        const reasonHint = needsOptionsHint
          ? ' <a class="btn-link options-hint" href="/config/integrations/integration/breakage_radar">Adjust scan limits or GitHub source in Options</a>'
          : "";
        return `
          <tr>
            <td data-label="Component"><strong>${escapeHtml(name)}</strong></td>
            <td data-label="Kind"><span class="badge badge-muted badge-nowrap">${escapeHtml(kindLabel)}</span></td>
            <td data-label="Coverage state"><span class="badge ${gapMeta.badgeClass} badge-nowrap">${escapeHtml(gapMeta.label)}</span></td>
            <td data-label="Source & index match">
              <div class="badge-row">
                <span class="badge ${indexBadgeClass}">${escapeHtml(indexLabel)}</span>
                ${localSourceBadge}
              </div>
            </td>
            <td data-label="Reason">${escapeHtml(reasonText)}${reasonHint}</td>
          </tr>`;
      })
      .join("");

    const gapsBodyHtml = isScanning && !unchecked.length
      ? ""
      : unchecked.length > 0
        ? `
          <div class="table-wrap coverage-table-wrap" tabindex="0" role="region" aria-label="Coverage gaps breakdown">
            <table class="responsive-table coverage-table">
              <thead>
                <tr>
                  <th scope="col">Component</th>
                  <th scope="col">Kind</th>
                  <th scope="col">Coverage state</th>
                  <th scope="col">Source &amp; index match</th>
                  <th scope="col">Reason</th>
                </tr>
              </thead>
              <tbody>${gapRowsHtml}</tbody>
            </table>
          </div>`
        : counts
          ? '<p class="muted">All installed components were checked locally with no coverage gaps.</p>'
          : "";

    const cardComponents = payload?.report?.scan_coverage?.cards?.components || {};
    const remoteVerified = Object.entries(cardComponents)
      .filter(([, meta]) => meta?.verification_source === "github_archive" && (meta?.status === "clean" || meta?.status === "affected"))
      .map(([name, meta]) => {
        const ref = meta?.remote_ref ? `@${meta.remote_ref}` : "";
        const label = meta?.remote_repo ? `${name} (${meta.remote_repo}${ref})` : name;
        return `<span class="chip">${escapeHtml(label)}</span>`;
      });
    const remoteHtml = remoteVerified.length
      ? `<details class="remote-provenance"${this._remoteProvenanceOpen ? " open" : ""}><summary class="muted">Verified via GitHub source archive at installed version (${remoteVerified.length})</summary><div class="chip-row">${remoteVerified.join("")}</div></details>`
      : "";

    return `
      <section class="card coverage-card">
        <div class="section-header">
          <h2>Coverage breakdown</h2>
          ${coverageState ? `<span class="badge ${stateMeta.badgeClass}">${escapeHtml(stateMeta.label)}</span>` : ""}
          ${unchecked.length ? `<span class="muted">${escapeHtml(`${unchecked.length} coverage gap${unchecked.length === 1 ? "" : "s"}`)}</span>` : ""}
        </div>
        ${statsHtml}
        ${gapsBodyHtml}
        ${remoteHtml}
      </section>`;
  }

  _getSuppressedEntries(report) {
    const ignored = Array.isArray(report?.ignored_domains) ? report.ignored_domains : [];
    const snoozed = report?.snoozed_domains && typeof report.snoozed_domains === "object"
      ? Object.entries(report.snoozed_domains)
      : [];
    const snoozedSet = new Set(snoozed.map(([domain]) => domain));
    const ignoredOnly = ignored.filter((domain) => !snoozedSet.has(domain));
    const total = new Set([...ignored, ...snoozedSet]).size;
    return { ignored, snoozed, ignoredOnly, total };
  }

  _renderWindowHint(report) {
    if (typeof report?.report_window_days !== "number" || report.report_window_days !== 0) {
      return "";
    }
    const alertWindow = Number(report?.alert_window_days);
    if (!Number.isFinite(alertWindow) || alertWindow <= 0) {
      return "";
    }
    const details = Array.isArray(report?.details) ? report.details : [];
    const beyondCount = details.filter(
      (item) => item?.when === "upcoming" && typeof item.days_until === "number" && item.days_until > alertWindow,
    ).length;
    if (!beyondCount) {
      return "";
    }
    const findingPhrase = beyondCount === 1
      ? "1 shown finding is"
      : `${beyondCount} shown findings are`;
    return `<p class="window-hint muted" role="note">${escapeHtml(`${findingPhrase} past your ${alertWindow}-day alert window because "Only report deadlines within" is set to All deadlines (0). Change it in `)}<a class="btn-link options-hint" href="/config/integrations/integration/breakage_radar">Options</a>${escapeHtml(" to hide further-out deadlines.")}</p>`;
  }

  _renderSuppressedSection(report) {
    const { ignoredOnly, snoozed } = this._getSuppressedEntries(report);
    if (!ignoredOnly.length && !snoozed.length) {
      return "";
    }
    const busyDisabled = this._busyAction ? "disabled" : "";
    const snoozedChips = snoozed
      .map(
        ([domain, until]) => `
        <span class="chip">
          <span>${escapeHtml(domain)} (until ${escapeHtml(until)})</span>
          <button type="button" class="btn-link" data-action="unsnooze" data-domain="${escapeHtml(domain)}" aria-label="${escapeHtml(`Unsnooze ${domain}`)}" ${busyDisabled}>Unsnooze</button>
        </span>`,
      )
      .join("");
    const ignoredChips = ignoredOnly
      .map(
        (domain) => `
        <span class="chip">
          <span>${escapeHtml(domain)} (ignored)</span>
          <button type="button" class="btn-link" data-action="unignore" data-domain="${escapeHtml(domain)}" aria-label="${escapeHtml(`Stop ignoring ${domain}`)}" ${busyDisabled}>Unignore</button>
        </span>`,
      )
      .join("");
    return `
      <section class="card suppressed-card" id="suppressed-components" aria-labelledby="suppressed-components-heading">
        <h2 id="suppressed-components-heading" tabindex="-1">Suppressed components</h2>
        <div class="chip-row">${snoozedChips}${ignoredChips}</div>
      </section>`;
  }

  _render() {
    if (!this.shadowRoot) {
      return;
    }
    const payload = this._payload;
    const report = payload?.report || {};
    const preview = payload?.upgrade_preview || {};
    const previewStatus = preview.status || (payload?.is_scanning ? "scanning" : "incomplete");
    const verdictLabel = PREVIEW_LABELS[previewStatus] || previewStatus;
    const targetRelease = preview.target_release || "Not set";
    const details = Array.isArray(report.details) ? report.details : [];
    const releases = Array.from(
      new Set(details.map((item) => String(item.breaks_in || "")).filter(Boolean)),
    );
    const filtered = this._getFilteredFindings();

    const scanButtonId = payload?.scan_button_entity_id || "button.breakage_radar_scan_now";
    const isScanning = Boolean(payload?.is_scanning);
    const lastScan = preview.last_scan ?? payload?.last_scan ?? null;
    const lastCompleteCheck = preview.last_complete_check ?? payload?.last_complete_check ?? null;
    const coverageState = preview.coverage_state || (isScanning ? "checking" : "");
    const lastScanText = formatShortTimestamp(lastScan, "Not yet");
    const fullCoverageText = lastCompleteCheck
      ? formatShortTimestamp(lastCompleteCheck, "Not yet")
      : coverageState && coverageState !== "complete" && coverageState !== "checking"
        ? `Not reached (${coverageState})`
        : "Not yet";
    const lastScanValueHtml = lastScan
      ? `<time datetime="${escapeHtml(lastScan)}">${escapeHtml(lastScanText)}</time>`
      : escapeHtml(lastScanText);
    const fullCoverageValueHtml = lastCompleteCheck
      ? `<time datetime="${escapeHtml(lastCompleteCheck)}">${escapeHtml(fullCoverageText)}</time>`
      : escapeHtml(fullCoverageText);

    const scanErrors = Object.values(payload?.scan_errors || {}).filter(Boolean);
    const warnMessages = [];
    if (payload && payload.last_update_success === false && payload.last_error) {
      warnMessages.push(String(payload.last_error));
    }
    if (scanErrors.length) {
      warnMessages.push(`Local scan issues: ${scanErrors.join("; ")}`);
    }

    const statusBanner = this._error
      ? `<div class="banner banner-error" role="alert"><span>${escapeHtml(this._error)}</span><button type="button" class="btn-link banner-close" data-action="dismiss-banner" aria-label="Dismiss message">Dismiss</button></div>`
      : warnMessages.length
        ? `<div class="banner banner-warn" role="alert"><span>${escapeHtml(warnMessages.join(" "))}</span></div>`
        : this._notice
          ? `<div class="banner banner-info" role="status" aria-live="polite"><span>${escapeHtml(this._notice)}</span><button type="button" class="btn-link banner-close" data-action="dismiss-banner" aria-label="Dismiss message">Dismiss</button></div>`
          : "";

    const busyDisabled = this._busyAction ? "disabled" : "";
    const rowsHtml = filtered
      .map((item, idx) => {
        const domain = String(item.domain || "");
        const kind = normalizeKind(item.kind);
        const itemKey = `${kind}:${domain}`;
        const isCopied = this._copiedKey === itemKey;
        const when = String(item.when || "upcoming");
        const whenClass = when === "broken_now"
          ? "badge-error"
          : when === "imminent"
            ? "badge-warn"
            : "badge-info";
        const fileLoc = item.line ? `${item.file}:${item.line}` : (item.file || "");
        const learnMore = safeWebUrl(item.learn_more);
        const upstreamUrl = safeWebUrl(item.upstream_report?.url);
        const releaseHintUrl = safeWebUrl(item.release_hint?.url);
        const linksHtml = [
          learnMore ? `<a href="${escapeHtml(learnMore)}" target="_blank" rel="noopener noreferrer">Docs</a>` : "",
          upstreamUrl ? `<a href="${escapeHtml(upstreamUrl)}" target="_blank" rel="noopener noreferrer">Upstream #${escapeHtml(item.upstream_report?.number || "")}</a>` : "",
          releaseHintUrl ? `<a href="${escapeHtml(releaseHintUrl)}" target="_blank" rel="noopener noreferrer">Tag ${escapeHtml(item.release_hint?.tag || "")}</a>` : "",
        ]
          .filter(Boolean)
          .join(" ");

        return `
          <tr>
            <td data-label="Component">
              <div class="component-title">
                <strong>${escapeHtml(domain)}</strong>
                ${item.installed_version ? `<span class="version-tag">v${escapeHtml(item.installed_version)}</span>` : ""}
              </div>
              <div class="badge-row">
                ${this._renderImpactBadges(domain, kind)}
                ${this._renderRuntimeBadge(domain)}
                ${this._renderUpdateTag(item)}
              </div>
            </td>
            <td data-label="Deadline">
              <div class="release-cell">
                <span class="badge ${whenClass} badge-nowrap">${escapeHtml(WHEN_LABELS[when] || when)}</span>
                <span class="release-num">${escapeHtml(item.breaks_in || "Unknown")}</span>
              </div>
            </td>
            <td data-label="Finding (file:line)">
              ${fileLoc ? `<div class="file-loc"><code>${escapeHtml(fileLoc)}</code></div>` : ""}
              <div class="rule-meta">
                <code>${escapeHtml(item.rule_id || "")}</code>
                <span class="muted">(${escapeHtml(item.source || "index")}, ${escapeHtml(item.confidence || "medium")})</span>
              </div>
              <div class="message">${escapeHtml(item.message || "")}</div>
              ${linksHtml ? `<div class="links-row">${linksHtml}</div>` : ""}
            </td>
            <td class="actions-cell" data-label="Actions">
              <button type="button" class="btn" data-action="snooze" data-domain="${escapeHtml(domain)}" aria-label="${escapeHtml(`Snooze ${domain} for 30 days`)}" ${busyDisabled}>Snooze 30d</button>
              <button type="button" class="btn" data-action="ignore" data-domain="${escapeHtml(domain)}" aria-label="${escapeHtml(`Ignore ${domain}`)}" ${busyDisabled}>Ignore</button>
              ${kind === "integration" || kind === "card" ? `<button type="button" class="btn" data-action="copy" data-index="${idx}" aria-label="${escapeHtml(`Copy issue draft for ${domain}`)}">${isCopied ? "Copied!" : "Copy Issue Draft"}</button>` : ""}
            </td>
          </tr>`;
      })
      .join("");

    const verdictClass = previewStatus.startsWith("action_needed")
      ? "badge-error"
      : previewStatus === "no_known_blockers"
        ? "badge-success"
        : "badge-warn";
    const hasFilters = this._hasActiveFilters();
    const suppressed = this._getSuppressedEntries(report);
    const suppressedJumpLabel = suppressed.ignoredOnly.length && suppressed.snoozed.length
      ? `${suppressed.total} suppressed · Show ignored & snoozed`
      : suppressed.snoozed.length
        ? `${suppressed.total} suppressed · Show snoozed`
        : `${suppressed.total} suppressed · Show ignored`;
    const suppressedJumpHtml = suppressed.total > 0
      ? `<button type="button" class="btn-link" data-action="jump-suppressed" aria-label="${escapeHtml(`Jump to ${suppressed.total} suppressed component${suppressed.total === 1 ? "" : "s"} to unignore or unsnooze`)}">${escapeHtml(suppressedJumpLabel)}</button>`
      : "";
    const showRetryOnly = !payload && !this._loading && Boolean(this._error);
    const nextStepKey = String(preview.next_step || "");
    const nextStepText = NEXT_STEP_LABELS[nextStepKey] || nextStepKey;

    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          min-height: 100%;
          box-sizing: border-box;
          color-scheme: light dark;
          background: var(--primary-background-color, canvas);
          color: var(--primary-text-color, canvastext);
          font-family: var(--paper-font-body1_-_font-family, system-ui, sans-serif);
          overflow-wrap: break-word;
          padding: clamp(12px, 2.5vw, 24px);
          padding-bottom: max(clamp(16px, 3vw, 28px), env(safe-area-inset-bottom, 0px));
          padding-left: max(clamp(12px, 2.5vw, 24px), env(safe-area-inset-left, 0px));
          padding-right: max(clamp(12px, 2.5vw, 24px), env(safe-area-inset-right, 0px));
        }
        :where(a, code) {
          overflow-wrap: anywhere;
        }
        .container {
          container: radar-root / inline-size;
          max-width: 1360px;
          margin: 0 auto;
          display: flex;
          flex-direction: column;
          gap: 16px;
        }
        .main-sections {
          display: flex;
          flex-direction: column;
          gap: 16px;
        }
        .header {
          display: flex;
          flex-wrap: wrap;
          justify-content: space-between;
          align-items: center;
          gap: 12px;
        }
        .header-title {
          display: flex;
          align-items: center;
          gap: 4px;
          min-width: 0;
        }
        ha-menu-button {
          flex-shrink: 0;
          color: var(--primary-text-color, canvastext);
        }
        .header h1 {
          margin: 0;
          font-size: clamp(20px, 3vw, 24px);
          font-weight: 500;
          text-wrap: balance;
        }
        .header-actions {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
        }
        .card {
          background: var(--card-background-color, var(--secondary-background-color, rgba(127, 127, 127, 0.08)));
          border: 1px solid var(--divider-color, rgba(127, 127, 127, 0.24));
          border-radius: var(--ha-card-border-radius, 12px);
          padding: clamp(12px, 2vw, 18px);
        }
        .summary-grid {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(min(145px, 100%), 1fr));
          gap: 12px;
          margin-top: 12px;
        }
        .stat {
          display: flex;
          flex-direction: column;
          justify-content: space-between;
          gap: 4px;
          padding: 10px 12px;
          border-radius: 8px;
          background: var(--secondary-background-color, rgba(127, 127, 127, 0.08));
        }
        .stat-label {
          font-size: 12px;
          color: var(--secondary-text-color, graytext);
        }
        .stat-value {
          font-size: 20px;
          font-weight: 600;
          margin-top: 4px;
        }
        .verdict-row {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 10px 14px;
        }
        .scan-meta {
          display: inline-flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 6px 14px;
        }
        .filters {
          display: grid;
          grid-template-columns: 2fr 1fr 1fr 1fr;
          gap: 10px;
        }
        .filter-meta {
          margin-top: 10px;
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
          font-size: 13px;
        }
        .filter-meta-actions {
          display: inline-flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 8px;
          margin-left: auto;
        }
        .window-hint {
          margin: 0 0 12px 0;
          font-size: 13px;
          line-height: 1.45;
        }
        .window-hint .options-hint {
          min-block-size: auto;
        }
        input, select {
          width: 100%;
          box-sizing: border-box;
          padding: 8px 10px;
          border-radius: 6px;
          border: 1px solid var(--divider-color, rgba(127, 127, 127, 0.3));
          background: var(--primary-background-color, canvas);
          color: var(--primary-text-color, canvastext);
          font: inherit;
          min-block-size: 36px;
        }
        .btn {
          cursor: pointer;
          padding: 6px 12px;
          border-radius: 6px;
          border: 1px solid var(--divider-color, rgba(127, 127, 127, 0.3));
          background: var(--secondary-background-color, rgba(127, 127, 127, 0.12));
          color: var(--primary-text-color, canvastext);
          font: inherit;
          font-size: 13px;
          min-block-size: 32px;
        }
        .btn-primary {
          background: #01579b;
          background: color-mix(in srgb, var(--primary-color, #01579b) 60%, #001f3f);
          color: #fff;
          border-color: rgba(0, 0, 0, 0.15);
          font-weight: 600;
        }
        .btn:disabled {
          opacity: 0.6;
          cursor: default;
        }
        .btn-link {
          background: none;
          border: none;
          color: var(--primary-text-color, #01579b);
          color: color-mix(in srgb, var(--primary-color, #01579b) 70%, var(--primary-text-color, canvastext));
          cursor: pointer;
          font: inherit;
          font-size: 13px;
          font-weight: 500;
          text-decoration: underline;
          text-underline-offset: 2px;
          padding: 4px 6px;
          min-block-size: 28px;
          min-inline-size: 28px;
        }
        :where(button, a, select, input, summary, [tabindex]):focus-visible {
          outline: 2px solid var(--primary-color, #03a9f4);
          outline-offset: 2px;
        }
        .badge {
          display: inline-block;
          padding: 3px 8px;
          border-radius: 8px;
          font-size: 12px;
          font-weight: 500;
          line-height: 1.35;
          max-width: 100%;
          overflow-wrap: break-word;
          background: var(--secondary-background-color, rgba(127, 127, 127, 0.14));
        }
        .badge-error {
          background: rgba(198, 40, 40, 0.16);
          background: color-mix(in srgb, var(--error-color, #c62828) 18%, transparent);
          border: 1px solid var(--error-color, #c62828);
          color: var(--primary-text-color, canvastext);
        }
        .badge-warn {
          background: rgba(255, 179, 0, 0.18);
          background: color-mix(in srgb, var(--warning-color, #ffb300) 20%, transparent);
          border: 1px solid var(--warning-color, #ffb300);
          color: var(--primary-text-color, canvastext);
        }
        .badge-success {
          background: rgba(46, 125, 50, 0.16);
          background: color-mix(in srgb, var(--success-color, #2e7d32) 18%, transparent);
          border: 1px solid var(--success-color, #2e7d32);
          color: var(--primary-text-color, canvastext);
        }
        .badge-info {
          background: rgba(2, 119, 189, 0.16);
          background: color-mix(in srgb, var(--info-color, #0277bd) 18%, transparent);
          border: 1px solid var(--info-color, #0277bd);
          color: var(--primary-text-color, canvastext);
        }
        .badge-muted {
          color: var(--secondary-text-color, graytext);
          border: 1px solid var(--divider-color, rgba(127, 127, 127, 0.25));
        }
        .badge-row {
          display: flex;
          flex-wrap: wrap;
          gap: 6px;
          margin-top: 6px;
        }
        .table-wrap {
          overflow-x: auto;
          max-inline-size: 100%;
        }
        table {
          width: 100%;
          border-collapse: collapse;
          font-size: 14px;
        }
        th, td {
          text-align: left;
          vertical-align: top;
          padding: 12px 10px;
          border-bottom: 1px solid var(--divider-color, rgba(127, 127, 127, 0.2));
        }
        th {
          font-size: 12px;
          text-transform: uppercase;
          letter-spacing: 0.04em;
          color: var(--secondary-text-color, graytext);
        }
        .component-title {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 6px;
        }
        .version-tag {
          font-size: 12px;
          color: var(--secondary-text-color, graytext);
        }
        .release-cell {
          display: flex;
          flex-direction: column;
          gap: 4px;
          align-items: flex-start;
        }
        .release-num {
          font-weight: 600;
          white-space: nowrap;
          overflow-wrap: normal;
        }
        .file-loc code {
          display: inline-block;
          background: var(--secondary-background-color, rgba(127, 127, 127, 0.12));
          padding: 2px 6px;
          border-radius: 4px;
          font-size: 12px;
        }
        .rule-meta {
          margin-top: 4px;
          font-size: 12px;
        }
        .message {
          margin-top: 4px;
          line-height: 1.4;
          text-wrap: pretty;
        }
        .links-row {
          margin-top: 6px;
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
          font-size: 12px;
        }
        .links-row a {
          color: var(--primary-text-color, #01579b);
          color: color-mix(in srgb, var(--primary-color, #01579b) 70%, var(--primary-text-color, canvastext));
          font-weight: 500;
          text-decoration: underline;
          text-underline-offset: 2px;
        }
        .links-row a:hover {
          opacity: 0.85;
        }
        .actions-cell {
          display: flex;
          flex-direction: column;
          gap: 6px;
          min-width: 135px;
        }
        .banner {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
          padding: 10px 14px;
          border-radius: 8px;
          font-size: 14px;
        }
        .banner-close {
          margin-left: auto;
        }
        .truncated-banner {
          margin-bottom: 12px;
        }
        .next-step {
          margin: 10px 0 0 0;
          font-size: 13px;
        }
        .empty-state {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          justify-content: space-between;
          gap: 10px;
        }
        .empty-state p {
          margin: 0;
        }
        .options-hint {
          display: inline-block;
          padding-left: 0;
          padding-right: 0;
          min-inline-size: auto;
        }
        .banner-error { background: rgba(198, 40, 40, 0.16); border: 1px solid var(--error-color, #c62828); }
        .banner-warn { background: rgba(255, 179, 0, 0.16); border: 1px solid var(--warning-color, #ffb300); }
        .banner-info { background: rgba(2, 119, 189, 0.16); border: 1px solid var(--info-color, #0277bd); }
        .muted { color: var(--secondary-text-color, graytext); }
        .chip-row { display: flex; flex-wrap: wrap; gap: 8px; }
        .chip {
          display: inline-flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 6px;
          padding: 4px 10px;
          border-radius: 999px;
          background: var(--secondary-background-color, rgba(127, 127, 127, 0.12));
          font-size: 13px;
          max-width: 100%;
        }
        .section-header {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 10px;
        }
        .section-header h2, .suppressed-card h2, .section-title {
          margin: 0;
          font-size: 16px;
          font-weight: 500;
          text-wrap: balance;
        }
        .suppressed-card h2 {
          display: inline-block;
        }
        .suppressed-card h2, .section-title {
          margin-bottom: 12px;
        }
        .coverage-table-wrap {
          margin-top: 14px;
        }
        .remote-provenance {
          margin-top: 14px;
          font-size: 13px;
        }
        .remote-provenance summary {
          cursor: pointer;
          user-select: none;
          padding: 4px 0;
        }
        .remote-provenance .chip-row {
          margin-top: 8px;
        }
        .coverage-card .badge-row {
          margin-top: 0;
        }
        .badge-nowrap {
          white-space: nowrap;
          overflow-wrap: normal;
        }
        .coverage-table td:first-child {
          min-width: 150px;
          overflow-wrap: anywhere;
        }
        @container radar-root (width >= 760px) {
          .findings-table th:nth-child(2),
          .findings-table td[data-label="Deadline"] {
            white-space: nowrap;
            width: 1%;
          }
        }
        @container radar-root (width < 960px) {
          th, td {
            padding: 10px 8px;
          }
          .coverage-table td:first-child {
            min-width: 120px;
          }
        }
        @container radar-root (width < 900px) {
          .filters {
            grid-template-columns: repeat(3, minmax(0, 1fr));
          }
          #filter-search {
            grid-column: 1 / -1;
          }
        }
        @container radar-root (width < 760px) {
          .responsive-table,
          .responsive-table thead,
          .responsive-table tbody,
          .responsive-table tr,
          .responsive-table td {
            display: block;
            width: 100%;
            box-sizing: border-box;
          }
          .responsive-table thead {
            display: none;
          }
          .responsive-table tr {
            border: 1px solid var(--divider-color, rgba(127, 127, 127, 0.25));
            border-radius: 10px;
            padding: 12px;
            margin-bottom: 12px;
            background: var(--secondary-background-color, rgba(127, 127, 127, 0.05));
          }
          .responsive-table tr:last-child {
            margin-bottom: 0;
          }
          .responsive-table td {
            border-bottom: none;
            padding: 6px 0;
          }
          .responsive-table td[data-label]::before {
            content: attr(data-label);
            display: block;
            font-size: 11px;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.04em;
            color: var(--secondary-text-color, graytext);
            margin-bottom: 4px;
          }
          .release-cell {
            flex-direction: row;
            flex-wrap: wrap;
            align-items: center;
            gap: 8px;
          }
          .actions-cell {
            flex-direction: row;
            flex-wrap: wrap;
            min-width: 0;
            margin-top: 4px;
          }
        }
        @container radar-root (width < 540px) {
          .filters {
            grid-template-columns: 1fr;
          }
        }
        @media (pointer: coarse) {
          .btn, input, select, .remote-provenance summary {
            min-block-size: 44px;
          }
          .remote-provenance summary {
            display: flex;
            align-items: center;
          }
          .btn-link {
            min-block-size: 44px;
            min-inline-size: 44px;
            padding: 8px 10px;
          }
        }
      </style>
      <div class="container">
        <header class="header">
          <div class="header-title">
            ${this._narrow ? "<ha-menu-button></ha-menu-button>" : ""}
            <h1>Breakage Radar</h1>
          </div>
          <div class="header-actions">
            <button type="button" class="btn" id="refresh-btn" aria-busy="${this._loading ? "true" : "false"}" ${this._loading ? "disabled" : ""}>${this._loading ? "Refreshing..." : "Refresh"}</button>
            <button type="button" class="btn btn-primary" id="rescan-btn" aria-busy="${isScanning || this._busyAction === "button.press" ? "true" : "false"}" ${isScanning || this._busyAction ? "disabled" : ""}>
              ${isScanning ? "Scanning..." : this._busyAction === "button.press" ? "Starting scan..." : "Rescan"}
            </button>
          </div>
        </header>

        ${statusBanner}

        <main class="main-sections">
          ${
            showRetryOnly
              ? `
          <section class="card retry-card" aria-label="Report unavailable">
            <div class="empty-state">
              <p class="muted">Could not load the Breakage Radar report. Check the error above and try again.</p>
              <button type="button" class="btn btn-primary" data-action="retry-fetch">Retry</button>
            </div>
          </section>`
              : `
          <section class="card" aria-label="Upgrade summary">
            <div class="verdict-row">
              <span class="badge ${verdictClass}">${escapeHtml(verdictLabel)}</span>
              <span class="muted">Target release: <strong>${escapeHtml(targetRelease)}</strong>${targetRelease === "Not set" ? ' <a class="btn-link" href="/config/integrations/integration/breakage_radar">Configure in Options</a>' : ""}</span>
              ${payload?.core_update_version ? `<span class="badge badge-info">HA Core update ${escapeHtml(payload.core_update_version)}</span>` : ""}
              <div class="scan-meta">
                <span class="muted">Last scan: <strong>${lastScanValueHtml}</strong></span>
                <span class="muted">Full coverage: <strong>${fullCoverageValueHtml}</strong></span>
              </div>
            </div>
            ${nextStepText ? `<p class="next-step muted"><strong>Next step:</strong> ${escapeHtml(nextStepText)}</p>` : ""}
            <div class="summary-grid">
              <div class="stat">
                <div class="stat-label">Installed integrations</div>
                <div class="stat-value">${escapeHtml(report.installed_count ?? 0)}</div>
              </div>
              <div class="stat">
                <div class="stat-label">Affected integrations</div>
                <div class="stat-value">${escapeHtml(report.affected_count ?? 0)}</div>
              </div>
              <div class="stat">
                <div class="stat-label">Broken now</div>
                <div class="stat-value">${escapeHtml(report.broken_now_count ?? 0)}</div>
              </div>
              <div class="stat">
                <div class="stat-label">Imminent</div>
                <div class="stat-value">${escapeHtml(report.imminent_count ?? 0)}</div>
              </div>
              <div class="stat">
                <div class="stat-label">Installed cards</div>
                <div class="stat-value">${escapeHtml(report.cards_installed_count ?? 0)}</div>
              </div>
              <div class="stat">
                <div class="stat-label">Total findings</div>
                <div class="stat-value">${escapeHtml(report.total_findings ?? details.length)}</div>
              </div>
            </div>
          </section>

          <section class="card" aria-label="Filter findings">
            <div class="filters">
              <input
                type="search"
                id="filter-search"
                aria-label="Search integrations, cards, file paths, rules, or messages"
                placeholder="Search integration, card, file path, rule, or message..."
                value="${escapeHtml(this._filters.search)}"
              />
              <select id="filter-release" aria-label="Filter by Home Assistant release">
                <option value="all">All releases</option>
                ${releases
                  .map(
                    (rel) =>
                      `<option value="${escapeHtml(rel)}" ${this._filters.release === rel ? "selected" : ""}>HA ${escapeHtml(rel)}</option>`,
                  )
                  .join("")}
              </select>
              <select id="filter-severity" aria-label="Filter by severity">
                <option value="all">All severities</option>
                ${Object.entries(WHEN_LABELS)
                  .map(
                    ([key, label]) =>
                      `<option value="${escapeHtml(key)}" ${this._filters.severity === key ? "selected" : ""}>${escapeHtml(label)}</option>`,
                  )
                  .join("")}
              </select>
              <select id="filter-kind" aria-label="Filter by component type">
                <option value="all">All types</option>
                <option value="integration" ${this._filters.kind === "integration" ? "selected" : ""}>Integrations only</option>
                <option value="card" ${this._filters.kind === "card" ? "selected" : ""}>Cards only</option>
                <option value="blueprint" ${this._filters.kind === "blueprint" ? "selected" : ""}>Blueprints only</option>
                <option value="config" ${this._filters.kind === "config" ? "selected" : ""}>Config YAML only</option>
              </select>
            </div>
            ${
              details.length > 0 || suppressed.total > 0
                ? `<div class="filter-meta">${details.length > 0 ? `<span class="muted" role="status" aria-live="polite">${escapeHtml(`Showing ${filtered.length} of ${details.length} findings`)}</span>` : ""}<div class="filter-meta-actions">${hasFilters && details.length > 0 ? '<button type="button" class="btn" id="clear-filters-btn">Clear filters</button>' : ""}${suppressedJumpHtml}</div></div>`
                : ""
            }
          </section>

          <section class="card findings-card" role="region" aria-label="Compatibility findings">
            <h2 class="section-title">Compatibility findings</h2>
            ${
              report.details_truncated
                ? `<div class="banner banner-info truncated-banner" role="note">${escapeHtml(`Showing the first ${details.length} of ${report.total_findings ?? details.length} findings (ordered by earliest deadline). Use Download diagnostics on the Breakage Radar integration page for the full list.`)}</div>`
                : ""
            }
            ${this._renderWindowHint(report)}
            ${
              this._loading && !payload
                ? '<p class="muted">Loading full Breakage Radar report...</p>'
                : filtered.length === 0
                  ? details.length
                    ? '<div class="empty-state"><p class="muted">No findings match the current filters.</p><button type="button" class="btn" data-action="reset-filters">Reset filters</button></div>'
                    : '<p class="muted">No compatibility findings reported.</p>'
                  : `<div class="table-wrap table-scroll" tabindex="0">
                      <table class="responsive-table findings-table">
                        <thead>
                          <tr>
                            <th scope="col">Component &amp; Context</th>
                            <th scope="col">Deadline</th>
                            <th scope="col">Finding (file:line)</th>
                            <th scope="col">Actions</th>
                          </tr>
                        </thead>
                        <tbody>${rowsHtml}</tbody>
                      </table>
                    </div>`
            }
          </section>

          ${this._renderCoverageSection(payload, preview, isScanning)}

          ${this._renderSuppressedSection(report)}`
          }
        </main>
      </div>
    `;

    this._syncMenuButton();

    const provDetails = this.shadowRoot?.querySelector?.(".remote-provenance");
    provDetails?.addEventListener?.("toggle", () => {
      this._remoteProvenanceOpen = Boolean(provDetails.open);
    });

    this.shadowRoot.getElementById("refresh-btn")?.addEventListener("click", () => {
      this._notice = "";
      this._copiedKey = "";
      void this._fetchReport();
    });
    this.shadowRoot.getElementById("rescan-btn")?.addEventListener("click", () => {
      void this._runService(
        "button",
        "press",
        { entity_id: scanButtonId },
        "Rescan requested.",
      );
    });

    const searchInput = this.shadowRoot.getElementById("filter-search");
    searchInput?.addEventListener("input", (event) => {
      const selStart = event.target.selectionStart;
      const selEnd = event.target.selectionEnd;
      this._filters.search = event.target.value;
      this._render();
      this._restoreFocus("filter-search", selStart, selEnd);
    });

    for (const [id, key] of [
      ["filter-release", "release"],
      ["filter-severity", "severity"],
      ["filter-kind", "kind"],
    ]) {
      this.shadowRoot.getElementById(id)?.addEventListener("change", (event) => {
        this._filters[key] = event.target.value;
        this._render();
        this._restoreFocus(id);
      });
    }

    this.shadowRoot.getElementById("clear-filters-btn")?.addEventListener("click", () => {
      this._filters = { search: "", release: "all", severity: "all", kind: "all" };
      this._render();
      this._restoreFocus("filter-search");
    });

    this.shadowRoot.querySelectorAll("[data-action]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const action = btn.getAttribute("data-action");
        const domain = btn.getAttribute("data-domain");
        if (action === "dismiss-banner") {
          this._error = "";
          this._notice = "";
          this._copiedKey = "";
          this._render();
        } else if (action === "retry-fetch") {
          this._notice = "";
          this._copiedKey = "";
          void this._fetchReport();
        } else if (action === "reset-filters") {
          this._filters = { search: "", release: "all", severity: "all", kind: "all" };
          this._render();
          this._restoreFocus("filter-search");
        } else if (action === "jump-suppressed") {
          const section = this.shadowRoot?.getElementById?.("suppressed-components");
          if (section) {
            section.scrollIntoView?.({ behavior: "smooth", block: "start" });
            const heading = this.shadowRoot?.getElementById?.("suppressed-components-heading") || section;
            heading.focus?.({ preventScroll: true });
          }
        } else if (action === "snooze" && domain) {
          void this._runService(
            "breakage_radar",
            "snooze",
            { domains: [domain], days: 30 },
            `Snoozed ${domain} for 30 days.`,
          );
        } else if (action === "ignore" && domain) {
          void this._runService(
            "breakage_radar",
            "ignore",
            { domains: [domain] },
            `Ignored ${domain}.`,
          );
        } else if (action === "unsnooze" && domain) {
          void this._runService(
            "breakage_radar",
            "unsnooze",
            { domains: [domain] },
            `Unsnoozed ${domain}.`,
          );
        } else if (action === "unignore" && domain) {
          void this._runService(
            "breakage_radar",
            "unignore",
            { domains: [domain] },
            `Stopped ignoring ${domain}.`,
          );
        } else if (action === "copy") {
          const idx = Number(btn.getAttribute("data-index"));
          const detail = filtered[idx];
          if (detail) {
            const kind = normalizeKind(detail.kind);
            void this._copyIssueDraft(kind, detail.domain, detail);
          }
        }
      });
    });
  }
}

if (typeof customElements !== "undefined" && !customElements.get("breakage-radar-panel")) {
  customElements.define("breakage-radar-panel", BreakageRadarPanel);
}
