"""Encrypted database access.

The database is encrypted with SQLCipher (AES-256). Its key is 32 random
bytes. On Windows it is kept in "<database>.key", itself encrypted with
Windows DPAPI, which ties it to your Windows account on this computer. On
macOS and Linux the key goes into the system keychain (macOS Keychain, or the
Secret Service: GNOME Keyring / KWallet) and "<database>.key" only says where.

What this protects against: the database file being read if it is copied
off the computer (backups, cloud sync, a lost drive, another user account).
What it can't protect against: software running as you on this computer
while you're signed in. Nothing at file level can.

If the key file is lost (for example after moving the data folder to another
PC or user), the data can't be decrypted; the app then sets the old file
aside and starts again.

An existing unencrypted database is converted in place the first time it is
opened.
"""

import ctypes
import hashlib
import os
import secrets
import sys
from ctypes import wintypes

import sqlcipher3 as _sqlite

Error = _sqlite.Error
DatabaseError = _sqlite.DatabaseError
Row = _sqlite.Row

PLAINTEXT_HEADER = b"SQLite format 3\x00"
_ENTROPY = b"MotorSense database key v1"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi(data, protect):
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32")
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = ([ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR if protect else ctypes.c_void_p,
                    ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                    ctypes.POINTER(_DATA_BLOB)])
    fn.restype = wintypes.BOOL
    data_in, _keep1 = _blob(data)
    entropy, _keep2 = _blob(_ENTROPY)
    out = _DATA_BLOB()
    CRYPTPROTECT_UI_FORBIDDEN = 0x1
    if not fn(ctypes.byref(data_in), None, ctypes.byref(entropy), None, None, CRYPTPROTECT_UI_FORBIDDEN,
              ctypes.byref(out)):
        raise OSError(ctypes.get_last_error(), "Windows DPAPI failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


class KeyMissing(Exception):
    pass


_KEYRING_MARK = b"keyring:"


_FILE_MARK = b"file:"


def _protect(key, db_path):
    """What goes into the .key file."""
    if sys.platform == "win32":
        return _dpapi(key, protect=True)
    account = hashlib.sha256(os.path.abspath(db_path).encode()).hexdigest()[:32]
    try:
        import keyring
        keyring.set_password("MotorSense", account, key.hex())
        return _KEYRING_MARK + account.encode()
    except Exception:
        # No keychain (a Linux session without GNOME Keyring / KWallet, or a headless test run):
        # keep the key in the file itself, readable only by you, like an SSH key.
        return _FILE_MARK + key.hex().encode()


def _unprotect(blob):
    if blob.startswith(_FILE_MARK):
        return bytes.fromhex(blob[len(_FILE_MARK):].decode())
    if blob.startswith(_KEYRING_MARK):
        import keyring
        value = keyring.get_password("MotorSense", blob[len(_KEYRING_MARK):].decode())
        if value is None:
            raise KeyMissing("the database key is no longer in the system keychain")
        return bytes.fromhex(value)
    return _dpapi(blob, protect=False)


def key_path(db_path):
    return db_path + ".key"


def get_key(db_path, create=True):
    path = key_path(db_path)
    if os.path.exists(path):
        with open(path, "rb") as f:
            return _unprotect(f.read())
    if not create:
        raise KeyMissing(path)
    key = secrets.token_bytes(32)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)     # owner-only where that exists
    with os.fdopen(fd, "wb") as f:
        f.write(_protect(key, db_path))
    os.replace(tmp, path)
    return key


def _key_pragma(key):
    return f"\"x'{key.hex()}'\""


def is_plaintext(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == PLAINTEXT_HEADER
    except OSError:
        return False


def migrate_plaintext(path):
    """Encrypt an existing unencrypted database in place."""
    key = get_key(path)
    tmp = path + ".encrypting"
    for p in (tmp, tmp + "-wal", tmp + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    conn = _sqlite.connect(path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute(f"ATTACH DATABASE ? AS enc KEY {_key_pragma(key)}", (tmp,))
        conn.execute("SELECT sqlcipher_export('enc')")
        conn.execute("DETACH DATABASE enc")
    finally:
        conn.close()
    check = _sqlite.connect(tmp)
    check.execute(f"PRAGMA key = {_key_pragma(key)}")
    check.execute("SELECT count(*) FROM sqlite_master").fetchone()
    check.close()
    os.replace(tmp, path)
    for p in (path + "-wal", path + "-shm"):
        if os.path.exists(p):
            os.remove(p)


def connect(path, readonly=False, timeout=30, check_same_thread=True):
    """Open (creating if needed) the encrypted database at path."""
    if readonly and not os.path.exists(path):
        raise FileNotFoundError(path)
    if is_plaintext(path):
        if readonly:   # leave conversion to the writer; read it as-is meanwhile
            return _sqlite.connect(f"file:{path}?mode=ro", uri=True, timeout=timeout,
                                   check_same_thread=check_same_thread)
        migrate_plaintext(path)
    existed = os.path.exists(path) and os.path.getsize(path) > 0
    key = get_key(path, create=not existed)
    target = f"file:{path}?mode=ro" if readonly else path
    conn = _sqlite.connect(target, uri=readonly, timeout=timeout, check_same_thread=check_same_thread)
    conn.execute(f"PRAGMA key = {_key_pragma(key)}")
    conn.execute("SELECT count(*) FROM sqlite_master").fetchone()   # raises DatabaseError on a wrong key
    return conn


def delete_database(path):
    """Remove the database, its journal files and its key."""
    for p in (path, path + "-wal", path + "-shm", key_path(path)):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


def query_frame(conn, sql, params=()):
    """Run a query into a pandas DataFrame (pandas' read_sql only supports the stdlib sqlite3)."""
    import pandas as pd
    cur = conn.execute(sql, params)
    columns = [d[0] for d in cur.description]
    return pd.DataFrame(cur.fetchall(), columns=columns)
