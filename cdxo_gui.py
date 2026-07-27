from __future__ import annotations

import os
import queue
import threading
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_UP
from pathlib import Path
from typing import Any

import okx.Account as Account
import okx.PublicData as PublicData
import okx.Trade as Trade
from dotenv import load_dotenv

try:
    import tkinter as tk
    from tkinter import messagebox, ttk
except ModuleNotFoundError as exc:
    if exc.name != "_tkinter":
        raise
    tk = None
    ttk = None
    messagebox = None
    TK_IMPORT_ERROR: ModuleNotFoundError | None = exc
else:
    TK_IMPORT_ERROR = None


ENV_PATH = Path(__file__).with_name(".env")
MARGIN_MODE = "isolated"
LIQUIDATION_NEAR_RATIO = Decimal("0.20")


@dataclass(frozen=True)
class TradeInput:
    money: Decimal
    max_lose: Decimal
    bnf: Decimal
    lever: int
    inst_id: str
    entry_px: Decimal
    sl_trigger: Decimal


@dataclass(frozen=True)
class InstrumentSpec:
    contract_base_size: Decimal
    lot_size: Decimal
    min_size: Decimal
    tick_size: Decimal
    inst_family: str = ""
    fee_group_id: str = ""


@dataclass(frozen=True)
class TradingFeeRates:
    maker_cost_rate: Decimal
    taker_cost_rate: Decimal
    level: str
    group_id: str

    @property
    def conservative_limit_cost_rate(self) -> Decimal:
        return max(self.maker_cost_rate, self.taker_cost_rate)


@dataclass(frozen=True)
class PositionTier:
    tier: str
    min_size: Decimal
    max_size: Decimal
    maintenance_margin_rate: Decimal
    max_leverage: Decimal


@dataclass(frozen=True)
class OrderPreview:
    params: TradeInput
    direction: str
    position_side: str
    open_side: str
    take_profit: Decimal
    order_size: Decimal
    notional: Decimal
    estimated_margin: Decimal
    risk_budget: Decimal
    actual_risk: Decimal
    actual_reward: Decimal
    stop_distance_ratio: Decimal
    instrument: InstrumentSpec
    fee_rates: TradingFeeRates
    opening_fee: Decimal
    take_profit_fee: Decimal
    stop_loss_fee: Decimal
    margin_warning: bool
    liquidation_price: Decimal | None = None
    maintenance_margin_rate: Decimal | None = None
    position_tier: str | None = None
    tier_max_leverage: Decimal | None = None
    liquidation_proximity_ratio: Decimal | None = None
    liquidation_status: str = "unavailable"


@dataclass(frozen=True)
class SubmitResult:
    order_id: str
    position_mode: str


@dataclass(frozen=True)
class AccountBalance:
    amount: Decimal
    source_field: str


def decimal_str(value: Decimal) -> str:
    return format(value, "f")


def display_decimal(value: Decimal, max_places: int = 8) -> str:
    result = f"{value:.{max_places}f}".rstrip("0").rstrip(".")
    return result or "0"


def assert_ok(response: Any, action: str) -> None:
    if not isinstance(response, dict) or response.get("code") != "0":
        raise RuntimeError(f"{action} failed: {response}")

    for item in response.get("data") or []:
        if isinstance(item, dict) and item.get("sCode") not in (None, "", "0"):
            message = item.get("sMsg") or item.get("sCode")
            raise RuntimeError(f"{action} failed: {message}")


def parse_decimal(label: str, raw_value: str) -> Decimal:
    value = raw_value.strip()
    if not value:
        raise ValueError(f'Please enter "{label}".')
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f'"{label}" must be a number.') from exc
    if not result.is_finite():
        raise ValueError(f'"{label}" must be a finite number.')
    return result


def parse_trade_input(values: dict[str, str]) -> TradeInput:
    money = parse_decimal("Capital", values["money"])
    max_lose = parse_decimal("Maximum loss ratio", values["max_lose"])
    bnf = parse_decimal("Take-profit multiple", values["bnf"])
    leverage_value = parse_decimal("Leverage", values["lever"])
    entry_px = parse_decimal("Limit entry price", values["entry_px"])
    sl_trigger = parse_decimal("Stop-loss trigger", values["sl_trigger"])
    inst_id = values["inst_id"].strip().upper()

    if money <= 0:
        raise ValueError("Capital must be greater than 0.")
    if not Decimal("0") < max_lose < Decimal("1"):
        raise ValueError(
            "Maximum loss ratio must be greater than 0 and less than 1, "
            "for example 0.02."
        )
    if bnf <= 0:
        raise ValueError("Take-profit multiple must be greater than 0.")
    if leverage_value != leverage_value.to_integral_value():
        raise ValueError("Leverage must be an integer.")
    lever = int(leverage_value)
    if not 1 <= lever <= 125:
        raise ValueError("Leverage must be between 1 and 125.")
    if not inst_id:
        raise ValueError('Please enter "Instrument ID".')
    if not inst_id.endswith("-USDT-SWAP"):
        raise ValueError(
            "This tool supports only USDT-margined linear perpetual swaps. "
            "The instrument ID must end with -USDT-SWAP."
        )
    if entry_px <= 0 or sl_trigger <= 0:
        raise ValueError(
            "Limit entry price and stop-loss trigger must be greater than 0."
        )
    if entry_px == sl_trigger:
        raise ValueError(
            "Stop-loss trigger cannot equal the limit entry price."
        )

    return TradeInput(
        money=money,
        max_lose=max_lose,
        bnf=bnf,
        lever=lever,
        inst_id=inst_id,
        entry_px=entry_px,
        sl_trigger=sl_trigger,
    )


