"""
sspcloud_mcp.gpu_broker — Arbitrage du slot GPU unique (1 GPU/user SSPCloud).

Modèle : chaque PROJET a son propre pod GPU (statefulset `proj-{name}-gpu-...`),
avec son environnement (venv sur PVC). Comme SSPCloud n'accorde qu'1 slot GPU,
un seul pod GPU est actif (scale 1) à la fois ; les autres restent scale 0
(PVC conservé → env du projet préservé). Travailler sur un projet = faire
**basculer** le slot vers son pod GPU (scale ↑ cible, scale ↓ les autres).

État = dérivé des statefulsets réels (cluster-backed, cohérent multi-connecteur).
Sécurité prod : ne gère QUE les statefulsets préfixés `proj-*` avec le chart GPU
— les services GPU de prod (pcrs, zebra...) ne sont jamais touchés.

Services GPU suspendables : un StatefulSet hors `proj-*` qu'on veut pouvoir suspendre
sans le confondre avec la production (un bureau Unreal interactif, par exemple) se
déclare par le libellé `gpu-broker.sspcloud/service: <nom>`. Il tient le slot à part
(`service_holder`), n'est jamais préempté par une bascule, ne se suspend que sur
confirmation explicite (`release(..., confirm=True)`), se reprend par `ensure_slot`
et n'est jamais coupé par la surveillance d'inactivité.

Reach : port-forward in-pod (RBAC pods/portforward). Health : token Jupyter lisible.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time

from . import onyxia_registry as O
from . import transports as T

GPU_CHART = "jupyter-pytorch-gpu"
# Libellé qui déclare un StatefulSet comme service GPU suspendable (valeur = son nom).
SERVICE_LABEL = "gpu-broker.sspcloud/service"
_PROJ_PREFIX = "proj-"
# statefulset helm = {release}-{chart} ; release = proj-{name}-gpu (canonique).
# Les releases historiques `proj-{name}` (sans -gpu) avec le chart GPU tiennent
# aussi le slot : elles doivent être vues, sinon le slot paraît libre à tort.
_STS_RE = re.compile(
    rf"^{_PROJ_PREFIX}(?P<proj>.+?)(?:-gpu)?-{re.escape(GPU_CHART)}$")

_lock = threading.Lock()
_watchdog_started = False


# ── Conventions de nommage ────────────────────────────────────────────────────

def gpu_release(project: str) -> str:
    return f"{_PROJ_PREFIX}{project}-gpu"


def gpu_statefulset(project: str) -> str:
    return f"{gpu_release(project)}-{GPU_CHART}"


def gpu_pod(project: str) -> str:
    return f"{gpu_statefulset(project)}-0"


def release_of_statefulset(statefulset: str) -> str:
    """Release Helm d'un StatefulSet de chart GPU ({release}-{chart})."""
    suffix = f"-{GPU_CHART}"
    return statefulset[:-len(suffix)] if statefulset.endswith(suffix) else statefulset


def project_of(statefulset: str) -> str | None:
    m = _STS_RE.match(statefulset)
    return m.group("proj") if m else None


def project_venv(project: str) -> str:
    return f"/home/onyxia/work/projects/{project}/.venv"


# ── Inventaire cluster (source de vérité) ─────────────────────────────────────

def list_gpu_statefulsets(namespace: str) -> list[dict]:
    """StatefulSets GPU gérés par le broker (préfixe proj-*, chart GPU).

    Retourne [{project, statefulset, replicas}]. N'inclut JAMAIS les GPU prod.
    """
    rc, out, _ = T.kubectl(
        "get", "statefulsets", "-o",
        "jsonpath={range .items[*]}{.metadata.name}{'\\t'}{.spec.replicas}{'\\n'}{end}",
        namespace=namespace, timeout=20)
    result = []
    if rc == 0:
        for line in out.splitlines():
            parts = line.split("\t", 1)
            if len(parts) != 2:
                continue
            name, replicas = parts[0].strip(), parts[1].strip()
            proj = project_of(name)
            if proj is not None:
                result.append({"project": proj, "statefulset": name,
                               "replicas": int(replicas or "0")})
    return result


