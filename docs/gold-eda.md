# Gold WeatherAPI : analyse exploratoire et tableaux de bord

Analyse du Gold publié, préalable à la consommation BI. Elle établit ce que les
données permettent de montrer, leurs limites, et en déduit quatre tableaux de bord.

- **Source** : dernier build Gold achevé, versions Delta épinglées par son
  manifeste. Au 18 décembre 2026, c'est le build 4 de la racine 2.0.0
  (`gold/weatherapi_v2`, incrémental de 02:04 UTC). Depuis le 19 décembre, le job
  écrit la racine 2.1.0 (`gold/weatherapi_v2_1`) et le script la lit en priorité.
  Les faits météo sont identiques entre 2.0.0 et 2.1.0 ; seules les versions de
  `dim_city` diffèrent (voir « Vérification de Gold 2.1.0 » ci-dessous).
- **Outil** : [gold_eda.py](../.github/profile/gold_eda.py), lancé par le workflow en
  lecture seule [eda-gold.yml](../.github/workflows/eda-gold.yml) (delta-rs 1.7.0
  et DuckDB). Il n'imprime que des agrégats : ni chemin, ni clé, ni identifiant de
  collecte ou de blob.
- **Résultats bruts** : [eda/gold-eda-2026-12-18.txt](eda/gold-eda-2026-12-18.txt).
  Les références entre crochets, comme [E4], renvoient aux requêtes de ce fichier.

## Vérification de Gold 2.1.0

Contrôle en lecture seule du 20 décembre 2026, par
`gold_verify_v2_1.py`, remplacé depuis par
[gold_verify_v2_2.py](../.github/profile/gold_verify_v2_2.py) (même workflow) :
**PASS, aucun contrôle en échec**. Détail :
[eda/gold-verify-2.1.0-2026-12-20.txt](eda/gold-verify-2.1.0-2026-12-20.txt).

- **Builds** : deux builds complets, le 19/12 à 02:05 UTC (premier build de la
  racine) et le 20/12 à 02:07 UTC (reconstruction hebdomadaire du dimanche). Le
  chemin incrémental de la 2.1.0 n'a donc pas encore tourné en production ; son
  premier passage est prévu lundi 21/12 à 02:00 UTC.
- **`dim_city`** : 3 lignes (contre 752, 467 et 479 versions en 2.0.0), coordonnées
  de référence, validité depuis 1970, `city_sk` conforme à la formule du contrat.
- **Faits** : chaque ligne porte la clé de sa ville, 3 clés distinctes au total ;
  clés uniques, aucune clé étrangère orpheline.
- **Non-régression** : sur les collectes communes, toutes les tables de faits et
  `dim_collection` sont identiques à la racine 2.0.0 gelée, `city_sk` mis à part
  (par exemple 1 029 335 prévisions horaires et 1 008 618 erreurs horaires).
  `dim_condition` est inchangée, `dim_date` est un sur-ensemble.
- **Fraîcheur** : dernière observation le 20/12 à 02:00 UTC, 24 collectes par jour.

## 1. Ce que contient le Gold

| Table | Lignes | Période |
| --- | ---: | --- |
| `dim_collection` | 7 998 | 19/01/2026 15:40 → 18/12/2026 02:00 UTC |
| `fact_collection_city` | 23 994 | 3 villes × collectes |
| `fact_observation_hourly` | 17 183 | 19/01/2026 → 18/12/2026 |
| `fact_forecast_hourly` | 1 029 335 | cibles jusqu'au 20/12/2026 |
| `fact_forecast_hourly_error` | 1 012 747 | 98,9 % des prévisions dont la cible est passée [E3] |
| `fact_forecast_daily` | 52 071 | délais -1 à 2 jours |
| `fact_forecast_daily_error` | 47 892 | 92,6 % des prévisions éligibles [F5] |
| `dim_city` | 1 698 versions en 2.0.0 | 3 villes ; 3 lignes en 2.1.0 (vérifié) |

Les 1 698 versions de `dim_city` sont le défaut corrigé par la 2.1.0 (alternance
des coordonnées renvoyées par le fournisseur). **Un tableau de bord doit lire la
racine 2.1.0**, sinon tout filtre ou toute jointure sur `city_sk` est faux.

## 2. Collectes et couverture

