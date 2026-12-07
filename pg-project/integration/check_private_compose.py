"""Verify Compose's resolved mount semantics without creating a service."""
import json
import os
import subprocess
import tempfile
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
WORKER_HOME = "/home/hummingbot"


def render(command, env):
    result = subprocess.run(
        [*command, "config", "--format", "json"], env=env,
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout)["services"]["worker"]


def main():
    with tempfile.TemporaryDirectory() as tmp:
        private_root = Path(tmp)
        env = {
            **os.environ,
            "PG_PRIVATE_ROOT": tmp,
            "PG_HB_IMAGE": "pg-compose-validation:offline",
            "PG_HB_PASSWORD_FILE": str(private_root / "unused-secret"),
        }
        env.pop("PG_ACCOUNT_AUDIT_DIR", None)
        base = ["docker", "compose", "-f", str(DEPLOY / "compose.private.yml")]
        worker = render(base, env)
        mounts = {mount["target"]: mount for mount in worker["volumes"]}
        required = {
            f"{WORKER_HOME}/conf": (private_root / "conf", False),
            f"{WORKER_HOME}/data": (private_root / "data", False),
            f"{WORKER_HOME}/pgmm": (DEPLOY.parents[1] / "pgmm", True),
            f"{WORKER_HOME}/scripts/pg_live_mm.py": (DEPLOY.parents[1] / "scripts/pg_live_mm.py", True),
            "/pg-ops": (DEPLOY.parent / "ops", True),
        }
        for target, (source, read_only) in required.items():
            mount = mounts[target]
            assert mount["type"] == "bind" and Path(mount["source"]) == source, target
            assert mount.get("read_only", False) == read_only, target
            assert not mount.get("bind", {}).get("create_host_path", False), target

        overlay = [*base, "-f", str(DEPLOY / "compose.audit.yml")]
        missing = subprocess.run(
            [*overlay, "config", "--quiet"], env=env, capture_output=True, text=True,
        )
        assert missing.returncode != 0 and "PG_ACCOUNT_AUDIT_DIR" in missing.stderr
        env["PG_ACCOUNT_AUDIT_DIR"] = str(private_root / "evidence")
        audited = render(overlay, env)
        evidence = next(m for m in audited["volumes"] if m["target"] == "/run/pg-account-evidence")
        assert evidence["type"] == "bind" and evidence["read_only"]
        assert evidence["source"] == env["PG_ACCOUNT_AUDIT_DIR"]
        assert not evidence.get("bind", {}).get("create_host_path", False)
        audited["volumes"].remove(evidence)
        assert audited == worker, "audit overlay changed the base worker"
    print("Validated code, configuration, journal and optional evidence mounts.")


if __name__ == "__main__":
    main()
