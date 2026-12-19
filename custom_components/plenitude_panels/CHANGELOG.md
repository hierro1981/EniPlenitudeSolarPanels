# Changelog

## 0.12.5

### Fixed

- Allow two scheduled retries after an HTTP 406 on an established entry. A clean cycle resets the count. Require authentication at setup or on the third unresolved refusal. Renew once on explicit expiry and retry a scheduled initialization transport timeout once.
- Keep confirmed live readings during a recoverable historical refusal and defer remaining history until the next hourly check.

## 0.12.4

### Fixed

- Publish live windows and automatic recoveries only after checking storage. Save the last five minutes and any allocation together at local midnight.

## 0.12.3

### Fixed

- Check daily units, readings and local quarter-hour timestamps before accepting session updates. Keep incomplete days pending and retain negative sample counts for manual analysis.

## 0.12.2

### Fixed

- Match numeric and textual panel IDs consistently across live readings, restored limits, recovery, repair and undo. Reject duplicate IDs and conflicting recovery evidence before applying changes.

## 0.12.1

### Fixed

- Validate HTTP status and response data before accepting browser cookie changes. Preserve earlier valid updates across failures and omit cookie names from diagnostics.

## 0.12.0

### Changed

- Recover production through Home Assistant's public hourly statistics import API, keeping the existing Total Production IDs and live five-minute sampling. A proven counted recovery is redistributed only before its spike hour, preserving the final sum; ambiguous initial baselines and unavailable history remain pending.
- Repair selected daily hourly curves only after an explicit preview and confirmation. Public sum adjustments preserve future increments and subsequent five-minute/hourly compilation without rewriting sensor states or synthesizing historical short-term buckets.
- Replace custom Recorder tasks, private-schema access and database audit writes with public history/statistics reads and a durable integration Store journal. Persisted witnesses verify each delta and hourly import after timeout/restart; conflicting, purged or ambiguous evidence blocks replay rather than applying a delta twice. Operations are separate public commits, not one atomic transaction.
- Preserve legacy recovery ledgers and read legacy audits without modifying them. Legacy repair backups remain stored but cannot use the removed private-schema undo path.
- Undo restores existing hourly buckets and reverses verified offsets only when possible through public APIs. Repairs that inserted missing hourly buckets cannot be undone because no public API deletes individual buckets. Legacy raw-state fallback searches the latest 1000 recorded states and otherwise defers safely.

## 0.11.6

### Fixed

- Avoid reading frontend user storage when formatting recovery summaries. Numbers now follow the browser's requested language, falling back to the Home Assistant language, rather than the user's explicit number-format preference.

## 0.11.5

### Fixed

- Move the icon documentation outside the integration's brand image directory to avoid a Hassfest warning.

## 0.11.4

### Fixed

- Repair existing short-term statistics even when they are older than the configured retention period, without recreating already-purged old buckets. This handles delayed Recorder cleanup without rejecting an otherwise valid repair.
- Include the Recorder timeout and reconciliation fixes from the unpublished 0.11.3 entry below.

## 0.11.3

### Fixed

- Defer statistics repair reconciliation cleanly when Recorder is busy, such as during a backup. Reuse an outstanding status read instead of adding duplicate reads, retain pending corrections, and report whether the timed-out job was queued or running without repeated tracebacks. Debug logs include queue and execution durations.

## 0.11.2

### Fixed

- Preserve live cumulative energy, its recovery reference and the last counted sample in a native Home Assistant restore checkpoint, including when the published sensor state is unavailable. Restarting after an unavailable state no longer silently loses live energy and creates a new Energy Dashboard spike or negative production.
- Migrate valid legacy states with Wh/kWh/MWh conversion. If no usable checkpoint/state exists, recover the latest valid raw state from Recorder, never a repaired statistical sum. Existing counters with missing/inconsistent restore data or a lower recovery ledger remain unavailable and log the issue instead of publishing a reset; restore the saved data and reload to resume them.
- Expose `live_energy_wh` on Total Production for diagnostics. Restored sampling IDs prevent counting the same positive five-minute reading again; repairs and undo continue to leave live/recovered counters untouched.
- Suggest repairing panels whose positive daily energy exceeds the entire API aggregate, in addition to negative/missing production. This includes both positive-reset spikes and negative totals in the repair selection.

