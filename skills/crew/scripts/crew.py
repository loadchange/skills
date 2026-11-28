#!/usr/bin/env python3
"""crew — summon other coding-agent CLIs as sub-agents and keep talking to them.

A lead agent (whatever tool runs this script) hands work to *named* sub-agent
sessions — Codex, Claude Code, Grok, Antigravity, Gemini, Copilot, Cursor,
Kiro, Goose, Qwen, Kimi and every other agent in the ACP Registry — and comes
back to each of them for follow-ups. Each session is a real native
conversation inside that agent (a Codex thread, a Claude session, an ACP
session), so the sub-agent keeps its own context between turns.

Agent knowledge comes from t3code (github.com/pingdotgg/t3code), which drives
all of these in production:

  * ../catalog.json  — t3code's built-in provider drivers and the per-agent quirks
                       it learned, plus aliases. Refresh with scripts/sync_t3code.py.
  * ACP Registry     — the same registry t3code's AcpRegistry driver installs
                       agents from (binary / npx / uvx). Anything listed there
                       works here without code changes.

Three wire protocols, the ones t3code speaks:

  acp     JSON-RPC 2.0 over stdio, Agent Client Protocol   (grok, agy, every registry agent)
  codex   `codex app-server` JSON-RPC over stdio            (codex)
  claude  `claude -p --output-format stream-json`          (claude)

Every turn is one short-lived process: spawn, handshake, resume the stored
native session, prompt, collect, exit. `--detach` + `wait` gives parallel
fan-out from any harness that can run a shell command.

Standard library only. Python 3.9+.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import queue
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

VERSION = "0.2.0"
DEFAULT_TIMEOUT = 1800  # seconds per turn; delegated work is slow
HEARTBEAT_SECS = 20.0
CLIENT_INFO = {"name": "crew", "title": "crew (agent switchboard)", "version": VERSION}
SKILL_ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = SKILL_ROOT / "catalog.json"
REGISTRY_TTL = 24 * 3600
MODES = ("full", "edit", "read")

# t3code's delegate_task roles (packages/contracts/src/orchestratorMcp.ts) and
# what each one means for the sub-agent.
ROLES = {
    "implementation": "Implement the change end to end, run the relevant checks, and report what changed "
                      "(absolute paths) and how you verified it.",
    "research": "Investigate and report findings with evidence and sources. Separate facts from inference, "
                "and say what you could not confirm. Do not modify files unless asked.",
    "review": "Review critically and independently. Report concrete problems ranked by severity, each with "
              "location and a suggested fix. Do not rewrite the work yourself unless asked.",
    "design": "Produce the design or creative artifact itself. Save files to disk and report their absolute paths.",
    "test": "Write or run tests. Report pass/fail with the exact commands you ran and the relevant output.",
    "writing": "Write the requested copy or document. Deliver the finished text itself, not an outline.",
    "general": "",
}

# --------------------------------------------------------------------------- #
# Small utilities
# --------------------------------------------------------------------------- #


class CrewError(RuntimeError):
    pass


class ResumeFailed(CrewError):
    """The agent could not reopen the stored native session."""


def die(msg: str, code: int = 2) -> None:
    print(f"crew: error: {msg}", file=sys.stderr)
    raise SystemExit(code)


def now() -> float:
    return time.time()


def iso(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "-"


def ago(ts: float | None) -> str:
    if not ts:
        return "-"
    d = max(0, int(now() - ts))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= n:
            return f"{d // n}{unit} ago"
    return f"{d}s ago"


def compact(v: Any, width: int = 100) -> str:
    if v is None:
        return ""
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    s = " ".join(s.split())
    return s if len(s) <= width else s[: width - 1] + "…"


IS_WINDOWS = os.name == "nt"


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if IS_WINDOWS:
        # Never os.kill(pid, 0) on Windows: 0 is CTRL_C_EVENT, so a liveness
        # probe would interrupt the process. Ask the kernel instead.
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: exists, not ours
        try:
            code = wintypes.DWORD()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _retry_locked(fn: Callable[[], Any]) -> Any:
    """Windows refuses to replace or read a file another process holds open;
    the holder is one of our own short reads, so a brief retry clears it."""
    for i in range(60):
        try:
            return fn()
        except PermissionError:
            if i == 59:
                raise
            time.sleep(0.05)


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    _retry_locked(lambda: os.replace(tmp, path))


def read_text(path: Path) -> str:
    return _retry_locked(lambda: path.read_text(encoding="utf-8"))


def rmtree(path: Path) -> None:
    """shutil.rmtree that also removes read-only files (common on Windows)."""
    def onerror(func: Callable[..., Any], target: str, _exc: Any) -> None:
        try:
            os.chmod(target, 0o700)
            func(target)
        except OSError:
            pass
    if path.exists():
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=onerror)
        else:
            shutil.rmtree(path, onerror=onerror)


def run_text(cmd: list[str], timeout: float, env: dict[str, str] | None = None,
             cwd: str | None = None) -> subprocess.CompletedProcess:
    """subprocess.run for helper commands: UTF-8, no console window on Windows."""
    kw: dict[str, Any] = {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WINDOWS else {}
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env=env, cwd=cwd, **kw)


def crew_home() -> Path:
    """crew's data directory, created on first use (it is also handed to
    agents as a working directory, and a missing one fails to spawn)."""
    if os.environ.get("CREW_HOME"):
        home = Path(os.environ["CREW_HOME"]).expanduser()
    elif IS_WINDOWS and os.environ.get("LOCALAPPDATA"):
        home = Path(os.environ["LOCALAPPDATA"]) / "crew"
    else:
        home = Path.home() / ".cache" / "crew"
    try:
        home.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        die(f"cannot create crew's data directory {home}: {e} (set CREW_HOME to a writable directory)")
    return home


def lead_name() -> str:
    """Best guess at who is driving us, so the sub-agent knows who it reports to."""
    if os.environ.get("CREW_LEAD"):
        return os.environ["CREW_LEAD"]
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "Claude Code"
    if any(k.startswith("CODEX_") for k in os.environ):
        return "Codex"
    if os.environ.get("GROK_SESSION_ID") or os.environ.get("GROK_AGENT"):
        return "Grok"
    return "the lead agent"


def platform_target() -> str | None:
    """ACP Registry platform key, e.g. darwin-aarch64 (AcpRegistrySupport.ts)."""
    osname = {"darwin": "darwin", "linux": "linux", "win32": "windows"}.get(sys.platform)
    m = platform.machine().lower()
    arch = "aarch64" if m in ("arm64", "aarch64") else "x86_64" if m in ("x86_64", "amd64") else None
    return f"{osname}-{arch}" if osname and arch else None


def platform_targets() -> list[str]:
    """Targets to try, best first. Windows on ARM runs x86_64 builds under
    emulation when there is no native one (t3code does the same)."""
    t = platform_target()
    if not t:
        return []
    return [t, "windows-x86_64"] if t == "windows-aarch64" else [t]


def binary_target(dist: dict[str, Any]) -> dict[str, Any] | None:
    targets = dist.get("binary") or {}
    return next((targets[t] for t in platform_targets() if t in targets), None)


EXE_SUFFIXES = (".exe", ".cmd", ".bat") if os.name == "nt" else ("",)


def find_file(base: Path) -> Path | None:
    """`base` itself, or on Windows base.exe / base.cmd / base.bat."""
    for suf in ("",) + (EXE_SUFFIXES if os.name == "nt" else ()):
        p = base.with_name(base.name + suf) if suf else base
        if p.is_file():
            return p
    return None


def launch_argv(path: str) -> list[str]:
    """argv prefix that runs `path`.

    npm installs Windows `.cmd` shims, which CreateProcess can only run through
    cmd.exe and its quoting rules. Run the entry the shim points at instead: a
    native .exe directly, a .js file with node. t3code does the same for Claude
    (Drivers/ClaudeExecutable.ts)."""
    if not IS_WINDOWS or os.path.splitext(path)[1].lower() not in (".cmd", ".bat"):
        return [path]
    shim_dir = os.path.dirname(path)
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [path]
    rels = re.findall(r'"%~?dp0%?\\([^"%]+)"', text)
    if os.path.basename(path).lower().startswith("claude."):
        rels += [r"node_modules\@anthropic-ai\claude-code\bin\claude.exe",
                 r"node_modules\@anthropic-ai\claude-code\cli.js",
                 r"..\Packages\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe\claude.exe"]
    for rel in rels:
        target = os.path.normpath(os.path.join(shim_dir, rel))
        low = target.lower()
        if low.endswith("\\node.exe") or not os.path.isfile(target):
            continue
        if low.endswith(".exe"):
            return [target]
        if low.endswith((".js", ".mjs", ".cjs")):
            node = os.path.join(shim_dir, "node.exe")
            node = node if os.path.isfile(node) else shutil.which("node")
            if node:
                return [node, target]
    return [path]  # unknown shim: let CreateProcess run it through cmd.exe


# --------------------------------------------------------------------------- #
# Catalog + ACP Registry  →  AgentSpec
# --------------------------------------------------------------------------- #


def load_catalog() -> dict[str, Any]:
    try:
        return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        die(f"catalog missing: {CATALOG_PATH}")
    except json.JSONDecodeError as e:
        die(f"catalog.json is not valid JSON: {e}")
    raise AssertionError


def registry_url(cat: dict[str, Any]) -> str:
    return os.environ.get("CREW_REGISTRY_URL") or cat.get("t3code", {}).get("registry_url") or \
        "https://cdn.agentclientprotocol.com/registry/v1/latest/registry.json"


def load_registry(cat: dict[str, Any], refresh: bool = False, quiet: bool = True) -> dict[str, Any]:
    """The ACP Registry index, cached for a day. Works offline from a stale cache."""
    cache = crew_home() / "registry.json"
    fresh = cache.is_file() and now() - cache.stat().st_mtime < REGISTRY_TTL
    if fresh and not refresh:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    try:
        req = urllib.request.Request(registry_url(cat), headers={"User-Agent": f"crew/{VERSION}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read(4 * 1024 * 1024)
        data = json.loads(body)
        if not isinstance(data, dict) or not isinstance(data.get("agents"), list):
            raise ValueError("unexpected registry shape")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(body)
        return data
    except Exception as e:
        if cache.is_file():
            if not quiet:
                print(f"crew: registry fetch failed ({e}); using cached copy", file=sys.stderr)
            return json.loads(cache.read_text(encoding="utf-8"))
        if not quiet:
            print(f"crew: registry unavailable ({e})", file=sys.stderr)
        return {"agents": []}


@dataclass
class AgentSpec:
    """Everything needed to launch one agent. Built from catalog + registry."""
    name: str                       # canonical crew name
    protocol: str                   # acp | codex | claude
    summary: str = ""
    bins: list[str] = field(default_factory=list)
    home_bins: list[str] = field(default_factory=list)
    args: list[Any] = field(default_factory=list)   # template, see build_args()
    env: dict[str, str] = field(default_factory=dict)
    env_drop: list[str] = field(default_factory=list)
    acp: dict[str, Any] = field(default_factory=dict)
    install: str = ""
    login: str = ""
    notes: str = ""
    t3code: list[str] = field(default_factory=list)
    registry_id: str | None = None
    registry_agent: dict[str, Any] | None = None
    command: list[str] | None = None  # fully resolved, for acp:'<cmd>'

    # -- launch resolution --------------------------------------------------- #

    def local_binary(self) -> str | None:
        explicit = os.environ.get(f"CREW_{re.sub(r'[^A-Z0-9]', '_', self.name.upper())}_BIN")
        if explicit:
            return explicit if os.path.isfile(explicit) and os.access(explicit, os.X_OK) else None
        for b in self.bins:
            p = shutil.which(b)
            if p:
                return p
        for hb in self.home_bins:
            p = find_file(Path(hb).expanduser())
            if p and os.access(p, os.X_OK):
                return str(p)
        return None

    def resolve(self, prefer: str = "auto") -> tuple[list[str], dict[str, str], str] | None:
        """(argv-prefix, extra env, source) — or None when not runnable yet.

        Local binaries win (they carry the user's sign-in), then whatever crew
        installed from the registry. Mirrors AcpRegistrySupport.resolve().
        """
        if self.command:
            exe = shutil.which(self.command[0]) or self.command[0]
            return launch_argv(exe) + self.command[1:], {}, "custom"
        if prefer != "registry":
            b = self.local_binary()
            if b:
                return launch_argv(b), {}, "local"
        if self.registry_agent:
            r = installed_receipt(self.registry_agent)
            if r:
                # Registry args live in self.args (the template), not here.
                return launch_argv(r["executable"]), dict(r.get("env") or {}), f"registry:{r['kind']}"
        return None

    def runnable(self) -> bool:
        return self.resolve() is not None


def build_args(template: list[Any], o: "TurnOpts") -> list[str]:
    """Expand an args template: strings with {model}/{effort}/{cwd}, '{extra}',
    and {"when": "model"|"effort"|"mode=full|edit", "args": [...]} blocks."""
    out: list[str] = []
    placed_extra = False
    vals = {"model": o.model or "", "effort": o.effort or "", "cwd": o.cwd}

    def cond(c: str) -> bool:
        if c.startswith("mode="):
            return o.mode in c[5:].split("|")
        if c.startswith("!"):
            return not vals.get(c[1:])
        return bool(vals.get(c))

    for item in template:
        if isinstance(item, dict):
            if cond(str(item.get("when", ""))):
                out += [str(a).format(**vals) for a in item.get("args") or []]
        elif item == "{extra}":
            out += o.extra_args
            placed_extra = True
        else:
            out.append(str(item).format(**vals))
    if not placed_extra:
        out += o.extra_args
    return out


def _merge_acp(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    m = dict(base)
    for k, v in (over or {}).items():
        m[k] = {**m[k], **v} if isinstance(v, dict) and isinstance(m.get(k), dict) else v
    return m


def package_name(spec: str) -> str:
    """'@scope/pkg@1.2.3' → '@scope/pkg'; 'pkg==1.2.3' → 'pkg'."""
    if "==" in spec:
        return spec.split("==", 1)[0]
    at = spec.rfind("@")
    return spec[:at] if at > 0 else spec


def registry_spec(cat: dict[str, Any], agent: dict[str, Any], name: str | None = None,
                  entry: dict[str, Any] | None = None) -> AgentSpec:
    """An ACP Registry agent, with t3code's registry quirks layered on top."""
    rid = agent["id"]
    over = (cat.get("registry_overrides") or {}).get(rid, {})
    entry = entry or {}
    dist = agent.get("distribution") or {}
    reg_args: list[str] = []
    local_names: list[str] = []
    binary = binary_target(dist)
    if binary:
        reg_args = list(binary.get("args") or [])
        local_names.append(re.sub(r"\.exe$", "", os.path.basename(binary.get("cmd") or ""), flags=re.I))
    for kind in ("npx", "uvx"):
        d = dist.get(kind)
        if d:
            if not binary and not reg_args:
                reg_args = list(d.get("args") or [])
            local_names += [rid, package_name(d["package"]).split("/")[-1]]
    # Only accept a PATH binary whose name is unambiguous for this agent; a
    # stripped "-acp" name would match the plain CLI (codex-acp -> codex).
    bins = [n for n in dict.fromkeys(list(entry.get("bins") or []) + local_names) if n]
    args = list(entry.get("args") or (reg_args + list(over.get("args_append") or []) + ["{extra}"]))
    return AgentSpec(
        name=name or rid, protocol="acp",
        summary=entry.get("summary") or agent.get("description", "")[:120],
        bins=bins, home_bins=list(entry.get("home_bins") or []), args=args,
        env={**(over.get("env") or {}), **(entry.get("env") or {})},
        env_drop=list(entry.get("env_drop") or []),
        acp=_merge_acp(over.get("acp") or {}, entry.get("acp") or {}),
        install=entry.get("install") or f"crew.py install {name or rid}",
        login=entry.get("login") or "", notes=over.get("notes", ""),
        t3code=list(entry.get("t3code") or over.get("t3code") or []),
        registry_id=rid, registry_agent=agent,
    )


def resolve_agent(name: str, cat: dict[str, Any] | None = None, offline_ok: bool = True) -> AgentSpec:
    cat = cat or load_catalog()
    key = name.strip()
    low = key.lower()
    if low.startswith("acp:"):
        cmd = key[4:].strip().split()
        if not cmd:
            die("acp:<command> needs a command, e.g. acp:'my-agent --acp'")
        return AgentSpec(name=key, protocol="acp", summary="custom ACP agent", command=cmd, install="(custom)")
    agents = cat.get("agents") or {}
    entry_name = low if low in agents else next((n for n, e in agents.items() if low in (e.get("aliases") or [])), None)
    if entry_name:
        e = agents[entry_name]
        rid = e.get("registry")
        if e.get("protocol") in ("codex", "claude") or ("protocol" in e and "args" in e):
            spec = AgentSpec(
                name=entry_name, protocol=e["protocol"], summary=e.get("summary", ""),
                bins=list(e.get("bins") or []), home_bins=list(e.get("home_bins") or []),
                args=list(e.get("args") or ["{extra}"]), env=dict(e.get("env") or {}),
                env_drop=list(e.get("env_drop") or []), acp=dict(e.get("acp") or {}),
                install=e.get("install", ""), login=e.get("login", ""), t3code=list(e.get("t3code") or []),
                registry_id=rid,
            )
            # Native entry with a registry fallback: install from the registry
            # when the CLI is not on PATH (same agent, ACP distribution).
            if rid and spec.protocol == "acp" and not spec.local_binary():
                ragent = _registry_agent(cat, rid)
                if ragent:
                    rs = registry_spec(cat, ragent, name=entry_name)
                    rs.summary, rs.login = spec.summary, spec.login
                    rs.acp = _merge_acp(rs.acp, spec.acp)
                    return rs
            return spec
        if rid:
            ragent = _registry_agent(cat, rid)
            if not ragent:
                die(f"{entry_name}: registry agent {rid!r} not found (offline? try `crew.py agents --refresh`)")
            return registry_spec(cat, ragent, name=entry_name, entry=e)
    ragent = _registry_agent(cat, low)
    if ragent:
        return registry_spec(cat, ragent)
    known = ", ".join(sorted(agents))
    die(f"unknown agent {name!r}. Catalog: {known}. Registry ids: `crew.py agents --all`. "
        "Or any ACP command: acp:'<cmd> <args>'")
    raise AssertionError


def _registry_agent(cat: dict[str, Any], rid: str) -> dict[str, Any] | None:
    reg = load_registry(cat)
    return next((a for a in reg.get("agents") or [] if a.get("id") == rid), None)


# --------------------------------------------------------------------------- #
# Registry installer — binary archive / npm / uv  (AcpRegistrySupport.ts)
# --------------------------------------------------------------------------- #


def agent_dir(agent: dict[str, Any]) -> Path:
    return crew_home() / "agents" / agent["id"] / agent["version"]


def installed_receipt(agent: dict[str, Any]) -> dict[str, Any] | None:
    p = agent_dir(agent) / "receipt.json"
    if not p.is_file():
        return None
    try:
        r = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    exe = r.get("executable")
    return r if exe and os.path.isfile(exe) and os.access(exe, os.X_OK) else None


def plan_install(agent: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Pick a distribution the way t3code does: binary, then npx, then uvx."""
    dist = agent.get("distribution") or {}
    b = binary_target(dist)
    if b:
        return "binary", b
    if dist.get("npx") and shutil.which("npm"):
        return "npx", dist["npx"]
    if dist.get("uvx") and shutil.which("uv"):
        return "uvx", dist["uvx"]
    return None


def install_agent(agent: dict[str, Any], log: Callable[[str], None]) -> dict[str, Any]:
    plan = plan_install(agent)
    if not plan:
        kinds = ", ".join((agent.get("distribution") or {}).keys())
        raise CrewError(f"{agent['id']}: no installable distribution for {platform_target()} "
                        f"(has: {kinds}; npx needs npm, uvx needs uv)")
    kind, d = plan
    root = agent_dir(agent)
    rmtree(root)
    root.mkdir(parents=True)
    receipt: dict[str, Any] = {"id": agent["id"], "version": agent["version"], "kind": kind,
                               "args": list(d.get("args") or []), "env": dict(d.get("env") or {}),
                               "installed_at": now()}
    if kind == "binary":
        url = d["archive"]
        log(f"downloading {url}")
        req = urllib.request.Request(url, headers={"User-Agent": f"crew/{VERSION}"})
        with urllib.request.urlopen(req, timeout=1200) as r:
            data = r.read(1024 * 1024 * 1024)
        if d.get("sha256"):
            got = hashlib.sha256(data).hexdigest()
            if got.lower() != d["sha256"].lower():
                rmtree(root)
                raise CrewError(f"sha256 mismatch for {url}: expected {d['sha256']}, got {got}")
            log("sha256 verified")
        else:
            log("warning: registry gives no sha256 for this archive; integrity not verified")
        _extract(data, root / "dist", os.path.basename(d["cmd"]))
        exe = (root / "dist" / d["cmd"]).resolve()
        if not str(exe).startswith(str((root / "dist").resolve())) or not exe.is_file():
            raise CrewError(f"archive does not contain {d['cmd']}")
        exe.chmod(exe.stat().st_mode | 0o755)
        receipt.update(executable=str(exe), source=url)
    elif kind == "npx":
        pkg = d["package"]
        log(f"npm install {pkg} (prefix {root})")
        npm = shutil.which("npm")  # npm.cmd on Windows: a bare "npm" would not be found
        if not npm:
            raise CrewError("npm not found")
        # An inherited npm_config_prefix (any case on Windows) would beat --prefix.
        env = {k: v for k, v in os.environ.items() if k.lower() != "npm_config_prefix"}
        _run_install([npm, "install", "--global", "--no-fund", "--no-audit", pkg, "--prefix", str(root)], env=env)
        exe = _npm_bin(root, package_name(pkg), agent["id"])
        receipt.update(executable=str(exe), source=f"npm:{pkg}")
    else:  # uvx
        pkg = d["package"]
        name = package_name(pkg)
        spec = pkg if "==" in pkg else f"{name}=={pkg[len(name) + 1:]}"
        log(f"uv tool install {spec}")
        env = dict(os.environ, UV_TOOL_DIR=str(root / "tools"), UV_TOOL_BIN_DIR=str(root / "bin"))
        _run_install([shutil.which("uv") or "uv", "tool", "install", "--force", spec], env=env)
        cands = [agent["id"], name, re.sub(r"-acp$", "", name)]
        exe = next((f for c in cands for f in [find_file(root / "bin" / c)] if f), None)
        if not exe:
            bins = sorted(p.name for p in (root / "bin").glob("*")) if (root / "bin").is_dir() else []
            if len(bins) == 1:
                exe = root / "bin" / bins[0]
            else:
                raise CrewError(f"uv installed {spec} but no matching executable in {root / 'bin'}: {bins}")
        receipt.update(executable=str(exe), source=f"uv:{spec}")
    write_json_atomic(root / "receipt.json", receipt)
    return receipt


def _run_install(cmd: list[str], env: dict[str, str] | None = None) -> None:
    try:
        out = run_text(cmd, timeout=1200, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CrewError(f"{' '.join(cmd[:3])} failed: {e}")
    if out.returncode != 0:
        tail = (out.stderr or out.stdout).strip()[-1000:]
        raise CrewError(f"{' '.join(cmd[:3])} failed (exit {out.returncode}):\n{tail}")


def _npm_bin(root: Path, pkg: str, agent_id: str) -> Path:
    # `npm install --global --prefix root` lays out bin/ + lib/node_modules on
    # POSIX, but puts the .cmd shims in root itself + root/node_modules on Windows.
    bin_dir, modules = (root, root / "node_modules") if IS_WINDOWS else (root / "bin", root / "lib" / "node_modules")
    manifest = modules / pkg / "package.json"
    names: list[str] = []
    try:
        m = json.loads(manifest.read_text(encoding="utf-8"))
        b = m.get("bin")
        names = [pkg.split("/")[-1]] if isinstance(b, str) else list((b or {}).keys())
    except (OSError, json.JSONDecodeError):
        pass
    unscoped = pkg.split("/")[-1]
    prefer = [agent_id, unscoped, re.sub(r"-acp$", "", unscoped)]
    ordered = [n for n in prefer if n in names] + [n for n in names if n not in prefer] + prefer
    for n in ordered:
        p = find_file(bin_dir / n)
        if p:
            return p
    raise CrewError(f"npm installed {pkg} but found no executable in {bin_dir}")


def _extract(data: bytes, dest: Path, cmd_name: str) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    base = dest.resolve()

    def safe(name: str) -> bool:
        target = (dest / name).resolve()
        return str(target).startswith(str(base) + os.sep) or target == base

    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for info in z.infolist():
                if not safe(info.filename):
                    raise CrewError(f"unsafe path in archive: {info.filename}")
            z.extractall(dest)
            for info in z.infolist():  # zipfile drops the exec bit
                mode = (info.external_attr >> 16) & 0o777
                if mode:
                    try:
                        (dest / info.filename).chmod(mode)
                    except OSError:
                        pass
        return
    if data[:2] == b"\x1f\x8b" or data[:3] == b"BZh" or data[:6] == b"\xfd7zXZ\x00":
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as t:
            for m in t.getmembers():
                if not safe(m.name) or m.issym() and not safe(os.path.join(os.path.dirname(m.name), m.linkname)):
                    raise CrewError(f"unsafe path in archive: {m.name}")
            if hasattr(tarfile, "data_filter"):
                t.extractall(dest, filter="data")
            else:
                t.extractall(dest)
        return
    (dest / cmd_name).write_bytes(data)  # a bare executable, not an archive


# --------------------------------------------------------------------------- #
# Session store
# --------------------------------------------------------------------------- #


def default_board() -> str:
    if os.environ.get("CREW_BOARD"):
        return os.environ["CREW_BOARD"]
    cwd = os.path.realpath(os.getcwd())
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(cwd) or "root")[:40].lstrip("._-") or "root"
    return f"{base}-{hashlib.sha1(cwd.encode()).hexdigest()[:8]}"


NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# Names become directories; keep them valid on Windows too.
WIN_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}


def valid_name(name: str) -> bool:
    return bool(NAME_RE.match(name)) and not name.endswith(".") and name.split(".")[0].lower() not in WIN_RESERVED


class Store:
    def __init__(self, board: str):
        if not valid_name(board):
            die(f"bad board name {board!r} (letters, digits, . _ -; not a reserved Windows name)")
        self.board = board
        self.root = crew_home() / "boards" / board
        self.root.mkdir(parents=True, exist_ok=True)

    def dir(self, name: str) -> Path:
        return self.root / name

    def exists(self, name: str) -> bool:
        return (self.dir(name) / "session.json").is_file()

    def load(self, name: str) -> dict[str, Any]:
        p = self.dir(name) / "session.json"
        if not p.is_file():
            known = ", ".join(self.names()) or "(none)"
            die(f"no session named {name!r} on board {self.board!r}. Sessions: {known}")
        rec = json.loads(read_text(p))
        if rec.get("state") == "running" and not pid_alive(rec.get("pid")):
            rec.update(state="failed", pid=None,
                       last_error=rec.get("last_error")
                       or f"worker process exited unexpectedly (see {self.dir(name) / 'worker.log'})")
            self.save(rec)
        return rec

    def save(self, rec: dict[str, Any]) -> None:
        rec["updated_at"] = now()
        write_json_atomic(self.dir(rec["name"]) / "session.json", rec)

    def names(self) -> list[str]:
        return sorted(p.parent.name for p in self.root.glob("*/session.json"))

    def turns(self, name: str) -> list[dict[str, Any]]:
        p = self.dir(name) / "turns.jsonl"
        out = []
        if p.is_file():
            for line in read_text(p).splitlines():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return out

    def append_turn(self, name: str, turn: dict[str, Any]) -> None:
        with open(self.dir(name) / "turns.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(turn, ensure_ascii=False) + "\n")

    def trace_path(self, name: str) -> Path:
        return self.dir(name) / "trace.log"

    def wire_path(self, name: str) -> Path:
        return self.dir(name) / "wire.log"

    def lock(self, name: str) -> None:
        """One turn at a time per conversation; two would interleave."""
        lock = self.dir(name) / "turn.lock"
        for _ in range(2):
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return
            except FileExistsError:
                try:
                    holder = int(lock.read_text().strip() or 0)
                except (OSError, ValueError):
                    holder = 0
                if holder and holder != os.getpid() and pid_alive(holder):
                    die(f"session {name!r} is busy with another turn (pid {holder}). "
                        f"Use `wait {name}` or `cancel {name}`.", 3)
                lock.unlink(missing_ok=True)
        die(f"could not lock session {name!r}")

    def unlock(self, name: str) -> None:
        lock = self.dir(name) / "turn.lock"
        try:
            if int(lock.read_text().strip() or 0) in (os.getpid(), 0):
                lock.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass


# --------------------------------------------------------------------------- #
# Trace + turn result
# --------------------------------------------------------------------------- #


class Trace:
    """Progress for humans: stderr (unless quiet) and the session's trace.log."""

    def __init__(self, label: str, path: Path | None, echo: bool):
        self.label = label
        self.echo = echo
        self.f = open(path, "a", encoding="utf-8") if path else None
        self.t0 = time.monotonic()

    def __call__(self, msg: str) -> None:
        line = f"[{self.label} {time.monotonic() - self.t0:5.0f}s] {msg}"
        if self.echo:
            print(line, file=sys.stderr, flush=True)
        if self.f:
            self.f.write(time.strftime("%H:%M:%S ") + line + "\n")
            self.f.flush()

    def close(self) -> None:
        if self.f:
            self.f.close()
            self.f = None


@dataclass
class TurnOpts:
    cwd: str
    mode: str = "full"
    model: str | None = None
    effort: str | None = None
    timeout: float = DEFAULT_TIMEOUT
    extra_args: list[str] = field(default_factory=list)
    prefer: str = "auto"
    # Called the moment a native session id is known, so a cancelled or
    # crashed turn still leaves a resumable conversation behind.
    on_session: Callable[[str], None] = lambda sid: None


@dataclass
class TurnResult:
    native_id: str | None = None
    answer: str = ""
    messages: list[str] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    stop_reason: str | None = None
    ok: bool = True
    error: str | None = None
    model: str | None = None
    notes: list[str] = field(default_factory=list)

    def add_file(self, p: Any) -> None:
        if isinstance(p, str) and p and p not in self.files:
            self.files.append(p)

    def add_artifact(self, p: Any) -> None:
        if isinstance(p, str) and p and p not in self.artifacts:
            self.artifacts.append(p)


MEDIA_RE = re.compile(r"\.(png|jpe?g|webp|gif|mp4|mov|webm|svg|pdf|mp3|wav)$", re.I)


SCAN_SKIP = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache",
             ".ruff_cache", ".next", ".nuxt", ".turbo", ".cache", ".gradle", "target", "Pods", "DerivedData",
             ".tox", ".idea", ".DS_Store"}
SCAN_LIMIT = 40000


def snapshot(root: str) -> dict[str, tuple[int, int]] | None:
    """mtime/size of files under root — agent-agnostic change detection, since
    agents often write files through a shell command the protocol never names."""
    out: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SCAN_SKIP]
        for f in filenames:
            path = os.path.join(dirpath, f)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            out[path] = (st.st_mtime_ns, st.st_size)
            if len(out) > SCAN_LIMIT:
                return None  # too big to scan cheaply; rely on what the agent reported
    return out


