# Gold WeatherAPI : couche de lecture des tableaux de bord

Trois agrégats et trois vues, dérivés du dernier build Gold achevé et lus par le
projet Power BI ([powerbi/README.md](../powerbi/README.md)). Code :
[gold_dashboard.py](../databricks/notebooks/gold_dashboard.py) ; schémas et clés :
fin de [gold_contract.py](../databricks/notebooks/gold_contract.py). Cette couche a
sa propre version, `DASHBOARD_VERSION`, et ne modifie jamais les dix tables Gold.

## Publication

`gold_build` appelle `run_gold_dashboard` après le build et l'enregistrement Unity
Catalog. La fonction :

1. lit les tables Gold aux **versions du manifeste**, jamais l'état courant ;
2. recalcule les trois agrégats, puis n'écrit par MERGE que les lignes changées ;
   les sommes sont arrondies à 6 décimales pour qu'un groupe inchangé soit identique
   d'un jour à l'autre ;
3. vérifie qu'aucune heure ni aucun score n'est perdu ou ajouté ;
4. remplace les vues, puis écrit `_control/dashboard_builds`.

Une relance sans nouveau build Gold n'écrit rien. `force=True` republie tout. Les
vues sont remplacées une par une : ce n'est pas une transaction. Une vue ou une table
étrangère portant le même nom provoque un refus. Un agrégat enregistré sur une
racine Gold précédente est déplacé, comme les dix tables, sans supprimer de fichier.

## Agrégats

| Table | Clé | Contenu |
| --- | --- | --- |
| `agg_city_daily` | ville, date locale | Min, max, moyenne des températures ; humidité, vent, rafales, pluie relevée ; lever et coucher du soleil ; heures attendues (23, 24 ou 25), observées et en anomalie |
| `agg_forecast_skill` | ville, date locale visée, heure locale, tranche d'échéance de 6 h | Nombre de scores, sommes des erreurs, des erreurs absolues et des carrés |
| `agg_rain_skill` | ville, date locale visée, tranche d'échéance, dizaine de probabilité | Nombre de prévisions, nombre d'heures de pluie, sommes des probabilités et des scores de Brier |

- `lead_bucket_h` est la borne haute de la tranche : 6 couvre ]0, 6] h.
- Les scores sont **additifs** : MAE = `sum_absolute_error_c / n`, biais =
  `sum_error_c / n`, RMSE = racine de `sum_squared_error_c2 / n`, Brier =
  `sum_brier / n`. Ne jamais moyenner des MAE déjà calculées.
- Il a plu quand l'observation de l'heure visée indique plus de 0 mm.
- Les heures d'un incident (`is_anomaly`) sont comptées mais n'entrent dans aucune
  statistique.
- La pluie est une somme de relevés horaires, pas un cumul de pluviomètre. Les
  extrêmes sont ceux des heures observées.
- Un jour sans observation reste visible, avec des valeurs vides.

## Vues

| Vue | Une ligne par | Particularité |
| --- | --- | --- |
| `v_current_weather` | ville | Dernière observation publiée, son âge, `is_stale` au-delà de 26 h |
| `v_latest_forecast_hourly` | ville et heure à venir | Dernière émission connue pour cette heure |
| `v_latest_forecast_daily` | ville et date locale à venir | Dernière émission connue pour ce jour |

L'horloge est celle de la consultation ; les données sont celles du dernier build,
donc jusqu'à 24 h plus anciennes. Les vues épinglent les versions Delta du build
(`VERSION AS OF`) : un `VACUUM` qui supprimerait ces versions les casserait jusqu'au
build suivant. Elles donnent aussi les heures locales et le libellé de la condition.
