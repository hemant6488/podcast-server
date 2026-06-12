.PHONY: up down logs docker-logs restart deploy

up:
	docker compose up -d --build

down:
	docker compose down

# Server mounts /storage/podcasts as /app/data; local runs use ./data
LOG_FILE ?= $(if $(wildcard /storage/podcasts),/storage/podcasts/server.log,data/server.log)

logs:
	tail -F $(LOG_FILE)

docker-logs:
	docker compose logs -f

restart:
	docker compose restart

deploy:
	git pull
	docker compose build
	docker compose up -d
