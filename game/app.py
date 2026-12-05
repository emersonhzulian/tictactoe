"""Jogo da velha: uma partida entre dois jogadores, e o processo termina.

Cada partida é um pod (homelab-devops, kubernetes/docs/tictactoe-plan.md). Quem chega aqui já passou
pelo login do lobby: o Envoy põe no header x-player-id o `sub` de quem chama (sobrescrevendo o que o
browser mandou) e só deixa passar os dois jogadores da partida. O jogo confere de novo: compara esse
header com PLAYER_X / PLAYER_O e recusa qualquer outro valor.

A partida acaba quando alguém ganha, dá empate ou o jogador da vez estoura o tempo (MOVE_TIMEOUT
segundos por jogada; o relógio da primeira começa quando o processo sobe). O resultado fica na tela por
RESULT_SECONDS, vai para a termination message do pod (X, O, draw ou timeout: ninguém jogou) e o
processo sai com 0. Um SIGTERM (o Match foi apagado, o Job passou do prazo) encerra na hora, com 143.

Variáveis de ambiente:
    PLAYER_X, PLAYER_O            `sub` de cada jogador (obrigatórias e diferentes)
    PLAYER_X_NAME, PLAYER_O_NAME  nomes no tabuleiro (padrão X e O)
    MOVE_TIMEOUT                  segundos por jogada (padrão 30)
    RESULT_SECONDS                segundos com o resultado na tela antes de sair (padrão 30)
    TERMINATION_LOG               onde escrever o resultado (padrão /dev/termination-log)
    PORT                          porta HTTP (padrão 8080)
"""

import os
import signal
import sys
import threading
import time

from flask import Flask, jsonify, render_template, request

app = Flask(__name__)
app.json.ensure_ascii = False  # mostra "não" em vez de "não" no JSON

# ---------------------------------------------------------------------------
# Lógica do jogo (mesma ideia do exemplo do GeeksforGeeks: 0 = vazio, 1 = X, 2 = O)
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


SYMBOL = {1: "X", 2: "O"}


def other(player):
    return 2 if player == 1 else 1


# ---------------------------------------------------------------------------
# A partida (uma só, em memória) e quem joga
# ---------------------------------------------------------------------------

lock = threading.Lock()  # o waitress atende cada request numa thread; o relógio é outra
config = {}              # preenchido por setup()
game = {}


def setup(player_x, player_o, name_x="X", name_o="O", move_timeout=30, result_seconds=30,
          termination_log="/dev/termination-log", now=None):
    """Começa a partida. O main() chama com as variáveis de ambiente; os testes, com as deles."""
    if not player_x or not player_o or player_x == player_o:
        raise ValueError("PLAYER_X e PLAYER_O são obrigatórios e diferentes")
    now = time.monotonic() if now is None else now
    config.update(
        players={player_x: 1, player_o: 2},
        names={"X": name_x, "O": name_o},
        move_timeout=move_timeout,
        result_seconds=result_seconds,
        termination_log=termination_log,
    )
    game.clear()
    game.update(
        board=create_board(),
        turn=1,                         # quem joga agora: 1 = X, 2 = O
        moves=0,
        result=None,                    # "X", "O", "draw" ou "timeout" quando acaba
        by_timeout=False,               # acabou porque o jogador da vez estourou o tempo
        deadline=now + move_timeout,    # até quando o jogador da vez pode jogar
        finished_at=None,
    )


def player_of(req):
    """1 (X), 2 (O) ou None, pelo header que o Envoy preenche com o `sub` do token."""
    return config["players"].get(req.headers.get("x-player-id", ""))


def finish(result, by_timeout=False, now=None):
    """Encerra a partida e grava o resultado onde o Kubernetes lê a termination message."""
    game["result"] = result
    game["by_timeout"] = by_timeout
    game["finished_at"] = time.monotonic() if now is None else now
    print(f"resultado: {result}" + (" (tempo)" if by_timeout else ""), flush=True)
    try:
        with open(config["termination_log"], "w") as f:
            f.write(result)
    except OSError as e:  # fora do Kubernetes o arquivo pode não existir: só avisa
        print(f"não consegui escrever {config['termination_log']}: {e}", flush=True)


def check_clock(now=None):
    """Quem está na vez e passou do prazo perde; se ninguém jogou ainda, é timeout. Chame com o lock."""
    now = time.monotonic() if now is None else now
    if game["result"] is None and now >= game["deadline"]:
        if game["moves"] == 0:
            finish("timeout", by_timeout=True, now=now)
        else:
            finish(SYMBOL[other(game["turn"])], by_timeout=True, now=now)


