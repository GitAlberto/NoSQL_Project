"""Service Stock : retrait par lots, péremption, disponibilité, compensation, rejeu."""

import json

import pytest

from services import bus, carte, seed_stock, stock
from services.commande import CommandeRefusee, passer_commande
from tests.outils import ecarts_invariant, evenements, fixer_stock, synchroniser

# Recette de P001 (Poulet yassa, R01) : poulet 200, oignon 150, citron 30, riz 150, moutarde 15


@pytest.fixture
def r01(r):
    """R01 avec tout en abondance sauf le poulet, que chaque test règle lui-même."""
    for ingredient in ("oignon", "citron", "riz", "moutarde", "oeuf"):
        fixer_stock(r, "R01", ingredient, [(10_000, 10)])
    return r


def commander(r, lignes, resto="R01"):
    """Passe une commande puis laisse les services traiter le bus."""
    numero = passer_commande(r, resto, "CLI", lignes)
    synchroniser(r)
    return numero


def poulet(r):
    return int(r.hget("stock:R01", "poulet"))


def test_retrait_du_lot_le_plus_ancien_d_abord(r01):
    recent, ancien = fixer_stock(r01, "R01", "poulet", [(150, 5), (300, 1)])
    commander(r01, {"P001": 1})
    assert r01.hget(f"stock:R01:lot:{ancien}", "quantite") == "100"
    assert r01.hget(f"stock:R01:lot:{recent}", "quantite") == "150"
    assert poulet(r01) == 250


def test_lot_vide_disparait_partout(r01):
    vide, reste = fixer_stock(r01, "R01", "poulet", [(200, 1), (500, 3)])
    commander(r01, {"P001": 1})
    assert not r01.exists(f"stock:R01:lot:{vide}")
    assert r01.zrange("stock:R01:poulet:lots", 0, -1) == [reste]
    assert r01.zscore("stock:R01:peremption", vide) is None


def test_lot_perime_ignore(r01):
    fixer_stock(r01, "R01", "poulet", [(1000, -1)])
    assert stock.verifier_disponibilite(r01, "R01", ["P001"]) == ["P001 indisponible"]
    synchroniser(r01)
    with pytest.raises(CommandeRefusee, match="indisponible"):
        passer_commande(r01, "R01", "CLI", {"P001": 1})
    assert poulet(r01) == 1000  # le total compte encore le lot tant que la purge n'est pas passée


def test_lot_qui_perime_ce_soir_reste_utilisable(r01):
    fixer_stock(r01, "R01", "poulet", [(200, 0)])
    numero = commander(r01, {"P001": 1})
    assert r01.hget(f"commande:commande:{numero}", "statut") == "acceptee"
    assert poulet(r01) == 0


def test_epuisement_annonce_une_seule_fois(r01):
    fixer_stock(r01, "R01", "poulet", [(400, 2)])
    commander(r01, {"P001": 2})

    assert poulet(r01) == 0
    assert evenements(r01, "PlatIndisponible") == [{"plat": "P001", "restaurant": "R01"}]
    assert r01.hget("commande:plat:P001", "disponible") == "0"
    with pytest.raises(CommandeRefusee, match="indisponible"):
        passer_commande(r01, "R01", "CLI", {"P001": 1})

    stock.verifier_disponibilite(r01, "R01")  # rien n'a changé : pas de 2e annonce
    assert len(evenements(r01, "PlatIndisponible")) == 1


def test_compensation_stock_insuffisant(r01):
    """Commande accepte deux commandes d'après sa copie, Stock n'a de quoi en servir qu'une."""
    fixer_stock(r01, "R01", "poulet", [(400, 2)])
    oignon_avant = int(r01.hget("stock:R01", "oignon"))
    premiere = passer_commande(r01, "R01", "CLI-1", {"P001": 2})
    seconde = passer_commande(r01, "R01", "CLI-2", {"P001": 1})  # Stock n'a encore rien traité
    synchroniser(r01)

    assert r01.hget(f"commande:commande:{premiere}", "statut") == "acceptee"
    c = r01.hgetall(f"commande:commande:{seconde}")
    assert c["statut"] == "annulee"
    assert c["motif"] == "stock insuffisant : poulet (200 g)"
    assert evenements(r01, "StockInsuffisant") == [
        {"commande": seconde, "restaurant": "R01", "manquants": {"poulet": 200}}]
    # Tout ou rien : la commande refusée n'a rien pris, même pas l'oignon qui suffisait
    assert int(r01.hget("stock:R01", "oignon")) == oignon_avant - 2 * 150


