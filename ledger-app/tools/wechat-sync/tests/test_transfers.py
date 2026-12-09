"""微信转账：解析、方向判断、读聊天库，以及常驻时只看 WAL 里新提交的页。

全用自造的数据：假的微信号，自己建的 SQLite 库（和微信库一样每页最后留 80 字节保留区），
再按微信的格式加密写成主库文件和 WAL。不碰真实微信库。
"""

import json
import os
import shutil
import sqlite3
import struct
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import zstandard

from tests import samples
from tests.test_decrypt import KEY, SALT, encrypt_page, wal_bytes
from wxpay_sync import store
from wxpay_sync.decrypt import PAGE_SIZE, RESERVE
from wxpay_sync.parse import parse_pay_message, parse_transfer
from wxpay_sync.transfers import TRANSFER_MARK, TransferWatch, account_candidates, collect_transfers

TZ8 = timezone(timedelta(hours=8))
ME = "wxid_me0000000001"
FRIEND = "wxid_friend0001"
OTHER = "wxid_other0002"
GROUP = "100000000001@chatroom"


def ts(day, hour=12, minute=0):
    return int(datetime(2026, 12, day, hour, minute, tzinfo=TZ8).timestamp())


def sent(tid, payer=ME, receiver=FRIEND, **kw):
    return samples.transfer_xml("1", transfer_id=tid, payer=payer, receiver=receiver, **kw)


class ParseTransferTest(unittest.TestCase):
    def test_reads_amount_id_people_and_memo(self):
        xml = samples.transfer_xml("1", transfer_id="1000050001202612090000000009", fee="￥1,234.5",
                                   payer=ME, receiver=FRIEND, memo="房租")
        self.assertEqual(parse_transfer(xml), {
            "transfer_id": "1000050001202612090000000009",
            "subtype": "1",
            "amount": "1234.50",
            "payer": ME,
            "receiver": FRIEND,
            "memo": "房租",
        })

    def test_old_messages_have_no_payer(self):
        self.assertEqual(parse_transfer(samples.transfer_xml("1", receiver=FRIEND))["payer"], "")

    def test_other_messages_are_not_transfers(self):
        for xml in (samples.ZH_BALANCE_MYR, samples.DAILY_REPORT, "", "<msg>garbage", None):
            self.assertIsNone(parse_transfer(xml))

    def test_needs_an_id_and_an_amount(self):
        self.assertIsNone(parse_transfer(samples.transfer_xml("1", transfer_id="")))
        self.assertIsNone(parse_transfer(samples.transfer_xml("1", fee="")))

    def test_a_transfer_is_not_mistaken_for_a_payment_receipt(self):
        self.assertIsNone(parse_pay_message(sent("T1"), ts(9)))


