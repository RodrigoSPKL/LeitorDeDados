"""Read-only archive discovery and verified extraction for a flat data folder.

This module never moves or deletes source archives. The caller owns publication,
backups, recursive jobs and checkpoints. External extractors only see an empty
staging directory after every listed member has passed the path/type checks.
"""
from __future__ import annotations

import bz2
from dataclasses import dataclass
import errno
import gzip
import json
import lzma
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unicodedata
import zipfile
import zlib


MAX_MEMBERS = 100_000
MAX_LISTING_BYTES = 64 * 1024**2
CHUNK = 8 * 1024**2
# Office documents, ebooks and application packages are themselves ZIP-based
# final files. They must not be dismantled into XML or application internals.
_FINAL_CONTAINERS = frozenset((
    ".xlsx", ".xlsm", ".xltx", ".xltm", ".xlsb", ".docx", ".docm", ".dotx", ".dotm",
    ".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm", ".sldx", ".sldm",
    ".odt", ".ods", ".odp", ".odg", ".odf", ".ott", ".ots", ".otp", ".oxt",
    ".epub", ".jar", ".war", ".ear", ".apk", ".aab", ".ipa", ".appx", ".msix",
    ".vsix", ".nupkg", ".kmz", ".xpi", ".crx", ".svgz",
))
_PART_RAR = re.compile(r"(.+)\.part(\d+)\.rar\Z", re.I)
_PART_NUMBERED = re.compile(r"(.+\.(?:7z(?:-\d+)?|zip))\.(\d{3,})\Z", re.I)
_OLD_RAR = re.compile(r"(.+)\.r(\d{2,})\Z", re.I)
_SPLIT_ZIP = re.compile(r"(.+)\.z(\d{2,})\Z", re.I)
_FAMILY_PATTERNS = (("part_rar", _PART_RAR), ("numbered", _PART_NUMBERED),
                    ("old_rar", _OLD_RAR), ("split_zip", _SPLIT_ZIP))


class ArchiveBackendError(ValueError):
    def __init__(self, message, *, details=None):
        super().__init__(message)
        self.details = dict(details or {})


def _exception_details(error):
    """Keep technical coordinates/codes, never the damaged payload or SQL."""
    if isinstance(error, ArchiveBackendError):
        return dict(error.details)
    details = {"exception": type(error).__name__}
    if isinstance(error, OSError) and error.errno is not None:
        details.update(errno=error.errno, errno_name=errno.errorcode.get(error.errno, "UNKNOWN"))
    if isinstance(error, json.JSONDecodeError):
        details.update(json_position=error.pos, json_line=error.lineno, json_column=error.colno)
    if isinstance(error, UnicodeDecodeError):
        details.update(decode_start=error.start, decode_end=error.end, decode_encoding=error.encoding)
    if isinstance(error, (zipfile.BadZipFile, gzip.BadGzipFile)) and (
            str(error).startswith(("Bad CRC-32", "CRC check failed"))):
        details["reason"] = "crc_mismatch"
    if isinstance(error, NotImplementedError):
        details["reason"] = "unsupported_feature"
    return details


def _check_log_path(log_path, volumes=(), destination=None):
    if log_path.is_symlink() or any(parent.is_symlink() for parent in log_path.parents):
        raise ArchiveBackendError("O log nao pode ser gravado atraves de links.")
    if log_path.exists():
        _regular(log_path)
    if (destination is not None and log_path.absolute().is_relative_to(destination.absolute())
            or any(log_path.absolute() == volume.absolute() or log_path.exists() and log_path.samefile(volume)
                   for volume in volumes)):
        raise ArchiveBackendError("O log precisa ficar fora da extracao e nao pode substituir um volume.")


