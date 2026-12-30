from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asmr_marked as app


class UserLibraryRemovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.music = self.root / "Music" / "asmr"
        self.staging = self.root / "Music" / ".asmr-staging"
        self.downloads = self.root / "Downloads"
        self.work = self.music / "RJ123456"
        self.work.mkdir(parents=True)
        self.staging.mkdir(parents=True)
        self.downloads.mkdir(parents=True)
        self.audio = self.work / "001 track.m4a"
        self.audio.write_bytes(b"keep this source audio")
        self.key = str(self.audio.resolve())

    def tearDown(self):
        self.temp.cleanup()

    def test_user_exclusion_preserves_existing_source_file(self):
        record = {
            "persistent_id": "OLD-PID",
            "cloud_status": "not-found",
            "local_removed": False,
            "manual_review_required": True,
            "manual_review_reason": "old reason",
        }
        original = self.audio.read_bytes()

        app.mark_user_excluded_from_music(self.key, record, "user removed from library")

        self.assertTrue(record["user_excluded_from_music"])
        self.assertEqual(record["cloud_status"], "user-excluded")
        self.assertTrue(record["user_excluded_local_file_retained"])
        self.assertFalse(record["local_removed"])
        self.assertNotIn("manual_review_required", record)
        self.assertEqual(self.audio.read_bytes(), original)

    def test_legacy_query_applescript_trims_input_file_line_ending(self):
        script = app.LEGACY_ALBUM_TRACKS_APPLESCRIPT
        self.assertIn("if rawText ends with linefeed then", script)
        self.assertIn("set expectedNames to items 3 thru -1 of fields", script)

    def test_sidecars_are_safe_but_untracked_audio_blocks_completion(self):
        manifest = {}
        (self.work / ".recover").write_text("[]", encoding="utf-8")
        (self.work / "RJ123456.json").write_text("{}", encoding="utf-8")
        self.audio.unlink()

        self.assertFalse(app.work_directory_has_unresolved_audio(self.work, manifest))

        self.audio.write_bytes(b"audio retained by user exclusion")
        manifest[self.key] = {"user_excluded_from_music": True}
        self.assertFalse(app.work_directory_has_unresolved_audio(self.work, manifest))

        manifest[self.key] = {"persistent_id": "PID", "cloud_status": "uploaded"}
        self.assertTrue(app.work_directory_has_unresolved_audio(self.work, manifest))

    def test_rated_works_are_excluded_from_normal_download_queue(self):
        state = {
            "works": {
                "123456": {
                    "phase": "rated",
                    "source_ref": "RJ123456",
                }
            }
        }
        self.assertEqual(app.deferred_upload_work_ids(state, {}), {123456})
        self.assertEqual(
            app.filter_processable_items([{"id": 123456}, {"id": 234567}], {123456}, set()),
            [{"id": 234567}],
        )

    def test_rated_without_receipt_or_audio_cannot_return_batch_success(self):
        state = {
            "works": {
                "123456": {
                    "phase": "rated",
                    "source_ref": "RJ123456",
                }
            }
        }
        self.audio.unlink()
        with patch.object(app, "save_state"):
            with self.assertRaises(app.WorkSkippedForRun):
                app.process_one(
                    {"id": 123456},
                    asmr="asmr",
                    asmrone="asmrone",
                    rpc=Mock(),
                    manager_cfg={},
                    target=self.music,
                    staging=self.staging,
                    state=state,
                    dry_run=False,
                    username="user",
                    api_base="https://example.invalid",
                    keep_marked=True,
                )

        self.assertTrue(state["works"]["123456"]["legacy_reconciliation_required"])

    def _legacy_state(self):
        return {
            "works": {
                "123456": {
                    "phase": "rated",
                    "source_ref": "RJ123456",
                    "title": "Legacy Album",
                    "artists": ["Voice A"],
                    "final_m4a_count": 2,
                    "final_mp3_count": 0,
                }
            }
        }

    def _legacy_tracks(self):
        return [
            {"path": "001 alpha.m4a", "title": "alpha"},
            {"path": "002 beta.m4a", "title": "beta"},
        ]

    def _run_legacy_reconciliation(self, library_rows):
        state = self._legacy_state()
        manifest = {}
        (self.work / ".recover").write_text("[]", encoding="utf-8")
        (self.work / "RJ123456.json").write_text("{}", encoding="utf-8")
        self.audio.unlink()
        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "STAGING_EXPECTED", self.staging),
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app, "fetch_work", return_value=({}, self._legacy_tracks())),
            patch.object(app, "get_meta_values", return_value=("Legacy Album", ["Voice A"])),
            patch.object(app, "select_audio_tracks", return_value=self._legacy_tracks()),
            patch.object(app, "query_legacy_album_tracks", return_value=library_rows),
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
        ):
            app.reconcile_legacy_rated_work_records("asmrone", state, manifest)
        return state, manifest

    def test_legacy_recovery_rebuilds_uploaded_tracks_and_records_one_missing_as_excluded(self):
        state, manifest = self._run_legacy_reconciliation([
            {
                "name": "alpha",
                "persistent_id": "PID-ALPHA",
                "cloud_status": "uploaded",
                "class": "shared track",
                "artist": "Voice A",
            }
        ])

        rec = state["works"]["123456"]
        self.assertTrue(rec["legacy_reconciled"])
        self.assertEqual(rec["legacy_cloud_confirmed_track_count"], 1)
        self.assertEqual(rec["legacy_user_excluded_track_count"], 1)
        self.assertIn("beta", rec["legacy_user_excluded_track_names"])
        self.assertEqual(rec["music_tracks_count"], 1)
        self.assertEqual(len(manifest), 2)

        uploaded = next(value for value in manifest.values() if value.get("persistent_id"))
        excluded = next(value for value in manifest.values() if value.get("user_excluded_from_music"))
        self.assertEqual(uploaded["persistent_id"], "PID-ALPHA")
        self.assertEqual(uploaded["cloud_status"], "uploaded")
        self.assertEqual(excluded["cloud_status"], "user-excluded")
        self.assertEqual(rec["music_tracks"][next(k for k, v in manifest.items() if v is uploaded)], "PID-ALPHA")
        self.assertEqual(rec["music_tracks"][next(k for k, v in manifest.items() if v is excluded)], "")

    def test_partial_existing_manifest_is_isolated_instead_of_marked_complete(self):
        state = self._legacy_state()
        manifest = {
            str((self.work / "only-one.m4a").resolve()): {
                "persistent_id": "PID-ONLY-ONE",
                "cloud_status": "uploaded",
                "work_ref": "RJ123456",
                "work_id": 123456,
                "local_removed": True,
            }
        }
        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "STAGING_EXPECTED", self.staging),
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app, "fetch_work") as fetch_work,
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
        ):
            app.reconcile_legacy_rated_work_records("asmrone", state, manifest)

        rec = state["works"]["123456"]
        self.assertTrue(rec["legacy_reconciliation_required"])
        self.assertIn("仅有 1 条曲目记录", rec["legacy_reconciliation_reason"])
        self.assertNotIn("music_tracks", rec)
        fetch_work.assert_not_called()

    def test_legacy_recovery_refuses_non_uploaded_track_and_keeps_it_pending(self):
        state, manifest = self._run_legacy_reconciliation([
            {
                "name": "alpha",
                "persistent_id": "PID-ALPHA",
                "cloud_status": "uploading",
                "class": "shared track",
                "artist": "Voice A",
            }
        ])

        rec = state["works"]["123456"]
        self.assertTrue(rec["legacy_reconciliation_required"])
        self.assertIn("尚未确认 Uploaded/Matched", rec["legacy_reconciliation_reason"])
        self.assertEqual(manifest, {})

    def _run_wait_for_deleted_track(self, *, retry_removed=False):
        self.audio.write_bytes(b"keep this source audio")
        record = {
            "persistent_id": "MUSIC-PID",
            "cloud_status": "uploading",
            "work_ref": "RJ123456",
            "work_id": 123456,
            "work_root": str(self.music.resolve()),
            "local_removed": False,
        }
        if retry_removed:
            record["retry_removed_from_music"] = True
        manifest = {self.key: record}
        state = {"works": {}, "music_files": manifest}
        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "DOWNLOADS_EXPECTED", self.downloads),
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app, "query_cloud_statuses", return_value={"MUSIC-PID": "not-found"}),
            patch.object(app, "query_tracks_by_location", return_value={self.key: []}),
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
            patch.object(app, "finalize_ready_work_removals"),
            patch.object(app, "remove_work_directory") as remove_dir,
        ):
            app.wait_until_uploaded_and_release(state, "asmrone")
        return record, remove_dir

    def test_missing_music_track_is_user_excluded_without_deleting_local_audio(self):
        record, remove_dir = self._run_wait_for_deleted_track()
        self.assertTrue(record["user_excluded_from_music"])
        self.assertFalse(record["local_removed"])
        self.assertTrue(self.audio.is_file())
        self.assertEqual(record["cloud_status"], "user-excluded")
        remove_dir.assert_not_called()

    def test_internal_retry_removal_is_not_misclassified_as_user_exclusion(self):
        record, remove_dir = self._run_wait_for_deleted_track(retry_removed=True)
        self.assertFalse(record.get("user_excluded_from_music", False))
        self.assertTrue(record.get("manual_review_required", False))
        self.assertTrue(self.audio.is_file())
        remove_dir.assert_not_called()

    def test_finalizer_removes_marked_after_upload_and_exclusion_without_deleting_folder(self):
        self.audio.unlink()
        sidecar = self.work / ".recover"
        sidecar.write_text("[]", encoding="utf-8")
        uploaded_key = str((self.work / "001 uploaded.m4a").resolve())
        excluded_key = str((self.work / "002 excluded.m4a").resolve())
        manifest = {
            uploaded_key: {
                "persistent_id": "UPLOADED-PID",
                "cloud_status": "uploaded",
                "local_removed": True,
            },
            excluded_key: {
                "persistent_id": None,
                "cloud_status": "user-excluded",
                "local_removed": True,
                "user_excluded_from_music": True,
            },
        }
        rec = {
            "phase": "rated",
            "source_ref": "RJ123456",
            "music_tracks": {
                uploaded_key: "UPLOADED-PID",
                excluded_key: "",
            },
        }
        state = {"works": {"123456": rec}, "music_files": manifest}
        removed = []

        def mark_removed(_asmrone, _work_id, record):
            record["phase"] = "removed"
            removed.append(_work_id)

        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app.USER_CONFIG, "REMOVE_MARKED_AFTER_UPLOAD", True),
            patch.object(app, "remove_work_from_marked", side_effect=mark_removed),
            patch.object(app, "save_state"),
        ):
            app.finalize_ready_work_removals(state, "asmrone")

        self.assertEqual(removed, [123456])
        self.assertEqual(rec["phase"], "removed")
        self.assertTrue(sidecar.is_file())
        self.assertTrue(self.work.is_dir())


if __name__ == "__main__":
    unittest.main()
