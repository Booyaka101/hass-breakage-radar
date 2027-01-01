<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/banner-dark.svg">
    <img alt="Breakage Radar: Which HACS integrations and cards break next, and in which Home Assistant release." src=".github/assets/banner-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://booyaka101.github.io/hass-breakage-radar/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset=".github/assets/btn-1-dark.svg">
      <img alt="Open Live Board" src=".github/assets/btn-1-light.svg" height="34">
    </picture>
  </a>&nbsp;
  <a href="#quick-start">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset=".github/assets/btn-2-dark.svg">
      <img alt="Quick Start" src=".github/assets/btn-2-light.svg" height="34">
    </picture>
  </a>&nbsp;
  <a href="https://github.com/Booyaka101/hass-breakage-radar/releases/latest">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset=".github/assets/btn-3-dark.svg">
      <img alt="Release v1.31.0" src=".github/assets/btn-3-light.svg" height="34">
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://github.com/Booyaka101/hass-breakage-radar/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/Booyaka101/hass-breakage-radar?style=flat-square&label=release&labelColor=181816&color=c24d2c"></a>
  <a href="https://github.com/Booyaka101/hass-breakage-radar/actions/workflows/validate.yml"><img alt="Validate CI" src="https://img.shields.io/github/actions/workflow/status/Booyaka101/hass-breakage-radar/validate.yml?branch=main&style=flat-square&label=validate&labelColor=181816&color=1f6f4a"></a>
  <a href="https://github.com/Booyaka101/hass-breakage-radar/actions/workflows/crawl.yml"><img alt="Daily crawl" src="https://img.shields.io/github/actions/workflow/status/Booyaka101/hass-breakage-radar/crawl.yml?branch=main&style=flat-square&label=crawl&labelColor=181816&color=1f6f4a"></a>
  <img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-5c5a54?style=flat-square&labelColor=181816">
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/github/license/Booyaka101/hass-breakage-radar?style=flat-square&label=license&labelColor=181816&color=5c5a54"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> &nbsp;&middot;&nbsp;
  <a href="#screenshots">Screenshots</a> &nbsp;&middot;&nbsp;
  <a href="#pipeline">Pipeline</a> &nbsp;&middot;&nbsp;
  <a href="#telemetry">Telemetry</a> &nbsp;&middot;&nbsp;
  <a href="#reference">Reference</a> &nbsp;&middot;&nbsp;
  <a href="#are-you-the-author-of-a-flagged-integration">Authors</a>
</p>

**Which of my custom integrations stop working, and in which Home Assistant release?**

Breakage Radar reads upcoming API removals out of Home Assistant core, crawls the HACS integration and card plugin catalogues every day, publishes a static board and schema-1 index, and ships a zero-dependency Home Assistant integration that scans your installed source locally.

📊 **Board:** <https://booyaka101.github.io/hass-breakage-radar/>: what breaks
*when*: anything already past its release date first, then what breaks within
90 days, with everything later collapsed below. Every release heading carries
its estimated date ("Home Assistant 2026.10 - 7 October 2026 - in 46 days",
first Wednesday of the month per Home Assistant's published schedule).
🤖 **Index:** <https://booyaka101.github.io/hass-breakage-radar/index.json> (schema 1,
with `release_date` and `days_until` on every entry and release)
📡 **Feed:** <https://booyaka101.github.io/hass-breakage-radar/feed.xml>: one item per
Home Assistant release, carrying what that release removes and which integrations still
use it, so you can follow along without polling the index. Paste it into a feed reader,
or into Home Assistant's own `feedreader` integration; open it in a browser and it
renders as a page.