def changed_files(before: dict[str, tuple[int, int]] | None, root: str) -> list[str]:
    if before is None:
        return []
    after = snapshot(root)
    if after is None:
        return []
    changed = [p for p, sig in after.items() if before.get(p) != sig]
    deleted = [f"{p} (deleted)" for p in before if p not in after]
    return sorted(changed) + sorted(deleted)


def pick_answer(messages: list[str]) -> str:
    """The deliverable is the last thing the agent said; earlier messages are narration."""
    for m in reversed(messages):
        if m.strip():
            return m.strip()
    return ""


# --------------------------------------------------------------------------- #
# Process plumbing: line-delimited JSON over stdio
# --------------------------------------------------------------------------- #


class TurnCancelled(Exception):
    """The lead ran `crew.py cancel` on this session."""


# Per-turn hooks, set by run_turn(): a cancel flag the adapters poll (works the
# same on every OS, unlike signals), and where to record the agent's pid so a
# hard cancel can kill it even if the worker is gone.
_CANCEL_FILE: Path | None = None
_CHILD_PID_FILE: Path | None = None


def check_cancel() -> None:
    if _CANCEL_FILE is not None and _CANCEL_FILE.exists():
        raise TurnCancelled("cancelled by the lead")


def spawn_flags(detached: bool = False) -> dict[str, Any]:
    """Popen kwargs giving a child its own process group, so the user's Ctrl+C
    and terminal don't reach it and crew can stop the whole tree."""
    if not IS_WINDOWS:
        return {"start_new_session": True}
    if detached:  # survives the shell that started it; no console window
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS}
    return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}


