"""Safety tests; use temporary databases and fake lifecycle calls."""
from contextlib import closing
import importlib.util
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

script = Path(__file__).with_name('updater.py')
spec = importlib.util.spec_from_file_location('local_updater', script)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class UpdateSafety(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='freellmapi-updater-')
        self.base = Path(self.temp.name)
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        self.run = self.base / 'backup'
        self.run.mkdir()
        self.updater = module.Updater(self.repo, Path(shutil.which('node') or '/nonexistent/node'))
        self.updater.run_dir = self.run
        self.updater.database = self.repo / 'database.sqlite'
        self.updater.log = (self.run / 'test.log').open('w')
        self.updater.say = Mock()

    def tearDown(self):
        self.updater.close()
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo,
                                       stderr=subprocess.DEVNULL, text=True).strip()

    def init_git(self):
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        (self.repo / 'file').write_text('old')
        self.git('add', 'file')
        self.git('commit', '-m', 'old')
        old = self.git('rev-parse', 'HEAD')
        (self.repo / 'file').write_text('new')
        self.git('commit', '-am', 'new')
        return old

    def database(self, path, value):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE data(value)')
            db.execute('INSERT INTO data VALUES(?)', (value,))

    def value(self, path):
        with closing(sqlite3.connect(path)) as db:
            return db.execute('SELECT value FROM data').fetchone()[0]

    def test_backup_includes_wal_transactions(self):
        self.database(self.updater.database, 'first')
        with closing(sqlite3.connect(self.updater.database)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute("INSERT INTO data VALUES('second')")
            db.commit()
            destination = self.run / 'copy.sqlite'
            module.backup_db(self.updater.database, destination)
            with closing(sqlite3.connect(destination)) as backup:
                self.assertEqual(backup.execute('SELECT COUNT(*) FROM data').fetchone()[0], 2)
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

    def test_dirty_worktree_stops_preflight(self):
        self.updater.git = Mock(return_value=' M file')
        with self.assertRaisesRegex(RuntimeError, '未提交'):
            self.updater.check_clean()

    def test_wrong_branch_stops_preflight(self):
        self.updater.git = Mock(side_effect=['', 'other'])
        with self.assertRaisesRegex(RuntimeError, '不是 main'):
            self.updater.check_clean()

    def acquire(self):
        self.updater.log.close()
        self.updater.state = self.base / 'state'
        self.updater.lock = self.updater.state / 'active.lock'
        self.updater.acquire()

    def test_second_update_cannot_remove_first_lock(self):
        self.acquire()
        other = module.Updater(self.repo, self.updater.node)
        other.state, other.lock = self.updater.state, self.updater.lock
        with self.assertRaisesRegex(RuntimeError, '另一個更新'):
            other.acquire()
        other.close()
        self.assertTrue(self.updater.lock.exists())

    def test_helper_snapshot_is_independent_of_future_source_update(self):
        original = self.base / 'helper.mjs'
        original.write_text('old helper')
        self.updater.helper = original
        self.acquire()
        original.write_text('new helper')
        self.assertEqual(self.updater.helper.read_text(), 'old helper')
        self.assertEqual(self.updater.helper.parent, self.updater.run_dir)

    def setup_rollback(self):
        self.updater.old_head = self.init_git()
        self.updater.activated = True
        self.updater.stop, self.updater.start = Mock(), Mock()
        self.database(self.updater.database, 'failed')
        self.database(self.run / 'pre-activation.sqlite', 'old')
        (self.repo / 'node_modules').mkdir()
        (self.repo / 'node_modules/new').write_text('new')
        saved = self.run / 'previous-assets/node_modules'
        saved.mkdir(parents=True)
        (saved / 'old').write_text('old')
        self.updater.old_assets = ['node_modules']
        self.updater.new_assets = ['node_modules']
        (self.repo / '.env').write_text('keep local config')

    def test_rollback_restores_code_dependencies_and_db_and_keeps_failed_db(self):
        self.setup_rollback()
        self.updater.rollback()
        self.assertEqual((self.repo / 'file').read_text(), 'old')
        self.assertTrue((self.repo / 'node_modules/old').exists())
        self.assertFalse((self.repo / 'node_modules/new').exists())
        self.assertEqual(self.value(self.updater.database), 'old')
        self.assertEqual(self.value(self.run / 'failed-version.sqlite'), 'failed')
        self.assertEqual((self.repo / '.env').read_text(), 'keep local config')
        self.updater.start.assert_called_once()

    def test_rollback_refuses_to_overwrite_concurrent_user_edit(self):
        self.setup_rollback()
        (self.repo / 'file').write_text('user editing')
        with self.assertRaises(RuntimeError):
            self.updater.rollback()
        self.assertEqual((self.repo / 'file').read_text(), 'user editing')
        self.assertTrue((self.repo / 'node_modules/new').exists())
        self.updater.start.assert_not_called()

    def test_launchagent_is_unloaded_before_stopping_service(self):
        self.updater.agent_target = 'gui/501/com.example'
        self.updater.agent_loaded = Mock(side_effect=[True, False])
        self.updater.command = Mock()
        self.updater.listener = Mock(return_value=None)
        self.updater.stop()
        self.updater.command.assert_called_once_with(['launchctl', 'bootout', 'gui/501/com.example'])
        self.updater.listener.assert_called_once()

    def test_launchagent_start_does_not_spawn_a_second_node(self):
        self.updater.agent_plist = self.base / 'agent.plist'
        self.updater.command = Mock()
        self.updater.listener = Mock(return_value=123)
        with patch.object(module.subprocess, 'Popen') as popen:
            self.updater.start()
            popen.assert_not_called()
        self.updater.command.assert_called_once_with(
            ['launchctl', 'bootstrap', f'gui/{module.os.getuid()}', self.updater.agent_plist])
        self.assertEqual(self.updater.new_pid, 123)

    def test_launchagent_bootstrap_retries_only_during_transition(self):
        self.updater.agent_plist = self.base / 'agent.plist'
        self.updater.agent_loaded = Mock(return_value=False)
        self.updater.command = Mock(side_effect=[RuntimeError('launchd draining'), ''])
        self.updater.listener = Mock(return_value=123)
        with patch.object(module.time, 'sleep'):
            self.updater.start()
        self.assertEqual(self.updater.command.call_count, 2)
        self.assertEqual(self.updater.new_pid, 123)

    def test_launchagent_already_loaded_does_not_bootstrap_twice(self):
        self.updater.agent_plist = self.base / 'agent.plist'
        self.updater.agent_loaded = Mock(return_value=True)
        self.updater.command = Mock()
        self.updater.listener = Mock(return_value=123)
        self.updater.start()
        self.updater.command.assert_not_called()
        self.assertEqual(self.updater.new_pid, 123)

    def test_launchagent_stop_failure_prevents_killing_any_process(self):
        self.updater.agent_target = 'gui/501/com.example'
        self.updater.agent_loaded = Mock(return_value=True)
        self.updater.command = Mock(side_effect=RuntimeError('bootout failed'))
        self.updater.listener = Mock()
        with self.assertRaises(RuntimeError):
            self.updater.stop()
        self.updater.listener.assert_not_called()

    def test_fetching_older_fork_does_not_discard_local_commits(self):
        old = self.init_git()
        new = self.git('rev-parse', 'HEAD')
        fork = self.base / 'fork.git'
        subprocess.check_call(['git', 'init', '--bare', '-b', 'main', str(fork)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.git('push', str(fork), f'{old}:refs/heads/main')
        candidate = self.base / 'candidate'
        subprocess.check_call(['git', 'clone', '--no-hardlinks', str(self.repo), str(candidate)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.updater.candidate = candidate
        self.updater.git('remote', 'set-url', 'origin', str(fork), cwd=candidate)
        self.updater.merge_candidate_remote('origin')
        self.assertEqual(self.updater.git('rev-parse', 'origin/main', cwd=candidate), old)
        self.assertEqual(self.updater.git('rev-parse', 'HEAD', cwd=candidate), new)
        self.assertEqual(self.git('rev-parse', 'HEAD'), new)

    def setup_fork(self):
        old = self.init_git()
        fork = self.base / 'fork.git'
        subprocess.check_call(['git', 'init', '--bare', '-b', 'main', str(fork)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.git('push', str(fork), f'{old}:refs/heads/main')
        self.git('remote', 'add', 'origin', str(fork))
        self.updater.origin = str(fork)
        return fork

    def test_fork_upstream_and_local_edits_are_merged_without_losing_any(self):
        old = self.init_git()
        local = self.git('rev-parse', 'HEAD')
        tips = []
        remotes = {}
        for name in ['origin', 'upstream']:
            bare, clone = self.base / f'{name}.git', self.base / f'{name}-writer'
            subprocess.check_call(['git', 'init', '--bare', '-b', 'main', str(bare)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.git('push', str(bare), f'{old}:refs/heads/main')
            subprocess.check_call(['git', 'clone', str(bare), str(clone)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for setting, value in [('user.name', 'Test'), ('user.email', 'test@example.invalid')]:
                subprocess.check_call(['git', '-C', str(clone), 'config', setting, value])
            (clone / name).write_text(name)
            for args in [('add', '.'), ('commit', '-m', name), ('push', 'origin', 'main')]:
                subprocess.check_call(['git', '-C', str(clone), *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            tips.append(subprocess.check_output(['git', '-C', str(clone), 'rev-parse', 'HEAD'], text=True).strip())
            remotes[name] = bare
        candidate = self.base / 'candidate'
        subprocess.check_call(['git', 'clone', '--no-hardlinks', str(self.repo), str(candidate)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.updater.candidate = candidate
        self.updater.git('config', 'user.name', 'Test', cwd=candidate)
        self.updater.git('config', 'user.email', 'test@example.invalid', cwd=candidate)
        self.updater.git('remote', 'set-url', 'origin', str(remotes['origin']), cwd=candidate)
        self.updater.git('remote', 'add', 'upstream', str(remotes['upstream']), cwd=candidate)
        for remote in ['origin', 'upstream']:
            self.updater.merge_candidate_remote(remote)
        for tip in [local, *tips]:
            self.updater.git('merge-base', '--is-ancestor', tip, 'HEAD', cwd=candidate)
        self.assertEqual((candidate / 'file').read_text(), 'new')
        self.assertEqual((candidate / 'origin').read_text(), 'origin')
        self.assertEqual((candidate / 'upstream').read_text(), 'upstream')
        self.assertEqual(self.git('rev-parse', 'HEAD'), local)

    def test_validated_local_commit_is_pushed_and_read_back(self):
        fork = self.setup_fork()
        self.updater.validated = True
        self.updater.candidate_head = self.git('rev-parse', 'HEAD')
        self.updater.helper_call = Mock()
        result = self.updater.publish()
        remote = subprocess.check_output(['git', '--git-dir', str(fork), 'rev-parse', 'main'], text=True).strip()
        self.assertEqual(result['commit'], remote)
        self.assertEqual(remote, self.updater.candidate_head)
        self.assertEqual(result['status'], 'synced')

    def test_changed_push_destination_is_rejected(self):
        self.setup_fork()
        self.git('remote', 'set-url', '--push', 'origin', str(self.base / 'wrong.git'))
        self.updater.validated = True
        self.updater.candidate_head = self.git('rev-parse', 'HEAD')
        self.updater.helper_call = Mock()
        with self.assertRaisesRegex(RuntimeError, '目的地'):
            self.updater.publish()
        self.updater.helper_call.assert_not_called()

    def test_no_push_before_validation(self):
        self.updater.git = Mock()
        with self.assertRaisesRegex(RuntimeError, '尚未完成'):
            self.updater.publish()
        self.updater.git.assert_not_called()

    def test_concurrent_remote_commit_is_never_force_overwritten(self):
        fork = self.setup_fork()
        other = self.base / 'other'
        subprocess.check_call(['git', 'clone', str(fork), str(other)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for name, value in [('user.name', 'Test'), ('user.email', 'test@example.invalid')]:
            subprocess.check_call(['git', '-C', str(other), 'config', name, value])
        (other / 'remote-file').write_text('remote change')
        for args in [('add', '.'), ('commit', '-m', 'remote'), ('push', 'origin', 'main')]:
            subprocess.check_call(['git', '-C', str(other), *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tip = subprocess.check_output(['git', '--git-dir', str(fork), 'rev-parse', 'main'], text=True).strip()
        self.updater.validated = True
        self.updater.candidate_head = self.git('rev-parse', 'HEAD')
        self.updater.helper_call = Mock()
        with self.assertRaises(RuntimeError):
            self.updater.publish()
        self.assertEqual(subprocess.check_output(['git', '--git-dir', str(fork), 'rev-parse', 'main'], text=True).strip(), tip)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.updater.candidate_head)

    def test_failed_push_keeps_validated_service_and_pending_result(self):
        u = self.updater
        for name in ['acquire', 'preflight', 'backup', 'auto_commit', 'prepare_candidate', 'activate']:
            setattr(u, name, Mock())
        u.candidate_head = 'tested-commit'
        u.publish = Mock(side_effect=RuntimeError('network unavailable'))
        u.rollback = Mock()
        u.stopped = True
        (self.run / 'live-verification.json').write_text('{"ok":true}')
        with patch.object(module, 'Updater', return_value=u), patch.object(module, 'find_node', return_value=u.node), patch.object(module.sys, 'argv', ['updater']):
            self.assertEqual(module.main(), 1)
        result = module.json.loads((self.run / 'result.json').read_text())
        self.assertTrue(result['ok'])
        self.assertEqual(result['sync']['status'], 'pending')
        u.rollback.assert_not_called()

    def prepare_local_changes(self):
        self.init_git()
        self.updater.old_head = self.git('rev-parse', 'HEAD')
        (self.repo / 'file').write_text('uncommitted edit')
        (self.repo / 'new-code').write_text('new source')
        self.updater.helper_call = Mock()

    def test_auto_commit_saves_modified_and_new_source_after_audit(self):
        self.prepare_local_changes()
        previous = self.updater.old_head
        self.updater.auto_commit()
        self.assertNotEqual(self.updater.auto_commit_id, previous)
        self.assertEqual(self.git('show', 'HEAD:file'), 'uncommitted edit')
        self.assertEqual(self.git('show', 'HEAD:new-code'), 'new source')
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.updater.helper_call.assert_called_once()
        self.assertTrue((self.run / 'uncommitted-source.tar').exists())

    def test_failed_privacy_check_leaves_head_index_and_files_unchanged(self):
        self.prepare_local_changes()
        previous = self.updater.old_head
        index = self.repo / '.git/index'
        before = index.read_bytes()
        self.updater.helper_call = Mock(side_effect=RuntimeError('sensitive content'))
        with self.assertRaises(RuntimeError):
            self.updater.auto_commit()
        self.assertEqual(self.git('rev-parse', 'HEAD'), previous)
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual((self.repo / 'file').read_text(), 'uncommitted edit')

    def test_concurrent_working_file_edit_prevents_auto_commit(self):
        self.prepare_local_changes()
        previous = self.updater.old_head
        self.updater.helper_call = Mock(side_effect=lambda *a, **kw: (self.repo / 'file').write_text('edited during audit'))
        with self.assertRaisesRegex(RuntimeError, '又有修改'):
            self.updater.auto_commit()
        self.assertEqual(self.git('rev-parse', 'HEAD'), previous)
        self.assertEqual((self.repo / 'file').read_text(), 'edited during audit')

    def test_node_discovery_accepts_supported_version(self):
        node = self.base / 'node'
        node.touch()
        (self.base / 'npm').touch()
        with patch.object(module.subprocess, 'run', return_value=Mock(returncode=0, stdout='24')):
            self.assertEqual(module.find_node(node), node.resolve())

    def test_node_discovery_refuses_unsupported_version(self):
        node = self.base / 'node'
        node.touch()
        (self.base / 'npm').touch()
        with patch.object(module.subprocess, 'run', return_value=Mock(returncode=0, stdout='26')):
            with self.assertRaisesRegex(RuntimeError, 'Node 22'):
                module.find_node(node)


if __name__ == '__main__':
    unittest.main(verbosity=2)
