import { beforeEach, describe, expect, it } from 'vitest';
import { getDb, initDb, setSetting } from '../../db/index.js';
import { applyCatalog, reapplyCachedCatalog, SETTING_PRESERVE_NONCHAT_ORDER } from '../../services/catalog-sync.js';

type Catalog = Parameters<typeof applyCatalog>[1];

function catalog(count = 1, priority = 0): Catalog {
  const indexes = Array.from({ length: count }, (_, i) => i);
  const common = (i: number) => ({ displayName: `Updated ${i}`, priority, enabled: true });
  return {
    version: '2099.01.01', generatedAt: '2099-01-01T00:00:00Z', tier: 'live', quirks: [],
    models: indexes.flatMap(i => ['image', 'audio'].map(modality => ({
      ...common(i), platform: modality === 'image' ? 'cloudflare' : 'ovh',
      modelId: `order-${modality}-${i}`, modality,
      intelligenceRank: priority, speedRank: 1, sizeLabel: '',
      limits: { rpm: null, rpd: null, tpm: null, tpd: null },
      monthlyTokenBudget: null, contextWindow: null,
    }))),
    embeddings: indexes.map(i => ({ ...common(i), family: 'order-family', platform: 'openrouter',
      modelId: `order-embed-${i}`, dimensions: 8, maxInputTokens: 1024, quotaLabel: 'updated cap' })),
    transcriptionModels: indexes.map(i => ({ ...common(i), platform: 'ovh', modelId: `order-stt-${i}`, maxBytes: 1000 })),
    videoModels: indexes.map(i => ({ ...common(i), platform: 'novai', modelId: `order-video-${i}` })),
    searchEngines: indexes.map(i => ({ ...common(i), platform: 'parallel', engineId: `order-search-${i}` })),
    decisionModels: indexes.map(i => ({ ...common(i), platform: 'halx', modelId: `order-decision-${i}` })),
    specialistTextModels: ['command-a-translate-08-2025', 'north-small-translate-09-2026'].slice(0, count)
      .map((modelId, i) => ({ ...common(i), platform: 'cohere', modelId, task: 'translation' })),
  };
}

function snapshot() {
  return ['media_models', 'embedding_models'].flatMap(table =>
    (getDb().prepare(`SELECT id, priority, enabled, display_name FROM ${table} ORDER BY id`).all() as
      { id: number; priority: number; enabled: number; display_name: string }[])
      .map(row => ({ table, ...row })));
}

function localOrder() {
  for (const table of ['media_models', 'embedding_models']) {
    getDb().prepare(`UPDATE ${table} SET priority = 500 + id, enabled = 0`).run();
  }
}

describe('catalog local non-chat order', () => {
  beforeEach(() => {
    process.env.ENCRYPTION_KEY = '0'.repeat(64);
    initDb(':memory:');
  });

  it('preserves existing order and local disables across every non-chat registry while refreshing metadata', () => {
    applyCatalog(getDb(), catalog());
    localOrder();
    getDb().prepare("UPDATE embedding_models SET quota_label = 'stale cap', display_name = 'stale name'").run();
    const order = () => snapshot().map(({ table, id, priority, enabled }) => ({ table, id, priority, enabled }));
    const before = order();
    setSetting(SETTING_PRESERVE_NONCHAT_ORDER, '1');
    applyCatalog(getDb(), catalog(1, -100));
    expect(order()).toEqual(before);
    expect(getDb().prepare("SELECT display_name FROM embedding_models WHERE family = 'order-family'").get())
      .toEqual({ display_name: 'Updated 0' });
    expect(getDb().prepare("SELECT quota_label FROM embedding_models WHERE family = 'order-family'").get())
      .toEqual({ quota_label: 'updated cap' });
    // Upstream disables still win even when ordering is locked.
    getDb().prepare("UPDATE media_models SET enabled = 1 WHERE modality = 'image'").run();
    const disabled = catalog();
    disabled.models[0].enabled = false;
    applyCatalog(getDb(), disabled);
    expect(getDb().prepare("SELECT enabled FROM media_models WHERE modality = 'image'").get()).toEqual({ enabled: 0 });
  });

  it('appends new entries after their modality/family, and repeated sync does not move them', () => {
    applyCatalog(getDb(), catalog());
    localOrder();
    const old = snapshot();
    setSetting(SETTING_PRESERVE_NONCHAT_ORDER, '1');
    applyCatalog(getDb(), catalog(2, -100));
    for (const row of old) {
      expect(getDb().prepare(`SELECT priority FROM ${row.table} WHERE id = ?`).get(row.id))
        .toEqual({ priority: row.priority });
    }
    const groups = getDb().prepare('SELECT modality, MIN(priority) AS low, MAX(priority) AS high, COUNT(*) AS n FROM media_models GROUP BY modality').all() as
      { modality: string; low: number; high: number; n: number }[];
    expect(groups).toHaveLength(7);
    for (const group of groups) { expect(group.n).toBe(2); expect(group.high).toBe(group.low + 1); }
    const embeddings = getDb().prepare("SELECT priority FROM embedding_models WHERE family = 'order-family' ORDER BY priority").all() as { priority: number }[];
    expect(embeddings).toHaveLength(2);
    expect(embeddings[1].priority).toBe(embeddings[0].priority + 1);
    const after = snapshot();
    applyCatalog(getDb(), catalog(2, -200));
    expect(snapshot()).toEqual(after);
  });

  it('retains catalog ordering when the local setting is not enabled', () => {
    applyCatalog(getDb(), catalog());
    localOrder();
    applyCatalog(getDb(), catalog(1, 42));
    expect(getDb().prepare("SELECT DISTINCT priority FROM media_models WHERE modality != 'translation'").all())
      .toEqual([{ priority: 42 }]);
    expect(getDb().prepare("SELECT priority FROM embedding_models WHERE family = 'order-family'").get())
      .toEqual({ priority: 42 });
  });

  it('also preserves local order during the cached catalog replay used at boot', () => {
    const document = catalog();
    applyCatalog(getDb(), document);
    localOrder();
    setSetting(SETTING_PRESERVE_NONCHAT_ORDER, '1');
    setSetting('catalog_applied_json', JSON.stringify(document));
    setSetting('catalog_applied_version', document.version);
    setSetting('catalog_applied_tier', document.tier);
    const before = snapshot();
    expect(reapplyCachedCatalog().reapplied).toBe(true);
    expect(snapshot()).toEqual(before);
  });
});