- **Cadence horaire stable** depuis février : 24 collectes par jour en médiane,
  intervalle médian et p95 de 60 min. Le plus long trou est de 3,3 h, le
  19 janvier, au démarrage [B3, B5]. Aucune heure UTC n'est sous-représentée [B6].
- **Paris et Bruxelles** : couverture horaire des observations de 99,0 % et 98,4 %
  sur 11 mois [C1]. Depuis mars, seul le 30 mai est incomplet ; janvier et février
  sont partiels (en février, 13 jours complets à Paris, 12 à Bruxelles) [C2]. Le plus long trou
  d'observation est de 6 h (22–23 février, les deux villes) [C3].
- **Londres** : données valides seulement **depuis le 19 octobre 2026**. Avant cette
  date, la requête `Londres` se résolvait en Argentine et les réponses sont
  rejetées (`location_rejected`) [B7]. Couverture de 100 % depuis.
- **Statut des publications** : `partial` jusqu'au 19 octobre, à cause de Londres,
  puis `success`. Le statut d'une publication ne mesure donc pas la santé d'une
  ville : il faut lire `fact_collection_city` [B1, B7].
- **Complétude des réponses** : 99,9 % des créneaux horaires prévus attendus sont
  présents [B8]. Les lignes rejetées se concentrent en mars (199), mai (5) et
  octobre (88) ; les chemins inconnus (160) datent tous de janvier (format
  historique) [B9].
- L'observation canonique est prise 15 min après l'heure (p50 et p90), avec un
  maximum de 30 min [C4].

## 3. Météo observée

Profils mensuels [D2], cycle diurne [D3], journées remarquables [H9] :

| | Paris | Bruxelles | Londres (oct.–déc.) |
| --- | --- | --- | --- |
| Température moyenne | 15,7 °C | 13,4 °C | 8,8 °C |
| Extrêmes horaires | -1,5 / 40,3 °C (24/06) | -3,6 / 38,7 °C (14/08) | 0,8 / 16,2 °C |
| Jours ≥ 30 °C | 54 (dont 19 en juillet) | 25 | 0 |
| Jours de gel (min < 0 °C) | 4 | 9 (+1 artefact le 17 août) | 0 |
| Amplitude journalière moyenne | 9,5 °C | 8,9 °C | 4,7 °C |
| Jours avec précipitation ≥ 1 mm (échantillonnée) | 81 / 315 | 100 / 311 | 23 / 59 |

- **Saisonnalité marquée** : moyenne mensuelle de 6,5 °C (décembre) à 24,5 °C
  (juillet) à Paris. Juillet est très sec : 3,4 mm échantillonnés à Paris et
  4,4 mm à Bruxelles.
- **Cycle diurne** : le maximum moyen arrive vers 17 h locale et le minimum vers
  7 h, l'humidité suit l'inverse [D3].
- **Paris et Bruxelles sont très corrélées** (r = 0,96 sur 7 804 heures communes),
  Bruxelles étant en moyenne 2,4 °C plus fraîche [D8]. Une vue comparative
  apporte peu entre ces deux villes ; l'écart de niveau est plus parlant.
- **Conditions** : nuageux 38 %, dégagé 35–38 %, pluie 18–22 % à Paris et
  Bruxelles ; Londres est plus couverte (48 %) [D4, D5].
- **Vent** : sud-ouest dominant à Bruxelles (17 km/h en moyenne dans ce secteur),
  sud-ouest et nord-est à parts égales à Paris. Rafales maximales de 92 km/h à
  Bruxelles et 84 km/h à Paris, en octobre [D2, D9].
- **Métriques disponibles** : température, ressenti, humidité, pression, vent,
  rafales, direction, précipitation, nébulosité, UV, visibilité. Les dérivées
  (point de rosée, wet-bulb, indice de chaleur) n'existent que dans les
  prévisions. La visibilité plafonne à 10 km chez le fournisseur [D1].

## 4. Qualité des prévisions

### Température horaire

| Échéance | MAE | Biais | RMSE | \|erreur\| ≤ 1 °C |
| --- | ---: | ---: | ---: | ---: |
| 0–6 h | 1,02 °C | -0,07 | 1,54 | 63 % |
| 6–12 h | 1,11 °C | -0,08 | 1,81 | 61 % |
| 12–24 h | 1,17 °C | -0,09 | 1,89 | 59 % |
| 24–48 h | 1,28 °C | -0,12 | 2,02 | 55 % |
| 48–72 h | 1,47 °C | -0,20 | 2,24 | 49 % |