def list_gpu_services(namespace: str) -> list[dict]:
    """Les services GPU suspendables déclarés : [{service, statefulset, replicas}].

    Ne contient que ce qui porte le libellé : la production n'y figure jamais.
    """
    import json
    rc, out, _ = T.kubectl("get", "statefulsets", "-l", SERVICE_LABEL, "-o", "json",
                           namespace=namespace, timeout=20)
    if rc != 0 or not out.strip():
        return []
    try:
        items = json.loads(out).get("items", [])
    except ValueError:
        return []
    result = []
    for item in items:
        meta = item.get("metadata", {})
        nom = (meta.get("labels") or {}).get(SERVICE_LABEL, "")
        if nom and meta.get("name"):
            result.append({"service": nom, "statefulset": meta["name"],
                           "replicas": int((item.get("spec") or {}).get("replicas") or 0)})
    return result


def _service_named(services: list[dict], name: str, managed: set[str]) -> dict | None:
    """Le service déclaré `name`, sauf si un projet géré porte ce nom (le projet prime)."""
    if name in managed:
        return None
    return next((s for s in services if s["service"] == name), None)


def _service_pod(pod: str, services: list[dict]) -> bool:
    """Ce pod est-il une réplique d'un service déclaré ? (`<statefulset>-<rang>`)"""
    for s in services:
        prefix = f"{s['statefulset']}-"
        if pod.startswith(prefix) and pod[len(prefix):].isdigit():
            return True
    return False


def _active_service(services: list[dict]) -> dict | None:
    return next((s for s in services if s["replicas"] > 0), None)


def current_holder(namespace: str) -> dict | None:
    """Projet dont le pod GPU est actif (replicas>0), ou None."""
    for s in list_gpu_statefulsets(namespace):
        if s["replicas"] > 0:
            return s
    return None


def _gpu_quota(namespace: str) -> tuple[int, int]:
    """(used, limit) GPU du ResourceQuota. (0, 0) si absent."""
    import json
    rc, out, _ = T.kubectl("get", "resourcequota", "-o", "json",
                           namespace=namespace, timeout=15)
    used = limit = 0
    if rc == 0 and out.strip():
        try:
            for q in json.loads(out).get("items", []):
                st = q.get("status", {})
                hard, u = st.get("hard", {}), st.get("used", {})
                for k, v in hard.items():
                    if "nvidia.com/gpu" in k:
                        limit = max(limit, int(v))
                        used = max(used, int(u.get(k, "0")))
        except Exception:
            pass
    return used, limit


def _external_gpu_pod(namespace: str) -> tuple[str, str] | None:
    """(nom, phase) du pod qui compte dans le quota GPU SANS être un projet géré.

    Un pod Pending est compté : il consomme le quota avant même d'être placé.
    """
    import json
    rc, out, _ = T.kubectl("get", "pods", "-o", "json",
                           namespace=namespace, timeout=20)
    if rc != 0 or not out.strip():
        return None
    services = list_gpu_services(namespace)
    try:
        for p in json.loads(out).get("items", []):
            phase = p.get("status", {}).get("phase")
            if phase not in ("Running", "Pending"):
                continue
            name = p["metadata"]["name"]
            if name.startswith(_PROJ_PREFIX) and name.endswith(f"-{GPU_CHART}-0"):
                continue  # pod GPU géré par le broker
            if _service_pod(name, services):
                continue  # service déclaré : il tient le slot à part (service_holder)
            for c in p["spec"].get("containers", []):
                req = c.get("resources", {}).get("requests", {})
                if any("nvidia" in k for k in req):
                    return name, phase
    except Exception:
        pass
    return None


def external_gpu_holder(namespace: str) -> str | None:
    """Pod (Running ou Pending) hors projets gérés qui tient un GPU. Sinon None."""
    found = _external_gpu_pod(namespace)
    return found[0] if found else None


# ── kubectl helpers ───────────────────────────────────────────────────────────

def _scale(statefulset: str, namespace: str, replicas: int) -> None:
    T.kubectl("scale", "statefulset", statefulset, f"--replicas={replicas}",
              namespace=namespace, timeout=20)


