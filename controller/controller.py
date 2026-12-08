"""Controller do jogo da velha: transforma cada Match numa partida rodando.

Só Python puro + HTTP, sem kopf e sem cliente do Kubernetes (mesma ideia do colorpage-controller-py-raw).
Cada chamada à API é impressa no log: dá para repetir qualquer uma com curl.

Para cada Match (crd/match.yaml) ele cria, todos com o Match como dono (o garbage collector apaga
tudo junto com ele):
    Job match-<uuid>             o pod do jogo (game/), com os dois jogadores nas variáveis de ambiente
    Service match-<uuid>         na frente do pod
    HTTPRoute match-<uuid>       /match/<uuid>/ no host do jogo, com o prefixo cortado
    SecurityPolicy match-<uuid>  o token do lobby (cookie) + só os dois `sub` da partida passam

e acompanha a partida no status: Pending -> Ready (pod pronto, rota e política aceitas pelo Envoy
Gateway) -> Finished (o resultado vem da termination message do pod) ou Failed. 30 s depois do fim
ele apaga o Match.

Peças (as mesmas de qualquer controller):

    ┌────────────┐  eventos   ┌──────────────┐  chave "<uuid>"   ┌───────────┐
    │  watchers  │ ─────────► │ fila de      │ ────────────────► │ reconcile │
    │ (2 threads)│            │ trabalho     │ ◄── "de novo em   │ (1 worker)│
    └────────────┘            └──────────────┘      N segundos"  └───────────┘

Como rodar fora do cluster:
    kubectl proxy --port=8001
    GAME_TAG=0.1.4 python controller.py
"""

import json
import os
import signal
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ===========================================================================
# Configuração
# ===========================================================================
# A imagem do jogo vem do Deployment (o Renovate atualiza a tag lá). O resto é o endereço do jogo e do
# Authentik, os mesmos do lobby: só mudam para testar em outro lugar.

GAME_IMAGE = os.environ.get("GAME_IMAGE", "ghcr.io/emersonhzulian/tictactoe/game")
GAME_TAG = os.environ.get("GAME_TAG", "")
PUBLIC_HOST = os.environ.get("PUBLIC_HOST", "tictactoe.emersonzulian.dev")
GATEWAY_NAMESPACE = os.environ.get("GATEWAY_NAMESPACE", "network")
GATEWAY_NAME = os.environ.get("GATEWAY_NAME", "portfolio")
GATEWAY_SECTION = os.environ.get("GATEWAY_SECTION", "https")
ISSUER = os.environ.get("ISSUER", "https://auth.emersonzulian.dev/application/o/tictactoe/")
AUDIENCE = os.environ.get("AUDIENCE", "tictactoe")
ACCESS_COOKIE = os.environ.get("ACCESS_COOKIE", "tictactoe-access")  # o do oidc do lobby

PENDING_POLL = 2      # enquanto Pending: rota e política viram Accepted sem evento que a gente assista
START_TIMEOUT = 60    # Pending por mais que isso: Failed
READY_RESYNC = 30     # enquanto Ready os eventos do pod bastam; isto é só uma rede de segurança
FINISHED_KEEP = 30    # Finished/Failed: o lobby ainda lê o resultado; depois o Match é apagado
GRACE = 60            # além de maxDurationSeconds: o Match é apagado de qualquer jeito

LABEL = "tictactoe.emersonzulian.dev/match"  # nos filhos e no pod do jogo, com o uuid
RESULTS = ("X", "O", "draw", "timeout")      # o que o jogo escreve na termination message

# ===========================================================================
# 1. Conexão com a API
# ===========================================================================
# No cluster: todo pod recebe o token da sua ServiceAccount e o certificado da CA nesta pasta, e o
# endereço da API em variáveis de ambiente. Fora: o `kubectl proxy`, que já faz a autenticação.

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"

