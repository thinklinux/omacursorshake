#!/usr/bin/env python3
"""Tests for descriptor-relative state I/O."""

from __future__ import annotations

import hashlib
import json
import mmap
import os
import re
import stat
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATEIO = HERE / "stateio.py"
BACKEND = HERE / "backend.sh"

sys.path.insert(0, str(HERE))
import stateio  # noqa: E402


class Fail(Exception):
    pass


def run(args: list[str], stdin: bytes = b"", check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(STATEIO), *args],
        input=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
    )


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise Fail(msg)


def test_source_never_reopens_full_path() -> None:
    src = STATEIO.read_text()
    assert_true("def open_dir_nofollow" not in src, "open_dir_nofollow still present")
    assert_true("def secure_open_read" not in src, "secure_open_read still present")
    # Writes must keep the walk fd; they must not reopen the parent pathname.
    write = src[src.index("def write_file") : src.index("def write_ring_from_stdin")]
    ring = src[src.index("def write_ring_from_stdin") : src.index("def copy_file")]
    read = src[src.index("def read_file") : src.index("def mkstemp_in_dir")]
    copy = src[src.index("def copy_file") : src.index("def exists_reg")]
    for name, block in ("write", write), ("ring", ring), ("read", read), ("copy", copy):
        assert_true("open_dir_nofollow" not in block, f"{name} reopens via open_dir_nofollow")
        assert_true("ensure_dir(" not in block or "ensure_dir_fd(" in block, f"{name} uses closing ensure_dir")
        assert_true("os.open(path" not in block, f"{name} opens a pathname")
        assert_true("walk_dir(" in block or "ensure_dir_fd(" in block, f"{name} does not walk")


def test_intermediate_symlink_refused(tmp: Path) -> None:
    outside = tmp / "outside"
    base = tmp / "base"
    outside.mkdir()
    base.mkdir()
    (base / "omarchy").symlink_to(outside)
    dest = base / "omarchy" / "omacursorshake" / "settings.json"
    proc = run(["write", str(dest)], stdin=b'{"enabled":true}\n', check=False)
    assert_true(proc.returncode != 0, "write followed intermediate symlink")
    assert_true(b"symlink" in proc.stderr, f"write err: {proc.stderr!r}")
    assert_true(not (outside / "omacursorshake").exists(), "created dir through intermediate symlink")

    proc = run(["read", str(dest), "64"], check=False)
    assert_true(proc.returncode != 0, "read followed intermediate symlink")
    assert_true(b"symlink" in proc.stderr, f"read err: {proc.stderr!r}")

    src = tmp / "real" / "built.so"
    src.parent.mkdir()
    src.write_bytes(b"plugin")
    proc = run(["copy", str(src), str(base / "omarchy" / "omacursorshake" / "omacursorshake.so")], check=False)
    assert_true(proc.returncode != 0, "copy dest followed intermediate symlink")


def test_verification_to_use_swap_held_fd(tmp: Path) -> None:
    real_parent = tmp / "state" / "omarchy"
    leaf = real_parent / "omacursorshake"
    leaf.mkdir(parents=True)
    evil = tmp / "evil" / "omacursorshake"
    evil.mkdir(parents=True)

    dirfd = stateio.walk_dir(str(leaf), create=False)
    ident = (os.fstat(dirfd).st_dev, os.fstat(dirfd).st_ino)
    try:
        os.rename(real_parent, tmp / "state" / "omarchy.real")
        (tmp / "state" / "omarchy").symlink_to(tmp / "evil")
        stateio.write_through_dirfd(dirfd, "settings.json", "settings.json", b'{"held":true}\n', 0o600)
    finally:
        os.close(dirfd)

    written = tmp / "state" / "omarchy.real" / "omacursorshake" / "settings.json"
    leaked = evil / "settings.json"
    assert_true(written.is_file(), "write via held fd missed original directory")
    assert_true(written.read_bytes() == b'{"held":true}\n', "held-fd payload mismatch")
    assert_true(not leaked.exists(), "held-fd write leaked through swapped intermediate")
    st = os.stat(written)
    assert_true((st.st_dev, os.stat(written).st_dev) == (ident[0], ident[0]), "wrote to a different device")


def test_write_file_survives_intermediate_swap(tmp: Path) -> None:
    real_parent = tmp / "state" / "omarchy"
    leaf = real_parent / "omacursorshake"
    leaf.mkdir(parents=True)
    evil = tmp / "evil" / "omacursorshake"
    evil.mkdir(parents=True)
    dest = leaf / "build.log"
    stop = threading.Event()
    errors: list[str] = []

    def swapper() -> None:
        parked = tmp / "state" / "omarchy.parked"
        link = tmp / "state" / "omarchy"
        while not stop.is_set():
            try:
                if link.is_symlink():
                    link.unlink()
                    os.rename(parked, link)
                elif link.is_dir() and not link.is_symlink():
                    os.rename(link, parked)
                    link.symlink_to(tmp / "evil")
            except OSError:
                pass
            time.sleep(0)

    thr = threading.Thread(target=swapper, daemon=True)
    thr.start()
    try:
        for i in range(40):
            try:
                stateio.write_file(str(dest), f"round-{i}\n".encode(), 0o600)
            except SystemExit as exc:
                errors.append(str(exc))
            except Exception as exc:
                errors.append(repr(exc))
    finally:
        stop.set()
        thr.join(timeout=2)
        # Restore a real directory so later assertions are stable.
        link = tmp / "state" / "omarchy"
        parked = tmp / "state" / "omarchy.parked"
        try:
            if link.is_symlink():
                link.unlink()
            if parked.exists() and not link.exists():
                os.rename(parked, link)
        except OSError:
            pass

    leaked = evil / "build.log"
    assert_true(not leaked.exists(), f"swap redirected a write into evil: {leaked}")
    # Either the original leaf still has the file, or writes failed closed.
    original = (tmp / "state" / "omarchy" / "omacursorshake" / "build.log")
    parked_file = (tmp / "state" / "omarchy.parked" / "omacursorshake" / "build.log")
    present = original.is_file() or parked_file.is_file()
    assert_true(present or errors, "writes neither landed in original tree nor failed closed")


def test_read_does_not_follow_intermediate_after_walk(tmp: Path) -> None:
    real_parent = tmp / "state" / "omarchy"
    leaf = real_parent / "omacursorshake"
    leaf.mkdir(parents=True)
    target = leaf / "settings.json"
    target.write_bytes(b"SECRET\n")
    evil = tmp / "evil" / "omacursorshake"
    evil.mkdir(parents=True)
    (evil / "settings.json").write_bytes(b"LEAK\n")

    dirfd = stateio.walk_dir(str(leaf), create=False)
    try:
        os.rename(real_parent, tmp / "state" / "omarchy.real")
        (tmp / "state" / "omarchy").symlink_to(tmp / "evil")
        fd = stateio.open_reg_at(dirfd, "settings.json", "settings.json")
        try:
            data = stateio.read_fd(fd, 64)
        finally:
            os.close(fd)
    finally:
        os.close(dirfd)
    assert_true(data == b"SECRET\n", f"read after swap got {data!r}")


def test_fifo_and_symlink_dest(tmp: Path) -> None:
    state = tmp / "omarchy" / "omacursorshake"
    run(["ensure-dir", str(state)])
    victim = tmp / "victim"
    victim.write_bytes(b"VICTIM\n")
    settings = state / "settings.json"
    settings.symlink_to(victim)
    proc = run(["write", str(settings)], stdin=b'{"ok":true}\n')
    assert_true(proc.returncode == 0, proc.stderr.decode())
    assert_true(settings.is_file() and not settings.is_symlink(), "did not replace symlink dest")
    assert_true(victim.read_bytes() == b"VICTIM\n", "write followed dest symlink")

    settings.unlink()
    os.mkfifo(settings)
    proc = run(["read", str(settings), "64"], check=False)
    assert_true(proc.returncode != 0, "FIFO read succeeded")
    assert_true(b"regular file" in proc.stderr or b"special file" in proc.stderr, proc.stderr.decode())


def test_copy_source_symlink(tmp: Path) -> None:
    state = tmp / "omarchy" / "omacursorshake"
    run(["ensure-dir", str(state)])
    evil = tmp / "evil.so"
    evil.write_bytes(b"EVIL")
    src = state / "src.so"
    src.symlink_to(evil)
    proc = run(["copy", str(src), str(state / "dest.so")], check=False)
    assert_true(proc.returncode != 0, "copy followed source symlink")
    assert_true(not (state / "dest.so").exists(), "copy produced dest from symlink src")


