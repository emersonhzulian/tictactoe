# Controller: um Match vira uma partida

Um controller do Kubernetes escrito só com a biblioteca padrão do Python: sem kopf, sem cliente do
Kubernetes. Cada chamada à API é um request HTTP comum, impresso no log, que dá para repetir com curl.
Tem as peças de qualquer controller (watchers, fila de trabalho, um worker, reconcile) num arquivo só,
[controller.py](controller.py).

## O que ele faz

O matchmaker cria um `Match` ([../crd/match.yaml](../crd/match.yaml)) com os dois jogadores. O controller
cria os filhos, todos com o nome `match-<uuid>` e com o `Match` como dono (quando ele some, o garbage
collector apaga o resto):

| Filho | O que é |
|---|---|
| Job | o pod do jogo ([../game/](../game/)), com os jogadores nas variáveis de ambiente; uma tentativa só (`backoffLimit: 0`), no máximo `maxDurationSeconds` |
| Service | na frente do pod, porta 8080 |
| HTTPRoute | `/match/<uuid>` no host do jogo, com o prefixo cortado (`/match/<uuid>/state` chega como `/state`) |
| SecurityPolicy | o access token do cookie do login do lobby (`jwt`), e só os `sub` dos dois jogadores passam (`authorization`); o Envoy põe o `sub` de quem chama em `x-player-id` |

E acompanha a partida no status do `Match`:

| `phase` | Quando |
|---|---|
| `Pending` | criando; o pod ainda não está pronto, ou a rota e a política ainda não foram aceitas pelo Envoy Gateway. Mais de 60 s assim: `Failed` |
| `Ready` | dá para jogar em `url` (`/match/<uuid>/`) |
| `Finished` | o jogo terminou: `result` é `X`, `O`, `draw` ou `timeout` (ninguém jogou), lido da termination message do pod |
| `Failed` | o jogo caiu, o Job passou do prazo ou não ficou pronto; `message` diz o motivo |

30 s depois de `Finished` ou `Failed` (`finishedAt`) o controller apaga o `Match`. Um `Match` com mais de
`maxDurationSeconds` + 60 s é apagado de qualquer jeito.

## Como funciona

```
┌────────────┐  eventos   ┌──────────────┐  chave "<uuid>"   ┌───────────┐
│  watchers  │ ─────────► │ fila de      │ ────────────────► │ reconcile │
│ (2 threads)│            │ trabalho     │ ◄── "de novo em   │ (1 worker)│
└────────────┘            └──────────────┘      N segundos"  └───────────┘
```

- **Watchers:** LIST e depois WATCH dos `Match`es e dos pods com o label
  `tictactoe.emersonzulian.dev/match` (o dono de um pod é o Job; o uuid vem do label). Tudo num
  namespace só.
- **Fila:** cada chave aparece uma vez, com a hora em que fica pronta. Eventos repetidos viram um
  reconcile só.
- **Reconcile:** lê o `Match`, cria os filhos que faltam (`GET`, e `POST` se deu 404; nunca altera: o
  spec de um `Match` não muda), calcula o status a partir dos filhos e só escreve quando muda (escrever
  o status gera outro evento). Devolve quando quer olhar de novo: a cada 2 s enquanto `Pending` (o
  Envoy Gateway aceita a rota sem evento que a gente assista), 30 s depois do fim para apagar.
- **Erros:** a chave volta para a fila em 2, 4, 8... até 60 s.
- Uma réplica só (`strategy: Recreate`): não tem eleição de líder.
- **SIGTERM:** sai na hora, com 0. No container o Python é o PID 1, e o kernel não aplica a ação padrão
  de um sinal ao PID 1: sem o handler o pod esperaria o SIGKILL, 30 s depois. Sair no meio de um
  reconcile não estraga nada: o próximo controller recomeça do que está na API.

## Variáveis de ambiente

| Variável | O que é | Padrão |
|---|---|---|
| `GAME_TAG` | a versão da imagem do jogo | obrigatória |
| `GAME_IMAGE` | a imagem do jogo, sem a tag | `ghcr.io/emersonhzulian/tictactoe/game` |
| `PUBLIC_HOST` | o host das rotas | `tictactoe.emersonzulian.dev` |
| `GATEWAY_NAMESPACE`, `GATEWAY_NAME`, `GATEWAY_SECTION` | o Gateway das rotas | `network`, `portfolio`, `https` |
| `ISSUER`, `AUDIENCE` | o emissor e o público do token (o JWKS é `<ISSUER>jwks/`) | `https://auth.emersonzulian.dev/application/o/tictactoe/`, `tictactoe` |
| `ACCESS_COOKIE` | o cookie do access token, o mesmo do `oidc` do lobby | `tictactoe-access` |
| `NAMESPACE` | onde ele trabalha | o da ServiceAccount (fora do cluster, `tictactoe`) |
| `KUBE_API` | a API, fora do cluster | `http://127.0.0.1:8001` |

## Permissões

Uma Role no namespace basta: `matches` get/list/watch/delete e `matches/status` patch; `pods`
list/watch; `jobs`, `services`, `httproutes` e `securitypolicies` get/create. No homelab elas vêm do
admin, junto com a saída de rede até a API (homelab-devops, `kubernetes/docs/tictactoe-plan.md`).

## Rodar fora do cluster

```sh
kubectl proxy --port=8001   # num terminal: cuida da autenticação
GAME_TAG=0.1.4 python controller.py
```

Com o `kubectl proxy` ele age com as permissões de quem está logado no `kubectl`, não com as da Role.

## Testes

```sh
python -m unittest -v
```

Sem cluster: uma API de mentira em memória faz o papel do Kubernetes. Os filhos que ele monta, cada
passo do status (criando, pronto, resultado, falhas, prazo) e a fila. E o processo de verdade, para o
SIGTERM. O CI roda antes de publicar a imagem.