if os.environ.get("KUBERNETES_SERVICE_HOST"):
    API = "https://{}:{}".format(os.environ["KUBERNETES_SERVICE_HOST"],
                                 os.environ["KUBERNETES_SERVICE_PORT"])
    SSL = ssl.create_default_context(cafile=f"{SA_DIR}/ca.crt")
    with open(f"{SA_DIR}/namespace") as f:
        NAMESPACE = os.environ.get("NAMESPACE", f.read().strip())

    def token():
        # Relido a cada chamada: o Kubernetes troca esse token de tempos em tempos.
        with open(f"{SA_DIR}/token") as f:
            return f.read().strip()
else:
    API = os.environ.get("KUBE_API", "http://127.0.0.1:8001")
    SSL = None
    NAMESPACE = os.environ.get("NAMESPACE", "tictactoe")

    def token():
        return None

# Tudo acontece num namespace só: uma Role basta.
MATCHES = f"/apis/tictactoe.emersonzulian.dev/v1alpha1/namespaces/{NAMESPACE}/matches"
JOBS = f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs"
PODS = f"/api/v1/namespaces/{NAMESPACE}/pods"
SERVICES = f"/api/v1/namespaces/{NAMESPACE}/services"
ROUTES = f"/apis/gateway.networking.k8s.io/v1/namespaces/{NAMESPACE}/httproutes"
POLICIES = f"/apis/gateway.envoyproxy.io/v1alpha1/namespaces/{NAMESPACE}/securitypolicies"


# Três threads escrevem no log: sem a trava, duas linhas podem sair grudadas (o print escreve o texto e o
# "\n" separados). RLock porque o SIGTERM (stop, lá embaixo) também escreve, e pode chegar com a mesma
# thread no meio de um log.
log_lock = threading.RLock()


def log(msg):
    with log_lock:
        print(f"{time.strftime('%H:%M:%S')} [{threading.current_thread().name}] {msg}", flush=True)


