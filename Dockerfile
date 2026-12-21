FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534

# Copy uv from its official image. Pinning the version and digest makes builds repeatable.
COPY --from=ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 /uv /uvx /bin/

# Configure Python, Django, and the virtual environment created by uv.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DJANGO_SETTINGS_MODULE=config.settings.production \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Copy dependency files first so Docker can cache the dependency layer.
COPY pyproject.toml uv.lock ./

# Install production dependencies exactly as recorded in uv.lock.
RUN uv sync --locked --no-dev --no-install-project

# Copy the application source, templates, static assets, and event batches.
COPY . .

# collectstatic needs production settings, but not the real production secret.
# Generate a disposable key that exists only for this build command.
RUN DJANGO_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(64))')" \
    DJANGO_ALLOWED_HOSTS=localhost \
    python manage.py collectstatic --noinput

# Prepare the startup script and persistent-volume mount point.
RUN chmod +x docker-entrypoint.sh && mkdir -p /data

# Document the port on which Gunicorn will listen.
EXPOSE 8080

ENTRYPOINT ["./docker-entrypoint.sh"]
