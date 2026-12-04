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

# Não roda como root
RUN useradd --create-home --uid 1000 app
USER app

EXPOSE 5000

# --host 0.0.0.0 é obrigatório no container: com 127.0.0.1 só o próprio
# container conseguiria acessar. Os códigos vêm do `docker run` (CMD abaixo
# é só o padrão).
ENTRYPOINT ["python", "app.py", "--host", "0.0.0.0", "--port", "5000"]
CMD ["--x-code", "gato", "--o-code", "rato"]
