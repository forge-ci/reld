# Run on a recent version of Ubuntu
#
# docker build --progress=plain -t reld-dev-ubuntu . -f docker/ubuntu.Dockerfile
# docker run -it reld-dev-ubuntu

# Use the static musl binary across the development images, including Nix.
FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc AS soldr-tool
COPY ci/soldr-linux.txt /tmp/soldr-linux.txt
RUN pip install --require-hashes -r /tmp/soldr-linux.txt && soldr --version

FROM ubuntu:25.10 AS chef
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
        gcc-loongarch64-linux-gnu \
        g++-loongarch64-linux-gnu \
        binutils-loongarch64-linux-gnu \
        build-essential \
        elfutils \
        rustup \
        vim \
        && \
    rm -rf /var/lib/apt/lists/*
RUN rustup toolchain install nightly && \
    rustup target add --toolchain nightly \
        x86_64-unknown-linux-musl \
        aarch64-unknown-linux-gnu \
        aarch64-unknown-linux-musl \
        riscv64gc-unknown-linux-gnu \
        riscv64gc-unknown-linux-musl \
        loongarch64-unknown-linux-gnu \
        loongarch64-unknown-linux-musl \
        && \
    rustup component add rustc-codegen-cranelift-preview --toolchain nightly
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