def _replicas(statefulset: str, namespace: str) -> int | None:
    rc, out, _ = T.kubectl("get", "statefulset", statefulset, "-o",
                           "jsonpath={.spec.replicas}", namespace=namespace,
                           timeout=10)
    try:
        return int(out.strip()) if rc == 0 else None
    except ValueError:
        return None


def _helm_suspend(statefulset: str, namespace: str, suspended: bool) -> bool:
    """Suspend/reprend par `helm upgrade --reuse-values --set global.suspend=…`.

    Même geste que le bouton Suspendre/Reprendre d'Onyxia : l'état Helm reste
    cohérent avec le cluster (un « Reprendre » ultérieur ne contredit pas le
    broker). Version du chart conservée : aucune dérive de valeurs. Si le volume
    a été agrandi hors Helm, `persistence.size` est aligné sur la capacité réelle.
    """
    if project_of(statefulset) is None:
        return False
    release = release_of_statefulset(statefulset)
    sets = {"global.suspend": "true" if suspended else "false"}
    ok, err = O.helm_upgrade_values(release, namespace, sets)
    if not ok and "status.capacity" in err:
        cap = O.pvc_capacity(release, namespace)
        if cap:
            ok, err = O.helm_upgrade_values(
                release, namespace, {**sets, "persistence.size": cap})
    return ok and _replicas(statefulset, namespace) == (0 if suspended else 1)


def _suspend(statefulset: str, namespace: str, suspended: bool) -> str:
    """Suspend (replicas 0) ou reprend (1) un pod GPU. Retourne la méthode
    utilisée : "helm" (état Onyxia cohérent) ou "scale" (repli)."""
    if _helm_suspend(statefulset, namespace, suspended):
        return "helm"
    _scale(statefulset, namespace, 0 if suspended else 1)
    return "scale"


def contract(project: str, namespace: str) -> dict:
    """Vérifie qu'un pod GPU `proj-<projet>-gpu` respecte le contrat du broker.

    Chaque contrôle est {ok, detail}. Un pod non conforme ne doit pas être
    arbitré (nom, GPU demandé, PVC, release Helm, visibilité Onyxia).
    """
    import json
    sts = gpu_statefulset(project)
    checks: dict[str, dict] = {}
    rc, out, _ = T.kubectl("get", "statefulset", sts, "-o", "json",
                           namespace=namespace, timeout=15)
    if rc != 0:
        return {"project": project, "statefulset": sts, "conforme": False,
                "checks": {"statefulset": {"ok": False, "detail": "introuvable"}}}
    obj = json.loads(out)
    checks["statefulset"] = {"ok": True, "detail": f"replicas={obj['spec'].get('replicas')}"}
    reqs = [c.get("resources", {}).get("requests", {})
            for c in obj["spec"]["template"]["spec"].get("containers", [])]
    checks["gpu_demande"] = {"ok": any("nvidia.com/gpu" in k for r in reqs for k in r),
                             "detail": "requests nvidia.com/gpu"}
    claims = obj["spec"].get("volumeClaimTemplates") or []
    volumes = obj["spec"]["template"]["spec"].get("volumes") or []
    has_pvc = bool(claims) or any("persistentVolumeClaim" in v for v in volumes)
    checks["pvc"] = {"ok": has_pvc, "detail": "état conservé à la suspension"}
    checks["release_helm"] = {
        "ok": T.kubectl("get", "secret", "-l",
                        f"owner=helm,name={gpu_release(project)}",
                        "-o", "name", namespace=namespace, timeout=15)[1].strip() != "",
        "detail": f"release {gpu_release(project)}"}
    checks["visible_onyxia"] = {
        "ok": T.kubectl("get", "secret", O.secret_name(gpu_release(project)),
                        namespace=namespace, timeout=10)[0] == 0,
        "detail": O.secret_name(gpu_release(project))}
    checks["gere_par_le_service"] = {
        "ok": O.is_managed(gpu_release(project), namespace),
        "detail": "désinstallable par le service"}
    essential = ("statefulset", "gpu_demande", "pvc", "release_helm")
    return {"project": project, "statefulset": sts,
            "conforme": all(checks[k]["ok"] for k in essential), "checks": checks}


