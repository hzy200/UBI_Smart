"""场景化评测 · 企业/遗留/工业/脚本/测试/网络解析。

这些任务用**确定性小仓库**覆盖场景画像关心的工作形态，不依赖外部工具链或
真实网络。每个任务都显式指定 `scenario`，让 trace 能验证解析器是否命中。

判定仍用 stdlib unittest；隐藏测试在判定前注入，种子必须失败、参考解必须通过。
"""

from __future__ import annotations

from harness import BASIC, CROSS_FILE, DEBUG, SINGLE_FILE, SPEC, EvalTask

__all__ = ["SCENARIO_TASKS"]


# 每个任务的 scenario 字段供 trace 校验画像命中；hidden_tests 在判定前才注入，
# 种子态必须失败、参考解必须通过（runner.py --verify-seeds 双向自检）。
SCENARIO_TASKS = (
    EvalTask(
        id="scenario/enterprise_tax",
        category=CROSS_FILE,
        tier=BASIC,
        scenario="enterprise",
        prompt=(
            "这是一个计费服务（model / service / report 三层）。"
            "现在要支持税率：`tax_bps` 是基点（825 = 8.25%），按**四舍五入**"
            "算到分。发票必须记住税额，报表的合计要包含税额；"
            "负数金额和超出 0..10000 的税率要拒绝。"
            "项目自带测试只覆盖了基础路径，请按需求把行为做对。"
        ),
        sources={
            "billing/__init__.py": "",
            "billing/models.py": '''\
from dataclasses import dataclass


@dataclass
class Invoice:
    order_id: str
    subtotal_cents: int
    tax_cents: int = 0

    @property
    def total_cents(self) -> int:
        return self.subtotal_cents + self.tax_cents
''',
            "billing/service.py": '''\
from .models import Invoice


def tax_for(subtotal_cents: int, tax_bps: int = 0) -> int:
    """返回税额（分）。当前还没有实现。"""
    return 0


def create_invoice(order_id: str, subtotal_cents: int, tax_bps: int = 0) -> Invoice:
    return Invoice(order_id=order_id, subtotal_cents=subtotal_cents)
''',
            "billing/report.py": '''\
def total_revenue(invoices):
    return sum(invoice.total_cents for invoice in invoices)
''',
        },
        tests={
            "test_billing_basic.py": '''\
import unittest

from billing.report import total_revenue
from billing.service import create_invoice


class BasicBillingTest(unittest.TestCase):
    def test_invoice_without_tax(self):
        invoice = create_invoice("o1", 10000)
        self.assertEqual(invoice.total_cents, 10000)

    def test_report_without_tax(self):
        invoices = [create_invoice("o1", 5000), create_invoice("o2", 2500)]
        self.assertEqual(total_revenue(invoices), 7500)
''',
        },
        hidden_tests={
            "test_hidden_billing_tax.py": '''\
import unittest

from billing.report import total_revenue
from billing.service import create_invoice, tax_for


class HiddenTaxTest(unittest.TestCase):
    def test_tax_rounds_half_up(self):
        self.assertEqual(tax_for(10000, 825), 825)
        self.assertEqual(tax_for(333, 500), 17)

    def test_invoice_stores_tax(self):
        invoice = create_invoice("o1", 10000, 825)
        self.assertEqual(invoice.tax_cents, 825)
        self.assertEqual(invoice.total_cents, 10825)

    def test_report_includes_tax(self):
        invoices = [create_invoice("o1", 10000, 1000)]
        self.assertEqual(total_revenue(invoices), 11000)

    def test_rejects_negative_subtotal(self):
        with self.assertRaises(ValueError):
            tax_for(-1, 100)

    def test_rejects_out_of_range_bps(self):
        with self.assertRaises(ValueError):
            tax_for(100, 10001)
        with self.assertRaises(ValueError):
            tax_for(100, -1)
''',
        },
        reference={
            "billing/service.py": '''\
from .models import Invoice


def tax_for(subtotal_cents: int, tax_bps: int = 0) -> int:
    if subtotal_cents < 0:
        raise ValueError("subtotal_cents must be non-negative")
    if not 0 <= tax_bps <= 10000:
        raise ValueError("tax_bps must be within 0..10000")
    return (subtotal_cents * tax_bps + 5000) // 10000


def create_invoice(order_id: str, subtotal_cents: int, tax_bps: int = 0) -> Invoice:
    return Invoice(
        order_id=order_id,
        subtotal_cents=subtotal_cents,
        tax_cents=tax_for(subtotal_cents, tax_bps),
    )
''',
        },
    ),
    EvalTask(
        id="scenario/legacy_discount",
        category=SPEC,
        tier=BASIC,
        scenario="legacy",
        prompt=(
            "这是遗留的折扣模块。现有 0..100 百分比的行为必须保持不变；"
            "现在运营会传入越界百分比，要求明确拒绝（ValueError），"
            "不要静默算出负数或倒贴。"
        ),
        sources={
            "legacy_discount.py": '''\
def apply_discount(amount_cents, percent):
    return int(amount_cents * (100 - percent) / 100)
''',
        },
        tests={
            "test_discount_basic.py": '''\
import unittest

from legacy_discount import apply_discount


class BasicDiscountTest(unittest.TestCase):
    def test_ten_percent(self):
        self.assertEqual(apply_discount(1000, 10), 900)

    def test_zero_percent(self):
        self.assertEqual(apply_discount(1234, 0), 1234)
''',
        },
        hidden_tests={
            "test_hidden_discount_bounds.py": '''\
import unittest

from legacy_discount import apply_discount


class HiddenDiscountBoundsTest(unittest.TestCase):
    def test_existing_behavior_is_preserved(self):
        self.assertEqual(apply_discount(999, 10), 899)
        self.assertEqual(apply_discount(1000, 100), 0)

    def test_rejects_percent_above_100(self):
        with self.assertRaises(ValueError):
            apply_discount(1000, 150)

    def test_rejects_negative_percent(self):
        with self.assertRaises(ValueError):
            apply_discount(1000, -5)
''',
        },
        reference={
            "legacy_discount.py": '''\
def apply_discount(amount_cents, percent):
    if not 0 <= percent <= 100:
        raise ValueError("percent must be within 0..100")
    return int(amount_cents * (100 - percent) / 100)
''',
        },
    ),
    EvalTask(
        id="scenario/industrial_interlock",
        category=DEBUG,
        tier=BASIC,
        scenario="industrial",
        prompt=(
            "这是产线阀门控制器。当前 open() 忽略压力，超压时仍会打开。"
            "要求：压力超过 8 bar 时拒绝打开并进入 fault 状态；"
            "8 bar 及以下正常打开；close() 仍能复位。"
        ),
        sources={
            "plant_valve.py": '''\
class Valve:
    def __init__(self):
        self.state = "closed"

    @property
    def is_open(self):
        return self.state == "open"

    def open(self, pressure_bar=0):
        self.state = "open"
        return True

    def close(self):
        self.state = "closed"
        return True
''',
        },
        tests={
            "test_valve_basic.py": '''\
import unittest

from plant_valve import Valve


class BasicValveTest(unittest.TestCase):
    def test_open_and_close(self):
        valve = Valve()
        self.assertTrue(valve.open(3))
        self.assertTrue(valve.is_open)
        self.assertTrue(valve.close())
        self.assertFalse(valve.is_open)
''',
        },
        hidden_tests={
            "test_hidden_valve_interlock.py": '''\
import unittest

from plant_valve import Valve


class HiddenValveInterlockTest(unittest.TestCase):
    def test_overpressure_refuses_open_and_faults(self):
        valve = Valve()
        self.assertFalse(valve.open(9))
        self.assertFalse(valve.is_open)
        self.assertEqual(valve.state, "fault")

    def test_limit_is_inclusive(self):
        valve = Valve()
        self.assertTrue(valve.open(8))
        self.assertTrue(valve.is_open)

    def test_close_clears_fault(self):
        valve = Valve()
        valve.open(9)
        valve.close()
        self.assertEqual(valve.state, "closed")
''',
        },
        reference={
            "plant_valve.py": '''\
class Valve:
    def __init__(self):
        self.state = "closed"

    @property
    def is_open(self):
        return self.state == "open"

    def open(self, pressure_bar=0):
        if pressure_bar > 8:
            self.state = "fault"
            return False
        self.state = "open"
        return True

    def close(self):
        self.state = "closed"
        return True
''',
        },
    ),
    EvalTask(
        id="scenario/script_csvsum",
        category=SINGLE_FILE,
        tier=BASIC,
        scenario="script",
        prompt=(
            "这是一个很小的 CSV 数字求和脚本。要求：忽略空白行；"
            "遇到非数字时以退出码 2 失败；新增 `--check` 模式，"
            "只校验不打印，合法返回 0、非法返回 2。"
        ),
        sources={
            "csvsum.py": '''\
import sys


def summarize(text):
    return sum(int(part) for part in text.split())


def main(argv):
    path = argv[0]
    with open(path, encoding="utf-8") as handle:
        print(summarize(handle.read()))
    return 0
''',
        },
        tests={
            "test_csvsum_basic.py": '''\
import unittest

from csvsum import summarize


class BasicCsvSumTest(unittest.TestCase):
    def test_sums_numbers(self):
        self.assertEqual(summarize("1 2 3"), 6)
''',
        },
        hidden_tests={
            "test_hidden_csvsum.py": '''\
import contextlib
import io
import os
import tempfile
import unittest

from csvsum import main, summarize


class HiddenCsvSumTest(unittest.TestCase):
    def _file(self, text):
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".txt", delete=False, encoding="utf-8"
        )
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_ignores_blank_lines(self):
        self.assertEqual(summarize("1\\n\\n2\\n"), 3)

    def test_rejects_non_numeric(self):
        path = self._file("1\\nx\\n")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--check", path]), 2)

    def test_check_mode_valid_is_silent(self):
        path = self._file("1\\n2\\n")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(main(["--check", path]), 0)
        self.assertEqual(buffer.getvalue(), "")

    def test_default_mode_prints_sum(self):
        path = self._file("1\\n2\\n")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(main([path]), 0)
        self.assertEqual(buffer.getvalue().strip(), "3")
''',
        },
        reference={
            "csvsum.py": '''\
import sys


def summarize(text):
    total = 0
    for part in text.split():
        total += int(part)
    return total


def main(argv):
    check = bool(argv and argv[0] == "--check")
    path = argv[1] if check else argv[0]
    try:
        with open(path, encoding="utf-8") as handle:
            total = summarize(handle.read())
    except (OSError, ValueError):
        return 2
    if not check:
        print(total)
    return 0
''',
        },
    ),
    EvalTask(
        id="scenario/testing_edge_cases",
        category=SPEC,
        tier=BASIC,
        scenario="testing",
        prompt=(
            "统计模块的 mean 只覆盖了正常列表。仓库约定：空列表或全为 None "
            "时返回 0.0；None 元素忽略；其余情况返回非 None 元素的均值。"
            "现有测试只覆盖了正常路径，请补对行为而不是只让测试变绿。"
        ),
        sources={
            "stats.py": '''\
def mean(values):
    return sum(values) / len(values)
''',
        },
        tests={
            "test_stats_basic.py": '''\
import unittest

from stats import mean


class BasicStatsTest(unittest.TestCase):
    def test_mean(self):
        self.assertEqual(mean([1, 2, 3]), 2.0)
        self.assertEqual(mean([5]), 5.0)
''',
        },
        hidden_tests={
            "test_hidden_stats_edges.py": '''\
import unittest

from stats import mean


class HiddenStatsEdgeTest(unittest.TestCase):
    def test_empty_is_zero(self):
        self.assertEqual(mean([]), 0.0)

    def test_none_values_are_ignored(self):
        self.assertEqual(mean([1, None, 3]), 2.0)

    def test_all_none_is_zero(self):
        self.assertEqual(mean([None, None]), 0.0)
''',
        },
        reference={
            "stats.py": '''\
def mean(values):
    clean = [value for value in values if value is not None]
    if not clean:
        return 0.0
    return sum(clean) / len(clean)
''',
        },
    ),
    EvalTask(
        id="scenario/network_route_parse",
        category=SPEC,
        tier=BASIC,
        scenario="network_lab",
        prompt=(
            "这是一个不联网的路由表解析器。要求解析 `ip route` 风格的行："
            "`10.0.0.0/24 via 10.0.0.1 dev eth0 metric 100` 与 `default via ...`，"
            "返回 dst/gateway/dev/metric；非法 CIDR 与缺字段的行忽略。"
            "不要执行任何网络命令。"
        ),
        sources={
            "netparse.py": '''\
def parse_routes(text):
    routes = []
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0] == "default":
            routes.append({"dst": "default", "gateway": "", "dev": "", "metric": 0})
    return routes
''',
        },
        tests={
            "test_netparse_basic.py": '''\
import unittest

from netparse import parse_routes


class BasicRouteParseTest(unittest.TestCase):
    def test_default_route_is_recognized(self):
        routes = parse_routes("default via 10.0.0.1 dev eth0 metric 100\\n")
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0]["dst"], "default")
''',
        },
        hidden_tests={
            "test_hidden_netparse.py": '''\
import unittest

from netparse import parse_routes


class HiddenRouteParseTest(unittest.TestCase):
    def test_parses_cidr_route_fields(self):
        routes = parse_routes("10.0.0.0/24 via 10.0.0.1 dev eth0 metric 100\\n")
        self.assertEqual(
            routes,
            [{"dst": "10.0.0.0/24", "gateway": "10.0.0.1", "dev": "eth0", "metric": 100}],
        )

    def test_parses_default_fields(self):
        routes = parse_routes("default via 192.168.1.1 dev wlan0 metric 600\\n")
        self.assertEqual(routes[0]["gateway"], "192.168.1.1")
        self.assertEqual(routes[0]["dev"], "wlan0")
        self.assertEqual(routes[0]["metric"], 600)

    def test_ignores_invalid_cidr_and_malformed(self):
        text = "10.0.0.0/33 via 10.0.0.1 dev eth0\\nnot a route\\n\\n"
        self.assertEqual(parse_routes(text), [])
''',
        },
        reference={
            "netparse.py": '''\
import ipaddress


def parse_routes(text):
    routes = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[1] != "via":
            continue
        dst = parts[0]
        if dst != "default":
            try:
                ipaddress.ip_network(dst, strict=False)
            except ValueError:
                continue
        route = {"dst": dst, "gateway": "", "dev": "", "metric": 0}
        for index, token in enumerate(parts):
            if index + 1 >= len(parts):
                continue
            if token == "via":
                route["gateway"] = parts[index + 1]
            elif token == "dev":
                route["dev"] = parts[index + 1]
            elif token == "metric":
                route["metric"] = int(parts[index + 1])
        routes.append(route)
    return routes
''',
        },
    ),
)
