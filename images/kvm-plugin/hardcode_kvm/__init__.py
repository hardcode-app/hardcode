"""
HardCode's KVM device plugin: it tells the kubelet that this node can give
containers /dev/kvm, as the resource hardcode-app.github.io/kvm, and hands
the device to the containers that ask for it.

Two processes, in two containers of one pod, each with only what it needs:

- ``probe`` (node.py) looks at the node's /dev/kvm, through the node's /dev
  mounted read-only, as an unprivileged user, and writes what it saw to a
  file the two containers share;
- ``serve`` (plugin.py) is the gRPC service the kubelet talks to, over a
  socket in the kubelet's device-plugin directory. It runs as root, which
  owns that directory, with no capabilities, and never sees the node's
  /dev: it reads the probe's file, and advertises the devices only while
  the rule in node.py says the node's /dev/kvm can be used.

    python3 -m hardcode_kvm serve --group GID --count N
    python3 -m hardcode_kvm probe
"""
