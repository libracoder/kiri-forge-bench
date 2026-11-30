#!/usr/bin/env python3
"""
Kiri Forge vs BuildKit (`buildctl`) vs Docker Buildx Benchmark

Modes:
  1. Run the curated 10-Dockerfile modern mainstream benchmark suite:
       python3 bench.py

  2. Benchmark ANY local Dockerfile / project directory (non-destructive):
       python3 bench.py --context /path/to/my-app
       python3 bench.py --context /path/to/my-app -f docker/Dockerfile --build-arg ENV=prod

  3. Benchmark ANY GitHub repository or Git URL:
       python3 bench.py --repo nginx-proxy/nginx-proxy -f Dockerfile.debian
       python3 bench.py --repo SeleniumHQ/docker-selenium --subdir Distributor

Engines:
  - `--engine standalone` (auto-selected on Linux when `kiri-forge` is available):
      Runs `kiri-forge build --standalone` directly on Linux namespaces/overlayfs with zero daemon.
  - `--engine kiri` (auto-selected on macOS/Windows or when `--engine kiri` is passed):
      Runs `kiri build --builder forge` against Kiri (`0.3.0+`).
  - Baselines (auto-detected via `--with-buildctl` and `--with-buildx`):
      Compares against standalone `buildctl build` (`buildkitd`) and/or `docker buildx build --load`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import math
import os
import platform
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

KIRI_VERSION_DEFAULT = "kiri 0.3.0"
KIRI_SOCK_DEFAULT = "/run/kiri/docker.sock"

# 10 popular modern mainstream Dockerfiles at pinned commits:
# (name, category, repo_slug, pinned_sha, subdir, dockerfile_rel, extra_args, incr_edit_rel, incr_snippet)
SUITE: list[tuple[str, str, str, str, str, str, list[str], str | None, str]] = [
    (
        "nginx-proxy",
        "Proxy / Ingress",
        "nginx-proxy/nginx-proxy",
        "ba03d10686db48da18cf5cddd4a9794499ce016e",
        ".",
        "Dockerfile.debian",
        [],
        "nginx.tmpl",
        "\n# kiri-bench-incr\n",
    ),
    (
        "Harbor PostgreSQL",
        "Container Registry / DB",
        "goharbor/harbor",
        "3cc8b5c161d34de16b27c17d1b2fc4bc5a7a046f",
        ".",
        "make/photon/db/Dockerfile",
        ["--build-arg", "harbor_base_namespace=goharbor", "--build-arg", "harbor_base_image_version=v2.12.2"],
        "make/photon/db/initdb.sh",
        "\n# kiri-bench-incr\n",
    ),
    (
        "Grafana",
        "Observability",
        "grafana/grafana",
        "ec2981390a5e11c3fd10f34abc3f59feb01157bb",
        "packaging/docker/custom",
        "Dockerfile",
        [],
        None,
        "",
    ),
    (
        "Selenium Grid",
        "QA / Automation",
        "SeleniumHQ/docker-selenium",
        "f7a000a54be4652b890381cf26876e9e202af81e",
        "Distributor",
        "Dockerfile",
        [],
        "selenium-grid-distributor.conf",
        "\n# kiri-bench-incr\n",
    ),
    (
        "OpenTelemetry",
        "Cloud-Native",
        "open-telemetry/opentelemetry-demo",
        "10b10b78725e2a7634b425573b1ffc06ae0d3bd2",
        ".",
        "src/image-provider/Dockerfile",
        [],
        "src/image-provider/nginx.conf.template",
        "\n# kiri-bench-incr\n",
    ),
    (
        "Apache Airflow 3.0",
        "Workflow / Data",
        "apache/airflow",
        "40cb51d135094c6eca7c69e75fb192f9d1113bde",
        "docker-stack-docs/docker-examples/extending/embedding-dags",
        "Dockerfile",
        [],
        "test_dag.py",
        "\n# kiri-bench-incr\n",
    ),
    (
        "Confluent Platform",
        "Event Streaming",
        "confluentinc/cp-all-in-one",
        "44981869bc5b4fca7b1f852bba99c3d908485e81",
        ".",
        "Dockerfile",
        [],
        "entrypoint.sh",
        "\n# kiri-bench-incr\n",
    ),
    (
        "Prometheus (Debezium)",
        "Metrics / CDC",
        "debezium/debezium-examples",
        "d644806d431326972feb01baf22ae28ea66851e9",
        "db-activity-monitoring/debezium-prometheus",
        "Dockerfile",
        ["--build-arg", "PROMETHEUS_VERSION=v3.2.1"],
        None,
        "",
    ),
    (
        "Elastic Stack (ELK)",
        "Search / Logging",
        "deviantony/docker-elk",
        "ae21fbe976c1392505befc0b47ae128d1a1436fb",
        "extensions/curator",
        "Dockerfile",
        [],
        None,
        "",
    ),
    (
        "NGINX (Awesome Compose)",
        "Web / Proxy",
        "docker/awesome-compose",
        "503c0dcef31b07fb77b2d4c5556bfafdf86f4f1a",
        "nginx-nodejs-redis/nginx",
        "Dockerfile",
        [],
        "nginx.conf",
        "\n# kiri-bench-incr\n",
    ),
]


def log(msg: str) -> None:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def run_cmd(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: int = 360,
    check: bool = True,
) -> tuple[float, subprocess.CompletedProcess[str]]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        env=env,
        cwd=str(cwd) if cwd else None,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
    )
    elapsed = time.perf_counter() - t0
    if check and proc.returncode != 0:
        tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-1200:]
        raise RuntimeError(f"Command failed (rc={proc.returncode}, {elapsed:.2f}s): {' '.join(cmd)}\n{tail}")
    return elapsed, proc


def query_kiri_build_path(tag: str) -> str | None:
    sock_path = os.environ.get("KIRI_SOCKET", KIRI_SOCK_DEFAULT)
    if not os.path.exists(sock_path):
        return None
    req = f"GET /kiri/build-path?image={tag} HTTP/1.1\r\nHost: kiri\r\nConnection: close\r\n\r\n".encode("utf-8")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5.0)
            s.connect(sock_path)
            s.sendall(req)
            chunks: list[bytes] = []
            while True:
                data = s.recv(65536)
                if not data:
                    break
                chunks.append(data)
        raw = b"".join(chunks).decode("utf-8", errors="replace")
        head, _, body = raw.partition("\r\n\r\n")
        parts = head.splitlines()[0].split() if head else []
        if len(parts) >= 2 and parts[1] == "200":
            return body.strip()
    except Exception:
        pass
    return None


def join_logical_lines(dockerfile_text: str) -> list[str]:
    logical: list[str] = []
    buf = ""
    for raw in dockerfile_text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if s.endswith("\\"):
            buf += s[:-1] + " "
        else:
            buf += s
            logical.append(buf.strip())
            buf = ""
    if buf.strip():
        logical.append(buf.strip())
    return logical


def load_dockerignore(ctx_dir: Path) -> list[str]:
    di = ctx_dir / ".dockerignore"
    if not di.is_file():
        return []
    pats: list[str] = []
    for raw in di.read_text(encoding="utf-8", errors="replace").splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or s.startswith("!"):
            continue
        pats.append(s.lstrip("/"))
    return pats


def is_ignored(rel_posix: str, patterns: list[str]) -> bool:
    parts = rel_posix.split("/")
    for pat in patterns:
        p = pat.rstrip("/")
        if fnmatch.fnmatch(rel_posix, p) or fnmatch.fnmatch(parts[-1], p) or p in parts:
            return True
    return False


def pick_incremental_edit(
    ctx_dir: Path,
    df_rel: str,
    dockerfile_text: str,
    explicit_edit: str | None = None,
) -> tuple[str, str] | None:
    if explicit_edit:
        target = ctx_dir / explicit_edit
        if not target.is_file():
            raise RuntimeError(f"--edit-file not found in context: {explicit_edit}")
        return explicit_edit, "\n# kiri-bench-incr\n"

    specific_prefixes: list[str] = []
    copies_dot = False
    for line in join_logical_lines(dockerfile_text):
        m = re.match(r"^(?:COPY|ADD)\s+(.*)$", line, re.I)
        if not m:
            continue
        rest = m.group(1)
        if "--from=" in rest.lower():
            continue
        toks = [t for t in rest.split() if not t.startswith("--")]
        if len(toks) < 2:
            continue
        for src in toks[:-1]:
            if src.startswith(("http://", "https://")):
                continue
            s_clean = src.strip().strip("\"'").lstrip("./")
            if src in (".", "./") or s_clean == "":
                copies_dot = True
            else:
                specific_prefixes.append(s_clean.rstrip("/"))

    if not copies_dot and not specific_prefixes:
        return None

    patterns = load_dockerignore(ctx_dir)
    skip_names = {
        os.path.basename(df_rel),
        "Dockerfile",
        "go.mod",
        "go.sum",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lock",
        "Cargo.toml",
        "Cargo.lock",
        "requirements.txt",
        "pyproject.toml",
    }

    def matches_copied_prefix(rel_posix: str) -> bool:
        if copies_dot:
            return True
        for pref in specific_prefixes:
            if rel_posix == pref or rel_posix.startswith(pref + "/") or fnmatch.fnmatch(rel_posix, pref):
                return True
        return False

    cands: list[Path] = []
    for p in sorted(ctx_dir.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(ctx_dir).as_posix()
        if "/.git/" in f"/{rel}/" or rel.startswith(".") or rel == df_rel or p.name in skip_names or p.name.lower().endswith("dockerfile"):
            continue
        if any(seg in rel.lower() for seg in ("test/", "tests/", "docs/", ".github/")):
            continue
        if is_ignored(rel, patterns) or not matches_copied_prefix(rel):
            continue
        cands.append(p)

    ext_map: list[tuple[tuple[str, ...], str]] = [
        ((".sh", ".envsh", ".conf", ".tmpl", ".template", ".py", ".rb", ".yaml", ".yml", ".rego"), "\n# kiri-bench-incr\n"),
        ((".sql",), "\n-- kiri-bench-incr\n"),
        ((".go", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".c", ".h", ".rs"), "\n// kiri-bench-incr\n"),
        ((".css", ".scss"), "\n/* kiri-bench-incr */\n"),
        ((".html",), "\n<!-- kiri-bench-incr -->\n"),
    ]
    for exts, snip in ext_map:
        matched = [p for p in cands if p.suffix in exts]
        if matched:
            matched.sort(key=lambda x: (len(x.relative_to(ctx_dir).parts), len(x.name)))
            return matched[0].relative_to(ctx_dir).as_posix(), snip

    if cands:
        cands.sort(key=lambda x: (len(x.relative_to(ctx_dir).parts), len(x.name)))
        return cands[0].relative_to(ctx_dir).as_posix(), "\n"
    return None


def bk_opts_from_extra(extra: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(extra):
        if extra[i] == "--build-arg" and i + 1 < len(extra):
            out.extend(["--opt", f"build-arg:{extra[i + 1]}"])
            i += 2
        elif extra[i].startswith("--build-arg="):
            out.extend(["--opt", f"build-arg:{extra[i].split('=', 1)[1]}"])
            i += 1
        else:
            raise ValueError(f"Unsupported extra arg for buildctl: {extra[i]}")
    return out


def apply_edit(ctx_dir: Path, rel_file: str, snippet: str, iteration: int) -> None:
    target = ctx_dir / rel_file
    st = target.stat()
    with target.open("a", encoding="utf-8") as fh:
        fh.write(f"{snippet.rstrip()}-{iteration}\n")
    os.utime(target, (st.st_atime + 10 + iteration, st.st_mtime + 10 + iteration))


def clone_at_ref(
    repo_spec: str,
    pinned_ref: str,
    dest: Path,
    *,
    subdir: str = ".",
    df_rel: str = "Dockerfile",
) -> str:
    url = repo_spec if "://" in repo_spec or repo_spec.endswith(".git") else f"https://github.com/{repo_spec}.git"
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    run_cmd(["git", "init", "-q"], cwd=dest, env=env, timeout=30)
    run_cmd(["git", "remote", "add", "origin", url], cwd=dest, env=env, timeout=30)

    sparse_target: str | None = None
    if subdir != ".":
        sparse_target = subdir
    elif "/" in df_rel:
        sparse_target = str(Path(df_rel).parent.as_posix())

    fetch_args = ["git", "fetch", "-q", "--depth", "1"]
    if sparse_target:
        fetch_args.append("--filter=blob:none")
        run_cmd(["git", "sparse-checkout", "init", "--cone"], cwd=dest, env=env, timeout=30)
        run_cmd(["git", "sparse-checkout", "set", sparse_target], cwd=dest, env=env, timeout=30)

    target_ref = pinned_ref if pinned_ref and pinned_ref != "HEAD" else "HEAD"
    run_cmd([*fetch_args, "origin", target_ref], cwd=dest, env=env, timeout=180)
    run_cmd(["git", "checkout", "-q", "FETCH_HEAD"], cwd=dest, env=env, timeout=60)
    _, rev = run_cmd(["git", "rev-parse", "HEAD"], cwd=dest, env=env, timeout=15)
    return rev.stdout.strip()


def resolve_forge_engine(
    requested: str,
    kf_bin_arg: str,
    kiri_bin_arg: str,
) -> tuple[str, str]:
    """Return ('standalone' | 'kiri', resolved_binary_path)."""
    is_linux = platform.system().lower() == "linux"
    kf_resolved = shutil.which(kf_bin_arg) or (kf_bin_arg if Path(kf_bin_arg).is_file() else None)
    kiri_resolved = shutil.which(kiri_bin_arg) or (kiri_bin_arg if Path(kiri_bin_arg).is_file() else None)

    if requested == "standalone":
        if not kf_resolved:
            raise SystemExit(f"kiri-forge binary not found: {kf_bin_arg!r}")
        return "standalone", kf_resolved

    if requested == "kiri":
        if not kiri_resolved:
            raise SystemExit(f"kiri binary not found: {kiri_bin_arg!r}")
        return "kiri", kiri_resolved

    # auto: prefer standalone kiri-forge on Linux when available and supporting --standalone
    if is_linux and kf_resolved:
        _, help_proc = run_cmd([kf_resolved, "build", "--help"], timeout=10, check=False)
        help_txt = (help_proc.stdout or "") + (help_proc.stderr or "")
        if "--standalone" in help_txt:
            return "standalone", kf_resolved

    if kiri_resolved:
        return "kiri", kiri_resolved
    if kf_resolved:
        return "standalone", kf_resolved
    raise SystemExit("Neither `kiri-forge` nor `kiri` was found on $PATH.")


def detect_buildctl(
    mode: str,
    buildctl_bin_arg: str,
    buildkit_addr: str,
    use_sudo: bool,
) -> list[str] | None:
    if mode == "never":
        return None
    resolved = shutil.which(buildctl_bin_arg) or (buildctl_bin_arg if Path(buildctl_bin_arg).is_file() else None)
    if not resolved:
        if mode == "always":
            raise SystemExit(f"buildctl binary not found: {buildctl_bin_arg!r}")
        return None

    prefix: list[str] = ["sudo"] if use_sudo else []
    prefix.append(resolved)
    if buildkit_addr:
        prefix.extend(["--addr", buildkit_addr])

    _, probe = run_cmd([*prefix, "debug", "workers"], timeout=15, check=False)
    if probe.returncode != 0:
        if mode == "always":
            tail = ((probe.stderr or "") + "\n" + (probe.stdout or "")).strip()[-400:]
            raise SystemExit(f"buildctl could not reach buildkitd ({' '.join(prefix)}):\n{tail}")
        return None
    return prefix


def detect_buildx(
    mode: str,
    docker_context: str,
    buildx_builder: str,
) -> list[str] | None:
    if mode == "never":
        return None
    docker_bin = shutil.which("docker")
    if not docker_bin:
        if mode == "always":
            raise SystemExit("`docker` CLI not found on $PATH.")
        return None

    base = [docker_bin]
    if docker_context:
        base.extend(["--context", docker_context])

    _, ver_probe = run_cmd([*base, "buildx", "version"], timeout=15, check=False)
    if ver_probe.returncode != 0:
        if mode == "always":
            raise SystemExit("`docker buildx` is not available.")
        return None

    if buildx_builder:
        _, insp = run_cmd([*base, "buildx", "inspect", buildx_builder], timeout=15, check=False)
        if insp.returncode == 0:
            return [*base, "buildx", "build", "--builder", buildx_builder, "--load"]
    return [*base, "buildx", "build", "--load"]


def collect_metadata(
    engine_mode: str,
    forge_bin: str,
    buildctl_prefix: list[str] | None,
    has_buildx: bool,
) -> dict[str, Any]:
    mem_gib = 0.0
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemTotal:"):
                mem_gib = round(int(line.split()[1]) / (1024 * 1024), 2)
                break
    except Exception:
        pass

    meta: dict[str, Any] = {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "os": platform.platform(),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "vcpus": os.cpu_count() or 0,
        "ram_gib": mem_gib,
        "engine_mode": engine_mode,
    }

    kf_probe = forge_bin if engine_mode == "standalone" else (shutil.which("kiri-forge") or "")
    if kf_probe:
        _, kf_v = run_cmd([kf_probe, "version", "--json"], timeout=15, check=False)
        try:
            meta["kiri_forge"] = json.loads(kf_v.stdout.strip())
        except Exception:
            meta["kiri_forge"] = {"raw": kf_v.stdout.strip()}

    if engine_mode == "kiri":
        _, kv = run_cmd([forge_bin, "--version"], timeout=15, check=False)
        raw_kv = kv.stdout.strip()
        meta["kiri_version"] = KIRI_VERSION_DEFAULT if (not raw_kv or "0.0.0" in raw_kv) else raw_kv

    if buildctl_prefix:
        # Strip leading sudo when querying --version if convenient, or run prefix directly
        ver_cmd = [c for c in buildctl_prefix if not c.startswith("unix://") and c != "--addr"]
        _, bk_v = run_cmd([*ver_cmd, "--version"], timeout=15, check=False)
        meta["buildctl_version"] = bk_v.stdout.strip()

    if has_buildx:
        _, bx_v = run_cmd(["docker", "buildx", "version"], timeout=15, check=False)
        _, dk_v = run_cmd(["docker", "version", "--format", "{{.Server.Version}}"], timeout=15, check=False)
        meta["docker_buildx_version"] = bx_v.stdout.strip()
        meta["docker_server_version"] = dk_v.stdout.strip()

    return meta


def geomean(vals: list[float]) -> float:
    if not vals:
        return 0.0
    return round(math.exp(sum(math.log(max(v, 1e-9)) for v in vals) / len(vals)), 2)


def fmt_s(val: float | None) -> str:
    if val is None:
        return "—"
    return f"{val:.3f}s" if val < 1.0 else f"{val:.2f}s"


def render_markdown(payload: dict[str, Any], has_buildctl: bool, has_buildx: bool) -> str:
    meta = payload["metadata"]
    agg = payload["aggregates"]
    rows = payload["results"]

    kf_ver = meta.get("kiri_forge", {}).get("version", "0.1.0")
    forge_title = (
        f"Standalone `kiri-forge {kf_ver}`"
        if meta.get("engine_mode") == "standalone"
        else f"`{meta.get('kiri_version', KIRI_VERSION_DEFAULT)}` (`--builder forge`)"
    )

    lines: list[str] = []
    lines.append(f"## Benchmark Results — {forge_title}")
    lines.append("")
    lines.append(
        f"- **Host**: `{meta['os']}` (`{meta['arch']}`, {meta['vcpus']} vCPUs, {meta['ram_gib']} GiB RAM)"
    )
    engines_desc = [forge_title]
    if has_buildctl:
        engines_desc.append(f"Standalone `{meta.get('buildctl_version', 'buildctl')}`")
    if has_buildx:
        engines_desc.append(f"`{meta.get('docker_buildx_version', 'docker buildx')}`")
    lines.append(f"- **Engines**: {' vs '.join(engines_desc)}")
    lines.append("")

    if has_buildctl and has_buildx:
        lines.append(
            "| # | Project | Cold `kiri-forge` | Cold `buildctl` | Cold `buildx` | Cold vs `buildx` | Cold vs `buildctl` | Incr vs `buildx` | Warm vs `buildx` |"
        )
        lines.append("|---:|---|---:|---:|---:|---:|---:|---:|---:|")
        for r in rows:
            kf = r["kiri_forge"]
            bk = r["buildctl"]
            bx = r["buildx"]
            spx = r["speedup_vs_buildx"]
            spb = r["speedup_vs_buildctl"]
            incr_s = f"{spx['incr_x']:.2f}x" if spx["incr_x"] is not None else "—"
            lines.append(
                f"| {r['index']} | **{r['name']}** (`{r['repo']}`) "
                f"| `{kf['cold_median_s']:.4f}s` | `{bk['cold_median_s']:.4f}s` | `{bx['cold_median_s']:.4f}s` "
                f"| **{spx['cold_x']:.2f}x** | **{spb['cold_x']:.2f}x** | {incr_s} | {spx['warm_x']:.2f}x |"
            )
        lines.append("")
        ct = agg["cold_total_s"]
        vb = agg["vs_buildctl"]
        vx = agg["vs_buildx"]
        lines.append(
            f"- **Cold (`--no-cache`) Totals**: `kiri-forge` `{ct['kiri_forge']:.2f}s` vs `buildctl` `{ct['buildctl']:.2f}s` "
            f"(**{agg['cold_total_speedup_vs_buildctl']:.2f}x** total / **{vb['cold_geomean_x']:.2f}x** geomean) "
            f"vs `docker buildx` `{ct['buildx']:.2f}s` (**{agg['cold_total_speedup_vs_buildx']:.2f}x** total / **{vx['cold_geomean_x']:.2f}x** geomean)"
        )
        lines.append(
            f"- **Incremental (1-file edit)**: **{vb['incr_geomean_x']:.2f}x** geomean vs `buildctl` / **{vx['incr_geomean_x']:.2f}x** geomean vs `docker buildx`"
        )
        lines.append(
            f"- **Warm Cached**: **{vb['warm_geomean_x']:.2f}x** geomean vs `buildctl` / **{vx['warm_geomean_x']:.2f}x** geomean vs `docker buildx`"
        )
    else:
        other_key = "buildx" if has_buildx else "buildctl"
        other_sp_key = "speedup_vs_buildx" if has_buildx else "speedup_vs_buildctl"
        other_label = "Buildx" if has_buildx else "buildctl"
        lines.append(
            f"| # | Project | Category | {other_label} Cold | Forge Cold | Cold Speedup | Incremental ({other_label} -> Forge) | Warm Cache ({other_label} -> Forge) |"
        )
        lines.append("|---:|---|---|---:|---:|---:|---|---|")
        for r in rows:
            kf = r["kiri_forge"]
            ot = r[other_key]
            sp = r[other_sp_key]
            if sp["incr_x"] is not None:
                incr_cell = f"`{fmt_s(ot['incr_median_s'])}` -> `{fmt_s(kf['incr_median_s'])}` (**{sp['incr_x']:.2f}x**)"
            else:
                incr_cell = "—"
            warm_cell = f"`{fmt_s(ot['warm_median_s'])}` -> `{fmt_s(kf['warm_median_s'])}` (**{sp['warm_x']:.2f}x**)"
            lines.append(
                f"| {r['index']} | **{r['name']}** (`{r['repo']}`) | {r['category']} "
                f"| `{fmt_s(ot['cold_median_s'])}` | `{fmt_s(kf['cold_median_s'])}` | **{sp['cold_x']:.2f}x** "
                f"| {incr_cell} | {warm_cell} |"
            )
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Benchmark standalone kiri-forge (or kiri build --builder forge) against BuildKit (buildctl) and Docker Buildx."
    )
    ap.add_argument("--context", type=Path, help="Benchmark any local build context directory (non-destructive).")
    ap.add_argument("--repo", type=str, help="Benchmark any Git repository URL or GitHub owner/repo slug.")
    ap.add_argument("--ref", type=str, default="HEAD", help="Git commit/tag/branch when using --repo (default: HEAD).")
    ap.add_argument("--subdir", type=str, default=".", help="Context subdirectory inside --repo (default: '.').")
    ap.add_argument("-f", "--dockerfile", type=str, default="Dockerfile", help="Dockerfile path relative to context (default: Dockerfile).")
    ap.add_argument("--build-arg", action="append", default=[], metavar="KEY=VAL", help="Pass `--build-arg KEY=VAL` (repeatable).")
    ap.add_argument("--name", type=str, help="Display name when using --context or --repo.")
    ap.add_argument("--edit-file", type=str, help="Optional relative file inside context to edit for incremental rebuild.")
    ap.add_argument("--no-incremental", action="store_true", help="Skip the 1-file incremental rebuild phase.")
    ap.add_argument("--runs", type=int, default=3, help="Number of timed runs per phase to take median over (default: 3).")
    ap.add_argument(
        "--engine",
        choices=("auto", "standalone", "kiri"),
        default="auto",
        help="Forge execution mode: standalone `kiri-forge build --standalone` (zero daemon) or `kiri build --builder forge` (default: auto).",
    )
    ap.add_argument("--kiri-forge-bin", type=str, default="kiri-forge", help="Path or name of `kiri-forge` binary.")
    ap.add_argument("--kiri-bin", type=str, default="kiri", help="Path or name of `kiri` CLI binary (when --engine=kiri).")
    ap.add_argument("--forge-state-dir", type=Path, help="Optional KIRI_FORGE_STATE directory for standalone mode.")
    ap.add_argument("--sudo", action="store_true", help="Run standalone `kiri-forge` and `buildctl` via `sudo -E` / `sudo`.")
    ap.add_argument(
        "--with-buildctl",
        choices=("auto", "always", "never"),
        default="auto",
        help="Include standalone BuildKit (`buildctl`) baseline when available (default: auto).",
    )
    ap.add_argument("--buildctl-bin", type=str, default="buildctl", help="Path or name of `buildctl` binary.")
    ap.add_argument("--buildkit-addr", type=str, default="", help="Optional `--addr unix:///path/to/buildkitd.sock` for buildctl.")
    ap.add_argument(
        "--with-buildx",
        choices=("auto", "always", "never"),
        default="auto",
        help="Include `docker buildx build --load` baseline when available (default: auto).",
    )
    ap.add_argument("--buildx-builder", type=str, default="", help="Optional Docker Buildx `--builder` name.")
    ap.add_argument("--docker-context", type=str, default="", help="Optional `docker --context <name>` for Buildx.")
    ap.add_argument("--work-dir", type=Path, default=Path("/var/tmp/kiri-forge-bench-work"), help="Scratch workspace directory.")
    ap.add_argument("--out", type=Path, default=Path("results/benchmark.json"), help="Output JSON path (suite mode or explicit --out).")
    ap.add_argument("--timeout", type=int, default=360, help="Per-build timeout in seconds.")
    args = ap.parse_args()

    if args.context and args.repo:
        ap.error("Pass either --context or --repo, not both.")
    if args.runs < 1:
        ap.error("--runs must be >= 1.")

    engine_mode, forge_bin = resolve_forge_engine(args.engine, args.kiri_forge_bin, args.kiri_bin)
    buildctl_prefix = detect_buildctl(args.with_buildctl, args.buildctl_bin, args.buildkit_addr, args.sudo)
    buildx_prefix = detect_buildx(args.with_buildx, args.docker_context, args.buildx_builder)

    if not buildctl_prefix and not buildx_prefix:
        raise SystemExit("No baseline builder detected (`buildctl` or `docker buildx`). Start buildkitd/Docker or check $PATH.")

    kf_env = {k: v for k, v in os.environ.items() if (k != "DOCKER_HOST" or engine_mode != "standalone")}
    if engine_mode == "standalone" and args.forge_state_dir:
        args.forge_state_dir.mkdir(parents=True, exist_ok=True)
        kf_env["KIRI_FORGE_STATE"] = str(args.forge_state_dir.resolve())

    custom_extra: list[str] = []
    for ba in args.build_arg:
        custom_extra.extend(["--build-arg", ba])

    custom_mode = bool(args.context or args.repo)
    if args.context:
        ctx_resolved = args.context.resolve()
        if not ctx_resolved.is_dir():
            raise SystemExit(f"Context directory not found: {ctx_resolved}")
        targets = [
            (
                args.name or ctx_resolved.name,
                "Custom",
                str(ctx_resolved),
                "local",
                ".",
                args.dockerfile,
                custom_extra,
                args.edit_file,
                "\n# kiri-bench-incr\n",
                ctx_resolved,
            )
        ]
    elif args.repo:
        label = args.name or args.repo.rstrip("/").split("/")[-1].removesuffix(".git")
        targets = [
            (
                label,
                "Custom",
                args.repo,
                args.ref,
                args.subdir,
                args.dockerfile,
                custom_extra,
                args.edit_file,
                "\n# kiri-bench-incr\n",
                None,
            )
        ]
    else:
        targets = [(n, c, r, sha, sub, df, ex, ef, es, None) for (n, c, r, sha, sub, df, ex, ef, es) in SUITE]

    meta = collect_metadata(engine_mode, forge_bin, buildctl_prefix, bool(buildx_prefix))
    log(
        f"Engine={engine_mode} ({forge_bin}) | buildctl={'on' if buildctl_prefix else 'off'} | buildx={'on' if buildx_prefix else 'off'} | runs={args.runs}"
    )

    args.work_dir.mkdir(parents=True, exist_ok=True)
    tar_dir = args.work_dir / "oci-tars"
    shutil.rmtree(tar_dir, ignore_errors=True)
    tar_dir.mkdir(parents=True, exist_ok=True)

    results: list[dict[str, Any]] = []
    t_suite0 = time.perf_counter()

    for idx, (name, cat, repo_id, sha, subdir, df_rel, extra, preset_edit_file, preset_snip, local_ctx) in enumerate(targets, start=1):
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:28]
        log(f"[{idx}/{len(targets)}] {name} ({repo_id} :: {subdir}/{df_rel})")
        clone_dir = args.work_dir / f"src-{idx:02d}-{slug}"
        ctx = args.work_dir / f"ctx-{idx:02d}-{slug}"
        kf_tags: list[str] = []
        bx_tags: list[str] = []

        try:
            if local_ctx is not None:
                src_ctx = local_ctx
                commit = "local"
            else:
                commit = clone_at_ref(repo_id, sha, clone_dir, subdir=subdir, df_rel=df_rel)
                src_ctx = clone_dir if subdir == "." else (clone_dir / subdir)

            shutil.rmtree(ctx, ignore_errors=True)
            shutil.copytree(src_ctx, ctx, symlinks=True, ignore=shutil.ignore_patterns(".git"))
            df_path = ctx / df_rel
            if not df_path.is_file():
                raise RuntimeError(f"Dockerfile not found: {df_path}")

            df_text = df_path.read_text(encoding="utf-8", errors="replace")
            if args.no_incremental:
                incr_file, incr_snip = None, ""
            elif custom_mode:
                picked = pick_incremental_edit(ctx, df_rel, df_text, preset_edit_file)
                incr_file, incr_snip = picked if picked else (None, "")
            else:
                incr_file, incr_snip = preset_edit_file, preset_snip

            bk_opt = bk_opts_from_extra(extra)

            def run_forge(tag: str, no_cache: bool) -> float:
                kf_tags.append(tag)
                if engine_mode == "standalone":
                    cmd: list[str] = ["sudo", "-E"] if args.sudo else []
                    cmd.extend([forge_bin, "build", "--standalone"])
                else:
                    cmd = [forge_bin, "build", "--builder", "forge"]
                if no_cache:
                    cmd.append("--no-cache")
                cmd.extend([*extra, "-f", str(df_path), "-t", tag, str(ctx)])
                dt_s, proc = run_cmd(cmd, env=kf_env, timeout=args.timeout)
                if engine_mode == "kiri":
                    comb = ((proc.stdout or "") + "\n" + (proc.stderr or "")).lower()
                    for marker in ("falling back to buildkit", "goes to buildkit", "building with buildkit"):
                        if marker in comb:
                            raise RuntimeError(f"Kiri Forge fell back to BuildKit ({marker})")
                    bp = query_kiri_build_path(tag)
                    if bp is not None and bp != "native":
                        raise RuntimeError(f"Expected native Forge build path, got {bp!r}")
                return round(dt_s, 4)

            def run_bk(tar_name: str, no_cache: bool) -> float:
                assert buildctl_prefix is not None
                out_tar = tar_dir / tar_name
                cmd = [*buildctl_prefix, "build"]
                if no_cache:
                    cmd.append("--no-cache")
                cmd.extend(
                    [
                        "--frontend",
                        "dockerfile.v0",
                        "--local",
                        f"context={ctx}",
                        "--local",
                        f"dockerfile={df_path.parent}",
                        "--opt",
                        f"filename={df_path.name}",
                        *bk_opt,
                        "--output",
                        f"type=oci,dest={out_tar}",
                    ]
                )
                dt_s, _ = run_cmd(cmd, timeout=args.timeout)
                out_tar.unlink(missing_ok=True)
                return round(dt_s, 4)

            def run_bx(tag: str, no_cache: bool) -> float:
                assert buildx_prefix is not None
                bx_tags.append(tag)
                cmd = [*buildx_prefix]
                if no_cache:
                    cmd.append("--no-cache")
                cmd.extend([*extra, "-f", str(df_path), "-t", tag, str(ctx)])
                dt_s, _ = run_cmd(cmd, timeout=args.timeout)
                return round(dt_s, 4)

            # 0. Untimed pre-warm so all active engines have base images pulled & unpacked locally
            run_forge(f"b-{slug}:kf-pre", True)
            if buildctl_prefix:
                run_bk(f"{slug}-pre.tar", True)
            if buildx_prefix:
                run_bx(f"b-{slug}:bx-pre", True)

            # 1. Cold Build (--no-cache) x N
            kf_cold_runs: list[float] = []
            bk_cold_runs: list[float] = []
            bx_cold_runs: list[float] = []
            for r in range(args.runs):
                kf_cold_runs.append(run_forge(f"b-{slug}:kf-c{r}", True))
                if buildctl_prefix:
                    bk_cold_runs.append(run_bk(f"{slug}-c{r}.tar", True))
                if buildx_prefix:
                    bx_cold_runs.append(run_bx(f"b-{slug}:bx-c{r}", True))

            # 2. Untimed cache seed, then Warm Cached Build x N
            run_forge(f"b-{slug}:kf-seed", False)
            if buildctl_prefix:
                run_bk(f"{slug}-seed.tar", False)
            if buildx_prefix:
                run_bx(f"b-{slug}:bx-seed", False)

            kf_warm_runs: list[float] = []
            bk_warm_runs: list[float] = []
            bx_warm_runs: list[float] = []
            for r in range(args.runs):
                kf_warm_runs.append(run_forge(f"b-{slug}:kf-w{r}", False))
                if buildctl_prefix:
                    bk_warm_runs.append(run_bk(f"{slug}-w{r}.tar", False))
                if buildx_prefix:
                    bx_warm_runs.append(run_bx(f"b-{slug}:bx-w{r}", False))

            # 3. Incremental Rebuild (1-file edit) x N
            kf_incr_runs: list[float] = []
            bk_incr_runs: list[float] = []
            bx_incr_runs: list[float] = []
            if incr_file is not None:
                for r in range(args.runs):
                    apply_edit(ctx, incr_file, incr_snip, r)
                    kf_incr_runs.append(run_forge(f"b-{slug}:kf-i{r}", False))
                    if buildctl_prefix:
                        bk_incr_runs.append(run_bk(f"{slug}-i{r}.tar", False))
                    if buildx_prefix:
                        bx_incr_runs.append(run_bx(f"b-{slug}:bx-i{r}", False))

            kf_c_med = round(statistics.median(kf_cold_runs), 4)
            kf_w_med = round(statistics.median(kf_warm_runs), 4)
            kf_i_med = round(statistics.median(kf_incr_runs), 4) if kf_incr_runs else None

            row: dict[str, Any] = {
                "index": idx,
                "name": name,
                "category": cat,
                "repo": repo_id,
                "commit": commit,
                "subdir": subdir,
                "dockerfile": df_rel,
                "extra_args": extra,
                "incr_edit_file": incr_file,
                "kiri_forge": {
                    "cold_runs_s": kf_cold_runs,
                    "cold_median_s": kf_c_med,
                    "incr_runs_s": kf_incr_runs or None,
                    "incr_median_s": kf_i_med,
                    "warm_runs_s": kf_warm_runs,
                    "warm_median_s": kf_w_med,
                },
            }

            msg_parts = [f"kf={kf_c_med:.3f}s"]
            if buildctl_prefix:
                bk_c_med = round(statistics.median(bk_cold_runs), 4)
                bk_w_med = round(statistics.median(bk_warm_runs), 4)
                bk_i_med = round(statistics.median(bk_incr_runs), 4) if bk_incr_runs else None
                row["buildctl"] = {
                    "cold_runs_s": bk_cold_runs,
                    "cold_median_s": bk_c_med,
                    "incr_runs_s": bk_incr_runs or None,
                    "incr_median_s": bk_i_med,
                    "warm_runs_s": bk_warm_runs,
                    "warm_median_s": bk_w_med,
                }
                row["speedup_vs_buildctl"] = {
                    "cold_x": round(bk_c_med / max(kf_c_med, 1e-6), 2),
                    "incr_x": round(bk_i_med / max(kf_i_med, 1e-6), 2) if (bk_i_med and kf_i_med) else None,
                    "warm_x": round(bk_w_med / max(kf_w_med, 1e-6), 2),
                }
                msg_parts.append(f"buildctl={bk_c_med:.3f}s ({row['speedup_vs_buildctl']['cold_x']:.2f}x)")

            if buildx_prefix:
                bx_c_med = round(statistics.median(bx_cold_runs), 4)
                bx_w_med = round(statistics.median(bx_warm_runs), 4)
                bx_i_med = round(statistics.median(bx_incr_runs), 4) if bx_incr_runs else None
                row["buildx"] = {
                    "cold_runs_s": bx_cold_runs,
                    "cold_median_s": bx_c_med,
                    "incr_runs_s": bx_incr_runs or None,
                    "incr_median_s": bx_i_med,
                    "warm_runs_s": bx_warm_runs,
                    "warm_median_s": bx_w_med,
                }
                row["speedup_vs_buildx"] = {
                    "cold_x": round(bx_c_med / max(kf_c_med, 1e-6), 2),
                    "incr_x": round(bx_i_med / max(kf_i_med, 1e-6), 2) if (bx_i_med and kf_i_med) else None,
                    "warm_x": round(bx_w_med / max(kf_w_med, 1e-6), 2),
                }
                msg_parts.append(f"buildx={bx_c_med:.3f}s ({row['speedup_vs_buildx']['cold_x']:.2f}x)")

            log("  Cold median: " + " | ".join(msg_parts))
            results.append(row)
        finally:
            shutil.rmtree(clone_dir, ignore_errors=True)
            shutil.rmtree(ctx, ignore_errors=True)
            if bx_tags:
                docker_rm = ["docker"]
                if args.docker_context:
                    docker_rm.extend(["--context", args.docker_context])
                subprocess.run([*docker_rm, "rmi", "-f", *bx_tags], capture_output=True)
            if kf_tags:
                if engine_mode == "standalone":
                    rm_cmd = ["sudo", "-E"] if args.sudo else []
                    rm_cmd.extend([forge_bin, "rmi", *kf_tags])
                    subprocess.run(rm_cmd, env=kf_env, capture_output=True)
                else:
                    subprocess.run([forge_bin, "rmi", "-f", *kf_tags], env=kf_env, capture_output=True)

    shutil.rmtree(tar_dir, ignore_errors=True)
    if not results:
        log("No benchmarks completed.")
        return 1

    kf_cold_tot = round(sum(r["kiri_forge"]["cold_median_s"] for r in results), 4)
    cold_totals: dict[str, float] = {"kiri_forge": kf_cold_tot}
    agg: dict[str, Any] = {
        "count": len(results),
        "suite_wall_s": round(time.perf_counter() - t_suite0, 2),
        "cold_total_s": cold_totals,
    }

    if buildx_prefix:
        bx_cold_tot = round(sum(r["buildx"]["cold_median_s"] for r in results), 4)
        cold_totals["buildx"] = bx_cold_tot
        agg["cold_total_speedup_vs_buildx"] = round(bx_cold_tot / max(kf_cold_tot, 1e-6), 2)
        cold_xs = [r["speedup_vs_buildx"]["cold_x"] for r in results]
        incr_xs = [r["speedup_vs_buildx"]["incr_x"] for r in results if r["speedup_vs_buildx"]["incr_x"] is not None]
        warm_xs = [r["speedup_vs_buildx"]["warm_x"] for r in results]
        agg["vs_buildx"] = {
            "cold_geomean_x": geomean(cold_xs),
            "cold_median_x": round(statistics.median(cold_xs), 2),
            "cold_min_x": min(cold_xs),
            "cold_max_x": max(cold_xs),
            "incr_geomean_x": geomean(incr_xs) if incr_xs else None,
            "warm_geomean_x": geomean(warm_xs),
        }

    if buildctl_prefix:
        bk_cold_tot = round(sum(r["buildctl"]["cold_median_s"] for r in results), 4)
        cold_totals["buildctl"] = bk_cold_tot
        agg["cold_total_speedup_vs_buildctl"] = round(bk_cold_tot / max(kf_cold_tot, 1e-6), 2)
        cold_bs = [r["speedup_vs_buildctl"]["cold_x"] for r in results]
        incr_bs = [r["speedup_vs_buildctl"]["incr_x"] for r in results if r["speedup_vs_buildctl"]["incr_x"] is not None]
        warm_bs = [r["speedup_vs_buildctl"]["warm_x"] for r in results]
        agg["vs_buildctl"] = {
            "cold_geomean_x": geomean(cold_bs),
            "cold_median_x": round(statistics.median(cold_bs), 2),
            "cold_min_x": min(cold_bs),
            "cold_max_x": max(cold_bs),
            "incr_geomean_x": geomean(incr_bs) if incr_bs else None,
            "warm_geomean_x": geomean(warm_bs),
        }

    payload = {"metadata": meta, "aggregates": agg, "results": results}

    if not custom_mode or args.out != Path("results/benchmark.json"):
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    md = render_markdown(payload, bool(buildctl_prefix), bool(buildx_prefix))
    print("\n" + md + "\n", flush=True)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as sf:
            sf.write(md + "\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
