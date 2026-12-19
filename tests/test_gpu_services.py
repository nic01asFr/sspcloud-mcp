"""Un service GPU interactif (le bureau d'Unreal) tient le slot sans être un projet.

Le courtier ne gère que les StatefulSets `proj-*` du chart Jupyter GPU ; tout
autre pod qui demande un GPU est « externe » (la production : pcrs, zebra…) et
n'est jamais touché. Un service qu'on veut pouvoir suspendre, sans le confondre
avec la production, le déclare par un libellé sur son StatefulSet :

    gpu-broker.sspcloud/service: <nom>

Le courtier le range alors à part : il le voit (`service_holder`), ne le
préempte jamais (`gpu_switch` d'un autre projet est refusé en nommant la
sortie), ne le suspend que sur confirmation explicite (`gpu_release` avec
`confirm=true`, sans quoi il montre l'effet) et le reprend par `gpu_switch`.
La surveillance d'inactivité ne le coupe pas : il reste allumé.
"""

import asyncio
import json

import pytest

from sspcloud_mcp import gpu_broker as G
from sspcloud_mcp import tools as TL
from sspcloud_mcp import transports as T
from sspcloud_mcp.errors import MCPToolError

NS = "user-demo"
ETIQUETTE = "gpu-broker.sspcloud/service"


def pod(name, phase="Running", gpu=True):
    requests = {"nvidia.com/gpu": "1"} if gpu else {"cpu": "1"}
    return {"metadata": {"name": name},
            "status": {"phase": phase, "conditions": []},
            "spec": {"containers": [{"resources": {"requests": requests}}]}}


def sts(name, replicas, service=None):
    labels = {ETIQUETTE: service} if service else {}
    return {"metadata": {"name": name, "labels": labels}, "spec": {"replicas": replicas}}


class Cluster:
    """kubectl simulé : pods, StatefulSets (gérés et déclarés), appels de scale."""

    def __init__(self, monkeypatch, pods=(), services=(), geres=""):
        self.pods = list(pods)
        self.services = list(services)
        self.geres = geres
        self.scales = []
        self.suspendus = []
        monkeypatch.setattr(T, "kubectl", self.kubectl)
        # Jamais de vrai helm : un projet suspendu ou repris est noté, rien de plus.
        monkeypatch.setattr(G, "_suspend", lambda nom, ns, flag: self.suspendus.append((nom, flag)) or "scale")
        monkeypatch.setattr(G, "_helm_install_gpu", lambda *a: pytest.fail("install inattendu"))
        monkeypatch.setattr(G, "_start_watchdog", lambda ns: None)
        monkeypatch.setattr(G, "_wait_pod_terminated", lambda *a, **k: True)
        monkeypatch.setattr(G, "_wait_pod_running", lambda *a, **k: True)
        monkeypatch.setattr(G, "_wait_token", lambda *a, **k: pytest.fail("un service n'a pas de jeton Jupyter"))

    def kubectl(self, *args, namespace=None, timeout=30, input_text=None):
        if args[:2] == ("get", "pods"):
            return 0, json.dumps({"items": self.pods}), ""
        if args[:2] == ("get", "statefulsets") and "-l" in args:
            return 0, json.dumps({"items": self.services}), ""
        if args[:2] == ("get", "statefulsets"):
            return 0, self.geres, ""
        if args[:2] == ("get", "statefulset"):
            return 0, "", ""
        if args[:2] == ("get", "pod"):
            return 0, "Running", ""
        if args[:2] == ("scale", "statefulset"):
            self.scales.append((args[2], args[3]))
            return 0, "", ""
        return 0, "", ""


def unreal(replicas=1):
    return sts("ue-desktop", replicas, service="unreal")


def bureau_actif(monkeypatch):
    return Cluster(monkeypatch, pods=[pod("ue-desktop-0")], services=[unreal(1)])


# ── Voir le service ─────────────────────────────────────────────────────


def test_les_services_declares_se_listent_avec_leur_etat(monkeypatch):
    Cluster(monkeypatch, services=[unreal(1), sts("autre", 0, service="demo")])
    assert G.list_gpu_services(NS) == [
        {"service": "unreal", "statefulset": "ue-desktop", "replicas": 1},
        {"service": "demo", "statefulset": "autre", "replicas": 0},
    ]


def test_sans_declaration_ou_sans_json_il_n_y_a_aucun_service(monkeypatch):
    Cluster(monkeypatch)
    assert G.list_gpu_services(NS) == []
    monkeypatch.setattr(T, "kubectl", lambda *a, **k: (0, "pas du json", ""))
    assert G.list_gpu_services(NS) == []


def test_le_pod_d_un_service_declare_n_est_pas_un_detenteur_externe(monkeypatch):
    bureau_actif(monkeypatch)
    assert G.external_gpu_holder(NS) is None


def test_un_pod_gpu_non_declare_reste_externe(monkeypatch):
    Cluster(monkeypatch, pods=[pod("ue-desktop-0"), pod("zebra-gpu-0")], services=[unreal(1)])
    assert G.external_gpu_holder(NS) == "zebra-gpu-0"


def test_le_statut_nomme_le_service_qui_tient_le_slot(monkeypatch):
    bureau_actif(monkeypatch)
    r = G.status(NS)
    assert r["service_holder"] == {"service": "unreal", "statefulset": "ue-desktop"}
    assert r["external_holder"] is None
    assert r["slot_free"] is False
    assert r["gpu_services"] == ["unreal"]


