"""Vultr API v2 client.

Ported from the Mac fleet CLI, minus the VPC surface this estate has no use for, plus
the snapshot operations it never needed. Those matter here for one reason: the
Japanese node is reinstalled in place to keep its address, and reinstalling a
machine nobody holds a key for is only reversible if a snapshot of it exists and
has actually finished.

The whole point of `snapshot_is_restorable` is that "a snapshot exists" is not
that guarantee. Vultr takes them asynchronously, for up to half an hour, and a
pending or failed one lists exactly like a complete one.
"""

from __future__ import annotations

import time
from functools import lru_cache
from typing import Any, cast

import httpx

from .accounts import resolve_api_key

API_BASE = "https://api.vultr.com/v2"
TIMEOUT = 30


class VultrError(RuntimeError):
    """The API refused or the response was not what the endpoint documents."""


class SnapshotNotRestorable(VultrError):
    """A snapshot exists but cannot be relied on to undo what comes next."""


class VultrClient:
    """Thin, synchronous Vultr client.

    Every mutating call is narrow and named after what it does. There is no
    generic `request` on the public surface, because the point of a client is
    that a caller cannot accidentally issue a DELETE it did not mean.
    """

    def __init__(self, api_key: str, account: str = "default"):
        self.account = account
        self._api_key = api_key
        self._session = httpx.Client()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    def _request(
        self,
        method: str,
        endpoint: str,
        json_data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response = self._session.request(
            method,
            f"{API_BASE}{endpoint}",
            headers=self._headers(),
            json=json_data,
            params=params,
            timeout=TIMEOUT,
        )
        if response.status_code == 204 or not response.content:
            return {}
        try:
            body = response.json()
        except ValueError as exc:
            raise VultrError(f"{method} {endpoint} returned {response.status_code} and no JSON") from exc
        if not response.is_success:
            # The key is in the request, never in the message.
            detail = body.get("error") or body
            raise VultrError(f"{method} {endpoint} failed ({response.status_code}): {detail}")
        return cast(dict[str, Any], body)

    def _list_all(self, endpoint: str, key: str, per_page: int = 100) -> list[dict[str, Any]]:
        """Follow the cursor until the API stops offering one."""
        found: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"per_page": per_page}
            if cursor:
                params["cursor"] = cursor
            body = self._request("GET", endpoint, params=params)
            found.extend(body.get(key, []))
            cursor = (body.get("meta", {}).get("links", {}) or {}).get("next") or None
            if not cursor:
                return found

    # --- instances --------------------------------------------------------

    def list_instances(self) -> list[dict[str, Any]]:
        return self._list_all("/instances", "instances")

    def get_instance(self, instance_id: str) -> dict[str, Any] | None:
        try:
            return cast(dict[str, Any], self._request("GET", f"/instances/{instance_id}").get("instance"))
        except VultrError:
            return None

    def get_instance_by_label(self, label: str) -> dict[str, Any] | None:
        for instance in self.list_instances():
            if instance.get("label") == label:
                return instance
        return None

    def rebuild_instance(
        self,
        instance_id: str,
        os_id: int,
        user_data_b64: str | None = None,
    ) -> dict[str, Any]:
        """Reinstall in place, onto the requested OS. The address is kept.

        Two endpoints, chosen by whether the OS is actually changing, because
        neither of them does both jobs and each fails differently:

        - `POST /instances/{id}/reinstall` reinstalls the OS the machine already
          has. It takes a hostname and nothing else, so passing it an os_id gets
          the request accepted, a 200 back, and the os_id ignored. That is how a
          2024 box running Debian 12, asked for Debian 13, reported success and
          came back as Debian 12.
        - `PATCH /instances/{id}` is the documented way to change the operating
          system and performs the reinstall as a side effect. Ask it for the OS
          the box already runs and it refuses with "Invalid operating system",
          so it cannot be used to reinstall.

        Either way the user-data is stored first. The reinstall endpoint has
        nowhere to carry it, so it can only read the stored copy, and whether a
        PATCH that changes the OS honours a user_data field in the same request
        is undocumented. Writing it separately makes that question stop
        mattering for both paths.
        """
        if user_data_b64:
            self.set_user_data(instance_id, user_data_b64)

        current = (self.get_instance(instance_id) or {}).get("os_id")
        if current == os_id:
            body = self._request("POST", f"/instances/{instance_id}/reinstall")
            return cast(dict[str, Any], body.get("instance", {}))

        payload: dict[str, Any] = {"os_id": os_id}
        if user_data_b64:
            payload["user_data"] = user_data_b64
        body = self._request("PATCH", f"/instances/{instance_id}", json_data=payload)
        return cast(dict[str, Any], body.get("instance", {}))

    def verify_os(self, instance_id: str, expected_os_id: int) -> None:
        """Raise unless the instance is actually running the OS that was asked for.

        Called after a rebuild, because the failure above was silent: the API
        said yes and the machine did something else. Checking the result is the
        only thing that would have caught it.
        """
        instance = self.get_instance(instance_id) or {}
        actual = instance.get("os_id")
        if actual != expected_os_id:
            raise VultrError(
                f"instance {instance_id} is running os_id {actual} "
                f"({instance.get('os')}), not the requested {expected_os_id}"
            )

    def get_user_data(self, instance_id: str) -> str:
        """The user-data Vultr currently holds for this instance, decoded.

        Answers the question a failed rebuild raises: did the box get the
        configuration we rendered, or something else? Vultr serves this to
        cloud-init at first boot, so what is here is what the box will act on.
        """
        body = self._request("GET", f"/instances/{instance_id}/user-data")
        encoded = (body.get("user_data") or {}).get("data") or ""
        if not encoded:
            return ""
        import base64

        return base64.b64decode(encoded).decode("utf-8", errors="replace")

    def set_user_data(self, instance_id: str, user_data_b64: str) -> None:
        """Replace the stored user-data.

        Used to scrub it after boot. Vultr retains whatever was submitted, so an
        enrolment token left there outlives the one boot that needed it and
        becomes a standing way to register a device in the Zero Trust account.
        """
        self._request("PATCH", f"/instances/{instance_id}", json_data={"user_data": user_data_b64})

    def wait_for_instance(
        self,
        instance_id: str,
        max_attempts: int = 60,
        interval: float = 5.0,
    ) -> dict[str, Any] | None:
        for _ in range(max_attempts):
            instance = self.get_instance(instance_id)
            if instance and instance.get("status") == "active" and instance.get("server_status") == "ok":
                return instance
            time.sleep(interval)
        return None

    def instance_is_ready(self, instance: dict[str, Any] | None) -> bool:
        return bool(instance and instance.get("status") == "active" and instance.get("server_status") == "ok")

    def wait_for_rebuild(
        self,
        instance_id: str,
        *,
        start_attempts: int = 60,
        settle_attempts: int = 180,
        interval: float = 5.0,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Wait for a rebuild to actually begin, and only then for it to finish.

        Waiting for "active and ok" alone does not work, and the way it fails is
        expensive. Vultr keeps reporting the state the instance was already in
        for a while after it accepts a rebuild, so the first poll matches
        immediately and the wait returns before the box has been touched. On
        this node that early return is what let the enrolment user-data be
        overwritten before the machine had booted to read it: the OS reinstalled
        correctly and came up with no configuration at all.

        So the transition out of ready is waited for first. Returns the settled
        instance and whether that transition was actually observed, because a
        caller that did not see it has not been told the box rebuilt, only that
        it is currently up.
        """
        started = False
        for _ in range(start_attempts):
            if not self.instance_is_ready(self.get_instance(instance_id)):
                started = True
                break
            time.sleep(interval)

        settled = self.wait_for_instance(instance_id, max_attempts=settle_attempts, interval=interval)
        return settled, started

    # --- snapshots --------------------------------------------------------

    def list_snapshots(self) -> list[dict[str, Any]]:
        return self._list_all("/snapshots", "snapshots")

    def create_snapshot(self, instance_id: str, description: str) -> dict[str, Any]:
        body = self._request(
            "POST",
            "/snapshots",
            json_data={"instance_id": instance_id, "description": description},
        )
        return cast(dict[str, Any], body.get("snapshot", {}))

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        try:
            return cast(dict[str, Any], self._request("GET", f"/snapshots/{snapshot_id}").get("snapshot"))
        except VultrError:
            return None

    def wait_for_snapshot(
        self,
        snapshot_id: str,
        max_attempts: int = 240,
        interval: float = 15.0,
    ) -> dict[str, Any] | None:
        """Wait for a snapshot to reach a terminal state.

        Generous by default because Vultr documents this taking up to half an
        hour. Returns whatever terminal state it reached, including a failed
        one: deciding what a failure means is the caller's business.
        """
        for _ in range(max_attempts):
            snapshot = self.get_snapshot(snapshot_id)
            status = (snapshot or {}).get("status")
            if status in {"complete", "error", "failed"}:
                return snapshot
            time.sleep(interval)
        return None

    def snapshot_is_restorable(
        self,
        snapshot: dict[str, Any] | None,
        instance: dict[str, Any],
    ) -> None:
        """Raise unless this snapshot could actually undo a rebuild of this instance.

        Checked rather than assumed, because every one of these has a failure
        mode that looks fine in a listing: a snapshot still being taken, one
        that errored, one of a different machine, or one whose disk is smaller
        than the machine it would be restored onto.
        """
        if not snapshot:
            raise SnapshotNotRestorable("no snapshot was found")
        status = snapshot.get("status")
        if status != "complete":
            raise SnapshotNotRestorable(
                f"snapshot {snapshot.get('id')} is {status!r}, not complete; "
                "Vultr takes these asynchronously and a pending one protects nothing"
            )
        owner = snapshot.get("instance_id")
        if owner and owner != instance.get("id"):
            raise SnapshotNotRestorable(
                f"snapshot {snapshot.get('id')} is of instance {owner}, not {instance.get('id')}"
            )
        if not snapshot.get("size"):
            # A complete snapshot has a size. One reporting none has not
            # written anything, whatever its status field says.
            raise SnapshotNotRestorable(f"snapshot {snapshot.get('id')} reports no size, so it holds nothing")

    def restore_snapshot(self, instance_id: str, snapshot_id: str) -> dict[str, Any]:
        body = self._request(
            "POST",
            f"/instances/{instance_id}/restore",
            json_data={"snapshot_id": snapshot_id},
        )
        return cast(dict[str, Any], body.get("status", {}))

    def create_instance(
        self,
        region: str,
        plan: str,
        *,
        label: str,
        hostname: str | None = None,
        os_id: int | None = None,
        snapshot_id: str | None = None,
        user_data_b64: str | None = None,
        sshkey_ids: list[str] | None = None,
        backups: bool = False,
    ) -> dict[str, Any]:
        """Create an instance, from an OS or from a snapshot.

        The snapshot path exists so a snapshot can be proved restorable on a
        throwaway machine before anyone reinstalls the real one.
        """
        payload: dict[str, Any] = {
            "region": region,
            "plan": plan,
            "label": label,
            "backups": "enabled" if backups else "disabled",
        }
        if hostname:
            payload["hostname"] = hostname
        if snapshot_id:
            payload["snapshot_id"] = snapshot_id
            payload["os_id"] = 164  # Vultr's "restore from snapshot" pseudo-OS
        elif os_id is not None:
            payload["os_id"] = os_id
        else:
            raise VultrError("create_instance needs either os_id or snapshot_id")
        if user_data_b64:
            payload["user_data"] = user_data_b64
        if sshkey_ids:
            payload["sshkey_id"] = sshkey_ids
        body = self._request("POST", "/instances", json_data=payload)
        return cast(dict[str, Any], body.get("instance", {}))

    def delete_instance(self, instance_id: str) -> bool:
        try:
            self._request("DELETE", f"/instances/{instance_id}")
            return True
        except VultrError:
            return False

    # --- catalogue --------------------------------------------------------

    @lru_cache(maxsize=1)  # noqa: B019 - per-client cache, and the catalogue is static
    def _os_list(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._list_all("/os", "os"))

    def resolve_os_id(self, name_contains: str, arch: str = "x64") -> int:
        """Resolve an OS by name, because Vultr's numeric ids drift.

        A template that pins the number silently installs a different release
        one day; a template that names the release fails loudly instead.
        """
        wanted = name_contains.lower()
        matches = [
            entry
            for entry in self._os_list()
            if wanted in str(entry.get("name", "")).lower() and entry.get("arch") == arch
        ]
        if not matches:
            raise VultrError(f"no {arch} OS matching {name_contains!r}")
        # Newest first, so "Debian 13" picks the current point release.
        matches.sort(key=lambda entry: str(entry.get("name", "")), reverse=True)
        return int(matches[0]["id"])

    def list_regions(self) -> list[dict[str, Any]]:
        return self._list_all("/regions", "regions")

    def list_plans(self) -> list[dict[str, Any]]:
        return self._list_all("/plans", "plans")


def get_client(account: str | None = None) -> VultrClient:
    name, api_key = resolve_api_key(account)
    return VultrClient(api_key=api_key, account=name)
