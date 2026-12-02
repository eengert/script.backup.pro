"""Playback policy and real scheduler/backup UI boundary regressions."""
import threading
import unittest
from unittest import mock

from tests.test_scheduler import FakeBackup, FakeOperationSettings, FakeUtils
from resources.lib import background_ui as ui
from resources.lib import scheduler as scheduler_module
from resources.lib import backup as backup_module
from resources.lib import progressbar
from resources.lib import vfs


class PolicyFixture:
    def setUp(self):
        self.now = 0.0
        self.video = False
        self.shown = []
        self.transients = []
        self.logs = []
        self.policy = ui.BackgroundPresentation(
            playing=lambda: self.video, clock=lambda: self.now,
            present=lambda *args: self.shown.append(args),
            notify=self.transients.append,
            log=lambda *args: self.logs.append(args))

    def finish(self, priority=ui.BackgroundPresentation.SUCCESS, message='done'):
        self.policy.result('Backup Pro', message, priority)


class PolicyTests(PolicyFixture, unittest.TestCase):
    def test_idle_success_is_presented_on_tick_not_in_backup(self):
        self.finish()
        self.assertEqual([], self.shown)
        self.policy.poll()
        self.assertEqual([('Backup Pro', 'done', 1)], self.shown)
        self.policy.poll()
        self.assertEqual(1, len(self.shown))

    def test_video_success_is_not_presented_and_logs_immediately(self):
        self.video = True
        self.finish()
        self.now = 1000
        self.policy.poll()
        self.assertEqual([], self.shown)
        self.assertEqual('done', self.logs[0][0])

    def test_five_continuously_idle_seconds_required(self):
        self.video = True
        self.finish()
        self.video = False
        self.policy.poll()
        self.now = 4.999
        self.policy.poll()
        self.assertEqual([], self.shown)
        self.now = 5.0
        self.policy.poll()
        self.assertEqual(1, len(self.shown))

    def test_short_video_event_between_ticks_resets_grace(self):
        self.video = True
        self.finish()
        self.video = False
        self.policy.poll()
        self.now = 4
        self.video = True
        # The service receives a player event before the next scheduler tick.
        self.policy.hide_progress()
        self.video = False
        self.now = 5
        self.policy.poll()
        self.now = 9
        self.policy.poll()
        self.assertEqual([], self.shown)
        self.now = 10
        self.policy.poll()
        self.assertEqual(1, len(self.shown))

    def test_new_video_resets_grace(self):
        self.video = True
        self.finish()
        self.video = False
        self.policy.poll()
        self.now = 4
        self.video = True
        self.policy.poll()
        self.video = False
        self.now = 5
        self.policy.poll()
        self.now = 9.99
        self.policy.poll()
        self.assertEqual([], self.shown)
        self.now = 10
        self.policy.poll()
        self.assertEqual(1, len(self.shown))

    def test_final_playback_recheck_prevents_presentation(self):
        self.video = True
        self.finish()
        self.video = False
        self.policy.poll()
        self.now = 5
        self.policy.playing = mock.Mock(side_effect=[False, True])
        self.policy.poll()
        self.assertEqual([], self.shown)
        self.assertEqual(2, self.policy.playing.call_count)
        self.policy.playing = lambda: False
        self.now = 6
        self.policy.poll()
        self.now = 10
        self.policy.poll()
        self.assertEqual([], self.shown)
        self.now = 11
        self.policy.poll()
        self.assertEqual(1, len(self.shown))

    def test_uncertain_player_state_defers(self):
        self.policy.playing = mock.Mock(side_effect=RuntimeError('player unavailable'))
        self.finish()
        self.policy.poll()
        self.assertEqual([], self.shown)

    def test_transients_are_discarded_not_replayed(self):
        self.video = True
        for message in ['starting', 'next run', 'still working']:
            self.policy.transient(message)
        self.finish()
        self.video = False
        self.policy.poll()
        self.now = 5
        self.policy.poll()
        self.assertEqual([], self.transients)
        self.assertEqual([('Backup Pro', 'done', 1)], self.shown)

    def test_failure_wins_and_produces_one_acknowledged_dialog(self):
        self.policy.present = self.policy._present
        dialog = mock.Mock()
        with mock.patch.object(ui.xbmcgui, 'Dialog', return_value=dialog, create=True):
            self.video = True
            self.policy.transient('starting')
            self.finish(2, 'warning')
            self.finish(3, 'failed with complete details')
            self.finish(2, 'warning later')
            self.finish(1, 'succeeded later')
            self.policy.poll()
            dialog.ok.assert_not_called()
            self.video = False
            self.policy.poll()
            self.now = 5
            self.policy.poll()
            self.policy.poll()
        dialog.ok.assert_called_once_with('Backup Pro', 'failed with complete details')
        dialog.notification.assert_not_called()
        self.assertEqual([], self.transients)

    def test_latest_equal_priority_result_wins(self):
        self.finish(message='old success')
        self.finish(message='latest success')
        self.policy.transient('next run')
        self.policy.poll()
        self.assertEqual([], self.transients)
        self.assertEqual([('Backup Pro', 'latest success', 1)], self.shown)

    def test_default_final_results_use_acknowledged_dialog_not_notification(self):
        for priority in [ui.BackgroundPresentation.SUCCESS, ui.BackgroundPresentation.FAILURE]:
            with self.subTest(priority=priority):
                dialog = mock.Mock()
                with mock.patch.object(
                        ui.xbmcgui, 'Dialog', return_value=dialog, create=True):
                    ui.BackgroundPresentation._present('BP', 'full result', priority)
                dialog.ok.assert_called_once_with('BP', 'full result')
                dialog.notification.assert_not_called()

    def test_transients_are_log_only_in_every_playback_state(self):
        for state, active in [('idle', False), ('playing', True), ('paused', True)]:
            with self.subTest(state=state):
                playing, present, notify, log = [mock.Mock() for _ in range(4)]
                playing.return_value = active
                policy = ui.BackgroundPresentation(
                    playing=playing, present=present, notify=notify, log=log)
                with mock.patch.object(ui.xbmcgui, 'Dialog', create=True) as dialog, \
                        mock.patch.object(ui.utils, 'showNotification') as direct:
                    policy.transient('starting')
                    log.assert_called_once()
                    self.assertEqual('starting', log.call_args.args[0])
                    playing.assert_not_called()
                    self.assertIsNone(policy._pending)
                    policy.poll()
                    notify.assert_not_called()
                    present.assert_not_called()
                    direct.assert_not_called()
                    dialog.assert_not_called()

    def test_idle_transient_then_video_has_no_toast_to_linger(self):
        self.policy.transient('starting')
        self.video = True
        self.policy.transient('next run')
        self.policy.poll()
        self.video = False
        self.policy.poll()
        self.now = 5
        self.policy.poll()
        self.assertEqual([], self.transients)
        self.assertEqual([], self.shown)
        self.assertIsNone(self.policy._pending)
        self.assertEqual(['starting', 'next run'], [x[0] for x in self.logs])


