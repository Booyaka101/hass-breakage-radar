# Breakage Radar Contribution & Release Policy

## Pre-release branch and Sunday schedule (hard rule)

1. **Always target `prerelease` first**:
   - Every bug fix, rule addition, feature, and test change branches off `origin/prerelease` and merges via pull request into `prerelease`.
   - Never merge feature or bugfix PRs directly into `main`. Only emergency hotfixes or GitHub Actions workflow changes that GitHub requires on the default branch target `main` directly (and must immediately be synced back into `prerelease`).
2. **Pre-release versions**:
   - Releases cut from `prerelease` use PEP 440 pre-release tags matching `manifest.json` and `pyproject.toml` (for example `1.30.0b1`, `1.30.0b2` with GitHub tag `v1.30.0b1` marked `--prerelease`).
   - Do not promote `prerelease` to a stable version on weekdays.
3. **Scheduled Sunday live release**:
   - Every Sunday at `01:00 UTC` (`09:00 UTC+8`), `.github/workflows/sunday-release.yml` merges `origin/prerelease` into `main`, runs `tools/cut_release.py` to promote pre-release versions and consolidate changelog sections into the next stable version (`X.Y.Z`), runs `pytest`, `hassfest`, and index schema checks, pushes `main`, publishes the live GitHub Release, and syncs `prerelease` back with `main`.
4. **Prose and tooling hygiene**:
   - Keep `tools/rules_engine.py` and `custom_components/breakage_radar/rules_engine.py` byte-for-byte identical (`ENGINE_VERSION` bumped on behavioral changes).
   - Keep `custom_components/breakage_radar/manifest.json` and `pyproject.toml` versions identical, and keep `strings.json` identical to `translations/en.json`.
   - Pass GitHub PR, release, and issue bodies via `--body-file` or `--notes-file`, read back the rendered output after posting, verify CI via the GitHub check-runs REST API on the exact commit SHA, and avoid em dashes in outward prose.
