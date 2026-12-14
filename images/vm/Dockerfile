# The VM sidecar (hardcode_vm.py, its entrypoint): an Ubuntu 26.04 virtual
# machine run by qemu with KVM, in a container of a profile's VS Code pod.
# qemu, qemu-img and cloud-localds from the Ubuntu 26.04 archive; the guest
# it boots is Ubuntu's 26.04 cloud image, one dated release of it, baked in
# here. hardcode_vm.py says what the pod gives it (its settings and mounts).
# Built from this folder:
#   docker build -t hardcode-vm images/vm
# The test suite builds the runtime stage alone, which is everything but the
# cloud image (tests/vm.py).
#
# amd64 only: qemu-system-x86_64, for KVM on x86 nodes, and an amd64 guest.
# The release builds every image for its runner's platform, which is amd64.
#
# Ubuntu 26.04 (resolute), one dated build of it, by digest: Dependabot moves
# it to the next dated build once that is a week old (docs/development.md,
# "Dependencies").
FROM ubuntu:resolute-20261006@sha256:c098726dd9b9733f3e885f8de0ef375206a311b0a317eadc40d347b1115fb944 AS cloud-image

# The cloud image: a release's serial (its date) and the image's SHA-256,
# which maintenance/pins.py vendor moves to the newest release that is a
# week old, with the checksum from that release's SHA256SUMS. Not pinned
# yet (the serial below names no release): pins.py vendor --write pins it,
# where cloud-images.ubuntu.com can be reached.
ARG CLOUD_IMAGE_SERIAL=00000000
ARG CLOUD_IMAGE_SHA256_AMD64=0000000000000000000000000000000000000000000000000000000000000000

# gpgv from the archive; the cloud images' signing key is the base image's
# own (ubuntu-keyring's /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg).
# The release's SHA256SUMS must be signed by that key and list the pinned
# checksum, and the image must have it.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gpgv \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /download
RUN set -eu; \
    release="https://cloud-images.ubuntu.com/releases/26.04/release-${CLOUD_IMAGE_SERIAL}"; \
    image="ubuntu-26.04-server-cloudimg-amd64.img"; \
    for file in SHA256SUMS SHA256SUMS.gpg "$image"; do \
      curl \
        --fail \
        --silent \
        --show-error \
        --location \
        --proto '=https' \
        --tlsv1.2 \
        --remote-time \
        --output "$file" \
        "$release/$file"; \
    done; \
    gpgv --keyring /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg SHA256SUMS.gpg SHA256SUMS; \
    signed="$(awk -v name="$image" '$2 == name || $2 == "*" name { print $1 }' SHA256SUMS)"; \
    if [ "$signed" != "$CLOUD_IMAGE_SHA256_AMD64" ]; then \
      echo "the release's signed SHA256SUMS has ${signed:-no line} for $image, not the pinned $CLOUD_IMAGE_SHA256_AMD64" >&2; \
      exit 1; \
    fi; \
    echo "$CLOUD_IMAGE_SHA256_AMD64  $image" | sha256sum --check --strict -

FROM ubuntu:resolute-20261006@sha256:c098726dd9b9733f3e885f8de0ef375206a311b0a317eadc40d347b1115fb944 AS runtime

# qemu for x86 guests (with SeaBIOS and libslirp, user-mode networking),
# qemu-img, and cloud-localds for the seed; python3 for the entrypoint, the
# standard library only. The user the VM runs as, uid 1000.
#
# No setuid or setgid bit is left on anything (su, mount, passwd, …): in the
# chart's privileged fallback the container can't have
# allowPrivilegeEscalation false, and such a program would be a way from
# uid 1000 to root in a privileged container. tests/vm.py checks.
RUN apt-get update \
 && apt-get install -y --no-install-recommends qemu-system-x86 qemu-utils cloud-image-utils python3 \
 && rm -rf /var/lib/apt/lists/* \
 && userdel --remove ubuntu \
 && groupadd --gid 1000 hardcode \
 && useradd --uid 1000 --gid 1000 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin hardcode \
 && find / -xdev -perm /6000 -exec chmod a-s {} +

COPY --chmod=0755 hardcode_vm.py /usr/local/bin/hardcode-vm

USER 1000:1000
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["/usr/local/bin/hardcode-vm"]

# The cloud image last, in a layer of its own: a new release changes this
# layer alone.
FROM runtime
COPY --from=cloud-image --chmod=0444 /download/ubuntu-26.04-server-cloudimg-amd64.img /opt/hardcode-vm/ubuntu-26.04-server-cloudimg-amd64.img
# qcow2, as the entrypoint runs it.
RUN qemu-img info --output=json /opt/hardcode-vm/ubuntu-26.04-server-cloudimg-amd64.img \
  | python3 -c 'import json, sys; sys.exit(json.load(sys.stdin)["format"] != "qcow2")'