def _record_failure(log_path, error):
    """A full disk or broken diagnostic log must not hide the original failure."""
    try:
        _check_log_path(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as log:
            log.write(b"\nFailure details: " + json.dumps(error.details, ensure_ascii=True).encode("ascii") + b"\n")
            log.flush()
            os.fsync(log.fileno())
    except (OSError, ArchiveBackendError) as log_error:
        error.details["log_error"] = _exception_details(log_error)


@dataclass(frozen=True)
class ArchiveSet:
    archive: Path
    kind: str
    volumes: tuple[Path, ...]
    error: str | None = None


@dataclass(frozen=True)
class ArchiveMember:
    name: str
    is_dir: bool
    size: int


@dataclass(frozen=True)
class ArchiveManifest:
    archive_set: ArchiveSet
    members: tuple[ArchiveMember, ...]
    expanded_bytes: int
    backend: str
    tool: str | None = None
    native_format: str | None = None

    @property
    def archive(self):
        return self.archive_set.archive

    @property
    def volumes(self):
        return self.archive_set.volumes

    @property
    def kind(self):
        return self.archive_set.kind


def _regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ArchiveBackendError("Links e arquivos especiais nao sao entradas permitidas.")
    return info


def _signature(path):
    info = _regular(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _magic_kind(path):
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        with path.open("rb") as stream:
            header = stream.read(512)
    except OSError:
        return None
    if header.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "zip"
    if header.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if header.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if header.startswith(b"\x1f\x8b"):
        return "gzip"
    if header.startswith(b"BZh"):
        return "bzip2"
    if header.startswith(b"\xfd7zXZ\x00"):
        return "xz"
    if len(header) >= 262 and header[257:262] == b"ustar":
        return "tar"
    return None


def _family(name):
    """Classify one filename once, without directory scans or filesystem reads."""
    for key, pattern in _FAMILY_PATTERNS:
        match = pattern.fullmatch(name)
        if match:
            return key, match[1].casefold(), int(match[2])
    return None


def _ordinary_kind(path):
    name = path.name.casefold()
    if path.suffix.casefold() in _FINAL_CONTAINERS:
        return None
    if name.endswith(".rar"):
        return "rar"
    if name.endswith(".zip"):
        return "zip"
    if name.endswith(".7z"):
        return "7z"
    if name.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tbz2", ".tar.xz", ".txz")):
        return "tar"
    for suffix, kind in ((".gz", "gzip"), (".bz2", "bzip2"), (".xz", "xz")):
        if name.endswith(suffix):
            return kind
    return _magic_kind(path)


def _kind(path):
    family = _family(path.name)
    if family is not None:
        return {"part_rar": "rar", "numbered": "split", "old_rar": "rar", "split_zip": "zip"}[family[0]]
    return _ordinary_kind(path)


def recognized_archive(path):
    """Recognize named archives, known volume suffixes and common magic bytes."""
    return _kind(Path(path)) is not None


def _inspection_kind(item):
    """Confirm ordinary archive formats without reclassifying split volumes.

    Do this at inspection time, not for every filename during discovery. Keep
    the original set/name for checkpoints and backups. Compressed TAR wrappers
    have the outer compressor's signature and must keep their TAR reader.
    """
    if (len(item.volumes) != 1 or item.kind in ("split", "zip-split")
            or _family(item.archive.name) is not None
            or item.archive.suffix.casefold() in _FINAL_CONTAINERS):
        return item.kind
    detected = _magic_kind(item.archive)
    tar_wrappers = {"gzip": (".tar.gz", ".tgz"), "bzip2": (".tar.bz2", ".tbz", ".tbz2"),
                    "xz": (".tar.xz", ".txz")}
    if (item.kind == "tar" and detected in tar_wrappers
            and item.archive.name.casefold().endswith(tar_wrappers[detected])):
        return "tar"
    return detected or item.kind


def _numbered_group(pairs, kind, first):
    # Family membership and numeric suffixes were collected in the single
    # directory pass. Re-parsing every volume here made large sets costly.
    pairs = sorted(pairs, key=lambda pair: (pair[0], pair[1].name))
    numbers = [number for number, _ in pairs]
    error = None
    if not numbers or any(number != first + index for index, number in enumerate(numbers)):
        error = "Conjunto dividido incompleto, com parte inicial ausente, repetida ou lacuna."
    return ArchiveSet(pairs[0][1], kind, tuple(path for _, path in pairs), error)


def discover_sets(root, exclude_paths=()):
    """Return each volume set once; malformed sets carry a controlled error.

    Exclusions are explicit so the caller can inspect nested output even when
    its temporary directory is itself stored below the protected backup tree.
    """
    root = Path(root).absolute()
    excluded = tuple(Path(path).absolute() for path in exclude_paths)
    result = []

    def omitted(path):
        return any(path == item or path.is_relative_to(item) for item in excluded)

    if omitted(root):
        return result
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as error:
            raise ArchiveBackendError("Nao foi possivel percorrer uma pasta de origem.") from error
        directories, paths, file_entries = [], [], {}
        for entry in entries:
            path = current / entry.name
            if omitted(path):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if not getattr(entry, "is_junction", lambda: False)():
                        directories.append(path)
                else:
                    paths.append(path)
                    file_entries[path] = entry
            except OSError as error:
                raise ArchiveBackendError("Nao foi possivel conferir uma entrada de origem.") from error
        pending.extend(reversed(directories))
        used = set()
        names = {}
        families = {key: {} for key in ("part_rar", "numbered", "old_rar", "split_zip")}
        classifications = {}
        for candidate in paths:
            names.setdefault(candidate.name.casefold(), []).append(candidate)
            family = _family(candidate.name)
            classifications[candidate] = family
            if family is not None:
                key, prefix, number = family
                families[key].setdefault(prefix, []).append((number, candidate))
        for path in paths:
            if path in used:
                continue
            family = classifications[path]
            if family is not None and family[0] == "part_rar":
                item = _numbered_group(families["part_rar"][family[1]], "rar", 1)
            elif family is not None and family[0] == "numbered":
                item = _numbered_group(families["numbered"][family[1]], "split", 1)
            else:
                suffix, stem = path.suffix.casefold(), path.stem.casefold()
                old = family is not None and family[0] == "old_rar"
                split_zip = family is not None and family[0] == "split_zip"
                if old or suffix == ".rar" and stem in families["old_rar"]:
                    prefix = family[1] if old else stem
                    parts = _numbered_group(families["old_rar"][prefix], "rar", 0)
                    leaders = names.get(prefix + ".rar", [])
                    leader = leaders[0] if leaders else None
                    item = ArchiveSet(leader or parts.archive, "rar", tuple(leaders) + parts.volumes,
                                      parts.error or ("A parte inicial .rar esta ausente." if not leaders else
                                                      "Ha partes iniciais RAR com nomes equivalentes." if len(leaders) > 1 else None))
                elif split_zip or suffix == ".zip" and stem in families["split_zip"]:
                    prefix = family[1] if split_zip else stem
                    parts = _numbered_group(families["split_zip"][prefix], "zip-split", 1)
                    leaders = names.get(prefix + ".zip", [])
                    leader = leaders[0] if leaders else None
                    item = ArchiveSet(leader or parts.archive, "zip-split", parts.volumes + tuple(leaders),
                                      parts.error or ("A parte final .zip esta ausente." if not leaders else
                                                      "Ha partes finais ZIP com nomes equivalentes." if len(leaders) > 1 else None))
                else:
                    kind = _ordinary_kind(path)
                    if kind is None:
                        continue
                    item = ArchiveSet(path, kind, (path,))
            if any(volume in used for volume in item.volumes):
                continue
            used.update(item.volumes)
            # Windows DirEntry.stat reports st_nlink=0. Fresh _signature checks
            # in inspect/extract enforce nlink=1 before an extractor is invoked.
            if any(not stat.S_ISREG(file_entries[volume].stat(follow_symlinks=False).st_mode)
                   for volume in item.volumes):
                item = ArchiveSet(item.archive, item.kind, item.volumes, "Um volume e link ou arquivo especial.")
            result.append(item)
    return sorted(result, key=lambda item: item.archive.as_posix())


def _member_name(value, is_dir=False, *, allow_directory_suffixes=False):
    if not isinstance(value, str) or not value:
        raise ArchiveBackendError("Nome de membro invalido ou muito longo.")
    try:
        if len(value.encode("utf-8")) > 4096:
            raise ArchiveBackendError("Nome de membro invalido ou muito longo.")
    except UnicodeError as error:
        raise ArchiveBackendError("Nome de membro nao possui Unicode valido.") from error
    if any(ord(char) < 32 or ord(char) == 127 for char in value) or PureWindowsPath(value).drive:
        raise ArchiveBackendError("Caminho ou caracteres de controle inseguros no arquivo compactado.")
    value = value.replace("\\", "/")
    if value.startswith("/"):
        raise ArchiveBackendError("Caminho absoluto recusado no arquivo compactado.")
    while value.startswith("./"):
        value = value[2:]
    value = value.rstrip("/") if is_dir else value
    if value in ("", ".") and is_dir:
        return None
    parts = value.split("/")
    if value.startswith("/") or any(part in ("", ".", "..") or ":" in part for part in parts):
        raise ArchiveBackendError("Caminho absoluto ou travessia recusada no arquivo compactado.")
    ambiguous = [index for index, part in enumerate(parts) if part.endswith((" ", "."))]
    if ambiguous and (not allow_directory_suffixes or not is_dir and len(parts) - 1 in ambiguous):
        raise ArchiveBackendError("Nome ambiguo terminando em ponto ou espaco foi recusado.",
                                  details={"reason": "ambiguous_member_name", "member": value})
    if any(not parts[index].rstrip(" .") for index in ambiguous):
        raise ArchiveBackendError("Componente de pasta vazio ou ambiguo foi recusado.")
    device_names = (part.rstrip(" .") if allow_directory_suffixes else part for part in parts)
    if any(re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part, re.I) for part in device_names):
        raise ArchiveBackendError("Nome reservado de dispositivo foi recusado.")
    return "/".join(parts)


def _validate_members(raw, *, allow_directory_suffixes=False):
    members, explicit, paths = [], set(), {}
    for index, member in enumerate(raw):
        if index >= MAX_MEMBERS:
            raise ArchiveBackendError("O conjunto excede o limite de 100 mil membros.")
        if type(member.is_dir) is not bool or type(member.size) is not int or member.size < 0:
            raise ArchiveBackendError("Tipo ou tamanho de membro invalido.")
        name = _member_name(member.name, member.is_dir, allow_directory_suffixes=allow_directory_suffixes)
        if name is None:
            continue
        key = unicodedata.normalize("NFC", name).casefold()
        if key in explicit:
            raise ArchiveBackendError("Membros repetidos ou equivalentes foram recusados para evitar omissoes.")
        pieces = name.split("/")
        for end in range(1, len(pieces) + 1):
            path = "/".join(pieces[:end])
            canonical = unicodedata.normalize("NFC", path).casefold()
            directory = end < len(pieces) or member.is_dir
            if canonical in paths and paths[canonical] != (path, directory):
                raise ArchiveBackendError("Colisao entre arquivos e pastas ou entre nomes equivalentes.")
            paths[canonical] = (path, directory)
        explicit.add(key)
        members.append(ArchiveMember(name, member.is_dir, 0 if member.is_dir else member.size))
    return tuple(members)


def _rar_output_members(raw):
    """Use one native flat extraction only for incompatible directory names.

    Validate every original path before discarding its directories, then reject
    any collision between final basenames. File names are never sanitized or
    skipped. This avoids creating trailing-space directories on exFAT without
    repeating a solid archive's decompression once per member.
    """
    try:
        return _validate_members(raw), "unrar"
    except ArchiveBackendError as error:
        if error.details.get("reason") != "ambiguous_member_name":
            raise
    originals = _validate_members(raw, allow_directory_suffixes=True)
    files = [ArchiveMember(member.name.rsplit("/", 1)[-1], False, member.size)
             for member in originals if not member.is_dir]
    if not files:
        raise ArchiveBackendError("RAR com pastas incompativeis e sem arquivos regulares; original preservado.",
                                  details={"reason": "no_regular_files"})
    try:
        flattened = _validate_members(files)
    except ArchiveBackendError as error:
        raise ArchiveBackendError("A extracao plana do RAR teria nomes finais repetidos; original preservado.",
                                  details={"reason": "flat_member_collision"}) from error
    return flattened, "unrar-flat"


def _zip_members(archive):
    try:
        # Bound central-directory metadata before ZipFile loads it in memory.
        from .archives import _zip_preflight
        _zip_preflight(archive, MAX_MEMBERS)
        with zipfile.ZipFile(archive) as source:
            if len(source.infolist()) > MAX_MEMBERS:
                raise ArchiveBackendError("O ZIP excede o limite de membros.")
            result = []
            for info in source.infolist():
                if info.flag_bits & 1:
                    raise ArchiveBackendError("ZIP protegido por senha; originais preservados.")
                mode = info.external_attr >> 16
                if stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ArchiveBackendError("ZIP contem link ou arquivo especial.")
                result.append(ArchiveMember(info.filename, info.is_dir(), info.file_size))
            return result
    except ArchiveBackendError:
        raise
    except (ValueError, OSError, IndexError, RuntimeError, zipfile.BadZipFile, zipfile.LargeZipFile) as error:
        details = _exception_details(error)
        from .archives import ArchiveError
        if isinstance(error, ArchiveError):
            # These preflight messages are static strings owned by this project.
            details["format_error"] = str(error)
        raise ArchiveBackendError("Nao foi possivel listar o ZIP; confira integridade e formato.", details=details) from error


def _tar_members(archive):
    try:
        result = []
        with tarfile.open(archive, mode="r:*") as source:
            for member in source:
                if len(result) >= MAX_MEMBERS:
                    raise ArchiveBackendError("O TAR excede o limite de membros.")
                if not (member.isfile() or member.isdir()):
                    raise ArchiveBackendError("TAR contem link ou arquivo especial.")
                result.append(ArchiveMember(member.name, member.isdir(), member.size))
        return result
    except ArchiveBackendError:
        raise
    except (OSError, tarfile.TarError, EOFError) as error:
        raise ArchiveBackendError("Nao foi possivel listar o TAR; confira integridade e formato.",
                                  details=_exception_details(error)) from error


def _tail(stream):
    stream.flush()
    stream.seek(0, os.SEEK_END)
    stream.seek(max(0, stream.tell() - 4096))
    text = stream.read(4096).decode("utf-8", errors="replace")
    return "".join(char if char in "\n\t" or ord(char) >= 32 and ord(char) != 127 else "?" for char in text).strip()


def _run_listing(command, *, log_path=None):
    if log_path is not None:
        log_path = Path(log_path)
        _check_log_path(log_path)
    with tempfile.TemporaryFile() as listing, tempfile.TemporaryFile() as errors:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=listing, stderr=errors)
        listing_size = listing.tell()
        details = {"tool_exit_code": result.returncode}
        if log_path is not None:
            details["log"] = str(log_path)
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("ab") as log:
                    log.write(f"\nListing exit code: {result.returncode}\nSTDOUT (up to 64 MiB):\n".encode("ascii"))
                    listing.seek(0)
                    remaining = MAX_LISTING_BYTES
                    while remaining:
                        block = listing.read(min(CHUNK, remaining))
                        if not block:
                            break
                        log.write(block)
                        remaining -= len(block)
                    log.write(b"\nSTDERR (last 4096 bytes):\n" + _tail(errors).encode("utf-8") + b"\n")
                    log.flush()
                    os.fsync(log.fileno())
            except OSError as error:
                details["log_error"] = _exception_details(error)
                if result.returncode == 0 and listing_size <= MAX_LISTING_BYTES:
                    raise ArchiveBackendError("Nao foi possivel salvar o log da listagem; conjunto preservado.",
                                              details=details) from error
        if listing_size > MAX_LISTING_BYTES:
            raise ArchiveBackendError("A listagem do arquivo excede o limite de 64 MiB.", details=details)
        if result.returncode:
            details["diagnostic"] = _tail(errors) or _tail(listing)
            raise ArchiveBackendError("O descompactador nao conseguiu listar o conjunto; confira senha, partes e integridade.",
                                      details=details)
        listing.seek(0)
        return listing.read()


