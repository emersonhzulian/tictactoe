# A matriz de segurança

[matrix.sh](matrix.sh) ataca o site de verdade (https://tictactoe.emersonzulian.dev) com três contas de
teste e confere, linha por linha, que cada tentativa dá no que tem de dar. Bash, curl e jq; o `kubectl`
do admin do cluster para as linhas que mexem no cluster.

| # | Cenário | Esperado | Quem barra |
|---|---|---|---|
| 1 | Sem sessão, no lobby | 302 para o login do Authentik | o `oidc` do lobby (Envoy) |
| 2 | Sem sessão, em `/match/<uuid>/` | 401 | o `jwt` da partida (Envoy) |
| 3 | Logado, mas não é jogador da partida | 403 | o `authorization` da partida (Envoy), e o jogo de novo |
| 4 | Um jogador | 200; o jogo recebe o `sub` de quem chama | |
| 5 | Um jogador mandando o `sub` do outro em `x-player-id` | o jogo recebe o próprio `sub` | o `claimToHeaders` do Envoy sobrescreve o header |
| 6 | O access token vence (5 min) no meio da partida | 401; depois de um request ao lobby, 200 | o `jwt`; o `oidc` do lobby renova com o refresh token |
| 7 | Token adulterado (o `sub` trocado, ou a assinatura) | 401 | o `jwt` (a chave pública do Authentik) |
| 8 | Um pod de outro namespace chamando o Service de uma partida | bloqueado (e de dentro, 200) | a rede do tenant (Cilium) |
| 9 | Uma partida que acabou | 404 do lobby | a rota some com a partida |
| 10 | Uma SecurityPolicy com `extAuth` ou outro emissor | recusada | a ValidatingAdmissionPolicy do admin |
| 11 | Mais partidas que a quota | o `Match` é recusado; o lobby avisa | a ResourceQuota do namespace |

## Como cada linha é feita

- **Login:** como um browser. O fluxo do Authentik (usuário, senha) pela API dele, depois a ida e
  volta do OIDC do lobby: o Envoy manda para o Authentik, o Authentik devolve o código, o Envoy troca
  por tokens e grava os cookies. O access token fica no cookie `tictactoe-access`, como no browser.
- **A partida:** alice e bob clicam Jogar pela API do lobby e esperam a mesma URL, como a página.
- **5:** alice manda `x-player-id` com o `sub` do bob; o jogo responde que ela é X.
- **7:** o payload do token da alice com o `sub` do bob (a assinatura dela), e o token dela com um
  caractere da assinatura trocado.
- **8:** um pod de vida curta em `portfolio` (o outro namespace do mesmo tenant), com a imagem do jogo,
  chama `http://match-<uuid>.tictactoe.svc:8080/healthz`: tem de estourar o tempo. O mesmo request de
  dentro de `tictactoe` (o matchmaker) dá 200: o controle.
- **9:** alice e bob jogam até o fim; o caminho da partida passa a responder 404 "Partida encerrada".
- **10:** `--dry-run=server` com a ServiceAccount do controller (que pode criar SecurityPolicies): a
  VAP `tictactoe-security-policy` recusa as duas.
- **11:** `Match`es de enchimento até o limite da quota (com jogadores de mentira), alice e bob clicam
  Jogar, e o lobby responde "mesas ocupadas". Os de enchimento são apagados em seguida.
- **6:** pelo lobby a partida teria 30 s por jogada, e o tabuleiro enche antes dos 5 min. Então um
  `Match` à mão com 120 s por jogada, mantido vivo com uma jogada a cada 90 s até o token da alice
  vencer.

Tudo o que o script cria no cluster tem o label `app.kubernetes.io/managed-by=security-matrix` e é
apagado no fim, mesmo se ele parar no meio. Nenhum token ou senha aparece na saída.

## Rodar

```sh
ALICE_PASSWORD=... BOB_PASSWORD=... CAROL_PASSWORD=... ./matrix.sh
```

| Variável | O que é | Padrão |
|---|---|---|
| `ALICE_PASSWORD`, `BOB_PASSWORD`, `CAROL_PASSWORD` | as senhas das contas de teste (no homelab, no OpenBao) | obrigatórias |
| `KUBECTL` | o `kubectl` do admin, para as linhas 6, 8, 10 e 11; sem ele, elas são puladas | |
| `HOST`, `AUTH` | o jogo e o Authentik | `tictactoe.emersonzulian.dev`, `auth.emersonzulian.dev` |
| `NS`, `OTHER_NS` | o namespace do jogo e o outro, da linha 8 | `tictactoe`, `portfolio` |
| `CURL_OPTS` | opções a mais para o curl (um `--resolve`, por exemplo) | |

Uma rodada completa leva uns 7 minutos: a linha 6 espera o token vencer. No fim sai a tabela, em
Markdown; o código de saída é o número de linhas que falharam.
