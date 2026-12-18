"""Deployment assets: restart script, production paths and HSTS template."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_deploy_script_restarts_services_and_checks_health():
    script = (ROOT / "deploy.sh").read_text(encoding="utf-8")

    assert "systemctl --user restart dumm-e-web dumm-e-worker" in script
    assert "http://127.0.0.1:8000/healthz" in script
    assert "dumm_e.py --status" in script


def test_service_templates_use_the_production_checkout_path():
    web = (ROOT / "deploy/dumm-e-web.service").read_text(encoding="utf-8")
    worker = (ROOT / "deploy/dumm-e-worker.service").read_text(encoding="utf-8")
    assert "/root/Dumm-E" in web and "/opt/Dumm-E" not in web
    assert "/root/Dumm-E" in worker and "/opt/Dumm-E" not in worker
    assert "UMask=0077" in web and "UMask=0077" in worker


def test_nginx_template_has_hsts_header():
    nginx = (ROOT / "deploy/nginx-dumm-e.conf").read_text(encoding="utf-8")
    assert "Strict-Transport-Security" in nginx
    assert "includeSubDomains" in nginx


def test_backup_service_verifies_latest_backup_and_uses_production_paths():
    service = (ROOT / "deploy/dumm-e-backup.service").read_text(encoding="utf-8")
    assert "/root/Dumm-E" in service and "/opt/Dumm-E" not in service
    assert "UMask=0077" in service
    assert "--verify-latest-backup" in service
