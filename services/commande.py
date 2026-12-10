"""Service Commande : prend les commandes des clients, et tient à jour ses copies.

Ce module n'écrit JAMAIS ailleurs que dans commande:*, et ne lit jamais carte:*
ni stock:*. Tout ce qu'il sait des restaurants et des plats lui vient du bus.

Ce qu'il copie (section 6 du README), et seulement ça :
    commande:restaurant:R01          Hash : nom, statut
    commande:plat:P001               Hash : nom, restaurant, prix, disponible
    commande:plat:P001:allergenes    Set
    commande:restaurant:R01:plats    Set  : la carte du restaurant

Ce qu'il possède :
    commande:compteur                String : dernier numéro attribué
    commande:commande:C000001        Hash   : la commande, figée au moment de l'achat
    commande:restaurant:R01:commandes ZSet  : commandes du resto, score = horodatage

Chaque handler ne touche QUE les champs dont l'émetteur est propriétaire :
"PrixModifie" (Carte) ne touche pas à "disponible" (Stock), et inversement.
Chaque handler doit pouvoir être rejoué sans dégât (voir bus.ecouter).

Usage :
    python -m services.commande             écoute le bus en continu (Ctrl+C pour arrêter)
    python -m services.commande --une-fois  traite ce qui attend, puis s'arrête
    python -m services.commande passer R01 CLI-1 P001:2 P004:1 [--allergies arachide,gluten]
    python -m services.commande voir C000001
"""

import argparse
import json
import logging
import time

import redis

from services import bus
from services.config import connexion

GROUPE = "commande"


# ------------------------------------------------------------ passer commande

class CommandeRefusee(Exception):
    """La commande ne respecte pas une règle métier. Rien n'a été écrit."""


def passer_commande(r: redis.Redis, resto: str, client: str, lignes: dict[str, int],
                    allergies: list[str] | None = None) -> str:
    """Commande "Passer une commande". Renvoie le numéro de la commande acceptée.

    lignes    : plat -> quantité, ex. {"P001": 2, "P004": 1}
    allergies : allergènes déclarés par le client

    La décision se prend uniquement sur les copies locales : Commande ne demande
    rien à Carte ni à Stock au moment de la commande. Si sa copie est en retard,
    Stock s'en rendra compte et publiera StockInsuffisant (voir le handler plus bas).

    Lève CommandeRefusee si la commande enfreint une règle. Une commande refusée
    n'est pas enregistrée : elle n'a jamais existé pour le réseau.
    """
    if not lignes:
        raise CommandeRefusee("commande vide")
    if any(q <= 0 for q in lignes.values()):
        raise CommandeRefusee("quantité nulle ou négative")
    allergies = sorted({a.strip().lower() for a in (allergies or []) if a.strip()})

    # WATCH : si une de ces clés change entre nos vérifications et l'écriture
    # (prix modifié, plat devenu indisponible, resto fermé...), Redis annule
    # l'EXEC et on recommence les vérifications sur les nouvelles valeurs.
    cles = [f"commande:restaurant:{resto}", f"commande:restaurant:{resto}:plats"]
    for plat in lignes:
        cles += [f"commande:plat:{plat}", f"commande:plat:{plat}:allergenes"]

    with r.pipeline() as p:
        while True:
            try:
                p.watch(*cles)
                # Après WATCH, le pipeline exécute les commandes tout de suite :
                # ce sont des lectures normales jusqu'au MULTI.
                infos_resto = p.hgetall(f"commande:restaurant:{resto}")
                if not infos_resto:
                    raise CommandeRefusee(f"restaurant inconnu : {resto}")
                if infos_resto.get("statut") != "ouvert":
                    raise CommandeRefusee(f"restaurant fermé : {resto}")
                carte = p.smembers(f"commande:restaurant:{resto}:plats")

                photo, total = [], 0
                for plat, quantite in lignes.items():
                    if plat not in carte:
                        raise CommandeRefusee(f"{plat} n'est pas à la carte de {resto}")
                    infos = p.hgetall(f"commande:plat:{plat}")
                    if infos.get("disponible") != "1":
                        raise CommandeRefusee(f"{plat} ({infos.get('nom')}) est indisponible")
                    allergenes = p.smembers(f"commande:plat:{plat}:allergenes")
                    if communs := allergenes & set(allergies):
                        raise CommandeRefusee(
                            f"{plat} ({infos['nom']}) contient : {', '.join(sorted(communs))}")
                    prix = int(infos["prix"])
                    total += prix * quantite
                    # Photo au moment de l'achat : si le prix ou la recette changent
                    # demain, la commande garde ce que le client a réellement payé et mangé.
                    photo.append({"plat": plat, "nom": infos["nom"], "quantite": quantite,
                                  "prix_unitaire": prix, "allergenes": sorted(allergenes)})

                # Numéro pris hors transaction : on en a besoin pour le nom de la clé,
                # et le résultat d'un INCR dans MULTI n'arrive qu'à l'EXEC.
                # Prix à payer : un trou dans la numérotation si l'EXEC échoue. Sans gravité.
                numero = f"C{r.incr('commande:compteur'):06d}"
                horodatage = int(time.time())

                p.multi()
                p.hset(f"commande:commande:{numero}", mapping={
                    "client": client, "restaurant": resto, "total": total,
                    "statut": "acceptee", "motif": "", "horodatage": horodatage,
                    "allergies_declarees": json.dumps(allergies, ensure_ascii=False),
                    "lignes": json.dumps(photo, ensure_ascii=False)})
                p.zadd(f"commande:restaurant:{resto}:commandes", {numero: horodatage})
                # Commande enregistrée ET événement publié dans la même transaction :
                # jamais de commande acceptée que Stock ignorerait.
                p.xadd(bus.STREAM, bus.preparer("CommandePassee", {
                    "commande": numero, "restaurant": resto, "client": client,
                    "lignes": [{k: l[k] for k in ("plat", "quantite", "prix_unitaire")} for l in photo],
                    "total": total, "horodatage": horodatage}))
                p.execute()
                return numero
            except redis.WatchError:
                continue  # une copie a bougé pendant la vérification : on recommence


