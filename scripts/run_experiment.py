#!/usr/bin/env python3
"""Runs data collection experiments and gathers every log into one folder.

    scripts/run_experiment.py CONFIG.toml [--dry-run] [--check-env] [--no-fetch]
                              [--out results] [--tag NAME]

Two kinds of configuration:

  [schedule]  one run with mixed plants and a replica schedule
              (replicas = [1, 2, 3, 2, 1], step_s = 20).
  [grid]      one run ("cell") per plant type x M x K, K fixed during the
              cell, like the original exp3.sh. Output in <tag>/<plant>/M<m>_K<k>/
              plus grid_summary.csv with one line per cell.

Each cell: scale the controller to 0, tag the controller and fastcollector
logs with EXP_NAME=<cell tag>, scale to the first replica count, wait until
ready (+ settle_s), start the plants, apply the schedule, wait for the plants.
Node logs are copied through a temporary DaemonSet: in grid mode after each
cell (scale to 0 so the controller pods flush their CSVs, then copy), since the
nodes keep them under /tmp; otherwise at the end. A failed cell is retried
(grid.retries, default 1) after its leftovers are removed. At the end:
run.json, and summary.json per cell.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import signal
import shutil
import subprocess
import sys
import threading
import time
import shlex
import tempfile

try:
    import tomllib                      # Python 3.11+
except ModuleNotFoundError:             # Python 3.10: pip install --user tomli
    import tomli as tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLANT_TYPES = ("car", "dc_motor", "tank")
FETCH_DS = "dataset-fetch"

FETCH_MANIFEST = """
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: {name}
  namespace: {ns}
  labels: {{app: {name}}}
spec:
  selector:
    matchLabels: {{app: {name}}}
  template:
    metadata:
      labels: {{app: {name}}}
    spec:
      # Control-plane nodes too, but not unreachable (NotReady) ones.
      tolerations: [{{key: node-role.kubernetes.io/control-plane, operator: Exists, effect: NoSchedule}}]
      terminationGracePeriodSeconds: 1
      containers:
      - name: fetch
        image: {image}
        command: ["sleep", "infinity"]
        volumeMounts: [{{name: data, mountPath: /data, readOnly: true}}]
      volumes:
      - name: data
        hostPath: {{path: {host_dir}, type: DirectoryOrCreate}}
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def utc_str(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%d %H:%M:%S.%f")


def log(msg: str) -> None:
    print(f"[{utc_now().strftime('%H:%M:%S')}] {msg}", flush=True)


class Kubectl:
    def __init__(self, context: str | None, namespace: str, dry_run: bool):
        self.base = ["kubectl"] + (["--context", context] if context else []) + ["-n", namespace]
        self.dry_run = dry_run

    def __call__(self, *args: str, check: bool = True, input: str | None = None,
                 mutating: bool = False, timeout: float | None = 120) -> str:
        cmd = self.base + list(args)
        if self.dry_run and mutating:
            log("dry-run: " + " ".join(cmd))
            return ""
        r = subprocess.run(cmd, capture_output=True, text=True, input=input, timeout=timeout)
        if check and r.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd)}\n{r.stderr.strip()}")
        return r.stdout


