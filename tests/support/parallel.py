"""Running jobs on real threads, released together."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier


def in_parallel(jobs: list[Callable[[], object]]) -> list[object]:
    """Run the jobs on one thread each, released together by a barrier.

    Each result is the job's return value, or the exception it raised — so a
    test that expected a verdict fails with that exception on screen instead
    of hiding it in a worker thread.
    """
    gate = Barrier(len(jobs))

    def run(job: Callable[[], object]) -> object:
        gate.wait(timeout=15)  # every thread reaches its unit of work at once
        try:
            return job()
        except Exception as error:  # noqa: BLE001 — handed to the test, never hidden
            return error

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(run, jobs))
