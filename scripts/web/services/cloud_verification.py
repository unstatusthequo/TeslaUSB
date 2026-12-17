from __future__ import annotations

import json
import stat
import subprocess
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import yaml


@dataclass(frozen=True)
class CloudSettings:
    provider: str
    remote_path: str
    delete_unsynced: bool | None
    valid: bool = True

    @property
    def allow_unverified_cleanup(self) -> bool:
        if self.delete_unsynced is None:
            return self.provider == ""
        return self.delete_unsynced


_settings_cache: tuple[bytes, CloudSettings] | None = None


def cloud_settings() -> CloudSettings:
    """Use the same live destination for sync, verification and retention."""
    from config import CONFIG_YAML
    global _settings_cache
    try:
        data = Path(CONFIG_YAML).read_bytes()
        digest = sha256(data).digest()
        cached = _settings_cache
        if cached and cached[0] == digest:
            return cached[1]
        settings = parse_cloud_settings(data.decode())
        _settings_cache = digest, settings
        return settings
    except (OSError, ValueError, yaml.YAMLError):
        return CloudSettings("", "", False, valid=False)


class _CloudSettingsLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        # PyYAML otherwise lets a second key silently override protection.
        seen = set()
        for key, value in node.value:
            if key.value in ("cloud_archive", "provider", "remote_path", "delete_unsynced"):
                if key.value in seen:
                    raise ValueError("Duplicate cloud setting")
                seen.add(key.value)
            if (key.value == "delete_unsynced" and value.tag == "tag:yaml.org,2002:bool"
                    and value.value.lower() not in ("true", "false")):
                raise ValueError("Use true, false or null for delete_unsynced")
        return super().construct_mapping(node, deep=deep)


def parse_cloud_settings(text: str) -> CloudSettings:
    config = yaml.load(text, Loader=_CloudSettingsLoader)
    if not isinstance(config, dict) or not isinstance(config.get("cloud_archive"), dict):
        raise ValueError("Invalid cloud settings")
    cloud = config["cloud_archive"]
    provider = cloud.get("provider")
    remote_path = cloud.get("remote_path", "TeslaUSB")
    policy = cloud.get("delete_unsynced")
    if (not isinstance(provider, str) or provider != provider.strip()
            or not isinstance(remote_path, str)):
        raise ValueError("Invalid destination")
    return CloudSettings(provider, remote_path, None if policy is None else policy is True)


class SourceChanged(Exception):
    pass


class VerificationError(Exception):
    pass


class ListingUnavailable(VerificationError):
    pass


def file_stamp(path: Path) -> list[int]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise SourceChanged("Expected a regular file")
    return [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino]


def _component(name: str) -> None:
    if name in ("", ".", "..") or any(c in name for c in "\r\n\\/"):
        raise SourceChanged("Unsafe file name")


@dataclass(frozen=True)
class Source:
    key: str
    root: Path
    prefix: str
    files: dict[str, list[int]]

    @classmethod
    def capture(cls, path: str, key: str) -> Source:
        folder, name = key.split("/", 1)
        _component(folder)
        _component(name)
        local = Path(path)
        if local.name != name or local.is_symlink() or local.parent.is_symlink():
            raise SourceChanged("Unexpected source path")
        if folder == "ArchivedClips":
            return cls(key, local.parent, folder, {name: file_stamp(local)})

        files = {}

        def visit(directory):
            for child in directory.iterdir():
                _component(child.name)
                if stat.S_ISDIR(child.lstat().st_mode):
                    visit(child)
                else:
                    files[child.relative_to(local).as_posix()] = file_stamp(child)

        visit(local)
        if not any(n.lower().endswith((".mp4", ".ts")) for n in files):
            raise SourceChanged("Waiting for video")
        return cls(key, local, key, files)

    @property
    def size(self):
        return sum(stamp[0] for stamp in self.files.values())

    def changed(self, prior, names):
        # FAT inode and device numbers can change between scans. Compare
        # those only within a check, and always for archive pruning.
        end = 3 if self.key == self.prefix else None
        return any(n in prior and self.files[n][:end] != prior[n][:end] for n in names)

    def matches(self, prior):
        return self.files.keys() == prior.keys() and not self.changed(prior, self.files)

    def check(self):
        path = self.root if self.key == self.prefix else self.root / self.key.split("/")[1]
        try:
            current = Source.capture(str(path), self.key)
        except OSError as exc:
            raise SourceChanged("Source unavailable") from exc
        if self != current or any(stamp[0] <= 0 for stamp in self.files.values()):
            raise SourceChanged("Source changed during verification")