class CollectTransfersTest(unittest.TestCase):
    """rows 是 [(时间戳, 发送者微信号, XML)]。转出去的才记（2026-12-09 定的），收到的不记。"""

    def collect(self, *rows):
        return collect_transfers(list(rows), ME, tz=TZ8)

    def test_my_transfer_becomes_an_expense(self):
        items = self.collect((ts(9, 12, 30), ME, sent("T1", fee="￥88.00", memo="饭钱")))
        self.assertEqual(items, [{
            "external_id": "wxtransfer-T1",
            "type": "expense",
            "amount": "88.00",
            "currency": "CNY",
            "merchant": "微信转账",
            "method": "",
            "note": "饭钱",
            "price_amount": "",
            "price_currency": "",
            "date": "2026-12-09",
            "occurred_at": "2026-12-09T12:30:00+08:00",
            "kind": "transfer",
        }])

    def test_money_coming_to_me_is_not_recorded(self):
        self.assertEqual(self.collect(
            (ts(9), FRIEND, sent("T1", payer=FRIEND, receiver=ME)),
            (ts(9, 13), ME, samples.transfer_xml("3", transfer_id="T1", payer=FRIEND, receiver=ME)),
        ), [])

    def test_transfers_between_other_people_in_a_group_are_not_mine(self):
        self.assertEqual(self.collect(
            (ts(9), OTHER, sent("T1", payer=OTHER, receiver=FRIEND)),
            (ts(9), OTHER, samples.transfer_xml("1", transfer_id="T2", receiver=FRIEND)),  # 老消息，没有付款人
        ), [])

    def test_old_messages_without_a_payer_count_when_i_sent_them(self):
        items = self.collect(
            (ts(9), ME, samples.transfer_xml("1", transfer_id="T1", receiver=FRIEND)),
            (ts(9), FRIEND, samples.transfer_xml("1", transfer_id="T2", receiver=ME)),
        )
        self.assertEqual([i["external_id"] for i in items], ["wxtransfer-T1"])

    def test_the_other_side_accepting_adds_nothing(self):
        items = self.collect(
            (ts(9, 12), ME, sent("T1")),
            (ts(9, 13), FRIEND, samples.transfer_xml("3", transfer_id="T1", payer=ME, receiver=FRIEND)),
        )
        self.assertEqual(len(items), 1)

    def test_a_returned_transfer_is_offset_by_an_income(self):
        items = self.collect(
            # 故意倒着给：按时间排好再配对
            (ts(9, 14), FRIEND, samples.transfer_xml("4", transfer_id="T1", fee="￥20.00", payer=ME, receiver=FRIEND)),
            (ts(9, 12), ME, sent("T1", fee="￥20.00")),
        )
        self.assertEqual([(i["external_id"], i["type"], i["amount"], i["merchant"], i["date"]) for i in items], [
            ("wxtransfer-T1", "expense", "20.00", "微信转账", "2026-12-09"),
            ("wxtransfer-T1-refund", "income", "20.00", "微信转账退还", "2026-12-09"),
        ])

    def test_returning_money_someone_sent_me_is_not_recorded(self):
        self.assertEqual(self.collect(
            (ts(9, 12), FRIEND, sent("T1", payer=FRIEND, receiver=ME)),
            (ts(9, 14), ME, samples.transfer_xml("4", transfer_id="T1", payer=FRIEND, receiver=ME)),
        ), [])

    def test_a_refund_whose_transfer_is_out_of_view_is_ignored(self):
        self.assertEqual(self.collect(
            (ts(9), FRIEND, samples.transfer_xml("4", transfer_id="T1", payer=ME, receiver=FRIEND)),
        ), [])

    def test_the_same_message_seen_twice_is_recorded_once(self):
        row = (ts(9), ME, sent("T1"))
        self.assertEqual(len(self.collect(row, row)), 1)


class AccountCandidatesTest(unittest.TestCase):
    def test_folder_name_without_its_four_hex_suffix_comes_first(self):
        path = r"D:\WeChat Files\xwechat_files\wxid_me0000000001_a1b2\db_storage\message\biz_message_0.db"
        self.assertEqual(account_candidates(path), ["wxid_me0000000001", "wxid_me0000000001_a1b2"])

    def test_folder_without_a_suffix_is_used_as_is(self):
        self.assertEqual(account_candidates("/x/someone/db_storage/message/biz_message_0.db"), ["someone"])

    def test_unknown_layout_gives_nothing(self):
        self.assertEqual(account_candidates(r"C:\tmp\biz_message_0.db"), [])


def chat_conn(conn=None):
    """和微信一样的聊天库结构：Name2Id + 每个会话一张表，表上有 (local_type, sort_seq) 索引。"""
    conn = conn or sqlite3.connect(":memory:")
    conn.execute("create table Name2Id(user_name text primary key, is_session integer)")
    for user in (ME, FRIEND, OTHER, GROUP):
        conn.execute("insert into Name2Id(user_name) values (?)", (user,))
    for chat in (FRIEND, GROUP):
        t = store.table_name(chat)
        conn.execute(
            f"create table {t}(local_id integer primary key autoincrement, server_id integer, local_type integer, "
            "sort_seq integer, real_sender_id integer, create_time integer, status integer, message_content)"
        )
        conn.execute(f"create index {t}_TYPE_SEQ on {t}(local_type, sort_seq)")
    conn.commit()
    return conn


def add(conn, chat, sender, create_time, content, local_type=store.TRANSFER_TYPE, compressed=True):
    t = store.table_name(chat)
    sender_id = conn.execute("select rowid from Name2Id where user_name = ?", (sender,)).fetchone()[0]
    value = zstandard.ZstdCompressor().compress(content.encode("utf-8")) if compressed else content
    conn.execute(
        f"insert into {t}(server_id, local_type, sort_seq, real_sender_id, create_time, status, message_content) "
        "values (?, ?, ?, ?, ?, ?, ?)",
        (create_time, local_type, create_time * 1000, sender_id, create_time, 2, value),
    )
    conn.commit()


