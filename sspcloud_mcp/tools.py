"""
sspcloud_mcp.tools — Surface d'outils MCP (schémas + handlers).

Chaque outil est une fonction async (mgr, args) -> dict, bornée en tokens.
Les schémas JSON sont exposés à l'agent via tools/list.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid

from . import repo_sync
from . import validation as V
from . import transports as T
from . import deploy_ops as D
from . import gpu_broker as G
from . import onyxia_registry as O
from . import ops
from . import shell_policy
from .errors import MCPToolError
from .session import SYNC_BUDGET_S

_SHELL_WRITE_MAX = 64_000   # base64 (+33 %) reste sous MAX_ARG_STRLEN (128 Kio)
_SHELL_READ_MAX = 1_000_000  # la sortie de kubectl est tenue en memoire par le serveur

_NS_DEFAULT = os.getenv("SSPCLOUD_NAMESPACE", "")


def _pod_namespace() -> str:
    """Namespace du pod courant (in-cluster) via le ServiceAccount monté."""
    try:
        with open("/var/run/secrets/kubernetes.io/serviceaccount/namespace") as f:
            return f.read().strip()
    except Exception:
        return ""


def _ns(args: dict) -> str:
    ns = args.get("namespace") or _NS_DEFAULT or _pod_namespace()
    if not ns:
        raise MCPToolError("NO_NAMESPACE", "Namespace SSPCloud non défini.",
                           "Passez namespace=... ou exportez SSPCLOUD_NAMESPACE.")
    return ns


# ── Handlers ──────────────────────────────────────────────────────────────────

async def session_start(mgr, args: dict) -> dict:
    mode = args.get("mode", "jupyter")
    if mode not in ("jupyter", "shell"):
        raise V.argument_invalide("mode", mode, "'jupyter' ou 'shell'.")
    if mode == "shell":
        shell_policy.require_enabled()
    project = V.nom_projet(args["project"]) if args.get("project") else ""
    sid = (args.get("session_id") or
           (f"proj-{project}" if project else f"dev-{uuid.uuid4().hex[:8]}"))
    attach = args.get("attach_pod") or ""
    if mode == "shell":
        attach = V.nom_k8s("attach_pod", attach)
        shell_policy.require_pod(attach)
    if (not attach and not args.get("public_url") and not args.get("launch_chart")
            and not project and not T.in_cluster()):
        attach = os.getenv("PASSERELLE_MCP_POD", "")
    s = await mgr.start(
        namespace=_ns(args), session_id=sid,
        attach_pod=attach,
        public_url=args.get("public_url", ""),
        token=args.get("token", ""),
        launch_chart=args.get("launch_chart", ""),
        gpu=bool(args.get("gpu", False)),
        idle_minutes=int(args.get("idle_minutes", 30)),
        jupyter_password=args.get("jupyter_password", ""),
        mode=mode,
    )
    if project:
        s.workdir = f"{s.workdir.rstrip('/')}/projects/{project}"
        s.repo_path = s.repo_path or s.workdir
        mgr._save()
    return {"session_id": s.id, "pod": s.pod, "namespace": s.namespace,
            "gpu": s.gpu, "base_url": s.base_url, "workdir": s.workdir,
            "mode": s.mode, "project": project or None}


async def session_status(mgr, args: dict) -> dict:
    sid = args.get("session_id")
    if not sid:
        return {"sessions": [
            {"session_id": s.id, "pod": s.pod, "gpu": s.gpu,
             "idle_s": round(time.time() - s.last_active)}
            for s in mgr.list()]}
    s = mgr.get(sid)
    return {"session_id": s.id, "pod": s.pod, "namespace": s.namespace,
            "gpu": s.gpu, "base_url": s.base_url, "repo_path": s.repo_path,
            "kernel_alive": bool(s._kernel and s._kernel.alive),
            "idle_s": round(time.time() - s.last_active),
            "uptime_s": round(time.time() - s.created_at)}


async def exec_tool(mgr, args: dict) -> dict:
    sid = args["session_id"]
    code = args["code"]
    lang = args.get("lang", "python")
    timeout = float(args.get("timeout", SYNC_BUDGET_S))
    if args.get("background"):
        # Traitement long détaché → handle immédiat, suivre avec job_poll.
        return await mgr.exec_background(sid, code, lang=lang)
    if lang == "bash":
        return await mgr.exec_bash(sid, code, timeout=timeout)
    res = await mgr.exec_python(sid, code, timeout=timeout)
    return res.to_dict()


async def job_poll(mgr, args: dict) -> dict:
    return await mgr.poll_job(args["session_id"], args["job_id"])


async def push_repo(mgr, args: dict) -> dict:
    return await repo_sync.push_repo(
        mgr, args["session_id"], args["source"],
        dest=args.get("dest", ""), branch=args.get("branch", ""))


async def write_file(mgr, args: dict) -> dict:
    sid, path, content = args["session_id"], args["path"], args["content"]
    import base64
    b64 = base64.b64encode(content.encode()).decode()
    if mgr.get(sid).mode == "shell":
        import shlex
        octets = len(content.encode())
        if octets > _SHELL_WRITE_MAX:
            raise MCPToolError(
                "FILE_TOO_LARGE",
                f"Contenu de {octets} octets : plafond {_SHELL_WRITE_MAX} en mode shell "
                "(le contenu passe dans un seul argument de commande, limité à 128 Kio).",
                "Écrivez en plusieurs fichiers, ou utilisez une session mode jupyter.")
        q = shlex.quote(path)
        r = await mgr.exec_bash(
            sid, f"mkdir -p \"$(dirname {q})\" && echo {b64} | base64 -d > {q} "
                 f"&& wc -c < {q}", timeout=60)
        if r["rc"] != 0:
            raise MCPToolError("WRITE_FAILED", r["stderr"].strip()[:200] or "écriture impossible",
                               "Vérifiez le chemin et les permissions.")
        return {"path": path, "bytes": int(r["stdout"].strip() or 0)}
    code = (
        "import base64, os\n"
        f"_p = {path!r}\n"
        "os.makedirs(os.path.dirname(_p) or '.', exist_ok=True)\n"
        f"open(_p,'wb').write(base64.b64decode({b64!r}))\n"
        "print('WROTE', os.path.getsize(_p))\n"
    )
    res = await mgr.exec_python(sid, code, timeout=60)
    if "WROTE" not in res.stdout:
        raise MCPToolError("WRITE_FAILED",
                           (res.error or {}).get("evalue", "écriture impossible"),
                           "Vérifiez le chemin et les permissions.")
    return {"path": path, "bytes": int(res.stdout.split("WROTE")[1].split()[0])}


async def read_file(mgr, args: dict) -> dict:
    sid, path = args["session_id"], args["path"]
    maxb = int(args.get("max_bytes", 100_000))
    if mgr.get(sid).mode == "shell":
        import shlex
        maxb = max(0, min(maxb, _SHELL_READ_MAX))
        r = await mgr.exec_bash(
            sid, f"head -c {maxb + 1} {shlex.quote(path)}", timeout=60)
        if r["rc"] != 0:
            raise MCPToolError("READ_FAILED", r["stderr"].strip()[:200] or path,
                               "Vérifiez le chemin (list_files).")
        return {"content": r["stdout"][:maxb], "truncated": len(r["stdout"]) > maxb}
    code = (
        "import os\n"
        f"_p = {path!r}\n"
        f"_d = open(_p,'r',errors='replace').read({maxb + 1})\n"
        f"print('TRUNC' if len(_d) > {maxb} else 'FULL')\n"
        f"import sys; sys.stdout.write(_d[:{maxb}])\n"
    )
    res = await mgr.exec_python(sid, code, timeout=60)
    if res.error:
        raise MCPToolError("READ_FAILED", res.error.get("evalue", path),
                           "Vérifiez le chemin (list_files).")
    lines = res.stdout.split("\n", 1)
    truncated = lines[0].strip() == "TRUNC"
    return {"content": lines[1] if len(lines) > 1 else "", "truncated": truncated}


async def list_files(mgr, args: dict) -> dict:
    sid = args["session_id"]
    path = args.get("path", "")
    try:
        depth = max(1, min(int(args.get("depth", 2)), 10))
    except (TypeError, ValueError):
        raise V.argument_invalide("depth", args.get("depth"), "un entier de 1 a 10.")
    s = mgr.get(sid)
    root = path or s.repo_path or s.workdir
    r = await mgr.exec_bash(
        sid, f"cd {V.chemin_pour_cd(root)} 2>/dev/null && find . -maxdepth {depth} "
             f"-not -path '*/.git/*' | head -300", timeout=60)
    return {"root": root, "tree": r["stdout"]}


async def pull_artifact(mgr, args: dict) -> dict:
    return await repo_sync.pull_artifact(
        mgr, args["session_id"], args["path"], args.get("local", ""))


async def gpu_status(mgr, args: dict) -> dict:
    # Avec project : contrôle de conformité au contrat du broker (sans session).
    if args.get("project") and not args.get("session_id"):
        ns = _ns(args)
        return await asyncio.get_event_loop().run_in_executor(
            None, lambda: G.contract(args["project"], ns))
    # Sans session_id : état du SLOT GPU (quel projet le détient, util%).
    if not args.get("session_id"):
        ns = _ns(args)
        return await asyncio.get_event_loop().run_in_executor(
            None, lambda: G.status(ns))
    # Avec session_id : nvidia-smi du pod de la session.
    r = await mgr.exec_bash(
        args["session_id"],
        "nvidia-smi --query-gpu=name,memory.used,memory.total "
        "--format=csv,noheader 2>/dev/null || echo 'NO-GPU'", timeout=30)
    out = r["stdout"].strip()
    return {"available": "NO-GPU" not in out and bool(out), "raw": out}


async def gpu_switch(mgr, args: dict) -> dict:
    """Fait basculer le slot GPU vers le pod GPU du projet (scale ↑ cible,
    scale ↓ les autres proj-*-gpu). Attache une session au kernel GPU."""
    project = args.get("project") or args.get("name", "")
    if not project:
        raise MCPToolError("PROJECT_REQUIRED", "project requis.",
                           "Ex: gpu_switch(project='claris-open').")
    project = V.nom_projet(project)
    ns = _ns(args)
    preempt = bool(args.get("preempt", True))
    info = await asyncio.get_event_loop().run_in_executor(
        None, lambda: G.ensure_slot(project, ns, preempt=preempt))
    if info.get("service"):
        # Un service GPU déclaré n'a pas de kernel Jupyter : aucune session ne s'attache.
        return {"project": project, "pod": info["pod"], "service": True, "gpu": True,
                "switched": info.get("switched"), "reused": info.get("reused")}
    sid = args.get("session_id") or f"gpu-{project}"
    s = await mgr.start(namespace=ns, session_id=sid, attach_pod=info["pod"],
                        token=info.get("token", ""), gpu=True,
                        idle_minutes=int(args.get("idle_minutes", 30)))
    s.workdir = f"/home/onyxia/work/projects/{project}"
    s.repo_path = s.repo_path or s.workdir
    mgr._save()
    return await _with_access(
        {"session_id": s.id, "project": project, "pod": info["pod"],
         "gpu": True, "base_url": s.base_url, "workdir": s.workdir,
         "switched": info.get("switched"), "reused": info.get("reused")}, ns)


async def gpu_release(mgr, args: dict) -> dict:
    """Scale 0 le pod GPU actif (ou du projet) → libère le slot GPU.

    Un service GPU déclaré ne se suspend qu'avec `confirm=true` (sinon : l'effet)."""
    ns = _ns(args)
    return await asyncio.get_event_loop().run_in_executor(
        None, lambda: G.release(ns, args.get("project"), bool(args.get("confirm", False))))


async def pod_info(mgr, args: dict) -> dict:
    """Accès et service d'un pod : le NOTES.txt de sa release Helm (URL Ouvrir,
    mot de passe masqué), son état et sa visibilité Onyxia."""
    ns = _ns(args)
    pod = args.get("pod", "")
    if not pod and args.get("session_id"):
        pod = mgr.get(args["session_id"]).pod
    release = args.get("release") or O.release_of_pod(pod)
    if not release:
        raise MCPToolError("RELEASE_UNKNOWN",
                           f"Release introuvable pour '{pod or '?'}'.",
                           "Passez release=<nom> ou un pod de chart interactif "
                           "(<release>-jupyter-python-0).")
    loop = asyncio.get_event_loop()

    def _collect() -> dict:
        info = {"release": release, "pod": pod or f"{release}-?",
                "namespace": ns,
                "visible_onyxia": T.kubectl(
                    "get", "secret", O.secret_name(release),
                    namespace=ns, timeout=10)[0] == 0,
                "gere_par_le_service": O.is_managed(release, ns),
                "acces": O.notes(release, ns, bool(args.get("reveal", False)))}
        if pod:
            info["phase"] = T.kubectl(
                "get", "pod", pod, "-o", "jsonpath={.status.phase}",
                namespace=ns, timeout=10)[1].strip() or "inconnue"
        return info

    return await loop.run_in_executor(None, _collect)


async def _en_fil(fonction, *a, **k) -> dict:
    """kubectl est bloquant : hors de la boucle d'événements."""
    return await asyncio.get_event_loop().run_in_executor(None, lambda: fonction(*a, **k))


