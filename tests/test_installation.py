"""Installation : seeds, rejeu de Carte, génération du stock, réplicats, idempotence des handlers."""

import json

from services import antigaspi, bus, commande, seed_stock, stock
from tests.outils import ecarts_invariant, evenements, synchroniser


def photo(r, prefixe: str) -> dict:
    """État complet de toutes les clés sous un préfixe, pour comparer avant / après."""
    etat = {}
    for cle in r.scan_iter(f"{prefixe}*", count=1000):
        t = r.type(cle)
        etat[cle] = (r.hgetall(cle) if t == "hash" else r.smembers(cle) if t == "set"
                     else r.zrange(cle, 0, -1, withscores=True) if t == "zset" else r.get(cle))
    return etat


def test_rejouer_publie_les_creations(r):
    assert len(evenements(r, "RestaurantOuvert")) == 10
    assert [d["restaurant"] for d in evenements(r, "RestaurantFerme")] == ["R10"]
    assert len(evenements(r, "PlatCree")) == 31


def test_copies_cote_commande(r):
    assert r.hget("commande:restaurant:R01", "statut") == "ouvert"
    assert r.hget("commande:restaurant:R10", "statut") == "ferme"
    assert r.hgetall("commande:plat:P001") == {
        "nom": "Poulet yassa", "restaurant": "R01", "prix": "1450", "disponible": "1"}
    assert r.smembers("commande:plat:P001:allergenes") == {"moutarde"}
    assert r.smembers("commande:restaurant:R01:plats") == {"P001", "P002", "P003", "P004"}
    # Commande ne copie que ce qui lui sert : pas de recette chez lui
    assert not r.exists("commande:plat:P001:recette")


def test_copies_cote_stock(r):
    assert sum(r.scard(c) for c in r.scan_iter("stock:*:plats")) == 31
    assert r.hgetall("stock:R01:plat:P001:recette") == {
        "poulet": "200", "oignon": "150", "citron": "30", "riz": "150", "moutarde": "15"}
    # Au départ, le stock généré permet de faire tous les plats
    assert not evenements(r, "PlatIndisponible")


def test_seed_stock_deterministe_et_coherent(r):
    lots = sorted(r.scan_iter("stock:*:lot:*"))
    assert len(lots) == 191
    contenu = {c: r.hgetall(c) for c in lots}

    seed_stock.generer(r)  # même graine, même jour : même résultat
    assert {c: r.hgetall(c) for c in r.scan_iter("stock:*:lot:*")} == contenu

    assert ecarts_invariant(r) == []
    # Aucun lot déjà périmé à la génération
    jour = stock.aujourdhui(r)
    for resto in r.smembers("carte:restaurants"):
        assert not r.zrange(f"stock:{resto}:peremption", "-inf", f"({jour}", byscore=True)


def test_seed_stock_garde_les_replicats(r):
    numero = commande.passer_commande(r, "R01", "CLI", {"P004": 1})
    synchroniser(r)

    seed_stock.generer(r)
    assert r.exists("stock:R01:plat:P001:recette")
    assert r.sismember("stock:R01:plats", "P001")
    assert r.sismember("stock:R01:commandes_traitees", numero)


def test_handlers_rejouables_sans_degat(r):
    """Relivrer tout le journal une 2e fois ne doit rien changer (plantage avant XACK)."""
    avant = {p: photo(r, p) for p in ("commande:", "stock:", "antigaspi:")}
    longueur_bus = r.xlen(bus.STREAM)

    for _, champs in r.xrange(bus.STREAM):
        d = json.loads(champs["donnees"])
        for handlers in (commande.HANDLERS, stock.HANDLERS, antigaspi.HANDLERS):
            if champs["type"] in handlers:
                handlers[champs["type"]](r, d)

    for prefixe, etat in avant.items():
        assert photo(r, prefixe) == etat, prefixe
    assert r.xlen(bus.STREAM) == longueur_bus  # aucun événement republié


def test_rejouer_platcree_ne_remet_pas_en_vente(r):
    """HSETNX : un PlatCree relivré après un PlatIndisponible garde disponible = 0."""
    commande.plat_indisponible(r, {"plat": "P001", "restaurant": "R01"})
    creation = next(d for d in evenements(r, "PlatCree") if d["plat"] == "P001")
    commande.plat_cree(r, creation)
    assert r.hget("commande:plat:P001", "disponible") == "0"