def _sts_exists(statefulset: str, namespace: str) -> bool:
    rc, _, _ = T.kubectl("get", "statefulset", statefulset,
                         namespace=namespace, timeout=10)
    return rc == 0


def _wait_pod_terminated(pod: str, namespace: str, timeout_s: int) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        rc, _, _ = T.kubectl("get", "pod", pod, namespace=namespace, timeout=8)
        if rc != 0:
            return True
        time.sleep(3)
    return False


def _unschedulable_reason(pod: str, namespace: str) -> str:
    """Message du planificateur si le pod ne peut être placé sur aucun nœud, sinon ''."""
    import json
    rc, out, _ = T.kubectl("get", "pod", pod, "-o", "json",
                           namespace=namespace, timeout=15)
    if rc != 0 or not out.strip():
        return ""
    try:
        for c in json.loads(out).get("status", {}).get("conditions", []):
            if (c.get("type") == "PodScheduled" and c.get("status") == "False"
                    and c.get("reason") == "Unschedulable"):
                return c.get("message") or "Unschedulable"
    except ValueError:
        pass
    return ""


def _wait_pod_running(pod: str, namespace: str, timeout_s: int) -> bool:
    """Attend le pod. Lève GPU_POD_UNSCHEDULABLE s'il reste non plaçable pendant
    _UNSCHEDULABLE_GRACE_S : attendre le délai complet dépasserait l'appel client."""
    deadline = time.time() + timeout_s
    blocked_since = None
    while time.time() < deadline:
        if T.pod_running(pod, namespace):
            return True
        reason = _unschedulable_reason(pod, namespace)
        if not reason:
            blocked_since = None
        elif blocked_since is None:
            blocked_since = time.time()
        elif time.time() - blocked_since >= _UNSCHEDULABLE_GRACE_S:
            raise _unschedulable_error(pod, reason)
        time.sleep(4)
    return False


def _service_actif_error(service: str):
    from .errors import MCPToolError
    return MCPToolError(
        "GPU_SERVICE_ACTIF",
        f"Le slot GPU est tenu par le service '{service}' (interactif : jamais préempté par une bascule).",
        f"Sur décision de la personne : gpu_release(project='{service}', confirm=true) le suspend "
        f"(volume conservé). Pour le reprendre ensuite : gpu_switch(project='{service}').",
        extra={"suggested_tools": ["gpu_release"], "service": service})


def _unschedulable_error(pod: str, reason: str):
    from .errors import MCPToolError
    project = project_of(pod[:-2]) if pod.endswith("-0") else None
    return MCPToolError(
        "GPU_POD_UNSCHEDULABLE",
        f"Pod GPU {pod} impossible à placer : {reason[:300]}",
        "Le pod reste en file et occupe le quota GPU ; il démarrera si un nœud se "
        f"libère (suivez-le avec workload_status(target='pod/{pod}')). Pour renoncer "
        f"et libérer le slot : gpu_release(project='{project}'). Relancer gpu_switch "
        "tout de suite ne changera rien.",
        extra={"suggested_tools": ["workload_status", "gpu_release"],
               "target": f"pod/{pod}"})


