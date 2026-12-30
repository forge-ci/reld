# Run on a recent version of alpine Linux
#
# docker build --progress=plain -t reld-dev-alpine . -f docker/alpine.Dockerfile
# docker run -it reld-dev-alpine

# Use the static musl binary across the development images, including Nix.
FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc AS soldr-tool
COPY ci/soldr-linux.txt /tmp/soldr-linux.txt
RUN pip install --require-hashes -r /tmp/soldr-linux.txt && soldr --version

FROM rust:1.98.1-alpine AS chef
COPY --from=soldr-tool /usr/local/bin/soldr /usr/local/bin/soldr
RUN wget -qO- https://github.com/LukeMathWalker/cargo-chef/releases/download/v0.1.70/cargo-chef-x86_64-unknown-linux-musl.tar.gz | tar -xzf- && \
    mv cargo-chef /usr/local/bin
RUN rustup toolchain install nightly && \
    rustup component add rustc-codegen-cranelift-preview --toolchain nightly

RUN apk add build-base lld clang clang-extra-tools bash

WORKDIR /reld

FROM chef AS planner
COPY . .
RUN soldr cargo chef prepare --recipe-path recipe.json

FROM chef AS builder
COPY --from=planner /reld/recipe.json recipe.json
COPY rust-toolchain.toml ./
RUN soldr cargo chef cook --all-targets --recipe-path recipe.json
COPY . .
