# Manual test cases

The stack tests (`tests/stack`) written out for a run by hand. A test checks that both lists have
the same ids.

**Preparation:** `python scripts/run_stack.py --all` for TC-701 to TC-709, TC-719 and TC-720; each variant then has a folder in `reports/`.
`python scripts/run_alerts.py` for TC-710 to TC-718; it prints the firing alerts per phase and the value of each panel.
`python scripts/run_delivery.py` for TC-721 to TC-729, TC-732, TC-733, TC-735 and TC-736, `python scripts/run_crash.py` for TC-730, TC-731, TC-734 and TC-737; it prints every message in the order of arrival.

| ID | Title | Priority |
|---|---|---|
| TC-701 | Healthy services meet the contract | High |
| TC-702 | Broken telemetry is blocked for its own reason | High |
| TC-703 | Every variant has an expectation | Low |
| TC-704 | Broken telemetry does not change the service | Medium |
| TC-705 | Jaeger shows each journey as one trace | Medium |
| TC-706 | Loki finds the logs of a journey by trace id | Medium |
| TC-707 | Prometheus counts one order per outcome | Medium |
| TC-708 | The timeout trace shows the late payment | High |
| TC-709 | Reports do not repeat leaked values | High |
| TC-710 | Each failure raises its alert, normal traffic none | High |
| TC-711 | A missing metric silences the alerts but raises the guard | High |
| TC-712 | A counter without a zero hides the first failure of each kind | High |
| TC-713 | Customers see the same errors in every variant | Medium |
| TC-714 | Every panel shows what really happened | High |
| TC-715 | Nobody is charged without an order | High |
| TC-716 | A missing metric makes the dashboard look perfect | High |
| TC-717 | A counter without a zero hides all first events | High |
| TC-718 | Coarse buckets show a wrong time | Medium |
| TC-719 | An extra span blocks only the strict journey | Medium |
| TC-720 | Leaked credentials are named but not repeated | High |
| TC-721 | Each alert reaches its receiver exactly once | High |
| TC-722 | A refused message is sent again | High |
| TC-723 | A typo in the route wakes nobody up | High |
| TC-724 | The heartbeat stops when Alertmanager is down | High |
| TC-725 | Prometheus shows the same alerts in every variant | Medium |
| TC-726 | A message says what happened without customer data | Medium |
| TC-727 | An incident behind the checkout is noticed although customers are happy | High |
| TC-728 | An order keeps its trace while it waits | High |
| TC-729 | A queue outage loses no order and ships none twice | High |
| TC-730 | A crash during the payment loses no order | High |
| TC-731 | The trace connects the order before and after the crash | Medium |
| TC-732 | A refund that has to wait is noticed | High |
| TC-733 | Many cancellations refund the payment once | High |
| TC-734 | The customer of a crashed order gets one email, and the address is forgotten | High |
| TC-735 | The failure email waits until nothing is charged | High |
| TC-736 | An email that has to wait is noticed and sent once | High |
| TC-737 | A crash of shipping after the parcel ships the order once | High |

### TC-701 Healthy services meet the contract

| # | Step | Expected result |
|---|---|---|
| 1 | `telemetrycheck reports/healthy` | `PASSED`, exit code 0 |
| 2 | Read the journey table | "paid order" with 7 spans and 3 logs, "payment timeout" with 8 and 4, "invalid order" with 1 and 1, the other two with 5 and 2 |

### TC-702 Broken telemetry is blocked for its own reason

| # | Step | Expected result |
|---|---|---|
| 1 | `telemetrycheck reports/<variant>` for each variant | `BLOCKED`, exit code 1 |
| 2 | Compare the rules in the report with the table in the README | Exactly the rules listed there, no others |

### TC-703 Every variant has an expectation

| # | Step | Expected result |
|---|---|---|
| 1 | Compare `VARIANTS` in `scripts/run_stack.py` with `EXPECTED` in the stack tests | The same names, plus `healthy` |

### TC-704 Broken telemetry does not change the service

| # | Step | Expected result |
|---|---|---|
| 1 | Read the HTTP column of each variant's report | 201, 402, 504, 502, 400 in every variant |

### TC-705 Jaeger shows each journey as one trace

| # | Step | Expected result |
|---|---|---|
| 1 | Open `reports/healthy/backends.json`, part `traces` | One trace per journey |
| 2 | Count its spans | 7 for "paid order", 8 for "payment timeout", 1 for "invalid order", 5 for the others |

### TC-706 Loki finds the logs of a journey by trace id

| # | Step | Expected result |
|---|---|---|
| 1 | Same file, part `logs` (the query filters by `trace_id`) | 3 records for "paid order", 4 for "payment timeout", 1 for "invalid order", 2 for the others |

### TC-707 Prometheus counts one order per outcome

| # | Step | Expected result |
|---|---|---|
| 1 | Same file, part `orders` (`shop_orders_total`) | Five series, one per outcome, each with the value 1 |

### TC-708 The timeout trace shows the late payment

