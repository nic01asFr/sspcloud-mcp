# Changelog

## 0.6.0 (non publié)

- **Services GPU suspendables** : un StatefulSet hors `proj-*` qu'on veut pouvoir suspendre sans le confondre avec la production (un bureau Unreal interactif) se declare par le libelle `gpu-broker.sspcloud/service: <nom>`. Le courtier le voit (`gpu_status` : `service_holder`, `gpu_services`) au lieu de le ranger en detenteur externe ; `gpu_switch` d'un autre projet ne le preempte jamais et echoue en disant comment le suspendre (`GPU_SERVICE_ACTIF`) ; `gpu_release(project=<nom>)` montre l'effet et ne suspend qu'avec `confirm=true` (sans `project`, jamais un service) ; `gpu_switch(project=<nom>)` le reprend, sans session Jupyter. La surveillance d'inactivite ne le coupe pas. Un pod GPU sans le libelle reste externe et intouche.
- **Bascule GPU** : la premiere installation d'un projet (`gpu_switch`, `project_start(gpu=true)`)
  voit de nouveau le depot Helm qu'elle declare (`repo inseefrlab not found`). Un pod GPU
  **Pending** hors projets geres compte comme detenteur du slot (`external_holder`,
  `external_holder_phase`) et la bascule est refusee (`NO_GPU_QUOTA`) au lieu d'attendre.
  Un pod cible qu'aucun noeud ne peut accueillir pendant 60 s (`PASSERELLE_GPU_UNSCHEDULABLE_S`)
  donne `GPU_POD_UNSCHEDULABLE` avec le message du planificateur ; il reste en file.
- **Securite OAuth** (reprise de `179e230`) : `/authorize` valide `redirect_uri` contre celles
  declarees a l'enregistrement et exige un consentement explicite par couple (client,
  redirection) ; PKCE S256 obligatoire et lie au client ; le code ne porte plus la cle maitre.
  `/oauth/token` emet un jeton DERIVE (`pmcp_...`, stocke hache, 90 jours, revocable) ; la cle
  maitre reste acceptee pour l'acces a l'API, mais elle seule peut consentir. Le serveur
  refuse de demarrer ouvert sans `PASSERELLE_MCP_BEARER`. Les clients deja connectes avec
  la cle maitre continuent de fonctionner ; changer la cle les deconnecte.
- **Session de navigateur opaque** : le cookie `mcp_session` ne contient plus la cle maitre (l'ancien
  `mcp_api_key` est ignore et efface) ; 30 jours. `/oauth/token` exige `client_id` et `redirect_uri`.
  Revocation : `revoke_grant`, `revoke_client` et `POST /oauth/revoke` (RFC 7009) ; un consentement
  revoque redemande l'ecran. `/register` est plafonne (500 clients) et purge les clients sans
  consentement apres 24 h. Une ecriture d'etat OAuth impossible est journalisee.
- **Comparaisons** : plus de `TypeError` sur une cle, un cookie ou un champ non ASCII.
- **Arguments d'agent** : `dest`, `branch`, `source` (push_repo), `path`/`depth` (list_files),
  `project` (session_start, gpu_switch) et `workdir` sont valides (refus `INVALID_ARGUMENT`)
  puis cites avant d'atteindre un shell. `expose_public` construit son manifeste en objets
  (JSON) au lieu de YAML texte ; `pod`, `namespace`, `port` et `path` sont valides.
- **Pre-vol Jupyter** : `session_start(attach_pod=...)` et `ensure_kernel` refusent tout de suite un pod
  dont rien n'evoque Jupyter (`NOT_A_JUPYTER_POD`, avec `suggested_tools` = `workload_status`,
  `workload_logs`, `workload_events` et `target`), au lieu de laisser plusieurs minutes de
  `KERNEL_START_TIMEOUT`. Un pod Jupyter qui demarre garde l'attente ; sans reponse de kubectl on
  ne refuse pas. Le hint de `KERNEL_START_TIMEOUT` ne dit plus « Reessayez » sans fin : une fois, puis
  `workload_status`. `MCPToolError` accepte des champs machine (`extra`).