async def workload_status(_mgr, args: dict) -> dict:
    """État d'un Deployment, StatefulSet ou pod : réplicas, images, pods, causes d'attente."""
    return await _en_fil(ops.statut, args.get("target", ""), _ns(args))


async def workload_logs(_mgr, args: dict) -> dict:
    """Journaux d'un pod (ou des pods d'un workload), secrets masqués, sortie bornée."""
    return await _en_fil(
        ops.journaux, args.get("target", ""), _ns(args),
        lignes=args.get("tail", 100), depuis=args.get("since", ""),
        precedent=bool(args.get("previous", False)),
        conteneur=args.get("container", ""))


async def workload_events(_mgr, args: dict) -> dict:
    """Événements Kubernetes d'une cible, ou alertes (Warning) du namespace sans cible."""
    return await _en_fil(ops.evenements, args.get("target", ""), _ns(args),
                         limite=args.get("limit", 30))


async def workload_restart(_mgr, args: dict) -> dict:
    """Redémarre un Deployment/StatefulSet (ou un pod à contrôleur) : aperçu, puis confirm=true."""
    return await _en_fil(ops.redemarrer, args.get("target", ""), _ns(args),
                         confirmer=bool(args.get("confirm", False)))


async def pod_register(mgr, args: dict) -> dict:
    """Rend visibles dans Onyxia « Mes services » des pods Helm existants."""
    ns = _ns(args)
    raw = args.get("release", "")
    names = [x.strip() for x in raw.split(",") if x.strip()] if raw else None
    if args.get("sync_suspend"):
        # Aligne Helm (global.suspend) sur les pods mis à 0 par kubectl scale.
        return await asyncio.get_event_loop().run_in_executor(
            None, lambda: O.sync_suspension(ns, names, bool(args.get("dry_run", False))))
    if not names and not args.get("all"):
        # Garde-fou : sans cible explicite, simple aperçu (ni écriture, ni suppression).
        args = {**args, "dry_run": True}
    return await asyncio.get_event_loop().run_in_executor(
        None, lambda: O.adopt(ns, names, bool(args.get("dry_run", False))))


