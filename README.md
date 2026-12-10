# TableFlow

> Projet NoSQL, Mastère Data Engineering & IA, EFREI Paris (M1)
> Équipe : Annaêlle BAYIN, Hadir DRISS, Pascale KAMDEM, Alberto BONGUELE

TableFlow est la plateforme de données d'un réseau de restaurants. Elle ne propose pas d'interface graphique : ce projet porte sur la façon dont les données sont organisées, partagées et transformées entre plusieurs services.

Les sections 1 à 3 décrivent le projet sans jargon. Les sections 4 à 9 suivent les étapes du sujet (commandes, agrégats, réplicats, événements, projection, patterns), avec leur format JSON. La section 10 décrit la réalisation technique.

---

## 1. Le problème de départ

Prenons un groupe d'une dizaine de restaurants qui vendent sur place et en livraison. Chaque jour, trois situations reviennent.

**Le client allergique ne peut pas faire confiance à la carte.**
Un chef change une recette, mais la carte affichée n'est pas mise à jour. Le client commande un plat qu'il croit sans arachide, alors qu'il en contient désormais.

**Le client commande un plat qui n'existe plus.**
À 13 h, il ne reste plus de poulet, mais le plat est toujours proposé. La cuisine découvre le problème au moment de préparer la commande : il faut appeler le client, le rembourser, et il ne reviendra peut-être pas.

**Le gérant jette de la marchandise.**
Il reçoit des produits frais qui périment dans deux jours, mais il ne sait pas quels plats mettre en avant pour les écouler à temps.

Ces trois problèmes ont la même cause : **l'information existe, mais elle n'arrive pas au bon endroit au bon moment.**

## 2. Ce que fait TableFlow

| Pour qui | Ce que TableFlow garantit |
|---|---|
| Le client | Il voit des allergènes toujours à jour, et ne peut commander que ce qui est réellement disponible |
| La cuisine | Elle ne reçoit que des commandes qu'elle peut préparer |
| Le gérant | Il sait chaque jour quels plats mettre en avant pour limiter le gaspillage |

## 3. L'architecture choisie

Plutôt qu'un seul gros système qui sait tout, TableFlow est découpé en **trois services**, chacun responsable d'un métier précis, et un **quatrième service d'analyse** construit à partir des autres.

| Service | Son métier | Il est le seul à pouvoir modifier... |
|---|---|---|
| **Carte** | Décrire le réseau de restaurants et ce que propose chacun d'eux | les restaurants, les plats, les recettes, les prix, les allergènes |
| **Stock** | Savoir ce qu'il reste en cuisine | les lots d'ingrédients, leurs quantités et leurs dates de péremption |
| **Commande** | Enregistrer ce que les clients achètent | les commandes et leur statut |
| **Anti-gaspi** | Conseiller le gérant | rien : il ne fait que lire et analyser |

```mermaid
flowchart LR
    Carte["Carte<br/>restaurants, plats, recettes, prix"]
    Stock["Stock<br/>lots, quantités, péremption"]
    Commande["Commande<br/>commandes clients"]
    Gaspi["Anti-gaspi<br/>conseils au gérant"]

    Carte -- "restaurant ouvert / fermé, plat créé, prix ou recette modifiés" --> Commande
    Carte -- "plat créé, recette modifiée" --> Stock
    Carte -- "restaurant ouvert / fermé, plat créé, recette modifiée" --> Gaspi
    Commande -- "commande passée" --> Stock
    Stock -- "plat indisponible / disponible, stock insuffisant" --> Commande
    Stock -- "lots reçus, stock consommé" --> Gaspi
```

### Pourquoi découper ?

- **Chaque service peut fonctionner seul.** Si le service Carte tombe en panne pendant le rush de midi, les clients peuvent toujours commander.
- **Chaque service a un seul responsable de ses données.** Un prix n'est modifié qu'à un seul endroit, ce qui évite les contradictions.
- **Chaque service peut utiliser la base de données la plus adaptée à son métier.** Une commande, un stock qui bouge à chaque seconde et un historique de ventes n'ont pas les mêmes besoins.

### Comment les services se parlent

Les services ne s'interrogent pas en permanence. Quand quelque chose d'important se produit chez l'un, il **l'annonce** (« le prix du poulet yassa a changé »), et les services concernés mettent à jour leur propre copie de l'information.

