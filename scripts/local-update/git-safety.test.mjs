import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { sensitivePath, auditGit } from './git-safety.mjs';
function repo(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'freellmapi-git-audit-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const git = (...args) => execFileSync('git', args, { cwd: dir, stdio: ['ignore', 'pipe', 'pipe'] }).toString().trim();
  git('init', '-b', 'main'); git('config', 'user.name', 'Test'); git('config', 'user.email', 'test@example.invalid');
  fs.writeFileSync(path.join(dir, 'README.md'), 'source'); git('add', '.'); git('commit', '-m', 'base');
  git('update-ref', 'refs/remotes/origin/main', git('rev-parse', 'HEAD'));
  return { dir, git, commit: () => { git('add', '-A'); git('commit', '-m', 'change'); } };
}
test('allows environment templates and public certificate fixture; blocks runtime and backup paths', () => {
  for (const file of ['.env.example', 'nested/.env.template', 'fixture/cert.pem', 'server/src/services/backups.ts']) assert.equal(sensitivePath(file), false);
  for (const file of ['.env', 'server/.env.local', '.encryption-key', 'database.sqlite', 'database.db-wal', 'server/data/log', 'backup/config', '.FreeLLMAPI-updates/file']) assert.equal(sensitivePath(file), true);
});
test('clean source-only commit is allowed', t => {
  const r = repo(t); fs.writeFileSync(path.join(r.dir, 'code.js'), 'export const version = 2;'); r.commit();
  const result = auditGit(r.dir); assert.equal(result.ok, true); assert.equal(result.commits, 1);
});
test('a sensitive file deleted later is still rejected from outgoing history', t => {
  const r = repo(t); fs.writeFileSync(path.join(r.dir, '.env'), 'SECRET=example'); r.commit();
  fs.unlinkSync(path.join(r.dir, '.env')); r.commit();
  assert.throws(() => auditGit(r.dir), /敏感檔案/);
});
test('a real local secret pasted into ordinary source is rejected without printing it', t => {
  const r = repo(t), secret = 'local-secret-for-audit-fixture-only';
  fs.writeFileSync(path.join(r.dir, 'code.js'), `const token = '${secret}';`); r.commit();
  assert.throws(() => auditGit(r.dir, [secret]), e => /已停止推送/.test(e.message) && !e.message.includes(secret));
});
test('database binary is rejected even with a harmless extension', t => {
  const r = repo(t); fs.writeFileSync(path.join(r.dir, 'blob.bin'), Buffer.from('SQLite format 3\0fixture')); r.commit();
  assert.throws(() => auditGit(r.dir), /資料庫/);
});
test('private key content is rejected', t => {
  const r = repo(t); fs.writeFileSync(path.join(r.dir, 'blob.txt'), '-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----'); r.commit();
  assert.throws(() => auditGit(r.dir), /私鑰/);
});
