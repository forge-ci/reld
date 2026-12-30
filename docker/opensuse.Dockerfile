# Runs on openSUSE
#
# docker build --progress=plain -t reld-dev-opensuse . -f docker/opensuse.Dockerfile
# docker run -it reld-dev-opensuse

FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS soldr-tool
COPY ci/soldr-linux.txt /tmp/soldr-linux.txt
RUN pip install --require-hashes -r /tmp/soldr-linux.txt && soldr --version

FROM opensuse/tumbleweed@sha256:bfea8333fdc849c349914e12a21a77cfb15111a17ebf973e9eaf234df4751f26 AS chef
COPY --from=soldr-tool /usr/local/bin/soldr /usr/local/bin/soldr
RUN zypper install -y -t pattern devel_C_C++ && \
    zypper install -y \
        rustup \
        clang \
        glibc-devel-static \
        cross-aarch64-gcc16 \
        cross-aarch64-binutils \
        cross-riscv64-gcc16 \
        cross-riscv64-binutils \
        qemu-linux-user \
        lld \
        llvm-gold \
        vim \
        less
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