[E4, E8] L'erreur croît lentement (0,98 °C à 1 h, 1,53 °C vers 60 h).

- **La saison pèse plus que l'échéance** : à 12–24 h, la MAE vaut 1,5 à 1,9 °C en
  été et 0,5 à 0,7 °C en novembre–décembre [E6]. Une comparaison doit donc se
  faire à période égale.
- **Les villes ne se comparent que sur une période commune.** Sur l'ensemble de
  l'historique, Londres paraît deux fois plus précise, mais elle n'a que des mois
  d'hiver. Depuis le 19 octobre, la MAE à 0–6 h vaut 0,52 °C (Londres), 0,52 °C
  (Bruxelles) et 0,65 °C (Paris) [H7].
- **Révision des prévisions** : entre l'émission à 48–72 h et celle à 0–6 h, une même
  cible change en moyenne de 0,85 °C à Paris et Bruxelles (p90 de 1,8 °C) [H8].
  Chaque heure cible reçoit 58 émissions en moyenne [E2] : les vues « dernière
  prévision » sont indispensables.

### Les observations sont rattachées à l'heure suivante

La prévision pour l'heure H est plus proche de l'observation rattachée à H+1 que
de celle rattachée à H. À 0–6 h, la MAE passe de 1,02 °C à **0,77 °C** avec ce
décalage d'une heure ; elle remonte à 1,16 °C avec deux heures [H5]. Le meilleur
décalage est +1 h pour les trois villes, **en hiver comme en été** [H13] : ce n'est
donc pas une erreur de fuseau ou de changement d'heure.

**Cause : la règle d'heure canonique du Gold, pas le fournisseur.** Une sonde
sur le Silver v2 ([silver_timing_probe.py](../.github/profile/silver_timing_probe.py),
résultats dans [eda/silver-timing-2026-12-20.txt](eda/silver-timing-2026-12-20.txt))
l'établit :

- 88 % des observations (15 329 sur 17 500) portent un instant à hh:45, 15 minutes
  avant la collecte [T0].
- La valeur « courante » d'une réponse est égale à la valeur du créneau horaire
  qui **contient** cet instant (créneau `hh:00`) dans 87,2 % des cas, avec une MAE
  de 0,13 °C ; elle n'égale le créneau suivant que dans 17,4 % des cas [T1].
- Les prévisions sont cohérentes entre elles sans décalage : la prévision à 1–6 h
  d'un créneau diffère de sa dernière valeur de 0,23 °C seulement [T2].
- Or le Gold arrondit l'instant à l'heure la plus proche
  (`date_trunc('hour', observed_at_utc + 30 min)`, `gold_dimensions.py` et
  [gold-contract.md](gold-contract.md)) : une observation de 10:45 est rattachée
  à 11:00 alors qu'elle décrit le créneau 10:00. La dernière valeur du créneau H
  correspond donc mieux à l'observation canonique H+1 (MAE 0,69 °C) qu'à H
  (0,98 °C) [T3].

`fact_forecast_hourly_error` compare ainsi la prévision de H à l'état de H-1. Ce
décalage produit le biais diurne observé : prévision trop chaude en matinée
(+0,9 °C vers 11 h) et trop froide en soirée (-1,1 °C vers 21 h), maximal en été
quand la température varie le plus vite [E7, H6]. Il décale aussi le profil
horaire des observations et, d'une heure, les bornes des journées observées.

Conséquence : l'erreur à courte échéance est surestimée. Avec l'alignement, la MAE
à 0–6 h baisse d'un quart toutes villes confondues (1,02 → 0,77 °C), de 13 à 28 %
à Paris et Bruxelles selon la saison, et de moitié à Londres (0,50 → 0,25 °C)
[H13]. La correction relève du contrat Gold (§ 7) et doit précéder tout indicateur
de précision.

### Pluie