async def _with_access(result: dict, namespace: str) -> dict:
    """Ajoute le résumé d'accès (NOTES.txt) au retour d'un lancement de pod."""
    release = O.release_of_pod(result.get("pod", ""))
    if release:
        result["acces"] = await asyncio.get_event_loop().run_in_executor(
            None, lambda: O.notes(release, namespace))
    return result


async def session_stop(mgr, args: dict) -> dict:
    return await mgr.stop(args["session_id"],
                          uninstall=bool(args.get("uninstall", False)))


async def list_pods_tool(_mgr, args: dict) -> dict:
    return await D.list_pods(args.get("namespace", ""), args.get("name_filter", ""))


async def project_bind(mgr, args: dict) -> dict:
    """Attache une session à un pod existant (par nom ou filtre projet)."""
    project = args.get("project", "")
    pod = args.get("pod") or args.get("attach_pod", "")
    if not pod and project:
        lp = await D.list_pods(args.get("namespace", ""), project)
        running = [p for p in lp["pods"] if p["status"] == "Running"]
        if not running:
            raise MCPToolError("POD_NOT_FOUND",
                               f"Aucun pod Running pour '{project}'.",
                               "list_pods pour voir les pods disponibles.")
        pod = running[0]["name"]
    if not pod:
        raise MCPToolError("POD_REQUIRED", "Indiquez pod ou project.",
                           "list_pods puis project_bind(pod=...).")
    bind_args = {**args, "attach_pod": pod}
    if project:
        bind_args.setdefault("project", project)
    return await session_start(mgr, bind_args)


