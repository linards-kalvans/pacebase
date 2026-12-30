# Garmin Personal API coverage

Reviewed 2026-12-30 against the [Garmin Personal API Swagger](https://developer.garmin.com/gc-developer-program/personal/swagger-docs/) (OpenAPI info version 1.0.0), the Garmin source and mappers, the SQLite projections, and the MCP serializers. Pacebase calls 14 of 28 documented GET routes. The 14 unused routes include overlapping views. Route counts cannot measure the fraction of all fitness data collected.

## What reaches MCP

See [measurements and usage](../README.md#garmin-measurements) for field groups, units and backfill commands. The 29 extended activity and 69 extended daily fields are available alongside the core records. Each additional detail response is archived with request provenance. MCP reads the selected fields from local SQLite.

| Requested data | What reaches MCP | Limits |
| --- | --- | --- |
| Activity search, detail and sport downloads | Activity measurements, Garmin split summaries, running HR and pace samples and selected running dynamics | Raw files, GPS tracks, account identifiers and unselected FIT records stay private |
| Daily summaries v2 | HR, stress, movement, hydration, calorie, intensity, Body Battery, respiration and SpO₂ summaries | Additional alerts, goals and device metadata are omitted |
| Sleep | Timing, stages, naps, component scores, qualifiers and sleep physiology | Component qualifiers can exist without numeric scores |
| Overnight HRV and chart | Nightly and weekly values, status, feedback, baseline bounds and individual readings when present | A chart can be empty even when an overnight average exists |
| Daily heart rate and Body Battery | Timestamped samples and statistics | Body Battery uses interval extrema |
| Weight range | Latest, min, max, change, count and allowlisted entries with `includeAll=true` | Older archives may contain only the latest measurement |
| Max-met daily | Running, cycling and rowing VO₂ max, preferring the precise value | Missing sports stay absent |

This inventory covers every documented route and examples of field gaps. It does not enumerate every FIT message or optional JSON property.

## HRV comparison

Garmin describes `HrvSummaryDTO.lastNightAvg` as an overnight average. The schema gives no statistical method for this field. `RMSSD_HRV` and `SDRR_HRV` occur in a separate summary-type enumeration. Pacebase uses `garmin_overnight_average` as a series identifier and compares it with earlier values of that series only. A manually configured RMSSD or SDNN reference remains separate. Garmin's weekly average and baseline bounds are distinct from Pacebase's calculated baseline.

## Endpoint inventory

The route list comes from the Swagger document's `paths` object. Authentication is outside this count. Device support, permissions and available history can limit responses.

| GET route | Pacebase request |
| --- | --- |
| `/activity-service/activity/activityTypes/simple` | Cached sport hierarchy |
| `/activity-service/activity/{activityId}` | Activity details |
| `/activity-service/activity/{activityId}/workouts` | Attached running workouts |
| `/activitylist-service/activities/search/activities` | Activity search |
| `/biometric-service/heartRateZones/v2` | Dated sport configurations |
| `/download-service/files/activity/{activityId}` | Runs, rides, hikes, strength and multisport |
| `/fitnessage-service/fitnessage/v2/{calendarDate}` | Unused |
| `/goal-service/goal/user/effective/weightgoal/{startDate}/{endDate}` | Unused |
| `/hrv-service/hrv/{calendarDate}` | HRV chart |
| `/hrv-service/hrv/daily/{fromDate}/{toDate}` | HRV |
| `/metrics-service/metrics/maxmet/daily/{startDate}/{endDate}` | Running, cycling and rowing |
| `/nutrition-service/food/logs/{date}` | Unused |
| `/periodichealth-service/menstrualcycle/summary/{calendarDate}` | Unused |
| `/periodichealth-service/menstrualcycle/dayview/{calendarDate}` | Unused |
| `/sleep-service/sleep/dailySleep` | Unused |
| `/sleep-service/sleep/dailySleepSummariesByDate` | Sleep |
| `/userprofile-service/userprofile/settings` | Unused |
| `/usersummary-service/stats/hydration/daily/{startDate}/{endDate}` | Unused |
| `/usersummary-service/stats/steps/daily/{startDate}/{endDate}` | Unused |
| `/usersummary-service/stats/stress/daily/{startDate}/{endDate}` | Unused |
| `/usersummary-service/usersummary/daily` | Unused |
| `/usersummary-service/v2/dailysummaries` | Daily summary |
| `/weight-service/weight/all/{startDate}/{endDate}` | Unused |
| `/weight-service/weight/range/{startDate}/{endDate}` | Weight |
| `/wellness-service/wellness/bodyBattery/reports/daily` | Body Battery chart |
| `/wellness-service/wellness/daily/spo2acclimation/{calendarDate}` | Unused |
| `/wellness-service/wellness/dailyHeartRate` | Daily heart rate |
| `/wellnessactivity-service/activity/summary/range/{fromDate}/{untilDate}` | Unused |

## Run execution and rollout

The [machine-readable inventory](garmin-api-coverage.json) lists all 28 GET routes, representative measurements, fixtures, replay paths and exclusions. GET routes are checked against the pinned table above in offline tests. The remaining 14 routes, additional sports and unofficial access await a separate coverage decision.

Schema 17 adds original sport keys, parent links, a view for totals, indexed raw lookups, dated Garmin zone snapshots, per-request repair state and FIT records and diagnostics. Range reads omit a multisport parent once children exist. Direct lookup keeps every identity available. Reclassification updates rows in place. The archive retains all original provider keys.

### MCP contract review

Only Garmin runtimes register `get_run_execution(activity_id, offset=0, limit=200)`. Existing tools and schema version 3.0 stay unchanged. Use the internal activity ID. Reads require a run, a nonnegative sample offset and a page size of 1–1,000. Follow `fit.next_offset` until null. Each page repeats up to 1,000 laps, sessions and timer events per kind. Check `fit.truncated` before using them. No GPS coordinates, workout notes, credentials or raw files are returned.

FIT preserves original sample times. There is no gap filling. Speed zero has no pace. Run cadence in steps/min is twice the sum of whole and fractional FIT cadence in rpm. Temperature is a device reading. Timer stops followed by starts define pauses. A terminal stop alone does not establish a pause.

The `zones` section compares the latest manually effective heart rate set and Garmin sport configurations observed by the instant the run began. Manual settings take precedence. No observation means no inferred Garmin zones. Activity threshold readings are labelled separately and never update the profile.

The `execution` section expands fixed repeat counts. It reports unmatched laps, possible skips and ambiguous associations. Distance auto-laps do not count as intervals. An explicit step index and consistent occurrence count provide the strongest evidence. A full timed sequence may also match when the triggers and timer durations agree. Custom speed and absolute HR targets use the lap average, with unknown compliance for missing readings or unsupported targets. Local plan links remain separate. A missing workout response is distinguished from a fetched free run by `workout_fetched`.

### Migration and rollback

Stop scheduled writers and close other clients. Make a private SQLite online backup of the selected Garmin database including committed WAL data. Verify the backup with `PRAGMA integrity_check` and trial the upgrade on a copy. Budget space for the backup, projection growth and WAL. Startup migrates all selected databases transactionally. Run the offline replay before requesting historical gaps. Each run commits separately and replay may be repeated after interruption. Check the report for unknown sports, missing originals and failed decodes. A failed newest file leaves previous projections intact.

To roll back, stop clients, retain the upgraded database and sidecars together, restore the verified pre-upgrade backup to a clean path and use the matching previous release. Never lower the schema version in place. Writes since the backup need separate reconciliation. Keep backups private because archived originals may contain GPS.

Before replay, pre-upgrade files show `fit.status=archived`. Their presence prevents duplicate downloads and does not establish that they decode. Bounded repair schedules these as `local_replay` without a network request. Replay validates them, retains good projections after a failed revision and tries earlier originals when no projection exists. A failed archive with no usable revision becomes eligible for repair. The file status distinguishes unrequested, archived, decoded, failed, retained and recovered projections. A newly downloaded unsupported file requires explicit refresh. Replay counts failed decode attempts even if a previous revision is recovered.

## Multisport rollout and contract review

Schema 18 adds `sport_records`, `sport_vo2max` and `sport_vo2_snapshots`. The running-only rule continues to apply to `activity_streams` and the run execution tool. Cycling cadence never populates running cadence. The normal bounded repair queue downloads separate sport originals. An activity with child activities is excluded from range totals, while its identity and child links remain available. Standalone multisport files expose session boundaries and unambiguous samples without creating extra activities.

Garmin runtimes expose two additive MCP reads at schema 3.0.

- `get_sport_detail(activity_id, offset=0, limit=200)` uses the internal ID. Follow `next_offset` through pages of 1–1,000 records. Cycling samples report watts and rpm, hiking reports metres and strength reports active sets and rest intervals with duration in seconds, available exercise categories, repetitions and kilograms. Samples without either cycling sensor are omitted. Missing set measurements remain null. File status describes the latest attempt. A valid empty file clears previous records. An unsupported file leaves the last valid records available. Raw files and coordinates stay private.
- `get_sport_vo2max(start, end)` accepts up to 366 inclusive calendar dates. Values are in mL/kg/min. A day can contain independent running, cycling and rowing values. The newest full response replaces all three series for each requested day, including missing values. The existing wellness field continues to use only Garmin's generic running series.

Use the same backup and rollback procedure as schema 17. To roll back, restore the verified schema 17 backup with its matching code. For historical expansion, preview the selected interval with `garmin-details --sports-only --start YYYY-MM-DD --end YYYY-MM-DD --dry-run`. Omit `--dry-run` to fetch missing originals and daily sport VO₂ max in batches of up to 30 days. `garmin-replay --sports-only` reprojects archived sport data offline. A repeated replay does not add raw rows or change running totals.
