"""Jogo da velha para 2 jogadores, cada um no seu browser.

Baseado no exemplo do GeeksforGeeks (row_win / col_win / diag_win / evaluate),
mas em vez de jogadas aleatórias, cada jogador manda a sua por POST.

Uso:
    python app.py --x-code gato --o-code rato
"""

import argparse
import secrets
import threading

from flask import Flask, jsonify, render_template, request

app = Flask(__name__)
app.json.ensure_ascii = False  # mostra "não" em vez de "não" no JSON

# ---------------------------------------------------------------------------
# Lógica do jogo (mesma ideia do exemplo: 0 = vazio, 1 = X, 2 = O)
# ---------------------------------------------------------------------------


def create_board():
    return [[0, 0, 0] for _ in range(3)]


def row_win(board, player):
    return any(all(cell == player for cell in row) for row in board)


def col_win(board, player):
    return any(all(board[r][c] == player for r in range(3)) for c in range(3))


def diag_win(board, player):
    main = all(board[i][i] == player for i in range(3))
    anti = all(board[i][2 - i] == player for i in range(3))
    return main or anti


def evaluate(board):
    """Retorna 1 ou 2 (vencedor), -1 (empate) ou 0 (jogo continua)."""
    for player in (1, 2):
        if row_win(board, player) or col_win(board, player) or diag_win(board, player):
            return player
    if all(cell != 0 for row in board for cell in row):
        return -1
    return 0


# ---------------------------------------------------------------------------
# Estado do servidor (um único jogo, em memória)
# ---------------------------------------------------------------------------

game = {
    "board": create_board(),
    "turn": 1,    # quem joga agora: 1 = X, 2 = O
    "winner": 0,  # 0 = em andamento, 1/2 = vencedor, -1 = empate
}
lock = threading.Lock()  # o servidor do Flask atende cada request numa thread
codes = {}               # código -> jogador, preenchido no main()

SYMBOL = {1: "X", 2: "O"}


def error(message, status):
    return jsonify({"error": message}), status


# ---------------------------------------------------------------------------
# Rotas
# ---------------------------------------------------------------------------


@app.get("/")
def index():
    code = request.args.get("code", "")
    player = codes.get(code)
    if player is None:
        return "Código inválido. Use /?code=SEU_CODIGO", 403
    return render_template("index.html", code=code, symbol=SYMBOL[player])


@app.get("/state")
def state():
    with lock:
        return jsonify(game)


@app.post("/move")
def move():
    data = request.get_json(silent=True) or {}
    player = codes.get(data.get("code"))
    if player is None:
        return error("código inválido", 403)

    row, col = data.get("row"), data.get("col")
    if type(row) is not int or type(col) is not int or not (0 <= row <= 2 and 0 <= col <= 2):
        return error("row e col precisam ser 0, 1 ou 2", 400)

    with lock:
        if game["winner"] != 0:
            return error("o jogo acabou, faça POST em /reset", 400)
        if game["turn"] != player:
            return error(f"não é sua vez, é a vez de {SYMBOL[game['turn']]}", 403)
        if game["board"][row][col] != 0:
            return error("essa casa já está ocupada", 400)

        game["board"][row][col] = player
        game["winner"] = evaluate(game["board"])
        game["turn"] = 2 if player == 1 else 1
        return jsonify(game)


@app.post("/reset")
def reset():
    data = request.get_json(silent=True) or {}
    if data.get("code") not in codes:
        return error("código inválido", 403)
    with lock:
        game["board"] = create_board()
        game["turn"] = 1
        game["winner"] = 0
        return jsonify(game)


# ---------------------------------------------------------------------------
# Inicialização
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(description="Jogo da velha para 2 jogadores")
    parser.add_argument("--x-code", default=secrets.token_hex(3), help="código do jogador X")
    parser.add_argument("--o-code", default=secrets.token_hex(3), help="código do jogador O")
    parser.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 para aceitar outras máquinas")
    parser.add_argument("--port", type=int, default=5000)
    args = parser.parse_args()

    if args.x_code == args.o_code:
        parser.error("os códigos de X e O precisam ser diferentes")

    codes[args.x_code] = 1
    codes[args.o_code] = 2

    base = f"http://{args.host}:{args.port}"
    print(f"Jogador X: {base}/?code={args.x_code}")
    print(f"Jogador O: {base}/?code={args.o_code}")

    app.run(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
