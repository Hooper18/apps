import json
import os
import sqlite3
import tempfile
import types
import unittest
from datetime import datetime, timezone, timedelta

import zstandard

from tests import samples
from tests.test_decrypt import KEY, SALT, encrypt_db, encrypt_page, plain_pages, wal_bytes
from wxpay_sync import store
from wxpay_sync.decrypt import PAGE_SIZE, RESERVE, decrypt_main
from wxpay_sync.sync import (
    OVERLAP_SECONDS,
    MainCache,
    PaymentsCache,
    SyncError,
    build_learn_payload,
    build_payload,
    collect_payments,
    open_wechat_db,
    run,
    settled,
    watch,
)

TZ8 = timezone(timedelta(hours=8))


def ts(day, hour=12, minute=0):
    return int(datetime(2026, 11, day, hour, minute, tzinfo=TZ8).timestamp())


def make_conn(rows):
    """rows: [(create_time, xml 或 None, 是否压缩)]，建一张和微信一样名字的表。"""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        f"create table {store.table_name()} (local_id integer primary key, create_time integer, message_content)"
    )
    c = zstandard.ZstdCompressor()
    for create_time, xml, compressed in rows:
        value = c.compress(xml.encode("utf-8")) if compressed else xml
        conn.execute(
            f"insert into {store.table_name()} (create_time, message_content) values (?, ?)",
            (create_time, value),
        )
    conn.commit()
    return conn