C'est comme dans une cuisine : le chef ne demande pas toutes les deux minutes s'il reste des oignons. C'est le commis qui prévient quand il n'y en a plus.

---

## 4. Les commandes (étape 2)

Une **commande** est une demande adressée à un service pour qu'il fasse quelque chose. Elle peut être acceptée ou refusée.

| Service | Commande | Ce qu'elle demande | État |
|---|---|---|---|
| Carte | Ouvrir un restaurant | Ajouter un restaurant au réseau | réalisée |
| Carte | Fermer un restaurant | Retirer un restaurant de la vente, temporairement ou définitivement | réalisée |
| Carte | Créer un plat | Ajouter un plat à la carte d'un restaurant, avec sa recette et son prix | réalisée |
| Carte | Modifier un prix | Changer le prix d'un plat | réalisée |
| Carte | Modifier une recette | Changer les ingrédients d'un plat (et donc ses allergènes) | réalisée |
| Commande | Passer une commande | Un client achète un ou plusieurs plats dans un restaurant | réalisée |
| Stock | Réceptionner une livraison | Ajouter un lot d'ingrédient, avec sa date de péremption | à faire |
| Commande | Annuler une commande | Un client ou le restaurant annule une commande | à faire |

**Format.** Une commande porte son nom, le service destinataire et ses données. Les prix sont en centimes et les quantités en grammes (des entiers, pour éviter toute erreur d'arrondi).

```json
{ "commande": "OuvrirRestaurant", "service": "Carte",
  "donnees": { "restaurant": "R01", "nom": "TableFlow Bastille", "ville": "Paris",
               "adresse": "12 rue de la Roquette", "sur_place": true, "livraison": true } }

{ "commande": "FermerRestaurant", "service": "Carte",
  "donnees": { "restaurant": "R10" } }

{ "commande": "CreerPlat", "service": "Carte",
  "donnees": { "plat": "P001", "nom": "Poulet yassa", "restaurant": "R01", "prix": 1450,
               "categorie": "plat",
               "recette": { "poulet": 200, "oignon": 150, "citron": 30, "riz": 150, "moutarde": 15 },
               "allergenes": ["moutarde"] } }

{ "commande": "ModifierPrix", "service": "Carte",
  "donnees": { "plat": "P001", "prix": 1500 } }

{ "commande": "ModifierRecette", "service": "Carte",
  "donnees": { "plat": "P004", "recette": { "mascarpone": 100, "biscuit": 40, "cafe": 30, "cacao": 5 },
               "allergenes": ["lait", "gluten"] } }

{ "commande": "PasserCommande", "service": "Commande",
  "donnees": { "restaurant": "R01", "client": "CLI-1",
               "lignes": [ { "plat": "P001", "quantite": 2 }, { "plat": "P004", "quantite": 1 } ],
               "allergies": ["arachide"] } }

{ "commande": "ReceptionnerLivraison", "service": "Stock",
  "donnees": { "restaurant": "R01", "ingredient": "poulet", "quantite": 5000, "peremption": "2026-12-14" } }

{ "commande": "AnnulerCommande", "service": "Commande",
  "donnees": { "commande": "C000001", "motif": "client absent" } }
```

**Quand une commande est-elle refusée ?** « Passer une commande » est refusée si le restaurant est fermé, si un plat n'est pas à sa carte, si un plat est indisponible, ou si un plat contient un allergène déclaré par le client. Une commande refusée n'est pas enregistrée et n'annonce rien.

## 5. Les agrégats (étape 3)

Un **agrégat** est l'ensemble des informations qu'un service garde ensemble, parce qu'elles forment un tout cohérent : on le lit et on le modifie d'un bloc.

| Agrégat | Service | Ce qu'il contient |
|---|---|---|
| **Restaurant** | Carte | Identifiant, nom, ville, adresse, modes de vente (sur place, livraison), statut (ouvert, fermé) |
| **Plat** | Carte | Nom, restaurant, prix, catégorie, recette (ingrédients et quantités), allergènes |
| **Stock d'un ingrédient** | Stock | Restaurant, ingrédient, quantité totale, lots et dates de péremption |
| **Commande** | Commande | Client, restaurant, plats achetés avec leur prix et leurs allergènes **au moment de l'achat**, total, statut |

```json
{ "restaurant": "R01", "nom": "TableFlow Bastille", "ville": "Paris",
  "adresse": "12 rue de la Roquette", "sur_place": true, "livraison": true, "statut": "ouvert" }

{ "plat": "P001", "nom": "Poulet yassa", "restaurant": "R01", "prix": 1450, "categorie": "plat",
  "recette": { "poulet": 200, "oignon": 150, "citron": 30, "riz": 150, "moutarde": 15 },
  "allergenes": ["moutarde"] }

{ "restaurant": "R01", "ingredient": "poulet", "total": 1200,
  "lots": [ { "lot": "L0019", "quantite": 500, "peremption": "2026-12-11" },
            { "lot": "L0020", "quantite": 700, "peremption": "2026-12-12" } ] }

{ "commande": "C000001", "client": "CLI-1", "restaurant": "R01", "horodatage": 1796910521,
  "lignes": [ { "plat": "P001", "nom": "Poulet yassa", "quantite": 2, "prix_unitaire": 1500, "allergenes": ["moutarde"] },
              { "plat": "P004", "nom": "Tiramisu", "quantite": 1, "prix_unitaire": 650, "allergenes": ["gluten", "lait", "oeuf"] } ],
  "allergies_declarees": [], "total": 3650, "statut": "acceptee", "motif": "" }
```

**Un restaurant, un seul propriétaire.** Le restaurant est utilisé par tous les services, mais seul le service Carte peut le créer ou le modifier. Commande et Anti-gaspi en gardent une copie, et tous les services utilisent le même identifiant de restaurant.

**Un choix important :** une commande garde une photo du prix et des allergènes au moment de l'achat. Si le prix ou la recette change le lendemain, la commande d'hier reste exacte. C'est indispensable pour la facturation, et surtout en cas de réaction allergique.

**Un plat appartient à un seul restaurant.** Le même plat vendu dans deux restaurants a deux identifiants (P001 à Paris, P016 à Lille), car son prix et son stock sont propres à chaque restaurant.

## 6. Les réplicats (étape 3)

Un **réplicat** est une copie, dans un service, d'une information qui appartient à un autre service.

| Information copiée | Propriétaire | Copiée dans | Pourquoi |
|---|---|---|---|
| Statut d'un restaurant (et son nom, côté Commande) | Carte | Commande, Anti-gaspi | Refuser une commande, ou ne pas conseiller un restaurant fermé |
| Nom, prix, allergènes d'un plat | Carte | Commande | Prendre une commande sans dépendre du service Carte |
| Disponibilité d'un plat | Stock | Commande | Refuser immédiatement un plat épuisé |
| Recette d'un plat | Carte | Stock, Anti-gaspi | Savoir quels ingrédients retirer, et quels plats écoulent un ingrédient |
| Lots et dates de péremption | Stock | Anti-gaspi | Savoir ce qui va périmer, sans lire les données du Stock |

La copie n'est jamais modifiée directement par le service qui la détient : elle est uniquement mise à jour par les annonces du service propriétaire. Chaque service ne copie que ce dont il a besoin. Par exemple, la copie d'un plat côté Commande, avec l'origine de chaque champ :

```jsonc
{ "plat": "P001",
  "nom": "Poulet yassa",          // Carte
  "restaurant": "R01",            // Carte
  "prix": 1450,                   // Carte
  "allergenes": ["moutarde"],     // Carte
  "disponible": true }            // Stock
```

Pas de recette ici : Commande n'en a pas besoin pour accepter ou refuser une commande.

## 7. Les événements (étape 4)

Un **événement** est l'annonce d'un fait qui s'est produit. Il est défini par son émetteur, ses destinataires, la donnée modifiée et sa nouvelle valeur.

| Événement | Émetteur | Destinataires | Donnée concernée | Effet |
|---|---|---|---|---|
| RestaurantOuvert | Carte | Commande, Anti-gaspi | Le restaurant | **Crée** les copies du restaurant |
| RestaurantFerme | Carte | Commande, Anti-gaspi | Le statut | Plus de commandes ni de conseils |
| PlatCree | Carte | Commande, Stock, Anti-gaspi | Le plat complet | **Crée** les copies du plat |
| PrixModifie | Carte | Commande | Le prix | Met à jour la copie |
| RecetteModifiee | Carte | Commande, Stock, Anti-gaspi | La recette et les allergènes | Met à jour les copies |
| CommandePassee | Commande | Stock | Les plats vendus | Le stock diminue |
| PlatIndisponible | Stock | Commande | La disponibilité | Le plat ne peut plus être commandé |
| PlatDisponible | Stock | Commande | La disponibilité | Le plat peut de nouveau être commandé |
| StockInsuffisant | Stock | Commande | La commande et ce qui manque | La commande est annulée (voir plus bas) |
| LotRecu | Stock | Anti-gaspi | Le lot complet | **Crée** la copie du lot |
| StockConsomme | Stock | Anti-gaspi | Les lots touchés et ce qu'il en reste, les plats servis | Met à jour les copies, compte les ventes |
| StockReinitialise | Stock | Anti-gaspi | Le restaurant | Efface les copies des lots avant un rechargement |

**Format.** Un événement porte son type et ses données. Exemples d'un événement qui crée un réplicat, puis d'événements qui le mettent à jour :

```json
{ "type": "PlatCree",
  "donnees": { "plat": "P001", "nom": "Poulet yassa", "restaurant": "R01", "prix": 1450, "categorie": "plat",
               "recette": { "poulet": 200, "oignon": 150, "citron": 30, "riz": 150, "moutarde": 15 },
               "allergenes": ["moutarde"] } }

{ "type": "PrixModifie",
  "donnees": { "plat": "P001", "prix": 1500 } }

{ "type": "PlatIndisponible",
  "donnees": { "plat": "P001", "restaurant": "R01" } }

{ "type": "CommandePassee",
  "donnees": { "commande": "C000001", "restaurant": "R01", "client": "CLI-1", "total": 3650, "horodatage": 1796910521,
               "lignes": [ { "plat": "P001", "quantite": 2, "prix_unitaire": 1500 },
                           { "plat": "P004", "quantite": 1, "prix_unitaire": 650 } ] } }

{ "type": "StockConsomme",
  "donnees": { "commande": "C000001", "restaurant": "R01", "horodatage": 1796910521,
               "plats": { "P001": 2, "P004": 1 },
               "lots": [ { "lot": "L0019", "ingredient": "poulet", "pris": 400, "reste": 100 },
                         { "lot": "L0011", "ingredient": "mascarpone", "pris": 80, "reste": 1680 } ] } }

{ "type": "StockInsuffisant",
  "donnees": { "commande": "C000004", "restaurant": "R01", "manquants": { "poulet": 200 } } }
```

Dans `StockConsomme`, la liste `lots` est raccourcie ici (les autres ingrédients sont omis). Elle donne la quantité **restante** de chaque lot (`reste`), pas seulement ce qui a été retiré. La raison est expliquée à la section 9.

### Ce que nous acceptons

Entre le moment où un événement est annoncé et celui où il est pris en compte, il s'écoule un très court délai. Pendant ce délai, un client pourrait commander le dernier poulet yassa juste avant qu'il soit marqué indisponible. Nous acceptons ce risque, très rare, en échange de services autonomes.

Voici comment nous le gérons. Commande accepte d'après sa copie. Le Stock, au moment de retirer les ingrédients, constate qu'il en manque. Il annonce `StockInsuffisant`, et Commande passe la commande en « annulée » avec le motif (« stock insuffisant : poulet (200 g) »). La commande n'est pas effacée : on garde la trace de ce qui s'est passé pour prévenir le client. C'est une **compensation** : on corrige après coup au lieu de bloquer tout le monde avant.

## 8. La projection : le service Anti-gaspi (étape 6)

Une **projection** transforme des données existantes pour répondre à une nouvelle question. Ici, la question du gérant est :

> « Quels plats dois-je mettre en avant, et combien de portions dois-je en vendre, pour ne pas jeter mes produits ? »

Pour y répondre, le service Anti-gaspi croise :

1. les lots qui périment bientôt (annoncés par le Stock : `LotRecu`, `StockConsomme`) ;
2. les plats qui utilisent ces ingrédients (annoncés par la Carte : `PlatCree`, `RecetteModifiee`) ;
3. les ventes habituelles de ces plats, sur les 7 derniers jours (tirées de `StockConsomme`).

Anti-gaspi **ne lit jamais les données des autres services** : il construit sa propre copie à partir des annonces. Il ne possède rien. Si on efface toutes ses données, il les reconstruit à l'identique en relisant l'historique des annonces.

**Pourquoi compter les ventes sur `StockConsomme` plutôt que sur `CommandePassee` ?** `StockConsomme` n'est annoncé que pour les commandes réellement servies. Une commande annulée faute de stock ne doit pas gonfler les « ventes habituelles ».

### L'agrégat produit : le rapport du jour

Il est produit chaque jour, pour chaque restaurant ouvert, et gardé pour l'historique.

```json
{ "restaurant": "R01", "date": "2026-12-10", "horizon_jours": 1,
  "ingredients_a_ecouler": [
    { "ingredient": "mozzarella", "quantite": 1250, "peremption": "2026-12-10", "lots": ["L0014"] },
    { "ingredient": "crevette",   "quantite": 1490, "peremption": "2026-12-11", "lots": ["L0009"] } ],
  "plats_a_pousser": [
    { "plat": "P003", "nom": "Pad thaï", "ingredients": ["crevette"],
      "portions_visees": 6, "ventes_habituelles": 0.0, "portions_en_plus": 6 },
    { "plat": "P002", "nom": "Pizza margherita", "ingredients": ["mozzarella"],
      "portions_visees": 5, "ventes_habituelles": 0.0, "portions_en_plus": 5 } ],
  "deja_perdu": [] }
```

| Champ | Signification |
|---|---|
| `ingredients_a_ecouler` | lots qui périment d'ici `horizon_jours` jours (0 = ce soir) |
| `portions_visees` | de quoi écouler l'ingrédient, partagé à parts égales entre les plats qui l'utilisent, **sans dépasser ce que le stock permet de cuisiner** (les autres ingrédients du plat doivent suivre) |
| `ventes_habituelles` | portions servies par jour en moyenne, sur les 7 derniers jours |
| `portions_en_plus` | effort à faire par rapport à une journée normale : c'est le plat à mettre en avant |
| `deja_perdu` | lots déjà périmés : le gaspillage qu'on n'a pas pu éviter |

### La requête

Pour un restaurant et un jour donnés :

1. **Lots à risque** : les lots dont la date de péremption est entre aujourd'hui et aujourd'hui + horizon. Les lots sont rangés par date dans un index trié, donc c'est une seule lecture par plage (`ZRANGE antigaspi:R01:peremption <aujourd'hui> <aujourd'hui + horizon> BYSCORE`).
2. **Plats concernés** : les plats du restaurant dont la recette contient un ingrédient à risque.
3. **Portions visées** par plat : `quantité à risque / (grammes par portion × nombre de plats qui l'utilisent)`, arrondi au-dessus, puis plafonné par le nombre de portions réellement faisables avec le stock non périmé.
4. **Ventes habituelles** : somme des ventes des 7 derniers jours, divisée par le nombre de jours qui ont eu des ventes.
5. Tri des plats par `portions_en_plus` décroissant.

```bash
python -m services.antigaspi rapport R01               # lots qui périment ce soir ou demain
python -m services.antigaspi rapport --horizon 3       # tous les restaurants ouverts, sur 3 jours
```

## 9. Les patterns : outbox et idempotence (étape 7)

### Outbox : modifier une donnée et l'annoncer de façon atomique

Le risque : un service modifie sa donnée, puis plante avant d'avoir publié l'événement. Les autres ne le sauront jamais, et leurs copies resteront fausses pour toujours.

Notre solution : **la donnée et l'événement sont écrits ensemble, en une seule opération atomique** (tout passe, ou rien). C'est possible parce que le bus d'événements vit dans la même base que les données : le journal des événements joue lui-même le rôle de la table « outbox ».

| Où | Donnée modifiée | Événement publié avec | Mécanisme |
|---|---|---|---|
| Carte, toutes les commandes | restaurant, plat, prix, recette | RestaurantOuvert, PlatCree, PrixModifie... | transaction `MULTI/EXEC` |
| Commande, passer une commande | la commande | CommandePassee | transaction `MULTI/EXEC` |
| Stock, retrait des ingrédients | les lots et les totaux | StockConsomme ou StockInsuffisant | script Lua |
| Stock, changement de disponibilité | les plats indisponibles | PlatIndisponible, PlatDisponible | transaction `MULTI/EXEC` |
| Stock, chargement du stock | tous les lots d'un restaurant | StockReinitialise, LotRecu | transaction `MULTI/EXEC` |

### Idempotence : un événement traité deux fois ne fait pas de dégât

Le risque : un service traite un événement, puis plante avant de confirmer qu'il l'a traité. Au redémarrage, il le reçoit **une deuxième fois**. Si l'événement « retirer 400 g de poulet » est appliqué deux fois, le stock devient faux.

Notre règle : **chaque traitement d'événement doit pouvoir être rejoué sans changer le résultat.** Nous avons choisi où et comment, cas par cas :

| Où | Le danger | La solution |
|---|---|---|
| Stock, retrait des ingrédients | retirer deux fois la même commande | le script note chaque commande traitée (acceptée ou refusée) et ne fait rien la deuxième fois |
| Anti-gaspi, comptage des ventes | compter deux fois les mêmes portions | même principe : une commande déjà comptée est ignorée |
| Anti-gaspi, copie des lots | soustraire deux fois | `StockConsomme` donne la quantité **restante**, pas la quantité retirée : la réécrire deux fois donne le même résultat |
| Commande, copie d'un plat | un `PlatCree` rejoué remet en vente un plat épuisé | la disponibilité n'est écrite que si elle n'existe pas encore (`HSETNX`) |
| Tous les réplicats | doublons dans les copies | on remplace la copie (effacer puis réécrire), on n'ajoute jamais par-dessus |

Un test automatique rejoue **tout** l'historique des événements une seconde fois et vérifie que les données des services n'ont pas changé d'un octet.

## 10. Réalisation technique

### Choix de la base de données

**Tout est dans Redis**, y compris le bus d'événements. Le plan initial prévoyait MongoDB pour Carte et Commande, Redpanda pour le bus et une collection time-series MongoDB pour Anti-gaspi. Nous avons tout construit d'abord sur Redis :

- une seule base à installer et à faire tourner ;
- les patterns outbox sont simples : la donnée et l'événement sont dans la même base, donc dans la même transaction ;
- les structures de Redis couvrent nos besoins : Hash pour un objet, Set pour une liste sans doublon (allergènes), Sorted Set pour un classement par date (péremption), Stream pour le journal d'événements.

**La frontière entre services, c'est le préfixe des clés** : un service n'écrit et ne lit que sous le sien (`carte:*`, `stock:*`, `commande:*`, `antigaspi:*`). Le jour où un service change de base, seul son module change.

### Le bus d'événements

Le bus est un **Redis Stream**, `bus:evenements`. C'est un journal : les événements y restent dans l'ordre, ils ne disparaissent pas une fois lus. Chaque service y lit à son rythme grâce à un **groupe de consommateurs**, et Redis retient où chacun en est. Un service qui démarre en retard, ou dont on a effacé les données, relit tout l'historique.

### Schéma des clés (extrait)

Convention : `service:entité:id`.

```
carte:restaurant:R01                 Hash    nom, ville, adresse, sur_place, livraison, statut
carte:plat:P001                      Hash    nom, restaurant, prix (centimes), categorie
carte:plat:P001:recette              Hash    ingrédient -> grammes
carte:plat:P001:allergenes           Set

stock:R01                            Hash    ingrédient -> total en grammes
stock:R01:lot:L0001                  Hash    restaurant, ingredient, quantite, peremption
stock:R01:poulet:lots                ZSet    lots de l'ingrédient, score = date de péremption
stock:R01:peremption                 ZSet    tous les lots du restaurant, score = date de péremption
stock:R01:commandes_traitees         Set     idempotence

commande:plat:P001                   Hash    réplicat : nom, restaurant, prix, disponible
commande:commande:C000001            Hash    la commande, lignes en JSON (lue d'un bloc, ne change plus)

antigaspi:R01:lot:L0001              Hash    réplicat du lot
antigaspi:R01:peremption             ZSet    réplicat de l'index de péremption
antigaspi:R01:ventes:2026-12-10      Hash    plat -> portions servies ce jour-là
antigaspi:R01:rapport:2026-12-10     String  le rapport du jour (JSON)

bus:evenements                       Stream  type, donnees (JSON)
```

Le schéma complet est dans `CLAUDE.md`.

### Organisation du code

```
docker-compose.yml          Redis 7.4 et Redis Insight
seed/                       10 restaurants (R01 à R10, R10 fermé) et 31 plats
scripts/                    scripts Lua : retrait d'une commande, purge des lots périmés
services/                   bus.py, carte.py, commande.py, stock.py, antigaspi.py, seed_stock.py
tests/                      43 tests pytest de bout en bout
```

### Lancer le projet

Depuis la racine du dépôt, avec un environnement virtuel Python activé :

```bash
pip install -r requirements.txt
docker compose up -d

# Données de départ
docker exec nosql-redis sh -c "redis-cli < /seed/restaurants.txt"
docker exec nosql-redis sh -c "redis-cli < /seed/plats.txt"
python -m services.carte rejouer          # annonce les restaurants et plats des seeds
python -m services.seed_stock             # génère le stock (dates à partir d'aujourd'hui)
python -m services.commande --une-fois    # chaque service lit le bus et construit ses copies
python -m services.stock --une-fois
python -m services.antigaspi --une-fois

# Utilisation
python -m services.carte prix P001 1500
python -m services.commande passer R01 CLI-1 P001:2 P004:1 --allergies arachide
python -m services.commande voir C000001
python -m services.antigaspi rapport R01
```

Sans `--une-fois`, chaque service écoute le bus en continu.

**Selon ton terminal :**

| Terminal | Piège | Solution |
|---|---|---|
| Git Bash (Windows) | convertit `/scripts` en `C:/Program Files/Git/scripts` | écrire `//scripts`, ou `export MSYS_NO_PATHCONV=1` dans `~/.bashrc` |
| PowerShell | mange la virgule seule de `redis-cli --eval script , args` | l'écrire entre guillemets : `','` |
| Mac / Linux | aucun | |

### Tests

```bash
python -m pytest -q        # 43 tests, environ une minute
```

Les tests tournent sur un Redis jetable (port 6390), lancé et supprimé automatiquement avec Docker. Ils refusent le port 6379 pour ne jamais effacer le Redis de travail. Ils couvrent les refus de commande, l'épuisement d'un ingrédient, la compensation, la péremption, le rejeu des événements, la reconstruction d'Anti-gaspi et la cohérence entre totaux et lots.

### Limites connues

- **Redis Cluster** : les scripts Lua construisent eux-mêmes certains noms de clés. C'est correct sur un Redis seul, interdit sur un cluster (il faudrait déclarer les clés et les regrouper avec des hash tags `{R01}`).
- **Croissance sans fin** : le journal d'événements et la liste des commandes traitées grandissent indéfiniment. Il faudrait une durée de rétention (`XTRIM`, expiration).
- **`RecetteModifiee` ne précise pas le restaurant** : Stock et Anti-gaspi le retrouvent en parcourant leurs propres clés.
- **Lots périmés** : ils sont ignorés pour les commandes et signalés par Anti-gaspi, mais pas encore retirés par un passage quotidien (le script de purge existe, il n'est pas planifié).

## 11. Les données utilisées

- **Restaurants et plats :** 10 restaurants dans 4 villes et 31 plats, écrits par nos soins (`seed/`). Les allergènes sont saisis à la main. L'import depuis Open Food Facts, une base ouverte de produits alimentaires, était prévu mais n'est pas réalisé.
- **Stock :** généré à chaque lancement (`seed_stock`), avec des dates de péremption calculées à partir du jour même, pour que le frais ne soit jamais déjà périmé.
- **Commandes :** passées à la main ou par les tests. Le générateur d'un mois d'activité simulée (pics à midi et le soir) n'est pas réalisé.

## 12. Organisation de l'équipe

| Membre | Responsabilité |
|---|---|
| 1 | Service Carte (restaurants et plats) et import des données Open Food Facts |
| 2 | Service Stock |
| 3 | Service Commande et génération des données de test |
| 4 | Communication entre services, service Anti-gaspi, documentation |

La définition des commandes et des agrégats est faite **par toute l'équipe ensemble**, car tout le reste du projet en dépend.

## 13. Étapes du projet

- [x] Choix du sujet et description du projet
- [x] Définition des commandes (format détaillé)
- [x] Définition des agrégats (format détaillé)
- [x] Définition des événements et des réplicats
- [x] Définition de la projection Anti-gaspi
- [x] Choix des bases de données et mise en place
- [x] Réalisation des services
- [x] Patterns outbox et idempotence
- [ ] Commandes « Réceptionner une livraison » et « Annuler une commande »
- [ ] Tests sur un mois d'activité simulée
