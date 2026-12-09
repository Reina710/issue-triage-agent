"""Optional Python fixtures on an issue-dated, verified, locally built Docker image."""

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from hashlib import file_digest
from pathlib import Path
from time import monotonic
from urllib.parse import quote
from urllib.request import urlopen

from m1_github import write_json
from m1_probe import load

BASE = "python@sha256:2199a62885a12290dc9c5be3ca0681d367576ab7bf037da120e564723292a2f0"
PACKAGES = {"pydantic/pydantic": "pydantic", "python/mypy": "mypy"}
FIXTURES = {
    "pydantic/pydantic": """
from importlib.metadata import version
from pydantic import BaseModel
class Sample(BaseModel):
    count: int
assert Sample(count="4").count == 4
print("validated integer", version("pydantic"))
""",
    "python/mypy": """
from importlib.metadata import version
from mypy import api
out, err, code = api.run(["--no-incremental", "--cache-dir=/dev/null", "-c", "count: int = 4"])
assert code == 0, "fixed type check failed"
print("checked integer", version("mypy"))
""",
}
ISOLATION = """
from pathlib import Path
import errno, os
assert os.getuid() == 65532
assert set(os.listdir("/sys/class/net")) == {"lo"}
assert "NoNewPrivs:\\t1" in Path("/proc/self/status").read_text()
try:
    Path("/fixture-write-check").touch()
except OSError as e:
    assert e.errno in {errno.EROFS, errno.EACCES}
else:
    raise AssertionError("writable root")
assert Path("/sys/fs/cgroup/pids.max").read_text().strip() == "32"
assert int(Path("/sys/fs/cgroup/memory.max").read_text()) == 2147483648
assert Path("/sys/fs/cgroup/cpu.max").read_text().split()[0] == Path("/sys/fs/cgroup/cpu.max").read_text().split()[1]
print("isolation-ok")
"""
PIDS_TEST = """
import errno, subprocess
children = []
try:
    for _ in range(8):
        children.append(subprocess.Popen(["sleep", "3"]))
except OSError as e:
    assert e.errno == errno.EAGAIN
    print("process-limit-ok")
else:
    raise AssertionError("missing process limit")
finally:
    for proc in children:
        proc.terminate()
        proc.wait()
"""
PROGRAMS = {
    **FIXTURES,
    "isolation": ISOLATION,
    "pids": PIDS_TEST,
    "test_memory": "block = bytearray(96 * 1024 * 1024)",
    "test_deadline": "import time; time.sleep(4)",
}


