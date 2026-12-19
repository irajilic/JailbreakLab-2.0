"""Tests for #29: Docker setup keeps secrets out and uses the right names.

These read the files only; building the images is checked by hand.
"""
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]


def test_frontend_gets_the_backend_address_it_reads():
    config = (REPO / "frontend" / "src" / "config.ts").read_text(encoding="utf-8")
    read_names = set(re.findall(r"import\.meta\.env\.(VITE_\w+)", config))
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    passed_names = set(compose["services"]["frontend"]["build"]["args"])
    assert read_names == {"VITE_API_BASE_URL"}
    assert read_names <= passed_names


def test_no_secrets_in_the_backend_image():
    dockerfile = (REPO / "backend" / "Dockerfile").read_text(encoding="utf-8")
    for line in dockerfile.splitlines():
        if line.strip().startswith(("ARG", "ENV")):
            assert not re.search(r"KEY|TOKEN|SECRET|PASSWORD", line), line
    assert re.search(r"^USER (?!root)", dockerfile, re.MULTILINE)
    assert "--reload" not in dockerfile
    for folder in ("backend", "frontend"):
        ignored = (REPO / folder / ".dockerignore").read_text(encoding="utf-8").split()
        assert ".env" in ignored


def test_ports_only_on_this_computer():
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    for name, service in compose["services"].items():
        for port in service.get("ports", []):
            assert port.startswith("127.0.0.1:"), (name, port)
        assert "--reload" not in str(service.get("command", ""))
