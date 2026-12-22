# Contrat Gold WeatherAPI : dimensions et faits

Version du traitement : `GOLD_VERSION = "2.2.0"`. Schémas exécutables, nullabilité,
clés et relations : [gold_contract.py](../databricks/notebooks/gold_contract.py).

La version 2.0.0 ajoute le chargement incrémental par MERGE, `dim_city` en SCD 2
(clé de substitution `city_sk` reportée dans chaque fait) et `dim_condition` en
SCD 1. La version 2.1.0 corrige la SCD 2 : seules les modifications revues du
registre ouvrent une version de ville (voir « Dimensions et suivi des collectes »).
La version 2.2.0 rattache chaque observation au créneau horaire qui la contient,
et non plus à l'heure la plus proche (voir « Observation canonique »), marque les
incidents du fournisseur (`is_anomaly`) et range le code 1036 dans `fog`. Elle écrit
dans une nouvelle racine, `gold/weatherapi_v2_2` : les racines 1.0.0
`gold/weatherapi`, 2.0.0 `gold/weatherapi_v2` et 2.1.0 `gold/weatherapi_v2_1`
restent sur le stockage et ne sont plus alimentées.

Ce contrat implémente l'étape 4 du modèle WeatherAPI v4 : quatre dimensions et six
faits. `agg_city_daily`, les autres agrégats et les vues du dashboard ont leur propre
contrat ([gold-dashboard.md](gold-dashboard.md)) ; `features_city_hourly` appartient à une étape suivante. Il utilise Silver v2 sans modifier ses règles ni ses snapshots.

Le document v4 renvoie à une v3 non présente dans le dépôt pour plusieurs détails.
Les choix complémentaires ci-dessous sont donc explicités ; ils ne sont pas
présentés comme une transcription de règles v3 qui auraient été vérifiées.

## Source et identité

- Lire uniquement les ingestions Silver dont la publication est `complete`, y
  compris les statuts `partial`, `empty` et `rejected`. Une ingestion partielle
  peut fournir des données valides pour certaines villes.
- Figer les identifiants de publication et les versions Delta des tables Silver
  avant le calcul. Ne pas lire les fichiers Parquet directement.
- Les identifiants de ville proviennent du registre Silver. Un libellé de requête
  ou le nom renvoyé par l'API n'est jamais une clé.
- `issued_at_utc` est l'instant de collecte Silver, pas l'instant d'exécution du job.
- Les instants sont des timestamps UTC. Les dates et heures locales utilisent le
  fuseau IANA de la ville ; `local_hour` vaut de 0 à 23 et ne constitue pas une clé.
- Les champs météo gardent leurs noms et unités Silver : degrés Celsius, km/h,
  kilomètres, millibars, millimètres et centimètres ; probabilités en DOUBLE,
  exprimées entre 0 et 100.

## Tables et clés

| Table | Clé | Rôle |
| --- | --- | --- |
| `dim_city` | `city_sk` | Versions SCD 2 des villes ; `(city_id, valid_from_utc)` est aussi unique |
| `dim_date` | `date` | Calendrier des dates référencées par les faits et les collectes |
| `dim_condition` | `condition_code, is_day` | Condition, libellé représentatif et catégorie |
| `dim_collection` | `ingestion_id` | Origine, instant, statut et compteurs de la publication Silver |
| `fact_collection_city` | `ingestion_id, city_id` | État et compteurs de qualité de chaque ville à chaque collecte |
| `fact_observation_hourly` | `city_id, hour_utc` | Une observation canonique par heure UTC et par ville |
| `fact_forecast_hourly` | `city_id, target_hour_utc, issued_at_utc` | Toutes les émissions horaires strictement futures |
| `fact_forecast_hourly_error` | `city_id, target_hour_utc, issued_at_utc` | Erreur de température quand une observation canonique existe |
| `fact_forecast_daily` | `city_id, target_local_date, issued_at_utc` | Prévisions quotidiennes officielles WeatherAPI |
| `fact_forecast_daily_error` | `city_id, target_local_date, issued_at_utc` | Comparaison aux températures horaires échantillonnées d'une journée complète |

Les clés des faits restent naturelles et contrôlées lors de la construction ; chaque
fait porte en plus `city_id` et `city_sk`. Les relations sont décrites par
`GOLD_FOREIGN_KEYS` et vérifiées avant la publication Gold ; leur présence dans le
contrat ne prétend pas que Delta impose des clés étrangères.

## Stratégie de chargement

