"""Rendering the egress node's cloud-init.

The template is copied from a box that was bricked once getting its ordering
right, so most of what matters here is that the copy stays valid YAML and that
nothing ships half-filled. A cloud-init with an unfilled placeholder produces a
live machine with no firewall, which is worse than one that failed to boot.

No account and no network. Two kinds of test live here, because the renderer's
two inputs are not in the same place. The renderer is code and lives in this
repo, so its contract (substitute everything, refuse a half-filled file, keep
the inlined relay importable) is tested against a state root this file builds in
a tmp dir and runs anywhere. The template and the relay source are CONFIG and
live in the operator state repo under `provisioning/vultr/`, which a public
runner does not have, so the checks on the file the node actually boots gate on
finding it rather than erroring at setup.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from sddc.creds import CredsError, state_root
from sddc.egress.provision import (
    RELAY_DIR,
    TEMPLATE,
    EgressCreds,
    check_no_duplicate_keys,
    render,
)

CREDS = EgressCreds(
    team_name="sddcinfo",
    warp_client_id="warp-id.access",
    warp_client_secret="warp-secret",
    mgmt_tunnel_token="tunnel-token",
    root_password="console-break-glass",
    relay_token="relay-token",
    searxng_secret="searxng-secret",
)

ARGS = {
    "node_name": "jp.oenq.com",
    "creds": CREDS,
    "management_ip": "203.0.113.7",
    "ssh_public_key": "ssh-ed25519 AAAAC3Nz operator",
    "git_commit_sha": "abc1234",
}

# A stand-in for provisioning/vultr/cloud-init/jp-egress.yml, deliberately not a
# copy of it. It carries the shape the renderer contracts on, every placeholder
# once and one block scalar per relay file at the indentation the inliner
# expects, and none of the node's actual configuration: asserting the real
# firewall rules against a file this test wrote would only be asserting the
# fixture back to itself. Those checks are further down, against the shipped
# template.
STAND_IN_TEMPLATE = """#cloud-config
users:
  - name: root
    ssh_authorized_keys:
      - __SSH_PUBLIC_KEY__
  - name: relay-warp
    system: true
  - name: relay-direct
    system: true

packages:
  - git

write_files:
  - path: /etc/sddc/node.env
    permissions: '0640'
    content: |
      NODE_NAME=__NODE_NAME__
      GIT_COMMIT_SHA=__GIT_COMMIT_SHA__
      MANAGEMENT_IP=__MANAGEMENT_IP__
      EGRESS_BYPASS_V4=__EGRESS_BYPASS_V4__
      TEAM_NAME=__TEAM_NAME__
      WARP_CLIENT_ID=__WARP_CLIENT_ID__
      WARP_CLIENT_SECRET=__WARP_CLIENT_SECRET__
      MGMT_TUNNEL_TOKEN=__MGMT_TUNNEL_TOKEN__
      CONNECTOR_TOKEN=__CONNECTOR_TOKEN__
      RELAY_TOKEN=__RELAY_TOKEN__
      SEARXNG_SECRET=__SEARXNG_SECRET__

  - path: /opt/sddc/relay/guard.py
    permissions: '0644'
    content: |
      __GUARD_PY__

  - path: /opt/sddc/relay/relay.py
    permissions: '0644'
    content: |
      __RELAY_PY__

  - path: /opt/sddc/relay/render.py
    permissions: '0644'
    content: |
      __RENDER_PY__

chpasswd:
  list: |
    root:__ROOT_PASSWORD__
  expire: false

ssh_pwauth: false

runcmd:
  - [ systemctl, enable, --now, sddc-relay-warp.service ]
  - sh -c 'echo __NODE_NAME__ > /etc/sddc/node-name'
