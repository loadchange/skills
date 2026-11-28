#!/usr/bin/env python3
"""Keep crew's catalog in step with t3code.

crew's agent knowledge is distilled from t3code (github.com/pingdotgg/t3code):
its built-in provider drivers, the ACP Registry it installs agents from, and
the per-agent quirks it learned in production. This script reads a local t3code
checkout, compares the parts crew depends on against ../catalog.json, and
reports what changed upstream — new drivers, new registry quirks, changed
launch args or env scrubbing — with the files to read when porting.

  python3 sync_t3code.py                    # report only
  python3 sync_t3code.py --write            # also apply the mechanical updates
  python3 sync_t3code.py --repo ~/src/t3code --pull

Mechanical updates (--write): commit stamp, driver list, registry URL,
registry quirk ids, Claude env scrub list, Codex launch args. Anything that
needs judgement (a new driver, a new quirk) is printed as a TODO with
pointers; port it into catalog.json (data) or crew.py (behaviour).

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

SKILL_ROOT = Path(__file__).resolve().parent.parent
CATALOG = SKILL_ROOT / "catalog.json"

# Files crew's catalog is derived from (relative to the t3code root).
ANCHORS = {
    "drivers": "apps/server/src/provider/builtInDrivers.ts",
    "registry": "packages/provider-acp-registry/src/server/AcpRegistrySupport.ts",
    "registry_adapter": "packages/provider-acp-registry/src/server/adapter.ts",
    "claude_home": "apps/server/src/provider/Drivers/ClaudeHome.ts",
    "codex_args": "apps/server/src/provider/codexLaunchArgs.ts",
    "agy_support": "apps/server/src/provider/acp/AntigravityAcpSupport.ts",
    "acp_runtime": "packages/provider-acp/src/server/AcpSessionRuntime.ts",
    "orchestrator": "packages/contracts/src/orchestratorMcp.ts",
}
WATCH_PATHS = ["apps/server/src/provider", "packages/provider-acp", "packages/provider-acp-registry",
               "packages/provider-core", "packages/provider-grok", "packages/provider-kiro", "packages/provider-fx",
               "packages/provider-cursor", "packages/provider-opencode", "packages/provider-pi",
               "packages/provider-muse", "packages/effect-acp", "packages/effect-codex-app-server",
               "apps/server/src/orchestration-v2/Adapters",
               # noise: attachment text extraction, usage readers, tests
               ":(exclude,glob)**/*.test.ts", ":(exclude,glob)**/testing/**", ":(exclude,glob)**/*ocumentText*",
               ":(exclude,glob)**/userInputAttachments*", ":(exclude,glob)**/*[uU]sage*"]


def die(msg: str) -> None:
    print(f"sync_t3code: error: {msg}", file=sys.stderr)
    raise SystemExit(2)


def read(repo: Path, rel: str) -> str:
    p = repo / rel
    if not p.is_file():
        return ""
    return p.read_text(encoding="utf-8", errors="replace")


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                         encoding="utf-8", errors="replace")
    return out.stdout.strip() if out.returncode == 0 else ""


def line_of(text: str, needle: str) -> int | None:
    i = text.find(needle)
    return text.count("\n", 0, i) + 1 if i >= 0 else None


# --------------------------------------------------------------------------- #
# Extraction — small, anchored regexes; a miss is reported, never guessed
# --------------------------------------------------------------------------- #


def extract(repo: Path) -> dict[str, Any]:
    x: dict[str, Any] = {"misses": []}
    x["commit"] = git(repo, "rev-parse", "HEAD")
    x["commit_date"] = git(repo, "log", "-1", "--format=%cI")

    src = read(repo, ANCHORS["drivers"])
    m = re.search(r"BUILT_IN_DRIVERS\b[^=]*=\s*\[(.*?)\];", src, re.S)
    if m:
        classes = re.findall(r"\b([A-Z][A-Za-z0-9]*)Driver\b", m.group(1))
        x["built_in_drivers"] = [c[0].lower() + c[1:] for c in classes]
        imports = dict(re.findall(r"import\s*\{\s*([A-Za-z0-9]+)Driver\b[^}]*\}\s*from\s*\"([^\"]+)\"", src))
        x["driver_sources"] = {c[0].lower() + c[1:]: _import_path(imports.get(c, "")) for c in classes}
    else:
        x["misses"].append(f"BUILT_IN_DRIVERS array in {ANCHORS['drivers']}")

    # Default binary per provider package: makeBinaryPathSetting("kiro-cli")
    bins = {}
    for settings in sorted((repo / "packages").glob("provider-*/src/settings.ts")):
        mm = re.search(r"makeBinaryPathSetting\(\s*\"([^\"]+)\"", settings.read_text(encoding="utf-8", errors="replace"))
        if mm:
            bins[settings.parts[-3].removeprefix("provider-")] = mm.group(1)
    x["default_bins"] = bins

    # Launch args of ACP-based built-in providers (hints; args need judgement).
    hints = {}
    for sup in sorted((repo / "packages").glob("provider-*/src/server/acpSupport.ts")):
        text = sup.read_text(encoding="utf-8", errors="replace")
        arrays = re.findall(r"\[\s*((?:\"[^\"]*\"\s*,?\s*)+)\]", text)
        launch = [json.loads("[" + a.rstrip().rstrip(",") + "]") for a in arrays
                  if re.search(r"\"(acp|stdio|agent)\"", a)]
        if launch:
            hints[sup.parts[-4].removeprefix("provider-")] = launch
    x["acp_launch_hints"] = hints

    reg = read(repo, ANCHORS["registry"])
    mm = re.search(r"ACP_REGISTRY_URL\s*=\s*\"([^\"]+)\"", reg)
    x["registry_url"] = mm.group(1) if mm else None
    if not mm:
        x["misses"].append(f"ACP_REGISTRY_URL in {ANCHORS['registry']}")

    ad = read(repo, ANCHORS["registry_adapter"])
    x["registry_quirk_ids"] = sorted(set(re.findall(r"registryAgentId\s*===\s*\"([a-z0-9._-]+)\"", ad)))
    x["registry_quirk_modules"] = sorted(p.name for p in (repo / "packages/provider-acp-registry/src/server").glob("*Acp.ts"))
    # Local-binary detection regexes in the same file (e.g. /^(?:agy|antigravity).../)
    x["registry_local_bins"] = sorted(set(re.findall(r"/\^\(\?:?([a-z0-9|.\-]+)\)", ad)))

    ch = read(repo, ANCHORS["claude_home"])
    mm = re.search(r"CLAUDE_HOST_SESSION_VARIABLES\s*=\s*\[(.*?)\]", ch, re.S)
    if mm:
        x["claude_env_scrub"] = re.findall(r"\"([A-Z0-9_]+)\"", mm.group(1))
    else:
        x["misses"].append(f"CLAUDE_HOST_SESSION_VARIABLES in {ANCHORS['claude_home']}")

    ca = read(repo, ANCHORS["codex_args"])
    mm = re.search(r"return\s*\[\s*\"app-server\"(.*?)\]", ca, re.S)
    if mm:
        x["codex_launch_args"] = ["app-server"] + re.findall(r"\"([^\"]+)\"", mm.group(1))
    else:
        x["misses"].append(f"app-server launch args in {ANCHORS['codex_args']}")

    agy = read(repo, ANCHORS["agy_support"])
    x["agy_flags"] = sorted(set(re.findall(r"\b(resumeMethod|authenticateEagerly|wakeOnDetachedRequest|"
                                            r"replyEndsWithUsageUpdate)\b", agy + ad)))

    orch = read(repo, ANCHORS["orchestrator"])
    mm = re.search(r"OrchestratorMcpTaskRole\s*=\s*Schema\.Literals\(\[(.*?)\]", orch, re.S)
    x["task_roles"] = re.findall(r"\"([a-z_-]+)\"", mm.group(1)) if mm else []
    return x


def _import_path(spec: str) -> str:
    if spec.startswith("@t3tools/"):
        pkg = spec.split("/")[1]
        return f"packages/{pkg}/src/server/driver.ts"
    if spec.startswith("./"):
        return "apps/server/src/provider/" + spec[2:]
    return spec


def fetch_registry(url: str) -> list[dict[str, Any]]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "crew-sync"}), timeout=30) as r:
            return json.loads(r.read()).get("agents") or []
    except Exception as e:
        print(f"  (registry fetch failed: {e})")
        return []


# --------------------------------------------------------------------------- #
# Compare + report
# --------------------------------------------------------------------------- #


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=os.environ.get("T3CODE_REPO") or str(Path.home() / "code" / "t3code"),
                    help="local t3code checkout (default: $T3CODE_REPO or ~/code/t3code)")
    ap.add_argument("--pull", action="store_true", help="git pull --ff-only the checkout first")
    ap.add_argument("--write", action="store_true", help="apply mechanical updates to catalog.json")
    ap.add_argument("--no-registry", action="store_true", help="skip fetching the live ACP Registry")
    ap.add_argument("--json", action="store_true", help="print extracted facts as JSON and exit")
    ap.add_argument("--catalog", default=str(CATALOG), help=argparse.SUPPRESS)
    args = ap.parse_args()
    catalog_path = Path(args.catalog)
    for stream in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    repo = Path(args.repo).expanduser()
    if not (repo / ANCHORS["drivers"]).is_file():
        die(f"{repo} does not look like a t3code checkout (missing {ANCHORS['drivers']}). "
            "Clone it: git clone https://github.com/pingdotgg/t3code")
    if args.pull:
        print(git(repo, "pull", "--ff-only") or "(pull: nothing or failed)")

    x = extract(repo)
    if args.json:
        print(json.dumps(x, indent=2))
        return 0
    cat = json.loads(catalog_path.read_text(encoding="utf-8"))
    t3 = cat.setdefault("t3code", {})
    agents = cat.get("agents") or {}
    todo: list[str] = []
    changes: list[str] = []

    old = t3.get("commit", "")
    print(f"t3code {repo}  {x['commit'][:10]} ({x['commit_date']})   catalog synced at {old[:10] or 'never'}")
    if old and old != x["commit"]:
        log = git(repo, "log", "--oneline", "--no-merges", f"{old}..{x['commit']}", "--", *WATCH_PATHS)
        lines = [l for l in log.splitlines() if l.strip()]
        print(f"\n{len(lines)} upstream commit(s) touched the agent layer since last sync:")
        for l in lines[:40]:
            print(f"  {l}")
        if len(lines) > 40:
            print(f"  … {len(lines) - 40} more: git -C {repo} log --oneline {old[:10]}..HEAD -- <paths>")

    # 1. drivers
    known_drivers = {e.get("t3code_driver", "").lower() for e in agents.values() if e.get("t3code_driver")} | {"acpregistry"}
    for d in x.get("built_in_drivers", []):
        if d.lower() not in known_drivers:
            todo.append(f"NEW built-in driver `{d}` — read {x['driver_sources'].get(d, '?')}; add a catalog entry "
                        f"(protocol, bins, args, quirks). Default binary: {x['default_bins'].get(d.lower(), '?')}")
    removed = sorted({d.lower() for d in t3.get("built_in_drivers") or []} - {d.lower() for d in x.get("built_in_drivers") or []})
    for d in removed:
        todo.append(f"driver `{d}` is gone from builtInDrivers.ts — check whether its catalog entry still works")
    if x.get("built_in_drivers") and [d.lower() for d in x["built_in_drivers"]] != [d.lower() for d in t3.get("built_in_drivers") or []]:
        changes.append("built_in_drivers")

    # 2. default binaries vs catalog bins
    for name, e in agents.items():
        drv = (e.get("t3code_driver") or "").lower()
        b = x["default_bins"].get(drv)
        if b and e.get("bins") and b not in e["bins"]:
            todo.append(f"`{name}`: t3code's default binary is now `{b}` (catalog has {e['bins']})")

    # 3. ACP launch hints for native ACP entries
    for drv, arrays in x["acp_launch_hints"].items():
        entry = next((e for e in agents.values() if (e.get("t3code_driver") or "").lower() == drv), None)
        if not entry or "args" not in entry:
            continue
        mine = [a for a in entry["args"] if isinstance(a, str) and a != "{extra}"]
        if not any(set(mine) >= set(arr) or set(arr) >= set(mine) for arr in arrays):
            todo.append(f"`{drv}` launch args in t3code: {arrays} — catalog has {mine}. "
                        f"See packages/provider-{drv}/src/server/acpSupport.ts")

    # 4. registry URL
    if x.get("registry_url") and x["registry_url"] != t3.get("registry_url"):
        changes.append(f"registry_url → {x['registry_url']}")

    # 5. registry quirks
    over = cat.get("registry_overrides") or {}
    for rid in x["registry_quirk_ids"]:
        if rid not in over:
            todo.append(f"NEW registry quirk for `{rid}` — read {ANCHORS['registry_adapter']} "
                        f"(line {line_of(read(repo, ANCHORS['registry_adapter']), rid) or '?'}) and the matching *Acp.ts; "
                        f"add registry_overrides[{rid!r}] (env / acp / notes)")
    if x["registry_quirk_ids"] != t3.get("registry_quirk_ids"):
        changes.append("registry_quirk_ids")

    # 6. Claude env scrub
    scrub = x.get("claude_env_scrub")
    if scrub and scrub != t3.get("claude_env_scrub"):
        changes.append(f"claude_env_scrub (+{sorted(set(scrub) - set(t3.get('claude_env_scrub') or []))} "
                       f"-{sorted(set(t3.get('claude_env_scrub') or []) - set(scrub))})")

    # 7. Codex launch args
    cargs = x.get("codex_launch_args")
    if cargs and cargs != t3.get("codex_launch_args"):
        changes.append(f"codex_launch_args → {cargs}")

    # 8. agy flavor sanity
    for flag in ("wakeOnDetachedRequest", "replyEndsWithUsageUpdate"):
        if flag not in x["agy_flags"]:
            todo.append(f"Antigravity flag `{flag}` no longer appears — re-check crew's agy linger logic "
                        f"against {ANCHORS['agy_support']} and orchestration-v2/Adapters/AntigravityAdapterV2.ts")

    # 9. roles
    if x["task_roles"]:
        sys.path.insert(0, str(Path(__file__).parent))
        try:
            from crew import ROLES  # type: ignore
            for role in x["task_roles"]:
                if role not in ROLES:
                    todo.append(f"t3code delegate_task role `{role}` is not in crew.ROLES")
        except Exception:
            pass

    # 10. live registry coverage
    if not args.no_registry and x.get("registry_url"):
        reg = fetch_registry(x["registry_url"])
        if reg:
            aliased = {e.get("registry") for e in agents.values() if e.get("registry")}
            unaliased = sorted(a["id"] for a in reg if a.get("id") not in aliased)
            print(f"\nACP Registry: {len(reg)} agents; {len(reg) - len(unaliased)} have catalog aliases. "
                  f"The rest work by id: {', '.join(unaliased)}")

    for miss in x["misses"]:
        todo.append(f"could not find {miss} — the anchor moved; update ANCHORS/regex in sync_t3code.py")

    print("\nMechanical updates:" if changes else "\nMechanical updates: none")
    for c in changes:
        print(f"  • {c}")
    print("\nNeeds porting (judgement):" if todo else "\nNeeds porting: nothing — catalog matches t3code.")
    for t in todo:
        print(f"  • {t}")

    if args.write:
        t3.update(commit=x["commit"], commit_date=x["commit_date"], synced_at=time.strftime("%Y-%m-%d"),
                  repo="https://github.com/pingdotgg/t3code")
        if x.get("built_in_drivers"):
            t3["built_in_drivers"] = x["built_in_drivers"]
        if x.get("registry_url"):
            t3["registry_url"] = x["registry_url"]
        t3["registry_quirk_ids"] = x["registry_quirk_ids"]
        if scrub:
            t3["claude_env_scrub"] = scrub
            claude = agents.get("claude")
            if claude:
                extra = [v for v in claude.get("env_drop") or [] if v not in (t3.get("claude_env_scrub") or [])
                         and v in ("ELECTRON_RUN_AS_NODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")]
                claude["env_drop"] = list(dict.fromkeys(scrub + extra + ["ELECTRON_RUN_AS_NODE",
                                                                          "CLAUDE_CODE_ENTRYPOINT",
                                                                          "CLAUDE_CODE_SSE_PORT"]))
        if cargs:
            t3["codex_launch_args"] = cargs
            codex = agents.get("codex")
            if codex:
                codex["args"] = cargs + ["{extra}"]
        tmp = catalog_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cat, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, catalog_path)
        print(f"\nwrote {catalog_path} (stamp {x['commit'][:10]})")
    elif changes:
        print("\nRe-run with --write to apply the mechanical updates.")
    return 1 if todo else 0


if __name__ == "__main__":
    sys.exit(main())
