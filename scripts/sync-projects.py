#!/usr/bin/env python3
"""Generate docker-compose.override.yaml volume mounts from PROJECTS_DIR / PROJECTS in .env."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
OVERRIDE_FILE = ROOT / "docker-compose.override.yaml"
GIT_INCLUDES_FILE = ROOT / ".gitconfig.host-includes"
CONTAINER_HOME = "/home/node"
CONTAINER_GIT_INCLUDES = f"{CONTAINER_HOME}/.gitconfig.host-includes"
CONTAINER_GIT_INCLUDE_DIR = f"{CONTAINER_HOME}/.gitconfig.host.d"
# Container system paths that a host-path mount must never shadow
RESERVED_PREFIXES = (
    "/bin", "/boot", "/dev", "/etc", "/home/node", "/lib", "/lib64", "/ms-playwright",
    "/opt", "/proc", "/root", "/run", "/sbin", "/srv", "/sys", "/tmp", "/usr", "/var", "/workspace",
)


def host_mirror_target(host_path: str) -> str | None:
    """Return the absolute host path to also expose at the exact same path inside t3code."""
    p = Path(host_path)
    target = str((p if p.is_absolute() else ROOT / p).resolve())
    if target == "/" or any(target == r or target.startswith(r + "/") for r in RESERVED_PREFIXES):
        return None
    return target


def read_env_value(name: str, default: str = "") -> str:
    if name in os.environ:
        return os.environ[name]
    if not ENV_FILE.exists():
        return default
    for raw_line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key.strip() == name:
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            return val
    return default


def read_projects_value() -> str:
    return read_env_value("PROJECTS")


def projects_dir() -> str | None:
    """Host folder from PROJECTS_DIR, mounted as a whole at /workspace (None if unset)."""
    raw = read_env_value("PROJECTS_DIR").strip()
    if not raw:
        return None
    expanded = os.path.expanduser(raw)
    return expanded.rstrip("/") or "/"


def covered_by_projects_dir(host_path: str, container_path: str, base: str | None) -> bool:
    """True when PROJECTS_DIR already exposes this entry at the same /workspace path."""
    if not base:
        return False
    target = host_abs(host_path)
    return target.parent == host_abs(base) and container_path == f"/workspace/{target.name}"


def gitdir_pattern_to_regex(pattern: str, ignore_case: bool) -> re.Pattern[str]:
    """Approximate Git's wildmatch for includeIf gitdir patterns."""
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.IGNORECASE if ignore_case else 0)


def expand_gitdir_pattern(pattern: str, config_dir: Path) -> str:
    if pattern.startswith("~/"):
        pattern = os.path.expanduser(pattern)
    elif pattern.startswith("./"):
        pattern = str(config_dir / pattern[2:])
    elif not pattern.startswith("/"):
        pattern = "**/" + pattern
    if pattern.endswith("/"):
        pattern += "**"
    return pattern


def translate_gitdir(
    pattern: str, ignore_case: bool, config_dir: Path, mounts: list[tuple[str, str]]
) -> list[str]:
    """Map a host gitdir pattern onto the matching /workspace/<name> mounts."""
    expanded = expand_gitdir_pattern(pattern, config_dir)
    regex = gitdir_pattern_to_regex(expanded, ignore_case)
    norm = (lambda v: v.lower()) if ignore_case else (lambda v: v)
    result: list[str] = []
    for host_path, container_path in mounts:
        host_abs = str((ROOT / host_path).resolve()) if not os.path.isabs(host_path) else host_path
        prefix = host_abs.rstrip("/") + "/"
        if norm(expanded).startswith(norm(prefix)):
            # Pattern points inside a mounted project (e.g. a folder holding many repos)
            result.append(container_path + "/" + expanded[len(prefix):])
        elif regex.match(host_abs + "/.git"):
            result.append(container_path + "/")
    return result


