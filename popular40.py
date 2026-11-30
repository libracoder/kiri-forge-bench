#!/usr/bin/env python3
"""Popular-40 benchmark: kiri-forge (standalone) vs buildctl vs docker buildx.

Two modes, both strictly sequential (one build at a time, single tenant):

  screen  - one --no-cache build with kiri-forge and with buildctl, then an
            artifact parity check of the two images. Used to pick the 40.
  bench   - the full run for each project:
              1. pre-pull every base image into all three engines (untimed)
              2. Cold: N rounds of --no-cache builds, engine order rotated
                 each round (N=3, or N=2 when a build takes > 60 s)
              3. artifact parity of round-1 kiri-forge vs buildctl images
              4. seed the step cache (untimed), then 3 Warm rounds of fully
                 cached rebuilds with zero context changes
            Every build exports the same artifact: a docker-archive tarball
            (`type=docker,dest=<file>.tar`). buildctl and buildx get
            `compression=uncompressed`, measured to be faster for them than
            the gzip default; kiri-forge writes all layers uncompressed.

Only the Python standard library is used. Paths can be moved with KF_BENCH_ROOT.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("KF_BENCH_ROOT", "/tmp/kf-bench"))
KF = str(ROOT / "bin/kiri-forge")
BK = str(ROOT / "buildkit/bin/buildctl")
BK_ADDR = f"unix://{ROOT}/buildkitd.sock"
KF_STATE = str(ROOT / "kf-state")
P40 = ROOT / "p40"
REPO_CACHE = P40 / "repos"
WORK_ROOT = P40 / "work"
TAR_ROOT = P40 / "tars"          # root-owned outputs (kiri-forge, buildctl)
BX_TAR_ROOT = P40 / "tars-bx"    # user-owned outputs (buildx client writes these)
BUILD_TIMEOUT = int(os.environ.get("KF_BENCH_TIMEOUT", "1800"))
MIN_FREE_GIB = 10.0
RATE_LIMIT_FLOOR = 20

# (id, name, category, repo, commit, context subdir, dockerfile rel. to context, extra args)
PROJECTS: list[tuple[str, str, str, str, str, str, str, list[str]]] = [
    # --- carried over from earlier parity runs (re-verified in every bench run) ---
    ("nginx", "NGINX", "Web server / proxy", "nginxinc/docker-nginx", "d6e8ee84e5fa87b7279a3a25b0b6de7d55c24f3e", "mainline/alpine-slim", "Dockerfile", []),
    ("nginx-proxy", "nginx-proxy", "Web server / proxy", "nginx-proxy/nginx-proxy", "ba03d10686db48da18cf5cddd4a9794499ce016e", ".", "Dockerfile.debian", []),
    ("traefik", "Traefik", "Web server / proxy", "traefik/traefik-library-image", "71249803030b8b3a414acd2ee86ac65689427e41", "v3.1/alpine", "Dockerfile", []),
    ("caddy", "Caddy", "Web server / proxy", "caddyserver/caddy-docker", "366249a1b454ae9a22a58e864e47e8fbc19a9586", "2.11/alpine", "Dockerfile", []),
    ("postgres", "PostgreSQL", "Database", "docker-library/postgres", "431640c75318610961eabb6417cd3ea8140c643f", "17/bookworm", "Dockerfile", []),
    ("mariadb", "MariaDB", "Database", "MariaDB/mariadb-docker", "0d99c3d3d774ac6881747ab5f0bde89cfdfe0909", "11.4", "Dockerfile", []),
    ("influxdb", "InfluxDB", "Database", "influxdata/influxdata-docker", "f782d9a9dfbb799a6fb3e0b3f013bee405f20522", "influxdb/2.7", "Dockerfile", []),
    ("nats", "NATS", "Messaging", "nats-io/nats-docker", "64cf7bc51f9705abdd258283ba9a6291d6e8c4ff", "2.11.x/alpine3.22", "Dockerfile", []),
    ("consul", "HashiCorp Consul", "Infrastructure", "hashicorp/docker-consul", "aedd0844f06e9eac9c4e130206219b1ff044a8c4", "0.X", "Dockerfile", []),
    ("vault", "HashiCorp Vault", "Infrastructure", "hashicorp/docker-vault", "ed323958b3c65c551e88424fd7352d99afe900ac", "0.X", "Dockerfile", []),
    ("grafana", "Grafana", "Observability", "grafana/grafana", "ec2981390a5e11c3fd10f34abc3f59feb01157bb", "packaging/docker/custom", "Dockerfile", []),
    ("fluentd", "Fluentd", "Observability", "fluent/fluentd-docker-image", "526565c9fd30e6d01aa39fbcdf3313f0fb0d28b7", "v1.18/alpine", "Dockerfile", []),
    ("airflow", "Apache Airflow", "Data / workflow", "apache/airflow", "40cb51d135094c6eca7c69e75fb192f9d1113bde", "docker-stack-docs/docker-examples/extending/embedding-dags", "Dockerfile", []),
    ("harbor", "Harbor", "Infrastructure", "goharbor/harbor", "3cc8b5c161d34de16b27c17d1b2fc4bc5a7a046f", ".", "make/photon/db/Dockerfile", ["--build-arg", "harbor_base_namespace=goharbor", "--build-arg", "harbor_base_image_version=v2.12.2"]),
    ("selenium", "Selenium Grid", "Testing", "SeleniumHQ/docker-selenium", "f7a000a54be4652b890381cf26876e9e202af81e", "Distributor", "Dockerfile", []),
    ("golang", "Go", "Language runtime", "docker-library/golang", "2a78efb599931f824db4d97f50b3d2252787a6aa", "1.26/alpine3.23", "Dockerfile", []),
    ("bun", "Bun", "Language runtime", "oven-sh/bun", "618c2546e60bb59832ece3a522da4a3eda7c06bf", "dockerhub/alpine", "Dockerfile", []),
    ("deno", "Deno", "Language runtime", "denoland/deno_docker", "2c71019a3a00064a7da4f67f99e261860ff75309", ".", "alpine.dockerfile", ["--build-arg", "BIN_IMAGE=denoland/deno:bin-2.9.8"]),
    ("maven", "Apache Maven", "Build tool", "carlossg/docker-maven", "69c1dbbba87486aff61b420f43b2640449e092f3", "eclipse-temurin-21-alpine", "Dockerfile", []),
    # --- new candidates (screened before the bench) ---
    ("node", "Node.js", "Language runtime", "nodejs/docker-node", "3250455e58a5941a0aa9ce54153564570625d5cd", "22/alpine3.23", "Dockerfile", []),
    ("rust", "Rust", "Language runtime", "rust-lang/docker-rust", "df656acca65532667d6df2bd6193457d9404bc02", "stable/alpine3.23", "Dockerfile", []),
    ("temurin", "Eclipse Temurin", "Language runtime", "adoptium/containers", "c8d9c7c8ce746452988e4c192e85f8d5feba560b", "21/jre/alpine/3.23", "Dockerfile", []),
    ("dotnet", ".NET Runtime", "Language runtime", "dotnet/dotnet-docker", "5ed61a0dd1427bd0c260af493f45e6f0d074b402", "src/runtime/10.0/alpine3.24/amd64", "Dockerfile", []),
    ("corretto", "Amazon Corretto", "Language runtime", "corretto/corretto-docker", "f649691faabf97452b803d90443389db33112b91", "21/jdk/alpine/3.23", "Dockerfile", []),
    ("elixir", "Elixir", "Language runtime", "erlef/docker-elixir", "0e268c530b10333abe30aa249aeb22beef8bb464", "1.20/otp-28-alpine", "Dockerfile", []),
    ("julia", "Julia", "Language runtime", "docker-library/julia", "49fd5b3824fcd848b4123c40fc1a56e50c021698", "stable/trixie", "Dockerfile", []),
    ("gradle", "Gradle", "Build tool", "keeganwitt/docker-gradle", "dfc3212b86625fffdc6c12228bb3ed697ab068ae", "jdk21-alpine", "Dockerfile", []),
    ("jenkins", "Jenkins", "CI/CD", "jenkinsci/docker", "22e9fd1eef928cb90088f6ecb2cde1f6660774a0", ".", "alpine/hotspot/Dockerfile", ["--build-arg", "JAVA_RELEASE=21", "--build-arg", "COMMIT_SHA=22e9fd1eef928cb90088f6ecb2cde1f6660774a0"]),
    ("docker", "Docker CLI", "Infrastructure", "docker-library/docker", "ecf05545cfa4cb9222876bdb3ee5873b87fa4d95", "29/cli", "Dockerfile", []),
    ("registry", "Distribution Registry", "Infrastructure", "distribution/distribution-library-image", "775973b655bb4b11561db92a1cf50113148ce530", ".", "Dockerfile", []),
    ("keycloak", "Keycloak", "Identity", "keycloak/keycloak", "94ec569eb1fb59aa79f5a2dbd5d55621c9436717", "quarkus/container", "Dockerfile", ["--build-arg", "KEYCLOAK_VERSION=26.8.2"]),
    ("memcached", "Memcached", "Database", "docker-library/memcached", "53ac0ecb0bf88b471a0110f8996ce791baf1a667", "1/alpine", "Dockerfile", []),
    ("redis", "Redis", "Database", "docker-library/redis", "30e7d6b51c8e9e99cd28b6665a3fa363fdc5a45a", "7.4/alpine", "Dockerfile", []),
    ("valkey", "Valkey", "Database", "valkey-io/valkey-container", "68e3c56e97f9d4120a44c8c2f3d4515b0c0bf316", "8.1/alpine", "Dockerfile", []),
    ("mongo", "MongoDB", "Database", "docker-library/mongo", "7c860f9b3a6e21754c9753c341a71328dc1724a6", "8.0", "Dockerfile", []),
    ("mysql", "MySQL", "Database", "docker-library/mysql", "b5f66ae30918ed92c170f6c9ba5dd662fccbe66c", "8.4", "Dockerfile.oracle", []),
    ("cassandra", "Apache Cassandra", "Database", "docker-library/cassandra", "ef6e6bda3c3aea645abf07b97dca3b53412c4a0e", "5.0", "Dockerfile", []),
    ("couchdb", "Apache CouchDB", "Database", "apache/couchdb-docker", "a61e7b8f4bbe5f0aa4bf1e2a53514989792b463c", "3.5.3", "Dockerfile", []),
    ("haproxy", "HAProxy", "Web server / proxy", "docker-library/haproxy", "3c6636583352c6c726df58aea757e251f8df12f1", "3.2/alpine", "Dockerfile", []),
    ("httpd", "Apache HTTP Server", "Web server / proxy", "docker-library/httpd", "45703a26c13a9fee3022a5e91ce0cbe8de9898e5", "2.4/alpine", "Dockerfile", []),
    ("tomcat", "Apache Tomcat", "Web server / proxy", "docker-library/tomcat", "66f36aac84471fdf6bcbb42628b895c8d7e82704", "11.0/jre21/temurin-noble", "Dockerfile", []),
    ("zookeeper", "Apache ZooKeeper", "Messaging", "31z4/zookeeper-docker", "e97d499bf8bedb76456613275033bc7439873308", "3.9.7", "Dockerfile", []),
    ("mosquitto", "Eclipse Mosquitto", "Messaging", "eclipse/mosquitto", "7ae66ca5cf5e75dca18ba2f6cbdd21453c8e51a5", "docker/2.1-alpine", "Dockerfile", []),
    ("flink", "Apache Flink", "Data / workflow", "apache/flink-docker", "1e6974ebb007cbc8e13bb9f41a96c338fd909c13", "2.3/scala_2.12-java21-ubuntu", "Dockerfile", []),
    ("spark", "Apache Spark", "Data / workflow", "apache/spark-docker", "f5aa23cb05f31de57cef04b5db2416ce13a1b3eb", "4.3.0/scala2.13-java17-ubuntu", "Dockerfile", []),
    ("pihole", "Pi-hole", "Networking", "pi-hole/docker-pi-hole", "7a8d396946c3925ed63c8eae8722c7a3371700e4", "src", "Dockerfile", []),
    ("ghost", "Ghost", "CMS", "docker-library/ghost", "f53a7baff9e667f6f77fa7b5af31dd56b87f0185", "6/alpine3.23", "Dockerfile", []),
    ("mattermost", "Mattermost", "Collaboration", "mattermost/mattermost", "bb899772282ba447d6c96b6c49045ca0f7ffba21", "server/build", "Dockerfile", []),
    ("jupyter", "Jupyter Docker Stacks", "Data / workflow", "jupyter/docker-stacks", "899bb1616a1ab37c82d8a574f426bc6dcb0adb18", "images/docker-stacks-foundation", "Dockerfile", []),
    ("nexus", "Sonatype Nexus Repository", "Build tool", "sonatype/docker-nexus3", "9e17177e2b22c439873cc0c5e12ee12df6cfa1b0", ".", "Dockerfile.java25", []),
    ("sonarqube", "SonarQube", "CI/CD", "SonarSource/docker-sonarqube", "d6830792f2f6837132c4e67a7dc249c9aba6dabe", "community-build", "Dockerfile", []),
    ("neo4j", "Neo4j", "Database", "neo4j/docker-neo4j-publish", "ee28cddedce0e46411e8eb0005f6d7f71415d2c7", "5.26.34/trixie/community", "Dockerfile", []),
    ("jetty", "Eclipse Jetty", "Web server / proxy", "eclipse/jetty.docker", "fb285a9cc59cfab98af719aad245aaa89947ab75", "eclipse-temurin/12.1/jdk21-alpine", "Dockerfile", []),
    ("wildfly", "WildFly", "Web server / proxy", "jboss-dockerfiles/wildfly", "d0fd85af7eac00e4cb32c3b0b1dcd9362b4f221f", ".", "Dockerfile", []),
    ("odoo", "Odoo", "Business apps", "odoo/docker", "ec04c28854cf137fbc4eddea70dd90ace92b5fb1", "19.0", "Dockerfile", []),
    ("solr", "Apache Solr", "Search", "apache/solr-docker", "54546d2126d4cfea7d7b6698cb86b12776cc043a", "10.1-slim", "Dockerfile", []),
    ("certbot", "Certbot", "Security", "certbot/certbot", "a1062397866f1c4d46587fc4b9eb1609ff9a34a8", ".", "tools/docker/Dockerfile", ["--target", "certbot"]),
    ("jitsi", "Jitsi Meet", "Collaboration", "jitsi/docker-jitsi-meet", "8852b935168a2526b693616da59cda459f9cf814", "web", "Dockerfile", []),
    ("liquibase", "Liquibase", "Database tooling", "liquibase/docker", "2b75a39c9966069a3594fcf1b5bf231b3a62d1bf", ".", "Dockerfile", []),
    ("flyway", "Flyway", "Database tooling", "flyway/flyway-docker", "4b9657b252542b2e5b0c07b97704e11c3e464af1", "flyway-docker/dockerfiles/alpine", "Dockerfile", []),
    ("plex", "Plex Media Server", "Media", "linuxserver/docker-plex", "bf0d5c0e9349f21ad1c81504d44683d0ebef5b09", ".", "Dockerfile", []),
    ("jellyfin", "Jellyfin", "Media", "linuxserver/docker-jellyfin", "74530f06a4fb353ed8e3df760f806d9d1799832c", ".", "Dockerfile", []),
    ("groovy", "Apache Groovy", "Language runtime", "groovy/docker-groovy", "a5b9e3f8404165db16ee7252e27d368a3fa5d8cd", "groovy-6/jdk21", "Dockerfile", []),
    ("pypy", "PyPy", "Language runtime", "docker-library/pypy", "a8c25253a7688f493c9639f4a6f97751d894f8df", "3.11/slim-trixie", "Dockerfile", []),
    ("mongo-express", "mongo-express", "Database tooling", "mongo-express/mongo-express-docker", "86ccead2fee0d8746e4fc7740f29fd3fd7fc717a", "1.0/24-alpine3.24", "Dockerfile", []),
    ("storm", "Apache Storm", "Data / workflow", "31z4/storm-docker", "2ebc30515b16916aa44534d6cdfc10418f19dc72", "2.5.0", "Dockerfile", []),
    ("tika", "Apache Tika", "Search", "apache/tika-docker", "fe10ffdd10b15ba372ca8dfdff9322798c6b0add", "minimal", "Dockerfile", []),
]
BY_ID = {p[0]: p for p in PROJECTS}

TRANSIENT_STUBS = {"etc/resolv.conf", "etc/hosts", "etc/hostname"}


# ----------------------------------------------------------------- helpers
def log(msg: str) -> None:
    print(msg, flush=True)


def kf_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}
    env["KIRI_FORGE_STATE"] = KF_STATE
    return env


def run_timed(cmd: list[str], env: dict[str, str] | None = None, timeout: int = BUILD_TIMEOUT) -> float:
    t0 = time.perf_counter()
    p = subprocess.run(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
    dt = time.perf_counter() - t0
    if p.returncode != 0:
        err = p.stderr.decode(errors="replace")[-1500:]
        raise RuntimeError(f"exit {p.returncode}: {' '.join(cmd)[:300]}\n{err}")
    return dt


def sh(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def bk_opts(extra: list[str]) -> list[str]:
    out: list[str] = []
    for i in range(0, len(extra), 2):
        flag, val = extra[i], extra[i + 1]
        if flag == "--build-arg":
            out += ["--opt", f"build-arg:{val}"]
        elif flag == "--target":
            out += ["--opt", f"target={val}"]
        else:
            raise ValueError(f"unsupported extra arg {flag}")
    return out


def ensure_repo(repo: str, sha: str) -> Path:
    dest = REPO_CACHE / repo.replace("/", "__")
    marker = dest / ".kfb_sha"
    if marker.exists() and marker.read_text().strip() == sha:
        return dest
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    for c in (["git", "init", "-q"], ["git", "remote", "add", "origin", f"https://github.com/{repo}.git"],
              ["git", "fetch", "-q", "--depth", "1", "origin", sha], ["git", "checkout", "-q", "FETCH_HEAD"]):
        p = sh(c, cwd=dest, timeout=600)
        if p.returncode != 0:
            raise RuntimeError(f"git failed for {repo}@{sha}: {p.stderr[-400:]}")
    marker.write_text(sha)
    return dest


def dockerhub_remaining() -> int | None:
    try:
        with urllib.request.urlopen("https://auth.docker.io/token?service=registry.docker.io&scope=repository:ratelimitpreview/test:pull", timeout=10) as r:
            tok = json.load(r)["token"]
        req = urllib.request.Request("https://registry-1.docker.io/v2/ratelimitpreview/test/manifests/latest", method="HEAD",
                                     headers={"Authorization": f"Bearer {tok}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            v = r.headers.get("ratelimit-remaining")
        return int(v.split(";")[0]) if v else None
    except Exception:
        return None


def rate_limit_guard() -> None:
    for _ in range(16):
        rem = dockerhub_remaining()
        if rem is None or rem >= RATE_LIMIT_FLOOR:
            return
        log(f"  [ratelimit] Docker Hub remaining={rem} < {RATE_LIMIT_FLOOR}; sleeping 5 min")
        time.sleep(300)


def free_gib() -> float:
    return shutil.disk_usage("/").free / 2**30


def prune_all(warmed: set[str]) -> None:
    log(f"  [disk] free={free_gib():.1f} GiB < {MIN_FREE_GIB}: pruning all engine caches")
    sh(["sudo", BK, "--addr", BK_ADDR, "prune", "--all"])
    sh(["docker", "builder", "prune", "-af"])
    sh(["docker", "image", "prune", "-af"])
    sh(["sudo", "env", f"KIRI_FORGE_STATE={KF_STATE}", KF, "prune", "--all"])
    if free_gib() < MIN_FREE_GIB:
        sh(["sudo", "rm", "-rf", KF_STATE])
        Path(KF_STATE).mkdir(parents=True, exist_ok=True)
    warmed.clear()
    log(f"  [disk] free after prune={free_gib():.1f} GiB")


# ------------------------------------------------------- base pre-pulling
def extract_bases(df_path: Path, extra: list[str]) -> list[str]:
    txt = re.sub(r"\\\r?\n", " ", df_path.read_text(errors="replace"))
    args = {"BUILDPLATFORM": "linux/amd64", "TARGETPLATFORM": "linux/amd64", "TARGETOS": "linux", "TARGETARCH": "amd64"}
    cli = {}
    for i in range(0, len(extra), 2):
        if extra[i] == "--build-arg":
            k, _, v = extra[i + 1].partition("=")
            cli[k] = v
    args.update(cli)
    stages: set[str] = set()
    refs: list[str] = []

    def expand(s: str) -> str:
        s = re.sub(r"\$\{([A-Za-z0-9_]+):-([^}]*)\}", lambda m: args.get(m.group(1)) or m.group(2), s)
        s = re.sub(r"\$\{([A-Za-z0-9_]+)\}", lambda m: args.get(m.group(1), m.group(0)), s)
        s = re.sub(r"\$([A-Za-z0-9_]+)", lambda m: args.get(m.group(1), m.group(0)), s)
        return s.strip('"').strip("'").replace('"', "")

    for raw in txt.splitlines():
        s = raw.strip()
        m = re.match(r"^ARG\s+([A-Za-z0-9_]+)(?:=(.*))?$", s, re.I)
        if m and m.group(1) not in cli and m.group(2) is not None:
            args[m.group(1)] = expand(m.group(2).strip())
            continue
        m = re.match(r"^FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", s, re.I)
        if m:
            ref = expand(m.group(1))
            if ref.lower() != "scratch" and ref.lower() not in stages and "$" not in ref and ref not in refs:
                refs.append(ref)
            if m.group(2):
                stages.add(m.group(2).lower())
            continue
        for cref in re.findall(r"--from=(\S+)", s):
            cref = expand(cref)
            if cref.lower() not in stages and not cref.isdigit() and "$" not in cref and cref not in refs:
                refs.append(cref)
    return refs


def prewarm(refs: list[str], engines: tuple[str, ...], warmed: set[str]) -> None:
    pw = WORK_ROOT / "prewarm"
    for ref in refs:
        for eng in engines:
            key = f"{eng}|{ref}"
            if key in warmed:
                continue
            if eng == "bx":
                ok = sh(["docker", "pull", "-q", "--platform", "linux/amd64", ref], timeout=900).returncode == 0
            else:
                ok = False
                for body in (f"FROM {ref}\nLABEL kfb.prewarm=1\n", f"FROM scratch\nCOPY --from={ref} / /pw/\n"):
                    shutil.rmtree(pw, ignore_errors=True)
                    pw.mkdir(parents=True)
                    (pw / "Dockerfile").write_text(body)
                    if eng == "kf":
                        cmd = ["sudo", "-E", KF, "build", "--standalone", "--progress", "quiet", "-f", str(pw / "Dockerfile"), str(pw)]
                        p = sh(cmd, env=kf_env(), timeout=900)
                    else:
                        cmd = ["sudo", BK, "--addr", BK_ADDR, "build", "--progress", "quiet", "--frontend", "dockerfile.v0",
                               "--local", f"context={pw}", "--local", f"dockerfile={pw}"]
                        p = sh(cmd, timeout=900)
                    if p.returncode == 0:
                        ok = True
                        break
            if not ok:
                log(f"  [prewarm] WARN {eng} could not pre-pull {ref}")
            warmed.add(key)
    shutil.rmtree(pw, ignore_errors=True)


# ------------------------------------------------------------- commands
def kf_cmd(ctx: Path, df: Path, extra: list[str], tar: Path, tag: str, no_cache: bool) -> list[str]:
    c = ["sudo", "-E", KF, "build", "--standalone", "--progress", "quiet"]
    if no_cache:
        c.append("--no-cache")
    return c + [*extra, "-f", str(df), "-o", f"type=docker,dest={tar}", "-t", tag, str(ctx)]


def bk_cmd(ctx: Path, df: Path, extra: list[str], tar: Path, tag: str, no_cache: bool) -> list[str]:
    c = ["sudo", BK, "--addr", BK_ADDR, "build", "--progress", "quiet"]
    if no_cache:
        c.append("--no-cache")
    return c + ["--frontend", "dockerfile.v0", "--local", f"context={ctx}", "--local", f"dockerfile={df.parent}",
                "--opt", f"filename={df.name}", *bk_opts(extra),
                "--output", f"type=docker,name={tag},dest={tar},compression=uncompressed"]


def bx_cmd(ctx: Path, df: Path, extra: list[str], tar: Path, tag: str, no_cache: bool) -> list[str]:
    c = ["docker", "buildx", "build", "--builder", "default", "--progress", "quiet"]
    if no_cache:
        c.append("--no-cache")
    return c + [*extra, "-f", str(df), "-t", tag, "--output", f"type=docker,dest={tar},compression=uncompressed", str(ctx)]


# ----------------------------------------------- image artifact comparison
def norm_tar_path(name: str) -> str:
    p = name.lstrip("/")
    while p.startswith("./"):
        p = p[2:]
    p = p.rstrip("/")
    if p in ("", "."):
        return ""
    return "/".join(seg for seg in p.split("/") if seg not in ("", "."))


def delete_subtree(tree: dict[str, dict[str, Any]], path: str) -> None:
    tree.pop(path, None)
    prefix = path + "/"
    for k in [k for k in tree if k.startswith(prefix)]:
        tree.pop(k, None)


def clear_dir_children(tree: dict[str, dict[str, Any]], dir_path: str) -> None:
    if dir_path == "":
        tree.clear()
        return
    prefix = dir_path + "/"
    for k in [k for k in tree if k.startswith(prefix)]:
        tree.pop(k, None)


def member_kind(m: tarfile.TarInfo) -> str:
    if m.isdir():
        return "dir"
    if m.isreg():
        return "file"
    if m.issym():
        return "symlink"
    if m.islnk():
        return "hardlink"
    if m.ischr():
        return "chr"
    if m.isblk():
        return "blk"
    if m.isfifo():
        return "fifo"
    return f"other:{m.type!r}"


def extract_docker_save(tar_path: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]], int]:
    """Flatten a docker-archive tarball into {path: metadata}, applying whiteouts."""
    with tarfile.open(tar_path, "r:") as outer:
        manifest = json.loads(outer.extractfile(outer.getmember("manifest.json")).read())
        entry = manifest[0]
        config = json.loads(outer.extractfile(outer.getmember(entry["Config"])).read())
        layer_paths: list[str] = entry["Layers"]
        tree: dict[str, dict[str, Any]] = {}
        for lp in layer_paths:
            opaque_dirs: list[str] = []
            whiteouts: list[str] = []
            layer_entries: list[tuple[str, dict[str, Any]]] = []
            with tarfile.open(fileobj=outer.extractfile(outer.getmember(lp)), mode="r|*") as lt:
                for m in lt:
                    np = norm_tar_path(m.name)
                    if not np:
                        continue
                    parent, _, base = np.rpartition("/")
                    if base == ".wh..wh..opq":
                        opaque_dirs.append(parent)
                        continue
                    if base.startswith(".wh."):
                        whiteouts.append(f"{parent}/{base[4:]}" if parent else base[4:])
                        continue
                    kind = member_kind(m)
                    meta: dict[str, Any] = {"kind": kind, "mode": m.mode & 0o7777, "uid": m.uid, "gid": m.gid}
                    if m.pax_headers:
                        xattrs = {}
                        for k, v in m.pax_headers.items():
                            if k.startswith("SCHILY.xattr."):
                                xk = k[len("SCHILY.xattr."):]
                                if not xk.startswith(("trusted.overlay.", "user.overlay.")):
                                    xattrs[xk] = hashlib.sha256(v.encode("utf-8", errors="surrogateescape")).hexdigest()
                        if xattrs:
                            meta["xattrs"] = xattrs
                    if kind == "file":
                        f = lt.extractfile(m)
                        h = hashlib.sha256()
                        size = 0
                        buf = b""
                        keep = np in ("etc/apk/world", "etc/acme.sh/default/http.header")
                        if f is not None:
                            while True:
                                chunk = f.read(1 << 20)
                                if not chunk:
                                    break
                                h.update(chunk)
                                size += len(chunk)
                                if keep:
                                    buf += chunk
                        meta["size"] = size
                        meta["sha256"] = h.hexdigest()
                        if np == "etc/apk/world":
                            norm = re.sub(rb"(?m)^(\.[A-Za-z0-9_+-]+=)[0-9]{8}\.[0-9]{6}$", rb"\1<VIRTUAL_TS>", buf)
                            meta["norm_sha256"] = hashlib.sha256(norm).hexdigest()
                        elif np == "etc/acme.sh/default/http.header" and buf.startswith(b"HTTP/"):
                            meta["is_http_header_log"] = True
                    elif kind == "symlink":
                        meta["linkname"] = m.linkname
                    elif kind == "hardlink":
                        meta["linktarget"] = norm_tar_path(m.linkname)
                    elif kind in ("chr", "blk"):
                        meta["devmajor"] = m.devmajor
                        meta["devminor"] = m.devminor
                    layer_entries.append((np, meta))
            for d in opaque_dirs:
                clear_dir_children(tree, d)
            for wh in whiteouts:
                delete_subtree(tree, wh)
            # hardlinks may point at files earlier in the same layer
            layer_map: dict[str, dict[str, Any]] = {}
            for np, meta in layer_entries:
                if meta["kind"] == "hardlink":
                    tgt = meta["linktarget"]
                    resolved = layer_map.get(tgt) or tree.get(tgt)
                    if resolved is not None:
                        meta = dict(resolved)
                existing = tree.get(np)
                if existing is not None and existing["kind"] == "dir" and meta["kind"] != "dir":
                    delete_subtree(tree, np)
                tree[np] = meta
                layer_map[np] = meta
        return config, tree, len(layer_paths)


def norm_env_list(env: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in env or []:
        k, _, v = item.partition("=")
        out[k] = v
    return out


def compare_configs(kf_cfg: dict[str, Any], bk_cfg: dict[str, Any]) -> dict[str, Any]:
    diffs: dict[str, Any] = {}
    for top in ("architecture", "os"):
        if kf_cfg.get(top) != bk_cfg.get(top):
            diffs[top] = {"kf": kf_cfg.get(top), "bk": bk_cfg.get(top)}
    if (kf_cfg.get("rootfs") or {}).get("type") != "layers" or (bk_cfg.get("rootfs") or {}).get("type") != "layers":
        diffs["rootfs.type"] = {"kf": (kf_cfg.get("rootfs") or {}).get("type"), "bk": (bk_cfg.get("rootfs") or {}).get("type")}
    kc = kf_cfg.get("config") or {}
    bc = bk_cfg.get("config") or {}
    if (kc.get("Env") or []) != (bc.get("Env") or []):
        km, bm = norm_env_list(kc.get("Env")), norm_env_list(bc.get("Env"))
        if km != bm:
            diffs["Config.Env_map"] = {"kf": km, "bk": bm}
        else:
            diffs["Config.Env_order_only"] = {"kf": kc.get("Env"), "bk": bc.get("Env")}
    for field in ("Entrypoint", "Cmd", "User", "StopSignal", "Shell", "OnBuild", "Healthcheck"):
        if (kc.get(field) or None) != (bc.get(field) or None):
            diffs[f"Config.{field}"] = {"kf": kc.get(field), "bk": bc.get(field)}
    if (kc.get("WorkingDir") or "") != (bc.get("WorkingDir") or ""):
        diffs["Config.WorkingDir"] = {"kf": kc.get("WorkingDir"), "bk": bc.get("WorkingDir")}
    for mf in ("ExposedPorts", "Volumes", "Labels"):
        if sorted((kc.get(mf) or {}).items()) != sorted((bc.get(mf) or {}).items()):
            diffs[f"Config.{mf}"] = {"kf": kc.get(mf), "bk": bc.get(mf)}
    return diffs


def is_cache_or_log_noise(path: str, meta_a: dict[str, Any] | None = None, meta_b: dict[str, Any] | None = None) -> bool:
    prefixes = ("var/cache/", "var/log/", "var/lib/apt/", "var/lib/dpkg/", "lib/apk/", "usr/lib/sysimage/rpm/",
                "usr/lib/sysimage/tdnf/", "var/lib/rpm/", "var/lib/tdnf/", "tmp/", "run/", "root/.npm/",
                "root/.cache/", "root/.gnupg/")
    exact_volatile = {"etc/ld.so.cache", "etc/machine-id", "root/.wget-hsts",
                      "etc/ssl/certs/ssl-cert-snakeoil.pem", "etc/ssl/private/ssl-cert-snakeoil.key"}
    if (path.startswith(prefixes) or path in exact_volatile or "/__pycache__/" in f"/{path}"
            or ("/extensions/" in f"/{path}" and path.endswith(("/gem_make.out", "/mkmf.log")))):
        return True
    if path.startswith("etc/ssl/certs/") and path.endswith(".0"):
        for meta in (meta_a, meta_b):
            if meta is not None and meta.get("kind") == "symlink" and meta.get("linkname") == "ssl-cert-snakeoil.pem":
                return True
    return False


def compare_trees(kf_tree: dict[str, dict[str, Any]], bk_tree: dict[str, dict[str, Any]]) -> dict[str, Any]:
    only_kf, only_bk, mismatches, transient, noise = [], [], [], [], []
    for p in sorted(set(kf_tree) | set(bk_tree)):
        a, b = kf_tree.get(p), bk_tree.get(p)
        if p in TRANSIENT_STUBS:
            if a != b:
                transient.append(p)
            continue
        if a is None:
            (noise.append({"path": p, "issue": "only_bk"}) if is_cache_or_log_noise(p, None, b) else only_bk.append(p))
        elif b is None:
            (noise.append({"path": p, "issue": "only_kf"}) if is_cache_or_log_noise(p, a, None) else only_kf.append(p))
        elif a != b:
            attr = {k: {"kf": a.get(k), "bk": b.get(k)} for k in sorted(set(a) | set(b))
                    if k not in ("norm_sha256", "is_http_header_log") and a.get(k) != b.get(k)}
            rec = {"path": p, "diffs": attr}
            apk_ts = (p == "etc/apk/world" and a.get("norm_sha256") is not None
                      and a.get("norm_sha256") == b.get("norm_sha256") and set(attr) <= {"sha256", "size"})
            acme = (p == "etc/acme.sh/default/http.header" and a.get("is_http_header_log") and b.get("is_http_header_log")
                    and set(attr) <= {"sha256", "size"})
            (noise if (is_cache_or_log_noise(p, a, b) or apk_ts or acme) else mismatches).append(rec)
    return {
        "kf_entries": len(kf_tree), "bk_entries": len(bk_tree),
        "only_kf_count": len(only_kf), "only_bk_count": len(only_bk), "mismatch_count": len(mismatches),
        "transient_stub_diffs": transient, "noise_diff_count": len(noise),
        "only_kf_sample": only_kf[:40], "only_bk_sample": only_bk[:40],
        "mismatches_sample": mismatches[:40], "noise_sample": noise[:25],
    }


def parity(kf_tar: Path, bk_tar: Path) -> dict[str, Any]:
    kcfg, ktree, kl = extract_docker_save(kf_tar)
    bcfg, btree, bl = extract_docker_save(bk_tar)
    cfg = compare_configs(kcfg, bcfg)
    td = compare_trees(ktree, btree)
    ok = not cfg and td["only_kf_count"] == 0 and td["only_bk_count"] == 0 and td["mismatch_count"] == 0
    return {"ok": ok, "kf_layers": kl, "bk_layers": bl, "config_diffs": cfg, "tree_diff": td}


# ------------------------------------------------------------ per project
def prepare(pid: str) -> tuple[Path, Path, list[str], tuple]:
    p = BY_ID[pid]
    _, name, cat, repo, sha, subdir, df_rel, extra = p
    repo_dir = ensure_repo(repo, sha)
    src = repo_dir if subdir == "." else repo_dir / subdir
    ctx = WORK_ROOT / f"ctx-{pid}"
    shutil.rmtree(ctx, ignore_errors=True)
    shutil.copytree(src, ctx, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    df = ctx / df_rel
    if not df.exists():
        raise RuntimeError(f"Dockerfile missing: {subdir}/{df_rel}")
    return ctx, df, extra, p


def cleanup(pid: str, kf_tags: list[str]) -> None:
    shutil.rmtree(WORK_ROOT / f"ctx-{pid}", ignore_errors=True)
    sh(["sudo", "find", str(TAR_ROOT), str(BX_TAR_ROOT), "-name", f"{pid}-*", "-delete"])
    if kf_tags:
        sh(["sudo", "-E", KF, "rmi", *kf_tags], env=kf_env())


def screen_one(pid: str, warmed: set[str]) -> dict[str, Any]:
    t0 = time.time()
    kf_tags: list[str] = []
    row: dict[str, Any] = {"id": pid}
    try:
        ctx, df, extra, p = prepare(pid)
        row.update(name=p[1], repo=p[3], commit=p[4], subdir=p[5], dockerfile=p[6], extra_args=extra)
        prewarm(extract_bases(df, extra), ("kf", "bk"), warmed)
        kt, bt = TAR_ROOT / f"{pid}-kf.tar", TAR_ROOT / f"{pid}-bk.tar"
        kf_tags.append(f"p40-{pid}:kf")
        row["kf_s"] = round(run_timed(kf_cmd(ctx, df, extra, kt, f"p40-{pid}:kf", True), env=kf_env()), 2)
        row["bk_s"] = round(run_timed(bk_cmd(ctx, df, extra, bt, f"p40-{pid}:bk", True)), 2)
        row.update(parity(kt, bt))
        row["error"] = None
    except Exception as e:  # noqa: BLE001
        row["ok"] = False
        row["error"] = str(e)[-1500:]
    finally:
        cleanup(pid, kf_tags)
    row["wall_s"] = round(time.time() - t0, 1)
    return row


def bench_one(pid: str, warmed: set[str]) -> dict[str, Any]:
    kf_tags: list[str] = []
    t0 = time.time()
    try:
        ctx, df, extra, p = prepare(pid)
        BX_TAR_ROOT.mkdir(parents=True, exist_ok=True)
        refs = extract_bases(df, extra)
        tp = time.perf_counter()
        prewarm(refs, ("kf", "bk", "bx"), warmed)
        log(f"  pre-pulled {len(refs)} base(s) on 3 engines in {time.perf_counter() - tp:.1f}s: {refs}")

        def build(eng: str, label: str, no_cache: bool) -> float:
            tag = f"p40-{pid}:{eng}-{label}"
            if eng == "kf":
                tar = TAR_ROOT / f"{pid}-kf-{label}.tar"
                kf_tags.append(tag)
                return run_timed(kf_cmd(ctx, df, extra, tar, tag, no_cache), env=kf_env())
            if eng == "bk":
                return run_timed(bk_cmd(ctx, df, extra, TAR_ROOT / f"{pid}-bk-{label}.tar", tag, no_cache))
            return run_timed(bx_cmd(ctx, df, extra, BX_TAR_ROOT / f"{pid}-bx-{label}.tar", tag, no_cache))

        tar_bytes: dict[str, int] = {}

        def drop(label: str) -> None:
            if label in ("c0", "w0"):
                for e, f in (("kf", TAR_ROOT / f"{pid}-kf-{label}.tar"), ("bk", TAR_ROOT / f"{pid}-bk-{label}.tar"),
                             ("bx", BX_TAR_ROOT / f"{pid}-bx-{label}.tar")):
                    tar_bytes[f"{e}_{label}"] = f.stat().st_size if f.exists() else -1
            for f in (TAR_ROOT / f"{pid}-kf-{label}.tar", TAR_ROOT / f"{pid}-bk-{label}.tar"):
                sh(["sudo", "rm", "-f", str(f)])
            (BX_TAR_ROOT / f"{pid}-bx-{label}.tar").unlink(missing_ok=True)

        engines = ["kf", "bk", "bx"]
        cold: dict[str, list[float]] = {e: [] for e in engines}
        warm: dict[str, list[float]] = {e: [] for e in engines}
        par: dict[str, Any] = {}
        n_cold = 3
        r = 0
        while r < n_cold:
            order = engines[r % 3:] + engines[:r % 3]
            for e in order:
                cold[e].append(round(build(e, f"c{r}", True), 3))
            if r == 0:
                par = parity(TAR_ROOT / f"{pid}-kf-c0.tar", TAR_ROOT / f"{pid}-bk-c0.tar")
                if max(cold[e][0] for e in engines) > 60:
                    n_cold = 2
            drop(f"c{r}")
            log(f"  cold r{r} [{','.join(order)}]: kf={cold['kf'][-1]:.2f} bk={cold['bk'][-1]:.2f} bx={cold['bx'][-1]:.2f}")
            r += 1
        for e in engines:  # seed step cache, untimed
            build(e, "seed", False)
        drop("seed")
        for r in range(3):
            order = engines[r % 3:] + engines[:r % 3]
            for e in order:
                warm[e].append(round(build(e, f"w{r}", False), 3))
            drop(f"w{r}")
        med = lambda xs: round(statistics.median(xs), 3)  # noqa: E731
        row: dict[str, Any] = {
            "id": pid, "name": p[1], "category": p[2], "repo": p[3], "commit": p[4], "subdir": p[5],
            "dockerfile": p[6], "extra_args": extra, "base_images": refs, "cold_runs_count": n_cold,
            "parity": par, "tar_bytes": tar_bytes,
        }
        for e, key in (("kf", "kiri_forge"), ("bk", "buildctl"), ("bx", "buildx")):
            row[key] = {"cold_runs_s": cold[e], "cold_median_s": med(cold[e]),
                        "warm_runs_s": warm[e], "warm_median_s": med(warm[e])}
        kc, kw = row["kiri_forge"]["cold_median_s"], row["kiri_forge"]["warm_median_s"]
        row["speedup_vs_buildctl"] = {"cold_x": round(row["buildctl"]["cold_median_s"] / kc, 2),
                                      "warm_x": round(row["buildctl"]["warm_median_s"] / kw, 2)}
        row["speedup_vs_buildx"] = {"cold_x": round(row["buildx"]["cold_median_s"] / kc, 2),
                                    "warm_x": round(row["buildx"]["warm_median_s"] / kw, 2)}
        row["error"] = None
    except Exception as e:  # noqa: BLE001
        row = {"id": pid, "error": str(e)[-1500:]}
    finally:
        cleanup(pid, kf_tags)
    row["wall_s"] = round(time.time() - t0, 1)
    return row


# ------------------------------------------------------------- metadata
def metadata() -> dict[str, Any]:
    def out(cmd: list[str]) -> str:
        try:
            return sh(cmd, timeout=30).stdout.strip()
        except Exception:
            return ""
    os_name = ""
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                os_name = line.split("=", 1)[1].strip('"')
    except OSError:
        pass
    mem = 0
    try:
        mem = int(Path("/proc/meminfo").read_text().split()[1]) // 1024 // 1024
    except Exception:
        pass
    return {
        "date_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "os": os_name, "kernel": platform.release(), "arch": platform.machine(),
        "cpus": os.cpu_count(), "mem_gib": mem,
        "kiri_forge": out([KF, "--version"]),
        "kiri_forge_sha256": hashlib.sha256(Path(KF).read_bytes()).hexdigest(),
        "buildctl": out([BK, "--version"]),
        "buildx": out(["docker", "buildx", "version"]),
        "docker_engine": out(["docker", "version", "--format", "{{.Server.Version}}"]),
        "output_mode": "type=docker,dest=<file>.tar for all three (buildctl/buildx: compression=uncompressed)",
        "concurrency": 1,
    }


def geomean(xs: list[float]) -> float:
    xs = [x for x in xs if x > 0]
    return round(statistics.geometric_mean(xs), 3) if xs else 0.0


def aggregates(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in rows if r.get("error") is None]
    agg: dict[str, Any] = {"projects": len(ok), "parity_pass": sum(1 for r in ok if r["parity"]["ok"])}
    for phase in ("cold", "warm"):
        tot = {k: round(sum(r[k][f"{phase}_median_s"] for r in ok), 2) for k in ("kiri_forge", "buildctl", "buildx")}
        agg[phase] = {
            "total_s": tot,
            "total_speedup_vs_buildctl": round(tot["buildctl"] / tot["kiri_forge"], 2) if tot["kiri_forge"] else 0,
            "total_speedup_vs_buildx": round(tot["buildx"] / tot["kiri_forge"], 2) if tot["kiri_forge"] else 0,
            "geomean_speedup_vs_buildctl": geomean([r["speedup_vs_buildctl"][f"{phase}_x"] for r in ok]),
            "geomean_speedup_vs_buildx": geomean([r["speedup_vs_buildx"][f"{phase}_x"] for r in ok]),
            "kf_fastest_count": sum(1 for r in ok if r["kiri_forge"][f"{phase}_median_s"]
                                    <= min(r["buildctl"][f"{phase}_median_s"], r["buildx"][f"{phase}_median_s"])),
        }
    return agg


# ------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["screen", "bench", "list"])
    ap.add_argument("--ids", default="", help="comma-separated project ids (default: all)")
    ap.add_argument("--out", default="")
    ap.add_argument("--resume", action="store_true")
    args = ap.parse_args()
    ids = [i.strip() for i in args.ids.split(",") if i.strip()] or [p[0] for p in PROJECTS]
    if args.mode == "list":
        for i in ids:
            print(BY_ID[i])
        return 0
    for d in (REPO_CACHE, WORK_ROOT, TAR_ROOT, BX_TAR_ROOT, Path(KF_STATE)):
        d.mkdir(parents=True, exist_ok=True)
    sh(["sudo", "chmod", "1777", str(TAR_ROOT)])
    out = Path(args.out or (P40 / f"{args.mode}_results.json"))
    done: dict[str, dict[str, Any]] = {}
    if args.resume and out.exists():
        for r in json.loads(out.read_text()).get("results", []):
            if r.get("error") is None:
                done[r["id"]] = r
    meta = metadata()
    warmed: set[str] = set()
    t_suite = time.time()
    todo = [i for i in ids if i not in done]
    log(f"{args.mode}: {len(todo)} project(s), sequential, concurrency=1")
    for n, pid in enumerate(todo, 1):
        p = BY_ID[pid]
        log(f"\n[{n}/{len(todo)}] {pid}: {p[1]} ({p[3]} @ {p[4][:7]} :: {p[5]}/{p[6]})  free={free_gib():.1f}GiB")
        if free_gib() < MIN_FREE_GIB:
            prune_all(warmed)
        rate_limit_guard()
        row = screen_one(pid, warmed) if args.mode == "screen" else bench_one(pid, warmed)
        done[pid] = row
        if row.get("error"):
            log(f"  ERROR: {row['error'][-600:]}")
        elif args.mode == "screen":
            td = row["tree_diff"]
            log(f"  parity={'PASS' if row['ok'] else 'FAIL'} kf={row['kf_s']}s bk={row['bk_s']}s entries={td['kf_entries']}/{td['bk_entries']} "
                f"only_kf={td['only_kf_count']} only_bk={td['only_bk_count']} mism={td['mismatch_count']} cfg={list(row['config_diffs'])}")
        else:
            pr = row["parity"]
            log(f"  parity={'PASS' if pr['ok'] else 'FAIL'} cold kf/bk/bx={row['kiri_forge']['cold_median_s']}/{row['buildctl']['cold_median_s']}/{row['buildx']['cold_median_s']} "
                f"warm={row['kiri_forge']['warm_median_s']}/{row['buildctl']['warm_median_s']}/{row['buildx']['warm_median_s']} wall={row['wall_s']}s")
        rows = [done[i] for i in ids if i in done]
        payload: dict[str, Any] = {"metadata": meta, "results": rows}
        if args.mode == "bench":
            payload["aggregates"] = aggregates(rows)
        out.write_text(json.dumps(payload, indent=2) + "\n")
    payload = json.loads(out.read_text()) if out.exists() else {"metadata": meta, "results": []}
    payload["metadata"]["suite_wall_s"] = round(time.time() - t_suite, 1)
    out.write_text(json.dumps(payload, indent=2) + "\n")
    bad = [r["id"] for r in payload["results"] if r.get("error") or not (r.get("ok") if args.mode == "screen" else r["parity"]["ok"])]
    log(f"\nDONE {args.mode}: {len(payload['results'])} rows, failing={bad} -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
