# Matchmaker: o lobby

O site em `/`: o botão Jogar, a fila e o caminho até a partida. Flask, waitress e o Redis para a fila.
Quando junta dois jogadores, cria um `Match` ([../crd/match.yaml](../crd/match.yaml)) na API do
Kubernetes, com um request HTTP comum, como o [controller](../controller/): sem cliente do Kubernetes. O
controller transforma o `Match` numa partida e escreve no status quando dá para jogar.

Não tem login próprio: o login é do Envoy, na frente do lobby (OIDC com o Authentik). O Envoy põe no
header `x-player-id` o `sub` de quem chama e em `x-player-name` o nome de usuário, sobrescrevendo o que
o browser mandou. Sem eles: 401.

## Como funciona

```
Jogar ──► fila (Redis) ──► dois jogadores ──► POST Match ──► controller ──► status Ready + url
                                                                                   │
browser ◄── "ready" + url ◄── GET status (a cada 1 s) ◄── GET Match ◄──────────────┘
```

- **Fila:** `tictactoe:queue`, um sorted set de `sub` pela hora em que entraram. O estado de cada
  jogador fica em `tictactoe:player:<sub>`:

  | Valor | Quando |
  |---|---|
  | `waiting` | na fila. TTL 15 s, renovado a cada consulta de status: quem fecha a aba sai sozinho |
  | `match:<uuid>` | numa partida (TTL 15 min) |
  | `full` / `failed` | a partida não foi criada (a quota do namespace cheia, ou outro erro): um aviso por 10 s |

- **Par:** cada consulta de status de quem espera tenta formar um par. Um script Lua pega os dois mais
  antigos que ainda esperam e marca os dois `match:<uuid>`, de uma vez: o Redis roda o script inteiro
  sem nada no meio, então duas consultas ao mesmo tempo (ou duas réplicas) nunca formam dois pares com o
  mesmo jogador. Entrar, renovar e sair da fila também são scripts, pelo mesmo motivo. O mais antigo
  joga de X e começa.
- **Match:** quem formou o par cria o `Match`, com o Deployment `matchmaker` como dono (o Argo CD mostra
  cada partida debaixo dele). Se a API recusa, os dois voltam para o lobby com o aviso.
- **Status:** para `match:<uuid>`, lê o `Match`: `Pending` é `starting`, `Ready` é `ready` com a `url`,
  `Finished` / `Failed` e um `Match` que já sumiu voltam a `idle`. Um `Match` que ainda não existe nos
  primeiros 15 s depois do par está sendo criado: `starting`.
- **Já tem resultado:** o jogo fica 30 s no ar mostrando o placar, e o `Match` só vira `Finished` quando
  o pod sai. Enquanto `Ready`, o lobby pergunta ao próprio jogo (`/state` no Service `match-<uuid>`, por
  dentro do namespace, como o jogador): com resultado, para o lobby a partida acabou. Sem isso, quem
  clica "Voltar ao lobby" logo depois do fim seria mandado de novo para o tabuleiro.
- **O jogo já saiu:** entre o processo sair e o controller ver o pod terminar (cerca de 1 s) o `Match`
  ainda está `Ready` e o jogo não responde. É a hora em que o tabuleiro, sem resposta, volta ao lobby: o
  status diz `starting` (a página pergunta de novo em 1 s) até o `Match` virar `Finished`. Quem clica
  Jogar nessa hora entra na fila no mesmo clique.
- **Jogar de novo:** o Jogar primeiro acerta o estado (uma partida que já acabou é esquecida) e entra na
  fila no mesmo clique.
- **Ir para a partida:** `Ready` quer dizer que o Envoy Gateway aceitou a rota, não que o Envoy já a
  tem: por um instante a partida ainda responde 404 ou 403. A página só vai quando `<url>healthz` dá
  200.
- **Fim:** a rota da partida some com ela, e `/match/<uuid>/...` cai aqui: 404 "Partida encerrada". O
  tabuleiro, sem resposta, volta para o lobby.

## API

| Método | Caminho | O que faz |
|---|---|---|
| GET | `/` | o lobby |
| POST | `/api/queue` | entra na fila (ou devolve a partida em que já está) |
| DELETE | `/api/queue` | sai da fila (uma partida já criada não se cancela) |
| GET | `/api/queue/status` | `idle`, `waiting`, `starting` ou `ready` + `url`; `idle` pode trazer um aviso em `message` |
| GET | `/api/me` | quem está logado; passando pelo login do lobby, renova a sessão (o tabuleiro chama quando leva 401) |
| GET | `/match/*` | 404 "Partida encerrada" |
| GET | `/healthz` | `ok` |

## Variáveis de ambiente

| Variável | O que é | Padrão |
|---|---|---|
| `REDIS_URL` | o Redis | `redis://redis:6379/0` |
| `GAME_URL` | o jogo de uma partida, por dentro do namespace (`{uuid}` vira o da partida) | `http://match-{uuid}:8080` |
| `DEPLOYMENT` | o Deployment deste matchmaker, dono dos Matches | `matchmaker` |
| `NAMESPACE` | onde ficam os Matches | o da ServiceAccount (fora do cluster, `tictactoe`) |
| `KUBE_API` | a API, fora do cluster | `http://127.0.0.1:8001` |
| `PORT` | porta HTTP | `8080` |

## Permissões

`matches` get/create e `deployments` get (só o `matchmaker`, para o uid do dono). No homelab elas vêm do
admin, junto com a saída de rede até a API (homelab-devops, `kubernetes/docs/tictactoe-plan.md`).

## Rodar fora do cluster

```sh
docker run -d --rm -p 6379:6379 redis:8.10.3
kubectl proxy --port=8001   # num terminal: cuida da autenticação
pip install -r requirements.txt
REDIS_URL=redis://localhost:6379/0 python app.py
```

Sem o Envoy na frente, os headers vão à mão (`x-player-id`, `x-player-name`), com o curl ou uma extensão
de browser.

## Testes

```sh
docker run -d --rm -p 6379:6379 redis:8.10.3
python -m unittest -v
```

Com um Redis de verdade (os scripts Lua são o que mais importa testar; o banco 15 é apagado a cada
teste, `TEST_REDIS_URL` muda o endereço) e uma API do Kubernetes de mentira, em memória: quem chama, a
fila, o par, o Match criado, cada estado do lobby (o jogo já com resultado também), jogar de novo, a
quota cheia, o Redis fora do ar, a pergunta ao jogo (contra um servidor HTTP local) e o SIGTERM. O CI
roda antes de publicar a imagem.