def build_git_includes(mounts: list[tuple[str, str]]) -> tuple[str, list[tuple[str, str]]]:
    """Rewrite include/includeIf entries of the host Git config for the container.

    Returns (generated config text, extra (host file, container file) mounts).
    """
    gitconfig = Path(os.path.expanduser(read_env_value("HOST_GITCONFIG", "~/.gitconfig") or "~/.gitconfig"))
    if not gitconfig.is_file():
        return "", []
    try:
        proc = subprocess.run(
            ["git", "config", "--file", str(gitconfig), "-z", "--get-regexp", r"^include(if\..*)?\.path$"],
            capture_output=True, text=True, check=False,
        )
    except FileNotFoundError:
        print("⚠️  git not found on host; skipping includeIf translation", file=sys.stderr)
        return "", []

    config_dir = gitconfig.resolve().parent
    sections: list[str] = []
    file_mounts: list[tuple[str, str]] = []
    mounted: dict[str, str] = {}

    for item in proc.stdout.split("\0"):
        if "\n" not in item:
            continue
        key, value = item.split("\n", 1)
        include_path = Path(os.path.expanduser(value))
        if not include_path.is_absolute():
            include_path = config_dir / include_path
        if not include_path.is_file():
            print(f"⚠️  Git include file not found on host, skipped: {value}", file=sys.stderr)
            continue
        host_file = str(include_path.resolve())
        if host_file not in mounted:
            container_file = f"{CONTAINER_GIT_INCLUDE_DIR}/{len(mounted)}-{include_path.name}"
            mounted[host_file] = container_file
            file_mounts.append((host_file, container_file))
        container_file = mounted[host_file]

        if key == "include.path":
            sections.append(f"[include]\n\tpath = {container_file}\n")
            continue
        condition = key[len("includeif."):-len(".path")]
        m = re.match(r"^gitdir(/i)?:(.*)$", condition)
        if m:
            kind = "gitdir/i" if m.group(1) else "gitdir"
            targets = translate_gitdir(m.group(2), bool(m.group(1)), config_dir, mounts)
            if not targets:
                print(f"ℹ️  includeIf {condition!r} matches no mounted project", file=sys.stderr)
            conditions = [f"{kind}:{t}" for t in targets]
        else:
            # onbranch:, hasconfig:remote.*.url: … work the same inside the container
            conditions = [condition]
        for cond in conditions:
            escaped = cond.replace("\\", "\\\\").replace('"', '\\"')
            sections.append(f'[includeIf "{escaped}"]\n\tpath = {container_file}\n')

    if not sections:
        return "", []
    header = (
        "# Auto-generated by scripts/sync-projects.py from the host Git config — do not edit.\n"
        "# Host include/includeIf entries rewritten for container paths (/workspace/... and mirrored host paths).\n"
    )
    return header + "".join(sections), file_mounts


def parse_entry(entry: str) -> tuple[str, str]:
    """Parse '/host/path' or '/host/path:custom-name' into (host_path, container_path)."""
    has_alias = ":" in entry and not (
        len(entry) >= 2 and entry[1] == ":" and ":" not in entry[2:]
    )
    if has_alias:
        host_raw, alias = entry.rsplit(":", 1)
        host_raw = host_raw.strip()
        alias = alias.strip().strip("/")
    else:
        host_raw = entry.strip()
        alias = ""

    if not host_raw:
        raise ValueError(f"Empty host path in entry: {entry!r}")

    host_expanded = os.path.expanduser(host_raw)
    if host_expanded != "/":
        host_expanded = host_expanded.rstrip("/")

    if not alias:
        p = Path(host_expanded)
        alias = p.name if p.name not in ("", ".", "..") else p.resolve().name

    if not alias or ".." in Path(alias).parts:
        raise ValueError(f"Invalid target mount name {alias!r} in entry: {entry!r}")

    return host_expanded, f"/workspace/{alias}"