def _rar_members(item, *, log_path=None):
    if any(character in item.archive.name for character in "*?"):
        raise ArchiveBackendError("Nome de RAR com curinga foi recusado; renomeie o conjunto sem mudar as partes.")
    lsar, unrar = shutil.which("lsar"), shutil.which("unrar")
    if not lsar or not unrar:
        raise ArchiveBackendError("RAR exige lsar e unrar. No Ubuntu: sudo apt install unar unrar")
    try:
        data = json.loads(_run_listing([lsar, "-ja", "-nr", str(item.archive)], log_path=log_path))
    except (ValueError, UnicodeError) as error:
        if isinstance(error, ArchiveBackendError):
            raise
        raise ArchiveBackendError("A listagem JSON do RAR e invalida.", details=_exception_details(error)) from error
    if not isinstance(data, dict) or data.get("lsarError") or not str(data.get("lsarFormatName", "")).upper().startswith("RAR"):
        raise ArchiveBackendError("O arquivo nao foi reconhecido como RAR integro.")
    properties = data.get("lsarProperties", {})
    if not isinstance(properties, dict) or properties.get("XADVolumeScanningFailed"):
        raise ArchiveBackendError("O descompactador nao identificou todas as partes do RAR.")
    listed = properties.get("XADVolumes") or [str(item.archive)]
    if not isinstance(listed, list) or not all(isinstance(value, str) for value in listed):
        raise ArchiveBackendError("Lista de volumes RAR invalida.")
    volumes = []
    for name in listed:
        volume = Path(name)
        if not volume.is_absolute():
            volume = item.archive.parent / volume
        if volume.parent.resolve() != item.archive.parent.resolve():
            raise ArchiveBackendError("Um volume RAR aponta para fora da pasta do conjunto.")
        _regular(volume)
        volumes.append(volume.resolve())
    if set(volumes) != {path.resolve() for path in item.volumes}:
        raise ArchiveBackendError("Os volumes informados pelo RAR diferem das partes encontradas.")
    entries = data.get("lsarContents")
    if not isinstance(entries, list) or len(entries) > MAX_MEMBERS:
        raise ArchiveBackendError("Lista de membros RAR invalida ou grande demais.")
    members = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ArchiveBackendError("Membro RAR invalido.")
        if any(entry.get(key) for key in ("XADIsLink", "XADLinkDestination", "XADIsHardLink", "XADIsUnixSymlink",
                                         "XADIsFIFO", "XADIsCharacterDevice", "XADIsBlockDevice", "XADIsSocket", "XADIsEncrypted")):
            raise ArchiveBackendError("RAR contem senha, link ou arquivo especial.")
        mode = entry.get("XADPosixPermissions", 0)
        if type(mode) is not int or stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise ArchiveBackendError("Tipo de membro RAR nao permitido.")
        directory = bool(entry.get("XADIsDirectory"))
        members.append(ArchiveMember(entry.get("XADFileName"), directory, 0 if directory else entry.get("XADFileSize")))
    return members, unrar


