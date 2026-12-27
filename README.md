# Kiri Forge vs BuildKit (`buildctl`) vs Docker Buildx Benchmark

Head-to-head Dockerfile build benchmark comparing:
1. **Standalone `kiri-forge`** (`kiri-forge build --standalone`, `v0.1.0` — standalone Linux OCI/Docker builder with **zero daemon**)
2. **Standalone BuildKit (`buildctl`)** (`buildctl build` `v0.35.1` against `buildkitd`)
3. **Docker Buildx** (`docker buildx build --load` `v0.39.1`, Docker Engine `29.10.1`)

`bench.py` also supports benchmarking **Kiri `0.3.0`** (`kiri build --builder forge`) on macOS, Linux, and Windows, as well as benchmarking **any local project directory or GitHub repository** with a single command.

---

## 3-Way Standalone Engine Benchmark (10 Modern Mainstream Dockerfiles)

- **Host**: Linux `6.8.0-147-generic` (`x86_64`, 4 vCPUs, 5.79 GiB RAM)
- **Methodology**: Base images pre-warmed across all 3 engines before timing; every number below is the **median of 3 runs** (`--runs 3`).
- **Aggregate Speedups (`kiri-forge --standalone`)**:
  - **Cold (`--no-cache`)**: `0.44s` (`0.4391s`) total vs `10.21s` (`10.2111s`) `buildctl` (**23.25x faster total / 24.42x geomean**, `9.70x–49.46x`) and `9.24s` (`9.2432s`) `docker buildx` (**21.05x faster total / 22.72x geomean**, `14.88x–30.61x`)
  - **Incremental (1-file edit)**: **19.07x geomean** vs `buildctl` / **16.15x geomean** vs `docker buildx`
  - **Warm Cached Build**: **39.05x geomean** vs `buildctl` / **30.80x geomean** vs `docker buildx` (`14–43ms` median on `kiri-forge`)

