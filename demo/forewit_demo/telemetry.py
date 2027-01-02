"""Demo-only aggregate spans. Do not capture arguments, exceptions or record identifiers."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal, get_args

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Tracer

Operation = Literal[
    "retrieval",
    "extraction",
    "validation",
    "approval",
    "delivery",
    "selection",
    "receipt",
    "outbox",
    "approval_wait",
]
Outcome = Literal["ok", "rejected", "retry", "failed", "timeout", "duplicate", "canceled"]
_tracer = ContextVar[Tracer | None]("demo_trace", default=None)


@contextmanager
def observe(exporter: SpanExporter) -> Iterator[None]:
    """Collect only this run. Never retain exporters between trials."""
    provider = TracerProvider(
        resource=Resource({"service.name": "forewit-synthetic"}), shutdown_on_exit=False
    )
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    token = _tracer.set(provider.get_tracer("forewit.demo"))
    try:
        yield
    finally:
        _tracer.reset(token)
        provider.shutdown()


@dataclass
class Result:
    value: Outcome = "ok"

    def outcome(self, value: Outcome) -> None:
        if value not in get_args(Outcome):
            raise ValueError("Unknown result category")
        self.value = value


@contextmanager
def span(operation: Operation) -> Iterator[Result]:
    from .profile import Refused

    if operation not in get_args(Operation):
        raise ValueError("Unknown operation")
    result = Result()
    tracer = _tracer.get()
    if tracer is None:
        yield result
        return
    with tracer.start_as_current_span(
        operation, record_exception=False, set_status_on_exception=False
    ) as active:
        try:
            yield result
        except Refused:
            result.outcome("rejected")
            raise
        except BaseException:
            result.outcome("failed")
            raise
        finally:
            active.set_attribute(
                "outcome", result.value if result.value in get_args(Outcome) else "failed"
            )