def instrument_spec_from_response(
    response: Any, inst_id: str
) -> InstrumentSpec:
    assert_ok(response, "Loading instrument rules")
    data = response.get("data") or []
    if not data:
        raise ValueError(f"Instrument not found: {inst_id}")

    instrument = data[0]
    if instrument.get("state") != "live":
        raise ValueError(
            f"Instrument is not tradable: {inst_id} "
            f"(state={instrument.get('state')})"
        )
    if instrument.get("ctType") != "linear":
        raise ValueError(
            "Only linear contracts are supported. "
            f"{inst_id} has ctType={instrument.get('ctType')}."
        )

    try:
        contract_value = Decimal(instrument["ctVal"])
        contract_multiplier = Decimal(instrument.get("ctMult") or "1")
        lot_size = Decimal(instrument["lotSz"])
        min_size = Decimal(instrument["minSz"])
        tick_size = Decimal(instrument["tickSz"])
    except (InvalidOperation, KeyError) as exc:
        raise ValueError(
            f"Instrument rules are incomplete: {instrument}"
        ) from exc

    contract_base_size = contract_value * contract_multiplier
    if min(contract_base_size, lot_size, min_size, tick_size) <= 0:
        raise ValueError(
            f"Instrument rules contain invalid values: {instrument}"
        )

    return InstrumentSpec(
        contract_base_size=contract_base_size,
        lot_size=lot_size,
        min_size=min_size,
        tick_size=tick_size,
        inst_family=str(
            instrument.get("instFamily")
            or inst_id.removesuffix("-SWAP")
        ),
        fee_group_id=str(instrument.get("groupId") or ""),
    )


def position_tier_from_response(
    response: Any, order_size: Decimal
) -> PositionTier:
    assert_ok(response, "Loading position tiers")
    data = response.get("data") or []
    if not data:
        raise ValueError(
            "OKX returned no position tiers; liquidation price "
            "cannot be estimated."
        )

    for item in data:
        try:
            min_size = Decimal(item["minSz"])
            max_size = Decimal(item["maxSz"])
            maintenance_margin_rate = Decimal(item["mmr"])
            max_leverage = Decimal(item["maxLever"])
        except (InvalidOperation, KeyError) as exc:
            raise ValueError(
                f"Position tier data is incomplete: {item}"
            ) from exc

        values = (
            min_size,
            max_size,
            maintenance_margin_rate,
            max_leverage,
        )
        if any(not value.is_finite() for value in values):
            raise ValueError(
                f"Position tier contains non-finite values: {item}"
            )
        if (
            min_size < 0
            or max_size <= 0
            or maintenance_margin_rate < 0
            or max_leverage <= 0
        ):
            raise ValueError(
                f"Position tier contains invalid values: {item}"
            )

        if min_size <= order_size <= max_size:
            return PositionTier(
                tier=str(item.get("tier") or "?"),
                min_size=min_size,
                max_size=max_size,
                maintenance_margin_rate=maintenance_margin_rate,
                max_leverage=max_leverage,
            )

    raise ValueError(
        f"Order size {decimal_str(order_size)} is outside the position-tier "
        "range returned by OKX."
    )


def trading_fee_rates_from_response(
    response: Any, fee_group_id: str
) -> TradingFeeRates:
    assert_ok(response, "Loading account fee rates")
    data = response.get("data") or []
    if not data:
        raise ValueError("OKX returned no account fee rates.")

    fee_data = data[0]
    groups = fee_data.get("feeGroup") or []
    if groups:
        if not all(isinstance(group, dict) for group in groups):
            raise ValueError("OKX returned invalid fee-group data.")
        if fee_group_id:
            selected_group = next(
                (
                    group
                    for group in groups
                    if str(group.get("groupId") or "") == fee_group_id
                ),
                None,
            )
            if selected_group is None:
                returned_group_ids = ", ".join(
                    str(group.get("groupId") or "?") for group in groups
                )
                raise ValueError(
                    "OKX did not return fee group "
                    f"{fee_group_id} for this instrument "
                    f"(returned: {returned_group_ids})."
                )
        elif len(groups) == 1:
            selected_group = groups[0]
        else:
            raise ValueError(
                "The instrument rules did not provide a fee-group ID, so a "
                "fee rate cannot be selected safely from multiple groups."
            )

        maker_raw = selected_group.get("maker")
        taker_raw = selected_group.get("taker")
        selected_group_id = str(selected_group.get("groupId") or fee_group_id)
    else:
        maker_raw = fee_data.get("makerU")
        taker_raw = fee_data.get("takerU")
        if maker_raw in (None, ""):
            maker_raw = fee_data.get("maker")
        if taker_raw in (None, ""):
            taker_raw = fee_data.get("taker")
        selected_group_id = fee_group_id

    try:
        # OKX API: negative rates are commissions; positive rates are rebates.
        maker_cost_rate = -Decimal(str(maker_raw))
        taker_cost_rate = -Decimal(str(taker_raw))
    except InvalidOperation as exc:
        raise ValueError(
            f"Invalid OKX fee rates: maker={maker_raw}, taker={taker_raw}"
        ) from exc

    for name, rate in (
        ("maker", maker_cost_rate),
        ("taker", taker_cost_rate),
    ):
        if not rate.is_finite() or abs(rate) >= Decimal("0.1"):
            raise ValueError(f"Abnormal OKX {name} fee rate: {rate}")

    return TradingFeeRates(
        maker_cost_rate=maker_cost_rate,
        taker_cost_rate=taker_cost_rate,
        level=str(fee_data.get("level") or ""),
        group_id=selected_group_id,
    )


