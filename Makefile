.PHONY: up down test prove prove-durable matrix storm try-plans prove-alerts monitor prometheus incidents timeline slo-check break temporal worker incident approver approve reject audit prove-approval

# One service at a time: make approve NAME=yourname SERVICE=shop-2
SERVICE ?= shop-1
PROMETHEUS := prom/prometheus:v3.17.0
KUBECONFIG_ADMIN := $(CURDIR)/var/kubeconfig-admin

up:
	mkdir -p var
	docker build -q --build-arg VERSION=1.0.0 --build-arg BROKEN=false -t durable-ops/shop:1.0.0 demo
	docker build -q --build-arg VERSION=1.1.0 --build-arg BROKEN=true -t durable-ops/shop:1.1.0 demo
	kind get clusters | grep -qx durable-ops || kind create cluster --config deploy/kind.yaml --kubeconfig $(KUBECONFIG_ADMIN) --wait 90s
	kind load docker-image --name durable-ops durable-ops/shop:1.0.0 durable-ops/shop:1.1.0
	uv run python -m ops.setup

down:
	kind delete cluster --name durable-ops --kubeconfig $(KUBECONFIG_ADMIN)
	rm -f var/kubeconfig-admin var/kubeconfig-agent var/cluster-id

test:
	uv run pytest -q

prove:
	uv run python -m experiments.rollback_crash

prove-durable:
	uv run python -m experiments.durable_crash

matrix:
	uv run python -m experiments.matrix --trials $(or $(TRIALS),1)

prove-approval:
	uv run python -m experiments.approval_gate

storm:
	uv run python -m experiments.storm

try-plans:
	uv run python -m experiments.plans --trials $(or $(TRIALS),1)

prove-alerts:
	uv run python -m experiments.stuck

monitor:
	uv run python -m durable.monitor

prometheus:
	docker run --rm --name durable-ops-prometheus -p 127.0.0.1:9091:9090 -v "$(CURDIR)/slo:/slo:ro" $(PROMETHEUS) --config.file=/slo/prometheus.yml

incidents:
	uv run python -m durable.monitor --once

timeline:
	uv run python -m durable.timeline --service $(SERVICE)

slo-check:
	docker run --rm -v "$(CURDIR)/slo:/slo:ro" -w /slo --entrypoint promtool $(PROMETHEUS) check rules incidents.rules.yml genai-agents.rules.yml
	docker run --rm -v "$(CURDIR)/slo:/slo:ro" -w /slo --entrypoint promtool $(PROMETHEUS) test rules alerts.test.yml

break:
	uv run python -c "from experiments.rollback_crash import *; break_service(Cluster(ADMIN_KUBECONFIG), $(SERVICE:shop-%=%))"

temporal:
	temporal server start-dev --ip 127.0.0.1 --db-filename var/temporal.db

worker:
	uv run python -m durable.worker --service $(SERVICE) --crash "$(CRASH)" --model $(or $(MODEL),scripted)

incident:
	uv run python -m durable.start --service $(SERVICE)

approver:
	uv run python -m durable.decide create-key --name "$(NAME)"

approve:
	uv run python -m durable.decide approve --service $(SERVICE) --name "$(NAME)"

reject:
	uv run python -m durable.decide reject --service $(SERVICE) --name "$(NAME)"

audit:
	uv run python -m durable.audit