"""

RELAY_NAMES = ("guard", "relay", "render")


def relay_stub(name: str) -> str:
    """One of the three relay modules, in stand-in form.

    Only the shape the inliner has to survive is real: a module docstring on the
    first line, blank lines, and an indented body. If the block scalar loses the
    indentation, the box gets a file python refuses to import, and that is the
    failure this stub exists to be able to detect.
    """
    return (
        f'"""Stand-in for {name}.py, written by the test that needs it."""\n'
        "\n"
        f"MODULE = {name!r}\n"
        "\n"
        "\n"
        f"def {name}_entrypoint(value):\n"
        "    if not value:\n"
        '        raise ValueError("nothing to do")\n'
        "\n"
        "    return value\n"
    )


@pytest.fixture
def state_dir(tmp_path) -> Path:
    """A state root holding only the files the renderer reads out of one.

    Anything render() needs and this fixture does not write is a bug in one of
    the two, which is the point of keeping the set this small.
    """
    template = tmp_path / TEMPLATE
    template.parent.mkdir(parents=True)
    template.write_text(STAND_IN_TEMPLATE, encoding="utf-8")
    relay = tmp_path / RELAY_DIR
    relay.mkdir(parents=True)
    for name in RELAY_NAMES:
        (relay / f"{name}.py").write_text(relay_stub(name), encoding="utf-8")
    return tmp_path


@pytest.fixture
def rendered(state_dir) -> str:
    return render(**ARGS, root=state_dir)


def written_files(rendered: str) -> dict[str, str]:
    parsed = yaml.safe_load(rendered)
    return {entry["path"]: entry.get("content", "") for entry in parsed["write_files"]}


def test_a_root_is_all_the_state_the_renderer_needs(rendered):
    # The fixture wrote four files and nothing else, so a render that succeeds
    # is the statement that four files are the whole dependency.
    assert rendered.startswith("#cloud-config")


def test_an_explicit_root_is_never_second_guessed(monkeypatch, state_dir):
    # This is the regression that broke public CI: the base was resolved before
    # anything was known about needing it, so every caller paid for a state repo
    # even when it handed over both inputs. A runner has no state repo, so the
    # whole file errored at fixture setup.
    def refuse(*_args, **_kwargs):
        raise CredsError("no state repo here, which is the point of this test")

    monkeypatch.setattr("sddc.egress.provision.state_root", refuse)
    assert render(**ARGS, root=state_dir).startswith("#cloud-config")
    assert render(
        **ARGS,
        template=STAND_IN_TEMPLATE,
        relay_sources={name: relay_stub(name) for name in RELAY_NAMES},
    ).startswith("#cloud-config")


def test_renders_to_valid_cloud_init(rendered):
    parsed = yaml.safe_load(rendered)
    assert parsed["users"], "the relay users are what the firewall matches on"
    assert parsed["write_files"]
    assert parsed["runcmd"]


def test_leaves_no_placeholder_behind(rendered):
    # Only the placeholder shape, since the rendered file legitimately contains
    # `if __name__` and the relay's own dunders.
    left = re.findall(r"__[A-Z][A-Z0-9_]*__", rendered)
    assert not left, f"unfilled placeholders: {sorted(set(left))}"


def test_every_credential_lands_where_the_template_asked_for_it(rendered):
    # The other half of leaving no placeholder behind: a substitution that ran
    # and wrote the wrong thing reads as clean by the placeholder check alone.
    env = written_files(rendered)["/etc/sddc/node.env"]
    assert f"NODE_NAME={ARGS['node_name']}" in env
    assert f"MANAGEMENT_IP={ARGS['management_ip']}" in env
    assert f"GIT_COMMIT_SHA={ARGS['git_commit_sha']}" in env
    assert f"TEAM_NAME={CREDS.team_name}" in env
    assert f"WARP_CLIENT_ID={CREDS.warp_client_id}" in env
    assert f"WARP_CLIENT_SECRET={CREDS.warp_client_secret}" in env
    assert f"MGMT_TUNNEL_TOKEN={CREDS.mgmt_tunnel_token}" in env
    assert f"RELAY_TOKEN={CREDS.relay_token}" in env
    assert f"SEARXNG_SECRET={CREDS.searxng_secret}" in env
    parsed = yaml.safe_load(rendered)
    root = next(user for user in parsed["users"] if user["name"] == "root")
    assert root["ssh_authorized_keys"] == [ARGS["ssh_public_key"]]
    assert f"root:{CREDS.root_password}" in parsed["chpasswd"]["list"]


def test_an_empty_credential_renders_as_empty_rather_than_as_its_own_name(rendered):
    # connector_token and the bypass list are legitimately blank on this node,
    # and a placeholder left standing in their place would read as a literal
    # token to whatever consumes the env file.
    env = written_files(rendered)["/etc/sddc/node.env"]
    assert "CONNECTOR_TOKEN=\n" in env
    assert "EGRESS_BYPASS_V4=\n" in env


def test_the_bypass_list_is_flattened_into_one_field(state_dir):
    out = render(**ARGS, root=state_dir, egress_bypass_v4=["198.51.100.0/24", "192.0.2.0/24"])
    env = written_files(out)["/etc/sddc/node.env"]
    assert "EGRESS_BYPASS_V4=198.51.100.0/24 192.0.2.0/24\n" in env


def test_the_inlined_relay_is_still_python_after_the_block_scalar(rendered):
    # The one that decides whether the box boots: cloud-init writes the block
    # scalar back out as a file, so indentation lost on the way in is a module
    # that cannot be imported, on a box with no repo to compare against.
    written = written_files(rendered)
    for name in RELAY_NAMES:
        source = written[f"/opt/sddc/relay/{name}.py"]
        assert source.startswith('"""')
        compile(source, f"{name}.py", "exec")
        assert f"def {name}_entrypoint(value):\n    if not value:" in source


