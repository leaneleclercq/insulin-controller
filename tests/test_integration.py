"""Tests d'intégration de l'Insulin Controller.

La fonction reçoit de vrais CloudEvents, construits comme ceux de Pub/Sub.
Firestore est remplacé par une base en mémoire, avec ses transactions (fixture fake_db
de conftest.py), Pub/Sub par un faux publisher qui garde les messages publiés.
"""

import base64
import json
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from cloudevents.http import CloudEvent

import main
from iob_tracker import get_current_iob


def glucose_event(glucose, minutes_ago=1, patient_id="demo-patient", timestamp=None):
    """CloudEvent tel que Pub/Sub le livre à la fonction."""
    if timestamp is None:
        timestamp = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    reading = {
        "patient_id": patient_id,
        "glucose_level": glucose,
        "sensor_id": "CGM-001",
        "source": "test",
        "timestamp": timestamp.isoformat(),
    }
    attributes = {
        "type": "google.cloud.pubsub.topic.v1.messagePublished",
        "source": "//pubsub.googleapis.com/projects/test/topics/glucose-readings",
    }
    data = {"message": {"data": base64.b64encode(json.dumps(reading).encode()).decode()}}
    return CloudEvent(attributes, data)


@pytest.fixture
def published(monkeypatch):
    """Faux publisher : renvoie la liste des commandes publiées, décodées."""
    messages = []

    def publish(topic, data):
        messages.append(json.loads(data.decode("utf-8")))
        future = MagicMock()
        future.result.return_value = f"message-{len(messages)}"
        return future

    fake = MagicMock()
    fake.publish.side_effect = publish
    monkeypatch.setattr(main, "publisher", fake)
    return messages


class TestCorrection:
    def test_hyperglycemia_publishes_command(self, fake_db, published):
        main.process_glucose_reading(glucose_event(250.0))

        assert len(published) == 1
        command = published[0]
        assert command["dose"] == 3.0  # (250-100)/50
        assert command["command_id"].startswith("demo-patient-")
        assert get_current_iob("demo-patient") == pytest.approx(3.0, abs=0.05)

    def test_normal_glucose_no_command(self, fake_db, published):
        main.process_glucose_reading(glucose_event(150.0))
        assert published == []

    def test_hypoglycemia_no_command(self, fake_db, published):
        main.process_glucose_reading(glucose_event(55.0))
        assert published == []
        assert fake_db.commands() == {}  # seul le document du patient est écrit


class TestDoubleDelivery:
    def test_same_reading_twice_counts_dose_once(self, fake_db, published):
        """Une mesure livrée deux fois : une seule dose comptée, la même commande."""
        event = glucose_event(250.0)

        main.process_glucose_reading(event)
        main.process_glucose_reading(event)

        assert len(fake_db.commands()) == 1  # un seul document de commande
        assert get_current_iob("demo-patient") == pytest.approx(3.0, abs=0.05)
        assert len(published) == 2  # republiée, pour le cas où la première publication a échoué
        assert published[0] == published[1]  # même identifiant, même dose

    def test_two_readings_two_commands(self, fake_db, published):
        """Deux mesures différentes : deux identifiants, deux doses comptées."""
        main.process_glucose_reading(glucose_event(250.0, minutes_ago=6))  # 3 UI
        main.process_glucose_reading(glucose_event(400.0, minutes_ago=1))  # 6 UI - IOB 3 = 3 UI

        assert len(published) == 2
        assert published[0]["command_id"] != published[1]["command_id"]
        assert published[1]["dose"] == pytest.approx(3.0, abs=0.05)
        assert get_current_iob("demo-patient") == pytest.approx(6.0, abs=0.05)


class TestReadingAge:
    def test_old_reading_ignored(self, fake_db, published):
        main.process_glucose_reading(glucose_event(250.0, minutes_ago=30))

        assert published == []
        assert fake_db.store == {}

    def test_future_reading_ignored(self, fake_db, published):
        main.process_glucose_reading(glucose_event(250.0, minutes_ago=-60))  # dans une heure

        assert published == []
        assert fake_db.store == {}