@dataclass(frozen=True)
class Comparison:
    missing: tuple[str, ...] = ()
    mismatched: tuple[str, ...] = ()
    level: str = "none"
    remote_larger: bool = False

    @property
    def repair(self):
        return self.missing + self.mismatched

    @property
    def verified(self):
        return not self.repair and self.level in ("size", "hash")


def selection(paths):
    return "".join(name + "\n" for name in paths)


_HEX_LENGTHS = {"sha256": 64, "sha512": 128, "sha1": 40, "md5": 32}


class Remote:
    def __init__(self, config, remote_path, flags):
        self.root = f"teslausb:{remote_path}"
        self.flags = ["--config", config, *flags]
        self.hashless = None

    def _run(self, args, paths=None, *, allow_absent=False):
        try:
            result = subprocess.run(
                ["rclone", *args, *self.flags],
                input=selection(paths) if paths is not None else None,
                capture_output=True, text=True, timeout=120,
            )
            if allow_absent and result.returncode == 3 and result.stdout.strip() in ("", "[", "[]"):
                return []
            if result.returncode:
                raise ListingUnavailable("Remote listing failed")
            return json.loads(result.stdout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ListingUnavailable("File metadata unavailable") from exc
        except ValueError as exc:
            raise VerificationError("Could not read file metadata") from exc

    def _list(self, root, paths=None, *, algorithms=(), allow_absent=False):
        args = ["lsjson", "--recursive", "--files-only", "--hash",
                "--no-modtime", "--no-mimetype", root]
        if paths is not None:
            args.extend(["--files-from-raw", "-"])
        for algorithm in algorithms:
            args.extend(["--hash-type", algorithm])
        rows = self._run(args, paths, allow_absent=allow_absent)
        if not isinstance(rows, list):
            raise VerificationError("Invalid listing")
        files = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("Path"), str):
                raise VerificationError("Invalid listing entry")
            if row.get("IsDir") is True:
                continue
            name = row["Path"]
            size = row.get("Size")
            hashes = row.get("Hashes", {})
            if (not name or name in files or row.get("IsDir") is not False
                    or type(size) is not int or size < 0 or not isinstance(hashes, dict)):
                raise VerificationError("Ambiguous file metadata")
            if any(not k.isalnum() or not isinstance(v, str) or not v
                   or len(v) != _HEX_LENGTHS.get(k, len(v))
                   or any(c not in "0123456789abcdefABCDEF" for c in v)
                   for k, v in hashes.items()):
                raise VerificationError("Invalid file hash")
            files[name] = (size, hashes)
        return files

    def batch(self, sources):
        paths = [f"{s.prefix}/{name}" for s in sources for name in s.files]
        try:
            return self._list(self.root, paths)
        except VerificationError:
            return None

    def _size_only(self):
        if self.hashless is None:
            features = self._run(["backend", "features", "teslausb:"])
            self.hashless = isinstance(features, dict) and features.get("Hashes") == []
        if not self.hashless:
            raise VerificationError("Expected remote hash unavailable")

    def compare(self, source: Source, batch=None) -> Comparison:
        source.check()
        if batch is None:
            remote = self._list(
                f"{self.root}/{source.prefix}",
                source.files if source.prefix != source.key else None,
                allow_absent=True,
            )
        else:
            remote = {n: batch.get(f"{source.prefix}/{n}") for n in source.files}

        missing, mismatched, digests = [], [], {}
        remote_larger = False
        for name, stamp in source.files.items():
            item = remote.get(name)
            if item is None:
                missing.append(name)
                continue
            size, hashes = item
            if size != stamp[0]:
                remote_larger |= size > stamp[0]
                mismatched.append(name)
            elif hashes:
                algorithm = next((a for a in _HEX_LENGTHS
                                  if a in hashes), next(iter(hashes)))
                digests[name] = (algorithm, hashes[algorithm])
            else:
                self._size_only()

        if digests:
            local = self._list(str(source.root), digests,
                               algorithms={a for a, _ in digests.values()})
            for name, (algorithm, expected) in digests.items():
                actual = local.get(name, (None, {}))[1].get(algorithm)
                if not actual or len(actual) != len(expected):
                    raise VerificationError("Invalid or unavailable hash")
                if actual.lower() != expected.lower():
                    mismatched.append(name)

        source.check()
        level = "hash" if len(digests) == len(source.files) else "size"
        if missing or mismatched:
            level = "none"
        return Comparison(tuple(sorted(missing)), tuple(sorted(mismatched)), level, remote_larger)
