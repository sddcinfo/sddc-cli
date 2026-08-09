"""The Vultr client, and mostly the parts of it that refuse.

No account and no network. The interesting behaviour is not that a request can
be made, it is that a rebuild will not run against a snapshot that has not
finished, is of a different machine, or holds nothing. Reinstalling keeps the
address and destroys the disk, and the Japanese node is a machine nobody here
has a key for, so those checks are the only thing standing between a mistake and
a permanent loss.
"""

from __future__ import annotations

import pytest

from sddc.vultr.client import SnapshotNotRestorable, VultrClient, VultrError


class FakeResponse:
    def __init__(self, status: int, body: dict | None):
        self.status_code = status
        self._body = body
        self.content = b"{}" if body is not None else b""
        self.is_success = 200 <= status < 300

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeSession:
    """Answers by (method, endpoint), and records what it was asked."""

    def __init__(self, answers: dict[tuple[str, str], FakeResponse]):
        self.answers = answers
        # For endpoints that answer differently each call, such as a paged list.
        self.sequence: dict[tuple[str, str], list[FakeResponse]] = {}
        self.calls: list[tuple[str, str, dict | None]] = []
        self.params: list[dict] = []

    def request(self, method, url, headers=None, json=None, params=None, timeout=None):
        endpoint = url.split("/v2", 1)[1]
        self.calls.append((method, endpoint, json))
        self.params.append(params or {})
        queued = self.sequence.get((method, endpoint))
        if queued:
            return queued.pop(0)
        found = self.answers.get((method, endpoint))
        if found is None:
            return FakeResponse(404, {"error": f"no stub for {method} {endpoint}"})
        return found


def client(answers) -> VultrClient:
    held = VultrClient(api_key="not-a-real-key", account="test")
    held._session = FakeSession(answers)
    return held


INSTANCE = {
    "id": "inst-1",
    "label": "jp.oenq.com",
    "main_ip": "64.176.54.78",
    "region": "itm",
    "plan": "vhf-1c-1gb",
    "status": "active",
    "server_status": "ok",
    "disk": 25,
}


def snapshot(**over) -> dict:
    base = {
        "id": "snap-1",
        "instance_id": "inst-1",
        "status": "complete",
        "size": 1_234_567,
    }
    base.update(over)
    return base


class TestSnapshotGate:
    def test_a_complete_snapshot_of_this_instance_is_accepted(self):
        client({}).snapshot_is_restorable(snapshot(), INSTANCE)

    def test_a_missing_snapshot_is_refused(self):
        with pytest.raises(SnapshotNotRestorable, match="no snapshot"):
            client({}).snapshot_is_restorable(None, INSTANCE)

    def test_a_pending_snapshot_is_refused(self):
        # The one that matters. Vultr takes these asynchronously for up to half
        # an hour, and a pending snapshot lists exactly like a finished one.
        with pytest.raises(SnapshotNotRestorable, match="pending"):
            client({}).snapshot_is_restorable(snapshot(status="pending"), INSTANCE)

    def test_a_failed_snapshot_is_refused(self):
        with pytest.raises(SnapshotNotRestorable):
            client({}).snapshot_is_restorable(snapshot(status="error"), INSTANCE)

    def test_a_snapshot_of_a_different_machine_is_refused(self):
        with pytest.raises(SnapshotNotRestorable, match="is of instance"):
            client({}).snapshot_is_restorable(snapshot(instance_id="inst-9"), INSTANCE)

    def test_a_snapshot_holding_nothing_is_refused(self):
        with pytest.raises(SnapshotNotRestorable, match="holds nothing"):
            client({}).snapshot_is_restorable(snapshot(size=0), INSTANCE)


class TestInstances:
    def test_finds_an_instance_by_label(self):
        held = client({("GET", "/instances"): FakeResponse(200, {"instances": [INSTANCE], "meta": {}})})
        assert held.get_instance_by_label("jp.oenq.com")["main_ip"] == "64.176.54.78"

    def test_changing_the_os_patches_rather_than_calling_reinstall(self):
        # The reinstall endpoint takes a hostname and nothing else. Pass it an
        # os_id and it returns 200 and reinstalls the OS the box already had,
        # which is how a Debian 12 machine came back as Debian 12 after being
        # asked for Debian 13. PATCH is the documented way to change it.
        held = client(
            {
                ("GET", "/instances/inst-1"): FakeResponse(200, {"instance": dict(INSTANCE, os_id=1743)}),
                ("PATCH", "/instances/inst-1"): FakeResponse(200, {"instance": INSTANCE}),
            }
        )
        held.rebuild_instance("inst-1", 2625, "dXNlci1kYXRh")
        method, endpoint, body = held._session.calls[-1]
        assert (method, endpoint) == ("PATCH", "/instances/inst-1")
        assert body == {"os_id": 2625, "user_data": "dXNlci1kYXRh"}

    def test_reinstalling_the_same_os_uses_the_reinstall_endpoint(self):
        # PATCH refuses with "Invalid operating system" when asked for the OS
        # the box already runs, so it cannot reinstall. This is the second
        # rebuild of the same node, and the one that has to keep working.
        held = client(
            {
                ("GET", "/instances/inst-1"): FakeResponse(200, {"instance": dict(INSTANCE, os_id=2625)}),
                ("PATCH", "/instances/inst-1"): FakeResponse(202, {}),
                ("POST", "/instances/inst-1/reinstall"): FakeResponse(200, {"instance": INSTANCE}),
            }
        )
        held.rebuild_instance("inst-1", 2625, "dXNlci1kYXRh")
        method, endpoint, _ = held._session.calls[-1]
        assert (method, endpoint) == ("POST", "/instances/inst-1/reinstall")

    def test_rebuild_stores_the_user_data_before_either_path(self):
        # The reinstall endpoint has nowhere to carry user-data, so it can only
        # read the stored copy. Storing it first is what makes both paths boot
        # the configuration that was rendered rather than whatever was there.
        held = client(
            {
                ("GET", "/instances/inst-1"): FakeResponse(200, {"instance": dict(INSTANCE, os_id=2625)}),
                ("PATCH", "/instances/inst-1"): FakeResponse(202, {}),
                ("POST", "/instances/inst-1/reinstall"): FakeResponse(200, {"instance": INSTANCE}),
            }
        )
        held.rebuild_instance("inst-1", 2625, "dXNlci1kYXRh")
        first = held._session.calls[0]
        assert first == ("PATCH", "/instances/inst-1", {"user_data": "dXNlci1kYXRh"})

    def test_reading_back_the_stored_user_data(self):
        held = client(
            {("GET", "/instances/inst-1/user-data"): FakeResponse(200, {"user_data": {"data": "I2Nsb3VkLWNvbmZpZw=="}})}
        )
        assert held.get_user_data("inst-1") == "#cloud-config"


