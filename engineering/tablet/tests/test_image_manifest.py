"""Tests for engineering/tablet/image_manifest.py.

Safety properties under test:
  * device paths (/dev/...) are refused everywhere,
  * the script contains no subprocess usage and no raw-disk writing,
  * manifest verification detects tampering,
  * rebuild mismatch is reported as a failure, not hidden,
  * ELF architecture checks distinguish ARM from non-ARM.

Run: python -m unittest discover -s engineering/tablet/tests -v
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

import image_manifest


def write_file(path, data):
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def fake_elf(machine, little_endian=True):
    header = bytearray(20)
    header[:4] = b"\x7fELF"
    header[4] = 1  # 32-bit
    header[5] = 1 if little_endian else 2
    order = "little" if little_endian else "big"
    header[18:20] = machine.to_bytes(2, order)
    return bytes(header) + b"\x00" * 64


class DevicePathTests(unittest.TestCase):
    def test_dev_paths_refused(self):
        for path in ("/dev/sda", "/dev/mmcblk0", "/dev", "/dev/../dev/sda"):
            with self.assertRaises(ValueError, msg=path):
                image_manifest.reject_device_path(path)

    def test_normal_paths_accepted(self):
        for path in ("build-out/sdcard.img", "/tmp/x.img", "img.bin"):
            self.assertEqual(image_manifest.reject_device_path(path), path)

    def test_create_refuses_dev_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = image_manifest.main(
                ["create", "--out-dir", tmp, "--image", "/dev/sda"])
        self.assertEqual(code, 2)


class ElfTests(unittest.TestCase):
    def test_arm_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_file(os.path.join(tmp, "zImage"),
                              fake_elf(image_manifest.EM_ARM))
            machine, name = image_manifest.elf_machine(path)
        self.assertEqual(machine, image_manifest.EM_ARM)
        self.assertEqual(name, "ARM")

    def test_non_arm_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_file(os.path.join(tmp, "x86bin"), fake_elf(62))
            machine, _ = image_manifest.elf_machine(path)
        self.assertEqual(machine, 62)

    def test_non_elf_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_file(os.path.join(tmp, "blob"), b"not elf at all")
            machine, reason = image_manifest.elf_machine(path)
        self.assertIsNone(machine)
        self.assertIn("not an ELF", reason)


class ManifestRoundTripTests(unittest.TestCase):
    def _build(self, tmp, rebuild_data=None):
        kernel = write_file(os.path.join(tmp, "zImage"),
                            fake_elf(image_manifest.EM_ARM))
        dtb = write_file(os.path.join(tmp, "board.dtb"), b"dtb-bytes")
        image = write_file(os.path.join(tmp, "sdcard.img"),
                           b"fake image bytes" * 100)
        argv = ["create", "--out-dir", tmp, "--image", image,
                "--component", "kernel=" + kernel,
                "--component", "dtb=" + dtb, "--elf", "kernel"]
        if rebuild_data is not None:
            rebuild = write_file(os.path.join(tmp, "rebuild.img"),
                                 rebuild_data)
            argv += ["--rebuild-image", rebuild]
        code = image_manifest.main(argv)
        with open(os.path.join(tmp, "image-manifest.json"),
                  encoding="utf-8") as fh:
            manifest = json.load(fh)
        return code, manifest

    def test_create_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, manifest = self._build(tmp)
            self.assertEqual(code, 0)
            self.assertFalse(manifest["safety"]["disk_writes"])
            statuses = {c["item"]: c["status"]
                        for c in manifest["checklist"]}
            self.assertEqual(statuses["Image artifact hashed"], "verified")
            self.assertEqual(
                statuses["ELF architecture (ARM) confirmed: kernel"],
                "verified")
            self.assertEqual(
                statuses["Physical microSD write"],
                "manual-operator-step-not-performed")
            ok, problems = image_manifest.verify_manifest(
                os.path.join(tmp, "image-manifest.json"))
            self.assertTrue(ok, problems)
            self.assertTrue(os.path.exists(
                os.path.join(tmp, "IMAGE-CHECKLIST.md")))

    def test_tampering_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._build(tmp)
            write_file(os.path.join(tmp, "zImage"), b"tampered")
            ok, problems = image_manifest.verify_manifest(
                os.path.join(tmp, "image-manifest.json"))
            self.assertFalse(ok)
            self.assertTrue(any("kernel" in p for p in problems))

    def test_rebuild_match_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, manifest = self._build(
                tmp, rebuild_data=b"fake image bytes" * 100)
            self.assertEqual(code, 0)
            statuses = {c["item"]: c["status"]
                        for c in manifest["checklist"]}
            self.assertEqual(
                statuses["Reproducible rebuild matches image"],
                "verified")

    def test_rebuild_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, manifest = self._build(tmp, rebuild_data=b"different")
            self.assertEqual(code, 1)
            statuses = {c["item"]: c["status"]
                        for c in manifest["checklist"]}
            self.assertEqual(
                statuses["Reproducible rebuild matches image"], "failed")

    def test_missing_image_leaves_checklist_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = image_manifest.main(["create", "--out-dir", tmp])
            self.assertEqual(code, 0)
            with open(os.path.join(tmp, "image-manifest.json"),
                      encoding="utf-8") as fh:
                manifest = json.load(fh)
            statuses = {c["item"]: c["status"]
                        for c in manifest["checklist"]}
            self.assertEqual(statuses["Image artifact hashed"], "pending")


class SourceHygieneTests(unittest.TestCase):
    def test_no_subprocess_or_disk_writing(self):
        path = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "image_manifest.py")
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn("import subprocess", source)
        self.assertNotIn("os.system", source)
        self.assertNotIn("dd if=", source)
        self.assertNotIn("/dev/sd", source)


if __name__ == "__main__":
    unittest.main()