def _seven_members(item, *, log_path=None, format_kind=None):
    tool = shutil.which("7zz") or shutil.which("7z")
    if not tool:
        raise ArchiveBackendError("7z ou ZIP dividido exige 7-Zip. No Ubuntu: sudo apt install 7zip")
    format_switch = ["-t7z"] if format_kind == "7z" else []
    raw = _run_listing([tool, "l", "-slt", "-sccUTF-8", "-spd", "-p-", *format_switch, "--", str(item.archive)],
                       log_path=log_path)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError as error:
        raise ArchiveBackendError("A listagem 7-Zip nao esta em UTF-8 valido.", details=_exception_details(error)) from error
    separator = re.search(r"(?m)^----------\r?$", text)
    if separator is None:
        raise ArchiveBackendError("O 7-Zip nao forneceu uma listagem tecnica de membros.")
    header, listing = text[:separator.start()], text[separator.end():]
    for value in re.findall(r"^Volumes = (\d+)\s*$", header, flags=re.M):
        if int(value) != len(item.volumes):
            raise ArchiveBackendError("O numero de volumes diverge das partes encontradas.")
    entries, record = [], {}
    for line in listing.splitlines() + [""]:
        if not line.strip():
            if record:
                entries.append(record)
                record = {}
            continue
        key, sep, value = line.partition(" = ")
        if not sep or key in record:
            raise ArchiveBackendError("A listagem tecnica 7-Zip possui campos ambiguos.")
        record[key] = value
    if len(entries) > MAX_MEMBERS:
        raise ArchiveBackendError("O conjunto excede o limite de membros.")
    members = []

    def refused(entry, message, reason, flag):
        details = {"reason": reason, "flag": flag}
        name = entry.get("Path")
        if (isinstance(name, str) and 0 < len(name.encode("utf-8")) <= 4096
                and not any(ord(char) < 32 or ord(char) == 127 for char in name)):
            details["member"] = name
        return ArchiveBackendError(message, details=details)

    for entry in entries:
        link = next((key for key, value in entry.items() if value and "link" in key.casefold()), None)
        if link is not None:
            flag = link if link in ("Symbolic Link", "Hard Link", "Link", "Links", "Copy Link") else "link_property"
            raise refused(entry, "7z contem link; conjunto recusado.", "link_member", flag)
        for flag, reason, message in (
                ("Encrypted", "encrypted_member", "7z contem membro protegido por senha; originais preservados."),
                ("Anti", "anti_item", "7z contem item de exclusao (Anti); conjunto recusado."),
                ("Alternate Stream", "alternate_stream", "7z contem fluxo alternativo; conjunto recusado.")):
            if entry.get(flag) == "+":
                raise refused(entry, message, reason, flag)
        attributes = entry.get("Attributes", "")
        unix = re.search(r"(?:^|\s)([bcpdls-])[rwxstST-]{9}(?:\s|$)", attributes)
        if unix and unix[1] not in ("d", "-"):
            raise refused(entry, "7z contem arquivo especial.", "special_member", "Attributes")
        directory = entry.get("Folder") == "+" or attributes.startswith("D") or bool(unix and unix[1] == "d")
        try:
            size = 0 if directory else int(entry["Size"])
        except (KeyError, ValueError) as error:
            raise ArchiveBackendError("Tamanho de membro 7z desconhecido.") from error
        members.append(ArchiveMember(entry.get("Path"), directory, size))
    return members, tool


