"""Unattended formatting of an extra recordings drive (lib/storage.sh).

EXTERNAL_DRIVE_DEVICE + FORMAT_EXTERNAL_DRIVE. Nothing here touches a real disk: lsblk, blkid,
findmnt, wipefs, parted, partprobe, udevadm, mkfs.ext4 and mount are stubs on PATH that read a
small "disk model" (files in a state folder) and log every call that would change something.
"""

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not available")

NEW_UUID = "0a1b2c3d-1111-2222-3333-444455556666"

# The disk model lives in $DISK_STATE:  type/<name>, fstype/<name>, pttype/<name>,
# mountpoint/<name>, labeluuid/<name> (lines "label uuid"), root_disks (names), known_uuids/<uuid>.
LSBLK = r"""#!/usr/bin/env bash
dev="${@: -1}"; name="${dev##*/}"
read_file() { cat "$DISK_STATE/$1/$name" 2>/dev/null; }
case "$*" in
  "-dnpro NAME,TYPE") for f in "$DISK_STATE"/type/*; do
      [[ "$(cat "$f")" == disk ]] && echo "/dev/${f##*/} disk"; done ;;
  "-ndo TYPE "*) read_file type ;;
  "-nro LABEL,UUID "*) read_file labeluuid ;;
  "-nro MOUNTPOINT "*) read_file mountpoint ;;
  "-nro FSTYPE "*) read_file fstype ;;
  "-ndo PTTYPE "*) read_file pttype ;;
  "-nsro NAME,TYPE "*) [[ -f "$DISK_STATE/root_disks" ]] && sed 's/$/ disk/' "$DISK_STATE/root_disks" ;;
esac
exit 0
"""
BLKID = r"""#!/usr/bin/env bash
case "$1" in
  -U) [[ -f "$DISK_STATE/known_uuids/$2" ]]; exit $? ;;
  -s) [[ -f "$DISK_STATE/new_uuid" ]] && cat "$DISK_STATE/new_uuid"; exit 0 ;;
esac
exit 0
"""
FINDMNT = "#!/usr/bin/env bash\necho /dev/sda2\n"
LOGGER = '#!/usr/bin/env bash\necho "{name} $*" >> "$STUB_LOG"\n{extra}exit "${{{rc}:-0}}"\n'


def stub(path, name, body):
    (path / name).write_text(body)
    (path / name).chmod(0o755)


