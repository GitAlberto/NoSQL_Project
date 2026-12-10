"""Bus d'événements de TableFlow, construit sur un Redis Stream.

Pourquoi un Stream ?
- C'est un journal : les événements sont gardés dans l'ordre et ne disparaissent
  pas une fois lus (contrairement à Pub/Sub, où un service éteint rate tout).
- Chaque service lit le journal à son rythme grâce à un "groupe de consommateurs" :
  Redis retient pour chaque groupe où il en est.
- Un service tout neuf peut relire tout l'historique et reconstruire ses copies.

Format d'un événement dans le Stream :
    type    -> "PlatCree", "PrixModifie", ...
    donnees -> le contenu de l'événement, en JSON

L'identifiant que Redis donne à chaque entrée (ex. "1765361234567-0") sert
d'identifiant unique de l'événement.
"""

import json
import logging
from typing import Callable

import redis

STREAM = "bus:evenements"

log = logging.getLogger("bus")

# Un handler reçoit la connexion Redis et les données de l'événement.
Handler = Callable[[redis.Redis, dict], None]


def preparer(type_evenement: str, donnees: dict) -> dict:
    """Met un événement au format du Stream (les valeurs d'un Stream sont du texte)."""
    return {"type": type_evenement, "donnees": json.dumps(donnees, ensure_ascii=False)}


def publier(r: redis.Redis, type_evenement: str, donnees: dict) -> str:
    """Publie un événement seul et renvoie son identifiant.

    Pour publier en même temps qu'on modifie une donnée, ne pas utiliser cette
    fonction : passer par une transaction (voir carte.py).
    """
    return r.xadd(STREAM, preparer(type_evenement, donnees))


def ecouter(
    r: redis.Redis,
    groupe: str,
    consommateur: str,
    handlers: dict[str, Handler],
    une_fois: bool = False,
) -> int:
    """Lit les événements du bus pour un service et les traite.

    groupe       : le nom du service ("commande", "stock"...). Redis mémorise
                   la position de lecture de chaque groupe.
    consommateur : le nom de cette instance du service, au sein du groupe.
    handlers     : type d'événement -> fonction. Les types absents sont ignorés :
                   chaque service n'écoute que ce qui le concerne.
    une_fois     : si True, traite ce qui attend puis s'arrête (pratique pour les
                   tests). Sinon, tourne en boucle.

    Renvoie le nombre d'événements traités.
    """
    # id="0" : un groupe créé maintenant commence au tout début du journal,
    # donc un nouveau service reconstruit ses copies à partir de l'historique.
    try:
        r.xgroup_create(STREAM, groupe, id="0", mkstream=True)
    except redis.ResponseError as e:
        if "BUSYGROUP" not in str(e):  # le groupe existe déjà : rien à faire
            raise

    traites = 0

    # Étape 1 : "0" = les événements déjà distribués à ce consommateur mais jamais
    # acquittés. Ça arrive si le service a planté en plein traitement : on les
    # reprend avant tout le reste.
    # Étape 2 : ">" = les événements jamais distribués au groupe.
    position = "0"
    while True:
        reponse = r.xreadgroup(
            groupe,
            consommateur,
            {STREAM: position},
            count=100,
            block=None if (une_fois or position == "0") else 5000,
        )
        messages = reponse[0][1] if reponse else []

        if not messages:
            if position == "0":
                position = ">"  # plus rien en attente : on passe aux nouveaux
                continue
            if une_fois:
                return traites
            continue  # en mode boucle : on attend la suite

        for id_evenement, champs in messages:
            type_evenement = champs["type"]
            handler = handlers.get(type_evenement)
            if handler:
                handler(r, json.loads(champs["donnees"]))
                log.info("%s %s traité par %s", id_evenement, type_evenement, groupe)
                traites += 1
            # On acquitte APRÈS le traitement. Si le handler plante, pas d'acquittement :
            # l'événement reste en attente et sera retraité au redémarrage (étape 1).
            # D'où la règle : un handler doit pouvoir être rejoué sans dégât.
            r.xack(STREAM, groupe, id_evenement)
