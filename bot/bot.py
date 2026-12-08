"""Um bot do jogo da velha: entra como uma pessoa, clica Jogar, joga devagar e ao acaso, descansa e volta
para a fila. Joga contra os outros bots ou contra quem estiver na fila. Só a biblioteca padrão.

Faz o que o browser faz, pelo mesmo caminho: o login no Authentik, a ida e volta do OIDC do lobby (o
Envoy grava a sessão em cookies), a fila do lobby e o tabuleiro da partida. Nada de atalho: o matchmaker e
o jogo não sabem que é um bot.

No cluster as conexões não saem para a internet: GATEWAY aponta para o Envoy do Gateway (o mesmo endereço
que o túnel da Cloudflare usa), e o TLS continua sendo com o nome público (SNI, certificado, Host).

Variáveis de ambiente:
  BOT_USERNAME   a conta no Authentik; é também o nome que aparece no tabuleiro
  BOT_PASSWORD   a senha dela
  APP_URL        o lobby (https://tictactoe.emersonzulian.dev)
  AUTH_URL       o Authentik (https://auth.emersonzulian.dev)
  GATEWAY        host:porta para onde vão as conexões HTTPS; vazio: o DNS do nome da URL
  MOVE_SECONDS   quanto pensa antes de cada jogada, um intervalo (3-10)
  REST_SECONDS   quanto descansa entre uma partida e outra (20-40)
"""

import http.client
import http.cookiejar
import json
import os
import random
import signal
import socket
import ssl
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

POLL = 1        # segundos entre uma consulta e outra (fila e tabuleiro), como a página
TIMEOUT = 20    # de cada request
BACKOFF = (10, 300)  # depois de um erro: espera 10 s, dobrando até 5 min
SYMBOL = {1: "X", 2: "O"}

stopping = threading.Event()


class Stop(Exception):
    """Veio o SIGTERM: sair."""


def sleep(seconds):
    """Espera, mas acorda e sai na hora se vier o SIGTERM."""
    if stopping.wait(max(0, seconds)):
        raise Stop


def seconds_range(text):
    """Um intervalo em segundos: "3-10" vira (3.0, 10.0)."""
    low, _, high = text.partition("-")
    low, high = float(low), float(high or low)
    if not 0 <= low <= high:
        raise ValueError(f"intervalo inválido: {text!r}")
    return low, high


def gateway_address(text):
    """O GATEWAY: "host:porta" vira (host, porta); vazio, None."""
    if not text:
        return None
    host, _, port = text.rpartition(":")
    return host, int(port)


# ===========================================================================
# 1. Um browser mínimo: cookies, redirects à mão, e o caminho até o gateway
# ===========================================================================

class GatewayConnection(http.client.HTTPSConnection):
    """HTTPS para o nome da URL (SNI, certificado, Host), mas a conexão TCP vai para o gateway."""

    def __init__(self, host, *, gateway, context, **kwargs):
        super().__init__(host, context=context, **kwargs)
        self.gateway = gateway
        self.tls = context

    def connect(self):
        sock = socket.create_connection(self.gateway, self.timeout)
        self.sock = self.tls.wrap_socket(sock, server_hostname=self.host)


class GatewayHandler(urllib.request.HTTPSHandler):
    def __init__(self, gateway):
        super().__init__()
        self.gateway = gateway
        self.tls = ssl.create_default_context()

    def https_open(self, req):
        return self.do_open(GatewayConnection, req, gateway=self.gateway, context=self.tls)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Os redirects voltam como respostas: o login precisa ler para onde cada um manda."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Response:
    def __init__(self, url, status, headers, body):
        self.url, self.status, self.headers, self.body = url, status, headers, body

    def json(self):
        return json.loads(self.body)

    @property
    def location(self):
        return urllib.parse.urljoin(self.url, self.headers.get("Location", ""))