class PlayerSignalTests(unittest.TestCase):
    def test_paused_video_uses_video_signal_not_speed_or_window(self):
        # isPlayingVideo stays true for a paused video in Kodi. The
        # abstraction must not gate that signal on playing speed.
        player = mock.Mock()
        player.isPlayingVideo.return_value = True
        with mock.patch.object(ui.xbmc, 'Player', return_value=player, create=True):
            self.assertTrue(ui.video_active())
        player.isPlaying.assert_not_called()
        player.getPlayingFile.assert_not_called()

    def test_audio_only_does_not_suppress(self):
        player = mock.Mock()
        player.isPlayingVideo.return_value = False
        player.isPlayingAudio.return_value = True
        with mock.patch.object(ui.xbmc, 'Player', return_value=player, create=True):
            self.assertFalse(ui.video_active())

    def test_missing_player_fails_closed(self):
        with mock.patch.object(ui.xbmc, 'Player', side_effect=RuntimeError, create=True):
            self.assertTrue(ui.video_active())


class ProgressTests(PolicyFixture, unittest.TestCase):
    def test_start_during_video_never_allocates_progress(self):
        self.video = True
        with mock.patch.object(ui, 'BackupProgressBar') as factory:
            bar = ui.PlaybackAwareProgress(self.policy, 1)
            bar.create('BP', 'copy')
            bar.updateProgress(50)
            self.assertFalse(bar.checkCancel())
            bar.close()
            factory.assert_not_called()

    def test_existing_progress_is_closed_without_worker_update(self):
        underlying = mock.Mock()
        closed = threading.Event()
        underlying.close.side_effect = closed.set
        with mock.patch.object(ui, 'BackupProgressBar', return_value=underlying):
            bar = ui.PlaybackAwareProgress(self.policy, 1)
            bar.create('BP', 'copy')
            with self.policy.watch_progress():
                self.video = True
                # The main worker is blocked and sends no progress updates.
                self.assertTrue(closed.wait(2), 'watcher did not hide visible UI')
            self.video = False
            self.now = 10
            bar.updateProgress(99)
            underlying.updateProgress.assert_not_called()
            bar.close()
        self.assertEqual(1, underlying.close.call_count)
        self.assertEqual(set(), self.policy._progress)

    def test_progress_creation_rechecks_before_showing(self):
        self.policy.playing = mock.Mock(side_effect=[False, False, True])
        with mock.patch.object(ui, 'BackupProgressBar') as factory:
            bar = ui.PlaybackAwareProgress(self.policy, 0)
            bar.create('BP', 'copy')
            factory.return_value.create.assert_not_called()
            factory.return_value.close.assert_called_once()
            bar.close()

    def test_progress_mode_none_never_allocates_ui(self):
        with mock.patch.object(ui, 'BackupProgressBar') as factory:
            bar = ui.PlaybackAwareProgress(self.policy, 2)
            bar.create('BP', 'copy')
            bar.updateProgress(60)
            bar.close()
            factory.assert_not_called()

    def test_manual_foreground_cancellation_is_unchanged(self):
        underlying = mock.Mock()
        underlying.iscanceled.return_value = True
        with mock.patch.object(progressbar.xbmcgui, 'DialogProgress', return_value=underlying):
            bar = progressbar.BackupProgressBar(False, 0)
            bar.create('BP', 'restore')
            bar.updateProgress(60, 'working')
            self.assertTrue(bar.checkCancel())
            bar.close()
        underlying.create.assert_called_once()
        underlying.update.assert_called_once_with(60, 'working')
        underlying.close.assert_called_once()


