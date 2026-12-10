import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const {
  cleanClassiText,
  extractLoiLoMainArea,
  parseLoiLoActiveBoxes,
  isRecentTimelineEntry,
  formatSchoolRawText,
  buildProxyConfig,
  buildLaunchOptions,
} = require('../fetch_school.js');

test('cleanClassiText strips footer and copyright boilerplate', () => {
  const raw = '校内グループ\n重要連絡\n\n\n\nヘルプページ\n利用に関する注意事項\n© Benesse Corporation';
  assert.equal(cleanClassiText(raw), '校内グループ\n重要連絡');
});

test('extractLoiLoMainArea strips sidebar and tutorial footer', () => {
  const raw =
    'ノートを検索する\n資料箱\n1年2組\n提出箱\nタイムライン\nテスト生徒\n募集中\nL22WORKBOOk\n明日 22:00\n1.\n動画をみてマネしよう\n2.\n授業に参加する';
  assert.equal(extractLoiLoMainArea(raw), '募集中\nL22WORKBOOk\n明日 22:00');
});

test('parseLoiLoActiveBoxes parses multiple active boxes and stops at historical deadlines', () => {
  const sub = [
    '募集中',
    '関係詞確認。',
    '今日 22:00',
    'L22WORKBOOk',
    '明日 22:00',
    '60',
    '12月13日(日) 22:00',
    '2026年12月6日(日) 締切',
    'L22 Exercises',
  ].join('\n');
  assert.deepEqual(parseLoiLoActiveBoxes(sub), [
    { title: '関係詞確認。', deadline_text: '今日 22:00' },
    { title: 'L22WORKBOOk', deadline_text: '明日 22:00' },
    { title: '60', deadline_text: '12月13日(日) 22:00' },
  ]);

  assert.deepEqual(
    parseLoiLoActiveBoxes('募集中\n募集中の提出箱はありません\n2026年11月15日(日) 締切\n旧課題'),
    []
  );
});

test('isRecentTimelineEntry handles recent dates, old dates, and Dec/Jan year rollover', () => {
  const dec8 = new Date('2026-12-08T06:00:00+09:00');
  assert.equal(isRecentTimelineEntry('12月7日(月) 16:55', dec8, 10), true);
  assert.equal(isRecentTimelineEntry('10月13日(火) 13:57', dec8, 10), false);

  const jan2 = new Date('2027-01-02T06:00:00+09:00');
  assert.equal(isRecentTimelineEntry('12月28日(月) 10:00', jan2, 10), true);
});

test('formatSchoolRawText includes required metadata and active submissions', () => {
  const text = formatSchoolRawText({
    scraped_at: '2026-12-09T22:00:00+09:00',
    run_date: '2026-12-09',
    content_hash: 'abc123',
    classi: {
      status: 'ok',
      detail: '巡回完了',
      final_url: 'https://platform.classi.jp/',
      sections: {
        home: {
          url: 'https://platform.classi.jp/',
          text: '本日の予定',
        },
        group2_feed: {
          url: 'https://platform.classi.jp/group2/',
          groups: [{ text: '1年2組', href: 'https://platform.classi.jp/group2/12345' }],
          text: '連絡本文',
        },
      },
    },
    loilo: {
      status: 'ok',
      detail: '1科目巡回',
      final_url: 'https://loilonote.app/_/',
      visited_courses: ['英語'],
      active_submissions: [
        {
          course: '英語',
          title: 'プリント提出',
          deadline_text: '明日 22:00',
          submitted: false,
          external_id: '100-sub-200',
          url: 'https://loilonote.app/_/100/submissions/200',
        },
      ],
      recent_timeline: [],
    },
  });
  assert.match(text, /external_id: 100-sub-200/);
  assert.match(text, /https:\/\/platform\.classi\.jp\/group2\/12345/);
  assert.match(text, /本日の予定/);
  assert.match(text, /連絡本文/);
});

test('buildProxyConfig returns undefined when proxy env vars are absent', () => {
  assert.equal(buildProxyConfig({}), undefined);
  assert.equal(buildProxyConfig({ HTTPS_PROXY: '   ', http_proxy: '' }), undefined);
  assert.deepEqual(buildLaunchOptions({}, true), { headless: true });
});

test('buildProxyConfig parses unauthenticated proxy URL and omits auth fields', () => {
  const cfg = buildProxyConfig({
    http_proxy: 'http://proxy.internal:3128/',
  });
  assert.deepEqual(cfg, {
    server: 'http://proxy.internal:3128',
  });
  assert.equal('username' in cfg, false);
  assert.equal('password' in cfg, false);
  assert.equal('bypass' in cfg, false);
});

test('buildProxyConfig parses authenticated HTTPS_PROXY, decodes credentials, and normalizes NO_PROXY', () => {
  const cfg = buildProxyConfig({
    HTTPS_PROXY: 'http://user%40corp:p%40ss%3A123%2F@proxy.example.com:8080',
    HTTP_PROXY: 'http://fallback.example.com:8080',
    no_proxy: ' localhost, 127.0.0.1 , .internal ',
  });
  assert.deepEqual(cfg, {
    server: 'http://proxy.example.com:8080',
    username: 'user@corp',
    password: 'p@ss:123/',
    bypass: 'localhost,127.0.0.1,.internal',
  });

  const opts = buildLaunchOptions(
    {
      https_proxy: 'socks5://alice:secret@10.0.0.2:1080',
      NO_PROXY: 'localhost,.local',
    },
    false
  );
  assert.deepEqual(opts, {
    headless: false,
    proxy: {
      server: 'socks5://10.0.0.2:1080',
      username: 'alice',
      password: 'secret',
      bypass: 'localhost,.local',
    },
  });
});

test('buildProxyConfig handles scheme-less proxy host and falls back safely on invalid URL', () => {
  assert.deepEqual(buildProxyConfig({ HTTP_PROXY: 'proxy.local:8888' }), {
    server: 'http://proxy.local:8888',
  });

  // Invalid HTTPS_PROXY is safely skipped and falls back to valid HTTP_PROXY or undefined
  assert.deepEqual(
    buildProxyConfig({
      HTTPS_PROXY: 'http://[::1',
      HTTP_PROXY: 'http://backup.local:3128',
    }),
    { server: 'http://backup.local:3128' }
  );
  assert.deepEqual(buildProxyConfig({ HTTPS_PROXY: 'socks5h://10.0.0.2:1080' }), {
    server: 'socks5://10.0.0.2:1080',
  });
  assert.equal(buildProxyConfig({ HTTPS_PROXY: 'ftp://proxy.local:21' }), undefined);
  assert.equal(buildProxyConfig({ HTTPS_PROXY: 'http://bad host name' }), undefined);
  assert.deepEqual(
    buildProxyConfig({
      HTTPS_PROXY: 'http://proxy.local:3128',
      NO_PROXY: '   ',
      no_proxy: 'localhost, .internal',
    }),
    {
      server: 'http://proxy.local:3128',
      bypass: 'localhost,.internal',
    }
  );
});