| # | Step | Expected result |
|---|---|---|
| 1 | Find the trace of "payment timeout" (trace id in `reports/healthy/journeys.json`) | One trace through both services |
| 2 | Read `checkout.charge` | Status error, `error.type` is `timeout` |
| 3 | Read `payments.authorize` in the same trace | No error, `shop.payment.outcome` is `authorized` |

### TC-709 Reports do not repeat leaked values

| # | Step | Expected result |
|---|---|---|
| 1 | Search `reports/leaked-data/telemetry.jsonl` for a test card number | Found: the leak is real |
| 2 | `telemetrycheck reports/leaked-data` | The report names the attribute and the kind of data, not the number |

### TC-710 Each failure raises its alert, normal traffic none

| # | Step | Expected result |
|---|---|---|
| 1 | Read the output for `healthy`, phase "normal traffic" | quiet, although a card was declined and an order rejected |
| 2 | Phase "first timeout" | `PaymentTimeout` |
| 3 | Phase "outage" | `PaymentTimeout` (still on) and `PaymentsUnavailable` |

### TC-711 A missing metric silences the alerts but raises the guard

| # | Step | Expected result |
|---|---|---|
| 1 | Read the output for `missing-metric` | After the first timeout only `OrdersNotCounted`, in all phases |

### TC-712 A counter without a zero hides the first failure of each kind

| # | Step | Expected result |
|---|---|---|
| 1 | Read the output for `late-counter`, phases "first timeout" and "outage" | quiet |
| 2 | Phase "second timeout" | `PaymentTimeout`: now there is a step from 1 to 2 |

### TC-713 Customers see the same errors in every variant

| # | Step | Expected result |
|---|---|---|
| 1 | Compare `statuses` in `reports/alerts/<variant>/alerts.json` | 201, 402, 400, then 504, 502, 504 in every variant |

### TC-714 Every panel shows what really happened

| # | Step | Expected result |
|---|---|---|
| 1 | Read the panels printed for `healthy`, rounded | Orders: paid 1, declined 1, rejected 1, timeout 2, unavailable 1 |
| 2 | Payments | authorized 3, declined 1, unavailable 1 |
| 3 | The other panels | Failed payments 50 %, p95 between 1 and 2.5 s, orders not counted 0 |

### TC-715 Nobody is charged without an order

| # | Step | Expected result |
|---|---|---|
| 1 | Read "Charged without an order" for `healthy` | 0: both timeouts were charged and refunded |
| 2 | Read it for `late-counter` | 1, because a paid order is missing in the metric |

### TC-716 A missing metric makes the dashboard look perfect

| # | Step | Expected result |
|---|---|---|
| 1 | Read "Failed payments" for `missing-metric` | 0 %, although three of six orders failed |
| 2 | Read "Orders not counted" | 3 |

### TC-717 A counter without a zero hides all first events

| # | Step | Expected result |
|---|---|---|
| 1 | Read "Orders by outcome" for `late-counter` | Only one timeout, although six orders were sent |

### TC-718 Coarse buckets show a wrong time

| # | Step | Expected result |
|---|---|---|
| 1 | Read "Checkout time (p95)" for `coarse-buckets` | 4.75 s |
| 2 | Compare the other panels with `healthy` | The same |

### TC-719 An extra span blocks only the strict journey

| # | Step | Expected result |
|---|---|---|
| 1 | `telemetrycheck reports/leftover-span` | `BLOCKED` with one violation, for "paid order" |
| 2 | Read the column "Spans in trace" | One more than in `healthy` in four journeys; the other three are allowed to have it |

### TC-720 Leaked credentials are named but not repeated

| # | Step | Expected result |
|---|---|---|
| 1 | Search `reports/leaked-credentials/telemetry.jsonl` for `eyJ` and `sk_test_` | Found: the leak is real (the values are made up) |
| 2 | `telemetrycheck reports/leaked-credentials` | `BLOCKED`: a `jwt` in `session` and an `api-key` in `provider`, 5 times each, without the values |

### TC-721 Each alert reaches its receiver exactly once

| # | Step | Expected result |
|---|---|---|
| 1 | Read the messages of `healthy` that were answered with 200 | `pager`: `PaymentsUnavailable` once; `tickets`: `PaymentTimeout` once, although two orders timed out |

### TC-722 A refused message is sent again

| # | Step | Expected result |
|---|---|---|
| 1 | Read the two messages to `pager` in `healthy` | Answered 503, then 200 |

### TC-723 A typo in the route wakes nobody up

| # | Step | Expected result |
|---|---|---|
| 1 | Read the messages of `wrong-route` | Nothing for `pager`; `tickets` got both alerts |

### TC-724 The heartbeat stops when Alertmanager is down

| # | Step | Expected result |
|---|---|---|
| 1 | Read the messages to `heartbeat` in `healthy` and `wrong-route` | At least two |
| 2 | Read the messages of `alertmanager-down` | None |

### TC-725 Prometheus shows the same alerts in every variant

