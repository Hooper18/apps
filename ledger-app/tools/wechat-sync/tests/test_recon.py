"""每日对账：「微信支付」的「昨日记账日报」和自动记上的比，少了的记一笔「微信对账差额」（待确认）。"""

import unittest
from datetime import datetime, timedelta, timezone

from tests import samples
from wxpay_sync.parse import parse_daily_report
from wxpay_sync.recon import describe, recon_item, reconcile_day

TZ8 = timezone(timedelta(hours=8))


def ts(day, hour=12, minute=0):
    return int(datetime(2026, 12, day, hour, minute, tzinfo=TZ8).timestamp())


def report(day="2026-12-09", total="72.69", count=3):
    return {"kind": "report", "date": day, "total": total, "count": count}


def item(amount, day="2026-12-09", type_="expense", kind=None):
    out = {"external_id": f"x{amount}{type_}", "type": type_, "amount": amount, "date": day}
    if kind:
        out["kind"] = kind
    return out


class ParseDailyReportTest(unittest.TestCase):
    def test_reads_yesterdays_spending(self):
        self.assertEqual(parse_daily_report(samples.DAILY_REPORT, ts(10, 12, 5), tz=TZ8), {
            "date": "2026-12-09",
            "total": "72.69",
            "count": 3,
        })

    def test_other_messages_are_not_reports(self):
        for xml in (samples.ZH_BALANCE_MYR, samples.REFUND, samples.FX_CARD, "", None):
            self.assertIsNone(parse_daily_report(xml, ts(10), tz=TZ8))

    def test_a_report_without_the_spending_line_is_ignored(self):
        xml = samples.pay_xml("昨日记账日报，点击查看详情", "昨日入账¥469.13，共5笔",
                              display_name="", transaction_id="", url="")
        self.assertIsNone(parse_daily_report(xml, ts(10), tz=TZ8))

    def test_a_report_without_the_count(self):
        # 2026-12-03 真有一份日报，第一行只有「昨日支出¥…」，没有「共N笔」（60 天里 57 份中的 1 份）
        xml = samples.pay_xml("昨日记账日报，点击查看详情", "昨日支出¥72.69\n昨日入账¥10.00，共1笔",
                              display_name="", transaction_id="", url="")
        self.assertEqual(parse_daily_report(xml, ts(10), tz=TZ8), {"date": "2026-12-09", "total": "72.69", "count": None})

    def test_a_day_without_spending(self):
        xml = samples.pay_xml("昨日记账日报，点击查看详情", "昨日支出¥0.00，共0笔\n昨日入账¥10.00，共1笔",
                              display_name="", transaction_id="", url="")
        self.assertEqual(parse_daily_report(xml, ts(10), tz=TZ8)["count"], 0)


class ReconcileDayTest(unittest.TestCase):
    def test_everything_recorded(self):
        result = reconcile_day(report(), [item("50.00"), item("12.69", kind="transfer"), item("10.00")])
        self.assertEqual(result["diff_cents"], 0)
        self.assertEqual((result["recorded"], result["recorded_count"]), ("72.69", 3))

    def test_something_missing(self):
        result = reconcile_day(report(), [item("50.00")])
        self.assertEqual(result["diff_cents"], 2269)

    def test_only_that_days_spending_counts(self):
        result = reconcile_day(report(), [
            item("50.00"),
            item("22.69", day="2026-12-08"),  # 别的日子
            item("22.69", type_="income"),  # 退还的转账是收入，不算支出
        ])
        self.assertEqual(result["diff_cents"], 2269)

    def test_recording_more_than_the_report_gives_a_negative_difference(self):
        self.assertEqual(reconcile_day(report(total="10.00", count=1), [item("12.00")])["diff_cents"], -200)


class ReconItemTest(unittest.TestCase):
    def test_the_difference_becomes_an_expense_waiting_for_review(self):
        result = reconcile_day(report(), [item("50.00")])
        self.assertEqual(recon_item(result, tz=TZ8), {
            "external_id": "wxrecon-2026-12-09",
            "type": "expense",
            "amount": "22.69",
            "currency": "CNY",
            "merchant": "微信对账差额",
            "method": "",
            "note": "微信日报：支出 ¥72.69（3 笔），自动记了 ¥50.00（1 笔）",
            "price_amount": "",
            "price_currency": "",
            "date": "2026-12-09",
            "occurred_at": "2026-12-09T23:59:59+08:00",
            "kind": "recon",
        })

    def test_a_report_without_the_count_is_compared_by_amount(self):
        result = reconcile_day(report(count=None), [item("50.00")])
        self.assertEqual(result["diff_cents"], 2269)
        self.assertEqual(recon_item(result, tz=TZ8)["note"], "微信日报：支出 ¥72.69，自动记了 ¥50.00（1 笔）")
        self.assertIn("日报 ¥72.69，自动记了", describe(result))


if __name__ == "__main__":
    unittest.main()