def _taskkill(pid: int) -> None:
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
    try:
        run_text([exe, "/PID", str(pid), "/T", "/F"], timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        pass


def kill_pid_tree(pid: int | None) -> None:
    """Kill a process and its descendants by pid (no Popen handle needed)."""
    if not pid or not pid_alive(pid):
        return
    if IS_WINDOWS:
        _taskkill(pid)
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def interrupt_tree(p: subprocess.Popen) -> None:
    """Polite stop. POSIX: SIGINT to the group. Windows: a CREATE_NO_WINDOW child
    has no console we can send Ctrl+C to, so close() kills the tree instead."""
    if IS_WINDOWS or p.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(p.pid), signal.SIGINT)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def kill_tree(p: subprocess.Popen) -> None:
    """Terminate a child and everything it started: taskkill /T on Windows (as
    t3code does), the process group elsewhere."""
    if IS_WINDOWS:
        if p.poll() is None:
            _taskkill(p.pid)
            try:
                p.kill()
            except OSError:
                pass
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return
    try:
        pgid = os.getpgid(p.pid)
    except (ProcessLookupError, OSError):
        return
    for sig, wait in ((signal.SIGTERM, 3), (signal.SIGKILL, 2)):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            return
        try:
            p.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def child_env(spec: AgentSpec, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for k in spec.env_drop:
        env.pop(k, None)
    env.update(spec.env)
    env.update(extra or {})
    env.setdefault("NO_COLOR", "1")
    return env


class JsonLineProcess:
    """A child speaking newline-delimited JSON. Stdout is the protocol; stderr is drained."""

    def __init__(self, argv: list[str], cwd: str, env: dict[str, str], wire: Path | None, label: str,
                 stdin_text: str | None = None):
        self.argv, self.cwd, self.env, self.label = argv, cwd, env, label
        self.wire = open(wire, "a", encoding="utf-8") if wire else None
        self.proc: subprocess.Popen[bytes] | None = None
        self.q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.stderr_tail: list[str] = []
        self.lock = threading.Lock()
        self.stdin_text = stdin_text

    def start(self) -> "JsonLineProcess":
        self.log(f"## spawn {self.argv} cwd={self.cwd}")
        if not os.path.isdir(self.cwd):
            # Windows reports this only as "The directory name is invalid" (WinError 267).
            raise CrewError(f"working directory does not exist: {self.cwd}")
        try:
            # Binary pipes: we frame and decode ourselves, so Windows text mode
            # can't turn "\n" into "\r\n" or split lines on a stray "\r".
            self.proc = subprocess.Popen(
                self.argv, cwd=self.cwd, env=self.env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                **spawn_flags(),
            )
        except OSError as e:
            raise CrewError(f"could not start {self.argv[0]} (cwd {self.cwd}): {e}")
        if _CHILD_PID_FILE is not None:
            try:
                _CHILD_PID_FILE.write_text(str(self.proc.pid))
            except OSError:
                pass
        threading.Thread(target=self._pump_out, daemon=True).start()
        threading.Thread(target=self._pump_err, daemon=True).start()
        if self.stdin_text is not None:
            try:
                assert self.proc.stdin
                self.proc.stdin.write(self.stdin_text.encode("utf-8"))
                self.proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        return self

    def log(self, s: str) -> None:
        if self.wire:
            self.wire.write(s + "\n")
            self.wire.flush()

    def _pump_out(self) -> None:
        assert self.proc and self.proc.stdout
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            self.log("<< " + line)
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue  # e.g. agy prints "Open the following link…" on stdout
            if isinstance(msg, dict):
                self.q.put(msg)
        self.q.put(None)

    def _pump_err(self) -> None:
        assert self.proc and self.proc.stderr
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", "replace")
            self.log("!! " + line.rstrip())
            self.stderr_tail.append(line)
            del self.stderr_tail[:-80]

    def exit_reason(self) -> str:
        rc = self.proc.poll() if self.proc else None
        tail = "".join(self.stderr_tail[-15:]).strip()
        base = f"{self.label} exited (code {rc})" if rc is not None else f"{self.label} closed its output"
        return f"{base}\n{tail}" if tail else base

    def write(self, obj: dict[str, Any]) -> None:
        s = json.dumps(obj, ensure_ascii=False)
        self.log(">> " + s)
        assert self.proc and self.proc.stdin
        with self.lock:
            try:
                self.proc.stdin.write((s + "\n").encode("utf-8"))
                self.proc.stdin.flush()
            except (BrokenPipeError, ValueError, OSError):
                raise CrewError(self.exit_reason())

    def close(self, grace: float = 2.0) -> None:
        p = self.proc
        if p and p.poll() is None:
            try:
                if p.stdin and not p.stdin.closed:
                    p.stdin.close()
            except Exception:
                pass
            try:
                p.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
        if p:
            kill_tree(p)
        if _CHILD_PID_FILE is not None:
            try:
                _CHILD_PID_FILE.unlink()
            except OSError:
                pass
        if self.wire:
            self.wire.close()
            self.wire = None


class RpcProcess(JsonLineProcess):
    """JSON-RPC over JsonLineProcess. codex app-server omits the "jsonrpc" field."""

    def __init__(self, *a: Any, jsonrpc: bool = True, **kw: Any):
        super().__init__(*a, **kw)
        self.jsonrpc = jsonrpc
        self.next_id = 0
        self.on_request: Callable[[str, dict[str, Any]], dict[str, Any] | None] = lambda m, p: None
        self.on_notify: Callable[[str, dict[str, Any]], None] = lambda m, p: None
        self.last_activity = time.monotonic()
        self.last_rid = 0

    def send(self, obj: dict[str, Any]) -> None:
        self.write({"jsonrpc": "2.0", **obj} if self.jsonrpc else obj)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.send({"method": method, **({"params": params} if params is not None else {})})

    def request(self, method: str, params: dict[str, Any], timeout: float,
                heartbeat: Callable[[], None] | None = None,
                idle_ready: float | None = None, cancellable: bool = True) -> dict[str, Any]:
        self.next_id += 1
        rid = self.last_rid = self.next_id
        self.send({"id": rid, "method": method, "params": params})
        box: dict[str, Any] = {}
        start = time.monotonic()

        def done() -> bool:
            if "result" in box:
                return True
            # grok's session/load can go unanswered after its replay finishes
            # (t3code: sessionLoadReplayIdleReadiness) — treat silence as ready.
            if idle_ready and box.get("saw") and time.monotonic() - self.last_activity >= idle_ready:
                box["result"] = {}
                return True
            return False

        self.pump(timeout, until=done, heartbeat=heartbeat, what=method, rid=rid, box=box, cancellable=cancellable)
        return box["result"]

    def pump(self, timeout: float, until: Callable[[], bool], heartbeat: Callable[[], None] | None = None,
             what: str = "agent", rid: int | None = None, box: dict[str, Any] | None = None,
             cancellable: bool = True) -> None:
        deadline = time.monotonic() + timeout
        last_beat = time.monotonic()
        while not until():
            if cancellable:
                check_cancel()
            t = time.monotonic()
            if t >= deadline:
                raise TimeoutError(f"timed out after {timeout:.0f}s waiting for {what}")
            if heartbeat and t - last_beat >= HEARTBEAT_SECS:
                last_beat = t
                heartbeat()
            try:
                msg = self.q.get(timeout=min(0.5, max(0.05, deadline - t)))
            except queue.Empty:
                continue
            if msg is None:
                raise CrewError(self.exit_reason())
            self.last_activity = time.monotonic()
            if "method" in msg and msg.get("id") is not None:
                self._answer(msg)
            elif "method" in msg:
                if box is not None:
                    box["saw"] = True
                try:
                    self.on_notify(msg["method"], msg.get("params") or {})
                except Exception as e:  # one bad notification must not kill the turn
                    self.log(f"## notify handler error: {e!r}")
            elif rid is not None and box is not None and msg.get("id") == rid:
                if msg.get("error"):
                    err = msg["error"]
                    data = err.get("data")
                    raise CrewError(f"{what}: {err.get('message')}" + (f" ({compact(data, 300)})" if data else "")
                                    + (f" [code {err.get('code')}]" if err.get("code") is not None else ""))
                box["result"] = msg.get("result") or {}

    def _answer(self, msg: dict[str, Any]) -> None:
        mid, method = msg["id"], msg["method"]
        try:
            res = self.on_request(method, msg.get("params") or {})
        except CrewError as e:
            self.send({"id": mid, "error": {"code": -32603, "message": str(e)}})
            return
        if res is None:
            self.send({"id": mid, "error": {"code": -32601, "message": f"crew does not implement {method}"}})
        else:
            self.send({"id": mid, "result": res})


# --------------------------------------------------------------------------- #
# ACP adapter — grok, agy and every ACP Registry agent
# (t3code: packages/provider-acp/src/server/AcpSessionRuntime.ts, adapter.ts)
# --------------------------------------------------------------------------- #

ACP_READ_KINDS = {"read", "search", "think", "fetch"}
ACP_EDIT_KINDS = ACP_READ_KINDS | {"edit", "delete", "move"}
MODE_PREFS = {  # tried in order against the agent's advertised mode ids
    "full": ("bypassPermissions", "full-access", "full_access", "yolo", "dangerFullAccess"),
    "edit": ("acceptEdits", "accept-edits", "accept_edits", "auto-edit", "autoEdit", "auto_edit"),
    "read": ("read-only", "readonly", "read_only"),
}
TERMINAL_TOOL = {"completed", "failed", "cancelled"}


class AcpAdapter:
    def __init__(self, spec: AgentSpec, launch: list[str], launch_env: dict[str, str], o: TurnOpts,
                 trace: Trace, wire: Path | None):
        self.s, self.launch, self.launch_env, self.o, self.trace, self.wire = spec, launch, launch_env, o, trace, wire
        self.cfg = spec.acp or {}

    # -- policy --------------------------------------------------------------- #

    def _permission(self, p: dict[str, Any], r: TurnResult) -> dict[str, Any]:
        options = p.get("options") or []
        tc = p.get("toolCall") or {}
        kind = (tc.get("kind") or "other").lower()
        title = tc.get("title") or kind
        kinds = {o.get("kind") for o in options}
        # agy asks the user questions through permission requests whose options
        # are answers, not approvals (AntigravityProtocol.ts). Nobody is here to
        # answer: take the first option and tell the lead.
        if str(tc.get("toolCallId", "")).startswith("interaction_") or not kinds & {"allow_once", "allow_always", "reject_once", "reject_always"}:
            if options:
                pick = options[0]
                note = f"{compact(title, 120)} → auto-answered {pick.get('name') or pick.get('optionId')!r}"
                r.questions.append(note)
                self.trace(f"question: {note}")
                return {"outcome": {"outcome": "selected", "optionId": pick.get("optionId")}}
            return {"outcome": {"outcome": "cancelled"}}
        allowed = (self.o.mode == "full"
                   or (self.o.mode == "edit" and kind in ACP_EDIT_KINDS)
                   or kind in ACP_READ_KINDS)
        # allow_once first: allow_always can persist past the session (clientPolicy.ts).
        want = ("allow_once", "allow_always") if allowed else ("reject_once", "reject_always")
        for k in want:
            for opt in options:
                if opt.get("kind") == k:
                    if not allowed or kind not in ACP_READ_KINDS:
                        self.trace(f"{'approved' if allowed else 'REJECTED'} [{kind}] {compact(title, 80)}")
                    if not allowed:
                        r.notes.append(f"rejected by mode={self.o.mode}: [{kind}] {compact(title, 100)}")
                    return {"outcome": {"outcome": "selected", "optionId": opt.get("optionId")}}
        return {"outcome": {"outcome": "cancelled"}}

    # -- turn ----------------------------------------------------------------- #

    def run(self, prompt: str, native_id: str | None) -> TurnResult:
        r = TurnResult(native_id=native_id)
        tmpdir = None
        extra_env = dict(self.launch_env)
        if self.cfg.get("private_tmp"):
            # agy is a PyInstaller bundle that unpacks ~1 GB into TMPDIR per
            # launch; give each process its own and delete it afterwards.
            tmp_root = crew_home() / "tmp"
            tmp_root.mkdir(parents=True, exist_ok=True)
            tmpdir = tempfile.mkdtemp(prefix=f"{self.s.name}-", dir=str(tmp_root))
            extra_env.update(TMPDIR=tmpdir, TEMP=tmpdir, TMP=tmpdir)
        argv = self.launch + build_args(self.s.args, self.o)
        rpc = RpcProcess(argv, self.o.cwd, child_env(self.s, extra_env), self.wire, label=self.s.name)

        segments: list[str] = []
        pending: list[str] = []
        tools: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        st = {"live": False, "broke": False, "chars": 0, "ended": False, "after_end_text": False,
              "usage_after_end": False}

        def flush() -> None:
            if pending:
                segments.append("".join(pending).strip())
                pending.clear()

        def on_notify(method: str, params: dict[str, Any]) -> None:
            if method != "session/update":
                return
            # Replayed history (session/load) and other sessions' chunks are not this turn.
            if not st["live"] or (params.get("_meta") or {}).get("isReplay"):
                return
            sid = params.get("sessionId")
            if sid and r.native_id and sid != r.native_id:
                return
            u = params.get("update") or {}
            kind = u.get("sessionUpdate")
            if kind == "agent_message_chunk":
                c = u.get("content") or {}
                text = c.get("text") if c.get("type", "text") == "text" else ""
                if not text:
                    return
                if st["broke"]:
                    flush()
                    st["broke"] = False
                if st["chars"] == 0:
                    self.trace("answering…")
                if st["ended"]:
                    st["after_end_text"] = True
                st["chars"] += len(text)
                pending.append(text)
            elif kind in ("tool_call", "tool_call_update"):
                tid = u.get("toolCallId") or f"t{len(order)}"
                e = tools.get(tid)
                if e is None:
                    e = tools[tid] = {"title": u.get("title"), "kind": u.get("kind"), "status": "pending",
                                      "daemon": False}
                    order.append(tid)
                    st["broke"] = True
                for k in ("title", "kind"):
                    if u.get(k):
                        e[k] = u[k]
                prev = e["status"]
                e["status"] = u.get("status") or prev
                ri = u.get("rawInput")
                if isinstance(ri, dict) and ri.get("IsDaemon"):
                    e["daemon"] = True
                paths = e.setdefault("paths", [])
                for loc in u.get("locations") or []:
                    if isinstance(loc, dict) and e.get("kind") in ("edit", "delete", "move") and loc.get("path"):
                        paths.append(loc["path"])
                for c in u.get("content") or []:
                    if isinstance(c, dict) and c.get("type") == "diff" and c.get("path"):
                        paths.append(c["path"])
                ro = u.get("rawOutput")
                if isinstance(ro, dict):
                    for key in ("path", "savedPath", "saved_path", "uploaded_url", "file_path"):
                        v = ro.get(key)
                        if isinstance(v, str) and MEDIA_RE.search(v.split("?")[0]):
                            r.add_artifact(v)
                if kind == "tool_call":
                    self.trace(f"{e.get('kind') or 'tool'}: {compact(e.get('title'), 90)}")
                elif e["status"] == "failed" and prev != "failed":
                    self.trace(f"tool failed: {compact(e.get('title'), 90)}")
            elif kind == "usage_update" and st["ended"] and st["after_end_text"]:
                st["usage_after_end"] = True
            elif kind == "plan":
                entries = u.get("entries") or []
                done = sum(1 for x in entries if x.get("status") == "completed")
                self.trace(f"plan {done}/{len(entries)}")

        rpc.on_notify = on_notify
        rpc.on_request = lambda m, p: (self._permission(p, r) if m == "session/request_permission"
                                       else {"action": "decline"} if m in ("session/elicitation", "elicitation/create")
                                       else None)
        beat = lambda: self.trace(f"working… ({st['chars']} chars, {len(order)} tool calls)")
        try:
            rpc.start()
            init_params: dict[str, Any] = {
                "protocolVersion": 1,
                # No fs/terminal: the agent works with its own tools in its own cwd
                # (t3code declares the same for almost every agent).
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": CLIENT_INFO,
            }
            if self.cfg.get("init_meta"):
                init_params["_meta"] = self.cfg["init_meta"]
            init = rpc.request("initialize", init_params, timeout=float(self.cfg.get("startup_timeout") or 90))
            caps = init.get("agentCapabilities") or {}
            scaps = caps.get("sessionCapabilities") or {}
            if self.cfg.get("auth_eager"):
                self._authenticate(rpc, init, eager=True)
            meta = {**(self.cfg.get("session_meta") or {}).get("*", {}),
                    **(self.cfg.get("session_meta") or {}).get(self.o.mode, {})}
            base: dict[str, Any] = {"cwd": self.o.cwd, "mcpServers": []}
            if meta:
                base["_meta"] = meta
            if native_id:
                sess = self._reopen(rpc, base, native_id, caps, scaps)
            else:
                sess = self._new_session(rpc, base, init)
                r.native_id = sess.get("sessionId")
                if not r.native_id:
                    raise CrewError("session/new returned no sessionId")
                self.o.on_session(r.native_id)
                self.trace(f"new session {r.native_id}")
            self._configure(rpc, r.native_id, sess)

            st["live"] = True
            try:
                res = rpc.request("session/prompt", {"sessionId": r.native_id,
                                                     "prompt": [{"type": "text", "text": prompt}]},
                                  timeout=self.o.timeout, heartbeat=beat)
            except (TimeoutError, TurnCancelled) as e:
                self.trace(f"{'cancelled' if isinstance(e, TurnCancelled) else 'timeout'} — sending session/cancel")
                try:
                    rpc.notify("session/cancel", {"sessionId": r.native_id})
                    box: dict[str, Any] = {}  # wait for the prompt to return stopReason=cancelled
                    rpc.pump(15, until=lambda: "result" in box, rid=rpc.last_rid, box=box, cancellable=False)
                except Exception:
                    pass
                raise
            st["ended"] = True
            r.stop_reason = res.get("stopReason")
            usage = res.get("usage") or (res.get("_meta") or {}).get("usage")
            if isinstance(usage, dict):
                r.usage = usage
            if self.cfg.get("linger"):
                self._linger(rpc, tools, st, r)
            if r.stop_reason not in (None, "end_turn"):
                self.trace(f"stop reason: {r.stop_reason}")
            if r.stop_reason in ("refusal", "cancelled"):
                r.ok = False
                r.error = f"turn ended with stopReason={r.stop_reason}" + (
                    " (quota exhausted?)" if r.stop_reason == "refusal" and self.s.name == "agy" else "")
            elif r.stop_reason == "max_tokens":
                r.notes.append("answer was cut off (stopReason=max_tokens)")
        finally:
            flush()
            rpc.close()
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)
        r.messages = [s for s in segments if s]
        r.answer = pick_answer(r.messages)
        for t in order:  # only edits that actually happened (a rejected edit still names its file)
            if tools[t]["status"] == "completed":
                for path in tools[t].get("paths") or []:
                    r.add_file(path)
        r.tools = [{k: v for k, v in dict(tools[t], id=t).items() if k not in ("daemon", "paths")} for t in order]
        return r

    def _linger(self, rpc: RpcProcess, tools: dict[str, dict[str, Any]], st: dict[str, Any], r: TurnResult) -> None:
        """agy keeps working after end_turn: background commands and scheduled
        wakes reopen the turn on their own (AntigravityAdapterV2: wakeOnDetachedRequest,
        replyEndsWithUsageUpdate). Exiting now would kill that work."""
        def open_bg() -> list[dict[str, Any]]:
            return [t for t in tools.values() if t["status"] not in TERMINAL_TOOL and (
                (t.get("kind") == "execute" and not t.get("daemon")) or str(t.get("title") or "").startswith("Run schedule"))]

        expect_wake = bool(open_bg())
        if expect_wake:
            self.trace(f"agent still has {len(open_bg())} background task(s); waiting for it to finish")
        start = time.monotonic()
        # A tool call that never reports an end must not hold the lead for the
        # whole turn timeout; 15 min covers real builds and test runs.
        deadline = start + min(900.0, max(60.0, self.o.timeout - 5))

        def settled() -> bool:
            idle = time.monotonic() - rpc.last_activity
            if time.monotonic() >= deadline:
                return True
            if open_bg():
                return False
            if expect_wake and not st["usage_after_end"]:
                return idle >= 120  # t3code's quiet limit for an expected wake
            return idle >= 3.0

        try:
            rpc.pump(deadline - start + 1, until=settled,
                     heartbeat=lambda: self.trace("waiting on background work…"), what="background work")
        except (TimeoutError, CrewError):
            pass  # TurnCancelled propagates
        still = open_bg()
        if still:
            r.notes.append(f"stopped waiting with {len(still)} background task(s) still open "
                           f"({'; '.join(compact(t.get('title'), 60) for t in still[:3])}); they were terminated")

    def _authenticate(self, rpc: RpcProcess, init: dict[str, Any], eager: bool = False) -> bool:
        methods = init.get("authMethods") or []
        if not methods:
            return False
        want = os.environ.get(f"CREW_{self.s.name.upper().replace('-', '_')}_AUTH") or self.cfg.get("auth_method")
        ids = [m.get("id") for m in methods]
        mid = want if want in ids else next((m.get("id") for m in methods if m.get("type") == "agent"), None)
        if not mid:
            if eager:
                return False
            mid = ids[0]
        try:
            rpc.request("authenticate", {"methodId": mid}, timeout=120)
            return True
        except CrewError as e:
            hint = f" Run `{self.s.login}` once in a terminal." if self.s.login else ""
            raise CrewError(f"{self.s.name}: authenticate({mid}) failed: {e}.{hint}")

    def _new_session(self, rpc: RpcProcess, base: dict[str, Any], init: dict[str, Any]) -> dict[str, Any]:
        try:
            return rpc.request("session/new", base, timeout=180)
        except CrewError as e:
            msg = str(e).lower()
            if not ("auth" in msg or "-32000" in msg or "sign in" in msg or "login" in msg):
                raise
            if self._authenticate(rpc, init):
                return rpc.request("session/new", base, timeout=180)
            hint = f" Run `{self.s.login}` once in a terminal." if self.s.login else ""
            raise CrewError(f"{self.s.name} is not signed in: {e}.{hint}")

    def _reopen(self, rpc: RpcProcess, base: dict[str, Any], sid: str, caps: dict[str, Any],
                scaps: dict[str, Any]) -> dict[str, Any]:
        pref = self.cfg.get("resume") or "auto"
        methods: list[str] = []
        if pref in ("resume", "auto") and "resume" in scaps:
            methods.append("session/resume")
        if caps.get("loadSession"):
            methods.append("session/load")
        if pref == "load":
            methods.sort(key=lambda m: m != "session/load")
        if not methods:
            raise ResumeFailed(f"{self.s.name} cannot reopen sessions (no loadSession/resume capability)")
        last: Exception | None = None
        for m in methods:
            try:
                sess = rpc.request(m, {**base, "sessionId": sid}, timeout=300,
                                   idle_ready=self.cfg.get("load_idle_ready") if m == "session/load" else None)
                self.trace(f"{'resumed' if m.endswith('resume') else 'loaded'} session {sid}")
                return sess
            except CrewError as e:
                last = e
                self.trace(f"{m} failed: {compact(str(e), 160)}")
        raise ResumeFailed(str(last))

    def _configure(self, rpc: RpcProcess, sid: str | None, sess: dict[str, Any]) -> None:
        """Mode, model, effort and extra config. Re-applied on every reopen (a cold
        resume reports defaults)."""
        opts = {o.get("id"): o for o in sess.get("configOptions") or [] if isinstance(o, dict)}
        by_cat = {o.get("category"): o for o in opts.values() if o.get("category")}

        def set_opt(cid: str, value: Any, label: str) -> bool:
            cur = opts.get(cid, {}).get("currentValue")
            if cur == value:
                return True
            try:
                rpc.request("session/set_config_option", {"sessionId": sid, "configId": cid, "value": value}, timeout=60)
                self.trace(f"{label} → {value}")
                return True
            except CrewError as e:
                self.trace(f"warn: could not set {label}={value}: {compact(str(e), 160)}")
                return False

        # mode
        modes = sess.get("modes") or {}
        avail = [m.get("id") for m in modes.get("availableModes") or [] if m.get("id")]
        mode_opt = by_cat.get("mode")
        if mode_opt:
            avail = avail or [v.get("value") for v in _flat_options(mode_opt)]
        want = (self.cfg.get("mode_values") or {}).get(self.o.mode)
        if not want:
            low = {str(a).lower(): a for a in avail}
            want = next((low[p.lower()] for p in MODE_PREFS[self.o.mode] if p.lower() in low), None)
        if want and want in avail:
            if mode_opt:
                set_opt(mode_opt["id"], want, "mode")
            elif modes.get("currentModeId") != want:
                try:
                    rpc.request("session/set_mode", {"sessionId": sid, "modeId": want}, timeout=60)
                    self.trace(f"mode → {want}")
                except CrewError as e:
                    self.trace(f"warn: could not set mode {want}: {compact(str(e), 160)}")
        # model
        if self.o.model and self.cfg.get("model_via") != "flag":
            mo = by_cat.get("model") or opts.get("model")
            if mo:
                set_opt(mo["id"], self.o.model, "model")
            elif isinstance(sess.get("models"), dict):
                try:
                    rpc.request("session/set_model", {"sessionId": sid, "modelId": self.o.model}, timeout=60)
                    self.trace(f"model → {self.o.model}")
                except CrewError as e:
                    self.trace(f"warn: could not set model: {compact(str(e), 160)}")
            else:
                self.trace(f"warn: {self.s.name} exposes no model selector over ACP; --model ignored")
        # effort
        if self.o.effort and self.cfg.get("model_via") != "flag":
            eo = opts.get(self.cfg.get("effort_config") or "") or by_cat.get("thought_level") \
                or opts.get("effort") or opts.get("reasoning_effort")
            if eo:
                set_opt(eo["id"], self.o.effort, "effort")
        # extra per-mode config (e.g. kiro autopilot=on for full access)
        for cid, value in ((self.cfg.get("config") or {}).get(self.o.mode) or {}).items():
            if cid in opts:
                set_opt(cid, value, cid)


