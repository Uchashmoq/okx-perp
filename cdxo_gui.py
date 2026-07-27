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
        raise RuntimeError(f"{action} 失败：{response}")

    for item in response.get("data") or []:
        if isinstance(item, dict) and item.get("sCode") not in (None, "", "0"):
            message = item.get("sMsg") or item.get("sCode")
            raise RuntimeError(f"{action} 失败：{message}")


def parse_decimal(label: str, raw_value: str) -> Decimal:
    value = raw_value.strip()
    if not value:
        raise ValueError(f"请填写“{label}”")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"“{label}”必须是数字") from exc
    if not result.is_finite():
        raise ValueError(f"“{label}”必须是有限数字")
    return result


def parse_trade_input(values: dict[str, str]) -> TradeInput:
    money = parse_decimal("资金", values["money"])
    max_lose = parse_decimal("最大亏损比例", values["max_lose"])
    bnf = parse_decimal("止盈倍数", values["bnf"])
    leverage_value = parse_decimal("杠杆倍数", values["lever"])
    entry_px = parse_decimal("入场限价", values["entry_px"])
    sl_trigger = parse_decimal("止损触发价", values["sl_trigger"])
    inst_id = values["inst_id"].strip().upper()

    if money <= 0:
        raise ValueError("资金必须大于 0")
    if not Decimal("0") < max_lose < Decimal("1"):
        raise ValueError("最大亏损比例必须大于 0 且小于 1，例如 0.02")
    if bnf <= 0:
        raise ValueError("止盈倍数必须大于 0")
    if leverage_value != leverage_value.to_integral_value():
        raise ValueError("杠杆倍数必须是整数")
    lever = int(leverage_value)
    if not 1 <= lever <= 125:
        raise ValueError("杠杆倍数必须在 1 到 125 之间")
    if not inst_id:
        raise ValueError("请填写“合约 ID”")
    if not inst_id.endswith("-USDT-SWAP"):
        raise ValueError(
            "当前工具只支持 USDT 正向永续合约，"
            "合约 ID 应以 -USDT-SWAP 结尾"
        )
    if entry_px <= 0 or sl_trigger <= 0:
        raise ValueError("入场限价和止损触发价必须大于 0")
    if entry_px == sl_trigger:
        raise ValueError("止损触发价不能等于入场限价")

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
    assert_ok(response, "读取合约规则")
    data = response.get("data") or []
    if not data:
        raise ValueError(f"未找到合约：{inst_id}")

    instrument = data[0]
    if instrument.get("state") != "live":
        raise ValueError(
            f"合约当前不可交易：{inst_id}（state={instrument.get('state')}）"
        )
    if instrument.get("ctType") != "linear":
        raise ValueError(
            f"当前只支持正向合约，{inst_id} 的 ctType={instrument.get('ctType')}"
        )

    try:
        contract_value = Decimal(instrument["ctVal"])
        contract_multiplier = Decimal(instrument.get("ctMult") or "1")
        lot_size = Decimal(instrument["lotSz"])
        min_size = Decimal(instrument["minSz"])
        tick_size = Decimal(instrument["tickSz"])
    except (InvalidOperation, KeyError) as exc:
        raise ValueError(f"合约规则数据不完整：{instrument}") from exc

    contract_base_size = contract_value * contract_multiplier
    if min(contract_base_size, lot_size, min_size, tick_size) <= 0:
        raise ValueError(f"合约规则包含无效数值：{instrument}")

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
    assert_ok(response, "读取维持保证金档位")
    data = response.get("data") or []
    if not data:
        raise ValueError("OKX 未返回维持保证金档位，无法估算强平价")

    for item in data:
        try:
            min_size = Decimal(item["minSz"])
            max_size = Decimal(item["maxSz"])
            maintenance_margin_rate = Decimal(item["mmr"])
            max_leverage = Decimal(item["maxLever"])
        except (InvalidOperation, KeyError) as exc:
            raise ValueError(f"维持保证金档位数据不完整：{item}") from exc

        values = (
            min_size,
            max_size,
            maintenance_margin_rate,
            max_leverage,
        )
        if any(not value.is_finite() for value in values):
            raise ValueError(f"维持保证金档位包含非有限数值：{item}")
        if (
            min_size < 0
            or max_size <= 0
            or maintenance_margin_rate < 0
            or max_leverage <= 0
        ):
            raise ValueError(f"维持保证金档位包含无效数值：{item}")

        if min_size <= order_size <= max_size:
            return PositionTier(
                tier=str(item.get("tier") or "?"),
                min_size=min_size,
                max_size=max_size,
                maintenance_margin_rate=maintenance_margin_rate,
                max_leverage=max_leverage,
            )

    raise ValueError(
        f"下单数量 {decimal_str(order_size)} 超出 OKX 返回的仓位档位范围"
    )