def request(method, path, body=None, content_type="application/json"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", content_type)
    tok = token()
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    return req


def api(method, path, body=None, content_type="application/json"):
    """UMA chamada HTTP; devolve (código, json). Como o curl: 404, 409... não viram exceção."""
    req = request(method, path, body, content_type)
    try:
        with urllib.request.urlopen(req, context=SSL, timeout=30) as resp:
            code, text = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        code, text = e.code, e.read()
    log(f"{method} {path} -> {code}")
    try:
        return code, json.loads(text)
    except ValueError:
        return code, {}


class ApiError(Exception):
    pass


def require(code, body, *accepted):
    if code not in accepted:
        raise ApiError(f"esperava HTTP {accepted}, veio {code}: {body.get('message', '')}")


# ===========================================================================
# 2. Watch: "me avise de toda mudança"
# ===========================================================================
# LIST (o estado de agora e o seu resourceVersion), depois WATCH a partir dele: uma linha de JSON por
# mudança, numa conexão que fica aberta. A API fecha a conexão a cada timeoutSeconds: assiste de novo de
# onde parou. Qualquer erro (a API diz que esse ponto é velho demais, 410 Gone; a conexão caiu): LIST de
# novo.

def watch(path, params, on_event):
    while True:
        try:
            query = urllib.parse.urlencode(params)
            code, items = api("GET", f"{path}?{query}" if query else path)
            require(code, items, 200)
            for obj in items["items"]:
                on_event("ADDED", obj)  # o que já existe conta como novo
            rv = items["metadata"]["resourceVersion"]

            while True:
                query = urllib.parse.urlencode(dict(params, watch="true", resourceVersion=rv,
                                                    allowWatchBookmarks="true", timeoutSeconds="300"))
                log(f"WATCH {path}?{query}")
                with urllib.request.urlopen(request("GET", f"{path}?{query}"), context=SSL,
                                            timeout=330) as resp:
                    for line in resp:  # uma linha, um evento
                        event = json.loads(line)
                        kind, obj = event["type"], event["object"]
                        if kind == "ERROR":
                            raise ApiError(obj.get("message", "erro no watch"))
                        rv = obj["metadata"]["resourceVersion"]
                        if kind == "BOOKMARK":  # só avança o ponto
                            continue
                        log(f"evento {kind} {obj.get('kind')} {obj['metadata']['name']}")
                        on_event(kind, obj)
                # timeoutSeconds: a API fechou a conexão; assiste de novo de onde parou
        except Exception as e:  # a API não respondeu, a conexão caiu, 410 Gone...
            log(f"watch: {e}; LIST de novo em 2 s")
            time.sleep(2)


# ===========================================================================
# 3. Fila de trabalho
# ===========================================================================
# Os watchers só dizem "olhe o Match <uuid>"; quem trabalha é o reconcile. Cada chave aparece na fila
# uma vez só, com a hora em que fica pronta: cinco eventos do mesmo Match antes do worker chegar nele
# viram UM reconcile (ele olha o estado atual, tanto faz quantos eventos houve). Pedir de novo uma chave
# que já está na fila só pode antecipar a hora dela; o reconcile sempre diz quando quer voltar.

class WorkQueue:
    def __init__(self):
        self._cond = threading.Condition()
        self._due = {}  # chave -> quando (time.monotonic())

    def add(self, key, after=0):
        when = time.monotonic() + after
        with self._cond:
            if key not in self._due or when < self._due[key]:
                self._due[key] = when
                self._cond.notify()

    def get(self):
        with self._cond:
            while True:
                wait = None
                if self._due:
                    key = min(self._due, key=self._due.get)
                    wait = self._due[key] - time.monotonic()
                    if wait <= 0:
                        del self._due[key]
                        return key
                self._cond.wait(wait)


queue = WorkQueue()


def match_key(kind, obj):
    queue.add(obj["metadata"]["name"])


def pod_key(kind, obj):
    # O dono de um pod é o Job, não o Match: o uuid vem do label.
    uuid = obj["metadata"].get("labels", {}).get(LABEL)
    if uuid:
        queue.add(uuid)


# ===========================================================================
# 4. Reconcile: compara o desejado com o que existe e corrige
# ===========================================================================

def reconcile(uuid, now=None):
    """Põe o Match <uuid> em dia. Devolve em quantos segundos quer olhar de novo (None: não precisa)."""
    now = time.time() if now is None else now
    log(f"--- reconcile {uuid} ---")

    code, match = api("GET", f"{MATCHES}/{uuid}")
    if code == 404:
        log("o Match não existe mais: o garbage collector apaga os filhos")
        return None
    require(code, match, 200)
    status = match.get("status") or {}

    # 1) Acabou: fica FINISHED_KEEP segundos (o lobby lê o resultado) e é apagado.
    if status.get("phase") in ("Finished", "Failed"):
        left = parse_time(status.get("finishedAt") or match["metadata"]["creationTimestamp"]) + \
            FINISHED_KEEP - now
        if left > 0:
            return left
        delete_match(uuid, "acabou")
        return None

    # 2) Rede de segurança: nada passa muito de maxDurationSeconds, aconteça o que acontecer.
    deadline = parse_time(match["metadata"]["creationTimestamp"]) + \
        match["spec"]["maxDurationSeconds"] + GRACE
    if now >= deadline:
        delete_match(uuid, "passou de maxDurationSeconds")
        return None

    # 3) Os filhos existem? Os que faltam são criados (nunca alterados: o spec de um Match não muda).
    job = ensure(JOBS, build_job(match))
    ensure(SERVICES, build_service(match))
    route = ensure(ROUTES, build_route(match))
    policy = ensure(POLICIES, build_policy(match))
    code, pods = api("GET", f"{PODS}?" + urllib.parse.urlencode({"labelSelector": f"{LABEL}={uuid}"}))
    require(code, pods, 200)

    # 4) O status, a partir do que os filhos dizem.
    new = next_status(match, job, pods["items"], route, policy, now)
    write_status(match, new)
    if new["phase"] in ("Finished", "Failed"):
        return FINISHED_KEEP
    if new["phase"] == "Pending":
        return PENDING_POLL
    return min(READY_RESYNC, deadline - now)


def ensure(path, obj):
    """GET; se não existe, POST. Devolve o objeto como a API o vê ({} se outro criou no meio)."""
    code, current = api("GET", f"{path}/{obj['metadata']['name']}")
    if code == 200:
        return current
    require(code, current, 404)
    code, created = api("POST", path, obj)
    require(code, created, 201, 409)  # 409: já existe (outro reconcile chegou antes)
    return created if code == 201 else {}


def delete_match(uuid, why):
    log(f"apagando o Match {uuid}: {why}")
    code, body = api("DELETE", f"{MATCHES}/{uuid}")
    require(code, body, 200, 202, 404)


def write_status(match, new):
    # Escrever o status gera um MODIFIED do Match, que chama o reconcile de novo: só escrevemos quando
    # muda, senão seria um loop sem fim.
    if (match.get("status") or {}) == new:
        return
    code, body = api("PATCH", f"{MATCHES}/{match['metadata']['name']}/status", {"status": new},
                     content_type="application/merge-patch+json")
    require(code, body, 200)


def next_status(match, job, pods, route, policy, now):
    """O status que o Match deve ter. Só lê: quem escreve é o reconcile."""
    status = match.get("status") or {}
    uuid = match["metadata"]["name"]
    pod = pods[0] if pods else {}  # backoffLimit 0: um pod só
    pod_status = pod.get("status", {})
    terminated = next(iter(pod_status.get("containerStatuses") or []), {}).get("state", {}).get("terminated")

    failed = condition(job, "Failed") or condition(job, "FailureTarget")
    if failed:  # inclui o activeDeadlineSeconds (DeadlineExceeded)
        return finished(status, "Failed", now, message=f"Job: {failed.get('reason')}: {failed.get('message', '')}")
    if pod_status.get("phase") == "Succeeded":
        result = (terminated or {}).get("message", "").strip()
        if result in RESULTS:
            return finished(status, "Finished", now, result=result)
        return finished(status, "Failed", now, message=f"o jogo terminou sem resultado ({result!r})")
    if pod_status.get("phase") == "Failed":
        return finished(status, "Failed", now,
                        message=f"o jogo saiu com código {(terminated or {}).get('exitCode')}")

    if status.get("phase") == "Ready":
        return status  # já abriu: segue Ready até o pod terminar
    if condition(pod, "Ready") and route_accepted(route) and policy_accepted(policy):
        return {"phase": "Ready", "url": f"/match/{uuid}/"}
    if now - parse_time(match["metadata"]["creationTimestamp"]) > START_TIMEOUT:
        return finished(status, "Failed", now, message=f"não ficou pronto em {START_TIMEOUT} s")
    return {"phase": "Pending"}


def finished(status, phase, now, **fields):
    new = {k: v for k, v in status.items() if k == "url"}  # a URL fica (o lobby mostra onde foi)
    new.update(phase=phase, finishedAt=format_time(now), **fields)
    return new


def condition(obj, kind):
    """A condição <kind> do objeto, se está True; senão None."""
    return true_condition(obj.get("status", {}).get("conditions"), kind)


def true_condition(conditions, kind):
    for c in conditions or []:
        if c.get("type") == kind and c.get("status") == "True":
            return c
    return None


def route_accepted(route):
    # Uma entrada por Gateway: a nossa diz Accepted (a rota entrou) e ResolvedRefs (achou o Service).
    for parent in route.get("status", {}).get("parents") or []:
        if parent.get("parentRef", {}).get("name") == GATEWAY_NAME:
            conditions = parent.get("conditions")
            return bool(true_condition(conditions, "Accepted") and true_condition(conditions, "ResolvedRefs"))
    return False


def policy_accepted(policy):
    # Uma entrada por "ancestral" (o Gateway da rota que a política mira), todas Accepted.
    ancestors = policy.get("status", {}).get("ancestors") or []
    return bool(ancestors) and all(true_condition(a.get("conditions"), "Accepted") for a in ancestors)


def parse_time(text):
    return datetime.fromisoformat(text).timestamp()


def format_time(seconds):
    return datetime.fromtimestamp(int(seconds), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ===========================================================================
# 5. Os filhos
# ===========================================================================

def child_meta(match):
    uuid = match["metadata"]["name"]
    return {
        "name": f"match-{uuid}",
        "labels": {LABEL: uuid, "app.kubernetes.io/part-of": "tictactoe",
                   "app.kubernetes.io/managed-by": "tictactoe-controller"},
        # O dono: o Match (o uid garante que é ESTE, e não outro criado depois com o mesmo nome).
        # Quando ele some, o garbage collector apaga o filho.
        "ownerReferences": [{
            "apiVersion": match["apiVersion"],
            "kind": "Match",
            "name": uuid,
            "uid": match["metadata"]["uid"],
            "controller": True,
        }],
    }


def build_job(match):
    uuid, spec = match["metadata"]["name"], match["spec"]
    env = {
        "MATCH_ID": uuid,
        "PLAYER_X": spec["playerX"]["id"],
        "PLAYER_O": spec["playerO"]["id"],
        "PLAYER_X_NAME": spec["playerX"]["name"],
        "PLAYER_O_NAME": spec["playerO"]["name"],
        "MOVE_TIMEOUT": str(spec["moveTimeoutSeconds"]),
    }
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": child_meta(match),
        "spec": {
            "backoffLimit": 0,  # uma partida, uma tentativa: se o jogo cai, a partida falha
            "activeDeadlineSeconds": spec["maxDurationSeconds"],
            "template": {
                "metadata": {"labels": {LABEL: uuid, "app.kubernetes.io/name": "tictactoe-game",
                                        "app.kubernetes.io/part-of": "tictactoe"}},
                "spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,  # o jogo não fala com a API
                    "enableServiceLinks": False,
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 1000,
                        "runAsGroup": 1000,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [{
                        "name": "game",
                        "image": f"{GAME_IMAGE}:{GAME_TAG}",
                        "env": [{"name": k, "value": v} for k, v in env.items()],
                        "ports": [{"name": "http", "containerPort": 8080}],
                        # Pronto quando o servidor escuta (~0,5 s). Uma sonda de início, não de
                        # prontidão: cada sonda que falha vira um evento Warning no pod, e uma de
                        # prontidão falhava até três vezes por partida, sem significar nada: no
                        # instante zero, antes do servidor escutar, e no fim, quando o processo
                        # sai e o kubelet ainda não viu. A de início espera 1 s para a primeira e
                        # para de sondar quando dá certo. Sem sonda de prontidão, o pod fica pronto
                        # assim que ela passa. Um jogo que nunca escuta morre em 60 s, o mesmo
                        # prazo do Pending.
                        "startupProbe": {"httpGet": {"path": "/healthz", "port": "http"},
                                         "initialDelaySeconds": 1, "periodSeconds": 1,
                                         "failureThreshold": 60},
                        "resources": {"requests": {"cpu": "10m", "memory": "48Mi"},
                                      "limits": {"memory": "96Mi"}},
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]},
                        },
                    }],
                },
            },
        },
    }


