# SPDX-License-Identifier: BUSL-1.1
# Backup runner image: the standard PostgreSQL client tools (pg_dump/pg_restore/
# psql from the base image) plus GnuPG for optional symmetric encryption at rest
# (BACKUP_PASSPHRASE, roadmap B5). Kept intentionally tiny -- it is
# only the base image with its pending security updates plus gnupg.
#
# Build (from the repository root):
#   docker build -t procworks-backup deploy/backup
# The bundled Compose stack builds it automatically for the `backup` service.
# The same image, by the same digest, as the database service of the stack.
FROM postgres:16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93

# Security updates of the operating system published since that build. Docker
# keeps the result of a step as long as its input is unchanged; the version of
# ProcWorks is part of the input, so the first build after an update fetches
# them anew (Compose passes it, see docker-compose.full.yml).
ARG PROCWORKS_VERSION=unset
RUN apk --no-cache -U upgrade

# `gosu` switches from root to the database user when the base image starts as a
# database server. A backup never starts one (the entrypoint is a script), so
# the tool is not part of this image.
RUN rm -f /usr/local/bin/gosu

# gnupg provides `gpg` for unattended symmetric encryption (--passphrase-fd 0).
RUN apk add --no-cache gnupg

# The scripts are mounted (Compose) or injected via ConfigMap (Helm) at runtime,
# so no COPY is needed here; the image only supplies the tools.
