FROM python:3.14.9-slim-trixie

# Sem .pyc no container e print() aparece na hora no `docker logs`
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Instala as dependências antes de copiar o código: se só o app.py mudar,
# o Docker reaproveita essa camada e o build fica mais rápido.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY templates/ templates/

# Não roda como root (no cluster, o pod diz o mesmo uid: Pod Security restricted)
RUN useradd --create-home --uid 1000 app
USER 1000

EXPOSE 8080

# Tudo vem das variáveis de ambiente (PLAYER_X, PLAYER_O, ...: veja o app.py). Uma partida e sai.
ENTRYPOINT ["python", "app.py"]