def build_service(match):
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": child_meta(match),
        "spec": {
            "selector": {LABEL: match["metadata"]["name"]},
            "ports": [{"name": "http", "port": 8080, "targetPort": "http"}],
        },
    }


def build_route(match):
    # /match/<uuid>/state chega no jogo como /state: a página usa caminhos relativos.
    name = f"match-{match['metadata']['name']}"
    return {
        "apiVersion": "gateway.networking.k8s.io/v1",
        "kind": "HTTPRoute",
        "metadata": child_meta(match),
        "spec": {
            "parentRefs": [{"name": GATEWAY_NAME, "namespace": GATEWAY_NAMESPACE,
                            "sectionName": GATEWAY_SECTION}],
            "hostnames": [PUBLIC_HOST],
            "rules": [{
                "matches": [{"path": {"type": "PathPrefix",
                                      "value": f"/match/{match['metadata']['name']}"}}],
                "filters": [{"type": "URLRewrite",
                             "urlRewrite": {"path": {"type": "ReplacePrefixMatch",
                                                     "replacePrefixMatch": "/"}}}],
                "backendRefs": [{"name": name, "port": 8080}],
            }],
        },
    }


def build_policy(match):
    # Sem login próprio: o jwt lê o access token do cookie que o login do lobby deixou e põe o `sub` de
    # quem chama em x-player-id (por cima do que o browser mandou). Só os dois jogadores passam.
    spec = match["spec"]
    return {
        "apiVersion": "gateway.envoyproxy.io/v1alpha1",
        "kind": "SecurityPolicy",
        "metadata": child_meta(match),
        "spec": {
            "targetRefs": [{"group": "gateway.networking.k8s.io", "kind": "HTTPRoute",
                            "name": f"match-{match['metadata']['name']}"}],
            "jwt": {"providers": [{
                "name": "authentik",
                "issuer": ISSUER,
                "audiences": [AUDIENCE],
                "remoteJWKS": {"uri": f"{ISSUER}jwks/"},
                "extractFrom": {"cookies": [ACCESS_COOKIE]},
                "claimToHeaders": [{"claim": "sub", "header": "x-player-id"},
                                   {"claim": "preferred_username", "header": "x-player-name"}],
            }]},
            "authorization": {
                "defaultAction": "Deny",
                "rules": [{
                    "name": "players",
                    "action": "Allow",
                    "principal": {"jwt": {"provider": "authentik", "claims": [{
                        "name": "sub",
                        "values": [spec["playerX"]["id"], spec["playerO"]["id"]],
                    }]}},
                }],
            },
        },
    }


