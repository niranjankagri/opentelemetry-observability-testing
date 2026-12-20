"""Gunicorn settings for the two HTTP services."""

bind = "0.0.0.0:8080"
# One worker, so each service reports one metric stream; threads let a slow payment wait without blocking others
workers = 1
threads = 8
graceful_timeout = 15
# Gunicorn kills a worker that is silent for this long. A frozen container is silent too, and must not lose its work
timeout = 300
# Not used here, and the container user has no home folder to create it in
control_socket_disable = True


def worker_exit(server, worker):  # type: ignore[no-untyped-def]
    """Sends what is left, orders and telemetry, when the container stops. Runs in the worker, where both live."""
    worker.app.wsgi().extensions["shutdown"]()
