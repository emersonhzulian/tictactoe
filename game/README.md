# Jogo da velha para 2 jogadores

Servidor Flask bem simples: cada jogador abre a página com o seu código e joga.
Sem login: quem tem o código joga.

## Rodar

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py --x-code gato --o-code rato
```

Abra em dois browsers (ou uma janela normal e uma anônima):

- X: <http://127.0.0.1:5000/?code=gato>
- O: <http://127.0.0.1:5000/?code=rato>

Sem `--x-code` / `--o-code`, o app gera códigos aleatórios e mostra no terminal.
Para jogar de outra máquina da rede: `--host 0.0.0.0`.

## Rodar com Docker

```sh
docker build -t tictactoe .
docker run --rm -p 5000:5000 tictactoe --x-code gato --o-code rato
```

O que vem depois de `tictactoe` substitui os códigos padrão (`gato` / `rato`).
O terminal mostra `http://0.0.0.0:5000/...`, que é o endereço dentro do container;
no browser use `http://127.0.0.1:5000/?code=gato`.

## API (para testar com curl ou com o [requests.http](requests.http))

| Método | Caminho  | Corpo                                  | O que faz              |
|--------|----------|----------------------------------------|------------------------|
| GET    | `/state` |                                        | estado do jogo (JSON)  |
| POST   | `/move`  | `{"code": "gato", "row": 0, "col": 2}` | faz uma jogada         |
| POST   | `/reset` | `{"code": "gato"}`                     | começa uma nova partida|

```sh
curl -X POST localhost:5000/move -H 'Content-Type: application/json' \
  -d '{"code": "gato", "row": 1, "col": 1}'
```

No JSON, `board` usa `0` = vazio, `1` = X, `2` = O. `winner` vale `0` (em andamento),
`1` ou `2` (vencedor) ou `-1` (empate).
