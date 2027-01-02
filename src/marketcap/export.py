import csv
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from datetime import date
from pathlib import Path

from marketcap.calendar import previous_session, sessions
from marketcap.continuity import omission_reasons
from marketcap.market_closes import export_closes
from marketcap.recalculation import GAP_DAYS, recalculate
from marketcap.storage import Store, atomic_json, json_bytes


def export_site(root: Path, destination: Path) -> None:
    # Spill history to a temporary database; do not keep every daily snapshot in RAM.
    with tempfile.TemporaryDirectory(prefix="marketcap-export-") as temporary:
        with sqlite3.connect(Path(temporary) / "history.db") as db:
            db.execute(
                "CREATE TABLE history (company TEXT, day TEXT, point TEXT, "
                "PRIMARY KEY (company, day))"
            )
            _export(root, destination, db)


def _export(root: Path, destination: Path, db: sqlite3.Connection) -> None:
    store = Store(root)
    closed_dates = store.dates()
    flags = {}
    revisions = {}
    factors = {}
    price_reviews = {}
    if audit := os.getenv("MARKETCAP_RANK_AUDIT"):
        from marketcap.historical_audit import scan

        raw_report = Path(audit).read_bytes()
        report = json.loads(raw_report)
        trusted = os.getenv("MARKETCAP_AUDIT_SHA256")
        if trusted and hashlib.sha256(raw_report).hexdigest() != trusted:
            raise ValueError("Untrusted audit content")
        revisions = {x["day"]: x["revision"] for x in report["snapshots"]}
        if sorted(revisions) != list(map(str, closed_dates)):
            raise ValueError("Audit dates differ from published rankings")
        if not trusted:
            # With no separate CI attestation the report is only a revision
            # selector. Derive every public label independently.
            recomputed = scan(root)
            if recomputed["snapshots"] != report["snapshots"]:
                raise ValueError("Audit metadata differs from original evidence")
            report = recomputed
        price_reviews = report.get("price_reviews", {})
        for e in report["provider_comparisons"]:
            factors.setdefault(e["day"], {})[e["ticker"]] = e["factor"]
            flags.setdefault(e["day"], {})[e["ticker"]] = "provider_conflict"
        for e in report["events"]:
            if e["reason"] not in {
                "split_consistent",
                "timing_mismatch",
                "provider_conflict",
                "identity_conflict",
                "insufficient_evidence",
            }:
                raise ValueError("Unrecognized audit flag")
            flags.setdefault(e["day"], {})[e["ticker"]] = e["reason"]
        for e in report["pending_splits"]:
            flags.setdefault(e["day"], {}).setdefault(e["ticker"], "timing_mismatch")
        for e in report["small_etfs"]:
            flags.setdefault(e["day"], {})[e["ticker"]] = "low_units"
    provisional_path = root / "provisional.json"
    provisional = json.loads(provisional_path.read_text()) if provisional_path.exists() else None
    if provisional and closed_dates and provisional["trade_date"] <= str(closed_dates[-1]):
        provisional = None
    status_path = root / "status.json"
    status = (
        json.loads(status_path.read_text())
        if status_path.exists()
        else {
            "state": "empty",
            "latest_trade_date": None,
            "last_success_at": None,
        }
    )
    store.add_hold_status(status)
    if status.get("held_date") and (
        not closed_dates or status["held_date"] >= str(closed_dates[-1])
    ):
        if (
            not provisional
            or provisional["trade_date"] <= status["held_date"]
            or provisional.get("is_final_close") is not False
            or not provisional.get("coverage", {}).get("continuity_passed")
        ):
            provisional = None
    dates = closed_dates + ([date.fromisoformat(provisional["trade_date"])] if provisional else [])
    destination.mkdir(parents=True, exist_ok=True)
    price_dates = export_closes(root, destination)
    close_history_hash = (
        hashlib.sha256((destination / "close-history.csv").read_bytes()).hexdigest()
        if price_dates
        else None
    )
    close_status_path = root / "close-status.json"
    close_status = json.loads(close_status_path.read_text()) if close_status_path.exists() else {}
    close_summary = {
        key: close_status[key]
        for key in (
            "state",
            "attempted_at",
            "completed_at",
            "start_date",
            "end_date",
            "requested_tickers",
            "processed_tickers",
            "counts_by_date",
            "error",
            "unverified_quotes",
            "price_conflicts",
        )
        if key in close_status
    }
    close_summary["missing_counts_by_date"] = {
        day: len(tickers) for day, tickers in close_status.get("missing_by_date", {}).items()
    }
    instrument_index: dict[str, dict] = {}
    prior_day = None
    previous_ranks: dict[str, int] = {}
    latest = None
    axis_dates = list(sessions(closed_dates[0], closed_dates[-1])) if closed_dates else []
    recalculated = {}
    candidates = {d for d in axis_dates if str(d) in GAP_DAYS and str(d) in price_dates}
    candidates.difference_update(closed_dates)
    holds = store.load_holds()
    candidates = {d for d in candidates if str(d) not in holds}
    for day in sorted(set(dates) | candidates):
        is_provisional = bool(provisional and str(day) == provisional["trade_date"])
        derived = day in candidates
        if derived:
            # Always reference a confirmed snapshot, even across consecutive gaps.
            document = json.loads((root / "closing-prices" / f"{day}.json").read_bytes())
            snapshot = recalculate(str(day), latest, document)
            recalculated[str(day)] = snapshot["shares_as_of"]
        else:
            snapshot = provisional if is_provisional else store.load(day)
        if revisions and not is_provisional and not derived:
            from marketcap.historical_audit import fingerprint

            if fingerprint(snapshot) != revisions[str(day)]:
                raise ValueError("Audit does not match published revision")
        flags_today = flags.get(str(day), {}).copy()
        if not is_provisional and not derived:
            from marketcap.correction import verify_history

            verify_history(root, snapshot)
        ratios = factors.get(str(day), {})
        for ticker in snapshot.get("corrected_tickers", []):
            flags_today[ticker] = "corrected"
        has_prior = prior_day == previous_session(day)
        previous = previous_ranks if has_prior else {}
        quotes: dict[str, list] = {}
        for quote in snapshot["prices"]:
            quotes.setdefault(quote["instrument_id"], []).append(quote)
        rows = []
        for rank in snapshot["rankings"]:
            instrument_id = rank["instrument_id"]
            change = previous[instrument_id] - rank["rank"] if instrument_id in previous else None
            change_state = (
                "known"
                if instrument_id in previous
                else "returning"
                if has_prior and instrument_id in instrument_index
                else "new"
                if has_prior
                else "baseline"
                if day == dates[0]
                else "gap"
            )
            rows.append(
                {
                    **rank,
                    **(
                        {"history_close": price_reviews[str(day)][rank["ticker"]][1]}
                        if rank["ticker"] in price_reviews.get(str(day), {})
                        else {}
                    ),
                    **(
                        {"provider_factor": ratios[rank["ticker"]]}
                        if rank["ticker"] in ratios
                        else {}
                    ),
                    **(
                        {"quality": flags_today[rank["ticker"]]}
                        if rank["ticker"] in flags_today
                        else {}
                    ),
                    "market_cap_usd": float(rank["market_cap_usd"]),
                    "rank_change": change,
                    "change_state": change_state,
                    "prices": [{**q, "close": float(q["close"])} for q in quotes[instrument_id]],
                }
            )
            instrument_index[instrument_id] = {
                "id": instrument_id,
                "name": rank["company_name"],
                "tickers": sorted(
                    set(instrument_index.get(instrument_id, {}).get("tickers", []))
                    | {q["ticker"] for q in quotes[instrument_id]}
                ),
            }
            point = {
                "rank": rank["rank"],
                "market_cap_usd": float(rank["market_cap_usd"]),
                "prices": [
                    {"ticker": q["ticker"], "close": float(q["close"])}
                    for q in quotes[instrument_id]
                ],
            }
            if derived:
                point["shares_as_of"] = snapshot["shares_as_of"]
            if not is_provisional:
                db.execute(
                    "INSERT INTO history VALUES (?, ?, ?)",
                    (instrument_id, str(day), json.dumps(point)),
                )
        atomic_json(
            destination / "days" / f"{day}.json",
            {
                "comparison_day": str(prior_day) if has_prior else None,
                "date": day.isoformat(),
                "is_final_close": not is_provisional and not derived,
                **({"shares_as_of": snapshot["shares_as_of"]} if derived else {}),
                "rows": rows,
                "omissions": snapshot["omissions"]
                if derived
                else omission_reasons(snapshot.get("coverage") or {}),
                "coverage": {
                    k: v
                    for k, v in (snapshot.get("coverage") or {}).items()
                    if k
                    in {
                        "directory_eligible",
                        "by_type",
                        "stale_quote_tickers",
                        "is_partial",
                        "carried_intraday",
                    }
                },
            },
        )
        prior_day = day
        previous_ranks = {r["instrument_id"]: r["rank"] for r in snapshot["rankings"]}
        if not derived:
            latest = snapshot
    for instrument_id in instrument_index:
        points = {
            day: json.loads(point)
            for day, point in db.execute(
                "SELECT day, point FROM history WHERE company = ? ORDER BY day", (instrument_id,)
            )
        }
        filename = hashlib.sha256(instrument_id.encode()).hexdigest()[:24] + ".json"
        instrument_index[instrument_id]["history_file"] = filename
        atomic_json(destination / "instruments" / filename, points)
    exchanges = latest["policy"]["exchanges"] if latest else ["XNYS", "XNAS", "XASE"]
    exchange_names = {
        "XNYS": "NYSE",
        "XNAS": "Nasdaq",
        "XASE": "NYSE American",
        "ARCX": "NYSE Arca",
        "BATS": "Cboe BZX",
    }
    scope = " · ".join(exchange_names[e] for e in exchanges)
    if provisional and closed_dates:
        closed_dir = root / "snapshots" / str(closed_dates[-1])
        pointer = json.loads((closed_dir / "current.json").read_text())
        shutil.copyfile(
            closed_dir / "revisions" / pointer["revision"] / "rankings.csv",
            destination / "confirmed-rankings.csv",
        )
    if provisional:
        for filename, source, columns in (
            (
                "rankings",
                provisional["rankings"],
                [
                    "company_name",
                    "ticker",
                    "security_type",
                    "rank",
                    "market_cap_usd",
                    "shares_outstanding",
                    "shares_source",
                    "method",
                ],
            ),
            ("prices", provisional["prices"], ["company_name", "ticker", "price", "quote_date"]),
        ):
            with (destination / f"latest-{filename}.csv").open(
                "w", newline="", encoding="utf-8"
            ) as stream:
                writer = csv.DictWriter(
                    stream, fieldnames=[*columns, "trade_date", "captured_at", "is_final_close"]
                )
                writer.writeheader()
                for row in source:
                    writer.writerow(
                        {
                            **{
                                key: row["close"] if key == "price" else row[key] for key in columns
                            },
                            "trade_date": provisional["trade_date"],
                            "captured_at": provisional["collected_at"],
                            "is_final_close": False,
                        }
                    )
    elif latest:
        pointer_dir = root / "snapshots" / latest["trade_date"]
        pointer = json.loads((pointer_dir / "current.json").read_text())
        for filename in ("prices.csv", "rankings.csv"):
            shutil.copyfile(
                pointer_dir / "revisions" / pointer["revision"] / filename,
                destination / f"latest-{filename}",
            )

    # Bind the files checked by the live verifier to this exact export, including
    # multiple revisions of the same trading day.
    files = []
    if latest:
        files = [f"days/{dates[-1]}.json", "latest-prices.csv", "latest-rankings.csv"]
        if provisional and closed_dates:
            files.append("confirmed-rankings.csv")
        files.extend(
            f"instruments/{item['history_file']}" for item in list(instrument_index.values())[:10]
        )
    hashes = {name: hashlib.sha256((destination / name).read_bytes()).hexdigest() for name in files}
    members = {f"days/{d}.json" for d in set(dates) | candidates}
    members.update(f"instruments/{r['history_file']}" for r in instrument_index.values())
    members.update(files)
    if price_dates:
        members.add("close-history.csv")
    entries = {}
    for name in sorted(members):
        content = (destination / name).read_bytes()
        entries[name] = {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    manifest = {"version": 1, "files": entries}
    atomic_json(destination / "manifest.json", manifest)
    hashes["manifest.json"] = hashlib.sha256(json_bytes(manifest)).hexdigest()
    index = {
        "schema_version": 2,
        "file_sha256": hashes,
        "manifest_version": 1,
        "dates": [str(d) for d in dates],
        "recalculated": recalculated,
        "closed_dates": [str(d) for d in closed_dates],
        "price_dates": price_dates,
        "close_history_file": "close-history.csv" if price_dates else None,
        "close_history_sha256": close_history_hash,
        "close_status": close_summary,
        "provisional_date": provisional["trade_date"] if provisional else None,
        "confirmed_file": "confirmed-rankings.csv" if provisional and closed_dates else None,
        "provisional_at": provisional["collected_at"] if provisional else None,
        "axis_dates": [str(d) for d in axis_dates],
        "status": status,
        "is_demo": latest["is_demo"] if latest else False,
        "source": latest["source"] if latest else "yahoo" if price_dates else None,
        "coverage": latest.get("coverage") if latest else None,
        "method": (
            "장중·잠정 티커별 가격 × 해당 티커 발행수 (종가 이력에서 제외)"
            if provisional
            else "티커별 본장 종가 × 해당 티커 발행수 (보통주·ADR·ETF, 티커 병합 없음)"
            if latest and latest["source"] == "yahoo"
            else "가상 데이터의 티커별 시가총액"
            if latest and latest["is_demo"]
            else "확인된 종가 이력 (시가총액·순위 원본 미확인)"
        ),
        "scope": f"{scope} / Yahoo·Nasdaq 명부에서 확인되는 USD 보통주·ADR·ETF",
        "instruments": list(instrument_index.values()),
    }
    index["publication_id"] = hashlib.sha256(json_bytes(index)).hexdigest()
    atomic_json(destination / "index.json", index)