async def project_start(mgr, args: dict) -> dict:
    """Lance un nouveau pod helm (dev ou GPU) pour un projet."""
    project = args.get("project") or args.get("name", "")
    if not project:
        raise MCPToolError("PROJECT_REQUIRED", "project requis.",
                           "Ex: project_start(project='zebra-dev', gpu=false).")
    gpu = bool(args.get("gpu", False))
    # GPU → passe par le broker (slot unique, bascule par projet, préemption).
    if gpu:
        return await gpu_switch(mgr, {**args, "project": project})
    # CPU → pod dev persistant du projet (coexistent, hors quota).
    start_args = {
        **args,
        "project": project,
        "session_id": args.get("session_id") or f"proj-{project}",
        "launch_chart": "jupyter-python",
        "gpu": False,
        "attach_pod": "",  # force helm, pas in-cluster
    }
    return await _with_access(await session_start(mgr, start_args), _ns(args))


async def service_scaffold(_mgr, args: dict) -> dict:
    return D.scaffold_service(
        args["name"],
        module=args.get("module", "app.main:app"),
        port=int(args.get("port", 8000)),
        access=args.get("access", "public"),
    )


async def service_provision(_mgr, args: dict) -> dict:
    return await D.provision_service(
        args["yaml_path"],
        packages=args.get("packages", ""),
        models=args.get("models"),
        subdirs=args.get("subdirs", "core,api"),
    )


async def service_deploy(_mgr, args: dict) -> dict:
    return await D.deploy_service(args["yaml_path"])