def _flat_options(opt: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for v in opt.get("options") or []:
        if isinstance(v, dict) and isinstance(v.get("options"), list):
            out += [x for x in v["options"] if isinstance(x, dict)]
        elif isinstance(v, dict):
            out.append(v)
    return out


# --------------------------------------------------------------------------- #
# Codex adapter — `codex app-server`
# (t3code: orchestration-v2/Adapters/CodexAdapterV2.ts, effect-codex-app-server)
# --------------------------------------------------------------------------- #

CODEX_SANDBOX = {"full": "danger-full-access", "edit": "workspace-write", "read": "read-only"}
CODEX_SANDBOX_POLICY = {"full": {"type": "dangerFullAccess"}, "edit": {"type": "workspaceWrite"},
                        "read": {"type": "readOnly"}}


class CodexAdapter:
    def __init__(self, spec: AgentSpec, launch: list[str], launch_env: dict[str, str], o: TurnOpts,
                 trace: Trace, wire: Path | None):
        self.s, self.launch, self.launch_env, self.o, self.trace, self.wire = spec, launch, launch_env, o, trace, wire

    def run(self, prompt: str, native_id: str | None) -> TurnResult:
        r = TurnResult(native_id=native_id)
        argv = self.launch + build_args(self.s.args, self.o)
        rpc = RpcProcess(argv, self.o.cwd, child_env(self.s, self.launch_env), self.wire,
                         label="codex app-server", jsonrpc=False)
        st: dict[str, Any] = {"turn": None, "done": None, "chars": 0, "msgs": []}

        def on_notify(method: str, p: dict[str, Any]) -> None:
            if st["turn"] and p.get("turnId") not in (None, st["turn"]):
                return
            if method == "item/agentMessage/delta":
                if st["chars"] == 0:
                    self.trace("answering…")
                st["chars"] += len(p.get("delta") or "")
            elif method == "item/started":
                it = p.get("item") or {}
                t = it.get("type")
                if t == "commandExecution":
                    self.trace(f"exec: {compact(it.get('command'), 90)}")
                elif t == "fileChange":
                    self.trace("edit: " + compact(", ".join(c.get("path", "?") for c in it.get("changes") or []), 90))
                elif t == "mcpToolCall":
                    self.trace(f"mcp: {it.get('server')}.{it.get('tool')}")
                elif t == "webSearch":
                    self.trace(f"web: {compact(it.get('query'), 90)}")
                elif t == "imageGeneration":
                    self.trace("generating image…")
                elif t == "collabAgentToolCall":
                    self.trace("spawning a codex sub-agent…")
            elif method == "item/completed":
                it = p.get("item") or {}
                t = it.get("type")
                if t == "agentMessage":
                    text = (it.get("text") or "").strip()
                    if text:
                        st["msgs"].append((text, it.get("phase")))
                elif t == "fileChange":
                    if it.get("status") == "completed":
                        for c in it.get("changes") or []:
                            r.add_file(c.get("path"))
                    r.tools.append({"kind": "edit", "title": compact(", ".join(c.get("path", "") for c in it.get("changes") or []), 120),
                                    "status": it.get("status")})
                elif t == "commandExecution":
                    r.tools.append({"kind": "execute", "title": compact(it.get("command"), 120),
                                    "status": it.get("status"), "exit_code": it.get("exitCode")})
                elif t == "imageGeneration":
                    r.add_artifact(it.get("savedPath"))
                    r.tools.append({"kind": "image", "title": compact(it.get("revisedPrompt"), 120), "status": it.get("status")})
                elif t in ("mcpToolCall", "dynamicToolCall", "webSearch"):
                    r.tools.append({"kind": t, "title": compact(it.get("tool") or it.get("query"), 120),
                                    "status": it.get("status")})
            elif method == "thread/tokenUsage/updated":
                tu = p.get("tokenUsage") or {}
                r.usage = tu.get("total") or tu.get("last") or tu
            elif method == "turn/completed":
                turn = p.get("turn") or {}
                if st["turn"] is None or turn.get("id") == st["turn"]:
                    st["done"] = turn
            elif method == "error":
                if not p.get("willRetry"):
                    self.trace(f"error: {compact((p.get('error') or {}).get('message') or p, 200)}")

        def on_request(method: str, p: dict[str, Any]) -> dict[str, Any] | None:
            exec_ok = self.o.mode == "full"
            edit_ok = self.o.mode in ("full", "edit")
            if method == "item/commandExecution/requestApproval":
                self.trace(f"{'approved' if exec_ok else 'declined'} exec {compact(p.get('command'), 80)}")
                return {"decision": "accept" if exec_ok else "decline"}
            if method == "item/fileChange/requestApproval":
                return {"decision": "accept" if edit_ok else "decline"}
            if method == "execCommandApproval":
                return {"decision": "approved" if exec_ok else "denied"}
            if method == "applyPatchApproval":
                return {"decision": "approved" if edit_ok else "denied"}
            if method == "item/permissions/requestApproval":
                return {"permissions": p.get("permissions") or {} if exec_ok else {}, "scope": "turn"}
            if method == "item/tool/requestUserInput":
                r.questions.append(compact(p.get("questions") or p, 200) + " → declined (no human attached)")
                return {"answers": {}}
            if method == "mcpServer/elicitation/request":
                return {"action": "decline"}
            return None

        rpc.on_notify, rpc.on_request = on_notify, on_request
        beat = lambda: self.trace(f"working… ({st['chars']} chars, {len(r.tools)} actions)")
        try:
            rpc.start()
            init = rpc.request("initialize", {"clientInfo": CLIENT_INFO, "capabilities": {
                "experimentalApi": True,
                "optOutNotificationMethods": ["turn/diff/updated", "item/commandExecution/outputDelta",
                                              "item/fileChange/outputDelta"]}}, timeout=90)
            rpc.notify("initialized")
            r.model = None
            tp: dict[str, Any] = {"cwd": self.o.cwd, "approvalPolicy": "never", "sandbox": CODEX_SANDBOX[self.o.mode]}
            if self.o.model:
                tp["model"] = self.o.model
            if native_id:
                res = self._resume(rpc, native_id, tp)
            else:
                res = rpc.request("thread/start", tp, timeout=180)
                r.native_id = (res.get("thread") or {}).get("id")
                if not r.native_id:
                    raise CrewError("thread/start returned no thread id")
                self.o.on_session(r.native_id)
                self.trace(f"new thread {r.native_id} ({init.get('userAgent', '').split(' ')[0]})")
            r.model = res.get("model")
            turn_params: dict[str, Any] = {
                "threadId": r.native_id, "cwd": self.o.cwd,
                "input": [{"type": "text", "text": prompt, "text_elements": []}],
                "approvalPolicy": "never", "sandboxPolicy": CODEX_SANDBOX_POLICY[self.o.mode],
            }
            if self.o.effort:
                turn_params["effort"] = self.o.effort
            tres = rpc.request("turn/start", turn_params, timeout=120)
            st["turn"] = (tres.get("turn") or {}).get("id")
            try:
                rpc.pump(self.o.timeout, until=lambda: st["done"] is not None, heartbeat=beat, what="turn/completed")
            except (TimeoutError, TurnCancelled) as e:
                self.trace(f"{'cancelled' if isinstance(e, TurnCancelled) else 'timeout'} — sending turn/interrupt")
                try:
                    rpc.request("turn/interrupt", {"threadId": r.native_id, "turnId": st["turn"]}, timeout=20,
                                cancellable=False)
                    rpc.pump(15, until=lambda: st["done"] is not None, cancellable=False)
                except Exception:
                    pass
                raise
            done = st["done"] or {}
            r.stop_reason = done.get("status")
            if done.get("status") != "completed":
                r.ok = False
                err = done.get("error") or {}
                r.error = err.get("message") or f"turn {done.get('status')}"
        finally:
            rpc.close()
        r.messages = [m for m, _ in st["msgs"]]
        # t3code: final text is the agentMessage whose phase is final_answer (or unset).
        finals = [m for m, ph in st["msgs"] if ph in (None, "final_answer")]
        r.answer = (finals[-1] if finals else pick_answer(r.messages)).strip()
        return r

    def _resume(self, rpc: RpcProcess, tid: str, tp: dict[str, Any]) -> dict[str, Any]:
        params = {"threadId": tid, "excludeTurns": True, **tp}
        for attempt in range(4):
            try:
                res = rpc.request("thread/resume", params, timeout=180)
                self.trace(f"resumed thread {tid}")
                return res
            except CrewError as e:
                msg = str(e)
                if "archived" in msg and attempt == 0:
                    rpc.request("thread/unarchive", {"threadId": tid}, timeout=60)
                    continue
                if ("active writer" in msg or "is closing" in msg) and attempt < 3:
                    self.trace("thread still held by a previous process; retrying")
                    time.sleep(3 + attempt * 3)
                    continue
                raise ResumeFailed(msg)
        raise ResumeFailed("thread/resume kept failing")


# --------------------------------------------------------------------------- #
# Claude Code adapter — `claude -p --output-format stream-json`
# (t3code: orchestration-v2/Adapters/ClaudeAdapterV2.ts, ClaudeTextGeneration.ts)
# --------------------------------------------------------------------------- #

# t3code mapping (ClaudeAdapterV2 makeClaudeQueryOptions): full-access →
# bypassPermissions, auto-accept-edits → acceptEdits, read-only → dontAsk + read tools.
CLAUDE_PERMISSION = {"full": "bypassPermissions", "edit": "acceptEdits", "read": "dontAsk"}
CLAUDE_READ_TOOLS = "Read,Glob,Grep,WebSearch,WebFetch,TodoWrite"
CLAUDE_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


class ClaudeAdapter:
    def __init__(self, spec: AgentSpec, launch: list[str], launch_env: dict[str, str], o: TurnOpts,
                 trace: Trace, wire: Path | None):
        self.s, self.launch, self.launch_env, self.o, self.trace, self.wire = spec, launch, launch_env, o, trace, wire

    def run(self, prompt: str, native_id: str | None) -> TurnResult:
        r = TurnResult(native_id=native_id)
        argv = self.launch + ["-p", "--output-format", "stream-json", "--verbose",
                              "--permission-mode", CLAUDE_PERMISSION[self.o.mode]]
        if self.o.mode == "read":
            argv += ["--allowedTools", CLAUDE_READ_TOOLS]
        if native_id:
            argv += ["--resume", native_id]
        else:
            r.native_id = str(uuid.uuid4())  # t3code mints the id itself
            argv += ["--session-id", r.native_id]
        if self.o.model:
            argv += ["--model", self.o.model]
        if self.o.effort:
            argv += ["--effort", self.o.effort]
        argv += build_args(self.s.args, self.o)
        proc = JsonLineProcess(argv, self.o.cwd, child_env(self.s, self.launch_env), self.wire,
                               label="claude", stdin_text=prompt)
        result: dict[str, Any] | None = None
        stale: dict[str, Any] | None = None
        msg_text: dict[str, list[str]] = {}
        msg_order: list[str] = []
        by_id: dict[str, dict[str, Any]] = {}
        try:
            proc.start()
            start = time.monotonic()
            last_beat = start
            while True:
                check_cancel()
                t = time.monotonic()
                if t - start >= self.o.timeout:
                    self.trace("timeout — stopping claude")
                    raise TimeoutError(f"timed out after {self.o.timeout:.0f}s")
                if t - last_beat >= HEARTBEAT_SECS:
                    last_beat = t
                    self.trace(f"working… ({len(r.tools)} tool calls)")
                try:
                    m = proc.q.get(timeout=0.5)
                except queue.Empty:
                    continue
                if m is None:
                    break
                typ = m.get("type")
                if typ == "system" and m.get("subtype") == "init":
                    sid = m.get("session_id")
                    if sid:
                        if sid != r.native_id and native_id:
                            self.trace(f"claude switched session id → {sid}")
                        r.native_id = sid
                    r.model = m.get("model")
                    self.o.on_session(r.native_id)
                    self.trace(("resumed" if native_id else "new") + f" session {r.native_id} ({r.model})")
                elif typ == "assistant" and not m.get("parent_tool_use_id"):
                    msg = m.get("message") or {}
                    mid = msg.get("id") or f"m{len(msg_order)}"
                    for block in msg.get("content") or []:
                        bt = block.get("type")
                        if bt == "text" and block.get("text"):
                            if mid not in msg_text:
                                msg_text[mid] = []
                                msg_order.append(mid)
                            msg_text[mid].append(block["text"])
                        elif bt == "tool_use":
                            name = block.get("name") or "tool"
                            inp = block.get("input") or {}
                            hint = (inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("url")
                                    or inp.get("query") or inp.get("description") or "")
                            entry = {"kind": name, "title": compact(hint, 120), "status": "started"}
                            if name in CLAUDE_WRITE_TOOLS:
                                entry["path"] = inp.get("file_path") or inp.get("notebook_path")
                            r.tools.append(entry)
                            if block.get("id"):
                                by_id[block["id"]] = entry
                            self.trace(f"{name}: {compact(hint, 90)}")
                elif typ == "user":
                    for block in (m.get("message") or {}).get("content") or []:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            e = by_id.get(block.get("tool_use_id") or "")
                            if e:
                                e["status"] = "failed" if block.get("is_error") else "completed"
                elif typ == "result":
                    # Resuming a session whose last turn was cancelled: Claude first
                    # closes that turn with an empty result (num_turns 0, no
                    # terminal_reason), then runs our prompt. Skip it.
                    if (not native_id or m.get("num_turns") or m.get("terminal_reason") or m.get("is_error")
                            or (m.get("result") or "").strip()):
                        result = m
                        break
                    stale = m
                    self.trace("closed the interrupted previous turn; continuing")
        except (TimeoutError, TurnCancelled):
            if proc.proc:
                interrupt_tree(proc.proc)
                try:
                    proc.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            raise
        finally:
            proc.close(grace=5)

        result = result or stale
        r.messages = ["".join(msg_text[k]).strip() for k in msg_order if "".join(msg_text[k]).strip()]
        for e in r.tools:
            if e.get("status") == "completed" and e.get("path"):
                r.add_file(e.pop("path"))
            e.pop("path", None)
        tail = "".join(proc.stderr_tail[-15:])
        if result is None:
            if "No conversation found" in tail:
                raise ResumeFailed(f"claude: no conversation {native_id} in {self.o.cwd}")
            if "cannot be used with root" in tail:
                raise CrewError("claude refuses bypassPermissions as root; use --mode edit")
            rc = proc.proc.returncode if proc.proc else None
            raise CrewError(f"claude exited (code {rc}) without a result" + (f"\n{tail.strip()}" if tail.strip() else ""))
        r.native_id = result.get("session_id") or r.native_id
        r.stop_reason = result.get("terminal_reason") or result.get("subtype")
        r.usage = dict(result.get("usage") or {})
        for k in ("total_cost_usd", "num_turns", "duration_ms"):
            if k in result:
                r.usage[k] = result[k]
        text = result.get("result")
        r.answer = text.strip() if isinstance(text, str) and text.strip() else pick_answer(r.messages)
        if result.get("is_error") or result.get("subtype") != "success":
            r.ok = False
            errs = [e for e in (result.get("errors") or []) if "[ede_diagnostic]" not in str(e)]
            if native_id and any("No conversation found" in str(e) for e in errs + [text or ""]):
                raise ResumeFailed(f"claude: no conversation {native_id} under {self.o.cwd}")
            r.error = "; ".join(map(str, errs)) or r.answer or f"claude result: {result.get('subtype')}"
        for d in result.get("permission_denials") or []:
            r.notes.append(f"permission denied: {compact(d, 120)}")
        return r


ADAPTERS = {"acp": AcpAdapter, "codex": CodexAdapter, "claude": ClaudeAdapter}


# --------------------------------------------------------------------------- #
# The brief a sub-agent gets on its first turn
# --------------------------------------------------------------------------- #


def brief(rec: dict[str, Any]) -> str:
    mode_line = {
        "full": "You have full tool access in your working directory; act without asking for confirmation.",
        "edit": "You may read and edit files in your working directory; shell commands may be refused.",
        "read": "You are read-only: investigate and report, do not modify files.",
    }[rec["mode"]]
    role = rec.get("role") or ""
    role_line = ROLES.get(role, role)
    wt = rec.get("worktree")
    lines = [
        "<crew_brief>",
        f"You are \"{rec['name']}\", a sub-agent that {rec.get('lead') or 'the lead agent'} delegated work to"
        + (f" (role: {role})." if role else "."),
        f"Working directory: {rec['cwd']}" + (f" — a git worktree on branch {wt['branch']}, isolated from the lead's checkout."
                                               if wt else ""),
        mode_line,
    ]
    if role_line:
        lines.append(role_line)
    lines += [
        "No human is watching this session live. Do not stop to ask questions: if something is ambiguous, "
        "make the most reasonable choice and state the assumption.",
        "Do the work yourself; do not start further sub-agents unless the task says to.",
        "Save deliverable files inside your working directory (copy them there if a tool saves elsewhere).",
        "Your final message of each turn is handed back to the lead verbatim, so make it self-contained: "
        "lead with the deliverable itself (or the absolute paths of files you created or changed), "
        "then caveats and open questions. No pleasantries.",
        "The lead may come back with follow-ups in this same conversation.",
        "</crew_brief>",
        "",
    ]
    return "\n".join(lines) + "\n"


def history_handoff(turns: list[dict[str, Any]], budget: int = 14000) -> str:
    """When the native session can't be reopened, carry the conversation over
    as text (t3code does the same: injectHistory / handoff)."""
    parts: list[str] = []
    used = 0
    for t in reversed([t for t in turns if t.get("ok") or t.get("answer")]):
        piece = (f"[turn {t.get('n')}] lead: {t.get('prompt', '').strip()}\n"
                 f"[turn {t.get('n')}] you: {(t.get('answer') or '').strip()}\n")
        if used + len(piece) > budget:
            piece = piece[: max(0, budget - used)] + "…\n"
            parts.append(piece)
            break
        parts.append(piece)
        used += len(piece)
    if not parts:
        return ""
    return ("<crew_history>\nYour previous session could not be reopened, so here is the conversation so far "
            "(oldest first). Continue from it.\n" + "".join(reversed(parts)) + "</crew_history>\n\n")


# --------------------------------------------------------------------------- #
# Running a turn
# --------------------------------------------------------------------------- #


def run_turn(store: Store, name: str, prompt: str, echo: bool) -> dict[str, Any]:
    """Run one turn on a session synchronously (caller holds the lock)."""
    global _CANCEL_FILE, _CHILD_PID_FILE
    _CANCEL_FILE, _CHILD_PID_FILE = store.dir(name) / "cancel", store.dir(name) / "child.pid"
    try:
        return _run_turn(store, name, prompt, echo)
    finally:
        for f in (_CANCEL_FILE, _CHILD_PID_FILE):
            try:
                f.unlink()
            except OSError:
                pass
        _CANCEL_FILE = _CHILD_PID_FILE = None


def _run_turn(store: Store, name: str, prompt: str, echo: bool) -> dict[str, Any]:
    rec = store.load(name)
    n = int(rec.get("turns") or 0) + 1
    trace = Trace(f"{name}·{rec['agent']}", store.trace_path(name), echo)
    started = now()
    rec.update(state="running", pid=os.getpid(), run_started_at=started, last_error=None)
    store.save(rec)
    opts = TurnOpts(cwd=rec["cwd"], mode=rec.get("mode") or "full", model=rec.get("model"),
                    effort=rec.get("effort"), timeout=float(rec.get("timeout") or DEFAULT_TIMEOUT),
                    extra_args=list(rec.get("extra_args") or []), prefer=rec.get("prefer") or "auto")
    live: dict[str, str | None] = {"sid": rec.get("native_id")}

    def remember(sid: str) -> None:
        live["sid"] = sid
        r2 = store.load(name)
        if r2.get("native_id") != sid:
            r2["native_id"] = sid
            store.save(r2)

    opts.on_session = remember
    res = TurnResult(native_id=rec.get("native_id"))
    first = not rec.get("native_id")
    try:
        spec = resolve_agent(rec["agent"])
        launch = spec.resolve(opts.prefer)
        if not launch:
            raise CrewError(f"{spec.name} is not installed. "
                            + (f"Install it with `crew.py install {rec['agent']}`" if spec.registry_agent
                               else f"Install: {spec.install}"))
        argv0, launch_env, source = launch
        if not os.path.isdir(opts.cwd):
            raise CrewError(f"this session's working directory no longer exists: {opts.cwd}. "
                            f"Start a new session (`new … --cwd DIR`) or recreate the directory.")
        trace(f"turn {n} → {spec.name} [{spec.protocol}, {source}, mode={opts.mode}] in {opts.cwd}")
        adapter = ADAPTERS[spec.protocol](spec, argv0, launch_env, opts, trace, store.wire_path(name))
        body = (brief(rec) if first and rec.get("brief", True) else "") + prompt
        before = snapshot(opts.cwd) if opts.cwd != str(Path.home()) else None
        try:
            res = adapter.run(body, rec.get("native_id"))
        except ResumeFailed as e:
            trace(f"could not reopen session {rec.get('native_id')}: {compact(str(e), 200)} — "
                  "starting a new one with the conversation handed over")
            body = (brief(rec) if rec.get("brief", True) else "") + history_handoff(store.turns(name)) + prompt
            res = adapter.run(body, None)
            res.notes.append("native session could not be reopened; started a new one with the prior turns handed over as text")
        if res.ok and not res.answer:
            failed = [t for t in res.tools if t.get("status") == "failed"]
            res.notes.append(f"the agent ended its turn without a text reply ({len(res.tools)} tool call(s), "
                             f"{len(failed)} failed{': ' + '; '.join(compact(t.get('title'), 60) for t in failed[:3]) if failed else ''}) "
                             "— ask it to report what happened")
        reported = [os.path.normpath(f if os.path.isabs(f) else os.path.join(opts.cwd, f)) for f in res.files]
        res.files = list(dict.fromkeys(reported + changed_files(before, opts.cwd)))
    except TurnCancelled:
        res.ok, res.error = False, "cancelled by the lead"
    except (CrewError, TimeoutError) as e:
        res.ok, res.error = False, str(e)
    except KeyboardInterrupt:
        res.ok, res.error = False, "cancelled"
    except Exception as e:  # keep the session record consistent whatever happens
        res.ok, res.error = False, f"{type(e).__name__}: {e}"

    res.native_id = res.native_id or live["sid"]
    dur = now() - started
    turn = {
        "n": n, "started_at": started, "duration_s": round(dur, 1), "prompt": prompt,
        "ok": res.ok, "error": res.error, "answer": res.answer, "messages": res.messages,
        "files": res.files, "artifacts": res.artifacts, "questions": res.questions, "notes": res.notes,
        "tools": res.tools[-200:], "usage": res.usage, "stop_reason": res.stop_reason,
        "native_id": res.native_id, "model": res.model,
    }
    store.append_turn(name, turn)
    rec = store.load(name)
    if res.native_id:
        rec["native_id"] = res.native_id
    rec["turns"] = n
    rec.update(state="idle" if res.ok else "failed", pid=None, last_error=res.error, last_turn_at=now())
    if res.model:
        rec["resolved_model"] = res.model
    store.save(rec)
    trace(("done" if res.ok else f"FAILED: {compact(res.error, 300)}") + f" in {dur:.0f}s")
    trace.close()
    return turn


def print_turn(rec: dict[str, Any], turn: dict[str, Any], as_json: bool, header: bool, show_all: bool = False) -> None:
    if as_json:
        print(json.dumps({"name": rec["name"], "agent": rec["agent"], "native_id": rec.get("native_id"), **turn},
                         ensure_ascii=False, indent=2))
        return
    if header:
        status = "ok" if turn.get("ok") else "FAILED"
        print(f"━━━ {rec['name']} ({rec['agent']}) · turn {turn.get('n')} · {status} · {turn.get('duration_s')}s ━━━")
    body = "\n\n".join(turn.get("messages") or []) if show_all else (turn.get("answer") or "")
    if body:
        print(body)
    out = sys.stdout if header else sys.stderr
    if not turn.get("ok"):
        print(f"[crew] error: {turn.get('error')}", file=out)
    extra = []
    for key, label in (("files", "files changed"), ("artifacts", "artifacts"), ("questions", "questions it asked"),
                       ("notes", "notes")):
        if turn.get(key):
            extra.append(f"{label}: " + " | ".join(turn[key]))
    if extra:
        print("\n[crew] " + "\n[crew] ".join(extra))
    if header:
        print()


def decode_text(data: bytes) -> str:
    """UTF-8 (with or without BOM) first; else the locale's code page (e.g. GBK)."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        import locale
        return data.decode(locale.getpreferredencoding(False) or "utf-8", "replace")


def read_prompt(args: argparse.Namespace) -> str:
    parts: list[str] = []
    if getattr(args, "file", None):
        for f in args.file:
            parts.append(decode_text(Path(f).read_bytes()))
    p = getattr(args, "prompt", None)
    if p == "-" or (not p and not parts and not sys.stdin.isatty()):
        parts.append(decode_text(sys.stdin.buffer.read()) if hasattr(sys.stdin, "buffer") else sys.stdin.read())
    elif p:
        parts.insert(0, p)
    text = "\n\n".join(x.strip() for x in parts if x and x.strip())
    if not text:
        die("no prompt given (pass it as an argument, `-` for stdin, or --file)")
    return text


def launch_detached(store: Store, name: str, prompt: str) -> int:
    d = store.dir(name)
    pend = d / f"pending-{int(now() * 1000)}.txt"
    pend.write_text(prompt, encoding="utf-8")
    log = open(d / "worker.log", "a", encoding="utf-8")
    argv = [sys.executable, os.path.abspath(__file__), "--board", store.board, "_worker", name, str(pend)]
    # The worker writes its trace to worker.log; without this a Windows
    # worker encodes it as the ANSI code page (GBK…) and dies on the first "…".
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    attempts = [spawn_flags(detached=True)]
    if IS_WINDOWS:
        # Leave the caller's job object too: agent harnesses often kill the
        # whole job when the shell command that ran us returns.
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        attempts.insert(0, {"creationflags": attempts[0]["creationflags"] | breakaway})
    try:
        for i, kw in enumerate(attempts):
            try:
                proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                        close_fds=True, env=env, **kw)
                break
            except OSError:  # the job forbids breakaway: start inside it
                if i == len(attempts) - 1:
                    raise
    finally:
        log.close()
    rec = store.load(name)
    rec.update(state="running", pid=proc.pid, run_started_at=now(), last_error=None, unread=None)
    store.save(rec)
    return proc.pid


def make_worktree(cwd: str, board: str, name: str) -> tuple[str, dict[str, str]]:
    """t3code's delegate_task isolation:"worktree" — a separate checkout from HEAD."""
    try:
        out = run_text(["git", "-C", cwd, "rev-parse", "--show-toplevel"], timeout=30)
        if out.returncode != 0:
            raise OSError(out.stderr)
        top = os.path.normpath(out.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        die(f"--worktree needs a git repository; {cwd} is not one")
        raise AssertionError
    rel = os.path.relpath(cwd, top)
    path = crew_home() / "worktrees" / board / name
    branch = f"crew/{name}-{uuid.uuid4().hex[:6]}"
    path.parent.mkdir(parents=True, exist_ok=True)
    out = run_text(["git", "-C", top, "worktree", "add", "-b", branch, str(path), "HEAD"], timeout=300)
    if out.returncode != 0:
        die(f"git worktree add failed: {out.stderr.strip()}")
    wcwd = str(path / rel) if rel != "." else str(path)
    return wcwd, {"repo": top, "path": str(path), "branch": branch}


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def cmd_agents(args: argparse.Namespace) -> int:
    cat = load_catalog()
    reg = load_registry(cat, refresh=args.refresh, quiet=False)
    reg_by_id = {a.get("id"): a for a in reg.get("agents") or []}
    rows: list[dict[str, Any]] = []
    seen_rids: set[str] = set()
    for name, e in (cat.get("agents") or {}).items():
        rid = e.get("registry")
        if rid:
            seen_rids.add(rid)
        try:
            spec = resolve_agent(name, cat)
        except SystemExit:
            rows.append({"agent": name, "status": "unavailable", "protocol": "acp", "summary": e.get("summary", "")})
            continue
        launch = spec.resolve()
        status = launch[2] if launch else ("installable" if spec.registry_agent and plan_install(spec.registry_agent)
                                           else "missing")
        rows.append({"agent": name, "status": status, "protocol": spec.protocol, "summary": spec.summary,
                     "registry": rid, "path": launch[0][0] if launch else (spec.install or ""),
                     "t3code_driver": e.get("t3code_driver")})
    if args.all:
        for rid, a in sorted(reg_by_id.items()):
            if rid in seen_rids:
                continue
            spec = registry_spec(cat, a)
            launch = spec.resolve()
            status = launch[2] if launch else ("installable" if plan_install(a) else "unsupported")
            rows.append({"agent": rid, "status": status, "protocol": "acp", "registry": rid,
                         "summary": (a.get("name") or rid) + " — " + compact(a.get("description"), 70),
                         "path": launch[0][0] if launch else f"crew.py install {rid}"})
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    mark = {"local": "●", "custom": "●"}
    for r in rows:
        m = mark.get(r["status"], "◐" if str(r["status"]).startswith("registry") else "○")
        print(f"{m} {r['agent']:<14} {r['status']:<16} {r['protocol']:<6} {compact(r['summary'], 70)}")
    print("\n● ready (on PATH)   ◐ installed by crew from the ACP Registry   ○ not installed "
          "(`crew.py install <agent>`)")
    if not args.all:
        print(f"{len(reg_by_id)} agents in the ACP Registry — `crew.py agents --all` lists every one.")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    cat = load_catalog()
    load_registry(cat, refresh=args.refresh, quiet=False)
    rc = 0
    for name in args.agents:
        spec = resolve_agent(name, cat)
        if not spec.registry_agent:
            if spec.local_binary():
                print(f"● {spec.name}: already on PATH ({spec.local_binary()})")
            else:
                print(f"○ {spec.name}: not in the ACP Registry — install it yourself: {spec.install}")
                rc = 1
            continue
        a = spec.registry_agent
        if installed_receipt(a) and not args.force:
            print(f"◐ {spec.name}: {a['id']} {a['version']} already installed")
            continue
        plan = plan_install(a)
        if not plan:
            print(f"○ {spec.name}: no distribution for {platform_target()} (needs npm/uv?)")
            rc = 1
            continue
        kind, d = plan
        what = d.get("archive") or d.get("package")
        print(f"installing {a['id']} {a['version']} via {kind}: {what}")
        try:
            r = install_agent(a, log=lambda s: print(f"  {s}"))
            print(f"◐ {spec.name}: ready → {r['executable']} {' '.join(r.get('args') or [])}")
            if spec.login:
                print(f"  sign in once if needed: {spec.login}")
        except CrewError as e:
            print(f"✗ {spec.name}: {e}")
            rc = 1
    return rc


def cmd_check(args: argparse.Namespace) -> int:
    """Handshake (free): binary, protocol, sign-in. With --live, also a real
    two-turn conversation across two processes: the whole path a lead uses."""
    cat = load_catalog()
    names = args.agents or [n for n in (cat.get("agents") or {}) if _quiet_runnable(n, cat)]
    rc = 0
    for name in names:
        spec = resolve_agent(name, cat)
        launch = spec.resolve()
        if not launch:
            print(f"○ {spec.name}: not installed — {spec.install}")
            continue
        t0 = time.monotonic()
        try:
            msg = _probe(spec, launch)
            print(f"● {spec.name}: ok ({time.monotonic() - t0:.1f}s) — {msg}", flush=True)
        except Exception as e:
            rc = 1
            looks_auth = re.search(r"\bauth|log ?in\b|sign(ed)? ?(in|out)|credential|unauthori[sz]ed|\b40[13]\b",
                                   str(e), re.I)
            print(f"✗ {spec.name}: {compact(str(e), 300)}"
                  + (f"  → sign in once with `{spec.login}`" if spec.login and looks_auth else ""))
            continue
        if args.live:
            try:
                print(f"  live: {_live_test(name)}", flush=True)
            except Exception as e:
                rc = 1
                print(f"  live: ✗ {compact(str(e), 300)}  (retry: crew.py check --live {name})", flush=True)
    return rc


def _live_test(agent: str) -> str:
    """Two real turns in two processes: the second must recall the first."""
    store = Store("crew-selftest")
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", agent)[:40] or "agent"
    if store.exists(name):
        _remove(store, name, prune=False)
    # A plain word, not a "token": some agents refuse to echo token-like strings.
    word = f"{['papaya', 'walnut', 'harbor', 'violet', 'meadow', 'copper'][uuid.uuid4().int % 6]}-{uuid.uuid4().int % 9000 + 1000}"
    probe_dir = crew_home() / "probe"
    probe_dir.mkdir(parents=True, exist_ok=True)
    store.save({"name": name, "agent": agent, "cwd": str(probe_dir), "mode": "read", "brief": True,
                "lead": "crew's setup check",
                "timeout": 300, "native_id": None, "turns": 0, "state": "idle", "pid": None,
                "created_at": now(), "board": store.board})
    try:
        times = []
        for prompt in (f"This is a quick connectivity check. Please reply with just this word: {word}",
                       "Which word did I ask you to reply with a moment ago? Reply with just that word."):
            store.lock(name)
            try:
                t = run_turn(store, name, prompt, echo=False)
            finally:
                store.unlock(name)
            if not t["ok"]:
                raise CrewError(f"live turn {t['n']} failed: {t['error']}")
            if word not in (t.get("answer") or ""):
                raise CrewError(f"live turn {t['n']}: expected {word}, got {compact(t.get('answer') or '(empty)', 80)!r}"
                                + (" — the session did not resume" if t["n"] == 2 else ""))
            times.append(t["duration_s"])
        return f"2 turns ok ({times[0]}s + {times[1]}s), conversation resumed in a new process"
    finally:
        _remove(store, name, prune=False)


def _quiet_runnable(name: str, cat: dict[str, Any]) -> bool:
    try:
        return resolve_agent(name, cat).runnable()
    except SystemExit:
        return False


def _probe(spec: AgentSpec, launch: tuple[list[str], dict[str, str], str]) -> str:
    argv0, env_extra, source = launch
    probe_dir = crew_home() / "probe"  # an empty, existing workspace for handshakes
    probe_dir.mkdir(parents=True, exist_ok=True)
    cwd = str(probe_dir)
    o = TurnOpts(cwd=cwd)
    if spec.protocol == "claude":
        out = run_text(argv0 + ["--version"], timeout=30, env=child_env(spec))
        if out.returncode != 0:
            raise CrewError(out.stderr.strip() or "claude --version failed")
        return f"{out.stdout.strip()} [{source}]"
    rpc = RpcProcess(argv0 + build_args(spec.args, o), cwd, child_env(spec, env_extra), None,
                     label=spec.name, jsonrpc=spec.protocol != "codex")
    try:
        rpc.start()
        if spec.protocol == "codex":
            init = rpc.request("initialize", {"clientInfo": CLIENT_INFO, "capabilities": {"experimentalApi": True}}, 60)
            rpc.notify("initialized")
            acct = rpc.request("account/read", {"refreshToken": False}, 30)
            a = acct.get("account") or {}
            who = a.get("type") or ("signed out — run `codex login`" if acct.get("requiresOpenaiAuth")
                                    else "custom model provider (no ChatGPT login needed)")
            return f"{init.get('userAgent', 'app-server').split(' ')[0]} · account: {who} [{source}]"
        init = rpc.request("initialize", {"protocolVersion": 1, "clientInfo": CLIENT_INFO,
                                          "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                                                 "terminal": False}},
                           float((spec.acp or {}).get("startup_timeout") or 60))
        caps = init.get("agentCapabilities") or {}
        sc = caps.get("sessionCapabilities") or {}
        info = init.get("agentInfo") or {}
        reopen = "resume" if "resume" in sc else ("load" if caps.get("loadSession") else "NO resume")
        return (f"{info.get('name') or spec.name} {info.get('version') or ''} · ACP v{init.get('protocolVersion')} · "
                f"{reopen} [{source}]")
    finally:
        rpc.close()


def cmd_new(args: argparse.Namespace) -> int:
    store = Store(args.board)
    cat = load_catalog()
    spec = resolve_agent(args.agent, cat)
    if not spec.resolve(args.source):
        if spec.registry_agent and args.install:
            print(f"[crew] installing {spec.registry_agent['id']} from the ACP Registry…", file=sys.stderr)
            install_agent(spec.registry_agent, log=lambda s: print(f"[crew]   {s}", file=sys.stderr))
        elif spec.registry_agent:
            die(f"{spec.name} is not installed. Run `crew.py install {args.agent}` "
                f"(or pass --install) — it fetches {spec.registry_agent['id']} {spec.registry_agent['version']} "
                "from the ACP Registry.")
        else:
            die(f"{spec.name} CLI not found. Install: {spec.install}")
    name = args.name or re.sub(r"[^A-Za-z0-9._-]+", "-", spec.name)[:64]
    if not valid_name(name):
        die(f"bad session name {name!r} (letters, digits, . _ -; not a reserved Windows name like con/nul)")
    if store.exists(name):
        if not args.replace:
            rec = store.load(name)
            die(f"session {name!r} already exists ({rec['agent']}, {rec.get('turns', 0)} turns). "
                f"Continue it with `send {name} ...`, pick another --name, or pass --replace.")
        if store.load(name).get("state") == "running":
            die(f"session {name!r} is running a turn; `cancel {name}` before replacing it", 3)
        _remove(store, name, prune=False)
    prompt = read_prompt(args)
    cwd = os.path.realpath(os.path.expanduser(args.cwd or os.getcwd()))
    if not os.path.isdir(cwd):
        die(f"--cwd {cwd} is not a directory")
    worktree = None
    if args.worktree:
        cwd, worktree = make_worktree(cwd, store.board, name)
    rec = {
        "name": name, "agent": args.agent if args.agent.lower().startswith("acp:") else spec.name,
        "cwd": cwd, "mode": args.mode, "model": args.model, "effort": args.effort,
        "role": args.role, "lead": lead_name(), "brief": not args.no_brief, "prefer": args.source,
        "timeout": args.timeout, "extra_args": args.arg or [], "worktree": worktree,
        "native_id": None, "turns": 0, "state": "idle", "pid": None,
        "created_at": now(), "board": store.board,
    }
    store.save(rec)
    return _dispatch(store, name, prompt, args)


def cmd_send(args: argparse.Namespace) -> int:
    store = Store(args.board)
    rec = store.load(args.name)
    if rec.get("state") == "running":
        die(f"session {args.name!r} is still running a turn (pid {rec.get('pid')}). "
            f"Use `wait {args.name}` first, or `cancel {args.name}`.", 3)
    prompt = read_prompt(args)
    changed = False
    for key in ("timeout", "model", "effort", "mode"):
        v = getattr(args, key, None)
        if v is not None and v != rec.get(key):
            rec[key] = v
            changed = True
    if changed:
        store.save(rec)
    return _dispatch(store, args.name, prompt, args)


def _dispatch(store: Store, name: str, prompt: str, args: argparse.Namespace) -> int:
    (store.dir(name) / "cancel").unlink(missing_ok=True)  # a stale flag would cancel this turn at once
    if args.detach:
        pid = launch_detached(store, name, prompt)
        rec = store.load(name)
        print(f"[crew] {name} ({rec['agent']}) working in background (pid {pid}). Collect with: crew.py wait {name}")
        return 0
    store.lock(name)
    try:
        turn = run_turn(store, name, prompt, echo=not args.quiet)
    finally:
        store.unlock(name)
    rec = store.load(name)
    print_turn(rec, turn, args.json, header=False)
    sys.stdout.flush()
    if not args.json and not args.quiet:
        print(f"[crew] {name} · turn {turn['n']} · {turn['duration_s']}s · follow up with: "
              f"crew.py send {name} \"...\"", file=sys.stderr)
    return 0 if turn["ok"] else 1


def cmd_worker(args: argparse.Namespace) -> int:
    store = Store(args.board)
    pend = Path(args.prompt_file)
    prompt = pend.read_text(encoding="utf-8")
    store.lock(args.name)
    try:
        turn = run_turn(store, args.name, prompt, echo=True)
        rec = store.load(args.name)
        rec["unread"] = turn["n"]  # `wait` with no names still collects it
        store.save(rec)
    finally:
        store.unlock(args.name)
        pend.unlink(missing_ok=True)
    return 0 if turn["ok"] else 1


def cmd_wait(args: argparse.Namespace) -> int:
    store = Store(args.board)
    if args.names:
        names = args.names
    else:  # everything in flight, plus background results nobody has read yet
        names = [n for n in store.names()
                 if (lambda r: r.get("state") == "running" or r.get("unread"))(store.load(n))]
    if not names:
        print("[crew] nothing is running and no unread results.", file=sys.stderr)
        return 0
    for n in names:
        store.load(n)
    deadline = time.monotonic() + args.timeout
    pending = list(names)
    rc = 0
    last_note = time.monotonic()
    while pending:
        for n in list(pending):
            rec = store.load(n)
            if rec.get("state") != "running":
                pending.remove(n)
                turns = store.turns(n)
                if turns:
                    print_turn(rec, turns[-1], args.json, header=not args.json)
                    sys.stdout.flush()
                    rc = rc or (0 if turns[-1].get("ok") else 1)
                mark_read(store, n)
                if args.any:
                    pending = []
                    break
        if not pending:
            break
        if time.monotonic() >= deadline:
            print(f"[crew] still running after {args.timeout:.0f}s: {', '.join(pending)} "
                  "(run `wait` again — they keep working — or `cancel <name>`)", file=sys.stderr)
            return 124
        if time.monotonic() - last_note >= 60:
            last_note = time.monotonic()
            print(f"[crew] waiting on: {', '.join(pending)}", file=sys.stderr, flush=True)
        time.sleep(1.0)
    return rc


def cmd_ls(args: argparse.Namespace) -> int:
    store = Store(args.board)
    names = store.names()
    if args.json:
        print(json.dumps([store.load(n) for n in names], ensure_ascii=False, indent=2))
        return 0
    if not names:
        print(f"[crew] no sessions on board {store.board!r}. Start one with `new <agent> \"task\"`.")
        return 0
    print(f"board: {store.board}")
    for n in names:
        rec = store.load(n)
        state = rec.get("state")
        if state == "running":
            state = f"running {int(now() - (rec.get('run_started_at') or now()))}s"
        elif rec.get("unread"):
            state = f"{state}*"  # finished in background, not read yet
        turns = store.turns(n)
        print(f"  {n:<14} {rec['agent']:<10} {state:<12} turns={rec.get('turns', 0):<3} mode={rec.get('mode'):<4} "
              f"{ago(rec.get('updated_at')):<8} id={rec.get('native_id') or '-'}")
        if turns:
            print(f"  {'':<14} last ask: {compact(turns[-1].get('prompt'), 90)}")
        if rec.get("worktree"):
            print(f"  {'':<14} worktree: {rec['worktree']['path']} ({rec['worktree']['branch']})")
    if any(store.load(n).get("unread") for n in names):
        print("  (* = finished in background, unread — `wait` or `show <name>` prints it)")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    store = Store(args.board)
    rec = store.load(args.name)
    if args.trace:
        p = store.trace_path(args.name)
        lines = p.read_text(encoding="utf-8").splitlines() if p.is_file() else []
        print("\n".join(lines[-args.lines:]))
        return 0
    turns = store.turns(args.name)
    if not turns:
        print(f"[crew] {args.name} has no turns yet.")
        return 0
    if args.history:
        for t in turns:
            print(f"── turn {t['n']} · {iso(t.get('started_at'))} · {'ok' if t.get('ok') else 'FAILED'} ──")
            print(f"> {t.get('prompt')}\n")
            print((t.get("answer") or t.get("error") or "").strip() + "\n")
        return 0
    sel = turns[-1] if args.turn is None else next((t for t in turns if t.get("n") == args.turn), None)
    if sel is None:
        die(f"{args.name} has no turn {args.turn}")
    print_turn(rec, sel, args.json, header=True, show_all=args.all)
    if sel is turns[-1]:
        mark_read(store, args.name)
    return 0


def mark_read(store: Store, name: str) -> None:
    rec = store.load(name)
    if rec.get("unread"):
        rec["unread"] = None
        store.save(rec)


def cmd_cancel(args: argparse.Namespace) -> int:
    store = Store(args.board)
    rec = store.load(args.name)
    pid = rec.get("pid")
    if rec.get("state") != "running" or not pid_alive(pid):
        print(f"[crew] {args.name} is not running.")
        return 0
    d = store.dir(args.name)
    # A flag file, not a signal: it means the same on Windows and POSIX. The
    # worker notices within a second, asks the agent to stop (session/cancel,
    # turn/interrupt), records the turn and exits.
    (d / "cancel").write_text(str(now()), encoding="utf-8")
    for _ in range(60):
        if not pid_alive(pid) or store.load(args.name).get("state") != "running":
            break
        time.sleep(0.5)
    if pid_alive(pid) and store.load(args.name).get("state") == "running":
        try:
            child = int((d / "child.pid").read_text().strip())
        except (OSError, ValueError):
            child = None
        kill_pid_tree(child)
        kill_pid_tree(pid)
    rec = store.load(args.name)
    if rec.get("state") == "running":
        rec.update(state="failed", pid=None, last_error="cancelled")
        store.save(rec)
    for f in ("turn.lock", "cancel"):
        (d / f).unlink(missing_ok=True)
    print(f"[crew] cancelled {args.name}. The conversation is kept; `send` continues it.")
    return 0


def _remove(store: Store, name: str, prune: bool) -> None:
    d = store.dir(name)
    rec = json.loads((d / "session.json").read_text(encoding="utf-8")) if (d / "session.json").is_file() else {}
    wt = rec.get("worktree")
    if wt and prune:
        run_text(["git", "-C", wt["repo"], "worktree", "remove", "--force", wt["path"]], timeout=120)
    rmtree(d)


def cmd_rm(args: argparse.Namespace) -> int:
    store = Store(args.board)
    names = store.names() if args.all else args.names
    if not names:
        die("give session names, or --all")
    for n in names:
        if not store.exists(n):
            print(f"[crew] no session {n!r}")
            continue
        rec = store.load(n)
        if rec.get("state") == "running" and not args.force:
            print(f"[crew] {n} is running; cancel it first or pass --force")
            continue
        _remove(store, n, prune=args.prune_worktree)
        wt = rec.get("worktree")
        extra = ""
        if wt:
            extra = (f" Worktree removed (branch {wt['branch']} kept)." if args.prune_worktree
                     else f" Worktree kept at {wt['path']} (branch {wt['branch']}); --prune-worktree removes it.")
        print(f"[crew] forgot {n} ({rec['agent']} {rec.get('native_id') or ''}). "
              f"The agent's own history is untouched.{extra}")
    return 0


def cmd_boards(args: argparse.Namespace) -> int:
    root = crew_home() / "boards"
    for b in sorted(p.name for p in root.iterdir()) if root.is_dir() else []:
        n = len(list((root / b).glob("*/session.json")))
        print(f"{'*' if b == args.board else ' '} {b}  ({n} sessions)")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="crew.py",
        description="Summon other coding agents as named sub-agent sessions and keep talking to them.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  crew.py agents                                   # who is available\n"
            "  crew.py new grok --name painter --role design -d \"Draw ...; save PNGs in ./assets\"\n"
            "  crew.py new agy --name researcher --role research --mode read -d \"Research ...\"\n"
            "  crew.py new codex --name writer --role writing -d \"Write the landing copy for ...\"\n"
            "  crew.py wait painter researcher writer            # block until all three answer\n"
            "  crew.py send writer \"Tighter, and use these numbers: ...\"\n"
            "  crew.py ls                                       # sessions on this board\n"
        ),
    )
    p.add_argument("--board", default=default_board(), help="session namespace (default: derived from cwd; env CREW_BOARD)")
    p.add_argument("--version", action="version", version=f"crew {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def turn_flags(sp: argparse.ArgumentParser, new: bool) -> None:
        sp.add_argument("prompt", nargs="?", help="the message ('-' reads stdin)")
        sp.add_argument("--file", "-f", action="append", help="append a file's contents to the message (repeatable)")
        sp.add_argument("--detach", "-d", action="store_true", help="run in background; collect with `wait`")
        sp.add_argument("--json", action="store_true", help="print the turn as JSON")
        sp.add_argument("--quiet", "-q", action="store_true", help="no progress trace on stderr")
        sp.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT if new else None,
                        help=f"seconds per turn (default {DEFAULT_TIMEOUT})")
        sp.add_argument("--model", "-m", default=None, help="model id for this agent")
        sp.add_argument("--effort", default=None, help="reasoning effort, where the agent supports it")
        sp.add_argument("--mode", choices=MODES, default="full" if new else None,
                        help="permissions: full (default) | edit | read")

    n = sub.add_parser("new", aliases=["spawn"], help="start a named session with an agent and run the first turn")
    n.add_argument("agent", help="catalog name (codex, claude, grok, agy, gemini, copilot, cursor, ...), "
                                 "any ACP Registry id, or acp:'<cmd>'")
    n.add_argument("--name", "-n", help="session name (default: the agent name)")
    n.add_argument("--cwd", "-C", help="working directory for the agent (default: current)")
    n.add_argument("--role", help=f"{' | '.join(ROLES)} — or free text; shapes the sub-agent's brief")
    n.add_argument("--worktree", action="store_true", help="give the agent its own git worktree (branch crew/<name>-…)")
    n.add_argument("--no-brief", action="store_true", help="send the prompt as-is, without the crew brief")
    n.add_argument("--replace", action="store_true", help="overwrite an existing session with this name")
    n.add_argument("--install", action="store_true", help="install a registry agent first if it is missing")
    n.add_argument("--source", choices=("auto", "local", "registry"), default="auto",
                   help="prefer the PATH binary (auto/local) or crew's registry install")
    n.add_argument("--arg", action="append", help="extra CLI arg for the agent binary (repeatable)")
    turn_flags(n, new=True)
    n.set_defaults(func=cmd_new)

    s = sub.add_parser("send", aliases=["tell"], help="continue a session with a follow-up message")
    s.add_argument("name")
    turn_flags(s, new=False)
    s.set_defaults(func=cmd_send)

    w = sub.add_parser("wait", help="block until background turns finish; print their answers")
    w.add_argument("names", nargs="*", help="sessions to wait on (default: all running)")
    w.add_argument("--timeout", type=float, default=3600)
    w.add_argument("--any", action="store_true", help="return as soon as one finishes")
    w.add_argument("--json", action="store_true")
    w.set_defaults(func=cmd_wait)

    ls = sub.add_parser("ls", aliases=["status", "list"], help="list sessions on this board")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=cmd_ls)

    sh = sub.add_parser("show", aliases=["last"], help="a session's latest answer (or history / trace)")
    sh.add_argument("name")
    sh.add_argument("--turn", type=int, help="a specific turn number")
    sh.add_argument("--all", action="store_true", help="every assistant message of the turn, not just the last")
    sh.add_argument("--history", action="store_true", help="the whole conversation, prompt by prompt")
    sh.add_argument("--trace", action="store_true", help="the progress trace (tool calls, timing)")
    sh.add_argument("--lines", type=int, default=80)
    sh.add_argument("--json", action="store_true")
    sh.set_defaults(func=cmd_show)

    c = sub.add_parser("cancel", help="stop a running turn (the conversation is kept)")
    c.add_argument("name")
    c.set_defaults(func=cmd_cancel)

    r = sub.add_parser("rm", aliases=["forget"], help="forget sessions (the agent's own history stays)")
    r.add_argument("names", nargs="*")
    r.add_argument("--all", action="store_true")
    r.add_argument("--force", action="store_true")
    r.add_argument("--prune-worktree", action="store_true", help="also remove the session's git worktree")
    r.set_defaults(func=cmd_rm)

    a = sub.add_parser("agents", help="list agents: catalog + ACP Registry, and which are ready")
    a.add_argument("--all", action="store_true", help="include every ACP Registry agent")
    a.add_argument("--refresh", action="store_true", help="re-fetch the ACP Registry now")
    a.add_argument("--json", action="store_true")
    a.set_defaults(func=cmd_agents)

    i = sub.add_parser("install", help="install agents from the ACP Registry (binary / npm / uv)")
    i.add_argument("agents", nargs="+")
    i.add_argument("--force", action="store_true", help="reinstall")
    i.add_argument("--refresh", action="store_true", help="re-fetch the registry first")
    i.set_defaults(func=cmd_install)

    ck = sub.add_parser("check", help="handshake with agents (no tokens spent); --live runs a real 2-turn test")
    ck.add_argument("agents", nargs="*")
    ck.add_argument("--live", action="store_true",
                    help="also hold a tiny two-turn conversation per agent (a few tokens) to prove resume works")
    ck.set_defaults(func=cmd_check)

    b = sub.add_parser("boards", help="list session boards")
    b.set_defaults(func=cmd_boards)

    wk = sub.add_parser("_worker", help=argparse.SUPPRESS)
    wk.add_argument("name")
    wk.add_argument("prompt_file")
    wk.set_defaults(func=cmd_worker)
    return p


