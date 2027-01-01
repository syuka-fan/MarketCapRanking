"""Offline, explicitly reviewed corrections. Never called by live collection."""

import base64
import hashlib
import json
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from urllib.parse import urlparse

from marketcap.historical_audit import fingerprint
from marketcap.models import DataError, Settings, positive
from marketcap.providers.yahoo import (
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


def execute(root, packet, approval=None):
    key = identifier(packet)
    day = date.fromisoformat(packet["record"]["day"])
    store = Store(root)
    with recovery_lock(root):
        require(day in store.dates() and str(day) not in store.load_holds(), "Unavailable day")
        pointer = root / "snapshots" / str(day) / "current.json"
        old = revision(root, str(day), json.loads(pointer.read_bytes())["revision"])
        new = propose(root, old, packet)
        path = root / "corrections" / str(day) / (key + ".json")
        if approval is not None:
            require(key == approval, "Unapproved correction")
            if path.exists():
                require(json.loads(path.read_bytes()) == packet, "Conflicting proof")
            else:
                atomic_json(path, packet)
            dest = pointer.parent / "revisions" / fingerprint(new) / "complete.json"
            if dest.exists():
                require(revision(root, str(day), fingerprint(new)) == new, "Conflicting target")
            store.save(new, {"correction_proof": key})
        return dict(
            approval=key,
            revision=fingerprint(new),
            change=new.get("correction"),
            applied=approval is not None,
        )