def hashfile(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def issue_version(package, body):
    matches = re.findall(
        rf"(?im)\b{re.escape(package)}(?:\s+version\s*[:=]?|\s*[=:]+|\s+v)\s*v?"
        r"(\d+\.\d+(?:\.\d+)?(?:[ab]\d+|rc\d+)?)\b",
        body,
    )
    if len(set(matches)) != 1:
        raise ValueError("This issue does not establish one unambiguous package version.")
    return matches[0]


def verify_wheels(folder, as_of):
    evidence = []
    for wheel in sorted(folder.glob("*.whl")):
        package, version = wheel.name.split("-")[:2]
        url = f"https://pypi.org/pypi/{quote(package)}/{quote(version)}/json"
        with urlopen(url, timeout=30) as stream:
            releases = json.load(stream)["urls"]
        entry = next(r for r in releases if r["filename"] == wheel.name)
        if datetime.fromisoformat(entry["upload_time_iso_8601"]) >= datetime.fromisoformat(as_of):
            raise ValueError("A dependency wheel postdates the issue.")
        if hashfile(wheel) != entry["digests"]["sha256"]:
            raise ValueError("A dependency wheel failed checksum verification.")
        evidence.append(
            {
                "package": package,
                "version": version,
                "file": wheel.name,
                "sha256": entry["digests"]["sha256"],
                "uploaded": entry["upload_time_iso_8601"],
            }
        )
    if not evidence:
        raise ValueError("No issue-dated dependency wheels.")
    return evidence


def prepare(folder, repo, as_of, body, uv):
    if repo not in PACKAGES:
        raise ValueError("This fixture requires a configured Python repository.")
    package = PACKAGES[repo]
    version = issue_version(package, body)
    context = folder / "build"
    wheels = context / "wheels"
    wheels.mkdir(parents=True, exist_ok=True)
    req = context / "requirements.in"
    req.write_text(f"{package}=={version}\n", encoding="ascii")
    lock = context / "requirements.lock"
    subprocess.run(
        [
            uv,
            "pip",
            "compile",
            str(req),
            "--exclude-newer",
            as_of,
            "--python-version",
            "3.12.8",
            "--python-platform",
            "x86_64-unknown-linux-gnu",
            "--default-index",
            "https://pypi.org/simple",
            "--generate-hashes",
            "--no-annotate",
            "--no-header",
            "--only-binary",
            ":all:",
            "--output-file",
            str(lock),
            "--quiet",
        ],
        check=True,
        timeout=180,
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--disable-pip-version-check",
            "--quiet",
            "--index-url",
            "https://pypi.org/simple",
            "--only-binary=:all:",
            "--no-deps",
            "--require-hashes",
            "--platform",
            "manylinux2014_x86_64",
            "--implementation",
            "cp",
            "--python-version",
            "3.12",
            "--abi",
            "cp312",
            "--dest",
            str(wheels),
            "-r",
            str(lock),
        ],
        check=True,
        timeout=240,
    )
    evidence = verify_wheels(wheels, as_of)
    frozen = hashfile(lock)
    dockerfile = (
        f"FROM {BASE}\nCOPY wheels /wheels\nCOPY requirements.lock /requirements.lock\n"
        "RUN python -m pip install --no-index --no-deps --only-binary=:all: --require-hashes "
        "--find-links=/wheels -r /requirements.lock && python -m pip check\nUSER 65532:65532\n"
    )
    (context / "Dockerfile").write_text(dockerfile, encoding="ascii", newline="\n")
    image_id = folder / "image-id"
    subprocess.run(
        [
            "docker",
            "build",
            "--network=none",
            "--label",
            f"ia.lock={frozen}",
            "--iidfile",
            str(image_id),
            str(context),
        ],
        check=True,
        timeout=300,
    )
    record = {
        "repo": repo,
        "as_of": as_of,
        "package": package,
        "version": version,
        "lock": frozen,
        "image": image_id.read_text().strip(),
        "base": BASE,
        "wheels": evidence,
    }
    write_json(folder / "image.json", record)
    return record


def docker(args, timeout=20):
    result = subprocess.run(["docker", *args], capture_output=True, timeout=timeout, check=True)
    return result.stdout.decode(errors="replace").strip()


def container(record, fixture_id, seconds, memory=2048, pids=32):
    if fixture_id not in PROGRAMS:
        raise ValueError("Only a built-in fixture identifier can be run.")
    snippet = PROGRAMS[fixture_id]
    image = record["image"]
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("Expected a local immutable image ID.")
    metadata = json.loads(docker(["image", "inspect", image]))[0]
    if metadata["Id"] != image or metadata["Config"]["Labels"].get("ia.lock") != record["lock"]:
        raise ValueError("The installed image differs from the verified dependency lock.")
    options = [
        "--pull=never",
        "--network=none",
        "--ipc=none",
        "--read-only",
        "--user=65532:65532",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--cpus=1",
        f"--memory={memory}m",
        f"--memory-swap={memory}m",
        f"--pids-limit={pids}",
        "--entrypoint=python",
    ]
    ident = docker(["create", *options, image, "-IB", "-c", snippet])
    if not re.fullmatch(r"[a-f0-9]{64}", ident):
        raise RuntimeError("Docker returned an invalid container ID.")
    try:
        inspection = json.loads(docker(["inspect", ident]))[0]
        cfg = inspection["HostConfig"]
        if not (
            cfg["NetworkMode"] == "none"
            and cfg["ReadonlyRootfs"]
            and not cfg["Privileged"]
            and not cfg["Binds"]
            and not inspection["Mounts"]
            and "ALL" in cfg["CapDrop"]
            and any("no-new-privileges" in s for s in cfg["SecurityOpt"])
            and cfg["NanoCpus"] == 10**9
            and cfg["Memory"] == cfg["MemorySwap"] == memory * 2**20
            and cfg["PidsLimit"] == pids
            and inspection["Config"]["User"] == "65532:65532"
        ):
            raise ValueError("Isolation settings differ from the required Docker policy.")
        begin = monotonic()
        try:
            out = subprocess.run(["docker", "start", "--attach", ident], capture_output=True, timeout=seconds)
        except subprocess.TimeoutExpired:
            return {
                "timeout": True,
                "code": None,
                "oom": False,
                "seconds": round(monotonic() - begin, 3),
                "output": "",
            }
        state = json.loads(docker(["inspect", "--format", "{{json .State}}", ident]))
        return {
            "timeout": False,
            "code": state["ExitCode"],
            "oom": state["OOMKilled"],
            "seconds": round(monotonic() - begin, 3),
            "output": (out.stdout + out.stderr)[:1024].decode(errors="replace"),
        }
    finally:
        docker(["rm", "--force", ident])