`mode=full` recalcule toutes les tables et les remplace (`overwrite`) : c'est la
référence. `mode=incremental` applique les stratégies suivantes aux seules
nouvelles ingestions ; le résultat doit être identique au recalcul complet.

| Table | Incrémental | Détail |
| --- | --- | --- |
| `dim_city` | SCD 2 | Historique recalculé depuis le registre et les instants de collecte, puis MERGE sur `city_sk` |
| `dim_date` | Insertion seule | Dates manquantes de l'intervalle continu |
| `dim_condition` | SCD 1 | Compteurs `_control/condition_label_counts`, mise à jour des libellés modifiés |
| `dim_collection` | Insertion seule | Clé absente insérée, jamais mise à jour |
| `fact_collection_city` | Insertion seule | Lignes des nouvelles ingestions |
| `fact_forecast_hourly` | Insertion seule | Émissions des nouvelles ingestions |
| `fact_forecast_daily` | Insertion seule | Émissions des nouvelles ingestions |
| `fact_observation_hourly` | Upsert dans la fenêtre | Une observation tardive plus proche de l'heure remplace la canonique |
| `fact_forecast_hourly_error` | Upsert dans la fenêtre | Apparaît avec la vérité, suit la canonique, supprimée si la vérité disparaît |
| `fact_forecast_daily_error` | Upsert dans la fenêtre | Jours locaux qui coupent la fenêtre |

**Fenêtre affectée.** Par ville, à partir des seules nouvelles ingestions :
`[min(collected_at_utc) - 1 jour, max(collected_at_utc) + 3 jours]`. Les prévisions
horaires vont jusqu'à T+72 h, les quotidiennes de J-1 à J+2 et les observations sont
proches de T. La fenêtre est élargie, si nécessaire, à toute heure d'observation,
toute cible horaire et tout jour local quotidien portés par ces ingestions. Les
heures canoniques de la fenêtre sont recalculées depuis les observations Silver de
**toutes** les ingestions consommées dont `observed_at_utc` tombe dans la fenêtre
élargie d'une heure. Les erreurs horaires sont recalculées pour les prévisions Gold
dont la cible est dans la fenêtre ; les erreurs quotidiennes pour les dates locales
qui coupent la fenêtre, avec la complétude du jour lue dans
`fact_observation_hourly`. Une ingestion ancienne arrivée en retard agrandit la
fenêtre jusqu'à elle : le résultat reste exact, le coût augmente.

**Upsert des trois tables fenêtrées.** Un seul `MERGE` par table : mise à jour des
lignes modifiées (comparaison null-safe de toutes les colonnes), insertion des clés
nouvelles et `WHEN NOT MATCHED BY SOURCE` restreint à la fenêtre (ville et
intervalle) pour supprimer une ligne dont la vérité a disparu. Ce choix évite le
couple suppression puis insertion : un seul commit Delta par table, sans réécrire
les lignes inchangées, et aucune suppression hors fenêtre.

Les insertions seules (`WHEN NOT MATCHED THEN INSERT`) ne réécrivent jamais une
ligne existante. Une ingestion sans nouvelle ligne météo ne modifie aucune table
fenêtrée. Une exécution sans nouvelle ingestion n'écrit rien.

## Dimensions et suivi des collectes

`dim_city` est une **SCD 2**. Attributs suivis : `city_name`, `country_name`,
`latitude`, `longitude`, `timezone`, `is_active`. **Tous viennent du registre
revu**, jamais d'une collecte. `latitude` et `longitude` sont le point de
référence de la ville : les coordonnées que le collecteur Bronze envoie à
WeatherAPI (`GOLD_CITY_REFERENCE_COORDINATES`, à garder identiques à
`CITY_QUERIES` dans `functions/shared/config.py` ; un test le vérifie). Une
modification revue (nom, pays, fuseau, activité ou point de référence) s'ajoute à
`GOLD_CITY_REGISTRY_CHANGES` avec son instant d'effet (vide en 2.1.0) : c'est la
seule source de nouvelles versions.