def utf8_stdio() -> None:
    """Windows pipes default to the ANSI code page (GBK, cp1252…), which can't
    encode crew's status glyphs or arbitrary agent output."""
    for stream in (sys.stdout, sys.stderr):
        try:
            enc = (stream.encoding or "").lower().replace("-", "").replace("_", "")
            stream.reconfigure(encoding="utf-8" if enc != "utf8" else stream.encoding, errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def parse_args(parser: argparse.ArgumentParser, argv: list[str] | None) -> argparse.Namespace:
    """parse_args that tolerates positionals after options on every Python.

    Before 3.12, argparse binds an optional positional (`prompt`, nargs="?")
    as soon as it sees the first positional, so in `new codex -n x "task"` the
    task is left over as an unrecognized argument. Put leftovers where they go."""
    args, extras = parser.parse_known_args(argv)
    if not extras:
        return args
    stray = [e for e in extras if e.startswith("-") and e != "-"]
    if stray:
        parser.error(f"unrecognized arguments: {' '.join(stray)}")
    if hasattr(args, "prompt"):
        args.prompt = " ".join(([args.prompt] if args.prompt else []) + extras)
        return args
    for attr in ("names", "agents"):
        if isinstance(getattr(args, attr, None), list):
            getattr(args, attr).extend(extras)
            return args
    parser.error(f"unrecognized arguments: {' '.join(extras)}")
    raise AssertionError


def main(argv: list[str] | None = None) -> int:
    utf8_stdio()
    args = parse_args(build_parser(), argv)
    if getattr(args, "quiet", None) is None:
        args.quiet = False
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
