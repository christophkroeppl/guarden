#!/usr/bin/env python3
# A scenario exposes STEPS=[(name, fn)]; fn(s) records with s.check() and stops with s.must().
import argparse
import hashlib
import importlib.util
import io
import os
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
LXC = os.environ.get("GUARDEN_LXC", "/snap/bin/lxc")
VM_REPO = "/home/ubuntu/guarden"
INTERRUPTED = 130
SCENARIOS = {path.name[:2]: path for path in sorted(HERE.glob("s[0-9]_*.py"))}


def tree(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name in sorted(files):
            data = files[name].encode()
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), 0, 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def dec(data):
    return data.decode(errors="replace") if data else ""


def local_run(argv, input=None, timeout=180):
    data = input.encode() if isinstance(input, str) else input
    try:
        done = subprocess.run(argv, input=data, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        return 124, dec(exc.stdout), dec(exc.stderr) + f"\nerror: timed out after {timeout}s\n"
    return done.returncode, dec(done.stdout), dec(done.stderr)


class StepFail(Exception):
    pass


class VM:
    def __init__(self, name, workdir):
        self.name, self.workdir, self.addr = name, Path(workdir), ""

    def run(self, cmd, user=None, input=None, timeout=180):
        argv = ["bash", "-c", cmd] if isinstance(cmd, str) else list(cmd)
        if user:
            argv = ["runuser", "-u", user, "--", *argv]
        full = [LXC, "exec", "-T", self.name, "--cwd", "/",
                "--env", f"PYTHONPATH={VM_REPO}/src", "--env", "GUARDEN_PREFIX=/",
                "--env", f"GUARDEN_ROOT={VM_REPO}", "--", *argv]
        return local_run(full, input, timeout)

    def ssh_argv(self, key, command):
        return ["ssh", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                "-o", f"UserKnownHostsFile={self.workdir / 'known_hosts'}",
                "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15",
                "-p", "22", f"hose@{self.addr}", command]

    def poke(self, key, ref, sha, data, timeout=2400):
        rc, out, err = local_run(self.ssh_argv(key, f"poke {ref} {sha}"), data, timeout)
        if rc == 124:
            _, busy, _ = self.run("ps -eo pid,ppid,user:20,etimes,stat,wchan:20,args --forest "
                                  "| grep -v '\\[.*\\]$' | tail -n 90; cat /proc/locks; "
                                  "journalctl -n 40 --no-pager", timeout=60)
            print(f"poke {ref} {sha} timed out; the machine was running:\n{busy}", flush=True)
        return rc, out, err

    def wait_ready(self, deadline=300):
        end = time.time() + deadline
        while time.time() < end:
            if self.run(["true"], timeout=20)[0] == 0:
                out = self.run(["hostname", "-I"], timeout=20)[1]
                if out.split():
                    self.addr = out.split()[0]
                    return True
            time.sleep(3)
        print(f"error: VM {self.name} never answered", file=sys.stderr)
        return False


class Ctx:
    def __init__(self, vm):
        self.vm, self.failures, self.defects = vm, [], []
        self.current, self.step_failures, self.step_defects = None, [], []

    def begin(self, name):
        self.current, self.step_failures, self.step_defects = name, [], []

    def check(self, name, cond, evidence="", defect=None):
        if cond and defect:
            self.step_failures.append((self.current, name, f"stale mark, remove it: {defect}"))
            self.failures.append(self.step_failures[-1])
            return False
        if cond:
            return True
        item = (self.current, name, str(evidence))
        (self.step_defects if defect else self.step_failures).append(item)
        (self.defects if defect else self.failures).append(item)
        return False

    def must(self, cond, evidence=""):
        if not cond:
            raise StepFail(str(evidence))
        return True

    def wait_for(self, probe, timeout=180, interval=3):
        end, value = time.time() + timeout, None
        while time.time() < end:
            value = probe()
            if value:
                return value
            time.sleep(interval)
        return value


def lxc_sh(verb, name, timeout=1800):
    argv = [str(ROOT / "tests" / "lxc.sh"), verb, name]
    try:
        return subprocess.run(argv, capture_output=True, timeout=timeout,
                              env=dict(os.environ, GUARDEN_LXC_REPO=str(ROOT)))
    except subprocess.TimeoutExpired as exc:
        err = (exc.stderr or b"") + b"error: lxc.sh timed out\n"
        return subprocess.CompletedProcess(argv, 124, exc.stdout or b"", err)


def remove_vm(name):
    done = lxc_sh("remove", name, timeout=600)
    sys.stdout.write(dec(done.stdout))
    sys.stderr.write(dec(done.stderr))
    rc, listing, _ = local_run([LXC, "list", name, "-f", "csv", "-c", "n"], timeout=60)
    alive = name in [line.strip() for line in listing.splitlines()]
    if done.returncode or rc != 0 or alive:
        print(f"error: VM {name} remove unverified rc={done.returncode} list_rc={rc} alive={alive}",
              file=sys.stderr)
        return False
    return True


def push_tree(vm):
    done = subprocess.run(["tar", "-C", str(ROOT / "src"), "--exclude=__pycache__",
                           "-cf", "-", "guarden"], capture_output=True, timeout=120)
    if done.returncode != 0:
        print(f"error: cannot tar src: {dec(done.stderr)}", file=sys.stderr)
        return False
    for dest in (f"{VM_REPO}/src", "/usr/lib/guarden/lib"):
        rc, out, err = vm.run(f"rm -rf {dest} && mkdir -p {dest}", timeout=120)
        if rc != 0:
            print(f"error: clear {dest} rc={rc}: {out} {err}", file=sys.stderr)
            return False
        rc, out, err = vm.run(["tar", "-xf", "-", "-C", dest], input=done.stdout, timeout=300)
        if rc != 0:
            print(f"error: push src to {dest} rc={rc}: {out} {err}", file=sys.stderr)
            return False
    print("pushed current src into kept VM", flush=True)
    return True


def print_tree():
    def git(*argv):
        return local_run(["git", "-C", str(ROOT), *argv])[1]

    branch = git("rev-parse", "--abbrev-ref", "HEAD").strip()
    commit = git("rev-parse", "--short", "HEAD").strip()
    changes = hashlib.sha1(git("diff", "HEAD").encode()).hexdigest()[:10]
    print(f"TREE UNDER TEST: {ROOT} ({branch} {commit}, "
          f"uncommitted diff sha {changes})", flush=True)


def load_scenario(name):
    path = SCENARIOS[name]
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(HERE))
    spec.loader.exec_module(module)
    return module


