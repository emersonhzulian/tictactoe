"""Matchmaker: o lobby do jogo da velha. Junta dois jogadores e cria um Match para eles.

Quem chega aqui já passou pelo login do lobby (o oidc do Envoy): o Envoy põe no header x-player-id o
`sub` de quem chama e em x-player-name o nome de usuário, sobrescrevendo o que o browser mandou. Sem
eles: 401.

A fila fica no Redis; as partidas, na API do Kubernetes (o Match, crd/match.yaml). O controller
(controller/) transforma cada Match numa partida e escreve no status quando dá para jogar:

    Jogar ──► fila (Redis) ──► dois jogadores ──► POST Match ──► controller ──► status Ready + url
                                                                                       │
    browser ◄── "ready" + url ◄── GET status (a cada 1 s) ◄── GET Match ◄──────────────┘

Chaves no Redis:
    tictactoe:queue          sorted set de `sub`, pela hora em que entraram na fila
    tictactoe:player:<sub>   o estado do jogador: "waiting" (TTL 15 s, renovado a cada consulta de
                             status: quem fecha a aba sai da fila sozinho), "match:<uuid>" (TTL 15 min)
                             ou "full" / "failed" (10 s: o aviso de que a partida não foi criada)
    tictactoe:name:<sub>     o nome, para o Match (TTL 1 h)

Variáveis de ambiente:
    REDIS_URL     o Redis (padrão redis://redis:6379/0)
    GAME_URL      o jogo de uma partida, por dentro do namespace ({uuid} vira o da partida; padrão
                  http://match-{uuid}:8080, o Service que o controller cria)
    DEPLOYMENT    o Deployment deste matchmaker, dono dos Matches (padrão matchmaker)
    NAMESPACE     onde ficam os Matches (no cluster, o da ServiceAccount; fora, tictactoe)
    KUBE_API      a API, fora do cluster (padrão http://127.0.0.1:8001, o `kubectl proxy`)
    PORT          porta HTTP (padrão 8080)
"""

import json
import os
import re
import signal
import ssl
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid

import redis
from flask import Flask, jsonify, render_template, request

REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
GAME_URL = os.environ.get("GAME_URL", "http://match-{uuid}:8080")
DEPLOYMENT = os.environ.get("DEPLOYMENT", "matchmaker")
PORT = int(os.environ.get("PORT", "8080"))

WAITING_TTL = 15     # sem consultar o status por 15 s (fechou a aba): sai da fila
MATCH_TTL = 15 * 60  # mais que maxDurationSeconds (600 s) + o tempo até o controller apagar o Match
NOTICE_TTL = 10      # o aviso "full" / "failed"
NAME_TTL = 60 * 60
CREATING = 15        # um Match que não existe nos primeiros 15 s depois do par ainda está sendo criado

QUEUE = "tictactoe:queue"
PLAYER = "tictactoe:player:"
NAME = "tictactoe:name:"

ID = re.compile(r"^[A-Za-z0-9_.@+-]{1,128}$")  # o mesmo pattern do CRD para playerX.id / playerO.id

NOTICES = {
    "full": "Todas as mesas estão ocupadas: tente de novo daqui a pouco.",
    "failed": "Não deu para criar a partida: tente de novo.",
}

# ===========================================================================
# 1. Conexão com a API do Kubernetes (a mesma do controller: um request HTTP, nada de cliente)
# ===========================================================================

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

MATCHES = f"/apis/tictactoe.emersonzulian.dev/v1alpha1/namespaces/{NAMESPACE}/matches"
DEPLOYMENTS = f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments"

# Várias threads (o waitress atende com 8) escrevem no log: a trava não deixa duas linhas grudarem.
log_lock = threading.Lock()


