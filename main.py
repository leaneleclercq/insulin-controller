"""Insulin Controller - Contrôleur de correction de la boucle fermée.

Cette fonction reçoit chaque mesure publiée sur glucose-readings et publie,
si la glycémie est trop haute, une commande d'injection sur injection-commands.

Responsabilités :
1. Recevoir glucose-readings depuis Pub/Sub
2. Refuser une mesure trop ancienne, ou datée dans le futur
3. Dans une transaction Firestore, écarter une mesure plus ancienne que la dernière
   décidée, lire l'insuline active (IOB), calculer la dose de correction et enregistrer
   la commande, pour éviter l'empilement des doses
4. Publier la commande sur injection-commands
"""

import base64
import json
import logging
from datetime import datetime, timezone

import functions_framework
from cloudevents.http import CloudEvent
from dynaconf import Dynaconf
from google.cloud import pubsub_v1
from pydantic import BaseModel, Field, field_validator

# Calcul de dose, paquet du dépôt
from insulin_calculator import (
    calculate_correction,
    MAX_DOSE,
    MAX_IOB,
    TARGET,
)

from iob_tracker import decide_command

# Configuration du logging pour la fonction. Sur Google Cloud,
# functions-framework configure deja la journalisation : sans
# force=True, basicConfig ne ferait rien et les lignes perdraient
# leur prefixe INFO, WARNING ou ERROR.
logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s - %(message)s",
    force=True,
)
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Configuration Dynaconf
settings = Dynaconf(
    settings_files=["settings.toml"],
    envvar_prefix="CONTROLLER",
)

# Publisher Pub/Sub, créé une fois par instance et réutilisé d'une mesure à l'autre
publisher = pubsub_v1.PublisherClient()
INJECTION_COMMANDS_TOPIC = f"projects/{settings.PROJECT_ID}/topics/{settings.INJECTION_COMMANDS_TOPIC}"

# Seuils de glycémie (depuis settings.toml)
HYPO_THRESHOLD = settings.HYPO_THRESHOLD
HYPER_THRESHOLD = settings.HYPER_THRESHOLD

# ============================================================================
# MESSAGES
# ============================================================================


class GlucoseEvent(BaseModel):
    """Mesure de glycémie publiée par le CGM Service sur glucose-readings."""

    patient_id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{1,64}$")  # Le motif de tous les services
    glucose_level: float = Field(..., ge=20.0, le=600.0)
    sensor_id: str = ""
    source: str = "cgm"
    timestamp: datetime  # Horodatage de la mesure, obligatoire : il identifie la mesure

    @field_validator("timestamp")
    @classmethod
    def as_utc(cls, value: datetime) -> datetime:
        """Ramène l'horodatage en UTC (sans fuseau, il est lu comme UTC)."""
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class InjectionCommand(BaseModel):
    """Commande d'injection publiée sur injection-commands, pour le Pump Service."""

    command_id: str  # Dérivé de la mesure : la même mesure donne le même identifiant
    patient_id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{1,64}$")
    dose: float = Field(..., gt=0.0, le=MAX_DOSE)
    source: str = "auto-correction"
    reason: str = ""
    iob_before: float = 0.0
    iob_after: float = 0.0
    capped: bool = False
    reading_timestamp: datetime  # Horodatage de la mesure, que la pompe vérifie aussi
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def command_id_for(event: GlucoseEvent) -> str:
    """Identifiant de la commande, tiré de l'identité de la mesure.

    Une mesure relivrée par Pub/Sub porte le même patient et le même horodatage :
    elle donne le même identifiant, que la pompe reconnaîtra.
    """
    return f"{event.patient_id}-{event.timestamp:%Y%m%dT%H%M%SZ}"


def reading_age_minutes(timestamp: datetime) -> float:
    """Âge d'une mesure, en minutes (négatif si elle est datée dans le futur)."""
    return (datetime.now(timezone.utc) - timestamp).total_seconds() / 60


def correction_for(glucose: float, iob: float) -> float:
    """Dose de correction, diminuée de l'insuline active, sans dépasser MAX_IOB en tout."""
    if iob >= MAX_IOB:
        return 0.0
    correction = calculate_correction(glucose, iob)
    return round(min(correction, MAX_IOB - iob), 2)

# ============================================================================
# PUBLICATION
# ============================================================================


def publish_message(message: str) -> str:
    """Publie une commande d'injection, déjà sérialisée en JSON, sur injection-commands.

    Returns:
        ID du message attribué par Pub/Sub
    """
    future = publisher.publish(INJECTION_COMMANDS_TOPIC, message.encode("utf-8"))
    return future.result(timeout=30)

# ============================================================================
# POINT D'ENTRÉE DE LA FONCTION
# ============================================================================


