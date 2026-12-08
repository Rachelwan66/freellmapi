#!/usr/bin/env python3
"""macOS local FreeLLMAPI updater; backups and candidate builds stay outside Git."""
import argparse
from contextlib import closing
import datetime
import json
import os
import plistlib
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

FEATURE_COMMIT = 'cccf065f3d66f518a2de9d98b16746e644d8fb52'
ASSETS = ['node_modules', 'server/node_modules', 'client/node_modules',
          'cli/node_modules', 'shared/node_modules', 'server/dist', 'client/dist', 'cli/dist']
TESTS = ['src/__tests__/services/catalog-local-order.test.ts',
         'src/__tests__/services/catalog-sync.test.ts',
         'src/__tests__/routes/proxy-provider-level-skip.test.ts']


def atomic_json(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2))
    temp.chmod(0o600)
    temp.replace(path)


def backup_db(source, destination):
    with closing(sqlite3.connect(f'file:{source}?mode=ro', uri=True)) as src:
        with closing(sqlite3.connect(destination)) as dest:
            src.backup(dest)
            if dest.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise RuntimeError('資料庫備份完整性檢查失敗')
    destination.chmod(0o600)


def read_local_options(repo):
    options = dict(os.environ)
    env_file = repo / '.env'
    if env_file.exists():
        for raw in env_file.read_text().splitlines():
            line = raw.strip()
            if line.startswith('export '):
                line = line[7:]
            if '=' not in line or line.startswith('#'):
                continue
            name, value = line.split('=', 1)
            # Read only operational locations; secrets stay in the application's loader.
            if name.strip() in ('PORT', 'FREEAPI_DB_PATH') and name.strip() not in os.environ:
                options[name.strip()] = value.strip().strip('\"\'')
    db = Path(options.get('FREEAPI_DB_PATH', 'server/data/freeapi.db')).expanduser()
    if not db.is_absolute():
        db = repo / db
    port = int(options.get('PORT', '3001'))
    if not 1 <= port <= 65535:
        raise RuntimeError('PORT 不正確')
    return db.resolve(), port, env_file


