"""Connexion Redis partagée par tous les services.

L'hôte et le port se règlent par variables d'environnement, pour que le même
code tourne sur ta machine (localhost:6379, le port exposé par docker-compose)
comme dans un conteneur plus tard (REDIS_HOST=redis).
"""

import os

import redis


def connexion() -> redis.Redis:
    """Ouvre une connexion Redis.

    decode_responses=True : Redis renvoie des str au lieu de bytes,
    sinon chaque lecture donnerait b"Poulet yassa" au lieu de "Poulet yassa".
    """
    return redis.Redis(
        host=os.getenv("REDIS_HOST", "localhost"),
        port=int(os.getenv("REDIS_PORT", "6379")),
        decode_responses=True,
    )
