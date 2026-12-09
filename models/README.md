# Organisation des modèles

Trois couches, chacune configurée dans `dbt_project.yml` :

| Dossier      | Matérialisation | Rôle                                                                                                                                            |
| ------------ | --------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `staging/`   | `table`         | Un modèle par table source : import, nettoyage, typage et renommage. Uniquement des opérations techniques, aucune logique métier.                 |
| `core/`      | `table`         | Entités métier de référence : jointures, déduplication et règles de gestion partagées par plusieurs usages.                                       |
| `analytics/` | `table`         | Modèles finaux orientés usage : agrégats et indicateurs consommés par les analyses et les tableaux de bord.                                       |

Exception : `stg_*_event_store` surcharge en `incremental` (`delete+insert` sur
`id`, watermark sur `created_at`). En cible `dev`, la macro
`limit_event_store_by_created_at` restreint en plus aux N derniers mois
(variable `dev_event_store_lookback_months`, défaut 1).

Tous les modèles matérialisés sont créés dans le schéma `DBT_SCHEMA` de
Scaleway Managed PostgreSQL 16 (`docia_analytics`, rôle `dbt`) : `dbt_dev` en
cible `dev`, `dbt_prod` en cible `prod`.

## Modèles actuels

| Modèle | Grain | Sources |
| --- | --- | --- |
| `stg_{prod,staging,sandbox}_organization` | `id` | `data_*.organization` + colonne `env` |
| `stg_{prod,staging,sandbox}_event_store` | `id` | `data_*.event_store` + colonne `env` |
| `core_organizations` | `(env, id)` | Union des trois `stg_*_organization` |
| `core_executions` | `(env, execution_id)` | Union des `stg_*_event_store`, événements Started / Completed / Failed, jointure `core_organizations` |
| `analytics_daily_executions` | `(execution_date, env, workflow_id, organization_id, organization_name, status)` | Agrégat de `core_executions` |

Les sources landing sont déclarées dans `_sources.yml` : `organization` et
`event_store` dans `data_prod`, `data_staging` et `data_sandbox`.

## Tests et qualité

- **Clés composites en couche `core`** : `core_organizations` et `core_executions`
  valident l'unicité sur leurs clés métier composites `(env, id)` et
  `(env, execution_id)` via `dbt_utils.unique_combination_of_columns` (un même
  UUID ou `execution_id` peut légitimement exister dans deux environnements).
- **Intégrité référentielle non bloquante (`relationships`)** : sur les sources
  `data_*.event_store.organization_id`, le test `relationships` vers `organization.id`
  est configuré en `severity: warn`. Un événement orphelin émet un avertissement
  sans bloquer `dbt build --fail-fast`, en cohérence avec le `LEFT JOIN` de
  `core_executions` et la nullabilité de `organization_id` dans `analytics_daily_executions`.
- **Tests unitaires dbt natifs (`unit_tests:`)** : la logique métier de
  `core_organizations`, `core_executions` et `analytics_daily_executions` est
  couverte par des tests unitaires dans `models/core/_core_unit_tests.yml` et
  `models/analytics/_analytics_unit_tests.yml`. Ils s'exécutent automatiquement
  lors de `dbt build` ou isolément (une fois les modèles amont créés via
  `dbt build` ou `dbt run --empty`) :

```bash
dbt test --select test_type:unit
```

## Conventions

- Nommage : `stg_<env>_<entite>` (ex. `stg_prod_organization`), puis un nom métier pour les core et analytics (`core_organizations`, `analytics_daily_executions`).
- Colonne `env` (`prod` / `staging` / `sandbox`) dès le staging, car les couches core et analytics consolident les trois environnements.
- Les sources sont déclarées dans `models/staging/_sources.yml` et référencées avec `{{ source(...) }}` uniquement depuis le staging.
- Partout ailleurs, on référence les modèles avec `{{ ref(...) }}`.
- Chaque modèle a une entrée dans le fichier `_<dossier>_models.yml` du dossier, avec au minimum une description et un test d'unicité + non-nullité sur la clé primaire.