## 0.11.1

### Fixed

- Isolate Plenitude HTTP sessions from Home Assistant's shared cookie jar and disable automatic cookie handling during setup, polling and configuration validation. Stale cookies can no longer override the configured browser Cookie header, and cookies from rejected responses cannot be reused automatically. Successful cookie updates remain managed and persisted by the integration.
- Release temporary configuration-validation sessions after success or failure without closing Home Assistant's shared connector.

## 0.11.0

### Added

- Add a configuration switch and maximum-power number entity for each panel, with durable settings loaded before the first poll. The initial threshold is twice the API nominal power (kW converted to W); missing nominal power leaves the threshold unset until entered manually, exposed by `threshold_required` on the switch.
- Cap excessive live readings before average power, five-minute energy, cumulative production and recovery sample storage consume them. Log capped readings; changes to controls apply to future samples and do not rewrite existing history or recovered allocations.
- Add the enabled-by-default “Enable limit for new panels” setting. It initializes newly discovered panels (including existing panels on first upgrade) without overwriting individual settings on later changes or restarts.

## 0.10.3

### Fixed

- Declare Babel as a minimum requirement (`babel>=2.18.0`) instead of pinning an exact version, satisfying Hassfest and allowing newer versions selected by Home Assistant.

## 0.10.2

### Fixed

- Declare the HTTP dependency and load after Recorder when available, preserving operation without Recorder while fixing Home Assistant validation and startup ordering.
- Align the Babel requirement with current Home Assistant integrations to avoid package conflicts; older Home Assistant installations using a different pinned Babel version may require an update.
- Add the solar energy category for Home Assistant's integration catalog.

## 0.10.1

### Fixed

- Move the integration to the repository-root `custom_components/plenitude_panels/` directory for HACS installation; the installed domain and existing configuration remain unchanged.
- Complete documentation, issue tracker and codeowner metadata; declare the integration as a cloud-polling hub.
- Add HACS metadata for Italy, bundled brand assets and HACS/Hassfest validation workflows. Default-catalog inclusion still requires successful validation, a GitHub release and acceptance by HACS.
- Replace the repository README with Italian installation, browser-session configuration and Energy Dashboard guidance; preserve detailed technical documentation and isolate optional Node.js tools for manual removal.

## 0.10.0

### Added

- Configure the browser User-Agent during setup, Settings and reauthentication. Existing entries default to Chrome 156 on Windows without requiring recreation. Copy Cookie and User-Agent from the same successful browser request.

### Fixed

- Replace hardcoded Chrome 155 client hints with version, platform and mobile hints derived from the configured Chromium User-Agent; omit Chromium hints for other browsers.
- Report HTTP 406 as a rejected request rather than confirmed cookie expiry, with actionable configuration errors and safe endpoint/status/content-type/cookie-name logging. The server may still reject a client for other session or protection checks.
- Retain submitted connection fields after validation errors and handle request/validation timeouts as connection failures instead of unhandled exceptions.

## 0.9.0

### Added

- Add Configure > Repair statistics: analyze a completed day against the aggregate API, select affected panels, review signed daily totals and falling cumulative sums, and explicitly confirm replacement of normalized hourly/five-minute sums. Existing valid nonselected panels are preserved; selected panels share the aggregate remainder by nominal power (equal shares as fallback), retaining previously recovered energy as a minimum.
- Save the latest repair's previous values and transactional audit state before writing. Configure > Undo last statistics repair restores them, including later appended statistical offsets; concurrent changes to saved rows prevent overwriting them. A durable journal reconciles interrupted commits across restarts.
- Coordinate repairs with recorded, compiled pending recoveries for that date, removing their later artificial increases and acknowledging their audits without increasing live totals. Requests that are not yet compiled, or belong to other pending dates, must be resolved first. No raw sensor history is rewritten.

