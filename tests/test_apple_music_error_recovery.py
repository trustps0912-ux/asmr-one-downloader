from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asmr_marked as app


class AppleMusicErrorRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.music = self.root / "Music" / "asmr"
        self.downloads = self.root / "Downloads"
        self.work = self.music / "RJ123456"
        self.work.mkdir(parents=True)
        self.source = self.work / "001 track.m4a"
        self.source.write_bytes(b"identical audio content for retry")
        self.key = str(self.source.resolve())
        self.downloads.mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def _record(self, **updates):
        stat = self.source.stat()
        record = {
            "fingerprint": {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns},
            "persistent_id": "OLD-PID-0001",
            "cloud_status": "error",
            "work_ref": "RJ123456",
            "work_id": 123456,
            "work_root": str(self.music.resolve()),
            "local_removed": False,
        }
        record.update(updates)
        return record

    def test_retry_copy_is_byte_identical_and_does_not_change_original(self):
        record = self._record()
        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "DOWNLOADS_EXPECTED", self.downloads),
        ):
            copied = app.copy_cloud_error_retry_file(self.key, record, 1)
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_bytes(), self.source.read_bytes())
        self.assertTrue(self.source.is_file())
        self.assertTrue(record["retry_copy_pending"])
        self.assertEqual(record["retry_copy_attempt"], 1)

    def test_move_rebases_manifest_and_state_paths(self):
        retry = self.work / "001 track [Apple Music 重试 2].m4a"
        retry.write_bytes(b"retry copy")
        retry_key = str(retry.resolve())
        manifest = {self.key: self._record(), retry_key: self._record(retry_copy_path=retry_key, retry_copy_pending=True)}
        state = {"works": {"123456": {"music_tracks": {self.key: "PID-A", retry_key: "PID-B"}}}}
        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "DOWNLOADS_EXPECTED", self.downloads),
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
        ):
            destination = app.move_work_directory_to_downloads("RJ123456", manifest, state)
        new_source_key = str(destination / self.source.name)
        new_retry_key = str(destination / retry.name)
        self.assertFalse(self.work.exists())
        self.assertTrue((destination / self.source.name).is_file())
        self.assertIn(new_source_key, manifest)
        self.assertIn(new_retry_key, manifest)
        self.assertEqual(manifest[new_retry_key]["retry_copy_path"], new_retry_key)
        self.assertEqual(manifest[new_retry_key]["work_root"], str(self.downloads.resolve()))
        self.assertEqual(state["works"]["123456"]["music_tracks"][new_retry_key], "PID-B")

    def test_unknown_state_stall_uses_one_hour_without_changing_before_deadline(self):
        record = {"cloud_status": "unknown", "cloud_status_since_epoch": 1000}
        with patch.object(app, "UPLOAD_STATUS_STALL_TIMEOUT_SECONDS", 3600):
            self.assertFalse(app.upload_status_has_stalled(record, "unknown", now=4599))
            self.assertTrue(app.upload_status_has_stalled(record, "unknown", now=4600))

    def test_changed_status_restarts_no_progress_clock(self):
        record = {"cloud_status": "unknown", "cloud_status_since_epoch": 1000}
        with patch.object(app, "UPLOAD_STATUS_STALL_TIMEOUT_SECONDS", 3600):
            self.assertFalse(app.upload_status_has_stalled(record, "uploading", now=9000))
        self.assertEqual(record["cloud_status"], "uploading")
        self.assertEqual(record["cloud_status_since_epoch"], 9000)

    def test_final_retry_moves_folder_before_import_and_keeps_path_in_downloads(self):
        retry2 = self.work / "001 track [Apple Music 重试 2].m4a"
        retry2.write_bytes(b"second retry")
        key = str(retry2.resolve())
        stat = retry2.stat()
        record = {
            "fingerprint": {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns},
            "persistent_id": "OLD-PID-0002",
            "cloud_status": "error",
            "work_ref": "RJ123456",
            "work_id": 123456,
            "work_root": str(self.music.resolve()),
            "local_removed": False,
            "cloud_error_retry_attempt": 2,
        }
        manifest = {key: record}
        state = {"works": {"123456": {"phase": "rated", "music_tracks": {key: "OLD-PID-0002"}}}, "music_files": manifest}
        imported_paths = []

        def mock_import(paths, target_manifest, target_state):
            for path in paths:
                imported_paths.append(path)
                path_key = str(path.resolve())
                pstat = path.stat()
                target_manifest[path_key] = {
                    "fingerprint": {"size": pstat.st_size, "mtime_ns": pstat.st_mtime_ns},
                    "persistent_id": "FINAL-RETRY-PID",
                    "cloud_status": "unknown",
                    "work_ref": "RJ123456",
                    "work_id": 123456,
                    "work_root": str(self.downloads.resolve()),
                    "quarantined_to_downloads": True,
                    "local_removed": False,
                }
                target_state["works"]["123456"]["music_tracks"][path_key] = "FINAL-RETRY-PID"

        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "DOWNLOADS_EXPECTED", self.downloads),
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
            patch.object(app, "remove_music_library_track") as remove_music,
            patch.object(app, "import_files_into_music", side_effect=mock_import),
            patch.object(app, "query_matching_shared_tracks", return_value=[]),
        ):
            app.retry_cloud_error_tracks([key], state, "asmrone")

        self.assertEqual(remove_music.call_count, 1)
        final_dir = self.downloads / "RJ123456"
        self.assertFalse(self.work.exists())
        self.assertTrue(final_dir.is_dir())
        self.assertEqual(len(imported_paths), 1)
        self.assertTrue(imported_paths[0].is_relative_to(final_dir))
        imported_record = manifest[str(imported_paths[0].resolve())]
        self.assertEqual(imported_record["cloud_error_retry_attempt"], 3)
        self.assertTrue(record["superseded_by_error_retry"])
        self.assertTrue(record["local_removed"])
        self.assertFalse(record["retry_copy_pending"])
        self.assertEqual(record["cloud_error_retry_attempt"], 3)

    def test_third_original_format_retry_queues_one_aac_transcode(self):
        final_file = self.downloads / "RJ123456" / "001 track [Apple Music 重试 3].m4a"
        final_file.parent.mkdir(parents=True)
        final_file.write_bytes(b"third retry source")
        key = str(final_file.resolve())
        stat = final_file.stat()
        record = {
            "fingerprint": {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns},
            "persistent_id": "FINAL-PID-KEPT",
            "cloud_status": "error",
            "work_ref": "RJ123456",
            "work_id": 123456,
            "work_root": str(self.downloads.resolve()),
            "quarantined_to_downloads": True,
            "local_removed": False,
            "cloud_error_retry_attempt": 3,
        }
        manifest = {key: record}
        state = {"works": {}, "music_files": manifest}
        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "query_matching_shared_tracks", return_value=[]),
            patch.object(app, "DOWNLOADS_EXPECTED", self.downloads),
            patch.object(app, "remove_music_library_track") as remove_music,
            patch.object(app, "copy_cloud_error_retry_file") as copy_retry,
            patch.object(app, "import_files_into_music") as import_files,
        ):
            app.retry_cloud_error_tracks([key], state, "asmrone")
        self.assertTrue(final_file.is_file())
        self.assertEqual(record["persistent_id"], "FINAL-PID-KEPT")
        self.assertTrue(record["retry_exhausted"])
        self.assertTrue(record["aac_transcode_retry_pending"])
        self.assertFalse(record.get("manual_review_required", False))
        remove_music.assert_not_called()
        copy_retry.assert_not_called()
        import_files.assert_not_called()

    def test_import_failure_isolated_and_later_tracks_still_import(self):
        second = self.work / "002 track.m4a"
        second.write_bytes(b"second working track")
        manifest = {}
        state = {"works": {}}

        def import_one(path_text):
            if path_text == self.key:
                raise RuntimeError("Apple Music 单曲导入连续 6 次仍未确认成功")
            return "PID-SECOND", "unknown"

        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "DOWNLOADS_EXPECTED", self.downloads),
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
            patch.object(app, "import_one_file_into_music", side_effect=import_one),
        ):
            app.import_files_into_music([self.source, second], manifest, state)

        first_record = manifest[self.key]
        second_record = manifest[str(second.resolve())]
        self.assertTrue(first_record["deferred_import_failure"])
        self.assertTrue(first_record["deferred_import_retry_pending"])
        self.assertFalse(first_record.get("manual_review_required", False))
        self.assertIsNone(first_record["persistent_id"])
        self.assertEqual(second_record["persistent_id"], "PID-SECOND")
        self.assertTrue(self.source.is_file())
        self.assertTrue(second.is_file())

    def test_deferred_track_waits_until_peer_tracks_are_uploaded_and_released(self):
        failed = self._record(
            persistent_id=None,
            cloud_status="import-error",
            deferred_import_failure=True,
            deferred_import_retry_pending=True,
        )
        peer = self.work / "002 peer.m4a"
        peer.write_bytes(b"peer")
        peer_record = self._record(
            persistent_id="PEER-PID",
            cloud_status="uploading",
            local_removed=False,
        )
        manifest = {self.key: failed, str(peer.resolve()): peer_record}
        deferred_keys = {self.key}

        self.assertTrue(
            app._deferred_work_has_unresolved_tracks("RJ123456", manifest, deferred_keys)
        )
        peer_record["cloud_status"] = "uploaded"
        peer_record["local_removed"] = True
        self.assertFalse(
            app._deferred_work_has_unresolved_tracks("RJ123456", manifest, deferred_keys)
        )

    def test_failed_import_is_reencoded_once_and_original_waits_for_cloud_confirmation(self):
        record = self._record(
            persistent_id=None,
            cloud_status="import-error",
            deferred_import_failure=True,
            deferred_import_retry_pending=True,
            deferred_upload_error=True,
            deferred_upload_pending=True,
        )
        peer_key = str((self.work / "002 peer.m4a").resolve())
        manifest = {
            self.key: record,
            peer_key: {
                "persistent_id": "PEER-PID",
                "cloud_status": "uploaded",
                "work_ref": "RJ123456",
                "work_id": 123456,
                "local_removed": True,
            },
        }
        state = {"works": {"123456": {"music_tracks": {}}}}
        fallback = self.work / "001 track [Apple Music AAC].m4a"

        def make_fallback(source_key, source_record, target_manifest):
            fallback.write_bytes(b"new AAC encoded content")
            return fallback

        def import_fallback(paths, target_manifest, target_state):
            path = paths[0]
            key = str(path.resolve())
            stat = path.stat()
            target_manifest[key] = {
                "fingerprint": {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns},
                "persistent_id": "AAC-PID",
                "cloud_status": "unknown",
                "work_ref": "RJ123456",
                "work_id": 123456,
                "work_root": str(self.music.resolve()),
                "local_removed": False,
            }
            target_state["works"]["123456"]["music_tracks"][key] = "AAC-PID"

        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "DOWNLOADS_EXPECTED", self.downloads),
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app.shutil, "disk_usage", return_value=type("Usage", (), {"free": 10**9})()),
            patch.object(app, "create_apple_music_aac_fallback", side_effect=make_fallback),
            patch.object(app, "import_files_into_music", side_effect=import_fallback),
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
        ):
            changed = app.retry_deferred_audio_transcodes(state, manifest, "asmrone")

        fallback_key = str(fallback.resolve())
        self.assertTrue(changed)
        self.assertTrue(self.source.is_file())
        self.assertTrue(record["deferred_import_retry_attempted"])
        self.assertFalse(record["deferred_import_retry_pending"])
        self.assertEqual(record["aac_fallback_path"], fallback_key)
        self.assertTrue(manifest[fallback_key]["is_apple_aac_fallback"])
        self.assertEqual(manifest[fallback_key]["fallback_for"], self.key)
        self.assertEqual(manifest[fallback_key]["persistent_id"], "AAC-PID")

    def test_exhausted_cloud_error_is_removed_by_pid_before_aac_fallback(self):
        record = self._record(
            retry_exhausted=True,
            aac_transcode_retry_pending=True,
            deferred_upload_error=True,
            deferred_upload_pending=True,
        )
        peer_key = str((self.work / "002 peer.m4a").resolve())
        manifest = {
            self.key: record,
            peer_key: {
                "persistent_id": "PEER-PID",
                "cloud_status": "uploaded",
                "work_ref": "RJ123456",
                "work_id": 123456,
                "local_removed": True,
            },
        }
        state = {"works": {"123456": {"music_tracks": {self.key: "OLD-PID-0001"}}}}
        fallback = self.work / "001 track [Apple Music AAC].m4a"

        def make_fallback(source_key, source_record, target_manifest):
            fallback.write_bytes(b"new AAC content")
            return fallback

        def import_fallback(paths, target_manifest, target_state):
            path = paths[0]
            key = str(path.resolve())
            stat = path.stat()
            target_manifest[key] = {
                "fingerprint": {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns},
                "persistent_id": "AAC-CLOUD-PID",
                "cloud_status": "unknown",
                "work_ref": "RJ123456",
                "work_id": 123456,
                "work_root": str(self.music.resolve()),
                "local_removed": False,
            }
            target_state["works"]["123456"]["music_tracks"][key] = "AAC-CLOUD-PID"

        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "DOWNLOADS_EXPECTED", self.downloads),
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app.shutil, "disk_usage", return_value=type("Usage", (), {"free": 10**9})()),
            patch.object(app, "create_apple_music_aac_fallback", side_effect=make_fallback),
            patch.object(app, "remove_music_library_track") as remove_music,
            patch.object(app, "import_files_into_music", side_effect=import_fallback),
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
        ):
            changed = app.retry_deferred_audio_transcodes(state, manifest, "asmrone")

        fallback_key = str(fallback.resolve())
        self.assertTrue(changed)
        remove_music.assert_called_once_with(self.key, record)
        self.assertNotIn("persistent_id", record)
        self.assertTrue(record["retry_removed_from_music"])
        self.assertTrue(record["local_removed"] is False)
        self.assertTrue(self.source.is_file())
        self.assertEqual(manifest[fallback_key]["persistent_id"], "AAC-CLOUD-PID")
        self.assertTrue(manifest[fallback_key]["is_apple_aac_fallback"])
        self.assertEqual(manifest[fallback_key]["fallback_for"], self.key)
        self.assertNotIn(self.key, state["works"]["123456"]["music_tracks"])

    def test_imported_aac_fallback_failure_is_terminal_and_not_reencoded_again(self):
        fallback = self.work / "001 track [Apple Music AAC].m4a"
        fallback.write_bytes(b"failed AAC")
        fallback_key = str(fallback.resolve())
        original = self._record(
            persistent_id=None,
            deferred_import_failure=True,
            deferred_import_retry_pending=True,
            deferred_import_retry_attempted=True,
            aac_fallback_path=fallback_key,
        )
        aac_record = self._record(
            persistent_id=None,
            deferred_import_failure=True,
            deferred_import_retry_pending=True,
            is_apple_aac_fallback=True,
            fallback_for=self.key,
        )
        manifest = {self.key: original, fallback_key: aac_record}
        state = {"works": {"123456": {"source_ref": "RJ123456", "deferred_conversion_tracks": []}}}
        with (
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
            patch.object(app, "create_apple_music_aac_fallback") as make_fallback,
        ):
            changed = app.retry_deferred_audio_transcodes(state, manifest, "asmrone")

        self.assertTrue(changed)
        self.assertTrue(original["manual_review_required"])
        self.assertTrue(aac_record["manual_review_required"])
        self.assertNotIn("deferred_import_retry_pending", original)
        self.assertNotIn("deferred_import_retry_pending", aac_record)
        make_fallback.assert_not_called()

    def test_local_file_scan_excludes_deferred_m4a_and_failed_conversion_output(self):
        deferred_m4a = self.work / "003 rejected.m4a"
        deferred_m4a.write_bytes(b"rejected")
        wav = self.work / "004 failed.wav"
        wav.write_bytes(b"original wav")
        stale_output = wav.with_suffix(".m4a")
        stale_output.write_bytes(b"unverified converted output")
        manifest = {
            str(deferred_m4a.resolve()): {"deferred_import_failure": True},
        }
        state = {
            "works": {
                "123456": {
                    "source_ref": "RJ123456",
                    "deferred_conversion_tracks": [{"path": "004 failed.wav", "retry_completed": False}],
                }
            }
        }
        with patch.object(app, "TARGET_EXPECTED", self.music):
            files = app.list_local_audio_files(manifest, state)

        self.assertIn(self.source, files)
        self.assertNotIn(deferred_m4a, files)
        self.assertNotIn(stale_output, files)

    def test_aac_retry_exhaustion_does_not_queue_another_transcode(self):
        record = self._record(is_apple_aac_fallback=True, fallback_for=self.key)
        app._mark_cloud_retry_exhausted(record, self.key, "AAC 云端状态仍为 error")
        self.assertTrue(record["retry_exhausted"])
        self.assertTrue(record["manual_review_required"])
        self.assertNotIn("aac_transcode_retry_pending", record)

    def test_retry_pending_copy_is_seen_even_after_original_file_was_released(self):
        retry = self.work / "001 track [Apple Music 重试 1].m4a"
        retry.write_bytes(b"safe copy")
        manifest = {
            self.key: {
                "local_removed": True,
                "retry_copy_pending": True,
                "retry_copy_path": str(retry.resolve()),
            }
        }
        self.assertTrue(app.pending_local_files(manifest))

    def test_reconciles_import_receipt_after_crash_without_reimporting(self):
        retry_path = self.work / "001 track [Apple Music 重试 1].m4a"
        retry_path.write_bytes(b"copy saved before Music import")
        retry_key = str(retry_path.resolve())
        digest = app.sha256_file(retry_path)
        stat = retry_path.stat()
        source_record = self._record(
            retry_copy_path=retry_key,
            retry_copy_attempt=1,
            retry_copy_pending=True,
            retry_copy_sha256=digest,
            retry_removed_from_music=True,
            persistent_id=None,
            local_removed=True,
            superseded_by_error_retry=True,
        )
        imported_record = {
            "fingerprint": {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns},
            "persistent_id": "SAVED-RETRY-PID",
            "cloud_status": "uploading",
            "work_ref": "RJ123456",
            "work_id": 123456,
            "work_root": str(self.music.resolve()),
            "local_removed": False,
        }
        # Simulate the crash window: Music import receipt was saved, but the
        # old source manifest record was not yet annotated by retry_cloud_error_tracks.
        retry_path.unlink()
        manifest = {self.key: source_record, retry_key: imported_record}
        state = {"works": {}, "music_files": manifest}
        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "DOWNLOADS_EXPECTED", self.downloads),
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
            patch.object(app, "remove_music_library_track") as remove_music,
            patch.object(app, "copy_cloud_error_retry_file") as copy_retry,
            patch.object(app, "import_files_into_music") as import_files,
        ):
            changed = app.retry_cloud_error_tracks([], state, "asmrone")
        self.assertTrue(changed)
        self.assertFalse(source_record["retry_copy_pending"])
        self.assertEqual(source_record["cloud_error_retry_attempt"], 1)
        self.assertEqual(source_record["superseded_by_retry_path"], retry_key)
        self.assertTrue(imported_record["is_cloud_error_retry"])
        self.assertEqual(imported_record["cloud_error_retry_attempt"], 1)
        self.assertEqual(imported_record["persistent_id"], "SAVED-RETRY-PID")
        remove_music.assert_not_called()
        copy_retry.assert_not_called()
        import_files.assert_not_called()

    def test_manifest_pid_owner_detects_other_path_without_replacing_existing_owner(self):
        manifest = {
            "/Music/first.m4a": {"persistent_id": "SHARED-PID"},
            "/Music/second.m4a": {"persistent_id": "OTHER-PID"},
        }
        self.assertEqual(
            app._manifest_pid_owner(manifest, "SHARED-PID", except_path="/Music/second.m4a"),
            "/Music/first.m4a",
        )
        self.assertIsNone(
            app._manifest_pid_owner(manifest, "SHARED-PID", except_path="/Music/first.m4a"),
        )
        self.assertIsNone(
            app._manifest_pid_owner(manifest, "", except_path="/Music/second.m4a"),
        )

    def test_duplicate_persistent_id_isolated_and_later_files_still_import(self):
        second = self.work / "002 conflicting track.m4a"
        third = self.work / "003 healthy track.m4a"
        second.write_bytes(b"conflicting audio")
        third.write_bytes(b"healthy audio")
        original_record = self._record(persistent_id="SHARED-PID", cloud_status="uploaded")
        manifest = {self.key: original_record}
        state = {"works": {"123456": {"music_tracks": {self.key: "SHARED-PID"}}}}

        def import_one(path_text):
            if path_text == str(second.resolve()):
                return "SHARED-PID", "unknown"
            if path_text == str(third.resolve()):
                return "UNIQUE-PID-THIRD", "unknown"
            raise AssertionError(f"Unexpected import path: {path_text}")

        with (
            patch.object(app, "TARGET_EXPECTED", self.music),
            patch.object(app, "DOWNLOADS_EXPECTED", self.downloads),
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
            patch.object(app, "import_one_file_into_music", side_effect=import_one),
        ):
            app.import_files_into_music([second, third], manifest, state)

        conflict = manifest[str(second.resolve())]
        healthy = manifest[str(third.resolve())]
        self.assertEqual(manifest[self.key], original_record)
        self.assertEqual(original_record["persistent_id"], "SHARED-PID")
        self.assertIsNone(conflict["persistent_id"])
        self.assertEqual(conflict["cloud_status"], "import-pid-conflict")
        self.assertTrue(conflict["manual_review_required"])
        self.assertTrue(conflict["retry_exhausted"])
        self.assertEqual(conflict["conflicting_persistent_id"], "SHARED-PID")
        self.assertEqual(conflict["persistent_id_conflict_path"], self.key)
        self.assertFalse(conflict["local_removed"])
        self.assertEqual(healthy["persistent_id"], "UNIQUE-PID-THIRD")
        self.assertEqual(
            state["works"]["123456"]["music_tracks"][str(third.resolve())],
            "UNIQUE-PID-THIRD",
        )
        self.assertNotIn(str(second.resolve()), state["works"]["123456"]["music_tracks"])
        self.assertTrue(second.is_file())
        self.assertTrue(third.is_file())

    def test_import_and_location_reconciliation_require_actual_path_verification(self):
        import_script = app.IMPORT_APPLESCRIPT
        location_script = app.LOCATION_STATUS_APPLESCRIPT
        self.assertIn("candidatePath is onePath", import_script)
        self.assertIn("actualLocationPath is not onePath", import_script)
        self.assertLess(
            import_script.index("actualLocationPath is not onePath"),
            import_script.index("set pidValue to persistent ID of thisTrack"),
        )
        self.assertNotIn("location-unverified", import_script)
        self.assertIn("POSIX path of candidateLocation", location_script)
        self.assertIn("exactPathVerified", location_script)
        self.assertLess(
            location_script.index("if exactPathVerified then"),
            location_script.index("set pidValue to persistent ID of thisTrack"),
        )
        self.assertIn("metadataMatches", location_script)

    def test_shared_track_duplicate_blocks_import_before_adding(self):
        matches = [{
            "persistent_id": "SHARED-CLOUD-PID",
            "cloud_status": "uploaded",
            "class": "shared track",
            "artist": "Test Artist",
            "duration": 34.5,
            "identity_status": "matched",
        }]
        with (
            patch.object(app, "query_matching_shared_tracks", return_value=matches),
            patch.object(app, "run_osascript") as run_osascript,
        ):
            with self.assertRaises(app.SharedTrackDuplicateDetected) as raised:
                app.import_one_file_into_music(self.key)
        self.assertEqual(raised.exception.matches, matches)
        run_osascript.assert_not_called()

    def test_cloud_error_retry_is_paused_when_matching_shared_track_exists(self):
        record = self._record()
        manifest = {self.key: record}
        state = {"music_files": manifest, "works": {}}
        matches = [{
            "persistent_id": "SHARED-CLOUD-PID",
            "cloud_status": "uploaded",
            "class": "shared track",
            "artist": "Test Artist",
            "duration": 34.5,
            "identity_status": "matched",
        }]
        with (
            patch.object(app, "query_matching_shared_tracks", return_value=matches),
            patch.object(app, "MUSIC_MANIFEST_FILE", self.root / "manifest.json"),
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
            patch.object(app, "copy_cloud_error_retry_file") as copy_retry,
            patch.object(app, "remove_music_library_track") as remove_music,
            patch.object(app, "import_files_into_music") as import_files,
        ):
            changed = app.retry_cloud_error_tracks([self.key], state, "asmrone")

        self.assertTrue(changed)
        self.assertTrue(record["manual_review_required"])
        self.assertTrue(record["shared_track_duplicate"])
        self.assertEqual(record["shared_track_matches"], matches)
        self.assertTrue(record["deferred_upload_pending"])
        self.assertTrue(self.source.is_file())
        copy_retry.assert_not_called()
        remove_music.assert_not_called()
        import_files.assert_not_called()

    def test_shared_track_isolation_disables_retry_resume_without_discarding_copy(self):
        record = self._record(
            retry_copy_pending=True,
            retry_copy_path=str(self.work / "001 track [Apple Music 重试 1].m4a"),
            retry_copy_sha256="kept-for-manual-check",
        )
        app.mark_shared_track_manual_review(
            self.key,
            record,
            reason="shared track already exists",
            matches=[{"persistent_id": "SHARED-PID", "class": "shared track"}],
        )
        self.assertTrue(record["manual_review_required"])
        self.assertFalse(record["retry_copy_pending"])
        self.assertEqual(record["retry_copy_path"], str(self.work / "001 track [Apple Music 重试 1].m4a"))
        self.assertEqual(record["retry_copy_sha256"], "kept-for-manual-check")
        self.assertTrue(self.source.is_file())

    def test_shared_track_probe_covers_library_track_classes_and_strict_identity(self):
        script = app.SHARED_TRACK_MATCH_APPLESCRIPT
        self.assertIn("every track of library playlist 1", script)
        self.assertIn('classText is "shared track"', script)
        self.assertIn("candidateArtist is expectedArtist", script)
        self.assertIn("durationDelta is less than or equal to 1", script)

    def test_remove_error_fallback_checks_persistent_id_across_all_track_classes(self):
        record = self._record()
        with (
            patch.object(app, "query_matching_shared_tracks", return_value=[]),
            patch.object(app, "run_osascript", side_effect=RuntimeError("Music refused removal")),
            patch.object(app, "query_cloud_statuses", return_value={"OLD-PID-0001": "uploaded"}),
            patch.object(app, "query_tracks_by_location") as path_query,
        ):
            with self.assertRaisesRegex(RuntimeError, "仍能找到 Persistent ID"):
                app.remove_music_library_track(self.key, record)
        path_query.assert_not_called()

    def test_successful_release_is_logged_by_the_unlink_helper_only(self):
        source = Path(app.__file__).read_text(encoding="utf-8")
        self.assertEqual(
            source.count('logging.info("已释放单首确认上传的本地音轨：%s", resolved)'),
            1,
        )
        self.assertNotIn(
            'logging.info("已释放单首确认上传的本地音轨：%s", key)',
            source,
        )

    def test_delete_apple_script_verifies_pid_track_actual_path_before_deleting(self):
        script = app.REMOVE_MUSIC_TRACK_APPLESCRIPT
        self.assertIn("every track of library playlist 1", script)
        self.assertIn('trackClass is not "file track"', script)
        self.assertIn("Persistent ID is not unique", script)
        self.assertIn("set thisTrack to item 1 of targetTracks", script)
        self.assertIn("set actualPath to POSIX path of trackLocation", script)
        self.assertIn("if actualPath is not onePath", script)
        self.assertIn("set matchedPID to persistent ID of thisTrack", script)
        self.assertIn(
            "repeat while (pidValue ends with linefeed) or (pidValue ends with return)",
            script,
        )
        self.assertIn("set pidValue to text 1 thru -2 of pidValue", script)
        self.assertIn("if matchedPID is not pidValue", script)
        self.assertNotIn("whose location is thisAlias", script)
        self.assertLess(script.index("if actualPath is not onePath"), script.index("delete thisTrack"))


if __name__ == "__main__":
    unittest.main()
