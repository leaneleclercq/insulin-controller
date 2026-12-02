"""Tests unitaires pour insulin_calculator."""

import pytest
from insulin_calculator import (
    calculate_meal_bolus,
    calculate_correction,
    calculate_total_dose,
    MAX_DOSE,
)


class TestMealBolus:
    def test_standard_meal(self):
        assert calculate_meal_bolus(60) == 6.0  # 60 g / 10 = 6 unités

    def test_zero_carbs(self):
        assert calculate_meal_bolus(0) == 0.0

    def test_negative_carbs_raises(self):
        with pytest.raises(ValueError):
            calculate_meal_bolus(-10)

    def test_custom_icr(self):
        assert calculate_meal_bolus(60, icr=12.0) == 5.0  # 60 g / 12 = 5 unités

    def test_invalid_icr_raises(self):
        with pytest.raises(ValueError):
            calculate_meal_bolus(60, icr=0)


class TestCorrection:
    def test_no_iob(self):
        assert calculate_correction(250, iob=0) == 3.0  # (250-100)/50

    def test_with_iob(self):
        assert calculate_correction(250, iob=2.0) == 1.0  # 3 - 2

    def test_iob_covers_all(self):
        assert calculate_correction(250, iob=5.0) == 0.0  # 3 - 5 = -2 -> 0

    def test_below_target(self):
        assert calculate_correction(80, iob=0) == 0.0

    def test_custom_isf(self):
        assert calculate_correction(250, iob=0, isf=40.0) == 3.75  # (250-100)/40

    def test_custom_target(self):
        assert calculate_correction(150, iob=0, target=120.0) == 0.6  # (150-120)/50

    def test_custom_max_dose(self):
        assert calculate_correction(400, iob=0, max_dose=5.0) == 5.0  # Plafonné à 5

    def test_invalid_parameters_raise(self):
        with pytest.raises(ValueError):
            calculate_correction(250, iob=0, isf=0)
        with pytest.raises(ValueError):
            calculate_correction(250, iob=0, target=0)


class TestTotalDose:
    def test_meal_and_correction(self):
        result = calculate_total_dose(carbs=60, glucose=180, iob=0)
        assert result["meal_dose"] == 6.0
        assert result["correction_dose"] == 1.6  # (180-100)/50
        assert result["total_dose"] == 7.6
        assert result["capped"] is False

    def test_capped_at_max(self):
        result = calculate_total_dose(carbs=100, glucose=300, iob=0)
        assert result["capped"] is True
        assert result["total_dose"] == MAX_DOSE

    def test_custom_parameters(self):
        result = calculate_total_dose(
            carbs=60, glucose=200, iob=0,
            icr=12.0, target=110.0, isf=40.0, max_dose=8.0
        )
        assert result["meal_dose"] == 5.0  # 60 / 12
        assert result["correction_dose"] == 2.25  # (200-110)/40
        assert result["total_dose"] == 7.25