class ReadTransferRowsTest(unittest.TestCase):
    def test_reads_only_transfers_after_since_from_every_chat_in_time_order(self):
        conn = chat_conn()
        self.addCleanup(conn.close)
        add(conn, FRIEND, ME, ts(9, 12), sent("T2"))
        add(conn, GROUP, OTHER, ts(9, 11), sent("T1", payer=OTHER), compressed=False)
        add(conn, FRIEND, FRIEND, ts(9, 13), "晚上吃什么", local_type=1)
        add(conn, FRIEND, ME, ts(8), sent("T0"))
        rows = store.read_transfer_rows(conn, ts(9, 0))
        self.assertEqual([(r[0], r[1]) for r in rows], [(ts(9, 11), OTHER), (ts(9, 12), ME)])
        self.assertIn("<transferid><![CDATA[T1]]>", rows[0][2])

    def test_knows_whether_an_account_is_in_this_database(self):
        conn = chat_conn()
        self.addCleanup(conn.close)
        self.assertTrue(store.user_exists(conn, ME))
        self.assertFalse(store.user_exists(conn, "wxid_nobody"))

    def test_a_database_without_the_name_table_is_reported(self):
        with self.assertRaises(store.StoreError):
            empty = sqlite3.connect(":memory:")
            self.addCleanup(empty.close)
            store.read_transfer_rows(empty, 0)

    def test_the_marker_is_how_sqlite_stores_the_transfer_type(self):
        conn = chat_conn()
        self.addCleanup(conn.close)
        add(conn, FRIEND, ME, ts(9), sent("T1"))
        self.assertEqual(conn.serialize().count(TRANSFER_MARK), 2)  # 表里一行 + 索引里一条


