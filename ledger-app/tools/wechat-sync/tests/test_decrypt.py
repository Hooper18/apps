import struct
import unittest

from Crypto.Cipher import AES

from wxpay_sync.decrypt import (
    PAGE_SIZE,
    RESERVE,
    DecryptError,
    apply_wal,
    count_frames,
    decrypt_db,
    decrypt_main,
    decrypt_page,
    wal_committed,
    wal_frames,
    wal_header,
    wal_salt,
)

KEY = bytes(range(32))
SALT = b"S" * 16


def plain_pages(n):
    """造 n 个明文页：第 1 页带合法的 SQLite 头（页大小 4096、保留区 80）。"""
    pages = []
    for i in range(n):
        body = bytes([(i * 7 + j) % 251 for j in range(PAGE_SIZE - RESERVE)])
        if i == 0:
            head = bytearray(body)
            head[0:16] = b"SQLite format 3\x00"
            head[16:18] = struct.pack(">H", PAGE_SIZE)
            head[20] = RESERVE
            body = bytes(head)
        pages.append(body)
    return pages


def encrypt_page(body, pgno, key=KEY):
    """和微信库一样的页格式：AES-256-CBC，IV 放在保留区前 16 字节，第 1 页开头是 salt。"""
    iv = bytes([pgno % 256]) * 16
    reserve = iv + b"\x00" * (RESERVE - 16)
    if pgno == 1:
        enc = AES.new(key, AES.MODE_CBC, iv).encrypt(body[16:])
        return SALT + enc + reserve
    return AES.new(key, AES.MODE_CBC, iv).encrypt(body) + reserve


def encrypt_db(pages, key=KEY):
    return b"".join(encrypt_page(p, i + 1, key) for i, p in enumerate(pages))


def wal_bytes(frames, salts=(0x11111111, 0x22222222), ckpt=0):
    """frames: [(pgno, db_size_after_commit, encrypted_page, salts_or_None)]。ckpt 是文件头里的检查点序号。"""
    out = struct.pack(">IIIIII", 0x377F0682, 3007000, PAGE_SIZE, ckpt, salts[0], salts[1]) + b"\x00" * 8
    for pgno, dbsize, page, fsalts in frames:
        s1, s2 = fsalts or salts
        out += struct.pack(">IIII", pgno, dbsize, s1, s2) + b"\x00" * 8 + page
    return out


class DecryptDbTest(unittest.TestCase):
    def test_round_trip(self):
        pages = plain_pages(3)
        plain, stats = decrypt_db(encrypt_db(pages), KEY)
        self.assertEqual(len(plain), 3 * PAGE_SIZE)
        for i, body in enumerate(pages):
            got = plain[i * PAGE_SIZE:(i + 1) * PAGE_SIZE]
            self.assertEqual(got[: PAGE_SIZE - RESERVE], body)
        self.assertEqual(stats["pages"], 3)
        self.assertEqual(stats["wal_pages_applied"], 0)

    def test_wrong_key_raises_clear_error(self):
        enc = encrypt_db(plain_pages(2))
        with self.assertRaises(DecryptError):
            decrypt_db(enc, bytes(32))

    def test_truncated_file_raises(self):
        with self.assertRaises(DecryptError):
            decrypt_db(b"\x00" * 100, KEY)

    def test_salt_mismatch_raises_when_expected_salt_given(self):
        enc = encrypt_db(plain_pages(1))
        with self.assertRaises(DecryptError):
            decrypt_db(enc, KEY, expected_salt=b"X" * 16)
        decrypt_db(enc, KEY, expected_salt=SALT)  # 一致时不报错

    def test_wal_committed_frames_override_and_extend(self):
        pages = plain_pages(2)
        new2 = bytes([9]) * (PAGE_SIZE - RESERVE)
        new3 = bytes([8]) * (PAGE_SIZE - RESERVE)
        wal = wal_bytes([
            (2, 0, encrypt_page(new2, 2), None),
            (3, 3, encrypt_page(new3, 3), None),  # commit，库变成 3 页
        ])
        plain, stats = decrypt_db(encrypt_db(pages), KEY, wal=wal)
        self.assertEqual(len(plain), 3 * PAGE_SIZE)
        self.assertEqual(plain[PAGE_SIZE: 2 * PAGE_SIZE - RESERVE], new2)
        self.assertEqual(plain[2 * PAGE_SIZE: 3 * PAGE_SIZE - RESERVE], new3)
        self.assertEqual(stats["wal_pages_applied"], 2)

    def test_wal_uncommitted_and_stale_frames_are_ignored(self):
        pages = plain_pages(2)
        junk = bytes([7]) * (PAGE_SIZE - RESERVE)
        wal = wal_bytes([
            (2, 2, encrypt_page(bytes([9]) * (PAGE_SIZE - RESERVE), 2), None),  # 已提交
            (2, 0, encrypt_page(junk, 2), None),                                  # 没提交
            (2, 2, encrypt_page(junk, 2), (0xDEAD, 0xBEEF)),                      # 旧 salt
        ])
        plain, stats = decrypt_db(encrypt_db(pages), KEY, wal=wal)
        self.assertEqual(plain[PAGE_SIZE: 2 * PAGE_SIZE - RESERVE], bytes([9]) * (PAGE_SIZE - RESERVE))
        self.assertEqual(stats["wal_pages_applied"], 1)

    def test_empty_or_header_only_wal_is_fine(self):
        enc = encrypt_db(plain_pages(1))
        decrypt_db(enc, KEY, wal=b"")
        decrypt_db(enc, KEY, wal=wal_bytes([]))


