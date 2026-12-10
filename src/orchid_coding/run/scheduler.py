"""Dependency-aware task ordering.

v0 executes one task at a time. The scheduler preserves the planner's sequence
when there are no dependencies and uses a stable topological order when there
are: a task is ready only after every task it depends on has committed. It also
enforces ``max_tasks`` before anything is persisted, so an over-eager plan stops
the run at the boundary instead of executing half of it.
"""

from __future__ import annotations

from collections.abc import Sequence

from .task import RunTask

__all__ = [
    "Scheduler",
    "SchedulerError",
    "TaskDependencyCycleError",
    "TaskDependencyError",
    "TaskLimitExceeded",
]


class SchedulerError(RuntimeError):
    """A plan cannot be ordered safely."""

    code = "task_schedule_invalid"


class TaskLimitExceeded(SchedulerError):
    """The plan contains more tasks than the configured ceiling."""

    code = "task_limit_exceeded"

    def __init__(self, count: int, max_tasks: int) -> None:
        self.count = count
        self.max_tasks = max_tasks
        super().__init__(f"plan has {count} task(s), above the configured max_tasks of {max_tasks}")


class TaskDependencyError(SchedulerError):
    """A dependency names no task in the plan."""

    code = "task_dependency_invalid"


class TaskDependencyCycleError(SchedulerError):
    """Dependencies form a cycle, so no order can satisfy them."""

    code = "task_dependency_cycle"

    def __init__(self, task_ids: Sequence[str]) -> None:
        self.task_ids = tuple(task_ids)
        super().__init__(f"task dependencies form a cycle among: {', '.join(self.task_ids)}")


class Scheduler:
    """Order tasks and decide the single next task."""

    def __init__(self, *, max_tasks: int = 12) -> None:
        if max_tasks < 1:
            raise ValueError("max_tasks must be positive")
        self._max_tasks = max_tasks

    @property
    def max_tasks(self) -> int:
        return self._max_tasks

    @property
    def max_parallel(self) -> int:
        # v0 is deliberately sequential; the property documents the boundary for v1.
        return 1

    def order(self, tasks: Sequence[RunTask]) -> tuple[RunTask, ...]:
        """Return the stable topological order, refusing unknown dependencies and cycles."""

        candidates = tuple(tasks)
        if len(candidates) > self._max_tasks:
            raise TaskLimitExceeded(len(candidates), self._max_tasks)
        identifiers = [task.id for task in candidates]
        if len(set(identifiers)) != len(identifiers):
            raise SchedulerError(f"task ids must be unique; got {', '.join(identifiers)}")
        sequences = [task.sequence for task in candidates]
        if len(set(sequences)) != len(sequences):
            raise SchedulerError(f"task sequences must be unique; got {sorted(sequences)}")
        known = set(identifiers)
        for task in candidates:
            unknown = [dependency for dependency in task.depends_on if dependency not in known]
            if unknown:
                raise TaskDependencyError(f"task {task.id} depends on unknown task(s): {', '.join(unknown)}")

        remaining = sorted(candidates, key=lambda task: task.sequence)
        ordered: list[RunTask] = []
        emitted: set[str] = set()
        while remaining:
            for index, task in enumerate(remaining):
                if all(dependency in emitted for dependency in task.depends_on):
                    ordered.append(task)
                    emitted.add(task.id)
                    remaining.pop(index)
                    break
            else:
                raise TaskDependencyCycleError([task.id for task in remaining])
        return tuple(ordered)

    def next_task(self, tasks: Sequence[RunTask]) -> RunTask | None:
        """Return the first uncommitted task whose dependencies are committed."""

        ordered = self.order(tasks)
        committed = {task.id for task in ordered if task.status == "committed"}
        for task in ordered:
            if task.status == "committed":
                continue
            if all(dependency in committed for dependency in task.depends_on):
                return task
            # The earliest uncommitted task blocks a sequential run; a later task
            # cannot overtake it without breaking the planner's order.
            return None
        return None

    def pending(self, tasks: Sequence[RunTask]) -> tuple[RunTask, ...]:
        """Return every uncommitted task in execution order."""

        ordered = self.order(tasks)
        return tuple(task for task in ordered if task.status != "committed")