def voir_commande(r: redis.Redis, numero: str) -> dict:
    """Relit une commande, avec ses champs JSON décodés."""
    c = r.hgetall(f"commande:commande:{numero}")
    for champ in ("lignes", "allergies_declarees"):
        if champ in c:
            c[champ] = json.loads(c[champ])
    return c


# ------------------------------------------------------------------ handlers

def restaurant_ouvert(r: redis.Redis, d: dict) -> None:
    """Crée la copie du restaurant. On ne garde que ce qui sert à décider."""
    r.hset(f"commande:restaurant:{d['restaurant']}", mapping={"nom": d["nom"], "statut": "ouvert"})


def restaurant_ferme(r: redis.Redis, d: dict) -> None:
    r.hset(f"commande:restaurant:{d['restaurant']}", "statut", "ferme")


def plat_cree(r: redis.Redis, d: dict) -> None:
    """Crée la copie du plat.

    La recette et la catégorie ne sont pas copiées : Commande n'en a pas besoin
    pour accepter ou refuser une commande.
    """
    plat = d["plat"]
    with r.pipeline(transaction=True) as tx:
        tx.hset(f"commande:plat:{plat}", mapping={"nom": d["nom"], "restaurant": d["restaurant"],
                                                  "prix": d["prix"]})
        # HSETNX = "seulement si le champ n'existe pas encore". Si cet événement est
        # rejoué après un "PlatIndisponible", on ne remet pas le plat en vente par erreur.
        tx.hsetnx(f"commande:plat:{plat}", "disponible", 1)
        tx.delete(f"commande:plat:{plat}:allergenes")
        if d["allergenes"]:
            tx.sadd(f"commande:plat:{plat}:allergenes", *d["allergenes"])
        tx.sadd(f"commande:restaurant:{d['restaurant']}:plats", plat)
        tx.execute()