def _compressed_name(archive, kind):
    ending = {"gzip": ".gz", "bzip2": ".bz2", "xz": ".xz"}[kind]
    name = archive.name[:-len(ending)] if archive.name.casefold().endswith(ending) else archive.name + ".extraido"
    return _member_name(name or "conteudo.extraido")


def _compressed_open(path, kind):
    return {"gzip": gzip.open, "bzip2": bz2.open, "xz": lzma.open}[kind](path, "rb")


def inspect_set(item, *, log_path=None):
    """Validate a complete archive set without changing sources or output."""
    if log_path is not None:
        log_path = Path(log_path)
        _check_log_path(log_path, item.volumes if isinstance(item, ArchiveSet) else ())
    try:
        return _inspect_set(item, log_path=log_path)
    except (ArchiveBackendError, OSError) as error:
        failure = error if isinstance(error, ArchiveBackendError) else ArchiveBackendError(
            "Nao foi possivel acessar o conjunto; originais preservados.", details=_exception_details(error))
        if log_path is not None:
            failure.details.setdefault("log", str(log_path))
            _record_failure(log_path, failure)
        if failure is error:
            raise
        raise failure from error


def _inspect_set(item, *, log_path=None):
    if not isinstance(item, ArchiveSet) or not item.volumes:
        raise ArchiveBackendError("Conjunto de arquivos invalido.")
    if item.error:
        raise ArchiveBackendError(item.error)
    signatures = {path: _signature(path) for path in item.volumes}
    if any(path.parent.resolve() != item.archive.parent.resolve() for path in item.volumes):
        raise ArchiveBackendError("Todos os volumes precisam estar na mesma pasta.")
    kind = _inspection_kind(item)
    tool = None
    native_format = None
    if kind == "zip":
        members, backend = _zip_members(item.archive), "zip"
    elif kind == "tar":
        members, backend = _tar_members(item.archive), "tar"
    elif kind == "rar":
        members, tool = _rar_members(item, log_path=log_path)
        members, backend = _rar_output_members(members)
    elif kind in ("7z", "split", "zip-split"):
        native_format = "7z" if kind == "7z" else None
        members, tool = _seven_members(item, log_path=log_path, format_kind=native_format)
        backend = "7zip"
    elif kind in ("gzip", "bzip2", "xz"):
        size = 0
        try:
            with _compressed_open(item.archive, kind) as stream:
                for block in iter(lambda: stream.read(CHUNK), b""):
                    size += len(block)
        except (OSError, EOFError, lzma.LZMAError, zlib.error) as error:
            raise ArchiveBackendError("Fluxo compactado corrompido; originais preservados.",
                                      details=_exception_details(error)) from error
        members = [ArchiveMember(_compressed_name(item.archive, kind), False, size)]
        backend = kind
    else:
        raise ArchiveBackendError("Formato de arquivo nao suportado.")
    members = _validate_members(members)
    if any(_signature(path) != signature for path, signature in signatures.items()):
        raise ArchiveBackendError("Um volume mudou durante a listagem.")
    return ArchiveManifest(item, members, sum(member.size for member in members), backend, tool, native_format)