def fetch_trading_fee_rates(
    inst_family: str, fee_group_id: str
) -> TradingFeeRates:
    api_key, api_secret, passphrase = load_credentials()
    account_api = Account.AccountAPI(
        api_key=api_key,
        api_secret_key=api_secret,
        passphrase=passphrase,
        flag="0",
    )
    try:
        response = account_api.get_fee_rates(
            instType="SWAP",
            instFamily=inst_family,
        )
    finally:
        account_api.close()
    return trading_fee_rates_from_response(response, fee_group_id)


def calculate_preview(
    params: TradeInput,
    instrument: InstrumentSpec,
    fee_rates: TradingFeeRates,
) -> OrderPreview:
    if params.entry_px % instrument.tick_size != 0:
        raise ValueError(
            "Limit entry price must be a multiple of the price tick "
            f"{decimal_str(instrument.tick_size)}."
        )
    if params.sl_trigger % instrument.tick_size != 0:
        raise ValueError(
            "Stop-loss trigger must be a multiple of the price tick "
            f"{decimal_str(instrument.tick_size)}."
        )

    is_long = params.sl_trigger < params.entry_px
    direction_sign = Decimal("1") if is_long else Decimal("-1")
    direction = "Long" if is_long else "Short"
    position_side = "long" if is_long else "short"
    open_side = "buy" if is_long else "sell"

    stop_distance = abs(params.entry_px - params.sl_trigger)
    stop_distance_ratio = stop_distance / params.entry_px
    risk_budget = params.money * params.max_lose
    opening_fee_rate = fee_rates.conservative_limit_cost_rate
    take_profit_fee_rate = fee_rates.conservative_limit_cost_rate
    stop_loss_fee_rate = fee_rates.taker_cost_rate
    net_stop_loss_per_base = (
        stop_distance
        + params.entry_px * opening_fee_rate
        + params.sl_trigger * stop_loss_fee_rate
    )
    if net_stop_loss_per_base <= 0:
        raise ValueError(
            "Net stop-loss risk per base unit must be greater than 0."
        )

    # Net take-profit reward = bnf * net stop-loss risk:
    # d*(tp-entry) - entry*f_open - tp*f_tp
    #   = bnf*(abs(entry-stop) + entry*f_open + stop*f_sl)
    denominator = direction_sign - take_profit_fee_rate
    if denominator == 0:
        raise ValueError(
            "The take-profit fee rate makes the formula denominator zero."
        )
    raw_take_profit = (
        direction_sign * params.entry_px
        + params.entry_px * opening_fee_rate
        + params.bnf * net_stop_loss_per_base
    ) / denominator

    # Preserve net reward/risk >= bnf: round long up and short down.
    take_profit_rounding = ROUND_UP if is_long else ROUND_DOWN
    take_profit = (
        raw_take_profit / instrument.tick_size
    ).to_integral_value(rounding=take_profit_rounding) * instrument.tick_size
    if take_profit <= 0:
        raise ValueError(
            "Calculated take-profit price is not positive. "
            "Reduce the take-profit multiple."
        )
    if (is_long and take_profit <= params.entry_px) or (
        not is_long and take_profit >= params.entry_px
    ):
        raise ValueError(
            "The rounded take-profit price is on the wrong side of the "
            "entry price. Increase the take-profit multiple."
        )

    raw_size = risk_budget / (
        instrument.contract_base_size * net_stop_loss_per_base
    )
    order_size = (
        raw_size / instrument.lot_size
    ).to_integral_value(rounding=ROUND_DOWN) * instrument.lot_size
    if order_size < instrument.min_size:
        raise ValueError(
            "Calculated order size "
            f"{decimal_str(order_size)} is below the minimum "
            f"{decimal_str(instrument.min_size)}. Increase capital or the "
            "maximum loss ratio."
        )

    notional = order_size * instrument.contract_base_size * params.entry_px
    estimated_margin = notional / Decimal(params.lever)
    base_quantity = order_size * instrument.contract_base_size
    opening_fee = base_quantity * params.entry_px * opening_fee_rate
    take_profit_fee = (
        base_quantity * take_profit * take_profit_fee_rate
    )
    stop_loss_fee = (
        base_quantity * params.sl_trigger * stop_loss_fee_rate
    )
    actual_risk = (
        base_quantity * stop_distance + opening_fee + stop_loss_fee
    )
    actual_reward = (
        base_quantity * abs(take_profit - params.entry_px)
        - opening_fee
        - take_profit_fee
    )

    return OrderPreview(
        params=params,
        direction=direction,
        position_side=position_side,
        open_side=open_side,
        take_profit=take_profit,
        order_size=order_size,
        notional=notional,
        estimated_margin=estimated_margin,
        risk_budget=risk_budget,
        actual_risk=actual_risk,
        actual_reward=actual_reward,
        stop_distance_ratio=stop_distance_ratio,
        instrument=instrument,
        fee_rates=fee_rates,
        opening_fee=opening_fee,
        take_profit_fee=take_profit_fee,
        stop_loss_fee=stop_loss_fee,
        margin_warning=(
            estimated_margin + max(Decimal("0"), opening_fee) > params.money
        ),
    )