def prix_modifie(r: redis.Redis, d: dict) -> None:
    r.hset(f"commande:plat:{d['plat']}", "prix", d["prix"])


def recette_modifiee(r: redis.Redis, d: dict) -> None:
    """Seuls les allergènes intéressent Commande dans une nouvelle recette."""
    with r.pipeline(transaction=True) as tx:
        tx.delete(f"commande:plat:{d['plat']}:allergenes")
        if d["allergenes"]:
            tx.sadd(f"commande:plat:{d['plat']}:allergenes", *d["allergenes"])
        tx.execute()


def plat_indisponible(r: redis.Redis, d: dict) -> None:
    """Émis par Stock : le plat ne peut plus être commandé."""
    r.hset(f"commande:plat:{d['plat']}", "disponible", 0)


def plat_disponible(r: redis.Redis, d: dict) -> None:
    """Émis par Stock : le plat est de nouveau faisable (livraison, reseed...)."""
    r.hset(f"commande:plat:{d['plat']}", "disponible", 1)


def stock_insuffisant(r: redis.Redis, d: dict) -> None:
    """Compensation : Commande avait accepté d'après sa copie, Stock dit non.

    On ne supprime pas la commande : on la passe en "annulee" avec le motif,
    pour garder la trace de ce qui s'est passé (le client doit être prévenu).
    Rejouer l'événement réécrit les mêmes valeurs : idempotent.
    """
    cle = f"commande:commande:{d['commande']}"
    if not r.exists(cle):
        return  # commande inconnue : rien à annuler (évite de créer une clé à moitié vide)
    manque = ", ".join(f"{ing} ({g} g)" for ing, g in sorted(d["manquants"].items()))
    r.hset(cle, mapping={"statut": "annulee", "motif": f"stock insuffisant : {manque}"})


HANDLERS = {
    "RestaurantOuvert": restaurant_ouvert,
    "RestaurantFerme": restaurant_ferme,
    "PlatCree": plat_cree,
    "PrixModifie": prix_modifie,
    "RecetteModifiee": recette_modifiee,
    "PlatIndisponible": plat_indisponible,
    "PlatDisponible": plat_disponible,
    "StockInsuffisant": stock_insuffisant,
}


# ----------------------------------------------------------- ligne de commande

def _lire_lignes(textes: list[str]) -> dict[str, int]:
    """["P001:2", "P004"] -> {"P001": 2, "P004": 1}. Un plat répété est cumulé."""
    lignes: dict[str, int] = {}
    for t in textes:
        plat, _, q = t.partition(":")
        lignes[plat] = lignes.get(plat, 0) + int(q or 1)
    return lignes


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="python -m services.commande", description="Service Commande")
    parser.add_argument("--une-fois", action="store_true", help="traite ce qui attend puis s'arrête")
    actions = parser.add_subparsers(dest="action")
    a_passer = actions.add_parser("passer", help="passer une commande")
    a_passer.add_argument("restaurant")
    a_passer.add_argument("client")
    a_passer.add_argument("lignes", nargs="+", help="PLAT:QUANTITE, ex. P001:2")
    a_passer.add_argument("--allergies", default="", help="ex. arachide,gluten")
    a_voir = actions.add_parser("voir", help="afficher une commande")
    a_voir.add_argument("numero")
    args = parser.parse_args()

    r = connexion()
    if args.action == "passer":
        try:
            numero = passer_commande(r, args.restaurant, args.client, _lire_lignes(args.lignes),
                                     args.allergies.split(","))
            print(f"Commande {numero} acceptée")
        except CommandeRefusee as e:
            print(f"Commande refusée : {e}")
    elif args.action == "voir":
        c = voir_commande(r, args.numero)
        print(json.dumps(c, ensure_ascii=False, indent=2) if c else f"Commande inconnue : {args.numero}")
    else:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        try:
            n = bus.ecouter(r, GROUPE, "commande-1", HANDLERS, une_fois=args.une_fois)
            print(f"{n} événements traités")
        except KeyboardInterrupt:
            print("Arrêt du service Commande")
