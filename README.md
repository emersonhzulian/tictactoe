# tictactoe

Tic-tac-toe where every match gets its own pod, its own route and its own access rule, created on
demand by a Kubernetes controller. Players log in with OIDC (Authentik) and the gateway (Envoy Gateway)
lets only a match's two players into it. It runs in my homelab, at https://tictactoe.emersonzulian.dev,
deployed by a public, read-only Argo CD (https://argocd.emersonzulian.dev) where matches show up as
they start and disappear when they end.

Work in progress: the game, the controller, the lobby (matchmaker), the security matrix and the bots are
here. Next: the polish.

## Layout

| Folder | What | State |
|---|---|---|
| `game/` | One match: the board, the rules, the moves; who plays comes from the gateway's `x-player-id`, the result goes to the pod's termination message and the process exits (Python, Flask, waitress) | done |
| `controller/` | Turns a `Match` into a running match: the game's Job, a Service, a route and an access rule; follows it in the `Match`'s status and deletes it when it is over (Python, standard library only) | done |
| `matchmaker/` | The lobby: Play, the queue, pairs two players and creates their `Match`, then sends both to it (Python, Flask, waitress, Redis) | done |
| `bot/` | Someone to play at any hour: logs in like a person, clicks Play, moves slowly and at random, rests and queues again; three run in the homelab (BOT-Alice, BOT-Bob, BOT-Chico) and play each other and whoever joins the queue (Python, standard library only) | done |
| `crd/` | The `Match` API: two players, a time per move, a longest duration; the status says where to play and who won | done |
| `security/` | The security matrix, automated: every way in (no session, another player, a forged header, a tampered or expired token, another namespace, a policy that opens the door, a full quota) against the live site (bash, curl, jq) | done |

## Images

`.github/workflows/images.yml` builds each component whose folder changed and pushes it to
`ghcr.io/emersonhzulian/tictactoe/<component>`, tagged `0.1.<run number>` and `sha-<commit>`.
A component's unit tests (`test_*.py`) run first; pull requests run the tests and the build and publish
nothing. The CRD isn't an image: the homelab keeps a copy of `crd/match.yaml` and installs it.
