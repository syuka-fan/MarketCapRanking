"""Offline, explicitly reviewed corrections. Never called by live collection."""

import base64
import hashlib
import json
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from urllib.parse import urlparse

from marketcap.historical_audit import fingerprint
from marketcap.models import DataError, Settings, positive
from marketcap.providers.yahoo import (
    issuer_name,
    select_universe,
    ticker_capitalization,
    validate_closed_quote,
    validate_listing,
)
from marketcap.ranking import rank_instruments
from marketcap.session_recovery import recovery_lock
from marketcap.share_integrity import validate_snapshot
from marketcap.storage import Store, atomic_json, json_bytes


def require(ok, message):
    if not ok:
        raise DataError(message)


def identifier(packet):
    return hashlib.sha256(json_bytes(packet)).hexdigest()


def packet_for(record, document):
    require(
        document.strip() and hashlib.sha256(document).hexdigest() == record["document_sha256"],
        "Wrong source document",
    )
    return {"record": record, "document": base64.b64encode(document).decode()}


def revision(root, label, key):
    require(len(key) == 64 and all(c in "0123456789abcdef" for c in key), "Invalid parent")
    path = root / "snapshots" / label / "revisions" / key
    snap = json.loads((path / "snapshot.json").read_bytes())
    require(
        fingerprint(snap) == key
        and snap["trade_date"] == label
        and json.loads((path / "complete.json").read_bytes())["revision"] == key,
        "Invalid revision",
    )
    return snap


def propose(root, old, packet):
    info = packet["record"]
    label = old["trade_date"]
    key = identifier(packet)
    require(
        not old["is_demo"]
        and old.get("is_final_close", True)
        and info["day"] == label
        and info["base"] == fingerprint(old),
        "Stale correction",
    )
    if "rollback" in info:
        require(
            old.get("correction", {}).get("approval") == info["rollback"], "Rollback not applicable"
        )
        parent = revision(root, label, old["correction"]["base"])
        proof = json.loads(
            (root / "corrections" / label / (info["rollback"] + ".json")).read_bytes()
        )
        require(
            identifier(proof) == info["rollback"] and propose(root, parent, proof) == old,
            "Broken correction chain",
        )
        return parent
    require(
        packet_for(info, base64.b64decode(packet["document"], validate=True)) == packet,
        "Invalid proof",
    )
    url = urlparse(info["source_url"])
    require(
        url.scheme == "https"
        and url.hostname
        and info["reason"].strip()
        and info["reviewer"].strip()
        and info["basis"] == "exact_close",
        "Missing reviewed closing evidence",
    )
    t = info["ticker"]
    new = deepcopy(old)
    rows = {r["ticker"]: r for r in new["rankings"]}
    require(t in rows, "Unknown ticker")
    row = rows[t]
    sec = next(r for r in old["securities"] if r["ticker"] == t)
    require(
        all(info[k] == row[k] for k in ("issuer_id", "instrument_id", "security_type"))
        and info["exchange"] == sec["exchange"]
        and info["previous_units"] == row["shares_outstanding"],
        "Wrong listing or prior units",
    )
    units = positive(info["units"], "shares")
    require(
        units != Decimal(info["previous_units"])
        and info["provider"] in {"Yahoo Finance", "TradingView"},
        "Invalid replacement",
    )
    close = next(r["close"] for r in old["prices"] if r["ticker"] == t)
    bundle = json.loads(base64.b64decode(packet["document"]))
    require(
        bundle["trade_date"] == label and not bundle.get("previous_shares"), "Wrong closing bundle"
    )
    selected, listings, _ = select_universe(bundle, Settings(security_types=("CS", "ADR", "ETF")))
    require(t in selected and t in listings, "Missing listed observation")
    listing, quote = listings[t], selected[t]
    validate_listing(quote, listing)
    original = root / "bundles" / f"{label}.json"
    require(original.is_file(), "Missing original universe")
    prior = [q for q in json.loads(original.read_bytes())["quotes"] if q["symbol"] == t]
    require(
        len(prior) == 1 and issuer_name(prior[0]).casefold() == issuer_name(quote).casefold(),
        "Correction quote issuer differs from original",
    )
    validate_closed_quote(
        quote, date.fromisoformat(label), datetime.fromisoformat(bundle["captured_at"])
    )
    require(
        listing["exchange"] == info["exchange"]
        and listing["security_type"] == info["security_type"]
        and listing["display_name"] == sec["company_name"]
        and quote["shares_source"] == info["provider"]
        and quote["shares_captured_at"] == info["captured_at"]
        and positive(quote["sharesOutstanding"], "capture") == units
        and positive(quote["regularMarketPrice"], "close") == Decimal(close),
        "Source does not support correction",
    )
    row.update(
        ticker_capitalization(
            dict(
                regularMarketPrice=close,
                sharesOutstanding=units,
                shares_source=info["provider"],
                shares_captured_at=info["captured_at"],
            )
        )
    )
    new["rankings"] = rank_instruments(list(rows.values()))
    new["corrected_tickers"] = sorted(set(old.get("corrected_tickers", [])) | {t})
    new["correction"] = {
        "approval": key,
        "base": info["base"],
        "ticker": t,
        "previous_cap": next(r["market_cap_usd"] for r in old["rankings"] if r["ticker"] == t),
        "new_cap": row["market_cap_usd"],
        "previous_units": info["previous_units"],
        "units": str(units),
        "affected": sum(r["rank"] != rows[r["ticker"]]["rank"] for r in old["rankings"]),
    }
    validate_snapshot(new, old)
    return new


