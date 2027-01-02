from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asmr_marked as app


class PerWorkTemporaryStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.target = self.root / "Music" / "asmr"
        self.target.mkdir(parents=True)
        self.legacy = self.target / ".asmr-staging"
        self.home_legacy = self.root / "Music" / ".asmr-staging"

    def tearDown(self):
        self.temp.cleanup()

    def test_8_292_gb_temporary_area_does_not_trigger_3_gb_backpressure(self):
        temporary_bytes = 8_292_000_000
        free_bytes = 29_051_000_000
        shared_bytes = 8_827_000_000
        self.assertFalse(
            app.should_pause_new_downloads(temporary_bytes, free_bytes, shared_bytes)
        )
        self.assertFalse(
            app.should_pause_next_track_start(temporary_bytes, free_bytes, shared_bytes)
        )

    def test_shared_15_gb_limit_still_blocks_new_downloads_and_next_track(self):
        self.assertTrue(
            app.should_pause_new_downloads(
                0, app.MIN_FREE_DISK_BYTES + 1, app.LIMIT_BYTES
            )
        )
        self.assertTrue(
            app.should_pause_next_track_start(
                0, app.MIN_FREE_DISK_BYTES + 1, app.LIMIT_BYTES
            )
        )

    def test_physical_8_gb_reserve_still_blocks_new_downloads_and_next_track(self):
        self.assertTrue(
            app.should_pause_new_downloads(
                0, app.MIN_FREE_DISK_BYTES - 1, app.LIMIT_BYTES - 1
            )
        )
        self.assertTrue(
            app.should_pause_next_track_start(
                0, app.MIN_FREE_DISK_BYTES - 1, app.LIMIT_BYTES - 1
            )
        )

    def test_storage_snapshot_does_not_report_a_separate_global_temp_quota(self):
        with patch.object(
            app.shutil, "disk_usage",
            return_value=SimpleNamespace(free=29_051_000_000),
        ):
            temporary_bytes, free_bytes, shared_bytes = app.storage_pressure_snapshot(self.legacy)
        self.assertEqual(temporary_bytes, 0)
        self.assertEqual(free_bytes, 29_051_000_000)
        self.assertEqual(shared_bytes, 0)

    def test_shared_usage_counts_each_rj_hidden_temp_folder(self):
        work_dir = self.target / "RJ123456"
        temp_dir = work_dir / ".asmr-staging"
        temp_dir.mkdir(parents=True)
        (work_dir / "formal.m4a").write_bytes(b"a" * 2048)
        (temp_dir / "ffmpeg-output.m4a").write_bytes(b"b" * 4096)
        self.assertEqual(
            app.total_target_bytes(self.target),
            app.directory_bytes(work_dir),
        )

    def test_old_global_rj_work_folder_moves_into_corresponding_work_tree(self):
        source = self.legacy / "RJ123456"
        source.mkdir(parents=True)
        (source / "01.wav").write_bytes(b"audio-content")
        (source / ".recover").write_text("[]", encoding="utf-8")
        (source / "01.wav.aria2").write_text("resume", encoding="utf-8")

        migrated = app.migrate_legacy_staging_workdirs([self.legacy], self.target)

        destination = self.target / "RJ123456" / ".asmr-staging"
        self.assertEqual(migrated, [destination])
        self.assertFalse(source.exists())
        self.assertFalse(self.legacy.exists())
        self.assertEqual((destination / "01.wav").read_bytes(), b"audio-content")
        self.assertEqual((destination / ".recover").read_text(encoding="utf-8"), "[]")
        self.assertEqual((destination / "01.wav.aria2").read_text(encoding="utf-8"), "resume")

    def test_old_wav_conversion_subfolder_moves_under_matching_rj(self):
        source = self.legacy / ".legacy-wav-migration" / "RJ123456"
        source.mkdir(parents=True)
        (source / "01.m4a").write_bytes(b"converted-result")

        app.migrate_legacy_staging_workdirs([self.legacy], self.target)

        destination = (
            self.target / "RJ123456" / ".asmr-staging"
            / ".legacy-wav-migration" / "01.m4a"
        )
        self.assertEqual(destination.read_bytes(), b"converted-result")
        self.assertFalse(self.legacy.exists())

    def test_migration_conflict_preserves_both_old_and_new_files(self):
        source = self.legacy / "RJ123456"
        source.mkdir(parents=True)
        (source / "old.wav").write_bytes(b"old")
        current = self.target / "RJ123456" / ".asmr-staging"
        current.mkdir(parents=True)
        (current / "new.wav").write_bytes(b"new")

        with self.assertRaisesRegex(RuntimeError, "冲突"):
            app.migrate_legacy_staging_workdirs([self.legacy], self.target)

        self.assertEqual((source / "old.wav").read_bytes(), b"old")
        self.assertEqual((current / "new.wav").read_bytes(), b"new")

    def test_unknown_global_entries_are_preserved(self):
        unknown = self.legacy / "not-a-work.txt"
        unknown.parent.mkdir(parents=True)
        unknown.write_text("keep", encoding="utf-8")

        app.migrate_legacy_staging_workdirs([self.legacy], self.target)

        self.assertEqual(unknown.read_text(encoding="utf-8"), "keep")
        self.assertTrue(self.legacy.is_dir())

    def test_multiple_legacy_roots_are_migrated_without_merging_work_conflicts(self):
        other = self.home_legacy
        (self.legacy / "RJ123456").mkdir(parents=True)
        (other / "RJ234567").mkdir(parents=True)
        (self.legacy / "RJ123456" / "01.wav").write_bytes(b"one")
        (other / "RJ234567" / "01.wav").write_bytes(b"two")

        migrated = app.migrate_legacy_staging_workdirs([self.legacy, other], self.target)

        self.assertEqual(len(migrated), 2)
        self.assertEqual(
            (self.target / "RJ123456" / ".asmr-staging" / "01.wav").read_bytes(),
            b"one",
        )
        self.assertEqual(
            (self.target / "RJ234567" / ".asmr-staging" / "01.wav").read_bytes(),
            b"two",
        )

    def test_legacy_aria2_check_skips_rpc_when_no_old_global_root_exists(self):
        with patch.object(app, "Aria2RPC") as rpc:
            app.wait_for_legacy_staging_aria2_tasks({}, [self.home_legacy])
        rpc.assert_not_called()

    def test_aria2_wait_checks_tasks_inside_the_current_configured_global_root(self):
        old_audio = self.legacy / "RJ123456" / "01.wav"
        old_audio.parent.mkdir(parents=True)
        old_audio.write_bytes(b"partial")
        rpc = Mock()
        rpc.call.return_value = {"version": "1.37.0"}
        task = {"status": "active", "files": [{"path": str(old_audio)}]}
        manager_cfg = {
            "aria2_config": {
                "host": "http://localhost",
                "port": 6800,
                "secret": "test-secret",
            }
        }

        with patch.object(app, "Aria2RPC", return_value=rpc), patch.object(
            app, "aria2_active_waiting_tasks", return_value=[task]
        ), patch.object(app, "wait_aria2_paths") as wait:
            app.wait_for_legacy_staging_aria2_tasks(manager_cfg, [self.legacy])

        wait.assert_called_once_with(rpc, [old_audio.resolve()])

    def test_manager_download_path_changes_only_from_known_legacy_path(self):
        cfg = self.root / "asmrmanager-config.toml"
        cfg.write_text(f"download_path = {str(self.legacy)!r}\n", encoding="utf-8")
        parsed = app.sync_manager_download_path(cfg, self.target, [self.legacy])
        self.assertEqual(Path(parsed["download_path"]), self.target.resolve())
        self.assertEqual(len(list(self.root.glob("asmrmanager-config.toml.backup-staging-path-*"))), 1)

    def test_manager_download_path_does_not_overwrite_unknown_custom_path(self):
        custom = self.root / "CustomDownload"
        cfg = self.root / "asmrmanager-config.toml"
        original = f"download_path = {str(custom)!r}\n"
        cfg.write_text(original, encoding="utf-8")
        with self.assertRaises(RuntimeError):
            app.sync_manager_download_path(cfg, self.target, [self.legacy])
        self.assertEqual(cfg.read_text(encoding="utf-8"), original)

    def test_local_audio_scan_excludes_any_per_work_staging_subtree(self):
        formal = self.target / "RJ123456" / "formal.m4a"
        temporary = self.target / "RJ123456" / ".asmr-staging" / "temporary.m4a"
        formal.parent.mkdir(parents=True)
        temporary.parent.mkdir(parents=True)
        formal.write_bytes(b"formal")
        temporary.write_bytes(b"temporary")
        with patch.object(app, "TARGET_EXPECTED", self.target):
            self.assertEqual(app.list_local_audio_files({}, {}), [formal])

    def test_unprepared_native_source_is_not_globally_imported(self):
        work_dir = self.target / "RJ123456"
        work_dir.mkdir()
        raw_source = work_dir / "01-original.m4a"
        raw_source.write_bytes(b"unprepared")
        state = {
            "works": {
                "123456": {
                    "phase": "trackwise",
                    "source_ref": "RJ123456",
                    "trackwise_selected_paths": ["01-original.m4a"],
                    "trackwise_tracks": {"01-original.m4a": {}},
                }
            }
        }
        with patch.object(app, "TARGET_EXPECTED", self.target):
            self.assertEqual(app.list_local_audio_files({}, state), [])

    def test_prepared_trackwise_output_is_eligible_for_bounded_import(self):
        work_dir = self.target / "RJ123456"
        work_dir.mkdir()
        ready = work_dir / "01-ready.m4a"
        ready.write_bytes(b"prepared")
        state = {
            "works": {
                "123456": {
                    "phase": "trackwise",
                    "source_ref": "RJ123456",
                    "trackwise_selected_paths": ["01-ready.m4a"],
                    "trackwise_tracks": {
                        "01-ready.m4a": {"prepared": True, "ready_for_upload": True}
                    },
                }
            }
        }
        with patch.object(app, "TARGET_EXPECTED", self.target):
            self.assertEqual(app.list_local_audio_files({}, state), [ready])

    def test_trackwise_wav_is_not_taken_by_legacy_wav_converter(self):
        work_dir = self.target / "RJ123456"
        work_dir.mkdir()
        raw_source = work_dir / "01-original.wav"
        raw_source.write_bytes(b"unprepared")
        state = {
            "works": {
                "123456": {
                    "phase": "trackwise",
                    "source_ref": "RJ123456",
                    "trackwise_selected_paths": ["01-original.wav"],
                }
            }
        }
        with patch.object(app, "TARGET_EXPECTED", self.target):
            app.convert_legacy_wavs(state)
        self.assertTrue(raw_source.is_file())

    def test_ready_selector_uses_existing_assets_not_just_empty_directories(self):
        first = self.target / "RJ123456"
        empty = self.target / "RJ234567"
        first.mkdir()
        (first / ".asmr-staging").mkdir()
        (first / ".asmr-staging" / "01.wav").write_bytes(b"audio")
        empty.mkdir()
        items = [{"id": 123456}, {"id": 234567}]
        state = {
            "works": {
                "123456": {"phase": "trackwise", "source_ref": "RJ123456"},
                "234567": {"phase": "downloaded", "source_ref": "RJ234567"},
            }
        }
        self.assertEqual(
            app.ready_staged_work_items(items, state, self.legacy, allow_conversion=True, target=self.target),
            [items[0]],
        )

    def test_disk_full_errors_are_detected(self):
        self.assertTrue(app.is_disk_full_error(OSError(28, "No space left on device")))
        self.assertTrue(app.is_disk_full_error("OSError: [Errno 28] No space left on device"))
        self.assertFalse(app.is_disk_full_error("HTTP 403 Forbidden"))

    def test_run_cmd_raises_on_disk_full_output(self):
        result = subprocess.CompletedProcess(["asmr", "file", "check", "RJ123456"], 1, "", "OSError: [Errno 28] No space left on device")
        with patch.object(app.subprocess, "run", return_value=result):
            with self.assertRaises(app.DiskSpaceExhausted):
                app.run_cmd(["asmr", "file", "check", "RJ123456"])

    def test_physical_reserve_checks_existing_parent_before_temp_directory_exists(self):
        new_temp = self.target / "RJ123456" / ".asmr-staging"
        with patch.object(
            app.shutil, "disk_usage",
            return_value=SimpleNamespace(free=app.MIN_FREE_DISK_BYTES + 1),
        ) as usage:
            app.enforce_physical_disk_reserve(new_temp, "转换前检查")
        usage.assert_called_once_with(self.target)

    def test_aria2_wait_stops_when_physical_reserve_is_crossed(self):
        with (
            patch.object(app, "aria2_active_waiting_tasks", return_value=[{"status": "active"}]),
            patch.object(app.shutil, "disk_usage", return_value=SimpleNamespace(free=app.MIN_FREE_DISK_BYTES - 1)),
        ):
            with self.assertRaises(app.DiskSpaceReserveReached):
                app.wait_aria2_queue(object())


if __name__ == "__main__":
    unittest.main()
