# TableFlow : contexte du projet

Projet NoSQL de groupe, Mastère Data Engineering & IA, EFREI Paris (M1).
Équipe : Annaêlle BAYIN, Hadir DRISS, Pascale KAMDEM, Alberto BONGUELE.
Ce fichier sert de mémoire de projet : il dit où on en est, comment le code est organisé, et ce qu'il reste à faire.
Dernière mise à jour : 10 décembre 2026.

## Façon de travailler

- On échange en français. Réponses directes et courtes, pas de tirets longs (—).
- Alberto est Data Engineer : donner les commandes directement, pas d'instructions clic par clic.
- Tout code livré est commenté : docstrings, et commentaires qui expliquent le **pourquoi**, pas le quoi.
- Python : jamais de `pip install <paquet>` direct, toujours passer par `requirements.txt` avec des versions épinglées.
- Pédagogie : avant de donner une réponse technique, demander "pourquoi à ton avis ?". Expliquer un concept à fond, puis un exercice, un concept à la fois.
- Tester réellement le code avant de le livrer (un `redis-server` local sur un autre port suffit).

## Le projet en une minute

TableFlow est la plateforme de données d'un réseau de 10 restaurants. Pas d'interface : le sujet, ce sont les données et le NoSQL.
Trois problèmes à résoudre : allergènes pas à jour, commande d'un plat épuisé, gaspillage des produits frais.

L'énoncé du cours impose une structure : services, commandes, agrégats, réplicats, événements, projection.
Le `README.md` décrit tout cela de façon conceptuelle, sans jargon. Il fait foi pour le métier.

| Service | Propriétaire de | État du code |
|---|---|---|
| Carte | restaurants, plats, recettes, prix, allergènes | fait |
| Stock | lots, quantités, péremption | fait (sauf réception de livraison) |
| Commande | commandes clients | fait (sauf annulation par le client) |
| Anti-gaspi | rien, projection en lecture seule | fait (rapport à la demande, pas encore planifié) |

Règle d'or : un service n'écrit et ne lit **que** sous son préfixe (`carte:*`, `stock:*`, `commande:*`, `antigaspi:*`).
Tout ce qu'il sait des autres lui arrive par le bus d'événements, et il en garde une copie (réplicat).

## Choix techniques

- **Tout est dans Redis pour l'instant**, y compris le bus. Le plan initial (octobre) mettait Carte et Commande dans MongoDB et le bus sur Redpanda. Le groupe a décidé de tout construire d'abord sur Redis. Le passage éventuel à MongoDB ou Redpanda reste à trancher en groupe.
- **Un seul Redis, trois services** : la frontière entre services, c'est le préfixe de clé. Le jour où un service change de base, seul son module change.
- **Bus = Redis Stream** `bus:evenements` avec un groupe de consommateurs par service. Les événements restent dans le journal, un service qui démarre en retard relit tout l'historique. Changer de bus = réécrire uniquement `services/bus.py`.
- **Atomicité** :
  - Carte écrit la donnée **et** publie l'événement dans la même transaction (`MULTI/EXEC`) : pas de prix modifié sans événement.
  - Commande lit ses copies puis écrit avec `WATCH` : si une copie change pendant la vérification, il recommence.
  - Stock retire les ingrédients avec un script Lua : vérification puis retrait en tout ou rien, sans qu'aucune autre commande puisse s'intercaler (Redis est mono-thread).
- **Idempotence** : un événement peut être livré deux fois (plantage avant `XACK`). Chaque handler doit pouvoir être rejoué sans dégât. Exemples : `HSETNX` pour `disponible` dans la copie d'un plat, set `stock:R01:commandes_traitees` dans le Lua (refusées comprises), `reste` absolu dans `StockConsomme`, comptage des ventes d'Anti-gaspi derrière un `SADD` dans un Lua.
- **Outbox** : partout, la donnée et l'événement partent ensemble. `MULTI/EXEC` avec `XADD` (Carte, Commande, annonces de Stock, `seed_stock`), ou `XADD` dans le Lua (`StockConsomme`, `StockInsuffisant`). Le bus vivant dans le même Redis, le Stream sert lui-même de table outbox.
- **Unités** : prix en centimes (entiers, pas d'erreur d'arrondi), quantités en grammes (même les œufs).
- **Dates de péremption** : timestamp Unix de minuit UTC comme score des Sorted Sets. La date lisible reste dans le champ `peremption` du lot.
- **Contrat Carte / Stock** : les noms d'ingrédients des recettes sont exactement ceux du stock (`poulet`, `riz_arborio`...).

