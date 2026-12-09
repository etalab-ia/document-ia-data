# document-ia-data

Modèles de transformation de données pour Document-IA.

Projet [dbt Core](https://docs.getdbt.com/) (>= 1.12) avec l'adaptateur PostgreSQL,
exécuté contre **Scaleway Managed PostgreSQL 16** (`docia_analytics`, provisionné
via `document-ia-infra/stacks/postgres_analytics`) avec un rôle unique `dbt`. Les
trois environnements applicatifs (prod, staging, sandbox) sont consolidés dans les
mêmes schémas dbt.

## Prérequis

- [uv](https://docs.astral.sh/uv/) (Python 3.12 géré via `.python-version`, aligné CI & Docker)
- `make`
- Accès au tunnel SSH / port-forward Kubernetes vers la base `docia_analytics`
- Identifiants du rôle Postgres `dbt` (mot de passe hors git)
- Optionnel : Docker (pour exécuter l'image durcie `docia-dbt` en local)

## Installation

```bash
make install          # uv sync --frozen (.venv) + packages dbt (dbt_utils)
cp .env.example .env  # variables de connexion (chargées automatiquement par dbt)
```

Renseigner dans `.env` le nom de la base (`docia_analytics`), le rôle (`dbt`), le
mot de passe et le port local du tunnel.

`make install` suffit : les cibles `make` passent par `uv run` sans activer
manuellement le virtualenv. Pour lancer `dbt` / `sqlfluff` / `pytest` / `ruff`
directement :

```bash
uv run dbt --version
```

## Configuration

Aucun secret n'est versionné. `profiles.yml` lit uniquement des variables
d'environnement (fichier `.env` local, ou variables injectées par le CronJob
Kubernetes `dbt-transform`).

| Variable | `.env` local (dev) | Défaut `profiles.yml` (`dev` / `prod`) | Rôle |
| --- | --- | --- | --- |
| `DBT_TARGET` | `dev` | `dev` / — | Cible dbt (`dev` ou `prod`) |
| `DBT_HOST` | `127.0.0.1` (`host.docker.internal` sous Docker macOS) | `localhost` | Hôte PostgreSQL (tunnel local ou endpoint Scaleway) |
| `DBT_PORT` | `5432` (ou port local du tunnel) | `5432` | Port PostgreSQL |
| `DBT_DBNAME` | `docia_analytics` | `document_ia` | Base PostgreSQL cible |
| `DBT_USER` | `dbt` | `document_ia` | Rôle d'exécution unique `dbt` (Scaleway) |
| `DBT_PASSWORD` | mot de passe du rôle | `document_ia` | Mot de passe (jamais commité) |
| `DBT_SCHEMA` | `dbt_dev` | `dbt_dev` / `dbt_prod` | Schéma d'écriture des modèles |
| `DBT_SSLMODE` | `require` | `prefer` / `require` | Mode SSL vers PostgreSQL |
| `DBT_THREADS` | `4` | `4` | Parallélisme dbt |
| `DBT_FRESHNESS_CHECK_ENABLED` | `true` | — | Active la garde de fraîcheur dans `scripts/run_dbt.py` |
| `DBT_FRESHNESS_MAX_AGE_HOURS` | `24` | — | Seuil `warn_after` en heures (`error_after` prod = `+12h`) |
| `APP_ENV` | `local` (`shared` en CronJob) | — | Label `env` des logs structurés / Loki (prioritaire sur `LOKI_ENV` et `DBT_TARGET`) |
| `LOKI_LOGGING_ENABLED` | `false` (`true` en CronJob) | — | Active l'envoi des logs vers Scaleway Cockpit Loki (`false` par défaut) |
| `LOKI_URL` | *(optionnel)* | — | URL HTTPS Scaleway Cockpit Loki (`/loki/api/v1/push`) |
| `LOKI_BEARER_TOKEN` | *(optionnel)* | — | Jeton Bearer Loki (jamais loggué) |

Les défauts de `profiles.yml` servent uniquement à la CI (Postgres éphémère).

## Développement en local

1. Ouvrir un tunnel vers la base `docia_analytics` (port-forward Kubernetes ou tunnel SSH).
2. Compléter `.env` à partir de `.env.example`.
3. Vérifier puis construire :

```bash
make debug            # vérifie la configuration et la connexion
make build            # seeds, modèles, snapshots et tests → schéma dbt_dev
make lint             # lint SQL (sqlfluff + templater dbt ; besoin du tunnel)
make docs             # génère et sert la documentation dbt
```

Autres cibles : `make run`, `make test`, `make deps`, `make clean`. Liste :
`make help`.

Le lint SQL utilise [SQLFluff](https://docs.sqlfluff.com/) 4.x, dialecte Postgres,
templater dbt (voir [`.sqlfluff`](.sqlfluff) ; `macros/` et `scripts/` sont
ignorés). Corriger automatiquement :

```bash
uv run sqlfluff fix models/
```

Lint et tests unitaires Python (`scripts/run_dbt.py`) :

```bash
make lint-py          # uv run ruff check scripts/ tests_py/
make test-py          # uv run pytest tests_py/
```

En cible `dev`, les modèles incrémentaux `stg_*_event_store` ne chargent que
les événements des **N derniers mois** (défaut : 1), via la macro
`limit_event_store_by_created_at` et la variable
`dev_event_store_lookback_months`. Pour élargir :

```bash
uv run dbt build --vars '{dev_event_store_lookback_months: 3}'
```

Un `--full-refresh` ignore le watermark incrémental (la fenêtre de lookback
`dev` s'applique toujours).

## Exécution Docker locale (image durcie `docia-dbt`)

L'image de production est construite en multi-stage `python:3.12-slim`
(`linux/amd64`, dépendances verrouillées via `uv`), sans `git`, `pip` ni `uv` en
runtime, exécutée en UID `10001:10001` avec un
système de fichiers racine en lecture seule (`--read-only`) et `/tmp` inscriptible.
Détails d'architecture runtime, sécurité et pipeline CD :
[docs/DOCKER_RUNTIME_AND_CD.md](docs/DOCKER_RUNTIME_AND_CD.md).

Construire l'image localement :

```bash
docker build --platform linux/amd64 -t docia-dbt:local .
```

Exécuter le conteneur contre un tunnel local :

- **Linux** (`--network=host`, tunnel sur `127.0.0.1`) :

```bash
docker run --rm \
  --network=host \
  --read-only \
  --tmpfs /tmp:rw,size=64m \
  --user 10001:10001 \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  --env-file .env \
  -e DBT_HOST=127.0.0.1 \
  docia-dbt:local
```

- **macOS** (Docker Desktop — joindre le tunnel hôte via `host.docker.internal`) :

```bash
docker run --rm \
  --read-only \
  --tmpfs /tmp:rw,size=64m \
  --user 10001:10001 \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  --env-file .env \
  -e DBT_HOST=host.docker.internal \
  docia-dbt:local
```

## Modèles

Détail des couches et conventions : [models/README.md](models/README.md).

```mermaid
flowchart LR
  subgraph sources [Landing]
    org["data_*.organization"]
    ev["data_*.event_store"]
  end

  subgraph staging [Staging]
    stgOrg["stg_*_organization"]
    stgEv["stg_*_event_store\n(incrémental)"]
  end

  subgraph core [Core]
    coreOrg[core_organizations]
    coreExec[core_executions]
  end

  analytics[analytics_daily_executions]

  org --> stgOrg --> coreOrg
  ev --> stgEv --> coreExec
  coreOrg --> coreExec
  coreExec --> analytics
```

| Couche | Modèles | Notes |
| --- | --- | --- |
| Staging | `stg_{prod,staging,sandbox}_organization` | Table ; colonne `env` ajoutée |
| Staging | `stg_{prod,staging,sandbox}_event_store` | Incrémental (`delete+insert` sur `id`, watermark `created_at`) |
| Core | `core_organizations` | Union des trois envs ; grain `(env, id)` |
| Core | `core_executions` | Une ligne par `(env, execution_id)` à partir des événements Started / Completed / Failed |
| Analytics | `analytics_daily_executions` | Agrégat journalier (volume et durée) par env, workflow, organisation et statut |

## Cible `prod`

En production, le CronJob Kubernetes `dbt-transform` (déployé par
`document-ia-infra/stacks/dbt`) exécute l'image `docia-dbt:<tag>` avec
`DBT_TARGET=prod`, `DBT_SCHEMA=dbt_prod`, `DBT_DBNAME=docia_analytics`,
`DBT_USER=dbt` et `DBT_SSLMODE=require`.

En `prod`, pas de lookback temporel sur `event_store` : historique complet, puis
incrémental sur `created_at`. Ne pas lancer `prod` depuis un poste de
développement sauf besoin explicite.

## Permissions base de données

Sur Scaleway Managed PostgreSQL 16 (`docia_analytics`), les schémas et droits du
rôle unique `dbt` et du rôle `metabase` sont gérés par Pulumi dans
`document-ia-infra/stacks/postgres_analytics`.

Les anciens scripts SQL manuels pour l'add-on **Scalingo** (rôles distincts
`dbt_dev` / `dbt_prod`) restent consultables dans [`scripts/sql/`](scripts/sql/)
pendant la période de transition (voir [scripts/sql/README.md](scripts/sql/README.md)).

## Structure

| Chemin | Contenu |
| --- | --- |
| `Dockerfile` | Image durcie multi-stage `python:3.12-slim` (`linux/amd64`, UID `10001`, RO rootfs) |
| `.dockerignore` | Exclusions du contexte Docker (secrets, git, artefacts locaux, docs, tests) |
| `pyproject.toml` / `uv.lock` | Dépendances runtime (`dbt-core`, `dbt-postgres`) et groupes dev/CI (`python-dev`, `dev`) verrouillés via `uv` |
| `.python-version` | Version Python cible (`3.12`) |
| `dbt_project.yml` | Configuration du projet et des couches de modèles |
| `profiles.yml` | Connexions `dev` et `prod`, pilotées par variables d'environnement |
| `packages.yml` / `package-lock.yml` | Packages dbt verrouillés (`dbt_utils`) |
| `models/` | Modèles organisés en `staging` / `core` / `analytics` (voir [models/README.md](models/README.md)) |
| `macros/` | Macros Jinja (`limit_event_store_by_created_at`) |
| `seeds/` | Données de référence versionnées en CSV |
| `snapshots/` | Historisation des tables sources |
| `tests/` | Tests SQL dbt sur mesure |
| `tests_py/` | Tests unitaires Python (`pytest`) pour `scripts/run_dbt.py` |
| `analyses/` | Requêtes exploratoires, compilées mais non matérialisées |
| `scripts/run_dbt.py` | Entrypoint Python durci (préparation `/tmp`, pré-check PG, fraîcheur, build, Loki) |
| `scripts/sql/` | Scripts legacy Scalingo (période de transition) |
| `docs/DOCKER_RUNTIME_AND_CD.md` | Documentation d'architecture runtime Docker, observabilité Loki et pipeline CD |
| `.github/workflows/ci.yml` | CI PR / `main` (Python lint+tests, Postgres 16 + SQLFluff + dbt build, smoke test Docker) |
| `.github/workflows/cd.yml` | CD release / `workflow_dispatch` (validation SemVer, smoke test durci, push Scaleway Registry) |
| `.sqlfluff` | Règles de lint SQL (dialecte postgres, templater dbt) |

## Intégration et déploiement continus

- **CI** ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) : déclenchée sur
  chaque pull request et push sur `main`. Exécute :
  1. `uv sync --frozen --only-group python-dev` → `ruff check scripts/ tests_py/` et `pytest tests_py/`
  2. `uv sync --frozen` + Postgres 16 éphémère : `dbt deps`, `dbt debug`, `sqlfluff lint models/`, seed des schémas `data_*`, `dbt source freshness`, `dbt build --fail-fast`
  3. Build Docker `linux/amd64` + smoke test durci `--read-only` (sans push).
- **CD** ([`.github/workflows/cd.yml`](.github/workflows/cd.yml)) : déclenchée sur
  publication de release GitHub ou `workflow_dispatch` (tag SemVer strict, `:latest`
  interdit). Construit l'image `linux/amd64`, exécute le smoke test durci en lecture
  seule, puis publie `${SCW_REGISTRY_ENDPOINT}/docia-dbt:<tag>`.
