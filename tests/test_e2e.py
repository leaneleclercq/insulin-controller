"""Tests de bout en bout de la boucle fermée, contre les services déployés.

Ils publient de vraies mesures sur le sujet glucose-readings avec gcloud, puis lisent
l'insuline active du patient sur le Patient Simulator. Chaque test emploie un patient
neuf, essai-..., que le Patient Simulator crée à 100 mg/dL et sans insuline active.
Ils nécessitent la variable d'environnement PATIENT_URL et gcloud connecté au projet.

Usage:
    PATIENT_URL=$(gcloud run services describe patient-simulator --region=europe-west1 --format='value(status.url)') uv run pytest tests/test_e2e.py -v
"""

import json
import os
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

PATIENT_URL = os.getenv("PATIENT_URL")
WAIT_SECONDS = 90  # Démarrages à froid de la fonction et de la pompe compris


@pytest.fixture
def patient():
    """Un patient neuf pour chaque test."""
    if not PATIENT_URL:
        pytest.skip("PATIENT_URL non definie - tests E2E ignores")
    return f"essai-{uuid.uuid4().hex[:8]}"


def publish_reading(patient_id: str, glucose: float, timestamp: datetime) -> None:
    """Publie une mesure sur glucose-readings, comme le ferait le CGM Service."""
    message = json.dumps({
        "patient_id": patient_id,
        "glucose_level": glucose,
        "sensor_id": "CGM-001",
        "source": "test-e2e",
        "timestamp": timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    subprocess.run(
        ["gcloud", "pubsub", "topics", "publish", "glucose-readings", f"--message={message}"],
        check=True,
        capture_output=True,
    )


def insulin_active(patient_id: str) -> float:
    response = httpx.get(f"{PATIENT_URL}/status", params={"patient_id": patient_id}, timeout=10.0)
    response.raise_for_status()
    return response.json()["insulin_active"]


def wait_for_insulin(patient_id: str) -> float:
    """Attend que l'injection arrive chez le patient, au plus WAIT_SECONDS."""
    deadline = time.time() + WAIT_SECONDS
    while time.time() < deadline:
        value = insulin_active(patient_id)
        if value > 0:
            return value
        time.sleep(5)
    return 0.0


class TestClosedLoopE2E:
    def test_correction_injected(self, patient):
        """Une mesure à 220 mg/dL : 2,4 unités injectées."""
        publish_reading(patient, 220.0, datetime.now(timezone.utc))

        assert 2.0 <= wait_for_insulin(patient) <= 2.5  # (220-100)/50, moins 0,1 par minute

    def test_same_reading_twice_injected_once(self, patient):
        """La même mesure publiée deux fois : une seule injection."""
        now = datetime.now(timezone.utc)
        publish_reading(patient, 220.0, now)
        publish_reading(patient, 220.0, now)

        assert wait_for_insulin(patient) > 0
        time.sleep(30)  # Laisser au doublon le temps d'arriver
        assert insulin_active(patient) <= 2.5  # et non 4,8 unités

    def test_old_reading_not_injected(self, patient):
        """Une mesure de plus de 10 minutes : aucune injection."""
        publish_reading(patient, 220.0, datetime.now(timezone.utc) - timedelta(minutes=30))

        time.sleep(45)
        assert insulin_active(patient) == 0.0

    def test_hypoglycemia_not_injected(self, patient):
        """Une mesure à 55 mg/dL : aucune injection."""
        publish_reading(patient, 55.0, datetime.now(timezone.utc))

        time.sleep(45)
        assert insulin_active(patient) == 0.0