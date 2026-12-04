.PHONY: install backend frontend test acceptance migration-status

install:
	cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
	cd frontend && npm ci

backend:
	cd backend && ./run.sh

frontend:
	cd frontend && npm run dev

test:
	cd backend && .venv/bin/python -m pytest tests/ -q

acceptance:
	cd backend && .venv/bin/python scripts/acceptance_check.py

migration-status:
	cd backend && .venv/bin/python -m app.migration status
