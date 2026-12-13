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

function formatShortTimestamp(iso) {
  if (!iso || typeof iso !== "string") {
    return "Never";
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return iso;
  }
  return date.toLocaleString();
}

function scrubDraftText(text) {
  return String(text ?? "")
    .replace(/(https?:\/\/)[^/@\s]+:[^/@\s]+@/g, "$1<redacted>@")
    .replace(/\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,})/g, "<redacted-token>")
    .replace(/\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g, "<redacted-email>");
}

class BreakageRadarPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._narrow = false;
    this._payload = null;
    this._loading = false;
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
    const affected = hass?.states?.["sensor.breakage_radar_affected"]?.last_updated || "";
    const preview = hass?.states?.["sensor.breakage_radar_upgrade_preview"]?.last_updated || "";
    const stamp = `${affected}|${preview}`;
    if (firstAttach || (stamp !== "|" && stamp !== this._lastEntityStamp)) {
      this._lastEntityStamp = stamp;
      void this._fetchReport();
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
    if (!this._hass || typeof this._hass.callWS !== "function" || this._loading) {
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
    }
  }

  async _runService(domain, service, serviceData, noticeText) {
    if (!this._hass || typeof this._hass.callService !== "function") {
      return;
    }
    this._busyAction = `${domain}.${service}`;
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
      if (navigator?.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const textarea = document.createElement("textarea");
        textarea.value = text;
        textarea.style.position = "fixed";
        textarea.style.opacity = "0";
        document.body.appendChild(textarea);
        textarea.select();
        document.execCommand("copy");
        textarea.remove();
      }
      this._notice = `Copied scrubbed issue draft for ${domain}.`;
      this._error = "";
    } catch (err) {
      this._error = err?.message || "Could not copy issue draft to clipboard.";
    }
    this._render();
  }

  _getFilteredFindings() {
    const report = this._payload?.report || {};
    const details = Array.isArray(report.details) ? report.details : [];
    const query = this._filters.search.trim().toLowerCase();
    return details.filter((item) => {
      const itemKind = item.kind === "card" ? "card" : "integration";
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
        const localSourceBadge = row?.has_local_source
          ? '<span class="badge badge-muted">Local files found</span>'
          : (rawKind === "cards" || rawKind === "card")
            ? '<span class="badge badge-muted">No local files</span>'
            : "";
        return `
          <tr>
            <td><strong>${escapeHtml(name)}</strong></td>
            <td><span class="badge badge-muted">${escapeHtml(kindLabel)}</span></td>
            <td><span class="badge ${gapMeta.badgeClass}">${escapeHtml(gapMeta.label)}</span></td>
            <td>
              <div class="badge-row">
                <span class="badge badge-muted">${escapeHtml(indexLabel)}</span>
                ${localSourceBadge}
              </div>
            </td>
            <td>${escapeHtml(row?.reason || "")}</td>
          </tr>`;
      })
      .join("");

    const gapsBodyHtml = isScanning && !unchecked.length
      ? ""
      : unchecked.length > 0
        ? `
          <div class="table-wrap coverage-table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Component</th>
                  <th>Kind</th>
                  <th>Coverage state</th>
                  <th>Source &amp; index match</th>
                  <th>Reason</th>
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
      ? `<details class="remote-provenance"><summary class="muted">Verified via GitHub source archive at installed version (${remoteVerified.length})</summary><div class="chip-row">${remoteVerified.join("")}</div></details>`
      : "";

    return `
      <section class="card coverage-card">
        <div class="section-header">
          <h3>Coverage breakdown</h3>
          ${coverageState ? `<span class="badge ${stateMeta.badgeClass}">${escapeHtml(stateMeta.label)}</span>` : ""}
          ${unchecked.length ? `<span class="muted">${escapeHtml(`${unchecked.length} coverage gap${unchecked.length === 1 ? "" : "s"}`)}</span>` : ""}
        </div>
        ${statsHtml}
        ${gapsBodyHtml}
        ${remoteHtml}
      </section>`;
  }

  _renderSuppressedSection(report) {
    const ignored = Array.isArray(report.ignored_domains) ? report.ignored_domains : [];
    const snoozed = report.snoozed_domains && typeof report.snoozed_domains === "object"
      ? Object.entries(report.snoozed_domains)
      : [];
    if (!ignored.length && !snoozed.length) {
      return "";
    }
    const snoozedChips = snoozed
      .map(
        ([domain, until]) => `
        <span class="chip">
          <span>${escapeHtml(domain)} (until ${escapeHtml(until)})</span>
          <button type="button" class="btn-link" data-action="unsnooze" data-domain="${escapeHtml(domain)}">Unsnooze</button>
        </span>`,
      )
      .join("");
    const ignoredChips = ignored
      .map(
        (domain) => `
        <span class="chip">
          <span>${escapeHtml(domain)} (ignored)</span>
          <button type="button" class="btn-link" data-action="unignore" data-domain="${escapeHtml(domain)}">Unignore</button>
        </span>`,
      )
      .join("");
    return `
      <section class="card suppressed-card">
        <h3>Suppressed components</h3>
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
    const targetRelease = preview.target_release || report.earliest_release || "Not set";
    const details = Array.isArray(report.details) ? report.details : [];
    const releases = Array.from(
      new Set(details.map((item) => String(item.breaks_in || "")).filter(Boolean)),
    );
    const filtered = this._getFilteredFindings();

    const scanButtonId = payload?.scan_button_entity_id || "button.breakage_radar_scan_now";
    const isScanning = Boolean(payload?.is_scanning);

    const statusBanner = this._error
      ? `<div class="banner banner-error">${escapeHtml(this._error)}</div>`
      : payload && payload.last_update_success === false && payload.last_error
        ? `<div class="banner banner-warn">${escapeHtml(payload.last_error)}</div>`
        : this._notice
          ? `<div class="banner banner-info">${escapeHtml(this._notice)}</div>`
          : "";

    const rowsHtml = filtered
      .map((item, idx) => {
        const domain = String(item.domain || "");
        const kind = item.kind === "card" ? "card" : "integration";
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
            <td>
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
            <td>
              <div class="release-cell">
                <span class="badge ${whenClass}">${escapeHtml(WHEN_LABELS[when] || when)}</span>
                <span class="release-num">${escapeHtml(item.breaks_in || "Unknown")}</span>
              </div>
            </td>
            <td>
              ${fileLoc ? `<div class="file-loc"><code>${escapeHtml(fileLoc)}</code></div>` : ""}
              <div class="rule-meta">
                <code>${escapeHtml(item.rule_id || "")}</code>
                <span class="muted">(${escapeHtml(item.source || "index")}, ${escapeHtml(item.confidence || "medium")})</span>
              </div>
              <div class="message">${escapeHtml(item.message || "")}</div>
              ${linksHtml ? `<div class="links-row">${linksHtml}</div>` : ""}
            </td>
            <td class="actions-cell">
              <button type="button" class="btn" data-action="snooze" data-domain="${escapeHtml(domain)}">Snooze 30d</button>
              <button type="button" class="btn" data-action="ignore" data-domain="${escapeHtml(domain)}">Ignore</button>
              <button type="button" class="btn" data-action="copy" data-index="${idx}">Copy Issue Draft</button>
            </td>
          </tr>`;
      })
      .join("");

    const verdictClass = previewStatus.startsWith("action_needed")
      ? "badge-error"
      : previewStatus === "no_known_blockers"
        ? "badge-success"
        : "badge-warn";

    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          min-height: 100%;
          box-sizing: border-box;
          background: var(--primary-background-color, #111);
          color: var(--primary-text-color, #eee);
          font-family: var(--paper-font-body1_-_font-family, system-ui, sans-serif);
          padding: ${this._narrow ? "12px" : "20px"};
        }
        .container {
          max-width: 1360px;
          margin: 0 auto;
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
        .header h1 {
          margin: 0;
          font-size: 24px;
          font-weight: 500;
        }
        .header-actions {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
        }
        .card {
          background: var(--card-background-color, #1c1c1c);
          border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.12));
          border-radius: var(--ha-card-border-radius, 12px);
          padding: 16px;
        }
        .summary-grid {
          display: grid;
          grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
          gap: 12px;
          margin-top: 12px;
        }
        .stat {
          padding: 10px 12px;
          border-radius: 8px;
          background: var(--secondary-background-color, rgba(255, 255, 255, 0.04));
        }
        .stat-label {
          font-size: 12px;
          color: var(--secondary-text-color, #aaa);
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
          gap: 10px;
        }
        .filters {
          display: grid;
          grid-template-columns: ${this._narrow ? "1fr" : "2fr 1fr 1fr 1fr"};
          gap: 10px;
        }
        input, select {
          width: 100%;
          box-sizing: border-box;
          padding: 8px 10px;
          border-radius: 6px;
          border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.18));
          background: var(--primary-background-color, #111);
          color: var(--primary-text-color, #eee);
          font: inherit;
        }
        .btn {
          cursor: pointer;
          padding: 6px 12px;
          border-radius: 6px;
          border: 1px solid var(--divider-color, rgba(255, 255, 255, 0.2));
          background: var(--secondary-background-color, rgba(255, 255, 255, 0.06));
          color: var(--primary-text-color, #eee);
          font: inherit;
          font-size: 13px;
        }
        .btn-primary {
          background: var(--primary-color, #03a9f4);
          color: var(--text-primary-color, #fff);
          border-color: transparent;
        }
        .btn:disabled {
          opacity: 0.6;
          cursor: default;
        }
        .btn-link {
          background: none;
          border: none;
          color: var(--primary-color, #03a9f4);
          cursor: pointer;
          font: inherit;
          font-size: 12px;
          padding: 0 4px;
        }
        .badge {
          display: inline-block;
          padding: 2px 8px;
          border-radius: 999px;
          font-size: 12px;
          font-weight: 500;
          background: var(--secondary-background-color, rgba(255, 255, 255, 0.1));
        }
        .badge-error { background: var(--error-color, #db4437); color: #fff; }
        .badge-warn { background: var(--warning-color, #ffa600); color: #111; }
        .badge-success { background: var(--success-color, #43a047); color: #fff; }
        .badge-info { background: var(--info-color, #039be5); color: #fff; }
        .badge-muted { color: var(--secondary-text-color, #aaa); }
        .badge-row {
          display: flex;
          flex-wrap: wrap;
          gap: 6px;
          margin-top: 6px;
        }
        .table-wrap {
          overflow-x: auto;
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
          border-bottom: 1px solid var(--divider-color, rgba(255, 255, 255, 0.1));
        }
        th {
          font-size: 12px;
          text-transform: uppercase;
          letter-spacing: 0.04em;
          color: var(--secondary-text-color, #aaa);
        }
        .component-title {
          display: flex;
          align-items: center;
          gap: 6px;
        }
        .version-tag {
          font-size: 12px;
          color: var(--secondary-text-color, #aaa);
        }
        .release-cell {
          display: flex;
          flex-direction: column;
          gap: 4px;
          align-items: flex-start;
        }
        .release-num {
          font-weight: 600;
        }
        .file-loc code {
          display: inline-block;
          background: var(--secondary-background-color, rgba(255, 255, 255, 0.08));
          padding: 2px 6px;
          border-radius: 4px;
          font-size: 12px;
          word-break: break-all;
        }
        .rule-meta {
          margin-top: 4px;
          font-size: 12px;
        }
        .message {
          margin-top: 4px;
          line-height: 1.4;
        }
        .links-row {
          margin-top: 6px;
          display: flex;
          flex-wrap: wrap;
          gap: 10px;
          font-size: 12px;
        }
        .links-row a {
          color: var(--primary-color, #03a9f4);
          text-decoration: none;
        }
        .actions-cell {
          display: flex;
          flex-direction: column;
          gap: 6px;
          min-width: 135px;
        }
        .banner {
          padding: 10px 14px;
          border-radius: 8px;
          font-size: 14px;
        }
        .banner-error { background: rgba(219, 68, 55, 0.2); border: 1px solid var(--error-color, #db4437); }
        .banner-warn { background: rgba(255, 166, 0, 0.2); border: 1px solid var(--warning-color, #ffa600); }
        .banner-info { background: rgba(3, 169, 244, 0.18); border: 1px solid var(--info-color, #039be5); }
        .muted { color: var(--secondary-text-color, #aaa); }
        .chip-row { display: flex; flex-wrap: wrap; gap: 8px; }
        .chip {
          display: inline-flex;
          align-items: center;
          gap: 6px;
          padding: 4px 10px;
          border-radius: 999px;
          background: var(--secondary-background-color, rgba(255, 255, 255, 0.08));
          font-size: 13px;
        }
        .section-header {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 10px;
        }
        .section-header h3, .suppressed-card h3 {
          margin: 0;
          font-size: 16px;
          font-weight: 500;
        }
        .suppressed-card h3 {
          margin-bottom: 10px;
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
        }
        .remote-provenance .chip-row {
          margin-top: 8px;
        }
        .coverage-card .badge-row {
          margin-top: 0;
        }
      </style>
      <div class="container">
        <header class="header">
          <h1>Breakage Radar</h1>
          <div class="header-actions">
            <button type="button" class="btn" id="refresh-btn" ${this._loading ? "disabled" : ""}>Refresh</button>
            <button type="button" class="btn btn-primary" id="rescan-btn" ${isScanning || this._busyAction ? "disabled" : ""}>
              ${isScanning ? "Scanning..." : "Rescan"}
            </button>
          </div>
        </header>

        ${statusBanner}

        <section class="card">
          <div class="verdict-row">
            <span class="badge ${verdictClass}">${escapeHtml(verdictLabel)}</span>
            <span class="muted">Target release: <strong>${escapeHtml(targetRelease)}</strong></span>
            ${payload?.core_update_version ? `<span class="badge badge-info">HA Core update ${escapeHtml(payload.core_update_version)}</span>` : ""}
            <span class="muted">Last full scan: ${escapeHtml(formatShortTimestamp(preview.last_complete_check))}</span>
          </div>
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

        <section class="card">
          <div class="filters">
            <input
              type="search"
              id="filter-search"
              placeholder="Search integration, card, file path, rule, or message..."
              value="${escapeHtml(this._filters.search)}"
            />
            <select id="filter-release">
              <option value="all">All releases</option>
              ${releases
                .map(
                  (rel) =>
                    `<option value="${escapeHtml(rel)}" ${this._filters.release === rel ? "selected" : ""}>HA ${escapeHtml(rel)}</option>`,
                )
                .join("")}
            </select>
            <select id="filter-severity">
              <option value="all">All severities</option>
              ${Object.entries(WHEN_LABELS)
                .map(
                  ([key, label]) =>
                    `<option value="${escapeHtml(key)}" ${this._filters.severity === key ? "selected" : ""}>${escapeHtml(label)}</option>`,
                )
                .join("")}
            </select>
            <select id="filter-kind">
              <option value="all">Integrations &amp; cards</option>
              <option value="integration" ${this._filters.kind === "integration" ? "selected" : ""}>Integrations only</option>
              <option value="card" ${this._filters.kind === "card" ? "selected" : ""}>Cards only</option>
            </select>
          </div>
        </section>

        <section class="card table-wrap">
          ${
            this._loading && !payload
              ? '<p class="muted">Loading full Breakage Radar report...</p>'
              : filtered.length === 0
                ? `<p class="muted">${details.length ? "No findings match the current filters." : "No compatibility findings reported."}</p>`
                : `<table>
                    <thead>
                      <tr>
                        <th>Component &amp; Context</th>
                        <th>Deadline</th>
                        <th>Finding (file:line)</th>
                        <th>Actions</th>
                      </tr>
                    </thead>
                    <tbody>${rowsHtml}</tbody>
                  </table>`
          }
        </section>

        ${this._renderCoverageSection(payload, preview, isScanning)}

        ${this._renderSuppressedSection(report)}
      </div>
    `;

    this.shadowRoot.getElementById("refresh-btn")?.addEventListener("click", () => {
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
      this._filters.search = event.target.value;
      this._render();
      const refocused = this.shadowRoot.getElementById("filter-search");
      if (refocused) {
        refocused.focus();
        const len = refocused.value.length;
        refocused.setSelectionRange(len, len);
      }
    });

    for (const [id, key] of [
      ["filter-release", "release"],
      ["filter-severity", "severity"],
      ["filter-kind", "kind"],
    ]) {
      this.shadowRoot.getElementById(id)?.addEventListener("change", (event) => {
        this._filters[key] = event.target.value;
        this._render();
      });
    }

    this.shadowRoot.querySelectorAll("[data-action]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const action = btn.getAttribute("data-action");
        const domain = btn.getAttribute("data-domain");
        if (action === "snooze" && domain) {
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
            const kind = detail.kind === "card" ? "card" : "integration";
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
