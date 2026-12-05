"""Repo-level checks: the workflow parses, the ARM template matches the Bicep, no Windows-only scripts."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_workflow_yaml():
    wf = yaml.safe_load((ROOT / ".github/workflows/publish-image.yml").read_text())
    on = wf.get("on", wf.get(True))  # PyYAML reads the bare key `on` as True
    assert on["push"]["branches"] == ["main"] and on["push"]["tags"] == ["v*"]
    pub = wf["jobs"]["publish"]
    assert pub["needs"] == "test" and pub["permissions"]["packages"] == "write"
    assert wf["permissions"] == {"contents": "read"}
    assert wf["env"]["IMAGE"] == "ghcr.io/${{ github.repository }}"


def _bicep():
    for c in (shutil.which("bicep"), os.path.expanduser("~/.azure/bin/bicep")):
        if c and os.path.exists(c):
            return c
    return None


def _strip(t):
    t = json.loads(json.dumps(t))
    t.get("metadata", {}).pop("_generator", None)
    for r in (t.get("resources") or {}).values() if isinstance(t.get("resources"), dict) else t.get("resources", []):
        tmpl = r.get("properties", {}).get("template")
        if tmpl:
            r["properties"]["template"] = _strip(tmpl)
    return t


@pytest.mark.skipif(_bicep() is None, reason="bicep CLI not installed")
def test_azuredeploy_json_is_compiled_from_main_bicep(tmp_path):
    out = tmp_path / "arm.json"
    p = subprocess.run([_bicep(), "build", str(ROOT / "infra/main.bicep"), "--outfile", str(out)],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert "Warning" not in p.stderr and "Error" not in p.stderr, p.stderr
    assert _strip(json.loads(out.read_text())) == _strip(json.loads((ROOT / "infra/azuredeploy.json").read_text())), \
        "infra/azuredeploy.json is stale: run `az bicep build --file infra/main.bicep --outfile infra/azuredeploy.json`"


def test_template_defaults_are_safe():
    t = json.loads((ROOT / "infra/azuredeploy.json").read_text())
    p = t["parameters"]
    assert p["allowWriteActions"]["defaultValue"] is False
    assert p["authMode"]["allowedValues"] == ["apikey", "entra"]  # never "none"
    assert p["apiKey"]["type"] == "securestring" and p["entraClientSecret"]["type"] == "securestring"
    assert p["image"]["defaultValue"].startswith("ghcr.io/")
    assert p["sqlTargets"]["defaultValue"] == "" and p["sqlPassword"]["type"] == "securestring"


def test_no_windows_only_scripts():
    assert not [f for f in ROOT.rglob("*") if f.suffix.lower() in {".ps1", ".psm1", ".bat", ".cmd"}]


def test_cloudshell_script_syntax():
    if not shutil.which("bash"):
        pytest.skip("no bash")
    assert subprocess.run(["bash", "-n", str(ROOT / "deploy/cloudshell-deploy.sh")]).returncode == 0


def test_cloudshell_script_dry_run_with_fake_az(tmp_path):
    """Run the deploy script end to end against a fake `az`: two deployments + Entra app, secrets kept private."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shutil.copy(ROOT / "tests/fake_az.sh", bindir / "az")
    (bindir / "az").chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path / "home"),
           "FAKE_AZ_DIR": str(tmp_path), "SQL_PASSWORD": "sql-pw-for-test-9f3"}
    p = subprocess.run(["bash", str(ROOT / "deploy/cloudshell-deploy.sh"), "--auth", "entra",
                        "--sql-targets", "sales=srv.database.windows.net/Db"],
                       env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    calls = (tmp_path / "calls.log").read_text()
    assert calls.count("deployment sub create") == 2 and "ad app create" in calls
    assert "requestedAccessTokenVersion" in calls and "mcp.access" in calls
    params = json.loads((tmp_path / "params-entra.json").read_text())["parameters"]
    assert params["entraClientId"]["value"] and params["allowedUsers"]["value"] == "me-oid"
    assert params["sqlTargets"]["value"] == "sales=srv.database.windows.net/Db"
    assert params["sqlPassword"]["value"] == "sql-pw-for-test-9f3"
    secrets = tmp_path / "home/.azure-mcp/azmcp.secrets"
    assert oct(secrets.stat().st_mode & 0o777) == "0o600"
    for k in ("MCP_API_KEY", "JWT_SIGNING_KEY", "ENTRA_CLIENT_SECRET", "SQL_PASSWORD"):
        value = [ln for ln in secrets.read_text().splitlines() if ln.startswith(k + "=")][0].split("=", 1)[1]
        assert value and value not in p.stdout + p.stderr and value not in calls, f"{k} leaked"
