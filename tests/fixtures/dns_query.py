"""
Asks a DNS server for each name's IPv4 addresses and says what it answered.

tests/proxy.py runs this beside a profile's CoreDNS, on its network, to
see which names it answers. The server is the first argument (a name the
container's own DNS resolves, or an address), the names the rest, and the
answer is one line each, the addresses sorted:

    mssql.mssql.svc.cluster.local NOERROR 10.89.0.5
    db.mssql.mssql.svc.cluster.local NXDOMAIN
    pypi.org TIMEOUT

A plain UDP query of the standard library's, so that the image needs no
DNS tools.
"""

import random
import socket
import struct
import sys

TIMEOUT = 3  # seconds
RCODES = {0: "NOERROR", 1: "FORMERR", 2: "SERVFAIL", 3: "NXDOMAIN", 4: "NOTIMP", 5: "REFUSED"}
TYPE_A = 1
CLASS_IN = 1


def question(identifier: int, name: str) -> bytes:
    """
    A query for *name*'s A records, recursion desired.
    """
    header = struct.pack("!HHHHHH", identifier, 0x0100, 1, 0, 0, 0)
    labels = b"".join(bytes([len(label)]) + label.encode("ascii") for label in name.rstrip(".").split("."))

    return header + labels + b"\x00" + struct.pack("!HH", TYPE_A, CLASS_IN)


def skip_name(message: bytes, offset: int) -> int:
    """
    The offset just past the name that starts at *offset*: its labels up to
    the empty one, or up to a pointer (two bytes, the top two bits set) to
    an earlier name.
    """
    while True:
        length = message[offset]
        if length == 0:
            return offset + 1
        if length & 0xC0 == 0xC0:
            return offset + 2

        offset += 1 + length


def answer(message: bytes) -> tuple[str, list[str]]:
    """
    The response code of a reply, and the IPv4 addresses among its answers.
    """
    _, flags, questions, answers, _, _ = struct.unpack("!HHHHHH", message[:12])
    rcode = RCODES.get(flags & 0x000F, str(flags & 0x000F))

    offset = 12
    for _ in range(questions):
        # The name, then its type and class.
        offset = skip_name(message, offset) + 4

    addresses = []
    for _ in range(answers):
        offset = skip_name(message, offset)
        kind, _, _, length = struct.unpack("!HHIH", message[offset : offset + 10])
        offset += 10

        if kind == TYPE_A and length == 4:
            addresses.append(socket.inet_ntoa(message[offset : offset + 4]))
        offset += length

    return rcode, sorted(addresses)


def ask(server: str, name: str) -> str:
    """
    One line: *name*, what *server* answered, and the addresses.
    """
    identifier = random.randrange(1 << 16)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
        connection.settimeout(TIMEOUT)
        connection.sendto(question(identifier, name), (server, 53))

        try:
            while True:
                reply, _ = connection.recvfrom(4096)
                # A late reply to an earlier question isn't this one's.
                if struct.unpack("!H", reply[:2])[0] == identifier:
                    break
        except socket.timeout:
            return f"{name} TIMEOUT"

    rcode, addresses = answer(reply)

    return " ".join([name, rcode, *addresses])


def main() -> None:
    server = socket.gethostbyname(sys.argv[1])

    for name in sys.argv[2:]:
        print(ask(server, name))


if __name__ == "__main__":
    main()
