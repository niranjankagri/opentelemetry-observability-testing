# OpenTelemetry observability testing

[![CI](https://github.com/niranjankagri/opentelemetry-observability-testing/actions/workflows/ci.yml/badge.svg)](https://github.com/niranjankagri/opentelemetry-observability-testing/actions/workflows/ci.yml)

Functional tests tell you that a feature works. They do not tell you whether you could find out why it failed at
three in the morning. This project tests the second part: it runs user journeys against five small services and checks
that the **traces, metrics and logs** they send are complete, correctly linked and free of personal data. If not, the
pipeline fails.

![A payment timeout as one trace in Jaeger](docs/images/jaeger-timeout-trace.png)

*The "payment timeout" journey in Jaeger. The checkout gives up after one second, but the payments service goes on and
authorizes the card two seconds later. The customer sees an error although the card is charged. No single service
knows that; the trace does. The checkout therefore cancels the payment, and the contract checks the refund too. Once
payments has confirmed the cancellation, the customer gets one email through the mailer, which had the address from the
first step. (Jaeger writes "Incomplete" because the first parent is the test's own span, which is not exported.)*

## What it proves

The same five journeys run against the healthy services and against nine variants with one deliberate telemetry defect
each. **In every variant the services still give the customer the right answer**, so functional tests stay green. The
gate must block each one, for exactly its own reason:

| Variant | What is broken | Rules that catch it |
|---|---|---|
| `healthy` | nothing | none: the gate passes |
| `lost-context` | the payments service ignores the caller's trace (`OTEL_PROPAGATORS` without `tracecontext`) | `span-missing`, `stray-trace`, `log-missing` |
| `lost-queue-context` | the checkout saves and sends the message for shipping without the trace | `span-missing`, `stray-trace`, `log-missing` |
| `missing-metric` | orders with a failed payment are not counted | `metric-total` |
| `swallowed-error` | the failed payment step is not marked as an error | `span-status`, `span-attribute` |
| `leaked-data` | email address and card number in a log record | `sensitive-data` |
| `leaked-credentials` | a session token and an API key in a log record | `sensitive-data` |
| `uncorrelated-logs` | logs without a trace id | `log-uncorrelated` |
| `high-cardinality` | the order id on a metric: a new time series for every order | `metric-attribute` |
| `leftover-span` | a forgotten debug span in every order | `span-unexpected`, in the strict journey only |

## Do the alerts fire?

Good telemetry is only useful if somebody notices it. `scripts/run_alerts.py` runs the same journeys phase by phase and
asks a real Prometheus which of the [alert rules](alerts/checkout.yaml) fire:

| Phase | `healthy` | `missing-metric` | `late-counter` |
|---|---|---|---|
| normal traffic, with a declined card and an invalid order | quiet | quiet | quiet |
| first timeout | `PaymentTimeout` | `OrdersNotCounted` | **quiet** |
| outage | + `PaymentsUnavailable` | `OrdersNotCounted` | **quiet** |
| second timeout | both | `OrdersNotCounted` | `PaymentTimeout` |

Customers see the same errors in every column. Two lessons:

- **An alert cannot report that its own metric is missing.** With `missing-metric` both payment alerts stay silent.
  `OrdersNotCounted` compares answered requests with counted orders and reports the gap.
- **A counter needs a zero to start from.** In `late-counter` every total is right and the contract is met. But the
  series for timeouts first appears with the value 1, `increase()` sees no step, and the first failure of each kind is
  missed. The healthy service therefore reports every outcome as 0 when it starts.

## Does anybody get the message?

"Firing" is only a state inside Prometheus. `scripts/run_delivery.py` adds a real Alertmanager with the
[configuration of the repository](alertmanager/alertmanager.yaml) and records which messages arrive where:

| Receiver | `healthy` | `wrong-route` | `alertmanager-down` |
|---|---|---|---|
| pager | `PaymentsUnavailable`, refused once and sent again | **nothing** | nothing |
| tickets | `PaymentTimeout`, once for two timeouts | `PaymentTimeout`, **`PaymentsUnavailable`** | nothing |
| heartbeat | every 15 to 20 s | every 15 to 20 s | **nothing** |

Prometheus shows the same firing alerts in all three columns.

- **`wrong-route` is one wrong word** in the severity of the pager route. The outage becomes a ticket and nobody wakes up.
- **`alertmanager-down` cannot be reported by an alert.** So one rule, `Watchdog`, fires all the time, and a monitor
  outside of the chain has to raise the alarm when its messages stop.

### Work in a queue that nobody does

A paid order goes to the shipping service through a queue. If shipping stops, every customer still gets the answer
"paid", and no error appears anywhere. The `backlog` run of the same script shows what happens:

1. Shipping is stopped, one order is paid (HTTP 201) and waits.
2. The checkout reports the waiting orders, because a service that is down cannot report anything. After 30 seconds
   `ShippingBacklog` fires and becomes a ticket.
3. Shipping starts again and takes the order. The tickets get a second message: the alert is over.
4. The shipment is in the **same trace** as the order, although the message waited for more than half a minute.

![A paid order that continues through the queue in the shipping service](docs/images/jaeger-queue-trace.png)

*A paid order in Jaeger: the payment first, then the message to the queue and the work of the shipping service.*

### The queue itself is down

Payment is done, but the message for shipping cannot be sent. The checkout therefore saves the order and the message
**in one database transaction** (outbox pattern), and a relay in the background sends the message later. The `queue-down`
run makes it hard on purpose:

1. The queue is stopped, and one order is paid (HTTP 201). Every attempt to send the message fails.
2. `ShippingBacklog` fires here too, because the saved message counts as waiting.
3. The checkout is **restarted** before the queue comes back. The message is still there and is sent, in the same trace.
4. The message is sent **a second time**, as after a crash between sending and noting it. The carrier recognises the
   order.

The result: one order, one shipment.

### The checkout dies during the payment

The worst moment for a crash is between "the customer has paid" and "the order is saved". `scripts/run_crash.py` creates
it: the checkout gets a SIGKILL while payments is still working.

1. The order is saved as `open` **before** the payment, without card or email. The customer loses the connection.
2. The restarted checkout finds the open order and **asks** payments for the result. It never charges a second time.
3. The first answers are "processing", so it asks again. Then the order is paid, and shipping gets its message.
4. The customer, who never got the HTTP answer, gets **one email** "your order is confirmed". The address went to the
   mailer at the start of the order; the checkout never stored it, and the mailer deletes it once the email is out.

The result: one payment, one shipment, one email, one trace. The killed process could not send its own spans, so the trace has a gap.
The trace id was saved with the order, so everything before and after the gap still belongs together.

### Shipping dies after the parcel

Shipping hands each order to the **carrier**, a stand-in for a parcel service, and confirms the queue message only after
its answer. Confirming first would lose the order when the carrier is down. Confirming after leaves one window: the
parcel exists, and shipping dies before it knows. The message then comes again.

So the parcel is created where it can be recognised: the carrier keeps one parcel per order id and answers a repeat
with 200 instead of 201. It also counts `shop.shipments`, because only it knows whether a parcel is new. The second run
of `scripts/run_crash.py` creates the window: the carrier answers ten seconds after it created the parcel, and shipping
gets a SIGKILL in between. The restarted shipping hands the order over again. The result: one parcel, counted once,
and the log "order was already shipped" in the trace of the order.

### The payment ends after the checkout has given up

A timeout says nothing about the card. So the checkout saves the failed order together with a **cancellation**, and a
background job sends it until payments confirms it. It is safe to repeat, whenever it arrives:

| The cancellation arrives | What payments does |
|---|---|
| before the payment | refuses the payment when it comes |
| while the payment is running | refunds it when it ends |
| after the payment | refunds it |
| a second time | nothing more |

The `payments-frozen` run of `scripts/run_delivery.py` freezes the payments container in the middle of a payment. The
customer gets the timeout, every cancellation goes unanswered, and after 30 seconds `RefundOverdue` becomes a ticket.
Then payments goes on: it charges the card and finds several cancellations waiting. The result: **one** refund, and the
tickets hear that the alert is over. Only then does the customer get the email "the order failed, you pay nothing": the
run checks that the mailer had sent nothing while the refund was overdue.

### The customer hears how it ended

Every order that got a result ends with exactly one email: `confirmed` when it is paid, `failed` when it is not and
costs nothing. Nothing in the checkout's database can identify the customer:

- At the start of the order the checkout hands the address to the **mailer**, a stand-in for an email provider, and
  keeps only the order id. If the mailer is down, the order goes on; the customer only misses the email (a warning log).
- The email waits in the checkout's database in the same transaction as the result, like the message for shipping. For a
  payment without a clear answer it is saved only when payments confirms the cancellation.
- A background job asks the mailer until it answers. The mailer sends the email of an order **once**, so a repeated
  request after a crash or a timeout changes nothing, and then deletes the address, with SQLite's `secure_delete`: a
  plain `DELETE` left the address readable in the file, which a unit test found.

The `mailer-frozen` run freezes the mailer after it got the address. The customer gets the usual answer, the email
waits, and after 30 seconds `EmailsWaiting` becomes a ticket. When the mailer goes on, the requests that piled up send
one email.

## Does the dashboard tell the truth?

After the last phase the run asks a real Grafana for the data behind every panel of the
[dashboard](dashboards/checkout.json), and compares it with what really happened: six orders, of which two timed out and
one met an outage.

![The checkout dashboard after the healthy run](docs/images/dashboard-healthy.png)

| Panel | What happened | `healthy` | `missing-metric` | `late-counter` | `coarse-buckets` |
|---|---|---|---|---|---|
| Orders by outcome | 6 orders | 6 | **3** | **1** | 6 |
| Failed payments | 50 % | 50 % | **0 %** | **100 %** | 50 % |
| Charged without an order | 0 | 0 | 0 | **1** | 0 |
| Checkout time (p95) | about 1 s | 2.4 s | **no data** | 2.4 s | **4.75 s** |
| Orders not counted | 0 | 0 | 3 | 0 | 0 |

- **"Charged without an order"** compares two services: authorized payments minus paid orders and refunds. Both timeouts
  were charged and refunded, so it is 0. Anything else is a customer who paid for nothing, or a wrong metric: with
  `late-counter` one paid order is not counted.
- **`missing-metric` looks perfect.** Half of the orders failed and the panel says 0 %. Only "Orders not counted" gives
  it away.
- **`coarse-buckets` was a real mistake in this project.** The default limits of an OpenTelemetry histogram are made for
  milliseconds, but the metric is in seconds: every order below five seconds looked the same. The contract and the
  alerts were green; only the question "is this number true?" found it.

## How it works

```text
 journeys ──► checkout ──► payments          contracts/checkout.toml
 (own trace id)  │  ├─ queue ─► shipping ─► carrier  │
                 │  └─ mailer                        │
                 └── OTLP ───────┘                   ▼
                       ▼                        telemetrycheck ──► pass, or blocked with reasons
                 OpenTelemetry ── telemetry.jsonl ──►┘
                   Collector
                       └──► Jaeger, Prometheus, Loki (healthy run: can the data also be found there?)
```

1. `scripts/run_stack.py` starts the services and a real OpenTelemetry Collector with Docker Compose. Each journey is
   sent with its own trace id, so its telemetry can be found again.
2. The services are **stopped before anything is read**. They flush on shutdown, so a missing signal was really never
   sent. There is no sleep and no retry in the gate.
3. The Collector writes everything it received, unchanged, to one file. `telemetrycheck` compares that file with the
   contract.

The contract lists the signals of every journey:

```toml
[[journey]]
name = "payment timeout"
request = { quantity = 1, email = "customer@example.com", card = "4000000000000507" }
expect_status = 504

[[journey.span]]
service = "checkout"
name = "checkout.charge"
kind = "INTERNAL"
parent = "checkout: POST /orders"
status = "ERROR"
attributes = { "error.type" = "timeout" }
```

Outgoing calls are named `{method} {url.template}`, as the HTTP conventions recommend: `POST /payments`,
`DELETE /payments/{order_id}`, `POST /emails`. The library names them after the method alone, and once the checkout
called a second service, two spans named `POST` could not be told apart.

A journey with `strict = true` also refuses spans that the contract does not name. Here that is the paid order, the
journey with the most traffic: every extra span is stored and paid for with each order. The other journeys stay open,
so that a library update that adds a span does not block a release.

## Run it

Needs Docker and Python 3.13 or newer.

```bash
pip install -e ".[dev]" -r services/requirements.txt
pytest -m "not stack"                        # unit tests, no containers
python scripts/run_stack.py --all            # all variants, about a minute after the images are pulled
telemetrycheck reports/healthy               # exit code 0
telemetrycheck reports/leaked-data           # exit code 1, with the reasons
python scripts/run_alerts.py                 # which alerts fire and what the dashboard shows
python scripts/run_delivery.py               # which messages reach the pager and the tickets
python scripts/run_crash.py                  # what becomes of an order when the checkout or shipping is killed
pytest tests/stack                           # every variant, backends, alerts, delivery, dashboard, crash
```

`telemetrycheck` returns 0 when the contract is met, 1 when it is not, and 2 when it cannot judge (no telemetry, a
broken contract, a journey that did not run). "No data" never counts as a pass.

![The gate blocks the variant that leaks personal data](docs/images/gate-leaked-data.png)

The report names the place and the kind of data, never the value: the CI log would otherwise be the next leak.

## Design

| Part | Role |
|---|---|
| `services/shop` | The five services: checkout, payments, shipping, carrier, mailer. `signals.py` holds every custom signal, so the business code has no telemetry details |
| `services/shop/defects.py` | The broken variants: subclasses that override one method each (Strategy pattern) |
| `contracts/checkout.toml` | Journeys and expected signals; a new journey needs no code |
| `src/telemetrycheck` | The gate, standard library only: OTLP reader, contract, one function per check, report |
| `scripts/run_stack.py` | One isolated Compose project per variant, always removed afterwards |
| `alerts/checkout.yaml`, `scripts/run_alerts.py` | The alert rules, and the run that checks which of them fire |
| `alertmanager/alertmanager.yaml`, `scripts/run_delivery.py` | Who hears about which alert, and the run that checks it |
| `scripts/run_crash.py` | Kills the checkout during a payment, and shipping after the parcel |
| `dashboards/checkout.json`, `scripts/read_dashboard.py` | The dashboard, and the reader that asks Grafana for each panel |
| `tests/unit` | Each rule against a recorded run with exactly one thing changed; the services with in-memory exporters |
| `tests/stack` | The captured runs: exact reasons per variant, what the three backends answered, the alerts per phase, the messages per receiver, and the dashboard panels |

More detail: [framework design](docs/framework-design.md), [manual test cases](docs/manual-test-cases.md),
[interview questions](docs/interview-questions.md).

## Limits

- Strict mode covers spans only. Extra metrics or log records are allowed in every journey.
- The detectors know card numbers, email addresses, international phone numbers, IBANs of the SEPA countries, bearer
  tokens, JWTs and the API keys of five large providers. Names, postal addresses, national phone numbers and other keys
  are not recognised; forbidden attribute names cover part of that.
- Every trace is sampled. With sampling in production, a single missing trace is normal, and this kind of check belongs
  in the pipeline, not there.
- The backends are only checked for the healthy run and only for "is it there".
- The receivers are stand-ins: that the real pager service calls the right person is not tested.
- The mailer is a stand-in: "sent" means saved as sent. Bounces and spam filters are not part of it.
- If the mailer is down when the order starts, the address never arrives and that customer gets no email. Refusing the
  order instead would cost more.
- If payments never confirms a cancellation, the customer never gets the failure email; `RefundOverdue` says so.
- A refund is only a number in the stand-in for payments. A real one takes days and can fail itself.
- A cancelled order stays failed, also when the payment would have worked. The customer has to order again.
- The carrier is a stand-in: "shipped" means a parcel row. Lost parcels and returns are not part of it.
- If the checkout restarts while the queue is down, it does not know how many messages are in the queue. Until the queue
  is back, only the orders in its outbox count as waiting.
- The databases of the checkout, payments, the mailer and the carrier are files inside the containers: they survive a
  restart, but not a new container.
- The dashboard test checks the numbers, not the drawing: colours and layout were only looked at. A percentile from a
  histogram is an estimate: the timeouts took about 1 s, and the panel can only say "between 1 and 2.5 s".
- A failure in the first second after a start, before the zeros were exported, can still be missed by an alert
  and by the dashboard.
- The services are small stand-ins; the card numbers are public test numbers.

## License

[MIT](LICENSE)
