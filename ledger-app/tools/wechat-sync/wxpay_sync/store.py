"""从解密后的微信库里读消息。

· 付款库（biz_message_0.db）：只读「微信支付」服务号那一张表。
· 聊天库（message_N.db）：只按消息类型筛出转账消息，不读聊天文字（2026-11-15 用户同意的范围）。
"""

import hashlib
import sqlite3

import zstandard

PAY_USERNAME = "gh_3dfda90e39d6"  # 「微信支付」服务号，所有账号都一样
# 聊天里的「微信转账」消息：local_type = (2000 << 32) | 49（appmsg 49 类里的 2000 子类），2026-12-09 实测
TRANSFER_TYPE = (2000 << 32) | 49
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_MAX_MESSAGE_BYTES = 5_000_000


class StoreError(Exception):
    """库里找不到预期的表或列：多半是微信升级后改了结构。"""


def table_name(username: str = PAY_USERNAME) -> str:
    """微信 4.x 每个会话一张表，表名是 Msg_ + 会话用户名的 md5。"""
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def decode_content(value) -> str:
    """消息内容可能是明文字符串，也可能是 zstd 压缩的字节。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    data = bytes(value)
    if data[:4] == _ZSTD_MAGIC:
        try:
            data = zstandard.ZstdDecompressor().decompress(data, max_output_size=_MAX_MESSAGE_BYTES)
        except zstandard.ZstdError:
            return ""
    return data.decode("utf-8", "replace")


def open_plain(plain: bytes | bytearray) -> sqlite3.Connection:
    """把明文库字节直接载入内存库，磁盘上不落明文文件。

    微信的库是 WAL 模式（文件头第 18、19 字节是 2）。内存库没有 -wal 文件，
    原样载入会报 unable to open database file，所以把这两个字节改回 1（回滚日志模式）。
    WAL 里的内容在解密那一步已经合并进来了。

    传 bytearray 会被就地改这两个字节（省一次 86MB 的拷贝）；传 bytes 不会动它。
    """
    if len(plain) >= 20 and plain[18:20] == b"\x02\x02":
        buf = plain if isinstance(plain, bytearray) else bytearray(plain)
        buf[18:20] = b"\x01\x01"
        plain = buf
    conn = sqlite3.connect(":memory:")
    conn.deserialize(plain)
    return conn


def read_messages(conn: sqlite3.Connection, since_ts: int) -> list[tuple[int, str]]:
    """返回 create_time 大于 since_ts 的消息 [(时间戳, XML)]，按时间从早到晚。"""
    table = table_name()
    try:
        rows = conn.execute(
            f"select create_time, message_content from {table} where create_time > ? order by create_time, rowid",
            (since_ts,),
        ).fetchall()
    except sqlite3.Error as e:
        raise StoreError(f"读不到「微信支付」会话的表 {table}：{e}") from e
    return [(int(ct), decode_content(content)) for ct, content in rows]


def read_transfer_rows(conn: sqlite3.Connection, since_ts: int) -> list[tuple[int, str | None, str]]:
    """聊天库里 create_time 大于 since_ts 的转账消息 [(时间戳, 发送者微信号, XML)]，按时间从早到晚。

    每个会话一张 Msg_<md5> 表，都有 (local_type, sort_seq) 索引，按类型查很快（实测 232 张表共 3 毫秒）。
    发送者存的是 Name2Id 表的行号（real_sender_id），连表换成微信号。
    """
    try:
        conn.execute("select 1 from Name2Id limit 1").fetchall()
        tables = [
            name
            for (name,) in conn.execute(
                "select name from sqlite_master where type = 'table' and name glob 'Msg_[0-9a-f]*'"
            )
        ]
        rows = []
        for table in tables:
            rows += conn.execute(
                f"select m.create_time, n.user_name, m.message_content from [{table}] m "
                "left join Name2Id n on n.rowid = m.real_sender_id "
                "where m.local_type = ? and m.create_time > ?",
                (TRANSFER_TYPE, since_ts),
            ).fetchall()
    except sqlite3.Error as e:
        raise StoreError(f"聊天库的结构和预期不一样：{e}") from e
    rows.sort(key=lambda r: r[0])
    return [(int(ct), sender, decode_content(content)) for ct, sender, content in rows]


def user_exists(conn: sqlite3.Connection, username: str) -> bool:
    """这个微信号在不在这个库的 Name2Id 表里（用来确认哪个是自己）。"""
    try:
        return conn.execute("select 1 from Name2Id where user_name = ? limit 1", (username,)).fetchone() is not None
    except sqlite3.Error as e:
        raise StoreError(f"聊天库的结构和预期不一样：{e}") from e
