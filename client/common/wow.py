"""Read-only WoW VER 3 macro catalog and explicit companion export.

No game/native operations or import-time I/O. Keys are opaque, scoped AND
content-revision-bound: a changed macro must be explicitly selected again.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

MAX_CACHE_BYTES = 1024 * 1024
MAX_CACHES = 32
MAX_ENTRIES = 4096
MAX_NAME_BYTES = 128
MAX_BODY_BYTES = 16384
MAX_MACROS = 1024
_HEADER = re.compile(r'VER 3 ([0-9a-fA-F]{16}) "([^"\r\n]*)" "([0-9]{1,10})"')
_FIELDS = ("name", "scope", "character", "account", "saved_id", "icon", "body", "fingerprint")


class WowError(ValueError):
    """Invalid, stale, ambiguous, oversized or unsafe local macro input."""


def _safe(path: Path, root: Path) -> Path:
    """Refuse symlinks even when their targets happen to remain inside root."""
    try:
        parts = path.relative_to(root).parts
        current = root
        if root.is_symlink():
            raise WowError("Symlink install root refused.")
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise WowError("Symlink in game path refused.")
    except ValueError:
        raise WowError("Path outside selected install refused.") from None
    return path


def _read(path: Path, root: Path, limit: int) -> bytes:
    _safe(path, root)
    try:
        # Nonblocking/no-follow where available also refuses a swapped FIFO or
        # final-component symlink, without hanging before fstat can check it.
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise WowError("Expected a regular local file.")
            if before.st_size > limit:
                raise WowError("Local file exceeds read limit.")
            raw = stream.read(limit)
            after = os.fstat(stream.fileno())
            if (len(raw) != before.st_size or after.st_size != before.st_size
                    or after.st_mtime_ns != before.st_mtime_ns):
                raise WowError("Local file changed during read; retry the scan.")
        return raw
    except OSError:
        raise WowError("Cannot read selected local file.") from None


def _text(raw: bytes) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise WowError("Macro input must be UTF-8.") from None
    if any(ord(c) < 32 and c not in "\n\r\t" for c in text):
        raise WowError("Control characters in macro input.")
    return text


def _key(record: dict) -> str:
    raw = json.dumps([record[f] for f in _FIELDS], ensure_ascii=False,
                     separators=(",", ":")).encode("utf-8")
    return "wow3:" + hashlib.sha256(raw).hexdigest()


def _parse(raw: bytes, account: str, character: str = "") -> list[dict]:
    if len(raw) > MAX_CACHE_BYTES:
        raise WowError("Macro cache exceeds 1 MiB.")
    text = _text(raw).replace("\r\n", "\n")
    if "\r" in text:
        raise WowError("Unexpected carriage return.")
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    result, seen = [], set()
    pos = 0
    while pos < len(lines):
        match = _HEADER.fullmatch(lines[pos])
        if match is None:
            raise WowError("Expected strictly quoted VER 3 macro header.")
        saved_id, name, icon = match.groups()
        saved_id = saved_id.lower()
        if (not name or len(name.encode("utf-8")) > MAX_NAME_BYTES
                or any(ord(c) < 32 for c in name) or int(icon) > 0xFFFFFFFF):
            raise WowError("Invalid macro name or numeric icon.")
        if saved_id in seen:
            raise WowError("Duplicate scoped saved macro ID.")
        seen.add(saved_id)
        pos += 1
        start = pos
        while pos < len(lines) and lines[pos] != "END":
            pos += 1
        if pos == len(lines):
            raise WowError("Truncated macro body (missing END).")
        body = "\n".join(lines[start:pos])
        if len(body.encode("utf-8")) > MAX_BODY_BYTES:
            raise WowError("Macro body exceeds limit.")
        record = {"name": name, "scope": "character" if character else "account",
                  "character": character, "account": account, "saved_id": saved_id,
                  "icon": int(icon), "body": body,
                  "fingerprint": hashlib.sha256(body.encode("utf-8")).hexdigest()}
        record["key"] = _key(record)
        result.append(record)
        if len(result) > MAX_MACROS:
            raise WowError("Too many macros in cache.")
        pos += 1
    return result


def _root(install_root) -> Path:
    path = Path(os.path.abspath(os.fspath(install_root)))
    # Check ancestors too: export must never follow an implicit symlink.
    for ancestor in (path, *path.parents):
        if ancestor.is_symlink():
            raise WowError("Symlink install path refused.")
    if not path.is_dir():
        raise WowError("Select a WoW root containing .build.info and _forever_.")
    return path


def _selector(character: str) -> None:
    if not isinstance(character, str):
        raise WowError("Character selector must be a string.")
    if character and (len(character) > 512 or len(character.split("/")) != 3
                      or any(p in ("", ".", "..") for p in character.split("/"))
                      or "\\" in character or any(ord(c) < 32 for c in character)):
        raise WowError("Character selector must be account/realm/character.")


def scan_macros(install_root, character: str = "") -> dict:
    """Read <=32 caches, <=1 MiB each. Empty selector means ALL account caches.

    Selected character returns only that account's account + character macros.
    ``build`` is bounded .build.info text, not a claim about runtime compatibility.
    Directory discovery is bounded to 4096 entries and never follows symlinks.
    """
    _selector(character)
    root = _root(install_root)
    build = _text(_read(root / ".build.info", root, 65536))
    base = _safe(root / "_forever_" / "WTF" / "Account", root)
    if not base.is_dir():
        raise WowError("Missing _forever_/WTF/Account directory.")
    count = 0

    def children(path):
        nonlocal count
        result = []
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    count += 1
                    if count > MAX_ENTRIES:
                        raise WowError("Account discovery exceeds entry limit.")
                    if entry.is_dir(follow_symlinks=False):
                        result.append(Path(entry.path))
        except OSError:
            raise WowError("Cannot enumerate selected account directory.") from None
        return sorted(result)

    caches, characters = [], []
    for account in children(base):
        cache = account / "macros-cache.txt"
        if cache.exists() or cache.is_symlink():
            caches.append((cache, account.name, ""))
        for realm in children(account):
            for char in children(realm):
                selector = char.relative_to(base).as_posix()
                _selector(selector)
                characters.append(selector)
                cache = char / "macros-cache.txt"
                if cache.exists() or cache.is_symlink():
                    caches.append((cache, account.name, selector))
        if len(caches) > MAX_CACHES:
            raise WowError("Install has more than 32 macro caches.")
    if character and character not in characters:
        raise WowError("Selected character no longer exists.")
    records = []
    for path, account, selector in caches:
        if character:
            if account != character.split("/")[0] or selector not in ("", character):
                continue
        elif selector:
            continue
        records.extend(_parse(_read(path, root, MAX_CACHE_BYTES), account, selector))
    return {"root": str(root), "characters": sorted(characters), "macros": records, "build": build}


def resolve_macros(catalog: dict, keys6) -> list[dict | None]:
    """Resolve exactly six keys; None/empty slots are inert. Missing refs raise.

    Rescan before calling if current filesystem state is required. Export always
    rescans and compares full records, so caller-supplied/stale data is not trusted.
    """
    if not isinstance(keys6, (list, tuple)) or len(keys6) != 6:
        raise WowError("Exactly six macro slots are required.")
    index = {}
    try:
        for record in catalog["macros"]:
            key = record["key"]
            if key != _key(record) or key in index:
                raise WowError("Invalid or duplicate catalog key.")
            index[key] = record
        result = []
        for key in keys6:
            if key is None or key == "":
                result.append(None)
            elif not isinstance(key, str) or key not in index:
                raise WowError("Macro reference is missing or changed; select it again.")
            else:
                result.append(dict(index[key]))
        return result
    except (KeyError, TypeError):
        raise WowError("Invalid macro catalog.") from None


def lua_string(value: str) -> str:
    """Encode UTF-8 bytes as fixed-width Lua decimal escapes (never source)."""
    if not isinstance(value, str):
        raise WowError("Expected Lua data string.")
    return '"' + "".join("\\%03d" % b for b in value.encode("utf-8")) + '"'


def _data(records, character, general):
    rows = []
    for record in records:
        if record is None:
            rows.append("false")
        else:
            rows.append("{" + ",".join(field + "=" + lua_string(record[field])
                                        for field in ("key", "name", "body", "scope", "character", "account")) + "}")
    return ("-- Generated matching data only; macro bodies are never executable Lua.\n"
            "PortClaimDeckData={schema=1,character=" + lua_string(character)
            + ",general=" + lua_string(general) + ",slots={" + ",".join(rows) + "}}\n").encode("ascii")


def _atomic(path: Path, raw: bytes):
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".portclaim-", dir=path.parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _checked_bundle(install_root, records6, character, general):
    if general not in ("general", "say"):
        raise WowError("General destination must be general or say.")
    if not isinstance(records6, (list, tuple)) or len(records6) != 6:
        raise WowError("Exactly six macro slots are required.")
    catalog = scan_macros(install_root, character)
    try:
        keys = [record["key"] if record is not None else None for record in records6]
    except (KeyError, TypeError):
        raise WowError("Invalid macro records.") from None
    checked = resolve_macros(catalog, keys)
    if checked != list(records6):
        raise WowError("Macro records have changed; rescan and select again.")
    if len({r["account"] for r in checked if r is not None}) > 1:
        raise WowError("A companion export cannot mix different accounts.")
    root = Path(catalog["root"])
    dest = _safe(root / "_forever_" / "Interface" / "AddOns" / "PortClaimDeck", root)
    source = Path(__file__).resolve().parents[2] / "integrations" / "wow" / "PortClaimDeck"
    files = {name: _read(source / name, source, MAX_CACHE_BYTES)
             for name in ("PortClaimDeck.toc", "PortClaimDeck.lua")}
    files["Data.lua"] = _data(checked, character, general)
    receipt = {"schema": 2, "owner": "portclaim-wow-companion", "directory": str(dest),
               "character": character, "general": general, "reload_required": True,
               "selections": [{"key": r["key"], "fingerprint": r["fingerprint"]}
                              if r is not None else None for r in checked],
               "backup": None, "files": {n: hashlib.sha256(b).hexdigest() for n, b in files.items()}}
    return root, dest, files, receipt


def _json_unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise WowError("Duplicate companion receipt field.")
        result[key] = value
    return result


def _owned_installation(root: Path, dest: Path):
    """Do not replace unknown folders or externally changed companion files."""
    if not dest.exists():
        return {}, None
    previous = {"receipt.json": _read(dest / "receipt.json", root, 65536)}
    try:
        receipt = json.loads(previous["receipt.json"], object_pairs_hook=_json_unique)
        if (not isinstance(receipt, dict) or receipt.get("schema") != 2
                or receipt.get("owner") != "portclaim-wow-companion"
                or receipt.get("directory") != str(dest)
                or not isinstance(receipt.get("files"), dict)
                or set(receipt["files"]) != {"PortClaimDeck.toc", "PortClaimDeck.lua", "Data.lua"}):
            raise WowError("Existing companion folder has no recognized ownership receipt.")
        for name, digest in receipt["files"].items():
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                raise WowError("Invalid companion file receipt.")
            previous[name] = _read(dest / name, root, MAX_CACHE_BYTES)
            if hashlib.sha256(previous[name]).hexdigest() != digest:
                raise WowError("Existing companion files changed; refusing overwrite or mapped use.")
        return previous, receipt
    except (UnicodeError, ValueError, TypeError, RecursionError) as exc:
        if isinstance(exc, WowError):
            raise
        raise WowError("Invalid companion ownership receipt; refusing overwrite or mapped use.") from None


def verify_addon(install_root, records6, character: str = "", general: str = "general") -> bool:
    """Read-only mapped-session preflight: True or WowError, never write/repair.

    Revalidates current cache references, selected settings, receipt, generated
    Data.lua and BOTH source companion files. This verifies files ONLY: the user
    must /reload after export; it cannot attest which data the game has loaded.
    """
    root, dest, _, expected = _checked_bundle(install_root, records6, character, general)
    _, actual = _owned_installation(root, dest)
    if actual is None or any(actual.get(field) != expected[field] for field in (
            "schema", "owner", "directory", "character", "general", "selections", "files", "reload_required")):
        raise WowError("Companion export is missing or stale; export again, then /reload in game.")
    return True


def export_addon(install_root, records6, character: str = "", general: str = "general") -> dict:
    """Write ONLY own companion folder; unknown/modified installations refused.

    Returns a private receipt with selections/fingerprints, settings, hashes and
    backup path. Recognized, hash-matching prior owned files are backed up first.
    Data.lua is replaced atomically LAST; this is not a multi-file transaction.
    The receipt's reload_required is ALWAYS true, not game-loaded attestation.
    """
    root, dest, files, receipt = _checked_bundle(install_root, records6, character, general)
    previous, _ = _owned_installation(root, dest)
    try:
        dest.mkdir(parents=True, exist_ok=True)
        if previous:
            backup = dest / ("backup-" + uuid.uuid4().hex)
            backup.mkdir(mode=0o700)
            receipt["backup"] = str(backup)
            for name, raw in previous.items():
                _atomic(backup / name, raw)
        # Write inert data before changing companion code; interruption is fail closed.
        _atomic(dest / "Data.lua", b"PortClaimDeckData=nil\n")
        for name in ("PortClaimDeck.toc", "PortClaimDeck.lua"):
            _atomic(dest / name, files[name])
        _atomic(dest / "receipt.json", (json.dumps(receipt, indent=2) + "\n").encode())
        _atomic(dest / "Data.lua", files["Data.lua"])
    except OSError:
        raise WowError("Companion export failed; inspect its receipt/backup before retrying.") from None
    return receipt
