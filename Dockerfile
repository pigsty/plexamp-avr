FROM python:3.11-slim

# Set working directory
WORKDIR /app

# Copy package files
COPY . /app

# Install package dependencies
RUN pip install --no-cache-dir .

# Run the service without root privileges.
RUN groupadd --gid 10001 plexamp \
    && useradd --uid 10001 --gid plexamp --home-dir /app --no-create-home \
        --shell /usr/sbin/nologin plexamp \
    && mkdir -p /data \
    && chown plexamp:plexamp /data

USER 10001:10001

EXPOSE 8080

# Config store for settings made in the web UI (webhooks); mount a volume here
VOLUME ["/data"]

# Command to run on container start
CMD ["plexamp-avr"]