@pytest.fixture
def box(tmp_path):
    """A fake machine: the system on sda, an empty disk sdb, stubs that log what they are asked."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "disks"
    for sub in ("type", "fstype", "pttype", "mountpoint", "labeluuid", "known_uuids"):
        (state / sub).mkdir(parents=True)
    (state / "root_disks").write_text("sda\n")
    (state / "type" / "sdb").write_text("disk\n")
    (state / "type" / "sda").write_text("disk\n")
    (state / "new_uuid").write_text(NEW_UUID + "\n")
    (tmp_path / "log").write_text("")
    (tmp_path / "fstab").write_text("UUID=aaaa / ext4 defaults 0 1\n")
    stub(bin_dir, "lsblk", LSBLK)
    stub(bin_dir, "blkid", BLKID)
    stub(bin_dir, "findmnt", FINDMNT)
    stub(bin_dir, "wipefs", LOGGER.format(name="wipefs", extra="", rc="WIPEFS_RC"))
    stub(bin_dir, "partprobe", LOGGER.format(name="partprobe", extra="", rc="NO_RC"))
    stub(bin_dir, "udevadm", LOGGER.format(name="udevadm", extra="", rc="NO_RC"))
    stub(bin_dir, "mount", LOGGER.format(name="mount", extra="", rc="NO_RC"))
    # parted makes the partition appear; mkfs.ext4 puts the label on it
    parted_extra = (
        'name="${1##*/}"; case "$name" in nvme*) p="${name}p1";; *) p="${name}1";; esac\n'
        'echo part > "$DISK_STATE/type/$p"\n'
    )
    stub(bin_dir, "parted", LOGGER.format(name="parted", extra=parted_extra, rc="PARTED_RC"))
    mkfs_extra = (
        'for a in "$@"; do :; done; part="$a"; name="${part##*/}"\n'
        'disk="${name%1}"; disk="${disk%p}"\n'
        'echo "nvr-storage $(cat "$DISK_STATE/new_uuid")" >> "$DISK_STATE/labeluuid/$disk"\n'
        'touch "$DISK_STATE/known_uuids/$(cat "$DISK_STATE/new_uuid")"\n'
    )
    stub(bin_dir, "mkfs.ext4", LOGGER.format(name="mkfs.ext4", extra=mkfs_extra, rc="MKFS_RC"))
    return tmp_path


def sh(box, body, stdin=None, **env):
    full = {
        "PATH": f"{box / 'bin'}:{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "STUB_LOG": str(box / "log"),
        "DISK_STATE": str(box / "disks"),
        "EDGE_SERVER_DIR": str(box / "app"),
        "EDGE_STORAGE_DIR": str(box / "storage"),
        "FSTAB_FILE": str(box / "fstab"),
        "HOST_PLATFORM": "generic",
        "BATCH_MODE": "true",
    }
    full.update({k: str(v) for k, v in env.items()})
    prelude = (
        f"source {shlex.quote(str(REPO / 'deploy-edge-server.sh'))}\n"
        "log() { printf '%s\\n' \"$*\"; }\n"
        "info() { printf '%s\\n' \"$*\"; }; warn() { printf '%s\\n' \"$*\"; }\n"
        "success() { printf '%s\\n' \"$*\"; }; error() { printf '%s\\n' \"$*\"; }\n"
    )
    return subprocess.run(
        [BASH, "-c", prelude + body],
        capture_output=True,
        text=True,
        env=full,
        timeout=60,
        input=stdin,
    )


def calls(box):
    return (box / "log").read_text()


def changed_something(box):
    text = calls(box)
    return any(w in text for w in ("wipefs", "parted", "mkfs.ext4"))


def disk(box, name, **files):
    for kind, value in files.items():
        (box / "disks" / kind / name).write_text(value)


YES = {"EXTERNAL_DRIVE_DEVICE": "/dev/sdb", "FORMAT_EXTERNAL_DRIVE": "yes-erase-/dev/sdb"}


class TestNothingByDefault:
    def test_no_settings_no_action_and_no_change(self, box):
        r = sh(box, "external_drive_plan; echo plan=[$DRIVE_PLAN]")
        assert r.returncode == 0 and "plan=[]" in r.stdout
        assert calls(box) == ""

    def test_a_device_without_the_confirmation_formats_nothing(self, box):
        r = sh(
            box, "external_drive_plan; echo plan=[$DRIVE_PLAN]", EXTERNAL_DRIVE_DEVICE="/dev/sdb"
        )
        assert r.returncode == 0 and "plan=[]" in r.stdout
        assert "without FORMAT_EXTERNAL_DRIVE" in r.stdout
        assert not changed_something(box)

    def test_the_default_deploy_is_not_asked_anything_new(self):
        text = (REPO / "lib" / "config.sh").read_text()
        assert 'EXTERNAL_DRIVE_DEVICE="${EXTERNAL_DRIVE_DEVICE:-}"' in text
        assert 'FORMAT_EXTERNAL_DRIVE="${FORMAT_EXTERNAL_DRIVE:-}"' in text
        assert 'EXTERNAL_DRIVE_ERASE_EXISTING="${EXTERNAL_DRIVE_ERASE_EXISTING:-false}"' in text


class TestRefusals:
    def refuse(self, box, reason, **env):
        r = sh(box, "external_drive_plan", **env)
        assert r.returncode != 0, r.stdout
        assert reason in r.stdout, r.stdout
        assert not changed_something(box)
        return r

    def test_confirmation_must_repeat_the_device(self, box):
        for wrong in ("yes", "yes-erase-/dev/sdc", "yes-erase-sdb", "YES-ERASE-/dev/sdb", "true"):
            self.refuse(
                box,
                "must be exactly yes-erase-/dev/sdb",
                EXTERNAL_DRIVE_DEVICE="/dev/sdb",
                FORMAT_EXTERNAL_DRIVE=wrong,
            )

    def test_confirmation_without_a_device(self, box):
        self.refuse(box, "EXTERNAL_DRIVE_DEVICE is not", FORMAT_EXTERNAL_DRIVE="yes-erase-/dev/sdb")

    @pytest.mark.parametrize(
        "dev", ["/dev/sdb1", "sdb", "/dev/disk/by-id/x", "/dev/sd", "/dev/../dev/sdb", "/dev/loop0"]
    )
    def test_only_whole_disks_by_plain_name(self, box, dev):
        self.refuse(
            box,
            "must be a whole disk",
            EXTERNAL_DRIVE_DEVICE=dev,
            FORMAT_EXTERNAL_DRIVE=f"yes-erase-{dev}",
        )

    def test_a_device_that_is_not_there(self, box):
        env = {"EXTERNAL_DRIVE_DEVICE": "/dev/sdz", "FORMAT_EXTERNAL_DRIVE": "yes-erase-/dev/sdz"}
        self.refuse(box, "is not a disk on this machine", **env)

    def test_the_system_disk(self, box):
        env = {"EXTERNAL_DRIVE_DEVICE": "/dev/sda", "FORMAT_EXTERNAL_DRIVE": "yes-erase-/dev/sda"}
        self.refuse(box, "is the system disk", **env)

    def test_the_system_disk_behind_lvm(self, box):
        (box / "disks" / "root_disks").write_text("sdb\n")  # lsblk -s: the LV's disk is sdb
        self.refuse(box, "is the system disk", **YES)

    def test_a_mounted_drive(self, box):
        disk(box, "sdb", mountpoint="/media/usb\n")
        self.refuse(box, "is in use at /media/usb", **YES)

    def test_swap_counts_as_in_use(self, box):
        disk(box, "sdb", mountpoint="[SWAP]\n")
        self.refuse(box, "in use", **YES)

    def test_a_drive_with_a_filesystem(self, box):
        disk(box, "sdb", fstype="ext4\n")
        self.refuse(box, "already has data (file system ext4)", **YES)

    def test_a_drive_with_only_a_partition_table(self, box):
        disk(box, "sdb", pttype="gpt\n")
        self.refuse(box, "partition table gpt", **YES)

    def test_a_raid_or_lvm_member_is_data_too(self, box):
        disk(box, "sdb", fstype="linux_raid_member\n")
        self.refuse(box, "linux_raid_member", **YES)

    def test_a_uuid_that_points_at_an_existing_drive_is_ambiguous(self, box):
        (box / "disks" / "known_uuids" / "dead-beef").write_text("")
        self.refuse(box, "would be ambiguous", EXTERNAL_DRIVE_UUID="dead-beef", **YES)

    def test_existing_recordings_would_be_hidden_by_the_mount(self, box):
        rec = box / "storage" / "frigate" / "recordings"
        rec.mkdir(parents=True)
        (rec / "a.mp4").write_text("x")
        self.refuse(box, "would hide them", **YES)

    def test_empty_folders_are_no_obstacle(self, box):
        (box / "storage" / "frigate" / "recordings").mkdir(parents=True)
        r = sh(box, "external_drive_plan; echo plan=[$DRIVE_PLAN]", **YES)
        assert r.returncode == 0 and "plan=[format]" in r.stdout


class TestFormat:
    def test_an_empty_disk_with_both_settings_is_formatted(self, box):
        r = sh(
            box, "external_drive_plan; format_external_drive; echo uuid=$EXTERNAL_DRIVE_UUID", **YES
        )
        assert r.returncode == 0, r.stdout
        log = calls(box)
        assert "wipefs -a /dev/sdb" in log
        assert "parted /dev/sdb --script mklabel gpt mkpart primary ext4 0% 100%" in log
        assert "mkfs.ext4 -q -L nvr-storage /dev/sdb1" in log
        assert f"uuid={NEW_UUID}" in r.stdout
        assert log.index("wipefs") < log.index("parted") < log.index("mkfs.ext4")

    def test_nvme_partitions_are_named_with_a_p(self, box):
        disk(box, "nvme1n1", type="disk\n")
        env = {
            "EXTERNAL_DRIVE_DEVICE": "/dev/nvme1n1",
            "FORMAT_EXTERNAL_DRIVE": "yes-erase-/dev/nvme1n1",
        }
        r = sh(box, "external_drive_plan; format_external_drive", **env)
        assert r.returncode == 0, r.stdout
        assert "mkfs.ext4 -q -L nvr-storage /dev/nvme1n1p1" in calls(box)

    def test_existing_data_is_erased_only_when_said_so_too(self, box):
        disk(box, "sdb", fstype="ntfs\n", pttype="dos\n")
        r = sh(box, "external_drive_plan; format_external_drive", **YES)
        assert r.returncode != 0 and not changed_something(box)
        r = sh(
            box,
            "external_drive_plan; format_external_drive",
            EXTERNAL_DRIVE_ERASE_EXISTING="true",
            **YES,
        )
        assert r.returncode == 0, r.stdout
        assert "will be erased" in r.stdout and "mkfs.ext4" in calls(box)

    def test_a_failing_step_stops_the_deploy(self, box):
        for failing in ("WIPEFS_RC", "PARTED_RC", "MKFS_RC"):
            r = sh(box, "external_drive_plan; format_external_drive", **{failing: "1"}, **YES)
            assert r.returncode != 0, failing
            assert "EXTERNAL_DRIVE_UUID" not in r.stdout

    def test_running_again_finds_the_label_and_does_not_format_twice(self, box):
        sh(box, "external_drive_plan; format_external_drive", **YES)
        before = calls(box)
        r = sh(box, "external_drive_plan; echo plan=[$DRIVE_PLAN] uuid=$EXTERNAL_DRIVE_UUID", **YES)
        assert r.returncode == 0, r.stdout
        assert "plan=[ready]" in r.stdout and f"uuid={NEW_UUID}" in r.stdout
        assert "not formatting it again" in r.stdout
        assert calls(box) == before

    def test_a_prepared_drive_is_used_even_without_the_confirmation(self, box):
        disk(box, "sdb", labeluuid=f"nvr-storage {NEW_UUID}\n")
        r = sh(
            box,
            "external_drive_plan; echo uuid=$EXTERNAL_DRIVE_UUID",
            EXTERNAL_DRIVE_DEVICE="/dev/sdb",
        )
        assert f"uuid={NEW_UUID}" in r.stdout and not changed_something(box)

    def test_a_uuid_that_disagrees_with_the_prepared_drive_is_refused(self, box):
        disk(box, "sdb", labeluuid=f"nvr-storage {NEW_UUID}\n")
        r = sh(box, "external_drive_plan", EXTERNAL_DRIVE_UUID="other", **YES)
        assert r.returncode != 0 and "fix one of them" in r.stdout

    def test_a_stale_uuid_is_replaced_with_a_warning(self, box):
        r = sh(
            box,
            "external_drive_plan; format_external_drive; echo uuid=$EXTERNAL_DRIVE_UUID",
            EXTERNAL_DRIVE_UUID="gone",
            **YES,
        )
        assert r.returncode == 0 and "is not on this machine" in r.stdout
        assert f"uuid={NEW_UUID}" in r.stdout

    def test_openmediavault_leaves_drives_to_omv(self, box):
        r = sh(box, "external_drive_plan; echo plan=[$DRIVE_PLAN]", HOST_PLATFORM="omv", **YES)
        assert (
            r.returncode == 0 and "plan=[]" in r.stdout and "ignored on OpenMediaVault" in r.stdout
        )
        assert not changed_something(box)


class TestMountedByUuid:
    def test_formatted_drive_goes_into_fstab_with_nofail_and_noatime_and_is_mounted(self, box):
        r = sh(box, "configure_storage", **YES)
        assert r.returncode == 0, r.stdout
        fstab = (box / "fstab").read_text()
        entry = next(ln for ln in fstab.splitlines() if ln.startswith(f"UUID={NEW_UUID}"))
        assert f"{box / 'storage'} auto " in entry
        opts = entry.split()[3].split(",")
        assert "nofail" in opts and "noatime" in opts
        assert f"mount {box / 'storage'}" in calls(box)
        assert (box / "storage" / "frigate" / "recordings").is_dir()

    def test_a_second_run_changes_neither_the_disk_nor_fstab(self, box):
        sh(box, "configure_storage", **YES)
        fstab, log = (box / "fstab").read_text(), calls(box)
        r = sh(box, "configure_storage", **YES)
        assert r.returncode == 0, r.stdout
        assert (box / "fstab").read_text() == fstab
        assert calls(box).count("mkfs.ext4") == log.count("mkfs.ext4") == 1

    def test_a_deploy_that_asks_for_nothing_new_keeps_its_fstab_options(self, box):
        (box / "disks" / "known_uuids" / "1234-ABCD").write_text("")
        r = sh(box, "configure_storage", EXTERNAL_DRIVE_UUID="1234-ABCD")
        assert r.returncode == 0, r.stdout
        entry = next(ln for ln in (box / "fstab").read_text().splitlines() if "1234-ABCD" in ln)
        assert "noatime" not in entry
        assert not changed_something(box)

    def test_a_refusal_leaves_fstab_and_the_disk_alone(self, box):
        disk(box, "sdb", fstype="ext4\n")
        before = (box / "fstab").read_text()
        r = sh(box, "configure_storage", **YES)
        assert r.returncode != 0
        assert (box / "fstab").read_text() == before and not changed_something(box)


class TestWiring:
    def test_the_confirmation_is_never_saved_for_auto(self, box):
        r = sh(
            box,
            "save_settings; cat $SETTINGS_FILE",
            EXTERNAL_DRIVE_UUID=NEW_UUID,
            **YES,
        )
        assert f"EXTERNAL_DRIVE_UUID={NEW_UUID}" in r.stdout
        for name in ("FORMAT_EXTERNAL_DRIVE", "EXTERNAL_DRIVE_DEVICE", "ERASE_EXISTING"):
            assert name not in r.stdout

    def test_the_checks_run_in_preflight_before_the_questions(self):
        text = (REPO / "lib" / "preflight.sh").read_text()
        body = text[text.index("preflight_checks() {") :]
        assert body.index("external_drive_plan") < body.index("read -rp")
        assert body.index("os_require") < body.index("external_drive_plan")

    def test_the_format_step_runs_inside_configure_storage_before_the_uuid_is_used(self):
        text = (REPO / "lib" / "storage.sh").read_text()
        body = text[text.index("configure_storage() {") :]
        assert body.index("format_external_drive") < body.index('-z "$EXTERNAL_DRIVE_UUID"')


class TestChooseDriveToFormat:
    """The manual run: repartition a disk from an old NAS (zfs_member, no usable UUID)."""

    BODY = "choose_drive_to_format; echo plan=$DRIVE_PLAN dev=$EXTERNAL_DRIVE_DEVICE"

    def nas(self, box):
        disk(box, "sdb", fstype="zfs_member\n", pttype="gpt\n")

    def test_a_confirmed_old_nas_disk_is_planned_for_formatting(self, box):
        self.nas(box)
        r = sh(box, self.BODY, stdin="sdb\nyes-erase-/dev/sdb\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "plan=format dev=/dev/sdb" in r.stdout
        assert "will be erased" in r.stdout
        assert not changed_something(box)  # only the plan: the format runs in configure_storage

    def test_the_system_disk_is_not_offered_and_cannot_be_picked(self, box):
        self.nas(box)
        r = sh(box, self.BODY, stdin="sda\n\n")
        assert "Pick one of: /dev/sdb" in r.stdout
        assert "plan= dev=" in r.stdout and not changed_something(box)

    def test_boot_disk_behind_lvm_is_not_offered(self, box):
        (box / "disks" / "root_disks").write_text("sda\n")
        r = sh(box, self.BODY, stdin="\n")
        assert "Pick one" not in r.stdout and "Repartition a disk" in r.stdout

    def test_a_mounted_disk_is_not_offered(self, box):
        disk(box, "sdb", mountpoint="/media/usb\n")
        r = sh(box, self.BODY, stdin="sdb\n")
        assert "No unused whole disk" in r.stdout and "plan= dev=" in r.stdout

    @pytest.mark.parametrize("typed", ["yes\n", "yes-erase-/dev/sdc\n", "\n"])
    def test_anything_but_the_exact_confirmation_leaves_the_disk_alone(self, box, typed):
        self.nas(box)
        r = sh(box, self.BODY, stdin="sdb\n" + typed)
        assert "plan= dev=" in r.stdout and not changed_something(box)

    def test_enter_skips(self, box):
        self.nas(box)
        r = sh(box, self.BODY, stdin="\n")
        assert "Skipped" in r.stdout and "plan= dev=" in r.stdout

    def test_boot_partition_disk_is_refused_by_the_plan_too(self, box):
        # /boot and /boot/efi on another disk than /: the plan reads all three mount points
        (box / "bin" / "findmnt").write_text("#!/usr/bin/env bash\necho /dev/sdb1\n")
        (box / "disks" / "root_disks").write_text("sdb\n")
        r = sh(box, "external_drive_plan", **YES)
        assert r.returncode != 0 and "system disk" in r.stdout + r.stderr

    def test_an_imported_zfs_pool_is_refused(self, box):
        stub(box / "bin", "zpool", "#!/usr/bin/env bash\necho '  /dev/sdb2  ONLINE'\n")
        self.nas(box)
        r = sh(box, "external_drive_plan", EXTERNAL_DRIVE_ERASE_EXISTING="true", **YES)
        assert r.returncode != 0 and "imported ZFS pool" in r.stdout + r.stderr

    def test_old_partitions_are_wiped_before_the_disk_is_repartitioned(self, box):
        lsblk = (
            (box / "bin" / "lsblk")
            .read_text()
            .replace(
                'case "$*" in',
                'case "$*" in\n  "-nrpo NAME,TYPE"*) printf "/dev/sdb1 part\\n/dev/sdb2 part\\n" ;;',
                1,
            )
        )
        (box / "bin" / "lsblk").write_text(lsblk)
        r = sh(box, "external_drive_plan; format_external_drive", **YES)
        assert r.returncode == 0, r.stdout
        log = calls(box)
        assert (
            log.index("wipefs -a /dev/sdb1")
            < log.index("wipefs -a /dev/sdb\n")
            < log.index("parted")
        )
        assert "wipefs -a /dev/sdb2" in log

    def test_preflight_offers_it_in_the_uuid_question(self):
        text = (REPO / "lib" / "preflight.sh").read_text()
        assert "choose_drive_to_format" in text
        assert text.index('read -rp "Enter UUID') < text.index("choose_drive_to_format")