def verify(folder):
    record = load(folder / "image.json")
    baseline = container(record, "isolation", 15)
    limited = container(record, "pids", 15, pids=4)
    memory = container(record, "test_memory", 15, memory=48)
    timeout = container(record, "test_deadline", 1)
    smoke = container(record, record["repo"], 30)
    checks = {
        "isolation": baseline["code"] == 0 and "isolation-ok" in baseline["output"],
        "process_limit": limited["code"] == 0 and "process-limit-ok" in limited["output"],
        "memory_limit": memory["oom"] and memory["code"] != 0,
        "wall_time": timeout["timeout"],
        "fixed_fixture": smoke["code"] == 0 and record["version"] in smoke["output"],
    }
    if not all(checks.values()):
        raise RuntimeError(f"Container verification failed: {checks}")
    gate = {
        "image": record["image"],
        "lock": record["lock"],
        "repo": record["repo"],
        "as_of": record["as_of"],
        "policy_sha256": hashfile(Path(__file__)),
        "checks": checks,
    }
    write_json(folder / "verified.json", gate)
    return gate


def run_verified(folder, repo, as_of):
    record = load(folder / "image.json")
    gate = load(folder / "verified.json")
    if (
        repo not in FIXTURES
        or repo != record["repo"]
        or as_of != record["as_of"]
        or any(gate[k] != record[k] for k in ("image", "lock", "repo", "as_of"))
        or gate["policy_sha256"] != hashfile(Path(__file__))
        or not all(
            gate["checks"].get(k) is True
            for k in ("isolation", "process_limit", "memory_limit", "wall_time", "fixed_fixture")
        )
    ):
        raise ValueError("This repository, time, image and policy have not passed verification together.")
    return container(record, repo, 60)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["prepare", "verify", "run"])
    p.add_argument("--fixture-dir", type=Path, required=True)
    p.add_argument("--m1-dir", type=Path)
    p.add_argument("--issue")
    p.add_argument("--uv", default="uv")
    a = p.parse_args()
    if a.mode == "verify":
        print(json.dumps(verify(a.fixture_dir), indent=2))
        return
    if not a.issue or not a.m1_dir:
        p.error("Select an issue in the frozen dev inputs.")
    inputs = load(a.m1_dir / "inputs/dev.json")
    if a.issue not in inputs:
        p.error("This command uses the frozen dev partition.")
    repo, number = a.issue.split("#")
    row = next(
        r for r in load(a.m1_dir / "records/dev.json") if r["repo"] == repo and r["number"] == int(number)
    )
    if a.mode == "prepare":
        value = prepare(a.fixture_dir, repo, row["created_at"], inputs[a.issue]["body"], a.uv)
    else:
        value = run_verified(a.fixture_dir, repo, row["created_at"])
    print(json.dumps(value, indent=2))


if __name__ == "__main__":
    main()
