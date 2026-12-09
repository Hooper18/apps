"""微信转账：从电脑微信的聊天库里找出自己转出去的钱，记成支出（待确认）。

2026-12-09 用户定：自己转出去的记成支出（待确认），收到的不记；转出去又被退回的，再记一笔收入抵掉。
红包的消息里没有金额，记不了。

难处在于聊天库（message_N.db）比付款库大得多：实测一个分片 139MB，整库解一遍要 1 秒多，
常驻时不能每来一条聊天消息就整库解。所以：
  · 第一次、每隔 10 分钟（期间库变过才做）、以及发现可能有新转账时，才整库解一遍，按类型查出转账消息；
  · 平时只解 WAL 里新提交的那几页，数里面有几处 TRANSFER_MARK：转账消息的类型值在 SQLite 里
    就存成这 6 个字节（表里一份、类型索引里一份）。哪一页里比上次多了，就说明可能来了新转账，
    马上整库解一遍。多读几次没关系，漏掉才要紧。
微信（WCDB）的写法（2026-12-09 实测）：新消息先写进 -wal，几秒后写回主库，并立刻换 salt 重置 WAL，
上一代的帧还留在文件里、等新一代慢慢盖掉。所以要跟着 WAL 的「代」走：
  · 换了一代：上一代里没看过、还没被新一代盖掉的帧，补看一遍；
  · 可能漏看了（新一代已经盖过了没看过的位置、中间不止换了一代、WAL 不见了）：整库解一遍。
每隔 10 分钟的整库读是兜底：万一平时那套漏看了，最多晚 10 分钟。

只读：原库文件只读取、不修改；解密在内存里完成，磁盘上不落明文。只按消息类型筛，不读聊天文字。
出了问题只记日志（同一件事只记一次）、不抛异常：转账记不上不能耽误付款同步。
"""

import json
import os
import re
import sqlite3
import time
from datetime import datetime, tzinfo

from . import store
from .decrypt import (
    PAGE_SIZE,
    RESERVE,
    DecryptError,
    apply_wal,
    count_frames,
    decrypt_main,
    decrypt_page,
    wal_committed,
    wal_frames,
    wal_header,
)
from .parse import parse_transfer

TRANSFER_MARK = store.TRANSFER_TYPE.to_bytes(6, "big")
REFRESH_SECONDS = 600.0
MAX_RETRY_SECONDS = 300.0
_SHARD = re.compile(r"^message_(\d+)\.db$")
_ACCOUNT = re.compile(r"^(.+)_[0-9a-f]{4}$")
_USABLE = PAGE_SIZE - RESERVE  # 每页最后 80 字节是加密用的保留区，不数


def account_candidates(db_path: str) -> list[str]:
    """从库文件路径猜自己的微信号：路径是 …/<账号文件夹>/db_storage/…。

    账号文件夹名是「微信号_四位十六进制」，去掉后缀才是微信号（2026-12-09 对照库里的 Name2Id 核实过）；
    没有这种后缀就用文件夹名本身。返回候选，由库里的 Name2Id 表确认是哪一个。
    """
    parts = [p for p in re.split(r"[\\/]+", db_path) if p]
    if "db_storage" not in parts:
        return []
    i = len(parts) - 1 - parts[::-1].index("db_storage")
    if i == 0:
        return []
    folder = parts[i - 1]
    m = _ACCOUNT.match(folder)
    return [m.group(1), folder] if m else [folder]


def _item(external_id: str, type_: str, amount: str, merchant: str, note: str, create_time: int, tz):
    when = datetime.fromtimestamp(create_time, tz) if tz else datetime.fromtimestamp(create_time).astimezone()
    return {
        "external_id": external_id,
        "type": type_,
        "amount": amount,
        "currency": "CNY",
        "merchant": merchant,
        "method": "",
        "note": note,
        "price_amount": "",
        "price_currency": "",
        "date": when.strftime("%Y-%m-%d"),
        "occurred_at": when.isoformat(timespec="seconds"),
        "kind": "transfer",  # 只在本机用（日志里分开数），不发给后端
    }


