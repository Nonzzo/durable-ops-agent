import pytest
from pydantic import ValidationError

from durable.models import Alert, RollbackOrder

ORDER = {"deployment_uid": "d", "from_template": "b", "from_revision": 2, "to_template": "g", "key": "k"}


@pytest.mark.parametrize("service", ["--kubeconfig=/tmp/evil", "-A", "shop-19", "shop-1 -A", "shop-1\n", ""])
def test_only_our_services_can_reach_kubectl(service):
    with pytest.raises(ValidationError):
        Alert(service=service)
    with pytest.raises(ValidationError):
        RollbackOrder(service=service, **ORDER)


def test_accepts_our_services():
    for n in (1, 9, 10, 18):
        assert RollbackOrder(service=f"shop-{n}", **ORDER).service == f"shop-{n}"
