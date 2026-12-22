# Tableaux de bord Power BI

Projet Power BI (format PBIP, texte) alimenté par la couche de lecture Gold
([docs/gold-dashboard.md](../docs/gold-dashboard.md)). Quatre pages :

| Page | Répond à |
| --- | --- |
| Météo | Quel temps fait-il, et que prévoit-on pour les prochaines heures et les prochains jours ? |
| Climat | Températures, pluie, journées remarquables et conditions, par ville et par mois |
| Fiabilité | De combien la prévision se trompe-t-elle, selon l'échéance, la saison, l'heure et la ville ? |
| Santé du pipeline | Les collectes arrivent-elles, et avec quelle qualité ? |

## Première ouverture

Prérequis : Power BI Desktop récent (Windows), un SQL warehouse Databricks et un
compte autorisé à lire le catalogue (droits `USE_CATALOG`, `USE_SCHEMA`, `SELECT`).
Pour un compte qui n'est pas administrateur, ajouter son adresse ou son groupe à la
variable GitHub `DATABRICKS_READER_PRINCIPALS`, par exemple `["equipe-bi"]`, puis
relancer le déploiement.

1. Cloner le dépôt et ouvrir `powerbi/WeatherAPI.pbip`.
2. **Transformer les données > Modifier les paramètres**, puis renseigner :
   - `Hôte` et `Chemin HTTP` : dans Databricks, **SQL Warehouses > (warehouse) >
     Connection details** ;
   - `Catalogue` : `<projet>_<env>`, le catalogue du projet ;
   - `Schéma` : `gold`.
3. S'authentifier avec le compte Microsoft Entra (« Azure Active Directory »).
4. Cliquer sur **Actualiser**.

Ne pas committer les valeurs des paramètres : le dépôt est public. Après
publication, elles se règlent dans les paramètres du modèle sémantique.

## Actualisation

Le modèle est en **import**. Le job Databricks commence à 02:00 UTC et dure au plus
deux heures : planifier l'actualisation quotidienne à partir de 04:15 UTC. Le
warehouse ne tourne alors que pendant le chargement.

## Modifier

Après la première ouverture, Power BI Desktop est l'outil d'édition ; ses
enregistrements produisent des diffs lisibles. `databricks/tests/test_powerbi_project.py`
vérifie en CI que les colonnes lues existent dans le contrat Gold et que chaque
visuel pointe vers un champ ou une mesure existants.

## Lire les chiffres

- **Jours-ville** : sans filtre de ville, un même jour compte une fois par ville.
- **Comparer les villes** : utiliser « Comparaison des villes » (Fiabilité), limité à
  la période commune. Londres n'a de données que depuis le 19 octobre 2026.
- **Créneaux observés** : le fournisseur répond parfois deux fois pour la même heure ;
  un créneau vide n'est pas une collecte manquante.
