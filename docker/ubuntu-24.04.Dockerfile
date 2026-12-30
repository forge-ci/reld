# Run on Ubuntu 24.04. We can't just apt install rustup here, so this is a bit different to later
# versions of ubuntu.

# docker build --progress=plain -t reld-dev-ubuntu-24-04 . -f docker/ubuntu-24.04.Dockerfile
# docker run -it reld-dev-ubuntu-24-04

# Use the static musl binary across the development images, including Nix.
FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc AS soldr-tool
COPY ci/soldr-linux.txt /tmp/soldr-linux.txt
RUN pip install --require-hashes -r /tmp/soldr-linux.txt && soldr --version

FROM ubuntu:24.04 AS chef
COPY --from=soldr-tool /usr/local/bin/soldr /usr/local/bin/soldr
RUN apt-get update && \
    apt-get install -y \
        clang \
        clang-format \
        llvm \
        lld \
        mold \
        gdb \
        valgrind \
        less \
        qemu-user \
        gcc-aarch64-linux-gnu \
        g++-aarch64-linux-gnu \
        binutils-aarch64-linux-gnu \
        gcc-riscv64-linux-gnu \
        g++-riscv64-linux-gnu \
        binutils-riscv64-linux-gnu \
        build-essential \
        elfutils \
        vim \
        wget \
        && \
    rm -rf /var/lib/apt/lists/*

RUN wget https://sh.rustup.rs -O rustup-installer && \
    chmod +x rustup-installer && \
    ./rustup-installer -y --default-toolchain 1.98.1

ENV PATH="/root/.cargo/bin:$PATH"

RUN rustup toolchain install nightly \
        --allow-downgrade \
        --target x86_64-unknown-linux-musl,aarch64-unknown-linux-gnu,aarch64-unknown-linux-musl,riscv64gc-unknown-linux-gnu,riscv64gc-unknown-linux-musl \
        --component rustc-codegen-cranelift-preview

COPY rust-toolchain.toml ./
RUN soldr cargo install --locked cargo-chef
WORKDIR /reld

FROM chef AS planner
COPY . .
RUN soldr cargo chef prepare --recipe-path recipe.json

FROM chef AS builder
COPY --from=planner /reld/recipe.json recipe.json
COPY rust-toolchain.toml ./
RUN soldr cargo chef cook --all-targets --recipe-path recipe.json
COPY . .
