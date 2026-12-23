"""Direct Windows Credential Manager access using Go-keyring's format
(target 'gemini:antigravity', UTF-8 blob), which Python's `keyring` doesn't match."""
import base64
import ctypes
import json
import secrets
from ctypes import wintypes

UNIFIED_TARGET = "gemini:antigravity-unified"
UNIFIED_USER = "antigravity-unified"
TARGET = "gemini:antigravity"
USER = "antigravity"
PREFIX = "go-keyring-base64:"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2

advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)


class CREDENTIAL(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


advapi32.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
advapi32.CredReadW.restype = wintypes.BOOL
advapi32.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIAL), wintypes.DWORD]
advapi32.CredWriteW.restype = wintypes.BOOL
advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
advapi32.CredDeleteW.restype = wintypes.BOOL
advapi32.CredFree.argtypes = [ctypes.c_void_p]


def _read_target(target_name):
    p = ctypes.POINTER(CREDENTIAL)()
    if not advapi32.CredReadW(target_name, CRED_TYPE_GENERIC, 0, ctypes.byref(p)):
        return None
    try:
        c = p.contents
        raw = bytes(bytearray(c.CredentialBlob[i] for i in range(c.CredentialBlobSize)))
    finally:
        advapi32.CredFree(p)
    # Windows Antigravity stores raw JSON; core expects the mac-style prefixed base64 form.
    for enc in ("utf-8", "utf-16-le"):
        try:
            s = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        if s.startswith("go-keyring-base64:"):
            return s
        if s.lstrip().startswith("{"):
            return PREFIX + base64.b64encode(s.encode("utf-8")).decode("ascii")
    return None


def read_token():
    # Prefer the new unified credential target; fall back to legacy target.
    tok = _read_target(UNIFIED_TARGET)
    if tok:
        return tok
    return _read_target(TARGET)


def _write_target(target_name, user_name, blob):
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = CREDENTIAL()
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target_name
    cred.UserName = user_name
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    if advapi32.CredWriteW(ctypes.byref(cred), 0):
        return True, ""
    return False, f"CredWrite({target_name}) failed: {ctypes.get_last_error()}"


def write_token(token):
    if token.startswith(PREFIX):
        blob = base64.b64decode(token[len(PREFIX):])
    else:
        blob = token.encode("utf-8")

    # Refresh writer_id so Antigravity detects external updates, without forcing
    # "unified": true on legacy OAuth client tokens (which causes unauthorized_client on refresh).
    unified_blob = blob
    try:
        data = json.loads(blob.decode("utf-8"))
        if isinstance(data, dict):
            data["writer_id"] = secrets.token_urlsafe(32)
            unified_blob = json.dumps(data, separators=(",", ":")).encode("utf-8")
    except Exception:
        pass

    ok, err = _write_target(UNIFIED_TARGET, UNIFIED_USER, unified_blob)
    if not ok:
        return False, err
    # Also update the legacy target so older builds remain in sync if present.
    _write_target(TARGET, USER, blob)
    return True, ""


def delete_token():
    ok_unified = bool(advapi32.CredDeleteW(UNIFIED_TARGET, CRED_TYPE_GENERIC, 0))
    ok_legacy = bool(advapi32.CredDeleteW(TARGET, CRED_TYPE_GENERIC, 0))
    return ok_unified or ok_legacy


def patch_core(core):
    core.get_current_keychain_token = read_token
    core.set_keychain_token = write_token
    core.delete_keychain_token = delete_token

