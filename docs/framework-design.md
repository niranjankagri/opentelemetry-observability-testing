# Framework design

## Decisions

**Read from the Collector, not from the backends.** The gate reads what the services sent, in the standard OTLP format,
before any backend renamed, sampled or dropped it. Jaeger, Prometheus and Loki are asked only whether the data arrived.
Replacing a backend changes no rule.

**Stop first, then read.** A test that polls for telemetry must choose a waiting time: too short is flaky, too long is
slow, and a missing signal always costs the full wait. Here the services are stopped first. The worker's exit hook in
`services/gunicorn.conf.py` flushes all three signals, then the Collector is stopped and its file is complete. Only the
backend queries poll, because arrival there is asynchronous; they stop as soon as everything is there.

**The test starts the trace.** Each journey sends its own `traceparent` header. Its spans and logs are then found by
trace id, and the first span must have the test's span as its parent, which checks propagation at the front door too.

**Exact totals.** Each run starts new containers, so every counter starts at zero and the expected total is the number
of journeys that should add to it. A metric counted twice fails, just like one that is never counted.

**Broken variants are part of the suite.** A gate that has never blocked anything is unproven. Each variant has one
defect, and the stack tests demand exactly the rules that belong to it.

**Expected errors belong to the contract.** A declined card is not a server error, a timeout is. Marking everything as
an error is as useless for alerting as marking nothing, so every span has an expected status.

## Exit codes

| Code | Meaning |
|---:|---|
| 0 | The telemetry meets the contract |
| 1 | It does not; the report lists the reasons |
| 2 | The gate cannot judge: no telemetry, an invalid contract, or a journey that did not run |

CI accepts only code 1 from a broken variant. Otherwise a crash of the gate would look like a detection.

## Rules

| Rule | Fails when |
|---|---|
| `journey-status` | a journey got the wrong HTTP status |
| `span-missing`, `span-duplicate` | an expected span is not there exactly once |
| `span-parent`, `span-kind`, `span-status`, `span-attribute` | a span is there but wrong |
| `span-unexpected` | a service took part that must stay out of the journey |
| `stray-trace` | spans belong to a trace that no journey started |
| `metric-total` | a series did not grow by the expected number |
| `metric-unit`, `metric-attribute` | a metric has another unit or an undeclared attribute |
| `log-missing`, `log-uncorrelated`, `log-span`, `log-severity` | a log record is absent, has no trace id, belongs to another span or has the wrong level |
| `sensitive-data` | a forbidden attribute name, or a value that looks like a card number, email address or token |

## Add a journey

1. Add a `[[journey]]` block with its request and expected signals to `contracts/checkout.toml`.
2. Run `python scripts/run_stack.py` and `telemetrycheck reports/healthy`.
3. Record the new fixture: copy `telemetry.jsonl` and `journeys.json` from `reports/healthy` to `tests/fixtures/healthy`.

A misspelled field, an unknown parent span or an undefined metric is refused when the contract is loaded, so a typo
cannot switch a rule off.

## Found while building it

- `OTEL_PROPAGATORS=none` is a valid setting, but with opentelemetry-instrumentation-flask 0.67b2 every traced request
  then failed with HTTP 500. The `lost-context` variant therefore uses `baggage` alone, a likelier mistake anyway.
- The HTTP conventions treat a 402 differently on each side: the client span is an error, the server span is not. The
  contract states both, so nobody has to remember it.
