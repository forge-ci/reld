FROM rust:1.98.1-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    CARGO_HOME=/bosn/cargo-home \
    CARGO_TARGET_DIR=/bosn/target \
    PATH=/usr/local/cargo/bin:/bosn/cargo-home/bin:${PATH}

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        clang \
        lld \
        mold \
        python3 \
        python3-venv \
        time \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /reld
COPY ci/soldr-linux.txt /tmp/soldr-linux.txt
RUN python3 -m venv /tmp/reld-soldr \
    && /tmp/reld-soldr/bin/pip install --require-hashes -r /tmp/soldr-linux.txt
ENV PATH=/tmp/reld-soldr/bin:${PATH}
COPY . .
