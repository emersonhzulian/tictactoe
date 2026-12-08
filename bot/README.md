# Bot: alguém para jogar a qualquer hora

Um jogador de mentira: entra como uma pessoa, clica Jogar, joga devagar e ao acaso, descansa e volta
para a fila. No homelab rodam três, BOT-Alice, BOT-Bob e BOT-Chico, o tempo todo: jogam entre si e
contra quem entrar na fila. Quem abre o lobby sozinho encontra partida. Só a biblioteca padrão do Python,
num arquivo, [bot.py](bot.py).

## O que ele faz

Nada de atalho: o bot passa pelos mesmos lugares que um browser, e o matchmaker e o jogo não sabem que é
um bot. O login vem do Authentik, a sessão do Envoy, e a partida é uma partida comum.

1. **Login:** o fluxo do Authentik (usuário, senha; o header de CSRF), depois a ida e volta do OIDC do
   lobby: o lobby manda para o authorize, o Authentik devolve o código (passando pelo consentimento
   implícito) e o Envoy troca o código por tokens, gravados em cookies. O mesmo do
   [../security/matrix.sh](../security/matrix.sh).
2. **Fila:** `POST /api/queue`, depois `GET /api/queue/status` a cada segundo, como a página (consultar
   mantém o lugar na fila).
3. **Partida:** espera `<url>healthz` dar 200, como a página. Então lê `/state` a cada segundo. Na sua vez
   pensa de 3 a 10 s e joga numa casa vazia qualquer, sempre com folga antes de acabar o tempo da jogada.
4. **Descanso:** de 20 a 40 s depois do resultado, e volta ao passo 2.

- **Sessão:** com 401 numa partida (o access token dura 5 min), uma chamada a `/api/me` passa pelo OIDC
  do lobby e o Envoy renova o token, como o tabuleiro faz. Sem sessão nenhuma, o login de novo.
- **Erros:** o Authentik fora, a rede, uma partida que sumiu. O bot escreve o erro no log e tenta de novo
  em 10 s, dobrando até 5 min. Uma senha errada também cai aqui: o bot fica tentando, sem derrubar o pod.
- **SIGTERM:** sai da fila (se estiver nela) e termina com 0. No meio de uma partida, simplesmente sai: o
  tempo da jogada decide.

## O caminho no cluster

O lobby e o Authentik têm nomes públicos, atrás da Cloudflare. De dentro do cluster não é preciso sair
para a internet e voltar: `GATEWAY` aponta para o Envoy do Gateway, o mesmo endereço que o túnel da
Cloudflare usa. A conexão TCP vai para lá, e o TLS continua sendo com o nome da URL: o SNI, o certificado
verificado e o `Host`. Sem `GATEWAY`, as conexões seguem o DNS normal.

## Variáveis de ambiente

| Variável | O que é | Padrão |
|---|---|---|
| `BOT_USERNAME` | a conta no Authentik; é também o nome no tabuleiro (o lobby lê o `preferred_username`) | obrigatória |
| `BOT_PASSWORD` | a senha dela | obrigatória |
| `APP_URL` | o lobby | `https://tictactoe.emersonzulian.dev` |
| `AUTH_URL` | o Authentik | `https://auth.emersonzulian.dev` |
| `GATEWAY` | `host:porta` para onde vão as conexões HTTPS | vazio: o DNS |
| `MOVE_SECONDS` | quanto pensa antes de cada jogada | `3-10` |
| `REST_SECONDS` | quanto descansa entre partidas | `20-40` |

## Rodar fora do cluster

```sh
BOT_USERNAME=alice BOT_PASSWORD=... python bot.py
```

Dois bots com as duas contas de teste (alice e bob) jogam um contra o outro. Se o DNS daqui não resolve o
site, `GATEWAY=<um IP da Cloudflare>:443` faz o papel de um `--resolve`.

## Testes

```sh
python -m unittest -v
```

Um site de mentira num servidor HTTP local faz o papel do Authentik (o flow, o CSRF, o consentimento), do
Envoy (o redirect para o login, o callback, a renovação do token), do lobby e de uma partida. Os testes
cobrem o login, a senha errada, uma partida inteira (com um token vencido, uma jogada recusada e o prazo
da jogada) e o caminho até o gateway. E o processo de verdade, para o SIGTERM. O CI roda antes de
publicar a imagem.