| # | Step | Expected result |
|---|---|---|
| 1 | Compare the last phase in `reports/delivery/<variant>/delivery.json` | `PaymentTimeout`, `PaymentsUnavailable` and `Watchdog` fire in all three |

### TC-726 A message says what happened without customer data

| # | Step | Expected result |
|---|---|---|
| 1 | Read the alerts in the messages of `healthy` | Each has a summary; no card number, email address or token |

### TC-727 An incident behind the checkout is noticed although customers are happy

For `backlog` (shipping stopped) and `queue-down` (queue stopped):

| # | Step | Expected result |
|---|---|---|
| 1 | Read `order` in `reports/delivery/<incident>/delivery.json` | HTTP 201 |
| 2 | Read the messages to `tickets` | `ShippingBacklog` with the status `firing`, later with `resolved`, nothing else |

### TC-728 An order keeps its trace while it waits

| # | Step | Expected result |
|---|---|---|
| 1 | Read `waited_seconds` in the same file | More than 30 |
| 2 | Search `reports/delivery/<incident>/telemetry.jsonl` for the trace id of the order | It contains `process paid-orders` from the service `shipping` |

### TC-729 A queue outage loses no order and ships none twice

| # | Step | Expected result |
|---|---|---|
| 1 | Count the spans `send paid-orders` in `reports/delivery/queue-down/telemetry.jsonl` | One without an error, at least one with an error |
| 2 | Read the last value of `shop.shipments` (counted by the carrier) | 1 |
| 3 | Read the logs of `shipping` | "order shipped", then "order was already shipped" |

### TC-730 A crash during the payment loses no order

| # | Step | Expected result |
|---|---|---|
| 1 | Read `reports/crash/crash.json` | `open` during the payment, `paid` afterwards |
| 2 | Read the logs in `reports/crash/telemetry.jsonl` | "payment finished", "order recovered", "order shipped" and "email sent", each once |

### TC-731 The trace connects the order before and after the crash

| # | Step | Expected result |
|---|---|---|
| 1 | Search `reports/crash/telemetry.jsonl` for the `trace_id` from `crash.json` | One `payments.authorize`, several `checkout.recover`, one `process paid-orders` |
| 2 | Look for `POST /orders` of the checkout | Missing: the killed process could not send it |

### TC-732 A refund that has to wait is noticed

| # | Step | Expected result |
|---|---|---|
| 1 | Read `order` in `reports/delivery/payments-frozen/delivery.json` | HTTP 504 |
| 2 | Read the messages to `tickets` | `RefundOverdue` with the status `firing`, later with `resolved` |

### TC-733 Many cancellations refund the payment once

| # | Step | Expected result |
|---|---|---|
| 1 | Count the spans `checkout.cancel` in `reports/delivery/payments-frozen/telemetry.jsonl` | Several with an error, one without |
| 2 | Read the logs of `payments` | "payment finished" and "payment refunded", each once |
| 3 | Read the logs of `mailer` | "email sent" once |

### TC-734 The customer of a crashed order gets one email, and the address is forgotten

| # | Step | Expected result |
|---|---|---|
| 1 | Read `emails` and `addresses_left` in `reports/crash/crash.json` | One email of the kind `confirmed`; 0 addresses left in the mailer |
| 2 | Follow the parents of `mailer.send` in `reports/crash/telemetry.jsonl` | `POST /emails` of the mailer, `POST /emails` of the checkout, `checkout.notify`, then `checkout.recover`: the restarted checkout asked for it, in the trace of the order |

### TC-735 The failure email waits until nothing is charged

| # | Step | Expected result |
|---|---|---|
| 1 | Read `emails_during` in `reports/delivery/payments-frozen/delivery.json` | `{}`: while the refund was overdue, no email was sent |
| 2 | Read `emails` | One email of the kind `failed` |

### TC-736 An email that has to wait is noticed and sent once

| # | Step | Expected result |
|---|---|---|
| 1 | Read `order` in `reports/delivery/mailer-frozen/delivery.json` | HTTP 201: the customer did not notice the frozen mailer |
| 2 | Read the messages to `tickets` | `EmailsWaiting` with the status `firing`, later with `resolved` |
| 3 | Count the spans `checkout.notify` in `reports/delivery/mailer-frozen/telemetry.jsonl` | Several with an error, one without |
| 4 | Read `emails`, the log "email sent" and the metric `shop.emails` | One `confirmed` email, one log, a total of 1 |

### TC-737 A crash of shipping after the parcel ships the order once

| # | Step | Expected result |
|---|---|---|
| 1 | Read `reports/crash-shipping/crash.json` | HTTP 201, one order id in `parcels` |
| 2 | Read the metric `shop.shipments` in `reports/crash-shipping/telemetry.jsonl` | A total of 1 |
| 3 | Read the logs of `shipping` | Only "order was already shipped": the killed process logged nothing, the restarted one found the parcel |
| 4 | Read the `POST /parcels` spans of the carrier in the trace of the order | One answered 201, one 200 |