## Arborescence

```
docker-compose.yml          Redis 7.4 + Redis Insight 3.8.0, monte ./scripts et ./seed en lecture seule
requirements.txt            redis==5.2.1, pytest==9.2.0
pytest.ini                  testpaths = tests, pythonpath = .
README.md                   description conceptuelle du projet (à jour au 10/12)
seed/
  restaurants.txt           10 restos, R01 à R10, dans 4 villes. R10 est fermé.
  plats.txt                 31 plats, au moins 3 par resto, avec recettes et allergènes
  stock.txt                 OBSOLÈTE : dates figées au 20/11, tout le frais est périmé. Remplacé par seed_stock.py
scripts/
  consommer.lua             retire un ingrédient (outil de test, plus utilisé par les services)
  consommer_commande.lua    retire tous les ingrédients d'une commande, tout ou rien, idempotent
  purger_perimes.lua        retire les lots périmés d'un resto (pas encore branché sur un job)
services/
  config.py                 connexion Redis (REDIS_HOST, REDIS_PORT, défaut localhost:6379)
  bus.py                    publier / écouter sur le Stream, reprise des événements non acquittés
  carte.py                  commandes de Carte + "rejouer" (publie les créations pour les données des seeds)
  commande.py               passer_commande + handlers des réplicats
  stock.py                  copie des recettes, retrait du stock, annonce des plats (in)disponibles
  seed_stock.py             génère le stock avec des dates relatives à aujourd'hui (graine fixe 42), publie StockReinitialise + LotRecu
  antigaspi.py              projection : copie des lots, recettes, ventes servies ; commande "rapport"
tests/
  conftest.py               Redis de test sur le port 6390 (refuse 6379), conteneur Docker jetable si besoin
  outils.py                 charger les seeds, synchroniser le bus, fixer un stock précis
  test_installation.py      seeds, rejouer, réplicats, déterminisme du seed, rejeu de tout le journal
  test_commande.py          acceptation, refus, photo du prix, propagation, WATCH
  test_stock.py             lots FIFO, péremption, épuisement, compensation, agrégation, rejeu, invariant
  test_antigaspi.py         projection = stock réel, ventes comptées une fois, reconstruction, rapport
```

Les seeds ont l'extension `.txt` dans le repo (Redis n'a pas d'extension officielle).

## Schéma des clés Redis

Convention : `service:entité:id`. Le `:` sert juste à ranger les clés en dossiers dans Redis Insight.

**Carte**
```
carte:restaurants                    Set   R01..R10
carte:restaurant:R01                 Hash  nom, ville, adresse, sur_place, livraison, statut (ouvert|ferme)
carte:restaurant:R01:plats           Set   P001..
carte:plat:P001                      Hash  nom, restaurant, prix (centimes), categorie (entree|plat|dessert)
carte:plat:P001:recette              Hash  ingrédient -> grammes
carte:plat:P001:allergenes           Set
```
Un plat appartient à un seul resto. Le même plat dans deux restos = deux identifiants (prix hors Paris = prix Paris moins 1 €).

**Stock** (tout est rangé sous le resto)
```
stock:R01                            Hash  ingrédient -> total en grammes (dénormalisé, pour lire vite)
stock:R01:lot:L0001                  Hash  restaurant, ingredient, quantite, peremption (AAAA-MM-JJ)
stock:R01:poulet:lots                ZSet  lots d'un ingrédient, score = péremption (le plus ancien d'abord)
stock:R01:peremption                 ZSet  tous les lots du resto, score = péremption (pour Anti-gaspi)
stock:R01:plat:P001:recette          Hash  réplicat de la recette
stock:R01:plats                      Set   réplicat : plats du resto
stock:R01:plats_indisponibles        Set   plats déjà annoncés indisponibles
stock:R01:commandes_traitees         Set   commandes déjà vues par Stock, acceptées ou refusées (idempotence)
```
Numérotation des lots globale (L0001 à L0191 avec la graine 42), pour qu'un lot soit unique dans tout le réseau.
Invariant : `stock:R01[ingrédient]` = somme des `quantite` des lots de `stock:R01:<ingrédient>:lots`. Les scripts Lua le maintiennent.

