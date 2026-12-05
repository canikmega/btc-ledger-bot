# Strategy

This bot buys a diversified basket once and holds it. Testing showed
short-horizon momentum and mean reversion both lost money after the
0.3% fee in every split of the practice window, while holding all
three assets gained, because the whole window drifted up against BTC.
The bot therefore does not try to time fifteen-minute moves.

On each asset's first candle line it buys 33% of total holdings:
ETH, then SOL, then RAY, about 99% invested in total. It holds those
positions until the closing sale, except for two crash guards. It
tracks its own ledger exactly like the house engine: integer pBTC,
floor division, the 0.3% fee, fills at the next candle's open, and
pending orders settled only when the next candle for that asset
arrives. It estimates equity from its BTC balance plus positions at
their latest closes.

Guard one: if estimated equity falls 4% below its recent rolling
peak, it sells everything and does not re-enter. Guard two: if an
asset falls 6% below its peak since entry, it sells that asset.
Neither guard fired anywhere in the practice window; they are crash
insurance for the unseen final window, not fitted triggers.

The bot is deterministic: no randomness, clock, network, or
environment reads. It answers every line with exactly one JSON
decision and uses only the Python standard library.