class TestReadingOrder:
    def test_older_reading_after_newer_ignored(self, fake_db, published):
        """Une mesure arrivée après une plus récente : aucune commande."""
        main.process_glucose_reading(glucose_event(150.0, minutes_ago=2))  # dans la plage visée
        main.process_glucose_reading(glucose_event(250.0, minutes_ago=6))  # plus ancienne, en retard

        assert published == []
        assert fake_db.commands() == {}

    def test_redelivery_after_newer_reading_republished(self, fake_db, published):
        """Une mesure déjà décidée, relivrée après une plus récente : reconnue et republiée."""
        old = glucose_event(250.0, minutes_ago=6)
        main.process_glucose_reading(old)  # 3 UI
        main.process_glucose_reading(glucose_event(150.0, minutes_ago=2))
        main.process_glucose_reading(old)  # relivrée en retard

        assert len(fake_db.commands()) == 1
        assert len(published) == 2
        assert published[0] == published[1]


class TestAntiStacking:
    def test_iob_covers_second_correction(self, fake_db, published):
        main.process_glucose_reading(glucose_event(350.0, minutes_ago=2))  # 5 UI
        main.process_glucose_reading(glucose_event(300.0, minutes_ago=1))  # 4 UI, couverte par l'IOB

        assert len(published) == 1
        assert published[0]["dose"] == 5.0


def run_at_once(fake_db, events):
    """Traite les mesures en même temps, comme sur plusieurs instances : chacune lit
    l'insuline active avant que la première n'écrive sa commande."""
    barrier = threading.Barrier(len(events), timeout=5)
    paused = set()

    def pause_before_first_commit():
        thread = threading.current_thread().name
        if thread not in paused:  # seulement à la première tentative de chaque transaction
            paused.add(thread)
            barrier.wait()

    fake_db.before_commit = pause_before_first_commit
    threads = [threading.Thread(target=main.process_glucose_reading, args=(e,)) for e in events]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


class TestConcurrency:
    def test_readings_at_once_respect_max_iob(self, fake_db, published):
        """Trois mesures à 600 mg/dL traitées en même temps : le plafond de 10 unités tient."""
        run_at_once(fake_db, [glucose_event(600.0, minutes_ago=m) for m in (1, 2, 3)])

        assert [command["dose"] for command in published] == [10.0]  # une seule commande
        assert len(fake_db.commands()) == 1
        assert get_current_iob("demo-patient") <= 10.0  # et non 30

    def test_same_reading_at_once_counts_dose_once(self, fake_db, published):
        """La même mesure traitée en même temps par deux instances : une seule dose comptée."""
        event = glucose_event(250.0)
        run_at_once(fake_db, [event, event])

        assert len(fake_db.commands()) == 1
        assert get_current_iob("demo-patient") == pytest.approx(3.0, abs=0.05)
        assert len(published) == 2
        assert published[0] == published[1]


class TestInvalidMessage:
    def test_invalid_json_is_ignored(self, fake_db, published):
        event = CloudEvent(
            {"type": "google.cloud.pubsub.topic.v1.messagePublished", "source": "//test"},
            {"message": {"data": base64.b64encode(b"pas du json").decode()}},
        )
        main.process_glucose_reading(event)  # ne lève pas d'exception
        assert published == []

    def test_missing_timestamp_is_ignored(self, fake_db, published):
        reading = {"patient_id": "demo-patient", "glucose_level": 250.0}
        event = CloudEvent(
            {"type": "google.cloud.pubsub.topic.v1.messagePublished", "source": "//test"},
            {"message": {"data": base64.b64encode(json.dumps(reading).encode()).decode()}},
        )
        main.process_glucose_reading(event)
        assert published == []
