"""Zero Trust for the egress node, and the two places the copy was wrong.

Both corrections fail silently if they regress, which is why they are tested
rather than trusted. An application that looks provisioned and is open, and a
device profile that quietly changes egress for the whole organisation, are the
kinds of mistake nobody notices until they matter.

No account and no network: the managers are fakes with the same surface.
"""

from __future__ import annotations

import pytest

from sddc.cloudflare.device_settings import ARGOTUNNEL_EDGE_V4, SplitTunnelEntry
from sddc.egress import zerotrust

# The enrolment token id the device profile is scoped by.
TOKEN = "4b8b6e80-29db-4525-8598-13ef3f4bf290"


class FakePolicy:
    def __init__(self, name, decision="non_identity", include=None, policy_id="p1", precedence=1):
        self.name = name
        self.decision = decision
        self.include = include or []
        self.id = policy_id
        self.precedence = precedence


class FakeApp:
    def __init__(self, app_id="app-1"):
        self.id = app_id


class FakeAccess:
    def __init__(self, policies=None, action="exists"):
        self._policies = policies or []
        self._action = action
        self.created: list[tuple[str, list[str]]] = []
        self.deleted: list[str] = []
        self.precedences: list[int] = []

    def ensure_application(self, **_):
        return FakeApp(), self._action

    def list_policies(self, _app_id):
        return self._policies

    def create_service_token_policy(self, _app_id, name, token_ids, precedence=1):
        self.created.append((name, list(token_ids)))
        self.precedences.append(precedence)
        return FakePolicy(name)

    def delete_policy(self, _app_id, policy_id):
        self.deleted.append(policy_id)
        return True


def reconcile(access, token_ids=("tok-1",), policy_name="node-relay-token"):
    return zerotrust.reconcile_application(
        access,
        name="node-egress",
        domain="node-egress.sddc.info",
        app_type="self_hosted",
        token_ids=list(token_ids),
        policy_name=policy_name,
    )


class TestApplicationsAreReconciledNotAssumed:
    def test_attaches_the_policy_to_an_application_that_already_existed(self):
        # The bug in the code this was copied from: it attached a policy only
        # when the application was new, so an existing one kept whatever it had.
        access = FakeAccess(policies=[], action="exists")
        result = reconcile(access)
        assert access.created == [("node-relay-token", ["tok-1"])]
        assert "policy created" in result

    def test_leaves_a_correct_policy_alone(self):
        access = FakeAccess(
            policies=[
                FakePolicy(
                    "node-relay-token",
                    include=[{"service_token": {"token_id": "tok-1"}}],
                )
            ]
        )
        assert "unchanged" in reconcile(access)
        assert access.created == []
        assert access.deleted == []

    def test_replaces_a_policy_whose_tokens_have_drifted(self):
        access = FakeAccess(
            policies=[
                FakePolicy(
                    "node-relay-token",
                    include=[{"service_token": {"token_id": "old-token"}}],
                    policy_id="p-old",
                )
            ]
        )
        assert "replaced" in reconcile(access)
        assert access.deleted == ["p-old"]
        assert access.created == [("node-relay-token", ["tok-1"])]

    def test_refuses_rather_than_leaving_an_unmanaged_allow_policy(self):
        # A resource that looks provisioned and is open is the worst outcome
        # here, so this stops rather than adding a second policy beside it.
        access = FakeAccess(policies=[FakePolicy("someone-added-this", decision="allow")])
        with pytest.raises(RuntimeError, match="allow policies this does not manage"):
            reconcile(access)


class FakeDevices:
    def __init__(self, profiles=None, excludes=None):
        self.profiles = profiles or []
        self.excludes = excludes or {}
        self.created_profiles: list[str] = []
        self.matches: list[str] = []
        self.written: dict[str, list[SplitTunnelEntry]] = {}

    def get_profile_by_name(self, name):
        return next((p for p in self.profiles if p.name == name), None)

    def default_profile(self):
        return next((p for p in self.profiles if p.default), None)

    def ensure_profile(self, name, *, match, precedence, service_mode="warp"):
        self.matches.append(match)
        held = self.get_profile_by_name(name)
        if held:
            if getattr(held, "match", None) != match:
                held.match = match
                return held, "match corrected"
            return held, "exists"
        self.created_profiles.append(name)
        made = type("P", (), {"id": f"prof-{name}", "name": name, "default": False, "match": match})()
        self.profiles.append(made)
        return made, "created"

    def get_split_tunnel_excludes(self, profile_id):
        return list(self.excludes.get(profile_id, []))

    def set_split_tunnel_excludes(self, profile_id, entries):
        self.written[profile_id] = list(entries)

    def ensure_excludes(self, profile_id, wanted):
        from sddc.cloudflare.device_settings import DeviceSettingsManager

        return DeviceSettingsManager.ensure_excludes(self, profile_id, wanted)


