"""The bootstrap package's files: the unit's boot ordering, the sudo rule and the tarball."""

import configparser
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from node import build
from node import sharpwire_node as helper

NODE = Path(build.__file__).parent


def unit() -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read(NODE / "sharpwire-restore.service")
    return parser


def test_the_restore_unit_runs_before_networking_and_after_sysctl() -> None:
    # docs/later-proxmox.md#apply-nodes, tested through a reboot in spikes/node-linux/ (Q3).
    u = unit()
    assert u["Unit"]["DefaultDependencies"] == "no"
    assert u["Unit"]["RequiresMountsFor"] == "/var/lib/sharpwire"
    assert u["Unit"]["ConditionPathExists"] == "/var/lib/sharpwire/armed"
    assert set(u["Unit"]["After"].split()) == {
        "local-fs.target",
        "systemd-sysctl.service",
        "pvenetcommit.service",
        "systemd-journald.socket",
    }
    assert set(u["Unit"]["Before"].split()) == {
        "network-pre.target",
        "networking.service",
        "frr.service",
        "pve-sdn-commit.service",
        "pve-cluster.service",
        "corosync.service",
        "shutdown.target",
    }
    assert u["Unit"]["Conflicts"] == "shutdown.target"
    assert u["Service"]["TimeoutStartSec"] == "5min"
    assert u["Service"]["ExecStart"] == "/usr/local/sbin/sharpwire-node boot-restore"
    assert u["Install"]["WantedBy"] == "sysinit.target"


def test_the_paths_agree() -> None:
    helper_node = helper.Node()
    assert helper_node.self_path == "/usr/local/sbin/sharpwire-node"
    assert str(helper_node.marker) == unit()["Unit"]["ConditionPathExists"]
    sudoers = (NODE / "sudoers").read_text()
    assert "sharpwire ALL=(root) NOPASSWD: /usr/local/sbin/sharpwire-node\n" in sudoers
    assert "helper=/usr/local/sbin/sharpwire-node\n" in (NODE / "install.sh").read_text()


def test_install_sh_parses() -> None:
    subprocess.run(["bash", "-n", str(NODE / "install.sh")], check=True)


def install(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(NODE / "install.sh"), *args], capture_output=True, text=True, check=False)


@pytest.fixture
def public_key(tmp_path: Path) -> str:
    """A key made here. install.sh checks keys with ssh-keygen, which refuses to run for a user without a passwd
    entry (as on some CI runners), so these tests need one that works."""
    if shutil.which("ssh-keygen") is None:
        pytest.skip("needs ssh-keygen")
    made = subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "sharpwire", "-f", str(tmp_path / "key")],
        capture_output=True,
        check=False,
    )
    if made.returncode != 0:
        pytest.skip(f"ssh-keygen doesn't run here: {made.stderr.decode(errors='replace').strip()}")
    return (tmp_path / "key.pub").read_text().strip()


# The arguments are checked before the root check, so a non-root run gets as far as "run this as root" only when
# they're good. Nothing is changed either way.
needs_non_root = pytest.mark.skipif(os.geteuid() == 0, reason="as root install.sh would go on to install")


@needs_non_root
@pytest.mark.parametrize(
    "address", ["2001:db8:100::5", "2001:db8:100::/64", "192.0.2.5", "192.0.2.0/24", "192.0.2.5/24"]
)
def test_install_sh_takes_an_address_or_prefix(public_key: str, address: str) -> None:
    result = install("--key", public_key, "--from", address)
    assert (result.returncode, result.stderr) == (1, "install.sh: run this as root.\n")


@needs_non_root
@pytest.mark.parametrize(
    "address",
    ["controller.example", "1.2.3", "300.1.1.1", "192.0.2.5/33", "2001:db8::/129", "::g", '::1",no-pty', "1.2.3.4 "],
)
def test_install_sh_refuses_a_from_that_isnt_an_address(public_key: str, address: str) -> None:
    result = install("--key", public_key, "--from", address)
    assert result.returncode == 1
    assert "--from must be an IP address or prefix" in result.stderr


@needs_non_root
def test_install_sh_checks_the_key_and_that_both_are_given(public_key: str) -> None:
    assert "--key needs --from" in install("--key", public_key).stderr
    assert "--from needs --key" in install("--from", "192.0.2.5").stderr
    assert "isn't an SSH public key" in install("--key", "ssh-ed25519 AAAA", "--from", "192.0.2.5").stderr
    with_options = install("--key", f'command="/bin/sh" {public_key}', "--from", "192.0.2.5")
    assert "without options" in with_options.stderr
    assert install("--bogus").returncode == 2


def test_install_sh_uses_the_helpers_lock() -> None:
    assert f"lock={helper.Node().path('/run/sharpwire-node.lock')}\n" in (NODE / "install.sh").read_text()


def test_the_tarball_is_reproducible_and_complete(tmp_path: Path) -> None:
    first = build.build(tmp_path / "a")
    second = build.build(tmp_path / "b")
    assert first.name == f"sharpwire-node-{helper.VERSION}.tar.gz"
    assert first.read_bytes() == second.read_bytes()
    with tarfile.open(first) as tar:
        members = {m.name: m for m in tar.getmembers()}
    prefix = f"sharpwire-node-{helper.VERSION}"
    assert set(members) == {f"{prefix}/{name}" for name in build.CONTENTS}
    assert members[f"{prefix}/install.sh"].mode == 0o755
    assert members[f"{prefix}/sharpwire_node.py"].mode == 0o755
    assert all(m.uid == 0 and m.gid == 0 for m in members.values())