def reserved_conn():
    """和微信库一样每页最后留 80 字节保留区的空库：改文件头里的保留区大小，以及第 1 页的内容起点。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("pragma page_size = 4096")
    conn.execute("create table _t(x)")
    conn.execute("drop table _t")
    conn.commit()
    conn.execute("vacuum")
    data = bytearray(conn.serialize())
    conn.close()
    data[20] = RESERVE
    struct.pack_into(">H", data, 105, PAGE_SIZE - RESERVE)
    out = sqlite3.connect(":memory:")
    out.deserialize(bytes(data))
    return out


class FakeChat:
    """一个假的聊天分片。消息先加进内存库，再像微信（WCDB）那样落盘：
    commit() 把改动写成一批 WAL 帧；checkpoint() 写回主库，并马上换 salt、检查点序号加一，
    重置 WAL（旧帧还留在文件里）。微信开着的时候 WAL 一直在，所以一开始就写一个空的。"""

    def __init__(self, folder, name="message_1.db"):
        self.path = os.path.join(folder, name)
        self.conn = chat_conn(reserved_conn())
        self.salts = (1, 1)
        self.ckpt = 0
        self.disk = []  # WAL 文件里的帧（可能夹着上一代没被盖掉的）
        self.gen_len = 0  # 这一代写了几帧
        self.writes = 0
        self.write_main()
        self.write_wal()

    def _touch(self, path):
        self.writes += 1
        stamp = ts(9, 23) + self.writes
        os.utime(path, (stamp, stamp))

    def write_main(self):
        self.latest = self.conn.serialize()
        pages = range(0, len(self.latest), PAGE_SIZE)
        with open(self.path, "wb") as f:
            f.write(b"".join(encrypt_page(self.latest[i: i + PAGE_SIZE - RESERVE], i // PAGE_SIZE + 1) for i in pages))
        self._touch(self.path)

    def write_wal(self):
        with open(self.path + "-wal", "wb") as f:
            f.write(wal_bytes(self.disk, self.salts, ckpt=self.ckpt))
        self._touch(self.path + "-wal")

    def commit(self, pad=0):
        """一个事务：变了的页写成 WAL 帧，最后一帧是提交帧。pad 是多写几帧同样的页，用来凑帧数。"""
        new = self.conn.serialize()
        frames = []
        for i in range(0, len(new), PAGE_SIZE):
            page = new[i: i + PAGE_SIZE]
            if page != self.latest[i: i + PAGE_SIZE]:
                frames.append((i // PAGE_SIZE + 1, encrypt_page(page[: PAGE_SIZE - RESERVE], i // PAGE_SIZE + 1)))
        frames += [frames[0]] * pad
        for k, (pgno, enc) in enumerate(frames):
            frame = (pgno, len(new) // PAGE_SIZE if k == len(frames) - 1 else 0, enc, self.salts)
            if self.gen_len < len(self.disk):
                self.disk[self.gen_len] = frame
            else:
                self.disk.append(frame)
            self.gen_len += 1
        self.latest = new
        self.write_wal()

    def checkpoint(self, new_salts):
        self.write_main()
        self.salts = new_salts
        self.ckpt += 1
        self.gen_len = 0
        self.write_wal()


class TransferWatchTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        keys = os.path.join(self.dir, "all_keys.json")
        entry = {"enc_key": KEY.hex(), "salt": SALT.hex()}
        with open(keys, "w", encoding="utf-8") as f:
            json.dump({"message\\message_0.db": entry, "message\\message_1.db": entry}, f)
        self.config = {
            "db_path": os.path.join(self.dir, "biz_message_0.db"),
            "keys_path": keys,
            "key_name": "message\\biz_message_0.db",
            "me": ME,
        }
        self.chat = FakeChat(self.dir)
        self.now = 1000.0
        self.logs = []
        self.watch = self.make()

    def tearDown(self):
        self.chat.conn.close()
        shutil.rmtree(self.dir)

    def make(self, cls=TransferWatch):
        return cls(self.config, clock=lambda: self.now, log=self.logs.append)

    def ids(self, watch=None):
        return [i["external_id"] for i in (watch or self.watch).read(ts(8), tz=TZ8)]

    def send(self, tid, when):
        add(self.chat.conn, FRIEND, ME, when, sent(tid))

    def chatter(self, n=3, when=None):
        for k in range(n):
            add(self.chat.conn, FRIEND, FRIEND, (when or ts(9, 15)) + k, f"消息 {k}", local_type=1)

    def test_the_first_read_goes_through_the_whole_shard(self):
        self.send("T1", ts(9, 10))
        add(self.chat.conn, FRIEND, FRIEND, ts(9, 11), sent("T9", payer=FRIEND, receiver=ME))
        self.chat.write_main()
        self.assertEqual(self.ids(), ["wxtransfer-T1"])
        self.assertEqual(self.watch.full_scans, 1)

    def test_a_new_transfer_in_the_wal_is_picked_up(self):
        self.assertEqual(self.ids(), [])
        self.send("T1", ts(9, 10))
        self.chat.commit()
        self.assertEqual(self.ids(), ["wxtransfer-T1"])
        self.assertEqual(self.watch.full_scans, 2)

    def test_ordinary_chat_does_not_cause_a_full_read(self):
        self.send("T1", ts(9, 10))
        self.chat.commit()
        self.ids()
        self.chatter(5)
        self.chat.commit()
        self.chatter(5, ts(9, 16))
        self.chat.commit()
        self.assertEqual(self.ids(), ["wxtransfer-T1"])
        self.assertEqual(self.watch.full_scans, 1)

    def test_writing_back_to_the_main_file_does_not_cause_a_full_read(self):
        self.ids()
        self.chatter()
        self.chat.commit()
        self.ids()
        self.chat.checkpoint((2, 2))
        self.ids()
        self.chatter(2, ts(9, 16))
        self.chat.commit()
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.watch.full_scans, 1)

    def test_frames_written_and_written_back_between_two_looks_are_still_checked(self):
        self.ids()
        self.chatter()
        self.chat.commit()
        self.ids()  # 看过这一代的前几帧
        self.send("T1", ts(9, 10))
        self.chat.commit()  # 还没来得及看
        self.chat.checkpoint((2, 2))  # 微信就写回主库、重置了 WAL：这几帧还留在文件里
        self.assertEqual(self.ids(), ["wxtransfer-T1"])

    def test_unseen_frames_already_overwritten_force_a_full_read(self):
        self.ids()
        self.chatter(1)
        self.chat.commit()
        self.ids()
        seen = self.chat.gen_len
        self.send("T1", ts(9, 10))
        self.chat.commit(pad=20)  # 没来得及看
        self.chat.checkpoint((2, 2))
        self.chatter(1, ts(9, 12))
        self.chat.commit(pad=seen + 2)  # 新一代又写了一批，盖掉了上一代里没看过的开头几帧
        self.assertGreater(self.chat.gen_len, seen)
        self.assertEqual(self.ids(), ["wxtransfer-T1"])

    def test_reads_everything_again_every_ten_minutes_if_anything_was_written(self):
        self.ids()
        self.chatter()
        self.chat.commit()
        self.now += 599
        self.ids()
        self.assertEqual(self.watch.full_scans, 1)
        self.now += 2
        self.ids()
        self.assertEqual(self.watch.full_scans, 2)

    def test_an_untouched_shard_is_not_read_again(self):
        self.ids()
        self.now += 3600
        self.ids()
        self.assertEqual(self.watch.full_scans, 1)

    def test_several_write_backs_between_two_looks_force_a_full_read(self):
        # 两次查看之间微信重置了两次 WAL：中间那一代已经把转账那几帧盖掉了，补看也找不回来
        self.ids()
        self.send("T1", ts(9, 10))
        self.chat.commit()
        self.chat.checkpoint((2, 2))
        self.chatter(3)
        self.chat.commit(pad=40)
        self.chat.checkpoint((3, 3))
        self.assertEqual(self.ids(), ["wxtransfer-T1"])

    def test_a_wal_that_disappears_forces_a_full_read(self):
        self.ids()
        self.send("T1", ts(9, 10))
        self.chat.write_main()
        os.remove(self.chat.path + "-wal")  # 微信退出时写回主库、删掉 WAL
        self.assertEqual(self.ids(), ["wxtransfer-T1"])

    def test_asking_for_an_earlier_start_reads_again(self):
        self.watch.read(ts(9), tz=TZ8)
        self.watch.read(ts(8), tz=TZ8)
        self.assertEqual(self.watch.full_scans, 2)

    def test_a_broken_shard_is_retried_with_growing_pauses(self):
        with open(self.chat.path, "r+b") as f:
            f.write(b"x" * 16)  # 头 16 字节是 salt：对不上，解不了
        self.ids()
        self.ids()
        self.assertEqual(self.watch.full_scans, 1)  # 刚失败，先不重试
        self.assertFalse(self.watch.pending)  # 出错的重试有自己的间隔，不让常驻循环空转
        self.now += 1.5
        self.ids()
        self.assertEqual(self.watch.full_scans, 2)
        self.now += 1.5
        self.ids()
        self.assertEqual(self.watch.full_scans, 2)  # 第二次失败后要隔 2 秒
        self.assertEqual(len([line for line in self.logs if "读不了" in line]), 1)

    def test_a_read_that_races_with_a_write_is_tried_again_later(self):
        class Racy(TransferWatch):
            calls = 0

            def _sigs(self, path):
                Racy.calls += 1
                sig = super()._sigs(path)
                return sig + (Racy.calls,) if Racy.calls <= 2 else sig  # 第一次整库读的前后，文件看起来变了

        watch = self.make(Racy)
        self.send("T1", ts(9, 10))
        self.chat.write_main()
        self.assertEqual(self.ids(watch), [])
        self.assertTrue(watch.pending)
        self.now += 60
        self.assertEqual(self.ids(watch), ["wxtransfer-T1"])
        self.assertFalse(watch.pending)

    def test_a_new_shard_without_a_key_is_reported_once(self):
        newer = FakeChat(self.dir, "message_2.db")
        newer.conn.close()
        self.send("T1", ts(9, 10))
        self.chat.write_main()
        self.assertEqual(self.ids(), ["wxtransfer-T1"])
        self.assertEqual(self.ids(), ["wxtransfer-T1"])
        self.assertEqual(len([line for line in self.logs if "message_2.db" in line]), 1)

    def test_shards_untouched_within_the_window_are_skipped(self):
        old = FakeChat(self.dir, "message_0.db")
        old.conn.close()
        for path in (old.path, old.path + "-wal"):
            if os.path.exists(path):
                os.utime(path, (ts(1), ts(1)))
        self.ids()
        self.assertEqual(self.watch.full_scans, 1)

    def test_an_account_missing_from_the_database_is_reported(self):
        self.config["me"] = "wxid_nobody"
        watch = self.make()
        self.send("T1", ts(9, 10))
        self.chat.write_main()
        self.assertEqual(self.ids(watch), [])
        self.assertTrue(any("找不到自己的微信号" in line for line in self.logs))


if __name__ == "__main__":
    unittest.main()
