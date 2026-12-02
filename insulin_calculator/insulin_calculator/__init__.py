"""Calcul de dose d'insuline de l'Insulin Controller.

Fournit les fonctions de calcul de dose utilisées par le contrôleur de correction,
qui tient compte de l'insuline active.
"""

from .calculator import (
    ICR,
    ISF,
    TARGET,
    MAX_DOSE,
    MAX_IOB,
    calculate_meal_bolus,
    calculate_correction,
    calculate_total_dose,
)

__all__ = [
    "ICR",
    "ISF",
    "TARGET",
    "MAX_DOSE",
    "MAX_IOB",
    "calculate_meal_bolus",
    "calculate_correction",
    "calculate_total_dose",
]