def add_liquidation_estimate(
    preview: OrderPreview, position_tier: PositionTier
) -> OrderPreview:
    params = preview.params
    leverage = Decimal(params.lever)
    if leverage > position_tier.max_leverage:
        raise ValueError(
            f"This position belongs to tier {position_tier.tier}, whose "
            "maximum leverage is "
            f"{decimal_str(position_tier.max_leverage)}. "
            f"The entered leverage is {params.lever}."
        )

    liquidation_fee_rate = max(
        Decimal("0"), preview.fee_rates.taker_cost_rate
    )
    mmr_with_buffer = (
        position_tier.maintenance_margin_rate + liquidation_fee_rate
    )
    if preview.position_side == "long":
        denominator = Decimal("1") - mmr_with_buffer
        if denominator <= 0:
            raise ValueError(
                "The maintenance margin rate is too high to estimate the "
                "long liquidation price."
            )
        raw_liquidation_price = (
            params.entry_px
            * (Decimal("1") - Decimal("1") / leverage)
            / denominator
        )
        liquidation_price = (
            raw_liquidation_price / preview.instrument.tick_size
        ).to_integral_value(rounding=ROUND_UP) * preview.instrument.tick_size
        stop_beyond_liquidation = params.sl_trigger <= liquidation_price
        safety_gap = params.sl_trigger - liquidation_price
    else:
        raw_liquidation_price = (
            params.entry_px
            * (Decimal("1") + Decimal("1") / leverage)
            / (Decimal("1") + mmr_with_buffer)
        )
        liquidation_price = (
            raw_liquidation_price / preview.instrument.tick_size
        ).to_integral_value(rounding=ROUND_DOWN) * preview.instrument.tick_size
        stop_beyond_liquidation = params.sl_trigger >= liquidation_price
        safety_gap = liquidation_price - params.sl_trigger

    liquidation_distance = abs(params.entry_px - liquidation_price)
    if stop_beyond_liquidation:
        liquidation_status = "beyond"
        proximity_ratio = Decimal("0")
    elif liquidation_distance == 0:
        liquidation_status = "near"
        proximity_ratio = Decimal("0")
    else:
        proximity_ratio = max(Decimal("0"), safety_gap) / liquidation_distance
        liquidation_status = (
            "near"
            if proximity_ratio <= LIQUIDATION_NEAR_RATIO
            else "safe"
        )

    return replace(
        preview,
        liquidation_price=liquidation_price,
        maintenance_margin_rate=position_tier.maintenance_margin_rate,
        position_tier=position_tier.tier,
        tier_max_leverage=position_tier.max_leverage,
        liquidation_proximity_ratio=proximity_ratio,
        liquidation_status=liquidation_status,
    )


def fetch_preview(params: TradeInput) -> OrderPreview:
    public_api = PublicData.PublicAPI(flag="0")
    try:
        instrument_response = public_api.get_instruments(
            instType="SWAP", instId=params.inst_id
        )
        inst_family = params.inst_id.removesuffix("-SWAP")
        tier_response = public_api.get_position_tiers(
            instType="SWAP",
            tdMode=MARGIN_MODE,
            instFamily=inst_family,
        )
    finally:
        public_api.close()
    instrument = instrument_spec_from_response(
        instrument_response, params.inst_id
    )
    fee_rates = fetch_trading_fee_rates(
        instrument.inst_family,
        instrument.fee_group_id,
    )
    preview = calculate_preview(params, instrument, fee_rates)
    position_tier = position_tier_from_response(
        tier_response, preview.order_size
    )
    return add_liquidation_estimate(preview, position_tier)


def load_credentials() -> tuple[str, str, str]:
    load_dotenv(dotenv_path=ENV_PATH, override=False)
    credentials = (
        os.getenv("API_KEY", "").strip(),
        os.getenv("API_SECRET", "").strip(),
        os.getenv("API_PASSPHRASE", "").strip(),
    )
    names = ("API_KEY", "API_SECRET", "API_PASSPHRASE")
    missing = [name for name, value in zip(names, credentials) if not value]
    if missing:
        raise RuntimeError(
            f"{ENV_PATH.name} is missing OKX credentials: "
            f"{', '.join(missing)}"
        )
    return credentials


def usdt_balance_from_response(response: Any) -> AccountBalance:
    assert_ok(response, "Loading USDT account balance")
    account_data = response.get("data") or []
    if not account_data:
        raise RuntimeError(
            "Loading USDT account balance failed: empty response data."
        )

    details = account_data[0].get("details") or []
    usdt_detail = next(
        (item for item in details if item.get("ccy") == "USDT"),
        None,
    )
    if usdt_detail is None:
        return AccountBalance(amount=Decimal("0"), source_field="eq")

    for field in ("eq", "cashBal", "availBal"):
        raw_value = usdt_detail.get(field)
        if raw_value in (None, ""):
            continue
        try:
            amount = Decimal(raw_value)
        except InvalidOperation as exc:
            raise RuntimeError(
                f"OKX returned a non-numeric USDT {field}: {raw_value}"
            ) from exc
        if not amount.is_finite() or amount < 0:
            raise RuntimeError(
                f"OKX returned an invalid USDT {field}: {raw_value}"
            )
        return AccountBalance(amount=amount, source_field=field)

    return AccountBalance(amount=Decimal("0"), source_field="eq")


def fetch_usdt_balance() -> AccountBalance:
    api_key, api_secret, passphrase = load_credentials()
    account_api = Account.AccountAPI(
        api_key=api_key,
        api_secret_key=api_secret,
        passphrase=passphrase,
        flag="0",
    )
    try:
        response = account_api.get_account_balance(ccy="USDT")
        return usdt_balance_from_response(response)
    finally:
        account_api.close()