def public_state(player, now=None):
    now = time.monotonic() if now is None else now
    return {
        "board": game["board"],
        "turn": game["turn"],
        "moves": game["moves"],
        "result": game["result"],
        "by_timeout": game["by_timeout"],
        "you": SYMBOL[player],
        "names": config["names"],
        "seconds_left": max(0, round(game["deadline"] - now)) if game["result"] is None else 0,
    }


def error(message, status):
    return jsonify({"error": message}), status


# ---------------------------------------------------------------------------
# Rotas (relativas: no cluster o jogo vive em /match/<uuid>/ e o Envoy corta o prefixo)
# ---------------------------------------------------------------------------


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/")
def index():
    player = player_of(request)
    if player is None:
        return "Você não é jogador desta partida.", 403
    return render_template("index.html", symbol=SYMBOL[player], names=config["names"])


@app.get("/state")
def state():
    player = player_of(request)
    if player is None:
        return error("você não é jogador desta partida", 403)
    with lock:
        check_clock()
        return jsonify(public_state(player))


@app.post("/move")
def move():
    player = player_of(request)
    if player is None:
        return error("você não é jogador desta partida", 403)

    data = request.get_json(silent=True) or {}
    row, col = data.get("row"), data.get("col")
    if type(row) is not int or type(col) is not int or not (0 <= row <= 2 and 0 <= col <= 2):
        return error("row e col precisam ser 0, 1 ou 2", 400)

    with lock:
        check_clock()
        if game["result"] is not None:
            return error("a partida acabou", 400)
        if game["turn"] != player:
            return error(f"não é sua vez, é a vez de {SYMBOL[game['turn']]}", 403)
        if game["board"][row][col] != 0:
            return error("essa casa já está ocupada", 400)

        game["board"][row][col] = player
        game["moves"] += 1
        winner = evaluate(game["board"])
        if winner == -1:
            finish("draw")
        elif winner:
            finish(SYMBOL[winner])
        else:
            game["turn"] = other(player)
            game["deadline"] = time.monotonic() + config["move_timeout"]
        return jsonify(public_state(player))


# ---------------------------------------------------------------------------
# Relógio e inicialização
# ---------------------------------------------------------------------------


def clock():
    """Marca o tempo das jogadas e, com o resultado na tela por RESULT_SECONDS, encerra o processo."""
    while True:
        time.sleep(0.5)
        with lock:
            check_clock()
            done = (game["finished_at"] is not None
                    and time.monotonic() >= game["finished_at"] + config["result_seconds"])
        if done:
            print("fim da partida, saindo", flush=True)
            os._exit(0)  # um processo, uma partida: sai mesmo com requests no meio


def main():
    env = os.environ
    try:
        setup(
            env.get("PLAYER_X", ""),
            env.get("PLAYER_O", ""),
            name_x=env.get("PLAYER_X_NAME", "X"),
            name_o=env.get("PLAYER_O_NAME", "O"),
            move_timeout=int(env.get("MOVE_TIMEOUT", "30")),
            result_seconds=int(env.get("RESULT_SECONDS", "30")),
            termination_log=env.get("TERMINATION_LOG", "/dev/termination-log"),
        )
    except ValueError as e:
        sys.exit(str(e))

    port = int(env.get("PORT", "8080"))
    names = config["names"]
    print(f"partida {env.get('MATCH_ID', '-')}: X={names['X']} O={names['O']}, "
          f"{config['move_timeout']} s por jogada, porta {port}", flush=True)

    # No container o Python é o PID 1, e o kernel não aplica a ação padrão de um sinal ao PID 1: sem
    # isto o SIGTERM do Kubernetes é ignorado e o pod fica até o SIGKILL, 30 s depois, contando na quota.
    # 143 = 128 + 15, o código de quem morreu pelo SIGTERM. Sem resultado: o controller já sabe por quê.
    def stop(signum, frame):
        print("SIGTERM, saindo", flush=True)
        os._exit(143)

    signal.signal(signal.SIGTERM, stop)
    threading.Thread(target=clock, daemon=True).start()

    # waitress, um processo só: quando o relógio encerra a partida, o processo inteiro sai (com o
    # gunicorn, a saída de um worker só faria o master subir outro)
    from waitress import serve
    serve(app, host="0.0.0.0", port=port, threads=8)


if __name__ == "__main__":
    main()
