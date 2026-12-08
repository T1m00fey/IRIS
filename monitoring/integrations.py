"""Bounded metrics for integration hooks used by Core and Voice."""

from prometheus_client import Counter, Gauge, Histogram

from .events import Dependency, Result


class IntegrationMetrics:
    def __init__(self, registry):
        self.outcomes = Counter(
            "iris_integration_operations_total", "Integration operation outcomes", ("integration", "result"),
            registry=registry,
        )
        self.duration = Histogram(
            "iris_integration_operation_duration_seconds", "Integration operation duration", ("integration",),
            registry=registry,
        )
        self.status = Gauge(
            "iris_integration_up", "Last explicit readiness observation", ("integration",), registry=registry,
        )
        self.checked_at = Gauge(
            "iris_integration_checked_timestamp_seconds", "Time of last explicit readiness observation",
            ("integration",), registry=registry,
        )

    def observe(self, dependency: Dependency, result: Result, seconds: float) -> None:
        for outcome in Result:
            self.outcomes.labels(dependency.value, outcome.value)
        self.outcomes.labels(dependency.value, result.value).inc()
        self.duration.labels(dependency.value).observe(seconds)

    def check(self, dependency: Dependency, available: bool) -> None:
        self.status.labels(dependency.value).set(int(available))
        self.checked_at.labels(dependency.value).set_to_current_time()