def percentile(sorted_vals: list[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    i = min(int(q * len(sorted_vals)), len(sorted_vals) - 1)
    return sorted_vals[i]


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def load_config(path: Path) -> dict:
    with open(path, "rb") as f:
        cfg = tomllib.load(f)

    cfg.setdefault("name", path.stem)
    k8s = cfg.setdefault("kubernetes", {})
    for k, v in {"context": None, "namespace": "default", "deployment": "fuzzy-ctrl-cpp",
                 "collector_daemonset": "fastcollector", "controller_label": "app=fuzzy-ctrl",
                 "node_data_dir": "/tmp/dataset", "fetch_image": "busybox:1.36",
                 "ready_timeout_s": 300, "flush_wait_s": 5,
                 "fetch_each_cell": "grid" in cfg}.items():
        k8s.setdefault(k, v)

    pl = cfg.setdefault("plants", {})
    for k, v in {"controller_url": "http://127.0.0.1:30005/control", "exp_type": 2,
                 "request_period_ms": 0, "keepalive": 0, "timeout_ms": 0, "log_every": 1,
                 "telemetry": 0}.items():
        pl.setdefault(k, v)
    # Optional per plant type: duration of each setpoint step (SETPOINT_STEP_S);
    # plants not listed keep their built-in profile.
    steps = pl.setdefault("setpoint_step_s", {})
    for p in steps:
        if p not in PLANT_TYPES:
            sys.exit(f"config: [plants.setpoint_step_s] unknown plant {p!r}")

    if "grid" in cfg:
        g = cfg["grid"]
        for key in ("plants", "M", "K"):
            if not g.get(key):
                sys.exit(f"config: [grid] needs {key} = [...]")
        for p in g["plants"]:
            if p not in PLANT_TYPES:
                sys.exit(f"config: unknown plant {p!r}")
        dur = {"car": 200, "dc_motor": 40, "tank": 200}
        dur.update(g.get("duration_s", {}))
        g["duration_s"] = dur
        g.setdefault("settle_s", 10)
        g.setdefault("cooldown_s", 5)
        g.setdefault("retries", 1)
    elif "schedule" in cfg:
        sc = cfg["schedule"]
        if not sc.get("replicas") or not sc.get("step_s"):
            sys.exit("config: [schedule] needs replicas = [...] and step_s")
        counts = {t: int(pl.get(t, 0)) for t in PLANT_TYPES}
        if sum(counts.values()) <= 0:
            sys.exit("config: [plants] needs at least one of car, dc_motor, tank > 0")
        pl["counts"] = counts
        sc.setdefault("warmup_s", 0)
        sc.setdefault("settle_s", 0)
    else:
        sys.exit("config: needs a [schedule] or a [grid] section")
    return cfg


def make_cells(cfg: dict, tag: str) -> list[dict]:
    """One dict per run: plant counts, replica schedule, duration, tag, folder."""
    if "grid" in cfg:
        g = cfg["grid"]
        cells = []
        for p in g["plants"]:
            for m in g["M"]:
                for k in g["K"]:
                    d = float(g["duration_s"][p])
                    cells.append({
                        "plant": p, "M": int(m), "K": int(k),
                        "counts": {t: (int(m) if t == p else 0) for t in PLANT_TYPES},
                        "replicas": [int(k)], "step_s": d, "warmup_s": 0.0,
                        "settle_s": float(g["settle_s"]), "duration_s": d,
                        "tag": f"{tag}_{p}_M{m}_K{k}", "dir": f"{p}/M{m}_K{k}",
                    })
        return cells
    sc, counts = cfg["schedule"], cfg["plants"]["counts"]
    reps = [int(r) for r in sc["replicas"]]
    return [{
        "plant": "+".join(t for t in PLANT_TYPES if counts[t]), "M": sum(counts.values()),
        "K": max(reps), "counts": counts, "replicas": reps, "step_s": float(sc["step_s"]),
        "warmup_s": float(sc["warmup_s"]), "settle_s": float(sc["settle_s"]),
        "duration_s": float(sc["warmup_s"]) + float(sc["step_s"]) * len(reps),
        "tag": tag, "dir": ".",
    }]


# ---------------------------------------------------------------------------
# Cluster
# ---------------------------------------------------------------------------


def git_info() -> dict:
    def g(*a):
        return subprocess.run(["git", "-C", str(REPO)] + list(a), capture_output=True, text=True).stdout.strip()
    return {"commit": g("rev-parse", "HEAD"), "dirty": bool(g("status", "--porcelain", "--untracked-files=no"))}


def cluster_info(kc: Kubectl, cfg: dict) -> dict:
    k8s = cfg["kubernetes"]
    nodes = json.loads(kc("get", "nodes", "-o", "json"))
    dep = json.loads(kc("get", "deployment", k8s["deployment"], "-o", "json"))
    ds = json.loads(kc("get", "daemonset", k8s["collector_daemonset"], "-o", "json"))
    c = dep["spec"]["template"]["spec"]["containers"][0]
    return {
        "nodes": [{
            "name": n["metadata"]["name"],
            "roles": [l.split("/")[-1] for l in n["metadata"]["labels"] if l.startswith("node-role")],
            "kubelet": n["status"]["nodeInfo"]["kubeletVersion"],
            "cpu": n["status"]["capacity"].get("cpu"),
            "memory": n["status"]["capacity"].get("memory"),
        } for n in nodes["items"]],
        "controller_image": c["image"],
        "controller_resources": c.get("resources", {}),
        "collector_image": ds["spec"]["template"]["spec"]["containers"][0]["image"],
    }


def deployment_status(kc: Kubectl, cfg: dict) -> dict:
    out = kc("get", "deployment", cfg["kubernetes"]["deployment"], "-o",
             "jsonpath={.spec.replicas} {.status.replicas} {.status.readyReplicas} "
             "{.status.availableReplicas} {.status.updatedReplicas}", timeout=10)
    vals = [int(x) if x else 0 for x in (out.split(" ") + [""] * 5)[:5]]
    return dict(zip(("spec", "replicas", "ready", "available", "updated"), vals))


def wait_ready(kc: Kubectl, cfg: dict, replicas: int) -> None:
    """Until the Deployment has exactly `replicas` ready pods and no pod is
    terminating, and the collector DaemonSet is rolled out."""
    k8s = cfg["kubernetes"]
    if kc.dry_run:
        return
    t = k8s["ready_timeout_s"]
    kc("rollout", "status", f"daemonset/{k8s['collector_daemonset']}", f"--timeout={t}s", timeout=t + 10)
    deadline = time.time() + t
    while time.time() < deadline:
        st = deployment_status(kc, cfg)
        pods = kc("get", "pods", "-l", k8s["controller_label"], "-o",
                  "jsonpath={range .items[*]}{.metadata.name}{\"\\n\"}{end}")
        n_pods = sum(1 for l in pods.splitlines() if l.strip())
        if st["ready"] == replicas and st["updated"] == replicas and n_pods == replicas:
            return
        time.sleep(1)
    raise RuntimeError(f"controller not ready with {replicas} replicas after {t} s")


def scale(kc: Kubectl, cfg: dict, replicas: int) -> None:
    kc("scale", f"deployment/{cfg['kubernetes']['deployment']}", f"--replicas={replicas}", mutating=True)


def prepare_cell(kc: Kubectl, cfg: dict, cell: dict) -> None:
    """Scale to 0 (old pods flush their logs), tag, scale to the first value."""
    k8s = cfg["kubernetes"]
    scale(kc, cfg, 0)
    wait_ready(kc, cfg, 0)
    # EXP_PREPARED changes every time, so the collector restarts and opens new
    # files even when EXP_NAME is unchanged (retried or resumed cell).
    kc("set", "env", f"daemonset/{k8s['collector_daemonset']}", f"EXP_NAME={cell['tag']}",
       f"EXP_PREPARED={int(time.time())}", mutating=True)
    kc("set", "env", f"deployment/{k8s['deployment']}", f"EXP_NAME={cell['tag']}", mutating=True)
    first = cell["replicas"][0]
    scale(kc, cfg, first)
    wait_ready(kc, cfg, first)


# ---------------------------------------------------------------------------
# One cell
# ---------------------------------------------------------------------------


class StatusPoller(threading.Thread):
    """Writes the Deployment status once per second."""

    def __init__(self, kc: Kubectl, cfg: dict, path: Path):
        super().__init__(daemon=True)
        self.kc, self.cfg, self.path = kc, cfg, path
        self.stop = threading.Event()

    def run(self) -> None:
        with open(self.path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["TimestampFormat_us", "Timestamp_us", "spec_replicas", "replicas",
                        "ready", "available", "updated"])
            next_t = time.time()
            while not self.stop.is_set():
                now = utc_now()
                try:
                    st = deployment_status(self.kc, self.cfg)
                    w.writerow([utc_str(now), int(now.timestamp() * 1e6), st["spec"], st["replicas"],
                                st["ready"], st["available"], st["updated"]])
                    f.flush()
                except Exception as e:
                    log(f"status poll failed: {e}")
                next_t += 1.0
                self.stop.wait(max(0.0, next_t - time.time()))


class Generators:
    """Machines that run the plants: "local" and/or ssh hosts, assigned
    round-robin (client i -> hosts[(i-1) % n]). Remote plants run from
    bin_dir (relative to the remote home or absolute) and write to
    work_dir/<cell tag>/; the files are copied back after the cell and removed
    there. ssh connections are multiplexed (one TCP connection per host)."""

    def __init__(self, cfg: dict):
        g = cfg.get("generators", {})
        self.hosts = list(g.get("hosts", ["local"]))
        self.bin_dir = g.get("bin_dir", "k8s_control_system/plants/bin")
        self.work_dir = g.get("work_dir", "/tmp/exp_plants")
        self.ctl = tempfile.mkdtemp(prefix="exp_ssh_")
        self.remote = [h for h in self.hosts if h != "local"]

    def ssh(self, host: str) -> list[str]:
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ControlMaster=auto",
                "-o", f"ControlPath={self.ctl}/%C", "-o", "ControlPersist=600", host]

    def run(self, host: str, command: str, check: bool = True, timeout: float = 60) -> str:
        r = subprocess.run(self.ssh(host) + [command], capture_output=True, text=True, timeout=timeout)
        if check and r.returncode != 0:
            raise RuntimeError(f"ssh {host} {command!r}: {r.stderr.strip() or r.returncode}")
        return r.stdout

    def check(self, needed: set[str]) -> dict:
        """Verifies every host and returns its hostname and plant binaries."""
        info = {}
        for h in self.hosts:
            if h == "local":
                missing = [t for t in needed if not (REPO / "plants" / "bin" / t).exists()]
                info[h] = {"hostname": os.uname().nodename}
            else:
                out = self.run(h, "hostname; mkdir -p " + shlex.quote(self.work_dir) + "; " +
                               "; ".join(f"test -x {shlex.quote(self.bin_dir)}/{t} || echo MISSING {t}"
                                         for t in sorted(needed)))
                lines = out.split()
                missing = [lines[k + 1] for k, w in enumerate(lines) if w == "MISSING"]
                info[h] = {"hostname": lines[0] if lines else h}
            if missing:
                raise RuntimeError(f"{h}: plant binaries missing in "
                                   f"{'plants/bin' if h == 'local' else self.bin_dir}: {missing}")
        return info

    def start(self, host: str, ptype: str, exp_type: int, env: dict, stem: str, tag: str,
              plant_dir: Path) -> subprocess.Popen:
        if host == "local":
            out = open(plant_dir / f"{stem}.log", "w")
            return subprocess.Popen(
                [str(REPO / "plants" / "bin" / ptype), str(exp_type), str(plant_dir / f"{stem}.csv")],
                env=dict(os.environ, **env), stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        d = f"{self.work_dir}/{tag}"
        cmd = (f"mkdir -p {shlex.quote(d)} && cd ~ && exec env "
               + " ".join(f"{k}={shlex.quote(str(v))}" for k, v in env.items())
               + f" {shlex.quote(self.bin_dir)}/{ptype} {exp_type} {shlex.quote(d)}/{stem}.csv"
               + f" > {shlex.quote(d)}/{stem}.log 2>&1")
        return subprocess.Popen(self.ssh(host) + [cmd], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    def start_remote(self, host: str, plants: list[tuple[str, int, dict, str]], tag: str) -> subprocess.Popen:
        """Starts all plants of a cell on one remote host through a single ssh
        session: one ssh per plant hits the host's sshd limits (MaxSessions on
        the shared connection, then MaxStartups) and some plants never start.
        The script comes on stdin (`bash -s`), so only the plants' command
        lines hold the cell's path. Each plant writes its exit code to
        <stem>.exit; the ssh process ends when every plant has ended."""
        d = shlex.quote(f"{self.work_dir}/{tag}")
        lines = ["set -u", f"mkdir -p {d}", "cd ~"]
        for ptype, exp_type, env, stem in plants:
            lines.append("( env " + " ".join(f"{k}={shlex.quote(str(v))}" for k, v in env.items())
                         + f" {shlex.quote(self.bin_dir)}/{ptype} {exp_type} {d}/{stem}.csv"
                         + f" > {d}/{stem}.log 2>&1; echo $? > {d}/{stem}.exit ) &")
        lines.append("wait")
        p = subprocess.Popen(self.ssh(host) + ["bash -s"], stdin=subprocess.PIPE, text=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        p.stdin.write("\n".join(lines) + "\n")
        p.stdin.close()
        return p

    def running(self, host: str, tag: str) -> int:
        """Number of plants of a cell running on a remote host."""
        out = self.run(host, f"pgrep -f {self._pattern(tag)} | wc -l", check=False)
        return int(out.strip() or 0)

    def _pattern(self, tag: str) -> str:
        # "[/]tmp/..." matches the plants' command lines but not the remote
        # shell running pkill/pgrep, whose own command line holds "[/]".
        d = f"{self.work_dir}/{tag}/"
        return shlex.quote(f"[{d[0]}]{d[1:]}")

    def stop(self, host: str, tag: str) -> None:
        if host != "local":
            self.run(host, f"pkill -TERM -f {self._pattern(tag)} || true", check=False)

    def reap(self, host: str, tag: str, grace_s: int = 20) -> None:
        """Waits until no plant of the cell runs on host (SIGKILL after grace_s).
        A plant stuck in a long TCP connect only sees SIGTERM when curl returns."""
        pat = self._pattern(tag)
        self.run(host, f"for i in $(seq {grace_s * 2}); do pgrep -f {pat} >/dev/null || exit 0; sleep 0.5; done; "
                       f"pkill -KILL -f {pat}; sleep 1", check=False, timeout=grace_s + 30)

    def cleanup(self, tag: str) -> None:
        """Stops leftover plants of a cell and removes their remote files
        (before a retry or a resumed cell)."""
        for h in self.remote:
            self.stop(h, tag)
            self.reap(h, tag)
            self.run(h, f"rm -rf {shlex.quote(self.work_dir + '/' + tag)}", check=False)

    def collect(self, tag: str, plant_dir: Path) -> None:
        """Copies the remote CSVs and logs of a cell and removes them remotely."""
        for h in self.remote:
            self.reap(h, tag)
            d = f"{self.work_dir}/{tag}"
            tar = subprocess.Popen(self.ssh(h) + [f"mkdir -p {shlex.quote(d)} && tar cf - -C {shlex.quote(d)} ."], stdout=subprocess.PIPE)
            subprocess.run(["tar", "xf", "-", "-C", str(plant_dir)], stdin=tar.stdout, check=True)
            if tar.wait() != 0:
                raise RuntimeError(f"{h}: copying {d} failed")
            self.run(h, f"rm -rf {shlex.quote(d)}")

    def close(self) -> None:
        for h in self.remote:
            subprocess.run(self.ssh(h)[:-1] + ["-O", "exit", h], capture_output=True)
        shutil.rmtree(self.ctl, ignore_errors=True)


def start_plants(cfg: dict, gens: Generators, cell: dict, plant_dir: Path) -> list[tuple]:
    pl = cfg["plants"]
    env = dict(CONTROLLER_URL=pl["controller_url"],
               REQUEST_PERIOD_MS=str(pl["request_period_ms"]),
               DURATION_S=str(cell["duration_s"]),
               HTTP_KEEPALIVE=str(pl["keepalive"]),
               HTTP_TIMEOUT_MS=str(pl["timeout_ms"]),
               LOG_EVERY=str(pl["log_every"]),
               TELEMETRY=str(pl["telemetry"]))
    procs, client = [], 0
    remote: dict[str, list] = {}
    for ptype in PLANT_TYPES:
        for _ in range(cell["counts"][ptype]):
            client += 1
            host = gens.hosts[(client - 1) % len(gens.hosts)]
            stem = f"res_{ptype}_M{cell['M']}_K{cell['K']}_EXP{pl['exp_type']}_client{client}"
            penv = dict(env, CLIENT_ID=stem)
            if ptype in pl.get("setpoint_step_s", {}):
                penv["SETPOINT_STEP_S"] = str(pl["setpoint_step_s"][ptype])
            if host == "local":
                procs.append((stem, host, gens.start(host, ptype, pl["exp_type"], penv,
                                                     stem, cell["tag"], plant_dir)))
            else:
                remote.setdefault(host, []).append((ptype, pl["exp_type"], penv, stem))
    for host, plants in remote.items():
        p = gens.start_remote(host, plants, cell["tag"])
        procs += [(stem, host, p) for *_, stem in plants]
    return procs


def check_started(gens: Generators, procs: list[tuple], tag: str, timeout_s: float = 15) -> None:
    """Raises unless every remote plant of the cell is running."""
    want: dict[str, int] = {}
    for _, h, _ in procs:
        if h != "local":
            want[h] = want.get(h, 0) + 1
    deadline = time.time() + timeout_s
    while want:
        got = {h: gens.running(h, tag) for h in want}
        if all(got[h] >= n for h, n in want.items()):
            return
        if time.time() > deadline:
            raise RuntimeError("plants not started: " + ", ".join(
                f"{h} {got[h]} of {n}" for h, n in want.items() if got[h] < n))
        time.sleep(1)


def run_schedule(kc: Kubectl, cfg: dict, cell: dict, t0: float, path: Path, abort: threading.Event) -> None:
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["TimestampFormat_us", "Timestamp_us", "t_s", "step", "replicas"])
        for i, reps in enumerate(cell["replicas"]):
            at = t0 + cell["warmup_s"] + i * cell["step_s"]
            while not abort.is_set() and time.time() < at:
                abort.wait(min(0.2, at - time.time()))
            if abort.is_set():
                return
            now = utc_now()
            if i > 0:
                scale(kc, cfg, reps)
                log(f"  step {i}: {reps} replica(s)")
            w.writerow([utc_str(now), int(now.timestamp() * 1e6), round(time.time() - t0, 3), i, reps])
            f.flush()


def wait_plants(procs, gens: Generators, tag: str, deadline: float, abort: threading.Event) -> None:
    while time.time() < deadline and not abort.is_set():
        if all(p.poll() is not None for _, _, p in procs):
            return
        time.sleep(0.5)
    for host in {h for _, h, p in procs if p.poll() is None}:
        gens.stop(host, tag)
    for _, h, p in procs:
        if h == "local" and p.poll() is None:
            p.send_signal(signal.SIGTERM)
    for _, _, p in procs:
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()


def run_cell(kc: Kubectl, cfg: dict, gens: Generators, cell: dict, cell_dir: Path,
             abort: threading.Event) -> dict:
    (cell_dir / "plants").mkdir(parents=True, exist_ok=True)
    info = {k: cell[k] for k in ("tag", "plant", "M", "K", "replicas", "step_s", "warmup_s",
                                 "settle_s", "duration_s", "counts")}
    log(f"cell {cell['tag']}: M={cell['M']} replicas={cell['replicas']} for {cell['duration_s']:g} s")
    poller = None
    # Node log files of this attempt are named with a start time after this.
    info["prepare_utc"] = utc_str(utc_now())
    try:
        prepare_cell(kc, cfg, cell)
        if cell["settle_s"]:
            abort.wait(cell["settle_s"])
        if abort.is_set():
            info["status"] = "aborted"
            return info
        poller = StatusPoller(kc, cfg, cell_dir / "deployment_status.csv")
        poller.start()
        info["start_utc"] = utc_str(utc_now())
        t0 = time.time()
        procs = start_plants(cfg, gens, cell, cell_dir / "plants")
        check_started(gens, procs, cell["tag"])
        sched = threading.Thread(target=run_schedule,
                                 args=(kc, cfg, cell, t0, cell_dir / "scale_actions.csv", abort))
        sched.start()
        wait_plants(procs, gens, cell["tag"], t0 + cell["duration_s"] + 30, abort)
        sched.join()
        info["end_utc"] = utc_str(utc_now())
        info["plant_hosts"] = {s: h for s, h, _ in procs}
        gens.collect(cell["tag"], cell_dir / "plants")
        codes = {}
        for stem, h, p in procs:
            f = cell_dir / "plants" / f"{stem}.exit"
            if h == "local":
                codes[stem] = p.returncode
            elif f.exists() and f.read_text().strip():
                codes[stem] = int(f.read_text().strip())
                f.unlink()
            else:
                codes[stem] = None     # killed before it could exit (timeout or abort)
        info["plant_exit_codes"] = codes
        info["status"] = "aborted" if abort.is_set() else "finished"
    except Exception as e:
        info["status"] = f"error: {e}"
        log(f"error: {e}")
    finally:
        if poller:
            poller.stop.set()
            poller.join()
    return info


# ---------------------------------------------------------------------------
# Fetch node logs
# ---------------------------------------------------------------------------


FILE_TIME = re.compile(r"_(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)_Exp_")


class NodeFetcher:
    """Copies node log files (*_Exp_<cell tag>_*) into <cell dir>/nodes/<node>/
    through a DaemonSet that mounts node_data_dir read-only. Files started
    before the cell's last attempt (left by a failed attempt) are skipped."""

    def __init__(self, kc: Kubectl, cfg: dict):
        self.kc, self.cfg = kc, cfg
        self.started = False
        self.warned: set[str] = set()   # nodes already reported as not copied

    def start(self) -> None:
        k8s = self.cfg["kubernetes"]
        self.kc("apply", "-f", "-", mutating=True, input=FETCH_MANIFEST.format(
            name=FETCH_DS, ns=k8s["namespace"], image=k8s["fetch_image"], host_dir=k8s["node_data_dir"]))
        self.started = True

    def stop(self) -> None:
        if self.started:
            self.kc("delete", "daemonset", FETCH_DS, "--wait=false", check=False, mutating=True)
            self.started = False

    def _pods(self) -> list[list[str]]:
        """Fetch pods once all those on Ready nodes run (max 120 s)."""
        deadline = time.time() + 120
        while True:
            lines = self.kc("get", "nodes", "-o", "jsonpath={range .items[*]}{.metadata.name} "
                            "{.status.conditions[?(@.type==\"Ready\")].status}{\"\\n\"}{end}").split("\n")
            ready = {l.split()[0] for l in lines if l.endswith(" True")}
            out = self.kc("get", "pods", "-l", f"app={FETCH_DS}", "-o",
                          "jsonpath={range .items[*]}{.metadata.name} {.spec.nodeName} {.status.phase}{\"\\n\"}{end}")
            pods = [l.split() for l in out.splitlines() if len(l.split()) == 3]
            if pods and all(ph == "Running" for _, nd, ph in pods if nd in ready) or time.time() > deadline:
                return pods
            time.sleep(2)

    def _copy(self, pod: str, files: list[str], dest: Path) -> None:
        """Copies files from a fetch pod (gzip-compressed tar over kubectl exec)."""
        tar = subprocess.Popen(self.kc.base + ["exec", pod, "--", "tar", "czf", "-", "-C", "/data"] + files,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        x = subprocess.run(["tar", "xzf", "-", "-C", str(dest)], stdin=tar.stdout, capture_output=True, text=True)
        rc = tar.wait()
        if x.returncode or rc:
            raise RuntimeError(f"tar from {pod}: {x.stderr.strip() or rc}")

    def fetch(self, tag: str, cells: list[dict], infos: dict, out_dir: Path) -> dict:
        """Copies the files of `cells`; infos maps a cell tag to its run info
        (for prepare_utc). A cell whose copy fails gets fetch_error in its info
        (the other cells are still copied); a successful copy clears it.
        Returns the number of files per node."""
        if not self.started:
            self.start()
        copied: dict[str, int] = {}
        failed: dict[str, str] = {}
        for pod, node, phase in self._pods():
            if phase != "Running":
                if node not in self.warned:
                    log(f"warning: fetch pod on {node} is {phase}; its logs are not copied "
                        "(reported once per node)")
                    self.warned.add(node)
                continue
            try:
                files = [f.removeprefix("/data/") for f in
                         self.kc("exec", pod, "--", "find", "/data", "-type", "f", "-name", f"*_Exp_{tag}*").split()]
            except Exception as e:
                # Node lost after the pod started: its cells stay to be copied.
                log(f"warning: cannot list the logs on {node}: {str(e).splitlines()[-1]}")
                for cell in cells:
                    failed.setdefault(cell["tag"], f"{node}: not reachable")
                continue
            for cell in cells:
                since = infos.get(cell["tag"], {}).get("prepare_utc")
                # The name holds the start time in whole seconds; 2 s covers
                # truncation and clock offsets between the nodes.
                since = (dt.datetime.strptime(since[:19], "%Y-%m-%d %H:%M:%S")
                         - dt.timedelta(seconds=2)).strftime("%Y-%m-%d_%H-%M-%S") if since else ""
                mine = [f for f in files if f"_Exp_{cell['tag']}_" in f
                        and (m := FILE_TIME.search(f)) and m.group(1) >= since]
                if not mine:
                    continue
                dest = out_dir / cell["dir"] / "nodes" / node
                dest.mkdir(parents=True, exist_ok=True)
                # kubectl exec sometimes cuts a long stream: retry.
                for attempt in range(3):
                    try:
                        self._copy(pod, mine, dest)
                        copied[node] = copied.get(node, 0) + len(mine)
                        break
                    except Exception as e:
                        log(f"  copy of {cell['tag']} from {node} failed (attempt {attempt + 1}): {e}")
                        if attempt == 2:
                            failed[cell["tag"]] = f"{node}: {e}"
                        else:
                            time.sleep(5)
        for cell in cells:
            info = infos.setdefault(cell["tag"], {})
            if cell["tag"] in failed:
                info["fetch_error"] = failed[cell["tag"]]
            else:
                info.pop("fetch_error", None)
        return copied


def flush_controller(kc: Kubectl, cfg: dict) -> None:
    """Scale to 0 so the controller pods write and close their CSVs."""
    scale(kc, cfg, 0)
    wait_ready(kc, cfg, 0)
    time.sleep(cfg["kubernetes"]["flush_wait_s"])


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def summarize_cell(cell_dir: Path, info: dict) -> dict:
    rtt, plants = [], {}
    ok_total = fail_total = 0
    iae_sum = 0.0
    for p in sorted((cell_dir / "plants").glob("*.csv")):
        rows = ok = 0
        iae = 0.0
        prev_t = t_first = None
        with open(p, newline="") as f:
            for r in csv.DictReader(f):
                if None in r.values() or None in r:   # truncated last line of a killed plant
                    continue
                rows += 1
                t = float(r["t"])
                sp = abs(float(r["setpoint"])) or 1.0
                en = abs(float(r["error"])) / sp
                if prev_t is not None:
                    iae += en * (t - prev_t)     # error held between samples
                else:
                    t_first = t
                prev_t = t
                if r["ok"] == "1":
                    ok += 1
                    rtt.append(float(r["requestDelay"]))
        span = (prev_t - t_first) if prev_t is not None and t_first is not None else 0
        plants[p.stem] = {"rows": rows, "ok": ok, "mean_abs_err_norm": iae / span if span else None}
        ok_total += ok
        fail_total += rows - ok
        if span:
            iae_sum += iae / span
    rtt.sort()
    n_pl = len(plants)

    ctrl_rows, ctrl_pods, handler = 0, 0, []
    for p in sorted((cell_dir / "nodes").glob("*/fuzzy-ctrl/*.csv")):
        ctrl_pods += 1
        with open(p, newline="") as f:
            for r in csv.DictReader(f):
                ctrl_rows += 1
                handler.append(float(r["Handler_us"]))
    handler.sort()

    # fastcollector rows hold per-sample deltas: sum them over the plants' run.
    def us(t):
        return dt.datetime.strptime(t, "%Y-%m-%d %H:%M:%S.%f").replace(
            tzinfo=dt.timezone.utc).timestamp() * 1e6 if t else None
    t_start, t_end = us(info.get("start_utc")), us(info.get("end_utc"))
    cpu_us = thr_us = 0
    cpu_pods = set()
    for p in sorted((cell_dir / "nodes").glob("*/fastcollector/Pod_CPU_*.csv")):
        with open(p, newline="") as f:
            for r in csv.DictReader(f):
                ts = int(r["Timestamp_us"])
                if t_start and (ts < t_start or (t_end and ts > t_end)):
                    continue
                cpu_pods.add(r["Pod"])
                cpu_us += int(r["CPU_usage_us"])
                thr_us += int(r["CPU_throttled_us"])
    cpu_s, thr_s = cpu_us / 1e6, thr_us / 1e6
    cpu = cpu_pods

    dur = info.get("duration_s") or 0
    s = {
        "tag": info["tag"], "plant": info["plant"], "M": info["M"], "K": info["K"],
        "status": info.get("status"), "duration_s": dur,
        "requests": ok_total + fail_total, "ok": ok_total, "failed": fail_total,
        "throughput_rps": round(ok_total / dur, 1) if dur else None,
        "per_plant_rps": round(ok_total / dur / n_pl, 1) if dur and n_pl else None,
        "rtt_mean_ms": round(sum(rtt) / len(rtt), 3) if rtt else None,
        "rtt_p50_ms": percentile(rtt, 0.50), "rtt_p95_ms": percentile(rtt, 0.95),
        "rtt_p99_ms": percentile(rtt, 0.99), "rtt_max_ms": rtt[-1] if rtt else None,
        "mean_abs_err_norm": round(iae_sum / n_pl, 4) if n_pl else None,
        "controller_rows": ctrl_rows, "controller_pods": ctrl_pods,
        "handler_p95_us": percentile(handler, 0.95),
        "cpu_s": round(cpu_s, 2), "cpu_throttled_s": round(thr_s, 2),
        "cpu_cores_mean": round(cpu_s / dur, 3) if dur else None,
        "plants": plants,
    }
    w = []
    want = info.get("M")
    if want and n_pl != want:
        w.append(f"{n_pl} plant log(s) for M={want}")
    bad = {k.rsplit("_", 1)[-1]: v for k, v in (info.get("plant_exit_codes") or {}).items() if v != 0}
    if bad:
        w.append(f"plant exit codes {bad}")
    if ctrl_pods and ctrl_rows != ok_total:
        w.append(f"controller rows ({ctrl_rows}) != plant ok replies ({ok_total})")
    if fail_total:
        w.append(f"{fail_total} failed request(s)")
    if not ctrl_pods:
        w.append("no controller log")
    if not cpu:
        w.append("no fastcollector CPU log")
    s["warnings"] = w
    return s


GRID_COLUMNS = ["plant", "M", "K", "status", "duration_s", "requests", "ok", "failed", "throughput_rps",
                "per_plant_rps", "rtt_mean_ms", "rtt_p50_ms", "rtt_p95_ms", "rtt_p99_ms", "rtt_max_ms",
                "mean_abs_err_norm", "controller_rows", "controller_pods", "handler_p95_us", "cpu_s",
                "cpu_cores_mean", "cpu_throttled_s", "warnings"]


# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("config", type=Path)
    ap.add_argument("--out", type=Path, default=REPO / "results")
    ap.add_argument("--tag", help="run tag (default <name>_<UTC time>)")
    ap.add_argument("--dry-run", action="store_true", help="list the cells and kubectl changes; start nothing")
    ap.add_argument("--check-env", action="store_true", help="run scripts/check_env.sh --role gen first")
    ap.add_argument("--no-fetch", action="store_true", help="do not copy node logs at the end")
    ap.add_argument("--fetch-only", action="store_true",
                    help="CONFIG is a results folder: copy the node logs of the cells whose copy "
                         "failed or is missing (all with --all), then summarize")
    ap.add_argument("--all", action="store_true", help="with --fetch-only: copy every cell again")
    ap.add_argument("--resume", action="store_true",
                    help="CONFIG is a results folder: run its unfinished cells under the same tag")
    ap.add_argument("--summarize", action="store_true",
                    help="CONFIG is a results folder: only recompute summary.json and grid_summary.csv")
    args = ap.parse_args()

    if args.summarize or args.fetch_only:
        out_dir = args.config
        with open(out_dir / "run.json") as f:
            run = json.load(f)
        cells = make_cells(run["config"], run["tag"])
        if args.fetch_only:
            k8s = run["config"]["kubernetes"]
            kc = Kubectl(k8s["context"], k8s["namespace"], False)
            infos = {i["tag"]: i for i in run["cells"]}
            # Only cells not copied yet or whose copy failed, unless --all.
            done = [c for c in cells if c["tag"] in infos and (
                args.all or "node_files" not in infos[c["tag"]] or "fetch_error" in infos[c["tag"]])]
            log(f"copying the node logs of {len(done)} cell(s)")
            fetcher = NodeFetcher(kc, run["config"])
            try:
                fetcher.fetch(run["tag"], done, infos, out_dir)
            finally:
                fetcher.stop()
            for c in done:
                infos[c["tag"]].setdefault("node_files", {})
            run.pop("fetch_error", None)
            bad = [c["tag"] for c in done if "fetch_error" in infos[c["tag"]]]
            log(f"copy failed for {len(bad)} cell(s): {bad}" if bad else "all copied")
            with open(out_dir / "run.json", "w") as f:
                json.dump(run, f, indent=2, default=str)
        write_summaries(out_dir, run, cells)
        return 0

    prev = None
    if args.resume:
        with open(args.config / "run.json") as f:
            prev = json.load(f)
        cfg, tag = prev["config"], prev["tag"]
        prev["cells"] = [c for c in prev["cells"] if c.get("status") == "finished"]
        finished = {c["tag"] for c in prev["cells"]}
        all_cells = make_cells(cfg, tag)
        cells = [c for c in all_cells if c["tag"] not in finished]
        if not cells:
            sys.exit("nothing to resume: every cell finished")
    else:
        cfg = load_config(args.config)
        tag = args.tag or f"{cfg['name']}_{utc_now().strftime('%Y%m%dT%H%M%SZ')}"
        all_cells = cells = make_cells(cfg, tag)
    k8s = cfg["kubernetes"]
    kc = Kubectl(k8s["context"], k8s["namespace"], args.dry_run)

    needed = {t for c in cells for t in PLANT_TYPES if c["counts"][t]}
    gens = Generators(cfg)
    try:
        gen_info = gens.check(needed)
    except Exception as e:
        gens.close()
        sys.exit(f"generators: {e}")
    log("generators: " + ", ".join(f"{h} ({i['hostname']})" for h, i in gen_info.items()))
    if args.check_env:
        hosts = gens.remote
        if "local" in gens.hosts or not hosts:
            hosts = []    # check_env.sh without hosts checks this machine
        if subprocess.run([str(REPO / "scripts" / "check_env.sh"), "--role", "gen"] + hosts).returncode:
            gens.close()
            sys.exit("check_env failed")

    total_s = sum(c["duration_s"] + c["settle_s"] for c in cells)
    log(f"run {tag}: {len(cells)} cell(s), about {total_s / 60:.0f} min of plants + cluster setup")
    if args.dry_run:
        for c in cells:
            log(f"  {c['tag']}: counts={c['counts']} replicas={c['replicas']} {c['duration_s']:g} s")
        prepare_cell(kc, cfg, cells[0])
        gens.close()
        return 0

    if prev:
        out_dir = args.config
        run = prev
        run.setdefault("resumed", []).append({"utc": utc_str(utc_now()), "git": git_info(),
                                              "cluster": cluster_info(kc, cfg), "cells": len(cells)})
        log(f"resuming {tag}: {len(cells)} unfinished cell(s)")
    else:
        out_dir = args.out / tag
        if out_dir.exists():
            sys.exit(f"{out_dir} already exists")
        out_dir.mkdir(parents=True)
        shutil.copy(args.config, out_dir / "config.toml")
        run = {"tag": tag, "config": cfg, "git": git_info(), "generators": gen_info,
               "orchestrator": os.uname().nodename,
               "cluster": cluster_info(kc, cfg), "start_utc": utc_str(utc_now()), "cells": []}

    def write_run():
        with open(out_dir / "run.json", "w") as f:
            json.dump(run, f, indent=2, default=str)

    abort = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: abort.set())
    signal.signal(signal.SIGTERM, lambda *_: abort.set())

    cooldown = cfg.get("grid", {}).get("cooldown_s", 0)
    retries = int(cfg.get("grid", {}).get("retries", 0))
    per_cell = bool(k8s.get("fetch_each_cell")) and not args.no_fetch
    fetcher = NodeFetcher(kc, cfg)
    failed_in_row = 0
    for i, cell in enumerate(cells):
        if abort.is_set():
            break
        for attempt in range(retries + 1):
            if prev or attempt:
                # Leftovers of a failed attempt (or of the interrupted run).
                gens.cleanup(cell["tag"])
                shutil.rmtree(out_dir / cell["dir"], ignore_errors=True)
            info = run_cell(kc, cfg, gens, cell, out_dir / cell["dir"], abort)
            info["attempts"] = attempt + 1
            if not str(info["status"]).startswith("error") or abort.is_set() or attempt == retries:
                break
            log(f"retrying {cell['tag']} in 30 s")
            abort.wait(30)
        if per_cell and info["status"] == "finished":
            try:
                flush_controller(kc, cfg)
                info["node_files"] = fetcher.fetch(tag, [cell], {cell["tag"]: info}, out_dir)
                log(f"  node logs: {sum(info['node_files'].values())} file(s)"
                    + (f"; copy failed: {info['fetch_error']}" if "fetch_error" in info else ""))
            except Exception as e:
                info["fetch_error"] = str(e)
                log(f"fetch failed: {e}")
        run["cells"].append(info)
        write_run()
        if str(info["status"]).startswith("error"):
            failed_in_row += 1
            if failed_in_row >= 3:
                log("3 cells failed in a row: stopping")
                break
        else:
            failed_in_row = 0
        if cooldown and i + 1 < len(cells):
            abort.wait(cooldown)
    run["end_utc"] = utc_str(utc_now())
    run["status"] = "aborted" if abort.is_set() else (
        "finished" if all(c["status"] == "finished" for c in run["cells"]) else "error")

    if not args.no_fetch:
        # Cells not copied yet: all of them, or those whose copy failed or
        # that did not finish (their partial logs are kept too).
        infos = {i["tag"]: i for i in run["cells"]}
        todo = [c for c in all_cells if c["tag"] in infos
                and ("node_files" not in infos[c["tag"]] or "fetch_error" in infos[c["tag"]])]
        if todo:
            log(f"copying the node logs of {len(todo)} cell(s)")
            try:
                flush_controller(kc, cfg)
                run["node_files"] = fetcher.fetch(tag, todo, infos, out_dir)
            except Exception as e:
                run["fetch_error"] = str(e)
                log(f"fetch failed: {e}")
    fetcher.stop()
    write_run()

    gens.close()
    write_summaries(out_dir, run, all_cells)
    log(f"results in {out_dir}")
    return 0 if run["status"] == "finished" else 1


def write_summaries(out_dir: Path, run: dict, cells: list[dict]) -> None:
    rows = []
    for info in run["cells"]:
        cell = next(c for c in cells if c["tag"] == info["tag"])
        s = summarize_cell(out_dir / cell["dir"], info)
        with open(out_dir / cell["dir"] / "summary.json", "w") as f:
            json.dump(s, f, indent=2)
        rows.append(s)
        log(f"{s['plant']} M={s['M']} K={s['K']}: {s['ok']} ok, {s['failed']} failed, "
            f"{s['throughput_rps']} req/s, RTT p50/p95 {s['rtt_p50_ms']}/{s['rtt_p95_ms']} ms, "
            f"throttled {s['cpu_throttled_s']} s" + (f" | {'; '.join(s['warnings'])}" if s["warnings"] else ""))
    with open(out_dir / "grid_summary.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=GRID_COLUMNS, extrasaction="ignore")
        w.writeheader()
        for s in rows:
            w.writerow(dict(s, warnings="; ".join(s["warnings"])))


if __name__ == "__main__":
    sys.exit(main())