class TestRebuildWait:
    """The wait that has to see the rebuild start, not just the box be up."""

    def busy(self, ready_first: bool):
        """An instance that is ready, then rebuilding, then ready again."""
        held = client({})
        rebuilding = dict(INSTANCE, status="pending", server_status="installingbooting")
        pages = [FakeResponse(200, {"instance": INSTANCE})] if ready_first else []
        pages += [
            FakeResponse(200, {"instance": rebuilding}),
            FakeResponse(200, {"instance": INSTANCE}),
        ]
        held._session.sequence[("GET", "/instances/inst-1")] = pages
        return held

    def test_waits_for_the_transition_out_of_ready(self, monkeypatch):
        monkeypatch.setattr("sddc.vultr.client.time.sleep", lambda _: None)
        held = self.busy(ready_first=True)
        settled, observed = held.wait_for_rebuild("inst-1", interval=0)
        assert observed is True
        assert settled["server_status"] == "ok"

    def test_reports_a_rebuild_it_never_saw_start(self, monkeypatch):
        # The bug this exists for: Vultr keeps reporting the previous state for
        # a while after accepting a rebuild, so a wait that only looks for
        # "active and ok" returns before the box has been touched. Returning
        # observed=False is how a caller knows it has been told the box is up,
        # not that it rebuilt.
        monkeypatch.setattr("sddc.vultr.client.time.sleep", lambda _: None)
        held = client({("GET", "/instances/inst-1"): FakeResponse(200, {"instance": INSTANCE})})
        settled, observed = held.wait_for_rebuild("inst-1", start_attempts=3, interval=0)
        assert observed is False
        assert settled is not None

    def test_verify_os_catches_a_rebuild_that_kept_the_old_os(self):
        held = client(
            {
                ("GET", "/instances/inst-1"): FakeResponse(
                    200, {"instance": dict(INSTANCE, os_id=2136, os="Debian 12 x64")}
                )
            }
        )
        held.verify_os("inst-1", 2136)
        with pytest.raises(VultrError, match="not the requested 2625"):
            held.verify_os("inst-1", 2625)

    def test_an_api_error_names_the_endpoint_and_never_the_key(self):
        held = client({("GET", "/instances"): FakeResponse(401, {"error": "bad key"})})
        with pytest.raises(VultrError) as caught:
            held.list_instances()
        assert "/instances" in str(caught.value)
        assert "not-a-real-key" not in str(caught.value)

    def test_scrubbing_user_data_patches_the_instance(self):
        # Vultr keeps whatever user-data was submitted, so the enrolment token
        # in it has to be overwritten once the box has booted.
        held = client({("PATCH", "/instances/inst-1"): FakeResponse(202, {})})
        held.set_user_data("inst-1", "c2NydWJiZWQ=")
        assert held._session.calls[-1] == ("PATCH", "/instances/inst-1", {"user_data": "c2NydWJiZWQ="})


class TestCatalogue:
    def test_resolves_an_os_by_name_rather_than_by_id(self):
        # Vultr's numeric ids drift, so a template that pins one silently
        # installs a different release; naming the release fails loudly instead.
        held = client(
            {
                ("GET", "/os"): FakeResponse(
                    200,
                    {
                        "os": [
                            {"id": 2136, "name": "Debian 13 x64 (trixie)", "arch": "x64"},
                            {"id": 1743, "name": "Debian 12 x64 (bookworm)", "arch": "x64"},
                            {"id": 999, "name": "Debian 13 aarch64", "arch": "arm64"},
                        ],
                        "meta": {},
                    },
                )
            }
        )
        assert held.resolve_os_id("Debian 13") == 2136

    def test_refuses_when_nothing_matches(self):
        held = client({("GET", "/os"): FakeResponse(200, {"os": [], "meta": {}})})
        with pytest.raises(VultrError, match="no x64 OS matching"):
            held.resolve_os_id("Plan 9")


class TestPaging:
    def test_follows_the_cursor_and_stops_when_it_runs_out(self):
        second = dict(INSTANCE, id="inst-2", label="vps-lax-proxy-1")
        pages = [
            FakeResponse(200, {"instances": [INSTANCE], "meta": {"links": {"next": "page-2"}}}),
            FakeResponse(200, {"instances": [second], "meta": {"links": {}}}),
        ]
        held = client({})
        held._session.sequence[("GET", "/instances")] = pages

        found = held.list_instances()
        assert [entry["id"] for entry in found] == ["inst-1", "inst-2"]
        # Two requests, and the second carried the cursor the first handed back.
        assert len(held._session.calls) == 2
        assert held._session.params[-1]["cursor"] == "page-2"
