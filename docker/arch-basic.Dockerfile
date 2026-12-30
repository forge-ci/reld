# Run on Arch Linux with no rustup.
#
# docker build --progress=plain -t reld-dev-arch-basic . -f docker/arch-basic.Dockerfile
#
# docker run -it reld-dev-arch-basic

# Use the static musl binary across the development images, including Nix.
FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc AS soldr-tool
COPY ci/soldr-linux.txt /tmp/soldr-linux.txt
RUN pip install --require-hashes -r /tmp/soldr-linux.txt && soldr --version

FROM archlinux:base-20260628.0.549485 AS chef
COPY --from=soldr-tool /usr/local/bin/soldr /usr/local/bin/soldr

RUN pacman --noconfirm -Syu \
    wget \
    less \
    gcc \
    clang \
    lld \
    rust

RUN wget -qO- https://github.com/LukeMathWalker/cargo-chef/releases/download/v0.1.71/cargo-chef-x86_64-unknown-linux-musl.tar.gz | tar -xzf- && \
    mv cargo-chef /usr/local/bin

WORKDIR /reld

FROM chef AS planner
COPY . .
RUN soldr cargo chef prepare --recipe-path recipe.json

FROM chef AS builder
COPY --from=planner /reld/recipe.json recipe.json
COPY rust-toolchain.toml ./
RUN soldr cargo chef cook --all-targets --recipe-path recipe.json
COPY . .
