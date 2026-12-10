"""Service Anti-gaspi : projection en lecture seule, construite uniquement à partir du bus.

Question à laquelle il répond, par resto et par jour :
    quels ingrédients vont périmer, quels plats mettre en avant pour les écouler,
    et combien de portions viser ?

Il ne possède aucune donnée de référence : si on efface antigaspi:*, il se
reconstruit en relisant le journal (son groupe de consommateurs démarre à "0").
Il ne lit jamais carte:*, stock:* ni commande:*.

Ce qu'il écoute, et ce qu'il en garde :
    RestaurantOuvert, RestaurantFerme   antigaspi:R01:statut             String ouvert | ferme
    PlatCree, RecetteModifiee (Carte)   antigaspi:R01:plat:P001          Hash  nom
                                        antigaspi:R01:plat:P001:recette  Hash  ingrédient -> g
                                        antigaspi:R01:plats              Set
    StockReinitialise, LotRecu (Stock)  antigaspi:R01:lot:L0001          Hash  ingredient, quantite, peremption
                                        antigaspi:R01:peremption         ZSet  lot, score = péremption
    StockConsomme (Stock)               même chose (quantités restantes)
                                        antigaspi:R01:ventes:2026-12-10  Hash  plat -> portions servies
                                        antigaspi:R01:commandes_comptees Set   (idempotence)
Ce qu'il produit :
    antigaspi:R01:rapport:2026-12-10    String JSON : le rapport du jour (gardé pour l'historique)

Pourquoi compter les ventes sur StockConsomme et pas sur CommandePassee ?
StockConsomme n'est publié que pour les commandes réellement servies : une
commande annulée par StockInsuffisant ne gonfle pas les "ventes habituelles".

Usage :
    python -m services.antigaspi                     écoute le bus en continu
    python -m services.antigaspi --une-fois          traite ce qui attend, puis s'arrête
    python -m services.antigaspi rapport [R01] [--horizon 1]
"""

import argparse
import calendar
import json
import logging
import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import redis

from services import bus
from services.config import connexion

GROUPE = "antigaspi"
JOURS_DE_VENTES = 7  # fenêtre des "ventes habituelles"

# Compte les portions d'une commande, une seule fois même si l'événement est rejoué.
# HINCRBY n'est pas idempotent (rejoué = compté deux fois) : on le garde derrière un
# SADD dans le même script. Ici les clés sont passées en KEYS, comme le veut Redis.
COMPTER_VENTES = """
if redis.call('SADD', KEYS[1], ARGV[1]) == 0 then return 0 end
for i = 2, #ARGV, 2 do redis.call('HINCRBY', KEYS[2], ARGV[i], ARGV[i + 1]) end
return 1
"""


def minuit_utc(jour: date) -> int:
    """Score de péremption : timestamp de minuit UTC, même convention que Stock."""
    return calendar.timegm(jour.timetuple())


def aujourdhui(r: redis.Redis) -> date:
    """La date du jour selon l'horloge du serveur Redis, comme Stock et ses scripts Lua."""
    return datetime.fromtimestamp(r.time()[0], timezone.utc).date()


# ------------------------------------------------------------------ handlers

def restaurant_ouvert(r: redis.Redis, d: dict) -> None:
    """Seul le statut sert : un resto fermé ne reçoit pas de rapport (personne pour cuisiner)."""
    r.set(f"antigaspi:{d['restaurant']}:statut", "ouvert")


def restaurant_ferme(r: redis.Redis, d: dict) -> None:
    r.set(f"antigaspi:{d['restaurant']}:statut", "ferme")


def plat_cree(r: redis.Redis, d: dict) -> None:
    resto, plat = d["restaurant"], d["plat"]
    with r.pipeline(transaction=True) as tx:
        tx.hset(f"antigaspi:{resto}:plat:{plat}", "nom", d["nom"])
        tx.delete(f"antigaspi:{resto}:plat:{plat}:recette")
        tx.hset(f"antigaspi:{resto}:plat:{plat}:recette", mapping=d["recette"])
        tx.sadd(f"antigaspi:{resto}:plats", plat)
        tx.execute()


def recette_modifiee(r: redis.Redis, d: dict) -> None:
    """L'événement ne dit pas le resto : on le retrouve par la copie de la recette."""
    for cle in r.scan_iter(f"antigaspi:*:plat:{d['plat']}:recette", count=500):
        with r.pipeline(transaction=True) as tx:
            tx.delete(cle)
            tx.hset(cle, mapping=d["recette"])
            tx.execute()


