# TableFlow : documentation et preuves de fonctionnement

> Projet NoSQL, Mastère Data Engineering & IA, EFREI Paris (M1)
> Équipe : Annaêlle BAYIN, Hadir DRISS, Pascale KAMDEM, Alberto BONGUELE

Ce document montre que TableFlow fonctionne. La conception (services, commandes, agrégats, réplicats, événements, projection, patterns) est expliquée dans le [README](../README.md). Ici, on la **voit tourner**.

Les preuves sont de deux sortes :
- des **captures d'écran** prises sur notre environnement de travail, après plusieurs jours d'utilisation (commandes passées, prix modifié, stock rechargé) ;
- des **tests automatiques**, qui rejouent chaque scénario depuis une base vide et vérifient le résultat exact. Ils couvrent aussi les cas impossibles à provoquer à la main au bon moment, comme une panne entre deux écritures.

| Étape du sujet | Conception | Preuve |
|---|---|---|
| 2. Services et commandes | README section 4 | sections 2 et 3 |
| 3. Agrégats et réplicats | README sections 5 et 6 | section 4 |
| 4. Événements | README section 7 | sections 5 et 6 |
| 6. Projection | README section 8 | section 7 |
| 7. Outbox et idempotence | README section 9 | section 8 |

---

## 1. Environnement

| Élément | Version |
|---|---|
| Redis | 7.4 (image `redis:7.4-alpine`), persistance AOF et RDB |
| Redis Insight | 3.8.0, sur http://localhost:5540 |
| Python | 3.12 |
| Client Redis Python | `redis==5.2.1` |
| Tests | `pytest==9.2.0` |

Tout tourne dans un seul Redis, bus d'événements compris. Chaque service n'écrit et ne lit que sous son préfixe de clé (`carte:*`, `stock:*`, `commande:*`, `antigaspi:*`).

```bash
docker compose up -d
docker ps
```

![Conteneurs démarrés](captures/01-docker-ps.png)

Dans Redis Insight, les clés se rangent en dossiers par service. Aucune clé n'est partagée entre deux services : c'est la frontière entre eux.

![Arborescence des clés par service](captures/02-insight-arborescence.png)

L'installation complète depuis une base vide (seeds, rejeu de Carte, génération du stock, construction des copies) est décrite dans le README, section 10, « Lancer le projet ».

---

## 2. Une commande acceptée (étape 2)

```bash
python -m services.commande voir C000001
```

C000001 contient 2 Poulet yassa et 1 Tiramisu à R01. Elle a été passée après que le prix de P001 a été modifié à 15 €. On y voit :
- le statut `acceptee` ;
- la **photo** du prix et des allergènes au moment de l'achat (`prix_unitaire`, `allergenes` dans chaque ligne) ;
- le total en centimes : 2 × 1500 + 650 = **3650**.

![Commande C000001](captures/03-commande-acceptee.png)

Au moment de cette commande, Stock a retiré les ingrédients : le poulet de R01 est passé de 1200 à 800 g (2 × 200 g), le mascarpone de 1760 à 1680 g. Le stock a été rechargé depuis, ce qui n'apparaît donc plus dans Redis. Le retrait est prouvé par les tests `test_retrait_du_lot_le_plus_ancien_d_abord` et `test_rejeu_sans_double_retrait`.

---

## 3. Les refus (étape 2)

Une commande est refusée **par Commande seul**, à partir de ses copies, sans interroger Carte ni Stock. Une commande refusée n'est pas enregistrée et ne publie rien : ces commandes peuvent être lancées sans rien modifier.

```bash
python -m services.commande passer R01 CLI-2 P003:1 --allergies arachide
python -m services.commande passer R10 CLI-3 P031:1
python -m services.commande passer R01 CLI-4 P005:1
```

