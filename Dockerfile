# ---- build stage: compilers are only needed to build tgcrypto (no Linux wheel for CPython 3.11)
FROM ghcr.io/astral-sh/uv:trixie-slim AS builder

RUN apt-get update && \
    apt-get install -y --no-install-recommends build-essential && \
    rm -rf /var/lib/apt/lists/*

ENV UV_NO_DEV=1 \
    UV_LINK_MODE=copy

WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-cache && \
    find .venv -name '*.so' -exec strip --strip-unneeded {} + && \
    cd /root/.local/share/uv/python && \
    for d in cpython-*; do \
        [ -L "$d" ] && continue; \
        cd "$d" && \
        rm -rf include share bin/idle3* bin/pip* bin/2to3* \
            lib/libpython3*.so* lib/libtcl* lib/libtk* lib/tcl* lib/tk* lib/itcl* \
            lib/python3*/site-packages/* lib/python3*/ensurepip lib/python3*/idlelib \
            lib/python3*/tkinter lib/python3*/turtledemo lib/python3*/test \
            lib/python3*/lib-dynload/_tkinter* lib/python3*/config-3*/libpython3*.a && \
        cd ..; \
    done

# ---- runtime stage
FROM debian:trixie-slim

# MALLOC_ARENA_MAX: Motor runs queries on a thread pool; capping glibc malloc arenas stops
# per-thread arenas from holding on to freed memory (~35 MB less after load, same throughput).
ENV PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    PATH="/app/.venv/bin:$PATH" \
    UV_NO_DEV=1 \
    MALLOC_ARENA_MAX=2

# git is only used by update.py (init/add/commit/fetch/reset, all native commands). Its Perl
# dependency only backs git's Perl extras (send-email, svn, ...), so Perl's module files are
# not unpacked (~50 MB). The packages stay registered, so later apt installs keep working.
RUN printf 'path-exclude /usr/share/perl/*\npath-exclude /usr/lib/*/perl/*\n' \
        > /etc/dpkg/dpkg.cfg.d/no-perl-modules && \
    apt-get update && \
    apt-get install -y --no-install-recommends git ca-certificates && \
    rm -rf /etc/dpkg/dpkg.cfg.d/no-perl-modules /var/lib/apt/lists/* /var/cache/debconf/*-old /var/log/*

COPY --from=builder /usr/local/bin/uv /usr/local/bin/uv
COPY --from=builder /root/.local/share/uv/python /root/.local/share/uv/python

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY . .
COPY --from=builder /app/uv.lock ./uv.lock
RUN chmod +x start.sh
CMD ["bash", "start.sh"]
