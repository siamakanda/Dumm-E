"""End-to-end self-test on the dedicated test trunk (``BTCL TNT TRUNK`` only).

Creates a uniquely named scratch deck, uploads two template rows, briefly points the test trunk
at it and reads the trunk back, restores the previous deck with read-back verification, then
deletes the scratch deck. Cleanup is attempted in ``finally`` even when a step fails; the test
refuses to run against any other trunk.
"""
from __future__ import annotations

import datetime as dt
import tempfile
from pathlib import Path

TEST_TRUNK_NAME = "BTCL TNT TRUNK"
_HEADER = (
    "prefix,destination,inter_rate,intra_rate,indeterminate_rate,connect_fee,init_duration,"
    "increment,grace_time,effective_date\n"
)
_ROWS = (
    "1201200,NANPA,0.0012,0.0012,0.0012,0,12,6,,{date}\n"
    "1201201,NANPA,0.0013,0.0013,0.0013,0,12,6,,{date}\n"
)
EXPECTED_ROWS = 2


class SelfTestError(RuntimeError):
    """A self-test step failed (cleanup is still attempted)."""


def _test_trunk(portal, expected_trunk: str) -> dict:
    matches = [
        trunk for trunk in (portal.list_trunks() or [])
        if str(trunk.get("name") or "").strip().lower() == expected_trunk.lower()
    ]
    if len(matches) != 1:
        raise ValueError(
            f"self-test requires exactly one '{expected_trunk}' trunk on the portal "
            f"(found {len(matches)}) - refusing to run against another trunk")
    return matches[0]


def run_self_test(portal, *, expected_trunk: str = TEST_TRUNK_NAME, now=None) -> list[dict]:
    """Run the scratch-deck round trip and return one step dict per verified action."""
    steps: list[dict] = []

    def step(name: str, detail: str = "") -> None:
        steps.append({"step": name, "status": "ok", "detail": detail})

    trunk = _test_trunk(portal, expected_trunk)
    trunk_id = int(trunk["id"])
    previous = portal.get_trunk(trunk_id).get("rate_deck_id")
    moment = now or dt.datetime.now(dt.timezone.utc)
    deck_name = f"{str(trunk.get('name') or expected_trunk).strip()} SELFTEST " \
                f"{moment.strftime('%Y%m%d-%H%M%S-%f')}"
    if portal.find_deck_id(deck_name) is not None:
        raise SelfTestError(f"scratch deck name already exists: {deck_name}")

    deck_id = None
    deck_created = False
    trunk_touched = False
    trunk_restored = False
    primary_error: Exception | None = None
    try:
        response = portal.create_rate_deck(
            deck_name, description="Dumm-E self-test (auto-deleted)", lrn_billing=True)
        deck_id = int(response["id"])
        deck_created = True
        step("create scratch deck", f"#{deck_id} {deck_name}")

        csv_text = _HEADER + _ROWS.format(date=moment.date().isoformat())
        with tempfile.TemporaryDirectory(prefix="dumme-selftest-") as tmp:
            path = Path(tmp) / "selftest.csv"
            path.write_text(csv_text, encoding="utf-8")
            result = portal.upload_rate_deck(deck_id, path)
        if not result.get("ok"):
            raise SelfTestError(
                f"upload failed: {result.get('error') or result.get('state') or 'unknown error'}")
        errors = int(result.get("errors") or 0)
        imported = int(result.get("imported") or 0)
        if errors:
            raise SelfTestError(f"upload rejected {errors} rate(s)")
        if imported != EXPECTED_ROWS:
            raise SelfTestError(
                f"switch imported {imported} rate(s), expected {EXPECTED_ROWS}")
        step("upload and verify", f"{imported} rates imported")

        row_count = getattr(portal, "get_deck_row_count", None)
        if callable(row_count):
            stored = int(row_count(deck_id) or 0)
            if stored != EXPECTED_ROWS:
                raise SelfTestError(
                    f"deck #{deck_id} holds {stored} rate(s), expected {EXPECTED_ROWS}")
            step("deck row count", str(stored))

        trunk_touched = True
        portal.assign_rate_deck(trunk_id, deck_id)
        actual = portal.get_trunk(trunk_id).get("rate_deck_id")
        if actual != deck_id:
            raise SelfTestError(
                f"activation read-back mismatch: trunk points at {actual}, expected {deck_id}")
        step("activate scratch deck", f"trunk #{trunk_id} pointed at #{deck_id}")

        portal.assign_rate_deck(trunk_id, previous)
        actual = portal.get_trunk(trunk_id).get("rate_deck_id")
        if actual != previous:
            raise SelfTestError(
                f"restore read-back mismatch: trunk points at {actual}, expected {previous}")
        trunk_restored = True
        step("restore previous deck", f"#{previous}" if previous is not None else "no deck")

        if not portal.delete_rate_deck(deck_id):
            raise SelfTestError(f"could not delete scratch deck #{deck_id}")
        deck_created = False
        step("delete scratch deck", f"#{deck_id}")
    except Exception as exc:  # noqa: BLE001 - cleanup runs below, then the error is raised
        primary_error = exc
        raise
    finally:
        cleanup_errors: list[str] = []
        if trunk_touched and not trunk_restored:
            try:
                portal.assign_rate_deck(trunk_id, previous)
                actual = portal.get_trunk(trunk_id).get("rate_deck_id")
                if actual == previous:
                    trunk_restored = True
                else:
                    cleanup_errors.append(
                        f"could not verify trunk restore (points at {actual}, "
                        f"expected {previous})")
            except Exception as exc:  # noqa: BLE001
                cleanup_errors.append(f"could not restore trunk: {exc}")
        if deck_created and deck_id is not None:
            if trunk_touched and not trunk_restored:
                cleanup_errors.append(
                    f"kept scratch deck #{deck_id} because trunk restore was not verified")
            else:
                try:
                    if not portal.delete_rate_deck(deck_id):
                        cleanup_errors.append(
                            f"could not delete scratch deck #{deck_id} - delete it on the switch")
                except Exception as exc:  # noqa: BLE001
                    cleanup_errors.append(
                        f"could not delete scratch deck #{deck_id}: {exc}")
        if cleanup_errors:
            if primary_error is not None:
                raise SelfTestError(
                    f"{primary_error}; cleanup warning: {'; '.join(cleanup_errors)}"
                ) from primary_error
            raise SelfTestError("; ".join(cleanup_errors))
    return steps
