# CDXO GUI Calculation Rules

This document describes the position-size and take-profit calculations used by
`cdxo_gui.py` for USDT-margined perpetual swaps.

## Variables

| Symbol | Meaning |
| --- | --- |
| `M` | Capital entered in the GUI, in USDT |
| `r` | Maximum loss ratio, such as `0.02` for 2% |
| `R` | Target net reward-to-risk multiple |
| `E` | Limit entry price |
| `S` | Stop-loss trigger price, also used as the estimated market exit price |
| `T` | Calculated take-profit price |
| `f_m` | Maker fee cost rate |
| `f_t` | Taker fee cost rate |
| `f_open` | Fee rate used for the limit entry |
| `f_tp` | Fee rate used for the limit take-profit exit |
| `f_sl` | Fee rate used for the market stop-loss exit |
| `c` | Base-asset size of one contract: `ctVal * ctMult` |
| `lot` | Contract quantity step: `lotSz` |
| `tick` | Price step: `tickSz` |

The program reads the live account fee tier and the exact fee group for the
selected instrument. OKX API fee rates use negative values for charged
commissions and positive values for rebates, so the program converts them into
cost rates:

```text
fee cost rate = -API fee rate
```

Because a normal limit order may execute as either maker or taker, the entry and
take-profit calculations use the more conservative cost rate:

```text
f_open = f_tp = max(f_m, f_t)
f_sl = f_t
```

If the returned fee groups do not contain the selected instrument's exact fee
group, preview calculation stops instead of guessing a fee rate.

## Position-Size Calculation

The maximum risk budget is:

```text
B = M * r
```

The estimated net loss per unit of base asset includes the price loss, entry
fee, and market stop-loss fee:

```text
L_unit = |E - S| + E * f_open + S * f_sl
```

The unrounded contract quantity is:

```text
Q_raw = B / (c * L_unit)
```

The order quantity is rounded down to the exchange contract step:

```text
Q = floor(Q_raw / lot) * lot
```

The preview is rejected when `Q` is smaller than the instrument's `minSz`.
Rounding down ensures that the estimated loss does not exceed the risk budget:

```text
Actual net risk
    = Q * c * (|E - S| + E * f_open + S * f_sl)
    <= B
```

The related notional value and estimated initial margin are:

```text
Notional = Q * c * E
Estimated margin = Notional / leverage
```

Leverage changes the estimated margin and liquidation price, but it does not
change the risk-based position size or take-profit formula.

## Take-Profit Price Calculation

The target condition is:

```text
Net take-profit reward = R * Net stop-loss risk
```

For a long position, the net take-profit reward per unit of base asset is:

```text
(T - E) - E * f_open - T * f_tp
```

Solving for the raw long take-profit price gives:

```text
T_long_raw =
    [E * (1 + f_open) + R * L_unit]
    / (1 - f_tp)
```

For a short position, the net take-profit reward per unit of base asset is:

```text
(E - T) - E * f_open - T * f_tp
```

Solving for the raw short take-profit price gives:

```text
T_short_raw =
    [E * (1 - f_open) - R * L_unit]
    / (1 + f_tp)
```

To preserve a net reward-to-risk ratio of at least `R` after price-step
rounding:

```text
Long:  T = ceil(T_long_raw / tick) * tick
Short: T = floor(T_short_raw / tick) * tick
```

The calculated price is rejected if it is non-positive or is on the wrong side
of the entry price.

Using the final rounded take-profit price, the preview reports:

```text
Opening fee estimate    = Q * c * E * f_open
Take-profit fee estimate = Q * c * T * f_tp
Stop-loss fee estimate   = Q * c * S * f_sl

Actual net reward =
    Q * c * (|T - E| - E * f_open - T * f_tp)

Actual net reward-to-risk ratio =
    Actual net reward / Actual net risk
```

## Assumptions and Limitations

- The stop trigger price `S` is treated as the estimated market fill price.
  Stop-loss slippage is not included.
- Funding fees are not included.
- Fee rates are refreshed from the live OKX account when the rules are read and
  the order preview is generated.
- Calculations use the selected instrument's current contract size, lot size,
  minimum quantity, price tick, fee group, and account fee tier.
- The preview is an estimate. Actual fills, slippage, funding, account state,
  and exchange risk controls can change the realized result.