def test_refuses_to_render_with_a_missing_credential():
    # The property worth keeping from the original: a half-filled cloud-init
    # produces a live box with no firewall, so this fails loudly instead.
    template = (
        "#cloud-config\n"
        "team: __TEAM_NAME__\n"
        "guard: |\n      __GUARD_PY__\n"
        "relay: |\n      __RELAY_PY__\n"
        "missing: __ROOT_PASSWORD__\n"
    )
    creds = EgressCreds(**{**CREDS.__dict__, "root_password": "__ROOT_PASSWORD__"})
    with pytest.raises(ValueError, match="unfilled cloud-init placeholders"):
        render(
            **{**ARGS, "creds": creds},
            template=template,
            relay_sources={"guard": "x", "relay": "y"},
        )


def test_refuses_a_template_with_nowhere_to_put_the_relay():
    with pytest.raises(ValueError, match="no slot for __GUARD_PY__"):
        render(**ARGS, template="#cloud-config\n", relay_sources={"guard": "x", "relay": "y"})


def test_a_key_defined_twice_is_refused():
    # This is the bug that lost the service accounts. cloud-init takes one YAML
    # document, so the second `users:` block replaced the first instead of
    # adding to it, and nothing anywhere said so: the box booted with SSH
    # working, no relay users, and therefore no egress.
    with pytest.raises(ValueError, match="twice"):
        check_no_duplicate_keys("users:\n  - default\npackages:\n  - jq\nusers:\n  - name: root\n")


def test_a_sound_config_passes():
    check_no_duplicate_keys("users:\n  - default\npackages:\n  - jq\n")


def shipped_template() -> Path | None:
    """The template the node actually boots, if this checkout can see it.

    It is CONFIG, so it lives in the operator state repo under `provisioning/`
    and not in this repo, which is code only. Everything below reads that file,
    and a public runner has no state repo to read it out of.
    """
    try:
        base = state_root()
    except CredsError:
        return None
    template = base / TEMPLATE
    return template if template.exists() else None


requires_shipped_template = pytest.mark.skipif(
    shipped_template() is None,
    reason=f"needs {TEMPLATE} from the operator state repo (set SDDC_STATE_DIR)",
)


@pytest.fixture
def shipped() -> str:
    return render(**ARGS)


@requires_shipped_template
def test_the_template_and_relay_are_where_the_renderer_looks():
    base = state_root()
    assert (base / TEMPLATE).exists(), TEMPLATE
    for name in ("guard", "relay"):
        assert (base / RELAY_DIR / f"{name}.py").exists(), name


@requires_shipped_template
class TestTheShippedTemplate:
    """The same contract as above, against the file that actually boots.

    The renderer being correct says nothing about its input being correct, and
    the input is the part that has been wrong before.
    """

    def test_renders_to_valid_cloud_init(self, shipped):
        parsed = yaml.safe_load(shipped)
        assert parsed["users"], "the relay users are what the firewall matches on"
        assert parsed["write_files"]
        assert parsed["runcmd"]

    def test_leaves_no_placeholder_behind(self, shipped):
        left = re.findall(r"__[A-Z][A-Z0-9_]*__", shipped)
        assert not left, f"unfilled placeholders: {sorted(set(left))}"

    def test_inlines_the_relay_so_it_is_a_readable_file_on_the_box(self, shipped):
        written = written_files(shipped)
        assert "def check(" in written["/opt/sddc/relay/guard.py"]
        assert "def fetch(" in written["/opt/sddc/relay/relay.py"]
        # Indentation survived the block scalar, so the file is importable rather
        # than a wall of text python will refuse.
        assert written["/opt/sddc/relay/guard.py"].startswith('"""')


