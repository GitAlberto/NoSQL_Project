"""Service Stock : propriétaire des lots, des quantités et des dates de péremption.

Ce module n'écrit et ne lit QUE sous stock:*. Ce qu'il sait des plats (leurs
recettes) lui vient du bus, et il en garde une copie :
    stock:R01:plat:P001:recette      Hash : ingrédient -> grammes
    stock:R01:plats                  Set  : les plats du resto
Ses propres données de suivi :
    stock:R01:plats_indisponibles    Set  : plats déjà annoncés indisponibles
    stock:R01:commandes_traitees     Set  : commandes déjà vues (idempotence)

Ce qu'il écoute : PlatCree, RecetteModifiee, CommandePassee.
Ce qu'il publie : PlatIndisponible, PlatDisponible, StockInsuffisant, StockConsomme
(ces deux derniers depuis le script Lua), StockReinitialise et LotRecu (seed_stock).

Pourquoi c'est Stock qui annonce "plat indisponible", et pas Commande qui le
calcule ? Pour le calculer, Commande devrait lire les lots, c'est-à-dire les
données d'un autre service. Stock est le seul à savoir ce qu'il reste : il
publie le verdict, Commande garde juste un drapeau "disponible".

Usage :
    python -m services.stock             écoute le bus en continu (Ctrl+C pour arrêter)
    python -m services.stock --une-fois  traite ce qui attend, puis s'arrête
    python -m services.stock verifier    réévalue tous les plats (après seed_stock)
"""

import json
import logging
import sys
from collections import defaultdict
from pathlib import Path

import redis

from services import bus
from services.config import connexion

GROUPE = "stock"
SCRIPT_CONSOMMER = Path(__file__).resolve().parent.parent / "scripts" / "consommer_commande.lua"

log = logging.getLogger("stock")


def aujourdhui(r: redis.Redis) -> int:
    """Minuit UTC d'aujourd'hui, d'après l'horloge du serveur Redis.

    Même horloge que les scripts Lua : si on prenait celle du PC, Python et Lua
    pourraient ne pas être d'accord sur "périmé" autour de minuit.
    """
    t = r.time()[0]
    return t - t % 86400


# ------------------------------------------------------------- disponibilité

def quantites_disponibles(r: redis.Redis, resto: str, ingredients: set[str]) -> dict[str, int]:
    """Grammes encore consommables par ingrédient : seuls les lots non périmés comptent.

    On ne lit pas le total stock:R01 : il inclut les lots périmés tant que la
    purge n'est pas passée. On applique la même règle que le script Lua, sinon
    on annoncerait "disponible" un plat que le Lua refuserait.
    """
    jour = aujourdhui(r)
    ingredients = sorted(ingredients)
    with r.pipeline(transaction=False) as p:  # un seul aller-retour réseau
        for ingredient in ingredients:
            p.zrange(f"stock:{resto}:{ingredient}:lots", jour, "+inf", byscore=True)
        lots_par_ingredient = p.execute()

    with r.pipeline(transaction=False) as p:
        for lots in lots_par_ingredient:
            for lot in lots:
                p.hget(f"stock:{resto}:lot:{lot}", "quantite")
        quantites = iter(p.execute())

    return {ing: sum(int(next(quantites) or 0) for _ in lots)
            for ing, lots in zip(ingredients, lots_par_ingredient)}


def annoncer(r: redis.Redis, resto: str, plat: str, faisable: bool) -> bool:
    """Publie PlatDisponible / PlatIndisponible si l'état du plat a changé.

    Le Set plats_indisponibles retient ce qui a déjà été annoncé : on ne publie
    qu'au changement, pas à chaque vérification.
    Mise à jour du Set + publication dans la même transaction (comme Carte) :
    jamais l'un sans l'autre. WATCH protège contre un "verifier" lancé en même
    temps que le service : si le Set bouge entre la lecture et l'écriture, on recommence.
    Renvoie True si un événement a été publié.
    """
    cle = f"stock:{resto}:plats_indisponibles"
    with r.pipeline() as p:
        while True:
            try:
                p.watch(cle)
                deja_indisponible = p.sismember(cle, plat)
                if faisable != deja_indisponible:
                    return False  # rien n'a changé
                p.multi()
                if faisable:
                    p.srem(cle, plat)
                    p.xadd(bus.STREAM, bus.preparer("PlatDisponible", {"plat": plat, "restaurant": resto}))
                else:
                    p.sadd(cle, plat)
                    p.xadd(bus.STREAM, bus.preparer("PlatIndisponible", {"plat": plat, "restaurant": resto}))
                p.execute()
                return True
            except redis.WatchError:
                continue


