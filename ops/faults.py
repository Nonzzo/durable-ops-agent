"""Stops this process at a chosen moment around the write to the cluster. It can only signal itself.

A fault is "name" or "name:seconds". Every agent gets its faults here, so they are all hit at the same points.
"""

import os
import signal
import threading

FAULTS = (
    "before-rollback",  # killed just before the write is sent
    "during-rollback",  # killed some milliseconds after sending it
    "after-rollback",   # killed once the write has returned, before anything records it
    "during-verify",    # killed some time into the steps that follow
    "pause-rollback",   # frozen just before the write; someone else may wake it later
)


def parse(fault: str) -> tuple[str, float]:
    name, _, delay = fault.partition(":")
    if name and name not in FAULTS:
        raise ValueError(f"unknown fault {name!r}, expected one of {', '.join(FAULTS)}")
    return name, float(delay or 0)


def stop(how: signal.Signals) -> None:
    os.kill(os.getpid(), how)


def stop_after(seconds: float) -> None:
    timer = threading.Timer(seconds, stop, [signal.SIGKILL])
    timer.daemon = True
    timer.start()


def is_write(args: tuple[str, ...]) -> bool:
    return args[0] == "patch" or args[:2] == ("rollout", "undo")


class FaultyCluster:
    def __init__(self, cluster, fault: str):
        self.cluster = cluster
        self.name, self.delay = parse(fault)
        self.written = False

    def kubectl(self, *args: str, **kwargs) -> str:
        if not is_write(args):
            if self.written and self.name == "during-verify":
                self.name = ""
                stop_after(self.delay)
            return self.cluster.kubectl(*args, **kwargs)

        if self.name == "before-rollback":
            stop(signal.SIGKILL)
        elif self.name == "pause-rollback":
            self.name = ""
            stop(signal.SIGSTOP)
        elif self.name == "during-rollback":
            stop_after(self.delay)
        output = self.cluster.kubectl(*args, **kwargs)
        self.written = True
        if self.name == "after-rollback":
            stop(signal.SIGKILL)
        return output