@requires_shipped_template
class TestTheDeltasFromTheBoxThisWasCopiedFrom:
    """Each of these is a correction, and each would be silent if it regressed."""

    def test_both_exits_exist_and_run_as_fixed_users(self, shipped):
        units = written_files(shipped)
        warp = units["/etc/systemd/system/sddc-relay-warp.service"]
        direct = units["/etc/systemd/system/sddc-relay-direct.service"]
        assert "User=relay-warp" in warp
        assert "User=relay-direct" in direct
        # DynamicUser would give a uid that changes per start, and the firewall
        # matches on uid, so the rule would quietly stop matching.
        assert "DynamicUser" not in warp and "DynamicUser" not in direct

    def test_the_firewall_lets_only_the_direct_exit_out_by_uid(self, shipped):
        assert "meta skuid ${DIRECT_UID} accept" in shipped
        assert "id -u relay-direct" in shipped

    def test_the_degraded_ruleset_stops_the_warp_exit(self, shipped):
        # The inherited ruleset allowed bare tcp dport 443 here, which in this
        # exact circumstance would have let the WARP relay out of the box's own
        # address and returned content that looks like a WARP exit and is not.
        guard = shipped.split("egress-boot-guard")[1]
        assert "tcp dport { 53, 443 } accept" not in guard
        assert "meta skuid ${WARP_UID} drop" in shipped
        assert "systemctl mask sddc-relay-warp.service" in shipped

    def test_health_reports_each_exit_rather_than_one_number(self, shipped):
        assert 'EXIT_PORTS = {"warp": 8080, "direct": 8081}' in shipped
        assert '"exits": exits' in shipped

    def test_gost_is_gone_and_curl_cffi_is_pinned(self, shipped):
        # The prose still names gost, because saying what replaced it and why
        # is the point. What must be gone is the daemon and its install.
        assert "legacy-socks.service" not in shipped
        assert "/usr/local/bin/gost" not in shipped
        assert "GOST_VER" not in shipped
        assert "curl_cffi==" in shipped

    def test_the_load_bearing_ordering_survived_the_copy(self, shipped):
        parsed = yaml.safe_load(shipped)
        steps = [step if isinstance(step, str) else str(step) for step in parsed["runcmd"]]
        joined = "\n".join(steps)
        warp_connect = joined.index("warp-cli --accept-tos connect")
        tunnel = joined.index("systemctl enable --now cloudflared-mgmt.service")
        firewall = joined.index("setup-egress-firewall.sh")
        # WARP settles, then the tunnel dials over the already-excluded path,
        # and only then does the firewall close. This order was learned by
        # bricking a box.
        assert warp_connect < tunnel < firewall

    def test_the_stored_user_data_is_scrubbed(self, shipped):
        # cloud-init shreds the on-disk copy; the API copy is the one that
        # outlives the boot and is overwritten separately.
        assert "shred -u /var/lib/cloud/instance/user-data.txt" in shipped

    def test_every_service_account_the_firewall_needs_is_created(self, shipped):
        # The firewall matches on uid, so a relay user that was never created
        # is a relay that cannot start and a rule that cannot be rendered.
        parsed = yaml.safe_load(shipped)
        named = {user["name"] for user in parsed["users"] if isinstance(user, dict)}
        assert {
            "root",
            "relay-warp",
            "relay-direct",
            "searxng",
            "sddc-render",
            "sddc-browser",
        } <= named

    def test_no_account_collides_with_a_group_debian_already_ships(self, shipped):
        # `useradd <name> --system` fails outright when a group of that name
        # exists, and cloud-init treats one failure as fatal to the whole
        # users module: every account after it is skipped too.
        #
        # That is not hypothetical. The renderer's user was called `render`,
        # which is a Debian group for the DRI devices, so the boot created
        # neither it nor `render-browser` after it. The units failed with
        # 217/USER on a box whose relays, tunnel and firewall were all fine,
        # and nothing in /health said which accounts were missing.
        reserved = {
            "adm", "audio", "backup", "bin", "cdrom", "crontab", "daemon",
            "dialout", "dip", "disk", "fax", "floppy", "games", "gnats",
            "input", "irc", "kmem", "kvm", "list", "lp", "mail", "man",
            "messagebus", "netdev", "news", "nogroup", "operator", "plugdev",
            "proxy", "render", "root", "sasl", "shadow", "src", "ssh", "sshd",
            "staff", "sudo", "sys", "tape", "tty", "users", "utmp", "uucp",
            "video", "voice", "www-data",
        }
        parsed = yaml.safe_load(shipped)
        named = {user["name"] for user in parsed["users"] if isinstance(user, dict)}
        # root is the exception and is deliberate: it already exists, so
        # cloud-init adds a key to it rather than trying to create it.
        collisions = (named & reserved) - {"root"}
        assert not collisions, f"cloud-init cannot create {sorted(collisions)}"

    def test_root_is_the_only_interactive_account(self, shipped):
        # No `- default`. The three nodes this was copied from all omit it, and
        # the one boot that added it came up refusing the operator key: cc_ssh
        # extracts the default user and, with disable_root left at its default,
        # writes root's keys with a prefix that refuses the login.
        parsed = yaml.safe_load(shipped)
        assert "default" not in parsed["users"]
        root = next(u for u in parsed["users"] if isinstance(u, dict) and u["name"] == "root")
        assert root["ssh_authorized_keys"] == [ARGS["ssh_public_key"]]
        assert parsed["ssh_pwauth"] is False

    def test_sshd_is_told_to_accept_a_root_key(self, shipped):
        # A key in authorized_keys is worth nothing if sshd will not let root
        # in, and the image's PermitRootLogin default is not ours to assume.
        written = written_files(shipped)
        dropin = written["/etc/ssh/sshd_config.d/99-sddc-egress.conf"]
        assert "PermitRootLogin prohibit-password" in dropin
        assert "PasswordAuthentication no" in dropin

    def test_only_one_sshd_drop_in_owns_root_login(self, shipped):
        # Two files setting PermitRootLogin is two places to look when it is
        # wrong, and sshd takes the first value it sees.
        parsed = yaml.safe_load(shipped)
        owning = [
            entry["path"]
            for entry in parsed["write_files"]
            if "PermitRootLogin" in entry.get("content", "")
        ]
        assert owning == ["/etc/ssh/sshd_config.d/99-sddc-egress.conf"]

    def test_the_way_back_in_is_checked_before_anything_can_close_it(self, shipped):
        parsed = yaml.safe_load(shipped)
        steps = [step if isinstance(step, str) else str(step) for step in parsed["runcmd"]]
        joined = "\n".join(steps)
        assert joined.index("no break-glass") < joined.index("setup-egress-firewall.sh")

    def test_searxng_comes_from_its_own_source_not_a_namesake_on_pypi(self, shipped):
        # The `searxng` name on PyPI is an unrelated project with no real
        # release, and asking pip for a version of it left the box restarting a
        # unit whose module was never installed. Upstream ships no package and
        # no tags, so the documented editable install from git is the way in.
        assert "searxng==" not in shipped
        assert "git clone --depth 1 https://github.com/searxng/searxng" in shipped
        assert "--use-pep517" in shipped
        assert "-m searx.webapp" in shipped

    def test_the_searxng_commit_is_written_down(self, shipped):
        # Nothing to pin to, so what got installed is recorded instead.
        assert "rev-parse HEAD > /etc/sddc/searxng-commit" in shipped

    def test_git_is_installed_since_the_search_engine_needs_it(self, shipped):
        parsed = yaml.safe_load(shipped)
        assert "git" in parsed["packages"]

    def test_the_direct_exit_has_a_routing_rule_of_its_own(self, shipped):
        # This rule is necessary and, on its own, useless. WARP installs its
        # rule directly below the lowest one present, so it outranks this one
        # whatever number it is given: a uid rule at 100 put WARP at 99, and
        # moving ours to 50 put WARP at 49. What makes the exit direct is the
        # device binding on the relay, which is asserted separately; this rule
        # is what the constrained lookup then falls through to.
        assert 'ip rule add uidrange "${U}-${U}" lookup "$TABLE" pref 50' in shipped

    def test_searxng_requirements_are_installed_before_the_editable_install(self, shipped):
        # With --no-build-isolation the build backend runs in the venv, and
        # generating SearXNG's metadata imports searx/__init__.py, which
        # imports msgspec. Requirements second means metadata generation fails
        # and the unit restarts for ever against a module never built.
        requirements = shipped.index("-r /opt/sddc/searxng-src/requirements.txt")
        editable = shipped.index("-e /opt/sddc/searxng-src")
        assert requirements < editable

    def test_the_direct_exit_binds_the_physical_device(self, shipped):
        # The uid rule alone cannot work: WARP installs its own rule directly
        # below the lowest one present, so it always outranks ours. Binding the
        # device constrains the route lookup so WARP's table has no matching
        # route, and the uid rule is what the lookup then falls through to.
        units = written_files(shipped)
        direct = units["/etc/systemd/system/sddc-relay-direct.service"]
        assert "EnvironmentFile=-/etc/sddc/direct-exit.env" in direct
        # SO_BINDTODEVICE needs it. Without it the bind fails and this exit
        # quietly becomes a second WARP exit.
        assert "AmbientCapabilities=CAP_NET_RAW" in direct
        assert "RELAY_INTERFACE=if" in shipped

    def test_only_the_direct_exit_binds_a_device(self, shipped):
        units = written_files(shipped)
        warp = units["/etc/systemd/system/sddc-relay-warp.service"]
        assert "direct-exit.env" not in warp
        assert "CAP_NET_RAW" not in warp