def test_un_service_suspendu_ne_tient_plus_le_slot(monkeypatch):
    Cluster(monkeypatch, services=[unreal(0)])
    r = G.status(NS)
    assert r["service_holder"] is None
    assert r["gpu_services"] == ["unreal"]


def test_la_surveillance_d_inactivite_ne_voit_pas_les_services(monkeypatch):
    bureau_actif(monkeypatch)
    assert G.current_holder(NS) is None


# ── Le suspendre ────────────────────────────────────────────────────────


def test_suspendre_un_service_sans_confirmation_montre_l_effet_et_ne_fait_rien(monkeypatch):
    c = bureau_actif(monkeypatch)
    r = G.release(NS, "unreal")
    assert r["released"] is None
    assert r["confirmation_requise"] is True
    assert r["service"] == "unreal"
    assert c.scales == []


def test_suspendre_un_service_confirme_met_son_statefulset_a_zero(monkeypatch):
    c = bureau_actif(monkeypatch)
    r = G.release(NS, "unreal", confirm=True)
    assert r["released"] == "unreal"
    assert r["service"] is True
    assert c.scales == [("ue-desktop", "--replicas=0")]


def test_suspendre_un_service_deja_suspendu_ne_touche_a_rien(monkeypatch):
    c = Cluster(monkeypatch, services=[unreal(0)])
    r = G.release(NS, "unreal", confirm=True)
    assert r["released"] == "unreal" and "déjà suspendu" in r["note"]
    assert c.scales == []


def test_liberer_sans_projet_ne_suspend_jamais_un_service(monkeypatch):
    c = bureau_actif(monkeypatch)
    r = G.release(NS)
    assert r["released"] is None
    assert "unreal" in r["note"]
    assert c.scales == []


# ── Le slot ─────────────────────────────────────────────────────────────


def test_un_autre_projet_ne_preempte_pas_un_service_et_apprend_comment_le_suspendre(monkeypatch):
    c = bureau_actif(monkeypatch)
    with pytest.raises(MCPToolError) as e:
        G.ensure_slot("autre", NS)
    assert e.value.code == "GPU_SERVICE_ACTIF"
    assert "unreal" in e.value.message
    assert "gpu_release(project='unreal', confirm=true)" in e.value.hint
    assert c.scales == []


def test_un_service_suspendu_est_repris_par_la_bascule_sans_session_jupyter(monkeypatch):
    c = Cluster(monkeypatch, services=[unreal(0)])
    info = G.ensure_slot("unreal", NS)
    assert info["service"] is True and info["project"] == "unreal"
    assert info["pod"] == "ue-desktop-0"
    assert ("ue-desktop", "--replicas=1") in c.scales


def test_reprendre_un_service_deja_actif_le_reutilise(monkeypatch):
    c = bureau_actif(monkeypatch)
    info = G.ensure_slot("unreal", NS)
    assert info["service"] is True and info["reused"] is True
    assert c.scales == []


def test_reprendre_un_service_suspend_d_abord_le_projet_qui_tient_le_slot(monkeypatch):
    c = Cluster(
        monkeypatch,
        pods=[pod("proj-demo-gpu-jupyter-pytorch-gpu-0")],
        services=[unreal(0)],
        geres="proj-demo-gpu-jupyter-pytorch-gpu\t1\n",
    )
    G.ensure_slot("unreal", NS)
    assert c.suspendus == [("proj-demo-gpu-jupyter-pytorch-gpu", True)]
    assert ("ue-desktop", "--replicas=1") in c.scales


def test_reprendre_un_service_quand_la_production_tient_le_slot_est_refuse_comme_avant(monkeypatch):
    c = Cluster(monkeypatch, pods=[pod("zebra-gpu-0")], services=[unreal(0)])
    with pytest.raises(MCPToolError) as e:
        G.ensure_slot("unreal", NS)
    assert e.value.code == "NO_GPU_QUOTA" and "zebra-gpu-0" in e.value.message
    assert c.scales == []


# ── Les outils ──────────────────────────────────────────────────────────


class _Mgr:
    async def start(self, **kw):
        raise AssertionError("un service n'a pas de kernel Jupyter : aucune session ne s'attache")


def test_gpu_switch_d_un_service_ne_demarre_aucune_session(monkeypatch):
    Cluster(monkeypatch, services=[unreal(0)])
    r = asyncio.run(TL.gpu_switch(_Mgr(), {"project": "unreal", "namespace": NS}))
    assert r["service"] is True and r["pod"] == "ue-desktop-0" and "session_id" not in r


def test_gpu_release_transmet_la_confirmation(monkeypatch):
    c = bureau_actif(monkeypatch)
    apercu = asyncio.run(TL.gpu_release(_Mgr(), {"project": "unreal", "namespace": NS}))
    assert apercu["confirmation_requise"] is True and c.scales == []
    fait = asyncio.run(TL.gpu_release(_Mgr(), {"project": "unreal", "namespace": NS, "confirm": True}))
    assert fait["released"] == "unreal" and c.scales == [("ue-desktop", "--replicas=0")]


def test_le_schema_de_gpu_release_annonce_la_confirmation():
    schema = TL.TOOLS["gpu_release"][2]
    assert "confirm" in schema["properties"]
