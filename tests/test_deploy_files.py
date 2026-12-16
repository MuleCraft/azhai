"""The server setup (docker-compose.server.yml + deploy/Caddyfile) keeps the line answering on its own."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = yaml.safe_load((ROOT / "docker-compose.server.yml").read_text(encoding="utf-8"))


def test_every_container_comes_back_after_a_crash_or_reboot_with_capped_logs():
    for name, svc in COMPOSE["services"].items():
        assert svc["restart"] == "unless-stopped", name
        assert svc["logging"]["options"]["max-size"], name


def test_only_caddy_is_reachable_from_outside():
    assert "ports" not in COMPOSE["services"]["azhai"] and "ports" not in COMPOSE["services"]["redis"]
    assert "443:443" in COMPOSE["services"]["caddy"]["ports"]
    assert "reverse_proxy azhai:8000" in (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")


def test_sessions_go_to_redis_and_calls_may_finish_on_a_restart():
    app = COMPOSE["services"]["azhai"]
    assert app["environment"]["REDIS_URL"] == "redis://redis:6379/0"
    assert app["stop_grace_period"] == "110s" and "/healthz" in " ".join(app["healthcheck"]["test"])


def test_secrets_never_go_into_the_image():
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    assert ".env" in ignored and "*.json" in ignored
