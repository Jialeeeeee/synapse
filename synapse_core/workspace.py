"""Allowlisted verification and isolated, content-checked candidate workspaces."""
from __future__ import annotations

from dataclasses import dataclass
import difflib
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from uuid import uuid4

from .supervisor import ProcessSupervisor


VERIFICATION_PROFILES = {
    "python-unittest": (sys.executable, "-m", "unittest", "discover", "-s"),
    "pytest": (sys.executable, "-m", "pytest", "-q"),
    "node-test": ("node", "--test"),
    "npm-test": ("node", "npm-cli.js", "test"),
    "go-test": ("go", "test", "-count=1"),
    "cargo-test": ("cargo", "test", "--locked"),
}


def _validate(profile, targets, root=None):
    if profile not in VERIFICATION_PROFILES:
        raise ValueError(f"Unknown verification profile {profile!r}")
    if isinstance(targets, (str, bytes)) or len(targets) > 32:
        raise ValueError("Expected a sequence of up to 32 targets")
    if profile in ("npm-test", "cargo-test") and targets:
        raise ValueError(f"{profile} does not accept targets")
    if profile == "python-unittest" and len(targets) > 1:
        raise ValueError("unittest accepts one directory")
    for arg in targets:
        if (not isinstance(arg, str) or not arg or arg != arg.strip() or arg.startswith(("-", "@"))
                or PureWindowsPath(arg).anchor or ".." in PureWindowsPath(arg).parts
                or re.search(r'[\x00-\x1f\x7f-\x9f:|;&<>$\x60*?"]', arg)):
            raise ValueError(f"Unsafe verification target {arg!r}")
        if profile == "go-test":
            if not re.fullmatch(r"\.(?:/[\w.-]+)*(?:/\.\.\.)?", arg):
                raise ValueError("Go packages must be relative")
            arg = arg.removesuffix("/...")
        if root is not None:
            path = (root / arg).resolve(strict=True)
            if not path.is_relative_to(root):
                raise ValueError("Verification target escapes the candidate")
            if profile in ("python-unittest", "go-test") and not path.is_dir():
                raise ValueError(f"Directory required: {arg}")
            if profile == "node-test" and not path.is_file():
                raise ValueError(f"Test file required: {arg}")
            if not path.is_file() and not path.is_dir():
                raise ValueError("Invalid target type")


def parse_legacy_verify_cmd(cmd: str) -> tuple[str, list[str]] | None:
    """Recognize only commands representable by a fixed profile."""
    if not isinstance(cmd, str) or re.search(r"[\x00-\x1f\x7f|;&<>$\x60]", cmd):
        return None
    try:
        words = shlex.split(cmd, posix=True)
        if not words:
            return None
        if words[0] in ("python", "python3", "python.exe", "py", sys.executable):
            if words[1:2] != ["-m"] or words[2:3] not in (["unittest"], ["pytest"]):
                return None
            words = words[2:]
        tool, args = words[0], words[1:]
        if tool == "unittest":
            profile = "python-unittest"
            if args[:1] == ["discover"]:
                args.pop(0)
            args = [a for a in args if a not in ("-v", "-q", "--verbose")]
            if args and (len(args) != 2 or args[0] not in ("-s", "--start-directory")):
                return None
            args = args[1:]
        elif tool == "pytest":
            profile = "pytest"
            args = [a for a in args if a not in ("-q", "-v")]
        elif words[:2] == ["node", "--test"]:
            profile, args = "node-test", args[1:]
        elif words[:2] == ["npm", "test"]:
            profile, args = "npm-test", args[1:]
        elif words[:2] == ["go", "test"]:
            profile, args = "go-test", [a for a in args[1:] if a != "-count=1"]
        elif words[:2] == ["cargo", "test"]:
            profile, args = "cargo-test", [a for a in args[1:] if a != "--locked"]
        else:
            return None
        _validate(profile, args)
        return profile, args
    except ValueError:
        return None


