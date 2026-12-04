# Insulin Controller

Contrôleur de correction de la boucle fermée de gestion d'insuline, déployé en fonction Cloud Run functions (Cloud Functions 2e génération).

## Description

L'Insulin Controller reçoit chaque mesure de glycémie publiée par le CGM Service sur le sujet Pub/Sub `glucose-readings`. Si la glycémie dépasse 180 mg/dL, il calcule une correction, diminuée de l'insuline active, et publie une commande d'injection sur le sujet `injection-commands`, que le Pump Service reçoit par push.

- Une mesure de plus de 10 minutes, ou datée de plus d'une minute dans le futur, est ignorée.
- Sous 70 mg/dL, aucune injection n'est décidée.
- L'insuline active est recalculée à partir des commandes des 3 dernières heures (Firestore, `iob_tracking/{patient_id}/commands`).
- L'identifiant de chaque commande vient de la mesure (`patient_id` et horodatage). Une mesure livrée deux fois donne la même commande, et sa dose n'est comptée qu'une fois.
- La décision se prend dans une transaction Firestore, qui lit et écrit le document du patient (`iob_tracking/{patient_id}`). Deux mesures traitées en même temps sur deux instances passent l'une après l'autre, et l'insuline active ne dépasse pas 10 unités.
- Le document du patient garde l'horodatage de la dernière mesure décidée (`last_reading_at`). Une mesure plus ancienne, arrivée en retard, est écartée sans décision.
- L'identifiant ouvre chaque log de la fonction, entre crochets.

## Messages

| Sujet | Rôle | Contenu |
|-------|------|---------|
| `glucose-readings` | Reçu | `patient_id`, `glucose_level`, `sensor_id`, `source`, `timestamp` (obligatoire) |
| `injection-commands` | Publié | `command_id`, `patient_id`, `dose`, `source`, `reason`, `iob_before`, `iob_after`, `capped`, `reading_timestamp`, `created_at` |

`capped` est vrai quand la dose est inférieure à la correction sans insuline active, réduite par l'insuline active ou par le plafond de 10 unités.

## Configuration

Le service utilise Dynaconf. Les paramètres de `settings.toml` peuvent être surchargés par des variables d'environnement préfixées par `CONTROLLER_`.

| Variable | Description | Defaut |
|----------|-------------|--------|
| `CONTROLLER_PROJECT_ID` | Projet Google Cloud du sujet `injection-commands` | settings.toml |
| `CONTROLLER_MAX_READING_AGE_MINUTES` | Âge maximal d'une mesure | 10 |
| `CONTROLLER_MAX_CLOCK_SKEW_MINUTES` | Avance tolérée d'une mesure sur l'horloge | 1 |
| `CONTROLLER_HYPER_THRESHOLD` | Seuil de correction (mg/dL) | 180.0 |

Les constantes médicales (ISF, glycémie cible, dose maximale, insuline active maximale) viennent du paquet `insulin_calculator`, à la racine du dépôt, qui les lit dans `insulin_calculator/default.toml`. Elles peuvent être surchargées par des variables d'environnement préfixées par `INSULIN_CALC_`. Le paquet est envoyé avec le reste du dossier au déploiement, et `requirements.txt` ne liste que des paquets de PyPI.

## Developpement

    uv sync

### Tests

    # Tests du calcul, unitaires et integration
    uv run pytest tests/test_calculator.py tests/test_unit.py tests/test_integration.py -v

    # Tests E2E (services deployes)
    PATIENT_URL=$(gcloud run services describe patient-simulator --region=europe-west1 --format='value(status.url)') uv run pytest tests/test_e2e.py -v

## Deploiement

    uv export --quiet --format requirements-txt --no-dev --no-hashes -o requirements.txt

    gcloud functions deploy insulin-controller-glucose \
      --gen2 \
      --runtime=python311 \
      --region=europe-west1 \
      --source=. \
      --entry-point=process_glucose_reading \
      --trigger-topic=glucose-readings \
      --retry \
      --set-env-vars="CONTROLLER_PROJECT_ID=$(gcloud config get-value project),CONTROLLER_FIRESTORE_DATABASE=patient-simulator-db" \
      --timeout=60s \
      --memory=512MB \
      --max-instances=10

    # Droit d'appeler la fonction pour le compte de service du déclencheur Eventarc
    PROJECT_NUMBER=$(gcloud projects describe $(gcloud config get-value project) --format='value(projectNumber)')
    gcloud functions add-invoker-policy-binding insulin-controller-glucose \
      --region=europe-west1 \
      --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"

## Architecture

    Cloud Scheduler ── POST /poll, toutes les 5 minutes ──> CGM Service

    CGM Service ── glucose-readings ──> Insulin Controller ── injection-commands ──> Pump Service
                                              │
                                              └── Firestore (insuline active, commandes, une transaction par décision)

## Tests

| Type | Fichier | Nombre |
|------|---------|--------|
| Calcul de dose | test_calculator.py | 16 |
| Unitaires | test_unit.py | 20 |
| Integration | test_integration.py | 14 |
| E2E | test_e2e.py | 4 |
| **Total** | | **54** |

---
TP Architecture Technique Complexe - Web School Factory