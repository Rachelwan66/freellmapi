import { execFileSync } from 'node:child_process';

export function sensitivePath(path) {
  const parts = path.toLowerCase().split('/');
  const name = parts.at(-1);
  const envTemplate = /^\.env\.(example|sample|template)$/.test(name);
  return (!envTemplate && (name === '.env' || name.startsWith('.env.')))
    || name === '.encryption-key'
    || /\.(db|sqlite|sqlite3)(-wal|-shm)?$/.test(name)
    || (parts[0] === 'server' && parts[1] === 'data')
    || parts[0] === 'data' || parts.some(p => ['.freellmapi-updates', 'backups', 'backup'].includes(p));
}

function checkBlob(bytes, known) {
  if (known.some(secret => bytes.includes(secret))
      || bytes.includes(Buffer.from('SQLite format 3\0'))
      || /^-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----\r?\n/m.test(bytes.toString('utf8'))) {
    throw new Error('Git 內容含金鑰、私鑰或資料庫，已停止');
  }
}

export function auditIndex(repo, secrets = []) {
  const git = args => execFileSync('git', args, { cwd: repo, maxBuffer: 256 * 1024 * 1024 });
  const changed = new Set(git(['diff', '--cached', '--name-only', '-z']).toString().split('\0'));
  const known = [...new Set(secrets.filter(s => typeof s === 'string' && s.length >= 16))].map(s => Buffer.from(s));
  let blobs = 0;
  for (const item of git(['ls-files', '--stage', '-z']).toString().split('\0').filter(Boolean)) {
    const split = item.indexOf('\t'), file = item.slice(split + 1);
    const [mode, id, stage] = item.slice(0, split).split(' ');
    if (sensitivePath(file)) throw new Error(`待提交內容有敏感檔案，未提交：${file}`);
    if (stage !== '0') throw new Error('尚有合併衝突，未提交');
    if (!changed.has(file)) continue;
    if (mode === '160000') throw new Error('子模組變更需另外處理，未提交');
    checkBlob(git(['cat-file', 'blob', id]), known); blobs++;
  }
  return { ok: true, blobs };
}

export function auditGit(repo, secrets = []) {
  const git = args => execFileSync('git', args, { cwd: repo, maxBuffer: 256 * 1024 * 1024 });
  const paths = new Set(git(['ls-files', '-z']).toString().split('\0').filter(Boolean));
  const commits = git(['rev-list', 'origin/main..HEAD']).toString().trim().split('\n').filter(Boolean);
  for (const commit of commits) {
    for (const path of git(['diff-tree', '-m', '--root', '--no-commit-id', '--name-only', '--diff-filter=AM', '-r', '-z', commit]).toString().split('\0').filter(Boolean)) paths.add(path);
  }
  for (const path of paths) if (sensitivePath(path)) throw new Error(`Git 含有本機敏感檔案，未推送：${path}`);
  const known = [...new Set(secrets.filter(s => typeof s === 'string' && s.length >= 16))].map(s => Buffer.from(s));
  const objects = git(['rev-list', '--objects', '--no-object-names', 'origin/main..HEAD']).toString().trim().split('\n').filter(Boolean);
  let blobs = 0;
  for (const id of objects) {
    if (git(['cat-file', '-t', id]).toString().trim() !== 'blob') continue;
    const bytes = git(['cat-file', 'blob', id]);
    if (known.some(secret => bytes.includes(secret))
        || bytes.includes(Buffer.from('SQLite format 3\0'))
        || /^-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----\r?\n/m.test(bytes.toString('utf8'))) {
      throw new Error('待推送的 Git 歷史含金鑰、私鑰或資料庫內容，已停止推送');
    }
    blobs++;
  }
  return { ok: true, commits: commits.length, blobs };
}
