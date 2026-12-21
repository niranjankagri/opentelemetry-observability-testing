# Framework design

## Decisions

**Read from the Collector, not from the backends.** The gate reads what the services sent, in the standard OTLP format,
before any backend renamed, sampled or dropped it. Jaeger, Prometheus and Loki are asked only whether the data arrived.
Replacing a backend changes no rule.

**Stop first, then read.** A test that polls for telemetry must choose a waiting time: too short is flaky, too long is
slow, and a missing signal always costs the full wait. Here the services are stopped first. The worker's exit hook in
`services/gunicorn.conf.py` flushes all three signals, then the Collector is stopped and its file is complete. Only the
backend queries poll, because arrival there is asynchronous; they stop as soon as everything is there.

**Work in the background is no exception.** The services are stopped in the direction of the data: first the checkout,
then shipping. The checkout sends what is left in its outbox before it ends, and shipping empties the queue before it
ends. So "stopped" also means "everything is done", and the test needs no waiting time for the queue either.

**The trace is saved with the order.** The request is over when the relay sends the message, perhaps minutes later. So the
outbox keeps the `traceparent` next to the order, and the relay continues that trace.

**After a crash: ask, do not repeat.** A repeated charge would need the card, and storing it is the bigger risk. So
payments can be asked for the result of an order. "Unknown" is only final after ten seconds, because the request may
still be on its way.

**Recovered orders have their own counter.** `OrdersNotCounted` compares the answered requests with `shop.orders`. A
recovered order was never answered, so in that counter it would hide one order that is really missing.

**Cancel instead of asking first.** After a timeout the checkout could ask for the result and then refund. Between the two
the payment can still change. One request that payments can apply at any moment has no such gap, and it can be repeated.
In
the database of payments one rule decides: charged, cancelled, not refunded yet. So either the payment or the cancellation
refunds, never both and never none.

**A clear "no" is not cancelled.** 503 and a declined card say that nothing was charged. A timeout, a lost connection and
any other server error say nothing, so only these lead to a cancellation.

**The address lives with the mailer, not in the checkout.** The checkout needs the email address only for the one email
at the end of an order, possibly after a crash. Storing it would put personal data into a database that holds every
order. So the checkout hands it to the mailer before anything is saved or charged, and keeps only the order id. The
alternative, storing the address and deleting it after sending, was rejected: a crash before the delete leaves it there,
and the database file keeps deleted rows readable unless `secure_delete` is on.

**One email per order, decided by the mailer.** The checkout's notifier works like the relay: an email is crossed off
only after the mailer took it, so a crash in between asks twice. The mailer recognises the order and sends nothing the
second time. For an unclear payment the email is saved only when the cancellation is confirmed, in the same
transaction, because it promises that nothing is charged.

**One parcel per order, decided by the carrier.** Shipping used to remember shipped orders in the queue for seven days,
written together with the confirmation of the message. Shipping came first, so a crash between the two shipped twice;
the other order would lose the order instead. Now shipping hands the order to the carrier and confirms the message only
after its answer, and the carrier keeps one parcel per order id. The window is still there, but a repeat in it creates
nothing. The carrier also counts `shop.shipments`: only it knows whether a parcel is new.

**Client spans are named by URL template.** With a second service, two spans named `POST` under one request could not be
told apart, and the gate reported them as duplicates. A `request_hook` names them `{method} {url.template}` and sets
`url.template`, as the HTTP conventions recommend. The order id in a path becomes `{order_id}`, so the names stay few.

**At least once, plus recognising repeats.** A message is deleted from the outbox after it was sent, never before. A crash
in between sends it twice. Losing an order is worse than a repeated message, and shipping can recognise a repeat.

**The trace travels inside the message.** For HTTP the instrumentation adds the `traceparent` header by itself. A message
only carries what the code puts into it, so this is where a trace is lost most easily. The contract asks for the span of
shipping as a child of the span that sent the message.

**The test starts the trace.** Each journey sends its own `traceparent` header. Its spans and logs are then found by
trace id, and the first span must have the test's span as its parent, which checks propagation at the front door too.

**Exact totals.** Each run starts new containers, so every counter starts at zero and the expected total is the number
of journeys that should add to it. A metric counted twice fails, just like one that is never counted.

**Broken variants are part of the suite.** A gate that has never blocked anything is unproven. Each variant has one
defect, and the stack tests demand exactly the rules that belong to it.

**Expected errors belong to the contract.** A declined card is not a server error, a timeout is. Marking everything as
an error is as useless for alerting as marking nothing, so every span has an expected status.

**Silence must be proven too.** "The alert did not fire" is also true when the test asks too early. So the alert run
waits until Prometheus has the data of every request sent, has evaluated the rules after the next export, and has no
pending alert. Only then are the states recorded. The production rules are used unchanged; only the evaluation interval
of the test's Prometheus is shorter.

**Two kinds of check for one metric.** The contract compares totals, the alerts look at increases. `late-counter` meets
the contract and still silences the alerts, so neither check replaces the other.

**The heartbeat is the clock of the delivery run.** How long must a test wait before it may say "the pager got nothing"?
The heartbeat goes the same way as every alert and is slower than their waiting times. Two heartbeats after the last
alert, everything that was due has arrived. Only the run without Alertmanager has to wait for a time limit.

