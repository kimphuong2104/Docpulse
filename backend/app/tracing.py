"""OpenTelemetry setup. Export is optional and never blocks a request or a job."""

import os
from contextlib import contextmanager
from typing import Any, Iterator

_READY = False


def _enabled() -> bool:
    return os.getenv("OTEL_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}


def _redact_value(value: str) -> str:
    if "key=" in value or "Bearer " in value:
        return value.split("?", 1)[0]
    return value


def _request_hook(span: Any, request: Any, *_args: Any, **_kwargs: Any) -> None:
    try:
        url = str(getattr(request, "url", "")).split("?", 1)[0]
        if url:
            span.set_attribute("http.url", url)
            span.set_attribute("url.full", url)
    except Exception:
        return


def init_tracing(service_name: str, app: Any = None) -> None:
    global _READY
    if _READY or not _enabled():
        return
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        class _RedactProcessor(SpanProcessor):
            def on_end(self, span: Any) -> None:
                attributes = getattr(span, "_attributes", None)
                if not isinstance(attributes, dict):
                    return
                for key, value in list(attributes.items()):
                    if isinstance(value, str):
                        attributes[key] = _redact_value(value)

        endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4317")
        name = os.getenv("OTEL_SERVICE_NAME", service_name)
        provider = TracerProvider(resource=Resource.create({"service.name": name}))
        provider.add_span_processor(_RedactProcessor())
        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True, timeout=5))
        )
        trace.set_tracer_provider(provider)
        _READY = True
        try:
            from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

            HTTPXClientInstrumentor().instrument(request_hook=_request_hook)
        except Exception as exc:
            print({"msg": "otel_httpx_skipped", "detail": str(exc)[:160]}, flush=True)
        try:
            from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor

            PsycopgInstrumentor().instrument()
        except Exception as exc:
            print({"msg": "otel_psycopg_skipped", "detail": str(exc)[:160]}, flush=True)
        if app is not None:
            try:
                from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

                FastAPIInstrumentor.instrument_app(app, excluded_urls="health")
            except Exception as exc:
                print({"msg": "otel_fastapi_skipped", "detail": str(exc)[:160]}, flush=True)
        print({"msg": "otel_ready", "service": name, "endpoint": endpoint}, flush=True)
    except Exception as exc:
        print({"msg": "otel_disabled", "detail": str(exc)[:200]}, flush=True)


def current_trace_id() -> str | None:
    try:
        from opentelemetry import trace

        context = trace.get_current_span().get_span_context()
        if context and context.is_valid:
            return format(context.trace_id, "032x")
    except Exception:
        return None
    return None


def capture_traceparent() -> str:
    try:
        from opentelemetry.propagate import inject

        carrier: dict[str, str] = {}
        inject(carrier)
        return str(carrier.get("traceparent") or "")
    except Exception:
        return ""


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Any]:
    try:
        from opentelemetry import trace
    except Exception:
        yield None
        return
    tracer = trace.get_tracer("docpulse")
    with tracer.start_as_current_span(name) as current:
        for key, value in attributes.items():
            if value is None:
                continue
            if isinstance(value, (str, bool, int, float)):
                current.set_attribute(key, _redact_value(value) if isinstance(value, str) else value)
            else:
                current.set_attribute(key, str(value)[:200])
        yield current


@contextmanager
def consume_context(headers: Any) -> Iterator[None]:
    token = None
    try:
        from opentelemetry import context
        from opentelemetry.propagate import extract

        carrier: dict[str, str] = {}
        for key, value in dict(headers or {}).items():
            if isinstance(value, bytes):
                value = value.decode("utf-8", errors="ignore")
            carrier[str(key)] = "" if value is None else str(value)
        token = context.attach(extract(carrier))
    except Exception:
        token = None
    try:
        yield
    finally:
        if token is not None:
            try:
                from opentelemetry import context

                context.detach(token)
            except Exception:
                pass
