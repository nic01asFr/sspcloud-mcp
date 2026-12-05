"""
sspcloud_mcp.session — Sessions de développement distant sur SSPCloud.

Une DevSession = un pod (dev/GPU) + un transport résolu + un kernel Jupyter
stateful. Le SessionManager gère le cycle de vie et un registre persistant
(~/.passerelle/mcp_sessions.json) pour ré-attacher un pod encore vivant après
un redémarrage du serveur MCP.

Deux transports (résolus automatiquement) :
  admin (kubectl)  : port-forward localhost → kernel. VALIDÉ. Substrat du service.
  public (Onyxia)  : URL publique + token API Onyxia. Sans kubectl (users stsonly).
                     REST OK ; WS-via-ingress à valider par pod (limite connue).

L'exécution bash passe PAR le kernel (subprocess), donc aucun kubectl n'est
requis pour exec — seulement pour le cycle de vie (launch/scale) côté admin.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import onyxia_registry as O
from . import shell_policy
from . import transports as T
from .kernel_client import KernelClient, ExecResult
from .errors import (MCPToolError, no_session, pod_unreachable, exec_timeout, session_busy,
                     kernel_start_timeout, not_a_jupyter_pod,
                     no_kernel_in_shell_mode)

_REGISTRY = Path.home() / ".passerelle" / "mcp_sessions.json"
_REGISTRY_SECRET = "mcp-sessions"
_registry_lock = threading.Lock()


def _secret_registry_read() -> str:
    """Registre des sessions sauvegardé dans le Secret du namespace ('' si absent)."""
    ns = os.getenv("SSPCLOUD_NAMESPACE", "")
    try:
        rc, out, _ = T.kubectl("get", "secret", _REGISTRY_SECRET, "-o",
                               r"jsonpath={.data.sessions\.json}",
                               namespace=ns or None, timeout=15)
        return base64.b64decode(out.strip()).decode() if rc == 0 and out.strip() else ""
    except Exception:
        return ""


def _secret_registry_write(payload: str) -> None:
    """Sauvegarde le registre (contient les tokens Jupyter → Secret, pas ConfigMap)."""
    ns = os.getenv("SSPCLOUD_NAMESPACE", "")
    try:
        with _registry_lock:
            rc, yml, _ = T.kubectl(
                "create", "secret", "generic", _REGISTRY_SECRET,
                f"--from-literal=sessions.json={payload}",
                "--dry-run=client", "-o", "yaml", namespace=ns or None, timeout=20)
            if rc == 0 and yml.strip():
                T.kubectl("apply", "-f", "-", namespace=ns or None,
                          timeout=20, input_text=yml)
    except Exception:
        pass
_DEFAULT_WORKDIR = "/home/onyxia/work"

# Budget total d'un appel synchrone (verrou + kernel + exécution). Les clients
# MCP (claude.ai, Claude Code) abandonnent un tools/call vers 60 s : au-delà,
# l'agent ne reçoit rien alors que le serveur garde le verrou de session, et
# les appels suivants sur la même session s'empilent puis expirent à leur tour.
# Marge laissée sous ces 60 s : interruption du kernel + latence du proxy.
SYNC_BUDGET_S = float(os.environ.get("MCP_SYNC_BUDGET_S", "40"))
_INTERRUPT_BUDGET_S = 5
_FIRST_TRY_S = 8       # 1re tentative de connexion au kernel, avant de résoudre l'IP


# ── Modèle de session ─────────────────────────────────────────────────────────

@dataclass
class DevSession:
    id: str
    namespace: str = ""
    pod: str = ""                 # nom du pod (transport admin/kubectl)
    base_url: str = ""            # résolu : http://localhost:PORT ou URL publique
    token: str = ""               # token Jupyter
    gpu: bool = False
    workdir: str = _DEFAULT_WORKDIR
    repo_path: str = ""
    created_at: float = 0.0
    last_active: float = 0.0
    idle_minutes: int = 30
    mode: str = "jupyter"         # "jupyter" ou "shell" (kubectl exec, sans Jupyter)
    # transient (non sérialisé)
    _pf: object = field(default=None, repr=False, compare=False)
    _kernel: KernelClient | None = field(default=None, repr=False, compare=False)
    _lock: object = field(default=None, repr=False, compare=False)  # asyncio.Lock lazy

    def touch(self) -> None:
        self.last_active = time.time()

    def to_registry(self) -> dict:
        # Pas d'asdict() : il deepcopy les transients (_pf Popen, _kernel WS).
        return {"id": self.id, "namespace": self.namespace, "pod": self.pod,
                "base_url": self.base_url, "token": self.token, "gpu": self.gpu,
                "workdir": self.workdir, "repo_path": self.repo_path,
                "created_at": self.created_at, "last_active": self.last_active,
                "idle_minutes": self.idle_minutes, "mode": self.mode}


# ── Gestionnaire ──────────────────────────────────────────────────────────────

class SessionManager:
    def __init__(self):
        self._sessions: dict[str, DevSession] = {}
        self._load()

    # ── Persistance ───────────────────────────────────────────────────────────

    def _load(self) -> None:
        raw = ""
        try:
            if _REGISTRY.exists():
                raw = _REGISTRY.read_text()
        except Exception:
            raw = ""
        if not raw and T.in_cluster():
            # Déploiement : le système de fichiers du conteneur est perdu à chaque
            # redémarrage → relire le registre sauvegardé dans le Secret.
            raw = _secret_registry_read()
        if not raw:
            return
        try:
            for d in json.loads(raw).get("sessions", []):
                s = DevSession(**d)
                self._sessions[s.id] = s
        except Exception:
            pass

    def _save(self) -> None:
        payload = json.dumps(
            {"sessions": [s.to_registry() for s in self._sessions.values()]},
            indent=2)
        _REGISTRY.parent.mkdir(parents=True, exist_ok=True)
        _REGISTRY.write_text(payload)
        if T.in_cluster():
            # kubectl hors de la boucle d'événements : ne jamais bloquer un appel.
            threading.Thread(target=_secret_registry_write, args=(payload,),
                             daemon=True).start()

    def get(self, session_id: str) -> DevSession:
        s = self._sessions.get(session_id)
        if not s:
            raise no_session(session_id)
        return s

    def list(self) -> list[DevSession]:
        return list(self._sessions.values())

    # ── Cycle de vie ──────────────────────────────────────────────────────────

    async def start(self, *, namespace: str, session_id: str,
                    attach_pod: str = "", public_url: str = "", token: str = "",
                    launch_chart: str = "", gpu: bool = False,
                    idle_minutes: int = 30, jupyter_password: str = "",
                    mode: str = "jupyter") -> DevSession:
        """Crée une session en résolvant le transport le plus approprié.

        Priorité : public_url (users stsonly) > attach_pod (admin) > launch (admin).
        mode="shell" : kubectl exec direct, sans Jupyter (opt-in SHELL_MODE_ENABLED).
        """
        now = time.time()
        s = DevSession(id=session_id, namespace=namespace, gpu=gpu,
                       idle_minutes=idle_minutes, created_at=now, last_active=now,
                       mode=mode)

        if mode == "shell":
            # Mode shell : transport kubectl exec uniquement. Pas de Jupyter,
            # pas de port-forward, pas de vérification du kernel. attach_pod requis.
            pod = attach_pod
            if not pod:
                raise pod_unreachable("?", "attach_pod requis en mode shell.")
            if pod == os.getenv("HOSTNAME", ""):
                # Un shell dans le pod du service exposerait sa clé maître et son jeton SA.
                raise MCPToolError(
                    "SHELL_SELF_FORBIDDEN",
                    "Le mode shell est refusé sur le pod du service MCP lui-même.",
                    "Choisissez un autre pod du namespace (list_pods).")
            if not T.pod_running(pod, namespace):
                raise pod_unreachable(pod, "Pod non Running.")
            s.pod = pod
            s.base_url = ""
            self._sessions[session_id] = s
            self._save()
            return s
        elif public_url:
            # Transport public (Onyxia) — sans kubectl.
            s.base_url = public_url.rstrip("/")
            s.token = token
        elif (not launch_chart and T.in_cluster()
              and (not attach_pod or attach_pod == os.getenv("HOSTNAME", ""))):
            # Transport in-cluster : le serveur MCP est hébergé dans un pod et
            # pilote son PROPRE kernel via localhost. Aucun kubectl/port-forward.
            # Marche même en stsonly (le token est lu localement, pas via kubectl).
            s.base_url = os.getenv("PASSERELLE_LOCAL_JUPYTER", "http://localhost:8888")
            s.token = token or T.local_jupyter_token()
            s.pod = os.getenv("HOSTNAME", "")
        else:
            # Transport admin/worker (kubectl).
            pod = attach_pod
            launch_pwd = ""
            if not pod and launch_chart:
                pod, launch_pwd = await self._launch(
                    namespace, session_id, launch_chart, gpu, jupyter_password)
            if not pod:
                pod = T.find_jupyter_pod(namespace) or ""
            if not pod:
                raise pod_unreachable("?", "Aucun pod jupyter trouvé et aucun "
                                      "launch_chart fourni.")
            s.pod = pod
            if not T.pod_running(pod, namespace):
                raise pod_unreachable(pod, "Pod non Running.")
            loop = asyncio.get_running_loop()
            if T.in_cluster():
                # Accès pod-to-pod direct par IP — pas de port-forward
                # (le port-forward ne fait pas circuler les frames WS du kernel).
                ip = T.pod_ip(pod, namespace)
                if not ip:
                    raise pod_unreachable(pod, "IP du pod introuvable.")
                if launch_pwd:
                    # Pod qu'on vient de lancer : attendre JupyterLab (hors boucle),
                    # sous le plafond d'un appel client (~60 s). Au-delà, le kernel
                    # réessaie lui-même (KernelClient.start, warmup).
                    try:
                        port = await loop.run_in_executor(
                            None, lambda: T.wait_jupyter(pod, namespace, ip, 25))
                    except Exception:
                        port = 8888
                else:
                    port = await loop.run_in_executor(
                        None, lambda: T.jupyter_port(pod, namespace, ip))
                    # jupyter_port rend un port par defaut meme si rien ne repond.
                    # Un pod qui ne repond pas ET dont rien n'evoque Jupyter n'a pas
                    # de noyau : le dire tout de suite plutot qu'apres un delai.
                    if not await loop.run_in_executor(
                            None, lambda: T.jupyter_alive(ip, port)):
                        await self._refuser_si_pas_jupyter(pod, namespace)
                s.base_url = f"http://{ip}:{port}"
            else:
                await self._refuser_si_pas_jupyter(pod, namespace)
                port = T.jupyter_port(pod, namespace)
                s._pf = T.start_port_forward(pod, namespace, remote_port=port)
                s.base_url = s._pf.base_url()
            # Token = le vrai $PASSWORD du pod (get_jupyter_token le lit), fallback
            # sur le mot de passe qu'on vient de fixer au lancement.
            s.token = token or T.get_jupyter_token(pod, namespace) or launch_pwd

        self._sessions[session_id] = s
        self._save()
        return s

    async def _launch(self, namespace: str, name: str, chart: str,
                      gpu: bool, password: str) -> tuple[str, str]:
        """Lance un pod via helm. Retourne (nom du pod, mot de passe = token)."""
        import subprocess, secrets
        from ._helm import find_helm, ensure_helm_repo, helm_env
        helm = find_helm()
        ensure_helm_repo(
            helm, "https://inseefrlab.github.io/helm-charts-interactive-services")
        release = name
        pwd = password or secrets.token_hex(16)
        cmd = [helm, "upgrade", "--install", release, f"inseefrlab/{chart}",
               "-n", namespace, "--set", "global.suspend=false",
               "--set-string", f"security.password={pwd}",
               "--set", "persistence.enabled=true",
               "--set", "persistence.size=10Gi"]
        if gpu:
            cmd += ["--set-string", "resources.requests.nvidia\\.com/gpu=1",
                    "--set-string", "resources.limits.nvidia\\.com/gpu=1"]
        loop = asyncio.get_running_loop()
        r = await loop.run_in_executor(None, lambda: subprocess.run(
            cmd, capture_output=True, text=True, timeout=180, env=helm_env()))
        if r.returncode != 0:
            raise pod_unreachable(release, f"helm échoué : {r.stderr[-200:]}")
        # Visible dans Onyxia « Mes services » (sinon la release reste invisible).
        await loop.run_in_executor(
            None, lambda: O.register(release, namespace, f"{name} (MCP)"))
        pod = f"{release}-{chart}-0"
        # Attente readiness (cold start CPU ~1min, GPU ~5-8min).
        deadline = time.time() + (600 if gpu else 180)
        while time.time() < deadline:
            if T.pod_running(pod, namespace):
                return pod, pwd
            await asyncio.sleep(8)
        raise pod_unreachable(pod, "Pod pas Running dans le délai imparti.")

    async def _refuser_si_pas_jupyter(self, pod: str, namespace: str) -> None:
        """Leve NOT_A_JUPYTER_POD si le pod n'a, de facon certaine, pas de Jupyter.

        Sans reponse de kubectl (droits, reseau) on ne sait pas : on ne refuse pas.
        """
        loop = asyncio.get_running_loop()
        try:
            est = await loop.run_in_executor(
                None, lambda: T.pod_indices_jupyter(pod, namespace))
        except Exception:
            return
        if est is False:
            raise not_a_jupyter_pod(pod, namespace)

    async def _reresolve(self, s: DevSession) -> bool:
        """Recalcule base_url (IP/port) d'un pod in-cluster. True si elle a changé."""
        if not (s.pod and T.in_cluster() and not s.base_url.startswith("https")):
            return False
        loop = asyncio.get_running_loop()

        def _resolve() -> str:
            ip = T.pod_ip(s.pod, s.namespace)
            return f"http://{ip}:{T.jupyter_port(s.pod, s.namespace, ip)}" if ip else ""

        try:
            url = await loop.run_in_executor(None, _resolve)
        except Exception:
            return False
        if url and url != s.base_url:
            s.base_url = url
            self._save()
            return True
        return False

    async def ensure_kernel(self, s: DevSession) -> KernelClient:
        """Garantit un kernel vivant (lazy, recréé si mort)."""
        if s._kernel is not None and s._kernel.alive:
            return s._kernel
        kc = KernelClient(s.base_url, token=s.token)
        try:
            # Première tentative COURTE : start() réessaie 60 s quand la connexion
            # est refusée, bien au-delà du budget d'un appel (SYNC_BUDGET_S). Avec
            # une IP périmée (pod recréé, session relue du registre), le délai
            # tombait toujours avant la résolution ci-dessous : la session restait
            # bloquée en KERNEL_START_TIMEOUT.
            await kc.start(warmup=_FIRST_TRY_S)
        except Exception:
            await self._reresolve(s)       # recalcule IP/port si le pod a changé
            if s.pod:
                # Pas de seconde attente longue sur un pod qui n'a pas de Jupyter.
                await self._refuser_si_pas_jupyter(s.pod, s.namespace)
            kc = KernelClient(s.base_url, token=s.token)
            await kc.start()               # pod en démarrage : attente normale
        s._kernel = kc
        # Le kernel démarre dans la racine de Jupyter : l'aligner sur le workdir
        # de la session (comme exec bash et list_files), créé s'il manque.
        if s.workdir and s.workdir != _DEFAULT_WORKDIR:
            try:
                await kc.execute(
                    f"import os\n_d = {s.workdir!r}\n"
                    "os.makedirs(_d, exist_ok=True)\nos.chdir(_d)\ndel _d",
                    timeout=10)
            except Exception:
                pass
        return kc

    async def stop(self, session_id: str, *, uninstall: bool = False) -> dict:
        s = self.get(session_id)
        released = {"kernel": False, "port_forward": False, "helm": False}
        if s.mode != "shell":
            if s._kernel is not None:
                try:
                    await s._kernel.close()
                except Exception:
                    pass
                released["kernel"] = True
            if s._pf is not None:
                s._pf.stop()
                released["port_forward"] = True
        if uninstall and s.pod:
            import subprocess
            from ._helm import find_helm, helm_env
            # Release déduite du POD (pas du session_id : une session rattachée ou
            # GPU a un id sans rapport). Seules les releases lancées par le service
            # (marqueur Onyxia) sont désinstallables : jamais un pod de l'utilisateur.
            release = O.release_of_pod(s.pod)
            if not release or not O.is_managed(release, s.namespace):
                released["helm_refused"] = (
                    f"release de {s.pod} non lancée par le service : "
                    "désinstallation refusée (supprimez-la depuis Onyxia).")
            else:
                r = subprocess.run(
                    [find_helm(), "uninstall", release, "-n", s.namespace],
                    capture_output=True, text=True, timeout=60, env=helm_env())
                released["helm"] = r.returncode == 0
                if r.returncode == 0:
                    O.unregister(release, s.namespace)
                else:
                    released["helm_error"] = r.stderr.strip()[-200:]
        del self._sessions[session_id]
        self._save()
        return released

    # ── Exécution ─────────────────────────────────────────────────────────────

    def _lock_of(self, s: DevSession) -> asyncio.Lock:
        """Verrou par session : un seul exec à la fois sur le kernel (évite le
        recv concurrent sur le WebSocket → ConcurrencyError), et sérialise la
        création lazy du kernel."""
        if s._lock is None:
            s._lock = asyncio.Lock()
        return s._lock

    @contextlib.asynccontextmanager
    async def _kernel_slot(self, s: DevSession, budget: float):
        """Verrou de session + kernel prêt, dans le budget `budget` secondes.

        Produit (kernel, secondes restantes pour l'exécution). Lève
        SESSION_BUSY / KERNEL_START_TIMEOUT au lieu d'attendre indéfiniment.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget
        lock = self._lock_of(s)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=budget)
        except asyncio.TimeoutError:
            raise session_busy(s.id, budget) from None
        try:
            try:
                kc = await asyncio.wait_for(
                    self.ensure_kernel(s),
                    timeout=max(deadline - loop.time(), 0.1))
            except asyncio.TimeoutError:
                raise kernel_start_timeout(s.id, budget, s.pod) from None
            yield kc, max(deadline - loop.time(), 0.1)
        finally:
            lock.release()

    @staticmethod
    async def _interrupt(kc: KernelClient) -> None:
        """Interruption best-effort, bornée : l'erreur doit atteindre le client
        avant qu'il abandonne l'appel."""
        try:
            await asyncio.wait_for(kc.interrupt(), timeout=_INTERRUPT_BUDGET_S)
        except asyncio.TimeoutError:
            pass

    async def exec_python(self, session_id: str, code: str,
                          timeout: float = SYNC_BUDGET_S) -> ExecResult:
        s = self.get(session_id)
        if s.mode == "shell":
            raise no_kernel_in_shell_mode(session_id)
        s.touch()
        budget = min(timeout, SYNC_BUDGET_S)
        async with self._kernel_slot(s, budget) as (kc, remaining):
            try:
                return await kc.execute(code, timeout=remaining)
            except TimeoutError:
                await self._interrupt(kc)  # libère le kernel du code bloqué
                raise exec_timeout(budget)

    async def exec_bash(self, session_id: str, command: str,
                        timeout: float = SYNC_BUDGET_S) -> dict:
        """Exécute une commande shell.

        Mode jupyter : via le kernel Python (subprocess). Mode shell : kubectl exec.
        Retourne {rc, stdout, stderr}.
        """
        s = self.get(session_id)
        s.touch()
        if s.mode == "shell":
            return await self._exec_bash_shell(s, command, min(timeout, SYNC_BUDGET_S))
        # Le dossier projet n'existe pas sur un pod frais : le créer (sinon
        # subprocess échoue avant d'exécuter la commande), repli sur le cwd.
        wrap = (
            "import os, subprocess as _sp, json as _json\n"
            f"_wd = {s.workdir!r}\n"
            "try:\n    os.makedirs(_wd, exist_ok=True)\n"
            "except Exception:\n    _wd = os.getcwd()\n"
            f"_r = _sp.run({command!r}, shell=True, capture_output=True,"
            " text=True, cwd=_wd)\n"
            "print('__PMCP__' + _json.dumps("
            "{'rc': _r.returncode, 'stdout': _r.stdout, 'stderr': _r.stderr}))\n"
        )
        budget = min(timeout, SYNC_BUDGET_S)
        async with self._kernel_slot(s, budget) as (kc, remaining):
            try:
                res = await kc.execute(wrap, timeout=remaining)
            except TimeoutError:
                await self._interrupt(kc)
                raise exec_timeout(budget)
        marker = "__PMCP__"
        idx = res.stdout.rfind(marker)
        if idx >= 0:
            try:
                return json.loads(res.stdout[idx + len(marker):])
            except Exception:
                pass
        # Fallback : erreur kernel (syntaxe, etc.)
        return {"rc": -1, "stdout": res.stdout,
                "stderr": res.stderr or (res.error or {}).get("evalue", "")}

    async def _exec_bash_shell(self, s: DevSession, command: str,
                               budget: float) -> dict:
        """Exécute une commande via kubectl exec (mode shell).

        Point de passage unique vers le pod (commandes, fichiers, tâches de fond) :
        la politique y est revérifiée pour les sessions déjà ouvertes.
        """
        shell_policy.require_pod(s.pod)
        import logging
        _log = logging.getLogger(__name__)
        # Audit : premier mot + longueur seulement (jamais le contenu — secrets possibles).
        first_word = command.split()[0] if command.split() else ""
        _log.info("shell-exec pod=%s cmd=%s len=%d", s.pod, first_word, len(command))
        loop = asyncio.get_running_loop()
        limit = max(int(budget), 1)
        # Le délai est appliqué DANS le pod (timeout -k) : abandonner kubectl côté
        # client laisserait la commande tourner et empilerait des processus. Le
        # délai local, plus long, ne sert que de filet si kubectl lui-même se fige.
        # Sans `timeout` dans l'image, la commande est lancée sans garde distante.
        script = ('if command -v timeout >/dev/null 2>&1; then '
                  f'exec timeout -k 2 {limit} sh -c "$1"; '
                  'else exec sh -c "$1"; fi')

        def _run() -> tuple[dict, float]:
            t0 = time.monotonic()
            rc, stdout, stderr = T.kubectl(
                "exec", s.pod, "--", "sh", "-c", script, "sh", command,
                namespace=s.namespace, timeout=limit + 8)
            return {"rc": rc, "stdout": stdout, "stderr": stderr}, time.monotonic() - t0

        try:
            res, elapsed = await loop.run_in_executor(None, _run)
        except subprocess.TimeoutExpired:
            raise exec_timeout(budget) from None
        if res["rc"] in (124, 137) and elapsed >= limit - 1:
            raise exec_timeout(budget)
        return res

    # ── Traitements longs (tâche de fond) ──────────────────────────────────────

    async def exec_background(self, session_id: str, code: str,
                              lang: str = "python") -> dict:
        """Lance un traitement long détaché (nohup) dans le pod, sans bloquer.

        Le kernel reste libre ; suivre l'avancement avec poll_job(). Idéal pour
        un entraînement / traitement de plusieurs minutes (pensez à écrire les
        checkpoints sur volume persistant / S3, le pod pouvant être suspendu).
        Mode shell : python refusé (pas de kernel pour écrire le script).
        """
        import uuid as _uuid, base64, shlex
        s = self.get(session_id)
        job_id = _uuid.uuid4().hex[:12]
        d = "/tmp/mcp_jobs"
        if lang == "bash":
            target = code
        else:
            if s.mode == "shell":
                raise no_kernel_in_shell_mode(session_id)
            b64 = base64.b64encode(code.encode()).decode()
            await self.exec_python(
                session_id,
                f"import base64,os; os.makedirs({d!r},exist_ok=True); "
                f"open({d!r}+'/{job_id}.py','wb').write(base64.b64decode({b64!r}))",
                timeout=60)
            target = f"python {d}/{job_id}.py"
        inner = f"{target}; echo $? > {d}/{job_id}.rc"
        launch = (f"mkdir -p {d}; cd {shlex.quote(s.workdir)}; "
                  f"nohup sh -c {shlex.quote(inner)} "
                  f"> {d}/{job_id}.log 2>&1 < /dev/null & echo $!")
        r = await self.exec_bash(session_id, launch, timeout=60)
        pid = (r.get("stdout", "").strip().splitlines() or [""])[-1]
        return {"job_id": job_id, "pid": pid,
                "log": f"{d}/{job_id}.log", "background": True}

    async def poll_job(self, session_id: str, job_id: str) -> dict:
        """État d'un job background : running/terminé (+ code) + fin du log."""
        import re
        s = self.get(session_id)
        s.touch()
        d = "/tmp/mcp_jobs"
        check = (
            f"if [ -f {d}/{job_id}.rc ]; then echo \"__DONE__ $(cat {d}/{job_id}.rc)\"; "
            f"else echo __RUNNING__; fi; echo __LOG__; "
            f"tail -c 4000 {d}/{job_id}.log 2>/dev/null")
        r = await self.exec_bash(session_id, check, timeout=60)
        out = r.get("stdout", "")
        head = out.split("__LOG__", 1)[0]
        running = "__RUNNING__" in head
        rc = None
        m = re.search(r"__DONE__ (\S+)", head)
        if m:
            try:
                rc = int(m.group(1))
            except Exception:
                rc = m.group(1)
        log_tail = out.split("__LOG__\n", 1)[1] if "__LOG__\n" in out else ""
        return {"job_id": job_id, "running": running, "exit_code": rc,
                "log_tail": log_tail[-4000:]}