class SplitDecryptTest(unittest.TestCase):
    """常驻同步把主库明文缓存起来，每次只叠 WAL：拆开的两步要和一次解完的结果一样。"""

    def test_main_then_wal_equals_decrypting_everything_at_once(self):
        pages = plain_pages(2)
        wal = wal_bytes([
            (2, 0, encrypt_page(bytes([9]) * (PAGE_SIZE - RESERVE), 2), None),
            (3, 3, encrypt_page(bytes([8]) * (PAGE_SIZE - RESERVE), 3), None),
            (2, 3, encrypt_page(bytes([6]) * (PAGE_SIZE - RESERVE), 2), None),  # 第二次提交又改了第 2 页
        ])
        enc = encrypt_db(pages)
        main = decrypt_main(enc, KEY)
        self.assertEqual(main, decrypt_db(enc, KEY)[0])
        self.assertEqual(apply_wal(main, wal, KEY), decrypt_db(enc, KEY, wal=wal))

    def test_without_committed_frames_the_main_plaintext_is_returned_as_is(self):
        main = decrypt_main(encrypt_db(plain_pages(2)), KEY)
        junk = encrypt_page(bytes([7]) * (PAGE_SIZE - RESERVE), 2)
        for wal in (None, b"", wal_bytes([]), wal_bytes([(2, 0, junk, None)])):
            plain, stats = apply_wal(main, wal, KEY)
            self.assertIs(plain, main)  # 不拷贝 86MB
            self.assertEqual(stats["wal_pages_applied"], 0)

    def test_a_wal_that_shrinks_the_database_drops_the_tail(self):
        pages = plain_pages(3)
        main = decrypt_main(encrypt_db(pages), KEY)
        wal = wal_bytes([(2, 2, encrypt_page(bytes([5]) * (PAGE_SIZE - RESERVE), 2), None)])
        plain, _ = apply_wal(main, wal, KEY)
        self.assertEqual(len(plain), 2 * PAGE_SIZE)
        self.assertEqual(plain[PAGE_SIZE: 2 * PAGE_SIZE - RESERVE], bytes([5]) * (PAGE_SIZE - RESERVE))

    def test_decrypt_main_checks_key_and_salt_like_before(self):
        enc = encrypt_db(plain_pages(1))
        with self.assertRaises(DecryptError):
            decrypt_main(enc, bytes(32))
        with self.assertRaises(DecryptError):
            decrypt_main(enc, KEY, expected_salt=b"X" * 16)


if __name__ == "__main__":
    unittest.main()


class WalFramesTest(unittest.TestCase):
    """常驻时按「这一代 WAL 的第几帧」往后看：新帧在哪、提交到哪、换代后上一代的帧还剩多少。"""

    def page(self, pgno, fill):
        return encrypt_page(bytes([fill]) * (PAGE_SIZE - RESERVE), pgno)

    def test_salt_and_checkpoint_number_of_a_wal(self):
        self.assertEqual(wal_salt(wal_bytes([], salts=(1, 2))), struct.pack(">II", 1, 2))
        self.assertEqual(wal_header(wal_bytes([], salts=(1, 2), ckpt=7)), (struct.pack(">II", 1, 2), 7))
        for junk in (None, b"", b"x" * 40):
            self.assertIsNone(wal_salt(junk))
            self.assertIsNone(wal_header(junk))

    def test_frames_of_one_generation_from_a_position(self):
        older = (9, 9)
        wal = wal_bytes([
            (2, 0, self.page(2, 1), None),
            (3, 3, self.page(3, 2), None),
            (4, 4, self.page(4, 3), older),  # 上一代留下来的帧，还没被盖掉
        ], salts=(1, 2))
        salt = wal_salt(wal)
        self.assertEqual([(i, pgno, size) for i, pgno, size, _ in wal_frames(wal, salt, 1)], [(1, 3, 3)])
        self.assertEqual(count_frames(wal, salt), 2)
        self.assertEqual(count_frames(wal, struct.pack(">II", *older), 2), 1)
        self.assertEqual(count_frames(wal, struct.pack(">II", *older), 1), 0)
        self.assertEqual(list(wal_frames(None, salt)), [])

    def test_committed_stops_before_an_unfinished_transaction(self):
        wal = wal_bytes([(2, 2, self.page(2, 1), None), (3, 0, self.page(3, 2), None)], salts=(1, 2))
        self.assertEqual(wal_committed(wal), 1)
        self.assertEqual(wal_committed(None), 0)

    def test_pages_come_back_as_stored_and_decrypt(self):
        enc = self.page(2, 7)
        wal = wal_bytes([(2, 2, enc, None)], salts=(1, 2))
        ((_, _, _, page),) = list(wal_frames(wal, wal_salt(wal)))
        self.assertEqual(page, enc)
        self.assertEqual(decrypt_page(page, 2, KEY)[: PAGE_SIZE - RESERVE], bytes([7]) * (PAGE_SIZE - RESERVE))
