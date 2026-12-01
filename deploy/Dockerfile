FROM python:3.14.7-slim-bookworm@sha256:82bc3c539b8813ada9d68c63b40158fa002f7f33de9bf3312a3dfdc0620dff56 AS python-runtime
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY deploy/requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.lock \
    && pip check && rm /tmp/requirements.lock
USER 10001:10001

FROM python-runtime AS backend
COPY backend/app ./app
COPY contracts/examples/queued-call.json /contracts/examples/queued-call.json
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1"]

FROM python-runtime AS voice
COPY voice/app ./voice
CMD ["python", "voice/realtime_bridge.py"]

FROM nginx:stable-alpine@sha256:8eb04fe3b385090e9aa02961f77398ad09b6bf33ab07f6669a5bb7acce22c0d3 AS frontend
COPY deploy/nginx.conf.template /etc/nginx/templates/default.conf.template
COPY frontend/dist/ /usr/share/nginx/html/
