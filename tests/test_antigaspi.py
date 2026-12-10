"""Service Anti-gaspi : la projection suit le stock réel, compte les ventes, produit le rapport."""

import json
from datetime import timedelta

import pytest

from services import antigaspi, bus, carte, seed_stock
from services.commande import passer_commande
from tests.outils import evenements, lots_vus_par, synchroniser


def test_projection_identique_au_stock_apres_installation(r):
    """Anti-gaspi n'a jamais lu stock:*, et pourtant il voit exactement les mêmes lots."""
    for resto in sorted(r.smembers("carte:restaurants")):
        assert lots_vus_par(r, "antigaspi", resto) == lots_vus_par(r, "stock", resto), resto


def test_projection_suit_les_consommations_et_le_reseed(r):
    for lignes in ({"P001": 2}, {"P002": 1, "P004": 3}, {"P003": 1}):
        passer_commande(r, "R01", "CLI", lignes)
    synchroniser(r)
    assert lots_vus_par(r, "antigaspi", "R01") == lots_vus_par(r, "stock", "R01")

    seed_stock.generer(r)
    synchroniser(r)
    assert lots_vus_par(r, "antigaspi", "R01") == lots_vus_par(r, "stock", "R01")


def test_ventes_comptees_une_fois_et_sans_les_annulees(r):
    jour = antigaspi.aujourdhui(r).isoformat()
    passer_commande(r, "R01", "CLI", {"P001": 2})
    passer_commande(r, "R01", "CLI", {"P001": 50})  # 10 kg de poulet : refusée par Stock
    synchroniser(r)
    assert len(evenements(r, "StockInsuffisant")) == 1
    assert r.hgetall(f"antigaspi:R01:ventes:{jour}") == {"P001": "2"}

    (consomme,) = evenements(r, "StockConsomme")
    antigaspi.stock_consomme(r, consomme)  # relivraison
    assert r.hgetall(f"antigaspi:R01:ventes:{jour}") == {"P001": "2"}


def test_reconstruction_complete_depuis_le_journal(r):
    """On efface tout Anti-gaspi : relire le bus depuis le début redonne le même rapport."""
    passer_commande(r, "R01", "CLI", {"P001": 2, "P004": 1})
    synchroniser(r)
    avant = antigaspi.rapport(r, "R01", horizon=3)

    for cle in list(r.scan_iter("antigaspi:*")):
        r.delete(cle)
    r.xgroup_destroy(bus.STREAM, "antigaspi")
    synchroniser(r)

    assert antigaspi.rapport(r, "R01", horizon=3) == avant


def test_restos_fermes_exclus_du_rapport(r):
    assert "R10" not in antigaspi.restos_ouverts(r)  # fermé dans les seeds
    assert "R02" in antigaspi.restos_ouverts(r)
    carte.fermer_restaurant(r, "R02")
    synchroniser(r)
    assert antigaspi.restos_ouverts(r) == ["R01", "R03", "R04", "R05", "R06", "R07", "R08", "R09"]


# ----------------------------------------------------- rapport, situation maîtrisée

@pytest.fixture
def r01(r):
    """Stock de R01 remplacé, côté Anti-gaspi, par une situation choisie.

    Le test joue le rôle de Stock : il publie StockReinitialise et des LotRecu.
    Tout est en abondance et loin de périmer, sauf ce que chaque test ajoute.
    """
    jour = antigaspi.aujourdhui(r)
    bus.publier(r, "StockReinitialise", {"restaurant": "R01"})
    abondant = ["oignon", "citron", "riz", "moutarde", "pate", "tomate", "mozzarella", "basilic",
                "nouilles_riz", "cacahuete", "mascarpone", "biscuit", "cafe", "cacao"]
    for i, ing in enumerate(abondant):
        recevoir(r, f"A{i:02d}", ing, 100_000, jour + timedelta(days=30))
    synchroniser(r)
    return r


def recevoir(r, lot, ingredient, quantite, peremption):
    bus.publier(r, "LotRecu", {"restaurant": "R01", "lot": lot, "ingredient": ingredient,
                               "quantite": quantite, "peremption": peremption.isoformat()})


def test_rapport_ingredient_a_ecouler(r01):
    jour = antigaspi.aujourdhui(r01)
    recevoir(r01, "X1", "poulet", 1000, jour)                         # périme ce soir
    recevoir(r01, "X2", "poulet", 5000, jour + timedelta(days=10))    # pas urgent
    recevoir(r01, "X3", "oeuf", 10_000, jour + timedelta(days=10))
    recevoir(r01, "X4", "crevette", 10_000, jour + timedelta(days=10))
    synchroniser(r01)

    rap = antigaspi.rapport(r01, "R01", horizon=1)
    assert rap["ingredients_a_ecouler"] == [
        {"ingredient": "poulet", "quantite": 1000, "peremption": jour.isoformat(), "lots": ["X1"]}]
    # Seul P001 utilise du poulet à R01 : 1000 g / 200 g = 5 portions
    assert rap["plats_a_pousser"] == [
        {"plat": "P001", "nom": "Poulet yassa", "ingredients": ["poulet"], "portions_visees": 5,
         "ventes_habituelles": 0.0, "portions_en_plus": 5}]
    # Le rapport est gardé, daté
    assert json.loads(r01.get(f"antigaspi:R01:rapport:{jour.isoformat()}")) == rap


def test_ingredient_partage_et_plat_limite_par_le_stock(r01):
    """L'oeuf sert à P003 et P004 : on le répartit. Mais P003 manque de crevettes."""
    jour = antigaspi.aujourdhui(r01)
    recevoir(r01, "X1", "oeuf", 500, jour + timedelta(days=1))
    recevoir(r01, "X2", "crevette", 240, jour + timedelta(days=10))  # 2 pad thaï seulement
    synchroniser(r01)

    plats = {p["plat"]: p for p in antigaspi.rapport(r01, "R01", horizon=1)["plats_a_pousser"]}
    # 500 g d'oeuf / (50 g x 2 plats) = 5 portions chacun...
    assert plats["P004"]["portions_visees"] == 5
    # ... sauf P003, plafonné par les crevettes (240 / 120 = 2)
    assert plats["P003"]["portions_visees"] == 2


def test_ventes_habituelles_reduisent_l_effort(r01):
    jour = antigaspi.aujourdhui(r01)
    recevoir(r01, "X1", "poulet", 1000, jour)
    synchroniser(r01)
    # 3 Poulet yassa servis par jour sur les deux derniers jours
    for j in (jour, jour - timedelta(days=1)):
        r01.hset(f"antigaspi:R01:ventes:{j.isoformat()}", "P001", 3)

    (p001,) = antigaspi.rapport(r01, "R01")["plats_a_pousser"]
    assert (p001["portions_visees"], p001["ventes_habituelles"], p001["portions_en_plus"]) == (5, 3.0, 2)


def test_perime_compte_comme_perdu(r01):
    jour = antigaspi.aujourdhui(r01)
    recevoir(r01, "X1", "poulet", 700, jour - timedelta(days=1))
    synchroniser(r01)
    rap = antigaspi.rapport(r01, "R01")
    assert rap["deja_perdu"] == [{"ingredient": "poulet", "quantite": 700}]
    assert rap["ingredients_a_ecouler"] == []  # trop tard pour l'écouler