def _copy(source, target, expected):
    written = 0
    with target.open("xb") as destination:
        while True:
            block = source.read(min(CHUNK, max(1, expected + 1 - written)))
            if not block:
                break
            written += len(block)
            if written > expected:
                raise ArchiveBackendError("Um membro expandiu alem do tamanho declarado.")
            destination.write(block)
        if written != expected:
            raise ArchiveBackendError("Um membro terminou antes do tamanho declarado.")
        destination.flush()
        os.fsync(destination.fileno())


def _output_file(destination, member):
    target = destination.joinpath(*member.name.split("/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    if member.is_dir:
        target.mkdir(exist_ok=True)
    return target


def _sync_extracted_file(path, before):
    # POSIX permits fsync on a read-only descriptor. Windows _commit needs a
    # writable descriptor, although this function never changes any file bytes.
    if os.name == "nt" and not before.st_ino:
        before = _regular(path)  # DirEntry's inode/link values are zero there.
    flags = (os.O_RDWR if os.name == "nt" else os.O_RDONLY)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags)
    try:
        current = os.fstat(descriptor)
        if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
                != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)):
            raise ArchiveBackendError("Um arquivo extraido mudou antes da sincronizacao.")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sync_output_directory(path):
    if os.name == "posix":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _verify_output(manifest, destination, *, sync_files=False):
    expected = {member.name: member.size for member in manifest.members if not member.is_dir}
    allowed_directories = {member.name for member in manifest.members if member.is_dir}
    for name in list(expected) + list(allowed_directories):
        allowed_directories.update("/".join(name.split("/")[:end]) for end in range(1, len(name.split("/"))))
    found, directories, pending = set(), [], [destination]
    while pending:
        current = pending.pop()
        directories.append(current)
        with os.scandir(current) as iterator:
            for entry in iterator:
                path = current / entry.name
                relative = path.relative_to(destination).as_posix()
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode) and not getattr(entry, "is_junction", lambda: False)():
                    if relative not in allowed_directories:
                        raise ArchiveBackendError("O descompactador criou uma pasta nao listada.")
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode):
                    # Cached Windows directory metadata does not contain a
                    # real link count. Keep its fresh regular-file check.
                    if os.name == "nt":
                        info = _regular(path)
                    if info.st_nlink != 1 or relative not in expected or info.st_size != expected[relative]:
                        raise ArchiveBackendError("Arquivo extraido ausente da listagem ou com tamanho divergente.")
                    found.add(relative)
                    if sync_files:
                        _sync_extracted_file(path, info)
                else:
                    raise ArchiveBackendError("A saida extraida contem links ou arquivos especiais.")
    if found != set(expected):
        raise ArchiveBackendError("A extracao nao produziu todos os arquivos listados.")
    # One flush per directory, not one per member. Payloads written by _copy
    # were already synchronized; native extractors need the explicit file sync.
    for path in reversed(directories):
        _sync_output_directory(path)
    _sync_output_directory(destination.parent)


