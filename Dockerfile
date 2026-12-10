FROM python:3.11-slim

# Install system dependencies (including curl for health checks)
RUN apt-get update && apt-get install -y \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY app.py .
COPY templates/ ./templates/
COPY static/ ./static/

# Plan 029: opt-in cron release importer. Copied (not COPY scripts/) so
# this image only ever gains the one script it needs, matching the
# .dockerignore re-admission above. It is never invoked by CMD below --
# only by the release-import Compose service / host crontab.
COPY scripts/release_source_ingest.py ./scripts/release_source_ingest.py
COPY scripts/ipa_inspection.py ./scripts/ipa_inspection.py
COPY scripts/apk_inspection.py ./scripts/apk_inspection.py
# Plan 087: app.py imports certificate_inspection at import time.
COPY scripts/certificate_inspection.py ./scripts/certificate_inspection.py
# Plan 092: app.py imports this at import time (Telegram channel jobs).
COPY scripts/telegram_channel_source.py ./scripts/telegram_channel_source.py
# The README's Garage switch runs these inside this image (dry run by default).
COPY scripts/migrate_ipas_to_garage.py ./scripts/migrate_ipas_to_garage.py
COPY scripts/migrate_icons_to_garage.py ./scripts/migrate_icons_to_garage.py

# Create non-root user for security
RUN groupadd -r altstore && useradd -r -g altstore altstore \
    && mkdir -p /app/data \
    && chown -R altstore:altstore /app

# Switch to non-root user
USER altstore

# The commit this image was built from, served at /api/version so a deploy
# can be checked without guessing which routes the running image has.
# Placed last: changing it per commit must not bust the layers above.
ARG FEATHER_VERSION=dev
ENV FEATHER_VERSION=$FEATHER_VERSION

# Expose port
EXPOSE 5000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:5000/source.json || exit 1

# Run the app
CMD ["python", "app.py"]
# FROM python:3.11-slim
#
# WORKDIR /app
#
# # Install system dependencies including curl for healthcheck
# RUN apt-get update && apt-get install -y \
#     gcc \
#     curl \
#     && rm -rf /var/lib/apt/lists/* \
#     && apt-get clean
#
# # Copy requirements first for better caching
# COPY requirements.txt .
# RUN pip install --no-cache-dir -r requirements.txt
#
# # Copy application files
# COPY app.py .
#
# # Create data directory for source.json
# RUN mkdir -p /app/uploads
#
# # Expose port
# EXPOSE 5000
#
# # Set environment variables
# ENV FLASK_APP=app.py
# ENV PYTHONUNBUFFERED=1
#
# # Run the application
# CMD ["python", "-u", "app.py"]
