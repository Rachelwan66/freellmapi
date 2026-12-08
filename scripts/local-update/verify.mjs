import fs from 'node:fs';
import assert from 'node:assert/strict';
import { auditGit, auditIndex } from './git-safety.mjs';
import { pathToFileURL } from 'node:url';
const args = Object.fromEntries(process.argv.slice(2).reduce((out, value, i, all) => {
  if (value.startsWith('--')) out.push([value.slice(2), all[i + 1]]); return out;
}, []));
process.env.FREEAPI_ENV_PATH = args.env;
process.env.FREEAPI_DB_PATH = args.db;
const mod = name => import(pathToFileURL(`${args.repo}/server/dist/${name}.js`).href);
await mod('env');
(await mod('lib/log-redaction')).installLogRedaction();
const dbModule = await mod('db/index');
const db = ['snapshot', 'audit', 'audit-index'].includes(args.mode) ? dbModule.connectDb(args.db) : dbModule.initDb(args.db);
function snapshot() {
  const result = {};
  for (const table of ['media_models', 'embedding_models']) {
    result[table] = db.prepare(`SELECT platform, model_id, priority, enabled, ${table === 'media_models' ? 'modality' : 'family'} AS category FROM ${table} ORDER BY id`).all();
  }
  result.profile_models = db.prepare(`SELECT p.profile_id, m.platform, m.model_id, p.priority, p.enabled FROM profile_models p JOIN models m ON m.id=p.model_db_id ORDER BY p.profile_id,p.priority,m.id`).all();
  result.setting = dbModule.getSetting('catalog_preserve_nonchat_order');
  return result;
}
const key = (table, r) => `${table === 'profile_models' ? r.profile_id : ''}|${r.platform}|${r.model_id}`;
function verify(before, after) {
  assert.equal(after.setting, '1', '固定排序設定未啟用');
  const counts = {};
  for (const table of ['media_models', 'embedding_models', 'profile_models']) {
    const old = new Map(before[table].map(r => [key(table, r), r]));
    let matched = 0, removed = 0;
    const current = new Map(after[table].map(r => [key(table, r), r]));
    for (const [id, row] of old) {
      const next = current.get(id);
      if (!next) { removed++; continue; }
      assert.equal(next.priority, row.priority, `同步改變排序：${id}`);
      if (!row.enabled) assert.equal(next.enabled, 0, `停用項目被重新啟用：${id}`);
      matched++;
    }
    if (table !== 'profile_models') {
      for (const row of after[table]) {
        if (old.has(key(table, row))) continue;
        const prior = before[table].filter(r => r.category === row.category);
        if (prior.length) assert.ok(row.priority > Math.max(...prior.map(r => r.priority)), `新模型沒有追加到尾端：${row.model_id}`);
      }
    }
    counts[table] = { preserved: matched, removed_by_catalog: removed, current: after[table].length };
  }
  return counts;
}
let report;
if (['audit', 'audit-index'].includes(args.mode)) {
  const { initEncryptionKey, decrypt } = await mod('lib/crypto');
  initEncryptionKey(db);
  const secrets = Object.entries(process.env).filter(([key]) => /KEY|TOKEN|SECRET|PASSWORD/i.test(key)).map(([, value]) => value);
  secrets.push(dbModule.getUnifiedApiKey());
  for (const row of db.prepare('SELECT encrypted_key,iv,auth_tag,proxy_encrypted,proxy_iv,proxy_auth_tag FROM api_keys').all()) {
    if (row.encrypted_key) secrets.push(decrypt(row.encrypted_key, row.iv, row.auth_tag));
    if (row.proxy_encrypted) secrets.push(decrypt(row.proxy_encrypted, row.proxy_iv, row.proxy_auth_tag));
  }
  report = args.mode === 'audit-index' ? auditIndex(args.repo, secrets) : auditGit(args.repo, secrets);
} else if (args.mode === 'snapshot') {
  report = snapshot();
} else {
  const baseline = JSON.parse(fs.readFileSync(args.baseline, 'utf8'));
  const countsBeforeReplay = verify(baseline, snapshot());
  const replay = (await mod('services/catalog-sync')).reapplyCachedCatalog();
  assert.equal(replay.reapplied, true, '無法重套已驗證目錄，停止更新');
  const counts = verify(baseline, snapshot());
  assert.equal(db.prepare('PRAGMA integrity_check').get().integrity_check, 'ok');
  report = { ok: true, countsBeforeReplay, counts, replay };
  if (args.mode === 'live') {
    const base = `http://127.0.0.1:${args.port}`;
    for (const endpoint of ['/livez', '/readyz']) {
      const response = await fetch(base + endpoint, { signal: AbortSignal.timeout(15000) });
      assert.equal(response.status, 200, `健康檢查失敗：${endpoint}`);
      const body = await response.json();
      assert.notEqual(body.stored_keys_decryptable, false, '金鑰無法解密');
    }
    const response = await fetch(base + '/v1/chat/completions', {
      method: 'POST', signal: AbortSignal.timeout(100000),
      headers: { Authorization: `Bearer ${dbModule.getUnifiedApiKey()}`, 'Content-Type': 'application/json', 'X-FreeLLM-Cache': 'off' },
      body: JSON.stringify({ model: 'auto', messages: [{ role: 'user', content: 'Reply with only OK.' }], max_tokens: 256, stream: false }),
    });
    if (response.status !== 200) throw new Error(`auto 驗收失敗（HTTP ${response.status}）；未重試`);
    const body = await response.json();
    const message = body.choices?.[0]?.message;
    assert.ok(message?.content?.trim() || message?.reasoning_content || message?.tool_calls?.length, 'auto 沒有回傳有效內容');
    report.auto = { status: response.status, model: body.model, routed_via: response.headers.get('X-Routed-Via'), output_present: true };
  }
}
fs.writeFileSync(args.report, JSON.stringify(report, null, 2), { mode: 0o600 });
console.log(args.mode === 'snapshot' ? '已保存排序基準' : ['audit', 'audit-index'].includes(args.mode) ? 'Git 內容檢查通過' : '排序、資料庫及指定驗收通過');
db.close();