def deny(root, packet, state, actor, reason):
    key = identifier(packet)
    day = date.fromisoformat(packet["record"]["day"])
    require(
        state in ("rejected", "revoked") and actor.strip() and reason.strip(), "Incomplete denial"
    )
    with recovery_lock(root):
        verify_history(root, Store(root).load(day))
        dest = root / "approval-denials" / str(day) / f"{key}.json"
        require(
            not dest.exists() and not (root / "corrections" / str(day) / dest.name).exists(),
            "Decision already recorded",
        )
        receipt = dict(
            day=str(day),
            approval=key,
            state=state,
            reviewer=actor,
            reason=reason,
            recorded_at=datetime.now(UTC).isoformat(),
        )
        atomic_json(dest, receipt)
        return receipt


def verify_history(root, snapshot):
    """Replay every decision including rollbacks, in sequence, against its parent."""
    day = snapshot["trade_date"]
    folder = root / "corrections" / day
    require(not (folder / "pending.json").exists(), "Interrupted correction")
    used = set()
    for receipt in (root / "approval-denials" / day).glob("*.json"):
        entry = json.loads(receipt.read_bytes())
        key = entry["approval"]
        require(
            entry["day"] == day
            and key == receipt.stem
            and len(key) == 64
            and all(c in "0123456789abcdef" for c in key)
            and entry["state"] in ("rejected", "revoked")
            and entry["reviewer"].strip()
            and entry["reason"].strip()
            and datetime.fromisoformat(entry["recorded_at"]).tzinfo is not None
            and not (folder / receipt.name).exists(),
            "Invalid or conflicting denial",
        )
    head = None
    previous = None
    last = None
    for i, path in enumerate(sorted((folder / "ledger").glob("*.json")), 1):
        event = json.loads(path.read_bytes())
        key = event["approval"]
        require(
            path.stem == f"{i:08d}"
            and event["previous"] == previous
            and key not in used
            and len(key) == 64
            and all(c in "0123456789abcdef" for c in key),
            "Invalid approval chain",
        )
        require(
            datetime.fromisoformat(event["applied_at"]).tzinfo is not None, "Missing decision time"
        )
        proof = folder / f"{key}.json"
        require(proof.is_file(), "Missing correction proof")
        packet = json.loads(proof.read_bytes())
        require(identifier(packet) == key, "Wrong approval packet")
        old = revision(root, day, event["base"])
        new = propose(root, old, packet)
        state = "rolled_back" if "rollback" in packet["record"] else "applied"
        require(
            event["state"] == state
            and event["reviewer"] == packet["record"].get("reviewer")
            and (head == event["base"] if head else not old.get("correction"))
            and fingerprint(new) == event["result"]
            and revision(root, day, event["result"]) == new,
            "Invalid approval transition",
        )
        head = event["result"]
        previous = identifier(event)
        used.add(key)
        last = event
    require({f.stem for f in folder.glob("*.json")} == used, "Orphaned correction evidence")
    if head:
        require(head == fingerprint(snapshot), "Approval history differs from active revision")
    else:
        require(
            not snapshot.get("correction") and not snapshot.get("corrected_tickers"),
            "Missing approval history",
        )
    return last


def execute(root, packet, approval=None):
    key = identifier(packet)
    day = date.fromisoformat(packet["record"]["day"])
    store = Store(root)
    with recovery_lock(root):
        require(day in store.dates() and str(day) not in store.load_holds(), "Unavailable day")
        pointer = root / "snapshots" / str(day) / "current.json"
        active = json.loads(pointer.read_bytes())["revision"]
        folder = root / "corrections" / str(day)
        pending = folder / "pending.json"
        path = folder / f"{key}.json"
        require(
            not (root / "approval-denials" / str(day) / path.name).exists(),
            "Rejected or revoked approval",
        )
        if approval is not None:
            require(key == approval, "Unapproved correction")
        if pending.exists():
            journal = json.loads(pending.read_bytes())
            event = journal["event"]
            require(
                approval == event["approval"] and active in (event["base"], event["result"]),
                "Conflicting interrupted approval",
            )
            old = revision(root, str(day), event["base"])
            new = propose(root, old, packet)
            require(fingerprint(new) == event["result"], "Changed pending target")
        else:
            old = revision(root, str(day), active)
            last = verify_history(root, old)
            require(not path.exists(), "Approval already consumed")
            new = propose(root, old, packet)
            event = dict(
                approval=key,
                base=active,
                result=fingerprint(new),
                reviewer=packet["record"].get("reviewer"),
                state="rolled_back" if "rollback" in packet["record"] else "applied",
                applied_at=datetime.now(UTC).isoformat(),
                previous=identifier(last) if last else None,
            )
            journal = dict(event=event, sequence=1 + len(list((folder / "ledger").glob("*.json"))))
            if approval is not None:
                atomic_json(pending, journal)
        if approval is not None:
            if path.exists():
                require(json.loads(path.read_bytes()) == packet, "Conflicting proof")
            else:
                atomic_json(path, packet)
            dest = pointer.parent / "revisions" / fingerprint(new) / "complete.json"
            if dest.exists():
                require(revision(root, str(day), fingerprint(new)) == new, "Conflicting target")
            ledger = folder / "ledger" / f"{journal['sequence']:08d}.json"
            if ledger.exists():
                require(json.loads(ledger.read_bytes()) == event, "Approval sequence conflict")
            else:
                atomic_json(ledger, event)
            if active != fingerprint(new):
                store.save(new, {"correction_proof": key})
            pending.unlink()
            verify_history(root, new)
        return dict(
            approval=key,
            revision=fingerprint(new),
            change=new.get("correction"),
            applied=approval is not None,
        )