def test_besoins_agreges_entre_plats(r01):
    """P003 et P004 prennent 50 g d'oeuf chacun : 80 g suffisent pour l'un, pas pour les deux."""
    fixer_stock(r01, "R01", "oeuf", [(80, 5)])
    numero = commander(r01, {"P003": 1, "P004": 1})
    assert evenements(r01, "StockInsuffisant")[0]["manquants"] == {"oeuf": 20}
    assert r01.hget(f"commande:commande:{numero}", "statut") == "annulee"
    assert int(r01.hget("stock:R01", "oeuf")) == 80


def test_rejeu_sans_double_retrait(r01):
    fixer_stock(r01, "R01", "poulet", [(1000, 3)])
    commander(r01, {"P001": 1})
    (evt,) = evenements(r01, "CommandePassee")
    longueur_bus = r01.xlen(bus.STREAM)

    stock.commande_passee(r01, evt)  # relivraison

    assert poulet(r01) == 800
    assert r01.xlen(bus.STREAM) == longueur_bus


def test_rejeu_d_un_refus_ne_republie_rien(r01):
    """StockInsuffisant part dans le même script Lua que le marquage (outbox) : il ne peut
    pas avoir été perdu, donc un rejeu ne republie rien et ne retire rien."""
    fixer_stock(r01, "R01", "poulet", [(100, 3)])
    commander(r01, {"P001": 1})
    (evt,) = evenements(r01, "CommandePassee")

    fixer_stock(r01, "R01", "poulet", [(5000, 3)])  # entre-temps, une livraison
    stock.commande_passee(r01, evt)

    assert len(evenements(r01, "StockInsuffisant")) == 1
    assert poulet(r01) == 5000  # une commande annulée ne doit pas consommer la livraison


def test_reseed_rend_le_plat_disponible(r01):
    fixer_stock(r01, "R01", "poulet", [(200, 2)])
    commander(r01, {"P001": 1})
    assert r01.hget("commande:plat:P001", "disponible") == "0"

    seed_stock.generer(r01)
    assert "P001 disponible" in stock.verifier_disponibilite(r01, "R01")
    synchroniser(r01)
    assert evenements(r01, "PlatDisponible")[-1] == {"plat": "P001", "restaurant": "R01"}
    assert commander(r01, {"P001": 1})


def test_recette_modifiee_reverifiee_par_stock(r):
    carte.modifier_recette(r, "P004", {"mascarpone": 80, "truffe": 10}, ["lait"])
    synchroniser(r)
    assert r.hgetall("stock:R01:plat:P004:recette") == {"mascarpone": "80", "truffe": "10"}
    # Pas de truffe en stock : le plat devient indisponible côté Commande
    assert r.hget("commande:plat:P004", "disponible") == "0"


def test_invariant_apres_une_serie_de_commandes(r):
    """Le total dénormalisé reste égal à la somme des lots, quoi qu'il arrive."""
    for resto, plats in {"R01": ["P001", "P002", "P003", "P004"], "R02": ["P005", "P006", "P007"]}.items():
        for _ in range(4):
            for plat in plats:
                try:
                    passer_commande(r, resto, "CLI", {plat: 2})
                except CommandeRefusee:
                    pass  # plat devenu indisponible : normal en vidant le stock
            synchroniser(r)
    assert ecarts_invariant(r) == []
    # Chaque lot indexé par ingrédient l'est aussi dans l'index global de péremption
    for resto in ("R01", "R02"):
        par_ingredient = sum(r.zcard(c) for c in r.scan_iter(f"stock:{resto}:*:lots"))
        assert r.zcard(f"stock:{resto}:peremption") == par_ingredient
