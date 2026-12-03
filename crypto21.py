"""Crypto signals from free public sources, shown beside the scanner's own price data."""
import json
import re
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests
import streamlit as st

import claude_ai
from ny import table

PERP_COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AVAX", "LINK", "DOT", "BNB", "LTC", "SUI", "NEAR", "APT", "ARB", "OP", "PEPE", "TRX", "ATOM", "INJ"]


def fetch(url, params=None):
    response = requests.get(url, params=params, timeout=(5, 15))
    response.raise_for_status()
    return response.json()


@st.cache_data(ttl=3600, show_spinner=False)
def fear_greed():
    data = fetch("https://api.alternative.me/fng/", {"limit": 30})["data"]
    frame = pd.DataFrame(data)
    frame["Date (UTC)"] = pd.to_datetime(frame.timestamp.astype(int), unit="s", utc=True).dt.strftime("%Y-%m-%d")
    frame["Index"] = pd.to_numeric(frame.value)
    return frame[["Date (UTC)", "Index", "value_classification"]].rename(columns={"value_classification": "Reading"})


def stablecoin_summary(peg):
    """Total stablecoin supply now, a week ago and a month ago, from DefiLlama's asset list."""
    def total(field): return sum(float(((a.get(field) or {}).get("peggedUSD")) or 0) for a in peg)
    now, week, month = total("circulating"), total("circulatingPrevWeek"), total("circulatingPrevMonth")
    return {"Supply now USD": now, "Change 7d %": 100 * (now / week - 1) if week else None, "Change 30d %": 100 * (now / month - 1) if month else None}


@st.cache_data(ttl=3600, show_spinner=False)
def stablecoins():
    return stablecoin_summary(fetch("https://stablecoins.llama.fi/stablecoins", {"includePrices": "false"})["peggedAssets"])


def funding_row(base, rate_payload, oi_payload):
    f, o = rate_payload["data"][0], oi_payload["data"][0]
    rate = float(f["fundingRate"])
    try: hours = (int(f["nextFundingTime"]) - int(f["fundingTime"])) / 3_600_000
    except (KeyError, TypeError, ValueError): hours = 8
    hours = hours if 0 < hours <= 24 else 8
    return {"Coin": base, "Funding rate % per interval": rate * 100, "Interval (hours)": hours,
            "Annualized funding %": rate * (24 / hours) * 365 * 100, "Open interest USD": float(o.get("oiUsd") or 0)}


@st.cache_data(ttl=300, show_spinner=False)
def funding():
    def one(base):
        inst = f"{base}-USDT-SWAP"
        try:
            return funding_row(base, fetch("https://www.okx.com/api/v5/public/funding-rate", {"instId": inst}),
                               fetch("https://www.okx.com/api/v5/public/open-interest", {"instType": "SWAP", "instId": inst}))
        except Exception: return None
    with ThreadPoolExecutor(max_workers=4) as pool: rows = [r for r in pool.map(one, PERP_COINS) if r]
    if not rows: raise ValueError("No derivatives data returned.")
    return pd.DataFrame(rows).sort_values("Open interest USD", ascending=False)


@st.cache_data(ttl=3600, show_spinner=False)
def protocol_fees():
    data = fetch("https://api.llama.fi/overview/fees", {"excludeTotalDataChart": "true", "excludeTotalDataChartBreakdown": "true"})
    rows = [{"Protocol": p.get("name"), "Category": p.get("category"), "Fees 24h USD": p.get("total24h"), "Fees change 7d %": p.get("change_7d"), "Fees change 1m %": p.get("change_1m")} for p in data.get("protocols", [])]
    return pd.DataFrame(rows).sort_values("Fees 24h USD", ascending=False, na_position="last").head(150)


def fees_vs_price(fees, coins):
    """Pair protocols with scanner coins only when the names match exactly (version suffix removed)."""
    if fees.empty or coins.empty: return pd.DataFrame()
    names = {str(r["Coin name"]).lower(): r for r in coins.to_dict("records") if r.get("Coin name")}
    out = []
    for f in fees.to_dict("records"):
        key = re.sub(r"\s+v\d+$", "", str(f["Protocol"]).lower())
        coin = names.get(key)
        if not coin: continue
        price, fee = coin.get("30d %"), f.get("Fees change 1m %")
        note = ""
        if pd.notna(price) and pd.notna(fee):
            if price > 30 and fee < 5: note = "Price up sharply, fees not"
            elif fee > 30 and price < 0: note = "Fees up, price not"
        out.append({"Coin": coin["Coin name"], "Protocol": f["Protocol"], "Price 30d %": price, "Fees change 1m %": fee, "Fees 24h USD": f.get("Fees 24h USD"), "Note": note})
    return pd.DataFrame(out)


