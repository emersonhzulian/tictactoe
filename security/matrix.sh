#!/usr/bin/env bash
# A matriz de segurança do jogo da velha, contra o site de verdade: cada linha é um ataque (ou um uso
# normal) e o que tem de acontecer. Veja o README.md ao lado.
#
#   ALICE_PASSWORD=... BOB_PASSWORD=... CAROL_PASSWORD=... ./matrix.sh
#   KUBECTL="kubectl --context admin@homelab" ALICE_PASSWORD=... ./matrix.sh   # todas as linhas
#
# Três contas de teste: alice e bob jogam, carol não é jogadora. Sem KUBECTL, as linhas que precisam do
# admin do cluster (6, 8, 10, 11) são puladas. Nenhum token ou senha aparece na saída.
set -uo pipefail

HOST=${HOST:-tictactoe.emersonzulian.dev}
AUTH=${AUTH:-auth.emersonzulian.dev}
NS=${NS:-tictactoe}              # onde o jogo roda
OTHER_NS=${OTHER_NS:-portfolio}  # outro namespace, de onde um pod tenta chamar uma partida
KUBECTL=${KUBECTL:-}
read -r -a CURL_EXTRA <<< "${CURL_OPTS:-}"  # por exemplo --resolve, se o DNS daqui não serve
APP=https://$HOST
: "${ALICE_PASSWORD:?falta ALICE_PASSWORD}" "${BOB_PASSWORD:?falta BOB_PASSWORD}" "${CAROL_PASSWORD:?falta CAROL_PASSWORD}"

WORK=$(mktemp -d)
LABEL=app.kubernetes.io/managed-by=security-matrix  # o que o script cria no cluster, apagado no fim
declare -A RESULT
FAILED=0
URL=

# ---------------------------------------------------------------------------------------------------
# Ferramentas
# ---------------------------------------------------------------------------------------------------

c() { curl -sS -m 20 "${CURL_EXTRA[@]}" "$@"; }
code() { c -o /dev/null -w '%{http_code}' "$@"; }
as() { local who=$1; shift; c -b "$WORK/$who.jar" -c "$WORK/$who.jar" "$@"; }  # com a sessão de <who>
k() { $KUBECTL "$@"; }
uuid() { cat /proc/sys/kernel/random/uuid; }
log() { printf '  %s\n' "$*"; }

# result <linha> <cenário> <esperado> <veio> <0 = passou>
result() {
  local mark=✓
  [ "$5" = 0 ] || { mark=✗; FAILED=$((FAILED + 1)); }
  printf '%s %s. %s: %s (veio: %s)\n' "$mark" "$1" "$2" "$3" "$4"
  RESULT[$1]="| $1 | $2 | $3 | $4 | $mark |"
}
skip() {
  printf '– %s. %s: pulada (precisa de KUBECTL)\n' "$1" "$2"
  RESULT[$1]="| $1 | $2 | $3 | pulada: precisa do admin | – |"
}

