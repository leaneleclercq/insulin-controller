"""Fonctions de calcul d'insuline.

Les constantes médicales sont lues depuis default.toml (rangé dans le paquet).
Elles peuvent être surchargées par variables d'environnement préfixées INSULIN_CALC_.
Les fonctions acceptent aussi ces constantes en paramètres optionnels.
"""

from importlib import resources

from dynaconf import Dynaconf

# ============================================================================
# CONFIGURATION (Dynaconf avec default.toml du paquet)
# ============================================================================

# Localiser default.toml dans le paquet, à côté de ce module
# importlib.resources le trouve en local comme dans la fonction déployée
with resources.as_file(resources.files("insulin_calculator").joinpath("default.toml")) as default_path:
    _default_toml_path = str(default_path)

settings = Dynaconf(
    settings_files=[_default_toml_path],  # Charge default.toml depuis le package
    envvar_prefix="INSULIN_CALC",  # Variables d'env: INSULIN_CALC_ICR, INSULIN_CALC_ISF, etc.
)

# Constantes médicales (lues depuis Dynaconf)
ICR = settings.ICR            # Insulin to Carb Ratio : 1 unité pour 10 g
ISF = settings.ISF            # Insulin Sensitivity Factor : 1 unité -> -50 mg/dL
TARGET = settings.TARGET      # Glycémie cible (mg/dL)
MAX_DOSE = settings.MAX_DOSE  # Dose maximale par injection (unités)
MAX_IOB = settings.MAX_IOB    # Insuline active maximale (unités)


def calculate_meal_bolus(carbs: float, icr: float = ICR) -> float:
    """Calcule le bolus repas à partir des glucides.

    Formule : dose = carbs / icr

    Examples:
        >>> calculate_meal_bolus(60)  # 60 g de glucides, ICR par défaut
        6.0
        >>> calculate_meal_bolus(60, icr=12.0)  # ICR personnalisé
        5.0
    """
    if carbs < 0:
        raise ValueError("Les glucides ne peuvent pas être négatifs")
    if icr <= 0:
        raise ValueError("L'ICR doit être strictement positif")
    return carbs / icr


def calculate_correction(
    glucose: float,
    iob: float = 0.0,
    target: float = TARGET,
    isf: float = ISF,
    max_dose: float = MAX_DOSE,
) -> float:
    """Calcule la dose de correction en tenant compte de l'insuline active (IOB).

    Formule : dose = max(0, (glucose - target) / isf - iob), plafonnée à max_dose

    Examples:
        >>> calculate_correction(250, iob=0)  # (250-100)/50
        3.0
        >>> calculate_correction(250, iob=2.0)  # 3 - 2
        1.0
    """
    if glucose < 0:
        raise ValueError("La glycémie ne peut pas être négative")
    if iob < 0:
        raise ValueError("L'IOB ne peut pas être négatif")
    if target <= 0:
        raise ValueError("La glycémie cible doit être strictement positive")
    if isf <= 0:
        raise ValueError("L'ISF doit être strictement positif")
    if max_dose <= 0:
        raise ValueError("La dose maximale doit être strictement positive")

    # Pas de correction si glycémie <= cible
    if glucose <= target:
        return 0.0

    # Correction brute
    raw_correction = (glucose - target) / isf

    # L'insuline active couvre déjà une partie de la correction
    adjusted = max(0.0, raw_correction - iob)

    # Plafonner à max_dose
    return min(adjusted, max_dose)


def calculate_total_dose(
    carbs: float,
    glucose: float,
    iob: float = 0.0,
    icr: float = ICR,
    target: float = TARGET,
    isf: float = ISF,
    max_dose: float = MAX_DOSE,
) -> dict:
    """Calcule la dose totale (repas + correction) en tenant compte de l'IOB.

    Returns:
        Dictionnaire avec meal_dose, correction_dose, total_dose (plafonné à max_dose),
        iob_before, capped (True si le total a été plafonné) et iob_after.
    """
    # 1. Dose repas
    meal = calculate_meal_bolus(carbs, icr=icr)

    # 2. Correction (avec IOB)
    correction = calculate_correction(glucose, iob, target=target, isf=isf, max_dose=max_dose)

    # 3. Total avec plafond
    raw_total = meal + correction
    total = min(raw_total, max_dose)

    # 4. IOB après injection
    iob_after = iob + total

    return {
        "meal_dose": round(meal, 2),
        "correction_dose": round(correction, 2),
        "total_dose": round(total, 2),
        "iob_before": round(iob, 2),
        "capped": raw_total > max_dose,
        "iob_after": round(iob_after, 2),
    }
