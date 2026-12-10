"""Service Commande : règles d'acceptation, photo de la commande, WATCH."""

import json

import pytest

from services import carte, commande
from services.commande import CommandeRefusee, passer_commande
from tests.outils import evenements, synchroniser


def test_commande_normale(r):
    numero = passer_commande(r, "R01", "CLI-1", {"P001": 2, "P004": 1})
    assert numero == "C000001"

    c = commande.voir_commande(r, numero)
    assert c["statut"] == "acceptee" and c["motif"] == ""
    assert c["total"] == str(2 * 1450 + 650)
    assert [(l["plat"], l["quantite"], l["prix_unitaire"]) for l in c["lignes"]] == [
        ("P001", 2, 1450), ("P004", 1, 650)]
    assert r.zscore("commande:restaurant:R01:commandes", numero) == int(c["horodatage"])

    (evt,) = evenements(r, "CommandePassee")
    assert evt == {"commande": numero, "restaurant": "R01", "client": "CLI-1",
                   "lignes": [{"plat": "P001", "quantite": 2, "prix_unitaire": 1450},
                              {"plat": "P004", "quantite": 1, "prix_unitaire": 650}],
                   "total": 3550, "horodatage": int(c["horodatage"])}


@pytest.mark.parametrize("resto, lignes, allergies, motif", [
    ("R01", {"P003": 1}, ["arachide"], "contient : arachide"),
    ("R01", {"P003": 1}, [" Arachide "], "contient : arachide"),  # casse et espaces ignorés
    ("R01", {"P004": 1}, ["oeuf", "lait"], "contient : lait, oeuf"),
    ("R10", {"P031": 1}, [], "restaurant fermé"),
    ("R99", {"P001": 1}, [], "restaurant inconnu"),
    ("R01", {"P005": 1}, [], "n'est pas à la carte"),  # plat d'un autre resto
    ("R01", {"P999": 1}, [], "n'est pas à la carte"),
    ("R01", {"P001": 0}, [], "quantité nulle"),
    ("R01", {}, [], "commande vide"),
])
def test_refus(r, resto, lignes, allergies, motif):
    longueur_bus = r.xlen("bus:evenements")
    with pytest.raises(CommandeRefusee, match=motif):
        passer_commande(r, resto, "CLI", lignes, allergies)
    # Une commande refusée n'a jamais existé : rien d'écrit, rien de publié
    assert not list(r.scan_iter("commande:commande:*"))
    assert not r.exists("commande:compteur")
    assert r.xlen("bus:evenements") == longueur_bus


def test_allergie_sans_rapport_acceptee(r):
    assert passer_commande(r, "R01", "CLI", {"P001": 1}, ["arachide", "gluten"])


def test_nouveau_prix_et_photo_de_l_ancien(r):
    ancienne = passer_commande(r, "R01", "CLI", {"P001": 1})
    carte.modifier_prix(r, "P001", 1500)
    synchroniser(r)
    nouvelle = passer_commande(r, "R01", "CLI", {"P001": 1})

    assert commande.voir_commande(r, nouvelle)["total"] == "1500"
    # La commande passée avant garde le prix payé
    assert commande.voir_commande(r, ancienne)["total"] == "1450"


def test_fermeture_propagee(r):
    carte.fermer_restaurant(r, "R02")
    synchroniser(r)
    with pytest.raises(CommandeRefusee, match="restaurant fermé"):
        passer_commande(r, "R02", "CLI", {"P005": 1})


def test_recette_modifiee_change_les_allergenes(r):
    with pytest.raises(CommandeRefusee):
        passer_commande(r, "R01", "CLI", {"P004": 1}, ["oeuf"])
    # Tiramisu sans oeuf
    carte.modifier_recette(r, "P004", {"mascarpone": 100, "biscuit": 40, "cafe": 30, "cacao": 5},
                           ["lait", "gluten"])
    synchroniser(r)
    numero = passer_commande(r, "R01", "CLI", {"P004": 1}, ["oeuf"])
    assert json.loads(r.hget(f"commande:commande:{numero}", "lignes"))[0]["allergenes"] == ["gluten", "lait"]


def test_watch_recommence_si_une_copie_change(r, monkeypatch):
    """Le prix change entre la vérification et l'écriture : EXEC échoue, on recommence.

    On provoque le changement au moment exact où passer_commande prend son numéro,
    c'est-à-dire après les lectures et avant le MULTI.
    """
    incr_original = r.incr
    appels = []

    def incr_avec_concurrent(cle):
        appels.append(cle)
        if len(appels) == 1:
            r.hset("commande:plat:P001", "prix", 9999)  # un PrixModifie arrive pile maintenant
        return incr_original(cle)

    monkeypatch.setattr(r, "incr", incr_avec_concurrent)
    numero = passer_commande(r, "R01", "CLI", {"P001": 1})

    assert len(appels) == 2  # deux tentatives
    assert commande.voir_commande(r, numero)["total"] == "9999"  # le nouveau prix
    assert numero == "C000002"  # le numéro de la tentative ratée est perdu (trou assumé)
    assert len(evenements(r, "CommandePassee")) == 1