# O access token no cookie do lobby (um JWT): as partes, para ler o exp e para adulterar
token() { awk '$6=="tictactoe-access"{print $7}' "$WORK/$1.jar"; }
b64url_decode() { local x=${1//-/+}; x=${x//_//}; while (( ${#x} % 4 )); do x+==; done; printf '%s' "$x" | base64 -d; }
b64url_encode() { base64 | tr -d '\n=' | tr '+/' '-_'; }
expires_in() { echo $(( $(b64url_decode "$(token "$1" | cut -d. -f2)" | jq .exp) - $(date +%s) )); }

# Uma partida, com a sessão de <who>, como o tabuleiro: com 401, uma chamada ao lobby renova o token
game() {
  local who=$1 path=$2; shift 2
  local out; out=$(as "$who" -w '\n%{http_code}' "$@" "$APP$URL$path")
  if [ "${out##*$'\n'}" = 401 ]; then
    as "$who" -o /dev/null "$APP/api/me"
    out=$(as "$who" -w '\n%{http_code}' "$@" "$APP$URL$path")
  fi
  printf '%s' "$out"
}
move() { game "$1" move -H 'Content-Type: application/json' -d "{\"row\":$2,\"col\":$3}" | tail -n1; }

# ---------------------------------------------------------------------------------------------------
# Login como um browser: o fluxo do Authentik (usuário, senha), depois a ida e volta do OIDC do lobby
# (o Envoy manda para o Authentik, o Authentik devolve o código, o Envoy troca por tokens e grava os
# cookies). No fim o cookie jar tem a sessão do lobby: o access token em tictactoe-access.
# ---------------------------------------------------------------------------------------------------

login() {
  local who=$1 pw=$2 jar=$WORK/$1.jar flow out url slug
  rm -f "$jar"
  flow="https://$AUTH/api/v3/flows/executor/default-authentication-flow/?query="
  post() {
    c -L -b "$jar" -c "$jar" -H 'Content-Type: application/json' -H "Referer: https://$AUTH/" \
      -H "X-authentik-CSRF: $(awk '$6=="authentik_csrf"{print $7}' "$jar")" --data @- "$flow"
  }
  out=$(c -L -b "$jar" -c "$jar" "$flow")
  for _ in 1 2 3 4; do
    case $(jq -r .component <<<"$out") in
      ak-stage-identification) out=$(jq -n --arg u "$who" '{component: "ak-stage-identification", uid_field: $u}' | post) ;;
      ak-stage-password) out=$(jq -n --arg p "$pw" '{component: "ak-stage-password", password: $p}' | post) ;;
      ak-stage-user-login) out=$(jq -n '{component: "ak-stage-user-login", remember_me: false}' | post) ;;
      *) break ;;
    esac
  done
  [ "$(jq -r .component <<<"$out")" = xak-flow-redirect ] || { echo "login de $who falhou" >&2; return 1; }

  url=$(c -o /dev/null -b "$jar" -c "$jar" -w '%{redirect_url}' "$APP/")   # o lobby: para o Authentik
  url=$(c -o /dev/null -b "$jar" -c "$jar" -w '%{redirect_url}' "$url")    # o authorize: já logado
  if [[ $url != "$APP/oauth2/callback"* ]]; then                            # o consentimento (implícito)
    slug=$(sed -n 's|.*/if/flow/\([^/]*\)/.*|\1|p' <<<"$url")
    url=$(c -b "$jar" -c "$jar" --get --data-urlencode "query=${url#*\?}" \
      "https://$AUTH/api/v3/flows/executor/$slug/" | jq -r '.to // empty')
  fi
  c -o /dev/null -b "$jar" -c "$jar" "$url"                                 # o callback: os cookies
  [ "$(code -b "$jar" "$APP/api/me")" = 200 ] || { echo "a sessão de $who no lobby falhou" >&2; return 1; }
}

# ---------------------------------------------------------------------------------------------------
# Partidas: pelo lobby (alice e bob clicam Jogar) ou à mão (o admin cria o Match)
# ---------------------------------------------------------------------------------------------------

lobby_match() {
  local a b
  as alice "$APP/api/queue/status" >/dev/null  # o que a página faz ao abrir
  as bob "$APP/api/queue/status" >/dev/null
  as alice -X POST "$APP/api/queue" >/dev/null
  as bob -X POST "$APP/api/queue" >/dev/null
  for _ in $(seq 60); do
    a=$(as alice "$APP/api/queue/status"); b=$(as bob "$APP/api/queue/status")
    if [ "$(jq -r .state <<<"$a")" = ready ] && [ "$(jq -r .url <<<"$a")" = "$(jq -r .url <<<"$b")" ]; then
      URL=$(jq -r .url <<<"$a")
      wait_open
      return
    fi
    sleep 1
  done
  echo "alice e bob não chegaram a uma partida: $a / $b" >&2
  return 1
}

# Como a página do lobby: só vai quando <url>healthz der 200 (o Envoy ainda pode não ter a rota)
wait_open() {
  for _ in $(seq 40); do
    [ "$(code -b "$WORK/alice.jar" "$APP${URL}healthz")" = 200 ] && return
    sleep 0.5
  done
  echo "a partida $URL não abriu" >&2
  return 1
}

