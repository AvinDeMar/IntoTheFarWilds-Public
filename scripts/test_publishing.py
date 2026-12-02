#!/usr/bin/env python3
"""Offline regression checks for release boundaries and deterministic exports."""
import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

spec = importlib.util.spec_from_file_location("publisher", Path(__file__).with_name("publish_art.py"))
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


class PublishingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.public = self.base / "public"
        self.public.mkdir()
        self.private = self.base / "private"
        self.private.mkdir()
        self.root_patch = patch.object(p, "ROOT", self.public)
        self.root_patch.start()
        self.selection = self.private / "selection.json"
        self.master = self.private / "master.png"
        image = Image.new("RGBA", (1024, 1024))
        image.paste((160, 100, 40, 255), (112, 212, 912, 812))
        image.save(self.master)
        self.items = [self.item("RES_EXAMPLE", 0), self.item("RES_SECOND", 1)]

    def tearDown(self):
        self.root_patch.stop()
        self.temp.cleanup()

    def item(self, cid, order):
        return dict(id=cid, name=cid, display_name=cid, kind="icon", category="resources",
                    group="Example", group_slug="01-example", group_order=1,
                    item_order=order, version="v001", source_path=str(self.master),
                    source_sha256=p.sha(self.master.read_bytes()), approval_status="Approved",
                    rights_status="cleared")

    def prepare(self, items=None, release="test.1"):
        self.selection.write_bytes(p.encoded({"items": self.items if items is None else items}))
        with contextlib.redirect_stdout(io.StringIO()):
            p.prepare(SimpleNamespace(selection=self.selection, state=None, release=release, date="2026-01-01"))

    def complete(self):
        for name in p.STATIC_FILES:
            target = self.public / name
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"fixture\n")
        with contextlib.redirect_stdout(io.StringIO()):
            p.seal(None)
        return p.verify(SimpleNamespace(private_profile=None, expected_icons=2))

    def snapshot(self):
        return {f.relative_to(self.public).as_posix(): (p.sha(f.read_bytes()), f.stat().st_mtime_ns)
                for f in self.public.rglob("*") if f.is_file()}

    def test_exact_crop_and_alpha_aware_resize(self):
        outputs = p.derivatives(self.master, "icon")
        for (raw, dimensions), size in zip(outputs, [(100, 80), (400, 320)]):
            with Image.open(io.BytesIO(raw)) as im:
                self.assertEqual(im.size, size)
                self.assertEqual(im.mode, "RGBA")
                self.assertFalse(im.info)
                self.assertEqual(im.getpixel((0, 0))[3], 0)
                self.assertEqual(im.getpixel((size[0] // 2, size[1] // 2)), (160, 100, 40, 255))
                # x=112 in the square becomes x=10 after the exact live crop.
                self.assertGreater(im.getpixel((int(size[0] * .11), size[1] // 2))[3], 240)

    def test_presentation_geometry_and_mirror_survive_order_updates(self):
        source = Image.new("RGBA", (1024, 1024))
        source.paste((160, 100, 40, 255), (310, 310, 630, 600))
        source.save(self.master)
        item = dict(self.items[0], source_sha256=p.sha(self.master.read_bytes()))
        crop = [250, 250, 750, 650]
        framed = dict(item, presentation={"crop_xyxy_exclusive": crop})
        mirrored = dict(item, presentation={"crop_xyxy_exclusive": crop, "mirror_x": True})
        outputs = p.derivatives(self.master, "icon", framed["presentation"])
        self.prepare([mirrored])
        first = p.read_catalog()["items"][0]
        for (raw, _), label in zip(outputs, ("thumbnail", "preview"), strict=True):
            with Image.open(io.BytesIO(raw)) as plain, Image.open(self.public / first[label]["path"]) as flip:
                self.assertEqual(plain.transpose(Image.Transpose.FLIP_LEFT_RIGHT).tobytes(), flip.tobytes())
        with patch.object(p, "derivatives", side_effect=AssertionError("cache miss")):
            self.prepare([item])
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.prepare([dict(item, presentation=None)], "test.2")
        self.assertEqual(before, self.snapshot())
        self.prepare([dict(item, item_order=3)], "test.2")
        second = p.read_catalog()["items"][0]
        self.assertEqual(first["presentation"], second["presentation"])
        self.assertEqual(first["preview"], second["preview"])
        for bad in ([250, 250, 700, 650], [350, 250, 850, 650], [-5, 0, 495, 400]):
            with self.assertRaises(ValueError):
                p.derivatives(self.master, "icon", {"crop_xyxy_exclusive": bad})

    def test_float_framing_supports_padding_and_verified_alpha_guard(self):
        image = Image.open(self.master).copy()
        image.putpixel((20, 600), (255, 0, 0, 1))
        image.save(self.master)
        style = {"crop_xyxy_exclusive": [-40, 80, 1080, 976],
                 "resampling": "float-lanczos", "alpha_guard_xyxy": [100, 200, 924, 824]}
        for (raw, _), size in zip(p.derivatives(self.master, "icon", style), [(100, 80), (400, 320)]):
            result = Image.open(io.BytesIO(raw))
            self.assertEqual(result.size, size)
            self.assertEqual(result.getpixel((0, 0)), (0, 0, 0, 0))
            self.assertEqual(result.getpixel((size[0] // 2, size[1] // 2)), (160, 100, 40, 255))
        for bad in (dict(style, alpha_guard_xyxy=[113, 212, 912, 812]),
                    dict(style, crop_xyxy_exclusive=[-1000, -1000, 1500, 1000]),
                    dict(style, resampling="nearest")):
            with self.assertRaises(ValueError):
                p.derivatives(self.master, "icon", bad)

    def test_idempotency_and_one_item_update(self):
        self.prepare()
        before = self.snapshot()
        self.prepare()
        self.assertEqual(before, self.snapshot())
        second = p.read_catalog()["items"][1]
        revised = self.private / "revised.png"
        image = Image.open(self.master).copy()
        image.paste((110, 120, 130, 255), (112, 212, 912, 812))
        image.save(revised)
        item = dict(self.items[0], source_path=str(revised), source_sha256=p.sha(revised.read_bytes()), version="v002")
        self.prepare([item], "test.2")
        after = self.snapshot()
        for label in ("thumbnail", "preview"):
            path = second[label]["path"]
            self.assertEqual(before[path], after[path])
        self.assertEqual(p.read_catalog()["items"][1], second)
        self.assertEqual(len(p.read_catalog()["items"]), 2)
        self.assertEqual(p.read_catalog()["items"][0]["thumbnail"]["path"], p.image_path(item, "thumbnail"))

    def test_reviewed_equipment_rotation_uses_rotated_crop_coordinates(self):
        image = Image.new("RGBA", (1024, 1024))
        image.paste((160, 100, 40, 255), (460, 215, 565, 810))
        image.save(self.master)
        presentation = {"rotation_degrees_ccw": 90, "crop_xyxy_exclusive": [180, 246, 845, 778],
                        "resampling": "float-lanczos"}
        item = dict(self.items[0], id="EQP_EXAMPLE", category="equipment", group="Picks",
                    group_slug="picks", source_sha256=p.sha(self.master.read_bytes()), presentation=presentation)
        self.prepare([item])
        selected = p.read_catalog()["items"][0]
        self.assertEqual(selected["thumbnail"]["path"], "art/icons/equipment/picks/eqp_example-thumbnail.png")
        with Image.open(self.public / selected["thumbnail"]["path"]) as thumbnail:
            x0, y0, x1, y1 = thumbnail.getchannel("A").getbbox()
            self.assertGreater(x1 - x0, 4 * (y1 - y0))
        for bad in (dict(presentation, rotation_degrees_ccw=float("nan")),
                    dict(presentation, crop_xyxy_exclusive=[380, 376, 645, 588])):
            with self.assertRaises(ValueError):
                p.derivatives(self.master, "icon", bad)

    def test_rights_or_hash_failure_writes_nothing(self):
        for changes in ({"rights_status": "unresolved"}, {"source_sha256": "0" * 64}):
            with self.assertRaises(ValueError):
                self.prepare([self.items[0], dict(self.items[1], **changes)])
            self.assertEqual(self.snapshot(), {})

    def test_missing_derivative_restores_without_new_release(self):
        self.prepare()
        item = p.read_catalog()["items"][0]
        path = self.public / item["preview"]["path"]
        original = path.read_bytes()
        path.unlink()
        self.prepare()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(p.read_catalog()["releases"], ["test.1"])

    def test_shared_ammunition_uses_one_image_pair(self):
        shared = dict(self.items[0], category="ammunition", group="Medium", group_slug="medium",
                      additional_groups=[dict(group="Large", group_slug="large", group_order=2, item_order=0)])
        large = dict(self.items[1], category="ammunition", group="Large", group_slug="large", group_order=2)
        self.prepare([shared, large])
        self.complete()
        catalog = p.read_catalog()
        self.assertEqual(len(catalog["items"]), 2)
        medium, large_group = p.groups(catalog)
        self.assertEqual([i["id"] for i in large_group[1]], [shared["id"], large["id"]])
        self.assertEqual(medium[1][0]["preview"], large_group[1][0]["preview"])
        with self.assertRaises(ValueError):
            p.validate_order([shared, dict(large, item_order=0)])

    def test_moving_to_two_groups_keeps_the_published_image_urls(self):
        original = dict(self.items[0], category="ammunition", group="Any", group_slug="any")
        large = dict(self.items[1], category="ammunition", group="Large", group_slug="large", group_order=2)
        self.prepare([original, large])
        before = p.read_catalog()["items"][0]
        moved = dict(original, group="Small", group_slug="small", additional_groups=[
            dict(group="Large", group_slug="large", group_order=2, item_order=0)
        ])
        self.prepare([moved], release="test.2")
        self.complete()
        catalog = p.read_catalog()
        groups = {members[0]["group"]: members for _, members in p.groups(catalog)}
        self.assertEqual(set(groups), {"Small", "Large"})
        self.assertEqual([i["id"] for i in groups["Small"]], [original["id"]])
        self.assertEqual([i["id"] for i in groups["Large"]], [original["id"], large["id"]])
        for label in ("thumbnail", "preview"):
            self.assertEqual(groups["Small"][0][label], before[label])
            self.assertEqual(groups["Large"][0][label], before[label])
        self.prepare([dict(moved, version="v002")], release="test.3")
        self.assertEqual(p.read_catalog()["items"][0]["preview"], before["preview"])

    def test_updated_artwork_keeps_urls_recorded_before_an_id_rename(self):
        self.prepare()
        catalog = p.read_catalog()
        renamed = catalog["items"][0]
        old_paths = {label: renamed[label]["path"] for label in ("thumbnail", "preview")}
        renamed["id"] = "RES_RENAMED"
        p.write_changed(self.public / p.CATALOG, p.encoded(catalog))
        self.prepare([dict(self.items[0], id=renamed["id"], version="v002")], release="test.2")
        self.complete()
        updated = p.read_catalog()["items"][0]
        self.assertEqual(updated["id"], renamed["id"])
        self.assertEqual(updated["version"], "v002")
        for label, path in old_paths.items():
            self.assertEqual(updated[label]["path"], path)

    def test_group_collision_writes_nothing(self):
        with self.assertRaises(ValueError):
            self.prepare([self.items[0], dict(self.items[1], group_slug="02-different")])
        self.assertEqual(self.snapshot(), {})

    def test_allowlist_and_tampering_fail_closed(self):
        self.prepare()
        self.complete()
        unexpected = self.public / "unexpected.txt"
        unexpected.write_text("not selected", encoding="utf-8")
        with self.assertRaises(ValueError):
            p.seal(None)
        unexpected.unlink()
        path = self.public / p.read_catalog()["items"][0]["preview"]["path"]
        path.write_bytes(path.read_bytes() + b"changed")
        with self.assertRaises(ValueError):
            p.verify(SimpleNamespace(private_profile=None, expected_icons=2))

    def test_approval_gate_prevents_network(self):
        args = SimpleNamespace(approval=None, private_profile=None, expected_icons=2, dry_run=False)
        with patch.object(p.subprocess, "check_output", side_effect=AssertionError("network forbidden")), self.assertRaises(ValueError):
            p.publish(args)
        self.prepare()
        self.complete()
        receipt = self.private / "approval.json"
        receipt.write_bytes(p.encoded({"approved": True, "catalog_sha256": "wrong"}))
        args.approval = receipt
        with patch.object(p, "git", return_value=b""), patch.object(p.subprocess, "check_output", side_effect=AssertionError("network forbidden")), self.assertRaises(ValueError):
            p.publish(args)

    def test_retirement_preserves_other_items_and_blocks_escape(self):
        self.prepare()
        before = self.snapshot()
        args = SimpleNamespace(ids="RES_EXAMPLE", release="../escape", date="2026-01-01")
        with self.assertRaises(ValueError):
            p.retire(args)
        self.assertEqual(before, self.snapshot())
        args.release = "test.2"
        with contextlib.redirect_stdout(io.StringIO()):
            p.retire(args)
        self.assertEqual([i["id"] for i in p.read_catalog()["items"]], ["RES_SECOND"])
        self.assertEqual(p.read_catalog()["retired"][0]["id"], "RES_EXAMPLE")
        for path in before:
            if "res_second" in path:
                self.assertEqual(before[path], self.snapshot()[path])

    def test_external_inputs_and_path_containment(self):
        with self.assertRaises(ValueError):
            p.private_path(self.public / "selection.json")
        with self.assertRaises(ValueError):
            p.safe_path(self.public, "../outside")


if __name__ == "__main__":
    unittest.main(verbosity=2)