def submit_order(preview: OrderPreview) -> SubmitResult:
    api_key, api_secret, passphrase = load_credentials()
    account_api = Account.AccountAPI(
        api_key=api_key,
        api_secret_key=api_secret,
        passphrase=passphrase,
        flag="0",
    )
    trade_api = Trade.TradeAPI(
        api_key=api_key,
        api_secret_key=api_secret,
        passphrase=passphrase,
        flag="0",
    )

    try:
        config_response = account_api.get_account_config()
        assert_ok(config_response, "Loading account configuration")
        config_data = config_response.get("data") or []
        if not config_data:
            raise RuntimeError(
                "Loading account configuration failed: empty response data."
            )
        position_mode = config_data[0].get("posMode")
        if position_mode == "long_short_mode":
            order_position_side = preview.position_side
            leverage_position_side = preview.position_side
        elif position_mode == "net_mode":
            order_position_side = "net"
            leverage_position_side = ""
        else:
            raise RuntimeError(
                f"Unsupported account position mode: {position_mode}"
            )

        leverage_response = account_api.set_leverage(
            instId=preview.params.inst_id,
            lever=str(preview.params.lever),
            mgnMode=MARGIN_MODE,
            posSide=leverage_position_side,
        )
        assert_ok(leverage_response, "Setting leverage")

        order_response = trade_api.place_order(
            instId=preview.params.inst_id,
            tdMode=MARGIN_MODE,
            side=preview.open_side,
            ordType="limit",
            px=decimal_str(preview.params.entry_px),
            sz=decimal_str(preview.order_size),
            posSide=order_position_side,
            attachAlgoOrds=[
                {
                    "tpOrdKind": "limit",
                    "tpOrdPx": decimal_str(preview.take_profit),
                    "slTriggerPx": decimal_str(preview.params.sl_trigger),
                    "slOrdPx": "-1",
                }
            ],
        )
        assert_ok(order_response, "Submitting entry order")
        order_data = order_response.get("data") or []
        order_id = order_data[0].get("ordId") if order_data else None
        if not order_id:
            raise RuntimeError(
                "Order was submitted but no order ID was returned: "
                f"{order_response}"
            )
        return SubmitResult(order_id=order_id, position_mode=position_mode)
    finally:
        account_api.close()
        trade_api.close()


def liquidation_warning_text(preview: OrderPreview) -> str:
    if preview.liquidation_price is None:
        return (
            "⚠️ Liquidation price cannot be estimated. Do not rely on this "
            "tool alone to assess liquidation risk."
        )

    price_gap = abs(
        preview.params.sl_trigger - preview.liquidation_price
    )
    gap_ratio = price_gap / preview.params.entry_px * Decimal("100")
    if preview.liquidation_status == "beyond":
        return (
            "🚨 CRITICAL: The stop-loss price is at or beyond the estimated "
            "liquidation price. Liquidation may occur before the stop loss."
        )
    if preview.liquidation_status == "near":
        proximity = (
            preview.liquidation_proximity_ratio or Decimal("0")
        ) * Decimal("100")
        return (
            "⚠️ LIQUIDATION PROXIMITY: The stop-loss price is only "
            f"{display_decimal(price_gap)}"
            " away from the estimated liquidation price "
            f"({display_decimal(gap_ratio)}% of entry; the safety gap is "
            f"{display_decimal(proximity)}% of the entry-to-liquidation "
            "distance)."
        )
    return (
        "Liquidation check: The stop-loss price is on the safer side of the "
        f"estimated liquidation price, with a gap of "
        f"{display_decimal(price_gap)} "
        f"({display_decimal(gap_ratio)}% of entry)."
    )


def format_preview(preview: OrderPreview) -> str:
    params = preview.params
    actual_ratio = (
        preview.actual_reward / preview.actual_risk
        if preview.actual_risk
        else Decimal("0")
    )
    leveraged_stop_move = (
        preview.stop_distance_ratio * Decimal(params.lever)
    )
    if preview.liquidation_price is None:
        liquidation_price_line = "Estimated liquidation price: unavailable"
        tier_line = "Position tier: unavailable"
    else:
        liquidation_price_line = (
            "Estimated liquidation price (mark price): "
            f"{decimal_str(preview.liquidation_price)}"
        )
        tier_line = (
            f"Position tier: {preview.position_tier}; "
            "MMR: "
            f"{display_decimal((preview.maintenance_margin_rate or Decimal('0')) * 100)}%; "
            "tier max leverage: "
            f"{decimal_str(preview.tier_max_leverage or Decimal('0'))}"
        )
    lines = [
        "Environment: Live only",
        f"Direction: {preview.direction}",
        f"Instrument: {params.inst_id}",
        f"Limit entry price: {decimal_str(params.entry_px)}",
        (
            f"Stop-loss trigger: {decimal_str(params.sl_trigger)} "
            "(OKX uses last price by default; market order after trigger)"
        ),
        f"Take-profit limit: {decimal_str(preview.take_profit)}",
        liquidation_price_line,
        liquidation_warning_text(preview),
        tier_line,
        (
            f"Account fee tier: {preview.fee_rates.level or 'unknown'}; "
            f"group: {preview.fee_rates.group_id or 'unknown'}"
        ),
        (
            "Fee cost rates: "
            f"maker {display_decimal(preview.fee_rates.maker_cost_rate * 100, 6)}%; "
            f"taker {display_decimal(preview.fee_rates.taker_cost_rate * 100, 6)}%; "
            "entry/TP use the higher rate; stop loss uses taker"
        ),
        f"Order size: {decimal_str(preview.order_size)} contracts",
        f"Notional value: {display_decimal(preview.notional)} USDT",
        f"Estimated margin: {display_decimal(preview.estimated_margin)} USDT",
        (
            "Estimated opening requirement (margin + opening fee): "
            f"{display_decimal(preview.estimated_margin + max(Decimal('0'), preview.opening_fee))} "
            "USDT"
        ),
        f"Risk budget: {display_decimal(preview.risk_budget)} USDT",
        f"Estimated opening fee: {display_decimal(preview.opening_fee)} USDT",
        (
            "Estimated take-profit closing fee: "
            f"{display_decimal(preview.take_profit_fee)} USDT"
        ),
        (
            "Estimated market stop-loss fee: "
            f"{display_decimal(preview.stop_loss_fee)} USDT"
        ),
        (
            "Rounded net risk (fees included): "
            f"{display_decimal(preview.actual_risk)} USDT"
        ),
        (
            "Rounded net reward-to-risk ratio (fees included): "
            f"{display_decimal(actual_ratio)}"
        ),
        (
            "Stop distance: "
            f"{display_decimal(preview.stop_distance_ratio * 100)}%"
        ),
        (
            "Stop distance x leverage: "
            f"{display_decimal(leveraged_stop_move * 100)}%"
        ),
        (
            "WARNING: Estimated margin plus the opening fee exceeds the "
            "entered capital. The order may fail due to insufficient balance."
            if preview.margin_warning
            else (
                "Check passed: Estimated margin plus the opening fee does "
                "not exceed the entered capital."
            )
        ),
        (
            "Risk and take-profit calculations include trading fees but "
            "exclude stop-loss slippage and funding fees."
        ),
        (
            "The liquidation estimate assumes no existing isolated position "
            "in the same direction and no added margin, and uses the account "
            "taker fee rate. Use the OKX mark price and account display as "
            "the authoritative values."
        ),
        (
            "Attached take-profit and stop-loss orders become active after "
            "the main limit order is fully filled."
        ),
    ]
    return "\n".join(lines)