class StoreTest(unittest.TestCase):
    def test_table_name_is_md5_of_the_pay_account(self):
        self.assertEqual(store.table_name(), "Msg_c156d1a38aa55c427b37494e8f31104c")

    def test_reads_compressed_and_plain_rows_after_since_in_time_order(self):
        conn = make_conn([
            (ts(14, 18), samples.EN_CARD_MYR, True),
            (ts(10), samples.ZH_BALANCE_MYR, False),
            (ts(12), samples.DAILY_REPORT, True),
        ])
        self.addCleanup(conn.close)
        rows = store.read_messages(conn, since_ts=ts(11))
        self.assertEqual([r[0] for r in rows], [ts(12), ts(14, 18)])
        self.assertIn("DEMO KITCHEN", rows[1][1])

    def test_open_plain_accepts_a_wal_mode_database(self):
        # 微信的库是 WAL 模式；这种库的字节直接载入内存会报 unable to open database file。
        d = tempfile.mkdtemp()
        path = os.path.join(d, "wal.db")
        try:
            disk = sqlite3.connect(path)
            disk.execute("pragma journal_mode=wal")
            disk.execute("create table t (x)")
            disk.execute("insert into t values (42)")
            disk.commit()
            disk.execute("pragma wal_checkpoint(truncate)")
            disk.close()
            with open(path, "rb") as f:
                raw = f.read()
            self.assertEqual(raw[18:20], b"\x02\x02")  # 确认样本真的是 WAL 模式
            conn = store.open_plain(raw)
            self.assertEqual(conn.execute("select x from t").fetchone()[0], 42)
            conn.close()
        finally:
            for name in os.listdir(d):
                os.remove(os.path.join(d, name))
            os.rmdir(d)

    def test_missing_table_raises_store_error(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        with self.assertRaises(store.StoreError):
            store.read_messages(conn, since_ts=0)


class PayloadTest(unittest.TestCase):
    def setUp(self):
        self.payments = collect_payments(
            [
                (ts(14, 13, 15), samples.EN_CARD_MYR),
                (ts(14, 9), samples.DAILY_REPORT),
                (ts(15, 1, 57), samples.EN_PERSONAL),
            ],
            tz=TZ8,
        )

    def test_collect_drops_non_payments(self):
        self.assertEqual(len(self.payments), 2)

    def test_build_payload_shape(self):
        payload = build_payload(self.payments)
        self.assertEqual(payload["source"], "wechat")
        item = payload["items"][0]
        self.assertEqual(
            item,
            {
                "external_id": "4200000000202601010000000002",
                "amount": "46.35",
                "currency": "CNY",
                "merchant": "DEMO KITCHEN(CITY)SDN.B",
                "note": "RM28.40",
                "date": "2026-11-14",
                "occurred_at": "2026-11-14T13:15:00+08:00",
                "type": "expense",
            },
        )

    def test_build_learn_payload_carries_price_as_alternative_amount(self):
        payload = build_learn_payload(self.payments)
        self.assertEqual(payload["mode"], "learn")
        self.assertEqual(
            payload["items"][0],
            {
                "merchant": "DEMO KITCHEN(CITY)SDN.B",
                "date": "2026-11-14",
                "amount": "46.35",
                "currency": "CNY",
                "alt_amount": "28.40",
                "alt_currency": "MYR",
            },
        )
        self.assertNotIn("alt_amount", payload["items"][1])


class RunTest(unittest.TestCase):
    """run() 的解密环节用 open_db 参数换成内存库：解密本身在 test_decrypt 里单独测。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.dir, "biz_message_0.db")
        self.keys_path = os.path.join(self.dir, "all_keys.json")
        self.state_path = os.path.join(self.dir, "state.json")
        with open(self.db_path, "wb") as f:
            f.write(b"encrypted-bytes")
        with open(self.keys_path, "w", encoding="utf-8") as f:
            json.dump({"message\\biz_message_0.db": {"enc_key": KEY.hex(), "salt": SALT.hex()}}, f)
        self.config = {
            "db_path": self.db_path,
            "keys_path": self.keys_path,
            "key_name": "message\\biz_message_0.db",
            "endpoint": "https://example.test/functions/v1/ingest",
            "token": "lgr_test",
            "state_path": self.state_path,
        }
        self.posts = []
        self.opened = []
        self.conn = make_conn([
            (ts(10), samples.ZH_BALANCE_MYR, True),
            (ts(14, 13, 15), samples.EN_CARD_MYR, True),
            (ts(14, 9), samples.DAILY_REPORT, True),
            (ts(15, 1, 57), samples.EN_PERSONAL, True),
        ])

    def tearDown(self):
        self.conn.close()
        for name in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def post(self, url, token, payload):
        self.posts.append((url, token, payload))
        return {"ok": True, "inserted": len(payload["items"]), "duplicates": 0}

    def open_db(self, config):
        # run() 用完会把连接关掉（常驻模式下不关会一直占内存），所以每次给它一份新的拷贝
        self.opened.append(sqlite3.connect(":memory:"))
        self.opened[-1].deserialize(self.conn.serialize())
        return self.opened[-1]

    def test_the_database_connection_is_closed_after_every_run(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        self.go(now=ts(15, 3))
        self.go(now=ts(15, 3), dry_run=True)
        self.go(now=ts(15, 3), learn=True)
        self.assertEqual(len(self.opened), 3)
        for conn in self.opened:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("select 1")

    def go(self, **kw):
        kw.setdefault("post", self.post)
        kw.setdefault("open_db", self.open_db)
        kw.setdefault("tz", TZ8)
        kw.setdefault("log", lambda *_: None)
        return run(self.config, **kw)

    def state(self):
        with open(self.state_path, encoding="utf-8") as f:
            return json.load(f)

    def test_first_run_only_sets_the_starting_point(self):
        summary = self.go(now=ts(15, 2))
        self.assertEqual(self.posts, [])
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(self.state(), {"start": ts(15, 2), "cursor": ts(15, 2)})

    def test_later_run_sends_payments_after_start_and_advances_cursor(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        summary = self.go(now=ts(15, 3))
        self.assertEqual(len(self.posts), 1)
        url, token, payload = self.posts[0]
        self.assertEqual(url, "https://example.test/functions/v1/ingest")
        self.assertEqual(token, "lgr_test")
        self.assertEqual(
            [i["merchant"] for i in payload["items"]],
            ["DEMO KITCHEN(CITY)SDN.B", "李四"],
        )
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(self.state()["cursor"], ts(15, 1, 57))
        self.assertEqual(self.state()["start"], ts(14, 0))

    def test_overlap_resends_recent_payments_but_never_before_start(self):
        # 游标已经走到 15 号，但 14 号那笔可能是后来才同步进电脑的：重发，由后端去重。
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(15, 1, 57)}, f)
        self.assertGreater(OVERLAP_SECONDS, 24 * 3600)
        self.go(now=ts(15, 3))
        merchants = [i["merchant"] for i in self.posts[0][2]["items"]]
        self.assertEqual(merchants, ["DEMO KITCHEN(CITY)SDN.B", "李四"])  # 10 号那笔在 start 之前，不发

    def test_since_overrides_start(self):
        self.go(now=ts(15, 3), since=ts(9))
        merchants = [i["merchant"] for i in self.posts[0][2]["items"]]
        self.assertEqual(merchants[0], "Laundro")
        self.assertEqual(len(merchants), 3)

    def test_dry_run_posts_nothing_and_keeps_state(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        lines = []
        summary = self.go(now=ts(15, 3), dry_run=True, log=lines.append)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.state()["cursor"], ts(14, 0))
        self.assertEqual(summary["found"], 2)
        self.assertTrue(any("DEMO KITCHEN" in line for line in lines))

    def test_failed_post_raises_and_does_not_advance_cursor(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)

        def boom(url, token, payload):
            raise SyncError("HTTP 500")

        with self.assertRaises(SyncError):
            self.go(now=ts(15, 3), post=boom)
        self.assertEqual(self.state()["cursor"], ts(14, 0))

    def test_server_rejection_raises(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        with self.assertRaises(SyncError):
            self.go(now=ts(15, 3), post=lambda *a: {"ok": False, "error": "bad token"})

    def test_learn_sends_all_history_in_learn_mode_without_touching_state(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        self.go(now=ts(15, 3), learn=True)
        payload = self.posts[0][2]
        self.assertEqual(payload["mode"], "learn")
        self.assertEqual(len(payload["items"]), 3)
        self.assertEqual(self.state()["cursor"], ts(14, 0))

    def test_acknowledged_payments_are_not_posted_again(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        self.go(now=ts(15, 3))
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(
            self.state()["sent"],
            ["4200000000202601010000000002", "1000050000202601010000000003"],
        )
        # 第二次：重发窗口里还是这两笔，但后端已经确认过了，不再发请求
        lines = []
        summary = self.go(now=ts(15, 4), log=lines.append, quiet_when_idle=True)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(lines, [])

    def test_only_the_new_payment_is_posted_next_time(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        self.go(now=ts(15, 3))
        new_xml = samples.pay_xml("已支付¥8.50", "使用零钱支付¥8.50", display_name="MINI MART 01",
                                  transaction_id="4200000000202601010000000077")
        self.conn.execute(
            f"insert into {store.table_name()} (create_time, message_content) values (?, ?)",
            (ts(15, 5), new_xml),
        )
        self.conn.commit()
        self.go(now=ts(15, 6))
        self.assertEqual(len(self.posts), 2)
        self.assertEqual([i["merchant"] for i in self.posts[1][2]["items"]], ["MINI MART 01"])
        self.assertEqual(self.state()["sent"][-1], "4200000000202601010000000077")

    def test_failed_post_does_not_mark_anything_as_acknowledged(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)

        def boom(url, token, payload):
            raise SyncError("HTTP 500")

        with self.assertRaises(SyncError):
            self.go(now=ts(15, 3), post=boom)
        self.assertNotIn("sent", self.state())
        self.go(now=ts(15, 4))
        self.assertEqual(len(self.posts[0][2]["items"]), 2)

    def test_missing_config_field_is_reported(self):
        del self.config["token"]
        with self.assertRaises(SyncError) as ctx:
            self.go(now=ts(15, 3))
        self.assertIn("token", str(ctx.exception))

    def test_logs_reminders_pushed_and_how_long_after_paying_it_landed(self):
        # 用户要「付完 3 秒内知道记上了」：日志里记下推了几条提醒、离付款过了几秒，才量得出来
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        lines = []
        self.go(
            now=ts(15, 3),
            post=lambda url, token, payload: {"ok": True, "inserted": 2, "duplicates": 0, "pushed": 2},
            log=lines.append,
            clock=lambda: ts(15, 1, 57) + 2.4,  # 最新那笔付款后 2.4 秒收到后端回复
        )
        self.assertEqual(len(lines), 1)
        self.assertIn("新入账 2", lines[0])
        self.assertIn("提醒 2 条", lines[0])
        self.assertIn("付款后 2.4 秒", lines[0])

    def test_a_late_backfill_says_hours_not_seconds(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        lines = []
        self.go(now=ts(15, 23), log=lines.append, clock=lambda: ts(15, 1, 57) + 21 * 3600)
        self.assertIn("付款后 21.0 小时", lines[0])

    def test_when_watching_logs_where_the_seconds_went(self):
        # 2026-12-09 实测付完 4.6～9.5 秒才记上，要查时间花在哪：常驻时每次记上付款，把每一段单记一行
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        paid = ts(15, 1, 57)  # 样例里最新那笔付款
        trigger = {
            "start": paid + 2.5,  # 盯文件那边开始这次同步的时间
            "mtimes": {self.db_path: paid + 1.0, self.db_path + "-wal": paid + 2.3, "chat-wal": paid + 2.4},
        }
        ticks = iter([paid + 2.8, paid + 2.8, paid + 4.4, paid + 4.5])  # 读完库、开始发、收到回话、写日志
        server = {"total_ms": 900, "db_ms": 300, "push_ms": 500, "rate_ms": 0, "cold_boot_ms": 600}
        lines = []
        self.go(
            now=ts(15, 3),
            post=lambda url, token, payload: {"ok": True, "inserted": 2, "duplicates": 0, "pushed": 2, "timing": server},
            log=lines.append,
            clock=lambda: next(ticks),
            trigger=trigger,
        )
        self.assertEqual(len(lines), 2)
        self.assertIn("付款后 4.5 秒", lines[0])
        for part in (
            "写进电脑的库 +2.3",  # 付款库和它的 WAL 里最晚的修改时间；聊天库不算
            "开始同步 +0.2",
            "读库 +0.3",
            "后台回话 +1.6",
            "冷启动 0.6",
            "后台处理 0.9",
            "查库写库 0.3",
            "推送 0.5",
            "网络 0.1",  # 往返 1.6 减去后台处理 0.9、冷启动 0.6
            "付款到提醒发出约 4.4 秒",
        ):
            self.assertIn(part, lines[1])

    def test_the_breakdown_for_a_transfer_uses_the_chat_database(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0), "transfer_start": ts(14, 0)}, f)
        paid = ts(15, 2, 30)  # 转账比样例里的付款都晚，是这次最新的一笔
        trigger = {
            "start": paid + 1.0,
            "mtimes": {self.db_path: paid - 100, self.db_path + "-wal": paid - 50, "chat-wal": paid + 0.8},
        }
        # 读完付款库、发付款、收回话、读完聊天库、发转账、收回话、写日志
        ticks = iter([paid + 1.1, paid + 1.1, paid + 1.5, paid + 1.9, paid + 1.9, paid + 2.6, paid + 2.7])
        lines = []
        self.go(
            now=ts(15, 3),
            read_transfers=lambda since, tz: [self.transfer("T1", paid)],
            log=lines.append,
            clock=lambda: next(ticks),
            trigger=trigger,
        )
        self.assertEqual(len(lines), 2)
        for part in ("写进电脑的库 +0.8", "开始同步 +0.2", "读库 +0.9", "后台回话 +0.7", "付款到提醒发出约 2.6 秒"):
            self.assertIn(part, lines[1])
        self.assertNotIn("后台处理", lines[1])  # 后台没回计时（旧版后台）就不写

    def test_no_breakdown_for_runs_not_started_by_a_file_change(self):
        # 刚启动、心跳、重试那几次没有「写库时间」，分段算不出来，就不记
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        lines = []
        self.go(now=ts(15, 3), log=lines.append, trigger={})
        self.assertEqual(len(lines), 1)

    def transfer(self, tid, when, amount="50.00"):
        stamp = datetime.fromtimestamp(when, TZ8)
        return {
            "external_id": f"wxtransfer-{tid}", "type": "expense", "amount": amount, "currency": "CNY",
            "merchant": "微信转账", "method": "", "note": "", "price_amount": "", "price_currency": "",
            "date": stamp.strftime("%Y-%m-%d"), "occurred_at": stamp.isoformat(timespec="seconds"), "kind": "transfer",
        }

    def test_transfers_are_sent_together_with_payments(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0), "transfer_start": ts(14, 0)}, f)
        asked = []

        def read_transfers(since, tz):
            asked.append(since)
            return [self.transfer("T1", ts(15, 2))]

        lines = []
        self.go(now=ts(15, 3), read_transfers=read_transfers, log=lines.append)
        # 付款先发、再读转账：读聊天库有时要一两秒，不能让付款提醒等它
        self.assertEqual([[i["external_id"] for i in post[2]["items"]] for post in self.posts], [
            ["4200000000202601010000000002", "1000050000202601010000000003"],
            ["wxtransfer-T1"],
        ])
        self.assertNotIn("kind", self.posts[1][2]["items"][0])  # 只发后端认识的字段
        self.assertEqual(asked, [ts(14, 0)])
        self.assertIn("含转账 1 笔", lines[0])
        self.assertEqual(self.state()["cursor"], ts(15, 2))
        self.assertIn("wxtransfer-T1", self.state()["sent"])

    def test_payments_already_sent_are_kept_when_sending_transfers_fails(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0), "transfer_start": ts(14, 0)}, f)

        def post(url, token, payload):
            if any(i["external_id"].startswith("wxtransfer-") for i in payload["items"]):
                raise SyncError("HTTP 500")
            return self.post(url, token, payload)

        with self.assertRaises(SyncError):
            self.go(now=ts(15, 3), post=post, read_transfers=lambda since, tz: [self.transfer("T1", ts(15, 2))])
        self.assertEqual(self.state()["sent"], ["4200000000202601010000000002", "1000050000202601010000000003"])
        self.assertEqual(self.state()["cursor"], ts(15, 1, 57))  # 没发出去的转账不算进游标

    def test_transfers_start_from_when_they_were_switched_on(self):
        # 以前只同步付款的 state.json 里没有 transfer_start：从这次起记，之前的转账不灌进账本
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        asked = []
        self.go(now=ts(15, 3), read_transfers=lambda since, tz: asked.append(since) or [])
        self.assertEqual(asked, [ts(15, 3)])
        self.assertEqual(self.state()["transfer_start"], ts(15, 3))
        self.go(now=ts(16, 3), read_transfers=lambda since, tz: asked.append(since) or [])
        self.assertEqual(asked[-1], ts(15, 3))  # 之后取 max(transfer_start, 游标前 7 天)

    def test_first_run_with_transfers_records_their_start_too(self):
        self.go(now=ts(15, 2), read_transfers=lambda since, tz: [])
        self.assertEqual(self.state(), {"start": ts(15, 2), "cursor": ts(15, 2), "transfer_start": ts(15, 2)})

    def test_since_also_backfills_transfers(self):
        asked = []
        self.go(now=ts(15, 3), since=ts(9), read_transfers=lambda since, tz: asked.append(since) or [])
        self.assertEqual(asked, [ts(9)])

    def test_dry_run_lists_transfers_too(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0), "transfer_start": ts(14, 0)}, f)
        lines = []
        self.go(now=ts(15, 3), dry_run=True, log=lines.append,
                read_transfers=lambda since, tz: [self.transfer("T1", ts(15, 2))])
        self.assertEqual(self.posts, [])
        self.assertTrue(any("微信转账" in line for line in lines))

    def test_state_file_is_left_alone_when_nothing_changed(self):
        # 常驻时聊天库每来一条消息都会触发一次同步：没有新东西就别每次都重写 state.json
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        self.go(now=ts(15, 3))
        os.utime(self.state_path, (1, 1))
        self.go(now=ts(15, 4), quiet_when_idle=True)
        self.assertEqual(os.stat(self.state_path).st_mtime, 1)

    def test_payments_can_come_from_a_reader_instead_of_opening_the_database(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"start": ts(14, 0), "cursor": ts(14, 0)}, f)
        asked = []
        self.go(now=ts(15, 3), read_payments=lambda since, tz: asked.append(since) or [])
        self.assertEqual(asked, [ts(14, 0)])
        self.assertEqual(self.opened, [])


    def recon_state(self, **extra):
        # 起点都在 12 号中午：13 号整天都在转账开始记之后，14 号 09:00 那条日报（说的是 13 号）可以对账
        state = {"start": ts(12, 0), "cursor": ts(12, 0), "transfer_start": ts(12, 0)}
        state.update(extra)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(state, f)

    def test_a_short_day_is_topped_up_with_a_difference_waiting_for_review(self):
        self.recon_state()
        transfers = lambda since, tz: [self.transfer("T1", ts(13, 20), amount="50.00")]  # noqa: E731
        lines = []
        self.go(now=ts(15, 3), reconcile=True, read_transfers=transfers, log=lines.append)
        # 第一次看到日报先不对：转账在别的聊天里，电脑刚开机补消息时可能还没到齐
        self.assertFalse(any("wxrecon-" in i["external_id"] for post in self.posts for i in post[2]["items"]))
        self.assertEqual(self.state()["recon"]["seen"], {"2026-11-13": ts(15, 3)})
        posted = len(self.posts)

        lines.clear()
        self.go(now=ts(15, 3) + 600, reconcile=True, read_transfers=transfers, log=lines.append)
        self.assertEqual(len(self.posts), posted + 1)
        (diff,) = self.posts[-1][2]["items"]
        self.assertEqual(
            (diff["external_id"], diff["type"], diff["amount"], diff["merchant"], diff["date"]),
            ("wxrecon-2026-11-13", "expense", "22.69", "微信对账差额", "2026-11-13"),
        )
        self.assertIn("自动记了 ¥50.00（1 笔）", diff["note"])
        self.assertTrue(any("对账 2026-11-13" in line and "差额 ¥22.69" in line for line in lines), lines)
        self.assertFalse(any("付款后" in line for line in lines))  # 差额不是一笔付款，不算延迟
        self.assertEqual(self.state()["recon"]["done"], ["2026-11-13"])
        self.assertEqual(self.state()["recon"]["seen"], {})

        self.go(now=ts(15, 3) + 1200, reconcile=True, read_transfers=transfers)
        self.assertEqual(len(self.posts), posted + 1)  # 对过的日子不再对

    def test_a_day_that_adds_up_is_just_noted(self):
        self.recon_state(recon={"seen": {"2026-11-13": ts(15, 3) - 600}, "done": []})
        lines = []
        self.go(now=ts(15, 3), reconcile=True, log=lines.append,
                read_transfers=lambda since, tz: [self.transfer("T1", ts(13, 20), amount="72.69")])
        self.assertFalse(any("wxrecon-" in i["external_id"] for post in self.posts for i in post[2]["items"]))
        self.assertTrue(any("对账 2026-11-13" in line and "一致" in line for line in lines), lines)
        self.assertEqual(self.state()["recon"]["done"], ["2026-11-13"])

    def test_recording_more_than_the_report_is_only_logged(self):
        self.recon_state(recon={"seen": {"2026-11-13": ts(15, 3) - 600}, "done": []})
        lines = []
        self.go(now=ts(15, 3), reconcile=True, log=lines.append,
                read_transfers=lambda since, tz: [self.transfer("T1", ts(13, 20), amount="80.00")])
        self.assertFalse(any("wxrecon-" in i["external_id"] for post in self.posts for i in post[2]["items"]))
        self.assertTrue(any("对账 2026-11-13" in line and "多" in line for line in lines), lines)

    def test_days_before_transfers_were_recorded_are_not_reconciled(self):
        # 那时候转账还没自动记，对了会把用户自己补记过的转账再记一遍
        self.recon_state(transfer_start=ts(13, 8))
        self.go(now=ts(15, 3) + 600, reconcile=True, read_transfers=lambda since, tz: [])
        self.assertNotIn("recon", self.state())

    def test_reconciliation_is_off_unless_asked_for(self):
        self.recon_state(recon={"seen": {"2026-11-13": ts(15, 3) - 600}, "done": []})
        self.go(now=ts(15, 3), read_transfers=lambda since, tz: [])
        self.assertFalse(any("wxrecon-" in i["external_id"] for post in self.posts for i in post[2]["items"]))

    def test_dry_run_shows_the_comparison_without_sending(self):
        self.recon_state()
        lines = []
        self.go(now=ts(15, 3), dry_run=True, reconcile=True, log=lines.append,
                read_transfers=lambda since, tz: [self.transfer("T1", ts(13, 20), amount="50.00")])
        self.assertEqual(self.posts, [])
        self.assertTrue(any("对账 2026-11-13" in line and "差额 ¥22.69" in line for line in lines), lines)
        self.assertNotIn("recon", self.state())

class MainCacheTest(unittest.TestCase):
    """常驻同步时，主库文件没变就不再整库解密（86MB 要 0.5 秒），只叠 WAL。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "biz_message_0.db")
        self.write(plain_pages(2), ns=1_000_000_000)
        self.calls = 0
        self.now = 0.0

    def tearDown(self):
        for name in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def write(self, pages, ns):
        with open(self.path, "wb") as f:
            f.write(encrypt_db(pages))
        os.utime(self.path, ns=(ns, ns))

    def decrypt(self, raw, key, expected_salt=None):
        self.calls += 1
        return decrypt_main(raw, key, expected_salt=expected_salt)

    def cache(self, **kw):
        kw.setdefault("decrypt", self.decrypt)
        kw.setdefault("clock", lambda: self.now)
        return MainCache(**kw)

    def test_reuses_the_plaintext_while_the_main_file_is_unchanged(self):
        cache = self.cache()
        first = cache.get(self.path, KEY, SALT)
        second = cache.get(self.path, KEY, SALT)
        self.assertIs(first, second)
        self.assertEqual(self.calls, 1)

    def test_decrypts_again_after_the_main_file_changes(self):
        cache = self.cache()
        cache.get(self.path, KEY, SALT)
        self.write(plain_pages(3), ns=2_000_000_000)  # 微信做了检查点，把 WAL 写回主库
        plain = cache.get(self.path, KEY, SALT)
        self.assertEqual(self.calls, 2)
        self.assertEqual(len(plain), 3 * PAGE_SIZE)

    def test_does_not_keep_a_copy_read_while_the_file_was_changing(self):
        ticks = iter(range(100))

        def stat(path):
            return types.SimpleNamespace(st_size=2 * PAGE_SIZE, st_mtime_ns=next(ticks))

        cache = self.cache(stat=stat)
        cache.get(self.path, KEY, SALT)
        cache.get(self.path, KEY, SALT)
        self.assertEqual(self.calls, 2)

    def test_refreshes_after_max_age_even_if_the_file_looks_unchanged(self):
        cache = self.cache(max_age=600.0)
        cache.get(self.path, KEY, SALT)
        self.now = 599.0
        cache.get(self.path, KEY, SALT)
        self.assertEqual(self.calls, 1)
        self.now = 601.0
        cache.get(self.path, KEY, SALT)
        self.assertEqual(self.calls, 2)