**Broken configurations are made from the real one.** `wrong-route` is the repository's Alertmanager file with one word
replaced when the run starts. A copy in the repository would become outdated without anybody noticing.

**The dashboard is read through Grafana.** The queries could be copied from the file and sent to Prometheus. Asking
Grafana also covers the file itself, its data source and variables such as `$__range`. The test compares numbers, not
pictures: a screenshot would only prove that something was drawn.

**Each layer has a defect that only it can find.** The contract finds a leaked card number, the alert run finds the
missing zero, the dashboard run finds wrong histogram limits. That is the reason to have all three.

**Strict is a choice per journey.** If every journey refused unknown spans, each update of an instrumentation library
could turn the gate red without a defect, and a gate that cries wolf gets switched off. So the strict check is used
where extra spans cost the most, and a failure there is worth a look.

**A detector needs a sign that harmless values do not have.** Telemetry is full of ids and timestamps, and one false
alarm per week is enough to get a gate switched off.

| Detector | The sign |
|---|---|
| `card-number` | first digit 2 to 6, 13 to 19 digits, valid check digit |
| `iban` | country of the SEPA area, the exact length for that country, valid check digits |
| `phone-number` | international form with `+`, 9 to 15 digits |
| `email-address` | `@` and a domain with a dot |
| `jwt` | two parts that are JSON objects in base64 |
| `bearer-token` | the word "bearer" followed by a token |
| `api-key` | the fixed prefix of AWS, GitHub, Stripe, Slack or Google, or the header of a private key |

A unit test runs every detector over thousands of random UUIDs, trace ids and timestamps.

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
| `span-unexpected` | a service took part that must stay out of the journey, or a strict journey has a span that the contract does not name |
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

## Add an alert

1. Add the rule to `alerts/checkout.yaml`. Use `increase` only on a series that starts at 0.
2. Add a phase that triggers it to `PHASES` in `scripts/run_alerts.py`, if no journey does yet.
3. Add it to the expected alerts in `tests/stack/test_alerts.py`, and to the expected receiver in `test_delivery.py`.
   An alert with a new severity goes to the tickets until `alertmanager/alertmanager.yaml` has a route for it.

## Add a panel

1. Add it to `dashboards/checkout.json`, or export the dashboard from Grafana. Keep the `uid` and use instant queries.
2. Add its title and the true value to `tests/stack/test_dashboard.py`. A panel without an expectation fails the tests.

## Add a detector

1. Add a function to `DETECTORS` in `src/telemetrycheck/sensitive.py` and its name to `contracts/checkout.toml`.
2. Add values that it must find, and similar values that it must not, to `test_detectors`. Join made-up secrets with
   `fake(...)`, or a secret scanner reports the test file.

## Found while building it

- Payments kept its results in memory. Once in CI, Gunicorn killed the worker that had just been unfrozen, because it had
  been silent for more than 30 seconds. The new worker confirmed every cancellation and refunded nothing. The card was
  charged 0.5 seconds earlier. Payments now has a database, and the tests restart it between the charge and the
  cancellation.
- With the queue down, its length is unknown. The first version reported nothing then, so the alert stayed silent in
  exactly the incident it is made for. Now the messages in the outbox count as waiting too, and the
  last known length of the queue stays valid during the outage.
- Prometheus sends a firing alert again only after a minute. In one run it was 73 ms faster than Alertmanager at the
  start, and the first alert was lost for that minute. Prometheus now waits for Alertmanager. In production this means:
  after a restart of Alertmanager an alert can be up to a minute late.
- The first card detector relied on the check digit alone. One in ten timestamps in milliseconds or nanoseconds passes
  that check by chance, so a service that logs a timestamp would have failed the gate at random. The first digit tells
  them apart.
- `shop.checkout.duration` used the default histogram limits (0, 5, 10, 25, ...), which fit milliseconds, with a metric
  in seconds. The p95 panel showed 4.75 s for every mix of orders. It is now a broken variant, `coarse-buckets`.
- `OTEL_PROPAGATORS=none` is a valid setting, but with opentelemetry-instrumentation-flask 0.67b2 every traced request
  then failed with HTTP 500. The `lost-context` variant therefore uses `baggage` alone, a likelier mistake anyway.
- The mailer deleted the address once the email was out, but a unit test still found it in the database file: SQLite's
  `DELETE` only marks the space as free. `PRAGMA secure_delete = ON` overwrites it.
- The first name of the email attribute was `shop.email.kind`. The gate refused it: `*email*` is a forbidden key,
  meant for the address. The value was harmless ("confirmed", "failed"), but an exception would have weakened the rule
  for every future attribute, so the attribute became `shop.notification.kind`.
- Shipping died when the queue was down at its start, and nothing started it again. It was hidden by timing: shipping
  always started before the `queue-down` run stopped the queue. Waiting for the healthy carrier made it start a moment
  later, and the backlog alert never ended. Shipping now waits for the queue at the start, as it does while working.
- The HTTP conventions treat a 402 differently on each side: the client span is an error, the server span is not. The
  contract states both, so nobody has to remember it.