def smallcap_movers(coins, bitcoin_week):
    """Mid and small coins moving ahead of Bitcoin on unusually heavy trading relative to size."""
    c = coins.copy()
    for col in ["Market cap rank", "Market cap", "24h volume", "7d %"]: c[col] = pd.to_numeric(c.get(col), errors="coerce")
    c["Volume / market cap"] = c["24h volume"] / c["Market cap"].where(c["Market cap"] > 0)
    c["7d vs Bitcoin (pp)"] = c["7d %"] - bitcoin_week if pd.notna(bitcoin_week) else float("nan")
    hit = c[(c["Market cap rank"] >= 100) & (c["Market cap"] >= 5e7) & (c["Volume / market cap"] >= 0.2) & (c["7d vs Bitcoin (pp)"] > 0)]
    return hit.sort_values("Volume / market cap", ascending=False)[["Coin name", "Symbol", "Market cap rank", "Price", "7d %", "7d vs Bitcoin (pp)", "Market cap", "24h volume", "Volume / market cap"]].head(40)


QUESTION = ("Using only this evidence, what is the crypto market's current positioning and what are the two or three least obvious things in it? "
            "For each: facts only, two plausible interpretations, what would weaken it, and what to verify next. "
            "Say plainly where the evidence is thin. Do not give buy or sell instructions.")


def render(frame):
    st.header("Crypto signals")
    st.caption("Free public sources shown beside your scanner's prices. Each section loads independently, so one provider failing does not hide the others. Sentiment and positioning describe the crowd and do not predict direction.")
    coins = frame[frame.Market.eq("Crypto")] if not frame.empty else frame
    evidence = {}
    t1, t2, t3, t4, t5 = st.tabs(["Market mood", "Derivatives", "Fees vs price", "Small-cap movers", "Ask Claude"])
    with t1:
        try:
            fg = fear_greed(); evidence["fear_greed_latest_and_30d_ago"] = [fg.iloc[0].to_dict(), fg.iloc[-1].to_dict()]
            st.metric("Fear & Greed index (0 fear, 100 greed)", int(fg.Index.iloc[0]), help=str(fg.Reading.iloc[0]))
            st.line_chart(fg.iloc[::-1].set_index("Date (UTC)").Index)
        except Exception: st.warning("Fear & Greed data unavailable.")
        try:
            sc = stablecoins(); evidence["stablecoin_supply"] = sc
            a, b, c = st.columns(3); a.metric("Stablecoin supply", f"${sc['Supply now USD']/1e9:,.1f}B")
            b.metric("7 days", "n/a" if sc["Change 7d %"] is None else f"{sc['Change 7d %']:+.2f}%"); c.metric("30 days", "n/a" if sc["Change 30d %"] is None else f"{sc['Change 30d %']:+.2f}%")
            st.caption("Growing stablecoin supply means more dollars are available to buy crypto. It is context, not a trigger.")
        except Exception: st.warning("Stablecoin data unavailable.")
    with t2:
        try:
            f = funding(); evidence["perpetual_funding"] = f.head(12).to_dict("records")
            table(f, hide_index=True)
            st.caption("Strongly positive funding means leveraged long positions are paying to stay open, which often marks a crowded trade. Negative funding means shorts are crowded. Open interest is total outstanding contracts. Source: OKX public API; availability can depend on your host's region.")
        except Exception: st.warning("Derivatives data unavailable from this host.")
    with t3:
        try:
            joined = fees_vs_price(protocol_fees(), coins)
            if joined.empty: st.info("No exact name matches between scanned coins and DefiLlama protocols yet. Scan more crypto pages first.")
            else:
                evidence["fees_vs_price"] = joined.head(15).to_dict("records"); table(joined, hide_index=True)
                st.caption("Pairs are matched by exact name only, so check each pair is really the same project. Fees are what users pay a protocol. A token that doubled while fees stayed flat is worth asking why.")
        except Exception: st.warning("Protocol fee data unavailable.")
    with t4:
        if coins.empty: st.info("Scan crypto first.")
        else:
            btc = coins.loc[coins.Asset.eq("bitcoin"), "7d %"]
            movers = smallcap_movers(coins, float(btc.iloc[0]) if len(btc) else float("nan"))
            evidence["small_cap_movers"] = movers.head(10).to_dict("records")
            if movers.empty: st.info("No coins currently meet the filter among the pages scanned.")
            else: table(movers, hide_index=True)
            st.caption("Filter: market-cap rank 100 or lower, at least $50M market cap, daily volume at least 20% of market cap, and a weekly return above Bitcoin's. Heavy volume in small coins can be wash trading or a thin market that is hard to exit.")
    with t5:
        if not evidence: st.info("No evidence loaded yet. Every provider above failed or returned nothing.")
        else: claude_ai.panel("Explain the crypto picture", QUESTION, json.dumps(evidence, default=str, ensure_ascii=False), "crypto21_ai")
