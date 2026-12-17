FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PORT=8090

WORKDIR /app

RUN groupadd --system --gid 10001 factory \
    && useradd --system --uid 10001 --gid factory --no-create-home factory

COPY pyproject.toml /app/
COPY src /app/src

RUN chown -R factory:factory /app

USER 10001:10001

EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/healthz')"

CMD ["python3", "-m", "mattermost_bridge.app"]
