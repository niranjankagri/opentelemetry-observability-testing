# One image for all services; stack/compose.yaml chooses which one to start.
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir --no-deps -r requirements.txt
COPY gunicorn.conf.py .
COPY shop shop
USER 10001
CMD ["gunicorn", "shop.checkout:create_app()"]
