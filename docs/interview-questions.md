# Interview questions

Questions this project can answer with running code.

### 1. Why test telemetry at all?

Because nobody notices that it is broken until an incident, when it is needed. A lost trace context or an uncounted
error changes nothing for the customer, so functional tests stay green. TC-704 shows this: all nine broken variants
answer every request correctly.

### 2. What are traces, metrics and logs each good for?

A metric says that something is wrong and how often. A trace says where in the chain. A log says what exactly happened
at one point. They are worth most together, which is why the gate checks the link: every log must carry the trace id
and the id of the span it was written in.

### 3. How does a trace continue from one service to the next?

The caller sends a `traceparent` header with the trace id and its span id. The receiver reads it and makes its own span
a child of that span. If one service ignores the header, the trace splits in two. The `lost-context` variant does that,
and the gate reports missing spans in the journey and stray ones elsewhere.

### 4. How do you avoid flaky tests when telemetry is sent in the background?

By not guessing a waiting time. The services are stopped before the data is read, and they flush on shutdown. What is
missing afterwards was never sent.

### 5. How do you know the gate itself works?

Each rule has a unit test that changes one thing in a recorded healthy run. Nine broken variants of the real services
must be blocked for exactly their own reason. CI also insists on exit code 1: code 2 means the gate could not judge.

### 6. What is high cardinality, and why is it a defect?

Every combination of attribute values on a metric is its own time series. An order id creates one per order, which
makes the metrics backend slow and expensive. Such an id belongs on the span or the log. The contract lists the
allowed attributes of each metric.

### 7. How do you keep personal data out of telemetry?

First by not putting it there: all custom signals are in one file that is easy to review. Then by checking: forbidden
attribute names, and detectors on every value in all signals, including span events and resource attributes. A
redaction step in the Collector is a useful second line, but it would hide the mistake from this check.

### 8. Why does the card detector use a check digit?

Telemetry is full of long numbers, and the Luhn check removes nine out of ten. That is not enough: one in ten timestamps
passes it by chance. So the first digit counts too. Payment cards start with 2 to 6, today's timestamps with 1.

### 9. Is a declined card an error?

Not for the service: it did its job. The server span stays unset and the log is a warning. A timeout or an outage is an
error. If both look the same, an alert on the error rate fires whenever customers mistype a card number.

### 10. What did the timeout journey show?

The checkout answers 504 after one second, while the payments service authorizes the card two seconds later. The
customer may pay for an order that failed. The fix would be an idempotency key and a cancellation or reconciliation;
the telemetry test makes sure the case can be seen.

### 11. Why a Collector instead of exporting straight to the backends?

The services know one address and one protocol. Where the data goes is configuration. Here the same data goes to a file
for the gate and to three backends without a change in the services.

### 12. What would you do differently in production?

Sample traces, but keep all that contain errors. Run this check in the pipeline, and watch the Collector's own metrics
for refused or dropped data.

### 13. How do you test an alert rule?

`promtool` feeds made-up numbers into the rule, which checks its logic quickly. It cannot tell whether the service sends
such numbers. Here real journeys run against the real services, and a real Prometheus says which alerts fire. Normal
traffic must stay quiet, because an alert that fires without a reason is soon ignored.

### 14. How can an alert stay silent although the failure happened?

Two ways are tested. The metric is not sent, so the rule has nothing to look at; a second rule that compares two
independent counters notices it. Or the series first appears with the value 1, and `increase()` needs an earlier sample
to see a step. Reporting every outcome as 0 at the start solves that.

### 15. How do you prove that an alert did not fire?

By proving first that it could have. The test waits until Prometheus has the data of all requests and has evaluated the
rules on it, with nothing pending. Asking right after the request would always find silence.

### 16. How do you test a dashboard?

Send traffic whose result you know, then ask Grafana for the data behind each panel and compare the numbers. "The panel
shows data" is not enough: a broken variant shows 0 % failed payments while half of the orders fail.

### 17. How can a p95 be wrong although every measurement is right?

A histogram stores only how many values fell below each limit. If the first limit is 5 s, all faster requests look the
same, and the estimate lands near 5 s. The limits must fit the unit and the times that matter, here the 1 s timeout.

### 18. Which panel would you add first to a shop's dashboard?

One that compares two systems, such as authorized payments minus paid orders. Each service can look healthy on its own
while customers pay for orders that failed.

### 19. Should a telemetry contract refuse everything it does not know?

Not everywhere. A library update may add a harmless span, and the pipeline would be red without a defect. For the
journey with the most traffic it is worth it: a forgotten debug span costs money with every order. So strict is a switch
per journey.

### 20. How do you find secrets without many false alarms?

