#!/usr/bin/env bash
# What the VM's guest says of itself, for tests/vm.py's real boot: run in the
# guest over ssh, as its user (ssh dev@... bash -s < vm_guest_facts.sh).
# Prints a key=value line for each fact; the suite reads them. Not -e: a
# fact that can't be had is left empty, and the rest are still said.
set -uo pipefail

# Who, and whether sudo needs no password.
echo "user=$(id -un)"
if sudo -n true 2>/dev/null; then
  echo "sudo=yes"
fi

# cloud-init: done, and with the seed's instance.
echo "cloud_init=$(cloud-init status --wait 2>/dev/null | sed -n 's/^status: //p')"
echo "instance=$(cloud-init query instance_id 2>/dev/null)"

# The keys that may log in, whole (base64: they have spaces), and the file's
# mode and owner.
echo "keys=$(base64 -w0 < "$HOME/.ssh/authorized_keys")"
echo "keys_file=$(stat -c '%a %U' "$HOME/.ssh/authorized_keys")"

# The CAs cloud-init added, and whether each is in the system's bundle.
for file in /usr/local/share/ca-certificates/*.crt; do
  echo "ca=$(openssl x509 -noout -subject -in "$file")"
  if grep -qF "$(sed -n '2p' "$file")" /etc/ssl/certs/ca-certificates.crt; then
    echo "ca_in_bundle=yes"
  fi
done

# The proxy: logins, apt, and systemd's services.
echo "environment=$(grep '^https_proxy=' /etc/environment)"
echo "apt=$(apt-config dump | grep -i '^Acquire::https::Proxy ')"
echo "systemd=$(systemctl show --property=DefaultEnvironment)"

# The host's SSH key, and the root filesystem's size in GiB.
echo "host_key=$(cut -d ' ' -f 2 /etc/ssh/ssh_host_ed25519_key.pub)"
echo "root_gib=$(df --output=size -B1G / | tail -n 1 | tr -d ' ')"
