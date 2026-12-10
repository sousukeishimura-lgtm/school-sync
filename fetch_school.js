'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
require('dotenv').config({ path: path.join(__dirname, '.env') });
const { chromium } = require('playwright');

// ============================================================
// 定数設定（URL・セレクタが変わった場合はここを書き換える）
// ============================================================
const URLS = {
  CLASSI_HOME: 'https://platform.classi.jp/',
  CLASSI_SECTIONS: [
    ['notification', 'https://platform.classi.jp/notification', 1800, 3500],
    ['questionnaire', 'https://platform.classi.jp/questionnaire#/', 1800, 1500],
    ['webtest', 'https://platform.classi.jp/webtest/#/exam', 1800, 1500],
    ['training', 'https://training.classi.jp/student/', 2200, 2000],
    ['mokuroku', 'https://mokuroku.classi.jp/', 2200, 2000],
    ['calendar_todo', 'https://platform.classi.jp/calendar/#/todo', 2000, 2000],
    ['message', 'https://platform.classi.jp/message', 1800, 1500],
  ],
  CLASSI_GROUP2: 'https://platform.classi.jp/group2/',
  LOILO_HOME: 'https://loilonote.app/_/',
};

const SELECTORS = {
  CLASSI: {
    USERNAME_INPUT:
      'input[name="username"], input[autocomplete="username"], input[type="text"], input[type="email"]',
    PASSWORD_INPUT: 'input[type="password"]',
    NEXT_BUTTON_LABELS: ['パスワード入力へ', '次へ', 'ログイン'],
    LOGIN_BUTTON_LABELS: ['ログイン', 'サインイン', 'Sign in'],
    REMEMBER_CHECKBOX: 'input[type="checkbox"]',
    MORE_BUTTON_TEXT: '続きを見る',
    GROUP_LINK: 'a[href*="/group2/"]',
  },
  LOILO: {
    LOILO_METHOD_BUTTON: 'button, a',
    SCHOOL_ID_INPUT:
      'input[name*="school" i], input[id*="school" i], input[placeholder*="学校" i]',
    USER_ID_INPUT:
      'input[name*="user" i], input[name*="login" i], input[autocomplete="username"], input[placeholder*="ユーザー" i], input[type="text"], input[type="email"]',
    PASSWORD_INPUT: 'input[type="password"]',
    LOGIN_BUTTON_LABELS: ['ログイン', 'サインイン', 'Sign in'],
    COURSE_ITEM: '.courseListItem',
    COURSE_NAME: '.ellipsisText',
    COURSE_MENU_TAB: '.courseMenuTab',
    USER_PROFILE: '.userProfileV2UserName, .courseMenuProfile',
  },
};

const BASE_DIR = __dirname;
const DATA_DIR = path.join(BASE_DIR, 'data');
const LOG_DIR = path.join(BASE_DIR, 'logs');
const STORAGE_STATE_FILE = path.join(DATA_DIR, 'loilo_state.json');
const OUTPUT_TXT_FILE = path.join(DATA_DIR, 'school_raw.txt');
const OUTPUT_JSON_FILE = process.env.RAW_SCRAPE_OUT || path.join(DATA_DIR, 'raw_scrape.json');

const ARGS = new Set(process.argv.slice(2));
const SMOKE_ONLY = ARGS.has('--smoke');
const LOGIN_LOILO_ONLY = ARGS.has('--login-loilo');
const HEADLESS = LOGIN_LOILO_ONLY ? false : process.env.HEADLESS !== 'false';

// ============================================================
// 時刻・テキスト整形ユーティリティ（テスト対象）
// ============================================================
function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function nowJstIso() {
  const now = new Date();
  const jstMs = now.getTime() + 9 * 60 * 60 * 1000;
  const d = new Date(jstMs);
  const pad = (n) => String(n).padStart(2, '0');
  return (
    `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}` +
    `T${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}+09:00`
  );
}

function todayJstYmd() {
  return nowJstIso().slice(0, 10);
}

function cleanClassiText(raw) {
  if (!raw) return '';
  let txt = String(raw);
  const footerIdx = txt.indexOf('ヘルプページ');
  if (footerIdx > 0) txt = txt.slice(0, footerIdx);
  const copyrightIdx = txt.indexOf('© Benesse');
  if (copyrightIdx > 0) txt = txt.slice(0, copyrightIdx);
  return txt.replace(/\r/g, '').replace(/\n{3,}/g, '\n\n').trim();
}

function extractLoiLoMainArea(raw) {
  if (!raw) return '';
  let txt = String(raw).replace(/\r/g, '');
  const endIdx = txt.indexOf('1.\n動画をみてマネしよう');
  if (endIdx >= 0) txt = txt.slice(0, endIdx);

  const markers = ['タイムライン\n', '提出箱\n'];
  let bestStart = -1;
  for (const m of markers) {
    const idx = txt.indexOf(m);
    if (idx > bestStart) bestStart = idx + m.length;
  }
  if (bestStart > 0) {
    const after = txt.slice(bestStart);
    const nl = after.indexOf('\n');
    if (nl >= 0 && nl < 30 && !after.slice(0, nl).includes('募集中')) {
      txt = after.slice(nl + 1);
    } else {
      txt = after;
    }
  }
  return txt.replace(/\n{3,}/g, '\n\n').trim();
}