class BackupIntegrationTests(PolicyFixture, unittest.TestCase):
    def backup(self):
        backup = object.__new__(backup_module.XbmcBackup)
        backup.presentation = self.policy
        backup.progressBar = mock.Mock()
        backup._backupCompletionMessage = lambda: 'completed'
        backup._backupFailureMessage = lambda: 'failed: ' + str(backup._failure_reason)
        backup._currentDestinationDiagnostics = lambda path: {}
        backup._rotateBackups = mock.Mock(return_value=True)
        backup._recordLastBackup = mock.Mock()
        backup._cleanupSkinStage = mock.Mock()
        backup._cleanupSqliteStage = mock.Mock()
        backup._discardActiveArtifact = mock.Mock()
        backup._vfs_closed = True
        return backup

    def test_success_does_not_delay_retention_marker_cleanup_or_return(self):
        self.video = True
        backup = self.backup()
        backup._runBackup = lambda override: backup._finalizeBackup(True, '/completed.zip', True)
        self.assertTrue(backup.backup(True))
        backup._rotateBackups.assert_called_once()
        backup._recordLastBackup.assert_called_once_with('/completed.zip')
        backup._cleanupSkinStage.assert_called_once()
        backup._cleanupSqliteStage.assert_called_once()
        backup.progressBar.close.assert_called_once()
        self.assertEqual([], self.shown)
        self.video = False
        self.policy.poll()
        self.now = 5
        self.policy.poll()
        self.assertEqual([('30010', 'completed', 1)], self.shown)

    def test_failure_is_recorded_and_cleaned_without_waiting(self):
        self.video = True
        backup = self.backup()
        backup._runBackup = mock.Mock(side_effect=RuntimeError('write failed'))
        self.assertFalse(backup.backup(True))
        self.assertEqual('write failed', backup._failure_reason)
        backup._discardActiveArtifact.assert_called_once()
        backup._cleanupSqliteStage.assert_called_once()
        backup._cleanupSkinStage.assert_called_once()
        self.assertTrue(any('failed: write failed' in x[0] for x in self.logs))
        self.assertEqual([], self.shown)
        self.video = False
        self.policy.poll()
        self.now = 5
        self.policy.poll()
        self.assertEqual([('30010', 'failed: write failed', 3)], self.shown)

    def _assert_deferred_result_waits_for_acknowledgement(self, success):
        self.policy.present = self.policy._present
        self.video = True
        backup = self.backup()
        failure = 'write failed\nVerification mismatch: expected 1024, got 512'
        if success:
            backup._runBackup = lambda override: backup._finalizeBackup(
                True, '/completed.zip', True)
            expected = 'completed'
        else:
            backup._runBackup = mock.Mock(side_effect=RuntimeError(failure))
            expected = 'failed: ' + failure
        entered = threading.Event()
        dismiss = threading.Event()
        returned = threading.Event()
        dialog = mock.Mock()

        def acknowledged(*args):
            entered.set()
            if not dismiss.wait(2):
                raise AssertionError('test did not dismiss the modal dialog')
            return True

        dialog.ok.side_effect = acknowledged
        with mock.patch.object(ui.xbmcgui, 'Dialog', return_value=dialog, create=True):
            # The operation, its recording and cleanup finish before any
            # presentation, even though the real presenter is modal.
            self.assertEqual(success, backup.backup(True))
            backup._cleanupSqliteStage.assert_called_once()
            backup._cleanupSkinStage.assert_called_once()
            if success:
                backup._recordLastBackup.assert_called_once_with('/completed.zip')
            else:
                self.assertEqual(failure, backup._failure_reason)
                backup._discardActiveArtifact.assert_called_once()
            self.policy.poll()
            dialog.ok.assert_not_called()
            self.video = False
            self.policy.poll()
            self.now = 4.999
            self.policy.poll()
            dialog.ok.assert_not_called()
            self.now = 5

            def present():
                self.policy.poll()
                returned.set()

            thread = threading.Thread(target=present)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertFalse(returned.is_set())
                dialog.ok.assert_called_once_with('30010', expected)
                dialog.notification.assert_not_called()
            finally:
                dismiss.set()
                thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertTrue(returned.is_set())
            self.policy.poll()
            dialog.ok.assert_called_once_with('30010', expected)
            dialog.notification.assert_not_called()

    def test_deferred_success_is_acknowledged_after_grace(self):
        self._assert_deferred_result_waits_for_acknowledgement(True)

    def test_deferred_failure_is_acknowledged_with_complete_details(self):
        self._assert_deferred_result_waits_for_acknowledgement(False)

    def test_early_temp_zip_failure_uses_background_policy(self):
        self.video = True
        backup = self.backup()
        backup.xbmc_vfs = mock.Mock()
        backup.xbmc_vfs.exists.return_value = True
        backup.xbmc_vfs.rmfile.return_value = False
        backup.remote_vfs = mock.Mock(root_path='/backup/')
        backup.ZIP_TEMP_PATH = '/temp/'
        backup._setting_bool = lambda name: True
        with mock.patch.object(backup_module.xbmcgui, 'Window', create=True), \
                mock.patch.object(backup_module.xbmcgui, 'Dialog', create=True) as dialog:
            self.assertFalse(backup._setupVFS(backup.Backup, True))
        dialog.assert_not_called()
        self.assertEqual([], self.shown)
        self.assertEqual(3, self.policy._pending[2])

    def test_manual_final_result_retains_modal_dialog(self):
        backup = self.backup()
        backup.presentation = None
        dialog = mock.Mock()
        with mock.patch.object(backup_module.xbmcgui, 'Dialog', return_value=dialog, create=True):
            backup._showBackupResult('manual completion')
        dialog.ok.assert_called_once_with('30010', 'manual completion')
        self.assertEqual([], self.shown)

    def test_backup_selection_guard_warning_is_deferred(self):
        self.video = True
        backup = self.backup()
        backup.settings_guard = mock.Mock()
        backup.settings_guard.allow_operation.return_value = False
        backup.operation_settings = None
        with mock.patch.object(backup_module.utils, 'showNotification') as direct:
            self.assertFalse(backup._allowBackupSelection('selection'))
        direct.assert_not_called()
        self.assertEqual([], self.shown)
        self.video = False
        self.policy.poll()
        self.now = 5
        self.policy.poll()
        self.assertEqual([], self.shown)
        self.assertEqual(['30237'], self.transients)