def _wait_token(pod: str, namespace: str, timeout_s: int) -> str:
    """Attend que JupyterLab soit prêt (token lisible). Corrige le pod frais vide."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        tok = T.get_jupyter_token(pod, namespace)
        if tok:
            return tok
        time.sleep(4)
    return ""


def _helm_install_gpu(project: str, namespace: str, password: str) -> None:
    from ._helm import find_helm, ensure_helm_repo, helm_env
    helm = find_helm()
    ensure_helm_repo(
        helm, "https://inseefrlab.github.io/helm-charts-interactive-services")
    cmd = [helm, "upgrade", "--install", gpu_release(project),
           f"inseefrlab/{GPU_CHART}", "-n", namespace,
           "--set", "global.suspend=false",
           "--set-string", f"security.password={password}",
           "--set", "persistence.enabled=true",
           "--set", "persistence.size=20Gi",
           # Le chart GPU exige la valeur en STRING (schema), pas en nombre.
           "--set-string", "resources.requests.nvidia\\.com/gpu=1",
           "--set-string", "resources.limits.nvidia\\.com/gpu=1"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                       env=helm_env())
    if r.returncode != 0:
        from .errors import MCPToolError
        raise MCPToolError("GPU_HELM_FAILED",
                           f"helm install GPU échoué : {r.stderr[-200:]}",
                           "Vérifiez le quota GPU (/my-lab/quota) et le RBAC.")
    # Visible dans Onyxia « Mes services » (sinon la release reste invisible).
    O.register(gpu_release(project), namespace, f"{project} (GPU, MCP)")


# ── Bascule du slot ───────────────────────────────────────────────────────────

def ensure_slot(project: str, namespace: str, *, preempt: bool = True,
                password: str = "", timeout_s: int = 600) -> dict:
    """Garantit que le slot GPU est sur `project`. Retourne {pod, token, switched}.

    - Préempte (scale 0) le pod GPU d'un autre projet qui tiendrait le slot.
    - 1ʳᵉ fois : helm install. Ensuite : scale 1 (rapide, env PVC préservé).
    - Attend pod Running + token Jupyter (kernel prêt).
    """
    import secrets as _secrets
    target_sts = gpu_statefulset(project)
    target_pod = gpu_pod(project)

    with _lock:
        holder = current_holder(namespace)
        switched = False
        services = list_gpu_services(namespace)
        managed = {s["project"] for s in list_gpu_statefulsets(namespace)}
        cible_service = _service_named(services, project, managed)
        if cible_service is not None:
            return _reprendre_un_service(cible_service, holder, namespace,
                                         preempt=preempt, timeout_s=timeout_s)

        # Déjà sur ce projet + pod up → réutilisation directe (pas de cold start).
        if holder and holder["project"] == project and T.pod_running(target_pod, namespace):
            tok = _wait_token(target_pod, namespace, 30)
            _start_watchdog(namespace)
            return {"pod": target_pod, "token": tok, "switched": False,
                    "reused": True, "project": project}

        # Préemption : libérer le slot occupé par un AUTRE projet.
        if preempt and holder and holder["project"] != project:
            _suspend(holder["statefulset"], namespace, True)
            _wait_pod_terminated(f"{holder['statefulset']}-0", namespace,
                                 timeout_s=min(120, timeout_s))
            switched = True

        # Un service déclaré (bureau interactif) qui tient le slot n'est jamais préempté.
        actif = _active_service(services)
        if actif:
            raise _service_actif_error(actif["service"])

        # Pré-check : un pod GPU HORS projets gérés tient-il le slot ?
        # Basé sur les pods (RBAC toujours OK), indépendant du ResourceQuota.
        # On échoue NET (pas de statefulset coincé, pas de timeout 600s) en
        # nommant le détenteur — le broker ne préempte JAMAIS la prod.
        ext = _external_gpu_pod(namespace)
        if ext:
            from .errors import no_gpu_quota
            raise no_gpu_quota(
                f"slot GPU occupé par '{ext[0]}' ({ext[1]}, hors projets gérés). "
                "Libérez-le avant de basculer : arrêt du service via l'UI Onyxia, ou "
                "session_stop(uninstall=true) sur la session qui l'a lancé.")

        # Amener la cible à replicas=1 (install si absente).
        if _sts_exists(target_sts, namespace):
            _suspend(target_sts, namespace, False)
        else:
            _helm_install_gpu(project, namespace,
                              password or _secrets.token_hex(16))
            switched = True

        # Avant l'attente : un pod laissé en file (échec ci-dessous) peut démarrer
        # plus tard et doit rester soumis à la mise à zéro sur inactivité.
        _start_watchdog(namespace)
        if not _wait_pod_running(target_pod, namespace, timeout_s):
            from .errors import MCPToolError
            raise MCPToolError("GPU_POD_TIMEOUT",
                               f"Pod GPU {target_pod} pas Running à temps.",
                               "Cold start GPU ~5-8 min ; réessayez gpu_switch.")
        tok = _wait_token(target_pod, namespace, 120)
        return {"pod": target_pod, "token": tok, "switched": switched,
                "reused": False, "project": project}


def _reprendre_un_service(service: dict, holder: dict | None, namespace: str, *,
                          preempt: bool, timeout_s: int) -> dict:
    """Reprend (scale 1) un service GPU suspendu ; sans session Jupyter, il n'en a pas."""
    sts = service["statefulset"]
    pod = f"{sts}-0"
    base = {"pod": pod, "token": "", "project": service["service"], "service": True}
    if service["replicas"] > 0 and T.pod_running(pod, namespace):
        return {**base, "switched": False, "reused": True}
    switched = False
    if preempt and holder:
        _suspend(holder["statefulset"], namespace, True)
        _wait_pod_terminated(f"{holder['statefulset']}-0", namespace,
                             timeout_s=min(120, timeout_s))
        switched = True
    ext = _external_gpu_pod(namespace)
    if ext:
        from .errors import no_gpu_quota
        raise no_gpu_quota(
            f"slot GPU occupé par '{ext[0]}' ({ext[1]}, hors projets gérés). "
            "Libérez-le avant de basculer : arrêt du service via l'UI Onyxia, ou "
            "session_stop(uninstall=true) sur la session qui l'a lancé.")
    _scale(sts, namespace, 1)
    _start_watchdog(namespace)
    if not _wait_pod_running(pod, namespace, timeout_s):
        from .errors import MCPToolError
        raise MCPToolError("GPU_POD_TIMEOUT", f"Pod {pod} pas Running à temps.",
                           "Suivez-le avec workload_status ; le service reste à replicas=1.")
    return {**base, "switched": switched, "reused": False}