function parseLoiLoActiveBoxes(subText) {
  if (!subText) return [];
  const lines = subText
    .split('\n')
    .map((l) => l.trim())
    .filter(Boolean);
  const startIdx = lines.indexOf('募集中');
  if (startIdx < 0) return [];
  const activeLines = [];
  for (let i = startIdx + 1; i < lines.length; i++) {
    const line = lines[i];
    if (line.includes('募集中の提出箱はありません')) return [];
    if (/^\d{4}年\d{1,2}月\d{1,2}日/.test(line)) break;
    activeLines.push(line);
  }
  const boxes = [];
  for (let i = 0; i < activeLines.length; i++) {
    const cur = activeLines[i];
    const next = activeLines[i + 1] || '';
    const looksLikeDeadline =
      /^(今日|明日|明後日|\d{1,2}月\d{1,2}日|\d{4}年\d{1,2}月\d{1,2}日)/.test(next) ||
      /\d{1,2}:\d{2}/.test(next);
    if (looksLikeDeadline) {
      boxes.push({ title: cur, deadline_text: next });
      i += 1;
    } else {
      boxes.push({ title: cur, deadline_text: '' });
    }
  }
  return boxes;
}

function isRecentTimelineEntry(dateLine, nowDate = new Date(), lookbackDays = 10) {
  const m = String(dateLine || '').match(/(\d{1,2})月(\d{1,2})日/);
  if (!m) return false;
  const month = Number(m[1]);
  const day = Number(m[2]);
  const jstNow = new Date(nowDate.getTime() + 9 * 60 * 60 * 1000);
  const year = jstNow.getUTCFullYear();
  for (const y of [year, year - 1, year + 1]) {
    const cand = Date.UTC(y, month - 1, day);
    const diffDays =
      (Date.UTC(jstNow.getUTCFullYear(), jstNow.getUTCMonth(), jstNow.getUTCDate()) - cand) /
      86400000;
    if (diffDays >= -1 && diffDays <= lookbackDays) return true;
  }
  return false;
}

function formatSchoolRawText(payload) {
  const lines = [];
  lines.push(`取得日時: ${payload.scraped_at}`);
  lines.push(`実行日(run_date): ${payload.run_date}`);
  lines.push(`content_hash: ${payload.content_hash}`);
  lines.push('');
  lines.push('====================');
  lines.push('【Classi】');
  lines.push(`status: ${payload.classi.status}`);
  if (payload.classi.detail) lines.push(`detail: ${payload.classi.detail}`);
  if (payload.classi.final_url) lines.push(`final_url: ${payload.classi.final_url}`);

  const sections = payload.classi.sections || {};
  for (const [key, sec] of Object.entries(sections)) {
    lines.push('');
    lines.push(`--- Classi Section: ${key} ---`);
    if (sec.url) lines.push(`URL: ${sec.url}`);
    if (sec.error) lines.push(`ERROR: ${sec.error}`);
    if (Array.isArray(sec.groups) && sec.groups.length > 0) {
      lines.push('グループ一覧:');
      for (const g of sec.groups) {
        lines.push(`- ${g.text || '(無題)'} | ${g.href}`);
      }
    }
    if (sec.text) {
      lines.push(sec.text);
    }
  }

  lines.push('');
  lines.push('====================');
  lines.push('【ロイロノート】');
  lines.push(`status: ${payload.loilo.status}`);
  if (payload.loilo.detail) lines.push(`detail: ${payload.loilo.detail}`);
  if (payload.loilo.final_url) lines.push(`final_url: ${payload.loilo.final_url}`);
  if (Array.isArray(payload.loilo.visited_courses) && payload.loilo.visited_courses.length > 0) {
    lines.push(`巡回科目: ${payload.loilo.visited_courses.join(', ')}`);
  }

  lines.push('');
  lines.push('--- 募集中の提出箱 (active_submissions) ---');
  const subs = payload.loilo.active_submissions || [];
  if (subs.length === 0) {
    lines.push('なし');
  } else {
    for (const item of subs) {
      lines.push(
        `- subject: ${item.course} | title: ${item.title} | deadline_text: ${item.deadline_text || '未設定'} | submitted: ${Boolean(item.submitted)} | external_id: ${item.external_id || ''} | url: ${item.url || ''}`
      );
    }
  }

  lines.push('');
  lines.push('--- 直近タイムライン (recent_timeline) ---');
  const tls = payload.loilo.recent_timeline || [];
  if (tls.length === 0) {
    lines.push('なし');
  } else {
    for (const courseTl of tls) {
      lines.push(`[${courseTl.course}] (course_id: ${courseTl.course_id || ''})`);
      for (const entry of courseTl.entries || []) {
        lines.push(`  - ${entry}`);
      }
    }
  }

  return lines.join('\n') + '\n';
}

