export interface Price { ticker: string; close: number; quote_date?: string; quoted_at?: string; carried?: string | null }
export interface Point { shares_as_of?: string; rank: number; market_cap_usd: number; prices: Price[] }
export interface Instrument { id: string; name: string; tickers: string[]; history_file: string }
export interface Row extends Point {
  instrument_id: string;
  company_name: string;
  ticker: string;
  security_type: string;
  shares_outstanding: string;
  shares_source: string;
  quality?: string;
  provider_factor?: string;
  history_close?: string;
  rank_change: number | null;
  change_state: 'known' | 'new' | 'baseline' | 'gap' | 'returning';
}
export interface Index {
  schema_version: number;
  dates: string[];
  recalculated?: Record<string, string>;
  closed_dates?: string[];
  price_dates?: string[];
  close_history_file?: string | null;
  close_status?: { state?: string; price_conflicts?: Record<string, string[]>; missing_counts_by_date?: Record<string, number> };
  confirmed_file?: string | null;
  provisional_date?: string | null;
  provisional_at?: string | null;
  axis_dates: string[];
  instruments: Instrument[];
  is_demo: boolean;
  source: string | null;
  coverage?: {
    is_partial?: boolean;
    screened_tickers?: number;
    directory_eligible: number;
    quoted_eligible: number;
    rankable_tickers?: number;
    unquoted_tickers: string[];
    carried_intraday?: Record<string, string>;
    stale_quote_tickers?: string[];
    excluded_quotes?: { ticker: string; reason: string }[];
    by_type?: Record<string, { eligible: number; ranked: number }>;
  } | null;
  method: string;
  scope: string;
  status: {
    state: string;
    last_success_at: string | null;
    attempted_at?: string;
    expected_trade_date?: string;
    held_date?: string;
    unresolved_holds?: string[];
    continuity?: {
      missing: Record<string, string>;
      missing_top: string[];
      eligible_missing: number | null;
      eligible_prior?: number;
      hold_missing_ratio?: number;
      required_recoveries?: number;
      reason?: string;
    };
    latest_trade_date: string | null;
  };
}