def release(namespace: str, project: str | None = None, confirm: bool = False) -> dict:
    """Scale 0 le pod GPU actif (ou celui du projet) → libère le slot.

    Un service déclaré ne se suspend que sur `confirm=True` : sans elle, l'effet
    est montré et rien n'est fait. Sans `project`, jamais un service.
    """
    with _lock:
        if project:
            services = list_gpu_services(namespace)
            managed = {s["project"] for s in list_gpu_statefulsets(namespace)}
            service = _service_named(services, project, managed)
            if service is not None:
                return _suspendre_un_service(service, namespace, confirm)
            # Toutes les releases du projet (canonique et historique) à replicas>0.
            active = [x for x in list_gpu_statefulsets(namespace)
                      if x["project"] == project and x["replicas"] > 0]
            if active:
                methods = {x["statefulset"]: _suspend(x["statefulset"], namespace, True)
                           for x in active}
                return {"released": project,
                        "statefulset": active[0]["statefulset"],
                        "method": next(iter(methods.values())),
                        "statefulsets": list(methods)}
            sts = gpu_statefulset(project)
            if _sts_exists(sts, namespace):
                return {"released": project, "statefulset": sts,
                        "note": "déjà suspendu"}
            return {"released": None, "note": f"aucun statefulset {sts}"}
        holder = current_holder(namespace)
        if not holder:
            actif = _active_service(list_gpu_services(namespace))
            if actif:
                return {"released": None,
                        "note": f"le slot est tenu par le service '{actif['service']}', qui ne se "
                                f"suspend que nommément : gpu_release(project='{actif['service']}', confirm=true)"}
            return {"released": None, "note": "aucun pod GPU actif"}
        method = _suspend(holder["statefulset"], namespace, True)
        return {"released": holder["project"], "statefulset": holder["statefulset"],
                "method": method}


def _suspendre_un_service(service: dict, namespace: str, confirm: bool) -> dict:
    nom, sts = service["service"], service["statefulset"]
    if service["replicas"] == 0:
        return {"released": nom, "statefulset": sts, "service": True, "note": "déjà suspendu"}
    if not confirm:
        return {"released": None, "confirmation_requise": True, "service": nom,
                "statefulset": sts,
                "effet": f"arrête le service '{nom}' (le volume est conservé) et libère le slot GPU ; "
                         f"reprise : gpu_switch(project='{nom}')",
                "suite": f"rappeler gpu_release(project='{nom}', confirm=true) une fois la personne d'accord"}
    _scale(sts, namespace, 0)
    return {"released": nom, "statefulset": sts, "service": True, "method": "scale"}


