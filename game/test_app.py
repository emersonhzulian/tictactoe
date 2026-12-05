"""Testes do jogo: as regras, quem é quem pelo header x-player-id, as jogadas, o relógio e o SIGTERM.

    python -m unittest -v
"""

import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

import app as game_app
from app import check_clock, create_board, evaluate, game

ALICE = "a" * 64  # um `sub` do Authentik tem 64 caracteres
BOB = "b" * 64
X = {"x-player-id": ALICE}
O = {"x-player-id": BOB}


class Rules(unittest.TestCase):
    def test_in_progress(self):
        self.assertEqual(evaluate(create_board()), 0)

    def test_row_col_diagonals(self):
        for cells in ([(1, 0), (1, 1), (1, 2)], [(0, 2), (1, 2), (2, 2)],
                      [(0, 0), (1, 1), (2, 2)], [(0, 2), (1, 1), (2, 0)]):
            board = create_board()
            for r, c in cells:
                board[r][c] = 2
            self.assertEqual(evaluate(board), 2, cells)

    def test_draw(self):
        board = [[1, 2, 1], [1, 2, 2], [2, 1, 1]]
        self.assertEqual(evaluate(board), -1)


class Match(unittest.TestCase):
    def setUp(self):
        self.log = tempfile.NamedTemporaryFile(delete=False)
        self.log.close()
        game_app.setup(ALICE, BOB, name_x="alice", name_o="bob", move_timeout=30,
                       termination_log=self.log.name)
        self.client = game_app.app.test_client()

    def tearDown(self):
        os.unlink(self.log.name)

    def play(self, headers, row, col):
        return self.client.post("/move", json={"row": row, "col": col}, headers=headers)

    def termination_message(self):
        with open(self.log.name) as f:
            return f.read()

    def test_setup_needs_two_different_players(self):
        for x, o in (("", BOB), (ALICE, ""), (ALICE, ALICE)):
            with self.assertRaises(ValueError):
                game_app.setup(x, o)

    def test_header_maps_to_symbol(self):
        self.assertEqual(self.client.get("/state", headers=X).json["you"], "X")
        self.assertEqual(self.client.get("/state", headers=O).json["you"], "O")
        self.assertEqual(self.client.get("/state", headers=X).json["names"], {"X": "alice", "O": "bob"})

    def test_anyone_else_is_refused(self):
        for headers in ({}, {"x-player-id": "c" * 64}, {"x-player-id": ""}):
            self.assertEqual(self.client.get("/", headers=headers).status_code, 403)
            self.assertEqual(self.client.get("/state", headers=headers).status_code, 403)
            self.assertEqual(self.play(headers, 0, 0).status_code, 403)
        self.assertEqual(game["moves"], 0)

    def test_page_and_healthz(self):
        page = self.client.get("/", headers=O)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Você é O", page.get_data(as_text=True))
        self.assertEqual(self.client.get("/healthz").status_code, 200)  # sem header: é o kubelet

    def test_turns_and_bad_moves(self):
        self.assertEqual(self.play(O, 0, 0).status_code, 403)  # X começa
        self.assertEqual(self.play(X, 3, 0).status_code, 400)
        self.assertEqual(self.client.post("/move", data="x", headers=X).status_code, 400)
        self.assertEqual(self.play(X, 1, 1).status_code, 200)
        self.assertEqual(self.play(X, 0, 0).status_code, 403)  # duas seguidas
        self.assertEqual(self.play(O, 1, 1).status_code, 400)  # casa ocupada
        self.assertEqual(game["turn"], 2)

    def test_x_wins(self):
        for headers, r, c in ((X, 0, 0), (O, 1, 0), (X, 0, 1), (O, 1, 1), (X, 0, 2)):
            self.assertEqual(self.play(headers, r, c).status_code, 200)
        state = self.client.get("/state", headers=O).json
        self.assertEqual((state["result"], state["by_timeout"]), ("X", False))
        self.assertEqual(self.termination_message(), "X")
        self.assertEqual(self.play(O, 2, 2).status_code, 400)  # acabou

    def test_draw(self):
        moves = [(X, 0, 0), (O, 0, 1), (X, 0, 2), (O, 1, 1), (X, 1, 0),
                 (O, 1, 2), (X, 2, 1), (O, 2, 0), (X, 2, 2)]
        for headers, r, c in moves:
            self.assertEqual(self.play(headers, r, c).status_code, 200)
        self.assertEqual(self.termination_message(), "draw")

    def test_nobody_played(self):
        check_clock(now=game["deadline"] - 1)
        self.assertIsNone(game["result"])
        check_clock(now=game["deadline"])
        self.assertEqual((game["result"], game["by_timeout"]), ("timeout", True))
        self.assertEqual(self.termination_message(), "timeout")

    def test_player_on_turn_loses_on_time(self):
        self.play(X, 1, 1)  # agora é a vez de O, com um prazo novo
        check_clock(now=game["deadline"])
        self.assertEqual((game["result"], game["by_timeout"]), ("X", True))
        self.assertEqual(self.termination_message(), "X")


class Process(unittest.TestCase):
    def test_sigterm_exits_at_once(self):
        # O processo de verdade: sobe, responde /healthz e sai com 143 no SIGTERM. Fora de um container
        # ele não é o PID 1 e sem o handler morreria com -15: o 143 só vem do handler.
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, PLAYER_X=ALICE, PLAYER_O=BOB, PORT=str(port),
                       TERMINATION_LOG=os.path.join(tmp, "termination-log"))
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
                    self.fail("o jogo não subiu")
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=5), 143)
            finally:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    unittest.main()