def collect_transfers(rows, me: str, tz: tzinfo | None = None) -> list[dict]:
    """rows：[(时间戳, 发送者微信号, XML)]。返回要记的账：转出去的记支出，被退回的再记一笔收入。

    「自己转出去的」：发起转账的消息（子类型 1），收款人不是自己，并且付款人是自己；
    老版本的消息没有付款人字段，就看这条消息是不是自己发的。群里别人之间的转账、别人转给自己的，都不记。
    退还（子类型 4）只认这一批里记过支出的那几笔，按转账编号配对。
    """
    items = []
    memos: dict[str, str] = {}
    refunded: set[str] = set()
    for create_time, sender, xml in sorted(rows, key=lambda r: r[0]):
        t = parse_transfer(xml)
        if not t:
            continue
        tid = t["transfer_id"]
        if t["subtype"] == "1":
            if tid in memos or not me or t["receiver"] == me or (t["payer"] or sender) != me:
                continue
            memos[tid] = t["memo"]
            items.append(_item(f"wxtransfer-{tid}", "expense", t["amount"], "微信转账", t["memo"], create_time, tz))
        elif t["subtype"] == "4" and tid in memos and tid not in refunded:
            refunded.add(tid)
            note = t["memo"] or memos[tid]
            items.append(_item(f"wxtransfer-{tid}-refund", "income", t["amount"], "微信转账退还", note, create_time, tz))
    return items


def _marks(page) -> int:
    """一页里有几处转账类型值（只数内容区）。"""
    return page[:_USABLE].count(TRANSFER_MARK)


def _all_marks(image) -> dict[int, int]:
    """整个库每一页各有几处转账类型值：{页号: 个数}，没有的页不列。"""
    counts: dict[int, int] = {}
    n = len(TRANSFER_MARK)
    i = image.find(TRANSFER_MARK)
    while i != -1:
        if i % PAGE_SIZE + n <= _USABLE:
            pgno = i // PAGE_SIZE + 1
            counts[pgno] = counts.get(pgno, 0) + 1
        i = image.find(TRANSFER_MARK, i + n)
    return counts


