import itertools

from ops import service


def fake(monkeypatch, samples):
    clock = itertools.count()
    monkeypatch.setattr(service.time, "monotonic", lambda: next(clock) * 0.5)
    monkeypatch.setattr(service.time, "sleep", lambda s: None)
    monkeypatch.setattr(service, "failures", lambda copy: next(samples))


def test_old_pods_answering_first_do_not_count_as_fixed(monkeypatch):
    fake(monkeypatch, itertools.chain([0, 0], itertools.repeat(10)))
    assert not service.settles_to(1, healthy=True)


def test_steady_success_counts_as_fixed(monkeypatch):
    fake(monkeypatch, itertools.chain([10, 4], itertools.repeat(0)))
    assert service.settles_to(1, healthy=True)


def test_old_pods_answering_first_do_not_hide_an_outage(monkeypatch):
    fake(monkeypatch, itertools.chain([0, 0], itertools.repeat(10)))
    assert service.sustained_failures(1) == 10


def test_a_healthy_service_shows_no_failures(monkeypatch):
    fake(monkeypatch, itertools.repeat(0))
    assert service.sustained_failures(1) == 0