@functions_framework.cloud_event
def process_glucose_reading(cloud_event: CloudEvent) -> None:
    """Point d'entrée de la fonction : traite une mesure reçue sur glucose-readings."""
    # 1. Extraire et valider la mesure
    try:
        message_data = base64.b64decode(cloud_event.data["message"]["data"]).decode("utf-8")
        glucose_event = GlucoseEvent(**json.loads(message_data))
    except (KeyError, TypeError, ValueError) as e:
        # Un message illisible ne deviendra jamais lisible : on le journalise et on l'acquitte
        logger.error("Message ignoré, illisible ou invalide: %s", e)
        return

    # L'identifiant tiré de la mesure ouvre chaque log, pour suivre la mesure de service en service
    command_id = command_id_for(glucose_event)
    patient_id = glucose_event.patient_id
    glucose = glucose_event.glucose_level
    logger.info("[%s] Traitement glucose pour %s: %.1f mg/dL", command_id, patient_id, glucose)

    # 2. Refuser une mesure trop ancienne, ou datée dans le futur
    age = reading_age_minutes(glucose_event.timestamp)
    if age > settings.MAX_READING_AGE_MINUTES:
        logger.warning(
            "[%s] Mesure trop ancienne (%.1f min, maximum %s min) - Aucune décision",
            command_id, age, settings.MAX_READING_AGE_MINUTES
        )
        return
    if age < -settings.MAX_CLOCK_SKEW_MINUTES:
        logger.warning("[%s] Mesure datée dans le futur (%.1f min) - Aucune décision", command_id, -age)
        return

    # 3. Décider dans une transaction : écarter une mesure dépassée, lire l'insuline active,
    #    calculer, enregistrer. Toute mesure valide y passe, même sans correction, pour que
    #    son horodatage devienne celui de la dernière mesure décidée pour le patient.
    def decide(iob: float):
        """Appelée dans la transaction, peut-être plusieurs fois : elle ne fait que calculer."""
        if glucose <= HYPER_THRESHOLD:
            return None  # Hypoglycémie ou plage visée : aucune correction
        dose = correction_for(glucose, iob)
        if dose <= 0:
            return None
        command = InjectionCommand(
            command_id=command_id,
            patient_id=patient_id,
            dose=dose,
            reason=f"Hyperglycémie {glucose:.0f} mg/dL (cible: {TARGET:.0f})",
            iob_before=iob,
            iob_after=round(iob + dose, 2),
            capped=dose < round(calculate_correction(glucose, 0.0), 2),
            reading_timestamp=glucose_event.timestamp,
        )
        return dose, command.model_dump_json()

    outcome = decide_command(patient_id, command_id, decide, reading_at=glucose_event.timestamp)

    # 4. Journaliser la décision, une fois la transaction validée
    if outcome.status == "depassee":
        logger.warning(
            "[%s] Mesure plus ancienne que la dernière décidée pour %s - Aucune décision",
            command_id, patient_id
        )
        return
    if glucose < HYPO_THRESHOLD:
        logger.warning("[%s] HYPOGLYCÉMIE détectée (%.1f mg/dL) - Aucune injection autorisée", command_id, glucose)
        return
    if glucose <= HYPER_THRESHOLD:
        logger.info("[%s] Glucose %.1f mg/dL dans la plage normale - Pas de correction", command_id, glucose)
        return
    if outcome.status == "existante":
        logger.warning("[%s] Mesure déjà traitée - Commande republiée sans recompter la dose", command_id)
    else:
        logger.info("[%s] IOB actuel pour %s: %.2f UI", command_id, patient_id, outcome.iob)
    if outcome.status == "aucune":
        if outcome.iob >= MAX_IOB:
            logger.warning("[%s] MAX_IOB atteint (%.2f UI) - Pas de correction supplémentaire", command_id, outcome.iob)
        else:
            logger.info("[%s] IOB suffisant (%.2f UI) - Pas de correction nécessaire", command_id, outcome.iob)
        return
    if outcome.status == "nouvelle":
        if outcome.dose < round(calculate_correction(glucose, outcome.iob), 2):
            logger.warning(
                "[%s] ANTI-STACKING: Correction réduite à %.2f UI (IOB=%.2f, maximum %.0f UI)",
                command_id, outcome.dose, outcome.iob, MAX_IOB
            )
        logger.info("[%s] Commande enregistree, %.2f UI comptees dans l'insuline active", command_id, outcome.dose)

    # 5. Publier la commande, nouvelle ou déjà enregistrée
    message_id = publish_message(outcome.message)
    logger.info("[%s] Commande publiée: dose=%.2f UI, message_id=%s", command_id, outcome.dose, message_id)