class Updater:
    def __init__(self, repo, node):
        self.repo = repo.resolve()
        self.node = node.resolve()
        self.npm = self.node.parent / 'npm'
        self.helper = Path(__file__).with_name('verify.mjs')
        self.state = self.repo.parent / '.FreeLLMAPI-updates'
        self.lock = self.state / 'active.lock'
        self.run_dir = None
        self.log = None
        self.env = dict(os.environ, PATH=str(self.node.parent) + os.pathsep + os.environ.get('PATH', ''))
        self.activated = False
        self.stopped = False
        self.validated = False
        self.old_assets = []
        self.new_assets = []
        self.new_pid = None
        self.old_head = None
        self.locked = False
        self.agent_plist = None
        self.agent_target = None
        self.agent_logs = []

    def say(self, text):
        print(text, flush=True)

    def command(self, args, cwd=None, capture=False, env=None):
        p = subprocess.run([str(a) for a in args], cwd=cwd or self.repo, env=env or self.env,
                           stdout=subprocess.PIPE if capture else self.log,
                           stderr=subprocess.PIPE if capture else subprocess.STDOUT, text=True)
        if p.returncode:
            # Keep command output in a private local log; do not print credentials.
            if capture and self.log:
                self.log.write((p.stdout or '') + (p.stderr or '') + '\n')
                self.log.flush()
            raise RuntimeError(f'指令失敗：{Path(str(args[0])).name}（代碼 {p.returncode}）')
        return p.stdout.strip() if capture else ''

    def git(self, *args, cwd=None, env=None):
        return self.command(['git', *args], cwd=cwd, capture=True, **({'env': env} if env else {}))

    def acquire(self):
        self.state.mkdir(mode=0o700, exist_ok=True)
        self.state.chmod(0o700)
        try:
            self.lock.mkdir(mode=0o700)
        except FileExistsError:
            try:
                pid = int((self.lock / 'pid').read_text())
                os.kill(pid, 0)
            except (ProcessLookupError, ValueError, FileNotFoundError):
                shutil.rmtree(self.lock)
                self.lock.mkdir(mode=0o700)
            else:
                raise RuntimeError('另一個更新程序正在執行；本次未開始')
        (self.lock / 'pid').write_text(str(os.getpid()))
        self.locked = True
        stamp = datetime.datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')
        self.run_dir = self.state / f'{stamp}-{os.getpid()}'
        self.run_dir.mkdir(mode=0o700)
        self.log = (self.run_dir / 'update.log').open('a', buffering=1)
        (self.run_dir / 'update.log').chmod(0o600)
        # Use this run's helper even if the Git update changes the tracked helper.
        saved_helper = self.run_dir / 'verify.mjs'
        shutil.copy2(self.helper, saved_helper)
        self.helper = saved_helper
        shutil.copy2(Path(__file__).with_name('git-safety.mjs'), self.run_dir / 'git-safety.mjs')

    def check_clean(self):
        if self.git('status', '--porcelain'):
            raise RuntimeError('檢查期間又有未提交的修改或新檔案，請重新執行更新')
        if self.git('branch', '--show-current') != 'main':
            raise RuntimeError('目前不是 main 分支，停止更新')

    def preflight(self):
        if not self.node.exists() or not self.npm.exists() or not self.helper.exists():
            raise RuntimeError('缺少 Node、npm 或更新驗收程式')
        major = int(self.command([self.node, '-p', 'process.versions.node.split(".")[0]'], capture=True))
        if not 22 <= major < 25:
            raise RuntimeError('本更新器需要已安裝的 Node 22～24')
        if self.git('branch', '--show-current') != 'main':
            raise RuntimeError('目前不是 main 分支，停止更新')
        if self.git('ls-files', '--unmerged'):
            raise RuntimeError('尚有合併衝突，停止更新')
        upstream = self.git('remote', 'get-url', 'upstream').removesuffix('.git').rstrip('/')
        if upstream != 'https://github.com/tashfeenahmed/freellmapi':
            raise RuntimeError('upstream 並非指定原專案，停止更新')
        self.origin = self.git('remote', 'get-url', 'origin')
        if self.origin.removesuffix('.git').rstrip('/') != 'https://github.com/Rachelwan66/freellmapi':
            raise RuntimeError('origin 並非你的 GitHub 副本，停止更新')
        self.git('merge-base', '--is-ancestor', FEATURE_COMMIT, 'HEAD')
        self.old_head = self.git('rev-parse', 'HEAD')
        self.database, self.port, self.env_file = read_local_options(self.repo)
        if not self.database.is_file():
            raise RuntimeError('找不到現有資料庫，停止更新')
        self.discover_agent()
        self.existing_pid = self.listener()
        if not self.existing_pid:
            raise RuntimeError('正式服務目前未啟動；請先啟動服務再執行更新')

    def agent_loaded(self):
        return bool(self.agent_target) and subprocess.run(
            ['launchctl', 'print', self.agent_target], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL).returncode == 0

    def discover_agent(self):
        matches = []
        for plist in (Path.home() / 'Library/LaunchAgents').glob('*.plist'):
            try:
                with plist.open('rb') as file:
                    config = plistlib.load(file)
            except (OSError, plistlib.InvalidFileException):
                continue
            args = config.get('ProgramArguments', [])
            if (Path(config.get('WorkingDirectory', '/')).resolve() != self.repo
                    or str(self.repo / 'server/dist/index.js') not in args):
                continue
            target = f"gui/{os.getuid()}/{config['Label']}"
            loaded = subprocess.run(['launchctl', 'print', target], stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL).returncode == 0
            if loaded:
                matches.append((plist, target, config))
        if len(matches) > 1:
            raise RuntimeError('有多個背景服務管理這個專案，停止更新')
        if matches:
            self.agent_plist, self.agent_target, config = matches[0]
            self.agent_logs = [config[k] for k in ['StandardOutPath', 'StandardErrorPath'] if k in config]

    def listener(self):
        p = subprocess.run(['/usr/sbin/lsof', '-nP', '-t', f'-iTCP:{self.port}', '-sTCP:LISTEN'],
                           capture_output=True, text=True)
        pids = set(p.stdout.split())
        if not pids:
            return None
        if len(pids) != 1:
            raise RuntimeError('服務埠有多個監聽程序，停止更新')
        pid = int(next(iter(pids)))
        cwd = subprocess.run(['/usr/sbin/lsof', '-a', '-p', str(pid), '-d', 'cwd', '-Fn'],
                             capture_output=True, text=True).stdout
        cmd = subprocess.run(['ps', '-p', str(pid), '-o', 'command='], capture_output=True, text=True).stdout
        if f'n{self.repo}\n' not in cwd or 'server/dist/index.js' not in cmd:
            raise RuntimeError('服務埠由其他程式使用，停止更新')
        return pid

    def helper_call(self, repo, db, mode, report, baseline=None, env=None):
        args = [self.node, self.helper, '--repo', repo, '--db', db, '--env', self.env_file,
                '--mode', mode, '--port', str(self.port), '--report', report]
        if baseline:
            args += ['--baseline', baseline]
        self.command(args, cwd=repo, **({'env': env} if env else {}))

    def backup(self):
        self.say('① 備份資料庫、設定與目前程式版本…')
        backup_db(self.database, self.run_dir / 'before.sqlite')
        self.command(['git', 'archive', '--format=tar', f'--output={self.run_dir / "source-before.tar"}', 'HEAD'])
        for source, name in [(self.env_file, 'app.env'), (self.repo / 'server/.env', 'server.env'),
                             (self.database.parent / '.encryption-key', 'encryption-key'),
                             (self.repo / '.git/config', 'git-config'),
                             (self.agent_plist or self.run_dir / 'absent', 'launch-agent.plist')]:
            if source.is_file():
                shutil.copy2(source, self.run_dir / name)
                (self.run_dir / name).chmod(0o600)
        self.baseline = self.run_dir / 'order-before.json'
        self.helper_call(self.repo, self.database, 'snapshot', self.baseline)
        atomic_json(self.run_dir / 'manifest.json', {'before_commit': self.old_head, 'repo': str(self.repo),
                    'database': str(self.database), 'launch_agent': self.agent_target, 'started_at': datetime.datetime.now().astimezone().isoformat()})

    def auto_commit(self):
        if not self.git('status', '--porcelain'):
            self.auto_commit_id = None
            return
        self.say('① 檢查未提交修改，通過後自動提交…')
        index = Path(self.git('rev-parse', '--git-path', 'index'))
        if not index.is_absolute():
            index = self.repo / index
        initial_index = index.read_bytes() if index.exists() else None
        private_index = self.run_dir / 'commit-index'
        if initial_index is not None:
            private_index.write_bytes(initial_index)
            private_index.chmod(0o600)
        env = dict(self.env, GIT_INDEX_FILE=str(private_index))
        if initial_index is None:
            self.git('read-tree', 'HEAD', env=env)
        self.git('add', '-A', env=env)
        tree = self.git('write-tree', env=env)
        self.git('archive', '--format=tar', f'--output={self.run_dir / "uncommitted-source.tar"}', tree)
        self.helper_call(self.repo, self.database, 'audit-index',
                         self.run_dir / 'auto-commit-audit.json', env=env)
        if self.git('diff', '--name-only', env=env):
            raise RuntimeError('檢查期間檔案又有修改，未提交，請重新執行')
        if (index.read_bytes() if index.exists() else None) != initial_index:
            raise RuntimeError('檢查期間暫存區已變動，未提交')
        if self.git('rev-parse', 'HEAD') != self.old_head:
            raise RuntimeError('檢查期間 Git 版本已變動，未提交')
        if initial_index is not None:
            (self.run_dir / 'index-before').write_bytes(initial_index)
            (self.run_dir / 'index-before').chmod(0o600)
        self.git('commit', '-m', 'chore: save verified local changes before update', env=env)
        self.auto_commit_id = self.git('rev-parse', 'HEAD')
        self.git('reset', '--mixed', 'HEAD')
        self.old_head = self.auto_commit_id
        self.check_clean()
        atomic_json(self.run_dir / 'auto-commit.json', {'commit': self.auto_commit_id, 'tree': tree})

    def merge_candidate_remote(self, remote):
        # A local clone initially records origin/main at our local HEAD. Its
        # real fork may be older. Refresh only this disposable tracking ref;
        # the candidate's main branch is retained and updated by merge below.
        self.git('fetch', '--no-tags', remote,
                 f'+refs/heads/main:refs/remotes/{remote}/main', cwd=self.candidate)
        self.git('merge', '--no-edit', f'{remote}/main', cwd=self.candidate)

    def prepare_candidate(self):
        self.say('② 在獨立副本合併 GitHub 與原專案更新…')
        self.candidate = self.run_dir / 'candidate'
        self.command(['git', 'clone', '--no-hardlinks', '--single-branch', '--branch', 'main', self.repo, self.candidate])
        self.git('config', 'user.name', self.git('config', 'user.name'), cwd=self.candidate)
        self.git('config', 'user.email', self.git('config', 'user.email'), cwd=self.candidate)
        self.git('remote', 'set-url', 'origin', self.origin, cwd=self.candidate)
        self.git('remote', 'add', 'upstream', 'https://github.com/tashfeenahmed/freellmapi.git', cwd=self.candidate)
        for remote in ['origin', 'upstream']:
            self.merge_candidate_remote(remote)
        self.git('merge-base', '--is-ancestor', FEATURE_COMMIT, 'HEAD', cwd=self.candidate)
        self.git('ls-files', '--error-unmatch', 'scripts/local-update/updater.py',
                 'scripts/local-update/verify.mjs', 'FreeLLMAPI-一鍵更新.command', cwd=self.candidate)
        self.candidate_head = self.git('rev-parse', 'HEAD', cwd=self.candidate)
        self.say('③ 安裝依賴、建置與驗證排序及故障備援…')
        self.command([self.npm, 'ci', '--no-audit', '--no-fund'], cwd=self.candidate)
        self.command([self.npm, 'run', 'build'], cwd=self.candidate)
        self.command([sys.executable, '-B', 'scripts/local-update/updater_test.py'], cwd=self.candidate)
        self.command([self.node, '--test', 'scripts/local-update/git-safety.test.mjs'], cwd=self.candidate)
        self.command([self.npm, 'run', 'test', '-w', 'server', '--', *TESTS], cwd=self.candidate)
        test_db = self.run_dir / 'candidate-test.sqlite'
        shutil.copy2(self.run_dir / 'before.sqlite', test_db)
        self.helper_call(self.candidate, test_db, 'replay', self.run_dir / 'candidate-verification.json', self.baseline)
        self.git('diff', '--exit-code', cwd=self.candidate)
        self.helper_call(self.candidate, self.database, 'audit', self.run_dir / 'candidate-git-audit.json')

    def stop(self):
        if self.agent_loaded():
            self.command(['launchctl', 'bootout', self.agent_target])
            for _ in range(50):
                if not self.agent_loaded():
                    break
                time.sleep(.2)
            else:
                raise RuntimeError('背景服務仍在卸載中，停止切換')
        pid = self.listener()
        if not pid:
            return
        os.kill(pid, signal.SIGTERM)
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(.2)
        raise RuntimeError('服務未正常停止；未強制終止')

    def start(self):
        if self.agent_plist:
            # launchd may briefly reject bootstrap while a prior bootout drains,
            # or the matching job may already have completed loading.
            for attempt in range(3):
                if self.agent_loaded():
                    break
                try:
                    self.command(['launchctl', 'bootstrap', f'gui/{os.getuid()}', self.agent_plist])
                    break
                except RuntimeError:
                    if self.agent_loaded():
                        break
                    if attempt == 2:
                        raise
                    time.sleep(1)
            for _ in range(150):
                pid = self.listener()
                if pid:
                    self.new_pid = pid
                    return
                time.sleep(.2)
            raise RuntimeError('背景服務啟動逾時；請查看既有 LaunchAgent 紀錄')
        log = (self.run_dir / 'service.log').open('ab')
        (self.run_dir / 'service.log').chmod(0o600)
        process = subprocess.Popen([str(self.node), 'server/dist/index.js'], cwd=self.repo,
                                   env=self.env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   start_new_session=True)
        self.new_pid = process.pid
        log.close()
        for _ in range(150):
            if process.poll() is not None:
                raise RuntimeError('服務啟動後結束，請查看 service.log')
            if self.listener():
                return
            time.sleep(.2)
        raise RuntimeError('服務啟動逾時')

    def activate(self):
        self.say('④ 切換正式版本；服務將短暫停止…')
        self.check_clean()
        if self.git('rev-parse', 'HEAD') != self.old_head:
            raise RuntimeError('準備期間專案版本已變動；取消切換')
        self.stop()
        self.stopped = True
        backup_db(self.database, self.run_dir / 'pre-activation.sqlite')
        self.helper_call(self.repo, self.database, 'snapshot', self.run_dir / 'order-pre-activation.json')
        self.git('fetch', str(self.candidate), 'main')
        self.git('merge', '--ff-only', 'FETCH_HEAD')
        self.activated = True
        for relative in ASSETS:
            current, replacement = self.repo / relative, self.candidate / relative
            saved = self.run_dir / 'previous-assets' / relative
            if current.exists() or current.is_symlink():
                saved.parent.mkdir(parents=True, exist_ok=True)
                current.rename(saved)
                self.old_assets.append(relative)
            if replacement.exists() or replacement.is_symlink():
                current.parent.mkdir(parents=True, exist_ok=True)
                replacement.rename(current)
                self.new_assets.append(relative)
        self.start()
        self.say('⑤ 確認重啟、重套目錄後排序不變，並實測 auto…')
        self.helper_call(self.repo, self.database, 'live', self.run_dir / 'live-verification.json',
                         self.run_dir / 'order-pre-activation.json')
        self.check_clean()

    def rollback(self):
        self.say('驗收未通過，正在回復切換前版本…')
        self.stop()
        backup_db(self.database, self.run_dir / 'failed-version.sqlite')
        if self.activated:
            # --keep refuses to overwrite concurrent user edits.
            self.git('reset', '--keep', self.old_head)
            for relative in reversed(self.new_assets):
                current = self.repo / relative
                if current.is_symlink():
                    current.unlink()
                elif current.is_dir():
                    shutil.rmtree(current)
            for relative in self.old_assets:
                saved = self.run_dir / 'previous-assets' / relative
                if saved.exists() or saved.is_symlink():
                    saved.rename(self.repo / relative)
        for suffix in ['-wal', '-shm']:
            Path(str(self.database) + suffix).unlink(missing_ok=True)
        restored = self.database.with_suffix('.restore-tmp')
        shutil.copy2(self.run_dir / 'pre-activation.sqlite', restored)
        restored.chmod(0o600)
        restored.replace(self.database)
        self.start()
        self.say('已回復舊版；失敗版本的資料庫也保留在備份資料夾。')

    def publish(self):
        if not self.validated:
            raise RuntimeError('尚未完成本機驗收，不可推送')
        self.say('⑥ 驗收通過，檢查 Git 內容並同步到你的 GitHub 副本…')
        self.check_clean()
        if (self.git('remote', 'get-url', 'origin') != self.origin
                or self.git('remote', 'get-url', '--push', 'origin') != self.origin):
            raise RuntimeError('origin 推送目的地已變動，未推送')
        if self.git('rev-parse', 'HEAD') != self.candidate_head:
            raise RuntimeError('驗收後本機版本已變動，未推送')
        self.helper_call(self.repo, self.database, 'audit', self.run_dir / 'publish-git-audit.json')
        # Normal fast-forward push only. Concurrent remote edits are rejected;
        # the next run must merge and validate them before any new push.
        self.git('push', '--porcelain', 'origin', 'HEAD:refs/heads/main')
        remote = self.git('ls-remote', 'origin', 'refs/heads/main').split()[0]
        if remote != self.candidate_head:
            raise RuntimeError('GitHub 遠端已變動，請重新同步驗收')
        self.git('fetch', '--no-tags', 'origin', '+refs/heads/main:refs/remotes/origin/main')
        if self.git('rev-parse', 'origin/main') != self.candidate_head:
            raise RuntimeError('推送後遠端又有新提交，請重新同步驗收')
        return {'status': 'synced', 'commit': remote, 'remote': 'origin/main'}

    def execute(self):
        self.acquire()
        self.preflight()
        self.backup()
        self.auto_commit()
        self.prepare_candidate()
        self.activate()
        self.validated = True
        result = {'ok': True, 'auto_commit': getattr(self, 'auto_commit_id', None), 'before_commit': self.old_head, 'after_commit': self.candidate_head,
                  'backup_dir': str(self.run_dir), 'completed_at': datetime.datetime.now().astimezone().isoformat(),
                  'verification': json.loads((self.run_dir / 'live-verification.json').read_text()),
                  'launch_agent': self.agent_target, 'service_log_paths': self.agent_logs,
                  'sync': {'status': 'pending'}}
        atomic_json(self.run_dir / 'result.json', result)
        try:
            result['sync'] = self.publish()
        except Exception as error:
            result['sync'] = {'status': 'pending', 'error': str(error)}
            atomic_json(self.run_dir / 'result.json', result)
            raise RuntimeError('本機驗收通過；GitHub 待同步，已保留本機版本。請查看紀錄後重新執行') from error
        atomic_json(self.run_dir / 'result.json', result)
        # Keep rollback assets; only the disposable candidate is removed.
        shutil.rmtree(self.candidate)
        self.say(f'本機更新、驗收與 GitHub 雙向同步完成。\n備份與紀錄：{self.run_dir}')

    def close(self):
        if self.log:
            self.log.close()
        if self.locked:
            shutil.rmtree(self.lock, ignore_errors=True)