def _verification_argv(profile, targets, root):
    _validate(profile, targets, root)
    argv = list(VERIFICATION_PROFILES[profile])
    if profile == "python-unittest":
        return argv + list(targets or ["."])
    if profile == "pytest":
        return argv + list(targets)
    exe = shutil.which(argv[0] + (".exe" if sys.platform == "win32" else ""))
    if not exe or Path(exe).suffix.lower() in (".cmd", ".bat"):
        raise FileNotFoundError(f"Missing native executable for {argv[0]}")
    argv[0] = str(Path(exe).resolve())
    if profile == "npm-test":
        npm = shutil.which("npm")
        roots = [Path(argv[0]).parent]
        if npm:
            resolved = Path(npm).resolve()
            roots += [resolved.parent, Path(npm).parent]
        for base in roots:
            for suffix in ("npm-cli.js", "node_modules/npm/bin/npm-cli.js",
                           "../lib/node_modules/npm/bin/npm-cli.js", "../share/nodejs/npm/bin/npm-cli.js"):
                if (base / suffix).is_file():
                    argv[1] = str((base / suffix).resolve())
                    return argv
        raise FileNotFoundError("Cannot locate npm-cli.js")
    return argv + list(targets or (["./..."] if profile == "go-test" else []))


def _test_evidence(profile, text):
    patterns = {
        "python-unittest": r"^Ran [1-9]\d* tests?\b",
        "pytest": r"\b[1-9]\d* (?:passed|xpassed)\b",
        "node-test": r"^(?:#|ℹ)\s+pass\s+[1-9]\d*\b",
        "npm-test": r"(?:^(?:#|ℹ)\s+pass\s+[1-9]|\b[1-9]\d* (?:passed|passing)\b)",
        "go-test": r"^ok\s+(?!.*\[no tests to run\])\S+\s+\S+",
        "cargo-test": r"^test result: ok\. [1-9]\d* passed",
    }
    clean = re.sub(r"\x1b\[[0-9;]*m", "", text)
    positive = bool(re.search(patterns[profile], clean, re.M))
    if profile == "python-unittest" and positive:
        count = re.search(r"^Ran (\d+) tests?", clean, re.M)
        skipped = re.search(r"^OK \(skipped=(\d+)", clean, re.M)
        positive = bool(re.search(r"^OK\b", clean, re.M)) and (
            not skipped or int(skipped[1]) < int(count[1]))
    failed = re.findall(r"^(?:FAIL: |ERROR: |FAILED |ERROR |--- FAIL: |not ok \d+ - |✖ |test (?=.* \.\.\. FAILED))"
                        r"(.+?)(?: - .*| \.\.\. FAILED| \(\d+\.\d+s\))?\r?$", clean, re.M)
    return positive, list(dict.fromkeys(failed))