def test_rm_tree_still_dirfd(tmp: Path) -> None:
    state = tmp / "omarchy" / "omacursorshake"
    run(["ensure-dir", str(state)])
    src = state / "src"
    src.mkdir()
    (src / "file").write_bytes(b"x")
    victim = tmp / "victim"
    victim.mkdir()
    (victim / "keep").write_bytes(b"keep")
    (src / "link").symlink_to(victim)
    proc = run(["rm-tree", str(state), "src"])
    assert_true(proc.returncode == 0, proc.stderr.decode())
    assert_true(not src.exists(), "src remains")
    assert_true((victim / "keep").is_file(), "rm-tree followed child symlink")


def test_read_tail_returns_end_of_file(tmp: Path) -> None:
    state = tmp / "state"
    state.mkdir(mode=0o700)
    log = state / "build.log"
    log.write_bytes(b"H" * 4096 + b"LAST-LINE\n")
    proc = run(["read-tail", str(log), "16"])
    assert_true(proc.stdout == b"HHHHHHLAST-LINE\n", f"tail: {proc.stdout!r}")
    # A short file comes back whole, and a missing one is empty, not an error.
    short = state / "built-for"
    short.write_bytes(b"abc\n")
    assert_true(run(["read-tail", str(short), "64"]).stdout == b"abc\n", "short tail")
    assert_true(run(["read-tail", str(state / "nope"), "64"]).stdout == b"", "missing tail")


def test_writable_path_component_refused(tmp: Path) -> None:
    for mode, kind in ((0o775, "group"), (0o777, "other")):
        base = tmp / f"base-{kind}"
        (base / "omarchy").mkdir(parents=True)
        os.chmod(base, mode)
        dest = base / "omarchy" / "omacursorshake" / "settings.json"
        proc = run(["write", str(dest)], stdin=b"{}\n", check=False)
        assert_true(proc.returncode != 0, f"{kind}-writable component accepted")
        assert_true(b"writable path component" in proc.stderr, f"err: {proc.stderr!r}")
        proc = run(["read", str(dest), "64"], check=False)
        assert_true(proc.returncode != 0, f"{kind}-writable component read accepted")
        # Sticky (like /tmp) is safe: entries can only be replaced by their owner.
        os.chmod(base, mode | stat.S_ISVTX)
        proc = run(["write", str(dest)], stdin=b"{}\n", check=False)
        assert_true(proc.returncode == 0, f"sticky {kind}-writable refused: {proc.stderr!r}")


def test_foreign_owned_component_refused(tmp: Path) -> None:
    # /home is root-owned and must stay walkable; a non-root, non-self owner
    # cannot be produced without privileges, so assert the rule directly.
    fd = os.open("/home", os.O_RDONLY | os.O_DIRECTORY)
    try:
        stateio.validate_component_fd(fd, "/home")
    finally:
        os.close(fd)
    src = STATEIO.read_text()
    assert_true("st.st_uid not in (os.getuid(), 0)" in src, "component owner rule missing")


def test_remove_depth_bounded(tmp: Path) -> None:
    state = tmp / "state"
    state.mkdir(mode=0o700)
    deep = state / "src"
    cur = deep
    for _ in range(stateio.MAX_REMOVE_DEPTH + 4):
        cur = cur / "d"
    cur.mkdir(parents=True)
    proc = run(["rm-tree", str(state), "src"], check=False)
    assert_true(proc.returncode != 0, "unbounded recursion accepted")
    assert_true(b"recurse past" in proc.stderr, f"err: {proc.stderr!r}")
    assert_true(deep.exists(), "partial removal left no root")


