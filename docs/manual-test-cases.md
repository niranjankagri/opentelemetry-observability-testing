# Manual test cases

The stack tests (`tests/stack/test_captured_runs.py`) written out for a run by hand. A test checks that both lists have
the same ids.

**Preparation for all cases:** `python scripts/run_stack.py --all`. Each variant then has a folder in `reports/`.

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

### TC-701 Healthy services meet the contract

| # | Step | Expected result |
|---|---|---|
| 1 | `telemetrycheck reports/healthy` | `PASSED`, exit code 0 |
| 2 | Read the journey table | Four journeys with 5 spans and 2 logs, "invalid order" with 1 and 1 |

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
| 2 | Count its spans | 5, and 1 for "invalid order" |

### TC-706 Loki finds the logs of a journey by trace id

| # | Step | Expected result |
|---|---|---|
| 1 | Same file, part `logs` (the query filters by `trace_id`) | 2 records per journey, 1 for "invalid order" |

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
