"""Fixtures pytest : un Redis de test, remis à zéro et réinstallé avant chaque test.

Pourquoi un Redis à part ? Chaque test commence par FLUSHDB. Lancé sur le Redis de
travail (port 6379), il effacerait tout. On refuse donc ce port, et par défaut on
utilise 6390.

Si rien n'écoute sur ce port, la fixture démarre un conteneur Docker jetable
(redis:7.4-alpine, même version que docker-compose) et le supprime à la fin.

Variable d'environnement : TABLEFLOW_TEST_PORT (défaut 6390).
"""

import os
import subprocess
import time

import pytest
import redis

from tests.outils import installer

PORT = int(os.getenv("TABLEFLOW_TEST_PORT", "6390"))
CONTENEUR = "tableflow-test"


def _joignable(r: redis.Redis) -> bool:
    try:
        return r.ping()
    except redis.ConnectionError:
        return False


@pytest.fixture(scope="session")
def serveur():
    """Un Redis de test pour toute la session (démarré une fois, pas à chaque test)."""
    if PORT == 6379:
        pytest.exit("Refusé : 6379 est le Redis de travail, les tests le videraient.", returncode=2)

    r = redis.Redis(port=PORT, decode_responses=True)
    demarre_ici = False
    if not _joignable(r):
        subprocess.run(["docker", "run", "-d", "--rm", "--name", CONTENEUR,
                        "-p", f"{PORT}:6379", "redis:7.4-alpine"],
                       check=True, capture_output=True)
        demarre_ici = True
        for _ in range(50):  # le conteneur met un instant à accepter les connexions
            if _joignable(r):
                break
            time.sleep(0.1)
        else:
            pytest.exit(f"Le Redis de test ne répond pas sur le port {PORT}", returncode=2)

    yield r

    r.close()
    if demarre_ici:
        subprocess.run(["docker", "rm", "-f", CONTENEUR], capture_output=True)


@pytest.fixture
def r(serveur):
    """Base vide, seeds chargés, bus rejoué, stock généré, services synchronisés.

    Chaque test part donc exactement de l'état d'une remise à zéro complète,
    sans dépendre de ce qu'a fait le test précédent.
    """
    serveur.flushdb()
    installer(serveur)
    return serveur