# ===========================================================================
# 6. Juntando tudo
# ===========================================================================

def stop(signum, frame):
    log("SIGTERM: saindo")
    sys.exit(0)


def main():
    if not GAME_TAG:
        raise SystemExit("falta GAME_TAG (a versão da imagem do jogo)")
    # No container o Python é o PID 1, e o kernel não aplica a ação padrão de um sinal ao PID 1: sem
    # isto o SIGTERM do Kubernetes é ignorado e o pod só morre no SIGKILL, 30 s depois. Sair no meio de
    # um reconcile não estraga nada: o próximo controller faz tudo de novo a partir do que está na API.
    signal.signal(signal.SIGTERM, stop)
    log(f"API {API}, namespace {NAMESPACE}, jogo {GAME_IMAGE}:{GAME_TAG}")

    threading.Thread(name="watch-matches", daemon=True, target=watch,
                     args=(MATCHES, {}, match_key)).start()
    threading.Thread(name="watch-pods", daemon=True, target=watch,
                     args=(PODS, {"labelSelector": LABEL}, pod_key)).start()

    # Um worker: pega uma chave pronta e reconcilia. Erro: de novo mais tarde, esperando cada vez mais
    # (2, 4, 8... até 60 s).
    threading.current_thread().name = "worker"
    attempts = {}
    while True:
        uuid = queue.get()
        try:
            after = reconcile(uuid)
            attempts.pop(uuid, None)
        except Exception as e:
            n = attempts[uuid] = attempts.get(uuid, 0) + 1
            after = min(2 ** n, 60)
            log(f"erro em {uuid}: {e}; de novo em {after} s")
        if after is not None:
            queue.add(uuid, after)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
