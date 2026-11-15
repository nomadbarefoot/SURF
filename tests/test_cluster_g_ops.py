from pathlib import Path

import yaml

from services import searxng_runtime as runtime


def test_docker_command_is_local_and_retains_writable_config(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.settings, "searxng_config_dir", str(tmp_path))
    monkeypatch.setattr(runtime.settings, "searxng_host_port", 18888)
    cmd = runtime._docker_run_command()
    assert cmd[cmd.index("-p") + 1] == "127.0.0.1:18888:8080"
    # Upstream entrypoint creates settings.yml and adjusts directory ownership.
    assert cmd[cmd.index("-v") + 1] == f"{tmp_path}:/etc/searxng:rw"


def test_pip_cooldown_keeps_groups_and_ignores():
    config = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/dependabot.yml").read_text())
    pip = next(update for update in config["updates"] if update["package-ecosystem"] == "pip")
    assert pip["cooldown"] == {"default-days": 5}
    assert set(pip["groups"]) == {"yt-dlp", "python-minor"}
    assert {"dependency-name": "playwright"} in pip["ignore"]
