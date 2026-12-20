.PHONY: up down test prove prove-durable matrix storm try-plans break temporal worker incident approver approve reject audit prove-approval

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

break:
	uv run python -c "from experiments.rollback_crash import *; break_service(Cluster(ADMIN_KUBECONFIG), 1)"

temporal:
	temporal server start-dev --ip 127.0.0.1 --db-filename var/temporal.db

worker:
	uv run python -m durable.worker --crash "$(CRASH)" --model $(or $(MODEL),scripted)

incident:
	uv run python -m durable.start

approver:
	uv run python -m durable.decide create-key --name "$(NAME)"

approve:
	uv run python -m durable.decide approve --name "$(NAME)"

reject:
	uv run python -m durable.decide reject --name "$(NAME)"

audit:
	uv run python -m durable.audit
