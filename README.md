# tictactoe

[![images](https://github.com/emersonhzulian/tictactoe/actions/workflows/images.yml/badge.svg)](https://github.com/emersonhzulian/tictactoe/actions/workflows/images.yml)

Tic-tac-toe where every match gets its own pod, its own route and its own access rule, created on
demand by a Kubernetes controller and gone a minute after the game ends. Players log in once with OIDC
(Authentik); the gateway (Envoy Gateway) lets only a match's two players into it, and the game itself
never sees a token. It runs in my homelab, deployed by a public, read-only Argo CD.

- **Play:** https://tictactoe.emersonzulian.dev. Sign up with a username and a password (no e-mail) and
  click Play. Three bots (BOT-Alice, BOT-Bob, BOT-Chico) play all day, so one of them is usually
  waiting in the queue to take you on.
- **Watch:** [the Argo CD tree](https://argocd.emersonzulian.dev/applications/portfolio-argocd/portfolio?view=tree).
  Each match shows up under the matchmaker as a `Match` with its Job, Service, HTTPRoute and
  SecurityPolicy, and disappears after it ends. The bots keep it busy.

## How it works

```mermaid
flowchart LR
    player([Browser]) -->|HTTPS| cf[Cloudflare] -->|tunnel| envoy
    bots([3 bots]) -->|inside the cluster,<br/>same TLS names| envoy
    envoy -.->|login| authentik[Authentik<br/>OIDC]
    subgraph ns [namespace tictactoe]
        mm[matchmaker<br/>lobby and queue] --> redis[(Redis)]
        mm -->|creates| match[[Match]]
        controller -->|watches| match
        controller -->|creates, owned by the Match| children[Job · Service ·<br/>HTTPRoute · SecurityPolicy]
        children --- game[game pod<br/>one per match]
    end
    envoy[Envoy Gateway<br/>login · token · per-match rule] -->|/| mm
    envoy -->|"/match/{uuid}/"| game
```

1. **The lobby** (`/`) is behind the gateway's OIDC login. Envoy checks the access token and passes the
   player's `sub` and username to the matchmaker in headers it overwrites, so a client can't forge them.
2. **Play** puts the player in a Redis queue. When there are two, the matchmaker creates a `Match`, a
   custom resource with the two players, owned by its own Deployment (that is how Argo CD shows it).
3. **The controller** sees the `Match` and creates its children: a Job running the game, a Service, an
   HTTPRoute for `/match/<uuid>/` and a SecurityPolicy that admits the lobby's token and only those two
   `sub`s. When the pod is ready and Envoy has accepted the route and the policy, the `Match` turns
   `Ready` with its URL, usually 2 to 5 s after Play.
4. **The board** polls `/match/<uuid>/state` every second. The game maps the caller's `sub` to X or O;
   30 s per move, and the player on turn who runs out loses.
5. **The end:** the game writes the result to its termination message, keeps it on the board for 30 s
   and exits. The controller copies it into the `Match` (`Finished`) and deletes it 30 s later; the
   garbage collector takes the children with it. The route is gone, so the match's URL now answers the lobby's
   404.

```mermaid
sequenceDiagram
    participant B as Browser
    participant E as Envoy
    participant M as matchmaker
    participant K as Kubernetes API
    participant C as controller
    participant G as game pod
    B->>E: POST /api/queue (session cookie)
    E->>M: x-player-id = the token's sub
    M->>K: create Match (X and O)
    K-->>C: watch event
    C->>K: Job, Service, HTTPRoute, SecurityPolicy
    C->>K: status: Ready, url
    B->>E: GET /api/queue/status
    E->>M: x-player-id
    M-->>B: ready, /match/{uuid}/
    B->>E: GET /match/{uuid}/state
    E->>G: only the two players' sub
    G-->>C: result (termination message), exit
    C->>K: Finished, deleted 30 s later
```

## Security

Every way in, tested against the live site by [security/matrix.sh](security/matrix.sh) (last clean
run: 2026-12-08):

| # | Scenario | Expected | Stopped by |
|---|---|---|---|
| 1 | No session, lobby | redirected to Authentik's login | the lobby's `oidc` (Envoy) |
| 2 | No session, a match | 401 | the match's `jwt` (Envoy) |
| 3 | Logged in, not a player of that match | 403 | the match's `authorization` (Envoy), and the game again |
| 4 | A player | 200, the game gets the caller's `sub` | |
| 5 | A player sending the other's `sub` in `x-player-id` | the game gets the caller's own `sub` | Envoy overwrites the header from the token |
| 6 | The access token expires (5 min) mid-match | 401; after one lobby request, 200 | the `jwt`; the lobby's `oidc` renews with the refresh token |
| 7 | A tampered token (another `sub`, or the signature) | 401 | the `jwt` (Authentik's public key) |
| 8 | A pod in another namespace calling a match's Service | dropped | the tenant's network policy (Cilium) |
| 9 | A finished match | 404 from the lobby | the route is gone with the match |
| 10 | A SecurityPolicy with `extAuth` or another issuer | refused | the cluster admin's ValidatingAdmissionPolicy |
| 11 | More matches than the quota | the `Match` is refused; the lobby says the tables are full | the namespace's ResourceQuota |

The app is a tenant of the cluster, not its admin. The CRD, the controller's and matchmaker's
ServiceAccounts and Roles, the admission policy, the quota and the network exceptions are the admin's.
The app's own manifests are applied by an Argo CD that holds only the tenant's role.

- The controller may create SecurityPolicies, so an admission policy checks every one. Each must target
  an HTTPRoute, trust only Authentik as issuer, and have no `extAuth` and no `backendRefs`. A broken-into
  controller can still only write harmless policies.
- The quota caps simultaneous matches at 10, and with them how much config the shared Envoy has to
  rebuild.

## Decisions

| Decision | Why | Cost |
|---|---|---|
| One pod per match | Isolation, and a lifecycle you can watch: born on Play, gone after the end | 2 to 5 s to start; every match rebuilds Envoy's config (capped by the quota) |
| Authorization at the gateway, generated per match | The game never handles a token; a forged header is overwritten before it gets there | One HTTPRoute and one SecurityPolicy per match |
| One login, on the lobby | Matches reuse the lobby's access token from its cookie (`jwt`), so a match opens with no new login | Tokens last 5 min; on a 401 the board asks the lobby, which renews them |
| A raw controller: Python's standard library, no Kubernetes client, no framework | Every API call is a plain HTTP request you can read in the log and replay with curl; the whole controller is one file | No leader election: one replica, `Recreate` |
| Polling, not WebSockets | Every request passes the gateway's checks; nothing to keep open | One request per second per player |
| Redis with Lua scripts for the queue | Pairing is atomic, so the matchmaker could run more replicas | One more component |
| Bots through the front door | They log in like a person and pass the same checks; the matchmaker and the game don't know they are bots | They connect to the gateway inside the cluster, with the same TLS names as the public site |
| Matches owned by the matchmaker's Deployment | Argo CD shows them live in its tree | Deleting that Deployment deletes every running match |

Known limits, accepted for now:
- Inside the namespace any pod can reach the game pods. They are all the game's own code.
- The bots' way to the gateway skips Cloudflare, so a pod with their label could pick its own rate-limit
  bucket.

Next:
- a token per match issued by the matchmaker;
- spectators;
- only Envoy reaching the game pods.

## Layout

| Folder | What |
|---|---|
| [`game/`](game/) | One match: the board, the rules, the moves. Who plays comes from the gateway's `x-player-id`; the result goes to the pod's termination message and the process exits. Python, Flask, waitress. |
| [`controller/`](controller/) | Turns a `Match` into a running match and follows it in its status: watchers, a work queue, reconcile. Python, standard library only. |
| [`matchmaker/`](matchmaker/) | The lobby: Play, the queue, pairs two players, creates their `Match` and sends both to it. Python, Flask, waitress, Redis. |
| [`bot/`](bot/) | A player at any hour: logs in like a person, clicks Play, moves slowly and at random, rests and queues again. Python, standard library only. |
| [`crd/`](crd/) | The `Match` API: two players, a time per move, a longest duration; the status says where to play and who won. |
| [`security/`](security/) | The security matrix above, automated against the live site. bash, curl, jq. |

Each folder's README (in Portuguese) explains how it works and how to run it on its own. The unit tests
are standard library `unittest`, run with `python -m unittest -v` in each folder. The matchmaker's need
a Redis.

## Images

`.github/workflows/images.yml` builds each component whose folder changed and pushes it to
`ghcr.io/emersonhzulian/tictactoe/<component>`, tagged `0.1.<run number>` and `sha-<commit>`.
A component's unit tests (`test_*.py`) run first; pull requests run the tests and the build and publish
nothing. The CRD isn't an image: the homelab keeps a copy of `crd/match.yaml` and installs it.

## Where it runs

A two-node Kubernetes homelab (one control plane, one worker):
- Talos;
- Flux for the platform;
- Cilium for the network;
- Envoy Gateway for the edge, behind a Cloudflare tunnel;
- OpenBao with External Secrets for the secrets.

The tic-tac-toe lives there as a tenant of the portfolio, next to Authentik. Its manifests are in the
homelab's repository, which is private, and the public Argo CD above shows them live.