### Fixed

- Clamp finite negative API production/power samples to zero while retaining missing/nonfinite values as unavailable; expose negative aggregate sample counts in the repair analysis.
- Restore cumulative sensors in Wh when Home Assistant previously stored their displayed state in kWh or MWh, before subtracting recovered Wh.
- Fill historical gaps from the nearest available following reference instead of a distant current fallback when no earlier baseline exists. Validate monotonic normalized sums before and after automatic correction, rolling back falling sequences and directing users to the repair tool.
- Repair daily curves and their joins while preserving later production increments. Align short-term cumulative coordinates with hourly sums; recreate missing short-term buckets only within Recorder retention. Whole-hour-offset timezones, including 23/25-hour DST days, are supported; ambiguous API timestamps remain deferred.

## 0.8.4

### Fixed

- Preselect every panel without available production data, as well as panels with a recorded zero, in the manual recovery recipient form. Panels with positive totals or partial positive readings are not suggested.
- Suggest an editable original-production value of 0 Wh when all panels have no data, without changing the unavailable markers or treating the suggestion as a measured total. Partial or uncertain data does not trigger the zero suggestion.
- Preserve recipient selections and energy values entered by the user when editing the preview or correcting validation errors. Update English and Italian guidance to explain these defaults.

## 0.8.3

### Added

- After manual recovery, keep the completion screen open with dated Previous day and Next day shortcuts and a Close action. Each shortcut starts a fresh analysis and confirmation, without reusing the completed recovery's recipients or amounts.
- Hide Next day when it would select today, and reject today/future dates before fetching data. Keep a failed requested date selected for retry. Clearing the completed preview prevents it from being applied again while navigating.

## 0.8.2

### Fixed

- Display the recovery legend as a bulleted list, with separate lines for unavailable data (—), observed lower bounds (≥) and estimated allocations (≈), in both analysis and confirmation screens and in English and Italian.

## 0.8.1

### Fixed

- Read daily recorded energy with Home Assistant's Energy Dashboard statistics/change API, in Wh, rather than requiring every hourly point and an exact midnight baseline. Preserve each panel's available data independently, including when another panel has no history.
- Distinguish verified recorded totals, partial observed lower bounds and unavailable values. Leave an unknown manual total explicitly blank instead of suggesting zero, and suggest recipients with a verified zero recorded total.
- Subtract only recoveries already included in the requested day's statistics. Pending corrections no longer suppress valid totals from every panel; a possible still-unmoved recovery spike affects only the panel concerned.
- Present recovery summaries one item per line and show a per-panel table with original detected production, previous recovery and the calculated new allocation. Retain entered totals and selected recipients when editing a preview, and clear outdated previews after a new analysis or invalid input.
- Format summary numbers using the requesting user's Home Assistant number-format preference, falling back to the user's language, browser request language and configured language. Support decimal/comma, comma/decimal, space/comma, Swiss grouping and no-grouping modes; browser-system mode uses request language preferences. Add the Babel locale-data dependency, installed automatically by Home Assistant. Formatting affects labels only, not calculation precision or native numeric inputs.

## 0.8.0

### Added

- The Configure button now opens a menu with Settings and Recover production, with a guided date analysis, optional manual recipient/energy input, and explicit confirmation preview. Manual recovery works independently of the automatic recovery switch and can request older dates available from the aggregate API.
- Supplement local sampling history with original Recorder cumulative-state deltas, using recorded sampling IDs without filling gaps. Suggest original daily energy from complete hourly statistics when available and no statistical corrections are pending.
- When history is insufficient, request recipient panels and the original energy already counted across all panels (excluding previous recoveries). Split only the remaining deficit by nominal power, using equal shares as fallback and labeling its aggregate-derived temporal profile as an estimate.
- Persist a per-day allocation ledger; repeated requests apply only additional energy. Reject stale previews and serialize manual operations with polling. Existing recoveries are retained rather than reduced or reassigned.
- Reconstruct missing historical statistical buckets and baseline sums for the requested day, retaining short-term buckets only within Recorder's retention period. Handle increases already present in Recorder's initial baseline without creating a negative recovery-day spike.
- Migrate pending 0.7 recoveries and reconstruct completed per-day amounts from Recorder audit markers when available; defer manual recovery when a legacy amount cannot be attributed safely.

