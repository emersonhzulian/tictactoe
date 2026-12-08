"""Testes do matchmaker: a fila, o par, os Matches que ele cria e o que o lobby mostra.

Usam um Redis de verdade (os scripts Lua são o que mais importa testar) e uma API do Kubernetes de
mentira, em memória. O Redis: TEST_REDIS_URL, padrão redis://localhost:6379/15 (o banco 15 é apagado a
cada teste).

    docker run -d --rm -p 6379:6379 redis:8.12.1
    python -m unittest -v
"""

import copy
import os
import signal
import socket
import subprocess
import sys
import time
import unittest
import urllib.request
from unittest import mock

import redis

import app as mm

REDIS = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")
ALICE = "a" * 64  # um `sub` do Authentik tem 64 caracteres
BOB = "b" * 64
CAROL = "c" * 64
DEPLOYMENT = f"{mm.DEPLOYMENTS}/matchmaker"
QUOTA = ('matches.tictactoe.emersonzulian.dev "x" is forbidden: exceeded quota: tictactoe, '
         'requested: count/matches.tictactoe.emersonzulian.dev=1, used: ..=10, limited: ..=10')


def headers(sub, name):
    return {"x-player-id": sub, "x-player-name": name}


class FakeApi:
    """Responde como a API: GET e POST de Matches, GET do Deployment."""

    def __init__(self):
        self.objects = {DEPLOYMENT: {"metadata": {"name": "matchmaker", "uid": "deploy-uid"}}}
        self.refuse = None  # (código, corpo): o próximo POST é recusado

    def __call__(self, method, path, body=None):
        if method == "GET":
            return (200, copy.deepcopy(self.objects[path])) if path in self.objects else (404, {})
        if method == "POST":
            if self.refuse:
                return self.refuse
            self.objects[f"{path}/{body['metadata']['name']}"] = copy.deepcopy(body)
            return 201, copy.deepcopy(body)
        raise AssertionError(f"{method} {path}?")

    def matches(self):
        return [o for p, o in self.objects.items() if p.startswith(mm.MATCHES + "/")]