**Pourquoi la 2.1.0.** En 2.0.0, les coordonnées renvoyées par WeatherAPI à chaque
collecte ouvraient une version dès qu'elles changeaient. Or le fournisseur répond
depuis quelques points voisins qui alternent d'une collecte à l'autre : sur Silver
v2 complet (7 230 publications, mesure du 16 novembre 2026), 6 couples distincts
pour Paris (latitude 48.817 à 48.883), 9 pour Bruxelles et 17 pour Londres. Chaque
aller-retour créait une version : 826 lignes au 16 novembre, puis 1 616 en
production en décembre, et des `city_sk` sans signification dans les faits. Les
tests ne l'ont pas montré car les deux captures réelles des fixtures portent
exactement les mêmes coordonnées (Paris 48.8667/2.3333, Bruxelles 50.8333/4.3333) ;
un test reproduit désormais cette alternance. Les coordonnées du fournisseur
décrivent la réponse, pas la ville : elles restent par collecte dans Silver et
dans le contrôle Gold `_control/city_locations`, arrondies à 4 décimales.

Pour chaque ville et chaque instant de collecte, le tuple suivi est celui du
registre en vigueur à cet instant. Une version commence au `collected_at_utc` de la
première collecte à partir de l'instant d'effet d'une modification ;
`valid_to_utc` vaut le début de la version suivante (exclu) et reste NULL pour la
version courante (`is_current = true`, une seule par ville). La première version
de chaque ville commence à l'origine fixe `1970-01-01T00:00:00Z` : les collectes
antérieures à la première ligne valide, comme les rejets géographiques de Londres,
résolvent ainsi une version. Sans modification du registre, chaque ville a une
seule version et `dim_city` compte trois lignes.

`city_sk = substring(sha2(city_id || '|' || valid_from_utc ISO µs UTC, 256), 1, 16)` :
déterministe, jamais aléatoire ni dérivé de l'heure du job. L'historique est calculé
depuis le registre et les instants de collecte (`dim_collection` et
`_control/city_locations`) ; il ne dépend donc pas de l'ordre d'arrivée. Chaque fait reçoit la version valide à
l'instant de sa collecte : `collected_at_utc` de l'observation, `issued_at_utc` des
prévisions et de leurs erreurs, `dim_collection.collected_at_utc` pour
`fact_collection_city` (dont `city_sk` reste NULL si cet instant est inconnu).

Si une collecte tardive ou une modification du registre change une version qui
commence avant la dernière collecte déjà consommée, des faits insérés auraient une
autre `city_sk` : le build bascule alors automatiquement en recalcul complet.

`first_collected_at_utc` mesure la première collecte avec une ligne valide dans au
moins une table météo, pas la première requête adressée à l'API ; il est identique
sur toutes les versions d'une ville. Ainsi Londres n'acquiert pas artificiellement
un historique valide en janvier à partir de réponses géographiquement rejetées.

`dim_date.day_of_week` suit ISO : lundi = 1, dimanche = 7 ; les libellés du calendrier
sont en français. Les dates locales cibles et observées sont couvertes, en plus
des dates UTC de collecte. Le calendrier est continu entre la première et la
dernière date ; en incrémental, seules les dates absentes sont insérées.

`dim_condition` est une **SCD 1**. Elle inclut les couples présents dans les observations, les prévisions
horaires et les prévisions quotidiennes (ces dernières avec `is_day = true`). Un
couple quotidien est ajouté même s'il est absent des prévisions horaires de la
période sélectionnée. Le libellé le plus fréquent est retenu, avec départage
lexical (un libellé NULL en dernier). Les effectifs `(condition_code, is_day, label, n)`
sont conservés dans `_control/condition_label_counts` : chaque lot y ajoute les
effectifs de ses nouvelles ingestions (valeur absolue recalculée depuis le build
précédent, donc rejouable) et seules les lignes dont le libellé change sont mises à
jour ; `label_fr` reflète les libellés français fournis par la source, sans
traduction automatique. Il reste nullable si aucun libellé n'est disponible. Un
code non répertorié reçoit la catégorie `unknown` et `is_precipitation = NULL`.
Une condition absente reste absente : pas de code météo inventé pour combler un NULL.

`dim_collection` conserve toutes les publications achevées. `cities_requested` et
`cities_successful` sont des nombres de villes, pas des listes d'identifiants ; les
libellés du résumé sont résolus avec le registre pour construire le fait par ville.
Un instant de collecte absent reste nullable et n'est pas remplacé par l'heure du job.

`fact_collection_city` distingue :

- `collected` : présence d'une requête, d'une réponse ou de lignes météo, sans
  échec explicite de collecte ni rejet géographique ;
- `collection_failed` : échec explicite de collecte dans le résumé ou la quarantaine ;
- `location_rejected` : réponse reçue mais identité géographique refusée ;
- `not_requested` : ville du référentiel absente des requêtes de cette collecte.