- **Probabilité de pluie sous-estimée en zone intermédiaire** : à 40–59 % annoncés,
  il pleut à l'heure cible dans 78 % des cas ; à 20–39 %, dans 40 % des cas.
  À 0 %, il pleut encore 11 % du temps [E10]. Le constat est le même pour les trois
  villes [H12]. La vérité utilisée (`precipitation_mm > 0` de l'observation)
  porte elle aussi le décalage d'une heure de l'heure canonique.
- Score de Brier : 0,11 à 0–6 h et 0,16 à 48–72 h, soit un gain de 41 % puis de
  20 % sur la climatologie [E11].
- Le drapeau quotidien `will_it_rain` est fiable dans un sens : 99 % des jours
  annoncés pluvieux le sont. En revanche, 46 % des jours annoncés secs ont tout de
  même une précipitation échantillonnée [F6].

### Températures quotidiennes

MAE à J+1 : minimum 0,88 à 0,93 °C, maximum 1,0 à 1,1 °C (Paris, Bruxelles) ;
0,4 à 0,5 °C à Londres [F3, F4]. Le minimum prévu est trop chaud à Paris
(+0,4 °C) et le maximum trop froid (-0,3 °C) : la prévision écrase l'amplitude. Les
extrêmes observés sont des échantillons horaires et sous-estiment eux-mêmes
l'amplitude réelle, ce qui rend l'écart réel au moins aussi grand. 7 prévisions
quotidiennes (Paris, 18 février) ont une moyenne supérieure au maximum [H11].

## 5. Anomalies relevées

| Constat | Détail | Traitement proposé |
| --- | --- | --- |
| Incident fournisseur du 17 août 2026 | De 06:00 à 16:00 UTC, observations et prévisions récentes de Paris et Bruxelles valent environ 0 °C (normale : 20–24 °C). Les prévisions plus anciennes restent normales. Retour normal à 17:00 [H14, H15] | Marquer les 22 heures ; les exclure des indicateurs de précision et des records. Ce sont les 10 plus grosses erreurs du fait horaire (30,4 °C) [E9] |
| Pic isolé du 29 juillet, Bruxelles | 21,9 °C entre 31,5 et 35 °C, prévision proche 34,1 [H2] | Même marquage |
| Vague de chaleur des 13–14 août, Bruxelles | 37,4–38,7 °C pendant 7 h, 12 °C au-dessus de la normale glissante [H14] | Plausible (Paris atteint 39,6 °C en août) : conserver, sans marquage |
| Code de condition 1036 « Brume de fumée » | 87 heures en catégorie `unknown` [H10] | Ajouter le code à la catégorie `fog` dans `gold_dimensions.py` |
| Statut de publication `partial` jusqu'au 19 octobre | Causé uniquement par le rejet de Londres [B1, B7] | Ne pas l'utiliser comme indicateur de santé |
| Aucune incohérence physique | Humidité, nébulosité, rafales ≥ vent, pression, plages de température [D10] | — |

Sans les pics isolés, la RMSE ne baisse que de 1,54 à 1,49 °C à 0–6 h [H4]. Le
bloc du 17 août n'est pas retiré par cette détection, qui ne repère que ses bords :
son poids reste à mesurer une fois les heures marquées.

## 6. Tableaux de bord proposés

Quatre pages, chacune déduite d'un usage que les données permettent réellement.

### A. Météo actuelle et prévisions (usage quotidien)

- **Tuiles par ville** : température et ressenti, condition (libellé et icône par
  catégorie), humidité, vent et rafales, UV. Afficher l'heure de l'observation et
  son âge : l'instant réel (`observed_at_utc`, en général hh:45), et non l'heure
  canonique, qui l'avance aujourd'hui de 15 minutes.
- **72 prochaines heures** : courbe de température et barres de probabilité de pluie
  par ville, depuis la dernière émission.
- **3 jours** : min/max, probabilité de pluie, lever et coucher du soleil
  (disponibles sur 99,9 % des prévisions quotidiennes [F7]).
- Sources : `v_current_weather`, `v_latest_forecast_hourly`,
  `v_latest_forecast_daily`, déjà conçues sur `codex/gold-dashboard-data`.
- Libeller la probabilité de pluie comme celle du fournisseur : elle sous-estime
  le risque entre 20 et 60 %.

### B. Climat observé (historique)

- Températures mensuelles par ville (moyenne avec bande min–max), cycle diurne en
  carte de chaleur (heure locale × mois), précipitations mensuelles et jours
  pluvieux, compteurs de journées remarquables (≥ 30 °C, gel, rafales ≥ 60 km/h),
  répartition des conditions, rose des vents.
- Source : `agg_city_daily` (clé ville × date locale, avec couverture et
  `is_complete`) ; carte de chaleur depuis `fact_observation_hourly`.
- Garde-fous visibles : Londres depuis le 19 octobre seulement, janvier–février
  incomplets, précipitation échantillonnée et non cumulée, jours incomplets exclus
  des records.

### C. Fiabilité des prévisions

- MAE et biais par échéance (1–72 h), par ville **sur période commune**, MAE
  mensuelle (effet saison), biais par heure locale × saison, diagramme de
  fiabilité de la pluie et score de Brier par échéance, erreurs min/max à J0–J2,
  révision des prévisions entre J-3 et H-6.
- Source : nouvel agrégat `agg_forecast_skill` (ville × date locale cible ×
  tranche d'échéance : n, somme des erreurs, des erreurs absolues et des carrés).
  Il garde la page rapide sans parcourir le million de lignes du fait horaire.
- Prérequis : corriger l'heure canonique des observations (Gold 2.2.0) et marquer
  l'incident du 17 août (§ 7).

### D. Santé du pipeline et qualité des données

- Collectes par jour (24 attendues) et plus longs intervalles, statut par ville et
  par mois, complétude des créneaux horaires (99,9 %), couverture des observations
  par ville et par jour, part des erreurs quotidiennes publiées (92,6 %), lignes
  rejetées et chemins inconnus par mois, anomalies marquées, fraîcheur du dernier
  build Gold et nombre de versions de `dim_city` (3 attendues).
- Sources : `dim_collection`, `fact_collection_city`, `fact_observation_hourly`,
  `_control/builds`. Aucune nouvelle table n'est nécessaire.

## 7. Décisions prises

1. **Heure canonique (Gold 2.2.0)** : chaque observation appartient au créneau qui la
   contient.
2. **Incident du 17 août** : registre revu `GOLD_PROVIDER_ANOMALIES`, colonne
   `is_anomaly`, aucune donnée supprimée. Le pic isolé du 29 juillet n'est pas marqué :
   une seule heure, sans preuve d'un incident du fournisseur.
3. **Seuil de couverture** : 98 % des collectes horaires des 30 derniers jours, et non
   plus des créneaux de tout l'historique.
4. **Code 1036** rangé dans `fog`.
5. **Couche de lecture** : `agg_city_daily`, `agg_forecast_skill`, `agg_rain_skill` et
   trois vues ([gold-dashboard.md](gold-dashboard.md)).
6. **Outil** : Power BI ([powerbi/README.md](../powerbi/README.md)). Les erreurs min/max
   quotidiennes, la rose des vents et la révision des prévisions, envisagées au § 6, ne
   sont pas dans cette première version.

**Vérification du premier build 2.2.0** (22 décembre 2026, complet) : 57 contrôles
réussis, aucun échec
([eda/gold-verify-2.2.0-2026-12-22.txt](eda/gold-verify-2.2.0-2026-12-22.txt)).
Collectes et prévisions sont identiques à la 2.1.0. Hors incident, la MAE vaut
0,72 °C à 0–6 h et 1,21 °C à 48–72 h. En contrepartie, les observations passent de
17 471 à 16 348, car deux réponses du même créneau n'en font plus qu'une. Les erreurs
quotidiennes passent de 48 756 à 25 870, car elles exigent des journées complètes.

## Relancer l'analyse

Pousser une modification de `.github/profile/gold_eda.py` sur la branche de
travail déclarée dans le workflow, ou le lancer manuellement depuis Actions
(`workflow_dispatch`, une fois le workflow sur `main`). Les tableaux sont dans le
log de l'étape « Explore Gold », et la copie JSON dans l'artefact `gold-eda`. Le
script lit `gold/weatherapi_v2_2` dès qu'un build 2.2.0 existe, sinon
`gold/weatherapi_v2_1`.

Test local sur un Gold synthétique : définir `GOLD_ROOT` vers une racine Delta
locale contenant `_control/builds` et les dix tables, puis exécuter
`python -I .github/profile/gold_eda.py`.
