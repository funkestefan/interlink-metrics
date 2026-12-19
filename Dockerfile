FROM python:3.13-slim

RUN useradd --system --uid 10001 --no-create-home exporter
COPY interlink_exporter.py /app/interlink_exporter.py

USER 10001
EXPOSE 5405
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
  CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5405/healthz', timeout=4)"]
ENTRYPOINT ["python3", "-u", "/app/interlink_exporter.py", "--key-file", "/run/secrets/interlink_api_key"]