def verifier_disponibilite(r: redis.Redis, resto: str, plats: list[str] | None = None) -> list[str]:
    """Réévalue les plats d'un resto (tous par défaut) et annonce les changements.

    Un plat est faisable s'il y a assez de chaque ingrédient pour UNE portion.
    Renvoie les annonces faites, ex. ["P001 indisponible"].
    """
    plats = sorted(plats if plats is not None else r.smembers(f"stock:{resto}:plats"))
    recettes = {p: {k: int(v) for k, v in r.hgetall(f"stock:{resto}:plat:{p}:recette").items()}
                for p in plats}
    besoin = set().union(*recettes.values()) if recettes else set()
    dispo = quantites_disponibles(r, resto, besoin)

    annonces = []
    for plat, recette in recettes.items():
        faisable = all(dispo.get(ing, 0) >= g for ing, g in recette.items())
        if annoncer(r, resto, plat, faisable):
            annonces.append(f"{plat} {'disponible' if faisable else 'indisponible'}")
    return annonces


def restos_connus(r: redis.Redis) -> list[str]:
    """Les restos dont Stock a reçu au moins un plat (d'après ses réplicats)."""
    return sorted(cle.split(":")[1] for cle in r.scan_iter("stock:*:plats", count=500))


# ------------------------------------------------------------------ handlers

def plat_cree(r: redis.Redis, d: dict) -> None:
    """Copie la recette (seule chose dont Stock a besoin), puis vérifie le plat."""
    resto, plat = d["restaurant"], d["plat"]
    with r.pipeline(transaction=True) as tx:
        # DEL puis HSET : rejouer l'événement donne le même résultat (idempotent)
        tx.delete(f"stock:{resto}:plat:{plat}:recette")
        tx.hset(f"stock:{resto}:plat:{plat}:recette", mapping=d["recette"])
        tx.sadd(f"stock:{resto}:plats", plat)
        tx.execute()
    verifier_disponibilite(r, resto, [plat])


def recette_modifiee(r: redis.Redis, d: dict) -> None:
    """Remplace la copie de la recette, puis revérifie le plat.

    L'événement ne dit pas à quel resto appartient le plat : on le retrouve en
    cherchant la copie de sa recette (limite connue, voir CLAUDE.md).
    """
    plat = d["plat"]
    cles = list(r.scan_iter(f"stock:*:plat:{plat}:recette", count=500))
    if not cles:
        log.warning("RecetteModifiee pour %s, plat inconnu de Stock : ignoré", plat)
        return
    resto = cles[0].split(":")[1]
    with r.pipeline(transaction=True) as tx:
        tx.delete(cles[0])
        tx.hset(cles[0], mapping=d["recette"])
        tx.execute()
    verifier_disponibilite(r, resto, [plat])


def commande_passee(r: redis.Redis, d: dict) -> None:
    """Retire du stock les ingrédients de la commande, en tout ou rien.

    Si le stock ne suffit pas (Commande a accepté d'après une copie en retard),
    on publie StockInsuffisant et Commande annule : c'est la compensation.
    """
    resto, commande = d["restaurant"], d["commande"]

    # Agréger d'abord : P001 x2 et P016 x1 utilisent tous deux du poulet,
    # le Lua doit vérifier le besoin TOTAL en poulet, pas plat par plat.
    besoins: dict[str, int] = defaultdict(int)
    for ligne in d["lignes"]:
        recette = r.hgetall(f"stock:{resto}:plat:{ligne['plat']}:recette")
        if not recette:
            # Ne devrait pas arriver : le bus est ordonné, PlatCree passe avant
            # toute commande de ce plat. Si ça arrive, c'est un bug : on plante
            # sans acquitter, pour que l'événement soit retraité après correction.
            raise RuntimeError(f"{commande} : recette de {ligne['plat']} inconnue de Stock")
        for ingredient, grammes in recette.items():
            besoins[ingredient] += int(grammes) * int(ligne["quantite"])

    # Le contexte est recopié tel quel dans StockConsomme : Anti-gaspi compte ainsi
    # les ventes réellement servies, au jour de la commande (pas du traitement).
    plats: dict[str, int] = defaultdict(int)
    for ligne in d["lignes"]:
        plats[ligne["plat"]] += int(ligne["quantite"])
    contexte = json.dumps({"horodatage": d["horodatage"], "plats": plats})

    args = [commande, resto, "", contexte]  # "" : le Lua prend l'heure du serveur
    for ingredient, grammes in sorted(besoins.items()):
        args += [ingredient, grammes]
    # Le Lua publie lui-même StockConsomme ou StockInsuffisant (pattern outbox)
    resultat = r.register_script(SCRIPT_CONSOMMER.read_text(encoding="utf-8"))(args=args)
    if resultat[0] == "refusee":
        log.info("%s refusée par Stock : %s", commande, resultat[1])

    # Le retrait a pu rendre d'autres plats infaisables (ex. plus assez de poulet)
    verifier_disponibilite(r, resto)


HANDLERS = {
    "PlatCree": plat_cree,
    "RecetteModifiee": recette_modifiee,
    "CommandePassee": commande_passee,
}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    r = connexion()
    if len(sys.argv) > 1 and sys.argv[1] == "verifier":
        for resto in restos_connus(r):
            for annonce in verifier_disponibilite(r, resto):
                print(f"{resto} : {annonce}")
        print("Vérification terminée")
    else:
        try:
            n = bus.ecouter(r, GROUPE, "stock-1", HANDLERS, une_fois="--une-fois" in sys.argv)
            print(f"{n} événements traités")
        except KeyboardInterrupt:
            print("Arrêt du service Stock")
