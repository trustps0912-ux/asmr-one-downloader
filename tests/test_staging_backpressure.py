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


class StagingBackpressureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.target = self.root / "Music" / "asmr"
        self.staging = self.target / ".asmr-staging"
        self.staging.mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_staging_limit_blocks_new_downloads_even_when_disk_has_space(self):
        self.assertTrue(
            app.should_pause_new_downloads(
                app.STAGING_LIMIT_BYTES,
                app.MIN_FREE_DISK_BYTES * 4,
            )
        )

    def test_low_physical_free_space_blocks_new_downloads(self):
        self.assertTrue(
            app.should_pause_new_downloads(
                app.STAGING_LIMIT_BYTES // 4,
                app.MIN_FREE_DISK_BYTES - 1,
            )
        )

    def test_downloads_continue_only_below_staging_limit_and_above_free_reserve(self):
        self.assertFalse(
            app.should_pause_new_downloads(
                app.STAGING_LIMIT_BYTES - 1,
                app.MIN_FREE_DISK_BYTES,
            )
        )

    def test_missing_ratio_is_added_incrementally_with_backup(self):
        config_path = self.root / "config.py"
        original = "CAPACITY_LIMIT_GB = 15\nPLAYLIST_NAME = 'custom'\n"
        config_path.write_text(original, encoding="utf-8")

        self.assertTrue(app.ensure_staging_ratio_config(config_path))

        updated = config_path.read_text(encoding="utf-8")
        self.assertIn("CAPACITY_LIMIT_GB = 15", updated)
        self.assertIn("PLAYLIST_NAME = 'custom'", updated)
        self.assertIn('STAGING_PATH = str(Path(TARGET_PATH) / ".asmr-staging")', updated)
        self.assertIn("STAGING_LIMIT_RATIO = 0.20", updated)
        backups = list(self.root.glob("config.py.backup-staging-layout-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), original)

    def test_existing_custom_ratio_is_preserved_and_staging_path_is_migrated(self):
        config_path = self.root / "config.py"
        original = (
            "CAPACITY_LIMIT_GB = 15\n"
            "STAGING_LIMIT_RATIO = 0.35\n"
            "STAGING_PATH = str(Path.home() / 'Music/.asmr-staging')\n"
        )
        config_path.write_text(original, encoding="utf-8")

        self.assertTrue(app.ensure_staging_ratio_config(config_path))

        updated = config_path.read_text(encoding="utf-8")
        self.assertIn("STAGING_LIMIT_RATIO = 0.35", updated)
        self.assertIn('STAGING_PATH = str(Path(TARGET_PATH) / ".asmr-staging")', updated)
        backups = list(self.root.glob("config.py.backup-staging-layout-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), original)

    def test_staging_limit_is_configurable_share_of_shared_capacity(self):
        self.assertGreater(app.STAGING_LIMIT_RATIO, 0)
        self.assertLessEqual(app.STAGING_LIMIT_RATIO, 1)
        self.assertEqual(
            app.STAGING_LIMIT_BYTES,
            int(app.LIMIT_BYTES * app.STAGING_LIMIT_RATIO),
        )

    def test_shared_capacity_also_blocks_new_downloads(self):
        self.assertTrue(
            app.should_pause_new_downloads(
                0, app.MIN_FREE_DISK_BYTES, app.LIMIT_BYTES
            )
        )
        self.assertFalse(
            app.should_pause_new_downloads(
                0, app.MIN_FREE_DISK_BYTES, app.LIMIT_BYTES - 1
            )
        )

    def test_shared_usage_counts_nested_staging_and_formal_audio(self):
        formal = self.target / "RJ123456"
        staged = self.staging / "RJ234567"
        formal.mkdir(parents=True, exist_ok=True)
        staged.mkdir(parents=True, exist_ok=True)
        (formal / "formal.m4a").write_bytes(b"a" * 2048)
        (staged / "staged.m4a").write_bytes(b"b" * 4096)
        expected = app.directory_bytes(formal) + app.directory_bytes(self.staging)
        self.assertEqual(app.total_target_bytes(self.target), expected)

    def test_legacy_aria2_check_skips_rpc_when_no_old_staging_exists(self):
        manager_cfg = {"aria2_config": {}}
        with patch.object(app, "Aria2RPC") as rpc:
            app.wait_for_legacy_staging_aria2_tasks(
                manager_cfg,
                [self.root / "Music" / ".asmr-staging"],
                self.staging,
            )
        rpc.assert_not_called()

    def test_migration_waits_for_active_aria2_tasks_in_old_staging(self):
        legacy = self.root / "Music" / ".asmr-staging"
        old_audio = legacy / "RJ123456" / "01.wav"
        old_audio.parent.mkdir(parents=True)
        old_audio.write_bytes(b"partial")
        rpc = Mock()
        rpc.call.return_value = {"version": "1.37.0"}
        task = {
            "status": "active",
            "files": [{"path": str(old_audio)}],
        }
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
            app.wait_for_legacy_staging_aria2_tasks(
                manager_cfg, [legacy], self.staging
            )

        wait.assert_called_once_with(rpc, [old_audio.resolve()])

    def test_migration_does_not_wait_for_aria2_tasks_outside_old_staging(self):
        legacy = self.root / "Music" / ".asmr-staging"
        outside = self.root / "Downloads" / "elsewhere.wav"
        outside.parent.mkdir(parents=True)
        outside.write_bytes(b"partial")
        rpc = Mock()
        rpc.call.return_value = {"version": "1.37.0"}
        task = {
            "status": "active",
            "files": [{"path": str(outside)}],
        }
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
            app.wait_for_legacy_staging_aria2_tasks(
                manager_cfg, [legacy], self.staging
            )

        wait.assert_not_called()

    def test_legacy_staging_directory_is_moved_without_changing_files(self):
        legacy = self.root / "Music" / ".asmr-staging"
        legacy.mkdir(parents=True)
        source = legacy / "RJ123456" / "01.m4a"
        source.parent.mkdir()
        source.write_bytes(b"audio-content")
        destination = self.target / ".asmr-staging"
        self.staging.rmdir()

        app.migrate_staging_directory([legacy], destination)

        self.assertFalse(legacy.exists())
        self.assertEqual(
            (destination / "RJ123456" / "01.m4a").read_bytes(),
            b"audio-content",
        )

    def test_staging_migration_conflict_preserves_both_directories(self):
        legacy = self.root / "Music" / ".asmr-staging"
        destination = self.target / ".asmr-staging"
        legacy.mkdir(parents=True)
        destination.mkdir(parents=True, exist_ok=True)
        (legacy / "old.m4a").write_bytes(b"old")
        (destination / "new.m4a").write_bytes(b"new")

        with self.assertRaises(RuntimeError):
            app.migrate_staging_directory([legacy], destination)

        self.assertEqual((legacy / "old.m4a").read_bytes(), b"old")
        self.assertEqual((destination / "new.m4a").read_bytes(), b"new")

    def test_manager_download_path_is_updated_only_from_known_legacy_path(self):
        legacy = self.root / "Music" / ".asmr-staging"
        destination = self.target / ".asmr-staging"
        self.target.mkdir(parents=True, exist_ok=True)
        cfg = self.root / "asmrmanager-config.toml"
        cfg.write_text(f"download_path = {str(legacy)!r}\n", encoding="utf-8")

        parsed = app.sync_manager_download_path(cfg, destination, [legacy])

        self.assertEqual(Path(parsed["download_path"]), destination.resolve())
        self.assertTrue(list(self.root.glob("asmrmanager-config.toml.backup-staging-path-*")))

    def test_manager_download_path_does_not_overwrite_unknown_custom_path(self):
        custom = self.root / "CustomDownload"
        destination = self.target / ".asmr-staging"
        cfg = self.root / "asmrmanager-config.toml"
        original = f"download_path = {str(custom)!r}\n"
        cfg.write_text(original, encoding="utf-8")

        with self.assertRaises(RuntimeError):
            app.sync_manager_download_path(
                cfg, destination, [self.root / "Music" / ".asmr-staging"]
            )

        self.assertEqual(cfg.read_text(encoding="utf-8"), original)

    def test_formal_import_scan_excludes_nested_staging_audio(self):
        formal = self.target / "RJ123456" / "formal.m4a"
        staged = self.staging / "RJ234567" / "staged.m4a"
        formal.parent.mkdir(parents=True, exist_ok=True)
        staged.parent.mkdir(parents=True, exist_ok=True)
        formal.write_bytes(b"formal")
        staged.write_bytes(b"staged")
        with patch.object(app, "TARGET_EXPECTED", self.target), patch.object(
            app, "STAGING_EXPECTED", self.staging
        ):
            self.assertEqual(app.list_local_audio_files({}, {}), [formal])

    def test_music_applescripts_do_not_explicitly_activate_music(self):
        for script in (
            app.MUSIC_APP_READINESS_APPLESCRIPT,
            app.IMPORT_APPLESCRIPT,
            app.REMOVE_DOWNLOAD_APPLESCRIPT,
            app.REPAIR_ARTISTS_APPLESCRIPT,
        ):
            self.assertNotRegex(script, r"(?m)^\\s*activate\\s*$")

    def test_music_app_starts_hidden_without_taking_foreground(self):
        with (
            patch.object(app, "_music_process_running", return_value=False),
            patch.object(app, "_wait_for_music_readiness") as wait_ready,
            patch.object(app.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            app.ensure_apple_music_running()
        self.assertEqual(
            run.call_args.args[0],
            ["/usr/bin/open", "-g", "-j", "-a", "Music"],
        )
        wait_ready.assert_called_once_with(
            app.MUSIC_APP_START_TIMEOUT_SECONDS,
            "启动/检查 Music.app",
        )

    def test_only_existing_staged_work_in_safe_phase_is_selected(self):
        ready = self.staging / "RJ123456"
        verified = self.staging / "RJ234567"
        downloading = self.staging / "RJ345678"
        new_work = self.staging / "RJ456789"
        downloaded = self.staging / "RJ567890"
        for folder in (ready, verified, downloading, new_work, downloaded):
            folder.mkdir()
        items = [
            {"id": 123456},
            {"id": 234567},
            {"id": 345678},
            {"id": 456789},
            {"id": 567890},
        ]
        state = {
            "works": {
                "123456": {"phase": "tagged", "source_ref": "RJ123456"},
                "234567": {"phase": "verified", "source_ref": "RJ234567"},
                "345678": {"phase": "downloading", "source_ref": "RJ345678"},
                "456789": {"phase": "new", "source_ref": "RJ456789"},
                "567890": {"phase": "downloaded", "source_ref": "RJ567890"},
            }
        }

        selected_without_conversion = app.ready_staged_work_items(
            items, state, self.staging, allow_conversion=False
        )
        self.assertEqual(selected_without_conversion, [items[0]])

        selected_with_conversion = app.ready_staged_work_items(
            items, state, self.staging, allow_conversion=True
        )
        self.assertEqual(
            selected_with_conversion,
            [items[0], items[1], items[3], items[4]],
        )

    def test_missing_stage_directory_is_never_selected_for_recovery(self):
        items = [{"id": 123456}]
        state = {
            "works": {
                "123456": {"phase": "tagged", "source_ref": "RJ123456"},
            }
        }
        self.assertEqual(
            app.ready_staged_work_items(
                items, state, self.staging, allow_conversion=True
            ),
            [],
        )

    def test_errno_28_and_cli_traceback_are_recognized_as_disk_full(self):
        self.assertTrue(app.is_disk_full_error(OSError(28, "No space left on device")))
        self.assertTrue(
            app.is_disk_full_error(
                "Traceback: OSError: [Errno 28] No space left on device: '/path'"
            )
        )
        self.assertFalse(app.is_disk_full_error("HTTP 403 Forbidden"))

    def test_run_cmd_raises_immediately_on_cli_disk_full_output(self):
        result = subprocess.CompletedProcess(
            ["asmr", "file", "check", "RJ123456"],
            1,
            "",
            "OSError: [Errno 28] No space left on device",
        )
        with patch.object(app.subprocess, "run", return_value=result) as run:
            with self.assertRaises(app.DiskSpaceExhausted):
                app.run_cmd(["asmr", "file", "check", "RJ123456"])
        run.assert_called_once()

    def test_recovery_metadata_does_not_turn_disk_full_into_retryable_failure(self):
        with patch.object(
            app, "run_cmd", side_effect=OSError(28, "No space left on device")
        ):
            with self.assertRaises(app.DiskSpaceExhausted):
                app.refresh_recovery_metadata(
                    "asmr", "RJ123456", self.staging / "RJ123456", []
                )

    def test_physical_reserve_can_be_checked_before_new_staging_dir_exists(self):
        new_staging = self.target / ".asmr-staging-not-created"
        with patch.object(
            app.shutil,
            "disk_usage",
            return_value=SimpleNamespace(free=app.MIN_FREE_DISK_BYTES + 1),
        ) as usage:
            app.enforce_physical_disk_reserve(new_staging, "迁移前检查")
        usage.assert_called_once_with(self.target)

    def test_active_work_finishes_after_staging_quota_but_physical_reserve_is_safe(self):
        rpc = object()
        with (
            patch.object(
                app,
                "aria2_active_waiting_tasks",
                side_effect=[[{"status": "active"}], [], []],
            ),
            patch.object(
                app.shutil,
                "disk_usage",
                return_value=SimpleNamespace(
                    free=app.MIN_FREE_DISK_BYTES + 1,
                ),
            ),
            patch.object(app, "storage_pressure_snapshot") as snapshot,
            patch.object(app.time, "sleep"),
        ):
            app.wait_aria2_queue(rpc)
        snapshot.assert_not_called()

    def test_aria2_wait_stops_at_physical_free_space_reserve(self):
        rpc = object()
        with (
            patch.object(app, "aria2_active_waiting_tasks", return_value=[{"status": "active"}]),
            patch.object(
                app.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=app.MIN_FREE_DISK_BYTES - 1),
            ),
        ):
            with self.assertRaises(app.DiskSpaceReserveReached):
                app.wait_aria2_queue(rpc)


if __name__ == "__main__":
    unittest.main()
