.PHONY: up down logs docker-logs restart deploy

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	tail -F data/server.log

docker-logs:
	docker compose logs -f

restart:
	docker compose restart

deploy:
	git pull
	docker compose build
	docker compose up -d