class TestSplitTunnelStaysOffTheDefaultProfile:
    @pytest.fixture(autouse=True)
    def devices(self, monkeypatch):
        held = FakeDevices(profiles=[type("P", (), {"id": "default", "name": "Default", "default": True})()])
        monkeypatch.setattr(zerotrust, "DeviceSettingsManager", lambda _client: held)
        monkeypatch.setattr(zerotrust, "get_client", lambda: object())
        return held

    def test_creates_a_profile_of_its_own(self, devices):
        result = zerotrust.ensure_split_tunnel("node-jp-1", "203.0.113.7", warp_token_id=TOKEN)
        assert devices.created_profiles == ["sddc-node-jp-1-egress"]
        assert result["action"] == "created"

    def test_never_writes_to_the_default_profile(self, devices):
        # The correction. The upstream helper reads and writes with no profile id,
        # which is the account default: doing that here would push the
        # operator's address outside WARP for every enrolled sddcinfo device.
        zerotrust.ensure_split_tunnel("node-jp-1", "203.0.113.7", warp_token_id=TOKEN)
        assert "default" not in devices.written

    def test_excludes_the_management_plane_and_the_tunnel_edge(self, devices):
        # Without these, full-tunnel WARP swallows its own management plane:
        # SSH replies hang and cloudflared cannot dial out, and a reboot does
        # not clear it.
        zerotrust.ensure_split_tunnel("node-jp-1", "203.0.113.7", warp_token_id=TOKEN)
        written = devices.written["prof-sddc-node-jp-1-egress"]
        addresses = [entry.address for entry in written]
        assert "203.0.113.7/32" in addresses
        assert ARGOTUNNEL_EDGE_V4 in addresses

    def test_carries_the_bypass_list_through(self, devices):
        zerotrust.ensure_split_tunnel("node-jp-1", "203.0.113.7", warp_token_id=TOKEN, bypass_v4=["198.51.100.0/24"])
        written = devices.written["prof-sddc-node-jp-1-egress"]
        assert "198.51.100.0/24" in [entry.address for entry in written]

    def test_preserves_entries_it_did_not_add(self, devices):
        devices.excludes["prof-sddc-node-jp-1-egress"] = [
            SplitTunnelEntry(address="192.0.2.0/24", description="something else")
        ]
        devices.profiles.append(
            type("P", (), {"id": "prof-sddc-node-jp-1-egress", "name": "sddc-node-jp-1-egress", "default": False})()
        )
        zerotrust.ensure_split_tunnel("node-jp-1", "203.0.113.7", warp_token_id=TOKEN)
        written = devices.written["prof-sddc-node-jp-1-egress"]
        assert "192.0.2.0/24" in [entry.address for entry in written]

    def test_dry_run_changes_nothing_and_names_the_default(self, devices):
        result = zerotrust.ensure_split_tunnel("node-jp-1", "203.0.113.7", dry_run=True)
        assert devices.written == {}
        assert devices.created_profiles == []
        assert result["default_profile_untouched"] == "Default"


class TestIngress:
    def test_every_hostname_is_under_our_zone(self):
        names = zerotrust.hostnames("node-jp-1")
        assert set(names) == {"ssh", "health", "warp", "direct", "search"}
        assert all(host.endswith(".sddc.info") for host in names.values())

    def test_the_two_relays_get_http_routes_not_tcp(self):
        # A Worker cannot run `cloudflared access tcp`, so the SOCKS-style TCP
        # ingress the US box uses would be unreachable from the only caller.
        assert zerotrust.WARP_RELAY_PORT == 8080
        assert zerotrust.DIRECT_RELAY_PORT == 8081


class FakeEnrolApp:
    def __init__(self, app_type="warp", app_id="warp-app"):
        self.id = app_id
        self.type = app_type


class FakeEnrolAccess(FakeAccess):
    def __init__(self, apps, policies=None):
        super().__init__(policies=policies)
        self._apps = apps

    def list_applications(self):
        return self._apps