def log(msg):
    with log_lock:
        print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def api(method, path, body=None):
    """UMA chamada HTTP; devolve (código, json). Como o curl: 404, 409... não viram exceção."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    tok = token()
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    try:
        with urllib.request.urlopen(req, context=SSL, timeout=10) as resp:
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


# O dono dos Matches é o Deployment deste matchmaker: o Argo CD mostra cada partida debaixo dele. O uid
# é lido uma vez, na primeira partida (o Deployment não muda de uid sem levar este pod junto).
owner = {}


def owner_reference():
    if not owner:
        code, dep = api("GET", f"{DEPLOYMENTS}/{DEPLOYMENT}")
        if code != 200:
            raise ApiError(f"não li o Deployment {DEPLOYMENT}: HTTP {code}")
        owner.update(apiVersion="apps/v1", kind="Deployment", name=DEPLOYMENT,
                     uid=dep["metadata"]["uid"])
    return owner


def create_match(match_id, x, o):
    """POST de um Match: x e o são (sub, nome). Devolve (código, corpo)."""
    return api("POST", MATCHES, {
        "apiVersion": "tictactoe.emersonzulian.dev/v1alpha1",
        "kind": "Match",
        "metadata": {
            "name": match_id,
            "labels": {
                "app.kubernetes.io/part-of": "tictactoe",
                "app.kubernetes.io/managed-by": "tictactoe-matchmaker",
            },
            "ownerReferences": [owner_reference()],
        },
        # Os tempos ficam nos padrões do CRD (30 s por jogada, 600 s no máximo)
        "spec": {
            "playerX": {"id": x[0], "name": x[1]},
            "playerO": {"id": o[0], "name": o[1]},
        },
    })


# ===========================================================================
# 2. A fila (Redis)
# ===========================================================================
# Tudo que muda o estado de um jogador é um script Lua: o Redis roda cada script inteiro, sem nada no
# meio. Assim ninguém fica ao mesmo tempo na fila e numa partida, nem com duas réplicas do matchmaker.
# (Os scripts montam as chaves dos jogadores com o prefixo: vale num Redis só, não num Redis Cluster.)

db = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=5)

# Entra na fila, a não ser que já esteja numa partida (aí devolve "match:<uuid>").
# KEYS: o jogador, a fila. ARGV: sub, agora, TTL.
JOIN = """
local state = redis.call('GET', KEYS[1])
if state and string.sub(state, 1, 6) == 'match:' then return state end
redis.call('SET', KEYS[1], 'waiting', 'EX', ARGV[3])
redis.call('ZADD', KEYS[2], 'NX', ARGV[2], ARGV[1])
return 'waiting'
"""

# Ainda esperando: mais 15 s. Devolve o estado de agora.
# KEYS: o jogador. ARGV: TTL.
RENEW = """
local state = redis.call('GET', KEYS[1])
if state == 'waiting' then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return state
"""

# Sai da fila, se ainda estiver só esperando (uma partida já criada não se cancela).
# KEYS: o jogador, a fila. ARGV: sub.
LEAVE = """
if redis.call('GET', KEYS[1]) == 'waiting' then
  redis.call('DEL', KEYS[1])
  redis.call('ZREM', KEYS[2], ARGV[1])
end
"""

# Os dois mais antigos da fila que ainda esperam viram "match:<uuid>"; quem não espera mais (fechou a
# aba, o TTL venceu) sai da fila. Devolve os dois, o mais antigo primeiro, ou nada.
# KEYS: a fila. ARGV: o prefixo dos jogadores, o uuid da partida, TTL.
PAIR = """
local found = {}
for _, sub in ipairs(redis.call('ZRANGE', KEYS[1], 0, -1)) do
  if redis.call('GET', ARGV[1] .. sub) == 'waiting' then
    table.insert(found, sub)
    if #found == 2 then break end
  else
    redis.call('ZREM', KEYS[1], sub)
  end
end
if #found < 2 then return {} end
for _, sub in ipairs(found) do
  redis.call('ZREM', KEYS[1], sub)
  redis.call('SET', ARGV[1] .. sub, 'match:' .. ARGV[2], 'EX', ARGV[3])
