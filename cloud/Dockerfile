# Build from the repository root:  fly deploy  (fly.toml points here)
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data PORT=8080
RUN pip install --no-cache-dir anki==26.9.5
# TZ (see fly.toml) needs the time zone database; stop the build if the base image ever drops it.
RUN test -e /usr/share/zoneinfo/America/Los_Angeles
WORKDIR /app
COPY anki-addon/claude_connector/server.py anki-addon/claude_connector/anki_bridge.py \
     anki-addon/claude_connector/study_settings.py cloud/cloud_app.py cloud/transfer.py /app/
EXPOSE 8080
CMD ["python", "/app/cloud_app.py"]