def main(argv=None):
    parser = argparse.ArgumentParser(description="run one scenario, or every scenario in turn")
    parser.add_argument("scenario", nargs="?", choices=list(SCENARIOS))
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--vm")
    parser.add_argument("--from", dest="from_step")
    args = parser.parse_args(argv)
    if args.scenario:
        return run_scenario(args, load_scenario(args.scenario).STEPS)
    if args.keep or args.vm or args.from_step:
        parser.error("--keep, --vm and --from need a scenario")
    return run_all(args)


def run_all(args):
    # Every file is loaded first: one that does not import stops the run before a VM is cut.
    names = list(SCENARIOS)
    scenarios = [(name, load_scenario(name).STEPS) for name in names]
    results = []
    for args.scenario, steps in scenarios:
        print(f"== {args.scenario}", flush=True)
        t0 = time.time()
        rc = run_scenario(args, steps)
        results.append((args.scenario, rc, time.time() - t0))
        if rc == INTERRUPTED:
            break
    print("== results", flush=True)
    for name, rc, took in results:
        print(f"{'FAIL' if rc else 'ok'} {name} ({took:.0f}s)", flush=True)
    for name in names[len(results):]:
        print(f"FAIL {name} (not run)", flush=True)
    failed = len(names) - sum(1 for _, rc, _ in results if rc == 0)
    print(f"{len(names)} scenarios, {failed} failed", flush=True)
    return 1 if failed or not names else 0