class TradingApp:
    DEFAULTS = {
        "money": "",
        "max_lose": "0.02",
        "bnf": "1.5",
        "lever": "",
        "inst_id": "BTC-USDT-SWAP",
        "entry_px": "",
        "sl_trigger": "",
    }

    FIELD_LABELS = (
        ("money", "Capital (USDT Equity)"),
        ("max_lose", "Maximum Loss Ratio"),
        ("bnf", "Take-Profit Multiple"),
        ("lever", "Leverage"),
        ("inst_id", "Instrument ID"),
        ("entry_px", "Limit Entry Price"),
        ("sl_trigger", "Stop-Loss Trigger"),
    )

    def __init__(
        self,
        root: Any,
        new_window_callback: Any,
        window_number: int,
    ) -> None:
        self.root = root
        self.new_window_callback = new_window_callback
        self.root.title(f"OKX Lightweight Entry Tool #{window_number}")
        self.root.geometry("720x700")
        self.root.minsize(660, 650)

        self.values = {
            name: tk.StringVar(value=value)
            for name, value in self.DEFAULTS.items()
        }
        self.status = tk.StringVar(
            value="Loading live OKX account USDT equity..."
        )
        self.result_queue: queue.Queue[
            tuple[str, int, object]
        ] = queue.Queue()
        self.current_preview: OrderPreview | None = None
        self.revision = 0
        self.busy_operation: str | None = None
        self.balance_request_id = 0
        self.balance_pending = False
        self.form_widgets: list[Any] = []

        self._build_ui()
        for variable in self.values.values():
            variable.trace_add("write", self._on_input_changed)
        self.root.bind("<Command-n>", self._open_new_window)
        self.root.bind("<Control-n>", self._open_new_window)
        self.root.after(100, self._poll_results)
        self.root.after(50, self._start_balance_fetch)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=16)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)

        header = ttk.Frame(outer)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        header.columnconfigure(0, weight=1)

        title = ttk.Label(
            header,
            text="OKX Perpetual Entry Tool",
            font=("", 17, "bold"),
        )
        title.grid(row=0, column=0, sticky="w")

        ttk.Button(
            header,
            text="New Trading Window",
            command=self.new_window_callback,
        ).grid(row=0, column=1, sticky="e", padx=(12, 0))

        form = ttk.LabelFrame(outer, text="Trade Parameters", padding=12)
        form.grid(row=1, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)

        for row, (name, label) in enumerate(self.FIELD_LABELS):
            ttk.Label(form, text=label).grid(
                row=row, column=0, sticky="w", padx=(0, 12), pady=5
            )
            entry = ttk.Entry(form, textvariable=self.values[name])
            entry.grid(
                row=row,
                column=1,
                columnspan=1 if name == "money" else 2,
                sticky="ew",
                pady=5,
            )
            self.form_widgets.append(entry)
            if name == "money":
                self.balance_button = ttk.Button(
                    form,
                    text="Refresh",
                    width=9,
                    command=self._start_balance_fetch,
                )
                self.balance_button.grid(
                    row=row,
                    column=2,
                    sticky="e",
                    padx=(8, 0),
                    pady=5,
                )
                self.form_widgets.append(self.balance_button)

        buttons = ttk.Frame(outer)
        buttons.grid(row=2, column=0, sticky="ew", pady=12)
        buttons.columnconfigure((0, 1), weight=1)

        self.preview_button = ttk.Button(
            buttons,
            text="Read Rules & Preview",
            command=self._start_preview,
        )
        self.preview_button.grid(row=0, column=0, sticky="ew", padx=(0, 6))

        self.submit_button = ttk.Button(
            buttons,
            text="Confirm Entry",
            command=self._confirm_submit,
            state="disabled",
        )
        self.submit_button.grid(row=0, column=1, sticky="ew", padx=(6, 0))

        preview_frame = ttk.LabelFrame(outer, text="Order Preview", padding=8)
        preview_frame.grid(row=3, column=0, sticky="nsew")
        outer.rowconfigure(3, weight=1)
        preview_frame.columnconfigure(0, weight=1)
        preview_frame.rowconfigure(0, weight=1)

        self.preview_text = tk.Text(
            preview_frame,
            height=15,
            wrap="word",
            padx=8,
            pady=8,
            state="disabled",
            background="#f7f7f7",
        )
        self.preview_text.grid(row=0, column=0, sticky="nsew")
        preview_scrollbar = ttk.Scrollbar(
            preview_frame,
            orient="vertical",
            command=self.preview_text.yview,
        )
        preview_scrollbar.grid(row=0, column=1, sticky="ns")
        self.preview_text.configure(yscrollcommand=preview_scrollbar.set)

        status_label = ttk.Label(
            outer,
            textvariable=self.status,
            wraplength=610,
        )
        status_label.grid(row=4, column=0, sticky="ew", pady=(10, 0))

        ttk.Label(
            outer,
            text=f"API credentials loaded from: {ENV_PATH}",
            foreground="#666666",
            wraplength=610,
        ).grid(row=5, column=0, sticky="w", pady=(6, 0))

    def _open_new_window(self, _event: object = None) -> str:
        self.new_window_callback()
        return "break"

    def _on_input_changed(self, *_args: object) -> None:
        self.revision += 1
        if self.current_preview is not None:
            self.current_preview = None
            self.submit_button.configure(state="disabled")
            self.status.set(
                "Parameters changed. Read the rules and preview again."
            )

    def _start_balance_fetch(self) -> None:
        self.balance_request_id += 1
        request_id = self.balance_request_id
        expected_money = self.values["money"].get()
        self.balance_pending = True
        self.balance_button.configure(state="disabled")
        if self.busy_operation is None:
            self.status.set("Loading live OKX USDT equity...")
        threading.Thread(
            target=self._balance_worker,
            args=(request_id, expected_money),
            daemon=True,
        ).start()

    def _balance_worker(
        self,
        request_id: int,
        expected_money: str,
    ) -> None:
        try:
            balance = fetch_usdt_balance()
            result: object = (balance, expected_money)
            event = "balance_ok"
        except Exception as exc:
            result = str(exc)
            event = "balance_error"
        self.result_queue.put((event, request_id, result))

    def _handle_balance_result(
        self,
        event: str,
        request_id: int,
        result: object,
    ) -> None:
        if request_id != self.balance_request_id:
            return

        self.balance_pending = False
        if self.busy_operation != "submit":
            self.balance_button.configure(state="normal")

        if event == "balance_error":
            if self.busy_operation is None:
                self.status.set(
                    f"Failed to load live USDT equity: {result}. "
                    "Check the live API credentials or enter capital manually."
                )
            return

        balance, expected_money = result
        if not isinstance(balance, AccountBalance):
            raise TypeError("Invalid account balance result type.")

        current_money = self.values["money"].get()
        can_replace = (
            self.busy_operation is None
            and current_money == expected_money
        )
        if can_replace:
            had_preview = self.current_preview is not None
            balance_text = decimal_str(
                balance.amount.quantize(
                    Decimal("0.01"),
                    rounding=ROUND_DOWN,
                )
            )
            if current_money != balance_text:
                self.values["money"].set(balance_text)
            if had_preview and current_money != balance_text:
                self.status.set(
                    f"Live OKX USDT equity was updated to {balance_text}. "
                    "Read the rules and preview again."
                )
            else:
                self.status.set(
                    f"Live OKX USDT equity loaded: {balance_text} "
                    f"(source field: {balance.source_field}). "
                    "Complete the parameters and preview the order."
                )
        elif self.busy_operation is None:
            self.status.set(
                "USDT equity was loaded, but Capital was edited manually, "
                "so it was not overwritten."
            )

    def _raw_values(self) -> dict[str, str]:
        return {name: variable.get() for name, variable in self.values.items()}

    def _set_preview_text(self, text: str) -> None:
        self.preview_text.configure(state="normal")
        self.preview_text.delete("1.0", "end")
        self.preview_text.insert("1.0", text)
        self.preview_text.tag_configure(
            "danger",
            foreground="#b00020",
            font=("", 11, "bold"),
        )
        self.preview_text.tag_configure(
            "warning",
            foreground="#9a6700",
            font=("", 11, "bold"),
        )
        for marker, tag in (("🚨", "danger"), ("⚠️", "warning")):
            position = self.preview_text.search(marker, "1.0", stopindex="end")
            if position:
                self.preview_text.tag_add(
                    tag,
                    position,
                    f"{position} lineend",
                )
        self.preview_text.configure(state="disabled")

    def _set_form_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in self.form_widgets:
            widget.configure(state=state)
        if enabled and self.balance_pending:
            self.balance_button.configure(state="disabled")

    def _start_preview(self) -> None:
        if self.busy_operation is not None:
            return
        try:
            params = parse_trade_input(self._raw_values())
        except ValueError as exc:
            messagebox.showerror(
                "Invalid Parameters", str(exc), parent=self.root
            )
            return

        revision = self.revision
        self.busy_operation = "preview"
        self.preview_button.configure(state="disabled")
        self.submit_button.configure(state="disabled")
        self.status.set(
            "Loading OKX instrument rules and calculating the position..."
        )
        threading.Thread(
            target=self._preview_worker,
            args=(params, revision),
            daemon=True,
        ).start()

    def _preview_worker(self, params: TradeInput, revision: int) -> None:
        try:
            result: object = fetch_preview(params)
            event = "preview_ok"
        except Exception as exc:
            result = str(exc)
            event = "preview_error"
        self.result_queue.put((event, revision, result))

    def _confirm_submit(self) -> None:
        if self.busy_operation is not None or self.current_preview is None:
            return
        preview = self.current_preview
        liquidation_confirmation = (
            "Estimated liquidation price: "
            f"{decimal_str(preview.liquidation_price)}\n"
            if preview.liquidation_price is not None
            else "Estimated liquidation price: unavailable\n"
        )
        if preview.liquidation_status in {"near", "beyond"}:
            liquidation_confirmation += (
                liquidation_warning_text(preview) + "\n"
            )
        confirmation = (
            "This sends a real order to OKX live trading and can cause real "
            "financial loss.\n\n"
            + "Environment: Live only\n"
            + f"Direction: {preview.direction}\n"
            + f"Instrument: {preview.params.inst_id}\n"
            + f"Entry price: {decimal_str(preview.params.entry_px)}\n"
            + f"Size: {decimal_str(preview.order_size)} contracts\n"
            + f"Take profit: {decimal_str(preview.take_profit)}\n"
            + f"Stop loss: {decimal_str(preview.params.sl_trigger)}\n"
            + liquidation_confirmation
            + f"Net risk: {display_decimal(preview.actual_risk)} USDT "
            + "(opening and stop-loss fees included; slippage excluded)\n"
            + "Conservative fee rate: "
            + display_decimal(
                preview.fee_rates.conservative_limit_cost_rate * 100,
                6,
            )
            + "%\n\n"
            + "Submit this order?"
        )
        if not messagebox.askyesno(
            "Confirm Live Entry",
            confirmation,
            icon="warning",
            parent=self.root,
        ):
            return

        revision = self.revision
        self.busy_operation = "submit"
        self._set_form_enabled(False)
        self.preview_button.configure(state="disabled")
        self.submit_button.configure(state="disabled")
        self.status.set(
            "Submitting the order to OKX live trading. Do not submit again..."
        )
        threading.Thread(
            target=self._submit_worker,
            args=(preview, revision),
            daemon=True,
        ).start()

    def _submit_worker(self, preview: OrderPreview, revision: int) -> None:
        try:
            result: object = submit_order(preview)
            event = "submit_ok"
        except Exception as exc:
            result = str(exc)
            event = "submit_error"
        self.result_queue.put((event, revision, result))

    def _poll_results(self) -> None:
        try:
            while True:
                event, revision, result = self.result_queue.get_nowait()
                if event.startswith("balance_"):
                    self._handle_balance_result(event, revision, result)
                else:
                    self._handle_result(event, revision, result)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_results)

    def _handle_result(
        self, event: str, revision: int, result: object
    ) -> None:
        operation = self.busy_operation
        self.busy_operation = None
        self._set_form_enabled(True)
        self.preview_button.configure(state="normal")

        if revision != self.revision:
            self.current_preview = None
            self.submit_button.configure(state="disabled")
            self.status.set(
                "Parameters changed during the request. Preview again."
            )
            return

        if event == "preview_ok":
            preview = result
            if not isinstance(preview, OrderPreview):
                raise TypeError("Invalid preview result type.")
            self.current_preview = preview
            self._set_preview_text(format_preview(preview))
            self.submit_button.configure(state="normal")
            if preview.liquidation_status == "beyond":
                self.status.set(
                    "Preview complete: CRITICAL - the stop loss is at or "
                    "beyond the estimated liquidation price."
                )
            elif preview.liquidation_status == "near":
                self.status.set(
                    "Preview complete: WARNING - the stop loss is close to "
                    "the estimated liquidation price."
                )
            else:
                self.status.set(
                    "Preview complete. Verify every parameter before "
                    "confirming the entry."
                )
            if (
                preview.liquidation_status in {"near", "beyond"}
                and preview.liquidation_price is not None
            ):
                messagebox.showwarning(
                    "Liquidation Risk Warning",
                    liquidation_warning_text(preview)
                    + "\n\n"
                    + "Estimated liquidation price: "
                    + decimal_str(preview.liquidation_price),
                    parent=self.root,
                )
            return

        if event == "submit_ok":
            submit_result = result
            if not isinstance(submit_result, SubmitResult):
                raise TypeError("Invalid order submission result type.")
            self.current_preview = None
            self.submit_button.configure(state="disabled")
            self.status.set(
                f"Order submitted successfully. Order ID: "
                f"{submit_result.order_id}"
            )
            messagebox.showinfo(
                "Order Submitted",
                "The order was submitted.\n"
                f"Order ID: {submit_result.order_id}\n"
                f"Account position mode: {submit_result.position_mode}",
                parent=self.root,
            )
            return

        self.submit_button.configure(
            state="normal" if self.current_preview is not None else "disabled"
        )
        action = "Preview" if operation == "preview" else "Order submission"
        self.status.set(f"{action} failed: {result}")
        messagebox.showerror(
            f"{action} Failed",
            str(result),
            parent=self.root,
        )


def main() -> int:
    if TK_IMPORT_ERROR is not None or tk is None:
        print(
            "Tkinter is unavailable in this Python installation. "
            "On macOS with Homebrew, run:\n"
            "  brew install python-tk@3.14"
        )
        return 1

    root = tk.Tk()
    apps: list[TradingApp] = []
    next_window_number = 1

    def close_window(window: Any, app: TradingApp) -> None:
        if app in apps:
            apps.remove(app)
        window.destroy()

    def open_window(window: Any = None) -> None:
        nonlocal next_window_number
        active_window = window if window is not None else tk.Toplevel(root)
        app = TradingApp(
            active_window,
            new_window_callback=open_window,
            window_number=next_window_number,
        )
        next_window_number += 1
        apps.append(app)
        active_window.protocol(
            "WM_DELETE_WINDOW",
            lambda: close_window(active_window, app),
        )

    open_window(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