def extract_set(manifest, destination, log_path):
    """Extract into an empty directory and verify every file before returning."""
    destination, log_path = Path(destination), Path(log_path)
    if not isinstance(manifest, ArchiveManifest):
        raise ArchiveBackendError("Manifesto de extracao invalido.")
    if (_validate_members(manifest.members) != manifest.members
            or manifest.expanded_bytes != sum(member.size for member in manifest.members)
            or manifest.archive not in manifest.volumes
            or manifest.native_format not in (None, "7z")
            or manifest.native_format is not None and manifest.backend != "7zip"):
        raise ArchiveBackendError("Manifesto de extracao inconsistente.")
    _check_log_path(log_path, manifest.volumes, destination)
    if destination.is_symlink() or destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise ArchiveBackendError("A pasta temporaria de extracao precisa estar vazia e sem links.")
    if any(parent.is_symlink() for parent in destination.parents):
        raise ArchiveBackendError("A pasta temporaria nao pode estar dentro de um link.")
    signatures = {path: _signature(path) for path in manifest.volumes}
    space_path = destination
    while not space_path.exists():
        space_path = space_path.parent
    if shutil.disk_usage(space_path).free < manifest.expanded_bytes:
        raise ArchiveBackendError("Espaco livre insuficiente para os tamanhos declarados.")
    destination.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    compression_method = None
    try:
        with log_path.open("ab") as log:
            if manifest.backend == "zip":
                by_name = {member.name: member for member in manifest.members}
                with zipfile.ZipFile(manifest.archive) as source:
                    for info in source.infolist():
                        compression_method = info.compress_type
                        normalized = _member_name(info.filename, info.is_dir())
                        if normalized is None:
                            continue
                        member = by_name.get(normalized)
                        if member is None or member.is_dir != info.is_dir() or not member.is_dir and member.size != info.file_size:
                            raise ArchiveBackendError("A listagem ZIP mudou antes da extracao.")
                        target = _output_file(destination, member)
                        if not member.is_dir:
                            with source.open(info) as stream:
                                _copy(stream, target, member.size)
            elif manifest.backend == "tar":
                by_name = {member.name: member for member in manifest.members}
                with tarfile.open(manifest.archive, mode="r:*") as source:
                    for info in source:
                        normalized = _member_name(info.name, info.isdir())
                        if normalized is None:
                            continue
                        member = by_name.get(normalized)
                        if member is None or not (info.isfile() or info.isdir()) or member.is_dir != info.isdir() or not member.is_dir and member.size != info.size:
                            raise ArchiveBackendError("A listagem TAR mudou antes da extracao.")
                        target = _output_file(destination, member)
                        if not member.is_dir:
                            with source.extractfile(info) as stream:
                                _copy(stream, target, member.size)
            elif manifest.backend in ("gzip", "bzip2", "xz"):
                member = manifest.members[0]
                with _compressed_open(manifest.archive, manifest.backend) as stream:
                    _copy(stream, _output_file(destination, member), member.size)
            else:
                if manifest.backend in ("unrar", "unrar-flat"):
                    operation = "e" if manifest.backend == "unrar-flat" else "x"
                    command = [manifest.tool, operation, "-cfg-", "-o-", "-p-", str(manifest.archive), str(destination) + os.sep]
                    environment = {key: value for key, value in os.environ.items() if key != "RAR"}
                elif manifest.backend == "7zip":
                    format_switch = ["-t7z"] if manifest.native_format == "7z" else []
                    command = [manifest.tool, "x", "-y", "-aoa", "-sccUTF-8", "-spd", "-p-", "-o" + str(destination),
                               *format_switch, "--", str(manifest.archive)]
                    environment = None
                else:
                    raise ArchiveBackendError("Descompactador do manifesto desconhecido.")
                result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=environment)
                if result.returncode:
                    raise ArchiveBackendError("A extracao falhou; originais e saida parcial preservados.",
                                              details={"tool_exit_code": result.returncode, "log": str(log_path)})
            log.write(b"\nExtraction finished; validating listed output.\n")
            log.flush()
            os.fsync(log.fileno())
        _verify_output(manifest, destination, sync_files=manifest.backend in ("unrar", "unrar-flat", "7zip"))
        if any(_signature(path) != signature for path, signature in signatures.items()):
            raise ArchiveBackendError("Um volume mudou durante a extracao; saida nao publicada.")
    except ArchiveBackendError as error:
        error.details.setdefault("log", str(log_path))
        _record_failure(log_path, error)
        raise
    except (OSError, EOFError, ValueError, RuntimeError, zipfile.BadZipFile, tarfile.TarError, lzma.LZMAError, zlib.error) as error:
        details = {"log": str(log_path), **_exception_details(error)}
        if compression_method is not None:
            details["compression_method"] = compression_method
        failure = ArchiveBackendError("Falha ao extrair ou conferir o conjunto; originais e parcial preservados.",
                                      details=details)
        _record_failure(log_path, failure)
        raise failure from error