// ============================================================
// URL 判定・ブラウザ操作ヘルパー
// ============================================================
function isClassiLoginUrl(url) {
  return /^https:\/\/(id|auth)\.classi\.jp\//i.test(url || '') || /\/login\b/i.test(url || '');
}

function isClassiAppUrl(url) {
  return /^https:\/\/platform\.classi\.jp\//i.test(url || '') && !isClassiLoginUrl(url);
}

function isLoiLoLoginUrl(url) {
  return (
    /loilonote\.app\/login/i.test(url || '') ||
    /accounts\.google\.com|login\.microsoftonline\.com/i.test(url || '')
  );
}

function isLoiLoAppUrl(url) {
  return /^https:\/\/loilonote\.app\//i.test(url || '') && !isLoiLoLoginUrl(url);
}

async function inspectAuthPage(page) {
  return page.evaluate(() => {
    const isVisible = (el) => {
      if (!el) return false;
      const style = window.getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
        return false;
      }
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    };
    const inputs = Array.from(document.querySelectorAll('input'))
      .filter(isVisible)
      .map((el) => ({
        type: el.type || '',
        name: el.name || '',
        id: el.id || '',
        autocomplete: el.autocomplete || '',
        placeholder: el.placeholder || '',
      }));
    const hasCaptcha = Boolean(
      document.querySelector(
        'iframe[src*="recaptcha"], iframe[src*="turnstile"], iframe[src*="hcaptcha"], .g-recaptcha'
      )
    );
    const bodyText = document.body && document.body.innerText ? document.body.innerText.slice(0, 800) : '';
    const has2fa =
      /認証コード|ワンタイムパスワード|2段階認証|二段階認証|verification code/i.test(bodyText);
    return { url: location.href, title: document.title, inputs, hasCaptcha, has2fa };
  });
}

async function fillFirstVisible(page, selector, value) {
  const loc = page.locator(selector);
  const count = await loc.count();
  for (let i = 0; i < count; i++) {
    const el = loc.nth(i);
    if (await el.isVisible().catch(() => false)) {
      await el.click();
      await el.fill(value);
      return true;
    }
  }
  return false;
}

async function clickSubmitByLabels(page, preferredLabels) {
  return page.evaluate((labels) => {
    const isVisible = (el) => {
      if (!el || el.disabled) return false;
      const style = window.getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden') return false;
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    };
    const candidates = Array.from(
      document.querySelectorAll('button, input[type="submit"], a[role="button"]')
    ).filter(isVisible);

    let target = null;
    for (const label of labels) {
      target = candidates.find((el) => ((el.innerText || el.value || '').trim()).includes(label));
      if (target) break;
    }
    if (!target) {
      target = candidates.find(
        (el) => el.classList.contains('spen-button-primary') && el.type === 'submit'
      );
    }
    if (!target) {
      target = candidates.find((el) => el.type === 'submit');
    }
    if (!target) return false;
    target.click();
    return true;
  }, preferredLabels);
}

async function waitForPageCondition(fn, timeoutMs = 15000, intervalMs = 450) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const val = await fn();
    if (val) return val;
    await sleep(intervalMs);
  }
  return null;
}

async function navigateSettled(page, url, waitMs = 2200) {
  await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
  await sleep(waitMs);
  await page.waitForLoadState('load', { timeout: 6000 }).catch(() => {});
  await sleep(500);
}

function saveStorageStateSecure(context) {
  return context
    .storageState({ path: STORAGE_STATE_FILE })
    .then(() => {
      fs.chmodSync(STORAGE_STATE_FILE, 0o600);
    })
    .catch(() => {});
}

function writeFileSecure(filePath, content) {
  fs.writeFileSync(filePath, content, { encoding: 'utf8', mode: 0o600 });
  fs.chmodSync(filePath, 0o600);
}

