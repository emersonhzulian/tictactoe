# Jogo da velha: uma partida

Servidor Flask bem simples que joga **uma** partida entre dois jogadores e termina. No cluster cada
partida é um pod, criado sob demanda pelo controller (veja o README da raiz).

Não tem login: quem chega aqui já passou pelo do lobby. O Envoy põe no header `x-player-id` o `sub` de
quem chama (sobrescrevendo o que o browser mandou) e só deixa passar os dois jogadores da partida. O jogo
confere de novo: `x-player-id` igual a `PLAYER_X` joga de X, igual a `PLAYER_O` joga de O, qualquer outro
valor leva 403.

A partida acaba quando alguém ganha, dá empate ou o jogador da vez estoura o tempo (`MOVE_TIMEOUT`
segundos por jogada; o relógio da primeira começa quando o processo sobe). Aí o resultado fica na tela
por `RESULT_SECONDS`, vai para a termination message do pod e o processo sai com 0. O resultado é uma
palavra: `X`, `O`, `draw` ou `timeout` (ninguém jogou).

Um SIGTERM (o `Match` foi apagado, o Job passou do prazo) encerra na hora, com 143 e sem resultado. No
container o Python é o PID 1, e o kernel não aplica a ação padrão de um sinal ao PID 1: sem o handler o
pod esperaria o SIGKILL, 30 s depois.

## Variáveis de ambiente

| Variável | O que é | Padrão |
|---|---|---|
| `PLAYER_X`, `PLAYER_O` | `sub` de cada jogador | obrigatórias e diferentes |
| `PLAYER_X_NAME`, `PLAYER_O_NAME` | nomes no tabuleiro | `X`, `O` |
| `MOVE_TIMEOUT` | segundos por jogada | `30` |
| `RESULT_SECONDS` | segundos com o resultado na tela antes de sair | `30` |
| `TERMINATION_LOG` | onde escrever o resultado | `/dev/termination-log` |
| `PORT` | porta HTTP | `8080` |
| `MATCH_ID` | só para o log | |

## Rodar

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
PLAYER_X=alice-id PLAYER_O=bob-id PLAYER_X_NAME=alice PLAYER_O_NAME=bob \
  TERMINATION_LOG=/tmp/resultado python app.py
```

Sem o Envoy na frente, o header vai à mão: com uma extensão de browser que adiciona headers, ou pelo
curl / [requests.http](requests.http). Fora do Kubernetes `/dev/termination-log` não existe: use
`TERMINATION_LOG`.

## Rodar com Docker

```sh
docker build -t tictactoe-game .
docker run --rm -p 8080:8080 -e PLAYER_X=alice-id -e PLAYER_O=bob-id \
  -e PLAYER_X_NAME=alice -e PLAYER_O_NAME=bob -e TERMINATION_LOG=/tmp/resultado tictactoe-game
```

## API

Todas pedem `x-player-id` de um dos jogadores, menos `/healthz`.

| Método | Caminho | Corpo | O que faz |
|---|---|---|---|
| GET | `/` | | o tabuleiro |
| GET | `/state` | | estado da partida (JSON) |
| POST | `/move` | `{"row": 0, "col": 2}` | faz uma jogada |
| GET | `/healthz` | | a sonda de início do pod (o controller), e a página do lobby antes de entrar |

```sh
curl -X POST localhost:8080/move -H 'x-player-id: alice-id' -H 'Content-Type: application/json' \
  -d '{"row": 1, "col": 1}'
```

No JSON, `board` usa `0` = vazio, `1` = X, `2` = O; `turn` é `1` ou `2`; `you` é o símbolo de quem
pergunta; `result` fica `null` até o fim; `seconds_left` é o tempo da jogada da vez.

Os caminhos da página são relativos (`state`, `move`): no cluster a partida vive em `/match/<uuid>/` e o
Envoy corta o prefixo. Quando o token do lobby vence, o Envoy responde 401; a página chama `/api/me` no
lobby (que renova a sessão) e tenta de novo. Quando a partida some, a página volta ao lobby (`/`).

## Testes

```sh
python -m unittest -v
```

As regras, quem é quem pelo header, as jogadas, o relógio e, com o processo de verdade, o SIGTERM. O CI
roda antes de publicar a imagem.