| # | Project | Cold `kiri-forge` | Cold `buildctl` | Cold `buildx` | Cold vs `buildx` | Cold vs `buildctl` | Incr vs `buildx` / `buildctl` | Warm vs `buildx` / `buildctl` |
|---:|---|---:|---:|---:|---:|---:|---|---|
| 1 | **nginx-proxy** ([`nginx-proxy/nginx-proxy`](https://github.com/nginx-proxy/nginx-proxy)) | `0.1442s` | `1.9532s` | `2.4240s` | **16.81x** | **13.55x** | `17.30x` / `17.37x` | `25.53x` / `27.06x` |
| 2 | **Harbor PostgreSQL** ([`goharbor/harbor`](https://github.com/goharbor/harbor)) | `0.0471s` | `0.9496s` | `0.9895s` | **21.01x** | **20.16x** | `11.50x` / `11.47x` | `35.95x` / `37.17x` |
| 3 | **Grafana** ([`grafana/grafana`](https://github.com/grafana/grafana)) | `0.0526s` | `1.3045s` | `0.9047s` | **17.20x** | **24.80x** | — | `32.80x` / `76.77x` |
| 4 | **Selenium Grid** ([`SeleniumHQ/docker-selenium`](https://github.com/SeleniumHQ/docker-selenium)) | `0.0286s` | `1.0759s` | `0.7978s` | **27.90x** | **37.62x** | `18.43x` / `32.26x` | `36.30x` / `60.41x` |
| 5 | **OpenTelemetry** ([`open-telemetry/opentelemetry-demo`](https://github.com/open-telemetry/opentelemetry-demo)) | `0.0312s` | `0.3025s` | `0.4643s` | **14.88x** | **9.70x** | `12.54x` / `7.77x` | `18.03x` / `9.37x` |
| 6 | **Apache Airflow 3.0** ([`apache/airflow`](https://github.com/apache/airflow)) | `0.0283s` | `1.3997s` | `0.6262s` | **22.13x** | **49.46x** | `16.53x` / `31.68x` | `29.63x` / `68.65x` |
| 7 | **Confluent Platform** ([`confluentinc/cp-all-in-one`](https://github.com/confluentinc/cp-all-in-one)) | `0.0324s` | `1.4088s` | `0.8569s` | **26.45x** | **43.48x** | `20.98x` / `35.30x` | `36.40x` / `76.41x` |
| 8 | **Prometheus (Debezium)** ([`debezium/debezium-examples`](https://github.com/debezium/debezium-examples)) | `0.0247s` | `0.6741s` | `0.7560s` | **30.61x** | **27.29x** | — | `35.36x` / `38.87x` |
| 9 | **Elastic Stack (ELK)** ([`deviantony/docker-elk`](https://github.com/deviantony/docker-elk)) | `0.0240s` | `0.5263s` | `0.6858s` | **28.57x** | **21.93x** | — | `32.45x` / `30.10x` |
| 10 | **NGINX (Awesome Compose)** ([`docker/awesome-compose`](https://github.com/docker/awesome-compose)) | `0.0260s` | `0.6165s` | `0.7380s` | **28.38x** | **23.71x** | `17.98x` / `16.42x` | `31.46x` / `30.70x` |
| | **Totals / Geomeans** | **`0.4391s`** | **`10.2111s`** | **`9.2432s`** | **21.05x total / 22.72x geomean** | **23.25x total / 24.42x geomean** | **16.15x / 19.07x geomean** | **30.80x / 39.05x geomean** |

*(Projects without local `COPY` context files — `Grafana`, `Prometheus (Debezium)`, and `Elastic Stack` — execute `RUN`/`ENV` stages only, so 1-file incremental edit is marked `—`.)*

### End-to-End WAN Cold Pull + 3-Stage Build (All Caches Wiped)

With all local image and layer stores completely wiped prior to each run (`nginx-proxy/nginx-proxy` `Dockerfile.debian`, pulling `nginxproxy/docker-gen:0.18.0-debian`, `nginxproxy/forego:0.18.9-debian`, and `nginx:1.31.10` over WAN with parallel `FROM` resolution and cross-stage layer deduplication):

| Engine | End-to-End Pull + Build | `kiri-forge` Speedup |
|---|---:|---:|
| **Standalone `kiri-forge`** (`build --standalone`) | **`6.06s`** (`6.0635s`) | — |
| **Standalone BuildKit (`buildctl`)** | `11.20s` (`11.2031s`) | **1.85x faster** |
| **Docker Buildx (`--load`)** | `14.28s` (`14.2844s`) | **2.36x faster** |

---

## BuildKit Artifact Parity Suite (22 Additional Popular Repositories — 32 Total)

In addition to the 10-repository 3-way speed suite above, [`popular40.py`](popular40.py) verifies **full OCI image config + unpacked filesystem tree parity** (`0` missing/extra paths, `0` mode/symlink/SHA-256 mismatches across `125,052` total unpacked entries) between standalone `kiri-forge 0.1.0` and BuildKit `v0.35.1` across **22 additional mainstream repositories**:

- **Languages & Runtimes**: Node.js (`nodejs/docker-node`), Rust (`rust-lang/docker-rust`), Eclipse Temurin (`adoptium/containers`), .NET Runtime (`dotnet/dotnet-docker`), Amazon Corretto (`corretto/corretto-docker`), Julia (`docker-library/julia`)
- **Databases & Messaging**: MongoDB (`docker-library/mongo`), Apache Cassandra (`docker-library/cassandra`), Apache CouchDB (`apache/couchdb-docker`), Neo4j (`neo4j/docker-neo4j-publish`), Apache ZooKeeper (`31z4/zookeeper-docker`), Eclipse Mosquitto (`eclipse/mosquitto`)
- **Data, App Servers & Infrastructure**: Apache Flink (`apache/flink-docker`), Apache Spark (`apache/spark-docker`), Mattermost (`mattermost/mattermost`), SonarQube (`SonarSource/docker-sonarqube`), HAProxy (`docker-library/haproxy`), Apache Tomcat (`docker-library/tomcat`), Eclipse Jetty (`eclipse/jetty.docker`), Distribution Registry (`distribution/distribution-library-image`), Docker CLI (`docker-library/docker`), Liquibase (`liquibase/docker`)

---

## Benchmark Any Dockerfile (Your Own Project)

You can benchmark **any** Dockerfile either directly from your shell or automatically with `bench.py`.

### Option 1 — Standalone `kiri-forge` on Linux (Zero Kiri or Docker Daemon Needed)

`kiri-forge` runs standalone on Linux namespaces and overlayfs (`root` or unprivileged rootless user namespaces) without `dockerd`, `containerd`, `buildkitd`, or `kiri`:

```bash
# 1. Cold build (--no-cache): standalone kiri-forge vs buildctl vs docker buildx
time kiri-forge build --standalone --no-cache -t bench:forge .
time buildctl build --no-cache --frontend dockerfile.v0 --local context=. --local dockerfile=. --output type=oci,dest=/tmp/bench.tar
time docker buildx build --load --no-cache -t bench:buildx .

# 2. Warm cached rebuild
time kiri-forge build --standalone -t bench:forge .
time buildctl build --frontend dockerfile.v0 --local context=. --local dockerfile=. --output type=oci,dest=/tmp/bench.tar
time docker buildx build --load -t bench:buildx .

# Custom Dockerfile path (-f) or exporting a Docker-loadable tarball (-o type=docker)
time kiri-forge build --standalone --no-cache -f docker/Dockerfile -t bench:forge .
kiri-forge build --standalone -t my-app:latest -o type=docker,dest=/tmp/my-app.tar .
```

### Option 2 — Inside Kiri (`0.3.0+` on macOS, Linux, or Windows)

```bash
kiri builder use forge

# 1. Cold build (--no-cache): Kiri Forge vs Docker Buildx
time kiri build --builder forge --no-cache -t bench:forge .
time docker buildx build --load --no-cache -t bench:buildx .

# 2. Warm cached rebuild
time kiri build --builder forge -t bench:forge .
time docker buildx build --load -t bench:buildx .
```

### Option 3 — Automated Side-by-Side Table with `bench.py`

`bench.py` auto-detects standalone `kiri-forge` (on Linux) or `kiri` (`--engine standalone|kiri`), auto-detects `buildctl` and `docker buildx`, pre-warms base images fairly, runs in an isolated temporary copy (never modifying your working directory), and prints a formatted median speedup table:

```bash
# Benchmark any local project directory
python3 bench.py --context /path/to/your-project

# Custom Dockerfile, build args, or root standalone mode with buildkitd socket
python3 bench.py --context /path/to/your-project -f docker/Dockerfile --build-arg ENV=prod
python3 bench.py --engine standalone --sudo --buildkit-addr unix:///run/buildkit/buildkitd.sock --context /path/to/your-project

# Benchmark any GitHub repository directly
python3 bench.py --repo nginx-proxy/nginx-proxy -f Dockerfile.debian
python3 bench.py --repo SeleniumHQ/docker-selenium --subdir Distributor
```

---

## Run the Full 10-Dockerfile Benchmark Suite

Clone this repository and run `bench.py`:

```bash
git clone https://github.com/libracoder/kiri-forge-bench.git
cd kiri-forge-bench

# Auto-detects standalone kiri-forge (or kiri) + buildctl + docker buildx (3-run medians)
python3 bench.py

# Explicit standalone Linux 3-way run (root overlayfs + buildkitd + docker buildx)
python3 bench.py --engine standalone --sudo --with-buildctl always --with-buildx always
```

### Pinned Repositories in the Suite

| # | Project | Repository | Commit | Context / Dockerfile | Extra Build Args |
|---:|---|---|---|---|---|
| 1 | **nginx-proxy** | `nginx-proxy/nginx-proxy` | `ba03d10` | `Dockerfile.debian` | — |
| 2 | **Harbor PostgreSQL** | `goharbor/harbor` | `3cc8b5c` | `make/photon/db/Dockerfile` | `harbor_base_namespace=goharbor`, `harbor_base_image_version=v2.12.2` |
| 3 | **Grafana** | `grafana/grafana` | `ec29813` | `packaging/docker/custom/Dockerfile` | — |
| 4 | **Selenium Grid** | `SeleniumHQ/docker-selenium` | `f7a000a` | `Distributor/Dockerfile` | — |
| 5 | **OpenTelemetry** | `open-telemetry/opentelemetry-demo` | `10b10b7` | `src/image-provider/Dockerfile` | — |
| 6 | **Apache Airflow 3.0** | `apache/airflow` | `40cb51d` | `docker-stack-docs/docker-examples/extending/embedding-dags/Dockerfile` | — |
| 7 | **Confluent Platform** | `confluentinc/cp-all-in-one` | `4498186` | `Dockerfile` | — |
| 8 | **Prometheus (Debezium)** | `debezium/debezium-examples` | `d644806` | `db-activity-monitoring/debezium-prometheus/Dockerfile` | `PROMETHEUS_VERSION=v3.2.1` |
| 9 | **Elastic Stack (ELK)** | `deviantony/docker-elk` | `ae21fbe` | `extensions/curator/Dockerfile` | — |
| 10 | **NGINX (Awesome Compose)** | `docker/awesome-compose` | `503c0dc` | `nginx-nodejs-redis/nginx/Dockerfile` | — |

## License

Apache-2.0. See [LICENSE](LICENSE). The projects it builds keep their own licences.