Le statut `collected` ne garantit pas qu'une ligne météo a passé les contrôles :
une réponse reçue avec toutes ses lignes invalides garde ce statut, avec compteurs
de lignes valides à zéro. La qualité et la disponibilité des mesures se lisent
dans ces compteurs et dans les rejets, séparément du succès de collecte.

Les compteurs `observation_valid`, `forecast_hourly_valid` et `forecast_daily_valid`
sont des nombres de lignes valides. `forecast_hourly_expected` utilise les créneaux
attendus des jours effectivement reçus, via `horizons.<city>.daily_coverage` ; il
ne multiplie pas aveuglément `requested_horizon_days` par 24. L'ancien format peut
annoncer sept jours demandés tout en n'en contenant que trois. `rejected_rows`
compte les lignes rejetées des tables météo dans `city_tables` ; `nulled_metrics`
compte les rejets de champ de la quarantaine. Un échec d'enveloppe n'est pas
comptabilisé comme une ligne météo fictive.

## Observation canonique et conditions facultatives

L'heure canonique est le créneau horaire qui contient l'observation :
`date_trunc('hour', observed_at_utc)`. Une observation de 10 h 45 appartient au
créneau de 10 h. Les observations candidates d'une même ville et d'un même créneau
sont départagées par instant observé décroissant, puis instant de collecte
décroissant, identifiant d'ingestion et empreinte de source dans l'ordre lexical :
la dernière valeur connue du créneau l'emporte. `distance_to_hour_min` est le
nombre de minutes entre le début du créneau et l'instant observé (0 à 59,99).

**Pourquoi la 2.2.0.** Jusqu'en 2.1.0, l'heure canonique arrondissait à l'heure la
plus proche (`observed_at_utc + 30 min`). Or la valeur « courante » de WeatherAPI
est celle du créneau qui contient `last_updated` : sur le Silver v2, elle égale le
créneau horaire de la même réponse dans 95,9 % des observations de hh:45 et
84,4 % de celles de hh:00. L'arrondi rattachait donc les observations de hh:45
(88 % du total) à l'heure suivante, et chaque erreur horaire comparait la
prévision de H à la valeur de H-1. Avec le créneau, la MAE des prévisions à 0–6 h
passe de 1,02 à 0,75 °C, et à 24–48 h de 1,28 à 1,09 °C
([eda/silver-timing-2026-12-20.txt](eda/silver-timing-2026-12-20.txt), T4).

Un créneau sans valeur reste vide : quand une collecte renvoie hh:00 et la
suivante hh:45, les deux décrivent le même créneau et le suivant n'a pas
d'observation. C'était fréquent de janvier à mai 2026 (un quart des observations à
hh:00), rare depuis juin.

La date et l'heure locales sont celles de **l'heure canonique**, pas celles de
l'instant brut ; une observation à 23 h 45 reste sur son jour. Les répétitions d'heure locale au changement d'heure gardent deux clés
UTC distinctes.

**Incidents du fournisseur.** `GOLD_PROVIDER_ANOMALIES` est un registre revu :
ville, intervalle de collecte UTC, raison. Les réponses collectées dans l'intervalle
gardent leurs lignes et leurs valeurs, avec `is_anomaly = true` dans
`fact_observation_hourly`. Une erreur (`fact_forecast_hourly_error`,
`fact_forecast_daily_error`) est marquée si sa prévision ou son observation l'est.
`fact_forecast_hourly` et `fact_forecast_daily` ne portent pas la colonne. Seul
incident recensé : Paris et Bruxelles, collectes du 17 août 2026 de 06:00 à 16:00
UTC, températures proches de 0 °C. Après une modification du registre, lancer
`mode=full` ; sinon le recalcul complet du dimanche l'applique.

Une relation de condition n'est résolue que si son code est disponible et son
couple jour/nuit est défini. En quotidien, `is_day` reste `true` même quand le code
facultatif est absent. Les valeurs météo manquantes ne sont pas remplacées par zéro.

## Prévisions et erreurs

Le fait horaire conserve uniquement `lead_time_hours > 0`. Il garde toutes les
émissions d'une même cible : choisir la dernière prévision appartient aux futures
vues du dashboard. Une nouvelle collecte ne remplace pas les anciennes émissions.

La prévision quotidienne conserve `lead_days` de -1 à 2 inclus. `is_day = true`
permet sa relation avec la dimension de condition. Les textes et instants de lever
et coucher du soleil restent nullable. La contrainte de délai quotidien ne devient
pas une règle d'exclusion des 115 lignes historiques à -1.