def trading_fee_rates_from_response(
    response: Any, fee_group_id: str
) -> TradingFeeRates:
    assert_ok(response, "读取账户手续费率")
    data = response.get("data") or []
    if not data:
        raise ValueError("OKX 未返回账户手续费率")

    fee_data = data[0]
    groups = fee_data.get("feeGroup") or []
    if groups:
        if not all(isinstance(group, dict) for group in groups):
            raise ValueError("OKX 手续费分组数据格式无效")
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
                    "OKX 未返回当前合约对应的手续费分组 "
                    f"{fee_group_id}（已返回：{returned_group_ids}）"
                )
        elif len(groups) == 1:
            selected_group = groups[0]
        else:
            raise ValueError(
                "合约规则未提供手续费分组 ID，"
                "无法从 OKX 返回的多个手续费分组中安全选择"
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
        # OKX API：负数表示收取佣金，正数表示返佣。
        maker_cost_rate = -Decimal(str(maker_raw))
        taker_cost_rate = -Decimal(str(taker_raw))
    except InvalidOperation as exc:
        raise ValueError(
            f"OKX 手续费率无效：maker={maker_raw}, taker={taker_raw}"
        ) from exc

    for name, rate in (
        ("maker", maker_cost_rate),
        ("taker", taker_cost_rate),
    ):
        if not rate.is_finite() or abs(rate) >= Decimal("0.1"):
            raise ValueError(f"OKX {name} 手续费率异常：{rate}")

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
            f"入场限价必须是价格步长 {decimal_str(instrument.tick_size)} 的整数倍"
        )
    if params.sl_trigger % instrument.tick_size != 0:
        raise ValueError(
            f"止损触发价必须是价格步长 {decimal_str(instrument.tick_size)} 的整数倍"
        )

    is_long = params.sl_trigger < params.entry_px
    direction_sign = Decimal("1") if is_long else Decimal("-1")
    direction = "开多" if is_long else "开空"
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
        raise ValueError("含手续费的单位止损风险必须大于 0")

    # 净止盈 = bnf × 净止损：
    # d*(tp-entry) - entry*f_open - tp*f_tp
    #   = bnf*(abs(entry-stop) + entry*f_open + stop*f_sl)
    denominator = direction_sign - take_profit_fee_rate
    if denominator == 0:
        raise ValueError("止盈手续费率导致止盈公式分母为 0")
    raw_take_profit = (
        direction_sign * params.entry_px
        + params.entry_px * opening_fee_rate
        + params.bnf * net_stop_loss_per_base
    ) / denominator

    # 为确保扣费后的盈亏比不低于 bnf，多单向上、空单向下取整。
    take_profit_rounding = ROUND_UP if is_long else ROUND_DOWN
    take_profit = (
        raw_take_profit / instrument.tick_size
    ).to_integral_value(rounding=take_profit_rounding) * instrument.tick_size
    if take_profit <= 0:
        raise ValueError("计算出的止盈价小于等于 0，请降低止盈倍数")
    if (is_long and take_profit <= params.entry_px) or (
        not is_long and take_profit >= params.entry_px
    ):
        raise ValueError("止盈价按价格步长取整后等于入场价，请提高止盈倍数")

    raw_size = risk_budget / (
        instrument.contract_base_size * net_stop_loss_per_base
    )
    order_size = (
        raw_size / instrument.lot_size
    ).to_integral_value(rounding=ROUND_DOWN) * instrument.lot_size
    if order_size < instrument.min_size:
        raise ValueError(
            "计算出的下单数量 "
            f"{decimal_str(order_size)} 小于最小下单数量 "
            f"{decimal_str(instrument.min_size)}；请提高资金/风险比例"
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
            f"本次仓位属于档位 {position_tier.tier}，"
            f"最大杠杆为 {decimal_str(position_tier.max_leverage)}；"
            f"当前填写了 {params.lever} 倍"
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
            raise ValueError("维持保证金率过高，无法估算多单强平价")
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
            f"{ENV_PATH.name} 缺少 OKX 凭证：{', '.join(missing)}"
        )
    return credentials