class TestEnrolmentPolicy:
    """The policy without which a headless box cannot enrol, and says nothing.

    `warp-cli registration new` refused a service token falls back to the
    interactive browser flow: it prints a URL, reports success, exits 0, and
    registers no device. Nothing in the boot log reads as an error, so this is
    only ever caught by a box that came up with no WARP exit.
    """

    def enrol(self, access, node="node-jp-1", token_id="tok-warp", monkeypatch=None):
        monkeypatch.setattr(zerotrust, "AccessManager", lambda _client: access)
        monkeypatch.setattr(zerotrust, "get_client", lambda: None)
        return zerotrust.ensure_enrolment_policy(node, token_id)

    def test_creates_the_node_its_own_policy(self, monkeypatch):
        access = FakeEnrolAccess([FakeEnrolApp()])
        assert self.enrol(access, monkeypatch=monkeypatch) == "created"
        assert access.created == [("node-jp-1-warp-enroll", ["tok-warp"])]

    def test_leaves_the_organisation_wide_policy_alone(self, monkeypatch):
        # The existing enrolment policy governs every other device in the
        # account. Converging its token set here would mean this command
        # deciding who else may enrol.
        existing = FakePolicy("WARP enroll via service token", include=[{"service_token": {"token_id": "other"}}])
        access = FakeEnrolAccess([FakeEnrolApp()], policies=[existing])
        assert self.enrol(access, monkeypatch=monkeypatch) == "created"
        assert access.deleted == []

    def test_replaces_its_own_policy_when_the_token_changed(self, monkeypatch):
        stale = FakePolicy("node-jp-1-warp-enroll", include=[{"service_token": {"token_id": "gone"}}])
        access = FakeEnrolAccess([FakeEnrolApp()], policies=[stale])
        assert self.enrol(access, monkeypatch=monkeypatch) == "replaced"
        assert access.deleted == ["p1"]

    def test_is_unchanged_when_the_token_already_matches(self, monkeypatch):
        held = FakePolicy("node-jp-1-warp-enroll", include=[{"service_token": {"token_id": "tok-warp"}}])
        access = FakeEnrolAccess([FakeEnrolApp()], policies=[held])
        assert self.enrol(access, monkeypatch=monkeypatch) == "unchanged"
        assert access.created == [] and access.deleted == []

    def test_refuses_when_the_account_has_no_enrolment_application(self, monkeypatch):
        access = FakeEnrolAccess([FakeEnrolApp(app_type="self_hosted")])
        with pytest.raises(RuntimeError, match="no WARP enrolment application"):
            self.enrol(access, monkeypatch=monkeypatch)

    def test_the_node_policy_goes_after_the_one_already_there(self, monkeypatch):
        # Cloudflare rejects a duplicate precedence on the same application, and
        # the enrolment application already carries the organisation's policy at
        # 1. Reusing that number fails the whole bring-up before the rebuild.
        existing = FakePolicy("WARP enroll via service token", precedence=1)
        access = FakeEnrolAccess([FakeEnrolApp()], policies=[existing])
        assert self.enrol(access, monkeypatch=monkeypatch) == "created"
        assert access.precedences == [2]


class TestTheProfileActuallyMatchesTheDevice:
    """The bug that locked the box out of itself, from both directions.

    A device enrolled with a service token registers as
    `non_identity@<team>.cloudflareaccess.com`, the same as every other
    service-token device in the account. The profile first matched on an email
    derived from the node name, which selects nothing, so the device fell
    through to the account default profile and full-tunnel WARP swallowed the
    management address and the tunnel edge. The excludes were all correct and
    on a profile no device ever used.
    """

    @pytest.fixture(autouse=True)
    def devices(self, monkeypatch):
        held = FakeDevices(profiles=[type("P", (), {"id": "default", "name": "Default", "default": True})()])
        monkeypatch.setattr(zerotrust, "DeviceSettingsManager", lambda _client: held)
        monkeypatch.setattr(zerotrust, "get_client", lambda: object())
        return held

    def test_matches_on_the_enrolment_token_not_an_email(self, devices):
        zerotrust.ensure_split_tunnel("node-jp-1", "203.0.113.7", warp_token_id=TOKEN)
        assert devices.matches == [f'identity.service_token_uuid == "{TOKEN}"']
        assert "identity.email" not in devices.matches[0]

    def test_a_profile_whose_match_is_wrong_is_corrected(self, devices):
        # Returning early on "it exists" is what let the broken expression
        # survive every re-run: the excludes read back correctly and the
        # profile looked provisioned while matching no device at all.
        stale = type("P", (), {"id": "prof-x", "name": "sddc-node-jp-1-egress", "default": False, "match": "identity.email == \"node-jp-1@sddc.info\""})()
        devices.profiles.append(stale)
        result = zerotrust.ensure_split_tunnel("node-jp-1", "203.0.113.7", warp_token_id=TOKEN)
        assert result["action"] == "match corrected"
        assert stale.match == f'identity.service_token_uuid == "{TOKEN}"'

    def test_refuses_to_scope_a_profile_with_no_token_to_scope_it_by(self, devices):
        with pytest.raises(RuntimeError, match="no identity of its own"):
            zerotrust.ensure_split_tunnel("node-jp-1", "203.0.113.7")


def test_the_profile_model_carries_its_match():
    # Without this field every read of a profile's match answered None, which
    # is not the same as knowing, and comparing against it raised instead.
    from sddc.cloudflare.device_settings import DeviceProfile

    held = DeviceProfile.from_api(
        type("P", (), {"id": "p", "name": "n", "precedence": 100, "default": False, "match": "identity.email == \"x\""})()
    )
    assert held.match == 'identity.email == "x"'