async def service_status_tool(_mgr, args: dict) -> dict:
    return await D.service_status(args["yaml_path"])


async def service_stop_tool(_mgr, args: dict) -> dict:
    return await D.service_stop(args["yaml_path"])


async def service_warm(_mgr, args: dict) -> dict:
    return await D.service_warm(args["yaml_path"])


async def expose_public(mgr, args: dict) -> dict:
    """Expose un port du pod de la session à une URL HTTPS publique."""
    sid = args.get("session_id")
    if sid:
        s = mgr.get(sid)
        pod, ns = s.pod, s.namespace
    else:
        pod, ns = args.get("pod", ""), _ns(args)
    if not pod:
        raise MCPToolError("POD_REQUIRED", "session_id (ou pod) requis.",
                           "expose_public(session_id=...) après session_start.")
    port = args.get("port", 8000)
    if isinstance(port, str) and port.strip().isdigit():
        port = int(port)               # "8080" est accepte ; True, 80.9, "abc" ne le sont pas
    port = V.port(port)
    return await D.expose_pod(pod, ns, port=port,
                              name=args.get("name", ""), path=args.get("path", "/"))


async def unexpose_public(mgr, args: dict) -> dict:
    """Retire l'exposition publique (Service + Ingress)."""
    sid = args.get("session_id")
    ns = mgr.get(sid).namespace if sid else _ns(args)
    name = args.get("name") or (mgr.get(sid).pod if sid else "")
    if not name:
        raise MCPToolError("NAME_REQUIRED", "name ou session_id requis.",
                           "Passez le même name qu'à expose_public.")
    return await D.unexpose_pod(ns, name)


_UNITES = {"Mi": 2 ** 20, "Gi": 2 ** 30, "Ti": 2 ** 40, "M": 10 ** 6, "G": 10 ** 9, "T": 10 ** 12}


def taille_octets(taille: str) -> int:
    """'500Gi' -> octets. Unites Kubernetes Mi, Gi, Ti, M, G, T (entier)."""
    import re
    m = re.fullmatch(r"(\d+)(Mi|Gi|Ti|M|G|T)", str(taille).strip())
    if not m:
        raise MCPToolError("SIZE_INVALID", f"Taille invalide : {taille!r}",
                           "Ex: size='500Gi' (unites Mi, Gi, Ti).")
    return int(m.group(1)) * _UNITES[m.group(2)]


def _sync_helm_size(pod: str, ns: str, size: str) -> str:
    """Aligne `persistence.size` de la release Helm sur le volume agrandi.

    Sans cela, Helm tenterait de réduire le PVC au prochain upgrade : Suspendre et
    Reprendre (Onyxia ou service) échoueraient pour ce pod.
    """
    release = O.release_of_pod(pod)
    if not release:
        return "ignoré : pod hors chart interactif"
    ok, err = O.helm_upgrade_values(release, ns, {"persistence.size": size})
    return "persistence.size aligné" if ok else f"non synchronisé : {err[:150]}"


def _volume_resize_sync(pod: str, ns: str, size: str, pvc: str, dry_run: bool) -> dict:
    import json
    cible = taille_octets(size)
    if pvc:
        claims = [pvc]
    else:
        rc, out, err = T.kubectl("get", "pod", pod, "-o",
                                 "jsonpath={.spec.volumes[*].persistentVolumeClaim.claimName}",
                                 namespace=ns, timeout=20)
        T._raise_if_forbidden(rc, err)
        claims = out.split()
        if rc != 0 or not claims:
            raise MCPToolError("PVC_NOT_FOUND", f"Aucun volume persistant trouve pour {pod}",
                               "Passez pvc=<nom> explicitement.")
    resultats = []
    for c in claims:
        rc, out, err = T.kubectl("get", "pvc", c, "-o", "json", namespace=ns, timeout=20)
        T._raise_if_forbidden(rc, err)
        if rc != 0:
            resultats.append({"pvc": c, "erreur": err.strip()[:200]})
            continue
        d = json.loads(out)
        avant = d["spec"]["resources"]["requests"]["storage"]
        classe = d["spec"].get("storageClassName", "")
        rc2, out2, _ = T.kubectl("get", "storageclass", classe, "-o",
                                 "jsonpath={.allowVolumeExpansion}", timeout=15)
        extensible = out2.strip() if rc2 == 0 else "inconnu (lecture de la classe refusee)"
        r = {"pvc": c, "avant": avant, "demande": size, "classe": classe, "extensible": extensible}
        if taille_octets(avant) >= cible:
            r["statut"] = "inchange : un volume ne se reduit pas (taille demandee <= actuelle)"
        elif dry_run:
            r["statut"] = "dry_run : rien modifie"
        else:
            patch = json.dumps({"spec": {"resources": {"requests": {"storage": size}}}})
            rc3, out3, err3 = T.kubectl("patch", "pvc", c, "-p", patch, namespace=ns, timeout=30)
            T._raise_if_forbidden(rc3, err3)
            r["statut"] = "agrandissement demande" if rc3 == 0 else "refus : " + err3.strip()[:300]
            rc4, out4, _ = T.kubectl("get", "pvc", c, "-o",
                                     "jsonpath={.status.capacity.storage} {.status.conditions[*].type}",
                                     namespace=ns, timeout=15)
            r["etat"] = out4.strip() if rc4 == 0 else ""
            if rc3 == 0:
                r["helm"] = _sync_helm_size(pod, ns, size)
        resultats.append(r)
    return {"pod": pod, "namespace": ns, "volumes": resultats,
            "note": ("FileSystemResizePending : le systeme de fichiers s'agrandit au prochain "
                     "montage (redemarrage du pod) si le pilote ne le fait pas a chaud.")}