class Lobby(unittest.TestCase):
    def setUp(self):
        self.db = redis.Redis.from_url(REDIS, decode_responses=True)
        self.db.flushdb()
        self.api = FakeApi()
        self.decided = False  # o jogo ainda não tem resultado
        for target, value in (("db", self.db), ("api", self.api), ("log", lambda msg: None),
                              ("decided", lambda match_id, sub: self.decided)):
            patcher = mock.patch.object(mm, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        mm.owner.clear()
        self.client = mm.app.test_client()

    def status(self, sub, name="x"):
        return self.client.get("/api/queue/status", headers=headers(sub, name)).get_json()

    def join(self, sub, name):
        return self.client.post("/api/queue", headers=headers(sub, name)).get_json()

    def leave(self, sub):
        return self.client.delete("/api/queue", headers=headers(sub, "x")).get_json()

    def set_status(self, **status):
        (match,) = self.api.matches()
        match["status"] = status

    # --- quem chama ---

    def test_no_login_401(self):
        self.assertEqual(self.client.get("/api/queue/status").status_code, 401)
        self.assertEqual(self.client.post("/api/queue", headers=headers("a b", "x")).status_code, 401)
        self.assertEqual(self.client.get("/").status_code, 401)

    def test_me_decodes_utf8(self):
        # O Envoy manda UTF-8; o WSGI entrega latin-1: "joão" chega como "joÃ£o"
        raw = "joão".encode().decode("latin-1")
        me = self.client.get("/api/me", headers=headers(ALICE, raw)).get_json()
        self.assertEqual(me, {"id": ALICE, "name": "joão"})

    def test_clean_name(self):
        self.assertEqual(mm.clean_name("bob <script>"), "bobscript")
        self.assertEqual(mm.clean_name("!!!"), "jogador")
        self.assertEqual(len(mm.clean_name("x" * 100)), 64)

    def test_lobby_page(self):
        res = self.client.get("/", headers=headers(ALICE, "alice"))
        self.assertEqual(res.status_code, 200)
        self.assertIn("Olá, alice", res.get_data(as_text=True))

    # --- a fila ---

    def test_alone_waits(self):
        self.assertEqual(self.join(ALICE, "alice"), {"state": "waiting"})
        self.assertEqual(self.status(ALICE), {"state": "waiting"})
        self.assertLessEqual(self.db.ttl(mm.PLAYER + ALICE), mm.WAITING_TTL)
        self.assertEqual(self.api.matches(), [])

    def test_two_players_make_a_match(self):
        self.join(ALICE, "alice")
        self.assertEqual(self.join(BOB, "bob"), {"state": "starting"})
        (match,) = self.api.matches()
        self.assertEqual(match["spec"], {"playerX": {"id": ALICE, "name": "alice"},
                                         "playerO": {"id": BOB, "name": "bob"}})
        self.assertEqual(match["metadata"]["ownerReferences"],
                         [{"apiVersion": "apps/v1", "kind": "Deployment", "name": "matchmaker",
                           "uid": "deploy-uid"}])
        self.assertEqual(self.status(ALICE), {"state": "starting"})
        self.assertEqual(self.db.zcard(mm.QUEUE), 0)

    def test_three_players_oldest_two(self):
        self.join(ALICE, "alice")
        self.join(BOB, "bob")
        self.assertEqual(self.join(CAROL, "carol"), {"state": "waiting"})
        self.assertEqual(len(self.api.matches()), 1)

    def test_ready_gives_url(self):
        self.join(ALICE, "alice")
        self.join(BOB, "bob")
        self.set_status(phase="Ready", url="/match/u/")
        self.assertEqual(self.status(ALICE), {"state": "ready", "url": "/match/u/"})
        self.assertEqual(self.status(BOB), {"state": "ready", "url": "/match/u/"})

    def test_finished_back_to_idle(self):
        self.join(ALICE, "alice")
        self.join(BOB, "bob")
        self.set_status(phase="Finished", result="X")
        self.assertEqual(self.status(ALICE), {"state": "idle"})
        self.assertIsNone(self.db.get(mm.PLAYER + ALICE))
        self.assertEqual(self.join(ALICE, "alice"), {"state": "waiting"})  # e joga de novo

    def test_decided_back_to_idle(self):
        # O jogo já tem resultado e ainda mostra o placar (o Match segue Ready): quem volta ao lobby
        # não é mandado de novo para o tabuleiro
        self.join(ALICE, "alice")
        self.join(BOB, "bob")
        self.set_status(phase="Ready", url="/match/u/")
        self.decided = True
        self.assertEqual(self.status(ALICE), {"state": "idle"})
        self.assertEqual(self.join(ALICE, "alice"), {"state": "waiting"})

    def test_game_gone_but_match_still_ready(self):
        # O jogo saiu (30 s depois do resultado) e o controller ainda não marcou Finished: quem volta
        # ao lobby nessa hora não é mandado para a partida morta. "starting" até o Match mudar.
        self.join(ALICE, "alice")
        self.join(BOB, "bob")
        self.set_status(phase="Ready", url="/match/u/")
        self.decided = None  # o jogo não responde
        self.assertEqual(self.status(ALICE), {"state": "starting"})
        self.assertTrue(self.db.get(mm.PLAYER + ALICE).startswith("match:"))
        self.set_status(phase="Finished", result="X")
        self.assertEqual(self.status(ALICE), {"state": "idle"})
        # E quem clica Jogar nessa hora entra na fila no mesmo clique
        self.set_status(phase="Ready", url="/match/u/")
        self.assertEqual(self.join(BOB, "bob"), {"state": "waiting"})

    def test_play_after_a_match_queues_at_once(self):
        # A partida acabou e o jogador nunca voltou ao lobby: o primeiro Jogar já entra na fila
        self.join(ALICE, "alice")
        self.join(BOB, "bob")
        self.set_status(phase="Finished", result="X")
        self.assertEqual(self.join(BOB, "bob"), {"state": "waiting"})
        # E com o Match já apagado pelo controller
        self.db.set(mm.PLAYER + ALICE, "match:gone", ex=mm.MATCH_TTL - mm.CREATING - 1)
        self.assertEqual(self.join(ALICE, "alice"), {"state": "starting"})  # e forma par com bob

    def test_failed_says_why(self):
        self.join(ALICE, "alice")
        self.join(BOB, "bob")
        self.set_status(phase="Failed", message="não ficou pronto em 60 s")
        self.assertEqual(self.status(ALICE)["message"], "A partida falhou: não ficou pronto em 60 s")

    def test_match_being_created_is_starting(self):
        # O par já saiu, o Match ainda não existe (quem fez o par está no POST)
        self.db.set(mm.PLAYER + ALICE, "match:u", ex=mm.MATCH_TTL)
        self.assertEqual(self.status(ALICE), {"state": "starting"})
        # Bem depois do par, um Match que não existe acabou (o controller apagou)
        self.db.expire(mm.PLAYER + ALICE, mm.MATCH_TTL - mm.CREATING - 1)
        self.assertEqual(self.status(ALICE), {"state": "idle"})
        self.assertIsNone(self.db.get(mm.PLAYER + ALICE))

    def test_quota_full(self):
        self.api.refuse = (403, {"message": QUOTA})
        self.join(ALICE, "alice")
        st = self.join(BOB, "bob")
        self.assertEqual(st, {"state": "idle", "message": mm.NOTICES["full"]})
        self.assertEqual(self.status(ALICE), st)
        self.api.refuse = None
        self.join(ALICE, "alice")  # o aviso não prende ninguém
        self.assertEqual(self.join(BOB, "bob"), {"state": "starting"})

    def test_api_error(self):
        self.api.refuse = (500, {"message": "etcd"})
        self.join(ALICE, "alice")
        self.assertEqual(self.join(BOB, "bob"), {"state": "idle", "message": mm.NOTICES["failed"]})

    def test_leave(self):
        self.join(ALICE, "alice")
        self.assertEqual(self.leave(ALICE), {"state": "idle"})
        self.assertEqual(self.join(BOB, "bob"), {"state": "waiting"})

    def test_closed_tab_drops_out(self):
        self.join(ALICE, "alice")
        self.db.delete(mm.PLAYER + ALICE)  # 15 s sem consultar o status
        self.assertEqual(self.join(BOB, "bob"), {"state": "waiting"})
        self.assertEqual(self.db.zrange(mm.QUEUE, 0, -1), [BOB])

    def test_in_a_match_join_and_leave_change_nothing(self):
        self.join(ALICE, "alice")
        self.join(BOB, "bob")
        self.assertEqual(self.join(ALICE, "alice"), {"state": "starting"})
        self.assertEqual(self.leave(ALICE), {"state": "starting"})
        self.assertEqual(self.db.zcard(mm.QUEUE), 0)

    def test_match_over_404(self):
        res = self.client.get("/match/3f2a9c1e-7b4d-4c8e-9a1f-2d6b8e0c5a71/state")
        self.assertEqual(res.status_code, 404)
        self.assertIn("Partida encerrada", res.get_data(as_text=True))

    def test_redis_down_503(self):
        with mock.patch.object(mm, "db", redis.Redis(port=9, socket_connect_timeout=1)):
            res = self.client.get("/api/queue/status", headers=headers(ALICE, "alice"))
        self.assertEqual(res.status_code, 503)


class Decided(unittest.TestCase):
    """decided() de verdade, contra um jogo de mentira num servidor HTTP local."""

    def serve(self, code, body):
        import http.server
        import threading

        seen = {}

        class Game(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen["path"], seen["player"] = self.path, self.headers.get("x-player-id")
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Game)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/{{uuid}}"
        patcher = mock.patch.object(mm, "GAME_URL", url)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def test_result_means_decided(self):
        seen = self.serve(200, '{"result": "X"}')
        self.assertTrue(mm.decided("u", ALICE))
        self.assertEqual(seen, {"path": "/u/state", "player": ALICE})

    def test_no_result_yet(self):
        self.serve(200, '{"result": null}')
        self.assertFalse(mm.decided("u", ALICE))

    def test_unreachable_is_unknown(self):
        with mock.patch.object(mm, "GAME_URL", "http://127.0.0.1:9/{uuid}"):
            self.assertIsNone(mm.decided("u", ALICE))


class Process(unittest.TestCase):
    def test_sigterm_exits_at_once(self):
        # O processo de verdade: sobe, responde /healthz e sai com 0 no SIGTERM. Fora de um container
        # ele não é o PID 1 e sem o handler morreria com -15: o 0 só vem do handler.
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = dict(os.environ, PORT=str(port), REDIS_URL=REDIS, KUBE_API="http://127.0.0.1:9")
        app_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py")
        proc = subprocess.Popen([sys.executable, app_py], env=env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("o matchmaker não subiu")
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=5), 0)
        finally:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    unittest.main()
