#!/usr/bin/env python3
"""
A stand-in for ``curl`` posting an extension query to the Marketplace, for
tests/images.py: what ``hardcode-install-extensions --verify`` asks to learn
whether each extension's publisher has a verified domain.

The query arrives on stdin (``--data-binary @-``), one criterion per id. The
answer lists every id the fake Marketplace ($FAKE_MARKETPLACE, the same
directory fake_code.py installs from) has, with its publisher verified unless
the id is in $FAKE_UNVERIFIED (comma separated). Asked for version properties
(flag 16), it lists each extension's dependencies and pack members as the
real Marketplace does: what its manifest says, or what the manifest's
``listed`` says, for an extension the Marketplace describes short of what
its package pulls in. With $FAKE_MARKETPLACE_DOWN
set, it fails as curl does when the server can't be reached. With
$FAKE_CURL_LOG set, each call's arguments are added to that file, a line
per call.

With $FAKE_MARKETPLACE_RECORDED naming a file, the answer is the real
Marketplace's, recorded in that file, instead: those of its extensions that
were asked about, as they were.
"""

import json
import os
import sys
from pathlib import Path


def recorded_answer(path: Path, wanted: list[str]) -> dict:
    """
    The extensions of the real Marketplace's answer in *path* whose ids are
    in *wanted*, in an answer of the same shape.
    """
    answer = json.loads(path.read_text(encoding="utf-8"))
    extensions = []

    for extension in answer["results"][0]["extensions"]:
        extension_id = f"{extension['publisher']['publisherName']}.{extension['extensionName']}".lower()
        if extension_id in wanted:
            extensions.append(extension)

    return {"results": [{"extensions": extensions}]}


def main() -> int:
    """
    Answer the query on stdin, or fail as an unreachable server.
    """
    calls = os.environ.get("FAKE_CURL_LOG")
    if calls:
        with open(calls, "a", encoding="utf-8") as handle:
            handle.write(" ".join(sys.argv[1:]) + "\n")

    if os.environ.get("FAKE_MARKETPLACE_DOWN"):
        print("curl: (7) Failed to connect to marketplace.visualstudio.com", file=sys.stderr)
        return 7

    query = json.loads(sys.stdin.read())
    wanted = [criterion["value"].lower() for criterion in query["filters"][0]["criteria"]]
    with_properties = bool(query.get("flags", 0) & 16)

    recorded = os.environ.get("FAKE_MARKETPLACE_RECORDED")
    if recorded:
        print(json.dumps(recorded_answer(Path(recorded), wanted)))
        return 0

    market = Path(os.environ["FAKE_MARKETPLACE"])
    unverified = {item.strip().lower() for item in os.environ.get("FAKE_UNVERIFIED", "").split(",") if item.strip()}

    extensions = []
    for extension_id in wanted:
        if not (market / f"{extension_id}.json").exists():
            continue

        publisher, name = extension_id.split(".", 1)
        extension = {
            "extensionName": name,
            "publisher": {
                "publisherName": publisher,
                "displayName": publisher.title(),
                "isDomainVerified": extension_id not in unverified,
            },
        }

        if with_properties:
            manifest = json.loads((market / f"{extension_id}.json").read_text(encoding="utf-8"))
            listed = manifest.get("listed", manifest)
            extension["versions"] = [
                {
                    "version": "1.0.0",
                    "properties": [
                        {
                            "key": "Microsoft.VisualStudio.Code.ExtensionDependencies",
                            "value": ",".join(listed.get("extensionDependencies", [])),
                        },
                        {
                            "key": "Microsoft.VisualStudio.Code.ExtensionPack",
                            "value": ",".join(listed.get("extensionPack", [])),
                        },
                    ],
                }
            ]

        extensions.append(extension)

    print(json.dumps({"results": [{"extensions": extensions}]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