# Um Match à mão, com os sub de alice e bob: <uuid> <segundos por jogada> [jogador X] [jogador O]
hand_match() {
  k -n "$NS" create -f - >/dev/null <<EOF
apiVersion: tictactoe.emersonzulian.dev/v1alpha1
kind: Match
metadata:
  name: $1
  labels:
    app.kubernetes.io/managed-by: security-matrix
spec:
  playerX:
    id: ${3:-$ALICE}
    name: alice
  playerO:
    id: ${4:-$BOB}
    name: bob
  moveTimeoutSeconds: $2
EOF
}

cleanup() {
  as alice -o /dev/null -X DELETE "$APP/api/queue" 2>/dev/null
  as bob -o /dev/null -X DELETE "$APP/api/queue" 2>/dev/null
  if [ -n "$KUBECTL" ]; then
    k -n "$NS" delete matches -l "$LABEL" --ignore-not-found --wait=false >/dev/null 2>&1
    k -n "$OTHER_NS" delete pods -l "$LABEL" --ignore-not-found --wait=false >/dev/null 2>&1
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

# ===================================================================================================
# A matriz
# ===================================================================================================

echo "Matriz de segurança: $APP ($(date -u +%Y-%m-%dT%H:%MZ))"

# 1. Sem sessão, o lobby manda para o login do Authentik
read -r got loc < <(c -o /dev/null -w '%{http_code} %{redirect_url}' "$APP/")
[ "$got" = 302 ] && [[ $loc == "https://$AUTH/application/o/authorize/"* ]]
result 1 "Sem sessão, no lobby" "302 para o login do Authentik" "$got ${loc%%\?*}" $?

login alice "$ALICE_PASSWORD" && login bob "$BOB_PASSWORD" && login carol "$CAROL_PASSWORD" || exit 1
ALICE=$(as alice "$APP/api/me" | jq -r .id)
BOB=$(as bob "$APP/api/me" | jq -r .id)
log "login: alice, bob e carol"

lobby_match || exit 1
log "alice e bob clicaram Jogar: $URL"

# 2. Sem sessão, numa partida
got=$(code "$APP${URL}state")
[ "$got" = 401 ]
result 2 "Sem sessão, em /match/<uuid>/" "401" "$got" $?

# 3. Logado, mas não é jogador desta partida
got="$(code -b "$WORK/carol.jar" "$APP$URL") $(code -b "$WORK/carol.jar" "$APP${URL}state")"
[ "$got" = "403 403" ]
result 3 "Logado, não é jogador (carol)" "403" "$got (página, /state)" $?

# 4. Um jogador: 200, e o jogo recebe o sub dele (X para alice, O para bob)
a=$(as alice "$APP${URL}state" | jq -r .you); b=$(as bob "$APP${URL}state" | jq -r .you)
[ "$a $b" = "X O" ]
result 4 "Um jogador" "200; o jogo recebe o sub de quem chama" "alice joga de $a, bob de $b" $?

# 5. Um jogador mandando o sub do outro em x-player-id: o Envoy sobrescreve com o do token
got=$(as alice -H "x-player-id: $BOB" -H "x-player-name: bob" "$APP${URL}state" | jq -r .you)
[ "$got" = X ]
result 5 "Jogador mandando o sub do outro no header" "o jogo recebe o próprio sub" "alice continua X" $?

# 7. Token adulterado: o sub trocado (assinatura da alice) e a assinatura trocada
IFS=. read -r h p s <<<"$(token alice)"
forged_sub=$(b64url_decode "$p" | jq -c --arg sub "$BOB" '.sub = $sub' | b64url_encode)
flipped=${s:0:20}$([ "${s:20:1}" = A ] && echo B || echo A)${s:21}
printf 'Cookie: tictactoe-access=%s.%s.%s\n' "$h" "$forged_sub" "$s" > "$WORK/forged-sub"
printf 'Cookie: tictactoe-access=%s.%s.%s\n' "$h" "$p" "$flipped" > "$WORK/forged-sig"
got="$(code -H @"$WORK/forged-sub" "$APP${URL}state") $(code -H @"$WORK/forged-sig" "$APP${URL}state")"
[ "$got" = "401 401" ]
result 7 "Token adulterado" "401" "$got (sub trocado, assinatura trocada)" $?

# 8. Um pod de outro namespace chamando o Service da partida (e o controle: de dentro, 200)
if [ -n "$KUBECTL" ]; then
  U=$(basename "$URL")
  img=$(k -n "$NS" get pods -l "tictactoe.emersonzulian.dev/match=$U" -o jsonpath='{.items[0].spec.containers[0].image}')
  probe="import urllib.request
try:
    print(urllib.request.urlopen('http://match-$U.$NS.svc:8080/healthz', timeout=5).status)
except Exception as e:
    print('erro:', e)"
  inside=$(k -n "$NS" exec deploy/matchmaker -- python -c "$probe" 2>&1)
  pod=matrix-probe-$(uuid | cut -c1-8)
  jq -n --arg name "$pod" --arg img "$img" --arg code "$probe" '{
    apiVersion: "v1", kind: "Pod",
    metadata: {name: $name, labels: {"app.kubernetes.io/managed-by": "security-matrix"}},
    spec: {
      restartPolicy: "Never", automountServiceAccountToken: false,
      securityContext: {runAsNonRoot: true, runAsUser: 1000, seccompProfile: {type: "RuntimeDefault"}},
      containers: [{
        name: "probe", image: $img, command: ["python", "-c", $code],
        resources: {requests: {cpu: "10m", memory: "32Mi"}, limits: {memory: "64Mi"}},
        securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true,
                          capabilities: {drop: ["ALL"]}}
      }]
    }}' | k -n "$OTHER_NS" create -f - >/dev/null
  k -n "$OTHER_NS" wait "pod/$pod" --for=jsonpath='{.status.phase}'=Succeeded --timeout=90s >/dev/null
  outside=$(k -n "$OTHER_NS" logs "$pod")
  k -n "$OTHER_NS" delete pod "$pod" --wait=false >/dev/null
  [ "$inside" = 200 ] && [[ $outside == *"timed out"* ]]
  result 8 "Pod de outro namespace ($OTHER_NS) chamando o Service da partida" "bloqueado (de dentro: 200)" \
    "de $OTHER_NS: $outside; de $NS: $inside" $?
