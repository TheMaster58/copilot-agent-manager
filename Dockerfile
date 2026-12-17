# cam-server: the copilot-agent-manager web backend.
#
#   docker build -t cam-server .
#   docker run -p 8000:8000 -e CAM_DSN=postgresql://... cam-server
#
# The same image runs migrations: `docker run -e CAM_DSN=... cam-server cam db upgrade`.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install ".[server,cli]"

RUN useradd --create-home --uid 10001 cam
USER cam

ENV CAM_SERVER_HOST=0.0.0.0 \
    CAM_SERVER_PORT=8000
EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

CMD ["cam-server", "api"]
