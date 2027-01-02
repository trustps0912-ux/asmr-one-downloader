from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asmr_marked as app


class AppleMusicCloudIdleRecoveryTests(unittest.TestCase):
    @staticmethod
    def clean_activity(track_count: int = 24456) -> dict[str, int | bool]:
        return {
            "file_track_count": track_count,
            "cloud_status_count": track_count,
            "unknown_count": 0,
            "not_uploaded_count": 0,
            "unrecognized_count": 0,
            "converting": False,
        }

    def test_full_library_scan_recovers_after_apple_event_error(self):
        clean = self.clean_activity()
        with (
            patch.object(
                app,
                "query_music_library_cloud_activity",
                side_effect=[RuntimeError("AppleScript error -1728"), clean, clean, clean],
            ) as query,
            patch.object(app, "ensure_apple_music_running") as wake,
            patch.object(app.time, "sleep") as sleep,
        ):
            app.wait_for_music_cloud_library_idle()

        self.assertEqual(query.call_count, 4)
        wake.assert_called_once_with(relaunch=True, max_attempts=1)
        self.assertEqual(sleep.call_count, 3)  # one recovery delay + two stable-sample gaps

    def test_scan_error_resets_the_consecutive_clean_window(self):
        clean = self.clean_activity()
        with (
            patch.object(
                app,
                "query_music_library_cloud_activity",
                side_effect=[clean, RuntimeError("temporary -1728"), clean, clean, clean],
            ) as query,
            patch.object(app, "ensure_apple_music_running") as wake,
            patch.object(app.time, "sleep"),
        ):
            app.wait_for_music_cloud_library_idle()

        # The pre-error clean sample cannot be counted toward the 3-sample window.
        self.assertEqual(query.call_count, 5)
        wake.assert_called_once_with(relaunch=True, max_attempts=1)

    def test_full_library_scan_recovers_past_the_old_five_attempt_limit(self):
        attempts = app.MUSIC_STATUS_QUERY_RECOVERY_ATTEMPTS
        clean = self.clean_activity()
        errors = [RuntimeError("AppleScript error -1728") for _ in range(attempts + 2)]
        with (
            patch.object(
                app,
                "query_music_library_cloud_activity",
                side_effect=errors + [clean, clean, clean],
            ) as query,
            patch.object(app, "ensure_apple_music_running") as wake,
            patch.object(app.time, "sleep"),
        ):
            app.wait_for_music_cloud_library_idle()

        self.assertEqual(query.call_count, attempts + 5)
        self.assertEqual(wake.call_count, attempts + 2)
        self.assertTrue(
            all(call.kwargs == {"relaunch": True, "max_attempts": 1} for call in wake.call_args_list)
        )

    def test_unconfirmed_batch_does_not_quit_music_or_advance(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "pending.m4a"
            source.write_bytes(b"audio")
            manifest = {}
            state = {"works": {}, "music_files": manifest}
            with (
                patch.object(app, "select_upload_batch", return_value=[source]),
                patch.object(app, "ensure_apple_music_running"),
                patch.object(app, "import_files_into_music"),
                patch.object(app, "wait_until_uploaded_and_release"),
                patch.object(app, "music_manifest", return_value=manifest),
                patch.object(app, "batch_track_confirmed_and_released", return_value=False),
                patch.object(app, "restart_apple_music_after_batch") as quit_music,
            ):
                count, confirmed = app.import_and_release_upload_batches(
                    [source], manifest, state, "asmrone"
                )

        self.assertEqual(count, 1)
        self.assertFalse(confirmed)
        quit_music.assert_not_called()


    def test_single_track_cloud_query_retries_past_the_old_five_attempt_limit(self):
        attempts = app.MUSIC_STATUS_QUERY_RECOVERY_ATTEMPTS
        expected = {"PID-1": "unknown"}
        state = {"music_files": {}}
        with (
            patch.object(
                app,
                "query_cloud_statuses",
                side_effect=[RuntimeError("Apple Events unavailable") for _ in range(attempts + 2)] + [expected],
            ) as query,
            patch.object(app, "ensure_apple_music_running") as wake,
            patch.object(app, "atomic_write_json"),
            patch.object(app, "save_state"),
            patch.object(app.time, "sleep"),
        ):
            result = app.query_cloud_statuses_with_recovery(["PID-1"], state)

        self.assertEqual(result, expected)
        self.assertEqual(query.call_count, attempts + 3)
        self.assertEqual(wake.call_count, attempts + 2)

    def test_library_scan_uses_bounded_batches_and_marks_unreadable_track_unknown(self):
        script = app.MUSIC_CLOUD_LIBRARY_ACTIVITY_APPLESCRIPT
        self.assertIn("set batchSize to 100", script)
        self.assertIn("cloud status of batchTracks", script)
        self.assertIn("if errorNumber is -1728 then", script)
        self.assertIn(
            "cloud status of (item trackIndex of libraryTracks)",
            script,
        )
        self.assertIn('set statusText to "unknown"', script)


if __name__ == "__main__":
    unittest.main()