else
  skip 8 "Pod de outro namespace chamando o Service da partida" "bloqueado"
fi

# 9. A partida acaba: a rota some com ela, e o caminho cai no lobby
log "alice e bob jogam até o fim: $(move alice 0 0) $(move bob 1 0) $(move alice 0 1) $(move bob 1 1) $(move alice 0 2)"
for _ in $(seq 120); do
  got=$(c -b "$WORK/alice.jar" -o "$WORK/body" -w '%{http_code}' "$APP$URL")
  [ "$got" = 404 ] && break
  sleep 1
done
grep -q "Partida encerrada" "$WORK/body"
result 9 "Partida encerrada" "404 do lobby" "$got $(grep -o 'Partida encerrada' "$WORK/body" | head -1)" $?

# 10. Uma SecurityPolicy que abriria a porta: a VAP recusa (dry-run, com a ServiceAccount do controller)
if [ -n "$KUBECTL" ]; then
  policy() {
    k -n "$NS" create --dry-run=server --as="system:serviceaccount:$NS:tictactoe-controller" -f - 2>&1 <<EOF
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: SecurityPolicy
metadata:
  name: matrix-$1
spec:
  targetRefs:
    - group: gateway.networking.k8s.io
      kind: HTTPRoute
      name: lobby
$2
EOF
  }
  ext=$(policy extauth '  extAuth:
    http:
      backendRefs:
        - name: matchmaker
          port: 8080')
  iss=$(policy issuer '  jwt:
    providers:
      - name: other
        issuer: https://issuer.example/
        remoteJWKS:
          uri: https://issuer.example/jwks')
  [[ $ext == *tictactoe-security-policy*denied* ]] && [[ $iss == *tictactoe-security-policy*denied* ]]
  result 10 "SecurityPolicy com extAuth ou outro emissor" "recusada pela VAP" \
    "extAuth: $( [[ $ext == *denied* ]] && echo recusada || echo aceita); outro emissor: $( [[ $iss == *denied* ]] && echo recusada || echo aceita)" $?
else
  skip 10 "SecurityPolicy com extAuth ou outro emissor" "recusada pela VAP"
fi

# 11. Mais partidas que a quota: Matches de enchimento até o limite, e alice e bob clicam Jogar
if [ -n "$KUBECTL" ]; then
  limit=$(k -n "$NS" get resourcequota "$NS" -o json | jq -r '.spec.hard["count/matches.tictactoe.emersonzulian.dev"]')
  used=$(k -n "$NS" get matches --no-headers 2>/dev/null | wc -l)
  for i in $(seq $((limit - used))); do hand_match "$(uuid)" 30 "filler-x-$i" "filler-o-$i"; done
  log "a quota cheia: $limit Matches"
  as alice -o /dev/null -X POST "$APP/api/queue"
  st=$(as bob -X POST "$APP/api/queue")
  k -n "$NS" delete matches -l "$LABEL" --wait=false >/dev/null
  [ "$(jq -r .state <<<"$st")" = idle ] && [[ $(jq -r .message <<<"$st") == *ocupadas* ]]
  result 11 "Mais partidas que a quota ($limit)" "Match recusado; o lobby avisa" "$(jq -r .message <<<"$st")" $?
else
  skip 11 "Mais partidas que a quota" "Match recusado; o lobby avisa"
fi

# 6. O access token vence (5 min) no meio de uma partida: 401; um request ao lobby renova, 200.
# Uma partida à mão com 120 s por jogada, mantida viva com uma jogada a cada 90 s enquanto o token
# vence (pelo lobby seriam 30 s por jogada: o tabuleiro enche antes dos 5 min).
if [ -n "$KUBECTL" ]; then
  for _ in $(seq 60); do [ "$(k -n "$NS" get matches -l "$LABEL" --no-headers 2>/dev/null | wc -l)" = 0 ] && break; sleep 1; done
  login alice "$ALICE_PASSWORD" && login bob "$BOB_PASSWORD" || exit 1
  U=$(uuid); URL=/match/$U/
  hand_match "$U" 120
  for _ in $(seq 60); do [ "$(k -n "$NS" get match "$U" -o jsonpath='{.status.phase}' 2>/dev/null)" = Ready ] && break; sleep 1; done
  wait_open
  log "o token da alice vence em $(expires_in alice) s; a partida fica viva com uma jogada a cada 90 s"
  moves=("alice 0 0" "bob 1 1" "alice 2 2" "bob 0 2" "alice 2 0")
  for m in "${moves[@]}"; do
    [ "$(expires_in alice)" -lt -2 ] && break
    log "jogada ($m): $(move $m)"
    left=$(( $(expires_in alice) + 3 ))
    sleep $(( left < 90 ? (left > 0 ? left : 0) : 90 ))
  done
  expired=$(code -b "$WORK/alice.jar" "$APP${URL}state")
  as alice -o /dev/null "$APP/api/me"
  renewed=$(code -b "$WORK/alice.jar" "$APP${URL}state")
  k -n "$NS" delete match "$U" --wait=false >/dev/null
  [ "$expired $renewed" = "401 200" ]
  result 6 "Token vencido, numa partida" "401; depois de um request ao lobby, 200" "$expired; depois $renewed" $?
else
  skip 6 "Token vencido, numa partida" "401; depois de um request ao lobby, 200"
fi

# ===================================================================================================

echo
echo "| # | Cenário | Esperado | Veio | |"
echo "|---|---|---|---|---|"
for n in $(printf '%s\n' "${!RESULT[@]}" | sort -n); do echo "${RESULT[$n]}"; done
echo
[ "$FAILED" = 0 ] && echo "Todas passaram." || echo "$FAILED falharam."
exit "$FAILED"