**Current coverage:** See the [live board](https://booyaka101.github.io/hass-breakage-radar/)
or the `coverage` object in [`index.json`](https://booyaka101.github.io/hass-breakage-radar/index.json)
for repository and finding counts from the latest published crawl. The board also
lists announced removals without a detector, so you can see their deadlines even
when Radar cannot check for them.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/demo-dark.svg">
    <img alt="Breakage Radar local check terminal replay" src=".github/assets/demo-light.svg" width="100%">
  </picture>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <img alt="" src=".github/assets/divider-light.svg" width="100%">
</picture>

## Screenshots

<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="https://raw.githubusercontent.com/Booyaka101/hass-breakage-radar/main/images/board.png"
           alt="The public board: a count of integrations breaking within 90 days, then each Home Assistant release with its estimated date and the time remaining"
           width="100%"><br>
      <sub>Public board grouped by target release</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <img src="https://raw.githubusercontent.com/Booyaka101/hass-breakage-radar/main/images/schedule-summary.png"
           alt="A Repairs summary showing a future deadline and a newer tag where Radar did not detect the finding"
           width="100%"><br>
      <sub>Repairs summary with future deadlines</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="https://raw.githubusercontent.com/Booyaka101/hass-breakage-radar/main/images/upgrade-preview-service.png"
           alt="Breakage Radar service page showing Scan now, Home Assistant 2026.12 as the target, and one target blocker"
           width="100%"><br>
      <sub>Upgrade preview service page</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <img src="https://raw.githubusercontent.com/Booyaka101/hass-breakage-radar/main/images/upgrade-preview-dashboard-mobile.png"
           alt="Optional mobile dashboard showing one known blocker, an incomplete scan, a See findings link, and a Scan now button"
           width="260"><br>
      <sub>Optional mobile sidebar dashboard</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="https://raw.githubusercontent.com/Booyaka101/hass-breakage-radar/main/images/repairs-list.png"
           alt="The Home Assistant repairs panel showing one notification per imminent integration plus a single summary"
           width="100%"><br>
      <sub>Imminent Repairs notifications</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <img src="https://raw.githubusercontent.com/Booyaka101/hass-breakage-radar/main/images/integration-notification.png"
           alt="An individual Repairs warning linking to a closed upstream issue without saying that a fix shipped"
           width="100%"><br>
      <sub>Individual alert with upstream link</sub>
    </td>
  </tr>
</table>

<p align="center">
  <img src="https://raw.githubusercontent.com/Booyaka101/hass-breakage-radar/main/images/options.png"
       alt="The options dialog, choosing how far ahead to be alerted"
       width="680"><br>
  <sub>Options dialog: alert window, exclusions, and preview target</sub>
</p>

<details>
<summary><strong>Watch the introduction (Byte of Geek on YouTube)</strong></summary>

[![Watch Byte of Geek introduce Breakage Radar on YouTube](https://i.ytimg.com/vi/8aUluWGlRpU/hqdefault.jpg)](https://www.youtube.com/watch?v=8aUluWGlRpU)

[Watch the Breakage Radar walkthrough on YouTube](https://www.youtube.com/watch?v=8aUluWGlRpU).
Thanks to [Byte of Geek](https://www.youtube.com/@Byteofgeek) for making the
walkthrough and letting us feature it here. Check out his channel for more
Home Assistant videos.

</details>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <img alt="" src=".github/assets/divider-light.svg" width="100%">
</picture>

## Quick Start

### Via Marketplace (Home Assistant 2026.11 and newer)

1. Go to **Settings → Marketplace** and search for **Breakage Radar**.
2. Open the listing and select **Install**. Follow any restart prompt in **Repairs**.
3. If setup doesn't open automatically, go to **Settings → Devices & services → Add integration** and select **Breakage Radar**.

Breakage Radar is in the default catalog, so you don't need to add the repository
manually or connect a GitHub account. If you already installed it through HACS,
Home Assistant [migrates your installation automatically](https://www.home-assistant.io/integrations/marketplace/#coming-from-hacs).

### Via HACS (Home Assistant older than 2026.11)

[![Open Breakage Radar in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Booyaka101&repository=hass-breakage-radar&category=integration)

1. Open **HACS** and search for **Breakage Radar**.
2. Download it and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration** and select **Breakage Radar**.

### Manually

Copy `custom_components/breakage_radar/` into your Home Assistant `config/custom_components/`
directory and restart, then add the integration from the UI.

The config flow has a single confirmation step. Under **Configure** you can
set the Repairs alert window, exclude integrations or cards, and override
the Upgrade Preview target.

### Check an integration or card locally

```bash
python tools/check_local.py /path/to/your-integration
```

Or add the GitHub Action ([`action.yml`](action.yml)) to your repository workflow:

```yaml
- uses: actions/checkout@v7
- uses: Booyaka101/hass-breakage-radar@v1.30.1
```

See [For integration & card maintainers](#for-integration--card-maintainers) for a copy-paste workflow and status badge.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <img alt="" src=".github/assets/divider-light.svg" width="100%">
</picture>

## Pipeline

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/pipeline-dark.svg">
    <img alt="Breakage Radar five-stage pipeline: Extract, Catalog, Scan, Publish, HA Box" src=".github/assets/pipeline-light.svg" width="100%">
  </picture>
</p>

| | What it is | Where it runs |
|---|---|---|
| **A. The crawler** | `tools/`: extracts rules from Home Assistant core, fetches the HACS integration **and plugin** catalogues, scans each repository's `custom_components/**/*.py` and card JavaScript, publishes `docs/index.json` + a static board | GitHub Actions, daily |
| **B. The integration** | `custom_components/breakage_radar/`: downloads the index every 12 h, matches it against what is installed, **runs the same matchers over your own installed source and cards**, exposes one sensor and raises a repairs issue | Your Home Assistant box |

No server, no account, no API key, no third-party runtime dependency. The integration's
`manifest.json` declares `"requirements": []`.

Inside `custom_components/breakage_radar/`, one job per module:

| Module | Job |
|---|---|
| `__init__.py`, `config_flow.py`, `const.py` | standard Home Assistant wiring |
| `coordinator.py` | fetch the index, drive the scan off the event loop, cache it |
| `discovery.py` | what is installed (`{domain: version}` from each `manifest.json`) |
| `scanner.py` | run the matchers over installed source; count what it could not read |
| `report.py` | decide what index + local scan add up to, and at which level |
| `repairs.py`, `sensor.py` | how that surfaces in Home Assistant |
| `rules_engine.py` | the AST matchers, vendored byte-for-byte from `tools/` |
| `schedule.py` | release label → estimated date, vendored the same way |

`discovery.py`, `scanner.py` and `report.py` import no `homeassistant` symbols at all,
which is why the exact code that runs on your box is unit-tested without a Home
Assistant install.

### Import-resolved AST matching

Rules pin deprecated calls to their exact Home Assistant module instead of grepping bare symbol names, avoiding false positives when another module exposes the same function name:

```diff
- from homeassistant.helpers.entity_registry import async_generate_entity_id  # breaks in 2027.2
+ from homeassistant.helpers.entity import async_generate_entity_id           # supported
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <img alt="" src=".github/assets/divider-light.svg" width="100%">
</picture>

## Telemetry

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/metrics-dark.svg">
    <img alt="Measured index coverage telemetry from docs/index.json" src=".github/assets/metrics-light.svg" width="100%">
  </picture>
</p>

Live totals are published daily in [`docs/index.json`](https://booyaka101.github.io/hass-breakage-radar/index.json) (snapshot above from `2026-12-22`: 8,136 catalog repositories scanned across 6,689 integrations and 1,447 card plugins, 4,275 findings across 519 matchable rules).

Sample finds from the v1.0.0 crawl slice, each hand-verified against the repository's own source:

| Integration | Breaks in | Why |
|---|---|---|
| `XiaoMi/ha_xiaomi_home` (22 k ★) | 2027.7 | `battery_level` and `location_name` properties on a device tracker entity |
| `WulfgarW/homeassistant-pycupra` | 2027.5 | module-level `async_setup_scanner` in `device_tracker.py` |
| `PaulAnnekov/home-assistant-padavan-tracker` | 2027.5 | `get_scanner` **and** a `DeviceScanner` subclass |
| `404GamerNotFound/vserver-ssh-stats` | 2027.8 | `async_update_device(remove_config_entry_id=…)` and `DeviceInfo(via_device=…)` |

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <img alt="" src=".github/assets/divider-light.svg" width="100%">
</picture>

## Reference

<details>
<summary><strong>Why Breakage Radar exists</strong></summary>

Home Assistant announces API removals a year ahead on the developer blog and marks
them in code with `breaks_in_ha_version=`. Core integrations get migrated.
Custom integrations don't get those migrations. The maintainer of a community
integration you installed two years ago may not be reading the developer blog.

Worse, the warning never reaches *you*. In `homeassistant/helpers/frame.py`:

```python
def report_usage(
    what: str,
    *,
    breaks_in_ha_version: str | None = None,
    core_behavior: ReportBehavior = ReportBehavior.ERROR,
    core_integration_behavior: ReportBehavior = ReportBehavior.LOG,
    custom_integration_behavior: ReportBehavior = ReportBehavior.LOG,
    ...
) -> None:
```

`custom_integration_behavior` defaults to **LOG**. A custom integration that uses a
doomed API gets one line in `home-assistant.log`, while it still works. On upgrade
day it simply stops. And Repairs deliberately will not carry the warning; from the
architecture discussion that approved the legacy device tracker removal
([#1375](https://github.com/home-assistant/architecture/discussions/1375)):

> "Repairs must be user actionable, and in this case, they can't solve it." - Frenck

Breakage Radar closes that gap. It reads the removals out of Home Assistant's own
source, crawls every custom integration in the HACS catalogue for them, publishes the
result as a public index, and ships a Home Assistant integration that tells you which
of **your** installed integrations are on the list and when they die.

</details>

<details>
<summary><strong>How this differs from Spook, and from reading the log</strong></summary>

Two questions come up every time this gets posted, so they belong here rather than in
a comment thread.

**Spook** inspects the instance you are running and reports what is wrong with it
*now*: entities an automation references that no longer exist, action calls that point
at nothing, orphaned entities an integration left behind, YAML it cannot parse.
It surfaces those through Repairs and will often fix them for you. It does not read the
source of your custom integrations, and it has no opinion about a core API that works
perfectly today and is deleted in 2027.8. That second thing is the only thing Breakage
Radar looks at, so the two barely touch. Run both. If Spook has since grown a check that
overlaps, open an issue and this paragraph gets corrected.

**The log** is the closer call, and it is a real answer. Home Assistant calls
`report_usage()` when deprecated code actually runs, and for a custom integration that
lands in `home-assistant.log` naming the release that removes it. Grep your log and you
will catch a lot of this.

What a log cannot report is a call that did not happen. A deprecated call inside an
error handler, or behind a config option you never set, stays silent until the day it
fires, which may well be the upgrade that removes it. A log also cannot tell you about
an integration you have not installed yet, and it cannot help an author check their own
repository without a running instance. Static analysis reads every branch of the source,
covers the whole HACS catalogue, and runs in a checkout.

Where the log wins is precision, and that is worth saying plainly: it observed the call,
so there is nothing to argue about, while a finding here is a static match and can be
wrong. [#25](https://github.com/Booyaka101/hass-breakage-radar/issues/25) tracks running
a real log against the rule set as an answer key, in both directions.

</details>

<details>
<summary><strong>What you get in Home Assistant (Upgrade preview, binary sensor, custom repos, scan comparison, sidebar dashboard)</strong></summary>

To check an upgrade, open **Settings → Devices & services → Breakage Radar → 1 service**.
Home Assistant calls the link **1 service**. On that page, read **Upgrade preview**
and **Next step** alongside **Home Assistant target** and the two counts:
**Affected integrations** counts integrations across all deadlines, while
**Target blockers** counts integrations and cards due by the selected release.

In this test setup, two integrations have findings, but only one blocks the
selected release.

The target defaults to the next stable release. To check a
different release, open the integration's options and enter a release series
such as `2027.5`. Clear that field to return to the automatic target. This
doesn't change the Repairs alert window. Later deadlines still appear in
**Repairs** and don't count as blockers for the selected target.

After updating a custom integration or card, press **Scan now** on the same
service page. **No known blockers** means Radar found none for that target in
the code and rules it checked. If some installed code couldn't be checked,
**No blockers found in available checks** means just that. Neither result
guarantees that an upgrade will work. The preview distinguishes limited
coverage from an outdated index or a failed check. **Last checked** advances
after a completed partial scan. Its **Last full local scan** attribute only advances after a
current local check without coverage gaps. Both reset when Radar reloads.
If an installation changes during a check, run **Scan now** again before
relying on the result. Findings without a removal date stay in Repairs but
are not counted as target blockers or treated as already broken.

Select **Upgrade preview**, then open its **⋮ menu → Details** to see coverage:
checked locally, partially checked, public index only (not checked locally), or not checked. A
minified or compressed card bundle may have a public index match by repository
name. This does not verify the installed version or bundle, and repeating the
scan on the same files will not change that limitation. If the public index
reports that it checked zero files, the card stays unchecked. Card coverage describes
files discovered under `www/community`, not the resources loaded by a dashboard.
In **Target blockers → ⋮ → Details**,
you can see the installed version when known, the removal deadline, and links
to the best available evidence. A checked tag or closed report is not proof
that a fix shipped. Each list shows up to four entries to stay within Home Assistant's
16 KB recorder attribute limit. For the full lists, enable the optional **Breakage Radar**
sidebar panel in integration options (which displays the full coverage breakdown and
all coverage gaps) or use **Download diagnostics** on the integration page. A partial
recheck keeps warnings it could not verify and clears independently verified fixes.

#### `binary_sensor.breakage_radar_upgrade_blockers` states

The **Upgrade blockers** problem binary sensor summarizes upgrade readiness for your
selected Home Assistant target:

| State | Meaning |
|---|---|
| `on` | At least one target blocker was found (`blocker_count > 0`), even when local coverage is incomplete. |
| `off` | Zero target blockers were found after a complete local scan (`full_local_scan` is true). |
| `unknown` | The scan completed normally with zero known blockers, but local coverage was limited (for example minified card bundles or unconfirmed matches), so a clean upgrade cannot be confirmed. |
| `unavailable` | A scan is currently running (`checking`), the index download failed, or the local scan or index is `stale` or `failed`. |

#### Custom repositories and minified cards

Breakage Radar reads repository metadata from Home Assistant **Marketplace** (`.storage/marketplace.repositories` and `marketplace` `update.*` entities) as well as legacy **HACS** (`.storage/hacs.repositories` and `hacs` `update.*` entities) to disambiguate card names and match installed versions.

- **Public crawl requests:** If you maintain or use a public GitHub custom card or integration not in the default HACS / Marketplace catalog, open a **Custom repository request** issue (or submit a PR adding it to `data/extra_repos.json`) so the daily crawl includes it in `index.json`.
- **Opt-in GitHub source archive scan:** In Breakage Radar's integration options, you can enable **Fetch GitHub source archives for minified cards** (off by default). When a Marketplace or HACS card only ships minified bundles locally without sourcemaps, Radar fetches its GitHub source tarball at the installed version or commit, scans the unminified source in memory, and caches the result between scans. An optional **GitHub personal access token** can be configured in the same options dialog for private custom repositories or higher GitHub rate limits (validated on save and redacted from diagnostics).
- **Extra or leftover card bundles:** If an older release or manual install left extra `.js` or `.js.gz` bundles in `www/community/<card>/` that are not part of the installed GitHub release, Radar still verifies matching release bundles against the GitHub source and leaves the extra bundles flagged as unverified. Delete the listed leftover files (or uninstall and reinstall the card cleanly in HACS or Marketplace) and press **Scan now** to close the coverage gap.

When there are current target blockers or cards Radar could not fully check,
the **Upgrade preview** details also show a short checklist. Review blockers in
deadline order. On the target release, open dashboards that use the listed cards,
check that they display correctly, and try the controls you rely on. Press
**Scan now** after changing installed packages. If either details view has more
rows than it can show, use **Download diagnostics** for the full list. The
checklist does not recommend package versions or certify that an upgrade will work.

#### Compare scans before and after changing packages

This feature is experimental and off by default. To try it, open Breakage
Radar's integration options and turn on **Enable experimental scan comparison**.
Turning it off removes the comparison controls and restores the usual scan
behavior. Your custom entity names and IDs are kept, and your last saved
baseline stays on this Home Assistant instance if you want to resume later.

On the Breakage Radar service page, run **Scan now** and wait for it to finish.
Press **Save scan baseline** before changing integrations or cards. After
making changes, press **Scan now** again and open **Scan comparison → ⋮ → Details**.
Radar keeps one baseline on this Home Assistant instance until you replace it.
**Scan now** reads the files again. Scheduled checks may reuse cached results;
if they do, run a fresh scan to compare or save a baseline.
If you are comparing across a Home Assistant upgrade, set the same explicit
preview target for both scans instead of letting the target advance automatically.

**Not found in comparable local checks** means Radar no longer found that rule
for the component. It does not certify a fix. If the target, rules or component
inventory changed, the scan failed, or Radar could not fully check that
component, missing findings are listed as **Could not reverify** instead. The
same public index finding in both scans is not a local confirmation. Details
shows what each scan reported for findings Radar could not reverify. The
comparison does not change Repairs. Get the full comparison under **Download
diagnostics** on the integration page.

#### Optional: Pin Upgrade preview to your sidebar

For a verdict-first view, use the [native dashboard example](examples/upgrade-preview-dashboard.yaml).

The mobile example shows a partial check: Radar found one target blocker and
could not check all installed code.

1. As a Home Assistant administrator, go to **Settings → Dashboards** and add a
   dashboard from scratch named **Upgrade preview**. Set its URL to
   `radar-preview` and enable **Show in sidebar**.
2. Open the new dashboard and choose **Edit dashboard → ⋮ → Raw configuration
   editor**. Replace its contents with the example YAML and save. If your
   Breakage Radar entity IDs differ, find them under **Settings → Devices &
   services → Entities** and replace their IDs throughout the YAML. If you
   use a different dashboard URL, replace `/radar-preview/` in the links
   and the back path, too.
3. Open **Upgrade preview** from the sidebar. **See findings** opens the
   blockers and coverage gaps; **See coverage details** is available for a
   limited check with no known blockers. **Scan history and scope** is available when
   there are no findings to show. A failed download links back to earlier
   warnings in **Repairs** rather than showing them as current results.

The example uses built-in cards only and leaves existing dashboards and the
integration's service page unchanged.

`sensor.breakage_radar_affected`: the number of installed custom integrations with at
least one finding. The full report, including every message and link, is one click away
under **Download diagnostics** on the integration's page.

Findings come from two sources, and every `findings` entry says which:

* `source: local`: the integration parsed the **installed bytes** in your own
  `custom_components/` directory with the same ten AST matchers the crawler
  uses. Forks, renamed copies and integrations installed outside HACS get a real
  verdict this way, and there is no version skew: the scanned version *is* the
  installed version.
* `source: index`: the published index's verdict, used where the local scan
  could not reach one (for example a file over the size caps).

```yaml
state: 2
attributes:
  schedule:
    - release: "2027.5"
      due: "May 2027, about 9 months away"
      when: imminent
      domains: [some_tracker]
      count: 1
  findings:
    - domain: some_tracker
      rule_id: legacy-device-tracker-platform
      breaks_in: "2027.5"
      file: custom_components/some_tracker/device_tracker.py
      line: 12
      confidence: high
      source: local
      when: imminent        # broken_now | imminent | upcoming
      days_until: 21
  index_generated_utc: "2026-08-11T03:57:51Z"
  affected_domains: [some_tracker, another_integration]
  broken_now: {}
  broken_now_count: 0
  imminent:
    some_tracker: {release: "2027.5", days: 21}
  imminent_count: 1
  alert_window_days: 30
  not_analysed: [broken_thing]
  clean_count: 4
  files_scanned: 412
  unparsed_files: 1
  skipped_files: 0
  earliest_release: "2027.5"
  total_findings: 5
```

A domain that is nowhere in the index but parses clean locally lands in
the clean count; only a domain **neither** side could analyse stays in
`not_analysed`. `files_scanned`, `unparsed_files` and
`skipped_files` make a truncated scan visible, so it is never silently reported
as clean. The scan runs in an executor and is cached on each file's path and
metadata plus the rules fingerprint, so the 12-hourly
refresh re-parses nothing that has not changed.

</details>

<details>
<summary><strong>Three alert levels and automation example</strong></summary>

Every finding is sorted by how soon it bites, and that decides how loudly it appears:

| Level | When | What you see |
|---|---|---|
| `broken_now` | your running Home Assistant already reached the deadline | one **ERROR** Repairs issue per integration |
| `imminent` | the release is due inside the alert window (30 days by default) | one **WARNING** Repairs issue per integration, up to five |
| `upcoming` | further out | **one** summary issue listing what breaks in each release |

The summary tells you which integration breaks when, not just how many:

```
2026.10 - October 2026, about 2 months away: argoclima, miele, thermia
2026.11 - November 2026, about 3 months away: bosch, octopus_energy, spook
2027.8  - August 2027, about a year away: yandex_station
```

When Radar knows the upstream repository, an individual notification links to
releases and to the related issue or an issue search. In this example, GitHub
marks the issue completed, but that doesn't tell you whether a fix shipped.
Both Repairs dialogs shown here use test integrations.

Change the window under **Settings → Devices & Services → Breakage Radar →
Configure**: 30, 60 or 90 days, 6 months or a year. It applies immediately. However
wide the window, at most five notifications are raised at once, since the summary
lists every date anyway. Later deadlines still appear in the summary and panel
unless you limit **Only report deadlines within** (`report_window_days`), which
defaults to **All deadlines (no limit)** (`0`).

The same dialog takes a list of integrations to leave out. It offers whatever is
currently reported on your system, and anything you pick stops producing findings,
notifications and counts altogether. Nothing is ever excluded on your behalf: the
list starts empty, including for HACS itself, which is affected like anything else.

To see or restore an ignored or snoozed integration or card, use the
**suppressed** jump link below the filters in the Breakage Radar sidebar panel
and click **Unignore** or **Unsnooze** under **Suppressed components**, edit the
lists under **Settings → Devices & Services → Breakage Radar → Configure**, or
call the `breakage_radar.unignore` / `breakage_radar.unsnooze` action.

The point of the split is that Repairs has no snooze button. A dozen cards for
deadlines a year away would only teach you to ignore the panel, which is where every
*other* integration raises things you genuinely must act on. So distant deadlines stay
grouped and summarised, and a card only appears when there is something to do this
month: update the integration, replace it, or raise it upstream while the maintainer
still has time.

Home Assistant [releases on the first Wednesday of every
month](https://www.home-assistant.io/faq/release/), so a release label maps to an exact
expected date. The rule matches all eight 2026 releases to the day, and a test pins
that. It is computed rather than fetched, so a one-off rescheduled release would shift
it; `broken_now` never relies on it either way; it is decided by comparing your
running version to the deadline. Upgrading past a
deadline makes a finding *more* visible, never less.

Each issue links to the board and clears itself when an updated version no longer
contains the removed API, when the integration is uninstalled, or when a deadline
stops being imminent. None of them are fixable in place: the code lives in someone
else's repository.

Automate on it:

```yaml
automation:
  - alias: Warn me about doomed custom integrations
    triggers:
      - trigger: numeric_state
        entity_id: sensor.breakage_radar_affected
        above: 0
    actions:
      - action: notify.persistent_notification
        data:
          title: "{{ states('sensor.breakage_radar_affected') }} integrations will break"
          message: >-
            First deadline: Home Assistant
            {{ state_attr('sensor.breakage_radar_affected', 'earliest_release') }}.
            {{ state_attr('sensor.breakage_radar_affected', 'affected_domains') | join(', ') }}
```

</details>

<details>
<summary><strong>Plan an upgrade offline from diagnostics</strong></summary>

Download fresh diagnostics from **Settings → Devices & Services → Breakage Radar**,
then run this offline helper from a checkout of this repository (Python 3.12+):

```sh
python -m tools.upgrade_report breakage_radar.json --target-version 2026.12
```

It separates findings due **on or before** the target release from later findings
and unknown deadlines. Existing overdue findings are included. Both the Home
Assistant download envelope and its inner `data` object are accepted. No files
are uploaded and no network requests are made.

Use `--format json` for the full evidence and `--previous earlier.json` to compare
observations with an earlier export. A disappeared finding is **not a confirmed
fix**: rules, coverage, and installed code may have changed. The comparison ignores
line-number moves but distinguishes rule, file, component kind, and deadline.
Text and JSON comparisons include newly and no-longer-observed findings with
locations. Text output explicitly labels incomplete comparisons.
Repeated matches in a file are counted; unmatched locations are representative
when line numbers have moved, not proven added or removed lines. Coverage gaps
in either export make the comparison incomplete. Unchanged locations are matched
first. A historical baseline is not rejected solely for being old; its missing
metadata, failed scans, or partial coverage still make the comparison incomplete.

The index must have a valid timezone-aware timestamp and be no more than seven
days old. Use `--max-index-age-days N` to choose another age limit. Future-dated
indexes (beyond five minutes of clock skew) are flagged too. This checks the index
date, not when your installed files were last scanned.

Local scans have a separate one-day limit (`--max-scan-age-days N`). Their
completion times and index-generation context are exported, along with discovered
integration versions at scan time. Missing context, a changed index generation,
changed discovered versions, failed coordinator updates, or an in-progress scan
make coverage incomplete. These are scan/discovery labels, not cryptographic
proof of the installed bytes. Card versions are not established by discovery.

Exit codes: **0** means no known findings due by the target, **1** means findings
are due, and **2** means incomplete coverage or invalid input. Coverage gaps take
precedence over exit 1, but known findings are still shown. Truncated exports,
unknown components, ignored components, skipped files, and index-only evidence
are called out rather than treated as clean.

Diagnostics from the updated integration include local per-component coverage,
including card parse errors, size-cap skips, and unreadable directories. Older
exports remain readable, but missing coverage is flagged as incomplete. Update
the integration and download fresh diagnostics to obtain these fields. Detailed
coverage is not added to sensor attributes or the recorder. Text output escapes
terminal controls and non-ASCII characters; JSON preserves evidence as escaped
strings.

**No known findings is not a guarantee of compatibility.** This reads a saved
scan of known static rules, not your current installation. Check the index date
and re-scan before upgrading. These diagnostics do not establish fixed integration
releases. Keep exports private: they contain component names, versions, and paths.
The helper does not change Home Assistant, its alerts, or your installed files.
The integration also preserves the newer index if a refresh overlaps a background
scan, and keeps the scan-time version label on retained findings. Alert thresholds
and settings are unchanged.

</details>

<details>
<summary><strong>Run the crawler yourself, PR conflict hygiene, and Python 3.14</strong></summary>

Repository scans exclude directories named `test`, `tests`, `testing`, `fixtures`,
`__tests__` or `__fixtures__` before normalising `custom_components/` paths.
This keeps example test integrations out of both findings and manifest discovery,
while still supporting production layouts such as `src/custom_components/`.
Card repository JavaScript uses the same test-directory exclusions.

Python 3.12+ (3.14 strongly recommended, see *Which Python* below). No dependencies.

```bash
git clone https://github.com/Booyaka101/hass-breakage-radar
cd hass-breakage-radar

python tools/extract_rules.py     # -> data/rules.json      (from HA core source)
python tools/blog_rules.py        # -> merges blog + data/manual_rules.json
python tools/catalog.py           # -> data/catalog.json    (every HACS integration)
python tools/scan.py --limit 400  # -> data/findings.json + state/crawl.json
python tools/build_index.py       # -> docs/index.json + docs/index.html
```

Run them in that order. `extract_rules.py` **rewrites** `data/rules.json` from core alone,
so `blog_rules.py` must follow it to merge the hand-curated and prose rules back in.
The GitHub Actions workflow does exactly this.

Whether a rule is still *pending* is decided against the latest **released** core
version, not the dev branch the rules are read from. Dev bumps to N+1 as soon as
the N branch is cut, about two weeks before N ships, so during an RC window dev is
two releases ahead of what anybody runs, and comparing against it would retire
the RC release's rules in exactly the week a user can still act
([#46](https://github.com/Booyaka101/hass-breakage-radar/issues/46)). The released
version comes from PyPI (`info.version` of the `homeassistant` package), cached on
disk for six hours. When that lookup fails or the run is offline, the last release
PyPI did report is reused, and with nothing remembered at all the floor becomes dev
minus one. Both can only keep a just-shipped release listed a little longer, never
hide an unshipped one, and both say so in the run's output. Holding the remembered
value also keeps a failed request from moving `rules_hash` and queuing a
catalogue-wide rescan that would reverse itself the next day.

The same response lists every version PyPI holds, so a `2026.9.0b1` sitting
alongside a newest release of `2026.8.3` says 2026.9 is in its release
candidate period. The board shows that as its own tile and `index.json`
publishes it as `rc_release`, next to the `pending_floor` and
`pending_floor_source` the filters actually used. That is the window worth
acting in: the removals in an RC release land within days, not months.

Real output from `tools/extract_rules.py` on this machine:

```
INFO breakage_radar.tools: core version in tarball: 2026.9 (sha256 3b8456c44b40)
INFO breakage_radar.tools: scanned 9865 core files, 145 deprecation call sites
INFO breakage_radar.tools: wrote data/rules.json: 114 rules (62 future, 23 matchable)
INFO breakage_radar.tools:   2026.11    async_import_statistics(missing unit_class)
INFO breakage_radar.tools:   2027.1     async_register_info
INFO breakage_radar.tools:   2027.2     async_generate_entity_id
INFO breakage_radar.tools:   2027.6     FlowHandler.show_advanced_options
INFO breakage_radar.tools:   2027.8     async_device_info_to_link_from_entity
INFO breakage_radar.tools:   2027.8     async_remove_stale_devices_links_keep_entity_device
```

Real output from `tools/scan.py` and `tools/build_index.py`. This is the v1.0.0 crawl
slice, kept as a worked example of what a run prints. The published index has since
been widened by the daily job, so its totals are larger (see the figures at the top):

```
INFO breakage_radar.tools: 32 matchable rules (core 2026.9, rules_hash 0708f404a48c72d3)
INFO breakage_radar.tools: 3088/3088 repositories need a scan; this slice takes 1300
INFO breakage_radar.tools: [14/1300] 404GamerNotFound/vserver-ssh-stats  scanned  5 finding(s)  refs/tags/v1.5.6
INFO breakage_radar.tools: slice done in 1349s: scanned=1295, unreachable=3, error=2, with_findings=270, findings=659

INFO breakage_radar.tools: wrote docs/index.json and index.html: 270 affected of 1300 scanned (659 findings, 81 rules)
INFO breakage_radar.tools:   2026.10: 4 integration(s)
INFO breakage_radar.tools:   2026.11: 36 integration(s)
INFO breakage_radar.tools:   2027.5: 6 integration(s)
INFO breakage_radar.tools:   2027.7: 18 integration(s)
INFO breakage_radar.tools:   2027.8: 218 integration(s)
INFO breakage_radar.tools: rule hit-rates (repos hit / repos scanned):
INFO breakage_radar.tools:   device-registry-async-get-device               152 repo(s)   11.7%
INFO breakage_radar.tools:   device-info-via-device                          89 repo(s)    6.8%
INFO breakage_radar.tools:   device-registry-config-entry-mutation-params     34 repo(s)    2.6%
INFO breakage_radar.tools:   device-tracker-battery-level                    12 repo(s)    0.9%
INFO breakage_radar.tools:   legacy-device-tracker-platform                   6 repo(s)    0.5%
```

`state/crawl.json` remembers what was scanned at which version, so the next run only
revisits repositories that actually changed. `--limit` caps a run; least-recently-scanned
repositories go first, so coverage rotates on its own.

A slice is almost entirely waiting on the network: the 1.12.0 rescan measured under ten
percent CPU. Tarballs are therefore downloaded `--workers` at a time, ahead of the scan,
and every tag tarball is kept under `.cache/tarballs/` once fetched. A tag never moves,
so a cached one is right for as long as the catalogue points at it, and a rules or engine
change that requeues the whole catalogue becomes a local job of minutes rather than a
day of downloads. The whole catalogue is about 2.4 GB on disk, and branches are never
cached. CI passes `--no-tarball-cache`, because a
fresh runner would spend longer uploading the cache than it saved.

### The crawl conflicts with open pull requests, and that hides checks

The crawl commits `data/rules.json`, `docs/` and `state/` daily. A branch that touches
any of them conflicts within hours, and **GitHub cannot build `refs/pull/N/merge` for a
conflicted pull request, so it skips that pull request's checks entirely.** They do not
fail, they never run, and the page shows no checks rather than a red one. It reads like a
branch nobody pushed to.

Two things address it, because the cause cannot be removed entirely:

* `tools/rules_changed.py` keeps `data/rules.json` out of the commit when only its
  provenance stamps moved, which was the commonest trigger.
* `tools/pr_health.py`, run daily by `.github/workflows/pr-health.yml` just after the
  crawl, labels any open pull request GitHub reports as `CONFLICTING` and explains once
  what the missing checks mean. It runs from the default branch, because a workflow
  inside a skipped pull request cannot report on itself. `UNKNOWN` mergeability is left
  alone rather than guessed at, in either direction.

If a board PR conflicts, take `main`'s crawl output and regenerate rather than resolving
`docs/index.json` by hand:

```bash
git rebase origin/main
git checkout origin/main -- docs/index.json docs/index.html docs/feed.xml
python tools/build_index.py
```

### Which Python

Home Assistant's `dev` branch tracks the newest CPython syntax. As of core 2026.9 dev
it uses PEP 758 unparenthesized `except A, B:`, which needs **Python 3.14**. Measured
on the same tarball:

| Interpreter | Core files that fail to parse | Deprecation call sites found |
|---|---|---|
| 3.11 | 23 | 98 |
| 3.12 | 11 | 115 |
| **3.14** | **0** | **145** |

Running on an older interpreter silently loses rules from `device_registry.py`,
`device_tracker/legacy.py`, `trigger.py` and `config_entries.py`. The extractor never
hides this: `rules.json` records `extractor_python`, `counts.core_files_unparsed` and
the full `unparsed_core_files` list, and logs a warning. The GitHub Actions workflow
pins 3.14.

</details>

<details>
<summary><strong>How rules are chosen, import resolution, and all 14 matcher types</strong></summary>

There are three sources, and they are not equally trusted.

**1. Extracted from core (`origin: core-ast`).** Every call in `homeassistant/**/*.py`
that passes a string literal to `breaks_in_ha_version`. The message is then turned into
a matcher only when it names something specific enough:

* `"calls async_device_info_to_link_from_entity, which is deprecated…"` → a `call`
  matcher, pinned to the module that defines it.
* `"doesn't specify unit_class when calling async_import_statistics"` → read off
  the `if` the marker sits under, not off the sentence. `if "unit_class" not in
  metadata` is a key of the `metadata` argument, so it becomes a
  `call_missing_arg_key` matcher; `if new_unit_of_measurement is not UNDEFINED and
  new_unit_class is UNDEFINED` is a real keyword, and the first half of it becomes
  `requires`. The prose cannot tell those apart, and reading it as a keyword is what
  shipped 99 wrong findings in 1.11.0: `unit_class=` is not a keyword
  `async_import_statistics` accepts at all, so the matcher fired on every caller,
  correct ones included. The enclosing `def` is also the target, because core's
  `mean_type` marker inside `async_add_external_statistics` names
  `async_import_statistics`. A guard neither shape fits is published as prose and
  recorded in `discarded_markers` as `unreadable_guard`.
* `"calls `async_listen` which is deprecated"` → a `call` matcher pinned to
  `homeassistant.components.labs.helpers`. `async_listen` is 12 characters and everybody
  has one, so the pin is what makes it a rule: the engine only fires where the file's
  imports prove the call reaches that module, and `self.async_listen(...)` or
  `from .bus import async_listen` never do.
* a marker on a property of a Home Assistant entity base class → an `attr` matcher
  **scoped to that class**. The 2026.9 removal of vacuum `battery_level` reads as
  `{"type": "attr", "names": ["battery_level"], "in_class_base": ["StateVacuumEntity"]}`,
  so a class deriving from `StateVacuumEntity` is a finding and `class Foo:
  battery_level = 50` is not.

A *bare* auto-derived symbol must still be at least 18 characters and survive a denylist,
because on its own it would match everybody's own helper of the same name. Bare means
neither pinned to the core module that defines it nor scoped to the class it is
deprecated on; in both cases what identifies the deprecation is the pair, not the word,
and the length gate does not apply. Since every `call` matcher carries its module, the
gate is left with deprecated class names, which have no such proof. Everything else is
published for the board but never claims a repository is affected, and the count of
markers dropped that way is on the board, in `counts.markers_discarded`, and in what
`tools/check_local.py` prints before its verdict.

Scoping only fires for classes integrations are meant to subclass, which Home Assistant
names `<Domain>Entity`. A deprecation on `ConfigFlow` or `DeviceRegistry` gets no scoped
rule: nobody overrides those, so the rule would never match anything. That is a
deliberate undercount.

A keyword the prose supplies gets the same treatment. Core writes *"calls
`async_get_or_create` with a `via_device` referencing the device itself"*, and reading
"calls X with Y" off that sentence yields the keyword `a`. Until 1.12.0 two such rules
shipped matchable and could never fire. A derived keyword now has to be plausible as a
Python one: never a stopword, and if it is under four characters or carries no
underscore it has to appear verbatim as a parameter name somewhere in the same core
file. Rejected markers are published as prose and counted in
`counts.markers_discarded`, so the gap is a number rather than a silence.

The same pass also reads core's *other* removal mechanism, which has nothing to do with
`report_usage`. A module declares
`_DEPRECATED_TrackerEntity = DeprecatedAlias(_TrackerEntity, "homeassistant.components.device_tracker.TrackerEntity", "2027.6")`
and hands its `__getattr__` to `check_if_deprecated_constant`, so the warning fires on
the *import*. Those become `import_from` rules at `high` confidence: a named import from
an exact module has no receiver to infer, so the 18-character gate does not apply. They
are keyed on the deprecating module, never the symbol alone, because the same name
imported from the replacement path is the fix rather than the problem.

Core's `DeprecatedEntityProperty` and `DeprecatedEntityAttr` declarations become
`entity_member` rules when the base class registers them in `__init_subclass__`.
Radar checks direct definitions on subclasses it can trace to that exact Home
Assistant base, including imported base classes and mixins in the same
integration. It reports the definition Home Assistant would pick, not every
class that inherits it. It can follow explicit local generic bases and imports
chosen by a proven `TYPE_CHECKING` branch. It does not infer dynamic definitions,
instance accesses, or inheritance through external dependencies. If an
unresolved base could win over an inherited member, Radar does not flag it.

Core deletes a deprecation shim in the release it removes the API in, so the marker a
rule was read from disappears at the moment the rule matters most: the API is already
gone on `dev`, and the repositories still calling it break on the release everybody is
about to install. A rule that goes missing that way is carried forward with
`retained_since` set to the core version it vanished in, as long as it is matchable and
its `breaks_in` has not shipped yet. It retires by itself at that release, `counts.retained`
says how many are being carried, and the crawl annotates the run so the deprecation can
be written into `data/manual_rules.json` before then. A marker this run's own gates
refused is not carried, so tightening a gate still takes a rule out, and a core file the
interpreter cannot parse aborts the run before any of this: unreadable is not deleted.

**2. Hand-curated (`origin: manual`, `data/manual_rules.json`).** Removals announced in
prose with no `report_usage` call behind them: the legacy device tracker platform API,
the device registry single-config-entry changes, the device tracker property removals.
Each one quotes its source post.

A rule can also carry `reports_in`, the release the API starts logging a warning in when
that is earlier than the release it is removed in. `DeviceEntry.config_entries` warns
from 2026.10 and is removed in 2027.10, and a board showing only one of those either
hides the logs filling up next month or moves a two-year deadline forward by two years.
It is a second date on the same rule, never a second deadline: ordering, bucketing and
retirement all key off `breaks_in`. A rule whose two releases are the same carries no
`reports_in` at all, and renders exactly as every other rule does.

A rule can also carry `search`, which replaces the term its repositories are searched
for upstream. The term is otherwise the last dotted part of the symbol, so
`DeviceRegistry.devices` becomes `devices`. Asking GitHub for both terms across all 125
repositories the rule affects, the bare term finds a report in 53 of them and
`device_registry.devices` in 16, and only 13 of those are the same issue. The other 40
are about something else: "no devices in home tab", "Devices duplicated after upgrade".
`device-registry-devices-mapping` asks for the dotted term instead.

Core, and the blog itself, sometimes carry a marker for the same removal whose message
is prose the extractor cannot turn into a matcher. A hand-written rule can name those
ids in `supersedes`, and the merge drops them: two board entries for one deprecation,
one of them with no matcher and no advice, reads as two problems.

**3. Blog prose (`origin: blog`).** Every removal sentence found on
<https://contributors.home-assistant.io/blog/>, published as `matchable: false` so the
board shows the deadline even when no static check exists. A post that only dates the
end of a support window counts as one too, unless the removal written beside it lands
a release later, which makes the window an early warning about that removal rather
than a deadline of its own.

### Why matching resolves imports

A rule written from a spec is a hypothesis, and this one was wrong on the first crawl
slice. `entity_registry.async_generate_entity_id` is removed in 2027.2;
`entity.async_generate_entity_id` is fine. They share a name. A naive matcher flagged
`0xAlon/dolphin`, which imports the healthy one.

So every `call` matcher can be pinned to a module, and the engine builds an import map
before it fires:

```python
from homeassistant.helpers.entity import async_generate_entity_id           # no finding
from homeassistant.helpers.entity_registry import async_generate_entity_id  # finding
from homeassistant.helpers import entity_registry as er                     # finding
from .my_own_registry import async_get_device                               # no finding
```

Where the receiver is only known at runtime (`registry.async_get_device(...)`), the
import graph cannot prove anything, so those rules opt in explicitly with
`allow_unresolved_attribute` and are published at `confidence: medium`.

`docs/index.json` publishes every rule's measured `repos_hit`, so a rule that fires on
an implausible fraction of the catalogue is visible rather than quietly taxing everyone.

### Matcher types

| Type | Fires on |
|---|---|
| `moduledef` | a module-level `def`/`async def` with one of `names` |
| `classbase` | a `class` deriving from one of `bases` |
| `attr` | a property or `_attr_` assignment named in `names` |
| `entity_member` | a class member in `names` on a subclass of an exact imported base in `bases`, unless the same class supplies one of the replacements in `native_names` |
| `attr_access` | reading `something.<name>` |
| `attr_access_typed` | reading `something.<name>` where the receiver is first proved, by single-file inference, to come from the helper module the matcher names. Built for `DeviceEntry.config_entries`, whose name collides with `hass.config_entries` |
| `container_use` | a *deprecated use* of a container attribute on a proved registry: subscription, a lookup method, or membership by device id on `registry.devices`. Iterating the very same attribute stays supported |
| `call` | a call to one of `names` |
| `call_kwarg` | a call to one of `names` passing any keyword in `kwargs` |
| `call_missing_kwarg` | a call to one of `names` *not* passing `kwarg`, and passing every keyword in `requires` if there is one. Core arms some of these checks only when a related keyword is present |
| `call_missing_arg_key` | a call to one of `names` whose mapping argument (`arg`, `arg_index`) provably does not set `key`. For options core takes inside a `TypedDict` argument rather than as keywords: a dict literal, a `constructors` call, or a local or module-level name that resolves to one. A mapping the file cannot read in full (spread from `**`, built by a helper, mutated through `update()`, or handed in as a parameter) is never a finding |
| `call_hass_argument` | a call to one of `names` that passes `hass`, for `@deprecated_hass_argument`, where the *argument* is deprecated, not the function |
| `import_from` | `from <module in modules> import <name in names>`, for core's other removal mechanism, `_DEPRECATED_X = DeprecatedAlias(...)` behind a module `__getattr__`, where the import itself is what breaks. The module is the whole rule: the same name imported from the replacement path is the fix |
| `js` | an anchored `token` in `.js`/`.ts`/`.mjs` source, comments stripped, only in files that reference the WebSocket API. Built for the device registry WebSocket deprecations, which break Lovelace cards rather than Python integrations |

Any matcher can be narrowed with `files` (exact basenames); `attr` matchers can also
require `in_class_base`.

`attr_access_typed` and `container_use` need to know what counts as proof, so they
carry the helper module they trust rather than hard-coding one. Both walk the same
scope inference. The keys, as used by `device-entry-config-entries` and
`device-registry-devices-mapping` in `data/manual_rules.json`:

| Key | Meaning |
|---|---|
| `module` | the helper module every proof below has to resolve to |
| `registry_factory` | function returning the registry, e.g. `async_get` for `dr.async_get(hass)` |
| `registry_types` | type names that prove a registry when used as an annotation |
| `entry_types` | type names that prove an entry when used as an annotation |
| `entry_methods` | registry methods returning an entry, called on a proved receiver |
| `entry_containers` | mappings on a proved registry whose values are entries, e.g. `devices` |
| `entry_functions` | module-level functions returning entries, resolved through the import map |
| `entry_params` | `{function name: 1-based parameter}` typed by a platform contract rather than by an annotation |
| `container` | (`container_use`) the attribute on the registry the rule is about, e.g. `devices` |
| `uses` | (`container_use`) which uses of it break: `subscript`, `method`, `membership`, or `any` for an attribute deprecated outright |
| `methods` | (`container_use`) the lookup methods that count, e.g. `get`, `values`, `keys` |

Names are proved per scope, nested scopes inherit their enclosing one, and a registry
assigned to an attribute (`self._registry = dr.async_get(hass)`) is proved for the
whole class, since that assignment usually lives in `__init__` and the lookups do not.

`container_use` exists because `registry.devices` is not deprecated. Using it as a
mapping is. Core's replacement is a view whose `__getitem__`, `__contains__` and
`__getattr__` report, while `__iter__` and `__len__` do not, so `reg.devices[device_id]`
and `reg.devices.get(x)` break in 2027.9 while `for device in reg.devices` and
`len(reg.devices)` do not. Membership fires only where the left operand reads like a
device id, meaning a string literal or a name ending `_id`, because core reports string
membership only, and `device_entry in reg.devices` is the supported form.

The engine lives in `tools/rules_engine.py` and is vendored byte-for-byte at
`custom_components/breakage_radar/rules_engine.py`, so the crawler and the
integration's local scan can never disagree about the same source. A test
asserts the two copies are identical.

</details>

<details>
<summary><strong>The worked example (legacy device tracker platform)</strong></summary>

A custom integration on the legacy device tracker platform API:

```python
# custom_components/fixture_tracker/device_tracker.py
"""Fixture: a custom integration still on the legacy device tracker platform API.

A module-level ``setup_scanner`` in a file named ``device_tracker.py`` is the
legacy platform entry point Home Assistant removes in the 2027.5 release.
"""

from homeassistant.const import CONF_HOST

DOMAIN = "fixture_tracker"


def setup_scanner(hass, config, see, discovery_info=None):   # <- line 12
    ...
```

produces **exactly one** finding:

```json
{
  "rule_id": "legacy-device-tracker-platform",
  "breaks_in": "2027.5",
  "file": "custom_components/fixture_tracker/device_tracker.py",
  "line": 12,
  "confidence": "high"
}
```

and with it installed the sensor reads `1` with
`schedule[0] == {release: "2027.5", domains: ["fixture_tracker"], ...}`.

Lookalikes produce **zero** findings: `setup_scanner` inside a class body is a method,
and `setup_scanner` in `sensor.py` is just a function with an unlucky name. Both are
pinned in `tests/test_scanner.py`.

The four legacy entry points the rule looks for are not guessed. They are the exact
list core dispatches on in `homeassistant/components/device_tracker/legacy.py`:

```python
"async_get_scanner",
"get_scanner",
"async_setup_scanner",
"setup_scanner",
```

</details>

<details>
<summary><strong>Lovelace cards and skipped bundles</strong></summary>

On 2026-08-19 Home Assistant [deprecated parts of the device registry WebSocket
API](https://contributors.home-assistant.io/blog/2026/08/19/device-registry-websocket-api-changes/).
The device fields `config_entries`, `config_entries_subentries` and
`primary_config_entry` are replaced by `config_entry_id` and
`config_subentry_id` (removed in Core 2027.8), and the command
`config/device_registry/remove_config_entry` is replaced by
`config/device_registry/remove` (removed in Core 2027.9). Nothing is broken
today, since core derives the old fields from the new ones until then. What
breaks on the deadline is not Python: it is the HACS **Lovelace cards** that
read device registry results over the WebSocket.

So the crawl now takes the HACS plugin category too, and matches `.js`, `.ts`
and `.mjs` source with anchored token rules: comments are stripped first, and a
rule only fires in a file that also references the WebSocket API (`callWS`,
`sendMessagePromise`, `subscribeDeviceRegistry`, or a `config/device_registry`
string). A card whose only mention of a field is in a doc comment produces
nothing.

**How skipped bundles are counted.** Many card repositories publish only a
compiled bundle. A `.min.js` file, or any file with a line over 5000
characters, is never matched. It is counted as `skipped_minified`, and
`node_modules`/vendored paths as `skipped_vendor`, per repository and in the
index's `coverage`. The board shows the total, so "0 findings" on a repo whose
only file was skipped reads as *not analysed*, never as clean. A TypeScript
card that ships both its source and its bundle is deduplicated to one finding
per rule, pointing at the source file.

On your own box the integration scans `www/community/**`, where Marketplace
and HACS install cards. It uses the same rules and raises Repairs issues with
the card name in the title. A card installed only as a minified bundle falls
back to the index's verdict on its source repository.

</details>

<details>
<summary><strong>Index format (schema 1)</strong></summary>

```jsonc
{
  "schema": 1,
  "generated_utc": "2026-08-08T12:00:00Z",
  "core_version": "2026.10",
  "latest_release": "2026.8",
  "rc_release": "2026.9",
  "pending_floor": "2026.9",
  "pending_floor_source": "pypi",
  "coverage": { "catalog_total": 3088, "repos_scanned": 900, "repos_affected": 190, ... },
  "releases": { "2027.5": ["some_tracker"], "2027.8": ["another"] },
  "release_dates": { "2027.5": { "release_date": "2027-05-05", "days_until": 256 }, ... },
  "rules": [
    { "id": "legacy-device-tracker-platform", "breaks_in": "2027.5",
      "message": "...", "source": "https://contributors.home-assistant.io/blog/...",
      "confidence": "high", "matchable": true, "hits": 3, "repos_hit": 3,
      "match": { "type": "moduledef",
                 "names": ["async_get_scanner", "get_scanner",
                           "async_setup_scanner", "setup_scanner"],
                 "files": ["device_tracker.py"] } }
  ],
  "integrations": [
    { "full_name": "someone/some-tracker", "domain": "some_tracker",
      "version": "1.4.0", "stargazers_count": 42, "earliest_breaks_in": "2027.5",
      "release_date": "2027-05-05", "days_until": 256,
      "findings": [ { "rule_id": "...", "breaks_in": "2027.5",
                      "file": "...", "line": 12, "confidence": "high" } ] }
  ],
  "clean_domains": ["..."],
  "unreachable_domains": ["..."]
}
```

`integrations` lists only repositories **with** findings. `clean_domains` lists the ones
scanned and found clean, so a consumer can tell "no problems" from "not looked at yet".

An affected integration may also carry `upstream`, recording what its own
repository says: whether it is archived, whether it accepts issues, and the most
relevant existing report if there is one. That is what lets a notification say
"already reported, add a reaction there" instead of sending everybody to open
the same issue. A closed issue can include GitHub's closure reason, but even
“completed” is not evidence that a fix shipped. This metadata is optional.

Repairs and confirmed Upgrade preview blockers require a match in the installed
source. Matches from the public index alone, or matches whose receiver or
operation could not be verified, are listed for review instead. Radar skips
recognised older-version fallbacks, but a scan is not a runtime test. These
rules for Home Assistant notifications do not change the CLI's exit-code policy.
An out-of-date or failed scan cannot open a new Repair or mark an installed
component clean. A previously confirmed Repair can stay visible with a note
until a fresh scan can recheck it, but is not carried over to a known new
integration version.

If a local scan still finds a problem in an installed integration, Repairs can
point to a newer HACS catalog tag whose source Radar scanned without detecting
the finding. Evidence is specific to that Python finding: other findings can
still be present in the tag. It appears in individual alerts or in the summary
for later deadlines. The optional `release_scans` index field maps a domain to
`[repository, tag, manifest_version]`. Radar does not use branch fallbacks,
prerelease version strings, incomplete Python scans, or outdated rules as
upgrade evidence. Check the tag in Marketplace (or HACS on older versions).
It is not a compatibility guarantee or a reason to clear the warning for the
installed copy. Tags appear as the normal crawler revisits repositories.

A search hit only becomes that report if its **title** says so, by naming the
deprecated symbol, by using a word like "deprecated" or "removed", or by naming a
release core has not shipped yet. A symbol pasted into the body of an unrelated bug
report is not evidence, and neither is "Not working on 2021.12" filed against a 2027
removal.

The fact records `checked_utc`, and a crawl re-asks every affected repository whose
fact is more than a week old, up to a few hundred a run. Facts found under a term
their rule no longer asks for go first, then the oldest. A repository
that never cuts another release is never rescanned, so without that its issue link
would stay published for good, however wrong it had gone. The report already
on file is fetched by number unless search finds a better candidate. Searching
can fail, miss a report, or lag a closure or reopening. A 404 on direct lookup
means the report is gone. What
survives a 404 is only what says not to file there, that the repository was archived
or had issues turned off. The report link goes with the tracker it pointed into.

Every `matchable: true` rule ships its matcher as the nested `match` object; that is
what lets the integration run the same rules over locally installed code without the
index changing shape for it.

</details>

<details>
<summary><strong>Configuration (CLI flags and environment variables)</strong></summary>

The Home Assistant integration has one setting, under **Settings → Devices &
Services → Breakage Radar → Configure**: how far ahead a deadline gets its own
notification (30, 60 or 90 days, 6 months, or a year). Everything outside that
window is listed in the summary instead.

For the crawler:

| Setting | Where | Default |
|---|---|---|
| Repos per run | `tools/scan.py --limit N` | `400` (upstream lookups cap at 400) |
| Rescan everything | `tools/scan.py --force` | off |
| One repository | `tools/scan.py --only owner/repo` | - |
| Politeness pause | `tools/scan.py --sleep 0.25` | `0` |
| Downloads in flight | `tools/scan.py --workers 16` | `8` |
| Tag tarball cache | `tools/scan.py --tarball-cache DIR`, `--no-tarball-cache` | `.cache/tarballs` |
| Owner-requested withdrawals | `tools/{catalog,scan,build_index}.py --excluded FILE` | `data/excluded.json` |
| Core branch | `tools/extract_rules.py --ref dev` | `dev` |
| Skip the blog crawl | `tools/blog_rules.py --no-network` | off |
| Force the catalogue fallback | `tools/catalog.py --force-fallback` | off |
| Working directory | `BREAKAGE_RADAR_ROOT` env var | the repo checkout |
| Check one local checkout | `tools/check_local.py <path>` | `.` |
| Check offline | `tools/check_local.py <path> --rules data/rules.json` | fetches the index |

Index URL and poll interval live in `custom_components/breakage_radar/const.py`
(`INDEX_URL`, `UPDATE_INTERVAL`) if you want to point the integration at your own crawl.

</details>

<details>
<summary><strong>Failure behaviour</strong></summary>

Everything below is covered by a test.

| Situation | What happens |
|---|---|
| Repository tag missing | falls back to `v`-tag, then `main`, then `master`; then `status: unreachable`, crawl continues |
| PyPI release lookup fails, or `--offline` | the last release it reported is reused, or dev minus one if none is remembered; the degradation is printed and the run continues |
| Repository has no `custom_components/` | recorded as scanned with zero findings |
| `SyntaxError` in third-party source | that file is skipped and counted; the run never aborts |
| GitHub returns 429 | exponential backoff (1 s, 2 s, 4 s), then the slice ends cleanly with state committed |
| Non-retryable HTTP status | one clear error line, no traceback |
| Corrupt tarball | `status: error` on that repo, crawl continues |
| Crawl interrupted | state and findings are checkpointed every 25 repositories |
| `index.json` unreachable from HA | the last good report is kept and the sensor goes **unavailable**; `last_error` says why |
| `index.json` is not schema 1 | rejected with a message rather than half-read |
| `custom_components/` missing or unreadable | empty report, no exception |
| An installed `manifest.json` is corrupt | the component still counts as installed, with an empty version |
| An installed integration's file will not parse or decode | counted in `unparsed_files`; the domain stays unknown with a reason, never falsely clean |
| An installed integration exceeds the local scan caps | counted in `skipped_files`; the index verdict is used if there is one |
| The local scan itself fails unexpectedly | logged, and the report falls back to index-only matching |
| The local scan is slow (many integrations, slow disk) | nothing waits for it: setup and refreshes return index results immediately, local results follow when the background scan finishes |
| Home Assistant is upgraded past a finding's deadline | the finding stays, reclassified `broken_now`, and Repairs escalates to ERROR |
| A release label cannot be turned into a date | no `imminent` opinion is formed; the finding is summarised rather than guessed at |
| The index ships no matchable rules | domains scan `unknown` with a reason; an empty rule set never reads as clean |
| The index ships a rule this installed engine is too old to run | the local scan reports which rule IDs it ran; any index finding it could not look for survives, attributed to the index. A local `clean` only speaks for the rules it actually ran |
| An integration directory is renamed or forked | matched by the domain its `manifest.json` declares, not the directory name |
| Very affected system | `details` caps at 100 entries and sets `details_truncated` |

</details>

<details>
<summary><strong>Tests</strong></summary>

```bash
python -m pytest              # offline; the whole suite
python -m pytest --run-network  # also hits codeload/GitHub for the live-core test
```

The extractor has a golden test against `tests/fixtures/core_mini.tar.gz`: five real
files copied verbatim out of home-assistant/core `dev`, with the archive's sha256
pinned in the test so the fixture cannot drift silently.

The Home Assistant integration is tested **without installing Home Assistant**:
`tests/conftest.py` registers minimal stand-ins for the handful of symbols the
integration imports, so `tests/test_integration.py` exercises the real shipped
`BreakageRadarSensor`, not a copy of its logic. If Home Assistant *is* installed, the
real package is used instead.

</details>

<details>
<summary><strong>Limitations</strong></summary>

* **A finding is static analysis, not a guarantee.** `confidence: medium` rules match a
  method name on an object whose type is only known at runtime.
* **Index coverage is partial by design.** One slice is capped so the daily job stays
  inside GitHub's rate limits; `coverage.repos_scanned` always states how much of the
  4 009-repo catalogue has been visited so far. Since 1.1.0 this matters less on your
  own box: whatever the crawl has not reached, the integration scans locally with the
  same rules.
* **The local scan is bounded.** Per integration it reads at most 2000 Python files of
  up to 1 MB each; anything beyond that is counted in `skipped_files` and the domain is
  reported unknown rather than clean.
* **The local scan parses with your box's own Python.** An installed file using syntax
  newer than your interpreter (for example PEP 695 `type` aliases on Python 3.11) is
  counted in `unparsed_files` and the domain falls back to the index verdict. The
  crawler parses with 3.14, so the index side never has this gap.
* **`attr_access_typed` infers types per scope, and errs towards silence.** It reports
  `DeviceEntry.config_entries` only where the receiver is proved in the scope that
  reads it, so a device entry built in another file, or handed over by a helper this
  file cannot see, is missed rather than guessed at. Measured on home-assistant/core: 51 of the 54 device-entry reads
  found, against 5 963 textual `.config_entries` occurrences, with no
  `hass.config_entries` among them. A missed
  call is a rule that stays quiet; a wrong one would waste a maintainer's afternoon,
  so the matcher is built to under-report.
  A receiver proved to be a `DeletedDeviceEntry` or a `ChildDeviceEntry` counts the
  same way, because both carry the properties. Nothing in the catalogue matches that
  way yet: every integration that has touched the 2026.9 classes reaches them through
  `getattr(dr, "ChildDeviceEntry", ())` so it still runs on 2026.8, and a name fetched
  at runtime is not a type any AST can prove.
* **A scoped `attr` rule resolves base classes one level, inside one file.** A class
  deriving from `StateVacuumEntity` is matched whether it names the base directly, under
  an import alias, dotted as `vacuum.StateVacuumEntity`, among several bases, or through
  an intermediate class defined in the same file. A chain that leaves the file
  (`from .base import BaseVacuum`) is not followed, because nothing in the file proves
  what `.base` derives from. Undercounting, again on purpose.
* **`imminent` is computed from the release schedule, `broken_now` is not.** The
  first-Wednesday rule is Home Assistant's published schedule and has been exact all
  year, but it is applied locally, not fetched; a release moved for a one-off reason
  would shift the window by a few days. Whether a deadline has already *passed* is
  decided by version comparison alone, so that half can never be wrong.
* **Card matching is text-level, not parsed.** The `js` rules anchor on the
  deprecated token, strip comments first, and require the file to reference the
  WebSocket API, but there is no JavaScript parser behind them. A minified
  bundle is never guessed at: it is skipped and counted instead.
* **Themes and AppDaemon apps are out of scope.** Integrations and Lovelace
  plugins are covered; the other HACS categories are not.
* **No automatic fixing.** v1 tells you what breaks and when; it does not rewrite code.

</details>

<details>
<summary><strong>Prior art</strong></summary>

[`custom-components/breaking_changes`](https://github.com/custom-components/breaking_changes)
did something adjacent and was archived on 2022-05-28, its own README noting *"At the
time of archiving the integration has not worked in over a year."* It compared installed
components against *published* breaking changes after the fact. Breakage Radar looks at
removals that have **not happened yet**, from a static analysis of the integration's own
source, so there is time to act.

Spook is the tool people most often expect to cover this; it does not, for the reasons
in [How this differs from Spook, and from reading the log](#how-this-differs-from-spook-and-from-reading-the-log).

</details>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg">
  <img alt="" src=".github/assets/divider-light.svg" width="100%">
</picture>

## Are you the author of a flagged integration?

Read **[guides/for-integration-authors.md](guides/for-integration-authors.md)**: what a
listing claims (and what it does not), how to check your own checkout before you
release, how a listing clears itself once you ship a fix, and how to report a finding
you think is wrong.

The self-check runs against any checkout, including forks and private integrations the
daily crawl can never see:

```bash
python tools/check_local.py /path/to/your-integration
```

It exits `0` clean, `1` with findings, `2` if it could not check, so it works as a
release gate in your own CI. A checkout with `custom_components/` is read as an
integration, one without is read as a Lovelace card repository; you do not have to say
which.

### For integration & card maintainers

This repository ships a composite GitHub Action ([`action.yml`](action.yml)) so
maintainers can run Breakage Radar directly against their own custom integration
or Lovelace card repository, including forks and private repos the daily crawl
never sees. Save this as `.github/workflows/breakage-radar.yml`:

```yaml
name: Breakage Radar

on:
  pull_request:
  push:
    branches: [main]
  workflow_dispatch:

permissions:
  contents: read

jobs:
  breakage-radar:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: Booyaka101/hass-breakage-radar@v1.30.1
        with:
          # Default: annotate without failing the job.
          # Use "imminent", "target" (with target-version), or "any" to fail.
          fail-on: never
          # "pinned" uses rules shipped with the tag (no network call).
          # Use "index" to fetch the latest published daily rules instead.
          rules: pinned
```

Pin an exact release tag instead of a floating major so rule changes only enter
your CI when you choose to bump the tag. Full inputs and outputs (`fail-on`,
`window-days`, `target-version`, `require-complete`, `diff-base`, `baseline`,
`sarif-file`, `findings-count`, `blocking-count`, `complete`) are listed in
[`action.yml`](action.yml) and
[the authors' guide](guides/for-integration-authors.md#in-your-ci-as-a-github-action).

Add a workflow status badge to your repository README (replace `OWNER/REPO` with
yours):

```markdown
[![Breakage Radar](https://github.com/OWNER/REPO/actions/workflows/breakage-radar.yml/badge.svg)](https://github.com/OWNER/REPO/actions/workflows/breakage-radar.yml)
```

That badge reflects the workflow's pass/fail result, so it stays green under the
default `fail-on: never` (annotations only) and turns red only when `fail-on`
(`imminent`, `target`, or `any`) or `require-complete: "true"` fails the job.
For repositories in the daily HACS crawl, `docs/badges.json` also records the
latest crawl status as JSON (`schema: 1`, keyed by `owner/repo`).

<details>
<summary><strong>Withdrawing a repository from the crawl</strong></summary>

If you are withdrawing a project from public distribution and want it out of the
catalogue, the published index and every cached copy, open an issue saying so from the
account that owns the repository. It gets recorded in `data/excluded.json` (one entry
carrying the current name, any former names (the crawl's memory holds both), the
integration domain, the reason and a link to the request) and the tools do the rest:

* `tools/catalog.py` drops the entry even while the HACS feed still lists it, which is
  the gap that matters: HACS's own removal can sit in review for days, and the daily
  crawl would otherwise re-queue the repository as never-scanned and put it back on the
  board as unreachable.
* `tools/scan.py` purges its findings and crawl-state records under every name it has
  carried, and deletes its cached tag tarballs from `.cache/tarballs/` on the machine
  it runs on. CI keeps no tarball cache at all (`--no-tarball-cache`), so the copies
  that exist are the ones on a maintainer's machine.
* `tools/build_index.py` refuses to publish a withdrawn repository from a stale
  findings file, belt to that braces.

Two honest limits. Git history still contains the published indexes of the past;
rewriting it would break every clone and fork, so it is not done; the request is
honoured from the day it lands forward. And the Home Assistant integration still
reports a withdrawn integration it finds installed on a user's own box from the local
scan. That verdict is computed on that user's machine from their own copy, which is
exactly the copy they need to remove.

</details>

## Questions, findings and false positives

* **[Discussions](https://github.com/Booyaka101/hass-breakage-radar/discussions)**:
  questions, "is this finding right?", and anything you would rather not file as a bug.
* **[Issues](https://github.com/Booyaka101/hass-breakage-radar/issues)**: false
  positives and false negatives especially. A finding names the exact file and line, so
  a report that quotes them is immediately actionable, and a wrong rule is worth fixing
  fast: it is a tax on every user it fires on.

## Contributing a rule

Add it to `data/manual_rules.json` with a `source` URL that states the removal release,
then run `python tools/blog_rules.py && python tools/scan.py --limit 50 --force` and
check the hit rate in `python tools/build_index.py` output. A rule that fires on a large
fraction of the catalogue is a tax, not a signal. Tighten it or ship it as
`matchable: false`.

## Support

If Breakage Radar caught a breaking change before upgrade day, you can support ongoing rule maintenance and the daily HACS crawl on [GitHub Sponsors](https://github.com/sponsors/Booyaka101).

## Changelog

Every release is documented in [CHANGELOG.md](CHANGELOG.md), including what each fix
actually changed about the verdict you see. Releases are tagged on
[GitHub](https://github.com/Booyaka101/hass-breakage-radar/releases).

## License

MIT. See [LICENSE](LICENSE).