def usdt_balance_from_response(response: Any) -> AccountBalance:
    assert_ok(response, "读取 USDT 账户余额")
    account_data = response.get("data") or []
    if not account_data:
        raise RuntimeError("读取 USDT 账户余额失败：返回数据为空")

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
                f"OKX 返回的 USDT {field} 不是有效数字：{raw_value}"
            ) from exc
        if not amount.is_finite() or amount < 0:
            raise RuntimeError(
                f"OKX 返回的 USDT {field} 无效：{raw_value}"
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
        assert_ok(config_response, "读取账户配置")
        config_data = config_response.get("data") or []
        if not config_data:
            raise RuntimeError("读取账户配置失败：返回数据为空")
        position_mode = config_data[0].get("posMode")
        if position_mode == "long_short_mode":
            order_position_side = preview.position_side
            leverage_position_side = preview.position_side
        elif position_mode == "net_mode":
            order_position_side = "net"
            leverage_position_side = ""
        else:
            raise RuntimeError(f"不支持的账户持仓模式：{position_mode}")

        leverage_response = account_api.set_leverage(
            instId=preview.params.inst_id,
            lever=str(preview.params.lever),
            mgnMode=MARGIN_MODE,
            posSide=leverage_position_side,
        )
        assert_ok(leverage_response, "设置杠杆")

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
        assert_ok(order_response, "提交开仓订单")
        order_data = order_response.get("data") or []
        order_id = order_data[0].get("ordId") if order_data else None
        if not order_id:
            raise RuntimeError(f"提交成功但未返回订单 ID：{order_response}")
        return SubmitResult(order_id=order_id, position_mode=position_mode)
    finally:
        account_api.close()
        trade_api.close()


def liquidation_warning_text(preview: OrderPreview) -> str:
    if preview.liquidation_price is None:
        return "⚠️ 无法估算强平价，请勿仅依赖本工具判断强平风险。"

    price_gap = abs(
        preview.params.sl_trigger - preview.liquidation_price
    )
    gap_ratio = price_gap / preview.params.entry_px * Decimal("100")
    if preview.liquidation_status == "beyond":
        return (
            "🚨 严重警告：止损价已经到达或越过预估强平价，"
            "行情可能先触发强平，再到达止损价。"
        )
    if preview.liquidation_status == "near":
        proximity = (
            preview.liquidation_proximity_ratio or Decimal("0")
        ) * Decimal("100")
        return (
            "⚠️ 强平接近警告：止损价与预估强平价仅相差 "
            f"{display_decimal(price_gap)}"
            f"（入场价的 {display_decimal(gap_ratio)}%；"
            f"安全间隔占入场至强平距离的 "
            f"{display_decimal(proximity)}%）。"
        )
    return (
        "强平检查：止损价位于预估强平价的安全一侧，"
        f"二者相差 {display_decimal(price_gap)}"
        f"（入场价的 {display_decimal(gap_ratio)}%）。"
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
        liquidation_price_line = "预估强平价：不可用"
        tier_line = "维持保证金档位：不可用"
    else:
        liquidation_price_line = (
            "预估强平价（标记价）："
            f"{decimal_str(preview.liquidation_price)}"
        )
        tier_line = (
            f"维持保证金档位：{preview.position_tier}；"
            "MMR："
            f"{display_decimal((preview.maintenance_margin_rate or Decimal('0')) * 100)}%；"
            f"档位最大杠杆：{decimal_str(preview.tier_max_leverage or Decimal('0'))}"
        )
    lines = [
        "环境：实盘（仅实盘）",
        f"方向：{preview.direction}",
        f"合约：{params.inst_id}",
        f"入场限价：{decimal_str(params.entry_px)}",
        (
            f"止损触发价：{decimal_str(params.sl_trigger)}"
            "（OKX 默认最新价触发，触发后市价止损）"
        ),
        f"止盈限价：{decimal_str(preview.take_profit)}",
        liquidation_price_line,
        liquidation_warning_text(preview),
        tier_line,
        (
            f"账户手续费档位：{preview.fee_rates.level or '未知'}；"
            f"分组：{preview.fee_rates.group_id or '未知'}"
        ),
        (
            "手续费成本率："
            f"maker {display_decimal(preview.fee_rates.maker_cost_rate * 100, 6)}%；"
            f"taker {display_decimal(preview.fee_rates.taker_cost_rate * 100, 6)}%；"
            "开仓/止盈按较高者，止损按 taker"
        ),
        f"下单数量：{decimal_str(preview.order_size)} 张",
        f"名义价值：{display_decimal(preview.notional)} USDT",
        f"预估保证金：{display_decimal(preview.estimated_margin)} USDT",
        (
            "预估开仓占用（保证金 + 开仓手续费）："
            f"{display_decimal(preview.estimated_margin + max(Decimal('0'), preview.opening_fee))} "
            "USDT"
        ),
        f"风险预算：{display_decimal(preview.risk_budget)} USDT",
        f"预计开仓手续费：{display_decimal(preview.opening_fee)} USDT",
        f"预计止盈平仓手续费：{display_decimal(preview.take_profit_fee)} USDT",
        f"预计止损市价手续费：{display_decimal(preview.stop_loss_fee)} USDT",
        f"取整后净风险（含手续费）：{display_decimal(preview.actual_risk)} USDT",
        f"取整后净盈亏比（含手续费）：{display_decimal(actual_ratio)}",
        f"止损距离：{display_decimal(preview.stop_distance_ratio * 100)}%",
        f"止损距离 × 杠杆：{display_decimal(leveraged_stop_move * 100)}%",
        (
            "提醒：预估保证金与开仓手续费合计高于填写的资金，"
            "订单可能因余额不足而失败。"
            if preview.margin_warning
            else "检查通过：预估保证金与开仓手续费合计未超过填写的资金。"
        ),
        "风险和止盈已包含交易手续费，但不包含止损滑点与资金费。",
        (
            "强平价假设当前没有同方向逐仓持仓、没有追加保证金，"
            "并使用账户 taker 手续费率；实际强平以 OKX "
            "标记价格和账户显示为准。"
        ),
        "附带止盈止损将在主限价单完全成交后生效。",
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
        ("money", "资金（USDT 权益）"),
        ("max_lose", "最大亏损比例"),
        ("bnf", "止盈倍数"),
        ("lever", "杠杆倍数"),
        ("inst_id", "合约 ID"),
        ("entry_px", "入场限价"),
        ("sl_trigger", "止损触发价"),
    )

    def __init__(
        self,
        root: Any,
        new_window_callback: Any,
        window_number: int,
    ) -> None:
        self.root = root
        self.new_window_callback = new_window_callback
        self.root.title(f"OKX 轻量开仓工具 #{window_number}")
        self.root.geometry("640x700")
        self.root.minsize(580, 650)

        self.values = {
            name: tk.StringVar(value=value)
            for name, value in self.DEFAULTS.items()
        }
        self.status = tk.StringVar(value="正在读取 OKX 实盘账户 USDT 权益……")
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
            text="OKX 永续合约开仓",
            font=("", 17, "bold"),
        )
        title.grid(row=0, column=0, sticky="w")

        ttk.Button(
            header,
            text="新建交易窗口",
            command=self.new_window_callback,
        ).grid(row=0, column=1, sticky="e", padx=(12, 0))

        form = ttk.LabelFrame(outer, text="交易参数", padding=12)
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
                    text="刷新",
                    width=7,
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

        ttk.Label(
            form,
            text="⚠ 仅实盘：预览后点击“确认开仓”会发送真实订单",
            foreground="#b00020",
            font=("", 11, "bold"),
        ).grid(
            row=len(self.FIELD_LABELS),
            column=0,
            columnspan=3,
            sticky="w",
            pady=(10, 2),
        )

        ttk.Label(
            form,
            text=(
                "资金自动读取 USDT 币种权益；默认风险 0.02、"
                "止盈倍数 1.5、BTC-USDT-SWAP。方向由止损价自动判断。"
            ),
            foreground="#666666",
        ).grid(
            row=len(self.FIELD_LABELS) + 1,
            column=0,
            columnspan=3,
            sticky="w",
            pady=(4, 0),
        )

        buttons = ttk.Frame(outer)
        buttons.grid(row=2, column=0, sticky="ew", pady=12)
        buttons.columnconfigure((0, 1), weight=1)

        self.preview_button = ttk.Button(
            buttons,
            text="读取规则并预览",
            command=self._start_preview,
        )
        self.preview_button.grid(row=0, column=0, sticky="ew", padx=(0, 6))

        self.submit_button = ttk.Button(
            buttons,
            text="确认开仓",
            command=self._confirm_submit,
            state="disabled",
        )
        self.submit_button.grid(row=0, column=1, sticky="ew", padx=(6, 0))

        preview_frame = ttk.LabelFrame(outer, text="订单预览", padding=8)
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
            wraplength=590,
        )
        status_label.grid(row=4, column=0, sticky="ew", pady=(10, 0))

        ttk.Label(
            outer,
            text=f"API 凭证读取自：{ENV_PATH}",
            foreground="#666666",
        ).grid(row=5, column=0, sticky="w", pady=(6, 0))

    def _open_new_window(self, _event: object = None) -> str:
        self.new_window_callback()
        return "break"

    def _on_input_changed(self, *_args: object) -> None:
        self.revision += 1
        if self.current_preview is not None:
            self.current_preview = None
            self.submit_button.configure(state="disabled")
            self.status.set("参数已更改，请重新读取规则并预览")

    def _start_balance_fetch(self) -> None:
        self.balance_request_id += 1
        request_id = self.balance_request_id
        expected_money = self.values["money"].get()
        self.balance_pending = True
        self.balance_button.configure(state="disabled")
        if self.busy_operation is None:
            self.status.set("正在读取 OKX 实盘 USDT 权益……")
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
                    f"读取实盘 USDT 权益失败：{result}。"
                    "请确认实盘 API 凭证有效，或手动填写资金。"
                )
            return

        balance, expected_money = result
        if not isinstance(balance, AccountBalance):
            raise TypeError("账户余额结果类型错误")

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
                    "OKX 实盘 USDT 权益已更新为 "
                    f"{balance_text}，请重新读取规则并预览。"
                )
            else:
                self.status.set(
                    "已读取 OKX 实盘 USDT 权益："
                    f"{balance_text}（字段 {balance.source_field}）。"
                    "可继续填写参数并预览。"
                )
        elif self.busy_operation is None:
            self.status.set(
                "USDT 权益读取完成，但资金已被手动修改，因此未覆盖。"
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
            messagebox.showerror("参数错误", str(exc), parent=self.root)
            return

        revision = self.revision
        self.busy_operation = "preview"
        self.preview_button.configure(state="disabled")
        self.submit_button.configure(state="disabled")
        self.status.set("正在从 OKX 读取合约规则并计算仓位……")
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
            f"预估强平价：{decimal_str(preview.liquidation_price)}\n"
            if preview.liquidation_price is not None
            else "预估强平价：不可用\n"
        )
        if preview.liquidation_status in {"near", "beyond"}:
            liquidation_confirmation += (
                liquidation_warning_text(preview) + "\n"
            )
        confirmation = (
            "这会向 OKX 实盘发送真实订单，可能造成真实资金损失。\n\n"
            + "环境：实盘（仅实盘）\n"
            + f"方向：{preview.direction}\n"
            + f"合约：{preview.params.inst_id}\n"
            + f"价格：{decimal_str(preview.params.entry_px)}\n"
            + f"数量：{decimal_str(preview.order_size)} 张\n"
            + f"止盈：{decimal_str(preview.take_profit)}\n"
            + f"止损：{decimal_str(preview.params.sl_trigger)}\n"
            + liquidation_confirmation
            + f"净风险：{display_decimal(preview.actual_risk)} USDT"
            + "（含开仓和止损手续费，不含滑点）\n"
            + "保守手续费率："
            + display_decimal(
                preview.fee_rates.conservative_limit_cost_rate * 100,
                6,
            )
            + "%\n\n"
            + "确认提交吗？"
        )
        if not messagebox.askyesno(
            "确认实盘开仓",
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
        self.status.set("正在向 OKX 实盘提交订单，请勿重复操作……")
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
            self.status.set("参数在请求期间发生变化，请重新预览")
            return

        if event == "preview_ok":
            preview = result
            if not isinstance(preview, OrderPreview):
                raise TypeError("预览结果类型错误")
            self.current_preview = preview
            self._set_preview_text(format_preview(preview))
            self.submit_button.configure(state="normal")
            if preview.liquidation_status == "beyond":
                self.status.set(
                    "预览完成：严重警告，止损已到达或越过预估强平价。"
                )
            elif preview.liquidation_status == "near":
                self.status.set(
                    "预览完成：警告，止损接近预估强平价。"
                )
            else:
                self.status.set("预览完成。请核对所有参数后再确认开仓。")
            if (
                preview.liquidation_status in {"near", "beyond"}
                and preview.liquidation_price is not None
            ):
                messagebox.showwarning(
                    "强平风险警告",
                    liquidation_warning_text(preview)
                    + "\n\n"
                    + "预估强平价："
                    + decimal_str(preview.liquidation_price),
                    parent=self.root,
                )
            return

        if event == "submit_ok":
            submit_result = result
            if not isinstance(submit_result, SubmitResult):
                raise TypeError("下单结果类型错误")
            self.current_preview = None
            self.submit_button.configure(state="disabled")
            self.status.set(f"订单提交成功，订单 ID：{submit_result.order_id}")
            messagebox.showinfo(
                "提交成功",
                "订单已提交。\n"
                f"订单 ID：{submit_result.order_id}\n"
                f"账户持仓模式：{submit_result.position_mode}",
                parent=self.root,
            )
            return

        self.submit_button.configure(
            state="normal" if self.current_preview is not None else "disabled"
        )
        action = "预览" if operation == "preview" else "提交订单"
        self.status.set(f"{action}失败：{result}")
        messagebox.showerror(
            f"{action}失败",
            str(result),
            parent=self.root,
        )


def main() -> int:
    if TK_IMPORT_ERROR is not None or tk is None:
        print(
            "当前 Python 缺少 Tkinter。macOS/Homebrew 可执行：\n"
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