L'erreur horaire associe une émission future à l'observation canonique de sa ville
et de son heure cible. Elle garde les identifiants des deux collectes et l'instant
réellement observé. Le signe est **prévision moins observation** :

```text
temperature_error_c          = forecast_temperature_c - observed_temperature_c
absolute_temperature_error_c = abs(temperature_error_c)
squared_temperature_error_c  = temperature_error_c * temperature_error_c
```

Une prévision sans observation reste dans le fait de prévision et n'a pas encore
de ligne d'erreur. L'arrivée tardive de son observation peut donc produire une
nouvelle erreur lors d'une exécution ultérieure.

L'erreur quotidienne ne prend que `lead_days >= 0`. Sa vérité est calculée sur les
températures des observations canoniques horaires d'une date locale. Elle n'est
publiée que si tous les créneaux UTC attendus de cette journée sont représentés :
23, 24 ou 25, selon le fuseau et le changement d'heure. Un compte de 24 heures
locales distinctes ne convient pas aux journées de changement d'heure.

**Les minima et maxima observés sont ceux d'échantillons horaires.** Ils ne sont
pas des extrema continus mesurés sur la journée ; même avec couverture complète,
un pic entre deux observations peut manquer. Les colonnes
`observed_temperature_min_c`, `observed_temperature_max_c` et
`observed_temperature_avg_c` portent cette définition. La moyenne additionne les
températures triées : le résultat ne dépend pas du partitionnement, condition de
l'égalité exacte entre recalcul complet et lots incrémentaux. Les erreurs correspondantes
gardent le signe prévision moins observation. Une température quotidienne prévue
absente produit une erreur nulle, sans supprimer les autres comparaisons disponibles.

## Contrôles et reproductibilité

- Clés non nulles et uniques, types et colonnes conformes au contrat.
- Relations résolues pour les références présentes.
- `dim_city` : toutes les villes du registre, une seule version courante par ville,
  validités contiguës sans chevauchement depuis l'origine, `city_sk` conforme à sa
  formule ; chaque `city_sk` d'un fait désigne la version de sa ville valide à
  l'instant de collecte.
- Statuts de collecte connus ; compteurs non négatifs.
- Délai horaire strictement positif ; délai quotidien entre -1 et 2 ; délai
  quotidien d'erreur non négatif.
- Couverture des observations calculée sur une période explicitement définie,
  par ville, sans créer d'observations pour remplir les trous.
- `temperature_min_c ≤ temperature_avg_c ≤ temperature_max_c` constitue une alerte
  quotidienne ; ce contrôle ne modifie pas les températures reçues.
- Un même ensemble figé de publications Silver doit produire le même contenu Gold,
  qu'il soit calculé en une fois ou admis par plusieurs lots incrémentaux.

Les périodes explicites de rattrapage sélectionnent des **collectes UTC**. Leurs
effets peuvent viser des heures ou jours locaux extérieurs à cette période : la
fenêtre affectée ci-dessus les couvre. La publication atomique des sorties est
documentée dans le guide d'exploitation Gold.

## Stockage Delta

Les tables sont externes et leurs fichiers restent sous la racine Gold choisie.
Les tables de contrôle `_control/city_locations` et `_control/condition_label_counts`
sont épinglées par le manifeste comme les dix tables et ne sont pas enregistrées
dans Unity Catalog.
Le writer configure le clustering Delta avec les colonnes de `GOLD_CLUSTER_COLUMNS` :
ville et heure/date pour les faits météo, et clés adaptées pour les dimensions.
Les deletion vectors sont désactivés. Le clustering ne remplace pas les contrôles
de clés et n'ajoute pas de colonnes de partitionnement au contrat. La commande
`ALTER TABLE ... CLUSTER BY` enregistre cette configuration ; elle ne constitue
pas une réorganisation des fichiers déjà écrits. Ce traitement ne lance pas
d'opération `OPTIMIZE` supplémentaire.

`fact_forecast_daily` porte aussi la contrainte Delta persistée
`lead_days_range CHECK (lead_days BETWEEN -1 AND 2)`. Son éventuel commit de
métadonnées est inclus dans la version épinglée par le manifeste Gold. Les noms
et types d'une table déjà écrite doivent correspondre au contrat : une réécriture
n'active pas `overwriteSchema` pour masquer une évolution de schéma. Une évolution
de version se prépare dans une nouvelle racine de sortie.