# ── Statut + utilisation ──────────────────────────────────────────────────────

def gpu_utilization(pod: str, namespace: str) -> dict:
    rc, out, _ = T.exec_shell(
        pod, namespace,
        "nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total "
        "--format=csv,noheader,nounits 2>/dev/null || echo NA", timeout=20)
    line = (out or "").strip().splitlines()[0] if out.strip() else "NA"
    if line == "NA" or "," not in line:
        return {"util_pct": None, "vram_used_mb": None, "vram_total_mb": None}
    parts = [p.strip() for p in line.split(",")]
    try:
        return {"util_pct": int(parts[0]), "vram_used_mb": int(parts[1]),
                "vram_total_mb": int(parts[2])}
    except Exception:
        return {"util_pct": None, "vram_used_mb": None, "vram_total_mb": None}


def status(namespace: str) -> dict:
    projects = list_gpu_statefulsets(namespace)
    holder = current_holder(namespace)          # projet géré qui tient le slot
    found = _external_gpu_pod(namespace)         # pod hors broker (prod, lancement direct)
    ext = found[0] if found else None
    services = list_gpu_services(namespace)
    actif = _active_service(services)            # service déclaré (suspendable) qui tient le slot
    used, limit = _gpu_quota(namespace)
    out = {
        "managed_holder": holder["project"] if holder else None,
        "service_holder": ({"service": actif["service"], "statefulset": actif["statefulset"]}
                           if actif else None),
        "gpu_services": sorted(s["service"] for s in services),
        "external_holder": ext,                  # ex: zebra-gpu-bridge (prod)
        "external_holder_phase": found[1] if found else None,
        "gpu_projects": sorted({p["project"] for p in projects}),
        "quota": {"used": used, "limit": limit},
        "slot_free": (holder is None and ext is None and actif is None
                      and (not limit or used < limit)),
    }
    if holder:
        pod = f"{holder['statefulset']}-0"
        if T.pod_running(pod, namespace):
            out["utilization"] = gpu_utilization(pod, namespace)
    return out


# ── Watchdog idle util-aware (B2) ─────────────────────────────────────────────

_UNSCHEDULABLE_GRACE_S = int(
    __import__("os").getenv("PASSERELLE_GPU_UNSCHEDULABLE_S", "60"))

_IDLE_THRESHOLD_PCT = 5
_IDLE_MINUTES = int(__import__("os").getenv("PASSERELLE_GPU_IDLE_MIN", "30"))
_CHECK_EVERY_S = 120
_idle_since: dict[str, float] = {}


def _start_watchdog(namespace: str) -> None:
    global _watchdog_started
    if _watchdog_started:
        return
    _watchdog_started = True
    t = threading.Thread(target=_watchdog_loop, args=(namespace,), daemon=True)
    t.start()


def _watchdog_loop(namespace: str) -> None:
    """Scale 0 le pod GPU si util≈0 pendant _IDLE_MINUTES. Ne coupe jamais un
    training actif (util>seuil remet le compteur à zéro)."""
    while True:
        time.sleep(_CHECK_EVERY_S)
        try:
            holder = current_holder(namespace)
            if not holder:
                _idle_since.clear()
                continue
            pod = f"{holder['statefulset']}-0"
            if not T.pod_running(pod, namespace):
                continue
            u = gpu_utilization(pod, namespace)
            util = u.get("util_pct")
            key = holder["project"]
            if util is None or util > _IDLE_THRESHOLD_PCT:
                _idle_since.pop(key, None)          # actif → reset
                continue
            first = _idle_since.setdefault(key, time.time())
            if time.time() - first > _IDLE_MINUTES * 60:
                _scale(holder["statefulset"], namespace, 0)
                _idle_since.pop(key, None)
        except Exception:
            continue
