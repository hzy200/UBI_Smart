"""成本货币换算。

上游 provider 的价格与运行时用量始终按 USD 记账；人民币只用于配置、额度
与展示。汇率由 `AGENT_USD_TO_CNY` 固定配置，不依赖网络行情，保证配额判断
可复现。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

SUPPORTED_CURRENCIES = {"CNY", "USD"}
_MONEY_QUANT = Decimal("0.0001")


def _decimal(value: Any) -> Decimal:
    """把任意值转成 Decimal；空值/非法值回退为 0，避免上游脏数据中断换算。"""
    try:
        return Decimal(str(value or 0))
    except (InvalidOperation, ValueError):
        return Decimal("0")


@dataclass(frozen=True)
class CurrencyConfig:
    """成本货币配置：持有展示货币与固定 USD→CNY 汇率。

    不可变（frozen），可安全在多个 run 间共享；所有金额换算都以属性
    `rate` 为准，USD 时汇率为 1。
    """

    code: str = "CNY"
    usd_to_cny: Decimal = Decimal("7.2")

    @classmethod
    def from_settings(cls, settings: Any) -> CurrencyConfig:
        """从配置对象读取货币与汇率。

        参数 `settings` 需提供 `cost_currency` 与 `usd_to_cny` 属性。
        未知货币或非正汇率抛 `ValueError`（配置错误应尽早暴露）。
        """
        code = str(getattr(settings, "cost_currency", "CNY") or "CNY").upper()
        if code not in SUPPORTED_CURRENCIES:
            raise ValueError(f"不支持的成本货币：{code}")
        rate = _decimal(getattr(settings, "usd_to_cny", 7.2))
        if rate <= 0:
            raise ValueError("AGENT_USD_TO_CNY 必须大于 0")
        return cls(code=code, usd_to_cny=rate)

    @property
    def symbol(self) -> str:
        """展示用货币符号：人民币 ¥，美元 $。"""
        return "¥" if self.code == "CNY" else "$"

    @property
    def rate(self) -> Decimal:
        """USD 折算到当前展示货币的系数；USD 本身为 1。"""
        return Decimal("1") if self.code == "USD" else self.usd_to_cny

    def from_usd(self, value: Any) -> Decimal:
        """把 USD 金额换算为展示货币，按 0.0001 四舍五入。"""
        return (_decimal(value) * self.rate).quantize(
            _MONEY_QUANT, rounding=ROUND_HALF_UP
        )

    def to_usd(self, value: Any) -> Decimal:
        """把展示货币金额换算回 USD，保留 7 位小数以减少反算误差。"""
        return (_decimal(value) / self.rate).quantize(
            Decimal("0.0000001"), rounding=ROUND_HALF_UP
        )

    def format(self, value: Any, *, decimals: int = 4) -> str:
        """把 USD 金额格式化为带货币符号的展示字符串。

        `value` 按 USD 记账；`decimals` 控制展示小数位。
        """
        amount = self.from_usd(value)
        text = f"{amount:.{decimals}f}"
        return f"{self.symbol}{text}"

    def as_dict(self) -> dict[str, Any]:
        """导出给前端/契约的字典；浮点汇率用于 JSON 序列化。"""
        return {
            "currency": self.code,
            "usdToCny": float(self.usd_to_cny),
        }