// ============================================================
// Classi ログイン・収集
// ============================================================
async function loginClassiIfNeeded(page, creds) {
  await navigateSettled(page, URLS.CLASSI_HOME, 2500);

  let state = await waitForPageCondition(async () => {
    const s = await inspectAuthPage(page);
    if (isClassiAppUrl(s.url) || isClassiLoginUrl(s.url)) return s;
    return null;
  }, 15000, 500);
  if (!state) state = await inspectAuthPage(page);

  if (isClassiAppUrl(state.url)) {
    return { loggedIn: true, url: state.url };
  }
  if (state.hasCaptcha || state.has2fa) {
    return { loggedIn: false, reason: 'captcha_or_2fa', url: state.url };
  }

  const hasVisibleUser = state.inputs.some(
    (i) => i.name === 'username' || i.type === 'text' || i.type === 'email'
  );
  if (hasVisibleUser) {
    const okUser = await fillFirstVisible(page, SELECTORS.CLASSI.USERNAME_INPUT, creds.classiId);
    if (!okUser) {
      return { loggedIn: false, reason: 'username_input_not_found', url: state.url };
    }
    await sleep(300);

    const afterUser = await inspectAuthPage(page);
    const hasPassNow = afterUser.inputs.some((i) => i.type === 'password');
    if (!hasPassNow) {
      const clickedNext = await clickSubmitByLabels(page, SELECTORS.CLASSI.NEXT_BUTTON_LABELS);
      if (!clickedNext) {
        return { loggedIn: false, reason: 'next_button_not_found', url: afterUser.url };
      }
      const passState = await waitForPageCondition(async () => {
        const s = await inspectAuthPage(page);
        if (s.hasCaptcha || s.has2fa) return s;
        if (s.inputs.some((i) => i.type === 'password')) return s;
        return null;
      }, 15000, 400);
      if (!passState) {
        const cur = await inspectAuthPage(page);
        return { loggedIn: false, reason: 'password_step_timeout', url: cur.url };
      }
      state = passState;
    } else {
      state = afterUser;
    }
  }

  if (state.hasCaptcha || state.has2fa) {
    return { loggedIn: false, reason: 'captcha_or_2fa', url: state.url };
  }

  const okPass = await fillFirstVisible(page, SELECTORS.CLASSI.PASSWORD_INPUT, creds.classiPass);
  if (!okPass) {
    return { loggedIn: false, reason: 'password_input_not_found', url: state.url };
  }
  await sleep(300);

  await page
    .evaluate((cbSelector) => {
      const boxes = Array.from(document.querySelectorAll(cbSelector));
      for (const cb of boxes) {
        const label = (cb.closest('label')?.innerText || cb.getAttribute('aria-label') || '').trim();
        if (/保持|次回|自動|記憶|remember|keep/i.test(label) && !cb.checked) {
          cb.click();
        }
      }
    }, SELECTORS.CLASSI.REMEMBER_CHECKBOX)
    .catch(() => {});

  const clickedLogin = await clickSubmitByLabels(page, SELECTORS.CLASSI.LOGIN_BUTTON_LABELS);
  if (!clickedLogin) {
    return { loggedIn: false, reason: 'login_button_not_found', url: state.url };
  }

  const finalState = await waitForPageCondition(async () => {
    const s = await inspectAuthPage(page);
    if (isClassiAppUrl(s.url) || s.hasCaptcha || s.has2fa) return s;
    return null;
  }, 20000, 500);

  const endState = finalState || (await inspectAuthPage(page));
  if (isClassiAppUrl(endState.url)) {
    return { loggedIn: true, url: endState.url };
  }
  if (endState.hasCaptcha || endState.has2fa) {
    return { loggedIn: false, reason: 'captcha_or_2fa', url: endState.url };
  }
  return { loggedIn: false, reason: 'did_not_reach_platform', url: endState.url };
}

async function fetchClassi(page, creds, smokeOnly) {
  const result = {
    status: 'ok',
    detail: '',
    final_url: '',
    title: '',
    logged_in: false,
    sections: {},
    group_posts: [],
  };

  const auth = await loginClassiIfNeeded(page, creds);
  result.final_url = auth.url || page.url();
  result.title = await page.title().catch(() => '');

  if (!auth.loggedIn) {
    result.status = 'auth_required';
    result.detail = `Login incomplete (${auth.reason || 'unknown'}): ${result.final_url}`;
    return result;
  }
  result.logged_in = true;

  if (smokeOnly) {
    result.detail = 'Smoke check OK';
    return result;
  }

  const visitedSections = ['ホーム'];
  try {
    const homeSnap = await page.evaluate(() => ({
      url: location.href,
      text: (document.body?.innerText || '').slice(0, 4500),
    }));
    const homeText = cleanClassiText(homeSnap.text).slice(0, 3000);
    if (homeText) {
      result.sections.home = { url: homeSnap.url, text: homeText };
    }
  } catch (err) {
    result.sections.home = { url: URLS.CLASSI_HOME, error: String(err.message || err) };
  }
  for (const [key, url, waitMs, maxChars] of URLS.CLASSI_SECTIONS) {
    try {
      await navigateSettled(page, url, waitMs);
      const snap = await page.evaluate((limit) => {
        return {
          url: location.href,
          text: (document.body?.innerText || '').slice(0, limit),
        };
      }, maxChars + 1500);
      result.sections[key] = {
        url: snap.url,
        text: cleanClassiText(snap.text).slice(0, maxChars),
      };
      visitedSections.push(key);
    } catch (err) {
      result.sections[key] = { url, error: String(err.message || err) };
    }
  }

  try {
    await navigateSettled(page, URLS.CLASSI_GROUP2, 2500);
    const feedData = await page.evaluate(
      async ({ moreText, linkSelector }) => {
        const wait = (ms) => new Promise((r) => setTimeout(r, ms));
        for (let round = 0; round < 20; round++) {
          const more = Array.from(document.querySelectorAll('a, button, span')).find(
            (el) => el.textContent && el.textContent.trim() === moreText && el.offsetParent !== null
          );
          if (!more) break;
          more.click();
          await wait(250);
        }
        const groupLinks = Array.from(document.querySelectorAll(linkSelector))
          .map((a) => ({
            text: (a.innerText || '').trim().replace(/\s+/g, ' '),
            href: a.href,
          }))
          .filter((x) => /\/group2\/\d+/.test(x.href));
        const uniqueGroups = [];
        const seenHref = new Set();
        for (const g of groupLinks) {
          if (!seenHref.has(g.href)) {
            seenHref.add(g.href);
            uniqueGroups.push(g);
          }
        }
        return {
          url: location.href,
          groups: uniqueGroups.slice(0, 30),
          text: (document.body ? document.body.innerText : '').slice(0, 20000),
        };
      },
      { moreText: SELECTORS.CLASSI.MORE_BUTTON_TEXT, linkSelector: SELECTORS.CLASSI.GROUP_LINK }
    );

    result.sections.group2_feed = {
      url: feedData.url,
      groups: feedData.groups,
      text: cleanClassiText(feedData.text).slice(0, 14000),
    };
    visitedSections.push('校内グループ(新着展開)');
  } catch (err) {
    result.sections.group2_feed = { error: String(err.message || err) };
  }

  result.detail = `巡回完了: ${visitedSections.join(', ')}`;
  return result;
}

