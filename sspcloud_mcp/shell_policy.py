"""
sspcloud_mcp.shell_policy — Qui peut être ouvert en mode shell.

Réglages lus au démarrage du serveur. Vérifiés à l'ouverture d'une session ET à
chaque commande : une session sauvegardée ne survit pas au retrait de son pod.
"""

from __future__ import annotations

import os
import re

from .errors import shell_mode_disabled, shell_pod_not_allowed

ENABLED = os.getenv("SHELL_MODE_ENABLED", "").lower() in ("1", "true", "yes")
# Liste blanche des pods ouvrables (noms exacts, séparés par des virgules ou des
# espaces). Vide = aucun : l'activation sans liste ne donne accès à rien.
PODS = frozenset(p for p in re.split(r"[,\s]+", os.getenv("SHELL_MODE_PODS", "")) if p)


def require_enabled() -> None:
    if not ENABLED:
        raise shell_mode_disabled()


def require_pod(pod: str) -> None:
    require_enabled()
    if pod not in PODS:
        raise shell_pod_not_allowed(pod, sorted(PODS))
