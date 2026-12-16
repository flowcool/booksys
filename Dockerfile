FROM ghcr.io/thephaseless/byparr@sha256:c66fa161187b8fa527bfad7eefa2647ea1c553f77df68cbffd6fe83366d1787b AS qualified-python

FROM python:3.14-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS dependencies
COPY --from=qualified-python /home/byparr/.local/share/uv/python/cpython-3.14.10-linux-x86_64-gnu /opt/python
WORKDIR /app
COPY pyproject.toml uv.lock ./
# Compile only in the disposable dependency stage against distro libpq.
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev libpq-dev=17.12-0+deb13u1 \
    && rm -rf /var/lib/apt/lists/* \
    && test -f /opt/python/include/python3.14/Python.h \
    && pip install --no-cache-dir uv==0.9.9 \
    && CC=gcc LDSHARED='gcc -shared' uv sync --frozen --no-dev --no-install-project --no-build-package opencv-python-headless --no-build-package numpy --python /opt/python/bin/python3.14

FROM python:3.14-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS application
ARG BOOKSYS_REVISION
LABEL org.opencontainers.image.revision=$BOOKSYS_REVISION
WORKDIR /app
COPY --from=qualified-python /home/byparr/.local/share/uv/python/cpython-3.14.10-linux-x86_64-gnu /opt/python
COPY --from=dependencies /app/.venv /app/.venv
# Keep user font caches out of the decoder output on read-only roots.
RUN printf 'deb http://deb.debian.org/debian trixie non-free\n' > /etc/apt/sources.list.d/unrar.list \
    && apt-get update && apt-get install -y --no-install-recommends unrar=1:7.1.8-1 poppler-utils=25.03.0-5+deb13u4 fonts-liberation=1:2.1.5-3 fontconfig=2.15.0-2.3 libpq5=17.12-0+deb13u1 libzstd1=1.5.7+dfsg-1+deb13u1 libgssapi-krb5-2=1.21.3-5+deb13u2 libk5crypto3=1.21.3-5+deb13u2 libkrb5-3=1.21.3-5+deb13u2 libkrb5support0=1.21.3-5+deb13u2 zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1 \
        libssl3t64=3.5.10-1~deb13u1 openssl=3.5.10-1~deb13u1 openssl-provider-legacy=3.5.10-1~deb13u1 \
        libc6=2.41-12+deb13u6 libc-bin=2.41-12+deb13u6 \
        login.defs=1:4.17.5-0+deb13u1 passwd=1:4.17.5-0+deb13u1 \
    && sed -i '/<cachedir prefix="xdg">fontconfig<\/cachedir>/d; /<cachedir>~\/.fontconfig<\/cachedir>/d' /etc/fonts/fonts.conf \
    && rm -rf /var/lib/apt/lists/*
RUN /opt/python/bin/python3.14 -m pip uninstall --break-system-packages -y pip && python -m pip uninstall -y pip
RUN /app/.venv/bin/python -c 'import psycopg,sys; from psycopg import pq; assert pq.__impl__ == "c" and sys.version_info[:2] == (3,14) and psycopg.__version__ == "3.3.8"'
RUN /app/.venv/bin/python -c 'from yaml import CSafeLoader'
COPY booksys.py pipeline.py fiches.py mirrors.py mirror_routing.py retirement_history.py ./
COPY booksys_core ./booksys_core
COPY library ./library
COPY ops/library_service.py ops/library_cycle.py ops/retire_packages.py ops/route_mirrors.py ./ops/
COPY LICENSE THIRD_PARTY_NOTICES.md /usr/share/doc/booksys/
COPY third_party/ /usr/share/doc/booksys/third_party/
ENV PSYCOPG_IMPL=c PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH=/app/.venv/bin:$PATH
USER 1000:1000
ENTRYPOINT ["/app/.venv/bin/python"]
CMD ["-m", "library.cli", "--help"]

FROM application AS reader
USER root
RUN printf 'deb http://deb.debian.org/debian trixie non-free\n' > /etc/apt/sources.list.d/unrar.list \
    && apt-get update && apt-get install -y --no-install-recommends bubblewrap zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1 unrar=1:7.1.8-1 tesseract-ocr=5.5.0-1+b1 tesseract-ocr-eng=1:4.1.0-2 tesseract-ocr-fra=1:4.1.0-2 poppler-utils=25.03.0-5+deb13u4 fonts-liberation=1:2.1.5-3 \
    && dpkg-query -W > /app/native-packages.txt \
    && rm -rf /var/lib/apt/lists/*
USER 1000:1000

FROM application AS launcher
COPY --from=docker:29.10.2-cli@sha256:cc8dfc3346c62e18fef4a763004e6a4a09edbe23c2796b5a531bc416fea27439 /usr/local/bin/docker /usr/local/bin/docker

CMD ["-m", "library.cli", "--help"]