- **Protocole** : `initialize` negocie la version (2025-06-18, 2025-03-26, 2024-11-05) au lieu de
  renvoyer celle du client. Un argument facultatif mal orthographie (proche d'un argument connu) est
  refuse (`UNKNOWN_ARGUMENT`, avec suggestion) avant toute action ; un autre argument inconnu est
  ignore et liste dans `arguments_ignores`. Les arguments lus par `gpu_switch`, `project_bind` et
  `project_start` sans etre declares le sont maintenant.
- **Mode shell** : `session_start(attach_pod=X, mode="shell")` ouvre une session de transport
  `kubectl exec` sur n'importe quel pod, sans Jupyter ni port-forward (atelier, batch...).
  `exec(lang="bash")` transite par `kubectl exec` ; `exec_python` lève `NO_KERNEL_IN_SHELL_MODE`.
  Garde opt-in : `SHELL_MODE_ENABLED=true` requis côté serveur (désactivé par défaut).
  Audit-log : premier mot + longueur de la commande uniquement (pas le contenu).
  Liste blanche : `SHELL_MODE_PODS` (noms exacts) doit nommer le pod, sinon `SHELL_POD_NOT_ALLOWED` ;
  activé sans liste, rien n'est autorisé. Chart : `shellMode.enabled` et `shellMode.pods`
  (survivent à `helm upgrade`). La liste et le drapeau sont revérifiés à chaque commande, lecture
  et écriture d'une session déjà ouverte ; `read_file` en shell est plafonné à 1 000 000 octets.
  `NOT_A_JUPYTER_POD` hint enrichi pour suggérer `mode="shell"`. `mode` et `attach_pod` sont
  validés (`INVALID_ARGUMENT`), le pod du service lui-même est refusé (`SHELL_SELF_FORBIDDEN`),
  `read_file` / `write_file` fonctionnent en shell ; `pull_artifact` et `push_repo` (source
  locale) restent réservés au mode jupyter. `write_file` en shell est plafonné à 64 000 octets (`FILE_TOO_LARGE`). Délai d appliqué dans le pod (`timeout -k 2`, sinon la commande survit à `EXEC_TIMEOUT`) ; sans `timeout` dans l image, aucune garde distante.
- **Reste a faire** : CORS restreint aux origines attendues, plafond du flux SSE.

- **Exploitation** (31 outils) : `workload_status`, `workload_logs`, `workload_events` (lecture
  seule, secrets masqués) et `workload_restart` (aperçu puis `confirm=true`), bornés aux
  Deployment/StatefulSet/pod du namespace. Le service n'a plus besoin d'un pod annexe avec
  `kubectl` pour diagnostiquer, ni pour se redéployer (`workload_restart target='mcp'`).
- **Arguments obligatoires** : un champ manquant ou mal nommé (ex. `command` au lieu de
  `code`) renvoie `MISSING_ARGUMENT` (champs reçus et attendus) au lieu de `INTERNAL`
  « KeyError ».
- **Fix** : réponse sans corps (202 d'une notification) avec `Content-Length: 0` en
  HTTP/1.1 keep-alive (les clients MCP attendaient le délai).
- **Fix** : IP périmée d'une session restaurée résolue dans le budget d'un appel
  (première tentative courte de 8 s) ; avant, `KERNEL_START_TIMEOUT` permanent.

## 0.5.0

- **Fix pods neufs** : le WebSocket kernel négocie le sous-protocole
  `v1.kernel.websocket.jupyter.org` (jupyter_server >= 2.21 coupait la connexion).
- `jupyter_port` vérifie chaque port candidat ; un pod fraîchement lancé attend JupyterLab.
- **Visible dans Onyxia** : les pods lancés par le service (CPU et GPU) créent le Secret
  `sh.onyxia.release.v1.<release>` ; `session_stop(uninstall=true)` déduit la release du pod
  et ne désinstalle que celles lancées par le service.
- **`pod_info`** (26 outils) : NOTES.txt de la release (URL Ouvrir, mot de passe masqué) ;
  `project_start` et `gpu_switch` renvoient aussi `acces`.
- **GPU** : suspension/reprise par `helm upgrade --reuse-values --set global.suspend`
  (repli `kubectl scale`) ; `gpu_status(project=...)` contrôle la conformité au contrat.
- URLs par défaut `…-mcp` (start_mcp.py, mcp_watchdog.sh), comme mcp_deploy.sh.
- **`pod_register`** (27 outils) : rend visibles dans « Mes services » les pods Helm existants
  (catalogue `ide`, annotation `sspcloud-mcp/origin`) ; `sync_suspend=true` aligne
  `global.suspend` et `persistence.size` sur l'état réel. Les releases adoptées ne sont jamais
  désinstallables par le service.
- **Catalogue `ide`** : un catalogue inconnu dans le Secret Onyxia faisait échouer
  Suspendre/Reprendre (erreur 500 sur `/api/my-lab/app/resume`).
- **`volume_resize`** aligne `persistence.size` de la release Helm (sinon Helm refusait de
  « réduire » le volume et bloquait Suspendre/Reprendre). Un upgrade Helm ne change plus
  jamais l'état (suspendu/actif) d'un pod.
- **Sessions persistantes** : registre sauvegardé dans le Secret `mcp-sessions` ; IP du pod
  recalculée si elle a changé après un redéploiement.
- **GPU** : les releases historiques `proj-<nom>` (sans `-gpu`) tiennent le slot ;
  `gpu_projects` sans doublon.
- Le kernel Python et `exec bash` créent et rejoignent le dossier du projet.

## Chart 0.4.0

Installation alignée sur QGIS et Grist Coder : image **`ghcr.io/nic01asfr/sspcloud-mcp`**,
chart Helm publié sur GitHub, plus de `pip install` depuis GitLab au démarrage du pod.

- Commande : `curl -fsSL https://raw.githubusercontent.com/nic01asFr/sspcloud-mcp/main/install.sh | bash`
- `install.sh` enregistre le service dans **Mes services** (`sh.onyxia.release.v1.mcp`).
- `NOTES.txt` et `values.schema.json` : bouton Ouvrir, clé (`password:`), hostname Onyxia.

## 0.3.0

Service **durable** + **hébergement natif Onyxia** — 24 outils.

### Durabilité (fin des services qui tombent)
- **`scripts/mcp_deploy.sh`** : déploie le serveur comme **Deployment Kubernetes**
  (process principal du pod) au lieu d'un lancement dans un terminal Jupyter.
  Redémarrage automatique, **jamais auto-suspendu**, survit à la fermeture des pods.
  Remplace `mcp_expose.sh` (relégué au dépannage rapide, fragile : fauché au cull
  des terminaux / à l'auto-suspension).
- Mesuré : un pod utilisateur **ne peut pas** créer de RoleBinding (même vers
  `edit`) → le script réutilise le ServiceAccount `edit` du pod courant.

### Chart de catalogue Onyxia (`charts/sspcloud-mcp/`)
- Self-install **en un clic** depuis le catalogue : Onyxia crée SA dédié +
  RoleBinding `edit`, Deployment, Service, Ingress, et le service apparaît dans
  **« Mes services »**. Bearer auto-généré stable (`resource-policy: keep`),
  affiché dans `NOTES.txt`. Publié au registre Helm GitLab par la CI.
- Voie CLI (`charts/sspcloud-mcp/scripts/install.sh`) pour un pod `edit`.

### OAuth navigateur (claude.ai / mobile)
- **CORS** (en-têtes `Access-Control-Allow-Origin` + préflight `OPTIONS`) et
  **`WWW-Authenticate`** (RFC 9728) : le flux OAuth exécuté dans le navigateur de
  claude.ai fonctionne (avant : « impossible de s'inscrire »).

### Nouveaux outils
- **`expose_public` / `unexpose_public`** : publier un port d'un pod en URL HTTPS
  (Service + Ingress via le SA). 22 → 24 outils.
- Fix regex du jeton Jupyter (accepte tout jeton, pas seulement hexadécimal).

## 0.2.0

Serveur MCP « Agent Compute » pour SSPCloud / Onyxia — 22 outils.

### Cœur
- Sessions + kernel Jupyter **stateful** (`session_start/stop/status`, `exec`).
- Shell via le kernel, `push_repo` (git / local), fichiers, `pull_artifact`.
- Slot GPU arbitré (`gpu_switch/release/status`), projets, `list_pods`.
- Déploiement de services (`service_*`, extra `[service]`).
- **Mode background** : `exec background=true` + `job_poll` (traitements longs détachés).

### Fiabilité
- **Verrou d'exécution par session** — fin des `ConcurrencyError` (recv WS concurrent).
- **interrupt** du kernel sur timeout ; retry au démarrage (cold start).
- Correctifs in-cluster : token mode password (`$PASSWORD`), fast-path localhost,
  répertoires helm inscriptibles (`/tmp`), accès worker par IP pod, dérivation du
  username depuis le namespace (URL OAuth correcte).

### Hébergé / self-service (OAuth)
- Façade **Streamable HTTP + OAuth 2.1 + DCR (RFC 7591) + PKCE** (`server_http`, `oauth`).
- **`mcp_expose.sh`** : self-service en une commande — Service + Ingress via le
  ServiceAccount du pod, clé API (Secret K8s), watchdog de survie au reboot,
  `MCP_CONNEXION.txt`. Validé sur compte `stsonly`.
- **Permanence** via `init.personalInit` (Onyxia) + `mcp_watchdog.sh`.

### Qualité
- Tests unitaires (core + OAuth PKCE/DCR) + CI GitLab.
- Documentation : README (modes d'utilisation), GUIDE, ONBOARDING, INSTALL-IN-CLUSTER (illustré).
