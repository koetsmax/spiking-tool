# Native Linux dev helpers for the server (Windows keeps scripts/pushDocker.ps1).
#   make venv     create .venv-server with Python 3.11 (matches the Docker image)
#   make deps     install the server requirements into it
#   make test     unit and socket tests (no game, no Windows needed)
#   make run      run the server with the variables from .env
#   make docker-build / docker-run / docker-push   image parity check and release

PYTHON ?= .venv-server/bin/python
IMAGE ?= ghcr.io/koetsmax/spiking-tool-server:latest

.PHONY: venv deps test run docker-build docker-run docker-push

venv:
	uv venv --python 3.11 .venv-server

deps:
	uv pip install --python $(PYTHON) -r requirements-server.txt aiohttp

test:
	$(PYTHON) -m unittest discover -s tests -t . -v

run:
	set -a; [ ! -f .env ] || . ./.env; set +a; $(PYTHON) server.py

docker-build:
	docker build -t $(IMAGE) .

# Host networking so Wake-on-LAN broadcasts reach the LAN (Linux hosts only).
docker-run: docker-build
	docker run --rm --network host --env-file .env -v spiking-data:/data $(IMAGE)

docker-push: docker-build
	docker push $(IMAGE)
