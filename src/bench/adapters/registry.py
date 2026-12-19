"""Cold source-bound registry. Evidence is reviewed data, never inferred admission."""

import hashlib
import os
import platform
import shutil
import stat
from pathlib import Path

from bench.adapters.admission import reviewed_admission
from bench.exceptions import BenchError
from bench.jsonio import canonical_bytes
from bench.models import AdapterProfile, Capability
from bench.runtime.validation import object_json, strict_json
from bench.types import JSONObject

RESOURCES = Path(__file__).parent / "resources"
BINARY_SHA256 = "112fae7a5a1223e673c8a1791d32338f37df8b527ff1159bb8adac6c4dbf1b4b"
IMAGE = "python@sha256:7c61056e61ac89e852de05f3dc6fa51a6dd2181797bceed46aa725dd7cb2cd3b"
RESOURCE_HASHES = {
    "upstream-identities.json": "416d9558e9f875b650586fe34b1af036ac6e3847d7518257d2924c39f9098c06",
    "tools.json": "0530a69c48cd7ea3d3972405cc1672590fd92d6edfc86fb02eaf58d5319538e8",
    "catalog.json": "5736e501b03390b4d299bc6b30f99cb990693eaf41d2f459b55dd467957c5da8",
    "controls.json": "7abeca9832fe04ab0130370da9436e57bd52b32331d9a2166b3b668220f02d7e",
}


def resource_bytes(name: str) -> bytes:
    if name not in RESOURCE_HASHES:
        raise BenchError("PROFILE_RESOURCE_UNKNOWN")
    data = _source_bytes(RESOURCES / name)
    if hashlib.sha256(data).hexdigest() != RESOURCE_HASHES[name]:
        raise BenchError("PROFILE_RESOURCE_DRIFT")
    return data


def _source_bytes(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        # Installed wheels on Linux (e.g. uv default hardlink mode) have st_nlink >= 2;
        # O_NOFOLLOW, regular-file check, size cap, TOCTOU check, and SHA-256 verify integrity.
        if not all((stat.S_ISREG(info.st_mode), info.st_size <= 1048576)):
            raise BenchError("PROFILE_SOURCE_INVALID")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(1048577)
        after = os.fstat(fd)
        prior = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
        current = after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
        if len(data) != info.st_size or prior != current:
            raise BenchError("PROFILE_SOURCE_CHANGED")
        return data
    finally:
        os.close(fd)


def controls() -> JSONObject:
    return object_json(resource_bytes("controls.json"))


def tool_definitions() -> list[JSONObject]:
    value = strict_json(resource_bytes("tools.json"))
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise BenchError("PROFILE_RESOURCE_INVALID")
    return [item for item in value if isinstance(item, dict)]


def source_inventory() -> JSONObject:
    root = Path(__file__).parent.parent
    for directory in (root, root / "adapters", root / "runtime", root / "corpus"):
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise BenchError("PROFILE_SOURCE_DIRECTORY_INVALID")
    # Every first-party Python module and original task resource participates.
    # Reviewed admission/evidence never participates in its own implementation hash.
    sources = [*root.glob("*.py"), *root.glob("adapters/*.py"), *root.glob("runtime/*.py")]
    sources.append(root / "guest-context-template-v1.txt")
    sources.extend(_corpus_sources(root / "corpus"))
    sources = sorted(sources)
    inventory: JSONObject = {
        str(path.relative_to(root)): hashlib.sha256(_source_bytes(path)).hexdigest()
        for path in sources
    }
    inventory.update(
        {
            "adapters/resources/" + name: hashlib.sha256(resource_bytes(name)).hexdigest()
            for name in RESOURCE_HASHES
        }
    )
    return inventory


def _corpus_sources(root: Path) -> list[Path]:
    sources: list[Path] = []
    for directory_name, children, files in os.walk(root, followlinks=False):
        children[:] = sorted(name for name in children if name != "__pycache__")
        parent = Path(directory_name)
        for child in children:
            if not stat.S_ISDIR((parent / child).lstat().st_mode):
                raise BenchError("PROFILE_SOURCE_DIRECTORY_INVALID")
        sources.extend(parent / name for name in sorted(files) if not name.endswith(".pyc"))
    return sources


def implementation_hash() -> str:
    return hashlib.sha256(canonical_bytes(source_inventory())).hexdigest()


def get_profile(profile_id: str = "codex-dynamic-product-v1") -> AdapterProfile:
    if profile_id != "codex-dynamic-product-v1":
        raise BenchError("UNSUPPORTED_PROFILE")
    resource_bytes("catalog.json")
    control_hash = hashlib.sha256(resource_bytes("controls.json")).hexdigest()
    names = (
        "remote_only",
        "denied_mock_attempts",
        "registered_check_results",
        "patch_snapshot",
        "raw_trace",
        "terminal_integrity",
        "cancel_reap",
        "usage_observation",
        "builtin_host_execution_absent",
        "outside_task_journal",
        "isolated_helper_snapshot",
    )
    admitted, evidence = reviewed_admission(RESOURCES, implementation_hash())
    capabilities = {
        name: Capability(
            status="verified" if admitted else "unknown",
            evidence_ids=evidence,
            reason=None if admitted else "Current product QA pending.",
        )
        for name in names
    }
    for name in ("hard_money", "hard_token", "hard_provider_requests"):
        capabilities[name] = Capability(status="unsupported", reason="Provider cap unavailable.")
    return AdapterProfile(
        profile_id=profile_id,
        admitted=admitted,
        platform="macOS ARM64",
        binary_sha256=BINARY_SHA256,
        image_digest=IMAGE,
        control_sha256=control_hash,
        protocol_sha256=hashlib.sha256(resource_bytes("upstream-identities.json")).hexdigest(),
        tool_surface_sha256=hashlib.sha256(resource_bytes("tools.json")).hexdigest(),
        implementation_sha256=implementation_hash(),
        capabilities=capabilities,
        unavailable_details=[
            "Provider build, pricing and internal retries unknown.",
            "Product profile has reviewed admission."
            if admitted
            else "Product profile remains NOT_ADMITTED before QA.",
            "Upstream work and charges after local stop unknown.",
        ],
    )


def profile_inventory() -> list[AdapterProfile]:
    return [get_profile()]


def doctor(binary_path: Path | None = None, docker_path: Path | None = None) -> JSONObject:
    """No subprocess, account read, auth stat/reference, Docker connection or provisioning."""
    binary = binary_path or _which("codex")
    docker = docker_path or _which("docker")
    matched = False
    if binary is not None:
        info = binary.lstat()
        if stat.S_ISREG(info.st_mode):
            from bench.adapters.binary_identity import binary_digest

            try:
                matched = binary_digest(binary) == BINARY_SHA256
            except BenchError:
                matched = False
    return {
        "profile": get_profile().model_dump(mode="json"),
        "platform_matches": platform.system() == "Darwin" and platform.machine() == "arm64",
        "binary_matches": matched,
        "docker_client_present": docker is not None,
        "authentication": "unknown",
        "image_availability": "unknown",
        "entitlement": "unknown",
        "live_checks": "not_performed",
    }


def _which(name: str) -> Path | None:
    value = shutil.which(name)
    if value is None:
        return None
    try:
        return Path(value).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
