FROM python:3.11-slim

# Set working directory
WORKDIR /app

# Copy package files
COPY . /app

# Install package dependencies
RUN pip install --no-cache-dir .

# Run the service without root privileges.
RUN groupadd --gid 1000 plexamp \
    && useradd --uid 1000 --gid plexamp --home-dir /app --no-create-home \
        --shell /usr/sbin/nologin plexamp \
    && mkdir -p /data \
    && chown plexamp:plexamp /data

USER 1000:1000

EXPOSE 8080

# Config store for settings made in the web UI (webhooks); mount a volume here
VOLUME ["/data"]

# Command to run on container start
CMD ["plexamp-avr"]