import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const {
  SELECTORS,
  cleanClassiText,
  extractLoiLoMainArea,
  parseLoiLoActiveBoxes,
  isRecentTimelineEntry,
  cleanOcrText,
  loadOcrCache,
  saveOcrCache,
  ocrImageBufferWithCache,
  formatSchoolRawText,
  waitForPageCondition,
  navigateSettled,
  buildProxyConfig,
  buildLaunchOptions,
  sanitizeBrowserEnv,
  shouldIgnoreHttpsErrors,
  startLocalProxyRelay,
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

test('buildProxyConfig supports ALL_PROXY fallback and single-sided credentials', () => {
  assert.deepEqual(buildProxyConfig({ ALL_PROXY: 'http://:onlypass@proxy.local:8080' }), {
    server: 'http://proxy.local:8080',
    username: '',
    password: 'onlypass',
  });
  assert.deepEqual(buildProxyConfig({ all_proxy: 'http://onlyuser@proxy.local:8080' }), {
    server: 'http://proxy.local:8080',
    username: 'onlyuser',
    password: '',
  });
  assert.deepEqual(
    buildProxyConfig({
      HTTP_PROXY: 'http://preferred.local:3128',
      ALL_PROXY: 'http://fallback.local:8080',
    }),
    {
      server: 'http://preferred.local:3128',
    }
  );
});

test('sanitizeBrowserEnv removes proxy variables while keeping unrelated env vars', () => {
  const sanitized = sanitizeBrowserEnv({
    HTTPS_PROXY: 'http://u:p@proxy.local:8080',
    https_proxy: 'http://u:p@proxy.local:8080',
    HTTP_PROXY: 'http://proxy.local:8080',
    http_proxy: 'http://proxy.local:8080',
    ALL_PROXY: 'socks5://proxy.local:1080',
    all_proxy: 'socks5://proxy.local:1080',
    NO_PROXY: 'localhost',
    no_proxy: '.internal',
    PATH: '/usr/bin',
    TZ: 'Asia/Tokyo',
  });
  for (const key of [
    'HTTPS_PROXY',
    'https_proxy',
    'HTTP_PROXY',
    'http_proxy',
    'ALL_PROXY',
    'all_proxy',
    'NO_PROXY',
    'no_proxy',
  ]) {
    assert.equal(key in sanitized, false);
  }
  assert.equal(sanitized.PATH, '/usr/bin');
  assert.equal(sanitized.TZ, 'Asia/Tokyo');
});

test('startLocalProxyRelay sends preemptive Proxy-Authorization on CONNECT and tunnels data', async () => {
  let receivedAuth = '';
  let receivedTarget = '';
  const mockUpstream = http.createServer();
  mockUpstream.on('connect', (req, clientSocket) => {
    receivedTarget = req.url;
    receivedAuth = req.headers['proxy-authorization'] || '';
    clientSocket.write('HTTP/1.1 200 Connection Established\r\n\r\n');
    clientSocket.once('data', (d) => {
      clientSocket.end(`echo:${d.toString()}`);
    });
  });
  await new Promise((r) => mockUpstream.listen(0, '127.0.0.1', r));
  const upstreamPort = mockUpstream.address().port;

  const relay = await startLocalProxyRelay({
    server: `http://127.0.0.1:${upstreamPort}`,
    username: 'alice',
    password: 'secret',
  });

  try {
    const relayUrl = new URL(relay.serverUrl);
    const reply = await new Promise((resolve, reject) => {
      const sock = net.connect({ host: relayUrl.hostname, port: Number(relayUrl.port) }, () => {
        sock.write(
          'CONNECT platform.classi.jp:443 HTTP/1.1\r\nHost: platform.classi.jp:443\r\n\r\n'
        );
      });
      let raw = '';
      sock.on('data', (chunk) => {
        raw += chunk.toString();
        if (raw.includes('\r\n\r\n') && !raw.includes('echo:')) {
          sock.write('ping');
        }
      });
      sock.on('end', () => resolve(raw));
      sock.on('error', reject);
    });

    const expected = `Basic ${Buffer.from('alice:secret').toString('base64')}`;
    assert.equal(receivedTarget, 'platform.classi.jp:443');
    assert.equal(receivedAuth, expected);
    assert.match(reply, /HTTP\/1\.1 200 Connection Established/);
    assert.match(reply, /echo:ping/);
  } finally {
    await relay.close();
    await new Promise((r) => mockUpstream.close(r));
  }
});

test('startLocalProxyRelay logs upstream 403/407/502 status codes without leaking credentials', async () => {
  const secretUser = 'super_secret_user';
  const secretPass = 'super_secret_pass_98765';
  const expectedToken = Buffer.from(`${secretUser}:${secretPass}`).toString('base64');

  for (const { code, text, authHeader } of [
    { code: 403, text: 'Forbidden', authHeader: '' },
    { code: 407, text: 'Proxy Authentication Required', authHeader: 'Basic realm="corp"' },
    { code: 502, text: 'Bad Gateway', authHeader: '' },
  ]) {
    const mockUpstream = http.createServer();
    mockUpstream.on('connect', (_req, clientSocket) => {
      const headers = [`HTTP/1.1 ${code} ${text}`];
      if (authHeader) headers.push(`Proxy-Authenticate: ${authHeader}`);
      clientSocket.end(`${headers.join('\r\n')}\r\n\r\n`);
    });
    await new Promise((r) => mockUpstream.listen(0, '127.0.0.1', r));
    const upstreamPort = mockUpstream.address().port;

    const relay = await startLocalProxyRelay({
      server: `http://127.0.0.1:${upstreamPort}`,
      username: secretUser,
      password: secretPass,
    });

    const logged = [];
    const origError = console.error;
    console.error = (...args) => logged.push(args.join(' '));

    try {
      const relayUrl = new URL(relay.serverUrl);
      const reply = await new Promise((resolve, reject) => {
        const sock = net.connect({ host: relayUrl.hostname, port: Number(relayUrl.port) }, () => {
          sock.write(
            'CONNECT platform.classi.jp:443 HTTP/1.1\r\nHost: platform.classi.jp:443\r\n\r\n'
          );
        });
        let raw = '';
        sock.on('data', (chunk) => {
          raw += chunk.toString();
        });
        sock.on('end', () => resolve(raw));
        sock.on('error', reject);
      });

      assert.match(reply, new RegExp(`HTTP/1\\.1 ${code}`));
      const combinedLog = logged.join('\n');
      assert.match(combinedLog, new RegExp(`HTTP ${code}`));
      assert.equal(combinedLog.includes(secretUser), false);
      assert.equal(combinedLog.includes(secretPass), false);
      assert.equal(combinedLog.includes(expectedToken), false);
      if (code === 407) {
        assert.match(combinedLog, /auth-scheme=Basic/);
      }
    } finally {
      console.error = origError;
      await relay.close();
      await new Promise((r) => mockUpstream.close(r));
    }
  }
});

test('startLocalProxyRelay forwards plain HTTP requests with Proxy-Authorization', async () => {
  let receivedAuth = '';
  const mockUpstream = http.createServer((req, res) => {
    receivedAuth = req.headers['proxy-authorization'] || '';
    res.writeHead(200, { 'content-type': 'text/plain' });
    res.end('ok-via-proxy');
  });
  await new Promise((r) => mockUpstream.listen(0, '127.0.0.1', r));
  const upstreamPort = mockUpstream.address().port;

  const relay = await startLocalProxyRelay({
    server: `http://127.0.0.1:${upstreamPort}`,
    username: '',
    password: 'token-only',
  });

  try {
    const relayUrl = new URL(relay.serverUrl);
    const body = await new Promise((resolve, reject) => {
      const req = http.request(
        {
          host: relayUrl.hostname,
          port: Number(relayUrl.port),
          method: 'GET',
          path: 'http://example.com/health',
          headers: { host: 'example.com' },
        },
        (res) => {
          let data = '';
          res.on('data', (c) => {
            data += c.toString();
          });
          res.on('end', () => resolve(data));
        }
      );
      req.on('error', reject);
      req.end();
    });

    assert.equal(body, 'ok-via-proxy');
    assert.equal(
      receivedAuth,
      `Basic ${Buffer.from(':token-only').toString('base64')}`
    );
  } finally {
    await relay.close();
    await new Promise((r) => mockUpstream.close(r));
  }
});

test('shouldIgnoreHttpsErrors enables only for proxy + custom CA or explicit override', () => {
  assert.equal(shouldIgnoreHttpsErrors({}), false);
  assert.equal(
    shouldIgnoreHttpsErrors({ HTTPS_PROXY: 'http://proxy.local:3128' }),
    false
  );
  assert.equal(
    shouldIgnoreHttpsErrors({ SSL_CERT_FILE: '/etc/ssl/custom-ca.pem' }),
    false
  );
  assert.equal(
    shouldIgnoreHttpsErrors({
      HTTPS_PROXY: 'http://proxy.local:3128',
      NODE_EXTRA_CA_CERTS: '/run/egress-tls/ca-bundle.pem',
    }),
    true
  );
  assert.equal(
    shouldIgnoreHttpsErrors({
      ALL_PROXY: 'http://proxy.local:3128',
      SSL_CERT_FILE: '/run/egress-tls/ca-bundle.pem',
    }),
    true
  );
  assert.equal(
    shouldIgnoreHttpsErrors({
      HTTPS_PROXY: 'http://proxy.local:3128',
      SSL_CERT_FILE: '/run/egress-tls/ca-bundle.pem',
      IGNORE_HTTPS_ERRORS: 'false',
    }),
    false
  );
  assert.equal(
    shouldIgnoreHttpsErrors({ IGNORE_HTTPS_ERRORS: 'true' }),
    true
  );
});

test('navigateSettled commits navigation and tolerates slow domcontentloaded/load', async () => {
  const calls = [];
  const fakePage = {
    async goto(url, opts) {
      calls.push({ fn: 'goto', url, opts });
    },
    async waitForLoadState(state, opts) {
      calls.push({ fn: 'waitForLoadState', state, opts });
      throw new Error(`Timeout waiting for ${state}`);
    },
  };

  await navigateSettled(fakePage, 'https://platform.classi.jp/', 0, 0);
  assert.equal(calls[0].fn, 'goto');
  assert.equal(calls[0].opts.waitUntil, 'commit');
  assert.equal(calls[1].fn, 'waitForLoadState');
  assert.equal(calls[1].state, 'domcontentloaded');
  assert.equal(calls[2].fn, 'waitForLoadState');
  assert.equal(calls[2].state, 'load');
});

test('navigateSettled retries once on transient goto timeout', async () => {
  let gotoAttempts = 0;
  const fakePage = {
    async goto(_url, _opts) {
      gotoAttempts += 1;
      if (gotoAttempts === 1) {
        throw new Error('page.goto: Timeout 30000ms exceeded.');
      }
    },
    async waitForLoadState() {},
  };

  await navigateSettled(fakePage, 'https://loilonote.app/_/', 0, 0);
  assert.equal(gotoAttempts, 2);
});

test('SELECTORS.LOILO.USER_ID_INPUT does not match bare input[type="text"] (avoids overwriting school_code)', () => {
  const parts = SELECTORS.LOILO.USER_ID_INPUT.split(',').map((s) => s.trim());
  assert.equal(parts.includes('input[type="text"]'), false);
  assert.equal(parts.includes('input[name="user"]'), true);
  assert.match(SELECTORS.LOILO.SCHOOL_ID_INPUT, /input\[name="school_code"\]/);
  assert.match(SELECTORS.LOILO.USER_ID_FALLBACK_INPUT, /:not\(\[name\*="school"/);
});

test('waitForPageCondition retries across transient navigation context destruction', async () => {
  let calls = 0;
  const result = await waitForPageCondition(
    async () => {
      calls += 1;
      if (calls <= 2) {
        throw new Error(
          'page.evaluate: Execution context was destroyed, most likely because of a navigation'
        );
      }
      return { ready: true };
    },
    3000,
    10
  );
  assert.deepEqual(result, { ready: true });
  assert.equal(calls, 3);
});

test('cleanOcrText collapses CJK spaces, strips noise, and truncates safely', () => {
  assert.equal(
    cleanOcrText('提 出 期 限 : 12 月 15 日 (火)\n\n!\n数 学 ワ ー ク p.10-12'),
    '提出期限 : 12 月 15 日 (火) / 数学ワーク p.10-12'
  );
  assert.equal(cleanOcrText('   \n ! . \n  '), '');
  assert.equal(cleanOcrText('あいうえおかきくけこ', 5), 'あいうえお');
});

test('ocrImageBufferWithCache caches by SHA-256, enforces limits, and survives OCR errors', async () => {
  const cache = {};
  const stats = { processed: 0, cache_hits: 0, failed: 0, skipped_limit: 0, skipped_size: 0 };
  let recognizeCalls = 0;
  const recognizeFn = async (buf) => {
    recognizeCalls += 1;
    if (buf.toString() === 'broken-img') {
      throw new Error('decode failed');
    }
    return `提 出 物 ${buf.toString()}`;
  };

  // First call: cache miss -> runs OCR
  const img1 = Buffer.from('img-one');
  const r1 = await ocrImageBufferWithCache({
    buffer: img1,
    cache,
    stats,
    maxImages: 2,
    maxBytes: 1024,
    recognizeFn,
  });
  assert.equal(r1.text, '提出物 img-one');
  assert.equal(r1.cacheMutated, true);
  assert.equal(recognizeCalls, 1);

  // Same image bytes: cache hit -> does NOT call recognizeFn again
  const r1Again = await ocrImageBufferWithCache({
    buffer: Buffer.from('img-one'),
    cache,
    stats,
    maxImages: 2,
    maxBytes: 1024,
    recognizeFn,
  });
  assert.equal(r1Again.text, '提出物 img-one');
  assert.equal(r1Again.cacheMutated, false);
  assert.equal(recognizeCalls, 1);
  assert.equal(stats.cache_hits, 1);

  // Oversized image: skipped without OCR
  const rBig = await ocrImageBufferWithCache({
    buffer: Buffer.alloc(2048, 1),
    cache,
    stats,
    maxImages: 2,
    maxBytes: 1024,
    recognizeFn,
  });
  assert.equal(rBig.text, '');
  assert.equal(stats.skipped_size, 1);

  // Error during OCR: does not throw, increments failed
  const rErr = await ocrImageBufferWithCache({
    buffer: Buffer.from('broken-img'),
    cache,
    stats,
    maxImages: 2,
    maxBytes: 1024,
    recognizeFn,
  });
  assert.equal(rErr.text, '');
  assert.equal(stats.failed, 1);
  assert.equal(stats.processed, 2);

  // Exceeding maxImages limit: skipped
  const rLimit = await ocrImageBufferWithCache({
    buffer: Buffer.from('img-three'),
    cache,
    stats,
    maxImages: 2,
    maxBytes: 1024,
    recognizeFn,
  });
  assert.equal(rLimit.text, '');
  assert.equal(stats.skipped_limit, 1);
  assert.equal(recognizeCalls, 2);
});

test('saveOcrCache and loadOcrCache persist with 0600 mode and prune oldest entries', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'school-sync-ocr-test-'));
  const cachePath = path.join(tmpDir, 'ocr_cache.json');
  try {
    saveOcrCache(
      {
        h1: { text: 'old', updated_at: '2026-12-01T00:00:00+09:00' },
        h2: { text: 'mid', updated_at: '2026-12-05T00:00:00+09:00' },
        h3: { text: 'new', updated_at: '2026-12-10T00:00:00+09:00' },
      },
      cachePath,
      2
    );
    const mode = fs.statSync(cachePath).mode & 0o777;
    assert.equal(mode, 0o600);
    const loaded = loadOcrCache(cachePath);
    assert.deepEqual(Object.keys(loaded).sort(), ['h2', 'h3']);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
