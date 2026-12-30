"""python3 -m unittest test_card_import   (uses temp folders only; Linux)"""
import os
import tempfile
import unittest
from unittest import mock

import card_import as c


class ImportTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.src, self.dst = t.name + "/card", t.name + "/drive"
        os.makedirs(self.dst + "/" + c.MARKER)
        self.put("DCIM/Camera01/VID_1.insv", b"a" * (12 * 1024 * 1024))
        self.put("DCIM/Camera01/LRV_1.lrv", b"b" * 1000)
        self.put("MISC/Camera01/x.pb", b"")
        self.put(".hidden/odd name é.xyz", b"?")
        p = mock.patch.object(c, "RESERVE", 0)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(c.stopping.clear)

    def put(self, rel, data):
        p = os.path.join(self.src, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)

    def imp(self, card="A"):
        i = c.Importer(self.src, self.dst, card, "Insta360 X5")
        self.addCleanup(i.close)
        return i

    def out(self, rel):
        return os.path.join(self.dst, "Insta360 X5", rel)

    def test_copies_everything_and_leaves_card_alone(self):
        before = c.list_files(self.src)
        res = self.imp().run()
        self.assertEqual((res["files"], res["new"]), (4, 4))
        self.assertEqual(c.list_files(self.src), before)
        self.assertEqual(c.list_files(self.dst + "/Insta360 X5"), before)

    def test_second_insert_copies_only_new(self):
        self.imp().run()
        self.put("DCIM/Camera01/VID_2.insv", b"new")
        self.assertEqual(self.imp().run()["new"], 1)

    def test_deleted_copy_is_copied_again(self):
        self.imp().run()
        os.unlink(self.out("DCIM/Camera01/VID_1.insv"))
        self.assertEqual(self.imp().run()["new"], 1)

    def test_same_name_other_content_keeps_both(self):
        self.imp().run()
        self.put("DCIM/Camera01/LRV_1.lrv", b"other")
        self.imp("B").run()
        names = os.listdir(self.out("DCIM/Camera01"))
        self.assertEqual(len([n for n in names if n.startswith("LRV_1") and n.endswith(".lrv")]), 2)
        with open(self.out("DCIM/Camera01/LRV_1.lrv"), "rb") as f:
            self.assertEqual(f.read(), b"b" * 1000)

    def test_corrupted_copy_is_caught_and_redone(self):
        i, real, hits = self.imp(), c.Importer.copy, []

        def bad(this, rel, meta):
            sha, dest = real(this, rel, meta)
            if rel.endswith("VID_1.insv") and not hits:
                hits.append(1)
                with open(os.path.join(self.dst, dest), "r+b") as f:
                    f.write(b"X")
            return sha, dest
        with mock.patch.object(c.Importer, "copy", bad):
            i.run()
        self.assertEqual(c.hash_file(self.out("DCIM/Camera01/VID_1.insv")),
                         c.hash_file(self.src + "/DCIM/Camera01/VID_1.insv"))

    def test_always_corrupt_fails(self):
        with mock.patch.object(c.Importer, "verify", lambda *a: False):
            with self.assertRaises(c.ImportFailed):
                self.imp().run()

    def test_interrupted_then_resumed(self):
        i, real, n = self.imp(), c.Importer.copy, []

        def pull(this, rel, meta):
            n.append(rel)
            if len(n) == 3:
                raise OSError(5, "Input/output error")
            return real(this, rel, meta)
        with mock.patch.object(c.Importer, "copy", pull), self.assertRaises(OSError):
            i.run()
        res = self.imp().run()
        self.assertEqual(res["new"], 2)
        self.assertEqual(c.list_files(self.dst + "/Insta360 X5"), c.list_files(self.src))

    def test_stop_leaves_no_partial(self):
        c.stopping.set()
        with self.assertRaises(c.Stopped):
            self.imp().run()
        self.assertFalse([f for f in c.list_files(self.dst) if f.endswith(".partial")])

    def test_unreadable_folder_is_an_error(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        os.chmod(self.src + "/.hidden", 0)
        self.addCleanup(os.chmod, self.src + "/.hidden", 0o755)
        with self.assertRaises(PermissionError):
            self.imp().run()

    def test_drive_missing_or_full(self):
        with mock.patch.object(c, "RESERVE", 10**18), self.assertRaises(c.ImportFailed):
            self.imp().run()
        os.rename(self.dst + "/" + c.MARKER, self.dst + "/gone")
        with self.assertRaises(c.ImportFailed):
            self.imp()

    def test_detection(self):
        self.assertTrue(c.is_insta360(self.src, ""))
        with tempfile.TemporaryDirectory() as t:
            os.makedirs(t + "/DCIM/100CANON")
            self.assertFalse(c.is_insta360(t, "EOS_DIGITAL"))
            self.assertTrue(c.is_insta360(t, "Insta360 X5"))

    def find(self, mounts=(), **parts):
        """parts: mmcblk0p1="exfat" and so on."""
        with tempfile.TemporaryDirectory() as t:
            for p in parts:
                os.makedirs(f"{t}/{p.rsplit('p', 1)[0]}/{p}")
            with mock.patch.object(c, "mounted", lambda: set(mounts)), \
                    mock.patch.object(c, "probe", lambda d: {"TYPE": parts[d[5:]], "UUID": "U", "LABEL": "X"}):
                return c.find_card(t)

    def test_slot(self):
        self.assertEqual(self.find(mmcblk0p1="exfat"), ("/dev/mmcblk0p1", "U", "X"))
        self.assertEqual(self.find(sda1="exfat"), None)
        self.assertEqual(self.find(mmcblk0p1="vfat", mmcblk0p2="ext4"), None)
        self.assertEqual(self.find(["/dev/mmcblk0p1"], mmcblk0p1="exfat"), None)
        self.assertEqual(self.find(mmcblk0p1="vfat", mmcblk0p2="ext4", mmcblk1p1="exfat"),
                         ("/dev/mmcblk1p1", "U", "X"))
        self.assertEqual(self.find(), None)

    def test_probe_unescapes_labels(self):
        out = mock.Mock(stdout="TYPE=exfat\nLABEL=Insta360\\ X5\n")
        with mock.patch.object(c.subprocess, "run", return_value=out):
            self.assertEqual(c.probe("/dev/x"), {"TYPE": "exfat", "LABEL": "Insta360 X5"})


class ScreenTest(unittest.TestCase):
    def test_render(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("no Pillow")
        for args in (("INSTA360 IMPORT", "Copying 43%", "12 min left", 43),
                     ("ALL VERIFIED", "SAFE TO REMOVE", "397 files, 393 new"),
                     ("DON'T WIPE CARD", "Card pulled early", "Reinsert to continue")):
            image = c.render(*args)
            self.assertEqual((image.size, image.mode), ((128, 64), "1"))


if __name__ == "__main__":
    unittest.main()
