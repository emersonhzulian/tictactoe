"""Testes do bot: as partes puras, e o bot inteiro contra um site falso (o Authentik, o Envoy do lobby, o
matchmaker e uma partida, num servidor HTTP local). Só a biblioteca padrão:

    python -m unittest -v
"""

import http.cookies
import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
import urllib.parse
from unittest import mock

import bot

USER, PASSWORD = "BOT-Test", "a senha do teste"
FLOW = "/api/v3/flows/executor/default-authentication-flow/"


class Site(http.server.ThreadingHTTPServer):
    """O que o bot vê do lado de fora, com as mesmas idas e voltas: o Authentik (o flow de login com o
    CSRF, o authorize, o consentimento), o filtro OIDC do Envoy (o redirect para o login, o callback que
    grava os cookies, a renovação do token), o lobby e uma partida em que O responde na hora."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.lock = threading.Lock()
        self.access = None          # o access token válido agora (o cookie do lobby)
        self.expire_once = False    # o próximo /state dá 401, como um token vencido
        self.renewals = 0
        self.queue_forever = False  # a fila nunca forma par (o teste do SIGTERM)
        self.status_calls = 0
        self.left = False
        self.healthz_calls = 0
        self.reject_first_move = False
        self.bot_moves = []
        self.board = [[0] * 3 for _ in range(3)]
        self.turn = 1
        self.result = None
        self.seconds_left = 30
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.shutdown()
        self.server_close()

    def state(self):
        return {"board": self.board, "turn": self.turn, "moves": sum(c != 0 for r in self.board for c in r),
                "result": self.result, "by_timeout": False, "you": "X",
                "names": {"X": USER, "O": "rival"}, "seconds_left": self.seconds_left}

    def play(self, player, row, col):
        self.board[row][col] = player
        self.turn = 2 if player == 1 else 1
        lines = [[(r, c) for c in range(3)] for r in range(3)] + [[(r, c) for r in range(3)] for c in range(3)]
        lines += [[(i, i) for i in range(3)], [(i, 2 - i) for i in range(3)]]
        if any(all(self.board[r][c] == player for r, c in line) for line in lines):
            self.result = "XO"[player - 1]
        elif all(c != 0 for r in self.board for c in r):
            self.result = "draw"


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    # --- ferramentas ---

    def cookies(self):
        jar = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        return {k: v.value for k, v in jar.items()}

    def send(self, status, body=None, headers=()):
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, location, *cookies):
        self.send(302, headers=[("Location", location)] + [("Set-Cookie", c) for c in cookies])

    def body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")

    def logged_in(self):
        return self.server.access is not None and self.cookies().get("tictactoe-access") == self.server.access

    # --- rotas ---

    def do_GET(self):
        s = self.server
        url = urllib.parse.urlsplit(self.path)
        path, query = url.path, urllib.parse.parse_qs(url.query)

        # O Authentik
        if path == FLOW:
            return self.send(200, {"component": "ak-stage-identification"}, [("Set-Cookie", "authentik_csrf=csrf1; Path=/")])
        if path == "/application/o/authorize/":
            if self.cookies().get("authentik_session") != "s1":
                return self.redirect("/if/flow/default-authentication-flow/")
            return self.redirect(f"/if/flow/consent/?state={query['state'][0]}")  # relativo, de propósito
        if path == "/api/v3/flows/executor/consent/":
            inner = urllib.parse.parse_qs(query["query"][0])
            return self.send(200, {"component": "xak-flow-redirect",
                                   "to": f"{s.url}/oauth2/callback?code=c1&state={inner['state'][0]}"})

        # O filtro OIDC do Envoy
        if path == "/oauth2/callback":
            if self.cookies().get("OauthNonce") != query["state"][0]:
                return self.send(401)
            s.access = "token1"
            return self.redirect(f"{s.url}/", "tictactoe-access=token1; Path=/; HttpOnly")
        if path in ("/", "/api/me", "/api/queue/status") and not self.logged_in():
            if path == "/api/me" and self.cookies().get("tictactoe-access") == "expired":
                s.renewals += 1  # o refresh token: um access token novo, e segue
                s.access = f"token{s.renewals + 1}"
                return self.send(200, {"id": "sub-bot", "name": USER},
                                 [("Set-Cookie", f"tictactoe-access={s.access}; Path=/")])
            return self.redirect(f"{s.url}/application/o/authorize/?state=n1", "OauthNonce=n1; Path=/")

        # O lobby
        if path == "/api/me":
            return self.send(200, {"id": "sub-bot", "name": USER})
        if path == "/api/queue/status":
            s.status_calls += 1
            if s.queue_forever or s.status_calls == 1:
                return self.send(200, {"state": "waiting"})
            if s.status_calls == 2:
                return self.send(200, {"state": "starting"})
            return self.send(200, {"state": "ready", "url": "/match/m1/"})

        # A partida (o JWT vem do mesmo cookie)
        if path.startswith("/match/m1/"):
            if not self.logged_in():
                return self.send(401)
            if path == "/match/m1/healthz":
                s.healthz_calls += 1
                return self.send(200 if s.healthz_calls > 1 else 503, {})
            if path == "/match/m1/state":
                with s.lock:
                    if s.expire_once:
                        s.expire_once = False
                        s.access = None
                        return self.send(401, headers=[("Set-Cookie", "tictactoe-access=expired; Path=/")])
                    if s.result is None and s.turn == 2:  # O responde na hora: a primeira casa vazia
                        r, c = next((r, c) for r in range(3) for c in range(3) if s.board[r][c] == 0)
                        s.play(2, r, c)
                    return self.send(200, s.state())
        self.send(404, {})

    def do_POST(self):
        s = self.server
        path = urllib.parse.urlsplit(self.path).path
        if path == FLOW:
            if self.headers.get("X-authentik-CSRF") != "csrf1" or not self.headers.get("Referer"):
                return self.send(403, {"detail": "CSRF"})
            answer = self.body()
            if answer["component"] == "ak-stage-identification" and answer["uid_field"] == USER:
                return self.send(200, {"component": "ak-stage-password"})
            if answer["component"] == "ak-stage-password":
                if answer["password"] == PASSWORD:
                    return self.send(200, {"component": "ak-stage-user-login"})
                return self.send(200, {"component": "ak-stage-password",
                                       "response_errors": {"password": [{"string": "Invalid password"}]}})
            if answer["component"] == "ak-stage-user-login":
                return self.send(200, {"component": "xak-flow-redirect", "to": "/"},
                                 [("Set-Cookie", "authentik_session=s1; Path=/")])
            return self.send(400, {})
        if not self.logged_in():
            return self.redirect(f"{s.url}/application/o/authorize/?state=n1", "OauthNonce=n1; Path=/")
        if path == "/api/queue":
            return self.send(200, {"state": "waiting"})
        if path == "/match/m1/move":
            answer = self.body()
            with s.lock:
                if s.reject_first_move:
                    s.reject_first_move = False
                    return self.send(400, {"error": "teste"})
                if s.result is not None or s.turn != 1 or s.board[answer["row"]][answer["col"]] != 0:
                    return self.send(400, {"error": "jogada inválida"})
                s.bot_moves.append((answer["row"], answer["col"]))
                s.play(1, answer["row"], answer["col"])
                return self.send(200, s.state())
        self.send(404, {})

    def do_DELETE(self):
        if self.path == "/api/queue" and self.logged_in():
            self.server.left = True
            return self.send(200, {"state": "idle"})
        self.send(404, {})


class Parts(unittest.TestCase):
    def test_seconds_range(self):
        self.assertEqual(bot.seconds_range("3-10"), (3, 10))
        self.assertEqual(bot.seconds_range("5"), (5, 5))
        with self.assertRaises(ValueError):
            bot.seconds_range("10-3")

    def test_gateway_address(self):
        self.assertIsNone(bot.gateway_address(""))
        self.assertEqual(bot.gateway_address("envoy.example.svc:443"), ("envoy.example.svc", 443))

    def test_choose_only_empty_cells(self):
        board = [[1, 2, 1], [2, 0, 1], [2, 1, 0]]
        for _ in range(50):
            self.assertIn(bot.choose(board), [(1, 1), (2, 2)])

    def test_outcome(self):
        state = {"result": "X", "you": "X", "by_timeout": False}
        self.assertEqual(bot.outcome(state), "ganhou")
        self.assertEqual(bot.outcome(dict(state, result="O", by_timeout=True)), "perdeu (tempo)")
        self.assertEqual(bot.outcome(dict(state, result="draw")), "empate")
        self.assertEqual(bot.outcome(dict(state, result="timeout")), "ninguém jogou")

    def test_gateway_connection(self):
        # O TCP vai para o gateway; o TLS (SNI e certificado) é com o nome da URL
        tls = mock.Mock()
        conn = bot.GatewayConnection("tictactoe.example.dev", gateway=("envoy.svc", 443), context=tls, timeout=5)
        with mock.patch("socket.create_connection") as dial:
            conn.connect()
        dial.assert_called_once_with(("envoy.svc", 443), 5)
        tls.wrap_socket.assert_called_once_with(dial.return_value, server_hostname="tictactoe.example.dev")


class AgainstSite(unittest.TestCase):
    def setUp(self):
        self.site = Site()
        self.addCleanup(self.site.stop)
        patcher = mock.patch.object(bot, "POLL", 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)
        bot.stopping.clear()

    def bot(self, password=PASSWORD, **kwargs):
        return bot.Bot(USER, password, self.site.url, self.site.url, **kwargs)

    def test_login(self):
        b = self.bot()
        with mock.patch("builtins.print"):
            b.login()
        self.assertEqual(b.browser.cookie("tictactoe-access"), "token1")

    def test_wrong_password_stops(self):
        with self.assertRaisesRegex(RuntimeError, "ak-stage-password .*Invalid password"):
            self.bot(password="errada").login()

    def test_a_whole_match(self):
        # Fila, partida, uma renovação do token, uma jogada recusada; e o tempo de pensar respeita o prazo:
        # com 3 s restantes o bot joga na hora, mesmo querendo pensar 60 s.
        self.site.expire_once = True
        self.site.reject_first_move = True
        self.site.seconds_left = 3
        b = self.bot(move_seconds=(60, 60))
        done = {}

        def go():
            with mock.patch("builtins.print"):
                done["url"] = b.find_match()  # sem sessão: o lobby manda para o login
                b.play(done["url"])

        thread = threading.Thread(target=go, daemon=True)
        thread.start()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive(), "a partida não terminou")
        self.assertEqual(done["url"], "/match/m1/")
        self.assertIsNotNone(self.site.result)
        self.assertEqual(self.site.renewals, 1)
        self.assertEqual(self.site.healthz_calls, 2)
        self.assertGreater(len(self.site.bot_moves), 0)


class Process(unittest.TestCase):
    def test_sigterm_leaves_the_queue_and_exits(self):
        # O processo de verdade, na fila de um site falso: no SIGTERM sai da fila e termina com 0. Fora de
        # um container ele não é o PID 1 e sem o handler morreria com -15: o 0 só vem do handler.
        site = Site()
        site.queue_forever = True
        self.addCleanup(site.stop)
        env = dict(os.environ, BOT_USERNAME=USER, BOT_PASSWORD=PASSWORD, APP_URL=site.url, AUTH_URL=site.url)
        bot_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.py")
        proc = subprocess.Popen([sys.executable, bot_py], env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        try:
            deadline = time.monotonic() + 10
            while site.status_calls == 0 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertGreater(site.status_calls, 0, "o bot não entrou na fila")
            proc.send_signal(signal.SIGTERM)
            out, _ = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, out)
            self.assertTrue(site.left)
            self.assertIn("SIGTERM: saindo", out)
        finally:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    unittest.main()
