FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py ./

RUN useradd -u 65532 -M -s /usr/sbin/nologin appuser \
 && chown -R 65532:65532 /app
USER 65532

EXPOSE 8080 9101

HEALTHCHECK --interval=20s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:9101/metrics',timeout=3)" || exit 1

ENTRYPOINT ["python", "server.py"]
