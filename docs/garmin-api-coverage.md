# Garmin Personal API coverage

Reviewed 2026-12-21 against the [Garmin Personal API Swagger](https://developer.garmin.com/gc-developer-program/personal/swagger-docs/) (OpenAPI info version 1.0.0), the Garmin source and mappers, the SQLite projections, and the MCP serializers. Pacebase calls 11 of 28 documented GET routes. The 17 unused routes include overlapping views. Route counts cannot measure the fraction of all fitness data collected.

## What reaches MCP

See [measurements and usage](../README.md#garmin-measurements) for field groups, units and backfill commands. The 29 extended activity and 69 extended daily fields are available alongside the core records. Each additional detail response is archived with request provenance. MCP reads the selected fields from local SQLite.

| Requested data | What reaches MCP | Limits |
| --- | --- | --- |
| Activity search, detail and running downloads | Activity measurements, Garmin split summaries, running HR and pace samples and selected running dynamics | Raw files, GPS tracks, account identifiers and other FIT records stay private |
| Daily summaries v2 | HR, stress, movement, hydration, calorie, intensity, Body Battery, respiration and SpO₂ summaries | Additional alerts, goals and device metadata are omitted |
| Sleep | Timing, stages, naps, component scores, qualifiers and sleep physiology | Component qualifiers can exist without numeric scores |
| Overnight HRV and chart | Nightly and weekly values, status, feedback, baseline bounds and individual readings when present | A chart can be empty even when an overnight average exists |
| Daily heart rate and Body Battery | Timestamped samples and statistics | Body Battery uses interval extrema |
| Weight range | Latest, min, max, change, count and allowlisted entries with `includeAll=true` | Older archives may contain only the latest measurement |
| Max-met daily | Running VO₂ max, preferring the precise value | Cycling is outside the request scope |

This inventory covers every documented route and examples of field gaps. It does not enumerate every FIT message or optional JSON property.

## HRV comparison

Garmin describes `HrvSummaryDTO.lastNightAvg` as an overnight average. The schema gives no statistical method for this field. `RMSSD_HRV` and `SDRR_HRV` occur in a separate summary-type enumeration. Pacebase uses `garmin_overnight_average` as a series identifier and compares it with earlier values of that series only. A manually configured RMSSD or SDNN reference remains separate. Garmin's weekly average and baseline bounds are distinct from Pacebase's calculated baseline.

## Endpoint inventory

The route list comes from the Swagger document's `paths` object. Authentication is outside this count. Device support, permissions and available history can limit responses.

| GET route | Pacebase request |
| --- | --- |
| `/activity-service/activity/activityTypes/simple` | Unused |
| `/activity-service/activity/{activityId}` | Activity details |
| `/activity-service/activity/{activityId}/workouts` | Unused |
| `/activitylist-service/activities/search/activities` | Activity search |
| `/biometric-service/heartRateZones/v2` | Unused |
| `/download-service/files/activity/{activityId}` | Running only |
| `/fitnessage-service/fitnessage/v2/{calendarDate}` | Unused |
| `/goal-service/goal/user/effective/weightgoal/{startDate}/{endDate}` | Unused |
| `/hrv-service/hrv/{calendarDate}` | HRV chart |
| `/hrv-service/hrv/daily/{fromDate}/{toDate}` | HRV |
| `/metrics-service/metrics/maxmet/daily/{startDate}/{endDate}` | Running only |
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