**Commande**
```
commande:restaurant:R01              Hash  réplicat : nom, statut
commande:restaurant:R01:plats        Set   réplicat : la carte du resto
commande:plat:P001                   Hash  réplicat : nom, restaurant, prix, disponible (1|0)
commande:plat:P001:allergenes        Set   réplicat
commande:compteur                    String dernier numéro de commande
commande:commande:C000001            Hash  client, restaurant, total, statut (acceptee|annulee), motif,
                                           horodatage, allergies_declarees (JSON), lignes (JSON)
commande:restaurant:R01:commandes    ZSet  commandes du resto, score = horodatage
```
Les lignes d'une commande sont en JSON dans un seul champ : une commande est lue d'un bloc et ne change plus.
Elle garde la photo du prix et des allergènes au moment de l'achat.

**Anti-gaspi** (tout est une copie ou un calcul : effaçable, se reconstruit depuis le bus)
```
antigaspi:R01:statut                 String ouvert | ferme (réplicat : pas de rapport pour un resto fermé)
antigaspi:R01:plats                  Set   réplicat
antigaspi:R01:plat:P001              Hash  nom
antigaspi:R01:plat:P001:recette      Hash  réplicat
antigaspi:R01:lot:L0001              Hash  ingredient, quantite, peremption (réplicat via LotRecu / StockConsomme)
antigaspi:R01:peremption             ZSet  lots, score = péremption
antigaspi:R01:ventes:2026-12-10      Hash  plat -> portions servies ce jour-là
antigaspi:R01:commandes_comptees     Set   idempotence du comptage
antigaspi:R01:rapport:2026-12-10     String JSON du rapport (historique)
```
Rapport : ingrédients qui périment d'ici `horizon` jours, plats qui les utilisent, portions visées =
de quoi écouler l'ingrédient, partagé à parts égales entre les plats qui l'utilisent, plafonné par ce que
le stock permet de cuisiner. Ventes habituelles = moyenne sur 7 jours (jours avec ventes seulement).
Les ventes sont comptées sur `StockConsomme` (commandes réellement servies), pas sur `CommandePassee`.

**Bus**
```
bus:evenements                       Stream  champs : type, donnees (JSON)
groupes de consommateurs : commande, stock, antigaspi
```

## Catalogue des événements

| Type | Émetteur | Écouté par | Données |
|---|---|---|---|
| RestaurantOuvert | Carte | Commande, Anti-gaspi | restaurant, nom, ville, adresse, sur_place, livraison, statut |
| RestaurantFerme | Carte | Commande, Anti-gaspi | restaurant, statut |
| PlatCree | Carte | Commande, Stock, Anti-gaspi | plat, nom, restaurant, prix, categorie, recette, allergenes |
| PrixModifie | Carte | Commande | plat, prix |
| RecetteModifiee | Carte | Commande, Stock, Anti-gaspi | plat, recette, allergenes |
| CommandePassee | Commande | Stock | commande, restaurant, client, lignes [plat, quantite, prix_unitaire], total, horodatage |
| PlatIndisponible | Stock | Commande | plat, restaurant |
| PlatDisponible | Stock | Commande | plat, restaurant |
| StockInsuffisant | Stock (Lua) | Commande | commande, restaurant, manquants |
| StockConsomme | Stock (Lua) | Anti-gaspi | commande, restaurant, horodatage, plats {plat: portions}, lots [lot, ingredient, pris, reste] |
| StockReinitialise | Stock (seed_stock) | Anti-gaspi | restaurant |
| LotRecu | Stock (seed_stock) | Anti-gaspi | restaurant, lot, ingredient, quantite, peremption |

