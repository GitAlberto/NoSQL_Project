"""Fonctions partagées par les tests : chargement des seeds, synchronisation du bus,
mise en place d'un stock précis.

Les tests écrivent parfois directement sous stock:* pour préparer une situation
(ex. "il reste exactement 400 g de poulet"). C'est permis ici et seulement ici :
un test prépare le terrain, il ne joue pas le rôle d'un service.
"""

import json
import shlex
from datetime import datetime, timezone
from pathlib import Path

import redis

from services import antigaspi, bus, carte, commande, seed_stock, stock

RACINE = Path(__file__).resolve().parent.parent


def charger_seed(r: redis.Redis, nom: str) -> None:
    """Exécute un fichier de seed ligne par ligne, comme "redis-cli < seed/x.txt".

    shlex.split garde ensemble les valeurs entre guillemets ("Poulet yassa").
    """
    for ligne in (RACINE / "seed" / nom).read_text(encoding="utf-8").splitlines():
        if mots := shlex.split(ligne):
            r.execute_command(*mots)


def synchroniser(r: redis.Redis) -> None:
    """Fait tourner Commande, Stock et Anti-gaspi jusqu'à ce que le bus soit vide pour tous.

    Une passe ne suffit pas : Stock peut publier PlatIndisponible que Commande
    doit ensuite lire, et inversement avec CommandePassee.
    """
    while (bus.ecouter(r, "commande", "commande-test", commande.HANDLERS, une_fois=True)
           + bus.ecouter(r, "stock", "stock-test", stock.HANDLERS, une_fois=True)
           + bus.ecouter(r, "antigaspi", "antigaspi-test", antigaspi.HANDLERS, une_fois=True)):
        pass


def installer(r: redis.Redis) -> None:
    """La procédure "remise à zéro" du CLAUDE.md, en Python."""
    charger_seed(r, "restaurants.txt")
    charger_seed(r, "plats.txt")
    carte.rejouer(r)
    seed_stock.generer(r)
    synchroniser(r)


def fixer_stock(r: redis.Redis, resto: str, ingredient: str, lots: list[tuple[int, int]]) -> list[str]:
    """Remplace le stock d'un ingrédient par les lots donnés : [(grammes, jours avant péremption)].

    jours = 0 : périme ce soir (encore utilisable). jours = -1 : périmé depuis hier.
    Maintient l'invariant total = somme des lots. Renvoie les identifiants créés.
    """
    # Attention : écrit sous stock:* sans publier d'événement. Anti-gaspi ne voit
    # donc pas ces lots : à réserver aux tests de Commande et de Stock.
    jour = stock.aujourdhui(r)
    cle_lots = f"stock:{resto}:{ingredient}:lots"
    with r.pipeline(transaction=True) as tx:
        for lot in r.zrange(cle_lots, 0, -1):
            tx.delete(f"stock:{resto}:lot:{lot}")
            tx.zrem(f"stock:{resto}:peremption", lot)
        tx.delete(cle_lots)
        ids = []
        for i, (quantite, jours) in enumerate(lots, start=1):
            lot = f"T{ingredient}{i}"  # préfixe T : on reconnaît un lot de test
            score = jour + jours * 86400
            tx.hset(f"stock:{resto}:lot:{lot}", mapping={
                "restaurant": resto, "ingredient": ingredient, "quantite": quantite,
                "peremption": datetime.fromtimestamp(score, timezone.utc).date().isoformat()})
            tx.zadd(cle_lots, {lot: score})
            tx.zadd(f"stock:{resto}:peremption", {lot: score})
            ids.append(lot)
        tx.hset(f"stock:{resto}", ingredient, sum(q for q, _ in lots))
        tx.execute()
    return ids


def evenements(r: redis.Redis, type_evenement: str) -> list[dict]:
    """Les données de tous les événements d'un type, dans l'ordre du journal."""
    return [json.loads(ch["donnees"]) for _, ch in r.xrange(bus.STREAM) if ch["type"] == type_evenement]


def ecarts_invariant(r: redis.Redis) -> list[str]:
    """Liste les ingrédients dont le total ne correspond pas à la somme de leurs lots."""
    ecarts = []
    for resto in sorted(r.smembers("carte:restaurants")):
        for ingredient, total in r.hgetall(f"stock:{resto}").items():
            lots = r.zrange(f"stock:{resto}:{ingredient}:lots", 0, -1)
            somme = sum(int(r.hget(f"stock:{resto}:lot:{l}", "quantite")) for l in lots)
            if somme != int(total):
                ecarts.append(f"{resto} {ingredient} : total {total}, lots {somme}")
    return ecarts


def lots_vus_par(r: redis.Redis, prefixe: str, resto: str) -> dict[str, tuple]:
    """Les lots d'un resto tels que les voit un service : {lot: (ingrédient, quantité, score)}.

    Sert à vérifier que la projection d'Anti-gaspi est identique au stock réel.
    """
    return {lot: (r.hget(f"{prefixe}:{resto}:lot:{lot}", "ingredient"),
                  int(r.hget(f"{prefixe}:{resto}:lot:{lot}", "quantite")), score)
            for lot, score in r.zrange(f"{prefixe}:{resto}:peremption", 0, -1, withscores=True)}
