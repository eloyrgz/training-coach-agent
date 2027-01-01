from coaching_metrics import DERIVED_METRIC_VERSION, extract_coaching_metrics


def test_activity_summary_metrics_normalize_supported_units_and_keep_zone_context():
    result = extract_coaching_metrics({
        "id": "42",
        "type": "Run",
        "icu_average_watts": 180,
        "icu_weighted_avg_watts": 205,
        "average_cadence": 84,
        "average_stride": 1.2,
        "lthr": 170,
        "source": "GARMIN_CONNECT",
        "power_meter": "Example meter",
        "has_heartrate": True,
        "device_watts": True,
        "icu_intensity": 0.83,
        "trimp": 95,
        "icu_hrr": {"hrr": 24},
        "icu_hr_zones": [120, 140],
        "icu_hr_zone_times": [600, 300],
        "pace_zones": [0.3, 0.5],
        "pace_zone_times": [500, 400],
    })

    assert result["average_power_watts"] == 180
    assert result["weighted_average_power_watts"] == 205
    assert result["average_cadence"] == 168
    assert result["cadence_unit"] == "steps_per_minute"
    assert result["average_stride_meters"] == 1.2
    assert result["lthr_bpm"] == 170
    assert result["activity_source"] == "GARMIN_CONNECT"
    assert result["power_meter_name"] == "Example meter"
    assert result["hr_recovery_60s_bpm"] == 24
    assert result["zone_context"]["heart_rate"] == [
        {"zone": "Z1", "seconds": 600, "upper_boundary": 120},
        {"zone": "Z2", "seconds": 300, "upper_boundary": 140},
    ]
    assert result["zone_context"]["pace"][0]["upper_boundary"] == 0.3
    assert result["derived_metric_version"] == DERIVED_METRIC_VERSION
    assert result["quality_flags"]["heart_rate_source"] == "unknown"
    assert result["quality_flags"]["heart_rate_available"] is True
    assert result["quality_flags"]["power_reported_by_device"] is True


def test_sport_specific_fields_and_unavailable_data_remain_explicit():
    result = extract_coaching_metrics({
        "id": "43",
        "type": "Ride",
        "average_cadence": 88,
        "pace_zones": [3],
        "pace_zone_times": [10],
        "icu_power_zones": [180, 220],
        "icu_hrr": None,
    })

    assert result["average_cadence"] == 88
    assert result["cadence_unit"] == "revolutions_per_minute"
    assert result["average_stride_meters"] is None
    assert result["hr_recovery_60s_bpm"] is None
    assert result["zone_context"]["pace"] is None
    assert result["zone_context"]["power"] == [
        {"zone": "Z1", "seconds": None, "upper_boundary": 180},
        {"zone": "Z2", "seconds": None, "upper_boundary": 220},
    ]
    assert result["quality_flags"]["heart_rate_zones_available"] is False
    assert result["quality_flags"]["heart_rate_sensor_reliability"] == "unknown"
    assert result["quality_flags"]["power_zone_times_available"] is None


def test_invalid_numeric_values_do_not_become_metrics():
    result = extract_coaching_metrics({
        "id": "44",
        "type": "Run",
        "average_cadence": float("nan"),
        "trimp": "not-a-number",
        "icu_hrr": {"hrr": float("inf")},
    })

    assert result["average_cadence"] is None
    assert result["trimp"] is None
    assert result["hr_recovery_60s_bpm"] is None


def test_interval_only_power_aliases_are_not_misread_as_activity_summaries():
    result = extract_coaching_metrics({
        "id": "45",
        "type": "Ride",
        "average_watts": 200,
        "weighted_average_watts": 230,
    })

    assert result["average_power_watts"] is None
    assert result["weighted_average_power_watts"] is None
    assert "average_watts" not in result["provenance"]["source_fields"]