def stock_reinitialise(r: redis.Redis, d: dict) -> None:
    """Stock a tout effacé pour ce resto : on efface notre copie des lots aussi."""
    resto = d["restaurant"]
    cles = [f"antigaspi:{resto}:peremption", *r.scan_iter(f"antigaspi:{resto}:lot:*", count=500)]
    r.delete(*cles)


def lot_recu(r: redis.Redis, d: dict) -> None:
    resto, lot = d["restaurant"], d["lot"]
    with r.pipeline(transaction=True) as tx:
        tx.hset(f"antigaspi:{resto}:lot:{lot}", mapping={
            "ingredient": d["ingredient"], "quantite": d["quantite"], "peremption": d["peremption"]})
        tx.zadd(f"antigaspi:{resto}:peremption",
                {lot: minuit_utc(date.fromisoformat(d["peremption"]))})
        tx.execute()


def stock_consomme(r: redis.Redis, d: dict) -> None:
    """Met à jour les lots touchés, puis compte les portions servies."""
    resto = d["restaurant"]
    with r.pipeline(transaction=True) as tx:
        for l in d["lots"]:
            # "reste" est une valeur absolue : rejouer l'événement réécrit la même chose
            if l["reste"] == 0:
                tx.delete(f"antigaspi:{resto}:lot:{l['lot']}")
                tx.zrem(f"antigaspi:{resto}:peremption", l["lot"])
            else:
                tx.hset(f"antigaspi:{resto}:lot:{l['lot']}", "quantite", l["reste"])
        tx.execute()

    # Jour de la commande (pas du traitement) : un événement traité en retard
    # compte quand même pour le bon jour.
    jour = datetime.fromtimestamp(d["horodatage"], timezone.utc).date().isoformat()
    args = [d["commande"]]
    for plat, portions in d["plats"].items():
        args += [plat, portions]
    r.register_script(COMPTER_VENTES)(
        keys=[f"antigaspi:{resto}:commandes_comptees", f"antigaspi:{resto}:ventes:{jour}"], args=args)


HANDLERS = {
    "RestaurantOuvert": restaurant_ouvert,
    "RestaurantFerme": restaurant_ferme,
    "PlatCree": plat_cree,
    "RecetteModifiee": recette_modifiee,
    "StockReinitialise": stock_reinitialise,
    "LotRecu": lot_recu,
    "StockConsomme": stock_consomme,
}


# ------------------------------------------------------------------- rapport

def ventes_habituelles(r: redis.Redis, resto: str, jour: date) -> dict[str, float]:
    """Portions servies par jour, en moyenne sur les 7 derniers jours (aujourd'hui compris).

    On divise par le nombre de jours qui ont des ventes, pas par 7 : au démarrage
    du réseau, avec deux jours d'historique, diviser par 7 sous-estimerait tout.
    """
    jours = [(jour - timedelta(days=i)).isoformat() for i in range(JOURS_DE_VENTES)]
    with r.pipeline(transaction=False) as p:
        for j in jours:
            p.hgetall(f"antigaspi:{resto}:ventes:{j}")
        par_jour = [v for v in p.execute() if v]
    total: dict[str, int] = defaultdict(int)
    for ventes in par_jour:
        for plat, n in ventes.items():
            total[plat] += int(n)
    return {plat: round(n / max(len(par_jour), 1), 1) for plat, n in total.items()}