class PaymentsCacheTest(unittest.TestCase):
    """常驻时付款库没变就不再读：聊天库每来一条消息都会触发一次同步，付款库却很少变。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "biz_message_0.db")
        for path in (self.db, self.db + "-wal"):
            with open(path, "wb") as f:
                f.write(b"x")
        self.config = {"db_path": self.db}
        self.conn = make_conn([(ts(14, 13, 15), samples.EN_CARD_MYR, True), (ts(15, 1, 57), samples.EN_PERSONAL, True)])
        self.opens = 0
        self.now = 0.0

    def tearDown(self):
        self.conn.close()
        for name in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def open_db(self, config):
        self.opens += 1
        conn = sqlite3.connect(":memory:")
        conn.deserialize(self.conn.serialize())
        return conn

    def cache(self, open_db=None, **kw):
        return PaymentsCache(self.config, open_db or self.open_db, clock=lambda: self.now, **kw)

    def wechat_writes(self):
        with open(self.db + "-wal", "ab") as f:
            f.write(b"more")

    def test_reuses_what_it_read_while_the_files_are_unchanged(self):
        cache = self.cache()
        first = cache.read(ts(14), TZ8)
        self.assertEqual(cache.read(ts(14), TZ8), first)
        self.assertEqual(len(first), 2)
        self.assertEqual(self.opens, 1)

    def test_reads_again_after_the_wal_changes(self):
        cache = self.cache()
        cache.read(ts(14), TZ8)
        self.wechat_writes()
        cache.read(ts(14), TZ8)
        self.assertEqual(self.opens, 2)

    def test_a_later_start_is_served_from_what_was_read(self):
        cache = self.cache()
        cache.read(ts(14), TZ8)
        self.assertEqual([p["merchant"] for p in cache.read(ts(15, 0), TZ8)], ["李四"])
        self.assertEqual(self.opens, 1)

    def test_an_earlier_start_reads_again(self):
        cache = self.cache()
        cache.read(ts(15), TZ8)
        cache.read(ts(14), TZ8)
        self.assertEqual(self.opens, 2)

    def test_does_not_keep_what_was_read_while_the_files_were_changing(self):
        def open_db(config):
            self.wechat_writes()  # 读的时候微信又写了一笔
            return self.open_db(config)

        cache = self.cache(open_db)
        cache.read(ts(14), TZ8)
        cache.read(ts(14), TZ8)
        self.assertEqual(self.opens, 2)

    def test_refreshes_after_max_age(self):
        cache = self.cache(max_age=600.0)
        cache.read(ts(14), TZ8)
        self.now = 601.0
        cache.read(ts(14), TZ8)
        self.assertEqual(self.opens, 2)


class SettledTest(unittest.TestCase):
    """单次运行读转账：读的时候撞上微信在写聊天库，就稍等再读几次。"""

    def test_reads_again_while_a_read_raced_with_a_write(self):
        results = [([], True), ([], True), (["T1"], False)]

        class Fake:
            pending = False

            def read(self, since, tz=None):
                items, Fake.pending = results.pop(0)
                return items

        sleeps = []
        read = settled(Fake(), attempts=3, pause=0.5, sleep=sleeps.append)
        self.assertEqual(read(0, None), ["T1"])
        self.assertEqual(sleeps, [0.5, 0.5])

    def test_gives_up_after_a_few_tries(self):
        calls = []

        class Fake:
            pending = True

            def read(self, since, tz=None):
                calls.append(since)
                return []

        self.assertEqual(settled(Fake(), attempts=3, sleep=lambda s: None)(0, None), [])
        self.assertEqual(len(calls), 3)


class OpenWechatDbTest(unittest.TestCase):
    """解密之后那几步：叠 WAL → 自检 → WAL 坏了就退回只用主库。主库明文由假缓存直接给。"""

    class FakeCache:
        def __init__(self, plain):
            self.plain = plain

        def get(self, path, key, salt):
            return self.plain

    def setUp(self):
        conn = make_conn([(ts(14, 13, 15), samples.EN_CARD_MYR, True)])
        self.main_plain = conn.serialize()  # 真的 SQLite 库：第 1 页是表结构，第 2 页是这张表
        conn.close()
        self.assertEqual(len(self.main_plain) % PAGE_SIZE, 0)
        self.dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.dir, "biz_message_0.db")
        self.keys_path = os.path.join(self.dir, "all_keys.json")
        with open(self.keys_path, "w", encoding="utf-8") as f:
            json.dump({"k": {"enc_key": KEY.hex(), "salt": SALT.hex()}}, f)
        self.config = {"db_path": self.db_path, "keys_path": self.keys_path, "key_name": "k"}

    def tearDown(self):
        for name in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def test_reads_messages_from_the_cached_main_file(self):
        conn = open_wechat_db(self.config, cache=self.FakeCache(self.main_plain))
        try:
            self.assertEqual(len(store.read_messages(conn, 0)), 1)
        finally:
            conn.close()

    def test_a_wal_that_breaks_the_database_falls_back_to_the_main_file(self):
        junk = encrypt_page(bytes([7]) * (PAGE_SIZE - RESERVE), 2)
        with open(self.db_path + "-wal", "wb") as f:
            f.write(wal_bytes([(2, len(self.main_plain) // PAGE_SIZE, junk, None)]))
        conn = open_wechat_db(self.config, cache=self.FakeCache(self.main_plain))
        try:
            self.assertEqual(len(store.read_messages(conn, 0)), 1)
        finally:
            conn.close()


class WatchTest(unittest.TestCase):
    """watch() 的时钟、睡眠、文件时间都是注入的，这里用假的一步步推。"""

    def setUp(self):
        self.now = 1000.0
        self.mtimes = {"db": 1.0, "db-wal": 1.0}
        self.runs = []
        self.sleeps = []
        self.logs = []
        self.pending_change = None  # (什么时候, 哪个文件, 新的修改时间)：模拟微信在两次查看之间写入

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.pending_change and self.now >= self.pending_change[0]:
            _, path, value = self.pending_change
            self.mtimes[path] = value
            self.pending_change = None

    def mtime(self, path):
        if path not in self.mtimes:
            raise OSError("missing")
        return self.mtimes[path]

    def go(self, loops, run_once=None, **kw):
        def default_run():
            self.runs.append(self.now)

        watch(
            {"db_path": "db"},
            run_once=run_once or default_run,
            mtime=self.mtime,
            sleep=self.sleep,
            clock=self.clock,
            log=self.logs.append,
            max_loops=loops,
            **kw,
        )

    def test_runs_once_at_start_then_stays_idle_while_nothing_changes(self):
        self.go(5)
        self.assertEqual(len(self.runs), 1)

    def test_runs_again_soon_after_the_file_changes(self):
        def run_once():
            self.runs.append(self.now)
            if len(self.runs) == 1:
                self.mtimes["db-wal"] = 2.0  # 第一次同步后，微信又写了一条

        self.go(6, run_once=run_once, poll=2.0, settle=1.5, min_gap=5.0)
        self.assertEqual(len(self.runs), 2)
        self.assertLess(self.runs[1] - self.runs[0], 10)
        self.assertIn(1.5, self.sleeps)  # 发现变化后先等了一小会儿

    def test_respects_the_minimum_gap_between_runs(self):
        def run_once():
            self.runs.append(self.now)
            self.mtimes["db"] += 1  # 每次同步后文件都又变了（库里别的消息很多）

        self.go(8, run_once=run_once, poll=2.0, settle=0.0, min_gap=5.0)
        gaps = [b - a for a, b in zip(self.runs, self.runs[1:])]
        self.assertTrue(gaps)
        self.assertTrue(all(g >= 5.0 for g in gaps), gaps)

    def test_heartbeat_runs_even_without_changes(self):
        self.go(8, poll=2.0, heartbeat=6.0)
        self.assertGreaterEqual(len(self.runs), 3)

    def test_a_failed_sync_is_logged_and_the_loop_keeps_going(self):
        calls = []

        def run_once():
            calls.append(self.now)
            if len(calls) == 1:
                raise SyncError("连不上后端")
            if len(calls) == 2:
                raise RuntimeError("boom")

        self.go(10, run_once=run_once, poll=2.0, heartbeat=4.0)
        self.assertGreaterEqual(len(calls), 3)
        self.assertTrue(any("连不上后端" in line for line in self.logs))
        self.assertTrue(any("RuntimeError" in line for line in self.logs))

    def test_missing_wal_file_is_tolerated(self):
        del self.mtimes["db-wal"]
        self.go(3)
        self.assertEqual(len(self.runs), 1)

    def test_default_timing_picks_up_a_new_payment_within_half_a_second(self):
        # 用户要付完 3 秒内收到提醒；电脑这头（发现文件变了 → 开始读）不能占掉一半以上
        changed_at = 1030.1  # 上次同步半分钟后，微信写进一笔新付款
        self.pending_change = (changed_at, "db-wal", 2.0)
        self.go(400)
        self.assertEqual(len(self.runs), 2)
        self.assertLessEqual(self.runs[1] - changed_at, 0.5)

    def test_a_failed_sync_is_retried_soon_without_waiting_for_the_heartbeat(self):
        calls = []

        def run_once():
            calls.append(self.now)
            if len(calls) == 1:
                raise SyncError("连不上后端")

        self.go(60, run_once=run_once, poll=1.0, heartbeat=600.0, retry=5.0)
        self.assertEqual(len(calls), 2)
        self.assertLessEqual(calls[1] - calls[0], 6.5)

    def test_repeated_failures_back_off(self):
        calls = []

        def run_once():
            calls.append(self.now)
            raise SyncError("连不上后端")

        self.go(200, run_once=run_once, poll=1.0, heartbeat=10_000.0, retry=5.0, retry_max=40.0)
        gaps = [round(b - a) for a, b in zip(calls, calls[1:])]
        self.assertEqual(gaps[:4], [5, 10, 20, 40])
        self.assertTrue(all(g <= 41 for g in gaps), gaps)

    def test_runs_again_shortly_when_the_last_run_asks_for_it(self):
        # 读聊天库时微信正在写，这次没读全：隔 min_gap 再跑一次，不用等文件再变
        calls = []

        def run_once():
            calls.append(self.now)
            return len(calls) == 1

        self.go(30, run_once=run_once, poll=1.0, min_gap=2.0, heartbeat=600.0)
        self.assertEqual(len(calls), 2)
        self.assertLessEqual(calls[1] - calls[0], 3.0)

    def test_watches_the_extra_paths_it_is_given(self):
        self.mtimes["chat"] = 1.0
        self.pending_change = (1010.0, "chat", 2.0)
        self.go(80, paths=lambda: ["db", "db-wal", "chat"])
        self.assertEqual(len(self.runs), 2)

    def test_tells_the_run_when_the_file_was_written_and_when_syncing_started(self):
        # 查「付完多久收到提醒」时间花在哪：文件变了触发的同步，记下各文件的修改时间和开始同步的时间
        trigger = {}
        seen = []
        self.pending_change = (1030.1, "db-wal", 1030.05)  # 微信 1030.05 写进一笔，下一次查看时发现
        self.go(400, run_once=lambda: seen.append(dict(trigger)), trigger=trigger)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], {})  # 刚启动那次不是文件变了触发的
        self.assertEqual(seen[1]["mtimes"], {"db": 1.0, "db-wal": 1030.05})
        self.assertAlmostEqual(seen[1]["start"], 1030.25 + 0.15, places=6)  # 1030.25 那一眼发现，再等 0.15 秒

    def test_heartbeat_runs_carry_no_trigger_info(self):
        trigger = {"start": 1.0}  # 上一次留下的，不能带到这次
        seen = []
        self.go(8, run_once=lambda: seen.append(dict(trigger)), trigger=trigger, poll=2.0, heartbeat=6.0)
        self.assertGreaterEqual(len(seen), 2)
        self.assertTrue(all(s == {} for s in seen), seen)


if __name__ == "__main__":
    unittest.main()
