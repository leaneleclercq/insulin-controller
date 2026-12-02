"""Insuline active (IOB) et commandes de l'Insulin Controller, dans Firestore.

Chaque commande décidée est un document iob_tracking/{patient_id}/commands/{command_id}.
L'insuline active se recalcule à partir des commandes des 3 dernières heures.

Décider une dose, c'est lire l'insuline active puis écrire la commande : vérifier puis agir.
Deux mesures traitées en même temps sur deux instances liraient la même insuline active
et dépasseraient ensemble le plafond. La décision se fait donc dans une transaction, qui lit
et écrit aussi le document du patient, iob_tracking/{patient_id}. Deux transactions du même
patient se heurtent sur ce document : Firestore n'en valide qu'une et rejoue l'autre, qui
voit alors la commande de la première.

Le document du patient garde aussi l'horodatage de la dernière mesure décidée,
last_reading_at : une mesure plus ancienne, relivrée en retard, est écartée.
"""

from datetime import datetime, timedelta, timezone
from typing import Callable, NamedTuple, Optional

from dynaconf import Dynaconf
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

settings = Dynaconf(
    settings_files=["settings.toml"],
    envvar_prefix="CONTROLLER",
)

# Client Firestore, sur la base du cours (pas la base "(default)")
db = firestore.Client(database=settings.FIRESTORE_DATABASE)


class Outcome(NamedTuple):
    """Résultat de la décision prise dans la transaction."""

    status: str              # "nouvelle", "existante", "aucune" ou "depassee"
    iob: Optional[float]     # Insuline active lue, None si la commande existait déjà ou si la mesure est dépassée
    dose: float              # Dose de la commande enregistrée, 0 si aucune
    message: Optional[str]   # JSON de la commande à publier, None si aucune


def patient_doc(patient_id: str):
    """Document du patient, que lit et écrit chaque transaction de ce patient."""
    return db.collection(settings.IOB_COLLECTION).document(patient_id)


def commands_of(patient_id: str):
    """Collection des commandes d'un patient."""
    return patient_doc(patient_id).collection("commands")


def insulin_remaining(dose: float, minutes_since: float) -> float:
    """Insuline encore active d'une dose, qui décroît en ligne droite jusqu'à zéro
    en INSULIN_DURATION_MINUTES (modèle simplifié)."""
    if minutes_since <= 0:
        return dose
    return max(0.0, dose * (1 - minutes_since / settings.INSULIN_DURATION_MINUTES))


def iob_of(commands, now: datetime) -> float:
    """Somme de l'insuline encore active d'une suite de commandes (dictionnaires)."""
    total = 0.0
    for data in commands:
        minutes_since = (now - data["created_at"]).total_seconds() / 60
        total += insulin_remaining(data["dose"], minutes_since)
    return round(total, 2)


def recent_commands(patient_id: str, now: datetime):
    """Requête des commandes du patient créées depuis moins de 3 heures."""
    cutoff = now - timedelta(minutes=settings.INSULIN_DURATION_MINUTES)
    return commands_of(patient_id).where(filter=FieldFilter("created_at", ">=", cutoff))


def get_current_iob(patient_id: str, now: Optional[datetime] = None) -> float:
    """Insuline active du patient, lue hors transaction (tests et observation)."""
    now = now or datetime.now(timezone.utc)
    return iob_of((doc.to_dict() for doc in recent_commands(patient_id, now).stream()), now)


@firestore.transactional
def _decide_in_transaction(
    transaction, patient_id: str, command_id: str, decide: Callable, reading_at: Optional[datetime] = None
) -> Outcome:
    """Corps de la transaction. Firestore peut l'exécuter plusieurs fois."""
    now = datetime.now(timezone.utc)
    patient_ref = patient_doc(patient_id)
    command_ref = commands_of(patient_id).document(command_id)

    # 1. Lire, avant toute écriture, comme Firestore l'exige
    patient = patient_ref.get(transaction=transaction)  # Le point de rencontre des transactions du patient
    previous = command_ref.get(transaction=transaction)
    if previous.exists:
        # Mesure déjà traitée : on rend la commande enregistrée, sans recompter la dose
        return Outcome("existante", None, previous.to_dict()["dose"], previous.to_dict()["message"])
    last_reading_at = patient.to_dict().get("last_reading_at") if patient.exists else None
    if reading_at is not None and last_reading_at is not None and reading_at < last_reading_at:
        # Une mesure plus récente a déjà été décidée : celle-ci arrive en retard, on l'écarte
        return Outcome("depassee", None, 0.0, None)
    recent = recent_commands(patient_id, now).stream(transaction=transaction)
    iob = iob_of((doc.to_dict() for doc in recent), now)

    # 2. Décider, à partir de l'insuline active lue dans la transaction
    decision = decide(iob)

    # 3. Écrire la commande, s'il y en a une, et le document du patient,
    #    validés ensemble ou pas du tout
    update = {"updated_at": now}
    if reading_at is not None:
        update["last_reading_at"] = reading_at  # La dernière mesure décidée pour ce patient
    if decision is not None:
        dose, message = decision
        transaction.create(command_ref, {"dose": dose, "created_at": now, "message": message})
        update["last_command_id"] = command_id
    transaction.set(patient_ref, update, merge=True)
    if decision is None:
        return Outcome("aucune", iob, 0.0, None)
    return Outcome("nouvelle", iob, dose, message)


def decide_command(
    patient_id: str, command_id: str, decide: Callable, reading_at: Optional[datetime] = None
) -> Outcome:
    """Décide la commande d'une mesure et l'enregistre, dans une transaction Firestore.

    decide(iob) reçoit l'insuline active et renvoie (dose, message JSON), ou None
    s'il n'y a rien à injecter. Elle ne doit rien faire d'autre que calculer :
    si Firestore rejoue la transaction, elle est appelée à nouveau.

    reading_at, l'horodatage de la mesure, écarte une mesure plus ancienne que la
    dernière décidée pour le patient (statut "depassee"), puis devient la dernière.
    """
    return _decide_in_transaction(db.transaction(), patient_id, command_id, decide, reading_at)