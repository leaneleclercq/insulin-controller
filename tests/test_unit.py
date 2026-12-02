"""Tests unitaires de l'Insulin Controller, sans Firestore ni Pub/Sub."""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from iob_tracker import insulin_remaining
from main import GlucoseEvent, InjectionCommand, command_id_for, correction_for, reading_age_minutes


def make_event(**overrides):
    data = {
        "patient_id": "demo-patient",
        "glucose_level": 250.0,
        "sensor_id": "CGM-001",
        "timestamp": "2026-11-27T10:00:00Z",
    }
    data.update(overrides)
    return GlucoseEvent(**data)


class TestGlucoseEvent:
    def test_valid_event(self):
        event = make_event()
        assert event.glucose_level == 250.0
        assert event.timestamp == datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)

    def test_timestamp_required(self):
        with pytest.raises(ValidationError):
            GlucoseEvent(patient_id="demo-patient", glucose_level=250.0)

    def test_glucose_out_of_range(self):
        with pytest.raises(ValidationError):
            make_event(glucose_level=700.0)

    def test_naive_timestamp_read_as_utc(self):
        event = make_event(timestamp="2026-11-27T10:00:00")
        assert event.timestamp.tzinfo == timezone.utc

    def test_invalid_patient_id_rejected(self):
        with pytest.raises(ValidationError):
            make_event(patient_id="demo patient/../x")


class TestCommandId:
    def test_same_reading_same_id(self):
        assert command_id_for(make_event()) == command_id_for(make_event())

    def test_id_from_patient_and_timestamp(self):
        assert command_id_for(make_event()) == "demo-patient-20261127T100000Z"

    def test_other_timestamp_other_id(self):
        later = make_event(timestamp="2026-11-27T10:05:00Z")
        assert command_id_for(later) != command_id_for(make_event())

    def test_same_instant_other_offset_same_id(self):
        paris = make_event(timestamp="2026-11-27T11:00:00+01:00")
        assert command_id_for(paris) == command_id_for(make_event())


class TestReadingAge:
    def test_recent_reading(self):
        now = datetime.now(timezone.utc)
        assert reading_age_minutes(now - timedelta(minutes=2)) == pytest.approx(2.0, abs=0.01)

    def test_old_reading(self):
        now = datetime.now(timezone.utc)
        assert reading_age_minutes(now - timedelta(minutes=30)) > 10

    def test_future_reading_negative_age(self):
        now = datetime.now(timezone.utc)
        assert reading_age_minutes(now + timedelta(minutes=5)) < -1


class TestInsulinRemaining:
    def test_just_injected(self):
        assert insulin_remaining(3.0, 0) == 3.0

    def test_half_way(self):
        assert insulin_remaining(3.0, 90) == pytest.approx(1.5)

    def test_after_duration(self):
        assert insulin_remaining(3.0, 200) == 0.0


class TestCorrectionFor:
    def test_correction_minus_iob(self):
        assert correction_for(250.0, 2.0) == 1.0  # 3 - 2

    def test_iob_covers_correction(self):
        assert correction_for(250.0, 5.0) == 0.0  # 3 - 5, pas de dose négative

    def test_nothing_at_max_iob(self):
        assert correction_for(600.0, 10.0) == 0.0


class TestInjectionCommand:
    def test_dose_above_max_rejected(self):
        with pytest.raises(ValidationError):
            InjectionCommand(
                command_id="c", patient_id="p", dose=15.0,
                reading_timestamp=datetime.now(timezone.utc),
            )

    def test_zero_dose_rejected(self):
        with pytest.raises(ValidationError):
            InjectionCommand(
                command_id="c", patient_id="p", dose=0.0,
                reading_timestamp=datetime.now(timezone.utc),
            )