def rapport(r: redis.Redis, resto: str, horizon: int = 1, jour: date | None = None) -> dict:
    """Construit le rapport anti-gaspi du jour pour un resto, l'enregistre et le renvoie.

    horizon : un lot est "à écouler" s'il périme d'ici `horizon` jours
              (0 = ce soir, 1 = ce soir ou demain soir...).

    Portions visées pour un plat : de quoi écouler l'ingrédient à risque, partagé à
    parts égales entre tous les plats qui l'utilisent, et jamais plus que ce que
    le stock permet de cuisiner (les autres ingrédients doivent suivre).
    """
    jour = jour or aujourdhui(r)
    debut, fin = minuit_utc(jour), minuit_utc(jour + timedelta(days=horizon))

    lots = r.zrange(f"antigaspi:{resto}:peremption", 0, -1, withscores=True)
    with r.pipeline(transaction=False) as p:
        for lot, _ in lots:
            p.hgetall(f"antigaspi:{resto}:lot:{lot}")
        infos = p.execute()

    disponible: dict[str, int] = defaultdict(int)   # non périmé
    a_risque: dict[str, dict] = {}                  # périme d'ici l'horizon
    perdu: dict[str, int] = defaultdict(int)        # déjà périmé, pas encore purgé
    for (lot, score), info in zip(lots, infos):
        ing, q = info["ingredient"], int(info["quantite"])
        if score < debut:
            perdu[ing] += q
            continue
        disponible[ing] += q
        if score <= fin:
            r_ing = a_risque.setdefault(ing, {"ingredient": ing, "quantite": 0,
                                              "peremption": info["peremption"], "lots": []})
            r_ing["quantite"] += q
            r_ing["peremption"] = min(r_ing["peremption"], info["peremption"])
            r_ing["lots"].append(lot)

    plats = sorted(r.smembers(f"antigaspi:{resto}:plats"))
    with r.pipeline(transaction=False) as p:
        for plat in plats:
            p.hgetall(f"antigaspi:{resto}:plat:{plat}:recette")
            p.hget(f"antigaspi:{resto}:plat:{plat}", "nom")
        brut = p.execute()
    recettes = {plat: {k: int(v) for k, v in brut[2 * i].items()} for i, plat in enumerate(plats)}
    noms = {plat: brut[2 * i + 1] for i, plat in enumerate(plats)}

    utilisateurs: dict[str, int] = defaultdict(int)  # nb de plats qui utilisent chaque ingrédient
    for recette in recettes.values():
        for ing in recette:
            utilisateurs[ing] += 1

    ventes = ventes_habituelles(r, resto, jour)
    a_pousser = []
    for plat, recette in recettes.items():
        concernes = [ing for ing in recette if ing in a_risque]
        if not concernes:
            continue
        faisables = min(disponible.get(ing, 0) // g for ing, g in recette.items())
        besoin = max(math.ceil(a_risque[ing]["quantite"] / (recette[ing] * utilisateurs[ing]))
                     for ing in concernes)
        visees = min(besoin, faisables)
        if visees == 0:
            continue  # ingrédient à risque, mais le plat n'est pas faisable
        habituel = ventes.get(plat, 0.0)
        a_pousser.append({"plat": plat, "nom": noms[plat], "ingredients": sorted(concernes),
                          "portions_visees": visees, "ventes_habituelles": habituel,
                          "portions_en_plus": max(0, visees - round(habituel))})

    resultat = {
        "restaurant": resto,
        "date": jour.isoformat(),
        "horizon_jours": horizon,
        "ingredients_a_ecouler": sorted(a_risque.values(), key=lambda x: (x["peremption"], -x["quantite"])),
        "plats_a_pousser": sorted(a_pousser, key=lambda x: (-x["portions_en_plus"], -x["portions_visees"], x["plat"])),
        "deja_perdu": [{"ingredient": i, "quantite": q} for i, q in sorted(perdu.items())],
    }
    r.set(f"antigaspi:{resto}:rapport:{jour.isoformat()}", json.dumps(resultat, ensure_ascii=False))
    return resultat


def restos_ouverts(r: redis.Redis) -> list[str]:
    """Les restos qui ont des plats et qui sont ouverts, d'après la copie d'Anti-gaspi."""
    restos = sorted(cle.split(":")[1] for cle in r.scan_iter("antigaspi:*:plats", count=500))
    return [resto for resto in restos if est_ouvert(r, resto)]


def est_ouvert(r: redis.Redis, resto: str) -> bool:
    return r.get(f"antigaspi:{resto}:statut") == "ouvert"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="python -m services.antigaspi", description="Service Anti-gaspi")
    parser.add_argument("--une-fois", action="store_true", help="traite ce qui attend puis s'arrête")
    actions = parser.add_subparsers(dest="action")
    a_rapport = actions.add_parser("rapport", help="rapport du jour (tous les restos par défaut)")
    a_rapport.add_argument("restaurant", nargs="?")
    a_rapport.add_argument("--horizon", type=int, default=1)
    args = parser.parse_args()

    r = connexion()
    if args.action == "rapport":
        restos = [args.restaurant] if args.restaurant else restos_ouverts(r)
        for resto in restos:
            if not est_ouvert(r, resto):
                print(f"{resto} est fermé ou inconnu : pas de rapport")
                continue
            print(json.dumps(rapport(r, resto, args.horizon), ensure_ascii=False, indent=2))
    else:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        try:
            n = bus.ecouter(r, GROUPE, "antigaspi-1", HANDLERS, une_fois=args.une_fois)
            print(f"{n} événements traités")
        except KeyboardInterrupt:
            print("Arrêt du service Anti-gaspi")