`StockInsuffisant` gère le cas rare du README : Commande accepte d'après sa copie, Stock constate qu'il manque des ingrédients, Commande annule (compensation après coup).

## Commandes utiles

Depuis la racine du repo, venv activé (`source .venv/Scripts/activate` sous Git Bash).

```bash
docker compose up -d

# Remise à zéro complète des données de départ
docker exec nosql-redis sh -c "redis-cli < /seed/restaurants.txt"
docker exec nosql-redis sh -c "redis-cli < /seed/plats.txt"
python -m services.carte rejouer          # UNE seule fois après les seeds (42 événements)
python -m services.seed_stock             # 191 lots datés à partir d'aujourd'hui
python -m services.commande --une-fois    # copies côté Commande
python -m services.stock --une-fois       # copies des recettes côté Stock

# Utilisation
python -m services.carte prix P001 1500
python -m services.commande passer R01 CLI-1 P001:2 P004:1 [--allergies arachide,gluten]
python -m services.commande voir C000001
python -m services.stock verifier         # réévalue les plats faisables (après un reseed)
python -m services.commande               # écoute en continu (sans --une-fois)
python -m services.stock
python -m services.antigaspi --une-fois    # copie des lots (après un seed_stock)
python -m services.antigaspi rapport R01 --horizon 1

# Tests (Docker lancé ; le conteneur tableflow-test est créé puis supprimé tout seul)
python -m pytest -q                       # 43 tests, ~60-75 s
```

