"""Configuration pytest commune aux tests locaux."""

import threading
import uuid
from unittest.mock import MagicMock, patch

import pytest
from google.api_core.exceptions import Aborted, AlreadyExists

# main.py et iob_tracker.py créent les clients Firestore et Pub/Sub dès leur import.
# Ces patchs les remplacent par de faux clients avant que les tests importent main :
# les tests locaux tournent sans credentials Google.
patch("google.cloud.firestore.Client", MagicMock()).start()
patch("google.cloud.pubsub_v1.PublisherClient", MagicMock()).start()


class FakeSnapshot:
    """Document lu, comme le renvoie Firestore."""

    def __init__(self, data):
        self.exists = data is not None
        self._data = data

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class FakeDocument:
    """Référence de document, lue dans une transaction ou hors transaction."""

    def __init__(self, db, path):
        self.db = db
        self.path = path

    def get(self, transaction=None):
        if transaction is not None:
            transaction.read(self.path)
        return FakeSnapshot(self.db.store.get(self.path))

    def collection(self, name):
        return FakeCollection(self.db, f"{self.path}/{name}")


class FakeCollection:
    """Collection en mémoire, avec where() sur un champ."""

    def __init__(self, db, path, filters=()):
        self.db = db
        self.path = path
        self.filters = filters

    def document(self, doc_id):
        return FakeDocument(self.db, f"{self.path}/{doc_id}")

    def where(self, filter):
        return FakeCollection(self.db, self.path, self.filters + (filter,))

    def stream(self, transaction=None):
        ops = {"==": lambda a, b: a == b, ">=": lambda a, b: a >= b}
        for path, data in list(self.db.store.items()):
            parent, _, _ = path.rpartition("/")
            if parent != self.path:
                continue
            if all(ops[f.op_string](data[f.field_path], f.value) for f in self.filters):
                if transaction is not None:
                    transaction.read(path)
                yield FakeSnapshot(data)


class FakeTransaction:
    """Transaction optimiste : elle note la version des documents qu'elle lit, garde ses
    écritures, et les valide seulement si aucun document lu n'a changé entre-temps.
    Sinon elle lève Aborted, et le vrai décorateur @firestore.transactional la rejoue.

    Le vrai Firestore verrouille les documents lus au lieu de vérifier à la fin, avec le
    même résultat : deux transactions qui lisent et écrivent le même document passent
    l'une après l'autre. Comme lui, le faux ne protège que les documents lus, pas ceux
    qu'une requête aurait pu trouver : d'où le document du patient, lu et écrit par toutes.
    """

    def __init__(self, db, max_attempts=5):
        self.db = db
        # Attributs et méthodes qu'emploie le vrai décorateur @firestore.transactional
        self._max_attempts = max_attempts
        self._read_only = False
        self._id = None
        self._clean_up()

    def _clean_up(self):
        self.reads = {}
        self.writes = []

    def _begin(self, retry_id=None):
        self._id = uuid.uuid4().bytes

    def _rollback(self):
        self._clean_up()

    def read(self, path):
        if self.writes:
            raise ValueError("Firestore exige toutes les lectures avant les écritures")
        self.reads.setdefault(path, self.db.versions.get(path, 0))

    def create(self, ref, data):
        self.writes.append(("create", ref.path, dict(data)))

    def set(self, ref, data, merge=False):
        self.writes.append(("set_merge" if merge else "set", ref.path, dict(data)))

    def _commit(self):
        self.db.before_commit()
        with self.db.lock:
            for path, version in self.reads.items():
                if self.db.versions.get(path, 0) != version:
                    self._clean_up()
                    raise Aborted(f"Document modifié par une autre transaction: {path}")
            for kind, path, data in self.writes:
                if kind == "create" and path in self.db.store:
                    raise AlreadyExists(f"Document already exists: {path}")
                if kind == "set_merge":
                    data = {**self.db.store.get(path, {}), **data}
                self.db.write(path, data)
        self._clean_up()
        return []


class FakeFirestore:
    """Faux client Firestore : un dictionnaire {chemin du document: données}, versionné."""

    def __init__(self):
        self.store = {}
        self.versions = {}
        self.lock = threading.Lock()
        self.before_commit = lambda: None  # Point d'arrêt pour les tests de concurrence

    def write(self, path, data):
        self.store[path] = data
        self.versions[path] = self.versions.get(path, 0) + 1

    def collection(self, name):
        return FakeCollection(self, name)

    def transaction(self, max_attempts=5):
        return FakeTransaction(self, max_attempts)

    def commands(self):
        """Documents de commande, sans les documents de patient."""
        return {path: data for path, data in self.store.items() if "/commands/" in path}


@pytest.fixture
def fake_db(monkeypatch):
    """Remplace la base Firestore de iob_tracker par une base en mémoire, vide."""
    import iob_tracker

    db = FakeFirestore()
    monkeypatch.setattr(iob_tracker, "db", db)
    return db