# CDXO GUI

CDXO GUI is a lightweight desktop entry tool for live OKX USDT-margined
perpetual swaps. It reads the selected instrument's current trading rules and
the account's fee tier, calculates a risk-based position size and a fee-aware
take-profit price, estimates liquidation risk, and submits a limit entry with
attached take-profit and stop-loss orders.

> [!WARNING]
> This application uses OKX live trading only. It has no demo or simulated
> trading mode. Clicking **Confirm Entry** after previewing sends a real order
> that can cause financial loss. Review every value in both the preview and the
> final confirmation dialog.

## Features

- Live-only OKX trading through the V5 API.
- Support for USDT-margined linear perpetual swaps whose instrument IDs end in
  `-USDT-SWAP`.
- Automatic loading of live USDT account equity into **Capital**, truncated
  rather than rounded to two decimal places.
- Editable capital, risk ratio, reward multiple, leverage, instrument, entry
  price, and stop-loss price.
- Automatic direction selection:
  - `Stop-Loss Trigger < Limit Entry Price` opens a long position.
  - `Stop-Loss Trigger > Limit Entry Price` opens a short position.
- Live loading of contract size, lot size, minimum order size, price tick,
  position tiers, maintenance margin rate, and the account's exact fee group.
- Position sizing that includes the entry fee and estimated market stop-loss
  fee in the maximum-loss budget.
- Take-profit pricing that includes entry and take-profit closing fees.
- Conservative handling of limit-order fees: entry and take profit use the
  higher cost of the account's maker and taker rates.
- Estimated isolated-margin requirement and liquidation price.
- Warnings when the stop loss is at, beyond, or close to the estimated
  liquidation price.
- Support for both OKX `net_mode` and `long_short_mode` account position modes.
- Multiple independent trading windows for preparing different instruments.
- Background API requests so the GUI remains responsive.
- Input changes invalidate the previous preview, preventing submission of a
  stale calculation.

## Trading Behavior

The application submits:

1. An isolated-margin limit entry order.
2. An attached limit take-profit order.
3. An attached stop-loss that becomes a market order when triggered.

The selected leverage is set before the entry order is submitted. Attached
take-profit and stop-loss orders become active only after the main limit entry
is fully filled. Because a normal limit order can execute as either maker or
taker, the preview uses a conservative fee assumption.

The stop loss uses the OKX default trigger-price type because the application
does not override it. At the time of submission, the attached stop exit is
configured as a market order.

After OKX accepts an order, the application displays its order ID but does not
monitor fills, modify orders, cancel orders, or manage existing positions.
Continue monitoring the order and position in OKX.

The application does not reserve capital across multiple windows. Every window
uses its own input values and account snapshot. Simultaneous orders can
therefore exceed the account's available margin even when each individual
preview passes its checks.

## Requirements

### Runtime

- Python 3.10 or newer.
- Tkinter with Tcl/Tk support.
- Internet access to the OKX API.
- An OKX live-trading API key that can read account data and place trades.

The current project has been verified with:

| Dependency | Verified version | Purpose |
| --- | --- | --- |
| Python | 3.14.6 | Application runtime |
| Tkinter | Included with matching Python installation | Desktop GUI |
| `python-okx` | 0.4.1 | OKX V5 REST API client |
| `python-dotenv` | 1.2.1 | Loads credentials from `.env` |

Python standard-library modules such as `decimal`, `threading`, `queue`, and
`pathlib` require no separate installation.

### Tkinter Installation

First test whether Tkinter is already available:

```bash
python3 -m tkinter
```

If a small Tk window opens, Tkinter is installed.

On macOS with Homebrew, install the Tkinter package that matches the Python
minor version. For the verified Python 3.14 environment:

```bash
brew install python@3.14 python-tk@3.14
```

On Ubuntu or Debian:

```bash
sudo apt update
sudo apt install python3-venv python3-tk
```

On Fedora:

```bash
sudo dnf install python3-tkinter
```

The standard Windows installer from python.org normally includes Tcl/Tk. Make
sure the **Tcl/Tk and IDLE** optional feature is selected.

## Installation

Open a terminal in the project directory.

### macOS or Linux

Create and activate a virtual environment:

```bash
python3 -m venv venv
source venv/bin/activate
```

Install the verified dependencies:

```bash
python -m pip install --upgrade pip
python -m pip install "python-okx==0.4.1" "python-dotenv==1.2.1"
```

### Windows PowerShell

Create and activate a virtual environment:

```powershell
py -m venv venv
.\venv\Scripts\Activate.ps1
```

Install the verified dependencies:

```powershell
python -m pip install --upgrade pip
python -m pip install "python-okx==0.4.1" "python-dotenv==1.2.1"
```

If PowerShell prevents activation, either adjust the execution policy for the
current user or run the environment's Python executable directly:

```powershell
.\venv\Scripts\python.exe cdxo_gui.py
```

## OKX API Credentials

Create a file named `.env` in the same directory as `cdxo_gui.py`:

```dotenv
API_KEY=your_live_api_key
API_SECRET=your_live_api_secret
API_PASSPHRASE=your_live_api_passphrase
```

Use live-trading credentials. The application creates every private API client
with OKX live mode (`flag="0"`).

The API key must be able to:

- Read the account balance, configuration, and fee rates.
- Set leverage and place live orders.

Withdrawal access is not used by this application and should not be enabled.
Use an IP allowlist where possible. Keep `.env` private, never paste its
contents into logs or screenshots, and never commit it to version control.

## Running the Application

With the virtual environment active:

```bash
python cdxo_gui.py
```

The application immediately starts a background request for live USDT equity.
If that request fails, **Capital** remains editable and can be entered manually,
but previewing still requires valid credentials because the account fee tier
must be loaded.

## GUI Parameters

| Parameter | Meaning |
| --- | --- |
| **Capital (USDT Equity)** | Capital used to calculate the risk budget. At startup and when **Refresh** is clicked, the application loads live USDT equity and truncates it to two decimal places. The value remains editable. |
| **Maximum Loss Ratio** | Fraction of Capital that may be lost at the estimated stop exit, including entry and stop-loss fees. Default: `0.02`, meaning 2%. It must be greater than 0 and less than 1. |
| **Take-Profit Multiple** | Target net reward divided by estimated net stop-loss risk. Default: `1.5`. Trading fees are included in both sides of the ratio. |
| **Leverage** | Integer leverage used for isolated margin. It must be between 1 and 125 and must not exceed the selected position tier's current maximum. Leverage changes margin and liquidation estimates, not the risk-based position size. |
| **Instrument ID** | OKX USDT linear perpetual-swap identifier. Default: `BTC-USDT-SWAP`. It must end with `-USDT-SWAP`. |
| **Limit Entry Price** | Price of the main limit entry order. It must be positive and exactly aligned with the instrument's current price tick. |
| **Stop-Loss Trigger** | Trigger price for the attached market stop loss. It must be positive, differ from the entry price, and align with the price tick. Its position relative to the entry price determines long or short direction. |

## Buttons and Workflow

### Refresh

Reloads live USDT equity. The result is truncated to two decimal places. If
Capital was edited while the request was running, the manual value is preserved.

### Read Rules & Preview

This button does not submit an order. It:

1. Validates all GUI inputs.
2. Loads the selected instrument's current trading rules.
3. Loads current isolated position tiers and maintenance margin requirements.
4. Loads the live account fee tier and exact instrument fee group.
5. Calculates direction, size, fees, take-profit price, margin, risk, and
   estimated liquidation price.
6. Displays warnings and enables **Confirm Entry** only after a valid preview.

If any input changes afterward, the preview becomes invalid and must be
generated again.

### Confirm Entry

Shows a final live-order confirmation dialog. Accepting that dialog sets
leverage and submits the real limit entry with attached exit orders. No order is
sent if the dialog is cancelled.

### New Trading Window

Creates another independent trading window. The keyboard shortcuts are
`Command+N` on macOS and `Ctrl+N` on Windows or Linux. Different windows can
prepare and submit orders for different instruments, but their risk and margin
calculations are not coordinated.

## Order Preview

The preview includes:

- Direction, instrument, entry, stop-loss, and calculated take-profit prices.
- Contract quantity and notional value.
- Account fee tier, fee group, maker rate, and taker rate.
- Estimated opening, take-profit closing, and market stop-loss fees.
- Risk budget, rounded net risk, and net reward-to-risk ratio.
- Estimated isolated margin and opening requirement.
- Position tier, maintenance margin rate, and tier leverage limit.
- Estimated liquidation price and its relationship to the stop-loss price.

The preview uses the stop-loss trigger as the estimated market fill price. It
does not predict stop-loss slippage or future funding fees.

## Liquidation Warnings

The liquidation price is an estimate based on the entered leverage, the current
position-tier maintenance margin rate, and the account taker fee rate. It
assumes:

- No existing isolated position in the same direction.
- No manually added margin.
- No account-state changes between preview and execution.

A critical warning appears if the stop-loss price is at or beyond the estimated
liquidation price. A proximity warning appears when the remaining safety gap is
20% or less of the distance from entry to the estimated liquidation price.
Actual liquidation is determined by OKX using mark price and live account
conditions; the OKX account display is authoritative.

## Calculation Rules

The following section defines the position-size and fee-aware take-profit
calculations used by `cdxo_gui.py`.

### Variables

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

### Position-Size Calculation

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

### Take-Profit Price Calculation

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

### Assumptions and Limitations

- The stop trigger price `S` is treated as the estimated market fill price.
  Stop-loss slippage is not included.
- Funding fees are not included.
- Fee rates are refreshed from the live OKX account when the rules are read and
  the order preview is generated.
- Calculations use the selected instrument's current contract size, lot size,
  minimum quantity, price tick, fee group, and account fee tier.
- The preview is an estimate. Actual fills, slippage, funding, account state,
  and exchange risk controls can change the realized result.

## Troubleshooting

### `Tkinter is unavailable`

Install the Tkinter package that matches the active Python installation, then
verify it with:

```bash
python -m tkinter
```

### Missing OKX credentials

Confirm that `.env` is next to `cdxo_gui.py` and contains all three required
variables: `API_KEY`, `API_SECRET`, and `API_PASSPHRASE`. Restart the
application after changing the file.

### USDT equity cannot be loaded

Check network access, API credentials, API-key permissions, and any configured
IP allowlist. Capital can be entered manually, but a valid private API
connection is still required to read fee rates during preview.

### Entry or stop price is rejected

Both prices must be exact multiples of the instrument's current `tickSz`.
Generate a new preview after correcting either price.

### Calculated order size is below the minimum

The risk budget is too small for the current stop distance and the instrument's
minimum contract quantity. Increase Capital or Maximum Loss Ratio, reduce the
stop distance, or choose another instrument. Increasing risk can increase real
loss.

### Leverage exceeds the position-tier limit

The GUI accepts integer values from 1 to 125, but OKX can impose a lower maximum
for the calculated position tier. Reduce Leverage and preview again.

### Preview passes but the order is rejected

The Capital field is a risk-sizing input, not a guarantee of available margin.
Open orders, other positions, account changes, fees, and simultaneous windows
can reduce available balance after preview. Check the rejection message and the
live OKX account state.

### Attached exits are not active

The attached take-profit and stop-loss orders become active only after the main
limit entry is fully filled. Check the main order status in OKX.

## Security and Safety Checklist

- Use an API key dedicated to this tool when possible.
- Enable only the account-reading and trading access the application needs.
- Do not enable withdrawal access.
- Restrict the API key by IP where practical.
- Keep `.env` out of version control and backups that are not encrypted.
- Verify the instrument, direction, price, size, leverage, take profit, stop
  loss, fees, and liquidation warning before confirmation.
- Check available margin across all open windows and existing OKX orders.
- Monitor the accepted order and attached exits directly in OKX.
- Revoke the API key immediately if its credentials may have been exposed.

This software provides calculations and order-entry assistance, not financial
advice or a guarantee of execution, profitability, stop-loss fill price, or
protection from liquidation.

## Project Files

| File | Purpose |
| --- | --- |
| `cdxo_gui.py` | Live OKX trading GUI and calculation logic |
| `README.md` | Installation, usage, safety, and calculation documentation |
| `.env` | Local API credentials; create this file yourself and keep it private |

## Reference

- [OKX API V5 documentation](https://www.okx.com/docs-v5/en/)
