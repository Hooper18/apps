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
    SyncError,
    build_learn_payload,
    build_payload,
    collect_payments,
    open_wechat_db,
    run,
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


if __name__ == "__main__":
    unittest.main()
