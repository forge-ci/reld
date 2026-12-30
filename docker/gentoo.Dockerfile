# Run on Gentoo
#
# docker build --progress=plain -t reld-dev-gentoo . -f docker/gentoo.Dockerfile
# docker run -it reld-dev-gentoo

# Use the static musl binary across the development images, including Nix.
FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc AS soldr-tool
COPY ci/soldr-linux.txt /tmp/soldr-linux.txt
RUN pip install --require-hashes -r /tmp/soldr-linux.txt && soldr --version

FROM gentoo/stage3:20251208 AS chef
COPY --from=soldr-tool /usr/local/bin/soldr /usr/local/bin/soldr

RUN echo "dev-util/rustup" >> /etc/portage/package.accept_keywords/reld
RUN emerge-webrsync
# Required for installing binary packages.
RUN getuto
RUN emerge -g dev-util/rustup llvm-core/clang llvm-core/lld
# Ensures the PATH is correct upon running the image.
RUN echo 'export PATH="/root/.cargo/bin:${PATH}"' >> /etc/profile

RUN rustup-init --default-toolchain stable -y
ENV PATH="/root/.cargo/bin:${PATH}"
RUN rustup toolchain install nightly \
        --allow-downgrade \
        --target x86_64-unknown-linux-musl,aarch64-unknown-linux-gnu,aarch64-unknown-linux-musl,riscv64gc-unknown-linux-gnu,riscv64gc-unknown-linux-musl \
        --component rustc-codegen-cranelift-preview
COPY rust-toolchain.toml ./
RUN soldr cargo install --locked cargo-chef
WORKDIR /reld

# This ensures LLVM's PATH update from the emerge is recognized, while also ensuring
# rustup's environment in /root is added to PATH, as Docker does not source
# /etc/profile by default.
CMD ["/bin/bash", "-l"]

FROM chef AS planner
COPY . .
RUN soldr cargo chef prepare --recipe-path recipe.json

FROM chef AS builder
COPY --from=planner /reld/recipe.json recipe.json
COPY rust-toolchain.toml ./
RUN soldr cargo chef cook --all-targets --recipe-path recipe.json
COPY . .