By looking for what makes them special, not for "long random text", because every trace id is long random text. Many
providers give their keys a fixed prefix, a JWT has two JSON parts, an IBAN has a length per country and check digits.
Every detector is tested with similar harmless values and with thousands of random ids.

### 21. The alert fires in Prometheus. Is that enough?

No. It still has to pass the routing, and the receiver has to accept it. One wrong word in a route sends an outage to the
ticket queue. So the test looks at what the receivers got, not at the state in Prometheus.

### 22. Who tells you that the alerting itself is broken?

Not an alert, because it would take the same broken way. One rule fires all the time, and a monitor outside of the chain
raises the alarm when its messages stop. This is called a dead man's switch.

### 23. What do you check in a message besides its arrival?

That it comes once, not for every evaluation. That it is sent again after a failed delivery. That it says in one
sentence what happened. And that it holds no customer data, because messages end up in mails and chats.

### 24. How does a trace get through a message queue?

The sender writes the trace context into the message, and the receiver continues from there. For HTTP a library does
that, for messages it is often your own code, and forgetting it causes no error. The variant `lost-queue-context` forgets
it: the shipment is done, but its trace belongs to no order.

### 25. How do you test asynchronous work without waiting times?

The services are stopped in the direction of the data, and the consumer empties the queue before it stops. After that
everything is done, and the test can read.

### 26. How do you notice that a background service is down?

Not from its own metrics, because it sends none, and not from errors, because there are none. The side that fills the
queue reports how many orders wait. An alert fires when that lasts longer than 30 seconds.

### 27. What is the outbox pattern, and how do you test it?

The order and the message about it are saved in one database transaction, and a background job sends the message later. So
a queue outage cannot lose an order. My test stops the queue, pays for an order, restarts the checkout and starts the
queue again. The order must be shipped, in the same trace.

### 28. Why can a message arrive twice, and what do you do about it?

The sender may crash after sending and before noting it. Then it sends again, because losing the order would be worse. The
receiver must recognise the repeat. My test sends the message a second time and expects one shipment.

### 29. The service crashes right after the customer has paid. What happens to the order?

It was saved as open before the payment. After the restart the checkout asks payments for the result and finishes the
order. My test kills the process with SIGKILL in the middle of the payment and expects one payment and one shipment.

### 30. Why not simply repeat the payment after a crash?

It could charge the customer twice, and it would need the card number, which must not be stored. Asking for the result is
safe as often as you like.

### 31. What does a crash do to a trace?

The spans of the killed process are lost, because they are sent when they end. The trace id was saved with the order, so
the later work still belongs to the same trace. The gap itself shows where the process died.

### 32. The payment timed out. Was the customer charged?

Nobody knows at that moment, and that is the point: a timeout is not a "no". The checkout cancels the payment, and
payments refunds it if the card was charged. The cancellation is saved first and repeated until it is confirmed.

### 33. What makes a request safe to repeat?

The second one must change nothing. Payments saves which orders were cancelled and refunds only the first time. It must
not forget that in a restart: then it would confirm a cancellation and refund nothing. It also refuses a payment that arrives after its cancellation.

### 34. How do you test that repeated requests do no harm?

Freeze the other service instead of stopping it. Connections are still accepted, so the repeated requests pile up and all
arrive when it goes on. My test counts several cancellations and exactly one refund.

### 35. The customer lost the connection during a crash. How do they find out what happened?

From one email. The restarted checkout finds the result, and the email "confirmed" or "failed, you pay nothing" waits in
the same transaction as that result. A background job sends it until the mailer takes it, and the mailer sends the email
of an order once, so asking twice is harmless. My crash test kills the checkout mid-payment and counts one email.

### 36. Where do you keep the customer's email address for that?

Not in the checkout. It goes to the mailer at the start of the order, and the checkout keeps the order id. The mailer
deletes it once the email is out, with `secure_delete`, because a plain SQLite `DELETE` left it readable in the file. A
unit test reads the raw file bytes; that is how I found it.

### 37. Your own gate refused your new attribute. What did you do?

It was `shop.email.kind`, holding only "confirmed" or "failed", and `*email*` is a forbidden key. I renamed it instead
of adding an exception: an exception would let the next attribute with an address in it through too. A gate is only
worth something if its owner follows it.

### 38. Shipping crashed after the parcel was created. Does the customer get two parcels?

No. The message is confirmed only after the carrier answered, so it comes again, and the carrier keeps one parcel per
order id: the second request gets 200 instead of 201 and creates nothing. Confirming first would be worse, because a
crash would then lose the order. My crash run slows the carrier's answer to ten seconds and kills shipping in between:
one parcel, counted once. The rule behind it: whoever does the work recognises the repeat, because only it knows.
