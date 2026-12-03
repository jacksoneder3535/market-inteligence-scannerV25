Market Intelligence Scanner V21
Entry point: app.py. Put every .py file, requirements.txt and .streamlit/config.toml at the repository root.
Keep credentials in Streamlit Secrets, never in GitHub.

NEW IN V21
Research > Hidden signals
  Scans the SEC's live Form 4 feed for open-market insider purchases across ALL companies (not only your watchlist), scores them
  (several different insiders, senior executives, size, holding increase), and lists Schedule 13D activist filings with a button that
  fetches the stated purpose. Claude can explain the least obvious items. Needs the SEC contact email in the sidebar.
Markets > Crypto signals
  Fear & Greed index, total stablecoin supply, perpetual-futures funding rates and open interest (OKX), DefiLlama protocol fees
  matched against token price, and small/mid-cap coins moving ahead of Bitcoin on heavy volume. Claude can explain the picture.
Trading > Claude paper desk
  Now also considers stocks with flagged insider purchases and one heaviest-volume "wildcard" per market, each labelled with why it is
  eligible. Shows desk return beside SPY and Bitcoin since the desk started. Journal can be exported and restored.
Fixes
  Document summaries now include evidence excerpts (a regex bug had silently disabled them).
  Claude model defaults updated to claude-haiku-5-5 and claude-sonnet-5-5; budget rates can be overridden in Secrets.
  Schedule 13D/13G collection now also uses the SEC's current form names.
  Optional COINGECKO_API_KEY (free Demo key) gives the crypto scan its own quota.

LIMITS
  Session-only state: export the paper journal, signal history and collected filings before closing the tab.
  The SEC feed shows only the latest filings, so scans must repeat to build history.
  Live providers were not reachable during testing. Fixtures cover parsing and scoring only.
  Flags are reasons to read a filing, not forecasts. No brokerage integration.