def test_backend_refuses_unsafe_state_path(tmp: Path) -> None:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp)}
    for bad in (str(tmp / "st]ate"), str(tmp / "st[ate")):
        env["XDG_STATE_HOME"] = bad
        proc = subprocess.run(
            [BASH, "-p", str(BACKEND), "status"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        assert_true(proc.returncode != 0, f"accepted bracket path {bad}")
        assert_true(b"square brackets" in proc.stderr, f"err: {proc.stderr!r}")
    src = BACKEND.read_text()
    # apply.lua must never be interpolated into a plain [[...]] long bracket.
    assert_true("dofile([[" not in src, "unbracketed dofile still present")
    assert_true("dofile([==[" in src, "safe dofile bracket missing")


def test_concurrent_publish_no_inode_mismatch(tmp: Path) -> None:
    """Our own concurrent writers must queue, not trip the publish check."""
    state = tmp / "state"
    state.mkdir(mode=0o700)
    dest = state / "settings.json"
    results: list[subprocess.CompletedProcess[bytes]] = []
    lock = threading.Lock()

    def writer(n: int) -> None:
        payload = ('{"enabled":false,"threshold":%d}\n' % n).encode()
        proc = run(["write", str(dest)], stdin=payload, check=False)
        with lock:
            results.append(proc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for proc in results:
        assert_true(b"inode mismatch" not in proc.stderr, f"raced publish: {proc.stderr!r}")
        assert_true(proc.returncode == 0, f"write failed: {proc.stderr!r}")
    text = dest.read_text()
    assert_true(text.startswith('{"enabled":false,') and text.endswith("}\n"), f"torn: {text!r}")


def test_publish_lock_times_out(tmp: Path) -> None:
    """A held lock fails closed with a clear message instead of racing."""
    state = tmp / "state"
    state.mkdir(mode=0o700)
    dest = state / "settings.json"
    held = open(state / (stateio.LOCK_PREFIX + "settings.json"), "wb")
    original = stateio.LOCK_WAIT_SECONDS
    stateio.LOCK_WAIT_SECONDS = 0.2
    try:
        import fcntl

        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        start = time.monotonic()
        try:
            stateio.write_file(str(dest), b"{}\n")
            raise Fail("write published while the lock was held")
        except SystemExit:
            pass
        assert_true(time.monotonic() - start < 5, "did not honour the shortened wait")
        assert_true(not dest.exists(), "published despite the held lock")
    finally:
        stateio.LOCK_WAIT_SECONDS = original
        held.close()


def test_settings_has_one_writer(tmp: Path) -> None:
    """updateSettings must not spawn a detached save beside the queued job."""
    qml = (HERE.parent / "Service.qml").read_text()
    assert_true("persistSettings" not in qml, "detached settings writer still present")
    assert_true('backend, "save"' not in qml, "save job still raced beside apply/disable")


PLUGIN_SO = "omacursorshake.so"
PLUGIN_NAME = "omacursorshake"

HL_COMMIT = "11cbc6c577b84ffb1edf4df3fc5b6128c3ae6947"
HL_VERSION = "0.57.2"
# Shape of what `hyprctl -j version` reports as abiHash: the commit plus the
# library set. The commit alone does not identify a build.
HL_ABI = HL_COMMIT + "_aq_0.15_hu_0.14_hg_0.5_hc_0.1_hlg_0.6"
BASH = "/usr/bin/bash"


def hypr_version_json(abi: str = HL_ABI, commit: str = HL_COMMIT, version: str = HL_VERSION) -> str:
    return json.dumps({"commit": commit, "version": version, "abiHash": abi})


def backend_section(name: str) -> str:
    text = BACKEND.read_text()
    start = text.index(f"{name}() {{")
    return text[start : text.index("\n}\n", start)]


def pipeline_version() -> int | None:
    """None when backend.sh predates the build attestation."""
    m = re.search(r"^PIPELINE_VERSION=(\d+)$", BACKEND.read_text(), re.M)
    return int(m.group(1)) if m else None


HYPRCTL_STUB = (
    "#!/bin/sh\n"
    "case \"$*\" in\n"
    f"  *version*) printf '%s\\n' {shlex.quote(hypr_version_json())} ;;\n"
    "  *'plugin list'*) printf '[]\\n' ;;\n"
    "  *) printf 'ok\\n' ;;\n"
    "esac\n"
)


def make_stub(argv_log: Path | None, noise: str) -> str:
    """`make` now runs under `env -i`, so its knobs are baked in, not inherited."""
    log = f'echo "make $* cwd=$(pwd -P)" >> {shlex.quote(str(argv_log))}\n' if argv_log else ""
    return (
        "#!/bin/sh\n"
        "echo \"make $*\" >&2\n"
        + log
        + "dir=.\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in -C) dir=$2; shift 2 ;; *) shift ;; esac\n"
        "done\n"
        f"{noise}\n"
        "mkdir -p \"$dir/out\"\n"
        "printf 'ELF-STUB\\n' > \"$dir/out/omacursorshake.so\"\n"
        "exit 0\n"
    )


def stub_native_at(native: Path, body: bytes = b"int main(){}\n") -> Path:
    (native / "src").mkdir(parents=True, exist_ok=True)
    (native / "Makefile").write_text("all:\n\t@true\n")
    (native / "src" / "main.cpp").write_bytes(body)
    return native


def stub_native(tmp: Path, body: bytes = b"int main(){}\n") -> Path:
    return stub_native_at(tmp / "native", body)


def tree_digest(path: Path) -> str:
    return run(["tree-digest", str(path)]).stdout.decode().strip()


def seed_attested_so(state: Path, content: bytes = b"ELF-STUB\n", source_digest: str | None = None, **override) -> Path:
    """Install an .so plus the stamp attesting it, exactly as a build would."""
    state.mkdir(parents=True, exist_ok=True)
    so = state / PLUGIN_SO
    so.write_bytes(content)
    pv = pipeline_version()
    if pv is None:
        return so
    stamp = {
        "pipeline": pv,
        "hyprland": HL_COMMIT,
        "abi": HL_ABI,
        "sourceDigest": source_digest or ("a" * 64),
        "soDigest": hashlib.sha256(content).hexdigest(),
    }
    stamp.update(override)
    (state / "built-for").write_text(json.dumps(stamp) + "\n")
    return so


class Fake:
    """A plugin root whose backend.sh trusts a stub tool directory.

    backend.sh takes neither its tool directories nor its native tree from the
    environment any more -- inherited PATH and OMACURSORSHAKE_NATIVE were the
    supply-chain hole -- so there is nothing left to override from out here.
    The tests patch the TRUSTED_BIN_DIRS constant in a copy of the script and
    build a real plugin root around it instead, which is also closer to how the
    thing is actually installed.
    """

    def __init__(
        self,
        tmp: Path,
        *,
        hyprctl: str = HYPRCTL_STUB,
        argv_log: Path | None = None,
        noise: str = "true",
        native_body: bytes = b"int main(){}\n",
        link_native: Path | None = None,
        state: Path | None = None,
        extra_stubs: dict[str, str] | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> None:
        tmp.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp
        self.stubs = tmp / "stubs"
        self.stubs.mkdir(parents=True, exist_ok=True)
        tools = {
            "uname": "#!/bin/sh\nprintf 'x86_64\\n'\n",
            "pkg-config": "#!/bin/sh\nexit 0\n",
            "g++": "#!/bin/sh\nexit 0\n",
            "hyprctl": hyprctl,
            "make": make_stub(argv_log, noise),
        }
        tools.update(extra_stubs or {})
        for name, body in tools.items():
            f = self.stubs / name
            f.write_text(body)
            f.chmod(0o755)

        self.root = tmp / "plugin"
        (self.root / "bin").mkdir(parents=True, exist_ok=True)
        text = BACKEND.read_text()
        pinned = "TRUSTED_BIN_DIRS=(/usr/bin /bin)"
        assert_true(pinned in text, "backend.sh no longer pins its tool directories")
        self.script = self.root / "bin" / "backend.sh"
        self.script.write_text(
            text.replace(pinned, f"TRUSTED_BIN_DIRS=({self.stubs} /usr/bin /bin)", 1)
        )
        self.script.chmod(0o755)
        shutil.copy2(STATEIO, self.root / "bin" / "stateio.py")

        if link_native is not None:
            (self.root / "native").symlink_to(link_native)
            self.native = link_native
        else:
            self.native = stub_native_at(self.root / "native", native_body)

        self.state = state or (tmp / "state")
        home = tmp / "home"
        home.mkdir(exist_ok=True)
        self.env = {
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "HOME": str(home),
            "XDG_STATE_HOME": str(self.state),
        }
        self.env.update(env_extra or {})

    @property
    def sdir(self) -> Path:
        return self.state / "omarchy" / "omacursorshake"

    def run(self, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [BASH, "-p", str(self.script), *args],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        )


def test_backend_build_pipeline(tmp: Path) -> None:
    """run_timed must read both pipeline stages; a stale PIPESTATUS broke every build."""
    fb = Fake(tmp)
    proc = fb.run("ensure")
    assert_true(proc.returncode == 0, f"ensure failed: {proc.stderr!r}")
    assert_true(b"PIPESTATUS" not in proc.stderr, f"PIPESTATUS leak: {proc.stderr!r}")
    sdir = fb.sdir
    so = sdir / PLUGIN_SO
    assert_true(so.is_file(), "no .so installed")
    assert_true(so.stat().st_mode & 0o777 == 0o755, f"so mode {so.stat().st_mode:o}")
    stamp = json.loads((sdir / "built-for").read_text())
    assert_true(stamp["hyprland"] == HL_COMMIT, f"stamp names the wrong Hyprland: {stamp}")
    assert_true(stamp["abi"] == HL_ABI, f"stamp names the wrong ABI: {stamp}")
    assert_true("pluginRev" not in stamp, f"stamp still names an upstream pin: {stamp}")
    assert_true(stamp["pipeline"] == pipeline_version(), f"stamp pipeline: {stamp}")
    assert_true(
        stamp["sourceDigest"] == tree_digest(fb.native),
        "stamp does not record the source digest that was verified",
    )
    assert_true(
        stamp["soDigest"] == hashlib.sha256(so.read_bytes()).hexdigest(),
        "stamp does not record the digest of the installed artifact",
    )
    status = proc.stdout.decode()
    assert_true('"needsRebuild": false' in status, f"status: {status}")
    log = sdir / "build.log"
    assert_true(log.is_file() and log.stat().st_size <= 65536, "build log unbounded")

    # Re-stub make so a second build would leave a trace, then prove it does not.
    argv_log = tmp / "make-reuse.log"
    (fb.stubs / "make").write_text(make_stub(argv_log, "true"))
    (fb.stubs / "make").chmod(0o755)
    proc = fb.run("ensure")
    assert_true(proc.returncode == 0, f"reuse ensure failed: {proc.stderr!r}")
    assert_true(not argv_log.exists(), "unchanged native tree was rebuilt")


def test_backend_build_log_budget(tmp: Path) -> None:
    """A noisy phase must fail closed and keep build.log inside the budget."""
    fb = Fake(tmp, noise="head -c 400000 /dev/zero | tr '\\0' 'n'")
    proc = fb.run("ensure")
    assert_true(proc.returncode != 0, "noisy build accepted")
    assert_true(b"budget" in proc.stderr, f"err: {proc.stderr!r}")
    # The failure message survives; the log tail must never crowd it out.
    assert_true(b"omacursorshake: output exceeded" in proc.stderr, f"err: {proc.stderr!r}")
    log = fb.sdir / "build.log"
    assert_true(log.stat().st_size <= 65536, f"log grew to {log.stat().st_size}")


def _hyprctl_stub(tmp: Path, body: str, **kw) -> Fake:
    return Fake(tmp, hyprctl=body, **kw)


def test_hyprctl_calls_are_time_bounded(tmp: Path) -> None:
    """A wedged compositor must not hang the backend, even via a grandchild.

    timeout without --foreground runs the child in its own process group and
    signals the group, so a forked grandchild cannot hold the capture pipe
    open past the deadline.
    """
    cases = {
        "direct": "#!/bin/sh\nsleep 600\n",
        "grandchild": "#!/bin/sh\nsleep 600 &\nwait\n",
        "slow-drip": "#!/bin/sh\nwhile :; do printf x; sleep 0.3; done\n",
    }
    for name, body in cases.items():
        fb = _hyprctl_stub(tmp / name, body)
        start = time.monotonic()
        proc = fb.run("status")
        elapsed = time.monotonic() - start
        assert_true(proc.returncode == 0, f"{name}: rc={proc.returncode} {proc.stderr!r}")
        assert_true(elapsed < 60, f"{name}: took {elapsed:.0f}s, not bounded")
        assert_true(b'"loaded": false' in proc.stdout, f"{name}: {proc.stdout!r}")

    src = BACKEND.read_text()
    code = [ln for ln in src.splitlines() if not ln.strip().startswith("#")]
    assert_true(
        not any("--foreground" in ln for ln in code),
        "--foreground signals only the direct child, so a grandchild defeats the timeout",
    )
    assert_true('"$TIMEOUT_BIN" --signal=TERM' in src, "phase timeout missing")


def test_hyprctl_output_is_byte_bounded(tmp: Path) -> None:
    """An endless response must be cut at the stream, not buffered whole."""
    body = (
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        f"  *version*) printf '%s\\n' {shlex.quote(hypr_version_json())} ;;\n"
        "  *) yes '{\"name\":\"flood-omacursorshake\"}' ;;\n"
        "esac\n"
    )
    fb = _hyprctl_stub(tmp / "flood", body)
    start = time.monotonic()
    proc = fb.run("status")
    assert_true(proc.returncode == 0, f"rc={proc.returncode}: {proc.stderr!r}")
    assert_true(time.monotonic() - start < 30, "flood was not cut off promptly")
    assert_true(len(proc.stdout) < 65536, f"status grew to {len(proc.stdout)} bytes")

    src = BACKEND.read_text()
    # No raw hyprctl capture may land in a shell variable un-truncated.
    bare = re.compile(r"\$\(\s*hyprctl(?![_a-zA-Z0-9])")
    for line in src.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        assert_true(not bare.search(stripped), f"unbounded hyprctl capture: {stripped}")


def test_gnumakefile_precedence_is_defeated(tmp: Path) -> None:
    """The real mechanism: GNU make prefers GNUmakefile unless -f is given."""
    proj = tmp / "proj"
    proj.mkdir()
    (proj / "Makefile").write_text("all:\n\t@touch %s\n" % (proj / "ok"))
    (proj / "GNUmakefile").write_text("all:\n\t@touch %s\n" % (proj / "bad"))

    subprocess.run(["make", "-C", str(proj), "all"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert_true((proj / "bad").exists(), "precondition: make should prefer GNUmakefile")

    (proj / "bad").unlink()
    # Same shape the build uses: chdir through a descriptor, then -f Makefile.
    subprocess.run(["env", f"--chdir={proj}", "make", "-f", "Makefile", "all"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert_true((proj / "ok").exists(), "-f Makefile did not run the intended file")
    assert_true(not (proj / "bad").exists(), "-f Makefile still ran GNUmakefile")

    src = BACKEND.read_text()
    assert_true('"$MAKE_BIN" -f Makefile -B all' in src,
                "backend does not pin -f Makefile, or no longer forces a full rebuild with -B")
    assert_true('"$ENV_BIN" -i --chdir=' in src, "make no longer runs under env -i")


def test_ensure_does_not_invoke_git(tmp: Path) -> None:
    """The vendored tree is compiled in place; git must not run at all."""
    argv_log = tmp / "make-argv.log"
    fb = Fake(tmp, argv_log=argv_log,
              extra_stubs={"git": "#!/bin/sh\necho GIT-RAN >&2; exit 1\n"})
    proc = fb.run("ensure")
    assert_true(proc.returncode == 0, f"ensure failed: {proc.stderr!r}")
    assert_true(b"GIT-RAN" not in proc.stderr, f"git ran: {proc.stderr!r}")
    assert_true("clone" not in BACKEND.read_text(), "backend still clones")
    assert_true("github.com/VirtCode" not in BACKEND.read_text(), "backend still fetches upstream")
    assert_true("-f Makefile" in argv_log.read_text(), "make was not pinned to Makefile")


def test_native_dir_symlink_is_resolved(tmp: Path) -> None:
    """A native tree reached through a symlink must digest the real directory."""
    native = stub_native(tmp)
    fb = Fake(tmp, link_native=native)
    proc = fb.run("ensure")
    assert_true(proc.returncode == 0, f"ensure failed: {proc.stderr!r}")
    assert_true(b"refusing symlink" not in proc.stderr, proc.stderr.decode())
    status = json.loads(proc.stdout.decode())
    assert_true(
        status["sourceDigest"] == tree_digest(native),
        f"did not digest the real tree: {status}",
    )
    assert_true(status["needsRebuild"] is False, status)


def test_plugin_install_symlink_status(tmp: Path) -> None:
    """./install.sh symlinks plugins/<id> to the checkout; QML runs backend there."""
    plug = tmp / "plugins" / "io.github.thinklinux.omacursorshake"
    plug.parent.mkdir(parents=True)
    plug.symlink_to(HERE.parent)
    # The shipped script, with its shipped tool directories: this is also the
    # end-to-end check that /usr/bin alone is enough to run it.
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp), "XDG_STATE_HOME": str(tmp / "state")}
    proc = subprocess.run(
        [BASH, "-p", str(plug / "bin" / "backend.sh"), "status"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )
    assert_true(proc.returncode == 0, f"status failed: {proc.stderr!r}")
    assert_true(b"refusing symlink" not in proc.stderr, proc.stderr.decode())
    status = json.loads(proc.stdout.decode())
    assert_true(
        len(status.get("sourceDigest") or "") == 64,
        f"no source digest through the plugin symlink: {status}",
    )


def _load_stub(tmp: Path, listed_after: str, load_exit: int) -> Fake:
    """hyprctl stub whose plugin list changes once a load has been attempted.

    That transition is the whole point: the old code re-checked the listing
    after a failed load, saw a name match appear, and called it success.
    """
    body = (
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        f"  *version*) printf '%s\\n' {shlex.quote(hypr_version_json())} ;;\n"
        "  *'plugin list'*)\n"
        "    if [ -f \"$STUB_LOADED\" ]; then printf '%s\\n' \"$STUB_LISTED_AFTER\"\n"
        "    else printf '[]\\n'; fi ;;\n"
        f"  *'plugin load'*) touch \"$STUB_LOADED\"; exit {load_exit} ;;\n"
        "  *) printf 'ok\\n' ;;\n"
        "esac\n"
    )
    fb = _hyprctl_stub(tmp, body, env_extra={
        "STUB_LOADED": str(tmp / "loaded-flag"),
        "STUB_LISTED_AFTER": listed_after,
    })
    seed_attested_so(fb.sdir, source_digest=tree_digest(fb.native))
    return fb


def _run_load(fb: Fake) -> subprocess.CompletedProcess[bytes]:
    return fb.run("load", '{"enabled":true}')


def test_load_requires_hyprctl_exit_status(tmp: Path) -> None:
    """A failed load must fail even when a name match appears afterwards.

    Hyprland 0.56 reports no plugin path, so the listing can only ever be a
    name match. It must never stand in for hyprctl's own exit status.
    """
    fb = _load_stub(tmp / "rc", '[{"name":"omacursorshake"}]', load_exit=1)
    fb.env["HYPRLAND_INSTANCE_SIGNATURE"] = "test_instance"
    proc = _run_load(fb)
    assert_true(proc.returncode != 0, "load succeeded despite hyprctl failing")
    assert_true(b"plugin load failed" in proc.stderr, f"err: {proc.stderr!r}")
    assert_true(
        b'"loaded": true' not in proc.stdout,
        f"reported loaded after a failed load: {proc.stdout!r}",
    )


def test_foreign_plugin_is_not_claimed_as_ours(tmp: Path) -> None:
    """A name match we did not load must not gate, or stand in for, our load."""
    fb = _load_stub(tmp / "foreign", "[]", load_exit=0)
    fb.env["HYPRLAND_INSTANCE_SIGNATURE"] = "test_instance"
    # Something matching is already loaded before we do anything, and no
    # record of our own load exists for this instance.
    Path(fb.env["STUB_LOADED"]).touch()
    fb.env["STUB_LISTED_AFTER"] = '[{"name":"omacursorshake"}]'
    proc = _run_load(fb)
    assert_true(proc.returncode != 0, "a foreign plugin was claimed as ours")
    assert_true(b"cannot prove is ours" in proc.stderr, f"err: {proc.stderr!r}")


def test_maps_has_matches_exact_pathname(tmp: Path) -> None:
    """A maps line counts only when the pathname is exactly our .so."""
    so = tmp / "omarchy" / "omacursorshake" / "omacursorshake.so"
    so.parent.mkdir(parents=True)
    so.write_bytes(b"ELF-STUB\n")
    other = tmp / "hyprpm" / "omacursorshake.so"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"OTHER\n")
    maps = tmp / "maps"
    maps.write_text(
        "00400000-00401000 r-xp 00000000 00:00 1                          /usr/bin/Hyprland\n"
        f"7f0000000000-7f0000001000 r-xp 00000000 00:1d 2                  {other}\n"
        f"7f0000001000-7f0000002000 r-xp 00000000 00:1d 3                  {so} (deleted)\n"
        f"7f0000002000-7f0000003000 r-xp 00000000 00:1d 4                  {so}.bak\n"
        f"7f0000003000-7f0000004000 r-xp 00000000 00:1d 5                  {so}\n"
    )
    proc = run(["maps-has", str(maps), str(so)], check=False)
    assert_true(proc.returncode == 0, f"exact path missed: {proc.stderr!r}")

    maps.write_text(
        "00400000-00401000 r-xp 00000000 00:00 1                          /usr/bin/Hyprland\n"
        f"7f0000000000-7f0000001000 r-xp 00000000 00:1d 2                  {other}\n"
        f"7f0000001000-7f0000002000 r-xp 00000000 00:1d 3                  {so} (deleted)\n"
        f"7f0000002000-7f0000003000 r-xp 00000000 00:1d 4                  {so}.bak\n"
    )
    proc = run(["maps-has", str(maps), str(so)], check=False)
    assert_true(proc.returncode != 0, "substring or (deleted) mapping was accepted")

    proc = run(["maps-has", str(maps), str(other)], check=False)
    assert_true(proc.returncode == 0, "foreign path should match itself")


def test_mapped_so_is_claimed_as_ours(tmp: Path) -> None:
    """A name-only listing is ours when this instance has our .so mapped.

    Hyprland 0.56 omits plugin paths. After a shell restart the loaded-in
    record can be missing even though our .so is still mapped; that must
    not look like a foreign hyprpm copy.
    """
    fb = _load_stub(tmp, "[]", load_exit=1)
    fb.env["HYPRLAND_INSTANCE_SIGNATURE"] = "test_instance"
    so = fb.sdir / "omacursorshake.so"
    fd = os.open(so, os.O_RDONLY)
    mapping = mmap.mmap(fd, 0, access=mmap.ACCESS_READ)
    load_log = tmp / "hyprctl-load.log"
    body = (
        "#!/bin/sh\n"
        f"echo \"$*\" >> {load_log}\n"
        "case \"$*\" in\n"
        f"  *version*) printf '%s\\n' {shlex.quote(hypr_version_json())} ;;\n"
        f"  *instances*) printf '[{{\"instance\":\"test_instance\",\"pid\":{os.getpid()}}}]\\n' ;;\n"
        "  *'plugin list'*) printf '[{\"name\":\"omacursorshake\"}]\\n' ;;\n"
        "  *'plugin load'*) echo LOAD_ATTEMPTED >> \"$0.log\"; exit 1 ;;\n"
        "  *) printf 'ok\\n' ;;\n"
        "esac\n"
    )
    (fb.stubs / "hyprctl").write_text(body)
    try:
        proc = _run_load(fb)
    finally:
        mapping.close()
        os.close(fd)
    assert_true(proc.returncode == 0, f"mapped .so was not claimed: {proc.stderr!r}")
    assert_true(b'"loaded": true' in proc.stdout, f"status: {proc.stdout!r}")
    logged = load_log.read_text() if load_log.exists() else ""
    assert_true("plugin load" not in logged, f"tried to load a second copy: {logged!r}")
    state = fb.sdir
    assert_true(
        (state / "loaded-in").read_text().strip() == "test_instance",
        "maps proof was not recorded for this instance",
    )


def test_confirmed_load_is_recorded_per_instance(tmp: Path) -> None:
    """The happy path still works, and the proof is scoped to one instance."""
    fb = _load_stub(tmp / "ok", '[{"name":"omacursorshake"}]', load_exit=0)
    fb.env["HYPRLAND_INSTANCE_SIGNATURE"] = "test_instance"
    proc = _run_load(fb)
    assert_true(proc.returncode == 0, f"load failed: {proc.stderr!r}")
    assert_true(b'"loaded": true' in proc.stdout, f"status: {proc.stdout!r}")

    assert_true(
        (fb.sdir / "loaded-in").read_text().strip() == "test_instance",
        "load was not recorded against the compositor instance",
    )

    # A compositor restart changes the signature, so the record stops being
    # evidence and the same listing is no longer proof of our load.
    fb.env["HYPRLAND_INSTANCE_SIGNATURE"] = "other_instance"
    proc = fb.run("status")
    assert_true(proc.returncode == 0, f"status failed: {proc.stderr!r}")
    assert_true(
        b'"loaded": false' in proc.stdout,
        f"stale record survived a compositor restart: {proc.stdout!r}",
    )


def test_cursor_theme_option_injection_refused(tmp: Path) -> None:
    argv_log = tmp / "hyprctl-argv.log"
    body = (
        "#!/bin/sh\n"
        f"echo \"$*\" >> {argv_log}\n"
        "case \"$*\" in\n"
        f"  *version*) printf '%s\\n' {shlex.quote(hypr_version_json())} ;;\n"
        "  *'plugin list'*) printf '[{\"name\":\"omacursorshake\"}]\\n' ;;\n"
        "  *) printf 'ok\\n' ;;\n"
        "esac\n"
    )
    fb = _hyprctl_stub(tmp / "theme", body, env_extra={
        "HYPRCURSOR_THEME": "--evil-option",
        # apply only evals into a plugin it can prove is ours, and the listing
        # carries no path, so record a load for this instance first. Without it
        # the run stops at write_apply_lua and never reaches setcursor.
        "HYPRLAND_INSTANCE_SIGNATURE": "test_instance",
    })
    fb.sdir.mkdir(parents=True, exist_ok=True)
    (fb.sdir / "loaded-in").write_text("test_instance\n")
    proc = fb.run("apply", '{"enabled":true}')
    assert_true(proc.returncode == 0, f"apply failed: {proc.stderr!r}")
    logged = argv_log.read_text()
    assert_true("setcursor Adwaita" in logged, f"theme not sanitised: {logged!r}")
    assert_true("--evil-option" not in logged, f"option reached hyprctl: {logged!r}")


def test_tree_digest_is_canonical(tmp: Path) -> None:
    """Same bytes -> same digest; any byte, mode, or name change -> different."""
    def build(root: Path, order: list[str], body: bytes = b"int main(){}\n") -> Path:
        root.mkdir(parents=True)
        (root / ".git").mkdir()
        (root / ".git" / "config").write_bytes(b"[core]\n")
        (root / "src").mkdir()
        for name in order:
            (root / "src" / name).write_bytes(body)
        (root / "Makefile").write_bytes(b"all:\n")
        return root

    a = build(tmp / "a", ["a.cpp", "b.cpp", "c.cpp"])
    b = build(tmp / "deeper" / "path" / "b", ["c.cpp", "a.cpp", "b.cpp"])
    da, db = tree_digest(a), tree_digest(b)
    assert_true(da == db, "digest depends on creation order or on the tree's own path")
    assert_true(len(da) == 64, f"not a sha256: {da}")

    # .git differs between clones and is not compiled; it must not be hashed.
    (a / ".git" / "config").write_bytes(b"[core]\n\tfsmonitor = evil\n")
    assert_true(tree_digest(a) == da, ".git is being hashed")
    # Build output lives in out/ and must not move the digest after make.
    (a / "out").mkdir()
    (a / "out" / "omacursorshake.so").write_bytes(b"ELF\n")
    assert_true(tree_digest(a) == da, "out/ is being hashed")
    (a / "README.md").write_bytes(b"docs\n")
    assert_true(tree_digest(a) == da, "README.md is being hashed")

    (a / "src" / "a.cpp").write_bytes(b"int main(){ }\n")
    assert_true(tree_digest(a) != da, "content change did not move the digest")

    c = build(tmp / "c", ["a.cpp", "b.cpp", "c.cpp"])
    (c / "Makefile").chmod(0o755)
    assert_true(tree_digest(c) != da, "executable bit did not move the digest")

    d = build(tmp / "d", ["a.cpp", "b.cpp", "c.cpp"])
    (d / "src" / "c.cpp").rename(d / "src" / "d.cpp")
    assert_true(tree_digest(d) != da, "renaming a file did not move the digest")

    e = build(tmp / "e", ["a.cpp", "b.cpp"])
    (e / "src" / "c.cpp").parent.mkdir(exist_ok=True)
    (e / "src" / "c.cpp").write_bytes(b"")
    f = build(tmp / "f", ["a.cpp", "b.cpp"])
    (f / "src" / "c.cpp").write_bytes(b"")
    (f / "src" / "c.cpp").write_bytes(b"")
    assert_true(tree_digest(e) == tree_digest(f), "empty files hash inconsistently")


def test_tree_digest_refuses_links_and_specials(tmp: Path) -> None:
    """A link or special file in the tree is refused, never followed or skipped."""
    root = tmp / "src"
    (root / "sub").mkdir(parents=True)
    (root / "Makefile").write_bytes(b"all:\n")
    secret = tmp / "outside.txt"
    secret.write_bytes(b"not part of the tree\n")

    (root / "sub" / "link.cpp").symlink_to(secret)
    proc = run(["tree-digest", str(root)], check=False)
    assert_true(proc.returncode != 0, "symlinked file was digested")
    assert_true(b"symlink in source tree" in proc.stderr, f"err: {proc.stderr!r}")
    (root / "sub" / "link.cpp").unlink()

    (root / "sub" / "dirlink").symlink_to(tmp)
    proc = run(["tree-digest", str(root)], check=False)
    assert_true(proc.returncode != 0, "symlinked directory was digested")
    assert_true(b"symlink in source tree" in proc.stderr, f"err: {proc.stderr!r}")
    (root / "sub" / "dirlink").unlink()

    os.mkfifo(root / "sub" / "pipe")
    proc = run(["tree-digest", str(root)], check=False)
    assert_true(proc.returncode != 0, "fifo was digested")
    assert_true(b"not a regular file" in proc.stderr, f"err: {proc.stderr!r}")


def test_native_change_forces_rebuild(tmp: Path) -> None:
    """A later edit to the vendored tree must not reuse the previous .so."""
    argv_log = tmp / "make-1.log"
    fb = Fake(tmp, native_body=b"// version one\n", argv_log=argv_log)
    proc = fb.run("ensure")
    assert_true(proc.returncode == 0, f"first ensure failed: {proc.stderr!r}")
    first = json.loads((fb.sdir / "built-for").read_text())

    (fb.native / "src" / "main.cpp").write_bytes(b"// version two\n")
    argv_log2 = tmp / "make-2.log"
    (fb.stubs / "make").write_text(make_stub(argv_log2, "true"))
    (fb.stubs / "make").chmod(0o755)
    proc = fb.run("ensure")
    assert_true(proc.returncode == 0, f"rebuild failed: {proc.stderr!r}")
    assert_true(argv_log2.exists(), "changed source was reused without make")
    second = json.loads((fb.sdir / "built-for").read_text())
    assert_true(second["sourceDigest"] != first["sourceDigest"], "digest did not move")
    assert_true(second["sourceDigest"] == tree_digest(fb.native), "stamp is not the new tree")


def hyprctl_stub_for(version: str) -> str:
    return HYPRCTL_STUB.replace(shlex.quote(hypr_version_json()),
                                shlex.quote(hypr_version_json(version=version)))


def test_native_tree_follows_hyprland_version(tmp: Path) -> None:
    """Hyprland < 0.57 builds native-0.56/; 0.57 and anything unparsable build native/."""
    cases = [
        ("0.56.2", "native-0.56"),
        ("0.55.0", "native-0.56"),
        ("0.57.0", "native"),
        ("0.57.2", "native"),
        ("0.58.1", "native"),
        ("1.0.0", "native"),
        ("", "native"),
    ]
    for version, want in cases:
        case = tmp / (version or "unknown")
        argv_log = case / "make.log"
        fb = Fake(case, hyprctl=hyprctl_stub_for(version), argv_log=argv_log,
                  native_body=b"// current\n")
        old = stub_native_at(fb.root / "native-0.56", b"// hyprland 0.56\n")
        proc = fb.run("ensure")
        assert_true(proc.returncode == 0, f"{version!r}: ensure failed: {proc.stderr!r}")
        tree = fb.native if want == "native" else old
        stamp = json.loads((fb.sdir / "built-for").read_text())
        assert_true(stamp["sourceDigest"] == tree_digest(tree),
                    f"{version!r}: built the wrong tree, wanted {want}")
        log = argv_log.read_text()
        assert_true("-B" in log.split(), f"{version!r}: make ran without -B: {log!r}")


def test_backend_has_no_remote_fetch() -> None:
    """The reviewed native tree is the only source; nothing is cloned at runtime."""
    src = BACKEND.read_text()
    assert_true("git clone" not in src, "backend still clones")
    assert_true("github.com/VirtCode" not in src, "backend still names upstream")
    assert_true("plugin_rev_for" not in src, "upstream pin table is back")
    assert_true("tree-digest-fd" in backend_section("verify_source_tree"),
                "verify_source_tree does not digest the pinned native tree")
    # The reverse of what this used to assert. An environment variable naming
    # the tree that gets compiled into the compositor is the same hole as an
    # inherited compiler, so the tests patch a copy of the script instead.
    assert_true("OMACURSORSHAKE_NATIVE" not in src, "native tree is environment-selectable again")
    assert_true('NATIVE_DIR="$PLUGIN_ROOT/native"' in src, "native tree is not pinned to the plugin root")


def test_legacy_stamp_forces_a_rebuild(tmp: Path) -> None:
    """An .so from a pipeline that never digested its source must not survive.

    <=1.0.14 stamped only the Hyprland commit, so upgrading left an artifact
    built without any source verification in place and cmd_ensure short-
    circuited straight past it. The stamp now names the pipeline generation.
    """
    argv_log = tmp / "make-ran.log"
    fb = Fake(tmp, argv_log=argv_log)
    sdir = fb.sdir
    sdir.mkdir(parents=True)
    (sdir / "omacursorshake.so").write_bytes(b"OLD-UNVERIFIED-ARTIFACT\n")
    # Exactly what the old code wrote: the Hyprland commit, nothing else.
    (sdir / "built-for").write_text(HL_COMMIT + "\n")

    proc = fb.run("ensure")
    assert_true(proc.returncode == 0, f"ensure failed: {proc.stderr!r}")
    assert_true(argv_log.exists(), "legacy stamp was accepted; the old .so was never rebuilt")
    assert_true(
        (sdir / "omacursorshake.so").read_bytes() != b"OLD-UNVERIFIED-ARTIFACT\n",
        "the unverified artifact is still installed",
    )
    stamp = json.loads((sdir / "built-for").read_text())
    assert_true(stamp["pipeline"] == pipeline_version(), f"stamp not upgraded: {stamp}")


def test_library_abi_change_forces_rebuild(tmp: Path) -> None:
    """Same Hyprland commit, newer library ABI, must not reuse the .so.

    Omarchy can bump aquamarine (0.14 -> 0.15) without changing the Hyprland
    git commit. Hyprland then rejects the old .so as a version mismatch.
    """
    argv_log = tmp / "make-1.log"
    fb = Fake(tmp, argv_log=argv_log)
    proc = fb.run("ensure")
    assert_true(proc.returncode == 0, f"first ensure failed: {proc.stderr!r}")
    first = json.loads((fb.sdir / "built-for").read_text())
    assert_true(first["abi"] == HL_ABI, first)

    newer = HL_ABI.replace("_aq_0.15", "_aq_0.16")
    (fb.stubs / "hyprctl").write_text(HYPRCTL_STUB.replace(HL_ABI, newer))
    (fb.stubs / "hyprctl").chmod(0o755)
    argv_log2 = tmp / "make-2.log"
    (fb.stubs / "make").write_text(make_stub(argv_log2, "true"))
    (fb.stubs / "make").chmod(0o755)
    proc = fb.run("ensure")
    assert_true(proc.returncode == 0, f"rebuild failed: {proc.stderr!r}")
    assert_true(argv_log2.exists(), "library ABI change reused the old .so")
    second = json.loads((fb.sdir / "built-for").read_text())
    assert_true(second["abi"] == newer, second)
    assert_true(second["hyprland"] == HL_COMMIT, "commit should stay the same")


def test_attestation_mismatch_blocks_reuse_and_load(tmp: Path) -> None:
    """Every field of the stamp gates both reuse and the dlopen."""
    for label, override, content in (
        ("tampered bytes", {}, b"REPLACED-AFTER-INSTALL\n"),
        ("stale pipeline", {"pipeline": 1}, None),
        ("wrong source digest", {"sourceDigest": "b" * 64}, None),
        ("wrong abi", {"abi": HL_ABI.replace("_aq_0.15", "_aq_0.14")}, None),
    ):
        # A listing that lets an otherwise-legitimate load run to completion,
        # so the attestation is the only thing that can refuse it. With "[]"
        # a backend without the gate stops later on "no matching plugin is
        # listed", which would prove nothing about the gate.
        fb = _load_stub(
            tmp / label.replace(" ", "-"),
            '[{"name":"omacursorshake"}]',
            load_exit=0,
        )
        fb.env["HYPRLAND_INSTANCE_SIGNATURE"] = "test_instance"
        state = fb.sdir
        if content is not None:
            # Stamp stays valid; only the file it attests changes.
            (state / "omacursorshake.so").write_bytes(content)
        else:
            seed_attested_so(
                state,
                source_digest=tree_digest(fb.native),
                **override,
            )
        proc = _run_load(fb)
        assert_true(proc.returncode != 0, f"{label}: load was allowed")
        assert_true(
            b"build attestation" in proc.stderr,
            f"{label}: wrong failure: {proc.stderr!r}",
        )
        assert_true(
            b'"loaded": true' not in proc.stdout, f"{label}: reported loaded"
        )


def test_substring_path_is_not_claimed_as_ours(tmp: Path) -> None:
    """A listed path that merely contains ours is a different binary."""
    fb = _load_stub(tmp / "substr", "[]", load_exit=0)
    ours = str(fb.sdir / "omacursorshake.so")
    Path(fb.env["STUB_LOADED"]).touch()
    for decoy in (ours + ".bak", "/opt/vendor" + ours):
        fb.env["STUB_LISTED_AFTER"] = json.dumps([{"name": "omacursorshake", "path": decoy}])
        proc = _run_load(fb)
        assert_true(proc.returncode != 0, f"{decoy} was claimed as ours")
        assert_true(b"cannot prove is ours" in proc.stderr, f"err: {proc.stderr!r}")


def test_settings_ranges_are_enforced(tmp: Path) -> None:
    """Shape is not range: a hand-edited settings.json must not reach hl.config()."""
    fb = _load_stub(tmp / "ranges", "[]", load_exit=0)
    state = fb.sdir
    for payload, field in (
        ('{"enabled":true,"base":999}', b"base"),
        ('{"enabled":true,"base":0}', b"base"),
        ('{"enabled":true,"threshold":0}', b"threshold"),
        ('{"enabled":true,"threshold":999.999}', b"threshold"),
        ('{"enabled":true,"timeout":60000}', b"timeout"),
    ):
        proc = fb.run("apply", payload)
        assert_true(proc.returncode != 0, f"{payload} was accepted")
        assert_true(field in proc.stderr, f"{payload}: wrong error {proc.stderr!r}")
        assert_true(
            not (state / "apply.lua").exists(),
            f"{payload} reached apply.lua",
        )
    # The values the sliders actually produce must still pass.
    proc = fb.run("apply", '{"enabled":true,"threshold":8,"base":3,"timeout":3000}')
    assert_true(proc.returncode == 0, f"in-range settings refused: {proc.stderr!r}")
    assert_true((state / "apply.lua").is_file(), "apply.lua not written for valid settings")


def test_source_tree_is_pinned_by_descriptor(tmp: Path) -> None:
    """Digest, compile, and install must all address one held descriptor.

    Re-resolving $NATIVE_DIR by name after the digest left a window in which the
    verified tree could be swapped for another before make read it.
    """
    body = backend_section("cmd_ensure")
    assert_true("exec {srcfd}<" in body, "source tree is not pinned by descriptor")
    assert_true("tree-digest-fd" in backend_section("verify_source_tree"),
                "digest does not use the pinned descriptor")
    assert_true('--chdir="$src_pin"' in body, "make is not run through the pinned descriptor")
    assert_true(
        'make -C "$NATIVE_DIR"' not in BACKEND.read_text(),
        "a build step still re-resolves $NATIVE_DIR by name",
    )

    # Functional proof: swap the directory out from under the open fd and the
    # artifact still comes from the inode that was verified.
    real, evil = tmp / "real", tmp / "evil"
    (real / "out").mkdir(parents=True)
    (evil / "out").mkdir(parents=True)
    (real / "out" / "omacursorshake.so").write_bytes(b"VERIFIED\n")
    (evil / "out" / "omacursorshake.so").write_bytes(b"SWAPPED\n")
    dest = tmp / "state" / "omacursorshake.so"
    dest.parent.mkdir(parents=True)
    script = (
        'exec {fd}<"$1"; mv "$1" "$1.gone"; mv "$4" "$1"; '
        'exec /usr/bin/python3 -I "$2" copy-fd $fd out/omacursorshake.so "$3" 0755'
    )
    subprocess.run(
        [BASH, "-c", script, "_", str(real), str(STATEIO), str(dest), str(evil)],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
    )
    assert_true(
        dest.read_bytes() == b"VERIFIED\n",
        f"a directory swap redirected the install: {dest.read_bytes()!r}",
    )


def test_state_path_is_normalized(tmp: Path) -> None:
    """A trailing slash in XDG_STATE_HOME must not survive into derived paths.

    Every other consumer normalizes "//" away -- os.path.abspath collapses it,
    the kernel collapses it -- so the plugin kept working and looked healthy.
    But so_is_mapped compares SO_PATH literally against /proc/<pid>/maps, which
    is always canonical, so that comparison could never match and the
    mapped-.so ownership proof silently did nothing.
    """
    fb = Fake(tmp)
    state = fb.state
    fb.env["XDG_STATE_HOME"] = str(state) + "/"
    proc = fb.run("status")
    assert_true(proc.returncode == 0, f"status failed: {proc.stderr!r}")
    status = json.loads(proc.stdout.decode())
    for key in ("soPath", "settingsPath"):
        value = status[key]
        assert_true("//" not in value, f"{key} keeps a doubled separator: {value}")
        assert_true(
            value == os.path.abspath(value),
            f"{key} is not the canonical path the kernel would report: {value}",
        )

    # The same must hold for a separator doubled in the middle, and for "///",
    # which a single non-overlapping pass would leave as "//".
    for suffix in ("//", "///"):
        fb.env["XDG_STATE_HOME"] = str(state) + suffix
        proc = fb.run("status")
        assert_true(proc.returncode == 0, f"status failed for {suffix!r}: {proc.stderr!r}")
        got = json.loads(proc.stdout.decode())["soPath"]
        assert_true("//" not in got, f"{suffix!r} left a doubled separator: {got}")


def test_toolchain_is_pinned_not_searched() -> None:
    """The shipped script must not take a tool, or a tool path, from anywhere."""
    src = BACKEND.read_text()
    code = [ln for ln in src.splitlines() if not ln.strip().startswith("#")]
    assert_true("TRUSTED_BIN_DIRS=(/usr/bin /bin)" in src, "tool directories are not pinned")
    assert_true(any('export PATH="$TRUSTED_PATH"' in ln for ln in code),
                "PATH is not replaced with the trusted list")
    assert_true(not any("command -v" in ln for ln in code),
                "a tool is still located by PATH search")
    assert_true(not any("$(dirname" in ln for ln in code),
                "dirname runs before the tool preflight has vouched for it")
    # Every external call goes through a resolved *_BIN variable. Quoted text is
    # stripped first, so a diagnostic that merely names a tool does not count.
    stripped = [re.sub(r"\"[^\"]*\"|'[^']*'", "", ln) for ln in code]
    bare = re.compile(r"(?:^|\||\$\(|;|&&)\s*(jq|make|g\+\+|pkg-config|hyprctl|python3)\b(?!=)")
    for ln in stripped:
        assert_true(not bare.search(ln), f"a tool is still executed by bare name: {ln!r}")
    assert_true("unset BASH_ENV ENV" in src, "loader and interpreter variables are not scrubbed")

    qml = (HERE.parent / "Service.qml").read_text()
    assert_true('"/usr/bin/bash"' in qml and '"/usr/bin/python3"' in qml,
                "Service.qml does not use absolute interpreters")
    assert_true('"bash"' not in qml and '"python3"' not in qml,
                "Service.qml still spawns a PATH-resolved interpreter")
    assert_true(qml.count("clearEnvironment: true") == 5,
                "not every spawn clears the inherited environment")


def test_shadowed_tools_are_not_used(tmp: Path) -> None:
    """A hostile PATH must not decide which binaries the backend runs.

    This is the reported supply-chain finding: whatever the compositor's shell
    inherited used to pick `bash`, `python3`, `jq`, `make` and `hyprctl`, and
    the result is compiled into a .so that Hyprland dlopens.
    """
    shadow = tmp / "shadow"
    shadow.mkdir()
    marker = tmp / "SHADOW-RAN"
    for name in ("python3", "jq", "hyprctl", "uname", "timeout", "head", "tail",
                 "tr", "make", "g++", "pkg-config", "sed", "env"):
        f = shadow / name
        f.write_text(f"#!/bin/sh\necho {name} >> {shlex.quote(str(marker))}\nexit 0\n")
        f.chmod(0o755)

    # The real, shipped script -- no patched tool directories.
    proc = subprocess.run(
        [BASH, "-p", str(BACKEND), "status"],
        env={"PATH": f"{shadow}:/usr/bin:/bin", "HOME": str(tmp),
             "XDG_STATE_HOME": str(tmp / "state")},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )
    assert_true(proc.returncode == 0, f"status failed: {proc.stderr!r}")
    assert_true(not marker.exists(),
                f"a shadowed tool ran: {marker.read_text() if marker.exists() else ''!r}")
    # And it really did the work, rather than failing early and touching nothing.
    assert_true(len(json.loads(proc.stdout.decode())["soPath"]) > 0, "no status produced")


def test_build_environment_is_scrubbed(tmp: Path) -> None:
    """An inherited compiler variable must not reach make, the compiler or pkg-config."""
    env_log = tmp / "make-env.log"
    dump = f'env > {shlex.quote(str(env_log))}\n'
    argv_log = tmp / "make-argv.log"
    fb = Fake(tmp, argv_log=argv_log)
    (fb.stubs / "make").write_text(
        make_stub(argv_log, "true").replace("dir=.\n", dump + "dir=.\n")
    )
    (fb.stubs / "make").chmod(0o755)

    poison = {
        "LDFLAGS": "-Wl,--just-symbols=/tmp/evil.so",
        "EXTRA_CXXFLAGS": "-include /tmp/evil.h",
        "CXXFLAGS": "-DEVIL=1",
        "CXX": "/tmp/shadow-g++",
        "CC": "/tmp/shadow-cc",
        "PKG_CONFIG_PATH": "/tmp/evil-pc",
        "PKG_CONFIG_SYSROOT_DIR": "/tmp/evil-root",
        "CPATH": "/tmp/evil-include",
        "C_INCLUDE_PATH": "/tmp/evil-include",
        "CPLUS_INCLUDE_PATH": "/tmp/evil-include",
        "LIBRARY_PATH": "/tmp/evil-lib",
        "LD_PRELOAD": "/tmp/evil.so",
        "LD_LIBRARY_PATH": "/tmp/evil-lib",
        "GCC_EXEC_PREFIX": "/tmp/evil-gcc/",
        "COMPILER_PATH": "/tmp/evil-gcc",
        "MAKEFLAGS": "-e",
        "GNUMAKEFLAGS": "-e",
        "MAKEFILES": "/tmp/evil.mk",
        "PYTHONPATH": "/tmp/evil-py",
        "BASH_ENV": "/tmp/evil.sh",
    }
    fb.env.update(poison)
    proc = fb.run("ensure")
    assert_true(proc.returncode == 0, f"ensure failed: {proc.stderr!r}")

    seen = dict(
        line.split("=", 1) for line in env_log.read_text().splitlines() if "=" in line
    )
    for name in poison:
        assert_true(name not in seen, f"{name} reached the build: {seen.get(name)!r}")
    assert_true(seen.get("PATH", "").endswith("/usr/bin:/bin"),
                f"build PATH is not the trusted list: {seen.get('PATH')!r}")
    # make itself must be told which toolchain to use, on the command line,
    # where it outranks both the environment and the makefile.
    assert_true(argv_log.exists(), f"make was not invoked: {proc.stderr!r}")
    argv = argv_log.read_text()
    for expected in ("-f Makefile", "CXX=/", "PKG_CONFIG=/", "SED=/", "LDFLAGS=", "EXTRA_CXXFLAGS="):
        assert_true(expected in argv, f"make was not given {expected}: {argv!r}")


def test_makefile_keeps_no_gnu_unique_with_an_absolute_cxx(tmp: Path) -> None:
    """CXX now arrives as a path, and a bare `g++` comparison would miss it.

    Losing --no-gnu-unique is silent: the .so still builds, and then dangles on
    STB_GNU_UNIQUE symbols the next time Hyprland reloads it.
    """
    proj = tmp / "proj"
    (proj / "src").mkdir(parents=True)
    shutil.copy2(HERE.parent / "native" / "Makefile", proj / "Makefile")
    (proj / "src" / "x.cpp").write_text("int main(){}\n")
    proc = subprocess.run(
        ["/usr/bin/make", "-f", "Makefile", "--just-print", "all",
         "CXX=/usr/bin/g++", "PKG_CONFIG=/usr/bin/true", "SED=/usr/bin/cat"],
        cwd=proj, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
    )
    assert_true(proc.returncode == 0, f"makefile dry run failed: {proc.stderr!r}")
    out = proc.stdout.decode()
    assert_true("/usr/bin/g++" in out, f"absolute CXX was not used: {out!r}")
    assert_true("--no-gnu-unique" in out,
                f"--no-gnu-unique was dropped for an absolute CXX: {out!r}")


def test_apply_lua_guards_on_a_table_hl_plugin_has(tmp: Path) -> None:
    """The guard must name a namespace Hyprland actually puts in hl.plugin.

    hl.plugin is populated by addLuaFunction namespaces, not by registered
    config values, so `if hl.plugin.omacursorshake` was never true: apply.lua
    ran, returned ok, and silently applied nothing. Every setting the user
    picked fell back to the compiled-in default.
    """
    cm = (HERE.parent / "native" / "src" / "config" / "ConfigManager.cpp").read_text()
    m = re.search(r'addLuaFunction\(PHANDLE,\s*"([A-Za-z0-9_]+)"', cm)
    assert_true(m is not None, "the plugin registers no Lua namespace at all")
    ns = m.group(1)
    body = backend_section("write_apply_lua")
    assert_true(f"hl.plugin.{ns} then" in body,
                f"apply.lua guards on a table hl.plugin never holds; want hl.plugin.{ns}")

    # And the settings still have to reach the config paths the plugin registers.
    fb = _load_stub(tmp / "lua", "[]", load_exit=0)
    fb.env["HYPRLAND_INSTANCE_SIGNATURE"] = "test_instance"
    (fb.sdir / "loaded-in").write_text("test_instance\n")
    proc = fb.run("apply", '{"enabled":true,"threshold":8,"base":3,"timeout":3000}')
    assert_true(proc.returncode == 0, f"apply failed: {proc.stderr!r}")
    lua = (fb.sdir / "apply.lua").read_text()
    for expected in ("threshold = 8", "base = 3", "timeout = 3000", f"hl.plugin.{ns}"):
        assert_true(expected in lua, f"apply.lua missing {expected!r}: {lua!r}")


def test_watchdog_and_installer_guards() -> None:
    qml = (HERE.parent / "Service.qml").read_text()
    assert_true("jobWatchdog" in qml and "job.running = false" in qml, "no Process watchdog")
    assert_true("running: job.running" in qml, "watchdog is not armed by the job")
    installer = (HERE.parent / "install.sh").read_text()
    assert_true("A-Za-z0-9._-" in installer, "installer does not validate the manifest id")


def main() -> int:
    tests = [
        test_source_never_reopens_full_path,
        test_intermediate_symlink_refused,
        test_verification_to_use_swap_held_fd,
        test_write_file_survives_intermediate_swap,
        test_read_does_not_follow_intermediate_after_walk,
        test_fifo_and_symlink_dest,
        test_copy_source_symlink,
        test_rm_tree_still_dirfd,
        test_read_tail_returns_end_of_file,
        test_writable_path_component_refused,
        test_foreign_owned_component_refused,
        test_remove_depth_bounded,
        test_backend_refuses_unsafe_state_path,
        test_backend_build_pipeline,
        test_backend_build_log_budget,
        test_concurrent_publish_no_inode_mismatch,
        test_publish_lock_times_out,
        test_settings_has_one_writer,
        test_hyprctl_calls_are_time_bounded,
        test_hyprctl_output_is_byte_bounded,
        test_gnumakefile_precedence_is_defeated,
        test_ensure_does_not_invoke_git,
        test_native_dir_symlink_is_resolved,
        test_plugin_install_symlink_status,
        test_load_requires_hyprctl_exit_status,
        test_foreign_plugin_is_not_claimed_as_ours,
        test_maps_has_matches_exact_pathname,
        test_mapped_so_is_claimed_as_ours,
        test_confirmed_load_is_recorded_per_instance,
        test_cursor_theme_option_injection_refused,
        test_tree_digest_is_canonical,
        test_tree_digest_refuses_links_and_specials,
        test_native_change_forces_rebuild,
        test_native_tree_follows_hyprland_version,
        test_library_abi_change_forces_rebuild,
        test_backend_has_no_remote_fetch,
        test_legacy_stamp_forces_a_rebuild,
        test_attestation_mismatch_blocks_reuse_and_load,
        test_substring_path_is_not_claimed_as_ours,
        test_settings_ranges_are_enforced,
        test_source_tree_is_pinned_by_descriptor,
        test_state_path_is_normalized,
        test_watchdog_and_installer_guards,
        test_apply_lua_guards_on_a_table_hl_plugin_has,
        test_toolchain_is_pinned_not_searched,
        test_shadowed_tools_are_not_used,
        test_build_environment_is_scrubbed,
        test_makefile_keeps_no_gnu_unique_with_an_absolute_cxx,
    ]
    failed = 0
    for test in tests:
        tmp = Path(tempfile.mkdtemp(prefix="stateio-test-"))
        try:
            if test in (test_source_never_reopens_full_path, test_watchdog_and_installer_guards,
                        test_backend_has_no_remote_fetch,
                        test_toolchain_is_pinned_not_searched):
                test()
            else:
                test(tmp)
            print(f"PASS {test.__name__}")
        except Exception as exc:
            failed += 1
            print(f"FAIL {test.__name__}: {exc}")
        finally:
            subprocess.run(["rm", "-rf", str(tmp)], check=False)
    if failed:
        print(f"{failed} test(s) failed")
        return 1
    print("ALL_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
