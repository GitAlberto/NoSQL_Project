"""Service Carte : propriétaire des restaurants et des plats.

Chaque commande (au sens du README) fait deux choses :
1. modifier les données de Carte (carte:*)
2. publier l'événement qui prévient les autres services

Ces deux écritures sont faites dans UNE transaction Redis (MULTI/EXEC) :
soit les deux passent, soit aucune. Sans ça, un plantage entre les deux
laisserait un prix modifié dans Carte sans que Commande ne le sache jamais.
On peut le faire ici parce que les données et le bus vivent dans le même Redis.

Usage en ligne de commande :
    python -m services.carte rejouer
        Publie un événement de création pour chaque restaurant et chaque plat
        déjà présents dans carte:* (chargés par les seeds, donc sans événement).
    python -m services.carte prix P001 1500
        Change le prix d'un plat (en centimes).
"""

import sys

import redis

from services import bus
from services.config import connexion


# ---------------------------------------------------------------- restaurants

def ouvrir_restaurant(r: redis.Redis, resto: str, nom: str, ville: str, adresse: str,
                      sur_place: bool, livraison: bool) -> None:
    """Commande "Ouvrir un restaurant"."""
    if r.exists(f"carte:restaurant:{resto}"):
        raise ValueError(f"Le restaurant {resto} existe déjà")

    donnees = {"restaurant": resto, "nom": nom, "ville": ville, "adresse": adresse,
               "sur_place": int(sur_place), "livraison": int(livraison), "statut": "ouvert"}

    with r.pipeline(transaction=True) as tx:  # MULTI ... EXEC
        tx.hset(f"carte:restaurant:{resto}", mapping={k: v for k, v in donnees.items() if k != "restaurant"})
        tx.sadd("carte:restaurants", resto)
        tx.xadd(bus.STREAM, bus.preparer("RestaurantOuvert", donnees))
        tx.execute()


def fermer_restaurant(r: redis.Redis, resto: str) -> None:
    """Commande "Fermer un restaurant"."""
    if not r.exists(f"carte:restaurant:{resto}"):
        raise ValueError(f"Restaurant inconnu : {resto}")

    with r.pipeline(transaction=True) as tx:
        tx.hset(f"carte:restaurant:{resto}", "statut", "ferme")
        tx.xadd(bus.STREAM, bus.preparer("RestaurantFerme", {"restaurant": resto, "statut": "ferme"}))
        tx.execute()


# ---------------------------------------------------------------------- plats

def creer_plat(r: redis.Redis, plat: str, nom: str, resto: str, prix: int, categorie: str,
               recette: dict[str, int], allergenes: list[str]) -> None:
    """Commande "Créer un plat". prix en centimes, recette en grammes."""
    if r.exists(f"carte:plat:{plat}"):
        raise ValueError(f"Le plat {plat} existe déjà")
    if not r.exists(f"carte:restaurant:{resto}"):
        raise ValueError(f"Restaurant inconnu : {resto}")

    donnees = {"plat": plat, "nom": nom, "restaurant": resto, "prix": prix,
               "categorie": categorie, "recette": recette, "allergenes": allergenes}

    with r.pipeline(transaction=True) as tx:
        tx.hset(f"carte:plat:{plat}", mapping={"nom": nom, "restaurant": resto,
                                               "prix": prix, "categorie": categorie})
        tx.hset(f"carte:plat:{plat}:recette", mapping=recette)
        if allergenes:  # SADD sans membre est une erreur Redis
            tx.sadd(f"carte:plat:{plat}:allergenes", *allergenes)
        tx.sadd(f"carte:restaurant:{resto}:plats", plat)
        tx.xadd(bus.STREAM, bus.preparer("PlatCree", donnees))
        tx.execute()


def modifier_prix(r: redis.Redis, plat: str, prix: int) -> None:
    """Commande "Modifier un prix"."""
    if not r.exists(f"carte:plat:{plat}"):
        raise ValueError(f"Plat inconnu : {plat}")
    if prix <= 0:
        raise ValueError("Le prix doit être positif (en centimes)")

    with r.pipeline(transaction=True) as tx:
        tx.hset(f"carte:plat:{plat}", "prix", prix)
        tx.xadd(bus.STREAM, bus.preparer("PrixModifie", {"plat": plat, "prix": prix}))
        tx.execute()


def modifier_recette(r: redis.Redis, plat: str, recette: dict[str, int], allergenes: list[str]) -> None:
    """Commande "Modifier une recette" : remplace la recette et les allergènes."""
    if not r.exists(f"carte:plat:{plat}"):
        raise ValueError(f"Plat inconnu : {plat}")

    with r.pipeline(transaction=True) as tx:
        # DEL puis réécriture : on remplace, on ne fusionne pas avec l'ancienne recette.
        tx.delete(f"carte:plat:{plat}:recette", f"carte:plat:{plat}:allergenes")
        tx.hset(f"carte:plat:{plat}:recette", mapping=recette)
        if allergenes:
            tx.sadd(f"carte:plat:{plat}:allergenes", *allergenes)
        tx.xadd(bus.STREAM, bus.preparer("RecetteModifiee",
                                         {"plat": plat, "recette": recette, "allergenes": allergenes}))
        tx.execute()


# ------------------------------------------------------------------- rattrapage

def rejouer(r: redis.Redis) -> int:
    """Publie les événements de création pour les données chargées par les seeds.

    Les seeds écrivent directement dans carte:* sans passer par les commandes,
    donc aucun événement n'a été publié et les autres services ne savent rien.
    Cette fonction "raconte" à nouveau l'existant sur le bus.
    À lancer une seule fois, juste après le chargement des seeds.
    """
    publies = 0
    for resto in sorted(r.smembers("carte:restaurants")):
        infos = r.hgetall(f"carte:restaurant:{resto}")
        statut = infos.get("statut", "ouvert")
        bus.publier(r, "RestaurantOuvert", {
            "restaurant": resto, "nom": infos["nom"], "ville": infos["ville"],
            "adresse": infos["adresse"], "sur_place": int(infos["sur_place"]),
            "livraison": int(infos["livraison"]), "statut": "ouvert"})
        publies += 1
        if statut == "ferme":  # ex. R10 : ouvert un jour, fermé depuis
            bus.publier(r, "RestaurantFerme", {"restaurant": resto, "statut": "ferme"})
            publies += 1

        for plat in sorted(r.smembers(f"carte:restaurant:{resto}:plats")):
            p = r.hgetall(f"carte:plat:{plat}")
            bus.publier(r, "PlatCree", {
                "plat": plat, "nom": p["nom"], "restaurant": resto, "prix": int(p["prix"]),
                "categorie": p["categorie"],
                "recette": {k: int(v) for k, v in r.hgetall(f"carte:plat:{plat}:recette").items()},
                "allergenes": sorted(r.smembers(f"carte:plat:{plat}:allergenes"))})
            publies += 1
    return publies


if __name__ == "__main__":
    r = connexion()
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "rejouer":
        print(f"{rejouer(r)} événements publiés")
    elif action == "prix" and len(sys.argv) == 4:
        modifier_prix(r, sys.argv[2], int(sys.argv[3]))
        print(f"Prix de {sys.argv[2]} : {sys.argv[3]} centimes")
    else:
        print(__doc__)