end
return found
"""


def try_pair():
    """Junta os dois mais antigos da fila, se houver. Quem consegue o par cria o Match."""
    match_id = str(uuid.uuid4())
    pair = db.eval(PAIR, 1, QUEUE, PLAYER, match_id, MATCH_TTL)
    if not pair:
        return
    x, o = pair  # o mais antigo joga de X, e começa
    name_x, name_o = db.mget(NAME + x, NAME + o)
    try:
        code, body = create_match(match_id, (x, name_x or "X"), (o, name_o or "O"))
    except Exception as e:  # a API fora do ar, por exemplo
        code, body = 0, {"message": str(e)}
    if code == 201:
        log(f"partida {match_id}: {name_x} (X) contra {name_o} (O)")
        return
    # Não deu: os dois voltam para o lobby com um aviso. A quota do namespace cheia é um 403.
    message = body.get("message", "")
    log(f"partida {match_id} recusada: HTTP {code} {message}")
    notice = "full" if code == 403 and "quota" in message else "failed"
    db.set(PLAYER + x, notice, ex=NOTICE_TTL)
    db.set(PLAYER + o, notice, ex=NOTICE_TTL)


def decided(match_id, sub):
    """O jogo já tem resultado? Ele ainda fica 30 s no ar mostrando o placar, e o Match só vira
    Finished quando o pod sai: até lá o lobby pergunta ao próprio jogo (o /state, como o jogador).
    True ou False; None quando o jogo não responde."""
    req = urllib.request.Request(GAME_URL.format(uuid=match_id) + "/state",
                                 headers={"x-player-id": sub})
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            return json.load(resp).get("result") is not None
    except (OSError, ValueError):
        return None  # não deu para perguntar (status() decide o que isso quer dizer)


def status(sub, joining=False):
    """O que o lobby mostra: idle, waiting, starting ou ready (+ url); idle pode trazer um aviso.
    joining: quem chama clicou Jogar (o botão só aparece em idle: não está num tabuleiro)."""
    state = db.eval(RENEW, 1, PLAYER + sub, WAITING_TTL)
    if state == "waiting":
        try_pair()  # quem consulta o status também tenta formar um par
        state = db.get(PLAYER + sub)
        if state == "waiting":
            return {"state": "waiting"}
    if state is None:
        return {"state": "idle"}
    if state in NOTICES:
        return {"state": "idle", "message": NOTICES[state]}

    match_id = state.removeprefix("match:")
    code, match = api("GET", f"{MATCHES}/{match_id}")
    if code == 404:
        # Logo depois do par o Match pode ainda não existir: quem fez o par está criando.
        if db.ttl(PLAYER + sub) > MATCH_TTL - CREATING:
            return {"state": "starting"}
        db.delete(PLAYER + sub)  # acabou e o controller já apagou
        return {"state": "idle"}
    if code != 200:
        raise ApiError(f"GET Match {match_id}: HTTP {code}")
    st = match.get("status", {})
    phase = st.get("phase", "Pending")
    if phase == "Pending":
        return {"state": "starting"}
    if phase == "Ready":
        over = decided(match_id, sub)
        if over is False:
            return {"state": "ready", "url": st["url"]}
        if over is None and not joining:
            # O jogo não responde e o Match ainda está Ready: quase sempre o processo acabou de sair
            # (30 s depois do resultado) e o controller ainda não viu o pod terminar, cerca de 1 s. É
            # justo quando o tabuleiro, sem resposta, volta ao lobby. "ready" mandaria o jogador para
            # uma partida morta; "idle" pararia a página, e perderia a partida se fosse só a rede
            # atrasada logo depois do Ready. "starting": a página pergunta de novo em 1 s.
            return {"state": "starting"}
    # Já tem resultado (ou, para quem clicou Jogar, o jogo já não responde), Finished ou Failed: para
    # o lobby, acabou (quem volta ao lobby não é mandado de novo para o tabuleiro)
    db.delete(PLAYER + sub)
    if phase == "Failed":
        return {"state": "idle", "message": f"A partida falhou: {st.get('message', '')}"}
    return {"state": "idle"}


# ===========================================================================
# 3. Quem chama
# ===========================================================================

def clean_name(raw):
    """O nome no formato que o CRD aceita: letras, números e _.@+-, até 64."""
    # O WSGI entrega os headers como latin-1 e o Envoy manda UTF-8: "joão" chega como "joÃ£o".
    try:
        raw = raw.encode("latin-1").decode("utf-8")
    except UnicodeError:
        pass
    name = unicodedata.normalize("NFC", raw)
    name = "".join(ch for ch in name if ch.isalnum() or ch in "_.@+-")[:64]
    return name or "jogador"


def caller():
    """(sub, nome) dos headers do Envoy, ou None."""
    sub = request.headers.get("x-player-id", "")
    if not ID.match(sub):
        return None
    return sub, clean_name(request.headers.get("x-player-name", ""))


# ===========================================================================
# 4. Rotas
# ===========================================================================

app = Flask(__name__)
app.json.ensure_ascii = False


def error(message, code):
    return jsonify({"error": message}), code


@app.errorhandler(redis.RedisError)
def redis_down(e):
    log(f"Redis: {e}")
    return error("a fila está fora do ar; tente de novo daqui a pouco", 503)


@app.errorhandler(ApiError)
def api_down(e):
    log(f"API: {e}")
    return error("não deu para falar com o Kubernetes; tente de novo daqui a pouco", 502)


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/")
def lobby():
    who = caller()
    if who is None:
        return "Sem login.", 401
    return render_template("index.html", name=who[1])


@app.get("/api/me")
def me():
    # Passa pelo oidc do lobby: com o access token vencido, o Envoy o renova antes de chegar aqui. O
    # tabuleiro de uma partida chama isto quando leva 401.
    who = caller()
    if who is None:
        return error("sem login", 401)
    return jsonify({"id": who[0], "name": who[1]})


@app.post("/api/queue")
def join():
    who = caller()
    if who is None:
        return error("sem login", 401)
    sub, name = who
    # Primeiro acerta o estado: uma partida que já acabou (e que o lobby ainda não viu acabar) é
    # esquecida aqui, e o jogador entra na fila já neste clique.
    current = status(sub, joining=True)
    if current["state"] in ("starting", "ready"):
        return jsonify(current)
    db.set(NAME + sub, name, ex=NAME_TTL)
    db.eval(JOIN, 2, PLAYER + sub, QUEUE, sub, time.time(), WAITING_TTL)
    return jsonify(status(sub))


@app.delete("/api/queue")
def leave():
    who = caller()
    if who is None:
        return error("sem login", 401)
    db.eval(LEAVE, 2, PLAYER + who[0], QUEUE, who[0])
    return jsonify(status(who[0]))


@app.get("/api/queue/status")
def queue_status():
    who = caller()
    if who is None:
        return error("sem login", 401)
    return jsonify(status(who[0]))


# A rota de uma partida some com ela: os requests de /match/<uuid>/ caem aqui.
@app.get("/match/")
@app.get("/match/<path:rest>")
def match_over(rest=""):
    return render_template("over.html"), 404


def main():
    # No container o Python é o PID 1, e o kernel não aplica a ação padrão de um sinal ao PID 1: sem
    # isto o SIGTERM do Kubernetes é ignorado e o pod só morre no SIGKILL, 30 s depois. O waitress
    # pega o SystemExit, fecha o socket e serve() volta.
    def stop(signum, frame):
        log("SIGTERM: saindo")
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    log(f"API {API}, namespace {NAMESPACE}, Redis {REDIS_URL}, porta {PORT}")

    from waitress import serve
    serve(app, host="0.0.0.0", port=PORT, threads=8)


if __name__ == "__main__":
    main()
