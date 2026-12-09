"""把电脑微信里的新付款（和自己转出去的转账）推到口袋记账的后端入口。

用法（在 tools/wechat-sync 目录下）：
    .venv\\Scripts\\python -m wxpay_sync.sync              # 正常同步
    .venv\\Scripts\\python -m wxpay_sync.sync --dry-run    # 只打印要发什么，不发、不动游标
    .venv\\Scripts\\python -m wxpay_sync.sync --since 2026-11-01   # 从这天起补发（付款和转账都补）
    .venv\\Scripts\\python -m wxpay_sync.sync --learn      # 把全部历史付款发去「学习商户归类」，不入账
    .venv\\Scripts\\python -m wxpay_sync.sync --watch      # 常驻：盯着微信的库文件，一有变化就同步

付款来自「微信支付」服务号的消息（biz_message_0.db）；转账来自聊天库（message_N.db，见 transfers.py）。
config.json 里写 "transfers": false 就只同步付款。
每天中午「微信支付」发来「昨日记账日报」，拿它和自动记上的付款、转账对一下，少了的记一笔
「微信对账差额」（待确认），见 recon.py。config.json 里写 "reconcile": false 就不对账；不记转账时也不对账。

只读：原库文件只读取、不修改；解密在内存里完成，磁盘上不落明文。
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, tzinfo

from . import store
from .decrypt import DecryptError, apply_wal, decrypt_main
from .parse import parse_daily_report, parse_pay_message
from .recon import day_start, describe as describe_recon, recon_item, reconcile_day
from .transfers import TransferWatch

# 每次都把游标之前这么久的付款重发一遍，由后端按交易号去重。
# 原因：电脑关机期间的付款是开机后才同步进本地库的，时间戳却是付款当时，可能早于游标。
OVERLAP_SECONDS = 7 * 24 * 3600
CHUNK = 50
# 已经被后端确认过（新入账或已存在）的交易号记在 state.json 里，下次不再重发。只留最近这么多个。
SENT_KEEP = 1000
# 第一次看到某天的「昨日记账日报」后，等这么久（秒）再对账：电脑刚开机时微信在补消息，
# 日报可能比那天的付款、转账先到本地库。
RECON_WAIT = 600
# state.json 里的对账记录只留最近这么多天：日报只在重发窗口（7 天）里读得到，再早的用不上。
RECON_KEEP_DAYS = 40
REQUIRED = ("db_path", "keys_path", "key_name")
REQUIRED_TO_SEND = ("endpoint", "token")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class SyncError(Exception):
    """同步失败，信息可以直接给人看。"""


def collect_payments(messages, tz: tzinfo | None = None) -> list[dict]:
    out = []
    for create_time, xml in messages:
        p = parse_pay_message(xml, create_time, tz=tz)
        if p:
            out.append(p)
    return out


def _local(create_time: int, tz: tzinfo | None) -> datetime:
    return datetime.fromtimestamp(create_time, tz) if tz else datetime.fromtimestamp(create_time).astimezone()


def collect_reports(messages, tz: tzinfo | None = None) -> list[dict]:
    """「昨日记账日报」→ 对账用的条目：kind 是 report，时间是收到日报的时间。不入账。"""
    out = []
    for create_time, xml in messages:
        r = parse_daily_report(xml, create_time, tz=tz)
        if r:
            out.append({**r, "kind": "report", "occurred_at": _local(create_time, tz).isoformat(timespec="seconds")})
    return out


def _reports_to_check(found: list[dict], read_from: int, read_from_t: int, tz: tzinfo | None) -> list[dict]:
    """读到的日报里能拿来对账的，按日期排，每天只留最后一条。

    日报说的那一天要整天都在这次读的范围里（付款和转账都是），不然少读的那几笔会被当成漏记。
    转账开始记之前的日子也就这样排除了：那时的转账没自动记，对了会把用户自己补记过的再记一遍。
    """
    floor = max(read_from, read_from_t)
    latest = {}
    for r in found:
        if r.get("kind") == "report" and day_start(r["date"], tz) > floor:
            latest[r["date"]] = r
    return [latest[d] for d in sorted(latest)]


def build_payload(payments: list[dict], source: str = "wechat") -> dict:
    keys = ("external_id", "amount", "currency", "merchant", "note", "date", "occurred_at", "type")
    return {"source": source, "items": [{k: p[k] for k in keys} for p in payments]}


def build_learn_payload(payments: list[dict]) -> dict:
    items = []
    for p in payments:
        if not p["merchant"]:
            continue
        item = {
            "merchant": p["merchant"],
            "date": p["date"],
            "amount": p["amount"],
            "currency": p["currency"],
        }
        if p["price_amount"] and p["price_currency"]:
            item["alt_amount"] = p["price_amount"]
            item["alt_currency"] = p["price_currency"]
        items.append(item)
    return {"mode": "learn", "items": items}


def http_post(url: str, token: str, payload: dict) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        raise SyncError(f"后端返回 HTTP {e.code}：{body}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise SyncError(f"连不上后端：{e}") from e
    except json.JSONDecodeError as e:
        raise SyncError("后端返回的不是 JSON") from e


def _stamp(item: dict) -> int:
    return int(datetime.fromisoformat(item["occurred_at"]).timestamp())


def _file_sigs(paths, stat) -> tuple:
    out = []
    for p in paths:
        try:
            st = stat(p)
            out.append((st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return tuple(out)


class MainCache:
    """常驻同步时记住主库文件解出来的明文。

    微信平时只往 -wal 里追加，主库文件要等它做检查点时才改。所以主库的大小和修改时间都没变，
    就直接用上次解好的明文、只叠 WAL：整库 86MB 解一遍约 0.5 秒，叠 WAL 只要几十毫秒。
    读的过程中文件变了就不缓存；为防万一，超过 max_age 秒也重新解一次。
    """

    def __init__(self, decrypt=decrypt_main, stat=os.stat, clock=time.monotonic, max_age: float = 600.0):
        self._decrypt = decrypt
        self._stat = stat
        self._clock = clock
        self._max_age = max_age
        self._sig = None
        self._plain = None
        self._at = 0.0

    def get(self, path: str, key: bytes, salt: bytes | None) -> bytes:
        def sig():
            st = self._stat(path)
            return (st.st_size, st.st_mtime_ns)

        before = sig()
        if self._plain is not None and before == self._sig and self._clock() - self._at < self._max_age:
            return self._plain
        with open(path, "rb") as f:
            raw = f.read()
        plain = self._decrypt(raw, key, expected_salt=salt)
        if sig() == before:
            self._sig, self._plain, self._at = before, plain, self._clock()
        else:
            self._sig = self._plain = None  # 读的时候微信正在改主库：这次照用，但不留着
        return plain


def _load_key(config: dict) -> tuple[bytes, bytes | None]:
    try:
        with open(config["keys_path"], encoding="utf-8") as f:
            entry = json.load(f)[config["key_name"]]
        key = bytes.fromhex(entry["enc_key"])
        salt = bytes.fromhex(entry["salt"]) if entry.get("salt") else None
    except (OSError, KeyError, ValueError) as e:
        raise SyncError(f"读不到密钥（{config['keys_path']} 里的 {config['key_name']}）：{e}") from e
    return key, salt


def open_wechat_db(config: dict, cache: MainCache | None = None):
    """读原库（和 WAL）→ 内存里解密 → 内存 SQLite 连接。

    cache 给了就复用上次解好的主库明文（常驻模式用）；不给就每次整库解。
    """
    key, salt = _load_key(config)
    cache = cache or MainCache()
    try:
        main_plain = cache.get(config["db_path"], key, salt)
    except OSError as e:
        raise SyncError(f"读不到微信库文件 {config['db_path']}：{e}") from e
    except DecryptError as e:
        raise SyncError(f"解密失败：{e}") from e
    wal = None
    try:
        with open(config["db_path"] + "-wal", "rb") as f:
            wal = f.read()
    except OSError:
        pass  # 没有 WAL 很正常
    conn = None
    try:
        plain, _stats = apply_wal(main_plain, wal, key)
        conn = store.open_plain(plain)
        if conn.execute("pragma quick_check").fetchone()[0] != "ok":
            raise DecryptError("带上 WAL 后库不一致")
        return conn
    except Exception as first:
        # WAL 正在被微信写入时可能读到半截，退一步只用主库文件。文件写完修改时间会再变，到时再读一次。
        if conn is not None:
            conn.close()
        if wal is None:
            raise SyncError(f"解密失败：{first}") from first
        try:
            return store.open_plain(main_plain)
        except Exception as second:
            raise SyncError(f"解密失败：{second}") from second


def _read_payments(open_db, config: dict, since_ts: int, tz: tzinfo | None) -> list[dict]:
    """打开库 → 读出付款和「昨日记账日报」（kind 为 report，对账用）→ 关库。

    连接一定要关：整个明文库都在内存里，常驻模式下不关会越攒越多。
    """
    try:
        conn = open_db(config)
        try:
            rows = store.read_messages(conn, since_ts)
            return collect_payments(rows, tz=tz) + collect_reports(rows, tz=tz)
        finally:
            conn.close()
    except (store.StoreError, DecryptError) as e:
        raise SyncError(str(e)) from e


class PaymentsCache:
    """常驻同步时记住上次从付款库读出的付款。

    常驻时聊天库每来一条消息都会触发一次同步，付款库却难得变一次：付款库和它的 WAL 都没变，
    就直接用上次读出的结果（这次起点更晚就从里面筛），连 WAL 都不用叠。
    读的过程中文件变了就不留；为防万一，超过 max_age 秒也重新读一次。
    """

    def __init__(self, config: dict, open_db=open_wechat_db, *, clock=time.monotonic, stat=os.stat, max_age: float = 600.0):
        self._config = config
        self._open_db = open_db
        self._clock = clock
        self._stat = stat
        self._max_age = max_age
        self._items = None
        self._sig = None
        self._since = 0
        self._tz = None
        self._at = 0.0

    def _sigs(self) -> tuple:
        db = self._config["db_path"]
        return _file_sigs((db, db + "-wal"), self._stat)

    def read(self, since_ts: int, tz: tzinfo | None = None) -> list[dict]:
        before = self._sigs()
        if (
            self._items is not None
            and before == self._sig
            and tz == self._tz
            and since_ts >= self._since
            and self._clock() - self._at < self._max_age
        ):
            return [p for p in self._items if _stamp(p) > since_ts]
        items = _read_payments(self._open_db, self._config, since_ts, tz)
        if self._sigs() == before:
            self._items, self._sig, self._since, self._tz, self._at = items, before, since_ts, tz, self._clock()
        else:
            self._items = None  # 读的时候微信正在写：这次照用，但不留着
        return items


def settled(transfers: TransferWatch, attempts: int = 3, pause: float = 0.5, sleep=time.sleep):
    """单次运行时读转账：撞上微信正在写聊天库就稍等再读，最多 attempts 次。"""

    def read(since_ts: int, tz: tzinfo | None = None) -> list[dict]:
        items = transfers.read(since_ts, tz)
        for _ in range(attempts - 1):
            if not transfers.pending:
                break
            sleep(pause)
            items = transfers.read(since_ts, tz)
        return items

    return read


def _load_state(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            s = json.load(f)
        state = {"start": int(s["start"]), "cursor": int(s["cursor"])}
        if s.get("transfer_start") is not None:
            state["transfer_start"] = int(s["transfer_start"])
        if isinstance(s.get("sent"), list):
            state["sent"] = [str(x) for x in s["sent"]]
        recon = s.get("recon")
        if isinstance(recon, dict):
            seen = recon.get("seen") if isinstance(recon.get("seen"), dict) else {}
            done = recon.get("done") if isinstance(recon.get("done"), list) else []
            if seen or done:
                state["recon"] = {"seen": {str(d): int(t) for d, t in seen.items()}, "done": [str(d) for d in done]}
        return state
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def _describe(p: dict) -> str:
    note = f"（{p['note']}）" if p["note"] else ""
    sign = "+" if p["type"] == "income" else ""
    return f"  {p['occurred_at'][:16].replace('T', ' ')}  {sign}¥{p['amount']}{note}  {p['merchant'] or '（无商户名）'}"


def _ago(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    if seconds < 3600:
        return f"{seconds / 60:.0f} 分钟"
    return f"{seconds / 3600:.1f} 小时"


def _written_at(item: dict, mtimes: dict, config: dict) -> float | None:
    """这一笔是什么时候写进电脑上的库的：付款看付款库和它的 WAL，转账看聊天库。取最晚的修改时间。"""
    own = (config["db_path"], config["db_path"] + "-wal")
    if item.get("kind") == "transfer":
        times = [t for p, t in mtimes.items() if p not in own]
    else:
        times = [mtimes[p] for p in own if p in mtimes]
    times = [t for t in times if t]  # 0 表示文件不存在
    return max(times) if times else None


def _breakdown(item: dict, written: float | None, start: float, ready: float, sent_at: float, done_at: float,
               server: dict | None) -> str:
    """把「付款 → 提醒发出」拆成几段，写进日志查时间花在哪。

    2026-12-09 用户要付完 3 秒内收到提醒，实测「付款后」4.6～9.5 秒。时间点依次是：付款（微信的时间只到秒）→
    电脑微信写进库（库文件的修改时间）→ 盯文件那边开始同步 → 读完库 → 收到后台回话（后台回话前已把提醒交给苹果）。
    server 是后台回话里的 timing（毫秒）：cold_boot_ms 只在这个后台实例接的第一个请求里有。
    """
    paid = _stamp(item)

    def gap(a: float, b: float) -> str:
        return f"+{max(0.0, b - a):.1f}"

    steps = ["付款"]
    if written is not None:
        steps += [f"微信写进电脑的库 {gap(paid, written)}", f"开始同步 {gap(written, start)}"]
    else:
        steps.append(f"开始同步 {gap(paid, start)}")
    steps.append(f"读库 {gap(start, ready)}")
    reply = f"后台回话 {gap(ready, done_at)}"
    if server:
        def sec(key: str) -> float:
            try:
                return float(server.get(key) or 0) / 1000
            except (TypeError, ValueError):
                return 0.0

        inner = []
        if server.get("cold_boot_ms") is not None:
            inner.append(f"冷启动 {sec('cold_boot_ms'):.1f}")
        detail = [f"查库写库 {sec('db_ms'):.1f}", f"推送 {sec('push_ms'):.1f}"]
        if sec("rate_ms"):
            detail.append(f"查汇率 {sec('rate_ms'):.1f}")
        inner.append(f"后台处理 {sec('total_ms'):.1f}：" + "、".join(detail))
        network = (done_at - sent_at) - sec("total_ms") - sec("cold_boot_ms")
        inner.append(f"网络 {max(0.0, network):.1f}")
        reply += "（" + "，".join(inner) + "）"
    steps.append(reply)
    return (
        "分段：" + " → ".join(steps)
        + f"；付款到提醒发出约 {max(0.0, done_at - paid):.1f} 秒（付款时间只到秒，第一段最多多算 1 秒）"
    )


def _check_config(config: dict, dry_run: bool = False) -> None:
    needed = REQUIRED if dry_run else REQUIRED + REQUIRED_TO_SEND
    missing = [k for k in needed if not config.get(k)]
    if missing:
        raise SyncError("config.json 缺少：" + "、".join(missing))


def run(
    config: dict,
    *,
    now: int | None = None,
    post=http_post,
    open_db=open_wechat_db,
    read_payments=None,
    read_transfers=None,
    dry_run: bool = False,
    since: int | None = None,
    learn: bool = False,
    reconcile: bool = False,
    tz: tzinfo | None = None,
    log=print,
    quiet_when_idle: bool = False,
    clock=time.time,
    trigger: dict | None = None,
) -> dict:
    """同步一次。

    read_payments / read_transfers 都是「(起点时间戳, 时区) → 条目列表」的函数：
    不给 read_payments 就用 open_db 现打开付款库读；不给 read_transfers 就不管转账。
    read_payments 读出的条目里 kind 为 report 的是「昨日记账日报」，不入账；reconcile 为真时拿它对账
    （要同时读转账才对：日报的支出里有转账）。
    trigger 是常驻时 watch 填的：这次是文件变了触发的，就有 start（开始同步的时间）和 mtimes（各文件的修改时间），
    记上了付款或转账时多写一行分段计时（_breakdown）。
    """
    _check_config(config, dry_run)
    now = int(time.time()) if now is None else now
    state_path = config.get("state_path") or os.path.join(HERE, "state.json")
    state = _load_state(state_path)

    if learn:
        payments = [p for p in _read_payments(open_db, config, 0, tz) if p.get("kind") != "report"]
        payload = build_learn_payload(payments)
        log(f"历史付款 {len(payments)} 笔，其中带商户名的 {len(payload['items'])} 笔")
        if dry_run:
            return {"found": len(payments), "sent": 0}
        learned = 0
        for i in range(0, len(payload["items"]), 500):
            result = post(config["endpoint"], config["token"], {"mode": "learn", "items": payload["items"][i:i + 500]})
            if not result.get("ok"):
                raise SyncError(f"后端拒绝了学习请求：{result.get('error')}")
            learned += int(result.get("learned", 0))
        log(f"学到 {learned} 条「商户 → 类目」")
        return {"found": len(payments), "sent": len(payload["items"]), "learned": learned}

    if state is None and since is None:
        # 第一次运行：从现在开始记，不把历史付款（和转账）灌进账本。
        state = {"start": now, "cursor": now}
        if read_transfers is not None:
            state["transfer_start"] = now
        if not dry_run:
            _save_state(state_path, state)
        what = "付款和转账" if read_transfers is not None else "付款"
        log(f"首次运行：起点定在现在，之前的{what}不入账。之后的{what}下次运行开始同步。")
        return {"found": 0, "sent": 0, "inserted": 0, "duplicates": 0}

    start = since if since is not None else state["start"]
    cursor = state["cursor"] if state else start
    read_from = max(start, cursor - OVERLAP_SECONDS) if since is None else since

    transfer_start = read_from_t = None
    if read_transfers is not None:
        known_start = state.get("transfer_start") if state else None
        if since is not None:
            transfer_start = since if known_start is None else min(since, known_start)
            read_from_t = since
        else:
            # 以前只同步付款的 state.json 里没有这一项：转账从现在开始记，之前的不灌进账本
            transfer_start = now if known_start is None else known_start
            read_from_t = max(transfer_start, cursor - OVERLAP_SECONDS)

    if read_payments is None:
        def read_payments(since_ts, zone):
            return _read_payments(open_db, config, since_ts, zone)

    found = read_payments(read_from, tz)
    read_done = clock()
    payments = [p for p in found if p.get("kind") != "report"]
    reconciling = reconcile and read_transfers is not None
    reports = _reports_to_check(found, read_from, read_from_t, tz) if reconciling else []

    if dry_run:
        transfers = read_transfers(read_from_t, tz) if read_transfers is not None else []
        what = f"{len(payments)} 笔付款" + (f"、{len(transfers)} 笔转账" if read_transfers is not None else "")
        log(f"找到 {what}（演练，不发送）：")
        for p in payments + transfers:
            log(_describe(p))
        for r in reports:  # 演练不等、不管对没对过：有日报就比给人看
            log(describe_recon(reconcile_day(r, payments + transfers), dry_run=True))
        return {"found": len(payments) + len(transfers), "sent": 0, "inserted": 0, "duplicates": 0}

    # 重发窗口里的大多上次已经发过、后端也确认过了：跳过，只发没见过的
    acknowledged = list(state.get("sent", [])) if state else []
    known = set(acknowledged)
    totals = {"inserted": 0, "duplicates": 0, "pushed": 0}
    sent: list[dict] = []
    recon = state.get("recon") if state else None
    seen = dict(recon["seen"]) if recon else {}  # 日报说的那天 → 第一次看到这份日报的时间
    done = list(recon["done"]) if recon else []  # 对过的日子
    posts: list[tuple[set, float, float, dict | None]] = []  # 每次请求：(发了哪几笔, 发出, 收到回话, 后台计时)

    def deliver(items):
        fresh = [p for p in items if p["external_id"] not in known]
        for i in range(0, len(fresh), CHUNK):
            chunk = fresh[i:i + CHUNK]
            ids = [p["external_id"] for p in chunk]
            sent_at = clock()
            result = post(config["endpoint"], config["token"], build_payload(chunk))
            done_at = clock()
            if not result.get("ok"):
                raise SyncError(f"后端拒绝了请求：{result.get('error')}")
            for k in totals:
                totals[k] += int(result.get(k, 0) or 0)
            acknowledged.extend(ids)
            known.update(ids)
            sent.extend(chunk)
            posts.append((set(ids), sent_at, done_at, result.get("timing")))

    def check(items):
        """对账。每天的日报第一次看到时只记下时间，过 RECON_WAIT 秒再比：等微信把那天的消息补齐。"""
        for r in reports:
            day = r["date"]
            if day in done:
                continue
            if now - seen.setdefault(day, now) < RECON_WAIT:
                continue
            result = reconcile_day(r, items)
            log(describe_recon(result))
            if result["diff_cents"] > 0:
                deliver([recon_item(result, tz)])
            done.append(day)
            del seen[day]

    def save(items):
        new_state = {
            "start": min(start, state["start"]) if state else start,
            "cursor": max([cursor] + [_stamp(p) for p in items]),
        }
        if transfer_start is not None:
            new_state["transfer_start"] = transfer_start
        elif state and "transfer_start" in state:
            new_state["transfer_start"] = state["transfer_start"]  # 这次没管转账：原样留着
        if acknowledged:
            new_state["sent"] = acknowledged[-SENT_KEEP:]
        oldest = (_local(now, tz).date() - timedelta(days=RECON_KEEP_DAYS)).isoformat()
        kept_seen = {d: t for d, t in sorted(seen.items()) if d >= oldest}
        kept_done = sorted({d for d in done if d >= oldest})
        if kept_seen or kept_done:
            new_state["recon"] = {"seen": kept_seen, "done": kept_done}
        # 常驻时聊天库每来一条消息都会触发一次同步：没有变化就不重写 state.json
        if new_state != state:
            _save_state(state_path, new_state)

    # 付款先发，再读转账：读聊天库有时要一两秒，不能让付款提醒等它
    deliver(payments)
    transfers = []
    transfers_done = read_done
    progress = payments  # 出错时已经发出去、可以记进游标的
    try:
        if read_transfers is not None:
            transfers = read_transfers(read_from_t, tz)
            transfers_done = clock()
            deliver(transfers)
            progress = payments + transfers
        if reconciling:
            check(progress)
    except Exception:
        save(progress)  # 发出去的记下来；没发出去的转账、没记上的对账差额下次再来
        raise
    save(progress)

    if sent or not quiet_when_idle:
        line = f"发送 {len(sent)} 笔：新入账 {totals['inserted']}，已存在 {totals['duplicates']}"
        parts = [
            f"{label} {n} 笔"
            for label, kind in (("转账", "transfer"), ("对账差额", "recon"))
            if (n := sum(1 for p in sent if p.get("kind") == kind))
        ]
        if parts:
            line += "（含" + "、".join(parts) + "）"
        newest = None
        if sent:
            line += f"，提醒 {totals['pushed']} 条"
            # 用户要付完几秒内就收到提醒：记下离最新那笔过了多久（微信的时间只精确到秒）。对账差额不是付款，不算
            newest = max((p for p in sent if p.get("kind") != "recon"), key=_stamp, default=None)
            if newest is not None:
                line += f"，付款后 {_ago(max(0.0, clock() - _stamp(newest)))}"
        log(line)
        if newest is not None and trigger and "start" in trigger:
            request = next((x for x in posts if newest["external_id"] in x[0]), None)
            if request is not None:
                ready = transfers_done if newest.get("kind") == "transfer" else read_done
                written = _written_at(newest, trigger.get("mtimes") or {}, config)
                log(_breakdown(newest, written, trigger["start"], ready, request[1], request[2], request[3]))
    return {
        "found": len(payments) + len(transfers),
        "sent": len(sent),
        "inserted": totals["inserted"],
        "duplicates": totals["duplicates"],
        "pushed": totals["pushed"],
    }


def watch(
    config: dict,
    *,
    run_once,
    mtime=os.path.getmtime,
    sleep=time.sleep,
    clock=time.time,
    log=print,
    poll: float = 0.25,
    settle: float = 0.15,
    min_gap: float = 1.0,
    heartbeat: float = 600.0,
    retry: float = 5.0,
    retry_max: float = 300.0,
    paths=None,
    max_loops: int | None = None,
    trigger: dict | None = None,
) -> None:
    """常驻：盯着的文件一变就同步一次。

    · paths     返回要盯着哪些文件的函数，每一圈都重新问（聊天库可能新开分片）；默认是付款库和它的 WAL
    · poll      每隔多久看一眼文件修改时间（只是读修改时间，很便宜）
    · settle    发现变化后等一小会儿再读，让微信把这一批写完
    · min_gap   两次同步之间至少隔这么久（库里还有别的消息，变得很勤）
    · heartbeat 文件一直没变也至少每隔这么久同步一次，兜底
    · retry     同步失败后隔多久重试（连续失败就翻倍，最多 retry_max），不用等文件再变或者心跳
    · trigger   给了就在每次同步前填好（同一个 dict，run_once 自己去读）：文件变了触发的，填 start（开始同步的时间）
                和 mtimes（各文件 → 修改时间），刚启动、心跳、重试、补跑那几次清空。查「付完多久收到提醒」用。
    run_once 返回真值表示这次没读全（比如读聊天库时撞上微信在写），隔 min_gap 再跑一次。
    2026-12-09 用户要「付完 3 秒内收到提醒」，poll / settle / min_gap 从 2 秒 / 1.5 秒 / 5 秒调到现在这样：
    配合 MainCache / PaymentsCache 每次同步只要零点几秒；读到写了一半的 WAL 会退回只用主库，等文件再变时补上。
    同步出错只记日志，不退出。
    """
    if paths is None:
        fixed = [config["db_path"], config["db_path"] + "-wal"]

        def paths():
            return fixed

    def stamp():
        out = []
        for p in paths():
            try:
                out.append((p, mtime(p)))
            except OSError:
                out.append((p, 0))
        return tuple(out)

    last_stamp = None
    last_run = None
    again = False
    failures = 0
    retry_at = None
    loops = 0
    while True:
        now = clock()
        current = stamp()
        changed = current != last_stamp
        due = last_run is None or now - last_run >= heartbeat
        waited = last_run is None or now - last_run >= min_gap
        retry_due = retry_at is not None and now >= retry_at
        if ((changed or again) and waited) or due or retry_due:
            by_change = changed and last_stamp is not None
            if by_change:
                sleep(settle)
                current = stamp()
            if trigger is not None:
                trigger.clear()
                if by_change:
                    trigger.update(start=clock(), mtimes=dict(current))
            again = False
            try:
                again = bool(run_once())
                failures = 0
                retry_at = None
            except Exception as e:  # 常驻进程不能因为一次意外就退出
                failures += 1
                retry_at = clock() + min(retry * 2 ** (failures - 1), retry_max)
                if isinstance(e, SyncError):
                    log(f"失败：{e}")
                else:
                    log(f"意外错误：{type(e).__name__}: {e}")
            last_stamp = current
            last_run = clock()
        loops += 1
        if max_loops is not None and loops >= max_loops:
            return
        sleep(poll)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="把电脑微信里的微信支付付款和转账同步到口袋记账")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--dry-run", action="store_true", help="只打印，不发送，不动游标")
    ap.add_argument("--since", help="从这一天起（YYYY-MM-DD），覆盖起点")
    ap.add_argument("--learn", action="store_true", help="把历史付款发去学习商户归类，不入账")
    ap.add_argument("--watch", action="store_true", help="常驻：盯着微信的库文件，一有变化就同步")
    args = ap.parse_args(argv)

    log_path = os.path.join(HERE, "sync.log")

    def log(line: str) -> None:
        print(line)
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now().isoformat(timespec='seconds')} {line}\n")
        except OSError:
            pass

    try:
        try:
            with open(args.config, encoding="utf-8") as f:
                config = json.load(f)
        except (OSError, ValueError) as e:
            raise SyncError(f"读不到配置文件 {args.config}：{e}") from e
        since = None
        if args.since:
            try:
                since = int(datetime.strptime(args.since, "%Y-%m-%d").astimezone().timestamp())
            except ValueError as e:
                raise SyncError("--since 要写成 YYYY-MM-DD") from e
        transfers = TransferWatch(config, log=log) if config.get("transfers", True) else None
        reconcile = transfers is not None and bool(config.get("reconcile", True))
        if args.watch:
            if args.dry_run or args.learn or since is not None:
                raise SyncError("--watch 不能和 --dry-run / --learn / --since 一起用")
            _check_config(config)
            log("开始盯着微信的库文件，变了就同步。Ctrl+C 退出。")
            cache = MainCache()  # 主库没变就不再整库解密
            payments = PaymentsCache(config, lambda cfg: open_wechat_db(cfg, cache=cache))  # 付款库没变就不再读
            trigger: dict = {}  # watch 每次同步前填好，run 拿来记分段计时

            def run_once():
                run(
                    config,
                    log=log,
                    quiet_when_idle=True,
                    read_payments=payments.read,
                    read_transfers=transfers.read if transfers else None,
                    reconcile=reconcile,
                    trigger=trigger,
                )
                return transfers is not None and transfers.pending

            def paths():
                own = [config["db_path"], config["db_path"] + "-wal"]
                return own + (transfers.paths() if transfers else [])

            try:
                watch(config, run_once=run_once, log=log, paths=paths, trigger=trigger)
            except KeyboardInterrupt:
                log("已停止。")
            return 0
        run(
            config,
            dry_run=args.dry_run,
            since=since,
            learn=args.learn,
            log=log,
            read_transfers=settled(transfers) if transfers else None,
            reconcile=reconcile,
        )
        return 0
    except SyncError as e:
        log(f"失败：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