def write_env_value(name: str, value: str) -> None:
    """Rewrite a KEY= line in .env (appended if missing), keeping the rest intact."""
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    for i, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        if stripped.split("=", 1)[0].strip() == name:
            old = stripped.split("=", 1)[1].strip()
            quote = old[0] if len(old) >= 2 and old[0] == old[-1] and old[0] in ("'", '"') else ""
            lines[i] = f"{name}={quote}{value}{quote}"
            break
    else:
        lines.append(f"{name}={value}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_projects_value(entries: list[str]) -> None:
    """Rewrite the PROJECTS= line in .env (appended if missing), keeping the rest intact."""
    write_env_value("PROJECTS", ",".join(entries))


def current_entries() -> list[str]:
    return [item.strip() for item in read_projects_value().split(",") if item.strip()]


def host_abs(host_path: str) -> Path:
    p = Path(host_path)
    return (p if p.is_absolute() else ROOT / p).resolve()


def cmd_add(raw_entries: list[str]) -> int:
    if not ENV_FILE.exists():
        print("❌ .env not found — run `make setup` first", file=sys.stderr)
        return 1
    entries = current_entries()
    parsed = []
    for e in entries:
        try:
            parsed.append(parse_entry(e))
        except ValueError:
            continue
    added = 0
    for raw in raw_entries:
        for entry in (x.strip() for x in raw.split(",") if x.strip()):
            try:
                host_path, container_path = parse_entry(entry)
            except ValueError as exc:
                print(f"❌ {exc}", file=sys.stderr)
                return 1
            base = projects_dir()
            if base and (host_abs(host_path) == host_abs(base) or host_abs(base) in host_abs(host_path).parents):
                print(f"ℹ️  Already inside PROJECTS_DIR ({base}), visible under /workspace: {host_path}")
                continue
            if any(host_abs(h) == host_abs(host_path) for h, _ in parsed):
                print(f"ℹ️  Already in PROJECTS: {host_path}")
                continue
            clash = next((h for h, c in parsed if c == container_path), None)
            if clash:
                print(
                    f"❌ {container_path} is already used by {clash!r}. "
                    f"Use a custom name: {host_path}:other-name",
                    file=sys.stderr,
                )
                return 1
            target = host_abs(host_path)
            if not target.exists():
                target.mkdir(parents=True, exist_ok=True)
                print(f"📁 Created on host: {target}")
            elif not target.is_dir():
                print(f"❌ Not a directory: {target}", file=sys.stderr)
                return 1
            entries.append(entry)
            parsed.append((host_path, container_path))
            added += 1
            print(f"➕ {host_path} → {container_path}")
    if added:
        write_projects_value(entries)
    return 0


def cmd_remove(names: list[str]) -> int:
    entries = current_entries()
    wanted = [n.strip() for raw in names for n in raw.split(",") if n.strip()]
    keep, removed = [], []
    for entry in entries:
        try:
            host_path, container_path = parse_entry(entry)
        except ValueError:
            keep.append(entry)
            continue
        alias = container_path.rsplit("/", 1)[-1]
        def matches(w: str) -> bool:
            if w in (entry, alias, container_path):
                return True
            return "/" in w and host_abs(os.path.expanduser(w.rstrip("/"))) == host_abs(host_path)

        if any(matches(w) for w in wanted):
            removed.append(f"{host_path} → {container_path}")
        else:
            keep.append(entry)
    if not removed:
        print(f"❌ No matching project in PROJECTS: {', '.join(wanted)}", file=sys.stderr)
        return 1
    write_projects_value(keep)
    for r in removed:
        print(f"➖ {r}  (host folder left untouched)")
    return 0


def running_mounts(container: str = "t3code") -> dict[str, str] | None:
    """Return {container_path: host_path} for the running container, or None if not running."""
    try:
        proc = subprocess.run(
            ["docker", "inspect", "--format", "{{json .Mounts}}", container],
            capture_output=True, text=True, check=False,
        )
    except FileNotFoundError:
        return None
    if proc.returncode != 0:
        return None
    try:
        return {m["Destination"]: m.get("Source", "") for m in json.loads(proc.stdout or "[]")}
    except (ValueError, KeyError, TypeError):
        return None


def cmd_list() -> int:
    entries = current_entries()
    mounts = running_mounts()
    base = projects_dir()
    if base:
        if mounts is None:
            status = "container not running"
        elif "/workspace" in mounts:
            status = "✅ mounted"
        else:
            status = "⏳ pending (run make up)"
        if not host_abs(base).is_dir():
            status += ", ⚠️ missing on host"
        print(f"PROJECTS_DIR: {base} → /workspace  ({status})")
        if host_abs(base).is_dir():
            names = sorted(c.name for c in host_abs(base).iterdir() if c.is_dir() and not c.name.startswith("."))
            print(f"  {len(names)} folders: {', '.join(names)}")
        print()
    if not entries:
        print("PROJECTS is empty in .env")
    else:
        print(f"{'MOUNT':<34} {'HOST PATH':<50} STATUS")
        for entry in entries:
            try:
                host_path, container_path = parse_entry(entry)
            except ValueError as exc:
                print(f"❌ {exc}")
                continue
            if mounts is None:
                status = "container not running"
            elif container_path in mounts:
                status = "✅ mounted"
            else:
                status = "⏳ pending (run make up)"
            if not host_abs(host_path).exists():
                status += ", ⚠️ missing on host"
            print(f"{container_path:<34} {host_path:<50} {status}")
    if mounts:
        configured = set()
        for e in entries:
            try:
                configured.add(parse_entry(e)[1])
            except ValueError:
                pass
        stale = sorted(d for d in mounts if d.startswith("/workspace/") and d not in configured)
        for d in stale:
            print(f"{d:<34} {mounts[d]:<50} 🗑  still mounted, no longer in PROJECTS (run make up)")
    return 0


def main() -> int:
    raw = read_projects_value().strip()
    entries = [item.strip() for item in raw.split(",") if item.strip()]

    mounts: list[tuple[str, str]] = []
    seen_targets: dict[str, str] = {}

    base = projects_dir()
    if base:
        if not host_abs(base).is_dir():
            print(f"❌ PROJECTS_DIR is not a directory on the host: {base}", file=sys.stderr)
            return 1
        mounts.append((base, "/workspace"))
        seen_targets["/workspace"] = base

    for entry in entries:
        try:
            host_path, container_path = parse_entry(entry)
        except ValueError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1

        if covered_by_projects_dir(host_path, container_path, base):
            continue

        if container_path in seen_targets:
            print(
                f"❌ Duplicate workspace target {container_path} for "
                f"{seen_targets[container_path]!r} and {host_path!r}. "
                f"Specify a custom name with '/path:custom-name'.",
                file=sys.stderr,
            )
            return 1

        seen_targets[container_path] = host_path
        mounts.append((host_path, container_path))

        check_path = Path(host_path)
        if not check_path.is_absolute():
            check_path = ROOT / check_path
        if not check_path.exists():
            print(
                f"⚠️  Project path does not exist (Docker will create an empty dir): {host_path}",
                file=sys.stderr,
            )

    mirror_mounts: list[tuple[str, str]] = []
    for host_path, _ in mounts:
        target = host_mirror_target(host_path)
        if target and target not in seen_targets and not any(
            t == target or target.startswith(t.rstrip("/") + "/") for _, t in mirror_mounts
        ):
            mirror_mounts.append((host_path, target))

    git_includes, git_mounts = build_git_includes(mounts + mirror_mounts)
    if git_includes:
        GIT_INCLUDES_FILE.write_text(git_includes, encoding="utf-8")
        git_mounts = [(str(GIT_INCLUDES_FILE), CONTAINER_GIT_INCLUDES)] + git_mounts
    elif GIT_INCLUDES_FILE.exists():
        GIT_INCLUDES_FILE.unlink()

    if not mounts and not mirror_mounts and not git_mounts:
        if OVERRIDE_FILE.exists():
            OVERRIDE_FILE.unlink()
        return 0

    lines = [
        "# Auto-generated from .env — do not edit manually.",
        "# Regenerated automatically on `make up` / `make build` (or run `make sync-projects`).",
        "services:",
        "  t3code:",
        "    volumes:",
    ]
    for host_path, container_path in mounts:
        spec = f"{host_path}:{container_path}".replace("$", "$$")
        lines.append(f"      - {json.dumps(spec)}")
    if mirror_mounts:
        lines.append("      # Same projects at their exact host paths")
    for host_path, container_path in mirror_mounts:
        spec = f"{host_path}:{container_path}".replace("$", "$$")
        lines.append(f"      - {json.dumps(spec)}")
    for host_path, container_path in git_mounts:
        spec = f"{host_path}:{container_path}:ro".replace("$", "$$")
        lines.append(f"      - {json.dumps(spec)}")

    OVERRIDE_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] == "sync":
        raise SystemExit(main())
    if args[0] == "add" and args[1:]:
        raise SystemExit(cmd_add(args[1:]))
    if args[0] == "remove" and args[1:]:
        raise SystemExit(cmd_remove(args[1:]))
    if args[0] == "list":
        raise SystemExit(cmd_list())
    print(
        "usage: sync-projects.py [sync | add PATH[:name]... | remove PATH|name... | list]",
        file=sys.stderr,
    )
    raise SystemExit(2)