def run_scenario(args, steps):
    if args.from_step and not any(args.from_step in n for n, _ in steps):
        print(f"error: --from {args.from_step!r} matches no step", file=sys.stderr)
        return 2
    slug = "".join(ch for ch in ROOT.name if ch.isascii() and ch.isalnum())[:30]
    tag = f"{slug}-{hashlib.sha256(str(ROOT).encode()).hexdigest()[:8]}"
    name = args.vm or f"scen-{tag}-{args.scenario}-{os.getpid()}-{int(time.time()) % 100000}"
    if len(name) > 63:
        print(f"error: VM name {name!r} exceeds 63 characters", file=sys.stderr)
        return 2
    print_tree()
    base = Path(tempfile.gettempdir()) / "guarden-scenarios" / name
    base.mkdir(parents=True, exist_ok=True)
    ctx = Ctx(vm := VM(name, base))

    def on_signal(signum, frame):
        raise KeyboardInterrupt(signum)

    old = {s: signal.signal(s, on_signal) for s in
           (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)}
    started, fatal, ran, reached = time.time(), "", set(), args.from_step is None
    interrupted = False
    remove_failed, created = False, False
    try:
        if not args.vm:
            created = True
            done = lxc_sh("cut", name)
            sys.stdout.write(dec(done.stdout) + dec(done.stderr))
            if done.returncode != 0:
                if "already exists" in dec(done.stderr + done.stdout):
                    created = False
                print(f"error: cannot cut VM {name}", file=sys.stderr)
                return 1
        if not vm.wait_ready():
            return 1
        print(f"VM {name} at {vm.addr}", flush=True)
        if args.vm and not push_tree(vm):
            return 1
        for step_name, fn in steps:
            if not reached and args.from_step not in step_name:
                print(f"skip {step_name} (before --from)", flush=True)
                continue
            reached = True
            ran.add(step_name)
            ctx.begin(step_name)
            t0 = time.time()
            try:
                fn(ctx)
            except StepFail as exc:
                ctx.check("fatal step failure", False, str(exc))
                fatal = step_name
            except Exception as exc:
                ctx.check("unexpected error", False, f"{type(exc).__name__}: {exc}")
                fatal = step_name
            extra = f" defects={len(ctx.step_defects)}" if ctx.step_defects else ""
            state = "FAIL" if ctx.step_failures else "ok"
            print(f"{state} {step_name} ({time.time() - t0:.1f}s){extra}", flush=True)
            for _, n, e in ctx.step_failures:
                print(f"  evidence {n}: {e}", flush=True)
            for _, n, e in ctx.step_defects:
                print(f"  KNOWN-DEFECT {n}: {e}", flush=True)
            if fatal:
                break
    except KeyboardInterrupt as exc:
        print(f"error: interrupted by signal {exc.args}", file=sys.stderr)
        interrupted = True
    finally:
        if created and not args.keep:
            for sig in old:
                signal.signal(sig, signal.SIG_IGN)
            try:
                remove_failed = not remove_vm(name)
            except Exception as exc:
                print(f"error: removing VM {name} failed: {exc}", file=sys.stderr)
                remove_failed = True
        elif args.keep:
            print(f"kept VM {name} (remove with tests/lxc.sh remove {name})", flush=True)
        else:
            print(f"preserved VM {name} (not created by this run)", flush=True)
        for sig, prev in old.items():
            signal.signal(sig, prev)
    names = [n for n, _ in steps]
    idx = next((i for i, n in enumerate(names) if args.from_step and args.from_step in n), 0)
    not_ran = [n for n in names[idx:] if n not in ran]
    print(f"summary: steps={len(ran)}/{len(steps)} failed={len(ctx.failures)} "
          f"def={len(ctx.defects)} lost={len(not_ran)} t={time.time()-started:.1f}s", flush=True)
    print("  not-run steps: " + ", ".join(not_ran), flush=True) if not_ran else None
    for step_name, check_name, evidence in ctx.defects:
        print(f"  KNOWN-DEFECT {step_name} :: {check_name}: {evidence}", flush=True)
    state = ("preserved" if not created else "kept" if args.keep
             else "remove-failed" if remove_failed else "removed")
    print(f"VM {name} {state}", flush=True)
    if interrupted:
        return INTERRUPTED
    return 1 if (ctx.failures or not_ran or fatal or remove_failed) else 0


if __name__ == "__main__":
    sys.exit(main())
