FROM python:3.14.9-slim-trixie

# Sem .pyc no container e print() aparece na hora no `kubectl logs`
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Só a biblioteca padrão: não há nada para instalar.
COPY bot.py .

# Não roda como root (no cluster, o pod diz o mesmo uid: Pod Security restricted)
RUN useradd --create-home --uid 1000 app
USER 1000

# Tudo vem das variáveis de ambiente (BOT_USERNAME, BOT_PASSWORD, GATEWAY, ...: veja o bot.py).
ENTRYPOINT ["python", "bot.py"]