Les scénarios se testent avec pytest, plus à la main un par un (demande d'Alberto).
Le 10/12, Alberto a demandé d'avancer sans exercices quand le temps presse : ne pas bloquer le travail sur une question.

Pour repartir de zéro sur le bus : `DEL bus:evenements` puis relancer `rejouer` (les groupes sont recréés automatiquement).

### Pièges des terminaux Windows

| Terminal | Piège | Solution |
|---|---|---|
| Git Bash (UCRT64) | convertit `/scripts` en `C:/Program Files/Git/scripts` | `//scripts`, ou `export MSYS_NO_PATHCONV=1` dans `~/.bashrc` (fait chez Alberto) |
| PowerShell (Hadir) | mange la virgule seule de `redis-cli --eval script , args` | `','` entre guillemets |
| Mac / Linux | aucun | |

Autres pièges déjà rencontrés :
- `xargs redis-cli DEL` sans résultat → `ERR wrong number of arguments` : utiliser `xargs -r`.
- `python -m services.x` doit être lancé depuis la racine, avec le dossier `services/` et son `__init__.py`.
- Un `HSET` qui répond `0` n'est pas une erreur : les champs existaient déjà.
- Utiliser `--scan`, jamais `KEYS *`.

## État au 10 décembre 2026

Fait et vérifié chez Alberto :
- Stack Docker, seeds restos et plats, `rejouer`, copies côté Commande (42 événements), changement de prix P001 à 1500 propagé à Commande.
- `seed_stock` (191 lots), `stock --une-fois` (31 PlatCree), commande C000001 (P001×2 + P004, total 3650 au prix de 1500) acceptée puis retirée du stock : poulet R01 1200 → 800, mascarpone 1760 → 1680.
- Refus allergie, resto fermé, hors carte ; épuisement du poulet R01 (C000002 + C000003) → PlatIndisponible → refus de P001.

Réécrit le 10/12 (la 1re livraison n'avait jamais été copiée dans le repo), testé sur un Redis jetable (port 6390), lancé chez Alberto pour la commande normale, **autres scénarios pas encore rejoués chez lui** :
- `commande.py` (avec `passer_commande`, `voir`, handlers `PlatDisponible` et `StockInsuffisant`), `stock.py`, `seed_stock.py`, `consommer_commande.lua`. `purger-perimes.lua` renommé `purger_perimes.lua`.
- `stock.py` calcule la disponibilité sur les lots non périmés (même règle que le Lua), pas sur le total : le problème du point 7 ne touche donc plus que les totaux affichés.
- README toujours en version d'octobre : les nouveaux événements n'y sont pas encore.
- Scénarios validés : commande normale, refus allergie, refus resto fermé, refus plat hors carte, épuisement du poulet → PlatIndisponible → refus, commande acceptée puis annulée par StockInsuffisant, rejeu d'une commande sans double retrait (mascarpone 1760 → 1680 → 1680), lot périmé ignoré, reseed → PlatDisponible, zéro écart entre totaux et lots.

## Reste à faire

**Immédiat**
1. Chez Alberto : `seed_stock` (pour publier les LotRecu), `antigaspi --une-fois`, `antigaspi rapport`, `pytest -q` (43 tests). Commit Anti-gaspi.
2. README : commandes, agrégats et événements en JSON (étapes 2 à 4 du sujet, absents aujourd'hui), section projection (étape 6) et patterns outbox / idempotence (étape 7).
3. Fait le 10/12 : `.gitignore`, suppression de `seed/stock.txt`, commit "Services Commande et Stock sur Redis Streams, avec tests pytest".
4. Prévenir le groupe : nouvel agrégat Restaurant, nouveaux événements, choix Redis Streams au lieu de Redpanda, Anti-gaspi sur Redis au lieu de MongoDB time-series (à valider).

**Fonctionnel manquant**
5. Commande Stock "Réceptionner une livraison" (dans le README, pas codée) : créer un lot, mettre à jour le total et les deux ZSet, publier `LotRecu` dans la même transaction, puis `verifier_disponibilite` pour annoncer `PlatDisponible`.
6. Commande "Annuler une commande" par le client ou le resto (dans le README, pas codée). Décision à prendre : est-ce qu'on remet les ingrédients en stock ?
7. Brancher `purger_perimes.lua` sur un job quotidien en Python (tous les restos), et lui faire publier `LotPerime` (Anti-gaspi les montre aujourd'hui dans `deja_perdu` mais ne les retire jamais). Sinon les totaux `stock:R01` comptent encore des lots périmés (la disponibilité, elle, les ignore déjà).
8. Index par ville côté Carte (`carte:ville:Paris` en Set) : c'est un exercice laissé à Alberto.
9. Anti-gaspi : fait sur Redis. Restent : lancer le rapport chaque matin (job), et éventuellement passer les ventes / rapports en MongoDB time-series si le groupe le décide (seul `antigaspi.py` change).
10. Générateur de données : un mois d'activité simulée, environ 50 000 commandes, avec pics à midi et le soir (README section 9 et dernière étape).
11. Import Open Food Facts pour les allergènes (promis dans le README section 9). Aujourd'hui les allergènes sont saisis à la main.

**Documentation**
12. README : section "Lancer les scripts selon ton terminal" (tableau ci-dessus) et partie technique (bases, schéma des clés, bus, atomicité).
13. Cocher les étapes du README section 11 au fil de l'eau.
14. Vérifier que le prof (compte GitHub `charroux`) est bien invité sur le dépôt.

**Limites connues, à assumer en soutenance**
- Les scripts Lua construisent eux-mêmes les noms de clés : interdit en Redis Cluster (il faudrait déclarer les clés et des hash tags `{R01}`). Correct sur un Redis seul.
- Le Stream grandit sans fin : prévoir `XTRIM` ou une durée de rétention.
- `stock:R01:commandes_traitees` grandit sans fin : prévoir une expiration.
- `RecetteModifiee` ne précise pas le resto : Stock le retrouve en parcourant ses clés.
- Tests de bout en bout seulement (sur un vrai Redis), pas de tests unitaires isolés : assumé, le sujet c'est le comportement des données.

## Questions ouvertes posées à Alberto (pédagogie)

- Prédiction : `consommer.lua , R02 beurre 300` avec les lots L0026 (240 g) et L0027 (270 g). Résultat et état des lots ? Attention : les lots ont changé avec `seed_stock`.
- Pourquoi un Set et pas une List pour les allergènes ?
- Pourquoi `disponible` est envoyé par Stock au lieu d'être calculé par Commande ?
- Pourquoi la vérification est faite avant le retrait dans les scripts Lua ?