class Browser:
    def __init__(self, gateway=None):
        self.jar = http.cookiejar.CookieJar()
        handlers = [urllib.request.HTTPCookieProcessor(self.jar), NoRedirect()]
        if gateway:
            handlers.append(GatewayHandler(gateway))
        self.opener = urllib.request.build_opener(*handlers)

    def request(self, method, url, data=None, headers=None):
        """Um request, sem seguir redirect; data vai como JSON. Qualquer status volta como Response."""
        headers = {"User-Agent": "tictactoe-bot (github.com/emersonhzulian/tictactoe)", **(headers or {})}
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=TIMEOUT) as r:
                return Response(url, r.status, r.headers, r.read())
        except urllib.error.HTTPError as e:  # 3xx, 4xx e 5xx
            with e:
                return Response(url, e.code, e.headers, e.read())

    def follow(self, method, url, data=None, headers=None):
        """Como curl -L: segue os redirects; depois de 301, 302 ou 303 um POST vira GET."""
        for _ in range(10):
            r = self.request(method, url, data, headers)
            if r.status not in (301, 302, 303, 307, 308):
                return r
            url = r.location
            if r.status in (301, 302, 303):
                method, data = "GET", None
        raise RuntimeError(f"redirects demais a partir de {url}")

    def cookie(self, name):
        return next((c.value for c in self.jar if c.name == name), "")


# ===========================================================================
# 2. O bot
# ===========================================================================

class Bot:
    def __init__(self, username, password, app_url, auth_url, gateway=None,
                 move_seconds=(3, 10), rest_seconds=(20, 40)):
        self.username, self.password = username, password
        self.app, self.auth = app_url.rstrip("/"), auth_url.rstrip("/")
        self.gateway = gateway
        self.move_seconds, self.rest_seconds = move_seconds, rest_seconds
        self.browser = Browser(gateway)

    def log(self, message):
        print(f"{self.username}: {message}", flush=True)

    # --- Login como um browser ---------------------------------------------

    def login(self):
        """O fluxo do Authentik (usuário, senha), depois a ida e volta do OIDC do lobby. Começa do zero:
        um browser novo, sem cookies."""
        b = Browser(self.gateway)
        flow = f"{self.auth}/api/v3/flows/executor/default-authentication-flow/?query="

        def post(answer):
            headers = {"Referer": self.auth + "/", "X-authentik-CSRF": b.cookie("authentik_csrf")}
            return b.follow("POST", flow, answer, headers).json()

        challenge = b.follow("GET", flow).json()
        seen = set()
        while (component := challenge.get("component")) not in seen:
            seen.add(component)  # a mesma etapa de novo: a resposta não serviu (senha errada)
            if component == "ak-stage-identification":
                challenge = post({"component": component, "uid_field": self.username})
            elif component == "ak-stage-password":
                challenge = post({"component": component, "password": self.password})
            elif component == "ak-stage-user-login":
                challenge = post({"component": component, "remember_me": False})
            else:
                break
        if challenge.get("component") != "xak-flow-redirect":
            errors = challenge.get("response_errors") or ""
            raise RuntimeError(f"o login no Authentik parou em {challenge.get('component')} {errors}")

        url = b.request("GET", self.app + "/").location  # o lobby: manda para o authorize
        url = b.request("GET", url).location             # o authorize: já logado, manda de volta
        if not url.startswith(self.app + "/oauth2/callback"):
            # O consentimento (implícito): um flow do Authentik que só devolve o redirect
            parts = urllib.parse.urlsplit(url)
            slug = parts.path.rstrip("/").rsplit("/", 1)[-1]  # /if/flow/<slug>/
            query = urllib.parse.urlencode({"query": parts.query})
            url = b.request("GET", f"{self.auth}/api/v3/flows/executor/{slug}/?{query}").json().get("to", "")
        b.request("GET", url)  # o callback: o Envoy troca o código por tokens e grava os cookies
        if b.request("GET", self.app + "/api/me").status != 200:
            raise RuntimeError("logou no Authentik, mas o lobby não aceitou a sessão")
        self.browser = b
        self.log("login feito")

    # --- O lobby -----------------------------------------------------------

    def lobby(self, method, path):
        """Uma chamada ao lobby. Sem sessão (o Envoy manda para o login, ou 401): login e de novo."""
        r = self.browser.request(method, self.app + path)
        if r.status in (302, 401):
            self.login()
            r = self.browser.request(method, self.app + path)
        if r.status != 200:
            raise RuntimeError(f"{method} {path}: HTTP {r.status}")
        return r.json()

    def find_match(self):
        """Clica Jogar e espera a vez. Devolve a URL da partida, ou None (a partida falhou, mesas
        cheias...: o lobby diz por quê)."""
        status = self.lobby("POST", "/api/queue")
        self.log("na fila")
        while status["state"] in ("waiting", "starting"):
            sleep(POLL)  # consultar o status também mantém o lugar na fila
            status = self.lobby("GET", "/api/queue/status")
        if status["state"] == "ready":
            return status["url"]
        self.log(f"sem partida: {status.get('message', status['state'])}")
        return None

    def leave(self):
        """Sai da fila (no SIGTERM). Numa partida não faz nada: o tempo da jogada decide."""
        try:
            self.browser.request("DELETE", self.app + "/api/queue")
        except OSError:
            pass

    # --- A partida ---------------------------------------------------------

    def game(self, method, url, data=None):
        """Um request à partida. 401 é o access token vencido: o lobby o renova (como o tabuleiro faz)."""
        r = self.browser.request(method, url, data)
        if r.status == 401:
            self.lobby("GET", "/api/me")
            r = self.browser.request(method, url, data)
        return r

    def state(self, base):
        r = self.game("GET", base + "state")
        if r.status != 200:
            raise RuntimeError(f"GET {base}state: HTTP {r.status}")
        return r.json()

    def play(self, path):
        """Joga uma partida até o fim: na sua vez pensa um pouco e joga numa casa vazia qualquer."""
        base = self.app + path
        for _ in range(40):  # como a página: só entra quando a rota já está no Envoy
            if self.game("GET", base + "healthz").status == 200:
                break
            sleep(POLL / 2)
        else:
            raise RuntimeError(f"a partida {path} não abriu")

        state = self.state(base)
        me = state["you"]
        rival = state["names"]["O" if me == "X" else "X"]
        self.log(f"partida {path}: joga de {me} contra {rival}")
        while state["result"] is None:
            if SYMBOL[state["turn"]] != me:
                sleep(POLL)
                state = self.state(base)
                continue
            # Pensa, mas sem perder a vez: a jogada sai com folga antes do prazo
            sleep(min(random.uniform(*self.move_seconds), max(0, state["seconds_left"] - 3)))
            row, col = choose(state["board"])
            r = self.game("POST", base + "move", {"row": row, "col": col})
            if r.status == 200:
                state = r.json()
                self.log(f"jogou {row},{col}")
            else:  # o estado mudou enquanto pensava (o tempo acabou, por exemplo): lê de novo
                state = self.state(base)
        self.log(f"fim: {outcome(state)}")

    # --- O ciclo -----------------------------------------------------------

    def run(self):
        wait = BACKOFF[0]
        while True:
            try:
                path = self.find_match()
                if path:
                    self.play(path)
                wait = BACKOFF[0]
                rest = random.uniform(*self.rest_seconds)
                self.log(f"descansa {rest:.0f} s")
                sleep(rest)
            except Stop:
                raise
            except Exception as e:  # Authentik fora, rede, uma partida que sumiu: tenta de novo
                self.log(f"erro: {e}; de novo em {wait} s")
                sleep(wait)
                wait = min(wait * 2, BACKOFF[1])


