.PHONY: install format lint test test-mongo up down demo plan apply status events clean

PY := .venv/bin
NET_ROLLOUT_CMD := docker compose run --rm -e NET_ROLLOUT_AUDIT_STDOUT=0 tools net_rollout

install:            ## create .venv with locked dependencies
	python3 -m venv .venv && $(PY)/pip install -q uv==0.13.6 && $(PY)/uv sync --frozen

format:             ## sort imports and format code in place
	$(PY)/isort src tests scripts
	$(PY)/black src tests scripts

lint:               ## check formatting, style and types (changes nothing)
	$(PY)/isort --check-only --diff src tests scripts
	$(PY)/black --check src tests scripts
	$(PY)/flake8 src tests scripts
	$(PY)/mypy

test:               ## unit + integration (real SSH lab, in process). No Docker needed.
	$(PY)/python -m pytest

test-mongo:         ## store tests against a throwaway MongoDB container
	docker run -d --rm --name net_rollout-test-mongo -p 27037:27017 mongo:7 >/dev/null; sleep 4
	NET_ROLLOUT_TEST_MONGO_URL=mongodb://localhost:27037 $(PY)/python -m pytest -m mongo; \
	  status=$$?; docker rm -f net_rollout-test-mongo >/dev/null; exit $$status

up:                 ## MongoDB + 500-device lab
	docker compose up -d --build --wait mongo lab

down:
	docker compose down -v

demo:               ## the 500-device scenario end to end
	./scripts/demo.sh

plan:
	$(NET_ROLLOUT_CMD) plan edge-prefixes-v2

apply:
	$(NET_ROLLOUT_CMD) apply edge-prefixes-v2

status:             ## make status RUN_ID=run-...
	$(NET_ROLLOUT_CMD) status $(RUN_ID)

events:             ## make events RUN_ID=run-... [DEVICE=dev-341]
	$(NET_ROLLOUT_CMD) events $(RUN_ID) $(if $(DEVICE),--device $(DEVICE))

clean:
	rm -rf .pytest_cache .mypy_cache .coverage
