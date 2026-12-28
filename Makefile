.PHONY: test demo verify report stop
test:
	python3 -m pytest -q

demo:
	docker compose up -d --build --wait
	docker compose exec -T collector spec-eval demo
	@echo 'Grafana: http://127.0.0.1:3000/d/sde-report'

verify:
	python3 deploy/verify_stack.py

report:
	docker compose exec -T collector spec-eval report --experiment demo

stop:
	docker compose down
