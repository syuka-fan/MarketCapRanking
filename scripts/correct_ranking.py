"""Review an offline packet, or explicitly apply the exact reviewed digest."""

import argparse
import json
from pathlib import Path

from marketcap.correction import deny, execute, packet_for

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("record", type=Path)
    p.add_argument("--document", type=Path)
    action = p.add_mutually_exclusive_group()
    action.add_argument("--apply", metavar="APPROVED_SHA256")
    action.add_argument("--deny", choices=("rejected", "revoked"))
    p.add_argument("--actor", default="")
    p.add_argument("--reason", default="")
    args = p.parse_args()
    record = json.loads(args.record.read_bytes())
    if "rollback" not in record and not args.document:
        p.error("Original document required")
    packet = packet_for(record, args.document.read_bytes()) if args.document else {"record": record}
    result = (
        deny(args.root, packet, args.deny, args.actor, args.reason)
        if args.deny
        else execute(args.root, packet, args.apply)
    )
    print(json.dumps(result, indent=2))
