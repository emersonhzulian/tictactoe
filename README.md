# tictactoe

Tic-tac-toe where every match gets its own pod, its own route and its own access rule, created on
demand by a Kubernetes controller. Players log in with OIDC (Authentik) and the gateway (Envoy Gateway)
lets only a match's two players into it. It runs in my homelab, at https://tictactoe.emersonzulian.dev,
deployed by a public, read-only Argo CD (https://argocd.emersonzulian.dev) where matches show up as
they start and disappear when they end.

Work in progress: today only the game itself is here.

## Layout

| Folder | What | State |
|---|---|---|
| `game/` | One match: the board, the rules, the moves (Python, Flask) | the two-player game, before the on-demand changes |
| `controller/` | Turns a `Match` into a running match: pod, Service, route, access rule (Python, standard library only) | to do |
| `matchmaker/` | The lobby and the queue (Python, Flask, Redis) | to do |
| `crd/` | The `Match` API | to do |

## Images

`.github/workflows/images.yml` builds each component whose folder changed and pushes it to
`ghcr.io/emersonhzulian/tictactoe/<component>`, tagged `0.1.<run number>` and `sha-<commit>`.
