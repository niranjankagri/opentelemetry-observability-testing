"""Sets up the three OpenTelemetry signals for one service.

Providers are created per service object and passed on explicitly, not registered as process-wide globals. That lets
a unit test run several services in one process, each with its own in-memory exporters.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


@dataclass(frozen=True)
class Telemetry:
    """The providers of one service, plus a logger that exports through them."""

    service: str
    tracers: TracerProvider
    meters: MeterProvider
    logs: LoggerProvider

    @classmethod
    def otlp(cls, service: str) -> Telemetry:
        """Production set-up: OTLP over HTTP. Endpoint and export intervals come from the standard OTEL_* variables."""
        resource = Resource.create({"service.name": service})
        telemetry = cls(
            service,
            TracerProvider(resource=resource),
            MeterProvider([PeriodicExportingMetricReader(OTLPMetricExporter())], resource=resource),
            LoggerProvider(resource=resource),
        )
        telemetry.tracers.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        telemetry.logs.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
        return telemetry

    def logger(self) -> logging.Logger:
        """A standard logger whose records become OpenTelemetry log records, stamped with the current span."""
        logger = logging.getLogger(f"shop.{self.service}")
        logger.setLevel(logging.INFO)
        # Replaced, not added: a second app in the same process (unit tests) must not export every record twice
        logger.handlers = [LoggingHandler(logger_provider=self.logs), logging.StreamHandler()]
        logger.propagate = False
        return logger

    def shutdown(self) -> None:
        """Flushes what is still buffered. Without this, the last spans of a stopped service are lost."""
        self.tracers.shutdown()
        self.meters.shutdown()
        self.logs.shutdown()