def run_verification(profile, targets=(), *, cwd, timeout=120, cancel_token=None) -> dict:
    result = dict(outcome="ERROR", exit_code=-1, output="", duration_sec=0.0, argv=[], failing_test_ids=[])
    try:
        root = Path(cwd).resolve(strict=True)
        argv = result["argv"] = _verification_argv(profile, targets, root)
        proc = ProcessSupervisor.run(argv, cwd=root, timeout=timeout, cancel_token=cancel_token,
                                     env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"})
        output = "\n".join(filter(None, (proc.stdout, proc.stderr)))
        positive, failed = _test_evidence(profile, output)
        if proc.timed_out or proc.cancelled:
            output += "\nVerification " + ("cancelled" if proc.cancelled else "timed out")
        elif profile == "pytest" and proc.exit_code == 5:
            result["outcome"] = "SKIPPED"
        elif proc.exit_code == 0:
            result["outcome"] = "PASS" if positive else "SKIPPED"
        elif proc.exit_code > 0 and not (
            "No module named" in output or (profile == "pytest" and proc.exit_code in (2, 3, 4))
        ):
            result["outcome"] = "FAIL"
        result.update(exit_code=proc.exit_code, output=output, duration_sec=proc.duration_sec,
                      failing_test_ids=failed)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        result["output"] = str(exc)
    return result


@dataclass(frozen=True)
class CandidateHandle:
    id: str
    mission_id: str
    round_num: int
    role: str
    path: Path
    base_ref: str
    primary_hash: str

    @property
    def workdir(self):
        return self.path

    @property
    def candidate_id(self):
        return self.id


def _entry(path):
    """Hash the actual working bytes, independent of Git filters and timestamps."""
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISDIR(mode):
        return None
    if stat.S_ISLNK(mode):
        return (0o120000, hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest())
    if not stat.S_ISREG(mode):
        raise ValueError(f"Unsupported special file: {path}")
    with path.open("rb") as stream:
        return (stat.S_IMODE(mode), hashlib.file_digest(stream, "sha256").hexdigest())


def _tree_hash(tree):
    digest = hashlib.sha256()
    for name in sorted(tree):
        mode, sha = tree[name]
        digest.update(os.fsencode(name) + b"\0" + f"{mode:o}:{sha}".encode())
    return digest.hexdigest()


def _check_path(root, name):
    rel = Path(name)
    if rel.anchor or ".." in rel.parts or not rel.parts or any(
        part.lower() in (".git", ".synapse") for part in rel.parts
    ):
        raise ValueError(f"Invalid candidate path: {name}")
    path = root / rel
    if path.parent.resolve() != path.parent:
        raise ValueError(f"Refusing to traverse a link: {name}")
    if path.is_symlink() and (Path(os.readlink(path)).is_absolute() or not path.resolve().is_relative_to(root)):
        raise ValueError(f"External symlink: {name}")
    return path


def _copy_file(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest, follow_symlinks=False)


def _diff(before, after, name, old, new):
    def read(path, entry):
        if not entry:
            return b""
        if entry[0] == 0o120000:
            return os.fsencode(os.readlink(path))
        return path.read_bytes()

    a, b = read(before / name, old), read(after / name, new)
    left, right = ("a/" + name if old else "/dev/null"), ("b/" + name if new else "/dev/null")
    yield f"diff --git a/{name} b/{name}\n"
    if not old or not new or old[0] != new[0]:
        for label, item in (("old" if new else "deleted file", old), ("new" if old else "new file", new)):
            if item:
                yield f"{label} mode {item[0] | 0o100000:o}\n"
    if b"\0" in a or b"\0" in b:
        yield f"Binary files {left} and {right} differ\n"
        return
    lines = difflib.diff_bytes(difflib.unified_diff, a.splitlines(True), b.splitlines(True),
                               os.fsencode(left), os.fsencode(right))
    for line in lines:
        yield line.decode("utf-8", "replace")
        if not line.endswith(b"\n"):
            yield "\n\\ No newline at end of file\n"


class CandidateWorkspace:
    """One frozen primary baseline, many isolated candidates, one serialized integration."""
    _integration_lock = threading.Lock()

    def __init__(self, primary_workdir: Path | str, git_exe: str | None = None):
        self.primary = Path(primary_workdir).resolve(strict=True)
        self.git = git_exe or os.environ.get("SYNAPSE_GIT_EXE") or shutil.which("git")
        if not (self.primary / ".git").exists():
            self.git = None
        self._active = {}
        self._snapshots = {}
        self._temp = tempfile.TemporaryDirectory(prefix="synapse-candidates-")
        self._root = Path(self._temp.name).resolve()
        self._baseline = self._root / "baseline"
        try:
            self._baseline.mkdir()
            self.base_ref, self._index = self._git_identity()
            self._base = self._scan(self.primary)
            self.primary_hash = self._identity_hash(self.base_ref, self._index, self._base)
            if self.git:
                self._init_git_copy()
            for name in self._base:
                _copy_file(self.primary / name, self._baseline / name)
            if self._scan(self._baseline) != self._base or self.current_primary_hash() != self.primary_hash:
                raise RuntimeError("Primary changed during baseline capture")
        except BaseException:
            self.cleanup_all()
            raise

    def _git(self, root, *args, data=None, check=True):
        env = {k: v for k, v in os.environ.items() if k not in (
            "GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"
        )}
        env["GIT_OPTIONAL_LOCKS"] = "0"
        proc = subprocess.run([self.git, "-c", "core.quotepath=false", "-c", "core.fsmonitor=false",
                               "-c", "core.hooksPath=" + os.devnull, *args],
                              cwd=root, env=env, shell=False, input=data, capture_output=True, timeout=120)
        if check and proc.returncode:
            raise RuntimeError(proc.stderr.decode("utf-8", "replace"))
        return proc.stdout

    def _git_identity(self):
        if not self.git:
            return "directory", b""
        head = self._git(self.primary, "rev-parse", "--verify", "-q", "HEAD", check=False)
        index = self._git(self.primary, "ls-files", "-s", "-z")
        return head.strip().decode("ascii") or "unborn", index

    def _init_git_copy(self):
        # Independent objects and index: a candidate's git commands cannot modify
        # primary refs, staging, or a shared worktree's administrative directory.
        base = self._baseline
        if self.base_ref == "unborn":
            self._git(base, "init", "-q")
        else:
            self._git(base, "clone", "--no-hardlinks", "--no-checkout", "--quiet", "--", str(self.primary), ".")
            self._git(base, "remote", "remove", "origin")
            self._git(base, "read-tree", self.base_ref)
        staged = self._git(self.primary, "diff", "--cached", "--binary", "--no-ext-diff",
                           "--no-textconv", "--no-renames", "--", ".", ":(exclude).synapse")
        if staged:
            self._git(base, "apply", "--cached", "--binary", "--whitespace=nowarn", "-", data=staged)

    def _paths(self, root):
        if self.git:
            if not (root / ".git").exists():
                raise RuntimeError("Git metadata missing")
            tracked = self._git(root, "ls-files", "--cached", "-z")
            for name in tracked.split(b"\0"):
                if name:
                    yield name.decode("utf-8", "surrogateescape")
            entries = iter(self._git(root, "status", "--porcelain", "-z", "-uall").split(b"\0"))
            for entry in entries:
                if entry:
                    yield entry[3:].decode("utf-8", "surrogateescape")
                    if b"R" in entry[:2] or b"C" in entry[:2]:
                        yield next(entries).decode("utf-8", "surrogateescape")
        else:
            def fail(exc):
                raise exc
            for directory, dirs, files in os.walk(root, onerror=fail):
                parent = Path(directory)
                for name in list(dirs):
                    path = parent / name
                    if name in (".git", ".synapse") or path.is_symlink() or path.resolve() != path:
                        dirs.remove(name)
                        if path.is_symlink():
                            files.append(name)
                for name in files:
                    yield (parent / name).relative_to(root).as_posix()

    def _scan(self, root, *, exclude=None):
        tree = {}
        names = set(self._paths(root))
        # A newly ignored baseline file is not a deletion.
        names.update(getattr(self, "_base", {}))
        for name in sorted(names):
            if exclude and Path(name).parts[0] == exclude:
                continue
            if any(part.lower() in (".git", ".synapse") for part in Path(name).parts):
                continue
            entry = _entry(_check_path(root, name))
            if entry is not None:
                tree[name] = entry
        return tree

    @staticmethod
    def _identity_hash(ref, index, tree):
        return hashlib.sha256(ref.encode() + b"\0" + index + _tree_hash(tree).encode()).hexdigest()

    def current_primary_hash(self):
        return self._identity_hash(*self._git_identity(), self._scan(self.primary))

    def create_candidate(self, mission_id, round_num, role) -> CandidateHandle:
        uid = uuid4().hex
        path = self._root / uid
        shutil.copytree(self._baseline, path, symlinks=True)
        handle = CandidateHandle(uid, mission_id, round_num, role, path, self.base_ref, self.primary_hash)
        self._active[uid] = handle
        return handle

    def _changes(self, handle):
        if self._active.get(handle.id) != handle or handle.path.resolve() != handle.path:
            raise ValueError("Unknown or replaced candidate")
        tree = self._scan(handle.path)
        changes = sorted(k for k in tree.keys() | self._base.keys() if tree.get(k) != self._base.get(k))
        return tree, changes

    def snapshot_candidate(self, handle) -> dict:
        tree, changes = self._changes(handle)
        diff = "".join(line for name in changes for line in _diff(
            self._baseline, handle.path, name, self._base.get(name), tree.get(name)))
        digest = _tree_hash(tree)
        self._snapshots[handle.id] = digest
        return {"candidate_id": handle.id, "snapshot_hash": digest, "base_ref": self.base_ref,
                "primary_hash": self.primary_hash, "diff_text": diff, "changed_files": changes,
                "deleted_files": [n for n in changes if n not in tree]}

    def integrate_candidate(self, handle, *, expected_primary_hash=None) -> dict:
        """Coordinator calls only for an approved snapshot. Leave the primary index intact."""
        with self._integration_lock:
            tree, changes = self._changes(handle)
            digest = _tree_hash(tree)
            if self._snapshots.get(handle.id) != digest:
                raise ValueError("Missing or stale candidate snapshot")
            if expected_primary_hash is not None and expected_primary_hash != self.primary_hash:
                raise ValueError("Unexpected primary baseline")
            if self.current_primary_hash() != self.primary_hash:
                raise RuntimeError("Primary diverged since candidate creation")
            with tempfile.TemporaryDirectory(dir=self.primary, prefix=".synapse-stage-") as tmp:
                stage = Path(tmp)
                for name in changes:
                    if name in tree:
                        _copy_file(handle.path / name, stage / name)
                        if _entry(stage / name) != tree[name]:
                            raise RuntimeError("Candidate changed during integration")
                if self._identity_hash(*self._git_identity(), self._scan(self.primary, exclude=stage.name)) != self.primary_hash:
                    raise RuntimeError("Primary changed during staging")
                self._publish(stage, changes, tree)
            return {"integrated": True, "snapshot_hash": digest, "integrated_hash": digest,
                    "changed_files": changes}

    def _publish(self, stage, changes, tree):
        # File replacements are atomic. Undo the whole set on any failed operation,
        # ordering removals first to handle file-to-directory transitions.
        removed = [n for n in changes if n not in tree]
        writes = [n for n in changes if n in tree]
        applied = []
        try:
            for name in removed + writes:
                dst = _check_path(self.primary, name)
                if _entry(dst) != self._base.get(name):
                    raise RuntimeError(f"Concurrent or ignored file conflict: {name}")
                if name in removed:
                    dst.unlink()
                else:
                    if dst.is_dir() and not dst.is_symlink():
                        dst.rmdir()  # never discard ignored or unrelated children
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(stage / name, dst)
                applied.append(name)
            if self._scan(self.primary, exclude=stage.name) != tree:
                raise RuntimeError("Integrated files differ from the approved snapshot")
        except BaseException:
            for name in reversed(applied):
                dst = self.primary / name
                if name in self._base:
                    if dst.is_dir() and not dst.is_symlink():
                        dst.rmdir()
                    if dst.is_symlink() or dst.is_file():
                        dst.unlink()
                    _copy_file(self._baseline / name, dst)
                else:
                    dst.unlink(missing_ok=True)
            raise

    def cleanup_candidate(self, handle):
        if self._active.get(handle.id) == handle:
            if handle.path.is_symlink() or handle.path.resolve() != self._root / handle.id:
                raise ValueError("Invalid candidate cleanup path")
            if handle.path.exists():
                def retry_readonly(fn, path, error):
                    if (sys.platform != "win32" or not isinstance(error[1], PermissionError)
                            or Path(path).is_symlink() or not Path(path).resolve().is_relative_to(handle.path)):
                        raise error[1]
                    os.chmod(path, stat.S_IWRITE)
                    fn(path)
                shutil.rmtree(handle.path, onerror=retry_readonly)
            self._active.pop(handle.id)
            self._snapshots.pop(handle.id, None)

    def cleanup_all(self):
        self._temp.cleanup()
        self._active.clear()
        self._snapshots.clear()