async def volume_resize(mgr, args: dict) -> dict:
    """Agrandit le(s) volume(s) persistant(s) du pod d'une session (kubectl patch pvc)."""
    sid = args.get("session_id")
    if sid:
        s = mgr.get(sid)
        pod, ns = s.pod, s.namespace
    else:
        pod, ns = args.get("pod", ""), _ns(args)
    if not pod and not args.get("pvc"):
        raise MCPToolError("POD_REQUIRED", "session_id, pod ou pvc requis.",
                           "volume_resize(session_id=..., size='500Gi').")
    size = args.get("size", "")
    taille_octets(size)
    return await asyncio.get_event_loop().run_in_executor(
        None, lambda: _volume_resize_sync(pod, ns, size, args.get("pvc", ""),
                                          bool(args.get("dry_run", False))))


# ── Registre : nom → (handler, description, schéma) ───────────────────────────

def _s(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required}

_STR = {"type": "string"}
_BOOL = {"type": "boolean"}
_INT = {"type": "integer"}

TOOLS: dict = {
    "session_start": (session_start,
        "Ouvre une session de dev distante sur SSPCloud : attache un pod existant "
        "(attach_pod) OU se connecte via URL publique (public_url+token) OU lance un "
        "pod (launch_chart, gpu). mode='shell' : transport kubectl exec (sans Jupyter, "
        "nécessite SHELL_MODE_ENABLED=true côté serveur). Retourne un session_id réutilisable.",
        _s({"namespace": _STR, "session_id": _STR, "project": _STR,
            "attach_pod": _STR, "public_url": _STR, "token": _STR,
            "launch_chart": _STR, "gpu": _BOOL, "idle_minutes": _INT,
            "jupyter_password": _STR,
            "mode": {"type": "string", "enum": ["jupyter", "shell"],
                     "description": "Transport : 'jupyter' (kernel stateful, défaut) "
                                    "ou 'shell' (kubectl exec, sans Jupyter)."}},
           [])),

    "session_status": (session_status,
        "État d'une session (pod, GPU, kernel, uptime). Sans session_id : liste "
        "toutes les sessions.",
        _s({"session_id": _STR}, [])),

    "exec": (exec_tool,
        "Exécute du code dans le pod. lang=python (kernel STATEFUL : variables et "
        "modèle GPU persistent entre appels) ou lang=bash (shell). Sorties bornées. "
        "background=true : traitement long détaché (entraînement...) → retourne un "
        "job_id, suivre avec job_poll ; ne bloque pas le kernel. Un appel "
        f"synchrone est plafonné à {SYNC_BUDGET_S:.0f}s (timeout au-delà ignoré) : "
        "tout ce qui peut dépasser doit passer en background=true.",
        _s({"session_id": _STR, "code": _STR,
            "lang": {"type": "string", "enum": ["python", "bash"]},
            "timeout": _INT, "background": _BOOL}, ["session_id", "code"])),

    "job_poll": (job_poll,
        "État d'un traitement lancé en background (exec background=true) : "
        "running/terminé (+ code de sortie) et fin du log.",
        _s({"session_id": _STR, "job_id": _STR}, ["session_id", "job_id"])),

    "push_repo": (push_repo,
        "Envoie un repo dans le pod : URL git (github.com/org/repo, https://...git) "
        "→ git clone ; chemin local → upload. Retourne le chemin dans le pod + sha.",
        _s({"session_id": _STR, "source": _STR, "dest": _STR, "branch": _STR},
           ["session_id", "source"])),

    "write_file": (write_file,
        "Écrit un fichier texte dans le pod (édition ciblée).",
        _s({"session_id": _STR, "path": _STR, "content": _STR},
           ["session_id", "path", "content"])),

    "read_file": (read_file,
        "Lit un fichier du pod (borné à max_bytes, défaut 100 Ko).",
        _s({"session_id": _STR, "path": _STR, "max_bytes": _INT},
           ["session_id", "path"])),

    "list_files": (list_files,
        "Arbre des fichiers dans le pod (défaut : repo courant, profondeur 2).",
        _s({"session_id": _STR, "path": _STR, "depth": _INT}, ["session_id"])),

    "pull_artifact": (pull_artifact,
        "Rapatrie un fichier du pod (livrable, checkpoint...). Serveur local "
        "(stdio) : écrit sur le PC (local = chemin cible). Serveur distant (HTTP) : "
        "renvoie le contenu dans la réponse (content, ou content_base64 si binaire), "
        "max 1 Mo ; local est alors ignoré.",
        _s({"session_id": _STR, "path": _STR, "local": _STR},
           ["session_id", "path"])),

    "gpu_status": (gpu_status,
        "État du GPU. Sans argument : état du SLOT (quel projet le détient, util%, "
        "VRAM). Avec session_id : nvidia-smi du pod de la session. Avec project : "
        "contrôle de conformité du pod GPU au contrat du broker (nom, GPU demandé, "
        "PVC, release Helm, visibilité Onyxia).",
        _s({"session_id": _STR, "project": _STR, "namespace": _STR}, [])),

    "pod_register": (pod_register,
        "Rend visibles dans Onyxia « Mes services » des pods Helm déjà lancés "
        "(jupyter-python, jupyter-pytorch-gpu, vscode-python) : release=a,b ou all=true. "
        "Sans cible, aperçu seulement (dry_run). Ils restent hors de portée de "
        "session_stop(uninstall) : seul Onyxia peut les supprimer. sync_suspend=true : "
        "aligne l'état Helm sur les pods suspendus à la main (sinon Onyxia les "
        "affiche « Démarrage du conteneur »).",
        _s({"release": _STR, "all": _BOOL, "dry_run": _BOOL, "sync_suspend": _BOOL,
            "namespace": _STR}, [])),

    "workload_status": (workload_status,
        "État d'un Deployment, StatefulSet ou pod du namespace (lecture seule) : réplicas, "
        "images, pods avec phase, redémarrages, état des conteneurs et cause d'attente "
        "(GPU, volume, image). target = 'mcp', 'statefulset/atelier' ou 'pod/atelier-0'.",
        _s({"target": _STR, "namespace": _STR}, ["target"])),

    "workload_logs": (workload_logs,
        "Journaux d'un pod ou des pods d'un workload (lecture seule, jetons et mots de "
        "passe masqués, 500 lignes et 20 Ko au plus). Sert à comprendre un pod qui ne "
        "répond pas ou une erreur du service. previous=true : conteneur précédent.",
        _s({"target": _STR, "tail": _INT, "since": _STR, "previous": _BOOL,
            "container": _STR, "namespace": _STR}, ["target"])),

    "workload_events": (workload_events,
        "Événements Kubernetes d'une cible (lecture seule) : pourquoi un pod est en attente, "
        "une image ne se tire pas, un volume ne se monte pas. Sans target : les alertes "
        "(Warning) du namespace.",
        _s({"target": _STR, "limit": _INT, "namespace": _STR}, [])),

    "workload_restart": (workload_restart,
        "Redémarre un Deployment ou un StatefulSet du namespace (rollout restart), ou un pod "
        "qui a un contrôleur. Sans confirm=true : APERÇU seulement (action, pods concernés), "
        "rien n'est exécuté ; rappeler avec confirm=true pour agir. Sert à déployer une "
        "nouvelle image du service (target='mcp') ou à relancer un service bloqué "
        "(target='statefulset/atelier'). Refuse un pod sans contrôleur et un StatefulSet à 0 "
        "réplica. L'interruption est brève.",
        _s({"target": _STR, "confirm": _BOOL, "namespace": _STR}, ["target"])),

    "pod_info": (pod_info,
        "Accès et service d'un pod lancé par Helm : résume son NOTES.txt (URL "
        "Ouvrir, mot de passe masqué sauf reveal=true), son état et sa visibilité "
        "dans Onyxia « Mes services ». Passez session_id, pod ou release.",
        _s({"session_id": _STR, "pod": _STR, "release": _STR, "namespace": _STR,
            "reveal": _BOOL}, [])),

    "gpu_switch": (gpu_switch,
        "Fait BASCULER le slot GPU unique vers le pod GPU du projet : scale ↑ sa "
        "cible, scale ↓ les autres proj-*-gpu (préemption). 1ʳᵉ fois = helm install "
        "(cold start ~5-8 min), ensuite = scale rapide (env PVC du projet préservé). "
        "Retourne une session attachée au kernel GPU. Un service GPU déclaré (suspendu "
        "par gpu_release) se reprend de même, sans session ; un service actif n'est "
        "jamais préempté (GPU_SERVICE_ACTIF).",
        _s({"project": _STR, "preempt": _BOOL, "idle_minutes": _INT,
            "namespace": _STR, "session_id": _STR, "name": _STR}, ["project"])),

    "gpu_release": (gpu_release,
        "Scale 0 le pod GPU actif (ou d'un projet) → libère le slot GPU pour un "
        "autre projet, sans détruire l'environnement (PVC conservé). Un service GPU "
        "déclaré (bureau interactif) ne se suspend que nommément et avec confirm=true : "
        "sans elle, l'effet est montré et rien n'est fait.",
        _s({"project": _STR, "namespace": _STR, "confirm": _BOOL}, [])),

    "session_stop": (session_stop,
        "Ferme la session : kernel + port-forward. uninstall=true supprime aussi "
        "le pod (helm uninstall) pour libérer le quota GPU.",
        _s({"session_id": _STR, "uninstall": _BOOL}, ["session_id"])),

    "list_pods": (list_pods_tool,
        "Liste les pods et statefulsets du namespace SSPCloud (filtre optionnel).",
        _s({"namespace": _STR, "name_filter": _STR}, [])),

    "project_bind": (project_bind,
        "Attache une session dev à un pod existant (nom ou filtre projet).",
        _s({"project": _STR, "pod": _STR, "namespace": _STR, "session_id": _STR,
            "attach_pod": _STR}, [])),

    "project_start": (project_start,
        "Lance un pod helm dédié pour un projet (jupyter-python, ou GPU avec "
        "gpu=true). Visible dans Onyxia « Mes services » ; retourne aussi `acces` "
        "(NOTES.txt : URL, mot de passe masqué). `chart` n'est pas pris en compte.",
        _s({"project": _STR, "gpu": _BOOL, "chart": _STR, "namespace": _STR,
            "name": _STR, "session_id": _STR}, ["project"])),

    "service_scaffold": (service_scaffold,
        "Génère un fichier <name>.service.yml minimal dans le workspace pod.",
        _s({"name": _STR, "module": _STR, "port": _INT, "access": _STR}, ["name"])),

    "service_provision": (service_provision,
        "Upload packages/modèles vers S3 (passerelle provision). Prérequis au deploy.",
        _s({"yaml_path": _STR, "packages": _STR, "subdirs": _STR,
            "models": {"type": "array", "items": _STR}}, ["yaml_path"])),

    "service_deploy": (service_deploy,
        "Déploie un service SSPCloud depuis un YAML — retourne l'URL publique HTTPS.",
        _s({"yaml_path": _STR}, ["yaml_path"])),

    "service_status": (service_status_tool,
        "État d'un service déployé (URL, stats, accès).",
        _s({"yaml_path": _STR}, ["yaml_path"])),

    "service_stop": (service_stop_tool,
        "Suspend le pod GPU d'un service (libère le quota).",
        _s({"yaml_path": _STR}, ["yaml_path"])),

    "service_warm": (service_warm,
        "Préchauffe le pod GPU avant la première inférence.",
        _s({"yaml_path": _STR}, ["yaml_path"])),

    "expose_public": (expose_public,
        "Expose un port du pod de la session à une URL HTTPS publique (Service + "
        "Ingress onyxia via le ServiceAccount du pod, comme les pods bridge). Sert "
        "à publier une app/PWA/démo lancée dans le pod — retourne l'URL. Défaut "
        "port=8000 ; name = sous-domaine (défaut dérivé du pod).",
        _s({"session_id": _STR, "pod": _STR, "namespace": _STR, "port": _INT,
            "name": _STR, "path": _STR}, [])),

    "unexpose_public": (unexpose_public,
        "Retire l'exposition publique créée par expose_public (supprime Service + "
        "Ingress). Passez le même name (ou session_id) qu'à l'exposition.",
        _s({"session_id": _STR, "name": _STR, "namespace": _STR}, [])),

    "volume_resize": (volume_resize,
        "Agrandit le volume persistant (PVC) du pod d'une session : kubectl patch pvc via "
        "le ServiceAccount du serveur (role edit). size = nouvelle taille (ex. '500Gi') ; "
        "jamais de reduction ; dry_run=true pour verifier sans modifier. Le systeme de "
        "fichiers peut demander un redemarrage du pod (FileSystemResizePending).",
        _s({"session_id": _STR, "pod": _STR, "pvc": _STR, "namespace": _STR, "size": _STR,
            "dry_run": _BOOL}, ["size"])),
}