| Cas | Résultat |
|---|---|
| Allergie déclarée | `Commande refusée : P003 (Pad thaï) contient : arachide` |
| Restaurant fermé | `Commande refusée : restaurant fermé : R10` |
| Plat d'un autre restaurant | `Commande refusée : P005 n'est pas à la carte de R01` |

![Les trois refus](captures/04-refus.png)

Les 9 cas de refus (dont plat inconnu, quantité nulle, commande vide, allergènes en majuscules) sont vérifiés par le test `test_refus`.

---

## 4. Agrégats et réplicats (étape 3)

Le même plat existe à trois endroits, mais chaque service ne garde que ce dont il a besoin. Seul Carte est propriétaire.

| Clé | Service | Contenu |
|---|---|---|
| `carte:plat:P001` | Carte (propriétaire) | nom, restaurant, prix, catégorie |
| `commande:plat:P001` | Commande (réplicat) | nom, restaurant, prix, **disponible** (ce champ vient de Stock) |
| `stock:R01:plat:P001:recette` | Stock (réplicat) | ingrédients et grammes |

![Agrégat Plat chez Carte](captures/05-insight-carte-plat.png)

La copie chez Commande affiche le prix de **1500** : la modification faite chez Carte lui est parvenue par le bus (événement `PrixModifie`). Elle ne contient pas de recette, dont Commande n'a pas besoin.

![Réplicat du plat chez Commande](captures/06-insight-commande-plat.png)

![Réplicat de la recette chez Stock](captures/07-insight-stock-recette.png)

Côté Stock, les lots d'un ingrédient sont rangés par date de péremption dans un Sorted Set (le score est la date). Le lot qui périme le plus tôt est consommé en premier.

![Lots de poulet de R01 triés par péremption](captures/08-insight-stock-lots.png)

---

## 5. Le bus d'événements (étape 4)

Le bus `bus:evenements` est un journal : les événements restent dans l'ordre et ne disparaissent pas une fois lus. Chaque service a son groupe de consommateurs (`commande`, `stock`, `antigaspi`), et Redis retient où chacun en est. Un service qui démarre en retard relit ce qu'il a manqué.

![Le Stream et ses groupes de consommateurs](captures/09-insight-bus.png)

La propagation d'un réplicat se voit à la section 4 : le prix de P001 vaut 1500 chez Commande, comme chez Carte. Le test `test_nouveau_prix_et_photo_de_l_ancien` vérifie en plus qu'une commande passée **avant** le changement garde l'ancien prix.

---

## 6. Plat épuisé et compensation (étape 4)

Ces deux scénarios ont été joués à la main sur notre environnement (commandes C000002 et C000003 : le poulet de R01 épuisé, P001 annoncé indisponible puis refusé). Le stock a été rechargé depuis. Ils sont prouvés par les tests, qui les rejouent à chaque lancement :

| Scénario | Ce qui est vérifié | Test |
|---|---|---|
| Plat épuisé | le poulet tombe à 0, Stock publie `PlatIndisponible` **une seule fois**, Commande refuse ensuite P001 | `test_epuisement_annonce_une_seule_fois` |
| Retour du stock | après rechargement, Stock publie `PlatDisponible` et P001 peut de nouveau être commandé | `test_reseed_rend_le_plat_disponible` |
| Compensation | deux commandes acceptées d'après la copie, Stock n'a de quoi servir que la première : la seconde passe en `annulee`, motif `stock insuffisant : poulet (200 g)`, et rien n'a été retiré pour elle | `test_compensation_stock_insuffisant` |
| Ingrédient partagé | deux plats qui utilisent l'œuf dans la même commande : le besoin total est vérifié, pas plat par plat | `test_besoins_agreges_entre_plats` |

---

## 7. La projection Anti-gaspi (étape 6)

Anti-gaspi n'a jamais lu `stock:*` : il a construit sa propre copie des lots à partir des événements `LotRecu` et `StockConsomme`, et son propre suivi des ventes.

### Reconstruction depuis le journal

Une projection ne possède rien : on peut l'effacer entièrement et la reconstruire en relisant le bus depuis le début. C'est ce que nous faisons ici, ce qui met aussi la projection à jour avec la dernière version du service.

```bash
docker exec nosql-redis sh -c "redis-cli --scan --pattern 'antigaspi:*' | xargs -r redis-cli DEL"
docker exec nosql-redis redis-cli XGROUP DESTROY bus:evenements antigaspi
python -m services.antigaspi --une-fois
```

![Reconstruction de la projection](captures/10-reconstruction.png)

Le test `test_reconstruction_complete_depuis_le_journal` vérifie que le rapport obtenu après reconstruction est identique à celui d'avant. Le test `test_projection_identique_au_stock_apres_installation` vérifie que la copie des lots d'Anti-gaspi est identique, lot par lot, au stock réel.

### Le rapport du jour

```bash
python -m services.antigaspi rapport R01 --horizon 3
python -m services.antigaspi rapport R10
```

Pour R01, le rapport indique :
- les ingrédients qui périment d'ici 3 jours (`ingredients_a_ecouler`) ;
- les plats qui les utilisent, avec les portions à viser (`plats_a_pousser`). Les portions sont plafonnées par ce que le stock permet de cuisiner : par exemple, le 10/12, 1250 g de mozzarella auraient fait 10 pizzas, mais la tomate n'en permettait que 5 ;
- les lots déjà périmés (`deja_perdu`). Notre stock a été généré le 10/12 et n'a pas été réapprovisionné depuis : une partie du frais a périmé entre-temps. C'est exactement le gaspillage que le rapport sert à éviter.

R10, fermé, n'a pas de rapport : `R10 est fermé ou inconnu : pas de rapport`.

![Rapport anti-gaspi de R01](captures/11-rapport-antigaspi.png)

Sur cette capture, prise le 16/12, seul le citron est à écouler, et `plats_a_pousser` est vide. Le seul plat de R01 qui utilise du citron est le Poulet yassa, et il n'est plus faisable : son poulet a périmé (il apparaît dans `deja_perdu` avec la crevette, la mozzarella et le mascarpone). Le rapport ne conseille donc pas un plat qu'on ne peut pas cuisiner. C'est le plafond « ce que le stock permet de cuisiner » qui joue.

Le rapport est gardé dans Redis, daté, pour l'historique.

![Rapport enregistré dans Redis Insight](captures/12-insight-rapport.png)

Le calcul des portions, le partage d'un ingrédient entre plusieurs plats, la prise en compte des ventes habituelles et les lots périmés sont vérifiés par `test_rapport_ingredient_a_ecouler`, `test_ingredient_partage_et_plat_limite_par_le_stock`, `test_ventes_habituelles_reduisent_l_effort` et `test_perime_compte_comme_perdu`.

---

## 8. Outbox et idempotence (étape 7)

Ces deux patterns protègent contre une panne à un instant précis, entre deux écritures. On ne peut pas la provoquer à la main de façon fiable : ils sont donc prouvés par les tests.

| Pattern | Ce qui est vérifié | Test |
|---|---|---|
| Idempotence | rejouer **tout** le journal une seconde fois ne change aucune donnée, dans aucun service | `test_handlers_rejouables_sans_degat` |
| Idempotence | une commande relivrée n'est pas retirée deux fois du stock | `test_rejeu_sans_double_retrait` |
| Idempotence | un refus relivré ne republie rien et ne retire rien | `test_rejeu_d_un_refus_ne_republie_rien` |
| Idempotence | les ventes d'une commande relivrée ne sont comptées qu'une fois, et une commande annulée n'est pas comptée | `test_ventes_comptees_une_fois_et_sans_les_annulees` |
| Idempotence | un `PlatCree` rejoué ne remet pas en vente un plat épuisé | `test_rejouer_platcree_ne_remet_pas_en_vente` |
| Outbox et `WATCH` | un prix qui change pendant la vérification fait recommencer la commande, avec le nouveau prix | `test_watch_recommence_si_une_copie_change` |
| Outbox | chaque retrait de stock publie son événement : la projection reste identique au stock réel | `test_projection_suit_les_consommations_et_le_reseed` |

---

## 9. Tests automatiques

```bash
python -m pytest -v
```

Résultat : **43 passed**. Les tests tournent sur un Redis jetable (port 6390), lancé et supprimé tout seul par Docker. Ils refusent le port 6379 pour ne jamais effacer le Redis de travail. Chaque test repart d'une base vide et réinstallée.

| Fichier | Ce qu'il couvre |
|---|---|
| `tests/test_installation.py` | seeds, rejeu de Carte, réplicats, stock généré identique à chaque lancement, rejeu complet du journal |
| `tests/test_commande.py` | commande acceptée, 9 cas de refus, photo du prix, propagation, `WATCH` |
| `tests/test_stock.py` | lot le plus ancien d'abord, péremption, épuisement, compensation, ingrédients partagés, rejeu, cohérence des totaux |
| `tests/test_antigaspi.py` | projection identique au stock réel, ventes comptées une fois, reconstruction, rapport, restaurants fermés |

![Tests, début de la liste](captures/13-pytest-1.png)

![Tests, fin de la liste : 43 passed](captures/13-pytest-2.png)

Pour vérifier que les tests détectent vraiment les erreurs, nous avons introduit des bugs volontaires (suppression de la protection contre le double retrait, puis contre le double comptage des ventes) : les tests correspondants ont échoué, puis sont repassés au vert une fois le code rétabli.

---

## 10. Limites connues

Elles sont détaillées dans le README (section 10, « Limites connues ») :
- les scripts Lua ne sont pas compatibles avec Redis Cluster en l'état ;
- le journal d'événements grandit sans fin (pas encore de rétention) ;
- les lots périmés ne sont pas encore purgés par un passage quotidien ;
- non réalisés : réception d'une livraison, annulation d'une commande par le client, mois de données simulées, import Open Food Facts.

---

## Index des captures

Toutes les captures sont dans `docs/captures/`.

| N° | Fichier | Ce qu'elle prouve |
|---|---|---|
| 01 | `01-docker-ps.png` | l'environnement tourne |
| 02 | `02-insight-arborescence.png` | séparation des services par préfixe de clé |
| 03 | `03-commande-acceptee.png` | commande acceptée, photo du prix et des allergènes |
| 04 | `04-refus.png` | refus allergie, restaurant fermé, plat hors carte |
| 05 | `05-insight-carte-plat.png` | agrégat Plat chez son propriétaire |
| 06 | `06-insight-commande-plat.png` | réplicat chez Commande, prix propagé, champ `disponible` |
| 07 | `07-insight-stock-recette.png` | réplicat de la recette chez Stock |
| 08 | `08-insight-stock-lots.png` | lots triés par péremption |
| 09 | `09-insight-bus.png` | journal d'événements et groupes de consommateurs |
| 10 | `10-reconstruction.png` | projection reconstruite depuis le journal |
| 11 | `11-rapport-antigaspi.png` | rapport de la projection, gaspillage détecté |
| 12 | `12-insight-rapport.png` | rapport enregistré et daté |
| 13 | `13-pytest-1.png`, `13-pytest-2.png` | 43 tests passés |
