"""Positively owned Docker roles; all control effects have durable intent first."""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import uuid4

from bench.adapters.registry import IMAGE
from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.runtime.capture import CaptureJournal
from bench.runtime.supervision import (
    Deadline,
    ProcessCaptureError,
    ProcessOutput,
    ProcessSupervisor,
)
from bench.runtime.validation import object_json, strict_json
from bench.types import JSONObject, JSONValue

LABEL_PREFIX = "172x.bench."


@dataclass(frozen=True, slots=True)
class OwnedContainer:
    container_id: str
    name: str
    role: str
    created: str
    image_id: str


class GuestRuntime:
    def __init__(
        self,
        docker: Path,
        workspace_id: str,
        attempt_id: str,
        journal: CaptureJournal,
        deadline: Deadline,
        supervisor: ProcessSupervisor,
        inventory_sink: Callable[[list[JSONObject]], None] | None = None,
        nonce: str | None = None,
    ) -> None:
        self.docker = docker
        self.labels = {
            LABEL_PREFIX + "workspace": workspace_id,
            LABEL_PREFIX + "attempt": attempt_id,
            LABEL_PREFIX + "nonce": nonce or str(uuid4()),
            LABEL_PREFIX + "profile": "codex-dynamic-product-v1",
        }
        self.journal, self.deadline, self.supervisor = journal, deadline, supervisor
        self.volume = "172x-bench-" + self.labels[LABEL_PREFIX + "nonce"]
        self.volume_created: str | None = None
        self.volume_requested = False
        self.containers: dict[str, OwnedContainer] = {}
        self.task: str | None = None
        self.image_id: str | None = None
        self.helper_active = False
        self.control_pending = False
        self.cancel_check: Callable[[], bool] | None = None
        self.pending_containers: dict[str, str] = {}
        self.inventory_sink = inventory_sink

    def command(
        self,
        args: list[str],
        *,
        data: bytes = b"",
        limit: int = 1048576,
        deadline: Deadline | None = None,
    ) -> ProcessOutput:
        self.journal.receipt(
            "supervisor",
            {
                "operation": "docker_control_intent",
                "argv": list(args),
                "input_sha256": hashlib.sha256(data).hexdigest(),
                "input_bytes": len(data),
            },
        )
        self.control_pending = True
        self._publish_inventory()
        try:
            output = self.supervisor.run(
                [str(self.docker), *args], deadline or self.deadline, data=data, output_limit=limit
            )
        except ProcessCaptureError as exc:
            self.journal.retain("docker_stdout", exc.prefix.stdout)
            self.journal.retain("docker_stderr", exc.prefix.stderr)
            self.journal.incomplete("docker_stdout", exc.code)
            self.journal.incomplete("docker_stderr", exc.code)
            raise
        self.control_pending = False
        self._publish_inventory()
        self.journal.retain("docker_stdout", output.stdout)
        self.journal.retain("docker_stderr", output.stderr)
        self.journal.receipt(
            "supervisor", {"operation": "docker_control_result", "exit_code": output.exit_code}
        )
        return output

    def ok(self, args: list[str], *, data: bytes = b"", limit: int = 1048576) -> bytes:
        result = self.command(args, data=data, limit=limit)
        if result.exit_code != 0:
            raise BenchError("GUEST_CONTROL_FAILED")
        return result.stdout

    def setup(self) -> None:
        self._verify_platform()
        images = strict_json(self.ok(["image", "inspect", IMAGE]))
        self.image_id = self._image_identity(images)
        args = [
            "volume",
            "create",
            "--driver",
            "local",
            "--opt",
            "type=tmpfs",
            "--opt",
            "device=tmpfs",
            "--opt",
            "o=size=32m,mode=1777",
        ]
        args.extend(self._label_args("volume"))
        self.journal.receipt(
            "supervisor",
            {
                "operation": "volume_create_intent",
                "name": self.volume,
                "labels": cast(JSONObject, self.labels),
            },
        )
        self.volume_requested = True
        self._publish_inventory()
        self.ok([*args, self.volume])
        info = self.verify_volume()
        created = info.get("CreatedAt")
        if not isinstance(created, str):
            raise BenchError("VOLUME_CREATION_UNKNOWN")
        self.volume_created = created
        self._publish_inventory()
        self.task = self.create("task", "import time; time.sleep(86400)")
        self.ok(["start", self.task])
        self.pause()

    @staticmethod
    def _image_identity(images: JSONValue) -> str:
        if not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict):
            raise BenchError("IMAGE_IDENTITY_UNKNOWN")
        image = images[0]
        digests = image.get("RepoDigests")
        if (
            image.get("Architecture") != "arm64"
            or image.get("Os") != "linux"
            or not isinstance(digests, list)
            or IMAGE not in digests
        ):
            raise BenchError("IMAGE_PLATFORM_DRIFT")
        identity = image.get("Id")
        if not isinstance(identity, str) or re.fullmatch(r"sha256:[a-f0-9]{64}", identity) is None:
            raise BenchError("IMAGE_IDENTITY_UNKNOWN")
        return identity

    def _verify_platform(self) -> None:
        version = object_json(self.ok(["version", "--format", "{{json .}}"]))
        expected = {
            "Client": {"Version": "29.8.1", "Os": "darwin", "Arch": "arm64"},
            "Server": {"Version": "29.5.2", "Os": "linux", "Arch": "arm64"},
        }
        for side, fields in expected.items():
            observed = version.get(side)
            if not isinstance(observed, dict):
                raise BenchError("DOCKER_PLATFORM_UNKNOWN")
            if any(observed.get(key) != value for key, value in fields.items()):
                raise BenchError("DOCKER_PLATFORM_DRIFT")

    def _label_args(self, role: str) -> list[str]:
        args: list[str] = []
        for key, value in {**self.labels, LABEL_PREFIX + "role": role}.items():
            args.extend(["--label", key + "=" + value])
        return args

    def verify_volume(self, observed: bytes | None = None) -> JSONObject:
        rows = strict_json(
            observed if observed is not None else self.ok(["volume", "inspect", self.volume])
        )
        info = self._volume_document(rows)
        labels = {**self.labels, LABEL_PREFIX + "role": "volume"}
        if (
            info.get("Name") != self.volume
            or info.get("Labels") != labels
            or info.get("Driver") != "local"
            or info.get("Options")
            != {"device": "tmpfs", "type": "tmpfs", "o": "size=32m,mode=1777"}
        ):
            raise BenchError("VOLUME_IDENTITY_DRIFT")
        if self.volume_created is not None and info.get("CreatedAt") != self.volume_created:
            raise BenchError("VOLUME_CREATION_DRIFT")
        return info

    @staticmethod
    def _volume_document(rows: JSONValue) -> JSONObject:
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise BenchError("VOLUME_IDENTITY_UNKNOWN")
        return rows[0]

    def create(self, role: str, source: str) -> str:
        if role not in {"task", "reader", "writer", "check", "grader"}:
            raise BenchError("GUEST_ROLE_UNKNOWN")
        name = "172x-bench-" + role + "-" + str(uuid4())
        memory, pids, tmp = (256, 32, 8) if role in {"task", "check", "grader"} else (128, 16, 4)
        args = [
            "create",
            "--pull",
            "never",
            "--name",
            name,
            *self._label_args(role),
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "65534:65534",
            "--cpus",
            "0.5",
            "--memory",
            str(memory) + "m",
            "--memory-swap",
            str(memory) + "m",
            "--pids-limit",
            str(pids),
            "--tmpfs",
            f"/tmp:rw,size={tmp}m,mode=1777",
            "-i",
            "-e",
            "HOME=/tmp",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
        ]
        args.extend(self._mount_args(role))
        args.extend([IMAGE, "python", "-I", "-B", "-c", source])
        self.journal.receipt(
            "supervisor",
            {
                "operation": "container_create_intent",
                "name": name,
                "role": role,
                "labels": cast(JSONObject, self.labels),
                "image": IMAGE,
            },
        )
        self.pending_containers[name] = role
        self._publish_inventory()
        identity = self.ok(args).decode("ascii").strip()
        if re.fullmatch(r"[a-f0-9]{64}", identity) is None:
            raise BenchError("CONTAINER_ID_INVALID")
        info = self._inspect(identity)
        created, image = info.get("Created"), info.get("Image")
        if not isinstance(created, str) or not isinstance(image, str):
            raise BenchError("CONTAINER_CREATION_UNKNOWN")
        self.containers[identity] = OwnedContainer(identity, name, role, created, image)
        self.verify(identity)
        del self.pending_containers[name]
        self._publish_inventory()
        self.journal.receipt("supervisor", self.inventory()[-1])
        return identity

    def _mount_args(self, role: str) -> list[str]:
        if role in {"task", "reader", "writer"}:
            mount = "type=volume,src=" + self.volume + ",dst=/work,volume-nocopy"
            return ["--mount", mount + (",readonly" if role == "reader" else "")]
        return ["--tmpfs", "/work:rw,size=32m,mode=1777"]

    def _inspect(self, identity: str) -> JSONObject:
        return object_json(self.ok(["inspect", identity, "--format", "{{json .}}"]))

    def verify(self, identity: str, observed: JSONObject | None = None) -> JSONObject:
        expected = self.containers.get(identity)
        if expected is None:
            raise BenchError("CONTAINER_NOT_OWNED")
        info = self._inspect(identity) if observed is None else observed
        config, host = info.get("Config"), info.get("HostConfig")
        if not isinstance(config, dict) or not isinstance(host, dict):
            raise BenchError("CONTAINER_IDENTITY_UNKNOWN")
        labels = {**self.labels, LABEL_PREFIX + "role": expected.role}
        identity_fields: JSONObject = {
            "Id": identity,
            "Created": expected.created,
            "Name": "/" + expected.name,
            "Image": self.image_id,
        }
        config_fields: JSONObject = {
            "Image": IMAGE,
            "Labels": cast(JSONObject, labels),
            "User": "65534:65534",
        }
        if any(info.get(key) != value for key, value in identity_fields.items()):
            raise BenchError("CONTAINER_IDENTITY_DRIFT")
        if any(config.get(key) != value for key, value in config_fields.items()):
            raise BenchError("CONTAINER_IDENTITY_DRIFT")
        self._verify_controls(host, expected.role)
        self._verify_mounts(info.get("Mounts"), expected.role)
        return info

    @staticmethod
    def _verify_controls(host: JSONObject, role: str) -> None:
        memory, pids, tmp = (256, 32, 8) if role in {"task", "check", "grader"} else (128, 16, 4)
        required: JSONObject = {
            "NetworkMode": "none",
            "ReadonlyRootfs": True,
            "Privileged": False,
            "Binds": None,
            "PidMode": "",
            "IpcMode": "private",
            "CapDrop": ["ALL"],
            "CapAdd": None,
            "Devices": [],
            "Memory": memory * 1048576,
            "MemorySwap": memory * 1048576,
            "PidsLimit": pids,
            "NanoCpus": 500000000,
            "SecurityOpt": ["no-new-privileges"],
            "Tmpfs": {"/tmp": f"rw,size={tmp}m,mode=1777"},
        }
        if role in {"check", "grader"}:
            required["Tmpfs"] = {
                "/tmp": f"rw,size={tmp}m,mode=1777",
                "/work": "rw,size=32m,mode=1777",
            }
        if any(host.get(key) != value for key, value in required.items()):
            raise BenchError("GUEST_CONTROL_DRIFT")

    def _verify_mounts(self, mounts: JSONValue, role: str) -> None:
        if not isinstance(mounts, list):
            raise BenchError("GUEST_MOUNT_UNKNOWN")
        if role in {"check", "grader"}:
            if mounts:
                raise BenchError("GUEST_FOREIGN_MOUNT")
            return
        self.verify_volume()
        if len(mounts) != 1 or not isinstance(mounts[0], dict):
            raise BenchError("GUEST_MOUNT_DRIFT")
        mount = mounts[0]
        if (
            mount.get("Type") != "volume"
            or mount.get("Name") != self.volume
            or mount.get("Destination") != "/work"
            or mount.get("RW") is not (role != "reader")
        ):
            raise BenchError("GUEST_MOUNT_DRIFT")

    def pause(self) -> None:
        if self.task is None:
            raise BenchError("TASK_NOT_CREATED")
        info = self.verify(self.task)
        state = info.get("State")
        if not isinstance(state, dict) or state.get("Running") is not True:
            raise BenchError("TASK_NOT_RUNNING")
        if state.get("Paused") is not True:
            self.ok(["pause", self.task])
        self.require_paused()

    def require_paused(self) -> None:
        if self.task is None:
            raise BenchError("TASK_NOT_CREATED")
        info = self.verify(self.task)
        state = info.get("State")
        if not isinstance(state, dict) or state.get("Paused") is not True:
            raise BenchError("TASK_NOT_QUIESCED")

    def resume(self) -> None:
        self.require_paused()
        if self.helper_active or self.task is None:
            raise BenchError("HELPER_NOT_CLOSED")
        self.ok(["unpause", self.task])
        info = self.verify(self.task)
        state = info.get("State")
        if not isinstance(state, dict) or state.get("Paused") is not False:
            raise BenchError("TASK_RESUME_UNKNOWN")

    def helper(
        self, role: str, source: str, job: JSONObject, *, output_limit: int = 1048576
    ) -> ProcessOutput:
        self.require_paused()
        if self.helper_active:
            raise BenchError("HELPER_ALREADY_ACTIVE")
        self.helper_active = True
        identity = self.create(role, source)
        try:
            self.verify(identity)
            return self.command(
                ["start", "-a", "-i", identity], data=canonical_bytes(job), limit=output_limit
            )
        finally:
            self.remove(identity)
            self.helper_active = False

    def remove(self, identity: str) -> None:
        if identity not in self.containers:
            raise BenchError("CONTAINER_NOT_OWNED")
        observed = self._probe(["inspect", identity, "--format", "{{json .}}"], identity)
        if observed is None:
            self._container_absent(identity)
            return
        self.verify(identity, object_json(observed))
        self.ok(["rm", "-f", identity])
        if self._probe(["inspect", identity], identity) is not None:
            raise BenchError("CONTAINER_TERMINATION_UNKNOWN")
        self._container_absent(identity)

    def _container_absent(self, identity: str) -> None:
        self.journal.receipt("supervisor", {"operation": "container_absent", "id": identity})
        owned = self.containers.pop(identity)
        if self.pending_containers.get(owned.name) == owned.role:
            del self.pending_containers[owned.name]
        self._publish_inventory()

    def teardown(self) -> bool:
        for identity in list(self.containers):
            self.remove(identity)
        if self.pending_containers:
            raise BenchError("PENDING_CONTAINER_TERMINATION_UNKNOWN")
        if self.volume_requested and self.volume_created is None:
            raise BenchError("PENDING_VOLUME_TERMINATION_UNKNOWN")
        if self.volume_created is not None:
            observed = self._probe(["volume", "inspect", self.volume], self.volume)
            if observed is None:
                self.volume_created, self.volume_requested = None, False
                self._publish_inventory()
                self.journal.receipt(
                    "supervisor", {"operation": "owned_teardown", "verified": True}
                )
                return True
            self.verify_volume(observed)
            users = self.ok(["ps", "-aq", "--filter", "volume=" + self.volume])
            if users.strip():
                raise BenchError("VOLUME_USERS_UNKNOWN")
            self.ok(["volume", "rm", self.volume])
            if self._probe(["volume", "inspect", self.volume], self.volume) is not None:
                raise BenchError("VOLUME_TERMINATION_UNKNOWN")
            self.volume_created = None
            self.volume_requested = False
            self._publish_inventory()
        self.journal.receipt("supervisor", {"operation": "owned_teardown", "verified": True})
        return True

    def _probe(self, args: list[str], identity: str) -> bytes | None:
        result = self.command(args)
        if result.exit_code == 0:
            return result.stdout
        missing = b"no such" in result.stderr.lower() and identity.encode("ascii") in result.stderr
        if result.exit_code == 1 and missing:
            return None
        raise BenchError("OWNED_RESOURCE_PRESENCE_UNKNOWN")

    def _publish_inventory(self) -> None:
        if self.inventory_sink is not None:
            self.inventory_sink(self.inventory())

    def require_active(self) -> None:
        if self.cancel_check is not None and self.cancel_check():
            raise BenchError("CANCELLED")

    def inventory(self) -> list[JSONObject]:
        rows: list[JSONObject] = []
        if self.control_pending:
            rows.append({"kind": "control_process_pending"})
        if self.volume_requested:
            rows.append(
                {
                    "kind": "volume",
                    "name": self.volume,
                    "labels": cast(JSONObject, self.labels),
                    "created": self.volume_created,
                }
            )
        rows.extend(
            {"kind": "container_pending", "name": name, "role": role}
            for name, role in self.pending_containers.items()
        )
        rows.extend(
            {
                "kind": "container",
                "id": item.container_id,
                "name": item.name,
                "role": item.role,
                "created": item.created,
                "image_id": item.image_id,
                "labels": cast(JSONObject, self.labels),
            }
            for item in self.containers.values()
        )
        return rows
