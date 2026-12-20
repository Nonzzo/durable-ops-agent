from concurrent.futures import ThreadPoolExecutor

import pytest

from durable.audit import BrokenChain, append, check
from durable.models import AuditEvent


def event(number):
    return AuditEvent(id=f"run/{number}", incident="i", actor="ada", event="approve", detail="line\nbreak")


def entries(path):
    return check(path.read_bytes().splitlines())


def test_a_retried_event_is_recorded_once(tmp_path):
    log = tmp_path / "audit"
    for number in (1, 2, 1, 2):
        append(log, event(number))
    assert [e["id"] for e in entries(log)] == ["run/1", "run/2"]


def test_workers_writing_at_once_keep_the_chain_intact(tmp_path):
    log = tmp_path / "audit"
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: append(log, event(n)), range(40)))
    assert len(entries(log)) == 40


@pytest.mark.parametrize("tamper", [lambda lines: [lines[0].replace(b"ada", b"eve"), *lines[1:]], lambda lines: lines[1:],
                                    lambda lines: [lines[0], lines[2]]])
def test_editing_or_removing_a_line_is_noticed(tmp_path, tamper):
    log = tmp_path / "audit"
    for number in range(3):
        append(log, event(number))
    with pytest.raises(BrokenChain):
        check(tamper(log.read_bytes().splitlines()))
