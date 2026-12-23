from marketcap.continuity import compare_ranking


def test_hold_uses_prior_rank_and_exact_continuing_denominator(settings):
    rows = [{"ticker": str(i), "rank": i} for i in range(1, 202)]
    prior = {"trade_date": "2026-12-21", "rankings": rows}

    def check(lost):
        # Ticker 1 left the directory and is outside the continuing universe of 200.
        remaining = {r["ticker"] for r in rows} - set(lost) - {"1"}
        return compare_ranking(prior, remaining, {"unquoted_tickers": lost}, settings)

    assert not check(["101"])["held"]
    assert check(["100"])["held"]
    threshold = check(["101", "102", "103", "104", "105", "106"])
    assert threshold["eligible_prior"] == 200
    assert threshold["missing"]["1"] == "left_directory"
    assert threshold["eligible_missing"] == 6
    assert threshold["held"]
