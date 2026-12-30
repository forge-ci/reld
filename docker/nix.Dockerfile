# Run inside a Nix shell.
#
# docker build --progress=plain -t reld-dev-nix . -f docker/nix.Dockerfile
#
# docker run -it reld-dev-nix

# Use the static musl binary across the development images, including Nix.
FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc AS soldr-tool
COPY ci/soldr-linux.txt /tmp/soldr-linux.txt
RUN pip install --require-hashes -r /tmp/soldr-linux.txt && soldr --version

FROM nixos/nix AS chef
COPY --from=soldr-tool /usr/local/bin/soldr /usr/local/bin/soldr

COPY docker/shell.nix shell.nix
RUN nix-shell --run "rustup toolchain install nightly"

WORKDIR /reld

FROM chef AS planner
COPY . .
COPY docker/shell.nix shell.nix
RUN nix-shell --run "/usr/local/bin/soldr cargo chef prepare --recipe-path recipe.json"

FROM chef AS builder
COPY --from=planner /reld/recipe.json recipe.json
COPY rust-toolchain.toml ./
COPY docker/shell.nix shell.nix
RUN nix-shell --run "/usr/local/bin/soldr cargo chef cook --all-targets --recipe-path recipe.json"
COPY . .

ENTRYPOINT ["nix-shell"]
