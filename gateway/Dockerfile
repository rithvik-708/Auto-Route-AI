# syntax=docker/dockerfile:1
# LLM inference gateway: one image, two processes.
#   web:    the default CMD (uvicorn, one process; scale with instances, not workers)
#   worker: python -m app.worker   (Shadow-Eval consumers; run with SHADOW_EVAL_WORKER_ENABLED=false on web)
#   deploy: alembic upgrade head   (run once per deploy, before the new release starts)

FROM python:3.12-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY requirements.txt requirements.lock ./
# Wheels are built in a throwaway stage so the runtime image has no compiler caches.
RUN python -m venv /opt/venv && /opt/venv/bin/pip install -r requirements.txt -c requirements.lock

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    APP_ENV=production \
    PORT=8000
WORKDIR /srv
COPY --from=build /opt/venv /opt/venv
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app

RUN useradd --create-home --uid 10001 gateway
USER gateway

EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import os,sys,urllib.request; sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/health', timeout=2).status == 200 else 1)"

# One uvicorn process per container: the telemetry sink, event publisher and Shadow-Eval
# dispatcher are in-process queues, and all shared state (breakers, threshold, queue) is in Redis,
# so horizontal scaling is by instance. --timeout-graceful-shutdown lets in-flight requests and
# streams finish on SIGTERM; the lifespan then drains telemetry/events and closes pools.
CMD ["sh", "-c", "exec uvicorn app.main:app_factory --factory --host 0.0.0.0 --port \"$PORT\" --no-access-log --proxy-headers --forwarded-allow-ips='*' --timeout-graceful-shutdown 25 --timeout-keep-alive 75"]
