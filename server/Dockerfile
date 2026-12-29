FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Mirror tooling lives next to the API so a single node can run the whole stack.
# aptly/createrepo-c/dnf/rsync/gpg are only invoked by sync runs, never by requests.
RUN apt-get update && apt-get install -y --no-install-recommends \
        aptly gnupg rsync createrepo-c dnf ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app/server
COPY server/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY server/ /app/server/
COPY agent/ /app/agent/
COPY deploy/ /app/deploy/
COPY ui/ /app/ui/
# operator scripts are HTTP clients; bundling them lets an operator run them inside
# the container with no python on the host
COPY scripts/ /app/scripts/

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin pf \
    && mkdir -p /srv/repo \
    && chown -R pf:pf /srv/repo /app
USER pf

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/healthz', timeout=3).status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
