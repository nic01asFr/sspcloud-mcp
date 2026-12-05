"""Bascule GPU : environnement Helm, détenteur Pending, pod non plaçable."""
import json
import subprocess

import pytest

from sspcloud_mcp import _helm
from sspcloud_mcp import gpu_broker as G
from sspcloud_mcp import onyxia_registry as O
from sspcloud_mcp import transports as T
from sspcloud_mcp.errors import MCPToolError

NS = "user-demo"
UNSCHEDULABLE = ("0/21 nodes are available: 8 Insufficient nvidia.com/gpu, "
                 "9 node(s) had untolerated taint(s).")


def pod(name, phase, gpu=True, unschedulable=""):
    requests = {"nvidia.com/gpu": "1"} if gpu else {"cpu": "1"}
    conditions = []
    if unschedulable:
        conditions.append({"type": "PodScheduled", "status": "False",
                           "reason": "Unschedulable", "message": unschedulable})
    return {"metadata": {"name": name},
            "status": {"phase": phase, "conditions": conditions},
            "spec": {"containers": [{"resources": {"requests": requests}}]}}


class Clock:
    """Horloge simulée : sleep avance le temps sans attendre."""

    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def cluster(monkeypatch, pods, statefulsets=""):
    """kubectl simulé. `pods` : liste, ou fonction rendant la liste courante."""
    current = pods if callable(pods) else (lambda: pods)

    def fake_kubectl(*args, namespace=None, timeout=30, input_text=None):
        if args[:2] == ("get", "pods"):
            return 0, json.dumps({"items": current()}), ""
        if args[:2] == ("get", "pod"):
            found = next((p for p in current() if p["metadata"]["name"] == args[2]), None)
            if found is None:
                return 1, "", "not found"
            if "jsonpath={.status.phase}" in args:
                return 0, found["status"]["phase"], ""
            return 0, json.dumps(found), ""
        if args[:2] == ("get", "statefulsets"):
            return 0, statefulsets, ""
        if args[:2] == ("get", "statefulset"):
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(T, "kubectl", fake_kubectl)
    # Jamais de vrai fil de surveillance : il tournerait sur l'horloge simulée.
    monkeypatch.setattr(G, "_start_watchdog", lambda ns: None)


def test_gpu_install_sees_the_repo_it_declared(monkeypatch):
    declared = set()

    def fake_run(cmd, **kwargs):
        config = (kwargs.get("env") or {}).get("HELM_REPOSITORY_CONFIG")
        if cmd[1:3] == ["repo", "add"]:
            declared.add(config)
        if cmd[1] == "upgrade" and config not in declared:
            return subprocess.CompletedProcess(cmd, 1, "", "Error: repo inseefrlab not found")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(_helm, "find_helm", lambda: "helm")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(O, "register", lambda *a, **k: True)
    G._helm_install_gpu("demo", NS, "pwd")


@pytest.mark.parametrize("phase", ["Running", "Pending"])
def test_unmanaged_gpu_pod_holds_the_slot(monkeypatch, phase):
    cluster(monkeypatch, [pod("demo-gpu-jupyter-pytorch-gpu-0", phase)])
    assert G.external_gpu_holder(NS) == "demo-gpu-jupyter-pytorch-gpu-0"


@pytest.mark.parametrize("item", [
    pod("demo-gpu-jupyter-pytorch-gpu-0", "Succeeded"),
    pod("demo-gpu-jupyter-pytorch-gpu-0", "Failed"),
    pod("atelier-0", "Pending", gpu=False),
    pod("proj-demo-gpu-jupyter-pytorch-gpu-0", "Pending"),
])
def test_pods_that_are_not_external_holders(monkeypatch, item):
    cluster(monkeypatch, [item])
    assert G.external_gpu_holder(NS) is None


def test_status_tells_that_the_external_holder_is_pending(monkeypatch):
    cluster(monkeypatch, [pod("demo-gpu-jupyter-pytorch-gpu-0", "Pending")])
    r = G.status(NS)
    assert r["external_holder"] == "demo-gpu-jupyter-pytorch-gpu-0"
    assert r["external_holder_phase"] == "Pending"
    assert r["slot_free"] is False


def test_switch_refuses_when_an_unmanaged_pod_is_pending(monkeypatch):
    cluster(monkeypatch, [pod("demo-gpu-jupyter-pytorch-gpu-0", "Pending")])
    monkeypatch.setattr(G, "_helm_install_gpu", lambda *a: pytest.fail("install inattendu"))
    monkeypatch.setattr(G, "_suspend", lambda *a: pytest.fail("reprise inattendue"))
    with pytest.raises(MCPToolError) as e:
        G.ensure_slot("autre", NS)
    assert e.value.code == "NO_GPU_QUOTA"
    assert "demo-gpu-jupyter-pytorch-gpu-0" in e.value.message
    assert "Pending" in e.value.message


def test_switch_fails_fast_when_the_pod_cannot_be_scheduled(monkeypatch):
    target = G.gpu_pod("demo")
    clock = Clock()
    cluster(monkeypatch, [pod(target, "Pending", unschedulable=UNSCHEDULABLE)])
    monkeypatch.setattr(G, "time", clock)
    monkeypatch.setattr(G, "_suspend", lambda *a: "helm")
    with pytest.raises(MCPToolError) as e:
        G.ensure_slot("demo", NS)
    assert e.value.code == "GPU_POD_UNSCHEDULABLE"
    assert "Insufficient nvidia.com/gpu" in e.value.message
    assert "gpu_release(project='demo')" in e.value.hint
    assert clock.now - 1000.0 < 120


def test_brief_unschedulable_state_is_tolerated(monkeypatch):
    """Volume pas encore lié à l'installation : le pod finit par démarrer."""
    target = G.gpu_pod("demo")
    clock = Clock()

    def pods():
        if clock.now - 1000.0 < 20:
            return [pod(target, "Pending", unschedulable="unbound immediate PersistentVolumeClaims")]
        return [pod(target, "Running")]

    cluster(monkeypatch, pods)
    monkeypatch.setattr(G, "time", clock)
    monkeypatch.setattr(G, "_suspend", lambda *a: "helm")
    monkeypatch.setattr(G, "_wait_token", lambda *a: "tok")
    assert G.ensure_slot("demo", NS)["pod"] == target


def test_queued_pod_stays_under_the_idle_watchdog(monkeypatch):
    """Le pod laissé en file peut démarrer plus tard : il doit rester surveillé."""
    started = []
    cluster(monkeypatch, [pod(G.gpu_pod("demo"), "Pending", unschedulable=UNSCHEDULABLE)])
    monkeypatch.setattr(G, "time", Clock())
    monkeypatch.setattr(G, "_suspend", lambda *a: "helm")
    monkeypatch.setattr(G, "_start_watchdog", started.append)
    with pytest.raises(MCPToolError):
        G.ensure_slot("demo", NS)
    assert started == [NS]