def find_node(explicit=None):
    if explicit:
        candidates = [explicit]
    elif os.environ.get('FREELLMAPI_NODE'):
        candidates = [Path(os.environ['FREELLMAPI_NODE'])]
    else:
        nvm = Path.home() / '.nvm/versions/node'
        def version(path):
            try:
                return tuple(int(p) for p in path.parent.parent.name.lstrip('v').split('.'))
            except ValueError:
                return ()
        candidates = [Path(shutil.which('node') or '/nonexistent/node')]
        candidates += sorted(nvm.glob('v*/bin/node'), key=version, reverse=True)
        candidates += [Path('/opt/homebrew/opt/node@24/bin/node'),
                       Path('/opt/homebrew/opt/node@22/bin/node')]
    for candidate in candidates:
        node = Path(candidate).expanduser().resolve()
        if not node.is_file() or not (node.parent / 'npm').exists():
            continue
        try:
            result = subprocess.run([str(node), '-p', 'process.versions.node.split(".")[0]'],
                                    capture_output=True, text=True, timeout=5)
            if result.returncode == 0 and 22 <= int(result.stdout.strip()) < 25:
                return node
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
    raise RuntimeError('找不到 Node 22～24 與 npm；可用 FREELLMAPI_NODE 指定已安裝的 node')


def main():
    parser = argparse.ArgumentParser(description='備份、合併原專案、保留固定排序並驗收 FreeLLMAPI')
    parser.add_argument('--repo', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--node', type=Path)
    args = parser.parse_args()
    try:
        node = find_node(args.node)
    except RuntimeError as error:
        print(f'更新停止：{error}', flush=True)
        return 1
    updater = Updater(args.repo, node)
    try:
        updater.execute()
        return 0
    except (Exception, KeyboardInterrupt) as error:
        updater.say(f'更新停止：{error}')
        if updater.stopped and not updater.validated:
            try:
                updater.rollback()
            except Exception as rollback_error:
                updater.say(f'自動回復未完成：{rollback_error}。請保留備份並人工處理。')
        if updater.run_dir and not updater.validated:
            atomic_json(updater.run_dir / 'result.json', {'ok': False, 'error': str(error),
                        'backup_dir': str(updater.run_dir), 'activation_started': updater.activated})
        if updater.run_dir:
            updater.say(f'備份與詳細紀錄：{updater.run_dir}')
        return 1
    finally:
        updater.close()


if __name__ == '__main__':
    sys.exit(main())