class SchedulerIntegrationTests(PolicyFixture, unittest.TestCase):
    def scheduler(self):
        s = object.__new__(scheduler_module.BackupScheduler)
        s.presentation = self.policy
        s.enabled = True
        return s

    def run_scheduled(self, backup=None, guard=None, progress_mode=1):
        s = self.scheduler()
        s.settings_guard = guard
        settings = FakeOperationSettings(progress_mode=progress_mode, schedule_interval=0)
        backup = backup or FakeBackup()
        fake_utils = FakeUtils()
        with mock.patch.object(scheduler_module, 'utils', fake_utils), \
                mock.patch.object(scheduler_module, 'XbmcBackup', return_value=backup) as ctor, \
                mock.patch.object(scheduler_module.BackupOperationSettings, 'capture', return_value=settings):
            attempted = s.doScheduledBackup(progress_mode)
        return s, backup, fake_utils, ctor, attempted

    def test_scheduled_backup_runs_and_disables_one_off_during_video(self):
        self.video = True
        s, backup, utils, ctor, attempted = self.run_scheduled()
        self.assertTrue(attempted)
        self.assertIn(('backup', True), backup.events)
        self.assertFalse(s.enabled)
        self.assertEqual('false', utils.settings_written['enable_scheduler'])
        self.assertIs(self.policy, ctor.call_args.kwargs['presentation'])
        self.assertEqual([], self.shown)
        self.assertEqual([], self.transients)

    def test_no_progress_mode_also_receives_policy(self):
        self.video = True
        _, backup, _, ctor, attempted = self.run_scheduled(progress_mode=2)
        self.assertTrue(attempted)
        self.assertIn(('backup', False), backup.events)
        self.assertIs(self.policy, ctor.call_args.kwargs['presentation'])

    def test_next_run_notice_is_log_only(self):
        s = self.scheduler()
        s.next_run = 0
        s.next_run_path = '/disposable/next_run.txt'
        s.parseSchedule = lambda: '* * * * *'
        utils = FakeUtils(setting_ints={'progress_mode': 1})
        utils.getRegionalTimestamp = lambda *args: 'tomorrow'
        with mock.patch.object(scheduler_module, 'utils', utils), \
                mock.patch.object(scheduler_module, 'croniter') as cron, \
                mock.patch.object(scheduler_module.xbmcvfs, 'File', create=True):
            cron.return_value.get_next.return_value = 200.0
            s.findNextRun(100.0)
        self.assertEqual(200.0, s.next_run)
        self.assertEqual([], self.transients)
        self.assertEqual([], self.shown)
        self.assertIsNone(self.policy._pending)
        self.assertTrue(any('tomorrow' in x[0] for x in self.logs))

    def test_destination_warning_without_video_uses_an_immediate_notification(self):
        _, _, _, _, attempted = self.run_scheduled(FakeBackup(remote_configured=False))
        self.assertFalse(attempted)
        self.assertEqual(['string:30045'], self.transients)
        self.policy.poll()
        self.assertEqual(['string:30045'], self.transients)
        self.assertEqual([], self.shown)

    def test_destination_warning_during_video_is_one_deferred_notification(self):
        # The same video signal stays true while playback is paused.
        self.video = True
        _, _, _, _, attempted = self.run_scheduled(FakeBackup(remote_configured=False))
        self.assertFalse(attempted)
        self.policy.transient('next run')
        self.now = 10
        self.policy.poll()
        self.assertEqual([], self.transients)
        self.assertEqual([], self.shown)
        self.video = False
        self.policy.poll()
        self.now = 14.999
        self.policy.poll()
        self.assertEqual([], self.transients)
        self.now = 15
        self.policy.poll()
        self.policy.poll()
        self.assertEqual(['string:30045'], self.transients)
        self.assertEqual([], self.shown)

    def test_guard_recovery_warning_during_video_is_deferred(self):
        self.video = True
        guard = mock.Mock()
        guard.allow_operation.return_value = False
        guard.admit_scheduler_recovery_snapshot.return_value = None
        guard.last_block_reason.return_value = 'restart'
        guard.recovery_attempt_was_first.return_value = True
        _, _, _, ctor, attempted = self.run_scheduled(guard=guard)
        self.assertFalse(attempted)
        ctor.assert_not_called()
        self.assertEqual([], self.shown)
        self.video = False
        self.policy.poll()
        self.now = 5
        self.policy.poll()
        self.assertEqual([], self.shown)
        self.assertEqual(['string:30237'], self.transients)

    def test_background_dropbox_authorization_does_not_show_dialog_or_exit(self):
        authorizer = mock.Mock()
        authorizer.isAuthorized.return_value = False
        with mock.patch.object(vfs, 'DropboxAuthorizer', return_value=authorizer), \
                mock.patch.object(vfs.xbmcgui, 'Dialog', create=True) as dialog:
            with self.assertRaises(vfs.DropboxAuthorizationError):
                vfs.DropboxFileSystem('/', interactive=False)
        dialog.assert_not_called()

    def test_scheduler_catches_background_authorization_failure(self):
        self.video = True
        s = self.scheduler()
        with mock.patch.object(
                scheduler_module, 'XbmcBackup',
                side_effect=vfs.DropboxAuthorizationError('authorize manually')), \
                mock.patch.object(
                    scheduler_module.BackupOperationSettings, 'capture',
                    return_value=FakeOperationSettings()):
            self.assertFalse(s.doScheduledBackup(1))
        self.assertEqual([], self.shown)
        self.assertTrue(any('authorize manually' in x[0] for x in self.logs))

    def test_disabled_or_guard_blocked_loop_still_drains_result(self):
        from tests.test_scheduler import FakeMonitor
        self.finish()
        s = self.scheduler()
        s.settings_guard = mock.Mock()
        s.settings_guard.poll.return_value = False
        s.settings_guard.unsafe_reason.return_value = 'settings_view_changed'
        s.monitor = FakeMonitor(1)
        s.start()
        self.assertFalse(s.enabled)
        self.assertEqual([('Backup Pro', 'done', 1)], self.shown)

    def test_schedule_advances_while_final_result_is_pending(self):
        from tests.test_scheduler import FakeMonitor
        self.video = True
        s = self.scheduler()
        s.settings_guard = None
        s.next_run = 0
        s.monitor = FakeMonitor(1)
        s.findNextRun = mock.Mock()
        backup = FakeBackup()
        backup.backup = lambda override: self.finish(message='backup completed') or True
        utils = FakeUtils()
        utils.getSettingBool = lambda name: False
        with mock.patch.object(scheduler_module, 'utils', utils), \
                mock.patch.object(scheduler_module, 'XbmcBackup', return_value=backup), \
                mock.patch.object(
                    scheduler_module.BackupOperationSettings, 'capture',
                    return_value=FakeOperationSettings()):
            s.start()
        s.findNextRun.assert_called_once()
        self.assertEqual('backup completed', self.policy._pending[1])
        self.assertEqual([], self.shown)

    def test_deferred_resume_waits_for_grace_then_requires_user_confirmation(self):
        self.video = True
        s = self.scheduler()
        file = mock.Mock()
        file.read.return_value = 'existing-restore-point'
        dialog = mock.Mock()
        dialog.yesno.return_value = True
        restore = mock.Mock()
        with mock.patch.object(scheduler_module.xbmcvfs, 'exists', return_value=True, create=True), \
                mock.patch.object(scheduler_module.xbmcvfs, 'File', return_value=file, create=True), \
                mock.patch.object(scheduler_module.xbmcvfs, 'delete', create=True) as delete, \
                mock.patch.object(scheduler_module.xbmcgui, 'Dialog', return_value=dialog, create=True), \
                mock.patch.object(scheduler_module, 'XbmcBackup', return_value=restore):
            s._resumeRestore()
            self.video = False
            s._resumeRestore()
            self.now = 4.99
            s._resumeRestore()
            dialog.yesno.assert_not_called()
            delete.assert_not_called()
            self.now = 5
            s._resumeRestore()
        dialog.yesno.assert_called_once()
        delete.assert_called_once()
        restore.selectRestore.assert_called_once_with('existing-restore-point')
        restore.restore.assert_called_once()
        self.assertFalse(s._resume_pending)

    def test_deferred_resume_stays_blocked_by_unsafe_settings(self):
        from tests.test_scheduler import FakeMonitor
        s = self.scheduler()
        s._resume_pending = True
        s._resumeRestore = mock.Mock()
        s.settings_guard = mock.Mock()
        s.settings_guard.poll.return_value = False
        s.settings_guard.unsafe_reason.return_value = 'live_update'
        s.settings_guard.scheduler_recovery_ready.return_value = False
        s.next_run = 0
        s.monitor = FakeMonitor(1)
        s.start()
        s._resumeRestore.assert_not_called()

    def test_player_notification_resets_policy_and_hides_progress(self):
        method = mock.Mock()
        monitor = scheduler_module.UpdateMonitor(update_method=lambda: None, playback_method=method)
        monitor.onNotification('xbmc', 'Player.OnAVStart', '{}')
        monitor.onNotification('xbmc', 'Player.OnPause', '{}')
        monitor.onNotification('xbmc', 'VideoLibrary.OnUpdate', '{}')
        self.assertEqual(2, method.call_count)

    def test_manual_dropbox_authorization_keeps_existing_dialog(self):
        authorizer = mock.Mock()
        authorizer.isAuthorized.return_value = False
        dialog = mock.Mock()
        with mock.patch.object(vfs, 'DropboxAuthorizer', return_value=authorizer), \
                mock.patch.object(vfs.xbmcgui, 'Dialog', return_value=dialog, create=True):
            with self.assertRaises(SystemExit):
                vfs.DropboxFileSystem('/')
        dialog.ok.assert_called_once()

    def test_resume_marker_is_not_consumed_during_video(self):
        self.video = True
        s = self.scheduler()
        with mock.patch.object(scheduler_module.xbmcvfs, 'exists', return_value=True, create=True), \
                mock.patch.object(scheduler_module.xbmcvfs, 'File', create=True) as file, \
                mock.patch.object(scheduler_module.xbmcvfs, 'delete', create=True) as delete, \
                mock.patch.object(scheduler_module.xbmcgui, 'Dialog', create=True) as dialog:
            self.assertFalse(s._resumeCheck())
        self.assertTrue(s._resume_pending)
        file.assert_not_called()
        delete.assert_not_called()
        dialog.assert_not_called()


if __name__ == '__main__':
    unittest.main()