def _read_file(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


class _Shard:
    """一个聊天分片（message_N.db）的状态。"""

    def __init__(self, name: str, path: str):
        self.name = name
        self.path = path
        self.key = b""
        self.salt = None
        self.rows = None  # 上次整库读出的转账消息；None = 还没读成过
        self.since = 0
        self.last_full = 0.0  # 上次整库读（或确认不用读）的时间
        self.full_sigs = None  # 上次整库读时主库和 WAL 的 (大小, 修改时间)
        self.pending = False  # 要再整库读一遍
        self.retry_at = 0.0
        self.failures = 0
        self.wal_sig = None  # 上次看 WAL 时它的 (大小, 修改时间)
        self.wal_salt = None  # 正在跟着的那一代 WAL
        self.wal_ckpt = 0
        self.seen = 0  # 这一代已经看过几帧
        self.counts: dict[int, int] = {}  # 页号 → 这一页最新版本里有几处转账类型值


class TransferWatch:
    """读转账。常驻时反复调 read()：平时只看 WAL 里新提交的页，必要时才整库解一遍。单次运行也用它。"""

    def __init__(self, config: dict, *, clock=time.monotonic, log=print, stat=os.stat, refresh: float = REFRESH_SECONDS):
        self._config = config
        self._clock = clock
        self._log = log
        self._stat = stat
        self._refresh = refresh
        self._shards: dict[str, _Shard] = {}
        self._said: set[str] = set()
        self._me: str | None = None
        self.full_scans = 0

    @property
    def pending(self) -> bool:
        """有分片刚才和微信的写入撞上了、没读成，应该马上再读一次。出错重试另有间隔，不算在这里。"""
        return any(s.pending and not s.failures for s in self._shards.values())

    def paths(self) -> list[str]:
        """常驻时要盯着的文件：每个聊天分片的主库和 WAL。"""
        out = []
        for _name, path in self._discover():
            out += [path, path + "-wal"]
        return out

    def read(self, since_ts: int, tz: tzinfo | None = None) -> list[dict]:
        """返回 since_ts 之后要记的转账（支出 / 退还的收入）。"""
        rows = []
        scanned = False
        shards = {}
        for name, path in self._discover():
            if not self._active(path, since_ts):
                continue  # 这段时间没动过的分片里不会有新转账
            shard = self._shards.get(name) or self._new_shard(name, path)
            if shard is None:
                continue
            shards[name] = shard
            self._update(shard, since_ts)
            if shard.rows is not None:
                scanned = True
                rows += [r for r in shard.rows if r[0] > since_ts]
        self._shards = shards
        if self._me is None:
            if scanned:
                guess = "、".join(self._candidates()) or "（从库文件路径猜不出来）"
                self._say(
                    f"找不到自己的微信号：聊天库里没有 {guess}。转账先不记；"
                    "可以在 config.json 里加一行 \"me\": \"自己的微信号\"。"
                )
            return []
        return collect_transfers(rows, self._me, tz)

    def _say(self, line: str) -> None:
        if line not in self._said:
            self._said.add(line)
            self._log(line)

    def _candidates(self) -> list[str]:
        me = self._config.get("me")
        return [me] if me else account_candidates(self._config["db_path"])

    def _discover(self) -> list[tuple[str, str]]:
        folder = os.path.dirname(self._config["db_path"])
        try:
            names = os.listdir(folder)
        except OSError:
            return []
        found = sorted((int(m.group(1)), name) for name in names if (m := _SHARD.match(name)))
        return [(name, os.path.join(folder, name)) for _, name in found]

    def _active(self, path: str, since_ts: int) -> bool:
        newest = None
        for p in (path, path + "-wal"):
            try:
                mtime = self._stat(p).st_mtime
            except OSError:
                continue
            newest = mtime if newest is None else max(newest, mtime)
        return newest is not None and newest >= since_ts

    def _key_name(self, name: str) -> str:
        # config 里的 key_name 是付款库的，比如 message\biz_message_0.db：换掉文件名就是这个分片的
        key_name = self._config.get("key_name", "")
        base = os.path.basename(self._config["db_path"])
        prefix = key_name[: len(key_name) - len(base)] if key_name.endswith(base) else ""
        return prefix + name

    def _load_key(self, shard: _Shard) -> bool:
        key_name = self._key_name(shard.name)
        try:
            with open(self._config["keys_path"], encoding="utf-8") as f:
                entry = json.load(f)[key_name]
            key = bytes.fromhex(entry["enc_key"])
            salt = bytes.fromhex(entry["salt"]) if entry.get("salt") else None
            if len(key) != 32:
                raise ValueError("密钥长度不对")
        except (OSError, KeyError, ValueError, TypeError) as e:
            self._say(f"聊天库 {shard.name} 没有能用的密钥（{key_name}：{e}），这个分片里的转账记不上；重新取一次密钥就好。")
            return False
        shard.key, shard.salt = key, salt
        return True

    def _new_shard(self, name: str, path: str) -> _Shard | None:
        shard = _Shard(name, path)
        return shard if self._load_key(shard) else None

    def _sigs(self, path: str):
        out = []
        for p in (path, path + "-wal"):
            try:
                st = self._stat(p)
                out.append((st.st_size, st.st_mtime_ns))
            except OSError:
                out.append(None)
        return tuple(out)

    def _update(self, shard: _Shard, since_ts: int) -> None:
        now = self._clock()
        if shard.pending:
            if now >= shard.retry_at:
                self._scan(shard, since_ts)
            return
        if shard.rows is None or since_ts < shard.since:
            self._scan(shard, since_ts)
            return
        if now - shard.last_full >= self._refresh:
            if self._sigs(shard.path) != shard.full_sigs:
                self._scan(shard, since_ts)  # 兜底：隔一阵整库读一遍，万一平时那套漏看了
                return
            shard.last_full = now  # 上次整库读完到现在库没变过，不用再读
        if self._look(shard):
            self._scan(shard, since_ts)

    def _fail(self, shard: _Shard, problem: str) -> None:
        shard.failures += 1
        shard.pending = True
        shard.retry_at = self._clock() + min(2.0 ** (shard.failures - 1), MAX_RETRY_SECONDS)
        self._say(f"聊天库 {shard.name} 读不了：{problem}。转账先记不上，过一会儿自动再试。")

    def _find_me(self, conn) -> str | None:
        for candidate in self._candidates():
            if store.user_exists(conn, candidate):
                return candidate
        return None

    def _scan(self, shard: _Shard, since_ts: int) -> None:
        """整库解一遍，按类型查出转账消息；再记下每页有几处转账类型值，给之后只看 WAL 用。"""
        self.full_scans += 1
        started = time.perf_counter()
        if not self._load_key(shard):  # 每次都重新取：密钥文件可能刚更新过
            self._fail(shard, "没有密钥")
            return
        before = self._sigs(shard.path)
        try:
            with open(shard.path, "rb") as f:
                raw = f.read()
        except OSError as e:
            self._fail(shard, f"读不到文件：{e}")
            return
        wal = _read_file(shard.path + "-wal")
        if self._sigs(shard.path) != before:
            # 读的时候微信正在写，读到的可能前后对不上：这次不算，马上再读
            shard.pending = True
            shard.retry_at = 0.0
            return
        try:
            image, _stats = apply_wal(decrypt_main(raw, shard.key, expected_salt=shard.salt), wal, shard.key)
            del raw
            counts = _all_marks(image)
            conn = store.open_plain(image)
            try:
                if conn.execute("pragma quick_check").fetchone()[0] != "ok":
                    raise DecryptError("解出来的库前后不一致")
                rows = store.read_transfer_rows(conn, since_ts)
                if self._me is None:
                    self._me = self._find_me(conn)
            finally:
                conn.close()
        except (DecryptError, store.StoreError, sqlite3.Error) as e:
            self._fail(shard, str(e))
            return
        first = shard.rows is None
        header = wal_header(wal)
        shard.rows, shard.since, shard.counts = rows, since_ts, counts
        shard.wal_salt, shard.wal_ckpt = header if header else (None, 0)
        shard.seen = wal_committed(wal)
        shard.wal_sig = before[1]
        shard.full_sigs = before
        shard.last_full = self._clock()
        shard.pending = False
        shard.failures = 0
        if first:
            self._log(f"聊天库 {shard.name}：整库读一遍 {time.perf_counter() - started:.1f} 秒，转账消息 {len(rows)} 条")

    def _look(self, shard: _Shard) -> bool:
        """看一眼 WAL 里新提交的帧。返回要不要整库读一遍。"""
        wal_path = shard.path + "-wal"
        try:
            st = self._stat(wal_path)
            sig = (st.st_size, st.st_mtime_ns)
        except OSError:
            sig = None
        if sig == shard.wal_sig:
            return False  # WAL 没变过
        wal = _read_file(wal_path)
        shard.wal_sig = sig
        header = wal_header(wal)
        if header is None:
            # WAL 不见了（或者头不对）：之前跟着的那一代里没看过的帧，可能已经写回主库了
            return shard.wal_salt is not None
        salt, ckpt = header
        if salt != shard.wal_salt:
            if shard.wal_salt is None or ckpt != (shard.wal_ckpt + 1) & 0xFFFFFFFF:
                return True  # 之前没有 WAL，或者中间不止换了一代：没看过的帧找不回来了
            if count_frames(wal, salt) > shard.seen:
                return True  # 新一代已经盖过了上一代里没看过的位置
            # 上一代里没看过的帧还在文件里（新一代还没写到那儿）：补看一遍
            hit, _ = self._examine(shard, wal_frames(wal, shard.wal_salt, shard.seen))
            shard.wal_salt, shard.wal_ckpt, shard.seen = salt, ckpt, 0
            if hit:
                return True
        hit, examined = self._examine(shard, wal_frames(wal, salt, shard.seen))
        shard.seen += examined
        return hit

    def _examine(self, shard: _Shard, frames) -> tuple[bool, int]:
        """按提交批次看帧：解出每一页、数转账类型值，比这一页上一个版本多就算「可能有新转账」。

        返回 (要不要整库读, 看了几帧)。最后一批还没提交的帧不看，等提交了下次再看。
        """
        hit = False
        examined = 0
        batch = []
        for _index, pgno, db_size, enc in frames:
            batch.append((pgno, enc))
            if not db_size:
                continue
            for pg, page in batch:
                n = _marks(decrypt_page(page, pg, shard.key))
                if n > shard.counts.get(pg, 0):
                    hit = True
                shard.counts[pg] = n
            examined += len(batch)
            batch = []
        return hit, examined