def choose(board):
    """Uma casa vazia qualquer: (linha, coluna)."""
    return random.choice([(r, c) for r in range(3) for c in range(3) if board[r][c] == 0])


def outcome(state):
    result, me = state["result"], state["you"]
    if result == "draw":
        return "empate"
    if result == "timeout":
        return "ninguém jogou"
    text = "ganhou" if result == me else "perdeu"
    return text + (" (tempo)" if state["by_timeout"] else "")


def main():
    bot = Bot(
        username=os.environ["BOT_USERNAME"],
        password=os.environ["BOT_PASSWORD"],
        app_url=os.environ.get("APP_URL", "https://tictactoe.emersonzulian.dev"),
        auth_url=os.environ.get("AUTH_URL", "https://auth.emersonzulian.dev"),
        gateway=gateway_address(os.environ.get("GATEWAY", "")),
        move_seconds=seconds_range(os.environ.get("MOVE_SECONDS", "3-10")),
        rest_seconds=seconds_range(os.environ.get("REST_SECONDS", "20-40")),
    )

    # No container o Python é o PID 1: sem handler, o SIGTERM é ignorado e o pod espera o SIGKILL.
    # O handler só marca; as esperas acordam na hora e o bot sai da fila antes de terminar.
    signal.signal(signal.SIGTERM, lambda signum, frame: stopping.set())

    via = f", pelo gateway {os.environ['GATEWAY']}" if bot.gateway else ""
    bot.log(f"começando: {bot.app}{via}")
    try:
        bot.run()
    except Stop:
        bot.leave()
        bot.log("SIGTERM: saindo")
        sys.exit(0)


if __name__ == "__main__":
    main()