### Fixed

- Finish pending statistical corrections on the five-minute session heartbeat even when live panel polling is configured less frequently. Statistical audit markers now support multiple incremental recoveries for the same panel and date.
- Restore in-memory recovery state if saving an allocation fails, so uncommitted energy is not published.

## 0.7.0

### Added

- Optional POD configuration and a missing-production recovery switch, enabled by default. Recovery waits for a configured POD; disabling it preserves live monitoring and previously recovered energy.
- Persist seven days of panel samples and reconcile completed days hourly against the aggregate quarter-hour production API, retrying delayed or incomplete data.
- Allocate positive residual energy only to panels without positive daily readings, proportionally to nominal power (equal shares if any required power is unavailable), supporting any number of panels.
- Restore recovered energy across restarts and correct recorded Energy Dashboard sums in the original intervals, with transactional audit markers preventing duplicate historical corrections. Already allocated corrections finish even when new recovery is disabled.
- Expose recovered Wh, last recovered day and recovery status on cumulative production sensors. Missing live coverage, changed panel inventories and ambiguous daylight-saving timestamps defer recovery rather than guessing.
- Assign live readings to the preceding five-minute interval for reconciliation, including the previous day at midnight. Isolate recovery storage by account/supply, and restart sample history when a previously configured POD changes.

### Fixed

- Reject negative and nonfinite live energy values and accept Italian decimal formatting before accumulating energy.

## 0.6.2

### Changed

- Update the User-Agent and browser client hints to Chrome 155 on Windows, matching the latest browser capture.

## 0.6.1

### Changed

- Identify portal API requests as Google Chrome on Windows, including browser client hints and fetch metadata headers.

## 0.6.0

### Added

- A 5-to-60 minute slider, with the selected minute value shown, for configuring the panel data refresh interval.

## 0.5.2

### Fixed

- Renew the browser session proactively every five minutes, retaining this maintenance cadence when panel data is configured to refresh less often.
- Parse Plenitude's nonstandard `Set-Cookie` expiry syntax and persist successful cookie rotations even when a later panel request fails.
- Add debug logging for successful API responses that reports cookie update metadata without exposing cookie values.

### Changed

- Send the portal home-page `Referer` with panel API requests, matching the browser flow.

## 0.5.1

### Fixed

- Persist all cookie updates returned by successful Plenitude API responses, including `GYSESSION` rotations and cookie removals, rather than handling only `GAESA` from `c360/init`.

## 0.5.0

### Changed

- Replaced the periodic Gigya token refresh with `c360/init` GAESA rotation.
- Removed Gigya credentials from the integration configuration.

### Fixed

- Preserved configuration edits while a previous coordinator is finishing a session update.

## 0.4.0

### Added

- `Average Power (5 min)` sensor in watts, using the API's unconverted five-minute average.

## 0.3.0

### Added

- A Configure screen for replacing browser credentials and changing integration settings.

### Fixed

- Converted the API's hourly-equivalent production value to energy for its five-minute window before reporting or accumulating it.

## 0.2.0

### Added

- Cumulative `Total Production` energy sensor for every panel.
- Home Assistant state restoration for cumulative production after restart.
- Five-minute sample de-duplication to prevent repeated refreshes from being counted twice.
- Energy Dashboard setup instructions.

### Changed

- `Production (5 min)` remains an interval display sensor and no longer declares a measurement state class.

## 0.1.0

### Added

- Initial Home Assistant integration for Plenitude photovoltaic panels.
- A device for every panel returned by the Plenitude API.
- Production sensor reporting energy produced during the previous five minutes.
- Irradiance sensor when the API provides the value.
- Panel metadata from the `details` endpoint as entity attributes.
- Automatic Gigya session renewal with persisted `GYSESSION` and `GAESA` cookies.
- Reauthentication flow for expired browser credentials.
