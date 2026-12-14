# HardCode's KVM device plugin (hardcode_kvm): it registers the resource
# hardcode-app.github.io/kvm with the kubelet, and gives the containers
# that ask for it /dev/kvm (helm/hardcode/templates/kvm-plugin.yaml runs
# it). Python from the Ubuntu 26.04 archive; grpcio and protobuf from PyPI,
# as images/kvm-plugin/uv.lock locks them by hash, and none of the
# archive's Python libraries beside them. The kubelet's API (proto/api.proto,
# vendored) becomes Python code here, made by grpcio-tools from the same
# lock in the build stage, which the image doesn't get. Built from the
# repository root:
#   docker build -f images/kvm-plugin/Dockerfile -t hardcode-kvm-plugin .
# Ubuntu 26.04 (resolute), one dated build of it, by digest: Dependabot moves
# it to the next dated build once that is a week old (docs/development.md,
# "Dependencies").
FROM ubuntu:resolute-20261006@sha256:c098726dd9b9733f3e885f8de0ef375206a311b0a317eadc40d347b1115fb944 AS packages

# uv, as the build image has it (images/build/uv/requirements.txt, every file
# checked against its hash by the archive's pip); then the Python libraries
# into /opt/venv, as uv.lock locks them: every file checked against its hash,
# wheels only, so no package's build script runs, on the archive's Python.
# Neither uv nor pip is in the image this stage builds for.
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv \
 && rm -rf /var/lib/apt/lists/*
COPY images/build/uv/requirements.txt /tmp/uv-requirements.txt
RUN python3 -m venv /opt/uv \
 && /opt/uv/bin/pip install \
      --no-cache-dir \
      --require-hashes \
      --only-binary :all: \
      -r /tmp/uv-requirements.txt
COPY images/kvm-plugin/pyproject.toml images/kvm-plugin/uv.lock /tmp/kvm-plugin-python/
RUN UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never /opt/uv/bin/uv sync \
      --project /tmp/kvm-plugin-python \
      --locked \
      --no-build \
      --no-cache \
      --python /usr/bin/python3

# The generator, in an environment of its own (the lock's generate group),
# makes the API's code: api_pb2.py (the messages) and api_pb2_grpc.py (the
# services), for the grpcio and protobuf above.
RUN UV_PROJECT_ENVIRONMENT=/opt/generate UV_PYTHON_DOWNLOADS=never /opt/uv/bin/uv sync \
      --project /tmp/kvm-plugin-python \
      --locked \
      --no-build \
      --no-cache \
      --python /usr/bin/python3 \
      --only-group generate
COPY images/kvm-plugin/proto/api.proto /tmp/proto/api.proto
RUN mkdir /opt/api \
 && /opt/generate/bin/python -m grpc_tools.protoc \
      --proto_path /tmp/proto \
      --python_out /opt/api \
      --grpc_python_out /opt/api \
      /tmp/proto/api.proto

FROM ubuntu:resolute-20261006@sha256:c098726dd9b9733f3e885f8de0ef375206a311b0a317eadc40d347b1115fb944

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 \
 && rm -rf /var/lib/apt/lists/* \
 && userdel --remove ubuntu

# The venv runs on this stage's python3, the same archive package.
COPY --from=packages /opt/venv /opt/venv
COPY --from=packages /opt/api /app
COPY images/kvm-plugin/hardcode_kvm /app/hardcode_kvm

# Unprivileged unless the pod says otherwise: the chart runs the probe as
# this user, and the plugin as root with no capabilities, which is what the
# kubelet's directory needs (docs/security.md).
USER 65532:65532
ENV PATH="/opt/venv/bin:$PATH" PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["python3", "-m", "hardcode_kvm"]
