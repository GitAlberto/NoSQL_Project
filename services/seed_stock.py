"""Génère le stock de départ de chaque restaurant, avec des dates relatives à aujourd'hui.

Pourquoi pas un fichier de seed figé (l'ancien seed/stock.txt) ? Ses dates de
péremption étaient écrites en dur : trois semaines plus tard, tout le frais était
périmé et plus aucun plat n'était faisable. Ici les dates sont calculées à partir
du jour où on lance le script.

D'où viennent les ingrédients ? Du fichier seed/plats.txt (lu comme un fichier,
pas dans Redis) : chaque restaurant reçoit les ingrédients de ses propres recettes.
On ne lit pas carte:* dans Redis, pour respecter la règle "Stock ne lit que stock:*".

La graine aléatoire est fixe (42) : deux lancements le même jour donnent
exactement le même stock, ce qui rend les tests reproductibles.

Ce script EFFACE le stock existant (lots, totaux, index de péremption) mais garde
les réplicats de Stock (recettes, plats, plats indisponibles, commandes traitées).
Il publie StockReinitialise puis un LotRecu par lot : c'est par là qu'Anti-gaspi
connaît les lots, sans jamais lire stock:*.
Après l'avoir lancé : python -m services.stock verifier

Usage :
    python -m services.seed_stock
"""

import calendar
import random
import re
import shlex
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import redis

from services import bus
from services.config import connexion

FICHIER_PLATS = Path(__file__).resolve().parent.parent / "seed" / "plats.txt"

# Durée de conservation en jours (min, max) par famille d'ingrédients.
# Le frais périme vite : c'est lui qui crée le gaspillage que vise Anti-gaspi.
TRES_FRAIS = (0, 4)    # 0 = périme ce soir : il faut l'écouler aujourd'hui
FRAIS = (3, 12)
CONSERVE = (30, 180)

CONSERVATION = {
    **dict.fromkeys(["poulet", "boeuf", "crevette", "saumon", "moules", "ecrevisse",
                     "quenelle", "lardons", "moelle", "salade", "basilic", "champignon",
                     "tomate", "mozzarella", "creme", "pate"], TRES_FRAIS),
    **dict.fromkeys(["lait", "mascarpone", "oeuf", "beurre", "citron", "parmesan", "cheddar",
                     "pain_burger", "pain_pita", "croutons", "oignon", "echalote",
                     "pomme_de_terre"], FRAIS),
}  # tout le reste (riz, farine, épices, vin...) : CONSERVE


def lire_recettes(chemin: Path = FICHIER_PLATS) -> dict[str, dict[str, int]]:
    """Renvoie, pour chaque restaurant, ingrédient -> plus grosse portion d'une recette (g).

    On garde la plus grosse portion pour dimensionner les lots : un lot doit
    pouvoir servir plusieurs fois le plat le plus gourmand.
    """
    resto_du_plat: dict[str, str] = {}
    besoins: dict[str, dict[str, int]] = defaultdict(dict)
    recettes: dict[str, dict[str, int]] = {}

    for ligne in chemin.read_text(encoding="utf-8").splitlines():
        # shlex respecte les guillemets : nom "Poulet yassa" reste un seul mot
        mots = shlex.split(ligne)
        if len(mots) < 2 or mots[0] != "HSET":
            continue
        if m := re.fullmatch(r"carte:plat:(P\d+)", mots[1]):
            champs = dict(zip(mots[2::2], mots[3::2]))
            resto_du_plat[m.group(1)] = champs["restaurant"]
        elif m := re.fullmatch(r"carte:plat:(P\d+):recette", mots[1]):
            recettes[m.group(1)] = {k: int(v) for k, v in zip(mots[2::2], mots[3::2])}

    for plat, recette in recettes.items():
        resto = resto_du_plat[plat]
        for ingredient, grammes in recette.items():
            besoins[resto][ingredient] = max(besoins[resto].get(ingredient, 0), grammes)
    return dict(besoins)


def minuit_utc(jour: date) -> int:
    """Timestamp Unix de minuit UTC : le score des Sorted Sets de péremption.

    timegm et pas mktime : mktime utiliserait le fuseau de la machine, et le même
    jour n'aurait pas le même score chez Hadir et chez Alberto.
    """
    return calendar.timegm(jour.timetuple())


def cles_du_stock(r: redis.Redis, resto: str) -> list[str]:
    """Lots, total et index d'un resto. Les réplicats (recettes, plats...) n'en font pas partie."""
    cles = [f"stock:{resto}", f"stock:{resto}:peremption"]
    cles += list(r.scan_iter(f"stock:{resto}:lot:*", count=500))
    cles += list(r.scan_iter(f"stock:{resto}:*:lots", count=500))
    return cles


def generer(r: redis.Redis, aujourdhui: date | None = None, graine: int = 42) -> int:
    """Efface puis recrée le stock de tous les restos. Renvoie le nombre de lots créés."""
    # Aujourd'hui en UTC, comme les scripts Lua (TIME du serveur Redis, minuit UTC)
    aujourdhui = aujourdhui or datetime.now(timezone.utc).date()
    alea = random.Random(graine)
    numero = 0

    for resto, besoins in sorted(lire_recettes().items()):
        # Une transaction par resto, effacement compris : on ne laisse jamais un resto
        # vide ou à moitié rempli, ni un stock modifié sans les événements qui
        # l'annoncent (pattern outbox, comme Carte).
        with r.pipeline(transaction=True) as tx:
            tx.delete(*cles_du_stock(r, resto))
            # Les abonnés (Anti-gaspi) effacent leur copie des lots de ce resto
            tx.xadd(bus.STREAM, bus.preparer("StockReinitialise", {"restaurant": resto}))
            for ingredient, portion in sorted(besoins.items()):
                # Entre 4 et 25 portions du plat le plus gourmand, en 1 ou 2 lots
                total = round(portion * alea.randint(4, 25), -1)
                nb_lots = alea.choice([1, 1, 2])
                # int() : round() d'un float renvoie un float, et Redis stockerait "120.0",
                # que HINCRBY refuserait ensuite.
                premier = int(round(total * alea.uniform(0.3, 0.7), -1)) if nb_lots == 2 else total
                mini, maxi = CONSERVATION.get(ingredient, CONSERVE)

                for quantite in [premier, total - premier][:nb_lots]:
                    numero += 1
                    lot = f"L{numero:04d}"
                    peremption = aujourdhui + timedelta(days=alea.randint(mini, maxi))
                    score = minuit_utc(peremption)
                    tx.hset(f"stock:{resto}:lot:{lot}", mapping={
                        "restaurant": resto, "ingredient": ingredient,
                        "quantite": quantite, "peremption": peremption.isoformat()})
                    tx.zadd(f"stock:{resto}:{ingredient}:lots", {lot: score})
                    tx.zadd(f"stock:{resto}:peremption", {lot: score})
                    tx.xadd(bus.STREAM, bus.preparer("LotRecu", {
                        "restaurant": resto, "lot": lot, "ingredient": ingredient,
                        "quantite": quantite, "peremption": peremption.isoformat()}))
                tx.hset(f"stock:{resto}", ingredient, total)
            tx.execute()
    return numero


if __name__ == "__main__":
    n = generer(connexion())
    print(f"{n} lots créés. Lancer ensuite : python -m services.stock verifier")