// ============================================================
// ロイロノート ログイン・収集
// ============================================================
async function loginLoiloIfNeeded(page, context, creds, options = {}) {
  await navigateSettled(page, URLS.LOILO_HOME, 2800);

  let state = await waitForPageCondition(async () => {
    const s = await inspectAuthPage(page);
    if (isLoiLoAppUrl(s.url) || isLoiLoLoginUrl(s.url)) return s;
    return null;
  }, 12000, 450);
  if (!state) state = await inspectAuthPage(page);

  if (isLoiLoAppUrl(state.url)) {
    await saveStorageStateSecure(context);
    return { loggedIn: true, url: state.url };
  }

  // 対話SSOログインモード（--login-loilo）
  if (options.interactiveLogin) {
    console.error(
      'ロイロノートのログイン画面を開きました。ブラウザ上でログインを完了してください（最大180秒待機）...'
    );
    const done = await waitForPageCondition(async () => {
      const s = await inspectAuthPage(page);
      if (isLoiLoAppUrl(s.url)) {
        const hasCourses = await page
          .locator(SELECTORS.LOILO.COURSE_ITEM)
          .count()
          .catch(() => 0);
        if (hasCourses > 0 || /loilonote\.app\/_\//.test(s.url)) return s;
      }
      return null;
    }, 180000, 1000);
    if (done) {
      await sleep(1500);
      await saveStorageStateSecure(context);
      return { loggedIn: true, url: done.url };
    }
    return { loggedIn: false, reason: 'interactive_login_timeout', url: page.url() };
  }

  // ロイロ独自 ID/PW が設定されている場合はフォーム自動入力を試行
  if (creds.loiloId && creds.loiloPass) {
    if (!state.inputs.some((i) => i.type === 'password')) {
      await page
        .evaluate((sel) => {
          const btns = Array.from(document.querySelectorAll(sel));
          const target = btns.find((el) => /ロイロ.*ログイン|ロイロID/i.test(el.innerText || ''));
          if (target) target.click();
        }, SELECTORS.LOILO.LOILO_METHOD_BUTTON)
        .catch(() => {});
      await sleep(1200);
      state = await inspectAuthPage(page);
    }

    if (state.hasCaptcha || state.has2fa) {
      return { loggedIn: false, reason: 'captcha_or_2fa', url: state.url };
    }

    if (creds.loiloSchoolId) {
      await fillFirstVisible(page, SELECTORS.LOILO.SCHOOL_ID_INPUT, creds.loiloSchoolId);
    }
    await fillFirstVisible(page, SELECTORS.LOILO.USER_ID_INPUT, creds.loiloId);
    const okPass = await fillFirstVisible(page, SELECTORS.LOILO.PASSWORD_INPUT, creds.loiloPass);
    if (okPass) {
      await sleep(300);
      await clickSubmitByLabels(page, SELECTORS.LOILO.LOGIN_BUTTON_LABELS);
      const done = await waitForPageCondition(async () => {
        const s = await inspectAuthPage(page);
        if (isLoiLoAppUrl(s.url) || s.hasCaptcha || s.has2fa) return s;
        return null;
      }, 15000, 500);
      if (done && isLoiLoAppUrl(done.url)) {
        await saveStorageStateSecure(context);
        return { loggedIn: true, url: done.url };
      }
      if (done && (done.hasCaptcha || done.has2fa)) {
        return { loggedIn: false, reason: 'captcha_or_2fa', url: done.url };
      }
    }
  }

  return {
    loggedIn: false,
    reason: 'auth_required',
    url: state.url,
  };
}

async function fetchLoilo(page, context, creds, options = {}) {
  const result = {
    status: 'ok',
    detail: '',
    final_url: '',
    title: '',
    logged_in: false,
    student_name: '',
    visited_courses: [],
    active_submissions: [],
    recent_timeline: [],
  };

  const auth = await loginLoiloIfNeeded(page, context, creds, {
    interactiveLogin: Boolean(options.interactiveLogin),
  });
  result.final_url = auth.url || page.url();
  result.title = await page.title().catch(() => '');

  if (!auth.loggedIn) {
    result.status = 'auth_required';
    result.detail = `Redirected to ${result.final_url} (HEADLESS=false node fetch_school.js --login-loilo で再ログイン可能)`;
    return result;
  }
  result.logged_in = true;

  if (options.smokeOnly || options.interactiveLogin) {
    result.detail = options.interactiveLogin ? 'Loilo login state saved' : 'Smoke check OK';
    return result;
  }

  const courseList = await page.evaluate(
    async ({ courseSel, nameSel, profileSel }) => {
      const wait = (ms) => new Promise((r) => setTimeout(r, ms));
      for (let i = 0; i < 15; i++) {
        if (document.querySelectorAll(courseSel).length > 0) break;
        await wait(300);
      }
      const profileBtn = document.querySelector(profileSel);
      const studentName = profileBtn ? profileBtn.innerText.trim() : '';
      const items = Array.from(document.querySelectorAll(courseSel)).map((el, idx) => ({
        index: idx,
        name: (el.querySelector(nameSel)?.innerText || el.innerText.split('\n')[0] || '').trim(),
        badge: el.innerText.trim().replace(/\s+/g, ' '),
      }));
      return { studentName, items };
    },
    {
      courseSel: SELECTORS.LOILO.COURSE_ITEM,
      nameSel: SELECTORS.LOILO.COURSE_NAME,
      profileSel: SELECTORS.LOILO.USER_PROFILE,
    }
  );

  result.student_name = courseList.studentName || '';
  const total = (courseList.items || []).length;
  if (total === 0) {
    const curAuth = await inspectAuthPage(page).catch(() => ({ url: page.url(), inputs: [], hasCaptcha: false, has2fa: false }));
    if (isLoiLoLoginUrl(curAuth.url) || curAuth.inputs.some((i) => i.type === 'password')) {
      result.status = 'auth_required';
      result.logged_in = false;
      result.final_url = curAuth.url;
      result.detail = `Login screen detected (${curAuth.url}) (HEADLESS=false node fetch_school.js --login-loilo で再ログイン可能)`;
      return result;
    }
    result.status = 'error';
    result.detail = '0科目しか取得できませんでした（UI読み込み未完了または画面変更の可能性）';
    return result;
  }

  for (let i = 0; i < total; i++) {
    const meta = courseList.items[i];
    const courseData = await page.evaluate(
      async ({ idx, courseSel, tabSel }) => {
        const wait = (ms) => new Promise((r) => setTimeout(r, ms));
        const items = Array.from(document.querySelectorAll(courseSel));
        const item = items[idx];
        if (!item) return { missing: true };
        item.click();
        await wait(450);
        const m = location.href.match(/\/_\/(\d+)/);
        const courseId = m ? m[1] : '';

        let subRaw = '';
        const subTab = Array.from(document.querySelectorAll(tabSel)).find((t) =>
          t.innerText.includes('提出箱')
        );
        if (subTab) {
          subTab.click();
          await wait(550);
          subRaw = document.body ? document.body.innerText : '';
        }

        let tlRaw = '';
        const tlTab = Array.from(document.querySelectorAll(tabSel)).find((t) =>
          t.innerText.includes('タイムライン')
        );
        if (tlTab) {
          tlTab.click();
          await wait(450);
          tlRaw = document.body ? document.body.innerText : '';
        }
        return { courseId, subRaw, tlRaw };
      },
      { idx: i, courseSel: SELECTORS.LOILO.COURSE_ITEM, tabSel: SELECTORS.LOILO.COURSE_MENU_TAB }
    );

    if (!courseData || courseData.missing) continue;
    result.visited_courses.push(meta.name);

    const subMain = extractLoiLoMainArea(courseData.subRaw);
    const activeBoxes = parseLoiLoActiveBoxes(subMain);

    for (const box of activeBoxes) {
      const boxDetail = await page.evaluate(
        async ({ targetTitle, tabSel }) => {
          const wait = (ms) => new Promise((r) => setTimeout(r, ms));
          const subTab = Array.from(document.querySelectorAll(tabSel)).find((t) =>
            t.innerText.includes('提出箱')
          );
          if (subTab) {
            subTab.click();
            await wait(450);
          }
          const boxEl = Array.from(document.querySelectorAll('*')).find(
            (el) =>
              el.children.length === 0 &&
              el.offsetParent !== null &&
              !el.closest('.courseListItem, .courseMenu, .courseMenuTab') &&
              el.textContent &&
              el.textContent.trim() === targetTitle
          );
          if (boxEl) {
            boxEl.click();
            await wait(650);
          }
          return {
            url: location.href,
            body: document.body ? document.body.innerText : '',
          };
        },
        { targetTitle: box.title, tabSel: SELECTORS.LOILO.COURSE_MENU_TAB }
      );

      const subMatch = (boxDetail.url || '').match(/\/_\/(\d+)\/submissions\/(\d+)/);
      const externalId = subMatch ? `${subMatch[1]}-sub-${subMatch[2]}` : '';
      const detailMain = extractLoiLoMainArea(boxDetail.body);

      let submitted = /提出済/.test(meta.badge) && !/募集中/.test(meta.badge);
      if (!submitted && result.student_name) {
        const lines = detailMain
          .split('\n')
          .map((l) => l.trim())
          .filter(Boolean);
        const nameIdx = lines.findIndex(
          (l) => l.replace(/\s+/g, '') === result.student_name.replace(/\s+/g, '')
        );
        if (nameIdx >= 0 && nameIdx + 1 < lines.length) {
          const nextLine = lines[nameIdx + 1];
          if (/\d{1,2}月\d{1,2}日|\d{1,2}:\d{2}|提出済|提出完了/.test(nextLine)) {
            submitted = true;
          }
        }
      }

      result.active_submissions.push({
        course: meta.name,
        course_id: courseData.courseId,
        badge: meta.badge,
        title: box.title,
        deadline_text: box.deadline_text,
        external_id: externalId,
        url: boxDetail.url,
        submitted,
      });
    }

    const tlMain = extractLoiLoMainArea(courseData.tlRaw);
    const tlLines = tlMain
      .split('\n')
      .map((l) => l.trim())
      .filter(Boolean);
    const recentLines = [];
    for (let j = 0; j < Math.min(tlLines.length, 40); j++) {
      if (isRecentTimelineEntry(tlLines[j])) {
        const isGroup = j >= 1 && /^他\d+人/.test(tlLines[j - 1]);
        const sender = isGroup
          ? tlLines[Math.max(0, j - 4)] || tlLines[Math.max(0, j - 3)] || ''
          : tlLines[Math.max(0, j - 2)] || '';
        const target = isGroup ? '全体共有' : tlLines[Math.max(0, j - 1)] || '';
        recentLines.push(`${tlLines[j]} (${sender} -> ${target})`);
        if (recentLines.length >= 3) break;
      }
    }
    if (recentLines.length > 0) {
      result.recent_timeline.push({
        course: meta.name,
        course_id: courseData.courseId,
        entries: recentLines,
      });
    }
  }

  await saveStorageStateSecure(context);
  result.detail = `${result.visited_courses.length}科目巡回: ${result.visited_courses.join(', ')}`;
  return result;
}

const SUPPORTED_PROXY_PROTOCOLS = new Set([
  'http:',
  'https:',
  'socks4:',
  'socks4a:',
  'socks5:',
  'socks5h:',
]);

function safeDecodeURIComponent(value) {
  if (!value) return '';
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function buildProxyConfig(env = process.env) {
  const candidates = [
    env.HTTPS_PROXY,
    env.https_proxy,
    env.HTTP_PROXY,
    env.http_proxy,
  ];

  let parsedProxy = null;
  for (const rawCandidate of candidates) {
    const trimmed = String(rawCandidate || '').trim();
    if (!trimmed) continue;

    const withScheme = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(trimmed)
      ? trimmed
      : `http://${trimmed}`;

    try {
      const parsed = new URL(withScheme);
      if (!parsed.hostname || !SUPPORTED_PROXY_PROTOCOLS.has(parsed.protocol)) {
        console.warn('WARN: 非対応または不正なプロキシURLのためスキップします。');
        continue;
      }
      parsedProxy = parsed;
      break;
    } catch {
      console.warn('WARN: プロキシURLの解析に失敗したためスキップします。');
    }
  }

  if (!parsedProxy) {
    return undefined;
  }

  const normalizedProtocol =
    parsedProxy.protocol === 'socks5h:'
      ? 'socks5:'
      : parsedProxy.protocol === 'socks4a:'
        ? 'socks4:'
        : parsedProxy.protocol;

  const proxy = {
    server: `${normalizedProtocol}//${parsedProxy.host}`,
  };

  if (parsedProxy.username !== '') {
    proxy.username = safeDecodeURIComponent(parsedProxy.username);
  }
  if (parsedProxy.password !== '') {
    proxy.password = safeDecodeURIComponent(parsedProxy.password);
  }

  const rawBypass = String(env.NO_PROXY || '').trim() || String(env.no_proxy || '').trim();
  if (rawBypass) {
    const bypass = rawBypass
      .split(',')
      .map((entry) => entry.trim())
      .filter(Boolean)
      .join(',');
    if (bypass) {
      proxy.bypass = bypass;
    }
  }

  return proxy;
}

function buildLaunchOptions(env = process.env, headless = HEADLESS) {
  const options = { headless };
  const proxy = buildProxyConfig(env);
  if (proxy) {
    options.proxy = proxy;
  }
  return options;
}

async function launchBrowser() {
  const baseOptions = buildLaunchOptions(process.env, HEADLESS);

  if (process.env.PLAYWRIGHT_EXECUTABLE_PATH) {
    return chromium.launch({
      ...baseOptions,
      executablePath: process.env.PLAYWRIGHT_EXECUTABLE_PATH,
    });
  }
  if (process.env.PLAYWRIGHT_CHANNEL) {
    return chromium.launch({
      ...baseOptions,
      channel: process.env.PLAYWRIGHT_CHANNEL,
    });
  }
  try {
    return await chromium.launch(baseOptions);
  } catch (err) {
    // macOS 13 等で Playwright 同梱 Chromium が未導入の場合はシステム Chrome へフォールバック
    try {
      return await chromium.launch({ ...baseOptions, channel: 'chrome' });
    } catch {
      throw err;
    }
  }
}

// ============================================================
// エントリーポイント
// ============================================================
async function main() {
  fs.mkdirSync(DATA_DIR, { recursive: true, mode: 0o700 });
  fs.mkdirSync(LOG_DIR, { recursive: true, mode: 0o700 });
  fs.chmodSync(DATA_DIR, 0o700);
  fs.chmodSync(LOG_DIR, 0o700);

  if (!LOGIN_LOILO_ONLY) {
    for (const key of ['CLASSI_ID', 'CLASSI_PASS']) {
      if (!process.env[key]) {
        console.error(`ERROR: 環境変数 ${key} が未設定です（.env を確認してください）。`);
        process.exit(1);
      }
    }
  }

  const creds = {
    classiId: process.env.CLASSI_ID || '',
    classiPass: process.env.CLASSI_PASS || '',
    loiloSchoolId: process.env.LOILO_SCHOOL_ID || '',
    loiloId: process.env.LOILO_ID || '',
    loiloPass: process.env.LOILO_PASS || '',
  };

  const browser = await launchBrowser();
  const major = (browser.version() || '133.0.0.0').split('.')[0];
  const uaPlatform =
    process.platform === 'darwin' ? 'Macintosh; Intel Mac OS X 10_15_7' : 'X11; Linux x86_64';
  const cleanUA = `Mozilla/5.0 (${uaPlatform}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${major}.0.0.0 Safari/537.36`;

  const contextOptions = {
    locale: 'ja-JP',
    timezoneId: 'Asia/Tokyo',
    userAgent: cleanUA,
  };
  if (fs.existsSync(STORAGE_STATE_FILE)) {
    contextOptions.storageState = STORAGE_STATE_FILE;
  }

  const context = await browser.newContext(contextOptions);
  const page = await context.newPage();
  page.setDefaultTimeout(30000);

  try {
    if (LOGIN_LOILO_ONLY) {
      const loiloRes = await fetchLoilo(page, context, creds, { interactiveLogin: true });
      if (!loiloRes.logged_in) {
        console.error(`fetch_school.js: ロイロノートログイン未完了 (${loiloRes.detail})`);
        process.exitCode = 1;
        return;
      }
      console.log(`fetch_school.js: ロイロノートのセッションを保存しました (${STORAGE_STATE_FILE})`);
      return;
    }

    const classi = await fetchClassi(page, creds, SMOKE_ONLY);
    if (classi.logged_in) {
      await saveStorageStateSecure(context);
    }
    const loilo = await fetchLoilo(page, context, creds, { smokeOnly: SMOKE_ONLY });

    if (SMOKE_ONLY) {
      console.log(
        JSON.stringify(
          {
            classi: { final_url: classi.final_url, title: classi.title, logged_in: classi.logged_in },
            loilo: { final_url: loilo.final_url, title: loilo.title, logged_in: loilo.logged_in },
          },
          null,
          2
        )
      );
      return;
    }

    const stableHashInput = JSON.stringify({ classi, loilo })
      .replace(/見ました\\n既読\\n\d+\\n\d+/g, '見ました\\n既読')
      .replace(/未読：\d+件/g, '未読');
    const contentHash = crypto.createHash('sha256').update(stableHashInput).digest('hex').slice(0, 16);

    const payload = {
      scraped_at: nowJstIso(),
      run_date: todayJstYmd(),
      content_hash: contentHash,
      smoke_only: SMOKE_ONLY,
      classi,
      loilo,
    };

    writeFileSecure(OUTPUT_JSON_FILE, JSON.stringify(payload, null, 2) + '\n');
    writeFileSecure(OUTPUT_TXT_FILE, formatSchoolRawText(payload));

    console.log(
      JSON.stringify({
        ok: true,
        txt_file: OUTPUT_TXT_FILE,
        json_file: OUTPUT_JSON_FILE,
        content_hash: contentHash,
        classi_status: classi.status,
        loilo_status: loilo.status,
        loilo_courses: loilo.visited_courses.length,
        loilo_active_submissions: loilo.active_submissions.length,
      })
    );
  } catch (err) {
    const shotPath = path.join(LOG_DIR, 'error_page.png');
    await page.screenshot({ path: shotPath, fullPage: true }).catch(() => {});
    if (fs.existsSync(shotPath)) {
      fs.chmodSync(shotPath, 0o600);
    }
    console.error(`fetch_school.js: 取得エラー (${err && err.message ? err.message : err})`);
    process.exitCode = 1;
  } finally {
    await context.close().catch(() => {});
    await browser.close().catch(() => {});
  }
}

if (require.main === module) {
  main();
}

module.exports = {
  URLS,
  SELECTORS,
  cleanClassiText,
  extractLoiLoMainArea,
  parseLoiLoActiveBoxes,
  isRecentTimelineEntry,
  formatSchoolRawText,
  buildProxyConfig,
  buildLaunchOptions,
};
