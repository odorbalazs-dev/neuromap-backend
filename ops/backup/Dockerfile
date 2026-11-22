FROM postgres:18-bookworm

# Official PostgreSQL tools, distro Python and CA trust. age is a pinned upstream release.
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://github.com/FiloSottile/age/releases/download/v1.3.2/age-v1.3.2-linux-amd64.tar.gz -o /tmp/age.tar.gz \
    && echo 'cbe24006683f8eb669266162894b9a522a1af52f2665fbc63a4bb032ed26ac10  /tmp/age.tar.gz' | sha256sum -c - \
    && tar -xzf /tmp/age.tar.gz -C /tmp \
    && install /tmp/age/age /usr/local/bin/age \
    && rm -rf /tmp/age /tmp/age.tar.gz

WORKDIR /opt/backup
COPY --chown=postgres:postgres backup.py monitor.py restore.py entrypoint.py ./
USER postgres
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BACKUP_ENABLED=false BACKUP_MONITOR_ENABLED=false BACKUP_SERVICE_MODE=disabled
# Do not use the PostgreSQL image entrypoint: this is a short-lived job, not a database.
ENTRYPOINT ["python3"]
CMD ["entrypoint.py"]
