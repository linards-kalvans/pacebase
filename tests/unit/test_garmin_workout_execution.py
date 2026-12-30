from datetime import UTC

import pytest

from pacebase.adapters.garmin.workouts import fetch_workout
from pacebase.analytics.workouts import compare_workout
from pacebase.domain.errors import SourcePayloadError


def workout():
    return {
        "workouts": [
            {
                "steps": [
                    {
                        "stepIndex": 0,
                        "intensity": "WARMUP",
                        "durationType": "TIME",
                        "durationValue": 600,
                    },
                    {
                        "stepIndex": 1,
                        "intensity": "ACTIVE",
                        "durationType": "TIME",
                        "durationValue": 180,
                        "targetType": "SPEED",
                        "targetValue": 0,
                        "targetValueLow": 3,
                        "targetValueHigh": 4,
                    },
                    {
                        "stepIndex": 2,
                        "intensity": "RECOVERY",
                        "durationType": "TIME",
                        "durationValue": 90,
                    },
                    {
                        "stepIndex": 3,
                        "durationType": "REPEAT_UNTIL_STEPS_CMPLT",
                        "durationValue": 1,
                        "targetValue": 6,
                    },
                    {
                        "stepIndex": 4,
                        "intensity": "COOLDOWN",
                        "durationType": "TIME",
                        "durationValue": 600,
                    },
                ]
            }
        ]
    }


def laps():
    ids = [0] + [v for _ in range(6) for v in (1, 2)] + [4]
    return [
        {
            "wkt_step_index": i,
            "message_index": n,
            "total_timer_time": 180,
            "total_elapsed_time": 185,
            "total_distance": 630,
            "avg_speed": 3.5,
            "avg_heart_rate": 155,
        }
        for n, i in enumerate(ids)
    ]


def test_six_efforts_and_recoveries_are_matched_using_identifiers():
    result = compare_workout(workout(), {"laps": laps()})
    assert len(result["steps"]) == 14
    assert all(x["match_method"] == "fit_workout_step_index" for x in result["steps"])
    effort = result["steps"][1]
    assert effort["actual"]["timer_time_s"] == 180
    assert effort["actual"]["pace_s_per_km"] == pytest.approx(1000 / 3.5)
    assert effort["actual"]["average_heart_rate_bpm"] == 155
    assert effort["compliance"] == {"value": True, "method": "lap_average_speed"}
    assert result["steps"][2]["actual"]["average_heart_rate_bpm"] == 155
    assert result["steps"][2]["compliance"]["value"] is None
    assert result["unmatched_laps"] == []


def test_skipped_repeat_and_extra_manual_lap_do_not_shift_matches():
    recorded = laps()
    recorded.pop(5)
    recorded.insert(3, {"message_index": 40, "lap_trigger": "manual"})
    result = compare_workout(workout(), {"laps": recorded})
    assert result["steps"][0]["match_method"] == "fit_workout_step_index"
    assert all(
        step["match_method"] == "ambiguous" for step in result["steps"] if step["step_index"] == 1
    )
    assert result["steps"][-1]["match_method"] == "fit_workout_step_index"
    assert any(lap["message_index"] == 40 for lap in result["unmatched_laps"])
    assert result["ambiguities"]


def test_no_workout_and_unknown_zone_target():
    assert compare_workout({"workouts": []}, {"laps": laps()})["steps"] == []
    value = workout()
    value["workouts"][0]["steps"][1]["targetValue"] = 2
    result = compare_workout(value, {"laps": laps()})
    assert result["steps"][1]["compliance"]["value"] is None


async def test_fetch_retains_raw_and_projects_allowlisted_fields():
    class Client:
        async def get_json(self, path):
            assert path == "/activity-service/activity/1/workouts"
            return [
                {
                    "workoutName": "Intervals",
                    "private": "ignored",
                    "steps": [
                        {
                            "stepIndex": 0,
                            "targetType": "SPEED",
                            "targetValueLow": 3,
                            "private": "ignored",
                        }
                    ],
                }
            ]

    raw, projection = await fetch_workout(Client(), "1")
    assert raw.entity_type == "activity_workout"
    assert raw.fetch_time.tzinfo == UTC
    assert '"private"' in raw.payload_json
    assert projection == {
        "workouts": [
            {
                "workoutName": "Intervals",
                "steps": [{"stepIndex": 0, "targetType": "SPEED", "targetValueLow": 3}],
            }
        ]
    }
    with pytest.raises(SourcePayloadError):
        await fetch_workout(Client(), "../bad")


def test_fallback_requires_workout_lap_trigger_and_duration():
    value = workout()
    recorded = laps()
    for lap in recorded:
        lap.pop("wkt_step_index")
        lap["lap_trigger"] = "time"
    expected = [600] + [v for _ in range(6) for v in (180, 90)] + [600]
    for lap, duration in zip(recorded, expected, strict=True):
        lap["total_timer_time"] = duration
    assert all(
        x["match_method"] == "workout_lap_trigger_and_duration"
        for x in compare_workout(value, {"laps": recorded})["steps"]
    )
    recorded[2]["lap_trigger"] = "distance"
    assert all(
        x["match_method"] == "unmatched"
        for x in compare_workout(value, {"laps": recorded})["steps"]
    )


def test_explicit_repetition_count_mismatch_reports_ambiguity_even_with_later_matches():
    recorded = laps()[1:]
    result = compare_workout(workout(), {"laps": recorded})
    assert result["steps"][0]["match_method"] == "unmatched"
    assert result["steps"][-1]["match_method"] == "fit_workout_step_index"


def test_custom_heart_rate_is_decoded_and_bad_target_is_unknown():
    value = workout()
    active = value["workouts"][0]["steps"][1]
    active.update(targetType="HEART_RATE", targetValueLow=250, targetValueHigh=270)
    step = compare_workout(value, {"laps": laps()})["steps"][1]
    assert step["compliance"] == {"value": True, "method": "lap_average_heart_rate"}
    active["targetValueLow"] = 50
    assert compare_workout(value, {"laps": laps()})["steps"][1]["compliance"]["value"] is None


def test_enhanced_speed_is_used_when_present():
    recorded = laps()
    recorded[1].pop("avg_speed")
    recorded[1]["enhanced_avg_speed"] = 3.25
    step = compare_workout(workout(), {"laps": recorded})["steps"][1]
    assert step["actual"]["pace_s_per_km"] == pytest.approx(1000 / 3.25)
    assert step["compliance"]["value"] is True
