# Spiking tool server (Socket.IO relay + hold API). The client and controller are not in this image.
FROM python:3.11-slim

LABEL org.opencontainers.image.source=https://github.com/koetsmax/spiking-tool

WORKDIR /spiking-server

# Hold PC registry (MAC addresses for Wake-on-LAN). Mount a volume over /data in production.
RUN mkdir -p /data

COPY requirements-server.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements-server.txt

# App code only — keys come from Portainer / process env (do not COPY .env).
COPY server.py ./
COPY spiking_tool/ spiking_tool/

ENV REGISTRY_PATH=/data/clients.json \
    PYTHONUNBUFFERED=1

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '5000'), timeout=3)"

CMD ["python", "./server.py"]
